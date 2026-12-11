import type { PerformanceMetric, StaffPerformanceReport } from '../../api/reports/staff_performance_client';

export type PerformanceTotals = StaffPerformanceReport['totals'];
export type PerformanceSource = StaffPerformanceReport['rows'][number]['cases'][number]['data_source'];

export const sourceLabels: Record<PerformanceSource, string> = {
  formal: '正式細算',
  historical_estimate: '歷史粗估',
};

export const metricUnits: Record<PerformanceMetric, string> = {
  case_count: '件',
  service_hours: '小時',
  total_amount_ntd: '元',
};

export const formatNumber = (value: number | null) => value === null ? '—' : value.toLocaleString('zh-TW', { maximumFractionDigits: 1 });
export const formatMoney = (value: number | null) => value === null ? '待確認' : `NT$ ${formatNumber(value)}`;
export const formatMetricValue = (value: number, metric: PerformanceMetric) => metric === 'total_amount_ntd' ? formatMoney(value) : `${formatNumber(value)} ${metricUnits[metric]}`;

export function formatSourceBreakdown(totals: PerformanceTotals, metric: PerformanceMetric) {
  return `細算 ${formatMetricValue(totals.formal[metric], metric)}｜粗估 ${formatMetricValue(totals.historical_estimate[metric], metric)}`;
}

export function pendingMetricCount(totals: PerformanceTotals, metric: PerformanceMetric) {
  if (metric === 'case_count') return totals.pending_opening_case_count;
  if (metric === 'service_hours') return totals.missing_hours_case_count;
  return totals.missing_amount_case_count;
}
