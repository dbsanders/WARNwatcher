"""Synthetic single-site filings for the three offline adapter prototypes."""

from datetime import date
from functools import lru_cache
from io import BytesIO
import json

from openpyxl import Workbook


AL_HEADER = ("Notice Number,Company,City,County,Address,Notice Date,Received Date,"
             "Effective Date,Employees Affected,Event,Duration,Status\r\n")
AL_ROW = ('example-001,"Sample Mill, Inc.",Mobile,Mobile,1 Example St,03/10/2026,'
          '03/11/2026,06/01/2026,105,Closure,Permanent,Filed\r\n')
TX_ROW = {
    ":id": "sample-row-01", "employer": "Example Fabrication", "city": "Austin",
    "county": "Travis", "address": "2 Example Blvd", "notice_date": None,
    "received_date": "2026-04-21T00:00:00.000", "entry_date": "2026-04-24T00:00:00.000",
    "effective_date": "2026-07-01T00:00:00.000", "workers": "85",
    "event": "Layoff", "duration": None, "status": "Filed",
}
IA_HEADER = ("Employer", "Notice Number", "Notice Date", "Date Received", "Effective Date",
             "City", "County", "Address", "Workers", "Layoff or Closure", "Duration", "Status")
IA_ROW = ("Sample Supply LLC", "example-001", date(2026, 5, 4), date(2026, 5, 5), date(2026, 8, 17),
          "Ames", "Story", "3 Example Ln", 60, "Closure", "Temporary", "Filed")


def workbook(header=IA_HEADER, rows=(IA_ROW,), sheet="WARN Log"):
    book = Workbook()
    book.active.title = sheet
    book.active.append(header)
    for row in rows:
        book.active.append(row)
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


@lru_cache
def fixture_fetch(url, timeout):
    if url == "fixture://AL":
        return (AL_HEADER + AL_ROW).encode()
    if url == "fixture://TX":
        return json.dumps([TX_ROW]).encode()
    if url == "fixture://IA":
        return workbook()
    raise ValueError("Unknown fixture")


@lru_cache
def revised_fetch(url, timeout):
    if url == "fixture://AL":
        return fixture_fetch(url, timeout).replace(b",105,", b",108,")
    if url == "fixture://TX":
        return json.dumps([{**TX_ROW, "workers": "88"}]).encode()
    if url == "fixture://IA":
        return workbook(rows=((*IA_ROW[:8], 63, *IA_ROW[9:]),))
    raise ValueError("Unknown fixture")
