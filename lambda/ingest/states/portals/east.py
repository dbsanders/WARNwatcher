"""Official Connecticut records library, NY dashboard, PA monthly postings and VA register."""

import calendar
import csv
import io
import json
import re
from urllib.parse import urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from ..common import date, number, record, text

URLS = {
    "CT": "https://portal.ct.gov/dol/knowledge-base/articles/employment-and-training/rapid-response/warn",
    "NY": "https://dol.ny.gov/warn-dashboard",
    "PA": "https://www.pa.gov/agencies/dli/programs-services/workforce-development-home/warn-requirements",
    "VA": "https://virginiaworks.gov/im-an-employer/retain-and-grow/warn-notices/",
}
CT_BASE = "https://dolpublicdocumentlibrary.ct.gov/CsblrCategory"
CT_PREFIX = "/rapid_response/warn_documents"
VIZ = "https://public.tableau.com/views/WorkerAdjustmentRetrainingNotificationWARN/WARN"
HOSTS = {"CT": {"dolpublicdocumentlibrary.ct.gov"}, "NY": {"public.tableau.com"}}
DAY = r"\d{1,2}[-/]\d{1,2}[-/](?:\d{4}|\d{2})"


def _plain(tag):
    return text(tag.get_text(" ", strip=True).replace("\u200b", ""))


def _date_span(raw):
    """Never guess a date from quarter/phase/site descriptions."""
    raw = text(raw)
    if not raw:
        return None, None
    match = re.fullmatch(rf"(?:beginning:?\s*)?({DAY})\s*(?:[-–]|[;,]\s*ending:?)\s*({DAY})", raw, re.I)
    if match:
        return date(match[1]), date(match[2])
    try:
        return date(raw), None
    except ValueError:
        return None, None


def _ct_rows(data, period, url):
    for item in data:
        props = item["blobProperties"]
        path = item["name"]
        if (not path.startswith(f"{CT_PREFIX.lstrip('/')}/{period}/") or not path.lower().endswith(".pdf")
                or not props.get("warn_document_date")):
            raise ValueError("Unexpected Connecticut document")
        # Omit the expiring download token and union contact details.
        notice = date(props["warn_document_date"])
        received = date(props.get("warn_document_received_date"))
        raw_count = text(props.get("number_of_impacted_workers"))
        reason = None
        count = None
        details = {}
        if raw_count and raw_count.lower() != "not indicated":
            if re.fullmatch(r"[0-9,]+; #CT workers not indicated", raw_count, re.I):
                # The published total is not a Connecticut headcount.
                details["count_scope"] = "unknown"
            elif "not indicated" in raw_count.lower():
                reason = "No separate Connecticut count"
            else:
                count = number(raw_count)
        if notice.startswith("00") and received and received[:4] == str(period):
            # The directory contains dates with years 0025 and 0005. Keep
            # the agency's independent receipt date and never infer a century.
            details["reported_notice_date"] = notice
            notice = None
        elif not notice.startswith(str(period)) or (received and int(received[:4]) < 1988):
            reason = "Date inconsistent with Connecticut directory year"
        layoff = text(props.get("layoff_dates"))
        closure = text(props.get("closing_dates_"))
        start, finish = _date_span(layoff or closure)
        closing, closing_end = _date_span(closure)
        yield record(props["affected_company"], notice_date=notice, received_date=received,
                     reported_location=text(props.get("layoff_locations__")), employees_affected=count,
                     notice_type="Closure" if closure else ("Layoff" if layoff else None),
                     effective_date=start, effective_end=finish, closing_date=closing, closing_end=closing_end,
                     layoff_dates=layoff, closing_dates=closure, reported_count=raw_count,
                     source_url=url, report_period=str(period), review_reason=reason, **details)


def connecticut(get, year):
    landing = BeautifulSoup(get(URLS["CT"]), "html.parser")
    url = CT_BASE + "?prefix=%2Frapid_response%2Fwarn_documents"
    if not landing.find("a", href=url):
        raise ValueError("Connecticut library moved")
    page = BeautifulSoup(get(url), "html.parser")
    years = [int(x["value"]) for x in page.select("#yearPicker option[value]") if x["value"].isdigit()]
    if not years or max(years) not in (year, year-1):
        raise ValueError("Connecticut current directory missing")
    latest = max(years)
    results = []
    for period in (latest, latest-1):
        if period not in years:
            raise ValueError("Connecticut prior directory missing")
        page_count = None
        seen = set()
        for index in range(1, 11):
            query = urlencode({"pageSize": 200, "pageIndex": index,
                               "prefix": CT_PREFIX if period == latest else f"{CT_PREFIX}/{period}/",
                               "sortedCol": "warn_document_date", "latestDocumentYear": latest, "module": "WARN"})
            data = json.loads(get(f"{CT_BASE}/GetSpecializedData?{query}"))
            if index == 1:
                page_count = data["totalPages"]
            items = data["blobItems"]
            if (not items or data["currentPage"] != index or data["totalPages"] != page_count
                    or not 1 <= page_count <= 10 or len(items) > 200):
                raise ValueError("Inconsistent Connecticut page metadata")
            for entry in items:
                if entry["name"] in seen:
                    raise ValueError("Duplicate Connecticut document")
                seen.add(entry["name"])
            results.extend(_ct_rows(items, period, url))
            if index == page_count:
                break
    return results


NY_FIELDS = {
    "Business Legal Name", "Date Layoff/Closure Starts", "Date of WARN Notice", "Date Posted",
    "Impacted Site Address", "Impacted Site County", "Layoff or Closure?",
    "Permanent or Temporary Layoff?", "Reason for Layoff/Closure", "Index",
    "Number of Affected Workers",
}


def new_york(get, year):
    page = BeautifulSoup(get(URLS["NY"]), "html.parser")
    viz = page.select_one("tableau-viz[src]")
    if not viz or viz["src"].partition("?")[0] != VIZ:
        raise ValueError("New York dashboard changed")
    payload = get(VIZ + ".csv?:showVizHome=no&:embed=yes")
    rows = csv.reader(io.StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
    headers = [h.strip() for h in next(rows, [])]
    # The published Tableau view repeats the worker measure. Accept it
    # only if both columns agree for every row.
    measure = "Number of Affected Workers"
    measures = [i for i, name in enumerate(headers) if name == measure]
    if (len(measures) not in (1, 2) or len(headers) != len(NY_FIELDS) + len(measures) - 1
            or set(headers) != NY_FIELDS):
        raise ValueError("New York export schema changed")
    results = []
    for values in rows:
        row = dict(zip(headers, values, strict=True))
        if len({values[i].strip() for i in measures}) != 1:
            raise ValueError("Conflicting New York worker counts")
        posted = date(row["Date Posted"])
        when = date(row["Date of WARN Notice"])
        if not posted or not when:
            raise ValueError("Missing New York filing dates")
        # Tableau's Index repeats across employers and changes with sorting.
        results.append(record(
            row["Business Legal Name"], notice_date=when, posted_date=posted,
            effective_date=row["Date Layoff/Closure Starts"], county=row["Impacted Site County"],
            address=row["Impacted Site Address"], notice_type=row["Layoff or Closure?"],
            layoff_type=row["Permanent or Temporary Layoff?"], reason=text(row["Reason for Layoff/Closure"]),
            employees_affected=row["Number of Affected Workers"], report_period=posted[:4],
        ))
    if not results or max(int(r["posted_date"][:4]) for r in results) < year-1:
        raise ValueError("No recent New York dashboard rows")
    return results


VA_FIELDS = ["Company", "Notice Date", "Impact Date", "Employees Affected", "Location",
             "Contact Person", "Notice Type", "Collective Bargaining Unit"]


def virginia(get, year):
    document = get(URLS["VA"])
    if not document.rstrip().lower().endswith(b"</html>"):
        raise ValueError("Truncated Virginia page")
    page = BeautifulSoup(document, "html.parser")
    table = page.select_one("table#warn-notice-table")
    if not table or [_plain(c) for c in table.select("tr th")] != VA_FIELDS:
        raise ValueError("Virginia table not found")
    results = []
    for tr in table.select("tbody tr"):
        cells = tr.find_all("td")
        if len(cells) != len(VA_FIELDS):
            raise ValueError("Incomplete Virginia row")
        when = date(_plain(cells[1]))
        if not when:
            raise ValueError("Missing Virginia notice date")
        if int(when[:4]) < year-1:
            continue
        # The first cell has an optional PDF anchor plus employer address,
        # which may be out of state. Location is a separate agency field.
        name, *lines = cells[0].stripped_strings
        marker = re.search(r"\s*[-–—]\s*(rescinded|withdrawn|cancelled|canceled)\s*$", name, re.I)
        change = {}
        if marker:
            change = {"source_company_text": name, "status": marker[1]}
            name = name[:marker.start()].strip()
        link = cells[0].find("a", href=True)
        url = urljoin(URLS["VA"], link["href"]) if link else URLS["VA"]
        if urlsplit(url).netloc != "virginiaworks.gov" or not url.startswith("https://"):
            raise ValueError("Unexpected Virginia document link")
        if marker:
            # Accept a withdrawn row only when the agency's document name
            # independently repeats the marker. Never infer a linked original.
            filename = urlsplit(url).path.rsplit("/", 1)[-1]
            if not re.fullmatch(rf"(?:Updated-)?{marker[1]}-[^/]+\.pdf", filename, re.I):
                change["review_reason"] = "Confirm original Virginia notice before linking rescission"
        location = _plain(cells[4])
        county = re.fullmatch(r"(.+ County), VA", location or "", re.I)
        # Use the reported employer address for source identity as in JobLink.
        # An employer can have two entries with the same locality and dates.
        # Never populate the affected site's address from this column.
        employer = text(" ".join(lines))
        results.append(record(
            name, notice_date=when, effective_date=_plain(cells[2]), employees_affected=_plain(cells[3]),
            reported_location=location, county=county[1] if county else None,
            employer_address=employer, reported_address=employer, notice_type=_plain(cells[6]),
            source_url=url, report_period=when[:4], **change,
        ))
    if not results:
        raise ValueError("Empty Virginia register")
    return results


_PA_DETAILS = re.compile(
    r"(.*?)\s*COUNT(?:Y|IES)\s*:\s*(.*?)\s*#?\s*AFFECTED\s*:\s*(.+?)\s*"
    r"EFFECTIVE DATES?\s*:\s*(.+?)\s*CLOSURE OR LAYOFF\s*:\s*(.+)", re.I)
_MONTHS = {month: n for n, month in enumerate(calendar.month_name) if month}


def _pa_record(heading, period, url):
    parent = heading.parent
    panel = parent.select_one(".text")
    if not parent.get("id") or not panel or not (body := _plain(panel)):
        raise ValueError("Missing Pennsylvania filing panel")
    company = _plain(heading)
    fields = {"key": parent["id"], "source_url": url, "report_period": period}
    details = _PA_DETAILS.fullmatch(body)
    if not details or len(re.findall(r"CLOSURE OR LAYOFF", body, re.I)) > 1:
        if re.search(r"\b(Employees|AFFECTED)\b", body, re.I) and body.count("County:") + body.count("COUNTY:") > 1:
            return record(company, review_reason="Multiple Pennsylvania sites in a free-text panel", **fields)
        raise ValueError("Pennsylvania fields missing")
    location, county, count, span, kind = details.groups()
    start, end = _date_span(span)
    # Do not sum separate site figures or assign national totals to PA.
    amount = number(count) if re.fullmatch(r"[\d,]+", count) else None
    reason = None
    if not start or (text(count) and amount is None):
        reason = "Pennsylvania compound or qualified figures"
    if re.search(r"\b(?:updated?|revis(?:ed?|ion)|amend(?:ed|ment)?|rescinded|withdrawn)\b",
                 f"{company} {body}", re.I):
        reason = "Confirm original Pennsylvania notice before linking amendment"
    return record(company, address=location, county=county, employees_affected=amount, effective_date=start,
                  effective_end=end, notice_type=kind, reported_count=count, reported_dates=span,
                  review_reason=reason, **fields)


def pennsylvania(get, year):
    landing = BeautifulSoup(get(URLS["PA"]), "html.parser")
    url = URLS["PA"] + "/warn-notices"
    if not any(urljoin(URLS["PA"], a["href"]) == url for a in landing.select("a[href]")):
        raise ValueError("Pennsylvania monthly listing missing")
    document = get(url)
    if not document.rstrip().lower().endswith(b"</html>"):
        raise ValueError("Truncated Pennsylvania page")
    page = BeautifulSoup(document, "html.parser")
    results = []
    period = month = None
    seen = set()
    for heading in page.select("h2, h3"):
        label = _plain(heading)
        if heading.name == "h2":
            month = _MONTHS.get(label)
            if re.fullmatch(r"20\d\d", label or ""):
                period = int(label)
            continue
        if "cmp-accordion__item" not in heading.parent.get("class", []):
            continue
        if period and period not in (year, year-1):
            continue
        if not period or not month:
            raise ValueError("Pennsylvania notice without year or month")
        result = _pa_record(heading, f"{period}-{month:02d}", url)
        if result["key"] in seen:
            raise ValueError("Duplicate Pennsylvania panel")
        seen.add(result["key"])
        results.append(result)
    if not results:
        raise ValueError("No recent Pennsylvania notices")
    return results


COLLECTORS = {"CT": connecticut, "NY": new_york, "VA": virginia, "PA": pennsylvania}
