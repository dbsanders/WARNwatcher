"""Strict, small helpers for the agency HTML adapters."""

import re
from urllib.parse import quote, urljoin, urlsplit

from bs4 import BeautifulSoup

from ..common import date, number, text


def document(data, *, table=True):
    """An interrupted transfer can otherwise look like a smaller, valid table."""
    if not isinstance(data, bytes):
        raise ValueError("Expected source bytes")
    if b"</html>" not in data.lower() or (table and b"</table>" not in data.lower()):
        raise ValueError("Incomplete agency page")
    doc = BeautifulSoup(data, "html.parser")
    if doc.contains_replacement_characters:
        raise ValueError("Unreadable agency page")
    if table and len(re.findall(rb"<table\b", data, re.I)) != len(re.findall(rb"</table>", data, re.I)):
        raise ValueError("Unclosed table")
    return doc


def label(node):
    return " ".join(node.get_text(" ", strip=True).split())


def cells(row):
    return [label(cell) for cell in row.find_all(("th", "td"), recursive=False)]


def heading(table):
    row = table.find("tr")
    return cells(row) if row else []


def select_table(doc, names):
    matches = [table for table in doc.find_all("table") if heading(table) == names]
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous agency table")
    return matches[0]


def data_rows(table, *, spacers=False):
    size = len(heading(table))
    count = 0
    for row in table.find_all("tr")[1:]:
        values = cells(row)
        if spacers and not any(values) and len(values) in (1, size):
            continue
        if len(values) != size:
            raise ValueError("Changed agency row width")
        yield row, values
        count += 1
    if not count:
        raise ValueError("No data rows")


def linked(base, href):
    """Restrict links to the official host, including links shown to readers."""
    url = urljoin(base, href.strip())
    parsed = urlsplit(url)
    if (not href.strip() or parsed.scheme != "https" or parsed.netloc != urlsplit(base).netloc
            or "\\" in url or any(ord(c) < 32 for c in url)):
        raise ValueError("Unexpected source link")
    return quote(url, safe=":/?#[]@!$&'()*+,;=%~")


def attachment(row, base):
    link = row.find("a", href=True)
    return linked(base, link["href"]) if link else None


def required_date(value):
    result = date(value)
    if not result:
        raise ValueError("Missing filing date")
    return result


def precise_count(value):
    """A headcount may be an interval, FTE value or qualifier. Preserve its label."""
    if not text(value):
        return {}
    if re.fullmatch(r"[0-9,]+", value):
        return {"employees_affected": number(value)}
    if re.fullmatch(r"(?:up to \d+|\d+-\d+|\d+\.\d+|TBA)", value, re.I):
        return {"reported_count": value}
    raise ValueError("Unrecognized headcount")


def location(value):
    """Don't label statewide, regional or multi-site text as a city."""
    result = {"reported_location": text(value)}
    if not text(value) or re.search(
        r"[,/&]|\b(?:and|or|nationwide|statewide|county|borough|multiple|unknown|remote|"
        r"unspecified|various|location[s]?|North Slope|Island|Utah|South Dakota)\b", value, re.I
    ):
        return result
    result["city"] = value
    return result


def group_documents(items):
    """Group only matches on an explicit document and employer, with unique site rows."""
    groups = {}
    output = []
    for row in items:
        key = row["key"]
        if not key:
            output.append(row)
            continue
        groups.setdefault(key, []).append(row)
    for rows in groups.values():
        first = rows[0]
        if len(rows) == 1:
            output.append(first)
            continue
        by_location = {}
        for row in rows:
            if any(first[k] != row[k] for k in (
                "company", "received_date", "notice_date", "notice_type", "status", "effective_date"
            )):
                raise ValueError("Multiple events linked to one document")
            site = {k: row[k] for k in ("city", "county", "address", "employees_affected", "effective_date")}
            site["reported_location"] = row["reported_location"]
            site_id = (site["reported_location"], site["county"])
            if not any(site_id) or by_location.setdefault(site_id, site) != site:
                raise ValueError("Ambiguous document locations")
        sites = list(by_location.values())
        if len(sites) > 1:
            counts = [site["employees_affected"] for site in sites]
            first.update(city=None, county=None, address=None, worksites=sites,
                         reported_location=None, count_scope="site",
                         employees_affected=sum(counts) if None not in counts else None)
        output.append(first)
    return output
