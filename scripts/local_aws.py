"""In-process fake AWS for tests and the loopback-only demo. Never packaged."""
import importlib.util
import os
import secrets
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import boto3
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lambda"))
sys.path.insert(0, str(ROOT / "lambda" / "ingest"))

TABLES = {
    "watchlists": ["user_id", "watch_id"],
    "users": ["user_id"],
    "notices": ["notice_id"],
    "notifications": ["notice_id", "user_id"],
    "auth_rate_limits": ["limit_key"],
}


def load_handler(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "lambda" / name / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Inbox:
    def __init__(self):
        self.messages = []

    def send_email(self, *, Source, Destination, Message):
        self.messages.append({
            "subject": Message["Subject"]["Data"],
            "body": Message["Body"]["Text"]["Data"],
        })
        return {"MessageId": "local"}


@contextmanager
def sandbox(*, base_url="http://127.0.0.1:8765", monitoring=False):
    env = {
        **{f"{name.upper()}_TABLE": name for name in TABLES},
        "AWS_DEFAULT_REGION": "us-west-2",
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_CONFIG_FILE": os.devnull,
        "AUTH_TOKEN_SECRET": secrets.token_hex(32),
        "ALERT_SENDER_EMAIL": "alerts@example.invalid",
        "PASSWORD_RESET_FROM_EMAIL": "reset@example.invalid",
        "DEFAULT_ALERT_RECIPIENT_EMAIL": "fake@example.invalid",
        "WEB_APP_BASE_URL": base_url,
        "RAW_BUCKET_NAME": "local-raw",
        "WARN_CA_URL": "https://edd.ca.gov/warn",
        "SOURCE_STATE_TABLE": "source_state",
        "NEW_NOTICE_TOPIC_ARN": "unused",
        "MONITORING_ENABLED": "1" if monitoring else "0",
    }
    # Isolate credentials, endpoints and profiles. Any unmocked SDK request must fail locally.
    inbox = Inbox()
    with patch.dict(os.environ, env, clear=True), mock_aws(), patch(
        "botocore.httpsession.URLLib3Session.send", side_effect=AssertionError("network disabled")
    ), patch.object(boto3, "client", return_value=inbox):
        db = boto3.resource("dynamodb")
        for name, keys in TABLES.items():
            db.create_table(
                TableName=name,
                KeySchema=[{"AttributeName": k, "KeyType": t} for k, t in zip(keys, ["HASH", "RANGE"])],
                AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k in keys],
                BillingMode="PAY_PER_REQUEST",
            )
        yield load_handler("watchlist_api"), load_handler("match_notify"), inbox
