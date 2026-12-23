"""Bounded, state-specific read access for reviewed agency feeds."""

from fnmatch import fnmatchcase
import math
import time
from urllib.parse import unquote, urljoin, urlsplit

import requests

from collection import SOURCES, _check_url

AGENT = "WARNwatcher/1.0 (+https://warnwatcher.com/)"
MAX_BYTES = 16 * 1024 * 1024


def _policy(payload):
    # Kentucky wraps its plain-text file in these two markers. Reject other
    # markup and text-only outage pages even if they arrived with HTTP 200.
    lines = [line.partition("#")[0].strip() for line in payload.decode("utf-8-sig").splitlines()]
    lines = [line for line in lines if line]
    if lines and lines[0] == "<begin content>" and lines[-1] == "<end content>":
        lines = lines[1:-1]
    if any(line.startswith("<") or ":" not in line for line in lines):
        raise ValueError("Unexpected robots response")
    agents, specific, fallback = set(), [], []
    started, recognized = False, False
    delay = 1.0
    for line in lines:
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if not value:
                raise ValueError("Empty robots agent")
            if started:
                agents, started = set(), False
            agents.add(value.partition("/")[0].casefold())
            recognized = True
            continue
        if key == "sitemap" and value:
            recognized = True
        if key not in ("allow", "disallow", "crawl-delay"):
            continue
        started = True
        if agents and not agents.intersection(("*", "warnwatcher")):
            continue
        if key == "crawl-delay":
            # West Virginia declares this before the first user-agent.
            seconds = float(value)
            if not math.isfinite(seconds) or seconds < 0 or seconds > 120:
                raise ValueError("Delay outside interactive check budget")
            delay = max(delay, seconds)
            recognized = True
            continue
        if not agents:
            raise ValueError("Missing robots agent")
        if not value:
            continue
        rules = specific if "warnwatcher" in agents else fallback
        # fnmatch handles multiple '*' without recursive backtracking. A
        # query-string separator is literal here, unlike a shell wildcard.
        path = unquote(value).replace("[", "[[]").replace("?", "[?]")
        pattern = path[:-1] if path.endswith("$") else path + "*"
        rules.append((len(value.replace("*", "").rstrip("$")), key == "allow", pattern))
    if lines and not recognized:
        raise ValueError("Unrecognized robots response")
    # Merge repeated product-specific groups, keeping wildcard permissions
    # from overriding the agency's explicit rules for this collector.
    rules = specific or fallback

    def allowed(url):
        parts = urlsplit(url)
        resource = unquote((parts.path or "/") + ("?" + parts.query if parts.query else ""))
        return max(((length, allow) for length, allow, pattern in rules if fnmatchcase(resource, pattern)),
                   default=(0, True))[1]

    return allowed, delay


def _bytes(response, limit):
    data = bytearray()
    for chunk in response.iter_content(65536):
        data.extend(chunk)
        if len(data) > limit:
            raise ValueError("Agency response too large")
    return bytes(data)


class Reader:
    """One state and one run. No redirects outside that state's reviewed hosts."""

    def __init__(self, adapter, session):
        if adapter.mode != "public" and not (adapter.code == "OK" and adapter.mode == "browser"):
            raise ValueError("Adapter does not allow direct requests")
        self.adapter = adapter
        self.session = session
        self.session.trust_env = False  # Never send local .netrc credentials to an agency.
        self.session.headers.update({"User-Agent": AGENT})
        self.policies = {}
        self.next_allowed = {}
        self.requests = 0

    def authorize(self, url, *, post=False):
        """Check an allowed destination and wait before accessing the listing."""
        self.adapter.check(url, post=post)
        if self.adapter.mode == "browser" and url != self.adapter.url:
            raise ValueError("Unexpected browser destination")
        host = urlsplit(url).netloc.lower()
        if host not in self.policies:
            content = self._request(f"https://{host}/robots.txt", robots=True)
            self.policies[host] = _policy(content)
        rules, delay = self.policies[host]
        if not rules(url):
            raise ValueError("Agency disallows this path")
        remaining = self.next_allowed.get(host, time.monotonic() + delay) - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        self.next_allowed[host] = time.monotonic() + delay
        return delay

    def _request(self, url, data=None, *, robots=False):
        for _ in range(4):
            if robots:
                self.adapter.check(url, post=False)
            else:
                if self.adapter.mode != "public" or self.requests >= self.adapter.request_limit:
                    raise ValueError("Direct request unavailable or limit reached")
                self.authorize(url, post=data is not None)
                # Count redirects and retries as well as distinct URLs.
                self.requests += 1
            headers = {}
            if data is not None:
                headers["Referer"] = url if self.adapter.code == "WA" else self.adapter.url
                if self.adapter.code == "GA":
                    headers["X-Requested-With"] = "XMLHttpRequest"
            with self.session.request("GET" if data is None else "POST", url, data=data,
                                      headers=headers, allow_redirects=False, stream=True,
                                      timeout=self.adapter.timeout) as response:
                if robots and response.status_code == 404:
                    return b""
                if response.is_redirect and data is None:
                    url = urljoin(url, response.headers["Location"])
                    continue
                try:
                    response.raise_for_status()
                except requests.HTTPError as exc:
                    exc.policy_request = robots
                    raise
                if response.status_code != 200 or "Content-Range" in response.headers:
                    raise ValueError("Incomplete agency response")
                limit = 8 * 1024 * 1024 if self.adapter.code == "NC" else MAX_BYTES
                return _bytes(response, 1024 * 1024 if robots else limit)
        raise ValueError("Too many agency redirects")

    def __call__(self, url, data=None):
        # Never automatically repeat a form, a rate-limited response, or the
        # Alabama daily file. Retry one transient GET for other states.
        try:
            return self._request(url, data)
        except requests.HTTPError as exc:
            if exc.response.status_code not in (502, 503, 504) or exc.response.headers.get("Retry-After"):
                raise
            if data is not None or self.adapter.code == "AL":
                raise
        except (requests.exceptions.SSLError, requests.exceptions.ProxyError):
            raise
        except (requests.ConnectionError, requests.Timeout):
            if data is not None or self.adapter.code == "AL":
                raise
        return self._request(url)


class _Commerce:
    """Retain the production NC path allowlist, including on redirects."""

    code = "NC"
    mode = "public"
    timeout = SOURCES["NC"].timeout
    request_limit = 40

    @staticmethod
    def check(url, *, post=False):
        if post or urlsplit(url).fragment or "\\" in url or any(ord(c) < 32 for c in url):
            raise ValueError("Unreviewed NC request")
        if url not in ("https://www.commerce.nc.gov/robots.txt", "https://files.nc.gov/robots.txt"):
            _check_url(url, "NC")


def north_carolina(session):
    """Restricted NC reader. collection._read owns the single diagnostics.retry layer."""
    reader = Reader(_Commerce(), session)

    def fetch(url, timeout):
        _check_url(url, "NC")
        if timeout != reader.adapter.timeout:
            raise ValueError("Unexpected NC timeout")
        return reader._request(url)

    return fetch
