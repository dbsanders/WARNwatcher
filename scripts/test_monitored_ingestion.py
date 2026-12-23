"""Exercise both deployed routes and private diagnostic recovery against mocked AWS."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from moto import mock_aws

from fixtures import sources as f
from local_aws import load_handler
from incidents.storage import DynamoJournal
from incidents.evidence import Download
import repair_formats
from shadow_storage import ShadowStorage
import pipeline

NOW = datetime(2026, 12, 22, 17, 15, tzinfo=timezone.utc)


class MonitoredIngestion(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "AWS_DEFAULT_REGION": "us-west-2", "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "RAW_BUCKET_NAME": "local-source", "COVERAGE_BUCKET": "public-site",
            "WARN_CA_URL": f.CA_FILE, "SOURCE_STATE_TABLE": "source-state",
            "NOTICES_TABLE": "notices", "NEW_NOTICE_TOPIC_ARN": "unused", "COLLECTION_STATES": "NC",
            "MONITORED_STATES": "NC,CA", "ALERT_STATES": "CA",
            "COLLECTOR_POLICY": json.dumps({"repair": True, "notifications": True,
                                            "repair_states": ["CA", "NC"], "dry_run": True}),
        }, clear=True))
        self.enterContext(mock_aws())
        self.enterContext(patch("botocore.httpsession.URLLib3Session.send", side_effect=AssertionError("SDK network")))
        self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("HTTP")))
        self.enterContext(patch("builtins.print"))
        directory = Path(self.enterContext(TemporaryDirectory()))
        for code in ("CA", "NC"):
            (directory / (code + ".json")).write_text('{"aliases":{}}')
        self.enterContext(patch.object(repair_formats, "FORMATS", directory))
        app = self.app = load_handler("ingest")
        app.dt = Mock(timezone=timezone)
        app.dt.datetime.fromisoformat = datetime.fromisoformat
        app.public_fetch = Mock(side_effect=f.fixture_fetch)
        app.fetch_head = Mock(return_value=("one", "before"))
        app.download = Mock(return_value=f.workbook())
        app.sns = Mock()
        for name, key in (("source-state", "source_id"), ("notices", "notice_id")):
            app.dynamodb.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                                      KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
                                      AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}])
        for name in ("local-source", "public-site"):
            app.s3.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
        self.backend = ShadowStorage(app.source_state_table, app.s3, "local-source")
        self.journal = DynamoJournal(app.source_state_table)

    def invoke(self, state, instant=NOW, *, slot=None, **fields):
        self.app.dt.datetime.now.return_value = instant
        event = {"state": state, "scheduled_at": (slot or instant).isoformat(), **fields}
        if state == "CA":
            event["legacy"] = True
        return self.app.handler(event, None)

    def test_ca_baseline_unchanged_head_and_private_evidence(self):
        result = self.invoke("CA")
        self.assertEqual(("ok", 1), (result["status"], result["new_inserted"]))
        self.app.sns.publish.assert_not_called()
        self.assertEqual("duplicate", self.invoke("CA")["status"])
        self.assertEqual("skipped", self.invoke("CA", NOW+timedelta(days=2))["status"])
        self.app.download.assert_called_once()
        record = self.journal.read("CA")
        self.assertEqual(repair_formats.expected_schema("CA"), record["good"]["schema"])
        self.assertEqual(1, record["previous_success"]["accepted"])
        self.assertEqual(0, record["failures"])
        sample = record["latest"]
        self.assertEqual((200, len(self.app.download.return_value)), (sample["http_status"], sample["size"]))
        self.assertEqual(64, len(sample["checksum"]))
        self.assertIn(b"PK", self.backend.get(sample["document"]))
        self.assertNotIn(b"Acme", self.backend.get(sample["evidence"]))

    def test_ca_failed_report_cannot_advance_checkpoint_or_send_then_recovery(self):
        self.invoke("CA")
        before = self.app.get_source_state(self.app.SOURCE_ID)
        self.app.fetch_head.return_value = ("two", "after")
        header = list(f.CA_HEADER)
        header[6] = "Impacted Workers"
        self.app.download.return_value = f.workbook(header=header)
        later = NOW + timedelta(days=2)
        for retry in range(3):
            with self.assertRaisesRegex(RuntimeError, "MISSING_REQUIRED_COLUMNS"):
                self.invoke("CA", later+timedelta(seconds=retry), slot=later)
        self.app.sns.publish.assert_not_called()
        self.assertEqual(1, self.app.notices_table.scan()["Count"])
        after = self.app.get_source_state(self.app.SOURCE_ID)
        self.assertEqual(1, after["check_failures"])
        for field in ("s3_object_key", "etag", "last_modified", "last_success", "validated_at", "row_count"):
            self.assertEqual(before[field], after[field])
        health = self.journal.read("CA")
        self.assertEqual(1, health["failures"])
        self.assertEqual("INVESTIGATING", health["incident"]["status"])
        self.assertEqual(1, len(health["outbox"]))
        self.assertEqual(self.app.download.return_value, self.backend.get(health["latest"]["document"]))
        self.assertTrue(health["latest"]["document"].startswith("diagnostics/v1/CA/"))
        self.assertTrue(health["good"]["document"].startswith("raw/CA_WARN_XLSX/"))
        self.assertNotIn("Acme", json.dumps(health))
        changed = list(f.CA_ROW)
        changed[4] = "Second company"
        self.app.download.return_value = f.workbook(rows=[f.CA_ROW, changed])
        self.assertEqual(1, self.invoke("CA", later+timedelta(minutes=3), slot=later)["new_inserted"])
        self.app.sns.publish.assert_called_once()
        self.assertEqual("RECOVERED", self.journal.read("CA")["incident"]["status"])
        self.assertEqual("duplicate", self.invoke("CA", later+timedelta(minutes=4), slot=later)["status"])
        self.app.sns.publish.assert_called_once()

    def test_interrupted_ca_dispatch_is_recovered_before_a_different_workbook(self):
        self.invoke("CA")
        app = self.app
        later = NOW + timedelta(days=2)
        def batch(company):
            row = list(f.CA_ROW)
            row[4] = company
            return f.workbook(rows=[f.CA_ROW, row])
        app.fetch_head.return_value = ("two", "after")
        app.download.return_value = batch("Interrupted")
        app.sns.publish.side_effect = ConnectionError()
        with self.assertRaisesRegex(RuntimeError, "INFRASTRUCTURE_ERROR"):
            self.invoke("CA", later)
        checkpoint = app.get_source_state(app.SOURCE_ID)
        self.assertEqual("one", checkpoint["etag"])
        pending = checkpoint["pending_batch"]
        self.assertEqual(app.download.return_value, self.backend.get(pending["key"]))
        app.sns.publish.reset_mock(side_effect=True)
        app.fetch_head.return_value = ("three", "latest")
        app.download.return_value = batch("Replacement")
        self.assertEqual("ok", self.invoke("CA", later + timedelta(minutes=1), slot=later)["status"])
        self.assertEqual(["Interrupted", "Replacement"],
                         [json.loads(call.kwargs["Message"])["company"] for call in app.sns.publish.call_args_list])
        self.assertFalse(any(row.get("sns_pending") for row in app.notices_table.scan()["Items"]))
        self.assertNotIn("pending_batch", app.get_source_state(app.SOURCE_ID))
        self.assertEqual("duplicate", self.invoke("CA", later + timedelta(minutes=2), slot=later)["status"])
        self.assertEqual(2, app.sns.publish.call_count)

    def test_ca_pending_batch_integrity_failure_prevents_delivery_and_progress(self):
        self.invoke("CA")
        app = self.app
        app.fetch_head.return_value = ("changed", "after")
        row = (*f.CA_ROW[:4], "New employer", *f.CA_ROW[5:])
        app.download.return_value = f.workbook(rows=[f.CA_ROW, row])
        app.sns.publish.side_effect = ConnectionError()
        when = NOW + timedelta(days=2)
        with self.assertRaises(RuntimeError):
            self.invoke("CA", when)
        app.sns.publish.reset_mock(side_effect=True)
        key = app.get_source_state(app.SOURCE_ID)["pending_batch"]["key"]
        app.s3.put_object(Bucket=app.RAW_BUCKET_NAME, Key=key, Body=f.workbook())
        with self.assertRaisesRegex(RuntimeError, "INFRASTRUCTURE_ERROR"):
            self.invoke("CA", when)
        app.sns.publish.assert_not_called()
        self.assertEqual("one", app.get_source_state(app.SOURCE_ID)["etag"])
        self.assertEqual(1, self.journal.read("CA")["failures"])

    def test_ca_quiet_checks_cannot_supersede_delivery_or_validation(self):
        self.invoke("CA")
        app = self.app
        before = app.get_source_state(app.SOURCE_ID)
        health = self.journal.read("CA")
        for field in ("replay", "migration", "force"):
            for value in ("false", 1, [], None):
                with self.assertRaises(ValueError):
                    self.invoke("CA", NOW, **{field: value})
        app.fetch_head.return_value = ("changed", "after")
        row = (*f.CA_ROW[:4], "New employer", *f.CA_ROW[5:])
        app.download.return_value = f.workbook(rows=[f.CA_ROW, row])
        later = NOW + timedelta(days=2)
        for flag in ("replay", "migration"):
            self.assertEqual("replay", self.invoke("CA", later, **{flag: True})["status"])
        self.assertEqual(before, app.get_source_state(app.SOURCE_ID))
        self.assertEqual(health, self.journal.read("CA"))
        self.assertEqual(1, app.notices_table.scan()["Count"])
        app.sns.publish.assert_not_called()
        self.assertEqual("ok", self.invoke("CA", later)["status"])
        app.sns.publish.assert_called_once()

    def test_unchanged_sources_are_revalidated_after_policy_changes_and_failures(self):
        for state in ("CA", "NC"):
            self.invoke(state)
        later = NOW + timedelta(days=2)
        strict = json.dumps({"thresholds": {"default": {"max_employees": 100, "failures": 1}}})
        with patch.dict(os.environ, COLLECTOR_POLICY=strict):
            for state in ("CA", "NC"):
                for _ in range(2):
                    with self.assertRaises(RuntimeError):
                        self.invoke(state, later)
                    health = self.journal.read(state)
                    self.assertEqual("DATA_VALIDATION_FAILURE", health["failure_category"])
                    self.assertEqual("ESCALATED", health["incident"]["status"])
                    self.assertEqual(1, health["good"]["stats"]["accepted"])
        for state in ("CA", "NC"):
            self.assertEqual("ok", self.invoke(state, later)["status"])
            self.assertEqual("RECOVERED", self.journal.read(state)["incident"]["status"])

    def test_ca_conflicting_count_columns_and_broken_commas_cannot_create_new_ids(self):
        self.invoke("CA")
        self.app.fetch_head.return_value = ("changed", "after")
        for data, code in ((f.workbook((*f.CA_HEADER, "Employees"), [(*f.CA_ROW, 2000)]), "SCHEMA_CHANGED"),
                           (f.workbook(rows=[(*f.CA_ROW[:6], "1,2,3", *f.CA_ROW[7:])]), "DATA_VALIDATION_FAILURE")):
            self.app.download.return_value = data
            with self.assertRaisesRegex(RuntimeError, code):
                self.invoke("CA", NOW + timedelta(days=2))
            self.assertEqual(1, self.app.notices_table.scan()["Count"])
            self.app.sns.publish.assert_not_called()
            self.assertEqual("one", self.app.get_source_state(self.app.SOURCE_ID)["etag"])

    def test_login_or_challenge_content_never_archived_or_logged(self):
        self.app.download.return_value = Download(b'<html><input type="password">secret@example.invalid</html>',
                                                  Mock(status_code=200, headers={"Content-Type": "text/html"}))
        with self.assertRaisesRegex(RuntimeError, "AUTHENTICATION_REQUIRED"):
            self.invoke("CA")
        latest = self.journal.read("CA")["latest"]
        self.assertEqual("text/html", latest["content_type"])
        self.assertFalse(latest.get("document"))
        self.assertEqual({}, self.app.get_source_state(self.app.SOURCE_ID))
        keys = [r["Key"] for r in self.app.s3.list_objects_v2(Bucket="local-source")["Contents"]]
        self.assertEqual([latest["evidence"]], keys)
        self.assertNotIn(b"secret", self.backend.get(latest["evidence"]))

    def test_ca_missing_or_changed_sheet_and_implausible_dates(self):
        from openpyxl import load_workbook
        from io import BytesIO
        self.invoke("CA")
        book = load_workbook(BytesIO(f.workbook()))
        book.worksheets[-1].title = "Report renamed"
        buf = BytesIO()
        book.save(buf)
        self.app.download.return_value = buf.getvalue()
        self.invoke("CA", NOW+timedelta(days=2), force=True)
        self.assertIn("sheet_changed", self.journal.read("CA")["good"]["stats"]["warning_reasons"])
        row = list(f.CA_ROW)
        row[1] = "08/01/1900"
        self.app.download.return_value = f.workbook(rows=[row])
        with self.assertRaisesRegex(RuntimeError, "DATA_VALIDATION_FAILURE"):
            self.invoke("CA", NOW+timedelta(days=7), force=True)
        self.app.sns.publish.assert_not_called()

    def test_nc_private_failure_and_recovery_public_snapshot_only_allowlisted_fields(self):
        self.invoke("NC")
        stored = self.backend.read("NC")
        self.assertEqual((2, 1), tuple(self.journal.read("NC")["good"]["stats"][k] for k in ("parsed","accepted")))
        later = NOW + timedelta(days=1)
        def changed(url, timeout):
            return f.fixture_fetch(url, timeout).replace(b"WARN Notice: WARN Notice Name", b"Employer Legal Name")
        self.app.public_fetch.side_effect = changed
        with self.assertRaisesRegex(RuntimeError, "NC collection failed"):
            self.invoke("NC", later)
        self.assertEqual(stored["head"], self.backend.read("NC")["head"])
        record = self.journal.read("NC")
        self.assertEqual("MISSING_REQUIRED_COLUMNS", record["failure_category"])
        self.assertTrue(record["latest"]["document"].startswith("diagnostics/v1/NC/"))
        self.assertIn(b"Employer Legal Name", self.backend.get(record["latest"]["document"]))
        self.assertNotIn(b"Lowe", self.backend.get(record["latest"]["evidence"]))
        self.app.handler({"task": "coverage"}, None)
        body = self.app.s3.get_object(Bucket="public-site", Key="coverage.json")["Body"].read()
        for marker in (b"diagnostics/", b"WW-NC", b"private/", b"failed.json", b"header", b"MISSING_REQUIRED"):
            self.assertNotIn(marker, body)
        self.app.public_fetch.side_effect = f.fixture_fetch
        self.assertEqual("ok", self.invoke("NC", later, slot=later)["status"])
        self.assertEqual("RECOVERED", self.journal.read("NC")["incident"]["status"])
        self.assertEqual(stored["head"], self.backend.read("NC")["head"])
        self.app.sns.publish.assert_not_called()

    def test_nc_recover_record_after_commit_interruption_without_refetch(self):
        with patch("incidents.evidence.observe", side_effect=OSError("journal write interrupted")):
            with self.assertRaises(OSError):
                self.invoke("NC")
        committed = self.backend.read("NC")
        self.assertTrue(committed["slot_ok"])
        self.assertNotIn("last_success", self.journal.read("NC"))
        self.app.public_fetch.reset_mock()
        self.assertEqual("duplicate", self.invoke("NC", NOW+timedelta(seconds=30), slot=NOW)["status"])
        self.assertTrue(self.journal.read("NC")["last_success"])
        self.assertEqual(committed, self.backend.read("NC"))
        self.app.public_fetch.assert_not_called()

    def test_negated_withdrawal_cannot_hide_a_missing_site(self):
        self.invoke("NC")
        before = self.backend.read("NC")["head"]
        def altered(url, timeout):
            if url == f.NC_FILE:
                row = f.NC_ROWS.splitlines(keepends=True)[0].replace("Layoff", "Not withdrawn")
                return (f.NC_HEADER + row * 2).encode()
            return f.fixture_fetch(url, timeout)
        self.app.public_fetch.side_effect = altered
        with self.assertRaises(RuntimeError):
            self.invoke("NC", NOW+timedelta(days=1))
        self.assertEqual(before, self.backend.read("NC")["head"])
        self.assertEqual("DATA_VALIDATION_FAILURE", self.journal.read("NC")["failure_category"])

    def test_signed_lookalikes_denied_and_version_params_not_retained(self):
        def read(url, timeout):
            if url == f.NC_ANNUAL:
                return f.fixture_fetch(url, timeout).replace(b".csv", b".csv?VersionId=public-2026")
            return f.fixture_fetch(url.partition("?")[0], timeout)
        self.app.public_fetch.side_effect = read
        self.invoke("NC")
        record = self.backend.read("NC")
        snapshot = pipeline.restore("NC", self.backend, record)
        self.assertNotIn("VersionId", str(snapshot.checkpoints))
        self.assertNotIn("VersionId", str(self.journal.read("NC")))
        self.app.public_fetch.side_effect = lambda u,t: read(u,t).replace(b"VersionId=", b"secret=")
        with self.assertRaises(RuntimeError):
            self.invoke("NC", NOW + timedelta(days=1))
        self.assertEqual(record["head"], self.backend.read("NC")["head"])

    def test_replays_skip_health_tracking(self):
        self.invoke("NC")
        before = self.journal.read("NC")
        self.invoke("NC", NOW+timedelta(days=1), replay=True)
        self.assertEqual(before, self.journal.read("NC"))

    def test_nc_conflicts_with_other_valid_filings_do_not_advance_or_recover(self):
        scheduled = NOW.replace(hour=15, minute=0)
        self.invoke("NC", scheduled)
        original = self.backend.read("NC")["head"]
        later = scheduled + timedelta(days=1)
        def mixed(url, timeout):
            if url == f.NC_FILE:
                return (f.NC_HEADER + f.NC_ROWS + f.NC_ROWS.replace(",49,", ",50,") + f.NC_CLOSURE).encode()
            return f.fixture_fetch(url, timeout)
        self.app.public_fetch.side_effect = mixed
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "NC collection failed"):
                self.invoke("NC", later)
            record = self.journal.read("NC")
            self.assertEqual(1, record["latest"]["stats"]["rejected"])
            self.assertEqual("DATA_VALIDATION_FAILURE", record["failure_category"])
            self.assertEqual(1, record["failures"])
            self.assertEqual(original, self.backend.read("NC")["head"])
        self.app.public_fetch.side_effect = f.fixture_fetch
        self.assertEqual("ok", self.invoke("NC", later)["status"])
        self.assertEqual(0, self.journal.read("NC")["failures"])


if __name__ == "__main__":
    unittest.main()
