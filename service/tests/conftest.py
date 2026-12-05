from copy import deepcopy

import pytest

VALID_CLASSIFICATION = {
    "doc_type": "invoice",
    "confidence": 0.95,
    "reason": "Invoice number, supplier, and amount due are present.",
}

VALID_EXTRACTION = {
    "doc_type": "invoice",
    "vendor_raw": "Acme Supplies, Inc.",
    "vendor": "Acme Supplies, Inc.",
    "invoice_number": "INV-2026-001",
    "issue_date": "2026-11-01",
    "due_date": "2026-11-30",
    "currency": "USD",
    "line_items": [
        {
            "description": "Consulting services",
            "quantity": 2.0,
            "unit_price": 150.0,
            "amount": 300.0,
            "confidence": 0.97,
        }
    ],
    "subtotal": 300.0,
    "tax": 30.0,
    "total_amount": 330.0,
    "confidence": {
        "vendor_raw": 0.99,
        "vendor": 0.98,
        "invoice_number": 0.99,
        "issue_date": 0.99,
        "due_date": 0.95,
        "currency": 0.99,
        "subtotal": 0.98,
        "tax": 0.96,
        "total_amount": 0.99,
    },
}

THRESHOLDS = {
    "doc_type": 0.9,
    "total": 0.9,
    "due_date": 0.85,
    "vendor": 0.85,
    "other": 0.5,
}


@pytest.fixture
def extraction() -> dict:
    return deepcopy(VALID_EXTRACTION)


@pytest.fixture
def classification() -> dict:
    return deepcopy(VALID_CLASSIFICATION)