import type { MatchingAvailability, MatchingCandidateOption } from '../api/scheduling/matching_candidate_workflow_client';
import { candidateAssignmentDateRange, candidateDateStatus, compressDateRanges, confirmedUncoveredDates, isCandidateDateAdvisory, isCandidateDateBlocking } from '../adapters/scheduling/candidate_date_status';
import { calendarServicePeriod } from '../../../line/static/service-date-calendar.js';

const reasonLabels: Record<string, string> = {
  active_lock: '其他案件等待訂金保留，僅提醒',
  established_order_lock: '已成立案件檔期鎖定（尚未轉正式排班），不可重複推薦',
  assignment: '已有正式排班',
  schedule: '已有服務排程',
  staff_unavailability: '月嫂不可服務',
  historical_reservation: '其他案件歷史／暫定檔期，僅供參考',
  requires_review: '既有排程的生效來源或服務時段待核對',
  coverage_gap: '所需服務日未覆蓋',
  outside_case_period: '超出本案服務期間',
  draft_overlap: '方案服務段落重疊',
  legacy_schedule: '舊制排班（缺每日時段）',
  recommended_pending_deposit: '已推薦未付訂金',
  candidate_contact_active: '他案候選聯繫中',
  same_day_other_shift: '同日他案排班（請確認轉場通勤時間）',
  buffer: '七天緩衝期重疊，僅提醒',
};

function formatConflictDate(conflict: MatchingAvailability['conflicts'][number]) {
  const { reason_code, work_date, case_no, service_start_at, service_end_at } = conflict;
  const period = calendarServicePeriod(service_start_at, service_end_at);
  const dateWithUnknownTime = case_no || reason_code === 'active_lock' ? `${work_date}（服務時段待確認）` : work_date;
  const servicePeriod = period?.full ?? dateWithUnknownTime;
  const source = case_no ? `案件 ${case_no}，${servicePeriod}` : servicePeriod;
  const assignmentDates = candidateAssignmentDateRange(conflict);
  if (assignmentDates) return `${source}，重疊日 ${work_date}，排班期間 ${assignmentDates}`;
  if (period && !period.full.startsWith(work_date)) {
    const impactLabel = reason_code === 'assignment' || reason_code === 'schedule' ? '重疊日' : '受影響日期';
    return `${source}，${impactLabel} ${work_date}`;
  }
  return source;
}

export function CandidateDepositHoldDates({ depositHolds }: { depositHolds: MatchingAvailability['conflicts'] }) {
  const dates = [...new Set(depositHolds.map(formatConflictDate))].sort();
  return <details>
    <summary>查看等待訂金保留日期</summary>
    <ul><li className="candidate-date-advisory">{reasonLabels.active_lock}：{dates.join('、')}</li></ul>
  </details>;
}

function conflictDatesByReason(conflicts: MatchingAvailability['conflicts'], option: MatchingCandidateOption | undefined) {
  const datesByReason = new Map<string, Set<string>>();
  const reviewDates = new Set(conflicts.filter(item => item.reason_code === 'requires_review').map(item => item.work_date));
  for (const conflict of conflicts) {
    const { reason_code } = conflict;
    if (reason_code === 'coverage_gap' && reviewDates.has(conflict.work_date)) continue;
    const dates = datesByReason.get(reason_code) ?? new Set<string>();
    dates.add(formatConflictDate(conflict));
    datesByReason.set(reason_code, dates);
  }
  const occupiedDates = new Set(conflicts.filter(item =>
    item.reason_code === 'assignment' || item.reason_code === 'schedule' || item.reason_code === 'staff_unavailability' || item.reason_code === 'legacy_schedule' || item.reason_code === 'established_order_lock',
  ).map(item => item.work_date));
  const uncovered = confirmedUncoveredDates(option, conflicts).filter(date => !occupiedDates.has(date));
  if (uncovered.length) {
    datesByReason.set('coverage_gap', new Set([...(datesByReason.get('coverage_gap') ?? []), ...uncovered]));
  }
  return datesByReason;
}

export function CandidateDateNotes({ option, conflicts }: {
  option: MatchingCandidateOption;
  conflicts: MatchingAvailability['conflicts'];
}) {
  const datesByReason = conflictDatesByReason(conflicts, option);
  datesByReason.delete('assignment');
  datesByReason.delete('schedule');
  datesByReason.delete('active_lock');
  return <>{Array.from(datesByReason, ([reason, dates]) => (
    <p key={reason} className={`candidate-date-summary${isCandidateDateAdvisory(reason) ? ' candidate-date-advisory' : ''}`}>
      {reasonLabels[reason] ?? '檔期待核對'}：{Array.from(dates).sort().join('、')}
    </p>
  ))}</>;
}

export function CandidateAvailabilityNotice({ availability, staffId, showAdvisories = true }: {
  availability: MatchingAvailability;
  staffId: number;
  showAdvisories?: boolean;
}) {
  const conflicts = availability.conflicts.filter(conflict => conflict.staff_id === staffId && conflict.segment_index === 0);
  const option = availability.candidate_options.find(candidate => candidate.staff_id === staffId && candidate.segment_index === 0);
  if (!option && conflicts.length === 0) return <p className="order-case-review-note" role="status">
    此月嫂目前未列入可詢問人選，請先核對狀態。
  </p>;
  const status = candidateDateStatus(option, conflicts);
  const hasConflict = status === 'conflict';
  const datesByReason = conflictDatesByReason(conflicts, option);

  return <>
    {hasConflict && <p className="order-case-review-note candidate-date-badge conflict" role="status">有檔期衝突，待工會協調</p>}
    {status === 'unverified' && <p className="order-case-review-note" role="status">檔期待核對</p>}
    {!showAdvisories && (status === 'clear' || status === 'advisory') && <p className={`candidate-date-badge ${status}`} role="status">
      {status === 'clear' ? '無日期衝突' : '有日期警示'}
    </p>}
    {showAdvisories && datesByReason.has('active_lock') && <p className="order-case-review-note" role="status">{reasonLabels.active_lock}。</p>}
    {showAdvisories && datesByReason.has('buffer') && <p role="status">{reasonLabels.buffer}</p>}
    {showAdvisories && (['recommended_pending_deposit', 'candidate_contact_active', 'same_day_other_shift'] as const)
      .filter(reason => datesByReason.has(reason))
      .map(reason => <p className="candidate-date-advisory" key={reason} role="status">{reasonLabels[reason]}，僅提醒。</p>)}
    {datesByReason.has('historical_reservation') && <p role="status">{reasonLabels.historical_reservation}</p>}
    {datesByReason.size > 0 && <details>
      <summary>{hasConflict ? '查看衝突日期與原因' : '查看檔期日期與原因'}</summary>
      <ul>{Array.from(datesByReason, ([reason, dates]) => (
        <li key={reason} className={isCandidateDateAdvisory(reason) ? 'candidate-date-advisory' : undefined}>
          {reasonLabels[reason] ?? '檔期待核對'}：{Array.from(dates).sort().join('、')}
        </li>
      ))}</ul>
    </details>}
  </>;
}

const groupLabels: Record<string, string> = {
  assignment: '既有排班',
  schedule: '既有排班',
  staff_unavailability: '月嫂請假／不可服務',
  active_lock: '待收訂金鎖定',
  established_order_lock: '已成立案件鎖定',
  same_day_other_shift: '同日他案排班（請確認轉場通勤時間）',
  buffer: '緩衝期',
};

export function CandidateConflictDateGroups({ option, conflicts }: {
  option: MatchingCandidateOption;
  conflicts: MatchingAvailability['conflicts'];
}) {
  type ConflictGroup = { reason: string; caseNo: string | null; dates: Set<string>; assignmentRanges: Set<string>; shiftPeriods: Set<string> };
  const groups = new Map<string, ConflictGroup>();
  const add = (reason: string, caseNo: string | null, date: string, assignmentRange: string | null = null, shiftPeriod: string | null = null) => {
    const key = JSON.stringify([reason, caseNo]);
    const group = groups.get(key) ?? { reason, caseNo, dates: new Set<string>(), assignmentRanges: new Set<string>(), shiftPeriods: new Set<string>() };
    group.dates.add(date);
    if (assignmentRange) group.assignmentRanges.add(assignmentRange);
    if (shiftPeriod) group.shiftPeriods.add(shiftPeriod);
    groups.set(key, group);
  };
  const unverifiedDates = new Set(conflicts.filter(conflict =>
    !isCandidateDateBlocking(conflict.reason_code) && !isCandidateDateAdvisory(conflict.reason_code),
  ).map(conflict => conflict.work_date));
  const explainedDates = new Set(conflicts.filter(conflict =>
    isCandidateDateBlocking(conflict.reason_code) && conflict.reason_code !== 'coverage_gap',
  ).map(conflict => conflict.work_date));
  for (const conflict of conflicts) {
    if (conflict.reason_code === 'coverage_gap' &&
        (unverifiedDates.has(conflict.work_date) || explainedDates.has(conflict.work_date))) continue;
    const shiftPeriod = conflict.reason_code === 'same_day_other_shift'
      ? calendarServicePeriod(conflict.service_start_at, conflict.service_end_at)?.summary ?? null
      : null;
    add(conflict.reason_code, conflict.case_no ?? null, conflict.work_date, candidateAssignmentDateRange(conflict), shiftPeriod);
  }
  for (const date of confirmedUncoveredDates(option, conflicts)) {
    if (!explainedDates.has(date)) add('coverage_gap', null, date);
  }

  const ordered = [...groups.values()];
  const categories = [
    { status: 'conflict', label: '紅色衝突日期', matches: isCandidateDateBlocking },
    { status: 'advisory', label: '黃色警示日期', matches: isCandidateDateAdvisory },
    { status: 'unverified', label: '檔期待核對日期',
      matches: (reason: string) => !isCandidateDateBlocking(reason) && !isCandidateDateAdvisory(reason) },
  ] as const;
  return <>{categories.map(({ status, label, matches }) => {
    const entries = ordered.filter(({ reason }) => matches(reason));
    if (!entries.length) return null;
    return <section className={`candidate-conflict-dates ${status}`} aria-label={label} key={status}>
      <h4>{label}</h4>
      <ul>{entries.map(({ reason, caseNo, dates, assignmentRanges, shiftPeriods }) => {
        const sorted = [...dates].sort();
        const caseStatus = reason === 'recommended_pending_deposit' || reason === 'candidate_contact_active'
          ? '洽談中・尚未正式排班' : null;
        const meta = [...assignmentRanges, ...shiftPeriods].sort();
        return <li key={JSON.stringify([reason, caseNo])}>
          <span className="candidate-conflict-pill">{groupLabels[reason] ?? reasonLabels[reason] ?? '檔期待核對'}</span>{' '}
          <strong>{compressDateRanges(sorted).join('、')}</strong>（共 {sorted.length} 天）
          {caseNo && <span>案件 {caseNo}{meta.length ? `（${meta.join('、')}）` : ''}</span>}
          {caseStatus && <small>{caseStatus}</small>}
          <details>
            <summary>展開逐日日期（{sorted.length} 天）</summary>
            <span className="candidate-date-chips">{sorted.map(date => <time key={date} dateTime={date}>{date.slice(5)}</time>)}</span>
          </details>
        </li>;
      })}</ul>
    </section>;
  })}</>;
}
