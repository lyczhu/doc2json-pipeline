#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
compose_file="$repo_root/deploy/docker-compose.yml"
cd "$repo_root"

if [ ! -f deploy/.env ]; then
  echo "deploy/.env is missing: copy deploy/.env.example to deploy/.env and fill in the required values" >&2
  exit 1
fi

compose() { docker compose -f "$compose_file" "$@"; }

# n8n migrates its database on first boot; importing while that runs crashes the
# migration with a duplicate-column error. Wait for the HTTP endpoint instead.
echo "waiting for n8n to become ready..."
deadline=$((SECONDS + 180))
until compose exec -T n8n wget -q -O /dev/null http://127.0.0.1:5678/healthz 2>/dev/null; do
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "n8n was not ready within 180s; check 'docker compose -f deploy/docker-compose.yml logs n8n'" >&2
    exit 1
  fi
  sleep 3
done

# The importer has no --id flag and there is no delete command: importing a file
# whose name already exists would add a duplicate. Import a copy carrying the
# existing id instead, which updates that workflow in place. n8n deactivates
# whatever it imports, so workflows that were published are published again.
compose exec -T n8n sh -s <<'REMOTE'
set -eu

cat > /tmp/bind_credentials.js <<'JS'
const fs = require("fs");

const [, , workflowPath, credentialsPath] = process.argv;
const workflow = JSON.parse(fs.readFileSync(workflowPath, "utf8"));

let credentials = [];
try {
  const parsed = JSON.parse(fs.readFileSync(credentialsPath, "utf8"));
  credentials = Array.isArray(parsed) ? parsed : [parsed];
} catch (error) {
  credentials = [];
}

const NODE_TYPE_CREDENTIAL = {
  "n8n-nodes-base.googleSheets": "googleSheetsOAuth2Api",
  "n8n-nodes-base.googleSheetsTrigger": "googleSheetsTriggerOAuth2Api",
  "n8n-nodes-base.gmail": "gmailOAuth2",
  "n8n-nodes-base.gmailTrigger": "gmailOAuth2",
};

// Several nodes share httpHeaderAuth; the URL tells which key belongs to them.
// LLM_BASE_URL is a switchable endpoint, so it accepts any LLM-flavoured name.
const URL_HINTS = [
  [/LLM_BASE_URL/, /openai|deepseek|ds|llm/i],
  [/api\.openai\.com/i, /openai/i],
  [/api\.deepseek\.com/i, /deepseek|ds/i],
  [/extract-text|\/validate/i, /ocr/i],
];

function requiredType(node) {
  if (NODE_TYPE_CREDENTIAL[node.type]) return NODE_TYPE_CREDENTIAL[node.type];
  const parameters = node.parameters || {};
  if (parameters.authentication === "genericCredentialType" && parameters.genericAuthType) {
    return parameters.genericAuthType;
  }
  return null;
}

const ambiguous = new Set();
const mismatched = [];

function hintFor(node) {
  const url = String((node.parameters || {}).url || "");
  return URL_HINTS.find(([urlPattern]) => urlPattern.test(url)) || null;
}

function pick(type, node, hint) {
  const candidates = credentials.filter((credential) => credential.type === type);
  if (!candidates.length) return null;

  if (hint) {
    const preferred = candidates.filter((credential) => hint[1].test(credential.name || ""));
    // A node that talks to a known API only gets a credential named for it,
    // otherwise the wrong secret would be sent to that API.
    if (!preferred.length) {
      mismatched.push(
        `${node.name} (${String((node.parameters || {}).url || "")}) wants ${hint[1]}, available: ${candidates
          .map((credential) => credential.name)
          .join(", ")}`
      );
      return null;
    }
    return preferred[0];
  }

  if (candidates.length === 1) return candidates[0];
  ambiguous.add(`${type} (${candidates.map((credential) => credential.name).join(", ")})`);
  return candidates[0];
}

const bound = {};
const missing = new Set();

for (const node of workflow.nodes || []) {
  const type = requiredType(node);
  if (!type) continue;

  const hint = hintFor(node);
  const existing = node.credentials && node.credentials[type];
  if (existing && (!hint || hint[1].test(existing.name || ""))) continue;

  const credential = pick(type, node, hint);
  if (!credential) {
    if (existing) {
      // Drop a binding that belongs to another API rather than leak its secret.
      delete node.credentials[type];
    }
    missing.add(type);
    continue;
  }
  node.credentials = {
    ...(node.credentials || {}),
    [type]: { id: credential.id, name: credential.name },
  };
  bound[type] = (bound[type] || 0) + 1;
}

fs.writeFileSync(workflowPath, JSON.stringify(workflow));

const summary = Object.entries(bound).map(([type, count]) => `${type} x${count}`).join(", ");
if (summary) console.log(`  bound ${summary}`);
if (missing.size) {
  console.error(`  warning: no credential for ${[...missing].join(", ")} - bind those nodes manually`);
}
for (const entry of mismatched) {
  console.error(`  warning: ${entry}`);
}
for (const entry of ambiguous) {
  console.error(`  warning: several ${entry} credentials exist; the first one was used`);
}
JS

existing=$(n8n list:workflow || true)
active_ids=$(n8n list:workflow --active=true --onlyId || true)

credentials_file=/tmp/credentials.json
bind_ready=false
if n8n export:credentials --all --output="$credentials_file" >/dev/null 2>&1 && [ -s "$credentials_file" ]; then
  bind_ready=true
else
  echo "warning: no credentials found in n8n, importing without binding" >&2
fi

bind_credentials() {
  if [ "$bind_ready" = true ]; then
    node /tmp/bind_credentials.js "$1" "$credentials_file"
  fi
}

lookup_id() {
  printf '%s\n' "$existing" | awk -F'|' -v name="$1" '$2 == name { print $1; exit }'
}

count_matches() {
  printf '%s\n' "$existing" | awk -F'|' -v name="$1" '$2 == name { seen++ } END { print seen + 0 }'
}

is_active() {
  [ -n "$active_ids" ] && printf '%s\n' "$active_ids" | grep -qx "$1"
}

workflow_name() {
  node -e 'console.log(JSON.parse(require("fs").readFileSync(process.argv[1], "utf8")).name)' "$1"
}

with_id() {
  node -e '
    const fs = require("fs");
    const [source, id, target] = process.argv.slice(1);
    const workflow = JSON.parse(fs.readFileSync(source, "utf8"));
    workflow.id = id;
    fs.writeFileSync(target, JSON.stringify(workflow));
  ' "$1" "$2" "$3"
}

# The repo JSON has credentials stripped, so a plain re-import would drop the
# bindings already made in n8n. Copy them back from the current workflow.
merge_credentials() {
  node -e '
    const fs = require("fs");
    const [stagedPath, currentPath] = process.argv.slice(1);
    const staged = JSON.parse(fs.readFileSync(stagedPath, "utf8"));
    const parsed = JSON.parse(fs.readFileSync(currentPath, "utf8"));
    const current = Array.isArray(parsed) ? parsed[0] : parsed;
    const bound = new Map();
    for (const node of (current && current.nodes) || []) {
      if (node.credentials) bound.set(node.name, node.credentials);
    }
    let restored = 0;
    for (const node of staged.nodes || []) {
      const credentials = bound.get(node.name);
      if (credentials) {
        node.credentials = credentials;
        restored += 1;
      }
    }
    fs.writeFileSync(stagedPath, JSON.stringify(staged));
    console.log(`  credentials restored on ${restored} node(s)`);
  ' "$1" "$2"
}

for workflow in /data/workflows/*.v*.json; do
  name=$(workflow_name "$workflow")
  id=$(lookup_id "$name")
  staged="/tmp/import-$(basename "$workflow")"

  if [ -z "$id" ]; then
    cp "$workflow" "$staged"
    bind_credentials "$staged"
    echo "create $name"
    n8n import:workflow --input="$staged" >/dev/null
    rm -f "$staged"
    continue
  fi

  duplicates=$(count_matches "$name")
  if [ "$duplicates" -gt 1 ]; then
    echo "warning: $duplicates workflows are named '$name'; updating $id — delete the extras in the n8n UI" >&2
  fi

  current="/tmp/current-$id.json"
  with_id "$workflow" "$id" "$staged"
  if n8n export:workflow --id="$id" --output="$current" >/dev/null 2>&1; then
    merge_credentials "$staged" "$current"
  fi
  rm -f "$current"
  bind_credentials "$staged"

  echo "update $name ($id)"
  n8n import:workflow --input="$staged" >/dev/null
  rm -f "$staged"

  if is_active "$id"; then
    if n8n publish:workflow --id="$id" >/dev/null 2>&1; then
      echo "republished $id"
    else
      echo "warning: $id was active but could not be republished" >&2
    fi
  fi
done

rm -f "$credentials_file" /tmp/bind_credentials.js
REMOTE

echo "done: workflows in n8n ->"
compose exec -T n8n n8n list:workflow