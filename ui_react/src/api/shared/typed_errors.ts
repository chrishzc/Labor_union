/**
 * @file typed_errors.ts
 * @description 定義前端 API 結構化錯誤型別階層，統一網路、超時、HTTP 與解碼錯誤。
 */

import { z } from 'zod';

export const GlobalFieldErrorSchema = z.strictObject({
  field: z.string(),
  code: z.string(),
  message: z.string(),
});

export const GlobalTypedErrorSchema = z.strictObject({
  category: z.enum([
    'validation',
    'forbidden',
    'not_found',
    'domain_blocked',
    'conflict',
    'idempotency_mismatch',
    'unavailable',
    'internal',
  ]),
  code: z.string(),
  message: z.string(),
  field_errors: z.array(GlobalFieldErrorSchema),
  domain_blockers: z.array(z.string()),
  retryable: z.boolean(),
  correlation_id: z.string(),
  current_version: z.number().int().nullable(),
});

export const GlobalTypedErrorResponseSchema = z.strictObject({
  detail: z.strictObject({
    error: GlobalTypedErrorSchema,
  }),
});

export type GlobalFieldError = z.infer<typeof GlobalFieldErrorSchema>;
export type GlobalTypedError = z.infer<typeof GlobalTypedErrorSchema>;

export function parseGlobalTypedError(raw: unknown): GlobalTypedError | undefined {
  const result = GlobalTypedErrorResponseSchema.safeParse(raw);
  return result.success ? result.data.detail.error : undefined;
}

export abstract class ApiError extends Error {
  public abstract readonly name: string;

  constructor(message: string) {
    super(message);
    Object.setPrototypeOf(this, new.target.prototype);
  }
}

export class ApiNetworkError extends ApiError {
  public readonly name = 'ApiNetworkError';
  public readonly originalError?: unknown;

  constructor(message = '網路連線失敗，請檢查網路狀態', originalError?: unknown) {
    super(message);
    this.originalError = originalError;
  }
}

export class ApiTimeoutError extends ApiError {
  public readonly name = 'ApiTimeoutError';
  public readonly timeoutMs: number;

  constructor(timeoutMs: number, message?: string) {
    super(message ?? `請求逾時 (${timeoutMs} 毫秒)`);
    this.timeoutMs = timeoutMs;
  }
}

export class ApiAbortError extends ApiError {
  public readonly name = 'ApiAbortError';

  constructor(message = '請求已被主動取消') {
    super(message);
  }
}

export class ApiHttpError extends ApiError {
  public readonly name = 'ApiHttpError';
  public readonly status: number;
  public readonly code: string;
  public readonly retryable: boolean;
  public readonly raw?: unknown;
  public readonly typedError?: GlobalTypedError;

  constructor(
    status: number,
    code: string,
    message: string,
    retryable = false,
    raw?: unknown,
    typedError = parseGlobalTypedError(raw),
  ) {
    super(message);
    this.status = status;
    this.code = code;
    this.retryable = retryable;
    this.raw = raw;
    this.typedError = typedError;
  }
}

export interface DecodeIssue {
  path: string;
  message: string;
  code?: string;
}

export class ApiDecodeError extends ApiError {
  public readonly name = 'ApiDecodeError';
  public readonly issues: DecodeIssue[];
  public readonly raw?: unknown;

  constructor(message: string, issues: DecodeIssue[] = [], raw?: unknown) {
    super(message);
    this.issues = issues;
    this.raw = raw;
  }
}

export function isApiError(err: unknown): err is ApiError {
  return err instanceof ApiError;
}

export function extractErrorMessage(err: unknown): string {
  if (err instanceof Error) {
    return err.message;
  }
  if (typeof err === 'string') {
    return err;
  }
  return '發生未知的系統錯誤';
}

export function extractErrorCode(err: unknown): string | undefined {
  if (err instanceof ApiHttpError) {
    return err.code;
  }
  return undefined;
}

export function isRetryableError(err: unknown): boolean {
  if (err instanceof ApiHttpError) {
    return err.retryable;
  }
  if (err instanceof ApiTimeoutError || err instanceof ApiNetworkError) {
    return true;
  }
  return false;
}

const businessRejectionStatuses = new Set([400, 401, 403, 404, 409, 422]);
const businessRejectionCategories = new Set([
  'validation', 'forbidden', 'not_found', 'domain_blocked', 'conflict', 'idempotency_mismatch',
]);

export function isBusinessRejection(status: number, category: string): boolean {
  return businessRejectionStatuses.has(status) && businessRejectionCategories.has(category);
}

export function isDefinitiveApiMutationRejection(error: unknown): boolean {
  return error instanceof ApiHttpError && error.typedError !== undefined
    && isBusinessRejection(error.status, error.typedError.category);
}

export interface MutationErrorMessageOptions {
  friendlyMessage?: string;
  includeCorrelationId?: boolean;
}

type MutationErrorDetails = {
  message: string;
  code: string;
  fieldErrors: readonly GlobalFieldError[];
  domainBlockers: readonly string[];
  correlationId?: string;
};

export function formatMutationErrorDetails(
  error: MutationErrorDetails,
  options: MutationErrorMessageOptions = {},
): string {
  const { friendlyMessage, includeCorrelationId } = options;
  return [
    friendlyMessage ?? error.message,
    error.fieldErrors.length ? error.fieldErrors.map(({ field, message }) => `${field}：${message}`).join('；') : null,
    error.domainBlockers.length ? `阻擋原因：${error.domainBlockers.join('、')}` : null,
    error.code ? `（原因代碼：${error.code}）` : null,
    includeCorrelationId && error.correlationId ? `（追蹤編號：${error.correlationId}）` : null,
  ].filter(Boolean).join(' ');
}

export function formatApiMutationError(
  error: unknown,
  options: MutationErrorMessageOptions = {},
): string | null {
  if (error instanceof ApiDecodeError) return '回應格式異常，本次未確認，請回報管理員';
  if (!(error instanceof ApiHttpError) || !error.typedError
    || !isBusinessRejection(error.status, error.typedError.category)) return null;
  const details = error.typedError;
  return formatMutationErrorDetails({
    message: details.message,
    code: details.code,
    fieldErrors: details.field_errors,
    domainBlockers: details.domain_blockers,
    correlationId: details.correlation_id,
  }, options);
}
