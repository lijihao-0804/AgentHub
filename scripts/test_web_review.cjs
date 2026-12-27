// Run from the repository root: node scripts/test_web_review.cjs
// Exercise actual TSX render output and async handlers without new dependencies.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const { relativeSource } = require('./test_web_ts.cjs');
const web = path.resolve('apps/web');
const webRequire = Module.createRequire(path.join(web, 'package.json'));
const ts = webRequire('typescript');
const React = webRequire('react');
const { renderToStaticMarkup } = webRequire('react-dom/server');

function load(relative, mocks = {}) {
  const filename = path.join(web, relative);
  const compiled = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const mod = { exports: {} };
  const localRequire = (name) => {
    if (name in mocks) return mocks[name];
    if (name.startsWith('.')) return load(relativeSource(filename, name), mocks);
    if (name.startsWith('@/')) return new Proxy({}, { get: (_, key) => key === '__esModule' ? true : key });
    if (name === 'next/link') return { __esModule: true, default: 'a' };
    if (name === 'next/navigation') return { useRouter: () => ({ push() {} }) };
    return webRequire(name);
  };
  new Function('require', 'module', 'exports', compiled)(localRequire, mod, mod.exports);
  return mod.exports;
}

function harness(api = {}) {
  let stateIndex = 0, refIndex = 0;
  const states = [], refs = [], effects = [], queries = [];
  const session = { connected: true, workspaceId: 'workspace-a', organizationId: 'org-a', accessToken: 'token', sessionId: 1, permissions: [], userId: 'self' };
  const mocks = {
    react: { ...React,
      useState(initial) {
        const index = stateIndex++;
        if (!(index in states)) states[index] = typeof initial === 'function' ? initial() : initial;
        return [states[index], (value) => { states[index] = typeof value === 'function' ? value(states[index]) : value; }];
      },
      useRef(initial) { const index = refIndex++; return refs[index] ??= { current: initial }; },
      useCallback: (fn) => fn,
      useMemo: (fn) => fn(),
      useEffect: (fn) => effects.push(fn),
    },
    '@/components/providers/session-provider': { useFrontendSession: () => session },
    '@/i18n/provider': { useI18n: () => ({ t: (key) => key, locale: 'en-US', formatDateTime: String, formatNumber: String, formatRelativeTime: String, formatCount: String, statusLabel: String, purposeLabel: String }) },
    '@/lib/api/client': { toApiError: (error) => error, errorHintKey: () => null, ApiError: class extends Error { constructor(code, message, status) { super(message); this.code = code; this.status = status; } } },
    '@/hooks/use-workspace-data': {
      useWorkspaceData: (fn, key) => { queries.push({ fn, key }); return { data: null, loaded: false }; },
      useWorkspaceMutation: () => ({ run: (fn) => fn(session) }),
    },
    ...api,
  };
  return { mocks, states, refs, effects, queries, session,
    render(component, props) { stateIndex = refIndex = 0; effects.length = queries.length = 0; return component(props); },
  };
}

function elements(node, predicate, result = []) {
  if (Array.isArray(node)) { node.forEach((child) => elements(child, predicate, result)); return result; }
  if (!React.isValidElement(node)) return result;
  if (predicate(node)) result.push(node);
  elements(node.props.children, predicate, result);
  return result;
}
const tick = () => new Promise((resolve) => setImmediate(resolve));

async function testIngestionAndPreferences() {
  const auth = { workspaceId: 'team/a', accessToken: 'token' };
  const calls = [];
  const client = { apiRequest: (...args) => calls.push(args), apiUpload: (...args) => calls.push(args) };
  const preferences = load('lib/api/approvals.ts', { '@/lib/api/client': client });
  const signal = new AbortController().signal;
  await preferences.getApprovalPreference({ ...auth, signal });
  await preferences.saveApprovalPreference(auth, { level: 'LOW', max_auto_denials: 0 });
  const endpoint = ['/api/v1/workspaces/team%2Fa/approval-preferences/me', 'token'];
  assert.deepEqual(calls[0], [...endpoint, { signal }]);
  assert.deepEqual(calls[1], [...endpoint, { method: 'PUT', body: { level: 'LOW', max_auto_denials: 0 } }]);
  let preference = { level: 'MANUAL', effective_level: 'MANUAL', identity_ceiling: 'MANUAL', max_auto_denials: 2 };
  const writes = [];
  const prefHarness = harness({
    '@/lib/api/approvals': {
      ...preferences, saveApprovalPreference: async (_, next) => { writes.push(next); return { ...preference, ...next }; },
    },
    '@/hooks/use-workspace-data': {
      useWorkspaceData: () => ({ data: preference, reload() {} }),
      useWorkspaceMutation: () => ({ run: (update) => update(auth) }),
    },
  });
  const Panel = load('components/approvals/personal-preference.tsx', prefHarness.mocks).default;
  const renderPanel = () => prefHarness.render(Panel);
  renderPanel().props.onToggle({ currentTarget: { open: true } });
  const formProps = () => elements(renderPanel(), node => typeof node.type === 'function' && !!node.props.preference)[0];
  let form = formProps();
  // PreferenceForm closes over prefHarness's hook implementations.
  const renderForm = () => prefHarness.render(form.type, form.props);
  prefHarness.states.length = 0;
  let view = renderForm();
  assert.deepEqual(elements(view, node => node.type === 'option').map(node => node.props.value), ['MANUAL']);
  preference = { ...preference, identity_ceiling: 'MEDIUM' };
  form = { type: form.type, props: { preference, onSaved() {} } };
  prefHarness.states.length = 0;
  view = renderForm();
  elements(view, node => node.type === 'select')[0].props.onChange({ target: { value: 'LOW' } });
  view = renderForm();
  elements(view, node => node.type === 'input')[0].props.onChange({ target: { value: '11' } });
  await renderForm().props.onSubmit({ preventDefault() {} });
  assert.equal(writes.length, 0);
  elements(renderForm(), node => node.type === 'input')[0].props.onChange({ target: { value: '0' } });
  await renderForm().props.onSubmit({ preventDefault() {} });
  assert.deepEqual(writes, [{ level: 'LOW', max_auto_denials: 0 }]);
  const knowledge = load('lib/api/knowledge.ts', { '@/lib/api/client': client });
  const file = new Blob(['name,total\norder,1001'], { type: 'text/csv' });
  await knowledge.uploadDocument(auth, 'kb', file);
  await knowledge.uploadDocumentRevision(auth, 'kb', 'doc', file, 'adaptive_v1');
  assert.equal(calls[2][2].has('chunking_strategy'), false);
  assert.equal(calls[3][2].get('chunking_strategy'), 'adaptive_v1');
  const { formatLocator } = load('lib/format/locator.ts');
  const labels = (key, values) => Object.values(values).join(',');
  assert.equal(formatLocator({ type: 'table_row', page: 2, block_index: 0, row: 3, column_start: 1, column_end: 4 }, labels), '2 · 1 · 3,1,4');
  assert.equal(formatLocator({ type: 'text_range', table_index: 2, row_start: 3, row_end: 5 }, labels), '2,3,5');
  console.log('PASS personal delegation scope, revision strategy inheritance and table citation labels');
}

function testAppearance() {
  const appearance = load('lib/appearance.ts');
  const h = harness({ '@/lib/appearance': appearance });
  // Load before the fake window is installed so the provider mounts with the
  // harness's effect implementation, just as it would after server rendering.
  const { ThemeProvider } = load('components/providers/theme-provider.tsx', h.mocks);
  const current = () => h.render(ThemeProvider, { children: null }).props.value;
  const media = Object.assign(new EventTarget(), { matches: true });
  const stored = new Map([[appearance.THEME_STORAGE_KEY, 'dark']]);
  const localStorage = {
    getItem: (key) => stored.get(key) ?? null,
    setItem: (key, value) => stored.set(key, value),
  };
  const root = { dataset: {}, style: new Map() };
  root.style.setProperty = root.style.set;
  const document = { documentElement: root };
  const window = Object.assign(new EventTarget(), { matchMedia: () => media, localStorage });
  const originalWindow = globalThis.window, originalDocument = globalThis.document;
  Object.assign(globalThis, { window, document });
  let unmount;
  try {
    const boot = new Function('document', 'localStorage', 'matchMedia', appearance.appearanceBootstrap);
    for (const [mode, color, dark] of [
      ['dark', null, true], ['system', ' Ab34cD ', false], ['system', '#FFFFFF', true],
      ['unexpected', 'var(--danger)', true],
    ]) {
      stored.set(appearance.THEME_STORAGE_KEY, mode);
      stored.set(appearance.ACCENT_STORAGE_KEY, color);
      media.matches = dark;
      boot(document, localStorage, window.matchMedia);
      const firstPaint = { ...root.dataset };
      appearance.applyAppearance(appearance.readAppearance(), dark);
      assert.deepEqual(root.dataset, firstPaint, 'first paint must agree with hydration');
    }
    boot(document, { getItem() { throw Error('private browsing'); } }, window.matchMedia);
    assert.deepEqual(root.dataset, { theme: 'light', accent: '#3458aa' });
    stored.clear();
    stored.set(appearance.THEME_STORAGE_KEY, 'dark');
    current();
    unmount = h.effects[0]();
    assert.equal(current().mode, 'dark', 'existing explicit choice must survive');
    current().setAccent('#6FdBAa');
    current().setAccent('red; color:blue');
    assert.equal(root.dataset.accent, '#6fdbaa');
    assert.equal(stored.get(appearance.ACCENT_STORAGE_KEY), '#6fdbaa');
    current().setMode('system');
    media.matches = false;
    media.dispatchEvent(new Event('change'));
    assert.equal(root.dataset.theme, 'light');
    current().setMode('dark');
    media.dispatchEvent(new Event('change'));
    assert.equal(root.dataset.theme, 'dark');
    stored.set(appearance.ACCENT_STORAGE_KEY, '#ffffff');
    window.dispatchEvent(Object.assign(new Event('storage'), { key: appearance.ACCENT_STORAGE_KEY }));
    assert.equal(current().accent, '#ffffff');
    current().resetAppearance();
    assert.equal(root.dataset.accent, appearance.DEFAULT_APPEARANCE.accent);
    assert.equal(stored.get(appearance.THEME_STORAGE_KEY), 'light');
    localStorage.setItem = () => { throw Error('blocked'); };
    current().setAccent('#000000');
    assert.equal(current().canPersist, false);
    assert.equal(root.dataset.accent, '#000000', 'blocked storage still allows a local preview');
  } finally {
    unmount?.();
    if (originalWindow === undefined) delete globalThis.window; else globalThis.window = originalWindow;
    if (originalDocument === undefined) delete globalThis.document; else globalThis.document = originalDocument;
  }
  console.log('PASS appearance first paint, legacy choice, live OS changes, accent persistence, storage events and private browsing');
}

async function testRetrievalSnapshotChanges() {
  const replies = [];
  const ui = harness({
    '@/lib/api/retrieval-playground': {
      runRetrievalPlayground: () => new Promise((resolve, reject) => replies.push({ resolve, reject })),
      RetrievalPlaygroundError: class extends Error {},
    },
  });
  const Page = load('app/knowledge/playground/page.tsx', ui.mocks).default;
  const render = () => ui.render(Page);
  const pickers = () => elements(render(), node => Array.isArray(node.props.options));
  const submit = () => elements(render(), node => node.type === 'form')[0].props.onSubmit({ preventDefault() {} });
  const state = (key) => elements(render(), node => node.props.title === key).length;
  pickers()[0].props.onChange('base');
  pickers()[1].props.onChange('first');
  elements(render(), node => node.type === 'textarea')[0].props.onChange({ target: { value: 'question' } });
  const first = submit();
  pickers()[1].props.onChange('second');
  const second = submit();
  pickers()[1].props.onChange('first');
  const third = submit();
  const result = { snapshot_id: 'first', evidence: [], stages: {}, total_latency_ms: 1 };
  replies[2].resolve(result);
  await third;
  assert.equal(state('playground.empty'), 1);
  replies[1].reject(new Error('late failure'));
  await second;
  assert.equal(state('playground.empty'), 1, 'an old error cannot replace the newest result');
  pickers()[0].props.onChange('other-base');
  replies[0].resolve(result);
  await first;
  assert.equal(state('playground.initial'), 1, 'changing the knowledge base discards the old result');
}

async function testRunHistoryFilters() {
  const params = new URLSearchParams();
  const requests = [];
  const versionRequests = [];
  const makeRun = (id, status) => ({
    id, status, trace_id: id, agent_version_number: 1, started_at: '2026-01-01',
    duration_ms: null, total_tokens: null, total_cost_amount: null, tool_call_count: 0,
  });
  const ui = harness({
    'next/navigation': { useSearchParams: () => params },
    '@/lib/api/agents': {
      listAgents: async () => [{ id: 'agent-a', name: 'A' }, { id: 'agent-b', name: 'B' }],
      listAgentVersions: async ({ workspaceId }, agentId) => {
        versionRequests.push({ workspaceId, agentId });
        return [{ id: `version-${agentId}`, version_number: 1, resolved_spec_hash: 'a'.repeat(64) }];
      },
    },
    '@/lib/api/runs': { listRuns: async (input) => {
      requests.push(input);
      if (input.status) return { items: [makeRun('attention-run', input.status)], next_cursor: null };
      return input.cursor
        ? { items: [makeRun('older-run', 'SUCCEEDED')], next_cursor: null }
        : { items: [makeRun('recent-run', 'SUCCEEDED')], next_cursor: 'page-two' };
    } },
  });
  ui.mocks.react.useDeferredValue = value => value;
  const Page = load('app/runs/page.tsx', ui.mocks).default;
  const view = Page().props.children.type;
  const render = () => ui.render(view);
  async function flushChanges() {
    render();
    ui.effects.forEach(effect => effect());
    await tick();
  }
  await flushChanges();
  const toolbar = elements(render(), node => typeof node.props.onSearchChange === 'function')[0];
  toolbar.props.onSearchChange('older-run');
  let tree = render();
  assert.equal(elements(tree, node => node.type === 'table').length, 0);
  const loadMore = elements(tree, node => node.type === 'button' && node.props.children === 'runs.loadMore')[0];
  assert.ok(loadMore, 'an empty search among loaded rows must preserve the next-page action');
  loadMore.props.onClick();
  await tick();
  tree = render();
  assert.ok(elements(tree, node => node.props.href === '/runs/older-run').length);
  assert.deepEqual(requests.map(({ cursor }) => cursor), [null, 'page-two']);

  ui.session.accessToken = 'renewed';
  await flushChanges();
  assert.equal(requests.length, 2, 'token renewal preserves pagination');
  params.set('status', 'NEEDS_ATTENTION');
  await flushChanges();
  assert.equal(requests.length, 3);
  assert.equal(requests.at(-1).cursor, null);
  assert.equal(requests.at(-1).status, 'NEEDS_ATTENTION');
  tree = render();
  assert.ok(elements(tree, node => node.props.value === 'NEEDS_ATTENTION').length);
  assert.ok(elements(tree, node => node.props.href === '/runs/attention-run').length);
  assert.equal(elements(tree, node => node.props.href === '/runs/older-run').length, 0);
  const picker = (label) => elements(render(), node =>
    Array.isArray(node.props.options) && node.props.options[0]?.label === label)[0];
  const versions = () => picker('runs.filters.allVersions').props;
  assert.equal(versions().disabled, true);
  picker('runs.filters.allAgents').props.onChange('agent-a');
  await flushChanges();
  assert.ok(versions().options.some(option => option.value === 'version-agent-a'));
  picker('runs.filters.allAgents').props.onChange('agent-b');
  assert.equal(versions().disabled, true);
  assert.deepEqual(versions().options.map(option => option.value), ['']);
  await flushChanges();
  assert.ok(versions().options.some(option => option.value === 'version-agent-b'));
  ui.session.workspaceId = 'workspace-b';
  await flushChanges();
  assert.equal(picker('runs.filters.allAgents').props.value, '');
  assert.ok(!versionRequests.some(request => request.workspaceId === 'workspace-b'));
  assert.equal(versions().disabled, true);
  params.set('agent_version_id', 'version-from-link');
  const linked = versions();
  assert.equal(linked.disabled, false);
  assert.ok(linked.options.some(option => option.value === 'version-from-link'));
  console.log('PASS run-history URL filters, pagination after empty searches and token renewal');
}

function testLabeledSelect() {
  const ui = harness();
  ui.mocks.react.useId = () => 'test-select';
  const Select = load('components/ui/select.tsx', ui.mocks).default;
  let value = 'one', focused = false;
  const options = [{ value: 'one', label: 'One' }, { value: 'two', label: 'Two' }];
  const render = () => ui.render(Select, { value, options, onChange: next => { value = next; } });
  const trigger = elements(render(), node => node.props.role === 'combobox')[0];
  trigger.props.ref.current = { focus: () => { focused = true; } };
  trigger.props.onClick();
  const opened = render();
  const activeTrigger = elements(opened, node => node.props.role === 'combobox')[0];
  const listbox = elements(opened, node => node.props.role === 'listbox')[0];
  const [activeOption, option] = elements(opened, node => node.props.role === 'option');
  assert.equal(activeTrigger.props['aria-controls'], listbox.props.id);
  assert.equal(activeTrigger.props['aria-activedescendant'], activeOption.props.id);
  let forwardedToLabel = true;
  option.props.onClick({ preventDefault() { forwardedToLabel = false; } });
  assert.equal(forwardedToLabel, false, 'a label must not reactivate the trigger after a pointer selection');
  assert.equal(value, 'two');
  assert.equal(focused, true);
  assert.equal(elements(render(), node => node.props.role === 'listbox').length, 0);
  console.log('PASS labeled select closes after a pointer selection and returns focus to its trigger');
}

// --auth-tabs URL ACCOUNT_FILE uses the real local API and shared browser cookies.
async function testConcurrentAuthTabs(baseUrl, accountFile) {
  const { chromium } = require(process.env.PLAYWRIGHT_MODULE_PATH || 'playwright');
  const { email, password, workspace_id: workspaceId } = JSON.parse(fs.readFileSync(accountFile, 'utf8'));
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge' });
  try {
    const context = await browser.newContext({ locale: 'en-US' });
    const start = await context.newPage();
    await start.goto(new URL('/login', baseUrl).href);
    await start.locator('[name=email]').fill(email);
    await start.locator('[name=password]').fill(password);
    await start.locator('button[type=submit]').click();
    await start.locator('.ws-selector-trigger').waitFor();
    await context.addInitScript(id => {
      localStorage.setItem('agenthub.workspaceId', id);
      localStorage.setItem('agenthub.locale', 'en-US');
    }, workspaceId);
    const paths = ['/support/records', '/runs', '/approvals'];
    const pages = await Promise.all(paths.map(() => context.newPage()));
    const responses = [];
    let active = 0, maxActive = 0;
    for (const page of pages) {
      page.on('request', req => {
        if (new URL(req.url()).pathname === '/api/v1/auth/refresh') {
          active++;
          maxActive = Math.max(maxActive, active);
        }
      });
      page.on('response', res => {
        if (new URL(res.url()).pathname === '/api/v1/auth/refresh') {
          responses.push(res.status());
          active--;
        }
      });
    }
    // Stretch the contention window without inspecting or replacing the real
    // authenticated request or response. All three pages share one cookie jar.
    await context.route('**/api/v1/auth/refresh', async route => {
      await new Promise(resolve => setTimeout(resolve, 150));
      await route.continue();
    });
    const buttons = ['main form[role=search] button[type=submit]', '.runs-toolbar [role=combobox]', 'main details.panel > summary'];
    for (let round = 0; round < 2; round++) {
      await Promise.all(pages.map(async (page, index) => {
        const workspace = page.waitForResponse(r => new URL(r.url()).pathname === '/api/v1/workspaces/' + workspaceId && r.ok());
        await page.goto(new URL(paths[index], baseUrl).href, { waitUntil: 'domcontentloaded', timeout: 90_000 });
        await page.locator('.ws-selector-trigger').waitFor();
        await workspace;
        const button = page.locator(buttons[index]).first();
        await button.focus();
        await page.keyboard.press('Enter');
        if (index === 1) await page.getByRole('listbox').waitFor();
        if (index === 2) await page.locator('main details.panel select').waitFor();
        assert.equal(new URL(page.url()).pathname, paths[index]);
      }));
    }
    assert.equal(responses.length, 6);
    assert.deepEqual([...new Set(responses)], [200]);
    assert.equal(maxActive, 1);
    console.log('PASS six real cookie rotations across two concurrent three-tab navigations, all pages load workspace data and accept keyboard input');
  } finally {
    await browser.close();
  }
}

// --shell-browser URL exercises UI states using browser-local fixtures.
async function testShellBrowser(baseUrl) {
  const { chromium } = require(process.env.PLAYWRIGHT_MODULE_PATH || 'playwright');
  const browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge' });
  const destinations = ['/', '/dashboard', '/research', '/incidents', '/analytics', '/support', '/agents',
    '/knowledge', '/tools', '/runs', '/approvals', '/evaluations', '/settings'];
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    page.setDefaultTimeout(20_000);
    let authenticated = true;
    const workspace = { id: 'shell-workspace', name: 'Shell workspace', organization_id: 'shell-org',
      workspace_role: 'VIEWER', permissions: ['workspace_read'] };
    const conversation = { id: '00000000-0000-4000-8000-000000000103', workspace_id: workspace.id,
      agent_id: 'shell-agent', kind: 'support', title: 'Phone conversation',
      created_by: 'shell-user', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' };
    const workspacePath = '/api/v1/workspaces/' + workspace.id;
    let workspaceAccessUnavailable = false;
    await page.route('**/api/v1/**', async route => {
      const pathname = new URL(route.request().url()).pathname;
      if (workspaceAccessUnavailable && pathname === workspacePath) {
        return route.fulfill({ status: 503, json: { error: { code: 'UNAVAILABLE', message: 'Workspace access unavailable' } } });
      }
      const endpoints = {
        '/api/v1/auth/refresh': { user_id: 'shell-user', access_token: 'test', expires_in: 3600 },
        '/api/v1/organizations': { items: [{ id: 'shell-org', name: 'Shell organization' }] },
        '/api/v1/workspaces': { items: [workspace] },
        [workspacePath]: workspace,
        [workspacePath + '/threads']: { items: [conversation] },
        [workspacePath + '/threads/' + conversation.id]: conversation,
      };
      await route.fulfill({ status: authenticated ? 200 : 401, json: authenticated
        ? endpoints[pathname] ?? { items: [] }
        : { error: { code: 'UNAUTHENTICATED', message: 'Signed out' } } });
    });
    await page.goto(new URL('/', baseUrl).href);
    const nav = page.locator('#app-sidebar nav');
    const links = nav.locator('a');
    async function checkDestinations() {
      await links.first().waitFor({ state: 'visible' });
      assert.deepEqual(await links.evaluateAll(nodes => nodes.map(node => node.getAttribute('href'))), destinations);
      for (const link of await links.all()) {
        await link.focus();
        assert.ok(await link.evaluate(node => node === document.activeElement && node.getBoundingClientRect().width > 0));
        assert.ok(await link.getAttribute('aria-label'));
      }
    }
    const theme = page.locator('.theme-toggle');
    const language = page.locator('.language-toggle');
    await theme.waitFor();
    const initialTheme = await page.locator('html').getAttribute('data-theme');
    const nextTheme = initialTheme === 'dark' ? 'light' : 'dark';
    const initialLocale = await page.locator('html').getAttribute('lang');
    const nextLocale = initialLocale === 'zh-CN' ? 'en-US' : 'zh-CN';
    await theme.focus();
    await page.keyboard.press('Space');
    await language.focus();
    await page.keyboard.press('Enter');
    await page.waitForFunction(([theme, locale]) => document.documentElement.dataset.theme === theme &&
      document.documentElement.lang === locale, [nextTheme, nextLocale]);
    await page.reload();
    await theme.waitFor();
    assert.equal(await page.locator('html').getAttribute('data-theme'), nextTheme);
    assert.equal(await page.locator('html').getAttribute('lang'), nextLocale);
    if (nextLocale !== 'zh-CN') await language.click();
    await page.goto(new URL('/agents/00000000-0000-4000-8000-000000000001/chat', baseUrl).href);
    await page.locator('.breadcrumbs [aria-current="page"]').waitFor();
    assert.match(await page.locator('.breadcrumbs [aria-current="page"]').innerText(), /对话|聊天/);
    await checkDestinations();
    await page.locator('.sidebar-toggle').click();
    await checkDestinations();
    const toggle = page.locator('.nav-toggle');
    const drawer = page.locator('#app-sidebar');
    const finder = page.locator('.page-finder');
    await page.setViewportSize({ width: 320, height: 640 });
    await toggle.click();
    await checkDestinations();
    assert.equal(await drawer.getAttribute('aria-modal'), 'true');
    assert.ok(await page.locator('.app-frame').evaluate(node => node.inert));
    await page.keyboard.press('Tab');
    assert.ok(await drawer.locator('.brand-link').evaluate(node => node === document.activeElement));
    await page.keyboard.press('Shift+Tab');
    assert.ok(await links.last().evaluate(node => node === document.activeElement));
    await page.keyboard.press('Control+k');
    assert.equal(await finder.isVisible(), false);
    await page.keyboard.press('Escape');
    await drawer.waitFor({ state: 'hidden' });
    assert.ok(await toggle.evaluate(node => node === document.activeElement));
    await toggle.click();
    await nav.locator('[href="/support"]').click();
    await page.waitForURL('**/support');
    await drawer.waitFor({ state: 'hidden' });
    assert.ok(await page.locator('main select[name="agent"]').isDisabled(), 'viewer cannot create threads');
    await page.keyboard.press('Control+k');
    const search = finder.getByRole('searchbox');
    await search.fill('/settings');
    assert.equal(await finder.getByRole('link').count(), 1);
    await page.keyboard.press('ArrowDown');
    await page.keyboard.press('Enter');
    await page.waitForURL('**/settings');
    await finder.waitFor({ state: 'hidden' });
    await toggle.click();
    assert.equal(await nav.locator('[href="/settings"]').getAttribute('aria-current'), 'page');
    await drawer.locator('.drawer-close').click();
    await drawer.waitFor({ state: 'hidden' });
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(new URL('/support', baseUrl).href);
    const welcome = page.locator('.thread-welcome');
    await welcome.waitFor();
    const frame = await page.locator('.thread-frame').boundingBox();
    assert.ok((await welcome.boundingBox()).y - frame.y < 80, 'new conversation starts near the top');
    workspace.permissions.push('agent_run');
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(new URL('/support/' + conversation.id, baseUrl).href);
    const composer = page.locator('textarea[name="message"]');
    await composer.fill('Preserve my unsent draft');
    const detailsToggle = page.locator('.thread-side-toggle');
    const details = page.locator('#conversation-details');
    await detailsToggle.focus();
    await page.keyboard.press('Enter');
    await details.waitFor();
    assert.equal(await composer.isVisible(), false);
    assert.ok((await details.innerText()).trim().length > 0);
    assert.ok(await detailsToggle.getByText('返回对话').isVisible());
    await page.keyboard.press('Escape');
    assert.ok(await detailsToggle.evaluate(node => node === document.activeElement));
    assert.ok(await composer.isVisible());
    assert.equal(await composer.inputValue(), 'Preserve my unsent draft');
    await detailsToggle.click();
    const history = page.locator('[aria-controls="conversation-history"]');
    await history.click();
    await page.locator('#conversation-history').waitFor();
    assert.equal(await details.isVisible(), false);
    await page.keyboard.press('Escape');
    assert.ok(await history.evaluate(node => node === document.activeElement));
    assert.equal(await composer.inputValue(), 'Preserve my unsent draft');
    workspaceAccessUnavailable = true;
    await page.reload();
    await composer.waitFor();
    assert.ok(await composer.isDisabled(), 'an unavailable workspace permission lookup must keep sending disabled');
    workspaceAccessUnavailable = false;
    authenticated = false;
    await page.reload();
    await page.waitForURL('**/login');
    assert.equal(await drawer.count(), 0);
    console.log('PASS browser shell: all destinations, collapsed rail, 320px drawer, focus loop, Escape, search navigation, viewer permissions and signed-out redirect');
  } finally {
    await browser.close();
  }
}

async function testWorkspaceCreationUsesTargetOrganization() {
  const writes = [];
  const tenant = load('lib/api/tenancy.ts');
  const h = harness({ '@/lib/api/tenancy': {
    ...tenant, createWorkspace: async (_token, body) => { writes.push(body); return { id: 'first-workspace' }; },
  } });
  Object.assign(h.session, {
    connected: false, organizationId: '', workspaceId: '', workspaces: [], reloadTenancy: async () => {},
    setActiveWorkspace() {}, organizations: [
      { id: 'read-only', name: 'Existing org', org_role: 'MEMBER' },
      { id: 'owned', name: 'New org', org_role: 'OWNER' },
    ],
  });
  const Settings = load('app/settings/page.tsx', h.mocks).default;
  const workspaceForm = () => elements(h.render(Settings), el => el.props.id === 'create-workspace')[0];
  workspaceForm();
  for (const effect of h.effects) effect();
  let form = workspaceForm();
  const select = () => elements(form, el => typeof el.props.onChange === 'function' && el.props.options)[0];
  assert.equal(select().props.value, 'owned');
  elements(form, el => el.type === 'input')[0].props.onChange({ target: { value: 'First' } });
  select().props.onChange('read-only');
  form = workspaceForm();
  const submit = () => elements(form, el => el.props.type === 'submit')[0];
  assert.equal(submit().props.disabled, true);
  await form.props.onSubmit({ preventDefault() {} });
  assert.deepEqual(writes, []);
  select().props.onChange('owned');
  form = workspaceForm();
  assert.equal(submit().props.disabled, false);
  await form.props.onSubmit({ preventDefault() {} });
  assert.deepEqual(writes, [{ organization_id: 'owned', name: 'First' }]);
  console.log('PASS organization-only onboarding and per-target workspace creation roles');
}

function testWorkspaceRecoveryEntry() {
  const view = harness({ '@/lib/api/tenancy': load('lib/api/tenancy.ts') });
  const { SessionRequired, ErrorState } = load('components/ui/states.tsx', view.mocks);
  let retries = 0;
  Object.assign(view.session, {
    organizations: [], workspaces: [], tenancyError: { code: 'DIRECTORY_UNAVAILABLE' },
    reloadTenancy: () => { retries++; },
  });
  const error = view.render(SessionRequired, {});
  assert.equal(error.type, ErrorState);
  error.props.onRetry();
  assert.equal(retries, 1);
  view.session.tenancyError = null;
  const destination = () => elements(view.render(SessionRequired, {}), item => item.type === 'a')[0].props.href;
  assert.equal(destination(), '/settings#create-organization');
  view.session.organizations = [{ id: 'org', org_role: 'MEMBER' }];
  assert.equal(destination(), '/settings#create-organization');
  view.session.organizations = [{ id: 'org', org_role: 'OWNER' }];
  assert.equal(destination(), '/settings#create-workspace');
}

function testModelSettingsRoles() {
  const resources = {
    credentials: [{ id: 'credential', provider: 'openai-compatible', name: 'Test provider', enabled: true }],
    profiles: [{ id: 'profile', provider_credential_id: 'credential', model: 'test-model', enabled: true }],
  };
  const view = harness({
    '@/hooks/use-workspace-data': {
      useWorkspaceData: (_, key) => ({ loaded: true, data: resources[key.split(':')[0]], reload() {} }),
      useWorkspaceMutation: () => ({}),
    },
  });
  const Page = load('app/settings/models/page.tsx', view.mocks).default;
  for (const [permissions, credentials, profiles] of [
    [null, false, false], [['workspace_read'], false, false],
    [['workspace_read', 'agent_edit'], false, true],
    [['workspace_read', 'agent_edit', 'workspace_administration'], true, true],
  ]) {
    view.session.permissions = permissions;
    const panels = elements(view.render(Page), node => node.props.ariaLabel?.startsWith('settings.models.'));
    assert.equal(panels.length, 2);
    for (const [panel, allowed] of [[panels[0], credentials], [panels[1], profiles]]) {
      assert.equal(Boolean(panel.props.actions), allowed);
      assert.equal(elements(panel, node => node.type === 'button').length, allowed ? 3 : 0);
      assert.ok(elements(panel, node => node.type === 'tbody').length, 'readers keep the populated table');
    }
  }
}

async function testRefreshCoalescing() {
  let attempts = 0;
  let finish, fail;
  const client = load('lib/api/auth.ts', {
    '@/lib/api/client': { publicApiRequest: () => {
      attempts++;
      return new Promise((resolve, reject) => { finish = resolve; fail = reject; });
    } },
  });
  const first = client.refresh();
  const duplicate = client.refresh();
  assert.equal(first, duplicate);
  await tick();
  assert.equal(attempts, 1);
  fail(new Error('test refresh failed'));
  await assert.rejects(first, /test refresh failed/);
  const later = client.refresh();
  await tick();
  assert.equal(attempts, 2);
  finish({ user_id: 'test-user' });
  assert.deepEqual(await later, { user_id: 'test-user' });
  console.log('PASS same-tab refresh coalesces requests and releases failed requests for later use');
}

async function testRenewalIdentity() {
  const pending = [];
  let refreshForRequest;
  const workspaceLoads = [];
  const h = harness({
    '@/lib/api/auth': {
      login: async ({ email }) => ({ user_id: email, access_token: email + '-login' }),
      logout: async () => {},
      refresh: () => new Promise((resolve, reject) => pending.push({ resolve, reject })),
    },
    '@/lib/api/tenancy': {
      getWorkspace: () => new Promise((resolve, reject) => workspaceLoads.push({ resolve, reject })),
      listOrganizations: async () => [],
      listWorkspaces: async () => [{ id: 'shared', organization_id: 'org' }],
    },
    '@/lib/api/client': { invalidateWorkspaceReads() {}, setTokenRefresher: fn => { refreshForRequest = fn; } },
  });
  const Provider = load('components/providers/session-provider.tsx', h.mocks).FrontendSessionProvider;
  function render() {
    const value = h.render(Provider, {}).props.value;
    // Install the two callbacks used by timer/transport renewal without bootstrapping cookies.
    for (const effect of h.effects) {
      if (/setTokenRefresher|renewRef\.current =/.test(effect.toString())) effect();
    }
    return value;
  }
  await render().signIn({ email: 'a', password: 'fixture' });
  let active = render();
  const loadWorkspaceAccess = () => h.effects.find(effect => effect.toString().includes('getWorkspace'))();
  loadWorkspaceAccess();
  workspaceLoads.shift().reject(Error('temporary permission read failure'));
  await tick();
  active = render();
  assert.equal(active.permissionsFailed, true);
  active.retryPermissions();
  active = render();
  assert.equal(active.permissionsFailed, false);
  loadWorkspaceAccess();
  workspaceLoads.shift().resolve({ permissions: ['agent_run'] });
  await tick();
  active = render();
  assert.deepEqual(active.permissions, ['agent_run']);
  loadWorkspaceAccess();
  const obsoleteAccess = workspaceLoads.shift();
  active.setActiveWorkspace('other');
  active = render();
  assert.equal(active.permissions, null);
  loadWorkspaceAccess();
  workspaceLoads.shift().resolve({ permissions: [] });
  obsoleteAccess.resolve({ permissions: ['agent_run'] });
  await tick();
  active = render();
  assert.deepEqual(active.permissions, []);
  active.setActiveWorkspace('shared');
  active = render();
  const firstSession = active.sessionId;
  const same = refreshForRequest();
  pending.shift().resolve({ user_id: 'a', access_token: 'a-renewed' });
  assert.equal(await same, 'a-renewed');
  active = render();
  assert.equal(active.sessionId, firstSession);
  assert.equal(active.accessToken, 'a-renewed');
  assert.equal(active.workspaceId, 'shared');
  const staleRequest = refreshForRequest;
  const foreign = refreshForRequest();
  pending.shift().resolve({ user_id: 'b', access_token: 'b-other-tab' });
  assert.equal(await foreign, null);
  active = render();
  assert.equal(active.status, 'UNAUTHENTICATED');
  assert.equal(active.workspaceId, '');
  assert.equal(active.permissions, null);

  for (const lateFailure of [false, true]) {
    await active.signIn({ email: 'a', password: 'fixture' });
    active = render();
    const old = refreshForRequest();
    const late = pending.shift();
    await active.signOut();
    await render().signIn({ email: 'b', password: 'fixture' });
    active = render();
    assert.equal(await staleRequest(), null);
    const newSession = active.sessionId;
    const own = refreshForRequest();
    assert.equal(pending.length, 0, 'the previous cookie exchange must settle first');
    if (lateFailure) late.reject(Error('obsolete renewal'));
    else late.resolve({ user_id: 'a', access_token: 'stale' });
    assert.equal(await old, null);
    await tick();
    assert.equal(render().accessToken, 'b-login');
    pending.shift().resolve({ user_id: 'b', access_token: 'b-renewed' });
    assert.equal(await own, 'b-renewed');
    active = render();
    assert.equal(active.userId, 'b');
    assert.equal(active.sessionId, newSession);
    await active.signOut();
    active = render();
  }
  // A late 401 from an old request must consult its initiating identity.
  const client = load('lib/api/client.ts');
  const prevFetch = globalThis.fetch;
  let answer, oldCalls = 0, newCalls = 0;
  try {
    globalThis.fetch = () => new Promise(resolve => { answer = resolve; });
    client.setTokenRefresher(async () => { oldCalls++; return null; });
    const old = client.apiRequest('/api/v1/test', 'old-token');
    client.setTokenRefresher(async () => { newCalls++; return 'new-token'; });
    answer(new Response(JSON.stringify({ error: { code: 'UNAUTHENTICATED' } }), { status: 401 }));
    await assert.rejects(old, error => error.status === 401);
    assert.deepEqual([oldCalls, newCalls], [1, 0]);
  } finally {
    globalThis.fetch = prevFetch;
  }
  console.log('PASS renewal identity, old response isolation, and origin-scoped 401 retry');
}

async function main() {
  const artifactClient = load('lib/api/artifacts.ts', {
    '@/lib/api/client': { isRecord: value => !!value && typeof value === 'object' && !Array.isArray(value) },
    '@/lib/api/tenancy': {},
  });
  const metric = {
    question: null, metric_arguments: { windows: [{ start_date: '2026-03-15', end_date: '2026-03-15' }], platform: 'ios' },
    columns: ['signups', 'views'], rows: [[14, 45]], row_count: 1, truncated: false,
    provenance: { run_id: 'run', tool_identity: 'get_registration_conversion', tool_call_id: 'call', step_sequence: 2 },
  };
  const metricQuery = artifactClient.readAnalysisQueryResultContent(metric);
  assert.deepEqual(artifactClient.queryResultPayload(metricQuery), metric);
  assert.deepEqual(artifactClient.readAnalysisFindingContent({ queries: [metric] }).queries, [metricQuery]);
  console.log('PASS metric query arguments, rows and provenance survive finding attachment without SQL');
  await testRenewalIdentity();
  {
    const h = harness();
    const Notice = load('components/apps/workspace-access-notice.tsx', h.mocks).default;
    const render = () => h.render(Notice, { denied: 'readOnly' });
    h.session.permissions = null;
    assert.match(renderToStaticMarkup(render()), /accessChecking/);
    h.session.permissionsFailed = true;
    let retries = 0;
    h.session.retryPermissions = () => { retries++; };
    assert.match(renderToStaticMarkup(render()), /accessUnavailable/);
    elements(render(), node => node.type === 'button')[0].props.onClick();
    assert.equal(retries, 1);
    h.session.permissions = [];
    assert.match(renderToStaticMarkup(render()), /readOnly/);
  }
    await testWorkspaceCreationUsesTargetOrganization();
    await testRefreshCoalescing();
  testModelSettingsRoles();
  testWorkspaceRecoveryEntry();
  const directory = harness({
    '@/components/layout/menu-keyboard': { useMenuKeyboardNav: () => ({ current: null }) },
    '@/i18n/provider': { useI18n: () => ({ t: key => key, errorText: (_, message) => message }) },
  });
  let selectedWorkspace, retries = 0;
  Object.assign(directory.session, {
    panelOpen: true, organizations: [], workspaces: [],
    tenancyError: { code: 'TEMP_UNAVAILABLE', message: 'Directory unavailable' },
    reloadTenancy() {
      retries++;
      directory.session.tenancyError = null;
      directory.session.workspaces = [{ id: 'b', name: 'Beta', organization_id: 'org-b' }];
    },
    setActiveWorkspace(id) { selectedWorkspace = id; },
  });
  const Selector = load('components/layout/workspace-selector.tsx', directory.mocks).default;
  const menuItems = () => elements(directory.render(Selector), node => node.props.role === 'menuitem');
  assert.deepEqual(menuItems().map(item => item.props.children), ['common.retry']);
  menuItems()[0].props.onClick();
  assert.equal(retries, 1);
  assert.deepEqual(menuItems().map(item => item.props.children), ['Beta']);
  menuItems()[0].props.onClick();
  assert.equal(selectedWorkspace, 'b');
  console.log('PASS workspace directory error can be retried and recovered workspace selected');
  {
    const calls = { list: 0, detail: 0 };
    const doc = { id: 'd', current_revision_id: 'r', current_revision_status: 'READY' };
    const rev = { revision: { id: 'r', ingestion_status: 'PROCESSING' }, ingestion_job: { stage: 'INDEXING' } };
    let tick, onVisibility;
    const oldWindow = global.window, oldDocument = global.document;
    global.window = { setInterval(fn) { tick = fn; return 1; }, clearInterval() { tick = null; } };
    global.document = { hidden: false,
      addEventListener(_, fn) { onVisibility = fn; }, removeEventListener() { onVisibility = null; } };
    try {
      const h = harness({ '@/hooks/use-workspace-data': {
        useWorkspaceData(_, key) {
          const list = key.startsWith('kb-documents:'), detail = key.startsWith('kb-revisions:');
          return { data: list ? [doc] : detail ? [rev] : [], loaded: true, loading: false,
            reload() { if (list) calls.list++; if (detail) calls.detail++; } };
        },
        useWorkspaceMutation: () => ({}),
      } });
      const component = load('app/knowledge/[knowledgeBaseId]/knowledge-detail-client.tsx', h.mocks).default;
      const setup = () => { h.render(component, { knowledgeBaseId: 'kb' }); return h.effects.at(-1)(); };
      h.states[1] = 'd';
      const stop = setup();
      global.document.hidden = true;
      tick();
      assert.deepEqual(calls, { list: 0, detail: 0 });
      global.document.hidden = false;
      onVisibility();
      assert.deepEqual(calls, { list: 0, detail: 1 });
      stop();
      assert.equal(onVisibility, null);
      rev.revision.ingestion_status = 'READY';
      assert.equal(setup(), undefined);
      assert.equal(tick, null);
      h.states[1] = null;
      rev.revision.ingestion_status = 'PROCESSING';
      assert.equal(setup(), undefined);
      console.log('PASS expanded revision refreshes after the list is terminal, pauses while hidden and stops on close or completion');
    } finally {
      global.window = oldWindow;
      global.document = oldDocument;
    }
  }
  testAppearance();
  await testRunHistoryFilters();
  await testRetrievalSnapshotChanges();
  testLabeledSelect();
  await testIngestionAndPreferences();
  const { autoBreadcrumbs } = load('components/layout/breadcrumbs.tsx');
  const trialRun = '12345678-1234-4234-8234-123456789abc';
  assert.deepEqual(autoBreadcrumbs(`/evaluations/runs/${trialRun}`, String), [
    { label: 'nav.evaluations', href: '/evaluations' }, { label: 'common.detail', href: undefined },
  ]);
  assert.equal(autoBreadcrumbs(`/runs/${trialRun}`, String)[0].href, '/runs');
  for (const parent of [`/agents/${trialRun}`, `/evaluations/datasets/${trialRun}`]) {
    const crumbs = autoBreadcrumbs(`${parent}/versions/${trialRun}`, String);
    assert.equal(crumbs.at(-2).href, parent);
    assert.equal(crumbs.at(-1).href, undefined);
    assert.ok(!crumbs.some(({ href }) => href === `${parent}/versions`));
  }
  // Check every app-router page, including both routes of an optional catch-all.
  const appDirectory = path.join(web, 'app');
  const pages = new Set();
  function visitPages(directory) {
    for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
      if (entry.isDirectory()) visitPages(path.join(directory, entry.name));
      else if (entry.name === 'page.tsx') {
        const route = '/' + path.relative(appDirectory, directory).split(path.sep).join('/');
        const catchAll = /\/\[\[\.\.\.[^/]+\]\]$/;
        const base = route.replace(catchAll, '').replace(/\[[^/]+\]/g, trialRun);
        pages.add(base);
        if (catchAll.test(route)) pages.add(`${base}/${trialRun}`);
      }
    }
  }
  visitPages(appDirectory);
  for (const route of pages) {
    for (const crumb of autoBreadcrumbs(route, String) ?? []) {
      if (crumb.href) assert.ok(pages.has(crumb.href), `${route} links to missing page ${crumb.href}`);
    }
  }
  console.log('PASS generated breadcrumb ancestors resolve to app-router pages');
  const { Markdown } = load('components/ui/markdown.tsx');
  const html = renderToStaticMarkup(React.createElement(Markdown, {
    text: '<script>alert(1)</script> & "ok"\n\n[search](https://example.com/?a=1&b=2)\n\n- bullet\n1. numbered\n- last\n\n[bad](javascript:alert(1))',
  }));
  assert.ok(html.includes('&lt;script&gt;'));
  assert.ok(!html.includes('&amp;lt;'));
  assert.ok(html.includes('href="https://example.com/?a=1&amp;b=2"'));
  assert.ok(!html.includes('href="javascript:'));
  assert.ok(html.includes('<ul><li>bullet</li></ul><ol><li>numbered</li></ol><ul><li>last</li></ul>'));
  console.log('PASS Markdown text, link query, XSS protocol and mixed lists');

  const renderMarkdown = (text) => renderToStaticMarkup(React.createElement(Markdown, { text }));
  const table = renderMarkdown([
    'Lead in', '| Group | Units | Note |', '| :--- | ---: | --- |',
    '| A\\|B | 0 | &lt;img src=x&gt; &amp; \\*literal\\* |',
    '| \\_name\\_ | -2 | &amp;lt; &quot;Q&quot; &#x27;X&#x27; &#64; &#58; |', 'After',
  ].join('\n'));
  assert.match(table, /<p>Lead in<\/p><div class="data-table md-table"><table>/);
  assert.match(table, /<th scope="col">Group<\/th>/);
  assert.match(table, /<td>A\|B<\/td><td>0<\/td><td>&lt;img src=x&gt; &amp; \*literal\*<\/td>/);
  assert.match(table, /<td>_name_<\/td><td>-2<\/td><td>&amp;lt; &quot;Q&quot; &#x27;X&#x27; @ :<\/td>/);
  assert.match(table, /<\/table><\/div><p>After<\/p>/);
  assert.ok(!table.includes('<img'));
  const empty = renderMarkdown('| Region |\n| --- |');
  assert.match(empty, /<th scope="col">Region<\/th><\/tr><\/thead><tbody><\/tbody>/);
  assert.ok(!renderMarkdown('literal | prose\n--x | y').includes('<table'));
  console.log('PASS conversation Markdown pipe tables, empty rows and escaped literal cells');

  let previewResult = { data: null, loaded: false, loading: false, error: null, reload() {} };
  const previewHarness = harness({ '@/hooks/use-workspace-data': { useWorkspaceData: () => previewResult } });
  const { SnapshotChunkPreview } = load('components/knowledge/snapshot-preview.tsx', previewHarness.mocks);
  const previewProps = { knowledgeBaseId: 'kb', snapshotId: 'snapshot' };
  previewHarness.session.permissions = null;
  let previewTree = previewHarness.render(SnapshotChunkPreview, previewProps);
  assert.equal(elements(previewTree, (node) => node.type === 'button')[0].props.disabled, true);
  previewHarness.session.permissions = ['knowledge_run'];
  previewTree = previewHarness.render(SnapshotChunkPreview, previewProps);
  elements(previewTree, (node) => node.type === 'button')[0].props.onClick();
  previewResult = { ...previewResult, loaded: true, data: { offset: 0, total: 12, items: [{ chunk_id: 'old', document_revision_id: 'revision', text: 'frozen', truncated: true }] } };
  previewTree = previewHarness.render(SnapshotChunkPreview, previewProps);
  assert.equal(elements(previewTree, (node) => node.type === 'pre').length, 1);
  elements(previewTree, (node) => node.type === 'button' && node.props.children === 'snapshotPreview.next')[0].props.onClick();
  previewTree = previewHarness.render(SnapshotChunkPreview, previewProps);
  assert.equal(elements(previewTree, (node) => node.type === 'pre').length, 0, 'old page cannot flash under a new offset');
  previewHarness.session.permissions = [];
  previewTree = previewHarness.render(SnapshotChunkPreview, previewProps);
  assert.equal(elements(previewTree, (node) => node.type === 'section').length, 0, 'permission loss removes content');
  console.log('PASS snapshot permission loading, pagination stale data and permission loss');

  let snapshotPayload = { workspace_id: 'workspace-a', knowledge_base_id: 'kb', snapshot_id: 'snapshot', total: 1, offset: 0, limit: 10, items: [{ chunk_id: 'chunk', document_revision_id: 'revision', ordinal: 0, text: 'frozen', truncated: false }] };
  const snapshotApi = load('lib/api/knowledge.ts', { '@/lib/api/client': {
    apiRequest: async () => snapshotPayload,
    isRecord: (value) => value !== null && typeof value === 'object' && !Array.isArray(value),
    ApiError: class extends Error {},
  } });
  const previewAuth = { workspaceId: 'workspace-a', accessToken: 'token' };
  assert.equal((await snapshotApi.previewSnapshotChunks(previewAuth, 'kb', 'snapshot', 0)).items[0].text, 'frozen');
  const validSnapshot = snapshotPayload;
  for (const bad of [
    { ...validSnapshot, workspace_id: 'other' },
    { ...validSnapshot, snapshot_id: 'other' },
    { ...validSnapshot, offset: 10 },
    { ...validSnapshot, items: [{ ...validSnapshot.items[0], text: 'x'.repeat(4097) }] },
  ]) {
    snapshotPayload = bad;
    await assert.rejects(snapshotApi.previewSnapshotChunks(previewAuth, 'kb', 'snapshot', 0));
  }
  console.log('PASS snapshot response workspace, frozen identity, offset and content bounds');

  const knowledgeHarness = harness();
  const KnowledgeDetail = load('app/knowledge/[knowledgeBaseId]/knowledge-detail-client.tsx', knowledgeHarness.mocks).default;
  knowledgeHarness.session.connected = false;
  knowledgeHarness.render(KnowledgeDetail, { knowledgeBaseId: 'kb' });
  const disconnectedEffects = knowledgeHarness.effects.length;
  knowledgeHarness.session.connected = true;
  knowledgeHarness.render(KnowledgeDetail, { knowledgeBaseId: 'kb' });
  assert.equal(knowledgeHarness.effects.length, disconnectedEffects, 'login hydration must not change hook order');
  console.log('PASS knowledge detail hook order across login hydration');

  const copyHarness = harness();
  const { CodeBlock } = load('components/ui/markdown.tsx', copyHarness.mocks);
  const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  try {
    let copied;
    Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { clipboard: { writeText: async (text) => { copied = text; } } } });
    const code = '<script>unsafe()</script>\n\tconst x = 1;';
    const { Markdown: SafeMarkdown } = load('components/ui/markdown.tsx', { '@/i18n/provider': copyHarness.mocks['@/i18n/provider'] });
    const fencedHtml = renderToStaticMarkup(React.createElement(SafeMarkdown, { text: '```\n' + code + '\n```' }));
    assert.ok(!fencedHtml.includes('<script>'));
    assert.ok(fencedHtml.includes('&lt;script&gt;'));
    assert.ok(fencedHtml.includes('contain:inline-size'));
    const fencedTable = renderToStaticMarkup(React.createElement(SafeMarkdown, {
      text: ['```text', '| name | value |', '| --- | --- |', '| a | 1 |', '```'].join('\n'),
    }));
    assert.ok(fencedTable.includes('<pre><code>| name | value |'));
    assert.ok(!fencedTable.includes('<table>'));
    let tree = copyHarness.render(CodeBlock, { code });
    await elements(tree, (node) => node.type === 'button')[0].props.onClick();
    assert.equal(copied, code);
    assert.equal(copyHarness.states[0], 'copied');
    navigator.clipboard.writeText = async () => { throw new Error('denied'); };
    tree = copyHarness.render(CodeBlock, { code });
    await elements(tree, (node) => node.type === 'button')[0].props.onClick();
    assert.equal(copyHarness.states[0], 'failed');
    let resolve;
    navigator.clipboard.writeText = () => new Promise((done) => { resolve = done; });
    const pending = elements(copyHarness.render(CodeBlock, { code }), (node) => node.type === 'button')[0].props.onClick();
    const cleanup = copyHarness.effects[0]();
    cleanup();
    resolve(); await pending;
    assert.equal(copyHarness.states[0], 'idle', 'stale copy cannot update after content change/unmount');
    console.log('PASS fenced code exact copy, permission failure and stale completion');
  } finally {
    if (originalNavigator) Object.defineProperty(globalThis, 'navigator', originalNavigator);
    else delete globalThis.navigator;
  }

  for (const kind of ['datasets', 'experiments']) {
    const calls = [];
    let pending;
    const h = harness({ '@/lib/api/evaluation': {
      [kind === 'datasets' ? 'listDatasets' : 'listExperiments']: async (_auth, query) => {
        calls.push(query.offset);
        if (pending) return pending;
        return { items: Array.from({ length: query.offset === 50 ? 50 : 21 }, (_, i) => ({ id: String(query.offset + i), build_sha: 'abc1234' })), total: 121 };
      },
    }});
    const Page = load(`app/evaluations/${kind}/page.tsx`, h.mocks).default;
    h.render(Page);
    const first = Array.from({ length: 50 }, (_, i) => ({ id: String(i), build_sha: 'abc1234' }));
    h.states[0] = first; h.states[1] = 121; h.states[7] = true;
    const clickMore = () => {
      const tree = h.render(Page);
      const button = elements(tree, (node) => node.type === 'button' && node.props.children === `evaluation.${kind}.loadMore`)[0];
      assert.ok(button, `${kind} must offer pagination`);
      button.props.onClick();
    };
    clickMore(); await tick();
    clickMore(); await tick();
    assert.deepEqual(calls, [50, 100]);
    assert.equal(h.states[2].flat().length, 71);
    assert.equal(first.length, 50, 'render must not mutate first-page state');
    assert.equal(h.states[4], false, 'end of listing hides pagination');
    h.states[2] = []; h.states[4] = true;
    let resolve;
    pending = new Promise((done) => { resolve = done; });
    clickMore();
    h.session.sessionId = 2;
    h.render(Page);
    resolve({ items: [{ id: 'old-workspace-row' }], total: 121 });
    await tick();
    assert.deepEqual(h.states[2], [], 'old workspace page must not land');
    console.log(`PASS ${kind} three pages, immutable state, end detection and stale session`);
  }

  const h = harness({ '@/lib/api/tenancy': {
    listWorkspaceMembers: async () => [{ user_id: 'self', email: 'self@example.com', role: 'VIEWER' }],
    listOrganizationMembers: async () => { throw new Error('must not query org as ordinary member'); },
  }});
  const Members = load('app/settings/members/page.tsx', h.mocks).default;
  h.render(Members);
  h.effects.at(-1)(); await tick();
  assert.equal(h.states[1].length, 1);
  assert.equal(h.states[2], null);
  console.log('PASS ordinary member can read workspace roster without org-admin request');
  h.session.permissions = null;
  h.mocks['@/lib/api/tenancy'].listOrganizationMembers = async () => { throw { status: 403 }; };
  h.render(Members);
  h.effects.at(-1)(); await tick();
  assert.equal(h.states[1].length, 1);
  assert.equal(h.states[2], null);
  console.log('PASS org-only 403 during permission loading preserves workspace roster');
  h.session.permissions = null;
  h.states[1] = [{ user_id: 'other', email: 'other@example.test', role: 'VIEWER' }];
  h.states[4] = true;
  assert.equal(elements(h.render(Members), el => el.type === 'button' && el.props.children === 'settings.members.remove').length, 0);
  h.session.permissions = ['workspace_administration'];
  assert.equal(elements(h.render(Members), el => el.type === 'button' && el.props.children === 'settings.members.remove').length, 1);
  console.log('PASS unknown workspace access hides other-member removal, confirmed workspace administration allows it');

  const threadCalls = [];
  const threadApi = {
    listThreads: async (_auth, query) => { threadCalls.push(query); return []; },
    listThreadTurns: async () => [],
    getThread: async () => ({ agent_id: 'agent-b', kind: 'general' }),
    createThread: async () => { throw new Error('create was not requested'); },
    deleteThread: async () => { throw new Error('delete was not requested'); },
    patchThread: async () => { throw new Error('rename was not requested'); },
  };
  const workbenchHarness = harness({
    '@/lib/api/threads': threadApi,
    '@/lib/api/artifacts': { listThreadArtifacts: async () => [] },
    '@/lib/api/agents': { listAgents: async () => [{ id: 'agent-a', name: 'Agent A' }] },
    '@/components/apps/app-conversation-pane': { __esModule: true, default: () => React.createElement('section', { 'data-testid': 'conversation' }) },
    '@/components/ui/icon': { __esModule: true, default: () => React.createElement('span', { 'aria-hidden': 'true' }) },
    '@/components/ui/states': {
      EmptyState: ({ title }) => React.createElement('div', null, title),
      ErrorState: ({ message }) => React.createElement('div', { role: 'alert' }, message),
      InlineError: ({ error, fallback }) => error
        ? React.createElement('div', { role: 'alert' }, error.message ?? fallback)
        : null,
      LoadingState: () => React.createElement('div', { role: 'status' }, 'loading'),
      SessionRequired: () => React.createElement('div', null, 'session required'),
    },
    '@/components/evaluation/hash-value': {
      InlineConfirm: ({ title }) => React.createElement('div', null, title),
    },
  });
  const Workbench = load('components/apps/app-workbench.tsx', workbenchHarness.mocks).default;
  workbenchHarness.render(Workbench, {
    copy: { agentId: 'agent-a', kind: 'general', basePath: '/agents/agent-a/chat' },
    threadId: 'thread-b',
    children: () => null,
  });
  const listQuery = workbenchHarness.queries.find((query) => query.key.startsWith('app-threads:'));
  await listQuery.fn(workbenchHarness.session);
  assert.deepEqual(threadCalls[0], { kind: 'general', agentId: 'agent-a', limit: 20, offset: 0 });
  console.log('PASS AppWorkbench thread list sends the server-side app and agent filters');
  const countedCalls = [];
  const countsHarness = harness({
    '@/lib/api/threads': {
      listThreads: async (_auth, options) => {
        countedCalls.push(options);
        return [{ id: 'with-0', turn_count: 0 }, { id: 'with-7', turn_count: 7 }, { id: 'older-server' }];
      },
      listThreadTurns: () => { throw new Error('do not download conversation bodies for the rail'); },
    },
    '@/lib/api/artifacts': { listThreadArtifacts: () => { throw new Error('do not download artifacts for a turn count'); } },
  });
  const CountedWorkbench = load('components/apps/app-workbench.tsx', countsHarness.mocks).default;
  for (const kind of ['research', 'support']) {
    countsHarness.render(CountedWorkbench, { copy: { kind, basePath: '/' + kind }, children: () => null });
    const query = countsHarness.queries.find((item) => item.key.startsWith('app-threads:'));
    const result = await query.fn(countsHarness.session, 20);
    assert.deepEqual(countedCalls.at(-1), { kind, agentId: undefined, limit: 20, offset: 20, includeTurnCount: true });
    assert.deepEqual(result.map((item) => item.values), [{ turns: 0 }, { turns: 7 }, null]);
  }
  console.log('PASS support and research rails use the paged count, retain true zero, and skip missing metadata');
  const threadQuery = workbenchHarness.queries.find((query) => query.key.startsWith('app-thread:'));
  await assert.rejects(threadQuery.fn(workbenchHarness.session), (error) =>
    error.code === 'THREAD_NOT_FOUND' && error.status === 404);
  console.log('PASS AppWorkbench rejects a mismatched agent or app deep link before mounting the conversation');

  workbenchHarness.session.permissions = [];
  let viewerTree = workbenchHarness.render(Workbench, {
    copy: { agentId: 'agent-a', kind: 'general', basePath: '/agents/agent-a/chat' },
    children: () => null,
  });
  const viewerNewButton = elements(viewerTree, (node) => node.type === 'button' && String(node.props.className).includes('thread-new'))[0];
  const viewerCreateButton = elements(viewerTree, (node) => node.type === 'button' && node.props.type === 'submit')[0];
  assert.equal(viewerNewButton.props.disabled, true);
  assert.equal(viewerCreateButton.props.disabled, true);

  workbenchHarness.session.permissions = ['agent_run'];
  const authorizedTree = workbenchHarness.render(Workbench, {
    copy: { agentId: 'agent-a', kind: 'general', basePath: '/agents/agent-a/chat' },
    children: () => null,
  });
  const authorizedNewButton = elements(authorizedTree, (node) => node.type === 'button' && String(node.props.className).includes('thread-new'))[0];
  assert.equal(authorizedNewButton.props.disabled, false);

  const permissionHarness = harness({
    '@/hooks/use-workspace-data': {
      useWorkspaceData: (_fn, key) => ({
        data: key.startsWith('app-thread:')
          ? { id: 'thread-a', title: 'Thread A', agent_id: 'agent-a', kind: 'general', updated_at: 'now' }
          : key.startsWith('app-turns:') || key.startsWith('app-artifacts:') || key.startsWith('app-threads:')
            ? []
            : null,
        loaded: true,
        error: null,
      }),
      useWorkspaceMutation: () => ({ run: (fn) => fn(permissionHarness.session) }),
    },
    '@/lib/api/threads': threadApi,
    '@/lib/api/artifacts': { listThreadArtifacts: async () => [] },
    '@/lib/api/agents': { listAgents: async () => [{ id: 'agent-a', name: 'Agent A' }] },
    '@/components/apps/app-conversation-pane': { __esModule: true, default: () => React.createElement('section', { 'data-testid': 'conversation' }) },
    '@/components/ui/icon': { __esModule: true, default: () => React.createElement('span', { 'aria-hidden': 'true' }) },
    '@/components/ui/states': {
      EmptyState: ({ title }) => React.createElement('div', null, title),
      ErrorState: ({ message }) => React.createElement('div', { role: 'alert' }, message),
      InlineError: ({ error, fallback }) => error ? React.createElement('div', { role: 'alert' }, error.message ?? fallback) : null,
      LoadingState: () => React.createElement('div', { role: 'status' }, 'loading'),
      SessionRequired: () => React.createElement('div', null, 'session required'),
    },
    '@/components/evaluation/hash-value': { InlineConfirm: ({ title }) => React.createElement('div', null, title) },
  });
  const PermissionWorkbench = load('components/apps/app-workbench.tsx', permissionHarness.mocks).default;
  permissionHarness.session.permissions = [];
  viewerTree = permissionHarness.render(PermissionWorkbench, {
    copy: { agentId: 'agent-a', kind: 'general', basePath: '/agents/agent-a/chat' },
    threadId: 'thread-a',
    children: () => null,
  });
  const viewerDeleteButton = elements(viewerTree, (node) => node.type === 'button' && node.props.children === 'appThread.threads.delete')[0];
  assert.equal(viewerDeleteButton.props.disabled, true);
  permissionHarness.session.permissions = ['agent_run'];
  const deleteAuthorizedTree = permissionHarness.render(PermissionWorkbench, {
    copy: { agentId: 'agent-a', kind: 'general', basePath: '/agents/agent-a/chat' },
    threadId: 'thread-a',
    children: () => null,
  });
  const authorizedDeleteButton = elements(deleteAuthorizedTree, (node) => node.type === 'button' && node.props.children === 'appThread.threads.delete')[0];
  assert.equal(authorizedDeleteButton.props.disabled, false);
  console.log('PASS AppWorkbench gates create and delete controls on agent_run permission');

  for (const file of ['feedback/feedback-panel', 'runs/tool-evidence-panel']) {
    const scoped = harness();
    const Panel = load(`components/${file}.tsx`, scoped.mocks).default;
    const first = scoped.render(Panel, { runId: 'run-a', turnId: 'turn-a' });
    scoped.session.sessionId = 2;
    const switched = scoped.render(Panel, { runId: 'run-a', turnId: 'turn-a' });
    assert.notEqual(first.key, switched.key, 'workspace switch must remount local form/evidence');
    const nextRun = scoped.render(Panel, { runId: 'run-b', turnId: 'turn-b' });
    assert.notEqual(switched.key, nextRun.key, 'run switch must remount local state');
    console.log(`PASS ${file} identity boundaries remount on workspace and run switch`);
  }
  let evidenceData = {
    events: [{ sequence: 1, type: 'tool.requested', payload: { tool_identity: 'legacy-tool' } }],
    evidence_refs: [{ snapshot_id: 'snapshot-a', knowledge_base_id: 'kb', document_revision_id: 'revision-a', chunk_id: 'chunk-a' }],
    content_allowed: false,
    truncated: false,
  };
  const evidenceHarness = harness({ '@/hooks/use-workspace-data': {
    useWorkspaceData: () => ({ loaded: true, data: evidenceData }),
  } });
  const Evidence = load('components/runs/tool-evidence-panel.tsx', evidenceHarness.mocks).default;
  const body = evidenceHarness.render(Evidence, { runId: 'run-a' });
  let evidenceTree = evidenceHarness.render(body.type, body.props);
  const eventRow = elements(evidenceTree, (el) => typeof el.type === 'function' && el.type.name === 'ToolEventRow')[0];
  assert.ok(eventRow, 'tool events must render through the compact row');
  const eventMarkup = JSON.stringify(evidenceHarness.render(eventRow.type, eventRow.props));
  assert.ok(eventMarkup.includes('legacy-tool'));
  assert.ok(eventMarkup.includes('runEvidence.events.requested'));
  assert.ok(!eventMarkup.includes('runEvidence.arguments'));
  assert.ok(!eventMarkup.includes('runEvidence.summaryUnavailable'));
  const deniedOpen = elements(evidenceTree, (el) => el.type === 'button' && el.props.children === 'runEvidence.open')[0];
  assert.ok(deniedOpen);
  assert.equal(deniedOpen.props.disabled, true);
  assert.equal(deniedOpen.props.title, 'runEvidence.permission');

  evidenceData = {
    ...evidenceData,
    evidence_refs: [
      ...evidenceData.evidence_refs,
      { snapshot_id: 'snapshot-a', knowledge_base_id: 'kb', document_revision_id: 'revision-b', chunk_id: 'chunk-b' },
    ],
    content_allowed: true,
  };
  evidenceTree = evidenceHarness.render(body.type, body.props);
  const openButtons = elements(evidenceTree, (el) => el.type === 'button' && el.props.children === 'runEvidence.open');
  openButtons[0].props.onClick();
  const selectedA = evidenceHarness.render(body.type, body.props);
  const firstExcerpt = elements(selectedA, (el) => typeof el.type === 'function' && el.type.name === 'EvidenceExcerpt')[0];
  const switchedButtons = elements(selectedA, (el) => el.type === 'button' && el.props.children === 'runEvidence.open');
  switchedButtons[1].props.onClick();
  const selectedB = evidenceHarness.render(body.type, body.props);
  const secondExcerpt = elements(selectedB, (el) => typeof el.type === 'function' && el.type.name === 'EvidenceExcerpt')[0];
  assert.ok(firstExcerpt && secondExcerpt);
  assert.notEqual(firstExcerpt.key, secondExcerpt.key, 'evidence selection must remount fetched excerpt');
  console.log('PASS historical missing-summary omission, content denial and evidence selection identity');

  const lifecycle = { id: 'handoff-a', workspace_id: 'workspace-a', thread_id: 'thread-a', source_artifact_id: 'artifact-a', source_hash: 'abc', status: 'OPEN', version: 1,
    created_by: 'self', assignee_id: null, claimed_by: null, closed_by: null, closure_reason: null, unresolved_items: [], created_at: 'now', updated_at: 'now', claimed_at: null, closed_at: null };
  let handoffData = null, handoffLoaded = true;
  const operations = [];
  const handoffHarness = harness({ '@/hooks/use-workspace-data': {
    useWorkspaceData: (_fn, key) => ({ data: key.startsWith('handoff-assignees:') ? [] : handoffData, loaded: handoffLoaded, loading: false, error: null, reload() {} }),
    useWorkspaceMutation: () => ({ pending: false, error: null, run: fn => fn(handoffHarness.session) }),
  }, '@/lib/api/handoffs': { getArtifactHandoff() {}, listHandoffAssignees() {}, openHandoff: async () => lifecycle,
    changeHandoff: async (_auth, id, action, payload) => { operations.push({ id, action, payload }); return { ...lifecycle, status: 'IN_PROGRESS' }; } },
  });
  const Handoff = load('components/support/handoff-controls.tsx', handoffHarness.mocks).default;
  const wrapper = handoffHarness.render(Handoff, { artifactId: 'artifact-a' });
  const pane = () => handoffHarness.render(wrapper.type, wrapper.props);
  const handoffButton = (key) => elements(pane(), el => el.type === 'button' && el.props.children === key)[0];
  handoffHarness.session.permissions = null;
  assert.equal(handoffButton('handoffLifecycle.start').props.disabled, true);
  handoffLoaded = false;
  assert.equal(handoffButton('handoffLifecycle.start'), undefined, 'failed/unknown reads must not imply unopened');
  handoffLoaded = true; handoffData = lifecycle;
  handoffHarness.session.permissions = ['handoff_handle'];
  await handoffButton('handoffLifecycle.claim').props.onClick();
  assert.deepEqual(operations[0], { id: 'handoff-a', action: 'claim', payload: { expected_version: 1 } });
  handoffData = { ...lifecycle, status: 'ASSIGNED', assignee_id: 'other' };
  assert.equal(handoffButton('handoffLifecycle.claim'), undefined);
  handoffData = { ...lifecycle, status: 'CLOSED', closure_reason: 'inspected', unresolved_items: ['unknown effect'] };
  assert.equal(handoffButton('handoffLifecycle.close'), undefined);
  assert.ok(JSON.stringify(pane()).includes('unknown effect'));
  handoffHarness.session.sessionId += 1;
  const switchedHandoff = handoffHarness.render(Handoff, { artifactId: 'artifact-a' });
  assert.notEqual(wrapper.key, switchedHandoff.key);
  console.log('PASS handoff unknown permission, failed read, assignment, version payload, retained unresolved items and session remount');

  let apiValue = lifecycle;
  const clientApi = load('lib/api/handoffs.ts', { '@/lib/api/client': {
    apiRequest: async () => apiValue, isRecord: v => v !== null && typeof v === 'object' && !Array.isArray(v),
    ApiError: class extends Error {},
  } });
  const auth = { workspaceId: 'workspace-a', accessToken: 'token' };
  assert.equal((await clientApi.getArtifactHandoff(auth, 'artifact-a')).id, 'handoff-a');
  apiValue = { ...lifecycle, workspace_id: 'workspace-b' };
  await assert.rejects(clientApi.getArtifactHandoff(auth, 'artifact-a'));
  apiValue = { ...lifecycle, version: true };
  await assert.rejects(clientApi.getArtifactHandoff(auth, 'artifact-a'));
  apiValue = { ...lifecycle, source_artifact_id: 'other' };
  await assert.rejects(clientApi.getArtifactHandoff(auth, 'artifact-a'));
  console.log('PASS handoff client strict response and workspace/artifact identity');
}
const browserFlag = process.argv.indexOf('--shell-browser');
const authFlag = process.argv.indexOf('--auth-tabs');
const execution = authFlag >= 0
  ? testConcurrentAuthTabs(process.argv[authFlag + 1], process.argv[authFlag + 2])
  : browserFlag >= 0 ? testShellBrowser(process.argv[browserFlag + 1]) : main();
execution.catch((error) => { console.error(error); process.exitCode = 1; });
