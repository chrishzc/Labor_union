import { render, screen, within } from '@testing-library/react';
import { expect, it } from 'vitest';
import { CandidateWeeklyServiceTable } from '../../../../../../../components/OrderCandidateInformationPanel';
import { CaseWeeklyServicePreviewSchema } from '../../../../../../../api/scheduling/candidate_contact_pool_client';

it('renders both durations and their separate day counts and subtotals in a mixed service week', () => {
  const weekly = CaseWeeklyServicePreviewSchema.parse({
    case_no: 'CASE-PLAN', required_service_days: 44, projected_service_days: 44,
    date_basis: 'confirmed', warnings: [], rows: [
      { serial_number: 1, week_start_date: '2027-05-03', week_end_date: '2027-05-09',
        service_hours_per_day: 13, weekly_work_days: 5, weekly_hours: 65 },
      { serial_number: 2, week_start_date: '2027-05-10', week_end_date: '2027-05-16',
        service_hours_per_day: 13, weekly_work_days: 4, weekly_hours: 52 },
      { serial_number: 3, week_start_date: '2027-05-17', week_end_date: '2027-05-23',
        service_hours_per_day: 13, weekly_work_days: 4, weekly_hours: 52 },
      { serial_number: 4, week_start_date: '2027-05-24', week_end_date: '2027-05-30',
        service_hours_per_day: 13, weekly_work_days: 5, weekly_hours: 65 },
      { serial_number: 5, week_start_date: '2027-05-31', week_end_date: '2027-06-06',
        service_hours_per_day: 13, weekly_work_days: 5, weekly_hours: 65 },
      { serial_number: 6, week_start_date: '2027-06-07', week_end_date: '2027-06-13',
        service_hours_per_day: 13, weekly_work_days: 1, weekly_hours: 13 },
      { serial_number: 7, week_start_date: '2027-06-07', week_end_date: '2027-06-13',
        service_hours_per_day: 8, weekly_work_days: 4, weekly_hours: 32 },
      { serial_number: 8, week_start_date: '2027-06-14', week_end_date: '2027-06-20',
        service_hours_per_day: 8, weekly_work_days: 5, weekly_hours: 40 },
      { serial_number: 9, week_start_date: '2027-06-21', week_end_date: '2027-06-27',
        service_hours_per_day: 8, weekly_work_days: 5, weekly_hours: 40 },
      { serial_number: 10, week_start_date: '2027-06-28', week_end_date: '2027-07-04',
        service_hours_per_day: 8, weekly_work_days: 5, weekly_hours: 40 },
      { serial_number: 11, week_start_date: '2027-07-05', week_end_date: '2027-07-11',
        service_hours_per_day: 8, weekly_work_days: 1, weekly_hours: 8 },
    ],
  });
  render(<CandidateWeeklyServiceTable weekly={weekly} />);
  const rows = within(screen.getByRole('table')).getAllByRole('row').slice(1);
  const cells = rows.map(row => within(row).getAllByRole('cell').map(cell => cell.textContent));
  expect(cells).toHaveLength(11);
  expect(cells.filter(row => row[1] === '2027-06-07 ～ 2027-06-13')).toEqual([
    ['6', '2027-06-07 ～ 2027-06-13', '13', '1', '13'],
    ['7', '2027-06-07 ～ 2027-06-13', '8', '4', '32'],
  ]);
  expect(cells.reduce((total, row) => total + Number(row[3]), 0)).toBe(44);
  expect(cells.reduce((total, row) => total + Number(row[4]), 0)).toBe(472);
});
