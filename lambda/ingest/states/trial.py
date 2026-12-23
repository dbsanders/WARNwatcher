"""Convert reviewed state rows into the shared immutable notice history."""

from collections import Counter, defaultdict
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit

from collection import _raw, _revision, source_error
from .registry import TRIALS


def _encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(obj):
    return hashlib.sha256(_encode(obj)).hexdigest()


def _location(row):
    fields = ("address", "city", "county", "reported_location", "reported_city", "reported_address",
              "source_location", "workforce_area", "reported_zip")
    return tuple(" ".join((row.get(k) or "").casefold().split()) for k in fields)


def _employer(row):
    return row["company"].casefold(), _location(row)


def _dates(row):
    return tuple(row.get(key) for key in
                 ("notice_date", "received_date", "effective_date", "posted_date", "posting_month"))


def _identity(row):
    if row.get("source_notice_number"):
        return ("number", row["source_notice_number"])
    if row.get("key"):
        return ("reference", row["key"])
    return ("derived", _employer(row), _dates(row), row.get("report_period"))


def _period(row):
    if value := row.get("report_period"):
        if not re.fullmatch(r"20\d\d(?:-(?:0[1-9]|1[012]))?", str(value)):
            raise ValueError("Unrecognized reporting period")
        return str(value)
    when = (row["notice_date"] or row["received_date"] or row.get("posted_date")
            or row.get("posting_month") or row.get("processed_date"))
    return when[:4] if when else "undated"


def _validate_window(counts, previous):
    # A rolling series may drop old periods when publishing a new one. Never
    # infer a withdrawal from a missing record or accept an unexplained shrink.
    old = previous.get("periods", {})
    latest = max((p for p in counts if p != "undated"), default="")
    prior_latest = max((p for p in old if p != "undated"), default="")
    for period, count in old.items():
        if period in counts and counts[period] >= count:
            continue
        if (period != "undated" and period not in counts and latest > prior_latest
                and all(p > period for p in counts if p != "undated")):
            continue
        raise ValueError("Agency report lost rows or periods")


# Whole agency labels only. Neither the size of a layoff nor "no recall"
# establishes its duration. Leave notes, reductions and mixed events alone.
_EVENT_ALIASES = {
    "large layoff - 10 or more workers": "layoff",
    "small layoff 1 - 10 workers": "layoff",
    "mass layoff - no recall": "layoff",
    "mass layoff- no recall": "layoff",
    "mass-layoff - no recall": "layoff",
    "mass layoff - temporary": "temporary layoff",
}
_EVENT = re.compile(
    r"(?:(temporary|permanent) )?"
    r"((?:(?:site|plant) )?(?:closing|closure)|(?:mass )?layoff)"
    r"(?: (temporary|permanent))?")


def _normalize_event(row):
    reported = row.get("notice_type")
    kind = (reported or "").casefold().replace("–", "-")
    if kind in {"closure", "site closure", "layoff"}:
        return
    match = _EVENT.fullmatch(_EVENT_ALIASES.get(kind, kind))
    if not match:
        return
    prefix, event, suffix = match.groups()
    row["reported_type"] = row.get("reported_type") or reported
    duration = prefix or suffix
    if duration:
        declared = (row.get("layoff_type") or "").strip().casefold()
        if any(value and value != duration for value in (suffix, declared)):
            row["review_reason"] = row.get("review_reason") or "Conflicting reported duration"
            return
        row["layoff_type"] = duration.title()
    row["notice_type"] = "Layoff" if event.endswith("layoff") else "Closure"


def _prepare(adapter, row):
    output = dict(row)
    url = output.get("source_url") or adapter.url
    adapter.check(url)
    if any(re.search(r"token|signature|password|credential|^sig$|^key$", key, re.I)
           for key in parse_qs(urlsplit(url).query)):
        raise ValueError("Private source attribution")
    _normalize_event(output)
    output.update(state=adapter.code, source_url=url)
    output.setdefault("count_scope", "row")
    if "worksites" not in output:
        fields = ("city", "county", "address", "employees_affected", "effective_date")
        output["worksites"] = [{k: row.get(k) for k in fields}]
    if not isinstance(output["worksites"], list) or not output["worksites"]:
        raise ValueError("Missing worksite data")
    output["worksites"] = sorted(output["worksites"], key=_encode)
    return output


def _reconcile(adapter, store, rows, report_key, timestamp, review):
    grouped = defaultdict(dict)
    # A corrected date changes the derived key. Link later copies to the
    # retained original ID, even when that employer has several past filings.
    aliases = {_digest(_identity(old)): old["notice_id"] for old in store.notices.values()
               if old["state"] == adapter.code and _identity(old)[0] == "derived"}
    for index, raw in enumerate(rows):
        row = _prepare(adapter, raw)
        identity = _identity(row)
        natural = _digest(identity)
        notice_id = aliases.get(natural, f"{adapter.code}-{natural}")
        row.update(notice_id=notice_id, raw_key=report_key)
        grouped[notice_id][_digest(row)] = (row, index)

    def hold(row, index, reason):
        review.append({"state": adapter.code, "notice_id": row["notice_id"], "raw_key": report_key,
                       "row": index, "reason": reason})

    # Where there is no agency identifier, match a changed date only if one
    # old row disappeared and one arrived with another corroborating date.
    missing, added = defaultdict(list), defaultdict(list)
    for old in store.notices.values():
        if old["state"] == adapter.code and old["notice_id"] not in grouped and _identity(old)[0] == "derived":
            missing[_employer(old)].append(old)
    accepted = []
    for notice_id, distinct in grouped.items():
        for row, index in distinct.values():
            reason = row.pop("review_reason", None)
            if reason or len(distinct) > 1:
                hold(row, index, reason or "Conflicting rows under one source identity")
            elif (notice_id in store.notices and
                  store.notices[notice_id]["company"].casefold() != row["company"].casefold()):
                hold(row, index, "Same identifier assigned to a different employer")
            elif notice_id not in store.notices and _identity(row)[0] == "derived":
                added[_employer(row)].append((row, index))
            else:
                accepted.append(row)
    for employer, new in added.items():
        old = missing[employer]
        for row, index in new:
            # A new report year is independent of an expired dataset.
            candidates = [item for item in old if _period(item)[:4] == _period(row)[:4]]
            if candidates:
                if len(candidates) != 1 or len(new) != 1 or not any(
                        a and a == b for a, b in zip(_dates(row)[:4], _dates(candidates[0])[:4])):
                    hold(row, index, "Ambiguous change without a source identifier")
                    continue
                row["notice_id"] = candidates[0]["notice_id"]
            accepted.append(row)
    if not accepted:
        raise ValueError("No unambiguous filings")
    return [change for row in accepted
            if (change := _revision(row, store.notices.get(row["notice_id"], {}), timestamp))]


def collect(state, store, *, fetch, now, simulate=False, report_reader=None):
    """Use the established store and health contract. Never queue email."""
    adapter = TRIALS[state]
    timestamp = now.isoformat()
    health = store.health.setdefault(state, {})
    health["last_attempt"] = timestamp
    previous = store.checkpoints.get(state, {})
    requests = {}
    review = []

    def get(url, data=None):
        adapter.check(url, post=data is not None)
        if adapter.mode != "public" and (url != adapter.url or data is not None):
            raise ValueError("Unexpected file or browser request")
        key = _digest([url, data])
        if key not in requests:
            if len(requests) >= adapter.request_limit:
                raise ValueError("Exceeded state request limit")
            content = fetch(url, data=data)
            if not isinstance(content, bytes) or not content or len(content) > 16 * 1024 * 1024:
                raise ValueError("Invalid agency payload size")
            requests[key] = _raw(store, content)
            if sum(len(store.raw[key]) for key in requests.values()) > 60 * 1024 * 1024:
                raise ValueError("Exceeded state payload limit")
        return store.raw[requests[key]]

    try:
        rows = (report_reader or adapter.collect)(get, now.year)
        if not rows or not requests:
            raise ValueError("No source records")
        periods = Counter(_period(row) for row in rows)
        _validate_window(periods, previous)
        report = _raw(store, _encode(requests))
        changes = _reconcile(adapter, store, rows, report, timestamp, review)
        checkpoint = {"digest": report, "periods": dict(periods), "rows": len(rows),
                      "requests": len(requests), "review": len(review)}
    except Exception as exc:
        health.update(failures=health.get("failures", 0) + 1, error=source_error(exc))
        return []
    finally:
        for case in review:
            if case not in store.review:
                store.review.append(case)

    for change in changes:
        store.notices[change["notice_id"]] = change
        store.history.setdefault(change["notice_id"], []).append(change)
    store.checkpoints[state] = checkpoint
    dates = [n["notice_date"] for n in store.notices.values() if n["state"] == state and n["notice_date"]]
    health.update(last_success=timestamp, failures=0, newest_notice_date=max(dates, default=None),
                  coverage_start=min(dates, default=None))
    health.pop("error", None)
    if changes:
        health["last_change"] = timestamp
    return []
