import { beforeEach, describe, expect, it, vi } from 'vitest';
import { serviceBeforeRematchClient, isServiceBeforeRematchRejected } from '../../../../../../../api/orders/service_before_rematch_client';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';

const transport = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('../../../../../../../api/shared/transport', () => ({ transport }));
vi.mock('../../../../../../../api/auth/session_client', () => ({ sessionClient: { getToken: () => 'test-token' } }));
const base = '/api/v1/orders/CASE/service-before-replacement/rematch';
const preview = { case_no: 'CASE', order_version: 1, fingerprint: 'preview-proof', signed_document_count: 0 };
const command = { idempotencyKey: 'original-command', correlationId: 'original-correlation' };
const receipt = { case_no: 'CASE', status: 'applied', operation_key: command.idempotencyKey, file_cleanup: 'complete' };

describe('服務前重新媒合限定模式 wire 契約', () => {
  beforeEach(() => { transport.get.mockReset(); transport.post.mockReset(); });
  it.each([false, true])('預覽與 apply 同一限定模式 %s，原命令結果查詢不改協議', async requireUnsigned => {
    transport.get.mockResolvedValueOnce(preview).mockResolvedValueOnce(receipt);
    transport.post.mockResolvedValueOnce(receipt);
    const signal = new AbortController().signal;
    const observed = await serviceBeforeRematchClient.preview('CASE', signal, requireUnsigned);
    expect(transport.get).toHaveBeenNthCalledWith(1, base + '/preview', requireUnsigned
      ? { token: 'test-token', cache: 'no-store', signal, headers: undefined, params: { require_unsigned: true } }
      : { token: 'test-token', cache: 'no-store', signal, headers: undefined });
    await serviceBeforeRematchClient.apply(observed, command, requireUnsigned);
    expect(transport.post).toHaveBeenCalledWith(base + '/apply',
      { expected_order_version: 1, preview_fingerprint: 'preview-proof', ...(requireUnsigned ? { require_unsigned: true } : {}) },
      expect.objectContaining({ headers: { 'Idempotency-Key': command.idempotencyKey, 'X-Correlation-ID': command.correlationId } }));
    await serviceBeforeRematchClient.result('CASE', command);
    expect(transport.get).toHaveBeenNthCalledWith(2, base + '/result', {
      token: 'test-token', signal: undefined, cache: 'no-store',
      headers: { 'Idempotency-Key': command.idempotencyKey, 'X-Correlation-ID': command.correlationId },
    });
  });
  it('retryable HTTP 409 結果未明，不能當成確定未提交', () => {
    expect(isServiceBeforeRematchRejected(new ApiHttpError(409, 'temporary', '暫時錯誤', true))).toBe(false);
    expect(isServiceBeforeRematchRejected(new ApiHttpError(409, 'service_before_rematch_signing_protected', '已簽署'))).toBe(true);
  });
});
