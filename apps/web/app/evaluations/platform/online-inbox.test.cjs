const assert = require("node:assert/strict");
const test = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

function load(fileName, imports, fetch) {
  const source = fs.readFileSync(path.join(__dirname, fileName), "utf8");
  const code = ts.transpileModule(source, {
    fileName,
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  new Function("exports", "require", "fetch", "process", code)(exports, name => imports[name] ?? require(name), fetch, { env: {} });
  return exports;
}

const auth = { workspaceId: "space/1", accessToken: "synthetic" };
const row = {
  sample_id: "s/1", run_id: "run-1", policy_id: "p", created_at: "2026-01-01",
  group: "risk", signals: ["RUN_FAILURE"], run_status: "FAILED",
  feedback_id: null, feedback_status: null, review_version: null, imported_version_id: null,
};
const pending = { ...row, feedback_id: "f/1", feedback_status: "PENDING", review_version: 1 };
const approved = { ...pending, feedback_status: "APPROVED", review_version: 2 };

function fixture(status = 200) {
  const calls = [];
  const client = load("../../../lib/api/client.ts", {}, async (url, init) => {
    assert.equal(init.headers.Authorization, "Bearer synthetic");
    calls.push([url, init.method, init.body && JSON.parse(init.body)]);
    return Response.json(status === 200 ? { id: "draft", dataset_id: "dev" }
      : { error: { code: "FEEDBACK_REVIEW_CONFLICT", message: "private example" } }, { status });
  });
  const api = load("online-inbox-api.ts", { "@/lib/api/client": client });
  return { calls, api };
}

test("requires all three workspace permissions, including while access loads", () => {
  const { api } = fixture();
  const all = ["workspace_read", "evaluation_read", "evaluation_manage"];
  assert.ok(api.canUseInbox(all));
  assert.ok(!api.canUseInbox(null));
  for (const permission of all) assert.ok(!api.canUseInbox(all.filter(p => p !== permission)));
});

test("separate pages, one correction, versioned review and DEV draft only", async () => {
  const { api, calls } = fixture();
  await api.listSamples(auth, "risk", 0);
  await api.listSamples(auth, "ordinary", api.pageSize);
  await api.sendCorrection(auth, row, "FACTUAL", " correction ");
  await api.reviewCorrection(auth, pending, "APPROVED");
  const result = await api.importCorrection(auth, approved, "dev", "base");
  assert.equal(result.id, "draft");
  const root = "/api/v1/workspaces/space%2F1";
  assert.deepEqual(calls, [
    [root + "/evaluation/online-inbox?group=risk&limit=10&offset=0", "GET", undefined],
    [root + "/evaluation/online-inbox?group=ordinary&limit=10&offset=10", "GET", undefined],
    [root + "/evaluation/online-inbox/s%2F1/feedback", "POST", { category: "FACTUAL", rating: -1, comment: "", corrected_answer: "correction" }],
    [root + "/feedback/f%2F1/review", "POST", { expected_version: 1, decision: "APPROVED" }],
    [root + "/feedback/f%2F1/import-dev", "POST", { dataset_id: "dev", base_version_id: "base", expected_review_version: 2 }],
  ]);
});

test("empty, rejected, incomplete and already imported records cannot bypass review", async () => {
  const { api, calls } = fixture();
  await assert.rejects(api.sendCorrection(auth, row, "OTHER", "  "));
  await assert.rejects(api.sendCorrection(auth, pending, "OTHER", "new"));
  await assert.rejects(api.reviewCorrection(auth, approved, "REJECTED"));
  await assert.rejects(api.reviewCorrection(auth, { ...pending, review_version: 0 }, "APPROVED"));
  for (const item of [row, pending, { ...approved, feedback_status: "REJECTED" },
    { ...approved, review_version: null }, { ...approved, review_version: 0 }, { ...approved, imported_version_id: "draft" }]) {
    await assert.rejects(api.importCorrection(auth, item, "dev", "base"));
  }
  assert.equal(calls.length, 0);
});

test("review conflict is surfaced without replay", async () => {
  const { api, calls } = fixture(409);
  await assert.rejects(api.reviewCorrection(auth, pending, "REJECTED"), { status: 409 });
  assert.equal(calls.length, 1);
  assert.equal(calls[0][2].decision, "REJECTED");
});

test("both locales render metadata, actionable states and no personal content", () => {
  const { api } = fixture();
  const items = [row, pending, approved].map((item, index) => ({
    ...item, sample_id: String(index), comment: "private-comment", corrected_answer: "private-answer",
    input: "private-input", output: "private-output",
  }));
  for (const locale of ["zh-CN", "en-US"]) {
    let error = null;
    const Inbox = load("online-inbox.tsx", {
      "./online-inbox-api": api,
      "@/i18n/provider": { useI18n: () => ({ locale, t: k => k, formatDateTime: v => v }) },
      "@/hooks/use-workspace-data": {
        useWorkspaceData: () => ({ loaded: true, data: { items, has_more: true } }),
        useWorkspaceMutation: () => ({ error }),
      },
      "@/components/ui/states": { Panel: ({ children }) => children },
      "@/components/ui/status-badge": { default: ({ status }) => status },
      "@/components/ui/technical-details": { default: ({ value }) => JSON.stringify(value) },
      "@/components/ui/select": {},
      "next/link": { default: ({ href, children }) => React.createElement("a", { href }, children) },
      "@/lib/api/evaluation": {}, "@/lib/api/feedback": {},
    }).default;
    const html = renderToStaticMarkup(React.createElement(Inbox));
    assert.match(html, locale === "zh-CN" ? /运行失败/ : /Run failed/);
    assert.match(html, locale === "zh-CN" ? />审核</ : />Review</);
    assert.match(html, /feedback.importToDev/);
    assert.match(html, /snapshotPreview.next/);
    assert.doesNotMatch(html, /private-/);
    for (const status of [401, 403, 404]) {
      error = { status, message: "private-error" };
      const denied = renderToStaticMarkup(React.createElement(Inbox));
      assert.match(denied, /role="alert"/);
      assert.doesNotMatch(denied, /private-|run-1|feedback.importToDev/);
    }
  }
});
