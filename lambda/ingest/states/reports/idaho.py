"""Read the current Idaho workbook-as-PDF using its ruled cells."""

from bisect import bisect_right
import re

from ..common import date, number, record, text
from ._document import one_link, pages, positions

URL = "https://www.labor.idaho.gov/Businesses/Layoff-Assistance/"
_COLUMNS = ("Date of Letter", "Updates", "Company", "Address", "City", "State", "Zip",
            "No. of Employees Affected", "Effective or Commencing Date")


def _bounds(values):
    # The outlines are drawn a fraction of a point beyond the grid.
    result = []
    for value in sorted(values):
        if not result or value - result[-1] > 1:
            result.append(value)
    return result


def _cells(page):
    # Only the borders extending across a whole row delimit notices. Internal
    # address rows can contain several sites sharing a single affected count.
    x_edges, y_edges = [], []
    ops = page.get_contents().operations
    for (start, op), (finish, end_op) in zip(ops, ops[1:]):
        if op != b"m" or end_op != b"l":
            continue
        x, y = start
        x2, y2 = finish
        if x == x2 and abs(y - y2) > 15:
            x_edges.append(x)
        if y == y2 and abs(x - x2) > page.mediabox.width * .65:
            y_edges.append(y)
    xs, ys = _bounds(x_edges), _bounds(y_edges)
    if len(xs) != len(_COLUMNS) + 1 or len(ys) < 3:
        raise ValueError("Idaho report grid changed")
    rows = [[[] for _ in _COLUMNS] for _ in ys[1:]]
    outside = []
    for x, y, value in positions(page):
        if y < ys[0] or y > ys[-1]:
            outside.append(value)
            continue
        if not xs[0] <= x < xs[-1]:
            raise ValueError("Text outside Idaho report columns")
        rows[bisect_right(ys, y) - 1][bisect_right(xs, x) - 1].append(value)
    if "State of Idaho" not in outside or "WARN Act Notices" not in outside:
        raise ValueError("Wrong Idaho report")
    if tuple(" ".join(c) for c in rows.pop()) != _COLUMNS:
        raise ValueError("Idaho report columns changed")
    return reversed(rows)


def _parse_row(row, url):
    letter, changes, company, address, city, state, zipcode, affected, when = (" ".join(c) for c in row)
    # Keep the total attached to the Idaho notice. Do not attribute the
    # nationwide number to the local worksite or add it to the state figure.
    split = re.fullmatch(r"([\d,]+)?\s*\(([\d,]+) in ID\)", affected, re.I)
    extra = {}
    if split:
        extra["reported_total"] = number(split[1])
        count = number(split[2])
        if extra["reported_total"] is not None and extra["reported_total"] < count:
            raise ValueError("Idaho subset exceeds total")
    elif re.fullmatch(r"[\d,]+\s*[-–]\s*[\d,]+", affected):
        count = None
        extra["reported_count_range"] = affected
    else:
        count = number(affected)
    if not date(letter) or not (address or city):
        raise ValueError("Incomplete Idaho notice")
    dates = [date(d) for d in when.split()]
    effective = dates[0] if len(dates) == 1 else None
    if len(dates) > 1:
        extra["reported_effective_dates"] = dates
    received = re.search(r"\breceived\s+([\d/]+)", changes, re.I)
    if len(row[3]) > 1:
        addresses, cities, states, zips = row[3:7]
        if (len(cities) not in {1, len(addresses)}
                or any(len(parts) not in {0, 1, len(addresses)} for parts in (states, zips))):
            raise ValueError("Ambiguous Idaho address group")
        extra["worksites"] = [
            {"address": addr, "city": cities[0] if len(cities) == 1 else cities[i],
             "county": None, "effective_date": effective, "employees_affected": None,
             "reported_state": states[i] if len(states) > 1 else text(state),
             "postal_code": zips[i] if len(zips) > 1 else text(zipcode)}
            for i, addr in enumerate(addresses)
        ]
        address = " | ".join(addresses)
        city = cities[0] if len(set(cities)) == 1 else None
        state = states[0] if len(set(states)) == 1 else None
        zipcode = zips[0] if len(set(zips)) == 1 else None
    return record(company, notice_date=letter, received_date=received[1] if received else None,
                  effective_date=effective, address=address, city=city, reported_state=text(state),
                  postal_code=text(zipcode), employees_affected=count, count_scope="row",
                  status=changes, source_url=url, **extra)


def collect(get, year):
    path = one_link(URL, get, lambda label, path: label.lower().startswith("idaho warn notices")
                    and path.startswith("/wp-content/uploads/") and path.endswith(".pdf"))
    results = [_parse_row(row, path) for page in pages(get(path)) for row in _cells(page)]
    if not results or max(int(row["notice_date"][:4]) for row in results) not in {year, year - 1}:
        raise ValueError("Stale or missing Idaho report")
    return results
