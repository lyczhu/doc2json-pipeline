from __future__ import annotations

import base64
import importlib.util
import json
import sys
import threading
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

TOOLING_DIR = Path(__file__).resolve().parents[1] / "tooling"


def _load_harness():
    spec = importlib.util.spec_from_file_location("eval_harness", TOOLING_DIR / "eval.py")
    assert spec and spec.loader, "evals/tooling/eval.py is missing"
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


harness = _load_harness()

CLEAN_CHECKS = {
    "schema": "pass",
    "classification": "pass",
    "arithmetic": "pass",
    "confidence": "pass",
    "reason_codes": [],
}


def invoice_fields() -> dict:
    return {
        "doc_type": "invoice",
        "vendor_raw": "ACME SUPPLIES LTD.",
        "vendor": "Acme Supplies Ltd",
        "invoice_number": "AC-2026-0042",
        "issue_date": "2026-05-16",
        "due_date": "2026-06-15",
        "currency": "EUR",
        "line_items": [
            {
                "description": "Stainless bolt M8x40",
                "quantity": 2.5,
                "unit_price": 36.85,
                "amount": 92.13,
                "confidence": 1.0,
            },
            {
                "description": "Bearing 6204-2RS",
                "quantity": 1.0,
                "unit_price": 18.12,
                "amount": 18.12,
                "confidence": 1.0,
            },
        ],
        "subtotal": 110.25,
        "tax": 7.72,
        "total_amount": 117.97,
        "confidence": {
            key: 1.0
            for key in (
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
        },
    }


def clean_response(sample_id: str = "txt-a") -> dict:
    return {
        "sample_id": sample_id,
        "classification": {"doc_type": "invoice", "confidence": 0.98, "reason": "invoice"},
        "extraction": invoice_fields(),
        "validation": dict(CLEAN_CHECKS),
        "versions": {"prompt": "1.0", "schema": "1.0", "workflow": "03-invoice-eval.v1"},
        "latency_ms": 1200,
        "error": None,
    }


def non_invoice_response(sample_id: str = "hard-a") -> dict:
    return {
        "sample_id": sample_id,
        "classification": {"doc_type": "not_invoice", "confidence": 0.99, "reason": "packing list"},
        "extraction": None,
        "validation": {
            "schema": "skip",
            "classification": "fail",
            "arithmetic": "skip",
            "confidence": "skip",
            "reason_codes": ["non_invoice"],
        },
        "versions": {"prompt": "1.0", "schema": "1.0", "workflow": "03-invoice-eval.v1"},
        "latency_ms": 900,
        "error": None,
    }


def make_gt(sample_id: str, fields: dict | None, route: str, reason: str | None, **extra) -> dict:
    gt = {
        "sample_id": sample_id,
        "filename": f"{sample_id}.pdf",
        "kind": extra.pop("kind", "text_pdf"),
        "expected_route": route,
        "expected_reason_code": reason,
        "degradation": extra.pop("degradation", None),
    }
    if fields is not None:
        gt["fields"] = fields
    return gt


@pytest.fixture
def scores_for_txt() -> dict:
    return invoice_fields()


# --- comparison rules -------------------------------------------------------


def test_money_is_compared_in_minor_units_not_float():
    assert harness.compare_scalar("total_amount", 1480.05, 1480.05, 2)
    assert not harness.compare_scalar("total_amount", 1480.05, 1480.06, 2)
    assert harness.compare_scalar("total_amount", 1480.005, 1480.005, 3)
    assert not harness.compare_scalar("total_amount", 1480.005, 1480.01, 3)


def test_null_tax_and_due_date_match_only_null():
    assert harness.compare_scalar("due_date", None, None, 2)
    assert harness.compare_scalar("tax", None, None, 2)
    assert not harness.compare_scalar("due_date", None, "2026-06-15", 2)
    assert not harness.compare_scalar("tax", None, 0.0, 2)


def test_dates_compare_on_the_iso_day():
    assert harness.compare_scalar("issue_date", "2026-05-16", "2026-05-16T00:00:00Z", 2)
    assert not harness.compare_scalar("issue_date", "2026-05-16", "16/05/2026", 2)
    assert not harness.compare_scalar("issue_date", "2026-05-16", "2026-02-30", 2)


def test_text_scalars_are_trimmed_but_keep_case():
    assert harness.compare_scalar("vendor", "Acme Supplies Ltd", " Acme Supplies Ltd ", 2)
    assert not harness.compare_scalar("vendor", "Acme Supplies Ltd", "acme supplies ltd", 2)
    assert not harness.compare_scalar("currency", "EUR", "eur", 2)


def test_description_normalises_case_spacing_and_punctuation():
    expected = "Stainless bolt M8x40"
    for variant in (
        "  stainless   BOLT m8x40 ",
        "Stainless\u00a0bolt M8x40.",
        "STAINLESS BOLT M8X40 -",
    ):
        assert harness.compare_description(expected, variant), variant
    assert not harness.compare_description(expected, "Stainless bolt M8x45")


# --- line item alignment ----------------------------------------------------


def test_line_items_align_by_content_not_by_order():
    predicted = invoice_fields()
    predicted["line_items"] = list(reversed(predicted["line_items"]))
    for item in predicted["line_items"]:
        item["confidence"] = 0.6

    cells = harness.score_fields(invoice_fields(), predicted)
    line_cells = [cell for cell in cells if cell.field.startswith("line_items.")]
    assert len(line_cells) == 8
    assert all(cell.correct for cell in line_cells)


def test_missing_and_extra_line_items_count_as_cells():
    predicted = invoice_fields()
    predicted["line_items"] = predicted["line_items"][:1]

    cells = harness.score_fields(invoice_fields(), predicted)
    line_cells = [cell for cell in cells if cell.field.startswith("line_items.")]
    assert len(line_cells) == 8
    missing = [cell for cell in line_cells if not cell.predicted]
    assert len(missing) == 4
    assert {cell.field for cell in missing} == {
        "line_items.description",
        "line_items.quantity",
        "line_items.unit_price",
        "line_items.amount",
    }

    extra = invoice_fields()
    extra["line_items"] = extra["line_items"] + [
        {
            "description": "Cable tie 200mm",
            "quantity": 1.0,
            "unit_price": 5.0,
            "amount": 5.0,
            "confidence": 1.0,
        }
    ]
    cells = harness.score_fields(invoice_fields(), extra)
    surplus = [
        cell
        for cell in cells
        if cell.field.startswith("line_items.") and cell.expected is None and cell.predicted
    ]
    assert len(surplus) == 4


def test_alignment_minimises_mismatched_cells():
    expected = invoice_fields()
    predicted = deepcopy(expected)
    predicted["line_items"][0]["amount"] = 999.99
    predicted["line_items"] = list(reversed(predicted["line_items"]))

    cells = harness.score_fields(expected, predicted)
    wrong = [
        cell
        for cell in cells
        if cell.field.startswith("line_items.") and not cell.correct
    ]
    assert [cell.field for cell in wrong] == ["line_items.amount"]
    assert wrong[0].path.startswith("line_items[0].")


# --- metrics ----------------------------------------------------------------


def test_micro_f1_counts_wrong_and_missing_cells():
    cells = [
        harness.Cell("vendor", "vendor", "a", "a", True, True),
        harness.Cell("currency", "currency", "EUR", "USD", True, False),
        harness.Cell("line_items[9].amount", "line_items.amount", 5.0, None, False, False),
    ]
    # 1 correct, 1 wrong, 1 missing over 2 predicted and 3 expected cells.
    assert harness.micro_f1(cells) == pytest.approx(2 / 5, abs=1e-9)


def test_wilson_interval_stays_inside_zero_and_one():
    low, high = harness.wilson_interval(0, 76)
    assert low == pytest.approx(0.0, abs=1e-9)
    assert 0.04 < high < 0.06
    low, high = harness.wilson_interval(38, 76)
    assert low < 0.5 < high


# --- behaviour domain -------------------------------------------------------


def test_clean_invoice_routes_to_invoices():
    response = clean_response()
    assert harness.derive_route(response) == "invoices"
    assert harness.derive_reasons(response) == ()


def test_confidence_failure_routes_to_review():
    response = clean_response()
    response["validation"] = {
        "schema": "pass",
        "classification": "pass",
        "arithmetic": "pass",
        "confidence": "fail",
        "reason_codes": ["low_confidence"],
    }
    assert harness.derive_route(response) == "review"
    assert harness.derive_reasons(response) == ("low_confidence",)


def test_non_invoice_routes_to_review():
    response = non_invoice_response()
    assert harness.derive_route(response) == "review"
    assert harness.derive_reasons(response) == ("non_invoice",)


def test_behavior_mismatch_is_reported():
    gt = make_gt("hard-01", invoice_fields(), "review", "arithmetic_mismatch")
    score = harness.score_sample(gt, clean_response("hard-01"))
    assert score.behavior_ok is False
    assert score.route_actual == "invoices"
    assert score.reasons_actual == ()


def test_sample_error_skips_scoring():
    gt = make_gt("txt-a", invoice_fields(), "invoices", None)
    score = harness.score_sample(gt, None, error="http_500")
    assert score.error == "http_500"
    assert score.cells == ()
    assert score.behavior_ok is False


# --- replay driven CLI ------------------------------------------------------


def write_case(tmp_path: Path, cases: list[tuple[dict, dict | None]]) -> tuple[Path, Path, Path]:
    samples = tmp_path / "samples"
    ground_truth = tmp_path / "gt"
    replay = tmp_path / "responses"
    for directory in (samples, ground_truth, replay):
        directory.mkdir(parents=True, exist_ok=True)

    for gt, response in cases:
        (samples / gt["filename"]).write_bytes(b"%PDF-1.4 sample " + gt["sample_id"].encode())
        (ground_truth / f"{gt['sample_id']}.json").write_text(
            json.dumps(gt, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if response is not None:
            (replay / f"{gt['sample_id']}.json").write_text(
                json.dumps(response, ensure_ascii=False), encoding="utf-8"
            )
    return samples, ground_truth, replay


def run_replay(tmp_path: Path, samples: Path, gt: Path, replay: Path) -> tuple[int, str]:
    out = tmp_path / "report.md"
    code = harness.main(
        [
            "--replay",
            str(replay),
            "--samples",
            str(samples),
            "--gt",
            str(gt),
            "--out",
            str(out),
            "--model",
            "test-model",
        ]
    )
    return code, out.read_text(encoding="utf-8") if out.exists() else ""


def test_replay_run_writes_a_passing_report(tmp_path: Path):
    cases = [
        (
            make_gt(
                "txt-a",
                invoice_fields(),
                "invoices",
                None,
                degradation=None,
            ),
            clean_response("txt-a"),
        ),
        (
            make_gt(
                "scan-a",
                invoice_fields(),
                "invoices",
                None,
                kind="scan_pdf",
                degradation={"dpi": 180, "quality": 72, "noise": 18.0},
            ),
            clean_response("scan-a"),
        ),
        (
            make_gt("hard-a", None, "review", "non_invoice", kind="hard_non_invoice"),
            non_invoice_response("hard-a"),
        ),
    ]
    samples, gt, replay = write_case(tmp_path, cases)

    code, report = run_replay(tmp_path, samples, gt, replay)

    assert code == 0
    assert "PASS" in report
    assert "test-model" in report
    assert "micro-F1" in report
    assert "key cells" in report
    assert "precision" in report and "recall" in report
    assert "dpi" in report and "180" in report
    assert "03-invoice-eval.v1" in report
    assert "sha256" in report


def test_replay_fails_when_two_key_cells_are_wrong(tmp_path: Path):
    predicted = invoice_fields()
    predicted["invoice_number"] = "AC-2026-9999"
    predicted["total_amount"] = 999.99
    response = clean_response("txt-a")
    response["extraction"] = predicted

    cases = [(make_gt("txt-a", invoice_fields(), "invoices", None), response)]
    samples, gt, replay = write_case(tmp_path, cases)

    code, report = run_replay(tmp_path, samples, gt, replay)

    assert code == 1
    assert "FAIL" in report
    assert "invoice_number" in report
    assert "total_amount" in report


def test_replay_fails_on_behaviour_miss(tmp_path: Path):
    cases = [
        (
            make_gt("hard-a", None, "review", "non_invoice", kind="hard_non_invoice"),
            clean_response("hard-a"),
        )
    ]
    samples, gt, replay = write_case(tmp_path, cases)

    code, report = run_replay(tmp_path, samples, gt, replay)

    assert code == 1
    assert "behavior" in report.lower()
    assert "non_invoice" in report


def test_error_rate_above_the_budget_fails_the_run(tmp_path: Path):
    broken = clean_response("txt-a")
    broken.pop("versions")
    cases = [
        (make_gt("txt-a", invoice_fields(), "invoices", None), broken),
        (make_gt("txt-b", invoice_fields(), "invoices", None), clean_response("txt-b")),
    ]
    samples, gt, replay = write_case(tmp_path, cases)

    code, report = run_replay(tmp_path, samples, gt, replay)

    assert code == 1
    assert "error" in report.lower()


def test_missing_ground_truth_is_a_setup_error(tmp_path: Path):
    samples = tmp_path / "samples"
    ground_truth = tmp_path / "gt"
    samples.mkdir()
    ground_truth.mkdir()
    out = tmp_path / "report.md"

    code = harness.main(
        [
            "--replay",
            str(tmp_path / "responses"),
            "--samples",
            str(samples),
            "--gt",
            str(ground_truth),
            "--out",
            str(out),
        ]
    )

    assert code == 2
    assert not out.exists()


# --- live transport ---------------------------------------------------------


class _FlakyHandler(BaseHTTPRequestHandler):
    attempts = 0

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        type(self).attempts += 1
        if type(self).attempts == 1:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"boom")
            return
        body = json.dumps({"sample_id": "txt-a", "versions": {"prompt": "1.0"}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep pytest output clean
        return


def test_live_transport_retries_server_errors():
    server = HTTPServer(("127.0.0.1", 0), _FlakyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/webhook"
        result = harness.fetch_sample(url, {"sample_id": "txt-a"}, timeout=5.0, retries=1, backoff=0.0)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result.error is None
    assert result.attempts == 2
    assert result.body["sample_id"] == "txt-a"


class _FlakyBodyHandler(BaseHTTPRequestHandler):
    attempts = 0
    error_name = "ocr_failed"

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        type(self).attempts += 1
        if type(self).attempts == 1:
            payload = {"sample_id": "scan-a", "error": type(self).error_name}
        else:
            payload = {"sample_id": "scan-a", "versions": {"prompt": "1.0"}}
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep pytest output clean
        return


def test_live_transport_retries_ocr_failed_body():
    _FlakyBodyHandler.attempts = 0
    server = HTTPServer(("127.0.0.1", 0), _FlakyBodyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/webhook"
        result = harness.fetch_sample(url, {"sample_id": "scan-a"}, timeout=5.0, retries=1, backoff=0.0)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result.error is None
    assert result.attempts == 2
    assert result.body["sample_id"] == "scan-a"


def test_live_transport_retries_llm_failed_body():
    class _LlmFlaky(_FlakyBodyHandler):
        attempts = 0
        error_name = "llm_failed"

    server = HTTPServer(("127.0.0.1", 0), _LlmFlaky)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/webhook"
        result = harness.fetch_sample(url, {"sample_id": "scan-a"}, timeout=5.0, retries=1, backoff=0.0)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result.error is None
    assert result.attempts == 2
    assert result.body["sample_id"] == "scan-a"


def test_live_transport_does_not_retry_terminal_body_errors():
    class Terminal(BaseHTTPRequestHandler):
        attempts = 0

        def do_POST(self):  # noqa: N802 - http.server API
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            type(self).attempts += 1
            body = json.dumps({"sample_id": "txt-a", "error": "unsupported_document"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Terminal)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/webhook"
        result = harness.fetch_sample(url, {"sample_id": "txt-a"}, timeout=5.0, retries=2, backoff=0.0)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result.attempts == 1
    assert result.error is None
    assert result.body["error"] == "unsupported_document"


def test_live_request_payload_carries_prompt_and_schema_versions(tmp_path: Path):
    captured: list[dict] = []

    class Capture(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server API
            length = int(self.headers.get("Content-Length", "0"))
            captured.append(json.loads(self.rfile.read(length)))
            body = json.dumps({"sample_id": "x"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Capture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/webhook"
        payload = harness.build_payload(
            b"%PDF-1.4 tiny",
            "txt-a.pdf",
            prompt_version="1.0",
            schema_version="1.0",
        )
        harness.fetch_sample(url, payload, timeout=5.0, retries=0, backoff=0.0)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert captured[0]["sample_id"] == "txt-a"
    assert captured[0]["filename"] == "txt-a.pdf"
    assert captured[0]["prompt_version"] == "1.0"
    assert captured[0]["schema_version"] == "1.0"
    assert base64.b64decode(captured[0]["content_base64"]) == b"%PDF-1.4 tiny"