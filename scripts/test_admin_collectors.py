"""Collector administration with the real API, local accounts and mocked Lambda."""

from contextlib import redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

from botocore.exceptions import ClientError

from demo import Demo
from local_aws import sandbox
from test_admin import ADMIN, DIGEST, OTHER


LIST = "/admin/collectors"
DETAIL = LIST + "/detail"
RETRY = LIST + "/retry"
KEY = {"state": "CA", "incident_id": "WW-CA-20261222-001"}
REPO = "https://github.com/dbsanders/WARNwatcher"
PRIVATE = "private@example.invalid"
ROW = {
    **KEY, "failures": 3, "failure_category": "SCHEMA_CHANGED", "last_success": "2026-12-15T17:00:00Z",
    "status": "failed", "records_accepted": 0, "repair_status": "ESCALATED", "incident_status": "ESCALATED",
    "pr_url": f"{REPO}/pull/12", "last_attempt": "2026-12-22T09:15:00-08:00", "last_recovery": None,
}
DETAILS = {
    **KEY, "failures": 3, "failure_category": "SCHEMA_CHANGED", "status": "ESCALATED",
    "first_seen": "2026-12-20T17:15:00Z", "last_seen": "2026-12-22T17:15:00Z", "last_recovery": None,
    "workflow_url": f"{REPO}/actions/runs/123", "pr_url": None, "can_retry": True, "repair_attempts": 1,
}
METRICS = {
    "previous_accepted": 63, "parsed": 72, "accepted": 69, "rejected": 0,
    "input_tokens": 1750, "output_tokens": 125, "estimated_micro_usd": 14250,
}


class CollectorAdminTests(unittest.TestCase):
    def setUp(self):
        self.clients = self.enterContext(sandbox(monitoring=True))
        self.api, _, self.inbox = self.clients
        os.environ.update(ADMIN_EMAIL_SHA256=DIGEST, COLLECTOR_CONTROL_FUNCTION="control")
        self.admin = self.account(ADMIN)
        self.client = self.enterContext(patch.object(self.api.boto3, "client"))
        self.invoke = self.client.return_value.invoke
        self.enterContext(patch.object(self.api.users_table, "scan", side_effect=AssertionError("no scans")))

    def account(self, email, verified=True):
        uid = "email#" + email
        self.api.users_table.put_item(Item={"user_id": uid, "email": email, "email_verified": verified, "role": "admin"})
        return self.api.issue_token(uid, email)

    def respond(self, result):
        self.invoke.return_value = {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(result).encode())}

    def call(self, path, status=200, *, token=None, body=None, method="POST"):
        body = ({} if path == LIST else KEY) if body is None else body
        with redirect_stdout(io.StringIO()) as logs:
            result = self.api.handler({
                "requestContext": {"http": {"method": method}}, "rawPath": path, "body": json.dumps(body),
                "headers": {"Authorization": "Bearer " + (self.admin if token is None else token)},
            }, None)
        self.assertEqual(status, result["statusCode"])
        self.assertEqual("private, no-store", result["headers"]["Cache-Control"])
        self.assertNotIn(PRIVATE, result["body"] + logs.getvalue())
        self.assertEqual([], self.inbox.messages)
        return json.loads(result["body"])

    def test_every_route_rechecks_account_even_after_successful_authorization(self):
        self.respond({"collectors": [ROW], "recovered_incidents": 1})
        self.call(LIST)
        self.invoke.reset_mock()
        other = self.account(OTHER)
        uid = "email#" + ADMIN
        for path in (LIST, DETAIL, RETRY):
            self.call(path, 405, method="GET")
            self.call(path, 401, token="")
            self.call(path, 401, token=self.api.issue_password_reset_token(uid, ADMIN))
            self.call(path, 403, token=other)
            with patch.dict(os.environ, ADMIN_EMAIL_SHA256=""):
                self.call(path, 403)
            self.account(ADMIN, verified=False)
            self.call(path, 403)
            self.api.users_table.delete_item(Key={"user_id": uid})
            self.call(path, 401)
            self.account(ADMIN)
        self.invoke.assert_not_called()

    def test_no_unrestricted_payloads_or_dynamic_function_names(self):
        for path in (LIST, DETAIL, RETRY):
            for body in ([], {"action": "admin_retry"}, {**KEY, "force": True},
                         {**KEY, "function": PRIVATE}, {**KEY, "instructions": PRIVATE}):
                self.call(path, 400, body=body)
        for path in (DETAIL, RETRY):
            for body in ({}, {"state": "CA"}, {**KEY, "state": []}, {**KEY, "state": "TX"},
                         {**KEY, "incident_id": 12}, {**KEY, "incident_id": "WW-CA-20260230-001"},
                         {**KEY, "incident_id": KEY["incident_id"] + "\n"},
                         {"state": "ZZ", "incident_id": "WW-ZZ-20261222-001"}):
                self.call(path, 400, body=body)
        self.invoke.assert_not_called()

    def test_projects_only_safe_fields_and_fixed_commands(self):
        private_fields = {"evidence_url": PRIVATE, "email": PRIVATE, "error_details": PRIVATE, "raw": PRIVATE}
        self.respond({"collectors": [{**ROW, **private_fields}], "recovered_incidents": 5, **private_fields})
        expected = {**ROW, "last_attempt": "2026-12-22T17:15:00Z"}
        self.assertEqual({"collectors": [expected], "recovered_incidents": 5}, self.call(LIST))
        self.respond({"incident": {**DETAILS, **private_fields}})
        self.assertEqual({"incident": DETAILS}, self.call(DETAIL))
        self.respond({"accepted": True, **private_fields})
        self.assertEqual({"accepted": True}, self.call(RETRY, 202))
        self.assertEqual(3, self.invoke.call_count)
        for call in self.client.call_args_list:
            self.assertEqual(("lambda",), call.args)
            self.assertEqual(1, call.kwargs["config"].retries["total_max_attempts"])
        commands = [{"action": "admin_list"}, {"action": "admin_detail", **KEY}, {"action": "admin_retry", **KEY}]
        for call, command in zip(self.invoke.call_args_list, commands):
            self.assertEqual("control", call.kwargs["FunctionName"])
            self.assertEqual("RequestResponse", call.kwargs["InvocationType"])
            self.assertEqual(command, json.loads(call.kwargs["Payload"]))

    def test_does_not_relay_arbitrary_links_statuses_or_messages(self):
        for url in (f"{REPO}/pull/1?token={PRIVATE}", f"{REPO}/pull/1#details", "javascript:alert(1)",
                    "https://github.com/other/repo/pull/1", "https://github.com.example.invalid/pull/1"):
            self.respond({"incident": {**DETAILS, "pr_url": url, "workflow_url": url, "can_retry": "true",
                                        "failure_category": PRIVATE}})
            item = self.call(DETAIL)["incident"]
            self.assertIsNone(item["pr_url"])
            self.assertIsNone(item["workflow_url"])
            self.assertEqual("UNKNOWN", item["failure_category"])
            self.assertFalse(item["can_retry"])
        self.respond({"incident": {**DETAILS, "status": "RECOVERED"}})
        self.assertFalse(self.call(DETAIL)["incident"]["can_retry"])
        for invalid in ({"state": "TX"}, {"incident_id": "WW-CA-20261222-002"}, {"status": PRIVATE}):
            self.respond({"incident": {**DETAILS, **invalid}})
            self.call(DETAIL, 503)

    def test_incident_metrics_are_available_only_on_detail_and_queued_is_a_valid_status(self):
        queued = {**ROW, "repair_status": "INVESTIGATING", "incident_status": "INVESTIGATING"}
        self.respond({"collectors": [{**queued, **METRICS, "reason": "MANUAL_REVIEW"}], "recovered_incidents": 0})
        self.assertEqual([{**queued, "last_attempt": "2026-12-22T17:15:00Z"}], self.call(LIST)["collectors"])
        for reason in ("MANUAL_REVIEW", "FAILURE_CHANGED", "OPERATOR_SUPPRESSED", "DRY_RUN_COMPLETE", "INELIGIBLE",
                       "ATTEMPT_LIMIT", "DISABLED", "WORKFLOW_TIMEOUT", "WORKFLOW_DELAYED", "DISPATCH_FAILED",
                       "VALIDATION_OR_WORKFLOW_FAILED", "AMBIGUOUS_CHANGE", "REPRODUCTION_FAILED",
                       "VALIDATION_FAILED", "OUT_OF_SCOPE", "PROPOSAL_FAILED", "PUBLICATION_FAILED"):
            with self.subTest(reason=reason):
                details = {**DETAILS, **METRICS, "reason": reason}
                self.respond({"incident": {**details, "usage": {"prompt": PRIVATE}, "stats": {"history": PRIVATE}}})
                self.assertEqual(details, self.call(DETAIL)["incident"])

    def test_unavailable_unsafe_or_unrecognized_optional_details_are_omitted(self):
        for value in (None, False, -1, 1.5, 2**53, PRIVATE, [PRIVATE], {"text": PRIVATE}, "VALIDATION_FAILED\n"):
            with self.subTest(value=value):
                unsafe = dict.fromkeys(METRICS, value)
                self.respond({"incident": {**DETAILS, **unsafe, "reason": value, "parsed": 0}})
                self.assertEqual({**DETAILS, "parsed": 0}, self.call(DETAIL)["incident"])

    def test_disabled_transient_errors_and_ineligible_retry(self):
        with patch.dict(os.environ, COLLECTOR_CONTROL_FUNCTION=""):
            for path in (LIST, DETAIL, RETRY):
                self.assertEqual("disabled", self.call(path, 503)["code"])
        self.client.assert_not_called()
        for reason, status in (("not_found", 404), ("disabled", 503), ("conflict", 409), (PRIVATE, 503)):
            self.respond({"error": reason, "message": PRIVATE})
            self.call(RETRY, status)
        self.respond({"accepted": False})
        self.call(RETRY, 409)
        self.respond({"accepted": PRIVATE})
        self.call(RETRY, 503)
        self.invoke.return_value = {"StatusCode": 200, "FunctionError": PRIVATE}
        self.call(RETRY, 503)
        self.invoke.return_value = {"StatusCode": 200, "Payload": io.BytesIO(PRIVATE.encode())}
        self.call(LIST, 503)
        self.invoke.side_effect = ClientError({"Error": {"Message": PRIVATE}}, "Invoke")
        self.call(RETRY, 503)

    def test_malformed_snapshot_does_not_report_false_health(self):
        for rows in ([ROW, ROW], [{**ROW, "last_success": PRIVATE}], [{**ROW, "status": PRIVATE}],
                     [{**ROW, "failures": False}], [{**ROW, "records_accepted": -1}]):
            self.respond({"collectors": rows, "recovered_incidents": 0})
            self.call(LIST, 503)

    def test_local_retry_simulation_is_authorized_and_isolated_from_public_coverage(self):
        demo = Demo(*self.clients)
        before = demo.coverage
        def request(path, body, status=200):
            result = demo.dispatch("POST", path, "Bearer " + self.admin, json.dumps(body))
            self.assertEqual(status, result["statusCode"])
            return json.loads(result["body"])

        listing = request(LIST, {})
        failed = next(item for item in listing["collectors"] if item["status"] == "failed")
        key = {k: failed[k] for k in KEY}
        incident = request(DETAIL, key)["incident"]
        self.assertTrue(incident["can_retry"])
        self.assertEqual(("VALIDATION_FAILED", 63, 14250),
                         (incident["reason"], incident["previous_accepted"], incident["estimated_micro_usd"]))
        self.assertNotIn("parsed", incident)
        request(RETRY, key, 202)
        request(RETRY, key, 409)
        queued = request(DETAIL, key)["incident"]
        self.assertFalse(queued["can_retry"])
        self.assertEqual("INVESTIGATING", queued["status"])
        self.assertNotIn("reason", queued)
        self.account(ADMIN, verified=False)
        request(RETRY, key, 403)
        self.assertEqual(before, demo.coverage)
        self.assertNotIn(key["incident_id"], json.dumps(demo.coverage))
        self.client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
