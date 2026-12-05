"""Build a perfect-model replay from the ground truth (throwaway verification)."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GT = ROOT / "evals" / "ground_truth"
OUT = ROOT / "evals" / "output" / "replay-ideal"
OUT.mkdir(parents=True, exist_ok=True)

CLEAN = {
    "schema": "pass",
    "classification": "pass",
    "arithmetic": "pass",
    "confidence": "pass",
    "reason_codes": [],
}
VERSIONS = {"prompt": "1.0", "schema": "1.0", "workflow": "03-invoice-eval.v1"}

for path in sorted(GT.glob("*.json")):
    gt = json.loads(path.read_text(encoding="utf-8"))
    fields = gt.get("fields")
    if fields is None:
        response = {
            "sample_id": gt["sample_id"],
            "classification": {"doc_type": "not_invoice", "confidence": 0.99, "reason": "packing list"},
            "extraction": None,
            "validation": {
                "schema": "skip",
                "classification": "fail",
                "arithmetic": "skip",
                "confidence": "skip",
                "reason_codes": ["non_invoice"],
            },
            **{"versions": VERSIONS, "latency_ms": 800, "error": None},
        }
    else:
        validation = dict(CLEAN)
        if gt.get("expected_reason_code") == "arithmetic_mismatch":
            validation["reason_codes"] = ["arithmetic_mismatch"]
            validation.update({"arithmetic": "fail", "confidence": "skip"})
        response = {
            "sample_id": gt["sample_id"],
            "classification": {"doc_type": "invoice", "confidence": 0.99, "reason": "invoice"},
            "extraction": fields,
            "validation": validation,
            **{"versions": VERSIONS, "latency_ms": 1200, "error": None},
        }
    (OUT / f"{gt['sample_id']}.json").write_text(json.dumps(response), encoding="utf-8")

print(f"wrote {len(list(OUT.glob('*.json')))} replay bodies to {OUT}")