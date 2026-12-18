/**
 * File: staff_liff_preview_schemas.ts
 * Description: 定義管理員唯讀月嫂 LIFF 預覽診斷資訊的嚴格 Zod 契約。
 */
import { z } from 'zod';

export const StaffLiffPreviewContextSchema = z
  .object({
    staff_id: z.number().int().positive(),
    union_no: z.string().nullable().optional(),
    staff_name: z.string(),
    status: z.string().nullable().optional(),
    has_line_user_id: z.boolean(),
    binding_resolved: z.boolean(),
  })
  .strict();

export const StaffLiffPreviewContextResponseSchema = z
  .object({
    success: z.boolean(),
    message: z.string().nullable().optional(),
    data: StaffLiffPreviewContextSchema.nullable(),
    error: z.string().nullable().optional(),
  })
  .strict();

export type StaffLiffPreviewContext = z.infer<typeof StaffLiffPreviewContextSchema>;
