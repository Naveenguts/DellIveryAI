"""
Pydantic schemas for Phase 1 Operations Read APIs and KPIs (`/api/v1/ops/*`).

Privacy guarantees:
- No raw customer phone numbers, names, full street addresses, API keys, or
  raw idempotency keys are included in any response model.
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from app.models.conversation import ConversationStatus, CustomerLanguage
from app.models.ndr import NDRReasonCode


class OpsConversationSummary(BaseModel):
    """PII-free summary of a persisted NDR rescue conversation."""

    conversation_id: str
    awb: str
    ndr_reason: NDRReasonCode
    customer_language: CustomerLanguage | None = None
    conversation_status: ConversationStatus
    current_step: str
    workflow_stage: str = "collecting"
    last_tms_status: str | None = None
    payment_mode: str | None = None
    has_uncertain_operation: bool = False
    human_takeover: bool = False
    takeover_owner: str | None = None
    escalation_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class OpsOperationSummary(BaseModel):
    """Read-only, secret-free summary of a persisted TMS write operation."""

    operation_id: str
    operation_type: str
    awb: str
    status: Literal["pending", "succeeded", "failed"]
    created_at: str
    updated_at: str
    error_category: str | None = None


class OpsNDRItem(BaseModel):
    """Live TMS NDR record sanitized for the operations console and paired with chat state."""

    awb: str
    ndr_id: str | None = None
    reason_code: str | None = None
    brand: str | None = None
    payment_mode: str | None = None
    cod_amount: float | int | None = None
    attempt_no: int | None = None
    attempted_at: str | None = None
    city: str | None = None
    preferred_language: str | None = None
    shipment_status: str = "NDR"
    opted_out: bool = False
    indicators: list[str] = Field(default_factory=list)
    conversation: OpsConversationSummary | None = None


class OpsNDRListResponse(BaseModel):
    """Paginated response for `GET /api/v1/ops/ndrs`."""

    data_source: Literal["live_tms"] = "live_tms"
    cached: bool = False
    data_available: bool = True
    refreshing: bool = False
    stale: bool = False
    last_updated_at: str | None = None
    refresh_failed: bool = False
    refresh_error_category: str | None = None
    total_matching: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1)
    items: list[OpsNDRItem]


class OpsShipmentDetailResponse(BaseModel):
    """Sanitized live shipment detail view for `GET /api/v1/ops/shipments/{awb}`."""

    data_source: Literal["live_tms"] = "live_tms"
    cached: bool = False
    awb: str
    brand: str | None = None
    shipment_status: str | None = None
    payment_mode: str | None = None
    cod_amount: float | int | None = None
    city: str | None = None
    pincode: str | None = None
    opted_out: bool = False
    next_attempt: dict[str, Any] | None = None
    indicators: list[str] = Field(default_factory=list)
    tms_timeline: list[dict[str, Any]] = Field(default_factory=list)
    conversation: OpsConversationSummary | None = None
    operations: list[OpsOperationSummary] = Field(default_factory=list)


class OpsConversationListResponse(BaseModel):
    """Paginated response for `GET /api/v1/ops/conversations`."""

    total_matching: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1)
    items: list[OpsConversationSummary]


class OpsTimelineEntry(BaseModel):
    """Single chronological event merging TMS timeline, messages, ops actions, and TMS operations."""

    timestamp: str | None = None
    source: Literal["tms_event", "message", "tms_operation", "ops_event"]
    event_type: str
    actor: str
    summary: str
    status: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class OpsTimelineResponse(BaseModel):
    """Unified chronological timeline for `GET /api/v1/ops/conversations/{id}/timeline`."""

    conversation_id: str
    awb: str
    data_source: Literal["live_tms", "conversations_only"]
    tms_timeline_available: bool
    total_entries: int = Field(ge=0)
    entries: list[OpsTimelineEntry]


class OpsMetricBreakdownItem(BaseModel):
    """Per-reason or per-brand operational KPI breakdown."""

    key: str
    total_ndrs: int = Field(ge=0)
    rescued_shipments: int = Field(ge=0)
    prepaid_pending_shipments: int = Field(ge=0)
    rto_confirmations: int = Field(ge=0)
    opted_out_shipments: int = Field(ge=0)
    pending_conversations: int = Field(ge=0)
    rescue_rate: float = Field(ge=0.0, le=1.0)


class OpsMetricsResponse(BaseModel):
    """Aggregated operational KPIs for `GET /api/v1/ops/metrics`."""

    data_source: Literal["live_tms"] = "live_tms"
    cached: bool = False
    metrics_available: bool = True
    refreshing: bool = False
    stale: bool = False
    last_updated_at: str | None = None
    refresh_failed: bool = False
    refresh_error_category: str | None = None
    metric_definitions: dict[str, str]
    total_ndrs: int = Field(ge=0)
    rescued_shipments: int = Field(ge=0)
    prepaid_pending_shipments: int = Field(ge=0)
    rto_confirmations: int = Field(ge=0)
    pending_conversations: int = Field(ge=0)
    opted_out_shipments: int = Field(ge=0)
    uncertain_operations: int = Field(ge=0)
    rescue_rate: float = Field(ge=0.0, le=1.0)
    rescue_rate_denominator: str = "total_ndrs"
    by_reason: list[OpsMetricBreakdownItem] = Field(default_factory=list)
    by_brand: list[OpsMetricBreakdownItem] = Field(default_factory=list)


class OpsEscalateRequest(BaseModel):
    """Request payload for `POST /api/v1/ops/conversations/{id}/escalate`."""

    reason: str | None = Field(default=None, max_length=300)
    operator_id: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("operator_id")
    @classmethod
    def clean_operator_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("operator_id must not be blank.")
        return cleaned


class OpsTakeoverRequest(BaseModel):
    """Request payload for `POST /api/v1/ops/conversations/{id}/takeover`."""

    operator_id: str = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=300)

    @field_validator("operator_id")
    @classmethod
    def clean_operator_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("operator_id must not be blank.")
        return cleaned

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class OpsReleaseRequest(BaseModel):
    """Request payload for `POST /api/v1/ops/conversations/{id}/release`."""

    operator_id: str = Field(min_length=1, max_length=64)
    note: str | None = Field(default=None, max_length=300)

    @field_validator("operator_id")
    @classmethod
    def clean_operator_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("operator_id must not be blank.")
        return cleaned

    @field_validator("note")
    @classmethod
    def clean_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class OpsOperatorReplyRequest(BaseModel):
    """Request payload for `POST /api/v1/ops/conversations/{id}/reply`."""

    operator_id: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=4000)

    @field_validator("operator_id", "text")
    @classmethod
    def require_non_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value must not be blank.")
        return cleaned


class OpsActionResponse(BaseModel):
    """Response payload for escalate / takeover / release actions."""

    conversation_id: str
    action: Literal["escalated", "takeover", "released"]
    conversation_status: ConversationStatus
    human_takeover: bool
    takeover_owner: str | None = None
    workflow_stage: str
    pending_write_executed: bool = False


class OpsOperatorReplyResponse(BaseModel):
    """Response payload for `POST /api/v1/ops/conversations/{id}/reply`."""

    message_id: str
    conversation_id: str
    sender: Literal["operator"] = "operator"
    operator_id: str
    created_at: datetime
    conversation_status: ConversationStatus

