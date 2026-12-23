"""Validation and public collection share the same parser. Delivery runs only after validation."""

from zoneinfo import ZoneInfo

from collection import SCHEDULES, SOURCES, Store, _source, collect as collect_nc
import diagnostics
from states import trial, sheets
from states.reader import Reader, north_carolina
from states.registry import TRIALS


def sources(codes):
    selected = {}
    for code in codes:
        config = SCHEDULES.get(code, {})
        if config.get("fixture_only", True) or config.get("filing_date_basis") not in ("notice", "received", "submitted"):
            raise ValueError("State is not reviewed for collection")
        if code == "NC":
            selected[code] = SOURCES[code]
            continue
        adapter = TRIALS.get(code)
        if (not config.get("collection_only") or not adapter or adapter.mode != "public"
                or adapter.timeout != config["timeout"]):
            raise ValueError("Expected a reviewed public feed")
        selected[code] = _source(code, config, url=adapter.url)
    return selected


def reader(code, session):
    sources([code])
    return north_carolina(session) if code == "NC" else Reader(TRIALS[code], session)


def collect(state, store, *, fetch, now, simulate=False):
    source = sources([state])[state]
    # Stage changes separately. The collectors replace changed records, never
    # mutating a prior revision. A failed check keeps the last good snapshot.
    current = store.health.setdefault(state, {})
    staged = Store(notices=store.notices.copy(), checkpoints=store.checkpoints.copy(),
                   health={state: current.copy()}, raw=store.raw, review=store.review)
    collector = collect_nc if state == "NC" else trial.collect
    local = now.astimezone(ZoneInfo(source.zone))
    # The full archived trials still flag disputed 2025 rows. These feeds
    # begin with complete reviewed receipt/report periods in 2026.
    scoped = {"KY": sheets.kentucky_current, "MT": sheets.montana_current}
    options = {"report_reader": scoped[state]} if state in scoped else {}
    collector(state, staged, fetch=fetch, now=local, simulate=False, **options)
    health = staged.health[state]
    current["last_attempt"] = now.isoformat()
    if health.get("failures"):
        current.update(failures=health["failures"], error=health["error"])
        return []

    try:
        if staged.review:
            raise ValueError("Unresolved rows")
        # Validate normalized records too, including worksite dates and counts.
        # Each parser already checks its own periods and partial downloads.
        diagnostics.analyze(state, staged.notices.values(), {}, local,
                            thresholds={"filing_future_days": 0})
        # GA publishes the submission date in the normalized receipt field.
        field = "notice_date" if source.filing_date_basis == "notice" else "received_date"
        dates = [item[field] for item in staged.notices.values() if item.get(field)]
        if not dates:
            raise ValueError("No filing or receipt dates")
    except (ValueError, diagnostics.Failure) as exc:
        current.update(failures=current.get("failures", 0) + 1, error=type(exc).__name__)
        return []

    health.update(last_attempt=now.isoformat(), last_success=now.isoformat(),
                  coverage_start=min(dates), newest_notice_date=max(dates))
    if staged.history:
        health["last_change"] = now.isoformat()
    store.health[state] = health
    store.notices = staged.notices
    store.checkpoints = staged.checkpoints
    store.history.update(staged.history)
    return []
