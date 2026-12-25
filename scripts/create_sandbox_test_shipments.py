r"""
Safe, interactive script to create 5 dedicated synthetic NDR shipments in the
Dellivery TMS sandbox via the documented `POST /v1/sandbox/ndr` endpoint.

Documented endpoint contract (from https://d2fx6o52qv8n2b.cloudfront.net/):
    POST /v1/sandbox/ndr {"reason_code","language","customer_name"}

Undocumented by official docs (handled conservatively without guessing):
- Exact HTTP success status (`200` vs `201`) and response JSON schema.
- Which of `reason_code`, `language`, `customer_name` are optional vs required.
- Whether `"en"` is formally enforced (`"en"` IS observed in `ndr_events.jsonl`,
  452/2,000 rows, and `sample_conversations.jsonl`, 94/300 rows).
- Whether `POST /v1/sandbox/ndr` specifically deduplicates `Idempotency-Key`
  (docs only state generally: "Writes accept an Idempotency-Key header").

Duplicate-prevention guarantees:
- Persists each slot as `pending` in `sandbox_test_shipments` BEFORE sending POST.
- Constructs `DelliveryTMSClient` with `max_retries=0` so an uncertain timeout/5xx
  cannot trigger silent extra POSTs when server-side deduplication is unconfirmed.
- Marks outcomes explicitly as `created`, `missing_awb`, or `uncertain`.
- On rerun, skips any `created` slot and BLOCKS any `pending`, `missing_awb`, or
  `uncertain` slot so rerunning the script never silently creates duplicate shipments.
- Never retries automatically after missing or malformed AWB responses.
- Never modifies production code; never prints API keys, Authorization headers,
  customer names/phones/emails, street addresses, or payment URLs.
- Stores non-PII created-shipment records in its own dedicated git-ignored DB
  `data/sandbox_created_shipments.db` (separate from `data/sandbox_verify_ops.db`
  and `tms_operations`).

Usage (PowerShell):
    # Dry-run (default, zero POST requests)
    .\.venv\Scripts\python.exe scripts\create_sandbox_test_shipments.py

    # Interactive creation (prompts YES before EACH of the 5 POST requests)
    .\.venv\Scripts\python.exe scripts\create_sandbox_test_shipments.py --execute
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.logging_config import redact_phone_numbers
from app.integrations.tms_client import DelliveryTMSClient, generate_idempotency_key

SANDBOX_HOST = "d2fx6o52qv8n2b.cloudfront.net"
DEFAULT_RECORD_DB = PROJECT_ROOT / "data" / "sandbox_created_shipments.db"

# Five dedicated synthetic NDR shipment specs (one per write-verification operation).
SYNTHETIC_SHIPMENT_SPECS: tuple[dict[str, str], ...] = (
    {
        "slot": "reattempt",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "language": "en",
        "customer_name": "Sandbox Test Unreachable",
    },
    {
        "slot": "address",
        "reason_code": "ADDRESS_ISSUE",
        "language": "en",
        "customer_name": "Sandbox Test Address",
    },
    {
        "slot": "prepaid",
        "reason_code": "COD_NOT_READY",
        "language": "en",
        "customer_name": "Sandbox Test Prepaid",
    },
    {
        "slot": "rto",
        "reason_code": "CUSTOMER_REFUSED",
        "language": "en",
        "customer_name": "Sandbox Test RTO",
    },
    {
        "slot": "optout",
        "reason_code": "FUTURE_DELIVERY_REQUESTED",
        "language": "en",
        "customer_name": "Sandbox Test OptOut",
    },
)

# Explicit allowlists of safe scalar fields to display.
_SAFE_CREATE_FIELDS = frozenset(
    {"awb", "ndr_id", "reason_code", "status", "payment_mode", "cod_amount", "attempt_no", "brand", "ok"}
)
_AWB_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
_BEARER_RE = re.compile(r"(?i)bearer\s+\S+")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_URL_RE = re.compile(r"https?://\S+")


def _sanitize_scalar(value: Any, secret: str | None) -> Any:
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if isinstance(value, str):
        if len(value) > 64 or "@" in value or "://" in value or "bearer " in value.lower():
            return "[REDACTED]"
        cleaned = value.replace(secret, "[REDACTED_KEY]") if secret else value
        cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
        cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", cleaned)
        cleaned = _URL_RE.sub("[REDACTED_URL]", cleaned)
        return redact_phone_numbers(cleaned)
    return "[OMITTED_OBJECT]"


def _safe_error(exc: Exception) -> str:
    """Format errors with ONLY error code / exception type and numeric HTTP status."""
    if isinstance(exc, AppError):
        status = exc.details.get("upstream_status") if isinstance(exc.details, dict) else None
        if isinstance(status, int):
            return f"{exc.error_code} (http_status={status})"
        return exc.error_code
    return type(exc).__name__


def _validate_sandbox_config(base_url: str, api_key: str | None) -> None:
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or parsed.netloc.lower() != SANDBOX_HOST:
        raise SystemExit(
            f"[ABORT] Refusing to run: TMS_BASE_URL must be https://{SANDBOX_HOST}. "
            "Never run this script against production."
        )
    if not api_key or api_key == "your_tms_api_key_here":
        raise SystemExit("[ABORT] TMS_API_KEY is missing or still set to a placeholder in .env.")


def extract_created_awb(payload: dict[str, Any]) -> str | None:
    """
    Conservatively locate and validate `awb` in an undocumented creation response
    without inventing or assuming a single wrapper field.
    """
    candidates = [payload.get("awb")]
    for nested_key in ("shipment", "ndr", "data"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            candidates.append(nested.get("awb"))

    for candidate in candidates:
        if isinstance(candidate, str):
            cleaned = candidate.strip()
            if _AWB_SAFE_RE.match(cleaned):
                return cleaned
    return None


def extract_created_ndr_id(payload: dict[str, Any]) -> str | None:
    candidates = [payload.get("ndr_id")]
    for nested_key in ("ndr", "data"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            candidates.append(nested.get("ndr_id"))

    for candidate in candidates:
        if isinstance(candidate, str):
            cleaned = candidate.strip()
            if _AWB_SAFE_RE.match(cleaned):
                return cleaned
    return None


def safe_create_summary(payload: dict[str, Any], secret: str | None) -> dict[str, Any]:
    """Summarize POST /v1/sandbox/ndr using ONLY allowlisted safe scalar fields."""
    fields: dict[str, Any] = {}
    for key in sorted(_SAFE_CREATE_FIELDS):
        if key in payload and not isinstance(payload[key], (dict, list)):
            fields[key] = _sanitize_scalar(payload[key], secret)
    return {
        "top_level_keys": sorted(payload.keys()),
        "allowlisted_fields": fields,
    }


def safe_shipment_snapshot(payload: dict[str, Any], secret: str | None) -> dict[str, Any]:
    """Build a strictly allowlisted non-PII snapshot of GET /v1/shipments/{awb}."""
    addr = payload.get("address") if isinstance(payload.get("address"), dict) else {}
    timeline = payload.get("timeline")
    return {
        "awb": _sanitize_scalar(payload.get("awb"), secret),
        "status": _sanitize_scalar(payload.get("status"), secret),
        "payment_mode": _sanitize_scalar(payload.get("payment_mode"), secret),
        "cod_amount": _sanitize_scalar(payload.get("cod_amount"), secret),
        "opted_out": _sanitize_scalar(payload.get("opted_out"), secret),
        "address.city": _sanitize_scalar(addr.get("city"), secret),
        "address.pincode": _sanitize_scalar(addr.get("pincode"), secret),
        "timeline_count": len(timeline) if isinstance(timeline, list) else None,
    }


def _init_record_db(db_path: Path) -> None:
    """
    Create or safely upgrade `sandbox_test_shipments` without touching any other
    table (such as `tms_operations`).

    If an older `sandbox_test_shipments` schema exists (missing `idempotency_key`
    or `creation_status`, or having `awb NOT NULL`), migrates rows atomically
    inside `BEGIN IMMEDIATE` and marks existing rows with an AWB as `'created'`
    (else `'missing_awb'`) so rerun protection stays intact.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("BEGIN IMMEDIATE")
        table_exists = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sandbox_test_shipments'"
            ).fetchone()
            is not None
        )
        if not table_exists:
            conn.execute(
                """
                CREATE TABLE sandbox_test_shipments (
                    slot            TEXT PRIMARY KEY,
                    reason_code     TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    creation_status TEXT NOT NULL CHECK (
                        creation_status IN ('pending', 'created', 'uncertain', 'missing_awb')
                    ),
                    awb             TEXT UNIQUE,
                    ndr_id          TEXT,
                    status          TEXT,
                    payment_mode    TEXT,
                    recorded_at     TEXT NOT NULL
                );
                """
            )
        else:
            info = conn.execute("PRAGMA table_info(sandbox_test_shipments)").fetchall()
            col_names = {row[1] for row in info}
            awb_notnull = any(row[1] == "awb" and row[3] == 1 for row in info)
            needs_migration = (
                "idempotency_key" not in col_names
                or "creation_status" not in col_names
                or awb_notnull
            )
            if needs_migration:
                conn.execute(
                    """
                    CREATE TABLE sandbox_test_shipments_new (
                        slot            TEXT PRIMARY KEY,
                        reason_code     TEXT NOT NULL,
                        idempotency_key TEXT NOT NULL UNIQUE,
                        creation_status TEXT NOT NULL CHECK (
                            creation_status IN ('pending', 'created', 'uncertain', 'missing_awb')
                        ),
                        awb             TEXT UNIQUE,
                        ndr_id          TEXT,
                        status          TEXT,
                        payment_mode    TEXT,
                        recorded_at     TEXT NOT NULL
                    );
                    """
                )
                id_expr = (
                    "COALESCE(NULLIF(TRIM(idempotency_key), ''), 'legacy:' || slot)"
                    if "idempotency_key" in col_names
                    else "'legacy:' || slot"
                )
                status_expr = (
                    "CASE WHEN creation_status IN ('pending','created','uncertain','missing_awb') "
                    "THEN creation_status "
                    "WHEN awb IS NOT NULL AND TRIM(awb) != '' THEN 'created' "
                    "ELSE 'missing_awb' END"
                    if "creation_status" in col_names
                    else "CASE WHEN awb IS NOT NULL AND TRIM(awb) != '' THEN 'created' ELSE 'missing_awb' END"
                )
                conn.execute(
                    f"""
                    INSERT INTO sandbox_test_shipments_new (
                        slot, reason_code, idempotency_key, creation_status,
                        awb, ndr_id, status, payment_mode, recorded_at
                    )
                    SELECT
                        slot,
                        reason_code,
                        {id_expr},
                        {status_expr},
                        NULLIF(TRIM(awb), ''),
                        ndr_id,
                        status,
                        payment_mode,
                        recorded_at
                    FROM sandbox_test_shipments;
                    """
                )
                conn.execute("DROP TABLE sandbox_test_shipments;")
                conn.execute("ALTER TABLE sandbox_test_shipments_new RENAME TO sandbox_test_shipments;")
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def get_recorded_slot(db_path: Path, slot: str) -> dict[str, Any] | None:
    """
    Read a slot record strictly read-only (works against both legacy and new schemas
    without modifying the database file).
    """
    if not db_path.is_file():
        return None
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        table_exists = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sandbox_test_shipments'"
            ).fetchone()
            is not None
        )
        if not table_exists:
            return None
        row = conn.execute(
            "SELECT * FROM sandbox_test_shipments WHERE slot = ?",
            (slot,),
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        # Normalize legacy rows that lack `creation_status` for safe rerun blocking.
        if "creation_status" not in data:
            awb_val = data.get("awb")
            data["creation_status"] = (
                "created" if isinstance(awb_val, str) and awb_val.strip() else "missing_awb"
            )
        return data
    finally:
        conn.close()


def mark_slot_pending(
    db_path: Path,
    *,
    slot: str,
    reason_code: str,
    idempotency_key: str,
) -> bool:
    """
    Atomically reserve a slot as `pending` BEFORE issuing POST /v1/sandbox/ndr.
    Returns False if the slot already exists (prevents duplicate POST on rerun).
    """
    _init_record_db(db_path)
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO sandbox_test_shipments (
                slot, reason_code, idempotency_key, creation_status,
                awb, ndr_id, status, payment_mode, recorded_at
            ) VALUES (?, ?, ?, 'pending', NULL, NULL, NULL, NULL, ?)
            """,
            (slot, reason_code, idempotency_key, now),
        )
        inserted = cursor.rowcount == 1
        conn.execute("COMMIT")
        return inserted
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def update_slot_outcome(
    db_path: Path,
    *,
    slot: str,
    creation_status: str,
    awb: str | None = None,
    ndr_id: str | None = None,
    status: str | None = None,
    payment_mode: str | None = None,
) -> None:
    """Update a previously reserved slot with its sanitized outcome."""
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE sandbox_test_shipments
            SET creation_status = ?,
                awb = ?,
                ndr_id = ?,
                status = ?,
                payment_mode = ?,
                recorded_at = ?
            WHERE slot = ?
            """,
            (creation_status, awb, ndr_id, status, payment_mode, now, slot),
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def _confirm_exact_yes(prompt_text: str) -> bool:
    try:
        answer = input(prompt_text)
    except EOFError:
        return False
    return answer.strip() == "YES"


async def _run(args: argparse.Namespace) -> int:
    settings = get_settings()
    _validate_sandbox_config(settings.tms_base_url, settings.tms_api_key)
    api_key = settings.tms_api_key
    db_path = Path(args.record_db).resolve()

    print("=== Create 5 Synthetic Sandbox NDR Shipments ===", flush=True)
    print(f"Sandbox URL : {settings.tms_base_url}", flush=True)
    print(
        f"Mode        : {'EXECUTE (exact YES per creation)' if args.execute else 'DRY-RUN (no POST requests)'}",
        flush=True,
    )
    print(f"Record DB   : {db_path} (table: sandbox_test_shipments)", flush=True)

    created_awbs: dict[str, str] = {}

    if not args.execute:
        for idx, spec in enumerate(SYNTHETIC_SHIPMENT_SPECS, start=1):
            existing = get_recorded_slot(db_path, spec["slot"])
            state = existing["creation_status"] if existing else "not_created"
            print(f"\n[{idx}/5] slot={spec['slot']} state={state} -> POST /v1/sandbox/ndr", flush=True)
            print(
                f"  Payload (synthetic): reason_code={spec['reason_code']}, "
                f"language={spec['language']}, customer_name=<synthetic>",
                flush=True,
            )
            print("  [DRY-RUN] Skipped POST request (pass --execute for interactive run).", flush=True)
        return 0

    # `max_retries=0` guarantees at most 1 POST attempt per user YES because
    # server-side idempotency on /v1/sandbox/ndr is not explicitly documented.
    async with DelliveryTMSClient(settings=settings, max_retries=0) as client:
        for idx, spec in enumerate(SYNTHETIC_SHIPMENT_SPECS, start=1):
            slot = spec["slot"]
            payload = {
                "reason_code": spec["reason_code"],
                "language": spec["language"],
                "customer_name": spec["customer_name"],
            }
            print(f"\n[{idx}/5] slot={slot} -> POST /v1/sandbox/ndr", flush=True)

            existing = get_recorded_slot(db_path, slot)
            if existing is not None:
                c_status = existing["creation_status"]
                if c_status == "created" and existing.get("awb"):
                    created_awbs[slot] = existing["awb"]
                    print(
                        f"  [SKIPPED] Already created for slot={slot} "
                        f"awb={_sanitize_scalar(existing['awb'], api_key)} (no duplicate POST).",
                        flush=True,
                    )
                else:
                    print(
                        f"  [BLOCKED] Previous attempt for slot={slot} has "
                        f"creation_status={c_status!r}. Refusing to send another POST "
                        "automatically — inspect sandbox NDRs manually first.",
                        flush=True,
                    )
                continue

            print(
                f"  Payload (synthetic): reason_code={spec['reason_code']}, "
                f"language={spec['language']}, customer_name=<synthetic>",
                flush=True,
            )
            if not _confirm_exact_yes(
                f"  Confirm creation [{idx}/5] ({spec['reason_code']}): "
                "type YES to send POST (anything else skips): "
            ):
                print("  [SKIPPED] Confirmation not given.", flush=True)
                continue

            idem_key = generate_idempotency_key("sandbox-ndr", f"slot-{slot}", payload)
            if not mark_slot_pending(
                db_path,
                slot=slot,
                reason_code=spec["reason_code"],
                idempotency_key=idem_key,
            ):
                print(
                    f"  [BLOCKED] Slot '{slot}' was already claimed; skipping POST.",
                    flush=True,
                )
                continue

            try:
                resp = await client._request(
                    "POST",
                    "/v1/sandbox/ndr",
                    json_body=payload,
                    idempotency_key=idem_key,
                )
            except Exception as exc:
                update_slot_outcome(db_path, slot=slot, creation_status="uncertain")
                print(
                    f"  [POST FAIL] {_safe_error(exc)} | "
                    "Slot marked 'uncertain' — will NOT auto-retry on rerun.",
                    flush=True,
                )
                continue

            print(f"  POST Result: {safe_create_summary(resp, api_key)}", flush=True)
            awb = extract_created_awb(resp)
            ndr_id = extract_created_ndr_id(resp)
            if not awb:
                update_slot_outcome(
                    db_path,
                    slot=slot,
                    creation_status="missing_awb",
                    ndr_id=ndr_id,
                )
                print(
                    "  [WARN] Response did not expose a valid 'awb' field; "
                    "slot marked 'missing_awb' and no retry will be sent.",
                    flush=True,
                )
                continue

            # Retrieve shipment via GET to confirm state.
            snap: dict[str, Any] = {}
            try:
                shipment_raw = await client.get_shipment(awb)
                snap = safe_shipment_snapshot(shipment_raw, api_key)
                print(f"  GET Verify : {snap}", flush=True)
            except Exception as exc:
                print(f"  [WARN] GET verification failed: {_safe_error(exc)}", flush=True)

            update_slot_outcome(
                db_path,
                slot=slot,
                creation_status="created",
                awb=awb,
                ndr_id=ndr_id,
                status=snap.get("status") if isinstance(snap.get("status"), str) else None,
                payment_mode=(
                    snap.get("payment_mode") if isinstance(snap.get("payment_mode"), str) else None
                ),
            )
            created_awbs[slot] = awb
            print(f"  Recorded   : slot={slot} awb={_sanitize_scalar(awb, api_key)}", flush=True)

    if len(created_awbs) == 5:
        print("\nNext command (dry-run first):", flush=True)
        print(
            "  .\\.venv\\Scripts\\python.exe scripts\\verify_tms_writes.py "
            f"--awb-reattempt {created_awbs['reattempt']} "
            f"--awb-address {created_awbs['address']} "
            f"--awb-prepaid {created_awbs['prepaid']} "
            f"--awb-rto {created_awbs['rto']} "
            f"--awb-optout {created_awbs['optout']}",
            flush=True,
        )

    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create 5 dedicated synthetic sandbox NDR shipments (defaults to dry-run)."
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Enable interactive POST /v1/sandbox/ndr calls (prompts YES before each).",
    )
    parser.add_argument(
        "--record-db",
        default=str(DEFAULT_RECORD_DB),
        help="Path to SQLite DB where non-PII created AWBs are recorded.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run(parse_args())))
