/**
 * File: system_status_client.ts
 * Description: 以最新 memory token 查詢系統效能快照並嚴格解碼。
 */
import { sessionClient } from '../auth/session_client';
import { decodeEnvelope } from '../shared/runtime_decoder';
import { transport, type RequestOptions } from '../shared/transport';
import { ApiHttpError } from '../shared/typed_errors';
import {
  PerformanceSnapshotSchema,
  type PerformanceSnapshot,
} from './system_status_schema';

export const SYSTEM_STATUS_ENDPOINT = '/api/v1/system/status/performance-snapshot';

export async function fetchPerformanceSnapshot(
  options?: Omit<RequestOptions, 'method' | 'body'>
): Promise<PerformanceSnapshot> {
  const token = sessionClient.getToken();
  if (!token) {
    throw new ApiHttpError(
      401,
      'SYSTEM_STATUS_UNAUTHENTICATED',
      '請先完成管理員登入後再查詢系統狀態。',
    );
  }

  const headers = { ...(options?.headers ?? {}) };
  for (const key of Object.keys(headers)) {
    if (key.toLowerCase() === 'authorization') delete headers[key];
  }

  return transport.get(SYSTEM_STATUS_ENDPOINT, {
    ...options,
    headers,
    token,
  }).then((raw) => decodeEnvelope(PerformanceSnapshotSchema, raw));
}

export { PerformanceSnapshotSchema, type PerformanceSnapshot };
