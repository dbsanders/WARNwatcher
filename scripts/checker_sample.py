"""Prepare a public filing index. Never read watchlists, accounts or the authenticated API."""
import argparse
import json
import sys

from collect import ROOT, baseline

sys.path.insert(0, str(ROOT / "lambda"))
import monitoring

LOCAL_INDEX = ROOT / "build" / "nc-sample.json"
STATIC_EXAMPLES = ROOT / "frontend" / "checker-notices.json"
FIELDS = (
    "state", "notice_id", "source_notice_number", "company", "notice_date", "received_date",
    "effective_date", "notice_type", "layoff_type", "employees_affected", "count_scope",
    "status", "revision", "source_url",
)
SITE_FIELDS = ("city", "county", "address", "employees_affected", "effective_date")


def public_notice(item):
    if item["state"] != "NC" or not item["source_url"].startswith("https://www.commerce.nc.gov/"):
        raise ValueError("Expected the prepared NC sample.")
    notice = {field: item.get(field) for field in FIELDS}
    notice["worksites"] = [{key: site.get(key) for key in SITE_FIELDS} for site in item["worksites"]]
    notice["notice_label"] = monitoring.notice_label(item)
    return notice


def filing_index(store):
    """Project only published NC summary fields. CA examples are synthetic."""
    if not store.checkpoints.get("NC") or store.health["NC"].get("failures") or store.review:
        raise ValueError("A complete, validated NC sample is required.")
    notices = [public_notice(item) for item in store.notices.values() if item["state"] == "NC"]
    if not notices:
        raise ValueError("Empty NC sample.")
    return {"as_of": store.health["NC"]["last_success"], "notices": notices}


def load_local_index():
    # Use the same offline sample for published matches, previews and the demo inbox.
    data = json.loads(LOCAL_INDEX.read_text())
    store = baseline(["CA"])
    notices = [public_notice(item) for item in data["notices"]]
    if not notices or len({item["notice_id"] for item in notices}) != len(notices):
        raise ValueError("Expected a nonempty sample with unique notices.")
    for item in notices:
        store.notices[item["notice_id"]] = item
    dates = [item["notice_date"] for item in notices if item["notice_date"]]
    timestamp = data["as_of"]
    store.health["NC"] = dict(last_attempt=timestamp, last_success=timestamp, last_change=timestamp,
                              coverage_start=min(dates, default=None), newest_notice_date=max(dates, default=None))
    return store, {"as_of": timestamp, "notices": notices}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public-nc", action="store_true",
                        help="Opt in to one NC public dry run. Write only to ignored build/ for local review.")
    args = parser.parse_args()
    sample = filing_index(baseline(["NC"], public=args.public_nc))
    target = LOCAL_INDEX if args.public_nc else STATIC_EXAMPLES
    target.parent.mkdir(exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(sample, indent=2, ensure_ascii=False) + "\n")
    temporary.replace(target)
    print(f"Prepared {len(sample['notices'])} NC filings in {target.relative_to(ROOT)}")
