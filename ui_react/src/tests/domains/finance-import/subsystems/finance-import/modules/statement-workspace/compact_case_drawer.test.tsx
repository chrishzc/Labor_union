import {financeQueryError} from '../../../../../../fixtures/finance/typed_query_error';
/**
 * File: compact_case_drawer.test.tsx
 * Description: 案件精簡抽屜之帳務呈現、方案確認、退款沖抵與核對整合測試。
 */
import {act,fireEvent,render,screen,waitFor,within} from '@testing-library/react';
import { useSyncExternalStore } from 'react';
import {readFileSync} from 'node:fs';
import {z} from 'zod';
import {transport} from '../../../../../../../api/shared/transport';
import {AdminPublicSchema,sessionClient} from '../../../../../../../api/auth/session_client';
import {afterEach,beforeEach,describe,expect,it,vi} from 'vitest';
import {FinanceCaseAccounting} from '../../../../../../../components/FinanceCaseAccounting';
import {ClientRegistryAccountingSummary} from '../../../../../../../components/ClientRegistryAccountingSummary';
import {subsidyPeriodClient} from '../../../../../../../api/government_subsidy/period_reconciliation_client';
import {FinanceSubsidyPlanForm} from '../../../../../../../components/FinanceSubsidyPlanForm';
import {UnsavedChangesProvider} from '../../../../../../../components/UnsavedChanges';
import {financeAccountingClient,type CaseAccounting} from '../../../../../../../api/finance_import/finance_accounting_client';
import {paymentOverdueReminderClient,type CasePaymentReminder} from '../../../../../../../api/line_order_groups/payment_overdue_reminder_client';
import {ordersQueryClient} from '../../../../../../../api/orders/order_query_client';
import {clientRegistryClient} from '../../../../../../../api/client_registry/client_registry_client';
import {caseVirtualAccountClient} from '../../../../../../../api/client_finance/case_virtual_account_client';
import {accountingPricingClient,type UnsettledAdjustment} from '../../../../../../../api/client_finance/accounting_pricing_client';
import {clientReceiptQueryClient} from '../../../../../../../api/client_finance/client_receipt_query_client';
import {ApiDecodeError,ApiHttpError,ApiNetworkError} from '../../../../../../../api/shared/typed_errors';
import {notifyCaseAccountingChanged} from '../../../../../../../api/shared/case_accounting_changes';
import {financeImportQueryClient} from '../../../../../../../api/finance_import/finance_import_query_client';
import {clientReceiptReconciliationClient} from '../../../../../../../api/client_finance/client_receipt_reconciliation_client';
import {clientRefundReturnClient,clientSettlementRemediationClient} from '../../../../../../../api/client_finance/client_settlement_remediation_client';
import {financeImportCorrectionClient} from '../../../../../../../api/finance_import/finance_import_correction_client';
import {orderTermsMutationClient} from '../../../../../../../api/orders/order_terms_mutation_client';
import {orderCancellationClient,type OrderCancellationQuery} from '../../../../../../../api/orders/order_cancellation_client';
import {orderMutationFlowStore} from '../../../../../../../adapters/orders/order_mutation_flow_store';
import type {FinanceBankTransaction} from '../../../../../../../api/finance_import/finance_import_query_schemas';
import {differenceResolutionClient} from '../../../../../../../api/client_finance/difference_resolution_client';
import {monthlyAccountingClient} from '../../../../../../../api/finance_import/monthly_accounting_client';
vi.mock('../../../../../../../api/finance_import/finance_import_query_client',()=>({financeImportQueryClient:{listBankTransactions:vi.fn(),pairBankTransaction:vi.fn()}}));
vi.mock('../../../../../../../api/client_finance/client_receipt_reconciliation_client',()=>({clientReceiptReconciliationClient:{preview:vi.fn(),apply:vi.fn()}}));
vi.mock('../../../../../../../api/finance_import/finance_accounting_client',()=>({financeAccountingClient:{query:vi.fn(),saveSubsidyPlan:vi.fn(),subsidyPlan:vi.fn(),previewSubsidyPlan:vi.fn(),confirmArrangement:vi.fn(),manualSupplement:vi.fn()}}));
const { retiredSendCase } = vi.hoisted(() => ({ retiredSendCase: vi.fn() }));
vi.mock('../../../../../../../api/line_order_groups/payment_overdue_reminder_client',()=>({paymentOverdueReminderClient:{case:vi.fn(),sendCase:retiredSendCase}}));
vi.mock('../../../../../../../api/orders/order_query_client',()=>({ordersQueryClient:{getOrderDetail:vi.fn()}}));
vi.mock('../../../../../../../api/client_registry/client_registry_client',()=>({clientRegistryClient:{query:vi.fn()}}));
vi.mock('../../../../../../../api/client_finance/case_virtual_account_client',()=>({caseVirtualAccountClient:{query:vi.fn()}}));
vi.mock('../../../../../../../api/client_finance/client_receipt_query_client',()=>({clientReceiptQueryClient:{query:vi.fn()}}));
vi.mock('../../../../../../../api/client_finance/difference_resolution_client',()=>({differenceResolutionClient:{staff:vi.fn().mockResolvedValue({case_no:'115000701',items:[],events:[]}),payroll:vi.fn().mockResolvedValue({case_no:'115000701',version:0,items:[],events:[]}),client:vi.fn().mockResolvedValue({case_no:'115000701',version:0,items:[],events:[]}),apply:vi.fn(),syncHistoricalBaseline:vi.fn()}}));
vi.mock('../../../../../../../api/client_finance/accounting_pricing_client',async importOriginal=>{const actual=await importOriginal<typeof import('../../../../../../../api/client_finance/accounting_pricing_client')>();return {...actual,accountingPricingClient:{...actual.accountingPricingClient,queryCase:vi.fn(),unsettledAdjustment:vi.fn(),applyUnsettledAdjustment:vi.fn()}};});
vi.mock('../../../../../../../api/government_subsidy/period_reconciliation_client',()=>({subsidyPeriodClient:{caseCoverage:vi.fn()}}));
vi.mock('../../../../../../../api/finance_import/monthly_accounting_client',async importOriginal=>{const actual=await importOriginal<typeof import('../../../../../../../api/finance_import/monthly_accounting_client')>();return {...actual,monthlyAccountingClient:{...actual.monthlyAccountingClient,marker:vi.fn().mockResolvedValue(null),mark:vi.fn()}};});
vi.mock('../../../../../../../components/StaffOverpaymentRecoveryActions',()=>({StaffOverpaymentRecoveryActions:({recoveryIdentity}:{recoveryIdentity:string})=><section aria-label="月嫂追償核對">{recoveryIdentity}</section>}));
import { AdminOperationsViewProvider, useAdminOperationsViews } from '../../../../../../../pages/admin_operations_view_cache';
function WorkbenchRevision() {
  const views = useAdminOperationsViews();
  const revision = useSyncExternalStore(views.subscribeWorkbench, views.getWorkbenchRevision);
  return <output aria-label="待辦快取版本">{revision}</output>;
}
const caseNo='115000701';
const plan={case_no:caseNo,version:0,events:[]};
async function openAdvancedTools(){
 const summary=await screen.findByText('進階／歷史操作');
 if(!summary.closest('details')?.hasAttribute('open'))fireEvent.click(summary);
}
it('案件主操作只留計價與差額，補登預設收合', async () => {
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  const primary = await screen.findByLabelText('案件主要操作');
  expect(within(primary).getAllByRole('button').map(button => button.textContent)).toEqual([
    '調整服務與計價參數','差額調整',
  ]);
  const advanced = screen.getByText('進階／歷史操作');
  expect(advanced.closest('details')).not.toHaveAttribute('open');
  expect(screen.queryByRole('button',{name:'手動補登款項'})).not.toBeInTheDocument();
  fireEvent.click(advanced);
  fireEvent.click(screen.getByRole('button',{name:'手動補登款項'}));
  expect(screen.getByRole('region',{name:'手動補登款項'})).toBeVisible();
});
const unchangedAdjustment = {
  status: 'not_needed', reason_code: null, preview_fingerprint: null,
  client_before_ntd: null, client_after_ntd: null, payroll_before_ntd: null, payroll_after_ntd: null,
  client_paid_ntd: null, payroll_paid_ntd: null, client_rows: [], payroll_rows: [],
} as const satisfies UnsettledAdjustment;

const modernAdjustment = {
  ...unchangedAdjustment, status: 'ready', reason_code: 'protected_accounting_difference',
  preview_fingerprint: 'a'.repeat(64),
  client_before_ntd: 36000, client_after_ntd: 19200, payroll_before_ntd: 36000, payroll_after_ntd: 19200,
  client_paid_ntd: 6000, payroll_paid_ntd: 0,
  client_rows: [{ obligation_identity: 'client:1', payment_stage: 'first', before_ntd: 30000,
    after_ntd: 13200, paid_ntd: 0, remaining_before_ntd: 30000, remaining_after_ntd: 13200 }],
  payroll_rows: [
    { obligation_identity: 'payroll:7', staff_id: 7, before_ntd: 18000, after_ntd: 9600, paid_ntd: 0, remaining_before_ntd: 18000, remaining_after_ntd: 9600 },
    { obligation_identity: 'payroll:9', staff_id: 9, before_ntd: 18000, after_ntd: 9600, paid_ntd: 0, remaining_before_ntd: 18000, remaining_after_ntd: 9600 },
  ],
} as const satisfies UnsettledAdjustment;

it('現行方案二縮短服務：保留原本金及已收訂金，僅在重新預覽並人工確認後更正、回讀', async () => {
  const base = { ...facts(), historical_stages: false, scheme: 'advance' as const };
  vi.mocked(financeAccountingClient.query).mockResolvedValue(base);
  const check = vi.mocked(accountingPricingClient.unsettledAdjustment).mockResolvedValue(modernAdjustment);
  const apply = vi.mocked(accountingPricingClient.applyUnsettledAdjustment).mockImplementation(async () => {
    check.mockResolvedValue(unchangedAdjustment);
    notifyCaseAccountingChanged(caseNo);
    return unchangedAdjustment;
  });
  const onChanged = vi.fn();
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded onChanged={onChanged} />);
  const open = await screen.findByRole('button', { name: '預覽帳務更正' });
  expect(check).toHaveBeenCalledTimes(1);
  expect(apply).not.toHaveBeenCalled();
  fireEvent.click(open);
  const preview = await screen.findByLabelText('帳務更正預覽');
  expect(check).toHaveBeenCalledTimes(2);
  expect(within(preview).getAllByText('原 NT$ 36,000 → 試算 NT$ 19,200')).toHaveLength(2);
  expect(within(preview).getByText('NT$ 6,000')).toBeVisible();
  expect(within(preview).getByText('NT$ 0')).toBeVisible();
  const rows = within(within(preview).getByLabelText('逐筆帳務差額')).getAllByRole('listitem');
  expect(rows).toHaveLength(3);
  expect(rows[0]).toHaveTextContent('第一期');
  expect(rows[0]).toHaveTextContent('NT$ 13,200');
  for (const row of rows.slice(1)) expect(row).toHaveTextContent('NT$ 9,600');
  expect(apply).not.toHaveBeenCalled();
  const confirm = within(preview).getByRole('button', { name: '確認更正未結清帳務' });
  expect(confirm).toBeDisabled();
  fireEvent.change(within(preview).getByLabelText('帳務更正原因'), { target: { value: '核對兩位月嫂共服務 8 天' } });
  fireEvent.click(confirm);
  await waitFor(() => expect(apply).toHaveBeenCalledExactlyOnceWith(caseNo, 'a'.repeat(64), '核對兩位月嫂共服務 8 天', expect.any(String)));
  await waitFor(() => expect(financeAccountingClient.query).toHaveBeenCalledTimes(2));
  expect(onChanged).toHaveBeenCalledTimes(1);
});

it.each(['typed', 'legacy'] as const)('客戶混合期款：受保護原帳不覆寫、僅更正未核銷期款（%s）', async (format) => {
  vi.mocked(financeAccountingClient.query).mockResolvedValue({ ...facts(), historical_stages: false });
  const { accountingPricingClient: actual } = await vi.importActual<typeof import('../../../../../../../api/client_finance/accounting_pricing_client')>('../../../../../../../api/client_finance/accounting_pricing_client');
  const locked = {
    obligation_identity: 'client:first', payment_stage: 'first', before_ntd: 12000, after_ntd: 11000,
    paid_ntd: 12000, remaining_before_ntd: 0, remaining_after_ntd: null,
  };
  const editable = {
    obligation_identity: 'client:second', payment_stage: 'second', before_ntd: 12000, after_ntd: 11000,
    paid_ntd: 0, remaining_before_ntd: 12000, remaining_after_ntd: 11000,
  };
  const wire = {
    ...modernAdjustment, client_before_ntd: 24000, client_after_ntd: 23000, client_paid_ntd: 12000, payroll_rows: [],
    client_rows: format === 'typed'
      ? [{ ...locked, action: 'protected' }, { ...editable, action: 'adjust_unpaid' }] : [locked, editable],
  };
  const token = vi.spyOn(sessionClient, 'getToken').mockReturnValue('synthetic-contract-token');
  const get = vi.spyOn(transport, 'get').mockResolvedValue({ success: true, message: 'ok', data: wire });
  const post = vi.spyOn(transport, 'post').mockResolvedValue({ success: true, message: 'ok', data: unchangedAdjustment });
  const check = vi.mocked(accountingPricingClient.unsettledAdjustment)
    .mockImplementation((...args) => actual.unsettledAdjustment(...args));
  vi.mocked(accountingPricingClient.applyUnsettledAdjustment).mockImplementation((...args) => actual.applyUnsettledAdjustment(...args));
  try {
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
    fireEvent.click(await screen.findByRole('button', { name: '預覽帳務更正' }));
    const preview = await screen.findByLabelText('帳務更正預覽');
    expect(within(preview).getByText('原 NT$ 24,000 → 試算 NT$ 23,000')).toBeVisible();
    const rows = within(within(preview).getByLabelText('逐筆帳務差額')).getAllByRole('listitem');
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent('已有保護，原帳不覆寫');
    expect(rows[0]).toHaveTextContent('本金 NT$ 12,000（維持原帳，參考試算 NT$ 11,000）');
    expect(rows[0]).toHaveTextContent('未結清 NT$ 0（維持原帳）');
    expect(rows[0]).not.toHaveTextContent(/未取得|本金 NT\$ 12,000 → NT\$ 11,000/);
    expect(rows[1]).toHaveTextContent('本金 NT$ 12,000 → NT$ 11,000');
    expect(rows[1]).toHaveTextContent('未結清 NT$ 12,000 → NT$ 11,000');
    expect(preview).toHaveTextContent('部分客戶期款已核銷或受人工鎖定，將維持原帳，僅更正其餘未核銷期款');
    fireEvent.change(within(preview).getByLabelText('帳務更正原因'), { target: { value: '核對第二期款項' } });
    fireEvent.click(within(preview).getByRole('button', { name: '確認更正未結清帳務' }));
    await waitFor(() => expect(post).toHaveBeenCalledExactlyOnceWith(
      expect.stringMatching(/\/unsettled-adjustment\/apply$/),
      { preview_fingerprint: 'a'.repeat(64), reason: '核對第二期款項' },
      expect.objectContaining({ headers: { 'Idempotency-Key': expect.stringMatching(/\S/) } }),
    ));
    await waitFor(() => expect(check.mock.calls.length).toBeGreaterThanOrEqual(2));
  } finally {
    post.mockRestore();
    get.mockRestore();
    token.mockRestore();
  }
});

it('有假日差額但正式收付款阻擋時，主動提示並不開放確認更正', async () => {
  vi.mocked(financeAccountingClient.query).mockResolvedValue({ ...facts(), historical_stages: false });
  const check = vi.mocked(accountingPricingClient.unsettledAdjustment).mockResolvedValue({
    ...modernAdjustment, status: 'ready', reason_code: 'holiday_difference_pending',
  });
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
  expect(await screen.findByText('國定假日計價變動，未結清帳款有待確認差額。')).toBeVisible();
  check.mockResolvedValue({ ...modernAdjustment, status: 'blocked', reason_code: 'protected_principal_requires_review', preview_fingerprint: null });
  fireEvent.click(screen.getByRole('button', { name: '預覽帳務更正' }));
  expect(await screen.findByText(/差額涉及已有收付款或人工調整的本金/)).toBeVisible();
  expect(screen.queryByRole('button', { name: '確認更正未結清帳務' })).not.toBeInTheDocument();
  expect(accountingPricingClient.applyUnsettledAdjustment).not.toHaveBeenCalled();
});

it('歷史本金已受保護時，逐人差額可讀回，但未知試算不補零、也不能套用', async () => {
  vi.mocked(financeAccountingClient.query).mockResolvedValue({ ...facts(), historical_stages: true });
  const { accountingPricingClient: actual } = await vi.importActual<typeof import('../../../../../../../api/client_finance/accounting_pricing_client')>('../../../../../../../api/client_finance/accounting_pricing_client');
  const token = vi.spyOn(sessionClient, 'getToken').mockReturnValue('synthetic-contract-token');
  const blocked = {
    ...unchangedAdjustment, status: 'blocked', reason_code: 'historical_payroll_source_requires_review',
    payroll_before_ntd: 72000, payroll_paid_ntd: 60000,
    payroll_rows: [
      { obligation_identity: 'historical:91', staff_id: 7, assignment_id: 91, before_ntd: 72000, after_ntd: null, paid_ntd: 60000,
        remaining_before_ntd: 12000, remaining_after_ntd: null, service_days: 28, service_hours: 224, delta_ntd: null, action: 'protected' },
    ],
  } satisfies UnsettledAdjustment;
  const get = vi.spyOn(transport, 'get').mockResolvedValue({ success: true, message: 'ok', data: blocked });
  const check = vi.mocked(accountingPricingClient.unsettledAdjustment)
    .mockImplementation((...args) => actual.unsettledAdjustment(...args));
  try {
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
    fireEvent.click(await screen.findByRole('button', { name: '查看帳務差額' }));
    const review = await screen.findByLabelText('帳務更正預覽');
    expect(review).toHaveTextContent('排班 28 天／224 小時');
    expect(review).toHaveTextContent('本金 NT$ 72,000 → 待核對');
    expect(review).toHaveTextContent('已入帳 NT$ 60,000');
    expect(within(review).queryByRole('button', { name: '確認更正未結清帳務' })).not.toBeInTheDocument();
    expect(accountingPricingClient.applyUnsettledAdjustment).not.toHaveBeenCalled();
    expect(check).toHaveBeenCalledTimes(2);
  } finally {
    get.mockRestore();
    token.mockRestore();
  }
});

const lockedPayrollRow = {
  obligation_identity: 'historical:91', staff_id: 7, assignment_id: 91,
  before_ntd: 72000, after_ntd: null, paid_ntd: 60000,
  remaining_before_ntd: 12000, remaining_after_ntd: null, service_days: 28, service_hours: 224,
  delta_ntd: null, action: 'protected',
} as const;

it('部分薪資受保護時維持原帳，仍可預覽其他未建帳明細', async () => {
  vi.mocked(financeAccountingClient.query).mockResolvedValue({ ...facts(), historical_stages: true });
  vi.mocked(accountingPricingClient.unsettledAdjustment).mockResolvedValue({
    ...modernAdjustment, reason_code: 'payroll_frozen_difference_requires_review', payroll_rows: [
      lockedPayrollRow, { ...modernAdjustment.payroll_rows[1], assignment_id: 92,
        action: 'create_missing', before_ntd: 0, remaining_before_ntd: 0 },
    ],
  });
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
  const payroll = within(await screen.findByLabelText('月嫂薪資'));
  const action = await payroll.findByRole('button', { name: '前往帳務更正預覽' });
  expect(action).toBeEnabled();
  fireEvent.click(action);
  const review = await screen.findByLabelText('帳務更正預覽');
  expect(review).toHaveTextContent('未結清 NT$ 12,000（維持原帳）');
  expect(review).not.toHaveTextContent('未取得');
  expect(review).toHaveTextContent('未建帳，預計新增');
  expect(screen.getByLabelText('未結清帳務差額')).toHaveTextContent(
    '部分月嫂明細已核銷或經人工鎖定。這些明細的差額須另行核對，其他未核銷明細仍可更正。',
  );
  expect(accountingPricingClient.applyUnsettledAdjustment).not.toHaveBeenCalled();
});

it('歷史月嫂明細全部受保護時說明原因，且不可在此更正', async () => {
  vi.mocked(financeAccountingClient.query).mockResolvedValue({ ...facts(), historical_stages: true });
  vi.mocked(accountingPricingClient.unsettledAdjustment).mockResolvedValue({
    ...modernAdjustment, status: 'blocked', reason_code: 'payroll_frozen_difference_requires_review',
    preview_fingerprint: null, payroll_rows: [lockedPayrollRow], client_rows: [],
  });
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
  const payroll = within(await screen.findByLabelText('月嫂薪資'));
  expect(await payroll.findByRole('button', { name: '前往帳務更正預覽' })).toBeDisabled();
  const region = screen.getByLabelText('未結清帳務差額');
  expect(region).toHaveTextContent('本案月嫂明細皆已核銷或經人工鎖定，差額須另行核對，此處不可直接更正。');
  expect(region).not.toHaveTextContent('其他未核銷明細仍可更正');
  expect(payroll.getByText('本案月嫂明細已核銷或經人工鎖定，請另行核對差額，不可在此覆寫。')).toBeVisible();
  expect(payroll.queryByText(/請先核對正式歷史服務歸屬與原應付來源/)).not.toBeInTheDocument();
  expect(accountingPricingClient.applyUnsettledAdjustment).not.toHaveBeenCalled();
});

it('更正預覽過期，必須取得新的預覽、不得重用舊指紋', async () => {
  vi.mocked(financeAccountingClient.query).mockResolvedValue({ ...facts(), historical_stages: false });
  const check = vi.mocked(accountingPricingClient.unsettledAdjustment).mockResolvedValue(modernAdjustment);
  const apply = vi.mocked(accountingPricingClient.applyUnsettledAdjustment)
    .mockRejectedValueOnce(new ApiHttpError(409, 'unsettled_adjustment_stale', 'stale'));
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
  fireEvent.click(await screen.findByRole('button', { name: '預覽帳務更正' }));
  await screen.findByLabelText('帳務更正預覽');
  fireEvent.change(screen.getByLabelText('帳務更正原因'), { target: { value: '核對服務日' } });
  fireEvent.click(screen.getByRole('button', { name: '確認更正未結清帳務' }));
  expect(await screen.findByText('帳務資料已變更，請重新預覽差額後再確認。')).toBeVisible();
  expect(screen.queryByRole('button', { name: '確認更正未結清帳務' })).not.toBeInTheDocument();
  check.mockResolvedValue({ ...modernAdjustment, preview_fingerprint: 'b'.repeat(64) });
  fireEvent.click(screen.getByRole('button', { name: '預覽帳務更正' }));
  await screen.findByLabelText('帳務更正預覽');
  fireEvent.change(screen.getByLabelText('帳務更正原因'), { target: { value: '核對最新服務日' } });
  fireEvent.click(screen.getByRole('button', { name: '確認更正未結清帳務' }));
  await waitFor(() => expect(apply).toHaveBeenLastCalledWith(caseNo, 'b'.repeat(64), '核對最新服務日', expect.any(String)));
  expect(apply).toHaveBeenCalledTimes(2);
});

it('受控更正使用專屬 GET 與寫入端點，拒絕缺少指紋的 ready 回應', async () => {
  const { accountingPricingClient: actual } = await vi.importActual<typeof import('../../../../../../../api/client_finance/accounting_pricing_client')>('../../../../../../../api/client_finance/accounting_pricing_client');
  const token = vi.spyOn(sessionClient, 'getToken').mockReturnValue('synthetic-contract-token');
  const get = vi.spyOn(transport, 'get').mockResolvedValue({
    success: true, message: 'ok', data: modernAdjustment,
  });
  const post = vi.spyOn(transport, 'post').mockResolvedValue({
    success: true, message: 'ok', data: unchangedAdjustment,
  });
  const path = `/api/v1/accounting-pricing/cases/${caseNo}/unsettled-adjustment`;
  try {
    await expect(actual.unsettledAdjustment(caseNo)).resolves.toEqual(modernAdjustment);
    expect(get).toHaveBeenCalledExactlyOnceWith(path, expect.objectContaining({ token: 'synthetic-contract-token' }));
    expect(post).not.toHaveBeenCalled();
    await expect(actual.applyUnsettledAdjustment(caseNo, modernAdjustment.preview_fingerprint, '確認假日差額', 'synthetic-idempotency-key')).resolves.toEqual(unchangedAdjustment);
    expect(post).toHaveBeenCalledExactlyOnceWith(`${path}/apply`, {
      preview_fingerprint: modernAdjustment.preview_fingerprint, reason: '確認假日差額',
    }, expect.objectContaining({ headers: { 'Idempotency-Key': 'synthetic-idempotency-key' } }));
    get.mockResolvedValueOnce({
      success: true, message: 'ok', data: { ...modernAdjustment, preview_fingerprint: null },
    });
    await expect(actual.unsettledAdjustment(caseNo)).rejects.toBeInstanceOf(ApiDecodeError);
  } finally {
    token.mockRestore();
    get.mockRestore();
    post.mockRestore();
  }
});

it('補登套用正式回執，不再重抓單案的五份資料', async () => {
  const onChanged=vi.fn();
  const base=facts();
  const updated={...base,client_name:'回執上的客戶'};
  vi.mocked(financeAccountingClient.manualSupplement).mockResolvedValue(updated);
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded onChanged={onChanged}/>);
  await openAdvancedTools();
  fireEvent.click(await screen.findByRole('button',{name:'手動補登款項'}));
  const form=screen.getByRole('region',{name:'手動補登款項'});
  fireEvent.change(within(form).getByLabelText('補登金額 (NT$)'),{target:{value:'1000'}});
  const reads=[financeAccountingClient.query,ordersQueryClient.getOrderDetail,clientRegistryClient.query,
    caseVirtualAccountClient.query,accountingPricingClient.queryCase];
  const counts=reads.map(read=>vi.mocked(read).mock.calls.length);
  fireEvent.click(within(form).getByRole('button',{name:'確認補登並自動銷帳'}));
  await waitFor(()=>expect(onChanged).toHaveBeenCalledWith('snapshot'));
  expect(reads.map(read=>vi.mocked(read).mock.calls.length)).toEqual(counts);
});

it.each([['taishin','台新銀行'],['sinopac','永豐銀行']])('退款回讀分開顯示 %s 實付與內扣手續費，不計為月嫂已核銷',async(bank,bankLabel)=>{
 const data={...facts(),subsidy_ntd:12000,paid_ntd:12000,
  staff_items:[{...facts().staff_items[0],expected_ntd:30000,actual_ntd:0,remaining_ntd:30000}],
  client_items:[{...facts().client_items[0],identity:'refund:1',direction:'payable' as const,
   label:'補助退款',expected_ntd:12000,actual_ntd:12000,remaining_ntd:0,has_payment:true}],
  transactions:[{identity:'client-entry:1:refund:1',item_identity:'refund:1',occurred_on:'2026-11-15',
   kind:'subsidy_return',amount_ntd:12000,bank,bank_amount_ntd:11970,transfer_fee_ntd:30}]};
 vi.mocked(financeAccountingClient.query).mockResolvedValue(data);
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 expect(await screen.findByText('整筆銀行實付 NT$ 11,970；內扣手續費 NT$ 30')).toBeVisible();
 expect(screen.getByText(`2026-11-15 · ${bankLabel}`,{exact:true})).toBeVisible();
 expect(within(screen.getByLabelText('月嫂薪資匯總')).getByText('NT$ 0')).toBeVisible();
});
it('未成立補助退款不顯示已結清，也不把自動推算代碼當成已確認方案',async()=>{
 const data={...facts(),subsidy_ntd:12000,scheme:'advance' as const,
  client_items:facts().client_items.filter(row=>row.direction!=='payable')};
 vi.mocked(financeAccountingClient.query).mockResolvedValue(data);
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 await screen.findByText(/政府補助款預估/);
 const section=screen.getByLabelText('政府補助款預估');
 expect(within(section).getByText('補助歸屬待確認')).toBeVisible();
 expect(section.closest('details')).not.toHaveTextContent('已結清');
 expect(within(section).queryByText('advance',{exact:true})).not.toBeInTheDocument();
});
it.each([
 ['estimate', null, '尚無正式補助分期明細'],
 ['formal', 12000, '待付 NT$ 12,000'],
 ['formal', 0, '已結清'],
] as const)('方案一（%s，分期待付 %s）呈現月嫂補助並保留既有退款',async(source,remaining,label)=>{
 const base=facts();
 const data:CaseAccounting={...base,scheme:'split',
  subsidy_plan:{...plan,version:1,events:[{version:1,scheme:'split',actor:'synthetic',created_at:'2026-10-01T00:00:00Z'}]},
  staff_items:[{...base.staff_items[0], funding_portions:remaining===null ? [] : [
   {funding_kind:'subsidy',amount_ntd:12000,due_date:'2026-11-15',settled_ntd:12000-remaining,remaining_ntd:remaining},
  ]}],
  client_items:remaining===0 ? [...base.client_items,{
   ...base.client_items[0], identity:'old-subsidy-return', direction:'payable', obligation_type:'subsidy_return',
   label:'原帳補助', expected_ntd:12000, actual_ntd:1000, remaining_ntd:11000, settled:false,
  }] : base.client_items,
  subsidy_payments:[
  {recipient:'staff',party:'合成月嫂',amount_ntd:12000,due_date:'2026-11-15',source},
 ]};
 vi.mocked(financeAccountingClient.query).mockResolvedValue(data);
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const staff=await screen.findByRole('region',{name:source==='estimate'?'補助款轉付月嫂':'月嫂薪資與核銷明細'});
 const section=staff.closest('details');
 expect(staff).toHaveTextContent(label);
 expect(section).toHaveTextContent('2026-11-15');
 expect(section).toHaveTextContent(source==='estimate'?'預估補助給付 NT$ 12,000':'補助款');
 expect(section).not.toHaveTextContent(/補助款退還客戶|政府補助款|政府款待入/);
 expect(screen.getByLabelText('月嫂薪資匯總')).toHaveTextContent('NT$ 30,000');
 if(remaining===0){
  const originalRefund=screen.getByRole('row',{name:/原補助退款紀錄.*原帳補助/});
  expect(originalRefund).toHaveTextContent('已退 NT$ 1,000');
  expect(originalRefund).toHaveTextContent('待退 NT$ 11,000');
  expect(originalRefund.closest('details')?.textContent).toContain('補助退款待結：NT$ 11,000');
 }
});
async function omitRefundAccount() {
 const registry = await clientRegistryClient.query(caseNo);
 const values = registry.beclass?.values;
 if (!values) throw new Error('Missing registration fixture');
 vi.mocked(clientRegistryClient.query).mockResolvedValue({
  ...registry,beclass:{...registry.beclass,values:{...values,refund_bank_code:null,refund_account_no:null}},
 });
}

it.each([
 {confirmation_only:true,blocker:'月嫂分期金額需要重新核對。',message:'月嫂分期金額需要重新核對。'},
 {confirmation_only:true,manual_adjustment_reminder:'已凍結的月嫂帳務須人工調整。',message:'已凍結的月嫂帳務須人工調整。'},
 {confirmation_only:true,message:'服務尚未結束，完工後才會建立正式補助分期；目前僅保留方案設定。'},
 {confirmation_only:false,payables:[{identity:'staff-subsidy',recipient:'staff',amount_ntd:12000,due_date:null}],
  message:'已符合建立正式補助分期條件，可於上方「02 補助方案」重新確認以補建分期。'},
])('方案一沒有正式分期時唯讀查明原因：$message',async({message,...preview})=>{
 await omitRefundAccount();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),accounting_action_hints:actionHints({subsidy_installments_missing:true}),scheme:'split',subsidy_payments:[],
  subsidy_plan:{...plan,version:1,events:[{version:1,scheme:'split',actor:'synthetic',created_at:'2026-10-01T00:00:00Z'}]}});
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({case_no:caseNo,scheme:'split',plan_version:1,
  subsidy_ntd:12000,total_ntd:30000,payables:[],blocker:null,preview_fingerprint:'b'.repeat(64),...preview});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const staff=await screen.findByRole('region',{name:'補助款轉付月嫂'});
 expect(await within(staff).findByText(text=>text.includes(message))).toBeVisible();
 expect(staff).toHaveTextContent('尚無正式補助分期明細');
 expect(within(staff).getByText('預估補助給付 NT$ 12,000')).toBeVisible();
 const section=staff.closest('details');
 expect(section).toHaveTextContent(/03.*月嫂薪資/);
 expect(section?.querySelectorAll('tbody').length ?? 0).toBe(section?.querySelectorAll('tbody:has(tr)').length ?? 0);
 expect(financeAccountingClient.previewSubsidyPlan).toHaveBeenCalledOnce();
 expect(financeAccountingClient.previewSubsidyPlan).toHaveBeenCalledWith(caseNo,{scheme:'split',expected_version:1},expect.any(AbortSignal));
 expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
});

it.each([false,true])('方案三補助金額唯讀且無空表（全額免自備 %s）',async(full_subsidy)=>{
 await omitRefundAccount();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),scheme:'direct',full_subsidy,
  subsidy_plan:{...plan,version:1,events:[{version:1,scheme:'direct',actor:'synthetic',created_at:'2026-10-01T00:00:00Z'}]}});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const section=(await screen.findByText(full_subsidy?/政府直撥月嫂。/:/政府直退／工會不經手/)).closest('details');
 expect(screen.getByLabelText('客戶應付與補助對帳')).toHaveTextContent('本案補助金額NT$ 12,000');
 expect(section).toHaveTextContent('本案補助由政府直接給付，不經工會退款核銷。');
 expect(section).not.toHaveTextContent(/補助款退還客戶|政府補助款|政府款待入/);
 expect(section?.querySelectorAll('tbody').length ?? 0).toBe(section?.querySelectorAll('tbody:has(tr)').length ?? 0);
 expect(financeAccountingClient.previewSubsidyPlan).not.toHaveBeenCalled();
});

it('方案二尚無正式退款時，顯示唯讀補助金額與待結說明，不顯示空表',async()=>{
 await omitRefundAccount();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),accounting_action_hints:actionHints({subsidy_refund_pending:true,subsidy_reconfirmation_required:true}),scheme:'advance',subsidy_payments:[],
  subsidy_plan:{...plan,version:1,events:[{version:1,scheme:'advance',actor:'synthetic',created_at:'2026-10-01T00:00:00Z'}]}});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const section=(await screen.findByText('預估補助給付 NT$ 12,000')).closest('details');
 expect(section).toHaveTextContent('補助退款待結：尚無正式退款');
 expect(section?.querySelectorAll('tbody').length ?? 0).toBe(section?.querySelectorAll('tbody:has(tr)').length ?? 0);
});

it.each(['2027-02-15',null])('方案未定的補助預估唯讀（日期 %s），候選資料不變成正式款項',async(date)=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),scheme:'unknown',
  scheme_pending_reason:null,estimated_subsidy_payment_date:date,
  subsidy_payments:[{recipient:'client',party:'合成客戶',amount_ntd:12000,due_date:date,source:'estimate'}]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 await screen.findByText(/政府補助款預估 NT\$ 12,000/);
 const row=screen.getByLabelText('政府補助款預估');
 const government=within(row);
 expect(government.getByText('補助歸屬待確認')).toBeVisible();
 expect(government.getByText(date ? `預估 ${date}` : '日期待確認')).toBeVisible();
 expect(row).not.toHaveTextContent(/合成客戶|已核銷|已退款|待退/);
 expect(government.queryByRole('button')).not.toBeInTheDocument();
 expect(screen.getByText('補助方案待確認')).toBeVisible();
});
it('方案二已保存但沒有正式退款時，直接顯示正式預檢的中文阻擋原因',async()=>{
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({
  case_no:caseNo,scheme:'advance',plan_version:1,subsidy_ntd:12000,total_ntd:19500,
  confirmation_only:false,payables:[],blocker:'客戶實際墊款依據不足，保留既有款項並待確認。',
  preview_fingerprint:'b'.repeat(64),
 });
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),accounting_action_hints:actionHints({subsidy_refund_pending:true,subsidy_reconfirmation_required:true}),scheme:'advance',subsidy_ntd:12000,
  client_items:facts().client_items.filter(row=>row.direction!=='payable'),
  subsidy_plan:{case_no:caseNo,version:1,events:[{version:1,scheme:'advance',actor:'synthetic',created_at:'2026-10-01T00:00:00Z'}]},
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 expect(await screen.findByText(/正式補助退款尚未建立。客戶實際墊款依據不足/)).toBeVisible();
});
it('方案二預檢失敗時顯示後端具體原因',async()=>{
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockRejectedValueOnce(financeQueryError(422,'subsidy_receipt_missing','尚無本案有效的客戶核銷實收。'));
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),accounting_action_hints:actionHints({subsidy_refund_pending:true,subsidy_reconfirmation_required:true}),scheme:'advance',subsidy_ntd:12000,
  client_items:facts().client_items.filter(row=>row.direction!=='payable'),
  subsidy_plan:{case_no:caseNo,version:1,events:[{version:1,scheme:'advance',actor:'synthetic',created_at:'2026-10-01T00:00:00Z'}]},
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 expect(await screen.findByText(/正式補助退款尚未建立。尚無本案有效的客戶核銷實收/)).toBeVisible();
 expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
});
it('原流水查詢失敗時顯示後端具體原因並保留重試按鈕',async()=>{
 const bank={row_id:7,row_identity:'bank:7',bank:'sinopac',direction:'incoming',transaction_date:'2026-11-09',
  reference:'synthetic',amount_ntd:1000,status:'pending',classification_type:'client_receipt',
  reconciliation_target:{case_no:caseNo,staff_id:null,obligation_identities:['first'],requires_selection:false}} as FinanceBankTransaction;
 vi.mocked(financeImportQueryClient.listBankTransactions).mockRejectedValueOnce(financeQueryError(409,'finance_bank_row_changed','原流水狀態已變更，請重新查詢。'));
 wrapper(<FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{row:bank,onPosted:vi.fn(),onBusyChange:vi.fn()}}/>);
 expect(await screen.findByText(/原流水狀態已變更，請重新查詢。/)).toBeVisible();
 expect(screen.getByRole('button',{name:'重新查詢原流水'})).toBeEnabled();
 expect(clientReceiptReconciliationClient.apply).not.toHaveBeenCalled();
});
it('月嫂追償讀取失敗時顯示後端具體原因',async()=>{
 vi.mocked(differenceResolutionClient.staff).mockRejectedValueOnce(financeQueryError(409,'accounting_difference_write_conflict','資料已由其他操作更新，請重新查詢。'));
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 expect(await screen.findByText(/資料已由其他操作更新，請重新查詢。/)).toBeVisible();
 expect(screen.queryByRole('button',{name:'核對追償'})).not.toBeInTheDocument();
});
it.each([false,true])('方案二正式補助退款只列一次（已退 %s）',async(settled)=>{
 const subsidy={identity:'subsidy-return',obligation_type:'subsidy_return',label:'補助退款／工會代墊',
  party:'合成客戶',direction:'payable' as const,expected_ntd:12000,actual_ntd:settled?12000:0,has_payment:settled,
  version:'v1',due_date:settled?null:'2027-02-15',remaining_ntd:settled?0:12000,settled};
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),scheme:'advance',
  subsidy_plan:{...plan,version:1,events:[{version:1,scheme:'advance',actor:'synthetic',created_at:'2026-10-01T00:00:00Z'}]},
  client_items:[subsidy,{...subsidy,identity:'regular-return',obligation_type:'refund',label:'一般退款',expected_ntd:2000,
   actual_ntd:0,remaining_ntd:2000,has_payment:false,settled:false}],
  subsidy_payments:[{recipient:'client',party:subsidy.party,amount_ntd:12000,due_date:subsidy.due_date,source:'formal'}],
  estimated_subsidy_payment_date:'2027-03-15',
  transactions:settled?[{identity:'client-entry:1:subsidy-return',item_identity:subsidy.identity,
   occurred_on:'2026-11-15',kind:'refund',amount_ntd:12000,bank:'taishin'}]:[],
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const region=await screen.findByRole('region',{name:'客戶收款與補助退款明細'});
 const details=within(region);
 expect(details.getAllByRole('row',{name:/補助款退還客戶/})).toHaveLength(1);
 const refund=within(details.getByRole('row',{name:/補助款退還客戶/}));
 expect(refund.getByText(settled?'日期待確認':'2027-02-15')).toBeVisible();
 expect(refund.getByText('NT$ 12,000',{exact:true})).toBeVisible();
 expect(refund.getByText(settled?'已退 NT$ 12,000':'待退 NT$ 12,000')).toBeVisible();
 if(settled){
  expect(refund.getByText('2026-11-15 · 台新銀行')).toBeVisible();
  expect(refund.getByText('已完成退款')).toBeVisible();
  fireEvent.click(refund.getByText('查看退款核銷紀錄'));
  expect(refund.getByText(/2026-11-15 · 退款 · 已核銷 NT\$ 12,000/)).toBeVisible();
 }else{
  expect(refund.queryByText('已完成退款')).not.toBeInTheDocument();
  expect(refund.queryByText('查看退款核銷紀錄')).not.toBeInTheDocument();
 }
 expect(details.queryByRole('row',{name:/客戶退款.*一般退款/})).not.toBeInTheDocument();
 expect(within(screen.getByRole('region',{name:/^一般退款$/})).getByRole('row',{name:/客戶退款.*一般退款/})).toBeVisible();
 expect(region.closest('details')).not.toHaveTextContent(/政府補助款|政府款待入|逐案實收|2027-03-15/);
});
it('方案未定仍顯示補助，預檢缺件只阻擋建款且先說明本次保存範圍',async()=>{
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({case_no:caseNo,scheme:'advance',plan_version:0,
  subsidy_ntd:12000,total_ntd:30000,confirmation_only:false,payables:[],blocker:'客戶實際墊款依據不足',preview_fingerprint:'c'.repeat(64)});
 wrapper(<FinanceSubsidyPlanForm caseNo={caseNo} source={plan} subsidyAmount={12000} onSaved={vi.fn()} onBack={vi.fn()}/>);
 expect(screen.getByText(/本案補助金額：12,000 元/)).toBeVisible();
 expect(screen.getByRole('radio',{name:/客戶與政府分別入款/})).toBeInTheDocument();
 expect(screen.getByRole('radio',{name:/客戶先墊後退/})).toBeInTheDocument();
 expect(screen.getByRole('radio',{name:/政府直接發放補助/})).toBeInTheDocument();
 fireEvent.click(screen.getByRole('radio',{name:/客戶先墊後退/}));
 await screen.findByRole('alert');
 expect(screen.getByRole('alert')).toHaveTextContent('仍可儲存補助方案');
 expect(screen.getByRole('alert')).toHaveTextContent('給付金額待核對');
 expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
});
it('已保存先墊後退可用同一方案預檢並補建，不必切換方案',async()=>{
 const original={case_no:caseNo,version:1,events:[{version:1,scheme:'advance' as const,actor:'甲',created_at:'2026-12-03T00:00:00Z'}]};
 const saved={...original,version:2};
 const fingerprint='a'.repeat(64);
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({case_no:caseNo,scheme:'advance',plan_version:1,
  subsidy_ntd:12000,total_ntd:19500,confirmation_only:false,
  payables:[{identity:'subsidy-return',recipient:'client',amount_ntd:12000,due_date:'2027-02-15'}],
  blocker:null,preview_fingerprint:fingerprint});
 vi.mocked(financeAccountingClient.saveSubsidyPlan).mockResolvedValue({case_no:caseNo,applied_version:2,plan:saved});
 const onSaved=vi.fn();
 wrapper(<FinanceSubsidyPlanForm caseNo={caseNo} source={original} reconfirmationRequired onSaved={onSaved} onBack={vi.fn()}/>);
 await waitFor(()=>expect(screen.getByRole('button',{name:'確認補建退款'})).toBeEnabled());
 fireEvent.click(screen.getByRole('button',{name:'確認補建退款'}));
 await waitFor(()=>expect(onSaved).toHaveBeenCalledWith(saved));
 expect(vi.mocked(financeAccountingClient.saveSubsidyPlan).mock.calls[0][1]).toEqual({
  scheme:'advance',expected_version:1,preview_fingerprint:fingerprint,
 });
});
it.each([
 {scheme:'split', evidenceChanged:true, subsidyInstallmentNtd:12000, button:'重新確認方案'},
 {scheme:'split', evidenceChanged:false, subsidyInstallmentNtd:null, button:'確認補建分期'},
 {scheme:'split', evidenceChanged:false, subsidyInstallmentNtd:0, button:'確認補建分期'},
 {scheme:'direct', evidenceChanged:true, subsidyInstallmentNtd:12000, button:'重新確認方案'},
 {scheme:'split', evidenceChanged:false, subsidyInstallmentNtd:6000, button:'確認補建分期'},
 {scheme:'split', evidenceChanged:false, subsidyInstallmentNtd:12000, button:'儲存方案'},
 {scheme:'split', evidenceChanged:false, subsidyInstallmentNtd:12000, clientOnlyStaff:true, button:'儲存方案'},
 {scheme:'split', evidenceChanged:false, subsidyInstallmentNtd:null, caseSubsidy:0, button:'儲存方案'},
 {scheme:'split', evidenceChanged:false, subsidyInstallmentNtd:null, backendAllowsRepair:false, button:'儲存方案'},
 {scheme:'split', evidenceChanged:false, subsidyInstallmentNtd:12000, fullSubsidy:true, button:'儲存方案'},
 {scheme:'split', evidenceChanged:true, subsidyInstallmentNtd:12000, fullSubsidy:true, button:'重新確認方案'},
 {scheme:'split', evidenceChanged:false, subsidyInstallmentNtd:null, fullSubsidy:true, button:'確認補建分期'},
] as const)('同方案確認依帳務狀態放行 %o',async(scenario)=>{
 const {scheme,evidenceChanged,subsidyInstallmentNtd,button} = scenario;
 const caseSubsidy = scenario.caseSubsidy ?? 12000;
 const missingInstallments = !('backendAllowsRepair' in scenario) && caseSubsidy > (subsidyInstallmentNtd ?? 0);
 const base = facts();
 const original = {case_no:caseNo,version:1,events:[{version:1,scheme,actor:'甲',created_at:'2026-12-03T00:00:00Z'}]};
 const saved = {...original,version:2};
 const fingerprint = 'e'.repeat(64);
 vi.mocked(financeAccountingClient.query).mockResolvedValue({
  ...base,
  accounting_action_hints:actionHints({
   subsidy_installments_pending:scheme==='split' && missingInstallments,
   subsidy_installments_missing:scheme==='split' && missingInstallments && (subsidyInstallmentNtd??0)===0,
   subsidy_confirmation_evidence_changed:evidenceChanged,
   subsidy_reconfirmation_required:evidenceChanged || (scheme==='split' && missingInstallments),
  }),
  scheme:evidenceChanged ? 'unknown' : scheme,
  full_subsidy:'fullSubsidy' in scenario && scenario.fullSubsidy,
  scheme_conflict:evidenceChanged,
  scheme_pending_reason:evidenceChanged ? 'subsidy_confirmation_evidence_changed' : null,
  subsidy_plan:original,
  subsidy_ntd:caseSubsidy,
  staff_items:[{...base.staff_items[0],funding_portions:subsidyInstallmentNtd === null ? [] : [
   {funding_kind:'subsidy',amount_ntd:subsidyInstallmentNtd,due_date:null,settled_ntd:0,remaining_ntd:subsidyInstallmentNtd},
  ]}, ...('clientOnlyStaff' in scenario ? [{
   ...base.staff_items[0],identity:'staff:client-only',funding_portions:[
    {funding_kind:'client' as const,amount_ntd:5000,due_date:null,settled_ntd:0,remaining_ntd:5000},
   ],
  }] : [])],
 });
 const order = await ordersQueryClient.getOrderDetail(caseNo);
 vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({...order,order_status:'訂單完成'});
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({
  case_no:caseNo,scheme,plan_version:1,subsidy_ntd:12000,total_ntd:30000,
  confirmation_only:false,blocker:null,preview_fingerprint:fingerprint,
  payables:missingInstallments ? [{identity:'staff:1',recipient:'staff:subsidy',amount_ntd:12000,due_date:null}] : [],
 });
 vi.mocked(financeAccountingClient.saveSubsidyPlan).mockResolvedValue({case_no:caseNo,applied_version:2,plan:saved});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 fireEvent.click(await screen.findByRole('button',{name:'修改補助方案'}));
 const submit = screen.getByRole('button',{name:button});
 if (!evidenceChanged && !missingInstallments) {
  expect(submit).toBeDisabled();
  expect(financeAccountingClient.previewSubsidyPlan).not.toHaveBeenCalled();
  expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
  return;
 }
 await waitFor(()=>expect(submit).toBeEnabled());
 expect(financeAccountingClient.previewSubsidyPlan).toHaveBeenCalledWith(caseNo,{scheme,expected_version:1},expect.anything());
 fireEvent.click(submit);
 await waitFor(()=>expect(financeAccountingClient.saveSubsidyPlan).toHaveBeenCalledWith(
  caseNo,{scheme,expected_version:1,preview_fingerprint:fingerprint},expect.any(String),
 ));
});
it.each(['split','advance','direct'] as const)('證據待重確認時可預檢並保存原方案 %s',async(scheme)=>{
 const event={version:1,scheme,actor:'甲',created_at:'2026-12-03T00:00:00Z'};
 const original={case_no:caseNo,version:1,events:[event]};
 const saved={...original,version:2,events:[event,{...event,version:2}]};
 const fingerprint='e'.repeat(64);
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({case_no:caseNo,scheme,plan_version:1,
  subsidy_ntd:12000,total_ntd:12000,confirmation_only:false,payables:[],blocker:null,preview_fingerprint:fingerprint});
 vi.mocked(financeAccountingClient.saveSubsidyPlan).mockResolvedValue({case_no:caseNo,applied_version:2,plan:saved});
 const onSaved=vi.fn();
 wrapper(<FinanceSubsidyPlanForm caseNo={caseNo} source={original} fullSubsidy={scheme === 'split'}
  reconfirmationRequired confirmationEvidenceChanged onSaved={onSaved} onBack={vi.fn()}/>);
 await waitFor(()=>expect(screen.getByRole('button',{name:'重新確認方案'})).toBeEnabled());
 expect(financeAccountingClient.previewSubsidyPlan).toHaveBeenCalledWith(caseNo,{scheme,expected_version:1},expect.any(AbortSignal));
 fireEvent.click(screen.getByRole('button',{name:'重新確認方案'}));
 await waitFor(()=>expect(onSaved).toHaveBeenCalledWith(saved));
 expect(financeAccountingClient.saveSubsidyPlan).toHaveBeenCalledWith(caseNo,{
  scheme,expected_version:1,preview_fingerprint:fingerprint,
 },expect.any(String));
});
it('全額免自備重確認仍阻擋不相容的原方案',async()=>{
 const original={case_no:caseNo,version:1,events:[{version:1,scheme:'split' as const,actor:'甲',created_at:'2026-12-03T00:00:00Z'}]};
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({case_no:caseNo,scheme:'split',plan_version:1,
  subsidy_ntd:12000,total_ntd:12000,confirmation_only:false,payables:[],blocker:'full_subsidy_scheme_source_conflict',
  preview_fingerprint:'e'.repeat(64)});
 wrapper(<FinanceSubsidyPlanForm caseNo={caseNo} source={original} fullSubsidy
  reconfirmationRequired confirmationEvidenceChanged onSaved={vi.fn()} onBack={vi.fn()}/>);
 await screen.findByRole('alert');
 expect(screen.getByRole('button',{name:'重新確認方案'})).toBeDisabled();
 expect(screen.queryByRole('radio',{name:/客戶先墊後退/})).not.toBeInTheDocument();
 expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
});
it('一般市民可選擇方案三並預覽儲存，不建立補助應收應付',async()=>{
 const saved={case_no:caseNo,version:1,events:[{version:1,scheme:'direct' as const,actor:'甲',created_at:'2026-12-03T00:00:00Z'}]};
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({case_no:caseNo,scheme:'direct',plan_version:0,
  subsidy_ntd:12000,total_ntd:60000,confirmation_only:false,payables:[],blocker:null,preview_fingerprint:'d'.repeat(64)});
 vi.mocked(financeAccountingClient.saveSubsidyPlan).mockResolvedValue({case_no:caseNo,applied_version:1,plan:saved});
 const onSaved=vi.fn();
 wrapper(<FinanceSubsidyPlanForm caseNo={caseNo} source={plan} subsidyAmount={12000} onSaved={onSaved} onBack={vi.fn()}/>);
 fireEvent.click(screen.getByRole('radio',{name:/政府直接發放補助/}));
 await waitFor(()=>expect(screen.getByRole('button',{name:'儲存方案'})).toBeEnabled());
 fireEvent.click(screen.getByRole('button',{name:'儲存方案'}));
 await waitFor(()=>expect(onSaved).toHaveBeenCalledWith(saved));
 expect(vi.mocked(financeAccountingClient.saveSubsidyPlan).mock.calls[0][1]).toEqual({scheme:'direct',expected_version:0,preview_fingerprint:'d'.repeat(64)});
});

it.each([
 ['receipt', 'split', '依正式客戶實收確認方案', 'client:11'],
 ['bank', 'advance', '依正式補助出款確認方案', 'bank:12'],
] as const)('正式 %s 來源可查閱，來源失效後只顯示待確認',async(source,scheme,label,identity)=>{
 const data:CaseAccounting={...facts(),scheme,scheme_evidence_identities:[identity],
  transactions:[{identity:'client-entry:11:first',item_identity:'first',occurred_on:'2026-11-06',
   kind:'receipt',amount_ntd:36000,bank:'sinopac'}],
  bank_facts:[{identity:'bank:12',occurred_on:'2026-11-09',direction:'out',amount_ntd:12000,cases:[caseNo],bank:'taishin',cash_flow:'RT'}],
  subsidy_plan:{case_no:caseNo,version:1,events:[{version:1,scheme,actor:'synthetic',created_at:'2026-11-09T00:00:00Z',source}]}};
 vi.mocked(financeAccountingClient.query).mockResolvedValueOnce(data).mockResolvedValue({
  ...data,scheme:'unknown',scheme_pending_reason:'subsidy_confirmation_evidence_changed',scheme_evidence_identities:[],
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const evidenceToggle=await screen.findByText('查看正式確認來源');
 expect(screen.getByText(label)).not.toBeVisible();
 fireEvent.click(evidenceToggle);
 expect(screen.getByText(label)).toBeVisible();
 expect(screen.getByText(source==='receipt'?'客戶入款 · 2026-11-06':'銀行紀錄 · 2026-11-09 · NT$ 12,000')).toBeVisible();
 expect(screen.queryByText(new RegExp(identity))).not.toBeInTheDocument();
 expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
 act(()=>notifyCaseAccountingChanged(caseNo));
 expect(await screen.findByText('原確認證據已變動，歷史方案保留，請核對目前有效的收付款。')).toBeVisible();
 expect(screen.queryByText(label)).not.toBeInTheDocument();
 expect(screen.queryByText(new RegExp(identity))).not.toBeInTheDocument();
});

it.each([
 ['尚有待退',false,11000,'待退 NT$ 11,000','NT$ 11,000'],
 ['已結清',true,0,'已結清','已結清'],
 ['餘額未知',false,null,'待退 待確認（餘額缺失）','待確認（餘額缺失）'],
 ['零餘額但未結清',false,0,'待退 NT$ 0','結清狀態待核對'],
] as const)('政府直退確認後依正式退款餘額顯示（%s）',async(_scenario,settled,remaining,refundState,summary)=>{
 const data=facts();
 const refund={identity:'refund',direction:'payable' as const,label:'一般退款',party:'合成客戶',
  expected_ntd:800,actual_ntd:0,remaining_ntd:800,settled:false,has_payment:false,version:'1',due_date:null,obligation_type:'refund'};
 vi.mocked(financeAccountingClient.query).mockResolvedValueOnce({...data,scheme:'unknown',can_confirm_direct:true,
  subsidy_plan:{case_no:caseNo,version:0,events:[]}})
  .mockResolvedValue({...data,scheme:'direct',subsidy_plan:{case_no:caseNo,version:1,events:[{version:1,scheme:'direct',actor:'synthetic',created_at:'2026-11-05T00:00:00Z'}]},
   client_items:[refund,{...refund,identity:'older-subsidy',label:'原帳補助',expected_ntd:12000,actual_ntd:1000,
    remaining_ntd:remaining,settled,has_payment:true,obligation_type:'subsidy_return'}]});
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({case_no:caseNo,scheme:'direct',plan_version:0,
  subsidy_ntd:12000,total_ntd:30000,confirmation_only:false,payables:[],blocker:null,preview_fingerprint:'d'.repeat(64)});
 vi.mocked(financeAccountingClient.saveSubsidyPlan).mockResolvedValue({case_no:caseNo,applied_version:1,plan:{case_no:caseNo,version:1,events:[{version:1,scheme:'direct',actor:'synthetic',created_at:'2026-11-05T00:00:00Z'}]}});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 fireEvent.click(await screen.findByRole('button',{name:'設定補助方案'}));
 fireEvent.click(screen.getByRole('radio',{name:/政府直接發放補助/}));
 const submit=screen.getByRole('button',{name:'儲存方案'});
 await waitFor(()=>expect(submit).toBeEnabled());
 fireEvent.click(submit);
 fireEvent.click(await screen.findByText('查看正式確認來源'));
 expect(await screen.findByText('人工確認')).toBeVisible();
 expect(await screen.findByText(/政府直退／工會不經手/)).toBeVisible();
 expect(screen.queryByText(/已移出進行中案件|仍保留在進行中案件/)).not.toBeInTheDocument();
 expect(financeAccountingClient.saveSubsidyPlan).toHaveBeenCalledWith(caseNo,{
  scheme:'direct',expected_version:0,preview_fingerprint:'d'.repeat(64),
 },expect.any(String));
 expect(screen.getByRole('row',{name:/客戶退款.*一般退款/})).toHaveTextContent('待退 NT$ 800');
 expect(screen.getByText(/政府直退／工會不經手/)).toBeVisible();
 const originalRefund=screen.getByRole('row',{name:/原補助退款紀錄.*原帳補助/});
 expect(originalRefund).toHaveTextContent('原退款 NT$ 12,000');
 expect(originalRefund).toHaveTextContent('已退 NT$ 1,000');
 const refundAmountCell=within(originalRefund).getAllByRole('cell')[3];
 expect(within(refundAmountCell).getByText(refundState)).toBeVisible();
 expect(originalRefund.closest('details')?.querySelector('.finance-refund-summary-bar'))
  .toHaveTextContent(`補助退款待結：${summary}`);
 if(settled)expect(originalRefund).not.toHaveTextContent(/待退 NT\$/);
 if(!settled)expect(originalRefund).not.toHaveTextContent('已結清');
 if(!settled && remaining === 0)expect(originalRefund).toHaveTextContent('結清狀態待核對');
 expect(within(originalRefund).queryByRole('button')).not.toBeInTheDocument();
 expect(within(originalRefund).queryByRole('link')).not.toBeInTheDocument();
});
it.each(['client_subsidy_return','client_refund'] as const)('正式直退的單筆核對按原用途處理 %s', async classification=>{
 const isSubsidy = classification === 'client_subsidy_return';
 const obligation = {...facts().client_items[0],identity:'original-refund',direction:'payable' as const,
  label:'原退款',obligation_type:isSubsidy?'subsidy_return':'refund'};
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),scheme:'direct',client_items:[obligation],
  arrangement:{case_no:caseNo,version:1,events:[{version:1,action:'confirm_direct',actor:'synthetic',
   created_at:'2026-11-09T00:00:00Z',reason:'原安排'}]}});
 const row:FinanceBankTransaction={row_id:7,row_identity:'finance-import-row:7',bank:isSubsidy?'taishin':'sinopac',
  direction:'outgoing',transaction_date:'2026-11-15',reference:'原流水 7',amount_ntd:1200,status:'pending',
  classification_type:classification,disposition:'business_pending',review_reason:null,available_actions:[],
  counterparty_name:null,cases:[caseNo],reconciliation_target:{case_no:caseNo,staff_id:null,obligation_identities:[obligation.identity]}};
 vi.mocked(financeImportQueryClient.listBankTransactions).mockResolvedValue({items:[row],pending_count:1,next_before_row_id:null});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{row,onPosted:vi.fn(),onBusyChange:vi.fn()}}/>);
 if(isSubsidy){
  expect(await screen.findByText('本案已確認政府直接退給客戶，工會無補助退款可核銷。')).toBeVisible();
  expect(screen.queryByLabelText('客戶退款核銷')).not.toBeInTheDocument();
 }else{
  expect(await screen.findByLabelText('客戶退款核銷')).toBeVisible();
 }
});

function actionHints(overrides: Partial<NonNullable<CaseAccounting['accounting_action_hints']>>) {
 return {
  subsidy_refund_pending:false, subsidy_installments_pending:false, subsidy_installments_missing:false,
  subsidy_confirmation_evidence_changed:false,
  subsidy_reconfirmation_required:false, unpaid_subsidy_refund_ntd:null, payroll_review_required:false,
  ...overrides,
 };
}

function facts():CaseAccounting{return {case_no:caseNo,client_name:'合成客戶',receivable_ntd:30000,received_ntd:20000,payable_ntd:30000,paid_ntd:0,pending_warning_count:0,staff_receivable_ntd:30000,subsidy_ntd:12000,customer_amount_ntd:30000,customer_fully_received:false,scheme:'direct',subsidy_plan:plan,ongoing_completed:false,collection_progress:{stage:'first',sources_complete:true,expected_ntd:15000,received_ntd:14000,remaining_ntd:1000,due_date:'2026-11-01'},client_items:([
 ['deposit',6000,6000,0],['first',15000,14000,1000],['second',9000,0,9000]
] as const).map(([stage,expected,actual,remaining])=>({identity:stage,direction:'receivable',label:stage,party:'合成客戶',expected_ntd:expected,actual_ntd:actual,remaining_ntd:remaining,payment_stage:stage,has_payment:actual>0,version:'1',due_date:stage==='second'?'2099-11-16':'2026-11-01'})),staff_items:[{identity:'staff',direction:'payable',label:'服務費',party:'合成月嫂',expected_ntd:30000,actual_ntd:0,has_payment:false,version:'1',due_date:null}],transactions:[{identity:'receipt',item_identity:'first',occurred_on:'2026-11-02',kind:'receipt',amount_ntd:14000,bank:'sinopac'}],warnings:[]};}
function notice(stage:'deposit'|'first'|'second'='first'):CasePaymentReminder{return {case_no:caseNo,payment_stage:stage,payment:{case_no:caseNo,payment_stage:stage,obligation_identity:stage,projection_version:1,obligation_event_id:1,due_date:'2099-11-16',remaining_amount_ntd:stage==='deposit'?0:1000},recipient_label:'合成客戶（私人LINE）',can_send:stage!=='deposit',unavailable_reason:stage==='deposit'?'本期已繳齊':null,message:'請繳納剩餘 1,000 元。',history:[]};}
function wrapper(ui:React.ReactNode){return render(<UnsavedChangesProvider>{ui}</UnsavedChangesProvider>);}
beforeEach(()=>{vi.clearAllMocks();vi.mocked(accountingPricingClient.unsettledAdjustment).mockReset().mockResolvedValue(unchangedAdjustment);vi.mocked(accountingPricingClient.applyUnsettledAdjustment).mockReset().mockResolvedValue(unchangedAdjustment);vi.mocked(differenceResolutionClient.staff).mockResolvedValue({case_no:caseNo,items:[],events:[]});vi.mocked(subsidyPeriodClient.caseCoverage).mockResolvedValue({case_no:caseNo,service_end_date:null,amount_ntd:12000,coverage:[]});vi.mocked(accountingPricingClient.queryCase).mockResolvedValue({case_no:caseNo,revision:0,source:'legacy',terms:{identity_name:'一般市民',rule:'citizen',subsidy_hours:40,client:{covered:300,excess:300},payroll:{covered:300,excess:300}},impact:{covered_hours:40,excess_hours:60,client_amount:30000,staff_covered_amount:12000,staff_excess_amount:18000,case_total_amount:30000, union_income_amount: 0, staff_total_amount:30000,subsidy_amount:12000,subsidy_return_amount:0}});vi.mocked(financeAccountingClient.previewSubsidyPlan).mockImplementation(async(caseNo,command)=>({case_no:caseNo,scheme:command.scheme,plan_version:command.expected_version,subsidy_ntd:12000,total_ntd:30000,confirmation_only:true,payables:[],blocker:null,preview_fingerprint:'b'.repeat(64)}));vi.mocked(financeAccountingClient.query).mockResolvedValue(facts());vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({case_no:caseNo,actual_start_date:'2026-10-01',actual_end_date:null} as never);vi.mocked(paymentOverdueReminderClient.case).mockResolvedValue(['deposit','first','second'].map(stage=>notice(stage as 'deposit'|'first'|'second')));vi.mocked(clientRegistryClient.query).mockResolvedValue({case_no:caseNo,client:{client_id:1,version:1,values:{name:'合成客戶',phone:'0912345678'}},beclass:{status:'ready',record_id:1,source_kind:'imported',version:1,values:{name:'報名客戶',phone:'0912345678',refund_bank_code:'8120012',refund_account_no:'****5678',refund_account_status:'complete'},field_capabilities:{}},finance:{status:'ready',code:null,values:{virtual_account:'99781699115701'}},order_terms:{status:'ready',code:null,data:null,field_capabilities:{}},order_information:{status:'ready',values:null,field_issues:{}}} as never);vi.mocked(caseVirtualAccountClient.query).mockResolvedValue({case_no:caseNo,imported_virtual_accounts:[],built_in_virtual_account:'99781699115701',mapping_ids:[]});vi.mocked(clientReceiptQueryClient.query).mockResolvedValue({case_no:caseNo,account_version:0,bank_facts:[],obligations:[]});});
describe('精簡案件抽屜',()=>{
 it('詳細計價回 422 時參數卡案件總額仍顯示帳務案件總額，月嫂應付待確認',async()=>{
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
   ...facts(),case_total_ntd:48000,staff_receivable_ntd:null,staff_items:[],payable_ntd:null,paid_ntd:null,
  });
  vi.mocked(accountingPricingClient.queryCase).mockRejectedValue(new ApiHttpError(
   422,'client_finance_bootstrap_required','缺少完整期款條款',
  ));

  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  await screen.findByLabelText('案件精簡摘要');
  expect(screen.getByLabelText('帳務計價依據與核心參數')).toHaveTextContent('案件總額 NT$ 48,000');
  const parameters=screen.getByLabelText('帳務計價依據與核心參數');
  expect(parameters).toHaveTextContent('案件總額 NT$ 48,000');
  expect(parameters).toHaveTextContent('月嫂基準應付 未取得');
  expect(within(parameters).getByRole('alert')).toHaveTextContent('尚未建立正式帳務資料');
  const staffSummary=within(screen.getByLabelText('月嫂薪資匯總'));
  expect(staffSummary.queryByText('NT$ 48,000',{exact:true})).not.toBeInTheDocument();
 });

 it('計價查閱有總額且缺月嫂金額時，月嫂薪資匯總不捏造金額', async () => {
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
   ...facts(), case_total_ntd: 48000, staff_receivable_ntd: null, staff_items: [],
  });
  vi.mocked(accountingPricingClient.queryCase).mockResolvedValue({
   case_no: caseNo, revision: 1, source: 'manual', accounting_pending: ['client_finance_bootstrap_required'],
   terms: {identity_name:'一般市民', rule:'citizen', subsidy_hours:25, client:{covered:480, excess:480}, payroll:{covered:480, excess:480}},
   impact: {case_total_amount:48000, union_income_amount:null, client_amount:null, staff_covered_amount:null,
    staff_excess_amount:null, staff_total_amount:null, subsidy_amount:null, subsidy_return_amount:null,
    covered_hours:null, excess_hours:null},
  });

  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
  await waitFor(() => expect(screen.getByLabelText('帳務計價依據與核心參數')).toHaveTextContent('480'));
  const staffSummary = within(screen.getByLabelText('月嫂薪資匯總'));
  expect(staffSummary.getByText('月嫂薪資金額', {exact:true}).nextElementSibling).toHaveTextContent('待確認');
  expect(staffSummary.getByText('尚待出款', {exact:true}).nextElementSibling).toHaveTextContent('—');
  expect(staffSummary.getByText('尚未建帳', {exact:true})).toBeVisible();
  expect(staffSummary.queryByText('NT$ 0', {exact:true})).not.toBeInTheDocument();
  expect(staffSummary.queryByText('NT$ 48,000', {exact:true})).not.toBeInTheDocument();
 });

 it('帳務案件總額為 null 時參數卡顯示試算或 NT$ 0，月嫂應付仍顯示正式金額',async()=>{
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
   ...facts(),case_total_ntd:null,staff_receivable_ntd:42000,
   staff_items:[{...facts().staff_items[0],expected_ntd:42000}],
  });

  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  const summary=within(await screen.findByLabelText('案件精簡摘要'));
  expect(summary.queryByText('案件總額 T',{exact:true})).not.toBeInTheDocument();
  const parameters=screen.getByLabelText('帳務計價依據與核心參數');
  expect(parameters).toHaveTextContent('案件總額 NT$ 30,000');
  expect(parameters).toHaveTextContent('工會收入 NT$ 0');
  expect(parameters).toHaveTextContent('月嫂基準應付 NT$ 42,000');
 });

 it.each([
  [null, 'NT$ 48,000'],
  [0, 'NT$ 48,000'],
  [42000, 'NT$ 48,000'],
 ] as const)('月嫂應收為 %s 時案件總額仍讀客戶服務定價，缺應付明細時保留核銷狀態',async(accountingTotal,amount)=>{
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
   ...facts(), staff_receivable_ntd:accountingTotal, staff_items:[], payable_ntd:null, paid_ntd:null,
  });
  const pricing = vi.spyOn(accountingPricingClient, 'queryCase').mockResolvedValueOnce({
   case_no:caseNo, revision:0, source:'legacy',
   terms:{identity_name:'一般市民',rule:'citizen',subsidy_hours:40,client:{covered:300,excess:300},payroll:{covered:300,excess:300}},
   impact:{covered_hours:40,excess_hours:120,client_amount:48000,staff_covered_amount:12000,
    staff_excess_amount:36000,case_total_amount:48000, union_income_amount: 0, staff_total_amount:48000,subsidy_amount:12000,subsidy_return_amount:0},
  });
  try {
   wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
   await screen.findByLabelText('案件精簡摘要');
   expect(screen.getByLabelText('帳務計價依據與核心參數')).toHaveTextContent(`案件總額 ${amount}`);
   const staffSummary=within(screen.getByLabelText('月嫂薪資匯總'));
   expect(staffSummary.getByText('月嫂薪資金額',{exact:true})).toBeVisible();
   expect(staffSummary.getAllByText(amount,{exact:true}).length).toBeGreaterThanOrEqual(1);
   expect(staffSummary.getByText('薪資試算，尚未建帳')).toBeVisible();
   expect(staffSummary.queryByText('待確認',{exact:true})).not.toBeInTheDocument();
   expect(staffSummary.queryByText('已付齊')).not.toBeInTheDocument();
   expect(screen.getByText(/尚未建立月嫂應付明細/)).toBeVisible();
  } finally {
   pricing.mockRestore();
  }
 });
 it('正式案件總額及收付金額缺失時，顯示 NT$ 0 不顯示待確認',async()=>{
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
   ...facts(),case_total_ntd:null,customer_amount_ntd:null,receivable_ntd:null,
   staff_receivable_ntd:null,staff_items:[],payable_ntd:null,paid_ntd:null,
  });
  vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({
   case_no:caseNo,order_status:'服務中',
  } as never);
  const pricing=vi.spyOn(accountingPricingClient,'queryCase').mockResolvedValueOnce({
   case_no:caseNo,revision:0,source:'legacy',
   terms:{identity_name:'非市民',rule:'non_citizen',subsidy_hours:0,client:{covered:0,excess:350},payroll:{covered:0,excess:320}},
   impact:{covered_hours:null,excess_hours:null,client_amount:0,staff_covered_amount:null,
    staff_excess_amount:null,case_total_amount:null,union_income_amount:0,staff_total_amount:0,subsidy_amount:null,subsidy_return_amount:null},
  });
  try {
   wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
   await screen.findByLabelText('案件精簡摘要');
   expect(screen.getByLabelText('帳務計價依據與核心參數')).toHaveTextContent('案件總額 NT$ 0');
   expect(screen.getByLabelText('帳務計價依據與核心參數')).toHaveTextContent('案件總額 NT$ 0 ｜ 工會收入 NT$ 0 ｜ 客戶應繳 NT$ 0（估計） ｜ 月嫂基準應付 NT$ 0（估計）');
   const staffSummary=within(screen.getByLabelText('月嫂薪資匯總'));
   expect(staffSummary.getByText('月嫂薪資金額',{exact:true}).nextElementSibling).toHaveTextContent('NT$ 0');
   expect(staffSummary.queryByText('待確認',{exact:true})).not.toBeInTheDocument();
  } finally {
   pricing.mockRestore();
  }
 });
 it.each([null,0])('成立後未服務且正式月嫂總額為 %s 時，不以原登記計價回復薪資',async(accountingTotal)=>{
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
   ...facts(),staff_receivable_ntd:accountingTotal,staff_items:[],payable_ntd:null,paid_ntd:null,
  });
  vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({
   case_no:caseNo,order_status:'成立後未服務',staff_id:null,service_days:5,service_hours_per_day:8,
  } as never);
  const pricing=vi.spyOn(accountingPricingClient,'queryCase').mockResolvedValueOnce({
   case_no:caseNo,revision:0,source:'legacy',
   terms:{identity_name:'一般市民',rule:'citizen',subsidy_hours:40,client:{covered:300,excess:300},payroll:{covered:300,excess:300}},
   impact:{covered_hours:40,excess_hours:0,client_amount:12000,staff_covered_amount:12000,
    staff_excess_amount:0,case_total_amount:12000, union_income_amount: 0, staff_total_amount:12000,subsidy_amount:12000,subsidy_return_amount:0},
  });
  try {
   wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
   await screen.findByLabelText('案件精簡摘要');
   expect(screen.getByLabelText('帳務計價依據與核心參數')).toHaveTextContent('案件總額 NT$ 0');
   expect(screen.getByLabelText('帳務計價依據與核心參數')).toHaveTextContent('月嫂基準應付 NT$ 0');
   const staffSummary=within(screen.getByLabelText('月嫂薪資匯總'));
   expect(staffSummary.getAllByText('NT$ 0',{exact:true}).length).toBeGreaterThanOrEqual(1);
   expect(staffSummary.queryByText('待確認',{exact:true})).not.toBeInTheDocument();
   expect(staffSummary.queryByText('不需出款',{exact:true})).not.toBeInTheDocument();

   expect(screen.getByText('尚未建立月嫂應付明細。原因、預計撥款日、已核銷與待出款金額待確認。')).toBeVisible();
   expect(screen.queryByText(/缺少計薪依據/)).not.toBeInTheDocument();
   expect(screen.queryByRole('button',{name:'更新帳務計算'})).not.toBeInTheDocument();
  } finally {
   pricing.mockRestore();
  }
 });
 it.each([null,1000])('成立後未服務仍保留正式月嫂應付明細與已核銷金額，總額 %s',async(accountingTotal)=>{
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
   ...facts(),staff_receivable_ntd:accountingTotal,
   staff_items:[{...facts().staff_items[0],expected_ntd:1000,actual_ntd:200,remaining_ntd:800,has_payment:true}],
  });
  vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({case_no:caseNo,order_status:'成立後未服務'} as never);
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  await screen.findByLabelText('案件精簡摘要');
  expect(screen.getByLabelText('帳務計價依據與核心參數')).toHaveTextContent('案件總額 NT$ 1,000');
  expect(screen.getByLabelText('帳務計價依據與核心參數')).toHaveTextContent('月嫂基準應付 NT$ 1,000');
  const staffSummary=within(screen.getByLabelText('月嫂薪資匯總'));
  expect(staffSummary.getByText('應付月嫂總額',{exact:true})).toBeVisible();
  expect(staffSummary.getByText('NT$ 1,000',{exact:true})).toBeVisible();
  expect(staffSummary.getByText('NT$ 200',{exact:true})).toBeVisible();
  expect(staffSummary.getByText('NT$ 800',{exact:true})).toBeVisible();
  const staffDetails=within(screen.getByRole('region',{name:'月嫂薪資與核銷明細'}));
  expect(staffDetails.getByText('合成月嫂',{exact:true})).toBeVisible();
  expect(staffDetails.getByText('待付 NT$ 800',{exact:true})).toBeVisible();
  expect(screen.queryByText('本案成立後未服務，沒有月嫂應付明細。')).not.toBeInTheDocument();
 });
 it('committed changes replace stale bank candidates and previews before reconciling the same original row',async()=>{
  let version=1,identity='first';
  const data=()=>({...facts(),client_items:[{...facts().client_items[1],identity,expected_ntd:1000,actual_ntd:0,remaining_ntd:1000,version:`${version}:1:0`}]});
  const receiptFacts=()=>({case_no:caseNo,account_version:version,
   bank_facts:[{finance_import_row_id:7,amount_ntd:1000,transaction_date:'2026-11-09',dedup_fingerprint:'a'.repeat(64)}],
   obligations:[{obligation_identity:identity,payment_stage:'first' as const,amount_due_ntd:1000,due_date:'2026-11-09'}]});
  const bank=()=>({row_id:7,row_identity:'bank:7',bank:'sinopac',direction:'incoming',transaction_date:'2026-11-09',
   reference:'original-7',amount_ntd:1000,status:'pending',classification_type:'client_receipt',
   reconciliation_target:{case_no:caseNo,staff_id:null,obligation_identities:[identity],requires_selection:false}} as FinanceBankTransaction);
  vi.mocked(financeAccountingClient.query).mockImplementation(async()=>data());
  vi.mocked(clientReceiptQueryClient.query).mockImplementation(async()=>receiptFacts());
  vi.mocked(financeImportQueryClient.listBankTransactions).mockImplementation(async()=>({items:[bank()],pending_count:1,next_before_row_id:null}));
  vi.mocked(clientReceiptReconciliationClient.preview).mockImplementation(async()=>({account_version:version,preview_fingerprint:String(version).repeat(64),candidate:{status:'exact',payment_stage:null,bank_total:{amount:1000},obligation_total:{amount:1000},overage_amount:{amount:0},allocations:[],blockers:[],settlement_identity:'a'.repeat(64)}}));
  vi.mocked(clientReceiptReconciliationClient.apply).mockResolvedValue({case_no:caseNo,account_version:3,status:'exact',settlement_identity:'a'.repeat(64),ledger_entry_count:1,allocation_count:1,blockers:[]});
  const posted=vi.fn();
  wrapper(<AdminOperationsViewProvider>
    <WorkbenchRevision />
    <FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{row:bank(),onPosted:posted,onBusyChange:vi.fn()}}/>
  </AdminOperationsViewProvider>);
  fireEvent.click(await screen.findByRole('button',{name:'核對本案入款'}));
  await screen.findByRole('button',{name:'確認核銷本次收款'});
  expect(screen.getByLabelText('待辦快取版本')).toHaveTextContent('0');
  version=2;identity='corrected-adjustment';await act(async()=>notifyCaseAccountingChanged(caseNo));
  await waitFor(()=>expect(financeImportQueryClient.listBankTransactions).toHaveBeenCalledTimes(2));
  await screen.findByRole('checkbox',{name:/第一期/});
  expect(screen.queryByRole('button',{name:'確認核銷本次收款'})).not.toBeInTheDocument();
  expect(screen.getByRole('checkbox',{name:'納入銀行款 7'})).toBeChecked();
  fireEvent.click(screen.getByRole('button',{name:'核對本案入款'}));
  fireEvent.click(await screen.findByRole('button',{name:'確認核銷本次收款'}));
  await waitFor(()=>expect(posted).toHaveBeenCalledTimes(1));
  expect(screen.getByLabelText('待辦快取版本')).toHaveTextContent('2');
  expect(clientReceiptReconciliationClient.apply).toHaveBeenCalledWith(caseNo,expect.objectContaining({expected_account_version:2,
   selection:{payment_stage:null,finance_import_row_ids:[7],obligation_identities:['corrected-adjustment']}}));
 });
 it('原始歷史備註逐筆顯示，人工選擇方案才保存且回讀後仍保留原文',async()=>{
  const original=facts();
  original.bank_memos=[
   {identity:'finance-import-row:1',occurred_on:'2026-11-09',memo:'ＨＣ１１５０３２服務人員薪資'},
   {identity:'finance-import-row:2',occurred_on:'2026-11-09',memo:'ＨＣ１１５０９３雇主補助款'},
  ];
  const saved={case_no:caseNo,version:1,events:[{version:1,scheme:'split' as const,actor:'合成人員',created_at:'2026-11-09T00:00:00Z'}]};
  vi.mocked(financeAccountingClient.query).mockResolvedValueOnce(original).mockResolvedValue({...original,subsidy_plan:saved});
  vi.mocked(financeAccountingClient.saveSubsidyPlan).mockResolvedValue({case_no:caseNo,applied_version:1,plan:saved});
  wrapper(<AdminOperationsViewProvider>
    <WorkbenchRevision /><FinanceCaseAccounting initialCase={caseNo} embedded/>
  </AdminOperationsViewProvider>);
  expect(await screen.findByText('ＨＣ１１５０３２服務人員薪資')).toBeVisible();
  expect(screen.getByText('ＨＣ１１５０９３雇主補助款')).toBeVisible();
  expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button',{name:'設定補助方案'}));
  expect(within(screen.getByRole('region',{name:'設定補助退款方案'})).getByText('ＨＣ１１５０３２服務人員薪資')).toBeVisible();
  expect(screen.getByLabelText('待辦快取版本')).toHaveTextContent('0');
  for(const radio of screen.getAllByRole('radio'))expect(radio).not.toBeChecked();
  fireEvent.click(screen.getByRole('radio',{name:/客戶與政府分別入款/}));
  await waitFor(()=>expect(screen.getByRole('button',{name:'儲存方案'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'儲存方案'}));
  await waitFor(()=>expect(financeAccountingClient.saveSubsidyPlan).toHaveBeenCalledOnce());
  expect(vi.mocked(financeAccountingClient.saveSubsidyPlan).mock.calls[0][1]).toEqual({scheme:'split',expected_version:0,preview_fingerprint:'b'.repeat(64)});
  expect(await screen.findByRole('button',{name:'修改補助方案'})).toBeVisible();
  expect(screen.getByLabelText('待辦快取版本')).toHaveTextContent('1');
  expect(screen.getByText('ＨＣ１１５０３２服務人員薪資')).toBeVisible();
  expect(screen.getByText('ＨＣ１１５０９３雇主補助款')).toBeVisible();
 });
  it('呈現三個帳務區塊（客戶帳務、補助方案、月嫂薪資）；各項帳務事實照實呈現',async()=>{
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
    await screen.findByLabelText('客戶收款與補助退款明細');
    expect(screen.getByText(/01.*客戶帳務/)).toBeInTheDocument();
    expect(screen.getByText(/02.*補助方案/)).toBeInTheDocument();
    expect(screen.getByText(/03.*月嫂薪資/)).toBeInTheDocument();
    expect(screen.queryByText(/04.*補助退款與核銷/)).not.toBeInTheDocument();
    expect(screen.getAllByText('合成月嫂').length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByRole('tab')).not.toBeInTheDocument();
    expect(screen.queryByText('核對本期收款')).not.toBeInTheDocument();
    expect(screen.queryByText('另有銀行資料待核對，由銀行對帳處理')).not.toBeInTheDocument();
    expect(screen.getByText('2026-11-02 · 永豐')).toBeVisible();
    expect(within(screen.getByLabelText('案件精簡摘要')).getByText('待確認')).toBeVisible();
    expect(screen.queryByRole('button',{name:/查看.*通知/})).not.toBeInTheDocument();
    expect(screen.getByRole('button',{name:'設定補助方案'})).toBeEnabled();
  });
 it('提前設定人工方案不採自動分類預選，成功返回同案並重讀正式結果',async()=>{
  const onChanged=vi.fn();
  const saved={case_no:caseNo,version:1,events:[{version:1,scheme:'advance' as const,actor:'人員',created_at:'2026-11-05T00:00:00Z'}]};
  vi.mocked(financeAccountingClient.saveSubsidyPlan).mockResolvedValue({case_no:caseNo,applied_version:1,plan:saved});
  wrapper(<FinanceCaseAccounting initialCase={caseNo} onChanged={onChanged}/>);
  fireEvent.click(await screen.findByRole('button',{name:'設定補助方案'}));
  expect(screen.getAllByRole('radio').every(input=>!(input as HTMLInputElement).checked)).toBe(true);
  fireEvent.click(screen.getByRole('radio',{name:/客戶先墊後退/}));
  await waitFor(()=>expect(screen.getByRole('button',{name:'儲存方案'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'儲存方案'}));
  await waitFor(()=>expect(onChanged).toHaveBeenCalledOnce());
  expect(financeAccountingClient.saveSubsidyPlan).toHaveBeenCalledWith(caseNo,{scheme:'advance',expected_version:0,preview_fingerprint:'b'.repeat(64)},expect.any(String));
  await screen.findByLabelText('客戶收款與補助退款明細');
  expect(financeAccountingClient.query).toHaveBeenCalledTimes(2);
 });
 it('呈現專屬虛擬帳號、退款帳號與銀行資訊，提供快速複製與對帳依據',async()=>{
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  fireEvent.click(await screen.findByText(/銀行對帳與退款帳戶資訊/));
  expect(await screen.findByTestId('virtual-account-display')).toHaveTextContent('99781699115701');
  expect(screen.getByTestId('refund-bank-display')).toHaveTextContent('812 台新銀行（分行 0012）');
  expect(screen.getByTestId('refund-account-display')).toHaveTextContent('****5678');
  expect(screen.getByText('已登錄完整')).toBeVisible();
  expect(screen.getByRole('button',{name:'複製虛擬帳號'})).toBeVisible();
 });
 it('帳務摘要和退款區直接顯示經授權的完整退款帳號與戶名',async()=>{
  const registry=await clientRegistryClient.query(caseNo);
  vi.mocked(clientRegistryClient.query).mockResolvedValueOnce({
   ...registry,beclass:{...registry.beclass,full_refund_account_visible:true,
    values:{...registry.beclass.values!,refund_account_no:'000000009876'}},
  });
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  expect(await screen.findByTestId('refund-account-display')).toHaveTextContent('000000009876');
  expect(screen.getByLabelText('銀行對帳與帳戶資訊')).toHaveTextContent('報名客戶');
  expect(screen.getByText(/\(000000009876\)/)).toBeInTheDocument();
  expect(clientRegistryClient.query).toHaveBeenLastCalledWith(caseNo,expect.any(AbortSignal),true);
 });
  it('永豐待核對薪資可用原流水預覽同案取消結算的客戶退款',async()=>{
   const refundId='client-cancellation:create_refund:synthetic';
   const data=facts();
   data.client_items.push({...data.client_items[0],identity:refundId,direction:'payable',
    obligation_type:'refund',label:'取消結算退款',expected_ntd:2385,actual_ntd:0,remaining_ntd:2385});
   vi.mocked(financeAccountingClient.query).mockResolvedValue(data);
   const row:FinanceBankTransaction={row_id:7,row_identity:'finance-import-row:7',bank:'sinopac',direction:'outgoing',
    transaction_date:'2026-10-15',reference:'原流水 7',amount_ntd:2385,status:'pending',classification_type:'staff_salary',
    disposition:'business_pending',review_reason:null,available_actions:[],counterparty_name:null,cases:[caseNo],
    reconciliation_target:{case_no:caseNo,staff_id:12,obligation_identities:[],requires_selection:true}};
   vi.mocked(financeImportQueryClient.listBankTransactions).mockResolvedValue({items:[row],pending_count:1,next_before_row_id:null});
   const refunds=vi.spyOn(clientSettlementRemediationClient,'query').mockResolvedValue({
    case_no:caseNo,account_version:1,as_of:'2026-10-15',receivable_obligations:[],
    refund_obligations:[{obligation_identity:refundId,
     obligation_type:'refund',amount_due_ntd:2385,due_date:'2026-10-15'}],subsidy_return_obligations:[],
    incoming_bank_facts:[],refund_bank_facts:[],subsidy_return_bank_facts:[],
   });
   const preview=vi.spyOn(financeImportCorrectionClient,'preview').mockRejectedValue(new Error('測試預覽'));
   try {
    wrapper(<FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{row,onPosted:vi.fn(),onBusyChange:vi.fn()}}/>);
    fireEvent.click(await screen.findByRole('button',{name:'改核對客戶退款'}));
    fireEvent.click(screen.getByRole('button',{name:'查詢待核銷款項'}));
    fireEvent.click(await screen.findByRole('checkbox',{name:/客戶退款.*2,385/}));
    fireEvent.click(screen.getByRole('button',{name:'預覽核銷'}));
    await waitFor(()=>expect(preview).toHaveBeenCalledWith(expect.objectContaining({
     row_identity:row.row_identity,classification_type:'client_refund',target_obligation_identities:[refundId],
    })));
   } finally {
    refunds.mockRestore();
    preview.mockRestore();
   }
  });
   it.each([false,true])('在永豐核對頁預覽並確認實際服務日，完成後重查同一筆流水（歷史補登 %s）',async(historical)=>{
    const row:FinanceBankTransaction={row_id:7,row_identity:'finance-import-row:7',bank:'sinopac',direction:'outgoing',
     transaction_date:'2026-10-15',reference:'原流水 7',amount_ntd:2385,status:'pending',classification_type:'staff_salary',
     disposition:'business_pending',review_reason:null,available_actions:[],counterparty_name:null,cases:[caseNo],
     reconciliation_target:{case_no:caseNo,staff_id:12,obligation_identities:[],requires_selection:true}};
    let committed=false;
    const data=facts();
    data.staff_items=[{...data.staff_items[0],expected_ntd:2400,remaining_ntd:2400}];
    vi.mocked(financeAccountingClient.query).mockImplementation(async()=>committed ? data : {...data,staff_items:[]});
    vi.mocked(financeImportQueryClient.listBankTransactions).mockImplementation(async()=>({items:[committed ? {
     ...row,reconciliation_target:{...row.reconciliation_target!,obligation_identities:['staff']},
    } : row],pending_count:1,next_before_row_id:null}));
    const dates=[{service_date:'2026-10-10',staff_id:12,reason:null}];
    const factsBefore:OrderCancellationQuery={case_no:caseNo,lifecycle_status:historical?'訂單取消':'服務中',
     actual_start_date:historical?null:'2026-10-10',contracted_service_days:20,service_hours_per_day:8,
     service_started:!historical,historical_mid_service_confirmation_available:historical,service_data_locked:false,
     order_version:1,scheduling_version:1,scheduling_generation:1,client_finance_version:1,payroll_version:1,
     confirmed_service_days:dates,caregiver_options:[{staff_id:12,display_name:'合成月嫂'}]};
    const fingerprint='c'.repeat(64);
    const query=vi.spyOn(orderCancellationClient,'query').mockImplementation(async()=>committed ? {
     ...factsBefore,lifecycle_status:'訂單取消',historical_mid_service_confirmation_available:false,
     order_version:2,scheduling_version:2,client_finance_version:2,payroll_version:2,
    } : factsBefore);
    const preview=vi.spyOn(orderCancellationClient,'preview').mockResolvedValue({
     ...factsBefore,cancellation_date:'2026-10-11',actual_end_date:'2026-10-10',official_service_day_count:1,
     official_service_hours:8,scheduling:null,client_finance_impact:null,payroll_impact:null,
     historical_unserved_correction:null,
     lifecycle_impact:{case_no:caseNo,before_status:factsBefore.lifecycle_status,after_status:'訂單取消',
      actual_end_date:'2026-10-10',cancellation_effective:true,fingerprint},preview_fingerprint:fingerprint,
    });
    const apply=vi.spyOn(orderCancellationClient,'apply').mockImplementation(async()=>{
     committed=true;
     notifyCaseAccountingChanged(caseNo);
     return {case_no:caseNo,lifecycle_status:'訂單取消',order_version:2,scheduling_version:2,scheduling_generation:2,
      client_finance_version:2,payroll_version:2,actual_end_date:'2026-10-10',official_service_day_count:1,
      official_service_hours:8,cancelled_assignment_ids:[],created_assignment_keys:[],preview_fingerprint:fingerprint};
    });
    const onPosted=vi.fn();
    try {
     wrapper(<FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{row,onPosted,onBusyChange:vi.fn()}}/>);
     fireEvent.click(await screen.findByRole('button',{name:'取消結算'}));
     expect(await screen.findByLabelText('取消實際服務日 1')).toHaveValue('2026-10-10');
     fireEvent.click(screen.getByRole('button',{name:'預覽取消帳務'}));
     const confirm=await screen.findByRole('button',{name:historical?'確認補登與結算':'確認取消'});
     expect(apply).not.toHaveBeenCalled();
     expect(preview).toHaveBeenCalledWith(caseNo,dates,expect.any(AbortSignal));
     fireEvent.click(confirm);
     expect(await screen.findByText('取消結算已完成，請核對原流水與最新款項。')).toBeVisible();
     expect(await screen.findByRole('checkbox',{name:'核銷款項 staff'})).toBeVisible();
     expect(financeImportQueryClient.listBankTransactions).toHaveBeenCalledTimes(2);
     expect(financeImportQueryClient.listBankTransactions).toHaveBeenLastCalledWith({transaction_status:'all',row_id:7},expect.anything());
     expect(onPosted).not.toHaveBeenCalled();
    } finally {
     query.mockRestore(); preview.mockRestore(); apply.mockRestore(); orderMutationFlowStore.clearAll();
    }
   });
   it.each(['client_refund','client_refund_return'])('銀行核對 %s 僅在退匯時顯示名冊退款戶名與帳號',async(classification)=>{
  const registry=await clientRegistryClient.query(caseNo);
  vi.mocked(clientRegistryClient.query).mockResolvedValueOnce({
   ...registry,beclass:{...registry.beclass,full_refund_account_visible:true,
    values:{...registry.beclass.values!,refund_account_no:'000000009876'}},
  });
  const returnQuery=vi.spyOn(clientRefundReturnClient,'query').mockResolvedValue({
   case_no:caseNo,account_version:0,refund_obligations:[],subsidy_return_obligations:[],
   refund_bank_facts:[],subsidy_return_bank_facts:[],reversal_targets:[],refund_return_targets:[],
  });
  const row:FinanceBankTransaction={row_id:7,row_identity:'bank:7',bank:'sinopac',direction:classification==='client_refund'?'outgoing':'incoming',
   transaction_date:'2026-11-09',reference:'original-7',amount_ntd:1000,status:'pending',classification_type:classification,
   disposition:'pending',review_reason:null,available_actions:[],counterparty_name:null,cases:[caseNo],
   reconciliation_target:{case_no:caseNo,staff_id:null,obligation_identities:[],requires_selection:false}};
  vi.mocked(financeImportQueryClient.listBankTransactions).mockResolvedValue({items:[row],pending_count:1,next_before_row_id:null});
  try {
   wrapper(<FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{row,onPosted:vi.fn(),onBusyChange:vi.fn()}}/>);
   const recipient = '名冊退款戶名：報名客戶 · 名冊退款帳號：000000009876';
   if (classification === 'client_refund_return') {
     expect(await screen.findByText(recipient)).toBeVisible();
   } else {
     expect(screen.queryByText(recipient)).not.toBeInTheDocument();
   }
  } finally {
   returnQuery.mockRestore();
  }
 });
 it('退款帳號缺漏時明確標示待補齊狀態，便於區分是無資料還是流水未配對',async()=>{
  vi.mocked(clientRegistryClient.query).mockResolvedValueOnce({
    case_no: caseNo,
    client: { client_id: 1, version: 1, values: { name: '合成客戶', phone: null } },
    beclass: {
      status: 'ready',
      record_id: 1,
      source_kind: 'imported',
      version: 1,
      values: {
        name: '報名客戶',
        phone: null,
        refund_bank_code: null,
        refund_account_no: null,
        refund_account_status: 'incomplete',
      },
      field_capabilities: {},
    },
    finance: {
      status: 'ready',
      code: null,
      values: { virtual_account: null },
    },
    order_terms: { status: 'ready', code: null, data: null, field_capabilities: {} },
    order_information: { status: 'ready', values: null, field_issues: {} },
  } as never);
  vi.mocked(caseVirtualAccountClient.query).mockResolvedValueOnce({
    case_no: caseNo,
    imported_virtual_accounts: [],
    built_in_virtual_account: null,
    mapping_ids: [],
  });
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  expect(await screen.findByTestId('refund-bank-missing')).toHaveTextContent('待補齊 / 未填寫銀行代碼');
  expect(screen.getByTestId('refund-account-missing')).toHaveTextContent('待補齊 / 未填寫帳號');
  fireEvent.click(screen.getByText(/銀行對帳與退款帳戶資訊/));
  expect(screen.getByText('未填寫')).toBeVisible();
 });
 it('同月待核對入款不計入期款，案件抽屜保留正式已收與待收',async()=>{
  vi.mocked(clientReceiptQueryClient.query).mockResolvedValue({
    case_no: caseNo,
    account_version: 1,
    obligations: [
      { obligation_identity: 'first', payment_stage: 'first', amount_due_ntd: 15000, due_date: '2026-11-01' }
    ],
    bank_facts: [
      { finance_import_row_id: 101, amount_ntd: 10000, transaction_date: '2026-11-05', dedup_fingerprint: 'fp-1' }
    ]
  });
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  const first = await screen.findByRole('row',{name:/第一期/});
  expect(first).toHaveTextContent('2026-11-02 · 永豐');
  expect(first).toHaveTextContent('已收 NT$ 14,000');
  expect(first).toHaveTextContent('待收 NT$ 1,000');
  expect(first).not.toHaveTextContent(/待核對入款|短少|超收/);
  expect(within(first).queryByRole('button',{name:/處置.*差額/})).not.toBeInTheDocument();
  expect(clientReceiptQueryClient.query).not.toHaveBeenCalled();
  expect(screen.queryByRole('region',{name:'本案待核對客戶入款'})).not.toBeInTheDocument();
 });
});
describe('同案通知與方案保存防重',()=>{
 it('抽屜期款表不提供查看通知與手動發送入口',async()=>{
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  await screen.findByRole('region',{name:'客戶收款與補助退款明細'});
  expect(screen.queryByRole('button',{name:'查看第一期通知'})).not.toBeInTheDocument();
 });
 it('方案版本衝突保留選擇，重讀版本後明確再存；未知結果沿原鍵',async()=>{
  const saved={case_no:caseNo,version:2,events:[{version:1,scheme:'direct' as const,actor:'甲',created_at:'2026-11-05T00:00:00Z'},{version:2,scheme:'split' as const,actor:'乙',created_at:'2026-11-05T01:00:00Z'}]};
  vi.mocked(financeAccountingClient.saveSubsidyPlan).mockRejectedValueOnce(new ApiHttpError(409,'CONFLICT','stale')).mockRejectedValueOnce(new Error('unknown')).mockResolvedValueOnce({case_no:caseNo,applied_version:2,plan:saved});
  vi.mocked(financeAccountingClient.subsidyPlan).mockResolvedValue({case_no:caseNo,version:1,events:[saved.events[0]]});
  const onSaved=vi.fn();wrapper(<FinanceSubsidyPlanForm caseNo={caseNo} source={plan} onBack={vi.fn()} onSaved={onSaved}/>);
  fireEvent.click(screen.getByRole('radio',{name:/客戶與政府分別入款/}));
  await waitFor(()=>expect(screen.getByRole('button',{name:'儲存方案'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'儲存方案'}));
  fireEvent.click(await screen.findByRole('button',{name:'重新讀取方案'}));
  await waitFor(()=>expect(financeAccountingClient.subsidyPlan).toHaveBeenCalledOnce());
  await waitFor(()=>expect(screen.getByRole('button',{name:'儲存方案'})).toBeEnabled());
  expect(screen.getByRole('radio',{name:/客戶與政府分別入款/})).toBeChecked();
  await waitFor(()=>expect(screen.getByRole('button',{name:'儲存方案'})).toBeEnabled());
  fireEvent.click(screen.getByRole('button',{name:'儲存方案'}));
  fireEvent.click(await screen.findByRole('button',{name:'確認原操作結果'}));
  await waitFor(()=>expect(onSaved).toHaveBeenCalledWith(saved));
  const calls=vi.mocked(financeAccountingClient.saveSubsidyPlan).mock.calls;
  expect(calls[1][1]).toEqual({scheme:'split',expected_version:1,preview_fingerprint:'b'.repeat(64)});expect(calls[2][2]).toBe(calls[1][2]);
 });
});
describe('帳務核對之 E2E、黑箱、猴子與探索性測試', () => {
  it('台新退款流水從無待退款項到已有款項時，保留單一取消結算入口並切換可用操作', async () => {
    const refundObligationId = 'client-cancellation:refund:taishin';
    const row: FinanceBankTransaction = {
      row_id: 88,
      row_identity: 'finance-import-row:88',
      bank: 'taishin',
      direction: 'outgoing',
      transaction_date: '2026-11-15',
      reference: '台新退款 88',
      amount_ntd: 5000,
      status: 'pending',
      classification_type: 'client_refund',
      disposition: 'business_pending',
      review_reason: null,
      available_actions: [],
      counterparty_name: null,
      cases: [caseNo],
      reconciliation_target: {
        case_no: caseNo,
        staff_id: null,
        obligation_identities: [],
        requires_selection: true,
      },
    };

    let settled = false;
    const initialData = facts();
    initialData.client_items = initialData.client_items.filter(item => item.direction !== 'payable');
    const settledData = facts();
    settledData.client_items.push({
      identity: refundObligationId,
      direction: 'payable',
      obligation_type: 'refund',
      label: '取消結算服務天數退款',
      party: '合成客戶',
      expected_ntd: 5000,
      actual_ntd: 0,
      remaining_ntd: 5000,
      payment_stage: null,
      has_payment: false,
      version: '1',
      due_date: '2026-11-15',
    });

    vi.mocked(financeAccountingClient.query).mockImplementation(async () => settled ? settledData : initialData);
    vi.mocked(financeImportQueryClient.listBankTransactions).mockImplementation(async () => ({
      items: [settled ? {
        ...row,
        reconciliation_target: { ...row.reconciliation_target!, obligation_identities: [refundObligationId] },
      } : row],
      pending_count: 1,
      next_before_row_id: null,
    }));

    const dates = [{ service_date: '2026-10-10', staff_id: 12, reason: null }];
    const cancellationQuery: OrderCancellationQuery = {
      case_no: caseNo,
      lifecycle_status: '服務中',
      actual_start_date: '2026-10-10',
      contracted_service_days: 20,
      service_hours_per_day: 8,
      service_started: true,
      historical_mid_service_confirmation_available: false,
      service_data_locked: false,
      order_version: 1,
      scheduling_version: 1,
      scheduling_generation: 1,
      client_finance_version: 1,
      payroll_version: 1,
      confirmed_service_days: dates,
      caregiver_options: [{ staff_id: 12, display_name: '合成月嫂' }],
    };
    const fingerprint = 'e'.repeat(64);

    const querySpy = vi.spyOn(orderCancellationClient, 'query').mockImplementation(async () => settled ? {
      ...cancellationQuery,
      lifecycle_status: '訂單取消',
      order_version: 2,
      scheduling_version: 2,
      scheduling_generation: 2,
      client_finance_version: 2,
      payroll_version: 2,
    } : cancellationQuery);
    const previewSpy = vi.spyOn(orderCancellationClient, 'preview').mockResolvedValue({
      ...cancellationQuery,
      historical_unserved_correction: null,
      cancellation_date: '2026-10-11',
      actual_end_date: '2026-10-10',
      official_service_day_count: 1,
      official_service_hours: 8,
      scheduling: null,
      client_finance_impact: null,
      payroll_impact: null,
      lifecycle_impact: {
        case_no: caseNo,
        before_status: '服務中',
        after_status: '訂單取消',
        actual_end_date: '2026-10-10',
        cancellation_effective: true,
        fingerprint,
      },
      preview_fingerprint: fingerprint,
    });
    const applySpy = vi.spyOn(orderCancellationClient, 'apply').mockImplementation(async () => {
      settled = true;
      notifyCaseAccountingChanged(caseNo);
      return {
        case_no: caseNo,
        lifecycle_status: '訂單取消',
        order_version: 2,
        scheduling_version: 2,
        scheduling_generation: 2,
        client_finance_version: 2,
        payroll_version: 2,
        actual_end_date: '2026-10-10',
        official_service_day_count: 1,
        official_service_hours: 8,
        cancelled_assignment_ids: [],
        created_assignment_keys: [],
        preview_fingerprint: fingerprint,
      };
    });

    try {
      wrapper(<FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{ row, onPosted: vi.fn(), onBusyChange: vi.fn() }} />);
      expect(await screen.findByText('本案目前沒有可選待退款項')).toBeVisible();
      expect(screen.getAllByRole('button', { name: /取消結算/ })).toHaveLength(1);
      expect(screen.getAllByRole('button', { name: /查看本案帳務/ })).toHaveLength(1);
      expect(screen.queryByText(/請點選「前往本案帳務」/)).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: '更正款項用途／重新歸屬' }));
      expect(screen.getByRole('combobox', { name: '款項用途' })).toHaveValue('client_refund');
      fireEvent.click(screen.getByRole('button', { name: '收合更正表單' }));
      expect(screen.queryByRole('combobox', { name: '款項用途' })).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: '查看本案帳務' }));
      expect(await screen.findByRole('button', { name: '調整服務與計價參數' })).toBeVisible();
      await openAdvancedTools();
      expect(screen.getByRole('button', { name: '手動補登款項' })).toBeVisible();
      fireEvent.click(screen.getByRole('button', { name: '返回核對交易' }));

      fireEvent.click(await screen.findByRole('button', { name: /取消結算/ }));
      expect(await screen.findByLabelText('取消實際服務日 1')).toHaveValue('2026-10-10');

      fireEvent.click(screen.getByRole('button', { name: '預覽取消帳務' }));
      const confirmBtn = await screen.findByRole('button', { name: '確認取消' });
      fireEvent.click(confirmBtn);

      expect(await screen.findByText('取消結算已完成，請核對原流水與最新款項。')).toBeVisible();
      const refundOption = await screen.findByRole('checkbox', { name: `核銷款項 ${refundObligationId}` });
      expect(refundOption).toBeEnabled();
      expect(screen.queryByText('本案目前沒有可選待退款項')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: '查看本案帳務' })).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: '更正款項用途／重新歸屬' })).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: /取消結算/ }));
      fireEvent.click(await screen.findByRole('button', { name: '返回核對交易' }));
      const optionAfterReturn = await screen.findByRole('checkbox', { name: `核銷款項 ${refundObligationId}` });
      fireEvent.click(optionAfterReturn);
      expect(optionAfterReturn).toBeChecked();
      expect(screen.getByRole('heading', { name: '核銷處置與預覽確認' })).toBeVisible();
    } finally {
      querySpy.mockRestore();
      previewSpy.mockRestore();
      applySpy.mockRestore();
      orderMutationFlowStore.clearAll();
    }
  });

  it.each([true, false])('核對交易時，服務與計價參數共用單一入口（有正式服務條件：%s）', async (hasTerms) => {
    const registry = await clientRegistryClient.query(caseNo);
    const terms = {
      case_no: caseNo, order_version: 1, scheduling_version: 0, scheduling_generation: 0,
      client_finance_version: 0, payroll_version: 0, service_data_locked: false,
      terms: {
        planned_start_date: '2026-10-01', service_days: 20, service_hours_per_day: 5,
        requires_cooking: false, floor_fee_ntd: 0,
        service_time: { start_time: '09:00:00', end_time: '14:00:00', end_day_offset: 0 },
      },
    };
    vi.mocked(clientRegistryClient.query).mockResolvedValue({
      ...registry, order_terms: { ...registry.order_terms, data: hasTerms ? terms : null },
    });
    using termsQuery = vi.spyOn(orderTermsMutationClient, 'query').mockResolvedValue(terms);
    const row: FinanceBankTransaction = {
      row_id: 11,
      row_identity: 'finance-import-row:11',
      bank: 'sinopac',
      direction: 'incoming',
      transaction_date: '2026-11-15',
      reference: '永豐入帳 11',
      amount_ntd: 6000,
      status: 'pending',
      classification_type: 'client_receipt',
      disposition: 'business_pending',
      review_reason: null,
      available_actions: [],
      counterparty_name: null,
      cases: [caseNo],
      reconciliation_target: { case_no: caseNo, staff_id: null, obligation_identities: ['deposit'], requires_selection: false },
    };

    vi.mocked(financeImportQueryClient.listBankTransactions).mockResolvedValue({
      items: [row],
      pending_count: 1,
      next_before_row_id: null,
    });

    wrapper(<FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{ row, onPosted: vi.fn(), onBusyChange: vi.fn() }} />);
    fireEvent.click(await screen.findByRole('button', { name: '調整服務與計價參數' }));

    const editor = screen.getByRole('region', { name: '服務與計價參數' });
    const service = within(editor).getByRole('region', { name: '服務條件' });
    expect(await within(editor).findByLabelText('補助身分')).toHaveValue('一般市民');
    const rate = within(editor).getByLabelText('補助用盡後客戶時薪');
    expect(rate).toBeEnabled();
    if (hasTerms) {
      const serviceDays = await within(service).findByRole('spinbutton', { name: '服務天數' });
      expect(serviceDays).toHaveValue(20);
      fireEvent.change(serviceDays, { target: { value: '18' } });
      expect(rate).toBeEnabled();
      fireEvent.change(rate, { target: { value: '320' } });
      expect(serviceDays).toHaveValue(18);
      expect(rate).toHaveValue(320);
      expect(termsQuery).toHaveBeenCalledWith(caseNo, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    } else {
      expect(within(service).getByText('目前無法讀取正式服務條件，請重新查詢案件後再更正。')).toBeVisible();
      expect(termsQuery).not.toHaveBeenCalled();
    }
    expect(screen.queryByRole('button', { name: /更正本案計價參數|開啟計價參數調整/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: '調整本案帳務參數抽屜' })).not.toBeInTheDocument();
  });

  it('探索性測試：取消結算預覽遇到網路 500 時，保留草稿狀態並顯示錯誤提示，可安全重試', async () => {
    const row: FinanceBankTransaction = {
      row_id: 13,
      row_identity: 'finance-import-row:13',
      bank: 'taishin',
      direction: 'outgoing',
      transaction_date: '2026-11-15',
      reference: '台新出款 13',
      amount_ntd: 3000,
      status: 'pending',
      classification_type: 'client_refund',
      disposition: 'business_pending',
      review_reason: null,
      available_actions: [],
      counterparty_name: null,
      cases: [caseNo],
      reconciliation_target: { case_no: caseNo, staff_id: null, obligation_identities: [], requires_selection: true },
    };

    vi.mocked(financeImportQueryClient.listBankTransactions).mockResolvedValue({
      items: [row],
      pending_count: 1,
      next_before_row_id: null,
    });

    const dates = [{ service_date: '2026-10-10', staff_id: 12, reason: null }];
    const cancellationQuery: OrderCancellationQuery = {
      case_no: caseNo,
      lifecycle_status: '服務中',
      actual_start_date: '2026-10-10',
      contracted_service_days: 20,
      service_hours_per_day: 8,
      service_started: true,
      historical_mid_service_confirmation_available: false,
      service_data_locked: false,
      order_version: 1,
      scheduling_version: 1,
      scheduling_generation: 1,
      client_finance_version: 1,
      payroll_version: 1,
      confirmed_service_days: dates,
      caregiver_options: [{ staff_id: 12, display_name: '合成月嫂' }],
    };

    const querySpy = vi.spyOn(orderCancellationClient, 'query').mockResolvedValue(cancellationQuery);
    const previewSpy = vi.spyOn(orderCancellationClient, 'preview').mockRejectedValueOnce(new Error('網路連線逾時'));

    try {
      wrapper(<FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{ row, onPosted: vi.fn(), onBusyChange: vi.fn() }} />);
      fireEvent.click(await screen.findByRole('button', { name: /取消結算（調整服務天數產生退款）/ }));
      expect(await screen.findByLabelText('取消實際服務日 1')).toHaveValue('2026-10-10');
      fireEvent.click(screen.getByRole('button', { name: '預覽取消帳務' }));

      expect(await screen.findByRole('alert')).toHaveTextContent('網路連線逾時');
      expect(screen.getByLabelText('取消實際服務日 1')).toHaveValue('2026-10-10');
      expect(screen.getByRole('button', { name: '預覽取消帳務' })).toBeEnabled();
    } finally {
      querySpy.mockRestore();
      previewSpy.mockRestore();
      orderMutationFlowStore.clearAll();
    }
  });

  it('E2E 與黑箱：永豐出款付月嫂無應付明細時，無死胡同引導、可查看本案帳務並返回、且可更正用途為客戶退款', async () => {
    const candidate = { case_no: caseNo, purpose: 'client_refund' as const, person_id: 5, person_name: '合成客戶' };
    const row = {
      row_id: 91,
      row_identity: 'finance-import-row:91',
      reference: '工作表1#91',
      bank: 'sinopac' as const,
      direction: 'outgoing' as const,
      amount_ntd: 37485,
      transaction_date: '2026-10-15',
      status: 'pending' as const,
      disposition: 'business_pending' as const,
      classification_type: 'staff_payout' as const,
      review_reason: null,
      available_actions: [],
      counterparty_name: null,
      cases: [caseNo],
      pairing_memo: 'HC115001',
      purpose_review: {
        classification_version: 1,
        candidates: [candidate],
      },
      reconciliation_target: {
        case_no: caseNo,
        staff_id: 12,
        obligation_identities: [],
        requires_selection: true,
      },
    };

    const pairSpy = vi.spyOn(financeImportQueryClient, 'pairBankTransaction').mockResolvedValue(91);
    vi.mocked(financeImportQueryClient.listBankTransactions).mockResolvedValue({
      items: [row],
      pending_count: 1,
      next_before_row_id: null,
    });
    const onPosted = vi.fn();
    const onBusyChange = vi.fn();

    try {
      wrapper(<FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{ row, onPosted, onBusyChange }} />);
      expect(await screen.findByRole('button', { name: '更正出款用途' })).toBeVisible();
      expect(screen.getByText(/本案目前沒有可選款項/)).toBeVisible();
      expect(screen.getByRole('button', { name: '查看本案帳務' })).toBeVisible();

      // 黑箱：點擊查看本案帳務，切換至帳務檢視
      fireEvent.click(screen.getByRole('button', { name: '查看本案帳務' }));
      expect(await screen.findByRole('button', { name: '調整服務與計價參數' })).toBeVisible();
      await openAdvancedTools();
      expect(screen.getByRole('button', { name: '手動補登款項' })).toBeVisible();

      // 黑箱：點擊返回核對交易，返回對核視圖
      fireEvent.click(screen.getByRole('button', { name: '返回核對交易' }));
      expect(await screen.findByRole('button', { name: '更正出款用途' })).toBeVisible();

      // 黑箱：更正出款用途並切換客戶退款
      fireEvent.click(screen.getByRole('button', { name: '更正出款用途' }));
      const fieldset = screen.getByRole('region', { name: '更正出款用途' });
      expect(within(fieldset).getByText(/客戶退款/)).toBeVisible();

      const confirmBtn = within(fieldset).getByRole('button', { name: '確認用途' });
      fireEvent.click(confirmBtn);

      await waitFor(() => {
        expect(pairSpy).toHaveBeenCalledWith(91, candidate, 1);
        expect(onPosted).toHaveBeenCalled();
      });
    } finally {
      pairSpy.mockRestore();
    }
  });

  it('E2E 與黑箱異常處理：更正出款用途之取消收合與衝突錯誤提示', async () => {
    const candidate = { case_no: caseNo, purpose: 'client_refund' as const, person_id: 5, person_name: '合成客戶' };
    const row = {
      row_id: 92,
      row_identity: 'finance-import-row:92',
      reference: '工作表1#92',
      bank: 'sinopac' as const,
      direction: 'outgoing' as const,
      amount_ntd: 20000,
      transaction_date: '2026-10-15',
      status: 'pending' as const,
      disposition: 'business_pending' as const,
      classification_type: 'staff_payout' as const,
      review_reason: null,
      available_actions: [],
      counterparty_name: null,
      cases: [caseNo],
      purpose_review: {
        classification_version: 2,
        candidates: [candidate],
      },
      reconciliation_target: {
        case_no: caseNo,
        staff_id: 12,
        obligation_identities: [],
        requires_selection: true,
      },
    };

    const pairSpy = vi.spyOn(financeImportQueryClient, 'pairBankTransaction').mockRejectedValue(new Error('版本衝突：流水分類已被其他人員更新'));
    vi.mocked(financeImportQueryClient.listBankTransactions).mockResolvedValue({
      items: [row],
      pending_count: 1,
      next_before_row_id: null,
    });
    const onPosted = vi.fn();
    const onBusyChange = vi.fn();

    try {
      wrapper(<FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{ row, onPosted, onBusyChange }} />);
      const correctBtn = await screen.findByRole('button', { name: '更正出款用途' });
      fireEvent.click(correctBtn);

      const fieldset = screen.getByRole('region', { name: '更正出款用途' });
      expect(within(fieldset).getByRole('button', { name: '取消' })).toBeVisible();

      // 測試取消收合
      fireEvent.click(within(fieldset).getByRole('button', { name: '取消' }));
      expect(screen.queryByRole('region', { name: '更正出款用途' })).not.toBeInTheDocument();

      // 再次開啟並觸發衝突錯誤
      fireEvent.click(screen.getByRole('button', { name: '更正出款用途' }));
      const fieldsetAgain = screen.getByRole('region', { name: '更正出款用途' });
      fireEvent.click(within(fieldsetAgain).getByRole('button', { name: '確認用途' }));

      expect(await within(fieldsetAgain).findByRole('alert')).toHaveTextContent('版本衝突：流水分類已被其他人員更新');
      expect(onPosted).not.toHaveBeenCalled();
    } finally {
      pairSpy.mockRestore();
    }
  });

  it('E2E 與黑箱：台新出款由客戶退款切換為月嫂薪資', async () => {
    const candidate = { case_no: caseNo, purpose: 'staff_salary' as const, person_id: 12, person_name: '合成月嫂' };
    const row = {
      row_id: 93,
      row_identity: 'finance-import-row:93',
      reference: '台新出款 93',
      bank: 'taishin' as const,
      direction: 'outgoing' as const,
      amount_ntd: 15000,
      transaction_date: '2026-10-15',
      status: 'pending' as const,
      disposition: 'business_pending' as const,
      classification_type: 'client_refund' as const,
      review_reason: null,
      available_actions: [],
      counterparty_name: null,
      cases: [caseNo],
      purpose_review: {
        classification_version: 1,
        candidates: [candidate],
      },
      reconciliation_target: {
        case_no: caseNo,
        staff_id: null,
        obligation_identities: [],
        requires_selection: true,
      },
    };

    const pairSpy = vi.spyOn(financeImportQueryClient, 'pairBankTransaction').mockResolvedValue(93);
    vi.mocked(financeImportQueryClient.listBankTransactions).mockResolvedValue({
      items: [row],
      pending_count: 1,
      next_before_row_id: null,
    });
    const onPosted = vi.fn();
    const onBusyChange = vi.fn();

    try {
      wrapper(<FinanceCaseAccounting initialCase={caseNo} bankReconciliation={{ row, onPosted, onBusyChange }} />);
      const correctBtn = await screen.findByRole('button', { name: '更正出款用途' });
      fireEvent.click(correctBtn);

      const fieldset = screen.getByRole('region', { name: '更正出款用途' });
      expect(within(fieldset).getByText(/月嫂薪資/)).toBeVisible();

      fireEvent.click(within(fieldset).getByRole('button', { name: '確認用途' }));

      await waitFor(() => {
        expect(pairSpy).toHaveBeenCalledWith(93, candidate, 1);
        expect(onPosted).toHaveBeenCalled();
      });
    } finally {
      pairSpy.mockRestore();
    }
  });

  it.each(['洽談中','訂單成立','歷史訂單－服務完成'])('狀態%s與主檔不能證明計薪缺項或重算資格',async status=>{
    vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),staff_items:[],staff_receivable_ntd:null});
    vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({case_no:caseNo,order_status:status,staff_id:null,service_days:0,service_hours_per_day:0} as never);
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
    expect(await screen.findByText('尚未建立月嫂應付明細。原因、預計撥款日、已核銷與待出款金額待確認。')).toBeVisible();
    expect(screen.queryByText(/未指派服務人員|缺少計薪依據|本案具備計算條件/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button',{name:'更新帳務計算'})).not.toBeInTheDocument();
    expect(differenceResolutionClient.syncHistoricalBaseline).not.toHaveBeenCalled();
  });
});

it('收款項目 identity 等於另一期佔位列時仍各自顯示且沒有重複 key',async()=>{
 const error=vi.spyOn(console,'error');
 try{
  const original=facts();
  const first=original.client_items.find(item=>item.payment_stage==='first')!;
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
   ...original,client_items:[{...first,identity:'deposit'}],transactions:[],
  });
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  const table=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
  const placeholder=table.getByRole('row',{name:/訂金/});
  const receipt=table.getByRole('row',{name:/第一期/});
  expect(placeholder).toHaveTextContent('尚未建帳');
  expect(placeholder).not.toHaveAttribute('data-payment-identity');
  expect(receipt).toHaveAttribute('data-payment-identity','deposit');
  expect(within(receipt).getByText('NT$ 15,000',{exact:true})).toBeVisible();
  expect(error.mock.calls.filter(([message])=>/same key|unique.*key.*prop/i.test(String(message)))).toEqual([]);
 }finally{
  error.mockRestore();
 }
});
it('逐期正式零額證據只免除指定一期，歷史缺漏不補零',async()=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),client_items:[],customer_amount_ntd:null,customer_fully_received:null,zero_stages:['deposit']});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const table=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
 const deposit=within(table.getByRole('row',{name:/訂金/}));
 expect(deposit.getAllByText('免繳')).toHaveLength(2);
 expect(deposit.getByText('NT$ 0',{exact:true})).toBeVisible();
 for(const name of [/第一期/,/第二期/]){const row=within(table.getByRole('row',{name}));expect(row.queryByText('免繳')).not.toBeInTheDocument();expect(row.getAllByText('待確認',{exact:true}).length).toBeGreaterThanOrEqual(1);expect(row.queryByText('NT$ 0',{exact:true})).not.toBeInTheDocument();}
 expect(screen.queryByRole('button',{name:'發送通知'})).not.toBeInTheDocument();
});
it('有效全額補助且尚無應付不以主檔空指派誤判，保留人工確認階段',async()=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),scheme:'split',full_subsidy:true,zero_stages:['deposit','first','second'],subsidy_plan:plan,client_items:[],staff_items:[],customer_amount_ntd:0,customer_fully_received:true,ongoing_completed:false});
 vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({case_no:caseNo,staff_id:null,order_status:'歷史訂單－服務完成'} as never);
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 expect(await screen.findByText('全額補助，三期免繳')).toBeVisible();
 const periods=within(screen.getByRole('region',{name:'客戶收款與補助退款明細'}));
 for(const name of [/訂金/,/第一期/,/第二期/]){const rowEl=periods.getByRole('row',{name});const row=within(rowEl);expect(row.getAllByText('免繳')).toHaveLength(2);expect(row.getByText('NT$ 0',{exact:true})).toBeVisible();expect(rowEl).not.toHaveTextContent('已收 NT$ 0');expect(rowEl).not.toHaveTextContent('尚無已核銷入帳');}
 expect(within(screen.getByLabelText('月嫂薪資匯總')).getByText('尚待出款',{exact:true}).nextElementSibling).toHaveTextContent('—');
 expect(screen.queryByRole('button',{name:'發送通知'})).not.toBeInTheDocument();
 expect(screen.queryByRole('row',{name:/補助款退還客戶/})).not.toBeInTheDocument();
 expect(differenceResolutionClient.syncHistoricalBaseline).not.toHaveBeenCalled();
 expect(screen.getByText(/尚未建立月嫂應付/)).toBeVisible();
 expect(screen.queryByText(/未指派服務人員|本案具備計算條件/)).not.toBeInTheDocument();
 expect(screen.queryByRole('button',{name:'更新帳務計算'})).not.toBeInTheDocument();
 expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
});
it.each([
 ['split', /方案 1（補助款給月嫂）/],
 ['direct', /方案 3（政府直撥給月嫂）/],
] as const)('全額免自備可保存 %s，不提供方案 2 或舊直退確認',async(scheme,label)=>{
 const emptyPlan={case_no:caseNo,version:0,events:[]};
 vi.mocked(financeAccountingClient.query).mockResolvedValue({
   ...facts(), scheme:'unknown', full_subsidy:true, subsidy_plan:emptyPlan, customer_amount_ntd:0,
   full_subsidy_eligibility:true, customer_fully_received:true, scheme_pending_reason:'full_subsidy_scheme_required',
   can_confirm_direct:false,
 });
 const preview_fingerprint='d'.repeat(64);
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({case_no:caseNo,scheme,plan_version:0,
   subsidy_ntd:12000,total_ntd:12000,confirmation_only:false,payables:[],blocker:null,preview_fingerprint});
 vi.mocked(financeAccountingClient.saveSubsidyPlan).mockResolvedValue({case_no:caseNo,applied_version:1,
   plan:{case_no:caseNo,version:1,events:[{version:1,scheme,actor:'synthetic',created_at:'2026-11-05T00:00:00Z'}]}});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 expect(await screen.findByText('待確認補助撥款方式：方案 1 或方案 3。')).toBeVisible();
 fireEvent.click(screen.getByRole('button',{name:'設定補助方案'}));
 const options=within(screen.getByRole('group',{name:'補助款歸屬'}));
 expect(options.getAllByRole('radio')).toHaveLength(2);
 expect(options.queryByRole('radio',{name:/客戶先墊後退/})).not.toBeInTheDocument();
 expect(screen.queryByRole('button',{name:'確認政府直接退給客戶'})).not.toBeInTheDocument();
 fireEvent.click(options.getByRole('radio',{name:label}));
 const submit=screen.getByRole('button',{name:'儲存方案'});
 await waitFor(()=>expect(submit).toBeEnabled());
 fireEvent.click(submit);
 await waitFor(()=>expect(financeAccountingClient.saveSubsidyPlan).toHaveBeenCalledExactlyOnceWith(
   caseNo,{scheme,expected_version:0,preview_fingerprint},expect.any(String)));
 expect(financeAccountingClient.previewSubsidyPlan).toHaveBeenCalledWith(caseNo,{scheme,expected_version:0},expect.any(AbortSignal));
 expect(financeAccountingClient.confirmArrangement).not.toHaveBeenCalled();
});
it('同期多筆沿款項ID分列，保留到期日餘額與沖正',async()=>{
 const base=facts();const first=base.client_items.find(item=>item.payment_stage==='first')!;
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,client_items:[{...first,identity:'first-a',due_date:'2026-10-10',remaining_ntd:1000},{...first,identity:'first-b',due_date:'2026-11-10',remaining_ntd:2000}],transactions:[{identity:'receipt-a',item_identity:'first-a',occurred_on:'2026-10-11',kind:'receipt',amount_ntd:3000,bank:'sinopac'},{identity:'reversal-a',item_identity:'first-a',occurred_on:'2026-10-12',kind:'reversal',amount_ntd:-1000,bank:'sinopac'}]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const table=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
 const rows=table.getAllByRole('row',{name:/第一期/});expect(rows).toHaveLength(2);
 expect(within(rows[0]).getByText('2026-10-10')).toBeVisible();expect(within(rows[1]).getByText('2026-11-10')).toBeVisible();
 expect(within(rows[0]).getByText('待收 NT$ 1,000')).toBeVisible();expect(within(rows[1]).getByText('待收 NT$ 2,000')).toBeVisible();
 expect(within(rows[0]).getByText(/沖正.*1,000/)).toBeInTheDocument();expect(within(rows[1]).queryByText(/沖正.*1,000/)).not.toBeInTheDocument();
});
it.each([false, true])('分段金額缺值時待核對且不誤報逾期（整筆已結清：%s）', async (settled) => {
 const base=facts();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,staff_items:[{
  ...base.staff_items[0],settled,remaining_ntd:settled ? 0 : 18000,funding_portions:[
   {funding_kind:'client',amount_ntd:18000,settled_ntd:0,remaining_ntd:18000,due_date:'2000-01-01'},
   {funding_kind:'subsidy',amount_ntd:12000,settled_ntd:null,remaining_ntd:null,due_date:'2000-01-01'},
  ],
 }]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const table=within(await screen.findByRole('region',{name:'月嫂薪資與核銷明細'}));
 const subsidy=table.getByRole('row',{name:/補助款 台新/});
 expect(subsidy).toHaveTextContent('已核銷 待確認');
 expect(subsidy).toHaveTextContent('待付 待確認');
 expect(subsidy).toHaveTextContent('分段與總額不一致・待核對');
 expect(subsidy).not.toHaveTextContent(/NT\$ 0|已屆撥款日・待出款/);
 expect(table.getByRole('row',{name:/自備款 永豐/})).toHaveTextContent(settled ? '已結清' : '已屆撥款日・待出款');
});
it('正式撥款日期缺值不推次月15日，分段保留各自日期',async()=>{
 const base=facts();vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,staff_items:[{...base.staff_items[0],funding_portions:[{funding_kind:'client',amount_ntd:18000,settled_ntd:0,remaining_ntd:18000,due_date:'2026-11-01'},{funding_kind:'subsidy',amount_ntd:12000,settled_ntd:0,remaining_ntd:12000,due_date:null}]}]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const table=await screen.findByRole('region',{name:'月嫂薪資與核銷明細'});
 expect(table).not.toHaveTextContent('服務結束次月15日');expect(table).toHaveTextContent('日期待確認');expect(table).toHaveTextContent('2026-11-01');
});
it.each([0, 500])('單案一般退款與補助分開，讀取同案已退及餘額（已退 %s）', async (actual) => {
 const row = {identity:'completed-refund',direction:'payable' as const,label:'一般退款',party:'合成客戶',
  expected_ntd:2000,actual_ntd:actual,remaining_ntd:2000-actual,settled:false,has_payment:actual>0,version:'1',due_date:null,obligation_type:'refund'};
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),client_items:[
  row,{...row,identity:'program-refund',label:'補助退款',obligation_type:'subsidy_return',expected_ntd:12000,
   actual_ntd:0,remaining_ntd:12000,has_payment:false},
 ]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const general=within(await screen.findByRole('region',{name:/^一般退款$/}));
 const details=general.getByRole('row',{name:/客戶退款.*一般退款/});
 expect(details).toHaveTextContent('NT$ 2,000');
 expect(details).toHaveTextContent(actual ? '已退 NT$ 500' : '已退 NT$ 0');
 expect(details).toHaveTextContent(actual ? '待退 NT$ 1,500' : '待退 NT$ 2,000');
 expect(general.queryByRole('row',{name:/補助款退還客戶/})).not.toBeInTheDocument();
 const subsidy=within(screen.getByRole('region',{name:"客戶收款與補助退款明細"}));
 expect(subsidy.getAllByRole('row',{name:/補助款退還客戶/})).toHaveLength(1);
 expect(subsidy.queryByRole('row',{name:/客戶退款.*一般退款/})).not.toBeInTheDocument();
 expect(screen.queryByRole('button',{name:'建立退款'})).not.toBeInTheDocument();
});
it.each([
 {actual:0, statusLabel:'已結清'},
 {actual:500, statusLabel:'已結清'},
 {actual:2000, statusLabel:'已完成退款'},
])('一般退款結清時，實退 $actual 元顯示「$statusLabel」', async ({actual, statusLabel}) => {
 const base=facts();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({
  ...base,
  client_items:[{
   identity:'settled-refund', direction:'payable', obligation_type:'refund', label:'一般退款',
   party:'合成客戶', expected_ntd:2000, actual_ntd:actual, remaining_ntd:0, settled:true,
   has_payment:actual>0, version:'1', due_date:null,
  }],
  transactions:actual>0 ? [...base.transactions, {
   identity:'settled-refund-payment', item_identity:'settled-refund', kind:'refund',
   occurred_on:'2026-11-15', amount_ntd:actual, bank:'taishin',
  }] : base.transactions,
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);

 const table=within(await screen.findByRole('region',{name:'一般退款明細，可左右捲動'}));
 const row=table.getByRole('row',{name:/客戶退款.*一般退款/});
 const statusColumn=table.getAllByRole('columnheader').indexOf(table.getByRole('columnheader',{name:'核銷狀態'}));
 const status=within(row).getAllByRole('cell')[statusColumn];
 expect(status).toBeVisible();
 expect(status).toHaveTextContent(new RegExp(`^${statusLabel}$`));
});
it('退款正式日期缺值保留待確認，不以市府核撥代替',async()=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),client_items:[{identity:'refund-date',direction:'payable',label:'一般退款',party:'合成客戶',expected_ntd:1000,actual_ntd:0,remaining_ntd:1000,has_payment:false,version:'1',due_date:null,obligation_type:'refund'}]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const row=await screen.findByRole('row',{name:/客戶退款.*一般退款/});expect(row).toHaveTextContent('日期待確認');expect(row).not.toHaveTextContent('市府核撥後退款');
});

it.each([false,true])('方案一已確認時，整期入款不列為單案實收（共享流水 %s）',async shared=>{
 const openGovernmentList=vi.fn();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),scheme:'split',full_subsidy:true,
  subsidy_plan:{...plan,version:1,events:[{version:1,scheme:'split',actor:'synthetic',created_at:'2026-11-01T00:00:00Z'}]},
  cash_by_flow:{C:0,G:shared?0:5000,PS:0,PT:0,RS:0,RT:0},
  bank_facts:[{identity:'whole',occurred_on:'2026-11-10',direction:'in',amount_ntd:5000,cases:shared?[caseNo,'OTHER']:[caseNo],bank:'taishin',cash_flow:'G'}]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded onOpenGovernmentList={openGovernmentList}/>);
 const section=(await screen.findByRole('region',{name:'客戶收款與補助退款明細'})).closest('details');
 expect(section).not.toHaveTextContent(/政府補助款|政府款待入|逐案實收|NT\$ 5,000/);
 fireEvent.click(screen.getByRole('button',{name:'前往政府補助清單 →'}));
 expect(openGovernmentList).toHaveBeenCalledOnce();
 expect(subsidyPeriodClient.caseCoverage).not.toHaveBeenCalled();
});
it.each([false,true])('正式直付且衝突%s時，保留正確工會處理狀態',async conflict=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),scheme:'direct',scheme_conflict:conflict,arrangement:{case_no:caseNo,version:1,events:[{version:1,action:'confirm_direct',actor:'synthetic',created_at:'2026-11-01T00:00:00Z',reason:'正式確認'}]},bank_facts:conflict?[{identity:'gov',occurred_on:'2026-11-11',direction:'in',amount_ntd:5000,cases:[caseNo],bank:'taishin',cash_flow:'G'}]:[]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 expect(await screen.findByText(conflict?'補助安排與收款來源衝突，待核對':/政府直退／工會不經手/)).toBeVisible();
 if(conflict){
  expect(screen.getByText('補助安排與收款來源衝突，待核對')).toHaveClass('ui-feedback-banner--warning');
  expect(screen.queryByText(/政府直退／工會不經手/)).not.toBeInTheDocument();
 }
});
it('已確認非市民零補助，不提供方案設定或政府補助入口', async () => {
 const base = facts();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base, subsidy_ntd: 0, scheme: 'unknown',
  collection_progress: {...base.collection_progress!, no_subsidy_required: true}});
 vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({case_no: caseNo, identity_status: '非市民'} as never);
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded onOpenGovernmentList={vi.fn()}/>);

 const message = await screen.findByText('非市民・無政府補助（不需設定補助方案）');
 const section = within(message.closest('details')!);
 expect(message).toBeVisible();
 expect(section.queryByText('補助方案待確認')).not.toBeInTheDocument();
 expect(section.queryByRole('button', {name: /設定補助方案|修改補助方案|前往政府補助清單/})).not.toBeInTheDocument();
});

it('零補助仍有原退款與衝突時，顯示異常並保留核對入口', async () => {
 const base = facts();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base, subsidy_ntd: 0, scheme: 'unknown',
  scheme_conflict: true, scheme_pending_reason: 'zero_subsidy_funding_conflict',
  collection_progress: {...base.collection_progress!, no_subsidy_required: false},
  client_items: [...base.client_items, {...base.client_items[0], identity: 'old-subsidy-return',
   obligation_type: 'subsidy_return', direction: 'payable'}]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded onOpenGovernmentList={vi.fn()}/>);

 const message = await screen.findByText(/仍有補助紀錄/);
 const section = within(message.closest('details')!);
 expect(message).toBeVisible();
 expect(section.queryByText(/不需設定補助方案/)).not.toBeInTheDocument();
 expect(section.getByRole('button', {name: '前往政府補助清單 →'})).toBeVisible();
});

it.each([
 [12000,true],[null,true],[0,true],[12000,false],[null,false],
] as const)('補助金額 %s 與方案設定權限 %s 各自讀回',async(subsidy,canEdit)=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),subsidy_ntd:subsidy,scheme:'unknown',
  subsidy_plan:canEdit?plan:null,cash_by_flow:null,bank_facts:[]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 await screen.findByText('補助方案待確認');
 if(subsidy===12000) expect(screen.getByLabelText('政府補助款預估')).toBeVisible();
 else expect(screen.queryByLabelText('政府補助款預估')).not.toBeInTheDocument();
 const button=screen.getByRole('button',{name:'設定補助方案'});
 expect(button.closest('details')).toHaveTextContent(/02.*補助方案/);
 if(canEdit){
  expect(button).toBeEnabled();
  fireEvent.click(button);
  expect(screen.getByRole('region',{name:'設定補助退款方案'})).toBeVisible();
 }else{
  expect(button).toBeDisabled();
  fireEvent.click(button);
  expect(screen.queryByRole('region',{name:'設定補助退款方案'})).not.toBeInTheDocument();
 }
 expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
});

it('正式零額款仍保留原到期日',async()=>{
 const base=facts();vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,client_items:[{...base.client_items[0],expected_ntd:0,actual_ntd:0,remaining_ntd:0,due_date:'2026-10-15'}]});wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const row=await screen.findByRole('row',{name:/訂金.*2026-10-15/});expect(row).toHaveTextContent('免繳');expect(row).toHaveTextContent('2026-10-15');
});

it('正常未付款只有待付，不以應付減已付顯示差額操作',async()=>{
 const scheduled=facts();scheduled.staff_items=[{...scheduled.staff_items[0],due_date:'2026-11-15'}];
 vi.mocked(financeAccountingClient.query).mockResolvedValue(scheduled);
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);const table=await screen.findByRole('region',{name:'月嫂薪資與核銷明細'});
 expect(table).toHaveTextContent('待出款');expect(within(table).queryByRole('button',{name:'處置差額'})).not.toBeInTheDocument();
});
it('Root 可標記歷史無佐證結案，非 Root 不顯示按鈕',async()=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),historical_stages:true,transactions:[]});
 const current=vi.spyOn(sessionClient,'getCurrentUser');
 try{
  current.mockReturnValue({is_root:false} as never);
  const first=wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  await screen.findByRole('region',{name:'客戶收款與補助退款明細'});
  await openAdvancedTools();
  expect(screen.queryByRole('button',{name:'標記歷史結案（Root）'})).not.toBeInTheDocument();
  first.unmount();
  current.mockReturnValue({is_root:true} as never);
  const marker={case_no:caseNo,reason:'歷史案件查無銀行銷帳佐證，人工確認結案',actor:'admin_user_id:1',created_at:'2026-12-04T00:00:00+08:00'};
  vi.mocked(monthlyAccountingClient.mark).mockResolvedValue(marker as never);
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  await openAdvancedTools();
  fireEvent.click(await screen.findByRole('button',{name:'標記歷史結案（Root）'}));
  fireEvent.click(screen.getByLabelText('確認查無銷帳證據，將移出進行中案件與帳務統計'));
  fireEvent.click(screen.getByRole('button',{name:'確認標記結案'}));
  await waitFor(()=>expect(monthlyAccountingClient.mark).toHaveBeenCalledWith(caseNo,'',expect.any(Object),expect.any(String),false));
  await act(async()=>{await new Promise(resolve=>setTimeout(resolve,50));});
  expect(screen.getByText(/標記為歷史結案/)).toBeVisible();
  expect(screen.queryByRole('button',{name:'標記歷史結案（Root）'})).not.toBeInTheDocument();
 }finally{current.mockRestore();vi.mocked(monthlyAccountingClient.marker).mockResolvedValue(null);}
});
it.each(['refund-only', 'bank-only'] as const)('Root 可結案已有 %s 證據的歷史案，需明確確認', async evidence => {
  const original = facts();
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
    ...original, historical_stages: true, received_ntd: 0,
    transactions: evidence === 'refund-only' ? [{
      identity: 'historical-refund', item_identity: 'refund:1', occurred_on: '2026-10-01',
      kind: 'refund', amount_ntd: 10000, bank: 'sinopac',
    }] : [],
    bank_facts: evidence === 'bank-only' ? [{
      identity: 'bank:101', occurred_on: '2026-10-01', direction: 'out', amount_ntd: 10000,
      cases: [caseNo], bank: 'sinopac', cash_flow: 'RS',
    }] : [],
  });
  vi.mocked(monthlyAccountingClient.mark).mockResolvedValue({
    case_no: caseNo, reason: '', actor: 'admin_user_id:1', created_at: '2026-12-04T00:00:00+08:00',
  });
  const current = vi.spyOn(sessionClient, 'getCurrentUser').mockReturnValue(
    AdminPublicSchema.parse({id: 1, username: 'root', display_name: '測試', role: 'admin', is_root: true}),
  );
  try {
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
    const open = () => fireEvent.click(screen.getByRole('button', {name: '標記歷史結案（Root）'}));
    await openAdvancedTools();
    await screen.findByRole('button', {name: '標記歷史結案（Root）'});
    open();
    expect(screen.getByText('本案已有既有的交易／銀行紀錄，請確認後再結案。')).toBeVisible();
    const submit = () => screen.getByRole('button', {name: '確認標記結案'});
    const confirm = () => screen.getByRole('checkbox', {name: '我確認保留原交易與銀行紀錄並標記結案'});
    expect(submit()).toBeDisabled();
    fireEvent.click(submit());
    expect(monthlyAccountingClient.mark).not.toHaveBeenCalled();
    fireEvent.click(confirm());
    expect(submit()).toBeEnabled();
    fireEvent.click(screen.getByRole('button', {name: '取消'}));
    open();
    expect(confirm()).not.toBeChecked();
    fireEvent.click(confirm());
    fireEvent.change(screen.getByRole('textbox', {name: '結案原因（選填）'}), {target: {value: '不保留舊表單的確認'}});
    expect(submit()).toBeDisabled();
    fireEvent.change(screen.getByRole('textbox', {name: '結案原因（選填）'}), {target: {value: ''}});
    fireEvent.click(confirm());
    fireEvent.click(submit());
    await waitFor(() => expect(monthlyAccountingClient.mark).toHaveBeenCalledWith(
      caseNo, '', Object.fromEntries([...original.client_items, ...original.staff_items].map(item => [item.identity, item.version])),
      expect.any(String), true,
    ));
    expect(await screen.findByText(/標記為歷史結案/)).toBeVisible();
    expect(screen.queryByRole('button', {name: '標記歷史結案（Root）'})).not.toBeInTheDocument();
  } finally {
    current.mockRestore();
  }
});


it.each([
  ['訂單取消', ''],
  ['成立後未服務', '  '],
] as const)('Root 可為%s標記帳務結案，先確認保留原銀行紀錄，空白原因送出空字串', async (orderStatus, reason) => {
  const original = facts();
  vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({case_no: caseNo, order_status: orderStatus} as never);
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
    ...original, historical_stages: false, accounting_close_eligible: true,
    bank_facts: [{identity: 'bank:101', occurred_on: '2026-10-01', direction: 'out', amount_ntd: 400,
      cases: [caseNo], bank: 'sinopac', cash_flow: 'RS'}],
  });
  vi.mocked(monthlyAccountingClient.mark).mockResolvedValue({
    case_no: caseNo, reason: '', actor: 'root', created_at: '2026-12-04',
  });
  const current = vi.spyOn(sessionClient, 'getCurrentUser').mockReturnValue(
    AdminPublicSchema.parse({id: 1, username: 'root', display_name: '測試', role: 'admin', is_root: true}),
  );
  try {
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
    await openAdvancedTools();
    fireEvent.click(await screen.findByRole('button', {name: '標記帳務結案（Root）'}));
    expect(screen.getByText(/Root 將逐筆結清未清金額/)).toBeVisible();
    fireEvent.change(screen.getByLabelText('結案原因（選填）'), {target: {value: reason}});
    const submit = screen.getByRole('button', {name: '確認標記結案'});
    expect(submit).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox', {name: '我確認保留原交易與銀行紀錄並標記結案'}));
    fireEvent.click(submit);
    expect(await screen.findByText(/標記為帳務結案/)).toBeVisible();
    expect(monthlyAccountingClient.mark).toHaveBeenCalledWith(
      caseNo, '', expect.any(Object), expect.any(String), true,
    );
  } finally {
    current.mockRestore();
  }
});

it('結案 client 只在明確要求時才傳送銀行證據確認', async () => {
  const path = '../../../../../../../api/finance_import/monthly_accounting_client';
  const { monthlyAccountingClient: realClient } = await vi.importActual<typeof import('../../../../../../../api/finance_import/monthly_accounting_client')>(path);
  const token = vi.spyOn(sessionClient, 'getToken').mockReturnValue('synthetic-token');
  const post = vi.spyOn(transport, 'post').mockResolvedValue({
    success: true, message: '', data: {case_no: caseNo, reason: '', actor: 'root', created_at: '2026-12-04'},
  });
  try {
    const url = `/api/v1/finance-import/cases/${caseNo}/accounting/historical-marker`;
    const base = {reason: '', source_versions: {refund: '1'}, confirmed_unverifiable: true};
    await realClient.mark(caseNo, '', {refund: '1'}, 'plain');
    expect(post).toHaveBeenNthCalledWith(1, url, base, expect.objectContaining({headers: {'Idempotency-Key': 'plain'}}));
    await realClient.mark(caseNo, '', {refund: '1'}, 'explicit', true);
    expect(post).toHaveBeenNthCalledWith(2, url, {...base, allow_existing_bank_evidence: true},
      expect.objectContaining({headers: {'Idempotency-Key': 'explicit'}}));
  } finally {
    post.mockRestore();
    token.mockRestore();
  }
});

it('案件重讀發現新銀行紀錄時要求重新確認', async () => {
  const original = {...facts(), historical_stages: true, transactions: []};
  vi.mocked(financeAccountingClient.query).mockResolvedValue({...original, bank_facts: [{
    identity: 'new-refund', occurred_on: '2026-10-01', direction: 'out', amount_ntd: 10000,
    cases: [caseNo], bank: 'sinopac',
  }]}).mockResolvedValueOnce(original);
  vi.mocked(monthlyAccountingClient.mark).mockRejectedValueOnce(
    new ApiHttpError(409, 'historical_accounting_has_bank_transactions', 'requires confirmation'),
  );
  const current = vi.spyOn(sessionClient, 'getCurrentUser').mockReturnValue({is_root: true} as never);
  try {
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
    await openAdvancedTools();
    fireEvent.click(await screen.findByRole('button', {name: '標記歷史結案（Root）'}));
    fireEvent.click(screen.getByRole('checkbox', {name: '確認查無銷帳證據，將移出進行中案件與帳務統計'}));
    fireEvent.click(screen.getByRole('button', {name: '確認標記結案'}));
    expect(await screen.findByText('本案有交易或銀行紀錄，請核對重讀後的資料，再勾選確認。')).toBeVisible();
    expect(await screen.findByRole('checkbox', {name: '我確認保留原交易與銀行紀錄並標記結案'})).not.toBeChecked();
    expect(screen.getByRole('button', {name: '確認標記結案'})).toBeDisabled();
    expect(monthlyAccountingClient.mark).toHaveBeenCalledTimes(1);
  } finally {
    current.mockRestore();
  }
});

it('Root 的不符合資格案件不顯示結案按鈕', async () => {
  const current = vi.spyOn(sessionClient, 'getCurrentUser').mockReturnValue({is_root: true} as never);
  try {
    vi.mocked(financeAccountingClient.query).mockResolvedValue({
      ...facts(), historical_stages: false, accounting_close_eligible: false,
    });
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
    await screen.findByRole('region', {name: '客戶收款與補助退款明細'});
    await openAdvancedTools();
    expect(screen.queryByRole('button', {name: '標記歷史結案（Root）'})).not.toBeInTheDocument();
    expect(screen.queryByRole('button', {name: '標記帳務結案（Root）'})).not.toBeInTheDocument();
  } finally {
    current.mockRestore();
  }
});
it('關閉抽屜後重新開啟改由正式帳務讀回標記狀態',async()=>{
 const marker={case_no:caseNo,reason:'歷史案件查無銀行銷帳佐證，人工確認結案',actor:'admin_user_id:1',created_at:'2026-12-04T00:00:00+08:00'};
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),historical_stages:true,transactions:[],historical_marker:marker} as never);
 const current=vi.spyOn(sessionClient,'getCurrentUser').mockReturnValue({is_root:true} as never);
 try{
  const first=wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  await waitFor(()=>expect(screen.getByText(/標記為歷史結案/)).toBeVisible());
  first.unmount();
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  await waitFor(()=>expect(screen.getByText(/標記為歷史結案/)).toBeVisible());
  expect(screen.queryByRole('button',{name:'標記歷史結案（Root）'})).not.toBeInTheDocument();
 }finally{current.mockRestore();}
});
it('不關抽屜切換案號不殘留前案已結案狀態',async()=>{
 const caseB='115000702';
 const marker={case_no:caseNo,reason:'歷史案件查無銀行銷帳佐證，人工確認結案',actor:'admin_user_id:1',created_at:'2026-12-04T00:00:00+08:00'};
 vi.mocked(financeAccountingClient.query).mockImplementation(async requested=>({...facts(),case_no:requested,historical_stages:true,transactions:[]}) as never);
 vi.mocked(monthlyAccountingClient.mark).mockResolvedValue(marker as never);
 const current=vi.spyOn(sessionClient,'getCurrentUser').mockReturnValue({is_root:true} as never);
 try{
  const view=wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  await openAdvancedTools();
  fireEvent.click(await screen.findByRole('button',{name:'標記歷史結案（Root）'}));
  fireEvent.click(screen.getByLabelText('確認查無銷帳證據，將移出進行中案件與帳務統計'));
  fireEvent.click(screen.getByRole('button',{name:'確認標記結案'}));
  await waitFor(()=>expect(screen.getByText(/標記為歷史結案/)).toBeVisible());
  view.rerender(<UnsavedChangesProvider><FinanceCaseAccounting initialCase={caseB} embedded/></UnsavedChangesProvider>);
  await openAdvancedTools();
  expect(await screen.findByRole('button',{name:'標記歷史結案（Root）'})).toBeVisible();
  expect(screen.queryByText(/標記為歷史結案/)).not.toBeInTheDocument();
 }finally{current.mockRestore();}
});
it('有逐人薪資試算時仍無正式應付，逐人顯示應付狀態',async()=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({
  ...facts(), accounting_action_hints:actionHints({payroll_review_required:true}), historical_stages:true, scheme:'waiting', staff_items:[],
  staff_accounting_availability:[{
   assignment_id:1,staff_id:7,staff_union_no:'E007',party:'合成月嫂甲',obligation_identities:[],status:'not_established',
   estimated_amount_ntd:48000,pending_reasons:['historical_payroll_funding_pending'],
   estimated_self_pay_date:null,estimated_subsidy_date:null,
  },{
   assignment_id:2,staff_id:8,party:'合成月嫂乙',obligation_identities:[],status:'needs_review',
   pending_reasons:['payroll_rate_policy_not_found'],estimated_self_pay_date:null,estimated_subsidy_date:null,
  }],
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const availabilityEl=await screen.findByRole('region',{name:'歷史月嫂應付依據'});
 const availability=within(availabilityEl);
 expect(availability.getByText('E007 合成月嫂甲')).toBeVisible();
 expect(availabilityEl).not.toHaveTextContent('可建帳，尚未同步');
 expect(availability.getByText('E007 合成月嫂甲').parentElement).toHaveTextContent('薪資試算 NT$ 48,000，尚未建帳');
 expect(availability.getByText('未設定 合成月嫂乙')).toBeVisible();
 expect(availabilityEl).toHaveTextContent('應付來源待核對');
 expect(availabilityEl).toHaveTextContent('缺少本人的有效計薪費率');
 expect(within(screen.getByLabelText('月嫂薪資')).getByRole('button',{name:'前往帳務更正預覽'})).toBeDisabled();
 expect(availability.getByText('未設定 合成月嫂乙').parentElement).not.toHaveTextContent('NT$ 48,000');
 const table=screen.getByRole('region',{name:'月嫂薪資與核銷明細'});
 expect(table).toHaveTextContent('尚未建立月嫂應付明細');
 expect(table).not.toHaveTextContent('NT$ 48,000');
 expect(table).not.toHaveTextContent('待排程出款');
 expect(differenceResolutionClient.syncHistoricalBaseline).not.toHaveBeenCalled();
});
it('現行兩位月嫂只建帳一位，03 主動提示並保留已建帳列', async () => {
 const base=facts();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,accounting_action_hints:actionHints({payroll_review_required:true}),historical_stages:false,scheme:'advance',
  staff_accounting_availability:[
   {assignment_id:1,staff_id:27,party:'已確認月嫂',obligation_identities:['staff'],status:'formal',pending_reasons:[],estimated_self_pay_date:null,estimated_subsidy_date:null},
   {assignment_id:2,staff_id:22,party:'待建帳月嫂',obligation_identities:[],status:'not_established',pending_reasons:['historical_payroll_obligation_not_established'],estimated_self_pay_date:null,estimated_subsidy_date:null},
  ]});
 vi.mocked(accountingPricingClient.unsettledAdjustment).mockResolvedValue(modernAdjustment);
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const payroll=within(await screen.findByLabelText('月嫂薪資'));
 const notice=payroll.getByLabelText('月嫂薪資待核對');
 expect(notice).toHaveTextContent('部分月嫂尚未建立正式應付，請核對排班與薪資來源。');
 expect(within(notice).getByRole('button',{name:'前往帳務更正預覽'})).toBeEnabled();
 expect(payroll.getByText('未設定 待建帳月嫂')).toBeVisible();
 expect(payroll.getByText('已有計薪來源，正式應付尚未建立。')).toBeVisible();
 expect(payroll.getByText('已建立應付合計')).toBeVisible();
 expect(accountingPricingClient.applyUnsettledAdjustment).not.toHaveBeenCalled();
});

it.each([
 [false, 'payroll_funding_requires_review', '差額涉及已有資金分配的月嫂分期'],
 [true, 'historical_payroll_source_requires_review', '歷史案件缺少可驗證的排班、採納或計價來源'],
] as const)('03 薪資異常以正式查詢原因阻擋更正（歷史案=%s）', async (historical,reason,description) => {
 const check=vi.mocked(accountingPricingClient.unsettledAdjustment).mockResolvedValue({
  ...modernAdjustment,status:'blocked',reason_code:reason,preview_fingerprint:null,
 });
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),historical_stages:historical});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const payroll=within(await screen.findByLabelText('月嫂薪資'));
 const action=await payroll.findByRole('button',{name:'前往帳務更正預覽'});
 expect(check).toHaveBeenCalledTimes(1);
 expect(screen.getByRole('region',{name:'未結清帳務差額'})).toHaveTextContent(description);
 if (historical) {
  expect(action).toBeDisabled();
  expect(payroll.getByText(/來源未確認，不可在此更正/)).toBeVisible();
 } else {
  fireEvent.click(action);
  expect(await screen.findByLabelText('逐筆帳務差額')).toBeVisible();
  expect(check).toHaveBeenCalledTimes(2);
  expect(screen.getByRole('region',{name:'未結清帳務差額'})).toHaveFocus();
 }
 expect(screen.queryByRole('button',{name:'確認更正未結清帳務'})).not.toBeInTheDocument();
 expect(accountingPricingClient.applyUnsettledAdjustment).not.toHaveBeenCalled();
});

it.each([false,true])('03 預覽逐人正式計算；僅按下確認後才採用（歷史案=%s）', async historical => {
 const payrollRow={...modernAdjustment.payroll_rows[0], assignment_id:11, service_days:4, service_hours:32,
  action:'create_missing' as const, before_ntd:0, after_ntd:9600, delta_ntd:9600, remaining_before_ntd:0};
 const check=vi.mocked(accountingPricingClient.unsettledAdjustment).mockResolvedValue({
  ...modernAdjustment,reason_code:'payroll_entitlement_mismatch',payroll_rows:[payrollRow],
 });
 const base=facts();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,historical_stages:historical,staff_items:historical?[]:base.staff_items});
 const apply=vi.mocked(accountingPricingClient.applyUnsettledAdjustment).mockImplementation(async()=>{
  check.mockResolvedValue(unchangedAdjustment);
  notifyCaseAccountingChanged(caseNo);
  return unchangedAdjustment;
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const payroll=within(await screen.findByLabelText('月嫂薪資'));
 const action=await payroll.findByRole('button',{name:'前往帳務更正預覽'});
 await waitFor(()=>expect(action).toBeEnabled());
 expect(check).toHaveBeenCalledTimes(1);
 expect(apply).not.toHaveBeenCalled();
 fireEvent.click(action);
 const detail=await screen.findByLabelText('逐筆帳務差額');
 expect(detail).toHaveTextContent('排班 4 天／32 小時');
 expect(detail).toHaveTextContent('未建帳，預計新增');
 expect(detail).toHaveTextContent('本金 NT$ 0 → NT$ 9,600');
 expect(check).toHaveBeenCalledTimes(2);
 expect(apply).not.toHaveBeenCalled();
 fireEvent.change(screen.getByLabelText('帳務更正原因'),{target:{value:'核對正式排班與費率'}});
 fireEvent.click(screen.getByRole('button',{name:'確認更正未結清帳務'}));
 await waitFor(()=>expect(apply).toHaveBeenCalledExactlyOnceWith(caseNo,modernAdjustment.preview_fingerprint,'核對正式排班與費率',expect.any(String)));
 await waitFor(()=>expect(financeAccountingClient.query).toHaveBeenCalledTimes(2));
});

it('已建立應付但付款日與補助流向未定時顯示付款安排待確認，不推定為可排程出款',async()=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({
  ...facts(),historical_stages:true,scheme:'waiting',subsidy_ntd:12000,customer_amount_ntd:48000,
  staff_items:[{identity:'staff-obligation:assignment:1',direction:'payable',label:'服務費',party:'合成月嫂甲',expected_ntd:48000,actual_ntd:0,remaining_ntd:48000,has_payment:false,version:'1',due_date:null}],
  staff_accounting_availability:[{assignment_id:1,staff_id:7,party:'合成月嫂甲',obligation_identities:['staff-obligation:assignment:1'],status:'formal',pending_reasons:['historical_payroll_due_date_missing','historical_payroll_funding_source_missing'],estimated_self_pay_date:null,estimated_subsidy_date:null}],
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const table=await screen.findByRole('region',{name:'月嫂薪資與核銷明細'});
 expect(table).toHaveTextContent('NT$ 48,000');
 expect(table).toHaveTextContent('尚無已核銷出款');
 expect(table).toHaveTextContent('付款安排待確認');
 expect(table).not.toHaveTextContent('待排程出款');
 expect(screen.queryByText('已有正式應付')).not.toBeInTheDocument();
 expect(screen.queryByText('原正式應付缺少到期日，金額與付款紀錄保留。')).not.toBeInTheDocument();
 expect(screen.queryByText('應付來源待核對')).not.toBeInTheDocument();
});
it('既有永豐出款核銷後讀回 48,000 應付、47,985 實付、15 手續費與 0 剩餘待付，補助仍待查',async()=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({
  ...facts(),historical_stages:true,scheme:'waiting',subsidy_ntd:12000,customer_amount_ntd:48000,payable_ntd:48000,paid_ntd:48000,
  staff_items:[{identity:'staff-obligation:assignment:1',direction:'payable',label:'服務費',party:'合成月嫂甲',expected_ntd:48000,actual_ntd:48000,remaining_ntd:0,has_payment:true,settled:true,version:'1',due_date:null}],
  transactions:[{identity:'payout:1',item_identity:'staff-obligation:assignment:1',occurred_on:'2026-10-15',kind:'payout',amount_ntd:48000,bank:'sinopac',bank_amount_ntd:47985,transfer_fee_ntd:15}],
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const table=await screen.findByRole('region',{name:'月嫂薪資與核銷明細'});
 expect(table).toHaveTextContent('NT$ 48,000');
 expect(table).toHaveTextContent('銀行實付 NT$ 47,985');
 expect(table).toHaveTextContent('NT$ 15');
 expect(table).toHaveTextContent('手續費內扣結清');
 expect(within(screen.getByLabelText('月嫂薪資匯總')).getByText('已付齊')).toBeVisible();
 expect(screen.getAllByText('補助歸屬待確認').length).toBeGreaterThan(0);
});
it.each([false,true])('正式追償來源可定位%s時才進既有核對入口',async located=>{
 vi.mocked(differenceResolutionClient.staff).mockResolvedValue({case_no:caseNo,items:[{identity:'recovery-1',staff_id:11,party:'合成月嫂',original_ntd:1000,remaining_ntd:1000,noncash_ntd:0,version:1,status:'待追償',related_cases:[caseNo],source_obligation_identities:located?['staff']:[],has_source_cash_evidence:located}],events:[]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 if(located){fireEvent.click(await screen.findByRole('button',{name:'核對追償'}));expect(screen.getByRole('region',{name:'月嫂追償核對'})).toHaveTextContent('recovery-1');}else{expect(await screen.findByText('差額待查')).toBeVisible();expect(screen.queryByRole('button',{name:'核對追償'})).not.toBeInTheDocument();}
 expect(differenceResolutionClient.apply).not.toHaveBeenCalled();
});
it('退款通知沒有可點擊但無handler的操作',async()=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),client_items:[{identity:'refund-no-notice',direction:'payable',label:'一般退款',party:'合成客戶',expected_ntd:1000,actual_ntd:0,remaining_ntd:1000,has_payment:false,version:'1',due_date:null,obligation_type:'refund'}]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);const row=await screen.findByRole('row',{name:/客戶退款.*一般退款/});expect(within(row).queryByRole('button',{name:'通知'})).not.toBeInTheDocument();
});


it('對帳顯示後端服務費差額而不增加客戶應收或推定負擔人',async()=>{
 const data:CaseAccounting={...facts(),unallocated_service_difference_ntd:2800,customer_amount_ntd:0,subsidy_ntd:2800};
 vi.mocked(financeAccountingClient.query).mockResolvedValue(data);
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 expect(await screen.findByText('待人工對帳服務費差額 NT$ 2,800，負擔歸屬待確認。')).toBeInTheDocument();
 expect(vi.mocked(financeAccountingClient.query)).toHaveBeenCalled();
});

describe('歷史原款項契約',()=>{
 it('免自備只顯示整案判定，不補三期、日期或月嫂應付',async()=>{
  vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),historical_stages:true,
   full_subsidy_eligibility:true,full_subsidy:true,accounting_pending_reasons:[],scheme:'split',
   client_items:[],staff_items:[],transactions:[],customer_amount_ntd:0,customer_fully_received:null,
   receivable_ntd:null,received_ntd:null,remaining_in_ntd:null,payable_ntd:null,paid_ntd:null});
  vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({case_no:caseNo,order_status:'歷史訂單－服務完成'} as never);
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  expect(await screen.findByText('全額補助／免自備，客戶應付 NT$ 0')).toBeVisible();
  expect(screen.queryByRole('region',{name:'客戶收款與補助退款明細'})).not.toBeInTheDocument();
  expect(screen.queryByText('不需繳納')).not.toBeInTheDocument();
  expect(screen.getByText('尚無期款資料；免自備判定不代表原款已付或帳務結清。')).toBeVisible();
  expect(within(screen.getByLabelText('月嫂薪資匯總')).queryByText('NT$ 30,000',{exact:true})).not.toBeInTheDocument();
  expect(retiredSendCase).not.toHaveBeenCalled();
  expect(differenceResolutionClient.syncHistoricalBaseline).not.toHaveBeenCalled();
 });
 it('未分期、同期多筆及期別未知沿正式識別分列，原日期與餘額不互代',async()=>{
  const base=facts(), first=base.client_items[1];
  vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,historical_stages:true,full_subsidy:false,
   client_items:[{...first,identity:'original-single',payment_stage:null,obligation_type:'adjustment',label:'原未分期款',due_date:'2025-01-19',expected_ntd:8000,actual_ntd:3000,remaining_ntd:5000,source_event_identity:'event-10'},
    {...first,identity:'first-a',due_date:'2025-02-03',remaining_ntd:1000,source_event_identity:'event-11'},
    {...first,identity:'first-b',due_date:'2025-03-08',remaining_ntd:2000,source_event_identity:'event-12'},
    {...first,identity:'unknown-period',payment_stage:null,obligation_type:'adjustment',label:'原帳期別待確認',due_date:null,remaining_ntd:3000,source_event_identity:'event-13'}],
   transactions:[{identity:'original-receipt',item_identity:'original-single',occurred_on:'2025-01-20',kind:'receipt',amount_ntd:4000,bank:'sinopac'},
    {identity:'original-reversal',item_identity:'original-single',occurred_on:'2025-01-21',kind:'reversal',amount_ntd:-1000,bank:'sinopac'}]});
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  const table=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
  expect(table.getAllByRole('row')).toHaveLength(5);
  const single=table.getByRole('row',{name:/原未分期款/});
  expect(single).toHaveTextContent('2025-01-19');expect(single).toHaveTextContent('待收 NT$ 5,000');
  expect(single).not.toHaveTextContent('原事件');expect(single).not.toHaveTextContent('event-10');
  expect(single).not.toHaveTextContent('original-single');
  expect(single).toHaveTextContent('2025-01-20');expect(single).toHaveTextContent('2025-01-21');
  expect(single).toHaveTextContent('沖正');
  expect(table.getByRole('row',{name:/原帳期別待確認/})).toHaveTextContent('日期待確認');
  expect(table.getAllByRole('row',{name:/第一期/})).toHaveLength(2);
  expect(table.queryByRole('row',{name:/訂金/})).not.toBeInTheDocument();
  expect(table.queryByRole('row',{name:/第二期/})).not.toBeInTheDocument();
 });
 it('未分配收款保留日期金額來源，不配成三期期款或免繳',async()=>{
  vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),historical_stages:true,full_subsidy:false,
   full_subsidy_eligibility:true,scheme_conflict:true,accounting_pending_reasons:['historical_client_cash_requires_review'],
   client_items:[],transactions:[{identity:'unallocated-receipt-2',item_identity:'unallocated',occurred_on:'2025-04-23',kind:'receipt',amount_ntd:4500,bank:'sinopac'}]});
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  const region=await screen.findByRole('region',{name:'期別待確認的原收付款'});
  const receipts=within(region);
  expect(receipts.getByText(/2025-04-23/)).toBeVisible();expect(receipts.getByText(/4,500/)).toBeVisible();
  expect(receipts.getByText(/永豐/)).toBeVisible();
  expect(region).not.toHaveTextContent('unallocated-receipt-2');
  expect(screen.queryByText('全額補助／免自備，客戶應付 NT$ 0')).not.toBeInTheDocument();
  expect(screen.getByText('原收付款與免自備判定不相容，請核對原帳。')).toBeVisible();
  expect(retiredSendCase).not.toHaveBeenCalled();
 });
 it('只有歷史付款證據不稱銀行入帳，未知資格不顯示免自備',async()=>{
  const original=facts().client_items[0];
  vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),historical_stages:true,full_subsidy_eligibility:null,
   full_subsidy:false,accounting_pending_reasons:['historical_subsidy_limit_missing'],transactions:[],
   client_items:[{...original,identity:'legacy-marker',payment_evidence:'historical_paid',source_event_identity:'evidence-7'}]});
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  const row=await screen.findByRole('row',{name:/訂金/});
  expect(row).toHaveTextContent('歷史已付證據，非銀行入帳');
  expect(row).not.toHaveTextContent('尚無已核銷入帳');
  expect(row).not.toHaveTextContent('legacy-marker');
  expect(row).not.toHaveTextContent('原事件');
  expect(row).not.toHaveTextContent('evidence-7');
  expect(screen.getByText('缺少本案有效補助上限，免自備資格待確認。')).toBeVisible();
  expect(screen.queryByText('全額補助／免自備，客戶應付 NT$ 0')).not.toBeInTheDocument();
 });
 it('歷史期款不顯示內部識別與原事件，免繳列兩欄只顯示免繳',async()=>{
  vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),historical_stages:true,full_subsidy:false,
   client_items:[{...facts().client_items[0],identity:'client-obligation:115000032:deposit',payment_stage:'deposit',
    expected_ntd:0,actual_ntd:0,remaining_ntd:0,source_event_identity:'event:abc123',due_date:'2026-10-15'}],
   transactions:[]});
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  const table=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
  const rowEl=table.getByRole('row',{name:/訂金/});
  const row=within(rowEl);
  expect(rowEl).not.toHaveTextContent('client-obligation:');
  expect(rowEl).not.toHaveTextContent('原事件');
  expect(rowEl).not.toHaveTextContent('event:abc123');
  expect(row.getAllByText('免繳')).toHaveLength(2);
  expect(rowEl).not.toHaveTextContent('已收 NT$ 0');
  expect(rowEl).not.toHaveTextContent('尚無已核銷入帳');
 });
 it('月嫂零應付且無出款紀錄時不顯示尚無已核銷出款，改顯示無需出款',async()=>{
  vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),historical_stages:true,
   staff_items:[{identity:'staff-zero',direction:'payable',label:'服務費',party:'合成月嫂',expected_ntd:0,actual_ntd:0,
    remaining_ntd:0,has_payment:false,version:'1',due_date:null}],
   transactions:[]});
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  const table=within(await screen.findByRole('region',{name:'月嫂薪資與核銷明細'}));
  const rowEl=table.getByRole('row',{name:/月嫂服務費/});
  const row=within(rowEl);
  expect(row.getAllByText('無需出款')).toHaveLength(2);
  expect(rowEl).not.toHaveTextContent('尚無已核銷出款');
 });
});


it('已知補助未選方案仍顯示，缺項原因由後端提供且未知金額不補零',async()=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),historical_stages:true,
  subsidy_ntd:null,subsidy_pending_reason:'rate_snapshot_missing',scheme:'unknown',subsidy_plan:plan,
  client_items:[],transactions:[]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const reason=await screen.findByText('缺少有效費率快照，政府補助金額待確認。');
 expect(reason.closest('details')).toHaveTextContent('本案補助 金額待確認');
 expect(screen.queryByRole('row',{name:/政府補助款/})).not.toBeInTheDocument();
 expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
});
it('方案二未建立正式退款時，預估只在退款表外顯示',async()=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),accounting_action_hints:actionHints({subsidy_refund_pending:true,subsidy_reconfirmation_required:true}),scheme:'advance',
  subsidy_plan:{case_no:caseNo,version:1,events:[{version:1,scheme:'advance',actor:'synthetic',created_at:'2026-10-01T00:00:00Z'}]},
  client_items:[],subsidy_payments:[{recipient:'client',party:'合成客戶',amount_ntd:12000,due_date:'2027-02-15',source:'estimate'}]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const region=await screen.findByRole('region',{name:'客戶收款與補助退款明細'});
 expect(region.closest('details')?.querySelector('.finance-refund-summary-bar')).toHaveTextContent('尚無正式退款');
 expect(within(region).queryByRole('row',{name:/補助款退還客戶/})).not.toBeInTheDocument();
 expect(screen.getByText(/預估補助給付 NT\$ 12,000.*2027-02-15/)).toBeVisible();
 expect(region.closest('details')).not.toHaveTextContent(/已結清|已完成退款|逐案實收/);
});
it('已保存正式方案三才顯示工會不經手',async()=>{
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),scheme:'direct',arrangement:null,
  subsidy_plan:{case_no:caseNo,version:1,events:[{version:1,scheme:'direct',actor:'synthetic',created_at:'2026-10-01T00:00:00Z'}]}});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 expect(await screen.findByText(/政府直退／工會不經手/)).toBeVisible();
 expect(screen.queryByRole('row',{name:/政府補助款|補助款退還客戶/})).not.toBeInTheDocument();
});
it('多人中一位來源缺項仍保留他人正式應付與原日期',async()=>{
 const base=facts();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,historical_stages:true,
  staff_items:[{...base.staff_items[0],party:'已確認月嫂',due_date:'2026-11-03',remaining_ntd:30000}],
  staff_accounting_availability:[
   {assignment_id:1,staff_id:1,party:'已確認月嫂',obligation_identities:['staff'],status:'formal',pending_reasons:[],estimated_self_pay_date:null,estimated_subsidy_date:null},
   {assignment_id:2,staff_id:2,party:'缺項月嫂',obligation_identities:[],status:'needs_review',pending_reasons:['service_basis_missing'],estimated_self_pay_date:null,estimated_subsidy_date:null},
  ]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const source=within(await screen.findByRole('region',{name:'歷史月嫂應付依據'}));
 expect(source.getByText('未設定 缺項月嫂')).toBeVisible();expect(source.getByText('未設定 已確認月嫂')).toBeVisible();
 expect(source.queryByText('已有正式應付')).not.toBeInTheDocument();
 expect(source.getByText('應付來源待核對')).toBeVisible();
 expect(source.getByText('缺少歷史服務量依據。')).toBeVisible();
 const formal=within(screen.getByRole('region',{name:'月嫂薪資與核銷明細'})).getByText('已確認月嫂',{exact:true}).closest('tbody');
 expect(formal).toHaveTextContent('2026-11-03');expect(formal).toHaveTextContent('NT$ 30,000');
 expect(differenceResolutionClient.syncHistoricalBaseline).not.toHaveBeenCalled();
});

it.each([false,true])('兩入口對唯一結束日來源 %s 保留正式應付，只呈現有證據的缺期預計日',async unique=>{
 const base=facts();
 const payable={...base.staff_items[0],party:'來源待核對月嫂',due_date:'2027-03-08',remaining_ntd:30000,
  funding_portions:[
   {funding_kind:'client' as const,amount_ntd:18000,due_date:'2027-04-08',settled_ntd:0,remaining_ntd:18000},
   {funding_kind:'subsidy' as const,amount_ntd:12000,due_date:null,settled_ntd:0,remaining_ntd:12000},
  ]};
 const data:CaseAccounting={...base,historical_stages:true,staff_items:[payable,
  {...base.staff_items[0],identity:'other-formal',party:'其他正式月嫂',expected_ntd:4000,due_date:'2027-05-08',remaining_ntd:4000}],
  staff_accounting_availability:[
   {assignment_id:17,staff_id:3,party:'來源待核對月嫂',obligation_identities:['staff'],status:'formal',
    pending_reasons:unique?['historical_payroll_installment_date_pending']:
     ['historical_payroll_assignment_source_ambiguous','historical_payroll_installment_date_pending','historical_payroll_end_date_missing'],
    estimated_self_pay_date:null,estimated_subsidy_date:unique?'2027-02-15':null,recorded_due_date:null},
   {assignment_id:18,staff_id:4,party:'其他正式月嫂',obligation_identities:['other-formal'],status:'formal',
    pending_reasons:[],estimated_self_pay_date:null,estimated_subsidy_date:null,recorded_due_date:null},
  ]};
 vi.mocked(financeAccountingClient.query).mockResolvedValue(data);
 wrapper(<><FinanceCaseAccounting initialCase={caseNo} embedded/><ClientRegistryAccountingSummary caseNo={caseNo} revision={0}/></>);
 await waitFor(()=>expect(screen.getAllByRole('region',{name:'歷史月嫂應付依據'})).toHaveLength(2));
 for(const region of screen.getAllByRole('region',{name:'歷史月嫂應付依據'})){
  const source=within(region);
  expect(source.getByText(/來源待核對月嫂$/)).toBeVisible();
  expect(source.getByText(/其他正式月嫂$/)).toBeVisible();
  expect(source.queryByText(/自備款預計付款日/)).not.toBeInTheDocument();
  if(unique)expect(source.getByText('補助款預計付款日 2027-02-15')).toBeVisible();
  else{
   expect(screen.getAllByText('歷史月嫂指派來源不唯一，請核對歸屬。')).toHaveLength(1);
   expect(source.queryByText(/補助款預計付款日/)).not.toBeInTheDocument();
  }
 }
 const drawer=within(screen.getByRole('region',{name:'月嫂薪資與核銷明細'}));
 expect(drawer.getByText('來源待核對月嫂',{exact:true}).closest('tbody')).toHaveTextContent('2027-04-08');
 expect(drawer.getByText('來源待核對月嫂',{exact:true}).closest('tbody')).toHaveTextContent('NT$ 18,000');
 expect(drawer.getByText('來源待核對月嫂',{exact:true}).closest('tbody')).toHaveTextContent('NT$ 12,000');
 expect(drawer.getByText('其他正式月嫂',{exact:true}).closest('tbody')).toHaveTextContent('2027-05-08');
 const registry=within(screen.getByRole('region',{name:'補助及退款方案摘要（唯讀）'}));
 expect(registry.getByText(/來源待核對月嫂／服務費：30,000 元，應付日 2027-03-08/)).toBeVisible();
 expect(registry.getByText(/其他正式月嫂／服務費：4,000 元，應付日 2027-05-08/)).toBeVisible();
 expect(payable.funding_portions[0].due_date).toBe('2027-04-08');
 expect(payable.funding_portions[1].due_date).toBeNull();
 expect(payable.due_date).toBe('2027-03-08');
 expect(differenceResolutionClient.syncHistoricalBaseline).not.toHaveBeenCalled();
});

it('歷史帳務 API 契約經 strict client 解碼後交抽屜呈現，拒絕未定義付款證據',async()=>{
 const {financeAccountingClient:actualClient}=await vi.importActual<typeof import('../../../../../../../api/finance_import/finance_accounting_client')>('../../../../../../../api/finance_import/finance_accounting_client');
 const raw={...facts(),case_total_ntd:'9007199254740993',historical_stages:true,full_subsidy_eligibility:null,accounting_pending_reasons:[],
  subsidy_pending_reason:'rate_snapshot_missing',client_items:[{...facts().client_items[0],identity:'contract-source',
   source_event_identity:'event-42',payment_evidence:'historical_paid',payment_date:'2025-11-06'}],transactions:[]};
 const token=vi.spyOn(sessionClient,'getToken').mockReturnValue('synthetic-contract-token');
 const request=vi.spyOn(transport,'get').mockResolvedValue({success:true,message:'ok',data:raw});
 try{
  const decoded=await actualClient.query(caseNo);
  vi.mocked(financeAccountingClient.query).mockResolvedValue(decoded);
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  const row=await screen.findByRole('row',{name:/訂金/});
  expect(row).not.toHaveTextContent('contract-source');
  expect(row).not.toHaveTextContent('event-42');
  expect(row).not.toHaveTextContent('原事件');
  expect(row).toHaveTextContent('歷史付款證據日期 2025-11-06');
  expect(row).toHaveTextContent('歷史已付證據，非銀行入帳');
  expect(screen.getByLabelText('帳務計價依據與核心參數')).toHaveTextContent('案件總額 NT$ 9,007,199,254,740,993');
  request.mockResolvedValue({success:true,message:'ok',data:{...raw,client_items:[{...raw.client_items[0],payment_evidence:'paid'}]}});
  await expect(actualClient.query(caseNo)).rejects.toThrow(/payment_evidence/);
 }finally{request.mockRestore();token.mockRestore();}
});


it.each([undefined,0,'0'])('ordinary accounting strict client accepts subsidy coverage %s without inventing a payment',async coverage=>{
 const {financeAccountingClient:actualClient}=await vi.importActual<typeof import('../../../../../../../api/finance_import/finance_accounting_client')>('../../../../../../../api/finance_import/finance_accounting_client');
 const original=facts().client_items[0];
 const raw={...facts(),historical_stages:false,received_ntd:0,transactions:[],client_items:[{...original,actual_ntd:0,remaining_ntd:original.expected_ntd,has_payment:false,
  ...(coverage===undefined?{}:{subsidy_covered_ntd:coverage})}]};
 const token=vi.spyOn(sessionClient,'getToken').mockReturnValue('synthetic-contract-token');
 const request=vi.spyOn(transport,'get').mockResolvedValue({success:true,message:'ok',data:raw});
 try{
  const decoded=await actualClient.query(caseNo);
  expect(decoded.client_items[0].subsidy_covered_ntd).toBe(coverage===undefined?undefined:typeof coverage==='string'?0n:0);
  expect(decoded.client_items[0].actual_ntd).toBe(0);
  expect(decoded.client_items[0].has_payment).toBe(false);
  vi.mocked(financeAccountingClient.query).mockResolvedValue(decoded);
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  await screen.findByRole('region',{name:'客戶收款與補助退款明細'});
  expect(screen.queryByText(/補助抵充/)).not.toBeInTheDocument();
 }finally{request.mockRestore();token.mockRestore();}
});

it.each([
 {coverage:12000,expected:52000,remaining:1000,noncash:3000},
 {coverage:'12000',expected:52000,remaining:1000,noncash:3000},
 {coverage:12000,expected:48000,remaining:0,noncash:0},
 {coverage:'12000',expected:48000,remaining:0,noncash:0},
])('strict client preserves subsidy coverage $coverage with remaining $remaining separately from cash and other noncash in both read views',async({coverage,expected,remaining,noncash})=>{
 const {financeAccountingClient:actualClient}=await vi.importActual<typeof import('../../../../../../../api/finance_import/finance_accounting_client')>('../../../../../../../api/finance_import/finance_accounting_client');
 const raw={...facts(),historical_stages:true,client_items:[{...facts().client_items[0],identity:'subsidy-covered-original',label:'原補助抵充期款',
  expected_ntd:expected,actual_ntd:36000,remaining_ntd:remaining,noncash_ntd:noncash,subsidy_covered_ntd:coverage}],transactions:[]};
 const token=vi.spyOn(sessionClient,'getToken').mockReturnValue('synthetic-contract-token');
 const request=vi.spyOn(transport,'get').mockResolvedValue({success:true,message:'ok',data:raw});
 try{
  const decoded=await actualClient.query(caseNo);
  expect(decoded.client_items[0].subsidy_covered_ntd).toBe(typeof coverage==='string'?12000n:12000);
  expect(decoded.client_items[0].actual_ntd).toBe(36000);
  expect(decoded.client_items[0].noncash_ntd).toBe(noncash);
  expect(decoded.client_items[0].remaining_ntd).toBe(remaining);
  vi.mocked(financeAccountingClient.query).mockResolvedValue(decoded);
  wrapper(<><FinanceCaseAccounting initialCase={caseNo} embedded/><ClientRegistryAccountingSummary caseNo={caseNo} revision={0}/></>);
  const drawer=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
  const drawerRow=drawer.getByRole('row',{name:/訂金/});
  expect(drawerRow).not.toHaveTextContent('subsidy-covered-original');
  expect(drawerRow).toHaveTextContent('已收 NT$ 36,000');
  expect(drawerRow).toHaveTextContent('補助抵充 NT$ 12,000');
  if(remaining===0){
   expect(drawerRow).toHaveTextContent('已結清');
   expect(drawerRow).not.toHaveTextContent('已繳齊');
   expect(drawerRow).not.toHaveTextContent('非現金結清');
  }else{
   expect(drawerRow).toHaveTextContent('待收 NT$ 1,000');
   expect(drawerRow).toHaveTextContent('非現金結清 NT$ 3,000');
  }
  const registry=within(await screen.findByRole('region',{name:'歷史客戶原款項'}));
  const registryRow=registry.getByRole('row',{name:/^原補助抵充期款/});
  expect(registryRow).toHaveTextContent(remaining===0?'已收 36,000 元，待收 0 元':'已收 36,000 元，待收 1,000 元');
  expect(registryRow).toHaveTextContent('補助抵充 12,000 元');
  if(noncash>0)expect(registryRow).toHaveTextContent('非現金結清 3,000 元');
  else expect(registryRow).not.toHaveTextContent('非現金結清');
 }finally{request.mockRestore();token.mockRestore();}
});

it('shared accounting response decoders retain exact subsidy coverage in warnings, dismissal and manual supplement',async()=>{
 const {financeAccountingClient:actualClient}=await vi.importActual<typeof import('../../../../../../../api/finance_import/finance_accounting_client')>('../../../../../../../api/finance_import/finance_accounting_client');
 const raw={...facts(),client_items:[{...facts().client_items[0],subsidy_covered_ntd:'9007199254740993'}]};
 const envelope={success:true,message:'ok',data:raw};
 const token=vi.spyOn(sessionClient,'getToken').mockReturnValue('synthetic-contract-token');
 const get=vi.spyOn(transport,'get').mockResolvedValue({...envelope,data:[raw]});
 const post=vi.spyOn(transport,'post').mockResolvedValue(envelope);
 try{
  const warnings=await actualClient.warnings();
  const dismissed=await actualClient.dismiss(caseNo,{item_identity:raw.client_items[0].identity,kind:'under_paid',
   expected_ntd:52000,actual_ntd:36000,difference_ntd:16000,source_version:'1',dismissed:false,dismissed_by:null,dismissed_at:null});
  const supplemented=await actualClient.manualSupplement(caseNo,{bank:'sinopac',direction:'client_receipt',
   target_item:raw.client_items[0].identity,amount_ntd:1000,transaction_date:'2026-11-15'},'synthetic-supplement-key');
  for(const result of [warnings[0],dismissed,supplemented])expect(result.client_items[0].subsidy_covered_ntd).toBe(9007199254740993n);
 }finally{get.mockRestore();post.mockRestore();token.mockRestore();}
});

it.each([-1,'-1',0.5,'0.5','12000x','',null,true,{}])('strict client rejects invalid subsidy coverage %j',async coverage=>{
 const {financeAccountingClient:actualClient}=await vi.importActual<typeof import('../../../../../../../api/finance_import/finance_accounting_client')>('../../../../../../../api/finance_import/finance_accounting_client');
 const raw={...facts(),client_items:[{...facts().client_items[0],subsidy_covered_ntd:coverage}]};
 const token=vi.spyOn(sessionClient,'getToken').mockReturnValue('synthetic-contract-token');
 const request=vi.spyOn(transport,'get').mockResolvedValue({success:true,message:'ok',data:raw});
 try{await expect(actualClient.query(caseNo)).rejects.toThrow(/subsidy_covered_ntd/);}
 finally{request.mockRestore();token.mockRestore();}
});

it('strict client still rejects unrelated unknown client item fields beside valid subsidy coverage',async()=>{
 const {financeAccountingClient:actualClient}=await vi.importActual<typeof import('../../../../../../../api/finance_import/finance_accounting_client')>('../../../../../../../api/finance_import/finance_accounting_client');
 const raw={...facts(),client_items:[{...facts().client_items[0],subsidy_covered_ntd:0,unrecognized_coverage_ntd:1}]};
 const token=vi.spyOn(sessionClient,'getToken').mockReturnValue('synthetic-contract-token');
 const request=vi.spyOn(transport,'get').mockResolvedValue({success:true,message:'ok',data:raw});
 try{await expect(actualClient.query(caseNo)).rejects.toThrow(/unrecognized_coverage_ntd/);}
 finally{request.mockRestore();token.mockRestore();}
});

const historicalContractPath=process.env.HISTORICAL_ACCOUNTING_CONTRACT_PATH;
it('兩入口保留待核對銀行與過期付款來源，不能視為沒有收付',async()=>{
 const data:CaseAccounting={...facts(),historical_stages:true,full_subsidy:false,full_subsidy_eligibility:true,
  scheme:'unknown',client_items:[],customer_amount_ntd:null,
  accounting_pending_reasons:['historical_client_bank_reconciliation_required','historical_client_payment_evidence_stale'],
  pending_bank_row_identities:['bank-row:original-1'],stale_payment_evidence_identities:['original:stale-payment']};
 vi.mocked(financeAccountingClient.query).mockResolvedValue(data);
 wrapper(<><FinanceCaseAccounting initialCase={caseNo} embedded/><ClientRegistryAccountingSummary caseNo={caseNo} revision={0}/></>);
 await waitFor(()=>expect(screen.getAllByRole('region',{name:'本案銀行收付款待核對'})).toHaveLength(2));
 // 案件抽屜只顯示待核對筆數摘要，不再列出原始識別；客戶名冊摘要仍保留原始識別供核對。
 const bankSections=screen.getAllByRole('region',{name:'本案銀行收付款待核對'});
 expect(bankSections[0]).toHaveTextContent('共 1 筆待核對');
 expect(bankSections[0]).not.toHaveTextContent('bank-row:original-1');
 expect(bankSections[1]).toHaveTextContent('bank-row:original-1');
 const staleSections=screen.getAllByRole('region',{name:'歷史付款證據待核對'});
 expect(staleSections).toHaveLength(2);
 expect(staleSections[0]).toHaveTextContent('共 1 筆待核對');
 expect(staleSections[0]).not.toHaveTextContent('original:stale-payment');
 expect(staleSections[1]).toHaveTextContent('original:stale-payment');
 expect(screen.queryByText('全額補助／免自備，客戶應付 NT$ 0')).not.toBeInTheDocument();
 expect(screen.queryByText('全額補助／免自備，客戶應付 0 元')).not.toBeInTheDocument();
});
it.skipIf(!historicalContractPath)('隔離 MySQL 帳務 API 原回應經 strict client 呈現歷史免自備、上限與舊帳衝突',async()=>{
 if(!historicalContractPath)throw new Error('缺少 HISTORICAL_ACCOUNTING_CONTRACT_PATH');
 const contracts=z.strictObject({main_case:z.unknown(),exact_cap:z.unknown(),conflict:z.unknown(),
  date_ambiguous:z.unknown(),date_unique:z.unknown()}).parse(
  JSON.parse(readFileSync(historicalContractPath,'utf8')),
 );
 const actual=await vi.importActual<typeof import('../../../../../../../api/finance_import/finance_accounting_client')>(
  '../../../../../../../api/finance_import/finance_accounting_client',
 );
 const token=vi.spyOn(sessionClient,'getToken').mockReturnValue('synthetic-contract-session');
 const get=vi.spyOn(transport,'get');
 try{
  for(const [scenario,payload] of Object.entries(contracts)){
   const source=z.object({data:z.object({case_no:z.string()})}).parse(payload);
   const currentCase=source.data.case_no;
   get.mockResolvedValueOnce(payload);
   const decoded=await actual.financeAccountingClient.query(currentCase);
   vi.mocked(financeAccountingClient.query).mockResolvedValue(decoded);
   vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({case_no:currentCase,order_status:'歷史訂單－服務完成'} as never);
   const rendered=wrapper(<><FinanceCaseAccounting initialCase={currentCase} embedded/><ClientRegistryAccountingSummary caseNo={currentCase} revision={0}/></>);
   const incoming=decoded.client_items.filter(item=>item.direction==='receivable');
   const registry=within(await screen.findByRole('region',{name:'補助及退款方案摘要（唯讀）'}));
   const customerAmount=await registry.findByText('客戶應付',{exact:true});
   const tableRegion=screen.queryByRole('region',{name:'客戶收款與補助退款明細'});
   if(incoming.length===0){
    expect(tableRegion).not.toBeInTheDocument();
    expect(screen.getByText(/尚無期款資料/)).toBeVisible();
   }else{
    if(!tableRegion)throw new Error('缺少各期繳款明細');
    expect(within(tableRegion).getAllByRole('row')).toHaveLength(incoming.length+1);
   }
   const table=tableRegion?within(tableRegion):registry;
   expect(customerAmount.parentElement).toHaveTextContent(decoded.customer_amount_ntd==null?'待確認':`${decoded.customer_amount_ntd.toLocaleString('zh-TW')} 元`);
   const originalRows=within(registry.getByRole('region',{name:'歷史客戶原款項'})).queryAllByRole('row').slice(1);
   expect(originalRows).toHaveLength(incoming.length);
   incoming.forEach((item,index)=>{
    const original=originalRows[index];
    const [label,dueDate,,balance]=within(original).getAllByRole('cell');
    expect(within(label).getByText(item.label,{exact:true})).toBeVisible();
    expect(original).not.toHaveTextContent(item.identity);
    expect(dueDate).toHaveTextContent(item.due_date??'日期待確認');
    if(item.remaining_ntd!=null) {
     const exemptZero=item.payment_stage!=null&&!decoded.scheme_conflict
      &&(decoded.full_subsidy===true||decoded.zero_stages?.includes(item.payment_stage)===true)
      &&item.expected_ntd===0&&item.remaining_ntd===0&&item.actual_ntd===0;
     expect(balance).toHaveTextContent(exemptZero
      ? '免繳' : `待收 ${item.remaining_ntd.toLocaleString('zh-TW')} 元`);
    }
   });
   if(scenario.startsWith('date_')){
    const formal=decoded.staff_items[0];
    if(!formal)throw new Error('缺少歷史正式應付契約');
    expect(formal.expected_ntd).toBe(28000);
    expect(formal.due_date).toBe('2026-11-05');
    const drawer=within(screen.getByRole('region',{name:'月嫂薪資與核銷明細'}));
    expect(formal.staff_union_no).toBeNull();
    const owner=drawer.getByText(`未設定 ${formal.party}`,{exact:true});
    expect(owner).toHaveAttribute('scope','rowgroup');
    const original=owner.closest('tbody');
    if(!original)throw new Error('缺少歷史月嫂分期');
    const selfPayRow=within(original).getByText('自備款',{exact:true}).closest('tr');
    const subsidyRow=within(original).getByText('補助款',{exact:true}).closest('tr');
    expect(selfPayRow).toHaveTextContent('永豐');
    expect(selfPayRow).toHaveTextContent('2026-11-03');
    expect(selfPayRow).toHaveTextContent('待付 NT$ 14,000');
    expect(subsidyRow).toHaveTextContent('台新');
    expect(subsidyRow).toHaveTextContent('待付 NT$ 14,000');
    expect(subsidyRow).not.toHaveTextContent('2026-11-03');
    expect(registry.getByText(`已建立應付 · ${formal.party}／${formal.label}：28,000 元，應付日 2026-11-05 · 已核銷 0 元／剩餘 28,000 元`)).toBeVisible();
    await waitFor(()=>expect(screen.getAllByRole('region',{name:'歷史月嫂應付依據'})).toHaveLength(2));
    for(const region of screen.getAllByRole('region',{name:'歷史月嫂應付依據'})){
     const source=within(region);
     expect(source.queryByText(/自備款預計付款日/)).not.toBeInTheDocument();
     if(scenario==='date_ambiguous'){
      expect(screen.getAllByText('歷史月嫂指派來源不唯一，請核對歸屬。')).toHaveLength(1);
      expect(source.queryByText(/補助款預計付款日/)).not.toBeInTheDocument();
     }else expect(source.getByText('補助款預計付款日 2026-12-15')).toBeVisible();
    }
   }else if(scenario==='conflict'){
    expect(decoded.scheme_conflict).toBe(true);
    expect(screen.queryByText('全額補助／免自備，客戶應付 NT$ 0')).not.toBeInTheDocument();
    for(const item of incoming){
     // 抽屜不再顯示原始識別字串，改以列上的 data-payment-identity 定位同一期款。
     const row=tableRegion?.querySelector(`tr[data-payment-identity="${item.identity}"]`);
     if(!row)throw new Error(`缺少期款列 ${item.identity}`);
     expect(row).toBeVisible();
     expect(row).not.toHaveTextContent(item.identity);
     if(item.due_date)expect(row).toHaveTextContent(item.due_date);
    }
   }else{
    expect(decoded.full_subsidy).toBe(true);
    expect(await screen.findByText('全額補助／免自備，客戶應付 NT$ 0')).toBeVisible();
    expect(table.queryByText('不需繳納')).not.toBeInTheDocument();
   }
   expect(retiredSendCase).not.toHaveBeenCalled();
   expect(differenceResolutionClient.syncHistoricalBaseline).not.toHaveBeenCalled();
   rendered.unmount();
  }
 }finally{get.mockRestore();token.mockRestore();}
});

it('歷史案件顯示總額與期款合計不一致的待核對提示並可直接開啟差額調整',async()=>{
 const data:CaseAccounting={...facts(),historical_stages:true,case_total_ntd:14400,
  accounting_pending_reasons:['historical_client_obligations_total_mismatch'],
  client_items:[
   {...facts().client_items[0],identity:'client-obligation:115000032:deposit',payment_stage:'deposit',expected_ntd:6000,actual_ntd:0,remaining_ntd:6000},
   {...facts().client_items[1],identity:'client-obligation:115000032:first',payment_stage:'first',expected_ntd:12000,actual_ntd:0,remaining_ntd:12000},
  ]};
 vi.mocked(financeAccountingClient.query).mockResolvedValue(data);
 vi.mocked(differenceResolutionClient.client).mockResolvedValueOnce({
  case_no:caseNo,version:3,items:[
   {identity:'client-obligation:115000032:first',kind:'first',direction:'receivable_from_client',label:'第一期',mode:'automatic',
    expected_ntd:12000,actual_ntd:0,remaining_ntd:12000,effective_ntd:12000,computed_ntd:8400,noncash_ntd:0,
    status:'待處理',options:['adopt_calculation','manual_amount']},
  ],events:[],
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 expect(await screen.findByText('案件總額與目前客戶應繳期款合計不一致，核銷前請先透過差額調整採用最新計算或核對期款金額。')).toBeVisible();
 fireEvent.click(screen.getByRole('button',{name:'差額調整'}));
 await waitFor(()=>expect(differenceResolutionClient.client).toHaveBeenCalledWith(caseNo,expect.any(AbortSignal)));
 expect(await screen.findByRole('option',{name:/^第一期/})).toBeInTheDocument();
});

const subsidyCoverageContractPath=process.env.SUBSIDY_COVERAGE_CONTRACT_PATH;
it.skipIf(!subsidyCoverageContractPath).each([false,true])('隔離 MySQL 方案一正式 API 呈現抵充與結清，跨期=%s',async(multiStage)=>{
 if(!subsidyCoverageContractPath)throw new Error('缺少 SUBSIDY_COVERAGE_CONTRACT_PATH');
 const path=multiStage?subsidyCoverageContractPath.replace(/\.json$/,'-multi.json'):subsidyCoverageContractPath;
 const payload:unknown=JSON.parse(readFileSync(path,'utf8'));
 const {data:{case_no:currentCase}}=z.object({data:z.object({case_no:z.string()})}).parse(payload);
 const {financeAccountingClient:actualClient}=await vi.importActual<typeof import('../../../../../../../api/finance_import/finance_accounting_client')>('../../../../../../../api/finance_import/finance_accounting_client');
 const token=vi.spyOn(sessionClient,'getToken').mockReturnValue('synthetic-contract-token');
 const request=vi.spyOn(transport,'get').mockResolvedValueOnce(payload);
 try{
  const decoded=await actualClient.query(currentCase);
  const covered=decoded.client_items.filter(item=>Number(item.subsidy_covered_ntd??0)>0);
  expect(covered.map(item=>item.subsidy_covered_ntd)).toEqual(multiStage?[6000,6000]:[12000]);
  expect(covered.every(item=>item.remaining_ntd===0&&item.settled)).toBe(true);
  expect(decoded.client_items.reduce((sum,item)=>sum+Number(item.actual_ntd),0)).toBe(36000);
  vi.mocked(financeAccountingClient.query).mockResolvedValue(decoded);
  wrapper(<FinanceCaseAccounting initialCase={currentCase} embedded/>);
  const drawer=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
  const rows=drawer.getAllByRole('row',{name:/補助抵充/});
  expect(rows).toHaveLength(multiStage?2:1);
  for(const row of rows){
   expect(row).toHaveTextContent(multiStage?'補助抵充 NT$ 6,000':'補助抵充 NT$ 12,000');
   expect(row).toHaveTextContent('已結清');
   expect(row).not.toHaveTextContent('已繳齊');
  }
  if(!multiStage)expect(rows[0]).toHaveTextContent('已收 NT$ 36,000');
  expect(screen.queryByText('本案已有多筆補助出款，原紀錄無法確認各筆抵充哪些款項。')).not.toBeInTheDocument();
 }finally{request.mockRestore();token.mockRestore();}
});

it.skipIf(!subsidyCoverageContractPath)('隔離 MySQL 期別歧義由正式 API 顯示待核對，不把補助當現金',async()=>{
 if(!subsidyCoverageContractPath)throw new Error('缺少 SUBSIDY_COVERAGE_CONTRACT_PATH');
 const payload:unknown=JSON.parse(readFileSync(subsidyCoverageContractPath.replace(/\.json$/,'-ambiguous.json'),'utf8'));
 const {data:{case_no:currentCase}}=z.object({data:z.object({case_no:z.string()})}).parse(payload);
 const {financeAccountingClient:actualClient}=await vi.importActual<typeof import('../../../../../../../api/finance_import/finance_accounting_client')>('../../../../../../../api/finance_import/finance_accounting_client');
 const token=vi.spyOn(sessionClient,'getToken').mockReturnValue('synthetic-contract-token');
 const request=vi.spyOn(transport,'get').mockResolvedValueOnce(payload);
 try{
  const decoded=await actualClient.query(currentCase);
  expect(decoded.accounting_pending_reasons).toContain('subsidy_coverage_stage_ambiguous');
  vi.mocked(financeAccountingClient.query).mockResolvedValue(decoded);
  wrapper(<FinanceCaseAccounting initialCase={currentCase} embedded/>);
  expect(await screen.findByText('本案已有多筆補助出款，原紀錄無法確認各筆抵充哪些款項。')).toBeVisible();
  const drawer=within(screen.getByRole('region',{name:'客戶收款與補助退款明細'}));
  // 正式抵充還沒分配，但方案一不能把補助算成客戶欠款。
  const incoming=decoded.client_items.filter(item=>item.direction==='receivable');
  expect(decoded.client_net_payable_ntd).toBe(36000);
  expect(incoming.reduce((total,item)=>total+Number(item.actual_ntd),0)).toBe(36000);
  const formalOpen=incoming.filter(item=>Number(item.remaining_ntd)>0);
  expect(formalOpen.map(item=>[item.payment_stage,item.remaining_ntd,item.subsidy_covered_ntd]))
   .toEqual([['first',6000,0],['second',6000,0]]);
  for(const [stage,cash] of [['第一期','4,000'],['第二期','27,000']] as const){
   const row=drawer.getByRole('row',{name:new RegExp(`^${stage}`)});
   expect(row).toHaveTextContent(`已收 NT$ ${cash}`);
   expect(row).toHaveTextContent('自備款已繳齊');
  }
  expect(drawer.queryByText(/待收 NT\$|補助抵充 NT\$/)).not.toBeInTheDocument();
 }finally{request.mockRestore();token.mockRestore();}
});


it.each([false, true])('retains all caregivers in the related-caregiver header with partial payroll %s', async (hasPayroll) => {
  const base = facts();
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
    ...base,
    staff_items: hasPayroll ? [{...base.staff_items[0], party: '甲月嫂', staff_id: 71, staff_union_no: 'E071'}] : [],
  });
  vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({
    case_no: caseNo, staff_name: '甲月嫂、乙月嫂', staff_display_label: 'E071 甲月嫂、E072 乙月嫂', order_status: hasPayroll ? '訂單成立' : '洽談中',
  } as never);
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
  const names = await screen.findByText('E071 甲月嫂、E072 乙月嫂');
  expect(names).toHaveProperty('tagName', 'DD');
  expect(names.previousElementSibling).toHaveTextContent('相關月嫂');
});

it.each([false,true])('方案一以六欄拆列個別月嫂分期（多月嫂 %s），原出款金額及內扣不重複', async multiple => {
 const base=facts();
 const primary={...base.staff_items[0],service_days:20,party:'101 甲月嫂',funding_portions:[
  {funding_kind:'client' as const,amount_ntd:18000,due_date:'2000-01-15',settled_ntd:0,remaining_ntd:18000},
  {funding_kind:'subsidy' as const,amount_ntd:12000,due_date:'2000-02-15',settled_ntd:12000,remaining_ntd:0},
 ]};
 const other={...base.staff_items[0],identity:'staff-2',party:'102 乙月嫂',service_days:7,funding_portions:[
  {funding_kind:'client' as const,amount_ntd:30000,due_date:'2000-01-15',settled_ntd:0,remaining_ntd:30000},
  {funding_kind:'subsidy' as const,amount_ntd:0,due_date:null,settled_ntd:0,remaining_ntd:0},
 ]};
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base, scheme:'split', staff_items:multiple?[primary,other]:[primary],
  client_net_payable_ntd:24000,subsidy_ntd:12000,case_total_ntd:36000,
  subsidy_plan:{...plan,version:1,events:[{version:1,scheme:'split',actor:'synthetic',created_at:'2026-10-01T00:00:00Z'}]},
  transactions:[{identity:'staff-pay-confirmed',item_identity:primary.identity,kind:'payout',amount_ntd:12000,
   bank:'legacy',bank_amount_ntd:11985,transfer_fee_ntd:15,occurred_on:'2026-10-15',funding_kind:'subsidy',
   combined_payout:multiple,payout_event_identity:'event-1'},
   ...(multiple?[{identity:'staff-pay-other',item_identity:other.identity,kind:'payout',amount_ntd:18000,
   bank:'legacy',bank_amount_ntd:11985,transfer_fee_ntd:15,occurred_on:'2026-10-15',
   funding_kind:'client' as const,combined_payout:true,payout_event_identity:'event-1'}]:[])],
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const region=await screen.findByRole('region',{name:'月嫂薪資與核銷明細'});
 const table=within(region);
 expect(table.getAllByRole('columnheader')).toHaveLength(6);
 expect(table.getByText('101 甲月嫂')).toBeVisible();
 expect(table.getByText('服務 20 天')).toBeVisible();
 expect(table.getAllByText('自備款')).toHaveLength(multiple ? 2 : 1);
 expect(table.getAllByText('補助款')).toHaveLength(1);
 expect(table.getByText('已核銷 NT$ 12,000')).toBeVisible();
 expect(table.getAllByText('內扣手續費 NT$ 15')).toHaveLength(1);
 expect(table.getAllByText(/銀行實付 NT\$ 11,985/)).toHaveLength(1);
 expect(within(table.getByText('補助款',{exact:true}).closest('tr')!).getByText('內扣手續費 NT$ 15')).toBeVisible();
 expect(region).toHaveTextContent('歷史匯入');
 expect(region).not.toHaveTextContent('legacy');
 if(multiple){
  const owner=table.getByText('服務最多・承接本案補助').closest('tbody');
  expect(owner).toHaveTextContent('101 甲月嫂');
  const selfPay=table.getByText('102 乙月嫂').closest('tbody');
  expect(selfPay).toHaveTextContent('服務 7 天');
  expect(selfPay).not.toHaveTextContent('台新');
 }else expect(table.queryByText('服務最多・承接本案補助')).not.toBeInTheDocument();
 const equation=screen.getByLabelText('客戶應付與補助對帳');
 expect(within(equation).getByText('NT$ 24,000')).toBeVisible();
 expect(within(equation).getByText('NT$ 12,000')).toBeVisible();
 expect(within(equation).getByText('NT$ 36,000')).toBeVisible();
});

it('01 以查詢權威的應繳、待收顯示客戶自備款，不把原始毛額當成客戶逾期', async () => {
 const base=facts();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,scheme:'split',case_total_ntd:36000,client_net_payable_ntd:24000,subsidy_ntd:12000,
  subsidy_plan:{...plan,version:1,events:[{version:1,scheme:'split',actor:'synthetic',created_at:'2026-10-01T00:00:00Z'}]},
  client_items:[{...base.client_items[0],payment_stage:'first',due_date:'2000-01-15',expected_ntd:36000,actual_ntd:24000,
   remaining_ntd:12000,collection_expected_ntd:24000,collection_remaining_ntd:0}],
 });
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const region=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
 const row=region.getByRole('row',{name:/第一期/});
 expect(row).toHaveTextContent('自備款已繳齊');
 expect(row).not.toHaveTextContent(/逾期|待收 NT\$ 12,000/);
});

it('現行方案二保留原退款，從案件提示預檢後才更新未出款金額',async()=>{
 const original={...plan,version:1,events:[{version:1,scheme:'advance' as const,actor:'甲',created_at:'2026-12-03T00:00:00Z'}]};
 const fingerprint='e'.repeat(64);
 const refund={identity:'subsidy-return',direction:'payable' as const,label:'補助款退還客戶',party:'合成客戶',
  expected_ntd:12000,actual_ntd:0,remaining_ntd:12000,settled:false,has_payment:false,version:'7',
  due_date:'2027-02-15',obligation_type:'subsidy_return'};
 vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({case_no:caseNo,order_status:'訂單完成'} as never);
 const data=facts();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...data,accounting_action_hints:actionHints({unpaid_subsidy_refund_ntd:12000,subsidy_reconfirmation_required:true}),scheme:'advance',subsidy_ntd:9600,
  subsidy_plan:original, client_items:[...data.client_items,refund]});
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({case_no:caseNo,scheme:'advance',plan_version:1,
  subsidy_ntd:9600,total_ntd:19200,confirmation_only:false,blocker:null,preview_fingerprint:fingerprint,original_unpaid_refund_ntd:12000,
  payables:[{identity:refund.identity,recipient:'client',amount_ntd:9600,due_date:refund.due_date}]});
 vi.mocked(financeAccountingClient.saveSubsidyPlan).mockResolvedValue({case_no:caseNo,applied_version:2,plan:{...original,version:2}});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 expect(await screen.findByText(/未出款補助退款 NT\$ 12,000 與最新補助 NT\$ 9,600 不同/)).toHaveClass('ui-feedback-banner--warning');
 expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
 fireEvent.click(screen.getByRole('button',{name:'修改補助方案'}));
 const apply=await screen.findByRole('button',{name:'確認更新未出款補助退款'});
 expect(screen.getByText(/本次只更新原未出款補助退款，原金額 12,000/)).toBeVisible();
 expect(apply).toBeEnabled();
 fireEvent.click(apply);
 await waitFor(()=>expect(financeAccountingClient.saveSubsidyPlan).toHaveBeenCalledWith(caseNo,{
  scheme:'advance',expected_version:1,preview_fingerprint:fingerprint,
 },expect.any(String)));
});

it('有待付補助退款時，方案三指引原差額入口且不能保存',async()=>{
 const original={...plan,version:1,events:[{version:1,scheme:'advance' as const,actor:'甲',created_at:'2026-12-03T00:00:00Z'}]};
 vi.mocked(financeAccountingClient.previewSubsidyPlan).mockResolvedValue({case_no:caseNo,scheme:'direct',plan_version:1,
  subsidy_ntd:9600,total_ntd:19200,confirmation_only:true,payables:[],blocker:'direct_arrangement_pending_subsidy_return',
  preview_fingerprint:'e'.repeat(64)});
 wrapper(<FinanceSubsidyPlanForm caseNo={caseNo} source={original} onSaved={vi.fn()} onBack={vi.fn()}/>);
 fireEvent.click(screen.getByRole('radio',{name:/政府直接發放補助/}));
 expect(await screen.findByRole('alert')).toHaveTextContent(/差額處理與人工金額更正.*確認不用再補付／退款/);
 expect(screen.getByRole('button',{name:'儲存方案'})).toBeDisabled();
 expect(financeAccountingClient.saveSubsidyPlan).not.toHaveBeenCalled();
});

it('依後端原因顯示案件尚有客戶退款待出款', async () => {
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
    ...facts(), ongoing_completed: false, ongoing_blocking_reasons: ['client_refund_pending'],
  });
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
  expect(await screen.findByText('仍有客戶退款待出款。')).toBeVisible();
});


it('月嫂區同時呈現後端逐人未付與多付的結清原因', async () => {
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
    ...facts(), ongoing_completed: false,
    ongoing_blocking_reasons: ['client_refund_pending', 'staff_payroll_pending', 'staff_payroll_overpayment'],
  });
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
  const payroll = within(await screen.findByLabelText('月嫂薪資'));
  expect(await payroll.findByText('仍有月嫂應付尚未結清。')).toBeVisible();
  expect(payroll.getByText('月嫂已出款金額有差額，請核對原出款。')).toBeVisible();
  expect(screen.getByText('本案尚未結清')).toHaveClass('ui-feedback-banner--warning');
  expect(screen.queryByText('整案已結清')).not.toBeInTheDocument();
  expect(payroll.queryByText('仍有客戶退款待出款。')).not.toBeInTheDocument();
  expect(screen.getByText('仍有客戶退款待出款。')).toBeVisible();
});

it('整案已結清標籤只依後端正式結清結果', async () => {
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
    ...facts(), ongoing_completed: true, ongoing_blocking_reasons: [],
  });
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
  expect(await screen.findByText('整案已結清')).toHaveClass('ui-feedback-banner--success');
  expect(screen.queryByText('本案尚未結清')).not.toBeInTheDocument();
});


it('帳務參數顯示已證明的客戶應繳淨額，不覆蓋原期款', async () => {
  vi.mocked(financeAccountingClient.query).mockResolvedValue({
    ...facts(),
    customer_amount_ntd: 36000,
    net_customer_amount_ntd: 19200,
  });
  wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
  const card = await screen.findByLabelText('帳務計價依據與核心參數');
  await waitFor(() => expect(card).toHaveTextContent(/客戶應繳\s*NT\$\s*19,200/));
  expect(card).not.toHaveTextContent(/客戶應繳\s*NT\$\s*36,000/);
});

describe('未收到期日調整（提前開工合成案例）', () => {
  const route = `/api/v1/client-payments/${caseNo}/due-date-adjustments`;
  const oldDue = '2027-01-18', start = '2027-01-11';
  let due: string | null;
  let accountVersion: number;
  let eligible: boolean;
  let original: CaseAccounting;
  const response = <T,>(data: T) => ({ success: true, message: 'ok', data });
  const ownerFacts = () => response({
    case_no: caseNo, account_version: accountVersion, service_start_date: start,
    candidates: eligible ? [{ obligation_identity: 'first', obligation_type: 'first', due_date: due }] : [],
  });
  const installAccounting = () => {
    vi.mocked(financeAccountingClient.query).mockResolvedValue({
      ...original, client_items: original.client_items.map(item => item.identity === 'first'
        ? { ...item, due_date: due } : item),
    });
  };
  const applied = (date: string) => {
    due = date;
    accountVersion = 9;
    installAccounting();
    return response({
      case_no: caseNo, obligation_identity: 'first', old_due_date: oldDue,
      new_due_date: date, resulting_account_version: 9, changed: true, cancelled_reminders: 1,
    });
  };
  beforeEach(() => {
    due = oldDue;
    accountVersion = 8;
    eligible = true;
    original = {
      ...facts(), historical_stages: false, received_ntd: 6000,
      client_items: facts().client_items.map(item => item.identity === 'first'
        ? { ...item, due_date: oldDue, actual_ntd: 0, has_payment: false, remaining_ntd: item.expected_ntd } : item),
      transactions: facts().transactions.map(item => ({ ...item,
        item_identity: 'deposit', amount_ntd: 6000 })),
    };
    installAccounting();
    vi.mocked(ordersQueryClient.getOrderDetail).mockResolvedValue({
      case_no: caseNo, start_date: oldDue, actual_start_date: start, actual_end_date: null,
    } as never);
    vi.spyOn(sessionClient, 'getCurrentUser').mockReturnValue(AdminPublicSchema.parse({
      id: 1, username: 'synthetic', display_name: '合成管理員', role: 'system_admin',
      capabilities: ['system.administration'],
    }));
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('synthetic-token');
    vi.spyOn(transport, 'get').mockImplementation(async path => {
      if (path === route) return ownerFacts() as never;
      return {} as never;
    });
    vi.spyOn(transport, 'post').mockImplementation(async (path, body) => {
      if (path === route) return applied((body as { new_due_date: string }).new_due_date) as never;
      return {} as never;
    });
    vi.spyOn(HTMLDialogElement.prototype, 'showModal').mockImplementation(function(this: HTMLDialogElement) { this.open = true; });
    vi.spyOn(HTMLDialogElement.prototype, 'close').mockImplementation(function(this: HTMLDialogElement) { this.open = false; });
  });
  afterEach(() => vi.restoreAllMocks());

  async function openEditor() {
    fireEvent.click(await screen.findByRole('button', { name: '調整到期日' }));
    return await screen.findByRole('dialog', { name: '調整第一期款到期日' });
  }
  function submit(dialog: HTMLElement, date = start) {
    fireEvent.change(within(dialog).getByLabelText('新到期日'), { target: { value: date } });
    fireEvent.change(within(dialog).getByLabelText('調整原因'), { target: { value: '實際提早開工，對齊未收第一期款' } });
    fireEvent.click(within(dialog).getByRole('button', { name: '儲存到期日' }));
  }
  const mutationCalls = () => vi.mocked(transport.post).mock.calls.filter(([path]) => path === route);
  it('只在第一期列提示差異；預填實際開工日、原因必填、保存後實讀且原金額不變', async () => {
    const onChanged = vi.fn();
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded onChanged={onChanged} />);
    const dialog = await openEditor();
    expect(within(dialog).getByLabelText('新到期日')).toHaveValue(start);
    expect(within(dialog).getByRole('button', { name: '儲存到期日' })).toBeDisabled();
    const firstRow = document.querySelector('[data-payment-stage="first"]') as HTMLElement;
    expect(within(firstRow).getByText(`與開工日 ${start} 不同`)).toBeInTheDocument();
    expect(within(document.querySelector('[data-payment-stage="second"]') as HTMLElement).queryByRole('button', { name: '調整到期日' })).not.toBeInTheDocument();
    submit(dialog);
    await waitFor(() => expect(mutationCalls()).toHaveLength(1));
    const [, body, opts] = mutationCalls()[0];
    expect(body).toEqual({ obligation_identity: 'first', new_due_date: start,
      expected_account_version: 8, reason: '實際提早開工，對齊未收第一期款' });
    expect(opts?.headers?.['Idempotency-Key']).toEqual(expect.any(String));
    expect(opts?.headers?.['X-Correlation-ID']).toEqual(opts?.headers?.['Idempotency-Key']);
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('dialog', {name:'調整第一期款到期日'})).not.toBeInTheDocument();
    expect(screen.queryByRole('button',{name:'調整到期日'})).not.toBeInTheDocument();
    expect(firstRow).toHaveTextContent(start);
    expect(firstRow).toHaveTextContent('NT$ 15,000');
    expect(document.querySelector('[data-payment-stage="deposit"]')).toHaveTextContent('NT$ 6,000');
    expect(financeAccountingClient.query).toHaveBeenCalledWith(caseNo, undefined, 'no-store');
  });

  it('可自選新日期，逾時只用同一操作與同一內容回放', async () => {
    const custom = '2027-01-12';
    let attempts = 0;
    vi.mocked(transport.post).mockImplementation(async (path, body) => {
      if (path !== route) return {} as never;
      attempts++;
      if (attempts === 1) throw new ApiNetworkError();
      return applied((body as { new_due_date: string }).new_due_date) as never;
    });
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
    const dialog = await openEditor();
    submit(dialog, custom);
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('操作結果尚未確認');
    expect(within(dialog).getByLabelText('新到期日')).toBeDisabled();
    expect(within(dialog).getByLabelText('調整原因')).toBeDisabled();
    expect(within(dialog).getByRole('button',{name:'取消'})).toBeDisabled();
    fireEvent.click(within(dialog).getByRole('button', {name:'以原操作確認結果'}));
    await waitFor(() => expect(mutationCalls()).toHaveLength(2));
    expect(mutationCalls()[1]).toEqual(mutationCalls()[0]);
    await waitFor(() => expect(screen.queryByRole('dialog',{name:'調整第一期款到期日'})).not.toBeInTheDocument());
    expect(document.querySelector('[data-payment-stage="first"]')).toHaveTextContent(custom);
  });

  it('已取得回執但讀回失敗，僅重讀不重送', async () => {
    vi.mocked(transport.get).mockImplementation(async path => {
      if (path !== route) return {} as never;
      if (accountVersion === 9) throw new ApiNetworkError();
      return ownerFacts() as never;
    });
    const onChanged=vi.fn();
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded onChanged={onChanged}/>);
    const dialog=await openEditor();
    submit(dialog);
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('尚未核對最新帳務');
    expect(onChanged).not.toHaveBeenCalled();
    vi.mocked(transport.get).mockImplementation(async path => path === route ? ownerFacts() as never : {} as never);
    fireEvent.click(within(dialog).getByRole('button',{name:'重新讀取結果'}));
    await waitFor(()=>expect(onChanged).toHaveBeenCalledTimes(1));
    expect(mutationCalls()).toHaveLength(1);
  });

  it('版本變更的明確拒絕不重送，保留原帳', async () => {
    vi.mocked(transport.post).mockRejectedValue(new ApiHttpError(409, 'client_due_date_version_conflict', '版本已更新', false, {
      detail:{error:{category:'conflict',code:'client_due_date_version_conflict',message:'版本已更新',
        retryable:false,current_version:9,field_errors:[],domain_blockers:[],correlation_id:'synthetic'}},
    }));
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
    const dialog=await openEditor();
    submit(dialog);
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('本次調整未完成');
    expect(within(dialog).getByRole('button',{name:'取消'})).toBeEnabled();
    expect(within(dialog).getByRole('button',{name:'儲存到期日'})).toBeDisabled();
    fireEvent.click(within(dialog).getByRole('button',{name:'取消'}));
    expect(document.querySelector('[data-payment-stage="first"]')).toHaveTextContent(oldDue);
    expect(mutationCalls()).toHaveLength(1);
  });

  it('沖正淨額歸零等後端不合資格情況，沒有操作提示', async () => {
    eligible=false;
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
    await screen.findByRole('region',{name:'客戶收款與補助退款明細'});
    await waitFor(()=>expect(transport.get).toHaveBeenCalledWith(route, expect.objectContaining({ cache: 'no-store' })));
    expect(screen.queryByRole('button',{name:'調整到期日'})).not.toBeInTheDocument();
    expect(screen.queryByText(`與開工日 ${start} 不同`)).not.toBeInTheDocument();
    expect(mutationCalls()).toHaveLength(0);
  });

  it.each(['already aligned','paid first','historical','read only'] as const)('不適用情境 %s 完全不顯示', async variant=>{
    if(variant==='already aligned'){due=start;installAccounting();}
    if(variant==='paid first'){
      original={...original,client_items:original.client_items.map(item=>item.identity==='first'
        ? {...item,has_payment:true,actual_ntd:1000,remaining_ntd:14000}:item)};installAccounting();
    }
    if(variant==='historical'){original={...original,historical_stages:true};installAccounting();}
    if(variant==='read only')vi.mocked(sessionClient.getCurrentUser).mockReturnValue(AdminPublicSchema.parse({
      id:2,username:'readonly',display_name:'唯讀人員',role:'admin',capabilities:[],
    }));
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
    await screen.findByRole('region',{name:'客戶收款與補助退款明細'});
    expect(screen.queryByRole('button',{name:'調整到期日'})).not.toBeInTheDocument();
    expect(vi.mocked(transport.get).mock.calls.filter(([path])=>path===route)).toHaveLength(0);
  });
});

describe('專屬逐筆訂金沖正（權威候選與保存讀回）', () => {
  const route = `/api/v1/orders/${caseNo}/client-finance/deposit-reversal`;
  const date = '2027-01-10';
  const candidates = [
    { original_ledger_entry_id: 81, occurred_on: '2027-01-01', amount_ntd: 600 },
    { original_ledger_entry_id: 82, occurred_on: '2027-01-02', amount_ntd: 2000 },
  ];
  let present: typeof candidates, version: number, received: number;
  const ok = <T,>(data: T) => ({ success: true, message: 'ok', data });
  const ownerFacts = () => ok({
    case_no: caseNo, account_version: version, deposit_nominal_ntd: 2600,
    deposit_received_ntd: received, deposit_due_ntd: 2600 - received,
    deposit_settled: received === 2600, candidates: present,
  });
  const previewFor = (id: number) => {
    const amount = present.find(row => row.original_ledger_entry_id === id)!.amount_ntd;
    return ok({
      account_version: version, preview_fingerprint: 'a'.repeat(64),
      candidate: {
        case_no: caseNo, deposit_obligation_identity: 'deposit',
        original_ledger_entry_id: id, reversal_amount_ntd: amount,
        reversed_settlement_identity: received === 2600 ? 'b'.repeat(64) : null,
        reversal_occurred_on: date, resulting_account_version: version + 1,
        lifecycle_impact: received === 2600 ? {
          lifecycle_intent: 'deposit_reversed', block_enter_service: true,
          preserve_service_state: false, require_actual_start_reconfirmation: false,
          anomaly_code: null, fingerprint: 'c'.repeat(64),
        } : null,
        fingerprint: 'd'.repeat(64), contracted_amount_ntd: 2600,
        before_amount_due_ntd: 2600 - received,
        after_amount_due_ntd: 2600 - received + amount, after_net_received_ntd: received - amount,
      },
    });
  };
  const applyFor = (id: number) => {
    const amount = present.find(row => row.original_ledger_entry_id === id)!.amount_ntd;
    const settled = received === 2600;
    present = present.filter(row => row.original_ledger_entry_id !== id);
    received -= amount;
    version += 1;
    vi.mocked(financeAccountingClient.query).mockResolvedValue({
      ...facts(), historical_stages: false, received_ntd: received,
      client_items: facts().client_items.map(row => row.payment_stage === 'deposit'
        ? { ...row, expected_ntd: 2600, actual_ntd: received, remaining_ntd: 2600 - received } : row),
    });
    return ok({ case_no: caseNo, account_version: version, original_ledger_entry_id: id,
      reversal_amount_ntd: amount, lifecycle_intent: settled ? 'deposit_reversed' : null, anomaly_code: null });
  };
  const postCalls = (suffix: string) => vi.mocked(transport.post).mock.calls.filter(([path]) => path === route + suffix);
  beforeEach(() => {
    present = [...candidates]; version = 8; received = 2600;
    vi.mocked(financeAccountingClient.query).mockResolvedValue({
      ...facts(), historical_stages: false, received_ntd: received,
      client_items: facts().client_items.map(row => row.payment_stage === 'deposit'
        ? { ...row, expected_ntd: 2600, actual_ntd: received, remaining_ntd: 0 } : row),
    });
    vi.spyOn(sessionClient, 'getCurrentUser').mockReturnValue(AdminPublicSchema.parse({
      id: 1, username: 'synthetic', display_name: '合成管理員', role: 'system_admin',
      capabilities: ['system.administration'],
    }));
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('synthetic-token');
    vi.spyOn(transport, 'get').mockImplementation(async path => path === route + '/candidates' ? ownerFacts() as never : {} as never);
    vi.spyOn(transport, 'post').mockImplementation(async (path, body) => {
      const id = (body as { original_ledger_entry_id: number }).original_ledger_entry_id;
      if (path === route + '/preview') return previewFor(id) as never;
      if (path === route + '/apply') return applyFor(id) as never;
      return {} as never;
    });
    vi.spyOn(HTMLDialogElement.prototype, 'showModal').mockImplementation(function(this: HTMLDialogElement) { this.open = true; });
    vi.spyOn(HTMLDialogElement.prototype, 'close').mockImplementation(function(this: HTMLDialogElement) { this.open = false; });
  });
  afterEach(() => vi.restoreAllMocks());
  async function openPreview(id = 81) {
    fireEvent.click(await screen.findByRole('button', { name: '訂金逐筆沖正' }));
    const dialog = await screen.findByRole('dialog', { name: '訂金逐筆沖正' });
    fireEvent.change(within(dialog).getByLabelText('選擇原收款'), { target: { value: String(id) } });
    fireEvent.change(within(dialog).getByLabelText('沖正日期'), { target: { value: date } });
    fireEvent.click(within(dialog).getByRole('button', { name: '預覽沖正' }));
    await within(dialog).findByRole('region', { name: '沖正預覽' });
    return dialog;
  }
  function confirm(dialog: HTMLElement) {
    fireEvent.change(within(dialog).getByLabelText('沖正原因'), { target: { value: '合成驗證：原收款核銷錯誤' } });
    fireEvent.click(within(dialog).getByRole('button', { name: '確認沖正此筆' }));
  }
  it('兩筆原訂金選一筆預覽，原因必填，保留另一筆與原應收；真正讀回才成功', async () => {
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
    const dialog = await openPreview(81);
    expect(within(dialog).getByRole('button', { name: '確認沖正此筆' })).toBeDisabled();
    expect(within(dialog).getByRole('region', { name: '沖正預覽' })).toHaveTextContent('沖正後保留已收 NT$ 2,000；原應收 NT$ 2,600 不變');
    expect(postCalls('/preview')[0][1]).toEqual({ original_ledger_entry_id: 81, reversal_occurred_on: date });
    expect(postCalls('/apply')).toHaveLength(0);
    confirm(dialog);
    await screen.findByText('已沖正原收款 #81（NT$ 600），並核對最新訂金帳務。');
    expect(postCalls('/apply')).toHaveLength(1);
    expect(postCalls('/apply')[0][1]).toEqual({
      original_ledger_entry_id: 81, reversal_occurred_on: date, expected_account_version: 8,
      preview_fingerprint: 'a'.repeat(64), reason: '合成驗證：原收款核銷錯誤',
    });
    expect(financeAccountingClient.query).toHaveBeenCalledWith(caseNo, expect.any(AbortSignal), 'no-store');
    expect(present).toEqual([candidates[1]]);
    const second = await openPreview(82);
    expect(within(second).queryByRole('option', { name: /#81/ })).not.toBeInTheDocument();
    expect(within(second).getByRole('region', {name:'沖正預覽'})).not.toHaveTextContent('訂金將由結清轉為未結清');
    confirm(second);
    await screen.findByText('已沖正原收款 #82（NT$ 2,000），並核對最新訂金帳務。');
    expect(present).toEqual([]);
    expect(screen.queryByRole('button', {name:'訂金逐筆沖正'})).not.toBeInTheDocument();
  });
  it('無管理權限不查候選也無入口', async () => {
    vi.mocked(sessionClient.getCurrentUser).mockReturnValue(null);
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
    await screen.findByLabelText('客戶帳務');
    expect(transport.get).not.toHaveBeenCalledWith(route + '/candidates', expect.anything());
    expect(screen.queryByRole('button', {name:'訂金逐筆沖正'})).not.toBeInTheDocument();
  });
  it('權威候選為空，不從畫面原收款推測可沖正', async () => {
    present = [];
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
    await waitFor(() => expect(transport.get).toHaveBeenCalledWith(route + '/candidates', expect.anything()));
    expect(screen.queryByRole('button', {name:'訂金逐筆沖正'})).not.toBeInTheDocument();
  });
  it('候選回應跨案或多帶未宣告欄位，不開啟沖正入口', async () => {
    vi.mocked(transport.get).mockImplementation(async path => path === route + '/candidates'
      ? ok({...ownerFacts().data, case_no:'OTHER-SYNTHETIC', unsafe_field: true}) as never : {} as never);
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
    await screen.findByText(/暫時無法讀取可沖正訂金/);
    expect(screen.queryByRole('button', {name:'訂金逐筆沖正'})).not.toBeInTheDocument();
  });
  it('預覽回應的收款識別與選取不一致，不提供確認儲存', async () => {
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
    fireEvent.click(await screen.findByRole('button', {name:'訂金逐筆沖正'}));
    const dialog = screen.getByRole('dialog', {name:'訂金逐筆沖正'});
    fireEvent.change(within(dialog).getByLabelText('選擇原收款'), {target:{value:'81'}});
    fireEvent.change(within(dialog).getByLabelText('沖正日期'), {target:{value:date}});
    vi.mocked(transport.post).mockResolvedValueOnce(previewFor(82) as never);
    fireEvent.click(within(dialog).getByRole('button', {name:'預覽沖正'}));
    await within(dialog).findByRole('alert');
    expect(within(dialog).queryByRole('button', {name:'確認沖正此筆'})).not.toBeInTheDocument();
    expect(postCalls('/apply')).toHaveLength(0);
  });
  it('新版本已不相符，typed stale 拒絕後必須重新預覽', async () => {
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
    const dialog = await openPreview();
    version = 9;
    vi.mocked(transport.post).mockImplementationOnce(async () => {
      throw new ApiHttpError(409, 'deposit_reversal_candidate_stale', '訂金資料已變更', false, undefined, {
        code: 'deposit_reversal_candidate_stale', category: 'conflict', message:'訂金資料已變更',
        field_errors: [], domain_blockers: [], retryable: false, correlation_id: 'test', current_version: 9,
      });
    });
    confirm(dialog);
    await within(dialog).findByRole('alert');
    await waitFor(() => expect(within(dialog).getByRole('button', { name: '預覽沖正' })).toBeEnabled());
    expect(postCalls('/apply')).toHaveLength(1);
    expect(present).toEqual(candidates);
    fireEvent.click(within(dialog).getByRole('button', { name: '預覽沖正' }));
    await within(dialog).findByRole('region', {name:'沖正預覽'});
    confirm(dialog);
    await screen.findByText('已沖正原收款 #81（NT$ 600），並核對最新訂金帳務。');
    expect((postCalls('/apply')[1][1] as {expected_account_version:number}).expected_account_version).toBe(9);
  });
  it('未知執行結果沿用原 key 與原 body 重試，不允許另外沖正', async () => {
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
    const dialog = await openPreview();
    let stored: ReturnType<typeof applyFor>;
    vi.mocked(transport.post).mockImplementationOnce(async () => {
      stored = applyFor(81);
      throw new ApiNetworkError('寫入後傳輸結果未知');
    });
    confirm(dialog);
    const retry = await within(dialog).findByRole('button', { name: '以原操作確認結果' });
    expect(present).toEqual([candidates[1]]);
    vi.mocked(transport.post).mockImplementationOnce(async () => stored as never);
    expect(within(dialog).getByLabelText('選擇原收款')).toBeDisabled();
    expect(within(dialog).getByRole('button', {name:'取消'})).toBeDisabled();
    fireEvent.click(retry);
    await screen.findByText('已沖正原收款 #81（NT$ 600），並核對最新訂金帳務。');
    expect(postCalls('/apply')).toHaveLength(2);
    expect(postCalls('/apply')[1][1]).toEqual(postCalls('/apply')[0][1]);
    expect(postCalls('/apply')[1][2]?.headers).toEqual(postCalls('/apply')[0][2]?.headers);
  });
  it('已取得回執但讀回失敗，只重讀不重送', async () => {
    wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
    const dialog = await openPreview();
    vi.mocked(transport.get).mockImplementation(async path => {
      if (path === route + '/candidates') throw new ApiNetworkError('讀回失敗');
      return {} as never;
    });
    confirm(dialog);
    const retry = await within(dialog).findByRole('button', { name:'重新讀取結果' });
    expect(screen.queryByText(/已沖正原收款 #81/)).not.toBeInTheDocument();
    vi.mocked(transport.get).mockImplementation(async path => path === route + '/candidates' ? ownerFacts() as never : {} as never);
    fireEvent.click(retry);
    await screen.findByText('已沖正原收款 #81（NT$ 600），並核對最新訂金帳務。');
    expect(postCalls('/apply')).toHaveLength(1);
  });
  it('切換案件中止舊候選查詢，晚回應不顯示舊案入口', async () => {
    let resolveOld: (value: unknown)=>void = () => {};
    let oldSignal: AbortSignal | undefined;
    vi.mocked(transport.get).mockImplementation(async (path, options) => {
      if (path === route + '/candidates') {
        oldSignal = options?.signal;
        return new Promise(resolve => { resolveOld = resolve; }) as never;
      }
      if (path.endsWith('/deposit-reversal/candidates')) return ok({
        case_no: 'OTHER-SYNTHETIC', account_version: null,
        deposit_nominal_ntd:null, deposit_received_ntd:null, deposit_due_ntd:null,
        deposit_settled:null, candidates:[],
      }) as never;
      return {} as never;
    });
    const mount = wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded />);
    await waitFor(() => expect(oldSignal).toBeDefined());
    vi.mocked(financeAccountingClient.query).mockResolvedValue({...facts(),case_no:'OTHER-SYNTHETIC'});
    mount.rerender(<UnsavedChangesProvider><FinanceCaseAccounting initialCase="OTHER-SYNTHETIC" embedded /></UnsavedChangesProvider>);
    await waitFor(() => expect(oldSignal?.aborted).toBe(true));
    await act(async () => resolveOld(ownerFacts()));
    expect(screen.queryByRole('button', {name:'訂金逐筆沖正'})).not.toBeInTheDocument();
  });
});

it.each([null, 'adjustment' as never])('現行案件三期後附加非期別更正應收（%s）並保留核銷', async paymentStage => {
 const base=facts();
 const adjustment={...base.client_items[0],identity:'client-correction:synthetic',label:'更正差額',payment_stage:paymentStage,
  obligation_type:'adjustment',expected_ntd:4800,actual_ntd:800,remaining_ntd:4000,has_payment:true,due_date:'2099-01-01'};
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,historical_stages:false,
  client_items:[...base.client_items,adjustment],transactions:[...base.transactions,
   {identity:'adjustment-payment',item_identity:adjustment.identity,occurred_on:'2026-11-03',kind:'receipt',amount_ntd:800,bank:'sinopac'}]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const table=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
 const rows=table.getAllByRole('row').slice(1);
 expect(rows).toHaveLength(4);
 expect(rows[0]).toHaveTextContent('訂金');expect(rows[1]).toHaveTextContent('第一期');expect(rows[2]).toHaveTextContent('第二期');
 const row=rows[3];expect(row).toHaveAttribute('data-payment-identity',adjustment.identity);
 expect(row).not.toHaveAttribute('data-payment-stage');
 expect(row).toHaveTextContent('更正差額');expect(row).not.toHaveTextContent('期別待確認');
 expect(within(row).getByText('NT$ 4,800',{exact:true})).toBeVisible();
 expect(row).toHaveTextContent('待收 NT$ 4,000');expect(row).toHaveTextContent('2026-11-03');expect(row).toHaveTextContent('2099-01-01');
});

it('現行案件若無額外應收仍僅三期，歷史未分期仍保留原提示', async () => {
 const base=facts();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,historical_stages:false});
 const first=wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const modern=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
 expect(modern.getAllByRole('row')).toHaveLength(4);
 first.unmount();
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,historical_stages:true,client_items:[
  {...base.client_items[0],identity:'legacy:synthetic',label:'歷史應收',payment_stage:null}]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const history=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
 expect(history.getAllByRole('row')).toHaveLength(2);
 expect(history.getByRole('row',{name:/歷史應收/})).toHaveTextContent('期別待確認');
});

it('現行案件尚未核銷的 4,800 元更正差額完整顯示逾期，而應退款不混入收款列', async () => {
 const base=facts();
 const adjustment={...base.client_items[0],identity:'client-correction:unpaid',label:'更正差額',payment_stage:null,
  obligation_type:'adjustment',expected_ntd:4800,actual_ntd:0,remaining_ntd:4800,has_payment:false,due_date:'2000-01-01'};
 const refund={...adjustment,identity:'client-correction:refund',label:'一般退款',direction:'payable' as const,
  obligation_type:'refund',expected_ntd:500,remaining_ntd:500};
 vi.mocked(financeAccountingClient.query).mockResolvedValue({...base,historical_stages:false,client_items:[...base.client_items,adjustment,refund]});
 wrapper(<FinanceCaseAccounting initialCase={caseNo} embedded/>);
 const collection=within(await screen.findByRole('region',{name:'客戶收款與補助退款明細'}));
 const rows=collection.getAllByRole('row').slice(1);expect(rows).toHaveLength(4);
 const unpaid=rows[3];expect(unpaid).toHaveAttribute('data-payment-identity',adjustment.identity);
 expect(unpaid).not.toHaveAttribute('data-payment-stage');expect(unpaid).toHaveTextContent('更正差額');
 expect(unpaid).not.toHaveTextContent('期別待確認');
 expect(unpaid).toHaveTextContent('待收 NT$ 4,800');expect(unpaid).toHaveTextContent('逾期');
 expect(unpaid).toHaveTextContent('尚無已核銷入帳');
 expect(collection.queryByRole('row',{name:/一般退款/})).not.toBeInTheDocument();
 const refunds=within(await screen.findByRole('region',{name:'一般退款明細，可左右捲動'}));
 expect(refunds.getByRole('row',{name:/客戶退款.*一般退款/})).toHaveTextContent('NT$ 500');
});
