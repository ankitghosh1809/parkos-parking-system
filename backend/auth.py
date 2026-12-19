"""Minimal operator auth for the write endpoints (park / checkout).

Deliberately simple: one shared operator password (env var), a
stateless HMAC-signed bearer token with an expiry. No user table, no
password hashing library, because there's exactly one credential to
check and nothing is stored at rest. If this ever needs per-user
accounts or roles, replace this module rather than growing it.

The token can optionally carry an operator's self-reported name (the
"op" claim) so routes can attribute actions without real per-user
accounts - see create_token/require_auth. Login attempts are also
rate-limited per IP, which needs the login_attempts table in db.py,
so this module now depends on db.get_connection (it used to be
DB-free/stateless).

Required env vars:
  OPERATOR_PASSWORD  - the shared password operators log in with
  SECRET_KEY         - random string used to sign tokens (NOT the password)
"""

import base64
import hashlib
import hmac
import json
import os
import time

from fastapi import Header, HTTPException

from db import get_connection, ensure_schema

TOKEN_TTL_SECONDS = int(os.environ.get("TOKEN_TTL_HOURS", "12")) * 60 * 60

MAX_FAILED_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 15 * 60  # window the failed attempts are counted over


def _secret() -> bytes:
    secret = os.environ.get("SECRET_KEY")
    if not secret:
        raise RuntimeError(
            "SECRET_KEY environment variable is not set. "
            "Add it in Vercel: Project Settings -> Environment Variables "
            "(use a long random string, e.g. `openssl rand -hex 32`)."
        )
    return secret.encode()


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _b64decode(data: str) -> bytes:
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded)


def _sign(payload_b64: str) -> str:
    sig = hmac.new(_secret(), payload_b64.encode(), hashlib.sha256).digest()
    return _b64encode(sig)


def create_token(operator: str = None) -> str:
    """Issue a signed token that's valid for TOKEN_TTL_SECONDS.

    operator, if given, is the operator's self-reported name, carried
    in the token so later requests can attribute an action to them
    (see require_auth) without a real per-user login system.
    """
    now = time.time()
    # iat keeps full float precision (unlike exp) so a revoke_all_tokens()
    # call a moment before or after this one compares unambiguously -
    # see _revoked_since.
    payload = {"iat": now, "exp": int(now) + TOKEN_TTL_SECONDS}
    if operator:
        payload["op"] = operator.strip()[:50]
    payload_b64 = _b64encode(json.dumps(payload).encode())
    return f"{payload_b64}.{_sign(payload_b64)}"


def _decode_token(token: str):
    """Check a token's signature and expiry. Returns the payload dict
    on success, None on any failure. Never raises on bad input."""
    if not token or "." not in token:
        return None
    payload_b64, _, sig = token.partition(".")
    if not hmac.compare_digest(_sign(payload_b64), sig):
        return None
    try:
        payload = json.loads(_b64decode(payload_b64))
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("exp", 0) <= time.time():
        return None
    if _revoked_since(payload.get("iat", 0)):
        return None
    return payload


def verify_token(token: str) -> bool:
    """Check a token's signature and expiry. Never raises on bad input."""
    return _decode_token(token) is not None


def revoke_all_tokens() -> None:
    """Invalidate every token issued before now - e.g. a lost device or
    a suspected leak. There's one shared password and tokens aren't
    tied to individual operators (see module docstring), so this
    can't revoke a single operator's session - it logs out everyone,
    including whoever calls it."""
    conn = get_connection()
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute("INSERT INTO token_revocations DEFAULT VALUES")
        conn.commit()
    finally:
        conn.close()


def _revoked_since(iat) -> bool:
    """True if revoke_all_tokens() ran at or after this token's issue
    time. Fails open (treated as not revoked) if the database can't be
    reached - same tradeoff as the login rate limiter: a DB hiccup
    shouldn't take down every authenticated action when the write
    routes it gates would fail on the same outage moments later anyway.
    """
    try:
        conn = get_connection()
    except Exception:
        return False
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT MAX(revoked_at) AS cutoff FROM token_revocations")
            cutoff = cur.fetchone()["cutoff"]
        return cutoff is not None and cutoff.timestamp() > (iat or 0)
    except Exception:
        return False
    finally:
        conn.close()


def check_password(password: str) -> bool:
    """Timing-safe comparison against OPERATOR_PASSWORD."""
    expected = os.environ.get("OPERATOR_PASSWORD")
    if not expected:
        return False
    return hmac.compare_digest(password or "", expected)


def require_auth(authorization: str = Header(default=None)) -> str:
    """FastAPI dependency: raises 401 unless a valid bearer token is present.

    Returns the operator name embedded in the token (or "" if the
    operator didn't give one at login), so a route can capture who
    performed the action:

        @app.post("/api/park", ...)
        def park_vehicle(body: ParkRequest, operator: str = Depends(require_auth)):
            ...
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Login required. Include 'Authorization: Bearer <token>'.",
        )
    token = authorization[len("Bearer "):]
    payload = _decode_token(token)
    if payload is None:
        raise HTTPException(
            status_code=401,
            detail="Session expired or invalid. Please log in again.",
        )
    return payload.get("op") or ""


def record_login_attempt(ip: str, success: bool) -> None:
    """Log one login attempt for rate limiting.

    Stored in the DB rather than in-memory because Vercel serverless
    invocations don't share memory with each other. Opportunistically
    clears attempts older than a day first, so this table doesn't
    grow forever without needing a separate cleanup job.
    """
    conn = get_connection()
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM login_attempts WHERE attempted_at < now() - interval '1 day'"
            )
            cur.execute(
                "INSERT INTO login_attempts (ip, success) VALUES (%s, %s)",
                (ip or "unknown", success),
            )
        conn.commit()
    finally:
        conn.close()


def is_login_rate_limited(ip: str) -> bool:
    """True if this IP has had too many failed logins in the lockout window."""
    conn = get_connection()
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS n FROM login_attempts
                WHERE ip = %s AND success = false
                  AND attempted_at > now() - (%s * interval '1 second')
                """,
                (ip or "unknown", LOGIN_LOCKOUT_SECONDS),
            )
            return cur.fetchone()["n"] >= MAX_FAILED_LOGIN_ATTEMPTS
    finally:
        conn.close()
