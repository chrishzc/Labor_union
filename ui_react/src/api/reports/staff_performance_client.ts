/** Strict, authenticated transport for staff performance and its XLSX export. */
import { z } from 'zod';
import { sessionClient } from '../auth/session_client';
import { transport } from '../shared/transport';
import { applicationFetch } from '../shared/application_fetch';
import { ApiDecodeError, ApiHttpError, ApiNetworkError, ApiTimeoutError, formatMutationErrorDetails, parseGlobalTypedError } from '../shared/typed_errors';

const count = z.number().int().nonnegative();
const date = z.iso.date();
const sourceMetrics = { case_count: count, service_hours: z.number().nonnegative(), total_amount_ntd: count };
const sourceTotals = z.strictObject(sourceMetrics);
const totals = z.strictObject({ ...sourceMetrics, formal: sourceTotals, historical_estimate: sourceTotals,
  missing_amount_case_count: count, missing_hours_case_count: count, pending_opening_case_count: count });
const dataSource = z.enum(['formal', 'historical_estimate']);
const identity = { staff_id: z.number().int().positive(), union_no: z.string().nullable(), staff_name: z.string() };
const trend = z.strictObject({ start_date: date, end_date: date, label: z.string(), totals });
const row = z.strictObject({ ...identity, totals, previous_totals: totals,
  cases: z.array(z.strictObject({ case_no: z.string(), service_start: date.nullable(), service_end: date.nullable(),
    work_days: count, service_hours: z.number().nonnegative().nullable(), total_amount_ntd: count.nullable(),
    actual_start_date: date.nullable(), primary_staff_id: z.number().int().positive().nullable(), data_source: dataSource,
    recognized_case_count: z.number().int().min(0).max(1).nullable(), recognized_amount_ntd: count.nullable() })), trend: z.array(trend) });
export const StaffPerformanceSchema = z.strictObject({
  schema_version: z.literal('staff-performance.v3'), period: z.enum(['month', 'quarter', 'year']),
  year: z.number().int(), month: z.number().int().nullable(), quarter: z.number().int().nullable(),
  start_date: date, end_date: date, through_date: date, previous_start_date: date, previous_end_date: date,
  generated_at: z.iso.datetime({ offset: true }), selected_staff_id: z.number().int().positive().nullable(),
  available_years: z.array(z.number().int()), staff_options: z.array(z.strictObject(identity)),
  service_staff_count: count, excluded_anomaly_count: count, totals, rows: z.array(row), trend: z.array(trend),
});
const response = z.strictObject({ success: z.literal(true), message: z.string(), data: StaffPerformanceSchema, error: z.null().optional() });
export type StaffPerformanceReport = z.infer<typeof StaffPerformanceSchema>;
export type StaffPerformanceRow = StaffPerformanceReport['rows'][number];
export type PerformanceMetric = 'case_count' | 'service_hours' | 'total_amount_ntd';
export type PerformanceFilters = { year: number; period: 'month' | 'quarter' | 'year'; month?: number; quarter?: number; staff_id?: number };

function params(filters: PerformanceFilters) {
  return { year: filters.year, period: filters.period,
    ...(filters.period === 'month' ? { month: filters.month } : {}),
    ...(filters.period === 'quarter' ? { quarter: filters.quarter } : {}),
    ...(filters.staff_id ? { staff_id: filters.staff_id } : {}) };
}

export function formatStaffPerformanceError(error: unknown, operation: 'query' | 'export'): string {
  const label = operation === 'query' ? '查詢' : '匯出';
  const authMessage = error instanceof ApiHttpError
    ? error.status === 401 ? '請先登入，再查詢或匯出月嫂表現分析。'
      : error.status === 403 ? '目前帳號沒有使用月嫂表現分析的權限。' : null
    : null;
  if (error instanceof ApiHttpError && error.typedError) {
    const failure = error.typedError;
    return formatMutationErrorDetails({
      message: authMessage ? `${authMessage} ${failure.message}` : failure.message,
      code: failure.code,
      fieldErrors: failure.field_errors,
      domainBlockers: failure.domain_blockers,
      correlationId: failure.correlation_id,
    }, { includeCorrelationId: true });
  }
  if (authMessage) return authMessage;
  if (error instanceof ApiHttpError) return `月嫂表現分析${label}失敗（HTTP ${error.status}），請重試。`;
  if (error instanceof ApiDecodeError) return `月嫂表現分析${label}的回應格式異常，請通知維護人員。`;
  if (error instanceof ApiTimeoutError) return `月嫂表現分析${label}逾時，請重試。`;
  if (error instanceof ApiNetworkError) return `月嫂表現分析${label}連線失敗，請確認網路後重試。`;
  return operation === 'query' ? '暫時無法讀取月嫂表現分析。請按「重新查詢」。' : '月嫂表現分析匯出失敗。請核對所選期間，再按「匯出 XLSX」重試。';
}

export const staffPerformanceClient = {
  async query(filters: PerformanceFilters, signal?: AbortSignal): Promise<StaffPerformanceReport> {
    const token = sessionClient.getToken();
    if (!token) throw new ApiHttpError(401, 'staff_performance_session_required', '請先登入。');
    const raw = await transport.get<unknown>('/api/v1/operations-reports/staff-performance', { params: params(filters), token, signal, cache: 'no-store' });
    const decoded = response.safeParse(raw);
    if (!decoded.success) throw new ApiDecodeError('月嫂表現分析回應格式不正確。');
    const data = decoded.data.data;
    if (data.year !== filters.year || data.period !== filters.period || data.selected_staff_id !== (filters.staff_id ?? null)
      || data.month !== (filters.period === 'month' ? filters.month : null)
      || data.quarter !== (filters.period === 'quarter' ? filters.quarter : null)) throw new ApiDecodeError('分析結果與目前篩選不一致，請重新查詢。');
    return data;
  },
  async download(filters: PerformanceFilters, sortBy: PerformanceMetric, signal?: AbortSignal) {
    const token = sessionClient.getToken();
    if (!token) throw new ApiHttpError(401, 'staff_performance_session_required', '請先登入。');
    const query = new URLSearchParams(Object.entries({ ...params(filters), sort_by: sortBy }).filter(([, v]) => v !== undefined).map(([k, v]) => [k, String(v)]));
    let result: Response;
    try {
      result = await applicationFetch(`/api/v1/operations-reports/staff-performance/export?${query}`, { headers: { Authorization: `Bearer ${token}` }, signal });
    } catch (error) {
      throw new ApiNetworkError('月嫂表現分析匯出連線失敗。', error);
    }
    if (!result.ok) {
      const raw: unknown = await result.json().catch(() => null);
      const typed = parseGlobalTypedError(raw);
      throw new ApiHttpError(result.status, typed?.code ?? `HTTP_${result.status}`, typed?.message ?? '月嫂表現分析匯出失敗，請重試。', typed?.retryable, raw, typed);
    }
    if (!result.headers.get('content-type')?.includes('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
      || result.headers.get('X-Staff-Performance-Version') !== 'staff-performance.v3') throw new ApiDecodeError('匯出檔案格式不正確。');
    const blob = await result.blob().catch((error: unknown) => { throw new ApiNetworkError('月嫂表現分析匯出下載中斷。', error); });
    if (!blob.size) throw new ApiDecodeError('匯出檔案為空。');
    return { blob, filename: `staff-performance-${filters.year}-${filters.period}.xlsx` };
  },
};
