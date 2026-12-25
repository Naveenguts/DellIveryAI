"""
Business-facing service layer for Dellivery TMS operations.

Architecture boundary:
- All HTTP transport, auth, rate limiting, retries, and idempotency headers stay
  inside `app/integrations/tms_client.py`.
- All input and business-rule validation lives here in `tms_service.py`.
- Future AI agents must NEVER call `DelliveryTMSClient` directly; they must go
  through validated service methods (and only after explicit customer confirmation
  for write operations).
- Retrieving NDRs never triggers automatic write operations.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
import logging
import math
import re
from typing import Any

from app.core.config import get_settings
from app.core.exceptions import ValidationFailedError
from app.integrations.idempotency_store import (
    SQLiteIdempotencyStore,
    get_idempotency_store,
)
from app.integrations.tms_client import DelliveryTMSClient, generate_idempotency_key
from app.integrations.tms_exceptions import (
    TMSAuthenticationError,
    TMSClientError,
    TMSConnectionError,
    TMSInvalidResponseError,
    TMSOperationInProgressError,
    TMSRateLimitError,
    TMSServerError,
    TMSTimeoutError,
)

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
ALLOWED_NDR_STATUSES = frozenset({"open", "closed"})
ALLOWED_REATTEMPT_SLOTS = frozenset({"morning", "afternoon", "evening"})
DEFAULT_OPERATION_TIMEOUT_SECONDS = 45.0
MIN_LEASE_BUFFER_SECONDS = 15.0
_PINCODE_PATTERN = re.compile(r"^\d{6}$")


def _today_ist() -> date:
    """Return today's calendar date in IST (UTC+05:30)."""
    return datetime.now(IST).date()


def _require_non_blank(value: str, field_name: str) -> str:
    cleaned = value.strip() if isinstance(value, str) else ""
    if not cleaned:
        raise ValidationFailedError(
            message=f"{field_name} must not be blank.",
            details={"field": field_name},
        )
    return cleaned


def validate_pincode(pincode: str) -> str:
    """Ensure a pincode is a 6-digit numeric Indian postal code string."""
    cleaned = pincode.strip() if isinstance(pincode, str) else ""
    if not _PINCODE_PATTERN.match(cleaned):
        raise ValidationFailedError(
            message="Pincode must be exactly 6 numeric digits.",
            details={"field": "pincode"},
        )
    return cleaned


def validate_reattempt_date(date_str: str, *, reference_today_ist: date | None = None) -> str:
    """
    Validate re-attempt date according to documented TMS rules:
    - Format: `YYYY-MM-DD`
    - Range: today through 3 days ahead in IST
    - No Sundays (`weekday() == 6`)
    """
    cleaned = date_str.strip() if isinstance(date_str, str) else ""
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValidationFailedError(
            message="Reattempt date must use YYYY-MM-DD format.",
            details={"field": "date", "value": cleaned},
        ) from exc

    today = reference_today_ist or _today_ist()
    latest = today + timedelta(days=3)

    if parsed < today or parsed > latest:
        raise ValidationFailedError(
            message=f"Reattempt date must be between {today.isoformat()} and {latest.isoformat()} (IST).",
            details={
                "field": "date",
                "value": cleaned,
                "min_date_ist": today.isoformat(),
                "max_date_ist": latest.isoformat(),
            },
        )
    if parsed.weekday() == 6:
        raise ValidationFailedError(
            message="Reattempt delivery cannot be scheduled on Sunday.",
            details={"field": "date", "value": cleaned},
        )
    return parsed.isoformat()


def validate_reattempt_slot(slot: str) -> str:
    """Validate that the delivery slot is morning, afternoon, or evening."""
    cleaned = slot.strip().lower() if isinstance(slot, str) else ""
    if cleaned not in ALLOWED_REATTEMPT_SLOTS:
        raise ValidationFailedError(
            message=f"Slot must be one of: {sorted(ALLOWED_REATTEMPT_SLOTS)}.",
            details={"field": "slot", "allowed_values": sorted(ALLOWED_REATTEMPT_SLOTS)},
        )
    return cleaned


class TMSService:
    """Validated business operations on top of `DelliveryTMSClient`."""

    def __init__(
        self,
        client: DelliveryTMSClient,
        *,
        today_provider: Callable[[], date] = _today_ist,
        idempotency_store: SQLiteIdempotencyStore | None = None,
        operation_timeout_seconds: float | None = None,
    ) -> None:
        self._client = client
        self._today_provider = today_provider
        self._idempotency_store = idempotency_store

        resolved_timeout = (
            float(operation_timeout_seconds)
            if operation_timeout_seconds is not None
            else get_settings().tms_operation_timeout_seconds
        )
        if not math.isfinite(resolved_timeout) or resolved_timeout <= 0:
            raise ValueError("operation_timeout_seconds must be a finite number > 0.")
        if (
            idempotency_store is not None
            and idempotency_store.lease_seconds < resolved_timeout + MIN_LEASE_BUFFER_SECONDS
        ):
            raise ValueError(
                f"SQLite lease_seconds ({idempotency_store.lease_seconds:.1f}s) must be at "
                f"least operation_timeout_seconds + {MIN_LEASE_BUFFER_SECONDS:.0f}s "
                f"({resolved_timeout + MIN_LEASE_BUFFER_SECONDS:.1f}s)."
            )
        self._operation_timeout_seconds = resolved_timeout

    @staticmethod
    def _record_error_if_still_owner(
        callback: Callable[[], Any],
        operation_id: str,
    ) -> None:
        """
        Attempt an owner-fenced error update without masking the primary TMS error
        if another process reclaimed the lease after expiry.
        """
        try:
            callback()
        except TMSOperationInProgressError:
            logger.warning(
                "Lost ownership of operation '%s' before recording error status; "
                "left new owner's state untouched.",
                operation_id,
            )

    async def _execute_idempotent_write(
        self,
        *,
        operation_type: str,
        awb: str,
        payload: dict[str, Any],
        operation_id: str | None,
        idempotency_key: str | None,
        send: Callable[[str], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """
        Execute a TMS write with persistent SQLite idempotency and a hard deadline.

        - Persists `pending` BEFORE calling `send(key)`.
        - Wraps the entire write (including rate-limit waits & retries) in
          `asyncio.wait_for(..., timeout=self._operation_timeout_seconds)`.
        - Reuses the exact persisted `idempotency_key` on retry/recovery.
        - Skips the HTTP call if the operation is already `succeeded`.
        - Retains `pending` on uncertain errors AND on HTTP 429 (`TMSRateLimitError`)
          so the caller can recover later with the same key.
        - Marks `failed` only on definitive business/auth rejections (401/403/4xx).
        - Uses owner fencing on every status transition and release.
        """
        store = self._idempotency_store
        if store is None:
            key = idempotency_key or generate_idempotency_key(operation_type, awb, payload)
            return await asyncio.wait_for(send(key), timeout=self._operation_timeout_seconds)

        claim = store.claim_operation(
            operation_type=operation_type,
            awb=awb,
            payload=payload,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
        )
        record = claim.record

        if claim.action == "already_succeeded":
            return {
                "status": "already_succeeded",
                "duplicate": True,
                "operation_id": record.operation_id,
                "operation_type": record.operation_type,
                "awb": record.awb,
                "idempotency_key": record.idempotency_key,
            }

        try:
            response = await asyncio.wait_for(
                send(record.idempotency_key),
                timeout=self._operation_timeout_seconds,
            )
        except TimeoutError as exc:
            # Hard operation deadline exceeded — outcome is uncertain; keep `pending` & same key.
            self._record_error_if_still_owner(
                lambda: store.record_uncertain_error(
                    record.operation_id,
                    (
                        f"TMS_TIMEOUT: operation deadline of "
                        f"{self._operation_timeout_seconds:.1f}s exceeded; outcome uncertain"
                    ),
                    expected_owner_id=store.owner_id,
                ),
                record.operation_id,
            )
            raise TMSTimeoutError(
                message=(
                    f"TMS write operation '{operation_type}' exceeded deadline of "
                    f"{self._operation_timeout_seconds:.1f}s; outcome uncertain."
                ),
                details={
                    "operation_id": record.operation_id,
                    "operation_type": operation_type,
                    "idempotency_key": record.idempotency_key,
                    "timeout_seconds": self._operation_timeout_seconds,
                },
            ) from exc
        except (TMSAuthenticationError, TMSClientError) as exc:
            # Permanent auth/4xx rejection — server definitely did not commit this write.
            self._record_error_if_still_owner(
                lambda: store.mark_failed(
                    record.operation_id,
                    f"{exc.error_code}: {exc.message}",
                    expected_owner_id=store.owner_id,
                ),
                record.operation_id,
            )
            raise
        except TMSRateLimitError as exc:
            # 429 is transient throttling, NOT a permanent business rejection; keep `pending`.
            self._record_error_if_still_owner(
                lambda: store.record_uncertain_error(
                    record.operation_id,
                    f"{exc.error_code}: recoverable rate limit ({exc.message})",
                    expected_owner_id=store.owner_id,
                ),
                record.operation_id,
            )
            raise
        except (
            TMSTimeoutError,
            TMSConnectionError,
            TMSServerError,
            TMSInvalidResponseError,
        ) as exc:
            # Outcome is uncertain — keep status as `pending` so retries reuse the same key.
            self._record_error_if_still_owner(
                lambda: store.record_uncertain_error(
                    record.operation_id,
                    f"{exc.error_code}: outcome uncertain ({exc.message})",
                    expected_owner_id=store.owner_id,
                ),
                record.operation_id,
            )
            raise
        except BaseException as exc:
            # Any unexpected crash/cancellation after claim keeps status `pending`.
            self._record_error_if_still_owner(
                lambda: store.record_uncertain_error(
                    record.operation_id,
                    f"{type(exc).__name__}: outcome uncertain",
                    expected_owner_id=store.owner_id,
                ),
                record.operation_id,
            )
            raise
        else:
            store.mark_succeeded(record.operation_id, expected_owner_id=store.owner_id)
            return response
        finally:
            store.release_in_flight(record.operation_id)

    # ------------------------------------------------------------------
    # Read operations (never trigger writes automatically)
    # ------------------------------------------------------------------

    async def get_ndr_page(
        self,
        *,
        status: str | None = None,
        page: int = 1,
        per_page: int = 50,
    ) -> dict[str, Any]:
        """Fetch one paginated page of NDR events from the Dellivery TMS."""
        normalized_status: str | None = None
        if status is not None:
            normalized_status = status.strip().lower()
            if normalized_status not in ALLOWED_NDR_STATUSES:
                raise ValidationFailedError(
                    message=f"NDR status must be one of: {sorted(ALLOWED_NDR_STATUSES)}.",
                    details={"field": "status", "allowed_values": sorted(ALLOWED_NDR_STATUSES)},
                )
        if page < 1:
            raise ValidationFailedError("page must be >= 1.", details={"field": "page"})
        if per_page < 1 or per_page > 50:
            raise ValidationFailedError("per_page must be between 1 and 50.", details={"field": "per_page"})

        return await self._client.get_ndrs(
            status=normalized_status,
            page=page,
            per_page=per_page,
        )

    async def get_all_ndrs(
        self,
        *,
        status: str | None = None,
        per_page: int = 50,
        max_pages: int = 200,
    ) -> list[dict[str, Any]]:
        """Fetch all NDR pages from the TMS by following `next_page` until null."""
        normalized_status: str | None = None
        if status is not None:
            normalized_status = status.strip().lower()
            if normalized_status not in ALLOWED_NDR_STATUSES:
                raise ValidationFailedError(
                    message=f"NDR status must be one of: {sorted(ALLOWED_NDR_STATUSES)}.",
                    details={"field": "status", "allowed_values": sorted(ALLOWED_NDR_STATUSES)},
                )
        if per_page < 1 or per_page > 50:
            raise ValidationFailedError("per_page must be between 1 and 50.", details={"field": "per_page"})

        return await self._client.get_all_ndrs(
            status=normalized_status,
            per_page=per_page,
            max_pages=max_pages,
        )

    async def get_ndr_by_awb(self, awb: str) -> dict[str, Any]:
        """Fetch a single NDR record by AWB using `GET /v1/ndr?awb={awb}`."""
        clean_awb = _require_non_blank(awb, "awb")
        return await self._client.get_ndrs(awb=clean_awb)

    async def get_shipment(self, awb: str) -> dict[str, Any]:
        """Fetch shipment details, status, and timeline for an AWB."""
        clean_awb = _require_non_blank(awb, "awb")
        return await self._client.get_shipment(clean_awb)

    async def check_pincode_serviceability(self, pincode: str) -> dict[str, Any]:
        """Validate 6-digit format and check serviceability with the TMS pincode endpoint."""
        clean_pincode = validate_pincode(pincode)
        return await self._client.check_pincode(clean_pincode)

    # ------------------------------------------------------------------
    # Write operations (validated + deterministic/reusable Idempotency-Key)
    # ------------------------------------------------------------------

    async def schedule_reattempt(
        self,
        awb: str,
        *,
        delivery_date: str,
        slot: str,
        note: str = "Customer confirmed delivery",
        operation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Validate IST date/slot rules and schedule a courier reattempt."""
        clean_awb = _require_non_blank(awb, "awb")
        clean_date = validate_reattempt_date(delivery_date, reference_today_ist=self._today_provider())
        clean_slot = validate_reattempt_slot(slot)
        clean_note = _require_non_blank(note, "note")

        payload = {"date": clean_date, "slot": clean_slot, "note": clean_note}
        return await self._execute_idempotent_write(
            operation_type="reattempt",
            awb=clean_awb,
            payload=payload,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            send=lambda key: self._client.schedule_reattempt(
                clean_awb,
                date=clean_date,
                slot=clean_slot,
                note=clean_note,
                idempotency_key=key,
            ),
        )

    async def update_address(
        self,
        awb: str,
        *,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        verify_pincode: bool = True,
        operation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """
        Validate address fields, optionally check pincode serviceability first,
        and submit the updated address to the TMS.

        Note: The exact pincode response schema is not published in the root docs.
        If `verify_pincode=True`, this calls `GET /v1/pincodes/{pincode}` first so
        HTTP 4xx rejections block the write, and also rejects only an explicit
        `serviceable: False` boolean if present.
        """
        clean_awb = _require_non_blank(awb, "awb")
        clean_line1 = _require_non_blank(line1, "line1")
        clean_landmark = _require_non_blank(landmark, "landmark")
        clean_city = _require_non_blank(city, "city")
        clean_pincode = validate_pincode(pincode)

        if verify_pincode:
            pin_resp = await self._client.check_pincode(clean_pincode)
            valid_flag = pin_resp.get("valid")
            serviceable_flag = pin_resp.get("serviceable")
            if valid_flag is False:
                raise ValidationFailedError(
                    message=f"Pincode {clean_pincode} is not valid.",
                    details={"field": "pincode", "pincode": clean_pincode},
                )
            if valid_flag is not True:
                raise ValidationFailedError(
                    message=f"Pincode {clean_pincode} could not be confirmed as valid.",
                    details={"field": "pincode", "pincode": clean_pincode},
                )
            if serviceable_flag is False:
                raise ValidationFailedError(
                    message=f"Pincode {clean_pincode} is not serviceable.",
                    details={"field": "pincode", "pincode": clean_pincode},
                )
            if serviceable_flag is not True:
                raise ValidationFailedError(
                    message=f"Pincode {clean_pincode} could not be confirmed as serviceable.",
                    details={"field": "pincode", "pincode": clean_pincode},
                )

        payload = {
            "line1": clean_line1,
            "landmark": clean_landmark,
            "city": clean_city,
            "pincode": clean_pincode,
        }
        return await self._execute_idempotent_write(
            operation_type="address",
            awb=clean_awb,
            payload=payload,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            send=lambda key: self._client.update_address(
                clean_awb,
                line1=clean_line1,
                landmark=clean_landmark,
                city=clean_city,
                pincode=clean_pincode,
                idempotency_key=key,
            ),
        )

    async def switch_to_prepaid(
        self,
        awb: str,
        *,
        operation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Switch a COD shipment to prepaid via `POST /v1/shipments/{awb}/payment-mode`."""
        clean_awb = _require_non_blank(awb, "awb")
        return await self._execute_idempotent_write(
            operation_type="payment-mode",
            awb=clean_awb,
            payload={"mode": "prepaid"},
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            send=lambda key: self._client.switch_payment_mode(
                clean_awb,
                mode="prepaid",
                idempotency_key=key,
            ),
        )

    async def confirm_rto(
        self,
        awb: str,
        *,
        reason: str = "Customer confirmed refusal",
        operation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Confirm return-to-origin (RTO) for a shipment."""
        clean_awb = _require_non_blank(awb, "awb")
        clean_reason = _require_non_blank(reason, "reason")
        return await self._execute_idempotent_write(
            operation_type="rto",
            awb=clean_awb,
            payload={"reason": clean_reason},
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            send=lambda key: self._client.confirm_rto(
                clean_awb,
                reason=clean_reason,
                idempotency_key=key,
            ),
        )

    async def opt_out(
        self,
        awb: str,
        *,
        operation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Opt a shipment out of further messaging via `POST /v1/shipments/{awb}/opt-out`."""
        clean_awb = _require_non_blank(awb, "awb")
        return await self._execute_idempotent_write(
            operation_type="opt-out",
            awb=clean_awb,
            payload={},
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            send=lambda key: self._client.opt_out(clean_awb, idempotency_key=key),
        )


def build_tms_service(client: DelliveryTMSClient) -> TMSService:
    """Construct a `TMSService` wired to the persistent SQLite store and configured deadline."""
    settings = get_settings()
    return TMSService(
        client,
        idempotency_store=get_idempotency_store(),
        operation_timeout_seconds=settings.tms_operation_timeout_seconds,
    )
