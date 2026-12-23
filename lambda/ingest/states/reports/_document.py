"""Small shared utilities for public monthly and annual WARN reports."""

from io import BytesIO
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from pypdf import PdfReader

from ..common import text


def links(url, get):
    """Only use first-party report links. Other links often lead to letters or forms."""
    page = BeautifulSoup(get(url), "html.parser")
    for link in page.find_all("a", href=True):
        dest = urljoin(url, link["href"].strip())
        parts = urlsplit(dest)
        if parts.scheme == "https" and parts.netloc == urlsplit(url).netloc:
            yield text(link.get_text(" ", strip=True).replace("\u200b", "")) or "", dest


def one_link(url, get, match):
    urls = {dest for label, dest in links(url, get) if match(label, urlsplit(dest).path.lower())}
    if len(urls) != 1:
        raise ValueError("Expected a unique current WARN report")
    return urls.pop()


def pages(data):
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
        raise ValueError("Expected a complete PDF")
    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted or not 1 <= len(reader.pages) <= 50:
        raise ValueError("Unexpected PDF page count or protection")
    return reader.pages


def positions(page):
    """Extract visible cell starts in PDF user space, retaining raised digits."""
    if page.rotation:
        raise ValueError("Rotated PDF layout requires review")
    cells = []

    def visit(value, matrix, tm, font, size):
        value = text(value) if value.strip() else None
        if value:
            a, b, c, d, e, f = matrix
            cells.append((a * tm[4] + c * tm[5] + e, b * tm[4] + d * tm[5] + f, value))

    page.extract_text(visitor_text=visit)
    if not cells:
        raise ValueError("No selectable report text")
    return sorted(cells, key=lambda item: (-item[1], item[0]))
