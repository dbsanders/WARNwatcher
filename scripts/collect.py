"""Ad hoc checks and sanitized public coverage. No SDK, mail or durable writes."""
import argparse
import json
import sys
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lambda" / "ingest"))

from collection import JURISDICTIONS, SOURCES, Store, collect, public_fetch, public_health
from fixtures.sources import NOW, fixture_fetch


def baseline(states=SOURCES, *, public=False):
    store = Store(fixture=not public)
    for state in states:
        if public:
            collect(state, store, fetch=public_fetch)
        else:
            collect(state, store, fetch=partial(fixture_fetch, include_closure=True), now=NOW)
    return store


def coverage(store):
    demo = store.fixture
    if len(JURISDICTIONS) != 51 or not SOURCES.keys() <= JURISDICTIONS.keys():
        raise ValueError("Expected all 50 states and DC")
    entries = []
    for code, name in JURISDICTIONS.items():
        entry = {"code": code, "name": name, "status": "research"}
        if code in SOURCES:
            source = SOURCES[code]
            health = public_health(code, store, now=NOW if demo else None)
            status = health["status"]
            if status == "pending":
                status = "unverified"
            entry.update(health, name=source.name, status="demo" if demo else status,
                         source_url=source.url, cadence=source.cadence)
        entries.append(entry)
    return {"jurisdictions": entries}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", choices=SOURCES)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--public-check", action="store_true", help="Opt in to one NC public dry run")
    group.add_argument("--write-coverage", action="store_true", help="Write a static unverified snapshot")
    args = parser.parse_args()
    if args.write_coverage:
        path = ROOT / "frontend" / "coverage.json"
        path.write_text(json.dumps(coverage(Store()), indent=2) + "\n")
        return
    if args.public_check and args.state != "NC":
        parser.error("Only --state NC is available for a public check")
    states = [args.state] if args.state else SOURCES
    store = baseline(states, public=args.public_check)
    for state in states:
        print(json.dumps({
            "state": state, "mode": "public dry run" if args.public_check else "fixture",
            "filings": sum(n["state"] == state for n in store.notices.values()),
            "review": sum(r["state"] == state for r in store.review),
            **public_health(state, store, now=None if args.public_check else NOW),
        }))
    if any(state not in store.checkpoints for state in states):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
