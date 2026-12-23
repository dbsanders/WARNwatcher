"""Agency adapters for local review and allowlisted production imports. No state in this module enables a schedule or delivery."""

from dataclasses import dataclass
from urllib.parse import urlsplit

from . import portals, reports, sheets, tables

# Limit external sources to those reviewed for each specific adapter. Keep
# discovery hints, agency documents and public alert availability independent.
@dataclass(frozen=True)
class Adapter:
    code: str
    url: str
    module: object
    mode: str
    hosts: frozenset
    forms: frozenset
    request_limit: int
    timeout: int

    def check(self, url, *, post=False):
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc.lower() not in self.hosts or
                parts.fragment or "\\" in url or any(ord(c) < 32 for c in url) or
                (post and url not in self.forms)):
            raise ValueError("Unreviewed agency request")

    def collect(self, get, year):
        return self.module.collect(self.code, get, year)


def _registry():
    for module in (portals, reports, sheets, tables):
        for code, url in module.URLS.items():
            mode = "file" if code in module.OFFLINE_ONLY else "public"
            if code in getattr(module, "BROWSER", ()):
                mode = "browser"
            hosts = {urlsplit(url).hostname, *module.HOSTS.get(code, ())}
            forms = getattr(module, "POST_URLS", {}).get(code, ())
            adapter = Adapter(code, url, module, mode, frozenset(hosts), frozenset(forms),
                              200 if code == "AZ" else 40, 45 if code == "GA" else 25)
            adapter.check(url)
            for form in forms:
                adapter.check(form, post=True)
            yield code, adapter


TRIALS = dict(_registry())
