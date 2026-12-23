"""Public agency exports for local trials and reviewed collection scopes."""

from . import exports, offline, workbooks
from .workbooks import kentucky_current, montana_current

_HANDLERS = {
    "AL": exports.alabama,
    "CO": offline.colorado,
    "FL": exports.florida,
    "IA": workbooks.iowa,
    "KY": workbooks.kentucky,
    "MA": offline.massachusetts,
    "MT": workbooks.montana,
    "NJ": workbooks.new_jersey,
    "RI": workbooks.rhode_island,
    "TX": exports.texas,
    "WA": exports.washington,
}
URLS = {**exports.URLS, **workbooks.URLS, **offline.URLS}
HOSTS = {"WA": {"fortress.wa.gov"}}
POST_URLS = {"WA": {exports.WA_SEARCH}, "FL": {URLS["FL"]}}
OFFLINE_ONLY = set(offline.URLS)


def collect(code, get, year):
    """Use the supplied, source-scoped reader. Fail an empty result."""
    rows = _HANDLERS[code](get, year)
    if not rows:
        raise ValueError("Empty state report")
    return rows
