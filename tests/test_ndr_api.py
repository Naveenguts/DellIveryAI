"""
Pytest tests for the NDR dataset processing service and FastAPI dev endpoints.

Preserves existing `tests/test_ndr_dataset_service.py` while adding focused
pytest coverage for:
- Listing with pagination (`offset`, `limit`)
- Non-PII substring search (`/api/v1/dev/ndrs/search`)
- Filtering by AWB, reason_code, brand, and payment_mode
- Summary statistics (`/api/v1/dev/ndrs/stats`)
- Reason categorisation (`/api/v1/dev/ndrs/by-reason`)
- Single-shipment AWB lookup and error handling (404, 422)
- Malformed JSONL records handled gracefully without crashing API requests
- No customer phone numbers or full street addresses in log output
- Original dataset SHA-256 unchanged
"""

import hashlib
import json
import logging
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.core.logging_config import PIIRedactionFilter, redact_phone_numbers
from app.main import app
from app.services.ndr_dataset_service import (
    NDRDatasetStore,
    get_ndr_dataset_store,
    search_ndr_events,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REAL_DATASET_PATH = PROJECT_ROOT / "data" / "ndr_events.jsonl"


def _sample_record(**overrides):
    record = {
        "ndr_id": "NDRPYTEST001",
        "awb": "DLVPYTEST1001",
        "brand": "boAt",
        "reason_code": "ADDRESS_ISSUE",
        "courier_remark": "Pincode mismatch",
        "attempt_no": 1,
        "attempted_at": "2026-12-14T09:30:00Z",
        "payment_mode": "COD",
        "cod_amount": 799,
        "customer": {
            "name": "Aarav Verma",
            "phone": "9876501234",
            "preferred_language": "hi",
        },
        "address": {
            "line1": "99, Secret Lane, Tower B",
            "city": "Pune",
            "pincode": "411001",
        },
        "items": [{"sku": "SKU900", "name": "Trimmer", "qty": 1}],
    }
    record.update(overrides)
    return record


@pytest.fixture()
def temp_store_client(tmp_path: Path):
    """Provide a FastAPI TestClient backed by an isolated temp JSONL dataset."""
    dataset_file = tmp_path / "ndr_temp.jsonl"
    lines = [
        json.dumps(
            _sample_record(
                ndr_id="NDR1",
                awb="AWB1001",
                brand="boAt",
                reason_code="ADDRESS_ISSUE",
                courier_remark="Pincode mismatch",
                cod_amount=400,
                address={"line1": "10, Private Road", "city": "Pune", "pincode": "411001"},
                customer={"name": "User One", "phone": "9111122223", "preferred_language": "en"},
            )
        ),
        '{"broken_json": "9998887776"',  # malformed JSON with phone digits
        json.dumps(["bad", "row"]),  # non-object JSON
        json.dumps(
            _sample_record(
                ndr_id="NDR2",
                awb="AWB1002",
                brand="Plum",
                reason_code="COD_NOT_READY",
                courier_remark="Customer did not have cash",
                attempt_no=2,
                cod_amount=600,
                address={"line1": "20, Hidden Street", "city": "Jaipur", "pincode": "302018"},
                customer={"name": "User Two", "phone": "9444455556", "preferred_language": "hi"},
            )
        ),
        json.dumps(
            _sample_record(
                ndr_id="NDR3",
                awb="AWB1003",
                brand="boAt",
                reason_code="CUSTOMER_REFUSED",
                courier_remark="Customer says not ordered",
                attempt_no=1,
                cod_amount=800,
                address={"line1": "30, Quiet Avenue", "city": "Chennai", "pincode": "600020"},
                customer={"name": "User Three", "phone": "9777788889", "preferred_language": "ta"},
            )
        ),
        # Duplicate AWB should be skipped without crashing
        json.dumps(_sample_record(ndr_id="NDR4", awb="awb1001", cod_amount=999)),
    ]
    dataset_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    store = NDRDatasetStore(dataset_file)
    app.dependency_overrides[get_ndr_dataset_store] = lambda: store
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture()
def real_client():
    """Provide a FastAPI TestClient wired to the real local `data/ndr_events.jsonl`."""
    if not REAL_DATASET_PATH.is_file():
        pytest.skip("data/ndr_events.jsonl not present")
    with TestClient(app) as client:
        yield client


def test_list_pagination_and_malformed_count(temp_store_client: TestClient):
    resp = temp_store_client.get("/api/v1/dev/ndrs?offset=1&limit=1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["data_source"] == "local_dev_dataset"
    assert body["total_matching"] == 3
    assert body["malformed_lines_skipped"] == 3
    assert body["offset"] == 1
    assert body["limit"] == 1
    assert len(body["items"]) == 1
    assert body["items"][0]["awb"] == "AWB1002"
    assert "X-Request-ID" in resp.headers


def test_list_filters(temp_store_client: TestClient):
    resp = temp_store_client.get(
        "/api/v1/dev/ndrs?brand=boat&reason_code=CUSTOMER_REFUSED&payment_mode=COD"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_matching"] == 1
    assert body["items"][0]["awb"] == "AWB1003"


def test_search_matches_non_pii_and_excludes_phone_and_line1(temp_store_client: TestClient):
    # Matches courier_remark (case-insensitive)
    r_remark = temp_store_client.get("/api/v1/dev/ndrs/search?q=not+ordered")
    assert r_remark.status_code == 200
    assert r_remark.json()["total_matching"] == 1
    assert r_remark.json()["items"][0]["awb"] == "AWB1003"

    # Matches city with pagination + brand filter
    r_city = temp_store_client.get("/api/v1/dev/ndrs/search?q=jaipur&brand=Plum")
    assert r_city.status_code == 200
    assert r_city.json()["total_matching"] == 1
    assert r_city.json()["items"][0]["awb"] == "AWB1002"

    # Must NOT search customer phone number or full street address
    r_phone = temp_store_client.get("/api/v1/dev/ndrs/search?q=9111122223")
    assert r_phone.status_code == 200
    assert r_phone.json()["total_matching"] == 0

    r_addr = temp_store_client.get("/api/v1/dev/ndrs/search?q=Hidden+Street")
    assert r_addr.status_code == 200
    assert r_addr.json()["total_matching"] == 0


def test_search_service_blank_query_returns_all(tmp_path: Path):
    dataset_file = tmp_path / "one.jsonl"
    dataset_file.write_text(json.dumps(_sample_record()) + "\n", encoding="utf-8")
    store = NDRDatasetStore(dataset_file)
    assert len(search_ndr_events(store.records, "   ")) == 1


def test_stats_and_by_reason_endpoints(temp_store_client: TestClient):
    stats_resp = temp_store_client.get("/api/v1/dev/ndrs/stats")
    assert stats_resp.status_code == 200
    stats_body = stats_resp.json()
    assert stats_body["data_source"] == "local_dev_dataset"
    assert stats_body["malformed_lines_skipped"] == 3
    assert stats_body["stats"]["total_shipments"] == 3
    assert stats_body["stats"]["total_cod_amount"] == 1800
    assert stats_body["stats"]["by_brand"] == {"boAt": 2, "Plum": 1}

    grouped_resp = temp_store_client.get("/api/v1/dev/ndrs/by-reason?limit_per_reason=1")
    assert grouped_resp.status_code == 200
    grouped_body = grouped_resp.json()
    assert grouped_body["counts"]["ADDRESS_ISSUE"] == 1
    assert grouped_body["counts"]["COD_NOT_READY"] == 1
    assert grouped_body["counts"]["CUSTOMER_REFUSED"] == 1
    assert grouped_body["counts"]["CUSTOMER_NOT_REACHABLE"] == 0
    assert grouped_body["counts"]["FUTURE_DELIVERY_REQUESTED"] == 0


def test_awb_lookup_and_error_responses(temp_store_client: TestClient):
    ok_resp = temp_store_client.get("/api/v1/dev/ndrs/awb1002")
    assert ok_resp.status_code == 200
    assert ok_resp.json()["brand"] == "Plum"

    not_found = temp_store_client.get("/api/v1/dev/ndrs/DOES_NOT_EXIST")
    assert not_found.status_code == 404
    assert not_found.json()["error"]["code"] == "NOT_FOUND"

    bad_reason = temp_store_client.get("/api/v1/dev/ndrs?reason_code=INVALID_CODE")
    assert bad_reason.status_code == 422
    assert bad_reason.json()["error"]["code"] == "VALIDATION_FAILED"


def test_no_pii_in_logs_and_redaction_filter(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    dataset_file = tmp_path / "pii_check.jsonl"
    dataset_file.write_text(
        json.dumps(_sample_record()) + "\n"
        + '{"phone":"9876501234","line1":"99, Secret Lane, Tower B", broken\n',
        encoding="utf-8",
    )

    with caplog.at_level(logging.INFO):
        NDRDatasetStore(dataset_file)

    assert "9876501234" not in caplog.text
    assert "Secret Lane" not in caplog.text

    # Verify logging filter masks standalone 10-digit phone numbers while preserving AWBs
    assert redact_phone_numbers("call 9876543210 for DLVSAMPLE100000") == (
        "call [REDACTED_PHONE] for DLVSAMPLE100000"
    )
    assert redact_phone_numbers("num +91 9876543210") == "num [REDACTED_PHONE]"

    flt = PIIRedactionFilter()
    rec = logging.LogRecord("test", logging.INFO, "", 0, "phone=%s", ("9876543210",), None)
    assert flt.filter(rec) is True
    assert "9876543210" not in rec.getMessage()
    assert "[REDACTED_PHONE]" in rec.getMessage()


def test_real_dataset_api_and_file_unchanged(real_client: TestClient):
    before_hash = hashlib.sha256(REAL_DATASET_PATH.read_bytes()).hexdigest()

    list_resp = real_client.get("/api/v1/dev/ndrs?offset=0&limit=5")
    assert list_resp.status_code == 200
    assert list_resp.json()["total_matching"] == 2000
    assert len(list_resp.json()["items"]) == 5

    stats_resp = real_client.get("/api/v1/dev/ndrs/stats")
    assert stats_resp.status_code == 200
    assert stats_resp.json()["stats"]["total_shipments"] == 2000

    search_resp = real_client.get("/api/v1/dev/ndrs/search?q=pincode&limit=10")
    assert search_resp.status_code == 200
    assert search_resp.json()["total_matching"] == 176
    assert len(search_resp.json()["items"]) == 10

    after_hash = hashlib.sha256(REAL_DATASET_PATH.read_bytes()).hexdigest()
    assert before_hash == after_hash
