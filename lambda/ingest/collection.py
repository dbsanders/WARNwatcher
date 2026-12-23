"""Source adapters and validation, independent of storage and alert delivery."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests

from ca_xlsx import validate_ca_report
import candidates
import diagnostics
import nc_csv


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    cadence: str
    zone: str
    weekdays: tuple
    check_time: dt.time
    timeout: int
    retries: int
    fixture_only: bool
    filing_date_basis: str = "notice"
    once_daily: bool = False


CA_FILE = "https://edd.ca.gov/siteassets/files/jobs_and_training/warn/warn_report1.xlsx"
NC_PAGE = "https://www.commerce.nc.gov/data-tools-reports/labor-market-data-tools/workforce-warn-reports"
JURISDICTIONS = json.loads(Path(__file__).with_name("jurisdictions.json").read_text())
SCHEDULES = json.loads(Path(__file__).with_name("schedules.json").read_text())


def _source(code, config, *, url=None):
    zone = config["zone"]
    weekdays = tuple(config["weekdays"])
    check = dt.time(config["hour"], config["minute"])
    days = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    frequency = "Daily" if len(weekdays) == 7 else " and ".join(days[i] for i in weekdays)
    region = {"America/New_York": "Eastern", "America/Chicago": "Central",
              "America/Denver": "Mountain", "America/Los_Angeles": "Pacific"}
    display = check.strftime("%I:%M %p" if check.minute else "%I %p").lstrip("0")
    cadence = f"{frequency} at {display} {region[zone]}"
    urls = {"CA": "https://edd.ca.gov/warn", "NC": NC_PAGE, **candidates.URLS}
    if config["fixture_only"] != (code in candidates.URLS and url is None):
        raise ValueError("Fixture classification does not match adapter")
    return Source(JURISDICTIONS[code], url or urls[code], cadence, zone, weekdays, check,
                  config["timeout"], config["retries"], config["fixture_only"],
                  config.get("filing_date_basis", "notice"),
                  once_daily=config.get("once_daily", False) and not config["fixture_only"])


ADAPTERS = {code: _source(code, config) for code, config in SCHEDULES.items()
            if not config.get("collection_only")}
# The offline AL fixture has a different schema and must never select a live URL.
ADAPTERS["AL"] = _source("AL", {**SCHEDULES["AL"], "fixture_only": True, "timeout": 10, "retries": 1})
# Only reviewed adapters are included in the ordinary demo, map and checker.
SOURCES = {code: source for code, source in ADAPTERS.items() if not source.fixture_only}


@dataclass
class Store:
    """A process-local stand-in for raw objects, validated checkpoints and notice history."""
    fixture: bool = False
    raw: dict = field(default_factory=dict)
    checkpoints: dict = field(default_factory=dict)
    notices: dict = field(default_factory=dict)
    history: dict = field(default_factory=dict)
    review: list = field(default_factory=list)
    health: dict = field(default_factory=dict)


def next_check(state, after, *, source=None, after_success=False):
    source = source or ADAPTERS[state]
    zone = ZoneInfo(source.zone)
    local = after.astimezone(zone)
    # A successful once-daily request already used this local calendar day.
    first_day = 1 if source.once_daily and after_success else 0
    for offset in range(first_day, 8):
        day = local.date() + dt.timedelta(days=offset)
        scheduled = dt.datetime.combine(day, source.check_time, zone)
        if day.weekday() in source.weekdays and scheduled > local:
            return scheduled


def public_health(state, store, now=None, *, source=None):
    """Only these fields may reach the public coverage view. A quiet feed is normal."""
    now = now or dt.datetime.now(dt.timezone.utc)
    data = store.health.get(state, {})
    success = data.get("last_success")
    since = success or data.get("monitoring_since") or data.get("last_attempt")
    if data.get("failures", 0) >= 2:
        status = "failing"
    elif since and now > next_check(
        state, dt.datetime.fromisoformat(since), source=source, after_success=bool(success)
    ) + dt.timedelta(hours=2):
        status = "overdue"
    elif not success or data.get("failures"):
        status = "pending"
    else:
        status = "healthy"
    keys = ("last_attempt", "last_success", "last_change", "newest_notice_date", "coverage_start")
    return {"status": status, **{key: data.get(key) for key in keys}}


def _check_url(url, state):
    if state in candidates.URLS and url == candidates.URLS[state]:
        return
    if state == "CA" and url == CA_FILE:
        return
    parsed = urlsplit(url)
    if state == "NC" and parsed.scheme == "https":
        if parsed.fragment or (parsed.query and not (
                parsed.netloc == "files.nc.gov" and re.fullmatch(r"VersionId=[A-Za-z0-9%_.~-]{1,512}", parsed.query))):
            raise ValueError("Unreviewed URL")
        if parsed.netloc == "www.commerce.nc.gov" and (url == NC_PAGE or url.startswith(NC_PAGE + "/")):
            return
        if (parsed.netloc == "files.nc.gov" and parsed.path.startswith("/commerce/")
                and parsed.path.lower().endswith(".csv")):
            return
    raise ValueError("Unreviewed URL")


def public_fetch(url, timeout):
    """Opt-in NC check only. EDD is excluded pending access review."""
    for _ in range(4):
        _check_url(url, "NC")
        with requests.get(url, timeout=timeout, stream=True, allow_redirects=False) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["Location"])
                continue
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("Incomplete source response")
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > 8 * 1024 * 1024:
                    raise ValueError("Source exceeds reviewed size")
            from incidents.evidence import Download
            return Download(data, response)
    raise ValueError("Too many redirects")


def _read(state, fetch, url):
    _check_url(url, state)
    source = ADAPTERS[state]
    return diagnostics.retry(lambda: fetch(url, source.timeout), source.retries)


def _raw(store, data):
    digest = hashlib.sha256(data).hexdigest()
    store.raw[digest] = data
    return digest


def _status(*values):
    marker = r"\b(withdrawn|withdrawal|rescinded|rescission|cancelled|canceled)\b"
    matches = [str(value).strip() for value in values if re.search(marker, value or "", re.I)]
    if any(not re.fullmatch(r"(?:(?:warn )?notice )?" + marker, value, re.I) for value in matches):
        raise diagnostics.Failure("DATA_VALIDATION_FAILURE")
    if matches:
        return "withdrawn"
    return "filed"


def _ca_site(notice):
    site = notice["worksites"][0]
    return (notice["company"].casefold(), site["address"], site["city"], site["county"])


def _replacement(old, new):
    if old["source_notice_number"] or new["source_notice_number"]:
        return old["source_notice_number"] == new["source_notice_number"]
    return any(old[key] and old[key] == new[key] for key in ("notice_date", "received_date", "effective_date"))


def _california(store, fetch, previous, review):
    data = _read("CA", fetch, CA_FILE)
    digest = _raw(store, data)
    if digest == previous.get("digest"):
        return previous, []
    parsed, metadata = validate_ca_report(data, previous)
    # Legacy IDs encode mutable fields. Keep each first ID and match changes
    # only for an unambiguous replacement at the same employer and site.
    rows = []
    for item in parsed:
        raw = json.loads(item.pop("raw_row_json"))
        site = {key: item[key] for key in ("city", "county", "effective_date", "employees_affected")}
        site["address"] = raw.get("address")
        rows.append({
            **item, "worksites": [site], "count_scope": "row",
            "status": _status(raw.get("status"), item["notice_type"]), "source_notice_number": raw.get("warn number"),
            "source_url": CA_FILE, "raw_key": digest, "period": metadata["period"],
        })

    counts = Counter(n["notice_id"] for n in rows)
    unseen = defaultdict(list)
    available = defaultdict(list)
    for old in store.notices.values():
        if old["state"] == "CA" and old["period"] == metadata["period"]:
            available[_ca_site(old)].append(old)
    accepted = []
    for row in rows:
        key = row["notice_id"]
        if counts[key] > 1:
            review.append({"state": "CA", "notice_id": key, "raw_key": digest, "reason": "legacy ID collision"})
            continue
        matches = available[_ca_site(row)]
        exact = next((old for old in matches if old["legacy_id"] == key
                      and old["source_notice_number"] == row["source_notice_number"]), None)
        row["legacy_id"] = key
        if exact:
            row["notice_id"] = exact["notice_id"]
            matches.remove(exact)
            accepted.append(row)
        else:
            unseen[_ca_site(row)].append(row)
    for site, additions in unseen.items():
        missing = available[site]
        for row in additions:
            if len(missing) == len(additions) == 1 and _replacement(missing[0], row):
                row["notice_id"] = missing[0]["notice_id"]
            elif missing or row["notice_id"] in store.notices:
                review.append({"state": "CA", "notice_id": row["notice_id"], "raw_key": digest,
                               "reason": "ambiguous CA change"})
                continue
            accepted.append(row)
    if not accepted:
        raise ValueError("All EDD records require review")
    return {**metadata, "digest": digest, "url": CA_FILE}, accepted


def _north_carolina(store, fetch, year, previous, review, monitor=None):
    index = _read("NC", fetch, NC_PAGE)
    if monitor:
        monitor.document(index, "html", url=NC_PAGE)
    pages = nc_csv.annual_pages(NC_PAGE, index, year, previous)
    checkpoints, updates = {}, []
    for period, url in pages.items():
        page = _read("NC", fetch, url)
        if monitor:
            monitor.document(page, "html", url=url)
        export, expected = nc_csv.export_link(url, page)
        data = _read("NC", fetch, export)
        export = urlsplit(export)._replace(query="", fragment="").geturl()
        if monitor:
            monitor.document(data, "csv", period, export)
        digest = _raw(store, data)
        old = previous.get(period, {})
        if (digest == old.get("digest") and (not expected or expected == old["row_count"])
                and (not monitor or monitor.reused(period))):
            checkpoints[period] = {**old, "url": url, "export": export}
            continue
        conflicts = []
        notices, count = nc_csv.parse_csv(data, period, expected, conflicts)
        review.extend({**record, "raw_key": digest} for record in conflicts)
        if monitor:
            sites = sum(len(n["worksites"]) for n in notices)
            monitor.validated(notices, period, parsed=count, rejected=len(conflicts),
                              duplicates=0 if conflicts else count - sites)
            if conflicts:
                # These are definite conflicting filings, not a statistical
                # warning. A partial export cannot clear an existing incident.
                raise diagnostics.Failure("DATA_VALIDATION_FAILURE")
        if not notices or count < old.get("row_count", 0):
            raise ValueError("Empty or truncated NC export")
        checkpoints[period] = {"url": url, "export": export, "digest": digest, "row_count": count}
        for item in notices:
            item["status"] = _status(item["status"], item["notice_type"], item["layoff_type"])
            prior = store.notices.get(item["notice_id"])
            if prior and len(item["worksites"]) < len(prior["worksites"]) and item["status"] != "withdrawn":
                raise ValueError("NC filing lost a worksite")
            updates.append(({**item, "source_url": url, "raw_key": digest}, bool(old)))
    return checkpoints, updates


def _candidate(state, store, fetch, previous):
    url = candidates.URLS[state]
    data = _read(state, fetch, url)
    digest = _raw(store, data)
    if digest == previous.get("digest"):
        return previous, []
    rows = candidates.parse(state, data)
    if len(rows) < previous.get("row_count", 0):
        raise ValueError("Candidate report shrank")
    return {"digest": digest, "row_count": len(rows)}, [
        ({**item, "source_url": None, "raw_key": digest}, bool(previous)) for item in rows
    ]


def _revision(item, previous, timestamp):
    fields = {k: v for k, v in item.items() if k not in ("notice_id", "source_url", "raw_key", "legacy_id", "period")}
    fingerprint = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    if previous.get("fingerprint") == fingerprint:
        return None
    changes = {key: {"before": previous.get(key), "after": value}
               for key, value in fields.items() if previous and previous.get(key) != value}
    return {
        **item, "fingerprint": fingerprint, "revision": previous.get("revision", 0) + 1,
        "first_seen_at": previous.get("first_seen_at", timestamp),
        "changed_fields": changes,
    }


def source_error(exc):
    """Preserve HTTP status for private diagnostics without URLs, bodies or headers."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        stage = "policy" if getattr(exc, "policy_request", False) else "report"
        return f"HTTPError_{exc.response.status_code}_{stage}"
    return type(exc).__name__


def collect(state, store, *, fetch, now=None, simulate=False, replay=False, monitor=None):
    """Validate all active periods before advancing a state. Only return simulated changes."""
    source = ADAPTERS[state]
    now = now or dt.datetime.now(dt.timezone.utc)
    timestamp = now.isoformat()
    # Historical replays can seed a fresh store. Against an existing baseline
    # they only validate the input, so a replay cannot undo a correction.
    health = {} if replay else store.health.setdefault(state, {})
    health["last_attempt"] = timestamp
    previous = store.checkpoints.get(state, {})
    review, changes = [], []
    try:
        if state == "CA":
            checkpoint, rows = _california(store, fetch, previous, review)
            same_period = bool(previous) and previous["period"] == checkpoint["period"]
            updates = [(row, same_period) for row in rows]
        elif state == "NC":
            year = now.astimezone(ZoneInfo(source.zone)).year
            checkpoint, updates = _north_carolina(store, fetch, year, previous, review, monitor)
        else:
            checkpoint, updates = _candidate(state, store, fetch, previous)
        for row, eligible in updates:
            current = store.notices.get(row["notice_id"], {})
            revision = _revision(row, current, timestamp)
            if revision:
                changes.append((revision, eligible))
    except Exception as exc:
        # One malformed input must not stop another source. Retain the bytes
        # for inspection and leave all validated checkpoints untouched.
        health["failures"] = health.get("failures", 0) + 1
        health["error"] = source_error(exc)
        if monitor:
            monitor.failed(exc)
        return []
    finally:
        for case in review:
            if case not in store.review:
                store.review.append(case)

    if replay and previous:
        return []

    for item, _ in changes:
        store.notices[item["notice_id"]] = item
        store.history.setdefault(item["notice_id"], []).append(item)
    store.checkpoints[state] = checkpoint
    dates = [n["notice_date"] for n in store.notices.values() if n["state"] == state and n["notice_date"]]
    health.update(last_success=timestamp, failures=0, newest_notice_date=max(dates, default=None),
                  coverage_start=min(dates, default=None))
    health.pop("error", None)
    if changes:
        health["last_change"] = timestamp
    return [item for item, eligible in changes if eligible and simulate and not replay]
