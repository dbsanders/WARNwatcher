"""One source per invocation. Only approved scheduled runs can dispatch a new filing."""

import datetime as dt
import gzip
import hashlib
import json
import uuid

from collection import ADAPTERS, JURISDICTIONS, SOURCES, Store, collect, public_health
from filings import APPROVED, new_filings


def _encode(data):
    return json.dumps(data, separators=(",", ":"), sort_keys=True).encode()


def restore(state, backend, record):
    """Read one committed, validated snapshot. Never treat a missing object as a fresh baseline."""
    store = Store()
    store.health[state] = dict(record.get("health", {}))
    if record.get("head"):
        raw = gzip.decompress(backend.get(record["head"]))
        if record["head"] != f"collection/v1/{state}/snapshots/{hashlib.sha256(raw).hexdigest()}.json.gz":
            raise ValueError("Invalid source snapshot digest")
        data = json.loads(raw)
        if data["state"] != state or not data["checkpoint"] or not data["notices"]:
            raise ValueError("Invalid source snapshot")
        store.notices = data["notices"]
        checkpoint = data["checkpoint"]
        if state == "NC":
            # JSON object keys are strings, while annual discovery uses integer years.
            checkpoint = {int(period): value for period, value in checkpoint.items()}
        store.checkpoints[state] = checkpoint
    elif store.health[state].get("last_success"):
        raise ValueError("Missing source snapshot")
    return store


def _scheduled_time(value, now):
    if value is None:
        return None
    instant = dt.datetime.fromisoformat(value)
    if instant.tzinfo is None or instant > now + dt.timedelta(minutes=1):
        raise ValueError("Invalid scheduled time")
    return instant.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")


def _deliver(state, backend, record, publish):
    key = record["pending_filings"]
    payload = backend.get(key)
    if key != f"collection/v1/{state}/delivery/{hashlib.sha256(payload).hexdigest()}.json":
        raise ValueError("Invalid pending filing digest")
    batch = json.loads(payload)
    if batch["head"] != record["head"] or any(row["state"] != state for row in batch["events"]):
        raise ValueError("Wrong pending snapshot")
    for event in batch["events"]:
        publish(event, record["head"])
    del record["pending_filings"]


def run(state, backend, *, fetch, now, replay=False, scheduled_at=None,
        collector=None, lease_seconds=180, monitor=None, publish=None, since=None, request_day=None):
    """Commit raw objects and an immutable snapshot before atomically switching the state pointer."""
    # Collection-only feeds and local trials reuse the same storage and lease protocol. The
    # deployed handler always uses the approved collector and its allowlist.
    allowed = ADAPTERS if collector is None or collector is collect else JURISDICTIONS
    collector = collector or collect
    if state not in allowed or now.tzinfo is None:
        raise ValueError("Expected an adapter code and timezone-aware time")
    slot = _scheduled_time(scheduled_at, now)
    if publish and (not slot or replay or not since or state not in APPROVED):
        raise ValueError("Only scheduled, approved states may publish")
    now = now.astimezone(dt.timezone.utc)
    owner = uuid.uuid4().hex
    epoch = int(now.timestamp())
    # Longer than the Lambda timeout. A stopped worker eventually loses its lease.
    record = backend.claim(state, owner, epoch, epoch + lease_seconds)
    result = {"state": state, "would_notify": 0}
    if record is None:
        return {**result, "status": "busy"}
    committed = False
    try:
        if record.get("pending_filings") and not replay:
            # Recover before the duplicate-slot check, even if the agency has
            # already replaced the report. Never drain a batch on a quiet run.
            if not publish:
                raise ValueError("Pending delivery needs an enabled schedule")
            _deliver(state, backend, record, publish)
            backend.commit(state, owner, record, keep_lease=True)
        prior_slot = record.get("scheduled_at", "")
        if slot and (slot < prior_slot or (slot == prior_slot and record.get("slot_ok"))):
            if monitor and slot == prior_slot and record.get("observation"):
                monitor.restore(record["observation"])
                monitor.finish()
            return {**result, "status": "duplicate"}

        store = restore(state, backend, record)
        if request_day:
            if record.get("request_day", "") >= request_day:
                return {**result, "status": "duplicate"}
            # Reserve the day's request before any HTTP I/O, including on timeout.
            record["request_day"] = request_day
            backend.commit(state, owner, record, keep_lease=True)
        prior_rows = list(store.notices.values()) if publish else []
        previous = store.checkpoints.get(state)
        tracking = {"monitor": monitor} if monitor else {}
        changes = collector(state, store, fetch=fetch, now=now, simulate=True, **tracking)
        health = store.health[state]
        failed = bool(health["failures"])
        prefix = f"collection/v1/{state}"
        if not (failed and monitor):
            # Failed monitored exports use the expiring diagnostic prefix.
            for digest, data in store.raw.items():
                backend.put(f"{prefix}/raw/{digest}", data)

        # Rehearsals never change the current head, health, delivery or scheduler watermark.
        if replay:
            return ({**result, "status": "failed", "error": health.get("error")} if failed
                    else {**result, "status": "replay"})

        if slot and slot == prior_slot and failed:
            # A Lambda retry for the same tick counts as a single failed check.
            health["failures"] = max(1, record["health"].get("failures", 0))
        if slot:
            record.update(scheduled_at=slot, slot_ok=not failed)
        if not failed and previous != store.checkpoints[state]:
            # Each changed report keeps its predecessor for recovery and revision history.
            payload = _encode({"state": state, "previous": record.get("head"),
                               "checkpoint": store.checkpoints[state], "notices": store.notices})
            head = f"{prefix}/snapshots/{hashlib.sha256(payload).hexdigest()}.json.gz"
            backend.put(head, gzip.compress(payload, mtime=0))
            record["head"] = head
            if publish:
                changes = new_filings(state, prior_rows, store.notices.values(), since, now)
                if changes:
                    batch = _encode({"head": head, "events": changes})
                    key = f"{prefix}/delivery/{hashlib.sha256(batch).hexdigest()}.json"
                    backend.put(key, batch)
                    record["pending_filings"] = key

        result.update(status="failed" if failed else "ok", filings=len(store.notices),
                      would_notify=len(changes), review=len(store.review))
        audit = f"{prefix}/runs/{now:%Y/%m/%d}/{owner}.json"
        backend.put(audit, _encode({**result, "attempt": now.isoformat(), "scheduled_at": slot,
                                    "head": record.get("head"), "raw": sorted(store.raw),
                                    "review_cases": store.review, "error": health.get("error")}))
        if slot:
            record.pop("observation", None)
            if monitor and not failed:
                record["observation"] = monitor.stage()
        record.update(health=health, last_run=audit)
        if record.get("pending_filings"):
            # Persist the new head and its dispatch intent together before SNS.
            backend.commit(state, owner, record, keep_lease=True)
            _deliver(state, backend, record, publish)
        backend.commit(state, owner, record)
        committed = True
        return result
    finally:
        if not committed:
            backend.release(state, owner)


def snapshot(backend, states, *, now, demo=False, live=None, published=(), alert_states=None):
    """Recompute health even when the scheduled collector itself has stopped running."""
    active = set(states)
    live = live or {}
    if alert_states is None:
        alert_states = live.keys()
    if set(alert_states) - (live.keys() | set(published)) or set(alert_states) - APPROVED:
        raise ValueError("No delivery path for this source")
    feeds = {}
    if published:
        from state_feeds import sources
        feeds = sources(published)
        if demo or feeds.keys() & (active | live.keys()):
            raise ValueError("Collection modes must be disjoint")
    if (active - ADAPTERS.keys() or (not demo and active - SOURCES.keys())
            or live.keys() - SOURCES.keys() or active.intersection(live) or (demo and live)):
        raise ValueError("Unreviewed feed")
    entries = []
    for code, name in JURISDICTIONS.items():
        entry = {"code": code, "name": name, "status": "research"}
        if code in active or code in SOURCES or code in feeds:
            source = feeds.get(code) or ADAPTERS[code]
            record = backend.read(code) if code in active or code in feeds else {}
            data = live.get(code, record.get("health", {}))
            health = public_health(code, Store(health={code: data}), now, source=source)
            check = health.pop("status")
            if check == "pending":
                check = "retrying" if health["last_success"] else "unverified"
            entry.update(health, status="unverified", cadence=source.cadence)
            if not source.fixture_only:
                entry["source_url"] = source.url
            if code in live:
                entry.update(status=check, collection_enabled=True,
                             alerts_enabled=code in alert_states and bool(health["last_success"]))
            elif code in feeds:
                entry.update(status=check, alerts_enabled=code in alert_states and bool(health["last_success"]),
                             collection_enabled=True,
                             filing_date_basis=source.filing_date_basis)
            elif code in active:
                # Testing a feed is separate from offering live alerts on the map.
                entry["status"] = "demo" if demo and code in SOURCES and health["last_success"] else "shadow"
                entry["check_status"] = check
        entries.append(entry)
    return {"jurisdictions": entries}
