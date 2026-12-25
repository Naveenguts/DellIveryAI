"""
Unit and optional isolated live integration tests for PostgreSQL stores.

Safety guarantees:
- NEVER prints or exposes `DATABASE_URL` or credentials.
- Live integration tests run strictly inside a freshly created ephemeral
  PostgreSQL schema (`test_mig_<hex>`) and drop ONLY that schema in `finally:`.
- Zero application tables or existing data are touched.
- Zero live TMS POST requests and zero Gemini API calls.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import Settings, get_settings
from app.core.database import (
    close_postgres_pools,
    normalize_database_url,
    redact_database_url,
)
from app.core.exceptions import AppError
from app.integrations.idempotency_store import SQLiteIdempotencyStore, get_idempotency_store
from app.integrations.postgres_idempotency_store import PostgresIdempotencyStore
from app.integrations.tms_exceptions import (
    TMSIdempotencyConflictError,
    TMSOperationInProgressError,
)
from app.models.conversation import ConversationStatus, CustomerLanguage, MessageSender
from app.models.ndr import NDRReasonCode
from app.services.conversation_store import (
    SQLiteConversationStore,
    clear_conversation_store_cache,
    get_conversation_store,
)
from app.services.postgres_conversation_store import PostgresConversationStore


# ---------------------------------------------------------------------------
# Unit tests (always run, zero network required)
# ---------------------------------------------------------------------------


def test_normalize_database_url_render_and_validation() -> None:
    assert normalize_database_url(None) is None
    assert normalize_database_url("") is None
    assert normalize_database_url("   ") is None

    assert (
        normalize_database_url("postgres://user:pass@dpg-host.render.com:5432/mydb")
        == "postgresql://user:pass@dpg-host.render.com:5432/mydb"
    )
    assert (
        normalize_database_url("postgresql+psycopg://user:pass@host/mydb")
        == "postgresql://user:pass@host/mydb"
    )
    assert (
        normalize_database_url("postgresql://user:pass@host/mydb?sslmode=require")
        == "postgresql://user:pass@host/mydb?sslmode=require"
    )

    secret = "super-secret-password-xyz"
    with pytest.raises(ValueError) as exc_info:
        normalize_database_url(f"mysql://user:{secret}@host/db")
    assert secret not in str(exc_info.value)

    with pytest.raises(ValueError):
        normalize_database_url("postgresql:///no-host")


def test_redact_database_url_masks_credentials() -> None:
    assert redact_database_url(None) == "not_configured"
    assert redact_database_url("invalid-url") == "invalid_url"
    redacted = redact_database_url("postgres://alice:s3cr3t@db.example.com:5432/rescue")
    assert "s3cr3t" not in redacted
    assert "alice" not in redacted
    assert "db.example.com" in redacted
    assert "/rescue" in redacted


def test_settings_normalizes_and_hides_database_url() -> None:
    cfg = Settings(database_url="postgres://alice:s3cr3t@db.example.com:5432/rescue")
    assert cfg.database_url == "postgresql://alice:s3cr3t@db.example.com:5432/rescue"
    assert "s3cr3t" not in repr(cfg)
    assert "alice" not in repr(cfg)


def test_factories_default_to_sqlite_without_database_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    get_settings.cache_clear()
    get_idempotency_store.cache_clear()
    clear_conversation_store_cache()
    try:
        conv_store = get_conversation_store(tmp_path / "conv.db")
        assert isinstance(conv_store, SQLiteConversationStore)

        idem_store = get_idempotency_store()
        assert isinstance(idem_store, SQLiteIdempotencyStore)
    finally:
        get_settings.cache_clear()
        get_idempotency_store.cache_clear()
        clear_conversation_store_cache()


# ---------------------------------------------------------------------------
# Isolated Live PostgreSQL Integration Tests (ephemeral schema only)
# ---------------------------------------------------------------------------


def _get_live_test_database_url() -> str | None:
    get_settings.cache_clear()
    raw = get_settings().database_url
    return raw if raw else None


@pytest.mark.skipif(
    not _get_live_test_database_url(),
    reason="DATABASE_URL is not configured; skipping live PostgreSQL integration test.",
)
def test_postgres_stores_isolated_schema_end_to_end() -> None:
    import psycopg
    from psycopg import sql

    db_url = _get_live_test_database_url()
    assert db_url is not None
    schema_name = f"test_mig_{uuid4().hex[:12]}"

    # Probe connectivity and create an isolated ephemeral schema.
    try:
        with psycopg.connect(db_url, connect_timeout=10, autocommit=True) as admin_conn:
            admin_conn.execute(
                sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name))
            )
    except Exception as exc:
        pytest.skip(f"Live PostgreSQL unreachable ({type(exc).__name__}); skipping integration test.")

    try:
        # 1. Initialize both stores strictly inside the isolated test schema.
        conv_store = PostgresConversationStore(db_url, schema=schema_name)
        idem_store = PostgresIdempotencyStore(db_url, schema=schema_name, owner_id="owner-a", lease_seconds=60.0)
        # Re-running schema initialization must be idempotent and preserve rows.
        conv = conv_store.create_conversation(
            conversation_id="pg-conv-1",
            awb="DLVPG0001",
            ndr_reason=NDRReasonCode.CUSTOMER_NOT_REACHABLE,
            customer_language=CustomerLanguage.EN,
        )
        assert conv.conversation_status == ConversationStatus.ACTIVE
        conv_store._init_schema()
        assert conv_store.get_conversation("pg-conv-1") is not None

        # 2. Messages: customer, agent, operator + idempotent client_message_id.
        m1, is_retry = conv_store.get_or_create_customer_message_for_processing(
            message_id="pg-m1",
            conversation_id="pg-conv-1",
            message_text="Tomorrow afternoon",
            client_message_id="cid-1",
        )
        assert is_retry is False
        assert m1.sender == MessageSender.CUSTOMER

        # Same pending client_message_id + same text resumes safely.
        m1_retry, is_retry2 = conv_store.get_or_create_customer_message_for_processing(
            message_id="pg-m1-dup",
            conversation_id="pg-conv-1",
            message_text="Tomorrow afternoon",
            client_message_id="cid-1",
        )
        assert is_retry2 is True
        assert m1_retry.message_id == "pg-m1"

        # Same pending client_message_id + different text -> 409 mismatch.
        with pytest.raises(AppError) as mismatch:
            conv_store.get_or_create_customer_message_for_processing(
                message_id="pg-m1-bad",
                conversation_id="pg-conv-1",
                message_text="Different text",
                client_message_id="cid-1",
            )
        assert mismatch.value.error_code == "IDEMPOTENCY_PAYLOAD_MISMATCH"

        # Mark completed -> duplicate rejected with 409.
        conv_store.update_message_intent("pg-m1", "FUTURE_DELIVERY_REQUESTED", processing_status="completed")
        with pytest.raises(AppError) as dup:
            conv_store.get_or_create_customer_message_for_processing(
                message_id="pg-m1-dup2",
                conversation_id="pg-conv-1",
                message_text="Tomorrow afternoon",
                client_message_id="cid-1",
            )
        assert dup.value.error_code == "DUPLICATE_CLIENT_MESSAGE"

        # Operator message sender works.
        op_msg = conv_store.add_message(
            message_id="pg-op-1",
            conversation_id="pg-conv-1",
            sender=MessageSender.OPERATOR,
            message_text="Operator joined",
        )
        assert op_msg.sender == MessageSender.OPERATOR

        # 3. Concurrent conversation processing lease: only 1 worker wins.
        def _try_claim(idx: int) -> bool:
            try:
                conv_store.claim_processing("pg-conv-1", "ai", lease_seconds=30.0, owner_id=f"w-{idx}")
                return True
            except AppError:
                return False

        with ThreadPoolExecutor(max_workers=4) as ex:
            wins = list(ex.map(_try_claim, range(4)))
        assert wins.count(True) == 1
        winner = f"w-{wins.index(True)}"
        assert conv_store.renew_processing("pg-conv-1", "ai", lease_seconds=30.0, owner_id="wrong") is False
        assert conv_store.renew_processing("pg-conv-1", "ai", lease_seconds=30.0, owner_id=winner) is True
        conv_store.release_processing("pg-conv-1", "ai", owner_id=winner)

        # 4. TMS Idempotency Store: claim, conflict, uncertain, lease expiry, owner fencing.
        now = datetime.now(timezone.utc)
        clock_holder = {"t": now}
        store_a = PostgresIdempotencyStore(
            db_url,
            schema=schema_name,
            owner_id="proc-a",
            lease_seconds=10.0,
            clock=lambda: clock_holder["t"],
        )
        store_b = PostgresIdempotencyStore(
            db_url,
            schema=schema_name,
            owner_id="proc-b",
            lease_seconds=10.0,
            clock=lambda: clock_holder["t"],
        )

        payload = {"date": "2026-12-26", "slot": "afternoon"}
        claim_a = store_a.claim_operation(
            operation_type="reattempt",
            awb="DLVPG0001",
            payload=payload,
            operation_id="op-pg-1",
        )
        assert claim_a.action == "execute"
        orig_key = claim_a.record.idempotency_key

        # Concurrent claim while lease active -> blocked.
        with pytest.raises(TMSOperationInProgressError):
            store_b.claim_operation(
                operation_type="reattempt",
                awb="DLVPG0001",
                payload=payload,
                operation_id="op-pg-1",
            )

        # Same operation identity with different payload -> conflict error.
        with pytest.raises(TMSIdempotencyConflictError):
            store_b.claim_operation(
                operation_type="reattempt",
                awb="DLVPG0001",
                payload={"date": "2026-12-27", "slot": "morning"},
                operation_id="op-pg-1",
            )

        # Uncertain error retains pending status & redacts phone numbers.
        uncertain = store_a.record_uncertain_error("op-pg-1", "Timeout reaching 9876543210")
        assert uncertain.status == "pending"
        assert "9876543210" not in (uncertain.error_summary or "")

        # Re-claim & expire lease -> owner B recovers reusing exact same idempotency_key.
        store_a.claim_operation(
            operation_type="reattempt",
            awb="DLVPG0001",
            payload=payload,
            operation_id="op-pg-1",
        )
        clock_holder["t"] = now + timedelta(seconds=30)
        reclaimed = store_b.claim_operation(
            operation_type="reattempt",
            awb="DLVPG0001",
            payload=payload,
            operation_id="op-pg-1",
        )
        assert reclaimed.action == "retry_pending"
        assert reclaimed.record.idempotency_key == orig_key

        # Owner fencing: stale owner A cannot overwrite owner B's state.
        with pytest.raises(TMSOperationInProgressError):
            store_a.mark_succeeded("op-pg-1")

        # Current owner B marks succeeded cleanly.
        done = store_b.mark_succeeded("op-pg-1")
        assert done.status == "succeeded"

        # Subsequent claim returns already_succeeded without executing again.
        repeat = store_b.claim_operation(
            operation_type="reattempt",
            awb="DLVPG0001",
            payload=payload,
            operation_id="op-pg-1",
        )
        assert repeat.action == "already_succeeded"

        # Re-running schema init preserves records.
        idem_store._init_schema()
        assert len(idem_store.list_operations("DLVPG0001")) == 1
    finally:
        close_postgres_pools()
        with psycopg.connect(db_url, connect_timeout=10, autocommit=True) as admin_conn:
            admin_conn.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema_name))
            )
