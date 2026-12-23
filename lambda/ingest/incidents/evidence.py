"""Private, bounded diagnostics for one run. No access to watchlists or user records."""

from collections import Counter
from datetime import datetime
from hashlib import sha256
from io import BytesIO
import json
import re
from urllib.parse import urlsplit

from openpyxl import load_workbook

import ca_xlsx
import diagnostics
import repair_formats
from collection import CA_FILE, SOURCES
from .health import observe
from .policy import COLLECTORS, stamp

# Content-Type is remote input and can carry untrusted directives or secrets.
MIME = {"application/octet-stream", "binary/octet-stream", "text/html", "text/csv", "application/csv",
        "text/plain", "application/json", "application/zip", "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/xhtml+xml"}


class Download(bytes):
    """Carry two safe HTTP observations without persisting headers, cookies or signed links."""
    def __new__(cls, data, response):
        result = bytes.__new__(cls, data)
        result.http_status = response.status_code
        result.content_type = response.headers.get("Content-Type")
        return result


def _metadata(data):
    content_type = getattr(data, "content_type", None)
    mime = (content_type or "").split(";", 1)[0].strip().casefold()
    return {"http_status": getattr(data, "http_status", 200),
            "content_type": (mime if mime in MIME else "other") if mime else None,
            "size": len(data), "checksum": sha256(data).hexdigest()}


def _summary(periods):
    totals = Counter()
    for stats in periods.values():
        for key in ("parsed", "accepted", "rejected", "duplicates", "missing_count"):
            totals[key] += stats[key]
    return {**totals, "newest_notice_date": max((s["newest_notice_date"] for s in periods.values()
                                                if s.get("newest_notice_date")), default=None),
            "warnings": sorted({w for s in periods.values() for w in s["warnings"]}),
            "warning_reasons": sorted({w for s in periods.values() for w in s["warning_reasons"]})}


def _sheet(content):
    book = load_workbook(BytesIO(content), read_only=True, data_only=True, keep_links=False)
    try:
        sheet = ca_xlsx.choose_data_sheet(book)
        return sha256(sheet.title.encode()).hexdigest()
    finally:
        book.close()


class Probe:
    def __init__(self, journal, backend, policy, state, now, scheduled=None):
        self.journal, self.backend, self.policy = journal, backend, policy
        self.state, self.now, self.scheduled = state, now, scheduled
        self.prior = journal.read(state)
        self.periods = {}
        self.data = self.kind = self.category = None
        self.sample = {"source_url": CA_FILE if state == "CA" else SOURCES[state].url}
        self.documents = {}
        limits = policy.validation(state)
        rules = [COLLECTORS[state], repair_formats.aliases(state), limits]
        if limits.get("rolling_days"):
            rules.append(now.date().isoformat())
        self.validation_key = sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()

    def needs_recheck(self):
        # A matching ETag cannot clear a failed GET, and an earlier validation
        # cannot prove that the current rules would accept the same bytes.
        return bool(self.prior.get("failures") or self.prior.get("latest", {}).get("category"))

    def _reusable(self, stats):
        return (not self.needs_recheck() and stats
                and stats.get("validation_key") == self.validation_key)

    def duplicate(self):
        if not self.scheduled:
            return False
        slot, prior = stamp(self.scheduled), self.prior.get("slot", "")
        return slot < prior or (slot == prior and self.prior.get("slot_ok"))

    def unchanged(self, checkpoint):
        # First monitored run can be an unchanged HEAD with a valid older
        # checkpoint. Seed diagnostics privately from that existing archive.
        prior = self.prior.get("good")
        if (prior and prior.get("document") and prior["document"] == checkpoint.get("s3_object_key")
                and self._reusable(self.prior.get("periods", {}).get("current"))):
            self.sample.update(prior)
            self.sample.pop("evidence", None)
            self.sample["unchanged"] = True
            return
        key = checkpoint.get("s3_object_key")
        if key and key.startswith("raw/CA_WARN_XLSX/"):
            data = self.backend.get(key)
            self.document(data, "xlsx")
            notices, metadata = ca_xlsx.validate_ca_report(data, checkpoint)
            self.validated(notices, metadata["period"])
            self.sample.update(document=key, unchanged=True)
        else:
            # No archive means no evidence for a model-assisted repair.
            self.sample.update(unchanged=True, http_status=200,
                               stats={"parsed": int(checkpoint.get("row_count", 0)),
                                      "newest_notice_date": checkpoint.get("newest_notice_date")})

    def document(self, data, kind, period=None, url=None):
        self.data, self.kind = data, kind
        self.sample = {"source_url": CA_FILE if self.state == "CA" else SOURCES[self.state].url,
                       **_metadata(data)}
        if url:
            parts = urlsplit(url)
            # Only reviewed agency paths are used. Drop query, credentials and fragments.
            if parts.hostname in ("www.commerce.nc.gov", "files.nc.gov") and re.fullmatch(
                    r"/[A-Za-z0-9._%/-]{1,512}", parts.path):
                self.sample["source_url"] = f"https://{parts.hostname}{parts.path}"
        diagnostics.inspect_document(data, kind, getattr(data, "content_type", None))
        if kind == "html":
            return
        self.sample["schema"] = repair_formats.schema(self.state, data)
        if self.state == "CA":
            self.sample["sheet"] = _sheet(data)
        else:
            self.sample["document"] = f"collection/v1/NC/raw/{self.sample['checksum']}"
            self.sample["expected"] = self.prior.get("periods", {}).get(str(period), {}).get("schema", [])

    def reused(self, period):
        old = self.prior.get("periods", {}).get(str(period))
        if self._reusable(old) and old.get("checksum") == self.sample.get("checksum"):
            self.periods[str(period)] = old
            self.documents[str(period)] = self.sample.copy()
            self.sample["stats"] = _summary(self.periods)
            return True
        return False

    def validated(self, notices, period, *, parsed=None, rejected=0, duplicates=None):
        key = str(period) if self.state == "NC" else "current"
        previous = self.prior.get("periods", {}).get(key)
        self.sample["stats"] = {"parsed": len(notices) if parsed is None else parsed, "rejected": rejected}
        stats = diagnostics.analyze(self.state, notices, previous, self.now,
                                    parsed=parsed, rejected=rejected, duplicates=duplicates,
                                    period=period, thresholds=self.policy.validation(self.state))
        stats.update(validation_key=self.validation_key, schema=self.sample.get("schema", []), sheet=self.sample.get("sheet"),
                     checksum=self.sample.get("checksum"))
        if previous:
            for field in ("sheet", "schema"):
                if previous.get(field) and previous[field] != stats[field]:
                    stats["warnings"].append("SCHEMA_CHANGED")
                    stats["warning_reasons"].append(field + "_changed")
        self.periods[key] = stats
        self.sample["stats"] = _summary(self.periods)
        self.documents[key] = {k: v for k, v in self.sample.items() if k != "stats"}

    def failed(self, exc):
        self.category = diagnostics.classify(exc)
        self.periods.clear()
        response = getattr(exc, "response", None)
        if response is not None and isinstance(getattr(response, "status_code", None), int):
            self.sample = {"source_url": self.sample["source_url"], "http_status": response.status_code}
            self.data = None
        elif self.category in diagnostics.TRANSIENT | {"TLS_ERROR", "INFRASTRUCTURE_ERROR"}:
            if self.category != "INFRASTRUCTURE_ERROR":
                self.sample = {"source_url": self.sample["source_url"]}
            self.data = None

    def stage(self):
        # Only recognized agency exports are eligible for raw diagnostic retention.
        # Never place login pages, discovery HTML, exception text or headers here.
        prefix = f"diagnostics/v1/{self.state}/{self.now:%Y/%m/%d}"
        doc = self.sample
        doc.pop("evidence", None)
        if self.category:
            doc["category"] = self.category
            doc["error"] = diagnostics.SUMMARY[self.category]
            doc.pop("document", None)
            if (self.data and self.kind in ("csv", "xlsx") and doc.get("schema")
                    and self.category in {"MISSING_REQUIRED_COLUMNS", "SCHEMA_CHANGED", "PARSER_EXCEPTION",
                                          "DATA_VALIDATION_FAILURE", "UNEXPECTED_RECORD_COUNT", "SOURCE_STALE"}):
                key = f"{prefix}/{doc['checksum']}.{self.kind}"
                self.backend.put(key, self.data)
                doc["document"] = key
        elif self.periods:
            doc["stats"] = _summary(self.periods)
        previous = self.prior.get("good", {})
        collector_id, version = COLLECTORS[self.state]
        evidence = {"state": self.state, "collector_id": collector_id, "version": version,
                    "timestamp": stamp(self.now), "previous_stats": previous.get("stats"),
                    "previous_document": previous.get("document"),
                    "previous_schema": doc.get("expected", previous.get("schema", [])),
                    "current": doc}
        if not self.category:
            evidence["documents"] = self.documents
            evidence["periods"] = self.periods
            evidence["slot"] = stamp(self.scheduled) if self.scheduled else None
        raw = json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()
        key = f"{prefix}/{sha256(raw).hexdigest()}.json"
        self.backend.put(key, raw)
        doc["evidence"] = key
        return key

    def restore(self, key):
        # Recover a validated observation after a process stopped between
        # the immutable snapshot commit and the independent journal update.
        if not key.startswith(f"diagnostics/v1/{self.state}/"):
            raise diagnostics.Failure("INFRASTRUCTURE_ERROR")
        raw = self.backend.get(key)
        if not key.endswith(f"/{sha256(raw).hexdigest()}.json"):
            raise diagnostics.Failure("INFRASTRUCTURE_ERROR")
        payload = json.loads(raw)
        if (payload["state"] != self.state or payload["slot"] != stamp(self.scheduled)
                or payload["current"].get("category")):
            raise diagnostics.Failure("INFRASTRUCTURE_ERROR")
        self.now = datetime.fromisoformat(payload["timestamp"])
        self.sample = {**payload["current"], "evidence": key}
        self.periods = payload["periods"]

    def finish(self):
        if "evidence" not in self.sample or self.category:
            self.stage()
        return observe(self.journal, self.state, self.scheduled, {**self.sample, "periods": self.periods},
                       self.policy, self.now)
