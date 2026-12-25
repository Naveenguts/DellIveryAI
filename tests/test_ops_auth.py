"""
Security, authentication, RBAC, CORS, docs-gating, and inbound rate-limiting tests.

Safety guarantees:
- Zero live TMS POST requests.
- Zero Gemini API calls.
- Uses isolated temporary SQLite databases and placeholder tokens only.
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.core.auth import (
    issue_customer_token,
    parse_ops_api_keys,
    verify_customer_token,
)
from app.core.exceptions import AppError
from app.core.config import Settings, get_settings
from app.core.rate_limit import InboundRateLimiter
from app.integrations.idempotency_store import SQLiteIdempotencyStore
from app.main import app, create_app
from app.models.conversation import ConversationStatus
from app.models.ndr import NDRReasonCode
from app.services.conversation_service import ConversationService, get_conversation_service
from app.services.conversation_store import SQLiteConversationStore
from app.services.ops_service import (
    OpsControlService,
    OpsMetricsSnapshotStore,
    OpsService,
    OpsTTLCache,
    get_ops_control_service,
    get_ops_conversations_service,
    get_ops_metrics_service,
    get_ops_service,
)


def _setup_isolated_ops_app(tmp_path: Path):
    conv_store = SQLiteConversationStore(tmp_path / "conv.db")
    idem_store = SQLiteIdempotencyStore(tmp_path / "ops.db")
    conv_service = ConversationService(conv_store)
    conv_store.create_conversation(
        conversation_id="sec-conv-1",
        awb="DLVSEC001",
        ndr_reason=NDRReasonCode.CUSTOMER_NOT_REACHABLE,
        conversation_status=ConversationStatus.ACTIVE,
        current_step="initial",
    )
    ops_service = OpsService(
        tms_service=None,
        conversation_store=conv_store,
        idempotency_store=idem_store,
        cache=OpsTTLCache(ttl_seconds=20.0),
        tenant_id="sec-tenant",
        snapshot_store=OpsMetricsSnapshotStore(ttl_seconds=180.0),
    )
    ops_control = OpsControlService(conversation_store=conv_store)
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[get_conversation_service] = lambda: conv_service
    app.dependency_overrides[get_ops_service] = lambda: ops_service
    app.dependency_overrides[get_ops_metrics_service] = lambda: ops_service
    app.dependency_overrides[get_ops_conversations_service] = lambda: ops_service
    app.dependency_overrides[get_ops_control_service] = lambda: ops_control
    return saved


def test_parse_ops_api_keys_validation_without_leaking_tokens() -> None:
    entries = parse_ops_api_keys("tok-v:alice:viewer, tok-o:bob:operator, tok-a:carol:admin")
    assert len(entries) == 3
    assert entries[0][1].operator_id == "alice" and entries[0][1].role == "viewer"
    assert entries[1][1].operator_id == "bob" and entries[1][1].role == "operator"
    assert entries[2][1].operator_id == "carol" and entries[2][1].role == "admin"

    secret = "ultra-secret-token-value"
    with pytest.raises(ValueError) as exc_info:
        parse_ops_api_keys(f"{secret}:alice:superadmin")
    assert secret not in str(exc_info.value)


def test_auth_rbac_spoofing_and_public_endpoints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPS_AUTH_ENABLED", "true")
    monkeypatch.setenv(
        "OPS_API_KEYS",
        "viewer-tok:alice:viewer,operator-tok:bob:operator,admin-tok:carol:admin",
    )
    get_settings.cache_clear()
    saved = _setup_isolated_ops_app(tmp_path)
    try:
        with TestClient(app) as client:
            # Public non-sensitive endpoints remain accessible.
            assert client.get("/health").status_code == 200
            assert client.get("/api/v1/ops/demo-status").status_code == 200

            # Missing or invalid token -> 401 on ops reads, ops mutations, and conversation mutations.
            assert client.get("/api/v1/ops/conversations").status_code == 401
            assert (
                client.get(
                    "/api/v1/ops/conversations",
                    headers={"Authorization": "Bearer wrong-token"},
                ).status_code
                == 401
            )
            assert (
                client.post(
                    "/api/v1/conversations",
                    json={"awb": "DLVSEC002", "ndr_reason": "CUSTOMER_NOT_REACHABLE"},
                ).status_code
                == 401
            )
            assert (
                client.post(
                    "/api/v1/conversations/sec-conv-1/messages",
                    json={"text": "Hello"},
                ).status_code
                == 401
            )

            # Viewer can read /api/v1/ops/conversations, CANNOT mutate or post messages.
            viewer_hdr = {"Authorization": "Bearer viewer-tok"}
            assert client.get("/api/v1/ops/conversations", headers=viewer_hdr).status_code == 200
            assert (
                client.post(
                    "/api/v1/ops/conversations/sec-conv-1/takeover",
                    json={"operator_id": "spoofed-admin", "reason": "test"},
                    headers=viewer_hdr,
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/v1/conversations",
                    json={"awb": "DLVSEC002", "ndr_reason": "CUSTOMER_NOT_REACHABLE"},
                    headers=viewer_hdr,
                ).status_code
                == 403
            )

            # Operator succeeds and CANNOT spoof operator_id from request body.
            op_hdr = {"Authorization": "Bearer operator-tok"}
            takeover = client.post(
                "/api/v1/ops/conversations/sec-conv-1/takeover",
                json={"operator_id": "spoofed-admin", "reason": "Manual handling"},
                headers=op_hdr,
            )
            assert takeover.status_code == 200
            assert takeover.json()["takeover_owner"] == "bob"

            reply = client.post(
                "/api/v1/ops/conversations/sec-conv-1/reply",
                json={"operator_id": "spoofed-admin", "text": "Helping you now."},
                headers=op_hdr,
            )
            assert reply.status_code == 200
            assert reply.json()["operator_id"] == "bob"

            release = client.post(
                "/api/v1/ops/conversations/sec-conv-1/release",
                json={"operator_id": "spoofed-admin", "note": "Done"},
                headers=op_hdr,
            )
            assert release.status_code == 200
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)
        get_settings.cache_clear()


def test_production_fails_closed_when_auth_enabled_without_keys_and_hides_docs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("OPS_AUTH_ENABLED", "true")
    monkeypatch.delenv("OPS_API_KEYS", raising=False)
    monkeypatch.delenv("ENABLE_API_DOCS", raising=False)
    get_settings.cache_clear()
    try:
        prod_app = create_app()
        with TestClient(prod_app) as client:
            # Docs, ReDoc, OpenAPI disabled in production by default.
            assert client.get("/docs").status_code == 404
            assert client.get("/redoc").status_code == 404
            assert client.get("/openapi.json").status_code == 404

            # /health stays public.
            assert client.get("/health").status_code == 200

            # Auth fails closed with 503 when OPS_AUTH_ENABLED=true and OPS_API_KEYS is missing.
            resp = client.get("/api/v1/ops/conversations")
            assert resp.status_code == 503
            assert resp.json()["error"]["code"] == "AUTH_NOT_CONFIGURED"
    finally:
        get_settings.cache_clear()


def test_public_anonymous_access_preserves_docs_off_and_pii_safety(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("OPS_AUTH_ENABLED", "false")
    monkeypatch.delenv("OPS_API_KEYS", raising=False)
    monkeypatch.delenv("ENABLE_API_DOCS", raising=False)
    get_settings.cache_clear()
    saved = _setup_isolated_ops_app(tmp_path)
    try:
        public_app = create_app()
        public_app.dependency_overrides.update(app.dependency_overrides)
        with TestClient(public_app) as client:
            # API docs remain hidden in production even in public browsing mode.
            assert client.get("/docs").status_code == 404
            assert client.get("/redoc").status_code == 404
            assert client.get("/openapi.json").status_code == 404

            # Public visitor can access intended endpoints without any operator token.
            assert client.get("/health").status_code == 200
            assert client.get("/api/v1/ops/demo-status").status_code == 200
            convs = client.get("/api/v1/ops/conversations")
            assert convs.status_code == 200
            assert "customer_phone" not in convs.text
            assert "customer_name" not in convs.text
            me = client.get("/api/v1/ops/me")
            assert me.status_code == 200
            assert me.json() == {
                "operator_id": "public-visitor",
                "role": "viewer",
                "auth_enforced": False,
            }

            # Anonymous read-only visitors are ALWAYS blocked from every operator mutation
            # and from creating operator-scoped conversations/messages.
            assert (
                client.post(
                    "/api/v1/ops/conversations/sec-conv-1/escalate",
                    json={"operator_id": "anon", "reason": "test"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/v1/ops/conversations/sec-conv-1/takeover",
                    json={"operator_id": "anon", "reason": "test"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/v1/ops/conversations/sec-conv-1/release",
                    json={"operator_id": "anon", "note": "test"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/v1/ops/conversations/sec-conv-1/reply",
                    json={"operator_id": "anon", "text": "spoofed reply"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/v1/conversations",
                    json={"awb": "DLVSEC002", "ndr_reason": "CUSTOMER_NOT_REACHABLE"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/v1/conversations/sec-conv-1/messages",
                    json={"text": "Anonymous message without token"},
                ).status_code
                == 403
            )

            # Anonymous visitors have NO raw/destructive TMS proxy endpoints.
            assert client.post("/api/v1/ops/shipments/DLVSEC001/rto").status_code == 404
            assert client.delete("/api/v1/ops/conversations/sec-conv-1").status_code == 404
            assert client.post("/v1/shipments/DLVSEC001/reattempt").status_code == 404
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)
        get_settings.cache_clear()


def test_inbound_rate_limiter_enforces_429_and_ignores_spoofed_forwarded_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limiter = InboundRateLimiter(max_requests=2, window_seconds=60.0)
    ok1, _ = limiter.check("1.2.3.4", now=100.0)
    ok2, _ = limiter.check("1.2.3.4", now=101.0)
    ok3, retry_after = limiter.check("1.2.3.4", now=102.0)
    assert (ok1, ok2, ok3) == (True, True, False)
    assert retry_after >= 1

    # Middleware test: forged X-Forwarded-For must NOT bypass limit when TRUST_PROXY_HEADERS=false.
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    monkeypatch.setenv("INBOUND_RATE_LIMIT_PER_MINUTE", "2")
    get_settings.cache_clear()
    try:
        limited_app = create_app()
        with TestClient(limited_app) as client:
            r1 = client.get("/api/v1/ops/demo-status", headers={"X-Forwarded-For": "10.0.0.1"})
            r2 = client.get("/api/v1/ops/demo-status", headers={"X-Forwarded-For": "10.0.0.2"})
            r3 = client.get("/api/v1/ops/demo-status", headers={"X-Forwarded-For": "10.0.0.3"})
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert r3.status_code == 429
            assert "Retry-After" in r3.headers
            # /health is never rate-limited.
            assert client.get("/health").status_code == 200
    finally:
        get_settings.cache_clear()


def test_customer_session_token_scoping_and_ops_me(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = "test-customer-hmac-secret-placeholder"
    monkeypatch.setenv("OPS_AUTH_ENABLED", "true")
    monkeypatch.setenv("OPS_API_KEYS", "viewer-tok:alice:viewer,op-tok:bob:operator")
    monkeypatch.setenv("CUSTOMER_SESSION_SECRET", secret)
    get_settings.cache_clear()
    saved = _setup_isolated_ops_app(tmp_path)
    try:
        # 1. Valid customer token passes for its own conversation only.
        tok_a = issue_customer_token("sec-conv-1", secret=secret, ttl_seconds=300, now_epoch=1000)
        assert tok_a is not None
        assert verify_customer_token(tok_a, "sec-conv-1", secret=secret, now_epoch=1100) == "sec-conv-1"

        # 2. Same token rejected with 403 for a different conversation.
        with pytest.raises(AppError) as wrong_conv:
            verify_customer_token(tok_a, "other-conv-2", secret=secret, now_epoch=1100)
        assert wrong_conv.value.status_code == 403
        assert wrong_conv.value.error_code == "CUSTOMER_TOKEN_WRONG_CONVERSATION"

        # 3. Expired token rejected with 401.
        with pytest.raises(AppError) as expired:
            verify_customer_token(tok_a, "sec-conv-1", secret=secret, now_epoch=2000)
        assert expired.value.status_code == 401
        assert expired.value.error_code == "CUSTOMER_TOKEN_INVALID"

        # 4. Tampered token rejected with 401.
        with pytest.raises(AppError) as tampered:
            verify_customer_token(tok_a + "x", "sec-conv-1", secret=secret, now_epoch=1100)
        assert tampered.value.status_code == 401

        with TestClient(app) as client:
            # GET /api/v1/ops/me returns verified caller identity and role.
            assert client.get("/api/v1/ops/me").status_code == 401
            me_viewer = client.get("/api/v1/ops/me", headers={"Authorization": "Bearer viewer-tok"})
            assert me_viewer.status_code == 200
            assert me_viewer.json() == {"operator_id": "alice", "role": "viewer", "auth_enforced": True}

            me_op = client.get("/api/v1/ops/me", headers={"Authorization": "Bearer op-tok"})
            assert me_op.status_code == 200
            assert me_op.json() == {"operator_id": "bob", "role": "operator", "auth_enforced": True}

            # POST /api/v1/conversations issues X-Customer-Session-Token header.
            created = client.post(
                "/api/v1/conversations",
                json={"conversation_id": "sec-conv-new", "awb": "DLVSEC999", "ndr_reason": "CUSTOMER_NOT_REACHABLE"},
                headers={"Authorization": "Bearer op-tok"},
            )
            assert created.status_code == 201
            issued = created.headers.get("X-Customer-Session-Token")
            assert issued
            assert verify_customer_token(issued, "sec-conv-new", secret=secret) == "sec-conv-new"

            # Customer token for sec-conv-new cannot post to sec-conv-1 (403).
            cross = client.post(
                "/api/v1/conversations/sec-conv-1/messages",
                json={"text": "Trying to access another conversation"},
                headers={"X-Customer-Session-Token": issued},
            )
            assert cross.status_code == 403
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)
        get_settings.cache_clear()


def test_trust_proxy_headers_uses_rightmost_ip_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("INBOUND_RATE_LIMIT_PER_MINUTE", "2")
    get_settings.cache_clear()
    try:
        proxied_app = create_app()
        with TestClient(proxied_app) as client:
            # Leftmost IP is attacker-forged; rightmost entry is the real proxy-observed client IP.
            r1 = client.get("/api/v1/ops/demo-status", headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.5"})
            r2 = client.get("/api/v1/ops/demo-status", headers={"X-Forwarded-For": "2.2.2.2, 203.0.113.5"})
            r3 = client.get("/api/v1/ops/demo-status", headers={"X-Forwarded-For": "3.3.3.3, 203.0.113.5"})
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert r3.status_code == 429
    finally:
        get_settings.cache_clear()
