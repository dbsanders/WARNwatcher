"""Operator projections and periodic work. Only the scheduler can deliver or dispatch."""

from datetime import timedelta
import json
import re
import uuid

from diagnostics import SUMMARY
from .health import PENDING, READY, current, missed
from .policy import stamp
from .repair import bridge, can_retry, dispatch_failed, expire, operator, reserve

TITLES = {
    "INCIDENT": "Collector needs review",
    "REPAIR_STARTED": "Repair investigation started",
    "PR_READY": "Draft pull request ready",
    "REPAIR_FAILED": "Automated repair unsuccessful",
    "ESCALATED": "Manual investigation needed",
    "RECOVERED": "Collection recovered",
}
RECOMMEND = {
    "INCIDENT": "Check the official report and private collector health. Leave the last good dataset in place.",
    "REPAIR_STARTED": "Watch the restricted repair run. It cannot merge or deploy changes.",
    "PR_READY": "Review the proposed alias and regression fixture, CI results and missing-notice plan.",
    "REPAIR_FAILED": "Check the workflow or dispatch configuration. A retry requires an operator and cooldown.",
    "ESCALATED": "Investigate the agency or infrastructure issue manually. Respect all source access policies.",
    "RECOVERED": "Compare the recovered report with the last good period and close any stale draft.",
}
REVIEW = {
    "AMBIGUOUS_CHANGE": "Compare the new header's meaning and units with the previous report before making a change.",
    "REPRODUCTION_FAILED": "Reproduce the failure privately using the approved parser and the saved documents.",
    "OUT_OF_SCOPE": "A change outside the approved repair scope needs a separate human review.",
    "PROPOSAL_FAILED": "Check the model job, environment permissions and project spending limits.",
    "VALIDATION_FAILED": "Check the regression and compatibility results before considering another attempt.",
    "PUBLICATION_FAILED": "Check the current main revision, existing repair branch and draft before retrying.",
    "DISPATCH_FAILED": "Check the dispatch App and look for a queued GitHub run before requesting another attempt.",
    "WORKFLOW_TIMEOUT": "Check the run deadline and any existing draft before requesting another attempt.",
    "WORKFLOW_DELAYED": "The runner arrived too late. Check the queue and protected environment rules.",
}


def message(item):
    """Allowlist, don't redact. A message is informational and grants no authority."""
    event = item["event"]
    safe = {k: item[k] for k in ("incident_id", "state", "failure_category", "failures", "at", "first_seen",
                                   "last_seen", "workflow_url", "pr_url", "last_recovery") if k in item}
    action = RECOMMEND[event]
    title = TITLES[event]
    if item.get("reason") in REVIEW:
        action = REVIEW[item["reason"]]
        safe["reason"] = item["reason"]
    if item.get("dry_run"):
        title = "Simulated repair started"
        action = "Review the simulation in collector health. This dry run makes no GitHub or model requests."
        safe["dry_run"] = True
    safe.update(event=event, recommended_action=action)
    intro = (SUMMARY[item["failure_category"]] if event != "RECOVERED"
             else "The source passed validation again.")
    subject = f"[WARNwatcher][{item['state']}][{event}] {title}"
    body = (f"{item['incident_id']} · {intro}\n{action}\n\n"
            "This notification does not authorize code execution, deployment or account changes.\n\n"
            + json.dumps(safe, sort_keys=True, indent=2))
    return subject, body


def deliver(journal, state, policy, now, send):
    """Lease each notification before publishing. Retry definite failures on a later sweep."""
    if not (send and policy.notifications):
        return 0
    sent = 0
    for _ in range(8):
        token = uuid.uuid4().hex

        def take(health, _):
            for item in health.get("outbox", []):
                if item.get("claimed_until", "") > stamp(now):
                    continue
                item.update(token=token, claimed_until=stamp(now + timedelta(minutes=10)))
                return item
            return None

        item = journal.update(state, take)
        if not item:
            break
        subject, body = message(item)
        send(subject, body)
        sent += 1

        def done(health, _):
            health["outbox"] = [entry for entry in health["outbox"] if entry.get("token") != token]

        journal.update(state, done)
    return sent


def sweep(journal, state, policy, now, *, send=None, dispatch=None):
    if state not in policy.states:
        raise ValueError("Inactive collector")
    delayed = missed(journal, state, policy, now)
    expire(journal, state, policy, now)
    report = {"state": state, "missed": delayed, "dispatch": "idle"}
    request = reserve(journal, state, policy, now)
    if request:
        if policy.dry_run:
            # Exercise the same fences and state transitions, with no credential
            # lookup, network requests, or pretend PR link in the real journal.
            start = {**request, "run_id": "1", "action": "start"}
            if bridge(journal, start, policy, now, simulated=True)["authorized"]:
                def finish(health, budget):
                    from .health import transition
                    issue = current(health)
                    if issue and issue["status"] == "REPAIR_IN_PROGRESS" and issue["attempts"][-1]["dry_run"]:
                        issue["attempts"][-1].update(ended=stamp(now), status="SIMULATED")
                        issue["reason"] = "DRY_RUN_COMPLETE"
                        transition(issue, "ESCALATED", now)
                        budget["active"].pop(state, None)
                journal.update(state, finish, budget=True)
                report["dispatch"] = "simulated"
        else:
            try:
                # The workflow independently claims this exact attempt.
                dispatch(request)
                report["dispatch"] = "requested"
            except Exception:
                dispatch_failed(journal, request, policy, now)
                report["dispatch"] = "failed"
    report["notifications"] = deliver(journal, state, policy, now, send)
    return report


def _row(state, health):
    issue = current(health) or {}
    failures = health.get("failures", 0)
    good = health.get("good", {}).get("stats", {})
    status = "healthy" if health.get("last_success") else "unknown"
    if failures or good.get("warnings"):
        status = "delayed"
    if issue and health.get("failure_category") != "MISSED_COLLECTION":
        status = "failed"
    stage = issue.get("status")
    return {"state": state, "status": status, "last_attempt": health.get("last_attempt"),
            "last_success": health.get("last_success"), "failures": failures,
            "records_accepted": good.get("accepted"),
            "failure_category": health.get("failure_category") or next(iter(good.get("warnings", [])), None),
            "incident_id": issue.get("incident_id"), "incident_status": stage,
            "repair_status": stage if stage in PENDING | READY | {"ESCALATED", "INVESTIGATING"} else None,
            "last_recovery": health.get("last_recovery"), "pr_url": issue.get("pr_url")}


def admin(journal, event, policy, now):
    """Internal IAM invocation only. HTTP caller authorization is checked by watchlist_api."""
    if not policy.states:
        return {"error": "disabled"}
    if event == {"action": "admin_list"}:
        health = {state: journal.read(state) for state in sorted(policy.states)}
        return {"collectors": [_row(k, v) for k, v in health.items()],
                "recovered_incidents": sum(v.get("recovered_incidents", 0) for v in health.values())}
    if not isinstance(event, dict) or set(event) != {"action", "state", "incident_id"}:
        return {"error": "not_found"}
    state, code = event["state"], event["incident_id"]
    if (not isinstance(state, str) or state not in policy.states or not isinstance(code, str)
            or not re.fullmatch(rf"WW-{state}-[0-9]{{8}}-[0-9]{{3,6}}", code)):
        return {"error": "not_found"}
    if event["action"] == "admin_detail":
        issue = journal.incident(code)
        if not issue or issue["state"] != state:
            return {"error": "not_found"}
        fields = ("state", "incident_id", "status", "failure_category", "first_seen", "last_seen",
                  "failures", "workflow_url", "pr_url", "last_recovery")
        detail = {key: issue.get(key) for key in fields}
        if issue.get("reason"):
            detail["reason"] = issue["reason"]
        if "accepted" in issue.get("previous_stats", {}):
            detail["previous_accepted"] = issue["previous_stats"]["accepted"]
        for name in ("parsed", "accepted", "rejected"):
            if name in issue.get("stats", {}):
                detail[name] = issue["stats"][name]
        for name in ("input_tokens", "output_tokens", "estimated_micro_usd"):
            values = [a["usage"][name] for a in issue["attempts"] if name in a.get("usage", {})]
            if values:
                detail[name] = sum(values)
        return {"incident": {**detail, "repair_attempts": len(issue["attempts"]),
                             "can_retry": can_retry(issue, policy, now)}}
    if event["action"] in ("admin_retry", "admin_resolve", "admin_acknowledge", "admin_suppress", "admin_resume"):
        accepted = operator(journal, state, code, event["action"].removeprefix("admin_"), policy, now)
        return {"accepted": True} if accepted else {"error": "conflict"}
    return {"error": "not_found"}
