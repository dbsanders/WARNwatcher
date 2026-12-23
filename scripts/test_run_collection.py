"""Exercise the fixture CLI across restarts with all artifacts in an isolated directory."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import run_collection as cli


class LocalCollection(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.backend = cli.FileBackend(self.directory)

    def invoke(self, *args, code=0, cold=False):
        command = ["--directory", str(self.directory), *args]
        if cold:
            result = subprocess.run([sys.executable, "-B", cli.__file__, *command],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(code, result.returncode, result.stderr or result.stdout)
            output = result.stdout
        else:
            with redirect_stdout(StringIO()) as stream, patch("requests.get", side_effect=AssertionError):
                actual = cli.main(command)
            output = stream.getvalue()
            self.assertEqual(code, actual, output)
        self.assertNotRegex(output, r"Charlotte|Lowe|Acme|https?://|\.xlsx|lease|digest")
        return json.loads(output)

    def coverage(self, *args):
        self.assertEqual(51, self.invoke("--coverage", *args)["jurisdictions"])
        data = (self.directory / "coverage.json").read_text()
        self.assertNotRegex(data, r"Charlotte|Lowe|Acme|TimeoutError|fixture://")
        return {entry["code"]: entry for entry in json.loads(data)["jurisdictions"]}

    def test_lease_blocks_concurrent_worker_and_fences_stale_owner(self):
        other = cli.FileBackend(self.directory)
        self.assertEqual({}, self.backend.claim("CA", "first", 1, 10))
        self.assertIsNone(other.claim("CA", "second", 2, 12))
        self.assertEqual({}, other.claim("NC", "independent", 2, 12))
        self.assertEqual({}, other.claim("CA", "second", 11, 20))
        self.backend.release("CA", "first")
        with self.assertRaises(RuntimeError):
            self.backend.commit("CA", "first", {"content": "stale"})
        other.commit("CA", "second", {"content": "ok"})
        other.release("CA", "second")
        self.assertEqual({"content": "ok"}, self.backend.read("CA"))
        self.assertEqual({"content": "ok"}, self.backend.claim("CA", "next", 12, 22))
        self.backend.release("CA", "next")
        self.assertEqual({"content": "ok"}, other.read("CA"))

    def test_worker_invoked_in_another_process_observes_the_lease(self):
        now = int(cli.sources.NOW.timestamp())
        self.backend.claim("NC", "first", now, now + 180)
        self.assertEqual("busy", self.invoke("--state", "NC", code=1, cold=True)["status"])
        self.assertEqual("ok", self.invoke("--state", "IA", cold=True)["status"])
        self.backend.release("NC", "first")
        self.assertEqual("ok", self.invoke("--state", "NC", cold=True)["status"])

    def test_amendment_survives_process_restart_without_becoming_new_again(self):
        params = ("--state", "NC")
        changed = (*params, "--scenario", "revised")
        self.assertEqual(0, self.invoke(*params, cold=True)["would_notify"])
        self.assertEqual(1, self.invoke(*changed, cold=True)["would_notify"])
        self.assertEqual("replay", self.invoke(*params, "--replay")["status"])
        self.assertEqual(0, self.invoke(*changed, cold=True)["would_notify"])

    def test_failure_and_overdue_coverage_before_recovery(self):
        # Tuesday after California's 09:15 Pacific check. Only NC is due Wednesday.
        start = "2026-12-22T17:30Z"
        for state in ("CA", "NC"):
            self.invoke("--state", state, "--now", start)
        before = self.coverage("--now", start)
        self.assertEqual("healthy", before["NC"]["check_status"])
        missed = self.coverage("--now", "2026-12-23T18:00Z")
        self.assertEqual("overdue", missed["NC"]["check_status"])
        self.assertEqual("healthy", missed["CA"]["check_status"])
        for hour in (18, 19):
            failed = self.invoke("--state", "NC", "--scenario", "failure",
                                 "--now", f"2026-12-22T{hour}:00Z", code=1)
            self.assertEqual("failed", failed["status"])
        after = self.coverage("--now", "2026-12-22T19:00Z")
        self.assertEqual(before["CA"], after["CA"])
        self.assertEqual("failing", after["NC"]["check_status"])
        self.assertEqual(before["NC"]["last_success"], after["NC"]["last_success"])
        self.invoke("--state", "NC", "--now", "2026-12-22T20:00Z")
        self.assertEqual("healthy", self.coverage("--now", "2026-12-22T20:00Z")["NC"]["check_status"])

    def test_every_adapter_accepts_one_fixture_revision_and_stays_offline(self):
        for state in cli.STATES:
            with self.subTest(state=state):
                self.assertEqual(0, self.invoke("--state", state)["would_notify"])
                self.assertEqual(1, self.invoke("--state", state, "--scenario", "revised")["would_notify"])
        snapshot = self.coverage()
        for state in cli.STATES:
            self.assertIn(snapshot[state]["status"], ("demo", "shadow"))

    def test_duplicate_scheduled_delivery_and_invalid_local_options(self):
        event = ("--state", "NC", "--scheduled-at", "2026-12-22T15:00Z")
        self.assertEqual("ok", self.invoke(*event)["status"])
        self.assertEqual("duplicate", self.invoke(*event, "--scenario", "revised")["status"])
        with self.assertRaises(ValueError):
            self.backend.put("../coverage.json", b"bad input")
        for args in (("--coverage", "--replay"), ("--state", "CA", "--now", "2026-12-23")):
            with self.assertRaises(SystemExit), patch("sys.stderr", StringIO()):
                cli.main(["--directory", str(self.directory), *args])


if __name__ == "__main__":
    unittest.main()
