import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';
import { createServer } from 'vite';

const packageDir = process.env.PLAYWRIGHT_PACKAGE_DIR;
assert(packageDir, 'Install isolated Playwright browser tools first');
const { chromium } = createRequire(resolve(packageDir, 'package.json'))('playwright');
process.env.REACT_ADMIN_ARTIFACT_BUILD = '1';
process.env.VITE_PUBLIC_PATH_PREFIX = '/trial';

const calls = [];
const month = '2026-11';
const caseNumbers = Array.from({ length: 14 }, (_, index) => 'ISO-' + String(index).padStart(2, '0'));
const cases = caseNumbers.map(caseNo => ({
  case_no: caseNo, client_name: '隔離測試客戶', identity_status: '一般市民',
  full_subsidy: false, case_total_ntd: 36000, client_paid_ntd: 24000,
  client_unpaid_ntd: 12000, subsidy_ntd: 12000, staff_names: ['隔離測試月嫂'], plan_version: 0,
}));
const finalCase = caseNumbers.at(-1);
const preflight = {
  target_payment_date: month + '-15', row_count: 0, total_amount_ntd: 0, rows: [],
  preflight: {
    needs_refresh_count: 1, refresh_breakdown: '待補日期',
    blocked_settlement_cases: [], unselected_scheme_cases: cases,
  },
};
const report = {
  start_month: month, end_month: month, category: 'all', as_of: '2026-11-01',
  rows: [], excluded_cases: [], undated_item_count: 0,
  prior_overdue_receivable_count: 0, prior_overdue_receivable_ntd: 0,
  earliest_prior_overdue_month: null,
};
const exportPath = '/finance-reports/accounts-payable/export';
const name = '匯出應付帳款 Excel（會計十欄版）';
const downloadError = '下載應付帳款 Excel 失敗，請確認登入與付款資料後重試。';

const server = await createServer({ server: { host: '127.0.0.1', port: 0 } });
let browser;
try {
  await server.listen();
  const address = server.httpServer?.address();
  assert(address && typeof address !== 'string');
  const origin = 'http://127.0.0.1:' + address.port;
  browser = await chromium.launch(process.env.CHROMIUM_EXECUTABLE ? { executablePath: process.env.CHROMIUM_EXECUTABLE } : {});
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, acceptDownloads: true });
  const downloads = [];
  page.on('download', event => downloads.push(event.suggestedFilename()));
  await page.addInitScript(() => sessionStorage.setItem('union_admin_session_token', 'synthetic-ci-session'));
  await page.route('**/*', route => {
    const request = route.request();
    const { origin: host, pathname } = new URL(request.url());
    if (host !== origin) return route.abort();
    if (!pathname.startsWith('/trial/api/v1/')) return route.continue();
    const path = pathname.slice('/trial/api/v1'.length);
    calls.push({ method: request.method(), path });
    const ok = data => route.fulfill({ json: { success: true, message: 'synthetic', data } });
    if (path === '/admin/setup') return route.fulfill({ json: { required: false } });
    if (path === '/finance-reports/accounts-payable') return ok(preflight);
    if (path === '/finance-import/accounting/monthly') return ok(report);
    if (path === '/finance-import/cases/' + finalCase + '/accounting/subsidy-plan') {
      return ok({ case_no: finalCase, version: 0, events: [] });
    }
    if (path === exportPath) return route.fulfill({
      status: 400, json: { detail: { error: { code: 'synthetic_preflight_blocked', message: '測試阻擋' } } },
    });
    return ok({});
  });

  await page.goto(origin + '/trial/#finance?tab=monthly');
  const trigger = page.getByRole('button', { name });
  await trigger.click();
  const dialog = page.getByRole('dialog', { name });
  await dialog.getByRole('button', { name: finalCase }).waitFor({ state: 'attached' });
  const insideViewport = node => {
    const rect = node.getBoundingClientRect();
    return rect.top >= 0 && rect.bottom <= innerHeight;
  };
  const assertCentered = async phase => {
    const offset = await dialog.evaluate(node => {
      const rect = node.getBoundingClientRect();
      return {
        x: rect.left + rect.width / 2 - innerWidth / 2,
        y: rect.top + rect.height / 2 - innerHeight / 2,
      };
    });
    assert(Math.abs(offset.x) <= 2 && Math.abs(offset.y) <= 2,
      'PAYABLE_DIALOG_NOT_CENTERED (' + phase + '): ' + JSON.stringify(offset));
    return offset;
  };
  const heading = dialog.getByRole('heading', { name });
  const cancel = dialog.getByRole('button', { name: '取消', exact: true });
  const confirm = dialog.getByRole('button', { name: '確認匯出 Excel', exact: true });
  for (const control of [heading, cancel, confirm]) {
    assert(await control.evaluate(insideViewport), 'PAYABLE_DIALOG_CLIPPED: ' + await control.textContent());
  }
  const centerBefore = await assertCentered('initial');
  const scroll = dialog.getByRole('region', { name: '出款月份及預檢結果' });
  const measurements = node => ({ client: node.clientHeight, scroll: node.scrollHeight, top: node.scrollTop });
  const before = await scroll.evaluate(measurements);
  assert(before.scroll > before.client && before.client > 100);
  await dialog.getByRole('button', { name: '補選補助方案' }).last().click();
  await dialog.getByRole('combobox', { name: '選擇補助方案' }).waitFor();
  const after = await scroll.evaluate(measurements);
  assert(after.scroll > before.scroll && after.top > 0);
  for (const control of [heading, cancel, confirm]) assert(await control.evaluate(insideViewport), 'PAYABLE_DIALOG_CLIPPED_AFTER_EXPAND');

  const centerAfter = await assertCentered('expanded');
  const focused = node => node === document.activeElement;
  await cancel.focus();
  await page.keyboard.press('Tab');
  assert(await confirm.evaluate(focused), 'confirm not reachable by Tab');
  await page.keyboard.press('Shift+Tab');
  assert(await cancel.evaluate(focused), 'cancel not reachable by Shift+Tab');
  await page.keyboard.press('Enter');
  await dialog.waitFor({ state: 'detached' });
  assert(await trigger.evaluate(focused), 'focus did not return to export button');
  assert(!calls.some(call => call.path === exportPath), 'cancel requested an export');
  assert.deepEqual(downloads, []);

  await trigger.click();
  await confirm.click();
  await dialog.getByRole('alert').filter({ hasText: downloadError }).waitFor();
  assert.equal(calls.filter(call => call.path === exportPath).length, 1);
  assert.deepEqual(downloads, []);
  assert(calls.every(call => call.method === 'GET'));
  console.log(JSON.stringify({ check: 'FLS-H01', viewport: '1440x900', before, after, centerBefore, centerAfter, cancelledWithoutDownload: true, blockedExportWithoutDownload: true }));
} finally {
  await browser?.close();
  await server.close();
}
