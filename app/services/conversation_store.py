"""
SQLite persistence layer for conversations and messages.

Design choices:
- Uses its own separate database (`CONVERSATIONS_DB_PATH`, default
  `data/conversations.db`) so existing TMS operation records in
  `data/tms_operations.db` and `data/sandbox_verify_ops.db` are never modified.
- Enables WAL mode, foreign keys, `busy_timeout=5000`, and explicit
  `BEGIN IMMEDIATE` transactions for reliable persistence across restarts.
- Stores zero customer name, phone, email, or street address columns, and
  never logs message text or API keys.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

from fastapi import status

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


class SQLiteConversationStore:
    """Persistent SQLite storage for NDR conversations and message history."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,  # Explicit BEGIN IMMEDIATE transactions
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    message_id        TEXT PRIMARY KEY,
                    conversation_id   TEXT NOT NULL,
                    sender            TEXT NOT NULL CHECK (sender IN ('customer', 'agent', 'operator')),
                    message_text      TEXT NOT NULL,
                    detected_intent   TEXT,
                    client_message_id TEXT,
                    processing_status TEXT,
                    created_at        TEXT NOT NULL,
                    FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id)
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_conversations_awb
                ON conversations (awb);
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_conversations_status
                ON conversations (conversation_status);
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_messages_conversation_created
                ON messages (conversation_id, created_at);
                """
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

        # Backward-compatible migration for existing DBs created before MessageSender.OPERATOR.
        self._migrate_messages_sender_check_if_needed()
        # Backward-compatible migration adding optional per-conversation client_message_id.
        self._migrate_messages_client_id_if_needed()

    def _migrate_messages_client_id_if_needed(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cols = {
                str(r["name"]).lower()
                for r in conn.execute("PRAGMA table_info(messages)").fetchall()
            }
            if "client_message_id" not in cols:
                conn.execute("ALTER TABLE messages ADD COLUMN client_message_id TEXT;")
            if "processing_status" not in cols:
                conn.execute("ALTER TABLE messages ADD COLUMN processing_status TEXT;")
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_conversation_client_id
                ON messages (conversation_id, client_message_id)
                WHERE client_message_id IS NOT NULL;
                """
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

    def _migrate_messages_sender_check_if_needed(self) -> None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'messages'"
            ).fetchone()
            if row is None or not row["sql"]:
                return
            ddl = str(row["sql"])
            if "'operator'" in ddl.lower():
                return

            # SQLite requires toggling foreign_keys outside a transaction.
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    CREATE TABLE messages_new (
                        message_id      TEXT PRIMARY KEY,
                        conversation_id TEXT NOT NULL,
                        sender          TEXT NOT NULL CHECK (sender IN ('customer', 'agent', 'operator')),
                        message_text    TEXT NOT NULL,
                        detected_intent TEXT,
                        created_at      TEXT NOT NULL,
                        FOREIGN KEY (conversation_id) REFERENCES conversations(conversation_id)
                    );
                    """
                )
                conn.execute(
                    """
                    INSERT INTO messages_new (
                        message_id, conversation_id, sender, message_text,
                        detected_intent, created_at
                    )
                    SELECT
                        message_id, conversation_id, sender, message_text,
                        detected_intent, created_at
                    FROM messages;
                    """
                )
                conn.execute("DROP TABLE messages;")
                conn.execute("ALTER TABLE messages_new RENAME TO messages;")
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_messages_conversation_created
                    ON messages (conversation_id, created_at);
                    """
                )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.execute("PRAGMA foreign_keys = ON;")
        finally:
            conn.close()

    @staticmethod
    def _row_to_conversation(row: sqlite3.Row) -> Conversation:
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
    def _row_to_message(row: sqlite3.Row) -> Message:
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
        now = _utc_now_iso()
        outcome_json = (
            json.dumps(structured_outcome, sort_keys=True)
            if structured_outcome is not None
            else None
        )
        lang_value = customer_language.value if customer_language is not None else None

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO conversations (
                        conversation_id, awb, ndr_reason, customer_language,
                        conversation_status, current_step, structured_outcome,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK")
                raise AppError(
                    message=f"Conversation '{conversation_id}' already exists.",
                    error_code="CONVERSATION_ALREADY_EXISTS",
                    status_code=status.HTTP_409_CONFLICT,
                    details={"conversation_id": conversation_id},
                ) from exc
            row = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_conversation(row)
        except AppError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def get_conversation(self, conversation_id: str) -> Conversation | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            return self._row_to_conversation(row) if row is not None else None
        finally:
            conn.close()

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
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if existing is None:
                conn.execute("COMMIT")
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

            conn.execute(
                """
                UPDATE conversations
                SET conversation_status = ?,
                    current_step = ?,
                    structured_outcome = ?,
                    updated_at = ?
                WHERE conversation_id = ?
                """,
                (new_status, new_step, new_outcome, now, conversation_id),
            )
            updated = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_conversation(updated)
        except NotFoundError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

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
        now = _utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            exists = conn.execute(
                "SELECT 1 FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if exists is None:
                conn.execute("COMMIT")
                raise NotFoundError(
                    message=f"Conversation '{conversation_id}' was not found.",
                    details={"conversation_id": conversation_id},
                )

            try:
                conn.execute(
                    """
                    INSERT INTO messages (
                        message_id, conversation_id, sender, message_text,
                        detected_intent, client_message_id, processing_status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
            except sqlite3.IntegrityError as exc:
                err_text = str(exc).lower()
                conn.execute("ROLLBACK")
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

            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
                (now, conversation_id),
            )
            row = conn.execute(
                "SELECT * FROM messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_message(row)
        except (NotFoundError, AppError):
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def get_or_create_customer_message_for_processing(
        self,
        *,
        message_id: str,
        conversation_id: str,
        message_text: str,
        client_message_id: str | None = None,
    ) -> tuple[Message, bool]:
        """
        Atomically insert a pending customer message or resume an existing
        previously-failed (`processing_status == 'pending'`) message with the
        same `(conversation_id, client_message_id)`.

        Returns `(message, is_retry)`.
        Raises HTTP 409 `DUPLICATE_CLIENT_MESSAGE` if the message was already completed.
        """
        now = _utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            exists = conn.execute(
                "SELECT 1 FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if exists is None:
                conn.execute("COMMIT")
                raise NotFoundError(
                    message=f"Conversation '{conversation_id}' was not found.",
                    details={"conversation_id": conversation_id},
                )

            if client_message_id is not None:
                existing = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE conversation_id = ? AND client_message_id = ?
                    """,
                    (conversation_id, client_message_id),
                ).fetchone()
                if existing is not None:
                    proc_status = existing["processing_status"]
                    if proc_status == "pending":
                        if existing["message_text"] != message_text:
                            conn.execute("COMMIT")
                            raise AppError(
                                message=f"Client message '{client_message_id}' was already submitted with different text.",
                                error_code="IDEMPOTENCY_PAYLOAD_MISMATCH",
                                status_code=status.HTTP_409_CONFLICT,
                                details={
                                    "conversation_id": conversation_id,
                                    "client_message_id": client_message_id,
                                },
                            )
                        conn.execute("COMMIT")
                        return self._row_to_message(existing), True
                    conn.execute("COMMIT")
                    raise AppError(
                        message=f"Client message '{client_message_id}' was already processed for this conversation.",
                        error_code="DUPLICATE_CLIENT_MESSAGE",
                        status_code=status.HTTP_409_CONFLICT,
                        details={
                            "conversation_id": conversation_id,
                            "client_message_id": client_message_id,
                        },
                    )

            conn.execute(
                """
                INSERT INTO messages (
                    message_id, conversation_id, sender, message_text,
                    detected_intent, client_message_id, processing_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
                (now, conversation_id),
            )
            row = conn.execute(
                "SELECT * FROM messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_message(row), False
        except (NotFoundError, AppError):
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def update_message_intent(
        self,
        message_id: str,
        detected_intent: str | None,
        *,
        processing_status: str | None = None,
    ) -> None:
        """Update `detected_intent` (and optionally `processing_status`) atomically."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if processing_status is not None:
                conn.execute(
                    "UPDATE messages SET detected_intent = ?, processing_status = ? WHERE message_id = ?",
                    (detected_intent, processing_status, message_id),
                )
            else:
                conn.execute(
                    "UPDATE messages SET detected_intent = ? WHERE message_id = ?",
                    (detected_intent, message_id),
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

    def list_messages(self, conversation_id: str) -> list[Message]:
        conn = self._connect()
        try:
            exists = conn.execute(
                "SELECT 1 FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if exists is None:
                raise NotFoundError(
                    message=f"Conversation '{conversation_id}' was not found.",
                    details={"conversation_id": conversation_id},
                )
            rows = conn.execute(
                """
                SELECT * FROM messages
                WHERE conversation_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (conversation_id,),
            ).fetchall()
            return [self._row_to_message(row) for row in rows]
        finally:
            conn.close()

    def get_latest_by_awb(self, awb: str) -> Conversation | None:
        """Return the most recently updated conversation for `awb`, or None if absent."""
        clean_awb = awb.strip().upper()
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM conversations
                WHERE awb = ?
                ORDER BY updated_at DESC, rowid DESC
                LIMIT 1
                """,
                (clean_awb,),
            ).fetchone()
            return self._row_to_conversation(row) if row is not None else None
        finally:
            conn.close()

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
        """List persisted conversations with optional filters and pagination."""
        clauses: list[str] = []
        params: list[Any] = []

        if awb is not None and awb.strip():
            clauses.append("awb = ?")
            params.append(awb.strip().upper())
        if conversation_status is not None:
            clauses.append("conversation_status = ?")
            params.append(conversation_status.value)
        if ndr_reason is not None:
            clauses.append("ndr_reason = ?")
            params.append(ndr_reason.value)
        if customer_language is not None:
            clauses.append("customer_language = ?")
            params.append(customer_language.value)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._connect()
        try:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM conversations {where_sql}",
                    tuple(params),
                ).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT * FROM conversations
                {where_sql}
                ORDER BY updated_at DESC, rowid DESC
                LIMIT ? OFFSET ?
                """,
                (*params, limit, offset),
            ).fetchall()
            return [self._row_to_conversation(row) for row in rows], total
        finally:
            conn.close()

    def mutate_conversation(
        self,
        conversation_id: str,
        mutator: Callable[
            [Conversation],
            tuple[ConversationStatus | None, str | None, dict[str, Any]],
        ],
    ) -> Conversation:
        """
        Atomically read, validate, and update a conversation inside `BEGIN IMMEDIATE`
        to prevent concurrent AI and operator state races.
        """
        now = _utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                raise NotFoundError(
                    message=f"Conversation '{conversation_id}' was not found.",
                    details={"conversation_id": conversation_id},
                )

            current = self._row_to_conversation(row)
            new_status, new_step, new_outcome = mutator(current)
            status_val = (new_status or current.conversation_status).value
            step_val = new_step if new_step is not None else current.current_step
            outcome_json = json.dumps(new_outcome, sort_keys=True)

            conn.execute(
                """
                UPDATE conversations
                SET conversation_status = ?, current_step = ?,
                    structured_outcome = ?, updated_at = ?
                WHERE conversation_id = ?
                """,
                (status_val, step_val, outcome_json, now, conversation_id),
            )
            updated = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            conn.execute("COMMIT")
            return self._row_to_conversation(updated)
        except (NotFoundError, AppError):
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def claim_processing(
        self,
        conversation_id: str,
        actor: str,
        *,
        lease_seconds: float = 90.0,
        owner_id: str | None = None,
    ) -> Conversation:
        """
        Atomically claim turn processing (`ai` or `operator`) inside
        `BEGIN IMMEDIATE` so concurrent AI/AI and AI/operator turns never overlap.
        """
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
        """Extend the processing lease ONLY if still owned by `(actor, owner_id)`."""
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
        """Release the processing lease ONLY if still owned by `(actor, owner_id)`."""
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


_CONVERSATION_STORE_LOCK = threading.Lock()
_CONVERSATION_STORES: dict[Path, SQLiteConversationStore] = {}
_PG_CONVERSATION_STORES: dict[str, Any] = {}


def get_conversation_store(db_path: str | Path | None = None) -> Any:
    """
    Return a process-cached conversation store.

    - Uses `PostgresConversationStore` when `DATABASE_URL` is configured and no
      explicit override SQLite path is provided (or when `db_path` matches the
      default `conversations_db_path`).
    - Otherwise returns a cached `SQLiteConversationStore` keyed by resolved `db_path`.
    """
    from app.core.config import get_settings

    settings = get_settings()
    use_postgres = bool(settings.database_url) and (
        db_path is None or Path(db_path).resolve() == settings.conversations_db_path.resolve()
    )
    if use_postgres and settings.database_url:
        with _CONVERSATION_STORE_LOCK:
            store = _PG_CONVERSATION_STORES.get(settings.database_url)
            if store is None:
                from app.services.postgres_conversation_store import PostgresConversationStore

                store = PostgresConversationStore(settings.database_url)
                _PG_CONVERSATION_STORES[settings.database_url] = store
            return store

    resolved = Path(db_path or settings.conversations_db_path).resolve()
    with _CONVERSATION_STORE_LOCK:
        store = _CONVERSATION_STORES.get(resolved)
        if store is None:
            store = SQLiteConversationStore(resolved)
            _CONVERSATION_STORES[resolved] = store
        return store


def clear_conversation_store_cache() -> None:
    """Clear cached store instances (intended for tests)."""
    with _CONVERSATION_STORE_LOCK:
        _CONVERSATION_STORES.clear()
        _PG_CONVERSATION_STORES.clear()
