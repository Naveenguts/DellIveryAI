"""
Unit and HTTP tests for non-blocking background refresh of `GET /api/v1/ops/ndrs`.

Covers:
1. Cold NDR cache returns immediately (`data_available=False, refreshing=True, items=[]`).
2. Background refresh completion populates NDRs and shares snapshot with `get_metrics()`.
3. Warm cache returns immediately without triggering another refresh.
4. Stale/expired cache returns previous valid NDRs immediately (`stale=True, refreshing=True`).
5. Single-flight concurrency (10 concurrent calls start only ONE background refresh).
6. Tenant isolation across snapshots, refresh state, and failures.
7. TMS 429 (`TMS_RATE_LIMITED`) and 500 (`TMS_UPSTREAM_500`) failures without infinite loops.
8. Failed refresh after prior success preserves previous valid NDRs and `last_updated_at`.
9. Partial pagination failure never exposes incomplete NDR records.
10. Search, reason/status/chat filters, non-PII search guard, and pagination after refresh.
11. HTTP endpoint `/api/v1/ops/ndrs?refresh=true` wiring and response schema.
"""

from __future__ import annotations

import asyncio
import json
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


def _page_1() -> dict[str, Any]:
    return {
        "data": [
            {
                "ndr_id": "NDR1",
                "awb": "AWB_RESCUED",
                "reason_code": "FUTURE_DELIVERY_REQUESTED",
                "brand": "boAt",
                "payment_mode": "COD",
                "customer": {"name": "SECRET NAME 1", "phone": "9876543210", "preferred_language": "en"},
                "address": {"line1": "11 SECRET STREET", "city": "Mumbai", "pincode": "400013"},
            },
            {
                "ndr_id": "NDR2",
                "awb": "AWB_PENDING_PAY",
                "reason_code": "COD_NOT_READY",
                "brand": "Plum",
                "payment_mode": "PREPAID_PENDING",
                "customer": {"name": "SECRET NAME 2", "phone": "9123456789", "preferred_language": "hi"},
                "address": {"line1": "22 SECRET LANE", "city": "Delhi", "pincode": "110016"},
            },
        ],
        "next_page": 2,
    }


def _page_2() -> dict[str, Any]:
    return {
        "data": [
            {
                "ndr_id": "NDR3",
                "awb": "AWB_RTO",
                "reason_code": "CUSTOMER_REFUSED",
                "brand": "boAt",
                "payment_mode": "COD",
                "customer": {"name": "SECRET NAME 3", "phone": "9000011111", "preferred_language": "en"},
                "address": {"line1": "33 SECRET ROAD", "city": "Chennai", "pincode": "600028"},
            },
        ],
        "next_page": None,
    }


def _seed_stores(tmp_path: Path) -> tuple[SQLiteConversationStore, SQLiteIdempotencyStore]:
    conv_store = SQLiteConversationStore(tmp_path / "convs.db")
    ops_store = SQLiteIdempotencyStore(tmp_path / "ops.db", lease_seconds=90.0)

    conv_store.create_conversation(
        conversation_id="conv-esc",
        awb="AWB_RTO",
        ndr_reason=NDRReasonCode.CUSTOMER_REFUSED,
        conversation_status=ConversationStatus.ESCALATED,
        structured_outcome={"workflow_stage": "collecting"},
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


async def _wait_until_idle(
    snapshots: OpsMetricsSnapshotStore,
    tenant_id: str,
    timeout: float = 2.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        snap, _ = snapshots.get_snapshot(tenant_id)
        if not snap["refreshing"]:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for background NDR refresh task to finish.")


def test_cold_ndr_cache_refreshes_and_shares_snapshot_with_metrics(tmp_path: Path) -> None:
    async def _run() -> None:
        now = 100.0
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0, clock=lambda: now)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0, clock=lambda: now)
        tenant_key = "NDR_TENANT_SHARED_KEY"
        tenant_id = compute_tenant_id(tenant_key)

        release = asyncio.Event()
        calls = 0

        async def _bg_fetch() -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            await release.wait()
            return [_page_1(), _page_2()]

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_bg_fetch
        )

        # 1. Cold NDR list returns immediately with explicit refreshing state.
        cold = await svc.list_ndrs(limit=2, offset=0)
        assert cold.data_available is False
        assert cold.refreshing is True
        assert cold.stale is False
        assert cold.cached is False
        assert cold.last_updated_at is None
        assert cold.total_matching == 0
        assert cold.items == []
        await asyncio.sleep(0)
        assert calls == 1

        # 2. Let background refresh complete; verify warm NDRs AND shared metrics use same scan.
        release.set()
        await _wait_until_idle(snapshots, tenant_id)

        warm = await svc.list_ndrs(limit=2, offset=0)
        assert warm.data_available is True
        assert warm.refreshing is False
        assert warm.stale is False
        assert warm.cached is True
        assert warm.last_updated_at is not None
        assert warm.total_matching == 3
        assert len(warm.items) == 2

        # Metrics reads the exact same complete snapshot with zero extra TMS calls.
        metrics = await svc.get_metrics()
        assert metrics.metrics_available is True
        assert metrics.total_ndrs == 3
        assert metrics.last_updated_at == warm.last_updated_at
        assert calls == 1

        # 3. Search, filters, pagination, and PII protection work after refresh.
        page2 = await svc.list_ndrs(limit=2, offset=2)
        assert page2.total_matching == 3
        assert len(page2.items) == 1

        assert (await svc.list_ndrs(reason_code="COD_NOT_READY")).total_matching == 1
        assert (await svc.list_ndrs(brand="boAt")).total_matching == 2
        assert (await svc.list_ndrs(shipment_status="RESCHEDULED")).total_matching == 1
        assert (await svc.list_ndrs(conversation_status=ConversationStatus.ESCALATED)).total_matching == 1
        assert (await svc.list_ndrs(q="Chennai")).total_matching == 1
        # Must NOT match or expose PII.
        assert (await svc.list_ndrs(q="9876543210")).total_matching == 0
        assert (await svc.list_ndrs(q="SECRET STREET")).total_matching == 0
        serialized = json.dumps(warm.model_dump(mode="json"))
        for forbidden in ("9876543210", "SECRET NAME", "SECRET STREET", tenant_key):
            assert forbidden not in serialized

    asyncio.run(_run())


def test_ndr_single_flight_concurrent_requests(tmp_path: Path) -> None:
    async def _run() -> None:
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0)
        tenant_key = "NDR_SINGLEFLIGHT_KEY"
        tenant_id = compute_tenant_id(tenant_key)

        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def _bg_fetch() -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return [_page_1(), _page_2()]

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_bg_fetch
        )

        responses = await asyncio.gather(*[svc.list_ndrs() for _ in range(10)])
        assert started.is_set()
        assert calls == 1
        assert all(r.data_available is False and r.refreshing is True for r in responses)

        # Even force_refresh while running must NOT spawn a duplicate scan.
        forced = await svc.list_ndrs(force_refresh=True)
        assert forced.refreshing is True
        assert calls == 1

        release.set()
        await _wait_until_idle(snapshots, tenant_id)

        done = await svc.list_ndrs()
        assert done.data_available is True
        assert done.total_matching == 3
        assert calls == 1

    asyncio.run(_run())


def test_ndr_expired_cache_serves_stale_and_preserves_on_failure(tmp_path: Path) -> None:
    async def _run() -> None:
        now = 100.0
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0, clock=lambda: now)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0, clock=lambda: now)
        tenant_key = "NDR_STALE_PRESERVE_KEY"
        tenant_id = compute_tenant_id(tenant_key)

        calls = 0

        async def _bg_fetch() -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return [_page_1(), _page_2()]
            raise TMSServerError("Temporary outage", upstream_status=503)

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_bg_fetch
        )

        await svc.list_ndrs()
        await _wait_until_idle(snapshots, tenant_id)
        good = await svc.list_ndrs()
        assert good.data_available is True
        assert good.stale is False
        assert good.total_matching == 3
        original_ts = good.last_updated_at

        # Expire snapshot; stale data must be returned immediately while refresh runs.
        now = 130.0
        stale = await svc.list_ndrs()
        assert stale.data_available is True
        assert stale.stale is True
        assert stale.refreshing is True
        assert stale.total_matching == 3
        assert stale.last_updated_at == original_ts

        await _wait_until_idle(snapshots, tenant_id)
        after_fail = await svc.list_ndrs()
        assert after_fail.data_available is True
        assert after_fail.refreshing is False
        assert after_fail.stale is True
        assert after_fail.refresh_failed is True
        assert after_fail.refresh_error_category == "TMS_UPSTREAM_503"
        assert after_fail.total_matching == 3
        assert after_fail.last_updated_at == original_ts
        assert calls == 2

        # Must NOT auto-retry infinitely on subsequent polls.
        await svc.list_ndrs()
        assert calls == 2

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (TMSRateLimitError("Rate limited", retry_after=20.0), "TMS_RATE_LIMITED"),
        (TMSServerError("Upstream 500", upstream_status=500), "TMS_UPSTREAM_500"),
    ],
)
def test_ndr_429_and_500_cold_failure_stops_auto_retry_until_forced(
    tmp_path: Path,
    exc: Exception,
    expected_code: str,
) -> None:
    async def _run() -> None:
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0)
        tenant_key = f"NDR_FAIL_{expected_code}"
        tenant_id = compute_tenant_id(tenant_key)

        calls = 0

        async def _bg_fetch() -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise exc
            return [_page_1()]

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_bg_fetch
        )

        await svc.list_ndrs()
        await _wait_until_idle(snapshots, tenant_id)

        failed = await svc.list_ndrs()
        assert failed.data_available is False
        assert failed.refreshing is False
        assert failed.refresh_failed is True
        assert failed.refresh_error_category == expected_code
        assert failed.total_matching == 0
        assert failed.items == []
        assert calls == 1

        # No automatic retry loop.
        await svc.list_ndrs()
        assert calls == 1

        # Explicit refresh restarts and succeeds.
        forced = await svc.list_ndrs(force_refresh=True)
        assert forced.refreshing is True
        await _wait_until_idle(snapshots, tenant_id)
        assert calls == 2

        recovered = await svc.list_ndrs()
        assert recovered.data_available is True
        assert recovered.refresh_failed is False
        assert recovered.total_matching == 2

    asyncio.run(_run())


def test_ndr_partial_pagination_failure_never_exposes_incomplete_records(tmp_path: Path) -> None:
    async def _run() -> None:
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0)
        tenant_key = "NDR_PARTIAL_KEY"
        tenant_id = compute_tenant_id(tenant_key)

        async def _partial_fail() -> list[dict[str, Any]]:
            _ = _page_1()
            raise TMSServerError("Page 2 failed", upstream_status=500)

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_partial_fail
        )

        await svc.list_ndrs()
        await _wait_until_idle(snapshots, tenant_id)

        res = await svc.list_ndrs()
        assert res.data_available is False
        assert res.refresh_failed is True
        assert res.total_matching == 0
        assert res.items == []
        hit, _ = cache.get(tenant_id, "ndrs:all")
        assert hit is False

    asyncio.run(_run())


def test_ndr_tenant_isolation(tmp_path: Path) -> None:
    async def _run() -> None:
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0)

        key_a = "NDR_SECRET_TENANT_A"
        key_b = "NDR_SECRET_TENANT_B"

        async def _fetch_a() -> list[dict[str, Any]]:
            return [_page_1(), _page_2()]

        async def _fetch_b() -> list[dict[str, Any]]:
            raise TMSRateLimitError("Tenant B throttled", retry_after=15.0)

        svc_a = _make_service(conv_store, ops_store, cache, snapshots, api_key=key_a, bg_factory=_fetch_a)
        svc_b = _make_service(conv_store, ops_store, cache, snapshots, api_key=key_b, bg_factory=_fetch_b)

        await svc_a.list_ndrs()
        await svc_b.list_ndrs()
        await _wait_until_idle(snapshots, compute_tenant_id(key_a))
        await _wait_until_idle(snapshots, compute_tenant_id(key_b))

        res_a = await svc_a.list_ndrs()
        res_b = await svc_b.list_ndrs()

        assert res_a.data_available is True
        assert res_a.total_matching == 3
        assert res_b.data_available is False
        assert res_b.refresh_failed is True
        assert res_b.refresh_error_category == "TMS_RATE_LIMITED"
        assert key_a not in repr(snapshots._states)
        assert key_b not in repr(snapshots._states)

    asyncio.run(_run())


def test_http_ndrs_endpoint_refresh_query_param(tmp_path: Path) -> None:
    conv_store, ops_store = _seed_stores(tmp_path)
    cache = OpsTTLCache(ttl_seconds=20.0)
    snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0)

    async def _bg_fetch() -> list[dict[str, Any]]:
        return [_page_1()]

    app = create_app()
    app.dependency_overrides[get_ops_metrics_service] = lambda: _make_service(
        conv_store,
        ops_store,
        cache,
        snapshots,
        api_key="HTTP_NDRS_SECRET_KEY",
        bg_factory=_bg_fetch,
    )

    with TestClient(app) as client:
        r1 = client.get("/api/v1/ops/ndrs", params={"limit": 20, "offset": 0})
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["data_available"] is False
        assert body1["refreshing"] is True
        assert body1["items"] == []

        r2 = client.get("/api/v1/ops/ndrs", params={"refresh": "true", "limit": 20})
        assert r2.status_code == 200
        body2 = r2.json()
        for field in (
            "data_available",
            "refreshing",
            "stale",
            "last_updated_at",
            "refresh_failed",
            "refresh_error_category",
        ):
            assert field in body2


def test_list_ndrs_uses_single_bulk_conversation_query_not_n_plus_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test: serving 2,000+ cached NDRs must NOT call get_latest_by_awb() per row."""
    async def _run() -> None:
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0)
        tenant_key = "NDR_BULK_QUERY_KEY"
        tenant_id = compute_tenant_id(tenant_key)

        big_page = {
            "data": [
                {
                    "ndr_id": f"NDR{i}",
                    "awb": f"AWB_{i:04d}",
                    "reason_code": "ADDRESS_ISSUE",
                    "brand": "boAt",
                    "payment_mode": "COD",
                    "address": {"city": "Mumbai", "pincode": "400013"},
                }
                for i in range(200)
            ],
            "next_page": None,
        }
        calls = 0

        async def _bg_fetch() -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            return [big_page]

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_bg_fetch
        )

        # Dashboard triggers the single background refresh first.
        cold_metrics = await svc.get_metrics()
        assert cold_metrics.metrics_available is False
        assert cold_metrics.refreshing is True
        await _wait_until_idle(snapshots, tenant_id)
        assert calls == 1

        def _forbid_n_plus_one(_awb: str) -> None:
            raise AssertionError("list_ndrs() must not issue per-AWB get_latest_by_awb() queries!")

        monkeypatch.setattr(conv_store, "get_latest_by_awb", _forbid_n_plus_one)

        res = await svc.list_ndrs(limit=20, offset=0)
        assert res.data_available is True
        assert res.total_matching == 200
        assert len(res.items) == 20
        assert calls == 1

    asyncio.run(_run())


def test_metrics_refresh_completes_then_ndrs_serves_same_snapshot_even_while_stale_refresh_runs(
    tmp_path: Path,
) -> None:
    """
    Reproduce exact Dashboard -> NDR Management sequence:
    1. Dashboard refresh completes and commits snapshot.
    2. Snapshot becomes stale and a new refresh starts running.
    3. NDR Management immediately serves the previous valid snapshot without starting a second refresh.
    """
    async def _run() -> None:
        now = 100.0
        conv_store, ops_store = _seed_stores(tmp_path)
        cache = OpsTTLCache(ttl_seconds=20.0, clock=lambda: now)
        snapshots = OpsMetricsSnapshotStore(ttl_seconds=20.0, clock=lambda: now)
        tenant_key = "SHARED_DASH_NDR_KEY"
        tenant_id = compute_tenant_id(tenant_key)

        calls = 0
        release_second = asyncio.Event()

        async def _bg_fetch() -> list[dict[str, Any]]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return [_page_1(), _page_2()]
            await release_second.wait()
            return [_page_1(), _page_2()]

        svc = _make_service(
            conv_store, ops_store, cache, snapshots, api_key=tenant_key, bg_factory=_bg_fetch
        )

        # Dashboard triggers & finishes first snapshot.
        await svc.get_metrics()
        await _wait_until_idle(snapshots, tenant_id)
        dash = await svc.get_metrics()
        assert dash.metrics_available is True
        assert dash.total_ndrs == 3
        assert calls == 1

        # Snapshot expires; Dashboard triggers a second in-flight refresh.
        now = 130.0
        dash_stale = await svc.get_metrics()
        assert dash_stale.metrics_available is True
        assert dash_stale.stale is True
        assert dash_stale.refreshing is True
        await asyncio.sleep(0)
        assert calls == 2

        # NDR Management MUST return the valid snapshot immediately and NOT start a 3rd refresh.
        ndr_resp = await svc.list_ndrs(limit=5, offset=0)
        assert ndr_resp.data_available is True
        assert ndr_resp.stale is True
        assert ndr_resp.refreshing is True
        assert ndr_resp.last_updated_at == dash.last_updated_at
        assert ndr_resp.total_matching == 3
        assert len(ndr_resp.items) == 3
        assert calls == 2

        release_second.set()
        await _wait_until_idle(snapshots, tenant_id)

    asyncio.run(_run())
