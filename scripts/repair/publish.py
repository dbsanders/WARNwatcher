"""Publish exactly one validated JSON alias and one regression fixture, as a draft only.

The privileged job uses the Python standard library. No candidate code, test
runner, model-supplied file contents, shell command or destination is executed.
"""

import json
import os
from pathlib import Path
import re
import sys
from urllib import error, parse, request

from .workflow import REPO, ROOT, file_digest, loads, require, validate_inputs


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Github:
    def __init__(self, token):
        require(bool(token))
        self.token = token
        self.opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())

    def call(self, method, path, data=None, *, missing=False):
        require(method in ("GET", "POST") and path.startswith("/") and ".." not in path)
        req = request.Request(f"https://api.github.com/repos/{REPO}{path}", method=method,
                              headers={"Authorization": f"Bearer {self.token}", "User-Agent": "WARNwatcher-repair",
                                       "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10",
                                       "Content-Type": "application/json"},
                              data=None if data is None else json.dumps(data).encode())
        try:
            with self.opener.open(req, timeout=10) as response:
                require(response.status in (200, 201))
                return json.loads(response.read(1024*1024))
        except error.HTTPError as exc:
            if exc.code == 404 and missing and method == "GET":
                return None
            raise


def formatted(value):
    return json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n"


def reconstruct(pair, verified, sha, root):
    require(set(verified) == {"source_sha", "digest", "proposal"} and verified["source_sha"] == sha)
    proposal = verified["proposal"]
    require(set(proposal) == {"state", "field", "alias"})
    state, field, alias = [proposal[k] for k in ("state", "field", "alias")]
    require(state == pair["state"] and state in ("CA", "NC"))
    # The privileged job reads policy only from its pinned, clean checkout.
    # Never trust a matching digest alone for the meaning of a worker count.
    sys.path.insert(0, str(ROOT / "lambda" / "ingest"))
    from repair_formats import CATALOG
    require(alias in CATALOG[state].get(field, ()))
    require(all(re.fullmatch("[a-z0-9 .:/-]{1,80}", value) for value in (field, alias)))
    before, after = pair["expected"], pair["observed"]
    require(len(before) == len(after) and alias not in before and after.count(alias) == 1)
    index = after.index(alias)
    require(after == before[:index] + [alias] + before[index+1:])
    config = f"lambda/ingest/formats/{state}.json"
    slug = re.sub("[^a-z0-9]+", "-", alias).strip("-")
    fixture = f"scripts/repair/fixtures/{state}-{slug}.json"
    for filename in (config, fixture):
        path = root / filename
        require(path.resolve() == path and not path.is_symlink())
    require(not (root / fixture).exists())
    prior = loads((root / config).read_bytes(), 4096)
    require(set(prior) == {"aliases"} and alias not in prior["aliases"])
    prior["aliases"][alias] = field
    files = {config: formatted(prior), fixture: formatted({**proposal, "expected": before, "index": index})}
    require(file_digest(files) == verified["digest"])
    return files


def description(identifier, state, pair, proposal):
    previous = pair["expected"][pair["observed"].index(proposal["alias"])]
    return f"""## {identifier} · {state} collector

A required column label changed from `{previous}` to `{proposal["alias"]}`.
The proposed mapping restores the existing `{proposal["field"]}` field. The patch adds one collector-specific JSON alias and a synthetic regression fixture.

### Verification
- The original parser rejected the changed format. The repaired parser accepted it.
- The historical report and renamed report produced the same identities and values.
- Repeated imports produced no new simulated alerts. A correction changed exactly one revision.
- The offline validation suite passed before publication. Check the separate pull request CI result.

### Review and recovery
- Confirm the meaning, units and scope of the new label against the official agency document privately. Only sanitized structure was supplied to the workflow.
- Review the diff and any intervening filing corrections. Additional layout changes can still require manual handling.
- After human review, use a separately approved deployment. Replay the missed period privately, reconcile IDs, and confirm a healthy scheduled collection before deciding on any delayed alerts.
- Close this draft if the incident has recovered. No deployment, merge, production replay or subscriber email was requested.
"""


def _sha(value):
    require(re.fullmatch("[0-9a-f]{40}", value))
    return value


def publish(api, request_data, pair, verified, active, *, record=None, root=ROOT):
    validate_inputs(request_data)
    sha = _sha(os.environ["GITHUB_SHA"])
    state, identifier = request_data["state"], request_data["incident_id"]
    require(pair["state"] == state)
    files = reconstruct(pair, verified, sha, Path(root))
    branch = f"automated-repair/{state.lower()}/{identifier}"
    ref = "/git/ref/heads/" + branch
    params = parse.urlencode({"state": "all", "head": REPO.split("/")[0] + ":" + branch, "base": "main"})
    pulls = api.call("GET", "/pulls?" + params)
    require(not pulls)  # Never update another draft or reopen a rejected change.
    require(api.call("GET", ref, missing=True) is None)
    require(api.call("GET", "/git/ref/heads/main")["object"]["sha"] == sha)
    base = _sha(api.call("GET", "/git/commits/" + sha)["tree"]["sha"])
    title = f"[Automated Repair][{state}] Handle renamed WARN column"
    tree = api.call("POST", "/git/trees", {"base_tree": base, "tree": [
        {"path": path, "mode": "100644", "type": "blob", "content": value} for path, value in files.items()
    ]})
    commit = api.call("POST", "/git/commits", {"message": f"{title} ({identifier})",
                                               "tree": _sha(tree["sha"]), "parents": [sha]})
    head = _sha(commit["sha"])
    require(active())
    api.call("POST", "/git/refs", {"ref": "refs/heads/" + branch, "sha": head})
    # A human push, recovery or disable between validation and publication
    # must not result in an unrelated PR. Never force-move an existing branch.
    require(active())
    require(api.call("GET", ref)["object"]["sha"] == head)
    require(api.call("GET", "/git/ref/heads/main")["object"]["sha"] == sha)
    pull = api.call("POST", "/pulls", {"title": title, "head": branch, "base": "main", "draft": True,
                                       "body": description(identifier, state, pair, verified["proposal"])})
    require(pull["draft"] is True and pull["head"]["sha"] == head and pull["base"]["sha"] == sha)
    number = pull["number"]
    require(type(number) is int and number > 0)
    if record:
        record(number)
    # Labels are optional. A missing label or a denied metadata request
    # cannot turn an already created draft into a second publication attempt.
    try:
        existing = {item["name"] for item in api.call("GET", "/labels?per_page=100")}
        labels = sorted(existing & {"automated-repair", "collector", "bug"})
        if labels:
            api.call("POST", f"/issues/{number}/labels", {"labels": labels})
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        pass
    return number
