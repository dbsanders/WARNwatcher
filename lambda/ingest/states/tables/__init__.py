"""State HTML collectors for local evaluation. See docs/state-tables.md for scope."""

from .annual import missouri, tennessee
from .documents import hawaii, west_virginia
from .georgia import POST_URL, georgia
from .html import document
from .lists import alaska, indiana, maryland, nebraska, south_dakota, utah
from .oregon import oregon
from .wisconsin import wisconsin

URLS = {
    "AK": "https://jobs.alaska.gov/RR/WARN_notices.htm",
    "GA": "https://www.tcsg.edu/warn-public-view/",
    "HI": "https://labor.hawaii.gov/wdd/warn-notices/",
    "IN": "https://www.in.gov/dwd/warn-notices/current-warn-notices/",
    "MD": "https://www.dllr.state.md.us/employment/warn.shtml",
    "MO": "https://jobs.mo.gov/employer/warn",
    "NE": "https://dol.nebraska.gov/ReemploymentServices/LayoffServices/LayoffsAndDownsizingWARN",
    "OR": "https://ccwd.hecc.oregon.gov/layoff/warn",
    "SD": "https://dlr.sd.gov/workforce_services/businesses/warn_notices.aspx",
    "TN": "https://www.tn.gov/workforce/general-resources/major-publications0/major-publications-redirect/reports.html",
    "UT": "https://jobs.utah.gov/employer/business/warnnotices.html",
    "WI": "https://dwd.wisconsin.gov/dislocatedworker/layoff-notices",
    "WV": "https://workforcewv.org/businesses/layoffs-downsizing/warn-listing/",
}
HOSTS = {}
POST_URLS = {"GA": {POST_URL}}
OFFLINE_ONLY = {"HI", "MO", "TN"}

_SINGLE = {
    "AK": alaska, "HI": hawaii, "IN": indiana, "MD": maryland, "MO": missouri,
    "NE": nebraska, "SD": south_dakota,
    "TN": tennessee, "UT": utah, "WI": wisconsin, "WV": west_virginia,
}
_MULTIPLE = {"GA": georgia, "OR": oregon}


def collect(code, get, year):
    base = URLS[code]
    doc = document(get(base), table=code not in {"HI", "WV"})
    try:
        if code in _SINGLE:
            result = list(_SINGLE[code](doc, base, year))
        else:
            result = list(_MULTIPLE[code](doc, base, get))
    except (IndexError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"{code} source structure changed") from exc
    if not result:
        raise ValueError("Empty agency listing")
    return result
