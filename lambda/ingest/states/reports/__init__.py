"""Public agency report collectors and operator-supplied report readers."""

from . import carolina, dakota, idaho, illinois, offline

_MODULES = {"ID": idaho, "IL": illinois, "ND": dakota, "SC": carolina}
URLS = {**{code: module.URL for code, module in _MODULES.items()}, **offline.URLS}
HOSTS = {}
OFFLINE_ONLY = frozenset(offline.URLS)


def collect(code, get, year):
    if code in OFFLINE_ONLY:
        return offline.parse_report(code, get(URLS[code]), year)
    return _MODULES[code].collect(get, year)
