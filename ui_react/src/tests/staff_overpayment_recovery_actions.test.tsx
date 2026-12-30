/**
 * File: staff_overpayment_recovery_actions.test.tsx
 * Description: 驗證 Staff recovery renderer 的 branch、Preview invalidation、精確調整與 owner readback。
 */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { StaffOverpaymentRecoveryActions } from '../components/StaffOverpaymentRecoveryActions';
import { staffOverpaymentRecoveryClient } from '../api/staff_payables/staff_overpayment_recovery_client';
import { ApiTimeoutError } from '../api/shared/typed_errors';

it('keeps the actual recovery entry without offering an unclassified noncash adjustment', async () => {
  vi.spyOn(staffOverpaymentRecoveryClient, 'query').mockResolvedValue(openQuery);
  render(<StaffOverpaymentRecoveryActions staffId={7} recoveryIdentity="staff-overpayment-recovery:1" cashOnly />);
  await screen.findByText(/剩餘 NT\$ 500/);
  expect(screen.getByRole('button', {name: '儲存入款配對'})).toBeVisible();
  expect(screen.queryByRole('button', {name: '儲存精確調整'})).toBeNull();
});

const openQuery = {
  staff_id: 7, recovery_identity: 'staff-overpayment-recovery:1', remaining_amount_ntd: 500,
  status: 'open' as const, recovery_version: 3, staff_payables_version: 9,
  source_bank_fact_references: ['redacted:source'], source_payout_event_references: ['redacted:payout'],
  source_obligation_references: ['redacted:obligation'], matchings: [],
};
const matchedQuery = {
  ...openQuery,
  matchings: [{ matching_identity: 'staff-recovery-match:1', matching_version: 1, finance_import_row_identity: 'redacted:incoming' }],
};
const recoveredQuery = { ...matchedQuery, remaining_amount_ntd: 0, status: 'recovered' as const, recovery_version: 4, staff_payables_version: 10 };
const adjustmentPreview = {
  recovery_identity: openQuery.recovery_identity, recovery_version: 3, staff_payables_version: 9,
  adjustment_amount_ntd: 500, remaining_before_ntd: 500, remaining_after_ntd: 0 as const,
  resulting_status: 'adjusted' as const, preview_fingerprint: 'a'.repeat(64),
};
const collectionPreview = {
  recovery_identity: openQuery.recovery_identity, recovery_version: 3, staff_payables_version: 9,
  received_amount_ntd: 500, remaining_before_ntd: 500, remaining_after_ntd: 0,
  resulting_status: 'recovered' as const, preview_fingerprint: 'b'.repeat(64),
};

describe('StaffOverpaymentRecoveryActions', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  function fillExplanation() {
    fireEvent.change(screen.getByLabelText('處理理由'), { target: { value: '人工電話確認已完成追償。' } });
    fireEvent.change(screen.getByLabelText('佐證紀錄'), { target: { value: '電話紀錄:case-1' } });
  }

  it('open recovery exposes matching and exact adjustment, and invalidates Preview on input change', async () => {
    vi.spyOn(staffOverpaymentRecoveryClient, 'query').mockResolvedValue(openQuery);
    vi.spyOn(staffOverpaymentRecoveryClient, 'previewAdjustment').mockResolvedValue(adjustmentPreview);
    vi.spyOn(staffOverpaymentRecoveryClient, 'applyAdjustment').mockResolvedValue({
      recovery_identity: openQuery.recovery_identity, recovery_version: 4, staff_payables_version: 10,
      remaining_after_ntd: 0, resulting_status: 'adjusted', preview_fingerprint: adjustmentPreview.preview_fingerprint,
      evidence_reference: '電話紀錄:case-1',
    });
    vi.spyOn(staffOverpaymentRecoveryClient, 'previewMatching');
    vi.spyOn(staffOverpaymentRecoveryClient, 'applyMatching');
    const onCommitted = vi.fn();
    render(<StaffOverpaymentRecoveryActions staffId={7} recoveryIdentity={openQuery.recovery_identity} onCommitted={onCommitted} />);
    await waitFor(() => expect(screen.getByText(/目前狀態：待處理/)).toBeInTheDocument());
    expect(screen.getByText(/調整金額固定為目前剩餘追償額/)).toBeInTheDocument();
    expect(screen.queryByText(/版本 3|owner root|receipt|staff-overpayment-recovery:1/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/調整金額/)).not.toBeInTheDocument();
    fillExplanation();
    fireEvent.click(screen.getByRole('button', { name: '儲存精確調整' }));
    await waitFor(() => expect(staffOverpaymentRecoveryClient.previewAdjustment).toHaveBeenCalledOnce());
    await waitFor(() => expect(staffOverpaymentRecoveryClient.applyAdjustment).toHaveBeenCalledOnce());
    expect(screen.queryByRole('button', { name: '確認並提交' })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('處理理由'), { target: { value: '改寫理由使舊 Preview 失效。' } });
    expect(screen.queryByText('處理影響已確認（尚未寫入）')).not.toBeInTheDocument();
    expect(onCommitted).not.toHaveBeenCalled();
  });

  it('matched recovery requires the owner numeric bank binding and removes only after terminal readback', async () => {
    const query = vi.spyOn(staffOverpaymentRecoveryClient, 'query')
      .mockResolvedValueOnce(matchedQuery)
      .mockResolvedValueOnce(recoveredQuery);
    vi.spyOn(staffOverpaymentRecoveryClient, 'previewCollection').mockResolvedValue(collectionPreview);
    const apply = vi.spyOn(staffOverpaymentRecoveryClient, 'applyCollection').mockResolvedValue({
      recovery_identity: openQuery.recovery_identity, recovery_version: 4, staff_payables_version: 10,
      remaining_after_ntd: 0, resulting_status: 'recovered', preview_fingerprint: collectionPreview.preview_fingerprint,
      evidence_reference: '電話紀錄:case-2',
    });
    const onCommitted = vi.fn();
    render(<StaffOverpaymentRecoveryActions staffId={7} recoveryIdentity={openQuery.recovery_identity} initialFinanceImportRowId={11} onCommitted={onCommitted} />);
    await waitFor(() => expect(screen.getByText(/目前狀態：待處理/)).toBeInTheDocument());
    fillExplanation();
    fireEvent.click(screen.getByRole('button', { name: '儲存收款核銷' }));
    await waitFor(() => expect(staffOverpaymentRecoveryClient.previewCollection).toHaveBeenCalledOnce());
    expect(screen.queryByRole('button', { name: '確認並提交' })).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByText('已重新確認追償餘額歸零且完成處理，異常可解除。')).toHaveClass('ui-feedback-banner--success'));
    expect(apply).toHaveBeenCalledWith(collectionPreview, expect.objectContaining({ finance_import_row_id: 11, matching_identity: 'staff-recovery-match:1', matching_version: 1 }), expect.anything());
    expect(query).toHaveBeenCalledTimes(2);
    expect(onCommitted).toHaveBeenCalledTimes(1);
  });

  it('resets explanation and unknown outcome on identity switch and applies only fresh input', async () => {
    const next = { ...openQuery, staff_id: 8, recovery_identity: 'staff-overpayment-recovery:2', remaining_amount_ntd: 800 };
    const nextPreview = { ...adjustmentPreview, recovery_identity: next.recovery_identity, adjustment_amount_ntd: 800, remaining_before_ntd: 800 };
    vi.spyOn(staffOverpaymentRecoveryClient, 'query').mockResolvedValueOnce(openQuery).mockResolvedValue(next);
    vi.spyOn(staffOverpaymentRecoveryClient, 'previewAdjustment').mockResolvedValueOnce(adjustmentPreview).mockResolvedValue(nextPreview);
    const apply = vi.spyOn(staffOverpaymentRecoveryClient, 'applyAdjustment')
      .mockRejectedValueOnce(new ApiTimeoutError(1000))
      .mockResolvedValue({
        recovery_identity: next.recovery_identity, recovery_version: 4, staff_payables_version: 10,
        remaining_after_ntd: 0, resulting_status: 'adjusted', preview_fingerprint: nextPreview.preview_fingerprint,
        evidence_reference: '新案件紀錄',
      });
    const { rerender } = render(<StaffOverpaymentRecoveryActions staffId={7} recoveryIdentity={openQuery.recovery_identity} />);
    await screen.findByText(/目前狀態：待處理/);
    fillExplanation();
    fireEvent.click(screen.getByRole('button', { name: '儲存精確調整' }));
    expect(await screen.findByRole('button', { name: '重新查詢原操作結果' })).toBeVisible();
    expect(screen.getByLabelText('處理理由')).toHaveValue('人工電話確認已完成追償。');
    expect(screen.getByLabelText('佐證紀錄')).toBeDisabled();

    rerender(<StaffOverpaymentRecoveryActions staffId={8} recoveryIdentity={next.recovery_identity} />);
    await screen.findByText(/目前狀態：待處理.*800/);
    expect(screen.getByLabelText('處理理由')).toHaveValue('');
    expect(screen.getByLabelText('佐證紀錄')).toHaveValue('');
    expect(screen.getByLabelText('佐證紀錄')).toBeEnabled();
    expect(screen.queryByRole('button', { name: '重新查詢原操作結果' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '儲存精確調整' })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('處理理由'), { target: { value: '新案件理由' } });
    fireEvent.change(screen.getByLabelText('佐證紀錄'), { target: { value: '新案件紀錄' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存精確調整' }));
    await waitFor(() => expect(apply).toHaveBeenCalledTimes(2));
    expect(apply).toHaveBeenLastCalledWith(nextPreview, expect.objectContaining({
      recovery_identity: next.recovery_identity, adjustment_amount_ntd: 800, evidence_reference: '新案件紀錄', reason: '新案件理由',
    }), expect.anything());
    expect(apply.mock.calls[1][2]).not.toEqual(apply.mock.calls[0][2]);
  });

  it('keeps the unknown result blocked on the same identity but clears it even when the new Query fails', async () => {
    const query = vi.spyOn(staffOverpaymentRecoveryClient, 'query').mockResolvedValueOnce(openQuery).mockResolvedValueOnce(openQuery)
      .mockRejectedValueOnce(new Error('new query unavailable'));
    vi.spyOn(staffOverpaymentRecoveryClient, 'previewAdjustment').mockResolvedValue(adjustmentPreview);
    const apply = vi.spyOn(staffOverpaymentRecoveryClient, 'applyAdjustment').mockRejectedValue(new ApiTimeoutError(1000));
    const { rerender } = render(<StaffOverpaymentRecoveryActions staffId={7} recoveryIdentity={openQuery.recovery_identity} />);
    await screen.findByText(/目前狀態：待處理/);
    fillExplanation();
    fireEvent.click(screen.getByRole('button', { name: '儲存精確調整' }));
    fireEvent.click(await screen.findByRole('button', { name: '重新查詢原操作結果' }));
    expect(await screen.findByText(/最新追償資料仍未完成/)).toHaveClass('ui-feedback-banner--warning');
    expect(screen.getByRole('button', { name: '儲存精確調整' })).toBeDisabled();
    expect(apply).toHaveBeenCalledOnce();

    rerender(<StaffOverpaymentRecoveryActions staffId={8} recoveryIdentity="staff-overpayment-recovery:2" />);
    expect(await screen.findByRole('alert')).toHaveClass('ui-feedback-banner--error');
    expect(query).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole('button', { name: '重新查詢原操作結果' })).not.toBeInTheDocument();
    expect(apply).toHaveBeenCalledOnce();
  });

  it('does not apply an old pending Preview after switching recovery identity', async () => {
    const next = { ...openQuery, recovery_identity: 'staff-overpayment-recovery:2', remaining_amount_ntd: 800 };
    vi.spyOn(staffOverpaymentRecoveryClient, 'query').mockResolvedValueOnce(openQuery).mockResolvedValue(next);
    let finishPreview!: (value: typeof adjustmentPreview) => void;
    const pending = new Promise<typeof adjustmentPreview>(resolve => { finishPreview = resolve; });
    const preview = vi.spyOn(staffOverpaymentRecoveryClient, 'previewAdjustment').mockReturnValue(pending);
    const apply = vi.spyOn(staffOverpaymentRecoveryClient, 'applyAdjustment').mockResolvedValue({
      recovery_identity: openQuery.recovery_identity, recovery_version: 4, staff_payables_version: 10,
      remaining_after_ntd: 0, resulting_status: 'adjusted', preview_fingerprint: adjustmentPreview.preview_fingerprint,
      evidence_reference: '電話紀錄:case-1',
    });
    const { rerender } = render(<StaffOverpaymentRecoveryActions staffId={7} recoveryIdentity={openQuery.recovery_identity} />);
    await screen.findByText(/目前狀態：待處理/);
    fillExplanation();
    fireEvent.click(screen.getByRole('button', { name: '儲存精確調整' }));
    expect(preview).toHaveBeenCalledOnce();
    rerender(<StaffOverpaymentRecoveryActions staffId={7} recoveryIdentity={next.recovery_identity} />);
    await screen.findByText(/目前狀態：待處理.*800/);
    // The old request is still pending: the new identity must already be editable.
    expect(screen.getByLabelText('佐證紀錄')).toBeEnabled();
    fillExplanation();
    expect(screen.getByRole('button', { name: '儲存精確調整' })).toBeEnabled();
    await act(async () => finishPreview(adjustmentPreview));
    expect(apply).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '儲存精確調整' })).toBeEnabled();
  });

  it.each(['timeout', 'success'] as const)('ignores an old pending Apply %s after switching staff', async (result) => {
    const next = { ...openQuery, staff_id: 8, remaining_amount_ntd: 800 };
    const query = vi.spyOn(staffOverpaymentRecoveryClient, 'query').mockResolvedValueOnce(openQuery).mockResolvedValueOnce(next).mockResolvedValue(recoveredQuery);
    vi.spyOn(staffOverpaymentRecoveryClient, 'previewAdjustment').mockResolvedValue(adjustmentPreview);
    type Receipt = Awaited<ReturnType<typeof staffOverpaymentRecoveryClient.applyAdjustment>>;
    let finishApply!: (value: Receipt) => void;
    let rejectApply!: (cause: unknown) => void;
    const pending = new Promise<Receipt>((resolve, reject) => { finishApply = resolve; rejectApply = reject; });
    const apply = vi.spyOn(staffOverpaymentRecoveryClient, 'applyAdjustment').mockReturnValue(pending);
    const onCommitted = vi.fn();
    const { rerender } = render(<StaffOverpaymentRecoveryActions staffId={7} recoveryIdentity={openQuery.recovery_identity} onCommitted={onCommitted} />);
    await screen.findByText(/目前狀態：待處理/);
    fillExplanation();
    fireEvent.click(screen.getByRole('button', { name: '儲存精確調整' }));
    await waitFor(() => expect(apply).toHaveBeenCalledOnce());
    rerender(<StaffOverpaymentRecoveryActions staffId={8} recoveryIdentity={next.recovery_identity} onCommitted={onCommitted} />);
    await screen.findByText(/目前狀態：待處理.*800/);
    await act(async () => {
      if (result === 'timeout') rejectApply(new ApiTimeoutError(1000));
      else finishApply({
        recovery_identity: openQuery.recovery_identity, recovery_version: 4, staff_payables_version: 10,
        remaining_after_ntd: 0, resulting_status: 'adjusted', preview_fingerprint: adjustmentPreview.preview_fingerprint,
        evidence_reference: '電話紀錄:case-1',
      });
    });
    expect(query).toHaveBeenCalledTimes(2);
    expect(screen.getByText(/目前狀態：待處理.*800/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '重新查詢原操作結果' })).not.toBeInTheDocument();
    expect(screen.getByLabelText('佐證紀錄')).toBeEnabled();
    expect(onCommitted).not.toHaveBeenCalled();
  });

  it('fails closed when Query contains ambiguous current matchings', async () => {
    vi.spyOn(staffOverpaymentRecoveryClient, 'query').mockResolvedValue({
      ...matchedQuery,
      matchings: [...matchedQuery.matchings, { matching_identity: 'staff-recovery-match:2', matching_version: 1, finance_import_row_identity: 'redacted:incoming-2' }],
    });
    render(<StaffOverpaymentRecoveryActions staffId={7} recoveryIdentity={openQuery.recovery_identity} initialFinanceImportRowId={11} />);
    await waitFor(() => expect(screen.getByText(/目前有多筆入款配對/)).toHaveClass('ui-feedback-banner--warning'));
    expect(screen.queryByRole('button', { name: '儲存收款核銷' })).not.toBeInTheDocument();
  });
});
