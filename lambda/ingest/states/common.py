"""Narrow field conversions shared by locally evaluated WARN adapters."""

import datetime as dt
import math
import re
import unicodedata

_UNKNOWN = {"", "-", "–", "—", "n/a", "n.a.", "na", "tbd", "unknown", "not provided", "not reported"}


def text(value):
    if value is None:
        return None
    result = " ".join(unicodedata.normalize("NFC", str(value)).split())
    return None if result.casefold() in _UNKNOWN else result


def date(value):
    """Return a calendar date. Leave months, ranges and free text to the adapter."""
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    value = text(value)
    if not value:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}(?:[T ]|$)", value):
        return dt.datetime.fromisoformat(value).date().isoformat()
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y", "%Y/%m/%d",
                "%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y"):
        try:
            return dt.datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError("Invalid or imprecise source date")


def number(value):
    """Accept plain nonnegative headcounts. Ranges must not become point estimates."""
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    value = text(value)
    if not value:
        return None
    if not re.fullmatch(r"[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+", value):
        raise ValueError("Invalid or imprecise source count")
    return int(value.replace(",", ""))


def record(company, *, notice_date=None, received_date=None, effective_date=None, processed_date=None,
           city=None, county=None, address=None, employees_affected=None, notice_type=None,
           layoff_type=None, status=None, source_notice_number=None, source_url=None, key=None, **extra):
    """One agency row. Preserve optional provenance fields, including partial dates."""
    company = text(company)
    if not company or len(company) > 1000:
        raise ValueError("Missing or malformed employer")
    marker = text(status)
    withdrawn = re.search(r"\b(?:withdrawn|withdrawal|rescinded|rescission|cancelled|canceled)\b",
                          marker or "", re.I)
    if withdrawn and re.search(r"\b(?:no|not|never|unless|may|possible|possibly|pending)\b", marker, re.I):
        extra["review_reason"] = "Ambiguous source status"
        withdrawn = False
    if marker and marker.casefold() not in {"filed", "withdrawn"}:
        extra.setdefault("source_status", marker)
    return {
        **extra, "company": company, "source_notice_number": text(source_notice_number),
        "notice_date": date(notice_date), "received_date": date(received_date),
        "effective_date": date(effective_date), "processed_date": date(processed_date),
        "city": text(city), "county": text(county), "address": text(address),
        "employees_affected": number(employees_affected), "notice_type": text(notice_type),
        "layoff_type": text(layoff_type), "status": "withdrawn" if withdrawn else "filed",
        "key": text(key), "source_url": text(source_url),
    }
