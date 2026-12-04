import { render, screen } from '@testing-library/react';
import { it, expect } from 'vitest';
import { FinanceReceiptsWorkspace } from '../../../../../../../components/FinanceReceiptsWorkspace';

it('帳務收款不再承接手動逾期提醒畫面', () => {
  render(<FinanceReceiptsWorkspace revision={0} onOpenCase={() => {}} onOpenSubsidy={() => {}} />);
  expect(screen.queryByRole('heading', { name: '逾期提醒' })).not.toBeInTheDocument();
});
