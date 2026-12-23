"""Three IAM-isolated handlers using a single ZIP. No subscriber or source-document access."""

from datetime import datetime, timezone
import json
import os

import boto3
import requests

from incidents.control import admin, sweep
from incidents.policy import Policy
from incidents.repair import bridge, reserve
from incidents.storage import DynamoJournal
from github_dispatch import dispatch


def _journal():
    return DynamoJournal(boto3.resource("dynamodb").Table(os.environ["SOURCE_STATE_TABLE"]))


def _send(subject, body):
    boto3.client("sns").publish(TopicArn=os.environ["COLLECTOR_TOPIC_ARN"], Subject=subject, Message=body)


def _dispatch(inputs):
    secret = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["DISPATCH_SECRET_ARN"])
    with requests.Session() as session:
        dispatch(inputs, secret=json.loads(secret["SecretString"]), session=session)


def monitor_handler(event, context):
    if (isinstance(event, dict) and set(event) == {"task", "incident_id", "state"}
            and event["task"] == "prepare" and isinstance(event["state"], str)
            and isinstance(event["incident_id"], str) and event["incident_id"]):
        # IAM-only manual dispatch. Charge the same reservation as the clock.
        policy = Policy.environment()
        if policy.dry_run or not policy.enabled(event["state"]):
            return {"error": "disabled"}
        request = reserve(_journal(), event["state"], policy, datetime.now(timezone.utc),
                          identifier=event["incident_id"])
        return {"inputs": request} if request else {"error": "conflict"}
    if event != {"task": "monitor"}:
        raise ValueError("Unknown monitoring task")
    policy = Policy.environment()
    journal = _journal()
    failures = []
    for state in sorted(policy.states):
        try:
            sweep(journal, state, policy, datetime.now(timezone.utc), send=_send, dispatch=_dispatch)
        except Exception:
            # One unauthorized or unavailable service cannot starve another state.
            failures.append(state)
    report = {"event": "collector_monitor", "errors": len(failures), "states": len(policy.states)}
    print(json.dumps(report))
    if failures:
        raise RuntimeError("Collector monitoring requires attention")
    return report


def admin_handler(event, context):
    try:
        return admin(_journal(), event, Policy.environment(), datetime.now(timezone.utc))
    except Exception:
        return {"error": "unavailable"}


def bridge_handler(event, context):
    # A workflow cannot choose which function is invoked, run a sweep, fetch
    # S3 objects, request a retry, or submit a manual diagnostic payload.
    try:
        return bridge(_journal(), event, Policy.environment(), datetime.now(timezone.utc))
    except Exception:
        return {"authorized": False}
