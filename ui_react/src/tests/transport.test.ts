/**
 * File: transport.test.ts
 * Description: 驗證 Fetch 傳輸、嚴格 Global error 與逾時中斷防護。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ADMIN_SESSION_UNAUTHORIZED_EVENT, transport, UPLOAD_TIMEOUT_MS } from '../api/shared/transport';
import { sessionClient } from '../api/auth/session_client';
import { paymentOverdueReminderClient } from '../api/line_order_groups/payment_overdue_reminder_client';
import {
  ApiAbortError,
  ApiHttpError,
  ApiNetworkError,
  ApiTimeoutError,
} from '../api/shared/typed_errors';

const VALID_GLOBAL_TYPED_ERROR_PAYLOAD = {
  detail: {
    error: {
      category: 'conflict',
      code: 'challenge_expired',
      message: '驗證階段已過期',
      field_errors: [],
      domain_blockers: ['challenge_expired'],
      retryable: false,
      correlation_id: 'corr-transport-001',
      current_version: null,
    },
  },
};

describe('Shared API Transport Client', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    sessionClient.clearSession();
  });

  it('應成功執行 GET 請求並正確編碼 URL 查詢參數', async () => {
    const mockResponse = {
      ok: true,
      status: 200,
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({ success: true, data: { status: 'healthy' } }),
    };

    const fetchMock = vi.fn().mockResolvedValue(mockResponse);
    globalThis.fetch = fetchMock;

    const res = await transport.get<{ success: boolean; data: { status: string } }>(
      '/api/v1/health',
      {
        params: { page: 1, filter: 'active', ignored: null },
      }
    );

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [calledUrl, options] = fetchMock.mock.calls[0];
    expect(calledUrl).toBe('/api/v1/health?page=1&filter=active');
    expect(options.method).toBe('GET');
    expect(options.headers['Accept']).toBe('application/json');
    expect(res.data.status).toBe('healthy');
  });

  const jsonResponse = (data: object) =>
    new Response(JSON.stringify(data), { headers: { 'content-type': 'application/json' } });

  function pendingFetch() {
    const calls: { signal: AbortSignal; respond: (response: Response) => void }[] = [];
    const mock = vi.fn((_url: RequestInfo | URL, init?: RequestInit) =>
      new Promise<Response>((resolve, reject) => {
        const signal = init?.signal;
        if (!signal) throw new Error('Missing transport abort signal');
        calls.push({ signal, respond: resolve });
        signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
      }));
    globalThis.fetch = mock;
    return calls;
  }

  it('同一進行中 JSON GET 只發一筆；完成後重新發送', async () => {
    const calls = pendingFetch();
    const first = transport.get('/api/v1/shared', { params: { case: 'A' }, token: 'alpha' });
    const second = transport.get('/api/v1/shared?case=A', { token: 'alpha' });
    expect(calls).toHaveLength(1);
    calls[0]!.respond(jsonResponse({ value: 1 }));
    await expect(Promise.all([first, second])).resolves.toEqual([{ value: 1 }, { value: 1 }]);
    const next = transport.get('/api/v1/shared?case=A', { token: 'alpha' });
    expect(calls).toHaveLength(2);
    calls[1]!.respond(jsonResponse({ value: 2 }));
    await expect(next).resolves.toEqual({ value: 2 });
  });

  it('單方取消不影響同一請求的其他等候者', async () => {
    const calls = pendingFetch();
    const cancelled = new AbortController();
    const first = transport.get('/api/v1/shared', { signal: cancelled.signal });
    const second = transport.get('/api/v1/shared');
    const rejected = expect(first).rejects.toBeInstanceOf(ApiAbortError);
    cancelled.abort();
    await rejected;
    expect(calls).toHaveLength(1);
    expect(calls[0]!.signal.aborted).toBe(false);
    calls[0]!.respond(jsonResponse({ ok: true }));
    await expect(second).resolves.toEqual({ ok: true });
  });

  it('全部取消才中止底層 fetch；新請求不黏到已取消的舊 fetch', async () => {
    const calls = pendingFetch();
    const first = new AbortController();
    const second = new AbortController();
    const p1 = expect(transport.get('/api/v1/shared', { signal: first.signal })).rejects.toBeInstanceOf(ApiAbortError);
    const p2 = expect(transport.get('/api/v1/shared', { signal: second.signal })).rejects.toBeInstanceOf(ApiAbortError);
    first.abort();
    expect(calls[0]!.signal.aborted).toBe(false);
    second.abort();
    expect(calls[0]!.signal.aborted).toBe(true);
    const next = transport.get('/api/v1/shared');
    expect(calls).toHaveLength(2);
    await Promise.all([p1, p2]);
    const nextSubscriber = transport.get('/api/v1/shared');
    expect(calls).toHaveLength(2);
    calls[1]!.respond(jsonResponse({ fresh: true }));
    await expect(Promise.all([next, nextSubscriber])).resolves.toEqual([{ fresh: true }, { fresh: true }]);
  });

  it('等候者各自逾時，最後一筆逾時才取銷共用 fetch', async () => {
    vi.useFakeTimers();
    try {
      const calls = pendingFetch();
      const sooner = expect(transport.get('/api/v1/shared', { timeoutMs: 20 })).rejects.toMatchObject({ timeoutMs: 20 });
      const later = expect(transport.get('/api/v1/shared', { timeoutMs: 60 })).rejects.toMatchObject({ timeoutMs: 60 });
      await vi.advanceTimersByTimeAsync(20);
      await sooner;
      expect(calls[0]!.signal.aborted).toBe(false);
      await vi.advanceTimersByTimeAsync(40);
      await later;
      expect(calls[0]!.signal.aborted).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it('較短逾時不會讓另一位等候者失去已共用的成功回應', async () => {
    vi.useFakeTimers();
    try {
      const calls = pendingFetch();
      const first = expect(transport.get('/api/v1/shared', { timeoutMs: 20 }))
        .rejects.toMatchObject({ timeoutMs: 20 });
      const second = transport.get('/api/v1/shared', { timeoutMs: 60 });
      await vi.advanceTimersByTimeAsync(20);
      await first;
      expect(calls).toHaveLength(1);
      expect(calls[0]!.signal.aborted).toBe(false);
      calls[0]!.respond(jsonResponse({ value: 42 }));
      await expect(second).resolves.toEqual({ value: 42 });
    } finally {
      vi.useRealTimers();
    }
  });

  it('POST、no-store、下載與不同 Token 或 Headers 不共用 fetch', async () => {
    const calls = pendingFetch();
    const promises = [
      transport.post('/api/v1/shared', { one: 1 }), transport.post('/api/v1/shared', { one: 1 }),
      transport.get('/api/v1/shared', { cache: 'no-store' }), transport.get('/api/v1/shared', { cache: 'no-store' }),
      transport.get('/api/v1/shared', { token: 'alpha' }), transport.get('/api/v1/shared', { token: 'beta' }),
      transport.get('/api/v1/shared', { token: 'alpha', headers: { 'X-Request-Scope': 'review' } }),
      transport.get('/api/v1/shared', { responseType: 'blob' }), transport.get('/api/v1/shared', { responseType: 'blob' }),
    ];
    expect(calls).toHaveLength(9);
    for (const call of calls) call.respond(jsonResponse({ ok: true }));
    await Promise.all(promises);
  });

  it('HTTP 失敗後會移除暫存，已取消的訊號不觸發 fetch', async () => {
    const calls = pendingFetch();
    const controller = new AbortController();
    controller.abort();
    await expect(transport.get('/api/v1/shared', { signal: controller.signal })).rejects.toBeInstanceOf(ApiAbortError);
    expect(calls).toHaveLength(0);
    const failure = expect(transport.get('/api/v1/shared')).rejects.toBeInstanceOf(ApiHttpError);
    calls[0]!.respond(new Response('temporarily unavailable', { status: 503 }));
    await failure;
    const next = transport.get('/api/v1/shared');
    expect(calls).toHaveLength(2);
    calls[1]!.respond(jsonResponse({ ok: true }));
    await next;
  });

  it('應成功執行 POST 請求並序列化 JSON Body', async () => {
    const mockResponse = {
      ok: true,
      status: 200,
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({ success: true, message: '登入成功' }),
    };

    const fetchMock = vi.fn().mockResolvedValue(mockResponse);
    globalThis.fetch = fetchMock;

    const payload = { username: 'admin', password: 'password123' };
    const res = await transport.post<{ success: boolean; message: string }>(
      '/api/v1/admin/auth/login',
      payload
    );

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [calledUrl, options] = fetchMock.mock.calls[0];
    expect(calledUrl).toBe('/api/v1/admin/auth/login');
    expect(options.method).toBe('POST');
    expect(options.headers['Content-Type']).toBe('application/json');
    expect(options.body).toBe(JSON.stringify(payload));
    expect(res.message).toBe('登入成功');
  });

  it('不提供已退役的兩個桌面手動催繳送出方法', () => {
    expect(paymentOverdueReminderClient).not.toHaveProperty('send');
    expect(paymentOverdueReminderClient).not.toHaveProperty('sendCase');
    for (const method of ['list', 'case', 'cases']) expect(paymentOverdueReminderClient).toHaveProperty(method);
  });

  it('通知批次 chunk 後段資料格式錯誤時，整個 chunk 只回傳逐案錯誤', async () => {
    sessionClient.setSession('transport-reminder-token', { id: 7, username: 'transport', display_name: 'Transport', role: 'admin' });
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      statusText: 'OK',
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({ data: [
        { status: 'success', case_no: 'CASE-A', notices: [] },
        { status: 'success', case_no: 'CASE-B', notices: [{ case_no: 'WRONG-CASE', payment_stage: 'deposit', payment: null,
          recipient_label: '合成收件者', can_send: false, unavailable_reason: null, message: null, history: [], last_sent_at: null }] },
      ] }),
    });

    await expect(paymentOverdueReminderClient.cases(['CASE-A', 'CASE-B'])).resolves.toEqual([
      { status: 'error', case_no: 'CASE-A', error_code: 'reminder_read_failed' },
      { status: 'error', case_no: 'CASE-B', error_code: 'reminder_read_failed' },
    ]);
  });

  it('應自動注入 Bearer Token 至 Authorization 標頭', async () => {
    const mockResponse = {
      ok: true,
      status: 200,
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({ success: true, data: { user: 'admin' } }),
    };

    const fetchMock = vi.fn().mockResolvedValue(mockResponse);
    globalThis.fetch = fetchMock;

    await transport.get('/api/v1/admin/auth/me', {
      token: 'session-bearer-uuid-token',
    });

    const [, options] = fetchMock.mock.calls[0];
    expect(options.headers['Authorization']).toBe('Bearer session-bearer-uuid-token');
  });

  it('當接收到 HTTP 401 結構化錯誤時應拋出 ApiHttpError (非可重試)', async () => {
    const mockResponse = {
      ok: false,
      status: 401,
      statusText: 'Unauthorized',
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({
        detail: {
          code: 'admin_credentials_invalid',
          message: '帳號或密碼錯誤',
          retryable: false,
        },
      }),
    };

    globalThis.fetch = vi.fn().mockResolvedValue(mockResponse);

    await expect(
      transport.post('/api/v1/admin/auth/login', { username: 'bad', password: 'bad' })
    ).rejects.toThrow(ApiHttpError);

    try {
      await transport.post('/api/v1/admin/auth/login', { username: 'bad', password: 'bad' });
    } catch (err) {
      const httpErr = err as ApiHttpError;
      expect(httpErr.status).toBe(401);
      expect(httpErr.code).toBe('admin_credentials_invalid');
      expect(httpErr.message).toBe('帳號或密碼錯誤');
      expect(httpErr.retryable).toBe(false);
    }
  });

  it('只有帶入的人員 Session token 收到 401 時才發出精確失效事件', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 401,
      statusText: 'Unauthorized',
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({ detail: '管理員 Session 已失效或過期' }),
    });
    const events: CustomEvent[] = [];
    const listener = (event: Event) => events.push(event as CustomEvent);
    window.addEventListener(ADMIN_SESSION_UNAUTHORIZED_EVENT, listener);

    await expect(transport.get('/api/v1/admin/auth/me', { token: 'expired-human-token' })).rejects.toThrow(ApiHttpError);
    await expect(transport.post('/api/v1/admin/auth/login/challenges', {})).rejects.toThrow(ApiHttpError);

    window.removeEventListener(ADMIN_SESSION_UNAUTHORIZED_EVENT, listener);
    expect(events).toHaveLength(1);
    expect(events[0].detail).toEqual({ rejectedToken: 'expired-human-token' });
  });

  it('完整八欄 nested detail.error 應嚴格解碼、傳遞 login code 並保留 raw payload', async () => {
    const payload = {
      detail: {
        error: {
          ...VALID_GLOBAL_TYPED_ERROR_PAYLOAD.detail.error,
          code: 'login_rate_limited',
          message: '登入嘗試過於頻繁，請稍後再試',
          retryable: true,
          current_version: 4,
        },
      },
    };
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 429,
      statusText: 'Too Many Requests',
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => payload,
    });

    try {
      await transport.post('/api/v1/admin/auth/login/challenges');
      expect.unreachable('應拋出 ApiHttpError');
    } catch (err) {
      expect(err).toBeInstanceOf(ApiHttpError);
      const httpErr = err as ApiHttpError;
      expect(httpErr.status).toBe(429);
      expect(httpErr.code).toBe('login_rate_limited');
      expect(httpErr.message).toBe('登入嘗試過於頻繁，請稍後再試');
      expect(httpErr.retryable).toBe(true);
      expect(httpErr.raw).toBe(payload);
    }
  });

  it.each([
    {
      name: 'nested extra field',
      mutate: (error: typeof VALID_GLOBAL_TYPED_ERROR_PAYLOAD.detail.error) => ({
        ...error,
        unexpected: 'drift',
      }),
    },
    {
      name: 'nested missing required field',
      mutate: (error: typeof VALID_GLOBAL_TYPED_ERROR_PAYLOAD.detail.error) => {
        const { domain_blockers: _domainBlockers, ...withoutRequired } = error;
        return withoutRequired;
      },
    },
    {
      name: 'nested wrong primitive',
      mutate: (error: typeof VALID_GLOBAL_TYPED_ERROR_PAYLOAD.detail.error) => ({
        ...error,
        retryable: 'true',
      }),
    },
    {
      name: 'nested forbidden null',
      mutate: (error: typeof VALID_GLOBAL_TYPED_ERROR_PAYLOAD.detail.error) => ({
        ...error,
        message: null,
      }),
    },
    {
      name: 'wrapper extra field',
      mutate: (error: typeof VALID_GLOBAL_TYPED_ERROR_PAYLOAD.detail.error) => ({
        ...error,
        __wrapperExtra: true,
      }),
    },
  ])('malformed $name nested envelope 應退回 HTTP status 並保留 raw', async ({ mutate, name }) => {
    const malformedError = mutate(VALID_GLOBAL_TYPED_ERROR_PAYLOAD.detail.error);
    const payload = name === 'wrapper extra field'
      ? {
          detail: {
            error: VALID_GLOBAL_TYPED_ERROR_PAYLOAD.detail.error,
            extra: true,
            code: 'legacy_must_not_override_status',
            message: 'legacy message must not pass through',
            retryable: true,
          },
        }
      : { detail: { error: malformedError } };
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 409,
      statusText: 'Conflict',
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => payload,
    });

    try {
      await transport.get('/api/v1/orders/CASE-001');
      expect.unreachable('應拋出 ApiHttpError');
    } catch (err) {
      const httpErr = err as ApiHttpError;
      expect(httpErr.status).toBe(409);
      expect(httpErr.code).toBe('HTTP_409');
      expect(httpErr.message).toBe('Conflict');
      expect(httpErr.retryable).toBe(false);
      expect(httpErr.raw).toBe(payload);
    }
  });

  it('current_version 為明確 nullable 時仍應接受完整 nested envelope', async () => {
    const payload = VALID_GLOBAL_TYPED_ERROR_PAYLOAD;
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 409,
      statusText: 'Conflict',
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => payload,
    });

    await expect(transport.get('/api/v1/orders/CASE-001')).rejects.toMatchObject({
      status: 409,
      code: 'challenge_expired',
      retryable: false,
      raw: payload,
    });
  });

  it('當接收到 HTTP 403 權限不足時應拋出 ApiHttpError', async () => {
    const mockResponse = {
      ok: false,
      status: 403,
      statusText: 'Forbidden',
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({
        detail: '缺少必要能力：system.administration',
      }),
    };

    globalThis.fetch = vi.fn().mockResolvedValue(mockResponse);

    try {
      await transport.get('/api/v1/system/status/performance-snapshot');
    } catch (err) {
      const httpErr = err as ApiHttpError;
      expect(httpErr.status).toBe(403);
      expect(httpErr.message).toBe('缺少必要能力：system.administration');
    }
  });

  it('當接收到 HTTP 503 時應正確標記為 retryable = true', async () => {
    const mockResponse = {
      ok: false,
      status: 503,
      statusText: 'Service Unavailable',
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({
        detail: {
          code: 'admin_session_storage_unavailable',
          message: '資料庫維護中',
          retryable: true,
        },
      }),
    };

    globalThis.fetch = vi.fn().mockResolvedValue(mockResponse);

    try {
      await transport.get('/api/v1/admin/auth/me');
    } catch (err) {
      const httpErr = err as ApiHttpError;
      expect(httpErr.status).toBe(503);
      expect(httpErr.retryable).toBe(true);
      expect(httpErr.message).toBe('資料庫維護中');
    }
  });

  it('當接收到 FastAPI 422 驗證錯誤時應解構欄位錯誤訊息', async () => {
    const mockResponse = {
      ok: false,
      status: 422,
      statusText: 'Unprocessable Entity',
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({
        detail: [
          { loc: ['body', 'username'], msg: 'field required' },
          { loc: ['body', 'password'], msg: 'field required' },
        ],
      }),
    };

    globalThis.fetch = vi.fn().mockResolvedValue(mockResponse);

    try {
      await transport.post('/api/v1/admin/auth/login', {});
    } catch (err) {
      const httpErr = err as ApiHttpError;
      expect(httpErr.status).toBe(422);
      expect(httpErr.code).toBe('VALIDATION_ERROR');
      expect(httpErr.message).toContain('body.username: field required');
      expect(httpErr.message).toContain('body.password: field required');
    }
  });

  it('請求逾時應拋出 ApiTimeoutError', async () => {
    globalThis.fetch = vi.fn().mockImplementation((_url, options) => {
      return new Promise((_resolve, reject) => {
        const signal = options.signal as AbortSignal;
        signal.addEventListener('abort', () => {
          const err = new Error('The operation was aborted');
          err.name = 'AbortError';
          reject(err);
        });
      });
    });

    await expect(
      transport.get('/api/v1/slow-endpoint', { timeoutMs: 50 })
    ).rejects.toThrow(ApiTimeoutError);
  });

  it('外部主動中斷請求時應拋出 ApiAbortError', async () => {
    const controller = new AbortController();

    globalThis.fetch = vi.fn().mockImplementation((_url, options) => {
      return new Promise((_resolve, reject) => {
        const signal = options.signal as AbortSignal;
        signal.addEventListener('abort', () => {
          const err = new Error('The user aborted a request.');
          err.name = 'AbortError';
          reject(err);
        });
      });
    });

    const promise = transport.get('/api/v1/endpoint', {
      signal: controller.signal,
      timeoutMs: 5000,
    });

    controller.abort();

    await expect(promise).rejects.toThrow(ApiAbortError);
  });

  it('網路中斷或 DNS 解析失敗應拋出 ApiNetworkError', async () => {
    globalThis.fetch = vi.fn().mockRejectedValue(new TypeError('Failed to fetch'));

    await expect(transport.get('/api/v1/endpoint')).rejects.toThrow(ApiNetworkError);
  });

  it('應支援 PUT 與 DELETE 輔助方法', async () => {
    const mockResponse = {
      ok: true,
      status: 200,
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({ success: true }),
    };
    globalThis.fetch = vi.fn().mockResolvedValue(mockResponse);

    await transport.put('/api/v1/item/1', { title: 'updated' });
    expect(globalThis.fetch).toHaveBeenCalledWith(
      '/api/v1/item/1',
      expect.objectContaining({ method: 'PUT' })
    );

    await transport.delete('/api/v1/item/1');
    expect(globalThis.fetch).toHaveBeenCalledWith(
      '/api/v1/item/1',
      expect.objectContaining({ method: 'DELETE' })
    );
  });

  it('FormData 上傳預設使用較長逾時預算，JSON 維持 10 秒，timeoutMs=0 不逾時', async () => {
    vi.useFakeTimers();
    try {
      globalThis.fetch = vi.fn().mockImplementation((_url, options) => {
        return new Promise((_resolve, reject) => {
          const signal = options.signal as AbortSignal;
          signal.addEventListener('abort', () => {
            const err = new Error('The operation was aborted');
            err.name = 'AbortError';
            reject(err);
          });
        });
      });

      const jsonPromise = transport.post('/api/v1/json', { hello: 'world' });
      const jsonRejection = expect(jsonPromise).rejects.toThrow(ApiTimeoutError);
      const form = new FormData();
      form.set('file', new File(['abc'], 'a.pdf', { type: 'application/pdf' }));
      const formPromise = transport.post('/api/v1/upload', form);
      const infinitePromise = transport.post('/api/v1/upload', form, { timeoutMs: 0 });

      let formSettled = false;
      void formPromise.catch(() => { formSettled = true; });
      let infiniteSettled = false;
      void infinitePromise.catch(() => { infiniteSettled = true; });

      await vi.advanceTimersByTimeAsync(10000);
      await jsonRejection;
      expect(formSettled).toBe(false);
      expect(infiniteSettled).toBe(false);

      const formRejection = expect(formPromise).rejects.toThrow(ApiTimeoutError);
      await vi.advanceTimersByTimeAsync(UPLOAD_TIMEOUT_MS - 10000);
      await formRejection;
      expect(infiniteSettled).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });
});
