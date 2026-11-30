/**
 * File: matching_schedule_confirmation_actions.test.tsx
 * Description: 保護 M3 current 日期表 recipient 發送入口與 fresh readback。
 */
import { render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { sessionClient } from '../api/auth/session_client';
import { transport } from '../api/shared/transport';
import { MatchingScheduleAndAssignmentActions } from '../components/MatchingScheduleAndAssignmentActions';
import { assignmentPlanMutationClient } from '../api/scheduling/assignment_plan_mutation_client';
import { serviceStartClient } from '../api/scheduling/service_start_client';

describe('正式排班 canonical job failure transport', () => {
  afterEach(() => sessionClient.clearSession());
  it.each(['not_found', 'forbidden'])('保留 %s 終態而不誤判 schema failure', async (category) => {
    sessionClient.setSession('isolated-job-token', { id: 7, username: 'admin', display_name: 'Admin', role: 'admin' });
    vi.spyOn(transport, 'get').mockResolvedValue({ success: true, message: 'ok', error: null, data: {
      job_id: 'isolated-job', status: 'failed', command_type: 'assignment_plan_apply', attempt_count: 1, max_attempts: 3,
      outcome: { kind: 'failure', schema_version: 1, error: { category, code: 'owner_rejected', message: '無法執行此工作。', retryable: false, correlation_id: 'isolated-job', domain_blockers: [] } },
    } });
    await expect(assignmentPlanMutationClient.queryJob('isolated-job')).resolves.toMatchObject({ status: 'failed', outcome: { error: { category } } });
  });
});

afterEach(()=>vi.restoreAllMocks());
it('顯示訂金或免收自動首排指引，無舊日期表操作或待辦查詢',()=>{
 const todos = vi.spyOn(serviceStartClient,'todos').mockResolvedValue({items:[],total:0,page:1,page_size:25});
 const options = vi.spyOn(serviceStartClient,'options').mockResolvedValue({items:[]});
 render(<MatchingScheduleAndAssignmentActions caseNo="CASE" planId={1} planSegments={[]} waitingLockAcquired={false} assignmentExists={false} onAssignmentCompleted={async()=>{}}/>);
 const result = within(screen.getByRole('region', { name: '服務開始與排班結果' }));
 expect(result.getByText(/訂金入帳或正式免收後，系統依原案服務條件自動建立班表/)).toBeVisible();
 expect(result.queryByRole('button',{name:/發送日期表|人工確認|確認排班/})).not.toBeInTheDocument();
 expect(todos).not.toHaveBeenCalled();
 expect(options).not.toHaveBeenCalled();
});

it('有效指派缺少逐日班次時顯示待處理', async () => {
  vi.spyOn(serviceStartClient, 'todos').mockResolvedValue({ items: [], total: 0, page: 1, page_size: 25 });
  vi.spyOn(serviceStartClient, 'options').mockResolvedValue({ items: [] });
  render(<MatchingScheduleAndAssignmentActions caseNo="CASE" planId={1} planSegments={[]}
    waitingLockAcquired={false} assignmentExists scheduleComplete={false} onAssignmentCompleted={async () => {}} />);
  expect(await screen.findByText('已有月嫂指派，但缺少正式逐日班次。')).toBeInTheDocument();
  expect(screen.queryByText('正式排班已生效。')).not.toBeInTheDocument();
});
