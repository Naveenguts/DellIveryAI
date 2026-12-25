"""Shared tuple of TMS exceptions whose upstream outcome is uncertain or recoverable."""

from app.integrations.tms_exceptions import (
    TMSConnectionError,
    TMSInvalidResponseError,
    TMSRateLimitError,
    TMSServerError,
    TMSTimeoutError,
)

UNCERTAIN_TMS_ERRORS = (
    TMSTimeoutError,
    TMSRateLimitError,
    TMSServerError,
    TMSConnectionError,
    TMSInvalidResponseError,
)
