"""
Tests for the customer-session bootstrap endpoint and scoped token enforcement.

Safety guarantees:
- Zero live TMS POST requests.
- Zero Gemini API calls.
- Uses isolated temporary SQLite databases and placeholder secrets only.
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

from app.core.auth import issue_customer_token
from app.core.config import get_settings
from app.integrations.idempotency_store import SQLiteIdempotencyStore
from app.integrations.tms_client import DelliveryTMSClient
from app.main import app
from app.routers import conversations as conv_router
from app.services.agent_tools import AgentToolExecutor
from app.services.conversation_service import ConversationService, get_conversation_service
from app.services.conversation_store import SQLiteConversationStore
from app.services.llm_provider import MockLLMProvider
from app.services.ndr_workflow import NDRWorkflowService, get_ndr_workflow_service
from app.services.tms_service import TMSService


def _wire_isolated(tmp_path: Path):
    conv_store = SQLiteConversationStore(tmp_path / "conv.db")
    idem_store = SQLiteIdempotencyStore(tmp_path / "ops.db")
    conv_service = ConversationService(conv_store)
    tms_client = DelliveryTMSClient(
        base_url="https://mock.tms.local",
        api_key="test-placeholder",
        timeout=5.0,
        max_retries=0,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True})),
    )
    tms_service = TMSService(client=tms_client, idempotency_store=idem_store, operation_timeout_seconds=10.0)
    workflow = NDRWorkflowService(
        conversation_service=conv_service,
        llm_provider=MockLLMProvider(),
        tool_executor=AgentToolExecutor(tms_service),
    )
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[get_conversation_service] = lambda: conv_service
    app.dependency_overrides[get_ndr_workflow_service] = lambda: workflow
    return saved, tms_client


def test_customer_bootstrap_and_scoped_message_flow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = "test-bootstrap-secret-placeholder"
    monkeypatch.setenv("OPS_AUTH_ENABLED", "true")
    monkeypatch.setenv("OPS_API_KEYS", "op-tok:bob:operator")
    monkeypatch.setenv("CUSTOMER_SESSION_SECRET", secret)
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    get_settings.cache_clear()
    conv_router._customer_bootstrap_limiter.reset()
    saved, _ = _wire_isolated(tmp_path)
    try:
        with TestClient(app) as client:
            # 1. Bootstrap succeeds without operator token and ignores client conversation_id.
            b1 = client.post(
                "/api/v1/conversations/customer-sessions",
                json={
                    "conversation_id": "attacker-chosen-id",
                    "awb": "DLVBOOT001",
                    "ndr_reason": "CUSTOMER_NOT_REACHABLE",
                },
            )
            assert b1.status_code == 201
            cid_1 = b1.json()["conversation_id"]
            assert cid_1 != "attacker-chosen-id"
            assert secret not in b1.text
            tok_1 = b1.headers.get("X-Customer-Session-Token")
            assert tok_1

            # Second session for cross-conversation check.
            b2 = client.post(
                "/api/v1/conversations/customer-sessions",
                json={"awb": "DLVBOOT002", "ndr_reason": "CUSTOMER_NOT_REACHABLE"},
            )
            assert b2.status_code == 201
            cid_2 = b2.json()["conversation_id"]

            # 2. Valid customer message using its scoped token succeeds (no operator token!).
            ok_msg = client.post(
                f"/api/v1/conversations/{cid_1}/messages",
                json={"text": "Hello"},
                headers={"X-Customer-Session-Token": tok_1},
            )
            assert ok_msg.status_code == 200

            # 3. Cross-conversation access rejected (403).
            cross_msg = client.post(
                f"/api/v1/conversations/{cid_2}/messages",
                json={"text": "Wrong conversation"},
                headers={"X-Customer-Session-Token": tok_1},
            )
            assert cross_msg.status_code == 403
            assert cross_msg.json()["error"]["code"] == "CUSTOMER_TOKEN_WRONG_CONVERSATION"

            # 4. Expired token rejected (401).
            expired_tok = issue_customer_token(cid_1, secret=secret, ttl_seconds=1, now_epoch=1)
            assert expired_tok is not None
            exp_msg = client.post(
                f"/api/v1/conversations/{cid_1}/messages",
                json={"text": "Expired"},
                headers={"X-Customer-Session-Token": expired_tok},
            )
            assert exp_msg.status_code == 401

            # 5. Tampered token rejected (401).
            tampered_msg = client.post(
                f"/api/v1/conversations/{cid_1}/messages",
                json={"text": "Tampered"},
                headers={"X-Customer-Session-Token": tok_1 + "tamper"},
            )
            assert tampered_msg.status_code == 401

            # 6. Operator-only POST /api/v1/conversations still requires operator token.
            assert (
                client.post(
                    "/api/v1/conversations",
                    json={"awb": "DLVBOOT003", "ndr_reason": "CUSTOMER_NOT_REACHABLE"},
                ).status_code
                == 401
            )
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)
        get_settings.cache_clear()
        conv_router._customer_bootstrap_limiter.reset()


def test_customer_bootstrap_fails_closed_without_secret_and_rate_limits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPS_AUTH_ENABLED", "true")
    monkeypatch.setenv("OPS_API_KEYS", "op-tok:bob:operator")
    monkeypatch.delenv("CUSTOMER_SESSION_SECRET", raising=False)
    get_settings.cache_clear()
    conv_router._customer_bootstrap_limiter.reset()
    saved, _ = _wire_isolated(tmp_path)
    try:
        with TestClient(app) as client:
            # Missing CUSTOMER_SESSION_SECRET fails closed with 503.
            r_no_secret = client.post(
                "/api/v1/conversations/customer-sessions",
                json={"awb": "DLVBOOT010", "ndr_reason": "CUSTOMER_NOT_REACHABLE"},
            )
            assert r_no_secret.status_code == 503
            assert r_no_secret.json()["error"]["code"] == "CUSTOMER_AUTH_NOT_CONFIGURED"

            # Rate limiting triggers 429 after 10 requests per minute from same IP.
            monkeypatch.setenv("CUSTOMER_SESSION_SECRET", "tmp-secret-for-limit")
            get_settings.cache_clear()
            statuses = [
                client.post(
                    "/api/v1/conversations/customer-sessions",
                    json={"awb": f"DLVRL{i:03d}", "ndr_reason": "CUSTOMER_NOT_REACHABLE"},
                ).status_code
                for i in range(11)
            ]
            assert 429 in statuses
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)
        get_settings.cache_clear()
        conv_router._customer_bootstrap_limiter.reset()
