"""In-memory DynamoDB tests for the unverified signup cleanup job."""
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from botocore.exceptions import ClientError

from local_aws import load_handler, sandbox

NOW = datetime(2026, 12, 22, 15, tzinfo=timezone.utc)
CUTOFF = NOW - timedelta(hours=72)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(sandbox())
        self.job = load_handler("cleanup_unverified")
        self.users = self.job.users_table

    def put(self, name, **attrs):
        user = {
            "user_id": f"email#{name}@example.invalid",
            "email_verified": False,
            "created_at": CUTOFF.isoformat(),
            **attrs,
        }
        self.users.put_item(Item=user)
        return {"user_id": user["user_id"]}

    def test_dry_run_default_ignores_event_and_only_logs_counts(self):
        key = self.put("pending", created_at="2020-01-01T00:00:00Z", signup_id="private-id")
        log = io.StringIO()
        with redirect_stdout(log), patch.object(self.users, "delete_item") as delete:
            result = self.job.handler({"dry_run": False, "delete": True}, None)
        delete.assert_not_called()
        self.assertEqual(result, {"dry_run": True, "scanned": 1, "eligible": 1, "deleted": 0, "changed": 0})
        self.assertEqual(json.loads(log.getvalue()), {"event": "cleanup_unverified", **result})
        with patch.dict(os.environ, {"DELETE_UNVERIFIED_USERS": "true"}), redirect_stdout(io.StringIO()):
            self.assertEqual(1, self.job.handler({}, None)["deleted"])
        self.assertNotIn("Item", self.users.get_item(Key=key))

    def test_exactly_three_days_from_signup_regardless_of_resend_and_idempotent(self):
        self.put("exact", signup_id="a", verification_sent_at=int(NOW.timestamp()))
        self.put("older", created_at="2026-12-19T06:59:59-08:00")
        self.put("recent", created_at=(CUTOFF + timedelta(microseconds=1)).isoformat())
        self.put("future", created_at=(NOW + timedelta(hours=1)).isoformat())
        self.assertEqual(2, self.job.cleanup(NOW, delete=True)["deleted"])
        self.assertEqual(0, self.job.cleanup(NOW, delete=True)["eligible"])
        self.assertEqual(
            {row["user_id"] for row in self.users.scan()["Items"]},
            {"email#recent@example.invalid", "email#future@example.invalid"},
        )

    def test_protect_verified_legacy_malformed_and_inconsistent_accounts(self):
        self.users.put_item(Item={"user_id": "legacy", "created_at": CUTOFF.isoformat()})
        self.users.put_item(Item={"user_id": "missing-date", "email_verified": False})
        for i, flag in enumerate((True, 0, "false", None)):
            self.put(f"flag-{i}", email_verified=flag)
        for i, date in enumerate(("2018-02-30T00:00:00Z", "2018-01-01", "2018-01-01T00:00:00", 0, None)):
            self.put(f"date-{i}", created_at=date)
        self.put("bad-id", signup_id="")
        self.put("conflicting", email_verified_at=NOW.isoformat())
        self.put("watched", watch_version=1)
        self.assertEqual(0, self.job.cleanup(NOW, delete=True)["eligible"])

    def test_paginate_past_filtered_pages(self):
        self.put("a", email_verified=True)
        self.put("b")
        self.put("c")
        scan = self.users.scan
        with patch.object(self.users, "scan", side_effect=lambda **kw: scan(Limit=1, **kw)):
            counts = self.job.cleanup(NOW, delete=True)
        self.assertEqual(3, counts["scanned"])
        self.assertEqual(2, counts["deleted"])

    def test_verify_or_replace_between_scan_and_delete(self):
        delete = self.users.delete_item
        for changes in (
            {"email_verified": True},
            {"created_at": NOW.isoformat()},
            {"signup_id": "replacement"},
        ):
            with self.subTest(changes=changes):
                key = self.put("race", signup_id="original")

                def raced_delete(**kwargs):
                    self.put("race", **{"signup_id": "original", **changes})
                    return delete(**kwargs)

                with patch.object(self.users, "delete_item", side_effect=raced_delete):
                    counts = self.job.cleanup(NOW, delete=True)
                self.assertEqual(1, counts["changed"])
                self.assertEqual(0, counts["deleted"])
                self.assertIn("Item", self.users.get_item(Key=key))

    def test_retryable_errors_propagate_without_sensitive_details(self):
        self.put("pending", created_at="2020-01-01T00:00:00Z")
        failure = ClientError({"Error": {"Code": "InternalServerError", "Message": "sensitive"}}, "DeleteItem")
        with patch.dict(os.environ, {"DELETE_UNVERIFIED_USERS": "true"}), \
                patch.object(self.users, "delete_item", side_effect=failure):
            with self.assertRaisesRegex(RuntimeError, "^Unverified signup cleanup failed$"):
                self.job.handler({}, None)


if __name__ == "__main__":
    unittest.main()
