"""Per-schedule health, incident creation and recovery independent of alert delivery."""

from datetime import datetime, timedelta
import hashlib
import json

from collection import next_check
import diagnostics
import repair_formats
from .policy import COLLECTORS, stamp

TERMINAL = {"RECOVERED", "RESOLVED"}
PENDING = {"REPAIR_REQUESTED", "REPAIR_IN_PROGRESS"}
READY = {"PR_CREATED", "AWAITING_REVIEW"}


def current(health):
    issue = health.get("incident")
    if issue and issue["status"] not in TERMINAL:
        return issue
    return None


def transition(issue, status, now):
    if issue.get("status") != status:
        issue["status"] = status
        issue.setdefault("transitions", []).append({"status": status, "at": stamp(now)})
        issue["transitions"] = issue["transitions"][-32:]


def notify(health, event, policy, now):
    """Atomic, small outbox. No records, source data, log text or private references."""
    issue = health["incident"]
    if not policy.notifications or issue.get("suppressed"):
        return
    key = f"{issue['incident_id']}/{event}"
    if event in ("REPAIR_STARTED", "REPAIR_FAILED"):
        key += f"/{len(issue['attempts'])}"
    if key in issue.setdefault("notification_keys", []):
        return
    issue["notification_keys"].append(key)
    fields = ("incident_id", "state", "failure_category", "failures", "first_seen", "last_seen",
              "workflow_url", "pr_url", "last_recovery")
    item = {k: issue[k] for k in fields if issue.get(k) is not None}
    if event in ("REPAIR_FAILED", "ESCALATED"):
        item["reason"] = issue["attempts"][-1].get("reason") if event == "REPAIR_FAILED" else issue["reason"]
    if event == "REPAIR_STARTED" and issue["attempts"][-1].get("dry_run"):
        item["dry_run"] = True
    queue = health.setdefault("outbox", [])
    if len(queue) >= 24:
        health["notification_overflow"] = True
        return
    queue.append({**item, "key": key, "event": event, "at": stamp(now)})


def escalate(health, reason, policy, now):
    issue = health["incident"]
    transition(issue, "ESCALATED", now)
    issue["reason"] = reason
    notify(health, "ESCALATED", policy, now)


def schema_pair(issue):
    return {"state": issue["state"], "expected": issue.get("expected", []),
            "observed": issue.get("observed", [])}


def eligible(issue, policy):
    if (not issue or issue.get("suppressed") or not policy.enabled(issue["state"])
            or issue["failure_category"] not in {"MISSING_REQUIRED_COLUMNS", "SCHEMA_CHANGED"}):
        return False
    pair = schema_pair(issue)
    return (len(json.dumps(pair).encode()) <= policy.max_bytes
            and repair_formats.candidate(**pair) is not None)


def _failure(health, sample, policy, now, *, repeat=False):
    state = health["state"]
    rules = policy.rules(state)
    category = sample["category"]
    prior = health.get("failure_category")
    health["failures"] = health.get("failures", 0) + int(not repeat)
    health["same_cause"] = health.get("same_cause", 0) + int(not repeat) if prior == category else 1
    health["failure_category"] = category
    health["error"] = diagnostics.SUMMARY[category]
    issue = current(health)
    good = health.get("good", {})
    expected = sample.get("expected", good.get("schema", []))
    observed = sample.get("schema", [])
    signature = hashlib.sha256(json.dumps([category, expected, observed]).encode()).hexdigest()
    if not issue:
        confirmed = (category in diagnostics.STRUCTURAL and health["same_cause"] >= rules["structural"])
        if not confirmed and health["failures"] < rules["failures"]:
            return
        sequence = health["sequence"] = health.get("sequence", 0) + 1
        issue = health["incident"] = {
            "incident_id": f"WW-{state}-{stamp(now)[:10].replace('-', '')}-{sequence:03d}",
            "state": state, "collector_id": health["collector_id"], "version": health["version"],
            "first_seen": health["first_failure"], "attempts": [], "signature": signature,
        }
        transition(issue, "DETECTED", now)
    changed = issue["signature"] != signature
    issue.update(last_seen=stamp(now), failures=health["failures"], failure_category=category,
                 expected=expected, observed=observed, signature=signature,
                 evidence=sample.get("evidence"), previous_evidence=good.get("evidence"),
                 stats=sample.get("stats", {}), previous_stats=good.get("stats", {}))
    if issue["status"] == "DETECTED":
        notify(health, "INCIDENT", policy, now)
        transition(issue, "INVESTIGATING", now)
        if not eligible(issue, policy):
            # A human receives one opening message including the escalation.
            issue["reason"] = "MANUAL_REVIEW"
            transition(issue, "ESCALATED", now)
    elif changed:
        # Never let a pending repair for a different schema continue.
        escalate(health, "FAILURE_CHANGED", policy, now)


def _success(health, sample, policy, now):
    issue = current(health)
    health.update(last_success=stamp(now), failures=0, same_cause=0, failure_category=None,
                  error=None, first_failure=None)
    health["good"] = sample
    if issue:
        health["recovered_incidents"] = health.get("recovered_incidents", 0) + 1
        health["last_recovery"] = issue["last_recovery"] = stamp(now)
        issue["resolution"] = "VALIDATED_COLLECTION"
        transition(issue, "RECOVERED", now)
        notify(health, "RECOVERED", policy, now)


def _record(health, state, slot, sample, policy, now):
    category = sample.get("category")
    if category is not None and category not in diagnostics.CATEGORIES:
        raise ValueError("Unknown failure category")
    prior = health.get("slot", "")
    if slot and (slot < prior or (slot == prior and health.get("slot_ok"))):
        return "duplicate"
    repeat = bool(slot and slot == prior)
    if repeat and category:
        fields = ("category", "schema", "expected")
        if all(sample.get(k) == health.get("latest", {}).get(k) for k in fields):
            return "duplicate"
    collector_id, version = COLLECTORS[state]
    health.update(state=state, collector_id=collector_id, version=version)
    health.setdefault("monitoring_since", stamp(now))
    if category != "MISSED_COLLECTION":
        health["last_attempt"] = stamp(now)
    # On-demand failures are visible but don't count as failed scheduled
    # collections. A successful authorized on-demand validation can recover.
    if slot:
        health.update(slot=slot, slot_ok=not category)
    elif prior and not category and stamp(now) >= prior:
        # A later manual validation also satisfies the already attempted
        # slot. Its delayed retry cannot reopen a recovered incident.
        health["slot_ok"] = True
    sample = dict(sample)
    periods = sample.pop("periods", None)
    health["latest"] = sample
    if category:
        if slot:
            health["first_failure"] = health.get("first_failure") or stamp(now)
            _failure(health, sample, policy, now, repeat=repeat)
    else:
        if periods:
            health["periods"] = periods
        health["previous_success"] = health.get("good", {}).get("stats", {})
        _success(health, sample, policy, now)
    return "failed" if category else "ok"


def observe(journal, state, scheduled, sample, policy, now):
    if state not in policy.states:
        return "disabled"
    slot = stamp(scheduled) if scheduled else None
    if scheduled and scheduled > now + timedelta(minutes=1):
        raise ValueError("Future collector slot")
    def commit(health, _):
        # Backfill overdue gaps if both the collector and watchdog were down.
        # Never manufacture a failure for the delivery being handled now.
        if slot and health.get("monitoring_since"):
            _gaps(health, state, policy, now, before=scheduled)
        return _record(health, state, slot, sample, policy, now)
    return journal.update(state, commit)


def missed(journal, state, policy, now):
    """Advance the watchdog independently. One failure per overdue local calendar slot."""
    if state not in policy.states:
        return 0

    return journal.update(state, lambda health, _: _gaps(health, state, policy, now))


def _gaps(health, state, policy, now, before=None):
    collector_id, version = COLLECTORS[state]
    health.update(state=state, collector_id=collector_id, version=version)
    start = health.setdefault("monitoring_since", stamp(now))
    after = datetime.fromisoformat(health.get("slot") or start)
    grace = timedelta(minutes=policy.rules(state)["grace_minutes"])
    count = 0
    while count < 366:
        due = next_check(state, after)
        if due + grace > now or (before is not None and due >= before):
            break
        _record(health, state, stamp(due), {"category": "MISSED_COLLECTION"}, policy, now)
        health["missed_total"] = health.get("missed_total", 0) + 1
        health["last_missed_slot"] = stamp(due)
        after = due
        count += 1
    return count
