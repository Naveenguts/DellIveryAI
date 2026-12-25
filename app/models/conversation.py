"""
Pydantic models for conversation and message management.

Reuses the existing `NDRReasonCode` enum from `app/models/ndr.py`.
No customer name, phone number, email, or street address fields are stored.
"""

from datetime import datetime
from enum import Enum
import re
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.models.ndr import NDRReasonCode

_SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9:_-]{1,128}$")
_SAFE_AWB_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


class ConversationStatus(str, Enum):
    """Lifecycle states for an NDR rescue conversation."""

    ACTIVE = "active"
    RESOLVED = "resolved"
    ESCALATED = "escalated"
    CLOSED = "closed"


class MessageSender(str, Enum):
    """Supported message senders in a conversation thread."""

    CUSTOMER = "customer"
    AGENT = "agent"
    OPERATOR = "operator"


class CustomerLanguage(str, Enum):
    """Languages observed in the project brief and `sample_conversations.jsonl`."""

    EN = "en"
    HI = "hi"
    HINGLISH = "hinglish"
    TA = "ta"


class Conversation(BaseModel):
    """Represents a persisted NDR rescue conversation record."""

    conversation_id: str = Field(min_length=1, max_length=128)
    awb: str = Field(min_length=3, max_length=64)
    ndr_reason: NDRReasonCode
    customer_language: CustomerLanguage | None = None
    conversation_status: ConversationStatus = ConversationStatus.ACTIVE
    current_step: str = Field(default="initial", min_length=1, max_length=64)
    structured_outcome: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime


class Message(BaseModel):
    """Represents a single persisted message inside a conversation."""

    message_id: str = Field(min_length=1, max_length=128)
    conversation_id: str = Field(min_length=1, max_length=128)
    sender: MessageSender
    message_text: str = Field(min_length=1, max_length=4000)
    detected_intent: str | None = Field(default=None, max_length=128)
    created_at: datetime


class CreateConversationRequest(BaseModel):
    """Request payload for `POST /api/v1/conversations`."""

    conversation_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Optional unique conversation ID (auto-generated UUID if omitted).",
    )
    awb: str = Field(min_length=3, max_length=64, description="Shipment AWB identifier.")
    ndr_reason: NDRReasonCode
    customer_language: CustomerLanguage | None = None
    current_step: str = Field(default="initial", min_length=1, max_length=64)
    structured_outcome: dict[str, Any] | None = None

    @field_validator("conversation_id")
    @classmethod
    def validate_conversation_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not _SAFE_ID_PATTERN.match(cleaned):
            raise ValueError(
                "conversation_id must be 1-128 characters using letters, digits, ':', '_', or '-'."
            )
        return cleaned

    @field_validator("awb")
    @classmethod
    def validate_awb(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not _SAFE_AWB_PATTERN.match(cleaned):
            raise ValueError("awb must be 3-64 characters using letters, digits, '_', or '-'.")
        return cleaned

    @field_validator("current_step")
    @classmethod
    def validate_current_step(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("current_step must not be blank.")
        return cleaned

    @field_validator("customer_language", mode="before")
    @classmethod
    def normalize_language(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value


class MessageListResponse(BaseModel):
    """Response payload for `GET /api/v1/conversations/{conversation_id}/messages`."""

    conversation_id: str
    total_messages: int = Field(ge=0)
    messages: list[Message]
