"""Run a local WARN trial or replay private archives. No AWS clients, notifications or coverage changes."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
from html import escape
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

import requests

from run_collection import FileBackend, ROOT, instant
import collection
import pipeline
from states import trial
from states.reader import Reader, MAX_BYTES, north_carolina
from states.registry import TRIALS


def catalog():
    for code, name in sorted(collection.JURISDICTIONS.items()):
        if code == "DC":
            continue
        if code in TRIALS:
            mode = TRIALS[code].mode
        else:
            mode = {"CA": "file", "NC": "public"}.get(code, "no-list")
        yield {"state": code, "name": name, "mode": mode}


def _single(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("Expected a local source file within the size limit")
    with path.open("rb") as source:
        payload = source.read(MAX_BYTES + 1)
    if not payload or len(payload) > MAX_BYTES:
        raise ValueError("Invalid trial file size")
    return payload


def _backend(directory, code, *, existing=False):
    # These archives can contain raw agency forms. Never place them in the
    # published frontend, handler bundles, or another tracked project folder.
    path = directory / "review-v1"
    for destination, project in ((Path(os.path.abspath(path)), ROOT), (path.resolve(), ROOT.resolve())):
        if (destination.is_relative_to(project / "build" / "production-review")
                or destination.is_relative_to(project) and not destination.is_relative_to(project / "build")):
            raise ValueError("Use ignored build/ or an output directory outside the checkout")
    states = path / "states"
    if any(entry.is_symlink() for entry in (path, states, path / "objects",
                                             states / f"{code}.json", states / f"{code}.lock")):
        raise ValueError("Unexpected symlink in the trial archive")
    if existing and not (states / f"{code}.json").exists():
        return None
    return FileBackend(path)


def _nc_navigation(checkpoint, read):
    # Only the annual CSVs were archived. Supply minimum synthetic HTML links
    # to exercise the ordinary CSV parser without pretending we saved the pages.
    pages, files, links = {}, {}, []
    for year, item in sorted(checkpoint.items()):
        page, export = item["url"], item["export"]
        collection._check_url(page, "NC")
        collection._check_url(export, "NC")
        if page == collection.NC_PAGE or page in pages or export in files:
            raise ValueError("Ambiguous annual navigation")
        links.append(f'<a href="{escape(page)}">{year} WARN Summary</a>')
        pages[page] = f'<a href="{escape(export)}">Export CSV</a>'.encode()
        files[export] = item["digest"]
    pages[collection.NC_PAGE] = "".join(links).encode()

    def fetch(url, timeout):
        return pages[url] if url in pages else read(files[url])

    return fetch


def _cached(backend, code, checkpoint=None):
    if checkpoint is None:
        checkpoint = pipeline.restore(code, backend, backend.read(code)).checkpoints[code]

    def read(key):
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            raise ValueError("Invalid trial input key")
        data = backend.get(f"collection/v1/{code}/raw/{key}")
        if hashlib.sha256(data).hexdigest() != key:
            raise ValueError("Damaged trial input")
        return data

    if code == "CA":
        def workbook(url, timeout):
            if url != collection.CA_FILE:
                raise ValueError("Unexpected workbook URL")
            return read(checkpoint["digest"])
        return workbook
    if code == "NC":
        return _nc_navigation(checkpoint, read)
    requests_by_digest = json.loads(read(checkpoint["digest"]))

    def fetch(url, data=None):
        return read(requests_by_digest[trial._digest([url, data])])

    return fetch


def _replay(directory, code, now):
    """Reparse in memory. The normal pipeline takes a lease and writes raw objects even on replay."""
    backend = _backend(directory, code, existing=True)
    if backend is None:
        return {"state": code, "status": "missing"}
    record = backend.read(code)
    store = pipeline.restore(code, backend, record)
    checkpoint = store.checkpoints[code]
    fetch = _cached(backend, code, checkpoint)
    # Disable only the unchanged-file shortcuts. Keep identity history,
    # truncation checks and the original successful collection clock.
    if code == "CA":
        store.checkpoints[code] = {**checkpoint, "digest": None}
    elif code == "NC":
        store.checkpoints[code] = {year: {**item, "digest": None} for year, item in checkpoint.items()}
    collector = collection.collect if code in collection.SOURCES else trial.collect
    collector(code, store, fetch=fetch, now=now or instant(record["health"]["last_success"]), simulate=True)
    if store.health[code]["failures"] or store.checkpoints[code] != checkpoint or store.history:
        return {"state": code, "status": "failed", "error": "validation"}
    result = {"state": code, "status": "replay", "filings": len(store.notices), "review": len(store.review)}
    if code == "NC":
        result["navigation"] = "synthetic"
    return result


def _check_archive(directory, code, now):
    # File, decoder and parser diagnostics can contain private paths or source values.
    try:
        with redirect_stderr(None), redirect_stdout(None):
            return _replay(directory, code, now)
    except Exception:
        return {"state": code, "status": "failed", "error": "archive"}


def _batch(directory, now):
    results = [_check_archive(directory, row["state"], now) for row in catalog() if row["mode"] != "no-list"]
    passed = [row for row in results if row["status"] == "replay"]
    failed = [row["state"] for row in results if row["status"] == "failed"]
    return {"status": "replay" if passed and not failed else "failed",
            "replayed": len(passed), "filings": sum(row["filings"] for row in passed),
            "review": sum(row["review"] for row in passed), "failed": failed,
            "missing": [row["state"] for row in results if row["status"] == "missing"],
            "results": [row for row in results if row["status"] != "missing"]}


def _browser(url, data=None, *, delay=None):
    if url != TRIALS["OK"].url or data is not None or delay is None:
        raise ValueError("Browser listing is limited to Oklahoma")
    allowed = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "NODE_PATH", "PLAYWRIGHT_BROWSERS_PATH")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env.setdefault("NODE_PATH", str(ROOT / "build" / "browser-tools" / "node_modules"))
    result = subprocess.run(["node", str(ROOT / "scripts" / "oklahoma.cjs"), str(delay)],
                            env=env, capture_output=True, check=True, timeout=120)
    return result.stdout


def _reserve_alabama(now):
    # One CSV check per local calendar day even across separate trial folders.
    folder = ROOT / "build" / "agency-checks"
    if folder.is_symlink() or not folder.resolve().is_relative_to(ROOT.resolve() / "build"):
        raise ValueError("Unexpected daily guard location")
    folder.mkdir(parents=True, exist_ok=True)
    day = now.astimezone(ZoneInfo("America/Chicago")).date()
    (folder / f"AL-{day}").touch(exist_ok=False)


def run(code, backend, *, now, fetch, replay=False):
    collector = collection.collect if code in collection.SOURCES else trial.collect
    result = pipeline.run(code, backend, now=now, fetch=fetch, collector=collector,
                          replay=replay, lease_seconds=900)
    report = {k: v for k, v in result.items() if k != "would_notify"}
    if result["status"] == "ok":
        snapshot = pipeline.restore(code, backend, backend.read(code))
        checkpoint = snapshot.checkpoints[code]
        if code in TRIALS:
            report.update(rows=checkpoint["rows"], requests=checkpoint["requests"])
        report["newest_notice_date"] = snapshot.health[code].get("newest_notice_date")
    if result["status"] == "failed" and not replay:
        report["error"] = backend.read(code).get("health", {}).get("error")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--state", choices=sorted(set(TRIALS) | set(collection.SOURCES)), type=str.upper)
    target.add_argument("--all", action="store_true", help="Replay every available private trial with --cached")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true", help="List all 50 states and local trial modes")
    mode.add_argument("--public-check", action="store_true", help="Opt in to one public agency read")
    mode.add_argument("--file", type=Path, help="Local source file for a file-only adapter or Oklahoma capture")
    mode.add_argument("--cached", action="store_true", help="Validate the last trial's archived responses offline")
    parser.add_argument("--now", type=instant, help="UTC or offset timestamp for a historical file or replay")
    parser.add_argument("--directory", type=Path, default=ROOT / "build" / "state-trials",
                        help="Private trial folder under build/ or outside the checkout")
    args = parser.parse_args(argv)
    if args.all and not args.cached:
        parser.error("--all requires --cached")
    if args.list:
        print(json.dumps(list(catalog()), indent=2))
        return 0
    code = args.state
    if args.cached and (code or args.all):
        result = _batch(args.directory, args.now) if args.all else _check_archive(args.directory, code, args.now)
        print(json.dumps(result))
        return 0 if result["status"] == "replay" else 1
    if not code:
        parser.error("Choose one --state for the trial")
    mode = next(row["mode"] for row in catalog() if row["state"] == code)
    if args.public_check and (mode == "file" or args.now):
        parser.error("Live trials require a public adapter and the current clock")
    if args.file and mode not in ("file", "browser"):
        parser.error("This collector requires discovery or multiple responses")
    # Keep real agency samples apart from all demo and deployed checkpoints.
    now = args.now or datetime.now(timezone.utc)
    try:
        backend = _backend(args.directory, code)
        with requests.Session() as session:
            if args.file:
                payload = _single(args.file)
                fetch = lambda url, *args, **kwargs: payload
            elif code == "NC":
                fetch = north_carolina(session)
            elif mode == "browser":
                reader = Reader(TRIALS[code], session)

                def fetch(url, data=None):
                    return _browser(url, data, delay=reader.authorize(url, post=data is not None))
            else:
                if code == "AL":
                    _reserve_alabama(now)
                fetch = Reader(TRIALS[code], session)
            result = run(code, backend, now=now, fetch=fetch)
    except (KeyError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        result = {"state": code, "status": "failed", "error": type(exc).__name__}
    print(json.dumps(result))
    return 0 if result["status"] in ("ok", "replay") else 1


if __name__ == "__main__":
    sys.exit(main())
