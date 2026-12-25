"""
Comprehensive mocked tests for Phase 2: Human Takeover, Escalation, Release,
Operator Reply, Timeline integration, and legacy SQLite migration.

Zero live TMS POST requests. Zero LLM network calls.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from app.integrations.idempotency_store import SQLiteIdempotencyStore
from app.integrations.tms_client import DelliveryTMSClient
from app.main import create_app
from app.models.conversation import ConversationStatus, CustomerLanguage, MessageSender
from app.models.ndr import NDRReasonCode
from app.routers.ops import get_ops_control_service, get_ops_service
from app.services.agent_tools import AgentToolExecutor
from app.services.conversation_service import ConversationService
from app.services.conversation_store import SQLiteConversationStore
from app.services.llm_provider import MockLLMProvider
from app.services.ndr_workflow import NDRWorkflowService
from app.services.ops_service import OpsControlService, OpsService, OpsTTLCache, compute_tenant_id
from app.services.tms_service import TMSService
from scripts.run_eval import RecordingMockTMSService


class _TakeoverEnv:
    def __init__(self, tmp_path: Path) -> None:
        self.conv_store = SQLiteConversationStore(tmp_path / "convs.db")
        self.conv_service = ConversationService(self.conv_store)
        self.ops_store = SQLiteIdempotencyStore(tmp_path / "ops.db", lease_seconds=90.0)
        self.control = OpsControlService(self.conv_store)
        self.mock_tms = RecordingMockTMSService()
        self.llm = MockLLMProvider()
        self.workflow = NDRWorkflowService(
            conversation_service=self.conv_service,
            llm_provider=self.llm,
            tool_executor=AgentToolExecutor(self.mock_tms),  # type: ignore[arg-type]
        )

        # Read-only mocked TMS client for Phase 1 timeline endpoint
        def _dispatch(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            return httpx.Response(
                200,
                json={
                    "awb": "AWB_T1",
                    "status": "NDR",
                    "timeline": [
                        {
                            "event": "NDR_CREATED",
                            "timestamp": "2020-01-01T00:00:00+00:00",
                            "reason": "ADDRESS_ISSUE",
                        }
                    ],
                },
            )

        client = DelliveryTMSClient(
            base_url="https://tms.mock.local",
            api_key="MOCK_OPS_KEY",
            max_retries=0,
            transport=httpx.MockTransport(_dispatch),
        )
        self.ops_service = OpsService(
            tms_service=TMSService(client),
            conversation_store=self.conv_store,
            idempotency_store=self.ops_store,
            cache=OpsTTLCache(ttl_seconds=20.0),
            tenant_id=compute_tenant_id("MOCK_OPS_KEY"),
        )

        from app.core.auth import AuthenticatedOperator, require_ops_operator

        self.app = create_app()
        self.app.dependency_overrides[get_ops_control_service] = lambda: self.control
        self.app.dependency_overrides[get_ops_service] = lambda: self.ops_service
        self.app.dependency_overrides[require_ops_operator] = lambda: AuthenticatedOperator(
            operator_id="test-op", role="operator", enforced=False
        )
        self.http = TestClient(self.app)

        self.conv = self.conv_service.create_conversation(
            conversation_id="CONV_T1",
            awb="AWB_T1",
            ndr_reason=NDRReasonCode.ADDRESS_ISSUE,
            customer_language=CustomerLanguage.EN,
            current_step="awaiting_confirmation",
            structured_outcome={
                "workflow_stage": "awaiting_confirmation",
                "workflow_action": "schedule_reattempt",
                "pending_slots": {"date": "2026-12-24", "slot": "evening"},
                "pending_operation_id": "conv:CONV_T1:schedule_reattempt:gen-1",
                "generation": 1,
            },
        )


def test_escalate_takeover_reply_release_and_timeline(tmp_path: Path, caplog):
    env = _TakeoverEnv(tmp_path)

    # Reply before takeover MUST fail 409
    pre = env.http.post(
        "/api/v1/ops/conversations/CONV_T1/reply",
        json={"operator_id": "ops-1", "text": "Hello"},
    )
    assert pre.status_code == 409
    assert pre.json()["error"]["code"] == "TAKEOVER_REQUIRED"

    # Escalate (phone redacted)
    esc = env.http.post(
        "/api/v1/ops/conversations/CONV_T1/escalate",
        json={"operator_id": "ops-1", "reason": "VIP asked callback on 9876543210"},
    )
    assert esc.status_code == 200
    assert esc.json()["conversation_status"] == "escalated"
    assert esc.json()["human_takeover"] is False

    # Takeover
    to = env.http.post(
        "/api/v1/ops/conversations/CONV_T1/takeover",
        json={"operator_id": "ops-1", "reason": "Handling manually"},
    )
    assert to.status_code == 200
    assert to.json()["human_takeover"] is True
    assert to.json()["takeover_owner"] == "ops-1"
    assert to.json()["pending_write_executed"] is False

    # Another operator cannot steal takeover or reply
    other = env.http.post(
        "/api/v1/ops/conversations/CONV_T1/reply",
        json={"operator_id": "ops-2", "text": "Hijack"},
    )
    assert other.status_code == 409
    assert other.json()["error"]["code"] == "TAKEOVER_OWNED_BY_OTHER"

    # Operator reply persists with sender='operator' and is not logged verbatim
    with caplog.at_level("INFO"):
        rep = env.http.post(
            "/api/v1/ops/conversations/CONV_T1/reply",
            json={"operator_id": "ops-1", "text": "Hi, this is ops support PRIVATE_MSG."},
        )
    assert rep.status_code == 200
    assert rep.json()["sender"] == "operator"
    assert "PRIVATE_MSG" not in caplog.text

    history = env.conv_service.get_message_history("CONV_T1")
    assert len(history) == 1
    assert history[0].sender == MessageSender.OPERATOR

    # Release back to AI preserves pending workflow state and executes NO TMS write!
    rel = env.http.post(
        "/api/v1/ops/conversations/CONV_T1/release",
        json={"operator_id": "ops-1", "note": "Back to AI"},
    )
    assert rel.status_code == 200
    assert rel.json()["human_takeover"] is False
    assert rel.json()["conversation_status"] == "active"
    assert rel.json()["workflow_stage"] == "awaiting_confirmation"
    assert rel.json()["pending_write_executed"] is False
    assert env.mock_tms.writes == []

    after_rel = env.conv_service.get_conversation("CONV_T1")
    assert after_rel.structured_outcome["pending_slots"] == {"date": "2026-12-24", "slot": "evening"}
    assert after_rel.structured_outcome["pending_operation_id"] == "conv:CONV_T1:schedule_reattempt:gen-1"

    # Phase 1 timeline includes TMS event, operator message, AND escalated/takeover/released events
    tl = env.http.get("/api/v1/ops/conversations/CONV_T1/timeline")
    assert tl.status_code == 200
    entries = tl.json()["entries"]
    assert "9876543210" not in json.dumps(entries)
    assert any(e["source"] == "message" and e["actor"] == "operator" for e in entries)
    ops_event_types = [e["event_type"] for e in entries if e["source"] == "ops_event"]
    assert ops_event_types == ["escalated", "takeover", "released"]


def test_ai_reply_and_tms_write_blocked_during_takeover(tmp_path: Path):
    env = _TakeoverEnv(tmp_path)
    env.http.post(
        "/api/v1/ops/conversations/CONV_T1/takeover",
        json={"operator_id": "ops-1"},
    )

    # Even though conversation is in `awaiting_confirmation` and customer sends "Yes, correct",
    # human takeover MUST block both AI reply AND automatic TMS write!
    turn = asyncio.run(env.workflow.process_message("CONV_T1", "Yes, correct"))
    assert turn.workflow_stage == "human_takeover"
    assert turn.agent_reply == ""
    assert env.mock_tms.writes == []
    assert len(env.llm.calls) == 0

    # Customer message WAS saved so operator sees it; NO agent message was saved.
    msgs = env.conv_service.get_message_history("CONV_T1")
    assert [(m.sender.value, m.message_text) for m in msgs] == [("customer", "Yes, correct")]

    # Persisted workflow state remains untouched.
    conv = env.conv_service.get_conversation("CONV_T1")
    assert conv.structured_outcome["workflow_stage"] == "awaiting_confirmation"
    assert conv.structured_outcome["human_takeover"] is True


def test_stop_opt_out_still_respected_during_human_takeover(tmp_path: Path):
    env = _TakeoverEnv(tmp_path)
    env.http.post(
        "/api/v1/ops/conversations/CONV_T1/takeover",
        json={"operator_id": "ops-1"},
    )

    turn = asyncio.run(env.workflow.process_message("CONV_T1", "STOP"))
    assert turn.workflow_stage == "opted_out"
    assert turn.conversation_status == ConversationStatus.CLOSED
    assert len(env.mock_tms.writes) == 1
    assert env.mock_tms.writes[0]["tool"] == "opt_out"

    # Subsequent operator reply MUST be blocked after STOP opt-out.
    blocked = env.http.post(
        "/api/v1/ops/conversations/CONV_T1/reply",
        json={"operator_id": "ops-1", "text": "Checking in"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "CONVERSATION_OPTED_OUT"


def test_concurrent_ai_and_operator_requests_blocked(tmp_path: Path):
    env = _TakeoverEnv(tmp_path)
    env.conv_store.claim_processing("CONV_T1", "ai", lease_seconds=60.0)

    # Operator takeover fails 409 while AI turn is actively processing
    busy_to = env.http.post(
        "/api/v1/ops/conversations/CONV_T1/takeover",
        json={"operator_id": "ops-1"},
    )
    assert busy_to.status_code == 409
    assert busy_to.json()["error"]["code"] == "CONVERSATION_BUSY"

    env.conv_store.release_processing("CONV_T1", "ai")

    # Now takeover succeeds; simulate in-flight operator reply blocking AI
    env.http.post(
        "/api/v1/ops/conversations/CONV_T1/takeover",
        json={"operator_id": "ops-1"},
    )
    env.conv_store.claim_processing("CONV_T1", "operator", lease_seconds=60.0)

    with pytest.raises(Exception) as exc_info:
        asyncio.run(env.workflow.process_message("CONV_T1", "Hello"))
    assert getattr(exc_info.value, "error_code", None) == "CONVERSATION_BUSY"


def test_legacy_sqlite_messages_check_migration_preserves_existing_records(tmp_path: Path):
    db_path = tmp_path / "legacy_convs.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE conversations (
            conversation_id     TEXT PRIMARY KEY,
            awb                 TEXT NOT NULL,
            ndr_reason          TEXT NOT NULL,
            customer_language   TEXT,
            conversation_status TEXT NOT NULL CHECK (
                conversation_status IN ('active', 'resolved', 'escalated', 'closed')
            ),
            current_step        TEXT NOT NULL,
            structured_outcome  TEXT,
            created_at          TEXT NOT NULL,
            updated_at          TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE messages (
            message_id      TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            sender          TEXT NOT NULL CHECK (sender IN ('customer', 'agent')),
            message_text    TEXT NOT NULL,
            detected_intent TEXT,
            created_at      TEXT NOT NULL,
            FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id)
        );
        """
    )
    conn.execute(
        """
        INSERT INTO conversations VALUES (
            'LEG1', 'AWB_LEG', 'ADDRESS_ISSUE', 'en', 'active', 'initial',
            '{"workflow_stage":"collecting","generation":1}',
            '2026-12-01T10:00:00+00:00', '2026-12-01T10:00:00+00:00'
        )
        """
    )
    conn.execute(
        """
        INSERT INTO messages VALUES (
            'M_CUST', 'LEG1', 'customer', 'Old customer msg', NULL, '2026-12-01T10:00:01+00:00'
        )
        """
    )
    conn.execute(
        """
        INSERT INTO messages VALUES (
            'M_AGENT', 'LEG1', 'agent', 'Old agent msg', NULL, '2026-12-01T10:00:02+00:00'
        )
        """
    )
    conn.commit()
    conn.close()

    # Reopening via SQLiteConversationStore migrates CHECK constraint in place without data loss.
    store = SQLiteConversationStore(db_path)
    store.add_message(
        message_id="M_OPS",
        conversation_id="LEG1",
        sender=MessageSender.OPERATOR,
        message_text="New operator msg",
    )

    msgs = store.list_messages("LEG1")
    assert [(m.message_id, m.sender, m.message_text) for m in msgs] == [
        ("M_CUST", MessageSender.CUSTOMER, "Old customer msg"),
        ("M_AGENT", MessageSender.AGENT, "Old agent msg"),
        ("M_OPS", MessageSender.OPERATOR, "New operator msg"),
    ]
