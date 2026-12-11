import { useUnsavedDraft } from '../UnsavedChanges';
/**
 * File: WeeklyMetricsEditor.tsx
 * Description: 依查詢期間涵蓋的週一至週日週次，編輯該週推廣次數與詢問人次。
 */
import React, { useState } from 'react';
import {
  weeklyReportMetricsClient,
  type WeeklyReportMetric,
} from '../../api/reports/weekly_report_metrics_client';

interface WeeklyMetricsEditorProps {
  metrics: WeeklyReportMetric[];
  canSave: boolean;
  onSaved: (saved: WeeklyReportMetric) => void;
}

type Draft = { promotion: string; inquiry: string };

function draftOf(metric: WeeklyReportMetric): Draft {
  return {
    promotion: metric.promotion_count === null ? '' : String(metric.promotion_count),
    inquiry: metric.inquiry_count === null ? '' : String(metric.inquiry_count),
  };
}

function nullableCount(value: string): number | null {
  return value.trim() === '' ? null : Number(value);
}

export const WeeklyMetricsEditor: React.FC<WeeklyMetricsEditorProps> = ({ metrics, canSave, onSaved }) => {
  const [drafts, setDrafts] = useState<Record<string, Partial<Draft>>>({});
  const [savingWeek, setSavingWeek] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const displayedDraft = (metric: WeeklyReportMetric): Draft => ({ ...draftOf(metric), ...drafts[metric.week_start_date] });
  const draftFields = (read: (metric: WeeklyReportMetric) => Draft) => Object.fromEntries(metrics.flatMap(metric => {
    const values = read(metric);
    return [[`${metric.week_start_date} 推廣次數`, values.promotion], [`${metric.week_start_date} 詢問人次`, values.inquiry]];
  }));
  const draftGuard = useUnsavedDraft('每週推廣與詢問數值', draftFields(displayedDraft), {
    baseline: draftFields(draftOf),
    busy: savingWeek !== null,
    discard: () => setDrafts({}),
  });

  const change = (metric: WeeklyReportMetric, field: keyof Draft, value: string) => {
    setMessage(null);
    const week = metric.week_start_date;
    setDrafts((current) => {
      const draft = { ...current[week] };
      if (value === draftOf(metric)[field]) delete draft[field];
      else draft[field] = value;
      return { ...current, [week]: draft };
    });
  };

  const save = async (metric: WeeklyReportMetric) => {
    if (!canSave || savingWeek !== null) return;
    const draft = displayedDraft(metric);
    setSavingWeek(metric.week_start_date);
    setMessage(null);
    try {
      const saved = await weeklyReportMetricsClient.save(metric.week_start_date, {
        promotion_count: nullableCount(draft.promotion),
        inquiry_count: nullableCount(draft.inquiry),
      });
      if (saved.week_start_date !== metric.week_start_date) throw new Error('儲存回應與所選週次不一致，請重新查詢確認。');
      setDrafts(current => {
        const remaining = { ...current };
        delete remaining[metric.week_start_date];
        return remaining;
      });
      setMessage(`${metric.week_start_date}～${metric.week_end_date} 已儲存。`);
      onSaved(saved);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '每週數值儲存失敗。');
    } finally {
      setSavingWeek(null);
    }
  };

  return <section ref={draftGuard} className="reports-metrics-editor" aria-labelledby="weekly-metrics-title">
    <div>
      <h2 id="weekly-metrics-title">每週推廣與詢問數值</h2>
      <p>每列固定為星期一至星期日；留白代表尚未登錄，0 代表本週實際為零。</p>
    </div>
    <div className="reports-metrics-grid">
      {metrics.map((metric) => {
        const draft = displayedDraft(metric);
        return <fieldset key={metric.week_start_date} disabled={savingWeek !== null}>
          <legend>{metric.week_start_date}～{metric.week_end_date}</legend>
          <label>推廣次數<input type="number" min="0" step="1" value={draft.promotion} onChange={(event) => change(metric, 'promotion', event.target.value)} /></label>
          <label>詢問人次<input type="number" min="0" step="1" value={draft.inquiry} onChange={(event) => change(metric, 'inquiry', event.target.value)} /></label>
          <button type="button" disabled={!canSave} onClick={() => void save(metric)}>{savingWeek === metric.week_start_date ? '儲存中…' : '儲存此週'}</button>
        </fieldset>;
      })}
    </div>
    {message && <p className="reports-metrics-message" role="status">{message}</p>}
  </section>;
};
