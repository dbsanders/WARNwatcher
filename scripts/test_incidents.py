"""Exercise conditional incident tracking, budget limits and the credential-free simulator."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import boto3
from moto import mock_aws

from run_collection import ROOT
import diagnostics
from incidents import control, health, repair
from incidents.policy import Policy
from incidents.storage import BUDGET, DynamoJournal, MemoryJournal
import repair_formats

NOW = datetime(2026, 12, 22, 15, tzinfo=timezone.utc)
STATES = frozenset({"CA", "NC"})
ACTIVE = Policy(states=STATES, repair_states=STATES, notifications=True, repair=True, dry_run=False)


def migration(state):
    before = repair_formats.expected_schema(state)
    after = before.copy()
    old, new = (("company", "company legal name") if state == "CA"
                else ("warn notice: warn notice name", "employer legal name"))
    after[after.index(old)] = new
    return ({"schema": before, "stats": {"accepted": 7}, "evidence": "private/good"},
            {"schema": after, "category": "MISSING_REQUIRED_COLUMNS", "evidence": "private/failed"})


class Incidents(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        for code in STATES:
            (root / (code + ".json")).write_text('{"aliases":{}}')
        self.enterContext(patch.object(repair_formats, "FORMATS", root))
        self.journal = MemoryJournal()
        self.good, self.bad = migration("NC")

    def record(self, sample, now=NOW, policy=ACTIVE, state="NC", *, slot=None):
        return health.observe(self.journal, state, slot or now, sample, policy, now)

    def seed(self, state="NC", policy=ACTIVE):
        good, bad = migration(state)
        self.record(good, NOW-timedelta(days=1), policy, state)
        self.record(bad, NOW, policy, state)
        return self.journal.read(state)["incident"]

    def test_disabled_default_and_invalid_json_flags(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(Policy.environment(), Policy())
        for values in ({"max_attempts": 0}, {"minutes": 21}, {"minutes": 9}, {"repair": "false"},
                       {"dry_run": "false"}, {"notifications": 1}, {"thresholds": {"NC": {"failures": 0}}}):
            self.assertRaises(ValueError, Policy, **values)
        self.assertEqual("disabled", self.record(self.bad, policy=Policy()))
        self.assertEqual({}, self.journal.read("NC"))

    def test_excessive_runner_delay_fails_before_the_model_can_start(self):
        self.seed()
        request = repair.reserve(self.journal, "NC", ACTIVE, NOW)
        response = repair.bridge(self.journal, {**request, "action": "start", "run_id": "1"},
                                 ACTIVE, NOW + timedelta(minutes=12))
        self.assertFalse(response["authorized"])
        issue = self.journal.read("NC")["incident"]
        self.assertEqual("ESCALATED", issue["status"])
        self.assertEqual("WORKFLOW_DELAYED", issue["reason"])
        self.assertNotIn("REPAIR_IN_PROGRESS", {row["status"] for row in issue["transitions"]})

    def test_failure_thresholds_ignore_older_and_count_retries_once(self):
        for n in range(3):
            when = NOW + timedelta(days=n)
            for index in range(4):
                result = self.record({"category": "HTTP_5XX"}, when)
                self.assertEqual("duplicate" if index else "failed", result)
            rec = self.journal.read("NC")
            self.assertEqual(n+1, rec["failures"])
            self.assertEqual("incident" in rec, n == 2)
        self.assertEqual("ESCALATED", rec["incident"]["status"])
        self.assertIsNone(repair.reserve(self.journal, "NC", ACTIVE, when))
        self.assertEqual("duplicate", self.record(self.good, NOW))
        self.assertEqual("ok", self.record(self.good, when))
        self.assertEqual("duplicate", self.record(self.bad, when))
        record = self.journal.read("NC")
        self.assertEqual(0, record["failures"])
        self.assertEqual(1, record["recovered_incidents"])
        self.assertEqual("RECOVERED", self.journal.incident(rec["incident"]["incident_id"])["status"])
        self.record(self.bad, when + timedelta(days=1))
        self.assertNotEqual(rec["incident"]["incident_id"], self.journal.read("NC")["incident"]["incident_id"])
        self.assertEqual("RECOVERED", self.journal.incident(rec["incident"]["incident_id"])["status"])

    def test_manual_failure_never_counts_or_clears_existing_incident(self):
        health.observe(self.journal, "NC", None, self.bad, ACTIVE, NOW)
        self.assertFalse(self.journal.read("NC").get("failures"))
        self.record(self.bad, NOW)
        health.observe(self.journal, "NC", None, self.bad, ACTIVE, NOW)
        self.assertEqual(1, self.journal.read("NC")["failures"])

    def test_overrides_and_late_watchdog_fill_gaps(self):
        policy = replace(ACTIVE, thresholds={"default": {"failures": 5}, "NC": {"failures": 1, "grace_minutes": 15}})
        start = NOW - timedelta(minutes=10)
        self.assertEqual(0, health.missed(self.journal, "NC", policy, start))
        self.assertEqual(0, health.missed(self.journal, "NC", policy, NOW+timedelta(minutes=14)))
        self.assertEqual(1, health.missed(self.journal, "NC", policy, NOW+timedelta(minutes=15)))
        self.assertEqual(0, health.missed(self.journal, "NC", policy, NOW+timedelta(minutes=16)))
        row = self.journal.read("NC")
        self.assertNotIn("last_attempt", row)
        self.assertEqual("MISSED_COLLECTION", row["incident"]["failure_category"])
        self.record(self.good, NOW + timedelta(days=2), policy)
        row = self.journal.read("NC")
        self.assertEqual((2, 1, 0), (row["missed_total"], row["recovered_incidents"], row["failures"]))
        self.assertEqual("RECOVERED", row["incident"]["status"])

    def test_simultaneous_errors_and_sweeps_make_one_dispatch_and_opening_email(self):
        self.record(self.good, NOW - timedelta(days=1))
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda _: self.record(self.bad), range(32)))
            self.assertEqual(results.count("failed"), 1)
            sent, requests = [], []
            list(pool.map(lambda _: control.sweep(self.journal, "NC", ACTIVE, NOW,
                                                   send=lambda s,b: sent.append((s,b)), dispatch=requests.append),
                          range(16)))
        self.assertEqual((1, 1), (len(requests), len(sent)))
        self.assertEqual(1, self.journal._load(BUDGET)[1]["count"])
        self.assertNotIn("private/", str(requests))
        self.assertNotIn("private/", str(sent))
        self.assertNotIn("employer legal name", str(sent))
        self.assertNotIn("evidence", sent[0][1])
        self.assertLess(len(sent[0][0]), 100)
        self.assertEqual("REPAIR_REQUESTED", self.journal.read("NC")["incident"]["status"])

    def test_poll_budget_limits_per_state_per_incident_and_per_day(self):
        policy = replace(ACTIVE, concurrent=1, max_daily=2, max_attempts=1)
        for code in STATES:
            self.seed(code, policy)
        request = repair.reserve(self.journal, "CA", policy, NOW)
        self.assertIsNone(repair.reserve(self.journal, "NC", policy, NOW))
        repair.dispatch_failed(self.journal, request, policy, NOW)
        self.assertFalse(repair.can_retry(self.journal.read("CA")["incident"], policy, NOW+timedelta(hours=7)))
        second = repair.reserve(self.journal, "NC", policy, NOW)
        self.assertEqual("NC", second["state"])
        repair.dispatch_failed(self.journal, second, policy, NOW)
        self.record(self.good, NOW+timedelta(minutes=10))
        self.record(self.bad, NOW+timedelta(minutes=11))
        self.assertIsNone(repair.reserve(self.journal, "NC", policy, NOW+timedelta(hours=1)))
        self.assertTrue(repair.reserve(self.journal, "NC", policy, NOW+timedelta(days=1)))
        self.assertEqual(1, self.journal._load(BUDGET)[1]["count"])

    def test_no_unverified_rename_auth_or_access_issue_reaches_the_workflow(self):
        for category in diagnostics.CATEGORIES:
            if category in ("SCHEMA_CHANGED", "MISSING_REQUIRED_COLUMNS"):
                continue
            issue = {**self.bad, "state": "NC", "failure_category": category, "expected": self.good["schema"],
                     "observed": self.bad["schema"]}
            self.assertFalse(health.eligible(issue, ACTIVE), category)
        self.record({**self.bad, "schema": ["<opaque>"]})
        self.assertIsNone(repair.reserve(self.journal, "NC", ACTIVE, NOW))
        self.assertEqual("ESCALATED", self.journal.read("NC")["incident"]["status"])

    def test_same_slot_changed_diagnosis_revokes_pending_repair_without_new_count(self):
        issue = self.seed()
        request = repair.reserve(self.journal, "NC", ACTIVE, NOW)
        self.record({"category": "HTTP_403"}, NOW+timedelta(seconds=30), slot=NOW)
        response = repair.bridge(self.journal, {**request, "action": "start", "run_id": "9"}, ACTIVE, NOW)
        self.assertEqual({"authorized": False}, response)
        after = self.journal.read("NC")
        self.assertEqual((1, "HTTP_403", "ESCALATED"), (after["failures"], after["failure_category"],
                                                      after["incident"]["status"]))
        self.assertEqual(issue["incident_id"], after["incident"]["incident_id"])

    def test_manual_recovery_rejects_a_late_retry_of_a_failed_slot(self):
        first = self.seed()
        recovered = NOW + timedelta(seconds=25)
        self.assertEqual("ok", health.observe(self.journal, "NC", None, self.good, ACTIVE, recovered))
        self.assertEqual("duplicate", self.record(self.bad, NOW+timedelta(seconds=45), slot=NOW))
        result = self.journal.read("NC")
        self.assertEqual(first["incident_id"], result["incident"]["incident_id"])
        self.assertEqual("RECOVERED", result["incident"]["status"])
        self.assertEqual(0, result["failures"])
        self.assertIsNone(repair.reserve(self.journal, "NC", ACTIVE, recovered))

    def test_recovery_during_delivery_or_repair_and_expired_handles(self):
        self.seed()
        request = repair.reserve(self.journal, "NC", ACTIVE, NOW)
        call = {**request, "action": "start", "run_id": "8"}
        for change in ({"instructions": "hello"}, {"source_url": "https://example.invalid"},
                       {"incident_id": "WW-CA-20261222-001"}, {"state": []}, {"run_id": "1\nfoo=bar"},
                       {"evidence_id": "x"}, {"failure_category": "HTTP_403"}, {"action": "published"}):
            self.assertFalse(repair.bridge(self.journal, {**call, **change}, ACTIVE, NOW)["authorized"])
        response = repair.bridge(self.journal, call, ACTIVE, NOW)
        self.assertTrue(response["authorized"])
        self.assertEqual({"expected", "observed", "state"}, response["incident"].keys())
        self.assertFalse(repair.bridge(self.journal, call, ACTIVE, NOW)["authorized"])
        check = {**call, "action": "check"}
        self.assertFalse(repair.bridge(self.journal, {**check, "run_id": "7"}, ACTIVE, NOW)["authorized"])
        self.assertFalse(repair.bridge(self.journal, check, ACTIVE, NOW+timedelta(minutes=20))["authorized"])
        self.assertFalse(repair.bridge(self.journal, check, replace(ACTIVE, repair=False), NOW)["authorized"])
        self.assertTrue(repair.bridge(self.journal, check, ACTIVE, NOW)["authorized"])
        self.record(self.good, NOW+timedelta(minutes=1), slot=NOW)
        self.assertFalse(repair.bridge(self.journal, check, ACTIVE, NOW)["authorized"])
        self.assertFalse(repair.bridge(self.journal, {**call, "action": "published", "pr_number": "91"},
                                       ACTIVE, NOW)["authorized"])
        repair.expire(self.journal, "NC", ACTIVE, NOW+timedelta(minutes=2))
        self.assertFalse(self.journal._load(BUDGET)[1]["active"])

    def test_operator_suppression_resolution_and_dry_run(self):
        issue = self.seed()
        for action in ("acknowledge", "suppress"):
            self.assertTrue(repair.operator(self.journal, "NC", issue["incident_id"], action, ACTIVE, NOW))
        send, dispatch = Mock(), Mock()
        control.sweep(self.journal, "NC", ACTIVE, NOW, send=send, dispatch=dispatch)
        send.assert_not_called()
        dispatch.assert_not_called()
        for action in ("resume", "retry"):
            self.assertTrue(repair.operator(self.journal, "NC", issue["incident_id"], action, ACTIVE, NOW))
        result = control.sweep(self.journal, "NC", replace(ACTIVE, dry_run=True), NOW, dispatch=dispatch)
        self.assertEqual("simulated", result["dispatch"])
        dispatch.assert_not_called()
        self.assertTrue(repair.operator(self.journal, "NC", issue["incident_id"], "resolve", ACTIVE, NOW))
        self.assertEqual("OPERATOR_REVIEWED", self.journal.read("NC")["incident"]["resolution"])

    def test_failed_send_has_a_claim_deadline_and_retries_in_a_later_sweep(self):
        self.seed()
        send = Mock(side_effect=[RuntimeError("interrupted"), None])
        self.assertRaises(RuntimeError, control.deliver, self.journal, "NC", ACTIVE, NOW, send)
        self.assertEqual(0, control.deliver(self.journal, "NC", ACTIVE, NOW, send))
        self.assertEqual(1, control.deliver(self.journal, "NC", ACTIVE, NOW+timedelta(minutes=10), send))
        self.assertEqual(0, control.deliver(self.journal, "NC", ACTIVE, NOW+timedelta(minutes=11), send))

    def test_timeout_and_usage_metadata(self):
        issue = self.seed()
        request = repair.reserve(self.journal, "NC", ACTIVE, NOW)
        self.assertTrue(repair.expire(self.journal, "NC", ACTIVE, NOW+timedelta(minutes=20)))
        later = NOW + timedelta(hours=7)
        self.assertTrue(repair.operator(self.journal, "NC", issue["incident_id"], "retry", ACTIVE, later))
        again = repair.reserve(self.journal, "NC", ACTIVE, later)
        self.assertNotEqual(request, again)
        self.assertFalse(repair.bridge(self.journal, {**request, "run_id": "1", "action": "start"},
                                       ACTIVE, later)["authorized"])
        call = {**again, "run_id": "2"}
        self.assertTrue(repair.bridge(self.journal, {**call, "action": "start"}, ACTIVE, later)["authorized"])
        for usage in ({"output_tokens": -100}, {"prompt": "private"}, {"estimated_micro_usd": 0.1}):
            self.assertFalse(repair.bridge(self.journal, {**call, "action": "failed", "usage": usage},
                                           ACTIVE, later)["authorized"])
        usage = {"input_tokens": 8, "output_tokens": 4, "estimated_micro_usd": 3}
        self.assertTrue(repair.bridge(self.journal, {**call, "action": "failed", "usage": usage},
                                      ACTIVE, later)["authorized"])
        self.assertEqual(usage, self.journal.read("NC")["incident"]["attempts"][-1]["usage"])

    def test_investigation_report_is_limited_to_safe_reasons_and_numeric_usage(self):
        issue = self.seed()
        request = repair.reserve(self.journal, "NC", ACTIVE, NOW)
        call = {**request, "run_id": "8"}
        self.assertTrue(repair.bridge(self.journal, {**call, "action": "start"}, ACTIVE, NOW)["authorized"])
        usage = {"input_tokens": 100, "output_tokens": 12, "estimated_micro_usd": 29}
        result = {**call, "action": "failed", "usage": usage}
        for reason in ("secret", [], "REPAIR_REQUESTED"):
            self.assertFalse(repair.bridge(self.journal, {**result, "reason": reason}, ACTIVE, NOW)["authorized"])
        self.assertTrue(repair.bridge(self.journal, {**result, "reason": "AMBIGUOUS_CHANGE"}, ACTIVE, NOW)["authorized"])
        fields = {"action": "admin_detail", "state": "NC", "incident_id": issue["incident_id"]}
        detail = control.admin(self.journal, fields, ACTIVE, NOW)["incident"]
        self.assertEqual(7, detail["previous_accepted"])
        self.assertEqual("AMBIGUOUS_CHANGE", detail["reason"])
        self.assertEqual(usage, {k: detail[k] for k in usage})
        self.assertNotIn("private/", str(detail))
        preview = []
        control.deliver(self.journal, "NC", ACTIVE, NOW, lambda subject, msg: preview.append(msg))
        self.assertIn("AMBIGUOUS_CHANGE", preview[-1])
        self.assertIn("meaning and units", preview[-1])

    def test_real_conditional_dynamo_storage_and_reopened_process(self):
        self.enterContext(patch.dict(os.environ, {"AWS_EC2_METADATA_DISABLED": "true", "AWS_CONFIG_FILE": os.devnull,
                                                 "AWS_SHARED_CREDENTIALS_FILE": os.devnull}, clear=True))
        self.enterContext(mock_aws())
        self.enterContext(patch("botocore.httpsession.URLLib3Session.send", side_effect=AssertionError("offline")))
        db = boto3.resource("dynamodb", region_name="us-west-2")
        table = db.create_table(TableName="test-state", BillingMode="PAY_PER_REQUEST",
                                KeySchema=[{"AttributeName": "source_id", "KeyType": "HASH"}],
                                AttributeDefinitions=[{"AttributeName": "source_id", "AttributeType": "S"}])
        self.journal = DynamoJournal(table)
        issue = self.seed()
        self.journal = DynamoJournal(db.Table("test-state"))
        self.assertEqual(issue, self.journal.incident(issue["incident_id"]))
        request = repair.reserve(self.journal, "NC", ACTIVE, NOW)
        self.assertFalse(self.journal._commit({BUDGET: (0, {"count": 900})}))
        self.assertEqual(1, self.journal._load(BUDGET)[1]["count"])
        self.assertTrue(repair.dispatch_failed(self.journal, request, ACTIVE, NOW))
        self.assertEqual("ESCALATED", self.journal.incident(issue["incident_id"])["status"])

    def test_full_offline_simulation(self):
        proc = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/simulate_incidents.py"), "--json", "--emails"],
                              cwd=ROOT, check=True, capture_output=True, text=True, timeout=60)
        runs = {item["scenario"]: item for item in map(json.loads, proc.stdout.splitlines())}
        self.assertEqual(15, len(runs))
        self.assertEqual([1, 1, 0], [step["failed_slots"] for step in runs["duplicate"]["events"][1:]])
        self.assertEqual("ESCALATED", runs["failed-repair"]["transitions"][-1])
        self.assertEqual("RECOVERED", runs["early-recovery"]["transitions"][-1])
        self.assertNotIn("REPAIR_IN_PROGRESS", runs["early-recovery"]["transitions"])
        draft = runs["draft-repair"]
        self.assertEqual(["PR_CREATED", "AWAITING_REVIEW", "RECOVERED"], draft["transitions"][-3:])
        self.assertEqual(2, len(draft["proposed_files"]))
        self.assertEqual(4, len(draft["emails"]))
        self.assertEqual(10, runs["historical-decrease"]["events"][-1]["last_good_rows"])
        self.assertIn("historical_disappearance", runs["statistical-warning"]["events"][-1]["warnings"])
        for name in ("quiet", "annual-rollover", "temporary-503"):
            self.assertFalse(runs[name]["emails"])
            self.assertFalse(runs[name]["events"][-1]["category"])
        self.assertNotIn("private message omitted", proc.stdout)


if __name__ == "__main__":
    unittest.main()
