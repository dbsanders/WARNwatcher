"""Single-page state lists, preserving the meaning of each agency's fields."""

import re
from urllib.parse import urlsplit

from ..common import date, number, record, text
from .html import (attachment, data_rows, group_documents, heading, label, location,
                   precise_count, required_date, select_table)


def alaska(doc, base, year):
    names = ["Company", "Location", "Notice Date", "Layoff Date", "Employees Affected", "Notes"]
    data = select_table(doc, names)
    for row, (employer, place, posted, effective, count, notes) in data_rows(data, spacers=True):
        link = attachment(row, base)
        # The agency's footnote identifies starred dates as postmarks.
        reported = required_date(posted.removesuffix("*"))
        timing = ({"postmark_date": reported, "report_period": reported[:7]}
                  if posted.endswith("*") else {"notice_date": reported})
        if text(effective):
            if re.fullmatch(r"(?:Starting )?\d+/\d+/\d+", effective):
                timing["effective_date"] = date(effective.removeprefix("Starting "))
            else:
                timing["effective_date_text"] = effective
        details = precise_count(re.sub(r" Alaska Workers?$", "", count, flags=re.I))
        action = re.search(r"\b(?:closure|layoff)\b", notes, re.I)
        duration = re.search(r"\b(?:permanent|temporary)\b", notes, re.I)
        yield record(employer, source_url=link, key=urlsplit(link).path if link else None,
                     notice_type=action.group() if action else None, status=notes if re.search(
                         "withdrawn|rescinded|cancelled", notes, re.I) else None,
                     layoff_type=duration.group() if duration else None, source_description=text(notes),
                     **location(place), **details, **timing)


def south_dakota(doc, base, year):
    names = ["Company", "Location", "Date Received", "Employees Affected"]
    items = []
    for row, (employer, place, received, count) in data_rows(select_table(doc, names)):
        link = attachment(row, base)
        local = re.fullmatch(r"([\d,]+) \(South Dakota\)", count, re.I)
        national = re.fullmatch(r"([\d,]+) \(nationwide\)", count, re.I)
        residents = re.fullmatch(r"([\d,]+) \(([\d,]+) reside in South Dakota\)", count, re.I)
        if national:
            totals = {"national_count": number(national[1]), "reported_count": count}
        elif residents:
            # Residents aren't necessarily the same as workers at a particular site.
            totals = {"resident_count": number(residents[2]), "reported_count": count}
        elif local:
            totals = {"employees_affected": number(local[1]), "reported_count": count}
        else:
            totals = precise_count(count)
        items.append(record(employer, received_date=required_date(received), source_url=link,
                            key=link, **location(place), **totals))
    return group_documents(items)


def nebraska(doc, base, year):
    names = ["Date", "Company", "Jobs Affected", "Location"]
    data = select_table(doc, names)
    title = data.find_previous(("h1", "h2", "h3", "h4", "p", "strong"))
    if not title or not re.fullmatch(r"WARN Notices received by the State of Nebraska", label(title), re.I):
        raise ValueError("Not the Nebraska WARN list")
    for row, (received, employer, jobs, place) in data_rows(data):
        link = attachment(row, base)
        yield record(employer, received_date=required_date(received), source_url=link, key=link,
                     **location(place), **precise_count(jobs))


def maryland(doc, base, year):
    """MD explicitly combines multiple legal programs without a row-level discriminator."""
    names = ["Notice Date", "NAICS Code", "Company", "Location", "Local Area", "Total Employees",
             "Effective Date", "Type"]
    data = select_table(doc, names)
    title = data.find_previous(("h2", "h3"))
    if not title or label(title) != "WARN / ESA / Other Dislocations Log":
        raise ValueError("Not the Maryland dislocations log")
    for _, values in data_rows(data):
        posted, industry, employer, address, area, count, effective, kind = values
        where = re.fullmatch(r"([\d,]+)\s*\(Remote (?:service )?workers? in (?:MD|Maryland)\)", count, re.I)
        timing = re.split(r"\s*[-–]\s*", effective)
        if len(timing) > 2:
            raise ValueError("Unexpected MD date range")
        start = date(timing[0])
        end = required_date(timing[1]) if len(timing) == 2 else None
        # Retain even an inverted range as written without silently repairing it.
        yield record(employer, notice_date=required_date(posted), classification="unconfirmed",
                     employees_affected=number(where[1] if where else count), count_scope="company",
                     address=address, local_area=area, naics=industry, notice_type=kind,
                     effective_date=None if end and (not start or end < start) else start,
                     effective_date_text=effective if end else None)


def utah(doc, base, year):
    names = ["Date of Notice", "Company Name", "Location", "Affected Workers"]
    years = set()
    filings = {}
    for table in doc.find_all("table"):
        period = table.find_previous("h2")
        if not period or not re.fullmatch(r"20\d\d", label(period)):
            continue
        parsed_year = int(label(period))
        if parsed_year not in (year, year - 1):
            continue
        if heading(table) != names or parsed_year in years:
            raise ValueError("Unexpected UT table")
        years.add(parsed_year)
        for _, (posted, employer, place, raw_count) in data_rows(table):
            issued = required_date(re.sub(r" Updated$", "", posted, flags=re.I))
            if int(issued[:4]) != parsed_year:
                raise ValueError("UT date outside listed year")
            name = re.sub(r" \(Amended\)$", "", employer, flags=re.I)
            count = re.sub(r" Revised$", "", raw_count, flags=re.I)
            item = record(name, notice_date=issued, employees_affected=count, **location(place),
                          amended=name != employer or count != raw_count or "updated" in posted.casefold())
            # Only link explicit revisions for the exact same employer, site and date.
            key = (name, place, issued)
            prior = filings.get(key)
            if prior and prior["amended"] == item["amended"] and prior != item:
                raise ValueError("Ambiguous Utah figures")
            if not prior or item["amended"]:
                filings[key] = item
    if year not in years:
        raise ValueError("Missing current Utah table")
    return list(filings.values())


def indiana(doc, base, year):
    names = ["Company", "City", "Affected Workers", "Notice Date", "LO/CL Date", "NAICS",
             "Description of Work/Industry", "Notice Type", ""]
    kinds = {"CL": "Closure", "LO": "Layoff", "L/O": "Layoff", "TR": "Transfer", "RH": "Reduction in Hours"}
    in_archive = False
    for row, (employer, place, count, issued, effective, naics, _, kind, _) in data_rows(select_table(doc, names)):
        # The full HTML includes rows back to 2008. Some old records have no dates.
        day = date(issued)
        if not day:
            if not in_archive:
                raise ValueError("Undated IN row in current data")
            continue
        if int(day[:4]) < year - 1:
            in_archive = True
            continue
        link = attachment(row, base)
        amendment = re.search(r"\s*-?Revised \(([\d/]+)\)(?:/td>)?$", employer, re.I)
        if amendment:
            employer = employer[:amendment.start()]
        extras = {}
        if text(effective):
            if re.fullmatch(r"\d+/\d+/\d+", effective):
                extras["effective_date"] = date(effective)
            elif re.fullmatch(r"[\d/ ,–-]+", effective):
                extras["effective_date_text"] = effective
            else:
                raise ValueError("Unexpected IN effective date")
        yield record(employer, source_url=link, city=place, notice_date=day,
                     processed_date=amendment[1] if amendment else None, employees_affected=count,
                     notice_type=kinds.get(kind, text(kind)), naics=naics, **extras)
