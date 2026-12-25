"""
Pydantic request and response schemas for the official Challenge Evaluation API.

Endpoints (mounted under `/api/eval`):
- POST /api/eval/conversations
- POST /api/eval/conversations/{conversation_id}/messages

Exact challenge response contracts:
- Start:    {"conversation_id": "...", "messages": [{"text": "..."}]}
- Continue: {"messages": [{"text": "..."}]}
"""

import re

from pydantic import BaseModel, Field, field_validator

_SAFE_AWB_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


class EvalStartConversationRequest(BaseModel):
    """Request body for `POST /api/eval/conversations`."""

    awb: str = Field(min_length=3, max_length=64)
    tms_api_key: str = Field(min_length=1, max_length=512, repr=False)

    @field_validator("awb")
    @classmethod
    def validate_awb(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not _SAFE_AWB_PATTERN.match(cleaned):
            raise ValueError(
                "awb must be 3-64 characters using letters, digits, '_', or '-'."
            )
        return cleaned

    @field_validator("tms_api_key")
    @classmethod
    def validate_tms_api_key(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("tms_api_key must not be blank.")
        return cleaned


class EvalMessageItem(BaseModel):
    """Single message item returned to the challenge evaluation harness."""

    text: str


class EvalStartConversationResponse(BaseModel):
    """Exact response body for `POST /api/eval/conversations`."""

    conversation_id: str
    messages: list[EvalMessageItem]


class EvalSendMessageRequest(BaseModel):
    """Request body for `POST /api/eval/conversations/{conversation_id}/messages`."""

    text: str = Field(min_length=1, max_length=4000)

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("text must not be blank.")
        return cleaned


class EvalSendMessageResponse(BaseModel):
    """Exact response body for `POST /api/eval/conversations/{conversation_id}/messages`."""

    messages: list[EvalMessageItem]
