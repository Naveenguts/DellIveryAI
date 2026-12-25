"""
Automated local tests for `scripts/verify_tms_writes.py`.

All HTTP calls are mocked via `httpx.MockTransport` — zero live TMS calls or writes.
"""

import argparse
import asyncio
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from app.core.config import Settings
from app.integrations.tms_client import DelliveryTMSClient, SlidingWindowRateLimiter
from app.integrations.tms_exceptions import TMSClientError
import scripts.verify_tms_writes as verify_mod

SECRET_KEY = "sk-live-secret-token-xyz"
SANDBOX_URL = "https://d2fx6o52qv8n2b.cloudfront.net"


def _sandbox_settings() -> Settings:
    return Settings(
        tms_base_url=SANDBOX_URL,
        tms_api_key=SECRET_KEY,
        tms_timeout=5.0,
        tms_max_retries=0,
        tms_operation_timeout_seconds=10.0,
        tms_operation_lease_seconds=30.0,
    )


def _args(**overrides) -> argparse.Namespace:
    base = {
        "list_candidates": False,
        "execute": False,
        "awb_reattempt": "AWB1",
        "awb_address": "AWB2",
        "awb_prepaid": "AWB3",
        "awb_rto": "AWB4",
        "awb_optout": "AWB5",
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _shipment_json(awb: str, *, status="NDR", payment_mode="COD", opted_out=False, timeline_len=1, pincode="400013"):
    return {
        "awb": awb,
        "status": status,
        "payment_mode": payment_mode,
        "cod_amount": 499,
        "opted_out": opted_out,
        "next_attempt": None,
        "address": {"line1": "99 Secret Tower", "city": "Mumbai", "pincode": pincode},
        "customer": {"name": "Alice Hidden", "phone": "9876543210", "email": "alice@example.com"},
        "timeline": [{"event": "failed"} for _ in range(timeline_len)],
    }


# 1. Sanitization & explicit allowlist tests
def test_sanitization_and_allowlist_strip_pii_secrets_and_urls():
    raw_payload = {
        "ok": True,
        "status": "updated",
        "payment_url": "https://pay.example.com/checkout?token=secret123",
        "customer_name": "Alice Hidden",
        "phone": "9876543210",
        "email": "alice@example.com",
        "address": {"line1": "99 Secret Tower"},
        "nested_blob": {"unexpected": "sensitive"},
        "note": "Call 9876543210",
        "awb": "AWB1",
    }
    summary = verify_mod._safe_post_summary(raw_payload, SECRET_KEY)
    rendered = str(summary)
    assert summary["allowlisted_fields"] == {"ok": True, "status": "updated", "awb": "AWB1"}
    assert "Alice Hidden" not in rendered
    assert "9876543210" not in rendered
    assert "alice@example.com" not in rendered
    assert "Secret Tower" not in rendered
    assert "secret123" not in rendered
    assert "sensitive" not in rendered

    # Raw upstream error message must NOT be exposed by _safe_error
    err = TMSClientError(
        message=f"Bad email alice@example.com phone 9876543210 key {SECRET_KEY} Authorization: Bearer abc.def",
        upstream_status=422,
        details={"upstream_status": 422},
    )
    formatted = verify_mod._safe_error(err)
    assert formatted == "TMS_HTTP_422 (http_status=422)"
    assert "alice@example.com" not in formatted
    assert "9876543210" not in formatted
    assert SECRET_KEY not in formatted
    assert "abc.def" not in formatted

    # error_summary maps strictly to safe category tokens
    assert verify_mod._safe_error_category(None) == "NONE"
    assert verify_mod._safe_error_category("TMS_TIMEOUT: alice@example.com 9876543210") == "TMS_TIMEOUT"
    assert verify_mod._safe_error_category("TMS_RATE_LIMITED: quota") == "TMS_RATE_LIMITED"
    assert verify_mod._safe_error_category("TMS_UPSTREAM_500: boom") == "TMS_SERVER_5XX"
    assert verify_mod._safe_error_category("TMS_HTTP_422: secret line1") == "TMS_CLIENT_4XX"
    assert verify_mod._safe_error_category("mystery phone 9876543210") == "UNCERTAIN_ERROR"


# 2. Sandbox host & distinct AWB / unique operation_id validation
def test_sandbox_host_distinct_awb_and_unique_op_id_checks():
    with pytest.raises(SystemExit):
        verify_mod._validate_sandbox_config("https://prod.dellivery.in", SECRET_KEY)
    with pytest.raises(SystemExit):
        verify_mod._validate_sandbox_config("http://d2fx6o52qv8n2b.cloudfront.net", SECRET_KEY)
    with pytest.raises(SystemExit):
        verify_mod._validate_sandbox_config(SANDBOX_URL, "your_tms_api_key_here")

    with pytest.raises(SystemExit):
        verify_mod._validate_distinct_awbs(
            {"reattempt": "AWB1", "address": "awb1", "prepaid": "AWB3", "rto": "AWB4", "optout": "AWB5"}
        )

    with pytest.raises(SystemExit):
        verify_mod._validate_unique_operation_ids([{"operation_id": "dup"}, {"operation_id": "dup"}])


# 3. Baseline precondition checks for all 5 operations
def test_baseline_preconditions():
    ndr_cod = verify_mod._safe_shipment_snapshot(_shipment_json("AWB1"), SECRET_KEY)
    assert verify_mod.validate_shipment_precondition("reattempt", "AWB1", ndr_cod)[0] is True
    assert verify_mod.validate_shipment_precondition("reattempt", "OTHER", ndr_cod)[0] is False
    assert verify_mod.validate_shipment_precondition("prepaid", "AWB1", ndr_cod)[0] is True
    assert verify_mod.validate_shipment_precondition("rto", "AWB1", ndr_cod)[0] is True
    assert verify_mod.validate_shipment_precondition("optout", "AWB1", ndr_cod)[0] is True

    # Wrong status / already prepaid / opted out
    delivered = verify_mod._safe_shipment_snapshot(_shipment_json("AWB1", status="DELIVERED"), SECRET_KEY)
    assert verify_mod.validate_shipment_precondition("reattempt", "AWB1", delivered)[0] is False
    assert verify_mod.validate_shipment_precondition("rto", "AWB1", delivered)[0] is False

    prepaid = verify_mod._safe_shipment_snapshot(_shipment_json("AWB1", payment_mode="PREPAID"), SECRET_KEY)
    assert verify_mod.validate_shipment_precondition("prepaid", "AWB1", prepaid)[0] is False

    opted = verify_mod._safe_shipment_snapshot(_shipment_json("AWB1", opted_out=True), SECRET_KEY)
    assert verify_mod.validate_shipment_precondition("optout", "AWB1", opted)[0] is False

    # Address requires valid=True and serviceable=True
    assert verify_mod.validate_shipment_precondition("address", "AWB1", ndr_cod, {"valid": True, "serviceable": True})[0] is True
    assert verify_mod.validate_shipment_precondition("address", "AWB1", ndr_cod, {"valid": False, "serviceable": True})[0] is False
    assert verify_mod.validate_shipment_precondition("address", "AWB1", ndr_cod, {"serviceable": True})[0] is False


# 4. Dry-run default, review-all-5 gate, per-write exact YES, and baseline GET failure abort
def test_dry_run_and_confirmation_behaviour(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    db_path = tmp_path / "verify_ops.db"
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
            return httpx.Response(200, json={"ok": True, "status": "scheduled"})
        if request.url.path == "/v1/shipments/AWB2":
            return httpx.Response(500, json={"error": {"message": "fail"}})  # Baseline GET fails for AWB2
        if request.url.path.startswith("/v1/shipments/"):
            awb = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=_shipment_json(awb))
        if request.url.path == "/v1/ndr":
            return httpx.Response(200, json={"data": []})
        raise AssertionError(f"Unexpected {request.method} {request.url.path}")

    def client_factory(settings):
        return DelliveryTMSClient(
            settings=settings,
            transport=httpx.MockTransport(handler),
            rate_limiter=SlidingWindowRateLimiter(100, 60),
            max_retries=0,
        )

    # A: Dry-run sends 0 POSTs and shows all 5 baselines
    with (
        patch.object(verify_mod, "get_settings", return_value=_sandbox_settings()),
        patch.object(verify_mod, "VERIFY_DB_PATH", db_path),
        patch.object(verify_mod, "DelliveryTMSClient", side_effect=client_factory),
    ):
        rc = asyncio.run(verify_mod._run_verification(_args(execute=False)))
    assert rc == 0
    assert posts == []
    out = capsys.readouterr().out
    assert "Phase 1: Baseline GET Inspection" in out
    assert "DRY-RUN" in out
    assert "9876543210" not in out
    assert "Alice Hidden" not in out
    assert "Secret Tower" not in out

    # B: --execute with lowercase 'yes' at review gate sends 0 POSTs
    with (
        patch.object(verify_mod, "get_settings", return_value=_sandbox_settings()),
        patch.object(verify_mod, "VERIFY_DB_PATH", db_path),
        patch.object(verify_mod, "DelliveryTMSClient", side_effect=client_factory),
        patch("builtins.input", return_value="yes"),
    ):
        rc = asyncio.run(verify_mod._run_verification(_args(execute=True)))
    assert rc == 0
    assert posts == []

    # C: --execute approves review gate + ONLY step 1 (AWB2 aborted due to failed baseline GET)
    answers = iter(["YES", "YES", "no", "yes", "skip"])
    with (
        patch.object(verify_mod, "get_settings", return_value=_sandbox_settings()),
        patch.object(verify_mod, "VERIFY_DB_PATH", db_path),
        patch.object(verify_mod, "DelliveryTMSClient", side_effect=client_factory),
        patch("builtins.input", side_effect=lambda _: next(answers)),
    ):
        rc = asyncio.run(verify_mod._run_verification(_args(execute=True)))
    assert rc == 0
    assert posts == ["/v1/shipments/AWB1/reattempt"]


# 5. Uncertain POST outcome: GET verification runs, NO new idempotency key retry, disagreement warned
def test_uncertain_timeout_verifies_via_get_and_warns_disagreement(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    db_path = tmp_path / "uncertain_ops.db"
    post_keys: list[str | None] = []
    awb1_reads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal awb1_reads
        if request.method == "POST":
            post_keys.append(request.headers.get("Idempotency-Key"))
            raise httpx.ReadTimeout("simulated timeout", request=request)
        if request.url.path == "/v1/shipments/AWB1":
            awb1_reads += 1
            # Simulate upstream actually having committed despite client timeout!
            return httpx.Response(200, json=_shipment_json("AWB1", timeline_len=2 if awb1_reads > 1 else 1))
        if request.url.path.startswith("/v1/shipments/"):
            awb = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=_shipment_json(awb))
        if request.url.path == "/v1/pincodes/560038":
            return httpx.Response(200, json={"pincode": "560038", "valid": True, "serviceable": True})
        if request.url.path == "/v1/ndr":
            return httpx.Response(200, json={"data": []})
        raise AssertionError(f"Unexpected {request.method} {request.url.path}")

    def client_factory(settings):
        return DelliveryTMSClient(
            settings=settings,
            transport=httpx.MockTransport(handler),
            rate_limiter=SlidingWindowRateLimiter(100, 60),
            max_retries=0,
        )

    # Approve review gate + step 1 only, skip remaining steps
    answers = iter(["YES", "YES", "no", "no", "no", "no"])
    with (
        patch.object(verify_mod, "get_settings", return_value=_sandbox_settings()),
        patch.object(verify_mod, "VERIFY_DB_PATH", db_path),
        patch.object(verify_mod, "DelliveryTMSClient", side_effect=client_factory),
        patch("builtins.input", side_effect=lambda _: next(answers)),
    ):
        rc = asyncio.run(verify_mod._run_verification(_args(execute=True)))

    assert rc == 0
    assert len(post_keys) == 1  # Never retried with a new idempotency key
    assert awb1_reads == 2  # Baseline GET + post-timeout verification GET

    out = capsys.readouterr().out
    assert "[UNCERTAIN]" in out
    assert "error_category=TMS_TIMEOUT" in out
    assert "[WARNING] DISAGREEMENT:" in out
    assert "pending" in out
    assert "9876543210" not in out
    assert SECRET_KEY not in out


# 6. Disagreement detector catches succeeded-without-change
def test_detect_state_disagreements_succeeded_without_change():
    before = {"status": "NDR", "payment_mode": "COD", "opted_out": False, "timeline_count": 1, "address.pincode": "400013"}
    after = dict(before)
    warnings = verify_mod.detect_state_disagreements(
        "optout", before, after, post_succeeded=True, db_status="succeeded"
    )
    assert any("did not confirm" in w for w in warnings)


# 7. COD-to-prepaid intermediate state PREPAID_PENDING is accepted as success
@pytest.mark.parametrize(
    ("after_mode", "db_status", "post_ok", "expect_warning"),
    [
        ("PREPAID_PENDING", "succeeded", True, False),
        ("prepaid_pending", "succeeded", True, False),
        ("PREPAID", "succeeded", True, False),
        ("COD", "succeeded", True, True),
        ("PREPAID_PENDING", "pending", False, True),
    ],
)
def test_detect_state_disagreements_prepaid_pending(
    after_mode: str,
    db_status: str,
    post_ok: bool,
    expect_warning: bool,
):
    before = {
        "status": "NDR",
        "payment_mode": "COD",
        "opted_out": False,
        "next_attempt": None,
        "address.city": "Mumbai",
        "address.pincode": "400013",
        "timeline_count": 1,
    }
    after = dict(before)
    after["payment_mode"] = after_mode
    after["timeline_count"] = 2 if after_mode != "COD" else 1

    warnings = verify_mod.detect_state_disagreements(
        "prepaid", before, after, post_succeeded=post_ok, db_status=db_status
    )
    assert bool(warnings) is expect_warning
