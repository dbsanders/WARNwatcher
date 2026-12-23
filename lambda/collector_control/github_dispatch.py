"""Request one fixed workflow on the protected default branch with a GitHub App."""

import base64
from datetime import datetime
import json
import re
import time

from incidents.policy import COLLECTORS, REPOSITORY

API = "https://api.github.com"
VERSION = "2026-03-10"
WORKFLOW = "repair-collector.yml"


def _encoded(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def _jwt(client_id, pem, epoch):
    # Use the audited signing implementation bundled only with the control ZIP.
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise ValueError("Invalid dispatch application key")
    header = _encoded(b'{"typ":"JWT","alg":"RS256"}')
    claims = _encoded(json.dumps({"iat": epoch - 60, "exp": epoch + 480, "iss": client_id}).encode())
    body = header + b"." + claims
    return (body + b"." + _encoded(key.sign(body, padding.PKCS1v15(), hashes.SHA256()))).decode("ascii")


def _post(session, path, token, body):
    headers = {"Accept": "application/vnd.github+json", "Authorization": "Bearer " + token,
               "X-GitHub-Api-Version": VERSION}
    return session.post(API + path, headers=headers, json=body, timeout=(3, 8), allow_redirects=False)


def _validated(inputs):
    """Recheck the public metadata boundary even for internal queue data."""
    keys = {"incident_id", "state", "collector_id", "failure_category", "evidence_id"}
    if (not isinstance(inputs, dict) or inputs.keys() != keys
            or not all(isinstance(value, str) for value in inputs.values())):
        raise ValueError("Invalid dispatch fields")
    state = inputs["state"]
    if (state not in COLLECTORS or inputs["collector_id"] != COLLECTORS[state][0]
            or inputs["failure_category"] not in {"MISSING_REQUIRED_COLUMNS", "SCHEMA_CHANGED"}
            or not re.fullmatch("[0-9a-f]{32}", inputs["evidence_id"])
            or not re.fullmatch(rf"WW-{state}-[0-9]{{8}}-[0-9]{{3,6}}", inputs["incident_id"])):
        raise ValueError("Invalid dispatch reference")
    datetime.strptime(inputs["incident_id"].split("-")[2], "%Y%m%d")
    return dict(inputs)


def dispatch(inputs, *, secret, session, epoch=None):
    """Never retry an ambiguous POST. The operator can requeue a failed reservation."""
    inputs = _validated(inputs)
    client_id = secret["client_id"]
    installation = str(secret["installation_id"])
    if not re.fullmatch(r"[1-9][0-9]{0,18}", installation) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", client_id):
        raise ValueError("Invalid GitHub App settings")
    session.trust_env = False
    auth = _jwt(client_id, secret["private_key"], int(time.time()) if epoch is None else epoch)
    result = _post(session, f"/app/installations/{installation}/access_tokens", auth,
                   {"repositories": [REPOSITORY.split("/")[1]], "permissions": {"actions": "write"}})
    if result.status_code != 201:
        raise RuntimeError("Unable to obtain GitHub dispatch credential")
    token = result.json()["token"]
    result = _post(session, f"/repos/{REPOSITORY}/actions/workflows/{WORKFLOW}/dispatches", token,
                   {"ref": "main", "inputs": inputs})
    if result.status_code not in (200, 204):
        raise RuntimeError("Unable to request collector repair")
