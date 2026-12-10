/**
 * File: line_runtime_target_errors.ts
 * Description: 將 LINE runtime target 認證、衝突、outcome unknown 與契約錯誤型別化。
 */

import {
  ApiAbortError,
  ApiError,
  ApiHttpError,
  ApiNetworkError,
  ApiTimeoutError,
  extractErrorMessage,
  formatApiMutationError,
  isDefinitiveApiMutationRejection,
  type GlobalTypedError,
} from '../shared/typed_errors';

export type LineRuntimeTargetErrorCode =
  | 'LINE_RUNTIME_TARGET_UNAUTHENTICATED'
  | 'LINE_RUNTIME_TARGET_FORBIDDEN'
  | 'LINE_RUNTIME_TARGET_NOT_FOUND'
  | 'LINE_RUNTIME_TARGET_VALIDATION'
  | 'LINE_RUNTIME_TARGET_CONFLICT'
  | 'LINE_RUNTIME_TARGET_IDEMPOTENCY_MISMATCH'
  | 'LINE_RUNTIME_TARGET_UNAVAILABLE'
  | 'LINE_RUNTIME_TARGET_OUTCOME_UNKNOWN'
  | 'LINE_RUNTIME_TARGET_CONTRACT'
  | 'LINE_RUNTIME_TARGET_ABORTED'
  | 'LINE_RUNTIME_TARGET_NETWORK';

export type LineRuntimeTargetOperation = 'list' | 'candidates' | 'add' | 'reset' | 'toggle';

type LineRuntimeTargetErrorOptions = {
  status?: number;
  retryable?: boolean;
  outcomeUnknown?: boolean;
  publicCode?: string;
  originalError?: unknown;
  typedError?: GlobalTypedError;
};

export class LineRuntimeTargetError extends ApiError {
  public readonly name = 'LineRuntimeTargetError';
  public readonly code: LineRuntimeTargetErrorCode;
  public readonly options: LineRuntimeTargetErrorOptions;

  constructor(
    code: LineRuntimeTargetErrorCode,
    message: string,
    options: LineRuntimeTargetErrorOptions = {},
  ) {
    super(message);
    this.code = code;
    this.options = options;
  }

  get status(): number | undefined { return this.options.status; }
  get retryable(): boolean { return this.options.retryable ?? false; }
  get outcomeUnknown(): boolean { return this.options.outcomeUnknown ?? false; }
  get publicCode(): string | undefined { return this.options.publicCode; }
}

function isMutation(operation: LineRuntimeTargetOperation): boolean {
  return !['list', 'candidates'].includes(operation);
}

export function mapLineRuntimeTargetError(error: unknown, operation: LineRuntimeTargetOperation): LineRuntimeTargetError {
  if (error instanceof LineRuntimeTargetError) return error;
  if (error instanceof ApiAbortError) return new LineRuntimeTargetError('LINE_RUNTIME_TARGET_ABORTED', error.message, { originalError: error });
  if (error instanceof ApiTimeoutError || error instanceof ApiNetworkError) {
    const unknown = isMutation(operation);
    return new LineRuntimeTargetError(unknown ? 'LINE_RUNTIME_TARGET_OUTCOME_UNKNOWN' : 'LINE_RUNTIME_TARGET_NETWORK', error.message, { retryable: true, outcomeUnknown: unknown, originalError: error });
  }
  if (error instanceof ApiHttpError) {
    const serverError = error.typedError;
    const publicCode = serverError?.code ?? error.code;
    const options = { status: error.status, retryable: serverError?.retryable ?? error.retryable,
      publicCode, originalError: error, typedError: serverError };
    // The retired runtime target is an explicit backend 410, not a lost reply.
    const retired = error.status === 410 && serverError?.category === 'conflict'
      && serverError.code === 'line_admin_push_retired';
    if (isMutation(operation) && !retired && !isDefinitiveApiMutationRejection(error)) {
      return new LineRuntimeTargetError('LINE_RUNTIME_TARGET_OUTCOME_UNKNOWN', error.message, {
        ...options, retryable: true, outcomeUnknown: true,
      });
    }

    const message = formatApiMutationError(error) ?? error.message;
    if (error.status === 401) return new LineRuntimeTargetError('LINE_RUNTIME_TARGET_UNAUTHENTICATED', message, options);
    if (error.status === 403) return new LineRuntimeTargetError('LINE_RUNTIME_TARGET_FORBIDDEN', message, options);
    if (error.status === 404) return new LineRuntimeTargetError('LINE_RUNTIME_TARGET_NOT_FOUND', message, options);
    if (error.status === 409 && serverError?.category === 'idempotency_mismatch') {
      return new LineRuntimeTargetError('LINE_RUNTIME_TARGET_IDEMPOTENCY_MISMATCH', message, options);
    }
    if (error.status === 409 || retired) return new LineRuntimeTargetError('LINE_RUNTIME_TARGET_CONFLICT', message, options);
    if (error.status >= 500) return new LineRuntimeTargetError('LINE_RUNTIME_TARGET_UNAVAILABLE', message, { ...options, retryable: true });
    return new LineRuntimeTargetError('LINE_RUNTIME_TARGET_VALIDATION', message, options);
  }
  return new LineRuntimeTargetError(
    isMutation(operation) ? 'LINE_RUNTIME_TARGET_OUTCOME_UNKNOWN' : 'LINE_RUNTIME_TARGET_NETWORK',
    extractErrorMessage(error),
    { retryable: true, outcomeUnknown: isMutation(operation), originalError: error },
  );
}
