import { UnsavedChangesProvider } from '../../../../../../../components/UnsavedChanges';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { StrictMode, useState, useSyncExternalStore } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ClientRegistryPage } from '../../../../../../../pages/ClientRegistryPage';
import { ClientRegistryDetailEditor } from '../../../../../../../components/ClientRegistryDetailEditor';
import { ClientRegistryDetailSchema } from '../../../../../../../api/client_registry/client_registry_schemas';
import { ApiTimeoutError, ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { orderMutationFlowStore } from '../../../../../../../adapters/orders/order_mutation_flow_store';
import { historicalAdoptionEvidenceClient } from '../../../../../../../api/orders/historical_adoption_evidence_client';
import { accountingPricingClient } from '../../../../../../../api/client_finance/accounting_pricing_client';
import { AdminOperationsViewProvider, useAdminOperationsViews } from '../../../../../../../pages/admin_operations_view_cache';

vi.mock('../../../../../../../components/CaseArchitectureBootstrapRepairPanel', () => ({
  CaseArchitectureBootstrapRepairPanel: ({ caseNo }: { caseNo: string }) => <div aria-label="案件初始資料修復">{caseNo}</div>,
}));

const mocks = vi.hoisted(() => ({ list: vi.fn(), query: vi.fn(), history: vi.fn(), preview: vi.fn(), apply: vi.fn(), filterOptions: vi.fn().mockResolvedValue({ values: [], next_offset: null }), approvedPendingCase: vi.fn().mockResolvedValue({ items: [], total: 0, next_offset: null }) }));
const completionMocks = vi.hoisted(() => ({ previewCompletion: vi.fn() }));
vi.mock('../../../../../../../api/orders/order_intake_completion_client', async (original) => ({
  ...await original<typeof import('../../../../../../../api/orders/order_intake_completion_client')>(), orderIntakeCompletionClient: completionMocks,
}));
vi.mock('../../../../../../../api/client_registry/client_registry_client', () => ({ clientRegistryClient: mocks }));
vi.mock('../../../../../../../api/case_import/hcm_resubmission_client', async (original) => ({
  ...await original<typeof import('../../../../../../../api/case_import/hcm_resubmission_client')>(),
  loadCurrentHcmReviewsForCases: vi.fn(async () => []),
}));
vi.mock('../../../../../../../api/client_finance/case_virtual_account_client', () => ({
  caseVirtualAccountClient: { query: async (caseNo: string) => ({ case_no: caseNo, imported_virtual_accounts: [], built_in_virtual_account: null, mapping_ids: [] }) },
}));
vi.mock('../../../../../../../components/OrderTermsMutationPanel', async (original) => ({
  ...await original<typeof import('../../../../../../../components/OrderTermsMutationPanel')>(),
  OrderTermsMutationPanel: ({ onObserved }: { onObserved: () => Promise<void> }) => (
    <button type="button" onClick={() => void onObserved()}>訂單條款已儲存</button>
  ),
}));
const staffMocks = vi.hoisted(() => ({ assignment: vi.fn(), directory: vi.fn(), query: vi.fn(), preview: vi.fn(), apply: vi.fn(), orderDetail: vi.fn() }));
vi.mock('../../../../../../../api/orders/order_query_client', () => ({ ordersQueryClient: { getAssignmentPlan: staffMocks.assignment, getOrderDetail: staffMocks.orderDetail } }));
vi.mock('../../../../../../../api/staff_directory/staff_directory_client', () => ({ loadActiveStaffIds: vi.fn().mockResolvedValue(new Set([9, 10, 22])), createStaffDirectoryClient: () => ({ queryPage: staffMocks.directory }) }));
vi.mock('../../../../../../../api/orders/service_before_replacement_client', async (original) => ({
  ...await original<typeof import('../../../../../../../api/orders/service_before_replacement_client')>(),
  serviceBeforeReplacementClient: { query: staffMocks.query, preview: staffMocks.preview, apply: staffMocks.apply },
}));
const candidateMocks = vi.hoisted(() => ({ search: vi.fn(), pool: vi.fn(), add: vi.fn(), willingness: vi.fn(), createPlan: vi.fn(), activePlan: vi.fn(), contact: vi.fn(), decision: vi.fn(), confirmationPreview: vi.fn() }));
vi.mock('../../../../../../../api/scheduling/matching_candidate_workflow_client', async (original) => ({
  ...await original<typeof import('../../../../../../../api/scheduling/matching_candidate_workflow_client')>(),
  matchingCandidateWorkflowClient: { searchInquiryCandidates: candidateMocks.search, createSingleCaregiverPlan: candidateMocks.createPlan },
}));
vi.mock('../../../../../../../api/scheduling/candidate_contact_pool_client', async (original) => ({
  ...await original<typeof import('../../../../../../../api/scheduling/candidate_contact_pool_client')>(),
  candidateContactPoolClient: { query: candidateMocks.pool, addCandidates: candidateMocks.add, recordWillingness: candidateMocks.willingness },
}));
vi.mock('../../../../../../../api/scheduling/waiting_deposit_lock_client', () => ({ waitingDepositLockClient: { queryPlan: candidateMocks.activePlan } }));
vi.mock('../../../../../../../api/scheduling/matching_plan_communication_client', () => ({ matchingPlanCommunicationClient: { queryContactState: candidateMocks.contact, recordCustomerDecision: candidateMocks.decision, previewCustomerConfirmation: candidateMocks.confirmationPreview } }));

const assignmentPlan = {
  case_no: 'CASE-001', order_version: 1, scheduling_version: 2, scheduling_generation: 2,
  client_finance_version: 1, payroll_version: 1, contracted_service_days: 2, service_hours_per_day: 8, service_started: false,
  assignments: [
    { assignment_id: 81, candidate_key: null, staff_id: 9, sequence: 1, assigned_start_date: '2026-11-01', assigned_end_date: '2026-11-01', official_service_dates: ['2026-11-01'], actual_hours: 8, lineage_source_assignment_ids: [] },
    { assignment_id: 82, candidate_key: null, staff_id: 10, sequence: 2, assigned_start_date: '2026-11-02', assigned_end_date: '2026-11-02', official_service_dates: ['2026-11-02'], actual_hours: 8, lineage_source_assignment_ids: [] },
  ],
};
const replacementQuery = {
  case_no: 'CASE-001', scenario: 'R-04', outcome: 'ready', actual_service_day_count: 0, actual_service_dates: [],
  prior_generation_identity: 'generation:2', prior_event_identity: 'event:2', prior_aggregate_identity: 'aggregate:2',
  generation_version: 2, event_version: 2, aggregate_version: 2, resume_step: 'step_2', blockers: [],
};
const replacementPreview = {
  ...replacementQuery, reason: '客戶要求換人', evidence: ['電話確認紀錄'],
  expected_generation_version: 2, expected_event_version: 2, expected_aggregate_version: 2, preview_fingerprint: 'b'.repeat(64),
};

const detail = {
  case_no: 'CASE-001',
  client: {
    client_id: 7, version: 2,
    values: { name: '王小明', gender: null, phone: '0911111111', email: 'hcm@example.com', city: '新竹市', address: null, residence_type: null, delivery_type: null, baby_info: null, notes: null },
    field_capabilities: {
      name: { owner: 'client_profile', editable: true, reason: null, options: null },
      gender: { owner: 'client_profile', editable: true, reason: null, options: ['女', '男'] },
      phone: { owner: 'client_profile', editable: true, reason: null, options: null },
      email: { owner: 'client_profile', editable: true, reason: null, options: null },
      city: { owner: 'client_profile', editable: true, reason: null, options: null },
      address: { owner: 'client_profile', editable: true, reason: null, options: null },
      residence_type: { owner: 'client_profile', editable: true, reason: null, options: ['電梯大樓', '公寓', '透天', '其他'] },
      delivery_type: { owner: 'client_profile', editable: true, reason: null, options: ['自然產', '剖腹產', '未定'] },
      baby_info: { owner: 'client_profile', editable: false, reason: 'read_only_source', options: null },
      notes: { owner: 'client_profile', editable: true, reason: null, options: null },
    },
  },
  beclass: {
    status: 'ready' as const, record_id: 12, source_kind: 'imported' as const, version: 3,
    values: { name: '王小明', email: 'beclass@example.com', phone: '0922222222', tel: null, ext: null, city: '新竹市', zip_code: null, address: null, admin_notes: null, multi_birth_count: '雙胞胎' },
    field_capabilities: {
      name: { owner: 'client_beclass', editable: true, reason: null, options: null },
      email: { owner: 'client_beclass', editable: true, reason: null, options: null },
      phone: { owner: 'client_beclass', editable: true, reason: null, options: null },
      tel: { owner: 'client_beclass', editable: true, reason: null, options: null },
      ext: { owner: 'client_beclass', editable: true, reason: null, options: null },
      city: { owner: 'client_beclass', editable: true, reason: null, options: null },
      zip_code: { owner: 'client_beclass', editable: true, reason: null, options: null },
      address: { owner: 'client_beclass', editable: true, reason: null, options: null },
      admin_notes: { owner: 'client_beclass', editable: true, reason: null, options: null },
      multi_birth_count: { owner: 'client_beclass', editable: true, reason: null, options: ['單胞胎', '雙胞胎'] },
    },
  },
  order_information: {
    status: 'ready' as const,
    values: {
      dietary_habits: '不吃牛肉', vegetarian_preference: null, alcohol_ratio: null,
      cooking_oil_type: null, maternal_allergy: null, special_care_notes: null,
      meal_preferences: null, cooking_tools: null, bath_water_prep: null,
      breastfeeding_method: null, multi_birth_count: '雙胞胎',
      stair_floor_fee_mode: null, parking_space_provided: null, other_babies_present: null,
    },
    field_issues: {},
  },
  finance: { status: 'not_ready' as const, code: 'client_finance_bootstrap_required', values: null },
  order_terms: { status: 'not_ready' as const, code: 'order_terms_incomplete', data: null, field_capabilities: {} },
};

describe('Client registry owner editing', () => {
  const importedRefundDetail = () => ClientRegistryDetailSchema.parse({
    ...detail,
    beclass: {
      ...detail.beclass,
      values: { ...detail.beclass.values, refund_bank_code: null, refund_account_no: null },
      field_capabilities: { ...detail.beclass.field_capabilities,
        refund_bank_code: { owner: 'client_beclass', editable: true, reason: null, options: null },
        refund_account_no: { owner: 'client_beclass', editable: true, reason: null, options: null },
      },
    },
    import_field_issues: ['refund_bank_code', 'refund_account_no'].map(field => ({ source: 'client_beclass', owner: 'client_beclass', field, source_field: field, code: 'invalid', message: `${field} 來源資料有誤，請補正此欄位。` })),
  });

  it('以正式 owner 和欄位標記來源問題，回讀後只清除已解除的欄位', () => {
    const issue = (field: string, message: string) => ({ source: 'hcm' as const, owner: 'client_profile' as const, field, source_field: field, code: 'invalid', message });
    const first = ClientRegistryDetailSchema.parse({ ...detail, import_field_issues: [issue('email', 'Email 格式不正確'), issue('delivery_type', '請確認生產方式')] });
    const { rerender } = render(<ClientRegistryDetailEditor detail={first} onRefresh={async () => first} onStateChange={() => undefined} />);
    expect(screen.getByLabelText(/^Email/)).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByText('Email 格式不正確')).toBeInTheDocument();
    const next = { ...first, import_field_issues: [issue('delivery_type', '請確認生產方式')] };
    rerender(<ClientRegistryDetailEditor detail={next} onRefresh={async () => next} onStateChange={() => undefined} />);
    expect(screen.getByLabelText(/^Email/)).not.toHaveAttribute('aria-invalid');
    expect(screen.getByText('請確認生產方式')).toBeInTheDocument();
    rerender(<ClientRegistryDetailEditor detail={{ ...next, import_field_issues: [] }} onRefresh={async () => next} onStateChange={() => undefined} />);
    expect(screen.queryByText('請確認生產方式')).not.toBeInTheDocument();
  });

  it('honors the final batched registry tab selection in the panel and URL', async () => {
    render(<ClientRegistryPage />);
    const rowName = '開啟案件 CASE-001 詳細資料';
    expect(await screen.findByRole('row', { name: rowName })).toBeInTheDocument();
    const roster = screen.getByRole('tab', { name: '客戶清單' });
    const importAccounts = screen.getByRole('tab', { name: '虛擬帳號匯入' });
    act(() => {
      importAccounts.click();
      roster.click();
    });
    expect(roster).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tabpanel', { name: '客戶清單' })).toBeInTheDocument();
    expect(screen.getByRole('row', { name: rowName })).toBeInTheDocument();
    expect(new URLSearchParams(window.location.hash.split('?')[1]).get('tab')).toBe('roster');
    fireEvent.click(importAccounts);
    expect(screen.getByRole('tabpanel', { name: '虛擬帳號匯入' })).toBeInTheDocument();
  });

  it('closes an open column filter when keyboard users open a case drawer', async () => {
    render(<ClientRegistryPage />);
    const row = await screen.findByRole('row', { name: '開啟案件 CASE-001 詳細資料' });
    const filter = screen.getAllByRole('button', { name: /篩選$/ }).find(button => button.hasAttribute('aria-expanded'))!;
    fireEvent.click(filter);
    expect(filter).toHaveAttribute('aria-expanded', 'true');
    expect(document.querySelector('.client-roster-column-panel')).toBeInTheDocument();
    fireEvent.keyDown(row, { key: 'Enter' });
    expect(filter).toHaveAttribute('aria-expanded', 'false');
    expect(document.querySelector('.client-roster-column-panel')).not.toBeInTheDocument();
    expect(await screen.findByRole('dialog')).toBeInTheDocument();
  });

  beforeEach(() => {
    window.location.hash = '';
    Object.values(mocks).forEach((mock) => mock.mockReset());
    completionMocks.previewCompletion.mockReset().mockResolvedValue({ case_no: 'CASE-001', lifecycle_version: 0, current_status: '待補件', target_status: '洽談中', current_start_date: null, current_service_days: null, missing_fields: ['start_date', 'service_days'], blockers: [], apply_allowed: false, preview_fingerprint: 'a'.repeat(64) });
    mocks.list.mockResolvedValue({ items: [{ client_id: 7, case_no: 'CASE-001', imported_virtual_accounts: [], built_in_virtual_account: null, name: '王小明', phone: '0911111111', city: '新竹市', planned_start_date: null, order_status: 'matching' }], next_cursor: null });
    mocks.query.mockResolvedValue(detail);
    mocks.history.mockResolvedValue([]);
    Object.values(staffMocks).forEach((mock) => mock.mockReset());
    Object.values(candidateMocks).forEach((mock) => mock.mockReset());
    orderMutationFlowStore.clearAll();
    const operator = { id: 1, username: 'registry-operator', display_name: 'Operator', role: 'system_admin' as const, is_root: false, capabilities: [], access_control_version: 1 };
    vi.spyOn(sessionClient, 'getUser').mockReturnValue(operator);
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('synthetic-test-session');
    vi.spyOn(sessionClient, 'fetchCurrentUser').mockResolvedValue(operator);
    vi.spyOn(accountingPricingClient, 'queryCase').mockRejectedValue(new ApiHttpError(404, 'not_found', '測試案件無個案計價資料'));
    candidateMocks.confirmationPreview.mockRejectedValue(new ApiHttpError(503, 'confirmation_preview_unavailable', '測試情境只驗證已人工送達後的客戶決定。'));
    candidateMocks.pool.mockResolvedValue({ pool_id: null, case_no: 'CASE-001', candidates: [] });
    candidateMocks.activePlan.mockRejectedValue(new ApiHttpError(404, 'not_found', 'no active plan'));
    staffMocks.orderDetail.mockImplementation(async (caseNo: string) => ({ case_no: caseNo, order_status: '訂單成立' }));
    staffMocks.assignment.mockResolvedValue({ ...assignmentPlan, assignments: [] });
    staffMocks.directory.mockImplementation(async ({ staffId }: { staffId: number }) => ({ items: [{ id: staffId, name: `合成月嫂 ${staffId}`, union_no: `U-${staffId}` }], next_cursor: null }));
    staffMocks.query.mockResolvedValue(replacementQuery);
    staffMocks.preview.mockResolvedValue(replacementPreview);
    staffMocks.apply.mockResolvedValue({ status: 'applied', readback: { resume_step: 'step_2', candidate_count: 0, zero_candidate_disposition: 'blocked_no_candidate' } });
    let stored = structuredClone(detail);
    mocks.query.mockImplementation(async () => structuredClone(stored));
    mocks.preview.mockImplementation(async (caseNo, target, changes, version) => ({
      owner: target === 'profile' ? 'client_profile' : 'client_beclass', aggregate_identity: caseNo,
      current_version: version, before: Object.fromEntries(Object.keys(changes).map(key => [key,
        (target === 'profile' ? stored.client.values : stored.beclass.values as Record<string, unknown>)[key as keyof typeof stored.client.values] ?? null])),
      after: changes, preview_fingerprint: 'a'.repeat(64),
    }));
    mocks.apply.mockImplementation(async (caseNo, target, changes, version, fp, _reason, key) => {
      if (target === 'profile') stored = { ...stored, client: { ...stored.client, version: version + 1, values: { ...stored.client.values, ...changes } } };
      else stored = { ...stored, beclass: { ...stored.beclass, version: version + 1, values: { ...stored.beclass.values, ...changes } },
        order_information: { ...stored.order_information, values: { ...stored.order_information.values, ...changes } } };
      return { owner: target === 'profile' ? 'client_profile' : 'client_beclass', aggregate_identity: caseNo,
        resulting_version: version + 1, changed_fields: Object.keys(changes), preview_fingerprint: fp,
        idempotency_key: key, replayed: false, readback: changes };
    });
  });

  it('saves identity alone from the profile block through BeClass and keeps the registration draft', async () => {
    const initial = ClientRegistryDetailSchema.parse(detail);
    let stored = structuredClone(initial);
    mocks.apply.mockImplementation(async (_case, _owner, submitted, version) => {
      stored = { ...stored, beclass: { ...stored.beclass, version: version + 1, values: { ...stored.beclass.values!, ...submitted } } };
      return {};
    });
    function Harness() {
      const [current, setCurrent] = useState(initial);
      return <ClientRegistryDetailEditor detail={current} onRefresh={async () => { const updated = structuredClone(stored); setCurrent(updated); return updated; }} onStateChange={() => undefined} />;
    }
    render(<Harness />);
    const number = String.fromCharCode(65) + '123456789';
    const profile = screen.getByRole('region', { name: '客戶主檔' });
    const registration = screen.getByRole('region', { name: '報名問卷資料（BeClass）' });
    expect(within(registration).queryByLabelText('身分證字號')).not.toBeInTheDocument();
    const holiday = within(registration).getByLabelText(/^三節假日雙薪意願/);
    fireEvent.change(holiday, { target: { value: '是' } });
    fireEvent.change(within(profile).getByLabelText('身分證字號'), { target: { value: number } });
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await screen.findByText('身分證字號已儲存。');
    expect(mocks.preview).toHaveBeenCalledExactlyOnceWith('CASE-001', 'beclass', { id_number: number }, 3);
    expect(within(profile).getByLabelText('身分證字號')).toHaveValue(number);
    expect(holiday).toHaveValue('是');
    fireEvent.click(within(registration).getByRole('button', { name: '儲存' }));
    await screen.findByText('報名問卷資料（BeClass）已儲存。');
    expect(mocks.preview).toHaveBeenLastCalledWith('CASE-001', 'beclass', { holiday_double_pay: '是' }, 4);
    expect(stored.beclass.values?.holiday_double_pay).toBe('是');
    for (const [answer, expected, version] of [['否', '否', 5], ['', null, 6]] as const) {
      fireEvent.change(holiday, { target: { value: answer } });
      fireEvent.click(within(registration).getByRole('button', { name: '儲存' }));
      await screen.findByText('報名問卷資料（BeClass）已儲存。');
      expect(mocks.preview).toHaveBeenLastCalledWith('CASE-001', 'beclass', { holiday_double_pay: expected }, version);
      expect(stored.beclass.values?.holiday_double_pay).toBe(expected);
      expect(holiday).toHaveValue(answer);
    }
  });

  it('preserves the committed profile and identity draft when the second owner rejects the save', async () => {
    const initial = ClientRegistryDetailSchema.parse(detail);
    let stored = structuredClone(initial);
    mocks.preview.mockImplementation(async (_case, owner, submitted, version) => {
      if (owner === 'beclass') throw new ApiHttpError(422, 'id_number_invalid', '身分證格式不正確');
      return { owner: 'client_profile', aggregate_identity: 'CASE-001', current_version: version, before: {}, after: submitted, preview_fingerprint: 'a'.repeat(64) };
    });
    mocks.apply.mockImplementation(async (_case, _owner, submitted, version) => {
      stored = { ...stored, client: { ...stored.client, version: version + 1, values: { ...stored.client.values, ...submitted } } };
      return {};
    });
    function Harness() {
      const [current, setCurrent] = useState(initial);
      const views = useAdminOperationsViews();
      const revision = useSyncExternalStore(views.subscribeWorkbench, views.getWorkbenchRevision);
      return <>
        <output aria-label="待辦快取版本">{revision}</output>
        <ClientRegistryDetailEditor detail={current} onRefresh={async () => { const updated = structuredClone(stored); setCurrent(updated); return updated; }} onStateChange={() => undefined} />
      </>;
    }
    render(<AdminOperationsViewProvider><Harness /></AdminOperationsViewProvider>);
    expect(screen.getByLabelText('待辦快取版本')).toHaveTextContent('0');
    const profile = screen.getByRole('region', { name: '客戶主檔' });
    fireEvent.change(within(profile).getByLabelText('姓名'), { target: { value: '已保存姓名' } });
    fireEvent.change(within(profile).getByLabelText('身分證字號'), { target: { value: 'invalid' } });
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await screen.findByText(/身分證格式不正確/);
    expect(mocks.apply).toHaveBeenCalledTimes(1);
    expect(within(profile).getByLabelText('姓名')).toHaveValue('已保存姓名');
    expect(within(profile).getByLabelText('身分證字號')).toHaveValue('invalid');
    expect(screen.getByText('客戶主檔已儲存。')).toBeVisible();
    await waitFor(() => expect(screen.getByLabelText('待辦快取版本')).toHaveTextContent('1'));
  });


  it('refreshes a stale customer profile without resending or losing the draft', async () => {
    const initial = ClientRegistryDetailSchema.parse(detail);
    const latest = { ...initial, client: { ...initial.client, version: initial.client.version + 1, values: { ...initial.client.values, phone: '0900000000' } } };
    const onRefresh = vi.fn().mockResolvedValue(latest);
    mocks.preview.mockImplementation(async (_case, _owner, submitted, version) => ({
      owner: 'client_profile', aggregate_identity: 'CASE-001', current_version: version, before: {}, after: submitted,
      preview_fingerprint: String(version).repeat(64),
    }));
    mocks.apply.mockRejectedValueOnce(new ApiHttpError(409, 'client_profile_version_stale', '客戶資料版本已更新。')).mockResolvedValue({});
    function Harness() {
      const [current, setCurrent] = useState(initial);
      return <ClientRegistryDetailEditor detail={current} onRefresh={async () => {
        const updated = await onRefresh();
        setCurrent(updated);
        return updated;
      }} onStateChange={() => undefined} />;
    }
    render(<AdminOperationsViewProvider><Harness /></AdminOperationsViewProvider>);
    const profile = screen.getByRole('region', { name: '客戶主檔' });
    const save = within(profile).getByRole('button', { name: '儲存' });
    fireEvent.change(within(profile).getByLabelText('姓名'), { target: { value: '待儲存姓名' } });
    fireEvent.click(save);
    await within(profile).findByText(/草稿已保留/);
    expect(onRefresh).toHaveBeenCalledOnce();
    expect(mocks.apply).toHaveBeenCalledTimes(1);
    expect(within(profile).getByLabelText('姓名')).toHaveValue('待儲存姓名');
    await waitFor(() => expect(within(profile).getByLabelText('電話（手機／市話）')).toHaveValue('0900000000'));
    fireEvent.click(save);
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledTimes(2));
    expect(mocks.preview.mock.calls[1].slice(2)).toEqual([{ name: '待儲存姓名' }, latest.client.version]);
    expect(mocks.apply.mock.calls[1][6]).not.toBe(mocks.apply.mock.calls[0][6]);
  });

  it('opens the customer roster when an old profile review link is used', () => {
    window.location.hash = '#clients?tab=profile-requests&request=73';
    render(<ClientRegistryPage />);
    expect(screen.getByRole('tab', { name: '客戶清單' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.queryByRole('tab', { name: '資料修改審核' })).not.toBeInTheDocument();
    expect(screen.getByRole('tab', { name: '非市民申請' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: '虛擬帳號匯入' })).toBeInTheDocument();
  });

  it.each(['歷史訂單－服務完成', '歷史訂單－帳務完成'])('%s 從客戶名冊點選更正排班與薪資，沿原案件服務入口且不寫入', async orderStatus => {
    staffMocks.orderDetail.mockResolvedValue({ case_no: 'CASE-001', order_status: orderStatus });
    const evidence = vi.spyOn(historicalAdoptionEvidenceClient, 'queryByCase').mockRejectedValue(new Error('名冊不得另讀來源配對'));
    staffMocks.assignment.mockResolvedValue({ ...assignmentPlan, scheduling_generation: 0, assignments: [{
      assignment_id: 91, candidate_key: null, staff_id: 9, sequence: 1,
      assigned_start_date: '2026-08-01', assigned_end_date: '2026-08-30', official_service_dates: [],
      actual_hours: null, lineage_source_assignment_ids: [],
    }] });
    window.location.hash = '#clients?case=CASE-001';
    render(<ClientRegistryPage />);
    const staff = await screen.findByRole('region', { name: '服務安排與月嫂' });
    expect(await within(staff).findByText('U-9 合成月嫂 9')).toBeInTheDocument();
    expect(within(staff).getByText('2026-08-01 ～ 2026-08-30')).toBeInTheDocument();
    expect(staffMocks.assignment).toHaveBeenCalledWith('CASE-001', expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(evidence).not.toHaveBeenCalled();
    expect(within(staff).queryByText('尚未建立正式指派。')).not.toBeInTheDocument();
    expect(within(staff).queryByRole('button', { name: '選擇接任月嫂' })).not.toBeInTheDocument();
    expect(within(staff).getByText('未建立逐日排班')).toBeInTheDocument();
    expect(within(staff).queryByText('0 天')).not.toBeInTheDocument();
    const action = within(staff).getByRole('link', { name: '更正排班與薪資' });
    expect(action).toHaveAttribute('href', '#order-workbench-v2?case=CASE-001&work=service&from=clients');
    fireEvent.click(action);
    expect(window.location.hash).toBe('#order-workbench-v2?case=CASE-001&work=service&from=clients');
    expect(staffMocks.apply).not.toHaveBeenCalled();
    evidence.mockRestore();
  });

  it.each(['歷史訂單－未服務', '歷史訂單－服務中', '成立後未服務'])('%s does not expose the historical completed-case correction', async orderStatus => {
    staffMocks.orderDetail.mockResolvedValue({ case_no: 'CASE-001', order_status: orderStatus });
    window.location.hash = '#clients?case=CASE-001';
    render(<ClientRegistryPage />);
    const staff = await screen.findByRole('region', { name: '服務安排與月嫂' });
    await within(staff).findByText('尚未建立正式指派。');
    expect(within(staff).queryByRole('link', { name: '更正排班與薪資' })).not.toBeInTheDocument();
  });

  it('shows every effective caregiver with directory names, union numbers and service periods', async () => {
    staffMocks.assignment.mockResolvedValue(assignmentPlan);
    window.location.hash = '#clients?case=CASE-001';
    render(<ClientRegistryPage />);
    const staff = await screen.findByRole('region', { name: '服務安排與月嫂' });
    expect(await within(staff).findByText('U-9 合成月嫂 9')).toBeInTheDocument();
    expect(within(staff).getByText('U-10 合成月嫂 10')).toBeInTheDocument();
    expect(within(staff).getByText('U-9')).toBeInTheDocument();
    expect(within(staff).getByText('2026-11-02 ～ 2026-11-02')).toBeInTheDocument();
    expect(staffMocks.directory).toHaveBeenCalledTimes(2);
    expect(staffMocks.query).not.toHaveBeenCalled();
    expect(staff.nextElementSibling).toHaveAttribute('aria-label', '變更歷程');
  });

  it('keeps formal assignments visible if a staff label fails and allows a focused retry', async () => {
    staffMocks.assignment.mockResolvedValue(assignmentPlan);
    staffMocks.directory.mockRejectedValueOnce(new Error('名冊暫時無法讀取'));
    window.location.hash = '#clients?case=CASE-001';
    render(<ClientRegistryPage />);
    const staff = await screen.findByRole('region', { name: '服務安排與月嫂' });
    expect(await within(staff).findByText(/部分月嫂姓名/)).toBeInTheDocument();
    expect(within(staff).getByText('月嫂資料待確認')).toBeInTheDocument();
    expect(within(staff).getByText('U-10 合成月嫂 10')).toBeInTheDocument();
    fireEvent.click(within(staff).getByRole('button', { name: '重新讀取服務月嫂' }));
    expect(await within(staff).findByText('U-9 合成月嫂 9')).toBeInTheDocument();
  });

  it('discards late caregiver labels when switching to another case', async () => {
    let finish: ((value: unknown) => void) | undefined;
    staffMocks.assignment.mockResolvedValueOnce(assignmentPlan).mockResolvedValue({ ...assignmentPlan, case_no: 'CASE-002', assignments: [] });
    staffMocks.directory.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    const first = ClientRegistryDetailSchema.parse(detail);
    const { rerender } = render(<ClientRegistryDetailEditor detail={first} onRefresh={async () => first} onStateChange={() => undefined} />);
    await waitFor(() => expect(staffMocks.directory).toHaveBeenCalledTimes(2));
    rerender(<ClientRegistryDetailEditor detail={{ ...first, case_no: 'CASE-002' }} onRefresh={async () => first} onStateChange={() => undefined} />);
    await screen.findByText('尚未建立正式指派。');
    await act(async () => { finish?.({ items: [{ id: 10, name: '上一案的晚回應', union_no: 'OLD' }], next_cursor: null }); });
    expect(screen.queryByText('上一案的晚回應')).not.toBeInTheDocument();
    expect(screen.queryByText('月嫂 #9')).not.toBeInTheDocument();
  });

  it('does not mistake an assignment query failure for no caregiver', async () => {
    staffMocks.assignment.mockRejectedValue(new Error('排班查詢失敗'));
    window.location.hash = '#clients?case=CASE-001';
    render(<ClientRegistryPage />);
    expect(await screen.findByText(/服務月嫂資料暫時無法讀取/)).toBeInTheDocument();
    expect(screen.queryByText('尚未建立正式指派。')).not.toBeInTheDocument();
  });

  it('removes the registry replacement action while retaining successor selection and service navigation', async () => {
    window.location.hash = '#clients?case=CASE-001';
    render(<ClientRegistryPage />);
    const region = await screen.findByRole('region', { name: '服務安排與月嫂' });
    expect(await within(region).findByRole('button', { name: '選擇接任月嫂' })).toBeInTheDocument();
    expect(within(region).queryByRole('button', { name: '換人' })).not.toBeInTheDocument();
    expect(within(region).getByRole('link', { name: '前往本案服務安排確認 →' })).toBeInTheDocument();
    expect(staffMocks.query).not.toHaveBeenCalled();
    expect(staffMocks.preview).not.toHaveBeenCalled();
    expect(staffMocks.apply).not.toHaveBeenCalled();
  });

  it('lets an operator select a real successor candidate, record willingness, and save the formal recommendation in the drawer', async () => {
    let added = false;
    let willing = false;
    let planExists = false;
    let accepted = false;
    const candidate = { id: 51, staff_id: 22, staff_name: '接任月嫂', status: 'active', service_start_date: '2026-11-01', service_end_date: '2026-11-02', created_at: '2026-10-13T00:00:00Z', reason: null, information: { '1': null, '2': null } };
    candidateMocks.search.mockResolvedValue({ case_no: 'CASE-001', planned_start_date: '2026-11-01', planned_end_date: '2026-11-02', conflicts: [], candidate_options: [{ segment_index: 0, staff_id: 22, staff_name: '接任月嫂', supported_day_count: 2, required_day_count: 2, matching_conditions: { region: { status: 'matched', required_value: '新竹市', staff_values: ['新竹市'] }, preferred_service_days: { status: 'matched', required_value: '週一至週五', staff_values: ['週一至週五'] } }, full_case_coverage: true, selected_segment_start: '2026-11-01', selected_segment_end: '2026-11-02' }] });
    candidateMocks.pool.mockImplementation(async () => ({ pool_id: added ? 41 : null, case_no: 'CASE-001', candidates: added ? [{ ...candidate, willingness: willing ? 'willing' : 'pending', latest_willingness_event_id: willing ? 71 : null }] : [] }));
    candidateMocks.add.mockImplementation(async () => { added = true; return { pool_id: 41, candidate_ids: [51], status: 'recorded' }; });
    candidateMocks.willingness.mockImplementation(async () => { willing = true; return { event_id: 71, status: 'recorded' }; });
    candidateMocks.activePlan.mockImplementation(async () => {
      if (!planExists) throw new ApiHttpError(404, 'not_found', 'no active plan');
      return { planId: 61, planVersion: 1, status: 'proposed', activeLockId: null, segments: [{ segmentId: 62, sequence: 1, staffId: 22, assignedStartDate: '2026-11-01', assignedEndDate: '2026-11-02' }] };
    });
    candidateMocks.contact.mockImplementation(async () => ({ plan: { id: 61, case_no: 'CASE-001', status: 'proposed', communication_version: accepted ? 2 : 1, is_active: 1 }, segments: [{ segment_id: 62, willingness: 'willing' }], all_willing: true, customer_decision: accepted ? 'accepted' : 'pending', customer_profiles_status: 'manually_confirmed' }));
    candidateMocks.createPlan.mockImplementation(async (command) => {
      planExists = true;
      return { plan_id: 61, case_no: command.caseNo, version: 1, status: 'proposed', actor: command.actor, as_of: command.asOf, event_key: command.key, segments: [{ segment_order: 1, staff_id: 22, assigned_start_date: '2026-11-01', assigned_end_date: '2026-11-02' }] };
    });
    candidateMocks.decision.mockImplementation(async () => { accepted = true; return { case_no: 'CASE-001', plan_id: 61, communication_version: 2, customer_decision: 'accepted' }; });
    mocks.query.mockImplementation(async () => structuredClone(detail));
    window.history.replaceState(null, '', '#clients?case=CASE-001');
    function Harness() {
      const views = useAdminOperationsViews();
      const revision = useSyncExternalStore(views.subscribeWorkbench, views.getWorkbenchRevision);
      return <><output aria-label="待辦快取版本">{revision}</output><ClientRegistryPage /></>;
    }
    render(<AdminOperationsViewProvider><Harness /></AdminOperationsViewProvider>);
    expect(screen.getByLabelText('待辦快取版本')).toHaveTextContent('0');
    fireEvent.click(await screen.findByRole('button', { name: '選擇接任月嫂' }));
    await waitFor(() => expect(candidateMocks.search).toHaveBeenCalledOnce());
    fireEvent.click(await screen.findByRole('checkbox', { name: '選擇正式候選 接任月嫂' }));
    fireEvent.click(screen.getByRole('button', { name: '加入候選池（1）' }));
    const willingness = await screen.findByRole('button', { name: '記錄 接任月嫂 願意' });
    expect(screen.getByLabelText('待辦快取版本')).toHaveTextContent('1');
    await waitFor(() => expect(willingness).toBeEnabled());
    fireEvent.click(willingness);
    await screen.findByText('回覆已儲存。');
    const next = screen.getByRole('button', { name: '下一步：選定推薦月嫂' });
    await waitFor(() => expect(next).toBeEnabled());
    fireEvent.click(next);
    const choose = await screen.findByRole('button', { name: '以 接任月嫂 建立正式媒合方案' });
    await waitFor(() => expect(choose).toBeEnabled());
    await act(async () => { fireEvent.click(choose); });
    fireEvent.click(await screen.findByRole('button', { name: '手動記錄客戶決定' }));
    expect(candidateMocks.createPlan).toHaveBeenCalledWith(expect.objectContaining({ caseNo: 'CASE-001', segments: [{ staff_id: 22, start_date: '2026-11-01', end_date: '2026-11-02' }] }));
    fireEvent.change(screen.getByLabelText('方案 61 客戶決策依據'), { target: { value: '電話確認客戶同意接任人選' } });
    const accept = screen.getByRole('button', { name: '記錄方案 61 客戶接受' });
    await waitFor(() => expect(accept).toBeEnabled());
    const beforeDecision = Number(screen.getByLabelText('待辦快取版本').textContent);
    fireEvent.click(accept);
    await screen.findByText('客戶決定已完成正式回讀。');
    expect(screen.getByLabelText('待辦快取版本')).toHaveTextContent(String(beforeDecision + 1));
    expect(candidateMocks.decision).toHaveBeenCalledWith('CASE-001', 61, 1, 'accepted', '電話確認客戶同意接任人選', expect.any(String), 'registry-operator');
    expect(await screen.findByText('尚未建立正式指派。')).toBeInTheDocument();
    expect(screen.getByText(/推薦方案仍須完成客戶確認、契約與排班，才會列入上方正式指派。/)).toBeInTheDocument();
    expect(window.location.hash).toBe('#clients?case=CASE-001');
  }, 15000);

  it('protects the drawer and original candidate selection when adding a successor has an unknown outcome', async () => {
    candidateMocks.search.mockResolvedValue({ case_no: 'CASE-001', planned_start_date: '2026-11-01', planned_end_date: '2026-11-02', conflicts: [], candidate_options: [{ segment_index: 0, staff_id: 22, staff_name: '接任月嫂', supported_day_count: 2, required_day_count: 2, matching_conditions: { region: { status: 'matched', required_value: '新竹市', staff_values: ['新竹市'] }, preferred_service_days: { status: 'matched', required_value: '週一至週五', staff_values: ['週一至週五'] } }, full_case_coverage: true, selected_segment_start: '2026-11-01', selected_segment_end: '2026-11-02' }] });
    candidateMocks.add.mockRejectedValue(new ApiTimeoutError(10000));
    window.location.hash = '#clients?case=CASE-001';
    render(<ClientRegistryPage />);
    fireEvent.click(await screen.findByRole('button', { name: '選擇接任月嫂' }));
    await waitFor(() => expect(candidateMocks.search).toHaveBeenCalledOnce());
    fireEvent.click(await screen.findByRole('checkbox', { name: '選擇正式候選 接任月嫂' }));
    fireEvent.click(screen.getByRole('button', { name: '加入候選池（1）' }));
    const retry = await screen.findByRole('button', { name: '以原操作重新確認加入候選池' });
    expect(screen.getByRole('button', { name: '關閉案件詳細資料' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '3. 選定與確認推薦' })).toBeDisabled();
    fireEvent.click(retry);
    await waitFor(() => expect(candidateMocks.add).toHaveBeenCalledTimes(2));
    expect(candidateMocks.add.mock.calls[1][0]).toEqual(candidateMocks.add.mock.calls[0][0]);
  });

  it('blocks candidate reload while an unknown willingness result can still be confirmed', async () => {
    candidateMocks.pool.mockResolvedValue({ pool_id: 41, case_no: 'CASE-001', candidates: [{ id: 51, staff_id: 22, staff_name: '接任月嫂', status: 'active', willingness: 'pending', service_start_date: '2026-11-01', service_end_date: '2026-11-02', latest_willingness_event_id: null, information: { '1': null, '2': null } }] });
    candidateMocks.willingness.mockRejectedValue(new ApiTimeoutError(10000));
    window.location.hash = '#clients?case=CASE-001';
    render(<ClientRegistryPage />);
    fireEvent.click(await screen.findByRole('button', { name: '選擇接任月嫂' }));
    await waitFor(() => expect(screen.getByRole('button', { name: '2. 確認接案意願' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '2. 確認接案意願' }));
    fireEvent.click(await screen.findByRole('button', { name: '記錄 接任月嫂 願意' }));
    const confirmReply = await screen.findByRole('button', { name: '確認目前回覆' });
    const reloadCandidates = screen.getByRole('button', { name: '重新讀取候選清單' });
    const queryCount = candidateMocks.pool.mock.calls.length;
    expect(reloadCandidates).toBeDisabled();
    fireEvent.click(reloadCandidates);
    expect(candidateMocks.pool).toHaveBeenCalledTimes(queryCount);
    expect(screen.getByRole('button', { name: '關閉案件詳細資料' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '3. 選定與確認推薦' })).toBeDisabled();
    expect(confirmReply).toBeEnabled();
    fireEvent.click(confirmReply);
    await waitFor(() => expect(candidateMocks.willingness).toHaveBeenCalledTimes(2));
    expect(candidateMocks.willingness.mock.calls[1]).toEqual(candidateMocks.willingness.mock.calls[0]);
  });

  it('edits shared customer fields only in the profile and saves them through its writer', async () => {
    window.location.hash = '#clients?case=CASE-001';
    render(<ClientRegistryPage />);
    const profile = await screen.findByRole('region', { name: '客戶主檔' });
    const beclass = screen.getByRole('region', { name: '報名問卷資料（BeClass）' });
    for (const field of ['name', 'email', 'phone', 'city', 'address']) {
      expect(profile.querySelector(`#registry-profile-${field}`)).toBeInTheDocument();
      expect(beclass.querySelector(`#registry-beclass-${field}`)).not.toBeInTheDocument();
    }
    for (const label of ['姓名', '電話（手機／市話）', 'Email', '縣市', '地址']) {
      expect(screen.getAllByLabelText(label)).toHaveLength(1);
    }
    expect(screen.queryByLabelText('HCM Email')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('BeClass Email')).not.toBeInTheDocument();
    const email = within(profile).getByLabelText('Email');
    expect(email).toHaveValue('hcm@example.com');
    expect(within(profile).getByLabelText('電話（手機／市話）')).toHaveValue('0911111111');
    expect(email).toHaveAttribute('type', 'email');
    fireEvent.change(email, { target: { value: 'updated@example.com' } });
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await screen.findByText('客戶主檔已儲存。');
    expect(mocks.preview).toHaveBeenCalledExactlyOnceWith('CASE-001', 'profile', { email: 'updated@example.com' }, 2);
    expect(mocks.apply).toHaveBeenCalledExactlyOnceWith('CASE-001', 'profile', { email: 'updated@example.com' }, 2, 'a'.repeat(64), '', expect.any(String));
    expect(email).toHaveValue('updated@example.com');
    for (const label of ['市話', '分機', '郵遞區號', '報名註記', '退款銀行及分行代碼（7碼）', '退款帳號（文字，保留前導零）', '胎數（單胞胎／雙胞胎）']) {
      expect(within(beclass).getByLabelText(label)).toBeEnabled();
    }
  });

  it.each([null, '', '   '])('uses registration data for blank profile fields without creating a draft: %s', async (blank) => {
    const adopted = { name: '報名姓名', email: 'registration@example.test', phone: '0933333333', city: '新竹縣', address: '合成報名地址' };
    const initial = ClientRegistryDetailSchema.parse({
      ...detail,
      client: { ...detail.client, values: { ...detail.client.values, name: blank, email: blank, phone: blank, city: blank, address: blank } },
      beclass: { ...detail.beclass, values: { ...detail.beclass.values, ...adopted } },
    });
    let stored = initial;
    const editState = vi.fn();
    const refresh = vi.fn(async () => stored);
    mocks.apply.mockImplementation(async (_caseNo, target, changes, version) => {
      expect(target).toBe('profile');
      stored = { ...stored, client: { ...stored.client, version: version + 1, values: { ...stored.client.values, ...changes } } };
      return {};
    });
    render(<ClientRegistryDetailEditor detail={initial} onRefresh={refresh} onStateChange={editState} />);
    const profile = screen.getByRole('region', { name: '客戶主檔' });
    for (const [label, value] of [['姓名', adopted.name], ['Email', adopted.email], ['電話（手機／市話）', adopted.phone], ['縣市', adopted.city], ['地址', adopted.address]]) {
      expect(within(profile).getByLabelText(label)).toHaveValue(value);
    }
    expect(editState).toHaveBeenLastCalledWith({ dirty: false, busy: false });
    expect(mocks.preview).not.toHaveBeenCalled();
    fireEvent.change(within(profile).getByLabelText('地址'), { target: { value: '未儲存地址' } });
    expect(editState).toHaveBeenLastCalledWith({ dirty: true, busy: false });
    fireEvent.click(within(profile).getByRole('button', { name: '取消變更' }));
    expect(within(profile).getByLabelText('地址')).toHaveValue(adopted.address);
    expect(editState).toHaveBeenLastCalledWith({ dirty: false, busy: false });
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await screen.findByText('客戶主檔已儲存。');
    expect(mocks.preview).toHaveBeenCalledExactlyOnceWith('CASE-001', 'profile', adopted, 2);
    expect(mocks.apply).toHaveBeenCalledExactlyOnceWith('CASE-001', 'profile', adopted, 2, 'a'.repeat(64), '', expect.any(String));
    expect(stored.client.values).toMatchObject(adopted);
    expect(initial.client.values.address).toBe(blank);
    expect(stored.beclass).toEqual(initial.beclass);
    expect(refresh).toHaveBeenCalledOnce();
  });

  it.each(['unbound', 'duplicate_binding'])('does not adopt registration values when the source is %s', (status) => {
    const initial = ClientRegistryDetailSchema.parse({
      ...detail,
      client: { ...detail.client, values: { ...detail.client.values, email: null } },
      beclass: { ...detail.beclass, status },
    });
    render(<ClientRegistryDetailEditor detail={initial} onRefresh={async () => initial} onStateChange={() => undefined} />);
    expect(screen.getByLabelText('Email')).toHaveValue('');
    expect(mocks.preview).not.toHaveBeenCalled();
    expect(mocks.apply).not.toHaveBeenCalled();
  });

  it('keeps blank registration values empty and retains an email draft when the writer rejects clearing it', async () => {
    const initial = ClientRegistryDetailSchema.parse({
      ...detail,
      client: { ...detail.client, values: { ...detail.client.values, address: null } },
      beclass: { ...detail.beclass, values: { ...detail.beclass.values, address: '  ' } },
    });
    const refresh = vi.fn(async () => initial);
    mocks.preview.mockRejectedValue(new ApiHttpError(422, 'profile_value_must_be_text', 'Email 不可清空'));
    render(<ClientRegistryDetailEditor detail={initial} onRefresh={refresh} onStateChange={() => undefined} />);
    const profile = screen.getByRole('region', { name: '客戶主檔' });
    expect(within(profile).getByLabelText('地址')).toHaveValue('');
    fireEvent.change(within(profile).getByLabelText('Email'), { target: { value: '' } });
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await screen.findByText(/Email 不可清空/);
    expect(mocks.preview).toHaveBeenCalledExactlyOnceWith('CASE-001', 'profile', { email: null }, 2);
    expect(mocks.apply).not.toHaveBeenCalled();
    expect(refresh).not.toHaveBeenCalled();
    expect(screen.queryByText('客戶主檔已儲存。')).not.toBeInTheDocument();
    expect(within(profile).getByLabelText('Email')).toHaveValue('');
    fireEvent.click(within(profile).getByRole('button', { name: '取消變更' }));
    expect(within(profile).getByLabelText('Email')).toHaveValue('hcm@example.com');
    expect(initial.beclass.values?.email).toBe('beclass@example.com');
  });

  it('opens an anomaly case and saves its due date and rejection reason through profile Preview/Apply', async () => {
    window.location.hash = '#clients?case=CASE-001&field=due_month';
    render(<ClientRegistryPage />);
    const due = await screen.findByLabelText('預產期／預計服務開始月份');
    expect(screen.getByRole('tab', { name: '客戶清單' })).toHaveAttribute('aria-selected', 'true');
    expect(mocks.query).toHaveBeenCalledWith('CASE-001', undefined, true);
    await waitFor(() => expect(due).toHaveFocus());
    fireEvent.change(due, { target: { value: '2026-10-15' } });
    fireEvent.change(screen.getByLabelText('不符合原因'), { target: { value: '服務地區不符' } });
    const profile = due.closest('section') as HTMLElement;
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await waitFor(() => expect(mocks.preview).toHaveBeenCalledWith('CASE-001', 'profile', {
      due_month: '2026-10-15', reject_reason: '服務地區不符',
    }, 2));
    expect(within(profile).queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledTimes(1));
    expect(mocks.apply.mock.calls[0][2]).toEqual({ due_month: '2026-10-15', reject_reason: '服務地區不符' });
  });

  it('ignores an older detail response after the user edits and previews the newer loaded case', async () => {
    window.location.hash = '#clients?case=CASE-001&field=reject_reason';
    const deferred: { resolve?: (value: typeof detail) => void } = {};
    mocks.query.mockImplementationOnce(() => new Promise<typeof detail>((resolve) => { deferred.resolve = resolve; }))
      .mockResolvedValueOnce(detail).mockResolvedValue({ ...detail, client: { ...detail.client, version: 3, values: { ...detail.client.values, reject_reason: '服務地區不符' } } });
    render(<StrictMode><ClientRegistryPage /></StrictMode>);
    const reason = await screen.findByLabelText('不符合原因');
    expect(mocks.query).toHaveBeenCalledTimes(2);
    fireEvent.change(reason, { target: { value: '服務地區不符' } });
    const profile = reason.closest('section') as HTMLElement;
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await screen.findByText('客戶主檔已儲存。');
    await act(async () => { deferred.resolve?.(detail); });
    expect(screen.getByLabelText('不符合原因')).toHaveValue('服務地區不符');
    expect(screen.getByText('客戶主檔已儲存。')).toBeInTheDocument();
    expect(within(profile).queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledTimes(1));
    expect(mocks.apply.mock.calls[0][2]).toEqual({ reject_reason: '服務地區不符' });
  });

  it.each(['order_terms_start_date_required', 'order_terms_service_days_required', 'order_terms_floor_fee_required'])(
    'saves edited and adopted profile fields despite unavailable finance and incomplete terms (%s)', async (code) => {
      const incomplete = { ...detail,
        client: { ...detail.client, values: { ...detail.client.values, name: null, city: null } },
        finance: { status: 'not_ready' as const, code: 'client_finance_bootstrap_required', values: null },
        order_terms: { status: 'not_ready' as const, code, data: null, field_capabilities: {} },
      };
      mocks.query.mockResolvedValueOnce(incomplete).mockResolvedValue({ ...incomplete,
        client: { ...incomplete.client, version: 3, values: { ...incomplete.client.values, name: '王小明', city: '新竹市', phone: '0933333333' } },
      });
      render(<ClientRegistryPage />);
        fireEvent.click(await screen.findByRole('row', { name: '開啟案件 CASE-001 詳細資料' }));
      const profile = (await screen.findByRole('heading', { name: '客戶主檔' })).closest('section') as HTMLElement;
      fireEvent.change(within(profile).getByLabelText('電話（手機／市話）'), { target: { value: '0933333333' } });
      fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
      const changes = { name: '王小明', city: '新竹市', phone: '0933333333' };
      await waitFor(() => expect(mocks.preview).toHaveBeenCalledWith('CASE-001', 'profile', changes, 2));
      expect(within(profile).queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
      await screen.findByText('客戶主檔已儲存。');
      expect(mocks.apply).toHaveBeenCalledTimes(1);
      expect(mocks.apply.mock.calls[0][2]).toEqual(changes);
      expect(within(profile).getByLabelText('電話（手機／市話）')).toHaveValue('0933333333');
    },
  );

  it('preserves and saves free-text service type through the profile editor', async () => {
    const saved = '週休1日';
    const requested = '每週依需求排班，含週末服務';
    const original = { ...detail, client: { ...detail.client,
      values: { ...detail.client.values, service_type: saved },
      field_capabilities: { ...detail.client.field_capabilities,
        service_type: { owner: 'client_profile', editable: true, reason: null, options: null } },
    } };
    mocks.query.mockResolvedValueOnce(original).mockResolvedValue({ ...original,
      client: { ...original.client, version: 3, values: { ...original.client.values, service_type: requested } },
    });
    mocks.preview.mockResolvedValue({ owner: 'client_profile', aggregate_identity: 'CASE-001', current_version: 2,
      before: { service_type: saved }, after: { service_type: requested }, preview_fingerprint: 'a'.repeat(64) });
    render(<ClientRegistryPage />);
    fireEvent.click(await screen.findByRole('row', { name: '開啟案件 CASE-001 詳細資料' }));
    const input = await screen.findByRole('textbox', { name: '服務方式（排班參考）' });
    expect(input).toHaveValue(saved);
    expect(input).toHaveAttribute('maxlength', '100');
    expect(screen.queryByRole('combobox', { name: '服務方式（排班參考）' })).not.toBeInTheDocument();
    const profile = input.closest('section') as HTMLElement;
    fireEvent.change(input, { target: { value: requested } });
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await waitFor(() => expect(mocks.preview).toHaveBeenCalledWith('CASE-001', 'profile', { service_type: requested }, 2));
    expect(within(profile).queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    await screen.findByText('客戶主檔已儲存。');
    expect(mocks.apply.mock.calls[0][2]).toEqual({ service_type: requested });
    expect(screen.getByRole('textbox', { name: '服務方式（排班參考）' })).toHaveValue(requested);
  });

  it.each([
    ['confirmed_dates_mismatch', '測試後端原因', '前往確認服務日期', 'service'],
    ['order_dates_incomplete', '測試後端原因', '前往核對服務需求', 'intake'],
    ['signing_or_commitment_locked', '測試後端原因', '前往查看契約與簽署', 'contracts'],
    ['multi_caregiver_or_missing_segments', '測試後端原因', '前往調整媒合方案', 'recommendation'],
    [undefined, '已確認的服務日期與新日期不同，請先重新確認服務日期。', '前往確認服務日期', 'service'],
  ] as const)('links a cross-case profile receipt with reason %s to the actual work area', async (reason_code, reason, label, work) => {
    const original = ClientRegistryDetailSchema.parse({...detail, client:{...detail.client,
      values:{...detail.client.values, service_type:'週休1日'},
      field_capabilities:{...detail.client.field_capabilities, service_type:{owner:'client_profile', editable:true, reason:null, options:null}},
    }});
    const updated = ClientRegistryDetailSchema.parse({...original, client:{...original.client,version:3,
      values:{...original.client.values,service_type:'週休2日'}}});
    mocks.preview.mockResolvedValue({owner:'client_profile', aggregate_identity:'CASE-001', current_version:2,
      before:{service_type:'週休1日'},after:{service_type:'週休2日'},preview_fingerprint:'a'.repeat(64)});
    mocks.apply.mockResolvedValue({matching_plan_synces:[{
      case_no:'CASE-OTHER', status:'manual_required', reason, reason_code,
      expected_service_dates:['2026-11-01','2026-11-02'],matching_service_dates:['2026-11-03','2026-11-04'],
      can_align:false,plan_id:7,plan_version:1,matching_segment_id:8,
    }]});
    render(<ClientRegistryDetailEditor detail={original} onRefresh={async()=>updated} onStateChange={()=>undefined} />);
    const input = screen.getByRole('textbox',{name:'服務方式（排班參考）'});
    fireEvent.change(input,{target:{value:'週休2日'}});
    fireEvent.click(within(input.closest('section') as HTMLElement).getByRole('button',{name:'儲存'}));
    const link = await screen.findByRole('link',{name:label});
    expect(link).toHaveAttribute('href',`#order-workbench-v2?case=CASE-OTHER&work=${work}`);
    expect(link.closest('[role=alert]')).toHaveTextContent('案件 CASE-OTHER');
    expect(link.closest('[role=alert]')).toHaveTextContent(reason);
    expect(link.closest('[role=alert]')).toHaveClass('ui-feedback-banner--warning');
    expect(mocks.apply).toHaveBeenCalledOnce();
  });

  it('displays a synced matching-plan receipt as success after profile readback', async () => {
    const original = ClientRegistryDetailSchema.parse({...detail, client:{...detail.client,
      values:{...detail.client.values, service_type:'週休1日'},
      field_capabilities:{...detail.client.field_capabilities, service_type:{owner:'client_profile', editable:true, reason:null, options:null}},
    }});
    const updated = ClientRegistryDetailSchema.parse({...original, client:{...original.client, version:3,
      values:{...original.client.values,service_type:'週休2日'}}});
    mocks.preview.mockResolvedValue({owner:'client_profile', aggregate_identity:'CASE-001', current_version:2,
      before:{service_type:'週休1日'},after:{service_type:'週休2日'},preview_fingerprint:'a'.repeat(64)});
    mocks.apply.mockResolvedValue({matching_plan_synces:[{
      case_no:'CASE-001', status:'synced', reason:null,
      expected_service_dates:['2026-11-01','2026-11-02'],matching_service_dates:['2026-11-01','2026-11-02'],
      can_align:false,plan_id:7,plan_version:2,matching_segment_id:8,
    }]});
    render(<ClientRegistryDetailEditor detail={original} onRefresh={async()=>updated} onStateChange={()=>undefined} />);
    const input = screen.getByRole('textbox',{name:'服務方式（排班參考）'});
    fireEvent.change(input,{target:{value:'週休2日'}});
    fireEvent.click(within(input.closest('section') as HTMLElement).getByRole('button',{name:'儲存'}));
    const notice = await screen.findByText(/案件 CASE-001：已同步更新媒合方案區段/);
    expect(notice).toHaveClass('ui-feedback-banner--success');
    expect(notice).toHaveAttribute('role', 'status');
    expect(mocks.apply).toHaveBeenCalledOnce();
  });

  it.each(['週休2日', '每週依需求排班，含週末服務', null])('shows saved service type even when order terms are unavailable (%s)', async (serviceType) => {
    mocks.query.mockResolvedValue({ ...detail, service_type: serviceType });
    render(<ClientRegistryPage />);
    fireEvent.click(await screen.findByRole('row', { name: '開啟案件 CASE-001 詳細資料' }));
    const terms = (await screen.findByRole('heading', { name: '目前訂單條件' })).closest('section') as HTMLElement;
    expect(terms).toHaveTextContent('服務方式');
    expect(terms).toHaveTextContent(serviceType ?? '尚未登錄');
    expect(within(terms).queryByRole('combobox', { name: '服務方式（排班參考）' })).not.toBeInTheDocument();
  });

  it.each(['order_terms_start_date_required', 'order_terms_service_days_required'])(
    'offers the existing repair entry for missing terms (%s)', async (code) => {
      mocks.query.mockResolvedValue({
        ...detail,
        finance: { status: 'not_ready', code: 'unavailable', values: null },
        order_terms: { status: 'not_ready', code, data: null, field_capabilities: {} },
      });
      render(<ClientRegistryPage />);
        fireEvent.click(await screen.findByRole('row', { name: '開啟案件 CASE-001 詳細資料' }));
      expect(await screen.findByRole('region', { name: '訂單缺件' })).toHaveTextContent('補齊案件資料');
      expect(screen.queryByLabelText('案件初始資料修復')).not.toBeInTheDocument();
      expect(mocks.apply).not.toHaveBeenCalled();
    },
  );

  it('lists only actual missing fields instead of treating the first error code as all missing terms', async () => {
    window.location.hash = '#clients?case=CASE-001';
    mocks.query.mockResolvedValue({ ...detail, order_terms: { ...detail.order_terms, code: 'order_terms_service_days_required' } });
    completionMocks.previewCompletion.mockResolvedValue({ case_no: 'CASE-001', lifecycle_version: 0, current_status: '待補件', target_status: '洽談中', current_start_date: '2026-11-01', current_service_days: null, missing_fields: ['service_days'], blockers: [], apply_allowed: false, preview_fingerprint: 'a'.repeat(64) });
    render(<ClientRegistryPage />);
    expect(await screen.findByText('缺少資料：服務天數')).toBeInTheDocument();
    expect(screen.getByLabelText('服務天數')).toBeInTheDocument();
    expect(screen.queryByLabelText('約定服務開始日')).not.toBeInTheDocument();
    expect(screen.queryByText('缺少欄位：約定服務開始日、服務天數。')).not.toBeInTheDocument();
    expect(mocks.apply).not.toHaveBeenCalled();
    expect(completionMocks.previewCompletion).toHaveBeenCalledWith('CASE-001', expect.objectContaining({ signal: expect.any(AbortSignal) }));
  });

  it('requests workbench navigation without saving or clearing the draft before the shell decides', async () => {
    window.location.hash = '#clients?case=CASE-001&from=workbench';
    render(<ClientRegistryPage />);
    const phone = await screen.findByLabelText('電話（手機／市話）');
    fireEvent.change(phone, { target: { value: '0933333333' } });
    fireEvent.click(screen.getByRole('button', { name: '返回案件處理 →' }));
    await waitFor(() => expect(window.location.hash).toBe('#order-workbench-v2?case=CASE-001'));
    expect(phone).toHaveValue('0933333333');
    expect(mocks.apply).not.toHaveBeenCalled();
  });

  it('cancels without writing and applies a preview with one stable idempotency key', async () => {
    render(<ClientRegistryPage />);
    expect(screen.getByRole('tab', { name: '客戶清單' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.queryByRole('heading', { name: '客戶主檔' })).not.toBeInTheDocument();
    expect(screen.getByRole('tab', { name: '客戶清單' })).toHaveAttribute('aria-selected', 'true');
    fireEvent.click(await screen.findByRole('row', { name: '開啟案件 CASE-001 詳細資料' }));
    const profile = (await screen.findByRole('heading', { name: '客戶主檔' })).closest('section') as HTMLElement;
    const phone = within(profile).getByLabelText('電話（手機／市話）');

    fireEvent.change(phone, { target: { value: '0933333333' } });
    fireEvent.click(within(profile).getByRole('button', { name: '取消變更' }));
    expect(phone).toHaveValue('0911111111');
    expect(mocks.preview).not.toHaveBeenCalled();
    expect(mocks.apply).not.toHaveBeenCalled();

    fireEvent.change(phone, { target: { value: '0933333333' } });
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await waitFor(() => expect(mocks.preview).toHaveBeenCalledWith('CASE-001', 'profile', { phone: '0933333333' }, 2));
    expect(within(profile).queryByLabelText('異動原因')).not.toBeInTheDocument();
    expect(within(profile).queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledTimes(1));
    expect(mocks.apply.mock.calls[0][5]).toBe('');
    expect(mocks.apply.mock.calls[0][6]).toMatch(/^client-profile-/);
    await screen.findByText('客戶主檔已儲存。');
  });

  it('edits a district as free-text city and saves it through profile Preview/Apply', async () => {
    mocks.query.mockResolvedValueOnce({
      ...detail, client: { ...detail.client, values: { ...detail.client.values, city: '東區' } },
    });
    mocks.preview.mockResolvedValue({
      owner: 'client_profile', aggregate_identity: 'CASE-001', current_version: 2,
      before: { city: '東區' }, after: { city: '北區' }, preview_fingerprint: 'a'.repeat(64),
    });
    mocks.query.mockResolvedValue({
      ...detail, client: { ...detail.client, version: 3, values: { ...detail.client.values, city: '北區' } },
    });
    render(<ClientRegistryPage />);
    fireEvent.click(await screen.findByRole('row', { name: '開啟案件 CASE-001 詳細資料' }));
    const profile = (await screen.findByRole('heading', { name: '客戶主檔' })).closest('section') as HTMLElement;
    const city = within(profile).getByRole('textbox', { name: '縣市' });
    expect(city).toHaveValue('東區');
    fireEvent.change(city, { target: { value: '北區' } });
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await waitFor(() => expect(mocks.preview).toHaveBeenCalledWith('CASE-001', 'profile', { city: '北區' }, 2));
    expect(within(profile).queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledWith(
      'CASE-001', 'profile', { city: '北區' }, 2, 'a'.repeat(64),
      '', expect.any(String),
    ));
    await screen.findByText('客戶主檔已儲存。');
    const savedProfile = screen.getByRole('heading', { name: '客戶主檔' }).closest('section') as HTMLElement;
    expect(within(savedProfile).getByRole('textbox', { name: '縣市' })).toHaveValue('北區');
  });

  it.each([['雙胞胎', '單胞胎'], [null, '雙胞胎']] as const)(
    'previews an edited birth count (%s → %s) without changing other BeClass answers', async (before, after) => {
    if (before === null) mocks.query.mockResolvedValue({
      ...detail, beclass: { ...detail.beclass, values: { ...detail.beclass.values, multi_birth_count: null } },
    });
    render(<ClientRegistryPage />);
    fireEvent.click(await screen.findByRole('row', { name: '開啟案件 CASE-001 詳細資料' }));

    const beclass = (await screen.findByRole('heading', { name: '報名問卷資料（BeClass）' })).closest('section') as HTMLElement;
    const birthCount = within(beclass).getByRole('combobox', { name: /胎數（單胞胎／雙胞胎）/ });
    expect(birthCount).toHaveValue(before ?? '單胞胎');
    fireEvent.change(birthCount, { target: { value: after } });
    fireEvent.click(within(beclass).getByRole('button', { name: '儲存' }));
    await waitFor(() => expect(mocks.preview).toHaveBeenCalledWith('CASE-001', 'beclass', { multi_birth_count: after }, 3));
    const information = (await screen.findByRole('heading', { name: 'BeClass 照護與特殊計費' })).closest('section') as HTMLElement;
    expect(within(information).getByText('飲食習慣與中藥接受度')).toBeInTheDocument();
    expect(within(information).getByLabelText('飲食習慣與中藥接受度')).toHaveValue('不吃牛肉');
    expect(information).not.toHaveTextContent('survey_details');
  });

  it('requires confirmation of historical birth impact and refreshes the registered value', async () => {
    const historical = ClientRegistryDetailSchema.parse({
      ...detail,
      beclass: { ...detail.beclass, birth_count_correction_mode: 'historical_service_completed' },
    });
    const changes = { multi_birth_count: '單胞胎' };
    const pending = ['historical_pricing_original_payable_required:assignment:81'];
    mocks.preview.mockResolvedValue({
      owner: 'client_beclass', aggregate_identity: 'CASE-001', current_version: 3,
      before: { multi_birth_count: '雙胞胎' }, after: changes, preview_fingerprint: 'b'.repeat(64),
      historical_impact: {
        client_updates: [], staff_updates: [], client_delta: 0, subsidy_delta: 0, client_exempt: false, pending,
        persons: [{
          assignment_identity: 'assignment:81', staff_id: 1, staff_name: '合成月嫂',
          hours: 8, before_amount: 3600, after_amount: 2400, delta: -1200,
        }],
      },
    });
    mocks.apply.mockResolvedValue({ accounting_pending: pending, readback: changes });
    const readback = vi.fn(async () => ({
      ...historical,
      beclass: { ...historical.beclass, version: 4, values: { ...detail.beclass.values, ...changes } },
    }));
    render(<ClientRegistryDetailEditor detail={historical} onRefresh={readback} onStateChange={vi.fn()} />);
    const form = within(screen.getByRole('region', { name: '報名問卷資料（BeClass）' }));
    fireEvent.change(form.getByLabelText('報名註記'), { target: { value: '未儲存的註記' } });
    fireEvent.change(form.getByLabelText('胎數（單胞胎／雙胞胎）'), { target: { value: changes.multi_birth_count } });
    fireEvent.click(form.getByRole('button', { name: '預覽歷史胎數更正' }));

    const confirmation = await form.findByRole('button', { name: '確認歷史胎數更正' });
    const impact = within(form.getByRole('region', { name: '帳務影響' }));
    expect(impact.getByRole('row', { name: /合成月嫂.*3,600.*2,400.*-1,200/ })).toBeVisible();
    expect(impact.getByText(/缺少可唯一辨識的原月嫂應付/)).toBeVisible();
    expect(mocks.preview).toHaveBeenCalledExactlyOnceWith('CASE-001', 'beclass', changes, 3);
    expect(mocks.apply).not.toHaveBeenCalled();
    expect(readback).not.toHaveBeenCalled();

    fireEvent.click(confirmation);
    expect(await form.findByText('正式胎數已更新為單胞胎。')).toBeVisible();
    expect(form.getByText('待核對帳務')).toBeVisible();
    expect(form.getByLabelText('報名註記')).toHaveValue('未儲存的註記');
    expect(readback).toHaveBeenCalledOnce();
    expect(mocks.apply).toHaveBeenCalledExactlyOnceWith('CASE-001', 'beclass', changes, 3,
      'b'.repeat(64), '', expect.any(String));
  });

  it('disables a financially locked BeClass field before it can produce a 409 preview', async () => {
    mocks.query.mockResolvedValue({
      ...detail,
      beclass: {
        ...detail.beclass,
        field_capabilities: {
          ...detail.beclass.field_capabilities,
          multi_birth_count: {
            owner: 'client_beclass', editable: false,
            reason: 'multi_birth_count_locked_after_service_start',
            options: ['單胞胎', '雙胞胎'],
          },
        },
      },
    });
    render(<ClientRegistryPage />);
    fireEvent.click(await screen.findByRole('row', { name: '開啟案件 CASE-001 詳細資料' }));

    const beclass = (await screen.findByRole('heading', { name: '報名問卷資料（BeClass）' })).closest('section') as HTMLElement;
    expect(within(beclass).getByRole('combobox', { name: /胎數（單胞胎／雙胞胎）/ })).toBeDisabled();
    expect(within(beclass).getByText('服務已開始，胎數會影響費率，不能在此直接修改。')).toBeInTheDocument();
    expect(mocks.preview).not.toHaveBeenCalled();
  });

  it('defaults an unrecorded birth count without posting it with an unrelated BeClass edit', async () => {
    const initial = ClientRegistryDetailSchema.parse({
      ...detail,
      beclass: {
        ...detail.beclass,
        record_id: null,
        source_kind: 'admin_manual',
        version: 0,
        values: Object.fromEntries(Object.keys(detail.beclass.values).map((field) => [field, null])),
      },
      order_information: {
        ...detail.order_information,
        values: Object.fromEntries(Object.keys(detail.order_information.values).map((field) => [field, null])),
      },
    });
    const onStateChange = vi.fn();
    render(<ClientRegistryDetailEditor detail={initial} onRefresh={async () => initial} onStateChange={onStateChange} />);

    const beclass = (await screen.findByRole('heading', { name: '報名問卷資料（BeClass）' })).closest('section') as HTMLElement;
    expect(within(beclass).getByText('資料來源：無 BeClass 匯入紀錄（僅支援後台人工補登；LINE 身分綁定不會自動產生問卷）')).toBeInTheDocument();
    expect(within(beclass).queryByRole('textbox', { name: '報名姓名' })).not.toBeInTheDocument();
    expect(within(beclass).getByRole('textbox', { name: '報名註記' })).toHaveValue('');
    const birth = within(beclass).getByRole('combobox', { name: /胎數（單胞胎／雙胞胎）/ });
    const save = within(beclass).getByRole('button', { name: '儲存' });
    expect(birth).toHaveValue('單胞胎');
    expect(within(beclass).getByText('未登錄，目前依單胞胎計價')).toBeVisible();
    expect(onStateChange).toHaveBeenLastCalledWith({ dirty: false, busy: false });
    fireEvent.change(birth, { target: { value: '雙胞胎' } });
    expect(onStateChange).toHaveBeenLastCalledWith({ dirty: true, busy: false });
    fireEvent.change(birth, { target: { value: '單胞胎' } });
    expect(onStateChange).toHaveBeenLastCalledWith({ dirty: false, busy: false });
    fireEvent.change(within(beclass).getByRole('textbox', { name: '報名註記' }), { target: { value: '只更正備註' } });
    fireEvent.click(save);
    await waitFor(() => expect(mocks.preview).toHaveBeenCalledExactlyOnceWith(
      'CASE-001', 'beclass', { admin_notes: '只更正備註' }, 0,
    ));
    expect(screen.queryByText(/尚未綁定 BeClass/)).not.toBeInTheDocument();
  });

  it('opens a linked case even when it is not on the current roster page', async () => {
    window.location.hash = '#clients?case=CASE-108';
    mocks.list.mockResolvedValue({ items: [], next_cursor: null, next_offset: null });
    mocks.query.mockResolvedValue({ ...detail, case_no: 'CASE-108' });
    render(<ClientRegistryPage />);
    expect(await screen.findByRole('dialog', { name: '案件 CASE-108 詳細資料' })).toBeInTheDocument();
    expect(await screen.findByLabelText('Email')).toHaveValue('hcm@example.com');
    expect(mocks.query).toHaveBeenCalledWith('CASE-108', undefined, true);
    expect(screen.queryByRole('tab', { name: '名冊資料' })).not.toBeInTheDocument();
  });

  it('keeps virtual-account import alongside the merged client roster', () => {
    render(<ClientRegistryPage />);

    fireEvent.click(screen.getByRole('tab', { name: '虛擬帳號匯入' }));

    expect(screen.getByRole('tabpanel', { name: '虛擬帳號匯入' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '匯入舊虛擬帳號' })).toBeInTheDocument();
  });

  it('shows saved change reasons in chronological step order', async () => {
    mocks.history.mockResolvedValue([
      { sequence: 1, event_type: 'order_terms', label: '訂單條件變更', reason: '調整服務地址', actor: 'admin-1', occurred_at: '2026-09-20T08:00:00Z' },
      { sequence: 2, event_type: 'actual_start', label: '實際開始日確認', reason: '確認實際開始日：2026-09-22', actor: 'admin-2', occurred_at: '2026-09-22T09:30:00Z' },
    ]);
    render(<ClientRegistryPage />);

    fireEvent.click(await screen.findByRole('row', { name: '開啟案件 CASE-001 詳細資料' }));
    expect(screen.queryByRole('tab', { name: '變更歷程' })).not.toBeInTheDocument();

    await waitFor(() => expect(mocks.history).toHaveBeenCalledWith('CASE-001'));
    const historyPanel = screen.getByRole('region', { name: '變更歷程' });
    const expandable = historyPanel.querySelector('details')!;
    expect(expandable.open).toBe(false);
    fireEvent.click(historyPanel.querySelector('summary')!);
    const steps = await screen.findAllByRole('listitem');
    expect(steps[0]).toHaveTextContent('1. 訂單條件變更');
    expect(steps[0]).toHaveTextContent('調整服務地址');
    expect(steps[1]).toHaveTextContent('2. 實際開始日確認');
    expect(steps[1]).toHaveTextContent('確認實際開始日：2026-09-22');
    const history = screen.getByRole('region', { name: '變更歷程' });
    expect(history.parentElement?.lastElementChild).toBe(history);
    expect(screen.queryByLabelText('變更歷程案件編號')).not.toBeInTheDocument();
  });

  it('saves only edited care answers while preserving other drafts and invalidating the shared BeClass preview', async () => {
    window.location.hash = '#clients?case=CASE-001';
    mocks.preview.mockImplementation(async (_case, _owner, changes, version) => ({ owner: 'client_beclass', aggregate_identity: 'CASE-001', current_version: version, before: {}, after: changes, preview_fingerprint: 'b'.repeat(64) }));
    render(<ClientRegistryPage />);
    const hcm = await screen.findByLabelText('Email');
    fireEvent.change(hcm, { target: { value: 'unsaved@example.com' } });
    const beclass = screen.getByRole('region', { name: '報名問卷資料（BeClass）' });
    fireEvent.change(within(beclass).getByLabelText('報名註記'), { target: { value: '報名註記草稿' } });
    expect(within(beclass).getByRole('button', { name: '儲存' })).toBeEnabled();
    expect(mocks.preview).not.toHaveBeenCalled();
    expect(mocks.apply).not.toHaveBeenCalled();
    const care = screen.getByRole('region', { name: 'BeClass 照護與特殊計費' });
    fireEvent.change(within(care).getByLabelText('飲食習慣與中藥接受度'), { target: { value: '不吃花生' } });
    expect(within(care).queryByLabelText('三節獎金協調結果')).not.toBeInTheDocument();
    const changes = { dietary_habits: '不吃花生' };
    mocks.query.mockResolvedValue({ ...detail, beclass: { ...detail.beclass, version: 4 }, order_information: { ...detail.order_information, values: { ...detail.order_information.values, ...changes } } });
    fireEvent.click(within(care).getByRole('button', { name: '儲存' }));
    await waitFor(() => expect(mocks.preview).toHaveBeenLastCalledWith('CASE-001', 'beclass', changes, 3));
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledOnce());
    expect(within(care).queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    await screen.findByText('BeClass 照護與特殊計費已儲存。');
    await waitFor(() => expect(mocks.history).toHaveBeenCalledTimes(2));
    expect(mocks.apply.mock.calls[0].slice(0, 4)).toEqual(['CASE-001', 'beclass', changes, 3]);
    expect(hcm).toHaveValue('unsaved@example.com');
    expect(within(beclass).getByLabelText('報名註記')).toHaveValue('報名註記草稿');
    expect(within(beclass).getByRole('button', { name: '儲存' })).toBeEnabled();
    fireEvent.click(within(beclass).getByRole('button', { name: '儲存' }));
    await waitFor(() => expect(mocks.preview).toHaveBeenLastCalledWith('CASE-001', 'beclass', { admin_notes: '報名註記草稿' }, 4));
  });

  it('leaves an untouched imported case unblocked and omits retired historical days box', async () => {
    const imported = ClientRegistryDetailSchema.parse({ ...detail,
      beclass: { ...detail.beclass, values: { ...detail.beclass.values, refund_bank_code: null, refund_account_no: null } },
      import_field_issues: ['refund_bank_code', 'refund_account_no'].map(field => ({ source: 'client_beclass', owner: 'client_beclass', field, source_field: field, code: 'invalid', message: '銀行帳號來源資料有誤，請補正此欄位。' })),
    });
    mocks.query.mockResolvedValue(imported);
    window.location.hash = '#clients?case=CASE-001&field=refund_bank_code&from=workbench';
    render(<StrictMode><UnsavedChangesProvider><ClientRegistryPage /></UnsavedChangesProvider></StrictMode>);
    const bank = await screen.findByLabelText(/^退款銀行及分行代碼/);
    await waitFor(() => expect(bank).toHaveFocus());
    expect(bank).toHaveAttribute('aria-invalid', 'true');
    expect(bank).toHaveValue('');
    expect(screen.queryByRole('region', { name: '歷史訂單實際服務天數與帳務' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '關閉案件詳細資料' }));
    expect(screen.queryByRole('dialog', { name: '尚有未儲存的變更' })).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: '案件 CASE-001 詳細資料' })).not.toBeInTheDocument();
    expect(mocks.apply).not.toHaveBeenCalled();
  });

  it('sends only an explicitly confirmed blank refund field and preserves the other imported issue', async () => {
    let stored = importedRefundDetail();
    mocks.query.mockImplementation(async () => structuredClone(stored));
    mocks.apply.mockImplementation(async (_case, _owner, submitted, version, fingerprint, _reason, key) => {
      stored = { ...stored, beclass: { ...stored.beclass, version: version + 1, values: { ...stored.beclass.values!, ...submitted } },
        import_field_issues: stored.import_field_issues.filter(issue => !Object.hasOwn(submitted, issue.field)),
      };
      return { resulting_version: version + 1, changed_fields: Object.keys(submitted), preview_fingerprint: fingerprint, idempotency_key: key, replayed: false, readback: submitted };
    });
    window.location.hash = '#clients?case=CASE-001';
    render(<UnsavedChangesProvider><ClientRegistryPage /></UnsavedChangesProvider>);
    const bank = await screen.findByRole('textbox', { name: /^退款銀行及分行代碼/ });
    const account = screen.getByLabelText(/^退款帳號（文字/, { selector: 'input' });
    const registration = bank.closest('section')!;
    expect(bank).toHaveValue('');
    expect(account).toHaveValue('');
    expect(bank).toHaveAttribute('aria-invalid', 'true');
    expect(account).toHaveAttribute('aria-invalid', 'true');
    expect(mocks.preview).not.toHaveBeenCalled();

    fireEvent.change(within(registration).getByLabelText(/^三節假日雙薪意願/), { target: { value: '是' } });
    fireEvent.click(within(registration).getByRole('button', { name: '儲存' }));
    await screen.findByText('報名問卷資料（BeClass）已儲存。');
    expect(mocks.preview).toHaveBeenLastCalledWith('CASE-001', 'beclass', { holiday_double_pay: '是' }, 3);
    expect(bank).toHaveAttribute('aria-invalid', 'true');
    expect(account).toHaveAttribute('aria-invalid', 'true');

    const confirmBank = within(bank.closest('label')!).getByRole('button', { name: '確認此欄留空' });
    fireEvent.click(confirmBank);
    expect(confirmBank).toHaveAttribute('aria-pressed', 'true');
    fireEvent.click(within(registration).getByRole('button', { name: '儲存' }));
    await waitFor(() => expect(bank).not.toHaveAttribute('aria-invalid'));
    expect(mocks.preview).toHaveBeenLastCalledWith('CASE-001', 'beclass', { refund_bank_code: null }, 4);
    expect(mocks.apply.mock.calls[1][2]).toEqual({ refund_bank_code: null });
    expect(account).toHaveAttribute('aria-invalid', 'true');
    expect(within(bank.closest('label')!).queryByRole('button', { name: '確認此欄留空' })).not.toBeInTheDocument();
    expect(within(account.closest('label')!).getByRole('button', { name: '確認此欄留空' })).toHaveAttribute('aria-pressed', 'false');
  });

  it('cancels explicit blank intent without clearing source issues or adding nulls to unrelated changes', async () => {
    const imported = importedRefundDetail();
    mocks.query.mockResolvedValue(imported);
    window.location.hash = '#clients?case=CASE-001';
    render(<UnsavedChangesProvider><ClientRegistryPage /></UnsavedChangesProvider>);
    const bank = await screen.findByRole('textbox', { name: /^退款銀行及分行代碼/ });
    const registration = bank.closest('section')!;
    const confirmBank = within(bank.closest('label')!).getByRole('button', { name: '確認此欄留空' });
    fireEvent.click(confirmBank);
    fireEvent.click(screen.getByRole('button', { name: '關閉案件詳細資料' }));
    const warning = screen.getByRole('dialog', { name: '尚有未儲存的變更' });
    fireEvent.click(within(warning).getByRole('button', { name: '繼續編輯' }));
    fireEvent.click(within(registration).getByRole('button', { name: '取消變更' }));
    expect(confirmBank).toHaveAttribute('aria-pressed', 'false');
    expect(bank).toHaveAttribute('aria-invalid', 'true');
    fireEvent.change(within(registration).getByLabelText(/^報名註記/), { target: { value: '只更新註記' } });
    fireEvent.click(within(registration).getByRole('button', { name: '儲存' }));
    await screen.findByText('報名問卷資料（BeClass）已儲存。');
    expect(mocks.preview).toHaveBeenLastCalledWith('CASE-001', 'beclass', { admin_notes: '只更新註記' }, 3);
    expect(mocks.apply.mock.calls[0][2]).toEqual({ admin_notes: '只更新註記' });
    expect(bank).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByLabelText(/^退款帳號（文字/, { selector: 'input' })).toHaveAttribute('aria-invalid', 'true');
  });

  it('keeps blank refund intent and the same operation when a newer version arrives after an unknown Apply', async () => {
    const initial = importedRefundDetail();
    const updated = { ...initial, beclass: { ...initial.beclass, version: 4 } };
    const saved = { ...updated, import_field_issues: updated.import_field_issues.filter(issue => issue.field !== 'refund_bank_code') };
    const onRefresh = vi.fn().mockRejectedValueOnce(new Error('回讀中斷')).mockResolvedValue(saved);
    mocks.apply.mockRejectedValueOnce(new ApiTimeoutError(10000)).mockResolvedValueOnce({ changed_fields: ['refund_bank_code'] });
    const { rerender } = render(<ClientRegistryDetailEditor detail={initial} onRefresh={onRefresh} onStateChange={() => undefined} />);
    const bank = screen.getByRole('textbox', { name: /^退款銀行及分行代碼/ });
    const registration = bank.closest('section')!;
    const confirmBank = within(bank.closest('label')!).getByRole('button', { name: '確認此欄留空' });
    fireEvent.click(confirmBank);
    fireEvent.click(within(registration).getByRole('button', { name: '儲存' }));
    await screen.findByRole('button', { name: '確認同一筆儲存結果' });
    rerender(<ClientRegistryDetailEditor detail={updated} onRefresh={onRefresh} onStateChange={() => undefined} />);
    expect(confirmBank).toHaveAttribute('aria-pressed', 'true');
    expect(confirmBank).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '確認同一筆儲存結果' }));
    await screen.findByText(/已儲存，但最新資料讀取失敗/);
    expect(mocks.apply.mock.calls[0]).toEqual(mocks.apply.mock.calls[1]);
    expect(mocks.preview).toHaveBeenCalledOnce();
    expect(confirmBank).toBeDisabled();
    expect(confirmBank).toHaveAttribute('aria-pressed', 'true');
    fireEvent.click(screen.getByRole('button', { name: '重新讀取已儲存資料' }));
    await screen.findByText('報名問卷資料（BeClass）已儲存。');
    expect(mocks.apply).toHaveBeenCalledTimes(2);
    expect(confirmBank).toHaveAttribute('aria-pressed', 'false');
  });

  it('keeps real edits guarded and preserves them when leaving is cancelled', async () => {
    window.location.hash = '#clients?case=CASE-001';
    render(<UnsavedChangesProvider><ClientRegistryPage /></UnsavedChangesProvider>);
    const notes = await screen.findByLabelText('客戶備註（主檔）');
    fireEvent.change(notes, { target: { value: '尚未儲存的真實編輯' } });
    fireEvent.click(screen.getByRole('button', { name: '關閉案件詳細資料' }));
    const warning = screen.getByRole('dialog', { name: '尚有未儲存的變更' });
    expect(within(warning).getByRole('cell', { name: '尚未儲存的真實編輯' })).toBeInTheDocument();
    expect(within(warning).getByRole('button', { name: '捨棄變更並離開' })).toBeEnabled();
    fireEvent.click(within(warning).getByRole('button', { name: '繼續編輯' }));
    expect(notes).toHaveValue('尚未儲存的真實編輯');
    expect(screen.queryByRole('dialog', { name: '尚有未儲存的變更' })).not.toBeInTheDocument();
    fireEvent.click(within(notes.closest('section')!).getByRole('button', { name: '取消變更' }));
    fireEvent.click(screen.getByRole('button', { name: '關閉案件詳細資料' }));
    expect(screen.queryByRole('dialog', { name: '尚有未儲存的變更' })).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: '案件 CASE-001 詳細資料' })).not.toBeInTheDocument();
    expect(mocks.apply).not.toHaveBeenCalled();
  });

  it('shows changes before discarding drafts from the drawer or tabs', async () => {
    window.location.hash = '#clients?case=CASE-001';
    render(<UnsavedChangesProvider><ClientRegistryPage /></UnsavedChangesProvider>);
    fireEvent.change(await screen.findByLabelText('客戶備註（主檔）'), { target: { value: '尚未儲存' } });
    fireEvent.click(screen.getByRole('button', { name: '關閉案件詳細資料' }));
    const warning = () => screen.getByRole('dialog', { name: '尚有未儲存的變更' });
    expect(within(warning()).getByRole('cell', { name: '尚未儲存' })).toBeInTheDocument();
    fireEvent.click(within(warning()).getByRole('button', { name: '繼續編輯' }));
    fireEvent.click(screen.getByRole('tab', { name: '虛擬帳號匯入' }));
    expect(warning()).toBeInTheDocument();
    fireEvent.click(within(warning()).getByRole('button', { name: '繼續編輯' }));
    expect(screen.getByLabelText('客戶備註（主檔）')).toHaveValue('尚未儲存');
    fireEvent.click(screen.getByRole('button', { name: '關閉案件詳細資料' }));
    const discard = within(warning()).getByRole('button', { name: '捨棄變更並離開' });
    await waitFor(() => expect(discard).toBeEnabled());
    fireEvent.click(discard);
    expect(screen.queryByRole('dialog', { name: '案件 CASE-001 詳細資料' })).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: '尚有未儲存的變更' })).not.toBeInTheDocument();
    expect(mocks.apply).not.toHaveBeenCalled();
  });

  it.each([false, true])('saves a client change from the warning (previous check rejected: %s)', async (previewed) => {
    let acknowledge!: () => void;
    let finishReadback!: () => void;
    const receipt = new Promise<void>(resolve => { acknowledge = resolve; });
    const readback = new Promise<void>(resolve => { finishReadback = resolve; });
    const savedDetail = { ...detail, client: { ...detail.client, version: 3,
      values: { ...detail.client.values, phone: '0933333333' } } };
    mocks.query.mockResolvedValueOnce(detail).mockImplementation(async () => { await readback; return savedDetail; });
    mocks.apply.mockReturnValue(receipt);
    window.location.hash = '#clients?case=CASE-001';
    render(<UnsavedChangesProvider><ClientRegistryPage /></UnsavedChangesProvider>);
    const phone = await screen.findByLabelText('電話（手機／市話）');
    fireEvent.change(phone, { target: { value: '0933333333' } });
    if (previewed) {
      mocks.preview.mockRejectedValueOnce(new ApiHttpError(409, 'registry_version_stale', '先前資料版本已更新'));
      fireEvent.click(within(phone.closest('section')!).getByRole('button', { name: '儲存' }));
      await screen.findByText(/先前資料版本已更新（registry_version_stale）/);
      expect(mocks.apply).not.toHaveBeenCalled();
    }
    fireEvent.click(screen.getByRole('button', { name: '關閉案件詳細資料' }));
    const warning = () => screen.getByRole('dialog', { name: '尚有未儲存的變更' });
    const save = within(warning()).getByRole('button', { name: '儲存變更並離開' });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledOnce());
    expect(phone).toBeInTheDocument();
    expect(mocks.query).toHaveBeenCalledOnce();
    await act(async () => { acknowledge(); await receipt; });
    await waitFor(() => expect(mocks.query).toHaveBeenCalledTimes(2));
    expect(phone).toBeInTheDocument();
    expect(within(warning()).getByRole('button', { name: '捨棄變更並離開' })).toBeDisabled();
    await act(async () => { finishReadback(); await readback; });
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(mocks.apply).toHaveBeenCalledOnce();
    expect(mocks.preview).toHaveBeenCalledTimes(previewed ? 2 : 1);
    expect(mocks.apply.mock.calls[0].slice(0, 5)).toEqual(['CASE-001', 'profile', { phone: '0933333333' }, 2, 'a'.repeat(64)]);
    fireEvent.click(screen.getByRole('row', { name: '開啟案件 CASE-001 詳細資料' }));
    expect(await screen.findByLabelText('電話（手機／市話）')).toHaveValue('0933333333');
  });

  it('does not apply or leave when the warning-triggered backend preview rejects the changes', async () => {
    mocks.preview.mockRejectedValue(new ApiHttpError(422, 'invalid_phone', '電話格式不符'));
    window.location.hash = '#clients?case=CASE-001';
    render(<UnsavedChangesProvider><ClientRegistryPage /></UnsavedChangesProvider>);
    const phone = await screen.findByLabelText('電話（手機／市話）');
    fireEvent.change(phone, { target: { value: '0933333333' } });
    fireEvent.click(screen.getByRole('button', { name: '關閉案件詳細資料' }));
    const warning = screen.getByRole('dialog', { name: '尚有未儲存的變更' });
    const save = within(warning).getByRole('button', { name: '儲存變更並離開' });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);
    await screen.findByText(/電話格式不符/);
    expect(mocks.apply).not.toHaveBeenCalled();
    expect(phone).toHaveValue('0933333333');
    expect(warning).toBeInTheDocument();
  });

  it('saves questionnaire and care changes using the fresh shared owner version between writes', async () => {
    let stored = structuredClone(detail);
    mocks.query.mockImplementation(async () => structuredClone(stored));
    mocks.preview.mockImplementation(async (_caseNo, _owner, changes, version) => ({
      owner: 'client_beclass', aggregate_identity: 'CASE-001', current_version: version,
      before: {}, after: changes, preview_fingerprint: 'b'.repeat(64),
    }));
    mocks.apply.mockImplementation(async (_caseNo, _owner, changes) => {
      stored.beclass.version += 1;
      if ('admin_notes' in changes) Object.assign(stored.beclass.values, changes);
      else Object.assign(stored.order_information.values, changes);
      return {};
    });
    window.location.hash = '#clients?case=CASE-001';
    render(<UnsavedChangesProvider><ClientRegistryPage /></UnsavedChangesProvider>);
    fireEvent.change(await screen.findByLabelText('報名註記'), { target: { value: '合成報名註記' } });
    fireEvent.change(screen.getByLabelText('飲食習慣與中藥接受度'), { target: { value: '合成測試變更' } });
    fireEvent.click(screen.getByRole('button', { name: '關閉案件詳細資料' }));
    const warning = screen.getByRole('dialog', { name: '尚有未儲存的變更' });
    const save = within(warning).getByRole('button', { name: '儲存變更並離開' });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);
    await waitFor(() => expect(screen.queryByRole('dialog', { name: '案件 CASE-001 詳細資料' })).not.toBeInTheDocument());
    expect(warning).not.toBeInTheDocument();
    expect(mocks.apply).toHaveBeenCalledTimes(2);
    expect(mocks.preview.mock.calls.map(call => call[3])).toEqual([3, 4]);
    expect(mocks.apply.mock.calls.map(call => call[3])).toEqual([3, 4]);
    expect(stored.beclass.values.admin_notes).toBe('合成報名註記');
    expect(stored.order_information.values.dietary_habits).toBe('合成測試變更');
  });

  it('locks closing during Apply and retries only readback after confirmed commit', async () => {
    window.location.hash = '#clients?case=CASE-001';
    let finish: (() => void) | undefined;
    mocks.apply.mockImplementation(() => new Promise<void>((resolve) => { finish = resolve; }));
    render(<ClientRegistryPage />);
    const phone = await screen.findByLabelText('電話（手機／市話）');
    fireEvent.change(phone, { target: { value: '0933333333' } });
    const profile = phone.closest('section')!;
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledOnce());
    expect(within(profile).getByRole('button', { name: '儲存' })).toBeDisabled();
    mocks.query.mockRejectedValueOnce(new Error('讀取暫時失敗'));
    expect(within(profile).queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '關閉案件詳細資料' })).toBeDisabled();
    await act(async () => { finish?.(); });
    expect(await screen.findByText(/已儲存，但最新資料讀取失敗/)).toHaveClass('ui-feedback-banner--warning');
    expect(screen.getByRole('button', { name: '關閉案件詳細資料' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '重新讀取已儲存資料' }));
    expect(await screen.findByText('客戶主檔已儲存。')).toHaveClass('ui-feedback-banner--success');
    expect(mocks.apply).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.getByRole('button', { name: '關閉案件詳細資料' })).toBeEnabled());
  });

  it('keeps an unknown Apply outcome open and confirms it with the same idempotency key', async () => {
    window.location.hash = '#clients?case=CASE-001';
    mocks.apply.mockRejectedValueOnce(new Error('連線中斷'));
    render(<ClientRegistryPage />);
    const phone = await screen.findByLabelText('電話（手機／市話）');
    fireEvent.change(phone, { target: { value: '0933333333' } });
    const profile = phone.closest('section')!;
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledOnce());
    expect(within(profile).getByRole('button', { name: '儲存' })).toBeDisabled();
    expect(within(profile).queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    await screen.findByRole('button', { name: '確認同一筆儲存結果' });
    expect(screen.getByText(/請核對結果；重試使用同一筆操作識別/)).toHaveClass('ui-feedback-banner--warning');
    expect(screen.getByRole('button', { name: '關閉案件詳細資料' })).toBeDisabled();
    mocks.query.mockRejectedValueOnce(new Error('回讀中斷'));
    fireEvent.click(screen.getByRole('button', { name: '確認同一筆儲存結果' }));
    await screen.findByRole('button', { name: '重新讀取已儲存資料' });
    expect(screen.queryByRole('button', { name: '確認同一筆儲存結果' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重新讀取已儲存資料' }));
    await screen.findByText('客戶主檔已儲存。');
    expect(mocks.apply.mock.calls[0]).toEqual(mocks.apply.mock.calls[1]);
    expect(mocks.preview).toHaveBeenCalledTimes(1);
  });

  it('hides duplicate case pricing only for a persisted segmented service agreement', () => {
    const data = {
      case_no: 'CASE-001', order_version: 1, scheduling_version: 1, scheduling_generation: 0,
      client_finance_version: 1, payroll_version: 1, service_data_locked: false,
      terms: { planned_start_date: '2025-01-02', service_days: 2, service_hours_per_day: 24,
        requires_cooking: false, floor_fee_ntd: 0, service_time: {start_time: '08:00:00', end_time: '08:00:00', end_day_offset: 1} },
    };
    const ordinary = ClientRegistryDetailSchema.parse({...detail, order_terms: {status: 'ready', code: null, field_capabilities: {}, data}});
    const segmented = ClientRegistryDetailSchema.parse({...ordinary, order_terms: {...ordinary.order_terms, data: {...data, terms: {...data.terms,
      ordered_pricing_choices: [
        {service_days: 1, daily_hours: '24', identity_name: '非市民', client: {covered: 0, excess: 350}, payroll: {covered: 0, excess: 320}},
        {service_days: 1, daily_hours: '8', identity_name: '補助市民', client: {covered: 250, excess: 320}, payroll: {covered: 250, excess: 320}},
      ],
      service_day_quotas: [{service_days: 1, daily_hours: '24'}, {service_days: 1, daily_hours: '8'}],
    }}}});
    const refresh = async () => ordinary;
    const state = () => undefined;
    const {rerender} = render(<ClientRegistryDetailEditor detail={ordinary} onRefresh={refresh} onStateChange={state} />);
    expect(screen.getByRole('region', {name: '個案計價調整'})).toBeVisible();
    rerender(<ClientRegistryDetailEditor detail={segmented} onRefresh={refresh} onStateChange={state} />);
    expect(screen.queryByRole('region', {name: '個案計價調整'})).not.toBeInTheDocument();
    expect(screen.getByRole('button', {name: '訂單條款已儲存'})).toBeVisible();
  });

  it('displays the saved deposit from the registry refresh after a Terms correction', async () => {
    window.location.hash = '#clients?case=CASE-001';
    const before = {
      ...detail,
      order_terms: { status: 'ready', code: null, field_capabilities: {}, data: {
        case_no: 'CASE-001', order_version: 1, scheduling_version: 1, scheduling_generation: 0,
        client_finance_version: 1, payroll_version: 1, service_data_locked: true,
        floor_fee_correction_available: true, terms: {
          planned_start_date: '2025-01-02', service_days: 30, service_hours_per_day: 8,
          requires_cooking: false, floor_fee_ntd: 0, service_time: { start_time: null, end_time: null, end_day_offset: null },
        },
      } },
      finance: { status: 'ready', code: null, values: {
        virtual_account: null, service_unit_price_ntd: 350, service_hours: 240,
        customer_payable_total_ntd: 6000, deposit_amount_ntd: 6000, first_payment_amount_ntd: 0,
        second_payment_amount_ntd: 0, received_total_ntd: 6000, customer_balance_ntd: 0,
        subsidy_return_amount_ntd: null, subsidy_return_due_date: null, subsidy_return_status: null,
      } },
    };
    mocks.query.mockResolvedValue(before);
    render(<ClientRegistryPage />);
    const deposit = await screen.findByText('定金金額');
    expect(deposit.nextElementSibling).toHaveTextContent('6000');

    mocks.query.mockResolvedValue({ ...before, finance: { ...before.finance, values: {
      ...before.finance.values, deposit_amount_ntd: 7200, customer_payable_total_ntd: 7200, customer_balance_ntd: 1200,
    } } });
    fireEvent.click(screen.getByRole('button', { name: '訂單條款已儲存' }));
    await waitFor(() => expect(screen.getByText('定金金額').nextElementSibling).toHaveTextContent('7200'));
    expect(screen.getByText('已入帳金額').nextElementSibling).toHaveTextContent('6000');
  });

  it('keeps the operation busy when a new owner version renders before readback finishes', async () => {
    let finish: (() => void) | undefined;
    const editState = vi.fn();
    function Harness() {
      const [current, setCurrent] = useState(() => ClientRegistryDetailSchema.parse(detail));
      const refresh = async () => {
        const updated = { ...current, client: { ...current.client, version: 3, values: { ...current.client.values, phone: '0933333333' } } };
        setCurrent(updated);
        await new Promise<void>((resolve) => { finish = resolve; });
        return updated;
      };
      return <ClientRegistryDetailEditor detail={current} onRefresh={refresh} onStateChange={editState} />;
    }
    render(<Harness />);
    const phone = screen.getByLabelText('電話（手機／市話）');
    const profile = phone.closest('section')!;
    fireEvent.change(phone, { target: { value: '0933333333' } });
    fireEvent.click(within(profile).getByRole('button', { name: '儲存' }));
    await waitFor(() => expect(mocks.apply).toHaveBeenCalledOnce());
    expect(within(profile).getByRole('button', { name: '儲存' })).toBeDisabled();
    expect(within(profile).queryByRole('button', { name: '確認儲存' })).not.toBeInTheDocument();
    await waitFor(() => expect(finish).toBeDefined());
    expect(editState).toHaveBeenLastCalledWith(expect.objectContaining({ busy: true }));
    await act(async () => { finish?.(); });
    await screen.findByText('客戶主檔已儲存。');
    await waitFor(() => expect(editState).toHaveBeenLastCalledWith({ dirty: false, busy: false }));
    expect(phone).toHaveValue('0933333333');
  });

  it('retries drawer history independently while preserving the profile draft', async () => {
    window.location.hash = '#clients?case=CASE-001';
    mocks.history.mockRejectedValueOnce(new Error('歷程暫時無法讀取')).mockResolvedValue([
      { sequence: 1, event_type: 'client_profile', label: '客戶資料修正', reason: '已核對電話', actor: 'admin-1', occurred_at: '2026-10-13T08:00:00Z' },
    ]);
    render(<ClientRegistryPage />);
    const notes = await screen.findByLabelText('客戶備註（主檔）');
    fireEvent.change(notes, { target: { value: '尚未儲存的草稿' } });
    fireEvent.click(screen.getByRole('region', { name: '變更歷程' }).querySelector('summary')!);
    const retryHistory = await screen.findByRole('button', { name: '重新讀取變更歷程' });
    await waitFor(() => expect(retryHistory).toBeEnabled());
    fireEvent.click(retryHistory);
    await screen.findByText('已核對電話');
    expect(notes).toHaveValue('尚未儲存的草稿');
    expect(mocks.history.mock.calls).toEqual([['CASE-001'], ['CASE-001']]);
    expect(mocks.apply).not.toHaveBeenCalled();
    expect(mocks.preview).not.toHaveBeenCalled();
  });

  it('keeps a previous case history response out of the newly selected case', async () => {
    let finish: ((value: unknown[]) => void) | undefined;
    mocks.history.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; })).mockResolvedValue([
      { sequence: 1, event_type: 'client_profile', label: '客戶資料修正', reason: '第二案紀錄', actor: 'admin-2', occurred_at: '2026-10-13T08:00:00Z' },
    ]);
    const first = ClientRegistryDetailSchema.parse(detail);
    const second = { ...first, case_no: 'CASE-002' };
    const { rerender } = render(<ClientRegistryDetailEditor key="CASE-001" detail={first} onRefresh={async () => first} onStateChange={() => undefined} />);
    await waitFor(() => expect(mocks.history).toHaveBeenCalledWith('CASE-001'));
    expect(screen.getByText('正在載入變更歷程…')).toBeInTheDocument();
    rerender(<ClientRegistryDetailEditor key="CASE-002" detail={second} onRefresh={async () => second} onStateChange={() => undefined} />);
    await screen.findByText('第二案紀錄');
    await act(async () => { finish?.([{ sequence: 1, event_type: 'client_profile', label: '客戶資料修正', reason: '第一案晚回應', actor: 'admin-1', occurred_at: '2026-10-13T08:00:00Z' }]); });
    expect(screen.queryByText('第一案晚回應')).not.toBeInTheDocument();
    expect(screen.getByText('第二案紀錄')).toBeInTheDocument();
  });

  it('previews subsidy identity pricing before explicit manager confirmation and reloads the saved identity', async () => {
    const base = ClientRegistryDetailSchema.parse(detail);
    const citizen = {
      ...base,
      client: {
        ...base.client,
        values: { ...base.client.values, identity_status: '一般市民' },
        field_capabilities: {
          ...base.client.field_capabilities,
          identity_status: { owner: 'client_profile', editable: true, reason: null, options: ['補助市民'] },
        },
      },
    } satisfies typeof base;
    const saved = {
      ...citizen,
      client: {
        ...citizen.client, version: 3,
        values: { ...citizen.client.values, identity_status: '補助市民' },
        field_capabilities: {
          ...citizen.client.field_capabilities,
          identity_status: { ...citizen.client.field_capabilities.identity_status, options: ['一般市民'] },
        },
      },
    };
    const onRefresh = vi.fn().mockResolvedValue(saved);
    mocks.preview.mockResolvedValue({
      owner: 'client_profile', aggregate_identity: 'CASE-001', current_version: 2,
      before: { identity_status: '一般市民' }, after: { identity_status: '補助市民' },
      preview_fingerprint: 'a'.repeat(64),
      identity_pricing_impact: {
        before: { client_amount: 48000, staff_total_amount: 48000, subsidy_amount: 12000 },
        after: { client_amount: 12000, staff_total_amount: 54000, subsidy_amount: 42000 },
      },
    });
    mocks.apply.mockResolvedValue({ readback: { identity_status: '補助市民' } });
    render(<ClientRegistryDetailEditor detail={citizen} onRefresh={onRefresh} onStateChange={() => undefined} />);
    fireEvent.change(screen.getByLabelText(/補助身分/), { target: { value: '補助市民' } });
    fireEvent.click(screen.getByRole('button', { name: '預覽身分轉換' }));
    await screen.findByRole('button', { name: '確認補助資格並儲存' });
    expect(mocks.preview).toHaveBeenCalledWith('CASE-001', 'profile', { identity_status: '補助市民' }, 2);
    expect(mocks.apply).not.toHaveBeenCalled();
    expect(screen.getByText('確認補助資格後才儲存')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '確認補助資格並儲存' }));
    await waitFor(() => expect(onRefresh).toHaveBeenCalledTimes(1));
    expect(mocks.apply).toHaveBeenCalledWith('CASE-001', 'profile', { identity_status: '補助市民' }, 2,
      'a'.repeat(64), '管理員已確認補助市民資格', expect.any(String));
  });

  it('pauses identity conversion with active candidate contacts until the recontact warning is reviewed', async () => {
    const base = ClientRegistryDetailSchema.parse(detail);
    const social = {
      ...base,
      client: { ...base.client, values: { ...base.client.values, identity_status: '補助市民' },
        field_capabilities: { ...base.client.field_capabilities, identity_status: {
          owner: 'client_profile', editable: true, reason: null, options: ['一般市民'],
        } } },
    } satisfies typeof base;
    mocks.preview.mockResolvedValue({
      owner: 'client_profile', aggregate_identity: 'CASE-001', current_version: 2,
      before: { identity_status: '補助市民' }, after: { identity_status: '一般市民' },
      preview_fingerprint: 'a'.repeat(64), candidate_recontact_required: true,
    });
    mocks.apply.mockResolvedValue({ readback: { identity_status: '一般市民' } });
    const onRefresh = vi.fn().mockResolvedValue({
      ...social, client: { ...social.client, version: 3, values: { ...social.client.values, identity_status: '一般市民' } },
    });
    render(<ClientRegistryDetailEditor detail={social} onRefresh={onRefresh} onStateChange={() => undefined} />);
    fireEvent.change(screen.getByLabelText(/補助身分/), { target: { value: '一般市民' } });
    fireEvent.click(within(screen.getByRole('region', { name: '客戶主檔' })).getByRole('button', { name: '儲存' }));
    expect(await screen.findByText(/身分轉換後請確認是否需重新寄送更新後的案件資訊及詢問期間/)).toHaveClass('ui-feedback-banner--warning');
    expect(mocks.apply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '確認身分轉換並儲存' }));
    await waitFor(() => expect(onRefresh).toHaveBeenCalledTimes(1));
    expect(mocks.apply).toHaveBeenCalledTimes(1);
  });

  it('shows disabled district field for read-only citizen detail and hides it for non-citizen', () => {
    const base = ClientRegistryDetailSchema.parse(detail);
    const readOnlyCitizen = {
      ...base,
      client: {
        ...base.client,
        values: { ...base.client.values, district: '東區', identity_status: '一般市民' },
        field_capabilities: {
          ...base.client.field_capabilities,
          district: { owner: 'client_profile', editable: false, reason: 'read_only_role', options: ['東區', '北區', '香山'] },
        },
      },
    } satisfies typeof base;
    const { rerender } = render(<ClientRegistryDetailEditor detail={readOnlyCitizen} onRefresh={async () => readOnlyCitizen} onStateChange={() => undefined} />);
    const districtSelect = screen.getByLabelText(/區域/);
    expect(districtSelect).toBeDisabled();
    expect(districtSelect).toHaveValue('東區');

    const nonCitizen = {
      ...base,
      client: {
        ...base.client,
        values: { ...base.client.values, district: null, identity_status: '非市民' },
        field_capabilities: {
          ...base.client.field_capabilities,
          district: { owner: 'client_profile', editable: false, reason: 'non_citizen_not_applicable', options: null },
        },
      },
    } satisfies typeof base;
    rerender(<ClientRegistryDetailEditor detail={nonCitizen} onRefresh={async () => nonCitizen} onStateChange={() => undefined} />);
    expect(screen.queryByLabelText(/區域/)).not.toBeInTheDocument();
  });
});

vi.mock('../../../../../../../api/finance_import/finance_accounting_client', () => ({financeAccountingClient: {query: vi.fn().mockRejectedValue(new Error('synthetic unavailable summary'))}}));

it('switches to 已核准待建案市民 tab and displays citizens awaiting case creation', async () => {
  sessionClient.setSession('session-token', { id: 1, username: 'admin', display_name: 'Admin', role: 'system_admin' });
  mocks.list.mockResolvedValue({ items: [], next_cursor: null });
  mocks.approvedPendingCase.mockResolvedValue({
    items: [{
      client_id: 291,
      registration_id: 44,
      name: '王小美',
      phone: '0911222333',
      identity_status: '一般市民',
      created_at: '2026-12-16T05:00:00Z',
      approved_at: '2026-12-16T05:00:00Z',
      has_questionnaire: true,
      line_bound: true,
    }],
    total: 1,
    next_offset: null,
  });

  render(
    <UnsavedChangesProvider>
      <AdminOperationsViewProvider>
        <ClientRegistryPage />
      </AdminOperationsViewProvider>
    </UnsavedChangesProvider>,
  );

  fireEvent.click(screen.getByRole('tab', { name: '已核准待建案市民' }));
  expect(await screen.findByText('王小美')).toBeInTheDocument();
  expect(screen.getByText('已建問卷（待匯入建案後關聯）')).toBeInTheDocument();
});
