"""Public-feed dispatch with fake S3, DynamoDB, SNS and SES only."""
import datetime as dt
import json
import os
import unittest
from unittest.mock import Mock, patch

from fixtures import sources as f
from local_aws import sandbox
from test_ingestion import IngestionFixture
import filings
from states.common import record
from states.registry import TRIALS

START = "2026-12-22"
ACTIVE = "CA,DE,GA,ID,IN,KS,ME,NE,NY,OR,SC,SD,UT,VT"


def make_row(name, city, count, day=START, **extra):
    return record(name, city=city, employees_affected=count, notice_date=day, received_date=day,
                  effective_date="2027-02-05", **extra)


class FilingTests(unittest.TestCase):
    def test_state_day_and_company_survive_renaming_site_additions_and_retries(self):
        self.assertEqual(set(ACTIVE.split(",")), filings.APPROVED)
        for code in filings.APPROVED:
            with self.subTest(state=code):
                def row(name, city, count, **kw):
                    return dict(make_row(name, city, count, **kw), state=code, notice_id=city)
                old = [row("Existing", "A", 10)]
                first = row("Acme, Inc.", "B", 12, notice_type="Closure", source_notice_number="123")
                second = row("ACME", "C", 26, notice_type="Layoff", source_notice_number="124")
                batch = [*old, first, second, row("Other", "D", 1, day="2026-01-01"),
                         row("Future", "E", 10, day="2026-12-23"),
                         row("Cancelled", "F", 8, status="withdrawn"), row("Existing LLC", "G", 25),
                         row("Revised", "H", 10, revision=2), row("Hold", "I", 10, review_reason="unknown"),
                         row("Correction", "J", 8, status="Amendment")]
                self.assertEqual([], filings.new_filings(code, [], batch, START, f.NOW))
                event, = filings.new_filings(code, old, batch, START, f.NOW)
                self.assertEqual("123, 124", event["source_notice_number"])
                self.assertEqual("Closure / Layoff", event["notice_type"])
                self.assertEqual(38, event["employees_affected"])
                self.assertEqual(2, len(event["worksites"]))
                self.assertEqual([event], filings.new_filings(code, old, list(reversed(batch)), START, f.NOW))
                self.assertEqual([], filings.new_filings(code, batch, [row("Acme", "K", 12)], START, f.NOW))
                later = row("Acme", "L", 11, day="2026-12-23")
                newer, = filings.new_filings(code, batch, [later], START, f.NOW + dt.timedelta(days=1))
                self.assertNotEqual(event["notice_id"], newer["notice_id"])

    def test_non_site_counts_and_unknowns_never_become_an_invented_total(self):
        def site(ref, count, scope):
            return dict(make_row("Example", ref, count), notice_id=ref, count_scope=scope, state="GA")
        old = [dict(site("Prior", 2, "row"), company="Unrelated")]
        for scope, count in (("company", 200), ("unknown", 20), ("site", None)):
            event, = filings.new_filings("GA", old, [site("A", 200, scope), site("B", count, scope)], START, f.NOW)
            self.assertIsNone(event["employees_affected"])
        self.assertFalse(filings.new_filings("CT", old, [site("A", 12, "row")], START, f.NOW))

    def test_duplicate_delivery_for_overlapping_watches_and_older_raw_events(self):
        with sandbox(monitoring=True) as (api, matcher, inbox), patch.dict(
                os.environ, ALERT_STATES=ACTIVE, NEW_FILINGS_FROM=START):
            for i, states in enumerate([["ALL"], ["NY"], ["CA"]]):
                for address in ("a@example.invalid", "b@example.invalid"):
                    matcher.watchlists_table.put_item(Item=dict(user_id="email#" + address, watch_id=str(i),
                        email=address, states=states, company="Acme"))
            matcher.watchlists_table.put_item(Item=dict(user_id="missing-address", watch_id="0", states=["ALL"],
                                                         company="Acme"))
            event = dict(state="NY", company="Acme", notice_id="NY-filing-1", status="filed", revision=1,
                         filing_date=START, worksites=[dict(city="Utica"), dict(city="Albany")])
            def send(*notices):
                return matcher.handler({"Records": [{"Sns": {"Message": json.dumps(n)}} for n in notices]}, None)
            self.assertEqual(0, send(dict(event, revision=2), dict(event, status="withdrawn"),
                                   dict(event, notice_id="old-row"), dict(event, filing_date="2026-01-01"),
                                   dict(event, state="CT"), dict(event, dry_run=True))["sent_count"])
            self.assertEqual(2, send(event, event)["sent_count"])
            self.assertEqual(0, send(event)["sent_count"])
            self.assertEqual(2, len(inbox.messages))
            for message in inbox.messages:
                self.assertIn("Utica", message["body"])
                self.assertIn("Albany", message["body"])


class LiveIngestionTests(IngestionFixture):
    def setUp(self):
        super().setUp()
        os.environ.update(ALERT_STATES="CA,NY", COLLECTION_STATES="", PUBLISHED_COLLECTION_STATES="NY",
                          NEW_FILINGS_FROM=START)
        self.rows = [make_row("Prior", "Albany", 12)]
        def collect(code, get, year):
            get(TRIALS[code].url)
            return list(self.rows)
        self.enterContext(patch.object(TRIALS["NY"].module, "collect", collect))
        self.read = Mock(side_effect=lambda *a, **kw: json.dumps(self.rows).encode())
        self.enterContext(patch("state_feeds.reader", return_value=self.read))

    def run_slot(self, minute):
        now = f.NOW + dt.timedelta(minutes=minute)
        self.app.dt.datetime.now.return_value = now
        return self.app.handler({"state": "NY", "scheduled_at": now.isoformat()}, None)

    def test_quiet_baseline_no_backfill_or_revision_and_no_new_location_repeat(self):
        self.assertEqual(0, self.run_slot(1)["would_notify"])
        self.app.sns.publish.assert_not_called()
        self.rows.append(make_row("Old", "Queens", 70, day="2026-10-22"))
        self.rows.extend([make_row("Acme", "Utica", 23), make_row("Acme LLC", "Rome", 6)])
        self.assertEqual(1, self.run_slot(2)["would_notify"])
        self.assertEqual("duplicate", self.run_slot(2)["status"])
        self.rows.append(make_row("Acme", "Troy", 34))
        self.rows[2]["employees_affected"] = 20
        self.assertEqual(0, self.run_slot(3)["would_notify"])
        self.app.sns.publish.assert_called_once()
        notice = json.loads(self.app.sns.publish.call_args.kwargs["Message"])
        self.assertEqual(29, notice["employees_affected"])
        self.assertEqual(TRIALS["NY"].url, notice["source_url"])
        self.assertNotIn("s3_object_key", notice)
        self.assertNotIn("raw_key", notice)
        self.assertEqual(1, self.app.notices_table.scan()["Count"])
        self.app.handler({"task": "coverage"}, None)
        rows = json.loads(self.app.s3.get_object(Bucket="test-site", Key="coverage.json")["Body"].read())
        self.assertEqual(["NY"], [row["code"] for row in rows["jurisdictions"] if row.get("alerts_enabled")])

    def test_interrupted_sns_publish_resumes_committed_batch_before_duplicate_check(self):
        self.run_slot(1)
        self.rows.extend([make_row("A", "A", 10), make_row("B", "B", 12)])
        self.app.sns.publish.side_effect = [None, ConnectionError(), None]
        with self.assertRaises(ConnectionError):
            self.run_slot(2)
        record = self.backend.read("NY")
        self.assertIn("pending_filings", record)
        self.read.reset_mock()
        self.assertEqual("duplicate", self.run_slot(2)["status"])
        self.read.assert_not_called()
        self.assertNotIn("pending_filings", self.backend.read("NY"))
        self.assertEqual(["A", "B", "B"], [json.loads(c.kwargs["Message"])["company"]
                                         for c in self.app.sns.publish.call_args_list])
        self.assertEqual(2, self.app.notices_table.scan()["Count"])

    def test_invalid_batch_integrity_and_manual_calls_fail_closed(self):
        self.run_slot(1)
        self.rows.append(make_row("Acme", "Utica", 3))
        self.app.sns.publish.side_effect = ConnectionError()
        with self.assertRaises(ConnectionError):
            self.run_slot(2)
        self.app.sns.publish.reset_mock(side_effect=True)
        key = self.backend.read("NY")["pending_filings"]
        self.app.s3.put_object(Bucket="private-raw", Key=key, Body=b"corrupt")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.run_slot(2)
        with self.assertRaises(ValueError):
            self.app.handler({"state":"NY"}, None)
        with patch.dict(os.environ, ALERT_STATES="CT", PUBLISHED_COLLECTION_STATES="CT"), self.assertRaises(ValueError):
            self.app.handler({"task":"coverage"}, None)
        self.app.sns.publish.assert_not_called()

    def test_california_multi_address_single_legacy_id_and_delayed_site(self):
        app = self.app
        app.fetch_head = Mock(return_value=("one", None))
        app.download = Mock(return_value=f.workbook())
        app.handler({"migration": True}, None)
        def site(address, count=25):
            row = list(f.CA_ROW)
            row[1:3] = ["12/22/2026", "12/22/2026"]
            row[6:8] = [count, address]
            return row
        rows = [f.CA_ROW, site("1 Main"), site("2 Main"), site("3 Main", 13)]
        app.download.return_value = f.workbook(rows=rows)
        app.sns.publish.side_effect = ConnectionError()
        with self.assertRaises(ConnectionError):
            app.handler({"force":True}, None)
        app.sns.publish.reset_mock(side_effect=True)
        app.handler({"force":True}, None)
        app.download.return_value = f.workbook(rows=[*rows, site("4 Main", 30)])
        app.handler({"force":True}, None)
        app.sns.publish.assert_called_once()
        event = json.loads(app.sns.publish.call_args.kwargs["Message"])
        self.assertEqual(63, event["employees_affected"])
        self.assertEqual(3, len(event["worksites"]))
        self.assertNotIn("raw_row_json", event)

    def test_alabama_reserves_daily_request_even_on_failure(self):
        with patch.dict(os.environ, VALIDATION_STATES="AL"):
            self.read.side_effect = TimeoutError()
            with self.assertRaises(RuntimeError):
                self.app.handler({"state":"AL"}, None)
            self.assertEqual("duplicate", self.app.handler({"state":"AL"}, None)["status"])
            self.read.assert_called_once()
            self.app.sns.publish.assert_not_called()

    def test_first_ca_upgrade_uses_original_archive_without_alerting_known_employer(self):
        app = self.app
        original = list(f.CA_ROW)
        original[1:3] = ["12/22/2026", "12/22/2026"]
        current = {**self.legacy, "last_checked_at": f.NOW.isoformat()}
        app.source_state_table.put_item(Item=current)
        self.backend.put(app._ca_archive(current), f.workbook(rows=[original]))
        additional = list(original)
        additional[6:8] = [90, "Third Street"]
        new = list(original)
        new[4] = "New Employer"
        app.fetch_head = Mock(return_value=("changed", None))
        app.download = Mock(return_value=f.workbook(rows=[additional, original, new, f.CA_ROW]))
        app.handler({"state": "CA", "legacy": True, "force": False}, None)
        app.sns.publish.assert_called_once()
        event = json.loads(app.sns.publish.call_args.kwargs["Message"])
        self.assertEqual("New Employer", event["company"])
        self.assertEqual(START, event["filing_date"])
        self.assertNotIn("pending_batch", app.get_source_state(app.SOURCE_ID))


if __name__ == "__main__":
    unittest.main()
