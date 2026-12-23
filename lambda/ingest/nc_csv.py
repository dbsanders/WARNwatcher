"""North Carolina Commerce annual WARN summaries. No detail letters or attachments."""

import csv
import datetime as dt
from collections import defaultdict
from html.parser import HTMLParser
from io import StringIO
import re
from urllib.parse import urljoin, urlsplit

import repair_formats


class ReportPage(HTMLParser):
    def __init__(self, content):
        super().__init__()
        self.links = []
        self.href = None
        self.rows = 0
        self.in_body = False
        self.feed(content.decode("utf-8-sig"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.label = ""
        elif tag == "tbody":
            self.in_body = True
        elif tag == "tr" and self.in_body:
            self.rows += 1

    def handle_data(self, text):
        if self.href:
            self.label += text

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            self.links.append((self.href, " ".join(self.label.lower().split())))
            self.href = None
        elif tag == "tbody":
            self.in_body = False


def annual_pages(landing, content, year, previous):
    # Keep the previous year's discovered HTML page even after it leaves the
    # index. The historical archive also contains PDFs, which are out of scope.
    pages = {}
    if year - 1 in previous:
        pages[year - 1] = previous[year - 1]["url"]
    found = {}
    for href, label in ReportPage(content).links:
        if not ("warn" in label and "summary" in label) or "archive" in label:
            continue
        match = re.search(r"\b(20\d\d)\b", label)
        if not match or int(match[1]) not in (year - 1, year):
            continue
        period = int(match[1])
        url = urljoin(landing, href)
        if found.setdefault(period, url) != url:
            raise ValueError("Ambiguous NC annual links")
    if not found or max(found) < max(previous, default=0):
        raise ValueError("NC current annual page missing")
    return {**pages, **found}


def export_link(url, content):
    page = ReportPage(content)
    exports = {urljoin(url, href) for href, label in page.links
               if "export" in label and urlsplit(href).path.lower().endswith(".csv")}
    if len(exports) != 1:
        raise ValueError("Expected one NC CSV export")
    return exports.pop(), page.rows


def optional(value):
    value = (value or "").strip()
    return None if value.lower() in ("", "n/a", "unknown", "not available", "tbd", "-") else value


def date(value):
    return dt.datetime.strptime(value, "%m/%d/%Y").date().isoformat() if value else None


def common(values):
    values = set(values)
    return values.pop() if len(values) == 1 else None


EMPLOYER = "warn notice: warn notice name"
SITE_COUNT = "number affected at this location"
COMPANY_COUNT = "company total"
HEADERS = {"county", "warn number", "date of notice", "date received by nc", "effective date",
           EMPLOYER, "warn notice type", "type of layoff or closure", "address 1", "city"}


def parse_csv(data, year, expected_rows, review):
    # Commerce writes a complete line for each site. CSV alone accepts EOF
    # halfway through the final city, even with a matching table row count.
    if not data.endswith(b"\n"):
        raise ValueError("Truncated NC final row")
    reader = csv.DictReader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    fields = [" ".join(field.lower().split()) for field in reader.fieldnames or []]
    fields = repair_formats.resolve("NC", fields)
    if not HEADERS.issubset(fields) or len(set(fields)) != len(fields):
        raise ValueError("Unexpected NC headers")
    count_key = SITE_COUNT if SITE_COUNT in fields else COMPANY_COUNT
    if count_key not in fields:
        raise ValueError("Missing NC count scope")
    reader.fieldnames = fields
    filings = defaultdict(list)
    row_count = 0
    for row in reader:
        if None in row or None in row.values():
            raise ValueError("Truncated NC row")
        row = {k: optional(v) for k, v in row.items()}
        number = row["warn number"]
        if not row[EMPLOYER] or not re.fullmatch(rf"{year}\d{{5}}", number or ""):
            raise ValueError("Invalid NC filing")
        count = row[count_key]
        if count and not re.fullmatch(r"\d+|\d{1,3}(,\d{3})+", count):
            raise ValueError("Invalid NC count")
        row["count"] = int(count.replace(",", "")) if count else None
        for key in ("date of notice", "date received by nc", "effective date"):
            row[key] = date(row[key])
        filings[number].append(row)
        row_count += 1

    if not row_count or (expected_rows and expected_rows != row_count):
        raise ValueError("Incomplete NC export")
    notices = []
    for number, rows in filings.items():
        # Each row gives a worksite. Collapse exact duplicates, never combine
        # competing counts for the same site or repeated filing-wide totals.
        sites = {}
        conflicts = False
        for row in rows:
            location = tuple(" ".join((row[key] or "").casefold().split())
                             for key in ("city", "county", "address 1"))
            if sites.setdefault(location, row) != row:
                conflicts = True
                break
        filing_fields = (EMPLOYER, "date of notice", "date received by nc", "warn notice type",
                         "type of layoff or closure", "status")
        if conflicts or any(len({row.get(k) for row in rows}) > 1 for k in filing_fields):
            review.append({"state": "NC", "number": number, "reason": "inconsistent filing or site"})
            continue
        counts = [r["count"] for r in sites.values()]
        if count_key == SITE_COUNT:
            total = None if None in counts else sum(counts)
        elif len(set(counts)) != 1:
            review.append({"state": "NC", "number": number, "reason": "conflicting company totals"})
            continue
        else:
            total = counts[0]
        worksites = [
            {"city": r["city"], "county": r["county"], "address": r["address 1"],
             "effective_date": r["effective date"], "employees_affected": r["count"] if count_key == SITE_COUNT else None}
            for _, r in sorted(sites.items())
        ]
        first = rows[0]
        notices.append({
            "state": "NC", "notice_id": "NC-" + number, "source_notice_number": number,
            "company": first[EMPLOYER], "notice_date": first["date of notice"],
            "received_date": first["date received by nc"], "notice_type": first["warn notice type"],
            "layoff_type": first["type of layoff or closure"],
            "effective_date": common(r["effective date"] for r in rows),
            "status": first.get("status"),
            "city": common(r["city"] for r in rows), "county": common(r["county"] for r in rows),
            "worksites": worksites, "employees_affected": total,
            "count_scope": "site" if count_key == SITE_COUNT else "company",
        })
    return notices, row_count
