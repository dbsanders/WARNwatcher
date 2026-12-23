"""Project newly filed rows into a single, stable subscriber event per employer, state and filing day."""
import datetime as dt
import hashlib
import json
import re
from collections import defaultdict
from zoneinfo import ZoneInfo

from collection import SCHEDULES
from filing_keys import APPROVED, company_key


def _day(row):
    basis = SCHEDULES[row["state"]].get("filing_date_basis", "notice")
    if row["state"] == "CA":
        return row.get("notice_date") or row.get("received_date")
    return row.get("notice_date" if basis == "notice" else "received_date")


def _key(row):
    return row["state"], company_key(row["company"]), _day(row)


def _sites(rows):
    sites = {}
    for row in rows:
        for site in row.get("worksites") or [row]:
            data = {k: site.get(k) for k in ("address", "city", "county", "employees_affected", "effective_date")}
            if row.get("raw_row_json") and row["state"] == "CA":
                data["address"] = json.loads(row["raw_row_json"]).get("address")
            if not any(data[k] for k in ("address", "city", "county")):
                # A region or group of cities is different from an employer's
                # contact address. Never present a contact as an affected site.
                data["reported_location"] = site.get("reported_location") or row.get("reported_location")
            identity = tuple(str(v if v is not None else "").casefold().strip() for v in data.values())
            sites[identity] = data
    return [sites[key] for key in sorted(sites)]


def _filed(row):
    raw = json.loads(row["raw_row_json"]) if row.get("raw_row_json") else {}
    description = " ".join(str(v or "") for v in (row.get("notice_type"), row.get("source_status"),
                                                  raw.get("status"), raw.get("notice type")))
    return (row.get("status", "filed") == "filed" and row.get("revision", 1) == 1
            and not row.get("changed_fields") and not row.get("review_reason")
            and not re.search(r"\b(withdraw\w*|resciss\w*|rescind\w*|cancel\w*|amend\w*|correct\w*|revised|supplement\w*)\b",
                              description, re.I))


def _id(key):
    digest = hashlib.sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()
    return f"{key[0]}-filing-{digest}"


def group_id(row):
    return _id(_key(row))


def _event(key, rows):
    state, _, day = key
    sites = _sites(rows)
    # Some feeds repeat company-wide totals or omit the site breakdown entirely.
    # Only sum distinct, identified sites with a count for each.
    locations = {tuple(str(s[k] or "").strip().casefold() for k in ("address", "city", "county")) for s in sites}
    total = rows[0].get("employees_affected") if len(rows) == 1 else None
    if (len(rows) > 1 and all(r.get("count_scope", "row") in ("site", "row") for r in rows)
            and len(locations) == len(sites) and all(any(location) for location in locations)
            and all(s["employees_affected"] is not None for s in sites)):
        total = sum(s["employees_affected"] for s in sites)
    event = {"notice_id": _id(key), "state": state, "company": rows[0]["company"],
             "status": "filed", "revision": 1, "filing_date": day, "worksites": sites,
             "employees_affected": total, "source_url": rows[0].get("source_url")}
    for field in ("received_date", "notice_date", "effective_date", "notice_type", "layoff_type"):
        values = {r.get(field) for r in rows}
        event[field] = values.pop() if len(values) == 1 else None
    numbers = sorted({str(r["source_notice_number"]) for r in rows if r.get("source_notice_number")})
    if numbers:
        event["source_notice_number"] = ", ".join(numbers)
    sources = sorted({r["source_url"] for r in rows if r.get("source_url")})
    if len(sources) > 1:
        event["source_urls"] = sources
    labels = sorted({r["notice_type"] for r in rows if r.get("notice_type")})
    if len(labels) > 1:
        event["notice_type"] = " / ".join(labels)
    if len(json.dumps(event).encode()) > 240 * 1024:
        raise ValueError("Filing exceeds safe notification size")
    return event


def new_filings(state, previous, rows, since, now):
    """Skip baselines, late locations, amendments, invalid dates and pre-launch backfills."""
    if state not in APPROVED or not previous or not since:
        return []
    start = dt.date.fromisoformat(since)
    today = now.astimezone(ZoneInfo(SCHEDULES[state]["zone"])).date()
    known = {_key(row) for row in previous}
    known_ids = {row["notice_id"] for row in previous}
    groups = defaultdict(list)
    for row in rows:
        if row["state"] != state:
            raise ValueError("Wrong filing state")
        key = _key(row)
        if key not in known and key[1] and key[2] and start <= dt.date.fromisoformat(key[2]) <= today:
            groups[key].append(row)
    return [_event(key, sorted(group, key=lambda r: r["notice_id"])) for key, group in sorted(groups.items())
            if all(r["notice_id"] not in known_ids and _filed(r) for r in group)]
