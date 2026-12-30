/**
 * File: government_overpayment_recovery_workbench.test.tsx
 * Description: 驗證 GOVSUB-006 工作區的 Preview gate、輸入失效與 owner readback predicate。
 */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { GovernmentOverpaymentRecoveryWorkbench } from '../components/GovernmentOverpaymentRecoveryWorkbench';
import { GovernmentOverpaymentRecoveryError } from '../api/government_subsidy/government_overpayment_recovery_client';
import type { GovernmentOverpaymentQuery } from '../api/government_subsidy/government_overpayment_recovery_schemas';
import type { AnomalyDetailView } from '../api/anomalies/anomaly_detail_schemas';

const identity = 'government-overpayment:bank:11';
const anomalyFingerprint = 'c'.repeat(64);
const clearedAnomaly = {
  summary: { fingerprint: anomalyFingerprint, definition_code: 'GOVSUB-006', predicate_active: false },
} as unknown as AnomalyDetailView;
const query: GovernmentOverpaymentQuery = {
  overpayment_identity: identity,
  payer_identity: 'hccg',
  remaining_amount_ntd: 900,
  status: 'pending_review',
  overpayment_version: 2,
  source_bank_fact_reference: 'finance-import-row:11',
  source_transaction_reference: 'government-subsidy-transaction:8',
  offset_targets: [{ claim_item_id: 31, claim_batch_id: 4, batch_version: 7, outstanding_amount_ntd: 900, payer_identity: 'hccg' }],
  blockers: [],
  available_actions: ['offset'],
};

describe('GovernmentOverpaymentRecoveryWorkbench', () => {
  it('一次儲存只提交最新輸入，處理中鎖定編輯，成功後只依 owner readback 顯示解除', async () => {
    const resolved = { ...query, status: 'offset_applied' as const, remaining_amount_ntd: 0 };
    const client = {
      query: vi.fn().mockResolvedValueOnce(query).mockResolvedValueOnce(resolved),
      preview: vi.fn().mockResolvedValue({
        overpayment_identity: identity,
        overpayment_version: 2,
        remaining_before_ntd: 900,
        disposition_amount_ntd: 900,
        remaining_after_ntd: 0,
        resulting_status: 'offset_applied' as const,
        disposition_kind: 'offset' as const,
        preview_fingerprint: 'b'.repeat(64),
      }),
      apply: vi.fn().mockResolvedValue({
        overpayment_identity: identity,
        remaining_after_ntd: 0,
        status: 'offset_applied' as const,
        preview_fingerprint: 'b'.repeat(64),
      }),
    };
    const onResolved = vi.fn().mockResolvedValue({ succeeded: true, originalFingerprintPresent: false });
    const anomalyClient = { queryAnomalyDetail: vi.fn().mockResolvedValue(clearedAnomaly) };
    render(<GovernmentOverpaymentRecoveryWorkbench overpaymentIdentity={identity} anomalyFingerprint={anomalyFingerprint} anomalyClient={anomalyClient} client={client} onResolved={onResolved} />);

    await screen.findByText('目前狀態：');
    expect(screen.queryByText('建立退還政府應付')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('退款應付日期')).not.toBeInTheDocument();
    const evidence = screen.getByLabelText('處置證據');
    fireEvent.change(evidence, { target: { value: 'phone-call:case-11' } });
    fireEvent.change(screen.getByLabelText('人工處置原因'), { target: { value: '依正式規則書核對後抵扣' } });
    fireEvent.change(screen.getByLabelText('抵扣標的 31 金額'), { target: { value: '900' } });
    fireEvent.change(screen.getByLabelText('人工處置原因'), { target: { value: '改用電話補充證據' } });
    fireEvent.change(evidence, { target: { value: 'phone-call:case-12' } });
    expect(screen.queryByText(/套用後狀態：抵扣已完成/)).not.toBeInTheDocument();
    fireEvent.change(evidence, { target: { value: 'phone-call:case-11' } });
    expect(client.preview).not.toHaveBeenCalled();
    expect(client.apply).not.toHaveBeenCalled();
    const pending = (() => { let resolve!: (value: void) => void; const promise = new Promise<void>(done => { resolve = done; }); return { promise, resolve }; })();
    const checked = client.preview.getMockImplementation()!;
    client.preview.mockImplementationOnce(async () => { await pending.promise; return checked(); });
    const save = screen.getByRole('button', { name: '儲存處置' });
    expect(save).toHaveClass('finance-btn-primary');
    fireEvent.click(save);
    await waitFor(() => expect(client.preview).toHaveBeenCalledTimes(1));
    expect(client.apply).not.toHaveBeenCalled();
    expect(evidence).toBeDisabled();
    expect(screen.getByLabelText('人工處置原因')).toBeDisabled();
    expect(save).toBeDisabled();
    expect(screen.queryByRole('button', { name: '確認套用處置' })).not.toBeInTheDocument();
    fireEvent.click(save);
    expect(client.preview).toHaveBeenCalledTimes(1);
    await act(async () => { pending.resolve(); });
    await waitFor(() => expect(client.apply).toHaveBeenCalledTimes(1));
    expect(client.preview).toHaveBeenCalledWith(expect.objectContaining({
      overpayment_identity: identity, disposition: 'offset', targets: [{ claim_item_id: 31, amount_ntd: 900 }],
      evidence_reference: 'phone-call:case-11',
    }), expect.any(Object));
    await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
    expect(screen.getByText(/已從最新問題清單解除/)).toHaveClass('ui-feedback-banner--success');
    const readback = document.querySelector('[data-surface-id="government-overpayment-recovery-readback"]');
    expect(readback).toHaveClass('ui-feedback-banner--success');
    expect(readback).toHaveAttribute('role', 'status');
  });

  it('owner query 沒有合法標的時顯示 blocker，不產生假 action', async () => {
    const blockedQuery: GovernmentOverpaymentQuery = {
      ...query,
      offset_targets: [],
      available_actions: [],
      blockers: ['government_subsidy_overpayment_target_not_eligible'],
    };
    const client = {
      query: vi.fn().mockResolvedValue(blockedQuery),
      preview: vi.fn(),
      apply: vi.fn(),
    };
    render(<GovernmentOverpaymentRecoveryWorkbench overpaymentIdentity={identity} anomalyFingerprint={anomalyFingerprint} client={client} />);
    await screen.findByText(/必要資料尚未準備完成/);
    expect(screen.getByRole('button', { name: '儲存處置' })).toBeDisabled();
    expect(client.preview).not.toHaveBeenCalled();
  });

  it('Apply 結果未明時先回讀 owner，再以同一 idempotency key 安全重試', async () => {
    const resolved = { ...query, status: 'offset_applied' as const, remaining_amount_ntd: 0 };
    const client = {
      query: vi.fn().mockResolvedValueOnce(query).mockResolvedValueOnce(resolved),
      preview: vi.fn().mockResolvedValue({
        overpayment_identity: identity, overpayment_version: 2,
        remaining_before_ntd: 900, disposition_amount_ntd: 900, remaining_after_ntd: 0,
        resulting_status: 'offset_applied' as const, disposition_kind: 'offset' as const,
        preview_fingerprint: 'b'.repeat(64),
      }),
      apply: vi.fn()
        .mockRejectedValueOnce(new GovernmentOverpaymentRecoveryError('GOVERNMENT_OVERPAYMENT_TIMEOUT', 'timeout', true))
        .mockResolvedValueOnce({
          overpayment_identity: identity, remaining_after_ntd: 0, status: 'offset_applied' as const,
          preview_fingerprint: 'b'.repeat(64),
        }),
    };
    const anomalyClient = { queryAnomalyDetail: vi.fn().mockResolvedValue(clearedAnomaly) };
    const onResolved = vi.fn().mockResolvedValue({ succeeded: true, originalFingerprintPresent: false });
    render(<GovernmentOverpaymentRecoveryWorkbench overpaymentIdentity={identity} anomalyFingerprint={anomalyFingerprint} anomalyClient={anomalyClient} client={client} onResolved={onResolved} />);
    await screen.findByText('目前狀態：');
    fireEvent.change(screen.getByLabelText('處置證據'), { target: { value: 'phone-log:11' } });
    fireEvent.change(screen.getByLabelText('人工處置原因'), { target: { value: '依電話補件確認' } });
    fireEvent.change(screen.getByLabelText('抵扣標的 31 金額'), { target: { value: '900' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存處置' }));
    await waitFor(() => expect(client.preview).toHaveBeenCalledOnce());
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '確認套用處置' })).not.toBeInTheDocument();
    await screen.findByText(/套用結果尚未確認/);
    const firstKey = client.apply.mock.calls[0][1].idempotencyKey;

    fireEvent.click(screen.getByRole('button', { name: '重新查詢並安全確認結果' }));
    await waitFor(() => expect(client.apply).toHaveBeenCalledTimes(1));
    expect(client.apply.mock.calls[0][1].idempotencyKey).toBe(firstKey);
    await waitFor(() => expect(client.query).toHaveBeenCalledTimes(2));
    expect(screen.getByText(/已從最新問題清單解除/)).toBeInTheDocument();
  });

  it('receipt-only 或 anomaly predicate 仍 active 時不宣告完成', async () => {
    const activeAnomaly = {
      summary: { fingerprint: anomalyFingerprint, definition_code: 'GOVSUB-006', predicate_active: true },
    } as unknown as AnomalyDetailView;
    const resolved = { ...query, status: 'offset_applied' as const, remaining_amount_ntd: 0 };
    const client = {
      query: vi.fn().mockResolvedValueOnce(query).mockResolvedValueOnce(resolved),
      preview: vi.fn().mockResolvedValue({
        overpayment_identity: identity, overpayment_version: 2,
        remaining_before_ntd: 900, disposition_amount_ntd: 900, remaining_after_ntd: 0,
        resulting_status: 'offset_applied' as const, disposition_kind: 'offset' as const,
        preview_fingerprint: 'b'.repeat(64),
      }),
      apply: vi.fn().mockResolvedValue({
        overpayment_identity: identity, remaining_after_ntd: 0, status: 'offset_applied' as const,
        preview_fingerprint: 'b'.repeat(64),
      }),
    };
    const onResolved = vi.fn().mockResolvedValue({ succeeded: true, originalFingerprintPresent: false });
    const anomalyClient = { queryAnomalyDetail: vi.fn().mockResolvedValue(activeAnomaly) };
    render(<GovernmentOverpaymentRecoveryWorkbench overpaymentIdentity={identity} anomalyFingerprint={anomalyFingerprint} anomalyClient={anomalyClient} client={client} onResolved={onResolved} />);
    await screen.findByText('目前狀態：');
    fireEvent.change(screen.getByLabelText('處置證據'), { target: { value: 'receipt-only:11' } });
    fireEvent.change(screen.getByLabelText('人工處置原因'), { target: { value: '根因仍待投影確認' } });
    fireEvent.change(screen.getByLabelText('抵扣標的 31 金額'), { target: { value: '900' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存處置' }));
    await waitFor(() => expect(client.preview).toHaveBeenCalledOnce());
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '確認套用處置' })).not.toBeInTheDocument();
    await waitFor(() => expect(client.apply).toHaveBeenCalledTimes(1));
    expect(onResolved).not.toHaveBeenCalled();
    expect(screen.getAllByText(/最新資料與問題清單尚未完成雙重確認/).length).toBeGreaterThan(0);
    const readback = document.querySelector('[data-surface-id="government-overpayment-recovery-readback"]');
    expect(readback).toHaveAttribute('role', 'status');
    expect(readback).toHaveClass('ui-feedback-banner--warning');
  });

  it('receipt 後 owner readback 暫時失敗可恢復，且只重做 GET', async () => {
    const resolved = { ...query, status: 'offset_applied' as const, remaining_amount_ntd: 0 };
    const client = {
      query: vi.fn().mockResolvedValueOnce(query).mockRejectedValueOnce(new Error('readback unavailable')).mockResolvedValueOnce(resolved),
      preview: vi.fn().mockResolvedValue({
        overpayment_identity: identity, overpayment_version: 2,
        remaining_before_ntd: 900, disposition_amount_ntd: 900, remaining_after_ntd: 0,
        resulting_status: 'offset_applied' as const, disposition_kind: 'offset' as const,
        preview_fingerprint: 'b'.repeat(64),
      }),
      apply: vi.fn().mockResolvedValue({
        overpayment_identity: identity, remaining_after_ntd: 0, status: 'offset_applied' as const,
        preview_fingerprint: 'b'.repeat(64),
      }),
    };
    const anomalyClient = { queryAnomalyDetail: vi.fn().mockResolvedValue(clearedAnomaly) };
    const onResolved = vi.fn().mockResolvedValue({ succeeded: true, originalFingerprintPresent: false });
    render(<GovernmentOverpaymentRecoveryWorkbench overpaymentIdentity={identity} anomalyFingerprint={anomalyFingerprint} anomalyClient={anomalyClient} client={client} onResolved={onResolved} />);
    await screen.findByText('目前狀態：');
    fireEvent.change(screen.getByLabelText('處置證據'), { target: { value: 'readback:11' } });
    fireEvent.change(screen.getByLabelText('人工處置原因'), { target: { value: '重新查詢 owner 根事實' } });
    fireEvent.change(screen.getByLabelText('抵扣標的 31 金額'), { target: { value: '900' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存處置' }));
    await waitFor(() => expect(client.preview).toHaveBeenCalledOnce());
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '確認套用處置' })).not.toBeInTheDocument();
    await screen.findByText(/最新資料或問題清單暫時無法確認/);
    fireEvent.click(screen.getByRole('button', { name: '重新查詢結果' }));
    await waitFor(() => expect(client.apply).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(client.query).toHaveBeenCalledTimes(3));
    expect(onResolved).toHaveBeenCalledTimes(1);
  });

  it('stale Apply 先 GET 最新 owner、清除舊 Preview，且不自動再次 Apply', async () => {
    const freshQuery = { ...query, overpayment_version: 3 };
    const client = {
      query: vi.fn().mockResolvedValueOnce(query).mockResolvedValueOnce(freshQuery),
      preview: vi.fn().mockResolvedValue({
        overpayment_identity: identity, overpayment_version: 2,
        remaining_before_ntd: 900, disposition_amount_ntd: 900, remaining_after_ntd: 0,
        resulting_status: 'offset_applied' as const, disposition_kind: 'offset' as const,
        preview_fingerprint: 'b'.repeat(64),
      }),
      apply: vi.fn().mockRejectedValue(new GovernmentOverpaymentRecoveryError('GOVERNMENT_OVERPAYMENT_PREVIEW_STALE', 'stale')),
    };
    render(<GovernmentOverpaymentRecoveryWorkbench overpaymentIdentity={identity} anomalyFingerprint={anomalyFingerprint} client={client} />);
    await screen.findByText('目前狀態：');
    fireEvent.change(screen.getByLabelText('處置證據'), { target: { value: 'stale-case:11' } });
    fireEvent.change(screen.getByLabelText('人工處置原因'), { target: { value: '重新核對最新版本' } });
    fireEvent.change(screen.getByLabelText('抵扣標的 31 金額'), { target: { value: '900' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存處置' }));
    await waitFor(() => expect(client.preview).toHaveBeenCalledOnce());
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '確認套用處置' })).not.toBeInTheDocument();
    await waitFor(() => expect(client.apply).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(client.query).toHaveBeenCalledTimes(2));
    expect(screen.queryByText(/套用後狀態：抵扣已完成/)).not.toBeInTheDocument();
    expect(screen.getByText(/舊預覽已清除，請重新檢查處置影響/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '儲存處置' })).toBeEnabled();
    expect(client.apply).toHaveBeenCalledTimes(1);
  });

  it('active list refresh 回傳 typed 結果為失敗或仍含原 fingerprint 時不宣告完成', async () => {
    const resolved = { ...query, status: 'offset_applied' as const, remaining_amount_ntd: 0 };
    for (const refresh of [
      { succeeded: false, originalFingerprintPresent: false },
      { succeeded: true, originalFingerprintPresent: true },
    ]) {
      const client = {
        query: vi.fn().mockResolvedValueOnce(query).mockResolvedValueOnce(resolved),
        preview: vi.fn().mockResolvedValue({
          overpayment_identity: identity, overpayment_version: 2,
          remaining_before_ntd: 900, disposition_amount_ntd: 900, remaining_after_ntd: 0,
          resulting_status: 'offset_applied' as const, disposition_kind: 'offset' as const,
          preview_fingerprint: 'b'.repeat(64),
        }),
        apply: vi.fn().mockResolvedValue({
          overpayment_identity: identity, remaining_after_ntd: 0, status: 'offset_applied' as const,
          preview_fingerprint: 'b'.repeat(64),
        }),
      };
      const onResolved = vi.fn().mockResolvedValue(refresh);
      const anomalyClient = { queryAnomalyDetail: vi.fn().mockResolvedValue(clearedAnomaly) };
      const { unmount } = render(<GovernmentOverpaymentRecoveryWorkbench overpaymentIdentity={identity} anomalyFingerprint={anomalyFingerprint} anomalyClient={anomalyClient} client={client} onResolved={onResolved} />);
      await screen.findByText('目前狀態：');
      fireEvent.change(screen.getByLabelText('處置證據'), { target: { value: 'refresh-case:11' } });
      fireEvent.change(screen.getByLabelText('人工處置原因'), { target: { value: '重新核對清單' } });
      fireEvent.change(screen.getByLabelText('抵扣標的 31 金額'), { target: { value: '900' } });
      fireEvent.click(screen.getByRole('button', { name: '儲存處置' }));
      await waitFor(() => expect(client.preview).toHaveBeenCalledOnce());
      expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: '確認套用處置' })).not.toBeInTheDocument();
      await waitFor(() => expect(onResolved).toHaveBeenCalledTimes(1));
      expect(screen.queryByText(/已從最新問題清單解除/)).not.toBeInTheDocument();
      unmount();
    }
  });

  it('keeps technical source data collapsed and maps unexpected errors to a closed message', async () => {
    const client = { query: vi.fn().mockResolvedValue(query), preview: vi.fn(), apply: vi.fn() };
    const { unmount } = render(<GovernmentOverpaymentRecoveryWorkbench overpaymentIdentity={identity} anomalyFingerprint={anomalyFingerprint} client={client} />);
    await screen.findByText('目前狀態：');
    expect(screen.queryByText(/資料版本：2/)).not.toBeInTheDocument();
    expect(screen.queryByText(/finance-import-row:11/)).not.toBeInTheDocument();
    unmount();

    const failed = { query: vi.fn().mockRejectedValue(new Error('raw database host detail')), preview: vi.fn(), apply: vi.fn() };
    render(<GovernmentOverpaymentRecoveryWorkbench overpaymentIdentity={identity} anomalyFingerprint={anomalyFingerprint} client={failed} />);
    expect(await screen.findByRole('alert')).toHaveTextContent('政府溢撥目前無法處理，請稍後再試。');
    expect(screen.queryByText(/raw database host detail/)).not.toBeInTheDocument();
  });
});
