"""Fixture-only Alabama CSV, Texas JSON and Iowa XLSX adapters.

These single-site contracts use synthetic fields. Before enabling a source,
confirm its schema, completeness (including pagination), identifier stability,
reporting periods and count scope against approved samples. The Texas row key
identifies a fixture record only. Reject missing identities and conflicting rows.
"""

import csv
import datetime as dt
from io import BytesIO, StringIO
import json
import re
from zipfile import BadZipFile

from openpyxl import load_workbook


URLS = {code: f"fixture://{code}" for code in ("AL", "TX", "IA")}
_COMMON = {
    "Notice Number": "key", "City": "city", "County": "county", "Address": "address",
    "Notice Date": "notice_date", "Effective Date": "effective_date", "Status": "status",
    "Duration": "layoff_type",
}
_SCHEMAS = {
    "AL": {**_COMMON, "Company": "company", "Received Date": "received_date",
           "Event": "notice_type", "Employees Affected": "employees_affected"},
    "IA": {**_COMMON, "Employer": "company", "Date Received": "received_date",
           "Layoff or Closure": "notice_type", "Workers": "employees_affected"},
    "TX": {":id": "key", "employer": "company", "city": "city", "county": "county",
           "address": "address", "notice_date": "notice_date", "received_date": "received_date",
           "entry_date": "processed_date", "effective_date": "effective_date", "status": "status",
           "event": "notice_type", "duration": "layoff_type", "workers": "employees_affected"},
}


def _distinct_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field in candidate report")
    return result


def _table(state, rows):
    headers = next(rows, ())
    if set(headers) != _SCHEMAS[state].keys() or len(headers) != len(set(headers)):
        raise ValueError("Unexpected candidate headers")
    for row in rows:
        yield dict(zip(headers, row, strict=True))


def _rows(state, data):
    if state == "TX":
        records = json.loads(data, object_pairs_hook=_distinct_fields)
        if not isinstance(records, list):
            raise ValueError("Expected a JSON array")
        yield from records
    elif state == "AL":
        if not data.endswith(b"\n"):
            raise ValueError("Incomplete CSV")
        yield from _table(state, csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True))
    else:
        try:
            book = load_workbook(BytesIO(data), read_only=True)
        except BadZipFile as exc:
            raise ValueError("Incomplete workbook") from exc
        try:
            if "WARN Log" not in book.sheetnames:
                raise ValueError("Missing WARN Log sheet")
            yield from _table(state, book["WARN Log"].values)
        finally:
            book.close()


def _text(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Expected text")
    value = value.strip()
    return None if value.lower() in ("", "n/a", "unknown", "tbd", "-") else value


def _date(state, value):
    if state == "IA" and isinstance(value, dt.date):
        return value.date().isoformat() if isinstance(value, dt.datetime) else value.isoformat()
    text = _text(value)
    if not text:
        return None
    if state == "TX":
        return dt.datetime.fromisoformat(text).date().isoformat()
    return dt.datetime.strptime(text, "%m/%d/%Y").date().isoformat()


def _count(value):
    text = str(value) if type(value) is int else _text(value)
    if text is None:
        return None
    if not re.fullmatch(r"[0-9]+|[0-9]{1,3}(,[0-9]{3})+", text):
        raise ValueError("Invalid employee count")
    return int(text.replace(",", ""))


def parse(state: str, data: bytes) -> list[dict]:
    schema = _SCHEMAS[state]
    filings = {}
    for record in _rows(state, data):
        if not isinstance(record, dict) or record.keys() != schema.keys():
            raise ValueError("Unexpected candidate fields")
        row = {}
        for field, name in schema.items():
            value = record[field]
            if name.endswith("_date"):
                row[name] = _date(state, value)
            elif name == "employees_affected":
                row[name] = _count(value)
            else:
                row[name] = _text(value)

        key = row.pop("key")
        if not key or not row["company"] or not (row["notice_date"] or row["received_date"]):
            raise ValueError("Incomplete candidate filing")
        status = (row["status"] or "").lower()
        if status not in ("filed", "withdrawn", "rescinded", "cancelled", "canceled"):
            raise ValueError("Unrecognized filing status")
        row.update(state=state, notice_id=f"{state}-{key}", source_notice_number=None if state == "TX" else key,
                   status="filed" if status == "filed" else "withdrawn", count_scope="site")
        row["worksites"] = [{k: row[k] for k in ("city", "county", "address", "effective_date", "employees_affected")}]
        if filings.setdefault(key, row) != row:
            raise ValueError("Ambiguous candidate identity")
    if not filings:
        raise ValueError("Empty candidate report")
    return list(filings.values())
