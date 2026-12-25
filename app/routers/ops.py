"""
FastAPI router for Phase 1 Operations Read APIs and KPIs (read-only, zero writes).

Routes (mounted under `/api/v1/ops`):
- GET /api/v1/ops/ndrs
- GET /api/v1/ops/shipments/{awb}
- GET /api/v1/ops/conversations
- GET /api/v1/ops/conversations/{conversation_id}/timeline
- GET /api/v1/ops/metrics
"""

from fastapi import APIRouter, Depends, Query

from app.core.auth import (
    AuthenticatedOperator,
    require_ops_operator,
    require_ops_viewer,
)
from app.core.config import get_settings
from app.models.conversation import ConversationStatus, CustomerLanguage
from app.models.ndr import NDRReasonCode
from app.models.ops import (
    OpsActionResponse,
    OpsConversationListResponse,
    OpsEscalateRequest,
    OpsMetricsResponse,
    OpsNDRListResponse,
    OpsOperatorReplyRequest,
    OpsOperatorReplyResponse,
    OpsReleaseRequest,
    OpsShipmentDetailResponse,
    OpsTakeoverRequest,
    OpsTimelineResponse,
)
from app.services.ops_service import (
    OpsControlService,
    OpsService,
    get_ops_control_service,
    get_ops_conversations_service,
    get_ops_metrics_service,
    get_ops_service,
)

router = APIRouter(prefix="/ops", tags=["Operations Dashboard"])


@router.get(
    "/ndrs",
    response_model=OpsNDRListResponse,
    summary="List live TMS NDR shipments joined with conversation state",
)
async def list_ops_ndrs(
    reason_code: str | None = Query(default=None, description="Filter by NDR reason code"),
    brand: str | None = Query(default=None, description="Filter by brand (case-insensitive)"),
    status: str | None = Query(default=None, description="Filter by shipment status (e.g., NDR, RESCHEDULED, RTO, PREPAID_PENDING, OPTED_OUT)"),
    conversation_status: ConversationStatus | None = Query(default=None, description="Filter by linked conversation status"),
    q: str | None = Query(default=None, min_length=1, description="Non-PII search (AWB, NDR ID, brand, reason, city, status)"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    refresh: bool = Query(default=False, description="Force a background refresh from live TMS"),
    _viewer: AuthenticatedOperator = Depends(require_ops_viewer),
    service: OpsService = Depends(get_ops_metrics_service),
) -> OpsNDRListResponse:
    return await service.list_ndrs(
        reason_code=reason_code,
        brand=brand,
        shipment_status=status,
        conversation_status=conversation_status,
        q=q,
        offset=offset,
        limit=limit,
        force_refresh=refresh,
    )


@router.get(
    "/shipments/{awb}",
    response_model=OpsShipmentDetailResponse,
    summary="Get sanitized live shipment details, chat summary, and TMS operations",
)
async def get_ops_shipment_detail(
    awb: str,
    _viewer: AuthenticatedOperator = Depends(require_ops_viewer),
    service: OpsService = Depends(get_ops_service),
) -> OpsShipmentDetailResponse:
    return await service.get_shipment_detail(awb)


@router.get(
    "/conversations",
    response_model=OpsConversationListResponse,
    summary="List PII-free persisted conversations with filters and pagination",
)
def list_ops_conversations(
    awb: str | None = Query(default=None),
    status: ConversationStatus | None = Query(default=None),
    reason_code: NDRReasonCode | None = Query(default=None),
    language: CustomerLanguage | None = Query(default=None),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    _viewer: AuthenticatedOperator = Depends(require_ops_viewer),
    service: OpsService = Depends(get_ops_conversations_service),
) -> OpsConversationListResponse:
    return service.list_conversations(
        awb=awb,
        conversation_status=status,
        reason_code=reason_code,
        customer_language=language,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/conversations/{conversation_id}/timeline",
    response_model=OpsTimelineResponse,
    summary="Get unified chronological timeline (TMS events, messages, operations)",
)
async def get_ops_conversation_timeline(
    conversation_id: str,
    _viewer: AuthenticatedOperator = Depends(require_ops_viewer),
    service: OpsService = Depends(get_ops_service),
) -> OpsTimelineResponse:
    return await service.get_conversation_timeline(conversation_id)


@router.get(
    "/metrics",
    response_model=OpsMetricsResponse,
    summary="Get live operational KPIs and breakdowns by reason and brand",
)
async def get_ops_metrics(
    refresh: bool = Query(default=False, description="Force a background refresh from live TMS"),
    _viewer: AuthenticatedOperator = Depends(require_ops_viewer),
    service: OpsService = Depends(get_ops_metrics_service),
) -> OpsMetricsResponse:
    return await service.get_metrics(force_refresh=refresh)


@router.post(
    "/conversations/{conversation_id}/escalate",
    response_model=OpsActionResponse,
    summary="Escalate a conversation for manual ops attention",
)
def escalate_ops_conversation(
    conversation_id: str,
    payload: OpsEscalateRequest,
    principal: AuthenticatedOperator = Depends(require_ops_operator),
    control: OpsControlService = Depends(get_ops_control_service),
) -> OpsActionResponse:
    effective_operator = principal.operator_id if principal.enforced else payload.operator_id
    return control.escalate(
        conversation_id,
        reason=payload.reason,
        operator_id=effective_operator,
    )


@router.post(
    "/conversations/{conversation_id}/takeover",
    response_model=OpsActionResponse,
    summary="Take over a conversation (pauses AI replies and automatic TMS writes)",
)
def takeover_ops_conversation(
    conversation_id: str,
    payload: OpsTakeoverRequest,
    principal: AuthenticatedOperator = Depends(require_ops_operator),
    control: OpsControlService = Depends(get_ops_control_service),
) -> OpsActionResponse:
    effective_operator = principal.operator_id if principal.enforced else payload.operator_id
    return control.takeover(
        conversation_id,
        operator_id=effective_operator,
        reason=payload.reason,
    )


@router.post(
    "/conversations/{conversation_id}/release",
    response_model=OpsActionResponse,
    summary="Release a conversation back to AI without executing pending writes",
)
def release_ops_conversation(
    conversation_id: str,
    payload: OpsReleaseRequest,
    principal: AuthenticatedOperator = Depends(require_ops_operator),
    control: OpsControlService = Depends(get_ops_control_service),
) -> OpsActionResponse:
    effective_operator = principal.operator_id if principal.enforced else payload.operator_id
    return control.release(
        conversation_id,
        operator_id=effective_operator,
        note=payload.note,
    )


@router.post(
    "/conversations/{conversation_id}/reply",
    response_model=OpsOperatorReplyResponse,
    summary="Record a human operator reply while takeover is active",
)
def reply_ops_conversation(
    conversation_id: str,
    payload: OpsOperatorReplyRequest,
    principal: AuthenticatedOperator = Depends(require_ops_operator),
    control: OpsControlService = Depends(get_ops_control_service),
) -> OpsOperatorReplyResponse:
    effective_operator = principal.operator_id if principal.enforced else payload.operator_id
    return control.reply(
        conversation_id,
        operator_id=effective_operator,
        text=payload.text,
    )


@router.get(
    "/me",
    summary="Return the authenticated caller identity and role",
)
def get_ops_me(
    principal: AuthenticatedOperator = Depends(require_ops_viewer),
) -> dict[str, object]:
    return {
        "operator_id": principal.operator_id,
        "role": principal.role,
        "auth_enforced": principal.enforced,
    }


@router.get(
    "/demo-status",
    summary="Report whether in-process mock TMS mode is enabled",
)
def get_demo_status() -> dict[str, bool]:
    """Non-sensitive flags indicating TMS mode and whether an LLM provider is configured."""
    cfg = get_settings()
    provider_name = (cfg.llm_provider or "").strip().lower()
    return {
        "llm_configured": provider_name in {"openai", "mock"},
        "mock_tms": bool(cfg.demo_mock_tms),
    }
