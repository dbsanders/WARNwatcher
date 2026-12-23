"""Offline contract from authenticated dashboard requests through the incident journal."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from local_aws import sandbox
from test_admin import ADMIN, DIGEST, OTHER
from incidents import control, health, repair
from incidents.policy import Policy
from incidents.storage import MemoryJournal
import repair_formats


LIST = "/admin/collectors"
DETAIL = LIST + "/detail"
RETRY = LIST + "/retry"
KEY = {"state": "NC", "incident_id": "WW-NC-20261222-001"}
PRIVATE = "private-fixture.invalid"


class CollectorContract(unittest.TestCase):
    def setUp(self):
        self.network = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("No network")))
        self.api, _, self.inbox = self.enterContext(sandbox(monitoring=True))
        os.environ.update(ADMIN_EMAIL_SHA256=DIGEST, COLLECTOR_CONTROL_FUNCTION="local-control")
        self.token = self.signup(ADMIN)
        self.now = datetime(2026, 12, 22, 15, tzinfo=timezone.utc)
        self.journal = MemoryJournal()
        self.policy = Policy(states=frozenset({"CA", "NC"}), repair_states=frozenset({"NC"}),
                             repair=True, dry_run=False)
        self.invoke = self.enterContext(patch.object(self.api.collector_admin, "_invoke", side_effect=self.control))

        # Reproduce the pre-repair configuration even if this exact alias ships later.
        directory = Path(self.enterContext(TemporaryDirectory()))
        (directory / "NC.json").write_text('{"aliases": {}}')
        self.enterContext(patch.object(repair_formats, "FORMATS", directory))
        prior = self.now - timedelta(days=1)
        self.good = {"schema": repair_formats.expected_schema("NC"), "stats": {"accepted": 63},
                     "evidence": "diagnostics/" + PRIVATE + "/good.json"}
        self.assertEqual("ok", health.observe(self.journal, "NC", prior, self.good, self.policy, prior))
        changed = self.good["schema"].copy()
        changed[changed.index("warn notice: warn notice name")] = "employer legal name"
        self.failure = {"category": "MISSING_REQUIRED_COLUMNS", "schema": changed, "stats": {"accepted": 0},
                        "evidence": "diagnostics/" + PRIVATE + "/failed.json"}
        self.assertEqual("failed", self.observe(self.failure))

    def tearDown(self):
        self.network.assert_not_called()
        self.assertEqual([], self.inbox.messages)

    def signup(self, email, verified=True):
        key = "email#" + email
        self.api.users_table.put_item(Item={"user_id": key, "email": email, "email_verified": verified})
        return self.api.issue_token(key, email)

    def observe(self, sample):
        return health.observe(self.journal, "NC", self.now, sample, self.policy, self.now)

    def control(self, function, event):
        self.assertEqual("local-control", function)
        self.assertNotIn("@", json.dumps(event))
        self.assertNotIn(self.token, json.dumps(event))
        result = control.admin(self.journal, event, self.policy, self.now)
        return json.loads(json.dumps(result))

    def call(self, path, expected=200, *, body=None, token=None):
        if body is None:
            body = {} if path == LIST else KEY
        result = self.api.handler({
            "requestContext": {"http": {"method": "POST"}}, "rawPath": path,
            "body": json.dumps(body), "headers": {"Authorization": "Bearer " + (token or self.token)},
        }, None)
        self.assertEqual(expected, result["statusCode"])
        self.assertEqual("private, no-store", result["headers"]["Cache-Control"])
        for marker in (PRIVATE, "employer legal name", "evidence", "observed", "signature", ADMIN):
            self.assertNotIn(marker, result["body"])
        return json.loads(result["body"])

    def test_last_good_counts_one_failure_per_slot_and_recovery(self):
        self.assertEqual("duplicate", self.observe(self.failure))
        health.observe(self.journal, "CA", self.now, {"stats": {"accepted": 0}}, self.policy, self.now)
        listing = self.call(LIST)
        self.assertEqual(0, listing["recovered_incidents"])
        ca, nc = listing["collectors"]
        self.assertEqual(("CA", "healthy", 0), (ca["state"], ca["status"], ca["records_accepted"]))
        self.assertEqual(("failed", 1, 63), (nc["status"], nc["failures"], nc["records_accepted"]))
        self.assertEqual(KEY["incident_id"], nc["incident_id"])
        self.assertEqual("MISSING_REQUIRED_COLUMNS", nc["failure_category"])
        self.assertEqual(("2026-12-21T15:00:00Z", "2026-12-22T15:00:00Z"), (nc["last_success"], nc["last_attempt"]))
        self.assertEqual("INVESTIGATING", self.call(DETAIL)["incident"]["status"])

        self.now += timedelta(days=1)
        self.assertEqual("ok", self.observe(self.good))
        listing = self.call(LIST)
        self.assertEqual(1, listing["recovered_incidents"])
        recovered = listing["collectors"][1]
        self.assertEqual(("healthy", 0, None), (recovered["status"], recovered["failures"], recovered["incident_id"]))
        self.assertEqual("2026-12-23T15:00:00Z", recovered["last_recovery"])
        item = self.call(DETAIL)["incident"]
        self.assertEqual("RECOVERED", item["status"])
        self.assertFalse(item["can_retry"])
        self.call(RETRY, 409)

    def test_failed_dispatch_cooldown_requeue_and_workflow_links(self):
        failed = Mock(side_effect=RuntimeError(PRIVATE))
        report = control.sweep(self.journal, "NC", self.policy, self.now, dispatch=failed)
        self.assertEqual("failed", report["dispatch"])
        failed.assert_called_once()
        self.now += timedelta(hours=6, seconds=-1)
        item = self.call(DETAIL)["incident"]
        self.assertEqual(("ESCALATED", 1, False), (item["status"], item["repair_attempts"], item["can_retry"]))
        self.call(RETRY, 409)
        self.now += timedelta(seconds=1)
        self.assertTrue(self.call(DETAIL)["incident"]["can_retry"])
        self.assertEqual({"accepted": True}, self.call(RETRY, 202))
        self.call(RETRY, 409)
        item = self.call(DETAIL)["incident"]
        self.assertEqual(("INVESTIGATING", 1, False), (item["status"], item["repair_attempts"], item["can_retry"]))

        # Only a separate scheduled sweep can reserve a second attempt.
        dispatch = Mock()
        control.sweep(self.journal, "NC", self.policy, self.now, dispatch=dispatch)
        dispatch.assert_called_once()
        self.assertEqual("REPAIR_REQUESTED", self.call(LIST)["collectors"][1]["repair_status"])
        claim = {**dispatch.call_args.args[0], "run_id": "17"}
        for update in ({"action": "start"}, {"action": "published", "pr_number": "8"}):
            receipt = repair.bridge(self.journal, {**claim, **update}, self.policy, self.now)
            self.assertTrue(receipt["authorized"])
        item = self.call(DETAIL)["incident"]
        self.assertEqual("https://github.com/dbsanders/WARNwatcher/actions/runs/17", item["workflow_url"])
        self.assertEqual("https://github.com/dbsanders/WARNwatcher/pull/8", item["pr_url"])
        self.assertEqual("AWAITING_REVIEW", self.call(LIST)["collectors"][1]["repair_status"])
        self.assertFalse(item["can_retry"])
        self.call(RETRY, 409)

    def test_denial_stops_at_api_and_policy_filters_control_access(self):
        other = self.signup(OTHER)
        for path in (LIST, DETAIL, RETRY):
            self.call(path, 403, token=other)
        self.call(RETRY, 400, body={**KEY, "action": "admin_resolve"})
        self.invoke.assert_not_called()
        self.policy = Policy(states=frozenset({"CA"}))
        self.assertEqual(["CA"], [r["state"] for r in self.call(LIST)["collectors"]])
        self.call(DETAIL, 404)
        self.call(RETRY, 404)
        self.policy = Policy()
        self.assertEqual("disabled", self.call(LIST, 503)["code"])
        self.invoke.reset_mock()
        self.signup(ADMIN, verified=False)
        self.call(RETRY, 403)
        self.invoke.assert_not_called()


if __name__ == "__main__":
    unittest.main()
