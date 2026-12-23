"""Regression and pilot behavior through real handlers against in-memory tables."""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from unittest.mock import patch

from local_aws import sandbox


def event(method, path, token, **body):
    return {
        "requestContext": {"http": {"method": method, "sourceIp": "192.0.2.1"}},
        "rawPath": path,
        "body": json.dumps(body),
        "pathParameters": {"watch_id": path.rsplit("/", 1)[-1]},
        "headers": {"Authorization": f"Bearer {token}"},
    }


def sns(*notices):
    return {"Records": [{"Sns": {"Message": json.dumps(n)}} for n in notices]}


CA = {
    "notice_id": "legacy-ca", "company": "Acme Logistics", "state": "CA",
    "city": "Los Angeles", "county": "Los Angeles", "employees_affected": 120,
    "notice_date": "2026-01-14", "effective_date": "2026-02-15",
}
IMPORT = {"import_watch": True, "state": "ALL", "min_employees": 0}


class HandlerTest(unittest.TestCase):
    monitoring = False

    def setUp(self):
        self.api, self.matcher, self.inbox = self.enterContext(sandbox(monitoring=self.monitoring))
        self.uid = "email#demo@example.invalid"
        self.api.users_table.put_item(Item={"user_id": self.uid, "email_verified": True})
        self.token = self.api.issue_token(self.uid, "demo@example.invalid")

    def call(self, method, path, *, token=None, **body):
        result = self.api.handler(event(method, path, token or self.token, **body), None)
        return result["statusCode"], json.loads(result["body"])

    def watch(self, company, **fields):
        status, body = self.call("POST", "/subscribe", company=company, **fields)
        self.assertEqual(201, status)
        return body


class LegacyTests(HandlerTest):
    def test_import_disabled_before_any_writes_or_history_email(self):
        self.api.notices_table.put_item(Item=CA)
        self.assertNotIn("company_limit", self.call("GET", "/subscriptions")[1])
        with patch.object(self.api.notices_table, "scan", side_effect=AssertionError("unexpected scan")):
            self.assertEqual(403, self.call("POST", "/subscribe", company=CA["company"], **IMPORT)[0])
        self.assertEqual([], self.api.user_watches(self.uid))
        self.assertEqual([], self.inbox.messages)

    def test_legacy_ca_type_is_read_without_exposing_or_rewriting_raw_row(self):
        record = {**CA, "raw_row_json": json.dumps({"layoff/ closure": "Closure Permanent", "other": "private"})}
        self.api.notices_table.put_item(Item=record)
        preview, = self.watch("Acme")["existing_matches"]
        self.assertEqual("Permanent site closure", preview["notice_label"])
        self.assertNotIn("raw_row_json", preview)
        self.assertNotIn("private", str(preview))
        self.assertIn("Type: Permanent site closure", self.inbox.messages[0]["body"])
        self.assertEqual(record, self.api.notices_table.scan()["Items"][0])

    def test_closure_labels_require_an_explicit_type(self):
        cases = [
            ({"notice_type": "Closure Temporary"}, "Temporary site closure"),
            ({"state": "NC", "notice_type": "Closure", "layoff_type": "Temporary"}, "Temporary site closure"),
            ({"notice_type": "closure", "layoff_type": "Unknown"}, "Site closure"),
            ({"notice_type": "Layoff Permanent"}, "Permanent layoff"),
            ({"notice_type": "Layoff"}, "Layoff"),
            ({"notice_type": "Layoff / Closure"}, None),
            ({"company": "Closure Inc.", "layoff_type": "Permanent"}, None),
            ({"raw_row_json": "bad JSON"}, None),
        ]
        for fields, expected in cases:
            with self.subTest(fields=fields):
                notice = {**CA, **fields}
                self.assertEqual(expected, self.api.format_notice(notice)["notice_label"])
                subject, body = self.matcher.alert(notice, [{"company": "Acme"}])
                self.assertIn(f" · {expected or 'New filing'} · ", subject)
                if expected:
                    self.assertIn("Type: " + expected, body)

    def test_correction_and_withdrawal_take_precedence_over_closure_subject(self):
        notice = {**CA, "notice_type": "Closure Permanent", "revision": 2}
        for status, title in (("filed", "Correction (revision 2)"), ("withdrawn", "Withdrawal")):
            subject, body = self.matcher.alert({**notice, "status": status}, [{"company": "Acme"}])
            self.assertIn(" · " + title + " · ", subject)
            self.assertIn("Type: Permanent site closure", body)

    def test_ca_default_existing_preview_and_sent_history(self):
        for state in ("NC", "CA"):
            self.api.notices_table.put_item(Item={**CA, "state": state, "notice_id": state})
        with patch.object(self.inbox, "send_email", wraps=self.inbox.send_email) as send:
            result = self.watch("Acme", min_employees=120)
            self.assertEqual("alerts@example.invalid", send.call_args.kwargs["Source"])
        self.assertEqual(1, result["existing_match_count"])
        self.assertEqual("CA", result["existing_matches"][0]["notice_id"])
        self.assertTrue(result["immediate_email_sent"])
        self.assertEqual(1, len(self.inbox.messages))
        self.matcher.handler(sns({**CA, "notice_id": "CA"}), None)
        self.assertEqual(1, len(self.inbox.messages))

    def test_older_ca_phrase_survives_rollout_without_matching_a_location(self):
        self.watch("Acme")
        self.watch("Los Angeles")
        self.watch("AC")
        self.matcher.MONITORING_ENABLED = True
        self.matcher.handler(sns(CA), None)
        message, = self.inbox.messages
        self.assertIn("Matched watch: Acme\n", message["body"])
        self.assertEqual(0, self.matcher.handler(sns({**CA, "state": "NC", "notice_id": "other"}), None)["sent_count"])

    def test_watch_lifecycle_and_ownership(self):
        watch = self.watch("Acme Logistics")
        path = "/subscriptions/" + watch["watch_id"]
        other = self.api.issue_token("other", "other@example.invalid")
        self.assertEqual(404, self.call("PUT", path, token=other, company="Unrelated")[0])
        self.assertEqual(404, self.call("DELETE", path, token=other)[0])
        self.assertEqual(401, self.call("GET", "/subscriptions", token="bad")[0])
        self.assertEqual(200, self.call("PUT", path, is_enabled=False)[0])
        sub, = self.call("GET", "/subscriptions")[1]["subscriptions"]
        self.assertFalse(sub["is_enabled"])
        self.assertEqual("CA", sub["state"])
        self.assertEqual(0, self.matcher.handler(sns(CA), None)["sent_count"])
        self.assertEqual(200, self.call("DELETE", path)[0])
        self.assertEqual([], self.call("GET", "/subscriptions")[1]["subscriptions"])

    def test_duplicate_events_and_overlapping_watches(self):
        self.watch("Acme")
        self.watch("Acme Logistics")
        self.assertEqual(1, self.matcher.handler(sns(CA, CA), None)["sent_count"])
        self.assertEqual(0, self.matcher.handler(sns(CA), None)["sent_count"])
        self.assertEqual(1, len(self.inbox.messages))


class PilotTests(HandlerTest):
    monitoring = True

    def test_watch_editor_and_preview_follow_the_fourteen_approved_states(self):
        states = "CA,DE,GA,ID,IN,KS,ME,NE,NY,OR,SC,SD,UT,VT"
        with patch.dict("os.environ", ALERT_STATES=states, NEW_FILINGS_FROM="2026-12-22"):
            self.api.notices_table.put_item(Item={**CA, "state": "NY", "notice_id": "NY-filing-42",
                                                  "s3_object_key": "private/snapshot"})
            watch = self.watch(CA["company"], state="ALL")
            self.assertEqual(1, watch["existing_match_count"])
            self.assertNotIn("s3_object_key", watch["existing_matches"][0])
            path = "/subscriptions/" + watch["watch_id"]
            for code in states.split(","):
                with self.subTest(state=code):
                    self.assertEqual(200, self.call("PUT", path, state=code)[0])
            self.assertEqual(400, self.call("PUT", path, state="CT")[0])
            self.assertEqual([], self.inbox.messages)

    def test_verification_resend_and_reset_use_account_sender(self):
        email = "signup@example.invalid"
        with patch.object(self.inbox, "send_email", wraps=self.inbox.send_email) as send:
            self.assertEqual(201, self.call("POST", "/signup", email=email, password="demo-password")[0])
            self.api.users_table.update_item(
                Key={"user_id": "email#" + email}, UpdateExpression="SET verification_sent_at = :old",
                ExpressionAttributeValues={":old": 0},
            )
            self.assertEqual(200, self.call("POST", "/resend-verification", email=email)[0])
            self.assertEqual(200, self.call("POST", "/forgot-password", email=email)[0])
            self.assertEqual(["reset@example.invalid"] * 3,
                             [call.kwargs["Source"] for call in send.call_args_list])

    def test_alert_state_rollout_restricts_new_watches_imports_and_edits(self):
        old = self.watch("Previous", state="NC")
        old_path = "/subscriptions/" + old["watch_id"]
        with patch.dict("os.environ", ALERT_STATES="CA"):
            self.assertEqual(400, self.call("POST", "/subscribe", company="Unsupported", state="nc")[0])
            self.assertEqual(400, self.call("POST", "/subscribe", company="Unsupported",
                                             state="NC", min_employees=0, import_watch=True)[0])
            current = self.watch("New", state="CA")
            path = "/subscriptions/" + current["watch_id"]
            self.assertEqual(400, self.call("PUT", path, state="NC")[0])
            self.assertEqual(200, self.call("PUT", path, state="ALL")[0])
            self.assertEqual(200, self.call("PUT", old_path, is_enabled=False)[0])
            self.assertEqual(200, self.call("PUT", old_path, min_employees=100, state="NC")[0])
            self.watch("Imported", **IMPORT)
            saved = {watch["company"]: watch["states"] for watch in self.api.user_watches(self.uid)}
            self.assertEqual({"Previous": ["NC"], "New": ["ALL"], "Imported": ["ALL"]}, saved)
            self.assertEqual([], self.inbox.messages)

    def test_all_states_preview_excludes_disabled_sources_until_enabled(self):
        self.api.notices_table.put_item(Item=CA)
        self.api.notices_table.put_item(Item={**CA, "notice_id": "NC-1", "state": "NC", "notice_date": "2026-03-20"})
        with patch.dict("os.environ", ALERT_STATES="CA"):
            result = self.watch(CA["company"], state="ALL")
            self.assertEqual(1, result["existing_match_count"])
            self.assertEqual("CA", result["existing_matches"][0]["state"])
        with patch.dict("os.environ", ALERT_STATES="CA,NC"):
            result = self.watch(CA["company"], state="ALL")
            self.assertEqual(2, result["existing_match_count"])
            self.assertEqual("NC", result["existing_matches"][0]["state"])
        self.assertEqual([], self.inbox.messages)

    def test_regular_and_imported_watches_notify_only_the_account_email(self):
        # Client-supplied addresses cannot redirect alerts or add recipients.
        overrides = {"email": "other@example.invalid", "recipients": ["extra@example.invalid"]}
        first = self.watch(CA["company"], **overrides)
        self.watch("Northwind", **IMPORT, **overrides)
        code, _ = self.call("PUT", "/subscriptions/" + first["watch_id"], min_employees=1, **overrides)
        self.assertEqual(200, code)
        layoff = {**CA, "notice_type": "Layoff"}
        closure = {**CA, "company": "Northwind", "notice_id": "another", "notice_type": "Closure"}
        with patch.object(self.inbox, "send_email", wraps=self.inbox.send_email) as send:
            self.assertEqual(2, self.matcher.handler(sns(layoff, closure, layoff), None)["sent_count"])
            self.assertEqual(["alerts@example.invalid"] * 2,
                             [call.kwargs["Source"] for call in send.call_args_list])
            self.assertEqual([call.kwargs["Destination"] for call in send.call_args_list],
                             [{"ToAddresses": ["demo@example.invalid"]}] * 2)

    def test_import_validates_opt_in_and_auth_before_creating_a_watch(self):
        payload = {**IMPORT, "company": CA["company"]}
        for token in ("bad", self.api.issue_token("missing", "missing@example.invalid")):
            self.assertEqual(401, self.call("GET", "/subscriptions", token=token)[0])
            self.assertEqual(401, self.call("POST", "/subscribe", token=token, **payload)[0])
        for invalid in (
            {"import_watch": "true"}, {"import_watch": False}, {"import_watch": 1}, {"state": "NC"},
            {"min_employees": 1}, {"min_employees": False}, {"company": "..."}, {"company": ["A", "B"]},
            {"company": "A\nB"}, {"company": "x" * 201},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(400, self.call("POST", "/subscribe", **{**payload, **invalid})[0])
        self.assertEqual([], self.api.user_watches(self.uid))

    def test_import_skips_history_but_can_match_new_filings(self):
        self.api.notices_table.put_item(Item=CA)
        with patch.object(self.api.notices_table, "scan", side_effect=AssertionError("unexpected scan")):
            result = self.watch(CA["company"], **IMPORT)
        self.assertFalse(result["immediate_email_sent"])
        self.assertEqual([], self.inbox.messages)
        self.assertEqual(0, self.api.notifications_table.scan()["Count"])
        watch, = self.api.user_watches(self.uid)
        self.assertEqual(result["watch_id"], watch["watch_id"])
        self.assertEqual(["ALL"], watch["states"])
        self.assertEqual(1, self.matcher.handler(sns({**CA, "notice_id": "new", "state": "NC"}), None)["sent_count"])

    def test_import_does_not_change_existing_watch_or_bypass_limits(self):
        first = self.watch("Lowe’s", state="NC", min_employees=50)
        self.assertEqual(200, self.call("PUT", "/subscriptions/" + first["watch_id"], is_enabled=False)[0])
        for i in range(4):
            self.watch(f"Company {i}", **IMPORT)
        before = self.call("GET", "/subscriptions")[1]
        self.assertEqual(5, before["company_limit"])
        status, body = self.call("POST", "/subscribe", company="Lowe's Companies, Inc.", **IMPORT)
        self.assertEqual(200, status)
        self.assertTrue(body["already_watched"])
        self.assertEqual(409, self.call("POST", "/subscribe", company="Sixth", pilot_enabled=True, **IMPORT)[0])
        self.assertEqual(before, self.call("GET", "/subscriptions")[1])
        self.api.users_table.update_item(Key={"user_id": self.uid}, UpdateExpression="SET pilot_enabled = :v",
                                         ExpressionAttributeValues={":v": True})
        self.assertEqual(100, self.call("GET", "/subscriptions")[1]["company_limit"])
        self.watch("Sixth", **IMPORT)

    def test_employer_only_and_single_sourced_preview(self):
        for index in range(3):
            self.api.notices_table.put_item(Item={
                **CA, "company": "ACME Logistics, Inc.", "notice_id": str(index),
                "notice_date": f"2026-01-0{index + 1}", "employees_affected": None,
            })
        self.assertEqual(0, self.watch("Los Angeles")["existing_match_count"])
        self.assertEqual(0, self.watch("AC")["existing_match_count"])
        self.assertEqual(0, self.watch("Acme Logistics", min_employees=1)["existing_match_count"])
        result = self.watch("Acme-Logistics LLC", state="ALL")
        self.assertEqual(3, result["existing_match_count"])
        match, = result["existing_matches"]
        self.assertEqual("2", match["notice_id"])
        self.assertEqual("https://edd.ca.gov/warn", match["source_url"])
        self.assertIsNone(match["employees_affected"])
        self.assertFalse(result["immediate_email_sent"])
        self.assertEqual([], self.inbox.messages)
        self.assertEqual(0, self.api.notifications_table.scan()["Count"])
        self.matcher.handler(sns({**CA, "employees_affected": None}), None)
        message, = self.inbox.messages
        self.assertIn("Employees affected: Unknown", message["body"])
        self.assertIn("Matched watch: Acme-Logistics LLC\n", message["body"])

    def test_ca_default_and_all_states_coverage(self):
        self.watch("Acme Logistics")
        nc = {**CA, "state": "NC", "notice_id": "NC-1"}
        self.assertEqual(0, self.matcher.handler(sns(nc), None)["sent_count"])
        self.watch("ACME Logistics", state="ALL")
        self.assertEqual(1, self.matcher.handler(sns(nc), None)["sent_count"])
        self.assertEqual(400, self.call("POST", "/subscribe", company="Acme", state="NY")[0])

    def test_distinct_company_cap_edit_pause_delete_and_pilot(self):
        first = self.watch("Lowe’s", state="CA")
        duplicate = self.watch("LOWE'S COMPANIES, INC.", state="NC")
        for i in range(4):
            self.watch(f"Employer {i}")
        rejected = self.call("POST", "/subscribe", company="Sixth", plan="pilot", pilot_enabled=True)
        self.assertEqual(409, rejected[0])
        path = "/subscriptions/" + duplicate["watch_id"]
        self.assertEqual(409, self.call("PUT", path, company="Sixth")[0])
        self.assertEqual(200, self.call("PUT", path, is_enabled=False)[0])
        self.assertEqual(409, self.call("PUT", path, company="Sixth")[0])
        self.assertEqual(200, self.call("DELETE", "/subscriptions/" + first["watch_id"])[0])
        self.assertEqual(200, self.call("PUT", path, company="Sixth")[0])
        self.api.users_table.update_item(Key={"user_id": self.uid}, UpdateExpression="SET pilot_enabled = :v",
                                         ExpressionAttributeValues={":v": True})
        self.watch("Extra company")

    def test_grandfathered_watches_and_ownership(self):
        self.api.MONITORING_ENABLED = False
        ids = [self.watch(f"Old {i}")["watch_id"] for i in range(7)]
        self.api.MONITORING_ENABLED = True
        path = "/subscriptions/" + ids[0]
        other = self.api.issue_token("other", "other@example.invalid")
        self.api.users_table.put_item(Item={"user_id": "other"})
        self.assertEqual(404, self.call("PUT", path, token=other, company="Other")[0])
        self.assertEqual(404, self.call("DELETE", path, token=other)[0])
        self.assertEqual(200, self.call("PUT", path, is_enabled=False, state="ALL")[0])
        self.assertEqual(7, len(self.call("GET", "/subscriptions")[1]["subscriptions"]))
        self.assertEqual(409, self.call("POST", "/subscribe", company="Eighth")[0])
        self.assertEqual(200, self.call("DELETE", path)[0])

    def concurrent_changes(self, left, right, **fields):
        client = self.api.dynamodb.meta.client
        write = client.transact_write_items
        barrier, lock = Barrier(2), Lock()

        def transact(**kwargs):
            # Force both snapshots to see the same version. Moto needs serialization at
            # the simulated DynamoDB transaction boundary, unlike AWS.
            barrier.wait(timeout=5)
            with lock:
                return write(**kwargs)

        with patch.object(client, "transact_write_items", side_effect=transact), ThreadPoolExecutor(2) as pool:
            return list(pool.map(lambda args: self.call(args[0], args[1], company=args[2], **fields)[0], [left, right]))

    def test_two_simultaneous_imports_create_one_watch(self):
        codes = self.concurrent_changes(("POST", "/subscribe", "Lowe’s"),
                                        ("POST", "/subscribe", "Lowe's Companies, Inc."), **IMPORT)
        self.assertEqual([200, 201], sorted(codes))
        self.assertEqual(1, len(self.api.user_watches(self.uid)))

    def race_for_last_slot(self, left, right):
        codes = self.concurrent_changes(left, right)
        self.assertIn(409, codes)
        self.assertEqual(1, sum(code in (200, 201) for code in codes))
        self.assertEqual(5, len({w["company"] for w in self.api.user_watches(self.uid)}))

    def test_concurrent_last_slot_rechecks_after_version_conflict(self):
        for i in range(4):
            self.watch(f"Company {i}")
        self.race_for_last_slot(("POST", "/subscribe", "A"), ("POST", "/subscribe", "B"))

    def test_edit_and_create_compete_for_the_same_slot(self):
        for i in range(4):
            self.watch(f"Company {i}")
        duplicate = self.watch("Company 0", state="NC")
        self.race_for_last_slot(("POST", "/subscribe", "A"),
                                ("PUT", "/subscriptions/" + duplicate["watch_id"], "B"))

    def test_failed_delivery_retries_success_is_final_and_private(self):
        self.watch("Acme Logistics")
        self.watch("Acme Logistics", state="ALL")
        with self.assertLogs(level="INFO") as logs:
            with patch.object(self.inbox, "send_email", side_effect=RuntimeError("sensitive@example.invalid")):
                with self.assertRaisesRegex(RuntimeError, "need retry"):
                    self.matcher.handler(sns(CA), None)
            self.assertEqual(1, self.matcher.handler(sns(CA, CA), None)["sent_count"])
        self.assertNotIn("example.invalid", str(logs.output))
        self.assertNotIn("Acme", str(logs.output))
        self.assertEqual(1, len(self.inbox.messages))
        self.assertEqual(0, self.matcher.handler(sns(CA), None)["sent_count"])

    def test_one_recipient_failure_does_not_repeat_another_success(self):
        self.watch("Acme Logistics")
        self.api.watchlists_table.put_item(Item={
            "user_id": "other", "email": "second@example.invalid", "watch_id": "other-watch",
            "company": "Acme Logistics", "states": ["CA"],
        })
        with patch.object(self.matcher, "send_ses_email", side_effect=[RuntimeError("unavailable"), None]) as send:
            with self.assertRaises(RuntimeError):
                self.matcher.handler(sns(CA), None)
            self.assertEqual(2, send.call_count)
            failed_recipient = send.call_args_list[0].args[0]
        with patch.object(self.matcher, "send_ses_email") as retry:
            self.assertEqual(1, self.matcher.handler(sns(CA), None)["sent_count"])
            self.assertEqual(failed_recipient, retry.call_args.args[0])

    def test_legacy_sent_entry_and_expired_claim(self):
        self.watch("Acme Logistics")
        key = {"user_id": self.uid, "notice_id": CA["notice_id"]}
        self.api.notifications_table.put_item(Item={**key, "sent_at": "2025-01-01"})
        self.assertEqual(0, self.matcher.handler(sns(CA), None)["sent_count"])
        self.api.notifications_table.put_item(Item={**key, "notice_id": "expired", "lease_until": 1})
        self.assertEqual(1, self.matcher.handler(sns({**CA, "notice_id": "expired"}), None)["sent_count"])

    def test_withdrawal_and_replay(self):
        self.watch("Acme Logistics")
        withdrawal = {**CA, "revision": 2, "status": "withdrawn",
                      "changed_fields": {"status": {"before": "filed", "after": "withdrawn"}}}
        self.matcher.handler(sns({**CA, "replay": True}, {**CA, "dry_run": True}, withdrawal), None)
        message, = self.inbox.messages
        self.assertIn("Withdrawal", message["subject"])
        self.assertIn("filed → withdrawn", message["body"])


if __name__ == "__main__":
    unittest.main()
