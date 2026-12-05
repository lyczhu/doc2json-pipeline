# Test data generation runbook

## 1. Prerequisites

- Docker Compose available and `deploy/.env` filled in from `.env.example`. Generating the
  batch needs no model, OCR or Google credentials.
- Every command runs from the repository root.

## 2. Seed

The batch is decided by `DEFAULT_SEED` in `evals/tooling/gen_samples.py`.

- The same seed and the same script version reproduce byte-identical PDFs and identical
  ground truth.
- The seed decides everything — amounts, line items, invoice numbers, dates. Changing it
  replaces the whole `doc_id` set, which voids older reports.
- Change `DEFAULT_SEED` for a production batch; `--seed` is for experiments only, and an
  experiment must also point `--out` and `--gt` at a scratch directory.

## 3. Generate

### 3.1 Clear the previous batch

```bash
rm -f evals/samples/*.pdf evals/ground_truth/*.json
```

### 3.2 Generate in the container (recommended)

```bash
docker compose -f deploy/docker-compose.yml run --rm service \
  python /app/evals/tooling/gen_samples.py --verify
```

The defaults write to `evals/samples/` and `evals/ground_truth/`; the paths resolve against
the repository root, so no extra arguments are needed.

### 3.3 Generate with host Python (optional)

```bash
pip install -r service/requirements.txt
python evals/tooling/gen_samples.py --verify
```

Optional flags: `--out`, `--gt`, `--seed`, `--root`.

### 3.4 Expected output

```text
20 samples written to .../evals/samples, ground truth to .../evals/ground_truth
  <sample_id>  <first 16 hex of sha256>
  ...
self-check passed: determinism, text-layer-free single-page scans under 1 MB,
text-layer length, merged columns still glued, cropped amounts still readable,
ground truth schema, 76 key cells
```

## 4. Post-generation checks

1. `--verify` already covers determinism, single-page scans under 1 MB, text-layer length,
   two-column gluing, readable amounts in the cropped sample, ground truth schema and the
   76 key cells.
2. Counts and pairing:

```bash
ls evals/samples/*.pdf | wc -l           # 20
ls evals/ground_truth/*.json | wc -l     # 20
```

3. Determinism re-check (optional): generate the same batch into another directory and
   compare per-file sha256 — every file must match.

## 5. Evaluation

Produce the report from a real run once the batch exists:

```bash
docker compose -f deploy/docker-compose.yml run --rm service \
  python /app/evals/tooling/eval.py \
  --webhook-url http://n8n:5678/webhook/doc2json-eval \
  --samples /app/evals/samples --gt /app/evals/ground_truth \
  --out /app/evals/output/report.md
```

Exit code 0 means every gate passed; the report lands in `evals/output/report.md`. The
scoring rules and the offline checks are described in `evals/README.md`.

## 6. Swapping in real invoices

Put the PDFs in `evals/samples/` and a same-named `<sample_id>.json` in
`evals/ground_truth/` (required `sample_id`, `filename`, `expected_route`,
`expected_reason_code`; samples carrying `fields` enter the field domain), then run the
command from section 5. No code change.

## 7. Notes

- `evals/samples/`, `evals/ground_truth/` and `evals/output/` are not committed: the
  synthetic batch is rebuilt from `DEFAULT_SEED`, and a real-invoice batch stays local.
- Rerun the eval after changing the seed; `evals/output/replay-ideal/` has to be rebuilt
  with `make_ideal_replay.py` beforehand.
- Never edit the baseline or relax a gate to make a failing sample pass; locate the cause
  from the sample and field named in the report.