"""
PostgreSQL persistence layer for conversations and messages using `psycopg` v3
and `psycopg_pool`.

Guarantees parity with `SQLiteConversationStore`:
- Identical method signatures, Pydantic models, statuses, sender types, and errors.
- Explicit transactions with row-level `SELECT ... FOR UPDATE` locks so concurrent
  workers cannot process the same conversation or duplicate messages.
- Safe idempotent schema creation (`CREATE TABLE IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`,
  partial unique index on `(conversation_id, client_message_id)`). Never drops or
  overwrites existing records.
- Supports optional `schema` parameter for isolated integration tests.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import json
from typing import Any

from fastapi import status

from app.core.database import get_postgres_pool
from app.core.exceptions import AppError, NotFoundError
from app.models.conversation import (
    Conversation,
    ConversationStatus,
    CustomerLanguage,
    Message,
    MessageSender,
)
from app.models.ndr import NDRReasonCode


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


class PostgresConversationStore:
    """Production PostgreSQL storage for NDR conversations and message history."""

    def __init__(self, database_url: str, *, schema: str | None = None) -> None:
        self._database_url = database_url
        self._schema = schema
        self._pool = get_postgres_pool(database_url, schema=schema)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS conversations (
                        conversation_id     TEXT PRIMARY KEY,
                        awb                 TEXT NOT NULL,
                        ndr_reason          TEXT NOT NULL,
                        customer_language   TEXT,
                        conversation_status TEXT NOT NULL CHECK (
                            conversation_status IN ('active', 'resolved', 'escalated', 'closed')
                        ),
                        current_step        TEXT NOT NULL,
                        structured_outcome  TEXT,
                        created_at          TEXT NOT NULL,
                        updated_at          TEXT NOT NULL
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS messages (
                        message_id        TEXT PRIMARY KEY,
                        conversation_id   TEXT NOT NULL REFERENCES conversations(conversation_id),
                        sender            TEXT NOT NULL CHECK (sender IN ('customer', 'agent', 'operator')),
                        message_text      TEXT NOT NULL,
                        detected_intent   TEXT,
                        client_message_id TEXT,
                        processing_status TEXT,
                        created_at        TEXT NOT NULL
                    );
                    """
                )
                # Backward-compatible additive migrations (never drops or overwrites data).
                cur.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS client_message_id TEXT;")
                cur.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS processing_status TEXT;")
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_conversations_awb
                    ON conversations (awb);
                    """
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_conversations_status
                    ON conversations (conversation_status);
                    """
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_messages_conversation_created
                    ON messages (conversation_id, created_at);
                    """
                )
                cur.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_conversation_client_id
                    ON messages (conversation_id, client_message_id)
                    WHERE client_message_id IS NOT NULL;
                    """
                )
            conn.commit()

    @staticmethod
    def _row_to_conversation(row: dict[str, Any]) -> Conversation:
        raw_outcome = row["structured_outcome"]
        parsed_outcome = json.loads(raw_outcome) if raw_outcome is not None else None
        raw_lang = row["customer_language"]
        return Conversation(
            conversation_id=row["conversation_id"],
            awb=row["awb"],
            ndr_reason=NDRReasonCode(row["ndr_reason"]),
            customer_language=CustomerLanguage(raw_lang) if raw_lang is not None else None,
            conversation_status=ConversationStatus(row["conversation_status"]),
            current_step=row["current_step"],
            structured_outcome=parsed_outcome,
            created_at=_parse_iso(row["created_at"]),
            updated_at=_parse_iso(row["updated_at"]),
        )

    @staticmethod
    def _row_to_message(row: dict[str, Any]) -> Message:
        return Message(
            message_id=row["message_id"],
            conversation_id=row["conversation_id"],
            sender=MessageSender(row["sender"]),
            message_text=row["message_text"],
            detected_intent=row["detected_intent"],
            created_at=_parse_iso(row["created_at"]),
        )

    def create_conversation(
        self,
        *,
        conversation_id: str,
        awb: str,
        ndr_reason: NDRReasonCode,
        customer_language: CustomerLanguage | None = None,
        conversation_status: ConversationStatus = ConversationStatus.ACTIVE,
        current_step: str = "initial",
        structured_outcome: dict[str, Any] | None = None,
    ) -> Conversation:
        from psycopg import errors as pg_errors

        now = _utc_now_iso()
        outcome_json = (
            json.dumps(structured_outcome, sort_keys=True)
            if structured_outcome is not None
            else None
        )
        lang_value = customer_language.value if customer_language is not None else None

        with self._pool.connection() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO conversations (
                            conversation_id, awb, ndr_reason, customer_language,
                            conversation_status, current_step, structured_outcome,
                            created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING *
                        """,
                        (
                            conversation_id,
                            awb,
                            ndr_reason.value,
                            lang_value,
                            conversation_status.value,
                            current_step,
                            outcome_json,
                            now,
                            now,
                        ),
                    )
                    row = cur.fetchone()
                conn.commit()
                return self._row_to_conversation(row)
            except pg_errors.UniqueViolation as exc:
                conn.rollback()
                raise AppError(
                    message=f"Conversation '{conversation_id}' already exists.",
                    error_code="CONVERSATION_ALREADY_EXISTS",
                    status_code=status.HTTP_409_CONFLICT,
                    details={"conversation_id": conversation_id},
                ) from exc

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM conversations WHERE conversation_id = %s",
                    (conversation_id,),
                )
                row = cur.fetchone()
            return self._row_to_conversation(row) if row is not None else None

    def update_conversation(
        self,
        conversation_id: str,
        *,
        conversation_status: ConversationStatus | None = None,
        current_step: str | None = None,
        structured_outcome: dict[str, Any] | None = None,
        update_outcome: bool = False,
    ) -> Conversation:
        now = _utc_now_iso()
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM conversations WHERE conversation_id = %s FOR UPDATE",
                    (conversation_id,),
                )
                existing = cur.fetchone()
                if existing is None:
                    conn.rollback()
                    raise NotFoundError(
                        message=f"Conversation '{conversation_id}' was not found.",
                        details={"conversation_id": conversation_id},
                    )

                new_status = (
                    conversation_status.value
                    if conversation_status is not None
                    else existing["conversation_status"]
                )
                new_step = current_step if current_step is not None else existing["current_step"]
                new_outcome = (
                    json.dumps(structured_outcome, sort_keys=True)
                    if update_outcome and structured_outcome is not None
                    else (None if update_outcome else existing["structured_outcome"])
                )

                cur.execute(
                    """
                    UPDATE conversations
                    SET conversation_status = %s,
                        current_step = %s,
                        structured_outcome = %s,
                        updated_at = %s
                    WHERE conversation_id = %s
                    RETURNING *
                    """,
                    (new_status, new_step, new_outcome, now, conversation_id),
                )
                updated = cur.fetchone()
            conn.commit()
            return self._row_to_conversation(updated)

    def add_message(
        self,
        *,
        message_id: str,
        conversation_id: str,
        sender: MessageSender,
        message_text: str,
        detected_intent: str | None = None,
        client_message_id: str | None = None,
        processing_status: str | None = None,
    ) -> Message:
        from psycopg import errors as pg_errors

        now = _utc_now_iso()
        with self._pool.connection() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT 1 FROM conversations WHERE conversation_id = %s FOR UPDATE",
                        (conversation_id,),
                    )
                    if cur.fetchone() is None:
                        conn.rollback()
                        raise NotFoundError(
                            message=f"Conversation '{conversation_id}' was not found.",
                            details={"conversation_id": conversation_id},
                        )
                    cur.execute(
                        """
                        INSERT INTO messages (
                            message_id, conversation_id, sender, message_text,
                            detected_intent, client_message_id, processing_status, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING *
                        """,
                        (
                            message_id,
                            conversation_id,
                            sender.value,
                            message_text,
                            detected_intent,
                            client_message_id,
                            processing_status,
                            now,
                        ),
                    )
                    row = cur.fetchone()
                    cur.execute(
                        "UPDATE conversations SET updated_at = %s WHERE conversation_id = %s",
                        (now, conversation_id),
                    )
                conn.commit()
                return self._row_to_message(row)
            except pg_errors.UniqueViolation as exc:
                conn.rollback()
                err_text = str(exc).lower()
                if "client_message_id" in err_text or "idx_messages_conversation_client_id" in err_text:
                    raise AppError(
                        message=f"Client message '{client_message_id}' was already submitted for this conversation.",
                        error_code="DUPLICATE_CLIENT_MESSAGE",
                        status_code=status.HTTP_409_CONFLICT,
                        details={
                            "conversation_id": conversation_id,
                            "client_message_id": client_message_id,
                        },
                    ) from exc
                raise AppError(
                    message=f"Message '{message_id}' already exists.",
                    error_code="MESSAGE_ALREADY_EXISTS",
                    status_code=status.HTTP_409_CONFLICT,
                    details={"message_id": message_id},
                ) from exc

    def get_or_create_customer_message_for_processing(
        self,
        *,
        message_id: str,
        conversation_id: str,
        message_text: str,
        client_message_id: str | None = None,
    ) -> tuple[Message, bool]:
        now = _utc_now_iso()
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM conversations WHERE conversation_id = %s FOR UPDATE",
                    (conversation_id,),
                )
                if cur.fetchone() is None:
                    conn.rollback()
                    raise NotFoundError(
                        message=f"Conversation '{conversation_id}' was not found.",
                        details={"conversation_id": conversation_id},
                    )

                if client_message_id is not None:
                    cur.execute(
                        """
                        SELECT * FROM messages
                        WHERE conversation_id = %s AND client_message_id = %s
                        FOR UPDATE
                        """,
                        (conversation_id, client_message_id),
                    )
                    existing = cur.fetchone()
                    if existing is not None:
                        if existing["processing_status"] == "pending":
                            if existing["message_text"] != message_text:
                                conn.rollback()
                                raise AppError(
                                    message=f"Client message '{client_message_id}' was already submitted with different text.",
                                    error_code="IDEMPOTENCY_PAYLOAD_MISMATCH",
                                    status_code=status.HTTP_409_CONFLICT,
                                    details={
                                        "conversation_id": conversation_id,
                                        "client_message_id": client_message_id,
                                    },
                                )
                            conn.commit()
                            return self._row_to_message(existing), True
                        conn.rollback()
                        raise AppError(
                            message=f"Client message '{client_message_id}' was already processed for this conversation.",
                            error_code="DUPLICATE_CLIENT_MESSAGE",
                            status_code=status.HTTP_409_CONFLICT,
                            details={
                                "conversation_id": conversation_id,
                                "client_message_id": client_message_id,
                            },
                        )

                cur.execute(
                    """
                    INSERT INTO messages (
                        message_id, conversation_id, sender, message_text,
                        detected_intent, client_message_id, processing_status, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        message_id,
                        conversation_id,
                        MessageSender.CUSTOMER.value,
                        message_text,
                        None,
                        client_message_id,
                        "pending",
                        now,
                    ),
                )
                row = cur.fetchone()
                cur.execute(
                    "UPDATE conversations SET updated_at = %s WHERE conversation_id = %s",
                    (now, conversation_id),
                )
            conn.commit()
            return self._row_to_message(row), False

    def update_message_intent(
        self,
        message_id: str,
        detected_intent: str | None,
        *,
        processing_status: str | None = None,
    ) -> None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                if processing_status is not None:
                    cur.execute(
                        "UPDATE messages SET detected_intent = %s, processing_status = %s WHERE message_id = %s",
                        (detected_intent, processing_status, message_id),
                    )
                else:
                    cur.execute(
                        "UPDATE messages SET detected_intent = %s WHERE message_id = %s",
                        (detected_intent, message_id),
                    )
            conn.commit()

    def list_messages(self, conversation_id: str) -> list[Message]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM conversations WHERE conversation_id = %s",
                    (conversation_id,),
                )
                if cur.fetchone() is None:
                    raise NotFoundError(
                        message=f"Conversation '{conversation_id}' was not found.",
                        details={"conversation_id": conversation_id},
                    )
                cur.execute(
                    """
                    SELECT * FROM messages
                    WHERE conversation_id = %s
                    ORDER BY created_at ASC, ctid ASC
                    """,
                    (conversation_id,),
                )
                rows = cur.fetchall()
            return [self._row_to_message(row) for row in rows]

    def get_latest_by_awb(self, awb: str) -> Conversation | None:
        clean_awb = awb.strip().upper()
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM conversations
                    WHERE awb = %s
                    ORDER BY updated_at DESC, ctid DESC
                    LIMIT 1
                    """,
                    (clean_awb,),
                )
                row = cur.fetchone()
            return self._row_to_conversation(row) if row is not None else None

    def list_conversations(
        self,
        *,
        awb: str | None = None,
        conversation_status: ConversationStatus | None = None,
        ndr_reason: NDRReasonCode | None = None,
        customer_language: CustomerLanguage | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[Conversation], int]:
        clauses: list[str] = []
        params: list[Any] = []

        if awb is not None and awb.strip():
            clauses.append("awb = %s")
            params.append(awb.strip().upper())
        if conversation_status is not None:
            clauses.append("conversation_status = %s")
            params.append(conversation_status.value)
        if ndr_reason is not None:
            clauses.append("ndr_reason = %s")
            params.append(ndr_reason.value)
        if customer_language is not None:
            clauses.append("customer_language = %s")
            params.append(customer_language.value)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) AS cnt FROM conversations {where_sql}", tuple(params))
                total = int(cur.fetchone()["cnt"])
                cur.execute(
                    f"""
                    SELECT * FROM conversations
                    {where_sql}
                    ORDER BY updated_at DESC, ctid DESC
                    LIMIT %s OFFSET %s
                    """,
                    (*params, limit, offset),
                )
                rows = cur.fetchall()
            return [self._row_to_conversation(row) for row in rows], total

    def mutate_conversation(
        self,
        conversation_id: str,
        mutator: Callable[
            [Conversation],
            tuple[ConversationStatus | None, str | None, dict[str, Any]],
        ],
    ) -> Conversation:
        now = _utc_now_iso()
        with self._pool.connection() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT * FROM conversations WHERE conversation_id = %s FOR UPDATE",
                        (conversation_id,),
                    )
                    row = cur.fetchone()
                    if row is None:
                        conn.rollback()
                        raise NotFoundError(
                            message=f"Conversation '{conversation_id}' was not found.",
                            details={"conversation_id": conversation_id},
                        )
                    current = self._row_to_conversation(row)
                    new_status, new_step, new_outcome = mutator(current)
                    status_val = (new_status or current.conversation_status).value
                    step_val = new_step if new_step is not None else current.current_step
                    outcome_json = json.dumps(new_outcome, sort_keys=True)

                    cur.execute(
                        """
                        UPDATE conversations
                        SET conversation_status = %s, current_step = %s,
                            structured_outcome = %s, updated_at = %s
                        WHERE conversation_id = %s
                        RETURNING *
                        """,
                        (status_val, step_val, outcome_json, now, conversation_id),
                    )
                    updated = cur.fetchone()
                conn.commit()
                return self._row_to_conversation(updated)
            except (NotFoundError, AppError):
                conn.rollback()
                raise

    def claim_processing(
        self,
        conversation_id: str,
        actor: str,
        *,
        lease_seconds: float = 90.0,
        owner_id: str | None = None,
    ) -> Conversation:
        now_dt = datetime.now(timezone.utc)
        expires_iso = (now_dt + timedelta(seconds=lease_seconds)).isoformat()

        def _claim(conv: Conversation) -> tuple[ConversationStatus | None, str | None, dict[str, Any]]:
            outcome = dict(conv.structured_outcome or {})
            active_actor = outcome.get("active_actor")
            active_until_raw = outcome.get("active_until")
            if active_actor and isinstance(active_until_raw, str):
                try:
                    active_until = _parse_iso(active_until_raw)
                except ValueError:
                    active_until = now_dt
                if active_until > now_dt:
                    raise AppError(
                        message=f"Conversation '{conversation_id}' is currently being handled by '{active_actor}'.",
                        error_code="CONVERSATION_BUSY",
                        status_code=status.HTTP_409_CONFLICT,
                        details={"conversation_id": conversation_id, "active_actor": str(active_actor)},
                    )
            outcome["active_actor"] = actor
            outcome["active_until"] = expires_iso
            if owner_id is not None:
                outcome["active_owner_id"] = owner_id
            else:
                outcome.pop("active_owner_id", None)
            return None, None, outcome

        return self.mutate_conversation(conversation_id, _claim)

    def renew_processing(
        self,
        conversation_id: str,
        actor: str,
        *,
        lease_seconds: float = 90.0,
        owner_id: str | None = None,
    ) -> bool:
        now_dt = datetime.now(timezone.utc)
        expires_iso = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
        renewed = False

        def _renew(conv: Conversation) -> tuple[ConversationStatus | None, str | None, dict[str, Any]]:
            nonlocal renewed
            outcome = dict(conv.structured_outcome or {})
            if outcome.get("active_actor") != actor:
                return None, None, outcome
            if owner_id is not None and outcome.get("active_owner_id") != owner_id:
                return None, None, outcome
            outcome["active_until"] = expires_iso
            renewed = True
            return None, None, outcome

        try:
            self.mutate_conversation(conversation_id, _renew)
            return renewed
        except NotFoundError:
            return False

    def release_processing(
        self,
        conversation_id: str,
        actor: str,
        *,
        owner_id: str | None = None,
    ) -> None:
        try:
            def _release(conv: Conversation) -> tuple[ConversationStatus | None, str | None, dict[str, Any]]:
                outcome = dict(conv.structured_outcome or {})
                if outcome.get("active_actor") == actor and (
                    owner_id is None or outcome.get("active_owner_id") == owner_id
                ):
                    outcome.pop("active_actor", None)
                    outcome.pop("active_until", None)
                    outcome.pop("active_owner_id", None)
                return None, None, outcome

            self.mutate_conversation(conversation_id, _release)
        except NotFoundError:
            pass
