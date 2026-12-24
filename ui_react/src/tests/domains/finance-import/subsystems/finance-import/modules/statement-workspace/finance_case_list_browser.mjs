import assert from 'node:assert/strict';
import { mkdtemp, readFile, writeFile, rm, mkdir } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { resolve, relative } from 'node:path';
import { pathToFileURL } from 'node:url';

const root = resolve(process.env.FINANCE_UI_ROOT ?? process.cwd());
const evidence = process.env.FINANCE_EVIDENCE_DIR;
assert(evidence, 'FINANCE_EVIDENCE_DIR is required');
assert.equal(process.env.REACT_ADMIN_ARTIFACT_BUILD, '1', 'Do not discover local .env files');
const require = createRequire(resolve(root, 'package.json'));
const { z } = await import(pathToFileURL(require.resolve('zod')).href);
assert(process.env.PLAYWRIGHT_PACKAGE_DIR, 'Install isolated CI browser tools first');
const browserRequire = createRequire(resolve(process.env.PLAYWRIGHT_PACKAGE_DIR, 'package.json'));
const { chromium } = browserRequire('playwright');
const { build, preview, loadConfigFromFile, mergeConfig } = await import(pathToFileURL(require.resolve('vite')).href);
const rowSchema = z.object({ caseNo: z.string(), amount: z.string().nullable(), status: z.array(z.string().nullable()), actions: z.array(z.string().nullable()) });
const wireFixtureSchema = z.object({
  digest: z.string(),
  fixtures: z.array(z.object({
    size: z.number().int(), orders: z.array(z.object({ case_no: z.string(), client_name: z.string() }).passthrough()),
    timelines: z.array(z.object({ case_no: z.string() }).passthrough()),
    accounting: z.array(z.tuple([z.string(), z.record(z.string(), z.unknown())])),
    notices: z.array(z.tuple([z.string(), z.array(z.unknown())])),
    expectedRows: z.array(rowSchema), expectedRefreshRows: z.array(rowSchema),
  })),
});
const data = wireFixtureSchema.parse(JSON.parse(await readFile(resolve(evidence, 'browser-fixtures.json'), 'utf8')));
const measurements = [];
const checks = [];
const tmp = await mkdtemp(resolve(root, '.finance-browser-'));
const prefix = `browser-${process.env.FINANCE_SIDE ?? 'unknown'}-${process.env.FINANCE_REPETITION ?? '0'}`;
let server;
let browser;
let completed = false;
const staleOnly = process.env.FINANCE_BROWSER_MODE === 'stale';
const reminderPath = '/api/v1/line/payment-overdue-reminders/cases/';
const listPath = '/api/v1/finance-import/accounting/case-list';
const usesList = process.env.FINANCE_SIDE === 'candidate';
const batchPath = `${reminderPath}batch`;
const usesBatch = process.env.FINANCE_SIDE === 'candidate';
const batchRequest = z.object({ case_nos: z.array(z.string()).min(1).max(100) });
const noticeDeniedPath = `${reminderPath}SYN-0004`;
const accountingDeniedPath = '/api/v1/finance-import/cases/SYN-0002/accounting';
const staleOracle = { status: 'not_run', failure: null, observations: [] };

function listReply(url, orders, timelines, accounting, denied) {
  const query = url.searchParams.get('query_text') ?? '';
  const stage = url.searchParams.get('stage');
  const timing = url.searchParams.get('timing');
  const cursor = url.searchParams.get('after_case_no');
  const limit = Number(url.searchParams.get('page_size'));
  const ongoing = url.searchParams.get('sub_tab') === 'ongoing';
  const byId = new Map(timelines.map(row => [row.case_no, Number(row.current_core_stage_ordinal ?? 0)]));
  const matching = [];
  let unresolved = 0;
  let unknown = 0;
  for (const order of orders) {
    if (query && ![order.case_no, order.client_name, order.staff_name ?? ''].some(value => value.includes(query))) continue;
    const ordinal = byId.get(order.case_no);
    if (ordinal === undefined) unknown++;
    const eligible = (ordinal ?? 0) >= 8;
    const failed = eligible && denied.has(`/api/v1/finance-import/cases/${order.case_no}/accounting`);
    const source = eligible && !failed ? accounting.get(order.case_no) : undefined;
    if (failed) unresolved++;
    if (ongoing && (!eligible || source?.ongoing_completed)) continue;
    const progress = source?.collection_progress;
    if (stage && stage !== progress?.stage) continue;
    const future = Boolean(progress?.sources_complete && progress.due_date && progress.due_date > '2026-11-28' && progress.stage !== 'scheme');
    if (timing === 'future' && (!future || source?.ongoing_completed)) continue;
    if (timing === 'action' && (future || source?.ongoing_completed)) continue;
    matching.push({ order, accounting_read_failed: failed, accounting: source ? {
      case_total_ntd: source.case_total_ntd ?? null, collection_progress: progress, ongoing_completed: source.ongoing_completed,
    } : null });
  }
  const above = matching.filter(item => !cursor || item.order.case_no > cursor);
  const items = above.slice(0, limit);
  return { items, total_count: matching.length, unknown_timeline_count: unknown, unresolved_accounting_count: unresolved,
    next_cursor: above.length > limit ? items.at(-1)?.order.case_no ?? null : null };
}
function syntheticReply(url, fixture, accounting, notices, denied) {
  if (url.pathname === listPath) return listReply(url, fixture.orders, fixture.timelines, accounting, denied);
  const cursor = url.searchParams.get('after_case_no');
  function page(items) {
    const selected = items.filter(item => !cursor || item.case_no > cursor).slice(0, 13);
    const last = selected.at(-1)?.case_no;
    return { items: selected, next_cursor: last && items.some(item => item.case_no > last) ? last : null, etag: data.digest };
  }
  if (url.pathname === '/api/v1/orders/summaries') {
    const query = url.searchParams.get('query_text') ?? '';
    return page(fixture.orders.filter(order => !query || order.case_no.includes(query) || order.client_name.includes(query)));
  }
  if (url.pathname === '/api/orders/core-stage-timelines') {
    const codes = fixture.timelines[0]?.core_stages;
    assert(Array.isArray(codes), 'Synthetic timeline stages missing');
    return { ...page(fixture.timelines), stage_counts: Object.fromEntries(codes.map(stage => [stage.code, 0])), substatus_counts: {}, historical_lifecycle_counts: { unserved: 0, in_service: 0, service_completed: 0, accounting_completed: 0 } };
  }
  const parts = url.pathname.split('/');
  const caseNo = decodeURIComponent(parts.at(-1) === 'accounting' ? parts.at(-2) : parts.at(-1));
  if (url.pathname.endsWith('/accounting')) { assert(accounting.has(caseNo)); return accounting.get(caseNo); }
  if (url.pathname.includes('/payment-overdue-reminders/cases/')) { assert(notices.has(caseNo)); return notices.get(caseNo); }
  throw new Error(`Unexpected synthetic HTTP path ${url.pathname}`);
}

async function scenario(fixture, { denied = new Set(), token = 'synthetic-session' } = {}) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, timezoneId: 'Asia/Taipei' });
  const page = await context.newPage();
  const accounting = new Map(fixture.accounting);
  const notices = new Map(fixture.notices);
  const gates = new Map();
  const errors = [];
  const traces = [];
  let active = 0;
  let maxConcurrent = 0;
  page.on('pageerror', error => errors.push(String(error)));
  await context.route('**/api/**', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const trace = { path: url.pathname + url.search, started: performance.now(), ended: null, outcome: 'pending', status: null };
    traces.push(trace);
    active++;
    maxConcurrent = Math.max(maxConcurrent, active);
    try {
      assert.equal(request.method(), url.pathname === batchPath ? 'POST' : 'GET', 'Unexpected synthetic request method');
      if (url.pathname === batchPath) trace.caseNos = batchRequest.parse(request.postDataJSON()).case_nos;
      await new Promise(done => setTimeout(done, 20));
      const gate = gates.get(url.pathname);
      if (gate) await gate.promise;
      const authorized = request.headers().authorization === 'Bearer synthetic-session';
      const status = authorized ? denied.has(url.pathname) ? 403 : 200 : 401;
      const responseData = status !== 200 ? undefined : url.pathname === batchPath
        ? trace.caseNos.map(case_no => {
          assert(notices.has(case_no));
          return denied.has(`${reminderPath}${case_no}`)
            ? { status: 'error', case_no, error_code: 'reminder_read_failed' }
            : { status: 'success', case_no, notices: notices.get(case_no) };
        })
        : syntheticReply(url, fixture, accounting, notices, denied);
      const payload = status === 200 ? { success: true, message: 'Synthetic only', error: null, data: responseData } : { detail: 'Synthetic denied' };
      trace.status = status;
      await route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(payload) });
      trace.outcome = status === 200 ? 'success' : 'failure';
    } catch (error) {
      trace.outcome = 'failure';
      errors.push(String(error));
      await route.abort().catch(() => undefined);
    } finally { trace.ended = performance.now(); active--; }
  });
  await context.route('**/*', async route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) { errors.push(`External request blocked ${url.origin}`); await route.abort(); return; }
    await route.fallback();
  });
  await page.goto(`${origin}${base}${relative(root, tmp)}/perf.html`);
  await page.waitForFunction(() => typeof window.financeMount === 'function');
  await page.evaluate(value => { window.financeToken = value; }, token);

  async function rows() {
    return page.locator('[data-accounting-case]').evaluateAll(elements => elements.map(row => ({
      caseNo: row.getAttribute('data-accounting-case'), amount: row.querySelector('td.finance-num')?.textContent ?? null,
      status: Array.from(row.querySelector('.finance-ongoing-item')?.children ?? []).map(element => element.textContent),
      actions: Array.from(row.querySelectorAll('.finance-ongoing-actions button')).map(element => element.textContent),
    })));
  }
  async function allPageRows() {
    const requestCount = traces.length;
    const pages = [];
    const cases = new Set();
    const collected = [];
    const previous = page.getByRole('button', { name: '上一頁', exact: true });
    if (await previous.count()) assert(await previous.isDisabled(), 'Traversal starts on the first page');
    while (true) {
      const current = await rows();
      const ids = current.map(row => row.caseNo);
      assert(!pages.some(prior => JSON.stringify(prior) === JSON.stringify(ids)), 'Page traversal must not cycle');
      pages.push(ids);
      for (const row of current) {
        assert(row.caseNo, 'Every visible row has a case number');
        assert(!cases.has(row.caseNo), `Duplicate case across pages ${row.caseNo}`);
        cases.add(row.caseNo);
        collected.push(row);
      }
      assert(collected.length <= fixture.orders.length, 'Traversal cannot exceed the original full dataset');
      const next = page.getByRole('button', { name: '下一頁', exact: true });
      if (!(await next.count()) || await next.isDisabled()) break;
      assert(current.length > 0, 'An enabled next page must advance from nonempty rows');
      await next.click();
      await settled();
      await page.waitForFunction(prior => JSON.stringify(Array.from(document.querySelectorAll('[data-accounting-case]')).map(row => row.getAttribute('data-accounting-case'))) !== JSON.stringify(prior), ids);
    }
    const forwardRequests = traces.slice(requestCount).filter(trace => trace.path.startsWith(listPath)).length;
    for (const ids of pages.slice(0, -1).reverse()) {
      assert(await previous.isEnabled(), 'Previous page must restore each visited page');
      await previous.click();
      await settled();
      await page.waitForFunction(expected => JSON.stringify(Array.from(document.querySelectorAll('[data-accounting-case]')).map(row => row.getAttribute('data-accounting-case'))) === JSON.stringify(expected), ids);
    }
    if (await previous.count()) assert(await previous.isDisabled(), 'Traversal restores the first page');
    if (usesList) {
      assert(forwardRequests <= pages.length - 1, 'Forward traversal requests at most one list page per new page');
      assert.equal(traces.slice(requestCount).filter(trace => trace.path.startsWith(listPath)).length, forwardRequests, 'Backward traversal reuses the fresh cache without new list requests');
    }
    else assert.equal(traces.length, requestCount, 'Local page traversal makes no source requests');
    assert.equal(active, 0);
    return collected;
  }
  async function settled({ drainVisibleError = false } = {}) {
    await page.getByRole('button', { name: '查詢案件', exact: true }).waitFor();
    await page.waitForFunction(() => !document.querySelector('button.finance-btn-primary')?.disabled, undefined, { timeout: 30000 });
    await page.getByText(/已載入 .*更新中/).waitFor({ state: 'hidden', timeout: 30000 });
    // A rejected list request can clear loading before its sibling finishes pagination.
    // Drain only untimed error scenarios; successful measurement timing stays unchanged.
    if (drainVisibleError && await page.getByRole('alert').isVisible()) {
      await page.waitForLoadState('networkidle', { timeout: 30000 });
    }
    // A cache-hit latest query can enable the button while a superseded
    // request's synthetic route handler is still draining; wait for it to
    // terminate, then keep the same zero-active guard.
    const drainDeadline = Date.now() + 30000;
    while (active !== 0 && Date.now() < drainDeadline) {
      await new Promise(done => setTimeout(done, 10));
    }
    assert.equal(active, 0, 'All synthetic HTTP requests must terminate');
    assert.deepEqual(errors, []);
  }
  async function measure(phase, expected) {
    traces.length = 0;
    maxConcurrent = 0;
    await page.evaluate(({ phase, money }) => {
      const start = performance.now();
      window.financeTiming = { firstRowMs: -1, start };
      window.financeObserver = new MutationObserver(() => {
        const row = document.querySelector('[data-accounting-case="SYN-0002"]');
        if (window.financeTiming.firstRowMs < 0 && row?.textContent?.includes(money) && row.textContent.includes('待收')) window.financeTiming.firstRowMs = performance.now() - start;
      });
      window.financeObserver.observe(document.body, { subtree: true, childList: true, characterData: true });
      if (phase === 'initial') window.financeMount();
      else document.querySelector('button.finance-btn-primary').click();
    }, { phase, money: expected[0].amount });
    await settled();
    const timing = await page.evaluate(() => {
      window.financeObserver.disconnect();
      return { firstRowMs: window.financeTiming.firstRowMs, completeMs: performance.now() - window.financeTiming.start };
    });
    assert(timing.firstRowMs >= 0, 'First complete correct row must be observed');
    const initialTrace = structuredClone(traces);
    assert.deepEqual(await allPageRows(), expected);
    const expectedCases = fixture.orders.slice(1).map(order => order.case_no).sort();
    const reminderRequests = initialTrace.filter(trace => trace.path.startsWith(reminderPath));
    if (usesList) {
      const nonReminder = initialTrace.filter(trace => !trace.path.startsWith(reminderPath));
      assert.equal(nonReminder.length, Math.max(1, Math.ceil(expected.length / 20)));
      assert.equal(maxConcurrent, 1);
      assert(nonReminder[0].path.startsWith(listPath));
      assert.equal(reminderRequests.length, 0);
    } else if (usesBatch) {
      assert.equal(reminderRequests.length, Math.ceil(expectedCases.length / 100));
      assert(reminderRequests.every(trace => trace.path === batchPath));
      assert.deepEqual(reminderRequests.flatMap(trace => trace.caseNos).sort(), expectedCases);
    } else {
      assert.deepEqual(reminderRequests.map(trace => trace.path).sort(), expectedCases.map(caseNo => `${reminderPath}${caseNo}`));
    }
    if (!usesList) assert.equal(initialTrace.length - reminderRequests.length, 2 * Math.ceil(fixture.size / 13) + expectedCases.length, 'Consume every synthetic summary/timeline page and eligible accounting response');
    assert(traces.every(trace => trace.outcome === 'success' && trace.ended >= trace.started));
    measurements.push({ scenario: phase, size: fixture.size, ...timing, requests: initialTrace.length, traversalRequests: traces.length - initialTrace.length, success: initialTrace.filter(trace => trace.outcome === 'success').length, failures: initialTrace.filter(trace => trace.outcome === 'failure').length, maxConcurrent, trace: initialTrace });
  }
  return { page, context, rows, settled, measure, accounting, notices, denied, traces, errors, hold: path => {
    let release;
    const promise = new Promise(resolve => { release = resolve; });
    gates.set(path, { promise });
    return () => { gates.delete(path); release(); };
  }, mount: async (options) => { await page.evaluate(() => window.financeMount()); await settled(options); } };
}

async function verifyStaleRefresh(source) {
  const included = new Set(['SYN-0001', 'SYN-0002', 'SYN-0004']);
  const fixture = { ...source, size: included.size,
    orders: source.orders.filter(row => included.has(row.case_no)),
    timelines: source.timelines.filter(row => included.has(row.case_no)),
    accounting: source.accounting.filter(([id]) => included.has(id)),
    notices: source.notices.filter(([id]) => included.has(id)),
    expectedRows: source.expectedRows.filter(row => included.has(row.caseNo)),
    expectedRefreshRows: source.expectedRefreshRows.filter(row => included.has(row.caseNo)),
  };
  const current = await scenario(fixture);
  const releases = [];
  const staleText = '更新中，顯示上次資料';
  async function check(caseNo, stale, phase) {
    const row = current.page.locator(`[data-accounting-case="${caseNo}"]`);
    const visible = await row.getByText(staleText, { exact: true }).isVisible();
    const description = await row.evaluate(element => (element.getAttribute('aria-describedby') ?? '').split(/\s+/).filter(Boolean).map(id => document.getElementById(id)?.textContent ?? '').join(' '));
    const amount = await row.locator('td.finance-num').textContent();
    staleOracle.observations.push({ phase, caseNo, stale, visible, description, amount });
  }
  try {
    await current.mount();
    if (!staleOnly) assert.deepEqual(await current.rows(), fixture.expectedRows);
    else assert.deepEqual((await current.rows()).map(row => [row.caseNo, row.amount]), fixture.expectedRows.map(row => [row.caseNo, row.amount]));
    const fast = 'SYN-0002';
    const slow = 'SYN-0004';
    const oldFast = current.accounting.get(fast);
    const oldSlow = current.accounting.get(slow);
    assert(oldFast && oldSlow);
    current.accounting.set(fast, { ...oldFast, staff_receivable_ntd: 76544, case_total_ntd: 76544 });
    current.accounting.set(slow, { ...oldSlow, staff_receivable_ntd: 65432, case_total_ntd: 65432 });
    if (usesList) releases.push(current.hold(listPath));
    else for (const id of [fast, slow]) {
      releases.push(current.hold(`/api/v1/finance-import/cases/${id}/accounting`));
      if (!usesBatch) releases.push(current.hold(`${reminderPath}${id}`));
    }
    current.traces.length = 0;
    // The progressive list intentionally keeps its controls available while serving
    // stale rows. Wait for the actual held GET, not the old blocking button state.
    const listRefreshRequested = usesList ? current.page.waitForRequest(request =>
      request.method() === 'GET' && new URL(request.url()).pathname === listPath,
    ) : null;
    await current.page.evaluate(() => {
      window.financeSettledFlash = false;
      window.financeSettledObserver = new MutationObserver(() => {
        if (document.querySelector('[data-accounting-case="SYN-0001"]')) window.financeSettledFlash = true;
      });
      window.financeSettledObserver.observe(document.body, { subtree: true, childList: true });
      window.financeRefresh();
    });
    if (listRefreshRequested) {
      await listRefreshRequested;
      assert.equal(await current.page.getByRole('button', { name: '查詢案件', exact: true }).isEnabled(), true, 'A background refresh must not block the query controls');
    } else {
      await current.page.waitForFunction(() => document.querySelector('button.finance-btn-primary')?.disabled);
    }
    await check(fast, true, 'before-fast');
    await check(slow, true, 'before-fast');
    if (usesList) {
      if (staleOracle.observations.some(row => !row.visible || !row.description.includes(staleText))) throw new Error('STALE_ROW_MARK_MISSING');
      for (const row of staleOracle.observations) {
        assert.equal(row.amount, fixture.expectedRows.find(expected => expected.caseNo === row.caseNo)?.amount,
          'Held refresh must preserve the previous amount');
      }
      assert.equal(await current.page.getByRole('button', { name: '發出提醒', exact: true }).count(), 0, 'Stale data must not authorize sending');
      releases[0]();
      await current.settled();
      await check(fast, false, 'complete');
      await check(slow, false, 'complete');
      assert(staleOracle.observations.filter(row => row.phase === 'complete').every(row => !row.visible && !row.description.includes(staleText)));
      assert.equal((await current.rows()).find(row => row.caseNo === fast)?.amount, 'NT$ 76,544');
      assert.equal((await current.rows()).find(row => row.caseNo === slow)?.amount, 'NT$ 65,432');
      assert.equal(await current.page.evaluate(() => {
        window.financeSettledObserver.disconnect();
        return window.financeSettledFlash;
      }), false, 'Settled case must never transiently appear');
      staleOracle.status = 'passed';
      return;
    }
    const perCaseGates = usesBatch ? 1 : 2;
    for (const release of releases.slice(0, perCaseGates)) release();
    await current.page.locator(`[data-accounting-case="${fast}"]`).getByText('NT$ 76,544', { exact: true }).waitFor();
    await check(fast, false, 'after-fast');
    await check(slow, true, 'after-fast');
    await current.page.screenshot({ path: resolve(evidence, `${prefix}-stale-after-fast.png`), fullPage: true });
    assert.equal((await current.rows()).find(row => row.caseNo === slow)?.amount, fixture.expectedRows.find(row => row.caseNo === slow)?.amount);
    if (staleOracle.observations.some(row => row.stale && !row.visible)) throw new Error('STALE_ROW_MARK_MISSING');
    for (const row of staleOracle.observations) {
      assert.equal(row.visible, row.stale, `${row.phase}: only old rows carry a visible mark`);
      assert.equal(row.description.includes(staleText), row.stale, `${row.phase}: old mark is the accessible row description`);
    }
    assert.equal((await current.rows()).some(row => row.caseNo === 'SYN-0001'), false, 'Already settled case must never flash in ongoing refresh');
    for (const release of releases.slice(perCaseGates)) release();
    await current.settled();
    await check(fast, false, 'complete');
    await check(slow, false, 'complete');
    for (const row of staleOracle.observations.filter(row => row.phase === 'complete')) {
      assert.equal(row.visible, false);
      assert.equal(row.description.includes(staleText), false);
    }
    assert.equal((await current.rows()).find(row => row.caseNo === slow)?.amount, 'NT$ 65,432');
    assert.equal(await current.page.getByText(staleText, { exact: true }).count(), 0);
    assert.equal(await current.page.evaluate(() => {
      window.financeSettledObserver.disconnect();
      return window.financeSettledFlash;
    }), false, 'Settled case must never transiently appear');
    staleOracle.status = 'passed';
  } finally {
    for (const release of releases) release();
    await current.context.close();
  }
}

let origin;
let base;
try {
  await writeFile(resolve(tmp, 'perf.html'), '<!doctype html><html><head><meta charset="UTF-8"></head><body><div id="root"></div><script type="module" src="./entry.tsx"></script></body></html>');
  await writeFile(resolve(tmp, 'entry.tsx'), `import React from 'react';
import {createRoot} from 'react-dom/client';
import {FinanceCaseList} from '/src/components/FinanceCaseList';
import {sessionClient} from '/src/api/auth/session_client';
sessionClient.getToken = () => window.financeToken;
const root=createRoot(document.getElementById('root'));
let revision=0;
const render=()=>root.render(<FinanceCaseList revision={revision} onCase={(caseNo, stage)=>{window.financeSelected={caseNo,stage};}}/>);
window.financeMount=render;
window.financeRefresh=()=>{revision++;render();};
`);
  const loaded = await loadConfigFromFile({ command: 'build', mode: 'production' }, resolve(root, 'vite.config.ts'));
  assert(loaded, 'Must inherit production Vite config');
  const config = mergeConfig(loaded.config, { root, configFile: false, envDir: false, build: { outDir: resolve(tmp, 'dist'), emptyOutDir: true, rollupOptions: { input: resolve(tmp, 'perf.html') } }, preview: { host: '127.0.0.1', port: 0, strictPort: false } });
  await build(config);
  server = await preview(config);
  const address = server.httpServer.address();
  assert(address && typeof address !== 'string');
  origin = `http://127.0.0.1:${address.port}`;
  base = typeof config.base === 'string' ? config.base : '/';
  browser = await chromium.launch({ headless: true });
  if (staleOnly) {
    const small = data.fixtures.find(fixture => fixture.size === 16);
    assert(small);
    await verifyStaleRefresh(small);
  } else {
  for (const fixture of data.fixtures) {
    const current = await scenario(fixture);
    try {
      await current.measure('initial', fixture.expectedRows);
      const old = current.accounting.get('SYN-0002');
      assert(old);
      current.accounting.set('SYN-0002', { ...old, staff_receivable_ntd: 76544, case_total_ntd: 76544 });
      await current.measure('manual-refresh', fixture.expectedRefreshRows);
      if (fixture.size === 16) {
        await current.page.getByRole('tab', { name: '所有案件', exact: true }).click();
        await current.settled();
        assert.equal((await current.rows()).length, 16);
        await current.page.getByLabel('目前階段', { exact: true }).selectOption('second');
        await current.settled();
        assert.deepEqual((await current.rows()).map(row => row.caseNo), ['SYN-0002', 'SYN-0006', 'SYN-0010', 'SYN-0014']);
        await current.page.getByLabel('時效篩選', { exact: true }).selectOption('future');
        await current.settled();
        assert.deepEqual((await current.rows()).map(row => row.caseNo), ['SYN-0006']);
        await current.page.getByLabel('目前階段', { exact: true }).selectOption('all');
        await current.page.getByLabel('時效篩選', { exact: true }).selectOption('all');
        await current.settled();
        assert.equal((await current.rows()).length, 16, 'Double reset shows only the latest all/all filter');
        await current.page.getByPlaceholder(usesList ? '案件編號、客戶、月嫂姓名或工會編號' : '案件編號、客戶或月嫂').fill('SYN-0004');
        await current.page.getByRole('button', { name: '查詢案件', exact: true }).click();
        await current.settled();
        assert.deepEqual((await current.rows()).map(row => row.caseNo), ['SYN-0004']);
        if (usesList) {
          assert.equal(await current.page.getByRole('button', { name: '發出提醒', exact: true }).count(), 0);
          await current.page.getByRole('button', { name: '查看案件', exact: true }).click();
          assert.equal((await current.page.evaluate(() => window.financeSelected))?.caseNo, 'SYN-0004');
        } else {
          await current.page.getByRole('button', { name: '發出提醒', exact: true }).click();
          assert.deepEqual(await current.page.evaluate(() => window.financeSelected), { caseNo: 'SYN-0004', stage: 'deposit' });
        }
        checks.push('all/stage/timing/exact-search/amounts/reminder-action');
      }
    } finally { await current.context.close(); }
  }
  const small = data.fixtures.find(fixture => fixture.size === 16);
  assert(small);
  if (usesBatch) {
    const totals = await scenario(small, { denied: new Set([accountingDeniedPath]) });
    try {
      const values = new Map([
        ['SYN-0003', 12000], ['SYN-0004', 0], ['SYN-0005', '9007199254740993'], ['SYN-0006', null],
      ]);
      for (const [caseNo, caseTotal] of values) {
        const old = totals.accounting.get(caseNo);
        assert(old);
        totals.accounting.set(caseNo, { ...old, staff_receivable_ntd: 9000, case_total_ntd: caseTotal });
      }
      const missing = totals.accounting.get('SYN-0007');
      assert(missing);
      const withoutTotal = { ...missing };
      delete withoutTotal.case_total_ntd;
      totals.accounting.set('SYN-0007', withoutTotal);
      await totals.mount();
      const rows = await totals.rows();
      const fallbackAmount = usesList ? '—' : '待確認';
      for (const [caseNo, amount] of [
        ['SYN-0002', fallbackAmount], ['SYN-0003', 'NT$ 12,000'], ['SYN-0004', 'NT$ 0'],
        ['SYN-0005', 'NT$ 9,007,199,254,740,993'], ['SYN-0006', fallbackAmount], ['SYN-0007', fallbackAmount],
      ]) {
        assert.equal(rows.find(row => row.caseNo === caseNo)?.amount, amount, `Canonical case total for ${caseNo}`);
      }
      checks.push('canonical-case-total/true-zero/exact-large/null/missing/failed-read');
    } finally { await totals.context.close(); }
  }
  for (const mode of ['individual-denied', 'list-denied', 'no-token', 'refresh-accounting-denied', 'refresh-notice-denied']) {
    const denied = new Set(mode === 'individual-denied' ? [accountingDeniedPath, noticeDeniedPath] : mode === 'list-denied' ? [usesList ? listPath : '/api/v1/orders/summaries'] : []);
    const current = await scenario(small, { denied });
    try {
      await current.mount({ drainVisibleError: true });
      if (mode.startsWith('refresh-')) {
        assert.deepEqual(await current.rows(), small.expectedRows);
        current.denied.add(mode === 'refresh-accounting-denied' ? accountingDeniedPath : noticeDeniedPath);
        await current.page.evaluate(() => window.financeRefresh());
        await current.settled();
      }
      if (mode === 'no-token') {
        await current.page.evaluate(() => { window.financeToken = null; window.financeRefresh(); });
        await current.page.getByRole('alert').waitFor();
        await current.settled({ drainVisibleError: true });
      }
      if (mode === 'individual-denied') {
        const rows = await current.rows();
        const accounting = rows.find(row => row.caseNo === 'SYN-0002');
        const notice = rows.find(row => row.caseNo === 'SYN-0004');
        assert(accounting?.status.includes(usesList ? '帳務待查核（點擊開啟）' : '帳務來源待確認'));
        if (usesList) assert.deepEqual(notice?.status, small.expectedRows.find(row => row.caseNo === 'SYN-0004')?.status);
        else assert(notice?.status.includes('通知紀錄待確認'));
        assert(!accounting.actions.includes('發出提醒'));
        assert(!notice.actions.includes('發出提醒'));
        assert.deepEqual(current.traces.filter(trace => trace.outcome === 'failure').map(trace => trace.path).sort(),
          [...(usesList ? [] : [accountingDeniedPath]), ...(usesBatch ? [] : [noticeDeniedPath])].sort());
      } else if (mode.startsWith('refresh-')) {
        const accountingDenied = mode === 'refresh-accounting-denied';
        const caseNo = accountingDenied ? 'SYN-0002' : 'SYN-0004';
        const row = (await current.rows()).find(row => row.caseNo === caseNo);
        assert(row);
        if (usesList && !accountingDenied) assert.deepEqual(row.status, small.expectedRows.find(expected => expected.caseNo === caseNo)?.status);
        else assert(row.status.includes(accountingDenied ? (usesList ? '帳務待查核（點擊開啟）' : '帳務來源待確認') : '通知紀錄待確認'));
        assert(!row.actions.includes('發出提醒'));
        assert(!row.status.includes('尚無成功通知紀錄'));
        if (accountingDenied) assert.notEqual(row.amount, small.expectedRows.find(row => row.caseNo === caseNo)?.amount);
        assert.deepEqual(current.traces.filter(trace => trace.outcome === 'failure').map(trace => trace.path),
          accountingDenied && !usesList ? [accountingDeniedPath] : usesBatch ? [] : [noticeDeniedPath]);
      } else {
        assert.equal(await current.page.getByRole('alert').count(), 1);
        assert.equal((await current.rows()).length, 0);
      }
      checks.push(mode);
    } finally { await current.context.close(); }
  }
  const capture = await scenario(small);
  try {
    await capture.context.tracing.start({ screenshots: true, snapshots: true, sources: true });
    await capture.mount();
    assert.deepEqual(await capture.rows(), small.expectedRows);
    await capture.page.screenshot({ path: resolve(evidence, `${prefix}.png`), fullPage: true });
    await capture.context.tracing.stop({ path: resolve(evidence, `${prefix}-untimed-trace.zip`) });
  } finally { await capture.context.close(); }
  }
  completed = true;
} catch (error) {
  if (staleOnly) { staleOracle.status = 'failed'; staleOracle.failure = error instanceof Error ? error.message : String(error); }
  throw error;
} finally {
  try {
    await mkdir(evidence, { recursive: true });
    await writeFile(resolve(evidence, `${prefix}.json`), JSON.stringify({ surface: 'Real Chromium, production FinanceCaseList and typed HTTP clients; synthetic intercepted HTTP only. Real API/DB and formal end-to-end not_run.', sha: process.env.FINANCE_CHECKOUT_SHA, browser: browser?.version(), node: process.version, completed, timedTracing: false, mode: staleOnly ? 'stale' : 'performance', staleOracle, measurements, checks }, null, 2));
  } finally {
    try { await browser?.close(); }
    finally {
      try { if (server) await new Promise((done, reject) => server.httpServer.close(error => error ? reject(error) : done())); }
      finally { await rm(tmp, { recursive: true, force: true }); }
    }
  }
}
