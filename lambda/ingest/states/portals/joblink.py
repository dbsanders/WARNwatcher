"""Public state JobLink WARN search forms and linked employer records."""

import re
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from ..common import date, record, text

HOSTNAMES = {
    "AZ": "www.azjobconnection.gov", "AR": "www.arjoblink.arkansas.gov",
    "DE": "joblink.delaware.gov", "KS": "www.kansasworks.com",
    "ME": "joblink.maine.gov", "VT": "www.vermontjoblink.com",
}
PATH = "/search/warn_lookups"
URLS = {code: f"https://{host}{PATH}/new" for code, host in HOSTNAMES.items()}
HEADINGS = ("Employer", "City", "ZIP", "LWIB Area", "Notice Date", "WARN Type")


def _label(tag):
    return text(tag.get_text(" ", strip=True)) if tag else None


def _lookup(code, year, get):
    landing = URLS[code]
    form = BeautifulSoup(get(landing), "html.parser").select_one("form#warn_layoff_search")
    if (not form or form.get("method", "").lower() != "get" or form.get("action") != PATH
            or not form.select_one('[name="q[notice_eq]"]')):
        raise ValueError("Unknown JobLink search")
    params = {"q[notice_eq]": "true"}
    if code != "AR":
        # Arkansas has an extremely short, historical WARN-only list. Keep
        # it distinct from the separate, more extensive Non-WARN register.
        if not all(form.find(attrs={"input-name": f"q[notice_on_{key}]"}) for key in ("gteq", "lteq")):
            raise ValueError("JobLink date range controls missing")
        params.update({"q[notice_on_gteq]": f"{year-1}-01-01", "q[notice_on_lteq]": f"{year}-12-31",
                       "q[s]": "notice_on desc"})
    params["commit"] = "Search"
    return urljoin(landing, PATH + "?" + urlencode(params)), params


def _pages(code, year, get):
    url, filters = _lookup(code, year, get)
    page = last = 1
    seen = set()
    while True:
        body = get(url)
        if not body.rstrip().lower().endswith(b"</html>"):
            raise ValueError("Truncated JobLink results")
        soup = BeautifulSoup(body, "html.parser")
        table = soup.select_one("main table")
        headings = tuple((_label(h) or "").rstrip(" ▼▲") for h in table.select("thead th")) if table else ()
        if headings != HEADINGS:
            raise ValueError("Missing JobLink results or unexpected headers")
        rows = table.select("tbody tr")
        if not rows:
            raise ValueError("Empty JobLink page")
        for row in rows:
            cells = row.find_all("td")
            if len(cells) != len(HEADINGS):
                raise ValueError("Malformed JobLink result row")
            company, city, postal, _, when, kind = map(_label, cells)
            if kind == "Non-WARN":
                continue
            link = cells[0].find("a", href=True)
            if kind != "WARN" or not link or not re.fullmatch(PATH + r"/[0-9]+", link["href"]):
                raise ValueError("Unrecognized JobLink notice")
            if link["href"] in seen:
                raise ValueError("Duplicate JobLink identifier on paged results")
            seen.add(link["href"])
            day = date(when)
            if not day or (code != "AR" and int(day[:4]) not in (year, year-1)):
                raise ValueError("JobLink date outside search period")
            yield urljoin(url, link["href"]), company, city, postal, day

        # The two equivalent Next links are common. Reject a lost continuation,
        # reordered filter or page loop before committing a partial report.
        for link in soup.select("main a[href]"):
            parts = urlsplit(link["href"])
            if parts.path == PATH and (number := parse_qs(parts.query).get("page")):
                last = max(last, int(number[0]))
        links = {a["href"] for a in soup.select("main a[rel~=next][href]")}
        if not links and page == last:
            return
        if len(links) != 1 or page >= 12:
            raise ValueError("Missing or conflicting JobLink continuation")
        page += 1
        url = urljoin(url, links.pop())
        parts = urlsplit(url)
        expected = {k: [v] for k, v in {**filters, "page": str(page)}.items()}
        if (parts.scheme != "https" or parts.netloc != HOSTNAMES[code] or parts.path != PATH
                or parse_qs(parts.query, keep_blank_values=True) != expected):
            raise ValueError("Unexpected JobLink pagination target")


def collect(code, get, year):
    results = []
    for link, name, city, postal, day in _pages(code, year, get):
        page = BeautifulSoup(get(link), "html.parser")
        if _label(page.select_one("main h2")) != "WARN Notice":
            raise ValueError("Missing JobLink WARN detail")
        fields = {}
        for heading in page.select("main .definition-list__title"):
            label = _label(heading)
            value = heading.find_next_sibling()
            if label in fields or not value or "definition-list__definition" not in value.get("class", []):
                raise ValueError("Broken JobLink field structure")
            fields[label] = _label(value)
        if (not name or fields.get("Company Name") != name or date(fields.get("Notice Date")) != day
                or "Number of Employees Affected" not in fields):
            raise ValueError("JobLink result and detail disagree")
        # The agency exposes the employer/contact location, which need not
        # identify the affected worksite. Do not infer a site-level count.
        results.append(record(name, notice_date=day, reported_city=city, reported_zip=postal,
                              reported_address=fields.get("Address"), count_scope="row",
                              employees_affected=fields["Number of Employees Affected"],
                              key=link.rsplit("/", 1)[1], source_url=link, report_period=day[:4]))
    if not results:
        raise ValueError("No confirmed JobLink WARN entries")
    return results
