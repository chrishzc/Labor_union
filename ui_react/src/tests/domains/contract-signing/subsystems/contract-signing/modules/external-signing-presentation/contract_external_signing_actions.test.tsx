/**
 * File: contract_external_signing_actions.test.tsx
 * Description: 驗證外部簽約 closed-state UI、單擊儲存最終 PDF、receipt reconciliation 與隱私不變量。
 */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState } from 'react';
import { MatchingPlanSyncNotice } from '../../../../../../../components/MatchingPlanSyncNotice';
import { matchingPlanNeedsAttention, MatchingPlanSyncSchema } from '../../../../../../../api/orders/matching_plan_sync_schemas';
import { OrderTermsQuerySchema, orderTermsMutationClient } from '../../../../../../../api/orders/order_terms_mutation_client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiHttpError, ApiTimeoutError } from '../../../../../../../api/shared/typed_errors';
import { OrderMutationConflictError } from '../../../../../../../api/orders/order_mutation_errors';
import { ContractExternalSigningActions } from '../../../../../../../components/ContractExternalSigningActions';
import { contractExternalSigningClient, type ContractPreparationQuery } from '../../../../../../../api/orders/contract_external_signing_client';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { openContractPrintView, previewContractFields } from '../../../../../../../api/orders/contract_full_preview_client';
import { orderMutationFlowStore } from '../../../../../../../adapters/orders/order_mutation_flow_store';

vi.mock('../../../../../../../api/orders/contract_external_signing_client', async (importOriginal) => {
  const original = await importOriginal<typeof import('../../../../../../../api/orders/contract_external_signing_client')>();
  return {
    ...original,
    contractExternalSigningClient: {
      query: vi.fn(),
      querySignedArchive: vi.fn(),
      querySignedArchiveResult: vi.fn(),
      archiveSignedFiles: vi.fn(),
      getSigningDate: vi.fn(),
      updateSigningDate: vi.fn(),
      uploadSignedArchiveVersion: vi.fn(),
      downloadSignedArchivePdf: vi.fn(),
      recordHandoff: vi.fn(),
      queryLegacyRecovery: vi.fn(),
      previewLegacyRecovery: vi.fn(),
      applyLegacyRecovery: vi.fn(),
      recordStaffCompletionReport: vi.fn(),
      recordClientCompletionReport: vi.fn(),
      stageFinalDocument: vi.fn(),
      previewSignedDocument: vi.fn(),
      getSignedDocumentReturns: vi.fn(),
      downloadSignedPdf: vi.fn(),
      previewFinalDocument: vi.fn(),
      prepareTestingSkip: vi.fn(),
      applyFinalDocument: vi.fn(),
      getReceipt: vi.fn(),
      getFinalDocumentReadback: vi.fn(),
    },
  };
});

vi.mock('../../../../../../../api/orders/contract_full_preview_client', () => ({ previewContractFields: vi.fn(), openContractPrintView: vi.fn() }));

vi.mock('../../../../../../../api/orders/contract_signing_client', () => ({
  contractSigningClient: { query: vi.fn() },
}));

const sessionId = 'ces_1234567890abcdef1234567890abcdef';
const preparing: ContractPreparationQuery = {
  case_no: 'CASE-001', state: 'preparing',
  staff_segments: [{ segment_id: 41, staff_id: 9 }], documents: [],
};
const query = {
  case_no: 'CASE-001',
  session_id: sessionId,
  state: 'client_reported_final_pdf_pending' as const,
  status_version: 5,
  handoff_recorded: true,
  matching_plan_id: 17,
  commitment_id: 44,
  unsigned_documents: [{ scope: 'client' as const, matching_segment_id: null, document_version_id: 32, filename: 'client.pdf', mime_type: 'application/pdf' as const, size_bytes: 20 }, { scope: 'staff' as const, matching_segment_id: 41, document_version_id: 31, filename: 'staff.pdf', mime_type: 'application/pdf' as const, size_bytes: 20 }],
  unsigned_document: {
    document_version_id: 31,
    filename: 'CASE-001-unsigned.pdf',
    mime_type: 'application/pdf' as const,
    size_bytes: 20,
  },
  staff_targets: [{
    matching_segment_id: 41,
    staff_subject_reference: 'STAFF-009',
    document_version_id: 31,
    reported: true,
  }],
  client_target: {
    client_subject_reference: 'CLIENT-001',
    document_version_id: 32,
    reported: true,
  },
};

const recoveryQuery = {
  case_no: query.case_no,
  session_id: query.session_id,
  matching_plan_id: query.matching_plan_id,
  current_document_set_sha256: 'a'.repeat(64),
  commitment_id: query.commitment_id,
  state: query.state,
  status_version: query.status_version,
  targets: [
    {
      scope: 'staff' as const,
      matching_segment_id: 41,
      target_subject_reference: 'STAFF-009',
      current_document_version_id: 31,
      reported: true,
      legacy_document_version_id: 21,
      signing_event_id: 51,
      command_receipt_id: 61,
      legacy_media_sha256: 'b'.repeat(64),
    },
    {
      scope: 'client' as const,
      matching_segment_id: null,
      target_subject_reference: 'CLIENT-001',
      current_document_version_id: 32,
      reported: true,
      legacy_document_version_id: 22,
      signing_event_id: 52,
      command_receipt_id: 62,
      legacy_media_sha256: 'c'.repeat(64),
    },
  ],
};

const completedQuery = {
  ...query,
  state: 'completed' as const,
  status_version: 6,
};

const completedRecoveryQuery = {
  ...recoveryQuery,
  state: 'completed' as const,
  status_version: 6,
};

const staged = {
  scope: 'client' as const, matching_segment_id: null, document_version_id: 32, expected_staging_version: 1,
  staging_id: 'cfs_1234567890abcdef1234567890abcdef',
  filename: 'final-signed.pdf',
  mime_type: 'application/pdf' as const,
  size_bytes: 20,
  expires_at: '2026-08-27T10:00:00Z',
};

const signedPreviews = [
  { ...staged, blockers: [], can_apply: true },
  { ...staged, scope: 'staff' as const, matching_segment_id: 41, document_version_id: 31, staging_id: 'cfs_abcdefabcdefabcdefabcdefabcdefab', blockers: [], can_apply: true },
];
const preview = {
  preview_token: `cp_${'A'.repeat(43)}`,
  session_id: sessionId, expected_status_version: 5,
  documents: signedPreviews.map(({ expires_at: _expiresAt, ...row }) => row),
  blockers: [], can_apply: true as const,
};

const receipt = {
  receipt_id: 'cesr_1234567890abcdef1234567890abcdef',
  command_type: 'apply_final_signed_contract' as const,
  schema_version: 'contract-external-signing-receipt.v1' as const,
  session_id: sessionId,
  outcome_state: 'completed' as const,
  resulting_status_version: 6,
  resulting_state: 'completed' as const,
  matching_segment_id: null,
  final_document_id: 'cfd_1234567890abcdef1234567890abcdef',
  replayed: false,
  applied_at: '2026-08-26T10:00:00Z',
};

const readback = {
  case_no: 'CASE-001',
  session_id: sessionId,
  final_document_id: receipt.final_document_id,
  controlled_file_id: 'cf_1234567890abcdef1234567890abcdef',
  version_number: 1,
  filename: 'final-signed.pdf',
  mime_type: 'application/pdf' as const,
  size_bytes: 20,
  status: 'completed' as const,
  integrity_verified: true as const,
  documents: signedPreviews.map(row => ({ scope: row.scope, matching_segment_id: row.matching_segment_id, document_version_id: row.document_version_id, controlled_file_id: row.scope === 'client' ? 'cf_1234567890abcdef1234567890abcdef' : 'cf_abcdefabcdefabcdefabcdefabcdefab', version_number: 1, filename: row.filename, mime_type: row.mime_type, size_bytes: row.size_bytes })),
  applied_at: '2026-08-26T10:00:00Z',
};

async function prepareSignedReturns() {
  const rows = screen.getAllByRole('article').filter(row => row.getAttribute('aria-label')?.includes('簽回'));
  for (const row of rows) {
    const input = row.querySelector<HTMLInputElement>('input[type=file]')!;
    fireEvent.change(input, { target: { files: fileList(new File(['%PDF-1.7\ncontract\n%%EOF'], 'signed.pdf', { type: 'application/pdf' })) } });
    expect(within(row).getByText('已選擇')).toBeInTheDocument();
  }
  await waitFor(() => expect(screen.getByRole('button', { name: '儲存簽署文件' })).toBeEnabled());
}

async function confirmHandoff() {
  const start = await screen.findByRole('button', { name: '記錄已送交簽署平台' });
  await waitFor(() => expect(start).toBeEnabled());
  fireEvent.click(start);
}

const fileList = (file: File) => ({ 0: file, length: 1, item: (index: number) => index === 0 ? file : null });

function deferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function supersededQuery(caseNo: string) {
  return {
    ...query,
    case_no: caseNo,
    state: 'superseded' as const,
    unsigned_document: { ...query.unsigned_document!, filename: `${caseNo}-unsigned.pdf` },
  };
}

async function assertPrintCancellation(caseRemount: boolean) {
  const pending = deferred<void>();
  vi.mocked(contractExternalSigningClient.query)
    .mockResolvedValueOnce(supersededQuery('115000291'))
    .mockResolvedValueOnce(supersededQuery('115000292'));
  vi.mocked(openContractPrintView).mockReturnValueOnce(pending.promise).mockResolvedValueOnce();
  const { rerender } = render(<ContractExternalSigningActions key={caseRemount ? '115000291' : 'same'} caseNo="115000291" />);
  fireEvent.click(await screen.findByRole('button', { name: /瀏覽器列印 · 月嫂委任契約/ }));
  await waitFor(() => expect(openContractPrintView).toHaveBeenCalledTimes(1));
  const oldSignal = vi.mocked(openContractPrintView).mock.calls[0]![3];
  rerender(<ContractExternalSigningActions key={caseRemount ? '115000292' : 'same'} caseNo="115000292" />);
  await waitFor(() => expect(oldSignal.aborted).toBe(true));
  if (!caseRemount) {
    fireEvent.click(await screen.findByRole('button', { name: /瀏覽器列印 · 月嫂委任契約/ }));
    await waitFor(() => expect(openContractPrintView).toHaveBeenCalledWith('115000292', 'staff', 41, expect.any(AbortSignal)));
  }
  await act(async () => { pending.resolve(); await Promise.resolve(); });
  if (caseRemount) expect(screen.queryByText(/已開啟完整契約列印視窗/)).not.toBeInTheDocument();
  else expect(screen.getAllByText(/已開啟完整契約列印視窗/)).toHaveLength(1);
}

function handoffRecoveryQuery(caseNo: string, statusVersion = 0) {
  return {
    ...recoveryQuery,
    case_no: caseNo,
    state: 'staff_reporting' as const,
    status_version: statusVersion,
    commitment_id: null,
    targets: recoveryQuery.targets.map((target) => ({ ...target, reported: false })),
  };
}

describe('ContractExternalSigningActions', () => {
  it.each(['client', 'staff'] as const)('prints the %s contract without preparing PDFs or sending signing commands', async (scope) => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(openContractPrintView).mockResolvedValue();
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    const title = scope === 'client' ? '客戶服務契約' : '月嫂委任契約';
    fireEvent.click(await screen.findByRole('button', { name: new RegExp(`瀏覽器列印 · ${title}`) }));
    await waitFor(() => expect(openContractPrintView).toHaveBeenCalledWith('CASE-001', scope, scope === 'client' ? null : 41, expect.any(AbortSignal)));
    expect(await screen.findByText(/已開啟完整契約列印視窗/)).toBeInTheDocument();
    expect(contractExternalSigningClient.recordHandoff).not.toHaveBeenCalled();
  });

  it.each(['client', 'staff'] as const)('uses browser printing in the %s contract review dialog without a PDF download button', async (scope) => {
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    const documents = await screen.findByRole('region', { name: '契約文件' });
    await waitFor(() => expect(within(documents).getAllByRole('button', { name: '核對資料' })[0]).toBeEnabled());
    fireEvent.click(within(documents).getAllByRole('button', { name: '核對資料' })[scope === 'client' ? 0 : 1]);
    const dialog = await screen.findByRole('dialog', { name: new RegExp(`核對資料 · ${scope === 'client' ? '客戶服務契約' : '月嫂委任契約'}`) });
    expect(within(dialog).queryByRole('button', { name: /下載 PDF/ })).not.toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: '瀏覽器列印' }));
    await waitFor(() => expect(openContractPrintView).toHaveBeenCalledWith('CASE-001', scope, scope === 'client' ? null : 41, expect.any(AbortSignal)));
  });

  it('blocks handoff on an occupancy conflict before submission', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue({ ...query,
      signing_blockers: ['signing_staff_occupancy_conflict'] });
    const replacement = vi.fn(), dates = vi.fn();
    render(<ContractExternalSigningActions caseNo="CASE-001" onOpenRecommendation={replacement} onOpenServiceDates={dates} />);
    expect(await screen.findByText('目前推薦月嫂的檔期已衝突，正式完成簽約前請更換月嫂或調整服務日期。')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '記錄已送交簽署平台' })).toBeDisabled();
    expect(screen.queryByRole('button', { name: '發送簽署提醒' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '瀏覽器列印 · 客戶服務契約 · 測試客戶' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '更換推薦月嫂' }));
    fireEvent.click(screen.getByRole('button', { name: '調整服務日期' }));
    expect(replacement).toHaveBeenCalledOnce();
    expect(dates).toHaveBeenCalledOnce();
    expect(contractExternalSigningClient.recordHandoff).not.toHaveBeenCalled();
  });
  it('confirms an unbound handoff before PDFs are ready even when readback includes historical notification targets', async () => {
    const before = { ...query, state: 'staff_reporting' as const, status_version: 0, handoff_recorded: false, commitment_id: null, unsigned_document: null, unsigned_documents: [] };
    const after = { ...before, status_version: 1, handoff_recorded: true, handoff_included_reminders: false,
      manual_notification_targets: [{ scope: 'client' as const, subject_reference: 'CLIENT-001' }] };
    vi.mocked(contractExternalSigningClient.query).mockResolvedValueOnce(before).mockResolvedValue(after);
    vi.mocked(contractExternalSigningClient.recordHandoff).mockResolvedValue({ session_id: sessionId, resulting_status_version: 1, replayed: false, handoff_included_reminders: false });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    const record = await screen.findByRole('button', { name: '記錄已送交簽署平台' });
    await waitFor(() => expect(record).toBeEnabled());
    expect(screen.queryByRole('button', { name: '發送簽署提醒' })).not.toBeInTheDocument();
    fireEvent.click(record);
    expect(await screen.findByText('已記錄送交外部簽署平台。')).toBeVisible();
    expect(screen.getByText('交接已記錄')).toBeVisible();
    expect(screen.queryByRole('button', { name: '發送簽署提醒' })).not.toBeInTheDocument();
    expect(contractExternalSigningClient.queryLegacyRecovery).not.toHaveBeenCalled();
    expect(screen.queryByRole('region', { name: '歷史簽回人工修復' })).not.toBeInTheDocument();
  });

  it.each(['signing_staff_occupancy_conflict', 'signing_service_dates_unavailable', 'signing_accepted_plan_required'])(
    'shows %s before a PDF-less handoff can be submitted', async blocker => {
      vi.mocked(contractExternalSigningClient.query).mockResolvedValue({ ...preparing, signing_blockers: [blocker] });
      render(<ContractExternalSigningActions caseNo="CASE-001" />);
      await waitFor(() => expect(screen.getByRole('alert')).toBeVisible());
      expect(screen.getByRole('button', { name: '記錄已送交簽署平台' })).toBeDisabled();
      expect(screen.queryByRole('button', { name: '發送簽署提醒' })).not.toBeInTheDocument();
      expect(contractExternalSigningClient.recordHandoff).not.toHaveBeenCalled();
    },
  );

  it('shows a typed command rejection without claiming that versions changed', async () => {
    const before = {
      ...query, state: 'staff_reporting' as const, status_version: 0,
      handoff_recorded: false, commitment_id: null,
      staff_targets: query.staff_targets.map((target) => ({ ...target, reported: false })),
      client_target: { ...query.client_target, reported: false },
    };
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(before);
    vi.mocked(contractExternalSigningClient.queryLegacyRecovery).mockResolvedValue(handoffRecoveryQuery('CASE-001'));
    vi.mocked(contractExternalSigningClient.recordHandoff).mockRejectedValue(new ApiHttpError(
      409, 'contract_unsigned_pdf_missing', '月嫂 STAFF-009 未簽契約 PDF 尚未備妥。',
    ));
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    await confirmHandoff();
    expect(await screen.findByText('月嫂 STAFF-009 未簽契約 PDF 尚未備妥。')).toBeInTheDocument();
    expect(screen.queryByText('簽約資料已變更，請重新查詢後再檢查影響。')).not.toBeInTheDocument();
  });

  it('reads back a real session that becomes ready after a preparation-mode handoff click', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValueOnce(preparing)
      .mockResolvedValue({ ...query, state: 'staff_reporting', status_version: 1, handoff_recorded: true });
    vi.mocked(contractExternalSigningClient.recordHandoff).mockResolvedValue({ session_id: sessionId,
      resulting_status_version: 1, replayed: false, handoff_included_reminders: false });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    await waitFor(() => expect(screen.getByRole('button', { name: '記錄已送交簽署平台' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '記錄已送交簽署平台' }));
    expect(await screen.findByText('交接已記錄')).toBeVisible();
    expect(screen.queryByText('以原交接操作重新確認')).not.toBeInTheDocument();
  });

  it.each([
    ['client_finance_bootstrap_required', '客戶付款條款'],
    ['payroll_bootstrap_required', '月嫂薪資資料'],
    ['payroll_case_policy_bootstrap_required', '月嫂薪資政策'],
  ])('shows the specific %s reason and links to the existing registry without embedding repair controls', async (code, missing) => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(previewContractFields).mockRejectedValue(new ApiHttpError(409, code, code));
    render(<ContractExternalSigningActions caseNo={query.case_no} />);
    expect(await screen.findByText(`本案尚未建立${missing}，請至客戶名冊核對並補齊。`, { exact: false })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: '前往客戶名冊補齊資料 →' })).toHaveAttribute('href', '#clients?case=CASE-001&from=workbench');
    expect(screen.queryByRole('button', { name: '預覽帳務與排班資料' })).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: '補齊簽約所需帳務資料' })).not.toBeInTheDocument();
    expect(contractExternalSigningClient.query).toHaveBeenCalledTimes(1);
  });

  beforeEach(() => {
    vi.resetAllMocks();
    window.sessionStorage.removeItem('orders:signed-archive:CASE-001');
    vi.mocked(openContractPrintView).mockResolvedValue();
    vi.mocked(previewContractFields).mockImplementation(async (caseNo, scope, segmentId) => ({ case_no: caseNo, scope, assignment_id: null, template_key: scope === 'client' ? 'contract_client_copy' : 'contract_staff_service', template_version: 'a'.repeat(64), owner_fingerprints: {}, field_labels: {}, field_keys: {}, field_values: scope === 'client' ? { B8: '測試客戶', B24: '2026-11-01', D24: '2026-11-10', F24: 10 } as Record<string, string | number> : { C4: `月嫂${segmentId}`, B7: '2026-11-01', D7: '2026-11-10', G7: 10 } as Record<string, string | number>, field_states: {}, warnings: [], blockers: [], preview_fingerprint: 'b'.repeat(64), ready_to_print: true }));
    vi.mocked(contractExternalSigningClient.previewSignedDocument).mockImplementation(async (_caseNo, input) => ({ ...staged, ...input, blockers: [], can_apply: true }));

    orderMutationFlowStore.clearAll();
    sessionClient.setSession('external-signing-test-token', {
      id: 1,
      username: 'external-signing-tester',
      display_name: '外部簽約測試管理員',
      role: 'operator',
      linked_line_user_id: null,
      capabilities: [],
      is_root: false,
      access_control_version: 1,
    });
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(query);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [{ segment_id: 41, staff_id: 9 }], files: null });
    vi.mocked(contractExternalSigningClient.queryLegacyRecovery).mockResolvedValue(recoveryQuery);
    vi.mocked(contractExternalSigningClient.recordHandoff).mockResolvedValue({
      session_id: sessionId,
      resulting_status_version: 1,
      replayed: false,
    });
    vi.mocked(contractExternalSigningClient.stageFinalDocument).mockImplementation(async (_caseNo, _file, _identity, target) => ({ ...staged, ...target, staging_id: target.scope === 'client' ? staged.staging_id : 'cfs_abcdefabcdefabcdefabcdefabcdefab' }));
    vi.mocked(contractExternalSigningClient.previewFinalDocument).mockResolvedValue(preview);
    vi.mocked(contractExternalSigningClient.applyFinalDocument).mockImplementation(async (_caseNo, _input, identity) => ({
      ...receipt,
      receipt_id: identity.receiptId,
    }));
    vi.mocked(contractExternalSigningClient.getFinalDocumentReadback).mockResolvedValue(readback);
  });

  afterEach(() => {
    sessionClient.clearSession();
    act(() => { orderMutationFlowStore.clearAll(); });
  });

  it('aligns stale single-caregiver terms once and reloads the new contract segment before previewing or printing', async () => {
    const stale = MatchingPlanSyncSchema.parse({status:'stale', reason:'舊媒合服務日期需要對齊',
      expected_service_dates:['2026-11-01','2026-11-02'], matching_service_dates:['2026-11-03','2026-11-04'],
      can_align:true, plan_id:8, plan_version:2, matching_segment_id:41});
    const synced = MatchingPlanSyncSchema.parse({...stale, status:'synced', reason:null,
      matching_service_dates:stale.expected_service_dates, can_align:false, plan_id:9, plan_version:3, matching_segment_id:42});
    const initial = OrderTermsQuerySchema.parse({case_no:'CASE-001', order_version:4,
      scheduling_version:1, scheduling_generation:0, client_finance_version:null, payroll_version:null, service_data_locked:false,
      terms:{planned_start_date:'2026-11-01', service_days:2, service_hours_per_day:8, requires_cooking:null,
        floor_fee_ntd:0, service_time:{start_time:'08:00:00',end_time:'16:00:00',end_day_offset:0}}, matching_plan_sync:stale});
    const readback = {...initial, matching_plan_sync:{...synced,status:'unchanged' as const}};
    vi.mocked(contractExternalSigningClient.query).mockResolvedValueOnce(preparing)
      .mockResolvedValue({...preparing, staff_segments:[{segment_id:42,staff_id:9}]});
    vi.mocked(openContractPrintView).mockResolvedValue();
    const submit = vi.spyOn(orderTermsMutationClient, 'syncMatchingPlan').mockResolvedValue(synced);
    vi.spyOn(orderTermsMutationClient, 'query').mockResolvedValue(readback);
    function Harness() {
      const [facts, setFacts] = useState(initial);
      const [revision, setRevision] = useState(0);
      return <>
        <MatchingPlanSyncNotice caseNo={facts.case_no} orderVersion={facts.order_version} sync={facts.matching_plan_sync}
          onOpenMatching={()=>undefined} onRefreshed={observed=>{setFacts(observed);setRevision(value=>value+1);}} />
        <ContractExternalSigningActions caseNo={facts.case_no} revision={revision} matchingPlanBlocked={matchingPlanNeedsAttention(facts.matching_plan_sync)} />
      </>;
    }
    render(<Harness/>);
    const banner = screen.getByRole('alert', {name:'媒合方案日期同步'});
    expect(banner).toHaveTextContent('2026-11-01 ～ 2026-11-02');
    expect(banner).toHaveTextContent('2026-11-03 ～ 2026-11-04');
    const documents = screen.getByRole('region', {name:'契約文件'});
    await waitFor(()=>expect(contractExternalSigningClient.query).toHaveBeenCalledTimes(1));
    expect(within(documents).getAllByRole('button',{name:'核對資料'})[0]).toBeDisabled();
    expect(previewContractFields).not.toHaveBeenCalledWith('CASE-001','staff',41,expect.any(AbortSignal));
    expect(within(banner).getByRole('button',{name:'一鍵對齊媒合方案區段'})).toHaveClass('btn-primary-action');
    expect(within(banner).getByRole('button',{name:'前往調整媒合方案'})).toHaveClass('order-secondary-action');
    fireEvent.click(within(banner).getByRole('button',{name:'一鍵對齊媒合方案區段'}));
    await waitFor(()=>expect(submit).toHaveBeenCalledWith('CASE-001',
      {expected_order_version:4,expected_plan_id:8,expected_plan_version:2},expect.objectContaining({idempotencyKey:expect.stringMatching(/^[a-f0-9-]{36}$/i)})));
    await screen.findByText(/已同步更新媒合方案區段至/);
    await waitFor(()=>expect(previewContractFields).toHaveBeenCalledWith('CASE-001','staff',42,expect.any(AbortSignal)));
    expect(previewContractFields).not.toHaveBeenCalledWith('CASE-001','staff',41,expect.any(AbortSignal));
    const staffPrint = await within(documents).findByRole('button',{name:/瀏覽器列印 · 月嫂委任契約/});
    await waitFor(()=>expect(staffPrint).toBeEnabled());
    fireEvent.click(staffPrint);
    await waitFor(()=>expect(openContractPrintView).toHaveBeenCalledWith('CASE-001','staff',42,expect.any(AbortSignal)));
    expect(submit).toHaveBeenCalledTimes(1);
  });

  const actionableSync = MatchingPlanSyncSchema.parse({status:'stale', reason:'舊媒合服務日期需要對齊',
    expected_service_dates:['2026-11-01'],matching_service_dates:['2026-11-02'],can_align:true,
    plan_id:8,plan_version:2,matching_segment_id:41});
  const actionableTerms = OrderTermsQuerySchema.parse({case_no:'CASE-001',order_version:4,
    scheduling_version:1,scheduling_generation:0,client_finance_version:null,payroll_version:null,service_data_locked:false,
    terms:{planned_start_date:'2026-11-01',service_days:1,service_hours_per_day:8,requires_cooking:null,
      floor_fee_ntd:0,service_time:{start_time:'08:00:00',end_time:'16:00:00',end_day_offset:0}},
    matching_plan_sync:actionableSync});
  const alignButton = () => screen.getByRole('button',{name:'一鍵對齊媒合方案區段'});

  it.each(['manual_required','conflict','unchanged'] as const)('uses a new operation key after a definite %s result', async status => {
    const result = {...actionableSync,status,can_align:false,reason:'本輪未寫入'};
    const submit = vi.spyOn(orderTermsMutationClient,'syncMatchingPlan').mockResolvedValue(result);
    const read = vi.spyOn(orderTermsMutationClient,'query').mockResolvedValue(actionableTerms);
    const observed = vi.fn();
    try {
      render(<MatchingPlanSyncNotice caseNo="CASE-001" orderVersion={4} sync={actionableSync}
        onOpenMatching={vi.fn()} onRefreshed={observed}/>);
      fireEvent.click(alignButton());
      await waitFor(()=>expect(observed).toHaveBeenCalledTimes(1));
      await waitFor(()=>expect(alignButton()).toBeEnabled());
      fireEvent.click(alignButton());
      await waitFor(()=>expect(observed).toHaveBeenCalledTimes(2));
      const [first,second] = submit.mock.calls.map(call=>call[2].idempotencyKey);
      expect(first).toMatch(/^[a-f0-9-]{36}$/i);
      expect(second).toMatch(/^[a-f0-9-]{36}$/i);
      expect(second).not.toBe(first);
    } finally { submit.mockRestore(); read.mockRestore(); }
  });

  it('does not permit another alignment from stale pre-apply facts when the current result blocks it', () => {
    render(<MatchingPlanSyncNotice caseNo="CASE-001" orderVersion={4} sync={actionableSync}
      applyResult={{...actionableSync,status:'manual_required',requires_date_reconfirmation:true,can_align:false}}
      onOpenMatching={vi.fn()} onRefreshed={vi.fn()}/>);
    expect(screen.queryByRole('button',{name:'一鍵對齊媒合方案區段'})).not.toBeInTheDocument();
    expect(screen.getByText('服務日期需要重新確認')).toBeInTheDocument();
  });

  it('reuses an unconfirmed operation key until a definite rejection, then begins a new operation', async () => {
    const submit = vi.spyOn(orderTermsMutationClient,'syncMatchingPlan')
      .mockRejectedValueOnce(new ApiTimeoutError(1000))
      .mockRejectedValueOnce(new OrderMutationConflictError({code:'transient_claim',message:'暫未確認',retryable:true}))
      .mockRejectedValueOnce(new OrderMutationConflictError({code:'matching_plan_sync_idempotency_conflict',message:'已拒絕'}))
      .mockRejectedValueOnce(new ApiTimeoutError(1000));
    try {
      render(<MatchingPlanSyncNotice caseNo="CASE-001" orderVersion={4} sync={actionableSync}
        onOpenMatching={vi.fn()} onRefreshed={vi.fn()}/>);
      for (let round=1; round<=4; round++) {
        fireEvent.click(alignButton());
        await waitFor(()=>expect(submit).toHaveBeenCalledTimes(round));
        await waitFor(()=>expect(alignButton()).toBeEnabled());
      }
      const [first,second,third,fourth] = submit.mock.calls.map(call=>call[2].idempotencyKey);
      expect(first).toMatch(/^[a-f0-9-]{36}$/i);
      expect(second).toBe(first);
      expect(third).toBe(first);
      expect(fourth).not.toBe(first);
    } finally { submit.mockRestore(); }
  });

  it('discards an old-scope request without blocking or overwriting a new-scope retry', async () => {
    const previous = deferred<typeof actionableSync>();
    const pending = deferred<typeof actionableSync>();
    const submit = vi.spyOn(orderTermsMutationClient,'syncMatchingPlan')
      .mockReturnValueOnce(previous.promise).mockReturnValueOnce(pending.promise)
      .mockRejectedValueOnce(new ApiTimeoutError(1000));
    const read = vi.spyOn(orderTermsMutationClient,'query');
    const onBusyChange = vi.fn(), observed = vi.fn(), open = vi.fn();
    try {
      const {rerender} = render(<MatchingPlanSyncNotice caseNo="CASE-001" orderVersion={4} sync={actionableSync}
        onOpenMatching={open} onRefreshed={observed} onBusyChange={onBusyChange}/>);
      fireEvent.click(alignButton());
      await waitFor(()=>expect(submit).toHaveBeenCalledTimes(1));
      rerender(<MatchingPlanSyncNotice caseNo="CASE-001" orderVersion={5} sync={actionableSync}
        onOpenMatching={open} onRefreshed={observed} onBusyChange={onBusyChange}/>);
      await waitFor(()=>expect(alignButton()).toBeEnabled());
      fireEvent.click(alignButton());
      await waitFor(()=>expect(submit).toHaveBeenCalledTimes(2));
      expect(submit.mock.calls[0][2].signal?.aborted).toBe(true);
      expect(submit.mock.calls[1][2].idempotencyKey).not.toBe(submit.mock.calls[0][2].idempotencyKey);
      const before = onBusyChange.mock.calls.length;
      await act(async()=>{previous.resolve({...actionableSync,status:'synced'});});
      expect(observed).not.toHaveBeenCalled();
      expect(read).not.toHaveBeenCalled();
      expect(onBusyChange.mock.calls.length).toBe(before);
      expect(screen.getByRole('button',{name:'正在對齊媒合方案…'})).toBeDisabled();
      await act(async()=>{pending.reject(new ApiTimeoutError(1000));});
      fireEvent.click(alignButton());
      await waitFor(()=>expect(submit).toHaveBeenCalledTimes(3));
      expect(submit.mock.calls[2][2].idempotencyKey).toBe(submit.mock.calls[1][2].idempotencyKey);
    } finally { submit.mockRestore(); read.mockRestore(); }
  });

  it('reads back a known successful result without resubmitting when the query times out', async () => {
    const synced = {...actionableSync,status:'synced' as const,reason:null,can_align:false,
      matching_service_dates:actionableSync.expected_service_dates,plan_id:9,plan_version:3,matching_segment_id:42};
    const submit=vi.spyOn(orderTermsMutationClient,'syncMatchingPlan').mockResolvedValue(synced);
    const read=vi.spyOn(orderTermsMutationClient,'query').mockRejectedValueOnce(new ApiTimeoutError(1000))
      .mockResolvedValueOnce({...actionableTerms,matching_plan_sync:{...synced,status:'unchanged'}});
    const observed = vi.fn();
    try {
      render(<MatchingPlanSyncNotice caseNo="CASE-001" orderVersion={4} sync={actionableSync}
        onOpenMatching={vi.fn()} onRefreshed={observed}/>);
      fireEvent.click(alignButton());
      const retry = await screen.findByRole('button',{name:'重新讀取媒合方案'});
      expect(screen.queryByRole('button',{name:'一鍵對齊媒合方案區段'})).not.toBeInTheDocument();
      fireEvent.click(retry);
      await waitFor(()=>expect(observed).toHaveBeenCalledTimes(1));
      expect(submit).toHaveBeenCalledTimes(1);
      expect(read).toHaveBeenCalledTimes(2);
    } finally {submit.mockRestore();read.mockRestore();}
  });

  it('never carries an unconfirmed operation identity into a new authenticated session', async () => {
    const submit=vi.spyOn(orderTermsMutationClient,'syncMatchingPlan').mockRejectedValue(new ApiTimeoutError(1000));
    try {
      render(<MatchingPlanSyncNotice caseNo="CASE-001" orderVersion={4} sync={actionableSync}
        onOpenMatching={vi.fn()} onRefreshed={vi.fn()}/>);
      fireEvent.click(alignButton());
      await waitFor(()=>expect(submit).toHaveBeenCalledTimes(1));
      await waitFor(()=>expect(alignButton()).toBeEnabled());
      act(()=>sessionClient.setSession('another-actor-token',{...sessionClient.getUser()!,id:2,username:'another-actor'}));
      fireEvent.click(alignButton());
      await waitFor(()=>expect(submit).toHaveBeenCalledTimes(2));
      expect(submit.mock.calls[1][2].idempotencyKey).not.toBe(submit.mock.calls[0][2].idempotencyKey);
    } finally { submit.mockRestore(); }
  });

  it.each(['manual_required','conflict'] as const)('shows the %s reason and navigates without invoking automatic alignment', status=>{
    const open = vi.fn(), submit = vi.spyOn(orderTermsMutationClient,'syncMatchingPlan');
    const sync = MatchingPlanSyncSchema.parse({status, reason:status==='conflict'?'月嫂新日期已有檔期':'多月嫂須人工分配區段',
      expected_service_dates:['2026-11-01'],matching_service_dates:['2026-11-02'],can_align:false,
      plan_id:8,plan_version:2,matching_segment_id:null});
    render(<MatchingPlanSyncNotice caseNo="CASE-001" orderVersion={4} sync={sync} onOpenMatching={open} onRefreshed={()=>undefined}/>);
    expect(screen.getByRole('alert',{name:'媒合方案日期同步'})).toHaveTextContent(sync.reason!);
    expect(screen.queryByRole('button',{name:'一鍵對齊媒合方案區段'})).not.toBeInTheDocument();
    expect(screen.getByRole('button',{name:'前往調整媒合方案'})).toHaveClass('btn-primary-action');
    fireEvent.click(screen.getByRole('button',{name:'前往調整媒合方案'}));
    expect(open).toHaveBeenCalledTimes(1);
    expect(submit).not.toHaveBeenCalled();
  });

  it('aborts a pending print when the case is remounted', async () => {
    await assertPrintCancellation(true);
  });

  it('keeps the new case print notice when the prior case completes late', async () => {
    await assertPrintCancellation(false);
  });

  it('offers browser printing as the output for every staff and client target', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue({ ...query,
      staff_targets: [...query.staff_targets, { ...query.staff_targets[0], matching_segment_id: 42, staff_subject_reference: 'STAFF-010', document_version_id: 33 }],
    });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    for (const [label, scope, segment] of [
      ['月嫂委任契約 · 未設定 月嫂41', 'staff', 41],
      ['月嫂委任契約 · 未設定 月嫂42', 'staff', 42],
      ['客戶服務契約 · 測試客戶', 'client', null],
    ] as const) {
      const button = await screen.findByRole('button', { name: `瀏覽器列印 · ${label}` });
      await waitFor(() => expect(button).toBeEnabled());
      fireEvent.click(button);
      await waitFor(() => expect(openContractPrintView).toHaveBeenCalledWith('CASE-001', scope, segment, expect.any(AbortSignal)));
    }
    expect(openContractPrintView).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole('button', { name: /下載 PDF/ })).not.toBeInTheDocument();
  });



  it('prints current staff data even when the signing session has no stored unsigned PDF', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue({ ...query, unsigned_document: null, unsigned_documents: [] });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    fireEvent.click(await screen.findByRole('button', { name: /瀏覽器列印 · 月嫂委任契約/ }));
    await waitFor(() => expect(openContractPrintView).toHaveBeenCalledWith('CASE-001', 'staff', 41, expect.any(AbortSignal)));
  });



  it('explains absent staff targets while keeping the client print available', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValueOnce({ ...preparing, staff_segments: [] });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    expect(await screen.findByText('目前尚未選定可列印契約的月嫂，請先建立推薦方案。')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /瀏覽器列印 · 客戶服務契約/ })).toBeEnabled();
    expect(screen.queryByRole('button', { name: /下載 PDF/ })).not.toBeInTheDocument();
  });


  it('keeps every staff print available before the signing session is complete', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue({ ...preparing,
      staff_segments: [{ segment_id: 41, staff_id: 9 }, { segment_id: 42, staff_id: 10 }],
    });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    fireEvent.click(await screen.findByRole('button', { name: '瀏覽器列印 · 月嫂委任契約 · 未設定 月嫂41' }));
    await waitFor(() => expect(openContractPrintView).toHaveBeenCalledWith('CASE-001', 'staff', 41, expect.any(AbortSignal)));
    expect(screen.getByRole('button', { name: '瀏覽器列印 · 月嫂委任契約 · 未設定 月嫂42' })).toBeEnabled();
  });

  it('shows browser printing and no regeneration or direct PDF download action', async () => {
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    const print = await screen.findByRole('button', { name: '瀏覽器列印 · 客戶服務契約 · 測試客戶' });
    expect(screen.queryByRole('button', { name: /重新產生|下載 PDF/ })).not.toBeInTheDocument();
    fireEvent.click(print);
    await waitFor(() => expect(openContractPrintView).toHaveBeenCalledWith('CASE-001', 'client', null, expect.any(AbortSignal)));
  });

  it('allows repeated browser printing for a client contract already reported signed', async () => {
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    const button = await screen.findByRole('button', { name: '瀏覽器列印 · 客戶服務契約 · 測試客戶' });
    for (let count = 1; count <= 2; count += 1) {
      await waitFor(() => expect(button).toBeEnabled());
      fireEvent.click(button);
      await waitFor(() => expect(openContractPrintView).toHaveBeenCalledTimes(count));
    }
  });

  it('records another handoff for a completed contract without changing its version', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(completedQuery);
    vi.mocked(contractExternalSigningClient.recordHandoff).mockResolvedValue({
      session_id: sessionId, resulting_status_version: completedQuery.status_version, replayed: false,
      handoff_included_reminders: false,
    });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    await confirmHandoff();
    expect(await screen.findByText('已記錄送交外部簽署平台。')).toBeInTheDocument();
    expect(screen.queryByText(/尚未發送簽署提醒/)).not.toBeInTheDocument();
    expect(contractExternalSigningClient.recordHandoff).toHaveBeenCalledWith('CASE-001', 6, expect.any(Object));
    expect(screen.getByRole('button', { name: '記錄已送交簽署平台' })).toBeEnabled();
    expect(contractExternalSigningClient.applyFinalDocument).not.toHaveBeenCalled();
  });







  it('refreshes the current contract segment when the recommendation changes in the same case', async () => {
    vi.mocked(contractExternalSigningClient.query)
      .mockResolvedValueOnce(preparing)
      .mockResolvedValueOnce({ ...preparing, staff_segments: [{ segment_id: 42, staff_id: 10 }] });
    vi.mocked(contractExternalSigningClient.querySignedArchive)
      .mockResolvedValueOnce({ staff_segments: [{ segment_id: 41, staff_id: 9 }], files: null })
      .mockResolvedValue({ staff_segments: [{ segment_id: 42, staff_id: 10 }], files: null });
    const { rerender } = render(<ContractExternalSigningActions caseNo="CASE-001" revision={0} />);
    await screen.findByRole('button', { name: '瀏覽器列印 · 月嫂委任契約 · 未設定 月嫂41' });
    expect(await screen.findByLabelText(/月嫂41 委任契約 PDF/)).toBeEnabled();
    rerender(<ContractExternalSigningActions caseNo="CASE-001" revision={1} />);
    expect(await screen.findByRole('button', { name: '瀏覽器列印 · 月嫂委任契約 · 未設定 月嫂42' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: '瀏覽器列印 · 月嫂委任契約 · 未設定 月嫂41' })).not.toBeInTheDocument();
    expect(await screen.findByLabelText(/月嫂42 委任契約 PDF/)).toBeEnabled();
    expect(screen.queryByLabelText(/月嫂41 委任契約 PDF/)).not.toBeInTheDocument();
  });

  it('explains the missing current plan without requiring customer acceptance', async () => {
    vi.mocked(contractExternalSigningClient.query).mockRejectedValueOnce(new ApiHttpError(409, 'external_signing_accepted_plan_required', 'plan required'));
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    expect(await screen.findByRole('alert')).toHaveTextContent('目前尚無可投影契約的有效配對方案。');
    expect(screen.getByRole('button', { name: /瀏覽器列印 · 客戶服務契約/ })).toBeEnabled();
  });

  it('hides testing skip unless the backend grants the local testing capability', async () => {
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    expect(await screen.findByLabelText('客戶服務契約 PDF')).toBeEnabled();
    expect(screen.queryByText('測試模式 · 跳過文件回收')).not.toBeInTheDocument();
  });

  it('skips collection with test placeholders and explicit test confirmation, then reads back test completion', async () => {
    const testingQuery = { ...query, testing_skip_allowed: true };
    const testDocuments = preview.documents.map(row => ({ ...row, filename: `TEST-ONLY-${row.scope}.pdf` }));
    vi.mocked(contractExternalSigningClient.query).mockResolvedValueOnce(testingQuery).mockResolvedValue({ ...completedQuery, testing_skip_allowed: true });
    vi.mocked(contractExternalSigningClient.prepareTestingSkip).mockResolvedValue({ ...preview, documents: testDocuments });
    vi.mocked(contractExternalSigningClient.getFinalDocumentReadback).mockResolvedValue({ ...readback, filename: 'TEST-ONLY-client.pdf', documents: readback.documents.map(row => ({ ...row, filename: `TEST-ONLY-${row.scope}.pdf` })) });
    const onCommitted = vi.fn();
    render(<ContractExternalSigningActions caseNo="CASE-001" onCommitted={onCommitted} />);
    await screen.findByText('測試模式 · 跳過文件回收');
    fireEvent.click(screen.getByText('測試模式 · 跳過文件回收'));
    const skip = await screen.findByRole('button', { name: '測試用：跳過文件回收' });
    await act(async () => { fireEvent.click(skip); });
    await waitFor(() => expect(onCommitted).toHaveBeenCalledTimes(1));
    expect(contractExternalSigningClient.applyFinalDocument).toHaveBeenCalledWith('CASE-001', expect.objectContaining({ signatures_confirmed: false, testing_skip_confirmed: true }), expect.any(Object));
    expect(contractExternalSigningClient.stageFinalDocument).not.toHaveBeenCalled();
    expect(await screen.findByText('測試簽約已完成')).toBeVisible();
    expect(screen.queryByText('客戶服務契約與所有月嫂委任契約已分別回收，並確認簽署完整。')).not.toBeInTheDocument();
  });

  it.each([
    [422, 'contract_external_signing_input_invalid', 'contract_identity_already_recorded', '本案已有另一份契約的簽約紀錄，本次文件不能覆蓋原契約。'],
    [409, 'official_service_dates_incomplete', 'official_service_dates_incomplete', '本案服務日期與約定服務天數不一致，請先核對服務期間與休假日。'],
    [422, 'contract_external_signing_input_invalid', '每日服務時段尚未保存。', '每日服務時段尚未保存。'],
  ] as const)('keeps selected test files and shows the actual completion rejection for %s %s %s', async (status, code, message, reason) => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue({ ...query, testing_skip_allowed: true });
    vi.mocked(contractExternalSigningClient.prepareTestingSkip).mockResolvedValue({
      ...preview, documents: preview.documents.map(row => ({ ...row, filename: `TEST-ONLY-${row.scope}.pdf` })),
    });
    vi.mocked(contractExternalSigningClient.applyFinalDocument).mockRejectedValue(new ApiHttpError(status, code, message));
    const onCommitted = vi.fn();
    render(<ContractExternalSigningActions caseNo="CASE-001" onCommitted={onCommitted} />);
    const skip = await screen.findByRole('button', { name: '測試用：跳過文件回收' });
    await act(async () => { fireEvent.click(skip); });
    expect(await screen.findByRole('alert')).toHaveTextContent(reason);
    expect(screen.getByText('TEST-ONLY-client.pdf')).toBeInTheDocument();
    expect(screen.getByText('TEST-ONLY-staff.pdf')).toBeInTheDocument();
    expect(screen.getByLabelText('客戶服務契約 PDF')).toBeEnabled();
    expect(onCommitted).not.toHaveBeenCalled();
    expect(contractExternalSigningClient.applyFinalDocument).toHaveBeenCalledTimes(1);
    expect(contractExternalSigningClient.applyFinalDocument).toHaveBeenCalledWith('CASE-001', expect.objectContaining({ testing_skip_confirmed: true, signatures_confirmed: false }), expect.any(Object));
  });

  it('opens direct upload without reading unfinished legacy staged documents', async () => {
    vi.mocked(contractExternalSigningClient.getSignedDocumentReturns).mockRejectedValue(new Error('old version mismatch'));
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    expect(await screen.findByLabelText('客戶服務契約 PDF')).toBeEnabled();
    await screen.findByRole('button', { name: /瀏覽器列印 · 月嫂委任契約/ });
    expect(contractExternalSigningClient.getSignedDocumentReturns).not.toHaveBeenCalled();
    expect(screen.queryByText(/old version mismatch/)).not.toBeInTheDocument();
  });

  it('archives directly with no session, handoff, unsigned version, or ready scheduling', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue({
      ...preparing, signing_blockers: ['signing_accepted_plan_required', 'signing_staff_occupancy_conflict'],
    });
    vi.mocked(contractExternalSigningClient.archiveSignedFiles).mockResolvedValue([
      { target: 'client', filename: 'customer.pdf', file_id: 'cf_' + 'a'.repeat(32) },
      { target: 'staff:41', filename: 'staff.pdf', file_id: 'cf_' + 'b'.repeat(32) },
    ]);
    const onCommitted = vi.fn();
    render(<ContractExternalSigningActions caseNo="CASE-001" onCommitted={onCommitted} />);
    await screen.findByLabelText('客戶服務契約 PDF');
    expect(screen.getByRole('button', { name: '儲存簽署文件' })).toBeDisabled();
    await prepareSignedReturns();
    fireEvent.click(screen.getByRole('button', { name: '儲存簽署文件' }));
    expect(await screen.findByText('簽約已完成')).toBeVisible();
    expect(screen.getByText('customer.pdf')).toBeVisible();
    expect(onCommitted).toHaveBeenCalledOnce();
    expect(contractExternalSigningClient.archiveSignedFiles).toHaveBeenCalledWith('CASE-001', expect.any(File),
      [{ segmentId: 41, file: expect.any(File) }], expect.any(Object));
    expect(contractExternalSigningClient.recordHandoff).not.toHaveBeenCalled();
    expect(contractExternalSigningClient.previewFinalDocument).not.toHaveBeenCalled();
  });

  it('keeps an absent or interrupted original result unresolved even with an unrelated archive', async () => {
    const unrelated = [{ target: 'client', filename: 'unrelated.pdf', file_id: 'cf_' + 'b'.repeat(32) }];
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive)
      .mockResolvedValueOnce({ staff_segments: [], files: null })
      .mockResolvedValue({ staff_segments: [], files: unrelated });
    vi.mocked(contractExternalSigningClient.archiveSignedFiles).mockRejectedValueOnce(new ApiTimeoutError(10000));
    vi.mocked(contractExternalSigningClient.querySignedArchiveResult)
      .mockImplementationOnce(async (case_no, idempotency_key) => ({ case_no, idempotency_key, state: 'unresolved' }))
      .mockRejectedValueOnce(new ApiTimeoutError(10000));
    const first = render(<ContractExternalSigningActions caseNo="CASE-001" />);
    await screen.findByLabelText('客戶服務契約 PDF');
    await prepareSignedReturns();
    fireEvent.click(screen.getByRole('button', { name: '儲存簽署文件' }));
    await screen.findByRole('button', { name: '重新確認歸檔結果' });
    first.unmount();

    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(completedQuery);
    const onCommitted = vi.fn();
    render(<ContractExternalSigningActions caseNo="CASE-001" onCommitted={onCommitted} />);
    const confirm = await screen.findByRole('button', { name: '重新確認歸檔結果' });
    expect(screen.getByText('本次歸檔結果尚未確認，請重新查詢原操作。')).toBeVisible();
    fireEvent.click(confirm);
    expect(await screen.findByText(/連線暫時中斷/)).toBeVisible();
    const [[, , , identity]] = vi.mocked(contractExternalSigningClient.archiveSignedFiles).mock.calls;
    expect(contractExternalSigningClient.querySignedArchiveResult).toHaveBeenCalledTimes(2);
    expect(contractExternalSigningClient.querySignedArchiveResult).toHaveBeenLastCalledWith('CASE-001', identity.idempotencyKey, expect.any(AbortSignal));
    expect(contractExternalSigningClient.querySignedArchive).toHaveBeenCalledTimes(1);
    expect(contractExternalSigningClient.archiveSignedFiles).toHaveBeenCalledOnce();
    expect(screen.queryByText('unrelated.pdf')).not.toBeInTheDocument();
    expect(screen.queryByText('簽約已完成')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('客戶服務契約 PDF')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '儲存簽署文件' })).not.toBeInTheDocument();
    expect(onCommitted).not.toHaveBeenCalled();
  });

  it('reads completed separate files without reopening historical signing recovery', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValueOnce(completedQuery);
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    const returns = screen.getByRole('region', { name: '回收簽署文件' });
    expect(await within(returns).findByRole('region', { name: '契約完成' })).toBeVisible();
    expect(screen.getByText(/雙方在群組自行協調，由月嫂提交開始日/)).toBeInTheDocument();
    expect(screen.queryByText(/雙方確認與訂金鎖狀態/)).not.toBeInTheDocument();
    expect(within(returns).getAllByRole('listitem')).toHaveLength(2);
    expect(within(returns).queryByRole('button', { name: '查看已簽文件' })).not.toBeInTheDocument();
    expect(contractExternalSigningClient.queryLegacyRecovery).not.toHaveBeenCalled();
    expect(screen.queryByText(/歷史簽回資料暫時無法查詢/)).not.toBeInTheDocument();
  });

  it('fails closed when the initial completed readback belongs to another case', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValueOnce(completedQuery);
    vi.mocked(contractExternalSigningClient.queryLegacyRecovery).mockResolvedValueOnce(completedRecoveryQuery);
    vi.mocked(contractExternalSigningClient.getFinalDocumentReadback).mockResolvedValueOnce({
      ...readback,
      case_no: 'OTHER-CASE',
    });

    render(<ContractExternalSigningActions caseNo="CASE-001" />);

    expect(await screen.findByRole('alert')).toHaveTextContent(/案件識別不一致/);
    expect(screen.queryByText(/最終 PDF 第 1 版已確認完成/)).not.toBeInTheDocument();
  });

  it('fails closed when the initial completed readback belongs to another signing session', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValueOnce(completedQuery);
    vi.mocked(contractExternalSigningClient.queryLegacyRecovery).mockResolvedValueOnce(completedRecoveryQuery);
    vi.mocked(contractExternalSigningClient.getFinalDocumentReadback).mockResolvedValueOnce({
      ...readback,
      session_id: 'ces_abcdefabcdefabcdefabcdefabcdefab',
    });

    render(<ContractExternalSigningActions caseNo="CASE-001" />);

    expect(await screen.findByRole('alert')).toHaveTextContent(/與目前簽約工作不一致/);
    expect(screen.queryByText(/最終 PDF 第 1 版已確認完成/)).not.toBeInTheDocument();
  });

  it('does not treat a preparation projection as confirmation of a received handoff receipt', async () => {
    const beforeHandoff = {
      ...query, state: 'staff_reporting' as const, status_version: 0,
      handoff_recorded: false, commitment_id: null,
      staff_targets: query.staff_targets.map((target) => ({ ...target, reported: false })),
      client_target: { ...query.client_target, reported: false },
    };
    vi.mocked(contractExternalSigningClient.query)
      .mockResolvedValueOnce(beforeHandoff).mockResolvedValueOnce(preparing);
    vi.mocked(contractExternalSigningClient.queryLegacyRecovery).mockResolvedValueOnce(handoffRecoveryQuery('CASE-001'));
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    await confirmHandoff();
    await waitFor(() => expect(orderMutationFlowStore.getExternalSigningHandoff('CASE-001')?.status).toBe('observation_failed'));
    const returns = screen.getByRole('region', { name: '回收簽署文件' });
    expect(returns).toBeVisible();
    expect(await within(returns).findByRole('button', { name: '儲存簽署文件' })).toBeDisabled();
    expect(contractExternalSigningClient.recordHandoff).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: '重新讀取交接狀態' })).toBeEnabled();
  });

  it('reuses the original handoff identity after an outcome-unknown timeout', async () => {
    const beforeHandoff = handoffRecoveryQuery('CASE-001');
    const afterHandoff = { ...beforeHandoff, status_version: 1, handoff_recorded: true };
    vi.mocked(contractExternalSigningClient.query)
      .mockResolvedValueOnce({
        ...query,
        state: 'staff_reporting',
        status_version: 0,
        handoff_recorded: false,
        commitment_id: null,
        staff_targets: [{ ...query.staff_targets[0], reported: false }],
        client_target: { ...query.client_target, reported: false },
      })
      .mockResolvedValueOnce({
        ...query,
        state: 'staff_reporting',
        status_version: 1,
        handoff_recorded: true,
        commitment_id: null,
        staff_targets: [{ ...query.staff_targets[0], reported: false }],
        client_target: { ...query.client_target, reported: false },
      });
    vi.mocked(contractExternalSigningClient.queryLegacyRecovery)
      .mockResolvedValueOnce(beforeHandoff)
      .mockResolvedValueOnce(afterHandoff);
    vi.mocked(contractExternalSigningClient.recordHandoff)
      .mockRejectedValueOnce(new ApiTimeoutError(10000))
      .mockResolvedValueOnce({ session_id: sessionId, resulting_status_version: 1, replayed: true });

    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    await confirmHandoff();
    fireEvent.click(await screen.findByRole('button', { name: '以原交接操作重新確認' }));

    expect(await screen.findByLabelText('客戶服務契約 PDF')).toBeEnabled();
    expect(contractExternalSigningClient.recordHandoff).toHaveBeenCalledTimes(2);
    expect(vi.mocked(contractExternalSigningClient.recordHandoff).mock.calls[1]?.[2]).toEqual(
      vi.mocked(contractExternalSigningClient.recordHandoff).mock.calls[0]?.[2],
    );
  });

  it('keeps individual completion reports out of the primary signing flow', async () => {
    const current = {
      ...query,
      state: 'staff_reporting' as const,
      status_version: 2,
      commitment_id: null,
      staff_targets: [{ ...query.staff_targets[0], reported: false }],
      client_target: { ...query.client_target, reported: false },
    };
    vi.mocked(contractExternalSigningClient.query).mockResolvedValueOnce(current);
    vi.mocked(contractExternalSigningClient.queryLegacyRecovery).mockResolvedValueOnce({
      ...recoveryQuery,
      state: current.state,
      status_version: current.status_version,
      commitment_id: null,
      targets: [
        { ...recoveryQuery.targets[0], reported: false, legacy_document_version_id: null, signing_event_id: null, command_receipt_id: null, legacy_media_sha256: null },
        { ...recoveryQuery.targets[1], reported: false },
      ],
    });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    await waitFor(() => expect(screen.getByRole('button', { name: '瀏覽器列印 · 客戶服務契約 · 測試客戶' })).toBeEnabled());
    expect(screen.queryByText(/選用稽核資料/)).not.toBeInTheDocument();

    expect(screen.queryByLabelText('月嫂完成證據')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /記錄月嫂.*完成回報/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /記錄客戶完成回報/ })).not.toBeInTheDocument();
    expect(contractExternalSigningClient.recordStaffCompletionReport).not.toHaveBeenCalled();
    expect(contractExternalSigningClient.recordClientCompletionReport).not.toHaveBeenCalled();
  });

  it('removes historical repairs and never requests their query even when old evidence exists', async () => {
    vi.mocked(contractExternalSigningClient.queryLegacyRecovery).mockResolvedValue({ ...recoveryQuery, targets: recoveryQuery.targets.map(target => ({ ...target, reported: false })) });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    expect(await screen.findByLabelText('客戶服務契約 PDF')).toBeEnabled();
    expect(screen.queryByRole('region', { name: '歷史簽回人工修復' })).not.toBeInTheDocument();
    expect(contractExternalSigningClient.queryLegacyRecovery).not.toHaveBeenCalled();
  });

  it('keeps every current signing return and hides historic reminder status', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue({
      ...query,
      staff_targets: [...query.staff_targets, { matching_segment_id: 42, staff_subject_reference: 'STAFF-010', document_version_id: 33, reported: false }],
      signing_reminder: { receipt_id: receipt.receipt_id, session_id: sessionId, status_version: 5, replayed: false,
        manual_notification_targets: [{ scope: 'client', subject_reference: 'CLIENT-001' }] },
    });
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({
      staff_segments: [{ segment_id: 41, staff_id: 9 }, { segment_id: 42, staff_id: 10 }], files: null,
    });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    expect(await screen.findByText('0／3 份已選擇')).toBeVisible();
    expect(screen.queryByRole('button', { name: '發送簽署提醒' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '重新確認原提醒結果' })).not.toBeInTheDocument();
    expect(screen.queryByText('提醒工作已建立')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('需人工通知的簽約對象')).not.toBeInTheDocument();
    expect(contractExternalSigningClient.applyFinalDocument).not.toHaveBeenCalled();
  });

  it('reopens the case and confirms the original signed archive without a second upload', async () => {
    const archived = [{ target: 'client', filename: 'original.pdf', file_id: 'cf_' + 'a'.repeat(32) }];
    const onCommitted = vi.fn();
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null });
    vi.mocked(contractExternalSigningClient.querySignedArchiveResult)
      .mockImplementation(async (case_no, idempotency_key) => ({ case_no, idempotency_key, state: 'committed', files: archived }));
    vi.mocked(contractExternalSigningClient.archiveSignedFiles).mockRejectedValueOnce(new ApiTimeoutError(120000));

    const first = render(<ContractExternalSigningActions caseNo="CASE-001" onCommitted={onCommitted} />);
    await screen.findByLabelText('客戶服務契約 PDF');
    await prepareSignedReturns();
    fireEvent.click(screen.getByRole('button', { name: '儲存簽署文件' }));
    const storageKey = 'orders:signed-archive:CASE-001';
    const [[, , , identity]] = vi.mocked(contractExternalSigningClient.archiveSignedFiles).mock.calls;
    expect(window.sessionStorage.getItem(storageKey)).toBe(JSON.stringify({
      caseNo: 'CASE-001', actorId: 1, idempotencyKey: identity.idempotencyKey,
    }));
    await screen.findByRole('button', { name: '重新確認歸檔結果' });
    first.unmount();

    render(<ContractExternalSigningActions caseNo="CASE-001" onCommitted={onCommitted} />);

    expect(await screen.findByText('簽約已完成')).toBeVisible();
    expect(screen.getByText('original.pdf')).toBeVisible();
    expect(contractExternalSigningClient.querySignedArchiveResult).toHaveBeenCalledWith('CASE-001', identity.idempotencyKey, expect.any(AbortSignal));
    expect(contractExternalSigningClient.archiveSignedFiles).toHaveBeenCalledTimes(1);
    expect(onCommitted).toHaveBeenCalledTimes(1);
    expect(window.sessionStorage.getItem(storageKey)).toBeNull();
  });

  it('recovers the original archive when the upload succeeds after leaving the case', async () => {
    const caseNo = 'CASE-001';
    const filename = 'original.pdf';
    const storageKey = `orders:signed-archive:${caseNo}`;
    type ArchivedFiles = Awaited<ReturnType<typeof contractExternalSigningClient.archiveSignedFiles>>;
    type ArchiveResult = Awaited<ReturnType<typeof contractExternalSigningClient.querySignedArchiveResult>>;
    const files: ArchivedFiles = [{ target: 'client', filename, file_id: 'cf_' + 'a'.repeat(32) }];
    const pendingUpload = deferred<ArchivedFiles>();
    const pendingReadback = deferred<ArchiveResult>();
    const onOldCommitted = vi.fn();
    const onReopenedCommitted = vi.fn();
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null });
    vi.mocked(contractExternalSigningClient.archiveSignedFiles).mockReturnValueOnce(pendingUpload.promise);
    vi.mocked(contractExternalSigningClient.querySignedArchiveResult).mockReturnValueOnce(pendingReadback.promise);

    const first = render(<ContractExternalSigningActions caseNo={caseNo} onCommitted={onOldCommitted} />);
    const input = await screen.findByLabelText('客戶服務契約 PDF');
    const file = new File(['%PDF-1.7\ncontract\n%%EOF'], filename, { type: 'application/pdf' });
    fireEvent.change(input, { target: { files: fileList(file) } });
    const save = screen.getByRole('button', { name: '儲存簽署文件' });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);
    await waitFor(() => expect(contractExternalSigningClient.archiveSignedFiles).toHaveBeenCalledOnce());
    const [[, , , { idempotencyKey }]] = vi.mocked(contractExternalSigningClient.archiveSignedFiles).mock.calls;
    const marker = JSON.stringify({ caseNo, actorId: 1, idempotencyKey });
    expect(window.sessionStorage.getItem(storageKey)).toBe(marker);

    first.unmount();
    await act(async () => pendingUpload.resolve(files));
    expect(window.sessionStorage.getItem(storageKey)).toBe(marker);
    expect(onOldCommitted).not.toHaveBeenCalled();

    render(<ContractExternalSigningActions caseNo={caseNo} onCommitted={onReopenedCommitted} />);
    expect(await screen.findByText('正在查詢原歸檔結果…')).toBeVisible();
    expect(contractExternalSigningClient.querySignedArchiveResult)
      .toHaveBeenCalledWith(caseNo, idempotencyKey, expect.any(AbortSignal));
    expect(window.sessionStorage.getItem(storageKey)).toBe(marker);
    await act(async () => pendingReadback.resolve({
      case_no: caseNo, idempotency_key: idempotencyKey, state: 'committed', files,
    }));

    expect(await screen.findByText('簽約已完成')).toBeVisible();
    expect(screen.getByText(filename)).toBeVisible();
    expect(window.sessionStorage.getItem(storageKey)).toBeNull();
    expect(contractExternalSigningClient.archiveSignedFiles).toHaveBeenCalledOnce();
    expect(onOldCommitted).not.toHaveBeenCalled();
    expect(onReopenedCommitted).toHaveBeenCalledOnce();
  });

  it('ignores a late original archive result after navigating to a different case', async () => {
    const firstCase = 'CASE-001';
    const secondCase = 'CASE-002';
    const recoveryKey = `orders:signed-archive:${firstCase}`;
    const key = `contract-external.signed-archive:${'a'.repeat(32)}`;
    window.sessionStorage.setItem(recoveryKey, JSON.stringify({ caseNo: firstCase, actorId: 1, idempotencyKey: key }));
    vi.mocked(contractExternalSigningClient.query).mockImplementation(async case_no => ({ ...preparing, case_no }));
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null });
    type Result = Awaited<ReturnType<typeof contractExternalSigningClient.querySignedArchiveResult>>;
    let resolveResult: (result: Result) => void = () => {};
    vi.mocked(contractExternalSigningClient.querySignedArchiveResult)
      .mockReturnValueOnce(new Promise<Result>(resolve => { resolveResult = resolve; }));
    const onCommitted = vi.fn();
    const { rerender } = render(<ContractExternalSigningActions caseNo={firstCase} onCommitted={onCommitted} />);
    expect(await screen.findByText('正在查詢原歸檔結果…')).toBeVisible();
    rerender(<ContractExternalSigningActions caseNo={secondCase} onCommitted={onCommitted} />);
    expect(await screen.findByLabelText('客戶服務契約 PDF')).toBeEnabled();
    await act(async () => resolveResult({
      case_no: firstCase, idempotency_key: key, state: 'committed',
      files: [{ target: 'client', filename: 'late.pdf', file_id: 'cf_' + 'c'.repeat(32) }],
    }));
    expect(screen.queryByText('late.pdf')).not.toBeInTheDocument();
    expect(screen.queryByText('簽約已完成')).not.toBeInTheDocument();
    expect(window.sessionStorage.getItem(recoveryKey)).not.toBeNull();
    expect(onCommitted).not.toHaveBeenCalled();
    expect(contractExternalSigningClient.archiveSignedFiles).not.toHaveBeenCalled();
  });

  it('blocks signed archive upload when the original operation cannot be stored', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    await screen.findByLabelText('客戶服務契約 PDF');
    await prepareSignedReturns();
    const storage = window.sessionStorage;
    const setItem = vi.fn<Storage['setItem']>(() => {
      throw new DOMException('Storage unavailable', 'QuotaExceededError');
    });
    const storageGetter = vi.spyOn(window, 'sessionStorage', 'get').mockReturnValue({
      get length() { return storage.length; },
      clear: storage.clear.bind(storage),
      getItem: storage.getItem.bind(storage),
      key: storage.key.bind(storage),
      removeItem: storage.removeItem.bind(storage),
      setItem,
    });
    try {
      fireEvent.click(screen.getByRole('button', { name: '儲存簽署文件' }));
      expect(await screen.findByText(/暫停儲存簽署文件/)).toBeVisible();
      expect(setItem).toHaveBeenCalledExactlyOnceWith('orders:signed-archive:CASE-001', expect.any(String));
      expect(contractExternalSigningClient.archiveSignedFiles).not.toHaveBeenCalled();
    } finally {
      storageGetter.mockRestore();
    }
  });

  it('preserves a pending archive marker without querying it as a different administrator', async () => {
    const caseNo = 'CASE-001';
    const recoveryKey = `orders:signed-archive:${caseNo}`;
    const idempotencyKey = `contract-external.signed-archive:${'a'.repeat(32)}`;
    const marker = JSON.stringify({ caseNo, actorId: 7, idempotencyKey });
    window.sessionStorage.setItem(recoveryKey, marker);
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    render(<ContractExternalSigningActions caseNo={caseNo} />);

    expect(await screen.findByText(/暫停儲存簽署文件/)).toBeVisible();
    expect(screen.queryByRole('button', { name: '重新確認歸檔結果' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '儲存簽署文件' })).not.toBeInTheDocument();
    expect(contractExternalSigningClient.querySignedArchiveResult).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem(recoveryKey)).toBe(marker);
  });

  it('keeps selected PDFs after definite archive rejection and releases the local recovery marker', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null });
    vi.mocked(contractExternalSigningClient.archiveSignedFiles)
      .mockRejectedValueOnce(new ApiHttpError(422, 'invalid_pdf', 'PDF 檔案無效。'));
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    await screen.findByLabelText('客戶服務契約 PDF');
    await prepareSignedReturns();
    fireEvent.click(screen.getByRole('button', { name: '儲存簽署文件' }));

    expect(await screen.findByText(/PDF 檔案無效/)).toBeVisible();
    expect(screen.getByText('signed.pdf')).toBeVisible();
    expect(screen.getByRole('button', { name: '儲存簽署文件' })).toBeEnabled();
    expect(window.sessionStorage.getItem('orders:signed-archive:CASE-001')).toBeNull();
    expect(contractExternalSigningClient.querySignedArchiveResult).not.toHaveBeenCalled();
  });

  it('rejects an oversized signed PDF before uploading', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    const input = await screen.findByLabelText('客戶服務契約 PDF') as HTMLInputElement;
    const oversized = new File(['%PDF-1.7'], 'oversized.pdf', { type: 'application/pdf' });
    Object.defineProperty(oversized, 'size', { value: 20 * 1024 * 1024 + 1 });

    fireEvent.change(input, { target: { files: fileList(oversized) } });

    expect(await screen.findByRole('alert')).toHaveTextContent('請上傳 PDF 檔案，每份上限 20 MB。');
    expect(screen.getByRole('button', { name: '儲存簽署文件' })).toBeDisabled();
    expect(contractExternalSigningClient.archiveSignedFiles).not.toHaveBeenCalled();
  });

  it('shows red warning when signing date is unset without blocking printing or signing actions, and syncs deposit due date on save', async () => {
    const baseState = {
      case_no: 'CASE-001',
      order_status: '訂單成立',
      planned_start_date: '2027-01-18',
      planned_end_date: '2027-02-05',
      service_days: 15,
      contract_signing_date: null,
      deposit_due_date: '2026-12-20',
      first_payment_due_date: '2027-01-18',
      deposit_due_date_frozen: false,
      deposit_freeze_reason: null,
      deposit_settled: false,
      is_archived: false,
      deposit_line_reminder_sent: false,
      default_sync_deposit_due_date: true,
    };
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null, versions_by_target: {} });
    vi.mocked(contractExternalSigningClient.getSigningDate).mockResolvedValue(baseState);
    vi.mocked(contractExternalSigningClient.updateSigningDate).mockResolvedValue({
      ...baseState,
      contract_signing_date: '2026-12-15',
      deposit_due_date: '2026-12-17',
      deposit_due_date_updated: true,
      cancelled_line_reminder_count: 1,
    });
    const onCommitted = vi.fn();

    render(<ContractExternalSigningActions caseNo="CASE-001" onCommitted={onCommitted} />);

    expect(await screen.findByText('尚未儲存簽約日期（不封鎖列印與送交）')).toBeVisible();
    expect(screen.getByRole('button', { name: '儲存簽約日期' })).toBeDisabled();
    expect(screen.queryByRole('button', { name: '清除簽約日期' })).not.toBeInTheDocument();
    expect(contractExternalSigningClient.updateSigningDate).not.toHaveBeenCalled();
    const printButton = screen.getByRole('button', { name: /瀏覽器列印 · 客戶服務契約/ });
    expect(printButton).toBeEnabled();
    expect(screen.getAllByRole('button', { name: '核對資料' })[0]).toBeEnabled();

    const syncCheckbox = screen.getByRole('checkbox', { name: /同步更新訂金應繳日/ });
    expect(syncCheckbox).toBeChecked();
    expect(syncCheckbox).toBeEnabled();

    fireEvent.change(screen.getByLabelText('簽約日期'), { target: { value: '2026-12-15' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存簽約日期' }));

    await waitFor(() => expect(contractExternalSigningClient.updateSigningDate).toHaveBeenCalledWith(
      'CASE-001',
      { contract_signing_date: '2026-12-15', sync_deposit_due_date: true },
    ));
    expect(await screen.findByText(/訂金應繳日更新為 2026-12-17/)).toBeVisible();
    expect(onCommitted).toHaveBeenCalledOnce();
  });

  it('caps the signing-date preview to the earlier first-payment deadline', async () => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null });
    vi.mocked(contractExternalSigningClient.getSigningDate).mockResolvedValue({
      case_no: 'CASE-001', order_status: '訂單成立', planned_start_date: '2027-01-18',
      planned_end_date: '2027-02-05', service_days: 15, contract_signing_date: null,
      deposit_due_date: '2026-12-20', first_payment_due_date: '2026-12-23',
      deposit_due_date_frozen: false, deposit_freeze_reason: null, deposit_settled: false,
      is_archived: false, deposit_line_reminder_sent: false, default_sync_deposit_due_date: true,
    });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    await screen.findByText('尚未儲存簽約日期（不封鎖列印與送交）');
    fireEvent.change(screen.getByLabelText('簽約日期'), { target: { value: '2026-12-25' } });
    expect(screen.getByText(/儲存後訂金應繳日將為 2026-12-23（已依第一期應繳日 2026-12-23 上限截斷）/)).toBeVisible();
  });

  it.each([
    ['deposit_payment_history_exists', '訂金已有收款或沖正紀錄'],
    ['deposit_manual_override', '訂金金額已人工調整'],
    ['deposit_noncash_disposition', '訂金已有非現金差額處置'],
  ])('explains frozen deposit reason %s without preventing recording the signing date', async (reason, text) => {
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null });
    vi.mocked(contractExternalSigningClient.getSigningDate).mockResolvedValue({
      case_no: 'CASE-001', order_status: '訂單成立', planned_start_date: '2027-01-18',
      planned_end_date: '2027-02-05', service_days: 15, contract_signing_date: null,
      deposit_due_date: '2026-12-20', first_payment_due_date: '2026-12-23',
      deposit_due_date_frozen: true, deposit_freeze_reason: reason, deposit_settled: false,
      is_archived: false, deposit_line_reminder_sent: false, default_sync_deposit_due_date: false,
    });
    render(<ContractExternalSigningActions caseNo="CASE-001" />);
    expect(await screen.findByText(text + '，原訂金應繳日受保護不異動。')).toBeVisible();
    expect(screen.getByRole('checkbox', { name: /同步更新訂金應繳日/ })).toBeDisabled();
    fireEvent.change(screen.getByLabelText('簽約日期'), { target: { value: '2026-12-25' } });
    expect(screen.getByRole('button', { name: '儲存簽約日期' })).toBeEnabled();
  });

  it.each([false, true])('refreshes the parent after recording a signing date without updating the deposit (frozen=%s), even if matching dates block documents', async frozen => {
    const state = {
      case_no: 'CASE-001', order_status: '洽談中',
      planned_start_date: '2027-01-18', planned_end_date: '2027-02-05',
      service_days: 15, contract_signing_date: null,
      deposit_due_date: '2026-12-20', first_payment_due_date: '2027-01-18',
      deposit_due_date_frozen: frozen,
      deposit_freeze_reason: frozen ? 'deposit_payment_history_exists' : null,
      deposit_settled: frozen, is_archived: false, deposit_line_reminder_sent: false,
      default_sync_deposit_due_date: !frozen,
    };
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null });
    vi.mocked(contractExternalSigningClient.getSigningDate).mockResolvedValue(state);
    vi.mocked(contractExternalSigningClient.updateSigningDate).mockResolvedValue({
      ...state, contract_signing_date: '2026-12-15', deposit_due_date_updated: false,
      cancelled_line_reminder_count: 0,
    });
    const onCommitted = vi.fn();
    render(<ContractExternalSigningActions caseNo="CASE-001" matchingPlanBlocked onCommitted={onCommitted} />);
    await screen.findByText('尚未儲存簽約日期（不封鎖列印與送交）');
    const sync = screen.getByRole('checkbox', { name: /同步更新訂金應繳日/ });
    if (!frozen) fireEvent.click(sync);
    expect(sync).not.toBeChecked();
    fireEvent.change(screen.getByLabelText('簽約日期'), { target: { value: '2026-12-15' } });
    expect(screen.getByRole('button', { name: '儲存簽約日期' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '儲存簽約日期' }));
    await waitFor(() => expect(contractExternalSigningClient.updateSigningDate).toHaveBeenCalledWith(
      'CASE-001', { contract_signing_date: '2026-12-15', sync_deposit_due_date: false },
    ));
    expect(await screen.findByText(/已儲存簽約日期 2026-12-15/)).toBeVisible();
    expect(onCommitted).toHaveBeenCalledOnce();
    expect(screen.getByText('2026-12-20')).toBeVisible();
    expect(screen.getByRole('button', { name: /瀏覽器列印 · 客戶服務契約/ })).toBeDisabled();
    expect(screen.getAllByRole('button', { name: '核對資料' })[0]).toBeDisabled();
    expect(screen.getByRole('button', { name: '記錄已送交簽署平台' })).toBeDisabled();
    expect(contractExternalSigningClient.recordHandoff).not.toHaveBeenCalled();
    expect(previewContractFields).not.toHaveBeenCalled();
  });

  it.each([false, true])('allows explicitly clearing a saved signing date even when matching dates block printing (blank draft=%s)', async blankDraft => {
    const state = {
      case_no: 'CASE-001', order_status: '洽談中',
      planned_start_date: '2027-01-18', planned_end_date: '2027-02-05',
      service_days: 15, contract_signing_date: '2026-12-15',
      deposit_due_date: '2026-12-20', first_payment_due_date: '2027-01-18', deposit_due_date_frozen: false,
      deposit_freeze_reason: null, deposit_settled: false, is_archived: false,
      deposit_line_reminder_sent: false, default_sync_deposit_due_date: true,
    };
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null, versions_by_target: {} });
    vi.mocked(contractExternalSigningClient.getSigningDate).mockResolvedValue(state);
    vi.mocked(contractExternalSigningClient.updateSigningDate).mockResolvedValue({
      ...state, contract_signing_date: null, deposit_due_date_updated: false,
      cancelled_line_reminder_count: 0,
    });
    const onCommitted = vi.fn();
    render(<ContractExternalSigningActions caseNo="CASE-001" matchingPlanBlocked onCommitted={onCommitted} />);
    await waitFor(() => expect(screen.getByLabelText('簽約日期')).toHaveValue('2026-12-15'));
    expect(screen.getByRole('button', { name: /瀏覽器列印 · 客戶服務契約/ })).toBeDisabled();
    expect(screen.getByRole('button', { name: '清除簽約日期' })).toBeEnabled();
    expect(screen.getByRole('button', { name: '清除簽約日期' })).toHaveClass('contract-signing-date-clear');
    expect(screen.getByRole('button', { name: '儲存簽約日期' })).toBeEnabled();
    expect(screen.getByRole('checkbox', { name: /同步更新訂金應繳日/ })).toBeChecked();
    if (blankDraft) {
      fireEvent.change(screen.getByLabelText('簽約日期'), { target: { value: '' } });
      expect(screen.getByRole('button', { name: '儲存簽約日期' })).toBeDisabled();
      expect(screen.getByRole('button', { name: '清除簽約日期' })).toBeEnabled();
    }
    expect(contractExternalSigningClient.updateSigningDate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '清除簽約日期' }));
    await waitFor(() => expect(contractExternalSigningClient.updateSigningDate).toHaveBeenCalledWith(
      'CASE-001', { contract_signing_date: null, sync_deposit_due_date: false },
    ));
    expect(await screen.findByText('已清除簽約日期（既有訂金應繳日維持不變）。')).toBeVisible();
    expect(screen.getByLabelText('簽約日期')).toHaveValue('');
    expect(screen.getByText('2026-12-20')).toBeVisible();
    expect(screen.queryByRole('button', { name: '清除簽約日期' })).not.toBeInTheDocument();
    expect(screen.getByText('未設定（B7／B185 留白）')).toBeVisible();
    expect(onCommitted).toHaveBeenCalledOnce();
    expect(screen.getByRole('button', { name: '儲存簽約日期' })).toBeDisabled();
    expect(screen.getByRole('button', { name: /瀏覽器列印 · 客戶服務契約/ })).toBeDisabled();
  });

  it('keeps the successful clear receipt visible through the parent revision and reads the saved blank date back', async () => {
    const state = {
      case_no: 'CASE-001', order_status: '洽談中', planned_start_date: '2027-01-18',
      planned_end_date: '2027-02-05', service_days: 15, contract_signing_date: '2026-12-15',
      deposit_due_date: '2026-12-20', first_payment_due_date: '2027-01-18',
      deposit_due_date_frozen: false, deposit_freeze_reason: null, deposit_settled: false,
      is_archived: false, deposit_line_reminder_sent: false, default_sync_deposit_due_date: true,
    };
    const cleared = { ...state, contract_signing_date: null };
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null });
    vi.mocked(contractExternalSigningClient.getSigningDate).mockResolvedValueOnce(state).mockResolvedValue(cleared);
    vi.mocked(contractExternalSigningClient.updateSigningDate).mockResolvedValue({
      ...cleared, deposit_due_date_updated: false, cancelled_line_reminder_count: 0,
    });
    function Harness() {
      const [revision, setRevision] = useState(0);
      return <ContractExternalSigningActions caseNo="CASE-001" revision={revision} onCommitted={() => setRevision(value => value + 1)} />;
    }
    render(<Harness />);
    const clear = await screen.findByRole('button', { name: '清除簽約日期' });
    fireEvent.click(clear);
    await waitFor(() => expect(contractExternalSigningClient.getSigningDate).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('未設定（B7／B185 留白）')).toBeVisible();
    expect(screen.getByLabelText('簽約日期')).toHaveValue('');
    expect(screen.getByText('2026-12-20')).toBeVisible();
    expect(screen.getByText('已清除簽約日期（既有訂金應繳日維持不變）。')).toBeVisible();
    expect(contractExternalSigningClient.updateSigningDate).toHaveBeenCalledTimes(1);
  });

  it('reports refresh failure after a committed clear without declaring that the mutation failed', async () => {
    const state = {
      case_no: 'CASE-001', order_status: '洽談中', planned_start_date: '2027-01-18',
      planned_end_date: '2027-02-05', service_days: 15, contract_signing_date: '2026-12-15',
      deposit_due_date: '2026-12-20', first_payment_due_date: '2027-01-18',
      deposit_due_date_frozen: false, deposit_freeze_reason: null, deposit_settled: false,
      is_archived: false, deposit_line_reminder_sent: false, default_sync_deposit_due_date: true,
    };
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(preparing);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({ staff_segments: [], files: null });
    vi.mocked(contractExternalSigningClient.getSigningDate).mockResolvedValue(state);
    vi.mocked(contractExternalSigningClient.updateSigningDate).mockResolvedValue({
      ...state, contract_signing_date: null, deposit_due_date_updated: false, cancelled_line_reminder_count: 0,
    });
    const onCommitted = vi.fn().mockRejectedValue(new Error('更新畫面失敗'));
    render(<ContractExternalSigningActions caseNo="CASE-001" onCommitted={onCommitted} />);
    fireEvent.click(await screen.findByRole('button', { name: '清除簽約日期' }));
    expect(await screen.findByText(/簽約日期已更新，但重新讀取資料失敗/)).toBeVisible();
    expect(screen.getByText('已清除簽約日期（既有訂金應繳日維持不變）。')).toBeVisible();
    expect(screen.getByLabelText('簽約日期')).toHaveValue('');
    expect(onCommitted).toHaveBeenCalledOnce();
    expect(contractExternalSigningClient.updateSigningDate).toHaveBeenCalledTimes(1);
  });

  it('keeps archived contracts unlocked, unchecks sync by default, protects settled deposit, and supports multi-version list & upload', async () => {
    const fileV1 = 'cf_' + '1'.repeat(32);
    const fileV2 = 'cf_' + '2'.repeat(32);
    const clientV1 = 'cf_' + '3'.repeat(32);
    const archivedVersions = {
      client: [{
        version_number: 1, file_id: clientV1, filename: 'client_v1.pdf',
        return_date: '2026-12-14', signing_date_snapshot: '2026-12-14', note: '首次歸檔簽回',
        uploaded_by: 'admin:1', uploaded_at: '2026-12-14T10:00:00Z', is_latest: true,
      }],
      'staff:41': [
        {
          version_number: 2, file_id: fileV2, filename: 'staff_v2.pdf',
          return_date: '2026-12-17', signing_date_snapshot: '2026-12-17', note: '換人重簽',
          uploaded_by: 'admin:1', uploaded_at: '2026-12-17T10:00:00Z', is_latest: true,
        },
        {
          version_number: 1, file_id: fileV1, filename: 'staff_v1.pdf',
          return_date: '2026-12-14', signing_date_snapshot: '2026-12-14', note: '首次歸檔簽回',
          uploaded_by: 'admin:1', uploaded_at: '2026-12-14T10:00:00Z', is_latest: false,
        },
      ],
    };
    const archivedState = {
      case_no: 'CASE-001',
      order_status: '訂單成立',
      planned_start_date: '2027-01-18',
      planned_end_date: '2027-02-05',
      service_days: 15,
      contract_signing_date: '2026-12-14',
      deposit_due_date: '2026-12-16',
      first_payment_due_date: '2027-01-18',
      deposit_due_date_frozen: true,
      deposit_freeze_reason: 'deposit_already_settled_or_allocated',
      deposit_settled: true,
      is_archived: true,
      deposit_line_reminder_sent: true,
      default_sync_deposit_due_date: false,
    };
    vi.mocked(contractExternalSigningClient.query).mockResolvedValue(completedQuery);
    vi.mocked(contractExternalSigningClient.getSigningDate).mockResolvedValue(archivedState);
    vi.mocked(contractExternalSigningClient.querySignedArchive).mockResolvedValue({
      staff_segments: [{ segment_id: 41, staff_id: 9 }],
      files: [
        { target: 'client', filename: 'client_v1.pdf', file_id: clientV1 },
        { target: 'staff:41', filename: 'staff_v2.pdf', file_id: fileV2 },
      ],
      versions_by_target: archivedVersions,
    });
    vi.mocked(contractExternalSigningClient.downloadSignedArchivePdf).mockResolvedValue({
      blob: new Blob(['%PDF-1.4\n%%EOF'], { type: 'application/pdf' }),
      filename: 'client_v1.pdf',
      mimeType: 'application/pdf',
    });
    const v3Id = 'cf_' + '4'.repeat(32);
    vi.mocked(contractExternalSigningClient.uploadSignedArchiveVersion).mockResolvedValue({
      target: 'client',
      version: {
        version_number: 2, file_id: v3Id, filename: 'client_v2.pdf',
        return_date: '2026-12-17', signing_date_snapshot: '2026-12-14', note: '補簽',
        uploaded_by: 'admin:1', uploaded_at: '2026-12-17T12:00:00Z', is_latest: true,
      },
      versions: [
        {
          version_number: 2, file_id: v3Id, filename: 'client_v2.pdf',
          return_date: '2026-12-17', signing_date_snapshot: '2026-12-14', note: '補簽',
          uploaded_by: 'admin:1', uploaded_at: '2026-12-17T12:00:00Z', is_latest: true,
        },
        archivedVersions.client[0]!,
      ],
      replayed: false,
    });
    const createObjectUrlSpy = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock');
    const revokeObjectUrlSpy = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});

    render(<ContractExternalSigningActions caseNo="CASE-001" />);

    expect(await screen.findByText('✓ 已歸檔完約（可重簽／更新版本）')).toBeVisible();
    expect(screen.getByLabelText('簽約日期')).toBeEnabled();
    expect(screen.queryByRole('button', { name: '清除簽約日期' })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('簽約日期'), { target: { value: '' } });
    expect(screen.getByRole('button', { name: '儲存簽約日期' })).toBeDisabled();
    expect(screen.queryByRole('button', { name: '清除簽約日期' })).not.toBeInTheDocument();
    expect(contractExternalSigningClient.updateSigningDate).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('簽約日期'), { target: { value: '2026-12-14' } });
    expect(screen.getByRole('button', { name: /瀏覽器列印 · 客戶服務契約/ })).toBeEnabled();
    const syncCheckbox = screen.getByRole('checkbox', { name: /同步更新訂金應繳日/ });
    expect(syncCheckbox).not.toBeChecked();
    expect(syncCheckbox).toBeDisabled();

    // Single version (client) triggers direct download without opening version modal
    fireEvent.click(screen.getByRole('button', { name: /下載契約 · 客戶服務契約/ }));
    await waitFor(() => expect(contractExternalSigningClient.downloadSignedArchivePdf).toHaveBeenCalledWith('CASE-001', clientV1));

    // Multiple versions (staff:41) opens version list modal sorted newest first by version
    fireEvent.click(screen.getByRole('button', { name: /下載契約 · 月嫂委任契約/ }));
    const verDialog = await screen.findByRole('dialog', { name: /下載契約版本清單/ });
    expect(within(verDialog).getByText('staff_v2.pdf')).toBeVisible();
    expect(within(verDialog).getByText('staff_v1.pdf')).toBeVisible();
    const downloadBtns = within(verDialog).getAllByRole('button', { name: '下載此版本' });
    fireEvent.click(downloadBtns[1]!);
    await waitFor(() => expect(contractExternalSigningClient.downloadSignedArchivePdf).toHaveBeenCalledWith('CASE-001', fileV1));
    fireEvent.click(within(verDialog).getAllByRole('button', { name: '關閉' })[0]!);

    // Upload new version for client
    fireEvent.click(screen.getByRole('button', { name: /更新版本 · 客戶服務契約/ }));
    const uploadDialog = await screen.findByRole('dialog', { name: /更新版本/ });
    const newPdf = new File(['%PDF-1.4\nv2\n%%EOF'], 'client_v2.pdf', { type: 'application/pdf' });
    fireEvent.change(within(uploadDialog).getByLabelText('選擇新版本 PDF 檔案'), { target: { files: fileList(newPdf) } });
    fireEvent.change(within(uploadDialog).getByLabelText('版本備註'), { target: { value: '補簽' } });
    fireEvent.click(within(uploadDialog).getByRole('button', { name: /確認上傳為 v2/ }));

    await waitFor(() => expect(contractExternalSigningClient.uploadSignedArchiveVersion).toHaveBeenCalledWith(
      'CASE-001',
      expect.objectContaining({ target: 'client', file: newPdf, note: '補簽' }),
      expect.any(Object),
    ));
    createObjectUrlSpy.mockRestore();
    revokeObjectUrlSpy.mockRestore();
  });
});
