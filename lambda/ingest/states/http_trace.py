"""Bounded, non-identifying observations for reviewed agency requests."""

from collections import deque
from urllib.parse import urlsplit


class HttpTrace:
    def __init__(self, session, source_url):
        self.source = urlsplit(source_url)
        self.steps = deque(maxlen=8)
        session.hooks["response"].append(self.observe)

    def observe(self, response, **kwargs):
        # A Requests hook must return None. Never read a streaming body or
        # retain a URL, request ID, header value, or arbitrary remote text.
        url = urlsplit(response.url)
        path = url.path.lower()
        if path == "/robots.txt":
            stage = "policy"
        elif path.endswith((".csv", ".xlsx", ".xls", ".pdf", ".zip")):
            stage = "file"
        elif url.hostname == self.source.hostname and url.path == self.source.path:
            stage = "listing"
        else:
            stage = "follow_up"
        headers = response.headers
        self.steps.append({
            "stage": stage,
            "host": "primary" if url.hostname == self.source.hostname else "secondary",
            "status": response.status_code,
            "cloudflare": headers.get("Server", "").lower() == "cloudflare" or "CF-Ray" in headers,
            "challenge": headers.get("cf-mitigated", "").strip().lower() == "challenge",
            "retry_after": "Retry-After" in headers,
        })
