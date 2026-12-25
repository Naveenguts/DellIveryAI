"""
Controlled tool layer wrapping ONLY the five approved Dellivery TMS write operations.

Security boundary:
- Exposes exactly 5 write tools: `schedule_reattempt`, `update_address`,
  `switch_to_prepaid`, `confirm_rto`, and `opt_out`.
- Every tool delegates strictly to the existing `TMSService` so all validation,
  retry/backoff, rate limiting, deadlines, owner fencing, and SQLite idempotency
  are preserved without duplication.
- The LLM never receives tool credentials and cannot call arbitrary URLs, SQL,
  or unlisted tool names.
"""

from enum import Enum
from typing import Any

from app.services.tms_service import TMSService


class AllowedToolName(str, Enum):
    """Exact allowlist of permitted TMS write operations."""

    SCHEDULE_REATTEMPT = "schedule_reattempt"
    UPDATE_ADDRESS = "update_address"
    SWITCH_TO_PREPAID = "switch_to_prepaid"
    CONFIRM_RTO = "confirm_rto"
    OPT_OUT = "opt_out"


class AgentToolExecutor:
    """Thin, controlled facade over `TMSService` for the deterministic workflow."""

    def __init__(self, tms_service: TMSService) -> None:
        self._tms = tms_service

    async def check_pincode(self, pincode: str) -> dict[str, Any]:
        """Read-only pincode serviceability check (reuses existing TMSService)."""
        return await self._tms.check_pincode_serviceability(pincode)

    async def schedule_reattempt(
        self,
        awb: str,
        *,
        delivery_date: str,
        slot: str,
        note: str = "Customer confirmed delivery",
        operation_id: str,
    ) -> dict[str, Any]:
        """Execute `schedule_reattempt` via `TMSService`."""
        return await self._tms.schedule_reattempt(
            awb,
            delivery_date=delivery_date,
            slot=slot,
            note=note,
            operation_id=operation_id,
        )

    async def update_address(
        self,
        awb: str,
        *,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        operation_id: str,
    ) -> dict[str, Any]:
        """Execute `update_address` via `TMSService` with mandatory pincode verification."""
        return await self._tms.update_address(
            awb,
            line1=line1,
            landmark=landmark,
            city=city,
            pincode=pincode,
            verify_pincode=True,
            operation_id=operation_id,
        )

    async def switch_to_prepaid(
        self,
        awb: str,
        *,
        operation_id: str,
    ) -> dict[str, Any]:
        """Execute `switch_to_prepaid` via `TMSService`."""
        return await self._tms.switch_to_prepaid(
            awb,
            operation_id=operation_id,
        )

    async def confirm_rto(
        self,
        awb: str,
        *,
        reason: str = "Customer confirmed refusal",
        operation_id: str,
    ) -> dict[str, Any]:
        """Execute `confirm_rto` via `TMSService`."""
        return await self._tms.confirm_rto(
            awb,
            reason=reason,
            operation_id=operation_id,
        )

    async def opt_out(
        self,
        awb: str,
        *,
        operation_id: str,
    ) -> dict[str, Any]:
        """Execute `opt_out` via `TMSService`."""
        return await self._tms.opt_out(
            awb,
            operation_id=operation_id,
        )
