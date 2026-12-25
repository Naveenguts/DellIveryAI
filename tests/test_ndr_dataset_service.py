"""
Unit tests for `app.services.ndr_dataset_service`.

Covers:
- Line-by-line JSONL loading and blank-line skipping
- Malformed JSON, non-object JSON, schema validation errors, and duplicate AWBs
- PII safety in malformed record error payloads
- Missing dataset file handling
- AWB indexing and case-insensitive lookup
- Categorisation by NDR failure reason
- Per-reason and overall statistics (including empty input)
- Filtering by AWB, reason_code, brand, and payment_mode
- Read-only integrity check against the real `data/ndr_events.jsonl` file
"""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from app.core.exceptions import NotFoundError, ValidationFailedError
from app.models.ndr import NDRReasonCode
from app.services.ndr_dataset_service import (
    NDRDatasetStore,
    categorize_by_reason,
    filter_ndr_events,
    generate_reason_statistics,
    get_shipment_by_awb,
    index_by_awb,
    load_ndr_dataset,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REAL_DATASET_PATH = PROJECT_ROOT / "data" / "ndr_events.jsonl"


def _make_record(**overrides):
    """Build a valid sample NDR dictionary for isolated unit tests."""
    base = {
        "ndr_id": "NDRTEST00001",
        "awb": "DLVTEST100001",
        "brand": "boAt",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "courier_remark": "Phone switched off, no answer at door",
        "attempt_no": 1,
        "attempted_at": "2026-12-14T10:00:00Z",
        "payment_mode": "COD",
        "cod_amount": 500,
        "customer": {
            "name": "Test Customer",
            "phone": "9876543210",
            "preferred_language": "en",
        },
        "address": {
            "line1": "12, MG Road",
            "city": "Bengaluru",
            "pincode": "560001",
        },
        "items": [{"sku": "SKU001", "name": "Wireless earbuds", "qty": 1}],
    }
    base.update(overrides)
    return base


class TestNDRDatasetService(unittest.TestCase):
    def _write_temp_jsonl(self, lines: list[str]) -> Path:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
        self.addCleanup(lambda p=tmp.name: Path(p).unlink(missing_ok=True))
        with tmp:
            for line in lines:
                tmp.write(line + "\n")
        return Path(tmp.name)

    def test_load_handles_blank_malformed_and_duplicate_lines_safely(self):
        valid_1 = _make_record(ndr_id="NDR1", awb="AWB1", cod_amount=400)
        dup_awb = _make_record(ndr_id="NDR2", awb="awb1", cod_amount=999)  # case-insensitive duplicate
        bad_schema_phone = _make_record(
            ndr_id="NDR3",
            awb="AWB3",
            customer={"name": "Bad Phone", "phone": "12345", "preferred_language": None},
        )
        bad_schema_reason = _make_record(
            ndr_id="NDR4",
            awb="AWB4",
            reason_code="UNKNOWN_REASON",
        )
        bad_schema_pincode = _make_record(
            ndr_id="NDR5",
            awb="AWB5",
            address={"line1": "1, Street", "city": "Pune", "pincode": "4110"},
        )
        bad_schema_items = _make_record(ndr_id="NDR6", awb="AWB6", items=[])
        bad_schema_cod = _make_record(ndr_id="NDR7", awb="AWB7", cod_amount=-10)
        bad_schema_attempt = _make_record(ndr_id="NDR8", awb="AWB8", attempt_no=0)
        valid_2 = _make_record(
            ndr_id="NDR9",
            awb="AWB9",
            brand="Plum",
            reason_code="COD_NOT_READY",
            courier_remark="Customer did not have cash",
            attempt_no=2,
            cod_amount=600,
        )

        # Include a broken JSON line containing a phone number to confirm no raw PII leaks into report
        broken_json_with_pii = '{"awb":"AWB_BROKEN","phone":"9998887776", broken'

        path = self._write_temp_jsonl(
            [
                "",
                json.dumps(valid_1),
                "   ",
                broken_json_with_pii,
                json.dumps(["not", "an", "object"]),
                json.dumps(dup_awb),
                json.dumps(bad_schema_phone),
                json.dumps(bad_schema_reason),
                json.dumps(bad_schema_pincode),
                json.dumps(bad_schema_items),
                json.dumps(bad_schema_cod),
                json.dumps(bad_schema_attempt),
                json.dumps(valid_2),
            ]
        )

        result = load_ndr_dataset(path)

        self.assertEqual(result.total_lines, 13)
        self.assertEqual(result.blank_lines, 2)
        self.assertEqual(result.valid_count, 2)
        self.assertEqual(result.duplicate_awb_count, 1)
        self.assertEqual(result.malformed_count, 9)
        self.assertEqual([r.awb for r in result.records], ["AWB1", "AWB9"])
        # Confirm first record for duplicate AWB was retained
        self.assertEqual(result.records[0].cod_amount, 400)

        error_types = [m.error_type for m in result.malformed_records]
        self.assertEqual(error_types.count("invalid_json"), 1)
        self.assertEqual(error_types.count("not_an_object"), 1)
        self.assertEqual(error_types.count("duplicate_awb"), 1)
        self.assertEqual(error_types.count("validation_error"), 6)

        # Ensure raw phone digits from malformed line are NOT leaked into error report
        report_json = result.model_dump_json()
        self.assertNotIn("9998887776", report_json)

    def test_missing_dataset_raises_not_found(self):
        with self.assertRaises(NotFoundError):
            load_ndr_dataset(PROJECT_ROOT / "data" / "does_not_exist.jsonl")

    def test_awb_lookup_is_case_insensitive_and_trimmed(self):
        path = self._write_temp_jsonl([json.dumps(_make_record(awb="DLV000123"))])
        store = NDRDatasetStore(path)

        found = store.get_by_awb("  dlv000123  ")
        self.assertIsNotNone(found)
        self.assertEqual(found.awb, "DLV000123")
        self.assertIsNone(store.get_by_awb("UNKNOWN"))
        self.assertIsNone(store.get_by_awb("   "))

        idx = index_by_awb(store.records)
        self.assertEqual(get_shipment_by_awb(idx, "dlv000123").awb, "DLV000123")

    def test_categorize_by_reason_always_includes_all_buckets(self):
        empty_grouped = categorize_by_reason([])
        self.assertEqual(set(empty_grouped.keys()), set(NDRReasonCode))
        self.assertTrue(all(len(v) == 0 for v in empty_grouped.values()))

    def test_statistics_on_empty_list(self):
        stats = generate_reason_statistics([])
        self.assertEqual(stats.total_shipments, 0)
        self.assertEqual(stats.total_cod_amount, 0)
        self.assertEqual(stats.avg_cod_amount, 0.0)
        self.assertEqual(len(stats.by_reason), len(NDRReasonCode))
        self.assertTrue(all(r.count == 0 and r.percentage == 0.0 for r in stats.by_reason))

    def test_filtering_and_statistics_combinations(self):
        path = self._write_temp_jsonl(
            [
                json.dumps(
                    _make_record(
                        ndr_id="N1",
                        awb="AWB100",
                        brand="boAt",
                        reason_code="ADDRESS_ISSUE",
                        courier_remark="Pincode mismatch",
                        attempt_no=1,
                        payment_mode="COD",
                        cod_amount=300,
                    )
                ),
                json.dumps(
                    _make_record(
                        ndr_id="N2",
                        awb="AWB101",
                        brand="boAt",
                        reason_code="ADDRESS_ISSUE",
                        courier_remark="Could not locate, landmark needed",
                        attempt_no=2,
                        payment_mode="COD",
                        cod_amount=500,
                    )
                ),
                json.dumps(
                    _make_record(
                        ndr_id="N3",
                        awb="AWB102",
                        brand="Plum",
                        reason_code="COD_NOT_READY",
                        courier_remark="Customer did not have cash",
                        attempt_no=1,
                        payment_mode="PREPAID",
                        cod_amount=0,
                    )
                ),
            ]
        )
        records = load_ndr_dataset(path).records

        # Filter by brand (case-insensitive)
        boat = filter_ndr_events(records, brand="  boat ")
        self.assertEqual(len(boat), 2)

        # Filter by reason_code string and enum
        addr_str = filter_ndr_events(records, reason_code="address_issue")
        addr_enum = filter_ndr_events(records, reason_code=NDRReasonCode.ADDRESS_ISSUE)
        self.assertEqual([r.awb for r in addr_str], ["AWB100", "AWB101"])
        self.assertEqual([r.awb for r in addr_enum], ["AWB100", "AWB101"])

        # Filter by payment_mode
        prepaid = filter_ndr_events(records, payment_mode="prepaid")
        self.assertEqual([r.awb for r in prepaid], ["AWB102"])

        # Filter by exact AWB + combined filters
        single = filter_ndr_events(
            records,
            awb="awb101",
            reason_code="ADDRESS_ISSUE",
            brand="boAt",
            payment_mode="COD",
        )
        self.assertEqual([r.awb for r in single], ["AWB101"])

        # Invalid reason_code raises ValidationFailedError
        with self.assertRaises(ValidationFailedError):
            filter_ndr_events(records, reason_code="NOT_A_REAL_REASON")

        # Verify statistics math
        stats = generate_reason_statistics(records)
        self.assertEqual(stats.total_shipments, 3)
        self.assertEqual(stats.total_cod_amount, 800)
        self.assertEqual(stats.avg_cod_amount, 266.67)
        top = stats.by_reason[0]
        self.assertEqual(top.reason_code, NDRReasonCode.ADDRESS_ISSUE)
        self.assertEqual(top.count, 2)
        self.assertEqual(top.attempt_1_count, 1)
        self.assertEqual(top.attempt_2_plus_count, 1)
        self.assertEqual(top.total_cod_amount, 800)
        self.assertEqual(top.avg_cod_amount, 400.0)
        self.assertEqual(stats.by_brand, {"boAt": 2, "Plum": 1})
        self.assertEqual(stats.by_payment_mode, {"COD": 2, "PREPAID": 1})

    @unittest.skipUnless(REAL_DATASET_PATH.is_file(), "data/ndr_events.jsonl not present")
    def test_real_dataset_integrity_and_counts(self):
        before_hash = hashlib.sha256(REAL_DATASET_PATH.read_bytes()).hexdigest()

        store = NDRDatasetStore(REAL_DATASET_PATH)
        self.assertEqual(store.load_result.total_lines, 2000)
        self.assertEqual(store.load_result.valid_count, 2000)
        self.assertEqual(store.load_result.malformed_count, 0)
        self.assertEqual(store.load_result.duplicate_awb_count, 0)

        # Verify AWB lookup works on real record
        sample = store.get_by_awb("DLVSAMPLE100000")
        self.assertIsNotNone(sample)
        self.assertEqual(sample.ndr_id, "NDRSAMPLE00001")

        # Verify exact reason counts observed in the dataset
        stats = store.stats()
        counts_by_reason = {item.reason_code.value: item.count for item in stats.by_reason}
        self.assertEqual(
            counts_by_reason,
            {
                "CUSTOMER_NOT_REACHABLE": 757,
                "ADDRESS_ISSUE": 462,
                "FUTURE_DELIVERY_REQUESTED": 270,
                "CUSTOMER_REFUSED": 266,
                "COD_NOT_READY": 245,
            },
        )
        self.assertEqual(stats.by_payment_mode, {"COD": 2000})

        after_hash = hashlib.sha256(REAL_DATASET_PATH.read_bytes()).hexdigest()
        self.assertEqual(before_hash, after_hash, "Original dataset file must never be modified")


if __name__ == "__main__":
    unittest.main()
