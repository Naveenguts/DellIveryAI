"""
In-process mocked HTTPX transport for safe offline Dellivery TMS demos.

Guarantees:
- Zero outbound HTTP requests to Dellivery TMS or any external host.
- Plugs directly into the existing `DelliveryTMSClient`, `TMSService`, and
  `SQLiteIdempotencyStore` so all retry, validation, and idempotency rules run
  identically to production.
- Labels every recorded timeline event clearly as a MOCK TMS action.
- Enforces idempotency-key deduplication for repeated POST requests.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import threading
from typing import Any

import httpx

DEMO_MOCK_BASE_URL = "https://mock-demo.tms.local"
DEMO_MOCK_API_KEY = "demo-mock-tms-key-no-live-calls"

_UNSERVICEABLE_PINCODES = frozenset({"000000", "999999"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _initial_demo_shipments() -> dict[str, dict[str, Any]]:
    now = _utc_now_iso()
    return {
        "DLVDEMO001": {
            "awb": "DLVDEMO001",
            "ndr_id": "NDR-DEMO-001",
            "brand": "DemoWear",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "status": "NDR",
            "payment_mode": "COD",
            "cod_amount": 499,
            "attempt_count": 1,
            "opted_out": False,
            "address": {"city": "Mumbai", "pincode": "400013"},
            "timeline": [
                {
                    "event": "DELIVERY_FAILED",
                    "status": "NDR",
                    "timestamp": now,
                    "note": "MOCK TMS seed shipment (no live TMS request)",
                }
            ],
        },
        "DLVDEMO002": {
            "awb": "DLVDEMO002",
            "ndr_id": "NDR-DEMO-002",
            "brand": "DemoHome",
            "reason_code": "ADDRESS_ISSUE",
            "status": "NDR",
            "payment_mode": "COD",
            "cod_amount": 899,
            "attempt_count": 1,
            "opted_out": False,
            "address": {"city": "Bengaluru", "pincode": "560001"},
            "timeline": [
                {
                    "event": "DELIVERY_FAILED",
                    "status": "NDR",
                    "timestamp": now,
                    "note": "MOCK TMS seed shipment (no live TMS request)",
                }
            ],
        },
    }


class DemoMockTMSTransport(httpx.AsyncBaseTransport):
    """Stateful in-memory mock transport emulating documented Dellivery TMS endpoints."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._shipments: dict[str, dict[str, Any]] = _initial_demo_shipments()
        self._idempotency_results: dict[str, dict[str, Any]] = {}
        self.recorded_requests: list[dict[str, Any]] = []

    def reset(self) -> None:
        with self._lock:
            self._shipments = _initial_demo_shipments()
            self._idempotency_results.clear()
            self.recorded_requests.clear()

    def _get_or_seed_shipment(self, awb: str) -> dict[str, Any]:
        clean = awb.strip().upper()
        if clean not in self._shipments:
            self._shipments[clean] = {
                "awb": clean,
                "ndr_id": f"NDR-{clean}",
                "brand": "DemoBrand",
                "reason_code": "CUSTOMER_NOT_REACHABLE",
                "status": "NDR",
                "payment_mode": "COD",
                "cod_amount": 499,
                "attempt_count": 1,
                "opted_out": False,
                "address": {"city": "Mumbai", "pincode": "400013"},
                "timeline": [
                    {
                        "event": "DELIVERY_FAILED",
                        "status": "NDR",
                        "timestamp": _utc_now_iso(),
                        "note": "MOCK TMS demo shipment (no live TMS request)",
                    }
                ],
            }
        return self._shipments[clean]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method.upper()
        body_bytes = await request.aread()
        body: dict[str, Any] = {}
        if body_bytes:
            try:
                parsed = json.loads(body_bytes.decode("utf-8"))
                if isinstance(parsed, dict):
                    body = parsed
            except ValueError:
                body = {}

        idem_key = request.headers.get("Idempotency-Key") or ""

        with self._lock:
            self.recorded_requests.append(
                {
                    "method": method,
                    "path": path,
                    "idempotency_key_present": bool(idem_key),
                    "mocked": True,
                    "timestamp": _utc_now_iso(),
                }
            )

            # GET /v1/ndr (supports optional awb, status, page, per_page and documented next_page)
            if method == "GET" and path == "/v1/ndr":
                params = request.url.params
                awb_filter = (params.get("awb") or "").strip().upper()
                status_filter = (params.get("status") or "").strip().lower()
                items = list(self._shipments.values())

                if awb_filter:
                    items = [s for s in items if s["awb"].upper() == awb_filter]
                    return httpx.Response(
                        200,
                        json={
                            "data": items,
                            "total": len(items),
                            "next_page": None,
                            "mocked": True,
                        },
                    )

                if status_filter == "open":
                    items = [
                        s
                        for s in items
                        if not s.get("opted_out") and s.get("status") not in {"RTO", "DELIVERED"}
                    ]
                elif status_filter == "closed":
                    items = [
                        s
                        for s in items
                        if s.get("opted_out") or s.get("status") in {"RTO", "DELIVERED"}
                    ]

                try:
                    page = max(1, int(params.get("page", "1")))
                except ValueError:
                    page = 1
                try:
                    per_page = max(1, min(200, int(params.get("per_page", "50"))))
                except ValueError:
                    per_page = 50

                total = len(items)
                start = (page - 1) * per_page
                end = start + per_page
                page_items = items[start:end]
                next_page = page + 1 if end < total else None

                return httpx.Response(
                    200,
                    json={
                        "data": page_items,
                        "page": page,
                        "per_page": per_page,
                        "total": total,
                        "next_page": next_page,
                        "mocked": True,
                    },
                )

            # GET /v1/shipments/{awb}
            if method == "GET" and path.startswith("/v1/shipments/") and path.count("/") == 3:
                awb = path.split("/")[3]
                shipment = self._get_or_seed_shipment(awb)
                return httpx.Response(200, json={**shipment, "mocked": True})

            # GET /v1/pincodes/{pincode}
            if method == "GET" and path.startswith("/v1/pincodes/"):
                pin = path.split("/")[-1].strip()
                valid = len(pin) == 6 and pin.isdigit() and pin[0] != "0"
                serviceable = valid and pin not in _UNSERVICEABLE_PINCODES
                return httpx.Response(
                    200,
                    json={
                        "pincode": pin,
                        "valid": valid,
                        "serviceable": serviceable,
                        "mocked": True,
                    },
                )

            # Idempotent POST replay protection
            if method == "POST" and idem_key and idem_key in self._idempotency_results:
                return httpx.Response(200, json=self._idempotency_results[idem_key])

            # POST /v1/shipments/{awb}/{action}
            parts = path.strip("/").split("/")
            if method == "POST" and len(parts) == 4 and parts[:2] == ["v1", "shipments"]:
                awb, action = parts[2], parts[3]
                shipment = self._get_or_seed_shipment(awb)
                now = _utc_now_iso()

                if action == "reattempt":
                    shipment["status"] = "RESCHEDULED"
                    shipment["timeline"].append(
                        {
                            "event": "MOCK_REATTEMPT_SCHEDULED",
                            "status": "RESCHEDULED",
                            "timestamp": now,
                            "note": (
                                f"MOCK TMS (no live request sent) — "
                                f"{body.get('date', '')} {body.get('slot', '')}".strip()
                            ),
                        }
                    )
                    resp = {"awb": shipment["awb"], "status": "RESCHEDULED", "mocked": True}
                elif action == "address":
                    shipment["status"] = "ADDRESS_UPDATED"
                    if isinstance(body.get("pincode"), str):
                        shipment["address"]["pincode"] = body["pincode"]
                    if isinstance(body.get("city"), str) and body["city"].strip():
                        shipment["address"]["city"] = body["city"].strip()
                    shipment["timeline"].append(
                        {
                            "event": "MOCK_ADDRESS_UPDATED",
                            "status": "ADDRESS_UPDATED",
                            "timestamp": now,
                            "note": "MOCK TMS (no live request sent) — address updated",
                        }
                    )
                    resp = {"awb": shipment["awb"], "status": "ADDRESS_UPDATED", "mocked": True}
                elif action == "payment-mode":
                    shipment["payment_mode"] = "PREPAID_PENDING"
                    shipment["timeline"].append(
                        {
                            "event": "MOCK_PAYMENT_MODE_UPDATED",
                            "status": "PREPAID_PENDING",
                            "timestamp": now,
                            "note": "MOCK TMS (no live request sent) — switched to PREPAID_PENDING",
                        }
                    )
                    resp = {"awb": shipment["awb"], "payment_mode": "PREPAID_PENDING", "mocked": True}
                elif action == "rto":
                    shipment["status"] = "RTO"
                    shipment["timeline"].append(
                        {
                            "event": "MOCK_RTO_CONFIRMED",
                            "status": "RTO",
                            "timestamp": now,
                            "note": "MOCK TMS (no live request sent) — RTO confirmed",
                        }
                    )
                    resp = {"awb": shipment["awb"], "status": "RTO", "mocked": True}
                elif action == "opt-out":
                    shipment["opted_out"] = True
                    shipment["timeline"].append(
                        {
                            "event": "MOCK_OPT_OUT",
                            "status": "OPTED_OUT",
                            "timestamp": now,
                            "note": "MOCK TMS (no live request sent) — customer opted out",
                        }
                    )
                    resp = {"awb": shipment["awb"], "opted_out": True, "mocked": True}
                else:
                    return httpx.Response(404, json={"error": {"message": f"Unsupported mock TMS action: {action}"}})

                if idem_key:
                    self._idempotency_results[idem_key] = resp
                return httpx.Response(200, json=resp)

            return httpx.Response(404, json={"error": {"message": f"Mock TMS does not handle {method} {path}"}})


_DEMO_TMS_LOCK = threading.Lock()
_DEMO_TMS_TRANSPORT: DemoMockTMSTransport | None = None


def get_demo_mock_tms_transport() -> DemoMockTMSTransport:
    """Return the process-wide in-memory mock TMS transport for demo mode."""
    global _DEMO_TMS_TRANSPORT
    with _DEMO_TMS_LOCK:
        if _DEMO_TMS_TRANSPORT is None:
            _DEMO_TMS_TRANSPORT = DemoMockTMSTransport()
        return _DEMO_TMS_TRANSPORT


def reset_demo_mock_tms_transport() -> None:
    """Reset the shared mock TMS transport state (intended for tests/demo reset)."""
    global _DEMO_TMS_TRANSPORT
    with _DEMO_TMS_LOCK:
        if _DEMO_TMS_TRANSPORT is not None:
            _DEMO_TMS_TRANSPORT.reset()
