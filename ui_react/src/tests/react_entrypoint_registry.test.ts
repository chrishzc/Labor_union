/**
 * File: react_entrypoint_registry.test.ts
 * Description: 驗證 canonical React 導航、資料中心相容 deep link、LINE 原始功能保留與 typed mutation 邊界。
 */
import React from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { HASH_ALIASES } from '../App';
import { NAV_ITEMS } from '../components/MasterLayout';
import { LineManagementPage } from '../pages/LineManagementPage';
import { LineFaqStudioPage } from '../pages/line_management/LineFaqStudioPage';
import { LiffCardStudio } from '../pages/line_management/LiffCardStudio';

const EXPECTED_HASHES = [
  'order-workbench-v2', 'scheduling', 'staff', 'clients', 'data-import', 'reports',
  'line-management', 'line-notifications', 'line-interface', 'line-faq',
  'finance', 'payment-reminder-settings', 'accounting-parameters', 'account-management', 'contract-templates', 'database-backup',
] as const;

// Explicit test oracle: presentation names map to canonical LIFF assets.
const LIFF_ASSETS = [
  ['gateway.html', '服務申請入口'], ['register.html', '需求調查'],
  ['非市民服務申請', '非市民服務申請'],
  ['bind.html', '連結客戶資料'],
  ['staff_gateway.html', '月嫂服務入口'], ['staff_application.html', '新月嫂申請'],
  ['deposit_payment.html', '訂金繳費'], ['staff_web_profile.html', '月嫂個人網頁'],
  ['staff_order_search.html', '我的案件'],
  ['staff_schedule.html', '我的排班'],
  ['staff_profile_update.html', '更新個人資料'],
  ['staff_payout.html', '薪資與付款紀錄'],
  ['identity.html', '身分認證'], ['mobile_admin.html · 待辦工作台', '待辦工作台'],
  ['mobile_admin.html · 狀態追蹤', '訂單進度'],
  ['mobile_admin.html · 營運摘要', '營運摘要'],
] as const;
function liffAsset(file: string) {
  const title = LIFF_ASSETS.find(([key]) => key === file)?.[1];
  const buttons = Array.from(document.querySelectorAll<HTMLButtonElement>('button.liff-asset-card'))
    .filter(button => button.querySelector('strong')?.textContent === title);
  expect(buttons).toHaveLength(1);
  return buttons[0];
}
function visibleLiffNames() {
  return Array.from(document.querySelectorAll<HTMLButtonElement>('button.liff-asset-card')).map(button => {
    const match = LIFF_ASSETS.find(([, title]) => title === button.querySelector('strong')?.textContent);
    expect(match).toBeDefined();
    return match![0].split(' · ')[0];
  }).sort();
}

describe('React entrypoint registry', () => {
  beforeEach(() => {
    window.history.replaceState(null, '', window.location.pathname);
  });
  it('canonical 側欄只保留資料中心，且沒有重複 identity', () => {
    const pages = NAV_ITEMS.map((item) => item.id);
    expect(new Set(pages).size).toBe(pages.length);
    expect(new Set(pages)).toEqual(new Set(EXPECTED_HASHES));
    // 06_Anomalies_Domain §8: the 2026-10-16 decision retires this presentation entry.
    expect(pages).not.toContain('anomalies');
  });

  it('客戶名冊只保留單一側欄入口，舊清單與 Data Browser hash 皆導向整合頁', () => {
    expect(HASH_ALIASES).toMatchObject({ databrowser: 'clients', 'data-browser': 'clients', 'client-roster': 'clients' });
    expect(NAV_ITEMS.map((item) => String(item.id))).not.toContain('client-roster');
    expect(NAV_ITEMS.find((item) => item.id === 'clients')?.label).toBe('客戶名冊');
    expect(NAV_ITEMS.find((item) => item.id === 'data-import')?.label).toBe('資料中心');
  });

  it('新版 LINE 工作頁 hash 各自導向 canonical page', () => {
    expect(NAV_ITEMS.some(item => String(item.id) === 'line-security')).toBe(false);
    expect(HASH_ALIASES).not.toHaveProperty('line-security');
    expect(HASH_ALIASES).toMatchObject({
      'line-ai': 'line-faq',
      'line-ai-events': 'line-faq',
      'line-studio': 'line-interface',
      'line-liff-studio': 'line-interface',
    });
  });

  it('AI 工作頁保留回答測試，LINE 介面設定承載引導動作及深連結', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      const data = url.includes('/api/v1/line/ai-events/catalog')
        ? { revision: 7, entries: [{ alias: '測試正式引導問句', route_key: 'admin_binding', tier: 'admin', public_route: null, source_identity: 'test-catalog:7', revision: 7 }] }
        : url.includes('/api/v1/line/identity/runtime-config') ? { liff_id: 'test-liff-id' } : { items: [], next_cursor: null };
      return new Response(JSON.stringify({ data }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    const studio = render(React.createElement(LineFaqStudioPage));
    expect(screen.getByRole('button', { name: '常見問答題庫' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'LINE 聊天室版面' })).toBeEnabled();
    for (const name of ['回答測試', '回饋分析', '模型設定', '引導動作']) {
      expect(screen.queryByRole('button', { name })).not.toBeInTheDocument();
    }
    studio.unmount();

    window.history.replaceState(null, '', '#line-interface?tab=guidance');
    render(React.createElement(LineManagementPage, { scope: 'interface' }));
    expect(screen.getByRole('button', { name: '引導動作' })).toHaveAttribute('aria-current', 'page');
    expect(screen.getByRole('searchbox', { name: '搜尋引導動作' })).toBeEnabled();
    expect(screen.getByRole('button', { name: '預覽引導動作' })).toBeDisabled();
    expect(await screen.findByRole('button', { name: '測試正式引導問句' })).toBeInTheDocument();
    expect(fetchSpy).toHaveBeenCalledWith(expect.stringContaining('/api/v1/line/ai-events/catalog'), expect.objectContaining({ credentials: 'include' }));
    expect(screen.queryByText(/INITIAL_RULES|本機示範資料/)).not.toBeInTheDocument();
    expect(screen.getByLabelText('客服測試問句')).toHaveValue('');

    window.history.replaceState(null, '', window.location.pathname);
    fetchSpy.mockRestore();
  });



  it('LIFF 視覺頁保留 16 個正式表單，且只產生 canonical 測試連結', async () => {
    const runtimeConfigClient = {
      get: vi.fn(async () => ({
        liff_id: 'test-liff-id',
        public_base_url: 'https://line-test.example.dev',
      })),
    };
    render(React.createElement(LiffCardStudio, { runtimeConfigClient }));
    expect(screen.getByRole('heading', { name: 'LINE 表單' })).toBeInTheDocument();
    expect(NAV_ITEMS.find(item => item.id === 'line-interface')?.label).toBe('LINE 介面設定');
    expect(screen.queryByRole('button', { name: /訊息卡片/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/原始 8 個 LIFF 與 4 個 Flex 功能均保留/)).not.toBeInTheDocument();
    expect(visibleLiffNames()).toEqual([
        'gateway.html',
        'register.html',
        '非市民服務申請',
        'bind.html',
        'staff_gateway.html',
        'staff_application.html',
        'deposit_payment.html',
        'staff_web_profile.html',
        'staff_order_search.html',
        'staff_schedule.html',
        'staff_profile_update.html',
        'staff_payout.html',
        'identity.html',
        'mobile_admin.html',
        'mobile_admin.html',
        'mobile_admin.html',
      ].sort());
    expect(screen.queryByText(/15 分鐘.*Token/)).not.toBeInTheDocument();
    expect(screen.queryByText(/demo-token/)).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('link', { name: '在預覽中開啟正式 LIFF 入口' })).toBeInTheDocument());
    expect(screen.getByTitle('服務申請導流互動預覽')).toHaveAttribute(
      'src',
      '/api/v1/line/identity/studio-preview/gateway?studio_preview=1',
    );
    expect(screen.queryByText('開始身分驗證與服務分流')).not.toBeInTheDocument();
    expect(screen.queryByText(/重新渲染 \d+ 次/)).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: '實機驗收入口' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /複製正式測試連結|重新整理預覽/ })).not.toBeInTheDocument();
    expect(screen.getAllByRole('link', { name: /正式 LIFF 入口/ })).toHaveLength(1);
    expect(screen.getByRole('link', { name: '在預覽中開啟正式 LIFF 入口' })).toHaveAttribute(
      'href',
      'https://line-test.example.dev/line-gateway',
    );

    fireEvent.click(liffAsset('register.html'));
    expect(screen.getByText('需求調查表單')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '送出完整服務登記表單' })).toBeDisabled();
    expect(screen.getByRole('link', { name: '在預覽中開啟正式 LIFF 入口' })).toHaveAttribute(
      'href',
      'https://line-test.example.dev/line-registration',
    );

    fireEvent.click(liffAsset('bind.html'));
    expect(screen.getByText('服務綁定與訂單查詢')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '確認綁定' })).toBeDisabled();
    expect(screen.queryByText('服務確認與導流')).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: '在預覽中開啟正式 LIFF 入口' })).toHaveAttribute(
      'href',
      'https://line-test.example.dev/line-bind',
    );

    expect(screen.queryByRole('button', { name: /候選月嫂案件回覆|媒合條件協調/ })).not.toBeInTheDocument();

    fireEvent.click(liffAsset('staff_profile_update.html'));
    const staffProfilePreview = within(screen.getByRole('region', { name: '所選項目預覽' }));
    expect(staffProfilePreview.getByRole('heading', { name: '我的資料' })).toBeInTheDocument();
    expect(staffProfilePreview.getByRole('group', { name: '聯絡方式' })).toBeInTheDocument();
    expect(staffProfilePreview.getByRole('group', { name: '聯絡地址' })).toBeInTheDocument();
    expect(staffProfilePreview.getByRole('group', { name: '緊急聯絡' })).toBeInTheDocument();
    expect(staffProfilePreview.getByRole('group', { name: '更換收款帳戶' })).toBeInTheDocument();
    expect(staffProfilePreview.getByRole('group', { name: '接案偏好' })).toBeInTheDocument();
    expect(staffProfilePreview.getByRole('button', { name: '送出整張申請' })).toBeDisabled();
    expect(staffProfilePreview.getByRole('link', { name: '在預覽中開啟正式 LIFF 入口' })).toHaveAttribute(
      'href',
      'https://line-test.example.dev/line-staff-profile-update',
    );

    fireEvent.click(liffAsset('mobile_admin.html · 待辦工作台'));
    expect(screen.getByText(/列出身分審核與案件待辦，可由工會決定是否發送提醒/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: '在預覽中開啟安全展示頁' })).toHaveAttribute(
      'href',
      'https://line-test.example.dev/line-mobile-admin?target=staff_review&studio_preview=1',
    );

    fireEvent.click(liffAsset('mobile_admin.html · 狀態追蹤'));
    expect(screen.getByText(/查詢未完成訂單的目前階段/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: '在預覽中開啟安全展示頁' })).toHaveAttribute(
      'href',
      'https://line-test.example.dev/line-mobile-admin?target=order_tracking&studio_preview=1',
    );

    fireEvent.click(liffAsset('mobile_admin.html · 營運摘要'));
    expect(screen.getByText(/依台北時區顯示本週營運統計/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: '在預覽中開啟安全展示頁' })).toHaveAttribute(
      'href',
      'https://line-test.example.dev/line-mobile-admin?target=dashboard&studio_preview=1',
    );
  });

  it('LIFF 目錄依正式四種 audience 分類，工會人員不會看到訪客 gateway', async () => {
    const runtimeConfigClient = {
      get: vi.fn(async () => ({
        liff_id: 'test-liff-id',
        public_base_url: 'https://line-test.example.dev',
      })),
    };
    render(React.createElement(LiffCardStudio, { runtimeConfigClient }));
    const roleFilter = screen.getByRole('combobox', { name: '依適用角色篩選表單' });

    fireEvent.change(roleFilter, { target: { value: 'union_staff' } });
    await waitFor(() => expect(visibleLiffNames()).toEqual([
      'identity.html',
      'mobile_admin.html',
      'mobile_admin.html',
      'mobile_admin.html',
    ].sort()));
    expect(screen.queryByRole('button', { name: /服務申請入口/ })).not.toBeInTheDocument();

    fireEvent.change(roleFilter, { target: { value: 'visitor' } });
    await waitFor(() => expect(visibleLiffNames()).toEqual([
      'gateway.html', 'register.html', 'bind.html', 'identity.html', '非市民服務申請', 'staff_gateway.html', 'staff_application.html',
    ].sort()));

    fireEvent.change(roleFilter, { target: { value: 'customer' } });
    await waitFor(() => expect(visibleLiffNames()).toEqual([
      'identity.html', '非市民服務申請', 'deposit_payment.html', 'staff_web_profile.html',
    ].sort()));

    fireEvent.change(roleFilter, { target: { value: 'staff' } });
    await waitFor(() => expect(visibleLiffNames()).toEqual([
      'staff_order_search.html', 'staff_schedule.html', 'staff_profile_update.html', 'staff_payout.html', 'identity.html', 'staff_gateway.html',
    ].sort()));
  });

  it('新版 LIFF 卡片提供獨立入口或有上下文的操作指引', async () => {
    const runtimeConfigClient = { get: vi.fn(async () => ({
      liff_id: 'test-liff-id', public_base_url: 'https://line-test.example.dev',
    })) };
    render(React.createElement(LiffCardStudio, { runtimeConfigClient }));

    for (const [asset, path, preview] of [
      ['staff_gateway.html', '/line-staff-gateway', /^連結既有月嫂身分$/],
      ['staff_application.html', '/line-staff-application', /基本身分與聯絡資料/],
    ] as const) {
      fireEvent.click(liffAsset(asset));
      expect(screen.getByText(preview)).toBeInTheDocument();
      await waitFor(() => expect(screen.getByRole('link', { name: '在預覽中開啟正式 LIFF 入口' }))
        .toHaveAttribute('href', 'https://line-test.example.dev' + path));
    }

    for (const [asset, note, preview] of [
      ['deposit_payment.html', /繳費提醒.*case_no/, /銀行代碼｜虛擬帳號/],
      ['staff_web_profile.html', /推薦訊息.*授權參數/, /月嫂簡介與服務經歷/],
    ] as const) {
      fireEvent.click(liffAsset(asset));
      expect(screen.getByText(note)).toBeInTheDocument();
      expect(screen.getByText(preview)).toBeInTheDocument();
      expect(screen.queryByRole('link', { name: '在預覽中開啟正式 LIFF 入口' })).not.toBeInTheDocument();
    }
  });

  it('LIFF 視覺頁使用後端核定的公開測試網址', async () => {
    const runtimeConfigClient = {
      get: vi.fn(async () => ({
        liff_id: 'test-liff-id',
        public_base_url: 'https://line-test.example.dev',
      })),
    };
    render(React.createElement(LiffCardStudio, { runtimeConfigClient }));
    await waitFor(() => expect(screen.getByRole('link', { name: '在預覽中開啟正式 LIFF 入口' })).toHaveAttribute(
      'href',
      'https://line-test.example.dev/line-gateway',
    ));
  });

  it('LIFF runtime config 失敗時顯示 closed 指引且不產生替代連結或洩漏內部錯誤', async () => {
    const runtimeConfigClient = {
      get: vi.fn(async () => { throw new Error('synthetic raw runtime detail: SQL config failure'); }),
    };
    render(React.createElement(LiffCardStudio, { runtimeConfigClient }));

    expect(await screen.findByText('目前無法取得服務入口，請稍後再試。')).toBeInTheDocument();
    expect(screen.queryByText(/synthetic raw runtime detail|SQL config failure/)).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: '在預覽中開啟正式 LIFF 入口' })).not.toBeInTheDocument();
    expect(screen.queryByTitle(/正式 LIFF 測試入口 QR Code/)).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: '實機驗收入口' })).not.toBeInTheDocument();
  });
});
