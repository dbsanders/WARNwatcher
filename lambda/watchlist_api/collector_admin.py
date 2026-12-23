"""Narrow interface between authenticated administrators and collector control.

The caller must authorize the current account first. Only structured fields
cross this boundary. Neither raw diagnostics nor account details are forwarded.
"""

from datetime import datetime, timezone
import json
import os
import re

import boto3


ACTIONS = {
    "/admin/collectors": "admin_list",
    "/admin/collectors/detail": "admin_detail",
    "/admin/collectors/retry": "admin_retry",
}
_STATES = frozenset((
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT "
    "NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY"
).split())
_REPAIR = {"INVESTIGATING", "REPAIR_REQUESTED", "REPAIR_IN_PROGRESS", "PR_CREATED", "AWAITING_REVIEW", "ESCALATED"}
_LIFECYCLE = _REPAIR | {"DETECTED", "RECOVERED", "RESOLVED"}
_REASONS = {
    "MANUAL_REVIEW", "FAILURE_CHANGED", "OPERATOR_SUPPRESSED", "DRY_RUN_COMPLETE", "INELIGIBLE",
    "ATTEMPT_LIMIT", "DISABLED", "WORKFLOW_TIMEOUT", "WORKFLOW_DELAYED", "DISPATCH_FAILED",
    "VALIDATION_OR_WORKFLOW_FAILED", "AMBIGUOUS_CHANGE", "REPRODUCTION_FAILED", "VALIDATION_FAILED",
    "OUT_OF_SCOPE", "PROPOSAL_FAILED", "PUBLICATION_FAILED",
}
_DETAIL_COUNTS = ("previous_accepted", "parsed", "accepted", "rejected",
                  "input_tokens", "output_tokens", "estimated_micro_usd")
_CATEGORIES = {
    "HTTP_TIMEOUT", "HTTP_404", "HTTP_403", "HTTP_429", "HTTP_5XX", "DNS_ERROR", "TLS_ERROR",
    "UNEXPECTED_CONTENT_TYPE", "EMPTY_DOCUMENT", "DOCUMENT_CORRUPT", "MISSING_REQUIRED_COLUMNS",
    "SCHEMA_CHANGED", "PARSER_EXCEPTION", "UNEXPECTED_RECORD_COUNT", "DATA_VALIDATION_FAILURE",
    "SOURCE_RELOCATED", "SOURCE_STALE", "MISSED_COLLECTION", "AUTHENTICATION_REQUIRED",
    "CAPTCHA_DETECTED", "INFRASTRUCTURE_ERROR", "UNKNOWN",
}
_ERRORS = {
    "not_found": (404, {"message": "incident unavailable"}),
    "conflict": (409, {"message": "incident is not eligible for retry"}),
    "disabled": (503, {"code": "disabled", "message": "collector control disabled"}),
    "unavailable": (503, {"message": "collector control unavailable"}),
}


def _invoke(function, command):
    # A timed-out retry request may already have taken effect. Never re-send
    # automatically. The control service enforces eligibility and budgets.
    from botocore.config import Config

    client = boto3.client("lambda", config=Config(
        connect_timeout=2, read_timeout=10, retries={"total_max_attempts": 1},
    ))
    reply = client.invoke(FunctionName=function, InvocationType="RequestResponse",
                          Payload=json.dumps(command).encode())
    if reply.get("StatusCode") != 200 or reply.get("FunctionError"):
        raise ValueError("Collector control invocation failed")
    result = json.loads(reply["Payload"].read())
    if not isinstance(result, dict):
        raise ValueError("Unexpected control response")
    return result


def _matches(state, incident_id):
    if not isinstance(state, str) or state not in _STATES or not isinstance(incident_id, str):
        return False
    if not re.fullmatch(rf"WW-{state}-[0-9]{{8}}-[0-9]{{3,6}}", incident_id):
        return False
    try:
        datetime.strptime(incident_id.split("-")[2], "%Y%m%d")
        return True
    except ValueError:
        return False


def _valid_count(value):
    return type(value) is int and 0 <= value < 2**53


def _count(value):
    if not _valid_count(value):
        raise ValueError("Invalid count")
    return value


def _time(value):
    if value is None:
        return None
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("Missing time zone")
    return stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _link(value, path):
    pattern = rf"https://github\.com/dbsanders/WARNwatcher/{path}/[1-9][0-9]{{0,18}}"
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _common(row):
    category = row.get("failure_category")
    return {
        "failure_category": category if category is None or category in _CATEGORIES else "UNKNOWN",
        "failures": _count(row["failures"]),
        "last_recovery": _time(row.get("last_recovery")),
        "pr_url": _link(row.get("pr_url"), "pull"),
    }


def _listing(result):
    rows = result["collectors"]
    if not isinstance(rows, list) or len(rows) > len(_STATES):
        raise ValueError("Unexpected collector list")
    collectors = {}
    for row in rows:
        state, status = row["state"], row["status"]
        incident, lifecycle, repair = (row.get(key) for key in ("incident_id", "incident_status", "repair_status"))
        if (state not in _STATES or state in collectors or status not in {"healthy", "delayed", "failed", "unknown"}
                or (incident is not None and not _matches(state, incident))
                or (lifecycle is not None and lifecycle not in _LIFECYCLE)
                or (repair is not None and repair not in _REPAIR)):
            raise ValueError("Invalid collector")
        accepted = row.get("records_accepted")
        collectors[state] = {
            **_common(row), "state": state, "status": status,
            "last_success": _time(row.get("last_success")), "last_attempt": _time(row.get("last_attempt")),
            "records_accepted": None if accepted is None else _count(accepted),
            "incident_id": incident, "incident_status": lifecycle, "repair_status": repair,
        }
    return {"collectors": list(collectors.values()), "recovered_incidents": _count(result["recovered_incidents"])}


def _detail(result, command):
    item = result["incident"]
    if (item["state"] != command["state"] or item["incident_id"] != command["incident_id"]
            or item["status"] not in _LIFECYCLE):
        raise ValueError("Invalid incident")
    # An early failure may supply only part of the report or usage statistics.
    # Never infer missing counts, or relay raw validation errors or usage objects.
    optional = {k: item[k] for k in _DETAIL_COUNTS if _valid_count(item.get(k))}
    reason = item.get("reason")
    if isinstance(reason, str) and reason in _REASONS:
        optional["reason"] = reason
    return {"incident": {
        **_common(item), **optional, "state": item["state"], "incident_id": item["incident_id"], "status": item["status"],
        "first_seen": _time(item.get("first_seen")), "last_seen": _time(item.get("last_seen")),
        "repair_attempts": _count(item["repair_attempts"]),
        "workflow_url": _link(item.get("workflow_url"), "actions/runs"),
        "can_retry": item.get("can_retry") is True and item["status"] not in {"RECOVERED", "RESOLVED"},
    }}


def request(path, payload):
    """Translate a fixed API operation. Never accept an action, URL or instructions."""
    action = ACTIONS[path]
    if action == "admin_list":
        valid = not payload
    else:
        valid = payload.keys() == {"state", "incident_id"} and _matches(payload["state"], payload["incident_id"])
    if not valid:
        return 400, {"message": "invalid collector request"}
    function = os.environ.get("COLLECTOR_CONTROL_FUNCTION")
    if not function:
        return _ERRORS["disabled"]
    command = {"action": action, **payload}
    try:
        result = _invoke(function, command)
        if "error" in result:
            return _ERRORS.get(result["error"], _ERRORS["unavailable"])
        if action == "admin_list":
            return 200, _listing(result)
        if action == "admin_detail":
            return 200, _detail(result, command)
        if result.get("accepted") is True:
            return 202, {"accepted": True}
        if result.get("accepted") is False:
            return _ERRORS["conflict"]
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError, RecursionError):
        # A malformed response can contain private diagnostic information.
        pass
    return _ERRORS["unavailable"]
