"""
Domain-specific exceptions for the Dellivery TMS integration.

All exceptions inherit from the existing `AppError` in `app/core/exceptions.py`,
so FastAPI's existing global exception handlers format them consistently without
requiring any changes to existing middleware or handlers.
"""

from typing import Any

from fastapi import status

from app.core.exceptions import AppError


class TMSError(AppError):
    """Base exception for all Dellivery TMS integration failures."""

    def __init__(
        self,
        message: str,
        error_code: str = "TMS_ERROR",
        status_code: int = status.HTTP_502_BAD_GATEWAY,
        details: Any | None = None,
    ) -> None:
        super().__init__(
            message=message,
            error_code=error_code,
            status_code=status_code,
            details=details,
        )


class TMSConfigurationError(TMSError):
    """Raised when required TMS settings (base URL, API key, timeouts) are missing or invalid."""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="TMS_CONFIG_ERROR",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            details=details,
        )


class TMSAuthenticationError(TMSError):
    """Raised on HTTP 401/403 responses from the TMS API (not retried)."""

    def __init__(self, message: str, upstream_status: int = 401, details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="TMS_AUTH_ERROR",
            status_code=upstream_status,
            details=details,
        )


class TMSRateLimitError(TMSError):
    """Raised when HTTP 429 persists after exhausting retries."""

    def __init__(
        self,
        message: str,
        retry_after: float | None = None,
        details: Any | None = None,
    ) -> None:
        self.retry_after = retry_after
        super().__init__(
            message=message,
            error_code="TMS_RATE_LIMITED",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            details=details,
        )


class TMSClientError(TMSError):
    """Raised on permanent 4xx errors (e.g., 400, 404, 409, 422) that must NOT be retried."""

    def __init__(self, message: str, upstream_status: int, details: Any | None = None) -> None:
        self.upstream_status = upstream_status
        super().__init__(
            message=message,
            error_code=f"TMS_HTTP_{upstream_status}",
            status_code=upstream_status,
            details=details,
        )


class TMSServerError(TMSError):
    """Raised when temporary 5xx errors persist after exhausting retries."""

    def __init__(self, message: str, upstream_status: int = 500, details: Any | None = None) -> None:
        self.upstream_status = upstream_status
        super().__init__(
            message=message,
            error_code=f"TMS_UPSTREAM_{upstream_status}",
            status_code=status.HTTP_502_BAD_GATEWAY,
            details=details,
        )


class TMSConnectionError(TMSError):
    """Raised when network/connection failures persist after exhausting retries."""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="TMS_CONNECTION_ERROR",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            details=details,
        )


class TMSTimeoutError(TMSError):
    """Raised when connect/read timeouts persist after exhausting retries."""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="TMS_TIMEOUT",
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            details=details,
        )


class TMSInvalidResponseError(TMSError):
    """Raised when the TMS returns invalid JSON or an unexpected response structure."""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="TMS_INVALID_RESPONSE",
            status_code=status.HTTP_502_BAD_GATEWAY,
            details=details,
        )


class TMSIdempotencyConflictError(TMSError):
    """Raised when an operation identity/key is reused with a different payload."""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="TMS_IDEMPOTENCY_CONFLICT",
            status_code=status.HTTP_409_CONFLICT,
            details=details,
        )


class TMSOperationInProgressError(TMSError):
    """Raised when a duplicate concurrent write for the same operation identity is active."""

    def __init__(self, message: str, details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="TMS_OPERATION_IN_PROGRESS",
            status_code=status.HTTP_409_CONFLICT,
            details=details,
        )
