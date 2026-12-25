"""
Targeted unit tests for the three backend audit improvements:
1. Dedicated configurable `OPS_SNAPSHOT_TTL_SECONDS` (default 180s, bounds 30..3600s)
   keeping `OPS_CACHE_TTL_SECONDS` (20s, bounds 15..30s) separate.
2. `OpsMetricsSnapshotStore` behavior at 180s TTL (fresh reuse, expiry, single-flight
   concurrency, stale-while-refreshing, failed-refresh preservation, tenant isolation,
   and `force_refresh=True` via `OpsService.get_metrics()`).
3. `get_conversation_store(db_path)` caching keyed by resolved path (single
   `_init_schema()` per path, isolated instances across DB paths, cache clearing,
   and SQLite PRAGMAs preserved).

All TMS operations are mocked. Zero live TMS requests and zero LLM calls.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.config import Settings, get_settings
from app.integrations.idempotency_store import SQLiteIdempotencyStore
from app.models.conversation import ConversationStatus
from app.models.ndr import NDRReasonCode
from app.services.conversation_store import (
    SQLiteConversationStore,
    clear_conversation_store_cache,
    get_conversation_store,
)
from app.services.ops_service import (
    OpsMetricsSnapshotStore,
    OpsService,
    OpsTTLCache,
    get_ops_metrics_snapshot_store,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _StubTMSService:
    """Minimal mocked TMS service returning paginated NDR envelopes."""

    def __init__(self, pages: list[dict]) -> None:
        self.pages = pages
        self.fetch_calls = 0

    async def get_all_ndrs(self) -> list[dict]:
        self.fetch_calls += 1
        return list(self.pages)


# ---------------------------------------------------------------------------
# Task 2: OPS_SNAPSHOT_TTL_SECONDS configuration validation
# ---------------------------------------------------------------------------


def test_settings_ops_snapshot_ttl_defaults_and_separation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPS_SNAPSHOT_TTL_SECONDS", raising=False)
    monkeypatch.delenv("OPS_CACHE_TTL_SECONDS", raising=False)
    cfg = Settings()
    assert cfg.ops_snapshot_ttl_seconds == 180.0
    assert cfg.ops_cache_ttl_seconds == 20.0


@pytest.mark.parametrize("value", [30.0, 180.0, 3600.0])
def test_settings_ops_snapshot_ttl_accepts_valid_bounds(value: float) -> None:
    cfg = Settings(ops_snapshot_ttl_seconds=value)
    assert cfg.ops_snapshot_ttl_seconds == value


@pytest.mark.parametrize("value", [29.9, 0.0, -10.0, 3600.1, float("nan"), float("inf")])
def test_settings_ops_snapshot_ttl_rejects_invalid_values(value: float) -> None:
    with pytest.raises(ValueError, match="OPS_SNAPSHOT_TTL_SECONDS"):
        Settings(ops_snapshot_ttl_seconds=value)


def test_settings_ops_cache_ttl_keeps_existing_bounds() -> None:
    assert Settings(ops_cache_ttl_seconds=15.0).ops_cache_ttl_seconds == 15.0
    assert Settings(ops_cache_ttl_seconds=30.0).ops_cache_ttl_seconds == 30.0
    with pytest.raises(ValueError, match="OPS_CACHE_TTL_SECONDS"):
        Settings(ops_cache_ttl_seconds=31.0)
    with pytest.raises(ValueError, match="OPS_CACHE_TTL_SECONDS"):
        Settings(ops_cache_ttl_seconds=14.9)


def test_get_ops_metrics_snapshot_store_uses_snapshot_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    get_settings.cache_clear()
    get_ops_metrics_snapshot_store.cache_clear()
    monkeypatch.setenv("OPS_SNAPSHOT_TTL_SECONDS", "240")
    try:
        store = get_ops_metrics_snapshot_store()
        assert store._ttl_seconds == 240.0
    finally:
        get_settings.cache_clear()
        get_ops_metrics_snapshot_store.cache_clear()


# ---------------------------------------------------------------------------
# Task 2: OpsMetricsSnapshotStore lifecycle with 180s TTL
# ---------------------------------------------------------------------------


def test_snapshot_store_freshness_expiry_and_failure_preservation() -> None:
    clock = _FakeClock()
    store = OpsMetricsSnapshotStore(ttl_seconds=180.0, clock=clock)

    # Initial cold state is expired and empty.
    snap, expired = store.get_snapshot("tenant-a")
    assert expired is True
    assert snap["ndrs"] is None

    # First refresh commits complete snapshot.
    assert store.try_start_refresh("tenant-a") is True
    # Concurrent caller blocked by single-flight slot.
    assert store.try_start_refresh("tenant-a") is False
    # Other tenant is isolated and can refresh independently.
    assert store.try_start_refresh("tenant-b") is True

    sample_ndrs = [{"awb": "DLV14F0100001", "reason_code": "CUSTOMER_NOT_REACHABLE"}]
    store.complete_refresh("tenant-a", sample_ndrs)
    first_updated_at = store.get_snapshot("tenant-a")[0]["last_updated_at"]
    assert first_updated_at is not None

    # Fresh throughout 0..179s.
    clock.advance(179.0)
    snap, expired = store.get_snapshot("tenant-a")
    assert expired is False
    assert snap["ndrs"] == sample_ndrs

    # Tenant B still refreshing, has no data from tenant A.
    snap_b, expired_b = store.get_snapshot("tenant-b")
    assert expired_b is True
    assert snap_b["ndrs"] is None
    assert snap_b["refreshing"] is True

    # Expires at >= 180s.
    clock.advance(1.0)
    snap, expired = store.get_snapshot("tenant-a")
    assert expired is True
    assert snap["ndrs"] == sample_ndrs  # stale snapshot remains available

    # Starting refresh marks refreshing=True while preserving stale snapshot.
    assert store.try_start_refresh("tenant-a") is True
    snap, _ = store.get_snapshot("tenant-a")
    assert snap["refreshing"] is True
    assert snap["ndrs"] == sample_ndrs

    # Failing refresh keeps prior valid snapshot and original timestamp intact.
    store.fail_refresh("tenant-a", "TMS_RATE_LIMITED")
    snap, expired = store.get_snapshot("tenant-a")
    assert expired is True
    assert snap["refreshing"] is False
    assert snap["refresh_failed"] is True
    assert snap["refresh_error_category"] == "TMS_RATE_LIMITED"
    assert snap["ndrs"] == sample_ndrs
    assert snap["last_updated_at"] == first_updated_at


def test_ops_service_snapshot_reuses_within_180s_and_honors_force_refresh(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        clock = _FakeClock()
        snapshot_store = OpsMetricsSnapshotStore(ttl_seconds=180.0, clock=clock)
        tms = _StubTMSService(
            pages=[
                {
                    "data": [
                        {
                            "awb": "DLV14F0100100",
                            "brand": "Acme",
                            "reason_code": "CUSTOMER_NOT_REACHABLE",
                            "status": "NDR",
                            "address": {"city": "Mumbai"},
                        }
                    ]
                }
            ]
        )
        conv_store = SQLiteConversationStore(tmp_path / "conv.db")
        idem_store = SQLiteIdempotencyStore(tmp_path / "ops.db")
        async def _bg_fetch() -> list[dict]:
            return await tms.get_all_ndrs()

        service = OpsService(
            tms_service=tms,  # type: ignore[arg-type]
            conversation_store=conv_store,
            idempotency_store=idem_store,
            cache=OpsTTLCache(ttl_seconds=20.0, clock=clock),
            tenant_id="tenant-test-1",
            snapshot_store=snapshot_store,
            background_refresh_factory=_bg_fetch,
        )

        # Cold call schedules background refresh without blocking.
        cold = await service.get_metrics()
        assert cold.refreshing is True
        assert cold.metrics_available is False
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert tms.fetch_calls == 1

        # Fresh snapshot reused after 120s (beyond old 20s TTL, within new 180s TTL).
        clock.advance(120.0)
        warm = await service.get_metrics()
        assert warm.metrics_available is True
        assert warm.stale is False
        assert warm.refreshing is False
        assert warm.total_ndrs == 1
        assert tms.fetch_calls == 1

        # force_refresh=True triggers a background refresh even while snapshot is fresh.
        forced = await service.get_metrics(force_refresh=True)
        assert forced.refreshing is True
        assert forced.metrics_available is True
        assert forced.total_ndrs == 1  # stale data stays visible
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert tms.fetch_calls == 2

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Task 3: SQLiteConversationStore caching by resolved path
# ---------------------------------------------------------------------------


def test_get_conversation_store_caches_per_resolved_path_and_inits_once(tmp_path: Path) -> None:
    clear_conversation_store_cache()
    db_file = tmp_path / "sub" / "conversations.db"
    equivalent_path = tmp_path / "sub" / ".." / "sub" / "conversations.db"

    init_calls = 0
    original_init_schema = SQLiteConversationStore._init_schema

    def _counting_init_schema(self: SQLiteConversationStore) -> None:
        nonlocal init_calls
        init_calls += 1
        original_init_schema(self)

    try:
        with patch.object(SQLiteConversationStore, "_init_schema", _counting_init_schema):
            first = get_conversation_store(db_file)
            second = get_conversation_store(str(equivalent_path))
            assert first is second
            assert init_calls == 1

            # Separate DB path creates a separate, isolated instance.
            other_db = tmp_path / "other" / "conversations.db"
            other = get_conversation_store(other_db)
            assert other is not first
            assert init_calls == 2

        # Writes do not leak across distinct database paths.
        first.create_conversation(
            conversation_id="conv-a1",
            awb="DLV14F0100001",
            ndr_reason=NDRReasonCode.CUSTOMER_NOT_REACHABLE,
            conversation_status=ConversationStatus.ACTIVE,
            current_step="greeting",
        )
        assert first.get_conversation("conv-a1").conversation_id == "conv-a1"
        assert other.list_conversations(offset=0, limit=10)[1] == 0

        # WAL, foreign_keys, and busy_timeout PRAGMAs remain active.
        conn = first._connect()
        try:
            assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
            assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
            assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
        finally:
            conn.close()

        # Clearing cache creates a fresh instance on next lookup.
        clear_conversation_store_cache()
        reloaded = get_conversation_store(db_file)
        assert reloaded is not first
        assert reloaded.get_conversation("conv-a1").conversation_id == "conv-a1"
    finally:
        clear_conversation_store_cache()
