import type { MatchingAvailability, MatchingCandidateOption } from '../../api/scheduling/matching_candidate_workflow_client';

type CandidateConflict = MatchingAvailability['conflicts'][number];
export type CandidateDateStatus = 'clear' | 'advisory' | 'conflict' | 'unverified';

const ADVISORY_REASONS: ReadonlySet<string> = new Set(['active_lock', 'buffer', 'historical_reservation']);
const BLOCKING_REASONS: ReadonlySet<string> = new Set(['assignment', 'schedule', 'staff_unavailability', 'outside_case_period', 'draft_overlap']);

export function isCandidateDateAdvisory(reason: string): boolean {
  return ADVISORY_REASONS.has(reason);
}

function isReviewReason(reason: string): boolean {
  return !ADVISORY_REASONS.has(reason) && !BLOCKING_REASONS.has(reason) && reason !== 'coverage_gap';
}

export function confirmedUncoveredDates(
  option: MatchingCandidateOption | undefined,
  conflicts: readonly CandidateConflict[],
): string[] {
  const reviewDates = new Set(conflicts.filter(item => isReviewReason(item.reason_code)).map(item => item.work_date));
  return (option?.uncovered_segment_dates ?? []).filter(date => !reviewDates.has(date));
}

export function candidateDateStatus(
  option: MatchingCandidateOption | undefined,
  conflicts: readonly CandidateConflict[],
): CandidateDateStatus {
  const reviewDates = new Set(conflicts.filter(item => isReviewReason(item.reason_code)).map(item => item.work_date));
  if (confirmedUncoveredDates(option, conflicts).length || conflicts.some(({ reason_code, work_date }) =>
    BLOCKING_REASONS.has(reason_code) || (reason_code === 'coverage_gap' && !reviewDates.has(work_date)),
  )) {
    return 'conflict';
  }
  if (reviewDates.size || option?.full_case_coverage === false) return 'unverified';
  if (conflicts.some(({ reason_code }) => ADVISORY_REASONS.has(reason_code))) return 'advisory';
  return option?.full_case_coverage === true ? 'clear' : 'unverified';
}

export function candidateAssignmentDateRange({ reason_code, assignment_start_date, assignment_end_date }: CandidateConflict): string | null {
  if (reason_code !== 'assignment' && reason_code !== 'schedule') return null;
  if (!assignment_start_date || !assignment_end_date) return null;
  return `${assignment_start_date} ～ ${assignment_end_date}`;
}
