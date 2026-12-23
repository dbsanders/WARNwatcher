"""Exercise the release scope without credentials, uploads or invalidations."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class FrontendDeploymentTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = folder / "calls"
        cli = folder / "aws"
        cli.write_text("""#!/bin/bash
set -e
[[ "$1" == --profile && "$2" == warnwatcher-prod ]] || exit 3
shift 2
printf '%s\\t' "$@" >> "$LOG"
printf '\\n' >> "$LOG"
if [[ "$1" == sts ]]; then echo "$ACCOUNT"; fi
""")
        cli.chmod(0o700)
        self.env = {"PATH": str(folder) + os.pathsep + os.defpath, "LOG": str(self.log),
                    "ACCOUNT": "591132358443", "AWS_PROFILE": "warnwatcher-prod"}

    def run_script(self, *flags, success=True):
        result = subprocess.run(["bash", str(ROOT / "scripts/deploy_frontend.sh"), "sample-site",
                                 "example-distribution", *flags], env=self.env, text=True, capture_output=True)
        self.assertEqual(success, result.returncode == 0, result.stderr)
        return [line.strip().split("\t") for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_release_excludes_snapshot_and_unrelated_files_without_deletion(self):
        identity, sync, invalidate = self.run_script("--coverage-only")
        self.assertEqual(identity[:2], ["sts", "get-caller-identity"])
        self.assertEqual(sync[:2], ["s3", "sync"])
        self.assertNotIn("--delete", sync)
        self.assertEqual(sync[4:6], ["--exclude", "*"])
        expected = {"index.html", "coverage.html", "shared.js", "public.css", "coverage.js", "coverage-map.js"}
        self.assertEqual(set(sync[7::2]), expected)
        self.assertEqual(sync[6::2], ["--include"] * len(expected))
        self.assertEqual(invalidate[:2], ["cloudfront", "create-invalidation"])
        self.assertEqual(set(invalidate[invalidate.index("--paths")+1:]),
                         {"/" + name for name in expected} | {"/", "/coverage.json"})

    def test_dry_run_has_no_invalidation(self):
        _, sync = self.run_script("--coverage-only", "--dryrun")
        self.assertIn("--dryrun", sync)

    def test_incorrect_account_cannot_upload(self):
        self.env["ACCOUNT"] = "000000000000"
        calls = self.run_script("--coverage-only", success=False)
        self.assertEqual([c[0] for c in calls], ["sts"])

    def test_legacy_full_sync_protects_managed_snapshot(self):
        _, sync = self.run_script("--managed-coverage", "--dryrun")
        self.assertEqual(sync[4:], ["--delete", "--exclude", "coverage.json", "--dryrun"])


if __name__ == "__main__":
    unittest.main()
