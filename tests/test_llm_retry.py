"""
Unit tests for bounded retry, backoff, Retry-After, deadline enforcement, and
privacy-safe logging inside `OpenAICompatibleLLMProvider`.

Zero live HTTP or TMS calls.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from app.services.llm_exceptions import (
    LLMAPIError,
    LLMInvalidResponseError,
    LLMTimeoutError,
)
from app.services.llm_provider import OpenAICompatibleLLMProvider, SYSTEM_PROMPT

VALID_LLM_JSON = json.dumps(
    {
        "detected_intent": "FUTURE_DELIVERY_REQUESTED",
        "detected_language": "en",
        "confidence": 0.96,
        "extracted_information": {"day_offset": 1, "slot": "evening"},
        "missing_information": [],
        "suggested_next_step": "confirm_reattempt",
        "customer_reply": "Please confirm.",
    }
)


def _ok_response(content: str = VALID_LLM_JSON) -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}}]},
    )


def test_503_followed_by_success_retries_same_body_and_tracks_failure(caplog):
    seen_bodies: list[bytes] = []
    waits: list[float] = []
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_bodies.append(request.content)
        if calls == 1:
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        return _ok_response()

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)

    provider = OpenAICompatibleLLMProvider(
        api_key="SECRET_LLM_KEY_TEST",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        sleep=_sleep,
        jitter=lambda _cap: 0.1,
        base_backoff_seconds=1.0,
        max_backoff_seconds=8.0,
    )

    with caplog.at_level("INFO"):
        result = asyncio.run(
            provider.analyze_turn(
                SYSTEM_PROMPT,
                {"latest_customer_message": "Deliver tomorrow evening PRIVATE_TOKEN"},
            )
        )

    assert result == VALID_LLM_JSON
    assert calls == 2
    assert len(waits) == 1 and waits[0] == pytest.approx(1.1)
    assert seen_bodies[0] == seen_bodies[1]
    assert provider.last_call_stats["attempts"] == 2
    assert provider.last_call_stats["retries"] == 1
    assert provider.last_call_stats["succeeded"] is True
    assert provider.last_call_stats["failed_attempts"] == [
        {"attempt": 1, "category": "http_503", "upstream_status": 503}
    ]
    assert "SECRET_LLM_KEY_TEST" not in caplog.text
    assert "PRIVATE_TOKEN" not in caplog.text


def test_429_followed_by_success_honors_retry_after():
    waits: list[float] = []
    calls = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return _ok_response()

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)

    provider = OpenAICompatibleLLMProvider(
        api_key="k",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        sleep=_sleep,
        max_retry_after_seconds=15.0,
    )

    result = asyncio.run(provider.analyze_turn(SYSTEM_PROMPT, {"latest_customer_message": "hi"}))
    assert result == VALID_LLM_JSON
    assert calls == 2
    assert waits == [2.0]
    assert provider.last_call_stats["failed_attempts"][0]["upstream_status"] == 429


def test_three_consecutive_503_exhausts_retries():
    waits: list[float] = []
    calls = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503)

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)

    provider = OpenAICompatibleLLMProvider(
        api_key="k",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        sleep=_sleep,
        jitter=lambda _cap: 0.0,
        max_attempts=3,
        base_backoff_seconds=0.5,
        max_backoff_seconds=4.0,
    )

    with pytest.raises(LLMAPIError) as exc_info:
        asyncio.run(provider.analyze_turn(SYSTEM_PROMPT, {"latest_customer_message": "hi"}))

    assert calls == 3
    assert waits == [0.5, 1.0]
    assert exc_info.value.details["attempts"] == 3
    assert len(exc_info.value.details["failed_attempts"]) == 3
    assert provider.last_call_stats["succeeded"] is False


def test_timeout_and_connection_error_followed_by_success():
    waits: list[float] = []
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("timeout", request=request)
        if calls == 2:
            raise httpx.ConnectError("connect fail", request=request)
        return _ok_response()

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)

    provider = OpenAICompatibleLLMProvider(
        api_key="k",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        sleep=_sleep,
        jitter=lambda _cap: 0.0,
        max_attempts=3,
        base_backoff_seconds=0.5,
    )

    result = asyncio.run(provider.analyze_turn(SYSTEM_PROMPT, {"latest_customer_message": "hi"}))
    assert result == VALID_LLM_JSON
    assert calls == 3
    assert waits == [0.5, 1.0]
    assert [f["category"] for f in provider.last_call_stats["failed_attempts"]] == [
        "timeout",
        "connection_error",
    ]


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422])
def test_permanent_4xx_never_retried(status_code: int):
    calls = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status_code)

    provider = OpenAICompatibleLLMProvider(
        api_key="k",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        max_attempts=3,
    )

    with pytest.raises(LLMAPIError) as exc_info:
        asyncio.run(provider.analyze_turn(SYSTEM_PROMPT, {"latest_customer_message": "hi"}))

    assert calls == 1
    assert exc_info.value.details["upstream_status"] == status_code


def test_invalid_response_envelope_never_retried():
    calls = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"unexpected": True})

    provider = OpenAICompatibleLLMProvider(
        api_key="k",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        max_attempts=3,
    )

    with pytest.raises(LLMInvalidResponseError):
        asyncio.run(provider.analyze_turn(SYSTEM_PROMPT, {"latest_customer_message": "hi"}))

    assert calls == 1


def test_retry_after_exceeding_max_fails_fast_without_retrying_early():
    waits: list[float] = []
    calls = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "120"})

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)

    provider = OpenAICompatibleLLMProvider(
        api_key="k",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        sleep=_sleep,
        max_attempts=3,
        max_retry_after_seconds=15.0,
    )

    with pytest.raises(LLMAPIError) as exc_info:
        asyncio.run(provider.analyze_turn(SYSTEM_PROMPT, {"latest_customer_message": "hi"}))

    assert calls == 1
    assert waits == []
    assert exc_info.value.details["retry_after_exceeded"] is True


def test_overall_deadline_stops_retry_before_exceeding_budget():
    now = 0.0
    waits: list[float] = []
    calls = 0

    def _clock() -> float:
        return now

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls, now
        calls += 1
        now += 4.0  # Simulate slow 4s attempt inside 5s total deadline.
        return httpx.Response(503)

    async def _sleep(seconds: float) -> None:
        nonlocal now
        waits.append(seconds)
        now += seconds

    provider = OpenAICompatibleLLMProvider(
        api_key="k",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        sleep=_sleep,
        clock=_clock,
        jitter=lambda _cap: 0.0,
        max_attempts=3,
        total_deadline_seconds=5.0,
        base_backoff_seconds=2.0,  # Need 2s wait, but only 1s remains!
    )

    with pytest.raises(LLMTimeoutError) as exc_info:
        asyncio.run(provider.analyze_turn(SYSTEM_PROMPT, {"latest_customer_message": "hi"}))

    assert calls == 1
    assert waits == []
    assert exc_info.value.details["deadline_exceeded"] is True
    assert provider.last_call_stats["final_status"] == "deadline_exceeded"


def test_stalled_http_request_cancelled_by_hard_deadline():
    class _StalledTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(5.0)
            return _ok_response()

    provider = OpenAICompatibleLLMProvider(
        api_key="k",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=_StalledTransport(),
        timeout_seconds=10.0,
        total_deadline_seconds=0.15,
        max_attempts=3,
    )

    with pytest.raises(LLMTimeoutError) as exc_info:
        asyncio.run(provider.analyze_turn(SYSTEM_PROMPT, {"latest_customer_message": "hi"}))

    assert exc_info.value.details["attempts"] == 1
    assert provider.last_call_stats["succeeded"] is False
    assert provider.last_call_stats["attempts"] == 1


def test_retry_cancelled_when_deadline_expires_during_slow_timeout():
    now = 0.0
    calls = 0

    def _clock() -> float:
        return now

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls, now
        calls += 1
        now += 6.0  # Exceeds 5s overall deadline inside the attempt itself.
        raise httpx.ReadTimeout("slow timeout", request=request)

    provider = OpenAICompatibleLLMProvider(
        api_key="k",
        model="gemini-3.5-flash-lite",
        base_url="https://llm.mock.local/v1",
        transport=httpx.MockTransport(_handler),
        clock=_clock,
        timeout_seconds=10.0,
        total_deadline_seconds=5.0,
        max_attempts=3,
    )

    with pytest.raises(LLMTimeoutError) as exc_info:
        asyncio.run(provider.analyze_turn(SYSTEM_PROMPT, {"latest_customer_message": "hi"}))

    assert calls == 1
    assert exc_info.value.details["deadline_exceeded"] is True
    assert provider.last_call_stats["final_status"] == "deadline_exceeded"

