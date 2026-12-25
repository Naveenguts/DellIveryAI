"""
Pydantic schemas for Step 2: Agent Intelligence and Intent Detection.

The LLM returns structured analysis ONLY (`AgentLLMOutput`). It never decides
or executes TMS write operations.
"""

from enum import Enum
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.conversation import ConversationStatus, CustomerLanguage, _SAFE_ID_PATTERN


class DetectedIntent(str, Enum):
    """All supported NDR conversation intents."""

    CUSTOMER_NOT_REACHABLE = "CUSTOMER_NOT_REACHABLE"
    ADDRESS_ISSUE = "ADDRESS_ISSUE"
    COD_NOT_READY = "COD_NOT_READY"
    CUSTOMER_REFUSED = "CUSTOMER_REFUSED"
    FUTURE_DELIVERY_REQUESTED = "FUTURE_DELIVERY_REQUESTED"
    OPT_OUT = "OPT_OUT"
    GREETING = "GREETING"
    UNCLEAR = "UNCLEAR"
    ABUSIVE = "ABUSIVE"
    OFF_TOPIC = "OFF_TOPIC"


class AgentLLMOutput(BaseModel):
    """
    Validated structured JSON output expected from any LLM provider.

    `extra="forbid"` rejects unexpected fields (e.g., injected keys trying to
    trigger TMS writes).
    """

    model_config = ConfigDict(extra="forbid")

    detected_intent: DetectedIntent
    detected_language: CustomerLanguage
    confidence: float = Field(ge=0.0, le=1.0)
    extracted_information: dict[str, Any] = Field(default_factory=dict)
    missing_information: list[str] = Field(default_factory=list)
    suggested_next_step: str = Field(min_length=1, max_length=256)
    customer_reply: str = Field(min_length=1, max_length=2000)

    @field_validator("detected_language", mode="before")
    @classmethod
    def normalize_language(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("detected_intent", mode="before")
    @classmethod
    def normalize_intent(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("suggested_next_step", "customer_reply")
    @classmethod
    def require_non_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value must not be blank.")
        return cleaned


_PHONE_LIKE_ID_RE = re.compile(r"^(?:0|91)?[6-9]\d{9}$|^\d{10}$")
_ONLY_DIGITS_AND_SEPS_RE = re.compile(r"^[\d:_-]+$")


def is_phone_like_client_id(value: str) -> bool:
    """Reject bare 10-digit numbers and common digit-only phone-number formats."""
    if _ONLY_DIGITS_AND_SEPS_RE.match(value):
        digits = re.sub(r"\D", "", value)
        if _PHONE_LIKE_ID_RE.match(digits) or 10 <= len(digits) <= 13:
            return True
    return False


class SendMessageRequest(BaseModel):
    """Request body for `POST /api/v1/conversations/{conversation_id}/messages`."""

    text: str = Field(min_length=1, max_length=4000)
    client_message_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional per-conversation idempotency key for incoming customer messages.",
    )

    @field_validator("text")
    @classmethod
    def strip_non_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("text must not be blank.")
        return cleaned

    @field_validator("client_message_id")
    @classmethod
    def validate_client_message_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not _SAFE_ID_PATTERN.match(cleaned):
            raise ValueError(
                "client_message_id must be 1-128 characters using letters, digits, ':', '_', or '-'."
            )
        if is_phone_like_client_id(cleaned):
            raise ValueError("client_message_id must not resemble a phone number.")
        return cleaned


class ActionResult(BaseModel):
    """Summary of a TMS tool execution (included only when a tool ran)."""

    tool_executed: str
    operation_id: str | None = None
    status: str | None = None
    payment_mode: str | None = None


class SendMessageResponse(BaseModel):
    """Response body for `POST /api/v1/conversations/{conversation_id}/messages`."""

    conversation_id: str
    detected_intent: DetectedIntent
    detected_language: CustomerLanguage
    confidence: float = Field(ge=0.0, le=1.0)
    agent_reply: str
    conversation_status: ConversationStatus
    workflow_stage: str = "collecting"
    action_result: ActionResult | None = None
