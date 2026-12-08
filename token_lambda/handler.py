"""Token-vending Lambda for the browser terminal.

Starts or reuses a MicroVM for the signed-in user, mints a 55-minute shell
token, and records the session in DynamoDB.

Routes: POST /session/start, GET /sessions, PATCH and DELETE /sessions/{sessionId}.
Table: partition key cognitoSub, sort key sessionId. A partition query lists a
user's sessions, and the code sorts them, so no secondary index is needed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# ─── Settings (from the SAM template, never hard-coded) ───────────────────
IMAGE_ARN = os.environ.get(
    "IMAGE_ARN", ""
)  # full microvm-image ARN, empty until the image is built
FILESYSTEM_ID = os.environ["FILESYSTEM_ID"]  # S3 Files file system
EXECUTION_ROLE_ARN = os.environ["EXECUTION_ROLE_ARN"]  # role the MicroVM runs as
SHELL_INGRESS_ARN = os.environ[
    "SHELL_INGRESS_ARN"
]  # network connector for shell traffic
EGRESS_CONNECTOR_ARN = os.environ.get(
    "EGRESS_CONNECTOR_ARN", ""
)  # VPC path to the file system
SESSION_TABLE_NAME = os.environ["SESSION_TABLE_NAME"]
CORS_ORIGIN = os.environ.get("CORS_ORIGIN", "*")
MAX_IDLE_SECONDS = int(os.environ.get("MAX_IDLE_SECONDS", "7200"))
SUSPENDED_SECONDS = int(os.environ.get("SUSPENDED_SECONDS", "1800"))
MAX_SESSION_SECONDS = int(os.environ.get("MAX_SESSION_SECONDS", "28800"))
REGION = os.environ.get("AWS_REGION", "us-west-2")

TOKEN_MINUTES = 55  # shell token lifetime
ROW_TTL_SECONDS = 7 * 24 * 3600  # terminated rows expire after 7 days
WAIT_RUNNING_SECONDS = 15
SLUG = re.compile(r"[a-z0-9-]{1,40}")
NOT_FOUND_CODES = ("ResourceNotFoundException", "MicroVmNotFound")

# ─── Clients (created once per warm container) ────────────────────────────
microvm = boto3.client("lambda-microvms", region_name=REGION)
s3files = boto3.client("s3files", region_name=REGION)
sessions = boto3.resource("dynamodb", region_name=REGION).Table(SESSION_TABLE_NAME)


# ─── HTTP helpers ─────────────────────────────────────────────────────────


def _response(status: int, body: dict) -> dict:
    # Browsers need CORS headers on the real response, not only on preflight.
    headers = {
        "Content-Type": "application/json",
        "Access-Control-Allow-Origin": CORS_ORIGIN,
        "Access-Control-Allow-Headers": "Content-Type,Authorization",
        "Access-Control-Allow-Methods": "GET,POST,PATCH,DELETE,OPTIONS",
    }
    return {
        "statusCode": status,
        "headers": headers,
        "body": json.dumps(body, default=str),
    }


def _body(event: dict) -> dict:
    try:
        parsed = json.loads(event.get("body") or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ─── Routing ──────────────────────────────────────────────────────────────


def lambda_handler(event: dict, _context: object) -> dict:
    # The authorizer put the verified sub in the request context. Never read
    # the sub from the body: the body is untrusted.
    sub = (event.get("requestContext", {}).get("authorizer") or {}).get("sub", "")
    if not sub:
        return _response(401, {"error": "no caller identity"})

    method = event.get("httpMethod", "")
    path = (event.get("path") or "").rstrip("/")
    session_id = (event.get("pathParameters") or {}).get("sessionId", "")

    if method == "POST" and path.endswith("/session/start"):
        return _start(sub, _body(event))
    if method == "GET" and path.endswith("/sessions"):
        return _list(sub)
    if session_id and method == "PATCH":
        return _heartbeat(sub, session_id, _body(event))
    if session_id and method == "DELETE":
        return _terminate(sub, session_id)
    return _response(404, {"error": f"unknown route {method} {path}"})


# ─── Start: launch, resume, or reuse ──────────────────────────────────────


def _start(sub: str, body: dict) -> dict:
    slug = body.get("projectSlug") or "general"
    if not isinstance(slug, str) or not SLUG.fullmatch(slug):
        return _response(400, {"error": "projectSlug must match [a-z0-9-]{1,40}"})

    access_point_arn = _ensure_access_point(sub)

    wanted = body.get("sessionId")
    if wanted:
        item = _get_item(sub, wanted)
        if item is None:
            return _response(404, {"error": "session not found"})
    else:
        item = _find_live_session(sub, slug)

    if item is None:
        return _create(sub, slug, access_point_arn)
    return _attach(sub, item, slug, access_point_arn)


def _attach(sub: str, item: dict, slug: str, access_point_arn: str) -> dict:
    """Reuse a running MicroVM, or resume a suspended one. Then mint a token."""
    sid = item["sessionId"]
    vm_id = item.get("microvmId", "")
    state = _vm_state(vm_id) if vm_id else None

    if state in (None, "TERMINATED", "FAILED"):
        # The VM is gone. Mark the row and start a fresh VM for the same project.
        _set_attrs(
            sub, sid, vmStatus="TERMINATED", ttl=int(time.time()) + ROW_TTL_SECONDS
        )
        return _create(sub, slug, access_point_arn)

    if state == "SUSPENDED":
        microvm.resume_microvm(microvmIdentifier=vm_id)
        _set_attrs(sub, sid, vmStatus="RUNNING")

    return _finish(sub, sid, vm_id, int(item.get("createdAt", 0)))


def _create(sub: str, slug: str, access_point_arn: str) -> dict:
    """Launch a new MicroVM. Write the row before waiting, so a timeout never leaves an orphan."""
    if not IMAGE_ARN:
        # first deploy: the stack exists but bin/deploy-image.sh has not run yet
        return _response(
            503,
            {
                "error": "no image yet: run bin/deploy-image.sh, then redeploy with IMAGE_ARN"
            },
        )
    sid = str(uuid.uuid4())
    now = int(time.time())
    hook_payload = {
        "filesystemId": FILESYSTEM_ID,
        "accessPointArn": access_point_arn,
        "userPrefix": f"users/{sub}/",  # the per-user folder inside the file system
        "cognitoSub": sub,
        "projectSlug": slug,
    }
    launch = {
        "imageIdentifier": IMAGE_ARN,
        "executionRoleArn": EXECUTION_ROLE_ARN,
        "idlePolicy": {
            "maxIdleDurationSeconds": MAX_IDLE_SECONDS,
            "suspendedDurationSeconds": SUSPENDED_SECONDS,
            "autoResumeEnabled": True,
        },
        "maximumDurationInSeconds": MAX_SESSION_SECONDS,
        "runHookPayload": json.dumps(hook_payload),
        # Idempotency token: a retry with the same value returns the same VM.
        "clientToken": sid,
        "ingressNetworkConnectors": [SHELL_INGRESS_ARN],
    }
    if EGRESS_CONNECTOR_ARN:
        launch["egressNetworkConnectors"] = [EGRESS_CONNECTOR_ARN]

    try:
        vm_id = microvm.run_microvm(**launch)["microvmId"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ServiceQuotaExceededException":
            return _response(
                429, {"error": "all MicroVM slots are in use; end a session first"}
            )
        raise

    sessions.put_item(
        Item={
            "cognitoSub": sub,
            "sessionId": sid,
            "microvmId": vm_id,
            "vmStatus": "CREATING",
            "projectSlug": slug,
            "createdAt": now,
            "lastActiveAt": now,
            "workingDirectory": "",
            "accessPointArn": access_point_arn,
            "ttl": now + ROW_TTL_SECONDS,
        }
    )
    _wait_running(vm_id)
    _set_attrs(sub, sid, vmStatus="RUNNING")
    return _finish(sub, sid, vm_id, now)


def _finish(sub: str, sid: str, vm_id: str, created: int) -> dict:
    """Mint the shell token, record the endpoint, and build the 200 response."""
    endpoint = microvm.get_microvm(microvmIdentifier=vm_id).get("endpoint", "")
    resp = microvm.create_microvm_shell_auth_token(
        microvmIdentifier=vm_id, expirationInMinutes=TOKEN_MINUTES
    )
    _set_attrs(sub, sid, websocketEndpoint=endpoint)
    return _response(
        200,
        {
            "sessionId": sid,
            "microvmIdentifier": vm_id,
            "token": resp.get("authToken", {}).get("X-aws-proxy-auth", ""),
            "vmEndpointUrl": endpoint,
            "expiresAt": resp.get(
                "expiresAt"
            ),  # a datetime; _response renders it as text
            "createdAt": created,
        },
    )


def _wait_running(vm_id: str) -> None:
    """Poll once a second until the MicroVM reports RUNNING, or give up after 15 s."""
    deadline = time.time() + WAIT_RUNNING_SECONDS
    while time.time() < deadline:
        if _vm_state(vm_id) == "RUNNING":
            return
        time.sleep(1)
    logger.warning("MicroVM %s did not reach RUNNING in time", vm_id)


def _vm_state(vm_id: str) -> str | None:
    """Return the MicroVM state, or None when the VM no longer exists."""
    try:
        return microvm.get_microvm(microvmIdentifier=vm_id).get("state")
    except ClientError as exc:
        if exc.response["Error"]["Code"] in NOT_FOUND_CODES:
            return None
        raise


# ─── S3 Files access point: one per user, created once ────────────────────


def _ensure_access_point(sub: str) -> str:
    """Create the user's access point, or return the existing one (idempotent token)."""
    root = f"/users/{sub}"
    client_token = "ap-" + hashlib.sha256(sub.encode()).hexdigest()[:16]
    try:
        resp = s3files.create_access_point(
            fileSystemId=FILESYSTEM_ID,
            clientToken=client_token,
            rootDirectory={
                "path": root,
                "creationPermissions": {
                    "ownerUid": 1000,
                    "ownerGid": 1000,
                    "permissions": "0755",
                },
            },
            posixUser={"uid": 1000, "gid": 1000},
        )
        return resp["accessPointArn"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConflictException":
            raise
    # One page only. Add paging if a file system holds many access points.
    for point in s3files.list_access_points(fileSystemId=FILESYSTEM_ID).get(
        "accessPoints", []
    ):
        if point.get("rootDirectory", {}).get("path") == root:
            return point["accessPointArn"]
    raise RuntimeError(f"no access point found for {root}")


# ─── DynamoDB helpers ─────────────────────────────────────────────────────


def _user_items(sub: str) -> list[dict]:
    """All rows for one user, newest activity first."""
    resp = sessions.query(
        KeyConditionExpression="cognitoSub = :sub",
        ExpressionAttributeValues={":sub": sub},
    )
    return sorted(
        resp.get("Items", []), key=lambda i: int(i.get("lastActiveAt", 0)), reverse=True
    )


def _get_item(sub: str, sid: str) -> dict | None:
    return sessions.get_item(Key={"cognitoSub": sub, "sessionId": sid}).get("Item")


def _find_live_session(sub: str, slug: str) -> dict | None:
    """Newest RUNNING or SUSPENDED session for this project, if any."""
    for item in _user_items(sub):
        if item.get("projectSlug") == slug and item.get("vmStatus") in (
            "RUNNING",
            "SUSPENDED",
        ):
            return item
    return None


def _set_attrs(sub: str, sid: str, **attrs: object) -> None:
    """Update attributes and lastActiveAt. The condition stops update_item from creating a row."""
    attrs["lastActiveAt"] = int(time.time())
    names = {f"#k{i}": key for i, key in enumerate(attrs)}
    values = {f":v{i}": value for i, value in enumerate(attrs.values())}
    sessions.update_item(
        Key={"cognitoSub": sub, "sessionId": sid},
        UpdateExpression="SET "
        + ", ".join(f"#k{i} = :v{i}" for i in range(len(attrs))),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
        ConditionExpression="attribute_exists(sessionId)",
    )


# ─── GET /sessions, PATCH, DELETE ─────────────────────────────────────────


def _list(sub: str) -> dict:
    """Live sessions only. DynamoDB numbers arrive as Decimal, so cast them to int."""
    rows = []
    for item in _user_items(sub):
        if item.get("vmStatus") == "TERMINATED":
            continue
        rows.append(
            {
                "sessionId": item["sessionId"],
                "projectSlug": item.get("projectSlug", "general"),
                "vmStatus": item.get("vmStatus", "UNKNOWN"),
                "lastActiveAt": int(item.get("lastActiveAt", 0)),
                "createdAt": int(item.get("createdAt", 0)),
                "workingDirectory": item.get("workingDirectory", ""),
                "websocketEndpoint": item.get("websocketEndpoint", ""),
            }
        )
    return _response(200, {"sessions": rows})


def _heartbeat(sub: str, sid: str, body: dict) -> dict:
    if _get_item(sub, sid) is None:
        return _response(404, {"error": "session not found"})
    working_dir = body.get("workingDirectory", "")
    if not isinstance(working_dir, str) or len(working_dir) > 256:
        return _response(
            400, {"error": "workingDirectory must be a string up to 256 chars"}
        )
    _set_attrs(sub, sid, **({"workingDirectory": working_dir} if working_dir else {}))
    return _response(200, {"sessionId": sid, "lastActiveAt": int(time.time())})


def _terminate(sub: str, sid: str) -> dict:
    item = _get_item(sub, sid)
    if item is None:
        return _response(404, {"error": "session not found"})
    vm_id = item.get("microvmId", "")
    if vm_id:
        try:
            microvm.terminate_microvm(microvmIdentifier=vm_id)
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in NOT_FOUND_CODES:
                raise  # already gone is fine; anything else is a real failure
    _set_attrs(sub, sid, vmStatus="TERMINATED", ttl=int(time.time()) + ROW_TTL_SECONDS)
    return _response(200, {"sessionId": sid, "vmStatus": "TERMINATED"})
