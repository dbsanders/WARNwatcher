"""Preserve geographic labels that don't identify a single city or county."""

import re

from ..common import text


_BROAD = re.compile(
    r"[,;/]|\b(?:and|or|multiple|various|several|statewide|nationwide|throughout|"
    r"locations?|sites?|remote|virtual|teleworking|out of (?:the )?state)\b", re.I)
_NOT_CITY = re.compile(r"[&()]|\b(?:county|counties|Puget Sound|Joint Base|Air Force Base)\b", re.I)


def single_city(value):
    label = text(value)
    if label and not (_BROAD.search(label) or _NOT_CITY.search(label)):
        return label
    return None


def place(city=None, county=None):
    """Use labeled source columns without inferring a county from a city field."""
    label = text(city)
    county = text(county)
    fields = {"city": single_city(label), "county": county}
    if label and not fields["city"]:
        fields["reported_location"] = label
    # A single county can include an ampersand, e.g. Lewis & Clark.
    if county and (_BROAD.search(county) or re.search(r"\bcounties\b|\s[-–—]\s", county, re.I)):
        fields["county"] = None
        fields["reported_county"] = county
        if not label:
            fields["reported_location"] = county
    return fields
