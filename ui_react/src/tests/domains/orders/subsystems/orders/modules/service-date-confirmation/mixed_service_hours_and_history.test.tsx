import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { ordersMutationClient } from '../../../../../../../api/orders/order_mutation_client';
import { OrderCaregiverScheduleCalendars } from '../../../../../../../components/OrderCaregiverScheduleCalendars';
import { OrderServiceDateAdjustmentHistory } from '../../../../../../../components/OrderServiceDateAdjustmentHistory';

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it('shows selected mixed hours and their sum without loading staff availability', () => {
  const dates = ['2026-11-20', '2026-11-22', '2026-11-24'];
  const onSelect = vi.fn();
  render(<OrderCaregiverScheduleCalendars blocks={[{ key: 1, staffId: 8, name: '測試月嫂' }]}
    dates={dates} allocation={Object.fromEntries(dates.map(date => [date, 1]))}
    dayHours={{ '2026-11-20': 4, '2026-11-22': 8, '2026-11-24': 4 }} onSelect={onSelect} />);

  expect(within(screen.getByRole('button', {name: /服務日期 2026-11-20/})).getByText('4h')).toBeVisible();
  expect(within(screen.getByRole('button', {name: /服務日期 2026-11-22/})).getByText('8h')).toBeVisible();
  expect(within(screen.getByRole('button', {name: /服務日期 2026-11-21/})).queryByText(/^[48]h$/)).not.toBeInTheDocument();
  expect(screen.getByText(/總計 16 小時/)).toBeVisible();
  expect(onSelect).not.toHaveBeenCalled();
});

it('reads merge/split/reverse receipts for the current case with original order and actor', async () => {
  const day = (service_date: string, hours_override: 4 | 8) => ({ service_date, hours_override, service_hours: hours_override, staff_id: 8 });
  vi.spyOn(ordersMutationClient, 'getServiceDateAdjustmentHistory').mockResolvedValue({
    service_date_adjustment_history: [
      { receipt_id: 43, operation: 'reverse', actor: '班務丙', created_at: '2026-12-01T08:01:00Z',
        source: [day('2026-11-24', 8)], target: [day('2026-11-20', 4), day('2026-11-24', 4)], reverse_receipt_id: 42 },
      { receipt_id: 42, operation: 'merge', actor: '班務乙', created_at: '2026-12-01T07:01:00Z',
        source: [day('2026-11-20', 4), day('2026-11-24', 4)], target: [day('2026-11-24', 8)], reverse_receipt_id: null },
      { receipt_id: 41, operation: 'split', actor: '班務甲', created_at: '2026-12-01T06:01:00Z',
        source: [day('2026-11-24', 8)], target: [day('2026-11-20', 4), day('2026-11-24', 4)], reverse_receipt_id: null },
    ],
  });
  render(<OrderServiceDateAdjustmentHistory caseNo="CASE-MIXED" />);

  fireEvent.click(await screen.findByText('歷史合併／分裂排班紀錄（3 筆）'));
  const items = screen.getAllByRole('listitem');
  expect(items.map(item => item.querySelector('strong')?.textContent)).toEqual(['復原', '合併 4+4→8', '分裂 8→4+4']);
  expect(items[2]).toHaveTextContent('班務甲');
  expect(items[2]).toHaveTextContent('2026-11-24（8h');
  expect(items[2]).toHaveTextContent('2026-11-20（4h');
  expect(ordersMutationClient.getServiceDateAdjustmentHistory).toHaveBeenCalledWith(
    'CASE-MIXED', { signal: expect.any(AbortSignal) },
  );
});

it('does not confuse load failure with empty history, and allows a read-only retry', async () => {
  vi.spyOn(ordersMutationClient, 'getServiceDateAdjustmentHistory')
    .mockRejectedValueOnce(new Error('unavailable'))
    .mockResolvedValueOnce({ service_date_adjustment_history: [] });
  render(<OrderServiceDateAdjustmentHistory caseNo="CASE-EMPTY" />);

  expect(await screen.findByRole('alert')).toHaveTextContent('無法讀取排班調整紀錄');
  expect(screen.queryByText('本案無合併或分裂排班紀錄。')).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', {name: '重新讀取紀錄'}));
  expect(await screen.findByText('本案無合併或分裂排班紀錄。')).toBeVisible();
});
