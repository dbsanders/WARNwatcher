"""Manual CSV imports only. Live retrieval is disabled for both agencies."""

import csv
from io import StringIO
import re

from ..common import record, text
from .locations import single_city
from .workbooks import _count, _effective, _reported

URLS = {
    "CO": "https://cdle.colorado.gov/employers/layoff-separations/layoff-warn-list",
    "MA": ("https://www.mass.gov/info-details/worker-adjustment-and-retraining-notification-"
           "act-warn-layoff-and-closure-updates"),
}


def _csv(data, fields):
    """Accept one unambiguous matching header per requested field."""
    reader = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    header = [(text(v) or "").casefold() for v in next(reader, [])]
    mapping = {}
    for name, choices in fields.items():
        matches = [i for i, label in enumerate(header) if label in choices]
        if len(matches) != 1:
            raise ValueError("Missing or ambiguous WARN CSV header")
        mapping[name] = matches[0]
    for row in reader:
        if len(row) != len(header):
            raise ValueError("Incomplete CSV row")
        yield {name: text(row[pos]) for name, pos in mapping.items()}


def colorado(get, year):
    # Limit this prototype to a reviewed subset of the reported annual columns.
    # In particular a national total must never replace the Colorado figure.
    fields = {
        "employer": {"company", "company name"},
        "filed": {"warn date"},
        "count": {"total co", "co layoffs"},
        "begin": {"begin date", "begin date of layoffs", "layoff date(s)"},
        "area": {"workforce area", "workforce local area", "local area"},
    }
    rows = []
    for item in _csv(get(URLS["CO"]), fields):
        filed = _reported(item["filed"])
        if int(filed[:4]) not in (year, year - 1):
            raise ValueError("Unexpected Colorado report period")
        rows.append(record(
            item["employer"], notice_date=filed, workforce_area=item["area"], count_scope="state",
            **_effective(item["begin"]), **_count(item["count"]),
        ))
    return rows


def massachusetts(get, year):
    fields = {
        "employer": {"employer"}, "received": {"received"}, "city": {"city/town"},
        "region": {"region"}, "dates": {"date(s) of layoffs"}, "count": {"# employees impacted"},
    }
    rows = []
    for item in _csv(get(URLS["MA"]), fields):
        received = _reported(item["received"])
        if int(received[:4]) not in (year, year - 1):
            raise ValueError("Unexpected Massachusetts report period")
        employer = item["employer"] or ""
        marker = re.match(r"^\*(updated|withdrawn|rescinded)\*\s*", employer, re.I)
        flags = {}
        if marker:
            flags.update(source_company_text=employer, status=marker[1])
            employer = employer[marker.end():]
            flags["review_reason"] = "Massachusetts amendment lacks an original filing number"
        location = item["city"]
        city = re.sub(r",\s*MA$", "", location or "", flags=re.I)
        rows.append(record(
            employer, received_date=received, city=single_city(city), reported_location=location, region=item["region"],
            **_effective(item["dates"]), **_count(item["count"]), **flags,
        ))
    return rows
