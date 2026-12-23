"""Local PDF imports only for agencies that cannot currently be polled.

These readers accept summary tables and reject unsupported column layouts.
An ambiguous Nevada date is held for review without a guessed date type.
They never follow individual employee letters. See docs/state-reports.md.
"""

import calendar
import re

from ..common import date, number, record, text
from ..sheets.locations import place
from ._document import pages


URLS = {
    "LA": "https://www.laworks.net/downloads/downloads_wfd.asp",
    "MN": "https://mn.gov/deed/business/layoff-resources/",
    "MS": "https://mdes.ms.gov/information-center/warn-information/",
    "NM": "https://www.dws.nm.gov/Rapid-Response",
    "NV": "https://detr.nv.gov/Page/WARN",
}


def _table(page, title, fields, row_start):
    lines = [line.strip() for line in page.extract_text(extraction_mode="layout").splitlines() if line.strip()]
    first = next((i for i, line in enumerate(lines) if re.match(row_start, line, re.I)), None)
    if first is None:
        raise ValueError("Empty or unsupported PDF report")
    heading = " ".join(" ".join(lines[:first]).upper().split())
    match = re.search(title, heading)
    if not match or any(label not in heading for label in fields):
        raise ValueError("Report layout or column names changed")
    return match, lines[first:]


def _period(raw, year):
    if int(raw) > year or int(raw) < 2000:
        raise ValueError("Unexpected report year")
    return raw


def _louisiana(doc, year):
    result = []
    for i, page in enumerate(doc, 1):
        title, lines = _table(page, r"(20\d\d) WARN NOTICES", ("COMPANY NAME", "ADDRESS", "NOTICE",
                              "LAYOFF", "AFFECTED", "INDUSTRY"), r".+\s{2,}.+\s{2,}\d{1,2}/\d{1,2}/")
        period = _period(title[1], year)
        if f"Page {i} of {len(doc)}" not in lines:
            raise ValueError("Louisiana report page mismatch")
        for line in lines:
            if line.startswith(("Page ", "This page was last updated")):
                continue
            company, address, filed, effective, count, industry = re.split(r"\s{2,}", line)
            if not date(filed) or not text(address):
                raise ValueError("Incomplete Louisiana row")
            result.append(record(company, address=address, notice_date=filed, effective_date=effective,
                                 employees_affected=count, industry=industry, report_period=period))
    return result


def _new_mexico(doc, year):
    notices = []
    for page in doc:
        title, lines = _table(page, r"(20\d\d) WARN", ("NOTICE DATE", "JOB SITE NAME", "COUNTY NAME",
                              "WDA NAME", "TOTAL LAYOFF", "LAYOFF DATE", "RECEIVED", "CITY NAME"), r"\d{1,2}/")
        period = _period(title[1], year)
        for line in lines:
            if re.fullmatch(r"Page \d+(?: of \d+)?", line):
                continue
            fields = re.split(r"\s{2,}", line)
            if len(fields) == 7 and date(fields[4]) and date(fields[5]) and re.search(r"[A-Za-z]", fields[3]):
                # A blank headcount disappears from layout extraction.
                fields.insert(4, None)
            filed, company, county, region, count, effective, received, city = fields
            if not date(filed):
                raise ValueError("Missing New Mexico filing date")
            notices.append(record(company, notice_date=filed, received_date=received, city=city,
                                  county=county, effective_date=effective, employees_affected=count,
                                  reporting_region=region, report_period=period))
    return notices


def _nevada(doc, year):
    if len(doc) != 1:
        raise ValueError("Review multipage Nevada master report")
    title, lines = _table(doc[0], r"(20\d\d) WARN NOTICES", ("RECEIVED", "EFFECTIVE DATE", "TYPE",
                          "AFFECTED", "EMPLOYER", "CITY", "COUNTY", "NOTIFICATION"), r"(?:\d{1,2}/|NR\b)")
    period = _period(title[1], year)
    notices = []
    for line in lines:
        values = re.split(r"\s{2,}", line)
        unassigned_date = None
        if len(values) == 7 and values[1].lower() in ("layoff", "closure"):
            # A blank cell disappears in this representation. Do not guess
            # which of the two date columns the printed value belongs to.
            unassigned_date = date(values[0])
            values[:1] = [None, None]
        received, effective, action, count, company, city, county, flag = values
        if flag.upper() in {"NON-WARN", "NON WARN"}:
            continue
        if flag.upper() != "WARN" or action.lower() not in {"layoff", "closure"}:
            raise ValueError("Unconfirmed Nevada classification")
        receipt = None if received == "NR" else date(received)
        impact = None if effective == "NR" else date(effective)
        if not receipt and not impact and not unassigned_date:
            raise ValueError("Undated Nevada notice")
        reason = None
        if unassigned_date:
            reason = "Ambiguous Nevada date"
        elif receipt and receipt[:4] != period:
            # A prior-year receipt may be legitimate. Do not silently correct
            # it to the year printed above the table or send a new alert.
            reason = "Nevada receipt outside annual report year"
        notices.append(record(company, received_date=receipt, effective_date=impact, **place(city, county),
                              source_received_text=received, effective_date_text=effective,
                              employees_affected=None if count == "NR" else count,
                              notice_type=action, count_scope="row", report_period=period,
                              unassigned_date=unassigned_date, review_reason=reason))
    return notices


def _mississippi(doc, year):
    notices = []
    summary = None
    for page in doc:
        title, lines = _table(page, r"(FIRST|SECOND|THIRD|FOURTH) QUARTER .{0,3}PROGRAM YEAR (20\d\d)",
                              ("MISSISSIPPI", "DATE OF NOTICE", "COMPANY NAME", "CITY", "COUNTY", "WORKFORCE",
                               "EVENT NUMBER", "NAICS", "ACTION", "AFFECTED", "REASON"), r"\d{1,2}/")
        report_year = int(_period(title[2], year))
        start_month = {"FIRST": 7, "SECOND": 10, "THIRD": 1, "FOURTH": 4}[title[1]]
        period = f"{report_year + int(start_month < 7):04d}-{start_month:02d}"
        for line in lines:
            if summary is not None:
                if re.match(r"^WARN\s+\d+", line, re.I):
                    summary = [number(v) for v in line.split()[1:]]
                continue
            if "Types of Notices" in line:
                summary = []
                continue
            if re.match(r"^(January|April|July|October)\b", line, re.I):
                continue
            filed, employer, city, county, area, event, industry, action, count, when, reason = re.split(r"\s{2,}", line)
            if re.match(r"NON[- ]WARN\b", reason, re.I):
                continue
            if not re.match(r"WARN\b", reason, re.I) or not date(filed):
                raise ValueError("Missing explicit Mississippi WARN designation")
            if not re.fullmatch(r"RR-MS-\d{4}-\d+", event) or number(count) is None:
                raise ValueError("Invalid Mississippi event number")
            notices.append(record(employer, source_notice_number=event, city=city, county=county,
                                  notice_date=filed, effective_date=when, employees_affected=count,
                                  notice_type=action, report_period=period))
    if not summary or summary != [len(notices), sum(n["employees_affected"] for n in notices)]:
        raise ValueError("Mississippi WARN summary does not reconcile")
    return notices


# The older report uses Month and the newer one uses RR Start Date. Both
# retain the same order around WARN Act, including a separate receipt date.
_MN_HEADER = (
    r"PLANT CLOSINGS/MASS LAYOFFS/WARN REPORT [–—-]? ?([A-Z]+) (20\d\d) "
    r"(?:MONTH|RR START DATE) LAYOFF NAME (?:ACCOUNT: )?CITY (?:ACCOUNT: )?INDUSTRY "
    r"LAYOFF START WARN ACT WARN RECEIVED LAYOFF TYPE LAYOFF STATUS AFFECTED WORKERS(?: LAYOFF COUNT)?$"
)


def _mn_fields(line):
    # A blank PDF cell vanishes in layout text. Locate the explicit flag
    # before separating the two date fields. Never move a date across it.
    fields = re.split(r"\s{2,}", line)
    flags = [i for i, label in enumerate(fields) if label.lower() in {"yes", "no"}]
    if len(flags) != 1 or flags[0] not in (3, 4):
        raise ValueError("Ambiguous Minnesota WARN flag")
    index = flags[0]
    prefix, suffix = fields[:index], fields[index + 1:]
    received = date(suffix.pop(0)) if len(suffix) == 4 else None
    if len(suffix) != 3 or not all(re.match(r"[A-Za-z]", s) for s in suffix[:2]):
        raise ValueError("Unexpected Minnesota row layout")
    kind, status, affected = suffix
    return prefix, fields[index].lower() == "yes", received, kind, status, affected


def _minnesota(doc, year):
    if len(doc) != 1:
        raise ValueError("Review multipage Minnesota summary")
    title, lines = _table(doc[0], _MN_HEADER, (), r"[A-Za-z]+\s+20\d\d\s{2,}")
    month = list(calendar.month_name).index(title[1].title())
    period = f"{_period(title[2], year)}-{month:02d}"
    notices = []
    rows = workers = 0
    start = re.compile(rf"^{title[1]}\s+{title[2]}\s{{2,}}", re.I)
    wrapped = False
    for i, line in enumerate(lines):
        if (i == 0 or re.match(r"[A-Za-z]+\s+20\d\d\s{2,}", line)) and not start.match(line):
            raise ValueError("Minnesota month mismatch")
        if wrapped:
            if line != "Reduction":
                raise ValueError("Incomplete Minnesota layoff type")
            wrapped = False
            continue
        if re.match(r"^Total\s+Sum\b", line, re.I):
            totals = [number(value) for value in line.split()[2:]]
            if totals != [rows, workers, rows] or any(
                re.search(r"^Total\s+Sum\b|\s{2,}(?:yes|no)\s{2,}", rest, re.I) for rest in lines[i + 1:]
            ):
                raise ValueError("Minnesota summary does not reconcile")
            return notices
        prefix, warn, received, kind, status, affected = _mn_fields(start.sub("", line))
        wrapped = kind == "Workforce"
        count = number(affected)
        if count is None and (not warn or affected not in {"-", "–", "—"}):
            raise ValueError("Invalid Minnesota summary")
        rows += 1
        # Check the printed sum against every published numeric count. A dash
        # stays unknown even if the other entries add up to the entire sum.
        if count is not None:
            workers += count
        if not warn:
            # Some non-WARN rows lack a city, industry or start. Only the
            # explicit flag and worker count are needed for reconciliation.
            continue
        if len(prefix) == 3:
            if not re.match(r"[A-Za-z]", prefix[-1]):
                raise ValueError("Ambiguous Minnesota worksite or industry")
            prefix.append(None)
        name, city, industry, when = prefix
        if wrapped:
            kind = "Workforce Reduction"
        reason = None
        if count is None or status.casefold() == "aversion/retention":
            reason = "Minnesota worker impact requires review"
        elif not received or not date(when):
            reason = "Minnesota report lacks a receipt or start date"
        notices.append(record(name, received_date=received, city=city, effective_date=when,
                              employees_affected=count, reported_type=kind, status=status,
                              notice_type="Closure" if kind.lower() == "closing" else kind,
                              industry=industry, reported_count=affected, report_period=period,
                              estimated=True, review_reason=reason))
    raise ValueError("No Minnesota totals")


_PARSERS = {"LA": _louisiana, "MN": _minnesota, "MS": _mississippi, "NM": _new_mexico, "NV": _nevada}


def parse_report(code, data, year):
    result = _PARSERS[code](pages(data), year)
    if not result:
        raise ValueError("No verified WARN rows found")
    return result
