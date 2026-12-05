from app.validation import normalize_invoice_number_key, normalize_vendor_id, validate_document
from tests.conftest import THRESHOLDS


def test_tax_null_is_treated_as_zero_in_arithmetic(extraction, classification) -> None:
    extraction["tax"] = None
    extraction["confidence"]["tax"] = 0.0
    extraction["total_amount"] = 300.0

    result = validate_document(classification, extraction, THRESHOLDS)

    assert result["ok"] is True
    assert result["checks"]["arithmetic"] == "pass"
    assert result["normalized"]["tax_minor"] is None


def test_due_date_null_skips_its_confidence_gate(extraction, classification) -> None:
    extraction["due_date"] = None
    extraction["confidence"]["due_date"] = 0.0

    result = validate_document(classification, extraction, THRESHOLDS)

    assert result["ok"] is True
    assert result["checks"]["confidence"] == "pass"


def test_human_edits_exempt_confidence_only(extraction, classification) -> None:
    extraction["confidence"]["total_amount"] = 0.1

    accepted = validate_document(
        classification,
        extraction,
        THRESHOLDS,
        human_edits=["total_amount"],
    )
    assert accepted["ok"] is True

    extraction["total_amount"] = 331.0
    rejected = validate_document(
        classification,
        extraction,
        THRESHOLDS,
        human_edits=["total_amount"],
    )
    assert rejected["ok"] is False
    assert "arithmetic_mismatch" in rejected["reason_codes"]


def test_line_amount_uses_integer_product_and_half_up(extraction, classification) -> None:
    extraction["line_items"] = [
        {
            "description": "Boundary item",
            "quantity": 0.5,
            "unit_price": 0.01,
            "amount": 0.01,
            "confidence": 0.99,
        }
    ]
    extraction["subtotal"] = 0.01
    extraction["tax"] = None
    extraction["total_amount"] = 0.01
    extraction["confidence"]["subtotal"] = 0.99
    extraction["confidence"]["tax"] = 0.0
    extraction["confidence"]["total_amount"] = 0.99

    result = validate_document(classification, extraction, THRESHOLDS)

    assert result["checks"]["arithmetic"] == "pass"
    assert result["normalized"]["line_items"][0]["quantity_scaled"] == 5_000
    assert result["normalized"]["line_items"][0]["unit_price_minor"] == 1
    assert result["normalized"]["line_items"][0]["amount_minor"] == 1


def test_line_amount_mismatch_reports_the_amount_field(extraction, classification) -> None:
    extraction["line_items"][0]["amount"] = 301.0
    extraction["subtotal"] = 301.0
    extraction["total_amount"] = 331.0

    result = validate_document(classification, extraction, THRESHOLDS)

    assert result["ok"] is False
    assert result["checks"]["arithmetic"] == "fail"
    assert result["checks"]["confidence"] == "skip"
    assert "line_items[0].amount" in result["problem_fields"]


def test_schema_failure_stops_later_checks(extraction, classification) -> None:
    del extraction["vendor"]

    result = validate_document(classification, extraction, THRESHOLDS)

    assert result["checks"] == {
        "schema": "fail",
        "classification": "skip",
        "arithmetic": "skip",
        "confidence": "skip",
    }
    assert result["reason_codes"] == ["schema_failed"]
    assert result["normalized"] is None


def test_non_invoice_classification_is_reported(extraction, classification) -> None:
    classification["doc_type"] = "not_invoice"

    result = validate_document(classification, extraction, THRESHOLDS)

    assert result["checks"]["classification"] == "fail"
    assert result["reason_codes"] == ["non_invoice"]


def test_unknown_classification_is_reported(extraction, classification) -> None:
    classification["doc_type"] = "unknown"

    result = validate_document(classification, extraction, THRESHOLDS)

    assert result["reason_codes"] == ["classification_unknown"]


def test_low_classification_confidence_is_reported(extraction, classification) -> None:
    classification["confidence"] = 0.1

    result = validate_document(classification, extraction, THRESHOLDS)

    assert result["checks"]["confidence"] == "fail"
    assert result["reason_codes"] == ["classification_low_confidence"]
    assert result["problem_fields"] == ["doc_type"]


def test_currency_unknown_stops_arithmetic(extraction, classification) -> None:
    extraction["currency"] = "ZZZ"

    result = validate_document(classification, extraction, THRESHOLDS)

    assert result["checks"]["arithmetic"] == "fail"
    assert result["reason_codes"] == ["currency_unknown"]
    assert result["problem_fields"] == ["currency"]


def test_normalized_output_contains_minor_units_and_keys(extraction, classification) -> None:
    result = validate_document(classification, extraction, THRESHOLDS)
    normalized = result["normalized"]

    assert normalized == {
        "vendor_id": "acme-supplies-inc",
        "invoice_number_key": "INV2026001",
        "currency": "USD",
        "subtotal_minor": 30_000,
        "tax_minor": 3_000,
        "total_amount_minor": 33_000,
        "line_items": [
            {
                "quantity_scaled": 20_000,
                "unit_price_minor": 15_000,
                "amount_minor": 30_000,
            }
        ],
    }


def test_normalizers_follow_spec() -> None:
    assert normalize_vendor_id("  Acme / Supplies № 1  ") == "acme-supplies-no-1"
    assert normalize_invoice_number_key(" inv / 2026-001 # ") == "INV2026001"