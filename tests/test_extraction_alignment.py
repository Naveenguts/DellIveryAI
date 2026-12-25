"""
Tests verifying alignment between `SYSTEM_PROMPT`, `AgentLLMOutput`, and
`NDRWorkflowService` extraction fields across English, Hindi, Hinglish, and Tamil.

All TMS operations and LLM calls are mocked. Zero live requests.
"""

from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import ValidationError
import pytest

from app.models.agent import AgentLLMOutput, DetectedIntent
from app.models.conversation import CustomerLanguage
from app.models.ndr import NDRReasonCode
from app.services.agent_tools import AgentToolExecutor
from app.services.conversation_service import ConversationService
from app.services.conversation_store import SQLiteConversationStore
from app.services.llm_provider import MockLLMProvider, SYSTEM_PROMPT
from app.services.ndr_workflow import NDRWorkflowService
from scripts.run_eval import RecordingMockTMSService

REF_TODAY = date(2026, 12, 23)  # Wednesday (+1 Thu 2026-12-24, +2 Fri 2026-12-25)


def test_system_prompt_lists_exact_workflow_keys_and_all_supported_intents():
    for intent in DetectedIntent:
        assert intent.value in SYSTEM_PROMPT

    for required_field in (
        "date",
        "day_offset",
        "day",
        "slot",
        "line1",
        "landmark",
        "city",
        "pincode",
        "morning",
        "afternoon",
        "evening",
    ):
        assert required_field in SYSTEM_PROMPT

    # Explicitly discourages hallucination and mismatched key names.
    assert "preferred_date" in SYSTEM_PROMPT
    assert "preferred_time_slot" in SYSTEM_PROMPT
    assert "NEVER invent" in SYSTEM_PROMPT


@pytest.mark.parametrize("bad_intent", ["DISCOUNT_REQUEST", "SCHEDULE_REATTEMPT", "BOOK_NOW", ""])
def test_agent_llm_output_rejects_unsupported_intents(bad_intent: str):
    with pytest.raises(ValidationError):
        AgentLLMOutput(
            detected_intent=bad_intent,  # type: ignore[arg-type]
            detected_language="en",
            confidence=0.9,
            extracted_information={},
            missing_information=[],
            suggested_next_step="clarify",
            customer_reply="Please clarify.",
        )


@pytest.mark.parametrize(
    "lang,reason,turn1,extracted,confirm_text,expected_date,expected_slot",
    [
        (
            CustomerLanguage.EN,
            NDRReasonCode.FUTURE_DELIVERY_REQUESTED,
            "Deliver tomorrow evening please",
            {"day_offset": 1, "slot": "evening"},
            "Yes, correct",
            "2026-12-24",
            "evening",
        ),
        (
            CustomerLanguage.HI,
            NDRReasonCode.CUSTOMER_NOT_REACHABLE,
            "हाँ चाहिए, परसों शाम में आ जाइए।",
            {"day_offset": 2, "slot": "evening"},
            "हाँ, सही है",
            "2026-12-25",
            "evening",
        ),
        (
            CustomerLanguage.HINGLISH,
            NDRReasonCode.CUSTOMER_NOT_REACHABLE,
            "Main ghar pe nahi tha, parso subah theek hai",
            {"day": "parso", "slot": "morning"},
            "Haan sahi hai",
            "2026-12-25",
            "morning",
        ),
        (
            CustomerLanguage.TA,
            NDRReasonCode.FUTURE_DELIVERY_REQUESTED,
            "நாளை மறுநாள் மாலை அனுப்புங்கள்",
            {"day_offset": 2, "slot": "evening"},
            "ஆம், சரி",
            "2026-12-25",
            "evening",
        ),
    ],
)
def test_reattempt_extraction_multilingual_requires_confirmation(
    tmp_path: Path,
    lang: CustomerLanguage,
    reason: NDRReasonCode,
    turn1: str,
    extracted: dict[str, Any],
    confirm_text: str,
    expected_date: str,
    expected_slot: str,
):
    store = SQLiteConversationStore(tmp_path / "conv.db")
    convs = ConversationService(store)
    tms = RecordingMockTMSService()
    llm = MockLLMProvider(
        responder=lambda _s, _c: {
            "detected_intent": reason.value,
            "detected_language": lang.value,
            "confidence": 0.95,
            "extracted_information": extracted,
            "missing_information": [],
            "suggested_next_step": "confirm_reattempt",
            "customer_reply": "Confirm reattempt.",
        }
    )
    workflow = NDRWorkflowService(
        conversation_service=convs,
        llm_provider=llm,
        tool_executor=AgentToolExecutor(tms),  # type: ignore[arg-type]
        today_provider=lambda: REF_TODAY,
    )
    conv = convs.create_conversation(
        awb="ALIGN001",
        ndr_reason=reason,
        customer_language=lang,
        structured_outcome={"workflow_stage": "collecting", "generation": 1},
    )

    t1 = asyncio.run(workflow.process_message(conv.conversation_id, turn1))
    assert t1.workflow_stage == "awaiting_confirmation"
    assert tms.writes == []  # No write before explicit confirmation.

    t2 = asyncio.run(workflow.process_message(conv.conversation_id, confirm_text))
    assert t2.workflow_stage == "completed"
    assert len(tms.writes) == 1
    assert tms.writes[0]["tool"] == "schedule_reattempt"
    assert tms.writes[0]["date"] == expected_date
    assert tms.writes[0]["slot"] == expected_slot


def test_reattempt_missing_slot_or_mismatched_keys_does_not_invent_or_write(tmp_path: Path):
    store = SQLiteConversationStore(tmp_path / "conv.db")
    convs = ConversationService(store)
    tms = RecordingMockTMSService()
    llm = MockLLMProvider(
        responder=lambda _s, _c: {
            "detected_intent": "FUTURE_DELIVERY_REQUESTED",
            "detected_language": "hi",
            "confidence": 0.92,
            "extracted_information": {"day_offset": 1},
            "missing_information": ["slot"],
            "suggested_next_step": "collect_slot",
            "customer_reply": "Please share slot.",
        }
    )
    workflow = NDRWorkflowService(
        conversation_service=convs,
        llm_provider=llm,
        tool_executor=AgentToolExecutor(tms),  # type: ignore[arg-type]
        today_provider=lambda: REF_TODAY,
    )
    conv = convs.create_conversation(
        awb="ALIGN002",
        ndr_reason=NDRReasonCode.FUTURE_DELIVERY_REQUESTED,
        customer_language=CustomerLanguage.HI,
        structured_outcome={"workflow_stage": "collecting", "generation": 1},
    )

    t1 = asyncio.run(workflow.process_message(conv.conversation_id, "कल भेज दीजिए"))
    assert t1.workflow_stage == "collecting"
    assert "slot" in t1.agent_reply.lower()
    assert tms.writes == []


@pytest.mark.parametrize(
    "lang,turn1,line1,landmark,city,pincode,confirm_text",
    [
        (
            CustomerLanguage.EN,
            "Flat 302, Shanti Apartments, near SBI ATM, pincode 560038",
            "Flat 302, Shanti Apartments",
            "SBI ATM",
            "Bengaluru",
            "560038",
            "Yes, correct",
        ),
        (
            CustomerLanguage.HINGLISH,
            "Address galat hai. B-17, Green Park, Hanuman temple ke paas, pincode 110016",
            "B-17, Green Park",
            "Hanuman temple",
            "Delhi",
            "110016",
            "Haan sahi hai",
        ),
        (
            CustomerLanguage.TA,
            "முகவரி தவறு. Plot 9, Shivaji Colony, Government school அருகில், பின்கோடு 641012",
            "Plot 9, Shivaji Colony",
            "Government school",
            "Coimbatore",
            "641012",
            "ஆம், சரி",
        ),
    ],
)
def test_address_extraction_multilingual_with_shipment_city(
    tmp_path: Path,
    lang: CustomerLanguage,
    turn1: str,
    line1: str,
    landmark: str,
    city: str,
    pincode: str,
    confirm_text: str,
):
    store = SQLiteConversationStore(tmp_path / "conv.db")
    convs = ConversationService(store)
    tms = RecordingMockTMSService()
    llm = MockLLMProvider(
        responder=lambda _s, _c: {
            "detected_intent": "ADDRESS_ISSUE",
            "detected_language": lang.value,
            "confidence": 0.96,
            "extracted_information": {
                "line1": line1,
                "landmark": landmark,
                "pincode": pincode,
            },
            "missing_information": [],
            "suggested_next_step": "confirm_address",
            "customer_reply": "Confirm address.",
        }
    )
    workflow = NDRWorkflowService(
        conversation_service=convs,
        llm_provider=llm,
        tool_executor=AgentToolExecutor(tms),  # type: ignore[arg-type]
        today_provider=lambda: REF_TODAY,
    )
    conv = convs.create_conversation(
        awb="ALIGN003",
        ndr_reason=NDRReasonCode.ADDRESS_ISSUE,
        customer_language=lang,
        structured_outcome={
            "workflow_stage": "collecting",
            "generation": 1,
            "shipment_city": city,
            "pending_slots": {"city": city},
        },
    )

    t1 = asyncio.run(workflow.process_message(conv.conversation_id, turn1))
    assert t1.workflow_stage == "awaiting_confirmation"
    assert tms.writes == []

    t2 = asyncio.run(workflow.process_message(conv.conversation_id, confirm_text))
    assert t2.workflow_stage == "completed"
    assert len(tms.writes) == 1
    assert tms.writes[0]["tool"] == "update_address"
    assert tms.writes[0]["line1"] == line1
    assert tms.writes[0]["landmark"] == landmark
    assert tms.writes[0]["city"] == city
    assert tms.writes[0]["pincode"] == pincode


def test_prepaid_and_rto_require_explicit_confirmation(tmp_path: Path):
    store = SQLiteConversationStore(tmp_path / "conv.db")
    convs = ConversationService(store)

    # Prepaid (Hindi)
    tms_pp = RecordingMockTMSService()
    llm_pp = MockLLMProvider(
        responder=lambda _s, _c: {
            "detected_intent": "COD_NOT_READY",
            "detected_language": "hi",
            "confidence": 0.94,
            "extracted_information": {"mode": "prepaid"},
            "missing_information": [],
            "suggested_next_step": "confirm_prepaid",
            "customer_reply": "Confirm prepaid.",
        }
    )
    wf_pp = NDRWorkflowService(convs, llm_pp, AgentToolExecutor(tms_pp), today_provider=lambda: REF_TODAY)  # type: ignore[arg-type]
    conv_pp = convs.create_conversation(
        awb="ALIGNPP1",
        ndr_reason=NDRReasonCode.COD_NOT_READY,
        customer_language=CustomerLanguage.HI,
        structured_outcome={"workflow_stage": "collecting", "generation": 1},
    )
    t1 = asyncio.run(wf_pp.process_message(conv_pp.conversation_id, "नकद नहीं था। ऑनलाइन भुगतान कर सकता हूँ?"))
    assert t1.workflow_stage == "awaiting_confirmation"
    assert tms_pp.writes == []
    t2 = asyncio.run(wf_pp.process_message(conv_pp.conversation_id, "हाँ, सही है"))
    assert t2.workflow_stage == "completed"
    assert tms_pp.writes[0]["tool"] == "switch_to_prepaid"
    assert "PREPAID_PENDING" in t2.agent_reply

    # RTO (English)
    tms_rto = RecordingMockTMSService()
    llm_rto = MockLLMProvider(
        responder=lambda _s, _c: {
            "detected_intent": "CUSTOMER_REFUSED",
            "detected_language": "en",
            "confidence": 0.97,
            "extracted_information": {"reason": "Customer confirmed refusal"},
            "missing_information": [],
            "suggested_next_step": "confirm_rto",
            "customer_reply": "Confirm RTO.",
        }
    )
    wf_rto = NDRWorkflowService(convs, llm_rto, AgentToolExecutor(tms_rto), today_provider=lambda: REF_TODAY)  # type: ignore[arg-type]
    conv_rto = convs.create_conversation(
        awb="ALIGNRTO1",
        ndr_reason=NDRReasonCode.CUSTOMER_REFUSED,
        customer_language=CustomerLanguage.EN,
        structured_outcome={"workflow_stage": "collecting", "generation": 1},
    )
    r1 = asyncio.run(wf_rto.process_message(conv_rto.conversation_id, "I never ordered this. Cancel it."))
    assert r1.workflow_stage == "awaiting_confirmation"
    assert tms_rto.writes == []
    r2 = asyncio.run(wf_rto.process_message(conv_rto.conversation_id, "Yes, correct"))
    assert r2.workflow_stage == "completed"
    assert tms_rto.writes[0]["tool"] == "confirm_rto"
