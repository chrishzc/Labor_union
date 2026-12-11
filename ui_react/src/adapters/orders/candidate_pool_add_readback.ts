import { candidateContactPoolClient, type AddCandidatesResult, type CandidateAddCommand } from '../../api/scheduling/candidate_contact_pool_client';
import { staffDisplayLabel } from '../staff/staff_directory_adapter';

export async function readCandidatePoolAdd(
  command: CandidateAddCommand,
  receipt: AddCandidatesResult,
  periodRefreshCandidateId?: number,
) {
  const pool = await candidateContactPoolClient.query(command.caseNo);
  const ids = new Set(receipt.candidate_ids);
  const candidates = pool.candidates.filter(candidate => ids.has(candidate.id));
  if (pool.case_no !== command.caseNo || pool.pool_id !== receipt.pool_id
    || ids.size !== receipt.candidate_ids.length || candidates.length !== command.candidates.length
    || ids.size !== candidates.length
    || !command.candidates.every(input => candidates.some(candidate => (
      candidate.staff_id === input.staff_id
      && candidate.service_start_date === input.start_date
      && candidate.service_end_date === input.end_date
    )))
    || (periodRefreshCandidateId !== undefined && (candidates.length !== 1
      || candidates[0].id !== periodRefreshCandidateId || candidates[0].status !== 'active'
      || candidates[0].willingness !== 'pending'))) {
    throw new Error('候選池回讀與本次寫入選擇不一致。');
  }
  return {
    pool,
    readbackStaff: candidates.map(candidate => ({
      staffId: candidate.staff_id,
      staffName: staffDisplayLabel(candidate.staff_union_no, candidate.staff_name),
    })),
  };
}
