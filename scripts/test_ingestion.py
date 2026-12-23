"""Invoke the shared Lambda against disposable, network-blocked DynamoDB and S3."""
import datetime as dt
import gzip
import hashlib
import json
import os
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError
from moto import mock_aws

from fixtures import sources as f
from local_aws import load_handler
import pipeline
from shadow_storage import ShadowStorage


class IngestionFixture(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "AWS_DEFAULT_REGION": "us-west-2", "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "RAW_BUCKET_NAME": "private-raw", "COVERAGE_BUCKET": "test-site",
            "WARN_CA_URL": f.CA_FILE, "SOURCE_STATE_TABLE": "source-state",
            "NOTICES_TABLE": "notices", "NEW_NOTICE_TOPIC_ARN": "unused", "COLLECTION_STATES": "NC",
        }, clear=True))
        self.enterContext(mock_aws())
        self.enterContext(patch("botocore.httpsession.URLLib3Session.send", side_effect=AssertionError("SDK network")))
        self.network = self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("HTTP")))
        self.logs = self.enterContext(patch("builtins.print"))
        self.app = load_handler("ingest")
        self.app.dt = Mock(timezone=dt.timezone)
        self.app.dt.datetime.now.return_value = f.NOW
        self.app.public_fetch = Mock(side_effect=f.fixture_fetch)
        self.app.sns = Mock()
        for name, key in (("source-state", "source_id"), ("notices", "notice_id")):
            self.app.dynamodb.create_table(TableName=name, BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}])
        for name in ("private-raw", "test-site"):
            self.app.s3.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
        self.backend = ShadowStorage(self.app.source_state_table, self.app.s3, "private-raw")
        self.legacy = {"source_id": "CA_WARN_XLSX", "etag": "previous"}
        self.app.source_state_table.put_item(Item=self.legacy)


class IngestionTests(IngestionFixture):
    def tearDown(self):
        self.app.sns.publish.assert_not_called()
        self.network.assert_not_called()
        self.assertEqual(0, self.app.notices_table.scan()["Count"])
        self.assertEqual(self.legacy, self.app.get_source_state("CA_WARN_XLSX"))

    def invoke(self, **event):
        return self.app.handler({"state": "NC", **event}, None)

    def coverage(self, enabled="CA"):
        with patch.dict(os.environ, COLLECTION_STATES="", ALERT_STATES=enabled):
            result = self.app.handler({"task": "coverage"}, None)
        data = self.app.s3.get_object(Bucket="test-site", Key="coverage.json")["Body"].read()
        self.assertNotIn(b"previous", data)
        self.assertNotIn(b"Acme", data)
        self.assertNotIn(b"raw/", data)
        rows = json.loads(data)["jurisdictions"]
        return result["unhealthy"], {row["code"]: row for row in rows}

    def test_bootstrap_validates_archived_ca_without_downloading_or_dispatching(self):
        self.legacy["last_checked_at"] = f.NOW.isoformat()
        self.app.source_state_table.put_item(Item=self.legacy)
        unhealthy, rows = self.coverage()
        self.assertEqual(1, unhealthy)
        self.assertFalse(rows["CA"]["alerts_enabled"])
        digest = hashlib.sha256(b"previous").hexdigest()[:16]
        self.backend.put(f"raw/CA_WARN_XLSX/2026/12/22/warn_ca_{digest}.xlsx", f.workbook())
        unhealthy, rows = self.coverage()
        self.assertEqual(0, unhealthy)
        self.assertEqual(["CA"], [code for code,row in rows.items() if row.get("alerts_enabled")])
        self.assertEqual("healthy", rows["CA"]["status"])
        self.assertEqual("2026-08-13", rows["CA"]["newest_notice_date"])
        self.assertEqual("2026-08-14", rows["CA"]["coverage_start"])
        self.assertEqual(f.NOW.isoformat(), rows["CA"]["last_success"])
        self.app.public_fetch.assert_not_called()

    def test_status_and_alert_eligibility_are_separate(self):
        self.legacy.update(last_success=f.NOW.isoformat(), check_failures=1)
        self.app.source_state_table.put_item(Item=self.legacy)
        unhealthy, rows = self.coverage()
        self.assertEqual((0, "retrying"), (unhealthy, rows["CA"]["status"]))
        self.app.dt.datetime.now.return_value = f.NOW + dt.timedelta(days=7)
        unhealthy, rows = self.coverage()
        self.assertEqual((1, "overdue", True), (unhealthy, rows["CA"]["status"], rows["CA"]["alerts_enabled"]))
        self.app.fetch_head = Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            self.app.handler({"state":"CA", "legacy":True}, None)
        self.legacy.update(check_failures=2, last_attempt=self.app.dt.datetime.now.return_value.isoformat())
        unhealthy, rows = self.coverage()
        self.assertEqual((1, "failing"), (unhealthy, rows["CA"]["status"]))
        unhealthy, rows = self.coverage("")
        # The scheduled source is still failing when subscriber delivery is paused.
        self.assertEqual(1, unhealthy)
        self.assertFalse(any(row.get("alerts_enabled") for row in rows.values()))
        self.assertTrue(rows["CA"]["collection_enabled"])
        self.assertEqual("failing", rows["CA"]["status"])
        with self.assertRaises(ValueError):
            self.coverage("NC")

    def test_legacy_payload_and_explicit_ca_schedule_use_existing_route(self):
        self.app._legacy_california = Mock(return_value="legacy")
        for event in ({}, {"force": False}, {"state": "CA", "legacy": True, "force": False}):
            self.assertEqual("legacy", self.app.handler(event, None))
        self.assertEqual(3, self.app._legacy_california.call_count)
        self.app.public_fetch.assert_not_called()

    def test_unknown_disabled_and_fixture_events_cannot_reach_a_downloader(self):
        for event in ({"task": "unknown"}, {"state": "CA"}, {"state": "TX"}, {"state": "NC", "url": "bad"},
                      {"state": "NC", "legacy": True}, {"state": "NC", "publish": True}, {"replay": "false", "state": "NC"},
                      {"state": "NC", "scheduled_at": "2026-12-22"}, {"state": "NC", "scheduled_at": "2099-01-01T00:00Z"}):
            with self.subTest(event=event), self.assertRaises(ValueError):
                self.app.handler(event, None)
        for setting in ("", "CA", "NC,IA", "TX", "AL", "XX"):
            with patch.dict(os.environ, COLLECTION_STATES=setting):
                for event in ({"state": "NC"}, {"task": "coverage"}):
                    with self.assertRaises(ValueError):
                        self.app.handler(event, None)
        self.app.public_fetch.assert_not_called()
        self.assertEqual({}, self.backend.read("NC"))

    def test_validate_then_publish_collection_only_without_any_delivery(self):
        with patch.dict(os.environ, COLLECTION_STATES="", ALERT_STATES="CA", VALIDATION_STATES="NC"), \
                patch("state_feeds.reader", return_value=f.fixture_fetch):
            result = self.invoke()
            self.assertEqual(("ok", 0), (result["status"], result["would_notify"]))
            head = self.backend.read("NC")["head"]
            _, rows = self.coverage()
            self.assertEqual("unverified", rows["NC"]["status"])
            self.assertIsNone(rows["NC"].get("last_success"))
            self.assertFalse(rows["NC"].get("collection_enabled"))
            with self.assertRaises(ValueError):
                self.invoke(scheduled_at=f.NOW.isoformat())

        with patch.dict(os.environ, COLLECTION_STATES="", ALERT_STATES="CA", PUBLISHED_COLLECTION_STATES="NC"), \
                patch("state_feeds.reader", return_value=f.revised_fetch):
            _, rows = self.coverage()
            self.assertTrue(rows["NC"]["collection_enabled"])
            self.assertFalse(rows["NC"]["alerts_enabled"])
            self.assertEqual("healthy", rows["NC"]["status"])
            self.assertEqual("notice", rows["NC"]["filing_date_basis"])
            self.assertEqual(0, self.invoke(scheduled_at=f.NOW.isoformat())["would_notify"])
            self.assertNotEqual(head, self.backend.read("NC")["head"])
            self.assertEqual("duplicate", self.invoke(scheduled_at=f.NOW.isoformat())["status"])
            self.app.public_fetch.assert_not_called()

    def test_collected_receipt_date_last_good_head_and_failed_status(self):
        report = (b"<html><body><strong>WARN Notices received by the State of Nebraska</strong>"
                  b"<table><tr><th>Date</th><th>Company</th><th>Jobs Affected</th><th>Location</th></tr>"
                  b"<tr><td>12/1/26</td><td>Acme</td><td>12</td><td>Lincoln</td></tr></table></body></html>")
        fetch = Mock(return_value=report)
        with patch.dict(os.environ, COLLECTION_STATES="", ALERT_STATES="CA", PUBLISHED_COLLECTION_STATES="NE"), \
                patch("state_feeds.reader", return_value=fetch):
            _, rows = self.coverage()
            self.assertTrue(rows["NE"]["collection_enabled"])
            self.assertFalse(rows["NE"]["alerts_enabled"])
            self.assertEqual("unverified", rows["NE"]["status"])
            first = self.invoke(state="NE")
            self.assertEqual((1, 0), (first["filings"], first["would_notify"]))
            head = self.backend.read("NE")["head"]
            _, rows = self.coverage()
            self.assertEqual("received", rows["NE"]["filing_date_basis"])
            self.assertEqual("2026-12-01", rows["NE"]["newest_notice_date"])
            self.assertEqual("healthy", rows["NE"]["status"])
            self.assertIn("Central", rows["NE"]["cadence"])
            for payload in [b"outage", report.replace(b"12/1/26", b"12/1/29")]:
                fetch.return_value = payload
                with self.assertRaises(RuntimeError):
                    self.invoke(state="NE")
            self.assertEqual(head, self.backend.read("NE")["head"])
            _, rows = self.coverage()
            self.assertEqual("failing", rows["NE"]["status"])
            self.assertTrue(rows["NE"]["collection_enabled"])
            self.assertFalse(rows["NE"]["alerts_enabled"])
            self.assertEqual("2026-12-01", rows["NE"]["newest_notice_date"])

    def test_collection_modes_and_event_fields_fail_closed(self):
        with patch.dict(os.environ, COLLECTION_STATES="", ALERT_STATES="CA"):
            for key in ["VALIDATION_STATES", "PUBLISHED_COLLECTION_STATES"]:
                for state in ["IA", "CA", "AZ", "XX", "OH", "OK", "MD", "WA", "TX"]:
                    with patch.dict(os.environ, {key: state}), self.assertRaises(ValueError):
                        self.invoke(state=state)
            with patch.dict(os.environ, PUBLISHED_COLLECTION_STATES="GA"):
                for extra in [{"legacy": True}, {"replay": True}, {"scheduled_at": None}, {"url": "invalid"},
                              {"publish": True}, {"force": True}, {"repair": True}]:
                    with self.assertRaises(ValueError):
                        self.invoke(state="GA", **extra)
                with patch.dict(os.environ, VALIDATION_STATES="GA"), self.assertRaises(ValueError):
                    self.invoke(state="GA")
            with patch.dict(os.environ, COLLECTION_STATES="NC", PUBLISHED_COLLECTION_STATES="NC"), \
                    self.assertRaises(ValueError):
                self.invoke()
        self.app.public_fetch.assert_not_called()

    def test_revision_chain_replay_and_duplicate_schedule(self):
        slot = "2026-12-22T15:00Z"
        self.assertEqual(0, self.invoke(scheduled_at=slot)["would_notify"])
        first = self.backend.read("NC")
        self.assertNotIn("notices", first)
        self.app.public_fetch.reset_mock()
        self.assertEqual("duplicate", self.invoke(scheduled_at="2026-12-22T10:00:00-05:00")["status"])
        self.assertEqual("duplicate", self.invoke(scheduled_at="2026-12-21T15:00Z")["status"])
        self.app.public_fetch.assert_not_called()
        self.app.public_fetch.side_effect = f.revised_fetch
        self.app.dt.datetime.now.return_value = f.NOW + dt.timedelta(days=1)
        self.assertEqual(1, self.invoke(scheduled_at="2026-12-23T15:00Z")["would_notify"])
        second = self.backend.read("NC")
        head = json.loads(gzip.decompress(self.backend.get(second["head"])))
        self.assertEqual(first["head"], head["previous"])
        notice = head["notices"]["NC-202600014"]
        self.assertEqual(2, notice["revision"])
        self.assertEqual(229, notice["employees_affected"])
        self.assertEqual(f.NOW.isoformat(), notice["first_seen_at"])
        self.assertEqual(f.revised_fetch(f.NC_FILE, 1), self.backend.get("collection/v1/NC/raw/" + notice["raw_key"]))
        self.assertEqual(0, self.invoke()["would_notify"])
        self.assertEqual(second["head"], self.backend.read("NC")["head"])
        prior = self.backend.read("NC")
        self.app.public_fetch.side_effect = f.fixture_fetch
        self.assertEqual("replay", self.invoke(replay=True)["status"])
        self.assertEqual(prior, self.backend.read("NC"))

    def test_failed_check_retains_last_success_and_retries_same_slot_once(self):
        self.invoke()
        prior = self.backend.read("NC")
        self.app.public_fetch.side_effect = lambda url, t: b"bad" if url == f.NC_FILE else f.fixture_fetch(url, t)
        for days in (1, 1, 2):
            now = f.NOW + dt.timedelta(days=days)
            self.app.dt.datetime.now.return_value = now
            with self.assertRaisesRegex(RuntimeError, "NC collection failed"):
                self.invoke(scheduled_at=now.isoformat())
            after = self.backend.read("NC")
            self.assertEqual(days, after["health"]["failures"])
            self.assertEqual(prior["head"], after["head"])
            self.assertEqual(f.NOW.isoformat(), after["health"]["last_success"])
            audit = json.loads(self.backend.get(after["last_run"]))
            self.assertIn(b"bad", [self.backend.get("collection/v1/NC/raw/" + key) for key in audit["raw"]])
        self.assertEqual(1, self.app.handler({"task": "coverage"}, None)["unhealthy"])
        self.app.public_fetch.side_effect = f.fixture_fetch
        self.assertEqual(0, self.invoke(scheduled_at=now.isoformat())["would_notify"])
        self.assertEqual(0, self.backend.read("NC")["health"]["failures"])

    def test_expired_lease_prevents_stale_commit_and_overlapping_fetch(self):
        epoch = int(f.NOW.timestamp())
        self.assertEqual({}, self.backend.claim("NC", "one", epoch, epoch + 1))
        with self.assertRaisesRegex(RuntimeError, "busy"):
            self.invoke()
        self.app.public_fetch.assert_not_called()
        self.assertEqual({}, self.backend.claim("NC", "two", epoch + 2, epoch + 120))
        self.backend.release("NC", "one")
        with self.assertRaises(ClientError):
            self.backend.commit("NC", "one", {"head": "wrong"})
        self.backend.commit("NC", "two", {"head": "current"})
        self.assertEqual({"head": "current"}, self.backend.read("NC"))

    def test_cold_january_rollover_keeps_prior_year_and_silences_new_year(self):
        self.invoke()
        annual = f.NC_ANNUAL.replace("2026", "2027")
        export = f.NC_FILE.replace("sample", "new")
        responses = {
            f.NC_PAGE: f'<a href="{annual}">2027 WARN Notice Summary Report</a>'.encode(),
            annual: f'<a href="{export}">Export Table Data</a>'.encode(),
            export: (f.NC_HEADER + f.NC_ROWS.replace("2026", "2027")).encode(),
        }

        def fetch(url, timeout):
            return responses[url] if url in responses else f.revised_fetch(url, timeout)

        now = dt.datetime(2027, 1, 20, tzinfo=dt.timezone.utc)
        result = pipeline.run("NC", self.backend, fetch=fetch, now=now)
        self.assertEqual(1, result["would_notify"])
        data = pipeline.restore("NC", self.backend, self.backend.read("NC"))
        self.assertEqual({2026, 2027}, set(data.checkpoints["NC"]))
        self.assertEqual(2, data.notices["NC-202600014"]["revision"])
        self.assertEqual(1, data.notices["NC-202700014"]["revision"])
        self.assertEqual(0, pipeline.run("NC", self.backend, fetch=fetch, now=now)["would_notify"])

    def test_corrupt_snapshot_does_not_reset_the_baseline(self):
        self.invoke()
        prior = self.backend.read("NC")
        with patch.object(ShadowStorage, "get", return_value=gzip.compress(b"{}")):
            with self.assertRaisesRegex(ValueError, "snapshot digest"):
                self.invoke()
        self.assertEqual(prior, self.backend.read("NC"))
        self.assertEqual(0, self.invoke()["would_notify"])

    def test_interrupted_upload_and_failed_commit_are_retryable(self):
        self.invoke()
        prior = self.backend.read("NC")
        for op in ("put", "commit"):
            with patch.object(ShadowStorage, op, side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
                pipeline.run("NC", self.backend, fetch=f.revised_fetch, now=f.NOW)
            self.assertEqual(prior, self.backend.read("NC"))
        self.assertEqual(1, pipeline.run("NC", self.backend, fetch=f.revised_fetch, now=f.NOW)["would_notify"])

    def test_hourly_health_recomputes_without_fetch_and_only_writes_public_fields(self):
        self.invoke()
        self.app.public_fetch.reset_mock()
        for days, status in ((0, "healthy"), (3, "overdue")):
            self.app.dt.datetime.now.return_value = f.NOW + dt.timedelta(days=days)
            report = self.app.handler({"task": "coverage"}, None)
            self.assertEqual({"event": "coverage_snapshot", "unhealthy": int(days > 0)}, report)
            self.assertEqual(report, json.loads(self.logs.call_args.args[0]))
            obj = self.app.s3.get_object(Bucket="test-site", Key="coverage.json")
            public = obj["Body"].read().decode()
            self.assertNotRegex(public, r"COLLECTION|raw/|fixture:|error|Charlotte|Lowe|lease|head|snapshot")
            entries = {item["code"]: item for item in json.loads(public)["jurisdictions"]}
            self.assertEqual(51, len(entries))
            self.assertEqual("shadow", entries["NC"]["status"])
            self.assertEqual(status, entries["NC"]["check_status"])
            self.assertEqual("2026-02-13", entries["NC"]["newest_notice_date"])
            self.assertEqual("research", entries["TX"]["status"])
            self.assertEqual("unverified", entries["CA"]["status"])
        self.app.public_fetch.assert_not_called()

    def test_hourly_monitor_detects_even_a_missing_first_collection(self):
        self.assertEqual(0, self.app.handler({"task": "coverage"}, None)["unhealthy"])
        self.app.dt.datetime.now.return_value = f.NOW + dt.timedelta(days=2)
        self.assertEqual(1, self.app.handler({"task": "coverage"}, None)["unhealthy"])
        self.app.public_fetch.assert_not_called()
        self.invoke()
        self.assertEqual(0, self.app.handler({"task": "coverage"}, None)["unhealthy"])


if __name__ == "__main__":
    unittest.main()
