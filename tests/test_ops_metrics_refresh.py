"""
Unit and HTTP tests for non-blocking background refresh of `/api/v1/ops/metrics`.

Covers:
1. Cold cache returns immediately with `metrics_available=False, refreshing=True` (no zero KPIs exposed as real).
2. Background refresh completes and populates accurate metrics + warms `ndrs:all` cache.
3. Warm cache returns immediately without spawning additional refreshes.
4. Expired cache returns previous valid metrics immediately (`stale=True, refreshing=True`) and triggers refresh.
5. Concurrent cold/stale requests start only ONE background refresh (single-flight).
6. TMS 429 (`TMSRateLimitError`) and 500 (`TMSServerError`) failures are handled safely without infinite retry loops.
7. Failed refresh after a prior success preserves previous complete metrics and `last_updated_at`.
8. Partial/incomplete pagination failure never stores or reports incomplete metrics as complete.
9. Tenant isolation across snapshots, refresh state, and failures (no cross-tenant leakage).
10. Explicit `force_refresh=True` (`?refresh=true`) restarts refresh after failure.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from app.integrations.idempotency_store import SQLiteIdempotencyStore
from app.integrations.tms_exceptions import TMSRateLimitError, TMSServerError
from app.main import create_app
from app.models.conversation import ConversationStatus
from app.models.ndr import NDRReasonCode
from app.routers.ops import get_ops_metrics_service
from app.services.conversation_store import SQLiteConversationStore
from app.services.ops_service import (
    OpsMetricsSnapshotStore,
    OpsService,
    OpsTTLCache,
    compute_tenant_id,
)


def _sample_ndr_page_1() -> dict[str, Any]:
    return {
        "data": [
            {
                "ndr_id": "NDR1",
                "awb": "AWB_RESCUED",
                "reason_code": "FUTURE_DELIVERY_REQUESTED",
                "brand": "boAt",
                "payment_mode": "COD",
            },
            {
                "ndr_id": "NDR2",
                "awb": "AWB_PENDING_PAY",
                "reason_code": "COD_NOT_READY",
                "brand": "Plum",
                "payment_mode": "PREPAID_PENDING",
            },
        ],
        "next_page": 2,
    }


def _sample_ndr_page_2() -> dict[str, Any]:
    return {
        "data": [
            {
                "ndr_id": "NDR3",
                "awb": "AWB_RTO",
                "reason_code": "CUSTOMER_REFUSED",
                "brand": "boAt",
                "payment_mode": "COD",
            },
        ],
        "next_page": None,
    }


def _seed_stores(tmp_path: Path) -> tuple[SQLiteConversationStore, SQLiteIdempotencyStore]:
    conv_store = SQLiteConversationStore(tmp_path / "convs.db")
    ops_store = SQLiteIdempotencyStore(tmp_path / "ops.db", lease_seconds=90.0)

    conv_store.create_conversation(
        conversation_id="conv-pending",
        awb="AWB_PENDING_PAY",
        ndr_reason=NDRReasonCode.COD_NOT_READY,
        conversation_status=ConversationStatus.ACTIVE,
        structured_outcome={"workflow_stage": "collecting", "payment_mode": "PREPAID_PENDING"},
    )
    c1 = ops_store.claim_operation(
        operation_type="reattempt",
        awb="AWB_RESCUED",
        payload={"date": "2026-12-24", "slot": "morning"},
        operation_id="op-rescued",
    )
    ops_store.mark_succeeded(c1.record.operation_id, expected_owner_id=ops_store.owner_id)
    c2 = ops_store.claim_operation(
        operation_type="rto",
        awb="AWB_RTO",
        payload={"reason": "Customer refused"},
        operation_id="op-rto",
    )
    ops_store.mark_succeeded(c2.record.operation_id, expected_owner_id=ops_store.owner_id)
    return conv_store, ops_store


def _make_service(
    conv_store: SQLiteConversationStore,
    ops_store: SQLiteIdempotencyStore,
    cache: OpsTTLCache,
    snapshots: OpsMetricsSnapshotStore,
    *,
    api_key: str,
    bg_factory: Any,
) -> OpsService:
    return OpsService(
        tms_service=None,
        conversation_store=conv_store,
        idempotency_store=ops_store,
        cache=cache,
        tenant_id=compute_tenant_id(api_key),
        snapshot_store=snapshots,
        background_refresh_factory=bg_factory,
    )


async def _wait_until_idle(snapshots: OpsMetricsSnapshotStore, tenant_id: str, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        snap, _ = snapshots.get_snapshot(tenant_id)
        if not snap["refreshing"]:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for background refresh task to finish.")


def test_cold_cache_returns_refreshing_then_populates(tmp_path: Path) -> None:
    async def _run() -> None:
        now = 100.0
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0, clock=lambda: now)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0, clock=lambda: now)
        tenant_key = "TENANT_A_SECRET_KEY"
        tenant_id = compute_tenant_id(tenant_key)

        release = asyncio.Event()
        calls = 0

        async def _bg_fetch() -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            await release.wait()
            return [_sample_ndr_page_1(), _sample_ndr_page_2()]

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_bg_fetch
        )

        # 1. Cold cache returns immediately with explicit refreshing state (not fake zeros).
        cold = await svc.get_metrics()
        assert cold.metrics_available is False
        assert cold.refreshing is True
        assert cold.stale is False
        assert cold.cached is False
        assert cold.last_updated_at is None
        assert cold.refresh_failed is False
        assert cold.total_ndrs == 0
        assert cold.pending_conversations == 0
        assert cold.uncertain_operations == 0
        await asyncio.sleep(0)
        assert calls == 1

        # 2. Let background refresh complete; verify complete metrics and warm `ndrs:all` cache.
        release.set()
        await _wait_until_idle(snapshots, tenant_id)

        warm = await svc.get_metrics()
        assert warm.metrics_available is True
        assert warm.refreshing is False
        assert warm.stale is False
        assert warm.cached is True
        assert warm.last_updated_at is not None
        assert warm.refresh_failed is False
        assert warm.total_ndrs == 3
        assert warm.rescued_shipments == 1
        assert warm.prepaid_pending_shipments == 1
        assert warm.rto_confirmations == 1
        assert warm.pending_conversations == 1
        assert warm.rescue_rate == pytest.approx(1 / 3, abs=0.0002)
        assert calls == 1

        hit, cached_ndrs = cache.get(tenant_id, "ndrs:all")
        assert hit is True
        assert len(cached_ndrs) == 3

        # 3. Warm cache call returns immediately without triggering another refresh.
        warm2 = await svc.get_metrics()
        assert warm2.metrics_available is True
        assert warm2.refreshing is False
        assert warm2.last_updated_at == warm.last_updated_at
        assert calls == 1

    asyncio.run(_run())


def test_expired_cache_serves_stale_and_refreshes_once(tmp_path: Path) -> None:
    async def _run() -> None:
        now = 100.0
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0, clock=lambda: now)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0, clock=lambda: now)
        tenant_key = "TENANT_EXPIRE_KEY"
        tenant_id = compute_tenant_id(tenant_key)

        calls = 0
        release_second = asyncio.Event()

        async def _bg_fetch() -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return [_sample_ndr_page_1()]
            await release_second.wait()
            return [_sample_ndr_page_1(), _sample_ndr_page_2()]

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_bg_fetch
        )

        # Populate initial snapshot.
        await svc.get_metrics()
        await _wait_until_idle(snapshots, tenant_id)
        initial = await svc.get_metrics()
        assert initial.total_ndrs == 2
        assert initial.stale is False
        assert calls == 1

        # Advance clock past TTL (20s).
        now = 125.0
        results = await asyncio.gather(*[svc.get_metrics() for _ in range(8)])
        assert calls == 2
        for res in results:
            assert res.metrics_available is True
            assert res.stale is True
            assert res.refreshing is True
            assert res.total_ndrs == 2
            assert res.last_updated_at == initial.last_updated_at

        release_second.set()
        await _wait_until_idle(snapshots, tenant_id)

        updated = await svc.get_metrics()
        assert updated.metrics_available is True
        assert updated.stale is False
        assert updated.refreshing is False
        assert updated.total_ndrs == 3

    asyncio.run(_run())


def test_concurrent_cold_requests_start_only_one_refresh(tmp_path: Path) -> None:
    async def _run() -> None:
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0)
        tenant_key = "TENANT_SINGLEFLIGHT_KEY"
        tenant_id = compute_tenant_id(tenant_key)

        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def _bg_fetch() -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return [_sample_ndr_page_1(), _sample_ndr_page_2()]

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_bg_fetch
        )

        responses = await asyncio.gather(*[svc.get_metrics() for _ in range(10)])
        assert started.is_set()
        assert calls == 1
        assert all(r.metrics_available is False and r.refreshing is True for r in responses)

        # Even force_refresh while already running must NOT start a second task.
        forced = await svc.get_metrics(force_refresh=True)
        assert forced.refreshing is True
        assert calls == 1

        release.set()
        await _wait_until_idle(snapshots, tenant_id)

        final = await svc.get_metrics()
        assert final.metrics_available is True
        assert final.total_ndrs == 3
        assert calls == 1

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (TMSRateLimitError("Rate limited by TMS", retry_after=30.0), "TMS_RATE_LIMITED"),
        (TMSServerError("Upstream 500 error", upstream_status=500), "TMS_UPSTREAM_500"),
    ],
)
def test_tms_429_and_500_cold_failure_stops_auto_retry_until_forced(
    tmp_path: Path,
    exc: Exception,
    expected_code: str,
) -> None:
    async def _run() -> None:
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0)
        tenant_key = f"TENANT_FAIL_{expected_code}"
        tenant_id = compute_tenant_id(tenant_key)

        calls = 0

        async def _bg_fetch() -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise exc
            return [_sample_ndr_page_1()]

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_bg_fetch
        )

        # First call triggers background fetch which fails.
        await svc.get_metrics()
        await _wait_until_idle(snapshots, tenant_id)

        failed = await svc.get_metrics()
        assert failed.metrics_available is False
        assert failed.refreshing is False
        assert failed.refresh_failed is True
        assert failed.refresh_error_category == expected_code
        assert failed.total_ndrs == 0
        # Must NOT auto-retry in an infinite loop on subsequent polls.
        assert calls == 1

        failed_again = await svc.get_metrics()
        assert failed_again.refresh_failed is True
        assert calls == 1

        # Explicit force_refresh=True restarts the fetch and succeeds.
        forced = await svc.get_metrics(force_refresh=True)
        assert forced.refreshing is True
        await _wait_until_idle(snapshots, tenant_id)
        assert calls == 2

        recovered = await svc.get_metrics()
        assert recovered.metrics_available is True
        assert recovered.refresh_failed is False
        assert recovered.refresh_error_category is None
        assert recovered.total_ndrs == 2

    asyncio.run(_run())


def test_failed_refresh_preserves_previous_valid_metrics_and_timestamp(tmp_path: Path) -> None:
    async def _run() -> None:
        now = 200.0
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0, clock=lambda: now)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0, clock=lambda: now)
        tenant_key = "TENANT_PRESERVE_KEY"
        tenant_id = compute_tenant_id(tenant_key)

        calls = 0

        async def _bg_fetch() -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return [_sample_ndr_page_1(), _sample_ndr_page_2()]
            raise TMSServerError("Temporary outage", upstream_status=503)

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_bg_fetch
        )

        # Initial valid snapshot.
        await svc.get_metrics()
        await _wait_until_idle(snapshots, tenant_id)
        good = await svc.get_metrics()
        assert good.metrics_available is True
        assert good.total_ndrs == 3
        original_ts = good.last_updated_at

        # Expire cache and trigger refresh that fails.
        now = 230.0
        await svc.get_metrics()
        await _wait_until_idle(snapshots, tenant_id)

        after_fail = await svc.get_metrics()
        assert after_fail.metrics_available is True
        assert after_fail.refreshing is False
        assert after_fail.stale is True
        assert after_fail.refresh_failed is True
        assert after_fail.refresh_error_category == "TMS_UPSTREAM_503"
        assert after_fail.last_updated_at == original_ts
        assert after_fail.total_ndrs == 3
        assert after_fail.rescued_shipments == 1
        assert calls == 2

        # Subsequent non-forced poll must NOT hammer TMS again.
        await svc.get_metrics()
        assert calls == 2

    asyncio.run(_run())


def test_partial_pagination_failure_never_reports_incomplete_metrics(tmp_path: Path) -> None:
    async def _run() -> None:
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0)
        tenant_key = "TENANT_PARTIAL_KEY"
        tenant_id = compute_tenant_id(tenant_key)

        async def _partial_fail_fetch() -> list[dict[str, Any]]:
            # Simulate page 1 fetched, page 2 fails mid-pagination inside get_all_ndrs().
            _ = _sample_ndr_page_1()
            raise TMSServerError("Page 2 failed", upstream_status=500)

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_partial_fail_fetch
        )

        await svc.get_metrics()
        await _wait_until_idle(snapshots, tenant_id)

        res = await svc.get_metrics()
        assert res.metrics_available is False
        assert res.refresh_failed is True
        assert res.total_ndrs == 0
        hit, _ = cache.get(tenant_id, "ndrs:all")
        assert hit is False

    asyncio.run(_run())


def test_tenant_snapshot_and_refresh_state_isolation(tmp_path: Path) -> None:
    async def _run() -> None:
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0)

        key_a = "TENANT_A_UNIQUE_SECRET"
        key_b = "TENANT_B_UNIQUE_SECRET"
        id_a = compute_tenant_id(key_a)
        id_b = compute_tenant_id(key_b)

        async def _fetch_a() -> list[dict[str, Any]]:
            return [_sample_ndr_page_1(), _sample_ndr_page_2()]

        async def _fetch_b() -> list[dict[str, Any]]:
            raise TMSRateLimitError("Tenant B throttled", retry_after=10.0)

        svc_a = _make_service(conv_store, ops_store, cache, snapshots, api_key=key_a, bg_factory=_fetch_a)
        svc_b = _make_service(conv_store, ops_store, cache, snapshots, api_key=key_b, bg_factory=_fetch_b)

        await svc_a.get_metrics()
        await svc_b.get_metrics()
        await _wait_until_idle(snapshots, id_a)
        await _wait_until_idle(snapshots, id_b)

        res_a = await svc_a.get_metrics()
        res_b = await svc_b.get_metrics()

        assert res_a.metrics_available is True
        assert res_a.total_ndrs == 3
        assert res_a.refresh_failed is False

        assert res_b.metrics_available is False
        assert res_b.total_ndrs == 0
        assert res_b.refresh_failed is True
        assert res_b.refresh_error_category == "TMS_RATE_LIMITED"

        # Raw API keys must never be stored in snapshot store keys.
        assert key_a not in repr(snapshots._states)
        assert key_b not in repr(snapshots._states)

    asyncio.run(_run())


def test_http_metrics_endpoint_refresh_query_param(tmp_path: Path) -> None:
    conv_store, ops_store = _seed_stores(tmp_path)
    cache = OpsTTLCache(ttl_seconds=20.0)
    snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0)
    calls = 0

    async def _bg_fetch() -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return [_sample_ndr_page_1()]

    app = create_app()
    app.dependency_overrides[get_ops_metrics_service] = lambda: _make_service(
        conv_store,
        ops_store,
        cache,
        snapshots,
        api_key="HTTP_METRICS_SECRET_KEY",
        bg_factory=_bg_fetch,
    )

    with TestClient(app) as client:
        r1 = client.get("/api/v1/ops/metrics")
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["metrics_available"] is False
        assert body1["refreshing"] is True

        # Wait briefly for background task in TestClient's event loop to settle.
        r2 = client.get("/api/v1/ops/metrics?refresh=true")
        assert r2.status_code == 200
        body2 = r2.json()
        assert "metrics_available" in body2
        assert "refreshing" in body2
        assert "stale" in body2
        assert "last_updated_at" in body2
        assert "refresh_failed" in body2
        assert "refresh_error_category" in body2
