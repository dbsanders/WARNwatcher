"""Alabama CSV, Florida report export, Texas open data, Washington public list."""

from collections import defaultdict
import csv
from io import StringIO
import json
import re

from bs4 import BeautifulSoup

from ..common import date, number, record, text
from .locations import place, single_city

URLS = {
    "AL": "https://workforce.alabama.gov/warn-list/",
    "FL": "https://reactwarn.floridajobs.org/warnlist/reports",
    "TX": "https://data.texas.gov/dataset/Worker-Adjustment-and-Retraining-Notification-WARN/8w53-c4f6",
    "WA": ("https://esd.wa.gov/employer-requirements/layoffs-and-employee-notifications/"
           "worker-adjustment-and-retraining-notification-warn-layoff-and-closure-database"),
}
AL_CSV = "https://workforce.alabama.gov/documents/warn-list/"
TX_API = "https://data.texas.gov/resource/8w53-c4f6.json"
WA_SEARCH = "https://fortress.wa.gov/esd/file/WARN/Public/SearchWARN.aspx"


def _required_date(value):
    day = date(value)
    if not day:
        raise ValueError("Missing agency date")
    return day


def _filings(grouped):
    """A shared number links site rows. It does not prove counts can be added."""
    result = []
    for rows in grouped.values():
        first = rows[0]
        if len(rows) == 1:
            result.append(first)
            continue

        # The exports contain duplicate addresses, alternate company names and
        # even unrelated employers under one number. Never silently choose one.
        fields = ("company", "notice_type", "notice_date", "received_date")
        if len({tuple(r[k] for k in fields) for r in rows}) != 1:
            for r in rows:
                r["review_reason"] = "Conflicting attributes under one notice number"
            result.extend(rows)
            continue
        sites = {}
        for row in rows:
            if "review_reason" in row:
                first["review_reason"] = row["review_reason"]
            site = {k: row[k] for k in ("city", "county", "address", "employees_affected", "effective_date")}
            for field in ("effective_end_date", "postal_code", "site_state", "reported_location",
                          "reported_county", "source_company_text"):
                if field in row:
                    site[field] = row[field]
            identity = (site["city"], site["county"], site["address"], site.get("reported_location"),
                        site.get("reported_county"))
            if sites.setdefault(identity, site) != site or not any(identity):
                first["review_reason"] = "Conflicting or unspecified locations under one notice number"
        if len(sites) > 1:
            first.pop("source_company_text", None)
            first["worksites"] = sorted(sites.values(), key=lambda site: json.dumps(site, sort_keys=True))
            # A broad location may add an optional field on just one site.
            # Reordering the export must not toggle a parent field between missing and null.
            for key in ("city", "county", "address", "postal_code", "site_state", "reported_location", "reported_county",
                        "effective_date", "effective_end_date"):
                if len({site.get(key) for site in sites.values()}) != 1:
                    first[key] = None
            first["employees_affected"] = None
            first["count_scope"] = "row"
        result.append(first)
    return result


def _alabama_sites(rows, row_ids):
    # The agency gave these three cities both the same notice number and
    # the same secondary ID. Scope the reviewed spelling to this exact set.
    # Any different input still goes through the usual conflict checks.
    short = "East Coast Migrant Head Start"
    full = short + " Project"
    labels = {"Semmes": short, "Steele": short, "Loxley": full}
    if (row_ids != {"1493"} or len(rows) != len(labels)
            or {r["city"]: r["company"] for r in rows} != labels
            or any((r["notice_type"], r["notice_date"], r["effective_date"], r["employees_affected"])
                   != ("Layoff", "2025-10-24", "2025-11-01", 10) for r in rows)):
        return
    for row in rows:
        row["source_company_text"] = row["company"]
        row["company"] = full


def alabama(get, year):
    """The agency asks aggregators to use its headerless daily feed only."""
    data = get(AL_CSV)
    if not data.endswith(b"\n"):
        raise ValueError("Incomplete Alabama CSV")
    reader = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    grouped = defaultdict(list)
    reviewed = "AL202500012"
    reviewed_ids = set()
    categories = {"layoff": "Layoff", "closure": "Closure", "closing": "Closure"}
    for row in reader:
        if len(row) != 8:
            raise ValueError("Alabama feed has changed")
        ref, category, reported, start, employer, city, count, row_id = row
        event = categories.get(category.rstrip(" *").lower())
        filed = _required_date(reported)
        if not row_id.isdigit() or not event or not ref:
            raise ValueError("Unexpected Alabama fields")
        if int(filed[:4]) < year - 1:
            continue
        if int(filed[:4]) > year or not re.fullmatch(r"AL\d{9}", ref):
            raise ValueError("Unrecognized Alabama reference or period")
        if ref == reviewed:
            reviewed_ids.add(row_id)
        grouped[ref].append(record(
            employer, source_notice_number=ref, **place(city), notice_date=filed, notice_type=event,
            effective_date=None if start == "01/01/0001" else start, employees_affected=count,
        ))
    _alabama_sites(grouped.get(reviewed, []), reviewed_ids)
    return _filings(grouped)


_TX_UPDATE = re.compile(
    r"\s+(?:[-–—]\s*)?[\[(]?(?:updated|revised|amended|rescinded|withdrawn)"
    r"(?:\s+(?:[a-z]+\s+)?\d[\d./-]*)?[\])]?$", re.I)


def texas(get, year):
    """Validate the full Socrata snapshot against an independent count."""
    count_rows = json.loads(get(TX_API + "?$select=count(*)"))
    if (not isinstance(count_rows, list) or len(count_rows) != 1
            or not isinstance(count_rows[0], dict) or "count" not in count_rows[0]):
        raise ValueError("Missing Texas row count")
    expected = number(count_rows[0]["count"])
    if not expected or expected > 50000:
        raise ValueError("Texas dataset outside reviewed export size")
    rows = json.loads(get(TX_API + "?$limit=50000"))
    if not isinstance(rows, list) or len(rows) != expected:
        raise ValueError("Incomplete Texas export")
    results = []
    optional = {"total_layoff_number", "layoff_date"}
    required = {"notice_date", "wfdd_received_date", "county_name", "city_name"}
    for item in rows:
        if not isinstance(item, dict) or not required.issubset(item):
            raise ValueError("Texas schema changed")
        optional.difference_update(item)
        # TWC's data dictionary defines notice_date as receipt and
        # wfdd_received_date as system entry. Neither is a letter date.
        received = _required_date(item["notice_date"])
        if int(received[:4]) < year - 1:
            continue
        if int(received[:4]) > year or not isinstance(item.get("job_site_name"), str):
            raise ValueError("Unexpected Texas period or site name")
        label = item["job_site_name"]
        company = text(label) or ""
        extra = {}
        if marker := _TX_UPDATE.search(company):
            # This feed has no filing ID to connect an update with its original.
            company = company[:marker.start()]
            extra.update(source_company_text=label, review_reason="Texas update lacks an original filing number")
        results.append(record(
            company, **place(item["city_name"], item["county_name"]), **extra,
            employees_affected=item.get("total_layoff_number"), received_date=received,
            effective_date=item.get("layoff_date"), processed_date=item["wfdd_received_date"],
        ))
    if optional:
        raise ValueError("Texas export missing expected columns")
    return results


def _cells(tr):
    return [cell.get_text(" ", strip=True) for cell in tr.find_all(["th", "td"], recursive=False)]


def _html(data):
    if not data.rstrip().lower().endswith(b"</html>"):
        raise ValueError("Incomplete HTML document")
    return BeautifulSoup(data.decode("utf-8-sig"), "html.parser")


def florida(get, year):
    """The public Excel export is an HTML table with agency WARN numbers."""
    url = URLS["FL"]
    fields = dict.fromkeys(("Industry", "EmployeeRange", "Lwdb", "Company", "LayoffBeginDate", "LayoffEndDate"), "")
    fields.update(StateNotificationStartDate=f"{year - 1}-01-01",
                  StateNotificationEndDate=f"{year}-12-31", appForm="export")
    report = _html(get(url, data=fields))
    tables = report.find_all("table")
    if len(tables) != 1:
        raise ValueError("Florida export missing")
    rows = iter(tables[0].find_all("tr"))
    header = ["Warn Number", "LWDB", "Company Name", "Address 1", "Address 2", "City", "State", "Zip",
              "County", "State Notification Date", "Layoff Begin Date", "Layoff End Date",
              "Affected Employees", "Industry"]
    if not (first := next(rows, None)) or _cells(first) != header:
        raise ValueError("Florida export headers changed")
    grouped = defaultdict(list)
    for tr in rows:
        values = _cells(tr)
        if len(values) != len(header):
            raise ValueError("Incomplete Florida record")
        ref, _, company, line1, line2, city, state, postal, county, filed, start, end, count, _ = values
        received = _required_date(filed)
        if not re.fullmatch(r"W-\d+", ref) or int(received[:4]) not in (year - 1, year):
            raise ValueError("Unexpected Florida identifier or period")
        row = record(
            company, source_notice_number=ref, received_date=received,
            **place(city, county), address=" ".join([line1, line2]), postal_code=text(postal),
            site_state=text(state), employees_affected=count, effective_date=start, effective_end_date=date(end),
        )
        if row["effective_date"] and row["effective_end_date"] and row["effective_date"] > row["effective_end_date"]:
            row["review_reason"] = "Florida layoff end precedes start"
        if re.search(r"\b(?:test\d*|dummy)\b", company, re.I):
            row["review_reason"] = "Possible test record in Florida export"
        grouped[ref].append(row)
    return _filings(grouped)


def washington(get, year):
    """Follow the official pager through the previous calendar year. Skip letters."""
    page = _html(get(WA_SEARCH))
    header = ["Company", "Location", "Layoff Start Date", "# of Workers", "Closure Layoff",
              "Type of Layoff", "Received Date", "Notice"]
    results = []
    previous = None
    for index in range(1, 41):
        table = page.find("table", id="ucPSW_gvMain")
        if not table:
            raise ValueError("Missing Washington table")
        pager = table.select("table span")
        if (index > 1 and not pager) or any(n.get_text(strip=True) != str(index) for n in pager):
            raise ValueError("Washington pagination stalled")
        page_rows = []
        titles = 0
        for tr in table.find_all("tr", recursive=False):
            if tr.find("table"):
                continue
            cells = _cells(tr)
            if cells == header:
                titles += 1
                continue
            if len(cells) != len(header):
                raise ValueError("Unexpected Washington row")
            company, location, start, count, category, kind, received, _ = cells
            received = _required_date(received)
            if (previous and received > previous) or int(received[:4]) > year:
                raise ValueError("Washington rows are out of date order")
            previous = received
            page_rows.append(record(
                company, city=single_city(location), reported_location=text(location), received_date=received,
                effective_date=start, employees_affected=count, notice_type=category, layoff_type=kind,
            ))
        if titles != 1 or not page_rows:
            raise ValueError("Missing Washington headings or results")
        results.extend(r for r in page_rows if int(r["received_date"][:4]) >= year - 1)
        if int(previous[:4]) < year - 1:
            return results

        # Submit only the public grid's read-only page event. Do not evaluate
        # page JavaScript or accept a different destination from the page.
        targets = {int(n) for a in table.select("table a[href]")
                   for n in re.findall(r"__doPostBack\('ucPSW\$gvMain','Page\$(\d+)'\)", a["href"])}
        if not pager or index + 1 not in targets or len(page_rows) != 15 or index == 40:
            raise ValueError("Incomplete Washington pagination")
        state = {element["name"]: element.get("value", "") for element in page.select("input[type=hidden][name]")
                 if element["name"] in {"__VIEWSTATE", "__VIEWSTATEGENERATOR", "__VIEWSTATEENCRYPTED", "__EVENTVALIDATION"}}
        if not state.get("__VIEWSTATE") or not state.get("__EVENTVALIDATION"):
            raise ValueError("Missing Washington page state")
        state.update({"ucPSW$txtSearch": "", "__EVENTTARGET": "ucPSW$gvMain", "__EVENTARGUMENT": f"Page${index+1}"})
        page = _html(get(WA_SEARCH, data=state))
