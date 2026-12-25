"""
Mocked unit tests for `app.integrations.tms_client` and `app.services.tms_service`.

All HTTP calls are intercepted via `httpx.MockTransport` so these tests never
hit the network and do not require a live `TMS_API_KEY`.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
import json
import logging

import httpx
import pytest

from app.core.config import Settings
from app.core.exceptions import ValidationFailedError
from app.integrations.tms_client import (
    DelliveryTMSClient,
    SlidingWindowRateLimiter,
    generate_idempotency_key,
    parse_retry_after,
)
from app.integrations.tms_exceptions import (
    TMSAuthenticationError,
    TMSClientError,
    TMSConfigurationError,
    TMSConnectionError,
    TMSInvalidResponseError,
    TMSRateLimitError,
    TMSServerError,
    TMSTimeoutError,
)
from app.services.tms_service import TMSService

BASE_URL = "https://tms.test.local"
TEST_KEY = "test-secret-bearer-token-123"


def _make_client(
    handler,
    *,
    max_retries: int = 2,
    timeout: float = 5.0,
    max_retry_after: float = 60.0,
    sleep_calls: list[float] | None = None,
    rate_limiter: SlidingWindowRateLimiter | None = None,
) -> DelliveryTMSClient:
    async def fake_sleep(seconds: float) -> None:
        if sleep_calls is not None:
            sleep_calls.append(seconds)

    return DelliveryTMSClient(
        base_url=BASE_URL,
        api_key=TEST_KEY,
        timeout=timeout,
        max_retries=max_retries,
        transport=httpx.MockTransport(handler),
        rate_limiter=rate_limiter or SlidingWindowRateLimiter(max_requests=100, window_seconds=60.0),
        sleep=fake_sleep,
        base_backoff=0.5,
        max_backoff=10.0,
        max_retry_after=max_retry_after,
    )


# 1. Bearer-token authentication & secret hiding
def test_bearer_auth_header_and_settings_repr():
    captured_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(request.headers)
        return httpx.Response(200, json={"status": "ok"})

    async def run():
        async with _make_client(handler) as client:
            await client.get_shipment("DLV100001")

    asyncio.run(run())
    assert len(captured_headers) == 1
    assert captured_headers[0]["authorization"] == f"Bearer {TEST_KEY}"

    settings = Settings(tms_api_key=TEST_KEY)
    assert TEST_KEY not in repr(settings)


# 2. Successful NDR retrieval (list + single ?awb=)
def test_get_ndrs_and_single_ndr_by_awb():
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "awb=" in str(request.url):
            return httpx.Response(200, json={"awb": "DLV100001", "status": "open"})
        return httpx.Response(200, json={"page": 1, "per_page": 50, "next_page": None, "data": []})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client)
            page = await svc.get_ndr_page(status="open", page=1, per_page=50)
            single = await svc.get_ndr_by_awb("DLV100001")
            return page, single

    page, single = asyncio.run(run())
    assert page["next_page"] is None
    assert single["awb"] == "DLV100001"
    assert "/v1/ndr?status=open&page=1&per_page=50" in seen_urls[0]
    assert "/v1/ndr?awb=DLV100001" in seen_urls[1]


# 3. Successful shipment retrieval
def test_get_shipment():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1/shipments/DLV100002"
        return httpx.Response(200, json={"awb": "DLV100002", "status": "ndr", "timeline": []})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client)
            return await svc.get_shipment("DLV100002")

    data = asyncio.run(run())
    assert data["awb"] == "DLV100002"
    assert "timeline" in data


# 4. Pagination across multiple pages (plus loop guard)
def test_pagination_follows_next_page_until_null():
    pages_requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page")
        pages_requested.append(page)
        if page == "1":
            return httpx.Response(200, json={"page": 1, "next_page": 2})
        if page == "2":
            return httpx.Response(200, json={"page": 2, "next_page": 3})
        return httpx.Response(200, json={"page": 3, "next_page": None})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client)
            return await svc.get_all_ndrs(status="open", per_page=50)

    pages = asyncio.run(run())
    assert pages_requested == ["1", "2", "3"]
    assert len(pages) == 3
    assert pages[-1]["next_page"] is None


def test_pagination_rejects_loop_and_missing_next_page():
    def loop_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"page": 1, "next_page": 1})

    def missing_key_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"page": 1})

    async def run():
        async with _make_client(loop_handler) as client:
            with pytest.raises(TMSInvalidResponseError):
                await client.get_all_ndrs()
        async with _make_client(missing_key_handler) as client:
            with pytest.raises(TMSInvalidResponseError):
                await client.get_all_ndrs()

    asyncio.run(run())


# 5. Reattempt request payload & IST/Sunday validation
def test_schedule_reattempt_payload_and_date_rules():
    captured: list[tuple[str, dict, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            (
                request.url.path,
                json.loads(request.content.decode("utf-8")),
                request.headers.get("Idempotency-Key"),
            )
        )
        return httpx.Response(200, json={"scheduled": True})

    # Fixed Monday 2026-12-21 IST -> allowed dates: Dec 21, 22, 23, 24 (none Sunday)
    monday = date(2026, 12, 21)

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client, today_provider=lambda: monday)
            await svc.schedule_reattempt(
                "DLV100003",
                delivery_date="2026-12-23",
                slot="evening",
                note="Customer confirmed delivery",
            )
            # Past date rejected
            with pytest.raises(ValidationFailedError):
                await svc.schedule_reattempt("DLV100003", delivery_date="2026-12-20", slot="morning")
            # Beyond +3 days rejected
            with pytest.raises(ValidationFailedError):
                await svc.schedule_reattempt("DLV100003", delivery_date="2026-12-25", slot="morning")
            # Invalid slot rejected
            with pytest.raises(ValidationFailedError):
                await svc.schedule_reattempt("DLV100003", delivery_date="2026-12-22", slot="midnight")

    asyncio.run(run())
    assert len(captured) == 1
    path, body, idem = captured[0]
    assert path == "/v1/shipments/DLV100003/reattempt"
    assert body == {
        "date": "2026-12-23",
        "slot": "evening",
        "note": "Customer confirmed delivery",
    }
    assert idem is not None and idem.startswith("reattempt-")

    # Sunday inside the +3 window must be rejected (e.g., today = Friday 2026-12-25, Sunday = 2026-12-27)
    friday = date(2026, 12, 25)

    async def run_sunday():
        async with _make_client(handler) as client:
            svc = TMSService(client, today_provider=lambda: friday)
            with pytest.raises(ValidationFailedError, match="Sunday"):
                await svc.schedule_reattempt("DLV100003", delivery_date="2026-12-27", slot="afternoon")

    asyncio.run(run_sunday())
    assert len(captured) == 1  # No HTTP write made for Sunday


# 6. Address update payload (and pincode check before write)
def test_update_address_payload_and_unserviceable_block():
    requests_seen: list[tuple[str, str, dict | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        requests_seen.append(
            (request.method, request.url.path, body, request.headers.get("Idempotency-Key"))
        )
        if request.url.path == "/v1/pincodes/560038":
            return httpx.Response(200, json={"pincode": "560038", "valid": True, "serviceable": True})
        if request.url.path == "/v1/pincodes/999999":
            return httpx.Response(200, json={"pincode": "999999", "valid": True, "serviceable": False})
        return httpx.Response(200, json={"updated": True})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client)
            await svc.update_address(
                "DLV100004",
                line1="Flat 302, Shanti Apartments",
                landmark="Near SBI ATM",
                city="Bengaluru",
                pincode="560038",
            )
            with pytest.raises(ValidationFailedError, match="not serviceable"):
                await svc.update_address(
                    "DLV100004",
                    line1="Flat 1",
                    landmark="Gate",
                    city="Nowhere",
                    pincode="999999",
                )

    asyncio.run(run())
    assert requests_seen[0][0:2] == ("GET", "/v1/pincodes/560038")
    assert requests_seen[0][3] is None  # GET must not send Idempotency-Key
    assert requests_seen[1][0:2] == ("POST", "/v1/shipments/DLV100004/address")
    assert requests_seen[1][2] == {
        "line1": "Flat 302, Shanti Apartments",
        "landmark": "Near SBI ATM",
        "city": "Bengaluru",
        "pincode": "560038",
    }
    assert requests_seen[1][3] is not None
    # Unserviceable pincode checked, but POST /address was NOT called
    assert len(requests_seen) == 3
    assert requests_seen[2][0:2] == ("GET", "/v1/pincodes/999999")


# 7. Prepaid request payload
def test_switch_to_prepaid_payload():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content.decode("utf-8"))
        captured["idem"] = request.headers.get("Idempotency-Key")
        return httpx.Response(200, json={"mode": "prepaid"})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client)
            return await svc.switch_to_prepaid("DLV100005")

    asyncio.run(run())
    assert captured["path"] == "/v1/shipments/DLV100005/payment-mode"
    assert captured["body"] == {"mode": "prepaid"}
    assert captured["idem"]


# 8. RTO request payload
def test_confirm_rto_payload():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content.decode("utf-8"))
        captured["idem"] = request.headers.get("Idempotency-Key")
        return httpx.Response(200, json={"rto": True})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client)
            return await svc.confirm_rto("DLV100006", reason="Customer confirmed refusal")

    asyncio.run(run())
    assert captured["path"] == "/v1/shipments/DLV100006/rto"
    assert captured["body"] == {"reason": "Customer confirmed refusal"}
    assert captured["idem"]


# 9. Opt-out request payload
def test_opt_out_payload():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content.decode("utf-8"))
        captured["idem"] = request.headers.get("Idempotency-Key")
        return httpx.Response(200, json={"opted_out": True})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client)
            return await svc.opt_out("DLV100007")

    asyncio.run(run())
    assert captured["path"] == "/v1/shipments/DLV100007/opt-out"
    assert captured["body"] == {}
    assert captured["idem"]


# 10. Pincode lookup (and format validation)
def test_pincode_lookup():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1/pincodes/400021"
        return httpx.Response(200, json={"pincode": "400021", "serviceable": True})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client)
            with pytest.raises(ValidationFailedError):
                await svc.check_pincode_serviceability("40002")
            return await svc.check_pincode_serviceability("400021")

    res = asyncio.run(run())
    assert res["pincode"] == "400021"


# 11. HTTP 429 and Retry-After (seconds + HTTP-date + exhaustion)
def test_http_429_respects_retry_after():
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "3"},
                json={"error": {"code": "RATE_LIMITED", "message": "Too many requests"}},
            )
        return httpx.Response(200, json={"ok": True})

    async def run():
        async with _make_client(handler, sleep_calls=sleeps) as client:
            return await client.get_shipment("DLV100008")

    result = asyncio.run(run())
    assert result == {"ok": True}
    assert attempts == 2
    assert sleeps == [3.0]

    # Verify HTTP-date Retry-After parsing
    future_dt = datetime.now(timezone.utc) + timedelta(seconds=10)
    parsed = parse_retry_after(format_datetime(future_dt, usegmt=True))
    assert parsed is not None and 5.0 <= parsed <= 11.0


def test_http_429_exhausted_raises_rate_limit_error():
    sleeps: list[float] = []
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "2"}, json={"error": {"message": "limit"}})

    async def run():
        async with _make_client(handler, max_retries=1, sleep_calls=sleeps) as client:
            with pytest.raises(TMSRateLimitError) as exc_info:
                await client.get_shipment("DLV100008")
            assert exc_info.value.retry_after == 2.0
            assert exc_info.value.details["retry_after_exceeded"] is False
            assert exc_info.value.details["max_retry_after"] == 60.0
            assert exc_info.value.details["attempts"] == 2

    asyncio.run(run())
    assert attempts == 2
    assert sleeps == [2.0]


def test_http_429_large_retry_after_fails_fast_without_retrying_early():
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "600"},
            json={"error": {"code": "RATE_LIMITED", "message": "Quota exceeded"}},
        )

    async def run():
        async with _make_client(handler, max_retries=3, max_retry_after=15.0, sleep_calls=sleeps) as client:
            with pytest.raises(TMSRateLimitError) as exc_info:
                await client.get_shipment("DLV100008")
            err = exc_info.value
            assert err.error_code == "TMS_RATE_LIMITED"
            assert err.status_code == 429
            assert err.retry_after == 600.0
            assert err.details["retry_after_exceeded"] is True
            assert err.details["max_retry_after"] == 15.0
            assert err.details["attempts"] == 1
            assert "retry later" in err.message.lower()

    asyncio.run(run())
    assert attempts == 1  # Never retried earlier than server requested
    assert sleeps == []  # Never slept


def test_http_429_http_date_within_and_exceeding_cap():
    # Case A: HTTP-date within max_retry_after sleeps and recovers
    attempts_ok = 0
    sleeps_ok: list[float] = []
    short_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=4), usegmt=True)

    def ok_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts_ok
        attempts_ok += 1
        if attempts_ok == 1:
            return httpx.Response(429, headers={"Retry-After": short_date})
        return httpx.Response(200, json={"ok": True})

    # Case B: HTTP-date beyond max_retry_after raises immediately without sleeping
    attempts_far = 0
    sleeps_far: list[float] = []
    far_date = format_datetime(datetime.now(timezone.utc) + timedelta(minutes=10), usegmt=True)

    def far_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts_far
        attempts_far += 1
        return httpx.Response(429, headers={"Retry-After": far_date})

    async def run():
        async with _make_client(ok_handler, max_retry_after=30.0, sleep_calls=sleeps_ok) as c:
            res = await c.get_shipment("DLV100008")
            assert res == {"ok": True}
        async with _make_client(far_handler, max_retry_after=30.0, sleep_calls=sleeps_far) as c:
            with pytest.raises(TMSRateLimitError) as exc_info:
                await c.get_shipment("DLV100008")
            assert exc_info.value.details["retry_after_exceeded"] is True
            assert exc_info.value.retry_after is not None and exc_info.value.retry_after > 30.0

    asyncio.run(run())
    assert attempts_ok == 2
    assert len(sleeps_ok) == 1 and 0.0 < sleeps_ok[0] <= 5.0
    assert attempts_far == 1
    assert sleeps_far == []


@pytest.mark.parametrize("raw_value", ["invalid", "-10", "NaN", "nan", "inf", "-inf", "", "   "])
def test_http_429_invalid_retry_after_falls_back_to_bounded_backoff(raw_value: str):
    assert parse_retry_after(raw_value) is None

    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": raw_value})
        return httpx.Response(200, json={"recovered": True})

    async def run():
        async with _make_client(handler, max_retries=2, sleep_calls=sleeps) as client:
            return await client.get_shipment("DLV100008")

    assert asyncio.run(run()) == {"recovered": True}
    assert attempts == 2
    assert sleeps == [0.5]  # base_backoff fallback, never inf/nan/negative


def test_http_429_retry_preserves_idempotency_key():
    seen_keys: list[str | None] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_keys.append(request.headers.get("Idempotency-Key"))
        if len(seen_keys) == 1:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, json={"ok": True})

    async def run():
        async with _make_client(handler, max_retries=2, sleep_calls=sleeps) as client:
            return await client.switch_payment_mode("DLV100008", mode="prepaid")

    assert asyncio.run(run()) == {"ok": True}
    assert len(seen_keys) == 2
    assert seen_keys[0] is not None and seen_keys[0] == seen_keys[1]
    assert sleeps == [1.0]


@pytest.mark.parametrize("bad_max", [-1.0, float("nan"), float("inf")])
def test_invalid_max_retry_after_raises_configuration_error(bad_max: float):
    with pytest.raises(TMSConfigurationError):
        DelliveryTMSClient(base_url=BASE_URL, api_key=TEST_KEY, max_retry_after=bad_max)


# 12. Temporary HTTP 500 and exponential backoff (plus permanent 4xx NOT retried)
def test_http_500_exponential_backoff_and_recovery():
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "Boom"}})
        return httpx.Response(200, json={"recovered": True})

    async def run():
        async with _make_client(handler, max_retries=2, sleep_calls=sleeps) as client:
            return await client.get_shipment("DLV100009")

    assert asyncio.run(run()) == {"recovered": True}
    assert attempts == 3
    assert sleeps == [0.5, 1.0]


def test_http_500_exhausted_and_permanent_4xx_no_retry():
    calls_404 = 0
    calls_401 = 0

    def handler_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "Unavailable"}})

    def handler_404(request: httpx.Request) -> httpx.Response:
        nonlocal calls_404
        calls_404 += 1
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Missing"}})

    def handler_401(request: httpx.Request) -> httpx.Response:
        nonlocal calls_401
        calls_401 += 1
        return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "Invalid key"}})

    async def run():
        async with _make_client(handler_500, max_retries=2, sleep_calls=[]) as c:
            with pytest.raises(TMSServerError):
                await c.get_shipment("DLV1")
        async with _make_client(handler_404, max_retries=3, sleep_calls=[]) as c:
            with pytest.raises(TMSClientError) as exc:
                await c.get_shipment("DLV1")
            assert exc.value.upstream_status == 404
        async with _make_client(handler_401, max_retries=3, sleep_calls=[]) as c:
            with pytest.raises(TMSAuthenticationError):
                await c.get_shipment("DLV1")

    asyncio.run(run())
    assert calls_404 == 1
    assert calls_401 == 1


# 13. Timeout and connection failures
def test_timeout_and_connection_errors():
    timeout_attempts = 0
    connect_attempts = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal timeout_attempts
        timeout_attempts += 1
        raise httpx.ReadTimeout("read timed out", request=request)

    def connect_handler(request: httpx.Request) -> httpx.Response:
        nonlocal connect_attempts
        connect_attempts += 1
        raise httpx.ConnectError("connection refused", request=request)

    async def run():
        async with _make_client(timeout_handler, max_retries=1, sleep_calls=[]) as c:
            with pytest.raises(TMSTimeoutError):
                await c.get_shipment("DLV1")
        async with _make_client(connect_handler, max_retries=1, sleep_calls=[]) as c:
            with pytest.raises(TMSConnectionError):
                await c.get_shipment("DLV1")

    asyncio.run(run())
    assert timeout_attempts == 2
    assert connect_attempts == 2


# 14. Idempotency-Key reused identically across retries (and deterministic across restarts)
def test_idempotency_key_reused_across_retries():
    seen_keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_keys.append(request.headers.get("Idempotency-Key"))
        if len(seen_keys) == 1:
            return httpx.Response(500, json={"error": {"message": "temporary"}})
        if len(seen_keys) == 2:
            raise httpx.ReadTimeout("network blip", request=request)
        return httpx.Response(200, json={"saved": True})

    async def run():
        async with _make_client(handler, max_retries=2, sleep_calls=[]) as client:
            # Even without passing a key explicitly, one UUID is generated & reused
            return await client.switch_payment_mode("DLV100010", mode="prepaid")

    assert asyncio.run(run()) == {"saved": True}
    assert len(seen_keys) == 3
    assert seen_keys[0] is not None
    assert len(set(seen_keys)) == 1

    # Deterministic key helper produces identical key for identical logical operation
    k1 = generate_idempotency_key("reattempt", "DLV100010", {"date": "2026-12-22", "slot": "morning"})
    k2 = generate_idempotency_key("reattempt", "dlv100010", {"slot": "morning", "date": "2026-12-22"})
    k3 = generate_idempotency_key("reattempt", "DLV100010", {"date": "2026-12-23", "slot": "morning"})
    assert k1 == k2
    assert k1 != k3


# 15. Missing API configuration
def test_missing_api_configuration_raises():
    empty_settings = Settings(tms_base_url="https://tms.test.local", tms_api_key=None)
    with pytest.raises(TMSConfigurationError):
        DelliveryTMSClient(settings=empty_settings)

    with pytest.raises(TMSConfigurationError):
        DelliveryTMSClient(base_url="not-a-url", api_key=TEST_KEY)

    with pytest.raises(TMSConfigurationError):
        DelliveryTMSClient(base_url=BASE_URL, api_key=TEST_KEY, timeout=0)


# 16. Invalid response handling + no secret leak in logs
def test_invalid_json_and_non_object_response(caplog: pytest.LogCaptureFixture):
    def bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>not json</html>")

    def list_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["unexpected", "array"])

    async def run():
        with caplog.at_level(logging.WARNING):
            async with _make_client(bad_json_handler) as c:
                with pytest.raises(TMSInvalidResponseError):
                    await c.get_shipment("DLV1")
            async with _make_client(list_handler) as c:
                with pytest.raises(TMSInvalidResponseError):
                    await c.get_shipment("DLV1")

    asyncio.run(run())
    assert TEST_KEY not in caplog.text


# Bonus: verify 30 req/min rate limiter actually sleeps when window fills
def test_rate_limiter_enforces_30_per_minute():
    now = [0.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    limiter = SlidingWindowRateLimiter(
        max_requests=30,
        window_seconds=60.0,
        clock=fake_clock,
        sleep=fake_sleep,
    )

    async def run():
        for _ in range(31):
            await limiter.acquire()

    asyncio.run(run())
    assert sleeps == [60.0]
