/**
 * File: staff_liff_preview_client.ts
 * Description: 呼叫管理員唯讀月嫂 LIFF 預覽診斷 API。
 */
import { sessionClient } from '../auth/session_client';
import { decodePayload } from '../shared/runtime_decoder';
import { transport } from '../shared/transport';
import {
  StaffLiffPreviewContextResponseSchema,
  type StaffLiffPreviewContext,
} from './staff_liff_preview_schemas';

export interface StaffLiffPreviewClient {
  getContext(staffId: number, options?: { signal?: AbortSignal }): Promise<StaffLiffPreviewContext>;
}

export const staffLiffPreviewClient: StaffLiffPreviewClient = {
  async getContext(staffId, options) {
    if (!Number.isInteger(staffId) || staffId <= 0) {
      throw new Error('月嫂識別碼必須為正整數。');
    }
    const token = sessionClient.getToken();
    if (!token) {
      throw new Error('管理員 Session 已失效或過期。');
    }
    const raw = await transport.get(`/api/v1/line/admin/staff-liff-preview/${staffId}/context`, {
      token,
      signal: options?.signal,
    });
    const envelope = decodePayload(StaffLiffPreviewContextResponseSchema, raw);
    if (!envelope.success || envelope.data === null) {
      throw new Error(envelope.message ?? '無法讀取月嫂預覽狀態。');
    }
    return envelope.data;
  },
};
