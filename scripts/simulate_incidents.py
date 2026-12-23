"""Credential-free, local collector outage simulations. No live requests or AWS clients."""

import argparse
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import requests
from openpyxl import Workbook

from fixtures import sources
from run_collection import FileBackend
from incidents import control, health, repair
from incidents.evidence import Probe
from incidents.policy import Policy
from incidents.storage import MemoryJournal
import ca_xlsx
import diagnostics
import repair_formats
from repair import gate

START = datetime(2026, 12, 22, 17, 15, tzinfo=timezone.utc)
SCENARIOS = ("renamed-column", "missing-worksheet", "http-404", "temporary-503", "unexpected-html",
             "empty-spreadsheet", "annual-rollover", "historical-decrease", "quiet", "duplicate",
             "early-recovery", "failed-repair", "draft-repair", "missed", "statistical-warning")


def _renamed():
    header = list(sources.CA_HEADER)
    header[6] = "Impacted Workers"
    return sources.workbook(header=header)


def _missing():
    book = Workbook()
    book.active.title = "Summary"
    book.active.append(["Report is unavailable"])
    data = BytesIO()
    book.save(data)
    return data.getvalue()


def _dated(name, year=2026):
    row = list(sources.CA_ROW)
    row[4] = name
    for index in (1, 2, 3):
        row[index] = row[index].replace("2026", str(year))
    return row


def _http(code):
    response = requests.Response()
    response.status_code = code
    return requests.HTTPError("private message omitted", response=response)


def simulate(scenario, root):
    if scenario not in SCENARIOS:
        raise ValueError("Unknown simulation")
    journal = MemoryJournal()
    # Even if someone adds real SDK configuration to the environment, only
    # this local storage, fake workflow run and in-memory inbox are reachable.
    backend = FileBackend(Path(root) / scenario)
    policy = Policy(states=frozenset({"CA"}), notifications=True, repair=True, dry_run=True,
                    repair_states=frozenset({"CA"}))
    inbox, timeline = [], []
    checkpoint = {}
    written = {}
    now = START

    def view(event):
        record = journal.read("CA")
        issue = record.get("incident", {})
        timeline.append({"event": event, "category": record.get("failure_category"),
                         "failed_slots": record.get("failures", 0), "status": issue.get("status"),
                         "last_good_rows": checkpoint.get("row_count"),
                         "warnings": record.get("good", {}).get("stats", {}).get("warning_reasons", [])})
        control.deliver(journal, "CA", policy, now, lambda subject, body: inbox.append((subject, body)))

    def collect(content, label):
        nonlocal checkpoint
        probe = Probe(journal, backend, policy, "CA", now, now)
        if probe.duplicate():
            view("duplicate")
            return
        try:
            if isinstance(content, Exception):
                raise content
            probe.document(content, "xlsx")
            notices, candidate = ca_xlsx.validate_ca_report(content, checkpoint)
            probe.validated(notices, candidate["period"])
            key = "raw/CA_WARN_XLSX/" + probe.sample["checksum"] + ".xlsx"
            backend.put(key, content)
            probe.sample["document"] = key
            checkpoint = candidate
        except Exception as error:
            probe.failed(error)
        probe.finish()
        view(label)

    rows = [_dated(f"Example {index}") for index in range(10)]
    large = scenario in ("historical-decrease", "statistical-warning")
    baseline = sources.workbook(rows=rows) if large else sources.workbook()
    collect(baseline, "baseline")
    now += timedelta(days=2)
    if scenario == "missing-worksheet":
        collect(_missing(), "worksheet removed")
    elif scenario == "http-404":
        for days in (0, 5, 2):
            now += timedelta(days=days)
            collect(_http(404), "source missing")
    elif scenario == "temporary-503":
        events = iter([_http(503), baseline])
        waits = []

        def read():
            value = next(events)
            if isinstance(value, Exception):
                raise value
            return value

        collect(diagnostics.retry(read, 1, sleep=waits.append, jitter=lambda: 0), "503 then bounded retry")
        if waits != [0.5]:
            raise RuntimeError("Retry budget changed")
    elif scenario == "unexpected-html":
        collect(b"<html>Maintenance</html>", "agency error page")
    elif scenario == "empty-spreadsheet":
        collect(sources.workbook(rows=[]), "header only")
    elif scenario == "annual-rollover":
        collect(sources.workbook(rows=[_dated("Example", 2027)]), "next fiscal report")
    elif scenario == "historical-decrease":
        collect(sources.workbook(rows=rows[:2]), "truncation rejected")
    elif scenario == "statistical-warning":
        collect(sources.workbook(rows=rows[2:] + [_dated("East"), _dated("West")]), "changed historical IDs")
    elif scenario == "quiet":
        collect(baseline, "unchanged report")
    elif scenario == "missed":
        now += timedelta(days=7, hours=3)
        health.missed(journal, "CA", policy, now)
        view("independent watchdog")
    elif scenario == "duplicate":
        collect(_http(503), "failed slot")
        collect(_http(503), "redelivered slot")
        collect(baseline, "same slot recovered")
    else:
        collect(_renamed(), "changed header")
        if scenario != "renamed-column":
            request = repair.reserve(journal, "CA", policy, now)
            if not request:
                raise RuntimeError("Expected a repairable incident")
            view("simulated dispatch")

            def callback(action, **extra):
                return repair.bridge(journal, {**request, "action": action, "run_id": "123", **extra},
                                     policy, now, simulated=True)

            if scenario == "early-recovery":
                collect(baseline, "validated before workflow")
                if callback("start")["authorized"]:
                    raise RuntimeError("Stale workflow was authorized")
                view("stale workflow denied")
            else:
                evidence = callback("start")["incident"]
                view("investigating")
                proposal = repair_formats.candidate(**evidence)
                if scenario == "failed-repair":
                    proposal["field"] = "company"
                try:
                    written = gate.validate(evidence, proposal)
                except ValueError:
                    if scenario != "failed-repair":
                        raise
                    callback("failed")
                    view("invalid mapping blocked")
                else:
                    if not callback("check")["authorized"]:
                        raise RuntimeError("Stale repair")
                    callback("published", pr_number="1")
                    view("simulated draft")
                    # Simulate operator review and a subsequent local-only parser
                    # update. No file in the checkout or production is changed.
                    formats = Path(root) / scenario / "formats"
                    formats.mkdir()
                    (formats / "CA.json").write_text(written["lambda/ingest/formats/CA.json"])
                    now += timedelta(days=5)
                    with patch.object(repair_formats, "FORMATS", formats):
                        collect(_renamed(), "subsequent validated collection")

    issue = journal.read("CA").get("incident", {})
    return {"scenario": scenario, "events": timeline, "incident_id": issue.get("incident_id"),
            "transitions": [t["status"] for t in issue.get("transitions", [])],
            "draft_url": issue.get("pr_url"), "proposed_files": sorted(written), "emails": inbox}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=(*SCENARIOS, "all"), default="all")
    parser.add_argument("--emails", action="store_true", help="Preview the in-memory messages")
    parser.add_argument("--json", action="store_true", help="Print the full local timeline")
    args = parser.parse_args()
    with TemporaryDirectory() as folder, patch("socket.socket.connect", side_effect=RuntimeError("Offline only")):
        # Isolate the pre-repair state even after a demo spelling ships.
        root = Path(folder).resolve()
        formats = root / gate.CONFIG_DIR
        formats.mkdir(parents=True)
        (root / gate.FIXTURE_DIR).mkdir(parents=True)
        for state in ("CA", "NC"):
            (formats / f"{state}.json").write_text(gate._json({"aliases": {}}))
        with patch.object(repair_formats, "FORMATS", formats), patch.object(gate, "ROOT", root):
            for scenario in SCENARIOS if args.scenario == "all" else [args.scenario]:
                report = simulate(scenario, folder)
                emails = report.pop("emails")
                if args.json:
                    print(json.dumps({**report, **({"emails": emails} if args.emails else {})}))
                else:
                    events = [r["category"] or r["event"] for r in report["events"][1:]]
                    print(scenario, "→", " → ".join(report["transitions"] or events), f"({len(emails)} previews)")
                    if args.emails:
                        for subject, body in emails:
                            print("\n", subject, "\n", body, "\n", sep="")


if __name__ == "__main__":
    main()
