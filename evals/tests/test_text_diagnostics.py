"""Text-layer diagnostics: the sample set must actually exercise the pypdf limits.

The shipped text-layer engine has two documented behaviours: same-baseline
columns are merged into one line, and text outside the crop box still reaches
the model. A claim without a sample is a promise; these tests make sure a sample
per limit exists and that the report shows the measurement.
"""

from __future__ import annotations

import importlib.util
import random
import sys
from pathlib import Path

import pytest

TOOLING_DIR = Path(__file__).resolve().parents[1] / "tooling"
REPO_ROOT = TOOLING_DIR.parents[1]


def _load(module_name: str, filename: str):
    spec = importlib.util.spec_from_file_location(module_name, TOOLING_DIR / filename)
    assert spec and spec.loader, f"evals/tooling/{filename} is missing"
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gen = _load("sample_gen_diag", "gen_samples.py")
harness = _load("eval_harness_diag", "eval.py")


@pytest.fixture(scope="module")
def samples(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("text-layer")
    specs = {
        spec["sample_id"]: spec
        for spec in gen.build_specs(random.Random(gen.DEFAULT_SEED), gen.load_exponents(REPO_ROOT))
    }
    gen.generate([specs["txt-02"], specs["txt-06"]], out / "s", out / "gt")
    return out / "s"


def _expected(sample_id: str) -> dict:
    specs = {
        spec["sample_id"]: spec
        for spec in gen.build_specs(random.Random(gen.DEFAULT_SEED), gen.load_exponents(REPO_ROOT))
    }
    spec = specs[sample_id]
    return {"vendor_raw": spec["vendor_raw"], "invoice_number": spec["invoice_number"]}


def test_two_column_sample_merges_columns(samples):
    diag = harness.diagnose_text_layer(samples / "txt-02.pdf", _expected("txt-02"))
    assert diag.merged_field_lines > 0, "txt-02 must reproduce the column merge"
    assert diag.hidden_numbers == 0


def test_cropped_sample_leaks_numbers_outside_the_visible_page(samples):
    diag = harness.diagnose_text_layer(samples / "txt-06.pdf", _expected("txt-06"))
    assert diag.hidden_numbers > 0, "txt-06 must hide numbers from a reader"
    assert diag.merged_field_lines == 0


def test_crop_box_hides_the_amounts_from_a_reader(samples):
    import pymupdf
    from pypdf import PdfReader

    page = pymupdf.open(samples / "txt-06.pdf")[0]
    assert page.rect.width < page.mediabox.width
    # The visible page has no amount column, yet pypdf still returns the total.
    assert "TOTAL DUE" in (PdfReader(str(samples / "txt-06.pdf")).pages[0].extract_text() or "")


def test_report_carries_the_diagnostics_section(samples):
    diagnostics = (
        harness.diagnose_text_layer(samples / "txt-02.pdf", _expected("txt-02")),
        harness.diagnose_text_layer(samples / "txt-06.pdf", _expected("txt-06")),
    )
    report = harness.render_report(
        (),
        harness.judge(()),
        model="test-model",
        webhook="http://example.invalid",
        hashes={},
        diagnostics=diagnostics,
    )
    body = report.split("## Text-layer diagnostics", 1)[1]
    assert "txt-02" in body and "txt-06" in body
    assert "merged field lines" in body and "hidden numbers" in body