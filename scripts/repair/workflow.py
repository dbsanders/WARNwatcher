"""Trusted workflow boundaries. No free-form model output crosses the validation job."""

import argparse
import base64
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
REPO = "dbsanders/WARNwatcher"
PROFILE = "warnwatcher-collector-bridge"
BRANCH = "refs/heads/main"
WORKFLOW = f"{REPO}/.github/workflows/repair-collector.yml@{BRANCH}"
COLLECTORS = {"CA": "ca_xlsx", "NC": "nc_csv"}
ESCALATIONS = {"ambiguous_change": "AMBIGUOUS_CHANGE", "failed_replay": "REPRODUCTION_FAILED",
               "out_of_scope": "OUT_OF_SCOPE"}


def require(condition):
    if not condition:
        raise ValueError("Collector workflow check failed")


def loads(data, bound=16384):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs))
        return obj
    require(isinstance(data, (bytes, str)) and len(data) <= bound)
    value = json.loads(data, object_pairs_hook=unique)
    require(isinstance(value, dict))
    return value


def validate_inputs(value):
    require(isinstance(value, dict) and set(value) == {
        "incident_id", "state", "collector_id", "failure_category", "evidence_id"})
    require(all(isinstance(v, str) for v in value.values()))
    state = value["state"]
    require(state in COLLECTORS and value["collector_id"] == COLLECTORS[state])
    require(re.fullmatch(rf"WW-{state}-[0-9]{{8}}-[0-9]{{3,6}}", value["incident_id"]))
    datetime.strptime(value["incident_id"].split("-")[2], "%Y%m%d")
    require(value["failure_category"] in ("MISSING_REQUIRED_COLUMNS", "SCHEMA_CHANGED"))
    require(re.fullmatch("[0-9a-f]{32}", value["evidence_id"]))
    return value


def context():
    require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_REPOSITORY") == REPO)
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and os.environ.get("GITHUB_REF") == BRANCH)
    require(os.environ.get("GITHUB_WORKFLOW_REF") == WORKFLOW and os.environ.get("GITHUB_RUN_ATTEMPT") == "1")
    require(os.environ.get("REPAIR_ENABLED") == "true")
    actor = os.environ["GITHUB_ACTOR"]
    require(actor == "dbsanders" or (re.fullmatch(r"[A-Za-z0-9-]{1,64}\[bot\]", actor)
                                    and actor == os.environ.get("DISPATCH_BOT")))
    require(re.fullmatch("[1-9][0-9]{0,18}", os.environ["GITHUB_RUN_ID"]))
    require(re.fullmatch("[0-9a-f]{40}", os.environ["GITHUB_SHA"]))
    with Path(os.environ["GITHUB_EVENT_PATH"]).open("rb") as event:
        inputs = loads(event.read(1_048_577), 1_048_576)["inputs"]
    return validate_inputs(inputs)


def encode(value):
    data = json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()
    require(len(data) <= 16384)
    return base64.b64encode(data).decode("ascii")


def decode(value):
    require(len(value) <= 24000)
    return loads(base64.b64decode(value, validate=True))


def output(name, value):
    require(re.fullmatch("[a-z_]+", name) and re.fullmatch("[A-Za-z0-9_+/=]{1,24000}", value))
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        out.write(f"{name}={value}\n")


def _aws(*args):
    # Only a dedicated, short-lived OIDC profile on the trusted hosted runner.
    result = subprocess.run(["aws", "--profile", PROFILE, "--region", "us-west-2", "--no-cli-pager", *args],
                            capture_output=True, timeout=25, check=True)
    return result.stdout


def callback(request, action, **fields):
    account = os.environ["EXPECTED_AWS_ACCOUNT"]
    function = os.environ["BRIDGE_ARN"]
    require(re.fullmatch("[0-9]{12}", account))
    require(re.fullmatch(rf"arn:aws:lambda:us-west-2:{account}:function:[A-Za-z0-9_-]{{1,64}}", function))
    require(loads(_aws("sts", "get-caller-identity", "--output", "json"))["Account"] == account)
    data = {**request, "action": action, "run_id": os.environ["GITHUB_RUN_ID"], **fields}
    with TemporaryDirectory() as scratch:
        path = Path(scratch) / "request.json"
        path.write_text(json.dumps(data))
        reply = path.with_name("reply.json")
        meta = loads(_aws("lambda", "invoke", "--function-name", function, "--invocation-type", "RequestResponse",
                          "--payload", "fileb://" + str(path), "--output", "json", str(reply)))
        require(meta.get("StatusCode") == 200 and not meta.get("FunctionError"))
        response = loads(reply.read_bytes(), 20000)
    require(response.get("authorized") is True)
    if action in ("start", "check"):
        # Reserve enough time for the next external write and receipt.
        remaining = (datetime.fromisoformat(response["until"]) - datetime.now(timezone.utc)).total_seconds()
        require(remaining >= (480 if action == "start" else 60))
        if action == "start":
            output("deadline", str(int(datetime.fromisoformat(response["until"]).timestamp())))
            output("issued", str(int(datetime.now(timezone.utc).timestamp())))
        pair = response["incident"]
        require(set(pair) == {"state", "expected", "observed"} and pair["state"] == request["state"])
        for name in ("expected", "observed"):
            require(isinstance(pair[name], list) and 0 < len(pair[name]) <= 64)
            require(all(isinstance(v, str) and re.fullmatch("[a-z0-9 .:/-]{1,80}", v) for v in pair[name]))
        return pair


def model_proposal(pair, result):
    """The checked configuration is reconstructed from vetted labels, never a patch or file path."""
    require(set(result) == {"decision", "state", "field", "alias", "root_cause", "fail_before", "pass_after"})
    require(result["decision"] == "repair" and result["root_cause"] == "required_header_renamed")
    require(result["fail_before"] is True and result["pass_after"] is True)
    require(result["state"] == pair["state"])
    return {key: result[key] for key in ("state", "field", "alias")}


def file_digest(files):
    return hashlib.sha256(encode(files).encode()).hexdigest()


def _gate():
    # Used only on jobs that have no AWS identity and no publication credentials.
    sys.path.insert(0, str(ROOT / "scripts"))
    from repair import gate
    return gate


def prepare_model(pair):
    gate = _gate()
    require(gate.formats.candidate(**pair))
    path = ROOT / "build" / "repair-input.json"
    path.parent.mkdir(exist_ok=True)
    require(path.parent.resolve() == path.parent)
    with path.open("x") as handle:
        json.dump(pair, handle)


def validate(pair, result):
    gate = _gate()
    proposal = model_proposal(pair, result)
    files = gate._apply(pair, proposal)
    gate.check_installed()
    return {"proposal": proposal, "digest": file_digest(files), "source_sha": os.environ["GITHUB_SHA"]}


def usage(directory, input_price=None, output_price=None):
    """Best effort, numeric counters only. Never upload session text or model messages."""
    if not directory.is_dir() or directory.is_symlink():
        return {}
    total_in = total_out = 0
    found = False
    files = list(directory.rglob("*.jsonl"))
    if len(files) > 8:
        return {}
    for path in files:
        if path.is_symlink() or path.resolve() != path.absolute() or path.stat().st_size > 16*1024*1024:
            continue
        latest = {}
        with path.open("rb") as handle:
            for line in handle:
                if len(line) > 65536 or b"token_count" not in line:
                    continue
                try:
                    payload = loads(line, 65536)["payload"]
                    if payload.get("type") != "token_count":
                        continue
                    values = payload["info"]["total_token_usage"]
                    if all(type(values[k]) is int and 0 <= values[k] <= 100_000_000
                           for k in ("input_tokens", "output_tokens")):
                        latest = values
                except (AttributeError, ValueError, TypeError, KeyError):
                    continue
        if latest:
            total_in += latest["input_tokens"]
            total_out += latest["output_tokens"]
            found = True
    if not found:
        return {}
    amounts = {"input_tokens": total_in, "output_tokens": total_out}
    if input_price and output_price:
        try:
            costs = [Decimal(s) for s in (input_price, output_price)]
            require(all(c.is_finite() and 0 <= c <= 10000 for c in costs))
            # USD per million tokens is micro-USD per token. Count cached input
            # at the full configured rate for a conservative estimate.
            estimate = int((costs[0]*total_in + costs[1]*total_out).to_integral_value(rounding=ROUND_CEILING))
            if 0 <= estimate < 10**10:
                amounts["estimated_micro_usd"] = estimate
        except (InvalidOperation, ValueError):
            pass
    return amounts


def check_window(now):
    require(0 <= now - int(os.environ["ISSUED"]) <= 120)
    require(int(os.environ["DEADLINE"]) - now >= 420)


def summarize_proposal(request, raw):
    """Export one bounded proposal or a fixed investigation outcome, never free text."""
    try:
        result = loads(raw, 1024)
        require(result["state"] == request["state"])
        if result["decision"] == "escalate":
            return "reason", ESCALATIONS[result["root_cause"]]
        proposal = model_proposal(request, result)
        gate = _gate()
        require(proposal["alias"] in gate.formats.CATALOG[request["state"]][proposal["field"]])
        return "proposal", encode(result)
    except (ValueError, TypeError, KeyError, RecursionError):
        return "reason", "PROPOSAL_FAILED"


def failure_reason():
    if os.environ.get("PROPOSE_STATUS") != "success":
        return "PROPOSAL_FAILED"
    reason = os.environ.get("PROPOSAL_REASON")
    if reason in ESCALATIONS.values() or reason == "PROPOSAL_FAILED":
        return reason
    if os.environ.get("VALIDATE_STATUS") != "success":
        return "VALIDATION_FAILED"
    return "PUBLICATION_FAILED"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("start", "prompt", "validate", "publish", "result", "usage"))
    stage = parser.parse_args().stage
    try:
        request = context()
        if stage == "start":
            pair = callback(request, "start")
            output("pair", encode(pair))
        elif stage in ("prompt", "validate"):
            pair = decode(os.environ["PAIR"])
            require(pair["state"] == request["state"])
            if stage == "prompt":
                check_window(datetime.now(timezone.utc).timestamp())
                prepare_model(pair)
            else:
                verified = validate(pair, decode(os.environ["PROPOSAL"]))
                output("verified", encode(verified))
        elif stage == "usage":
            sessions = Path(os.environ["RUNNER_TEMP"]) / "collector-codex" / "sessions"
            output("usage", encode(usage(sessions, os.environ.get("INPUT_COST"), os.environ.get("OUTPUT_COST"))))
            output(*summarize_proposal(request, os.environ.get("MODEL_RESULT", "")))
        elif stage == "publish":
            sys.path.insert(0, str(ROOT / "scripts"))
            from repair.publish import Github, publish
            pair = callback(request, "check")
            verified = decode(os.environ["VERIFIED"])
            def record(number):
                # Persist the public number before optional metadata calls.
                # The final job can safely retry an interrupted receipt.
                output("number", str(number))
                usage_data = decode(os.environ["USAGE"]) if os.environ.get("USAGE") else {}
                callback(request, "published", pr_number=str(number), usage=usage_data)
            publish(Github(os.environ["PUBLISH_TOKEN"]), request, pair, verified,
                    lambda: callback(request, "check") == pair, record=record)
        else:
            fields = {"usage": decode(os.environ["USAGE"]) if os.environ.get("USAGE") else {}}
            number = os.environ.get("PR_NUMBER", "")
            if number:
                require(re.fullmatch("[1-9][0-9]{0,18}", number))
                fields["pr_number"] = number
            else:
                fields["reason"] = failure_reason()
            callback(request, "published" if number else "failed", **fields)
    except Exception:
        # A failed or stale job must not leak its payload, SDK response or model output.
        print("Collector repair stopped. Inspect the incident in the administrator dashboard.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
