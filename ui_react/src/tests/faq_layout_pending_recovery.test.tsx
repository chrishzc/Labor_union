import { fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { UnsavedChangesProvider, useUnsavedNavigation } from '../components/UnsavedChanges';
import { FaqChatLayoutPanel } from '../pages/line_management/FaqChatLayoutPanel';
import { FaqRequestError, faqRequest, getFaqLayout, getPublishedFaq, type FaqLayoutState } from '../pages/line_management/faqLayoutApi';

vi.mock('../pages/line_management/faqLayoutApi', async importOriginal => ({
  ...await importOriginal<typeof import('../pages/line_management/faqLayoutApi')>(),
  faqRequest: vi.fn(), getFaqLayout: vi.fn(), getPublishedFaq: vi.fn(),
}));

const storageKey = `line-faq-pending:${window.location.pathname}`;
const original: FaqLayoutState = {
  draft_revision: 1, published_revision: null, published_layout: null,
  draft_layout: { categories: [
    { category_id: 'subsidy', name: '補助', title: '原標題', description: '', footer_label: '', questions: [] },
    { category_id: 'service', name: '服務安排', title: '未改標題', description: '', footer_label: '', questions: [] },
  ] },
};

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(getFaqLayout).mockResolvedValue(original);
  vi.mocked(getPublishedFaq).mockResolvedValue([]);
});
afterEach(() => window.sessionStorage.removeItem(storageKey));

function Leave({ proceed }: { proceed: () => void }) {
  const { requestLeave } = useUnsavedNavigation();
  return <button type="button" onClick={() => requestLeave(proceed)}>另一個分頁</button>;
}

describe('FLS-H03 and M04 · FAQ draft recovery', () => {
  it('keeps an unacknowledged 503 and a later 404 pending across remount, then reads a matching receipt without resubmitting', async () => {
    vi.mocked(faqRequest)
      .mockRejectedValueOnce(new FaqRequestError(503, 'faq_layout_unavailable'))
      .mockRejectedValueOnce(new FaqRequestError(404, 'faq_layout_operation_not_found'))
      .mockRejectedValueOnce(new FaqRequestError(404, 'faq_layout_operation_not_found'));
    const proceed = vi.fn();
    const renderPanel = () => render(<UnsavedChangesProvider><Leave proceed={proceed} /><FaqChatLayoutPanel /></UnsavedChangesProvider>);
    const first = renderPanel();
    const title = await screen.findByLabelText('卡片標題');
    fireEvent.change(title, { target: { value: '測試新標題' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存版面草稿' }));
    await screen.findByText(/找不到回執不代表未寫入/);
    expect(title).toHaveValue('測試新標題');
    expect(title).toBeDisabled();
    const operation = window.sessionStorage.getItem(storageKey);
    expect(operation).toMatch(/^\{"path":"\/draft","key":"[a-f0-9]{32}"\}$/);
    const key = operation?.match(/[a-f0-9]{32}/)?.[0];
    expect(key).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '另一個分頁' }));
    expect(proceed).toHaveBeenCalledTimes(1);
    first.unmount();

    renderPanel();
    expect(await screen.findByLabelText('卡片標題')).toHaveValue('原標題');
    expect(screen.getByLabelText('卡片標題')).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '查詢原操作結果' }));
    await screen.findByText(/找不到回執不代表未寫入/);
    expect(window.sessionStorage.getItem(storageKey)).toBe(operation);
    expect(vi.mocked(faqRequest).mock.calls.map(([, opts]) => opts?.method ?? 'GET')).toEqual(['PUT', 'GET', 'GET']);

    vi.mocked(faqRequest).mockResolvedValueOnce({ operation_id: key, draft_revision: 2 });
    vi.mocked(getFaqLayout).mockResolvedValueOnce({ ...original, draft_revision: 2, draft_layout: {
      categories: [{ ...original.draft_layout.categories[0], title: '測試新標題' }, original.draft_layout.categories[1]],
    } });
    fireEvent.click(screen.getByRole('button', { name: '查詢原操作結果' }));
    await screen.findByText('已儲存版面草稿。');
    expect(screen.getByLabelText('卡片標題')).toHaveValue('測試新標題');
    expect(screen.getByLabelText('卡片標題')).toBeEnabled();
    expect(window.sessionStorage.getItem(storageKey)).toBeNull();
    const options = vi.mocked(faqRequest).mock.calls.map(([, opts]) => opts);
    expect(options.map(opts => opts?.method ?? 'GET')).toEqual(['PUT', 'GET', 'GET', 'GET']);
    expect(options.map(opts => new Headers(opts?.headers).get('Idempotency-Key'))).toEqual([key, key, key, key]);
  });

  it('shows only the actual changed field with a readable label and preserves it after cancelling leave', async () => {
    const proceed = vi.fn();
    render(<UnsavedChangesProvider><Leave proceed={proceed} /><FaqChatLayoutPanel /></UnsavedChangesProvider>);
    const title = await screen.findByLabelText('卡片標題');
    fireEvent.change(title, { target: { value: '修改標題' } });
    fireEvent.click(screen.getByRole('button', { name: '另一個分頁' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByRole('rowheader', { name: '補助：標題' })).toBeVisible();
    expect(dialog.textContent).not.toMatch(/footer_label|未改標題|description/);
    expect(within(dialog).getAllByRole('row')).toHaveLength(2);
    fireEvent.click(within(dialog).getByRole('button', { name: '繼續編輯' }));
    expect(title).toHaveValue('修改標題');
    expect(proceed).not.toHaveBeenCalled();
  });
});
