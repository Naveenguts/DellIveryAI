"""
Pydantic models matching the exact schema observed in `ndr_events.jsonl`,
plus output schemas for the local dataset processor (validation report,
per-reason statistics, and filter/query responses).

Note:
- No invented fields are added to `NDREvent` — every field mirrors the
  verified `ndr_events.jsonl` record structure.
- Local dataset models are for development and analysis; production evaluation
  must retrieve shipment information from the provided Dellivery TMS API.
"""

from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class NDRReasonCode(str, Enum):
    """All 5 failure reasons present in `ndr_events.jsonl`."""

    CUSTOMER_NOT_REACHABLE = "CUSTOMER_NOT_REACHABLE"
    ADDRESS_ISSUE = "ADDRESS_ISSUE"
    FUTURE_DELIVERY_REQUESTED = "FUTURE_DELIVERY_REQUESTED"
    CUSTOMER_REFUSED = "CUSTOMER_REFUSED"
    COD_NOT_READY = "COD_NOT_READY"


class NDRCustomer(BaseModel):
    """Nested `customer` object inside an NDR event."""

    name: str = Field(min_length=1)
    phone: str = Field(
        pattern=r"^\d{10}$",
        description="10-digit customer phone number (never send raw values to third-party AI logs)",
    )
    preferred_language: str | None = Field(
        default=None,
        description="Observed values: 'en', 'hi', 'ta', or None when missing",
    )


class NDRAddress(BaseModel):
    """Nested `address` object inside an NDR event."""

    line1: str = Field(min_length=1)
    city: str = Field(min_length=1)
    pincode: str = Field(
        pattern=r"^\d{6}$",
        description="6-digit Indian postal code string",
    )


class NDRItem(BaseModel):
    """Item entry inside the `items` list of an NDR event."""

    sku: str = Field(min_length=1)
    name: str = Field(min_length=1)
    qty: int = Field(ge=1)


class NDREvent(BaseModel):
    """Represents one validated NDR record from `ndr_events.jsonl`."""

    ndr_id: str = Field(min_length=1)
    awb: str = Field(min_length=1)
    brand: str = Field(min_length=1)
    reason_code: NDRReasonCode
    courier_remark: str = Field(min_length=1)
    attempt_no: int = Field(ge=1)
    attempted_at: datetime
    payment_mode: str = Field(min_length=1)
    cod_amount: int = Field(ge=0)
    customer: NDRCustomer
    address: NDRAddress
    items: list[NDRItem] = Field(min_length=1)

    @field_validator("ndr_id", "awb", "brand", "courier_remark", "payment_mode")
    @classmethod
    def strip_and_require_non_blank(cls, value: str) -> str:
        """Trim surrounding whitespace and reject blank-only strings."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value must not be blank")
        return cleaned


# ---------------------------------------------------------------------------
# Processor report & analytics schemas (not part of raw JSONL records)
# ---------------------------------------------------------------------------


class MalformedRecord(BaseModel):
    """Captures a bad JSONL line or duplicate AWB without crashing the loader."""

    line_number: int = Field(ge=1)
    error_type: Literal["invalid_json", "not_an_object", "validation_error", "duplicate_awb"]
    message: str
    invalid_fields: list[str] = Field(default_factory=list)


class NDRLoadResult(BaseModel):
    """Summary and validated records returned after reading a JSONL dataset."""

    source_path: str
    total_lines: int = Field(ge=0)
    blank_lines: int = Field(ge=0)
    valid_count: int = Field(ge=0)
    malformed_count: int = Field(ge=0)
    duplicate_awb_count: int = Field(ge=0)
    records: list[NDREvent] = Field(default_factory=list)
    malformed_records: list[MalformedRecord] = Field(default_factory=list)


class ReasonStatistics(BaseModel):
    """Aggregated metrics for one NDR failure reason."""

    reason_code: NDRReasonCode
    count: int = Field(ge=0)
    percentage: float = Field(ge=0, le=100)
    attempt_1_count: int = Field(ge=0)
    attempt_2_plus_count: int = Field(ge=0)
    total_cod_amount: int = Field(ge=0)
    avg_cod_amount: float = Field(ge=0)
    courier_remarks: dict[str, int] = Field(default_factory=dict)


class NDRSummaryStats(BaseModel):
    """Overall statistics across a collection of NDR events."""

    total_shipments: int = Field(ge=0)
    total_cod_amount: int = Field(ge=0)
    avg_cod_amount: float = Field(ge=0)
    by_reason: list[ReasonStatistics] = Field(default_factory=list)
    by_brand: dict[str, int] = Field(default_factory=dict)
    by_payment_mode: dict[str, int] = Field(default_factory=dict)


class NDRListResponse(BaseModel):
    """Paginated response for the local dev/analysis NDR listing endpoint."""

    data_source: Literal["local_dev_dataset"] = "local_dev_dataset"
    total_matching: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1)
    malformed_lines_skipped: int = Field(ge=0)
    items: list[NDREvent]


class NDRStatsResponse(BaseModel):
    """Response wrapper for dataset statistics (marks source explicitly)."""

    data_source: Literal["local_dev_dataset"] = "local_dev_dataset"
    malformed_lines_skipped: int = Field(ge=0)
    stats: NDRSummaryStats


class NDRByReasonResponse(BaseModel):
    """Response wrapper for shipments categorised by NDR failure reason."""

    data_source: Literal["local_dev_dataset"] = "local_dev_dataset"
    total_matching: int = Field(ge=0)
    counts: dict[str, int]
    grouped: dict[str, list[NDREvent]]
