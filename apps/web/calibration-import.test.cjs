// Offline synthetic files, actual TS adapter and drawer, React server markup.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { randomUUID } = require("node:crypto");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const ts = require("typescript");

const endpoint = "/api/v1/workspaces/w%2F1/evaluation/calibration-runs";
const expires = "2099-01-01T00:00:00Z";
const seat = n => ({ actor_id: randomUUID(), person_hash: String(n).repeat(64),
  qualification_hash: String(n + 3).repeat(64) });
function batch() {
  return { profile_id: randomUUID(), rubric_version_id: randomUUID(), opaque_keys: true,
    scorer_id: "demo", model: "demo", prompt_version: "1", language: "en",
    assigned_panel: { reviewers: [seat(1), seat(2)], adjudicator: seat(3), expires_at: expires },
    samples: [1, 2].map(n => ({ key: String(n), family_id: String(n), split: "HOLDOUT",
      prompt: "PRIVATE-" + n, answer: "PRIVATE", reference: "PRIVATE", prediction: "REJECT" })) };
}
const info = { route: "OFFLINE_V2_FORMAT", sample_count: 2, holdout_count: 2, holdout_families: 2,
  expires_at: expires, minimum_negative_families: { HIGH: 59, CRITICAL: 149 } };
const response = (result, status = 200) => ({ status, json: async () => result });
const fileOf = b => new Blob([JSON.stringify(b)]);
// Synthetic shape only. No keys or real signed material.
const origin = { version: "panel-origin-v1", judge_identity_hash: "0a".repeat(32),
  evidence_hash: "b3".repeat(32), signature: "4c".repeat(64) };
const signedInfo = { ...info, route: "SIGNED_OFFLINE_V2" };
const compiled = new Map();
function mount(locale = "en-US") {
  const session = { workspaceId: "w/1", userId: randomUUID(), sessionId: 1,
    accessToken: "synthetic", connected: true, permissions: ["evaluation_manage"] };
  const events = new EventTarget(), wire = [], replies = [];
  let tree, hooks = [], index, key, cleanup, timer, refreshed = 0, now = Date.now();
  const react = { ...React,
    useRef(value) { return hooks[index++] ??= { current: value }; },
    useState(initial) {
      const i = index++, state = hooks;
      if (!(i in state)) state[i] = initial;
      return [state[i], value => { state[i] = value; }];
    },
    useLayoutEffect(effect) { cleanup ??= effect(); },
  };
  const mocks = { react, "react/jsx-runtime": require("react/jsx-runtime"),
    "@/lib/api/client": { apiBaseUrl: "" },
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ locale }) },
  };
  function load(file) {
    if (!compiled.has(file)) {
      const code = ts.transpileModule(readFileSync(path.join(__dirname, file), "utf8"), {
        fileName: file, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
          jsx: ts.JsxEmit.ReactJSX },
      }).outputText;
      compiled.set(file, new Function("exports", "require", "window", "fetch", "setTimeout", "clearTimeout", "Date", code));
    }
    const out = {};
    compiled.get(file)(out, name => mocks[name], events, async (url, options) => {
      wire.push({ url, ...options });
      return replies.shift();
    }, fn => { timer = fn; return 1; }, () => { timer = null; }, class extends Date { static now() { return now; } });
    return out;
  }
  const api = mocks["@/lib/api/calibration-import"] = load("lib/api/calibration-import.ts");
  const Drawer = load("components/evaluation/calibration-import.tsx").default;
  function render() {
    const next = Drawer({ onCreated: async () => { refreshed++; } });
    if (key !== next?.key) {
      cleanup?.();
      cleanup = null;
      key = next?.key;
      hooks = [];
    }
    index = 0;
    tree = next && next.type(next.props);
    if (tree) tree.props.ref.current ??= { open: true };
  }
  function* nodes(node) {
    if (Array.isArray(node)) { for (const child of node) yield* nodes(child); }
    if (!React.isValidElement(node)) return;
    yield node;
    yield* nodes(node.props.children);
  }
  const button = label => [...nodes(tree)].find(n => n.type === "button" && n.props.children === label)?.props;
  const input = type => [...nodes(tree)].find(n => n.props.type === type)?.props;
  const check = () => { input("checkbox").onChange({ currentTarget: { checked: true } }); render(); };
  const choose = file => { input("file").onChange({ currentTarget: { files: [file] } }); render(); };
  const click = async label => {
    const b = button(label);
    assert.ok(b && !b.disabled, label);
    await b.onClick();
    render();
  };
  const preview = async (route = info.route) => {
    choose(fileOf(batch()));
    check();
    replies.push(response({ ...info, route }));
    await click(locale === "zh-CN" ? "预检文件" : "Preview batch");
  };
  render();
  return { session, wire, replies, api, render, button, check, choose, click, preview,
    html: () => renderToStaticMarkup(tree), refreshed: () => refreshed,
    sleep: () => { now += 16 * 60_000; }, timeout: () => { timer(); render(); },
    after: ms => new Date(now + ms).toISOString(), advance: ms => { now += ms; },
    hide: () => { events.dispatchEvent(new Event("pagehide")); render(); },
    close() {
      tree.props.ref.current.open = false;
      tree.props.onToggle({ currentTarget: tree.props.ref.current });
      render();
    },
  };
}

test("selection is local, preview and create share only the reserialized validated object", async () => {
  const p = mount();
  const data = batch();
  // Quoted syntax, backslashes and escapes inside a value are not object members.
  data.samples[0].prompt = 'PRIVATE "samples": [{"a": 1}], \\ : \\\\" 東京 😃';
  data.samples[1].answer = 'PRIVATE\\';
  const raw = JSON.stringify(data, null, 2)
    .replace('"samples":', '"sampl\\u0065s":')
    .replace('東京', '\\u6771\\u4eac');
  let reads = 0;
  p.choose({ size: Buffer.byteLength(raw), arrayBuffer: async () => {
    reads++; return new TextEncoder().encode(raw).buffer;
  } });
  assert.equal(reads, 0);
  assert.equal(p.button("Preview batch").disabled, true);
  await p.button("Preview batch").onClick();
  assert.equal(p.wire.length, 0);
  p.check();
  p.replies.push(response({ ...info, extra: "PRIVATE" }));
  const preview = p.button("Preview batch").onClick;
  await Promise.all([preview(), preview()]);
  p.render();
  assert.equal(reads, 1);
  assert.match(p.html(), /2 holdout families.*59.*149.*Offline v2 format/);
  assert.doesNotMatch(p.html(), /PRIVATE|REJECT|[a-f0-9]{64}/);
  assert.equal(p.button("Create calibration batch").disabled, true);
  await p.button("Create calibration batch").onClick();
  assert.equal(p.wire.length, 1);
  p.check();
  p.replies.push(response({ id: randomUUID(), samples: ["PRIVATE"] }, 201));
  const create = p.button("Create calibration batch").onClick;
  await Promise.all([create(), create()]);
  p.render();
  assert.equal(p.refreshed(), 1);
  assert.match(p.html(), /batch created/);
  assert.doesNotMatch(p.html(), /PRIVATE|Create calibration batch/);
  assert.deepEqual(p.wire.map(r => r.url), [endpoint + "/preview", endpoint]);
  for (const r of p.wire) {
    assert.equal(r.method, "POST");
    assert.notEqual(r.body, raw);
    assert.equal(r.body, JSON.stringify(data));
    assert.equal(r.cache, "no-store");
    assert.equal(r.redirect, "error");
  }
});

test("the workspace verifies origin before confirmation and both requests retain the same complete batch", async () => {
  for (const zh of [true, false]) {
    const p = mount(zh ? "zh-CN" : "en-US");
    const data = { ...batch(), prediction_origin: origin };
    const submit = zh ? "创建校准批次" : "Create calibration batch";
    p.choose(fileOf(data));
    p.check();
    assert.equal(p.wire.length, 0);
    assert.doesNotMatch(p.html(), /已核验预测来源|Prediction origin verified/);
    p.replies.push(response({ ...signedInfo, prediction_origin: origin, private: "PRIVATE" }));
    await p.click(zh ? "预检文件" : "Preview batch");
    assert.match(p.html(), zh ? /当前工作区已核验预测来源.*仅确认受信签发方提交.*仍须核实评者身份、独立性和业务资质/ :
      /Prediction origin verified in this workspace.*only that a trusted issuer submitted.*reviewer identities, independence and domain qualifications separately/);
    assert.match(p.html(), zh ? /预检不判定校准或发布通过/ : /Preview cannot approve calibration or release/);
    assert.doesNotMatch(p.html(), /PRIVATE|REJECT|[a-f0-9]{64}|signature|panel-origin-v1|仅宜演练|rehearsal only/);
    assert.equal(p.button(submit).disabled, true);
    await p.button(submit).onClick();
    assert.equal(p.wire.length, 1);
    p.check();
    p.replies.push(response({ id: randomUUID(), prediction_origin: origin }, 201));
    await p.click(submit);
    assert.deepEqual(p.wire.map(r => r.url), [endpoint + "/preview", endpoint]);
    assert.equal(p.wire[0].body, JSON.stringify(data));
    assert.equal(p.wire[1].body, p.wire[0].body);
    assert.equal(p.refreshed(), 1);
    assert.doesNotMatch(p.html(), /PRIVATE|[a-f0-9]{64}|signature|panel-origin-v1/);
  }
});

test("malformed or duplicated origin fields fail locally, without stripping them for a retry", async () => {
  const invalid = [null, false, "PRIVATE", [], {}, { ...origin, extra: "PRIVATE" },
    { ...origin, version: "panel-origin-v2" }, { ...origin, version: ["panel-origin-v1"] }];
  for (const field of Object.keys(origin)) {
    const without = { ...origin };
    delete without[field];
    invalid.push(without);
    if (field === "version") continue;
    const v = origin[field];
    for (const bad of [v.toUpperCase(), v.slice(1), v + "0", "g" + v.slice(1), v + "\n", [v], 1, null]) {
      invalid.push({ ...origin, [field]: bad });
    }
  }
  const valid = JSON.stringify({ ...batch(), prediction_origin: origin });
  const cases = invalid.map(prediction_origin => fileOf({ ...batch(), prediction_origin }));
  cases.push(new Blob(['{"prediction_\\u006frigin":{"extra":"PRIVATE"},' + valid.slice(1)]),
    new Blob([valid.replace('"signature":', '"sign\\u0061ture":"PRIVATE","signature":')]));
  const p = mount();
  for (const file of cases) {
    p.choose(file); p.check(); await p.click("Preview batch");
    assert.equal(p.wire.length, 0);
    assert.match(p.html(), /File not sent/);
    assert.doesNotMatch(p.html(), /PRIVATE|[a-f0-9]{64}|Create calibration batch/);
  }
});

test("a mismatched origin route or server rejection cannot promote, downgrade or retry a batch", async () => {
  for (const reply of [response(info), response({ ...info, route: "BOUND_WORKER" }),
    response({ ...info, route: "OTHER_FORMAT" }), response({ ...info, route: "PRIVATE" }),
    response({ detail: "PRIVATE" }, 422), response({ detail: "PRIVATE" }, 403)]) {
    const p = mount();
    const data = { ...batch(), prediction_origin: origin };
    p.choose(fileOf(data)); p.check(); p.replies.push(reply);
    await p.click("Preview batch");
    assert.equal(p.wire.length, 1);
    assert.equal(p.wire[0].body, JSON.stringify(data));
    assert.match(p.html(), /Preview unconfirmed/);
    assert.doesNotMatch(p.html(), /Create calibration batch|Prediction origin verified|PRIVATE|[a-f0-9]{64}/);
  }
  const p = mount();
  await p.preview("SIGNED_OFFLINE_V2");
  assert.match(p.html(), /Preview unconfirmed/);
  assert.equal(p.button("Create calibration batch"), undefined);
  assert.equal(Object.hasOwn(JSON.parse(p.wire[0].body), "prediction_origin"), false);
});

test("origin verification stays bound to one file and workspace, including on creation failure", async () => {
  for (const change of ["workspace", "file", "failure"]) {
    const p = mount();
    p.choose(fileOf({ ...batch(), prediction_origin: origin })); p.check();
    p.replies.push(response(signedInfo));
    await p.click("Preview batch");
    p.check();
    const submit = p.button("Create calibration batch").onClick;
    if (change === "workspace") {
      p.session.workspaceId = "other"; p.render();
      await submit();
      assert.equal(p.wire.length, 1);
    } else if (change === "file") {
      await p.preview();
      await submit();
      assert.equal(p.wire.length, 2);
      assert.equal(p.wire[1].url, endpoint + "/preview");
      assert.equal(Object.hasOwn(JSON.parse(p.wire[1].body), "prediction_origin"), false);
      assert.match(p.html(), /rehearsal only/);
      assert.equal(p.button("Create calibration batch").disabled, true);
    } else {
      p.replies.push(response({ detail: "PRIVATE", prediction_origin: origin }, 409));
      await p.click("Create calibration batch");
      await submit();
      assert.match(p.html(), /Creation unconfirmed/);
      assert.equal(p.wire.length, 2);
      assert.equal(p.wire[0].body, p.wire[1].body);
    }
    assert.doesNotMatch(p.html(), /Prediction origin verified|PRIVATE|[a-f0-9]{64}/);
    assert.equal(p.refreshed(), 0);
  }
});

test("unsigned offline v2 stays available for rehearsal without a strict release claim", async () => {
  for (const locale of ["zh-CN", "en-US"]) {
    const p = mount(locale);
    await p.preview();
    assert.match(p.html(), locale === "zh-CN" ? /预测来源未经认证.*仅宜演练.*不能用作指定小组严格发布/ :
      /unverified prediction origin.*rehearsal only.*Ineligible as evidence for strict assigned-panel release/);
    assert.doesNotMatch(p.html(), /已核验预测来源|Prediction origin verified/);
    assert.equal(p.wire.length, 1);
  }
});

test("duplicate members including escaped equivalents and hidden nested objects never leave the browser", async () => {
  const raw = JSON.stringify(batch());
  const cases = [
    '{"samples":[{"unexpected":"SHADOW"}],' + raw.slice(1),
    '{"sampl\\u0065s":[{"unexpected":"SHADOW"}],' + raw.slice(1),
    '{"assigned_panel":{"unknown":"SHADOW"},' + raw.slice(1),
    raw.replace('"opaque_keys":', '"opaque_keys":false,"opaque_keys":'),
    raw.replace('"reviewers":', '"reviewers":[],"review\\u0065rs":'),
    raw.replace('"actor_id":', '"actor\\u005fid":"SHADOW","actor_id":'),
    raw.replace('"answer":', '"answer":{"unknown":"SHADOW"},"answer":'),
    raw.replace('"prediction":', '"prediction":"PASS","predic\\u0074ion":'),
    raw.replace('"family_id":', '"family_id":"1","family_id":'),
  ];
  for (const input of cases) {
    assert.deepEqual(JSON.parse(input), JSON.parse(raw));
    const p = mount();
    p.choose(new Blob([input])); p.check();
    await p.click("Preview batch");
    assert.equal(p.wire.length, 0);
    assert.match(p.html(), /duplicate/i);
    assert.doesNotMatch(p.html(), /PRIVATE|SHADOW|Create calibration batch/);
  }
  const zh = mount("zh-CN");
  zh.choose(new Blob([cases[1]])); zh.check();
  await zh.click("预检文件");
  assert.match(zh.html(), /文件未发送.*重复字段/);
  assert.doesNotMatch(zh.html(), /SHADOW|PRIVATE/);
  assert.equal(zh.wire.length, 0);
});

test("unexpected nested fields and inconsistent or invalid file bytes are rejected before upload", async () => {
  const p = mount();
  const original = fileOf(batch());
  const bytes = await original.arrayBuffer();
  const files = [
    { size: bytes.byteLength - 1, arrayBuffer: async () => bytes },
    { size: bytes.byteLength + 1, arrayBuffer: async () => bytes },
    { size: 1, arrayBuffer: async () => new ArrayBuffer(p.api.maxImportBytes + 1) },
    new Blob([Uint8Array.from([0xc3, 0x28])]),
  ];
  for (const add of [
    b => b.assigned_panel.extra = "SHADOW",
    b => b.assigned_panel.reviewers[1].extra = "SHADOW",
    b => b.assigned_panel.adjudicator.extra = "SHADOW",
    b => b.samples[0].extra = "SHADOW",
    b => b.samples[0].answer = { field: "SHADOW" },
    b => b.assigned_panel.expires_at = "2099-02-30T12:00:00Z",
  ]) {
    const b = batch(); add(b); files.push(fileOf(b));
  }
  for (const file of files) {
    p.choose(file); p.check(); await p.click("Preview batch");
    assert.equal(p.wire.length, 0);
    assert.match(p.html(), /File not sent/);
    assert.doesNotMatch(p.html(), /PRIVATE|SHADOW|Create calibration batch/);
  }
});

test("oversize and malformed files, non-independent seats and absent permission never post", async () => {
  const p = mount();
  p.choose({ size: p.api.maxImportBytes + 1 });
  assert.match(p.html(), /nonempty JSON file/);
  for (const change of [
    b => { b.opaque_keys = false; }, b => { b.samples[0].prediction = true; },
    b => { b.samples[1].split = "DEV"; }, b => { delete b.samples[1].reference; },
    b => { b.assigned_panel.adjudicator = b.assigned_panel.reviewers[0]; },
    b => { b.assigned_panel.adjudicator.actor_id = p.session.userId; },
    b => { b.assigned_panel.expires_at = "2000-01-01T00:00:00Z"; }, b => { b.extra = 1; },
  ]) {
    const b = batch(); change(b);
    p.choose(fileOf(b)); p.check(); await p.click("Preview batch");
    assert.match(p.html(), /File not sent/);
  }
  p.choose(new Blob(["{PRIVATE"])); p.check(); await p.click("Preview batch");
  assert.doesNotMatch(p.html(), /PRIVATE/);
  p.session.permissions = ["workspace_read"]; p.render();
  assert.equal(p.html(), "");
  assert.equal(p.wire.length, 0);
});

test("byte limit includes UTF-8 input and raw padding cannot reach the request", async () => {
  const p = mount();
  const b = batch();
  b.samples[0].prompt = "合成 😀";
  const json = JSON.stringify(b);
  const pad = " ".repeat(p.api.maxImportBytes - Buffer.byteLength(json));
  const exact = new Blob([json, pad]);
  p.choose(new Blob([exact, " "]));
  assert.equal(p.button("Preview batch"), undefined);
  p.choose(exact); p.check(); p.replies.push(response(info));
  await p.click("Preview batch");
  assert.equal(p.wire.length, 1);
  assert.equal(p.wire[0].body, json);
});

test("deadline is enforced during preview and before create even if timers are suspended", async () => {
  for (const duringPreview of [true, false]) {
    const p = mount();
    const b = batch();
    b.assigned_panel.expires_at = p.after(1000);
    p.choose(fileOf(b)); p.check();
    p.replies.push({ status: 200, async json() {
      if (duringPreview) p.advance(1000);
      return { ...info, expires_at: b.assigned_panel.expires_at.replace("Z", "+00:00") };
    } });
    await p.click("Preview batch");
    if (!duringPreview) {
      p.check(); p.advance(1000);
      await p.click("Create calibration batch");
    }
    assert.match(p.html(), /Preview expired/);
    assert.equal(p.wire.length, 1);
    assert.equal(p.refreshed(), 0);
  }
});

test("route warnings are localized and never assert that coverage qualifies a batch", async () => {
  for (const route of ["BOUND_WORKER", "OTHER_FORMAT"]) {
    const p = mount("zh-CN");
    await p.preview(route);
    assert.match(p.html(), /留出题族数只代表上限.*不能作为必需 v2 裁判的发布证据/);
    if (route === "BOUND_WORKER") assert.match(p.html(), /调度状态未知/);
    assert.doesNotMatch(p.html(), /PRIVATE|REJECT|[a-f0-9]{64}/);
  }
});

test("expiry, replacement, exit and changes of identity or permission discard confirmation", async () => {
  for (const change of [
    p => { p.session.workspaceId = "other"; }, p => { p.session.sessionId++; },
    p => { p.session.userId = randomUUID(); }, p => { p.session.permissions = []; },
    p => { p.session.permissions.push("workspace_read"); }, p => { p.session.connected = false; },
    p => p.hide(), p => p.close(), p => p.timeout(), p => p.sleep(), p => p.choose(fileOf(batch())),
  ]) {
    const p = mount();
    await p.preview(); p.check();
    const oldClick = p.button("Create calibration batch").onClick;
    change(p); p.render();
    await oldClick(); p.render();
    assert.equal(p.wire.length, 1);
    assert.doesNotMatch(p.html(), /Create calibration batch/);
  }
});

test("late preview and create responses cannot repopulate a closed or switched session", async () => {
  for (const creating of [false, true]) {
    const p = mount();
    if (creating) await p.preview(); else p.choose(fileOf(batch()));
    p.check();
    let resolve;
    p.replies.push(new Promise(done => { resolve = done; }));
    const pending = p.click(creating ? "Create calibration batch" : "Preview batch");
    await new Promise(done => setImmediate(done));
    if (creating) { p.session.sessionId++; p.render(); } else p.close();
    assert.ok(p.wire.at(-1).signal.aborted);
    resolve(creating ? response({ id: randomUUID() }, 201) : response(info));
    await pending;
    assert.doesNotMatch(p.html(), /Preview ready|batch created/);
    assert.equal(p.refreshed(), 0);
  }
});

test("invalid preview and unconfirmed creation never replay or display response details", async () => {
  const p = mount();
  for (const result of [{ ...info, sample_count: 3 }, { ...info, route: "PRIVATE" },
    { ...info, holdout_count: 1 }, { ...info, expires_at: "2099-01-02T00:00:00Z" },
    { ...info, holdout_families: 3 }, { ...info, minimum_negative_families: {} }]) {
    p.choose(fileOf(batch())); p.check(); p.replies.push(response(result));
    await p.click("Preview batch");
    assert.doesNotMatch(p.html(), /PRIVATE|Create calibration batch/);
  }
  for (const status of [401, 403, 409, 500, 200, 201, null]) {
    await p.preview(); p.check();
    const before = p.wire.length;
    p.replies.push(status ? response({ id: "PRIVATE" }, status) : undefined);
    await p.click("Create calibration batch");
    assert.match(p.html(), /Creation unconfirmed/);
    assert.doesNotMatch(p.html(), /PRIVATE|Create calibration batch/);
    assert.equal(p.wire.length, before + 1);
    assert.equal(p.refreshed(), 0);
  }
});

test("events from a previous file cannot authorize or submit its replacement", async () => {
  const p = mount();
  p.choose(fileOf(batch())); p.check();
  const oldCheck = p.button("Preview batch").onClick;
  p.choose(fileOf(batch()));
  await oldCheck();
  assert.equal(p.wire.length, 0);
  await p.preview(); p.check();
  const oldCreate = p.button("Create calibration batch").onClick;
  await p.preview();
  await oldCreate();
  assert.deepEqual(p.wire.map(r => r.url), [endpoint + "/preview", endpoint + "/preview"]);
  assert.ok(p.button("Create calibration batch").disabled);
});

test("a late file read after page exit never begins the preview request", async () => {
  const p = mount();
  const bytes = new TextEncoder().encode(JSON.stringify(batch()));
  let release;
  p.choose({ size: bytes.byteLength, arrayBuffer: () => new Promise(resolve => { release = resolve; }) });
  p.check();
  const reading = p.click("Preview batch");
  p.hide();
  release(bytes.buffer);
  await reading;
  assert.equal(p.wire.length, 0);
  assert.doesNotMatch(p.html(), /Preview ready|File selected|PRIVATE/);
});

test("clearing or cancelling selection invalidates the previous preview and its confirmation", async () => {
  for (const cancel of [p => p.click("Clear"), p => p.choose(undefined)]) {
    const p = mount();
    await p.preview(); p.check();
    const stale = p.button("Create calibration batch").onClick;
    await cancel(p);
    await stale(); p.render();
    assert.equal(p.wire.length, 1);
    assert.doesNotMatch(p.html(), /Create calibration batch|Preview ready/);
  }
});

test("platform offers a first import to managers only and refreshes the real list after creation", async () => {
  const session = { connected: true, workspaceId: "w/1", sessionId: 1, userId: randomUUID(),
    permissions: ["evaluation_manage"], accessToken: "synthetic" };
  const hooks = [], effects = [];
  let index, reads = 0, rows = [];
  const react = { ...React,
    useRef(initial) { return hooks[index++] ??= { current: initial }; },
    useState(initial) {
      const i = index++;
      if (!(i in hooks)) hooks[i] = initial;
      return [hooks[i], value => { hooks[i] = value; }];
    },
    useCallback: fn => fn,
    useEffect: fn => { effects.push(fn); },
  };
  const Import = () => null, Diagnostics = () => null;
  const mocks = { react, "react/jsx-runtime": require("react/jsx-runtime"),
    "@/components/evaluation/calibration-import": { default: Import },
    "@/components/evaluation/calibration-diagnostics": { default: Diagnostics },
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ locale: "en-US", t: String }) },
    "./online-inbox-api": { canUseInbox: () => false },
    "@/lib/api/client": { apiRequest: async url => {
      if (url === endpoint) { reads++; return rows; }
      return [];
    } },
  };
  function load(file) {
    const code = ts.transpileModule(readFileSync(path.join(__dirname, file), "utf8"), {
      fileName: file, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    const mod = {};
    new Function("exports", "require", code)(mod, name => mocks[name] ??
      new Proxy({}, { get: (_, k) => String(k) }));
    return mod;
  }
  mocks["@/lib/api/evaluation"] = load("lib/api/evaluation.ts");
  const Page = load("app/evaluations/platform/page.tsx").default;
  function* nodes(node) {
    if (Array.isArray(node)) { for (const child of node) yield* nodes(child); }
    if (!React.isValidElement(node)) return;
    yield node;
    yield* nodes(node.props.children);
  }
  function render() {
    index = 0;
    const root = Page();
    return [...nodes(root.type(root.props))];
  }
  render();
  for (const effect of effects) effect();
  await new Promise(resolve => setImmediate(resolve));
  const entry = render().find(n => n.type === Import);
  assert.ok(entry);
  assert.equal(reads, 1);
  rows = [{ id: randomUUID(), status: "LABELING", blind_packet_available: true }];
  await entry.props.onCreated();
  assert.equal(reads, 2);
  assert.equal(render().find(n => n.type === Diagnostics).props.runId, rows[0].id);
  session.permissions = ["workspace_read"];
  assert.ok(!render().some(n => n.type === Import || n.type === Diagnostics));
});
