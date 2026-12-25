"""
Common API response and error schemas.

Using Pydantic models gives you:
1. Automatic validation of outgoing/incoming JSON data.
2. Automatic OpenAPI/Swagger docs at `/docs`.
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class RootResponse(BaseModel):
    """Metadata returned by the root `GET /` endpoint."""

    service: str
    version: str
    environment: str
    docs_url: str
    health_url: str


class HealthResponse(BaseModel):
    """Response returned by the `GET /health` endpoint."""

    status: Literal["ok"] = "ok"
    service: str
    version: str
    environment: str
    timestamp_utc: datetime
    uptime_seconds: float = Field(ge=0, description="Seconds since the backend process started")


class ErrorDetail(BaseModel):
    """Structured error information returned on failed requests."""

    code: str
    message: str
    details: Any | None = None
    request_id: str | None = None


class ErrorResponse(BaseModel):
    """Top-level wrapper for all API error responses."""

    error: ErrorDetail
