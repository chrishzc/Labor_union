import { render, screen, within } from '@testing-library/react';
import { expect, it } from 'vitest';
import { FullSubsidyCashSettlementPreview } from '../../../../../../../components/FullSubsidyCashSettlementPreview';

it('shows cleared unpaid installments and the new general refund in before-to-after order', () => {
  render(<FullSubsidyCashSettlementPreview settlement={{
    before_unpaid_receivable_ntd: 9_600,
    after_unpaid_receivable_ntd: 0,
    before_open_general_refund_ntd: 0,
    after_open_general_refund_ntd: 6_000,
  }} />);

  const preview = within(screen.getByRole('region', { name: '全額免自備結算預覽' }));
  expect(preview.getByText('未收期款：9,600 元 → 0 元')).toBeVisible();
  expect(preview.getByText('一般待退款：0 元 → 6,000 元')).toBeVisible();
});
