"""Offline response fixtures. No employee data, email addresses or expiring links."""

from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO

from openpyxl import Workbook

NOW = datetime(2026, 12, 22, 17, tzinfo=timezone.utc)
CA_FILE = "https://edd.ca.gov/siteassets/files/jobs_and_training/warn/warn_report1.xlsx"
NC_PAGE = "https://www.commerce.nc.gov/data-tools-reports/labor-market-data-tools/workforce-warn-reports"
NC_ANNUAL = NC_PAGE + "/report-workforce-warn-summary-list-2026"
NC_FILE = "https://files.nc.gov/commerce/sample.csv"

# NC Commerce 2026 annual summary, verified December 22. The amendment below is synthetic.
NC_HEADER = ("County,Warn Number,Date of Notice,Date Received by NC,Effective Date,"
             "WARN Notice: WARN Notice Name,WARN notice type,Type of layoff or closure,"
             "Number affected at this location,Address 1,City\r\n")
NC_ROWS = (
    'Mecklenburg County,202600014,2/13/2026,2/13/2026,5/1/2026,"Lowe\'s Companies, Inc.",'
    'Layoff,Permanent,49,100 W Worthington Avenue,Charlotte\r\n'
    'Iredell County,202600014,2/13/2026,2/13/2026,5/1/2026,"Lowe\'s Companies, Inc.",'
    'Layoff,Permanent,178,1000 Lowe\'s Boulevard,Mooresville\r\n'
)
NC_CLOSURE = (
    'Mecklenburg County,202600024,3/16/2026,3/16/2026,8/12/2026,Family Dollar,'
    'Closure,Permanent,373,10401 Monroe Road,Matthews\r\n'
)
CA_HEADER = ("County/Parish", "Notice\nDate", "Processed\nDate", "Effective \nDate",
             "Company", "Layoff/\nClosure", "No. Of\nEmployees", "Address", "Related Industry")
CA_ROW = ("Los Angeles County", "08/13/2026", "08/14/2026", "10/15/2026",
          "Acme Logistics", "Layoff Permanent", 120, "1 Example Blvd  Los Angeles CA 90001", None)


def workbook(header=CA_HEADER, rows=(CA_ROW,), title="Synthetic California report"):
    book = Workbook()
    book.active.title = "Index"
    sheet = book.create_sheet("Detailed WARN Report ")
    sheet.append([title])
    sheet.append(header)
    for row in rows:
        sheet.append(row)
    data = BytesIO()
    book.save(data)
    return data.getvalue()


@lru_cache
def fixture_fetch(url, timeout, *, include_closure=False):
    """The exact same bytes for each successive check of a quiet source."""
    if url == CA_FILE:
        return workbook()
    return {
        NC_PAGE: f'<a href="{NC_ANNUAL}">2026 WARN Notice Summary Report</a>'.encode(),
        NC_ANNUAL: f'<a href="{NC_FILE}">Export Table Data</a>'.encode(),
        NC_FILE: (NC_HEADER + NC_ROWS + (NC_CLOSURE if include_closure else "")).encode(),
    }[url]


def revised_fetch(url, timeout, *, include_closure=False):
    data = fixture_fetch(url, timeout, include_closure=include_closure)
    return data.replace(b",178,", b",180,") if url == NC_FILE else data
