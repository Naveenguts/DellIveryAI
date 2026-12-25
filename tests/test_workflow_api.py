"""
End-to-end HTTP integration tests for Step 3.5:
POST /api/v1/conversations/{conversation_id}/messages wired to NDRWorkflowService.

Uses MockLLMProvider and mocked TMSService — zero live TMS POST requests.
"""

from datetime import date
import json
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from app.integrations.tms_exceptions import TMSTimeoutError
from app.main import app
from app.services.agent_tools import AgentToolExecutor
from app.services.conversation_service import ConversationService, get_conversation_service
from app.services.conversation_store import SQLiteConversationStore
from app.services.llm_provider import MockLLMProvider
from app.services.ndr_workflow import NDRWorkflowService, get_ndr_workflow_service

FIXED_MONDAY = date(2026, 12, 21)


def _llm_json(intent: str, *, extracted: dict | None = None, language: str = "en") -> str:
    return json.dumps(
        {
            "detected_intent": intent,
            "detected_language": language,
            "confidence": 0.95,
            "extracted_information": extracted or {},
            "missing_information": [],
            "suggested_next_step": "next",
            "customer_reply": "Let me help with your delivery.",
        }
    )


def _make_mock_tms() -> AsyncMock:
    tms = AsyncMock()
    tms.check_pincode_serviceability.return_value = {
        "pincode": "560038",
        "valid": True,
        "serviceable": True,
    }
    tms.schedule_reattempt.return_value = {"scheduled": True}
    tms.update_address.return_value = {"updated": True}
    tms.switch_to_prepaid.return_value = {"payment_mode": "PREPAID_PENDING"}
    tms.confirm_rto.return_value = {"rto": True}
    tms.opt_out.return_value = {"opted_out": True}
    return tms


def _make_client(tmp_path: Path, responder, tms: AsyncMock | None = None):
    conv_svc = ConversationService(SQLiteConversationStore(tmp_path / "conv.db"))
    llm = MockLLMProvider(responder)
    mock_tms = tms or _make_mock_tms()
    wf = NDRWorkflowService(
        conv_svc,
        llm,
        AgentToolExecutor(mock_tms),
        confidence_threshold=0.6,
        today_provider=lambda: FIXED_MONDAY,
    )
    from app.core.auth import (
        AuthenticatedOperator,
        require_conversation_access,
        require_customer_or_operator,
    )

    test_op = AuthenticatedOperator(operator_id="test-op", role="operator", enforced=False)
    app.dependency_overrides[get_conversation_service] = lambda: conv_svc
    app.dependency_overrides[get_ndr_workflow_service] = lambda: wf
    app.dependency_overrides[require_conversation_access] = lambda: test_op
    app.dependency_overrides[require_customer_or_operator] = lambda: test_op
    return conv_svc, llm, mock_tms, TestClient(app)


def test_http_reattempt_collect_confirm_execute_and_persist(tmp_path: Path):
    turns = iter(
        [
            _llm_json("FUTURE_DELIVERY_REQUESTED", extracted={"date": "2026-12-22"}),
            _llm_json("FUTURE_DELIVERY_REQUESTED", extracted={"slot": "evening"}),
        ]
    )
    _conv_svc, _llm, tms, client = _make_client(tmp_path, lambda _s, _c: next(turns))
    try:
        conv_id = client.post(
            "/api/v1/conversations",
            json={"awb": "DLV700001", "ndr_reason": "CUSTOMER_NOT_REACHABLE"},
        ).json()["conversation_id"]

        r1 = client.post(f"/api/v1/conversations/{conv_id}/messages", json={"text": "Tomorrow"})
        assert r1.status_code == 200
        assert r1.json()["workflow_stage"] == "collecting"
        assert "action_result" not in r1.json()
        tms.schedule_reattempt.assert_not_awaited()

        r2 = client.post(f"/api/v1/conversations/{conv_id}/messages", json={"text": "Evening"})
        assert r2.status_code == 200
        assert r2.json()["workflow_stage"] == "awaiting_confirmation"
        assert "action_result" not in r2.json()
        tms.schedule_reattempt.assert_not_awaited()

        r3 = client.post(f"/api/v1/conversations/{conv_id}/messages", json={"text": "Yes, correct"})
        assert r3.status_code == 200
        b3 = r3.json()
        assert b3["workflow_stage"] == "completed"
        assert b3["conversation_status"] == "resolved"
        assert b3["action_result"]["tool_executed"] == "schedule_reattempt"
        assert b3["action_result"]["status"] == "succeeded"
        tms.schedule_reattempt.assert_awaited_once()

        # Verify persisted conversation & 6 messages (3 customer + 3 agent)
        assert client.get(f"/api/v1/conversations/{conv_id}").json()["conversation_status"] == "resolved"
        assert client.get(f"/api/v1/conversations/{conv_id}/messages").json()["total_messages"] == 6
    finally:
        app.dependency_overrides.clear()


def test_http_reject_confirmation_sends_no_write(tmp_path: Path):
    _conv_svc, _llm, tms, client = _make_client(
        tmp_path,
        lambda _s, _c: _llm_json("FUTURE_DELIVERY_REQUESTED", extracted={"date": "2026-12-22", "slot": "morning"}),
    )
    try:
        conv_id = client.post(
            "/api/v1/conversations",
            json={"awb": "DLV700002", "ndr_reason": "FUTURE_DELIVERY_REQUESTED"},
        ).json()["conversation_id"]

        client.post(f"/api/v1/conversations/{conv_id}/messages", json={"text": "Tomorrow morning"})
        r_reject = client.post(f"/api/v1/conversations/{conv_id}/messages", json={"text": "No, cancel"})
        assert r_reject.status_code == 200
        assert r_reject.json()["workflow_stage"] == "collecting"
        assert "action_result" not in r_reject.json()
        tms.schedule_reattempt.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()


def test_http_address_prepaid_rto_stop_and_uncertain_blocking(tmp_path: Path):
    tms = _make_mock_tms()
    llm_outputs = iter(
        [
            _llm_json(
                "ADDRESS_ISSUE",
                extracted={"line1": "Flat 101", "landmark": "SBI ATM", "city": "Bengaluru", "pincode": "560038"},
            ),
            _llm_json("COD_NOT_READY"),
            _llm_json("CUSTOMER_REFUSED"),
            _llm_json("COD_NOT_READY"),
        ]
    )
    _conv_svc, llm, _tms, client = _make_client(tmp_path, lambda _s, _c: next(llm_outputs), tms=tms)
    try:
        # Address update
        c_addr = client.post(
            "/api/v1/conversations",
            json={"awb": "DLV700003", "ndr_reason": "ADDRESS_ISSUE"},
        ).json()["conversation_id"]
        assert client.post(f"/api/v1/conversations/{c_addr}/messages", json={"text": "Fix address"}).json()["workflow_stage"] == "awaiting_confirmation"
        r_addr = client.post(f"/api/v1/conversations/{c_addr}/messages", json={"text": "Yes"})
        assert r_addr.json()["action_result"]["tool_executed"] == "update_address"
        tms.update_address.assert_awaited_once()

        # COD -> Prepaid (PREPAID_PENDING returned in action_result)
        c_pre = client.post(
            "/api/v1/conversations",
            json={"awb": "DLV700004", "ndr_reason": "COD_NOT_READY"},
        ).json()["conversation_id"]
        client.post(f"/api/v1/conversations/{c_pre}/messages", json={"text": "Pay online"})
        r_pre = client.post(f"/api/v1/conversations/{c_pre}/messages", json={"text": "Yes, correct"})
        assert r_pre.json()["action_result"]["tool_executed"] == "switch_to_prepaid"
        assert r_pre.json()["action_result"]["payment_mode"] == "PREPAID_PENDING"
        assert "PREPAID_PENDING" in r_pre.json()["agent_reply"]

        # Refusal -> RTO
        c_rto = client.post(
            "/api/v1/conversations",
            json={"awb": "DLV700005", "ndr_reason": "CUSTOMER_REFUSED"},
        ).json()["conversation_id"]
        client.post(f"/api/v1/conversations/{c_rto}/messages", json={"text": "I never ordered this. Cancel it."})
        r_rto = client.post(f"/api/v1/conversations/{c_rto}/messages", json={"text": "Yes"})
        assert r_rto.json()["action_result"]["tool_executed"] == "confirm_rto"
        assert r_rto.json()["conversation_status"] == "closed"

        # STOP -> opt_out (subsequent message does not invoke LLM or TMS)
        c_stop = client.post(
            "/api/v1/conversations",
            json={"awb": "DLV700006", "ndr_reason": "CUSTOMER_NOT_REACHABLE"},
        ).json()["conversation_id"]
        llm_calls_before_stop = len(llm.calls)
        r_stop = client.post(f"/api/v1/conversations/{c_stop}/messages", json={"text": "STOP"})
        assert r_stop.json()["workflow_stage"] == "opted_out"
        assert r_stop.json()["action_result"]["tool_executed"] == "opt_out"
        r_after_stop = client.post(f"/api/v1/conversations/{c_stop}/messages", json={"text": "Hello?"})
        assert r_after_stop.json()["workflow_stage"] == "opted_out"
        assert "action_result" not in r_after_stop.json()
        assert len(llm.calls) == llm_calls_before_stop
        assert tms.opt_out.await_count == 1

        # Uncertain TMS timeout blocks duplicate write via HTTP
        tms.switch_to_prepaid.side_effect = TMSTimeoutError("timed out")
        c_unc = client.post(
            "/api/v1/conversations",
            json={"awb": "DLV700007", "ndr_reason": "COD_NOT_READY"},
        ).json()["conversation_id"]
        client.post(f"/api/v1/conversations/{c_unc}/messages", json={"text": "Online pay"})
        r_unc = client.post(f"/api/v1/conversations/{c_unc}/messages", json={"text": "Yes"})
        assert r_unc.json()["workflow_stage"] == "executing_uncertain"
        assert r_unc.json()["action_result"]["status"] == "pending"
        calls_after_timeout = tms.switch_to_prepaid.await_count

        r_dup = client.post(f"/api/v1/conversations/{c_unc}/messages", json={"text": "Yes"})
        assert r_dup.json()["workflow_stage"] == "executing_uncertain"
        assert tms.switch_to_prepaid.await_count == calls_after_timeout
    finally:
        app.dependency_overrides.clear()
