/**
 * File: client_over_refund_recovery_workbench.test.tsx
 * Description: 驗證 client recovery workbench 的分支、Preview invalidation 與 root predicate readback。
 */
import { describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { ClientOverRefundRecoveryWorkbench } from '../components/ClientOverRefundRecoveryWorkbench';
import type { ClientOverRefundRecoveryClient } from '../api/client_finance/client_over_refund_recovery_client';
import type { ClientOverRefundRecoveryReceipt } from '../api/client_finance/client_over_refund_recovery_schemas';

const openQuery = { case_no: 'CASE-1', recovery_identity: 'recovery:1', remaining_amount_ntd: 500, status: 'open' as const, recovery_version: 3, account_version: 8, source_row_reference: 'bank:10', current_matchings: [] };
const matchedQuery = { ...openQuery, current_matchings: [{ matching_identity: 'match:1', matching_version: 1, incoming_row_reference: 'bank:10' }] };
const adjustmentPreview = { recovery_identity: 'recovery:1', account_version: 8, recovery_version: 3, adjustment_amount_ntd: 500, remaining_before_ntd: 500, remaining_after_ntd: 0, resulting_status: 'adjusted' as const, preview_fingerprint: 'a'.repeat(64) };

function client(overrides: Partial<ClientOverRefundRecoveryClient> = {}): ClientOverRefundRecoveryClient {
  return {
    query: vi.fn().mockResolvedValue(openQuery),
    previewMatching: vi.fn(), applyMatching: vi.fn(), previewCollection: vi.fn(), applyCollection: vi.fn(), previewAdjustment: vi.fn().mockResolvedValue(adjustmentPreview), applyAdjustment: vi.fn(),
    ...overrides,
  };
}

describe('ClientOverRefundRecoveryWorkbench', () => {
  it('keeps cash collection available without exposing the old noncash adjustment route', async () => {
    const owner = client();
    render(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" client={owner} cashOnly />);
    await screen.findByText(/目前餘額：500/);
    expect(screen.getByRole('button', {name: '建立入款配對'})).toBeVisible();
    expect(screen.queryByRole('button', {name: '授權人工調整'})).toBeNull();
    expect(owner.applyMatching).not.toHaveBeenCalled();
    expect(owner.applyAdjustment).not.toHaveBeenCalled();
  });
  it('keeps an open recovery visible and requires preview before Apply', async () => {
    const owner = client();
    render(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" client={owner} />);
    await waitFor(() => expect(screen.getByText(/目前餘額：500/)).toBeInTheDocument());
    expect(screen.getByText(/配對不會解除異常/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '儲存處理' })).toBeDisabled();
    expect(owner.applyMatching).not.toHaveBeenCalled();
    expect(screen.queryByText(/bank:10|版本：3|狀態：open/)).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/入款流水紀錄編號/), { target: { value: '10' } });
    fireEvent.change(screen.getByLabelText(/處理原因/), { target: { value: '電話確認' } });
    fireEvent.change(screen.getByLabelText(/佐證紀錄/), { target: { value: 'phone-log:1' } });
    expect(screen.getByRole('button', { name: '儲存處理' })).toBeEnabled();
  });

  it('only shows解除 after fresh owner readback satisfies remaining=0 and terminal status', async () => {
    const owner = client({
      query: vi.fn().mockResolvedValueOnce(openQuery).mockResolvedValueOnce({ ...openQuery, remaining_amount_ntd: 0, status: 'adjusted' as const }),
      applyAdjustment: vi.fn().mockResolvedValue({ recovery_identity: 'recovery:1', account_version: 9, recovery_version: 4, remaining_after_ntd: 0, resulting_status: 'adjusted' as const, evidence_reference: 'phone-log:1' }),
    });
    render(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" client={owner} />);
    await waitFor(() => expect(screen.getByText(/目前餘額：500/)).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: '授權人工調整' }));
    fireEvent.change(screen.getByLabelText(/調整金額/), { target: { value: '500' } });
    fireEvent.change(screen.getByLabelText(/處理原因/), { target: { value: '電話確認後授權調整' } });
    fireEvent.change(screen.getByLabelText(/佐證紀錄/), { target: { value: 'phone-log:1' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存處理' }));
    expect(screen.queryByRole('button', { name: '確認套用' })).not.toBeInTheDocument();
    await waitFor(() => expect(owner.applyAdjustment).toHaveBeenCalledOnce());
    await waitFor(() => expect(screen.getByText('客戶退款超額追償已解除').closest('.ui-feedback-banner')).toHaveClass('ui-feedback-banner--success'));
  });

  it('uses existing owner matching as the collection branch instead of offering a fake resolve', async () => {
    const owner = client({ query: vi.fn().mockResolvedValue(matchedQuery) });
    render(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" client={owner} />);
    await waitFor(() => expect(screen.getByText(/目前餘額：500/)).toBeInTheDocument());
    expect(screen.getByRole('button', { name: '核銷已配對入款' })).toBeInTheDocument();
    expect(screen.queryByText('技術操作欄位')).not.toBeInTheDocument();
    expect(screen.queryByDisplayValue('match:1')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /解除異常/ })).not.toBeInTheDocument();
  });
  it('keeps a manual adjustment through a delayed owner readback and syncs the latest matching', async () => {
    const initial = client({ query: vi.fn().mockResolvedValue(matchedQuery) });
    const refreshed = {
      ...matchedQuery,
      recovery_version: 4,
      current_matchings: [{ ...matchedQuery.current_matchings[0], matching_identity: 'match:2', matching_version: 7 }],
    };
    let resolveReadback!: (value: typeof refreshed) => void;
    const readback = client({
      query: vi.fn(() => new Promise<typeof refreshed>((resolve) => { resolveReadback = resolve; })),
      previewCollection: vi.fn().mockRejectedValue(new Error('preview stopped before apply')),
    });
    const { rerender } = render(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" initialFinanceImportRowId={10} client={initial} />);
    await waitFor(() => expect(screen.getByRole('button', { name: '核銷已配對入款', pressed: true })).toBeVisible());
    rerender(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" initialFinanceImportRowId={10} client={readback} />);
    expect(readback.query).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole('button', { name: '授權人工調整' }));
    fireEvent.change(screen.getByLabelText(/調整金額/), { target: { value: '500' } });
    fireEvent.change(screen.getByLabelText(/佐證紀錄/), { target: { value: 'phone-log:1' } });
    await act(async () => resolveReadback(refreshed));
    expect(screen.getByRole('button', { name: '授權人工調整', pressed: true })).toBeVisible();
    expect(screen.getByLabelText(/調整金額/)).toHaveValue('500');
    expect(readback.applyAdjustment).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '核銷已配對入款' }));
    fireEvent.click(screen.getByRole('button', { name: '儲存處理' }));
    await waitFor(() => expect(readback.previewCollection).toHaveBeenCalledWith('CASE-1', {
      recovery_identity: 'recovery:1', finance_import_row_id: 10, matching_identity: 'match:2',
      matching_version: 7, evidence_reference: 'phone-log:1',
    }));
    expect(readback.applyCollection).not.toHaveBeenCalled();
  });

  it('falls back when a selected collection loses its matching and resets on a different recovery', async () => {
    const initial = client({ query: vi.fn().mockResolvedValue(matchedQuery) });
    const refreshed = client({ query: vi.fn().mockResolvedValue(openQuery) });
    const other = client({ query: vi.fn().mockResolvedValue({ ...matchedQuery, recovery_identity: 'recovery:2' }) });
    const { rerender } = render(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" client={initial} />);
    await waitFor(() => expect(screen.getByRole('button', { name: '核銷已配對入款', pressed: true })).toBeVisible());
    fireEvent.click(screen.getByRole('button', { name: '核銷已配對入款' }));
    rerender(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" client={refreshed} />);
    await waitFor(() => expect(screen.getByRole('button', { name: '建立入款配對', pressed: true })).toBeVisible());
    expect(screen.queryByRole('button', { name: '核銷已配對入款' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '授權人工調整' }));
    rerender(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:2" client={other} />);
    await waitFor(() => expect(screen.getByRole('button', { name: '核銷已配對入款', pressed: true })).toBeVisible());
    expect(other.query).toHaveBeenCalledWith('CASE-1', 'recovery:2');
  });

  it('clears drafts and manual action across both case and recovery identities before saving the new recovery', async () => {
    const newQuery = { ...openQuery, case_no: 'CASE-2', recovery_identity: 'recovery:2', remaining_amount_ntd: 250 };
    const owner = client({
      query: vi.fn().mockImplementation((caseNo, recoveryIdentity) =>
        Promise.resolve({ ...newQuery, case_no: caseNo, recovery_identity: recoveryIdentity })),
      previewMatching: vi.fn().mockResolvedValue({ recovery_identity: 'recovery:2', finance_import_row_identity: 'bank:30', recovery_version: 3, account_version: 8, preview_fingerprint: 'b'.repeat(64) }),
      applyMatching: vi.fn().mockResolvedValue({ recovery_identity: 'recovery:2', finance_import_row_identity: 'bank:30', matching_identity: 'match:2', matching_version: 1, recovery_version: 4, account_version: 9 }),
    });
    const {rerender} = render(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" initialFinanceImportRowId={10} client={owner} />);
    await screen.findByText('案件：CASE-1');
    fireEvent.change(screen.getByLabelText(/入款流水紀錄編號/), { target: { value: '99' } });
    fireEvent.click(screen.getByRole('button', { name: '授權人工調整' }));
    fireEvent.change(screen.getByLabelText(/調整金額/), { target: { value: '500' } });
    fireEvent.change(screen.getByLabelText(/處理原因/), { target: { value: 'old reason' } });
    fireEvent.change(screen.getByLabelText(/佐證紀錄/), { target: { value: 'old evidence' } });
    rerender(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:2" initialFinanceImportRowId={20} client={owner} />);
    await waitFor(() => expect(screen.getByLabelText(/入款流水紀錄編號/)).toHaveValue('20'));
    expect(screen.getByLabelText(/處理原因/)).toHaveValue('');
    expect(screen.getByLabelText(/佐證紀錄/)).toHaveValue('');
    fireEvent.click(screen.getByRole('button', { name: '授權人工調整' }));
    expect(screen.getByLabelText(/調整金額/)).toHaveValue('');
    fireEvent.change(screen.getByLabelText(/調整金額/), { target: { value: '42' } });
    fireEvent.change(screen.getByLabelText(/佐證紀錄/), { target: { value: 'second evidence' } });
    rerender(<ClientOverRefundRecoveryWorkbench caseNo="CASE-2" recoveryIdentity="recovery:2" client={owner} />);
    await screen.findByText('案件：CASE-2');
    expect(screen.getByLabelText(/入款流水紀錄編號/)).toHaveValue('');
    expect(screen.getByLabelText(/佐證紀錄/)).toHaveValue('');
    expect(screen.getByRole('button', { name: '儲存處理' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/入款流水紀錄編號/), { target: { value: '30' } });
    fireEvent.change(screen.getByLabelText(/佐證紀錄/), { target: { value: 'new evidence' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存處理' }));
    await waitFor(() => expect(owner.applyMatching).toHaveBeenCalledOnce());
    expect(await screen.findByText(/配對已記錄；配對本身不解除異常/)).toHaveClass('ui-feedback-banner--warning');
    expect(owner.previewMatching).toHaveBeenCalledWith('CASE-2', {
      recovery_identity: 'recovery:2', finance_import_row_id: 30, evidence_reference: 'new evidence',
    });
    expect(owner.applyMatching).toHaveBeenCalledWith('CASE-2', expect.objectContaining({
      recovery_identity: 'recovery:2', finance_import_row_id: 30, evidence_reference: 'new evidence', reason: '',
    }), expect.objectContaining({idempotencyKey: expect.any(String)}));
  });

  it('does not apply a delayed preview or re-read an old recovery after switching identities', async () => {
    let resolvePreview!: (value: typeof adjustmentPreview) => void;
    const old = client({ previewAdjustment: vi.fn(() => new Promise<typeof adjustmentPreview>(resolve => { resolvePreview = resolve; })) });
    const next = client({ query: vi.fn().mockResolvedValue({ ...openQuery, case_no: 'CASE-2', recovery_identity: 'recovery:2' }) });
    const committed = vi.fn();
    const {rerender} = render(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" client={old} onCommitted={committed} />);
    await screen.findByText('案件：CASE-1');
    fireEvent.click(screen.getByRole('button', { name: '授權人工調整' }));
    fireEvent.change(screen.getByLabelText(/調整金額/), { target: { value: '500' } });
    fireEvent.change(screen.getByLabelText(/佐證紀錄/), { target: { value: 'old evidence' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存處理' }));
    expect(old.previewAdjustment).toHaveBeenCalledOnce();
    rerender(<ClientOverRefundRecoveryWorkbench caseNo="CASE-2" recoveryIdentity="recovery:2" client={next} onCommitted={committed} />);
    await screen.findByText('案件：CASE-2');
    await act(async () => resolvePreview(adjustmentPreview));
    expect(old.applyAdjustment).not.toHaveBeenCalled();
    expect(old.query).toHaveBeenCalledOnce();
    expect(committed).toHaveBeenLastCalledWith(expect.objectContaining({ case_no: 'CASE-2' }));
    expect(screen.getByText('案件：CASE-2')).toBeVisible();
  });

  it('does not overwrite the current case with readback after a previously sent apply finishes', async () => {
    let resolveApply!: (value: ClientOverRefundRecoveryReceipt) => void;
    const old = client({ applyAdjustment: vi.fn(() => new Promise<ClientOverRefundRecoveryReceipt>(resolve => { resolveApply = resolve; })) });
    const next = client({ query: vi.fn().mockResolvedValue({ ...openQuery, case_no: 'CASE-2', recovery_identity: 'recovery:2' }) });
    const committed = vi.fn();
    const {rerender} = render(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" client={old} onCommitted={committed} />);
    await screen.findByText('案件：CASE-1');
    fireEvent.click(screen.getByRole('button', { name: '授權人工調整' }));
    fireEvent.change(screen.getByLabelText(/調整金額/), { target: { value: '500' } });
    fireEvent.change(screen.getByLabelText(/佐證紀錄/), { target: { value: 'old evidence' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存處理' }));
    await waitFor(() => expect(old.applyAdjustment).toHaveBeenCalledOnce());
    rerender(<ClientOverRefundRecoveryWorkbench caseNo="CASE-2" recoveryIdentity="recovery:2" client={next} onCommitted={committed} />);
    await screen.findByText('案件：CASE-2');
    await act(async () => resolveApply({ recovery_identity: 'recovery:1', account_version: 9, recovery_version: 4, remaining_after_ntd: 0, resulting_status: 'adjusted' }));
    expect(old.query).toHaveBeenCalledOnce();
    expect(committed).toHaveBeenLastCalledWith(expect.objectContaining({ case_no: 'CASE-2' }));
    expect(screen.getByText('案件：CASE-2')).toBeVisible();
    expect(screen.queryByText(/處理已記錄/)).not.toBeInTheDocument();
  });

  it('keeps the original idempotency key for a same-recovery uncertain apply', async () => {
    const owner = client({ applyAdjustment: vi.fn().mockRejectedValueOnce(new Error('network disconnected')).mockResolvedValueOnce({}) });
    render(<ClientOverRefundRecoveryWorkbench caseNo="CASE-1" recoveryIdentity="recovery:1" client={owner} />);
    await screen.findByText('案件：CASE-1');
    fireEvent.click(screen.getByRole('button', { name: '授權人工調整' }));
    fireEvent.change(screen.getByLabelText(/調整金額/), { target: { value: '500' } });
    fireEvent.change(screen.getByLabelText(/佐證紀錄/), { target: { value: 'phone-log:1' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存處理' }));
    const retry = await screen.findByRole('button', { name: '以原操作確認結果' });
    await waitFor(() => expect(retry).toBeEnabled());
    expect(screen.getByRole('button', { name: '儲存處理' })).toBeDisabled();
    expect(screen.getByLabelText(/佐證紀錄/)).toBeDisabled();
    fireEvent.click(retry);
    await waitFor(() => expect(owner.applyAdjustment).toHaveBeenCalledTimes(2));
    expect(vi.mocked(owner.applyAdjustment).mock.calls[1]).toEqual(vi.mocked(owner.applyAdjustment).mock.calls[0]);
  });

});
