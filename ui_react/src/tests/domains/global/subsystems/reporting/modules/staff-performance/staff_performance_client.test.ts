import { beforeEach, describe, expect, it, vi } from 'vitest';
import { formatStaffPerformanceError, staffPerformanceClient } from '../../../../../../../api/reports/staff_performance_client';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { ApiHttpError } from '../../../../../../../api/shared/typed_errors';
import { transport } from '../../../../../../../api/shared/transport';
import { performanceFixture } from './staff_performance_fixture';

const filters = { year: 2026, period: 'month' as const, month: 11 };
beforeEach(() => {
  vi.restoreAllMocks();
  vi.spyOn(sessionClient, 'getToken').mockReturnValue('synthetic-session');
  vi.spyOn(transport, 'get').mockResolvedValue({ success: true, message: 'Success', error: null, data: performanceFixture(filters) });
});

describe('staff performance strict transport', () => {
  it('sends authenticated bounded period parameters and decodes the report', async () => {
    const report = await staffPerformanceClient.query(filters);
    expect(report.totals.total_amount_ntd).toBe(99000);
    expect(transport.get).toHaveBeenCalledWith('/api/v1/operations-reports/staff-performance', expect.objectContaining({ params: filters, token: 'synthetic-session', cache: 'no-store' }));
  });
  it('rejects wrong versions and a mismatched request period', async () => {
    vi.mocked(transport.get).mockResolvedValueOnce({ success: true, message: 'Success', data: { ...performanceFixture(filters), schema_version: 'staff-performance.v2' } });
    await expect(staffPerformanceClient.query(filters)).rejects.toThrow('格式');
    vi.mocked(transport.get).mockResolvedValueOnce({ success: true, message: 'Success', data: { ...performanceFixture(filters), selected_staff_id: 9 } });
    await expect(staffPerformanceClient.query(filters)).rejects.toThrow('篩選不一致');
  });
  it('rejects unknown source values and missing source totals', async () => {
    const data = performanceFixture(filters);
    const row = data.rows[0];
    vi.mocked(transport.get).mockResolvedValueOnce({ success: true, message: 'Success',
      data: { ...data, rows: [{ ...row, cases: [{ ...row.cases[0], data_source: 'unknown' }] }] } });
    await expect(staffPerformanceClient.query(filters)).rejects.toThrow('格式');
    vi.mocked(transport.get).mockResolvedValueOnce({ success: true, message: 'Success',
      data: { ...data, totals: { ...data.totals, historical_estimate: undefined } } });
    await expect(staffPerformanceClient.query(filters)).rejects.toThrow('格式');
  });

  it('blocks unauthenticated query and download with a login message before making requests', async () => {
    vi.mocked(sessionClient.getToken).mockReturnValue(null);
    const fetch = vi.spyOn(globalThis, 'fetch');
    for (const [operation, action] of [
      ['query', staffPerformanceClient.query(filters)],
      ['export', staffPerformanceClient.download(filters, 'service_hours')],
    ] as const) {
      const error: unknown = await action.catch((failure: unknown) => failure);
      expect(error).toMatchObject({ status: 401 });
      expect(formatStaffPerformanceError(error, operation)).toContain('請先登入');
    }
    expect(transport.get).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
  });
  it('distinguishes a rejected login from insufficient permissions', () => {
    expect(formatStaffPerformanceError(new ApiHttpError(401, 'HTTP_401', 'unauthorized'), 'query')).toContain('請先登入');
    expect(formatStaffPerformanceError(new ApiHttpError(403, 'HTTP_403', 'forbidden'), 'export')).toContain('沒有使用月嫂表現分析的權限');
  });
  it('refuses invalid export content', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('not an xlsx', { headers: { 'Content-Type': 'text/html' } }));
    await expect(staffPerformanceClient.download(filters, 'service_hours')).rejects.toThrow('格式');
  });
});
