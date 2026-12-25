"""
PostgreSQL idempotency store for Dellivery TMS write operations using `psycopg` v3
and `psycopg_pool`.

Guarantees parity with `SQLiteIdempotencyStore`:
- Identical method signatures, `OperationRecord`, `ClaimResult`, and exceptions.
- Row-level `SELECT ... FOR UPDATE` locking + atomic `INSERT ... ON CONFLICT`
  to prevent duplicate concurrent writes across multiple workers/processes.
- Preserves SHA-256 `payload_hash` conflict detection, lease expiry recovery,
  owner-fenced conditional updates (`WHERE operation_id = %s AND owner_id = %s`),
  `pending` retention on uncertain timeouts, and phone-redacted `error_summary`.
- Safe idempotent schema creation (`CREATE TABLE IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import os
import threading
from typing import Any
from uuid import uuid4

from app.core.database import get_postgres_pool
from app.integrations.idempotency_store import (
    ClaimAction,
    ClaimResult,
    DEFAULT_LEASE_SECONDS,
    OperationRecord,
    OperationStatus,
    _parse_iso_utc,
    _utc_now,
    compute_payload_hash,
    sanitize_error_summary,
)
from app.integrations.tms_client import generate_idempotency_key
from app.integrations.tms_exceptions import (
    TMSIdempotencyConflictError,
    TMSOperationInProgressError,
)

_PG_IN_FLIGHT_LOCK = threading.Lock()
_PG_IN_FLIGHT: dict[tuple[str, str | None], set[str]] = {}


class PostgresIdempotencyStore:
    """Thread-, process-, and restart-safe PostgreSQL store for TMS write idempotency."""

    def __init__(
        self,
        database_url: str,
        *,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        owner_id: str | None = None,
        clock: Callable[[], datetime] = _utc_now,
        schema: str | None = None,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be > 0")
        self._database_url = database_url
        self._schema = schema
        self._flight_key = (database_url, schema)
        self.lease_seconds = float(lease_seconds)
        self.owner_id = (owner_id or f"{os.getpid()}:{uuid4()}").strip()
        self._clock = clock
        self._pool = get_postgres_pool(database_url, schema=schema)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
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
                cur.execute("ALTER TABLE tms_operations ADD COLUMN IF NOT EXISTS owner_id TEXT;")
                cur.execute("ALTER TABLE tms_operations ADD COLUMN IF NOT EXISTS lease_expires_at TEXT;")
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_tms_operations_type_awb
                    ON tms_operations (operation_type, awb);
                    """
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_tms_operations_status
                    ON tms_operations (status);
                    """
                )
            conn.commit()

    @staticmethod
    def _row_to_record(row: dict[str, Any]) -> OperationRecord:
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
        with _PG_IN_FLIGHT_LOCK:
            active = _PG_IN_FLIGHT.setdefault(self._flight_key, set())
            if operation_id in active:
                return False
            active.add(operation_id)
            return True

    def _release_in_flight_memory(self, operation_id: str) -> None:
        with _PG_IN_FLIGHT_LOCK:
            active = _PG_IN_FLIGHT.get(self._flight_key)
            if active is not None:
                active.discard(operation_id)
                if not active:
                    _PG_IN_FLIGHT.pop(self._flight_key, None)

    def release_in_flight(self, operation_id: str) -> None:
        self._release_in_flight_memory(operation_id)
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE tms_operations
                    SET owner_id = NULL, lease_expires_at = NULL
                    WHERE operation_id = %s AND owner_id = %s
                    """,
                    (operation_id, self.owner_id),
                )
            conn.commit()

    @staticmethod
    def _is_lease_active(record: OperationRecord, now_dt: datetime) -> bool:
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
        from psycopg import errors as pg_errors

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

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                # Lock matching row(s) if already present to serialize concurrent claims.
                cur.execute(
                    """
                    SELECT * FROM tms_operations
                    WHERE operation_id = %s OR idempotency_key = %s
                    LIMIT 1
                    FOR UPDATE
                    """,
                    (resolved_op_id, candidate_key),
                )
                row = cur.fetchone()

                if row is not None:
                    existing = self._row_to_record(row)
                    if (
                        existing.operation_type != norm_type
                        or existing.awb != norm_awb
                        or existing.payload_hash != payload_hash
                    ):
                        conn.rollback()
                        raise TMSIdempotencyConflictError(
                            message=(
                                f"Operation identity '{existing.operation_id}' was already used "
                                "with a different payload."
                            ),
                            details={"operation_id": existing.operation_id},
                        )

                    if existing.status == "succeeded":
                        conn.commit()
                        return ClaimResult(action="already_succeeded", record=existing)

                    if self._is_lease_active(existing, now_dt):
                        conn.rollback()
                        raise TMSOperationInProgressError(
                            message=f"Operation '{existing.operation_id}' is already in progress.",
                            details={
                                "operation_id": existing.operation_id,
                                "lease_expires_at": existing.lease_expires_at,
                            },
                        )

                    previous_status = existing.status
                    with _PG_IN_FLIGHT_LOCK:
                        _PG_IN_FLIGHT.setdefault(self._flight_key, set()).add(existing.operation_id)
                    try:
                        cur.execute(
                            """
                            UPDATE tms_operations
                            SET status = 'pending',
                                owner_id = %s,
                                lease_expires_at = %s,
                                updated_at = %s
                            WHERE operation_id = %s
                            RETURNING *
                            """,
                            (self.owner_id, lease_expires_iso, now_iso, existing.operation_id),
                        )
                        updated_row = cur.fetchone()
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        self._release_in_flight_memory(existing.operation_id)
                        raise

                    action: ClaimAction = "retry_pending" if previous_status == "pending" else "retry_failed"
                    return ClaimResult(action=action, record=self._row_to_record(updated_row))

                if not self._acquire_in_flight(resolved_op_id):
                    conn.rollback()
                    raise TMSOperationInProgressError(
                        message=f"Operation '{resolved_op_id}' is already in progress.",
                        details={"operation_id": resolved_op_id},
                    )

                try:
                    cur.execute(
                        """
                        INSERT INTO tms_operations (
                            operation_id, operation_type, awb, payload_hash,
                            idempotency_key, status, created_at, updated_at,
                            error_summary, owner_id, lease_expires_at
                        ) VALUES (%s, %s, %s, %s, %s, 'pending', %s, %s, NULL, %s, %s)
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
                    conn.commit()
                except pg_errors.UniqueViolation as exc:
                    conn.rollback()
                    self._release_in_flight_memory(resolved_op_id)
                    raise TMSOperationInProgressError(
                        message=f"Operation '{resolved_op_id}' is already in progress.",
                        details={"operation_id": resolved_op_id},
                    ) from exc
                except Exception:
                    conn.rollback()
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

    def mark_succeeded(
        self,
        operation_id: str,
        *,
        expected_owner_id: str | None = None,
    ) -> OperationRecord:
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
        owner = (expected_owner_id if expected_owner_id is not None else self.owner_id).strip()
        if not owner:
            raise ValueError("expected_owner_id must not be blank.")
        now = self._clock().isoformat()
        clean_error = sanitize_error_summary(error_summary)

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE tms_operations
                    SET status = %s, updated_at = %s, error_summary = %s,
                        owner_id = NULL, lease_expires_at = NULL
                    WHERE operation_id = %s AND owner_id = %s
                    RETURNING *
                    """,
                    (status, now, clean_error, operation_id, owner),
                )
                row = cur.fetchone()
                if row is None:
                    cur.execute(
                        "SELECT owner_id FROM tms_operations WHERE operation_id = %s",
                        (operation_id,),
                    )
                    exists = cur.fetchone()
                    conn.rollback()
                    if exists is None:
                        raise KeyError(f"Operation not found in idempotency store: {operation_id}")
                    raise TMSOperationInProgressError(
                        message=(
                            f"Lost ownership of operation '{operation_id}'; "
                            "refused to overwrite another owner's state."
                        ),
                        details={"operation_id": operation_id},
                    )
            conn.commit()
            return self._row_to_record(row)

    def get_operation(self, operation_id: str) -> OperationRecord | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM tms_operations WHERE operation_id = %s",
                    (operation_id,),
                )
                row = cur.fetchone()
            return self._row_to_record(row) if row is not None else None

    def list_by_status(self, status: OperationStatus) -> list[OperationRecord]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM tms_operations WHERE status = %s ORDER BY created_at ASC",
                    (status,),
                )
                rows = cur.fetchall()
            return [self._row_to_record(row) for row in rows]

    def list_operations(self, awb: str | None = None) -> list[OperationRecord]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                if awb is not None and awb.strip():
                    cur.execute(
                        """
                        SELECT * FROM tms_operations
                        WHERE awb = %s
                        ORDER BY created_at ASC, ctid ASC
                        """,
                        (awb.strip().upper(),),
                    )
                else:
                    cur.execute(
                        """
                        SELECT * FROM tms_operations
                        ORDER BY created_at ASC, ctid ASC
                        """
                    )
                rows = cur.fetchall()
            return [self._row_to_record(row) for row in rows]
