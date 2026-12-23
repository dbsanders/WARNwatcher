"""Run all local adapter boundaries offline, including storage failures and replay."""

from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock
import json
import sys
import unittest

import requests

import review_states as cli
from fixtures import sources as fixtures
from states import reader, trial, common
from states.registry import TRIALS
import collection
import pipeline

NOW = datetime(2026, 12, 22, 18, tzinfo=timezone.utc)

# Test the actual alert formatter without requiring an AWS SDK in the trial environment.
with patch.object(sys, "path", [str(cli.ROOT / "lambda"), *sys.path]), \
        patch.dict("sys.modules", {"botocore.exceptions": Mock(ClientError=RuntimeError)}):
    notice_label = run_path(str(cli.ROOT / "lambda" / "monitoring.py"))["notice_label"]


def sample(**fields):
    return common.record(**{"company": "Example", "employees_affected": 40,
                            "notice_date": "2026-10-01", "effective_date": "2026-12-01", **fields})


class StateTrialTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.backend = cli.FileBackend(self.root / "review-v1")

    def test_registry_keeps_50_states_separate_from_alert_availability(self):
        catalog = list(cli.catalog())
        self.assertEqual(50, len(catalog))
        self.assertEqual(set(collection.JURISDICTIONS) - {"DC"}, {r["state"] for r in catalog})
        self.assertEqual({"CA", "NC"}, set(collection.SOURCES))
        self.assertEqual({"CA", "NC", "AL", "IA", "TX"}, set(collection.ADAPTERS))
        self.assertEqual(46, len(TRIALS))
        self.assertEqual({"NH", "WY"}, {r["state"] for r in catalog if r["mode"] == "no-list"})
        self.assertEqual(Counter(public=34, file=13, browser=1, **{"no-list": 2}),
                         Counter(r["mode"] for r in catalog))
        self.assertRaises(ValueError, pipeline.run, "DE", self.backend, fetch=None, now=NOW)
        self.assertRaises(ValueError, self.backend.read, "../private")

    def test_maintenance_page_fails_all_adapters_without_creating_an_initial_baseline(self):
        for code in sorted(TRIALS):
            with self.subTest(code=code):
                result = cli.run(code, self.backend, now=NOW, fetch=lambda *a, **kw: b"<html>Offline</html>")
                self.assertEqual(result["status"], "failed")
                self.assertNotIn("head", self.backend.read(code))

    def simulate(self, rows, code="DE", *, now=NOW, content=None, replay=False):
        def collect(state, get, year):
            get(TRIALS[state].url)
            return rows
        content = content or json.dumps(rows, sort_keys=True).encode()
        with patch.object(TRIALS[code].module, "collect", collect):
            return cli.run(code, self.backend, now=now, replay=replay, fetch=lambda *a, **kw: content)

    def snapshot(self, code="DE"):
        return pipeline.restore(code, self.backend, self.backend.read(code))

    def test_correction_and_replay_preserve_original_identity_and_prior_good_copy(self):
        self.assertEqual(1, self.simulate([sample(), sample()])["filings"])
        before, = self.snapshot().notices.values()
        key = before["notice_id"]
        revised = sample(effective_date="2026-12-10", employees_affected=41)
        self.simulate([revised, revised])
        self.simulate([revised, revised])
        self.assertEqual(2, self.snapshot().notices[key]["revision"])
        revised.update(employees_affected=None)
        self.simulate([revised, revised])
        self.assertEqual(3, self.snapshot().notices[key]["revision"])
        self.assertIsNone(self.snapshot().notices[key]["employees_affected"])
        previous = self.backend.read("DE")
        result = self.simulate([revised], replay=True)
        self.assertEqual(("failed", "ValueError"), (result["status"], result["error"]))
        self.assertEqual(previous, self.backend.read("DE"))
        self.assertEqual("failed", self.simulate([revised])["status"])
        self.assertEqual(previous["head"], self.backend.read("DE")["head"])

    def test_competing_corrections_and_reassigned_identifiers_are_isolated(self):
        item = sample(key="ID")
        result = self.simulate([item, sample(key="2"), sample(key="2", employees_affected=12)])
        self.assertEqual((1, 2), (result["filings"], result["review"]))
        result = self.simulate([sample(company="New", key="ID"), sample(key="3"), sample(key="4")])
        self.assertEqual((3, 1), (result["filings"], result["review"]))
        self.assertNotIn("New", {r["company"] for r in self.snapshot().notices.values()})

    def test_distinct_sites_and_rolling_year(self):
        old = [sample(source_location=name) for name in ("East", "West")]
        self.assertEqual(2, self.simulate(old)["filings"])
        self.assertEqual("failed", self.simulate(old[:1])["status"])
        result = self.simulate([sample(notice_date="2027-01-01", effective_date="2027-02-01",
                                       source_location="East")], now=NOW+timedelta(days=24))
        self.assertEqual((3, 0), (result["filings"], result["review"]))
        self.assertEqual("failed", self.simulate(old)["status"])

    def test_precise_types_only_and_no_withdrawal_by_negation(self):
        self.assertTrue(sample(status="not rescinded")["review_reason"])
        self.assertEqual("filed", sample(status="not rescinded")["status"])
        item = sample(key="1", status="Rescinded", notice_type="Plant Closing")
        self.simulate([item])
        row, = self.snapshot().notices.values()
        self.assertEqual(("Closure", "Plant Closing", "withdrawn"),
                         (row["notice_type"], row["reported_type"], row["status"]))
        for value in (-1, "200+", "4,7", "2-4", True, float("nan")):
            self.assertRaises(ValueError, common.number, value)
        self.assertEqual(1224, common.number("1,224"))
        self.assertIsNone(common.number("Not reported"))

    def test_explicit_agency_labels_keep_source_wording_and_duration(self):
        cases = [
            ("OR", "Permanent closure", "Permanent site closure"),
            ("OR", "Large Layoff - 10 or more workers", "Layoff"),
            ("OR", "Small Layoff 1 – 10 workers", "Layoff"),
            ("OR", "Temporary Layoff", "Temporary layoff"),
            ("PA", "Permanent Layoff", "Permanent layoff"),
            ("PA", "TEMPORARY SITE CLOSING", "Temporary site closure"),
            ("PA", "Plant Closure Permanent", "Permanent site closure"),
            ("MD", "Mass Layoff - Temporary", "Temporary layoff"),
            ("MD", "Mass Layoff - No Recall", "Layoff"),
            ("MD", "Mass Layoff- No Recall", "Layoff"),
            ("MD", "Mass-Layoff - No Recall", "Layoff"),
        ]
        for code, text, label in cases:
            with self.subTest(text=text):
                raw = sample(notice_type=text, classification="unconfirmed")
                prepared = trial._prepare(TRIALS[code], raw)
                self.assertEqual(text, prepared["reported_type"])
                self.assertEqual(text, raw["notice_type"])
                self.assertEqual("unconfirmed", prepared["classification"])
                self.assertEqual(label, notice_label(prepared))
                self.assertEqual(label.split()[0] if " " in label else None, prepared["layoff_type"])
        source = sample(notice_type="Temporary Layoff", layoff_type="temporary", reported_type="Temporary mass layoff")
        prepared = trial._prepare(TRIALS["OR"], source)
        self.assertEqual("Temporary mass layoff", prepared["reported_type"])
        self.assertNotIn("review_reason", prepared)

    def test_no_label_from_reductions_negations_or_free_text(self):
        for text in (None, "Permanent Reduction", "Transfer", "Temporary Furlough", "Workforce Reduction",
                     "No plant closure", "Layoff / Closure", "Closing may be permanent",
                     "Mass Layoff - No Recall Note: Temporary, may become permanent"):
            with self.subTest(text=text):
                raw = sample(notice_type=text, layoff_type="Permanent")
                prepared = trial._prepare(TRIALS["OR"], raw)
                self.assertIsNone(notice_label(prepared))
                self.assertEqual(text, prepared["notice_type"])

    def test_conflicting_duration_is_held_before_it_can_replace_a_valid_notice(self):
        valid = sample(key="1", notice_type="Permanent closure")
        unchanged = sample(key="2", notice_type="Temporary Layoff")
        self.simulate([valid, unchanged], "OR")
        before = self.snapshot("OR").notices
        conflict = sample(key="1", notice_type="Temporary closure", layoff_type="Permanent")
        result = self.simulate([conflict, unchanged, sample(key="3", notice_type="Permanent Layoff Temporary"),
                                sample(key="4", notice_type="Layoff Permanent", layoff_type="Temporary")], "OR")
        self.assertEqual((2, 3), (result["filings"], result["review"]))
        self.assertEqual(before, self.snapshot("OR").notices)

    def test_reject_private_or_off_origin_attribution(self):
        for value in (TRIALS["DE"].url + "?token=secret", "https://example.com/doc",
                      "http://joblink.delaware.gov", "https://a@joblink.delaware.gov"):
            self.assertEqual("failed", self.simulate([sample(source_url=value)])["status"])

    def test_files_replay_offline_and_reject_damage(self):
        source = self.root / "export.csv"
        source.write_bytes(b"Company,Date Received,City/County,Potential Number Affected,Layoff Date(s),Notice ID\n"
                           b"Company,06/04/2026,Town,120,07/01/2026,OH65\n")
        args = ["--directory", str(self.root), "--state", "OH"]
        with patch("requests.sessions.Session.request", side_effect=AssertionError), patch("builtins.print"):
            self.assertEqual(0, cli.main(args + ["--file", str(source), "--now", NOW.isoformat()]))
            saved = self.backend.read("OH")
            self.assertEqual(0, cli.main(args + ["--cached"]))
            checkpoint = self.snapshot("OH").checkpoints["OH"]["digest"]
            self.backend._object(f"collection/v1/OH/raw/{checkpoint}").write_bytes(b"wrong")
            self.assertEqual(1, cli.main(args + ["--cached"]))
            self.assertEqual(saved, self.backend.read("OH"))

    def test_raw_output_never_reaches_a_public_directory_or_redirected_archive(self):
        project = self.root / "project"
        public = project / "frontend"
        public.mkdir(parents=True)
        alias = self.root / "alias"
        alias.symlink_to(public, target_is_directory=True)
        with patch.object(cli, "ROOT", project), patch("builtins.print"), patch("requests.Session") as session:
            for directory in (public, alias, project / "lambda", project / "build" / ".." / "frontend"):
                args = ["--state", "NC", "--directory", str(directory), "--public-check"]
                self.assertEqual(1, cli.main(args))
            session.assert_not_called()
            self.assertFalse((public / "review-v1").exists())
            private = project / "build" / "ok"
            self.assertIsInstance(cli._backend(private, "NC"), cli.FileBackend)
            for part in ("review-v1", "review-v1/objects", "review-v1/states", "review-v1/states/NC.json"):
                target = project / "build" / "bad" / part
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(public, target_is_directory=True)
                self.assertRaises(ValueError, cli._backend, project / "build" / "bad", "NC")
                target.unlink()
            (project / "build" / "agency-checks").symlink_to(public, target_is_directory=True)
            self.assertRaises(ValueError, cli._reserve_alabama, NOW)
            self.assertEqual([], list(public.iterdir()))

    def test_oklahoma_requires_preflight_only_on_live_browser_requests(self):
        args = ["--directory", str(self.root), "--state", "OK"]
        content = json.dumps({
            "headers": ["Employer", "City", "Zip Code", "Local Workforce Board", "Notice Date", "Notice Type"],
            "total": 1, "rows": [["ref", "Example", "Town", "12345", "Local", "2026-01-01", "Plant Closing"]],
        }).encode()
        source = self.root / "ok.json"
        source.write_bytes(content)
        with patch("builtins.print"), patch.object(reader.time, "sleep"), patch.object(cli, "datetime") as clock, \
                patch("requests.sessions.Session.request") as request, patch("subprocess.run") as browser:
            clock.now.return_value = NOW
            request.return_value = ReaderTests.response(content=b"User-agent: *\nDisallow: /Participants")
            self.assertEqual(1, cli.main(args + ["--public-check"]))
            browser.assert_not_called()
            self.assertEqual("https://www.employoklahoma.gov/robots.txt", request.call_args.args[1])
            request.return_value = ReaderTests.response(content=b"User-agent: *\nCrawl-delay: 3")
            browser.return_value.stdout = content
            self.assertEqual(0, cli.main(args + ["--public-check"]))
            self.assertEqual("3.0", browser.call_args.args[0][-1])
            browser.reset_mock()
            request.reset_mock()
            self.assertEqual(0, cli.main(args + ["--file", str(source)]))
            self.assertEqual(0, cli.main(args + ["--cached"]))
            browser.assert_not_called()
            request.assert_not_called()

    def test_nc_trial_checks_both_host_policies_without_using_default_http_session(self):
        args = ["--directory", str(self.root), "--state", "NC", "--public-check"]
        policy = b"User-agent: *\nAllow: /"
        data = [policy, fixtures.fixture_fetch(fixtures.NC_PAGE, 10), fixtures.fixture_fetch(fixtures.NC_ANNUAL, 10),
                policy, fixtures.fixture_fetch(fixtures.NC_FILE, 10)]
        with patch("builtins.print"), patch.object(reader.time, "sleep"), patch.object(cli, "datetime") as clock, \
                patch("requests.sessions.Session.request", autospec=True) as request, \
                patch.object(collection, "public_fetch", side_effect=AssertionError("unscoped fetch")):
            clock.now.return_value = NOW
            request.side_effect = [ReaderTests.response(content=body) for body in data]
            self.assertEqual(0, cli.main(args))
            self.assertEqual(["https://www.commerce.nc.gov/robots.txt", fixtures.NC_PAGE, fixtures.NC_ANNUAL,
                              "https://files.nc.gov/robots.txt", fixtures.NC_FILE],
                             [call.args[2] for call in request.call_args_list])
            self.assertTrue(all(not call.args[0].trust_env for call in request.call_args_list))

    def test_hashed_request_keys_drop_sensitive_form_parameters_and_share_bodies(self):
        adapter = TRIALS["GA"]
        form = next(iter(adapter.forms))

        def example(state, get, year):
            for _ in range(2):
                get(form, data={"nonce": "not-in-the-manifest"})
            return [sample()]

        fetch = Mock(return_value=b"data")
        with patch.object(adapter.module, "collect", example):
            result = cli.run("GA", self.backend, now=NOW, fetch=fetch)
        self.assertEqual(1, result["requests"])
        self.assertEqual(1, fetch.call_count)
        raw = self.snapshot("GA").checkpoints["GA"]["digest"]
        manifest = self.backend.get(f"collection/v1/GA/raw/{raw}")
        self.assertNotIn(b"nonce", manifest)
        self.assertNotIn(b"not-in-the-manifest", manifest)
        self.assertEqual(b"data", cli._cached(self.backend, "GA")(form, data={"nonce": "not-in-the-manifest"}))

    def test_daily_guard_and_file_modes(self):
        with patch.object(cli, "ROOT", self.root):
            cli._reserve_alabama(NOW)
            self.assertRaises(FileExistsError, cli._reserve_alabama, NOW)
            cli._reserve_alabama(NOW + timedelta(days=1))
        for code in ("CA", "CO", "HI", "TN", "MI"):
            with self.assertRaises(SystemExit), patch("sys.stderr"):
                cli.main(["--state", code, "--public-check"])
        self.assertRaises(ValueError, cli._browser, TRIALS["DE"].url)


class ReaderTests(unittest.TestCase):
    @staticmethod
    def response(status=200, content=b"", **headers):
        resp = requests.Response()
        resp.status_code = status
        resp._content = content
        resp._content_consumed = True
        resp.headers.update(headers)
        return resp

    def read(self, code, responses, *, form=False):
        cfg = TRIALS[code]
        self.session = requests.Session()
        self.session.request = Mock(side_effect=responses)
        client = reader.Reader(cfg, self.session)
        self.assertFalse(self.session.trust_env)
        with patch.object(reader.time, "sleep"):
            return client(next(iter(cfg.forms)), {"page": 1}) if form else client(cfg.url)

    def test_robots_policy_disallow_wildcards_and_repeated_groups(self):
        rules, delay = reader._policy(b"User-agent: *\nUser-agent: other\nDisallow: /path/*/end$\n"
                                      b"User-agent: *\nDisallow: /wp-admin/\nAllow: /wp-admin/admin-ajax.php\n"
                                      b"Crawl-delay: 2.5")
        self.assertFalse(rules("https://example.org/path/x/end"))
        self.assertTrue(rules("https://example.org/path/x/end/tail"))
        self.assertFalse(rules("https://example.org/wp-admin/b"))
        self.assertTrue(rules("https://example.org/wp-admin/admin-ajax.php?q=x"))
        self.assertEqual(delay, 2.5)
        for data in (b"User-agent: *\nDisallow: /", b"<html>verify</html>"):
            self.assertRaises(ValueError, self.read, "DE", [self.response(content=data)])
            self.assertEqual(1, self.session.request.call_count)

    def test_specific_policy_blocks_wildcard_allow_and_rejects_text_outages(self):
        policy = (b"User-agent: *\nAllow: /special/\nUser-agent: WARNwatcher\nDisallow: /\n"
                  b"User-Agent: warnwatcher\nAllow: /special/public/")
        allowed, _ = reader._policy(policy)
        self.assertFalse(allowed("https://example.invalid/special/file.csv"))
        self.assertTrue(allowed("https://example.invalid/special/public/file.csv"))
        for invalid in (b"Access denied", b"Sorry: try again", b"User-agent: *\nCrawl-delay: inf",
                        b"<html>\nUser-agent: *\nAllow: /\n</html>", b"Disallow: /"):
            self.assertRaises(ValueError, reader._policy, invalid)
        _, delay = reader._policy(b"Crawl-delay: 10\nUser-agent: *\nDisallow:")
        self.assertEqual(10, delay)
        allowed, _ = reader._policy(b"\xef\xbb\xbf<begin content>\nUser-Agent: *\nDisallow: /hidden/\n<end content>")
        self.assertFalse(allowed("https://example.invalid/hidden/file.csv"))

    def test_nc_preserves_url_restrictions_and_does_not_retry_twice(self):
        session = requests.Session()
        self.addCleanup(session.close)
        session.request = Mock(side_effect=[self.response(404), self.response(503),
                                            self.response(302, Location="/unreviewed")])
        fetch = reader.north_carolina(session)
        timeout = collection.SOURCES["NC"].timeout
        with patch.object(reader.time, "sleep"):
            self.assertRaises(requests.HTTPError, fetch, fixtures.NC_PAGE, timeout)
            self.assertEqual(2, session.request.call_count)
            self.assertRaises(ValueError, fetch, fixtures.NC_PAGE, timeout)
            self.assertRaises(ValueError, fetch, fixtures.CA_FILE, timeout)
            self.assertEqual(3, session.request.call_count)

    def test_request_budget_counts_redirects_and_retries(self):
        for response in (self.response(302, Location="/again"), self.response(503)):
            with requests.Session() as session, patch.object(reader.time, "sleep"):
                session.request = Mock(side_effect=[self.response(404), response])
                cfg = replace(TRIALS["DE"], request_limit=1)
                self.assertRaises(ValueError, reader.Reader(cfg, session), cfg.url)
                self.assertEqual(2, session.request.call_count)

    def test_bounded_transient_retry_no_form_alabama_or_rate_limit_repeat(self):
        self.assertEqual(b"ok", self.read("AZ", [self.response(404), self.response(503),
                                                 self.response(content=b"ok")]))
        for code, status, form in [("AL", 503, False), ("GA", 502, True), ("DE", 429, False)]:
            self.assertRaises(requests.HTTPError, self.read, code,
                              [self.response(), self.response(status)], form=form)
            self.assertEqual(2, self.session.request.call_count)

    def test_no_unknown_redirects_or_partial_responses(self):
        for response in (self.response(302, Location="https://other.invalid/file"), self.response(206),
                         self.response(**{"Content-Range": "bytes 1-2/100"})):
            self.assertRaises(ValueError, self.read, "DE", [self.response(), response])
            self.assertEqual(2, self.session.request.call_count)
        self.assertRaises(ValueError, reader._bytes, self.response(content=b"1234"), 3)
        self.assertRaises(ValueError, reader.Reader, TRIALS["HI"], requests.Session())


if __name__ == "__main__":
    unittest.main()
