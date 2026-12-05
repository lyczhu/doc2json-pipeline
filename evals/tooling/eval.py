#!/usr/bin/env python3
"""Score the evaluation webhook against evals/samples/ and evals/ground_truth/.

Two domains:

- Field domain (every sample whose ground truth carries ``fields``): key-cell
  errors and full-field micro-F1 against the ground truth.
- behavior domain (all samples): expected route (``invoices`` / ``review``)
  and expected reason code.

``--replay`` scores recorded webhook bodies instead of calling the workflow, so
the scoring, the report and the exit code can be exercised without a model key.

Exit codes: 0 = every gate passed, 1 = a gate failed, 2 = setup problem.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pymupdf
from jsonschema import Draft202012Validator, FormatChecker
from pypdf import PdfReader

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICE_ROOT = REPO_ROOT / "service"
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.money import CurrencyTable, to_minor, to_scaled_quantity  # noqa: E402

SCALAR_FIELDS = (
    "doc_type",
    "vendor_raw",
    "vendor",
    "invoice_number",
    "issue_date",
    "due_date",
    "currency",
    "subtotal",
    "tax",
    "total_amount",
)
KEY_FIELDS = ("vendor", "invoice_number", "currency", "total_amount")
LINE_FIELDS = ("description", "quantity", "unit_price", "amount")
DATE_FIELDS = {"issue_date", "due_date"}
MONEY_FIELDS = {"subtotal", "tax", "total_amount", "unit_price", "amount"}
QUANTITY_FIELDS = {"quantity"}
CHECK_KEYS = ("schema", "classification", "arithmetic", "confidence")
# Upstream provider failures: the same sample can succeed on a second attempt. A
# business verdict (arithmetic_mismatch) or a permanent one (unsupported_document)
# must stay terminal, otherwise the retry would hide the failure.
RETRYABLE_WORKFLOW_ERRORS = frozenset({"ocr_failed", "llm_failed"})

KEY_CELL_BUDGET = 1

# Numeric tokens keep thousands separators and decimals, so "1,234.00" is one
# token: comparing pypdf's output against the visible page then needs no fuzzy
# number parsing.
_NUMBER_RE = re.compile(r"\d[\d,.\-]*\d|\d")

TARGET_MICRO_F1 = 0.95
ERROR_BUDGET = 0.05
Z_95 = 1.96

HASHED_FILES = (
    "prompts/*.md",
    "schemas/invoice.schema.json",
    "schemas/document_classification.schema.json",
    "workflows/03-invoice-eval.v1.json",
    "config/currency_exponents.json",
)

CURRENCIES = CurrencyTable.load(REPO_ROOT / "config" / "currency_exponents.json")


# --- cell level -------------------------------------------------------------


@dataclass(frozen=True)
class Cell:
    path: str
    field: str
    expected: Any
    actual: Any
    predicted: bool
    correct: bool
    is_extra: bool = False


def normalize_description(value: Any) -> str:
    """NFKC, case-fold, drop punctuation and currency symbols, squeeze spaces."""
    text = unicodedata.normalize("NFKC", str(value)).casefold()
    cleaned = "".join(ch if ch.isalnum() or ch.isspace() else " " for ch in text)
    return " ".join(cleaned.split())


def _iso_day(value: Any) -> str | None:
    candidate = str(value).strip()[:10]
    try:
        return date.fromisoformat(candidate).isoformat()
    except ValueError:
        return None


def _money_equal(expected: Any, actual: Any, exponent: int) -> bool:
    try:
        return to_minor(expected, exponent) == to_minor(actual, exponent)
    except (ArithmeticError, TypeError, ValueError):
        return False


def compare_scalar(field_name: str, expected: Any, actual: Any, exponent: int) -> bool:
    if expected is None or actual is None:
        return expected is None and actual is None
    if field_name in DATE_FIELDS:
        expected_day = _iso_day(expected)
        return expected_day is not None and expected_day == _iso_day(actual)
    if field_name in MONEY_FIELDS:
        return _money_equal(expected, actual, exponent)
    if field_name in QUANTITY_FIELDS:
        try:
            return to_scaled_quantity(expected) == to_scaled_quantity(actual)
        except (ArithmeticError, TypeError, ValueError):
            return False
    return str(expected).strip() == str(actual).strip()


def compare_description(expected: Any, actual: Any) -> bool:
    return normalize_description(expected) == normalize_description(actual)


def _line_cell_correct(field_name: str, expected: Any, actual: Any, exponent: int) -> bool:
    if field_name == "description":
        return compare_description(expected, actual)
    return compare_scalar(field_name, expected, actual, exponent)


# --- line item alignment ----------------------------------------------------


def _hungarian(cost: list[list[int]]) -> list[tuple[int, int]]:
    """Minimum-cost assignment for a rectangular matrix (e-maxx, O(n^3))."""
    rows = len(cost)
    cols = len(cost[0]) if rows else 0
    if not rows or not cols:
        return []

    size = max(rows, cols)
    dummy = 10**6
    matrix = [
        [cost[i][j] if i < rows and j < cols else dummy for j in range(size)]
        for i in range(size)
    ]

    u = [0] * (size + 1)
    v = [0] * (size + 1)
    p = [0] * (size + 1)
    way = [0] * (size + 1)
    inf = 10**12

    for i in range(1, size + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (size + 1)
        used = [False] * (size + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = inf
            j1 = 0
            for j in range(1, size + 1):
                if used[j]:
                    continue
                current = matrix[i0 - 1][j - 1] - u[i0] - v[j]
                if current < minv[j]:
                    minv[j] = current
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(size + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    pairs: list[tuple[int, int]] = []
    for j in range(1, size + 1):
        row = p[j] - 1
        col = j - 1
        if 0 <= row < rows and 0 <= col < cols:
            pairs.append((row, col))
    return pairs


def align_line_items(
    expected: list[dict], predicted: list[dict], exponent: int
) -> list[tuple[int | None, int | None]]:
    """One-to-one alignment that minimises mismatched cells over the four fields."""
    if expected and predicted:
        cost = [
            [
                sum(
                    0 if _line_cell_correct(name, row.get(name), col.get(name), exponent) else 1
                    for name in LINE_FIELDS
                )
                for col in predicted
            ]
            for row in expected
        ]
        pairs: list[tuple[int | None, int | None]] = [
            (row, col) for row, col in _hungarian(cost)
        ]
        used_rows = {row for row, _ in pairs}
        used_cols = {col for _, col in pairs}
        pairs.extend((index, None) for index in range(len(expected)) if index not in used_rows)
        pairs.extend((None, index) for index in range(len(predicted)) if index not in used_cols)
        return pairs
    return [(index, None) for index in range(len(expected))] + [
        (None, index) for index in range(len(predicted))
    ]


# --- scoring ----------------------------------------------------------------


def score_fields(expected: dict, predicted: dict, exponent: int | None = None) -> tuple[Cell, ...]:
    if exponent is None:
        currency = expected.get("currency")
        exponent = CURRENCIES.exponent(currency) if isinstance(currency, str) else None
    if exponent is None:
        raise ValueError(f"unknown currency in ground truth: {expected.get('currency')!r}")

    cells: list[Cell] = []
    for name in SCALAR_FIELDS:
        expected_value = expected.get(name)
        actual_value = predicted.get(name)
        cells.append(
            Cell(
                path=name,
                field=name,
                expected=expected_value,
                actual=actual_value,
                predicted=name in predicted,
                correct=compare_scalar(name, expected_value, actual_value, exponent),
            )
        )

    expected_lines = expected.get("line_items") or []
    predicted_lines = predicted.get("line_items") or []
    for row, col in align_line_items(expected_lines, predicted_lines, exponent):
        if row is None:
            line = predicted_lines[col]
            for name in LINE_FIELDS:
                cells.append(
                    Cell(
                        path=f"line_items[extra:{col}].{name}",
                        field=f"line_items.{name}",
                        expected=None,
                        actual=line.get(name),
                        predicted=True,
                        correct=False,
                        is_extra=True,
                    )
                )
            continue
        line = expected_lines[row]
        actual_line = predicted_lines[col] if col is not None else {}
        for name in LINE_FIELDS:
            expected_value = line.get(name)
            actual_value = actual_line.get(name)
            cells.append(
                Cell(
                    path=f"line_items[{row}].{name}",
                    field=f"line_items.{name}",
                    expected=expected_value,
                    actual=actual_value,
                    predicted=col is not None,
                    correct=col is not None
                    and _line_cell_correct(name, expected_value, actual_value, exponent),
                )
            )
    return tuple(cells)


def micro_f1(cells: tuple[Cell, ...] | list[Cell]) -> float:
    if not cells:
        return 0.0
    true_positive = sum(1 for cell in cells if cell.correct)
    predicted = sum(1 for cell in cells if cell.predicted)
    expected = sum(1 for cell in cells if not cell.is_extra)
    denominator = predicted + expected
    return 2 * true_positive / denominator if denominator else 0.0


def wilson_interval(errors: int, total: int, z: float = Z_95) -> tuple[float, float]:
    if total <= 0:
        return (0.0, 0.0)
    ratio = errors / total
    denominator = 1 + z * z / total
    centre = (ratio + z * z / (2 * total)) / denominator
    margin = z * ((ratio * (1 - ratio) / total + z * z / (4 * total * total)) ** 0.5) / denominator
    return (max(0.0, centre - margin), min(1.0, centre + margin))


def derive_route(response: dict) -> str | None:
    if response.get("error"):
        return None
    validation = response.get("validation") or {}
    checks = [validation.get(key, "skip") for key in CHECK_KEYS]
    if "fail" in checks:
        return "review"
    classification = response.get("classification") or {}
    return "invoices" if classification.get("doc_type") == "invoice" else "review"


def derive_reasons(response: dict) -> tuple[str, ...]:
    validation = response.get("validation") or {}
    return tuple(str(code) for code in validation.get("reason_codes") or [])


@dataclass(frozen=True)
class SampleScore:
    sample_id: str
    kind: str
    sha256: str
    degradation: Any
    route_expected: str
    route_actual: str | None
    reason_expected: str | None
    reasons_actual: tuple[str, ...]
    behavior_ok: bool
    cells: tuple[Cell, ...]
    error: str | None
    latency_ms: int | None
    versions: dict | None = field(default=None)


def _response_error(gt: dict, response: dict) -> str | None:
    if response.get("sample_id") and response["sample_id"] != gt["sample_id"]:
        return "sample_id_mismatch"
    if response.get("error"):
        return str(response["error"])
    versions = response.get("versions")
    if not isinstance(versions, dict) or not versions:
        return "missing_versions"
    return None


def score_sample(
    gt: dict,
    response: dict | None,
    *,
    sha256: str = "",
    latency_ms: int | None = None,
    error: str | None = None,
) -> SampleScore:
    base = dict(
        sample_id=gt["sample_id"],
        kind=gt.get("kind", ""),
        sha256=sha256,
        degradation=gt.get("degradation"),
        route_expected=gt["expected_route"],
        reason_expected=gt.get("expected_reason_code"),
    )

    if response is None:
        return SampleScore(
            **base,
            route_actual=None,
            reasons_actual=(),
            behavior_ok=False,
            cells=(),
            error=error or "missing_response",
            latency_ms=latency_ms,
        )

    failure = error or _response_error(gt, response)
    if failure:
        return SampleScore(
            **base,
            route_actual=None,
            reasons_actual=(),
            behavior_ok=False,
            cells=(),
            error=failure,
            latency_ms=latency_ms if latency_ms is not None else response.get("latency_ms"),
            versions=response.get("versions") if isinstance(response.get("versions"), dict) else None,
        )

    fields = gt.get("fields")
    cells = score_fields(fields, response.get("extraction") or {}) if fields else ()
    route_actual = derive_route(response)
    reasons_actual = derive_reasons(response)

    if gt["expected_route"] == "invoices":
        behavior_ok = route_actual == "invoices" and not reasons_actual
    else:
        expected_reason = gt.get("expected_reason_code")
        behavior_ok = route_actual == "review" and (
            expected_reason is None or expected_reason in reasons_actual
        )

    return SampleScore(
        **base,
        route_actual=route_actual,
        reasons_actual=reasons_actual,
        behavior_ok=behavior_ok,
        cells=cells,
        error=None,
        latency_ms=latency_ms if latency_ms is not None else response.get("latency_ms"),
        versions=response.get("versions"),
    )


# --- text layer -------------------------------------------------------------


@dataclass(frozen=True)
class TextLayerDiagnostics:
    """What the text layer does to a page, measured without calling the model."""

    sample_id: str
    pages: int
    chars: int
    merged_field_lines: int
    merged_example: str | None
    hidden_numbers: int
    hidden_example: str | None


def _numeric_tokens(text: str) -> set[str]:
    return set(_NUMBER_RE.findall(text))


def diagnose_text_layer(
    path: Path,
    expected: dict[str, str | None] | None = None,
) -> TextLayerDiagnostics:
    """Measure the two pypdf limits on one PDF.

    ``merged_field_lines`` counts extracted lines that hold both the vendor name
    and the invoice number: a y-merging extractor glues two same-baseline columns
    into one string, and this is the only place §10 names as the cost.
    ``hidden_numbers`` counts numeric tokens pypdf returns that the visible page
    does not contain — the values outside the crop box that still reach the model.
    """
    document = pymupdf.open(path)
    extracted = "".join((page.extract_text() or "") for page in PdfReader(str(path)).pages)
    visible = "".join(page.get_text("text") for page in document)

    hidden = sorted(_numeric_tokens(extracted) - _numeric_tokens(visible))
    # Prefer a decimal token: on a cropped page the missing amounts are the point.
    decimals = [token for token in hidden if "." in token]
    hidden_example = max(decimals or hidden, key=len) if hidden else None

    merged_field_lines = 0
    merged_example: str | None = None
    vendor = (expected or {}).get("vendor_raw")
    invoice_number = (expected or {}).get("invoice_number")
    if vendor and invoice_number:
        for line in extracted.splitlines():
            if vendor in line and invoice_number in line:
                merged_field_lines += 1
                merged_example = merged_example or line.strip()[:90]

    return TextLayerDiagnostics(
        sample_id=path.stem,
        pages=document.page_count,
        chars=len(extracted.strip()),
        merged_field_lines=merged_field_lines,
        merged_example=merged_example,
        hidden_numbers=len(hidden),
        hidden_example=hidden_example,
    )


# --- transport --------------------------------------------------------------


@dataclass(frozen=True)
class FetchResult:
    body: dict | None
    error: str | None
    attempts: int
    elapsed_ms: int


def build_payload(
    content: bytes,
    filename: str,
    *,
    prompt_version: str,
    schema_version: str,
) -> dict:
    return {
        "sample_id": Path(filename).stem,
        "filename": filename,
        "content_base64": base64.b64encode(content).decode("ascii"),
        "prompt_version": prompt_version,
        "schema_version": schema_version,
    }


def fetch_sample(
    url: str,
    payload: dict,
    *,
    timeout: float,
    retries: int,
    backoff: float,
) -> FetchResult:
    started = time.monotonic()
    attempts = 0
    last_error = "request_failed"

    with httpx.Client(timeout=timeout) as client:
        while attempts <= max(0, retries):
            attempts += 1
            try:
                response = client.post(url, json=payload)
            except httpx.TimeoutException:
                last_error = "timeout"
            except httpx.HTTPError:
                last_error = "transport_error"
            else:
                status = response.status_code
                if status == 200:
                    try:
                        body = response.json()
                    except ValueError:
                        last_error = "invalid_json"
                    else:
                        if isinstance(body, dict):
                            workflow_error = str(body.get("error") or "")
                            if workflow_error in RETRYABLE_WORKFLOW_ERRORS:
                                last_error = workflow_error
                            else:
                                return FetchResult(
                                    body, None, attempts, int((time.monotonic() - started) * 1000)
                                )
                        else:
                            last_error = "invalid_json"
                elif status == 429 or status >= 500:
                    last_error = f"http_{status}"
                else:
                    return FetchResult(
                        None, f"http_{status}", attempts, int((time.monotonic() - started) * 1000)
                    )
            if backoff and attempts <= max(0, retries):
                time.sleep(backoff * 2 ** (attempts - 1))

    return FetchResult(None, last_error, attempts, int((time.monotonic() - started) * 1000))


# --- run --------------------------------------------------------------------


@dataclass(frozen=True)
class Stats:
    total: int
    errors: int
    error_rate: float
    field_samples: int
    cells: tuple[Cell, ...]
    key_errors: int
    micro_f1: float
    field_errors: int
    field_ci: tuple[float, float]
    behavior_total: int
    behavior_ok: int
    versions: tuple[dict, ...]
    failures: tuple[str, ...]
    passed: bool


def judge(scores: tuple[SampleScore, ...]) -> Stats:
    total = len(scores)
    scored = [score for score in scores if score.error is None]
    errors = total - len(scored)
    error_rate = errors / total if total else 1.0

    field_scores = [score for score in scored if score.cells]
    cells = tuple(cell for score in field_scores for cell in score.cells)
    key_errors = sum(
        1 for cell in cells if not cell.correct and cell.path in KEY_FIELDS and not cell.is_extra
    )
    score_f1 = micro_f1(cells)
    field_errors = sum(1 for cell in cells if not cell.correct)
    field_ci = wilson_interval(field_errors, len(cells))

    behavior_total = len(scored)
    behavior_ok = sum(1 for score in scored if score.behavior_ok)

    versions: list[dict] = []
    for score in scored:
        if score.versions and score.versions not in versions:
            versions.append(score.versions)

    failures: list[str] = []
    if error_rate > ERROR_BUDGET:
        failures.append(f"error rate {error_rate:.1%} exceeds {ERROR_BUDGET:.0%}")
    if key_errors > KEY_CELL_BUDGET:
        failures.append(f"{key_errors} key cell errors exceed the budget of {KEY_CELL_BUDGET}")
    if score_f1 < TARGET_MICRO_F1:
        failures.append(f"micro-F1 {score_f1:.3f} is below {TARGET_MICRO_F1:.2f}")
    if behavior_ok != behavior_total:
        failures.append(f"{behavior_total - behavior_ok} of {behavior_total} behavior checks failed")
    if len(versions) > 1:
        failures.append(f"{len(versions)} different version sets were reported")

    return Stats(
        total=total,
        errors=errors,
        error_rate=error_rate,
        field_samples=len(field_scores),
        cells=cells,
        key_errors=key_errors,
        micro_f1=score_f1,
        field_errors=field_errors,
        field_ci=field_ci,
        behavior_total=behavior_total,
        behavior_ok=behavior_ok,
        versions=tuple(versions),
        failures=tuple(failures),
        passed=not failures,
    )


def _markdown_table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return "\n".join(lines)


def _field_table(cells: tuple[Cell, ...]) -> str:
    names = sorted({cell.field for cell in cells})
    rows: list[list[str]] = []
    for name in names:
        group = [cell for cell in cells if cell.field == name]
        correct = sum(1 for cell in group if cell.correct)
        predicted = sum(1 for cell in group if cell.predicted)
        expected = sum(1 for cell in group if not cell.is_extra)
        errors = sum(1 for cell in group if not cell.correct)
        precision = correct / predicted if predicted else 0.0
        recall = correct / expected if expected else 0.0
        f1 = 2 * correct / (predicted + expected) if predicted + expected else 0.0
        low, high = wilson_interval(errors, len(group))
        rows.append(
            [
                f"`{name}`",
                str(correct),
                str(expected),
                str(predicted),
                str(errors),
                f"{precision:.3f}",
                f"{recall:.3f}",
                f"{f1:.3f}",
                f"[{low:.1%}, {high:.1%}]",
            ]
        )
    return _markdown_table(
        [
            "field",
            "correct",
            "expected",
            "predicted",
            "errors",
            "precision",
            "recall",
            "F1",
            "error 95% CI",
        ],
        rows,
    )


def render_report(
    scores: tuple[SampleScore, ...],
    stats: Stats,
    *,
    model: str,
    webhook: str,
    hashes: dict[str, str],
    diagnostics: tuple[TextLayerDiagnostics, ...] = (),
) -> str:
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    prompt_hashes = ", ".join(
        f"{name.rsplit('/', 1)[-1]}={digest[:8]}"
        for name, digest in sorted(hashes.items())
        if name.startswith("prompts/")
    ) or "missing"
    version_rows = [
        ["prompt", str(stats.versions[0].get("prompt", "")) if stats.versions else "", prompt_hashes],
        ["schema", str(stats.versions[0].get("schema", "")) if stats.versions else "", hashes.get("schemas/invoice.schema.json", "missing")],
        ["workflow", str(stats.versions[0].get("workflow", "")) if stats.versions else "", hashes.get("workflows/03-invoice-eval.v1.json", "missing")],
    ]

    gate_rows = [
        [
            "error rate",
            f"<= {ERROR_BUDGET:.0%}",
            f"{stats.error_rate:.1%} ({stats.errors}/{stats.total})",
            "PASS" if stats.error_rate <= ERROR_BUDGET else "FAIL",
        ],
        [
            "key cells",
            f"<= {KEY_CELL_BUDGET} errors",
            f"{stats.key_errors} of "
            f"{sum(1 for cell in stats.cells if cell.path in KEY_FIELDS and not cell.is_extra)}",
            "PASS" if stats.key_errors <= KEY_CELL_BUDGET else "FAIL",
        ],
        [
            "full-field micro-F1",
            f">= {TARGET_MICRO_F1:.2f}",
            f"{stats.micro_f1:.3f}",
            "PASS" if stats.micro_f1 >= TARGET_MICRO_F1 else "FAIL",
        ],
        [
            "behavior",
            f"{stats.behavior_total}/{stats.behavior_total}",
            f"{stats.behavior_ok}/{stats.behavior_total}",
            "PASS" if stats.behavior_ok == stats.behavior_total else "FAIL",
        ],
        [
            "versions",
            "one consistent set",
            f"{len(stats.versions)} set(s)",
            "PASS" if len(stats.versions) <= 1 else "FAIL",
        ],
    ]

    behavior_rows = [
        [
            score.sample_id,
            score.route_expected,
            score.route_actual or "-",
            score.reason_expected or "-",
            ", ".join(score.reasons_actual) or "-",
            "PASS" if score.behavior_ok else "FAIL",
        ]
        for score in scores
        if score.error is None
    ]

    sample_rows = []
    for score in scores:
        key_errors = sum(
            1 for cell in score.cells if not cell.correct and cell.path in KEY_FIELDS and not cell.is_extra
        )
        sample_rows.append(
            [
                score.sample_id,
                score.kind,
                json.dumps(score.degradation, sort_keys=True) if score.degradation else "-",
                str(score.latency_ms if score.latency_ms is not None else "-"),
                score.route_actual or "-",
                "error" if score.error else str(key_errors),
                score.sha256[:16] or "-",
            ]
        )

    lines = [
        "# Invoice extraction evaluation",
        "",
        f"- Generated: {generated}",
        f"- Model: {model or 'unknown'}",
        f"- Webhook: {webhook or 'replay'}",
        f"- Samples: {stats.total} requested, {stats.field_samples} in the field domain, "
        f"{stats.behavior_total} in the behavior domain, {stats.errors} error(s)",
        f"- Result: {'PASS' if stats.passed else 'FAIL'}",
        "",
        "## Versions",
        "",
        _markdown_table(["component", "version", "sha256"], version_rows),
        "",
        "## Gates",
        "",
        _markdown_table(["gate", "threshold", "measured", "result"], gate_rows),
        "",
        "## Field domain",
        "",
        f"- key cells (vendor, invoice_number, currency, total_amount): "
        f"{stats.key_errors} error(s)",
        f"- full-field micro-F1: {stats.micro_f1:.3f} "
        f"(target >= {TARGET_MICRO_F1:.2f})",
    ]
    if stats.cells:
        rate = stats.field_errors / len(stats.cells)
        lines.append(
            f"- cell errors: {stats.field_errors} of {len(stats.cells)} ({rate:.1%}), "
            f"95% confidence interval [{stats.field_ci[0]:.1%}, {stats.field_ci[1]:.1%}]"
        )
    else:
        lines.append("- cell errors: no scored cells")
    lines.extend(["", _field_table(stats.cells) if stats.cells else "_no scored cells_", ""])
    if diagnostics:
        lines.extend(
            [
                "## Text-layer diagnostics",
                "",
                "Measured on the PDFs before any model call, so a failure here is the "
                "text layer, not the prompt. `merged field lines` counts extracted lines "
                "that hold both the vendor name and the invoice number — the two-column "
                "case §10 describes. `hidden numbers` counts numeric tokens pypdf returns "
                "that the visible page does not contain, e.g. values outside the crop box.",
                "",
                _markdown_table(
                    [
                        "sample",
                        "pages",
                        "chars",
                        "merged field lines",
                        "merged example",
                        "hidden numbers",
                        "hidden example",
                    ],
                    [
                        [
                            diag.sample_id,
                            str(diag.pages),
                            str(diag.chars),
                            str(diag.merged_field_lines),
                            diag.merged_example or "-",
                            str(diag.hidden_numbers),
                            diag.hidden_example or "-",
                        ]
                        for diag in diagnostics
                    ],
                ),
                "",
            ]
        )
    lines.extend(
        [
            "## behavior domain",
            "",
            _markdown_table(
                ["sample", "expected route", "actual route", "expected reason", "actual reasons", "result"],
                behavior_rows,
            ),
            "",
            "## Samples",
            "",
            _markdown_table(
                ["sample", "kind", "degradation", "latency_ms", "route", "key errors", "sha256"],
                sample_rows,
            ),
            "",
        ]
    )
    if stats.failures:
        lines.extend(["## Failures", ""] + [f"- {failure}" for failure in stats.failures] + [""])
    if stats.errors:
        lines.extend(
            ["## Errors", ""]
            + [
                f"- {score.sample_id}: {score.error}"
                for score in scores
                if score.error
            ]
            + [""]
        )
    return "\n".join(lines)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_hashes(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for relative in HASHED_FILES:
        if "*" in relative:
            for path in sorted(root.glob(relative)):
                result[path.relative_to(root).as_posix()] = _sha256(path)
            continue
        path = root / relative
        result[relative] = _sha256(path) if path.exists() else "missing"
    return result


def _invoice_validator(root: Path) -> Draft202012Validator:
    schema = json.loads((root / "schemas" / "invoice.schema.json").read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _resolve(root: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path


def _load_ground_truth(root: Path, gt_dir: Path) -> list[dict]:
    paths = sorted(gt_dir.glob("*.json"))
    if not paths:
        raise ValueError(f"no ground truth files in {gt_dir}")
    validator = _invoice_validator(root)
    samples: list[dict] = []
    for path in paths:
        gt = json.loads(path.read_text(encoding="utf-8"))
        fields = gt.get("fields")
        if fields is not None:
            errors = sorted(validator.iter_errors(fields), key=lambda error: error.json_path)
            if errors:
                raise ValueError(f"{path.name}: ground truth fails the invoice schema -> {errors[0].message}")
        if gt.get("expected_route") not in {"invoices", "review"}:
            raise ValueError(f"{path.name}: expected_route must be invoices or review")
        samples.append(gt)
    return samples


def _collect_one(
    gt: dict,
    *,
    samples_dir: Path,
    replay_dir: Path | None,
    webhook: str,
    prompt_version: str,
    schema_version: str,
    timeout: float,
    retries: int,
    backoff: float,
) -> SampleScore:
    sample_path = samples_dir / gt["filename"]
    if not sample_path.exists():
        raise ValueError(f"{gt['sample_id']}: missing sample {sample_path}")
    digest = _sha256(sample_path)

    if replay_dir is not None:
        replay_path = replay_dir / f"{gt['sample_id']}.json"
        if not replay_path.exists():
            return score_sample(gt, None, sha256=digest, error="missing_replay")
        body = json.loads(replay_path.read_text(encoding="utf-8"))
        return score_sample(gt, body, sha256=digest)

    payload = build_payload(
        sample_path.read_bytes(),
        gt["filename"],
        prompt_version=prompt_version,
        schema_version=schema_version,
    )
    result = fetch_sample(webhook, payload, timeout=timeout, retries=retries, backoff=backoff)
    return score_sample(
        gt,
        result.body,
        sha256=digest,
        latency_ms=result.elapsed_ms,
        error=result.error,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score the doc2json evaluation webhook")
    parser.add_argument("--webhook-url", default="", help="evaluation webhook, e.g. http://n8n:5678/webhook/doc2json-eval")
    parser.add_argument("--replay", default="", help="score recorded response bodies from this directory")
    parser.add_argument("--samples", default="evals/samples")
    parser.add_argument("--gt", default="evals/ground_truth")
    parser.add_argument("--out", default="evals/output/report.md")
    parser.add_argument("--root", default=str(REPO_ROOT))
    parser.add_argument("--model", default=os.environ.get("OPENAI_MODEL", ""))
    parser.add_argument("--prompt-version", default="1.1")
    parser.add_argument("--schema-version", default="1.0")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument(
        "--retries",
        type=int,
        default=2,
        help="extra attempts after a transport error, 429/5xx, or an ocr_failed body",
    )
    parser.add_argument("--backoff", type=float, default=1.0)
    parser.add_argument("--concurrency", type=int, default=2)
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    samples_dir = _resolve(root, args.samples)
    gt_dir = _resolve(root, args.gt)
    out_path = _resolve(root, args.out)
    replay_dir = _resolve(root, args.replay) if args.replay else None

    if replay_dir is None and not args.webhook_url:
        print("error: pass --webhook-url or --replay", file=sys.stderr)
        return 2
    if not samples_dir.is_dir():
        print(f"error: samples directory not found: {samples_dir}", file=sys.stderr)
        return 2

    try:
        ground_truth = _load_ground_truth(root, gt_dir)
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    def collect(gt: dict) -> SampleScore:
        return _collect_one(
            gt,
            samples_dir=samples_dir,
            replay_dir=replay_dir,
            webhook=args.webhook_url,
            prompt_version=args.prompt_version,
            schema_version=args.schema_version,
            timeout=args.timeout,
            retries=args.retries,
            backoff=args.backoff,
        )

    try:
        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            scores = tuple(pool.map(collect, ground_truth))
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    # Diagnostics are presentation, not a gate: a broken sample stays visible in
    # the scoring tables, and gen_samples.py --verify guards the sample coverage.
    diagnostics: list[TextLayerDiagnostics] = []
    for gt in ground_truth:
        try:
            diagnostics.append(
                diagnose_text_layer(samples_dir / gt["filename"], gt.get("fields") or {})
            )
        except (OSError, RuntimeError, ValueError) as error:
            print(f"warning: text layer not measured for {gt['sample_id']}: {error}", file=sys.stderr)

    stats = judge(scores)
    report = render_report(
        scores,
        stats,
        model=args.model,
        webhook=args.webhook_url,
        hashes=_file_hashes(root),
        diagnostics=tuple(diagnostics),
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report, encoding="utf-8")

    print(
        f"{stats.total} samples, {stats.errors} error(s), "
        f"{stats.key_errors} key cell error(s), micro-F1 {stats.micro_f1:.3f}, "
        f"behavior {stats.behavior_ok}/{stats.behavior_total}"
    )
    print(
        "text layer: "
        f"{sum(diag.merged_field_lines for diag in diagnostics)} merged field line(s), "
        f"{sum(diag.hidden_numbers for diag in diagnostics)} hidden number(s)"
    )
    for failure in stats.failures:
        print(f"  - {failure}", file=sys.stderr)
    print(f"report written to {out_path}")
    return 0 if stats.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
