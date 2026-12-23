"""Read SC Works' signed-off report totals, excluding county summary pages."""

from bisect import bisect_right
import re
from urllib.parse import urlsplit

from ..common import date, number, record
from ._document import links, pages, positions

URL = "https://scworks.org/employer/employer-programs/risk-closing/layoff-notification-reports"
_COLUMNS = ["Company", "County", "Notice Date", "Layoff/Closure Date", "Impacted", "Layoff/Closure", "Address"]
# SC Works exports the same table at different paper sizes. Scale the left
# edges of each field to US Letter landscape and verify every printed header.
_CUTS = (215, 280, 328, 428, 465, 550)


def _rows(page):
    scale = 792 / float(page.mediabox.width)
    groups = []
    for x, y, label in positions(page):
        if not groups or groups[-1][0][1] - y * scale > 5:
            groups.append([])
        groups[-1].append((x * scale, y * scale, label))
    for group in groups:
        row = [""] * len(_COLUMNS)
        for x, y, label in sorted(group):
            index = bisect_right(_CUTS, x)
            # A raised numeral in an employer name belongs to the same word.
            raised = label.isnumeric() and index == 0 and y > min(item[1] for item in group) + 2
            row[index] = (row[index] + ("" if raised else " ") + label).strip()
        yield row


def _parse(data, period, url):
    notices = []
    for page in pages(data):
        rows = list(_rows(page))
        headers = [" ".join(cell for cell in row if cell) for row in rows[:4]]
        if (len(rows) < 6 or headers[:3] != ["WARN Report", "South Carolina", f"Start Date: 1/1/{period}"]
                or not headers[3].startswith("End Date: ") or rows[4] != _COLUMNS):
            raise ValueError("Unexpected South Carolina report format")
        end = date(headers[3].removeprefix("End Date: "))
        if not end or not end.startswith(period + "-"):
            raise ValueError("Wrong South Carolina report year")
        for row in rows[5:]:
            name, county, filed, effective, impacted, action, address = row
            if name.startswith(("For more information", "Media Inquiries")):
                continue
            if name == "Total WARN:":
                if (not notices or number(county) != len(notices)
                        or number(impacted) != sum(n["employees_affected"] for n in notices)):
                    raise ValueError("South Carolina WARN totals do not reconcile")
                return notices
            event = re.fullmatch(r"(Permanent|Temporary) (Layoff|Closure)", action, re.I)
            # The 2025 report includes a three-digit year. Keep the printed
            # value for review, but never guess the year from the report date.
            bad_year = re.fullmatch(r"\d{1,2}/\d{1,2}/\d{3}", filed)
            notice_date = None if bad_year else date(filed)
            if (not event or not filed or (notice_date and notice_date > end) or not address
                    or not county or number(impacted) is None):
                raise ValueError("Incomplete South Carolina row")
            start, _, stop = effective.partition(" - ")
            if not date(start) or (stop and date(stop) < date(start)):
                raise ValueError("Invalid South Carolina effective date range")
            notices.append(record(name, county=county, notice_date=notice_date, effective_date=start,
                                  unparsed_notice_date=filed if bad_year else None,
                                  effective_end_date=date(stop), employees_affected=impacted,
                                  layoff_type=event[1], notice_type=event[2], address=address,
                                  report_period=period, source_url=url))
    raise ValueError("Missing South Carolina totals")


def collect(get, year):
    reports = {}
    for label, url in links(URL, get):
        match = re.fullmatch(r"(20\d\d) Layoff Notifications?", label, re.I)
        if not match or int(match[1]) not in (year, year - 1):
            continue
        path = urlsplit(url).path.lower()
        if (not path.startswith("/sites/scworks/files/") or not path.endswith(".pdf")
                or reports.setdefault(match[1], url) != url):
            raise ValueError("Unexpected South Carolina link")
    if str(year) not in reports:
        raise ValueError("Missing current South Carolina report")
    return [notice for period, url in sorted(reports.items()) for notice in _parse(get(url), period, url)]
