import { useId, useState, type ReactNode } from 'react';
import './FinanceAccountingMonthPicker.css';

type MonthRange = { start_month: string; end_month: string };

type FinanceAccountingMonthPickerProps = {
  range: MonthRange;
  todayMonth: string;
  monthCounts?: Readonly<Record<string, number | undefined>>;
  onSelectMonth: (month: string) => void;
  rangePanelOpen: boolean;
  onToggleRangePanel: () => void;
  rangePanel?: ReactNode;
  categoryControl?: ReactNode;
};

const MIN_YEAR = 1;
const MAX_YEAR = 9999;
const MONTHS = Array.from({ length: 12 }, (_, index) => index + 1);

function toMonth(year: number, month: number): string {
  return `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}`;
}

function relativeMonth(month: string, offset: number): string | undefined {
  const [year, currentMonth] = month.split('-').map(Number);
  const absoluteMonth = year * 12 + currentMonth - 1 + offset;
  const targetYear = Math.floor(absoluteMonth / 12);
  if (!Number.isInteger(targetYear) || targetYear < MIN_YEAR || targetYear > MAX_YEAR) return undefined;
  return toMonth(targetYear, absoluteMonth % 12 + 1);
}

export function FinanceAccountingMonthPicker({
  range,
  todayMonth,
  monthCounts,
  onSelectMonth,
  rangePanelOpen,
  onToggleRangePanel,
  rangePanel,
  categoryControl,
}: FinanceAccountingMonthPickerProps) {
  const rangePanelId = useId();
  const anchor = range.start_month;
  const selectedYear = Number(anchor.slice(0, 4));
  const [browsing, setBrowsing] = useState({ anchor, year: selectedYear });
  const followsRange = browsing.anchor === anchor;
  if (!followsRange) setBrowsing({ anchor, year: selectedYear });
  const year = followsRange ? browsing.year : selectedYear;
  const singleMonth = range.start_month === range.end_month;
  const quickMonths = [
    { label: '上個月', month: relativeMonth(todayMonth, -1), showMonth: false },
    { label: '本月', month: todayMonth, showMonth: true },
    { label: '下個月', month: relativeMonth(todayMonth, 1), showMonth: true },
  ];

  function selectMonth(month: string) {
    setBrowsing({ anchor: month, year: Number(month.slice(0, 4)) });
    onSelectMonth(month);
  }

  return <div className="famp">
    <div className="famp-toolbar">
      <div className="famp-toolbar-group">
        <div className="famp-year" role="group" aria-label="切換年份">
          <button type="button" aria-label="上一年" disabled={year <= MIN_YEAR}
            onClick={() => setBrowsing({ anchor, year: year - 1 })}>
            <span className="famp-arrow famp-arrow-prev" aria-hidden="true" />
          </button>
          <span className="famp-year-label" aria-live="polite">{year} 年</span>
          <button type="button" aria-label="下一年" disabled={year >= MAX_YEAR}
            onClick={() => setBrowsing({ anchor, year: year + 1 })}>
            <span className="famp-arrow" aria-hidden="true" />
          </button>
        </div>
        <div className="famp-toolbar-group" role="group" aria-label="快速月份">
          {quickMonths.map(({ label, month, showMonth }) =>
            <button type="button" className="famp-shortcut" key={label} disabled={!month}
              onClick={() => { if (month) selectMonth(month); }}>
              {label}{showMonth && month ? ` (${Number(month.slice(5))}月)` : ''}
            </button>
          )}
        </div>
      </div>
      <div className="famp-toolbar-group">
        {categoryControl}
        {rangePanel && <button type="button" className="famp-range-toggle" aria-expanded={rangePanelOpen}
          aria-controls={rangePanelId} onClick={onToggleRangePanel}>
          進階：多月區間 <span aria-hidden="true">{rangePanelOpen ? '▴' : '▾'}</span>
        </button>}
      </div>
    </div>
    <div className="famp-grid" role="group" aria-label="選擇月份">
      {MONTHS.map(month => {
        const value = toMonth(year, month);
        const selected = singleMonth && value === range.start_month;
        const inRange = !singleMonth && value >= range.start_month && value <= range.end_month;
        const current = value === todayMonth;
        const count = monthCounts?.[value];
        const countText = count === undefined ? '未查詢' : count > 0 ? `${count} 筆` : '無資料';

        return <button type="button" key={month}
          className="famp-cell" data-in-range={inRange || undefined}
          aria-label={`${year} 年 ${month} 月，${countText}${inRange ? '，區間內' : ''}`}
          aria-pressed={selected} aria-current={current ? 'date' : undefined}
          onClick={() => selectMonth(value)}>
          <span className="famp-cell-month">{month}月</span>
          <span className="famp-cell-count" data-has-items={(count ?? 0) > 0 || undefined}>{countText}</span>
          {current && <span className="famp-current-dot" title="本月" aria-hidden="true" />}
        </button>;
      })}
    </div>
    {rangePanel && <div id={rangePanelId} className="famp-range-panel" hidden={!rangePanelOpen}>{rangePanel}</div>}
  </div>;
}
