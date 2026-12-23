"""Private replay tests with synthetic source files and no agency or AWS calls."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fixtures import sources
import review_states as cli
import collection
import pipeline


class OfflineReplayTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.backend = cli.FileBackend(self.directory / "review-v1")
        for target in ("requests.sessions.Session.request", "subprocess.run", "collection.public_fetch"):
            self.enterContext(patch(target, side_effect=AssertionError("Unexpected external call")))

    def seed(self, code):
        if code == "CA":
            row = list(sources.CA_ROW)
            row[4] = "PrivateExample"
            data = sources.workbook(rows=[row, sources.CA_ROW, sources.CA_ROW])
            fetch = lambda url, timeout: data
        elif code == "NC":
            # Two annual exports, each with two worksites for a single filing.
            pages = {sources.NC_PAGE: b""}
            for year in (2025, 2026):
                page = sources.NC_PAGE + f"/annual-{year}"
                export = f"https://files.nc.gov/commerce/{year}.csv?VersionId=transient"
                pages[sources.NC_PAGE] += f'<a href="{page}">{year} WARN Summary</a>'.encode()
                pages[page] = f'<a href="{export}">Export Table Data</a>'.encode()
                rows = [f"County,{year}00001,1/12/{year},1/14/{year},5/15/{year},PrivateExample,"
                        f"Closure,Permanent,47,{site} Example Lane,Town\r\n" for site in (1, 2)]
                pages[export] = (sources.NC_HEADER + "".join(rows)).encode()
            fetch = lambda url, timeout: pages[url]
        else:
            self.assertEqual("OH", code)
            fetch = lambda url, data=None: (
                b"Company,Date Received,City/County,Potential Number Affected,Layoff Date(s),Notice ID\n"
                b"PrivateExample,06/04/2026,Town,120,07/01/2026,OH65\n")
        result = cli.run(code, self.backend, now=sources.NOW, fetch=fetch)
        self.assertEqual("ok", result["status"])
        return result

    def replay(self, code=None, *, directory=None, expected=0):
        args = ["--directory", str(directory or self.directory), "--cached"]
        args.extend(["--state", code] if code else ["--all"])
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), patch("requests.Session") as http, \
                patch.object(cli.FileBackend, "claim") as lease, patch.object(cli.FileBackend, "put") as write:
            self.assertEqual(expected, cli.main(args))
        for operation in (http, lease, write):
            operation.assert_not_called()
        self.assertEqual("", stderr.getvalue())
        for value in (str(self.directory), "PrivateExample", "https://", "transient"):
            self.assertNotIn(value, stdout.getvalue())
        return json.loads(stdout.getvalue())

    def files(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.directory.rglob("*") if p.is_file()}

    def test_reparses_unchanged_exports_and_preserves_private_history(self):
        ca = self.seed("CA")
        self.assertEqual((1, 1), (ca["filings"], ca["review"]))
        self.seed("NC")
        self.seed("OH")
        # A later outage must leave the last good data usable without clearing the failure.
        cli.run("NC", self.backend, now=sources.NOW, fetch=lambda *a: b"Maintenance")
        before = self.files()
        with patch.object(collection, "validate_ca_report", wraps=collection.validate_ca_report) as xlsx, \
                patch.object(collection.nc_csv, "parse_csv", wraps=collection.nc_csv.parse_csv) as csv:
            self.assertEqual("replay", self.replay("CA")["status"])
            nc = self.replay("NC")
            self.assertEqual(("synthetic", 2), (nc["navigation"], nc["filings"]))
            self.assertEqual(1, xlsx.call_count)
            self.assertEqual({2025, 2026}, {call.args[1] for call in csv.call_args_list})
        batch = self.replay()
        self.assertEqual((3, 4, 1), (batch["replayed"], batch["filings"], batch["review"]))
        self.assertEqual(["CA", "NC", "OH"], [result["state"] for result in batch["results"]])
        self.assertEqual(45, len(batch["missing"]))
        self.assertFalse({"NH", "WY"} & set(batch["missing"]))
        self.assertEqual(before, self.files())

    def test_damaged_or_absent_exports_fail_independently(self):
        for code in ("CA", "NC", "OH"):
            self.seed(code)
        for code in ("CA", "NC"):
            saved = pipeline.restore(code, self.backend, self.backend.read(code)).checkpoints[code]
            digest = (saved if code == "CA" else saved[2025])["digest"]
            raw = self.backend._object(f"collection/v1/{code}/raw/{digest}")
            if code == "CA":
                raw.write_bytes(b"PrivateExample")
            else:
                raw.unlink()
        before = self.files()
        result = self.replay(expected=1)
        self.assertEqual(["CA", "NC"], result["failed"])
        self.assertEqual((1, 1), (result["replayed"], result["filings"]))
        self.assertEqual(before, self.files())

    def test_changed_parser_output_or_private_diagnostics_cannot_pass(self):
        self.seed("CA")
        original = collection.validate_ca_report

        def changed(*args):
            print("PrivateExample")
            rows, metadata = original(*args)
            rows[0]["notice_type"] = "Closure"
            return rows, metadata

        with patch.object(collection, "validate_ca_report", changed):
            self.assertEqual("validation", self.replay("CA", expected=1)["error"])
        with patch.object(pipeline, "restore", side_effect=OSError("PrivateExample")):
            self.assertEqual("archive", self.replay("CA", expected=1)["error"])

    def test_missing_inputs_do_not_initialize_a_new_archive(self):
        missing = self.directory / "absent"
        self.assertEqual("missing", self.replay("NC", directory=missing, expected=1)["status"])
        result = self.replay(directory=missing, expected=1)
        self.assertEqual((0, 48), (result["replayed"], len(result["missing"])))
        self.assertFalse(missing.exists())

    def test_batch_is_offline_only_and_excludes_protected_directories(self):
        for args in (["--all", "--public-check"], ["--all", "--file", "unknown"],
                     ["--all", "--state", "NC", "--cached"]):
            with self.assertRaises(SystemExit), redirect_stderr(StringIO()):
                cli.main(args)
        project = self.directory / "mock-project"
        with patch.object(cli, "ROOT", project), patch.object(cli.FileBackend, "read") as read:
            restricted = project / "build" / "production-review" / "synthetic"
            self.assertEqual("archive", self.replay("CA", directory=restricted, expected=1)["error"])
            read.assert_not_called()


if __name__ == "__main__":
    unittest.main()
