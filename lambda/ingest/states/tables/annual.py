"""Offline contracts for MO and TN based on the agencies' indexed annual reports."""

import re

from ..common import date, number, record
from .html import attachment, cells, data_rows, heading, label, location, required_date, select_table


def missouri(doc, base, year):
    expected = f"https://jobs.mo.gov/warn/{year}"
    if doc.select_one("a[rel=next], .pager__item--next"):
        raise ValueError("Missouri pagination requires review")
    names = ["Received", "Title", "Industry", "Location(s)", "County", "Region", "Type",
             "Layoff date(s)", "# affected", "Notes"]
    table = select_table(doc, names)
    rows = table.find_all("tr")[1:]
    total = 0
    missing_count = False
    day_pattern = r"\b\d{1,2}/\d{1,2}/(?:\d{2}|\d{4})\b"
    for i, row in enumerate(rows):
        values = cells(row)
        # Only a labelled footer can be a summary. The last actual employer
        # must still be collected if no summary was supplied.
        if values and re.fullmatch(r"Total(?: affected)?\s*:?", values[0], re.I):
            figures = [v for v in values[1:] if v]
            if missing_count or i != len(rows) - 1 or len(figures) != 1 or number(figures[0]) != total:
                raise ValueError("Missouri report total mismatch")
            continue
        if len(values) != len(names):
            raise ValueError("Changed Missouri row width")
        receipt, name, industry, place, county, region, kind, dates, count, notes = values
        # A revision can appear as a suffix in Received. Keep its date for
        # inspection without treating the revision as an independent filing.
        revised = re.fullmatch(rf"({day_pattern})\s+rev\.?", receipt, re.I)
        received = required_date(revised[1] if revised else receipt)
        if int(received[:4]) != year:
            raise ValueError("Missouri report year mismatch")
        link = attachment(row.find_all(("td", "th"), recursive=False)[1], base)
        affected = number(count)
        if affected is None:
            missing_count = True
        else:
            total += affected
        days = [date(value) for value in re.findall(day_pattern, dates)]
        updated = re.search(rf"(?:date updated|updated)\s*:?\s*({day_pattern})", notes, re.I)
        withdrawn = re.fullmatch(r"(?:notice )?(withdrawn|rescinded|canceled|cancelled)\.?", notes, re.I)
        yield record(name, source_url=link or expected, key=link, received_date=received,
                     source_received_text=receipt, industry=industry or None, reporting_region=region or None,
                     updated_date=date(updated[1]) if updated else None, county=county, notice_type=kind,
                     effective_date=days[0] if re.fullmatch(day_pattern, dates) else None,
                     effective_dates=days, effective_date_text=dates or None,
                     employees_affected=affected, status=withdrawn[1] if withdrawn else None,
                     review_reason="Unlinked Missouri revision" if revised else None, **location(place))


def tennessee(doc, base, year):
    names = ["Date of Posting", "Company", "County", "Affected Workers", "Closure/Layoff Date", "Notice/Type"]
    tables = []
    for table in doc.find_all("table"):
        section = table.find_previous(["h2", "h3"])
        if section and label(section) == f"{year} WARN Notices":
            tables.append(table)
    if len(tables) != 1 or heading(tables[0]) != names:
        raise ValueError("Missing Tennessee annual report")
    for row, (posted, name, county, count, timing, uid) in data_rows(tables[0]):
        published = required_date(posted)
        if not published.startswith(str(year)) or not re.fullmatch(r"#\d+", uid):
            raise ValueError("Invalid Tennessee notice")
        precise = re.fullmatch(r"\d{1,2}[-/]\d{1,2}[-/]\d{4}", timing)
        conditional = re.search(r"\bconditional\b", timing, re.I)
        # July's filing numbers follow the fiscal year. Don't infer dates from the ID.
        yield record(name, posted_date=published, source_notice_number=uid[1:], county=county,
                     source_url=attachment(row, base), employees_affected=count,
                     effective_date=timing if precise else None, effective_date_text=timing or None,
                     review_reason="Conditional Tennessee notice" if conditional else None)
