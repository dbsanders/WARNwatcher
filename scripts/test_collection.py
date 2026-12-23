"""Offline tests for source adapters and state transitions. No SDK or credentials needed."""

import datetime as dt
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fixtures import sources as f

INGEST = Path(__file__).resolve().parents[1] / "lambda" / "ingest"
sys.path.insert(0, str(INGEST))

import collection as c  # noqa: E402


def legacy_ingest():
    spec = importlib.util.spec_from_file_location("legacy_ingest", INGEST / "app.py")
    app = importlib.util.module_from_spec(spec)
    env = {key: "test" for key in ("WARN_CA_URL", "RAW_BUCKET_NAME", "SOURCE_STATE_TABLE",
                                  "NOTICES_TABLE", "NEW_NOTICE_TOPIC_ARN")}
    with patch.dict(os.environ, env), patch.dict(sys.modules, {
        "boto3": Mock(), "boto3.dynamodb.types": Mock(), "botocore": Mock(), "botocore.exceptions": Mock(ClientError=RuntimeError),
    }):
        spec.loader.exec_module(app)
    return app


class LegacyCalifornia(unittest.TestCase):
    def test_detailed_sheet_and_existing_id(self):
        data = f.workbook(
            ("Employer", "City", "County", "Number of Employees", "Notice Date", "Layoff Date"),
            [("Acme &amp; Sons", "Los Angeles", "Los Angeles", "120", dt.date(2026, 1, 14), "2/15/26")],
        )
        parsed, = legacy_ingest().parse_ca_xlsx(data)
        self.assertEqual("Acme & Sons", parsed["company"])
        self.assertEqual("2026-01-14", parsed["notice_date"])
        self.assertEqual("2026-02-15", parsed["effective_date"])
        self.assertEqual(120, parsed["employees_affected"])
        self.assertIsNone(parsed["notice_type"])
        self.assertEqual("1272ed34ea1598463ab48b0a406564a01d3f4552b9c4da84ab4efefc055bae17",
                         parsed["notice_id"])

    def test_edd_layout(self):
        parsed, = legacy_ingest().parse_ca_xlsx(f.workbook())
        self.assertEqual("Los Angeles County", parsed["county"])
        self.assertIsNone(parsed["city"])
        self.assertEqual("2026-10-15", parsed["effective_date"])
        self.assertEqual(120, parsed["employees_affected"])

    def test_legacy_guard_never_writes_or_dispatches_invalid_data(self):
        app = legacy_ingest()
        app.fetch_head = Mock(return_value=("changed", None))
        app.get_source_state = Mock(return_value={"validated_at": "past", "row_count": 2})
        app.download = Mock(return_value=f.workbook())
        app.upload_to_s3 = Mock()
        app.put_notice_if_new = Mock()
        app.emit_new_notice_event = Mock()
        with self.assertRaises(ValueError):
            app.handler({}, None)
        app.upload_to_s3.assert_called_once()
        app.put_notice_if_new.assert_not_called()
        app.source_state_table.put_item.assert_not_called()
        app.emit_new_notice_event.assert_not_called()

    def test_legacy_first_import_migration_replay_and_existing_checkpoint(self):
        app = legacy_ingest()
        app.fetch_head = Mock(return_value=("tag", None))
        app.download = Mock(return_value=f.workbook())
        app.upload_to_s3 = Mock(return_value="raw/key")
        app.notices_table = Mock()
        app.emit_new_notice_event = Mock()
        for previous, event in [({}, {}), ({"etag": "old"}, {"replay": True}),
                                ({"etag": "old"}, {"migration": True}), ({"period": 2025}, {})]:
            app.get_source_state = Mock(return_value=previous)
            app.handler(event, None)
            app.emit_new_notice_event.assert_not_called()
        app.get_source_state = Mock(return_value={"etag": "old"})
        app.handler({}, None)
        app.emit_new_notice_event.assert_called_once()
        validated = app.source_state_table.put_item.call_args.kwargs["Item"]
        self.assertEqual("2026-08-13", validated["newest_notice_date"])
        self.assertEqual(validated["validated_at"], validated["last_success"])
        app.get_source_state.return_value = validated
        self.assertEqual("skipped", app.handler({}, None)["status"])
        self.assertEqual(validated["last_change"], app.source_state_table.put_item.call_args.kwargs["Item"]["last_change"])
        with patch.dict(os.environ, ALERT_STATES=""):
            app.handler({"force": True}, None)
        self.assertEqual(1, app.emit_new_notice_event.call_count)
        self.assertTrue(app.should_download({"etag": "tag"}, "tag", None))
        self.assertTrue(app.should_download(validated, None, None))


def fixture_with(responses):
    def fetch(url, timeout):
        return responses[url] if url in responses else f.fixture_fetch(url, timeout)
    return fetch


def nc_rows(rows, header=f.NC_HEADER):
    return fixture_with({f.NC_FILE: (header + rows).encode()})


def ca_row(**overrides):
    values = list(f.CA_ROW)
    for key, value in overrides.items():
        values[{"count": 6, "notice": 1, "processed": 2, "effective": 3, "company": 4, "kind": 5}[key]] = value
    return values


def ca_rows(*rows):
    return fixture_with({f.CA_FILE: f.workbook(rows=rows)})


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.store = c.Store()
        self.later = f.NOW + dt.timedelta(minutes=10)

    def check(self, state="NC", fetch=f.fixture_fetch, now=f.NOW, **options):
        return c.collect(state, self.store, fetch=fetch, now=now, **options)

    def only(self):
        notice, = self.store.notices.values()
        return notice

    def test_alabama_early_success_covers_only_its_central_calendar_day(self):
        from state_feeds import sources

        source = sources({"AL"})["AL"]
        health = self.store.health["AL"] = {"last_success": "2026-12-23T06:04:11+00:00"}

        def status(when):
            return c.public_health("AL", self.store, dt.datetime.fromisoformat(when), source=source)["status"]

        # The 00:04 Central import consumes the day's single allowed request.
        self.assertEqual("healthy", status("2026-12-23T18:11:00+00:00"))
        self.assertEqual("healthy", status("2026-12-24T17:10:00+00:00"))
        self.assertEqual("overdue", status("2026-12-24T17:10:01+00:00"))

        # Same UTC date, but 23:59 Central belongs to the preceding day.
        health["last_success"] = "2026-12-23T05:59:00+00:00"
        self.assertEqual("overdue", status("2026-12-23T18:11:00+00:00"))
        health.clear()
        health.update(last_attempt="2026-12-23T06:04:11+00:00", failures=1)
        self.assertEqual("overdue", status("2026-12-23T18:11:00+00:00"))

    def test_baseline_and_unchanged_checks(self):
        for state in ("CA", "NC"):
            self.assertEqual([], self.check(state, simulate=True))
            self.assertEqual([], self.check(state, now=self.later, simulate=True))
            status = c.public_health(state, self.store, self.later)
            self.assertEqual("healthy", status["status"])
            self.assertEqual(self.later.isoformat(), status["last_success"])
            self.assertEqual(f.NOW.isoformat(), status["last_change"])
            self.assertEqual("overdue", c.public_health(state, self.store, f.NOW + dt.timedelta(days=8))["status"])
        self.assertEqual(2, len(self.store.notices))
        for item in self.store.notices.values():
            self.assertIn(item["raw_key"], self.store.raw)
            self.assertEqual(1, item["revision"])
            self.assertEqual(f.NOW.isoformat(), item["first_seen_at"])

    def test_nc_aggregate_and_revision(self):
        self.check()
        original = self.only()
        self.assertEqual("202600014", original["source_notice_number"])
        self.assertEqual("Lowe's Companies, Inc.", original["company"])
        self.assertEqual("2026-02-13", original["received_date"])
        self.assertEqual("2026-05-01", original["effective_date"])
        self.assertEqual(f.NC_ANNUAL, original["source_url"])
        self.assertEqual(227, original["employees_affected"])
        self.assertEqual([("Charlotte", 49), ("Mooresville", 178)],
                         [(s["city"], s["employees_affected"]) for s in original["worksites"]])
        update, = self.check(fetch=f.revised_fetch, now=self.later, simulate=True)
        self.assertEqual(original["notice_id"], update["notice_id"])
        self.assertEqual(original["first_seen_at"], update["first_seen_at"])
        self.assertNotEqual(original["fingerprint"], update["fingerprint"])
        self.assertEqual({"before": 227, "after": 229}, update["changed_fields"]["employees_affected"])
        self.assertEqual(2, update["revision"])
        self.assertEqual([], self.check(fetch=f.revised_fetch, now=self.later, simulate=True))
        self.assertEqual([original, update], self.store.history[original["notice_id"]])

    def test_dry_run_and_replay(self):
        self.check()
        self.assertEqual([], self.check(fetch=f.revised_fetch))
        current = self.only()
        self.assertEqual([], self.check(simulate=True, replay=True))
        self.assertEqual(current, self.only())
        self.assertEqual([], self.check(fetch=f.revised_fetch, simulate=True))

    def test_distinct_numbers_same_day_and_duplicate_sites(self):
        self.check()
        self.assertEqual([], self.check(fetch=nc_rows(f.NC_ROWS * 2), simulate=True))
        self.assertEqual(227, self.only()["employees_affected"])
        rows = f.NC_ROWS + f.NC_ROWS.replace("202600014", "202600015")
        addition, = self.check(fetch=nc_rows(rows), simulate=True)
        self.assertEqual("202600015", addition["source_notice_number"])
        self.assertEqual(2, len(self.store.notices))

    def test_total_repeated_across_locations_is_never_summed(self):
        header = f.NC_HEADER.replace("Number affected at this location", "Company total")
        rows = f.NC_ROWS.replace(",49,", ",227,").replace(",178,", ",227,")
        self.check(fetch=nc_rows(rows, header))
        self.assertEqual("company", self.only()["count_scope"])
        self.assertEqual(227, self.only()["employees_affected"])
        self.assertTrue(all(s["employees_affected"] is None for s in self.only()["worksites"]))

    def test_unknown_does_not_become_zero_or_a_partial_sum(self):
        self.check(fetch=nc_rows(f.NC_ROWS.replace(",49,", ",,")))
        self.assertIsNone(self.only()["employees_affected"])
        self.assertIsNone(self.only()["worksites"][0]["employees_affected"])

    def test_duplicate_location_with_conflicting_counts_requires_review(self):
        self.check(fetch=nc_rows(f.NC_ROWS + f.NC_ROWS.replace(",49,", ",50,")))
        self.assertTrue(self.store.review)
        self.assertFalse(self.store.notices)
        self.assertFalse(self.store.checkpoints)

    def test_bad_inputs_keep_last_good_checkpoint_and_history(self):
        self.check()
        self.check("CA")
        checkpoints = self.store.checkpoints.copy()
        notices = self.store.notices.copy()
        for url, data in [
            (f.NC_PAGE, b"Maintenance"),
            (f.NC_FILE, b"not a report"),
            (f.NC_FILE, f.NC_HEADER.encode()),
            (f.NC_FILE, (f.NC_HEADER + f.NC_ROWS[:-4]).encode()),
            (f.NC_FILE, (f.NC_HEADER + f.NC_ROWS[:-18]).encode()),
            (f.NC_FILE, (f.NC_HEADER + f.NC_ROWS.splitlines()[0]).encode()),
            (f.NC_FILE, (f.NC_HEADER + f.NC_ROWS.replace('Layoff', 'Withdrawn', 1)).encode()),
            (f.CA_FILE, b"maintenance"),
            (f.CA_FILE, f.workbook(rows=[])),
            (f.CA_FILE, f.workbook(header=("Company", "Notice Date"), rows=[("Example", "3/19/26")])),
            (f.CA_FILE, f.workbook(title="Table spans cells A2 through I4.")),
        ]:
            state = "CA" if url == f.CA_FILE else "NC"
            with self.subTest(url=url, size=len(data)):
                self.assertEqual([], self.check(state, fixture_with({url: data}), self.later, simulate=True))
                self.assertEqual(checkpoints, self.store.checkpoints)
                self.assertEqual(notices, self.store.notices)
                status = c.public_health(state, self.store, self.later)
                self.assertNotEqual("healthy", status["status"])
                self.assertEqual(f.NOW.isoformat(), status["last_success"])
                self.assertEqual(self.later.isoformat(), status["last_attempt"])
                self.assertNotIn("error", status)
        self.assertIn(b"maintenance", self.store.raw.values())
        for state in c.SOURCES:
            self.assertEqual("failing", c.public_health(state, self.store, self.later)["status"])
            self.check(state, now=self.later)
            self.assertEqual("healthy", c.public_health(state, self.store, self.later)["status"])

    def test_annual_table_row_count_blocks_truncated_first_export(self):
        table = b"<tbody>" + b"<tr><td>row</td></tr>" * 3 + b"</tbody>"
        self.check(fetch=fixture_with({f.NC_ANNUAL: table + f.fixture_fetch(f.NC_ANNUAL, 10)}))
        self.assertFalse(self.store.checkpoints)

    def test_explicit_withdrawal_and_missing_row(self):
        self.assertEqual("withdrawn", c._status("Notice Withdrawn"))
        self.assertEqual("withdrawn", c._status("WARN Notice Rescinded"))
        with self.assertRaises(ValueError):
            c._status("Notice not withdrawn")
        self.check()
        self.check(fetch=nc_rows(f.NC_ROWS.replace("202600014", "202600015")))
        self.assertEqual("filed", self.store.notices["NC-202600014"]["status"])
        withdrawn, = self.check(fetch=nc_rows(f.NC_ROWS.replace("Layoff", "Withdrawn")), simulate=True)
        self.assertEqual("withdrawn", withdrawn["status"])
        self.assertEqual(2, withdrawn["revision"])

    def test_january_discovery_keeps_prior_year_and_silences_new_baseline(self):
        self.check()
        annual = f.NC_ANNUAL.replace("2026", "2027")
        export = f.NC_FILE.replace("sample", "changed")
        responses = {
            f.NC_PAGE: f'<a href="{annual}">2027 WARN Notice Summary Report</a>'.encode(),
            annual: f'<a href="{export}">Export Table Data</a>'.encode(),
            export: (f.NC_HEADER + f.NC_ROWS.replace("2026", "2027")).encode(),
            f.NC_FILE: f.revised_fetch(f.NC_FILE, 10),
        }
        jan = dt.datetime(2027, 1, 20, tzinfo=dt.timezone.utc)
        change, = self.check(fetch=fixture_with(responses), now=jan, simulate=True)
        self.assertEqual("202600014", change["source_notice_number"])
        self.assertEqual(2, len(self.store.notices))
        self.assertEqual({2026, 2027}, set(self.store.checkpoints["NC"]))
        previous = self.store.checkpoints["NC"]
        responses[export] = b"<html>Down</html>"
        responses[f.NC_FILE] = f.fixture_fetch(f.NC_FILE, 10)
        self.assertEqual([], self.check(fetch=fixture_with(responses), now=jan, simulate=True))
        self.assertEqual(previous, self.store.checkpoints["NC"])
        self.assertEqual(229, self.store.notices[change["notice_id"]]["employees_affected"])

    def test_ca_date_count_and_legacy_id(self):
        self.check("CA")
        original = self.only()
        self.assertEqual("2026-08-14", original["processed_date"])
        self.assertIsNone(original["received_date"])
        self.assertEqual("Layoff Permanent", original["notice_type"])
        for revision, fetch in enumerate((ca_rows(ca_row(count=121)),
                                          ca_rows(ca_row(count=121, effective="11/15/26"))), start=2):
            update, = self.check("CA", fetch, self.later, simulate=True)
            self.assertEqual(original["notice_id"], update["notice_id"])
            self.assertEqual(revision, update["revision"])
            self.assertEqual(update, self.only())

    def test_ca_ambiguous_replacement_requires_review(self):
        self.check("CA")
        original = self.only()
        checkpoint = self.store.checkpoints["CA"]
        ambiguous = ca_row(notice="09/12/2026", effective="12/12/2026")
        self.assertEqual([], self.check("CA", ca_rows(ambiguous), self.later, simulate=True))
        self.assertEqual(original, self.only())
        self.assertTrue(self.store.review)
        self.assertEqual(checkpoint, self.store.checkpoints["CA"])
        self.assertEqual(1, self.store.health["CA"]["failures"])

    def test_ca_type_correction_keeps_id_and_history(self):
        self.check("CA")
        original = self.only()
        changed, = self.check("CA", ca_rows(ca_row(kind="Closure Temporary")), self.later, simulate=True)
        self.assertEqual(original["notice_id"], changed["notice_id"])
        self.assertEqual(2, changed["revision"])
        self.assertEqual({"before": "Layoff Permanent", "after": "Closure Temporary"},
                         changed["changed_fields"]["notice_type"])

    def test_ca_legacy_collision_retained_for_review_without_overwrite(self):
        other_site = ca_row()
        other_site[7] = "2 Example Ave"
        self.check("CA", ca_rows(f.CA_ROW, other_site, ca_row(company="Other")))
        self.assertTrue(self.store.review)
        self.assertEqual("Other", self.only()["company"])

    def test_ca_unknown_count_and_explicit_withdrawal(self):
        self.check("CA", ca_rows(ca_row(count="Unknown")))
        self.assertIsNone(self.only()["employees_affected"])
        changed, = self.check("CA", ca_rows(ca_row(count="Unknown", kind="Rescinded")), simulate=True)
        self.assertEqual("withdrawn", changed["status"])

    def test_ca_fiscal_rollover_cannot_merge_or_send_new_baseline(self):
        self.check("CA", ca_rows(ca_row(), ca_row(company="Other")))
        self.check("CA", now=self.later)
        self.assertEqual(1, self.store.health["CA"]["failures"])
        next_year = ca_row(count=10, processed="07/02/2027")
        self.assertEqual([], self.check("CA", ca_rows(next_year), simulate=True))
        self.assertEqual(3, len(self.store.notices))
        self.assertEqual(2027, self.store.checkpoints["CA"]["period"])

    def test_timeouts_retry_per_source_without_affecting_other_source(self):
        fetch = Mock(side_effect=TimeoutError())
        self.check("CA", fetch)
        self.assertEqual(c.SOURCES["CA"].retries + 1, fetch.call_count)
        fetch.assert_called_with(f.CA_FILE, c.SOURCES["CA"].timeout)
        self.check()
        self.assertNotIn("CA", self.store.checkpoints)
        self.assertEqual("NC", self.only()["state"])
        self.assertNotEqual(c.next_check("CA", f.NOW), c.next_check("NC", f.NOW))

    def test_off_origin_urls_and_redirects_never_fetched(self):
        html = b'<a href="https://not.example.invalid/input.csv">Export Table Data</a>'
        fetch = Mock(wraps=fixture_with({f.NC_ANNUAL: html}))
        self.check(fetch=fetch)
        self.assertEqual(2, fetch.call_count)
        self.assertFalse(self.store.checkpoints)
        with patch("collection.requests.get") as get:
            with self.assertRaises(ValueError):
                c.public_fetch(f.CA_FILE, 1)
            get.assert_not_called()
            response = get.return_value.__enter__.return_value
            response.is_redirect = True
            response.headers = {"Location": "https://files.nc.gov.example.invalid/commerce/foo.csv"}
            with self.assertRaises(ValueError):
                c.public_fetch(f.NC_FILE, 1)
            self.assertEqual(1, get.call_count)


if __name__ == "__main__":
    unittest.main()
