import { z } from 'zod';

export const OrderedHourlyRatesSchema = z.strictObject({
  covered: z.number().int().nonnegative(),
  excess: z.number().int().positive(),
});
const DailyHoursSchema = z.union([z.string().regex(/^\d+(?:\.\d+)?$/), z.number()])
  .refine((v) => Number(v) > 0 && Number(v) <= 24 && Number.isInteger(Number(v) * 2));
export const ServiceDayQuotaSchema = z.strictObject({
  service_days: z.number().int().positive(),
  daily_hours: DailyHoursSchema,
});
export const OrderedPricingChoiceSchema = ServiceDayQuotaSchema.extend({
  identity_name: z.string().min(1).max(100),
  client: OrderedHourlyRatesSchema.nullable(),
  payroll: OrderedHourlyRatesSchema.nullable(),
});
export const OrderedPricingOptionSchema = z.strictObject({
  identity_name: z.string().min(1).max(100),
  client: OrderedHourlyRatesSchema,
  payroll: OrderedHourlyRatesSchema,
  subsidy_hours: z.string().regex(/^\d+(?:\.\d+)?$/),
  daily_subsidy_hours: z.string().regex(/^\d+(?:\.\d+)?$/),
});
export type OrderedPricingChoice = z.infer<typeof OrderedPricingChoiceSchema>;
export type OrderedPricingOption = z.infer<typeof OrderedPricingOptionSchema>;
