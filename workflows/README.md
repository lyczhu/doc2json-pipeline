# workflows/

Exported n8n workflow JSON lives here, versioned like source code.

Naming:

```
<seq>-<name>.v<major>.json
```

- `01-invoice-intake.v1.json` — upload page and Gmail intake → text extraction → classification → extraction → validation → record write or review row.
- `02-invoice-review.v1.json` — review-sheet row change → re-validation → status write-back.
- `03-invoice-eval.v1.json` — read-only evaluation flow at `/webhook/doc2json-eval`; writes no sheet and sends no notification.

Rules:

- Export with **credentials stripped**. The model (an OpenAI-compatible credential), Google and OCR.space credentials live in n8n's credential store only; `.env` holds deployment secrets and runtime parameters.
- Bump `v<major>` for structural changes to the graph; minor tweaks can be committed in place with the content hash recorded in audit.
- Each export gets a one-line commit note describing what changed.

Intake:

- Two entry points share **one** processing subflow: the n8n Form trigger (primary path) and the Gmail trigger (enabled by `GMAIL_ENABLED`).
- `prompts/`, `schemas/` and `config/` are mounted read-only and are the only prompt, schema and currency sources.
- Human review happens in a Google Sheet. The review row's `action` column drives `02-invoice-review`, which clears `action` before re-validating so the row-change trigger cannot loop on its own write.
- Deduplication reads and writes the `processed` sheet; the concurrency gap versus a database unique constraint must be stated as-is and must not be described as solved.

Import:

- Run `python scripts/verify-workflows.py` before exporting: it checks graph integrity, the shared intake subflow, the action-clearing review order, the read-only eval flow, and that credentials and API keys were stripped.
- Use `scripts/import-workflows.sh` for CLI/API import, then publish the workflows in n8n. The script waits for n8n's first-boot database migration to finish, because importing during it fails.
- Configure external-service credentials manually in n8n.