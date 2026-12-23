import datetime as dt
import hashlib
import json
import os
import uuid
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import boto3
import requests
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from ca_xlsx import build_notice_id, parse_ca_xlsx, validate_ca_report  # Re-export legacy parser helpers.
from collection import SCHEDULES, SOURCES, public_fetch
import pipeline
import diagnostics
import filings
from incidents.evidence import Download, Probe
from incidents.policy import Policy, stamp
from incidents.storage import DynamoJournal
from shadow_storage import ShadowStorage

s3 = boto3.client("s3")
dynamodb = boto3.resource("dynamodb")
sns = boto3.client("sns")

SOURCE_ID = os.environ.get("SOURCE_ID", "CA_WARN_XLSX")
WARN_CA_URL = os.environ["WARN_CA_URL"]
RAW_BUCKET_NAME = os.environ["RAW_BUCKET_NAME"]
SOURCE_STATE_TABLE = os.environ["SOURCE_STATE_TABLE"]
NOTICES_TABLE = os.environ["NOTICES_TABLE"]
NEW_NOTICE_TOPIC_ARN = os.environ["NEW_NOTICE_TOPIC_ARN"]

source_state_table = dynamodb.Table(SOURCE_STATE_TABLE)
notices_table = dynamodb.Table(NOTICES_TABLE)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def fetch_head(url: str, *, strict=False) -> Tuple[Optional[str], Optional[str]]:
    # Some servers don't support HEAD reliably; fall back to GET headers only.
    resp = requests.head(url, allow_redirects=not strict, timeout=15 if strict else 30)
    if resp.status_code in (405, 501):
        resp = requests.get(url, stream=True, allow_redirects=not strict, timeout=15 if strict else 30)
        resp.close()
    resp.raise_for_status()
    if strict and resp.status_code != 200:
        raise diagnostics.Failure("SOURCE_RELOCATED" if resp.is_redirect else "UNEXPECTED_CONTENT_TYPE")
    etag = resp.headers.get("ETag")
    last_modified = resp.headers.get("Last-Modified")
    return etag, last_modified


def get_source_state(source_id: str) -> Dict[str, Any]:
    resp = source_state_table.get_item(Key={"source_id": source_id}, ConsistentRead=True)
    return resp.get("Item", {})


def should_download(existing_state: Dict[str, Any], etag: Optional[str], last_modified: Optional[str]) -> bool:
    if not existing_state.get("validated_at") or not (etag or last_modified):
        return True
    old_etag = existing_state.get("etag")
    old_last_modified = existing_state.get("last_modified")
    return bool((etag and etag != old_etag) or (last_modified and last_modified != old_last_modified))


def download(url: str, *, strict=False) -> bytes:
    if strict:
        with requests.get(url, timeout=25, allow_redirects=False, stream=True) as response:
            response.raise_for_status()
            if response.status_code != 200 or "Content-Range" in response.headers:
                raise diagnostics.Failure("SOURCE_RELOCATED" if response.is_redirect else "DOCUMENT_CORRUPT")
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > 16 * 1024 * 1024:
                    raise diagnostics.Failure("DOCUMENT_CORRUPT")
            return Download(data, response)
    resp = requests.get(url, timeout=60)
    resp.raise_for_status()
    return resp.content


def upload_to_s3(content: bytes) -> str:
    date_prefix = dt.datetime.now(dt.timezone.utc).strftime("%Y/%m/%d")
    digest = hashlib.sha256(content).hexdigest()
    key = f"raw/CA_WARN_XLSX/{date_prefix}/warn_ca_{digest}.xlsx"
    s3.put_object(
        Bucket=RAW_BUCKET_NAME,
        Key=key,
        Body=content,
        ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    return key


def put_notice_if_new(notice, source_id, s3_object_key, *, publish=False, delivery=None):
    # Save the dispatch intent in the same write as the notice. Re-reading the
    # workbook after a failed publish can then retry *only* pending events.
    item = {
        **notice, "source_id": source_id, "source_url": notice.get("source_url") or WARN_CA_URL,
        "s3_object_key": s3_object_key, "created_at": utc_now_iso(),
    }
    if publish:
        item["sns_pending"] = True
    inserted = True
    try:
        notices_table.put_item(
            Item=item, ConditionExpression="attribute_not_exists(notice_id)",
            ReturnValuesOnConditionCheckFailure="ALL_OLD",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        prior = exc.response.get("Item", {})
        if not publish or prior.get("sns_pending") != {"BOOL": True}:
            return False
        # Conditional failure values use the low-level DynamoDB wire format.
        decoder = TypeDeserializer()
        item = {key: decoder.deserialize(value) for key, value in prior.items()}
        inserted = False

    if publish:
        del item["sns_pending"]
        emit_new_notice_event(delivery or {k: v for k, v in item.items() if k not in ("raw_row_json", "s3_object_key")})
        # A crash before this acknowledgment can repeat SNS. The matcher
        # deduplicates by recipient and revision. No additional IAM action.
        notices_table.put_item(
            Item=item,
            ConditionExpression="sns_pending = :pending AND created_at = :created",
            ExpressionAttributeValues={":pending": True, ":created": item["created_at"]},
        )
    return inserted


def emit_new_notice_event(notice: Dict[str, Any]) -> None:
    sns.publish(
        TopicArn=NEW_NOTICE_TOPIC_ARN,
        Message=json.dumps(notice, default=int),
        Subject="new_warn_notice",
    )


def _ca_dates(notices):
    # Fiscal workbooks are organized by processing date. A late filing can
    # have a much older notice date, even from outside this fiscal year.
    return {
        "coverage_start": min((n["processed_date"] for n in notices if n["processed_date"]), default=None),
        "newest_notice_date": max((n["notice_date"] for n in notices if n["notice_date"]), default=None),
    }


def _batch_digest(notices):
    return hashlib.sha256(json.dumps(notices, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _ca_archive(checkpoint):
    if checkpoint.get("s3_object_key"):
        return checkpoint["s3_object_key"]
    day = checkpoint["last_checked_at"][:10].replace("-", "/")
    digest = hashlib.sha256((checkpoint.get("etag") or "no-etag").encode()).hexdigest()[:16]
    return f"raw/CA_WARN_XLSX/{day}/warn_ca_{digest}.xlsx"


def _save_california(checkpoint, notices, key, enabled, since):
    # Keep legacy row keys for previews and retries. Only one representative
    # per filing can publish, using an ID independent of row order and site.
    deliveries = {}
    if enabled and since:
        archived = _ca_archive(checkpoint)
        previous = ShadowStorage(source_state_table, s3, RAW_BUCKET_NAME).get(archived)
        if checkpoint.get("s3_object_key") and not archived.endswith(hashlib.sha256(previous).hexdigest() + ".xlsx"):
            raise ValueError("Invalid prior California workbook")
        prior, _ = validate_ca_report(previous, {})
        events = filings.new_filings("CA", prior, notices, since, dt.datetime.now(dt.timezone.utc))
        deliveries = {event["notice_id"]: {**event, "source_url": WARN_CA_URL} for event in events}
    inserted = 0
    for notice in notices:
        delivery = deliveries.pop(filings.group_id(notice), None) if deliveries else None
        if put_notice_if_new(notice, SOURCE_ID, key, publish=bool(delivery) or (enabled and not since),
                             delivery=delivery):
            inserted += 1
    return inserted


def _resume_california(checkpoint):
    # A newer agency workbook might no longer contain an interrupted notice.
    # Resume the already approved immutable batch before checking the source.
    # The per-notice conditional write still decides which events need sending.
    pending = checkpoint.get("pending_batch")
    if not pending:
        return
    key = pending["key"]
    if not key.startswith("raw/CA_WARN_XLSX/") or "CA" not in os.getenv("ALERT_STATES", "CA").split(","):
        raise diagnostics.Failure("INFRASTRUCTURE_ERROR")
    data = ShadowStorage(source_state_table, s3, RAW_BUCKET_NAME).get(key)
    if not key.endswith("/warn_ca_" + hashlib.sha256(data).hexdigest() + ".xlsx"):
        raise diagnostics.Failure("INFRASTRUCTURE_ERROR")
    notices, _ = validate_ca_report(data, checkpoint)
    if _batch_digest(notices) != pending["digest"]:
        raise diagnostics.Failure("INFRASTRUCTURE_ERROR")
    _save_california(checkpoint, notices, key, True, pending.get("since"))
    source_state_table.update_item(
        Key={"source_id": SOURCE_ID}, UpdateExpression="REMOVE pending_batch",
        ConditionExpression="pending_batch = :batch", ExpressionAttributeValues={":batch": pending})
    del checkpoint["pending_batch"]


def _legacy_california(event, monitor=None):
    def read(function):
        if not monitor:
            return function(WARN_CA_URL)
        return diagnostics.retry(lambda: function(WARN_CA_URL, strict=True), SOURCES["CA"].retries)
    current_state = get_source_state(SOURCE_ID)
    if current_state.get("pending_batch"):
        if event.get("migration") or event.get("replay"):
            raise diagnostics.Failure("INFRASTRUCTURE_ERROR")
        _resume_california(current_state)
    etag, last_modified = read(fetch_head)
    if (not event.get("force") and not (monitor and monitor.needs_recheck())
            and not should_download(current_state, etag, last_modified)):
        if monitor:
            monitor.unchanged(current_state)
        now = utc_now_iso()
        source_state_table.put_item(Item={
            **current_state, "last_checked_at": now, "last_attempt": now,
            "last_success": now, "check_failures": 0,
        })
        return {"status": "skipped", "reason": "source unchanged"}

    content = read(download)
    if monitor:
        monitor.document(content, "xlsx")
    else:
        s3_key = upload_to_s3(content)
    notices, metadata = validate_ca_report(content, current_state)
    if monitor:
        monitor.validated(notices, metadata["period"])
        s3_key = upload_to_s3(content)
        monitor.sample["document"] = s3_key
    # Existing checkpoints keep their normal delivery path. Initial imports,
    # migrations and replays establish a quiet baseline.
    rollover = current_state.get("period") and current_state["period"] != metadata["period"]
    alerts_enabled = ("CA" in os.getenv("ALERT_STATES", "CA").split(",") and bool(current_state)
                      and not (rollover or event.get("replay") or event.get("migration")))
    since = os.getenv("NEW_FILINGS_FROM")
    if (monitor or since) and alerts_enabled:
        batch = {"key": s3_key, "digest": _batch_digest(notices)}
        if since:
            batch["since"] = since
        source_state_table.update_item(
            Key={"source_id": SOURCE_ID}, UpdateExpression="SET pending_batch = :batch",
            ConditionExpression="attribute_exists(source_id) AND attribute_not_exists(pending_batch)",
            ExpressionAttributeValues={":batch": batch})
    inserted = _save_california(current_state, notices, s3_key, alerts_enabled, since)

    now = utc_now_iso()
    source_state_table.put_item(Item={
        **current_state,
        **metadata,
        **_ca_dates(notices),
        "source_id": SOURCE_ID,
        "etag": etag or "",
        "last_modified": last_modified or "",
        "last_checked_at": now,
        "last_attempt": now,
        "last_success": now,
        "last_change": current_state.get("last_change", now) if not inserted and not rollover else now,
        "check_failures": 0,
        "validated_at": now,
        "s3_object_key": s3_key,
    })
    return {
        "status": "ok",
        "total_parsed": len(notices),
        "new_inserted": inserted,
        "s3_key": s3_key,
    }


def _ca_health(backend):
    checkpoint = get_source_state(SOURCE_ID)
    health = {"failures": checkpoint.get("check_failures", 0),
              "last_attempt": checkpoint.get("last_attempt", checkpoint.get("last_checked_at"))}
    if checkpoint.get("last_success"):
        return {**checkpoint, **health}

    # Bootstrap the first snapshot from the original collector's archived
    # workbook. Never trigger a download, write a notice or advance the cursor.
    stamp = checkpoint.get("last_checked_at")
    if stamp:
        key = _ca_archive(checkpoint)
        try:
            notices, _ = validate_ca_report(backend.get(key), {})
        except (ClientError, ValueError):
            # Old header-only checks didn't always have a matching archive.
            return health
        health.update(_ca_dates(notices), last_success=stamp)
    return health


def _publish_coverage(backend, states, now, *, published=frozenset()):
    enabled = set(filter(None, os.environ.get("ALERT_STATES", "").split(",")))
    if enabled - filings.APPROVED or enabled - (published | {"CA"}):
        raise ValueError("Unsupported live source")
    for state in states | published:
        backend.observe(state, now)
    # Terraform keeps California scheduled even when its alert switch is off.
    # Older shadow-only environments without ALERT_STATES have no CA route.
    live = {"CA": _ca_health(backend)} if "ALERT_STATES" in os.environ else {}
    snapshot = pipeline.snapshot(backend, states, now=now, live=live, published=published,
                                 alert_states=enabled)
    unhealthy = sum(row.get("check_status", row["status"]) in ("overdue", "failing")
                    or (row["code"] in enabled and not row.get("last_success"))
                    for row in snapshot["jurisdictions"])
    s3.put_object(Bucket=os.environ["COVERAGE_BUCKET"], Key="coverage.json",
                  Body=json.dumps(snapshot).encode(), ContentType="application/json",
                  CacheControl="public, max-age=300")
    report = {"event": "coverage_snapshot", "unhealthy": unhealthy}
    print(json.dumps(report))
    return report


def _probe(state, event, backend, now):
    if not os.environ.get("MONITORED_STATES") or event.get("replay") or event.get("migration"):
        return None
    policy = Policy.environment()
    if state not in policy.states:
        return None
    iso = pipeline._scheduled_time(event.get("scheduled_at"), now)
    slot = dt.datetime.fromisoformat(iso) if iso else None
    return Probe(DynamoJournal(source_state_table), backend, policy, state, now, slot)


def _legacy_failed(monitor):
    # A failed first run must never create a delivery checkpoint. Scheduled
    # retries can recover a slot but must not inflate public health counters.
    condition = "attribute_exists(source_id)"
    expression = "SET last_attempt = :now"
    values = {":now": utc_now_iso()}
    if monitor and monitor.scheduled:
        condition += " AND (attribute_not_exists(failure_slot) OR failure_slot < :slot)"
        expression += ", failure_slot = :slot"
        values[":slot"] = stamp(monitor.scheduled)
    if not monitor or monitor.scheduled:
        expression += " ADD check_failures :one"
        values[":one"] = 1
    try:
        source_state_table.update_item(Key={"source_id": SOURCE_ID}, ConditionExpression=condition,
                                       UpdateExpression=expression,
                                       ExpressionAttributeValues=values)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            print('{"event":"ca_health_update_failed"}')


def _california(event):
    if not os.environ.get("MONITORED_STATES"):
        try:
            return _legacy_california(event)
        except Exception:
            _legacy_failed(None)
            raise
    now = dt.datetime.now(dt.timezone.utc)
    if event.get("replay") or event.get("migration"):
        # In monitoring mode quiet checks cannot consume live notice IDs or
        # silently advance the delivery cursor. Keep historical replays local.
        try:
            data = diagnostics.retry(lambda: download(WARN_CA_URL, strict=True), SOURCES["CA"].retries)
            diagnostics.inspect_document(data, "xlsx", getattr(data, "content_type", None))
            notices, metadata = validate_ca_report(data, {})
            diagnostics.analyze("CA", notices, None, now, period=metadata["period"],
                                thresholds=Policy.environment().validation("CA"))
            return {"status": "replay", "total_parsed": len(notices), "new_inserted": 0}
        except Exception as exc:
            raise RuntimeError(f"CA replay {diagnostics.classify(exc)}") from None
    backend = ShadowStorage(source_state_table, s3, RAW_BUCKET_NAME)
    owner = uuid.uuid4().hex
    epoch = int(now.timestamp())
    if backend.claim("CA", owner, epoch, epoch + 180) is None:
        raise RuntimeError("CA collection busy")
    try:
        monitor = _probe("CA", event, backend, now)
        if monitor and monitor.duplicate():
            return {"state": "CA", "status": "duplicate"}
        try:
            result = _legacy_california(event, monitor)
        except Exception as exc:
            _legacy_failed(monitor)
            if not monitor:
                raise
            monitor.failed(exc)
            monitor.finish()
            raise RuntimeError(f"CA collection {monitor.category}") from None
        if monitor:
            monitor.finish()
        return result
    finally:
        backend.release("CA", owner)


def _publish_filing(notice, head):
    put_notice_if_new(notice, notice["state"] + "_WARN", head, publish=True)


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    # Delivery permission comes from the deployment, never the event.
    legacy_fields = {"force", "migration", "replay"}
    if not isinstance(event, dict):
        raise ValueError("Invalid ingestion event")
    if event.keys() <= legacy_fields or (
        event.get("state") == "CA" and event.get("legacy") is True
        and event.keys() <= legacy_fields | {"state", "legacy", "scheduled_at"}
    ):
        if any(type(event[name]) is not bool for name in legacy_fields & event.keys()):
            raise ValueError("Invalid California ingestion flag")
        if "scheduled_at" in event:
            pipeline._scheduled_time(event["scheduled_at"], dt.datetime.now(dt.timezone.utc))
        return _california(event)

    states = set(filter(None, os.getenv("COLLECTION_STATES", "").split(",")))
    if not states <= SOURCES.keys() - {"CA"} or (not states and "ALERT_STATES" not in os.environ):
        raise ValueError("Shadow collection disabled or invalid")
    published = set(filter(None, os.getenv("PUBLISHED_COLLECTION_STATES", "").split(",")))
    validation = set(filter(None, os.getenv("VALIDATION_STATES", "").split(",")))
    if published or validation:
        import state_feeds
        if (published & validation) or (states & (published | validation)):
            raise ValueError("Conflicting collection modes")
        state_feeds.sources(published | validation)
    enabled = set(filter(None, os.getenv("ALERT_STATES", "").split(",")))
    since = os.getenv("NEW_FILINGS_FROM")
    if (enabled - filings.APPROVED or enabled - (published | {"CA"}) or
            (enabled - {"CA"} and not since)):
        raise ValueError("Unapproved alert configuration")
    backend = ShadowStorage(source_state_table, s3, RAW_BUCKET_NAME)
    now = dt.datetime.now(dt.timezone.utc)
    if event == {"task": "coverage"}:
        return _publish_coverage(backend, states, now, published=published)
    state = event.get("state")
    if isinstance(state, str) and state in published | validation:
        if (event.keys() - {"state", "scheduled_at"} or
                ("scheduled_at" in event and (state in validation or not isinstance(event["scheduled_at"], str)))):
            raise ValueError("Invalid collection-only event")
        if state in enabled and not event.get("scheduled_at"):
            raise ValueError("Cannot consume a live checkpoint outside the schedule")
        config = SCHEDULES[state]
        day = now.astimezone(ZoneInfo(config["zone"])).date().isoformat() if config.get("once_daily") else None
        with requests.Session() as session:
            result = pipeline.run(state, backend, fetch=state_feeds.reader(state, session), now=now,
                                  scheduled_at=event.get("scheduled_at"), collector=state_feeds.collect,
                                  publish=_publish_filing if state in enabled else None, since=since, request_day=day)
        print(json.dumps(result))
        if result["status"] in ("busy", "failed"):
            raise RuntimeError(f"{state} collection {result['status']}")
        return result
    if (event.keys() - {"state", "scheduled_at", "replay"} or not isinstance(state, str)
            or state not in states or not isinstance(event.get("replay", False), bool)):
        raise ValueError("Unrecognized or disabled source")
    monitor = _probe(state, event, backend, now)
    if monitor and monitor.duplicate():
        return {"state": state, "status": "duplicate"}
    try:
        result = pipeline.run(state, backend, fetch=public_fetch, now=now, monitor=monitor,
                              scheduled_at=event.get("scheduled_at"), replay=event.get("replay", False))
    except Exception as exc:
        if not monitor:
            raise
        monitor.failed(exc)
        monitor.finish()
        raise RuntimeError(f"{state} collection {monitor.category}") from None
    if monitor and result["status"] in ("ok", "failed"):
        monitor.finish()
    print(json.dumps(result))
    if result["status"] in ("busy", "failed"):
        # Async Lambda retries require an error, not a successful invocation with an error body.
        raise RuntimeError(f"{state} collection {result['status']}")
    return result
