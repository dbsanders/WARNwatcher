"""Illinois workNet monthly XLSX. Supplemental *deltas* are not new notices."""

from io import BytesIO
import re
from urllib.parse import parse_qs, urljoin, urlsplit
from xml.etree.ElementTree import fromstring
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from ..common import date, number, record, text
from ._document import links

URL = "https://www.illinoisworknet.com/LayoffRecovery/Pages/ArchivedWARNReports.aspx"
_COLUMNS = {"COMPANY NAME", "COMPANY ADDRESS", "CITY, STATE, ZIP", "TYPE OF EVENT", "WARN RECEIVED DATE",
            "FIRST LAYOFF DATE", "ENDING LAYOFF DATE", "WORKERS AFFECTED", "TYPE OF LAYOFF", "COUNTY"}
_SUPPLEMENT_COLUMNS = {"COMPANY NAME", "COMPANY ADDRESS", "SUPP INFORMATION", "INITIAL NOTICE RECEIVED DATE",
                       "SUPP NOTICE RECEIVED DATE", "FIRST LAYOFF DATE", "ENDING LAYOFF DATE",
                       "ADDITIONAL WORKERS AFFECTED"}
_WITHDRAWAL = r"(?:withdrawn|withdrawal|rescinded|rescission|cancelled|canceled|cancellation)"


def _monthly(get, year):
    reports = {}
    for label, url in links(URL, get):
        stamp = re.fullmatch(r"([a-z]+\s+\d{1,2},?\s+20\d\d) WARN", label, re.I)
        if not stamp:
            continue
        if int(stamp[1][-4:]) > year:
            raise ValueError("Future Illinois report")
        if int(stamp[1][-4:]) < year - 1:
            continue
        period = date(stamp[1])[:7]
        parts = urlsplit(url)
        if parts.path.lower() in {"/_layouts/download.aspx", "/_layouts/15/download.aspx"}:
            sources = parse_qs(parts.query).get("SourceUrl", [])
            if len(sources) != 1:
                raise ValueError("Unrecognized Illinois export")
            parts = urlsplit(urljoin(URL, sources[0]))
        if (parts.scheme != "https" or parts.netloc != urlsplit(URL).netloc
                or not parts.path.lower().startswith("/downloadprint/")
                or not parts.path.lower().endswith(".xlsx")
                or reports.setdefault(period, url) != url):
            raise ValueError("Unrecognized Illinois workbook link")
    periods = sorted(reports)[-2:]
    if len(periods) != 2 or periods[-1] < f"{year - 1}-11":
        raise ValueError("Stale or incomplete Illinois archive")
    older, newer = (int(p[:4]) * 12 + int(p[5:]) for p in periods)
    if newer - older != 1:
        raise ValueError("Illinois archive skipped a reporting month")
    return [(period, reports[period]) for period in periods]


def _split_worksites(count, counties, effective):
    # Excel's Total Impacted omits multiline text cells even when they
    # contain a separate headcount for each county. Reconcile numeric cells
    # independently and only add site figures with a one-to-one mapping.
    figures = (text(count) or "").split()
    if len(figures) < 2:
        return number(count), {}
    places = re.split(r"\s{2,}|\n", (counties or "").strip())
    if len(figures) != len(places) or len(set(places)) != len(places) or not all(places):
        raise ValueError("Ambiguous Illinois site headcounts")
    sites = [{"county": place, "city": None, "address": None, "employees_affected": number(figure),
              "effective_date": effective} for place, figure in zip(places, figures)]
    return sum(s["employees_affected"] for s in sites), {"worksites": sites, "count_scope": "site"}


def _exact_date(value):
    # The archive also reports month-only estimates and windows such as
    # "4/1-14/25". Preserve the text without inventing a day.
    if isinstance(value, str):
        value = text(value) or ""
        if re.search(r"about|within|w/in", value, re.I):
            return None
        if re.fullmatch(r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\.? 20\d\d", value, re.I):
            return None
        window = re.fullmatch(r"(\d{1,2})/(\d{1,2})-(\d{1,2})/(\d{2}|20\d\d)", value)
        if window:
            month, first, last, year = window.groups()
            if date(f"{month}/{first}/{year}") > date(f"{month}/{last}/{year}"):
                raise ValueError("Reversed Illinois date window")
            return None
    return date(value)


def _withdrawn(value):
    label = (text(value) or "").rstrip(".").casefold()
    if not re.search(r"\b" + _WITHDRAWAL + r"\b", label):
        return False
    if re.fullmatch(r"(?:(?:warn )?(?:notice|filing) (?:has been |was |is )?)?" + _WITHDRAWAL, label):
        return True
    raise ValueError("Ambiguous Illinois withdrawal")


def _worker_delta(value):
    value = text(value)
    if not value:
        return None
    if not re.fullmatch(r"-?\d+", value):
        raise ValueError("Unrecognized Illinois worker delta")
    return int(value)


def _layout(payload):
    # Streaming data_only worksheets omit row visibility and SUM formulas.
    # Check these separately before excluding any archived template rows.
    with ZipFile(BytesIO(payload)) as archive:
        sheets = [name for name in archive.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)]
        if len(sheets) != 1 or sum(entry.file_size for entry in archive.infolist()) > 2 * 1024 * 1024:
            raise ValueError("Unexpected Illinois workbook layout or size")
        xml = archive.read(sheets[0])
    if b"<!DOCTYPE" in xml:
        raise ValueError("Unexpected Illinois XML declaration")
    sheet = fromstring(xml)
    hidden = {int(row.attrib["r"]) for row in sheet.iterfind("{*}sheetData/{*}row")
              if row.get("hidden") in ("1", "true")}
    formulas = {cell.attrib["r"]: cell.findtext("{*}f") for cell in sheet.iterfind("{*}sheetData/{*}row/{*}c")
                if cell.find("{*}f") is not None}
    return hidden, formulas


def _read_supplements(values, period, hidden, formulas):
    supplements = []
    declared = False
    for index, cells in values:
        if index in hidden and any(map(text, cells)):
            raise ValueError("Hidden Illinois supplemental header")
        if "SUPPLEMENTAL NOTICES" in cells:
            declared = True
            continue
        if not any(map(text, cells)):
            continue
        fields = [(text(c) or "").upper().rstrip(":").replace("INTIAL", "INITIAL") for c in cells]
        if any(fields.count(name) != 1 for name in _SUPPLEMENT_COLUMNS):
            raise ValueError("Illinois supplemental columns changed")
        column = get_column_letter(fields.index("ADDITIONAL WORKERS AFFECTED") + 1)
        first_hidden = None
        visible = []
        for index, cells in values:
            row = dict(zip(fields, cells))
            if "Total Impacted" in cells:
                if index in hidden:
                    # The April worksheet keeps a draft total above the published one.
                    continue
                if first_hidden:
                    formula = formulas.get(f"{column}{index}") or ""
                    total = re.fullmatch(rf"SUM\({column}(\d+):{column}(\d+)\)", formula)
                    if (not total or int(total[2]) >= first_hidden or
                            any(not int(total[1]) <= position <= int(total[2]) for position in visible)):
                        raise ValueError("Illinois subtotal does not exclude hidden supplements")
                delta = _worker_delta(row["ADDITIONAL WORKERS AFFECTED"])
                if delta != sum(s["worker_delta"] or 0 for s in supplements):
                    raise ValueError("Illinois supplemental total does not reconcile")
                return supplements
            if not any(text(row[field]) for field in _SUPPLEMENT_COLUMNS - {"COMPANY ADDRESS"}):
                continue
            if index in hidden:
                first_hidden = first_hidden or index
                continue
            if first_hidden:
                raise ValueError("Hidden rows inside Illinois supplemental table")
            delta = _worker_delta(row["ADDITIONAL WORKERS AFFECTED"])
            if not text(row["COMPANY NAME"]):
                if text(row["SUPP NOTICE RECEIVED DATE"]) or delta is not None:
                    raise ValueError("Missing Illinois supplemental employer")
                continue
            visible.append(index)
            stamp = date(row["SUPP NOTICE RECEIVED DATE"])
            if not stamp or stamp[:7] != period:
                raise ValueError("Invalid Illinois supplement date")
            initial = date(row["INITIAL NOTICE RECEIVED DATE"])
            if not initial or initial > stamp:
                raise ValueError("Invalid Illinois original receipt date")
            start = _exact_date(row["FIRST LAYOFF DATE"])
            end = _exact_date(row["ENDING LAYOFF DATE"])
            supplemental = {
                "company": text(row["COMPANY NAME"]), "address": text(row["COMPANY ADDRESS"]),
                "initial": initial, "received": stamp, "worker_delta": delta,
                "start": start, "end": end, "withdrawn": _withdrawn(row["SUPP INFORMATION"]),
            }
            if not start and text(row["FIRST LAYOFF DATE"]):
                supplemental["reported_start"] = text(row["FIRST LAYOFF DATE"])
            if not end and text(row["ENDING LAYOFF DATE"]):
                supplemental["reported_end"] = text(row["ENDING LAYOFF DATE"])
            supplements.append(supplemental)
        raise ValueError("Missing Illinois supplemental total")
    if declared:
        raise ValueError("Missing Illinois supplemental table")
    return supplements


def _read_sheet(sheet, period, url, hidden, formulas):
    values = enumerate(sheet.values, 1)
    _, columns = next(values, (0, ()))
    header = [(text(cell) or "").rstrip(":").upper() for cell in columns]
    if not _COLUMNS.issubset(header) or any(header.count(name) != 1 for name in _COLUMNS):
        raise ValueError("Illinois columns changed")
    filings = []
    numeric_total = 0
    for index, cells in values:
        data = dict(zip(header, cells))
        if "Total Layoff Events" in cells and "Total Impacted" in cells:
            if (not filings or number(cells[cells.index("Total Layoff Events") + 1]) != len(filings)
                    or number(data["WORKERS AFFECTED"]) != numeric_total):
                raise ValueError("Illinois primary totals do not reconcile")
            break
        if not any(map(text, cells)):
            continue
        if index in hidden:
            # October 2025 contains a hidden address fragment below the final employer.
            if all(not text(cell) or key == "COMPANY ADDRESS" for key, cell in zip(header, cells)):
                continue
            raise ValueError("Hidden Illinois primary row needs review")
        received = date(data["WARN RECEIVED DATE"])
        if not received or received[:7] != period:
            raise ValueError("Illinois report period mismatch")
        effective = _exact_date(data["FIRST LAYOFF DATE"])
        end = _exact_date(data["ENDING LAYOFF DATE"])
        raw_count = data["WORKERS AFFECTED"]
        affected, extra = _split_worksites(raw_count, data["COUNTY"], effective)
        if isinstance(raw_count, (int, float)):
            numeric_total += affected
        location = text(data["CITY, STATE, ZIP"])
        city = re.fullmatch(r"([^,]+),\s*IL\s+\d{5}(?:-\d+)?", location or "", re.I)
        event = text(data["TYPE OF EVENT"])
        filings.append(record(data["COMPANY NAME"], received_date=received, effective_date=effective,
                              effective_end_date=end, city=city[1] if city else None,
                              reported_location=location, address=data["COMPANY ADDRESS"],
                              county=None if extra else data["COUNTY"],
                              reported_start=text(data["FIRST LAYOFF DATE"]) if not effective else None,
                              reported_end=text(data["ENDING LAYOFF DATE"]) if not end else None,
                              employees_affected=affected, reported_type=event,
                              notice_type="Closure" if (event or "").lower() == "closing" else event,
                              layoff_type=data["TYPE OF LAYOFF"], report_period=period, source_url=url, **extra))
    else:
        raise ValueError("Missing Illinois primary totals")
    return filings, _read_supplements(values, period, hidden, formulas)


def collect(get, year):
    notices, review = [], []
    for period, url in _monthly(get, year):
        payload = get(url)
        hidden, formulas = _layout(payload)
        workbook = load_workbook(BytesIO(payload), read_only=True, data_only=True, keep_links=False)
        try:
            if len(workbook.worksheets) != 1:
                raise ValueError("Illinois workbook needs review")
            rows, amendments = _read_sheet(workbook.active, period, url, hidden, formulas)
        finally:
            workbook.close()
        notices.extend(rows)
        for amendment in amendments:
            matches = [n for n in notices if (n["company"], n["address"], n["received_date"])
                       == (amendment["company"], amendment["address"], amendment["initial"])]
            if amendment["address"] and len(matches) == 1:
                # Do not apply a signed difference to a potentially revised base.
                # Preserve the original figure and separate supplemental evidence.
                match = matches[0]
                match.setdefault("supplements", []).append(amendment)
                if amendment["withdrawn"]:
                    match["status"] = "withdrawn"
            else:
                review.append(record(amendment["company"], received_date=amendment["initial"],
                                     address=amendment["address"], report_period=period, source_url=url,
                                     supplemental=amendment, review_reason="Unlinked Illinois supplement"))
    return notices + review
