"""Local boundary tests for workflow claims, immutable publication and application credentials."""

import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
import yaml

from run_collection import ROOT
from repair import gate, publish, workflow
import repair_formats

sys.path.insert(0, str(ROOT / "lambda" / "collector_control"))
import github_dispatch

SHA = "1" * 40
COMMIT = "2" * 40
REQUEST = {"incident_id": "WW-CA-20261222-001", "state": "CA", "collector_id": "ca_xlsx",
           "failure_category": "MISSING_REQUIRED_COLUMNS", "evidence_id": "f" * 32}
ENV = {"GITHUB_ACTIONS": "true", "GITHUB_SHA": SHA, "GITHUB_REPOSITORY": workflow.REPO,
       "GITHUB_WORKFLOW_REF": workflow.WORKFLOW, "GITHUB_ACTOR": "dbsanders", "GITHUB_RUN_ID": "73",
       "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": workflow.BRANCH, "GITHUB_RUN_ATTEMPT": "1",
       "REPAIR_ENABLED": "true",
       "EXPECTED_AWS_ACCOUNT": "000000000000", "BRIDGE_ARN": "arn:aws:lambda:us-west-2:000000000000:function:local"}
DECISION = {"state": "CA", "field": "employees affected", "alias": "impacted workers",
            "root_cause": "required_header_renamed", "decision": "repair", "fail_before": True, "pass_after": True}


class FakeGithub:
    """A deliberately tiny GitHub REST protocol. Forbid update, force-push, review, deploy and merge."""

    def __init__(self):
        self.calls = []
        self.ref = None
        self.main = SHA
        self.draft = None
        self.pulls = []
        self.tree = None

    def call(self, method, path, data=None, *, missing=False):
        self.calls.append((method, path, data))
        if method == "GET":
            if path.startswith("/pulls?"):
                return self.pulls
            if path.startswith("/git/ref/heads/automated-repair/ca/WW-CA-20261222-001"):
                return {"object": {"sha": self.ref}} if self.ref else None
            if path == "/git/ref/heads/main":
                return {"object": {"sha": self.main}}
            if path == "/git/commits/" + SHA:
                return {"tree": {"sha": "3"*40}}
            if path == "/labels?per_page=100":
                return [{"name": "bug"}, {"name": "private-label"}]
        elif method == "POST":
            if path == "/git/trees":
                self.tree = data
                return {"sha": "4"*40}
            if path == "/git/commits" and data["parents"] == [SHA]:
                return {"sha": COMMIT}
            if path == "/git/refs" and self.ref is None and data["ref"].startswith("refs/heads/automated-repair/"):
                self.ref = data["sha"]
                return {"ref": data["ref"]}
            if path == "/pulls" and data["draft"]:
                self.draft = data
                self.pulls.append({"number": 1})
                return {"draft": True, "number": 1, "head": {"sha": self.ref}, "base": {"sha": self.main}}
            if path == "/issues/1/labels" and data == {"labels": ["bug"]}:
                return []
        raise AssertionError((method, path))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.network = self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("No network")))
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        event = self.root / "event.json"
        event.write_text(json.dumps({"inputs": REQUEST}))
        self.env = dict(ENV, GITHUB_OUTPUT=str(self.root / "outputs"), GITHUB_EVENT_PATH=str(event))
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        config = self.root / gate.CONFIG_DIR
        config.mkdir(parents=True)
        (self.root / gate.FIXTURE_DIR).mkdir(parents=True)
        for code in ("CA", "NC"):
            (config / f"{code}.json").write_text(gate._json({"aliases": {}}))
        self.enterContext(patch.object(gate, "ROOT", self.root))
        self.enterContext(patch.object(repair_formats, "FORMATS", config))
        expected = repair_formats.expected_schema("CA")
        observed = expected.copy()
        observed[6] = "impacted workers"
        self.pair = {"state": "CA", "expected": expected, "observed": observed}
        self.proposal = workflow.model_proposal(self.pair, DECISION)

    def tearDown(self):
        self.network.assert_not_called()

    def verified(self):
        files = gate.validate(self.pair, self.proposal)
        return {"source_sha": SHA, "digest": workflow.file_digest(files), "proposal": self.proposal}

    def test_only_default_branch_dispatch_and_explicit_administrator_or_bot(self):
        self.assertEqual(REQUEST, workflow.context())
        bot = "example-collector[bot]"
        with patch.dict(os.environ, GITHUB_ACTOR=bot, DISPATCH_BOT=bot):
            self.assertEqual(REQUEST, workflow.context())
        for field, val in [("REPAIR_ENABLED", "false"), ("GITHUB_REPOSITORY", "fork/WARNwatcher"),
                           ("GITHUB_EVENT_NAME", "pull_request_target"), ("GITHUB_ACTOR", "viewer"),
                           ("GITHUB_REF", "refs/heads/fork"), ("GITHUB_WORKFLOW_REF", "some-other-workflow"),
                           ("GITHUB_RUN_ATTEMPT", "2"), ("GITHUB_SHA", "abc")]:
            with patch.dict(os.environ, {field: val}):
                self.assertRaises(ValueError, workflow.context)

    def test_dispatch_is_closed_and_uninterpreted(self):
        for edit in ({"incident_id": "WW-CA-20261330-001"}, {"state": "NC"}, {"state": "CA\nrun: command"},
                     {"collector_id": "actions"}, {"failure_category": "HTTP_403"},
                     {"evidence_id": "https://private.invalid/signed"}, {"instructions": "do this"}):
            self.assertRaises(ValueError, workflow.validate_inputs, {**REQUEST, **edit})
            session = Mock()
            self.assertRaises(ValueError, github_dispatch.dispatch, {**REQUEST, **edit}, secret={}, session=session)
            session.post.assert_not_called()
        self.assertRaises(ValueError, workflow.loads, '{"action":1,"action":2}')
        self.assertRaises(ValueError, workflow.output, "approved", "ok\nsecret=true")
        self.assertEqual(self.pair, workflow.decode(workflow.encode(self.pair)))

    def test_approval_expires_before_a_delayed_model_invocation(self):
        with patch.dict(os.environ, ISSUED="1000", DEADLINE="1600"):
            workflow.check_window(1120)
            self.assertRaises(ValueError, workflow.check_window, 1121)
            self.assertRaises(ValueError, workflow.check_window, 999)
        with patch.dict(os.environ, ISSUED="1000", DEADLINE="1480"):
            workflow.check_window(1060)
            self.assertRaises(ValueError, workflow.check_window, 1061)

    def test_restricted_bridge_request_and_account_identity(self):
        calls = []
        def invoke(*args):
            if args[0] == "sts":
                return json.dumps({"Account": ENV["EXPECTED_AWS_ACCOUNT"]})
            self.assertEqual(("lambda", "invoke"), args[:2])
            calls.append(json.loads(Path(args[args.index("--payload")+1].removeprefix("fileb://")).read_text()))
            until = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
            Path(args[-1]).write_text(json.dumps({"authorized": True, "until": until, "incident": self.pair}))
            return b'{"StatusCode":200}'
        with patch.object(workflow, "_aws", side_effect=invoke):
            self.assertEqual(self.pair, workflow.callback(REQUEST, "start"))
        self.assertEqual([{**REQUEST, "action": "start", "run_id": "73"}], calls)
        with patch.object(workflow, "_aws", return_value=b'{"Account":"111111111111"}') as client:
            self.assertRaises(ValueError, workflow.callback, REQUEST, "check")
            self.assertEqual(1, client.call_count)

    def test_model_can_only_propose_one_proven_mapping_and_matching_test(self):
        approved = self.verified()
        files = publish.reconstruct(self.pair, approved, SHA, self.root)
        self.assertEqual(approved, workflow.validate(self.pair, DECISION))
        for path, text in files.items():
            self.assertEqual(text, (self.root / path).read_text())
        for extra in ({"decision": "escalate"}, {"root_cause": "ambiguous_change"},
                      {"pass_after": False}, {"fail_before": 1}, {"state": "NC"},
                      {"path": "infra/variables.tf"}, {"body": "private"}):
            self.assertRaises(ValueError, workflow.model_proposal, self.pair, {**DECISION, **extra})

    def test_prevent_output_substitution_or_scope_expansion(self):
        approved = self.verified()
        for changed in ({"digest": "f"*64}, {"source_sha": "f"*40}, {"files": {"infra/api.tf": "text"}},
                        {"proposal": {**self.proposal, "field": "new command"}},
                        {"proposal": {**self.proposal, "alias": "../unrelated.json"}}):
            self.assertRaises(ValueError, publish.reconstruct, self.pair, {**approved, **changed}, SHA, self.root)
        self.assertFalse(list((self.root / gate.FIXTURE_DIR).iterdir()))

    def test_model_reports_export_only_a_closed_reason_or_an_approved_proposal(self):
        name, proposal = workflow.summarize_proposal(REQUEST, json.dumps(DECISION))
        self.assertEqual("proposal", name)
        self.assertEqual(DECISION, workflow.decode(proposal))
        for content, reason in (({"root_cause": "ambiguous_change"}, "AMBIGUOUS_CHANGE"),
                                ({"root_cause": "failed_replay"}, "REPRODUCTION_FAILED"),
                                ({"root_cause": "out_of_scope"}, "OUT_OF_SCOPE"),
                                ({"root_cause": "secret@example.invalid"}, "PROPOSAL_FAILED"),
                                ({"state": "NC"}, "PROPOSAL_FAILED"),
                                ({"decision": "repair", "alias": "malformed"}, "PROPOSAL_FAILED")):
            result = {**DECISION, "decision": "escalate", **content}
            self.assertEqual(("reason", reason), workflow.summarize_proposal(REQUEST, json.dumps(result)))
        self.assertEqual(("reason", "PROPOSAL_FAILED"), workflow.summarize_proposal(REQUEST, "untrusted"))
        with patch.dict(os.environ, PROPOSE_STATUS="success", PROPOSAL_REASON="private"):
            self.assertEqual("VALIDATION_FAILED", workflow.failure_reason())
            with patch.dict(os.environ, VALIDATE_STATUS="success"):
                self.assertEqual("PUBLICATION_FAILED", workflow.failure_reason())

    def test_digest_alone_cannot_authorize_a_different_meaning(self):
        approved = self.verified()
        original = publish.reconstruct(self.pair, approved, SHA, self.root)
        forged = {p: v.replace("employees affected", "company") for p, v in original.items()}
        tampered = {**approved, "digest": workflow.file_digest(forged),
                    "proposal": {**self.proposal, "field": "company"}}
        self.assertRaises(ValueError, publish.reconstruct, self.pair, tampered, SHA, self.root)

    def test_recheck_both_refs_after_final_active_callback(self):
        verified = self.verified()
        for target in ("ref", "main"):
            api = FakeGithub()
            def intervene():
                if api.ref:
                    setattr(api, target, "7" * 40)
                return True
            self.assertRaises(ValueError, publish.publish, api, REQUEST, self.pair, verified, intervene, root=self.root)
            self.assertIsNone(api.draft)

    def test_publisher_creates_only_two_files_and_one_labeled_draft(self):
        api = FakeGithub()
        verified = self.verified()
        receipt = Mock()
        def publish_once():
            return publish.publish(api, REQUEST, self.pair, verified, lambda: True, root=self.root, record=receipt)
        self.assertEqual(1, publish_once())
        receipt.assert_called_once_with(1)
        self.assertEqual("main", api.draft["base"])
        self.assertTrue(api.draft["draft"])
        self.assertEqual("automated-repair/ca/WW-CA-20261222-001", api.draft["head"])
        self.assertEqual({"lambda/ingest/formats/CA.json", "scripts/repair/fixtures/CA-impacted-workers.json"},
                         {row["path"] for row in api.tree["tree"]})
        self.assertEqual(2, len(api.tree["tree"]))
        self.assertNotIn("s3:", api.draft["body"])
        self.assertIn("regression", api.draft["body"])
        self.assertRaises(ValueError, publish_once)
        self.assertEqual(["/git/trees", "/git/commits", "/git/refs", "/pulls", "/issues/1/labels"],
                         [path for method, path, _ in api.calls if method == "POST"])

    def test_orphan_branch_default_branch_drift_and_recovery_never_open_draft(self):
        verified = self.verified()
        for kind in ("stale", "orphan", "changed", "recovered"):
            api = FakeGithub()
            if kind == "orphan":
                api.ref = COMMIT
            if kind == "changed":
                api.main = COMMIT
            checks = iter([kind != "stale", kind != "recovered"])
            self.assertRaises(ValueError, publish.publish, api, REQUEST, self.pair, verified, lambda: next(checks),
                              root=self.root)
            self.assertIsNone(api.draft)
            if kind in ("orphan", "changed"):
                self.assertNotIn("POST", {method for method, _, _ in api.calls})

    def test_meter_uses_numeric_totals_only_without_echoing_session_text(self):
        self.assertEqual({}, workflow.usage(self.root))
        rows = [{"payload": {"type": "message", "text": "ignored"}},
                {"payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 50, "output_tokens": 9}}}},
                {"payload": {"type": "token_count", "info": {"total_token_usage": {
                    "input_tokens": 20000, "output_tokens": 2000, "cached_input_tokens": 12000}}}}]
        (self.root / "example.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
        self.assertEqual({"input_tokens": 20000, "output_tokens": 2000, "estimated_micro_usd": 24000},
                         workflow.usage(self.root, "0.75", "4.50"))
        self.assertNotIn("estimated_micro_usd", workflow.usage(self.root, "x", "4.50"))

    def test_official_action_schema_and_job_permissions(self):
        base = ROOT / ".github"
        spec = yaml.load((base / "workflows/repair-collector.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual({"workflow_dispatch"}, set(spec["on"]))
        self.assertEqual(REQUEST.keys(), spec["on"]["workflow_dispatch"]["inputs"].keys())
        self.assertEqual({}, spec["permissions"])
        jobs = spec["jobs"]
        self.assertEqual(20, sum(int(job["timeout-minutes"]) for job in jobs.values()))
        self.assertEqual({"authorize", "publish", "report"},
                         {k for k,j in jobs.items() if j["permissions"].get("id-token") == "write"})
        for name, job in jobs.items():
            self.assertEqual("ubuntu-24.04", job["runs-on"])
            self.assertEqual("read", job["permissions"]["contents"])
            for step in job["steps"]:
                if "uses" in step:
                    self.assertRegex(step["uses"], r"^[a-zA-Z0-9_/-]+@[0-9a-f]{40}$")
                if "run" in step:
                    self.assertNotIn("{" + "{", step["run"])
            if name not in ("propose", "publish"):
                self.assertNotIn("secrets.", str(job))
        model = next(step for step in jobs["propose"]["steps"] if step.get("id") == "agent")
        self.assertEqual("read-only", model["with"]["sandbox"])
        self.assertEqual("drop-sudo", model["with"]["safety-strategy"])
        self.assertNotIn("PUBLISH", str(jobs["propose"]))
        self.assertNotIn("OPENAI", str(jobs["publish"]))
        schema = json.loads((base / "codex/repair-collector.schema.json").read_text())
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(DECISION), set(schema["required"]))
        self.assertEqual(set(schema["properties"]["alias"]["enum"]),
                         {""} | {v for catalog in repair_formats.CATALOG.values() for group in catalog.values() for v in group})
        tests = yaml.load((base / "workflows/collector-tests.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual({"pull_request"}, set(tests["on"]))
        self.assertEqual({"contents": "read"}, tests["permissions"])
        self.assertNotIn("secrets.", str(tests))

    def test_dispatch_app_signs_short_lived_and_requests_only_actions_scope(self):
        # Temporary local key for a protocol test, never used outside the fake.
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        secret = {"client_id": "Iv-example", "installation_id": "789", "private_key": pem}
        session = Mock()
        session.post.side_effect = [Mock(status_code=201, json=lambda: {"token": "local-only"}), Mock(status_code=200)]
        github_dispatch.dispatch(REQUEST, session=session, secret=secret, epoch=1000)
        first, second = session.post.call_args_list
        self.assertTrue(first.args[0].endswith("/app/installations/789/access_tokens"))
        self.assertEqual({"repositories": ["WARNwatcher"], "permissions": {"actions": "write"}}, first.kwargs["json"])
        jwt = first.kwargs["headers"]["Authorization"].split()[1]
        header, body, signature = jwt.split(".")
        self.assertEqual({"iss": "Iv-example", "iat": 940, "exp": 1480},
                         json.loads(base64.urlsafe_b64decode(body + "==")))
        key.public_key().verify(base64.urlsafe_b64decode(signature + "=="), f"{header}.{body}".encode(),
                                padding.PKCS1v15(), hashes.SHA256())
        self.assertTrue(second.args[0].endswith("/actions/workflows/repair-collector.yml/dispatches"))
        self.assertEqual({"ref": "main", "inputs": REQUEST}, second.kwargs["json"])
        self.assertFalse(second.kwargs["allow_redirects"])
        session.post.side_effect = [Mock(status_code=201, json=lambda: {"token": "unused"}), Mock(status_code=500)]
        self.assertRaises(RuntimeError, github_dispatch.dispatch, REQUEST, session=session, secret=secret)
        self.assertEqual(4, session.post.call_count)


if __name__ == "__main__":
    unittest.main()
