"""
Tests for customer-message persistence before LLM analysis, failure handling,
and atomic per-conversation `client_message_id` idempotency.

All LLM and TMS calls are mocked — zero live external requests.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
from typing import Any

from fastapi.testclient import TestClient
import pytest

from app.core.exceptions import AppError
from app.integrations.tms_exceptions import TMSServerError
from app.main import create_app
from app.models.conversation import ConversationStatus, CustomerLanguage, MessageSender
from app.models.ndr import NDRReasonCode
from app.services.agent_tools import AgentToolExecutor
from app.services.conversation_service import ConversationService, get_conversation_service
from app.services.conversation_store import SQLiteConversationStore
from app.services.llm_exceptions import LLMInvalidResponseError, LLMTimeoutError
from app.services.llm_provider import LLMProvider, MockLLMProvider
from app.services.ndr_workflow import NDRWorkflowService, get_ndr_workflow_service


class _RecordingMockLLM(LLMProvider):
    """Mock LLM provider capturing every `user_context` sent to `analyze_turn()`."""

    def __init__(self, handler: Any) -> None:
        self.calls: list[str] = []
        self._handler = handler

    async def analyze_turn(self, system_prompt: str, user_context: str) -> str:
        self.calls.append(user_context)
        result = self._handler(user_context)
        if asyncio.iscoroutine(result):
            return await result
        return result


class _FakeTMSService:
    """Minimal mocked TMS service tracking calls without any HTTP requests."""

    def __init__(self, pincode_error: Exception | None = None) -> None:
        self.writes: list[tuple[str, str]] = []
        self.pincode_calls: list[str] = []
        self._pincode_error = pincode_error

    async def check_pincode_serviceability(self, pincode: str) -> dict[str, Any]:
        self.pincode_calls.append(pincode)
        if self._pincode_error is not None:
            raise self._pincode_error
        return {"valid": True, "serviceable": True}

    async def schedule_reattempt(self, awb: str, **kwargs: Any) -> dict[str, Any]:
        self.writes.append(("reattempt", awb))
        return {"status": "ok"}

    async def update_address(self, awb: str, **kwargs: Any) -> dict[str, Any]:
        self.writes.append(("address", awb))
        return {"status": "ok"}

    async def switch_to_prepaid(self, awb: str, **kwargs: Any) -> dict[str, Any]:
        self.writes.append(("payment-mode", awb))
        return {"payment_mode": "PREPAID_PENDING"}

    async def confirm_rto(self, awb: str, **kwargs: Any) -> dict[str, Any]:
        self.writes.append(("rto", awb))
        return {"status": "ok"}

    async def opt_out(self, awb: str, **kwargs: Any) -> dict[str, Any]:
        self.writes.append(("opt-out", awb))
        return {"status": "ok"}


def _build_env(
    tmp_path: Path,
    llm_provider: LLMProvider,
    tms_service: _FakeTMSService | None = None,
) -> tuple[TestClient, ConversationService, _FakeTMSService]:
    store = SQLiteConversationStore(tmp_path / "conversations.db")
    conv_service = ConversationService(store)
    tms = tms_service or _FakeTMSService()
    workflow = NDRWorkflowService(
        conversation_service=conv_service,
        llm_provider=llm_provider,
        tool_executor=AgentToolExecutor(tms),  # type: ignore[arg-type]
    )
    from app.core.auth import AuthenticatedOperator, require_customer_or_operator

    app = create_app()
    app.dependency_overrides[get_conversation_service] = lambda: conv_service
    app.dependency_overrides[get_ndr_workflow_service] = lambda: workflow
    app.dependency_overrides[require_customer_or_operator] = lambda: AuthenticatedOperator(
        operator_id="test-op", role="operator", enforced=False
    )
    return TestClient(app), conv_service, tms


def _create_conv(conv_service: ConversationService, conv_id: str = "conv-1") -> None:
    conv_service.create_conversation(
        conversation_id=conv_id,
        awb="DLV100001",
        ndr_reason=NDRReasonCode.FUTURE_DELIVERY_REQUESTED,
        customer_language=CustomerLanguage.EN,
        current_step="initial",
        structured_outcome={
            "workflow_stage": "collecting",
            "pending_slots": {"date": "2026-12-24"},
            "pending_operation_id": None,
            "generation": 1,
        },
    )


def test_exhausted_gemini_429_persists_message_returns_502_and_releases_lease(
    tmp_path: Path,
) -> None:
    def _raise_429(_ctx: str) -> str:
        raise AppError(
            message="LLM rate limit (429) exhausted.",
            error_code="LLM_API_ERROR",
            status_code=502,
        )

    client, conv_service, tms = _build_env(tmp_path, _RecordingMockLLM(_raise_429))
    _create_conv(conv_service)

    resp = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Tomorrow afternoon, please.", "client_message_id": "cli-429-1"},
    )
    assert resp.status_code == 502
    assert tms.writes == []

    msgs = conv_service.get_message_history("conv-1")
    assert len(msgs) == 1
    assert msgs[0].sender == MessageSender.CUSTOMER
    assert msgs[0].message_text == "Tomorrow afternoon, please."
    assert msgs[0].detected_intent is None

    # Workflow state, pending_slots, pending_operation_id, and generation untouched.
    conv = conv_service.get_conversation("conv-1")
    assert conv.conversation_status == ConversationStatus.ACTIVE
    assert conv.structured_outcome["workflow_stage"] == "collecting"
    assert conv.structured_outcome["pending_slots"] == {"date": "2026-12-24"}
    assert conv.structured_outcome["pending_operation_id"] is None
    assert conv.structured_outcome["generation"] == 1
    # AI processing lease must have been released so follow-up messages can run.
    assert conv.structured_outcome.get("active_actor") is None

    # Retrying with the SAME client_message_id is allowed to resume the failed pending message,
    # and never inserts a second customer message row.
    retry_resp = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Tomorrow afternoon, please.", "client_message_id": "cli-429-1"},
    )
    assert retry_resp.status_code == 502
    assert len(conv_service.get_message_history("conv-1")) == 1


@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        (LLMTimeoutError("LLM request timed out."), 504),
        (LLMInvalidResponseError("Malformed JSON"), 502),
    ],
)
def test_llm_timeout_and_malformed_response_preserve_customer_message(
    tmp_path: Path,
    exc: Exception,
    expected_status: int,
) -> None:
    def _fail(_ctx: str) -> str:
        raise exc

    client, conv_service, tms = _build_env(tmp_path, _RecordingMockLLM(_fail))
    _create_conv(conv_service)

    resp = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Deliver next week"},
    )
    assert resp.status_code == expected_status
    assert tms.writes == []

    msgs = conv_service.get_message_history("conv-1")
    assert len(msgs) == 1
    assert msgs[0].sender == MessageSender.CUSTOMER
    assert msgs[0].message_text == "Deliver next week"
    assert msgs[0].detected_intent is None

    conv = conv_service.get_conversation("conv-1")
    assert conv.structured_outcome.get("active_actor") is None


def test_normal_turn_persists_once_and_includes_message_once_in_llm_context(
    tmp_path: Path,
) -> None:
    llm = _RecordingMockLLM(
        lambda _ctx: json.dumps(
            {
                "detected_intent": "FUTURE_DELIVERY_REQUESTED",
                "detected_language": "en",
                "confidence": 0.95,
                "extracted_information": {"slot": "afternoon"},
                "missing_information": [],
                "suggested_next_step": "ask_confirmation",
                "customer_reply": "Confirm afternoon delivery?",
            }
        )
    )
    client, conv_service, _tms = _build_env(tmp_path, llm)
    _create_conv(conv_service)

    resp = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Afternoon works great", "client_message_id": "cli-ok-1"},
    )
    assert resp.status_code == 200
    assert resp.json()["detected_intent"] == "FUTURE_DELIVERY_REQUESTED"

    # Exactly 1 customer message + 1 agent message in SQLite, intent updated on customer row.
    msgs = conv_service.get_message_history("conv-1")
    assert len(msgs) == 2
    assert msgs[0].sender == MessageSender.CUSTOMER
    assert msgs[0].message_text == "Afternoon works great"
    assert msgs[0].detected_intent == "FUTURE_DELIVERY_REQUESTED"
    assert msgs[1].sender == MessageSender.AGENT

    # The latest customer message appears EXACTLY ONCE in the LLM prompt context.
    assert len(llm.calls) == 1
    assert json.dumps(llm.calls[0]).count("Afternoon works great") == 1

    # Duplicate client_message_id after success -> 409, zero extra LLM call, zero duplicate row.
    dup = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Afternoon works great", "client_message_id": "cli-ok-1"},
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "DUPLICATE_CLIENT_MESSAGE"
    assert len(llm.calls) == 1
    assert len(conv_service.get_message_history("conv-1")) == 2

    # Same client_message_id in a DIFFERENT conversation is allowed (per-conversation scope).
    _create_conv(conv_service, conv_id="conv-2")
    other = client.post(
        "/api/v1/conversations/conv-2/messages",
        json={"text": "Afternoon works great", "client_message_id": "cli-ok-1"},
    )
    assert other.status_code == 200
    assert len(llm.calls) == 2


def test_concurrent_duplicate_client_message_id_executes_exactly_once(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        store = SQLiteConversationStore(tmp_path / "conc.db")
        conv_service = ConversationService(store)
        _create_conv(conv_service)

        started = asyncio.Event()
        release = asyncio.Event()
        llm_calls = 0

        async def _slow_llm(_ctx: str) -> str:
            nonlocal llm_calls
            llm_calls += 1
            started.set()
            await release.wait()
            return json.dumps(
                {
                    "detected_intent": "FUTURE_DELIVERY_REQUESTED",
                    "detected_language": "en",
                    "confidence": 0.9,
                    "extracted_information": {"slot": "morning"},
                    "missing_information": [],
                    "suggested_next_step": "ask_confirmation",
                    "customer_reply": "Confirm morning?",
                }
            )

        workflow = NDRWorkflowService(
            conversation_service=conv_service,
            llm_provider=_RecordingMockLLM(_slow_llm),
            tool_executor=AgentToolExecutor(_FakeTMSService()),  # type: ignore[arg-type]
        )

        task1 = asyncio.create_task(
            workflow.process_message("conv-1", "Morning please", client_message_id="dup-race-1")
        )
        await started.wait()

        # Second concurrent request while first owns the AI lease must fail fast with 409.
        with pytest.raises(AppError) as exc_info:
            await workflow.process_message(
                "conv-1", "Morning please", client_message_id="dup-race-1"
            )
        assert exc_info.value.status_code == 409

        release.set()
        res = await task1
        assert res.detected_intent.value == "FUTURE_DELIVERY_REQUESTED"
        assert llm_calls == 1

        msgs = conv_service.get_message_history("conv-1")
        assert sum(1 for m in msgs if m.sender == MessageSender.CUSTOMER) == 1

    asyncio.run(_run())


def test_pincode_validation_failure_keeps_customer_message_persisted(
    tmp_path: Path,
) -> None:
    llm = MockLLMProvider(
        lambda _sys, _ctx: json.dumps(
            {
                "detected_intent": "ADDRESS_ISSUE",
                "detected_language": "en",
                "confidence": 0.95,
                "extracted_information": {"pincode": "600028"},
                "missing_information": [],
                "suggested_next_step": "validate_pincode",
                "customer_reply": "Checking pincode...",
            }
        )
    )
    tms = _FakeTMSService(pincode_error=TMSServerError("TMS down", upstream_status=503))
    client, conv_service, _ = _build_env(tmp_path, llm, tms_service=tms)
    _create_conv(conv_service)

    resp = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Change pincode to 600028"},
    )
    assert resp.status_code == 502
    assert tms.pincode_calls == ["600028"]
    assert tms.writes == []

    msgs = conv_service.get_message_history("conv-1")
    assert len(msgs) == 1
    assert msgs[0].sender == MessageSender.CUSTOMER
    assert msgs[0].message_text == "Change pincode to 600028"
    assert conv_service.get_conversation("conv-1").structured_outcome.get("active_actor") is None


def test_invalid_client_message_id_rejected(tmp_path: Path) -> None:
    client, conv_service, _ = _build_env(tmp_path, MockLLMProvider(lambda _s, _c: "{}"))
    _create_conv(conv_service)

    for bad_id in ("bad id!", "a" * 129, "   "):
        resp = client.post(
            "/api/v1/conversations/conv-1/messages",
            json={"text": "Hello", "client_message_id": bad_id},
        )
        assert resp.status_code == 422


def test_legacy_db_migration_adds_client_message_id_preserving_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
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
            sender          TEXT NOT NULL CHECK (sender IN ('customer', 'agent', 'operator')),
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
            'legacy-conv', 'DLV999', 'ADDRESS_ISSUE', 'en', 'active', 'initial', NULL,
            '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00'
        );
        """
    )
    conn.execute(
        """
        INSERT INTO messages VALUES (
            'legacy-msg-1', 'legacy-conv', 'customer', 'Existing message', NULL,
            '2026-12-01T00:00:00+00:00'
        );
        """
    )
    conn.commit()
    conn.close()

    # Reopen through SQLiteConversationStore -> migration runs cleanly, rows preserved.
    store = SQLiteConversationStore(db_path)
    history = store.list_messages("legacy-conv")
    assert len(history) == 1
    assert history[0].message_text == "Existing message"

    # New per-conversation idempotency works immediately after migration.
    store.add_message(
        message_id="new-msg-1",
        conversation_id="legacy-conv",
        sender=MessageSender.CUSTOMER,
        message_text="Second",
        client_message_id="cid-1",
    )
    with pytest.raises(AppError) as exc_info:
        store.add_message(
            message_id="new-msg-2",
            conversation_id="legacy-conv",
            sender=MessageSender.CUSTOMER,
            message_text="Duplicate",
            client_message_id="cid-1",
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.error_code == "DUPLICATE_CLIENT_MESSAGE"


def test_lease_heartbeat_blocks_concurrent_ai_turn_beyond_initial_lease(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        store = SQLiteConversationStore(tmp_path / "lease.db")
        conv_service = ConversationService(store)
        _create_conv(conv_service)

        started = asyncio.Event()

        async def _slow_llm(_ctx: str) -> str:
            started.set()
            # Sleep well beyond the 0.12s initial lease so heartbeat renewal MUST fire.
            await asyncio.sleep(0.35)
            return json.dumps(
                {
                    "detected_intent": "FUTURE_DELIVERY_REQUESTED",
                    "detected_language": "en",
                    "confidence": 0.9,
                    "extracted_information": {"slot": "evening"},
                    "missing_information": [],
                    "suggested_next_step": "ask_confirmation",
                    "customer_reply": "Confirm evening?",
                }
            )

        workflow = NDRWorkflowService(
            conversation_service=conv_service,
            llm_provider=_RecordingMockLLM(_slow_llm),
            tool_executor=AgentToolExecutor(_FakeTMSService()),  # type: ignore[arg-type]
            lease_seconds=0.12,
        )

        task1 = asyncio.create_task(
            workflow.process_message("conv-1", "Evening please", client_message_id="lease-msg-1")
        )
        await started.wait()
        # Wait past initial 0.12s lease expiry.
        await asyncio.sleep(0.20)

        # Heartbeat must keep the lease alive so a second AI turn is still blocked.
        with pytest.raises(AppError) as exc_info:
            await workflow.process_message(
                "conv-1", "Another message", client_message_id="lease-msg-2"
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.error_code == "CONVERSATION_BUSY"

        res = await task1
        assert res.detected_intent.value == "FUTURE_DELIVERY_REQUESTED"
        assert conv_service.get_conversation("conv-1").structured_outcome.get("active_actor") is None

    asyncio.run(_run())


def test_safe_retry_after_502_updates_original_message_and_blocks_after_completion(
    tmp_path: Path,
) -> None:
    calls_seen: list[str] = []

    def _fail_once_then_succeed(ctx: str) -> str:
        calls_seen.append(json.dumps(ctx))
        if len(calls_seen) == 1:
            raise AppError("Rate limit 429", error_code="LLM_API_ERROR", status_code=502)
        return json.dumps(
            {
                "detected_intent": "FUTURE_DELIVERY_REQUESTED",
                "detected_language": "en",
                "confidence": 0.95,
                "extracted_information": {"slot": "afternoon"},
                "missing_information": [],
                "suggested_next_step": "ask_confirmation",
                "customer_reply": "Confirm afternoon?",
            }
        )

    client, conv_service, tms = _build_env(tmp_path, _RecordingMockLLM(_fail_once_then_succeed))
    _create_conv(conv_service)

    # Attempt 1: fails with 502, message persisted as pending with intent=None.
    r1 = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Tomorrow afternoon please", "client_message_id": "retry-ok-1"},
    )
    assert r1.status_code == 502
    assert tms.writes == []
    msgs_after_fail = conv_service.get_message_history("conv-1")
    assert len(msgs_after_fail) == 1
    original_msg_id = msgs_after_fail[0].message_id
    assert msgs_after_fail[0].detected_intent is None

    # Attempt 2: SAME client_message_id resumes, updates original row, zero duplicate insert.
    r2 = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Tomorrow afternoon please", "client_message_id": "retry-ok-1"},
    )
    assert r2.status_code == 200
    assert r2.json()["detected_intent"] == "FUTURE_DELIVERY_REQUESTED"
    assert calls_seen[1].count("Tomorrow afternoon please") == 1

    msgs_after_ok = conv_service.get_message_history("conv-1")
    assert len(msgs_after_ok) == 2
    assert msgs_after_ok[0].message_id == original_msg_id
    assert msgs_after_ok[0].detected_intent == "FUTURE_DELIVERY_REQUESTED"
    assert msgs_after_ok[1].sender == MessageSender.AGENT

    # Attempt 3: completed client_message_id MUST NOT trigger duplicate LLM/TMS processing.
    r3 = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Tomorrow afternoon please", "client_message_id": "retry-ok-1"},
    )
    assert r3.status_code == 409
    assert r3.json()["error"]["code"] == "DUPLICATE_CLIENT_MESSAGE"
    assert len(calls_seen) == 2


def test_concurrent_retries_of_pending_message_execute_only_once(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        store = SQLiteConversationStore(tmp_path / "retry_race.db")
        conv_service = ConversationService(store)
        _create_conv(conv_service)

        attempt = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def _flaky_llm(_ctx: str) -> str:
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                raise AppError("Rate limit 429", error_code="LLM_API_ERROR", status_code=502)
            started.set()
            await release.wait()
            return json.dumps(
                {
                    "detected_intent": "FUTURE_DELIVERY_REQUESTED",
                    "detected_language": "en",
                    "confidence": 0.9,
                    "extracted_information": {"slot": "morning"},
                    "missing_information": [],
                    "suggested_next_step": "ask_confirmation",
                    "customer_reply": "Confirm morning?",
                }
            )

        workflow = NDRWorkflowService(
            conversation_service=conv_service,
            llm_provider=_RecordingMockLLM(_flaky_llm),
            tool_executor=AgentToolExecutor(_FakeTMSService()),  # type: ignore[arg-type]
        )

        # First call fails -> leaves pending message in SQLite.
        with pytest.raises(AppError):
            await workflow.process_message("conv-1", "Morning please", client_message_id="race-retry-1")

        retry_task_1 = asyncio.create_task(
            workflow.process_message("conv-1", "Morning please", client_message_id="race-retry-1")
        )
        await started.wait()

        with pytest.raises(AppError) as exc_info:
            await workflow.process_message(
                "conv-1", "Morning please", client_message_id="race-retry-1"
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.error_code == "CONVERSATION_BUSY"

        release.set()
        res = await retry_task_1
        assert res.detected_intent.value == "FUTURE_DELIVERY_REQUESTED"
        assert attempt == 2  # 1 failed + 1 succeeded retry
        assert sum(1 for m in conv_service.get_message_history("conv-1") if m.sender == MessageSender.CUSTOMER) == 1

    asyncio.run(_run())


@pytest.mark.parametrize(
    "phone_like_id",
    [
        "9876543210",
        "919876543210",
        "09876543210",
        "91-9876543210",
        "987-654-3210",
    ],
)
def test_phone_like_client_message_ids_rejected(tmp_path: Path, phone_like_id: str) -> None:
    client, conv_service, _ = _build_env(tmp_path, MockLLMProvider(lambda _s, _c: "{}"))
    _create_conv(conv_service)

    resp = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Hello", "client_message_id": phone_like_id},
    )
    assert resp.status_code == 422


def test_opaque_uuid_client_message_id_accepted(tmp_path: Path) -> None:
    llm = _RecordingMockLLM(
        lambda _ctx: json.dumps(
            {
                "detected_intent": "FUTURE_DELIVERY_REQUESTED",
                "detected_language": "en",
                "confidence": 0.9,
                "extracted_information": {"slot": "morning"},
                "missing_information": [],
                "suggested_next_step": "ask_confirmation",
                "customer_reply": "Confirm morning?",
            }
        )
    )
    client, conv_service, _ = _build_env(tmp_path, llm)
    _create_conv(conv_service)

    resp = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={
            "text": "Morning please",
            "client_message_id": "550e8400-e29b-41d4-a716-446655440000",
        },
    )
    assert resp.status_code == 200


def test_idempotency_payload_mismatch_rejected_and_original_preserved(
    tmp_path: Path,
) -> None:
    calls = 0

    def _fail_once_then_succeed(_ctx: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise AppError("Rate limit 429", error_code="LLM_API_ERROR", status_code=502)
        return json.dumps(
            {
                "detected_intent": "FUTURE_DELIVERY_REQUESTED",
                "detected_language": "en",
                "confidence": 0.95,
                "extracted_information": {"slot": "afternoon"},
                "missing_information": [],
                "suggested_next_step": "ask_confirmation",
                "customer_reply": "Confirm afternoon?",
            }
        )

    client, conv_service, _tms = _build_env(tmp_path, _RecordingMockLLM(_fail_once_then_succeed))
    _create_conv(conv_service)

    # 1. Initial call fails with 502 -> persisted as pending.
    r1 = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Tomorrow afternoon please", "client_message_id": "idem-check-1"},
    )
    assert r1.status_code == 502
    assert calls == 1

    # 2. Same ID + DIFFERENT text while pending -> 409 IDEMPOTENCY_PAYLOAD_MISMATCH.
    mismatch_pending = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Cancel my order instead", "client_message_id": "idem-check-1"},
    )
    assert mismatch_pending.status_code == 409
    assert mismatch_pending.json()["error"]["code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"
    assert calls == 1
    msgs = conv_service.get_message_history("conv-1")
    assert len(msgs) == 1
    assert msgs[0].message_text == "Tomorrow afternoon please"

    # 3. Same ID + SAME text while pending -> retry succeeds on original message.
    retry_ok = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Tomorrow afternoon please", "client_message_id": "idem-check-1"},
    )
    assert retry_ok.status_code == 200
    assert calls == 2
    msgs_after = conv_service.get_message_history("conv-1")
    assert len(msgs_after) == 2
    assert msgs_after[0].message_id == msgs[0].message_id
    assert msgs_after[0].message_text == "Tomorrow afternoon please"

    # 4. Same ID + DIFFERENT text after completion -> 409 DUPLICATE_CLIENT_MESSAGE.
    mismatch_done = client.post(
        "/api/v1/conversations/conv-1/messages",
        json={"text": "Cancel my order instead", "client_message_id": "idem-check-1"},
    )
    assert mismatch_done.status_code == 409
    assert mismatch_done.json()["error"]["code"] == "DUPLICATE_CLIENT_MESSAGE"
    assert calls == 2
    assert conv_service.get_message_history("conv-1")[0].message_text == "Tomorrow afternoon please"
