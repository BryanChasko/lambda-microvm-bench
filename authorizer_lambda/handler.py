"""REQUEST authorizer for the browser terminal API.

API Gateway calls this before every route (the result is cached for 300 s).
It checks two things, and both must pass to allow the call:

  1. The bearer token is a valid Cognito ID token from our user pool.
  2. The caller is in the required group AND the token's sub is allow-listed.

Why a Lambda authorizer and not the built-in Cognito authorizer: the built-in
one checks the token but cannot check a group or a sub allow-list.

Why no PyJWT: this runs on the stock Lambda runtime with no extra layer, so
the RS256 signature check uses only the standard library. The check is about
40 lines. Keep it that way: it is easy to audit.

Return values:
  Allow policy            both checks pass
  Deny policy             valid token, but not the group or not allow-listed (403)
  raise Exception("Unauthorized")  missing, malformed, expired or forged token (401)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
import urllib.request

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Settings come from the SAM template. The region is the prefix of the pool ID.
USER_POOL_ID = os.environ.get("USER_POOL_ID", "")
APP_CLIENT_ID = os.environ.get("APP_CLIENT_ID", "")
REQUIRED_GROUP = os.environ.get("REQUIRED_GROUP", "bench-access")
ALLOWED_SUBS = {
    s.strip() for s in os.environ.get("ALLOWED_SUBS", "").split(",") if s.strip()
}

REGION = USER_POOL_ID.partition("_")[0]
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{USER_POOL_ID}"

# SHA-256 DigestInfo prefix from PKCS #1 v1.5 (RFC 8017, section 9.2 notes).
DIGEST_INFO_SHA256 = bytes(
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

# kid -> (n, e). Warm invocations reuse this; a new kid triggers one refetch.
_public_keys: dict[str, tuple[int, int]] = {}


def _b64url_decode(segment: str) -> bytes:
    """Decode a JWT segment (base64url, padding stripped)."""
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _fetch_keys() -> None:
    """Download the pool's JSON Web Key Set and cache the RSA keys by kid."""
    url = f"{ISSUER}/.well-known/jwks.json"
    with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 - fixed https URL
        jwks = json.load(resp)
    for jwk in jwks.get("keys", []):
        if jwk.get("kty") == "RSA":
            _public_keys[jwk["kid"]] = (
                int.from_bytes(_b64url_decode(jwk["n"]), "big"),
                int.from_bytes(_b64url_decode(jwk["e"]), "big"),
            )


def _key_for(kid: str) -> tuple[int, int]:
    if kid not in _public_keys:
        _fetch_keys()  # first call, or the pool rotated its keys
    if kid not in _public_keys:
        raise ValueError("unknown kid")
    return _public_keys[kid]


def _rsa_pkcs1_verify(message: bytes, signature: bytes, n: int, e: int) -> bool:
    """RSASSA-PKCS1-v1_5 with SHA-256: the check behind the RS256 algorithm.

    The signature is m = s^e mod n. Recompute the expected encoded message
    (00 01 FF..FF 00 DigestInfo hash) and compare it in constant time.
    """
    k = (n.bit_length() + 7) // 8  # modulus length in bytes
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = DIGEST_INFO_SHA256 + hashlib.sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


def verify_id_token(token: str) -> dict:
    """Return the claims of a valid Cognito ID token, or raise ValueError."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("not a JWT")
    header = json.loads(_b64url_decode(parts[0]))
    claims = json.loads(_b64url_decode(parts[1]))

    if header.get("alg") != "RS256":
        raise ValueError("unexpected alg")  # blocks alg=none and HS256 tricks
    n, e = _key_for(header.get("kid", ""))
    signed = f"{parts[0]}.{parts[1]}".encode()
    if not _rsa_pkcs1_verify(signed, _b64url_decode(parts[2]), n, e):
        raise ValueError("bad signature")

    # Claims: issuer, audience (our app client), ID token (not access token), expiry.
    if claims.get("iss") != ISSUER:
        raise ValueError("wrong issuer")
    if claims.get("aud") != APP_CLIENT_ID:
        raise ValueError("wrong audience")
    if claims.get("token_use") != "id":
        raise ValueError("not an ID token")
    if int(claims.get("exp", 0)) <= time.time():
        raise ValueError("expired")
    return claims


def _bearer(headers: dict) -> str:
    """Read the Authorization header without caring about its case."""
    for name, value in (headers or {}).items():
        if name.lower() == "authorization":
            value = value.strip()
            return value[7:].strip() if value.lower().startswith("bearer ") else value
    return ""


def _policy(principal: str, effect: str, method_arn: str, sub: str) -> dict:
    """Build an IAM policy. The resource covers every route in this stage.

    methodArn looks like arn:...:<api-id>/<stage>/<method>/<path>. Keeping the
    first two parts and adding /*/* makes one cached decision cover the stage.
    """
    stage_arn = "/".join(method_arn.split("/")[:2])
    return {
        "principalId": principal,
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Action": "execute-api:Invoke",
                    "Effect": effect,
                    "Resource": f"{stage_arn}/*/*",
                }
            ],
        },
        "context": {"sub": sub},  # context values must be strings
    }


def lambda_handler(event: dict, _context: object) -> dict:
    method_arn = event.get("methodArn", "")
    token = _bearer(event.get("headers"))
    if not token:
        raise Exception("Unauthorized")  # API Gateway maps this message to 401

    try:
        claims = verify_id_token(token)
    except Exception as exc:  # bad token or JWKS fetch failure: fail closed
        logger.info("token rejected: %s", type(exc).__name__)
        raise Exception("Unauthorized") from None

    sub = str(claims.get("sub", ""))
    groups = claims.get("cognito:groups") or []
    allowed = REQUIRED_GROUP in groups and sub in ALLOWED_SUBS
    logger.info(
        "authz group=%s allow_listed=%s", REQUIRED_GROUP in groups, sub in ALLOWED_SUBS
    )
    return _policy(sub or "unknown", "Allow" if allowed else "Deny", method_arn, sub)
