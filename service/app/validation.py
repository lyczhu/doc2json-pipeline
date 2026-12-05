from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from app.money import (
    CurrencyTable,
    get_currency_table,
    line_amount_minor,
    to_minor,
    to_scaled_quantity,
)

SCHEMA_DIR = Path(__file__).resolve().parents[2] / "schemas"
GATED_FIELDS = {"due_date", "vendor", "total_amount"}


@lru_cache(maxsize=1)
def _invoice_validator() -> Draft202012Validator:
    schema = json.loads((SCHEMA_DIR / "invoice.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _format_path(parts: Any) -> str:
    result = ""
    for part in parts:
        if isinstance(part, int):
            result += f"[{part}]"
        else:
            result = f"{result}.{part}" if result else str(part)
    return result


def _schema_problem_fields(errors: list[Any]) -> list[str]:
    fields: list[str] = []
    for error in errors:
        base = _format_path(error.absolute_path)
        if error.validator == "required":
            match = re.search(r"'([^']+)' is a required property", error.message)
            if match:
                missing = match.group(1)
                fields.append(f"{base}.{missing}" if base else missing)
                continue
        fields.append(base or "$")
    return list(dict.fromkeys(fields))


def _is_non_empty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def _line_item_exempt(index: int, human_edits: set[str]) -> bool:
    prefix = f"line_items[{index}]"
    return any(path == prefix or path.startswith(f"{prefix}.") for path in human_edits)


def normalize_vendor_id(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).lower()
    converted = "".join(character if character.isalnum() else "-" for character in normalized)
    return re.sub(r"-+", "-", converted).strip("-")


def normalize_invoice_number_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    stripped = "".join(
        character
        for character in normalized
        if not character.isspace() and character not in "-/._#№"
    )
    return stripped.upper()


def _normalized_payload(
    extraction: dict[str, Any],
    currency_table: CurrencyTable,
) -> dict[str, Any]:
    currency = extraction["currency"]
    exponent = currency_table.exponent(currency)
    line_items = []
    for item in extraction["line_items"]:
        line_items.append(
            {
                "quantity_scaled": to_scaled_quantity(item["quantity"]),
                "unit_price_minor": (
                    to_minor(item["unit_price"], exponent) if exponent is not None else None
                ),
                "amount_minor": (
                    to_minor(item["amount"], exponent) if exponent is not None else None
                ),
            }
        )

    return {
        "vendor_id": normalize_vendor_id(extraction["vendor"]),
        "invoice_number_key": normalize_invoice_number_key(extraction["invoice_number"]),
        "currency": currency,
        "subtotal_minor": (
            to_minor(extraction["subtotal"], exponent) if exponent is not None else None
        ),
        "tax_minor": (
            to_minor(extraction["tax"], exponent)
            if exponent is not None and extraction["tax"] is not None
            else None
        ),
        "total_amount_minor": (
            to_minor(extraction["total_amount"], exponent) if exponent is not None else None
        ),
        "line_items": line_items,
    }


def _arithmetic_problems(
    extraction: dict[str, Any],
    exponent: int,
) -> tuple[list[str], dict[str, Any]]:
    normalized = _normalized_payload(extraction, get_currency_table())
    problems: list[str] = []

    for index, item in enumerate(extraction["line_items"]):
        expected = line_amount_minor(
            normalized["line_items"][index]["quantity_scaled"],
            normalized["line_items"][index]["unit_price_minor"],
        )
        if expected != normalized["line_items"][index]["amount_minor"]:
            problems.append(f"line_items[{index}].amount")

    line_sum = sum(item["amount_minor"] for item in normalized["line_items"])
    subtotal = normalized["subtotal_minor"]
    if line_sum != subtotal:
        problems.append("subtotal")

    tax = normalized["tax_minor"] or 0
    total = normalized["total_amount_minor"]
    if subtotal + tax != total:
        problems.append("total_amount")
        if extraction["tax"] is not None:
            problems.append("tax")

    return problems, normalized


def _confidence_problems(
    classification: dict[str, Any],
    extraction: dict[str, Any],
    thresholds: dict[str, float],
    human_edits: set[str],
) -> tuple[list[str], list[str]]:
    reasons: list[str] = []
    fields: list[str] = []
    confidence = extraction["confidence"]

    if classification["confidence"] < thresholds["doc_type"]:
        reasons.append("classification_low_confidence")
        fields.append("doc_type")

    if (
        "total_amount" not in human_edits
        and confidence["total_amount"] < thresholds["total"]
    ):
        reasons.append("low_confidence")
        fields.append("total_amount")

    if (
        extraction["due_date"] is not None
        and "due_date" not in human_edits
        and confidence["due_date"] < thresholds["due_date"]
    ):
        reasons.append("low_confidence")
        fields.append("due_date")

    if (
        _is_non_empty(extraction["vendor"])
        and "vendor" not in human_edits
        and confidence["vendor"] < thresholds["vendor"]
    ):
        reasons.append("low_confidence")
        fields.append("vendor")

    for field, score in confidence.items():
        if field in GATED_FIELDS or field in human_edits:
            continue
        if not _is_non_empty(extraction.get(field)):
            continue
        if score < thresholds["other"]:
            reasons.append("low_confidence")
            fields.append(field)

    for index, item in enumerate(extraction["line_items"]):
        if _line_item_exempt(index, human_edits):
            continue
        if item["confidence"] < thresholds["other"]:
            reasons.append("low_confidence")
            fields.append(f"line_items[{index}].confidence")

    return list(dict.fromkeys(reasons)), list(dict.fromkeys(fields))


def validate_document(
    classification: dict[str, Any],
    extraction: dict[str, Any],
    thresholds: dict[str, float],
    human_edits: list[str] | None = None,
) -> dict[str, Any]:
    checks = {
        "schema": "pass",
        "classification": "pass",
        "arithmetic": "pass",
        "confidence": "pass",
    }
    reasons: list[str] = []
    fields: list[str] = []

    errors = sorted(
        _invoice_validator().iter_errors(extraction),
        key=lambda error: error.json_path,
    )
    if errors:
        checks.update(
            {
                "schema": "fail",
                "classification": "skip",
                "arithmetic": "skip",
                "confidence": "skip",
            }
        )
        return {
            "ok": False,
            "checks": checks,
            "reason_codes": ["schema_failed"],
            "problem_fields": _schema_problem_fields(errors),
            "normalized": None,
        }

    normalized = _normalized_payload(extraction, get_currency_table())

    classified_type = classification["doc_type"]
    if classified_type == "not_invoice":
        reasons.append("non_invoice")
    elif classified_type == "unknown":
        reasons.append("classification_unknown")
    elif classified_type != "invoice" or extraction["doc_type"] != classified_type:
        reasons.append("classification_mismatch")

    if reasons:
        checks.update({"classification": "fail", "arithmetic": "skip", "confidence": "skip"})
        return {
            "ok": False,
            "checks": checks,
            "reason_codes": reasons,
            "problem_fields": ["doc_type"],
            "normalized": normalized,
        }

    exponent = get_currency_table().exponent(extraction["currency"])
    if exponent is None:
        checks.update({"arithmetic": "fail", "confidence": "skip"})
        return {
            "ok": False,
            "checks": checks,
            "reason_codes": ["currency_unknown"],
            "problem_fields": ["currency"],
            "normalized": normalized,
        }

    arithmetic_fields, normalized = _arithmetic_problems(extraction, exponent)
    if arithmetic_fields:
        checks.update({"arithmetic": "fail", "confidence": "skip"})
        return {
            "ok": False,
            "checks": checks,
            "reason_codes": ["arithmetic_mismatch"],
            "problem_fields": arithmetic_fields,
            "normalized": normalized,
        }

    confidence_reasons, confidence_fields = _confidence_problems(
        classification,
        extraction,
        thresholds,
        set(human_edits or []),
    )
    if confidence_reasons:
        checks["confidence"] = "fail"
        reasons.extend(confidence_reasons)
        fields.extend(confidence_fields)

    return {
        "ok": not reasons,
        "checks": checks,
        "reason_codes": reasons,
        "problem_fields": fields,
        "normalized": normalized,
    }