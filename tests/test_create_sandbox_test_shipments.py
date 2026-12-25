"""
Local mocked tests for `scripts/create_sandbox_test_shipments.py`.

Zero live network calls or POST requests are executed.
"""

import argparse
import asyncio
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch

import httpx
import pytest

from app.core.config import Settings
from app.integrations.tms_client import DelliveryTMSClient, SlidingWindowRateLimiter
from app.integrations.tms_exceptions import TMSClientError
import scripts.create_sandbox_test_shipments as create_mod

SECRET_KEY = "sk-sandbox-secret-999"
SANDBOX_URL = "https://d2fx6o52qv8n2b.cloudfront.net"


def _sandbox_settings() -> Settings:
    return Settings(
        tms_base_url=SANDBOX_URL,
        tms_api_key=SECRET_KEY,
        tms_timeout=5.0,
        tms_max_retries=3,  # Script must still override to max_retries=0
    )


def _args(db_path: Path, *, execute: bool = False) -> argparse.Namespace:
    return argparse.Namespace(execute=execute, record_db=str(db_path))


def _client_factory(handler):
    def factory(settings, **kwargs):
        assert kwargs.get("max_retries") == 0, "Script must disable auto-retries on /v1/sandbox/ndr"
        return DelliveryTMSClient(
            settings=settings,
            transport=httpx.MockTransport(handler),
            rate_limiter=SlidingWindowRateLimiter(100, 60),
            **kwargs,
        )

    return factory


def test_specs_cover_all_five_required_reasons_and_are_synthetic():
    reasons = [s["reason_code"] for s in create_mod.SYNTHETIC_SHIPMENT_SPECS]
    assert reasons == [
        "CUSTOMER_NOT_REACHABLE",
        "ADDRESS_ISSUE",
        "COD_NOT_READY",
        "CUSTOMER_REFUSED",
        "FUTURE_DELIVERY_REQUESTED",
    ]
    assert all(s["customer_name"].startswith("Sandbox Test") for s in create_mod.SYNTHETIC_SHIPMENT_SPECS)


def test_sandbox_host_guard_and_sanitization():
    with pytest.raises(SystemExit):
        create_mod._validate_sandbox_config("https://prod.example.com", SECRET_KEY)
    with pytest.raises(SystemExit):
        create_mod._validate_sandbox_config(SANDBOX_URL, "your_tms_api_key_here")

    raw_resp = {
        "awb": "DLVSYN001",
        "ndr_id": "NDRSYN001",
        "reason_code": "ADDRESS_ISSUE",
        "customer": {"name": "Hidden Name", "phone": "9876543210"},
        "address": {"line1": "99 Hidden Street"},
        "payment_url": "https://pay.test/checkout?token=abc",
    }
    summary = create_mod.safe_create_summary(raw_resp, SECRET_KEY)
    rendered = str(summary)
    assert summary["allowlisted_fields"]["awb"] == "DLVSYN001"
    assert "Hidden Name" not in rendered
    assert "9876543210" not in rendered
    assert "Hidden Street" not in rendered
    assert "pay.test" not in rendered

    err = TMSClientError(
        message=f"error key {SECRET_KEY} phone 9876543210 email a@b.com",
        upstream_status=400,
        details={"upstream_status": 400},
    )
    assert create_mod._safe_error(err) == "TMS_HTTP_400 (http_status=400)"

    # Malformed AWBs rejected
    assert create_mod.extract_created_awb({"awb": "bad awb /../../"}) is None
    assert create_mod.extract_created_awb({"awb": "https://evil.test"}) is None
    assert create_mod.extract_created_awb({"data": {"awb": "DLVSYN_123"}}) == "DLVSYN_123"


def test_dry_run_sends_zero_posts(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    db_path = tmp_path / "sandbox.db"
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        return httpx.Response(200, json={})

    with (
        patch.object(create_mod, "get_settings", return_value=_sandbox_settings()),
        patch.object(create_mod, "DelliveryTMSClient", side_effect=_client_factory(handler)),
    ):
        rc = asyncio.run(create_mod._run(_args(db_path, execute=False)))

    assert rc == 0
    assert posts == []
    assert not db_path.exists()
    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    assert "Sandbox Test" not in out


def test_execute_and_rerun_prevent_duplicate_shipments(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    db_path = tmp_path / "sandbox.db"
    post_payloads: list[dict] = []
    post_idem_keys: list[str | None] = []
    get_paths: list[str] = []
    counter = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal counter
        if request.method == "POST":
            assert request.url.path == "/v1/sandbox/ndr"
            counter += 1
            body = json.loads(request.content.decode("utf-8"))
            post_payloads.append(body)
            post_idem_keys.append(request.headers.get("Idempotency-Key"))
            awb = f"DLVSYN1000{counter}"
            return httpx.Response(
                201,
                json={
                    "awb": awb,
                    "ndr_id": f"NDRSYN{counter}",
                    "reason_code": body["reason_code"],
                    "customer": {"name": "Should Not Print", "phone": "9876543210"},
                    "address": {"line1": "99 Should Not Print Road"},
                },
            )
        if request.method == "GET":
            get_paths.append(request.url.path)
            awb = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={
                    "awb": awb,
                    "status": "NDR",
                    "payment_mode": "COD",
                    "cod_amount": 499,
                    "opted_out": False,
                    "address": {"line1": "99 Should Not Print Road", "city": "Mumbai", "pincode": "400013"},
                    "timeline": [{"event": "created"}],
                },
            )
        raise AssertionError(f"Unexpected {request.method} {request.url.path}")

    # Run 1: approve ONLY slots 1 and 3
    answers_run1 = iter(["YES", "yes", "YES", "no", ""])
    with (
        patch.object(create_mod, "get_settings", return_value=_sandbox_settings()),
        patch.object(create_mod, "DelliveryTMSClient", side_effect=_client_factory(handler)),
        patch("builtins.input", side_effect=lambda _: next(answers_run1)),
    ):
        rc1 = asyncio.run(create_mod._run(_args(db_path, execute=True)))

    assert rc1 == 0
    assert [p["reason_code"] for p in post_payloads] == ["CUSTOMER_NOT_REACHABLE", "COD_NOT_READY"]
    assert all(k is not None for k in post_idem_keys)
    assert len(set(post_idem_keys)) == 2
    assert get_paths == ["/v1/shipments/DLVSYN10001", "/v1/shipments/DLVSYN10002"]

    # Run 2: even if operator types YES for ALL 5, slots 1 & 3 are skipped (NO duplicate POSTs!)
    answers_run2 = iter(["YES", "YES", "YES"])  # Only slots 2, 4, 5 prompt
    with (
        patch.object(create_mod, "get_settings", return_value=_sandbox_settings()),
        patch.object(create_mod, "DelliveryTMSClient", side_effect=_client_factory(handler)),
        patch("builtins.input", side_effect=lambda _: next(answers_run2)),
    ):
        rc2 = asyncio.run(create_mod._run(_args(db_path, execute=True)))

    assert rc2 == 0
    assert len(post_payloads) == 5  # Total across BOTH runs is exactly 5, never 7
    out = capsys.readouterr().out
    assert "Already created" in out
    assert SECRET_KEY not in out
    assert "9876543210" not in out
    assert "Should Not Print" not in out

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT slot, creation_status FROM sandbox_test_shipments ORDER BY slot"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [
        ("address", "created"),
        ("optout", "created"),
        ("prepaid", "created"),
        ("reattempt", "created"),
        ("rto", "created"),
    ]


def test_lost_response_and_missing_awb_block_rerun_without_retry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    db_path = tmp_path / "uncertain.db"
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        if len(posts) == 1:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, json={"created": True, "awb": "bad awb!!"})

    # Run 1: slot 1 times out (uncertain), slot 2 returns malformed AWB (missing_awb)
    answers_run1 = iter(["YES", "YES", "no", "no", "no"])
    with (
        patch.object(create_mod, "get_settings", return_value=_sandbox_settings()),
        patch.object(create_mod, "DelliveryTMSClient", side_effect=_client_factory(handler)),
        patch("builtins.input", side_effect=lambda _: next(answers_run1)),
    ):
        rc1 = asyncio.run(create_mod._run(_args(db_path, execute=True)))

    assert rc1 == 0
    assert len(posts) == 2  # Zero automatic retries!

    # Run 2: slots 1 & 2 MUST be blocked automatically without even prompting!
    answers_run2 = iter(["no", "no", "no"])
    with (
        patch.object(create_mod, "get_settings", return_value=_sandbox_settings()),
        patch.object(create_mod, "DelliveryTMSClient", side_effect=_client_factory(handler)),
        patch("builtins.input", side_effect=lambda _: next(answers_run2)),
    ):
        rc2 = asyncio.run(create_mod._run(_args(db_path, execute=True)))

    assert rc2 == 0
    assert len(posts) == 2  # Still zero extra POSTs!

    out = capsys.readouterr().out
    assert "creation_status='uncertain'" in out
    assert "creation_status='missing_awb'" in out


def test_default_db_is_separate_from_tms_operations_db():
    assert create_mod.DEFAULT_RECORD_DB.name == "sandbox_created_shipments.db"
    assert create_mod.DEFAULT_RECORD_DB.name != "sandbox_verify_ops.db"


def test_legacy_schema_migration_preserves_tms_operations_and_rerun_guards(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    db_path = tmp_path / "shared_legacy.db"
    conn = sqlite3.connect(str(db_path))
    try:
        # Existing tms_operations table with a row that MUST never be touched
        conn.execute(
            """
            CREATE TABLE tms_operations (
                operation_id     TEXT PRIMARY KEY,
                operation_type   TEXT NOT NULL,
                awb              TEXT NOT NULL,
                payload_hash     TEXT NOT NULL,
                idempotency_key  TEXT NOT NULL UNIQUE,
                status           TEXT NOT NULL,
                created_at       TEXT NOT NULL,
                updated_at       TEXT NOT NULL,
                error_summary    TEXT,
                owner_id         TEXT,
                lease_expires_at TEXT
            );
            """
        )
        conn.execute(
            """
            INSERT INTO tms_operations VALUES (
                'keep-op-1', 'reattempt', 'DLVKEEP1', 'hash123', 'key-keep-1',
                'succeeded', '2026-12-22T10:00:00+00:00', '2026-12-22T10:00:00+00:00',
                NULL, NULL, NULL
            );
            """
        )
        # Legacy sandbox_test_shipments table (missing idempotency_key & creation_status; awb NOT NULL)
        conn.execute(
            """
            CREATE TABLE sandbox_test_shipments (
                slot         TEXT PRIMARY KEY,
                reason_code  TEXT NOT NULL,
                awb          TEXT NOT NULL UNIQUE,
                ndr_id       TEXT,
                status       TEXT,
                payment_mode TEXT,
                recorded_at  TEXT NOT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO sandbox_test_shipments VALUES (
                'reattempt', 'CUSTOMER_NOT_REACHABLE', 'DLVLEGACY1',
                'NDRLEG1', 'NDR', 'COD', '2026-12-22T10:00:00+00:00'
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
            return httpx.Response(201, json={"awb": "DLVNEW_ADDRESS", "ndr_id": "NDRNEW1"})
        return httpx.Response(
            200,
            json={
                "awb": "DLVNEW_ADDRESS",
                "status": "NDR",
                "payment_mode": "COD",
                "address": {"city": "Mumbai", "pincode": "400013"},
                "timeline": [],
            },
        )

    # Dry-run reads legacy DB strictly read-only without mutating it
    with (
        patch.object(create_mod, "get_settings", return_value=_sandbox_settings()),
        patch.object(create_mod, "DelliveryTMSClient", side_effect=_client_factory(handler)),
    ):
        rc_dry = asyncio.run(create_mod._run(_args(db_path, execute=False)))
    assert rc_dry == 0
    assert posts == []
    assert "slot=reattempt state=created" in capsys.readouterr().out

    # Execute: slot 'reattempt' (migrated as 'created') is skipped; slot 'address' migrates & creates
    answers = iter(["YES", "no", "no", "no"])  # only slots 2..5 prompt
    with (
        patch.object(create_mod, "get_settings", return_value=_sandbox_settings()),
        patch.object(create_mod, "DelliveryTMSClient", side_effect=_client_factory(handler)),
        patch("builtins.input", side_effect=lambda _: next(answers)),
    ):
        rc_exec = asyncio.run(create_mod._run(_args(db_path, execute=True)))
    assert rc_exec == 0
    assert len(posts) == 1

    # Verify tms_operations row is completely untouched and sandbox_test_shipments upgraded safely
    conn = sqlite3.connect(str(db_path))
    try:
        ops_rows = conn.execute(
            "SELECT operation_id, awb, idempotency_key, status FROM tms_operations"
        ).fetchall()
        assert ops_rows == [("keep-op-1", "DLVKEEP1", "key-keep-1", "succeeded")]

        ship_rows = conn.execute(
            "SELECT slot, creation_status, awb, idempotency_key FROM sandbox_test_shipments ORDER BY slot"
        ).fetchall()
        assert ship_rows[0][0:3] == ("address", "created", "DLVNEW_ADDRESS")
        assert ship_rows[1] == ("reattempt", "created", "DLVLEGACY1", "legacy:reattempt")
    finally:
        conn.close()
