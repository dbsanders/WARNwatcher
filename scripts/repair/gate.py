"""Reconstruct and test one declarative alias in a trusted checkout. Offline only."""

import argparse
from contextlib import contextmanager
from copy import deepcopy
import csv
from datetime import timedelta
import gzip
from io import StringIO
import json
import os
from pathlib import Path
import re
import stat
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT / "lambda" / "ingest"), str(ROOT / "scripts")]

import ca_xlsx  # noqa: E402
from fixtures import sources  # noqa: E402
import nc_csv  # noqa: E402
import pipeline  # noqa: E402
import repair_formats as formats  # noqa: E402


CONFIG_DIR = "lambda/ingest/formats"
FIXTURE_DIR = "scripts/repair/fixtures"


def _require(condition):
    # Validation must run even under python -O. Never put external data in errors.
    if not condition:
        raise ValueError("Collector repair rejected")


def _json(value):
    return json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _load(path, limit):
    # Reject links, oversized inputs and special files before reading any bytes.
    _require(path.resolve() == path.absolute() and path.is_file())
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_size <= limit)
        raw = file.read(limit + 1)
    _require(len(raw) <= limit)
    return formats.strict_json(raw.decode("utf-8"))


def _fixture_name(state, alias):
    slug = re.sub("[^a-z0-9]+", "-", alias).strip("-")
    return f"{state}-{slug}.json"


class _Memory:
    """Only the immutable snapshot and commit operations needed by pipeline.run."""

    def __init__(self):
        self.objects = {}
        self.record = {}
        self.now = sources.NOW

    def claim(self, state, owner, now, until):
        return deepcopy(self.record)

    def put(self, key, content):
        self.objects[key] = content

    def get(self, key):
        return self.objects[key]

    def commit(self, state, owner, record):
        self.record = deepcopy(record)

    def release(self, state, owner):
        pass


def _rows(state, expected, revised):
    # Bind cell positions to the *old* layout. The candidate can only change a
    # label. Site counts are deliberately unequal and company totals repeat.
    known = {**formats._builtin(state), **formats.aliases(state)}
    for i in range(2 if state == "CA" else 3):
        second = i == (1 if state == "CA" else 2)
        total = 9 if second else 70 + int(revised)
        employer = "Sample East" if second else "Sample West"
        row = {
            "company": employer, nc_csv.EMPLOYER: employer,
            "employees affected": total, nc_csv.COMPANY_COUNT: total,
            nc_csv.SITE_COUNT: (40 + int(revised), 30, 9)[i],
            "warn number": "202600002" if second else "202600001",
            "city": ("Oak City", "Elm City", "Pine City")[i], "county": "Sample County",
            "address": f"{i + 1} Test Street", "address 1": f"{i + 1} Test Street",
            "notice date": "08/13/2026", "date of notice": "08/13/2026",
            "received date": "08/14/2026", "date received by nc": "08/14/2026",
            "processed date": "08/15/2026", "effective date": "10/15/2026",
            "warn notice type": "Closure", "type of layoff or closure": "Permanent",
            "layoff/closure": "Closure Permanent", "status": "Filed", "related industry": "Retail",
        }
        yield [row[known[label]] for label in expected]


def _document(state, header, rows):
    if state == "CA":
        return sources.workbook(header=header, rows=rows)
    out = StringIO(newline="")
    csv.writer(out).writerows([header, *rows])
    return out.getvalue().encode("utf-8")


def _direct(state, document):
    if state == "CA":
        rows, _ = ca_xlsx.validate_ca_report(document, {})
        # Keep the exact legacy identity contract, including non-strict reads.
        legacy = ca_xlsx.parse_ca_xlsx(document)
        _require([r["notice_id"] for r in legacy] == [r["notice_id"] for r in rows])
        for row in rows:
            row.pop("raw_row_json")
        return rows
    review = []
    rows, count = nc_csv.parse_csv(document, 2026, 3, review)
    _require(not review and count == 3)
    return rows


def _run(state, backend, content, *, status="ok", changes=0, replay=False):
    def fetch(url, timeout):
        if url == (sources.CA_FILE if state == "CA" else sources.NC_FILE):
            return content
        _require(state == "NC" and url in (sources.NC_PAGE, sources.NC_ANNUAL))
        return sources.fixture_fetch(url, timeout)

    backend.now += timedelta(minutes=1)
    result = pipeline.run(state, backend, fetch=fetch, now=backend.now, replay=replay)
    _require(result["status"] == status and result["would_notify"] == changes and not result.get("review"))
    if status == "ok":
        _require(result["filings"] == 2)
    return pipeline.restore(state, backend, backend.record)


@contextmanager
def _configuration(state, contents):
    """Override only the trusted config bytes. Use the actual validator and parsers."""
    original = formats._config_text
    with patch.object(formats, "_config_text", lambda code: contents if code == state else original(code)):
        yield


def _historical():
    ca = ca_xlsx.parse_ca_xlsx(sources.workbook(), strict=True)
    _require(len(ca) == 1 and ca[0]["notice_id"] == "02e3fe571560b4bee8a39ed79446ff0bac5990eb0b6646a817f0032286da988d")
    nc, count = nc_csv.parse_csv(sources.fixture_fetch(sources.NC_FILE, 1), 2026, 2, [])
    _require(len(nc) == 1 and nc[0]["notice_id"] == "NC-202600014" and nc[0]["employees_affected"] == 227 and count == 2)
    return ca, nc


def _exercise(incident, config):
    state, expected, observed = (incident[key] for key in ("state", "expected", "observed"))
    historical = _historical()
    rows = list(_rows(state, expected, False))
    old = _document(state, expected, rows)
    failed = _document(state, observed, rows)
    corrected = _document(state, observed, _rows(state, expected, True))
    _require(formats.schema(state, old) == expected and formats.schema(state, failed) == observed)
    original = _direct(state, old)
    _require(len(original) == 2 and sorted(row["employees_affected"] for row in original) == [9, 70])
    try:
        _direct(state, failed)
    except ValueError as exc:
        _require(str(exc) in {"Missing EDD headers", "Unexpected NC headers", "Missing NC count scope"})
    else:
        raise ValueError("Proposed failure already parses")

    backend = _Memory()
    baseline = _run(state, backend, old)
    head = backend.record["head"]
    rejected = _run(state, backend, failed, status="failed")
    _require(backend.record["head"] == head and rejected.notices == baseline.notices)
    with _configuration(state, config):
        _require(_historical() == historical and _direct(state, old) == original and _direct(state, failed) == original)
        recovered = _run(state, backend, failed)
        recovery_head = backend.record["head"]
        _require(recovery_head != head and recovered.notices == baseline.notices)
        _require(json.loads(gzip.decompress(backend.get(recovery_head)))["previous"] == head)
        _require(_run(state, backend, failed).notices == baseline.notices and backend.record["head"] == recovery_head)
        changed = _run(state, backend, corrected, changes=1)
        _require(changed.notices.keys() == baseline.notices.keys())
        for key, first in baseline.notices.items():
            current = changed.notices[key]
            if first["employees_affected"] == 70:
                _require(current["revision"] == 2 and current["employees_affected"] == 71
                         and current["first_seen_at"] == first["first_seen_at"]
                         and current["changed_fields"]["employees_affected"] == {"before": 70, "after": 71})
            else:
                _require(first == current)
        _require(_run(state, backend, corrected).notices == changed.notices)
        _require(_run(state, backend, old, status="replay", replay=True).notices == changed.notices)


def _approve(incident, proposal):
    _require(type(incident) is dict and set(incident) == {"state", "expected", "observed"})
    _require((ROOT / CONFIG_DIR).resolve() == ROOT / CONFIG_DIR)
    match = formats.candidate(**incident)
    _require(match and type(proposal) is dict and proposal == match)
    return match


def check_installed():
    """Reproduce persisted regressions with and without their respective aliases."""
    directory = ROOT / FIXTURE_DIR
    _require(directory.is_dir() and directory.resolve() == directory)
    installed = {}
    for state in formats.CATALOG:
        aliases = formats.aliases(state)
        _require(formats._config_text(state) == _json({"aliases": aliases}))
        for alias, field in aliases.items():
            name = _fixture_name(state, alias)
            _require(name not in installed)
            installed[name] = {"state": state, "field": field, "alias": alias}
    _require({p.name for p in directory.iterdir() if p.name != "README.md"} == installed.keys())
    for name, proposal in installed.items():
        fixture = _load(directory / name, 4096)
        _require(type(fixture) is dict and set(fixture) == {"expected", "index", *proposal})
        _require(all(fixture[key] == value for key, value in proposal.items()))
        state, expected, index = fixture["state"], fixture["expected"], fixture["index"]
        _require(type(index) is int and type(expected) is list and 0 <= index < len(expected))
        observed = expected.copy()
        observed[index] = fixture["alias"]
        incident = {"state": state, "expected": expected, "observed": observed}
        original = formats._config_text(state)
        previous = formats.aliases(state)
        previous.pop(fixture["alias"])
        with _configuration(state, _json({"aliases": previous})):
            _approve(incident, proposal)
            _exercise(incident, original)
    return len(installed)


def validate(incident, proposal):
    """Derive exactly two files. Neither paths nor file bodies come from the model."""
    match = _approve(incident, proposal)
    check_installed()
    state, alias = match["state"], match["alias"]
    aliases = formats.aliases(state)
    aliases[alias] = match["field"]
    config = _json({"aliases": aliases})
    fixture = _json({**match, "expected": incident["expected"], "index": incident["observed"].index(alias)})
    path = f"{FIXTURE_DIR}/{_fixture_name(state, alias)}"
    _require(not (ROOT / path).exists() and not (ROOT / path).is_symlink())
    _require(len(config) <= 4096 and len(fixture) <= 4096)
    _exercise(incident, config)
    return {f"{CONFIG_DIR}/{state}.json": config, path: fixture}


@contextmanager
def _directory(relative):
    # Resolve each component through its parent descriptor, never through links.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(ROOT, flags)
    try:
        for part in relative.split("/"):
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        yield parent
    finally:
        os.close(parent)


def _apply(incident, proposal):
    match = _approve(incident, proposal)
    state = match["state"]
    previous = formats._config_text(state).encode()
    files = validate(incident, proposal)
    name = _fixture_name(state, match["alias"])
    config = files[f"{CONFIG_DIR}/{state}.json"].encode()
    fixture = files[f"{FIXTURE_DIR}/{name}"].encode()
    with _directory(CONFIG_DIR) as cfg_dir, _directory(FIXTURE_DIR) as test_dir:
        fd = os.open(f"{state}.json", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cfg_dir)
        with os.fdopen(fd, "r+b") as file:
            info = os.fstat(fd)
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and file.read(4097) == previous)
            # Exclusive creation prevents overwriting an existing regression test.
            out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=test_dir)
            try:
                with os.fdopen(out, "wb") as test:
                    test.write(fixture)
                file.seek(0)
                file.write(config)
                file.truncate()
                file.flush()
            except Exception:
                os.unlink(name, dir_fd=test_dir)
                file.seek(0)
                file.write(previous)
                file.truncate()
                raise
    return files


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--incident", type=Path, required=True)
    parser.add_argument("--proposal", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="Write the two approved files locally.")
    args = parser.parse_args(argv)
    try:
        incident = _load(args.incident, 4096)
        proposal = _load(args.proposal, 512)
        files = (_apply if args.apply else validate)(incident, proposal)
    except Exception:
        # Never echo a rejected model response, file path, source label or traceback.
        print('{"status":"rejected"}')
        return 1
    print(json.dumps({"status": "applied" if args.apply else "validated", "files": sorted(files)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
