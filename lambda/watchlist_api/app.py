import json
import os
import re
import uuid
import base64
import hashlib
import hmac
import secrets
import time
from urllib.parse import quote
from datetime import datetime, timezone
from typing import Any, Dict, Tuple

import boto3
import monitoring
from watchlist_api import collector_admin
from botocore.exceptions import BotoCoreError, ClientError
from boto3.dynamodb.conditions import Attr, Key

dynamodb = boto3.resource("dynamodb")
ses = boto3.client("ses")

WATCHLISTS_TABLE = os.environ["WATCHLISTS_TABLE"]
NOTICES_TABLE = os.environ["NOTICES_TABLE"]
NOTIFICATIONS_TABLE = os.environ["NOTIFICATIONS_TABLE"]
USERS_TABLE = os.environ["USERS_TABLE"]
AUTH_RATE_LIMITS_TABLE = os.environ["AUTH_RATE_LIMITS_TABLE"]
AUTH_TOKEN_SECRET = os.environ["AUTH_TOKEN_SECRET"]
AUTH_TOKEN_TTL_SEC = int(os.environ.get("AUTH_TOKEN_TTL_SEC", "86400"))
RESET_TOKEN_TTL_SEC = int(os.environ.get("RESET_TOKEN_TTL_SEC", "3600"))
EMAIL_VERIFICATION_TTL_SEC = int(os.environ.get("EMAIL_VERIFICATION_TTL_SEC", "86400"))
ALERT_SENDER_EMAIL = os.environ["ALERT_SENDER_EMAIL"]
PASSWORD_RESET_FROM_EMAIL = os.environ["PASSWORD_RESET_FROM_EMAIL"]
WEB_APP_BASE_URL = os.environ["WEB_APP_BASE_URL"].rstrip("/")
DEFAULT_STATE = os.environ.get("DEFAULT_STATE", "CA")
MONITORING_ENABLED = os.environ.get("MONITORING_ENABLED") == "1"

watchlists_table = dynamodb.Table(WATCHLISTS_TABLE)
notices_table = dynamodb.Table(NOTICES_TABLE)
notifications_table = dynamodb.Table(NOTIFICATIONS_TABLE)
users_table = dynamodb.Table(USERS_TABLE)
auth_rate_limits_table = dynamodb.Table(AUTH_RATE_LIMITS_TABLE)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def response(status_code: int, body: Dict[str, Any], headers: Dict[str, str] | None = None) -> Dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json", **(headers or {})},
        "body": json.dumps(body),
    }


# Counters live in DynamoDB so concurrent Lambda instances share the same limits.
# The source budget is shared across public auth routes; email-sending routes
# have a second, tighter source budget. Account keys include nonexistent emails
# to avoid allowing unlimited guesses for accounts that have not signed up.
AUTH_SOURCE_LIMITS = (("auth_source", 30, 300),)
EMAIL_SOURCE_LIMIT = ("email_source", 10, 3600)
AUTH_ACCOUNT_LIMITS = {
    "signup": ("signup_account", 3, 3600),
    "login": ("login_account", 10, 900),
    "forgot-password": ("email_account", 3, 3600),
    "resend-verification": ("email_account", 3, 3600),
    "verify-email": ("verify_account", 10, 900),
    "reset-password": ("reset_account", 10, 900),
}
EMAIL_SENDING_ROUTES = {"signup", "forgot-password", "resend-verification"}


def consume_auth_budget(budget: str, identity: str, limit: int, window_sec: int) -> Tuple[str, int]:
    now = int(time.time())
    bucket = now // window_sec
    retry_after = max(1, (bucket + 1) * window_sec - now)
    identity_hash = hmac.new(
        AUTH_TOKEN_SECRET.encode("utf-8"),
        f"{budget}:{identity}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    try:
        auth_rate_limits_table.update_item(
            Key={"limit_key": f"{budget}#{bucket}#{identity_hash}"},
            UpdateExpression="SET expires_at = :expires_at ADD request_count :one",
            ConditionExpression=(
                Attr("request_count").not_exists() | Attr("request_count").lt(limit)
            ),
            ExpressionAttributeValues={
                ":expires_at": (bucket + 1) * window_sec + 60,
                ":one": 1,
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return "limited", retry_after
        return "error", retry_after
    except BotoCoreError:
        return "error", retry_after
    return "allowed", retry_after


def enforce_auth_budget(event: Dict[str, Any], route: str, dimension: str, identity: str = "") -> Dict[str, Any] | None:
    if dimension == "source":
        source_ip = str(event.get("requestContext", {}).get("http", {}).get("sourceIp") or "").strip()
        if not source_ip:
            print(json.dumps({"event": "rate_limit_error", "route": route, "dimension": dimension}))
            return response(503, {"message": "authentication temporarily unavailable"})
        budgets = AUTH_SOURCE_LIMITS + ((EMAIL_SOURCE_LIMIT,) if route in EMAIL_SENDING_ROUTES else ())
        identity = source_ip
    else:
        budgets = (AUTH_ACCOUNT_LIMITS[route],)

    for budget, limit, window_sec in budgets:
        result, retry_after = consume_auth_budget(budget, identity, limit, window_sec)
        if result == "allowed":
            continue
        if result == "error":
            print(json.dumps({"event": "rate_limit_error", "route": route, "dimension": dimension}))
            return response(503, {"message": "authentication temporarily unavailable"})

        print(json.dumps({"event": "rate_limit_exceeded", "route": route, "dimension": dimension}))
        if dimension == "account" and route in ("forgot-password", "resend-verification"):
            message = (
                "if that account exists, a reset link has been sent"
                if route == "forgot-password"
                else "if that unverified account exists, a new verification link has been sent"
            )
            return response(200, {"message": message})
        return response(429, {"message": "too many requests; try again later"}, {"Retry-After": str(retry_after)})
    return None


def parse_payload(event: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    raw_body = event.get("body") or "{}"
    if event.get("isBase64Encoded", False):
        return {}, "base64 body is not supported"
    try:
        payload = json.loads(raw_body)
    except (ValueError, TypeError, RecursionError):
        return {}, "invalid JSON body"

    if not isinstance(payload, dict):
        return {}, "JSON body must be an object"

    return payload, ""


def validate_email(email: str) -> bool:
    # Basic validation for MVP form submission.
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email or ""))


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")


def b64url_decode(value: str) -> bytes:
    padding = "=" * ((4 - len(value) % 4) % 4)
    return base64.urlsafe_b64decode(value + padding)


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    iterations = 200000
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        iterations,
    ).hex()
    return f"pbkdf2_sha256${iterations}${salt}${digest}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iteration_text, salt, expected_digest = encoded.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(iteration_text)
    except (ValueError, TypeError):
        return False

    actual_digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        iterations,
    ).hex()
    return hmac.compare_digest(actual_digest, expected_digest)


def issue_token(user_id: str, email: str) -> str:
    payload = {
        "sub": user_id,
        "email": email,
        "purpose": "auth",
        "exp": int(time.time()) + AUTH_TOKEN_TTL_SEC,
    }
    payload_encoded = b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(
        AUTH_TOKEN_SECRET.encode("utf-8"),
        payload_encoded.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return f"{payload_encoded}.{b64url_encode(signature)}"


def validate_token(token: str) -> Tuple[Dict[str, Any], str]:
    if not token or "." not in token:
        return {}, "invalid token"

    payload_encoded, signature_encoded = token.split(".", 1)
    expected_signature = hmac.new(
        AUTH_TOKEN_SECRET.encode("utf-8"),
        payload_encoded.encode("utf-8"),
        hashlib.sha256,
    ).digest()

    if not signature_encoded.isascii() or not hmac.compare_digest(signature_encoded, b64url_encode(expected_signature)):
        return {}, "invalid token"

    try:
        payload = json.loads(b64url_decode(payload_encoded))
    except ValueError:
        return {}, "invalid token"

    if not isinstance(payload, dict) or type(payload.get("exp")) is not int:
        return {}, "invalid token"
    if payload["exp"] <= int(time.time()):
        return {}, "token expired"

    if payload.get("purpose") != "auth" or not all(
        isinstance(payload.get(key), str) and payload[key] for key in ("sub", "email")
    ):
        return {}, "invalid token"

    return payload, ""


def issue_password_reset_token(user_id: str, email: str, signup_id=None) -> str:
    payload = {
        "sub": user_id,
        "email": email,
        "purpose": "password_reset",
        "signup_id": signup_id,
        "exp": int(time.time()) + RESET_TOKEN_TTL_SEC,
    }
    payload_encoded = b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(
        AUTH_TOKEN_SECRET.encode("utf-8"),
        payload_encoded.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return f"{payload_encoded}.{b64url_encode(signature)}"


def validate_password_reset_token(token: str) -> Tuple[Dict[str, Any], str]:
    if not token or "." not in token:
        return {}, "invalid reset token"

    payload_encoded, signature_encoded = token.split(".", 1)
    expected_signature = hmac.new(
        AUTH_TOKEN_SECRET.encode("utf-8"),
        payload_encoded.encode("utf-8"),
        hashlib.sha256,
    ).digest()

    try:
        actual_signature = b64url_decode(signature_encoded)
        payload = json.loads(b64url_decode(payload_encoded).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        return {}, "invalid reset token"

    if not hmac.compare_digest(actual_signature, expected_signature):
        return {}, "invalid reset token"

    if int(payload.get("exp", 0)) <= int(time.time()):
        return {}, "reset token expired"

    if not payload.get("sub") or not payload.get("email") or payload.get("purpose") != "password_reset":
        return {}, "invalid reset token"

    return payload, ""


def issue_email_verification_token(user_id: str, email: str) -> str:
    payload = {
        "sub": user_id,
        "email": email,
        "purpose": "email_verification",
        "nonce": secrets.token_urlsafe(16),
        "exp": int(time.time()) + EMAIL_VERIFICATION_TTL_SEC,
    }
    payload_encoded = b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(
        AUTH_TOKEN_SECRET.encode("utf-8"),
        payload_encoded.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return f"{payload_encoded}.{b64url_encode(signature)}"


def validate_email_verification_token(token: str) -> Tuple[Dict[str, Any], str]:
    if not token or "." not in token:
        return {}, "invalid verification link"

    payload_encoded, signature_encoded = token.split(".", 1)
    expected_signature = hmac.new(
        AUTH_TOKEN_SECRET.encode("utf-8"),
        payload_encoded.encode("utf-8"),
        hashlib.sha256,
    ).digest()

    try:
        actual_signature = b64url_decode(signature_encoded)
        payload = json.loads(b64url_decode(payload_encoded).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        return {}, "invalid verification link"

    if not hmac.compare_digest(actual_signature, expected_signature):
        return {}, "invalid verification link"
    if int(payload.get("exp", 0)) <= int(time.time()):
        return {}, "verification link expired"
    if (
        not payload.get("sub")
        or not payload.get("email")
        or payload.get("purpose") != "email_verification"
        or not payload.get("nonce")
    ):
        return {}, "invalid verification link"

    return payload, ""


def hash_verification_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_bearer_token(event: Dict[str, Any]) -> str:
    headers = event.get("headers") or {}
    auth_header = headers.get("authorization") or headers.get("Authorization") or ""
    parts = auth_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return ""
    return parts[1].strip()


def authenticate(event: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    token = get_bearer_token(event)
    return validate_token(token)


def format_subscription(item: Dict[str, Any]) -> Dict[str, Any]:
    states = item.get("states") or []
    company = monitoring.watch_name(item)
    return {
        "watch_id": item.get("watch_id"),
        "email": item.get("email"),
        "company": company,
        "state": str(states[0] if states else DEFAULT_STATE),
        "min_employees": int(item.get("min_employees", 0)),
        "is_enabled": bool(item.get("is_enabled", True)),
        "created_at": item.get("created_at"),
    }


def parse_bool(value: Any) -> Tuple[bool, str]:
    if isinstance(value, bool):
        return value, ""
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True, ""
        if lowered in ("false", "0", "no"):
            return False, ""
    return False, "is_enabled must be a boolean"


def find_existing_matches(watch, limit=10):
    # Scan all pages so the count is accurate and the single preview is the newest.
    alert_states = monitoring.alert_states() if MONITORING_ENABLED else None
    kwargs = {}
    count = 0
    matches = []
    while True:
        page = notices_table.scan(**kwargs)
        for item in page.get("Items", []):
            if alert_states is not None and item.get("state") not in alert_states:
                continue
            if monitoring.matches(item, watch, monitoring=MONITORING_ENABLED):
                count += 1
                matches.append(format_notice(item))
        matches.sort(key=lambda n: (n["notice_date"] or "", n["notice_id"]), reverse=True)
        del matches[limit:]
        if not page.get("LastEvaluatedKey"):
            return {"match_count": count, "matches": matches}
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def send_password_reset_email(email: str, reset_token: str) -> None:
    reset_url = f"{WEB_APP_BASE_URL}/reset-password.html?token={quote(reset_token, safe='')}"
    subject = "Reset your WARNwatcher password"
    body = (
        "We received a request to reset your password.\n\n"
        f"Reset link: {reset_url}\n\n"
        f"This link expires in {RESET_TOKEN_TTL_SEC // 60} minutes.\n"
        "If you did not request this change, you can ignore this email."
    )
    ses.send_email(
        Source=PASSWORD_RESET_FROM_EMAIL,
        Destination={"ToAddresses": [email]},
        Message={
            "Subject": {"Data": subject},
            "Body": {
                "Text": {"Data": body}
            },
        },
    )


def send_verification_email(email: str, verification_token: str) -> None:
    verification_url = f"{WEB_APP_BASE_URL}/verify-email.html?token={quote(verification_token, safe='')}"
    subject = "Verify your WARNwatcher email"
    body = (
        "Welcome to WARNwatcher. Verify your email address to finish creating your account.\n\n"
        f"Verify and sign in: {verification_url}\n\n"
        f"This link expires in {EMAIL_VERIFICATION_TTL_SEC // 3600} hours.\n"
        "If you did not create this account, you can ignore this email."
    )
    ses.send_email(
        Source=PASSWORD_RESET_FROM_EMAIL,
        Destination={"ToAddresses": [email]},
        Message={
            "Subject": {"Data": subject},
            "Body": {"Text": {"Data": body}},
        },
    )


def send_immediate_match_email(email: str, company: str, matches: list[Dict[str, Any]]) -> None:
    subject = f"WARNwatcher immediate match: {company}"
    lines = [
        "Your new subscription matched existing WARN notice(s):",
        "",
    ]
    for idx, match in enumerate(matches, start=1):
        lines.extend(
            [
                f"{idx}. {match.get('company', 'Unknown company')}",
                f"   Type: {match.get('notice_label') or match.get('notice_type') or 'Unknown'}",
                f"   Notice ID: {match.get('notice_id', 'n/a')}",
                f"   State: {match.get('state', 'n/a')}",
                f"   City: {match.get('city', 'n/a')}",
                f"   Employees affected: {match.get('employees_affected', 'n/a')}",
                f"   Notice date: {match.get('notice_date') or 'Unknown'}",
                f"   Official source: {match.get('source_url') or 'Unavailable'}",
                "",
            ]
        )
    body = "\n".join(lines).strip()
    ses.send_email(
        Source=ALERT_SENDER_EMAIL,
        Destination={"ToAddresses": [email]},
        Message={
            "Subject": {"Data": subject},
            "Body": {"Text": {"Data": body}},
        },
    )


def handle_signup(event: Dict[str, Any]) -> Dict[str, Any]:
    rate_response = enforce_auth_budget(event, "signup", "source")
    if rate_response is not None:
        return rate_response
    payload, error = parse_payload(event)
    if error:
        return response(400, {"message": error})

    email = str(payload.get("email") or "").strip().lower()
    password = str(payload.get("password") or "")

    if not validate_email(email):
        return response(400, {"message": "a valid email is required"})
    if len(password) < 8:
        return response(400, {"message": "password must be at least 8 characters"})

    rate_response = enforce_auth_budget(event, "signup", "account", email)
    if rate_response is not None:
        return rate_response

    user_id = f"email#{email}"
    verification_token = issue_email_verification_token(user_id, email)

    try:
        users_table.put_item(
            Item={
                "user_id": user_id,
                "email": email,
                "password_hash": hash_password(password),
                "signup_id": str(uuid.uuid4()),
                "email_verified": False,
                "verification_token_hash": hash_verification_token(verification_token),
                "verification_expires_at": int(time.time()) + EMAIL_VERIFICATION_TTL_SEC,
                "verification_sent_at": int(time.time()),
                "created_at": utc_now_iso(),
            },
            ConditionExpression="attribute_not_exists(user_id)",
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code == "ConditionalCheckFailedException":
            return response(409, {"message": "account already exists"})
        return response(500, {"message": "failed to create account"})

    try:
        send_verification_email(email, verification_token)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "send_failed")
        print(f"verification_email_failed code={code}")
        # Permit an immediate resend when the first SES attempt did not leave Lambda.
        try:
            users_table.update_item(
                Key={"user_id": user_id},
                UpdateExpression="SET verification_sent_at = :not_sent",
                ConditionExpression="verification_token_hash = :hash",
                ExpressionAttributeValues={":not_sent": 0, ":hash": hash_verification_token(verification_token)},
            )
        except ClientError:
            print("verification_resend_unlock_failed")
        return response(
            201,
            {
                "message": "account created, but the verification email could not be sent; request a new link",
                "verification_required": True,
                "email_sent": False,
            },
        )

    return response(
        201,
        {
            "message": "account created; check your email to verify and sign in",
            "verification_required": True,
            "email_sent": True,
        },
    )


def handle_verify_email(event: Dict[str, Any]) -> Dict[str, Any]:
    rate_response = enforce_auth_budget(event, "verify-email", "source")
    if rate_response is not None:
        return rate_response
    payload, error = parse_payload(event)
    if error:
        return response(400, {"message": error})

    verification_token = str(payload.get("token") or "").strip()
    token_payload, token_error = validate_email_verification_token(verification_token)
    if token_error:
        return response(400, {"message": token_error})

    rate_response = enforce_auth_budget(event, "verify-email", "account", str(token_payload["sub"]))
    if rate_response is not None:
        return rate_response

    user_id = str(token_payload["sub"])
    email = str(token_payload["email"])
    user = users_table.get_item(Key={"user_id": user_id}).get("Item")
    if not user or str(user.get("email") or "") != email:
        return response(400, {"message": "invalid verification link"})

    if user.get("email_verified") is True:
        return response(400, {"message": "email is already verified; sign in with your password"})

    expected_hash = str(user.get("verification_token_hash") or "")
    if not expected_hash or not hmac.compare_digest(expected_hash, hash_verification_token(verification_token)):
        return response(400, {"message": "invalid or superseded verification link"})
    if int(user.get("verification_expires_at", 0)) <= int(time.time()):
        return response(400, {"message": "verification link expired"})

    try:
        users_table.update_item(
            Key={"user_id": user_id},
            UpdateExpression=(
                "SET email_verified = :verified, email_verified_at = :verified_at "
                "REMOVE verification_token_hash, verification_expires_at, verification_sent_at"
            ),
            ExpressionAttributeValues={
                ":verified": True,
                ":verified_at": utc_now_iso(),
                ":expected_hash": expected_hash,
            },
            ConditionExpression="verification_token_hash = :expected_hash",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return response(400, {"message": "invalid or already-used verification link"})
        return response(500, {"message": "failed to verify email"})

    access_token = issue_token(user_id, email)
    return response(
        200,
        {
            "message": "email verified",
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": AUTH_TOKEN_TTL_SEC,
            "email": email,
        },
    )


def handle_resend_verification(event: Dict[str, Any]) -> Dict[str, Any]:
    rate_response = enforce_auth_budget(event, "resend-verification", "source")
    if rate_response is not None:
        return rate_response
    payload, error = parse_payload(event)
    if error:
        return response(400, {"message": error})

    email = str(payload.get("email") or "").strip().lower()
    if not validate_email(email):
        return response(400, {"message": "a valid email is required"})

    rate_response = enforce_auth_budget(event, "resend-verification", "account", email)
    if rate_response is not None:
        return rate_response

    generic_message = "if that unverified account exists, a new verification link has been sent"
    user_id = f"email#{email}"
    user = users_table.get_item(Key={"user_id": user_id}).get("Item")
    # A missing flag denotes an account created before verification was introduced.
    if not user or user.get("email_verified") is not False:
        return response(200, {"message": generic_message})

    now = int(time.time())
    if now - int(user.get("verification_sent_at", 0)) < 60:
        return response(200, {"message": generic_message})

    verification_token = issue_email_verification_token(user_id, email)
    # Do not overwrite the verification link for a newer signup at the same address.
    same_signup = (Attr("signup_id").eq(user["signup_id"]) if "signup_id" in user
                   else Attr("signup_id").not_exists())
    try:
        users_table.update_item(
            Key={"user_id": user_id},
            UpdateExpression=(
                "SET verification_token_hash = :token_hash, "
                "verification_expires_at = :expires_at, verification_sent_at = :sent_at"
            ),
            ExpressionAttributeValues={
                ":token_hash": hash_verification_token(verification_token),
                ":expires_at": now + EMAIL_VERIFICATION_TTL_SEC,
                ":sent_at": now,
            },
            ConditionExpression=Attr("email_verified").eq(False) & same_signup,
        )
        send_verification_email(email, verification_token)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return response(200, {"message": generic_message})
        print("resend_verification_failed")
        return response(500, {"message": "failed to send verification email"})

    return response(200, {"message": generic_message})


def handle_login(event: Dict[str, Any]) -> Dict[str, Any]:
    rate_response = enforce_auth_budget(event, "login", "source")
    if rate_response is not None:
        return rate_response
    payload, error = parse_payload(event)
    if error:
        return response(400, {"message": error})

    email = str(payload.get("email") or "").strip().lower()
    password = str(payload.get("password") or "")

    if not validate_email(email) or not password:
        return response(400, {"message": "email and password are required"})

    rate_response = enforce_auth_budget(event, "login", "account", email)
    if rate_response is not None:
        return rate_response

    user_id = f"email#{email}"
    result = users_table.get_item(Key={"user_id": user_id})
    user = result.get("Item")
    if not user:
        return response(401, {"message": "invalid credentials"})

    if not verify_password(password, str(user.get("password_hash") or "")):
        return response(401, {"message": "invalid credentials"})

    # Accounts created before verification was introduced have no flag and remain usable.
    if user.get("email_verified") is False:
        return response(403, {"message": "verify your email before signing in", "verification_required": True})

    token = issue_token(user_id, email)
    return response(
        200,
        {
            "message": "login successful",
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": AUTH_TOKEN_TTL_SEC,
            "email": email,
        },
    )


def handle_forgot_password(event: Dict[str, Any]) -> Dict[str, Any]:
    rate_response = enforce_auth_budget(event, "forgot-password", "source")
    if rate_response is not None:
        return rate_response
    payload, error = parse_payload(event)
    if error:
        return response(400, {"message": error})

    email = str(payload.get("email") or "").strip().lower()
    if not validate_email(email):
        return response(400, {"message": "a valid email is required"})

    rate_response = enforce_auth_budget(event, "forgot-password", "account", email)
    if rate_response is not None:
        return rate_response

    user_id = f"email#{email}"
    result = users_table.get_item(Key={"user_id": user_id})
    user = result.get("Item")
    if not user:
        # Avoid account enumeration.
        return response(200, {"message": "if that account exists, a reset link has been sent"})

    reset_token = issue_password_reset_token(user_id, email, user.get("signup_id"))
    try:
        send_password_reset_email(email, reset_token)
    except (ClientError, BotoCoreError) as exc:
        # A provider error message can include an email address. Log only
        # known error codes, never the recipient, reset token or raw exception.
        code = "TransportError"
        if isinstance(exc, ClientError):
            code = exc.response.get("Error", {}).get("Code")
            if code not in ("MessageRejected", "AccessDenied", "Throttling", "AccountSendingPaused",
                            "MailFromDomainNotVerified", "ConfigurationSetDoesNotExist"):
                code = "OtherServiceError"
        print(json.dumps({"event": "reset_email_failed", "code": code}))
        return response(500, {"message": "failed to send reset email"})

    return response(200, {"message": "if that account exists, a reset link has been sent"})


def handle_reset_password(event: Dict[str, Any]) -> Dict[str, Any]:
    rate_response = enforce_auth_budget(event, "reset-password", "source")
    if rate_response is not None:
        return rate_response
    payload, error = parse_payload(event)
    if error:
        return response(400, {"message": error})

    reset_token = str(payload.get("token") or "").strip()
    new_password = str(payload.get("password") or "")
    if len(new_password) < 8:
        return response(400, {"message": "password must be at least 8 characters"})

    token_payload, token_error = validate_password_reset_token(reset_token)
    if token_error:
        return response(400, {"message": token_error})

    rate_response = enforce_auth_budget(event, "reset-password", "account", str(token_payload["sub"]))
    if rate_response is not None:
        return rate_response

    user_id = str(token_payload["sub"])
    # The email key can be reused after unverified-account cleanup. A reset
    # link must never apply to a later signup. Keep pre-upgrade links usable.
    values = {":password_hash": hash_password(new_password), ":updated_at": utc_now_iso()}
    condition = "attribute_exists(user_id) AND attribute_not_exists(signup_id)"
    if token_payload.get("signup_id"):
        values[":signup_id"] = token_payload["signup_id"]
        condition = "signup_id = :signup_id"
    try:
        users_table.update_item(
            Key={"user_id": user_id},
            UpdateExpression="SET password_hash = :password_hash, updated_at = :updated_at",
            ExpressionAttributeValues=values,
            ConditionExpression=condition,
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code == "ConditionalCheckFailedException":
            return response(400, {"message": "invalid reset token"})
        print(f"reset_password_update_failed code={code}")
        if code in ("AccessDeniedException", "UnauthorizedOperation"):
            return response(500, {"message": "server missing permission to update user password"})
        return response(500, {"message": "failed to reset password"})

    return response(200, {"message": "password reset successful"})


def user_watches(user_id, *, projection=None):
    kwargs = {"KeyConditionExpression": Key("user_id").eq(user_id), "ConsistentRead": True}
    if projection:
        kwargs["ProjectionExpression"] = projection
    items = []
    while True:
        page = watchlists_table.query(**kwargs)
        items.extend(page.get("Items", []))
        if not page.get("LastEvaluatedKey"):
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def account_role(user):
    email = user.get("email")
    if user.get("email_verified") is not True or not isinstance(email, str):
        return "user"
    if email != email.strip().lower() or not validate_email(email) or user.get("user_id") != f"email#{email}":
        return "user"
    # Preserve legacy single-digest configurations. Only server-side settings
    # can add an administrator. Re-evaluate them on every directory request.
    digests = os.environ.get("ADMIN_EMAIL_SHA256", "").split(",")
    if not all(re.fullmatch(r"[0-9a-fA-F]{64}", digest) for digest in digests):
        return "user"
    actual = hashlib.sha256(email.encode()).hexdigest()
    return "admin" if any(hmac.compare_digest(actual, digest.lower()) for digest in digests) else "user"


def admin_cursor(user_id):
    # Sign the scan position in a separate domain from session and email tokens.
    position = b64url_encode(user_id.encode())
    tag = hmac.digest(AUTH_TOKEN_SECRET.encode(), f"admin/users:{position}".encode(), "sha256")
    return f"{position}.{b64url_encode(tag)}"


def cursor_user_id(cursor):
    # Unpadded base64url for a DynamoDB partition key (up to 2048 bytes) and a SHA-256 tag.
    if not isinstance(cursor, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,2731}\.[A-Za-z0-9_-]{43}", cursor):
        return None
    try:
        user_id = b64url_decode(cursor.split(".")[0]).decode()
    except ValueError:
        return None
    return user_id if hmac.compare_digest(cursor, admin_cursor(user_id)) else None


def admin_user_summary(user):
    companies, active = set(), set()
    for watch in user_watches(user["user_id"], projection="company, patterns, is_enabled"):
        key = monitoring.company_key(monitoring.watch_name(watch))
        if key:
            companies.add(key)
            if watch.get("is_enabled", True):
                active.add(key)
    verified = user.get("email_verified")
    return {
        "email": user["email"] if isinstance(user.get("email"), str) else "",
        "role": account_role(user),
        "email_verified": verified if isinstance(verified, bool) else None,
        "created_at": user.get("created_at") if isinstance(user.get("created_at"), str) else None,
        "email_verified_at": user.get("email_verified_at") if isinstance(user.get("email_verified_at"), str) else None,
        "company_count": len(companies),
        "active_company_count": len(active),
    }


def handle_accounts(event, method, path):
    if method != ("GET" if path == "/me" else "POST"):
        return response(405, {"message": "method not allowed"})
    claims, error = authenticate(event)
    if error or claims["sub"] != f"email#{claims['email']}":
        return response(401, {"message": "authentication required"})
    user = users_table.get_item(
        Key={"user_id": claims["sub"]}, ConsistentRead=True,
        ProjectionExpression="user_id, email, email_verified",
    ).get("Item")
    if not user or user["user_id"] != claims["sub"] or user.get("email") != claims["email"]:
        return response(401, {"message": "authentication required"})
    role = account_role(user)
    if path == "/me":
        return response(200, {"role": role})
    if role != "admin":
        return response(403, {"message": "administrator access required"})

    payload, error = parse_payload(event)
    if error:
        return response(400, {"message": "invalid request"})
    if path in collector_admin.ACTIONS:
        return response(*collector_admin.request(path, payload))
    if payload.keys() - {"cursor"}:
        return response(400, {"message": "invalid request"})
    scan = {
        "ConsistentRead": True, "Limit": 25, "Select": "SPECIFIC_ATTRIBUTES",
        "ProjectionExpression": "user_id, email, email_verified, created_at, email_verified_at",
    }
    if "cursor" in payload:
        user_id = cursor_user_id(payload["cursor"])
        if not user_id:
            return response(400, {"message": "invalid cursor"})
        scan["ExclusiveStartKey"] = {"user_id": user_id}
    page = users_table.scan(**scan)
    last = page.get("LastEvaluatedKey")
    return response(200, {
        "users": [admin_user_summary(item) for item in page["Items"]],
        "next_cursor": admin_cursor(last["user_id"]) if last else None,
    })


def company_limit(user):
    return 100 if user.get("pilot_enabled") is True else 5


def change_watch(user_id, watch_id, fields, *, create=False, skip_existing=False):
    """Serialize all pilot mutations with the account's optimistic version.

    Read the version BEFORE a strongly consistent, paginated query. A concurrent
    create, edit or delete invalidates that snapshot and retries the whole check.
    No client-controlled fields can supply the pilot entitlement or version.
    """
    key = {"user_id": user_id, "watch_id": watch_id}
    allowed_states = monitoring.alert_states() | {"ALL"}
    for attempt in range(5):
        user = users_table.get_item(Key={"user_id": user_id}, ConsistentRead=True).get("Item")
        if not user:
            return None, response(401, {"message": "authentication required"})
        version = int(user.get("watch_version", 0))
        watches = {w["watch_id"]: w for w in user_watches(user_id)}
        if not create and watch_id not in watches:
            return None, response(404, {"message": "subscription not found"})
        before = {monitoring.company_key(monitoring.watch_name(w)) for w in watches.values()}
        # Recheck on every transaction retry. An import must never widen or
        # reactivate a watch the user already has, even for a different state.
        if create and skip_existing and monitoring.company_key(fields["company"]) in before:
            return None, None
        if fields is None:
            updated = None
            operation = {"Delete": {"TableName": WATCHLISTS_TABLE, "Key": key}}
        else:
            old = watches.get(watch_id, {})
            updated = {**old, **fields, **key}
            states = updated.get("states", [])
            if states != old.get("states") and not allowed_states.issuperset(states):
                return None, response(400, {"message": "Choose an available state or all monitored states."})
            watches[watch_id] = updated
            after = {monitoring.company_key(monitoring.watch_name(w)) for w in watches.values()}
            limit = company_limit(user)
            if len(after) > max(limit, len(before)):
                return None, response(409, {"message": f"You can watch up to {limit} distinct companies. Remove one to add another."})
            operation = {"Put": {"TableName": WATCHLISTS_TABLE, "Item": updated}}
        guard = {
            "TableName": USERS_TABLE, "Key": {"user_id": user_id},
            "UpdateExpression": "SET watch_version = :next",
            "ConditionExpression": "attribute_exists(user_id) AND (attribute_not_exists(watch_version) OR watch_version = :old)",
            "ExpressionAttributeValues": {":old": version, ":next": version + 1},
        }
        try:
            dynamodb.meta.client.transact_write_items(TransactItems=[{"Update": guard}, operation])
            return updated, None
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            time.sleep(0.01 * (2 ** attempt))
    return None, response(409, {"message": "Watches changed at the same time. Refresh and try again."})


def handle_subscribe(event: Dict[str, Any]) -> Dict[str, Any]:
    token_payload, token_error = authenticate(event)
    if token_error:
        return response(401, {"message": "authentication required"})
    payload, error = parse_payload(event)
    if error:
        return response(400, {"message": error})
    importing = "import_watch" in payload
    if importing:
        # Never let a list import fall through to the legacy history email.
        if not MONITORING_ENABLED:
            return response(403, {"message": "Watch imports are unavailable."})
        name = payload.get("company")
        minimum = payload.get("min_employees")
        if (payload["import_watch"] is not True or payload.get("state") != "ALL"
                or type(minimum) is not int or minimum != 0
                or not isinstance(name, str) or len(name.strip()) > 200
                or re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", name)):
            return response(400, {"message": "Invalid watch import."})
    company = str(payload.get("company") or "").strip()
    if not monitoring.company_key(company):
        return response(400, {"message": "company is required"})
    try:
        min_employees = int(payload.get("min_employees") or 0)
    except (ValueError, TypeError):
        return response(400, {"message": "min_employees must be an integer"})
    if min_employees < 0:
        return response(400, {"message": "min_employees must be >= 0"})

    user_id, email = str(token_payload["sub"]), str(token_payload["email"])
    watch_id = str(uuid.uuid4())
    watch = {
        "user_id": user_id, "watch_id": watch_id, "email": email, "is_enabled": True,
        "company": company, "patterns": [re.escape(company)],
        "states": [str(payload.get("state") or DEFAULT_STATE).strip().upper()],
        "min_employees": min_employees, "created_at": utc_now_iso(),
    }
    if MONITORING_ENABLED:
        watch["match_version"] = 2
        created, failure = change_watch(user_id, watch_id, watch, create=True, skip_existing=importing)
        if failure:
            return failure
        if importing:
            # The browser already showed prior matches. Skip the scan and all delivery work.
            if not created:
                return response(200, {"already_watched": True, "immediate_email_sent": False})
            return response(201, {"watch_id": watch_id, "user_id": user_id, "immediate_email_sent": False})
    else:
        watchlists_table.put_item(Item=watch)

    preview = find_existing_matches(watch, limit=1 if MONITORING_ENABLED else 10)
    sent = 0
    email_error = ""
    if not MONITORING_ENABLED:
        # Keep the old client's immediate digest. Claim only previously unsent matches.
        claims, unsent = [], []
        try:
            for match in preview["matches"]:
                claim = monitoring.claim(notifications_table, match, user_id)
                if claim:
                    claims.append(claim)
                    unsent.append(match)
            if claims:
                monitoring.finish(notifications_table, claims, lambda: send_immediate_match_email(email, company, unsent))
                sent = len(claims)
        except (ClientError, BotoCoreError, RuntimeError):
            email_error = "send_failed"

    return response(201, {
        "message": "subscription created", "user_id": user_id, "watch_id": watch_id,
        "existing_match_count": preview["match_count"], "existing_matches": preview["matches"],
        "immediate_notified_count": sent, "immediate_email_sent": bool(sent),
        "immediate_email_error": email_error,
    })


def handle_list_subscriptions(event: Dict[str, Any]) -> Dict[str, Any]:
    token_payload, token_error = authenticate(event)
    if token_error:
        return response(401, {"message": "authentication required"})
    user_id = str(token_payload["sub"])
    result = {}
    if MONITORING_ENABLED:
        user = users_table.get_item(Key={"user_id": user_id}, ConsistentRead=True).get("Item")
        if not user:
            return response(401, {"message": "authentication required"})
        result["company_limit"] = company_limit(user)
    result["subscriptions"] = [format_subscription(item) for item in user_watches(user_id)]
    return response(200, result)


def format_notice(item):
    # Do not expose raw rows or private ingestion diagnostics. DynamoDB numbers
    # (including nested site counts and changes) arrive as Decimal.
    fields = (
        "notice_id", "company", "state", "city", "county", "employees_affected",
        "notice_date", "effective_date", "received_at", "source_id",
        "received_date", "first_seen_at", "notice_type", "layoff_type", "source_notice_number",
        "worksites", "revision", "changed_fields", "status", "count_scope",
    )
    result = {key: item.get(key) for key in fields}
    result["notice_label"] = monitoring.notice_label(item)
    result["source_url"] = item.get("source_url") or monitoring.SOURCE_LINKS.get(item.get("state"))
    return json.loads(json.dumps(result, default=int))


def handle_list_notices(event: Dict[str, Any]) -> Dict[str, Any]:
    token_payload, token_error = authenticate(event)
    if token_error:
        return response(401, {"message": "authentication required"})

    del token_payload  # authenticated access only

    start_key = None
    all_items: list[Dict[str, Any]] = []
    max_items = 2000

    while True:
        kwargs: Dict[str, Any] = {}
        if start_key:
            kwargs["ExclusiveStartKey"] = start_key
        result = notices_table.scan(**kwargs)
        all_items.extend(result.get("Items") or [])
        if len(all_items) >= max_items:
            all_items = all_items[:max_items]
            break
        start_key = result.get("LastEvaluatedKey")
        if not start_key:
            break

    notices = [format_notice(item) for item in all_items]
    notices.sort(
        key=lambda n: (
            str(n.get("notice_date") or ""),
            str(n.get("company") or "").lower(),
            str(n.get("notice_id") or ""),
        ),
        reverse=True,
    )

    return response(200, {"notices": notices, "count": len(notices), "truncated": len(all_items) >= max_items})


def handle_update_subscription(event: Dict[str, Any], watch_id: str) -> Dict[str, Any]:
    token_payload, token_error = authenticate(event)
    if token_error:
        return response(401, {"message": "authentication required"})

    payload, error = parse_payload(event)
    if error:
        return response(400, {"message": error})

    company = payload.get("company")
    state = payload.get("state")
    min_employees = payload.get("min_employees")
    is_enabled = payload.get("is_enabled")

    update_parts = []
    expression_attribute_values: Dict[str, Any] = {}
    expression_attribute_names: Dict[str, str] = {}

    if company is not None:
        company = str(company).strip()
        if not monitoring.company_key(company):
            return response(400, {"message": "company cannot be empty"})
        update_parts.extend(["company = :company", "patterns = :patterns"])
        expression_attribute_values[":company"] = company
        expression_attribute_values[":patterns"] = [re.escape(company)]

    if state is not None:
        state = str(state).strip().upper()
        if len(state) != 2 and not (MONITORING_ENABLED and state == "ALL"):
            return response(400, {"message": "state must be a 2-letter code"})
        update_parts.append("states = :states")
        expression_attribute_values[":states"] = [state]

    if min_employees is not None:
        try:
            min_employees = int(min_employees)
        except (TypeError, ValueError):
            return response(400, {"message": "min_employees must be an integer"})
        if min_employees < 0:
            return response(400, {"message": "min_employees must be >= 0"})
        update_parts.append("min_employees = :min_employees")
        expression_attribute_values[":min_employees"] = min_employees

    if is_enabled is not None:
        parsed_is_enabled, bool_error = parse_bool(is_enabled)
        if bool_error:
            return response(400, {"message": bool_error})
        update_parts.append("is_enabled = :is_enabled")
        expression_attribute_values[":is_enabled"] = parsed_is_enabled

    if not update_parts:
        return response(400, {"message": "no editable fields provided"})

    if MONITORING_ENABLED:
        fields = {name[1:]: value for name, value in expression_attribute_values.items()}
        if "company" in fields:
            fields["match_version"] = 2
        updated, failure = change_watch(str(token_payload["sub"]), watch_id, fields)
        if failure:
            return failure
        return response(200, {"message": "subscription updated", "subscription": format_subscription(updated)})

    expression_attribute_names["#uid"] = "user_id"
    expression_attribute_names["#wid"] = "watch_id"

    try:
        result = watchlists_table.update_item(
            Key={"user_id": str(token_payload["sub"]), "watch_id": watch_id},
            UpdateExpression=f"SET {', '.join(update_parts)}",
            ExpressionAttributeValues=expression_attribute_values,
            ExpressionAttributeNames=expression_attribute_names,
            ConditionExpression="attribute_exists(#uid) AND attribute_exists(#wid)",
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code == "ConditionalCheckFailedException":
            return response(404, {"message": "subscription not found"})
        return response(500, {"message": "failed to update subscription"})

    return response(200, {"message": "subscription updated", "subscription": format_subscription(result["Attributes"])})


def handle_delete_subscription(event: Dict[str, Any], watch_id: str) -> Dict[str, Any]:
    token_payload, token_error = authenticate(event)
    if token_error:
        return response(401, {"message": "authentication required"})

    if MONITORING_ENABLED:
        _, failure = change_watch(str(token_payload["sub"]), watch_id, None)
        return failure or response(200, {"message": "subscription deleted", "watch_id": watch_id})

    try:
        watchlists_table.delete_item(
            Key={"user_id": str(token_payload["sub"]), "watch_id": watch_id},
            ConditionExpression="attribute_exists(user_id) AND attribute_exists(watch_id)",
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code == "ConditionalCheckFailedException":
            return response(404, {"message": "subscription not found"})
        return response(500, {"message": "failed to delete subscription"})

    return response(200, {"message": "subscription deleted", "watch_id": watch_id})


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    method = event.get("requestContext", {}).get("http", {}).get("method")
    path = str(event.get("rawPath") or "")
    if path in ("/me", "/admin/users") or path in collector_admin.ACTIONS:
        try:
            result = handle_accounts(event, method, path)
        except (ClientError, BotoCoreError):
            result = response(503, {"message": "account data temporarily unavailable"})
        except Exception:
            # A malformed legacy record can put personal data in exception messages.
            print(json.dumps({"event": "account_read_error"}))
            result = response(500, {"message": "failed to read account data"})
        result["headers"]["Cache-Control"] = "private, no-store"
        return result
    if method == "POST":
        if path == "/signup":
            return handle_signup(event)
        if path == "/login":
            return handle_login(event)
        if path == "/verify-email":
            return handle_verify_email(event)
        if path == "/resend-verification":
            return handle_resend_verification(event)
        if path == "/forgot-password":
            return handle_forgot_password(event)
        if path == "/reset-password":
            return handle_reset_password(event)
        if path == "/subscribe":
            return handle_subscribe(event)

    if method == "GET":
        if path == "/subscriptions":
            return handle_list_subscriptions(event)
        if path == "/notices":
            return handle_list_notices(event)

    path_parameters = event.get("pathParameters") or {}
    watch_id = str(path_parameters.get("watch_id") or "")
    if watch_id and path.startswith("/subscriptions/"):
        if method == "PUT":
            return handle_update_subscription(event, watch_id)
        if method == "DELETE":
            return handle_delete_subscription(event, watch_id)

    return response(404, {"message": "not found"})
