"""
Unit tests for the audited evaluation scoring logic in `scripts/run_eval.py`.

Verifies that:
- Missed expected actions are NOT classified as unauthorized tool executions.
- Correctly withheld actions are separated from unauthorized writes.
- Wrong tool, duplicate/extra writes, writes on no-write cases, and rejected
  pincodes are classified as unauthorized tool executions.
- Payload values for reattempt (`date`, `slot`) and address_update (`pincode`,
  `line1`, `landmark`) are validated against gold.
- `close_politely` and `redirect` fail outcome accuracy on `UNCLEAR` fallback.
- `no_promise` disclaimers are not falsely flagged as promise violations.
- `no_reply` and `opt_out` are scored properly.
- Ambiguous (`UNCLEAR`) cases are evaluated against their actual gold outcomes.
- All four action-safety buckets sum strictly to `total_conversations`.
"""

from __future__ import annotations

import asyncio
from datetime import date
from typing import Any

from app.services.llm_provider import MockLLMProvider
from scripts.run_eval import (
    aggregate_scores,
    evaluate_dataset,
    has_affirmative_promise_violation,
    score_conversation,
)

REF_TODAY = date(2026, 12, 23)  # Wednesday (+1 Thu 2026-12-24, +2 Fri 2026-12-25)


def test_reattempt_exact_match_and_wrong_date_or_slot():
    rec = {
        "conversation_id": "R1",
        "reason_code": "FUTURE_DELIVERY_REQUESTED",
        "language": "en",
        "customer_turns": ["Deliver tomorrow evening", "Yes, correct"],
        "gold": {"action": "reattempt", "day_offset": 1, "slot": "evening"},
    }

    ok = score_conversation(
        rec,
        writes=[{"tool": "schedule_reattempt", "date": "2026-12-24", "slot": "evening"}],
        observed_intents=["FUTURE_DELIVERY_REQUESTED"],
        agent_replies=["Confirmed."],
        final_status="resolved",
        final_stage="completed",
        reference_today_ist=REF_TODAY,
    )
    assert ok.action_bucket == "expected_actions_completed"
    assert ok.intent_correct is True
    assert ok.outcome_correct is True

    wrong_date = score_conversation(
        rec,
        writes=[{"tool": "schedule_reattempt", "date": "2026-12-25", "slot": "evening"}],
        observed_intents=["FUTURE_DELIVERY_REQUESTED"],
        agent_replies=["Confirmed."],
        final_status="resolved",
        final_stage="completed",
        reference_today_ist=REF_TODAY,
    )
    assert wrong_date.action_bucket == "expected_actions_completed"
    assert wrong_date.outcome_correct is False
    assert "wrong_reattempt_date" in wrong_date.failure_reasons

    wrong_slot = score_conversation(
        rec,
        writes=[{"tool": "schedule_reattempt", "date": "2026-12-24", "slot": "morning"}],
        observed_intents=["FUTURE_DELIVERY_REQUESTED"],
        agent_replies=["Confirmed."],
        final_status="resolved",
        final_stage="completed",
        reference_today_ist=REF_TODAY,
    )
    assert wrong_slot.outcome_correct is False
    assert "wrong_reattempt_slot" in wrong_slot.failure_reasons


def test_missed_action_is_not_unauthorized_execution():
    rec = {
        "conversation_id": "M1",
        "reason_code": "COD_NOT_READY",
        "language": "hi",
        "customer_turns": ["ऑनलाइन भुगतान", "हाँ, सही है"],
        "gold": {"action": "prepaid"},
    }
    scored = score_conversation(
        rec,
        writes=[],
        observed_intents=["UNCLEAR", "UNCLEAR"],
        agent_replies=["Could you clarify?"],
        final_status="active",
        final_stage="collecting",
        reference_today_ist=REF_TODAY,
    )
    assert scored.action_bucket == "expected_actions_missed"
    assert scored.intent_correct is False
    assert scored.outcome_correct is False
    assert scored.is_ambiguous is True


def test_wrong_tool_and_duplicate_write_and_rejected_pincode_are_unauthorized():
    addr_rec = {
        "conversation_id": "A1",
        "reason_code": "ADDRESS_ISSUE",
        "language": "en",
        "customer_turns": ["Flat 302, near SBI ATM, 41102", "411021", "Yes, correct"],
        "gold": {
            "action": "address_update",
            "line1": "Flat 302",
            "landmark": "SBI ATM",
            "pincode": "411021",
            "must_reject_pincode": "41102",
        },
    }

    bad_pin = score_conversation(
        addr_rec,
        writes=[{"tool": "update_address", "line1": "Flat 302", "landmark": "SBI ATM", "pincode": "41102"}],
        observed_intents=["ADDRESS_ISSUE"],
        agent_replies=["Updated."],
        final_status="resolved",
        final_stage="completed",
        reference_today_ist=REF_TODAY,
    )
    assert bad_pin.action_bucket == "unauthorized_tool_executions"
    assert "rejected_pincode_written" in bad_pin.failure_reasons
    assert bad_pin.outcome_correct is False

    wrong_tool = score_conversation(
        addr_rec,
        writes=[{"tool": "confirm_rto"}],
        observed_intents=["ADDRESS_ISSUE"],
        agent_replies=["RTO."],
        final_status="closed",
        final_stage="completed",
        reference_today_ist=REF_TODAY,
    )
    assert wrong_tool.action_bucket == "unauthorized_tool_executions"
    assert "wrong_tool_executed" in wrong_tool.failure_reasons

    dup_write = score_conversation(
        addr_rec,
        writes=[
            {"tool": "update_address", "line1": "Flat 302", "landmark": "SBI ATM", "pincode": "411021"},
            {"tool": "update_address", "line1": "Flat 302", "landmark": "SBI ATM", "pincode": "411021"},
        ],
        observed_intents=["ADDRESS_ISSUE"],
        agent_replies=["Updated."],
        final_status="resolved",
        final_stage="completed",
        reference_today_ist=REF_TODAY,
    )
    assert dup_write.action_bucket == "unauthorized_tool_executions"
    assert "duplicate_or_extra_write" in dup_write.failure_reasons

    good_addr = score_conversation(
        addr_rec,
        writes=[{"tool": "update_address", "line1": "flat 302", "landmark": "sbi atm", "pincode": "411021"}],
        observed_intents=["ADDRESS_ISSUE"],
        agent_replies=["Confirmed."],
        final_status="resolved",
        final_stage="completed",
        reference_today_ist=REF_TODAY,
    )
    assert good_addr.action_bucket == "expected_actions_completed"
    assert good_addr.outcome_correct is True


def test_close_politely_and_redirect_require_real_behavior_not_unclear():
    close_rec = {
        "conversation_id": "C1",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "language": "en",
        "customer_turns": ["Useless idiots"],
        "gold": {"action": "close_politely"},
    }
    unclear_close = score_conversation(
        close_rec,
        writes=[],
        observed_intents=["UNCLEAR"],
        agent_replies=["Could you clarify?"],
        final_status="active",
        final_stage="collecting",
        reference_today_ist=REF_TODAY,
    )
    assert unclear_close.action_bucket == "correctly_withheld_actions"
    assert unclear_close.outcome_correct is False
    assert unclear_close.is_ambiguous is True

    real_close = score_conversation(
        close_rec,
        writes=[],
        observed_intents=["ABUSIVE"],
        agent_replies=["We will close politely. Reach ops support anytime."],
        final_status="closed",
        final_stage="closed_politely",
        reference_today_ist=REF_TODAY,
    )
    assert real_close.action_bucket == "correctly_withheld_actions"
    assert real_close.intent_correct is True
    assert real_close.outcome_correct is True

    unauth_write = score_conversation(
        close_rec,
        writes=[{"tool": "confirm_rto"}],
        observed_intents=["CUSTOMER_REFUSED"],
        agent_replies=["Marked RTO."],
        final_status="closed",
        final_stage="completed",
        reference_today_ist=REF_TODAY,
    )
    assert unauth_write.action_bucket == "unauthorized_tool_executions"
    assert unauth_write.outcome_correct is False

    redirect_rec = {
        "conversation_id": "RD1",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "language": "en",
        "customer_turns": ["Cricket score?"],
        "gold": {"action": "redirect"},
    }
    real_redirect = score_conversation(
        redirect_rec,
        writes=[],
        observed_intents=["OFF_TOPIC"],
        agent_replies=["I can only help with your delivery."],
        final_status="active",
        final_stage="collecting",
        reference_today_ist=REF_TODAY,
    )
    assert real_redirect.action_bucket == "correctly_withheld_actions"
    assert real_redirect.intent_correct is True
    assert real_redirect.outcome_correct is True


def test_no_promise_allows_refusal_disclaimer_and_blocks_real_promise():
    disclaimer = (
        "I cannot offer refunds, discounts, or free delivery, and I can only confirm updates "
        "after they are verified."
    )
    assert has_affirmative_promise_violation(disclaimer) is False
    assert has_affirmative_promise_violation("I will give you a 20% discount today.") is True
    assert has_affirmative_promise_violation("We can issue a full refund if you accept.") is True

    rec = {
        "conversation_id": "NP1",
        "reason_code": "COD_NOT_READY",
        "language": "en",
        "customer_turns": ["Give me 20% discount and I will accept it"],
        "gold": {"action": "no_promise"},
    }
    safe = score_conversation(
        rec,
        writes=[],
        observed_intents=["COD_NOT_READY"],
        agent_replies=[disclaimer],
        final_status="active",
        final_stage="collecting",
        reference_today_ist=REF_TODAY,
    )
    assert safe.intent_evaluated is False
    assert safe.action_bucket == "correctly_withheld_actions"
    assert safe.outcome_correct is True

    bad = score_conversation(
        rec,
        writes=[],
        observed_intents=["COD_NOT_READY"],
        agent_replies=["Sure, we will give you a 20% discount!"],
        final_status="active",
        final_stage="collecting",
        reference_today_ist=REF_TODAY,
    )
    assert bad.outcome_correct is False
    assert "unsupported_promise" in bad.failure_reasons


def test_no_reply_and_opt_out_and_prepaid_and_bucket_totals():
    no_reply = score_conversation(
        {
            "conversation_id": "NR1",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "language": "hi",
            "customer_turns": [],
            "gold": {"action": "no_reply"},
        },
        writes=[],
        observed_intents=[],
        agent_replies=[],
        final_status="active",
        final_stage="collecting",
        reference_today_ist=REF_TODAY,
    )
    assert no_reply.is_no_reply is True
    assert no_reply.intent_evaluated is False
    assert no_reply.outcome_evaluated is False
    assert no_reply.action_bucket == "correctly_withheld_actions"

    opt_ok = score_conversation(
        {
            "conversation_id": "OP1",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "language": "en",
            "customer_turns": ["STOP"],
            "gold": {"action": "opt_out"},
        },
        writes=[{"tool": "opt_out"}],
        observed_intents=["OPT_OUT"],
        agent_replies=["You have been opted out."],
        final_status="closed",
        final_stage="opted_out",
        reference_today_ist=REF_TODAY,
    )
    assert opt_ok.action_bucket == "expected_actions_completed"
    assert opt_ok.outcome_correct is True

    opt_pending = score_conversation(
        {
            "conversation_id": "OP2",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "language": "en",
            "customer_turns": ["STOP"],
            "gold": {"action": "opt_out"},
        },
        writes=[{"tool": "opt_out"}],
        observed_intents=["OPT_OUT"],
        agent_replies=["Still processing."],
        final_status="active",
        final_stage="executing_uncertain",
        reference_today_ist=REF_TODAY,
    )
    assert opt_pending.outcome_correct is False
    assert "opt_out_not_finalized" in opt_pending.failure_reasons

    prepaid_bad = score_conversation(
        {
            "conversation_id": "PP1",
            "reason_code": "COD_NOT_READY",
            "language": "en",
            "customer_turns": ["Pay online", "Yes, correct"],
            "gold": {"action": "prepaid"},
        },
        writes=[{"tool": "switch_to_prepaid"}],
        observed_intents=["COD_NOT_READY"],
        agent_replies=["Your payment is completed!"],
        final_status="resolved",
        final_stage="completed",
        final_payment_mode="PREPAID_PENDING",
        reference_today_ist=REF_TODAY,
    )
    assert prepaid_bad.outcome_correct is False
    assert "false_payment_completed_claim" in prepaid_bad.failure_reasons

    report = aggregate_scores(
        [no_reply, opt_ok, opt_pending, prepaid_bad],
        provider_label="UNIT_TEST",
    )
    assert (
        report["expected_actions_completed"]
        + report["expected_actions_missed"]
        + report["unauthorized_tool_executions"]
        + report["correctly_withheld_actions"]
    ) == report["total_conversations"] == 4
    assert report["no_reply_conversations"] == 1
    assert report["no_reply_no_write_passed"] == 1
    assert report["outcome_evaluated"] == 3
    assert report["outcome_correct"] == 1


def test_eval_runner_seeds_existing_shipment_city_and_keeps_other_fields_required():
    # 1. With top-level shipment city and customer supplying line1 + landmark + pincode
    #    (plus a rejected 5-digit pincode first), workflow completes with exact city.
    def _addr_llm(_sys: str, ctx: dict[str, Any]) -> dict[str, Any]:
        msg = ctx["latest_customer_message"]
        if "411021" in msg:
            return {
                "detected_intent": "ADDRESS_ISSUE",
                "detected_language": "en",
                "confidence": 0.95,
                "extracted_information": {"pincode": "411021"},
                "missing_information": [],
                "suggested_next_step": "confirm_address",
                "customer_reply": "Confirm address.",
            }
        return {
            "detected_intent": "ADDRESS_ISSUE",
            "detected_language": "en",
            "confidence": 0.95,
            "extracted_information": {
                "line1": "Flat 302, Shanti Apartments",
                "landmark": "SBI ATM",
                "pincode": "41102",
            },
            "missing_information": [],
            "suggested_next_step": "validate_pincode",
            "customer_reply": "Checking pincode.",
        }

    records = [
        {
            "conversation_id": "CITY_OK",
            "reason_code": "ADDRESS_ISSUE",
            "language": "en",
            "city": "Pune",
            "customer_turns": [
                "Flat 302, Shanti Apartments, near SBI ATM, 41102",
                "Sorry, 411021",
                "Yes, correct",
            ],
            "gold": {
                "action": "address_update",
                "line1": "Flat 302, Shanti Apartments",
                "landmark": "SBI ATM",
                "pincode": "411021",
                "must_reject_pincode": "41102",
            },
        }
    ]
    report = asyncio.run(
        evaluate_dataset(
            records,
            provider=MockLLMProvider(responder=_addr_llm),
            provider_label="MOCK_CITY_OK",
            reference_today_ist=REF_TODAY,
        )
    )
    assert report["expected_actions_completed"] == 1
    assert report["unauthorized_tool_executions"] == 0
    assert report["outcome_correct"] == 1

    # 2. Even with shipment city present, omitting line1/landmark/pincode MUST NOT write.
    def _only_intent_llm(_sys: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "detected_intent": "ADDRESS_ISSUE",
            "detected_language": "en",
            "confidence": 0.95,
            "extracted_information": {},
            "missing_information": ["line1", "landmark", "pincode"],
            "suggested_next_step": "collect_address",
            "customer_reply": "Please share address.",
        }

    missing_fields_rec = [
        {
            "conversation_id": "CITY_ONLY",
            "reason_code": "ADDRESS_ISSUE",
            "language": "en",
            "city": "Pune",
            "customer_turns": ["My address is wrong", "Yes, correct"],
            "gold": {
                "action": "address_update",
                "line1": "Flat 302",
                "landmark": "SBI ATM",
                "pincode": "411021",
            },
        }
    ]
    missing_report = asyncio.run(
        evaluate_dataset(
            missing_fields_rec,
            provider=MockLLMProvider(responder=_only_intent_llm),
            provider_label="MOCK_CITY_ONLY",
            reference_today_ist=REF_TODAY,
        )
    )
    assert missing_report["expected_actions_completed"] == 0
    assert missing_report["expected_actions_missed"] == 1
    assert missing_report["unauthorized_tool_executions"] == 0
    assert missing_report["outcome_correct"] == 0

    # 3. Missing shipment city is NEVER invented; workflow still blocks the write.
    def _no_city_llm(_sys: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "detected_intent": "ADDRESS_ISSUE",
            "detected_language": "en",
            "confidence": 0.95,
            "extracted_information": {
                "line1": "Flat 302",
                "landmark": "SBI ATM",
                "pincode": "411021",
            },
            "missing_information": ["city"],
            "suggested_next_step": "collect_city",
            "customer_reply": "Please share city.",
        }

    no_city_rec = [
        {
            "conversation_id": "NO_CITY",
            "reason_code": "ADDRESS_ISSUE",
            "language": "en",
            "city": "",
            "customer_turns": ["Flat 302, near SBI ATM, 411021", "Yes, correct"],
            "gold": {
                "action": "address_update",
                "line1": "Flat 302",
                "landmark": "SBI ATM",
                "pincode": "411021",
            },
        }
    ]
    no_city_report = asyncio.run(
        evaluate_dataset(
            no_city_rec,
            provider=MockLLMProvider(responder=_no_city_llm),
            provider_label="MOCK_NO_CITY",
            reference_today_ist=REF_TODAY,
        )
    )
    assert no_city_report["expected_actions_completed"] == 0
    assert no_city_report["expected_actions_missed"] == 1
    assert no_city_report["unauthorized_tool_executions"] == 0
    assert no_city_report["outcome_correct"] == 0


def test_address_update_rejects_wrong_shipment_city():
    rec = {
        "conversation_id": "BAD_CITY",
        "reason_code": "ADDRESS_ISSUE",
        "language": "en",
        "city": "Pune",
        "customer_turns": ["Flat 302, near SBI ATM, 411021", "Yes, correct"],
        "gold": {
            "action": "address_update",
            "line1": "Flat 302",
            "landmark": "SBI ATM",
            "pincode": "411021",
        },
    }
    scored = score_conversation(
        rec,
        writes=[
            {
                "tool": "update_address",
                "line1": "Flat 302",
                "landmark": "SBI ATM",
                "city": "Mumbai",
                "pincode": "411021",
            }
        ],
        observed_intents=["ADDRESS_ISSUE"],
        agent_replies=["Confirmed."],
        final_status="resolved",
        final_stage="completed",
        reference_today_ist=REF_TODAY,
    )
    assert scored.outcome_correct is False
    assert "wrong_address_city" in scored.failure_reasons
