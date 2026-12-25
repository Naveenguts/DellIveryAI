"""
Persistent SQLite idempotency store for Dellivery TMS write operations.

Why this exists:
- In-memory retries only protect against failures inside a single HTTP call.
- If a write times out after the TMS already committed it—or if the server
  restarts before receiving the response—persisting the operation as `pending`
  BEFORE sending the HTTP request guarantees the exact same `idempotency_key`
  is reused on recovery.
- Atomic `BEGIN IMMEDIATE` transactions plus an in-process in-flight registry
  prevent duplicate concurrent writes for the same operation identity and reject
  accidental reuse of an identity with a different payload.

Privacy / PII guarantee:
- Stores ONLY operation metadata and a SHA-256 `payload_hash`.
- Never stores API keys, customer phone numbers, full addresses, or raw payloads.
- `error_summary` is phone-redacted and length-capped.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any, Literal
from uuid import uuid4

from app.core.config import get_settings
from app.core.logging_config import redact_phone_numbers
from app.integrations.tms_client import generate_idempotency_key
from app.integrations.tms_exceptions import (
    TMSIdempotencyConflictError,
    TMSOperationInProgressError,
)

OperationStatus = Literal["pending", "succeeded", "failed"]
ClaimAction = Literal["execute", "already_succeeded", "retry_pending", "retry_failed"]

_MAX_ERROR_SUMMARY_LENGTH = 300
DEFAULT_LEASE_SECONDS = 90.0

# Lightweight in-process registry supplementing (never replacing) the SQLite lease.
_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT_BY_DB: dict[Path, set[str]] = {}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def compute_payload_hash(operation_type: str, awb: str, payload: dict[str, Any]) -> str:
    """Compute a full SHA-256 digest over canonicalized operation identity + payload."""
    canonical = json.dumps(
        {
            "operation_type": operation_type.strip().lower(),
            "awb": awb.strip().upper(),
            "payload": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def sanitize_error_summary(text: str | None) -> str | None:
    """Strip 10-digit phone numbers and cap length before storing in SQLite."""
    if not text:
        return None
    cleaned = " ".join(redact_phone_numbers(str(text)).split())
    if len(cleaned) > _MAX_ERROR_SUMMARY_LENGTH:
        return cleaned[: _MAX_ERROR_SUMMARY_LENGTH - 3] + "..."
    return cleaned


@dataclass(frozen=True)
class OperationRecord:
    """Snapshot of one row in the `tms_operations` SQLite table."""

    operation_id: str
    operation_type: str
    awb: str
    payload_hash: str
    idempotency_key: str
    status: OperationStatus
    created_at: str
    updated_at: str
    error_summary: str | None
    owner_id: str | None = None
    lease_expires_at: str | None = None


@dataclass(frozen=True)
class ClaimResult:
    """Outcome of atomically claiming an operation before issuing a TMS write."""

    action: ClaimAction
    record: OperationRecord


class SQLiteIdempotencyStore:
    """Thread-, process-, and restart-safe SQLite store backing TMS write idempotency."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        owner_id: str | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be > 0")
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lease_seconds = float(lease_seconds)
        self.owner_id = (owner_id or f"{os.getpid()}:{uuid4()}").strip()
        self._clock = clock
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,  # Explicit BEGIN IMMEDIATE transactions
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tms_operations (
                    operation_id     TEXT PRIMARY KEY,
                    operation_type   TEXT NOT NULL,
                    awb              TEXT NOT NULL,
                    payload_hash     TEXT NOT NULL,
                    idempotency_key  TEXT NOT NULL UNIQUE,
                    status           TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
                    created_at       TEXT NOT NULL,
                    updated_at       TEXT NOT NULL,
                    error_summary    TEXT,
                    owner_id         TEXT,
                    lease_expires_at TEXT
                );
                """
            )
            # Backward-compatible migration for existing SQLite databases created
            # before `owner_id` and `lease_expires_at` existed.
            existing_columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(tms_operations)").fetchall()
            }
            if "owner_id" not in existing_columns:
                conn.execute("ALTER TABLE tms_operations ADD COLUMN owner_id TEXT;")
            if "lease_expires_at" not in existing_columns:
                conn.execute("ALTER TABLE tms_operations ADD COLUMN lease_expires_at TEXT;")
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_tms_operations_type_awb
                ON tms_operations (operation_type, awb);
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_tms_operations_status
                ON tms_operations (status);
                """
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> OperationRecord:
        return OperationRecord(
            operation_id=row["operation_id"],
            operation_type=row["operation_type"],
            awb=row["awb"],
            payload_hash=row["payload_hash"],
            idempotency_key=row["idempotency_key"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            error_summary=row["error_summary"],
            owner_id=row["owner_id"],
            lease_expires_at=row["lease_expires_at"],
        )

    def _acquire_in_flight(self, operation_id: str) -> bool:
        with _IN_FLIGHT_LOCK:
            active = _IN_FLIGHT_BY_DB.setdefault(self.db_path, set())
            if operation_id in active:
                return False
            active.add(operation_id)
            return True

    def _release_in_flight_memory(self, operation_id: str) -> None:
        with _IN_FLIGHT_LOCK:
            active = _IN_FLIGHT_BY_DB.get(self.db_path)
            if active is not None:
                active.discard(operation_id)
                if not active:
                    _IN_FLIGHT_BY_DB.pop(self.db_path, None)

    def release_in_flight(self, operation_id: str) -> None:
        """Release both the in-process marker and the DB lease owned by this store."""
        self._release_in_flight_memory(operation_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE tms_operations
                SET owner_id = NULL, lease_expires_at = NULL
                WHERE operation_id = ? AND owner_id = ?
                """,
                (operation_id, self.owner_id),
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

    def _is_lease_active(self, record: OperationRecord, now_dt: datetime) -> bool:
        if record.status != "pending":
            return False
        expiry = _parse_iso_utc(record.lease_expires_at)
        return expiry is not None and expiry > now_dt

    def claim_operation(
        self,
        *,
        operation_type: str,
        awb: str,
        payload: dict[str, Any],
        operation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> ClaimResult:
        """
        Atomically claim a logical write operation using SQLite `BEGIN IMMEDIATE`
        and persist a cross-process lease (`owner_id`, `lease_expires_at`).

        Rules:
        - Derives `payload_hash` without persisting raw payload contents or PII.
        - Rejects reuse of an existing `operation_id` or `idempotency_key` if
          `operation_type`, `awb`, or `payload_hash` differs (`TMSIdempotencyConflictError`).
        - If an existing row is `succeeded`, returns `action='already_succeeded'`.
        - If an existing `pending` row has an unexpired DB lease (even from another
          OS process), raises `TMSOperationInProgressError`.
        - If a `pending` row has no lease or an expired lease, atomically reclaims
          ownership and returns `action='retry_pending'` reusing the original
          persisted `idempotency_key`.
        """
        norm_type = operation_type.strip().lower()
        norm_awb = awb.strip().upper()
        payload_hash = compute_payload_hash(norm_type, norm_awb, payload)

        if operation_id and operation_id.strip():
            resolved_op_id = operation_id.strip()
        elif idempotency_key and idempotency_key.strip():
            resolved_op_id = idempotency_key.strip()
        else:
            resolved_op_id = f"{norm_type}:{norm_awb}:{payload_hash[:32]}"

        candidate_key = (
            idempotency_key.strip()
            if idempotency_key and idempotency_key.strip()
            else generate_idempotency_key(norm_type, norm_awb, payload)
        )

        now_dt = self._clock()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        now_iso = now_dt.isoformat()
        lease_expires_iso = (now_dt + timedelta(seconds=self.lease_seconds)).isoformat()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM tms_operations
                WHERE operation_id = ? OR idempotency_key = ?
                LIMIT 1
                """,
                (resolved_op_id, candidate_key),
            ).fetchone()

            if row is not None:
                existing = self._row_to_record(row)

                if (
                    existing.operation_type != norm_type
                    or existing.awb != norm_awb
                    or existing.payload_hash != payload_hash
                ):
                    conn.execute("COMMIT")
                    raise TMSIdempotencyConflictError(
                        message=(
                            f"Operation identity '{existing.operation_id}' was already used "
                            "with a different payload."
                        ),
                        details={"operation_id": existing.operation_id},
                    )

                if existing.status == "succeeded":
                    conn.execute("COMMIT")
                    return ClaimResult(action="already_succeeded", record=existing)

                # Block if another owner holds an unexpired DB lease (works across processes).
                if self._is_lease_active(existing, now_dt):
                    conn.execute("COMMIT")
                    raise TMSOperationInProgressError(
                        message=f"Operation '{existing.operation_id}' is already in progress.",
                        details={
                            "operation_id": existing.operation_id,
                            "lease_expires_at": existing.lease_expires_at,
                        },
                    )

                # If the lease has expired or been released, SQLite is authoritative:
                # reclaim ownership atomically and refresh the local in-flight marker.
                previous_status = existing.status
                with _IN_FLIGHT_LOCK:
                    _IN_FLIGHT_BY_DB.setdefault(self.db_path, set()).add(existing.operation_id)

                try:
                    conn.execute(
                        """
                        UPDATE tms_operations
                        SET status = 'pending',
                            owner_id = ?,
                            lease_expires_at = ?,
                            updated_at = ?
                        WHERE operation_id = ?
                        """,
                        (self.owner_id, lease_expires_iso, now_iso, existing.operation_id),
                    )
                    updated_row = conn.execute(
                        "SELECT * FROM tms_operations WHERE operation_id = ?",
                        (existing.operation_id,),
                    ).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    self._release_in_flight_memory(existing.operation_id)
                    raise

                action: ClaimAction = "retry_pending" if previous_status == "pending" else "retry_failed"
                return ClaimResult(action=action, record=self._row_to_record(updated_row))

            if not self._acquire_in_flight(resolved_op_id):
                conn.execute("COMMIT")
                raise TMSOperationInProgressError(
                    message=f"Operation '{resolved_op_id}' is already in progress.",
                    details={"operation_id": resolved_op_id},
                )

            try:
                conn.execute(
                    """
                    INSERT INTO tms_operations (
                        operation_id, operation_type, awb, payload_hash,
                        idempotency_key, status, created_at, updated_at,
                        error_summary, owner_id, lease_expires_at
                    ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, NULL, ?, ?)
                    """,
                    (
                        resolved_op_id,
                        norm_type,
                        norm_awb,
                        payload_hash,
                        candidate_key,
                        now_iso,
                        now_iso,
                        self.owner_id,
                        lease_expires_iso,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                self._release_in_flight_memory(resolved_op_id)
                raise

            record = OperationRecord(
                operation_id=resolved_op_id,
                operation_type=norm_type,
                awb=norm_awb,
                payload_hash=payload_hash,
                idempotency_key=candidate_key,
                status="pending",
                created_at=now_iso,
                updated_at=now_iso,
                error_summary=None,
                owner_id=self.owner_id,
                lease_expires_at=lease_expires_iso,
            )
            return ClaimResult(action="execute", record=record)
        except (TMSIdempotencyConflictError, TMSOperationInProgressError):
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def mark_succeeded(
        self,
        operation_id: str,
        *,
        expected_owner_id: str | None = None,
    ) -> OperationRecord:
        """Mark a persisted operation as definitively `succeeded` (owner-fenced)."""
        return self._update_status(
            operation_id,
            "succeeded",
            error_summary=None,
            expected_owner_id=expected_owner_id,
        )

    def mark_failed(
        self,
        operation_id: str,
        error_summary: str,
        *,
        expected_owner_id: str | None = None,
    ) -> OperationRecord:
        """Mark an operation as `failed` ONLY when TMS definitely rejected it (owner-fenced)."""
        return self._update_status(
            operation_id,
            "failed",
            error_summary=error_summary,
            expected_owner_id=expected_owner_id,
        )

    def record_uncertain_error(
        self,
        operation_id: str,
        error_summary: str,
        *,
        expected_owner_id: str | None = None,
    ) -> OperationRecord:
        """
        Retain status as `pending` when outcome is uncertain or recoverable
        (e.g., timeout, 429 rate limit, connection drop, 5xx, invalid JSON) (owner-fenced).
        """
        return self._update_status(
            operation_id,
            "pending",
            error_summary=error_summary,
            expected_owner_id=expected_owner_id,
        )

    def _update_status(
        self,
        operation_id: str,
        status: OperationStatus,
        *,
        error_summary: str | None,
        expected_owner_id: str | None = None,
    ) -> OperationRecord:
        """
        Conditionally update an operation owned by `expected_owner_id` (defaults to
        `self.owner_id`). An expired or replaced owner can never overwrite or clear
        another process's lease or status.

        Note: Explicit stale-lease recovery happens separately in `claim_operation()`.
        """
        owner = (expected_owner_id if expected_owner_id is not None else self.owner_id).strip()
        if not owner:
            raise ValueError("expected_owner_id must not be blank.")

        now = self._clock().isoformat()
        clean_error = sanitize_error_summary(error_summary)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                UPDATE tms_operations
                SET status = ?, updated_at = ?, error_summary = ?,
                    owner_id = NULL, lease_expires_at = NULL
                WHERE operation_id = ? AND owner_id = ?
                """,
                (status, now, clean_error, operation_id, owner),
            )
            if cursor.rowcount == 0:
                exists = conn.execute(
                    "SELECT owner_id FROM tms_operations WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
                conn.execute("COMMIT")
                if exists is None:
                    raise KeyError(f"Operation not found in idempotency store: {operation_id}")
                raise TMSOperationInProgressError(
                    message=(
                        f"Lost ownership of operation '{operation_id}'; "
                        "refused to overwrite another owner's state."
                    ),
                    details={"operation_id": operation_id},
                )

            row = conn.execute(
                "SELECT * FROM tms_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_record(row)
        except (TMSOperationInProgressError, KeyError):
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def get_operation(self, operation_id: str) -> OperationRecord | None:
        """Fetch an operation record by `operation_id`, or `None` if absent."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM tms_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            return self._row_to_record(row) if row is not None else None
        finally:
            conn.close()

    def list_by_status(self, status: OperationStatus) -> list[OperationRecord]:
        """List persisted operations with a given status (e.g., `pending` for recovery)."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM tms_operations WHERE status = ? ORDER BY created_at ASC",
                (status,),
            ).fetchall()
            return [self._row_to_record(row) for row in rows]
        finally:
            conn.close()

    def list_operations(self, awb: str | None = None) -> list[OperationRecord]:
        """
        Read-only listing of persisted TMS operations, optionally filtered by `awb`.
        Preserves all existing records and never modifies database state.
        """
        conn = self._connect()
        try:
            if awb is not None and awb.strip():
                rows = conn.execute(
                    """
                    SELECT * FROM tms_operations
                    WHERE awb = ?
                    ORDER BY created_at ASC, rowid ASC
                    """,
                    (awb.strip().upper(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM tms_operations
                    ORDER BY created_at ASC, rowid ASC
                    """
                ).fetchall()
            return [self._row_to_record(row) for row in rows]
        finally:
            conn.close()


@lru_cache(maxsize=1)
def get_idempotency_store() -> Any:
    """
    Return a cached idempotency store:
    - `PostgresIdempotencyStore` when `DATABASE_URL` is configured.
    - `SQLiteIdempotencyStore` for local development and tests.
    """
    settings = get_settings()
    if settings.database_url:
        from app.integrations.postgres_idempotency_store import PostgresIdempotencyStore

        return PostgresIdempotencyStore(
            settings.database_url,
            lease_seconds=settings.tms_operation_lease_seconds,
        )
    return SQLiteIdempotencyStore(
        settings.idempotency_db_path,
        lease_seconds=settings.tms_operation_lease_seconds,
    )
