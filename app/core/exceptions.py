"""
Custom exceptions and global FastAPI error handlers.

Why this module exists:
- Without global handlers, different errors return inconsistent JSON shapes
  (or raw HTML/plain text).
- These handlers guarantee every error response follows one predictable JSON
  structure (`ErrorResponse`), making it much easier for the React frontend to
  display helpful messages and debug issues using `request_id`.
"""

import logging
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.models.common import ErrorDetail, ErrorResponse

logger = logging.getLogger(__name__)


class AppError(Exception):
    """Base exception for intentional, domain-level application errors."""

    def __init__(
        self,
        message: str,
        error_code: str = "APP_ERROR",
        status_code: int = status.HTTP_400_BAD_REQUEST,
        details: Any | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.status_code = status_code
        self.details = details


class NotFoundError(AppError):
    """Raised when a requested resource (e.g., an NDR or conversation) does not exist."""

    def __init__(self, message: str = "Resource not found", details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="NOT_FOUND",
            status_code=status.HTTP_404_NOT_FOUND,
            details=details,
        )


class ValidationFailedError(AppError):
    """Raised when input breaks a business rule (e.g., invalid slot or pincode)."""

    def __init__(self, message: str = "Business validation failed", details: Any | None = None) -> None:
        super().__init__(
            message=message,
            error_code="VALIDATION_FAILED",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            details=details,
        )


def _get_request_id(request: Request) -> str | None:
    """Read the correlation ID attached by our request-ID middleware, if present."""
    return getattr(request.state, "request_id", None)


def _build_error_response(
    request: Request,
    status_code: int,
    error_code: str,
    message: str,
    details: Any | None = None,
) -> JSONResponse:
    """Build a consistent JSON error payload matching `ErrorResponse`."""
    payload = ErrorResponse(
        error=ErrorDetail(
            code=error_code,
            message=message,
            details=details,
            request_id=_get_request_id(request),
        )
    )
    return JSONResponse(status_code=status_code, content=payload.model_dump())


def register_exception_handlers(app: FastAPI) -> None:
    """Attach all global exception handlers to the FastAPI application."""

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        logger.warning(
            "AppError %s on %s %s (request_id=%s): %s",
            exc.error_code,
            request.method,
            request.url.path,
            _get_request_id(request),
            exc.message,
        )
        return _build_error_response(
            request=request,
            status_code=exc.status_code,
            error_code=exc.error_code,
            message=exc.message,
            details=exc.details,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # Handles standard HTTP errors like 404 (unknown route) and 405 (wrong method).
        detail_message = exc.detail if isinstance(exc.detail, str) else "HTTP error occurred"
        return _build_error_response(
            request=request,
            status_code=exc.status_code,
            error_code=f"HTTP_{exc.status_code}",
            message=detail_message,
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Convert FastAPI/Pydantic validation errors into a compact, readable list.
        clean_errors = [
            {
                "field": ".".join(str(part) for part in err.get("loc", [])),
                "message": err.get("msg", "Invalid value"),
                "type": err.get("type", "value_error"),
            }
            for err in exc.errors()
        ]
        return _build_error_response(
            request=request,
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            error_code="REQUEST_VALIDATION_ERROR",
            message="One or more request fields are invalid.",
            details=clean_errors,
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        # Log full traceback internally for debugging, but never expose raw internals to clients.
        logger.exception(
            "Unhandled error on %s %s (request_id=%s)",
            request.method,
            request.url.path,
            _get_request_id(request),
        )
        return _build_error_response(
            request=request,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            error_code="INTERNAL_SERVER_ERROR",
            message="An unexpected error occurred. Please try again later.",
        )
