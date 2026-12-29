import {ApiHttpError} from '../../../api/shared/typed_errors';

export function financeQueryError(status: 409 | 422, code: string, message: string) {
  return new ApiHttpError(status, code, '未公開的診斷資訊', false, {
    detail: {error: {
      category: status === 409 ? 'conflict' : 'validation',
      code, message, field_errors: [], domain_blockers: [], retryable: false,
      correlation_id: 'synthetic-finance-query', current_version: null,
    }},
  });
}
