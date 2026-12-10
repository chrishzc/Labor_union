import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  ApiDecodeError,
  ApiHttpError,
  ApiNetworkError,
  ApiTimeoutError,
  formatApiMutationError,
  isDefinitiveApiMutationRejection,
  parseGlobalTypedError,
  type GlobalTypedError,
} from '../api/shared/typed_errors';
import { transport } from '../api/shared/transport';
import {
  decodeMutationError,
  formatOrderMutationError,
  isDefinitiveOrderMutationRejection,
  OrderMutationConflictError,
} from '../api/orders/order_mutation_errors';

const payload: GlobalTypedError = {
  category: 'conflict',
  code: 'new_rejection_code',
  message: '承辦人需要先重新核對資料。',
  field_errors: [{ field: 'requested_date', code: 'stale', message: '服務日期已變更' }],
  domain_blockers: ['schedule_not_current'],
  retryable: false,
  correlation_id: 'corr-typed-mutation-001',
  current_version: 8,
};
const raw = { detail: { error: payload } };

describe('Shared Global typed mutation errors', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('keeps the exact wire fields and raw response through transport and the Orders decoder', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json(raw, { status: 409 })));
    const error = await transport.post('/typed-rejection', {}).catch((cause: unknown) => cause);
    expect(error).toMatchObject({
      raw,
      status: 409,
      code: payload.code,
      typedError: payload,
    });
    const mapped = decodeMutationError(error);
    expect(mapped).toBeInstanceOf(OrderMutationConflictError);
    expect(mapped).toMatchObject({
      rawPayload: raw,
      correlationId: 'corr-typed-mutation-001',
      currentVersion: 8,
      retryable: false,
      fieldErrors: payload.field_errors,
      domainBlockers: payload.domain_blockers,
    });
    expect(isDefinitiveOrderMutationRejection(mapped)).toBe(true);
    const expected = '承辦人需要先重新核對資料。 requested_date：服務日期已變更 阻擋原因：schedule_not_current （原因代碼：new_rejection_code）';
    expect(formatApiMutationError(error)).toBe(expected);
    expect(formatOrderMutationError(mapped)).toBe(expected);
    expect(formatOrderMutationError(mapped, {
      friendlyMessage: '請重新整理現在的服務日期。',
      includeCorrelationId: true,
    })).toBe('請重新整理現在的服務日期。 requested_date：服務日期已變更 阻擋原因：schedule_not_current （原因代碼：new_rejection_code） （追蹤編號：corr-typed-mutation-001）');
  });

  const businessCases: ReadonlyArray<readonly [number, GlobalTypedError['category']]> = [
    [400, 'validation'], [401, 'forbidden'], [403, 'forbidden'],
    [404, 'not_found'], [409, 'domain_blocked'], [422, 'validation'],
  ];
  it.each(businessCases)('recognizes a valid %i %s business rejection', (status, category) => {
    const error = new ApiHttpError(status, payload.code, payload.message, false, {
      detail: { error: { ...payload, category } },
    });
    expect(isDefinitiveApiMutationRejection(error)).toBe(true);
    expect(isDefinitiveOrderMutationRejection(decodeMutationError(error))).toBe(true);
  });

  it('does not let unknown wrapper or field keys stand in for a definitive rejection', () => {
    const invalidBodies = [
      { ...raw, extra: true },
      { detail: { ...raw.detail, extra: true } },
      { detail: { error: { ...payload, extra: true } } },
      { detail: { error: { ...payload, field_errors: [{ ...payload.field_errors[0], extra: true }] } } },
      { detail: { error: { ...payload, current_version: '8' } } },
      { detail: { code: payload.code, message: payload.message } },
    ];
    for (const invalidBody of invalidBodies) {
      expect(parseGlobalTypedError(invalidBody)).toBeUndefined();
      const error = new ApiHttpError(409, payload.code, payload.message, false, invalidBody);
      expect(isDefinitiveApiMutationRejection(error)).toBe(false);
      expect(isDefinitiveOrderMutationRejection(decodeMutationError(error))).toBe(false);
      expect(formatApiMutationError(error)).toBeNull();
    }
  });

  it('does not settle an ambiguous timeout, network failure, rate limit or server error', () => {
    const uncertain = [
      new ApiNetworkError(),
      new ApiTimeoutError(2000),
      new ApiHttpError(408, payload.code, payload.message, true, raw),
      new ApiHttpError(429, payload.code, payload.message, true, raw),
      new ApiHttpError(503, payload.code, payload.message, true, raw),
      new ApiHttpError(409, payload.code, payload.message, true, {
        detail: { error: { ...payload, category: 'unavailable' } },
      }),
    ];
    for (const error of uncertain) {
      expect(isDefinitiveOrderMutationRejection(decodeMutationError(error))).toBe(false);
      expect(formatOrderMutationError(decodeMutationError(error))).toBeNull();
    }
    const decodeError = new ApiDecodeError('decoder internal detail');
    expect(isDefinitiveOrderMutationRejection(decodeError)).toBe(false);
    expect(formatOrderMutationError(decodeError)).toBe('回應格式異常，本次未確認，請回報管理員');
  });
});
