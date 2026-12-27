// Node 24, offline Chromium + React DOM. Only the session, translation and HTTP boundaries are fixtures.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createRequire } = require("node:module");
const { spawnSync } = require("node:child_process");
const { pathToFileURL } = require("node:url");
const ts = require("typescript");

function bundle() {
  const modules = {};
  const fromDom = createRequire(require.resolve("react-dom/client"));
  for (const [name, file] of Object.entries({
    react: "react", "react/jsx-runtime": "react-jsx-runtime", "react-dom": "react-dom",
    "react-dom/client": "react-dom-client", scheduler: "scheduler",
  })) {
    const dir = path.dirname(fromDom.resolve(name));
    modules[name] = fs.readFileSync(path.join(dir, "cjs", file + ".production.js"), "utf8");
  }
  for (const file of [
    "lib/api/client.ts", "lib/api/tenancy.ts", "components/ui/states.tsx", "components/ui/select.tsx",
    "app/settings/settings-layout.tsx", "app/settings/members/page.tsx", "app/settings/members/organization-invitations.tsx",
  ]) {
    modules["@/" + file.replace(/\.tsx?$/, "")] = ts.transpileModule(
      fs.readFileSync(path.join(__dirname, file), "utf8"), {
        fileName: file, compilerOptions: { esModuleInterop: true, module: ts.ModuleKind.CommonJS,
          target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
      }).outputText;
  }
  return "const factories={" + Object.entries(modules).map(([name, code]) =>
    JSON.stringify(name) + ":function(module,exports,require){\n" + code + "\n}"
  ).join(",\n") + "};";
}

async function exercise(factories) {
  const results = [];
  const check = (value, label) => {
    if (!value) throw new Error(label);
    results.push("PASS " + label);
  };
  const report = document.querySelector("pre");
  window.addEventListener("error", event => results.push("FAIL " + event.message));
  window.addEventListener("unhandledrejection", event => results.push("FAIL " + event.reason));
  const session = {};
  const cache = {
    "next/link": "a",
    "@/components/evaluation/hash-value": {},
    "@/components/ui/technical-details": () => null,
    "@/components/providers/session-provider": { useFrontendSession: () => session },
    "@/i18n/provider": { useI18n: () => ({ t: key => key, formatDateTime: String, errorText: String }) },
  };
  function require(name) {
    if (name === "./organization-invitations") name = "@/app/settings/members/organization-invitations";
    if (name in cache) return cache[name];
    const module = { exports: {} };
    factories[name](module, module.exports, require);
    return cache[name] = module.exports;
  }
  const uuid = i => "21000000-0000-4000-8000-" + String(i).padStart(12, "0");
  const [owner, admin, viewer, guest, org, ws, invitation] = [1, 2, 3, 4, 5, 6, 7].map(uuid);
  const invited = { id: invitation, organization_id: org, organization_name: "Sample Org", role: "MEMBER",
    expires_at: new Date(Date.now() + 86400000).toISOString() };
  const member = (user_id, role) => ({ user_id, role, email: user_id.slice(-1) + "@example.test" });
  const directory = [member(owner, "OWNER"), member(admin, "ADMIN"), member(viewer, "MEMBER")];
  const roster = [directory[0], directory[1], member(viewer, "VIEWER")];
  const inbox = "/api/v1/organization-invitations", accept = inbox + "/" + invitation + "/accept";
  const orgMembers = "/api/v1/organizations/" + org + "/members";
  const wsMembers = "/api/v1/workspaces/" + ws + "/members";
  const posts = [], unexpected = [];
  let reloads = 0, pending = [], respond;
  const reply = (status, body) => new Response(JSON.stringify(body), { status });
  window.fetch = async (url, init) => {
    if (init.headers.Authorization !== "Bearer " + session.accessToken || init.cache !== "no-store") unexpected.push(url);
    if (init.method === "POST") {
      posts.push({ url, ...init });
      return respond();
    }
    if (init.method === "GET") {
      if (url === inbox) return reply(200, session.userId === guest ? pending : []);
      if (url === orgMembers && session.permissions?.includes("organization_management")) return reply(200, directory);
      if (url === wsMembers) return reply(200, session.userId === viewer ?
        roster.map(row => ({ ...row, email: "" })) : roster);
    }
    unexpected.push(url);
    throw Error("Unexpected request");
  };
  const q = selector => document.querySelector("main " + selector);
  const text = () => q(".glass-settings-content").textContent;
  const form = action => q('form[aria-label="settings.members.' + action + '"]');
  const submit = action => form(action).querySelector('[type="submit"]');
  const options = () => [...document.querySelectorAll('[role="option"]')];
  const take = () => q('.panel[aria-label="settings.members.invitations"] .button-primary');
  const tick = () => new Promise(resolve => setTimeout(resolve, 70));
  const click = async el => { el.click(); await tick(); };
  const input = async value => {
    const el = q("input");
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    await tick();
  };
  try {
    const root = require("react-dom/client").createRoot(document.querySelector("main"));
    const page = require("@/app/settings/members/page").default;
    async function login(id, role, connected = true, permissions = ["organization_management", "workspace_administration"]) {
      Object.assign(session, { connected, authenticated: true, sessionId: (session.sessionId || 0) + 1,
        userId: id, accessToken: "fixture-" + session.sessionId, permissions, reloadTenancy: async () => { reloads++; },
        organizationId: connected ? org : "", workspaceId: connected ? ws : "",
        organizations: role ? [{ id: org, name: "Sample Org", org_role: role }] : [],
        workspaces: connected ? [{ id: ws, name: "Sample Workspace", organization_id: org }] : [] });
      require("react-dom").flushSync(() => root.render(require("react").createElement(page, { key: session.sessionId })));
      for (let i = 0; i < 60; i++) {
        await tick();
        if ((q("table") || !connected) && (take() || text().includes("settings.members.noInvitations"))) return;
      }
      throw Error("Members page did not load " + text());
    }
    await login(viewer, "MEMBER", true, []);
    check(!form("invite") && !form("grant") && !text().includes("@") && text().includes("hiddenEmail") &&
      text().includes("roleOwner") && text().includes("roleAdmin"), "viewer sees inherited roles, no emails or forms");
    await login(admin, "ADMIN", true, null);
    check(!form("invite") && !form("grant") && !text().includes("@"), "no grant or emails while permissions are loading");
    await login(admin, "ADMIN");
    await click(form("invite").querySelector('[role="combobox"]'));
    check(options().length === 2 && !options().some(x => x.textContent.endsWith("roleOwner")), "admin cannot invite owners");
    await login(owner, "OWNER", false, null);
    await click(form("invite").querySelector('[role="combobox"]'));
    check(options().length === 3 && !form("grant"), "owner can invite without a workspace");
    await click(options()[0]);
    for (const invalid of [owner, guest + "0", "not a UUID"]) {
      await input(invalid);
      check(submit("invite").disabled, "invalid or self target blocked " + invalid.slice(-2));
    }
    await input(guest);
    let finish;
    respond = () => new Promise(resolve => { finish = resolve; });
    submit("invite").click();
    submit("invite").click();
    await tick();
    check(posts.length === 1 && posts[0].url === orgMembers && posts[0].body === JSON.stringify({ user_id: guest, role: "MEMBER" }) &&
      submit("invite").disabled, "one explicit invite with just user_id and role");
    finish(reply(202, { status: "received" }));
    await tick();
    check(text().includes("settings.members.received") && !text().includes("@") && !q("input").value &&
      !text().includes("settings.members.joined") && !reloads, "202 is only a generic receipt");
    await input(guest);
    respond = () => reply(201, member(guest, "MEMBER"));
    await click(submit("invite"));
    check(text().includes("unconfirmed") && !text().includes("@") && !text().includes("received"), "legacy receipt not displayed");
    pending = [invited, { ...invited, id: uuid(8), organization_name: "Expired", expires_at: "2000-01-01T00:00:00Z" }];
    await login(guest, null, false, null);
    check(take() && !form("invite") && text().includes(guest) && !text().includes("Expired") && posts.length === 2,
      "signed in without a workspace: inbox, own ID, no implicit acceptance");
    respond = () => reply(404, { error: { code: "RESOURCE_NOT_FOUND", message: "No longer available" } });
    await click(take());
    check(!take() && !reloads && text().includes("settings.members.expired"), "superseded invitation needs a refresh");
    await click(q(".panel-actions button"));
    check(take() && reloads === 1, "manual refresh rechecks invitations and directory");
    respond = () => reply(201, member(owner, "MEMBER"));
    await click(take());
    check(!take() && reloads === 1 && text().includes("inboxFailed"), "wrong member receipt is not success");
    await login(guest, null, false, null);
    respond = () => new Promise(resolve => { finish = resolve; });
    await click(take());
    const late = posts.at(-1);
    await login(viewer, "MEMBER", true, []);
    finish(reply(201, member(guest, "MEMBER")));
    await tick();
    check(late.signal.aborted && reloads === 1 && !text().includes("joined") && !text().includes(guest),
      "late acceptance cannot reload another account");
    await login(guest, null, false, null);
    respond = () => reply(201, member(guest, "MEMBER"));
    await click(take());
    check(posts.slice(2).every(p => p.url === accept && p.body === undefined) && reloads === 2 &&
      text().includes("joinedMember") && !take() && !form("grant"), "bodyless accept, single reload, workspace grant still separate");
    directory.push(member(guest, "MEMBER"));
    await login(owner, "OWNER");
    check(q("table").querySelectorAll("tbody button").length === 1 &&
      q("table").querySelector("tbody button").closest("tr").textContent.includes("roleViewer"),
      "inherited access cannot be removed from workspace rows");
    await click(form("grant").querySelector('[role="combobox"]'));
    check(options().length === 1 && options()[0].textContent === member(guest).email,
      "workspace candidates exclude inherited and existing members");
    await click(options()[0]);
    respond = () => { roster.push(member(guest, "VIEWER")); return reply(201, roster.at(-1)); };
    await click(submit("grant"));
    check(posts.at(-1).url === wsMembers && posts.at(-1).body === JSON.stringify({ user_id: guest, role: "VIEWER" }) &&
      q("table").textContent.includes(member(guest).email) && text().includes("settings.members.granted") &&
      submit("grant").disabled, "least privilege workspace grant refreshes roster and removes candidate");
    check(unexpected.length === 0 && posts.length === 7, "only expected authenticated requests");
    root.unmount();
    results.push("DONE");
  } catch (e) { results.push("FAIL " + e.stack); }
  report.textContent = results.join("\n");
}

test("team19 organization consent and workspace grants", () => {
  const chrome = [process.env.CHROME_BIN, "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe", "/usr/bin/chromium", "/usr/bin/google-chrome"]
    .find(file => file && fs.existsSync(file));
  assert.ok(chrome, "Set CHROME_BIN to Chromium");
  const dir = fs.mkdtempSync(path.join(__dirname, ".ui-test-team19-"));
  try {
    const file = path.join(dir, "test.html");
    const script = "const process={env:{NODE_ENV:'production'}};" + bundle() + "\n(" + exercise + ")(factories);";
    fs.writeFileSync(file, '<!doctype html><meta charset=utf-8><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'unsafe-inline\'"><main></main><pre>FAIL unfinished</pre><script>' +
      script.replace(/<\/script/gi, "<\\/script") + "</script>");
    const result = spawnSync(chrome, [
      "--headless=new", "--disable-background-networking", "--disable-sync", "--disable-extensions",
      "--no-first-run", "--no-default-browser-check", "--disable-gpu", "--disable-component-update",
      "--host-resolver-rules=MAP * ~NOTFOUND", "--user-data-dir=" + path.join(dir, "profile"),
      "--virtual-time-budget=18000", "--dump-dom", pathToFileURL(file).href,
    ], { encoding: "utf8", timeout: 45000, windowsHide: true, maxBuffer: 8 * 1024 * 1024 });
    assert.equal(result.status, 0, result.error?.message || result.stderr.slice(-700));
    const report = result.stdout.match(/<pre>([\s\S]*?)<\/pre>/)?.[1];
    assert.ok(report?.endsWith("DONE") && !report.includes("FAIL"), report || result.stderr.slice(-500));
    console.log(report);
  } finally {
    if (path.dirname(dir) === __dirname && path.basename(dir).startsWith(".ui-test-team19-")) {
      fs.rmSync(dir, { recursive: true, force: true, maxRetries: 5 });
    }
  }
});
