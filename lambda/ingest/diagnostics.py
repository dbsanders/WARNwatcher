"""Offline collector diagnostics. No storage, publication, or implicit HTTP calls."""

import base64
import csv
import datetime as dt
from decimal import Decimal
from email.utils import parsedate_to_datetime
import hashlib
from io import BytesIO, StringIO
import json
import random
import re
import socket
import ssl
import time
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile
import zlib

import requests

try:
    from botocore.exceptions import BotoCoreError, ClientError
    _AWS_ERRORS = (BotoCoreError, ClientError)
except ImportError:
    # The standalone source review environment needs no AWS SDK.
    _AWS_ERRORS = ()


# Summary text is safe to send to the administrator. Never include source text,
# a response body, exception details or the URL from a failed request.
SUMMARY = {
    "HTTP_TIMEOUT": "The agency request timed out.",
    "HTTP_404": "The agency report could not be found.",
    "HTTP_403": "The agency denied access. Review its access policy.",
    "HTTP_429": "The agency limited the request rate.",
    "HTTP_5XX": "The agency returned a server error.",
    "DNS_ERROR": "The agency hostname could not be resolved.",
    "TLS_ERROR": "The secure connection to the agency failed.",
    "UNEXPECTED_CONTENT_TYPE": "The downloaded file did not match the expected format.",
    "EMPTY_DOCUMENT": "The agency returned an empty report.",
    "DOCUMENT_CORRUPT": "The downloaded report was incomplete or damaged.",
    "MISSING_REQUIRED_COLUMNS": "The report is missing required columns.",
    "SCHEMA_CHANGED": "The report structure has changed.",
    "PARSER_EXCEPTION": "The collector could not parse the report.",
    "UNEXPECTED_RECORD_COUNT": "The report has an unexpected number of records.",
    "DATA_VALIDATION_FAILURE": "One or more records failed validation.",
    "SOURCE_RELOCATED": "The agency link is missing or points outside the approved source.",
    "SOURCE_STALE": "The agency returned an older reporting period.",
    "MISSED_COLLECTION": "A scheduled check did not run on time.",
    "AUTHENTICATION_REQUIRED": "The agency requires sign-in.",
    "CAPTCHA_DETECTED": "The agency requires a human verification step.",
    "INFRASTRUCTURE_ERROR": "The collector encountered a service or infrastructure error.",
    "UNKNOWN": "The collector encountered an unclassified error.",
}
CATEGORIES = frozenset(SUMMARY)
TRANSIENT = frozenset({"HTTP_TIMEOUT", "HTTP_429", "HTTP_5XX", "DNS_ERROR"})
STRUCTURAL = frozenset({"MISSING_REQUIRED_COLUMNS", "SCHEMA_CHANGED", "SOURCE_RELOCATED"})
# A candidate for investigation still requires the controller's explicit
# evidence, incident, state and budget checks before any automated repair.
REPAIRABLE = STRUCTURAL | {"HTTP_404", "UNEXPECTED_CONTENT_TYPE", "PARSER_EXCEPTION"}


class Failure(ValueError):
    """A closed category and generic explanation, independent of source content."""

    def __init__(self, category):
        self.category = category if isinstance(category, str) and category in CATEGORIES else "UNKNOWN"
        super().__init__(SUMMARY[self.category])


# Match only trusted, literal diagnostics from installed parsers. A random text
# exception that happens to mention columns or HTTP status is not evidence.
_PARSER_ERRORS = {
    "MISSING_REQUIRED_COLUMNS": {"Missing EDD headers", "Unexpected NC headers", "Missing NC count scope"},
    "SCHEMA_CHANGED": {"Ambiguous EDD headers", "Ambiguous collector headers", "Missing WARN Log sheet",
                       "Unexpected candidate headers", "Unexpected candidate fields",
                       "Duplicate field in candidate report"},
    "EMPTY_DOCUMENT": {"Empty EDD workbook", "Empty candidate report"},
    "DOCUMENT_CORRUPT": {"Truncated EDD table", "Truncated NC final row", "Truncated NC row",
                         "Incomplete source response", "Incomplete agency response", "Incomplete CSV",
                         "Incomplete workbook", "Source exceeds reviewed size", "Agency response too large"},
    "SOURCE_RELOCATED": {"Ambiguous NC annual links", "NC current annual page missing", "Expected one NC CSV export",
                         "Unreviewed URL", "Too many redirects", "Too many agency redirects"},
    "SOURCE_STALE": {"Stale EDD workbook"},
    "UNEXPECTED_RECORD_COUNT": {"EDD report shrank unexpectedly", "Incomplete NC export",
                                "Empty or truncated NC export", "NC filing lost a worksite",
                                "Candidate report shrank", "Agency report lost rows or periods"},
    "DATA_VALIDATION_FAILURE": {"Missing EDD employer", "Missing EDD filing date", "Unrecognized EDD count",
                                "Invalid EDD count", "All EDD records require review", "Mixed EDD fiscal periods",
                                "Invalid NC filing", "Invalid NC count", "Invalid employee count",
                                "No unambiguous filings", "day is out of range for month", "month must be in 1..12"},
    "INFRASTRUCTURE_ERROR": {"Invalid source snapshot digest", "Missing source snapshot", "Invalid source snapshot",
                             "Invalid collector configuration", "Unapproved collector alias",
                             "Invalid collector validation threshold"},
    "HTTP_403": {"Agency disallows this path"},
}


def _barrier(prefix):
    # Agency sites often include login links or CAPTCHA scripts in a footer.
    # Require evidence of an actual interstitial or credential prompt.
    if re.search(rb"verify (?:that )?you(?: are|'re) (?:a )?human|complete (?:the )?captcha|"
                 rb"cf_chl_opt|<(?:title|h1)\b[^>]*>\s*(?:just a moment|captcha|human verification)", prefix, re.I):
        return "CAPTCHA_DETECTED"
    if re.search(rb"authentication required|sign in to continue|<(?:title|h1)\b[^>]*>\s*(?:sign in|log in|login)\b|"
                 rb"<input\b[^>]*\btype\s*=\s*['\"]?password\b", prefix, re.I):
        return "AUTHENTICATION_REQUIRED"
    if re.search(rb"<(?:title|h1)\b[^>]*>\s*(?:access denied|forbidden)\b", prefix, re.I):
        return "HTTP_403"
    return None


def _http(response):
    # A requests.Response evaluates false for HTTP failures. Never truth-test
    # it or start a second read of a streaming response just to diagnose it.
    content = getattr(response, "_content", None)
    if isinstance(content, bytes) and (barrier := _barrier(content[:32768])):
        return barrier
    code = getattr(response, "status_code", None)
    if not isinstance(code, int):
        return "UNKNOWN"
    if 500 <= code <= 599:
        return "HTTP_5XX"
    if 300 <= code <= 399 or code == 410:
        return "SOURCE_RELOCATED"
    return {401: "AUTHENTICATION_REQUIRED", 403: "HTTP_403", 404: "HTTP_404",
            408: "HTTP_TIMEOUT", 429: "HTTP_429"}.get(code, "UNKNOWN")


def _connection_error(exc):
    # requests wraps urllib3 and socket exceptions, sometimes via .reason.
    stack = [exc]
    seen = set()
    while stack and len(seen) < 12:
        error = stack.pop()
        if not isinstance(error, BaseException) or id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(error, (ssl.SSLError, requests.exceptions.SSLError)):
            return "TLS_ERROR"
        if isinstance(error, (socket.gaierror, socket.herror)):
            return "DNS_ERROR"
        if isinstance(error, (TimeoutError, requests.Timeout)):
            return "HTTP_TIMEOUT"
        stack.extend((error.__cause__, error.__context__, getattr(error, "reason", None), *error.args[:2]))
    return "INFRASTRUCTURE_ERROR"


def classify(exc):
    """Return only a fixed category. AWS service errors are never agency errors."""
    if isinstance(exc, Failure):
        return exc.category if exc.category in CATEGORIES else "UNKNOWN"
    if isinstance(exc, _AWS_ERRORS):
        return "INFRASTRUCTURE_ERROR"
    if isinstance(exc, requests.HTTPError):
        return _http(exc.response)
    if isinstance(exc, requests.TooManyRedirects):
        return "SOURCE_RELOCATED"
    if isinstance(exc, (TimeoutError, requests.Timeout)):
        return "HTTP_TIMEOUT"
    if isinstance(exc, (requests.ConnectionError, ConnectionError, socket.gaierror, socket.herror, ssl.SSLError)):
        return _connection_error(exc)
    if isinstance(exc, (BadZipFile, ParseError, csv.Error, json.JSONDecodeError, UnicodeDecodeError,
                        requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError)):
        return "DOCUMENT_CORRUPT"
    if isinstance(exc, (OSError, MemoryError)):
        return "INFRASTRUCTURE_ERROR"
    if isinstance(exc, ValueError) and len(exc.args) == 1 and isinstance(exc.args[0], str):
        for category, messages in _PARSER_ERRORS.items():
            if exc.args[0] in messages:
                return category
        # CA and NC call the standard date parsers before normalized-row checks.
        if (exc.args[0].startswith("Invalid isoformat string:")
                or exc.args[0].endswith("does not match format '%m/%d/%Y'")):
            return "DATA_VALIDATION_FAILURE"
    if isinstance(exc, (ValueError, TypeError, LookupError, ArithmeticError)):
        return "PARSER_EXCEPTION"
    return "UNKNOWN"


def _retry_after(exc, now):
    headers = getattr(getattr(exc, "response", None), "headers", {})
    raw = next((v for k, v in headers.items() if k.lower() == "retry-after"), None)
    if raw is None:
        return 0
    try:
        value = str(raw).strip()
        if re.fullmatch(r"[0-9]+", value):
            return int(value)
        date = parsedate_to_datetime(value)
        return max(0, (date - now()).total_seconds())
    except (TypeError, ValueError, OverflowError):
        # A malformed delay must not lead to an early retry.
        return float("inf")


def retry(operation, retries, *, sleep=time.sleep, jitter=random.random,
          now=lambda: dt.datetime.now(dt.timezone.utc), max_delay=8):
    """Call a permitted idempotent read. A longer Retry-After defers to a later run."""
    if type(retries) is not int or retries < 0 or not 0 < max_delay <= 60:
        raise ValueError("Invalid retry limits")
    remaining = min(retries, 3)
    for attempt in range(remaining + 1):
        try:
            return operation()
        except Exception as exc:
            category = classify(exc)
            if (category == "HTTP_5XX" and isinstance(exc, requests.HTTPError)
                    and exc.response.status_code not in {500, 502, 503, 504}):
                raise
            reset = (category == "INFRASTRUCTURE_ERROR"
                     and isinstance(exc, (ConnectionError, requests.ConnectionError))
                     and not isinstance(exc, requests.exceptions.ProxyError))
            if attempt == remaining or (category not in TRANSIENT and not reset):
                raise
            wait = _retry_after(exc, now)
            if wait > max_delay:
                raise
            delay = min(max_delay, 0.5 * 2**attempt + 0.25 * jitter())
            sleep(max(wait, delay))


_MIME = {
    "xlsx": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/zip",
             "application/vnd.ms-excel", "application/x-zip-compressed"},
    "xls": {"application/vnd.ms-excel", "application/x-msexcel"},
    "csv": {"text/csv", "application/csv", "text/plain", "application/vnd.ms-excel"},
    "html": {"text/html", "application/xhtml+xml", "application/vnd.ms-excel"},
    "pdf": {"application/pdf", "application/x-pdf"},
    "json": {"application/json", "text/json", "text/plain", "application/geo+json"},
}
_MAX_BYTES = 16 * 1024 * 1024


def _xlsx(data):
    """Validate the OOXML container without extracting files or evaluating cells."""
    with ZipFile(BytesIO(data)) as archive:
        files = archive.infolist()
        names = set(archive.namelist())
        if (len(files) > 1000 or len(files) != len(names)
                or sum(f.file_size for f in files) > 64 * 1024 * 1024
                or any(f.flag_bits & 1 for f in files)
                or not {"[Content_Types].xml", "xl/workbook.xml"} <= names
                or not any(n.startswith("xl/worksheets/") and n.endswith(".xml") for n in names)
                or archive.testzip() is not None):
            raise Failure("DOCUMENT_CORRUPT")


def _csv(data):
    rows = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    first = next(rows, [])
    if len(first) < 2:
        if any(mark in data[:8192] for mark in (b";", b"\t", b"|")):
            raise Failure("SCHEMA_CHANGED")
        raise Failure("UNEXPECTED_CONTENT_TYPE")
    for row in rows:
        if row and len(row) != len(first):
            raise Failure("DOCUMENT_CORRUPT")


def inspect_document(data, kind, content_type=None):
    """Fail before the state parser sees an obvious error page or broken payload.

    Accept missing/generic media labels when the bytes match. Parsers remain
    responsible for particular columns, sheets, report years and page counts.
    """
    kind = kind.lower().lstrip(".")
    if kind not in _MIME:
        raise Failure("UNEXPECTED_CONTENT_TYPE")
    if not isinstance(data, bytes) or len(data) > _MAX_BYTES:
        raise Failure("DOCUMENT_CORRUPT")
    if not data.removeprefix(b"\xef\xbb\xbf").strip():
        raise Failure("EMPTY_DOCUMENT")
    prefix = data[:32768].removeprefix(b"\xef\xbb\xbf").lstrip()
    markup = prefix.startswith(b"<")
    if markup and (barrier := _barrier(prefix)):
        raise Failure(barrier)
    mime = (content_type or "").partition(";")[0].strip().lower()
    if mime not in {"", "application/octet-stream", "binary/octet-stream"} | _MIME[kind]:
        raise Failure("UNEXPECTED_CONTENT_TYPE")
    if markup != (kind == "html"):
        raise Failure("UNEXPECTED_CONTENT_TYPE")
    try:
        if kind == "xlsx":
            _xlsx(data)
        elif kind == "xls":
            if not data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")) or len(data) < 512:
                raise Failure("DOCUMENT_CORRUPT")
        elif kind == "pdf":
            if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
                raise Failure("DOCUMENT_CORRUPT")
        elif b"\x00" in data:
            raise Failure("DOCUMENT_CORRUPT")
        elif kind == "csv":
            _csv(data)
        elif kind == "json":
            decoded = json.loads(data)
            if not isinstance(decoded, (list, dict)):
                raise Failure("UNEXPECTED_CONTENT_TYPE")
            if not decoded:
                raise Failure("EMPTY_DOCUMENT")
        elif kind == "html":
            # NC tests and some agency responses are legitimate HTML snippets.
            if not re.search(rb"<(?:!doctype html|html|body|a|table|tbody|div|main)\b", prefix, re.I):
                raise Failure("UNEXPECTED_CONTENT_TYPE")
            if re.search(rb"<html\b", prefix, re.I) and not re.search(rb"</html\s*>", data[-4096:], re.I):
                raise Failure("DOCUMENT_CORRUPT")
    except Failure:
        raise
    except (BadZipFile, EOFError, OSError, RuntimeError, ValueError, csv.Error, zlib.error):
        raise Failure("DOCUMENT_CORRUPT") from None


# Percentages are whole percentage points. A reporting window of zero leaves
# period selection to the caller (e.g. one California fiscal workbook).
DEFAULT_THRESHOLDS = {
    "min_year": 1988,
    "filing_future_days": 366,
    "effective_future_days": 1826,
    "max_employees": 5_000_000,
    "min_baseline": 5,
    "drop_percent": 20,
    "missing_percent": 10,
    "rejected_percent": 10,
    "duplicate_percent": 10,
    "rolling_days": 0,
    "required_fields": (),
}
STATE_THRESHOLDS = {}
_MAX_HISTORY = 4096
_FILING_DATES = ("notice_date", "received_date", "processed_date", "posted_date")
_IMPACT_DATES = ("effective_date", "effective_end_date", "effective_end", "closing_date", "closing_end")


def _limits(state, overrides):
    limits = {**DEFAULT_THRESHOLDS, **STATE_THRESHOLDS.get(state, {}), **(overrides or {})}
    for key, value in limits.items():
        if key == "required_fields":
            supported = _FILING_DATES + _IMPACT_DATES + ("source_notice_number", "employees_affected", "notice_type")
            if not isinstance(value, (tuple, list)) or any(name not in supported for name in value):
                raise ValueError("Invalid collector validation threshold")
            continue
        if (key not in DEFAULT_THRESHOLDS or type(value) is not int or value < 0
                or (key.endswith("_percent") and not 1 <= value <= 100)
                or (key in {"min_year", "max_employees", "min_baseline"} and not value)):
            raise ValueError("Invalid collector validation threshold")
    return limits


def _count(value):
    # DynamoDB returns Decimal, including for whole values written as int.
    if isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value():
        value = int(value)
    if type(value) is not int or value < 0:
        raise Failure("DATA_VALIDATION_FAILURE")
    return value


def _validate_fields(row, today, limits):
    if not isinstance(row, dict):
        raise Failure("DATA_VALIDATION_FAILURE")
    count = row.get("employees_affected")
    if count is not None and _count(count) > limits["max_employees"]:
        raise Failure("DATA_VALIDATION_FAILURE")
    for field in _FILING_DATES + _IMPACT_DATES:
        raw = row.get(field)
        if raw is None:
            continue
        try:
            day = dt.date.fromisoformat(raw)
        except (TypeError, ValueError):
            raise Failure("DATA_VALIDATION_FAILURE") from None
        maximum = limits["filing_future_days" if field in _FILING_DATES else "effective_future_days"]
        if day.isoformat() != raw or day.year < limits["min_year"] or (day - today).days > maximum:
            raise Failure("DATA_VALIDATION_FAILURE")
    for start, end in (("effective_date", "effective_end_date"), ("effective_date", "effective_end"),
                       ("closing_date", "closing_end")):
        if row.get(start) and row.get(end) and row[start] > row[end]:
            raise Failure("DATA_VALIDATION_FAILURE")


def _filing(state, row, today, limits):
    _validate_fields(row, today, limits)
    company = row.get("company")
    key = row.get("notice_id")
    if (not isinstance(company, str) or company.strip().casefold() in {"", "-", "n/a", "unknown", "not provided"}
            or not isinstance(key, str) or not key.strip() or row.get("state", state) != state):
        raise Failure("DATA_VALIDATION_FAILURE")
    for field in limits["required_fields"]:
        if row.get(field) is None or not str(row[field]).strip():
            raise Failure("DATA_VALIDATION_FAILURE")
    sites = row.get("worksites")
    if "worksites" in row:
        if not isinstance(sites, list) or not sites:
            raise Failure("DATA_VALIDATION_FAILURE")
        for site in sites:
            _validate_fields(site, today, limits)
    reported = next((row[k] for k in _FILING_DATES if row.get(k)), None)
    if state == "CA" and not any(row.get(k) for k in _FILING_DATES[:3]):
        raise Failure("DATA_VALIDATION_FAILURE")
    day = dt.date.fromisoformat(reported).toordinal() if reported else 0
    return hashlib.sha256(f"{state}\0{key}".encode()).digest()[:12], day


def _pack_history(filings):
    # Fixed 15-byte entries (96-bit id hash + 3-byte day). The smallest hashes
    # give a stable sample independent of the source's sort order. No names.
    return base64.b64encode(b"".join(
        key + filings[key].to_bytes(3) for key in sorted(filings)[:_MAX_HISTORY]
    )).decode("ascii")


def _prior_history(previous, cutoff):
    data = previous.get("history", "")
    if not isinstance(data, str) or len(data) > 20 * _MAX_HISTORY:
        raise Failure("INFRASTRUCTURE_ERROR")
    try:
        packed = base64.b64decode(data, validate=True)
    except ValueError:
        raise Failure("INFRASTRUCTURE_ERROR") from None
    if len(packed) % 15:
        raise Failure("INFRASTRUCTURE_ERROR")
    return {packed[i:i+12] for i in range(0, len(packed), 15)
            if int.from_bytes(packed[i+12:i+15]) >= cutoff}


def _rate_change(count, total, old_count, old_total, percent):
    # Integer comparison avoids float rounding and keeps DynamoDB values exact.
    return 100 * (count * old_total - old_count * total) >= percent * total * old_total


def analyze(state, notices, previous, now, *, period=None, rejected=0, parsed=None,
            duplicates=None, thresholds=None):
    """Validate one complete reporting window *before* publishing or committing.

    Use the prior successful result for that window, not all stored notices.
    Rejected and duplicate counts refer to the parser's decisions. A row count
    can exceed the number of accepted filings because one notice may list
    many locations. Never infer duplication just from that difference.
    """
    limits = _limits(state, thresholds)
    today = now.date() if isinstance(now, dt.datetime) else now
    if period is not None:
        period = str(period)
        if not re.fullmatch(r"\d{4}(?:-(?:0[1-9]|1[0-2]))?", period):
            raise Failure("DATA_VALIDATION_FAILURE")
    previous = previous or {}
    old_period = str(previous["period"]) if previous.get("period") is not None else None
    if period != old_period:
        if old_period and (not period or period < old_period):
            raise Failure("SOURCE_STALE")
        previous = {}

    filings = {}
    submitted = 0
    newest = None
    for row in notices:
        key, day = _filing(state, row, today, limits)
        submitted += 1
        filings[key] = max(day, filings.get(key, 0))
        if row.get("notice_date") and (not newest or row["notice_date"] > newest):
            newest = row["notice_date"]
    if not filings:
        raise Failure("UNEXPECTED_RECORD_COUNT")
    rejected = _count(rejected)
    parsed = submitted + rejected if parsed is None else _count(parsed)
    accepted = len(filings)
    duplicates = submitted - accepted if duplicates is None else _count(duplicates)
    if parsed < submitted or rejected > parsed or duplicates > parsed:
        raise Failure("DATA_VALIDATION_FAILURE")

    rolling = limits["rolling_days"]
    cutoff = today.toordinal() - rolling + 1 if rolling else 0
    # Compare stored samples with *all* current IDs, not just the next sample.
    # New arrivals moving the sample boundary do not count as disappearances.
    prior_ids = _prior_history(previous, cutoff)
    missing = len(prior_ids - filings.keys())
    baseline = len(prior_ids) if rolling else int(previous.get("accepted", 0))
    minimum = limits["min_baseline"]
    reasons = []
    if baseline >= minimum and (baseline - accepted) * 100 >= baseline * limits["drop_percent"]:
        reasons.append("record_decrease")
    if len(prior_ids) >= minimum and missing * 100 >= len(prior_ids) * limits["missing_percent"]:
        reasons.append("historical_disappearance")
    prior_total = max(1, int(previous.get("parsed", 0)))
    for name, count, threshold in (("rejected", rejected, "rejected_percent"),
                                   ("duplicates", duplicates, "duplicate_percent")):
        if parsed >= minimum and _rate_change(
                count, parsed, int(previous.get(name, 0)), prior_total, limits[threshold]):
            reasons.append(name)
    warnings = []
    if "record_decrease" in reasons or "historical_disappearance" in reasons:
        warnings.append("UNEXPECTED_RECORD_COUNT")
    if "rejected" in reasons or "duplicates" in reasons:
        warnings.append("DATA_VALIDATION_FAILURE")
    return {
        "parsed": parsed, "accepted": accepted, "rejected": rejected, "duplicates": duplicates,
        "newest_notice_date": newest, "period": period, "history": _pack_history(filings),
        "history_sampled": accepted > _MAX_HISTORY, "missing_count": missing,
        "warnings": warnings, "warning_reasons": reasons,
    }
