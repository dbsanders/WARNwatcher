"""DWD publishes an initial row and later corrections in the same monthly table."""

from collections import Counter
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from ..common import date, number, record
from .html import attachment, cells, data_rows, group_documents, heading, label, location, required_date


_HEADER = ["Company", "City", "Affected Workers (Change)", "Notice Received",
           "Original Notice Type / Update Type", "Layoff Begin Date", "NAICS Description", "County",
           "Workforce Development Area"]
_TYPES = {"CL": "Closure", "WR": "Workforce Reduction", "Unknown": None}


def _name(value):
    return "".join(value.casefold().split())


def _references(table, base):
    # The index points to the original month. Its reason and posting month
    # can differ from the actual update, so use neither to change a filing.
    for row in table.find_all("tr")[1:]:
        values = cells(row)
        target = urlsplit(attachment(row, base) or "")
        if (len(values) != 2 or not values[0] or not target.fragment or target.query
                or target.path.rstrip("/") != urlsplit(base).path.rstrip("/")):
            raise ValueError("Unrecognized DWD update reference")
        yield target.fragment, _name(values[0])


def wisconsin(doc, base, year):
    title = doc.find("h1")
    if not title or not label(title).startswith(f"{year} Layoff Notices"):
        raise ValueError("No current Wisconsin report")
    filings = []
    references, updates = Counter(), Counter()
    for table in doc.find_all("table"):
        columns = heading(table)
        if columns == ["Company", "Reason for Update"]:
            references.update(_references(table, base))
            continue
        if columns != _HEADER:
            raise ValueError("Unexpected WI table")
        section = table.find_previous("h2")
        month = section.get("id") if section else None
        current = None
        sequence = 0
        for row, values in data_rows(table):
            name, place, raw_count, received, change_type, effective, _, county, _ = values
            link = attachment(row, base)
            if not link:
                raise ValueError("Missing DWD source document")
            # DWD sometimes appends an explanatory footnote below the employer link.
            employer = name.split(" * ", 1)[0]
            update = re.fullmatch(r"UPDATE (\d+)\s*[-–]\s*(.+)", employer, re.I)
            count = number(re.sub(r"\s*\([+-]?\d[\d,]*\)\s*$", "", raw_count))
            when = required_date(received)
            if not update:
                sequence = 0
                filename = PurePosixPath(urlsplit(link).path).name
                if not filename.endswith(".pdf") or change_type not in _TYPES or not when.startswith(str(year)):
                    raise ValueError("Invalid DWD original record")
                current = record(employer, received_date=when, effective_date=effective, county=county,
                                 employees_affected=count, notice_type=_TYPES[change_type],
                                 key=filename, source_url=link, **location(place))
                filings.append(current)
                continue

            # The leading number is the revised total. Parenthetical values are deltas.
            sequence += 1
            changes = set(re.split(r",\s*", change_type))
            if (not current or int(update[1]) != sequence or _name(update[2]) != _name(current["company"])
                    or place != current["reported_location"] or county != current["county"]
                    or when < (current.get("updated_date") or current["received_date"])
                    or changes - {"CL", "WR", "LS", "AW", "OC", "RN"}):
                raise ValueError("Unmatched or out-of-order DWD update")
            updates[month, _name(current["company"])] += 1
            current.update(updated_date=when, source_url=link, update_sequence=sequence,
                           employees_affected=count, effective_date=date(effective))
            if change_type in _TYPES:
                current["notice_type"] = _TYPES[change_type]
            if "RN" in changes:
                current["status"] = "withdrawn"
    # A missing update can silently undo a withdrawal or correction while the
    # number of original filings stays constant. Unindexed updates are valid.
    if references - updates:
        raise ValueError("Missing referenced DWD update")
    return group_documents(filings)
