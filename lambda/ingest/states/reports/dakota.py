"""North Dakota's cumulative table, including wrapped employers and remote totals."""

import datetime as dt
import re

from ..common import date, number, record
from ._document import one_link, pages

URL = "https://www.jobsnd.com/documents"
_HEADER = ["Company Name", "Location", "WARN Dated", "Date of Layoff/Closure", "Number Laid Off/Affected", "Notes"]
_WITHDRAWAL = r"(?:withdrawn|withdrawal|rescinded|rescission|cancelled|canceled|cancellation)"
_REMOTE = re.compile(r"(?P<closure>(?:(?:north )?dakota )?remote work unit closure; )?"
                     r"(?P<count>[\d,]+) remote workers reside in north dakota\.?", re.I)


def _classification(note):
    """Accept affirmative labels only. A narrative may negate or mix actions."""
    label = note.strip().rstrip(".").casefold()
    if re.fullmatch(r"(?:(?:warn )?(?:notice|filing) (?:has been |was |is )?)?" + _WITHDRAWAL, label):
        return {"status": "withdrawn"}
    if re.search(r"\b" + _WITHDRAWAL + r"\b", label):
        return {"review_reason": "Ambiguous North Dakota withdrawal"}
    action = re.fullmatch(r"(?:(permanent|temporary) )?(closure|layoffs?)(?: due to contract termination)?", label)
    if action:
        return {"notice_type": "Closure" if action[2] == "closure" else "Layoff",
                "layoff_type": action[1].title() if action[1] else None}
    remote = _REMOTE.fullmatch(label)
    if remote and remote["closure"]:
        return {"notice_type": "Closure"}
    return {}


def _affected(count, location, note):
    # A substring search can turn "5-10 reported in ND" into an exact 10,
    # or treat a qualified nationwide estimate as an in-state headcount.
    label = count[1:-1] if count.startswith("(") and count.endswith(")") else count
    explicit = re.fullmatch(r"([\d,]+) reported in ND", label, re.I)
    remote = _REMOTE.fullmatch(note)
    if explicit:
        local = number(explicit[1])
        if remote and local != number(remote["count"]):
            raise ValueError("Conflicting North Dakota counts")
        return local
    if remote:
        local = number(remote["count"])
        if re.fullmatch(r"[\d,]+", count) and local > number(count):
            raise ValueError("North Dakota subset exceeds total")
        return local
    if "nationwide" in location.casefold() or re.fullmatch(r"\d+\+", count):
        return None
    return number(count)


def _effective(value, filed):
    if not value or value.casefold() == "not stated":
        return None
    normalized = re.sub(r"^(starts|began|beginning)\s+", "", value, flags=re.I)
    start, _, stop = normalized.partition(" - ")
    start = date(start)
    # Several rows have an impossible interval or an effective year a
    # decade away from the filing. Preserve the raw string for review.
    if (stop and date(stop) < start) or abs(int(start[:4]) - int(filed[:4])) > 2:
        return None
    return start


def _row(cells, context, url):
    if len(cells) < 4 or len(cells) > 6:
        raise ValueError("Incorrect North Dakota columns")
    company, location, filed, *rest = cells
    if not date(filed):
        raise ValueError("Missing North Dakota notice date")
    if len(rest) == 1 or (len(rest) > 1 and re.fullmatch(r"\d+\+?", rest[0])):
        rest.insert(0, "")
    effective, count, *notes = rest
    note = " ".join(context["notes"] + notes)
    company = " ".join([*context["company"], company])
    location = " ".join([*context["location"], location])
    affected = _affected(count, location, note)
    city = re.fullmatch(r"([^,&]+), ND", location)
    return record(company, city=city[1] if city else None, reported_location=location,
                  notice_date=filed, effective_date=_effective(effective, date(filed)),
                  reported_effective=effective or None, employees_affected=affected,
                  reported_count=" ".join([*context["count"], count]), count_scope="row",
                  source_url=url, **_classification(note))


def _parse(doc, url):
    notices = []
    for index, page in enumerate(doc, 1):
        # The ND PDF encodes a complete line as a single text object.
        # Preserve the layout to distinguish it from a wrapped note.
        lines = [s.rstrip() for s in page.extract_text(extraction_mode="layout").splitlines() if s.strip()]
        if not lines or lines.pop().strip() != f"{index} of {len(doc)}":
            raise ValueError("North Dakota page count mismatch")
        if index == 1:
            if (len(lines) < 3 or "WARN Notices Received by Job Service North Dakota" not in lines.pop(0)
                    or re.split(r"\s{2,}", lines.pop(0).strip()) != _HEADER):
                raise ValueError("North Dakota headers changed")
        context = {"company": [], "location": [], "count": [], "notes": []}
        for line in lines:
            cells = re.split(r"\s{2,}", line.strip())
            if len(cells) == 1 and len(line) - len(line.lstrip()) > 200:
                context["notes"].append(cells[0])
            elif len(cells) == 1 and not line.startswith(" "):
                context["company"].append(cells[0])
            elif len(cells) == 2 and line.startswith(" ") and "nationwide" in cells[1].lower():
                context["location"].append(cells[0])
                context["count"].append(cells[1])
            else:
                notices.append(_row(cells, context, url))
                for parts in context.values():
                    parts.clear()
        if any(context.values()):
            raise ValueError("Truncated North Dakota record")
    return notices


def collect(get, year):
    url = one_link(URL, get, lambda label, path: re.fullmatch(r"WARN Notices \d{4} to Present", label, re.I)
                   and path.startswith("/sites/www/files/") and path.endswith(".pdf"))
    notices = _parse(pages(get(url)), url)
    if not notices or max(dt.date.fromisoformat(row["notice_date"]).year for row in notices) not in {year, year - 1}:
        raise ValueError("Stale North Dakota report")
    return notices
