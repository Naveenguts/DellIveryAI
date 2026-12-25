"""
Unit & integration tests for persistent SQLite idempotency tracking
(`app.integrations.idempotency_store` and `TMSService` write coordination).

Covers:
1. Successful TMS write persisted as `pending` before HTTP call, then `succeeded`.
2. Duplicate operation requests return `already_succeeded` without calling TMS again.
3. Application restart & recovery: fresh store + service instances reuse exact
   persisted `idempotency_key` for an unfinished `pending` operation.
4. Concurrent requests for the same operation identity allow only one active write.
5. Timeout with uncertain outcome retains `status='pending'` (never marked `failed`).
6. Same operation identity or idempotency key with different payload raises
   `TMSIdempotencyConflictError`.
7. Permanent 4xx rejection marks `status='failed'` with sanitized `error_summary`.
8. Zero API keys, customer phone numbers, or full street addresses stored in SQLite.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import httpx
import pytest

from app.core.config import Settings
from app.core.exceptions import ValidationFailedError
from app.integrations.idempotency_store import SQLiteIdempotencyStore
from app.integrations.tms_client import DelliveryTMSClient, SlidingWindowRateLimiter
from app.integrations.tms_exceptions import (
    TMSClientError,
    TMSIdempotencyConflictError,
    TMSOperationInProgressError,
    TMSRateLimitError,
    TMSTimeoutError,
)
from app.services.tms_service import TMSService

BASE_URL = "https://tms.test.local"
TEST_KEY = "super-secret-api-key-999"
FIXED_MONDAY = date(2026, 12, 21)


def _make_client(handler, *, max_retries: int = 0) -> DelliveryTMSClient:
    async def no_sleep(_: float) -> None:
        return None

    return DelliveryTMSClient(
        base_url=BASE_URL,
        api_key=TEST_KEY,
        timeout=5.0,
        max_retries=max_retries,
        transport=httpx.MockTransport(handler),
        rate_limiter=SlidingWindowRateLimiter(max_requests=100, window_seconds=60.0),
        sleep=no_sleep,
    )


def test_successful_write_persists_pending_before_send_then_succeeded(tmp_path: Path):
    db_path = tmp_path / "ops.db"
    store = SQLiteIdempotencyStore(db_path)
    status_during_http: list[str] = []
    sent_keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        pending_rows = store.list_by_status("pending")
        assert len(pending_rows) == 1
        status_during_http.append(pending_rows[0].status)
        sent_keys.append(request.headers.get("Idempotency-Key"))
        return httpx.Response(200, json={"scheduled": True})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client, today_provider=lambda: FIXED_MONDAY, idempotency_store=store)
            return await svc.schedule_reattempt(
                "DLV100001",
                delivery_date="2026-12-22",
                slot="morning",
                note="Customer confirmed delivery",
                operation_id="op-reattempt-1",
            )

    res = asyncio.run(run())
    assert res == {"scheduled": True}
    assert status_during_http == ["pending"]

    saved = store.get_operation("op-reattempt-1")
    assert saved is not None
    assert saved.status == "succeeded"
    assert saved.operation_type == "reattempt"
    assert saved.awb == "DLV100001"
    assert saved.idempotency_key == sent_keys[0]
    assert saved.error_summary is None
    assert len(saved.payload_hash) == 64


def test_duplicate_succeeded_request_skips_tms_call(tmp_path: Path):
    db_path = tmp_path / "ops.db"
    store = SQLiteIdempotencyStore(db_path)
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json={"mode": "prepaid"})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client, idempotency_store=store)
            first = await svc.switch_to_prepaid("DLV100002")
            second = await svc.switch_to_prepaid("DLV100002")
            return first, second

    first, second = asyncio.run(run())
    assert first == {"mode": "prepaid"}
    assert second["duplicate"] is True
    assert second["status"] == "already_succeeded"
    assert http_calls == 1


def test_timeout_retains_pending_and_restart_reuses_same_idempotency_key(tmp_path: Path):
    db_path = tmp_path / "ops.db"
    seen_keys: list[str | None] = []

    # Process 1: TMS call times out -> status must stay `pending`, NOT `failed`.
    store_before_restart = SQLiteIdempotencyStore(db_path)

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        seen_keys.append(request.headers.get("Idempotency-Key"))
        raise httpx.ReadTimeout("simulated timeout", request=request)

    async def run_before_restart():
        async with _make_client(timeout_handler, max_retries=0) as client:
            svc = TMSService(client, idempotency_store=store_before_restart)
            with pytest.raises(TMSTimeoutError):
                await svc.confirm_rto("DLV100003", reason="Customer confirmed refusal")

    asyncio.run(run_before_restart())

    pending = store_before_restart.list_by_status("pending")
    assert len(pending) == 1
    assert pending[0].status == "pending"
    assert pending[0].error_summary is not None
    assert "TMS_TIMEOUT" in pending[0].error_summary
    assert store_before_restart.list_by_status("failed") == []
    first_key = pending[0].idempotency_key

    # Process 2 (simulated restart): brand-new store & service instances recover the same key.
    store_after_restart = SQLiteIdempotencyStore(db_path)

    def recover_handler(request: httpx.Request) -> httpx.Response:
        seen_keys.append(request.headers.get("Idempotency-Key"))
        return httpx.Response(200, json={"rto": True})

    async def run_after_restart():
        async with _make_client(recover_handler, max_retries=0) as client:
            svc = TMSService(client, idempotency_store=store_after_restart)
            return await svc.confirm_rto("DLV100003", reason="Customer confirmed refusal")

    res = asyncio.run(run_after_restart())
    assert res == {"rto": True}
    assert len(seen_keys) == 2
    assert seen_keys[0] == first_key
    assert seen_keys[1] == first_key

    recovered = store_after_restart.get_operation(pending[0].operation_id)
    assert recovered is not None and recovered.status == "succeeded"
    assert recovered.error_summary is None


def test_concurrent_requests_prevent_duplicate_write(tmp_path: Path):
    db_path = tmp_path / "ops.db"
    store_a = SQLiteIdempotencyStore(db_path)
    store_b = SQLiteIdempotencyStore(db_path)  # Even separate instances share the DB lock registry
    http_calls = 0

    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_handler(request: httpx.Request) -> httpx.Response:
            nonlocal http_calls
            http_calls += 1
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"opted_out": True})

        client_a = DelliveryTMSClient(
            base_url=BASE_URL,
            api_key=TEST_KEY,
            transport=httpx.MockTransport(slow_handler),
            rate_limiter=SlidingWindowRateLimiter(100, 60),
        )
        client_b = DelliveryTMSClient(
            base_url=BASE_URL,
            api_key=TEST_KEY,
            transport=httpx.MockTransport(slow_handler),
            rate_limiter=SlidingWindowRateLimiter(100, 60),
        )
        try:
            svc_a = TMSService(client_a, idempotency_store=store_a)
            svc_b = TMSService(client_b, idempotency_store=store_b)

            task_a = asyncio.create_task(svc_a.opt_out("DLV100004"))
            await entered.wait()

            # Second concurrent call with same identity must be blocked cleanly.
            with pytest.raises(TMSOperationInProgressError) as exc_info:
                await svc_b.opt_out("DLV100004")
            assert exc_info.value.status_code == 409

            release.set()
            res_a = await task_a
            assert res_a == {"opted_out": True}
        finally:
            await client_a.aclose()
            await client_b.aclose()

    asyncio.run(run())
    assert http_calls == 1


def test_same_operation_identity_with_different_payload_rejected(tmp_path: Path):
    db_path = tmp_path / "ops.db"
    store = SQLiteIdempotencyStore(db_path)
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json={"scheduled": True})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client, today_provider=lambda: FIXED_MONDAY, idempotency_store=store)
            await svc.schedule_reattempt(
                "DLV100005",
                delivery_date="2026-12-22",
                slot="morning",
                operation_id="shared-op-id",
            )
            # Reuse same operation_id with a different slot -> 409 conflict
            with pytest.raises(TMSIdempotencyConflictError) as exc_info:
                await svc.schedule_reattempt(
                    "DLV100005",
                    delivery_date="2026-12-22",
                    slot="evening",
                    operation_id="shared-op-id",
                )
            assert exc_info.value.status_code == 409

            # Reuse same explicit idempotency_key with a different payload -> 409 conflict
            await svc.confirm_rto(
                "DLV100006",
                reason="Refused",
                idempotency_key="explicit-key-1",
            )
            with pytest.raises(TMSIdempotencyConflictError):
                await svc.confirm_rto(
                    "DLV100006",
                    reason="Different reason",
                    idempotency_key="explicit-key-1",
                )

    asyncio.run(run())
    assert http_calls == 2


def test_permanent_4xx_marks_failed_and_no_pii_or_key_stored_in_sqlite(tmp_path: Path):
    db_path = tmp_path / "ops.db"
    store = SQLiteIdempotencyStore(db_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={"error": {"code": "INVALID_ADDRESS", "message": "Rejected for 9876543210"}},
        )

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client, idempotency_store=store)
            with pytest.raises(TMSClientError):
                await svc.update_address(
                    "DLV100007",
                    line1="42, Secret Privacy Tower, Flat 99",
                    landmark="Near Hidden Park",
                    city="Bengaluru",
                    pincode="560038",
                    verify_pincode=False,
                    operation_id="addr-pii-test",
                )

    asyncio.run(run())

    record = store.get_operation("addr-pii-test")
    assert record is not None
    assert record.status == "failed"
    assert record.error_summary is not None
    assert "9876543210" not in record.error_summary
    assert "[REDACTED_PHONE]" in record.error_summary

    # Verify table schema matches required columns and no PII/secrets exist anywhere in raw DB bytes.
    conn = sqlite3.connect(str(db_path))
    try:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(tms_operations)").fetchall()]
    finally:
        conn.close()
    assert cols == [
        "operation_id",
        "operation_type",
        "awb",
        "payload_hash",
        "idempotency_key",
        "status",
        "created_at",
        "updated_at",
        "error_summary",
        "owner_id",
        "lease_expires_at",
    ]

    raw_bytes = db_path.read_bytes()
    assert TEST_KEY.encode() not in raw_bytes
    assert b"9876543210" not in raw_bytes
    assert b"Secret Privacy Tower" not in raw_bytes
    assert b"Hidden Park" not in raw_bytes


def test_cross_process_claim_blocked_while_lease_active(tmp_path: Path):
    """Spawn a real second OS process and confirm it is blocked by the DB lease."""
    db_path = tmp_path / "cross_proc.db"
    store_proc_a = SQLiteIdempotencyStore(db_path, lease_seconds=60.0, owner_id="proc-a")

    claim_a = store_proc_a.claim_operation(
        operation_type="reattempt",
        awb="DLV200001",
        payload={"date": "2026-12-22", "slot": "morning", "note": "Confirmed"},
        operation_id="cross-proc-op-1",
    )
    assert claim_a.action == "execute"
    assert claim_a.record.owner_id == "proc-a"
    assert claim_a.record.lease_expires_at is not None

    # Second OS process has its own empty in-memory `_IN_FLIGHT_BY_DB` — must rely on SQLite lease.
    worker_code = (
        "import sys\n"
        "from app.integrations.idempotency_store import SQLiteIdempotencyStore\n"
        "from app.integrations.tms_exceptions import TMSOperationInProgressError\n"
        f"s = SQLiteIdempotencyStore({str(db_path)!r}, lease_seconds=60.0, owner_id='proc-b')\n"
        "try:\n"
        "    s.claim_operation(\n"
        "        operation_type='reattempt',\n"
        "        awb='DLV200001',\n"
        "        payload={'date': '2026-12-22', 'slot': 'morning', 'note': 'Confirmed'},\n"
        "        operation_id='cross-proc-op-1',\n"
        "    )\n"
        "    print('UNEXPECTED_ALLOW')\n"
        "    sys.exit(2)\n"
        "except TMSOperationInProgressError:\n"
        "    print('BLOCKED_BY_LEASE')\n"
        "    sys.exit(0)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", worker_code],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    assert "BLOCKED_BY_LEASE" in proc.stdout

    # Original owner still owns the lease and key is unchanged.
    current = store_proc_a.get_operation("cross-proc-op-1")
    assert current is not None
    assert current.owner_id == "proc-a"
    assert current.idempotency_key == claim_a.record.idempotency_key


def test_lease_active_blocks_and_expiry_allows_reclaim_reusing_original_key(tmp_path: Path):
    db_path = tmp_path / "lease_expiry.db"
    now = [datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)]
    payload = {"mode": "prepaid"}

    store_a = SQLiteIdempotencyStore(
        db_path,
        lease_seconds=30.0,
        owner_id="worker-a",
        clock=lambda: now[0],
    )
    store_b = SQLiteIdempotencyStore(
        db_path,
        lease_seconds=30.0,
        owner_id="worker-b",
        clock=lambda: now[0],
    )

    first = store_a.claim_operation(
        operation_type="payment-mode",
        awb="DLV200002",
        payload=payload,
        operation_id="lease-op-1",
    )
    assert first.action == "execute"
    original_key = first.record.idempotency_key

    # Advance 15s (still within 30s lease) -> worker-b must be blocked.
    now[0] = now[0] + timedelta(seconds=15)
    with pytest.raises(TMSOperationInProgressError):
        store_b.claim_operation(
            operation_type="payment-mode",
            awb="DLV200002",
            payload=payload,
            operation_id="lease-op-1",
        )

    # Advance past expiry (31s total) -> worker-b reclaims safely with exact same key.
    now[0] = now[0] + timedelta(seconds=16)
    reclaimed = store_b.claim_operation(
        operation_type="payment-mode",
        awb="DLV200002",
        payload=payload,
        operation_id="lease-op-1",
    )
    assert reclaimed.action == "retry_pending"
    assert reclaimed.record.owner_id == "worker-b"
    assert reclaimed.record.idempotency_key == original_key

    # Clean completion clears lease and marks succeeded.
    done = store_b.mark_succeeded("lease-op-1")
    assert done.status == "succeeded"
    assert done.owner_id is None
    assert done.lease_expires_at is None


def test_existing_legacy_schema_migrates_safely_preserving_rows(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE tms_operations (
                operation_id    TEXT PRIMARY KEY,
                operation_type  TEXT NOT NULL,
                awb             TEXT NOT NULL,
                payload_hash    TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                status          TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL,
                error_summary   TEXT
            );
            """
        )
        conn.execute(
            """
            INSERT INTO tms_operations VALUES (
                'legacy-op-1', 'opt-out', 'DLV200003',
                '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef',
                'legacy-key-123', 'pending',
                '2026-12-22T10:00:00+00:00', '2026-12-22T10:00:00+00:00', NULL
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    # Opening the legacy DB must migrate cleanly without dropping rows.
    store = SQLiteIdempotencyStore(db_path)
    migrated = store.get_operation("legacy-op-1")
    assert migrated is not None
    assert migrated.idempotency_key == "legacy-key-123"
    assert migrated.status == "pending"
    assert migrated.owner_id is None
    assert migrated.lease_expires_at is None

    # Re-opening is idempotent (no duplicate column error).
    store_again = SQLiteIdempotencyStore(db_path)
    assert store_again.get_operation("legacy-op-1") is not None


@pytest.mark.parametrize(
    ("pin_response", "should_post", "expected_msg"),
    [
        ({"pincode": "560038", "valid": False, "serviceable": True}, False, "valid"),
        ({"pincode": "560038", "valid": True, "serviceable": False}, False, "serviceable"),
        ({"pincode": "560038", "valid": True, "serviceable": True}, True, None),
        ({"pincode": "560038", "serviceable": True}, False, "valid"),
        ({"pincode": "560038", "valid": True}, False, "serviceable"),
        ({"pincode": "560038", "valid": None, "serviceable": True}, False, "valid"),
        ({"pincode": "560038", "valid": True, "serviceable": None}, False, "serviceable"),
        ({"pincode": "560038", "valid": "true", "serviceable": True}, False, "valid"),
        ({"pincode": "560038", "valid": True, "serviceable": "true"}, False, "serviceable"),
        ({"pincode": "560038", "valid": 1, "serviceable": 1}, False, "valid"),
        ({"pincode": "560038"}, False, "valid"),
    ],
)
def test_update_address_pincode_validation_matrix(
    tmp_path: Path,
    pin_response: dict,
    should_post: bool,
    expected_msg: str | None,
):
    store = SQLiteIdempotencyStore(tmp_path / "pin_ops.db")
    seen_methods: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_methods.append((request.method, request.url.path))
        if request.url.path == "/v1/pincodes/560038":
            return httpx.Response(200, json=pin_response)
        if request.url.path == "/v1/shipments/DLV200010/address":
            return httpx.Response(200, json={"updated": True})
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client, idempotency_store=store)
            if should_post:
                res = await svc.update_address(
                    "DLV200010",
                    line1="Unit 1, Test Park",
                    landmark="Test Gate",
                    city="Bengaluru",
                    pincode="560038",
                )
                assert res == {"updated": True}
            else:
                with pytest.raises(ValidationFailedError, match=expected_msg):
                    await svc.update_address(
                        "DLV200010",
                        line1="Unit 1, Test Park",
                        landmark="Test Gate",
                        city="Bengaluru",
                        pincode="560038",
                    )

    asyncio.run(run())
    if should_post:
        assert seen_methods == [
            ("GET", "/v1/pincodes/560038"),
            ("POST", "/v1/shipments/DLV200010/address"),
        ]
    else:
        assert seen_methods == [("GET", "/v1/pincodes/560038")]


def test_update_address_explicit_skip_pincode_verification(tmp_path: Path):
    store = SQLiteIdempotencyStore(tmp_path / "skip_pin.db")
    seen_methods: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_methods.append((request.method, request.url.path))
        return httpx.Response(200, json={"updated": True})

    async def run():
        async with _make_client(handler) as client:
            svc = TMSService(client, idempotency_store=store)
            return await svc.update_address(
                "DLV200011",
                line1="Unit 2, Test Park",
                landmark="Test Gate",
                city="Bengaluru",
                pincode="560038",
                verify_pincode=False,
            )

    assert asyncio.run(run()) == {"updated": True}
    assert seen_methods == [("POST", "/v1/shipments/DLV200011/address")]


def test_operation_deadline_timeout_keeps_pending_and_reuses_key(tmp_path: Path):
    db_path = tmp_path / "deadline.db"
    store = SQLiteIdempotencyStore(db_path, lease_seconds=20.0)
    sent_keys: list[str | None] = []

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        sent_keys.append(request.headers.get("Idempotency-Key"))
        await asyncio.sleep(1.0)  # Exceeds 0.05s operation deadline
        return httpx.Response(200, json={"ok": True})

    async def run_timeout():
        async with _make_client(slow_handler, max_retries=0) as client:
            svc = TMSService(
                client,
                idempotency_store=store,
                operation_timeout_seconds=0.05,
            )
            with pytest.raises(TMSTimeoutError) as exc_info:
                await svc.opt_out("DLV300001", operation_id="deadline-op-1")
            assert exc_info.value.details["operation_id"] == "deadline-op-1"
            return exc_info.value.details["idempotency_key"]

    original_key = asyncio.run(run_timeout())
    after_timeout = store.get_operation("deadline-op-1")
    assert after_timeout is not None
    assert after_timeout.status == "pending"
    assert after_timeout.owner_id is None
    assert after_timeout.lease_expires_at is None
    assert after_timeout.idempotency_key == original_key
    assert after_timeout.error_summary is not None and "deadline" in after_timeout.error_summary.lower()

    # Recovery reuses the exact same persisted idempotency key.
    def fast_handler(request: httpx.Request) -> httpx.Response:
        sent_keys.append(request.headers.get("Idempotency-Key"))
        return httpx.Response(200, json={"opted_out": True})

    async def run_recover():
        async with _make_client(fast_handler, max_retries=0) as client:
            svc = TMSService(
                client,
                idempotency_store=store,
                operation_timeout_seconds=0.5,
            )
            return await svc.opt_out("DLV300001", operation_id="deadline-op-1")

    assert asyncio.run(run_recover()) == {"opted_out": True}
    assert sent_keys == [original_key, original_key]
    assert store.get_operation("deadline-op-1").status == "succeeded"


def test_lease_duration_must_exceed_operation_deadline_plus_buffer(tmp_path: Path):
    # Config validation
    with pytest.raises(ValueError, match="TMS_OPERATION_LEASE_SECONDS"):
        Settings(tms_operation_timeout_seconds=45.0, tms_operation_lease_seconds=50.0)

    # Default config satisfies 90s >= 45s + 15s
    defaults = Settings()
    assert defaults.tms_operation_timeout_seconds == 45.0
    assert defaults.tms_operation_lease_seconds == 90.0

    # TMSService validation
    short_store = SQLiteIdempotencyStore(tmp_path / "short_lease.db", lease_seconds=30.0)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    async def run():
        async with _make_client(handler) as client:
            with pytest.raises(ValueError, match="lease_seconds"):
                TMSService(
                    client,
                    idempotency_store=short_store,
                    operation_timeout_seconds=20.0,  # requires >= 35.0s lease
                )

    asyncio.run(run())


def test_old_owner_cannot_overwrite_or_clear_new_owners_lease(tmp_path: Path):
    db_path = tmp_path / "fencing.db"
    now = [datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)]
    payload = {"mode": "prepaid"}

    owner_old = SQLiteIdempotencyStore(
        db_path, lease_seconds=30.0, owner_id="owner-old", clock=lambda: now[0]
    )
    owner_new = SQLiteIdempotencyStore(
        db_path, lease_seconds=30.0, owner_id="owner-new", clock=lambda: now[0]
    )

    first = owner_old.claim_operation(
        operation_type="payment-mode",
        awb="DLV300002",
        payload=payload,
        operation_id="fence-op-1",
    )
    original_key = first.record.idempotency_key

    # Lease expires and owner-new takes over.
    now[0] = now[0] + timedelta(seconds=31)
    reclaimed = owner_new.claim_operation(
        operation_type="payment-mode",
        awb="DLV300002",
        payload=payload,
        operation_id="fence-op-1",
    )
    assert reclaimed.record.owner_id == "owner-new"
    assert reclaimed.record.idempotency_key == original_key

    # Stale owner-old attempts to mark succeeded, failed, uncertain, or release lease -> ALL blocked/no-op.
    with pytest.raises(TMSOperationInProgressError):
        owner_old.mark_succeeded("fence-op-1")
    with pytest.raises(TMSOperationInProgressError):
        owner_old.mark_failed("fence-op-1", "stale 4xx")
    with pytest.raises(TMSOperationInProgressError):
        owner_old.record_uncertain_error("fence-op-1", "stale timeout")
    owner_old.release_in_flight("fence-op-1")

    state = owner_new.get_operation("fence-op-1")
    assert state is not None
    assert state.status == "pending"
    assert state.owner_id == "owner-new"
    assert state.lease_expires_at is not None
    assert state.error_summary is None
    assert state.idempotency_key == original_key

    # Current owner can complete cleanly.
    finished = owner_new.mark_succeeded("fence-op-1")
    assert finished.status == "succeeded"
    assert finished.owner_id is None


def test_http_429_retains_pending_recoverable_and_reuses_key(tmp_path: Path):
    db_path = tmp_path / "rate_limit.db"
    store = SQLiteIdempotencyStore(db_path)
    sent_keys: list[str | None] = []

    def handler_429(request: httpx.Request) -> httpx.Response:
        sent_keys.append(request.headers.get("Idempotency-Key"))
        return httpx.Response(
            429,
            headers={"Retry-After": "120"},  # Exceeds max_retry_after -> fails fast with TMSRateLimitError
            json={"error": {"code": "RATE_LIMITED", "message": "Quota exceeded"}},
        )

    async def run_429():
        async with _make_client(handler_429, max_retries=1) as client:
            svc = TMSService(client, idempotency_store=store)
            with pytest.raises(TMSRateLimitError):
                await svc.confirm_rto("DLV300003", reason="Refused", operation_id="rto-429-op")

    asyncio.run(run_429())

    saved = store.get_operation("rto-429-op")
    assert saved is not None
    assert saved.status == "pending"  # Recoverable, NOT permanent `failed`
    assert saved.owner_id is None
    assert saved.error_summary is not None and "TMS_RATE_LIMITED" in saved.error_summary
    original_key = saved.idempotency_key

    # Retry later once quota recovers -> reuses exact same idempotency key and succeeds.
    def handler_ok(request: httpx.Request) -> httpx.Response:
        sent_keys.append(request.headers.get("Idempotency-Key"))
        return httpx.Response(200, json={"rto": True})

    async def run_ok():
        async with _make_client(handler_ok, max_retries=0) as client:
            svc = TMSService(client, idempotency_store=store)
            return await svc.confirm_rto("DLV300003", reason="Refused", operation_id="rto-429-op")

    assert asyncio.run(run_ok()) == {"rto": True}
    assert sent_keys == [original_key, original_key]
    assert store.get_operation("rto-429-op").status == "succeeded"
