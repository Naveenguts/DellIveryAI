r"""
Safe, hardened, interactive sandbox write-verification script for Dellivery TMS.

Safety guarantees:
- Reuses existing `DelliveryTMSClient`, `SQLiteIdempotencyStore`, and `TMSService`.
- Refuses to run unless `TMS_BASE_URL` points to the official sandbox host
  (`https://d2fx6o52qv8n2b.cloudfront.net`) and a sandbox API key is set.
- Uses an isolated SQLite DB (`data/sandbox_verify_ops.db`, git-ignored).
- Default mode is READ-ONLY / DRY-RUN. Zero POST requests are sent unless
  `--execute` is passed, you confirm exact `YES` after reviewing ALL 5 baseline
  shipment states, AND you confirm exact `YES` separately before EACH POST.
- Enforces 5 DISTINCT AWBs and 5 UNIQUE SQLite operation IDs.
- Validates every shipment's baseline state (and pincode for address updates)
  before allowing that write; aborts that operation if baseline GET or validation fails.
- Uses explicit field allowlists and strict error categories — never prints
  `saved.error_summary`, raw API errors, customer names/phones/emails, addresses,
  API keys, Authorization headers, payment URLs, or arbitrary nested objects.
- After any timeout, 5xx, or uncertain outcome, performs GET verification, flags
  any SQLite vs TMS disagreement, and never retries with a new idempotency key.

Usage examples (PowerShell):
    # 1. Read-only: list candidate open NDR AWBs grouped by reason_code
    .\.venv\Scripts\python.exe scripts\verify_tms_writes.py --list-candidates

    # 2. Dry-run (default, zero POST requests)
    .\.venv\Scripts\python.exe scripts\verify_tms_writes.py `
      --awb-reattempt AWB1 --awb-address AWB2 --awb-prepaid AWB3 `
      --awb-rto AWB4 --awb-optout AWB5

    # 3. Interactive execution (review all 5 baselines, then YES per POST)
    .\.venv\Scripts\python.exe scripts\verify_tms_writes.py --execute `
      --awb-reattempt AWB1 --awb-address AWB2 --awb-prepaid AWB3 `
      --awb-rto AWB4 --awb-optout AWB5
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.logging_config import redact_phone_numbers
from app.integrations.idempotency_store import SQLiteIdempotencyStore
from app.integrations.tms_client import DelliveryTMSClient
from app.integrations.tms_exceptions import (
    TMSRateLimitError,
    TMSServerError,
    TMSTimeoutError,
    TMSConnectionError,
    TMSInvalidResponseError,
    TMSError,
)
from app.services.tms_service import TMSService

SANDBOX_HOST = "d2fx6o52qv8n2b.cloudfront.net"
VERIFY_DB_PATH = PROJECT_ROOT / "data" / "sandbox_verify_ops.db"
IST = timezone(timedelta(hours=5, minutes=30))

# Synthetic, non-PII test address (Bengaluru pincode 560038).
TEST_ADDRESS = {
    "line1": "Unit 101, Sandbox Test Park",
    "landmark": "Near Test Gate",
    "city": "Bengaluru",
    "pincode": "560038",
}

# Explicit allowlist of safe scalar fields allowed in POST response summaries.
_SAFE_POST_FIELDS = frozenset(
    {
        "ok",
        "status",
        "mode",
        "payment_mode",
        "opted_out",
        "next_attempt",
        "scheduled",
        "updated",
        "rto",
        "duplicate",
        "operation_id",
        "operation_type",
        "awb",
        "pincode",
        "city",
        "valid",
        "serviceable",
    }
)

# Known safe error category tokens extracted from SQLite `error_summary` (never printed raw).
_KNOWN_ERROR_CATEGORIES = (
    "TMS_TIMEOUT",
    "TMS_RATE_LIMITED",
    "TMS_AUTH_ERROR",
    "TMS_CONNECTION_ERROR",
    "TMS_INVALID_RESPONSE",
    "TMS_IDEMPOTENCY_CONFLICT",
    "TMS_OPERATION_IN_PROGRESS",
    "TMS_CONFIG_ERROR",
    "TMS_UPSTREAM_5",
    "TMS_HTTP_4",
)

_BEARER_RE = re.compile(r"(?i)bearer\s+\S+")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_URL_RE = re.compile(r"https?://\S+")


def _sanitize_text(text: str, secret: str | None) -> str:
    """Defense-in-depth sanitizer removing secrets, emails, URLs, bearer tokens, and phones."""
    cleaned = text
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED_KEY]")
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", cleaned)
    cleaned = _URL_RE.sub("[REDACTED_URL]", cleaned)
    return redact_phone_numbers(cleaned)


def _safe_error_category(error_summary: str | None) -> str:
    """Map SQLite `error_summary` to a safe category label — never prints raw text."""
    if not error_summary:
        return "NONE"
    upper = error_summary.upper()
    for token in _KNOWN_ERROR_CATEGORIES:
        if token in upper:
            if token == "TMS_UPSTREAM_5":
                return "TMS_SERVER_5XX"
            if token == "TMS_HTTP_4":
                return "TMS_CLIENT_4XX"
            return token
    if "TIMEOUT" in upper:
        return "TMS_TIMEOUT"
    if "CANCEL" in upper:
        return "CANCELLED"
    return "UNCERTAIN_ERROR"


def _safe_error(exc: Exception) -> str:
    """
    Format an exception using ONLY error code / exception class and numeric HTTP status.
    Never prints raw upstream messages that could contain PII, names, addresses, or URLs.
    """
    if isinstance(exc, AppError):
        upstream_status = None
        if isinstance(exc.details, dict):
            raw_status = exc.details.get("upstream_status")
            if isinstance(raw_status, int):
                upstream_status = raw_status
        if upstream_status is not None:
            return f"{exc.error_code} (http_status={upstream_status})"
        return exc.error_code
    return type(exc).__name__


def _safe_allowlisted_scalar(value: Any, secret: str | None) -> Any:
    """Permit only booleans, numbers, None, or short clean non-URL/non-PII strings."""
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if isinstance(value, str):
        if len(value) > 64 or "@" in value or "://" in value or "bearer " in value.lower():
            return "[REDACTED]"
        return _sanitize_text(value, secret)
    return "[OMITTED_OBJECT]"


def _safe_post_summary(payload: dict[str, Any], secret: str | None) -> dict[str, Any]:
    """
    Summarize a POST response using ONLY an explicit allowlist of safe scalar fields.
    Top-level key names are included as schema metadata; arbitrary values and nested
    objects are never printed.
    """
    safe_fields: dict[str, Any] = {}
    for key in sorted(_SAFE_POST_FIELDS):
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, (dict, list)):
            continue
        safe_fields[key] = _safe_allowlisted_scalar(value, secret)
    return {
        "top_level_keys": sorted(payload.keys()),
        "allowlisted_fields": safe_fields,
    }


def _safe_shipment_snapshot(payload: dict[str, Any], secret: str | None) -> dict[str, Any]:
    """Build a strictly allowlisted non-PII snapshot of a shipment GET response."""
    addr = payload.get("address") if isinstance(payload.get("address"), dict) else {}
    timeline = payload.get("timeline")
    return {
        "awb": _safe_allowlisted_scalar(payload.get("awb"), secret),
        "status": _safe_allowlisted_scalar(payload.get("status"), secret),
        "payment_mode": _safe_allowlisted_scalar(payload.get("payment_mode"), secret),
        "cod_amount": _safe_allowlisted_scalar(payload.get("cod_amount"), secret),
        "opted_out": _safe_allowlisted_scalar(payload.get("opted_out"), secret),
        "next_attempt": _safe_allowlisted_scalar(payload.get("next_attempt"), secret),
        "address.city": _safe_allowlisted_scalar(addr.get("city"), secret),
        "address.pincode": _safe_allowlisted_scalar(addr.get("pincode"), secret),
        "timeline_count": len(timeline) if isinstance(timeline, list) else None,
    }


def _next_valid_reattempt_date() -> str:
    """Return the next valid non-Sunday IST date within today..+3 days."""
    today = datetime.now(IST).date()
    for offset in (1, 2, 3, 0):
        candidate = today + timedelta(days=offset)
        if candidate.weekday() != 6:
            return candidate.isoformat()
    raise RuntimeError("No valid non-Sunday reattempt date found within IST window.")


def _validate_sandbox_config(base_url: str, api_key: str | None) -> None:
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or parsed.netloc.lower() != SANDBOX_HOST:
        raise SystemExit(
            f"[ABORT] Refusing to run: TMS_BASE_URL must be https://{SANDBOX_HOST}. "
            "Never run this script against production."
        )
    if not api_key or api_key == "your_tms_api_key_here":
        raise SystemExit("[ABORT] TMS_API_KEY is missing or still set to a placeholder in .env.")


def _validate_distinct_awbs(awb_map: dict[str, str]) -> dict[str, str]:
    normalized = {k: v.strip().upper() for k, v in awb_map.items()}
    if any(not v for v in normalized.values()):
        raise SystemExit("[ABORT] All 5 AWB arguments must be non-empty.")
    if len(set(normalized.values())) != len(normalized):
        raise SystemExit(
            "[ABORT] All 5 operations must use DISTINCT sandbox AWBs. "
            "Never share an AWB across write verification tests."
        )
    return normalized


def _validate_unique_operation_ids(steps: list[dict[str, Any]]) -> None:
    op_ids = [step["operation_id"] for step in steps]
    if any(not op_id or not str(op_id).strip() for op_id in op_ids):
        raise SystemExit("[ABORT] Every step must have a non-empty operation_id.")
    if len(set(op_ids)) != len(op_ids):
        raise SystemExit("[ABORT] SQLite operation IDs must all be unique.")


def validate_shipment_precondition(
    op_name: str,
    expected_awb: str,
    snapshot: dict[str, Any],
    pincode_resp: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """
    Validate that the shipment exists and is in an appropriate baseline state
    for the intended write operation.
    """
    actual_awb = snapshot.get("awb")
    if not isinstance(actual_awb, str) or actual_awb.strip().upper() != expected_awb.upper():
        return False, "Baseline shipment AWB missing or mismatched."

    status_upper = str(snapshot.get("status") or "").strip().upper()
    opted_out = snapshot.get("opted_out")
    payment_mode = str(snapshot.get("payment_mode") or "").strip().upper()

    if opted_out is True:
        return False, "Shipment is already opted out."

    if op_name in ("reattempt", "address", "prepaid", "rto"):
        if status_upper != "NDR":
            return False, f"Expected status 'NDR' before {op_name}, got {status_upper or 'missing'!r}."

    if op_name == "prepaid" and payment_mode != "COD":
        return False, f"Expected payment_mode 'COD' before prepaid switch, got {payment_mode or 'missing'!r}."

    if op_name == "address":
        if not isinstance(pincode_resp, dict):
            return False, "Missing pincode verification response."
        if pincode_resp.get("valid") is not True:
            return False, "Target pincode could not be confirmed as valid."
        if pincode_resp.get("serviceable") is not True:
            return False, "Target pincode could not be confirmed as serviceable."

    return True, "OK"


def detect_state_disagreements(
    op_name: str,
    before_snap: dict[str, Any],
    after_snap: dict[str, Any] | None,
    *,
    post_succeeded: bool,
    db_status: str | None,
    target_pincode: str | None = None,
) -> list[str]:
    """Compare SQLite persisted status against POST outcome and post-write GET state."""
    warnings: list[str] = []

    if post_succeeded and db_status != "succeeded":
        warnings.append(
            f"POST returned 2xx but SQLite status is {db_status!r} (expected 'succeeded')."
        )
    if not post_succeeded and db_status == "succeeded":
        warnings.append(
            "POST raised an exception but SQLite status is 'succeeded'."
        )

    if after_snap is None:
        return warnings

    before_tl = before_snap.get("timeline_count")
    after_tl = after_snap.get("timeline_count")
    timeline_grew = (
        isinstance(before_tl, int) and isinstance(after_tl, int) and after_tl > before_tl
    )
    state_changed = timeline_grew or any(
        before_snap.get(field) != after_snap.get(field)
        for field in ("status", "payment_mode", "opted_out", "next_attempt", "address.city", "address.pincode")
    )

    if db_status == "pending" and state_changed:
        warnings.append(
            "SQLite status is 'pending' (uncertain), but GET shows TMS shipment state changed! "
            "Do NOT retry with a new idempotency key."
        )

    if db_status == "succeeded":
        expected_ok = True
        if op_name == "optout" and after_snap.get("opted_out") is not True:
            expected_ok = False
        elif op_name == "prepaid" and str(after_snap.get("payment_mode") or "").upper() not in {
            "PREPAID_PENDING",
            "PREPAID",
        }:
            expected_ok = False
        elif op_name == "address" and target_pincode and str(after_snap.get("address.pincode") or "") != target_pincode:
            expected_ok = False
        elif not state_changed:
            expected_ok = False

        if not expected_ok:
            warnings.append(
                "SQLite status is 'succeeded', but GET did not confirm the expected TMS state change."
            )

    return warnings


def _confirm_exact_yes(prompt_text: str) -> bool:
    try:
        answer = input(prompt_text)
    except EOFError:
        return False
    return answer.strip() == "YES"


def _is_uncertain_exception(exc: Exception) -> bool:
    return isinstance(
        exc,
        (
            TMSTimeoutError,
            TMSServerError,
            TMSConnectionError,
            TMSInvalidResponseError,
            TMSRateLimitError,
            TimeoutError,
        ),
    )


async def _list_candidates(client: DelliveryTMSClient, secret: str | None) -> int:
    print("\n=== Read-Only Candidate Open NDRs (page 1, per_page=50) ===", flush=True)
    try:
        page = await client.get_ndrs(status="open", page=1, per_page=50)
    except TMSError as exc:
        print(f"[FAIL] {_safe_error(exc)}", flush=True)
        return 1

    records = page.get("data")
    if not isinstance(records, list) or not records:
        print("[INFO] No open NDR records returned on page 1.", flush=True)
        return 0

    by_reason: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        reason = str(rec.get("reason_code", "UNKNOWN"))
        by_reason.setdefault(reason, []).append(rec)

    for reason, items in sorted(by_reason.items()):
        print(f"\n{reason} (shown: {min(3, len(items))} of {len(items)}):", flush=True)
        for item in items[:3]:
            print(
                f"  - awb={_safe_allowlisted_scalar(item.get('awb'), secret)} "
                f"ndr_id={_safe_allowlisted_scalar(item.get('ndr_id'), secret)} "
                f"brand={_safe_allowlisted_scalar(item.get('brand'), secret)} "
                f"attempt_no={_safe_allowlisted_scalar(item.get('attempt_no'), secret)} "
                f"payment_mode={_safe_allowlisted_scalar(item.get('payment_mode'), secret)} "
                f"cod_amount={_safe_allowlisted_scalar(item.get('cod_amount'), secret)}",
                flush=True,
            )
    return 0


async def _fetch_ndr_summary(client: DelliveryTMSClient, awb: str, secret: str | None) -> dict[str, Any]:
    resp = await client.get_ndrs(awb=awb)
    data = resp.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return {
            "ndr_id": _safe_allowlisted_scalar(data[0].get("ndr_id"), secret),
            "reason_code": _safe_allowlisted_scalar(data[0].get("reason_code"), secret),
            "attempt_no": _safe_allowlisted_scalar(data[0].get("attempt_no"), secret),
        }
    return {"count": len(data) if isinstance(data, list) else None}


def _build_steps(service: TMSService, awbs: dict[str, str], reattempt_date: str) -> list[dict[str, Any]]:
    steps = [
        {
            "op_name": "reattempt",
            "label": "1/5 REATTEMPT",
            "method": "POST",
            "endpoint": f"/v1/shipments/{awbs['reattempt']}/reattempt",
            "awb": awbs["reattempt"],
            "operation_id": f"sandbox-verify:reattempt:{awbs['reattempt']}:v1",
            "summary": {"date": reattempt_date, "slot": "afternoon", "note": "Sandbox verification"},
            "check_pincode": False,
            "verify_ndr": True,
            "call": lambda op_id: service.schedule_reattempt(
                awbs["reattempt"],
                delivery_date=reattempt_date,
                slot="afternoon",
                note="Sandbox verification",
                operation_id=op_id,
            ),
        },
        {
            "op_name": "address",
            "label": "2/5 ADDRESS UPDATE",
            "method": "POST",
            "endpoint": f"/v1/shipments/{awbs['address']}/address",
            "awb": awbs["address"],
            "operation_id": f"sandbox-verify:address:{awbs['address']}:v1",
            "summary": {
                "line1": "<synthetic-redacted>",
                "landmark": "<synthetic-redacted>",
                "city": TEST_ADDRESS["city"],
                "pincode": TEST_ADDRESS["pincode"],
                "verify_pincode": True,
            },
            "check_pincode": True,
            "verify_ndr": False,
            "call": lambda op_id: service.update_address(
                awbs["address"],
                line1=TEST_ADDRESS["line1"],
                landmark=TEST_ADDRESS["landmark"],
                city=TEST_ADDRESS["city"],
                pincode=TEST_ADDRESS["pincode"],
                verify_pincode=True,
                operation_id=op_id,
            ),
        },
        {
            "op_name": "prepaid",
            "label": "3/5 COD TO PREPAID",
            "method": "POST",
            "endpoint": f"/v1/shipments/{awbs['prepaid']}/payment-mode",
            "awb": awbs["prepaid"],
            "operation_id": f"sandbox-verify:prepaid:{awbs['prepaid']}:v1",
            "summary": {"mode": "prepaid"},
            "check_pincode": False,
            "verify_ndr": False,
            "call": lambda op_id: service.switch_to_prepaid(
                awbs["prepaid"],
                operation_id=op_id,
            ),
        },
        {
            "op_name": "rto",
            "label": "4/5 CONFIRM RTO",
            "method": "POST",
            "endpoint": f"/v1/shipments/{awbs['rto']}/rto",
            "awb": awbs["rto"],
            "operation_id": f"sandbox-verify:rto:{awbs['rto']}:v1",
            "summary": {"reason": "Sandbox refusal verification"},
            "check_pincode": False,
            "verify_ndr": True,
            "call": lambda op_id: service.confirm_rto(
                awbs["rto"],
                reason="Sandbox refusal verification",
                operation_id=op_id,
            ),
        },
        {
            "op_name": "optout",
            "label": "5/5 OPT-OUT",
            "method": "POST",
            "endpoint": f"/v1/shipments/{awbs['optout']}/opt-out",
            "awb": awbs["optout"],
            "operation_id": f"sandbox-verify:optout:{awbs['optout']}:v1",
            "summary": {},
            "check_pincode": False,
            "verify_ndr": False,
            "call": lambda op_id: service.opt_out(
                awbs["optout"],
                operation_id=op_id,
            ),
        },
    ]
    _validate_unique_operation_ids(steps)
    return steps


async def _run_verification(args: argparse.Namespace) -> int:
    settings = get_settings()
    _validate_sandbox_config(settings.tms_base_url, settings.tms_api_key)
    api_key = settings.tms_api_key

    print("=== Dellivery TMS Sandbox Write Verification ===", flush=True)
    print(f"Sandbox URL : {settings.tms_base_url}", flush=True)
    print(
        f"Mode        : {'EXECUTE (baseline review + YES per write)' if args.execute else 'DRY-RUN (read-only)'}",
        flush=True,
    )
    print(f"SQLite Store: {VERIFY_DB_PATH}", flush=True)

    async with DelliveryTMSClient(settings=settings) as client:
        if args.list_candidates:
            return await _list_candidates(client, api_key)

        awbs = _validate_distinct_awbs(
            {
                "reattempt": args.awb_reattempt or "",
                "address": args.awb_address or "",
                "prepaid": args.awb_prepaid or "",
                "rto": args.awb_rto or "",
                "optout": args.awb_optout or "",
            }
        )

        store = SQLiteIdempotencyStore(
            VERIFY_DB_PATH,
            lease_seconds=settings.tms_operation_lease_seconds,
        )
        service = TMSService(
            client,
            idempotency_store=store,
            operation_timeout_seconds=settings.tms_operation_timeout_seconds,
        )
        steps = _build_steps(service, awbs, _next_valid_reattempt_date())

        # ------------------------------------------------------------------
        # Phase 1: Collect and validate ALL 5 baseline states BEFORE any write
        # ------------------------------------------------------------------
        print("\n=== Phase 1: Baseline GET Inspection (all 5 shipments) ===", flush=True)
        baselines: list[dict[str, Any]] = []

        for step in steps:
            entry: dict[str, Any] = {
                "step": step,
                "snapshot": None,
                "eligible": False,
                "reason": "Baseline GET failed.",
            }
            print(f"\n[{step['label']}] awb={step['awb']} operation_id={step['operation_id']}", flush=True)
            print(f"  Planned    : {step['method']} {step['endpoint']}", flush=True)
            print(f"  Summary    : {step['summary']}", flush=True)

            try:
                before_raw = await service.get_shipment(step["awb"])
                snapshot = _safe_shipment_snapshot(before_raw, api_key)
                entry["snapshot"] = snapshot
                pin_resp = None
                if step["check_pincode"]:
                    pin_resp = await service.check_pincode_serviceability(TEST_ADDRESS["pincode"])
                    print(
                        f"  GET Pincode: pincode={pin_resp.get('pincode')} "
                        f"valid={pin_resp.get('valid')} serviceable={pin_resp.get('serviceable')}",
                        flush=True,
                    )
                eligible, reason = validate_shipment_precondition(
                    step["op_name"],
                    step["awb"],
                    snapshot,
                    pincode_resp=pin_resp,
                )
                entry["eligible"] = eligible
                entry["reason"] = reason
                print(f"  GET Before : {snapshot}", flush=True)
                print(f"  Eligibility: {'ELIGIBLE' if eligible else 'BLOCKED'} ({reason})", flush=True)
            except Exception as exc:
                entry["eligible"] = False
                entry["reason"] = f"Baseline GET failed: {_safe_error(exc)}"
                print(f"  [ABORT] {entry['reason']}", flush=True)

            baselines.append(entry)

        if not args.execute:
            print("\n[DRY-RUN] No POST requests were sent. Pass --execute for interactive run.", flush=True)
            return 0

        eligible_count = sum(1 for item in baselines if item["eligible"])
        if eligible_count == 0:
            print("\n[ABORT] Zero eligible operations after baseline validation.", flush=True)
            return 1

        print(f"\n=== Baseline Review Complete ({eligible_count}/5 eligible) ===", flush=True)
        if not _confirm_exact_yes(
            "Review all 5 baseline shipment states above. "
            "Type YES to begin individual per-write confirmations (anything else aborts all): "
        ):
            print("[ABORTED] Review confirmation not given. Zero POST requests were sent.", flush=True)
            return 0

        # ------------------------------------------------------------------
        # Phase 2: Execute each eligible write only after separate exact YES
        # ------------------------------------------------------------------
        for entry in baselines:
            step = entry["step"]
            print(f"\n--- [{step['label']}] ---", flush=True)
            if not entry["eligible"]:
                print(f"  [ABORTED] Precondition failed: {entry['reason']}", flush=True)
                continue

            if not _confirm_exact_yes(
                f"  Confirm {step['label']} ({step['method']} {step['endpoint']}): "
                "type YES to send POST (anything else skips): "
            ):
                print("  [SKIPPED] Confirmation not given.", flush=True)
                continue

            post_succeeded = False
            uncertain_result = False
            try:
                result = await step["call"](step["operation_id"])
                post_succeeded = True
                print(f"  POST Result: {_safe_post_summary(result, api_key)}", flush=True)
            except Exception as exc:
                uncertain_result = _is_uncertain_exception(exc)
                print(f"  [POST FAIL]: {_safe_error(exc)}", flush=True)
                if uncertain_result:
                    print(
                        "  [UNCERTAIN] Outcome may have committed upstream. "
                        "Will verify via GET; DO NOT retry with a new idempotency key.",
                        flush=True,
                    )

            saved = store.get_operation(step["operation_id"])
            db_status = saved.status if saved is not None else None
            if saved is not None:
                print(
                    f"  SQLite Row : status={saved.status} "
                    f"error_category={_safe_error_category(saved.error_summary)} "
                    f"idempotency_key_prefix={saved.idempotency_key[:16]}...",
                    flush=True,
                )

            # Always run GET verification after an attempted POST (including uncertain outcomes).
            after_snap: dict[str, Any] | None = None
            try:
                after_raw = await service.get_shipment(step["awb"])
                after_snap = _safe_shipment_snapshot(after_raw, api_key)
                print(f"  GET After  : {after_snap}", flush=True)
                if step["verify_ndr"]:
                    print(
                        f"  GET NDR    : {await _fetch_ndr_summary(client, step['awb'], api_key)}",
                        flush=True,
                    )
            except Exception as exc:
                print(f"  [WARN] Post-write GET failed: {_safe_error(exc)}", flush=True)

            disagreements = detect_state_disagreements(
                step["op_name"],
                entry["snapshot"],
                after_snap,
                post_succeeded=post_succeeded,
                db_status=db_status,
                target_pincode=TEST_ADDRESS["pincode"] if step["op_name"] == "address" else None,
            )
            if (
                step["op_name"] == "prepaid"
                and db_status == "succeeded"
                and after_snap is not None
                and str(after_snap.get("payment_mode") or "").upper() == "PREPAID_PENDING"
            ):
                print(
                    "  [INFO] Payment mode moved to PREPAID_PENDING (payment-link initiation "
                    "succeeded; final payment completion is a separate workflow).",
                    flush=True,
                )

            for warning in disagreements:
                print(f"  [WARNING] DISAGREEMENT: {warning}", flush=True)

    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Hardened, interactive sandbox write-verification script (defaults to dry-run)."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--list-candidates",
        action="store_true",
        help="Read-only: list open NDR candidate AWBs grouped by reason_code.",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        help="Enable interactive POST execution (review all 5 baselines + YES per write).",
    )
    parser.add_argument("--awb-reattempt", help="Unique sandbox AWB for reattempt test.")
    parser.add_argument("--awb-address", help="Unique sandbox AWB for address update test.")
    parser.add_argument("--awb-prepaid", help="Unique sandbox AWB for COD->prepaid test.")
    parser.add_argument("--awb-rto", help="Unique sandbox AWB for RTO confirmation test.")
    parser.add_argument("--awb-optout", help="Unique sandbox AWB for opt-out test.")
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run_verification(parse_args())))
