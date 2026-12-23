import json
import logging
import os

import boto3

import monitoring

dynamodb = boto3.resource("dynamodb")
ses = boto3.client("ses")
watchlists_table = dynamodb.Table(os.environ["WATCHLISTS_TABLE"])
notifications_table = dynamodb.Table(os.environ["NOTIFICATIONS_TABLE"])
ALERT_SENDER_EMAIL = os.environ["ALERT_SENDER_EMAIL"]
DEFAULT_ALERT_RECIPIENT_EMAIL = os.environ["DEFAULT_ALERT_RECIPIENT_EMAIL"]
MONITORING_ENABLED = os.environ.get("MONITORING_ENABLED") == "1"
logger = logging.getLogger()
logger.setLevel(logging.INFO)


def load_watchlists():
    watches = []
    kwargs = {}
    while True:
        page = watchlists_table.scan(**kwargs)
        watches.extend(w for w in page.get("Items", []) if w.get("is_enabled", True))
        if not page.get("LastEvaluatedKey"):
            return watches
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def display(value):
    return "Unknown" if value is None or value == "" else str(value)


def describe_sites(sites):
    lines = []
    for site in sites:
        location = ", ".join(filter(None, (site.get("address"), site.get("city"), site.get("county"))))
        location = location or site.get("reported_location")
        line = f"{location or 'Location unknown'} — {display(site.get('employees_affected'))}"
        if site.get("effective_date"):
            line += f" effective {site['effective_date']}"
        lines.append(line)
    return "\n".join(lines)


def alert(notice, watches):
    revision = int(notice.get("revision") or 1)
    label = monitoring.notice_label(notice)
    title = "New filing" if revision == 1 else f"Correction (revision {revision})"
    if notice.get("status") == "withdrawn":
        title = "Withdrawal"
    headline = label if label and title == "New filing" else title
    subject = f"WARNwatcher · {headline} · {display(notice.get('company'))}"
    names = sorted({monitoring.watch_name(w) for w in watches})
    state = notice.get("state")
    lines = [
        title, f"Matched watch: {', '.join(names)}",
        f"Filed by: {display(notice.get('company'))} ({state})",
        f"Notice: {notice.get('source_notice_number') or notice['notice_id']}",
        f"Type: {label or display(notice.get('notice_type'))}",
        f"Received: {display(notice.get('received_date'))}",
        f"Notice date: {display(notice.get('notice_date'))}",
        f"Effective: {display(notice.get('effective_date'))}",
        f"Employees affected: {display(notice.get('employees_affected'))}",
        "", "Worksites", describe_sites(notice.get("worksites") or [notice]),
    ]
    if notice.get("changed_fields"):
        lines.extend(["", "What changed"])
        for field, values in notice["changed_fields"].items():
            render = describe_sites if field == "worksites" else display
            before, after = values["before"], values["after"]
            lines.append(f"{field.replace('_', ' ').capitalize()}: {render(before)} → {render(after)}")
    source = notice.get("source_url") or monitoring.SOURCE_LINKS.get(state)
    if source:
        lines.extend(["", *[f"Official source: {url}" for url in notice.get("source_urls") or [source]]])
    return " ".join(subject.splitlines()), "\n".join(lines)


def send_ses_email(to_email, subject, body):
    ses.send_email(
        Source=ALERT_SENDER_EMAIL,
        Destination={"ToAddresses": [to_email]},
        Message={
            "Subject": {"Data": subject, "Charset": "UTF-8"},
            "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
        },
    )


def handler(event, context):
    records = event.get("Records", [])
    available = monitoring.alert_states() if MONITORING_ENABLED else {"CA"}
    watchlists = load_watchlists()
    sent = failed = 0
    for record in records:
        notice = json.loads(record.get("Sns", {}).get("Message", "{}"))
        if not notice.get("notice_id") or notice.get("replay") or notice.get("dry_run"):
            continue
        if notice.get("state") not in available:
            continue
        since = os.getenv("NEW_FILINGS_FROM")
        if since and (notice.get("revision") != 1 or notice.get("status") != "filed"
                      or not notice["notice_id"].startswith(notice["state"] + "-filing-")
                      or (notice.get("filing_date") or "") < since):
            # Delayed legacy messages, amendments and backfills stay quiet.
            continue
        recipients = {}
        for watch in watchlists:
            if not monitoring.matches(notice, watch, monitoring=MONITORING_ENABLED):
                continue
            email = (watch.get("email") or ("" if since else DEFAULT_ALERT_RECIPIENT_EMAIL)).strip().lower()
            if since and (not email or watch.get("user_id") != "email#" + email):
                continue
            if watch.get("user_id") and email:
                recipients.setdefault(email, []).append(watch)

        for email, watches in recipients.items():
            try:
                subject, body = alert(notice, watches)
                # The API's canonical account key is email#<lowercase email>.
                user_id = min(w["user_id"] for w in watches)
                claim = monitoring.claim(notifications_table, notice, user_id)
                if claim:
                    monitoring.finish(notifications_table, [claim], lambda: send_ses_email(email, subject, body))
                    sent += 1
            except Exception:
                # Continue other deliveries. Never include SDK exception text or identities in logs.
                failed += 1

    logger.info("match_notify records=%s sent=%s failed=%s", len(records), sent, failed)
    if failed:
        raise RuntimeError("one or more deliveries need retry")
    return {"status": "ok", "sent_count": sent, "records": len(records)}
