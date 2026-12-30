/**
 * File: matching_plan_communication_client.test.ts
 * Description: 驗證正式方案履歷可靠發送、人工送達證據與人工客戶決策的 typed 契約。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { sessionClient } from '../api/auth/session_client';
import { matchingPlanCommunicationClient } from '../api/scheduling/matching_plan_communication_client';
import { transport } from '../api/shared/transport';

describe('matchingPlanCommunicationClient', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('volatile-token');
    vi.spyOn(sessionClient, 'getUser').mockReturnValue({ username: 'operator-1' } as never);
  });

  it('decodes the optional acceptance-failure evidence without loosening the strict contact-state contract', async () => {
    const contact = {
      plan: { id: 12, case_no: 'CASE-1', communication_version: 4, status: 'proposed', is_active: 1 },
      segments: [{ segment_id: 21, willingness: 'willing' }], all_willing: true,
      customer_decision: 'pending', customer_profiles_status: 'sent', customer_profiles_manual_confirmation: null,
    };
    const failure = { occurred_at: '2026-12-29T01:00:00Z', reason: '客戶確認內容已變更' };
    const envelope = (data: unknown) => ({ success: true, message: 'ok', data, error: null });
    const get = vi.spyOn(transport, 'get')
      .mockResolvedValueOnce(envelope(contact))
      .mockResolvedValueOnce(envelope({ ...contact, latest_customer_acceptance_failure: null }))
      .mockResolvedValueOnce(envelope({ ...contact, latest_customer_acceptance_failure: failure }))
      .mockResolvedValueOnce(envelope({ ...contact, latest_customer_acceptance_failure: { ...failure, internal_token: 'not-allowed' } }));
    await expect(matchingPlanCommunicationClient.queryContactState('CASE-1', 12)).resolves.toMatchObject(contact);
    await expect(matchingPlanCommunicationClient.queryContactState('CASE-1', 12)).resolves.toMatchObject({ latest_customer_acceptance_failure: null });
    await expect(matchingPlanCommunicationClient.queryContactState('CASE-1', 12)).resolves.toMatchObject({ latest_customer_acceptance_failure: failure });
    await expect(matchingPlanCommunicationClient.queryContactState('CASE-1', 12)).rejects.toThrow();
    expect(get).toHaveBeenCalledWith('/api/v1/orders/CASE-1/matching-plans/12/contact-state', { token: 'volatile-token' });
  });

  it('records an accepted decision with the current communication version', async () => {
    const put = vi.spyOn(transport, 'put').mockResolvedValue({
      success: true,
      message: 'ok',
      data: {
        event_id: 31,
        case_no: 'CASE-1', plan_id: 12, segment_id: null, event_key: 'decision-accepted-key',
        communication_version: 4,
        source: 'admin',
        willingness: null,
        customer_decision: 'accepted',
      },
      error: null,
    });

    await expect(matchingPlanCommunicationClient.recordCustomerDecision(
      'CASE-1', 12, 3, 'accepted', '電話已確認接受方案。', 'decision-accepted-key',
    )).resolves.toMatchObject({ event_id: 31, customer_decision: 'accepted' });
    expect(put).toHaveBeenCalledWith(
      '/api/v1/orders/CASE-1/matching-plans/12/customer-decision',
      expect.objectContaining({ actor: 'operator-1', expected_version: 3, decision: 'accepted' }),
      { token: 'volatile-token' },
    );
  });

  it('fails closed when the receipt version is not the original version plus one', async () => {
    vi.spyOn(transport, 'put').mockResolvedValue({
      success: true,
      message: 'ok',
      data: {
        event_id: 31,
        case_no: 'CASE-1', plan_id: 12, segment_id: null, event_key: 'decision-accepted-key',
        communication_version: 2,
        source: 'admin',
        willingness: null,
        customer_decision: 'accepted',
      },
      error: null,
    });

    await expect(matchingPlanCommunicationClient.recordCustomerDecision(
      'CASE-1', 12, 3, 'accepted', '電話已確認接受方案。', 'decision-accepted-key',
    )).rejects.toThrow('版本倒退');
  });

  it('creates a typed customer-profile delivery task before a customer decision', async () => {
    const post = vi.spyOn(transport, 'post').mockResolvedValue({
      success: true,
      message: '已建立客戶月嫂小卡與確認按鈕的可靠發送任務',
      data: {
        intent_id: 41,
        line_delivery_task_id: 77,
        delivery_status: 'projected',
        notification_kind: 'customer_profiles',
      },
      error: null,
    });

    await expect(matchingPlanCommunicationClient.sendCustomerProfiles(
      'CASE-1', 12, 3, '已確認月嫂可承接，請客戶檢視履歷。',
    )).resolves.toMatchObject({ intent_id: 41, line_delivery_task_id: 77 });
    expect(post).toHaveBeenCalledWith(
      '/api/v1/orders/CASE-1/matching-plans/12/resumes',
      expect.objectContaining({ actor: 'operator-1', expected_version: 3 }),
      { token: 'volatile-token' },
    );
  });

  it('accepts a sendable confirmation preview with the published web profile endpoint', async () => {
    vi.spyOn(transport, 'get').mockResolvedValue({
      success: true,
      message: 'ok',
      data: {
        case_no: 'CASE-1',
        plan_id: 12,
        expected_version: 3,
        order_information_1_ready: true,
        order_information_2_ready: true,
        weekly_service_ready: true,
        weekly_service_row_count: 1,
        estimated_installments: {
          deposit_amount_ntd: 13000, first_payment_amount_ntd: 45000,
          second_payment_amount_ntd: 3000, floor_fee_ntd: 1000,
          total_amount_ntd: 61000,
        },
        special_leave_reminders: ['2026-09-03 國定假日'],
        order_information_1: [{ segment_id: 31, staff_id: 21, staff_name: '王小美', text: '訂單資訊－1',
          line_sections: [{ title: '客戶付款約定', rows: [['客戶應付總額', 'NT$ 48,000']] }] }],
        order_information_2: [{ segment_id: 31, staff_id: 21, staff_name: '王小美', text: '訂單資訊－2',
          line_sections: [{ title: '飲食與照護需求', rows: [['飲食習慣', '清淡']] }] }],
        weekly_service_rows: [{ serial_number: 1, staff_name: '王小美', week_start_date: '2026-09-01', week_end_date: '2026-09-07', service_hours_per_day: 8, weekly_work_days: 5, weekly_hours: 40, special_leave_text: '2026-09-03 國定假日' }],
        caregiver_web_profiles: [{
          staff_id: 21,
          staff_name: '王小美',
          admin_preview_url: '/api/v1/admin/staff-web-profile/21/preview',
        }],
        blockers: [],
        send_allowed: true,
      },
      error: null,
    });

    await expect(
      matchingPlanCommunicationClient.previewCustomerConfirmation('CASE-1', 12, 3),
    ).resolves.toMatchObject({
      send_allowed: true,
      estimated_installments: {
        deposit_amount_ntd: 13000, first_payment_amount_ntd: 45000,
        second_payment_amount_ntd: 3000, floor_fee_ntd: 1000,
        total_amount_ntd: 61000,
      },
      special_leave_reminders: ['2026-09-03 國定假日'],
      weekly_service_rows: [{ special_leave_text: '2026-09-03 國定假日' }],
      caregiver_web_profiles: [{ staff_id: 21, admin_preview_url: '/api/v1/admin/staff-web-profile/21/preview' }],
    });
  });

  it('uses Preview then Apply without claiming LINE delivery for manual profile evidence', async () => {
    const post = vi.spyOn(transport, 'post')
      .mockResolvedValueOnce({
        success: true,
        message: 'preview',
        data: {
          case_no: 'CASE-1',
          plan_id: 12,
          expected_version: 3,
          segment_ids: [21],
          confirmation_method: 'phone',
          reason: '電話提供履歷並逐項確認',
          preview_fingerprint: 'b'.repeat(64),
          apply_allowed: true,
        },
        error: null,
      })
      .mockResolvedValueOnce({
        success: true,
        message: 'applied',
        data: {
          case_no: 'CASE-1',
          plan_id: 12,
          communication_version: 3,
          event_ids: [91],
          confirmation_method: 'phone',
          preview_fingerprint: 'b'.repeat(64),
          replayed: false,
        },
        error: null,
      });

    const preview = await matchingPlanCommunicationClient.previewManualCustomerProfiles(
      'CASE-1', 12, 3, 'phone', '電話提供履歷並逐項確認',
    );
    await expect(matchingPlanCommunicationClient.applyManualCustomerProfiles(preview)).resolves.toMatchObject({
      event_ids: [91],
      replayed: false,
    });

    expect(post).toHaveBeenNthCalledWith(
      1,
      '/api/v1/orders/CASE-1/matching-plans/12/resumes/manual-confirmation/preview',
      expect.objectContaining({ expected_version: 3, confirmation_method: 'phone' }),
      { token: 'volatile-token' },
    );
    expect(post).toHaveBeenNthCalledWith(
      2,
      '/api/v1/orders/CASE-1/matching-plans/12/resumes/manual-confirmation',
      expect.objectContaining({ preview_fingerprint: 'b'.repeat(64) }),
      { token: 'volatile-token' },
    );
  });
});
