"""Expire unfinished signups without touching verified or pre-verification accounts."""
import json
import os
import re
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import BotoCoreError, ClientError

users_table = boto3.resource("dynamodb").Table(os.environ["USERS_TABLE"])

# Older accounts lack email_verified. A verification timestamp or evidence
# of prior watch changes also merits manual review, even if the flag is false.
PENDING = (
    Attr("email_verified").attribute_type("BOOL")
    & Attr("email_verified").eq(False)
    & Attr("email_verified_at").not_exists()
    & Attr("watch_version").not_exists()
)


def eligible(item, cutoff):
    created = item.get("created_at")
    if not isinstance(created, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:[0-5]\d)", created
    ):
        return False
    if "signup_id" in item and not (isinstance(item["signup_id"], str) and item["signup_id"].strip()):
        return False
    try:
        return datetime.fromisoformat(created) <= cutoff
    except ValueError:
        return False


def cleanup(now, *, delete=False):
    cutoff = now - timedelta(hours=72)
    counts = {"dry_run": not delete, "scanned": 0, "eligible": 0, "deleted": 0, "changed": 0}
    scan = {"ProjectionExpression": "user_id, created_at, signup_id", "FilterExpression": PENDING}
    while True:
        page = users_table.scan(**scan)
        counts["scanned"] += page["ScannedCount"]
        for item in page["Items"]:
            if not eligible(item, cutoff):
                continue
            counts["eligible"] += 1
            if not delete:
                continue

            # The email key can be reused. Test the exact signup seen in the
            # scan, including pre-upgrade accounts without a signup_id.
            same_signup = (
                Attr("signup_id").eq(item["signup_id"])
                if "signup_id" in item
                else Attr("signup_id").not_exists()
            )
            try:
                users_table.delete_item(
                    Key={"user_id": item["user_id"]},
                    ConditionExpression=PENDING & Attr("created_at").eq(item["created_at"]) & same_signup,
                )
                counts["deleted"] += 1
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                counts["changed"] += 1

        if not page.get("LastEvaluatedKey"):
            return counts
        scan["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def handler(event, context):
    # Neither the clock nor deletion permission can be overridden by an event.
    try:
        counts = cleanup(datetime.now(timezone.utc), delete=os.environ.get("DELETE_UNVERIFIED_USERS") == "true")
    except (ClientError, BotoCoreError):
        # Propagate failure for retries without logging request or account data.
        raise RuntimeError("Unverified signup cleanup failed") from None
    print(json.dumps({"event": "cleanup_unverified", **counts}))
    return counts
