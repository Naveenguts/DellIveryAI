"""
Local NDR dataset processing module (`ndr_events.jsonl`).

IMPORTANT:
- This module is ONLY for local development, exploration, and unit testing.
- The production evaluation flow must retrieve shipment information from the
  provided Dellivery TMS API (not from this local JSONL file).
- The dataset file is ALWAYS opened in read-only mode (`'r'`, UTF-8) and is
  never modified.
- Validation error reports intentionally omit raw line contents so customer
  phone numbers and addresses are never written into logs or error payloads.
"""

from collections import Counter
from collections.abc import Iterable
from functools import lru_cache
import json
import logging
from pathlib import Path

from pydantic import ValidationError

from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationFailedError
from app.models.ndr import (
    MalformedRecord,
    NDREvent,
    NDRLoadResult,
    NDRReasonCode,
    NDRSummaryStats,
    ReasonStatistics,
)

logger = logging.getLogger(__name__)


def _normalize_awb(awb: str) -> str:
    """Normalize an AWB identifier for consistent lookups and deduplication."""
    return awb.strip().upper()


def parse_reason_code(value: NDRReasonCode | str) -> NDRReasonCode:
    """
    Convert a string or enum into a valid `NDRReasonCode`.

    Raises `ValidationFailedError` if the reason code is unrecognized.
    """
    if isinstance(value, NDRReasonCode):
        return value
    try:
        return NDRReasonCode(value.strip().upper())
    except ValueError as exc:
        valid_values = [code.value for code in NDRReasonCode]
        raise ValidationFailedError(
            message=f"Unsupported NDR reason_code: {value!r}. Expected one of: {valid_values}.",
            details={"reason_code": value, "allowed_values": valid_values},
        ) from exc


def load_ndr_dataset(dataset_path: str | Path) -> NDRLoadResult:
    """
    Safely read a JSONL dataset one line at a time (read-only) and validate each record.

    Behavior:
    - Blank/whitespace-only lines are counted and skipped.
    - Invalid JSON lines, non-object JSON values, and schema validation failures
      are recorded in `malformed_records` instead of crashing the loader.
    - Duplicate AWB numbers are tracked in `malformed_records` (`error_type='duplicate_awb'`);
      the first valid event for each AWB is kept.
    - Raw line text (which may contain phone/address PII) is NOT logged or returned.
    """
    path = Path(dataset_path)
    if not path.is_file():
        raise NotFoundError(
            message=f"NDR dataset file not found: {path}",
            details={"source_path": str(path)},
        )

    total_lines = 0
    blank_lines = 0
    duplicate_awb_count = 0
    records: list[NDREvent] = []
    malformed_records: list[MalformedRecord] = []
    seen_awbs: set[str] = set()

    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            total_lines += 1
            line = raw_line.strip()

            if not line:
                blank_lines += 1
                continue

            # Step 1: Parse JSON syntax safely for this single line.
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                malformed_records.append(
                    MalformedRecord(
                        line_number=line_number,
                        error_type="invalid_json",
                        message=f"JSON decode error at column {exc.colno}: {exc.msg}",
                    )
                )
                continue

            # Step 2: Ensure each JSONL line represents a JSON object (dict).
            if not isinstance(payload, dict):
                malformed_records.append(
                    MalformedRecord(
                        line_number=line_number,
                        error_type="not_an_object",
                        message=f"Expected JSON object, got {type(payload).__name__}",
                    )
                )
                continue

            # Step 3: Validate fields and types using the `NDREvent` Pydantic model.
            try:
                event = NDREvent.model_validate(payload)
            except ValidationError as exc:
                invalid_fields = sorted(
                    {
                        ".".join(str(part) for part in err.get("loc", []))
                        for err in exc.errors()
                    }
                )
                malformed_records.append(
                    MalformedRecord(
                        line_number=line_number,
                        error_type="validation_error",
                        message=f"{len(exc.errors())} field validation error(s)",
                        invalid_fields=invalid_fields,
                    )
                )
                continue

            # Step 4: Identify shipments uniquely by AWB number.
            awb_key = _normalize_awb(event.awb)
            if awb_key in seen_awbs:
                duplicate_awb_count += 1
                malformed_records.append(
                    MalformedRecord(
                        line_number=line_number,
                        error_type="duplicate_awb",
                        message=f"Duplicate AWB encountered: {event.awb}",
                        invalid_fields=["awb"],
                    )
                )
                continue

            seen_awbs.add(awb_key)
            records.append(event)

    result = NDRLoadResult(
        source_path=str(path),
        total_lines=total_lines,
        blank_lines=blank_lines,
        valid_count=len(records),
        malformed_count=len(malformed_records),
        duplicate_awb_count=duplicate_awb_count,
        records=records,
        malformed_records=malformed_records,
    )

    logger.info(
        "Loaded local NDR dataset (%s): valid=%d, malformed=%d, duplicates=%d, blank=%d",
        path.name,
        result.valid_count,
        result.malformed_count,
        result.duplicate_awb_count,
        result.blank_lines,
    )
    return result


def index_by_awb(records: Iterable[NDREvent]) -> dict[str, NDREvent]:
    """Build a fast lookup dictionary mapping normalized AWB -> NDREvent."""
    index: dict[str, NDREvent] = {}
    for event in records:
        key = _normalize_awb(event.awb)
        if key not in index:
            index[key] = event
    return index


def get_shipment_by_awb(awb_index: dict[str, NDREvent], awb: str) -> NDREvent | None:
    """Look up a single shipment by AWB (case-insensitive, trims whitespace)."""
    if not awb or not awb.strip():
        return None
    return awb_index.get(_normalize_awb(awb))


def categorize_by_reason(records: Iterable[NDREvent]) -> dict[NDRReasonCode, list[NDREvent]]:
    """
    Group NDR events by failure reason.

    All 5 `NDRReasonCode` keys are always present in the returned dict (possibly
    with empty lists) so downstream callers never hit a `KeyError`.
    """
    grouped: dict[NDRReasonCode, list[NDREvent]] = {code: [] for code in NDRReasonCode}
    for event in records:
        grouped[event.reason_code].append(event)
    return grouped


def filter_ndr_events(
    records: Iterable[NDREvent],
    *,
    awb: str | None = None,
    reason_code: NDRReasonCode | str | None = None,
    brand: str | None = None,
    payment_mode: str | None = None,
) -> list[NDREvent]:
    """
    Filter NDR events by any combination of AWB, failure reason, brand, and payment mode.

    All string comparisons are trimmed and case-insensitive.
    """
    awb_target = _normalize_awb(awb) if awb and awb.strip() else None
    reason_target = (
        parse_reason_code(reason_code)
        if reason_code is not None and str(reason_code).strip() != ""
        else None
    )
    brand_target = brand.strip().lower() if brand and brand.strip() else None
    payment_target = payment_mode.strip().upper() if payment_mode and payment_mode.strip() else None

    matched: list[NDREvent] = []
    for event in records:
        if awb_target and _normalize_awb(event.awb) != awb_target:
            continue
        if reason_target and event.reason_code != reason_target:
            continue
        if brand_target and event.brand.lower() != brand_target:
            continue
        if payment_target and event.payment_mode.upper() != payment_target:
            continue
        matched.append(event)

    return matched


def search_ndr_events(
    records: Iterable[NDREvent],
    query: str,
) -> list[NDREvent]:
    """
    Case-insensitive substring search across non-PII shipment fields.

    Intentionally excludes customer phone numbers and full street addresses
    (`customer.phone`, `address.line1`). Searches: `awb`, `ndr_id`, `brand`,
    `reason_code`, `courier_remark`, and `address.city`.
    """
    needle = query.strip().lower()
    if not needle:
        return list(records)

    matched: list[NDREvent] = []
    for event in records:
        searchable_fields = (
            event.awb,
            event.ndr_id,
            event.brand,
            event.reason_code.value,
            event.courier_remark,
            event.address.city,
        )
        if any(needle in field.lower() for field in searchable_fields):
            matched.append(event)

    return matched


def generate_reason_statistics(records: Iterable[NDREvent]) -> NDRSummaryStats:
    """
    Compute per-reason and overall statistics for a collection of NDR events.

    Returns counts, share percentages, attempt breakdown, COD totals/averages,
    courier remark breakdown, plus brand and payment-mode counts.
    """
    record_list = list(records)
    total = len(record_list)
    total_cod = sum(event.cod_amount for event in record_list)
    avg_cod = round(total_cod / total, 2) if total else 0.0

    grouped = categorize_by_reason(record_list)
    brand_counts = Counter(event.brand for event in record_list)
    payment_counts = Counter(event.payment_mode for event in record_list)

    by_reason: list[ReasonStatistics] = []
    for code, events in grouped.items():
        count = len(events)
        reason_cod = sum(e.cod_amount for e in events)
        attempt_1 = sum(1 for e in events if e.attempt_no == 1)
        attempt_2_plus = count - attempt_1
        remarks = Counter(e.courier_remark for e in events)

        by_reason.append(
            ReasonStatistics(
                reason_code=code,
                count=count,
                percentage=round((count / total) * 100, 2) if total else 0.0,
                attempt_1_count=attempt_1,
                attempt_2_plus_count=attempt_2_plus,
                total_cod_amount=reason_cod,
                avg_cod_amount=round(reason_cod / count, 2) if count else 0.0,
                courier_remarks=dict(remarks.most_common()),
            )
        )

    # Sort descending by count so the biggest failure drivers appear first.
    by_reason.sort(key=lambda item: (-item.count, item.reason_code.value))

    return NDRSummaryStats(
        total_shipments=total,
        total_cod_amount=total_cod,
        avg_cod_amount=avg_cod,
        by_reason=by_reason,
        by_brand=dict(brand_counts.most_common()),
        by_payment_mode=dict(payment_counts.most_common()),
    )


class NDRDatasetStore:
    """
    Lightweight read-only wrapper around a loaded local `ndr_events.jsonl` dataset.

    Keeping this behind a small store class lets routers query in memory without
    re-reading the JSONL file on every HTTP request.
    """

    def __init__(self, dataset_path: str | Path) -> None:
        self.load_result: NDRLoadResult = load_ndr_dataset(dataset_path)
        self.awb_index: dict[str, NDREvent] = index_by_awb(self.load_result.records)

    @property
    def records(self) -> list[NDREvent]:
        return self.load_result.records

    def get_by_awb(self, awb: str) -> NDREvent | None:
        return get_shipment_by_awb(self.awb_index, awb)

    def filter(
        self,
        *,
        awb: str | None = None,
        reason_code: NDRReasonCode | str | None = None,
        brand: str | None = None,
        payment_mode: str | None = None,
    ) -> list[NDREvent]:
        return filter_ndr_events(
            self.records,
            awb=awb,
            reason_code=reason_code,
            brand=brand,
            payment_mode=payment_mode,
        )

    def search(
        self,
        query: str,
        records: Iterable[NDREvent] | None = None,
    ) -> list[NDREvent]:
        return search_ndr_events(self.records if records is None else records, query)

    def categorize(self, records: Iterable[NDREvent] | None = None) -> dict[NDRReasonCode, list[NDREvent]]:
        return categorize_by_reason(self.records if records is None else records)

    def stats(self, records: Iterable[NDREvent] | None = None) -> NDRSummaryStats:
        return generate_reason_statistics(self.records if records is None else records)


@lru_cache(maxsize=1)
def get_ndr_dataset_store() -> NDRDatasetStore:
    """Return a cached read-only store pointing at `settings.ndr_dataset_path`."""
    settings = get_settings()
    return NDRDatasetStore(settings.ndr_dataset_path)
