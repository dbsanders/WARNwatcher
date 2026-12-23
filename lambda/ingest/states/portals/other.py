"""EmployOklahoma browser capture and two agency file readers pending live review."""

import csv
from io import StringIO
import json
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from ..common import date, number, record, text

URLS = {
    "MI": "https://www.michigan.gov/leo/bureaus-agencies/wd/data-public-notices/warn-notices",
    "OH": "https://jfs.ohio.gov/job-workforce-services/job-programs-and-services/"
          "submit-a-warn-notice/current-public-notices-of-layoffs-and-closures",
    "OK": "https://www.employoklahoma.gov/Participants/s/warnnotices",
}
OK_HEADERS = ["Employer", "City", "Zip Code", "Local Workforce Board", "Notice Date", "Notice Type"]


def oklahoma(data, year):
    capture = json.loads(data)
    rows = capture["rows"]
    if capture["headers"] != OK_HEADERS or not rows or len(rows) != capture["total"]:
        raise ValueError("Invalid Oklahoma grid")
    seen = set()
    for key, company, city, zip_code, board, issued, kind in rows:
        when = date(issued)
        if not key or key in seen or not when or not kind:
            raise ValueError("Duplicate or invalid Oklahoma notice")
        seen.add(key)
        if int(when[:4]) in (year-1, year):
            # The rendered table gives no worker count or worksite designation.
            yield record(company, key=key, reported_city=text(city), reported_zip=text(zip_code),
                         workforce_board=text(board), notice_type=kind, notice_date=when,
                         report_period=when[:4])


_OH_HEADERS = {"Company", "Date Received", "City/County", "Potential Number Affected", "Layoff Date(s)"}


def ohio(data, year):
    rows = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    # Older files have report captions above the column labels.
    for _ in range(10):
        headers = [h.strip() for h in next(rows, [])]
        if _OH_HEADERS <= set(headers):
            break
    else:
        raise ValueError("Missing Ohio columns")
    if len(headers) != len(set(headers)):
        raise ValueError("Duplicate Ohio columns")
    for values in rows:
        if not any(v.strip() for v in values):
            continue
        row = dict(zip(headers, values, strict=True))
        when = date(row["Date Received"])
        if not when:
            raise ValueError("Missing Ohio receipt date")
        if int(when[:4]) not in (year, year-1):
            continue
        raw = text(row["Layoff Date(s)"])
        start = date(raw) if raw and re.fullmatch(r"\d{1,2}/\d{1,2}/\d{2,4}", raw) else None
        yield record(row["Company"], source_notice_number=row.get("Notice ID"), received_date=when,
                     effective_date=start, reported_dates=raw, reported_location=text(row["City/County"]),
                     potential_count=number(row["Potential Number Affected"]), report_period=when[:4])


def michigan(data, year):
    """Saved agency search response only. Require the entire result set."""
    report = json.loads(data)
    items = report["Results"]
    if not items or int(report["Count"]) != len(items):
        raise ValueError("Incomplete Michigan search")
    for item in items:
        content = BeautifulSoup(item["Html"], "html.parser").select_one("div.search-results__section-content")
        if not content or not content.select_one("a[href]"):
            raise ValueError("Missing Michigan document")
        link = content.select_one("a[href]")
        url = urljoin(URLS["MI"], link["href"])
        if (not url.startswith("https://") or urlsplit(url).netloc != "www.michigan.gov"
                or not urlsplit(url).path.lower().endswith(".pdf")):
            raise ValueError("Unexpected Michigan document link")
        lines = [s.strip() for s in content.get_text("\n", strip=True).splitlines() if s.strip()]
        company = lines[0]
        fields = {}
        for entry in lines[1:]:
            name, sep, value = entry.partition(":")
            if not sep:
                continue
            key = name.split(" - ")[-1].lower().strip()
            if key in fields:
                raise ValueError("Ambiguous Michigan fields")
            fields[key] = text(value)
        start = fields.get("layoff date") or fields.get("closure date") or fields.get("commencing date")
        jobs = (fields.get("number of jobs affected") or fields.get("number of jobs impacted")
                or fields.get("total number of jobs impacted"))
        place = fields.get("city") or fields.get("cities")
        if not any([start, jobs, place, fields.get("site address")]):
            raise ValueError("Missing Michigan details")
        current = re.search(r"(?<!\d)(20\d\d)(?!\d)", start or "")
        if current and int(current[1]) < year-1:
            continue
        yield record(company, source_url=url, key=urlsplit(url).path,
                     reported_location=place, address=fields.get("site address"),
                     county=fields.get("county") or fields.get("counties"), employees_affected=jobs,
                     notice_type=fields.get("type of company action"), reported_dates=start,
                     effective_date=date(start) if start and re.fullmatch(r"\d+/\d+/\d{2,4}", start) else None)


def collect(code, get, year):
    parser = {"MI": michigan, "OH": ohio, "OK": oklahoma}[code]
    rows = list(parser(get(URLS[code]), year))
    if not rows:
        raise ValueError("No matching agency notices")
    return rows
