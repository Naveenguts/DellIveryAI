"""
Read-only Operations Service backing Phase 1 dashboard APIs (`/api/v1/ops/*`).

Guarantees:
- Reads live shipment/NDR data strictly via the existing `TMSService` (zero writes).
- Never silently substitutes local `ndr_events.jsonl` data for live TMS data.
- Protects the TMS 30 req/min rate limit with a thread-safe 15-30s in-memory TTL
  cache isolated strictly by tenant/API-key SHA-256 hash (raw keys never stored
  or logged).
- Strips customer phone numbers, names, full street addresses, API keys, and raw
  idempotency keys from all outputs.
- Computes conservative metrics:
  * `PREPAID_PENDING` is tracked separately, NEVER counted as completed payment.
  * `pending`/uncertain/failed writes are NEVER counted as successful rescues.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import logging
import re
from threading import RLock
import time
from typing import Any
from uuid import uuid4

from fastapi import Depends, status

from app.core.config import get_settings
from app.core.exceptions import AppError, NotFoundError, ValidationFailedError
from app.core.logging_config import redact_phone_numbers
from app.integrations.idempotency_store import (
    OperationRecord,
    SQLiteIdempotencyStore,
    get_idempotency_store,
)
from app.integrations.tms_client import DelliveryTMSClient
from app.integrations.tms_exceptions import (
    TMSConfigurationError,
    TMSError,
)
from app.models.conversation import (
    Conversation,
    ConversationStatus,
    CustomerLanguage,
    MessageSender,
)
from app.models.ndr import NDRReasonCode
from app.models.ops import (
    OpsActionResponse,
    OpsConversationListResponse,
    OpsConversationSummary,
    OpsMetricBreakdownItem,
    OpsMetricsResponse,
    OpsNDRItem,
    OpsNDRListResponse,
    OpsOperationSummary,
    OpsOperatorReplyResponse,
    OpsShipmentDetailResponse,
    OpsTimelineEntry,
    OpsTimelineResponse,
)
from app.services.conversation_store import SQLiteConversationStore, get_conversation_store
from app.services.tms_service import TMSService, build_tms_service

logger = logging.getLogger(__name__)

_ERROR_CODE_RE = re.compile(r"^\s*([A-Z][A-Z0-9_]{2,64})\b")
_ALLOWED_SHIPMENT_TL_KEYS = ("event", "type", "status", "reason", "reason_code", "timestamp", "at", "created_at", "note")

METRIC_DEFINITIONS: dict[str, str] = {
    "total_ndrs": "Distinct NDR shipment AWBs returned by the live TMS NDR feed.",
    "rescued_shipments": (
        "Distinct NDR AWBs with a confirmed `succeeded` TMS operation in "
        "{reattempt, address} or a `payment-mode` operation confirmed as PREPAID "
        "(PREPAID_PENDING and pending/uncertain writes are excluded)."
    ),
    "prepaid_pending_shipments": (
        "Distinct NDR AWBs in PREPAID_PENDING state awaiting payment completion "
        "(NOT counted as completed payment or rescued)."
    ),
    "rto_confirmations": "Distinct NDR AWBs with a confirmed `succeeded` `rto` TMS operation.",
    "pending_conversations": (
        "Persisted conversations with status in {active, escalated} or "
        "workflow_stage == 'executing_uncertain'."
    ),
    "opted_out_shipments": (
        "Distinct NDR AWBs with a confirmed `succeeded` `opt-out` TMS operation "
        "or TMS `opted_out=true`."
    ),
    "uncertain_operations": "Persisted `tms_operations` rows currently in `pending` status.",
    "rescue_rate": "rescued_shipments / total_ndrs (0.0 when total_ndrs == 0).",
}


def compute_tenant_id(api_key: str) -> str:
    """Derive a non-reversible tenant cache namespace from a TMS API key."""
    cleaned = api_key.strip()
    if not cleaned:
        raise TMSConfigurationError("TMS_API_KEY is required for live operations reads.")
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def _extract_error_category(error_summary: str | None) -> str | None:
    if not error_summary:
        return None
    match = _ERROR_CODE_RE.match(error_summary)
    if match:
        return match.group(1)
    return "ERROR"


def _parse_sort_timestamp(value: str | None) -> tuple[int, float]:
    """Return a sortable UTC epoch key; missing/invalid timestamps sort last."""
    if not value:
        return (1, 0.0)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return (0, parsed.timestamp())
    except ValueError:
        return (1, 0.0)


def _sanitize_tms_timeline(raw_timeline: Any) -> list[dict[str, Any]]:
    """Keep only safe, non-PII allowlisted fields from TMS shipment timeline items."""
    if not isinstance(raw_timeline, list):
        return []
    safe_items: list[dict[str, Any]] = []
    for entry in raw_timeline:
        if not isinstance(entry, dict):
            continue
        cleaned: dict[str, Any] = {}
        for key in _ALLOWED_SHIPMENT_TL_KEYS:
            val = entry.get(key)
            if val is None:
                continue
            if isinstance(val, str):
                cleaned[key] = redact_phone_numbers(val.strip())[:240]
            elif isinstance(val, (int, float, bool)):
                cleaned[key] = val
        if cleaned:
            safe_items.append(cleaned)
    return safe_items


def _extract_safe_city(obj: dict[str, Any]) -> str | None:
    addr = obj.get("address")
    if isinstance(addr, dict) and isinstance(addr.get("city"), str) and addr["city"].strip():
        return addr["city"].strip()
    return None


def _extract_safe_pincode(obj: dict[str, Any]) -> str | None:
    addr = obj.get("address")
    if isinstance(addr, dict) and isinstance(addr.get("pincode"), str) and addr["pincode"].strip():
        return addr["pincode"].strip()
    return None


def _extract_preferred_language(obj: dict[str, Any]) -> str | None:
    cust = obj.get("customer")
    if (
        isinstance(cust, dict)
        and isinstance(cust.get("preferred_language"), str)
        and cust["preferred_language"].strip()
    ):
        return cust["preferred_language"].strip().lower()
    return None


def _to_conversation_summary(conv: Conversation) -> OpsConversationSummary:
    outcome = conv.structured_outcome if isinstance(conv.structured_outcome, dict) else {}
    stage = str(outcome.get("workflow_stage") or "collecting")
    last_tms_status = (
        str(outcome["last_tms_status"]) if outcome.get("last_tms_status") is not None else None
    )
    payment_mode = (
        str(outcome["payment_mode"]) if outcome.get("payment_mode") is not None else None
    )
    has_uncertain = stage == "executing_uncertain" or last_tms_status == "pending"
    return OpsConversationSummary(
        conversation_id=conv.conversation_id,
        awb=conv.awb,
        ndr_reason=conv.ndr_reason,
        customer_language=conv.customer_language,
        conversation_status=conv.conversation_status,
        current_step=conv.current_step,
        workflow_stage=stage,
        last_tms_status=last_tms_status,
        payment_mode=payment_mode,
        has_uncertain_operation=has_uncertain,
        human_takeover=bool(outcome.get("human_takeover") is True),
        takeover_owner=str(outcome["takeover_owner"]) if outcome.get("takeover_owner") else None,
        escalation_reason=redact_phone_numbers(str(outcome["escalation_reason"]))[:200]
        if outcome.get("escalation_reason")
        else None,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


def _to_operation_summary(op: OperationRecord) -> OpsOperationSummary:
    return OpsOperationSummary(
        operation_id=op.operation_id,
        operation_type=op.operation_type,
        awb=op.awb,
        status=op.status,
        created_at=op.created_at,
        updated_at=op.updated_at,
        error_category=_extract_error_category(op.error_summary),
    )


def _derive_indicators(
    *,
    shipment_status: str | None,
    payment_mode: str | None,
    opted_out: bool,
    conv: OpsConversationSummary | None,
    ops: list[OperationRecord],
) -> list[str]:
    tags: list[str] = []
    if shipment_status:
        tags.append(shipment_status.upper())
    if opted_out or any(o.operation_type == "opt-out" and o.status == "succeeded" for o in ops):
        tags.append("OPTED_OUT")
    if any(o.operation_type == "rto" and o.status == "succeeded" for o in ops):
        tags.append("RTO_CONFIRMED")
    if any(o.operation_type in {"reattempt", "address"} and o.status == "succeeded" for o in ops):
        tags.append("RESCUED")
    if (payment_mode or "").upper() == "PREPAID_PENDING" or (
        conv is not None and (conv.payment_mode or "").upper() == "PREPAID_PENDING"
    ):
        tags.append("PREPAID_PENDING")
    if (payment_mode or "").upper() == "PREPAID" or (
        conv is not None and (conv.payment_mode or "").upper() == "PREPAID"
    ):
        tags.append("PREPAID")
    if any(o.status == "pending" for o in ops) or (conv is not None and conv.has_uncertain_operation):
        tags.append("UNCERTAIN_OPERATION")
    if conv is not None:
        if conv.human_takeover:
            tags.append("HUMAN_TAKEOVER")
        tags.append(f"CHAT_{conv.conversation_status.value.upper()}")
    # Deduplicate preserving order
    return list(dict.fromkeys(tags))


class OpsTTLCache:
    """Thread-safe, tenant-isolated in-memory TTL cache for read-only TMS responses."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 20.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds < 0:
            raise ValueError("ttl_seconds must be >= 0.")
        self._ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._lock = RLock()
        self._store: dict[tuple[str, str], tuple[float, Any]] = {}

    def get(self, tenant_id: str, key: str) -> tuple[bool, Any]:
        """Return `(hit, value)` strictly inside the caller's `tenant_id` namespace."""
        with self._lock:
            entry = self._store.get((tenant_id, key))
            if entry is None:
                return False, None
            expires_at, value = entry
            if self._clock() >= expires_at:
                self._store.pop((tenant_id, key), None)
                return False, None
            return True, value

    def set(self, tenant_id: str, key: str, value: Any) -> None:
        with self._lock:
            self._store[(tenant_id, key)] = (self._clock() + self._ttl_seconds, value)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


@lru_cache(maxsize=1)
def get_ops_ttl_cache() -> OpsTTLCache:
    """Return the process-wide tenant-isolated TTL cache configured via settings."""
    return OpsTTLCache(ttl_seconds=get_settings().ops_cache_ttl_seconds)


@dataclass
class _TenantMetricsSnapshot:
    """Last complete valid NDR snapshot and refresh state for one tenant."""

    ndrs: list[dict[str, Any]] | None = None
    last_updated_monotonic: float | None = None
    last_updated_at: str | None = None
    refreshing: bool = False
    refresh_failed: bool = False
    refresh_error_category: str | None = None


def _unpack_and_dedupe_ndr_pages(raw_pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Unpack paginated `{"data": [...]}` envelopes and deduplicate by uppercase AWB."""
    by_awb: dict[str, dict[str, Any]] = {}
    for page in raw_pages:
        if not isinstance(page, dict):
            continue
        page_items = page.get("data") if isinstance(page.get("data"), list) else [page]
        for item in page_items:
            if not isinstance(item, dict):
                continue
            raw_awb = item.get("awb")
            if isinstance(raw_awb, str) and raw_awb.strip():
                by_awb[raw_awb.strip().upper()] = item
    return list(by_awb.values())


class OpsMetricsSnapshotStore:
    """
    Thread-safe, tenant-isolated snapshot store coordinating single-flight
    background refreshes so dashboard requests never block on 40-page TMS scans.

    Guarantees:
    - Never discards the last complete valid snapshot on refresh failure.
    - Never returns partial page data as final metrics.
    - Prevents duplicate simultaneous refresh tasks for the same tenant.
    - Keeps references to active background asyncio tasks to prevent GC.
    - Keyed strictly by hashed `tenant_id` (raw API keys never stored/logged).
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = 20.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds < 0:
            raise ValueError("ttl_seconds must be >= 0.")
        self._ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._lock = RLock()
        self._states: dict[str, _TenantMetricsSnapshot] = {}
        self._active_tasks: set[asyncio.Task[Any]] = set()

    def _get_or_create(self, tenant_id: str) -> _TenantMetricsSnapshot:
        state = self._states.get(tenant_id)
        if state is None:
            state = _TenantMetricsSnapshot()
            self._states[tenant_id] = state
        return state

    def get_snapshot(self, tenant_id: str) -> tuple[dict[str, Any], bool]:
        """Return a safe copy of tenant snapshot metadata plus `is_expired`."""
        with self._lock:
            st = self._get_or_create(tenant_id)
            if st.last_updated_monotonic is None:
                expired = True
            else:
                expired = (self._clock() - st.last_updated_monotonic) >= self._ttl_seconds
            copy = {
                "ndrs": st.ndrs,
                "last_updated_at": st.last_updated_at,
                "refreshing": st.refreshing,
                "refresh_failed": st.refresh_failed,
                "refresh_error_category": st.refresh_error_category,
            }
            return copy, expired

    def try_start_refresh(self, tenant_id: str) -> bool:
        """Atomically reserve the single-flight refresh slot for `tenant_id`."""
        with self._lock:
            st = self._get_or_create(tenant_id)
            if st.refreshing:
                return False
            st.refreshing = True
            st.refresh_failed = False
            st.refresh_error_category = None
            return True

    def complete_refresh(self, tenant_id: str, ndrs: list[dict[str, Any]]) -> None:
        """Atomically commit a complete valid NDR snapshot for `tenant_id`."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            st = self._get_or_create(tenant_id)
            st.ndrs = ndrs
            st.last_updated_monotonic = self._clock()
            st.last_updated_at = now_iso
            st.refreshing = False
            st.refresh_failed = False
            st.refresh_error_category = None

    def fail_refresh(self, tenant_id: str, error_category: str) -> None:
        """
        Record a refresh failure while preserving any prior complete valid snapshot
        and its original `last_updated_at` timestamp intact.
        """
        with self._lock:
            st = self._get_or_create(tenant_id)
            st.refreshing = False
            st.refresh_failed = True
            st.refresh_error_category = error_category

    def track_task(self, task: asyncio.Task[Any]) -> None:
        """Retain a strong reference until the background refresh task completes."""
        with self._lock:
            self._active_tasks.add(task)

        def _cleanup(done: asyncio.Task[Any]) -> None:
            with self._lock:
                self._active_tasks.discard(done)

        task.add_done_callback(_cleanup)

    def clear(self) -> None:
        with self._lock:
            self._states.clear()


@lru_cache(maxsize=1)
def get_ops_metrics_snapshot_store() -> OpsMetricsSnapshotStore:
    """Return the process-wide tenant-isolated metrics snapshot store."""
    return OpsMetricsSnapshotStore(ttl_seconds=get_settings().ops_snapshot_ttl_seconds)


class OpsService:
    """Read-only operations console service uniting live TMS reads and SQLite state."""

    def __init__(
        self,
        *,
        tms_service: TMSService | None,
        conversation_store: SQLiteConversationStore,
        idempotency_store: SQLiteIdempotencyStore,
        cache: OpsTTLCache,
        tenant_id: str,
        snapshot_store: OpsMetricsSnapshotStore | None = None,
        background_refresh_factory: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
    ) -> None:
        self._tms = tms_service
        self._conversations = conversation_store
        self._ops = idempotency_store
        self._cache = cache
        self._tenant_id = tenant_id
        self._snapshots = snapshot_store or OpsMetricsSnapshotStore(ttl_seconds=cache._ttl_seconds)
        self._bg_refresh_factory = background_refresh_factory

    def _spawn_background_refresh(self) -> bool:
        """Start at most one background TMS refresh task for this tenant."""
        if self._bg_refresh_factory is None:
            return False
        if not self._snapshots.try_start_refresh(self._tenant_id):
            return False

        factory = self._bg_refresh_factory
        tenant_id = self._tenant_id
        snapshots = self._snapshots
        cache = self._cache

        async def _runner() -> None:
            try:
                raw_pages = await factory()
                deduped = _unpack_and_dedupe_ndr_pages(raw_pages)
            except TMSError as exc:
                logger.warning(
                    "Ops metrics background refresh failed tenant=%s error_code=%s",
                    tenant_id,
                    exc.error_code,
                )
                snapshots.fail_refresh(tenant_id, exc.error_code)
            except Exception as exc:
                logger.warning(
                    "Ops metrics background refresh unexpected failure tenant=%s error=%s",
                    tenant_id,
                    type(exc).__name__,
                )
                snapshots.fail_refresh(tenant_id, "REFRESH_FAILED")
            else:
                snapshots.complete_refresh(tenant_id, deduped)
                # Keep `/api/v1/ops/ndrs` warm with the same complete dataset.
                cache.set(tenant_id, "ndrs:all", deduped)
                logger.info(
                    "Ops metrics background refresh completed tenant=%s total_ndrs=%d",
                    tenant_id,
                    len(deduped),
                )

        task = asyncio.create_task(_runner())
        snapshots.track_task(task)
        return True

    async def _fetch_all_live_ndrs(self) -> tuple[list[dict[str, Any]], bool]:
        hit, cached_val = self._cache.get(self._tenant_id, "ndrs:all")
        if hit:
            return cached_val, True

        if self._tms is None:
            raise TMSConfigurationError("TMS client is unavailable for live NDR reads.")

        raw_pages = await self._tms.get_all_ndrs()
        deduped = _unpack_and_dedupe_ndr_pages(raw_pages)
        self._cache.set(self._tenant_id, "ndrs:all", deduped)
        return deduped, False

    async def _fetch_live_shipment(self, awb: str) -> tuple[dict[str, Any], bool]:
        clean_awb = awb.strip().upper()
        cache_key = f"shipment:{clean_awb}"
        hit, cached_val = self._cache.get(self._tenant_id, cache_key)
        if hit:
            return cached_val, True
        shipment = await self._tms.get_shipment(clean_awb)
        self._cache.set(self._tenant_id, cache_key, shipment)
        return shipment, False

    def _derive_effective_shipment_status(
        self,
        raw_ndr: dict[str, Any],
        ops: list[OperationRecord],
        conv: OpsConversationSummary | None,
    ) -> str:
        raw_status = raw_ndr.get("status")
        if isinstance(raw_status, str) and raw_status.strip():
            return raw_status.strip().upper()
        if any(o.operation_type == "opt-out" and o.status == "succeeded" for o in ops):
            return "OPTED_OUT"
        if any(o.operation_type == "rto" and o.status == "succeeded" for o in ops):
            return "RTO"
        if conv is not None and (conv.payment_mode or "").upper() == "PREPAID_PENDING":
            return "PREPAID_PENDING"
        if any(o.operation_type in {"reattempt", "address"} and o.status == "succeeded" for o in ops):
            return "RESCHEDULED"
        return "NDR"

    def _filter_and_paginate_ndrs(
        self,
        raw_ndrs: list[dict[str, Any]],
        *,
        was_cached: bool,
        reason_code: str | None = None,
        brand: str | None = None,
        shipment_status: str | None = None,
        conversation_status: ConversationStatus | None = None,
        q: str | None = None,
        offset: int = 0,
        limit: int = 50,
        data_available: bool = True,
        refreshing: bool = False,
        stale: bool = False,
        last_updated_at: str | None = None,
        refresh_failed: bool = False,
        refresh_error_category: str | None = None,
    ) -> OpsNDRListResponse:
        all_ops = self._ops.list_operations()
        ops_by_awb: dict[str, list[OperationRecord]] = defaultdict(list)
        for op in all_ops:
            ops_by_awb[op.awb.upper()].append(op)

        all_convs, _ = self._conversations.list_conversations(offset=0, limit=100_000)
        conv_by_awb: dict[str, Conversation] = {}
        for conv in all_convs:
            # list_conversations returns newest first; keep latest per AWB.
            conv_by_awb.setdefault(conv.awb.upper(), conv)

        norm_reason = reason_code.strip().upper() if reason_code and reason_code.strip() else None
        norm_brand = brand.strip().lower() if brand and brand.strip() else None
        norm_ship_status = (
            shipment_status.strip().upper() if shipment_status and shipment_status.strip() else None
        )
        norm_q = q.strip().lower() if q and q.strip() else None

        items: list[OpsNDRItem] = []
        for rec in raw_ndrs:
            awb = str(rec.get("awb") or "").strip().upper()
            if not awb:
                continue
            conv_model = conv_by_awb.get(awb)
            conv_summary = _to_conversation_summary(conv_model) if conv_model else None
            awb_ops = ops_by_awb.get(awb, [])

            rec_reason = str(rec.get("reason_code") or "").strip().upper() or None
            rec_brand = str(rec.get("brand") or "").strip() or None
            rec_payment = str(rec.get("payment_mode") or "").strip() or None
            rec_city = _extract_safe_city(rec)
            rec_opted_out = bool(rec.get("opted_out") is True) or any(
                o.operation_type == "opt-out" and o.status == "succeeded" for o in awb_ops
            )
            eff_status = self._derive_effective_shipment_status(rec, awb_ops, conv_summary)

            # Apply filters
            if norm_reason and rec_reason != norm_reason:
                continue
            if norm_brand and (rec_brand or "").lower() != norm_brand:
                continue
            if norm_ship_status and eff_status != norm_ship_status:
                continue
            if conversation_status is not None and (
                conv_summary is None or conv_summary.conversation_status != conversation_status
            ):
                continue
            if norm_q:
                # Non-PII substring search ONLY — never searches phone, name, or street line1.
                haystack = " ".join(
                    part
                    for part in (
                        awb,
                        str(rec.get("ndr_id") or ""),
                        rec_brand or "",
                        rec_reason or "",
                        rec_city or "",
                        eff_status,
                    )
                    if part
                ).lower()
                if norm_q not in haystack:
                    continue

            items.append(
                OpsNDRItem(
                    awb=awb,
                    ndr_id=str(rec.get("ndr_id") or "").strip() or None,
                    reason_code=rec_reason,
                    brand=rec_brand,
                    payment_mode=rec_payment,
                    cod_amount=rec.get("cod_amount")
                    if isinstance(rec.get("cod_amount"), (int, float))
                    else None,
                    attempt_no=rec.get("attempt_no")
                    if isinstance(rec.get("attempt_no"), int)
                    else None,
                    attempted_at=str(rec.get("attempted_at")) if rec.get("attempted_at") else None,
                    city=rec_city,
                    preferred_language=_extract_preferred_language(rec),
                    shipment_status=eff_status,
                    opted_out=rec_opted_out,
                    indicators=_derive_indicators(
                        shipment_status=eff_status,
                        payment_mode=(
                            conv_summary.payment_mode
                            if conv_summary and conv_summary.payment_mode
                            else rec_payment
                        ),
                        opted_out=rec_opted_out,
                        conv=conv_summary,
                        ops=awb_ops,
                    ),
                    conversation=conv_summary,
                )
            )

        page = items[offset : offset + limit]
        return OpsNDRListResponse(
            data_source="live_tms",
            cached=was_cached,
            data_available=data_available,
            refreshing=refreshing,
            stale=stale,
            last_updated_at=last_updated_at,
            refresh_failed=refresh_failed,
            refresh_error_category=refresh_error_category,
            total_matching=len(items),
            offset=offset,
            limit=limit,
            items=page,
        )

    async def list_ndrs(
        self,
        *,
        reason_code: str | None = None,
        brand: str | None = None,
        shipment_status: str | None = None,
        conversation_status: ConversationStatus | None = None,
        q: str | None = None,
        offset: int = 0,
        limit: int = 50,
        force_refresh: bool = False,
    ) -> OpsNDRListResponse:
        """
        Return sanitized, paginated live TMS NDRs joined with conversation state.

        When a `background_refresh_factory` is configured (production FastAPI route),
        this reuses the exact same `OpsMetricsSnapshotStore` and single-flight
        background refresh task as `get_metrics()` so HTTP requests never block on
        40+ TMS pages and never expose incomplete data.
        """
        if self._bg_refresh_factory is None:
            # Direct synchronous mode (preserved for existing direct unit tests).
            raw_ndrs, was_cached = await self._fetch_all_live_ndrs()
            return self._filter_and_paginate_ndrs(
                raw_ndrs,
                was_cached=was_cached,
                reason_code=reason_code,
                brand=brand,
                shipment_status=shipment_status,
                conversation_status=conversation_status,
                q=q,
                offset=offset,
                limit=limit,
                data_available=True,
                refreshing=False,
                stale=False,
                last_updated_at=datetime.now(timezone.utc).isoformat(),
            )

        snap, is_expired = self._snapshots.get_snapshot(self._tenant_id)
        ndrs = snap["ndrs"]

        # Case 1: Cold cache — no complete snapshot exists yet.
        if ndrs is None:
            should_trigger = force_refresh or (not snap["refreshing"] and not snap["refresh_failed"])
            if should_trigger:
                self._spawn_background_refresh()
                snap, _ = self._snapshots.get_snapshot(self._tenant_id)
            return OpsNDRListResponse(
                data_source="live_tms",
                cached=False,
                data_available=False,
                refreshing=bool(snap["refreshing"]),
                stale=False,
                last_updated_at=None,
                refresh_failed=bool(snap["refresh_failed"]),
                refresh_error_category=snap["refresh_error_category"],
                total_matching=0,
                offset=offset,
                limit=limit,
                items=[],
            )

        # Case 2: Warm unexpired cache (unless user explicitly requested refresh).
        if not is_expired and not force_refresh:
            return self._filter_and_paginate_ndrs(
                ndrs,
                was_cached=True,
                reason_code=reason_code,
                brand=brand,
                shipment_status=shipment_status,
                conversation_status=conversation_status,
                q=q,
                offset=offset,
                limit=limit,
                data_available=True,
                refreshing=bool(snap["refreshing"]),
                stale=False,
                last_updated_at=snap["last_updated_at"],
                refresh_failed=bool(snap["refresh_failed"]),
                refresh_error_category=snap["refresh_error_category"],
            )

        # Case 3: Stale cache or forced refresh — serve last valid snapshot immediately,
        #         triggering a single background refresh (avoid infinite loop on failure).
        if force_refresh or (not snap["refreshing"] and not snap["refresh_failed"]):
            self._spawn_background_refresh()
            snap, _ = self._snapshots.get_snapshot(self._tenant_id)
        return self._filter_and_paginate_ndrs(
            ndrs,
            was_cached=True,
            reason_code=reason_code,
            brand=brand,
            shipment_status=shipment_status,
            conversation_status=conversation_status,
            q=q,
            offset=offset,
            limit=limit,
            data_available=True,
            refreshing=bool(snap["refreshing"]),
            stale=True,
            last_updated_at=snap["last_updated_at"],
            refresh_failed=bool(snap["refresh_failed"]),
            refresh_error_category=snap["refresh_error_category"],
        )

    async def get_shipment_detail(self, awb: str) -> OpsShipmentDetailResponse:
        """Fetch sanitized live shipment details, conversation summary, and TMS operations."""
        clean_awb = awb.strip().upper()
        if not clean_awb:
            raise ValidationFailedError("awb must not be blank.", details={"field": "awb"})

        shipment, was_cached = await self._fetch_live_shipment(clean_awb)
        conv_model = self._conversations.get_latest_by_awb(clean_awb)
        conv_summary = _to_conversation_summary(conv_model) if conv_model else None
        awb_ops = self._ops.list_operations(clean_awb)

        raw_status = shipment.get("status")
        ship_status = raw_status.strip().upper() if isinstance(raw_status, str) and raw_status.strip() else None
        raw_payment = shipment.get("payment_mode")
        payment_mode = raw_payment.strip() if isinstance(raw_payment, str) and raw_payment.strip() else None
        opted_out = bool(shipment.get("opted_out") is True)
        next_attempt = shipment.get("next_attempt") if isinstance(shipment.get("next_attempt"), dict) else None

        return OpsShipmentDetailResponse(
            data_source="live_tms",
            cached=was_cached,
            awb=clean_awb,
            brand=str(shipment.get("brand")).strip() if shipment.get("brand") else None,
            shipment_status=ship_status,
            payment_mode=payment_mode,
            cod_amount=shipment.get("cod_amount")
            if isinstance(shipment.get("cod_amount"), (int, float))
            else None,
            city=_extract_safe_city(shipment),
            pincode=_extract_safe_pincode(shipment),
            opted_out=opted_out,
            next_attempt=next_attempt,
            indicators=_derive_indicators(
                shipment_status=ship_status,
                payment_mode=payment_mode,
                opted_out=opted_out,
                conv=conv_summary,
                ops=awb_ops,
            ),
            tms_timeline=_sanitize_tms_timeline(shipment.get("timeline")),
            conversation=conv_summary,
            operations=[_to_operation_summary(op) for op in awb_ops],
        )

    def list_conversations(
        self,
        *,
        awb: str | None = None,
        conversation_status: ConversationStatus | None = None,
        reason_code: NDRReasonCode | None = None,
        customer_language: CustomerLanguage | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> OpsConversationListResponse:
        """List PII-free persisted conversation summaries with filters and pagination."""
        items, total = self._conversations.list_conversations(
            awb=awb,
            conversation_status=conversation_status,
            ndr_reason=reason_code,
            customer_language=customer_language,
            offset=offset,
            limit=limit,
        )
        return OpsConversationListResponse(
            total_matching=total,
            offset=offset,
            limit=limit,
            items=[_to_conversation_summary(c) for c in items],
        )

    async def get_conversation_timeline(self, conversation_id: str) -> OpsTimelineResponse:
        """
        Merge live TMS shipment events, conversation messages, and persisted TMS
        operation records into a single chronologically sorted timeline.
        """
        clean_id = conversation_id.strip()
        conv = self._conversations.get_conversation(clean_id)
        if conv is None:
            raise NotFoundError(
                message=f"Conversation '{clean_id}' was not found.",
                details={"conversation_id": clean_id},
            )

        messages = self._conversations.list_messages(clean_id)
        ops = self._ops.list_operations(conv.awb)

        entries: list[OpsTimelineEntry] = []

        # 1. Conversation messages (phone-redacted defense in depth).
        for msg in messages:
            entries.append(
                OpsTimelineEntry(
                    timestamp=msg.created_at.isoformat(),
                    source="message",
                    event_type="conversation_message",
                    actor=msg.sender.value,
                    summary=redact_phone_numbers(msg.message_text),
                    status=None,
                    metadata={
                        "message_id": msg.message_id,
                        "detected_intent": msg.detected_intent,
                    },
                )
            )

        # 2. Ops escalation / takeover / release audit events.
        outcome = conv.structured_outcome if isinstance(conv.structured_outcome, dict) else {}
        ops_events = outcome.get("ops_events") if isinstance(outcome.get("ops_events"), list) else []
        for ev in ops_events:
            if not isinstance(ev, dict):
                continue
            ev_type = str(ev.get("event_type") or "ops_event")
            ev_reason = redact_phone_numbers(str(ev.get("reason") or ""))[:240]
            summary = f"Operator action: {ev_type}."
            if ev_reason:
                summary = f"Operator action: {ev_type} ({ev_reason})."
            entries.append(
                OpsTimelineEntry(
                    timestamp=str(ev.get("timestamp")) if ev.get("timestamp") else None,
                    source="ops_event",
                    event_type=ev_type,
                    actor="operator",
                    summary=summary,
                    status=ev_type,
                    metadata={"operator_id": ev.get("operator_id")},
                )
            )

        # 3. Persisted TMS write operations (no secrets, no raw error strings).
        for op in ops:
            entries.append(
                OpsTimelineEntry(
                    timestamp=op.updated_at or op.created_at,
                    source="tms_operation",
                    event_type=op.operation_type,
                    actor="system",
                    summary=f"TMS operation '{op.operation_type}' is {op.status}.",
                    status=op.status,
                    metadata={
                        "operation_id": op.operation_id,
                        "created_at": op.created_at,
                        "error_category": _extract_error_category(op.error_summary),
                    },
                )
            )

        # 4. Live TMS shipment timeline events (bounded wait; gracefully degrade if
        #    rate-limited behind background refresh or temporarily unavailable).
        tms_available = False
        try:
            shipment, _ = await asyncio.wait_for(
                self._fetch_live_shipment(conv.awb),
                timeout=3.0,
            )
            tms_available = True
            for ev in _sanitize_tms_timeline(shipment.get("timeline")):
                ts = ev.get("timestamp") or ev.get("at") or ev.get("created_at")
                ev_type = str(ev.get("event") or ev.get("type") or ev.get("status") or "tms_event")
                summary = str(ev.get("note") or ev.get("reason") or ev.get("status") or ev_type)
                entries.append(
                    OpsTimelineEntry(
                        timestamp=str(ts) if ts else None,
                        source="tms_event",
                        event_type=ev_type,
                        actor="tms",
                        summary=summary,
                        status=str(ev.get("status")) if ev.get("status") is not None else None,
                        metadata={k: v for k, v in ev.items() if k not in {"timestamp", "at", "created_at"}},
                    )
                )
        except asyncio.TimeoutError:
            logger.warning(
                "TMS timeline timed out after 3.0s for awb=%s; returning persisted timeline.",
                conv.awb,
            )
        except TMSError as exc:
            logger.warning(
                "TMS timeline unavailable for awb=%s error_code=%s",
                conv.awb,
                exc.error_code,
            )

        # Deterministic chronological sort ascending (missing timestamps placed last).
        entries.sort(key=lambda e: _parse_sort_timestamp(e.timestamp))

        return OpsTimelineResponse(
            conversation_id=conv.conversation_id,
            awb=conv.awb,
            data_source="live_tms" if tms_available else "conversations_only",
            tms_timeline_available=tms_available,
            total_entries=len(entries),
            entries=entries,
        )

    def _build_metrics_response(
        self,
        raw_ndrs: list[dict[str, Any]],
        *,
        was_cached: bool,
        metrics_available: bool = True,
        refreshing: bool = False,
        stale: bool = False,
        last_updated_at: str | None = None,
        refresh_failed: bool = False,
        refresh_error_category: str | None = None,
    ) -> OpsMetricsResponse:
        all_ops = self._ops.list_operations()
        all_convs, _ = self._conversations.list_conversations(offset=0, limit=100_000)

        ops_by_awb: dict[str, list[OperationRecord]] = defaultdict(list)
        for op in all_ops:
            ops_by_awb[op.awb.upper()].append(op)

        conv_by_awb: dict[str, Conversation] = {}
        for conv in all_convs:
            # list_conversations returns newest first; keep latest per AWB.
            conv_by_awb.setdefault(conv.awb.upper(), conv)

        def _is_rescued(awb: str, rec: dict[str, Any] | None = None) -> bool:
            awb_ops = ops_by_awb.get(awb, [])
            if any(o.operation_type in {"reattempt", "address"} and o.status == "succeeded" for o in awb_ops):
                return True
            conv = conv_by_awb.get(awb)
            outcome = conv.structured_outcome if (conv and isinstance(conv.structured_outcome, dict)) else {}
            conv_pay = str(outcome.get("payment_mode") or "").upper()
            rec_pay = str((rec or {}).get("payment_mode") or "").upper()
            # PREPAID_PENDING is NOT completed payment — only confirmed PREPAID counts as rescued!
            if any(o.operation_type == "payment-mode" and o.status == "succeeded" for o in awb_ops):
                if conv_pay == "PREPAID" or rec_pay == "PREPAID":
                    return True
            return False

        def _is_prepaid_pending(awb: str, rec: dict[str, Any] | None = None) -> bool:
            conv = conv_by_awb.get(awb)
            outcome = conv.structured_outcome if (conv and isinstance(conv.structured_outcome, dict)) else {}
            return (
                str(outcome.get("payment_mode") or "").upper() == "PREPAID_PENDING"
                or str((rec or {}).get("payment_mode") or "").upper() == "PREPAID_PENDING"
            )

        def _is_rto_confirmed(awb: str) -> bool:
            return any(o.operation_type == "rto" and o.status == "succeeded" for o in ops_by_awb.get(awb, []))

        def _is_opted_out(awb: str, rec: dict[str, Any] | None = None) -> bool:
            return bool((rec or {}).get("opted_out") is True) or any(
                o.operation_type == "opt-out" and o.status == "succeeded" for o in ops_by_awb.get(awb, [])
            )

        def _is_pending_conv(conv: Conversation | None) -> bool:
            if conv is None:
                return False
            outcome = conv.structured_outcome if isinstance(conv.structured_outcome, dict) else {}
            return conv.conversation_status in {
                ConversationStatus.ACTIVE,
                ConversationStatus.ESCALATED,
            } or outcome.get("workflow_stage") == "executing_uncertain"

        total_ndrs = len(raw_ndrs)
        rescued = 0
        prepaid_pending = 0
        rto_confirmed = 0
        opted_out = 0

        by_reason_buckets: dict[str, dict[str, int]] = defaultdict(
            lambda: {"total": 0, "rescued": 0, "prepaid_pending": 0, "rto": 0, "opted_out": 0, "pending": 0}
        )
        by_brand_buckets: dict[str, dict[str, int]] = defaultdict(
            lambda: {"total": 0, "rescued": 0, "prepaid_pending": 0, "rto": 0, "opted_out": 0, "pending": 0}
        )

        for rec in raw_ndrs:
            awb = str(rec.get("awb") or "").strip().upper()
            reason_key = str(rec.get("reason_code") or "UNKNOWN").strip().upper()
            brand_key = str(rec.get("brand") or "UNKNOWN").strip()
            conv = conv_by_awb.get(awb)

            is_r = _is_rescued(awb, rec)
            is_pp = _is_prepaid_pending(awb, rec)
            is_rto = _is_rto_confirmed(awb)
            is_oo = _is_opted_out(awb, rec)
            is_pc = _is_pending_conv(conv)

            rescued += int(is_r)
            prepaid_pending += int(is_pp)
            rto_confirmed += int(is_rto)
            opted_out += int(is_oo)

            for bucket in (by_reason_buckets[reason_key], by_brand_buckets[brand_key]):
                bucket["total"] += 1
                bucket["rescued"] += int(is_r)
                bucket["prepaid_pending"] += int(is_pp)
                bucket["rto"] += int(is_rto)
                bucket["opted_out"] += int(is_oo)
                bucket["pending"] += int(is_pc)

        pending_conversations = sum(1 for c in all_convs if _is_pending_conv(c)) if metrics_available else 0
        uncertain_operations = sum(1 for o in all_ops if o.status == "pending") if metrics_available else 0
        rescue_rate = round(rescued / total_ndrs, 4) if (metrics_available and total_ndrs > 0) else 0.0

        def _format_buckets(buckets: dict[str, dict[str, int]]) -> list[OpsMetricBreakdownItem]:
            return [
                OpsMetricBreakdownItem(
                    key=key,
                    total_ndrs=vals["total"],
                    rescued_shipments=vals["rescued"],
                    prepaid_pending_shipments=vals["prepaid_pending"],
                    rto_confirmations=vals["rto"],
                    opted_out_shipments=vals["opted_out"],
                    pending_conversations=vals["pending"],
                    rescue_rate=round(vals["rescued"] / vals["total"], 4) if vals["total"] > 0 else 0.0,
                )
                for key, vals in sorted(buckets.items())
            ]

        return OpsMetricsResponse(
            data_source="live_tms",
            cached=was_cached,
            metrics_available=metrics_available,
            refreshing=refreshing,
            stale=stale,
            last_updated_at=last_updated_at,
            refresh_failed=refresh_failed,
            refresh_error_category=refresh_error_category,
            metric_definitions=METRIC_DEFINITIONS,
            total_ndrs=total_ndrs,
            rescued_shipments=rescued,
            prepaid_pending_shipments=prepaid_pending,
            rto_confirmations=rto_confirmed,
            pending_conversations=pending_conversations,
            opted_out_shipments=opted_out,
            uncertain_operations=uncertain_operations,
            rescue_rate=rescue_rate,
            rescue_rate_denominator="total_ndrs",
            by_reason=_format_buckets(by_reason_buckets),
            by_brand=_format_buckets(by_brand_buckets),
        )

    async def get_metrics(self, *, force_refresh: bool = False) -> OpsMetricsResponse:
        """
        Return live operational KPIs with explicit denominators.

        When a `background_refresh_factory` is configured (production FastAPI route):
        - Warm unexpired cache: returns immediately (`cached=True, stale=False`).
        - Stale cache or `force_refresh`: returns previous valid snapshot immediately
          and triggers at most ONE background refresh task for this tenant.
        - Cold cache: triggers at most ONE background refresh task and returns
          `metrics_available=False, refreshing=True` immediately (never blocks on
          40-page TMS pagination and never returns partial/zero metrics as final).
        - After a failed cold refresh (and not `force_refresh`): returns
          `metrics_available=False, refreshing=False, refresh_failed=True` so callers
          do NOT enter an infinite retry loop.
        """
        if self._bg_refresh_factory is None:
            # Direct synchronous mode (preserved for existing direct unit tests).
            raw_ndrs, was_cached = await self._fetch_all_live_ndrs()
            return self._build_metrics_response(
                raw_ndrs,
                was_cached=was_cached,
                metrics_available=True,
                refreshing=False,
                stale=False,
                last_updated_at=datetime.now(timezone.utc).isoformat(),
            )

        snap, is_expired = self._snapshots.get_snapshot(self._tenant_id)
        ndrs = snap["ndrs"]

        # Case 1: Cold cache — no complete snapshot exists yet.
        if ndrs is None:
            should_trigger = force_refresh or (not snap["refreshing"] and not snap["refresh_failed"])
            if should_trigger:
                self._spawn_background_refresh()
                snap, _ = self._snapshots.get_snapshot(self._tenant_id)
            return self._build_metrics_response(
                [],
                was_cached=False,
                metrics_available=False,
                refreshing=bool(snap["refreshing"]),
                stale=False,
                last_updated_at=None,
                refresh_failed=bool(snap["refresh_failed"]),
                refresh_error_category=snap["refresh_error_category"],
            )

        # Case 2: Warm unexpired cache (unless user explicitly requested refresh).
        if not is_expired and not force_refresh:
            return self._build_metrics_response(
                ndrs,
                was_cached=True,
                metrics_available=True,
                refreshing=bool(snap["refreshing"]),
                stale=False,
                last_updated_at=snap["last_updated_at"],
                refresh_failed=bool(snap["refresh_failed"]),
                refresh_error_category=snap["refresh_error_category"],
            )

        # Case 3: Stale cache or forced refresh — serve last valid snapshot immediately,
        #         triggering a single background refresh (avoid infinite loop on failure).
        if force_refresh or (not snap["refreshing"] and not snap["refresh_failed"]):
            self._spawn_background_refresh()
            snap, _ = self._snapshots.get_snapshot(self._tenant_id)
        return self._build_metrics_response(
            ndrs,
            was_cached=True,
            metrics_available=True,
            refreshing=bool(snap["refreshing"]),
            stale=True,
            last_updated_at=snap["last_updated_at"],
            refresh_failed=bool(snap["refresh_failed"]),
            refresh_error_category=snap["refresh_error_category"],
        )


def _append_ops_event(
    outcome: dict[str, Any],
    *,
    event_type: str,
    operator_id: str | None = None,
    reason: str | None = None,
) -> None:
    events = list(outcome.get("ops_events")) if isinstance(outcome.get("ops_events"), list) else []
    safe_reason = redact_phone_numbers(reason.strip())[:240] if reason and reason.strip() else None
    events.append(
        {
            "event_type": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "operator_id": operator_id,
            "reason": safe_reason,
        }
    )
    # Keep last 50 ops events so structured_outcome stays bounded.
    outcome["ops_events"] = events[-50:]


def _ensure_not_busy_by_ai(outcome: dict[str, Any], conversation_id: str) -> None:
    active_actor = outcome.get("active_actor")
    active_until_raw = outcome.get("active_until")
    if active_actor == "ai" and isinstance(active_until_raw, str):
        try:
            active_until = datetime.fromisoformat(active_until_raw.replace("Z", "+00:00"))
            if active_until.tzinfo is None:
                active_until = active_until.replace(tzinfo=timezone.utc)
        except ValueError:
            return
        if active_until > datetime.now(timezone.utc):
            raise AppError(
                message=f"Conversation '{conversation_id}' is currently processing an AI turn.",
                error_code="CONVERSATION_BUSY",
                status_code=status.HTTP_409_CONFLICT,
                details={"conversation_id": conversation_id, "active_actor": "ai"},
            )


class OpsControlService:
    """
    Phase 2 human escalation, takeover, release, and operator reply operations.

    Does NOT require live TMS connectivity so operators can always intervene
    even during a TMS outage, and NEVER executes automatic TMS writes.
    """

    def __init__(self, conversation_store: SQLiteConversationStore) -> None:
        self._conversations = conversation_store

    def escalate(
        self,
        conversation_id: str,
        *,
        reason: str | None = None,
        operator_id: str | None = None,
    ) -> OpsActionResponse:
        clean_id = conversation_id.strip()

        def _mutate(conv: Conversation):
            outcome = dict(conv.structured_outcome or {})
            if outcome.get("workflow_stage") == "opted_out":
                raise AppError(
                    message=f"Conversation '{clean_id}' has opted out and cannot be escalated.",
                    error_code="CONVERSATION_OPTED_OUT",
                    status_code=status.HTTP_409_CONFLICT,
                )
            safe_reason = redact_phone_numbers(reason.strip())[:240] if reason and reason.strip() else None
            if safe_reason:
                outcome["escalation_reason"] = safe_reason
            _append_ops_event(outcome, event_type="escalated", operator_id=operator_id, reason=safe_reason)
            return ConversationStatus.ESCALATED, conv.current_step, outcome

        updated = self._conversations.mutate_conversation(clean_id, _mutate)
        outcome = dict(updated.structured_outcome or {})
        logger.info("Escalated conversation id=%s operator_id=%s", clean_id, operator_id)
        return OpsActionResponse(
            conversation_id=updated.conversation_id,
            action="escalated",
            conversation_status=updated.conversation_status,
            human_takeover=bool(outcome.get("human_takeover") is True),
            takeover_owner=outcome.get("takeover_owner"),
            workflow_stage=str(outcome.get("workflow_stage") or "collecting"),
            pending_write_executed=False,
        )

    def takeover(
        self,
        conversation_id: str,
        *,
        operator_id: str,
        reason: str | None = None,
    ) -> OpsActionResponse:
        clean_id = conversation_id.strip()
        clean_op = operator_id.strip()

        def _mutate(conv: Conversation):
            outcome = dict(conv.structured_outcome or {})
            if outcome.get("workflow_stage") == "opted_out":
                raise AppError(
                    message=f"Conversation '{clean_id}' has opted out and cannot be taken over.",
                    error_code="CONVERSATION_OPTED_OUT",
                    status_code=status.HTTP_409_CONFLICT,
                )
            _ensure_not_busy_by_ai(outcome, clean_id)
            current_owner = outcome.get("takeover_owner")
            if outcome.get("human_takeover") is True and current_owner and current_owner != clean_op:
                raise AppError(
                    message=f"Conversation '{clean_id}' is already taken over by another operator.",
                    error_code="TAKEOVER_OWNED_BY_OTHER",
                    status_code=status.HTTP_409_CONFLICT,
                    details={"conversation_id": clean_id, "takeover_owner": str(current_owner)},
                )
            safe_reason = redact_phone_numbers(reason.strip())[:240] if reason and reason.strip() else None
            outcome["human_takeover"] = True
            outcome["takeover_owner"] = clean_op
            outcome["takeover_at"] = datetime.now(timezone.utc).isoformat()
            if safe_reason:
                outcome["escalation_reason"] = safe_reason
            _append_ops_event(outcome, event_type="takeover", operator_id=clean_op, reason=safe_reason)
            return ConversationStatus.ESCALATED, conv.current_step, outcome

        updated = self._conversations.mutate_conversation(clean_id, _mutate)
        outcome = dict(updated.structured_outcome or {})
        logger.info("Human takeover active conv=%s operator_id=%s", clean_id, clean_op)
        return OpsActionResponse(
            conversation_id=updated.conversation_id,
            action="takeover",
            conversation_status=updated.conversation_status,
            human_takeover=True,
            takeover_owner=clean_op,
            workflow_stage=str(outcome.get("workflow_stage") or "collecting"),
            pending_write_executed=False,
        )

    def release(
        self,
        conversation_id: str,
        *,
        operator_id: str,
        note: str | None = None,
    ) -> OpsActionResponse:
        clean_id = conversation_id.strip()
        clean_op = operator_id.strip()

        def _mutate(conv: Conversation):
            outcome = dict(conv.structured_outcome or {})
            current_owner = outcome.get("takeover_owner")
            if outcome.get("human_takeover") is True and current_owner and current_owner != clean_op:
                raise AppError(
                    message=f"Conversation '{clean_id}' is owned by another operator.",
                    error_code="TAKEOVER_OWNED_BY_OTHER",
                    status_code=status.HTTP_409_CONFLICT,
                    details={"conversation_id": clean_id, "takeover_owner": str(current_owner)},
                )
            # Clear takeover ONLY — preserve workflow_stage, pending_slots, pending_operation_id,
            # generation, and shipment_city completely intact; NEVER execute pending TMS writes.
            outcome["human_takeover"] = False
            outcome["takeover_owner"] = None
            outcome.pop("takeover_at", None)
            _append_ops_event(outcome, event_type="released", operator_id=clean_op, reason=note)
            next_status = (
                ConversationStatus.ACTIVE
                if conv.conversation_status == ConversationStatus.ESCALATED
                else conv.conversation_status
            )
            return next_status, conv.current_step, outcome

        updated = self._conversations.mutate_conversation(clean_id, _mutate)
        outcome = dict(updated.structured_outcome or {})
        logger.info("Released conversation back to AI conv=%s operator_id=%s", clean_id, clean_op)
        return OpsActionResponse(
            conversation_id=updated.conversation_id,
            action="released",
            conversation_status=updated.conversation_status,
            human_takeover=False,
            takeover_owner=None,
            workflow_stage=str(outcome.get("workflow_stage") or "collecting"),
            pending_write_executed=False,
        )

    def reply(
        self,
        conversation_id: str,
        *,
        operator_id: str,
        text: str,
    ) -> OpsOperatorReplyResponse:
        clean_id = conversation_id.strip()
        clean_op = operator_id.strip()
        clean_text = text.strip()
        if not clean_text:
            raise ValidationFailedError("text must not be blank.", details={"field": "text"})

        # Claim short-lived `operator` lock atomically to block concurrent AI turns.
        conv = self._conversations.claim_processing(clean_id, "operator", lease_seconds=30.0)
        try:
            outcome = dict(conv.structured_outcome or {})
            if outcome.get("workflow_stage") == "opted_out":
                raise AppError(
                    message=f"Conversation '{clean_id}' has opted out; further messages are blocked.",
                    error_code="CONVERSATION_OPTED_OUT",
                    status_code=status.HTTP_409_CONFLICT,
                )
            if outcome.get("human_takeover") is not True:
                raise AppError(
                    message="Take over the conversation before sending an operator reply.",
                    error_code="TAKEOVER_REQUIRED",
                    status_code=status.HTTP_409_CONFLICT,
                )
            current_owner = outcome.get("takeover_owner")
            if current_owner and current_owner != clean_op:
                raise AppError(
                    message=f"Conversation '{clean_id}' is owned by another operator.",
                    error_code="TAKEOVER_OWNED_BY_OTHER",
                    status_code=status.HTTP_409_CONFLICT,
                    details={"conversation_id": clean_id, "takeover_owner": str(current_owner)},
                )
            msg = self._conversations.add_message(
                message_id=str(uuid4()),
                conversation_id=clean_id,
                sender=MessageSender.OPERATOR,
                message_text=clean_text,
            )
            logger.info(
                "Recorded operator reply msg=%s conv=%s operator_id=%s",
                msg.message_id,
                clean_id,
                clean_op,
            )
            return OpsOperatorReplyResponse(
                message_id=msg.message_id,
                conversation_id=msg.conversation_id,
                operator_id=clean_op,
                created_at=msg.created_at,
                conversation_status=conv.conversation_status,
            )
        finally:
            self._conversations.release_processing(clean_id, "operator")


def get_ops_control_service() -> OpsControlService:
    """FastAPI dependency returning `OpsControlService` backed by SQLite (no TMS needed)."""
    cfg = get_settings()
    return OpsControlService(get_conversation_store(cfg.conversations_db_path))


def get_ops_conversations_service(
    idempotency_store: SQLiteIdempotencyStore = Depends(get_idempotency_store),
    cache: OpsTTLCache = Depends(get_ops_ttl_cache),
) -> OpsService:
    """
    Lightweight SQLite-only FastAPI dependency for `GET /api/v1/ops/conversations`.
    Avoids constructing `DelliveryTMSClient` / loading TLS certs for local reads.
    """
    cfg = get_settings()
    conv_store = get_conversation_store(cfg.conversations_db_path)
    return OpsService(
        tms_service=None,
        conversation_store=conv_store,
        idempotency_store=idempotency_store,
        cache=cache,
        tenant_id=compute_tenant_id(cfg.tms_api_key or "") if (cfg.tms_api_key or "").strip() else "sqlite-only",
    )


def _build_ops_tms_client(cfg: Any) -> DelliveryTMSClient:
    """Use in-process mock TMS transport strictly when `DEMO_MOCK_TMS=true`."""
    if getattr(cfg, "demo_mock_tms", False):
        from app.integrations.demo_mock_tms import (
            DEMO_MOCK_API_KEY,
            DEMO_MOCK_BASE_URL,
            get_demo_mock_tms_transport,
        )

        return DelliveryTMSClient(
            base_url=DEMO_MOCK_BASE_URL,
            api_key=DEMO_MOCK_API_KEY,
            timeout=cfg.tms_timeout,
            max_retries=cfg.tms_max_retries,
            transport=get_demo_mock_tms_transport(),
        )
    return DelliveryTMSClient(settings=cfg)


def _resolve_ops_tenant_id(cfg: Any) -> str:
    if getattr(cfg, "demo_mock_tms", False):
        from app.integrations.demo_mock_tms import DEMO_MOCK_API_KEY

        return compute_tenant_id(DEMO_MOCK_API_KEY)
    return compute_tenant_id(cfg.tms_api_key or "")


def get_ops_metrics_service(
    idempotency_store: SQLiteIdempotencyStore = Depends(get_idempotency_store),
    cache: OpsTTLCache = Depends(get_ops_ttl_cache),
    snapshot_store: OpsMetricsSnapshotStore = Depends(get_ops_metrics_snapshot_store),
) -> OpsService:
    """
    FastAPI dependency for `GET /api/v1/ops/metrics` using non-blocking background
    refresh with an independent TMS client lifecycle sharing the 30 req/min limiter.
    """
    cfg = get_settings()
    tenant_id = _resolve_ops_tenant_id(cfg)
    conv_store = get_conversation_store(cfg.conversations_db_path)

    async def _bg_fetch() -> list[dict[str, Any]]:
        async with _build_ops_tms_client(cfg) as bg_client:
            bg_tms = build_tms_service(bg_client)
            return await bg_tms.get_all_ndrs()

    return OpsService(
        tms_service=None,
        conversation_store=conv_store,
        idempotency_store=idempotency_store,
        cache=cache,
        tenant_id=tenant_id,
        snapshot_store=snapshot_store,
        background_refresh_factory=_bg_fetch,
    )


async def get_ops_service(
    idempotency_store: SQLiteIdempotencyStore = Depends(get_idempotency_store),
    cache: OpsTTLCache = Depends(get_ops_ttl_cache),
    snapshot_store: OpsMetricsSnapshotStore = Depends(get_ops_metrics_snapshot_store),
) -> AsyncIterator[OpsService]:
    """FastAPI dependency wiring read-only `OpsService` to live TMS and SQLite stores."""
    cfg = get_settings()
    tenant_id = _resolve_ops_tenant_id(cfg)
    conv_store = get_conversation_store(cfg.conversations_db_path)

    async with _build_ops_tms_client(cfg) as tms_client:
        tms_service = build_tms_service(tms_client)
        yield OpsService(
            tms_service=tms_service,
            conversation_store=conv_store,
            idempotency_store=idempotency_store,
            cache=cache,
            tenant_id=tenant_id,
            snapshot_store=snapshot_store,
        )
