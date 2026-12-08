"""Unit tests for the token Lambda and the authorizer's signature check.

Run from the repo root:  python3 -m unittest discover -s tests

No AWS calls happen here. boto3 clients are replaced with MagicMock objects,
both at import time and per test.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pathlib
import random
import unittest
from unittest import mock

from botocore.exceptions import ClientError

ROOT = pathlib.Path(__file__).resolve().parent.parent

# The handler reads these at import time. Values are placeholders.
os.environ.update(
    {
        "IMAGE_ARN": "arn:aws:lambda:us-west-2:ACCOUNT:microvm-image:test-image",
        "FILESYSTEM_ID": "fs-test",
        "EXECUTION_ROLE_ARN": "arn:aws:iam::ACCOUNT:role/test-exec",
        "SHELL_INGRESS_ARN": "arn:aws:lambda:us-west-2:aws:network-connector:shell",
        "SESSION_TABLE_NAME": "test-sessions",
    }
)


def _load(name: str, path: pathlib.Path):
    """Load a handler file under a unique module name (both files are called handler.py)."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Import the token handler with boto3 stubbed, so no real client is created.
with mock.patch("boto3.client"), mock.patch("boto3.resource"):
    token = _load("token_handler", ROOT / "token_lambda" / "handler.py")
    authz = _load("authorizer_handler", ROOT / "authorizer_lambda" / "handler.py")

SUB = "test-user-sub"


def _event(
    method: str, path: str, body: dict | None = None, session_id: str | None = None
) -> dict:
    return {
        "httpMethod": method,
        "path": path,
        "requestContext": {"authorizer": {"sub": SUB}},
        "body": json.dumps(body) if body is not None else None,
        "pathParameters": {"sessionId": session_id} if session_id else None,
    }


def _status(resp: dict) -> int:
    return resp["statusCode"]


class TokenLambdaTests(unittest.TestCase):
    def setUp(self) -> None:
        # Replace every client with a fresh mock for each test.
        token.microvm = mock.MagicMock()
        token.s3files = mock.MagicMock()
        token.sessions = mock.MagicMock()
        token.microvm.get_microvm.return_value = {
            "state": "RUNNING",
            "endpoint": "https://endpoint.invalid/",
        }
        token.microvm.create_microvm_shell_auth_token.return_value = {
            "authToken": {"X-aws-proxy-auth": "tok-123"},
            "expiresAt": "2030-01-01T00:00:00Z",
        }
        token.s3files.create_access_point.return_value = {
            "accessPointArn": "arn:aws:s3files:test:ap/1"
        }
        token.sessions.query.return_value = {"Items": []}
        token.sessions.get_item.return_value = {}

    def test_request_without_identity_is_401(self) -> None:
        event = _event("GET", "/sessions")
        event["requestContext"] = {}
        self.assertEqual(_status(token.lambda_handler(event, None)), 401)

    def test_bad_project_slug_is_400(self) -> None:
        resp = token.lambda_handler(
            _event("POST", "/session/start", {"projectSlug": "Bad Slug!"}), None
        )
        self.assertEqual(_status(resp), 400)
        token.microvm.run_microvm.assert_not_called()

    def test_start_launches_new_vm_and_records_row_first(self) -> None:
        token.microvm.run_microvm.return_value = {"microvmId": "vm-new"}
        resp = token.lambda_handler(
            _event("POST", "/session/start", {"projectSlug": "demo"}), None
        )

        self.assertEqual(_status(resp), 200)
        body = json.loads(resp["body"])
        self.assertEqual(body["token"], "tok-123")
        self.assertEqual(body["microvmIdentifier"], "vm-new")

        # The row is written as CREATING before the VM is confirmed RUNNING.
        item = token.sessions.put_item.call_args.kwargs["Item"]
        self.assertEqual(item["vmStatus"], "CREATING")
        self.assertEqual(item["cognitoSub"], SUB)
        self.assertEqual(item["microvmId"], "vm-new")

        # The token lasts 55 minutes, as the source did.
        token.microvm.create_microvm_shell_auth_token.assert_called_with(
            microvmIdentifier="vm-new", expirationInMinutes=55
        )

    def test_start_resumes_suspended_session(self) -> None:
        token.sessions.query.return_value = {
            "Items": [
                {
                    "cognitoSub": SUB,
                    "sessionId": "s-1",
                    "microvmId": "vm-old",
                    "vmStatus": "SUSPENDED",
                    "projectSlug": "demo",
                    "lastActiveAt": 1,
                }
            ]
        }
        token.microvm.get_microvm.return_value = {
            "state": "SUSPENDED",
            "endpoint": "https://endpoint.invalid/",
        }
        resp = token.lambda_handler(
            _event("POST", "/session/start", {"projectSlug": "demo"}), None
        )

        self.assertEqual(_status(resp), 200)
        token.microvm.resume_microvm.assert_called_once_with(microvmIdentifier="vm-old")
        token.microvm.run_microvm.assert_not_called()

    def test_start_recreates_when_vm_is_gone(self) -> None:
        token.sessions.query.return_value = {
            "Items": [
                {
                    "cognitoSub": SUB,
                    "sessionId": "s-2",
                    "microvmId": "vm-gone",
                    "vmStatus": "RUNNING",
                    "projectSlug": "demo",
                    "lastActiveAt": 1,
                }
            ]
        }
        gone = ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "gone"}},
            "GetMicroVm",
        )
        running = {"state": "RUNNING", "endpoint": "https://endpoint.invalid/"}
        # First lookup finds the old VM gone; later lookups see the new VM running.
        token.microvm.get_microvm.side_effect = [gone, running, running, running]
        token.microvm.run_microvm.return_value = {"microvmId": "vm-fresh"}
        resp = token.lambda_handler(
            _event("POST", "/session/start", {"projectSlug": "demo"}), None
        )

        self.assertEqual(_status(resp), 200)
        self.assertEqual(json.loads(resp["body"])["microvmIdentifier"], "vm-fresh")
        token.microvm.run_microvm.assert_called_once()

    def test_list_hides_terminated_sessions(self) -> None:
        token.sessions.query.return_value = {
            "Items": [
                {
                    "cognitoSub": SUB,
                    "sessionId": "a",
                    "vmStatus": "RUNNING",
                    "lastActiveAt": 5,
                },
                {
                    "cognitoSub": SUB,
                    "sessionId": "b",
                    "vmStatus": "TERMINATED",
                    "lastActiveAt": 9,
                },
            ]
        }
        sessions = json.loads(
            token.lambda_handler(_event("GET", "/sessions"), None)["body"]
        )["sessions"]
        self.assertEqual([s["sessionId"] for s in sessions], ["a"])

    def test_heartbeat_updates_last_active(self) -> None:
        token.sessions.get_item.return_value = {
            "Item": {"cognitoSub": SUB, "sessionId": "s-1"}
        }
        resp = token.lambda_handler(
            _event(
                "PATCH",
                "/sessions/s-1",
                {"workingDirectory": "/home"},
                session_id="s-1",
            ),
            None,
        )
        self.assertEqual(_status(resp), 200)
        values = token.sessions.update_item.call_args.kwargs[
            "ExpressionAttributeValues"
        ]
        self.assertIn("/home", values.values())

    def test_heartbeat_unknown_session_is_404(self) -> None:
        resp = token.lambda_handler(
            _event("PATCH", "/sessions/nope", {}, session_id="nope"), None
        )
        self.assertEqual(_status(resp), 404)

    def test_terminate_marks_row_and_ignores_missing_vm(self) -> None:
        token.sessions.get_item.return_value = {
            "Item": {"cognitoSub": SUB, "sessionId": "s-1", "microvmId": "vm-1"}
        }
        token.microvm.terminate_microvm.side_effect = ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "gone"}},
            "TerminateMicroVm",
        )
        resp = token.lambda_handler(
            _event("DELETE", "/sessions/s-1", session_id="s-1"), None
        )

        self.assertEqual(_status(resp), 200)
        values = token.sessions.update_item.call_args.kwargs[
            "ExpressionAttributeValues"
        ]
        self.assertIn("TERMINATED", values.values())


# ─── Authorizer: the RS256 check, against keys made inside the test ───────

DIGEST_PREFIX = bytes(
    [
        0x30,
        0x31,
        0x30,
        0x0D,
        0x06,
        0x09,
        0x60,
        0x86,
        0x48,
        0x01,
        0x65,
        0x03,
        0x04,
        0x02,
        0x01,
        0x05,
        0x00,
        0x04,
        0x20,
    ]
)


def _is_probable_prime(n: int, rounds: int = 20) -> bool:
    if n < 2:
        return False
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        x = pow(random.randrange(2, n - 1), d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _make_rsa(bits: int = 1024) -> tuple[int, int, int]:
    """Return (n, e, d) for a small test key. Test use only."""
    e = 65537
    while True:
        p, q = (_random_prime(bits // 2) for _ in range(2))
        phi = (p - 1) * (q - 1)
        if p != q and phi % e != 0:
            return p * q, e, pow(e, -1, phi)


def _random_prime(bits: int) -> int:
    while True:
        candidate = random.getrandbits(bits) | (1 << (bits - 1)) | 1
        if _is_probable_prime(candidate):
            return candidate


def _sign(message: bytes, n: int, d: int) -> bytes:
    """PKCS#1 v1.5 signature with SHA-256, written out by hand for the test."""
    k = (n.bit_length() + 7) // 8
    t = DIGEST_PREFIX + hashlib.sha256(message).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


random.seed(1234)  # repeatable key for the run
RSA_N, RSA_E, RSA_D = _make_rsa(1024)


class AuthorizerSignatureTests(unittest.TestCase):
    def test_valid_signature_verifies(self) -> None:
        msg = b"header.payload"
        sig = _sign(msg, RSA_N, RSA_D)
        self.assertTrue(authz._rsa_pkcs1_verify(msg, sig, RSA_N, RSA_E))

    def test_changed_message_fails(self) -> None:
        sig = _sign(b"header.payload", RSA_N, RSA_D)
        self.assertFalse(authz._rsa_pkcs1_verify(b"header.forged", sig, RSA_N, RSA_E))

    def test_wrong_length_signature_fails(self) -> None:
        sig = _sign(b"m", RSA_N, RSA_D)
        self.assertFalse(authz._rsa_pkcs1_verify(b"m", sig[:-1], RSA_N, RSA_E))

    def test_policy_resource_is_stage_wide(self) -> None:
        arn = "arn:aws:execute-api:us-west-2:ACCOUNT:api123/dev/POST/session/start"
        policy = authz._policy("sub-1", "Allow", arn, "sub-1")
        resource = policy["policyDocument"]["Statement"][0]["Resource"]
        self.assertEqual(
            resource, "arn:aws:execute-api:us-west-2:ACCOUNT:api123/dev/*/*"
        )


if __name__ == "__main__":
    unittest.main()
