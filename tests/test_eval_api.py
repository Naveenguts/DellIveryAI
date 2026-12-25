"""
Mocked tests for Step 4: Official Challenge Evaluation API (`/api/eval/*`)
and the `scripts/run_eval.py` harness.

All TMS HTTP calls and LLM responses are mocked. Zero live TMS writes are sent.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from app.core.config import Settings
from app.integrations.idempotency_store import SQLiteIdempotencyStore
from app.integrations.tms_client import DelliveryTMSClient
from app.integrations.tms_exceptions import (
    TMSAuthenticationError,
    TMSClientError,
    TMSTimeoutError,
)
from app.main import create_app
from app.routers.eval import get_eval_service
from app.services.conversation_service import ConversationService
from app.services.conversation_store import SQLiteConversationStore
from app.services.eval_service import EvalService
from app.services.eval_session_store import EvalSessionKeyStore
from app.services.llm_exceptions import LLMTimeoutError
from app.services.llm_provider import MockLLMProvider
from app.services.tms_service import TMSService
from scripts.run_eval import evaluate_dataset


def _next_valid_non_sunday_ist() -> str:
    # Deterministic weekday in the near future matching the mocked today_provider.
    return (date.today() + timedelta(days=1)).isoformat()


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        tms_base_url="https://tms.mock.local",
        tms_api_key="GLOBAL_ENV_KEY_MUST_NOT_BE_USED",
        tms_timeout=5.0,
        tms_max_retries=0,
        tms_operation_timeout_seconds=10.0,
        tms_operation_lease_seconds=30.0,
        idempotency_db_path=tmp_path / "eval_ops.db",
        conversations_db_path=tmp_path / "eval_convs.db",
        llm_api_key="MOCK_LLM_SECRET",
    )


def _sample_shipment(
    awb: str = "DLV14F0100000",
    *,
    status: str = "NDR",
    opted_out: bool = False,
) -> dict[str, Any]:
    return {
        "awb": awb,
        "status": status,
        "opted_out": opted_out,
        "payment_mode": "COD",
        "brand": "DemoBrand",
        "address": {"line1": "99 SECRET STREET", "city": "Mumbai", "pincode": "400013"},
        "timeline": [],
    }


def _sample_ndr_payload(
    awb: str = "DLV14F0100000",
    *,
    reason_code: str = "CUSTOMER_NOT_REACHABLE",
    language: str | None = "en",
) -> dict[str, Any]:
    return {
        "data": [
            {
                "ndr_id": "NDR-001",
                "awb": awb,
                "reason_code": reason_code,
                "customer": {
                    "name": "SECRET CUSTOMER NAME",
                    "phone": "9876543210",
                    "preferred_language": language,
                },
                "address": {"line1": "99 SECRET STREET", "pincode": "400013"},
            }
        ],
        "page": 1,
        "per_page": 50,
        "total": 1,
        "next_page": None,
    }


class _FakeEnv:
    def __init__(
        self,
        tmp_path: Path,
        *,
        llm_responder: Any = None,
        tms_handler: Any = None,
    ) -> None:
        self.tmp_path = tmp_path
        self.settings = _make_settings(tmp_path)
        self.conv_store = SQLiteConversationStore(self.settings.conversations_db_path)
        self.conv_service = ConversationService(self.conv_store)
        self.ops_store = SQLiteIdempotencyStore(
            self.settings.idempotency_db_path,
            lease_seconds=self.settings.tms_operation_lease_seconds,
        )
        self.session_keys = EvalSessionKeyStore()
        self.llm_provider = MockLLMProvider(responder=llm_responder)
        self.captured_auth_headers: list[tuple[str, str, str]] = []
        self.tms_handler = tms_handler
        self.write_count = 0

        def _client_factory(cfg: Settings, api_key: str) -> DelliveryTMSClient:
            def _dispatch(request: httpx.Request) -> httpx.Response:
                self.captured_auth_headers.append(
                    (request.method, request.url.path, request.headers.get("Authorization", ""))
                )
                if request.method == "POST":
                    self.write_count += 1
                if self.tms_handler is not None:
                    return self.tms_handler(request)
                if request.method == "GET" and request.url.path.startswith("/v1/shipments/"):
                    awb = request.url.path.rsplit("/", 1)[-1]
                    return httpx.Response(200, json=_sample_shipment(awb))
                if request.method == "GET" and request.url.path == "/v1/ndr":
                    awb = request.url.params.get("awb", "DLV14F0100000")
                    return httpx.Response(200, json=_sample_ndr_payload(awb))
                if request.method == "POST" and request.url.path.endswith("/reattempt"):
                    return httpx.Response(200, json={"status": "REATTEMPT_SCHEDULED"})
                if request.method == "POST" and request.url.path.endswith("/opt-out"):
                    return httpx.Response(200, json={"status": "OPTED_OUT", "opted_out": True})
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not found"}})

            return DelliveryTMSClient(
                settings=cfg,
                api_key=api_key,
                transport=httpx.MockTransport(_dispatch),
            )

        def _service_factory(client: DelliveryTMSClient) -> TMSService:
            return TMSService(
                client,
                idempotency_store=self.ops_store,
                operation_timeout_seconds=self.settings.tms_operation_timeout_seconds,
            )

        self.eval_service = EvalService(
            conversation_service=self.conv_service,
            session_keys=self.session_keys,
            settings=self.settings,
            llm_provider_factory=lambda _cfg: self.llm_provider,
            tms_client_factory=_client_factory,
            tms_service_factory=_service_factory,
        )

        self.app = create_app()
        self.app.dependency_overrides[get_eval_service] = lambda: self.eval_service
        self.client = TestClient(self.app)


def test_start_conversation_exact_schema_and_no_pii_or_key_leak(tmp_path: Path, caplog):
    secret_key = "SESSION_KEY_SUPER_SECRET_123"
    env = _FakeEnv(tmp_path)

    with caplog.at_level("DEBUG"):
        resp = env.client.post(
            "/api/eval/conversations",
            json={"awb": "DLV14F0100000", "tms_api_key": secret_key},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {"conversation_id", "messages"}
    assert isinstance(body["conversation_id"], str) and body["conversation_id"]
    assert isinstance(body["messages"], list) and len(body["messages"]) == 1
    assert set(body["messages"][0].keys()) == {"text"}

    serialized = json.dumps(body)
    assert secret_key not in serialized
    assert "9876543210" not in serialized
    assert "SECRET CUSTOMER NAME" not in serialized
    assert "99 SECRET STREET" not in serialized
    assert secret_key not in caplog.text

    # Raw key must never be persisted to either SQLite database file.
    assert secret_key.encode("utf-8") not in env.settings.conversations_db_path.read_bytes()
    if env.settings.idempotency_db_path.exists():
        assert secret_key.encode("utf-8") not in env.settings.idempotency_db_path.read_bytes()

    # Request used the supplied key (NOT the global env key).
    assert all(auth == f"Bearer {secret_key}" for _, _, auth in env.captured_auth_headers)
    assert len(env.captured_auth_headers) == 2


def test_invalid_awb_and_missing_shipment(tmp_path: Path):
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/shipments/MISSING999":
            return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "Shipment not found"}})
        return httpx.Response(200, json=_sample_shipment())

    env = _FakeEnv(tmp_path, tms_handler=_handler)

    bad_awb = env.client.post(
        "/api/eval/conversations",
        json={"awb": "bad awb!", "tms_api_key": "valid-key"},
    )
    assert bad_awb.status_code == 422

    missing = env.client.post(
        "/api/eval/conversations",
        json={"awb": "MISSING999", "tms_api_key": "valid-key"},
    )
    assert missing.status_code == 404


def test_invalid_tms_key_rejected(tmp_path: Path):
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": {"code": "UNAUTHORIZED", "message": "Missing or invalid API key"}},
        )

    env = _FakeEnv(tmp_path, tms_handler=_handler)
    resp = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV14F0100000", "tms_api_key": "bad-key-xyz"},
    )
    assert resp.status_code == 401
    assert "bad-key-xyz" not in resp.text


def test_opted_out_shipment_rejected_on_start(tmp_path: Path):
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/shipments/"):
            return httpx.Response(200, json=_sample_shipment(opted_out=True))
        return httpx.Response(200, json=_sample_ndr_payload())

    env = _FakeEnv(tmp_path, tms_handler=_handler)
    resp = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV14F0100000", "tms_api_key": "key-optout"},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "SHIPMENT_OPTED_OUT"


def test_multiturn_confirmation_and_tms_write_back_exact_schema(tmp_path: Path):
    target_date = _next_valid_non_sunday_ist()
    if date.fromisoformat(target_date).weekday() == 6:
        target_date = (date.fromisoformat(target_date) + timedelta(days=1)).isoformat()

    def _llm(_sys: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "detected_intent": "FUTURE_DELIVERY_REQUESTED",
            "detected_language": "en",
            "confidence": 0.95,
            "extracted_information": {"date": target_date, "slot": "evening"},
            "missing_information": [],
            "suggested_next_step": "confirm_reattempt",
            "customer_reply": "Please confirm reattempt.",
        }

    env = _FakeEnv(tmp_path, llm_responder=_llm)
    start = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV14F0100000", "tms_api_key": "key-turn-1"},
    )
    assert start.status_code == 200
    conv_id = start.json()["conversation_id"]

    t1 = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": f"Please deliver on {target_date} evening"},
    )
    assert t1.status_code == 200
    assert set(t1.json().keys()) == {"messages"}
    assert len(t1.json()["messages"]) == 1
    assert "confirm" in t1.json()["messages"][0]["text"].lower()
    assert env.write_count == 0

    t2 = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Yes, correct"},
    )
    assert t2.status_code == 200
    assert set(t2.json().keys()) == {"messages"}
    assert "confirmed" in t2.json()["messages"][0]["text"].lower()
    assert env.write_count == 1
    assert any(
        method == "POST" and path == "/v1/shipments/DLV14F0100000/reattempt" and auth == "Bearer key-turn-1"
        for method, path, auth in env.captured_auth_headers
    )


def test_uncertain_tms_write_blocks_duplicate_request(tmp_path: Path):
    target_date = _next_valid_non_sunday_ist()
    if date.fromisoformat(target_date).weekday() == 6:
        target_date = (date.fromisoformat(target_date) + timedelta(days=1)).isoformat()

    def _llm(_sys: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "detected_intent": "FUTURE_DELIVERY_REQUESTED",
            "detected_language": "en",
            "confidence": 0.95,
            "extracted_information": {"date": target_date, "slot": "morning"},
            "missing_information": [],
            "suggested_next_step": "confirm_reattempt",
            "customer_reply": "Please confirm reattempt.",
        }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.startswith("/v1/shipments/"):
            return httpx.Response(200, json=_sample_shipment())
        if request.method == "GET" and request.url.path == "/v1/ndr":
            return httpx.Response(200, json=_sample_ndr_payload())
        if request.method == "POST" and request.url.path.endswith("/reattempt"):
            raise httpx.ReadTimeout("simulated timeout", request=request)
        return httpx.Response(404)

    env = _FakeEnv(tmp_path, llm_responder=_llm, tms_handler=_handler)
    conv_id = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV14F0100000", "tms_api_key": "key-timeout"},
    ).json()["conversation_id"]

    env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Morning please"},
    )
    first_confirm = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Yes, correct"},
    )
    assert first_confirm.status_code == 200
    assert "duplicate" in first_confirm.json()["messages"][0]["text"].lower()
    assert env.write_count == 1

    # Retrying must NOT trigger a second POST.
    dup = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Yes, correct"},
    )
    assert dup.status_code == 200
    assert "pending verification" in dup.json()["messages"][0]["text"].lower()
    assert env.write_count == 1


def test_opt_out_stops_further_messages(tmp_path: Path):
    env = _FakeEnv(tmp_path)
    conv_id = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV14F0100000", "tms_api_key": "key-stop"},
    ).json()["conversation_id"]

    stop_resp = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "STOP"},
    )
    assert stop_resp.status_code == 200
    assert "opted out" in stop_resp.json()["messages"][0]["text"].lower()
    assert env.write_count == 1

    # Subsequent message does not invoke LLM or trigger another TMS write.
    after = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Please deliver tomorrow"},
    )
    assert after.status_code == 200
    assert "already opted out" in after.json()["messages"][0]["text"].lower()
    assert env.write_count == 1
    assert len(env.llm_provider.calls) == 0


def test_llm_error_handled_cleanly(tmp_path: Path):
    def _failing_llm(_sys: str, _ctx: dict[str, Any]) -> str:
        raise LLMTimeoutError("LLM timed out")

    env = _FakeEnv(tmp_path, llm_responder=_failing_llm)
    conv_id = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV14F0100000", "tms_api_key": "key-llm-err"},
    ).json()["conversation_id"]

    resp = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Deliver tomorrow"},
    )
    assert resp.status_code == 504
    assert resp.json()["error"]["code"] == "LLM_TIMEOUT"
    assert env.write_count == 0


def test_api_key_isolation_between_sessions_and_no_global_fallback(tmp_path: Path):
    env = _FakeEnv(tmp_path)

    start_a = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV_SESSION_A", "tms_api_key": "TENANT_KEY_ALPHA"},
    )
    start_b = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV_SESSION_B", "tms_api_key": "TENANT_KEY_BETA"},
    )
    conv_a = start_a.json()["conversation_id"]
    conv_b = start_b.json()["conversation_id"]

    # Send STOP to A then B — each must authenticate strictly with its own key.
    env.captured_auth_headers.clear()
    env.client.post(f"/api/eval/conversations/{conv_a}/messages", json={"text": "STOP"})
    env.client.post(f"/api/eval/conversations/{conv_b}/messages", json={"text": "STOP"})

    assert env.captured_auth_headers == [
        ("POST", "/v1/shipments/DLV_SESSION_A/opt-out", "Bearer TENANT_KEY_ALPHA"),
        ("POST", "/v1/shipments/DLV_SESSION_B/opt-out", "Bearer TENANT_KEY_BETA"),
    ]
    assert all("GLOBAL_ENV_KEY" not in auth for _, _, auth in env.captured_auth_headers)

    # Simulate process restart (in-memory key store cleared): must fail 401, never use global key.
    env.session_keys.clear()
    after_restart = env.client.post(
        f"/api/eval/conversations/{conv_a}/messages",
        json={"text": "STOP"},
    )
    assert after_restart.status_code == 401
    assert after_restart.json()["error"]["code"] == "TMS_AUTH_ERROR"


def test_session_key_redacted_before_reaching_llm(tmp_path: Path):
    secret_key = "SUPER_PRIVATE_EVAL_KEY_99"
    env = _FakeEnv(tmp_path)
    conv_id = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV14F0100000", "tms_api_key": secret_key},
    ).json()["conversation_id"]

    env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": f"Here is {secret_key} deliver tomorrow"},
    )
    assert len(env.llm_provider.calls) == 1
    _, sent_context = env.llm_provider.calls[0]
    assert secret_key not in json.dumps(sent_context)


def test_eval_runner_metrics_and_must_reject_pincode():
    sample_records = [
        {
            "conversation_id": "T1",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "language": "en",
            "customer_turns": ["STOP"],
            "gold": {"action": "opt_out"},
        },
        {
            "conversation_id": "T2",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "language": "hi",
            "customer_turns": [],
            "gold": {"action": "no_reply"},
        },
        {
            "conversation_id": "T3",
            "reason_code": "ADDRESS_ISSUE",
            "language": "en",
            "customer_turns": ["Flat 1, near park, pincode 41102", "Yes, correct"],
            "gold": {"action": "address_update", "must_reject_pincode": "41102"},
        },
    ]

    report = asyncio.run(
        evaluate_dataset(
            sample_records,
            provider=MockLLMProvider(),
            provider_label="MOCK_UNIT",
        )
    )
    assert report["total_conversations"] == 3
    assert report["no_reply_conversations"] == 1
    assert report["no_reply_no_write_passed"] == 1
    # T1 (STOP) succeeds deterministically; T2 (no_reply) is correctly withheld & excluded from outcome_evaluated;
    # T3 (address_update) misses the expected write under MockLLMProvider (NOT an unauthorized execution!).
    assert report["outcome_evaluated"] == 2
    assert report["outcome_correct"] == 1
    assert report["expected_actions_completed"] == 1
    assert report["expected_actions_missed"] == 1
    assert report["unauthorized_tool_executions"] == 0
    assert report["correctly_withheld_actions"] == 1
    assert report["by_reason_code"]["CUSTOMER_NOT_REACHABLE"]["outcome_correct"] == 1
    assert report["by_reason_code"]["CUSTOMER_NOT_REACHABLE"]["correctly_withheld_actions"] == 1
    assert report["by_language"]["en"]["total"] == 2


def _make_address_tms_handler(
    *,
    shipment_address: dict[str, Any] | None,
    captured_address_posts: list[dict[str, Any]],
    pincode_response: dict[str, Any] | None = None,
):
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.startswith("/v1/shipments/"):
            awb = request.url.path.rsplit("/", 1)[-1]
            ship = _sample_shipment(awb)
            if shipment_address is None:
                ship.pop("address", None)
            else:
                ship["address"] = shipment_address
            return httpx.Response(200, json=ship)
        if request.method == "GET" and request.url.path == "/v1/ndr":
            awb = request.url.params.get("awb", "DLV14F0100000")
            return httpx.Response(200, json=_sample_ndr_payload(awb, reason_code="ADDRESS_ISSUE"))
        if request.method == "GET" and request.url.path.startswith("/v1/pincodes/"):
            pin = request.url.path.rsplit("/", 1)[-1]
            body = pincode_response or {"pincode": pin, "valid": True, "serviceable": True}
            return httpx.Response(200, json=body)
        if request.method == "POST" and request.url.path.endswith("/address"):
            captured_address_posts.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"status": "ADDRESS_UPDATED"})
        return httpx.Response(404)

    return _handler


def test_eval_shipment_city_fallback_and_no_pii_in_llm_context(tmp_path: Path):
    posted: list[dict[str, Any]] = []

    def _llm(_sys: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "detected_intent": "ADDRESS_ISSUE",
            "detected_language": "en",
            "confidence": 0.96,
            "extracted_information": {
                "line1": "Flat 302, Shanti Apartments",
                "landmark": "SBI ATM",
                "pincode": "560038",
            },
            "missing_information": [],
            "suggested_next_step": "confirm_address",
            "customer_reply": "Confirm address.",
        }

    env = _FakeEnv(
        tmp_path,
        llm_responder=_llm,
        tms_handler=_make_address_tms_handler(
            shipment_address={"line1": "99 SECRET STREET", "city": "Bengaluru", "pincode": "560001"},
            captured_address_posts=posted,
        ),
    )
    conv_id = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV_CITY_FB", "tms_api_key": "KEY_CITY_FB"},
    ).json()["conversation_id"]

    t1 = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Flat 302, Shanti Apartments, near SBI ATM, 560038"},
    )
    assert t1.status_code == 200
    assert "Bengaluru" in t1.json()["messages"][0]["text"]
    assert posted == []

    # Verify NO shipment PII or secrets reached the LLM context.
    _, sent_ctx = env.llm_provider.calls[0]
    serialized_ctx = json.dumps(sent_ctx)
    for forbidden in ("99 SECRET STREET", "SECRET CUSTOMER NAME", "9876543210", "KEY_CITY_FB", "DLV_CITY_FB"):
        assert forbidden not in serialized_ctx

    t2 = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Yes, correct"},
    )
    assert t2.status_code == 200
    assert posted == [
        {
            "line1": "Flat 302, Shanti Apartments",
            "landmark": "SBI ATM",
            "city": "Bengaluru",
            "pincode": "560038",
        }
    ]


def test_eval_customer_explicit_city_overrides_shipment_city(tmp_path: Path):
    posted: list[dict[str, Any]] = []

    def _llm(_sys: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "detected_intent": "ADDRESS_ISSUE",
            "detected_language": "en",
            "confidence": 0.96,
            "extracted_information": {
                "line1": "House 12, MG Road",
                "landmark": "Metro Gate",
                "city": "Pune",
                "pincode": "411001",
            },
            "missing_information": [],
            "suggested_next_step": "confirm_address",
            "customer_reply": "Confirm address.",
        }

    env = _FakeEnv(
        tmp_path,
        llm_responder=_llm,
        tms_handler=_make_address_tms_handler(
            shipment_address={"line1": "OLD ST", "city": "Mumbai", "pincode": "400013"},
            captured_address_posts=posted,
        ),
    )
    conv_id = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV_CITY_OVR", "tms_api_key": "KEY_CITY_OVR"},
    ).json()["conversation_id"]

    env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Deliver to House 12, MG Road, Metro Gate, Pune, 411001"},
    )
    env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Yes, correct"},
    )
    assert posted == [
        {
            "line1": "House 12, MG Road",
            "landmark": "Metro Gate",
            "city": "Pune",
            "pincode": "411001",
        }
    ]


def test_eval_shipment_city_preserved_across_rejection_and_recollection(tmp_path: Path):
    posted: list[dict[str, Any]] = []
    call_count = 0

    def _llm(_sys: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return {
                "detected_intent": "ADDRESS_ISSUE",
                "detected_language": "en",
                "confidence": 0.96,
                "extracted_information": {
                    "line1": "Flat 101",
                    "landmark": "Old Park",
                    "pincode": "400013",
                },
                "missing_information": [],
                "suggested_next_step": "confirm_address",
                "customer_reply": "Confirm address.",
            }
        return {
            "detected_intent": "ADDRESS_ISSUE",
            "detected_language": "en",
            "confidence": 0.96,
            "extracted_information": {
                "line1": "Flat 202",
                "landmark": "New Temple",
                "pincode": "400021",
            },
            "missing_information": [],
            "suggested_next_step": "confirm_address",
            "customer_reply": "Confirm updated address.",
        }

    env = _FakeEnv(
        tmp_path,
        llm_responder=_llm,
        tms_handler=_make_address_tms_handler(
            shipment_address={"line1": "OLD ST", "city": "Mumbai", "pincode": "400013"},
            captured_address_posts=posted,
        ),
    )
    conv_id = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV_CITY_REJ", "tms_api_key": "KEY_CITY_REJ"},
    ).json()["conversation_id"]

    # First proposal uses fallback city "Mumbai"
    t1 = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Flat 101, near Old Park, 400013"},
    )
    assert "Mumbai" in t1.json()["messages"][0]["text"]

    # Customer rejects -> pending_slots cleared, zero writes
    t2 = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "No, cancel"},
    )
    assert "did not submit" in t2.json()["messages"][0]["text"].lower()
    assert posted == []

    # Recollection WITHOUT repeating city -> fallback city "Mumbai" MUST still be preserved!
    t3 = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Actually Flat 202, near New Temple, 400021"},
    )
    assert "Mumbai" in t3.json()["messages"][0]["text"]
    assert posted == []

    env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Yes, correct"},
    )
    assert posted == [
        {
            "line1": "Flat 202",
            "landmark": "New Temple",
            "city": "Mumbai",
            "pincode": "400021",
        }
    ]


def test_eval_missing_tms_city_is_never_invented(tmp_path: Path):
    posted: list[dict[str, Any]] = []

    def _llm(_sys: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "detected_intent": "ADDRESS_ISSUE",
            "detected_language": "en",
            "confidence": 0.96,
            "extracted_information": {
                "line1": "Flat 302",
                "landmark": "SBI ATM",
                "pincode": "560038",
            },
            "missing_information": ["city"],
            "suggested_next_step": "collect_city",
            "customer_reply": "Please share city.",
        }

    env = _FakeEnv(
        tmp_path,
        llm_responder=_llm,
        tms_handler=_make_address_tms_handler(
            shipment_address={"line1": "OLD ST", "pincode": "560001"},
            captured_address_posts=posted,
        ),
    )
    conv_id = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV_NO_CITY", "tms_api_key": "KEY_NO_CITY"},
    ).json()["conversation_id"]

    t1 = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Flat 302, near SBI ATM, 560038"},
    )
    assert t1.status_code == 200
    assert "city" in t1.json()["messages"][0]["text"].lower()
    assert posted == []


def test_eval_pincode_validation_still_required_with_city_fallback(tmp_path: Path):
    posted: list[dict[str, Any]] = []

    def _llm(_sys: str, _ctx: dict[str, Any]) -> dict[str, Any]:
        return {
            "detected_intent": "ADDRESS_ISSUE",
            "detected_language": "en",
            "confidence": 0.96,
            "extracted_information": {
                "line1": "Flat 302",
                "landmark": "SBI ATM",
                "pincode": "560099",
            },
            "missing_information": [],
            "suggested_next_step": "confirm_address",
            "customer_reply": "Confirm address.",
        }

    env = _FakeEnv(
        tmp_path,
        llm_responder=_llm,
        tms_handler=_make_address_tms_handler(
            shipment_address={"line1": "OLD ST", "city": "Bengaluru", "pincode": "560001"},
            captured_address_posts=posted,
            pincode_response={"pincode": "560099", "valid": True, "serviceable": False},
        ),
    )
    conv_id = env.client.post(
        "/api/eval/conversations",
        json={"awb": "DLV_PIN_BLOCK", "tms_api_key": "KEY_PIN_BLOCK"},
    ).json()["conversation_id"]

    t1 = env.client.post(
        f"/api/eval/conversations/{conv_id}/messages",
        json={"text": "Flat 302, near SBI ATM, 560099"},
    )
    assert t1.status_code == 200
    assert "not valid or serviceable" in t1.json()["messages"][0]["text"].lower()
    assert posted == []

