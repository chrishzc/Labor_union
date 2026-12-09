import { z } from 'zod';

const amount = z.number().int().nonnegative();

export const FullSubsidyCashSettlementSchema = z.strictObject({
  before_unpaid_receivable_ntd: amount,
  after_unpaid_receivable_ntd: amount,
  before_open_general_refund_ntd: amount,
  after_open_general_refund_ntd: amount,
});

export type FullSubsidyCashSettlement = z.infer<typeof FullSubsidyCashSettlementSchema>;
