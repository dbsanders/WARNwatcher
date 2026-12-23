"""Discover and validate the current agency workbooks. Never open linked letters."""

from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime
import hashlib
from io import BytesIO
import re
from urllib.parse import urljoin, urlsplit
from zipfile import BadZipFile, ZipFile

from bs4 import BeautifulSoup
from openpyxl import load_workbook

from ..common import date, number, record, text
from .locations import place, single_city

URLS = {
    "IA": "https://workforce.iowa.gov/employers/resources/warn",
    "KY": "https://kyworks.ky.gov/Services/Pages/Rapid-Response-Layoffs-and-Closures.aspx",
    "MT": "https://wsd.dli.mt.gov/wioa/related-links/warn-notice-page",
    "NJ": "https://www.nj.gov/labor/business-services/layoffs-and-closing/file-warn-notice/",
    "RI": "https://dlt.ri.gov/employers/worker-adjustment-and-retraining-notification-warn",
}


def _link(code, html, label, path):
    origin = URLS[code]
    found = set()
    for a in BeautifulSoup(html.decode("utf-8-sig"), "html.parser").select("a[href]"):
        if re.search(label, a.get_text(" ", strip=True), re.I):
            url = urljoin(origin, a["href"])
            parts = urlsplit(url)
            if (parts.scheme == "https" and parts.netloc == urlsplit(origin).netloc
                    and re.fullmatch(path, parts.path, re.I)):
                found.add(url)
    if len(found) != 1:
        raise ValueError("Missing or ambiguous WARN workbook link")
    return found.pop()


@contextmanager
def _book(data):
    # These small agency logs should not expand to huge ZIPs or sheets.
    try:
        with ZipFile(BytesIO(data)) as archive:
            if len(archive.infolist()) > 1000 or sum(i.file_size for i in archive.infolist()) > 64 * 1024 * 1024:
                raise ValueError("Workbook exceeds reviewed size")
        book = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
    except BadZipFile as exc:
        raise ValueError("Incomplete workbook") from exc
    try:
        yield book
    finally:
        book.close()


def _rows(sheet, required, aliases=None):
    """Allow title rows and cosmetic spacing changes. Ignore unrelated columns."""
    aliases = aliases or {}
    required = required.split("|")
    columns = {}
    found = False
    # Workbook dimensions can be stale. Read through the actual end of data,
    # keeping a hard row bound and the first 24 columns (Iowa declares 16k).
    sheet.reset_dimensions()
    for n, cells in enumerate(sheet.iter_rows(max_col=24, values_only=True)):
        if n >= 20000:
            raise ValueError("Unexpected report length")
        if not any(text(v) for v in cells):
            continue
        if not columns:
            if n >= 12:
                raise ValueError("Missing workbook header")
            labels = [(text(v) or "").lower() for v in cells]
            labels = [aliases.get(label, label) for label in labels]
            if not all(label in labels for label in required):
                continue
            if any(labels.count(label) != 1 for label in required):
                raise ValueError("Ambiguous workbook header")
            columns = {name: labels.index(name) for name in required}
            continue
        row = {label: cells[i] for label, i in columns.items()}
        if not any(text(v) for v in row.values()):
            raise ValueError("Unexpected workbook row")
        yield row
        found = True
    if not found:
        raise ValueError("Missing workbook header or empty report")


def _annual(book, year, suffix=""):
    for value in (year, year - 1):
        name = f"{value}{suffix}"
        if name not in book.sheetnames:
            raise ValueError("Missing annual WARN tab")
        yield value, book[name]


def _reported(value):
    day = date(value)
    if not day:
        raise ValueError("Missing filing date")
    return day


def _effective(value):
    """Do not manufacture a date out of a range, typo or multiple dates."""
    try:
        return {"effective_date": date(value)}
    except ValueError:
        return {"effective_date_text": text(value)}


def _count(value):
    try:
        return {"employees_affected": number(value)}
    except ValueError:
        # A range, ceiling or distribution by county has no single headcount.
        return {"employees_affected_text": text(value)}


def iowa(get, year):
    url = _link("IA", get(URLS["IA"]), r"\bwarn log\b", r"/media/\d+/download")
    rows = []
    with _book(get(url)) as book:
        for _, sheet in _annual(book, year):
            fields = "company|address|city|county|st|notice type|emp #|notice date|layoff date"
            for r in _rows(sheet, fields, {"address line 1": "address"}):
                filed = _reported(r["notice date"])
                if int(filed[:4]) not in (year, year - 1):
                    raise ValueError("Unexpected Iowa notice period")
                category = text(r["notice type"])
                if not category:
                    raise ValueError("Missing Iowa notice type")
                withdrawn = re.search(r"withdraw|rescind|cancel", category, re.I)
                item = record(
                    r["company"], notice_date=filed, effective_date=r["layoff date"],
                    address=r["address"], **place(r["city"], r["county"]), site_state=text(r["st"]),
                    employees_affected=r["emp #"], notice_type=category,
                    status=category if withdrawn else None, source_url=url,
                )
                if re.search(r"amend|additional employees", category, re.I):
                    item["review_reason"] = "Iowa amendment lacks an explicit original notice identifier"
                rows.append(item)
    return rows


def _kentucky_old(sheet, url):
    # The archive's third header is blank, so it cannot establish a city or county.
    fields = "date received|company name|employees|closure or layoff?|projected date|notice link|notice url"
    items = []
    for row in _rows(sheet, fields):
        if text(row["notice link"]) != "WARN":
            raise ValueError("Unknown Kentucky archive entry")
        link = text(row["notice url"])
        if not link:
            raise ValueError("Missing Kentucky archive reference")
        # Do not expose third-party URLs. They may include temporary tokens.
        ref = hashlib.sha256(link.encode()).hexdigest()
        items.append(record(
            row["company name"], received_date=_reported(row["date received"]),
            employees_affected=row["employees"], notice_type=row["closure or layoff?"],
            effective_date=row["projected date"], source_url=url, key=ref,
        ))
    counts = Counter(row["key"] for row in items)
    for item in items:
        if counts[item["key"]] > 1:
            item["review_reason"] = "Kentucky archive reused an attachment identifier"
    return items


_KY_WORKBOOK = r"/Services/Documents/[^/]+\.xlsx"


def _kentucky_report(get, year, index):
    current = _link("KY", index, r"^WARN Notice Report$", _KY_WORKBOOK)
    items = []
    with _book(get(current)) as book:
        if len(book.worksheets) != 1:
            raise ValueError("Unexpected Kentucky current workbook")
        fields = ("date received|county|company: company name|number of employees affected|"
                  "closure or layoff?|projected date|notice type|notice: notice number")
        for r in _rows(book.worksheets[0], fields):
            ref = text(r["notice: notice number"])
            received = _reported(r["date received"])
            if (text(r["notice type"]) != "WARN Notice" or not re.fullmatch(r"Notice [1-9][0-9]*", ref or "")
                    or int(received[:4]) not in (year - 1, year)):
                raise ValueError("Unrecognized Kentucky report entry")
            items.append(record(
                r["company: company name"], received_date=received, **place(county=r["county"]),
                employees_affected=r["number of employees affected"], notice_type=r["closure or layoff?"],
                effective_date=r["projected date"], source_notice_number=ref, source_url=current,
            ))
    if not any(int(item["received_date"][:4]) == year for item in items):
        raise ValueError("Stale Kentucky report")
    return items


def kentucky_current(get, year):
    """Only the numbered current-year receipts. Do not imply prior-year coverage."""
    items = _kentucky_report(get, year, get(URLS["KY"]))
    seen = set()
    for item in items:
        # Validate even the partial prior December overlap. A reused number
        # across the year boundary must not turn into a new filing.
        ref = item["source_notice_number"]
        if ref in seen:
            raise ValueError("Repeated Kentucky notice number")
        if item["notice_type"] not in (None, "Closure", "Layoff"):
            raise ValueError("Unexpected Kentucky event type")
        seen.add(ref)
    return [item for item in items if int(item["received_date"][:4]) == year]


def kentucky(get, year):
    """Local archive review keeps both years and all disputed overlaps."""
    index = get(URLS["KY"])
    items = _kentucky_report(get, year, index)
    prior = _link("KY", index, r"^Prior Year WARN Notices$", _KY_WORKBOOK)

    # The current report repeats some prior-year receipts. Prefer it only
    # where the combination of company, date and count matches unambiguously.
    with _book(get(prior)) as book:
        if str(year - 1) not in book.sheetnames:
            raise ValueError("Missing Kentucky prior year")
        archive = _kentucky_old(book[str(year - 1)], prior)
    grouped = defaultdict(list)
    for item in items + archive:
        grouped[(item["company"].casefold(), item["received_date"], item["employees_affected"])].append(item)
    for item in archive:
        if int(item["received_date"][:4]) != year - 1:
            raise ValueError("Unexpected Kentucky archive year")
        group = grouped[(item["company"].casefold(), item["received_date"], item["employees_affected"])]
        if len(group) == 2 and group[0]["source_notice_number"]:
            if group[0]["effective_date"] != item["effective_date"]:
                group[0]["archive_effective_date"] = item["effective_date"]
                group[0]["review_reason"] = "Kentucky current and archived dates disagree"
            continue
        items.append(item)
    return items


def montana(get, year, *, reviewed=False):
    # The first fully validated section starts in 2026. Continue to read
    # the last closed year for late filings once both years are in scope.
    first_year = max(2026, year - 1) if reviewed else year - 1
    url = _link("MT", get(URLS["MT"]), rf"WARN Notices.*{year}\b", r"/_docs/wioa/[^/]+\.xlsx")
    rows = []
    period = None
    with _book(get(url)) as book:
        if "WARN" not in book.sheetnames:
            raise ValueError("Missing Montana WARN sheet")
        fields = "year|date of notice|name of company|county|date of impact|number of employees affected"
        for r in _rows(book["WARN"], fields):
            if text(r["year"]):
                heading = number(r["year"])
                if reviewed and period and heading > period:
                    raise ValueError("Montana sections out of order")
                period = heading
            if not period or period > year:
                raise ValueError("Missing or unexpected Montana period")
            if not reviewed and period < first_year:
                continue
            extra = {}
            try:
                filed = _reported(r["date of notice"])
            except ValueError:
                if reviewed and period >= first_year:
                    raise
                # The state has published three-digit years. Preserve as
                # evidence for review instead of padding a digit by guesswork.
                filed = None
                extra.update(notice_date_text=text(r["date of notice"]),
                             review_reason="Montana filing date needs review")
            if period < first_year:
                if filed and int(filed[:4]) >= first_year:
                    raise ValueError("Recent Montana filing under an older heading")
                continue
            if filed and int(filed[:4]) != period:
                raise ValueError("Montana notice year does not match heading")
            impact = _effective(r["date of impact"])
            if reviewed and "effective_date_text" in impact:
                raise ValueError("Montana impact date needs review")
            rows.append(record(
                r["name of company"], **place(county=r["county"]), notice_date=filed, source_url=url,
                report_period=str(period),
                **impact, **_count(r["number of employees affected"]), **extra,
            ))
    if not any(row["notice_date"] and int(row["notice_date"][:4]) == year for row in rows):
        raise ValueError("Stale Montana workbook")
    if reviewed and not any(row["report_period"] == str(first_year) for row in rows):
        raise ValueError("Missing prior Montana section")
    return rows


def montana_current(get, year):
    """Use whole reviewed annual sections, leaving the 2025 log for local review."""
    return montana(get, year, reviewed=True)


def new_jersey(get, year):
    url = _link("NJ", get(URLS["NJ"]), r"WARN Notice Archive.*Excel", r"/labor/assets/PDFs/WARN/[^/]+\.xlsx")
    rows = []
    with _book(get(url)) as book:
        for period, sheet in _annual(book, year, " WARN Notices"):
            for r in _rows(sheet, "company|city|month posted|effective date|workforce affected"):
                month = datetime.strptime(text(r["month posted"]) or "", "%B").month
                location = text(r["city"])
                rows.append(record(
                    r["company"], city=single_city(location), reported_location=location,
                    posting_month=f"{period}-{month:02}",
                    source_url=url, **_effective(r["effective date"]), **_count(r["workforce affected"]),
                ))
    return rows


def _rhode_count(value):
    detail = text(value)
    if detail:
        local = re.fullmatch(r"(\d+) RI-Based Employees?", detail, re.I)
        part = re.fullmatch(r"[\d,]+ Remote Workers \((\d+) from RI\)", detail, re.I)
        if local or part:
            return {"employees_affected": int((local or part)[1]), "employees_affected_text": detail,
                    "count_scope": "state"}
    return _count(value)


def rhode_island(get, year):
    url = _link("RI", get(URLS["RI"]), r"^WARN Report\b", r"/sites/[^?#]+\.xlsx")
    rows = []
    with _book(get(url)) as book:
        for period, sheet in _annual(book, year):
            fields = ("warn date|date received|company name|location of layoffs|"
                      "number affected|effective date|closing yes/no")
            for r in _rows(sheet, fields):
                received = _reported(r["date received"])
                if int(received[:4]) != period:
                    raise ValueError("Unexpected Rhode Island receipt year")
                closing = text(r["closing yes/no"])
                location = text(r["location of layoffs"])
                # The column can describe a state, the entire US, or a city.
                city = re.fullmatch(r"([^,]+), RI", location or "", re.I)
                rows.append(record(
                    r["company name"], received_date=received, notice_date=r["warn date"],
                    reported_location=location, city=single_city(city[1]) if city else None, source_closing=closing,
                    notice_type="Closure" if re.match(r"yes\b", closing or "", re.I) else None,
                    source_url=url, **_effective(r["effective date"]), **_rhode_count(r["number affected"]),
                ))
    return rows
