"""Closed vocabulary for offline repairs of *one* renamed required column.

A label in CATALOG is safe to diagnose. It is not accepted by the parser until
an alias is reviewed, merged and deployed in the corresponding state's JSON.
No URLs, patterns, arbitrary source text or parser instructions are accepted.
"""

import csv
from io import BytesIO, StringIO
import json
from pathlib import Path
from zipfile import ZipFile


CATALOG = {
    "CA": {
        "company": ("employer legal name", "legal employer name", "company name", "company legal name"),
        "employees affected": ("impacted workers", "affected employees", "workers affected",
                               "number of employees affected", "employees impacted"),
        "notice date": ("date of notice", "warn notice date"),
        "received date": ("date notice received", "notice received date"),
        "effective date": ("layoff effective date", "effective date of layoff or closure"),
    },
    "NC": {
        "warn notice: warn notice name": ("employer legal name", "employer name", "company name", "employer"),
        "warn number": ("warn notice number", "warn notice id"),
        "date of notice": ("notice date", "warn notice date"),
        "date received by nc": ("date notice received by nc", "nc received date"),
        "effective date": ("layoff effective date", "effective date of layoff or closure"),
        "warn notice type": ("type of warn notice", "warn event type"),
        "type of layoff or closure": ("layoff or closure type", "layoff/closure type"),
        "county": ("worksite county", "site county"),
        "address 1": ("worksite address", "site address", "address line 1"),
        "city": ("worksite city", "site city"),
        "number affected at this location": ("workers affected at this location", "employees affected at this site",
                                              "employees affected at this location"),
        "company total": ("total workers affected across all locations", "total affected companywide"),
    },
}
_EXAMPLE = {
    "CA": ("county/parish", "notice date", "processed date", "effective  date", "company",
           "layoff/ closure", "no. of employees", "address", "related industry"),
    "NC": ("county", "warn number", "date of notice", "date received by nc", "effective date",
           "warn notice: warn notice name", "warn notice type", "type of layoff or closure",
           "number affected at this location", "address 1", "city"),
}
FORMATS = Path(__file__).with_name("formats")
MAX_COLUMNS = 64


def expected_schema(state):
    """Reference layout for tests only. A repair needs actual prior-good metadata."""
    return list(_EXAMPLE.get(state, ())) if isinstance(state, str) else []


def _builtin(state):
    """Map supported labels to semantic fields without changing legacy precedence."""
    if state == "CA":
        import ca_xlsx
        groups = {
            "company": ca_xlsx.COMPANY, "employees affected": ca_xlsx.COUNT,
            "notice date": ["notice date"], "received date": ["received date", "date received"],
            "effective date": ca_xlsx.EFFECTIVE_DATE, "county": ["county", "county/parish"],
            "layoff/closure": ["layoff/ closure", "layoff/closure", "layoff / closure"],
        }
        result = {k: k for k in ("city", "address", "processed date", "related industry", "status", "warn number")}
        result.update({label: key for key, labels in groups.items() for label in labels})
        return result
    if state == "NC":
        import nc_csv
        return {k: k for k in nc_csv.HEADERS | {nc_csv.COMPANY_COUNT, nc_csv.SITE_COUNT, "status"}}
    raise ValueError("Unsupported collector format")


def _required(state):
    if state == "CA":
        return ({"company"}, {"employees affected"}, {"notice date", "received date"},
                {"effective date"}, {"city", "county", "address"})
    import nc_csv
    return (*({key} for key in nc_csv.HEADERS), {nc_csv.SITE_COUNT, nc_csv.COMPANY_COUNT})


def _catalog(state):
    extra = {}
    builtin = _builtin(state)
    for field, labels in CATALOG[state].items():
        for label in labels:
            if label in builtin or label in extra or builtin.get(field) != field:
                raise ValueError("Overlapping collector vocabulary")
            extra[label] = field
    return extra


def strict_json(data):
    def object_pairs(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return result

    def invalid(_):
        raise ValueError("Unexpected JSON constant")

    return json.loads(data, object_pairs_hook=object_pairs, parse_constant=invalid)


def _config_text(state):
    if state not in CATALOG:
        raise ValueError("Unsupported collector format")
    path = FORMATS / f"{state}.json"
    if FORMATS.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise ValueError("Invalid collector configuration")
    return path.read_text(encoding="utf-8")


def aliases(state):
    try:
        config = strict_json(_config_text(state))
    except (OSError, ValueError, RecursionError):
        raise ValueError("Invalid collector configuration") from None
    if not isinstance(config, dict) or set(config) != {"aliases"} or not isinstance(config["aliases"], dict):
        raise ValueError("Invalid collector configuration")
    allowed = _catalog(state)
    for label, target in config["aliases"].items():
        if label not in allowed or target != allowed[label]:
            raise ValueError("Unapproved collector alias")
    return config["aliases"]


def resolve(state, labels):
    """Apply approved aliases only. Never let one shadow another parsed field."""
    approved = aliases(state)
    present = approved.keys() & set(labels)
    if not present:
        return labels
    resolved = [approved.get(label, label) for label in labels]
    builtin = _builtin(state)
    fields = [builtin.get(label) for label in resolved]
    if any(fields.count(approved[label]) != 1 for label in present):
        raise ValueError("Ambiguous collector headers")
    return resolved


def _ca_headers(content):
    from openpyxl import load_workbook
    import ca_xlsx

    # Bounds apply to diagnostic extraction only. Never export worksheet names,
    # formulas, row values or an exception carrying source data.
    with ZipFile(BytesIO(content)) as archive:
        if len(archive.filelist) > 256 or sum(x.file_size for x in archive.filelist) > 64 * 1024 * 1024:
            return []
    book = load_workbook(BytesIO(content), read_only=True, data_only=True, keep_links=False)
    try:
        if len(book.worksheets) > 32 or any((sheet.max_column or 0) > MAX_COLUMNS for sheet in book.worksheets):
            return []
        sheet = ca_xlsx.choose_data_sheet(book)
        _, headers = ca_xlsx.header_row(sheet.iter_rows(max_row=15, values_only=True))
        return headers
    finally:
        book.close()


def schema(state, content):
    """Return bounded, safe, positional labels. Opaque labels cannot be repaired."""
    if (not isinstance(state, str) or state not in CATALOG
            or not isinstance(content, bytes) or not 0 < len(content) <= 16 * 1024 * 1024):
        return []
    try:
        if state == "CA":
            fields = _ca_headers(content)
        else:
            line, delimiter, _ = content[:8192].partition(b"\n")
            if not delimiter:
                return []
            row = next(csv.reader(StringIO(line.decode("utf-8-sig"), newline=""), strict=True))
            fields = [" ".join(label.lower().split()) for label in row]
    except Exception:
        # Metadata must not mask the collection failure or disclose its text.
        return []
    allowed = _builtin(state).keys() | _catalog(state).keys()
    if not 0 < len(fields) <= MAX_COLUMNS or not allowed.intersection(fields):
        return []
    return [label if label in allowed else "<opaque>" if label else "<blank>" for label in fields]


def candidate(state, expected, observed):
    """Identify a single unambiguous rename, or decline automatic repair."""
    if (not isinstance(state, str) or state not in CATALOG
            or not isinstance(expected, list) or not isinstance(observed, list)
            or not 0 < len(expected) == len(observed) <= MAX_COLUMNS):
        return None
    builtin, allowed, approved = _builtin(state), _catalog(state), aliases(state)
    supported = {**builtin, **approved}
    if (not all(isinstance(label, str) and label in supported for label in expected)
            or not all(isinstance(label, str) for label in observed)):
        return None
    changed = [(old, new) for old, new in zip(expected, observed) if old != new]
    if len(changed) != 1:
        return None
    old, new = changed[0]
    field = supported[old]
    if new in supported or allowed.get(new) != field:
        return None
    before = [supported[label] for label in expected]
    after = {supported.get(label) for label in observed}
    required = _required(state)
    if (len(set(before)) != len(before) or any(not group.intersection(before) for group in required)
            or sum(not group.intersection(after) for group in required) != 1):
        return None
    return {"state": state, "field": field, "alias": new}
