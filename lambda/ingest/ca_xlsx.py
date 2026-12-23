"""California EDD's XLSX layout and legacy ID format, independent of AWS."""

import datetime as dt
import hashlib
import html
import io
import json
import re
from typing import Any, Dict, List, Optional

from openpyxl import load_workbook

import repair_formats


def normalize_header(value: Any) -> str:
    return str(value or "").strip().lower().replace("\n", " ")


def parse_date(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, (int, float)):
        # Excel serial date (1900 date system). Keep values in a sensible range only.
        if 1 <= int(value) <= 80000:
            try:
                excel_epoch = dt.datetime(1899, 12, 30)
                return (excel_epoch + dt.timedelta(days=float(value))).date().isoformat()
            except (OverflowError, ValueError):
                pass
    text = str(value).strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%B %d, %Y"):
        try:
            return dt.datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    if text.isdigit():
        serial = int(text)
        if 1 <= serial <= 80000:
            try:
                excel_epoch = dt.datetime(1899, 12, 30)
                return (excel_epoch + dt.timedelta(days=serial)).date().isoformat()
            except (OverflowError, ValueError):
                pass
    return text


def parse_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(str(value).replace(",", "").strip())
    except ValueError:
        return None


def find_col(row: Dict[str, Any], aliases: List[str]) -> Any:
    for alias in aliases:
        if alias in row:
            return row[alias]
    return None


def choose_data_sheet(workbook: Any) -> Any:
    # CA WARN workbook commonly has an index page first and detailed data in another sheet.
    for ws in workbook.worksheets:
        sheet_name = normalize_header(ws.title)
        if "detailed warn report" in sheet_name or "detailed" in sheet_name:
            return ws

    # Fallback: find first sheet that appears to contain the company header.
    for ws in workbook.worksheets:
        for row in ws.iter_rows(min_row=1, max_row=20, values_only=True):
            normalized = [normalize_header(v) for v in row]
            if any("company" in h or "employer" in h for h in normalized):
                return ws

    return workbook.active


def build_notice_id(notice: Dict[str, Any]) -> str:
    key_parts = [
        str(notice.get("state") or ""),
        str(notice.get("company") or ""),
        str(notice.get("notice_date") or ""),
        str(notice.get("city") or ""),
        str(notice.get("employees_affected") or ""),
        str(notice.get("effective_date") or ""),
    ]
    raw = "|".join(key_parts).lower().encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


COMPANY = ["employer", "employer name", "company", "business name"]
COUNT = ["number of employees", "employees", "employees affected", "affected workers", "no. of employees"]
NOTICE_DATE = ["notice date", "received date", "date received"]
EFFECTIVE_DATE = ["layoff date", "effective date", "closure date", "effective  date"]


def header_row(rows):
    """Match the same header row in diagnostics and the existing parser."""
    for idx, row in enumerate(rows):
        if idx >= 15:
            break
        normalized = [normalize_header(v) for v in row]
        if any("employer" in h or "company" in h for h in normalized):
            return idx, normalized
    return None, []


def parse_ca_xlsx(content: bytes, *, strict: bool = False) -> List[Dict[str, Any]]:
    wb = load_workbook(io.BytesIO(content), data_only=True)
    ws = choose_data_sheet(wb)

    rows = list(ws.iter_rows(values_only=True))
    header_idx, headers = header_row(rows)
    headers = repair_formats.resolve("CA", headers)

    if strict:
        required = [COMPANY, COUNT, NOTICE_DATE, EFFECTIVE_DATE, ["city", "county", "county/parish", "address"]]
        if any(not set(headers).intersection(group) for group in required):
            raise ValueError("Missing EDD headers")
        named = [h for h in headers if h]
        # Competing spellings of one field can silently change the legacy
        # notice ID. A received date is distinct from a notice date.
        singular = [COMPANY, COUNT, EFFECTIVE_DATE, ["received date", "date received"],
                    ["county", "county/parish"], ["layoff/ closure", "layoff/closure", "layoff / closure"]]
        if len(set(named)) != len(named) or any(len(set(named).intersection(group)) > 1 for group in singular):
            raise ValueError("Ambiguous EDD headers")
        # Recent EDD files declare the final row in the title above the table.
        extent = re.search(r"through [A-Z]+(\d+)", str(rows[0][0]), re.I)
        if extent and (int(extent[1]) > len(rows) or not any(rows[int(extent[1]) - 1])):
            raise ValueError("Truncated EDD table")
    if header_idx is None:
        return []

    notices: List[Dict[str, Any]] = []
    for row in rows[header_idx + 1 :]:
        values = list(row)
        if not any(v not in (None, "") for v in values):
            continue

        raw_row: Dict[str, Any] = {}
        for i, h in enumerate(headers):
            if h:
                raw_row[h] = values[i] if i < len(values) else None

        company = find_col(raw_row, COMPANY)
        if strict and not str(company or "").strip():
            raise ValueError("Missing EDD employer")
        if not company:
            continue

        notice = {
            "state": "CA",
            "company": html.unescape(str(company).strip()),
            "city": str(find_col(raw_row, ["city"]) or "").strip() or None,
            "county": str(find_col(raw_row, ["county", "county/parish"]) or "").strip() or None,
            "notice_type": str(find_col(raw_row, ["layoff/ closure", "layoff/closure", "layoff / closure"]) or "").strip() or None,
            "employees_affected": parse_int(find_col(raw_row, COUNT)),
            "notice_date": parse_date(find_col(raw_row, NOTICE_DATE)),
            "effective_date": parse_date(find_col(raw_row, EFFECTIVE_DATE)),
            "raw_row_json": json.dumps(raw_row, default=str),
        }
        notice["notice_id"] = build_notice_id(notice)
        if strict:
            notice["received_date"] = parse_date(find_col(raw_row, ["received date", "date received"]))
            notice["processed_date"] = parse_date(raw_row.get("processed date"))
            # Do not substitute the received date for missing notice dates in new records.
            notice["notice_date"] = parse_date(raw_row.get("notice date"))
            for key in ("notice_date", "received_date", "processed_date", "effective_date"):
                if (notice[key] or "").lower() in ("", "unknown", "n/a", "tbd", "-"):
                    notice[key] = None
                else:
                    dt.date.fromisoformat(notice[key])
            if not any(notice[k] for k in ("notice_date", "received_date", "processed_date")):
                raise ValueError("Missing EDD filing date")
            raw_count = find_col(raw_row, COUNT)
            count = "" if raw_count is None else str(raw_count).strip().lower()
            if notice["employees_affected"] is None and count not in ("", "n/a", "unknown", "tbd", "-"):
                raise ValueError("Unrecognized EDD count")
            if notice["employees_affected"] is not None and not re.fullmatch(r"[0-9]+|[0-9]{1,3}(,[0-9]{3})+", count):
                raise ValueError("Invalid EDD count")
        notices.append(notice)

    return notices


def validate_ca_report(content: bytes, previous: dict) -> tuple[list, dict]:
    notices = parse_ca_xlsx(content, strict=True)
    if not notices:
        raise ValueError("Empty EDD workbook")

    # Only a verified change of fiscal period can explain a shrinking file.
    dates = [item["processed_date"] for item in notices]
    period = None
    if all(dates):
        processed = [dt.date.fromisoformat(date) for date in dates]
        periods = {date.year if date.month >= 7 else date.year - 1 for date in processed}
        if len(periods) != 1:
            raise ValueError("Mixed EDD fiscal periods")
        period = periods.pop()
    old_period = previous.get("period")
    rollover = period and old_period and period == old_period + 1
    if old_period and (not period or period < old_period):
        raise ValueError("Stale EDD workbook")
    if not rollover and len(notices) < previous.get("row_count", 0):
        raise ValueError("EDD report shrank unexpectedly")
    return notices, {"period": period, "row_count": len(notices)}
