"""
Comprehensive mocked tests for Phase 1 Operations Read APIs and KPIs (`/api/v1/ops/*`).

Covers:
- Live NDR list filtering (reason, brand, shipment status, conversation status, non-PII search, pagination)
- Shipment detail sanitization and read-only operations listing (no keys, phones, names, or line1)
- Conversation listing, filtering, pagination, and `get_latest_by_awb()`
- Chronological unified timeline (TMS events + messages + operations) and TMS outage degradation
- Metrics math: PREPAID_PENDING and pending/uncertain writes are NOT counted as rescued
- Tenant-isolated TTL caching and expiry without storing raw API keys
- TMS failure never silently falls back to local JSONL dataset
- Zero POST requests sent to TMS
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from app.core.config import Settings
from app.integrations.idempotency_store import SQLiteIdempotencyStore
from app.integrations.tms_client import DelliveryTMSClient
from app.main import create_app
from app.models.conversation import ConversationStatus, CustomerLanguage, MessageSender
from app.models.ndr import NDRReasonCode
from app.routers.ops import (
    get_ops_conversations_service,
    get_ops_metrics_service,
    get_ops_service,
)
from app.services.conversation_store import SQLiteConversationStore
from app.services.ops_service import OpsService, OpsTTLCache, compute_tenant_id
from app.services.tms_service import TMSService


def _sample_ndrs() -> list[dict[str, Any]]:
    return [
        {
            "ndr_id": "NDR1",
            "awb": "AWB_RESCUED",
            "reason_code": "FUTURE_DELIVERY_REQUESTED",
            "brand": "boAt",
            "payment_mode": "COD",
            "cod_amount": 999,
            "attempt_no": 1,
            "attempted_at": "2026-12-23T06:00:00+00:00",
            "customer": {"name": "SECRET NAME 1", "phone": "9876543210", "preferred_language": "en"},
            "address": {"line1": "11 SECRET STREET", "city": "Mumbai", "pincode": "400013"},
        },
        {
            "ndr_id": "NDR2",
            "awb": "AWB_PENDING_PAY",
            "reason_code": "COD_NOT_READY",
            "brand": "Plum",
            "payment_mode": "PREPAID_PENDING",
            "cod_amount": 499,
            "attempt_no": 1,
            "attempted_at": "2026-12-23T06:10:00+00:00",
            "customer": {"name": "SECRET NAME 2", "phone": "9123456789", "preferred_language": "hi"},
            "address": {"line1": "22 SECRET LANE", "city": "Delhi", "pincode": "110016"},
        },
        {
            "ndr_id": "NDR3",
            "awb": "AWB_RTO",
            "reason_code": "CUSTOMER_REFUSED",
            "brand": "boAt",
            "payment_mode": "COD",
            "cod_amount": 750,
            "attempt_no": 2,
            "attempted_at": "2026-12-23T06:20:00+00:00",
            "customer": {"name": "SECRET NAME 3", "phone": "9000011111", "preferred_language": "en"},
            "address": {"line1": "33 SECRET ROAD", "city": "Pune", "pincode": "411001"},
        },
        {
            "ndr_id": "NDR4",
            "awb": "AWB_UNCERTAIN",
            "reason_code": "ADDRESS_ISSUE",
            "brand": "Mamaearth",
            "payment_mode": "COD",
            "cod_amount": 600,
            "attempt_no": 1,
            "attempted_at": "2026-12-23T06:30:00+00:00",
            "customer": {"name": "SECRET NAME 4", "phone": "9999988888", "preferred_language": "ta"},
            "address": {"line1": "44 SECRET AVE", "city": "Chennai", "pincode": "600028"},
        },
        {
            "ndr_id": "NDR5",
            "awb": "AWB_OPTOUT",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "brand": "Snitch",
            "payment_mode": "COD",
            "cod_amount": 1200,
            "attempt_no": 1,
            "attempted_at": "2026-12-23T06:40:00+00:00",
            "opted_out": True,
            "customer": {"name": "SECRET NAME 5", "phone": "9555566666", "preferred_language": "en"},
            "address": {"line1": "55 SECRET BLVD", "city": "Bengaluru", "pincode": "560038"},
        },
    ]


class _OpsEnv:
    def __init__(
        self,
        tmp_path: Path,
        *,
        api_key: str = "OPS_SECRET_KEY_TENANT_A",
        ttl_seconds: float = 20.0,
        tms_handler: Any = None,
    ) -> None:
        self.now = 100.0
        self.api_key = api_key
        self.conv_store = SQLiteConversationStore(tmp_path / "convs.db")
        self.ops_store = SQLiteIdempotencyStore(tmp_path / "ops.db", lease_seconds=90.0)
        self.cache = OpsTTLCache(ttl_seconds=ttl_seconds, clock=lambda: self.now)
        self.requests: list[tuple[str, str]] = []
        self.tms_handler = tms_handler

        # Seed realistic persisted conversations & operations (read-only tests verify zero mutation).
        self.conv_store.create_conversation(
            conversation_id="C_RESCUED",
            awb="AWB_RESCUED",
            ndr_reason=NDRReasonCode.FUTURE_DELIVERY_REQUESTED,
            customer_language=CustomerLanguage.EN,
            conversation_status=ConversationStatus.RESOLVED,
            current_step="completed",
            structured_outcome={"workflow_stage": "completed", "last_tms_status": "succeeded"},
        )
        self.conv_store.create_conversation(
            conversation_id="C_PENDING_PAY",
            awb="AWB_PENDING_PAY",
            ndr_reason=NDRReasonCode.COD_NOT_READY,
            customer_language=CustomerLanguage.HI,
            conversation_status=ConversationStatus.RESOLVED,
            current_step="completed",
            structured_outcome={
                "workflow_stage": "completed",
                "last_tms_status": "succeeded",
                "payment_mode": "PREPAID_PENDING",
            },
        )
        self.conv_store.create_conversation(
            conversation_id="C_UNCERTAIN",
            awb="AWB_UNCERTAIN",
            ndr_reason=NDRReasonCode.ADDRESS_ISSUE,
            customer_language=CustomerLanguage.TA,
            conversation_status=ConversationStatus.ACTIVE,
            current_step="executing_uncertain",
            structured_outcome={"workflow_stage": "executing_uncertain", "last_tms_status": "pending"},
        )
        self.conv_store.create_conversation(
            conversation_id="C_ESCALATED",
            awb="AWB_RTO",
            ndr_reason=NDRReasonCode.CUSTOMER_REFUSED,
            customer_language=CustomerLanguage.EN,
            conversation_status=ConversationStatus.ESCALATED,
            current_step="manual_review",
            structured_outcome={"workflow_stage": "collecting"},
        )

        # Seed TMS operations
        c1 = self.ops_store.claim_operation(
            operation_type="reattempt", awb="AWB_RESCUED", payload={"date": "2026-12-24"}, operation_id="op-rescued"
        )
        self.ops_store.mark_succeeded(c1.record.operation_id, expected_owner_id=self.ops_store.owner_id)

        c2 = self.ops_store.claim_operation(
            operation_type="payment-mode", awb="AWB_PENDING_PAY", payload={"mode": "prepaid"}, operation_id="op-prepaid-pending"
        )
        self.ops_store.mark_succeeded(c2.record.operation_id, expected_owner_id=self.ops_store.owner_id)

        c3 = self.ops_store.claim_operation(
            operation_type="rto", awb="AWB_RTO", payload={"reason": "Refused"}, operation_id="op-rto"
        )
        self.ops_store.mark_succeeded(c3.record.operation_id, expected_owner_id=self.ops_store.owner_id)

        c4 = self.ops_store.claim_operation(
            operation_type="address", awb="AWB_UNCERTAIN", payload={"pincode": "600028"}, operation_id="op-uncertain"
        )
        self.ops_store.record_uncertain_error(
            c4.record.operation_id,
            "TMS_TIMEOUT: timed out calling 9876543210",
            expected_owner_id=self.ops_store.owner_id,
        )

        def _dispatch(request: httpx.Request) -> httpx.Response:
            self.requests.append((request.method, request.url.path))
            assert request.method == "GET", "Ops API must never issue non-GET TMS requests!"
            if self.tms_handler is not None:
                return self.tms_handler(request)
            if request.url.path == "/v1/ndr":
                return httpx.Response(
                    200,
                    json={"data": _sample_ndrs(), "page": 1, "per_page": 50, "total": 5, "next_page": None},
                )
            if request.url.path.startswith("/v1/shipments/"):
                awb = request.url.path.rsplit("/", 1)[-1]
                return httpx.Response(
                    200,
                    json={
                        "awb": awb,
                        "brand": "Mamaearth",
                        "status": "NDR",
                        "payment_mode": "COD",
                        "cod_amount": 600,
                        "opted_out": False,
                        "address": {"line1": "44 SECRET AVE", "city": "Chennai", "pincode": "600028"},
                        "timeline": [
                            {
                                "event": "NDR_CREATED",
                                "reason": "ADDRESS_ISSUE",
                                "timestamp": "2020-01-01T09:00:00+00:00",
                                "note": "Customer phone 9876543210 unreachable",
                            }
                        ],
                    },
                )
            return httpx.Response(404)

        self.client_obj = DelliveryTMSClient(
            base_url="https://tms.mock.local",
            api_key=self.api_key,
            max_retries=0,
            transport=httpx.MockTransport(_dispatch),
        )
        self.tms_service = TMSService(self.client_obj)
        self.service = OpsService(
            tms_service=self.tms_service,
            conversation_store=self.conv_store,
            idempotency_store=self.ops_store,
            cache=self.cache,
            tenant_id=compute_tenant_id(self.api_key),
        )
        self.app = create_app()
        self.app.dependency_overrides[get_ops_service] = lambda: self.service
        self.app.dependency_overrides[get_ops_metrics_service] = lambda: self.service
        self.app.dependency_overrides[get_ops_conversations_service] = lambda: self.service
        self.http = TestClient(self.app)


def test_ops_ndrs_filters_pagination_and_pii_stripping(tmp_path: Path):
    env = _OpsEnv(tmp_path)

    resp = env.http.get("/api/v1/ops/ndrs", params={"limit": 2, "offset": 0})
    assert resp.status_code == 200
    body = resp.json()
    assert body["data_source"] == "live_tms"
    assert body["cached"] is False
    assert body["total_matching"] == 5
    assert len(body["items"]) == 2

    serialized = json.dumps(body)
    for forbidden in ("9876543210", "SECRET NAME", "SECRET STREET", "OPS_SECRET_KEY"):
        assert forbidden not in serialized

    # Second call hits TTL cache (no extra TMS GET)
    resp_cached = env.http.get("/api/v1/ops/ndrs", params={"brand": "boAt"})
    assert resp_cached.status_code == 200
    assert resp_cached.json()["cached"] is True
    assert resp_cached.json()["total_matching"] == 2
    assert len(env.requests) == 1

    # Filter by reason, shipment status, and conversation status
    assert env.http.get("/api/v1/ops/ndrs", params={"reason_code": "COD_NOT_READY"}).json()["total_matching"] == 1
    assert env.http.get("/api/v1/ops/ndrs", params={"status": "RESCHEDULED"}).json()["total_matching"] == 1
    assert env.http.get("/api/v1/ops/ndrs", params={"conversation_status": "escalated"}).json()["total_matching"] == 1

    # Non-PII search matches city, MUST NOT match phone or street address
    assert env.http.get("/api/v1/ops/ndrs", params={"q": "Chennai"}).json()["total_matching"] == 1
    assert env.http.get("/api/v1/ops/ndrs", params={"q": "9876543210"}).json()["total_matching"] == 0
    assert env.http.get("/api/v1/ops/ndrs", params={"q": "SECRET STREET"}).json()["total_matching"] == 0


def test_ops_shipment_detail_sanitized_and_no_idempotency_key_exposed(tmp_path: Path):
    env = _OpsEnv(tmp_path)
    resp = env.http.get("/api/v1/ops/shipments/AWB_UNCERTAIN")
    assert resp.status_code == 200
    body = resp.json()
    assert body["awb"] == "AWB_UNCERTAIN"
    assert body["city"] == "Chennai"
    assert body["pincode"] == "600028"
    assert "UNCERTAIN_OPERATION" in body["indicators"]
    assert body["operations"][0]["status"] == "pending"
    assert body["operations"][0]["error_category"] == "TMS_TIMEOUT"
    # No idempotency key, phone, or street line1
    raw = json.dumps(body)
    assert "idempotency_key" not in raw
    assert "9876543210" not in raw
    assert "44 SECRET AVE" not in raw


def test_ops_conversations_filters_pagination_and_latest_by_awb(tmp_path: Path):
    env = _OpsEnv(tmp_path)
    # Add a newer conversation for AWB_RTO to verify get_latest_by_awb()
    env.conv_store.create_conversation(
        conversation_id="C_RTO_NEW",
        awb="AWB_RTO",
        ndr_reason=NDRReasonCode.CUSTOMER_REFUSED,
        customer_language=CustomerLanguage.HI,
        conversation_status=ConversationStatus.CLOSED,
        current_step="completed",
    )
    assert env.conv_store.get_latest_by_awb("AWB_RTO").conversation_id == "C_RTO_NEW"

    resp = env.http.get("/api/v1/ops/conversations", params={"awb": "AWB_RTO"})
    assert resp.status_code == 200
    assert resp.json()["total_matching"] == 2
    assert resp.json()["items"][0]["conversation_id"] == "C_RTO_NEW"

    filtered = env.http.get("/api/v1/ops/conversations", params={"language": "hi", "status": "resolved"})
    assert filtered.status_code == 200
    assert filtered.json()["total_matching"] == 1
    assert filtered.json()["items"][0]["conversation_id"] == "C_PENDING_PAY"


def test_ops_timeline_chronological_and_tms_degradation(tmp_path: Path):
    env = _OpsEnv(tmp_path)
    env.conv_store.add_message(
        message_id="M1",
        conversation_id="C_UNCERTAIN",
        sender=MessageSender.CUSTOMER,
        message_text="Call me at 9876543210",
        detected_intent="ADDRESS_ISSUE",
    )

    resp = env.http.get("/api/v1/ops/conversations/C_UNCERTAIN/timeline")
    assert resp.status_code == 200
    body = resp.json()
    assert body["data_source"] == "live_tms"
    assert body["tms_timeline_available"] is True
    assert body["total_entries"] == 3
    sources = [e["source"] for e in body["entries"]]
    # TMS event is 2020-01-01 -> must appear BEFORE 2026 SQLite records
    assert sources[0] == "tms_event"
    assert set(sources) == {"tms_event", "message", "tms_operation"}
    assert "9876543210" not in json.dumps(body)

    # Unknown conversation -> 404
    assert env.http.get("/api/v1/ops/conversations/NO_SUCH_CONV/timeline").status_code == 404

    # When TMS fails on timeline lookup, gracefully degrade and clearly label source.
    env_down = _OpsEnv(tmp_path / "down", tms_handler=lambda _r: httpx.Response(503))
    down_resp = env_down.http.get("/api/v1/ops/conversations/C_UNCERTAIN/timeline")
    assert down_resp.status_code == 200
    assert down_resp.json()["data_source"] == "conversations_only"
    assert down_resp.json()["tms_timeline_available"] is False


def test_ops_metrics_conservatively_excludes_prepaid_pending_and_uncertain(tmp_path: Path):
    env = _OpsEnv(tmp_path)
    resp = env.http.get("/api/v1/ops/metrics")
    assert resp.status_code == 200
    m = resp.json()

    assert m["data_source"] == "live_tms"
    assert m["total_ndrs"] == 5
    # ONLY AWB_RESCUED (succeeded reattempt) counts!
    # AWB_PENDING_PAY (PREPAID_PENDING) and AWB_UNCERTAIN (pending address) MUST NOT count.
    assert m["rescued_shipments"] == 1
    assert m["prepaid_pending_shipments"] == 1
    assert m["rto_confirmations"] == 1
    assert m["opted_out_shipments"] == 1
    assert m["uncertain_operations"] == 1
    # C_UNCERTAIN (active + executing_uncertain) + C_ESCALATED (escalated) = 2
    assert m["pending_conversations"] == 2
    assert m["rescue_rate"] == 0.2  # 1 / 5
    assert m["rescue_rate_denominator"] == "total_ndrs"
    assert len(m["by_reason"]) == 5
    assert any(b["key"] == "boAt" and b["total_ndrs"] == 2 and b["rescued_shipments"] == 1 for b in m["by_brand"])


def test_ops_cache_tenant_isolation_and_expiry_and_no_raw_key():
    now = 10.0
    cache = OpsTTLCache(ttl_seconds=20.0, clock=lambda: now)
    t_a = compute_tenant_id("RAW_KEY_ALPHA")
    t_b = compute_tenant_id("RAW_KEY_BETA")
    assert "RAW_KEY_ALPHA" not in t_a
    assert "RAW_KEY_BETA" not in t_b

    cache.set(t_a, "ndrs:all", ["A_ONLY"])
    assert cache.get(t_a, "ndrs:all") == (True, ["A_ONLY"])
    assert cache.get(t_b, "ndrs:all") == (False, None)

    now = 31.0  # Past 20s TTL
    assert cache.get(t_a, "ndrs:all") == (False, None)


def test_ops_ndrs_tms_failure_never_falls_back_to_local_jsonl(tmp_path: Path):
    env = _OpsEnv(tmp_path, tms_handler=lambda _r: httpx.Response(500))
    resp = env.http.get("/api/v1/ops/ndrs")
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "TMS_UPSTREAM_500"


@pytest.mark.parametrize("bad_ttl", [14.9, 30.1, 0.0, -5.0])
def test_ops_cache_ttl_config_bounds(bad_ttl: float):
    with pytest.raises(ValueError):
        Settings(ops_cache_ttl_seconds=bad_ttl)
