"""
Domain-specific exceptions for LLM provider calls.

All exceptions inherit from `AppError` so FastAPI's global exception handlers
return consistent JSON error responses without exposing prompts, PII, or keys.
"""

from typing import Any

from fastapi import status

from app.core.exceptions import AppError


class LLMError(AppError):
    """Base exception for LLM provider failures."""

    def __init__(
        self,
        message: str,
        error_code: str = "LLM_ERROR",
        status_code: int = status.HTTP_502_BAD_GATEWAY,
        details: Any | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code=error_code,
            status_code=status_code,
            details=details,
        )


class LLMConfigurationError(LLMError):
    """Raised when LLM provider settings or API keys are missing or invalid."""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="LLM_CONFIG_ERROR",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            details=details,
        )


class LLMTimeoutError(LLMError):
    """Raised when an LLM request times out."""

    def __init__(self, message: str = "LLM request timed out.", details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="LLM_TIMEOUT",
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            details=details,
        )


class LLMAPIError(LLMError):
    """Raised when the external LLM API returns an error or network failure."""

    def __init__(self, message: str = "LLM API request failed.", details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="LLM_API_ERROR",
            status_code=status.HTTP_502_BAD_GATEWAY,
            details=details,
        )


class LLMInvalidResponseError(LLMError):
    """Raised when the LLM returns malformed JSON or violates `AgentLLMOutput`."""

    def __init__(
        self,
        message: str = "LLM returned an invalid structured response.",
        details: Any | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code="LLM_INVALID_RESPONSE",
            status_code=status.HTTP_502_BAD_GATEWAY,
            details=details,
        )
