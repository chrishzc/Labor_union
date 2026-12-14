/**
 * File: AccountingParametersCard.tsx
 * Description: 案件帳務詳細頂部核心計價參數卡，展示單雙胞胎、補助身分、服務時薪與試算關聯。
 */

import React, { useEffect, useState } from 'react';
import { accountingPricingClient, casePricingReadError, type CasePricing } from '../api/client_finance/accounting_pricing_client';
import './AccountingParameters.css';

interface AccountingParametersCardProps {
  caseNo: string;
  pricing?: CasePricing | null;
  multiBirthCount?: string | null;
  serviceHours?: number | null;
  customerAmountNtd?: number | bigint | null;
  staffAmountNtd?: number | bigint | null;
  caseTotalNtd?: number | bigint | null;
  pricingError?: string;
  onRetryPricing?: () => void;
}

export const AccountingParametersCard: React.FC<AccountingParametersCardProps> = ({
  caseNo,
  pricing: propPricing,
  multiBirthCount,
  serviceHours,
  customerAmountNtd,
  staffAmountNtd,
  caseTotalNtd,
  pricingError,
  onRetryPricing,
}) => {
  const [lookup, setLookup] = useState<{ caseNo: string; pricing?: CasePricing; error?: string }>();
  const [retryVersion, setRetryVersion] = useState(0);
  const managed = propPricing !== undefined || pricingError !== undefined || onRetryPricing !== undefined;
  const currentLookup = lookup?.caseNo === caseNo ? lookup : undefined;
  const pricing = managed ? propPricing : currentLookup?.pricing;
  const error = managed ? pricingError : currentLookup?.error;

  useEffect(() => {
    if (managed || !caseNo) return;
    let active = true;
    void accountingPricingClient
      .queryCase(caseNo)
      .then((res) => {
        if (active) setLookup({ caseNo, pricing: res });
      })
      .catch((cause: unknown) => {
        if (active) setLookup({ caseNo, error: casePricingReadError(cause) });
      });
    return () => {
      active = false;
    };
  }, [caseNo, managed, retryVersion]);
  const isTwins = multiBirthCount === '雙胞胎';
  const identityName = pricing?.terms.identity_name ?? '待確認';
  const subsidyHours = pricing?.terms.subsidy_hours;
  const dailySubsidyHours = pricing?.terms.daily_subsidy_hours;
  const clientCovered = pricing?.terms.client.covered;
  const clientExcess = pricing?.terms.client.excess;
  const staffRate = pricing?.terms.payroll.excess;

  const totalHours = serviceHours ?? (pricing?.impact.covered_hours != null && pricing.impact.excess_hours != null ? pricing.impact.covered_hours + pricing.impact.excess_hours : null);
  const coveredHours = pricing?.impact.covered_hours;
  const excessHours = pricing?.impact.excess_hours;

  const displayCustomerAmount = customerAmountNtd ?? pricing?.impact.client_amount ?? null;
  const displayCaseTotal = caseTotalNtd ?? pricing?.impact.case_total_amount ?? null;
  const displayIncome = pricing?.impact.union_income_amount ?? null;
  const displayStaffAmount = staffAmountNtd ?? pricing?.impact.staff_total_amount ?? null;
  const formatAmount = (amount: number | bigint | null, isEstimate = false): string =>
    amount == null ? '未取得' : isEstimate ? `NT$ ${amount.toLocaleString('zh-TW')}（估計）` : `NT$ ${amount.toLocaleString('zh-TW')}`;

  return (
    <div className="accounting-params-card" aria-label="帳務計價依據與核心參數">
      <div className="accounting-params-header">
        <div className="accounting-params-title">
          <span className="accounting-params-eyebrow">帳務核心參數</span>
          <h3>本案計價身分、胎數與服務時薪依據</h3>
        </div>
      </div>

      {error
        ? <div role="alert">
            <p>{error} 既有應繳／應付金額仍依正式帳務來源顯示。</p>
            <button type="button" className="finance-btn-secondary" onClick={onRetryPricing ?? (() => {
              setLookup(undefined);
              setRetryVersion((value) => value + 1);
            })}>重新查詢計價資料</button>
          </div>
        : !pricing && <p role="status">計價依據待確認，既有應繳／應付金額仍依正式帳務來源顯示。</p>}

      <div className="accounting-params-grid">
        {/* 胎數類別 */}
        <div className="accounting-param-item">
          <dt>胎數類別</dt>
          <dd>
            <span className={isTwins ? 'chip-twins-multi' : 'chip-twins-single'}>
              {isTwins ? '雙胞胎 (2位)' : multiBirthCount === '單胞胎' ? '單胞胎 (1位)' : !multiBirthCount?.trim() ? '單胞胎（預設）' : '胎數待確認'}
            </span>
          </dd>
        </div>

        {/* 補助資格 */}
        <div className="accounting-param-item">
          <dt>補助身分與上限</dt>
          <dd>
            <span className="chip-subsidy">
              {identityName}
              {subsidyHours == null
                ? '（補助時數待確認）'
                : dailySubsidyHours == null
                  ? ` (${subsidyHours}h)`
                  : ` (${subsidyHours}h / 每日 ${dailySubsidyHours}h)`}
            </span>
          </dd>
        </div>

        {/* 客戶時薪 */}
        <div className="accounting-param-item">
          <dt>客戶自備 / 超額時薪</dt>
          <dd>
            <span>補助: <strong className="param-highlight">{clientCovered == null ? '待確認' : `$${clientCovered}`}</strong></span>
            <span style={{ color: '#dec0b6', margin: '0 2px' }}>/</span>
            <span>超額: <strong className="param-highlight">{clientExcess == null ? '待確認' : `$${clientExcess}`}</strong></span>
          </dd>
        </div>

        {/* 月嫂時薪 */}
        <div className="accounting-param-item">
          <dt>月嫂服務時薪</dt>
          <dd>
            <span>{staffRate == null ? '時薪待確認' : <>每小時 <strong className="param-highlight">${staffRate}</strong> 元</>}</span>
          </dd>
        </div>
      </div>

      <div className="accounting-params-footer">
        <span>
          {totalHours == null || coveredHours == null || excessHours == null ? '服務時數計價依據待確認' : <>💡 計價依據：服務總時數 {totalHours}h（補助範圍 {coveredHours}h + 超額 {excessHours}h）</>}
        </span>
        <span style={{ fontWeight: 600, color: 'var(--md-sys-color-primary)' }}>
          案件總額 {formatAmount(displayCaseTotal, caseTotalNtd == null && pricing?.impact.case_total_amount != null)} ｜ 工會收入 {formatAmount(displayIncome)} ｜ 客戶應繳 {formatAmount(displayCustomerAmount, customerAmountNtd == null && pricing?.impact.client_amount != null)} ｜ 月嫂基準應付 {formatAmount(displayStaffAmount, staffAmountNtd == null && pricing?.impact.staff_total_amount != null)}
        </span>
      </div>
    </div>
  );
};
