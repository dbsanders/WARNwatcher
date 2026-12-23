"""Shared by the watch API and the notification Lambda."""
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone

from botocore.exceptions import ClientError

from ingest.filing_keys import APPROVED, company_key

SOURCE_LINKS = {
    "CA": "https://edd.ca.gov/warn",
    "NC": "https://www.commerce.nc.gov/data-tools-reports/labor-market-data-tools/workforce-warn-reports",
}


def alert_states():
    """Use the same approved state list for previews, watch edits and live matching."""
    configured = os.environ.get("ALERT_STATES")
    if configured is None:
        return frozenset(SOURCE_LINKS)
    return frozenset(configured.split(",")).intersection(APPROVED | SOURCE_LINKS.keys())


def notice_label(notice):
    """Use the filing's explicit type only. A worksite closure says nothing about other sites."""
    kind = notice.get("notice_type")
    if not kind and notice.get("state") == "CA" and notice.get("raw_row_json"):
        # Older CA records kept the combined type only in the normalized raw row.
        try:
            row = json.loads(notice["raw_row_json"])
        except (TypeError, ValueError):
            return None
        if isinstance(row, dict):
            kind = row.get("layoff/ closure") or row.get("layoff/closure") or row.get("layoff / closure")

    # CA combines type and duration. NC gives the duration in a separate column.
    text = " ".join(str(kind or "").casefold().split())
    match = re.fullmatch(r"(closure|site closure|layoff)(?: (permanent|temporary))?", text)
    if not match:
        return None
    event = "layoff" if match[1] == "layoff" else "site closure"
    duration = match[2] or str(notice.get("layoff_type") or "").strip().casefold()
    if duration in ("permanent", "temporary"):
        return f"{duration.capitalize()} {event}"
    return event.capitalize()


def watch_name(watch):
    if watch.get("company"):
        return watch["company"]
    patterns = watch.get("patterns") or [""]
    return re.sub(r"\\(.)", r"\1", patterns[0])


def matches(notice, watch, *, monitoring):
    state = notice.get("state")
    states = watch.get("states") or ["CA"]
    if state not in states and not (monitoring and "ALL" in states and state in alert_states()):
        return False
    if int(notice.get("employees_affected") or 0) < int(watch.get("min_employees") or 0):
        return False

    employer = str(notice.get("company") or "")

    def literal_matches(name):
        key = company_key(name)
        filed = company_key(employer)
        if not key or not filed:
            return False
        if key == filed:
            return True
        # Older CA watches could name part of an employer. Keep complete
        # words in those watches without matching locations or fragments.
        return (state == "CA" and watch.get("match_version") != 2
                and f" {key} " in f" {filed} ")

    if watch.get("company"):
        return literal_matches(watch["company"])

    # The old direct DynamoDB workflow also supported explicit regexes.
    for pattern in watch.get("patterns") or []:
        if not pattern:
            continue
        literal = re.sub(r"\\(.)", r"\1", pattern)
        if pattern == re.escape(literal):
            if literal_matches(literal):
                return True
            continue
        try:
            if re.search(pattern, employer, flags=re.IGNORECASE):
                return True
        except re.error:
            continue
    return False


def delivery_key(notice):
    revision = int(notice.get("revision") or 1)
    key = notice["notice_id"]
    return key if revision == 1 else f"{key}#r{revision}"


def claim(table, notice, user_id):
    """A conditional PutItem lease fits both existing IAM policies. Old rows stay final."""
    now = int(time.time())
    record = {
        "notice_id": delivery_key(notice), "user_id": user_id,
        "attempt_id": str(uuid.uuid4()), "lease_until": now + 150,
    }
    try:
        table.put_item(
            Item=record,
            ConditionExpression="attribute_not_exists(notice_id) OR lease_until <= :now",
            ExpressionAttributeValues={":now": now},
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        if "lease_until" in exc.response.get("Item", {}):
            raise RuntimeError("delivery still in progress") from None
        return None
    return record


def finish(table, claims, send):
    """Mark known success only after SES accepts. Make rejected sends retryable."""
    accepted = False
    try:
        send()
        accepted = True
    finally:
        for record in claims:
            item = {k: record[k] for k in ("notice_id", "user_id")}
            if accepted:
                item["sent_at"] = datetime.now(timezone.utc).isoformat()
            else:
                item["lease_until"] = 0
            table.put_item(
                Item=item,
                ConditionExpression="attempt_id = :attempt",
                ExpressionAttributeValues={":attempt": record["attempt_id"]},
            )
