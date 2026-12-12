import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { WeeklyMetricsEditor } from '../components/reports/WeeklyMetricsEditor';
import { weeklyReportMetricsClient } from '../api/reports/weekly_report_metrics_client';

afterEach(() => vi.restoreAllMocks());

it('OPS-B2-M05：阻擋負數、小數；0、留白及整數維持原週次的 payload', async () => {
  const week = { week_start_date: '2026-12-07', week_end_date: '2026-12-13', promotion_count: null, inquiry_count: null, updated_at: null };
  const update = vi.spyOn(weeklyReportMetricsClient, 'save').mockResolvedValue(week);
  const onSaved = vi.fn();
  render(<WeeklyMetricsEditor metrics={[week]} canSave onSaved={onSaved} visible savingWeek={null} setSavingWeek={vi.fn()} />);
  const promotion = screen.getByRole('spinbutton', { name: '推廣次數' });
  const inquiry = screen.getByRole('spinbutton', { name: '詢問人次' });
  const save = screen.getByRole('button', { name: '儲存此週' });
  fireEvent.change(promotion, { target: { value: '-5' } });
  fireEvent.change(inquiry, { target: { value: '1.5' } });
  fireEvent.click(save);
  expect(promotion).toHaveAccessibleDescription('推廣次數請填 0 或正整數，也可留白。');
  expect(inquiry).toHaveAccessibleDescription('詢問人次請填 0 或正整數，也可留白。');
  expect(update).not.toHaveBeenCalled();
  fireEvent.change(promotion, { target: { value: '0' } });
  fireEvent.change(inquiry, { target: { value: '' } });
  fireEvent.click(save);
  await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  expect(update).toHaveBeenNthCalledWith(1, '2026-12-07', { promotion_count: 0, inquiry_count: null });
  fireEvent.change(inquiry, { target: { value: '12' } });
  fireEvent.click(save);
  await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(2));
  expect(update).toHaveBeenNthCalledWith(2, '2026-12-07', { promotion_count: null, inquiry_count: 12 });
});
