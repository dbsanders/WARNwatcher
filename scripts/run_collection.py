"""Run one state or rebuild demo coverage from local fixtures. No AWS clients or network."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from fixtures import candidates, sources

ROOT = Path(__file__).resolve().parents[1]
INGEST = ROOT / "lambda" / "ingest"
sys.path.insert(0, str(INGEST))

from collection import ADAPTERS, JURISDICTIONS
import pipeline

STATES = tuple(ADAPTERS)
DEFAULT_DIRECTORY = ROOT / "build" / "local-collection"


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = NamedTemporaryFile(dir=path.parent, delete=False)
    temp_path = Path(temporary.name)
    try:
        with temporary:
            temporary.write(data)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


class FileBackend:
    """Keep one committed record and optional lease per state, separate from private objects."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.states = self.directory / "states"
        self.states.mkdir(parents=True, exist_ok=True)

    def _record_path(self, state):
        if state not in JURISDICTIONS:
            raise ValueError("Unknown state")
        return self.states / f"{state}.json"

    def _load(self, state):
        try:
            return json.loads(self._record_path(state).read_text())
        except FileNotFoundError:
            return {"record": {}}

    def read(self, state):
        return self._load(state)["record"]

    @contextmanager
    def _update(self, state):
        # Only the read/modify/replace needs a lock. A second collector can
        # inspect the lease while the first is parsing or uploading objects.
        path = self._record_path(state)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load(state)
            before = data.copy()
            yield data
            if data != before:
                atomic_write(path, json.dumps(data).encode())

    def claim(self, state, owner, now, until):
        with self._update(state) as data:
            if "until" in data and data["until"] > now:
                return None
            data.update(owner=owner, until=until)
            return data["record"]

    def commit(self, state, owner, record):
        with self._update(state) as data:
            if data.get("owner") != owner:
                raise RuntimeError("Lost state lease")
            data.clear()
            data["record"] = record

    def release(self, state, owner):
        with self._update(state) as data:
            if data.get("owner") == owner:
                del data["owner"], data["until"]

    def _object(self, key):
        root = (self.directory / "objects").resolve()
        path = (root / key).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Invalid object key")
        return path

    def put(self, key, data):
        atomic_write(self._object(key), data)

    def get(self, key):
        return self._object(key).read_bytes()


def fixture_reader(scenario):
    def fetch(url, timeout):
        if scenario == "failure":
            raise TimeoutError("Simulated source timeout")
        revised = scenario == "revised"
        if url.startswith("fixture://"):
            reader = candidates.revised_fetch if revised else candidates.fixture_fetch
            return reader(url, timeout)
        if revised and url == sources.CA_FILE:
            row = list(sources.CA_ROW)
            row[6] += 1
            return sources.workbook(rows=(row,))
        reader = sources.revised_fetch if revised else sources.fixture_fetch
        return reader(url, timeout, include_closure=True)

    return fetch


def instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise argparse.ArgumentTypeError("Use an ISO timestamp with Z or a UTC offset.")
    return stamp.astimezone(timezone.utc)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--state", choices=STATES)
    action.add_argument("--coverage", action="store_true", help="Write coverage.json without collecting.")
    parser.add_argument("--scenario", choices=("baseline", "revised", "failure"), help="Default: baseline.")
    parser.add_argument("--replay", action="store_true", help="Validate historical input quietly.")
    parser.add_argument("--scheduled-at", type=instant, help="ISO timestamp of a scheduled invocation.")
    parser.add_argument("--now", type=instant, default=sources.NOW, help="Fixture clock (default: %(default)s).")
    parser.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY, help="Default: build/local-collection")
    args = parser.parse_args(argv)
    if args.coverage and (args.scenario or args.replay or args.scheduled_at):
        parser.error("Collection options require --state.")
    if args.directory.resolve().is_relative_to(ROOT / "frontend"):
        parser.error("Use a separate output directory for fixtures.")

    try:
        return run(args)
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"status": "failed", "state": args.state, "error": type(exc).__name__}))
        return 1


def run(args):
    backend = FileBackend(args.directory)
    if args.coverage:
        coverage = pipeline.snapshot(backend, STATES, now=args.now, demo=True)
        atomic_write(args.directory / "coverage.json", (json.dumps(coverage, indent=2) + "\n").encode())
        print(json.dumps({"status": "ok", "jurisdictions": len(coverage["jurisdictions"])}))
        return 0

    result = pipeline.run(
        args.state, backend, fetch=fixture_reader(args.scenario), now=args.now, replay=args.replay,
        scheduled_at=args.scheduled_at.isoformat() if args.scheduled_at else None,
    )
    fields = ("state", "status", "filings", "would_notify", "review")
    print(json.dumps({key: result[key] for key in fields if key in result}))
    return 0 if result["status"] in ("ok", "replay", "duplicate") else 1


if __name__ == "__main__":
    sys.exit(main())
