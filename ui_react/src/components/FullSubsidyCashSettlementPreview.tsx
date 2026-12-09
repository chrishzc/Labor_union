import type { FullSubsidyCashSettlement } from '../api/client_finance/full_subsidy_cash_settlement';

const ntd = new Intl.NumberFormat('zh-TW');

export function FullSubsidyCashSettlementPreview({ settlement }: { settlement: FullSubsidyCashSettlement }) {
  return <section aria-label="全額免自備結算預覽">
    <p>未收期款：{ntd.format(settlement.before_unpaid_receivable_ntd)} 元 → {ntd.format(settlement.after_unpaid_receivable_ntd)} 元</p>
    <p>一般待退款：{ntd.format(settlement.before_open_general_refund_ntd)} 元 → {ntd.format(settlement.after_open_general_refund_ntd)} 元</p>
  </section>;
}
