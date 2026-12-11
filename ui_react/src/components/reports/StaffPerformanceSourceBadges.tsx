import type { PerformanceMetric } from '../../api/reports/staff_performance_client';
import { formatSourceBreakdown, pendingMetricCount, sourceLabels, type PerformanceSource, type PerformanceTotals } from './staffPerformanceFormatters';

export function SourceBadge({ source }: { source: PerformanceSource }) {
  return <span className={`performance-source-badge ${source}`}>{sourceLabels[source]}</span>;
}

export function MissingNoticeBadge({ count, unit = '件' }: { count: number; unit?: string }) {
  return count > 0 ? <span className="performance-missing-badge">另 {count} {unit}待補</span> : null;
}

export function SourceBreakdown({ totals, metric, barScale }: {
  totals: PerformanceTotals;
  metric: PerformanceMetric;
  barScale?: number;
}) {
  const text = formatSourceBreakdown(totals, metric);
  const scale = barScale ?? totals[metric];
  return <>
    {scale > 0 && <div className="performance-source-track" aria-hidden="true" title={text}>
      <i className="formal" style={{ width: `${totals.formal[metric] / scale * 100}%` }} />
      <i className="historical_estimate" style={{ width: `${totals.historical_estimate[metric] / scale * 100}%` }} />
    </div>}
    <small className="performance-source-breakdown">{text}</small>
    <MissingNoticeBadge count={pendingMetricCount(totals, metric)} unit={metric === 'service_hours' ? '筆' : '件'} />
  </>;
}
