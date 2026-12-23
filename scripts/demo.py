"""Run the static site and real Lambda handlers against disposable in-memory data."""
import argparse
import hashlib
import json
import os
import re
import threading
from collections import Counter
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from collect import ROOT, Store, baseline, coverage
from checker_sample import filing_index, load_local_index
from local_aws import sandbox


class DemoCollectors:
    """Synthetic control responses. A retry changes only this demo's memory."""

    incident = {"state": "NC", "incident_id": "WW-NC-20261222-001",
                "failure_category": "MISSING_REQUIRED_COLUMNS", "failures": 3}
    requested = False

    def __call__(self, function, command):
        status = "INVESTIGATING" if self.requested else "ESCALATED"
        last_attempt = "2026-12-22T15:00:00Z"
        if command["action"] == "admin_list":
            return {"collectors": [
                {"state": "CA", "status": "healthy", "failures": 0, "records_accepted": 671,
                 "last_success": "2026-12-22T17:15:00Z", "last_attempt": "2026-12-22T17:15:00Z",
                 "last_recovery": "2026-12-17T17:15:00Z"},
                {**self.incident, "status": "failed", "incident_status": status, "repair_status": status,
                 "last_success": "2026-12-19T15:00:00Z", "last_attempt": last_attempt, "records_accepted": 63},
            ], "recovered_incidents": 1}
        if command["incident_id"] != self.incident["incident_id"]:
            return {"error": "not_found"}
        if command["action"] == "admin_detail":
            return {"incident": {**self.incident, "status": status, "first_seen": "2026-12-20T15:00:00Z",
                                 "last_seen": last_attempt, "repair_attempts": 1, "can_retry": not self.requested,
                                 "reason": None if self.requested else "VALIDATION_FAILED", "previous_accepted": 63,
                                 "input_tokens": 1730, "output_tokens": 196, "estimated_micro_usd": 14250}}
        if command["action"] == "admin_retry" and not self.requested:
            self.requested = True
            return {"accepted": True}
        return {"error": "conflict"}


def saved_demo(directory):
    from pipeline import restore
    from run_collection import FileBackend

    backend = FileBackend(directory)
    store = Store(fixture=True)
    # The checker and watch preview use the validated filings, even after a later
    # unsuccessful collection. The table reports health separately from the data.
    for state in ("CA", "NC"):
        saved = restore(state, backend, backend.read(state))
        if not saved.notices:
            raise ValueError(f"First run scripts/run_collection.py --state {state}")
        store.notices.update(saved.notices)
        store.checkpoints.update(saved.checkpoints)
        store.health[state] = {"last_success": saved.health[state]["last_success"]}
    return store


class Demo:
    def __init__(self, api, matcher, inbox, *, pilot=False, nc_sample=False, collection_directory=None):
        self.api, self.matcher, self.inbox = api, matcher, inbox
        self.pilot = pilot
        self.collectors = DemoCollectors()
        self.stats = Counter()
        self.collection_directory = collection_directory
        if nc_sample:
            self.store, self.index = load_local_index()
        else:
            self.store = saved_demo(collection_directory) if collection_directory else baseline()
            self.index = filing_index(self.store)
        for notice in self.store.notices.values():
            api.notices_table.put_item(Item=notice)

    @property
    def coverage(self):
        if self.collection_directory:
            # Re-read only the published snapshot, never serve private files or the directory.
            return json.loads((self.collection_directory / "coverage.json").read_text())
        return coverage(self.store)

    def preview(self, event, payload):
        claims, error = self.api.authenticate(event)
        if error:
            return self.api.response(401, {"message": "Sign in first."})
        watch = next((w for w in self.api.user_watches(claims["sub"])
                      if w["watch_id"] == payload.get("watch_id") and w["is_enabled"]), None)
        if not watch:
            return self.api.response(404, {"message": "Enabled watch not found."})
        notice = next((n for n in self.store.notices.values()
                       if self.api.monitoring.matches(n, watch, monitoring=True)), None)
        if notice and notice["state"] == "CA":
            note = "Fictional California example. This filing is not in the agency report."
        elif notice:
            note = "Historical example. No new filing or email delivery."
        else:
            state = watch["states"][0]
            notice = {
                "company": watch["company"], "state": "CA" if state == "ALL" else state,
                "employees_affected": max(50, int(watch["min_employees"])),
                "city": "Example City",
            }
            note = "Fictional test. The agency link is for reference only. This is not a reported filing."
        # No real SNS or SES objects exist. Restrict the simulation to this owner's watch.
        sample = {**notice, "notice_id": "local-" + watch["watch_id"]}
        records = [{"Sns": {"Message": json.dumps(sample)}}]
        with patch.object(self.matcher, "load_watchlists", return_value=[watch]):
            self.matcher.handler({"Records": records}, None)
        if self.inbox.messages:
            message = self.inbox.messages.pop()
        else:
            # Reopening a delivered preview should not create another message.
            subject, body = self.matcher.alert(sample, [watch])
            message = {"subject": subject, "body": body}
        return self.api.response(200, {
            "subject": "[Test] " + message["subject"], "body": note + "\n\n" + message["body"],
        })

    def dispatch(self, method, path, authorization, raw):
        event = {
            "requestContext": {"http": {"method": method, "sourceIp": "127.0.0.1"}},
            "rawPath": path, "headers": {"authorization": authorization},
            "pathParameters": {"watch_id": path.rsplit("/", 1)[-1]}, "body": raw,
        }
        self.inbox.messages.clear()
        if path.startswith("/demo/") and method == "POST":
            payload, error = self.api.parse_payload(event)
            if not error and path == "/demo/alert":
                return self.preview(event, payload)
            if path == "/demo/event" and payload.get("event") == "landing_visit":
                self.stats[payload["event"]] += 1
                return self.api.response(200, {})
            return self.api.response(400, {"message": "Invalid demo request"})

        if path in self.api.collector_admin.ACTIONS:
            with patch.object(self.api.collector_admin, "_invoke", self.collectors):
                return self.api.handler(event, None)
        result = self.api.handler(event, None)
        if result["statusCode"] not in (200, 201):
            return result
        body = json.loads(result["body"])
        if path == "/verify-email":
            self.stats["verified_signup"] += 1
            if self.pilot:
                claims, _ = self.api.validate_token(body["access_token"])
                self.api.users_table.update_item(
                    Key={"user_id": claims["sub"]}, UpdateExpression="SET pilot_enabled = :enabled",
                    ExpressionAttributeValues={":enabled": True},
                )
        if path == "/subscribe" and result["statusCode"] == 201:
            user = self.api.users_table.get_item(Key={"user_id": body["user_id"]})["Item"]
            if user["watch_version"] == 1:
                self.stats["first_watch"] += 1
        if self.inbox.messages and path in ("/signup", "/resend-verification", "/forgot-password"):
            text = self.inbox.messages.pop()["body"]
            body["demo_link"] = re.search(r"http://\S+", text)[0]
            result["body"] = json.dumps(body)
        return result


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / "frontend"), **kwargs)

    def log_message(self, *args):
        # In particular, never log token-bearing URLs.
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "connect-src 'self'; frame-ancestors 'none'; form-action 'self'")
        super().end_headers()

    def reply(self, result):
        data = result["body"].encode()
        self.send_response(result["statusCode"])
        for key, value in result["headers"].items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def route(self):
        host = self.headers.get("Host")
        if (host not in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")
                or self.headers.get("Origin", f"http://{host}") != f"http://{host}"):
            return self.send_error(403)
        path = urlsplit(self.path).path
        demo = self.server.demo
        if path == "/coverage.json":
            try:
                return self.reply(demo.api.response(200, demo.coverage))
            except (OSError, ValueError):
                return self.reply(demo.api.response(503, {"message": "Coverage unavailable"}))
        if path == "/checker-notices.json":
            return self.reply(demo.api.response(200, demo.index))
        if not path.startswith("/api/"):
            return super().do_GET() if self.command == "GET" else self.send_error(404)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 <= size <= 65536:
                return self.send_error(413)
            raw = self.rfile.read(size).decode()
            # Moto's in-memory backend and inbox are shared by requests.
            with self.server.lock:
                result = demo.dispatch(self.command, path[4:], self.headers.get("Authorization", ""), raw)
        except Exception:
            result = demo.api.response(500, {"message": "Local request failed."})
        self.reply(result)

    do_GET = do_POST = do_PUT = do_DELETE = route


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--admin", action="store_true", help="Enable the local directory and simulated collector controls for verified admin@example.invalid")
    parser.add_argument("--pilot", action="store_true", help="Give local accounts 100 companies")
    sample = parser.add_mutually_exclusive_group()
    sample.add_argument("--nc-sample", action="store_true", help="Read the offline build/nc-sample.json")
    sample.add_argument("--collection-directory", type=Path, help="Read saved CA and NC fixtures and coverage.json")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        with sandbox(base_url=url, monitoring=True) as clients:
            if args.admin:
                os.environ["ADMIN_EMAIL_SHA256"] = hashlib.sha256(b"admin@example.invalid").hexdigest()
                os.environ["COLLECTOR_CONTROL_FUNCTION"] = "local"
            server.demo = Demo(*clients, pilot=args.pilot, nc_sample=args.nc_sample,
                               collection_directory=args.collection_directory)
            server.lock = threading.Lock()
            print(f"Local fixture demo at {url}/ — disposable accounts only. Ctrl-C to stop.", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print(json.dumps(server.demo.stats))


if __name__ == "__main__":
    main()
