/**
 * File: weekly_operations_report_client.test.ts
 * Description: 驗證營運週報 GET、週一起日、strict 解碼、aggregate、canonical PII 與完整 XLSX 匯出邊界。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { sessionClient } from '../api/auth/session_client';
import { adaptWeeklyOperationsReport } from '../adapters/reports/weekly_operations_report_adapter';
import { weeklyOperationsReportExportClient } from '../api/reports/weekly_operations_report_export_client';
import { weeklyReportMetricsClient } from '../api/reports/weekly_report_metrics_client';
import { WeeklyOperationsSubsidyRowSchema } from '../api/reports/weekly_operations_report_schemas';
import { SubsidyReportRowSchema } from '../api/reports/subsidy_report_query_schemas';
import {
  weeklyOperationsReportQueryClient,
  validateOperationsReportDateRange,
  caseStatisticsQueryClient,
} from '../api/reports/weekly_operations_report_query_client';
import {
  WEEKLY_OPERATIONS_REPORT,
  WEEKLY_OPERATIONS_RESPONSE,
} from './fixtures/reports/weekly_operations_report_contract_fixtures';

it('accepts terminal unserved zero subsidy in weekly statistics only', () => {
  const baseline = WEEKLY_OPERATIONS_REPORT.subsidy_partitions[0].rows[0];
  const row = {
    ...baseline, reconciliation_status: '結案',
    subsidy_hours: '0', subsidy_days: '0.00', service_days: 0, subsidy_amount_ntd: 0, unit_price_ntd: 0,
  };
  const accepted = WeeklyOperationsSubsidyRowSchema.parse(row);
  const view = adaptWeeklyOperationsReport({
    ...WEEKLY_OPERATIONS_REPORT,
    subsidy_partitions: WEEKLY_OPERATIONS_REPORT.subsidy_partitions.map((partition, index) => index === 0
      ? { ...partition, rows: [accepted] }
      : partition),
  });
  expect(view.subsidy.partitions[0].rows[0].reconciliationStatus).toBe('結案');
  expect(accepted.reconciliation_status).toBe('結案');
  expect(WeeklyOperationsSubsidyRowSchema.safeParse({ ...row, reconciliation_status: '成立後未服務' }).success).toBe(true);
  expect(WeeklyOperationsSubsidyRowSchema.safeParse({ ...row, reconciliation_status: '' }).success).toBe(true);
  expect(WeeklyOperationsSubsidyRowSchema.safeParse({ ...row, subsidy_amount_ntd: 300 }).success).toBe(false);
  expect(SubsidyReportRowSchema.shape.subsidy_hours.safeParse(row.subsidy_hours).success).toBe(false);
});

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } });
}

describe('weekly operations report clients', () => {
  beforeEach(() => {
    sessionClient.setSession('weekly-report-token', {
      id: 9,
      username: 'weekly-reports',
      display_name: '週報驗證員',
      role: 'admin',
    });
  });

  afterEach(() => {
    sessionClient.clearSession();
    vi.restoreAllMocks();
  });

  it('案件統計以 authenticated 單一 GET 傳入期間，保留真零值並拒絕錯誤總數／期間／歷史分欄', async () => {
    const data = {
      year: 2026, quarter: 2, month: 4, start_date: '2026-04-01', end_date: '2026-04-30',
      case_category: 'subsidy', timezone: 'Asia/Taipei', available_years: [2026, 2025], annual_application_count: 12,
      generated_at: '2026-10-13T12:00:00+08:00',
      summary: {
        application_count: 4, general_eligible_count: 1, general_ineligible_count: 0,
        subsidized_eligible_count: 3, subsidized_ineligible_count: 0,
        indigenous_eligible_count: 0, indigenous_ineligible_count: 0,
        order_established_count: 4, negotiating_count: 0, cancelled_count: 0, review_rejected_count: 0,
        order_status_counts: { '待補件': 0, '洽談中': 0, '訂單成立': 0, '服務中': 1, '訂單完成': 3, '訂單取消': 0 },
        unclassified_qualification_count: 0, other_status_count: 0,
      },
    };
    const response = (value: unknown) => jsonResponse({ success: true, message: 'ok', error: null, data: value });
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(response(data));
    const result = await caseStatisticsQueryClient.query(2026, 2, 4);
    expect(result.summary.general_ineligible_count).toBe(0);
    expect(fetchMock.mock.calls[0][0]).toBe('/api/v1/operations-reports/case-statistics?year=2026&quarter=2&month=4&case_category=subsidy');
    expect(new Headers(fetchMock.mock.calls[0][1]?.headers).get('Authorization')).toBe('Bearer weekly-report-token');
    fetchMock.mockResolvedValueOnce(response({ ...data, summary: { ...data.summary, application_count: 5 } }));
    await expect(caseStatisticsQueryClient.query(2026, 2, 4)).rejects.toThrow('案件統計合計不一致');
    fetchMock.mockResolvedValueOnce(response({ ...data, month: 5 }));
    await expect(caseStatisticsQueryClient.query(2026, 2, 4)).rejects.toThrow('案件統計期間與篩選不一致');
    fetchMock.mockResolvedValueOnce(response({ ...data, summary: { ...data.summary, order_status_counts: { ...data.summary.order_status_counts, '歷史訂單－服務完成': 3 } } }));
    await expect(caseStatisticsQueryClient.query(2026, 2, 4)).rejects.toThrow('案件統計回應結構異常');
    fetchMock.mockResolvedValueOnce(response({ ...data, summary: {
      ...data.summary, general_eligible_count: 0, general_ineligible_count: null,
      subsidized_ineligible_count: null, indigenous_ineligible_count: null, unclassified_qualification_count: 1,
    } }));
    const unknown = await caseStatisticsQueryClient.query(2026, 2, 4);
    expect(unknown.summary.general_ineligible_count).toBeNull();
    expect(unknown.summary.subsidized_ineligible_count).toBeNull();
    sessionClient.clearSession();
    const requestCount = fetchMock.mock.calls.length;
    await expect(caseStatisticsQueryClient.query(2026, 2, 4)).rejects.toThrow('請先登入');
    expect(fetchMock).toHaveBeenCalledTimes(requestCount);
  });

  it('接受 25 欄三軌與獨立 indigenous 補助分區 strict 解碼', async () => {
    const indigenousReport = structuredClone(WEEKLY_OPERATIONS_REPORT);
    indigenousReport.summary = {
      ...indigenousReport.summary,
      indigenous_eligible_count: 1,
      indigenous_ineligible_count: null,
    };
    indigenousReport.case_rows = [
      ...indigenousReport.case_rows,
      {
        ...indigenousReport.case_rows[0],
        case_no: 'CASE-WEEK-IND',
        serial_number: 103,
        identity_status: '原住民',
        review_result: 'indigenous_eligible',
        general_eligible: 0,
        indigenous_eligible: 1,
      },
    ];
    indigenousReport.summary.application_count = 3;
    indigenousReport.summary.order_established_count = 2;
    indigenousReport.subsidy_partitions[2] = {
      citizen_kind: 'indigenous',
      row_count: 1,
      total_amount_ntd: 28000,
      rows: [{
        ...indigenousReport.subsidy_partitions[0].rows[0],
        case_no: 'CASE-WEEK-IND',
        eligibility: '原住民',
        subsidy_hours: '80',
        subsidy_days: '10',
        subsidy_amount_ntd: 28000,
        unit_price_ntd: 350,
      }],
    };
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(jsonResponse({
      ...WEEKLY_OPERATIONS_RESPONSE,
      data: indigenousReport,
    }));
    const decoded = await weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26');
    expect(decoded.summary.indigenous_eligible_count).toBe(1);
    expect(decoded.subsidy_partitions[2]?.citizen_kind).toBe('indigenous');
    expect(decoded.subsidy_partitions[2]?.total_amount_ntd).toBe(28000);
  });

  it('以 fresh bearer 執行單一週報 GET 並接受 strict 三分頁 view', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse(WEEKLY_OPERATIONS_RESPONSE));
    const report = await weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0]?.[0]).toBe('/api/v1/operations-reports/weekly?start_date=2026-08-20&end_date=2026-08-26&schema_version=operations-report.v5');
    expect(fetchMock.mock.calls[0]?.[1]?.method).toBe('GET');
    expect(new Headers(fetchMock.mock.calls[0]?.[1]?.headers).get('Authorization')).toBe('Bearer weekly-report-token');
    expect(report.case_rows).toHaveLength(2);
    expect(report.service_rows[0]?.service_hours_per_day).toBe(8);
    expect(report.service_rows[0]?.weekly_hours).toBe(40);
  });

  it.each([
    { weeklyHours: 39, message: '服務工時 aggregate 不一致' },
    { weeklyHours: null, message: '服務工時缺值狀態不一致' },
  ])('每日時數為 8 時拒絕週工時 $weeklyHours', async ({ weeklyHours, message }) => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(jsonResponse({
      ...WEEKLY_OPERATIONS_RESPONSE,
      data: {
        ...WEEKLY_OPERATIONS_REPORT,
        service_rows: [{
          ...WEEKLY_OPERATIONS_REPORT.service_rows[0],
          weekly_hours: weeklyHours,
        }],
      },
    }));

    await expect(weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26')).rejects.toMatchObject({
      code: 'WEEKLY_REPORT_AGGREGATE_MISMATCH',
      message: expect.stringContaining(message),
    });
  });

  it('服務時數與週工時皆缺值時保留原有資料品質代碼', async () => {
    const serviceRow = {
      ...WEEKLY_OPERATIONS_REPORT.service_rows[0],
      service_hours_per_day: null,
      weekly_hours: null,
      data_quality_codes: ['service_hours_per_day_missing'],
    };
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(jsonResponse({
      ...WEEKLY_OPERATIONS_RESPONSE,
      data: { ...WEEKLY_OPERATIONS_REPORT, service_rows: [serviceRow] },
    }));

    const report = await weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26');
    expect(report.service_rows).toEqual([serviceRow]);
  });

  it('無效日期範圍於 network 前 fail closed', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch');
    await expect(weeklyOperationsReportQueryClient.query('2026-08-26', '2026-08-20')).rejects.toThrow('起日');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('接受跨月與跨年日期範圍', () => {
    expect(() => validateOperationsReportDateRange('2026-09-14', '2026-10-22')).not.toThrow();
    expect(() => validateOperationsReportDateRange('2026-12-31', '2027-01-02')).not.toThrow();
  });

  it('接受 canonical 原始姓名，仍拒絕 aggregate 漂移與 unknown 欄位', async () => {
    vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(jsonResponse({
        ...WEEKLY_OPERATIONS_RESPONSE,
        data: { ...WEEKLY_OPERATIONS_REPORT, summary: { ...WEEKLY_OPERATIONS_REPORT.summary, application_count: 99 } },
      }))
      .mockResolvedValueOnce(jsonResponse({
        ...WEEKLY_OPERATIONS_RESPONSE,
        data: {
          ...WEEKLY_OPERATIONS_REPORT,
          case_rows: [{ ...WEEKLY_OPERATIONS_REPORT.case_rows[0], applicant_name: '王小明' }, WEEKLY_OPERATIONS_REPORT.case_rows[1]],
          subsidy_partitions: WEEKLY_OPERATIONS_REPORT.subsidy_partitions.map((partition, index) => index === 0 ? {
            ...partition,
            rows: partition.rows.map((row, rowIndex) => rowIndex === 0 ? { ...row, address: '新竹市東區中央路281巷20-1號2樓' } : row),
          } : partition),
        },
      }))
      .mockResolvedValueOnce(jsonResponse({
        ...WEEKLY_OPERATIONS_RESPONSE,
        data: { ...WEEKLY_OPERATIONS_REPORT, browser_calculated_value: 1 },
      }));

    await expect(weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26')).rejects.toThrow('aggregate');
    await expect(weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26')).resolves.toBeDefined();
    await expect(weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26')).rejects.toThrow('結構異常');
  });

  it('下載同一週界的完整 XLSX 並保留後端檔名', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(new Uint8Array([80, 75, 3, 4]), {
      status: 200,
      headers: {
        'content-type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        'X-Operations-Report-Version': 'operations-report.v4',
        'content-disposition': 'attachment; filename="operations-report-2026-08-20-2026-08-26.xlsx"',
      },
    }));
    const artifact = await weeklyOperationsReportExportClient.download('2026-08-20', '2026-08-26');
    expect(fetchMock.mock.calls[0]?.[0]).toBe('/api/v1/operations-reports/weekly/export?start_date=2026-08-20&end_date=2026-08-26');
    expect(artifact.filename).toBe('operations-report-2026-08-20-2026-08-26.xlsx');
    expect(artifact.blob.size).toBeGreaterThan(0);
  });

  it('查詢與儲存跨週的週指標，保留未登錄與實際零值差異', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(jsonResponse({
        success: true,
        message: 'ok',
        data: WEEKLY_OPERATIONS_REPORT.weekly_metrics,
        error: null,
      }))
      .mockResolvedValueOnce(jsonResponse({
        success: true,
        message: 'ok',
        data: WEEKLY_OPERATIONS_REPORT.weekly_metrics[1],
        error: null,
      }));

    const metrics = await weeklyReportMetricsClient.list('2026-08-20', '2026-08-26');
    expect(metrics).toHaveLength(2);
    expect(metrics[1]?.promotion_count).toBeNull();
    expect(metrics[1]?.inquiry_count).toBe(0);

    await weeklyReportMetricsClient.save('2026-08-24', { promotion_count: null, inquiry_count: 0 });
    expect(fetchMock.mock.calls[1]?.[0]).toBe('/api/v1/operations-reports/weekly/metrics/2026-08-24');
    expect(fetchMock.mock.calls[1]?.[1]?.body).toBe(JSON.stringify({ promotion_count: null, inquiry_count: 0 }));
  });

  it('結案週允許 period_end_date 落在該週週一至週日之間，未結案週或超界仍拒絕', async () => {
    const baseRow = WEEKLY_OPERATIONS_REPORT.service_rows[0];
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(jsonResponse({
      ...WEEKLY_OPERATIONS_RESPONSE,
      data: {
        ...WEEKLY_OPERATIONS_REPORT,
        service_rows: [{
          ...baseRow,
          completed: true,
          period_start_date: '2026-11-30',
          period_end_date: '2026-12-04',
        }],
      },
    }));
    const valid = await weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26');
    expect(valid.service_rows[0]?.period_end_date).toBe('2026-12-04');

    for (const badPeriod of [
      { completed: false, period_start_date: '2026-11-30', period_end_date: '2026-12-04' },
      { completed: true, period_start_date: '2026-11-30', period_end_date: '2026-11-29' },
      { completed: true, period_start_date: '2026-11-30', period_end_date: '2026-12-07' },
    ]) {
      vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(jsonResponse({
        ...WEEKLY_OPERATIONS_RESPONSE,
        data: {
          ...WEEKLY_OPERATIONS_REPORT,
          service_rows: [{ ...baseRow, ...badPeriod }],
        },
      }));
      await expect(weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26')).rejects.toMatchObject({
        code: 'WEEKLY_REPORT_PERIOD_MISMATCH',
        message: '服務工時列不是星期一至星期日。',
      });
    }
  });
});

function legacyResponse() {
  const data: Record<string, unknown> = { ...WEEKLY_OPERATIONS_REPORT, schema_version: 'operations-report.v3' };
  delete data.annual_totals;
  delete data.monthly_subtotals;
  return { ...WEEKLY_OPERATIONS_RESPONSE, data };
}

describe('weekly report API version compatibility', () => {
  beforeEach(() => {
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('fixture-session');
  });
  afterEach(() => vi.restoreAllMocks());

  it('舊 API 回 v3 時保留原資料，不補統計、不重試或再打另一個 endpoint', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse(legacyResponse()));
    const report = await weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26');
    expect(report.schema_version).toBe('operations-report.v3');
    expect(report.case_rows).toEqual(WEEKLY_OPERATIONS_REPORT.case_rows);
    expect(report).not.toHaveProperty('annual_totals');
    expect(report).not.toHaveProperty('monthly_subtotals');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it.each(['annual_totals', 'monthly_subtotals'])('v4 缺少 %s 仍拒絕，不偽裝成舊版', async (field) => {
    const data: Record<string, unknown> = { ...WEEKLY_OPERATIONS_REPORT };
    delete data[field];
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(jsonResponse({ ...WEEKLY_OPERATIONS_RESPONSE, data }));
    await expect(weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26')).rejects.toThrow('結構異常');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('拒絕混合欄位與未知版本', async () => {
    const legacy = legacyResponse();
    vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(jsonResponse({ ...legacy, data: { ...legacy.data, annual_totals: [] } }))
      .mockResolvedValueOnce(jsonResponse({ ...legacy, data: { ...legacy.data, schema_version: 'operations-report.v6' } }));
    await expect(weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26')).rejects.toThrow('結構異常');
    await expect(weeklyOperationsReportQueryClient.query('2026-08-20', '2026-08-26')).rejects.toThrow('結構異常');
  });

  it.each([null, 'operations-report.v3'])('匯出版本 %s 不得當作新版 XLSX', async (version) => {
    const headers: Record<string, string> = { 'content-type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' };
    if (version !== null) headers['X-Operations-Report-Version'] = version;
    const response = new Response(new Uint8Array([80, 75, 3, 4]), { status: 200, headers });
    const readBlob = vi.spyOn(response, 'blob');
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(response);
    await expect(weeklyOperationsReportExportClient.download('2026-08-20', '2026-08-26')).rejects.toMatchObject({
      code: 'WEEKLY_REPORT_EXPORT_VERSION_MISMATCH', retryable: false,
    });
    expect(readBlob).not.toHaveBeenCalled();
  });
});
