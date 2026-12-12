import { useUnsavedDraft } from '../UnsavedChanges';
/**
 * File: WeeklyMetricsEditor.tsx
 * Description: 依查詢期間涵蓋的週一至週日週次，編輯該週推廣次數與詢問人次。
 */
import React, { useId, useState } from 'react';
import {
  weeklyReportMetricsClient,
  type WeeklyReportMetric,
} from '../../api/reports/weekly_report_metrics_client';

interface WeeklyMetricsEditorProps {
  metrics: WeeklyReportMetric[];
  canSave: boolean;
  onSaved: (saved: WeeklyReportMetric) => void;
  visible: boolean;
  savingWeek: string | null;
  setSavingWeek: (week: string | null) => void;
}

type Draft = { promotion: string; inquiry: string };
type DraftChange = { before: string; after: string };
const draftLabels = { promotion: '推廣次數', inquiry: '詢問人次' } as const;

function draftOf(metric: WeeklyReportMetric): Draft {
  return {
    promotion: metric.promotion_count === null ? '' : String(metric.promotion_count),
    inquiry: metric.inquiry_count === null ? '' : String(metric.inquiry_count),
  };
}

function nullableCount(value: string): number | null {
  return value.trim() === '' ? null : Number(value);
}
function invalidCount(value: string): boolean {
  const count = nullableCount(value);
  return count !== null && (!Number.isSafeInteger(count) || count < 0);
}

export const WeeklyMetricsEditor: React.FC<WeeklyMetricsEditorProps> = ({ metrics, canSave, onSaved, visible, savingWeek, setSavingWeek }) => {
  const validationId = useId();
  const [invalidWeek, setInvalidWeek] = useState<string | null>(null);
  const [drafts, setDrafts] = useState<Record<string, Partial<Record<keyof Draft, DraftChange>>>>({});
  const [message, setMessage] = useState<string | null>(null);

  const displayedDraft = (metric: WeeklyReportMetric): Draft => {
    const saved = draftOf(metric);
    const draft = drafts[metric.week_start_date];
    return { promotion: draft?.promotion?.after ?? saved.promotion, inquiry: draft?.inquiry?.after ?? saved.inquiry };
  };
  const fieldChanges = Object.entries(drafts).flatMap(([week, draft]) => {
    const metric = metrics.find(row => row.week_start_date === week);
    const current = metric ? draftOf(metric) : null;
    return (Object.keys(draftLabels) as (keyof Draft)[]).flatMap(field => {
      const change = draft[field];
      return change ? [[`${week} ${draftLabels[field]}`, current?.[field] ?? change.before, change.after] as const] : [];
    });
  });
  const draftGuard = useUnsavedDraft('每週推廣與詢問數值',
    Object.fromEntries(fieldChanges.map(([label, , after]) => [label, after])), {
      baseline: Object.fromEntries(fieldChanges.map(([label, before]) => [label, before])),
      busy: savingWeek !== null,
      discard: () => setDrafts({}),
    });

  const change = (metric: WeeklyReportMetric, field: keyof Draft, value: string) => {
    setMessage(null);
    const week = metric.week_start_date;
    setDrafts((current) => {
      const draft = { ...current[week] };
      if (value === draftOf(metric)[field]) delete draft[field];
      else draft[field] = { before: draftOf(metric)[field], after: value };
      return { ...current, [week]: draft };
    });
  };

  const save = async (metric: WeeklyReportMetric) => {
    if (!canSave || savingWeek !== null) return;
    const draft = displayedDraft(metric);
    if (invalidCount(draft.promotion) || invalidCount(draft.inquiry)) {
      setMessage(null);
      setInvalidWeek(metric.week_start_date);
      return;
    }
    setInvalidWeek(null);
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

  if (!visible) return null;
  return <section ref={draftGuard} className="reports-metrics-editor" aria-labelledby="weekly-metrics-title">
    <div>
      <h2 id="weekly-metrics-title">每週推廣與詢問數值</h2>
      <p>每列固定為星期一至星期日；留白代表尚未登錄，0 代表本週實際為零。</p>
    </div>
    <div className="reports-metrics-grid">
      {metrics.map((metric) => {
        const draft = displayedDraft(metric);
        const validation = invalidWeek === metric.week_start_date;
        const promotionId = `${validationId}-promotion`;
        const inquiryId = `${validationId}-inquiry`;
        const showPromotionError = validation && invalidCount(draft.promotion);
        const showInquiryError = validation && invalidCount(draft.inquiry);
        return <fieldset key={metric.week_start_date} disabled={savingWeek !== null}>
          <legend>{metric.week_start_date}～{metric.week_end_date}</legend>
          <label>推廣次數<input type="number" min="0" step="1" value={draft.promotion} aria-invalid={showPromotionError} aria-describedby={showPromotionError ? promotionId : undefined} onChange={(event) => change(metric, 'promotion', event.target.value)} /></label>
          {showPromotionError && <p id={promotionId} role="alert">推廣次數請填 0 或正整數，也可留白。</p>}
          <label>詢問人次<input type="number" min="0" step="1" value={draft.inquiry} aria-invalid={showInquiryError} aria-describedby={showInquiryError ? inquiryId : undefined} onChange={(event) => change(metric, 'inquiry', event.target.value)} /></label>
          {showInquiryError && <p id={inquiryId} role="alert">詢問人次請填 0 或正整數，也可留白。</p>}
          <button type="button" disabled={!canSave} onClick={() => void save(metric)}>{savingWeek === metric.week_start_date ? '儲存中…' : '儲存此週'}</button>
        </fieldset>;
      })}
    </div>
    {message && <p className="reports-metrics-message" role="status">{message}</p>}
  </section>;
};
