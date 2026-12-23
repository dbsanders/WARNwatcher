"""Bounded dispatch, one live workflow per state, and a narrow OIDC callback surface."""

from datetime import datetime, timedelta, timezone
import hashlib
import re

from .health import PENDING, current, eligible, escalate, notify, schema_pair, transition
from .policy import REPOSITORY, stamp

FAILURE_REASONS = {"AMBIGUOUS_CHANGE", "REPRODUCTION_FAILED", "OUT_OF_SCOPE", "PROPOSAL_FAILED",
                   "VALIDATION_FAILED", "PUBLICATION_FAILED"}


def _cool(issue, now, policy):
    attempts = issue["attempts"]
    if not attempts:
        return True
    last = attempts[-1]
    return (last.get("status") == "FAILED"
            and now >= datetime.fromisoformat(last["ended"]) + timedelta(hours=policy.cooldown_hours))


def can_retry(issue, policy, now):
    return (eligible(issue, policy) and issue["status"] == "ESCALATED" and not issue.get("pr_url")
            and len(issue["attempts"]) < policy.max_attempts and _cool(issue, now, policy))


def operator(journal, state, identifier, action, policy, now):
    """Admin retries requeue only. A separate scheduler reserves and dispatches."""
    def apply(health, _):
        issue = health.get("incident")
        if not issue or issue["incident_id"] != identifier or issue["status"] == "RESOLVED":
            return False
        if action == "resolve":
            transition(issue, "RESOLVED", now)
            issue["resolution"] = "OPERATOR_REVIEWED"
            issue["resolved_at"] = stamp(now)
        elif not current(health):
            return False
        elif action == "acknowledge":
            issue.setdefault("acknowledged_at", stamp(now))
        elif action == "suppress":
            issue["suppressed"] = True
            issue["suppressed_at"] = stamp(now)
            escalate(health, "OPERATOR_SUPPRESSED", policy, now)
            health["outbox"] = [msg for msg in health.get("outbox", []) if msg["incident_id"] != identifier]
        elif action == "resume" and issue.get("suppressed"):
            issue["suppressed"] = False
        elif action == "retry" and can_retry(issue, policy, now):
            transition(issue, "INVESTIGATING", now)
            issue.pop("reason", None)
            issue["retry_requested_at"] = stamp(now)
        else:
            return False
        return True
    return state in policy.states and journal.update(state, apply)


def inputs(issue):
    """Public workflow inputs have no source URL, commands, raw digest or document keys."""
    return {"incident_id": issue["incident_id"], "state": issue["state"], "collector_id": issue["collector_id"],
            "failure_category": issue["failure_category"], "evidence_id": issue["attempts"][-1]["reference"]}


def _release(budget, state, reference):
    lease = budget.get("active", {}).get(state)
    if lease and lease["reference"] == reference:
        del budget["active"][state]


def _fail(health, budget, policy, now, reason):
    issue = health["incident"]
    attempt = issue["attempts"][-1]
    attempt.update(status="FAILED", reason=reason, ended=stamp(now))
    _release(budget, issue["state"], attempt["reference"])
    notify(health, "REPAIR_FAILED", policy, now)
    escalate(health, reason, policy, now)


def reserve(journal, state, policy, now, *, identifier=None):
    """Charge once before dispatch. Conflicting workers cannot overspend the daily cap."""
    def claim(health, budget):
        issue = current(health)
        if not issue or issue["status"] != "INVESTIGATING" or (identifier and issue["incident_id"] != identifier):
            return None
        if not eligible(issue, policy):
            escalate(health, "INELIGIBLE", policy, now)
            return None
        if len(issue["attempts"]) >= policy.max_attempts:
            escalate(health, "ATTEMPT_LIMIT", policy, now)
            return None
        if not _cool(issue, now, policy):
            return None
        active = budget["active"] = {k: v for k, v in budget.get("active", {}).items() if v["until"] > stamp(now)}
        today = now.astimezone(timezone.utc).date().isoformat()
        if budget.get("date") != today:
            budget.update(date=today, count=0)
        if state in active or len(active) >= policy.concurrent or budget["count"] >= policy.max_daily:
            return None
        budget["count"] += 1
        number = len(issue["attempts"]) + 1
        material = f"{issue['incident_id']}/{number}/{issue['signature']}"
        reference = hashlib.sha256(material.encode()).hexdigest()[:32]
        end = stamp(now + timedelta(minutes=policy.minutes))
        active[state] = {"until": end, "reference": reference}
        issue["attempts"].append({"number": number, "started": stamp(now), "until": end, "reference": reference,
                                  "status": "REQUESTED", "dry_run": policy.dry_run})
        issue.pop("workflow_url", None)
        issue.pop("reason", None)
        transition(issue, "REPAIR_REQUESTED", now)
        return inputs(issue)

    if not policy.enabled(state):
        return None
    return journal.update(state, claim, budget=True)


def expire(journal, state, policy, now):
    def tick(health, budget):
        issue = health.get("incident")
        if not issue or not issue.get("attempts"):
            return False
        last = issue["attempts"][-1]
        if last["status"] not in ("REQUESTED", "RUNNING"):
            return False
        if issue["status"] not in PENDING:
            last.update(status="CANCELLED", ended=stamp(now))
            _release(budget, state, last["reference"])
        elif not policy.enabled(state) or policy.dry_run != last["dry_run"]:
            _fail(health, budget, policy, now, "DISABLED")
        elif last["until"] <= stamp(now):
            _fail(health, budget, policy, now, "WORKFLOW_TIMEOUT")
        else:
            return False
        return True
    return journal.update(state, tick, budget=True)


def dispatch_failed(journal, request, policy, now):
    def failed(health, budget):
        issue = current(health)
        if issue and issue["status"] == "REPAIR_REQUESTED" and inputs(issue) == request:
            _fail(health, budget, policy, now, "DISPATCH_FAILED")
            return True
        return False
    return journal.update(request["state"], failed, budget=True)


def _number(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value)


def bridge(journal, event, policy, now, *, simulated=False):
    """Only a trusted workflow may claim a reservation and report its outcome.

    Accept no free text, model prompts, URLs, raw fixtures, or health mutations.
    Do not allow a GitHub rerun or duplicate dispatch to spend a second model call.
    """
    denied = {"authorized": False}
    if not isinstance(event, dict) or not isinstance(event.get("state"), str):
        return denied
    state = event["state"]
    if policy.dry_run != simulated or not policy.enabled(state) or not _number(event.get("run_id")):
        return denied
    action = event.get("action")
    if action not in ("start", "check", "failed", "published"):
        return denied
    extras = {"pr_number"} if action == "published" else set()
    if extras and not _number(event.get("pr_number")):
        return denied
    if action == "failed" and "reason" in event:
        if not isinstance(event["reason"], str) or event["reason"] not in FAILURE_REASONS:
            return denied
        extras.add("reason")
    if action in ("failed", "published") and "usage" in event:
        usage = event["usage"]
        if not isinstance(usage, dict) or usage.keys() - {"input_tokens", "output_tokens", "estimated_micro_usd"}:
            return denied
        if any(type(v) is not int or not 0 <= v < 10**10 for v in usage.values()):
            return denied
        extras.add("usage")

    def apply(health, budget):
        issue = current(health)
        if not eligible(issue, policy) or not issue.get("attempts"):
            return denied
        expected = inputs(issue)
        if (event.keys() != set(expected) | {"action", "run_id"} | extras
                or any(event[key] != value for key, value in expected.items())):
            return denied
        attempt = issue["attempts"][-1]
        if action == "published" and issue["status"] == "AWAITING_REVIEW":
            # Acknowledgement only. Re-delivery cannot replace the PR, alter
            # the recorded usage or enqueue a duplicate notification.
            same = (attempt.get("run_id") == event["run_id"] and attempt.get("dry_run") == simulated
                    and attempt.get("pr_url", "").endswith("/pull/" + event["pr_number"]))
            return {"authorized": same}
        if issue["status"] not in PENDING:
            return denied
        lease = budget.get("active", {}).get(state)
        if (not lease or lease["reference"] != attempt["reference"] or attempt["dry_run"] != simulated
                or attempt["until"] <= stamp(now)):
            return denied
        run = event["run_id"]
        if action == "start":
            if issue["status"] != "REPAIR_REQUESTED":
                return denied
            if not simulated and datetime.fromisoformat(attempt["until"]) - now < timedelta(minutes=8, seconds=15):
                # The runner also needs eight minutes remaining after the
                # response. Avoid a misleading started email for a late job.
                _fail(health, budget, policy, now, "WORKFLOW_DELAYED")
                return denied
            attempt.update(run_id=run, status="RUNNING")
            if not simulated:
                issue["workflow_url"] = f"https://github.com/{REPOSITORY}/actions/runs/{run}"
                attempt["workflow_url"] = issue["workflow_url"]
            transition(issue, "REPAIR_IN_PROGRESS", now)
            notify(health, "REPAIR_STARTED", policy, now)
            return {"authorized": True, "incident": schema_pair(issue), "until": attempt["until"]}
        if issue["status"] != "REPAIR_IN_PROGRESS" or attempt.get("run_id") != run:
            return denied
        if action == "check":
            return {"authorized": True, "incident": schema_pair(issue), "until": attempt["until"]}
        attempt["usage"] = event.get("usage", {})
        if action == "failed":
            _fail(health, budget, policy, now, event.get("reason", "VALIDATION_OR_WORKFLOW_FAILED"))
        elif action == "published":
            number = event["pr_number"]
            transition(issue, "PR_CREATED", now)
            issue["pr_url"] = (f"https://example.invalid/pull/{number}" if simulated
                               else f"https://github.com/{REPOSITORY}/pull/{number}")
            attempt.update(status="PR_CREATED", ended=stamp(now), pr_url=issue["pr_url"])
            _release(budget, state, attempt["reference"])
            transition(issue, "AWAITING_REVIEW", now)
            notify(health, "PR_READY", policy, now)
        return {"authorized": True}

    return journal.update(state, apply, budget=True)
