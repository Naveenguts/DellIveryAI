"""
Read-only endpoints exposing the LOCAL development/analysis NDR dataset.

IMPORTANT:
- These routes are prefixed under `/api/v1/dev/ndrs` and tagged clearly as
  `Dev Dataset (Local)` because production evaluation MUST retrieve shipment
  data from the provided Dellivery TMS API.
"""

from fastapi import APIRouter, Depends, Query

from app.core.exceptions import NotFoundError
from app.models.ndr import (
    NDRByReasonResponse,
    NDREvent,
    NDRListResponse,
    NDRStatsResponse,
)
from app.services.ndr_dataset_service import NDRDatasetStore, get_ndr_dataset_store

router = APIRouter(prefix="/dev/ndrs", tags=["Dev Dataset (Local)"])


@router.get(
    "",
    response_model=NDRListResponse,
    summary="List local dev NDR records (filterable)",
    description=(
        "Development/analysis only — reads local `ndr_events.jsonl`. "
        "Supports filtering by AWB, reason_code, brand, and payment_mode."
    ),
)
def list_dev_ndrs(
    awb: str | None = Query(default=None, description="Filter by exact AWB number"),
    reason_code: str | None = Query(default=None, description="Filter by NDR failure reason code"),
    brand: str | None = Query(default=None, description="Filter by brand name (case-insensitive)"),
    payment_mode: str | None = Query(default=None, description="Filter by payment mode (e.g., COD)"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    store: NDRDatasetStore = Depends(get_ndr_dataset_store),
) -> NDRListResponse:
    matched = store.filter(
        awb=awb,
        reason_code=reason_code,
        brand=brand,
        payment_mode=payment_mode,
    )
    page = matched[offset : offset + limit]
    return NDRListResponse(
        total_matching=len(matched),
        offset=offset,
        limit=limit,
        malformed_lines_skipped=store.load_result.malformed_count,
        items=page,
    )


@router.get(
    "/search",
    response_model=NDRListResponse,
    summary="Search local dev NDR records (non-PII fields, paginated)",
    description=(
        "Development/analysis only — case-insensitive substring search across "
        "non-PII fields (`awb`, `ndr_id`, `brand`, `reason_code`, `courier_remark`, "
        "`address.city`). Customer phone numbers and full street addresses are not searched."
    ),
)
def search_dev_ndrs(
    q: str = Query(..., min_length=1, description="Search query (non-PII fields only)"),
    reason_code: str | None = Query(default=None),
    brand: str | None = Query(default=None),
    payment_mode: str | None = Query(default=None),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    store: NDRDatasetStore = Depends(get_ndr_dataset_store),
) -> NDRListResponse:
    filtered = store.filter(
        reason_code=reason_code,
        brand=brand,
        payment_mode=payment_mode,
    )
    matched = store.search(q, records=filtered)
    page = matched[offset : offset + limit]
    return NDRListResponse(
        total_matching=len(matched),
        offset=offset,
        limit=limit,
        malformed_lines_skipped=store.load_result.malformed_count,
        items=page,
    )


@router.get(
    "/stats",
    response_model=NDRStatsResponse,
    summary="NDR failure-reason statistics (local dev dataset)",
    description=(
        "Development/analysis only — computes per-reason, brand, and payment-mode "
        "statistics over `ndr_events.jsonl` (optionally filtered)."
    ),
)
def get_dev_ndr_stats(
    awb: str | None = Query(default=None),
    reason_code: str | None = Query(default=None),
    brand: str | None = Query(default=None),
    payment_mode: str | None = Query(default=None),
    store: NDRDatasetStore = Depends(get_ndr_dataset_store),
) -> NDRStatsResponse:
    matched = store.filter(
        awb=awb,
        reason_code=reason_code,
        brand=brand,
        payment_mode=payment_mode,
    )
    return NDRStatsResponse(
        malformed_lines_skipped=store.load_result.malformed_count,
        stats=store.stats(matched),
    )


@router.get(
    "/by-reason",
    response_model=NDRByReasonResponse,
    summary="Categorise shipments by NDR failure reason (local dev dataset)",
    description=(
        "Development/analysis only — groups matching NDR records by `reason_code`. "
        "Use `limit_per_reason` to cap how many sample shipments are returned per bucket."
    ),
)
def get_dev_ndrs_by_reason(
    brand: str | None = Query(default=None),
    payment_mode: str | None = Query(default=None),
    limit_per_reason: int = Query(default=5, ge=1, le=500),
    store: NDRDatasetStore = Depends(get_ndr_dataset_store),
) -> NDRByReasonResponse:
    matched = store.filter(brand=brand, payment_mode=payment_mode)
    categorized = store.categorize(matched)
    return NDRByReasonResponse(
        total_matching=len(matched),
        counts={code.value: len(events) for code, events in categorized.items()},
        grouped={code.value: events[:limit_per_reason] for code, events in categorized.items()},
    )


@router.get(
    "/{awb}",
    response_model=NDREvent,
    summary="Look up one shipment by AWB (local dev dataset)",
    description=(
        "Development/analysis only — retrieves a single shipment from local "
        "`ndr_events.jsonl` by AWB number. Production flow must use the Dellivery TMS API."
    ),
)
def get_dev_ndr_by_awb(
    awb: str,
    store: NDRDatasetStore = Depends(get_ndr_dataset_store),
) -> NDREvent:
    shipment = store.get_by_awb(awb)
    if shipment is None:
        raise NotFoundError(
            message=f"Shipment with AWB '{awb}' was not found in the local dev dataset.",
            details={"awb": awb},
        )
    return shipment
