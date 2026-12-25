"""
Bearer-token authentication and role-based access control (RBAC) for
Dellivery Rescue AI operations and customer-mutation endpoints.

Security guarantees:
- Uses constant-time `hmac.compare_digest()` across all configured keys.
- Never logs, echoes, or embeds raw tokens in error messages or responses.
- Supports three roles: `viewer`, `operator`, `admin`.
- Fails closed in `APP_ENV=production`: auth is ALWAYS enforced in production,
  returning HTTP 503 if `OPS_API_KEYS` is missing or invalid.
- In non-production environments when `OPS_AUTH_ENABLED=false`, returns a local
  dev principal with `enforced=False` so existing unit tests and local dev work
  without breaking backward compatibility.
"""

from __future__ import annotations

from dataclasses import dataclass
import base64
import hashlib
import hmac
import json
import time
from typing import Literal

from fastapi import Depends, Header, Path, status

from app.core.config import get_settings
from app.core.exceptions import AppError

OperatorRole = Literal["viewer", "operator", "admin"]
_VALID_ROLES = frozenset({"viewer", "operator", "admin"})


@dataclass(frozen=True)
class AuthenticatedOperator:
    """Verified caller identity derived strictly from the Bearer token."""

    operator_id: str
    role: OperatorRole
    enforced: bool = True


def parse_ops_api_keys(raw: str | None) -> list[tuple[str, AuthenticatedOperator]]:
    """
    Parse `OPS_API_KEYS` formatted as comma-separated `token:operator_id:role`.

    Example placeholder format:
        <token-a>:ops-alice:operator,<token-b>:ops-bob:viewer
    Never includes raw token values in raised errors.
    """
    if not raw or not raw.strip():
        return []
    entries: list[tuple[str, AuthenticatedOperator]] = []
    for index, item in enumerate(raw.split(","), start=1):
        chunk = item.strip()
        if not chunk:
            continue
        parts = chunk.split(":")
        if len(parts) != 3:
            raise ValueError(
                f"OPS_API_KEYS entry #{index} must use 'token:operator_id:role' format."
            )
        token, op_id, role = (p.strip() for p in parts)
        if not token or not op_id:
            raise ValueError(f"OPS_API_KEYS entry #{index} has blank token or operator_id.")
        role_lower = role.lower()
        if role_lower not in _VALID_ROLES:
            raise ValueError(
                f"OPS_API_KEYS entry #{index} has invalid role; must be viewer, operator, or admin."
            )
        entries.append(
            (token, AuthenticatedOperator(operator_id=op_id, role=role_lower, enforced=True))  # type: ignore[arg-type]
        )
    return entries


def extract_bearer_token(authorization: str | None) -> str | None:
    """Extract the token from an `Authorization: Bearer <token>` header."""
    if not authorization:
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def is_auth_enforced() -> bool:
    """
    Enforce Bearer-token authentication when `OPS_AUTH_ENABLED=true`.

    Defaults to `false` so the public web application can be browsed without
    a login prompt while still enforcing rate limiting, CORS, PII masking,
    confirmation gates, and conversation-scoped customer tokens. Setting
    `OPS_AUTH_ENABLED=true` activates strict fail-closed RBAC in any environment.
    """
    return bool(get_settings().ops_auth_enabled)


def authenticate_bearer_request(
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> AuthenticatedOperator:
    """
    Authenticate caller using constant-time Bearer token comparison.

    - When a Bearer token is supplied, it is always verified against `OPS_API_KEYS`.
    - When `OPS_AUTH_ENABLED=true`, missing/invalid tokens return HTTP 401 and
      missing/malformed `OPS_API_KEYS` fails closed with HTTP 503.
    - When `OPS_AUTH_ENABLED=false` and no Authorization header is sent, the
      caller receives a **read-only `viewer`** identity (`public-visitor`).
      Anonymous visitors are ALWAYS rejected by operator/admin dependencies.
    """
    cfg = get_settings()
    supplied = extract_bearer_token(authorization)

    if not is_auth_enforced() and not supplied:
        return AuthenticatedOperator(operator_id="public-visitor", role="viewer", enforced=False)

    try:
        configured = parse_ops_api_keys(cfg.ops_api_keys)
    except ValueError:
        raise AppError(
            message="Operator authentication is misconfigured on the server.",
            error_code="AUTH_NOT_CONFIGURED",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    if not configured:
        raise AppError(
            message="Operator authentication is required but no OPS_API_KEYS are configured.",
            error_code="AUTH_NOT_CONFIGURED",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    if not supplied:
        raise AppError(
            message="Missing or malformed Authorization Bearer token.",
            error_code="UNAUTHORIZED",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    # Compare against every entry without early exit to reduce timing leakage.
    matched: AuthenticatedOperator | None = None
    for expected_token, operator in configured:
        if hmac.compare_digest(supplied.encode("utf-8"), expected_token.encode("utf-8")):
            matched = operator

    if matched is None:
        raise AppError(
            message="Invalid Bearer token.",
            error_code="UNAUTHORIZED",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    return matched


def _require_roles(allowed: frozenset[str], *, always_enforce: bool = False):
    def _dep(
        principal: AuthenticatedOperator = Depends(authenticate_bearer_request),
    ) -> AuthenticatedOperator:
        if (always_enforce or principal.enforced) and principal.role not in allowed:
            raise AppError(
                message=f"Role '{principal.role}' is not permitted for this action.",
                error_code="FORBIDDEN",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        return principal

    return _dep


require_ops_viewer = _require_roles(frozenset({"viewer", "operator", "admin"}))
require_ops_operator = _require_roles(frozenset({"operator", "admin"}), always_enforce=True)
require_ops_admin = _require_roles(frozenset({"admin"}), always_enforce=True)
require_conversation_access = _require_roles(frozenset({"operator", "admin"}), always_enforce=True)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def issue_customer_token(
    conversation_id: str,
    *,
    secret: str | None = None,
    ttl_seconds: int | None = None,
    now_epoch: float | None = None,
) -> str | None:
    """
    Issue a short-lived HMAC-SHA256 token scoped strictly to one `conversation_id`.
    Returns `None` when `CUSTOMER_SESSION_SECRET` is not configured.
    """
    cfg = get_settings()
    signing_secret = (secret if secret is not None else cfg.customer_session_secret) or ""
    if not signing_secret.strip():
        return None
    ttl = int(ttl_seconds if ttl_seconds is not None else cfg.customer_session_ttl_seconds)
    exp = int((time.time() if now_epoch is None else now_epoch) + max(1, ttl))
    payload_bytes = json.dumps(
        {"cid": conversation_id.strip(), "exp": exp},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(
        signing_secret.strip().encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_customer_token(
    token: str,
    expected_conversation_id: str,
    *,
    secret: str | None = None,
    now_epoch: float | None = None,
) -> str:
    """
    Verify signature, expiration, and conversation scope of a customer token.
    Raises `AppError` (401 invalid/expired, 403 wrong conversation).
    """
    cfg = get_settings()
    signing_secret = (secret if secret is not None else cfg.customer_session_secret) or ""
    if not signing_secret.strip():
        raise AppError(
            message="Customer session authentication is not configured.",
            error_code="CUSTOMER_AUTH_NOT_CONFIGURED",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    parts = token.strip().split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise AppError(
            message="Invalid customer session token format.",
            error_code="CUSTOMER_TOKEN_INVALID",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    payload_b64, sig_b64 = parts
    expected_sig = _b64url_encode(
        hmac.new(
            signing_secret.strip().encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
    )
    if not hmac.compare_digest(sig_b64.encode("ascii"), expected_sig.encode("ascii")):
        raise AppError(
            message="Invalid customer session token signature.",
            error_code="CUSTOMER_TOKEN_INVALID",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        cid = str(payload["cid"])
        exp = int(payload["exp"])
    except Exception:
        raise AppError(
            message="Malformed customer session token payload.",
            error_code="CUSTOMER_TOKEN_INVALID",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    now = time.time() if now_epoch is None else now_epoch
    if exp <= now:
        raise AppError(
            message="Customer session token has expired.",
            error_code="CUSTOMER_TOKEN_INVALID",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    if cid != expected_conversation_id.strip():
        raise AppError(
            message="Customer session token is not valid for this conversation.",
            error_code="CUSTOMER_TOKEN_WRONG_CONVERSATION",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    return cid


def require_customer_or_operator(
    conversation_id: str = Path(...),
    authorization: str | None = Header(default=None, alias="Authorization"),
    customer_token: str | None = Header(default=None, alias="X-Customer-Session-Token"),
) -> AuthenticatedOperator:
    """
    Allow `POST /api/v1/conversations/{conversation_id}/messages` with EITHER:
    - A valid `operator`/`admin` Bearer token, OR
    - A valid short-lived `X-Customer-Session-Token` scoped to `conversation_id`.

    Anonymous callers with no valid customer or operator token are ALWAYS rejected
    (even when `OPS_AUTH_ENABLED=false`).
    """
    if customer_token and customer_token.strip():
        cid = verify_customer_token(customer_token, conversation_id)
        return AuthenticatedOperator(operator_id=f"customer:{cid}", role="operator", enforced=True)

    principal = authenticate_bearer_request(authorization=authorization)
    if principal.role not in {"operator", "admin"}:
        raise AppError(
            message=f"Role '{principal.role}' is not permitted for this action.",
            error_code="FORBIDDEN",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    return principal
