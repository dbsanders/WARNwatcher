"""Public notice indexes. Never download letters or worker attachments."""

import re
from urllib.parse import urlsplit

from ..common import date, number, record
from .html import label, linked, required_date


def west_virginia(doc, base, year):
    """Only extract fields published on the current year's agency index."""
    blocks = [section for section in doc.find_all("details")
              if section.summary and label(section.summary) == f"{year} WARN Listings"]
    if len(blocks) != 1:
        raise ValueError("Missing or duplicate current WV list")
    seen = {}
    links = {}
    for anchor in blocks[0].find_all("a"):
        url = linked(base, anchor["href"])
        if not re.fullmatch(r"/wp-content/uploads/[^?#]+\.pdf", urlsplit(url).path, re.I):
            raise ValueError("Unexpected WV notice link")
        title = label(anchor).replace("_", " ")
        # A supplemental letter isn't a second WARN. There may be no reliable
        # way to associate it with one specific PDF without reading the letter.
        if re.search(r"\b(?:supplement(?:al)?|amendment|addendum|update)\b", title, re.I):
            continue
        if not title or title.casefold().startswith("download "):
            raise ValueError("Missing WV employer")
        name = re.sub(r"^WARN Notice(?: State)?\s*[–-]\s*(?:West Virginia )?", "", title, flags=re.I)
        period = str(year)
        details = {}
        full_date = re.search(r"\s(\d{1,2}-\d{1,2}-\d{2,4})$", name)
        partial_date = re.search(r"\s(\d{1,2})-(20\d\d)$", name)
        if full_date:
            day = required_date(full_date[1])
            details["document_date"] = day
            period = day[:7]
            name = name[:full_date.start()]
        elif partial_date:
            period = f"{partial_date[2]}-{int(partial_date[1]):02d}"
            date(period + "-01")
            name = name[:partial_date.start()]
        if not period.startswith(str(year)):
            raise ValueError("WV index year mismatch")
        employer = re.sub(r"(?:\s(?:January|February|March|April|May|June|July|August|September|"
                          r"October|November|December))?\s+WARN$", "", name, flags=re.I)
        if not employer or employer.casefold().startswith("warn "):
            raise ValueError("Ambiguous WV employer")
        if links.setdefault(url, title) != title:
            raise ValueError("One WV letter has conflicting captions")
        if title in seen:
            # The same caption can point to two copies of one notice.
            item = seen[title]
            if url != item["source_url"] and url not in item.get("alternate_documents", []):
                item.setdefault("alternate_documents", []).append(url)
            continue
        seen[title] = record(employer, key=title, source_url=url, report_period=period,
                             classification="index_only", **details)
    return list(seen.values())


_EMPLOYER = re.compile(r"^(?:Legal Employer|Employer|Company(?: Name)?|Seller):\s*(.+)$", re.I)
_LOCAL_TOTAL = re.compile(
    r"^(?:Hawaii-based employees affected|Employees affected by partial closing|"
    r"Total employees affected(?: statewide)?|Total number of employees to be terminated):\s*([\d,]+)$", re.I)
_DATE = re.compile(
    r"^(?:Date employees were affected|Date of closing|(?:Scheduled|Permanent|Worksite) closure date|"
    r"Closure scheduled|Layoff effective):\s*([a-z]+ \d{1,2}, \d{4})$", re.I)


def _sections(doc):
    """Read only agency summary fields, excluding the contact and PDF sections."""
    blocks = {}
    for heading in doc.find_all("h2"):
        name = label(heading)
        if name not in ("Date Department Received WARN", "Number of Affected Employees (Total)",
                        "Company/Employer Information", "Date of Closure or When Employees Will Be Affected"):
            continue
        body = heading.find_next_sibling()
        if name in blocks or not body or body.name not in ("p", "ul"):
            raise ValueError("Changed HI summary")
        blocks[name] = [label(li) for li in body.find_all("li", recursive=False)] or [label(body)]
    if len(blocks) != 4:
        raise ValueError("Incomplete HI summary")
    return blocks


def hawaii(doc, base, year):
    """One authorized summary or several complete summaries wrapped in <article>."""
    seen = set()
    for summary in doc.select("article[data-source-url]") or [doc]:
        source = summary.get("data-source-url") or summary.select_one("link[rel=canonical][href]")["href"]
        url = linked(base, source)
        if not re.fullmatch(r"/wdd/warn-notices/warn-notice-[\w%-]+/", urlsplit(url).path):
            raise ValueError("Unexpected HI summary link")
        if url in seen:
            raise ValueError("Duplicate HI summary")
        seen.add(url)
        sections = _sections(summary)
        received = required_date(sections["Date Department Received WARN"][0])
        employer = _EMPLOYER.fullmatch(sections["Company/Employer Information"][0])
        if not employer:
            raise ValueError("Missing HI employer")
        # Neither company size nor the nationwide total is a Hawaii headcount.
        counts = {number(match[1]) for line in sections["Number of Affected Employees (Total)"]
                  if (match := _LOCAL_TOTAL.fullmatch(line))}
        dates = {date(match[1]) for line in sections["Date of Closure or When Employees Will Be Affected"]
                 if (match := _DATE.fullmatch(line))}
        if len(counts) > 1:
            raise ValueError("Conflicting HI totals")
        title = label(summary.h1) if summary.h1 else ""
        kind = re.search(r"\b(?:closure|workforce reduction|layoff|furlough)\b", title, re.I)
        duration = re.search(r"\b(?:temporary|permanent)\b", title, re.I)
        yield record(employer[1], received_date=received, key=url, source_url=url,
                     effective_date=next(iter(dates)) if len(dates) == 1 else None,
                     employees_affected=next(iter(counts), None), count_scope="company",
                     notice_type=kind.group() if kind else None, layoff_type=duration.group() if duration else None)
