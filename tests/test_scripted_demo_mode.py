"""
Regression tests verifying:
1. Real Gemini/OpenAI-compatible provider initializes cleanly from Settings.
2. ScriptedDemoLLMProvider and LLM_PROVIDER=scripted_demo are removed.
3. Missing/invalid Gemini configuration raises LLMConfigurationError.
4. Existing MockLLMProvider remains unchanged for unit tests.
5. Mock TMS (DemoMockTMSTransport) works independently of the LLM provider,
   supports next_page pagination, Ops NDRs, Ops metrics, and shipment detail.
6. Explicit confirmation precedes TMS write-back; human takeover pauses AI;
   STOP opt-out works; zero external TMS HTTP requests occur.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
import importlib
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.core.config import Settings
from app.integrations.demo_mock_tms import (
    DEMO_MOCK_API_KEY,
    DEMO_MOCK_BASE_URL,
    DemoMockTMSTransport,
)
from app.integrations.idempotency_store import SQLiteIdempotencyStore
from app.integrations.tms_client import DelliveryTMSClient
from app.main import app
from app.models.agent import AgentLLMOutput, DetectedIntent
from app.services.agent_tools import AgentToolExecutor
from app.services.conversation_service import ConversationService, get_conversation_service
from app.services.conversation_store import SQLiteConversationStore
from app.services.llm_exceptions import LLMConfigurationError
from app.services.llm_provider import (
    MockLLMProvider,
    OpenAICompatibleLLMProvider,
    build_llm_provider,
)
from app.services.ndr_workflow import NDRWorkflowService, get_ndr_workflow_service
from app.services.ops_service import (
    OpsControlService,
    OpsMetricsSnapshotStore,
    OpsService,
    OpsTTLCache,
    get_ops_control_service,
    get_ops_conversations_service,
    get_ops_metrics_service,
    get_ops_service,
)
from app.services.tms_service import TMSService


def _today_non_sunday() -> date:
    today = date.today()
    if (today + timedelta(days=1)).weekday() == 6:
        return today - timedelta(days=1)
    return today


def test_settings_demo_mock_tms_defaults_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEMO_MOCK_TMS", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    cfg = Settings()
    assert cfg.demo_mock_tms is False
    assert cfg.llm_provider == ""


def test_gemini_openai_provider_initializes_and_scripted_demo_removed() -> None:
    # 1. Real Gemini/OpenAI-compatible provider initializes cleanly.
    gemini_cfg = Settings(
        llm_provider="openai",
        llm_api_key="test-placeholder-key-not-real",
        llm_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        llm_model="gemini-2.5-flash-lite",
        llm_timeout_seconds=12.0,
        llm_max_attempts=3,
    )
    provider = build_llm_provider(gemini_cfg)
    assert isinstance(provider, OpenAICompatibleLLMProvider)

    # 2. ScriptedDemoLLMProvider module and provider option are completely removed.
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("app.services.demo_llm_provider")
    with pytest.raises(LLMConfigurationError):
        build_llm_provider(Settings(llm_provider="scripted_demo"))

    # 3. Missing / unsupported provider or missing API key fails clearly.
    with pytest.raises(LLMConfigurationError):
        build_llm_provider(Settings(llm_provider=""))
    with pytest.raises(LLMConfigurationError):
        build_llm_provider(Settings(llm_provider="openai", llm_api_key=""))

    # 4. Existing MockLLMProvider remains available for unit tests.
    assert isinstance(build_llm_provider(Settings(llm_provider="mock")), MockLLMProvider)


def test_existing_mock_llm_provider_unchanged() -> None:
    provider = MockLLMProvider()
    raw = asyncio.run(
        provider.analyze_turn(
            "sys",
            {"latest_customer_message": "I was not at home today. Please deliver tomorrow.", "known_language": "en"},
        )
    )
    parsed = AgentLLMOutput.model_validate(json.loads(raw))
    assert parsed.detected_intent == DetectedIntent.UNCLEAR
    assert parsed.confidence == 0.4


def test_mock_tms_independent_workflow_pagination_and_metrics(tmp_path: Path) -> None:
    transport = DemoMockTMSTransport()
    conv_store = SQLiteConversationStore(tmp_path / "conversations.db")
    idem_store = SQLiteIdempotencyStore(tmp_path / "tms_operations.db")
    conv_service = ConversationService(conv_store)
    tms_client = DelliveryTMSClient(
        base_url=DEMO_MOCK_BASE_URL,
        api_key=DEMO_MOCK_API_KEY,
        timeout=5.0,
        max_retries=1,
        transport=transport,
    )
    tms_service = TMSService(
        client=tms_client,
        idempotency_store=idem_store,
        operation_timeout_seconds=10.0,
    )
    snapshot_store = OpsMetricsSnapshotStore(ttl_seconds=180.0)

    llm_queue: list[dict] = []

    def _responder(_sys: str, _ctx: dict) -> dict:
        assert llm_queue, "Unexpected extra LLM call"
        return llm_queue.pop(0)

    mock_llm = MockLLMProvider(responder=_responder)
    workflow = NDRWorkflowService(
        conversation_service=conv_service,
        llm_provider=mock_llm,
        tool_executor=AgentToolExecutor(tms_service),
        confidence_threshold=0.6,
        today_provider=_today_non_sunday,
    )

    async def _bg_fetch() -> list[dict]:
        return await tms_service.get_all_ndrs()

    ops_service = OpsService(
        tms_service=tms_service,
        conversation_store=conv_store,
        idempotency_store=idem_store,
        cache=OpsTTLCache(ttl_seconds=20.0),
        tenant_id="mock-tms-test",
        snapshot_store=snapshot_store,
        background_refresh_factory=_bg_fetch,
    )
    ops_control = OpsControlService(conversation_store=conv_store)

    # Multi-page pagination check via real DelliveryTMSClient parser.
    pages = asyncio.run(tms_client.get_all_ndrs(per_page=1))
    assert len(pages) == 2
    assert pages[0]["next_page"] == 2
    assert pages[1]["next_page"] is None
    assert [p["data"][0]["awb"] for p in pages] == ["DLVDEMO001", "DLVDEMO002"]

    all_pages = asyncio.run(tms_service.get_all_ndrs())
    snapshot_store.complete_refresh("mock-tms-test", all_pages[0]["data"])

    from app.core.auth import (
        AuthenticatedOperator,
        require_conversation_access,
        require_customer_or_operator,
        require_ops_operator,
    )

    test_op = AuthenticatedOperator(operator_id="test-op", role="operator", enforced=False)
    saved = dict(app.dependency_overrides)
    app.dependency_overrides[get_conversation_service] = lambda: conv_service
    app.dependency_overrides[get_ndr_workflow_service] = lambda: workflow
    app.dependency_overrides[get_ops_service] = lambda: ops_service
    app.dependency_overrides[get_ops_metrics_service] = lambda: ops_service
    app.dependency_overrides[get_ops_conversations_service] = lambda: ops_service
    app.dependency_overrides[get_ops_control_service] = lambda: ops_control
    app.dependency_overrides[require_conversation_access] = lambda: test_op
    app.dependency_overrides[require_customer_or_operator] = lambda: test_op
    app.dependency_overrides[require_ops_operator] = lambda: test_op

    try:
        with TestClient(app) as client:
            # Demo status reports safe booleans without scripted_demo_llm.
            st = client.get("/api/v1/ops/demo-status")
            assert st.status_code == 200
            assert set(st.json().keys()) == {"llm_configured", "mock_tms"}

            # Ops NDRs & metrics load from mock TMS.
            ndrs_resp = client.get("/api/v1/ops/ndrs")
            assert ndrs_resp.status_code == 200
            ndrs_body = ndrs_resp.json()
            assert ndrs_body["data_available"] is True
            assert ndrs_body["refresh_failed"] is False
            assert ndrs_body["total_matching"] == 2

            metrics_resp = client.get("/api/v1/ops/metrics")
            assert metrics_resp.status_code == 200
            metrics_body = metrics_resp.json()
            assert metrics_body["metrics_available"] is True
            assert metrics_body["refresh_failed"] is False
            assert metrics_body["total_ndrs"] == 2

            # Shipment detail works and carries MOCK TMS label.
            ship_resp = client.get("/api/v1/ops/shipments/DLVDEMO001")
            assert ship_resp.status_code == 200
            assert any("MOCK TMS" in str(ev.get("note", "")) for ev in ship_resp.json()["tms_timeline"])

            # Customer confirmation required before mock TMS write-back.
            client.post(
                "/api/v1/conversations",
                json={
                    "conversation_id": "conv-mock-tms-1",
                    "awb": "DLVDEMO001",
                    "ndr_reason": "CUSTOMER_NOT_REACHABLE",
                    "customer_language": "en",
                },
            )
            llm_queue.append(
                {
                    "detected_intent": "FUTURE_DELIVERY_REQUESTED",
                    "detected_language": "en",
                    "confidence": 0.95,
                    "extracted_information": {"day_offset": 1, "slot": "afternoon"},
                    "missing_information": [],
                    "suggested_next_step": "confirm_reattempt",
                    "customer_reply": "Please confirm delivery tomorrow afternoon.",
                }
            )
            awaiting = client.post(
                "/api/v1/conversations/conv-mock-tms-1/messages",
                json={"text": "Tomorrow afternoon please", "client_message_id": "m-1"},
            )
            assert awaiting.status_code == 200
            assert awaiting.json()["workflow_stage"] == "awaiting_confirmation"
            assert [r for r in transport.recorded_requests if r["method"] == "POST"] == []

            confirmed = client.post(
                "/api/v1/conversations/conv-mock-tms-1/messages",
                json={"text": "Yes, correct.", "client_message_id": "m-2"},
            )
            assert confirmed.status_code == 200
            assert confirmed.json()["conversation_status"] == "resolved"
            reattempt_posts = [
                r for r in transport.recorded_requests if r["method"] == "POST" and r["path"].endswith("/reattempt")
            ]
            assert len(reattempt_posts) == 1
            assert reattempt_posts[0]["mocked"] is True

            # Human takeover pauses AI; STOP opt-out still executes on mock TMS.
            client.post(
                "/api/v1/conversations",
                json={
                    "conversation_id": "conv-mock-tms-2",
                    "awb": "DLVDEMO002",
                    "ndr_reason": "CUSTOMER_NOT_REACHABLE",
                    "customer_language": "en",
                },
            )
            assert (
                client.post(
                    "/api/v1/ops/conversations/conv-mock-tms-2/takeover",
                    json={"operator_id": "ops-1", "reason": "Manual review"},
                ).status_code
                == 200
            )
            llm_calls_before = len(mock_llm.calls)
            paused = client.post(
                "/api/v1/conversations/conv-mock-tms-2/messages",
                json={"text": "Deliver tomorrow"},
            )
            assert paused.status_code == 200
            assert paused.json()["workflow_stage"] == "human_takeover"
            assert len(mock_llm.calls) == llm_calls_before

            stop_resp = client.post(
                "/api/v1/conversations/conv-mock-tms-2/messages",
                json={"text": "STOP"},
            )
            assert stop_resp.status_code == 200
            assert stop_resp.json()["conversation_status"] == "closed"
            assert (
                len([r for r in transport.recorded_requests if r["method"] == "POST" and r["path"].endswith("/opt-out")])
                == 1
            )

            # Every request stayed strictly on the in-process mock transport.
            assert all(req["mocked"] is True for req in transport.recorded_requests)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)
        asyncio.run(tms_client.aclose())
