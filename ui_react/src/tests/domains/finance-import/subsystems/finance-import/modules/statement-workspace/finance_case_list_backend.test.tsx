import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { financeAccountingClient, financeCaseListSchema, type FinanceCaseListPage } from '../../../../../../../api/finance_import/finance_accounting_client';
import { paymentOverdueReminderClient } from '../../../../../../../api/line_order_groups/payment_overdue_reminder_client';
import { FinanceCaseList } from '../../../../../../../components/FinanceCaseList';

function result(caseNos: string[], total: number, next: string | null, failures = 0): FinanceCaseListPage {
  return {
    total_count: total, next_cursor: next, unknown_timeline_count: 0, unresolved_accounting_count: failures, unresolved_accounting_case_nos: [],
    items: caseNos.map(case_no => ({
      order: {
        case_no, client_name: '同名客戶', order_status: '成立後未服務', staff_name: null,
        identity_status: '一般市民', start_date: null, end_date: null, actual_start_date: null,
        actual_end_date: null, service_days: null, total_employer_self_pay_payable: null,
      },
      accounting_read_failed: false,
      client_line_bound: false,
      client_line_name: null,
      accounting: {
        ongoing_completed: false, case_total_ntd: case_no.endsWith('021') ? 0 : 9007199254740993n,
        collection_progress: { stage: 'first', sources_complete: true, expected_ntd: 500,
          received_ntd: 100, remaining_ntd: 400, due_date: '2026-11-28' },
        accounting_pending_reasons: [],
        scheme_pending_reason: null,
        has_formal_obligations: true,
        historical_stages: false, full_subsidy: false, estimate_stage: null,
      },
    })),
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('original finance case list with the backend page', () => {
  it('filters at the server and shows case 21 without fetching individual accounting', async () => {
    const keys = Array.from({ length: 21 }, (_, index) => `CASE-${String(index + 1).padStart(3, '0')}`);
    const readPage = vi.spyOn(financeAccountingClient, 'queryCaseList').mockImplementation(async query => {
      if (query.query_text === 'CASE-021') return result(keys.slice(-1), 1, null);
      return query.after_case_no ? result(keys.slice(-1), 21, null) : result(keys.slice(0, 20), 21, keys[19]);
    });
    const singleCase = vi.spyOn(financeAccountingClient, 'query');
    const reminders = vi.spyOn(paymentOverdueReminderClient, 'cases').mockResolvedValue([]);
    render(<FinanceCaseList onCase={vi.fn()}/>);
    await screen.findByRole('button', { name: 'CASE-020' });
    expect(screen.queryByRole('button', { name: 'CASE-021' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '下一頁' }));
    const last = await screen.findByRole('button', { name: 'CASE-021' });
    const row = last.closest('tr');
    if (!row) throw new Error('case 21 is missing');
    expect(within(row).getByText('NT$ 0')).toBeVisible();
    expect(readPage).toHaveBeenLastCalledWith(expect.objectContaining({ after_case_no: 'CASE-020', page_size: 20 }), expect.any(AbortSignal));

    fireEvent.change(screen.getByPlaceholderText('案件編號、客戶、月嫂姓名或工會編號'), { target: { value: 'CASE-021' } });
    fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
    await screen.findByText(/搜尋範圍共 1 案/);
    expect(readPage).toHaveBeenLastCalledWith(expect.objectContaining({ query_text: 'CASE-021' }), expect.any(AbortSignal));
    expect(singleCase).not.toHaveBeenCalled();
    expect(reminders).not.toHaveBeenCalled();
  });

  it.each([
    { staff_name: null, recommended_staff_display_label: '甲月嫂、乙月嫂' },
    { staff_name: '甲月嫂、乙月嫂', staff_display_label: '甲月嫂、乙月嫂' },
  ])('shows all related caregivers in the case row (%j)', async (staffFields) => {
    const data = result(['CARE-001'], 1, null);
    Object.assign(data.items[0].order, staffFields);
    vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(data);
    render(<FinanceCaseList onCase={vi.fn()}/>);
    const open = await screen.findByRole('button', { name: 'CARE-001' });
    expect(within(open.closest('tr')!).getByText('甲月嫂、乙月嫂')).toBeVisible();
  });

  it('does not call confirmed split subsidy pending government settlement a customer arrear', async () => {
    const data = result(['CASE-045'], 1, null);
    const accounting = data.items[0].accounting!;
    accounting.case_total_ntd = 36000;
    accounting.collection_progress = {
      stage: 'scheme', sources_complete: true, customer_subsidy_cleared: true, expected_ntd: null,
      received_ntd: null, remaining_ntd: 0, due_date: null,
    };
    vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(data);
    render(<FinanceCaseList onCase={vi.fn()} />);
    const row = (await screen.findByRole('button', {name: 'CASE-045'})).closest('tr')!;
    expect(within(row).getByText('客戶自備款已結清')).toBeVisible();
    expect(within(row).getByText('待補助款核銷')).toBeVisible();
    expect(row).not.toHaveTextContent(/逾期|待收|待設定補助方案|可以銷帳/);
  });

  it.each(['settled', 'scheme'] as const)('不以已收齊客戶款覆蓋後端尚未結清的退款狀態（%s）', async stage => {
    const data = result(['OPEN-REFUND'], 1, null);
    const accounting = data.items[0].accounting!;
    accounting.ongoing_blocking_reasons = ['client_refund_pending'];
    accounting.case_total_ntd = 36000;
    accounting.customer_collection_and_plan_complete = true;
    accounting.collection_progress = {
      stage, sources_complete: true, expected_ntd: null,
      received_ntd: null, remaining_ntd: 0, due_date: null,
    };
    vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(financeCaseListSchema.parse(data));
    render(<FinanceCaseList onCase={vi.fn()} />);
    const row = within((await screen.findByRole('button', {name: 'OPEN-REFUND'})).closest('tr')!);
    expect(row.getByText('待完成帳務')).toBeVisible();
    expect(row.getByText('仍有客戶退款待出款。')).toBeVisible();
    expect(row.queryByText('已結清')).not.toBeInTheDocument();
    expect(row.queryByText('待設定補助方案')).not.toBeInTheDocument();
  });

  it('客戶收齊後仍呈現個別月嫂多付與未出款，不合併成結清', async () => {
    const data = result(['STAFF-MIXED'], 1, null);
    const accounting = data.items[0].accounting!;
    accounting.case_total_ntd = 19200;
    accounting.ongoing_blocking_reasons = ['staff_payroll_pending', 'staff_payroll_overpayment'];
    accounting.collection_progress = {
      stage: 'settled', sources_complete: true, expected_ntd: 19200,
      received_ntd: 19200, remaining_ntd: 0, due_date: null,
    };
    vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(financeCaseListSchema.parse(data));
    render(<FinanceCaseList onCase={vi.fn()} />);
    const row = within((await screen.findByRole('button', {name: 'STAFF-MIXED'})).closest('tr')!);
    expect(row.getByText('待完成帳務')).toBeVisible();
    expect(row.getByText(/仍有月嫂應付尚未結清.*月嫂已出款金額有差額/)).toBeVisible();
    expect(row.queryByText('已結清')).not.toBeInTheDocument();
  });

  it('顯示零補助案件結清與未繳期別，但仍呈現異常補助核對', async () => {
    const data = result(['ZERO-PAID', 'ZERO-UNPAID', 'ZERO-REVIEW'], 3, null);
    const [paid, unpaid, conflict] = data.items;
    for (const item of data.items) {
      item.order.identity_status = '非市民';
      item.accounting!.case_total_ntd = 500;
    }
    paid.accounting = {...paid.accounting!, ongoing_completed: true, collection_progress: {
      stage: 'settled', no_subsidy_required: true, sources_complete: true,
      expected_ntd: null, received_ntd: null, remaining_ntd: 0, due_date: null,
    }};
    unpaid.accounting!.collection_progress = {...unpaid.accounting!.collection_progress!, no_subsidy_required: true};
    conflict.accounting = {...conflict.accounting!, scheme_pending_reason: 'zero_subsidy_funding_conflict',
      collection_progress: {...paid.accounting.collection_progress!, stage: 'scheme', no_subsidy_required: false},
    };
    // Like a real API response, the payload must pass the strict schema before rendering.
    vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(financeCaseListSchema.parse(data));
    render(<FinanceCaseList onCase={vi.fn()} />);

    const row = async (name: string) => within((await screen.findByRole('button', {name})).closest('tr')!);
    const paidRow = await row('ZERO-PAID');
    expect(paidRow.getByText('已結清')).toBeVisible();
    expect(paidRow.getByText('客戶自備款已結清 · 無補助')).toBeVisible();
    expect(paidRow.queryByText(/待設定補助方案|方案已設定/)).not.toBeInTheDocument();
    const unpaidRow = await row('ZERO-UNPAID');
    expect(unpaidRow.getByText(/第一期 ·/)).toBeVisible();
    expect(unpaidRow.getByText('待收 NT$ 400')).toBeVisible();
    const conflictRow = await row('ZERO-REVIEW');
    expect(conflictRow.getByText('補助紀錄待核對')).toBeVisible();
    expect(conflictRow.getByText(/仍有補助紀錄/)).toBeVisible();
    expect(conflictRow.queryByText('已結清')).not.toBeInTheDocument();
  });

  it('shares one server-side status filter between the quick buttons and select, resetting pagination', async () => {
    const keys = Array.from({ length: 21 }, (_, index) => `CASE-${String(index + 1).padStart(3, '0')}`);
    const read = vi.spyOn(financeAccountingClient, 'queryCaseList').mockImplementation(async request => {
      if (!request.order_status) {
        return request.after_case_no ? result(keys.slice(-1), 21, null) : result(keys.slice(0, 20), 21, keys[19]);
      }
      const data = result(request.order_status === 'in_service' ? ['CASE-ACTIVE'] : ['CASE-DONE'], 1, null);
      Object.assign(data.items[0].order, {
        order_status: request.order_status === 'in_service' ? '歷史訂單－服務中' : '訂單完成',
        staff_name: '郭淑慧', staff_display_label: '105 郭淑慧',
        start_date: '2026-10-01', actual_start_date: '2026-10-02', end_date: '2026-10-05',
      });
      return data;
    });
    render(<FinanceCaseList onCase={vi.fn()} />);
    await screen.findByRole('button', {name: 'CASE-020'});
    fireEvent.click(screen.getByRole('button', {name: '下一頁'}));
    await screen.findByRole('button', {name: 'CASE-021'});

    const filters = within(screen.getByRole('group', {name: '案件狀態快速篩選'}));
    const select = screen.getByRole('combobox', {name: '案件狀態'});
    fireEvent.click(filters.getByRole('button', {name: '服務中'}));
    const row = (await screen.findByRole('button', {name: 'CASE-ACTIVE'})).closest('tr')!;
    expect(select).toHaveValue('in_service');
    expect(filters.getByRole('button', {name: '服務中'})).toHaveAttribute('aria-pressed', 'true');
    expect(read.mock.lastCall?.[0]).toMatchObject({order_status: 'in_service'});
    expect(read.mock.lastCall?.[0]).not.toHaveProperty('after_case_no');
    expect(within(row).getByText('歷史訂單－服務中')).toHaveClass('in-service');
    expect(within(row).getByText('實際開始')).toBeVisible();
    expect(within(row).getByText('2026-10-02')).toBeVisible();
    expect(within(row).queryByText('2026-10-01')).not.toBeInTheDocument();
    expect(within(row).getByText('預計結束')).toBeVisible();
    expect(within(row).getByText('2026-10-05')).toBeVisible();
    expect(within(row).getByText('105 郭淑慧')).toBeVisible();
    expect(await screen.findByText(/搜尋範圍共 1 案/)).toBeVisible();

    fireEvent.change(select, { target: { value: 'completed' } });
    await screen.findByRole('button', { name: 'CASE-DONE' });
    expect(filters.getByRole('button', {name: '服務中'})).toHaveAttribute('aria-pressed', 'false');
    expect(filters.getByRole('button', {name: '服務完成'})).toHaveAttribute('aria-pressed', 'true');
    expect(read.mock.lastCall?.[0]).toMatchObject({order_status: 'completed'});
  });

  it('shows a mapped Chinese error source and reason and never echoes unknown error codes', async () => {
    const data = result(['CASE-REVIEW'], 1, null, 1);
    data.items[0].accounting_read_failed = true;
    data.items[0].accounting!.accounting_pending_reasons = [
      'case_list_coverage_unavailable', 'subsidy_coverage_projection_stale', 'unknown_error_sample',
    ];
    vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(data);
    const onCase = vi.fn();
    render(<FinanceCaseList onCase={onCase} />);

    const review = await screen.findByRole('button', {name: '帳務待查核（點擊開啟）'});
    const row = review.closest('tr')!;
    expect(within(row).getByText('錯誤來源：客戶補助核銷／期款餘額異常')).toBeVisible();
    expect(within(row).getByText('期款目前的應收餘額與原補助核銷紀錄不一致。')).toBeVisible();
    expect(row).not.toHaveTextContent(/case_list_|subsidy_coverage_|unknown_error/);
    expect(within(row).queryByText(/LINE：|可以銷帳/)).not.toBeInTheDocument();
    fireEvent.click(review);
    expect(onCase).toHaveBeenCalledExactlyOnceWith('CASE-REVIEW');
  });

  it('keeps a failed accounting row visible, counted, and openable', async () => {
    const data = result(['115000027'], 1, null, 1);
    data.items[0] = { ...data.items[0], accounting: null, accounting_read_failed: true };
    vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(data);
    const onCase = vi.fn();
    render(<FinanceCaseList onCase={onCase}/>);

    const review = await screen.findByRole('button', { name: '帳務待查核（點擊開啟）' });
    const row = review.closest('tr')!;
    expect(within(row).getByText('同名客戶')).toBeVisible();
    expect(row.querySelector('.finance-num')).toHaveTextContent('—');
    expect(within(row).queryByText('NT$ 0')).not.toBeInTheDocument();
    expect(screen.getByText('有 1 案帳務異常待查核，已保留於清單中，請點擊該案查看')).toBeVisible();
    expect(screen.getByText('搜尋範圍共 1 案；已顯示全部進行中案件')).toBeVisible();
    expect(screen.queryByText(/搜尋結果尚未完整/)).not.toBeInTheDocument();
    fireEvent.click(review);
    expect(onCase).toHaveBeenCalledTimes(1);
    expect(onCase).toHaveBeenLastCalledWith('115000027');
    fireEvent.click(within(row).getByText('同名客戶'));
    expect(onCase).toHaveBeenCalledTimes(2);
    expect(onCase).toHaveBeenLastCalledWith('115000027');

  });

  it('opens an off-page accounting anomaly directly from the notice', async () => {
    const data = result(['CASE-001'], 24, 'CASE-001', 21);
    const caseNos = Array.from({ length: 20 }, (_, index) => `CASE-${String(index + 2).padStart(3, '0')}`);
    data.unresolved_accounting_case_nos = caseNos;
    const readPage = vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(data);
    const onCase = vi.fn();
    render(<FinanceCaseList onCase={onCase}/>);

    const link = await screen.findByRole('button', { name: 'CASE-021' });
    expect(link.closest('tr')).toBeNull();
    expect(screen.getByText('有 21 案帳務異常待查核，已保留於清單中，請點擊該案查看')).toBeVisible();
    expect(screen.getByText('…等共 21 案')).toBeVisible();
    fireEvent.click(link);
    expect(onCase).toHaveBeenCalledExactlyOnceWith('CASE-021');
    expect(readPage).toHaveBeenCalledTimes(1);
  });

  it('defaults missing accounting anomaly IDs while decoding older wire responses', () => {
    const data = result([], 0, null);
    const legacyResponse = { ...data, unresolved_accounting_case_nos: undefined };
    expect(financeCaseListSchema.parse(legacyResponse).unresolved_accounting_case_nos).toEqual([]);
  });

  it('renders blocking reasons, pending scheme, write-off, completed, and strict schema defaults accurately', async () => {
    const rawPayload = {
      total_count: 4,
      unknown_timeline_count: 0,
      unresolved_accounting_count: 0,
      next_cursor: null,
      items: [
        {
          order: {
            case_no: '114000001', client_name: '歷史客戶', order_status: '歷史訂單－帳務完成', staff_name: '甲月嫂',
            identity_status: '補助市民', start_date: null, end_date: null, actual_start_date: '2025-12-01',
            actual_end_date: '2025-12-15', service_days: 15, total_employer_self_pay_payable: null,
          },
          accounting_read_failed: false,
          client_line_bound: false,
          client_line_name: null,
          accounting: {
            case_total_ntd: 42000,
            collection_progress: { stage: 'deposit', sources_complete: false, expected_ntd: null, received_ntd: null, remaining_ntd: null, due_date: null },
            ongoing_completed: false,
            accounting_pending_reasons: ['historical_subsidy_limit_missing'],
            scheme_pending_reason: null,
            has_formal_obligations: true,
            historical_stages: true,
          },
        },
        {
          order: {
            case_no: '114000002', client_name: '待設方案客戶', order_status: '訂單完成', staff_name: '乙月嫂',
            identity_status: '一般市民', start_date: null, end_date: null, actual_start_date: '2026-10-01',
            actual_end_date: '2026-10-20', service_days: 20, total_employer_self_pay_payable: null,
          },
          accounting_read_failed: false,
          accounting: {
            case_total_ntd: 30000,
            collection_progress: { stage: 'scheme', sources_complete: true, expected_ntd: 18000, received_ntd: 18000, remaining_ntd: 0, due_date: null },
            ongoing_completed: false,
            scheme_pending_reason: null,
          },
        },
        {
          order: {
            case_no: '115000003', client_name: '可銷帳客戶', order_status: '服務中', staff_name: '丙月嫂',
            identity_status: '一般市民', start_date: null, end_date: null, actual_start_date: '2026-11-01',
            actual_end_date: null, service_days: 15, total_employer_self_pay_payable: null,
          },
          accounting_read_failed: false,
          accounting: {
            case_total_ntd: 30000,
            collection_progress: { stage: 'first', sources_complete: true, expected_ntd: 10000, received_ntd: 0, remaining_ntd: 10000, due_date: '2026-11-10' },
            ongoing_completed: false,
            has_formal_obligations: true,
          },
        },
        {
          order: {
            case_no: '115000004', client_name: '已結清客戶', order_status: '訂單完成', staff_name: '丁月嫂',
            identity_status: '一般市民', start_date: null, end_date: null, actual_start_date: '2026-09-01',
            actual_end_date: '2026-09-20', service_days: 20, total_employer_self_pay_payable: null,
          },
          accounting_read_failed: false,
          accounting: {
            case_total_ntd: 30000,
            collection_progress: { stage: 'scheme', sources_complete: true, expected_ntd: 18000, received_ntd: 18000, remaining_ntd: 0, due_date: null },
            ongoing_completed: true,
          },
        },
      ],
    };

    const parsed = financeCaseListSchema.parse(rawPayload);
    const estimateBase = parsed.items[0];
    const schemeBase = parsed.items[1];
    for (const [caseNo, estimateStage] of [['115000005', 'rough'], ['115000006', 'detailed']] as const) {
      parsed.items.push({
        ...estimateBase,
        order: { ...estimateBase.order, case_no: caseNo, order_status: '洽談中' },
        accounting: {
          ...estimateBase.accounting!, accounting_pending_reasons: [], scheme_pending_reason: null,
          collection_progress: null, estimate_stage: estimateStage, has_formal_obligations: false,
        },
      });
    }
    parsed.items.push({
      ...schemeBase,
      order: { ...schemeBase.order, case_no: '114000009' },
      accounting: { ...schemeBase.accounting!, full_subsidy: true, scheme_pending_reason: 'full_subsidy_scheme_required' },
    });
    parsed.total_count = parsed.items.length;
    vi.spyOn(financeAccountingClient, 'queryCaseList').mockResolvedValue(parsed);
    render(<FinanceCaseList onCase={vi.fn()} />);

    const row1 = (await screen.findByRole('button', { name: '114000001' })).closest('tr')!;
    expect(within(row1).getByText('資料待核對')).toBeVisible();
    expect(within(row1).getByText('缺少本案有效補助上限，免自備資格待確認。')).toBeVisible();
    expect(within(row1).queryByText('未建帳')).not.toBeInTheDocument();

    const row2 = screen.getByRole('button', { name: '114000002' }).closest('tr')!;
    expect(within(row2).getByText('待設定補助方案')).toBeVisible();
    expect(within(row2).getByText('待設定方案')).toBeVisible();
    expect(within(row2).queryByText('已有可供辨識的款項，正式確認仍待核銷回執。')).not.toBeInTheDocument();
    expect(within(row2).queryByText('還不能銷帳')).not.toBeInTheDocument();
    expect(within(row2).queryByText('未建帳')).not.toBeInTheDocument();

    const row3 = screen.getByRole('button', { name: '115000003' }).closest('tr')!;
    expect(within(row3).queryByText('可以銷帳')).not.toBeInTheDocument();
    expect(within(row3).getByText(/^第一期 · /)).toBeVisible();

    const row4 = screen.getByRole('button', { name: '115000004' }).closest('tr')!;
    expect(within(row4).getAllByText('已結清').length).toBeGreaterThanOrEqual(1);
    expect(within(screen.getByRole('button', { name: '115000005' }).closest('tr')!).getByText('粗估階段')).toBeVisible();
    expect(within(screen.getByRole('button', { name: '115000006' }).closest('tr')!).getByText('細估階段')).toBeVisible();
    const exempt = within(screen.getByRole('button', { name: '114000009' }).closest('tr')!);
    expect(exempt.getByText('僅限方案 1／3')).toBeVisible();
    expect(exempt.getByText('待確認補助撥款方式：方案 1 或方案 3。')).toBeVisible();


    const nullable = { ...rawPayload.items[0].accounting!, ...{
      collection_progress: null, accounting_pending_reasons: [], scheme_pending_reason: null,
      estimate_stage: null, full_subsidy: false,
    } };
    expect(financeCaseListSchema.parse({ ...rawPayload, items: [
      { ...rawPayload.items[0], accounting: nullable },
      { ...rawPayload.items[1], accounting: { ...nullable, estimate_stage: 'rough' } },
      { ...rawPayload.items[2], accounting: { ...nullable, estimate_stage: 'detailed' } },
    ] }).items.map(row => row.accounting?.estimate_stage)).toEqual([null, 'rough', 'detailed']);
    expect(financeCaseListSchema.safeParse({ ...rawPayload, items: [
      { ...rawPayload.items[0], accounting: { ...nullable, unexpected: true } },
    ] }).success).toBe(false);
  });
});
