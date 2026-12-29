import { z } from 'zod';
import { sessionClient } from '../auth/session_client';
import { decodePayload } from '../shared/runtime_decoder';
import { transport, type RequestOptions } from '../shared/transport';
import { ApiDecodeError, ApiHttpError } from '../shared/typed_errors';

const PreviewSchema = z.strictObject({
  case_no: z.string().min(1),
  order_version: z.number().int().nonnegative(),
  fingerprint: z.string().min(1),
  signed_document_count: z.number().int().nonnegative(),
});

const ReceiptSchema = z.strictObject({
  case_no: z.string().min(1),
  status: z.enum(['applied', 'replayed']),
  operation_key: z.string().min(1),
  file_cleanup: z.enum(['complete', 'pending', 'failed']),
});

export type ServiceBeforeRematchPreview = z.infer<typeof PreviewSchema>;
export type ServiceBeforeRematchReceipt = z.infer<typeof ReceiptSchema>;

export interface ServiceBeforeRematchCommand {
  idempotencyKey: string;
  correlationId: string;
}

export function createServiceBeforeRematchCommand(): ServiceBeforeRematchCommand {
  if (!globalThis.crypto?.randomUUID) throw new Error('瀏覽器無法建立安全的操作識別。');
  const uuid = globalThis.crypto.randomUUID().replaceAll('-', '').toLowerCase();
  return {
    idempotencyKey: `service-before-rematch:${uuid}`,
    correlationId: `service-before-rematch-${uuid}`,
  };
}

export function isServiceBeforeRematchRejected(error: unknown): boolean {
  return error instanceof ApiHttpError && !error.retryable && error.status >= 400 && error.status < 500
    && error.status !== 408 && error.status !== 429;
}

function requestOptions(command?: ServiceBeforeRematchCommand, signal?: AbortSignal): RequestOptions {
  const token = sessionClient.getToken();
  if (!token) throw new ApiHttpError(401, 'UNAUTHENTICATED', '請先登入。');
  return {
    token,
    signal,
    cache: 'no-store',
    headers: command && {
      'Idempotency-Key': command.idempotencyKey,
      'X-Correlation-ID': command.correlationId,
    },
  };
}

function basePath(caseNo: string): string {
  return `/api/v1/orders/${encodeURIComponent(caseNo)}/service-before-replacement/rematch`;
}

function verifyReceipt(raw: unknown, caseNo: string, command: ServiceBeforeRematchCommand): ServiceBeforeRematchReceipt {
  const receipt = decodePayload(ReceiptSchema, raw);
  if (receipt.case_no !== caseNo || receipt.operation_key !== command.idempotencyKey) {
    throw new ApiDecodeError('回執與原操作不符。');
  }
  return receipt;
}

export const serviceBeforeRematchClient = {
  async preview(caseNo: string, signal?: AbortSignal, requireUnsigned = false): Promise<ServiceBeforeRematchPreview> {
    const options = requestOptions(undefined, signal);
    const raw = await transport.get(`${basePath(caseNo)}/preview`, requireUnsigned ? { ...options, params: { require_unsigned: true } } : options);
    const preview = decodePayload(PreviewSchema, raw);
    if (preview.case_no !== caseNo) throw new ApiDecodeError('預覽與案件不符。');
    return preview;
  },

  async apply(preview: ServiceBeforeRematchPreview, command: ServiceBeforeRematchCommand, requireUnsigned = false): Promise<ServiceBeforeRematchReceipt> {
    const raw = await transport.post(`${basePath(preview.case_no)}/apply`, {
      expected_order_version: preview.order_version,
      preview_fingerprint: preview.fingerprint,
      ...(requireUnsigned ? { require_unsigned: true } : {}),
    }, requestOptions(command));
    return verifyReceipt(raw, preview.case_no, command);
  },

  async result(caseNo: string, command: ServiceBeforeRematchCommand): Promise<ServiceBeforeRematchReceipt> {
    const raw = await transport.get(`${basePath(caseNo)}/result`, requestOptions(command));
    return verifyReceipt(raw, caseNo, command);
  },
};
