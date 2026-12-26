const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const ts = require("typescript");

function client(apiRequest) {
  const source = fs.readFileSync(path.join(__dirname, "lib/api/agents.ts"), "utf8");
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  });
  const exports = {};
  new Function("exports", "require", outputText)(exports, () => ({ apiRequest }));
  return exports;
}

const auth = { workspaceId: "workspace", accessToken: "synthetic" };

test("confirmation forwards the server digest without resubmitting the preview", async () => {
  const digest = "ab".repeat(32);
  const calls = [];
  const api = client(async (url, token, options) => {
    calls.push([url, token, options]);
    return { resolved_spec_hash: digest, resolved_spec: { prompt: "preview" } };
  });
  const preview = await api.preflightAgent(auth, "agent");
  await api.publishAgent(auth, "agent", preview.resolved_spec_hash);
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[1], [
    "/api/v1/workspaces/workspace/agents/agent/publish",
    auth.accessToken,
    { method: "POST", body: { expected_resolved_spec_hash: digest } },
  ]);
});

test("a missing or malformed preview cannot trigger an unconditional request", () => {
  let calls = 0;
  const api = client(() => calls++);
  for (const invalid of [undefined, null, "", "x".repeat(64)]) {
    assert.throws(() => api.publishAgent(auth, "agent", invalid), /preview hash/);
  }
  assert.equal(calls, 0);
});
