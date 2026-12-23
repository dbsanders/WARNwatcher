"""Public listings that require form, directory or dashboard discovery."""

from . import east, joblink, other

URLS = {**joblink.URLS, **east.URLS, **other.URLS}
OFFLINE_ONLY = {"OH", "MI"}
BROWSER = {"OK"}
HOSTS = east.HOSTS


def collect(code, get, year):
    if code in joblink.URLS:
        return joblink.collect(code, get, year)
    if code in other.URLS:
        return other.collect(code, get, year)
    return east.COLLECTORS[code](get, year)
