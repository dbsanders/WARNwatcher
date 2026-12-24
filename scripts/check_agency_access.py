"""Exercise three public readers. No AWS, delivery, artifacts or raw output."""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda" / "ingest"))
from collection import Store
import state_feeds
from states.http_trace import HttpTrace


def check(code):
    store = Store()
    with requests.Session() as session:
        trace = HttpTrace(session, state_feeds.sources([code])[code].url)
        state_feeds.collect(code, store, fetch=state_feeds.reader(code, session),
                            now=datetime.now(timezone.utc))
    health = store.health[code]
    return dict(state=code, validated=not health.get("failures") and bool(store.notices),
                filings=len(store.notices), steps=list(trace.steps))


if __name__ == "__main__":
    for state in ("WI", "RI", "NC"):
        print("ACCESS " + json.dumps(check(state)), flush=True)
