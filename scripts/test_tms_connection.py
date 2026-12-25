r"""
Development-only script to verify read-only connectivity to the Dellivery TMS sandbox.

Safety & runtime guarantees:
- Reuses `DelliveryTMSClient` and `get_settings()` — no second HTTP client.
- Hard maximum total execution time: 30 seconds (`TOTAL_TIMEOUT_SECONDS`).
- Caps per-request timeout, retry count, and sleep/Retry-After waits so the
  script never hangs on slow responses or large `Retry-After` headers.
- Strictly READ-ONLY: executes ONLY:
  1. `GET /v1/ndr?status=open&page=1&per_page=50` (first page only, no pagination loop)
  2. `GET /v1/shipments/{awb}` (one shipment only)
  3. `GET /v1/pincodes/{pincode}` (one pincode only, if returned)
- Never calls POST, PUT, PATCH, or DELETE.
- Prints flushed progress lines before/after each request.
- Never prints `TMS_API_KEY`, `Authorization` headers, customer phone numbers,
  or full street addresses.
- Closes the HTTPX client cleanly via `async with`.

Run from the project root:
    .\.venv\Scripts\python.exe scripts\test_tms_connection.py
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import time
from typing import Any

# Ensure project root is importable when invoked directly as `python scripts\test_tms_connection.py`.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import get_settings
from app.core.logging_config import redact_phone_numbers
from app.integrations.tms_client import DelliveryTMSClient
from app.integrations.tms_exceptions import TMSConfigurationError, TMSError

TOTAL_TIMEOUT_SECONDS = 30.0
MAX_PER_REQUEST_TIMEOUT_SECONDS = 8.0
MAX_SMOKE_RETRIES = 1
MAX_SINGLE_SLEEP_SECONDS = 3.0

# Explicit allowlists of safe non-PII scalar fields to print from responses.
_SAFE_NDR_FIELDS = (
    "ndr_id",
    "awb",
    "brand",
    "reason_code",
    "status",
    "attempt_no",
    "attempted_at",
    "payment_mode",
    "cod_amount",
)
_SAFE_SHIPMENT_FIELDS = (
    "awb",
    "ndr_id",
    "brand",
    "status",
    "current_status",
    "payment_mode",
    "cod_amount",
    "attempt_no",
    "reason_code",
)
_SENSITIVE_KEY_TOKENS = (
    "phone",
    "mobile",
    "contact",
    "address",
    "line1",
    "line2",
    "street",
    "landmark",
    "name",
    "email",
    "token",
    "key",
    "secret",
    "auth",
    "customer",
)


def _log(start_time: float, message: str) -> None:
    """Print progress immediately (unbuffered) with elapsed seconds."""
    elapsed = time.monotonic() - start_time
    print(f"[+{elapsed:5.2f}s] {message}", flush=True)


def _remaining_seconds(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _sanitize_text(text: str, secret: str | None) -> str:
    """Remove any accidental secret token or 10-digit phone number from output text."""
    cleaned = text
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED_KEY]")
    return redact_phone_numbers(cleaned)


def _is_sensitive_key(key: str) -> bool:
    lower = key.lower()
    return any(tok in lower for tok in _SENSITIVE_KEY_TOKENS)


def _safe_scalar(value: Any, secret: str | None) -> Any:
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if isinstance(value, str):
        return _sanitize_text(value, secret)
    return f"<{type(value).__name__}>"


def _format_tms_error(exc: TMSError, secret: str | None) -> str:
    upstream_status = None
    upstream_code = None
    retry_after = None
    if isinstance(exc.details, dict):
        upstream_status = exc.details.get("upstream_status")
        upstream_code = exc.details.get("upstream_code")
        retry_after = exc.details.get("retry_after")
    parts = [f"error_code={exc.error_code}"]
    if upstream_status is not None:
        parts.append(f"http_status={upstream_status}")
    if upstream_code is not None:
        parts.append(f"upstream_code={upstream_code}")
    if retry_after is not None:
        parts.append(f"retry_after={retry_after}s")
    parts.append(f"message={_sanitize_text(exc.message, secret)}")
    return " | ".join(parts)


def _find_ndr_records(payload: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]]]:
    """
    Locate the list of NDR dicts without assuming a single undocumented field name.
    Returns `(container_key, records)`.
    """
    preferred_keys = ("items", "data", "ndrs", "events", "results")
    for key in preferred_keys:
        val = payload.get(key)
        if isinstance(val, list) and all(isinstance(item, dict) for item in val):
            return key, val

    for key, val in payload.items():
        if isinstance(val, list) and val and all(isinstance(item, dict) for item in val):
            return key, val
        if isinstance(val, list) and not val:
            return key, []

    return None, []


def _extract_awb(record: dict[str, Any]) -> str | None:
    awb = record.get("awb")
    if isinstance(awb, str) and awb.strip():
        return awb.strip()
    nested_shipment = record.get("shipment")
    if isinstance(nested_shipment, dict):
        nested_awb = nested_shipment.get("awb")
        if isinstance(nested_awb, str) and nested_awb.strip():
            return nested_awb.strip()
    return None


def _extract_pincode(payload: dict[str, Any]) -> str | None:
    """Safely extract a 6-digit pincode string if present on the shipment/NDR response."""
    candidates: list[dict[str, Any]] = [payload]
    for nested_key in ("address", "shipment", "destination"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            candidates.append(nested)
            deep_addr = nested.get("address")
            if isinstance(deep_addr, dict):
                candidates.append(deep_addr)

    for obj in candidates:
        pin = obj.get("pincode")
        if pin is None:
            continue
        pin_str = str(pin).strip()
        if len(pin_str) == 6 and pin_str.isdigit():
            return pin_str
    return None


def _print_safe_summary(title: str, mapping: dict[str, Any], secret: str | None) -> None:
    print(f"  {title}:", flush=True)
    if not mapping:
        print("    (no safe summary fields found)", flush=True)
        return
    for k, v in mapping.items():
        print(f"    - {k}: {_safe_scalar(v, secret)}", flush=True)


async def _run_read_only_checks(
    client: DelliveryTMSClient,
    *,
    api_key: str,
    start_time: float,
    deadline: float,
) -> int:
    overall_ok = True

    async with client:
        # ------------------------------------------------------------------
        # Step 1: GET /v1/ndr?status=open&page=1&per_page=50 (first page only)
        # ------------------------------------------------------------------
        _log(start_time, "[1/3] Sending GET /v1/ndr?status=open&page=1&per_page=50 ...")
        selected_awb: str | None = None
        fallback_pincode: str | None = None

        try:
            ndr_page = await asyncio.wait_for(
                client.get_ndrs(status="open", page=1, per_page=50),
                timeout=max(0.1, _remaining_seconds(deadline)),
            )
            container_key, ndr_records = _find_ndr_records(ndr_page)
            _log(start_time, "[1/3] HTTP 2xx SUCCESS")
            print(f"  Top-level keys: {sorted(ndr_page.keys())}", flush=True)
            print(f"  next_page     : {ndr_page.get('next_page')!r}", flush=True)
            print(f"  Records key   : {container_key!r} (count={len(ndr_records)})", flush=True)

            if not ndr_records:
                print("\n[INFO] No open NDR records were returned on page 1.", flush=True)
                print("       Skipping shipment and pincode checks (will not invent an AWB).", flush=True)
                return 0

            first_ndr = ndr_records[0]
            ndr_summary = {k: first_ndr[k] for k in _SAFE_NDR_FIELDS if k in first_ndr}
            print(f"  First NDR keys: {sorted(first_ndr.keys())}", flush=True)
            _print_safe_summary("First NDR (safe fields)", ndr_summary, api_key)

            selected_awb = _extract_awb(first_ndr)
            fallback_pincode = _extract_pincode(first_ndr)
            if not selected_awb:
                print("\n[INFO] Returned NDR record did not contain a readable 'awb' field.", flush=True)
                print("       Skipping shipment and pincode checks (will not invent an AWB).", flush=True)
                return 0
        except TimeoutError:
            _log(start_time, "[1/3] FAILED | Timed out waiting for /v1/ndr response.")
            return 1
        except TMSError as exc:
            _log(start_time, f"[1/3] FAILED | {_format_tms_error(exc, api_key)}")
            return 1

        # ------------------------------------------------------------------
        # Step 2: GET /v1/shipments/{awb} (one shipment only)
        # ------------------------------------------------------------------
        if _remaining_seconds(deadline) <= 0:
            _log(start_time, "[STOP] 30s total time budget reached before shipment check.")
            return 1

        _log(start_time, f"[2/3] Sending GET /v1/shipments/{selected_awb} ...")
        pincode: str | None = None
        pincode_source: str | None = None

        try:
            shipment_resp = await asyncio.wait_for(
                client.get_shipment(selected_awb),
                timeout=max(0.1, _remaining_seconds(deadline)),
            )
            _log(start_time, "[2/3] HTTP 2xx SUCCESS")
            print(f"  Top-level keys: {sorted(shipment_resp.keys())}", flush=True)

            shipment_summary: dict[str, Any] = {
                k: shipment_resp[k] for k in _SAFE_SHIPMENT_FIELDS if k in shipment_resp
            }
            if isinstance(shipment_resp.get("shipment"), dict):
                nested = shipment_resp["shipment"]
                print(f"  shipment keys : {sorted(nested.keys())}", flush=True)
                for k in _SAFE_SHIPMENT_FIELDS:
                    if k in nested and k not in shipment_summary:
                        shipment_summary[k] = nested[k]
            if isinstance(shipment_resp.get("timeline"), list):
                shipment_summary["timeline_event_count"] = len(shipment_resp["timeline"])
            if isinstance(shipment_resp.get("address"), dict) and "city" in shipment_resp["address"]:
                shipment_summary["address.city"] = shipment_resp["address"]["city"]

            _print_safe_summary("Shipment summary (safe fields)", shipment_summary, api_key)

            shipment_pin = _extract_pincode(shipment_resp)
            if shipment_pin:
                pincode = shipment_pin
                pincode_source = "shipment"
            elif fallback_pincode:
                pincode = fallback_pincode
                pincode_source = "ndr"
        except TimeoutError:
            overall_ok = False
            _log(start_time, "[2/3] FAILED | Timed out waiting for shipment response.")
        except TMSError as exc:
            overall_ok = False
            _log(start_time, f"[2/3] FAILED | {_format_tms_error(exc, api_key)}")

        # ------------------------------------------------------------------
        # Step 3: GET /v1/pincodes/{pincode} (one pincode only, if available)
        # ------------------------------------------------------------------
        if not pincode:
            _log(start_time, "[3/3] SKIP | No 6-digit pincode available in returned shipment/NDR.")
        elif _remaining_seconds(deadline) <= 0:
            overall_ok = False
            _log(start_time, "[3/3] SKIP | 30s total time budget reached before pincode check.")
        else:
            _log(
                start_time,
                f"[3/3] Sending GET /v1/pincodes/{pincode} (from {pincode_source}) ...",
            )
            try:
                pin_resp = await asyncio.wait_for(
                    client.check_pincode(pincode),
                    timeout=max(0.1, _remaining_seconds(deadline)),
                )
                _log(start_time, "[3/3] HTTP 2xx SUCCESS")
                print(f"  Top-level keys: {sorted(pin_resp.keys())}", flush=True)
                safe_pin_summary = {
                    k: v
                    for k, v in pin_resp.items()
                    if not _is_sensitive_key(k) and isinstance(v, (bool, int, float, str, type(None)))
                }
                _print_safe_summary("Pincode response (safe fields)", safe_pin_summary, api_key)
            except TimeoutError:
                overall_ok = False
                _log(start_time, "[3/3] FAILED | Timed out waiting for pincode response.")
            except TMSError as exc:
                overall_ok = False
                _log(start_time, f"[3/3] FAILED | {_format_tms_error(exc, api_key)}")

    return 0 if overall_ok else 1


async def main() -> int:
    start_time = time.monotonic()
    deadline = start_time + TOTAL_TIMEOUT_SECONDS
    settings = get_settings()
    api_key = settings.tms_api_key

    effective_timeout = min(settings.tms_timeout, MAX_PER_REQUEST_TIMEOUT_SECONDS)
    effective_retries = min(settings.tms_max_retries, MAX_SMOKE_RETRIES)

    print("=== Dellivery TMS Sandbox Read-Only Connectivity Test ===", flush=True)
    print(f"Base URL          : {settings.tms_base_url}", flush=True)
    print(f"API Key Set       : {'yes' if api_key else 'no'}", flush=True)
    print(f"Configured Timeout: {settings.tms_timeout}s (smoke cap: {effective_timeout}s)", flush=True)
    print(f"Configured Retries: {settings.tms_max_retries} (smoke cap: {effective_retries})", flush=True)
    print(f"Total Time Limit  : {TOTAL_TIMEOUT_SECONDS:.0f}s", flush=True)

    if not api_key or api_key == "your_tms_api_key_here":
        _log(
            start_time,
            "[FAIL] TMS_API_KEY is missing or still set to the placeholder value in .env.",
        )
        return 1

    async def bounded_sleep(seconds: float) -> None:
        """
        Prevent large `Retry-After` headers or backoff delays from exceeding
        this smoke script's 30-second deadline.
        """
        remaining = _remaining_seconds(deadline)
        if seconds > MAX_SINGLE_SLEEP_SECONDS or seconds >= remaining:
            _log(
                start_time,
                f"[ABORT WAIT] TMS requested wait of {seconds:.2f}s "
                f"(exceeds smoke limit {MAX_SINGLE_SLEEP_SECONDS:.1f}s or remaining {remaining:.2f}s).",
            )
            raise TimeoutError(f"Retry wait ({seconds:.2f}s) exceeded smoke-test budget.")
        _log(start_time, f"[WAIT] Retrying in {seconds:.2f}s ...")
        await asyncio.sleep(seconds)

    try:
        client = DelliveryTMSClient(
            settings=settings,
            timeout=effective_timeout,
            max_retries=effective_retries,
            sleep=bounded_sleep,
            base_backoff=0.5,
            max_backoff=2.0,
        )
    except TMSConfigurationError as exc:
        _log(start_time, f"[FAIL] Configuration error: {_format_tms_error(exc, api_key)}")
        return 1

    try:
        rc = await asyncio.wait_for(
            _run_read_only_checks(
                client,
                api_key=api_key,
                start_time=start_time,
                deadline=deadline,
            ),
            timeout=max(0.1, _remaining_seconds(deadline)),
        )
    except TimeoutError:
        _log(start_time, f"[FAIL] Total execution exceeded {TOTAL_TIMEOUT_SECONDS:.0f}s limit; aborted.")
        await client.aclose()
        return 1

    _log(start_time, f"=== Result: {'SUCCESS' if rc == 0 else 'COMPLETED WITH ERRORS'} ===")
    return rc


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
