"""Static checks for workflows/*.v*.json.

Usage: python scripts/verify-workflows.py [NODES_INVENTORY]

       NODES_INVENTORY (or the N8N_NODES_PATH environment variable) points at a
       node listing produced by 'n8n export:nodes --output <file>' in the
       container. Nothing is written inside the repository; without an inventory
       node types and versions are only checked by the n8n CLI import.

Checks the graph (node/connection integrity, shared intake subflow, review
clears action before re-validating, eval stays read-only), that credentials and
API keys are stripped, and that the import script and Compose mount exist.
The n8n CLI import remains the authority on node types and typeVersions.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / "workflows"
IMPORT_SCRIPT = ROOT / "scripts" / "import-workflows.sh"
CODE_CONTRACT = ROOT / "scripts" / "verify-workflow-code.mjs"
COMPOSE_PATH = ROOT / "deploy" / "docker-compose.yml"


def load_workflow(name: str) -> dict:
    path = WORKFLOW_DIR / name
    assert path.exists(), f"missing workflow: {name}"
    return json.loads(path.read_text(encoding="utf-8"))


def node_map(workflow: dict) -> dict[str, dict]:
    nodes = {node["name"]: node for node in workflow["nodes"]}
    assert len(nodes) == len(workflow["nodes"]), "duplicate node names"
    return nodes


def descendants(workflow: dict, start: str) -> set[str]:
    result: set[str] = set()
    pending = [start]
    while pending:
        current = pending.pop()
        for output in workflow["connections"].get(current, {}).get("main", []):
            for connection in output or []:
                target = connection["node"]
                if target not in result:
                    result.add(target)
                    pending.append(target)
    return result


def path_exists(workflow: dict, start: str, end: str) -> bool:
    return end in descendants(workflow, start)


def contains_key(value, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(contains_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(contains_key(item, key) for item in value)
    return False


def node_inventory() -> Path | None:
    """Caller-supplied 'n8n export:nodes' file; the script never picks a path itself."""
    raw = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("N8N_NODES_PATH", "")
    return Path(raw).expanduser() if raw else None


def node_types(inventory: Path | None) -> dict[str, set[float]]:
    if inventory is None or not inventory.exists():
        return {}
    payload = json.loads(inventory.read_text(encoding="utf-8"))
    result: dict[str, set[float]] = {}
    for node in payload:
        versions = node.get("version")
        if not isinstance(versions, list):
            versions = [versions or 1]
        result.setdefault(node["name"], set()).update(float(v) for v in versions)
    return result


def validate_common(name: str, workflow: dict, types: dict[str, set[float]]) -> None:
    assert workflow["name"] == name
    assert workflow["nodes"]
    assert workflow["connections"]

    names = set(node_map(workflow))
    for source, outputs in workflow["connections"].items():
        assert source in names, f"{name}: unknown connection source {source}"
        for main_outputs in outputs.get("main", []):
            for connection in main_outputs or []:
                assert connection["node"] in names, (
                    f"{name}: unknown target {connection['node']}"
                )

    for node in workflow["nodes"]:
        if not types:
            continue
        assert node["type"] in types, f"{name}: unknown node type {node['type']}"
        assert float(node["typeVersion"]) in types[node["type"]], (
            f"{name}: unsupported {node['type']} v{node['typeVersion']}"
        )

    assert not contains_key(workflow, "credentials"), f"{name}: credentials not stripped"
    raw = json.dumps(workflow)
    assert "Bearer " not in raw
    assert "sk-" not in raw


def main() -> None:
    types = node_types(node_inventory())
    intake = load_workflow("01-invoice-intake.v1.json")
    review = load_workflow("02-invoice-review.v1.json")
    evaluation = load_workflow("03-invoice-eval.v1.json")

    validate_common("01-invoice-intake.v1", intake, types)
    validate_common("02-invoice-review.v1", review, types)
    validate_common("03-invoice-eval.v1", evaluation, types)

    intake_nodes = node_map(intake)
    assert intake_nodes["Form Trigger"]["parameters"]["responseMode"] == "lastNode"
    gmail_filters = intake_nodes["Gmail Trigger"]["parameters"]["filters"]
    assert "has:attachment" in gmail_filters["q"]
    assert "-in:trash" in gmail_filters["q"]
    assert "-in:spam" in gmail_filters["q"]
    assert "Normalize Intake" in descendants(intake, "Form Trigger")
    assert "Normalize Intake" in descendants(intake, "Gmail Get Message")
    gate = intake_nodes["Gmail Enabled?"]["parameters"]["conditions"]["conditions"][0]
    assert "GMAIL_ENABLED" in gate["leftValue"], "Gmail entry needs the documented switch"
    assert "Gmail Get Message" in descendants(intake, "Gmail Enabled?")
    assert "retryOnFail" not in json.dumps(intake), "ineffective retry config must stay out"
    assert "Write CSV" in intake_nodes
    assert "SHEETS_ENABLED" in json.dumps(intake)
    assert "Read Processed" in descendants(intake, "Sheets Enabled")
    assert "Upsert Processed" in descendants(intake, "Read Processed")
    assert "Sheets Enabled For Write" not in json.dumps(intake)
    assert "Route Outcome" in descendants(intake, "Prepare Validation Outcome")
    assert "Upsert Invoice" in descendants(intake, "Prepare Validation Outcome")
    assert "Upsert Review" in descendants(intake, "Prepare Validation Outcome")
    assert "Audit Written" in descendants(intake, "Upsert Invoice")
    assert "Audit Review" in descendants(intake, "Upsert Review")
    assert "Build Summary" in descendants(intake, "Write CSV")
    assert "service:8000/extract-text" in json.dumps(intake)
    assert "service:8000/validate" in json.dumps(intake)
    assert "api.openai.com" in json.dumps(intake)
    assert "/data/prompts" in json.dumps(intake)
    assert "/data/schemas" in json.dumps(intake)
    assert "vendor_id" in json.dumps(intake)
    assert "invoice_number_key" in json.dumps(intake)

    review_nodes = node_map(review)
    assert review_nodes["Review Trigger"]["parameters"]["event"] == "rowUpdate"
    assert "Filter Pending Action" in descendants(review, "Review Trigger")
    assert "Clear Action" in descendants(review, "Filter Pending Action")
    assert "Validate Review" in descendants(review, "Clear Action")
    assert "Prepare Reject" in descendants(review, "Clear Action")
    assert "status" in review_nodes["Filter Pending Action"]["parameters"]["jsCode"]
    assert "action" in review_nodes["Filter Pending Action"]["parameters"]["jsCode"]
    assert "attempt" in review_nodes["Clear Action"]["parameters"]["jsCode"] if "jsCode" in review_nodes["Clear Action"]["parameters"] else True
    assert "action: ''," in json.dumps(review)

    evaluation_nodes = node_map(evaluation)
    assert evaluation_nodes["Eval Webhook"]["parameters"]["httpMethod"] == "POST"
    assert evaluation_nodes["Eval Webhook"]["parameters"]["path"] == "doc2json-eval"
    forbidden = {
        "n8n-nodes-base.googleSheets",
        "n8n-nodes-base.googleSheetsTrigger",
        "n8n-nodes-base.gmail",
        "n8n-nodes-base.gmailTrigger",
    }
    assert not ({node["type"] for node in evaluation["nodes"]} & forbidden)
    assert "service:8000/extract-text" in json.dumps(evaluation)
    assert "service:8000/validate" in json.dumps(evaluation)
    assert "api.openai.com" in json.dumps(evaluation)
    assert "versions" in evaluation_nodes["Build Eval Response"]["parameters"]["jsCode"]
    assert "latency_ms" in evaluation_nodes["Build Eval Response"]["parameters"]["jsCode"]
    assert "error" in evaluation_nodes["Build Eval Response"]["parameters"]["jsCode"]

    assert IMPORT_SCRIPT.exists()
    script = IMPORT_SCRIPT.read_text(encoding="utf-8")
    assert "n8n import:workflow" in script
    assert "healthz" in script, "import script must wait for n8n readiness"
    compose = COMPOSE_PATH.read_text(encoding="utf-8")
    assert "../workflows:/data/workflows:ro" in compose
    assert "N8N_DEFAULT_BINARY_DATA_MODE:-default}" in compose, (
        "the intake leg hashes inline bytes; a pointer-based binary mode breaks doc_id"
    )
    assert "payload is not inline" in intake_nodes["Normalize Intake"]["parameters"]["jsCode"], (
        "Normalize Intake must reject non-inline binary payloads"
    )
    assert "MIN_PROMPT_CHARS" in intake_nodes["Bundle Prompts"]["parameters"]["jsCode"], (
        "Bundle Prompts must reject placeholder-length prompts"
    )

    node = shutil.which("node")
    if node and CODE_CONTRACT.exists():
        result = subprocess.run(
            [node, str(CODE_CONTRACT)], capture_output=True, text=True, cwd=ROOT
        )
        assert result.returncode == 0, (
            f"code-node contract failed:\n{result.stdout}\n{result.stderr}"
        )
        print("code-node contract: both binary modes resolve, placeholders fail")
    else:
        print(
            "warning: node or scripts/verify-workflow-code.mjs unavailable, "
            "code-node binary-mode contract unchecked",
            file=sys.stderr,
        )

    print("workflow acceptance: 3 workflows, graph rules and import setup verified")
    if not types:
        print(
            "warning: node inventory missing, typeVersion unchecked "
            "(export 'n8n export:nodes' output and pass it as an argument or via N8N_NODES_PATH)",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()