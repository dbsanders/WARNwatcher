"""Cross-handler checks with no network and no production data."""
import json
import unittest
from unittest.mock import Mock, patch
from datetime import timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from collect import ROOT, Store, collect, coverage
import checker_sample
from demo import Demo
from fixtures import sources
from local_aws import load_handler, sandbox


def token_from(link):
    return parse_qs(urlsplit(link).query)["token"][0]


class DemoTests(unittest.TestCase):
    def setUp(self):
        clients = self.enterContext(sandbox(monitoring=True))
        self.demo = Demo(*clients)
        self.email = "user@example.invalid"
        self.auth = ""

    def post(self, path, status=200, **payload):
        result = self.demo.dispatch("POST", path, self.auth, json.dumps(payload))
        self.assertEqual(status, result["statusCode"])
        return json.loads(result["body"])

    def signup(self):
        result = self.post("/signup", status=201, email=self.email, password="test-signup")
        return token_from(result["demo_link"])

    def verify(self):
        self.auth = "Bearer " + self.post("/verify-email", token=self.signup())["access_token"]

    def test_new_signup_cannot_use_previous_verification_or_reset_link(self):
        original = self.signup()
        self.post("/login", status=403, email=self.email, password="test-signup")
        reset = self.post("/forgot-password", email=self.email)["demo_link"]
        uid = f"email#{self.email}"
        legacy_token = self.demo.api.issue_password_reset_token(uid, self.email)
        self.demo.api.users_table.delete_item(Key={"user_id": uid})
        replacement = self.signup()
        self.post("/verify-email", status=400, token=original)
        for token in (token_from(reset), legacy_token):
            self.post("/reset-password", status=400, token=token, password="not-allowed")
        self.post("/verify-email", token=replacement)
        self.post("/verify-email", status=400, token=replacement)
        self.post("/login", email=self.email, password="test-signup")

    def test_legacy_account_reset_still_works(self):
        uid = f"email#{self.email}"
        self.demo.api.users_table.put_item(Item={"user_id": uid, "email": self.email})
        token = self.demo.api.issue_password_reset_token(uid, self.email)
        self.post("/reset-password", token=token, password="updated-test")
        self.post("/login", email=self.email, password="updated-test")

    def test_demo_ownership_reopen_and_private_counts(self):
        self.post("/demo/event", event="landing_visit")
        self.post("/demo/event", status=400, event="pilot_interest")
        self.verify()
        watch = self.post("/subscribe", status=201, company="Lowe's", state="ALL")
        self.assertEqual(227, watch["existing_matches"][0]["employees_affected"])
        self.assertFalse(watch["immediate_email_sent"])
        self.assertFalse(self.demo.inbox.messages)
        for _ in range(2):
            message = self.post("/demo/alert", watch_id=watch["watch_id"])
            self.assertIn(sources.NC_ANNUAL, message["body"])
        self.assertEqual(1, self.demo.api.notifications_table.scan()["Count"])
        self.post("/subscribe", status=201, company="Second")
        self.assertEqual(dict(self.demo.stats), {
            "landing_visit": 1, "verified_signup": 1, "first_watch": 1,
        })
        self.auth = ""
        self.post("/demo/alert", status=401, watch_id=watch["watch_id"])
        self.email = "second@example.invalid"
        self.verify()
        self.post("/demo/alert", status=404, watch_id=watch["watch_id"])

    def test_opt_in_pilot_not_request_controlled(self):
        self.demo.pilot = True
        self.verify()
        for i in range(6):
            self.post("/subscribe", status=201, company=f"Example {i}")

    def test_repeat_import_is_quiet_and_counts_first_watch_once(self):
        self.verify()
        payload = {"company": "Family Dollar", "import_watch": True, "state": "ALL", "min_employees": 0}
        self.post("/subscribe", status=201, **payload)
        self.assertTrue(self.post("/subscribe", **payload)["already_watched"])
        self.assertEqual({"verified_signup": 1, "first_watch": 1}, dict(self.demo.stats))
        self.assertFalse(self.demo.inbox.messages)

    def test_historical_site_closure_preview_and_alert(self):
        self.verify()
        watch = self.post("/subscribe", status=201, company="Family Dollar", state="ALL")
        match, = watch["existing_matches"]
        self.assertEqual("Closure", match["notice_type"])
        self.assertEqual("Permanent", match["layoff_type"])
        self.assertEqual("Permanent site closure", match["notice_label"])
        self.assertEqual("202600024", match["source_notice_number"])
        self.assertEqual(373, match["employees_affected"])
        self.assertFalse(self.demo.inbox.messages)
        alert = self.post("/demo/alert", watch_id=watch["watch_id"])
        self.assertIn("Permanent site closure · Family Dollar", alert["subject"])
        for value in ("Type: Permanent site closure", "10401 Monroe Road", "Matthews", "2026-08-12", sources.NC_ANNUAL):
            self.assertIn(value, alert["body"])

    def test_checker_is_an_allowlist_of_public_fields_with_no_synthetic_ca(self):
        fixture = json.loads(checker_sample.STATIC_EXAMPLES.read_text())
        self.assertEqual(fixture, self.demo.index)
        self.assertEqual({"NC-202600014", "NC-202600024"}, {n["notice_id"] for n in fixture["notices"]})
        notice = self.demo.store.notices["NC-202600014"]
        notice.update(raw_row_json="private", email="private", user_id="private")
        notice["worksites"][0]["notes"] = "private"
        self.assertEqual(fixture, checker_sample.filing_index(self.demo.store))
        self.demo.store.health["NC"]["failures"] = 1
        with self.assertRaises(ValueError):
            checker_sample.filing_index(self.demo.store)

    def test_offline_checker_and_watch_previews_share_sample(self):
        with patch.object(checker_sample, "LOCAL_INDEX", checker_sample.STATIC_EXAMPLES):
            self.demo = Demo(self.demo.api, self.demo.matcher, self.demo.inbox, nc_sample=True)
        self.assertEqual(3, len(self.demo.store.notices))
        self.verify()
        match, = self.post("/subscribe", status=201, company="Lowe's", state="ALL")["existing_matches"]
        item = next(n for n in self.demo.index["notices"] if n["notice_id"] == match["notice_id"])
        for key in ("company", "employees_affected", "notice_label", "source_url", "worksites"):
            self.assertEqual(item[key], match[key])

    def test_collection_preview_uses_last_good_notices_and_reloads_published_health(self):
        from run_collection import FileBackend, STATES, fixture_reader
        import pipeline
        directory = Path(self.enterContext(TemporaryDirectory()))
        backend = FileBackend(directory)
        for code in STATES:
            pipeline.run(code, backend, fetch=fixture_reader("baseline"), now=sources.NOW)
        pipeline.run("NC", backend, fetch=fixture_reader("revised"), now=sources.NOW)
        demo = Demo(self.demo.api, self.demo.matcher, self.demo.inbox, collection_directory=directory)
        self.assertEqual(229, demo.store.notices["NC-202600014"]["employees_affected"])
        self.assertEqual({"CA", "NC"}, {item["state"] for item in demo.store.notices.values()})
        self.assertEqual(2, len(demo.index["notices"]))
        for days, expected in ((0, "healthy"), (4, "overdue")):
            data = pipeline.snapshot(backend, STATES, now=sources.NOW + timedelta(days=days), demo=True)
            (directory / "coverage.json").write_text(json.dumps(data))
            rows = {row["code"]: row for row in demo.coverage["jurisdictions"]}
            self.assertEqual(expected, rows["NC"]["check_status"])
            self.assertEqual("shadow", rows["IA"]["status"])
        self.assertFalse(self.demo.inbox.messages)

    def test_ca_publish_failure_recovers_without_reinserting_or_replaying(self):
        app = load_handler("ingest")
        app.emit_new_notice_event = Mock(side_effect=[RuntimeError("Unavailable"), None])
        notice, = app.parse_ca_xlsx(sources.workbook())
        args = ({**notice, "notice_id": "new-ca-id"}, "CA_WARN_XLSX", "raw/ca")
        with self.assertRaises(RuntimeError):
            app.put_notice_if_new(*args, publish=True)
        self.assertFalse(app.put_notice_if_new(*args, publish=True))
        self.assertFalse(app.put_notice_if_new(*args, publish=True))
        self.assertEqual(2, app.emit_new_notice_event.call_count)
        original, retry = app.emit_new_notice_event.call_args_list
        self.assertEqual(original, retry)
        self.assertEqual("Layoff Permanent", retry.args[0]["notice_type"])
        self.assertNotIn("raw_row_json", retry.args[0])

    def test_source_to_one_revision_email_per_recipient(self):
        self.verify()
        for state in ("ALL", "NC"):
            self.post("/subscribe", status=201, company="Lowe's", state=state)
        correction, = collect("NC", self.demo.store, fetch=partial(sources.revised_fetch, include_closure=True),
                              now=sources.NOW + timedelta(days=1), simulate=True)
        records = [{"Sns": {"Message": json.dumps(correction)}}] * 2
        result = self.demo.matcher.handler({"Records": records}, None)
        self.assertEqual(1, result["sent_count"])
        message, = self.demo.inbox.messages
        self.assertIn("Correction", message["subject"])
        for text in ("227 → 229", "Charlotte", "Mooresville", "Lowe's", "2026-05-01", sources.NC_ANNUAL):
            self.assertIn(text, message["body"])

    def test_no_operational_errors_or_unreviewed_urls_in_coverage(self):
        static = json.loads((ROOT / "frontend" / "coverage.json").read_text())
        self.assertEqual(coverage(Store()), static)
        rows = static["jurisdictions"]
        self.assertEqual(51, len(rows))
        self.assertEqual(49, sum(r["status"] == "research" for r in rows))
        self.assertEqual(2, sum(r["status"] == "unverified" for r in rows))
        self.assertFalse(any("source_url" in r for r in rows if r["status"] == "research"))
        self.demo.store.health["CA"]["error"] = "private diagnostics"
        snapshot = coverage(self.demo.store)
        self.assertNotIn("private diagnostics", json.dumps(snapshot))
        self.assertEqual(2, sum(r["status"] == "demo" for r in snapshot["jurisdictions"]))


if __name__ == "__main__":
    unittest.main()
