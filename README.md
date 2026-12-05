# doc2json-pipeline

Turn invoice PDFs into validated structured records — with a human approving anything the model isn't confident about.

## Business outcome

Accounts-payable and ops teams retype the same numbers every day, and an LLM that "usually works" is worse than useless when a wrong total reaches accounting.

| Before | After |
| --- | --- |
| Staff read PDFs and type values into a spreadsheet | Values land as JSON with per-field confidence, in a sheet the team already uses |
| Errors discovered weeks later | Anything below threshold is held in a review sheet with the reason code |
| Reprocessing duplicates records | Deduped by file hash before anything is extracted |
| "The AI said so" | Totals are recomputed in integer minor units; a mismatch stops the record |

## Architecture

```mermaid
flowchart LR
  A[Upload page / Gmail attachment] --> B[Download + full SHA-256]
  B --> C{processed sheet<br/>duplicate?}
  C -- yes --> X[Audit: duplicate_skipped]
  C -- no --> D[Text layer first,<br/>OCR provider only if needed]
  D --> E[Classifier]
  E -- not invoice / low confidence --> R[review sheet]
  E -- invoice --> G[Extraction<br/>strict JSON Schema]
  G --> V{validate<br/>schema · classification<br/>integer arithmetic · confidence}
  V -- fail --> R
  V -- pass --> I[(invoices sheet)]
  V -- pass --> S[(audit sheet)]
  R -- human edit + action --> W[Row-change trigger]
  W --> V
```

## Design notes

- **Schema first** — `schemas/invoice.schema.json` and `schemas/document_classification.schema.json` are the contracts. Model output is rejected, not coerced, when it violates them (max 2 retries, then human review).
- **Classify before invoice extraction** — text extraction or OCR runs first, then a separate classifier selects invoices. Non-invoices never reach the invoice schema.
- **Never trust model arithmetic** — row amounts, subtotal and tax are recomputed in integer minor units by the validation service; a mismatch forces human review instead of a retry.
- **Per-field confidence** — one global score hides exactly the fields that matter. The gate is on `total_amount`, `due_date`, `vendor`; other fields use a looser threshold.
- **Dedupe by content hash** — the `processed` sheet is the claim record. Sheets has no atomic unique constraint, so processing is serialized and the concurrency gap is documented rather than papered over.
- **Human in the loop, in a sheet** — a review row carries the problem fields, the model values and a single `action` column. Re-validation runs on row change; the action column is cleared first so the trigger cannot loop.
- **Failures stay visible** — documents above the OCR tier's limits go to human review, not to a weaker engine silently producing worse text.
- **PII discipline** — raw documents stay in the source system; logs and audit store hashes, structured fields and reason codes, never raw document content.

## Stack

- **n8n** — orchestration
- **DeepSeek API** (OpenAI-compatible) — structured extraction with a strict JSON Schema; `OPENAI_MODEL` pins the model name.
- **Upload page + Gmail attachments** — the two intake paths
- **OCR.space** — default OCR provider behind a pluggable interface (Azure Document Intelligence or Textract can be swapped in)
- **Google Sheets + CSV** — write target for records, review and audit; CSV fallback when no Google credentials are configured
- **Python 3.15** — the `service` container (FastAPI: `/extract-text`, `/validate`) also runs the eval script, so validation and evaluation share one code path

## Run

```bash
cp deploy/.env.example deploy/.env   # fill in N8N_ENCRYPTION_KEY: openssl rand -hex 32
docker compose -f deploy/docker-compose.yml config
docker compose -f deploy/docker-compose.yml up -d --build
./scripts/import-workflows.sh
docker compose -f deploy/docker-compose.yml run --rm service pytest tests /app/evals/tests
docker compose -f deploy/docker-compose.yml run --rm service python /app/evals/tooling/gen_samples.py --out /app/evals/samples --gt /app/evals/ground_truth
docker compose -f deploy/docker-compose.yml run --rm service python /app/evals/tooling/eval.py --webhook-url http://n8n:5678/webhook/doc2json-eval --samples /app/evals/samples --gt /app/evals/ground_truth --out /app/evals/output/report.md
```

Every command runs from the repo root; `-f deploy/docker-compose.yml` is the only deployment entry point, and compose reads `deploy/.env` (git-ignored) from next to that file.

No host Python install is needed: the `service` image carries the pinned dependencies and is bind-mounted at `/app`, so it serves both the HTTP API and the CLI scripts. The container workdir is `/app/service`, so scripts are always called by absolute path.

Then configure the model, Google Sheets and OCR.space credentials in n8n and publish the three workflows. Set `SHEETS_ENABLED=false` to run with no Google credentials at all — the pipeline then writes CSV to `CSV_OUTPUT_DIR` instead of a sheet. The upload page does not echo the result; read it from the sheet, the CSV or n8n's execution view. Run commands with Bash; on Windows use Git Bash or WSL.

Prompts, schemas and the currency table are read-only mounts, not UI-editable state. Successful runs store no execution data; failures are pruned after seven days. `/webhook/doc2json-eval` stays on localhost. Human review is a Google Sheet, so nothing needs a public callback.

## Key documents

- `schemas/invoice.schema.json` — invoice extraction contract
- `schemas/document_classification.schema.json` — classifier contract
- `prompts/` — versioned `classification-v<X.Y>.md` and `extraction-v<X.Y>.md`
- `config/currency_exponents.json` — ISO-4217 minor-unit exponents, the only money-scaling source
- `service/` — FastAPI app: `/extract-text` (text layer first, then OCR provider) and `/validate` (schema, classification, integer arithmetic, confidence gate)
- `workflows/` — three exported n8n graphs: intake, review, eval
- `scripts/` — workflow import and static acceptance checks; no product runtime code
- `deploy/` — compose entry point plus the `.env.example` template; no runtime code
- `evals/` — self-contained test department: dataset, generation/scoring tools, report. 

## Repository layout

```
.
├── deploy/                 # docker-compose.yml + .env.example (local .env ignored)
├── workflows/              # exported n8n JSON: intake, review, eval
├── schemas/                # JSON Schema contracts
├── prompts/                # versioned classification + extraction prompts
├── config/                 # ISO-4217 currency exponents (read-only mount)
├── service/                # FastAPI validation + text extraction
├── scripts/                # workflow import + static acceptance checks
├── evals/                  # test department: dataset, tooling, report (see evals/README.md)
└── LICENSE
```

## License

MIT