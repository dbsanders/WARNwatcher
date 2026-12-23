"""Read the public GravityView listing using its advertised All option."""

import json
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from ..common import record
from .html import attachment, heading, label, required_date

POST_URL = "https://www.tcsg.edu/wp-admin/admin-ajax.php"
_HEADER = ["GA WARN ID", "Company Name", "Submitted Date", "Total Number of Affected Employees", ""]
_FIELDS = {"action", "view_id", "post_id", "embed", "nonce", "getData", "hideUntilSearched",
           "setUrlOnSearch", "noEntriesOption", "redirectURL", "configHash", "shortcode_atts"}


def _form(doc):
    table = doc.select_one("table.gv-datatables[data-viewid]")
    if not table or heading(table) != _HEADER:
        raise ValueError("Missing Georgia table")
    view_id = table["data-viewid"]
    for script in doc.find_all("script"):
        config = re.search(r"\bconst config\s*=\s*(?=\{)", script.get_text())
        if not config:
            continue
        payload, _ = json.JSONDecoder().raw_decode(script.get_text()[config.end():])
        ajax = payload.get("ajax", {})
        settings = ajax.get("data", {})
        if str(settings.get("view_id", "")) != view_id:
            continue
        # Only post the public table's read action to the reviewed service.
        if (ajax.get("url") != POST_URL or ajax.get("type") != "POST"
                or settings.get("action") != "gv_datatables_data" or set(settings) - _FIELDS
                or settings.get("redirectURL") or -1 not in payload["lengthMenu"][0]
                or not settings.get("nonce") or len(payload["columns"]) != len(_HEADER)):
            raise ValueError("Unexpected Georgia data form")
        form = {"draw": "1", "start": "0", "length": "-1", "order[0][column]": "4",
                "order[0][dir]": "asc", "search[value]": "", "search[regex]": "false"}
        for key, value in settings.items():
            if key == "shortcode_atts":
                if set(value) - {"id", "class", "detail", "embed_state"}:
                    raise ValueError("Unexpected Georgia shortcode")
                for attr, content in value.items():
                    form[f"shortcode_atts[{attr}]"] = str(content or "")
            elif type(value) in (bool, str, int):
                form[key] = str(value).lower() if isinstance(value, bool) else str(value)
            else:
                raise ValueError("Unexpected Georgia setting")
        for i, col in enumerate(payload["columns"]):
            prefix = f"columns[{i}]"
            form[prefix + "[data]"] = str(i)
            form[prefix + "[name]"] = col["name"]
            form[prefix + "[searchable]"] = str(col.get("searchable", True)).lower()
            form[prefix + "[orderable]"] = str(col.get("orderable", True)).lower()
            form[prefix + "[search][value]"] = ""
            form[prefix + "[search][regex]"] = "false"
        return form
    raise ValueError("Georgia public view missing")


def georgia(doc, base, get):
    response = json.loads(get(POST_URL, data=_form(doc)))
    rows = response["data"]
    if (not isinstance(rows, list) or not rows or response.get("error")
            or len(rows) != response["recordsTotal"] or len(rows) != response["recordsFiltered"]):
        raise ValueError("Incomplete Georgia response")
    seen = set()
    for row in rows:
        # GravityView alternates arrays with indexed objects containing map metadata.
        if isinstance(row, dict):
            row = [row[str(i)] for i in range(len(_HEADER))]
        if not isinstance(row, list) or len(row) != len(_HEADER):
            raise ValueError("Unexpected Georgia row")
        fields = [BeautifulSoup(str(cell) if cell is not None else "", "html.parser") for cell in row[:4]]
        uid, employer, submitted, total = map(label, fields)
        link = attachment(fields[0], base)
        if (not re.fullmatch(r"GA\d+", uid) or uid in seen or not link
                or not re.fullmatch(r"/warn-public-view/entry/\d+/", urlsplit(link).path)):
            raise ValueError("Invalid Georgia ID or link")
        seen.add(uid)
        yield record(employer, source_notice_number=uid, received_date=required_date(submitted),
                     employees_affected=total, count_scope="company", source_url=link)
