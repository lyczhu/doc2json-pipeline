#!/usr/bin/env node
// Runs the real jsCode of the two config-loading Code nodes against both n8n
// binary shapes, so a binary-data-mode change cannot silently hand the model a
// placeholder as its system prompt. Usage: node scripts/verify-workflow-code.mjs
import { readFileSync, writeFileSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const workflow = JSON.parse(
  readFileSync(join(root, "workflows", "01-invoice-intake.v1.json"), "utf8")
);
const require = createRequire(import.meta.url);

function codeOf(name) {
  const node = workflow.nodes.find((item) => item.name === name);
  if (!node) throw new Error(`node ${name} missing from workflow 01`);
  return node.parameters.jsCode;
}

function run(code, items, refs) {
  // The compiled string always comes from this repository's own workflow JSON;
  // never point this script at files from outside the repo.
  const $input = { all: () => items };
  const $env = {};
  const $ = (name) => {
    if (!refs[name]) throw new Error(`node reference '${name}' is not resolvable`);
    return { first: () => refs[name] };
  };
  return new Function("require", "$input", "$env", "$", code)(require, $input, $env, $);
}

const dir = mkdtempSync(join(tmpdir(), "doc2json-binmode-"));
const long = (marker) => `${marker}\n${"prompt body ".repeat(40)}`; // well over 200 chars
const files = {
  "classification-v1.0.md": long("# classification prompt"),
  "extraction-v1.1.md": long("# extraction prompt"),
  "document_classification.schema.json": JSON.stringify({ type: "object" }),
  "invoice.schema.json": JSON.stringify({ type: "object" }),
};
for (const [name, text] of Object.entries(files)) writeFileSync(join(dir, name), text);

const b64 = (name) => Buffer.from(files[name], "utf8").toString("base64");
const asItems = (names, mode) =>
  names.map((name) => ({
    json: { fileName: name },
    binary: {
      data:
        mode === "base64"
          ? { data: b64(name), fileName: name }
          : { data: "filesystem-v2", directory: dir, fileName: name },
    },
  }));

const checks = [];
const check = (label, fn) => {
  try {
    fn();
    checks.push(`ok   ${label}`);
  } catch (error) {
    checks.push(`FAIL ${label}: ${error.message}`);
    process.exitCode = 1;
  }
};
const throws = (fn, pattern) => {
  let error = null;
  try {
    fn();
  } catch (caught) {
    error = caught;
  }
  if (!error) throw new Error(`expected a throw matching ${pattern}, got none`);
  if (!pattern.test(error.message)) {
    throw new Error(`expected ${pattern}, got: ${error.message}`);
  }
};

const prompts = codeOf("Bundle Prompts");
const configs = codeOf("Bundle Config");
const refs = { "Normalize Intake": { json: { doc_id: "x".repeat(64) } } };

check("Bundle Prompts reads base64-mode binaries", () => {
  const out = run(prompts, asItems(Object.keys(files).slice(0, 2), "base64"), refs)[0].json;
  if (out.classification_prompt !== files["classification-v1.0.md"]) throw new Error("content mismatch");
  if (!out.extraction_prompt.includes("extraction prompt")) throw new Error("extraction prompt lost");
});

check("Bundle Prompts reads filesystem-mode binaries", () => {
  const out = run(prompts, asItems(Object.keys(files).slice(0, 2), "filesystem"), refs)[0].json;
  if (out.classification_prompt === "filesystem-v2") throw new Error("placeholder leaked into the prompt");
  if (out.classification_prompt.length < 200) throw new Error(`prompt too short: ${out.classification_prompt.length}`);
});

check("Bundle Prompts fails loudly on an unresolved placeholder", () => {
  const items = [
    { json: { fileName: "classification-v1.0.md" }, binary: { data: { data: "filesystem-v2", fileName: "classification-v1.0.md" } } },
    ...asItems(["extraction-v1.1.md"], "base64"),
  ];
  throws(() => run(prompts, items, refs), /unsupported binary shape/);
});

check("Bundle Prompts rejects a truncated prompt file", () => {
  const items = asItems(["classification-v1.0.md", "extraction-v1.1.md"], "base64");
  items[0].binary.data.data = Buffer.from("stub", "utf8").toString("base64");
  throws(() => run(prompts, items, refs), /too short/);
});

check("Bundle Prompts fails when a prompt is not mounted", () => {
  throws(() => run(prompts, asItems(["extraction-v1.1.md"], "base64"), refs), /is not mounted/);
});

check("Bundle Config parses schemas from filesystem-mode binaries", () => {
  const out = run(configs, asItems(Object.keys(files).slice(2), "filesystem"), {
    "Bundle Prompts": { json: { doc: {}, classification_prompt: long("a"), extraction_prompt: long("b") } },
  })[0].json;
  if (out.classification_schema.type !== "object") throw new Error("classification schema lost");
  if (out.invoice_schema.type !== "object") throw new Error("invoice schema lost");
});

check("Bundle Config fails loudly on an unresolved placeholder", () => {
  const items = [
    { json: { fileName: "invoice.schema.json" }, binary: { data: { data: "filesystem-v2", fileName: "invoice.schema.json" } } },
    ...asItems(["document_classification.schema.json"], "base64"),
  ];
  throws(() => run(configs, items, { "Bundle Prompts": { json: {} } }), /unsupported binary shape/);
});

// Workflow 03 repeats the same config subflow; a leaked placeholder there would
// quietly corrupt the evaluation numbers instead of a single document.
const evalWorkflow = JSON.parse(
  readFileSync(join(root, "workflows", "03-invoice-eval.v1.json"), "utf8")
);
const evalCodeOf = (name) => {
  const node = evalWorkflow.nodes.find((item) => item.name === name);
  if (!node) throw new Error(`node ${name} missing from workflow 03`);
  return node.parameters.jsCode;
};
const evalRefs = { "Capture Eval Request": { json: { case: "case-1" } } };

check("03 Bundle Prompts reads filesystem-mode binaries", () => {
  const out = run(evalCodeOf("Bundle Prompts"), asItems(Object.keys(files).slice(0, 2), "filesystem"), evalRefs)[0].json;
  if (out.classification_prompt === "filesystem-v2") throw new Error("placeholder leaked into the prompt");
  if (out.classification_prompt.length < 200) throw new Error("prompt too short");
});

check("03 Bundle Prompts fails when a prompt is not mounted", () => {
  throws(() => run(evalCodeOf("Bundle Prompts"), asItems(["extraction-v1.1.md"], "base64"), evalRefs), /is not mounted/);
});

check("03 Bundle Config fails loudly on an unresolved placeholder", () => {
  const items = [
    { json: { fileName: "invoice.schema.json" }, binary: { data: { data: "filesystem-v2", fileName: "invoice.schema.json" } } },
    ...asItems(["document_classification.schema.json"], "base64"),
  ];
  throws(() => run(evalCodeOf("Bundle Config"), items, { "Bundle Prompts": { json: {} } }), /unsupported binary shape/);
});

// The document leg hashes bytes inside a Code node: it only works while the
// payload travels inline, and must refuse a filesystem-mode pointer.
const intake = codeOf("Normalize Intake");
const inlinePdf = Buffer.concat([
  Buffer.from("%PDF-1.4\n", "latin1"),
  Buffer.alloc(2048, 0x20),
]);

check("Normalize Intake accepts an inline PDF payload", () => {
  const items = [
    {
      json: { source: "upload" },
      binary: { document: { data: inlinePdf.toString("base64"), fileName: "a.pdf", mimeType: "application/pdf" } },
    },
  ];
  const out = run(intake, items, {})[0].json;
  if (out.file_size !== inlinePdf.length) throw new Error(`size ${out.file_size} != ${inlinePdf.length}`);
  if (!/^[0-9a-f]{64}$/.test(out.doc_id)) throw new Error("doc_id is not a sha256");
});

check("Normalize Intake refuses a filesystem-mode pointer instead of hashing it", () => {
  // Mirrors the runtime shape: Code nodes do not see fileSize, only the pointer.
  const cases = [
    "filesystem-v2:workflows/Cf72zk7vf8LIlSrw/executions/1/binary_data/9f0e",
    "filesystem-v2",
    "database:42",
  ];
  for (const pointer of cases) {
    const items = [
      {
        json: { source: "upload" },
        binary: { document: { data: pointer, fileName: "a.pdf", mimeType: "application/pdf" } },
      },
    ];
    throws(() => run(intake, items, {}), /payload is not inline/);
  }
});

check("Normalize Intake leaves corrupt-but-complete PDFs to the service", () => {
  const junk = Buffer.from("not a pdf at all, but fully delivered", "utf8");
  const items = [
    {
      json: { source: "upload" },
      binary: { document: { data: junk.toString("base64"), fileName: "a.pdf", mimeType: "application/pdf" } },
    },
  ];
  const out = run(intake, items, {})[0].json;
  if (out.file_size !== junk.length) throw new Error("payload should pass through untouched");
  if (!/^[0-9a-f]{64}$/.test(out.doc_id)) throw new Error("doc_id missing");
});

console.log(checks.join("\n"));
console.log(
  process.exitCode
    ? "\nn8n code-node contract: FAILED"
    : `\nn8n code-node contract: ${checks.length} checks passed`
);
