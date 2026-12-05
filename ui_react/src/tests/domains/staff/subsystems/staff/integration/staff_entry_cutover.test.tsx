/**
 * File: staff_entry_cutover.test.tsx
 * Description: 驗證 #staff StrictMode 查詢預算、資格分片與無永久假控制項。
 */
import { StrictMode } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../../../../../../App';
import { sessionClient } from '../../../../../../api/auth/session_client';
import { SYSTEM_STATUS_ENDPOINT } from '../../../../../../api/system/system_status_client';
import {
  STAFF_RESPONSE_ONE,
} from '../../../../../fixtures/staff/staff_directory_contract_fixtures';
import {
  STAFF_LIFECYCLE_QUERY_RESPONSE,
} from '../../../../../fixtures/staff/staff_lifecycle_contract_fixtures';
import {
  STAFF_AVAILABILITY_QUERY_RESPONSE,
} from '../../../../../fixtures/staff/staff_availability_contract_fixtures';
import { STAFF_MANUAL_OPTIONS } from './fixtures/staff_manual_options';
import { STAFF_QUALIFICATION_RESPONSE } from '../../../../../fixtures/staff/staff_qualification_contract_fixtures';
import { STAFF_PROFILE } from '../modules/staff-roster-profile/fixtures/staff_profile_contract_fixtures';

const STAFF_ROSTER_ENDPOINT = '/api/v1/staff/roster';
const NOTIFICATION_CATALOG_ENDPOINT = '/api/v1/line/notification-tasks';
const STAFF_LIFECYCLE_ENDPOINT = '/api/v1/staff/11/lifecycle';
const STAFF_QUALIFICATION_ENDPOINT = '/api/v1/staff/11/qualification-master';
const PREFERENCE_MANUAL_ENDPOINT = '/api/v1/staff/case-preference-manual/11';
const AVAILABILITY_ENDPOINT = '/api/v1/scheduling/staff/11/availability-blocks';

const MANUAL_RELATIONS = {
  service_regions: [{ value: '北區', detail: null }], service_periods: [], cooking_skills: [],
  holiday_availability: [], rest_schedule: [], baby_types: [],
};
const PREFERENCE_MANUAL_RESPONSE = {
  success: true,
  message: 'ok',
  data: {
    staff_id: 11, before: MANUAL_RELATIONS, after: MANUAL_RELATIONS,
    snapshot_fingerprint: 'a'.repeat(64), preview_fingerprint: null,
  },
  error: null,
};

const PERFORMANCE_RESPONSE = {
  success: true,
  message: '成功取得系統效能快照',
  data: {
    started_at: '2026-08-20T01:02:03Z',
    request_count: 1,
    average_response_time_ms: 1,
    p50_response_time_upper_bound_ms: 1,
    p95_response_time_upper_bound_ms: 1,
    maximum_response_time_ms: 1,
  },
  error: null,
};

type FetchRecord = {
  path: string;
  method: string;
};

function getUrl(input: string | URL | Request): URL {
  const raw = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
  return new URL(raw, 'http://admin.test');
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function authenticate(): void {
  sessionClient.setSession('staff-entry-cutover-token', {
    id: 7,
    username: 'staff-entry-cutover-admin',
    display_name: 'Staff entry 驗證管理員',
    role: 'system_admin',
    capabilities: ['system.administration'],
    is_root: true,
    access_control_version: 1,
  });
}

function installFetchStub(): FetchRecord[] {
  const requests: FetchRecord[] = [];
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = getUrl(input);
    const method = String(init?.method ?? 'GET').toUpperCase();
    requests.push({ path: url.pathname, method });

    if (url.pathname === SYSTEM_STATUS_ENDPOINT) {
      return jsonResponse(PERFORMANCE_RESPONSE);
    }
    if (url.pathname === NOTIFICATION_CATALOG_ENDPOINT) {
      return jsonResponse({ success: true, message: '成功取得通知事項來源', data: [], error: null });
    }
    if (url.pathname === STAFF_ROSTER_ENDPOINT) {
      return jsonResponse({ ...STAFF_RESPONSE_ONE, data: { ...STAFF_RESPONSE_ONE.data, next_cursor: null, items: STAFF_RESPONSE_ONE.data.items.map(item => ({ ...item, profile: { ...STAFF_PROFILE, staff_id: item.id }, service_profile: { ...STAFF_QUALIFICATION_RESPONSE.data.service_profile, cooking_skills: [] } })) } });
    }
    if (url.pathname === STAFF_LIFECYCLE_ENDPOINT) {
      return jsonResponse({
        ...STAFF_LIFECYCLE_QUERY_RESPONSE,
        data: { ...STAFF_LIFECYCLE_QUERY_RESPONSE.data, staff_id: 11 },
      });
    }
    if (url.pathname === STAFF_QUALIFICATION_ENDPOINT) {
      return jsonResponse(STAFF_QUALIFICATION_RESPONSE);
    }
    if (url.pathname === '/api/v1/staff/case-preference-manual/options') {
      return jsonResponse({ success: true, message: 'ok', data: { options: STAFF_MANUAL_OPTIONS }, error: null });
    }
    if (url.pathname === PREFERENCE_MANUAL_ENDPOINT) {
      return jsonResponse(PREFERENCE_MANUAL_RESPONSE);
    }
    if (url.pathname === AVAILABILITY_ENDPOINT) {
      return jsonResponse({
        ...STAFF_AVAILABILITY_QUERY_RESPONSE,
        data: STAFF_AVAILABILITY_QUERY_RESPONSE.data.map((block) => ({ ...block, staff_id: 11 })),
      });
    }
    return jsonResponse({ detail: 'Unexpected Staff entry request' }, 404);
  });
  return requests;
}

function countPath(requests: readonly FetchRecord[], path: string): number {
  return requests.filter((request) => request.path === path).length;
}

async function renderStaffRoute(): Promise<void> {
  render(<StrictMode><App /></StrictMode>);
  await act(async () => {
    await vi.dynamicImportSettled();
  });
}

function expectOnlyGet(requests: readonly FetchRecord[]): void {
  expect(requests.every((request) => request.method === 'GET')).toBe(true);
}

describe('Staff #staff entry cutover candidate', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    sessionClient.clearSession();
    window.history.replaceState(null, '', '#staff');
  });

  afterEach(() => {
    sessionClient.clearSession();
    window.history.replaceState(null, '', '#');
    vi.restoreAllMocks();
  });

  it('actual StrictMode 初始只發一個 Staff roster GET，未選人員不查詢分片', async () => {
    authenticate();
    const requests = installFetchStub();

    await renderStaffRoute();

    await waitFor(() => expect(screen.getByText('去敏人員甲')).toBeInTheDocument());
    expect(window.location.hash).toBe('#staff');
    expect(requests.filter(({ path }) => path !== SYSTEM_STATUS_ENDPOINT && path !== NOTIFICATION_CATALOG_ENDPOINT))
      .toEqual([{ path: STAFF_ROSTER_ENDPOINT, method: 'GET' }]);
    expectOnlyGet(requests);
  });

  it('搜尋名冊只查清單，點選搜尋結果後才載入資格、任職與可服務資料', async () => {
    authenticate();
    const requests = installFetchStub();

    await renderStaffRoute();
    await waitFor(() => expect(screen.getByText('去敏人員甲')).toBeInTheDocument());
    fireEvent.change(screen.getByLabelText('即時搜尋月嫂'), { target: { value: '去敏人員甲' } });
    await screen.findByText('搜尋結果 1 位服務人員');
    expect(countPath(requests, STAFF_LIFECYCLE_ENDPOINT)).toBe(0);
    expect(countPath(requests, STAFF_QUALIFICATION_ENDPOINT)).toBe(0);
    expect(countPath(requests, AVAILABILITY_ENDPOINT)).toBe(0);
    fireEvent.click(screen.getByRole('row', { name: '開啟 去敏人員甲 的詳情' }));

    await waitFor(() => expect(countPath(requests, STAFF_LIFECYCLE_ENDPOINT)).toBe(1));
    await waitFor(() => expect(countPath(requests, STAFF_QUALIFICATION_ENDPOINT)).toBe(1));
    await waitFor(() => expect(countPath(requests, AVAILABILITY_ENDPOINT)).toBe(1));
    expectOnlyGet(requests);
  });

  it('完整資格主檔在 StrictMode cleanup 後只重發一次目前六項 owner snapshot GET', async () => {
    authenticate();
    const requests = installFetchStub();

    await renderStaffRoute();
    await waitFor(() => expect(screen.getByText('去敏人員甲')).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /查看 去敏人員甲 的詳情/ }));

    await screen.findByRole('combobox', { name: '可承接區域值1' });
    expect(countPath(requests, PREFERENCE_MANUAL_ENDPOINT)).toBe(2);
    expect(countPath(requests, STAFF_LIFECYCLE_ENDPOINT)).toBe(1);
    expect(countPath(requests, AVAILABILITY_ENDPOINT)).toBe(1);
    expectOnlyGet(requests);
  });

  it('Availability 使用預設日期範圍自動執行一個 GET', async () => {
    authenticate();
    const requests = installFetchStub();

    await renderStaffRoute();
    await waitFor(() => expect(screen.getByText('去敏人員甲')).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /查看 去敏人員甲 的詳情/ }));
    await waitFor(() => expect(countPath(requests, AVAILABILITY_ENDPOINT)).toBe(1));
    expectOnlyGet(requests);
  });

  it('tab 與 Drawer 只查合法分片，且不呈現 master／notes／certification／bank 假操作', async () => {
    authenticate();
    const requests = installFetchStub();

    await renderStaffRoute();
    await waitFor(() => expect(screen.getByText('去敏人員甲')).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /查看 去敏人員甲 的詳情/ }));
    expect(document.querySelector('[data-control-id="staff.preferences.cooking-skills"]')).not.toBeInTheDocument();
    expect(document.querySelector('[data-control-id="staff.availability.end-pause"]')).not.toBeInTheDocument();
    expect(document.querySelector('[data-control-id="staff.master.create"]')).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByText(/人事任職狀態與異動辦理/)).toBeInTheDocument());
    expect(countPath(requests, STAFF_LIFECYCLE_ENDPOINT)).toBe(1);
    expect(countPath(requests, STAFF_QUALIFICATION_ENDPOINT)).toBe(1);

    const disabledControlIds = [
      'staff.master.create',
      'staff.master.save',
      'staff.master.edit',
      'staff.master.attachment-upload',
      'staff.master.certificate-approve',
      'staff.master.bank-edit',
    ];
    for (const controlId of disabledControlIds) {
      expect(document.querySelector(`[data-control-id="${controlId}"]`)).not.toBeInTheDocument();
    }
    expect(screen.queryByText(/已成功|儲存成功|上傳成功/)).not.toBeInTheDocument();
    expectOnlyGet(requests);
  });
});
