"""Follow every page of the agency's visible, unfiltered WARN listing."""

import re
from urllib.parse import urlsplit

from ..common import record
from .html import attachment, data_rows, document, label, linked, select_table


_HEADER = ["Track #", "Notification Date", "Layoff Type", "Count", "Employer", "City", "NoticeLink"]


def _page_number(base, href):
    parsed = urlsplit(linked(base, href))
    match = re.fullmatch(r"page=(\d+)", parsed.query)
    if parsed.path.lower() != "/layoff/warn" or not match or parsed.fragment:
        raise ValueError("Unexpected Oregon page URL")
    return int(match[1])


def oregon(doc, base, get):
    last_page = None
    seen = set()
    for page in range(1, 41):
        table = select_table(doc, _HEADER)
        current = doc.select_one(".pagination li.active")
        last = doc.select_one(".pagination .PagedList-skipToLast a")
        following = doc.select_one(".pagination a[rel=next]")
        if not current or label(current) != str(page) or not last or not following:
            raise ValueError("Missing Oregon pagination")
        total = _page_number(base, last["href"]) if last.get("href") else page
        if last_page is None:
            last_page = total
        if total != last_page or page > total or total > 40:
            raise ValueError("Oregon page total changed or exceeds the limit")
        size = 0
        for row, (track, when, category, affected, company, place, _) in data_rows(table):
            size += 1
            day = re.fullmatch(r"(\d{1,2}/\d{1,2}/\d{4})(?: 12:00:00 AM)?", when)
            link = attachment(row, base)
            if (not track.isdigit() or track in seen or not day or not category or not link
                    or urlsplit(link).path.lower() != f"/layoff/warn/uploadindex/{track}"):
                raise ValueError("Invalid or duplicate Oregon track")
            seen.add(track)
            # The agency sometimes reports a city in a different state.
            yield record(company, source_notice_number=track, notice_date=day[1], notice_type=category,
                         employees_affected=affected, city=place, source_url=link)
        href = following.get("href")
        if page == last_page:
            if href:
                raise ValueError("Unexpected Oregon continuation")
            return
        if size != 20 or not href or _page_number(base, href) != page + 1:
            raise ValueError("Missing Oregon page or rows")
        doc = document(get(linked(base, href)))
    raise ValueError("Oregon pagination limit exceeded")
