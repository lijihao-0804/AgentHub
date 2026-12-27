const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

// Transpile the real review tab and API client without a dev server or network.
function load(file, mocks = {}) {
  const source = fs.readFileSync(path.join(__dirname, file), "utf8");
  const code = ts.transpileModule(source, {
    fileName: file,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
  }).outputText;
  const exports = {};
  new Function("exports", "require", code)(exports, key =>
    mocks[key] ?? (key.startsWith("react") ? require(key) : () => null));
  return exports;
}

const { zhCN } = load("i18n/locales/zh-CN.ts");
const t = key => key.split(".").reduce((obj, part) => obj?.[part], zhCN) ?? key;
const sample = [
  { id: "mine", owner_user_id: "actor", kind: "PREFERENCE", content: "偏好头等舱", status: "ACTIVE" },
  { id: "team", owner_user_id: null, kind: "CONSTRAINT", content: "限乘经济舱", status: "ACTIVE" },
  { id: "old", owner_user_id: null, kind: "FACT", content: "旧规则", status: "INVALIDATED" },
];

for (const scope of ["private", "shared", "all"]) {
  test("offline memory review " + scope, async () => {
    let loader, request, cacheKey;
    const api = load("lib/api/agents.ts", {
      "@/lib/api/client": { apiRequest: async url => { request = url; return {}; } },
    });
    const items = sample.filter(row => scope === "all" || Boolean(row.owner_user_id) === (scope === "private"));
    const { default: Detail } = load("app/agents/[agentId]/agent-detail-client.tsx", {
      react: { ...React, useState: initial => React.useState(
        initial === "general" ? "memories" : initial === "private" ? scope : initial) },
      "@/lib/api/agents": api,
      "@/lib/agents/context-policy": load("lib/agents/context-policy.ts"),
      "@/components/ui/states": { Panel: ({ children }) => children, InlineError: () => null },
      "@/components/ui/select": load("components/ui/select.tsx"),
      "@/components/providers/session-provider": { useFrontendSession: () => ({
        connected: true, permissions: ["agent_edit"], workspaceId: "fixture",
      }) },
      "@/i18n/provider": { useI18n: () => ({ t, locale: "zh-CN" }) },
      "@/hooks/use-workspace-data": {
        useWorkspaceMutation: () => ({}),
        useWorkspaceData: (fn, key, options) => {
          if (!key.startsWith("agent-memories:") || !options.enabled) return {};
          loader = fn;
          cacheKey = key;
          return { loaded: true, data: { items, total: items.length, reviewKey: key } };
        },
      },
    });
    const html = renderToStaticMarkup(React.createElement(Detail, { agentId: "agent" }));
    await loader({ workspaceId: "fixture" });
    assert.equal(new URL(request, "https://offline.invalid").searchParams.get("scope"), scope);
    assert.ok(cacheKey.includes(":" + scope + ":"));
    assert.match(html, /团队约束优先于冲突的个人偏好/);
    assert.equal(html.includes("偏好头等舱"), scope !== "shared");
    assert.equal(html.includes("限乘经济舱"), scope !== "private");
    const body = html.split("<tbody>")[1].split("</tbody>")[0];
    assert.equal(body.match(/只读/g)?.length ?? 0, scope === "private" ? 0 : 2);
    assert.equal(body.match(/<button/g)?.length ?? 0, scope === "shared" ? 0 : 1);
  });
}

const { spawnSync } = require("node:child_process");
const { createRequire } = require("node:module");
const { pathToFileURL } = require("node:url");

function browserModules() {
  const modules = {};
  const dom = createRequire(require.resolve("react-dom/client"));
  for (const [name, file] of Object.entries({
    react: "react", "react/jsx-runtime": "react-jsx-runtime", "react-dom": "react-dom",
    "react-dom/client": "react-dom-client", scheduler: "scheduler",
  })) {
    modules[name] = fs.readFileSync(path.join(path.dirname(dom.resolve(name)), "cjs", file + ".production.js"), "utf8");
  }
  for (const file of [
    "app/agents/[agentId]/agent-detail-client.tsx", "lib/api/client.ts", "lib/api/agents.ts",
    "hooks/use-workspace-data.ts", "lib/agents/context-policy.ts", "components/ui/select.tsx",
    "components/ui/states.tsx", "components/apps/workspace-access-notice.tsx",
    "i18n/locales/zh-CN.ts",
  ]) {
    modules["@/" + file.replace(/\.tsx?$/, "")] = ts.transpileModule(
      fs.readFileSync(path.join(__dirname, file), "utf8"), {
        fileName: file, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
          jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
      }).outputText;
  }
  return "const factories={" + Object.entries(modules).map(([key, src]) =>
    JSON.stringify(key) + ":function(module,exports,require){\n" + src + "\n}").join(",") + "};";
}

async function reviewBrowser(factories) {
  const log = [];
  const check = (ok, name) => log.push((ok ? "PASS " : "FAIL ") + name);
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  const main = document.querySelector("main");
  const session = { workspaceId: "fixture", accessToken: "synthetic", userId: "actor",
    sessionId: 1, connected: true, permissions: ["agent_run"] };
  const noop = () => null;
  const mocks = {
    "@/components/providers/session-provider": { useFrontendSession: () => session },
  };
  function require(key) {
    if (key in mocks) return mocks[key];
    if (!factories[key]) return noop;
    const module = { exports: {} };
    factories[key](module, module.exports, require);
    return mocks[key] = module.exports;
  }
  window.addEventListener("error", e => log.push("FAIL " + e.message));
  window.addEventListener("unhandledrejection", e => log.push("FAIL " + e.reason));
  try {
    const React = require("react");
    const { flushSync } = require("react-dom");
    const root = require("react-dom/client").createRoot(main);
    const dict = require("@/i18n/locales/zh-CN").zhCN;
    const t = (key, args) => (key.split(".").reduce((v,k) => v?.[k], dict) ?? key)
      .replace(/\{(\w+)\}/g, (_, key) => args?.[key] ?? "");
    mocks["@/i18n/provider"] = { useI18n: () => ({ t, locale: "zh-CN", errorText: code => code }) };
    const hooks = require("@/hooks/use-workspace-data");
    mocks["@/hooks/use-workspace-data"] = { ...hooks, useWorkspaceData: (fn, key, options) =>
      key.startsWith("agent-memories:") ? hooks.useWorkspaceData(fn,key,options) : {} };
    const Detail = require("@/app/agents/[agentId]/agent-detail-client").default;
    const render = () => flushSync(() => root.render(React.createElement(Detail,{ agentId:"agent" })));
    const find = (selector, label) => [...main.querySelectorAll(selector)].find(el => el.textContent.trim() === label);
    const button = label => find("button", label);
    // Chromium's virtual clock can pass a fixed delay before React commits a
    // response on a busy machine. Wait only for the expected async change.
    const until = async (condition, label) => {
      for (let i = 0; i < 100; ++i) {
        if (condition()) return;
        await wait(10);
      }
      throw Error("Timed out waiting for " + label + " after " + log.at(-1));
    };
    const type = (selector, value) => {
      const input = main.querySelector(selector);
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
      flushSync(() => input.dispatchEvent(new Event("input", {bubbles:true})));
    };
    const click = async el => {
      if (!el) throw Error("missing control " + main.innerText.slice(-150));
      flushSync(() => el.click());
      await wait(30);
    };
    const labels = ["agents.memoryPrivate", "agents.memoryShared", "agents.memory.allScopes"].map(k => t(k));
    const choose = async index => {
      const value = [...main.querySelectorAll(".select-value")].find(el => labels.includes(el.textContent));
      const changed = value.textContent !== labels[index];
      await click(value.closest("button"));
      await until(() => find('[role="option"]',labels[index]), "scope option");
      const count = requests.length;
      await click(find('[role="option"]',labels[index]));
      if (changed) await until(() => requests.length > count, "scope read");
      if (!hold) await until(() => denied ? has("FORBIDDEN") : rows() > 0, "scope result");
    };
    const requests = [];
    const rows = () => main.querySelectorAll("tbody tr").length;
    const has = value => main.textContent.includes(value);
    let hold = false, denied = false, shrink = false, delayMutation = false;
    const pending = [];
    window.fetch = async (url, init) => {
      const u = new URL(url,"https://offline.invalid");
      if (!u.pathname.startsWith("/api/v1/workspaces/fixture/agents/agent/memories") ||
          init.headers.Authorization !== "Bearer " + session.accessToken) throw Error("unexpected request");
      const {scope,offset,limit,q} = Object.fromEntries(u.searchParams);
      requests.push([scope,offset,q]);
      const answer = (data,status=200) => new Response(JSON.stringify(data),{status});
      const forbidden = () => answer({error:{code:"FORBIDDEN",message:"denied"}},403);
      if (denied) return forbidden();
      if (delayMutation && init.method !== "GET") {
        return new Promise(resolve => pending.push(() => resolve(forbidden())));
      }
      if (init.method !== "GET") return answer({id:"mine"});
      const total = scope === "private" ? (shrink ? 50 : 51) : scope === "shared" ? 1 : 2;
      const items = Array.from({length:total}, (_,i) => {
        const shared = scope === "shared" || (scope === "all" && i === 0);
        return { id:"id"+i, owner_user_id:shared ? null : session.userId, status:"ACTIVE",
          kind:shared ? "CONSTRAINT" : "PREFERENCE", content:(shared ? "TEAM" : "MINE")+i+"!" };
      }).slice(+offset,+offset + +limit);
      if (hold) {
        items[0].content = "STALE!";
        return new Promise(resolve => pending.push(() => resolve(answer({items,total}))));
      }
      return answer({items,total});
    };
    render();
    await click(main.querySelector("#agent-tab-memories"));
    await until(() => rows() === 50, "first page");
    check(rows() === 50 && has("MINE0!") && button("上一页").disabled,"private page 1");
    await click(button("下一页"));
    await until(() => rows() === 1, "second page");
    check(rows() === 1 && has("MINE50!") && button("下一页").disabled,"private page 2");
    await wait(350);
    check(has("MINE50!"),"mount debounce cannot reset a fast page change");
    await click(button("上一页"));
    await until(() => rows() === 50, "previous page");
    check(rows() === 50 && has("第 1–50 条，共 51 条") && requests.at(-1)[1] === "0",
      "previous page restores range and offset");
    await click(button("下一页"));
    await until(() => rows() === 1, "second page before scope change");
    await choose(1);
    check(has("TEAM0!") && !has("MINE") && !main.querySelector("tbody button") &&
      requests.at(-1)[1] === "0","shared resets page and stays read only");
    await choose(2);
    check(rows() === 2 && main.querySelectorAll("tbody button").length === 1,"mixed actions");
    delayMutation = true;
    await click(button("停止使用"));
    await choose(1);
    check(pending.length === 1 && has("TEAM0!"),"switch while private mutation pending");
    pending.splice(0).forEach(resolve => resolve());
    delayMutation = false;
    await wait(70);
    check(has("TEAM0!") && !has("FORBIDDEN"),"late private denial cannot replace shared page");
    await choose(2);
    hold = true;
    await choose(0);
    await choose(1);
    hold = false;
    await choose(0);
    check(pending.length === 2 && has("MINE0!"),"A-B-A issues fresh GET before delayed responses");
    pending.splice(0).reverse().forEach(resolve => resolve());
    await wait(80);
    check(has("MINE0!") && !has("STALE!"),"late responses ignored");
    denied = true;
    await choose(1);
    check(has("FORBIDDEN") && !rows() && !has("MINE"),"403 hides old rows");
    denied = false;
    await choose(0);
    await click(button("下一页"));
    await until(() => rows() === 1, "last page before mutation");
    shrink = true;
    await click(button("停止使用"));
    await until(() => rows() === 50, "first page after removal");
    check(rows() === 50 && has("MINE0!") && requests.at(-1)[1] === "0","empty last page recovers");
    await choose(2);
    denied = true;
    await click(button("停止使用"));
    await until(() => has("FORBIDDEN") && !rows(), "denied mutation");
    check(has("FORBIDDEN") && !rows(),"mutation 403 hides prior data");
    denied = false;
    await click(button(t("common.retry")));
    await until(() => rows() === 2, "retry result");
    check(rows() === 2 && !has("FORBIDDEN"),"retry rechecks read access");
    await choose(0);
    const before = requests.length;
    session.permissions = [];
    render();
    check(!rows() && !has("MINE"),"synchronous removal on permission loss");
    await wait(80);
    check(!rows() && requests.length === before,"revoked access cannot refetch");
    session.permissions = ["agent_edit"];
    render();
    await until(() => rows() === 50, "editor access");
    check(rows() === 50,"authorized editor can review again");
    hold = true;
    await choose(1);
    session.permissions = null;
    render();
    pending.splice(0).forEach(resolve => resolve());
    await wait(60);
    check(!rows() && !has("STALE!"),"pending response cannot reappear while permission unknown");
    hold = false;
    session.permissions = ["agent_run"];
    render();
    await until(() => rows() > 0, "restored permission");
    await choose(0);
    const search = 'input[type="search"]';
    const draft = 'input[maxlength="400"]';
    const baseline = requests.length;
    type(draft, "private draft");
    type(search, "older");
    type(search, "private-search");
    await wait(400);
    check(requests.length === baseline+1 && requests.at(-1)[2] === "private-search",
      "rapid typing sends only the final search");
    const boundary = requests.length;
    Object.assign(session,{sessionId:2,userId:"other",accessToken:"other-synthetic"});
    render();
    check(!main.querySelector(draft)?.value && !main.querySelector(search)?.value && !rows(),
      "session change immediately conceals draft, query and results");
    await wait(70);
    await click(main.querySelector("#agent-tab-memories"));
    await until(() => rows() > 0, "replacement session");
    check(requests.length === boundary+1 && !main.querySelector(draft).value && !main.querySelector(search).value &&
      requests.slice(boundary).every(([,offset,q]) => !q && offset === "0"),
      "new session does not send old query or inherit draft");
    root.unmount();
    log.push("DONE");
  } catch(e) { log.push("FAIL " + e.stack); }
  document.querySelector("pre").textContent = log.join("\n");
}

test("offline Chromium memory review interactions", () => {
  const chrome = [process.env.CHROME_BIN, "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe", "/usr/bin/chromium", "/usr/bin/google-chrome"]
    .find(file => file && fs.existsSync(file));
  assert.ok(chrome, "Set CHROME_BIN to a local Chromium executable");
  const dir = fs.mkdtempSync(path.join(__dirname, ".memory-ui-"));
  try {
    const file = path.join(dir, "test.html");
    const script = "const process={env:{NODE_ENV:'production'}};" + browserModules() + "\n(" + reviewBrowser + ")(factories);";
    fs.writeFileSync(file, '<!doctype html><meta charset=utf-8><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'unsafe-inline\'"><main></main><pre>FAIL unfinished</pre><script>' +
      script.replace(/<\/script/gi, "<\\/script") + "</script>");
    const result = spawnSync(chrome, ["--headless=new","--disable-background-networking","--disable-sync",
      "--disable-extensions","--no-first-run","--no-default-browser-check","--disable-gpu","--disable-component-update",
      "--host-resolver-rules=MAP * ~NOTFOUND","--user-data-dir="+path.join(dir,"profile"),
      "--virtual-time-budget=15000","--dump-dom",pathToFileURL(file).href],
      {encoding:"utf8",timeout:45000,windowsHide:true,maxBuffer:8*1024*1024});
    assert.equal(result.status,0,result.error?.message || result.stderr.slice(-500));
    const report = result.stdout.match(/<pre>([\s\S]*?)<\/pre>/)?.[1];
    assert.ok(report?.endsWith("DONE") && !report.includes("FAIL"),report || result.stderr.slice(-500));
    console.log(report);
  } finally {
    if (path.dirname(dir) === __dirname && path.basename(dir).startsWith(".memory-ui-")) {
      fs.rmSync(dir,{recursive:true,force:true,maxRetries:5});
    }
  }
});
