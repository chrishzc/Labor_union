import { useEffect, useState } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { FinanceCaseList } from '../../../../../../../components/FinanceCaseList';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { ordersQueryClient } from '../../../../../../../api/orders/order_query_client';
import { orderCoreStageProjectionClient } from '../../../../../../../api/orders/order_core_stage_projection_client';
import { notifyCaseAccountingChanged, subscribeCaseAccountingChanges } from '../../../../../../../api/shared/case_accounting_changes';
import { accounting, deferred, firstCase, lastCase, stagePage, summaryPage, type Version } from './case_list_fixtures';

function NotifiedList() {
  const [revision, setRevision] = useState(0);
  useEffect(() => subscribeCaseAccountingChanges(() => setRevision(value => value + 1)), []);
  return <FinanceCaseList onCase={() => {}} revision={revision} />;
}

type FetchRead = {
  id: number;
  version: Version;
  url: string;
  authorization: string | null;
  signal: AbortSignal;
  abortedAt: number | null;
  deliveredAt: number | null;
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it('A8b-real-client dispatches the same committed query twice and retains new facts after cancelled old HTTP succeeds', async () => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date('2026-11-05T04:00:00Z'));
  vi.stubGlobal('BroadcastChannel', undefined);
  vi.spyOn(sessionClient, 'getToken').mockReturnValue('synthetic-enabled-user');
  const summaryReads = vi.spyOn(ordersQueryClient, 'getOrderSummaries');
  const stageReads = vi.spyOn(orderCoreStageProjectionClient, 'getCoreStageTimelines');
  const oldResponse = deferred<void>();
  const reads: FetchRead[] = [];
  const ids = [firstCase, lastCase];
  let version: Version = 'v';
  let sequence = 0;

  vi.stubGlobal('fetch', vi.fn<typeof fetch>(async (input, options) => {
    const url = new URL(input instanceof Request ? input.url : input.toString(), 'https://synthetic.invalid');
    const signal = options?.signal;
    if (!signal) throw new Error('Missing transport signal');
    const read: FetchRead = {
      id: ++sequence, version, url: url.pathname + url.search,
      authorization: new Headers(options?.headers).get('Authorization'), signal,
      abortedAt: null, deliveredAt: null,
    };
    reads.push(read);
    signal.addEventListener('abort', () => { read.abortedAt = ++sequence; });
    let data: unknown;
    if (url.pathname === '/api/v1/orders/summaries') {
      data = summaryPage(ids, read.version);
    } else if (url.pathname === '/api/orders/core-stage-timelines') {
      const page = stagePage(ids, read.version);
      data = {
        ...page,
        stage_counts: {
          ...page.stage_counts,
          deposit_settlement: read.version === 'new' ? 2 : 1,
          external_signing_completion: read.version === 'new' ? 0 : 1,
        },
      };
    } else if (url.pathname.startsWith('/api/v1/finance-import/cases/') && url.pathname.endsWith('/accounting')) {
      const caseNo = decodeURIComponent(url.pathname.split('/')[5]);
      if (!ids.includes(caseNo)) throw new Error(`Unexpected case ${caseNo}`);
      data = accounting(caseNo);
    } else if (url.pathname.startsWith('/api/v1/line/payment-overdue-reminders/cases/')) {
      data = [];
    } else {
      throw new Error(`Unexpected fetch ${url.pathname}`);
    }
    if (read.version === 'old') await oldResponse.promise;
    read.deliveredAt = ++sequence;
    return new Response(JSON.stringify({ success: true, message: '', data, error: null }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    });
  }));

  try {
    render(<NotifiedList />);
    await screen.findByText(/搜尋範圍共 1 案/);
    const search = screen.getByPlaceholderText('案件編號、客戶或月嫂');
    const stageFilter = screen.getByLabelText('目前階段');
    const timingFilter = screen.getByLabelText('時效篩選');
    fireEvent.change(search, { target: { value: '合成' } });
    fireEvent.click(screen.getByRole('button', { name: '查詢案件' }));
    await screen.findByText(/搜尋範圍共 1 案/);
    fireEvent.change(stageFilter, { target: { value: 'deposit' } });
    fireEvent.change(timingFilter, { target: { value: 'future' } });

    version = 'old';
    const summaryStart = summaryReads.mock.results.length;
    const stageStart = stageReads.mock.results.length;
    act(() => notifyCaseAccountingChanged(firstCase));
    await waitFor(() => expect(reads.filter(read => read.version === 'old')).toHaveLength(2));
    const oldReads = reads.filter(read => read.version === 'old');
    const oldCompletions = [
      ...summaryReads.mock.results.slice(summaryStart),
      ...stageReads.mock.results.slice(stageStart),
    ].map(result => {
      if (result.type !== 'return') throw new Error('Real client did not return a promise');
      return result.value;
    });
    expect(oldCompletions).toHaveLength(2);
    expect(oldReads.every(read => !read.signal.aborted && read.deliveredAt === null)).toBe(true);

    version = 'new';
    act(() => notifyCaseAccountingChanged(lastCase));
    await waitFor(() => {
      for (const old of oldReads) {
        expect(reads.filter(read => read.version === 'new' && read.url === old.url)).toHaveLength(1);
      }
    });
    await screen.findByText(/搜尋範圍共 2 案/);
    const expectNewView = () => {
      expect(screen.getByText(/搜尋範圍共 2 案；已顯示全部/)).toBeInTheDocument();
      for (const caseNo of ids) {
        const row = screen.getByRole('row', { name: new RegExp(caseNo) });
        expect(row).toHaveTextContent('合成新版客戶');
        expect(row).toHaveTextContent('待收訂金');
        expect(row).toHaveTextContent('12,000');
      }
      expect(search).toHaveValue('合成');
      expect(stageFilter).toHaveValue('deposit');
      expect(timingFilter).toHaveValue('future');
      expect(screen.getByText(/查核日 2026-11-05（台灣時間）/)).toBeInTheDocument();
    };
    expectNewView();
    const newQueries = reads.filter(read => read.version === 'new' && (
      read.url.startsWith('/api/v1/orders/summaries?') || read.url.startsWith('/api/orders/core-stage-timelines?')
    ));
    expect(newQueries).toHaveLength(2);
    expect(oldReads.map(read => read.url).sort()).toEqual(newQueries.map(read => read.url).sort());
    expect(oldReads.find(read => read.url.startsWith('/api/v1/orders/summaries?'))?.url)
      .toBe('/api/v1/orders/summaries?page_size=100&query_text=%E5%90%88%E6%88%90');
    for (const old of oldReads) {
      const fresh = newQueries.find(read => read.url === old.url);
      expect(fresh).toBeDefined();
      expect(fresh?.id).not.toBe(old.id);
      expect(fresh?.signal).not.toBe(old.signal);
      expect(fresh?.signal.aborted).toBe(false);
      expect(old.signal.aborted).toBe(true);
      expect(old.abortedAt).not.toBeNull();
      expect(old.abortedAt).toBeLessThan(fresh?.id ?? 0);
      expect(old.deliveredAt).toBeNull();
    }
    expect(reads.every(read => read.authorization === 'Bearer synthetic-enabled-user')).toBe(true);

    await act(async () => {
      oldResponse.resolve();
      const completed = await Promise.all(oldCompletions);
      expect(completed.every(page => page.items.length === 2)).toBe(true);
    });
    expect(oldReads.every(read => read.abortedAt !== null && read.deliveredAt !== null && read.deliveredAt > read.abortedAt)).toBe(true);
    expectNewView();
  } finally {
    await act(async () => {
      oldResponse.resolve();
      const completions = [...summaryReads.mock.results, ...stageReads.mock.results]
        .filter(result => result.type === 'return').map(result => result.value);
      await Promise.allSettled(completions);
    });
  }
});
