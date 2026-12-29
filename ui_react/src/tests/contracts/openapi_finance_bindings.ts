import { StaffPerformanceSchema } from '../../api/reports/staff_performance_client';
import type { z } from 'zod';
import { ClientFinanceHistorySchema } from '../../api/client_finance/client_finance_history_client';
import {
  ClientDueDateAdjustmentQuerySchema, ClientDueDateAdjustmentReceiptSchema,
} from '../../api/client_finance/client_due_date_adjustment_client';
import { DepositReversalCandidatesSchema, DepositReversalPreviewSchema, DepositReversalReceiptSchema } from '../../api/client_finance/client_deposit_reversal_client';
import { AccountsPayablePreviewSchema } from '../../api/accounts_payable/accounts_payable_query_schemas';
import { MonthlyAccountingReportSchema, OpenAccountingRefreshSchema } from '../../api/finance_import/monthly_accounting_client';
import {
  CasePricingPreviewSchema, CasePricingSchema, PricingCatalogSchema, PricingReceiptSchema,
} from '../../api/client_finance/accounting_pricing_client';
import {
  ClientReceiptPreviewSchema, ClientReceiptReceiptSchema,
} from '../../api/client_finance/client_receipt_reconciliation_client';
import {
  ClientDifferenceSchema, PayrollAmountSchema, StaffRecoveryDispositionSchema,
} from '../../api/client_finance/difference_resolution_client';
import {
  ArrangementApplySchema, CaseAccountingSchema, CaseAccountingWarningsSchema, CaseArrangementSchema,
  CaseSubsidyPlanSchema, financeCaseListSchema, StatementCommandReceiptSchema,
  SubsidyPlanApplySchema, SubsidyPlanPreviewSchema,
} from '../../api/finance_import/finance_accounting_client';
import {
  FinanceBankTransactionPageSchema, FinanceExcludedBankTransactionPageSchema, FinanceImportBatchItemsSchema,
  FinanceImportHistoryPageSchema, FinanceImportManifestSchema, FinanceImportReviewPageSchema, FinanceImportRunPageSchema,
} from '../../api/finance_import/finance_import_query_schemas';
import {
  StaffPayoutJobAcceptedSchema, StaffPayoutPreviewSchema,
} from '../../api/staff_payables/staff_payout_remediation_schemas';

const pricing = '/api/v1/accounting-pricing';
const orders = '/api/v1/orders/{case_no}';
const receipts = orders + '/client-finance/receipt-reconciliation';
const imports = '/api/v1/finance-import';
const caseAccounting = imports + '/cases/{case_no}/accounting';

function response(
  method: 'get' | 'post',
  path: string,
  schemaName: string,
  schema: z.ZodType,
  status: '200' | '202' = '200',
  envelope: 'data' | 'whole' = 'data',
) {
  return { method, path, schemaName, schema, status, envelope } as const;
}

export const financeContractBindings = [
  response('get', '/api/v1/client-payments/{case_no}', 'ClientFinanceCaseView', ClientFinanceHistorySchema),
  response('get', '/api/v1/client-payments/{case_no}/due-date-adjustments', 'InstallmentDueDateQueryView', ClientDueDateAdjustmentQuerySchema),
  response('post', '/api/v1/client-payments/{case_no}/due-date-adjustments', 'InstallmentDueDateReceiptView', ClientDueDateAdjustmentReceiptSchema),
  response('get', orders + '/client-finance/deposit-reversal/candidates', 'DepositReversalCandidatesView', DepositReversalCandidatesSchema),
  response('post', orders + '/client-finance/deposit-reversal/preview', 'DepositReversalPreviewView', DepositReversalPreviewSchema),
  response('post', orders + '/client-finance/deposit-reversal/apply', 'DepositReversalReceiptView', DepositReversalReceiptSchema),
  response('get', '/api/v1/finance-reports/accounts-payable', 'AccountsPayablePreviewView', AccountsPayablePreviewSchema),
  {
    method: 'get', path: '/api/v1/operations-reports/staff-performance', status: '200',
    schemaName: 'StaffPerformanceSchema', schema: StaffPerformanceSchema, envelope: 'data',
  },
  response('get', pricing, 'PricingCatalogView', PricingCatalogSchema),
  response('post', pricing + '/policies', 'PricingReceiptView', PricingReceiptSchema),
  response('get', pricing + '/cases/{case_no}', 'CasePricingView', CasePricingSchema),
  response('post', pricing + '/cases/{case_no}/preview', 'CasePricingPreviewView', CasePricingPreviewSchema),
  response('post', pricing + '/cases/{case_no}/apply', 'PricingReceiptView', PricingReceiptSchema),
  ...(['get', 'post'] as const).flatMap(method => [
    response(method, orders + '/client-finance/differences', 'ClientDifferenceView', ClientDifferenceSchema),
    response(method, orders + '/payroll/amount-corrections', 'PayrollAmountView', PayrollAmountSchema),
    response(method, orders + '/staff-payables/recovery-dispositions', 'StaffRecoveryDispositionView', StaffRecoveryDispositionSchema),
  ]),
  ...['', '/overage', '/partial'].flatMap(action => [
    response('post', receipts + action + '/preview', 'ClientReceiptPreviewView', ClientReceiptPreviewSchema),
    response('post', receipts + action + '/apply', 'ClientReceiptReceiptView', ClientReceiptReceiptSchema),
  ]),
  response('get', imports + '/accounting/monthly', 'MonthlyAccountingReportView', MonthlyAccountingReportSchema),
  response('post', '/api/v1/finance/accounting/refresh-open', 'OpenAccountingRefreshView', OpenAccountingRefreshSchema),
  response('get', imports + '/accounting/case-list', 'FinanceCaseListPageView', financeCaseListSchema),
  response('get', caseAccounting + '/subsidy-plan', 'CaseSubsidyPlanView', CaseSubsidyPlanSchema),
  response('post', caseAccounting + '/subsidy-plan/preview', 'SubsidyPlanPreviewView', SubsidyPlanPreviewSchema),
  response('post', caseAccounting + '/subsidy-plan', 'SubsidyPlanApplyView', SubsidyPlanApplySchema),
  response('get', caseAccounting + '/arrangement', 'CaseArrangementView', CaseArrangementSchema),
  response('post', caseAccounting + '/arrangement', 'ArrangementApplyView', ArrangementApplySchema),
  response('get', caseAccounting, 'CaseAccountingView', CaseAccountingSchema),
  response('get', imports + '/accounting/warnings', 'list[CaseAccountingView]', CaseAccountingWarningsSchema),
  response('post', caseAccounting + '/dismiss', 'CaseAccountingView', CaseAccountingSchema),
  response('post', imports + '/cases/{case_no}/manual-supplement', 'CaseAccountingView', CaseAccountingSchema),
  response('post', imports + '/statements/duplicates', 'StatementCommandReceiptView', StatementCommandReceiptSchema),
  response('get', imports + '/bank-transactions', 'FinanceBankTransactionPageView', FinanceBankTransactionPageSchema),
  response('get', imports + '/bank-transactions/excluded', 'FinanceExcludedBankTransactionPageView', FinanceExcludedBankTransactionPageSchema),
  response('get', imports + '/import-history', 'FinanceImportHistoryPageView', FinanceImportHistoryPageSchema),
  response('get', imports + '/batches', 'list[FinanceImportBatchSummaryView]', FinanceImportBatchItemsSchema),
  response('get', imports + '/batches/{batch_identity}/manifest', 'FinanceImportBatchManifestView', FinanceImportManifestSchema),
  response('get', imports + '/batches/{batch_identity}/review-rows', 'FinanceImportReviewRowPageView', FinanceImportReviewPageSchema),
  response('get', imports + '/batches/{batch_identity}/reprocess-runs', 'FinanceImportReprocessRunPageView', FinanceImportRunPageSchema),
  ...['payout', 'payout-difference', 'return', 'reversal'].flatMap(action => [
    response('post', '/api/v1/staff-payables/' + action + '/preview', 'StaffPayoutPreviewView', StaffPayoutPreviewSchema),
    response('post', '/api/v1/staff-payables/' + action + '/apply', 'JobAcceptedResponse', StaffPayoutJobAcceptedSchema, '202'),
  ]),
] as const;
