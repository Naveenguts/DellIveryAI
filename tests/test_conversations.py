"""
Pytest suite for Step 1: Conversation Management Foundation.

Covers:
- Conversation creation (auto and explicit ID) via service & FastAPI endpoint
- Customer and agent message creation with optional `detected_intent`
- Ordered message history retrieval via service & FastAPI endpoint
- Invalid/non-existent conversation ID handling (404 and 422)
- Persistence across database reopen (simulated restart)
- Status, current_step, and structured_outcome updates (all 4 statuses)
- Duplicate IDs (409) and invalid input validation (422)
- Zero message text leaked in logs and zero PII columns in SQLite schema
"""

import logging
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.core.exceptions import AppError, NotFoundError, ValidationFailedError
from app.main import app
from app.models.conversation import ConversationStatus, CustomerLanguage, MessageSender
from app.models.ndr import NDRReasonCode
from app.services.conversation_service import ConversationService, get_conversation_service
from app.services.conversation_store import SQLiteConversationStore


@pytest.fixture()
def conv_service(tmp_path: Path) -> ConversationService:
    store = SQLiteConversationStore(tmp_path / "conversations.db")
    return ConversationService(store)


@pytest.fixture()
def api_client(conv_service: ConversationService):
    from app.core.auth import AuthenticatedOperator, require_conversation_access

    app.dependency_overrides[get_conversation_service] = lambda: conv_service
    app.dependency_overrides[require_conversation_access] = lambda: AuthenticatedOperator(
        operator_id="test-op", role="operator", enforced=False
    )
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def test_create_and_get_conversation_api(api_client: TestClient):
    create_resp = api_client.post(
        "/api/v1/conversations",
        json={
            "awb": "dlv100001",
            "ndr_reason": "CUSTOMER_NOT_REACHABLE",
            "customer_language": "hinglish",
        },
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    assert created["conversation_id"]
    assert created["awb"] == "DLV100001"
    assert created["ndr_reason"] == "CUSTOMER_NOT_REACHABLE"
    assert created["customer_language"] == "hinglish"
    assert created["conversation_status"] == "active"
    assert created["current_step"] == "initial"
    assert created["structured_outcome"] is None
    assert created["created_at"]
    assert created["updated_at"]

    get_resp = api_client.get(f"/api/v1/conversations/{created['conversation_id']}")
    assert get_resp.status_code == 200
    assert get_resp.json() == created

    msg_resp = api_client.get(f"/api/v1/conversations/{created['conversation_id']}/messages")
    assert msg_resp.status_code == 200
    assert msg_resp.json() == {
        "conversation_id": created["conversation_id"],
        "total_messages": 0,
        "messages": [],
    }


def test_message_creation_history_and_log_privacy(
    conv_service: ConversationService,
    api_client: TestClient,
    caplog: pytest.LogCaptureFixture,
):
    conv = conv_service.create_conversation(
        conversation_id="conv-msg-1",
        awb="DLV100002",
        ndr_reason=NDRReasonCode.ADDRESS_ISSUE,
        customer_language=CustomerLanguage.EN,
    )

    with caplog.at_level(logging.INFO):
        m1 = conv_service.add_agent_message(
            conv.conversation_id,
            "Please share your updated landmark and pincode.",
            message_id="msg-1",
        )
        m2 = conv_service.add_customer_message(
            conv.conversation_id,
            "Private text 9876543210 flat 404 Secret Villa",
            detected_intent="address_update",
            message_id="msg-2",
        )

    assert m1.sender == MessageSender.AGENT
    assert m1.detected_intent is None
    assert m2.sender == MessageSender.CUSTOMER
    assert m2.detected_intent == "address_update"

    # Message content must never be written to logs
    assert "9876543210" not in caplog.text
    assert "Secret Villa" not in caplog.text

    resp = api_client.get("/api/v1/conversations/conv-msg-1/messages")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_messages"] == 2
    assert [m["message_id"] for m in body["messages"]] == ["msg-1", "msg-2"]
    assert [m["sender"] for m in body["messages"]] == ["agent", "customer"]
    assert body["messages"][1]["detected_intent"] == "address_update"


def test_persistence_across_database_reopen(tmp_path: Path):
    db_path = tmp_path / "persist.db"

    svc1 = ConversationService(SQLiteConversationStore(db_path))
    svc1.create_conversation(
        conversation_id="conv-persist-1",
        awb="DLV100003",
        ndr_reason="COD_NOT_READY",
        customer_language="hi",
    )
    svc1.add_agent_message("conv-persist-1", "Hello", message_id="m-a1")
    svc1.add_customer_message(
        "conv-persist-1",
        "Online pay kar sakta hoon?",
        detected_intent="prepaid",
        message_id="m-c1",
    )
    svc1.update_conversation_status(
        "conv-persist-1",
        conversation_status=ConversationStatus.RESOLVED,
        current_step="completed",
        structured_outcome={"action": "prepaid"},
    )

    # Reopen with brand-new store and service instances
    svc2 = ConversationService(SQLiteConversationStore(db_path))
    loaded = svc2.get_conversation("conv-persist-1")
    assert loaded.awb == "DLV100003"
    assert loaded.ndr_reason == NDRReasonCode.COD_NOT_READY
    assert loaded.customer_language == CustomerLanguage.HI
    assert loaded.conversation_status == ConversationStatus.RESOLVED
    assert loaded.current_step == "completed"
    assert loaded.structured_outcome == {"action": "prepaid"}

    history = svc2.get_message_history("conv-persist-1")
    assert [m.message_id for m in history] == ["m-a1", "m-c1"]


def test_status_updates_all_supported_lifecycle_states(conv_service: ConversationService):
    conv_service.create_conversation(
        conversation_id="conv-status-1",
        awb="DLV100004",
        ndr_reason="CUSTOMER_REFUSED",
    )

    for status_value, step in [
        ("active", "awaiting_reply"),
        ("escalated", "handoff_to_ops"),
        ("resolved", "confirmed"),
        ("closed", "done"),
    ]:
        updated = conv_service.update_conversation_status(
            "conv-status-1",
            conversation_status=status_value,
            current_step=step,
        )
        assert updated.conversation_status.value == status_value
        assert updated.current_step == step

    # Empty update rejected
    with pytest.raises(ValidationFailedError):
        conv_service.update_conversation_status("conv-status-1")


def test_invalid_and_missing_conversation_ids(api_client: TestClient, conv_service: ConversationService):
    # Unknown ID -> 404
    r1 = api_client.get("/api/v1/conversations/non-existent-id")
    assert r1.status_code == 404
    assert r1.json()["error"]["code"] == "NOT_FOUND"

    r2 = api_client.get("/api/v1/conversations/non-existent-id/messages")
    assert r2.status_code == 404

    # Invalid ID format -> 422
    r3 = api_client.get("/api/v1/conversations/bad%20id%21")
    assert r3.status_code == 422
    assert r3.json()["error"]["code"] == "VALIDATION_FAILED"

    with pytest.raises(NotFoundError):
        conv_service.add_customer_message("missing-conv", "Hello")

    with pytest.raises(NotFoundError):
        conv_service.update_conversation_status("missing-conv", current_step="done")


def test_duplicate_and_invalid_inputs(api_client: TestClient, conv_service: ConversationService):
    # Explicit conversation ID created once
    first = api_client.post(
        "/api/v1/conversations",
        json={
            "conversation_id": "dup-conv-1",
            "awb": "DLV100005",
            "ndr_reason": "FUTURE_DELIVERY_REQUESTED",
            "customer_language": "ta",
        },
    )
    assert first.status_code == 201

    # Duplicate conversation ID -> 409
    dup = api_client.post(
        "/api/v1/conversations",
        json={
            "conversation_id": "dup-conv-1",
            "awb": "DLV100005",
            "ndr_reason": "FUTURE_DELIVERY_REQUESTED",
        },
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "CONVERSATION_ALREADY_EXISTS"

    # Duplicate message ID -> 409
    conv_service.add_customer_message("dup-conv-1", "Hi", message_id="dup-msg-1")
    with pytest.raises(AppError) as exc_info:
        conv_service.add_agent_message("dup-conv-1", "Hello", message_id="dup-msg-1")
    assert exc_info.value.status_code == 409

    # Invalid request payloads -> 422
    for bad_payload in [
        {"awb": "DLV100006", "ndr_reason": "UNKNOWN_REASON"},
        {"awb": "DLV100006", "ndr_reason": "ADDRESS_ISSUE", "customer_language": "french"},
        {"awb": "x", "ndr_reason": "ADDRESS_ISSUE"},
        {"awb": "DLV100006", "ndr_reason": "ADDRESS_ISSUE", "current_step": "   "},
        {"awb": "DLV100006", "ndr_reason": "ADDRESS_ISSUE", "conversation_id": "bad id!"},
    ]:
        resp = api_client.post("/api/v1/conversations", json=bad_payload)
        assert resp.status_code == 422

    # Blank message text and invalid status rejected in service
    with pytest.raises(ValidationFailedError):
        conv_service.add_customer_message("dup-conv-1", "   ")
    with pytest.raises(ValidationFailedError):
        conv_service.update_conversation_status("dup-conv-1", conversation_status="invalid")


def test_sqlite_schema_has_no_unnecessary_pii_columns(tmp_path: Path):
    db_path = tmp_path / "schema_check.db"
    SQLiteConversationStore(db_path)

    conn = sqlite3.connect(str(db_path))
    try:
        conv_cols = [r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()]
        msg_cols = [r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()]
    finally:
        conn.close()

    assert conv_cols == [
        "conversation_id",
        "awb",
        "ndr_reason",
        "customer_language",
        "conversation_status",
        "current_step",
        "structured_outcome",
        "created_at",
        "updated_at",
    ]
    assert msg_cols == [
        "message_id",
        "conversation_id",
        "sender",
        "message_text",
        "detected_intent",
        "client_message_id",
        "processing_status",
        "created_at",
    ]
