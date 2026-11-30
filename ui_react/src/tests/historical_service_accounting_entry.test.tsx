/**
 * File: historical_service_accounting_entry.test.tsx
 * Description: 驗證獨立歷史訂單實際服務天數確認入口已收斂移除。
 */
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { accountingPricingClient } from '../api/client_finance/accounting_pricing_client';
import { anomalyQueryClient } from '../api/anomalies/anomaly_query_client';
import { clientRegistryClient } from '../api/client_registry/client_registry_client';
import { AccountingParametersDrawer } from '../components/AccountingParametersDrawer';
import { NAV_ITEMS } from '../components/MasterLayout';
import { DataImportPage } from '../pages/DataImportPage';

describe('historical service accounting entry retirement', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('keeps data center and navigation free of the retired day-count workbench', () => {
    vi.spyOn(anomalyQueryClient, 'queryImportWarningTasks').mockResolvedValue([]);

    render(<DataImportPage />);
    expect(anomalyQueryClient.queryImportWarningTasks).not.toHaveBeenCalled();
    expect(screen.queryByRole('region', { name: '歷史訂單實際服務天數與帳務' })).not.toBeInTheDocument();

    expect(NAV_ITEMS.find((item) => (item.id as string) === 'historical-service-accounting')).toBeUndefined();
    expect(NAV_ITEMS.find((item) => item.id === 'payment-reminder-settings')).toMatchObject({
      label: '帳務通知設定',
      section: 'finance',
    });
  });

  it('does not render the retired historical day-count button inside AccountingParametersDrawer', async () => {
    vi.spyOn(accountingPricingClient, 'queryCase').mockResolvedValue({
      case_no: 'CASE-001',
      revision: 1,
      source: 'legacy',
      historical: true,
      terms: {
        identity_name: '一般市民',
        rule: 'citizen',
        subsidy_hours: 40,
        client: { covered: 300, excess: 300 },
        payroll: { covered: 300, excess: 300 },
      },
      impact: {
        covered_hours: 40,
        excess_hours: 80,
        case_total_amount: 36000,
        union_income_amount: 0,
        client_amount: 24000,
        staff_covered_amount: 12000,
        staff_excess_amount: 24000,
        staff_total_amount: 36000,
        subsidy_amount: 12000,
        subsidy_return_amount: 0,
      },
      accounting_pending: [],
    });
    vi.spyOn(clientRegistryClient, 'query').mockRejectedValue(new Error('skip'));

    render(<AccountingParametersDrawer caseNo="CASE-001" isOpen onClose={vi.fn()} onCommitted={vi.fn()} />);
    await screen.findByLabelText('補助身分');
    expect(screen.queryByRole('button', { name: '調整歷史訂單服務天數' })).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: '歷史訂單實際服務天數與帳務' })).not.toBeInTheDocument();
  });
});
