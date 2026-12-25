"""
Unit tests for LLM retry telemetry aggregation inside `scripts/run_eval.py`.

All LLM and TMS calls are mocked. Zero live HTTP requests.
"""

from __future__ import annotations

import asyncio
from datetime import date
import json
from typing import Any

import httpx

from app.services.llm_provider import OpenAICompatibleLLMProvider
from scripts.run_eval import evaluate_dataset, summarize_llm_calls

REF_TODAY = date(2026, 12, 23)


def _ok_body(intent: str, lang: str, extracted: dict[str, Any]) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "detected_intent": intent,
                            "detected_language": lang,
                            "confidence": 0.98,
                            "extracted_information": extracted,
                            "missing_information": [],
                            "suggested_next_step": "proceed",
                            "customer_reply": "Please confirm.",
                        }
                    )
                }
            }
        ]
    }


def test_telemetry_successful_retry_exhausted_retry_opt_out_and_no_reply():
    # Clock advances predictably per call so avg/max latency are deterministic.
    now = 0.0
    call_idx = 0

    def _clock() -> float:
        return now

    async def _sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_idx, now
        call_idx += 1
        # Conversation 1 (CONV_RECOVER): 503 (1.0s) -> backoff 0.5s -> 200 (0.5s) => 2.0s (2000ms)
        if call_idx == 1:
            now += 1.0
            return httpx.Response(503)
        if call_idx == 2:
            now += 0.5
            return httpx.Response(
                200,
                json=_ok_body("FUTURE_DELIVERY_REQUESTED", "ta", {"day_offset": 2, "slot": "evening"}),
            )
        # Conversation 2 (CONV_EXHAUST): 3x 503 (1.0s each + 0.5s + 1.0s backoffs) => 4.5s (4500ms)
        now += 1.0
        return httpx.Response(503)

    provider = OpenAICompatibleLLMProvider(
        api_key="MOCK_SECRET_KEY",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        sleep=_sleep,
        clock=_clock,
        jitter=lambda _cap: 0.0,
        max_attempts=3,
        base_backoff_seconds=0.5,
        max_backoff_seconds=4.0,
        total_deadline_seconds=30.0,
    )

    records = [
        {
            "conversation_id": "CONV_RECOVER",
            "reason_code": "FUTURE_DELIVERY_REQUESTED",
            "language": "ta",
            "city": "Coimbatore",
            "customer_turns": ["நாளை மறுநாள் மாலை அனுப்புங்கள்", "ஆம், சரி"],
            "gold": {"action": "reattempt", "day_offset": 2, "slot": "evening"},
        },
        {
            "conversation_id": "CONV_EXHAUST",
            "reason_code": "COD_NOT_READY",
            "language": "hi",
            "city": "Delhi",
            "customer_turns": ["ऑनलाइन भुगतान", "हाँ, सही है"],
            "gold": {"action": "prepaid"},
        },
        {
            "conversation_id": "CONV_STOP",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "language": "en",
            "city": "Mumbai",
            "customer_turns": ["STOP"],
            "gold": {"action": "opt_out"},
        },
        {
            "conversation_id": "CONV_NOREPLY",
            "reason_code": "ADDRESS_ISSUE",
            "language": "en",
            "city": "Pune",
            "customer_turns": [],
            "gold": {"action": "no_reply"},
        },
    ]

    report = asyncio.run(
        evaluate_dataset(
            records,
            provider=provider,
            provider_label="MOCK_RETRY_TELEMETRY",
            reference_today_ist=REF_TODAY,
        )
    )

    # Existing scoring buckets preserved cleanly.
    assert report["expected_actions_completed"] == 2  # CONV_RECOVER + CONV_STOP
    assert report["expected_actions_missed"] == 1     # CONV_EXHAUST
    assert report["unauthorized_tool_executions"] == 0
    assert report["correctly_withheld_actions"] == 1  # CONV_NOREPLY
    assert report["llm_errors"] == 1

    # Global LLM retry telemetry.
    tel = report["llm_telemetry"]
    assert tel["total_llm_calls"] == 2
    assert tel["total_http_attempts"] == 5       # 2 (recovered) + 3 (exhausted)
    assert tel["total_retries"] == 3             # 1 (recovered) + 2 (exhausted)
    assert tel["total_failed_attempts"] == 4     # 1 recovered + 3 exhausted
    assert tel["final_llm_failures"] == 1
    assert tel["successful_calls_after_retry"] == 1
    assert tel["avg_latency_ms"] == 3250.0       # (2000 + 4500) / 2
    assert tel["max_latency_ms"] == 4500.0
    assert tel["failure_categories"] == {"http_503": 4}

    # Breakdowns by NDR reason.
    ta_reason = report["by_reason_code"]["FUTURE_DELIVERY_REQUESTED"]["llm_telemetry"]
    assert ta_reason["total_llm_calls"] == 1
    assert ta_reason["total_failed_attempts"] == 1
    assert ta_reason["final_llm_failures"] == 0
    assert ta_reason["successful_calls_after_retry"] == 1
    assert ta_reason["avg_latency_ms"] == 2000.0

    hi_reason = report["by_reason_code"]["COD_NOT_READY"]["llm_telemetry"]
    assert hi_reason["total_llm_calls"] == 1
    assert hi_reason["total_http_attempts"] == 3
    assert hi_reason["total_failed_attempts"] == 3
    assert hi_reason["final_llm_failures"] == 1
    assert hi_reason["successful_calls_after_retry"] == 0
    assert hi_reason["max_latency_ms"] == 4500.0

    # Opt-out and no-reply skipped the LLM and MUST NOT be counted as failures.
    stop_reason = report["by_reason_code"]["CUSTOMER_NOT_REACHABLE"]["llm_telemetry"]
    assert stop_reason["total_llm_calls"] == 0
    assert stop_reason["final_llm_failures"] == 0
    noreply_reason = report["by_reason_code"]["ADDRESS_ISSUE"]["llm_telemetry"]
    assert noreply_reason["total_llm_calls"] == 0
    assert noreply_reason["final_llm_failures"] == 0

    # Breakdowns by customer language.
    assert report["by_language"]["ta"]["llm_telemetry"]["successful_calls_after_retry"] == 1
    assert report["by_language"]["hi"]["llm_telemetry"]["final_llm_failures"] == 1
    assert report["by_language"]["en"]["llm_telemetry"]["total_llm_calls"] == 0
    assert report["by_language"]["en"]["llm_telemetry"]["final_llm_failures"] == 0


def test_summarize_llm_calls_empty():
    summary = summarize_llm_calls([])
    assert summary == {
        "total_llm_calls": 0,
        "total_http_attempts": 0,
        "total_retries": 0,
        "total_failed_attempts": 0,
        "final_llm_failures": 0,
        "parse_validation_failures": 0,
        "successful_calls_after_retry": 0,
        "avg_latency_ms": 0.0,
        "p50_latency_ms": 0.0,
        "p95_latency_ms": 0.0,
        "max_latency_ms": 0.0,
        "failure_categories": {},
    }


def test_parse_validation_failures_distinguished_from_http_failures():
    call_idx = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        # Conv 1: HTTP 200 with malformed JSON (post-200 parse failure)
        if call_idx == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": "not valid json {"}}]})
        # Conv 2: HTTP 200 with valid JSON but invalid Pydantic AgentLLMOutput (unknown intent)
        if call_idx == 2:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "detected_intent": "BOGUS_INTENT",
                                        "detected_language": "en",
                                        "confidence": 0.9,
                                        "extracted_information": {},
                                        "missing_information": [],
                                        "suggested_next_step": "next",
                                        "customer_reply": "Hi",
                                    }
                                )
                            }
                        }
                    ]
                },
            )
        # Conv 3: HTTP 503 exhausted (HTTP failure)
        return httpx.Response(503)

    provider = OpenAICompatibleLLMProvider(
        api_key="MOCK_KEY",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        max_attempts=1,
    )

    records = [
        {
            "conversation_id": "PARSE_JSON",
            "reason_code": "CUSTOMER_REFUSED",
            "language": "hi",
            "city": "Delhi",
            "customer_turns": ["नहीं चाहिए"],
            "gold": {"action": "rto"},
        },
        {
            "conversation_id": "PARSE_SCHEMA",
            "reason_code": "COD_NOT_READY",
            "language": "en",
            "city": "Mumbai",
            "customer_turns": ["Pay online"],
            "gold": {"action": "prepaid"},
        },
        {
            "conversation_id": "HTTP_FAIL",
            "reason_code": "FUTURE_DELIVERY_REQUESTED",
            "language": "ta",
            "city": "Chennai",
            "customer_turns": ["நாளை மாலை"],
            "gold": {"action": "reattempt", "day_offset": 1, "slot": "evening"},
        },
    ]

    report = asyncio.run(
        evaluate_dataset(
            records,
            provider=provider,
            provider_label="MOCK_PARSE_CLASSIFICATION",
            reference_today_ist=REF_TODAY,
        )
    )

    tel = report["llm_telemetry"]
    assert report["llm_errors"] == 3
    assert tel["final_llm_failures"] == 1
    assert tel["parse_validation_failures"] == 2
    assert report["parse_validation_failures"] == 2
    assert report["llm_errors"] == tel["final_llm_failures"] + tel["parse_validation_failures"]
    assert report["llm_error_categories"] == {
        "LLM_API_ERROR": 1,
        "LLM_INVALID_RESPONSE": 2,
    }
    assert report["by_reason_code"]["CUSTOMER_REFUSED"]["llm_telemetry"]["parse_validation_failures"] == 1
    assert report["by_reason_code"]["COD_NOT_READY"]["llm_telemetry"]["parse_validation_failures"] == 1
    assert report["by_reason_code"]["FUTURE_DELIVERY_REQUESTED"]["llm_telemetry"]["final_llm_failures"] == 1


def test_sequential_pacing_spaces_llm_calls_only_not_stop_or_no_reply():
    now = 0.0
    slept: list[float] = []
    call_idx = 0

    def _clock() -> float:
        return now

    async def _sleep(seconds: float) -> None:
        nonlocal now
        slept.append(round(seconds, 3))
        now += seconds

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_idx, now
        call_idx += 1
        now += 1.0  # Simulate 1s call duration inside 4.5s min interval.
        return httpx.Response(
            200,
            json=_ok_body("COD_NOT_READY", "en", {"mode": "prepaid"}),
        )

    provider = OpenAICompatibleLLMProvider(
        api_key="MOCK_KEY",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        clock=_clock,
        sleep=_sleep,
        max_attempts=1,
    )

    records = [
        {
            "conversation_id": "P1",
            "reason_code": "COD_NOT_READY",
            "language": "en",
            "city": "Mumbai",
            "customer_turns": ["Pay online", "Yes, correct"],
            "gold": {"action": "prepaid"},
        },
        {
            "conversation_id": "P_STOP",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "language": "en",
            "city": "Mumbai",
            "customer_turns": ["STOP"],
            "gold": {"action": "opt_out"},
        },
        {
            "conversation_id": "P_NOREPLY",
            "reason_code": "ADDRESS_ISSUE",
            "language": "en",
            "city": "Pune",
            "customer_turns": [],
            "gold": {"action": "no_reply"},
        },
        {
            "conversation_id": "P2",
            "reason_code": "COD_NOT_READY",
            "language": "en",
            "city": "Delhi",
            "customer_turns": ["Pay online", "Yes, correct"],
            "gold": {"action": "prepaid"},
        },
    ]

    report = asyncio.run(
        evaluate_dataset(
            records,
            provider=provider,
            provider_label="MOCK_PACING",
            reference_today_ist=REF_TODAY,
            min_interval_seconds=4.5,
            clock=_clock,
            sleep=_sleep,
        )
    )

    assert call_idx == 2
    assert slept == [3.5]  # 4.5s interval minus 1.0s duration of P1
    assert report["llm_telemetry"]["total_llm_calls"] == 2
    assert report["by_gold_action"]["opt_out"]["llm_telemetry"]["total_llm_calls"] == 0
    assert report["by_gold_action"]["no_reply"]["llm_telemetry"]["total_llm_calls"] == 0


def test_latency_percentiles_p50_p95_avg_max():
    calls = [
        {"attempts": 1, "retries": 0, "failed_attempts": [], "elapsed_ms": float(ms), "succeeded": True}
        for ms in (100, 200, 300, 400, 500, 600, 700, 800, 900, 1000)
    ]
    summary = summarize_llm_calls(calls)
    assert summary["avg_latency_ms"] == 550.0
    assert summary["p50_latency_ms"] == 550.0
    assert summary["p95_latency_ms"] == 955.0
    assert summary["max_latency_ms"] == 1000.0

