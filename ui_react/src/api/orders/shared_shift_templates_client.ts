import { z } from 'zod';
import { sessionClient } from '../auth/session_client';
import { decodePayload } from '../shared/runtime_decoder';
import { transport } from '../shared/transport';

const clock = z.string().regex(/^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/);
const template = z.strictObject({
  name: z.string().min(1).max(40),
  start_time: clock,
  end_time: clock,
  end_day_offset: z.union([z.literal(0), z.literal(1)]),
});
const envelope = z.strictObject({
  success: z.boolean(),
  message: z.string(),
  error: z.string().nullable(),
  data: z.strictObject({
    version: z.number().int().nonnegative(),
    can_manage: z.boolean(),
    templates: z.array(template).max(30),
  }),
});
export type SharedShiftTemplate = z.infer<typeof template>;
export type SharedShiftTemplatesView = z.infer<typeof envelope>['data'];
const endpoint = '/api/v1/orders/shift-templates';

function read(payload: unknown): SharedShiftTemplatesView {
  const decoded = decodePayload(envelope, payload);
  if (!decoded.success) throw new Error(decoded.error ?? decoded.message);
  return decoded.data;
}

export const sharedShiftTemplatesClient = {
  async query(signal?: AbortSignal) {
    return read(await transport.get(endpoint, { token: sessionClient.getToken(), signal, cache: 'no-store' }));
  },
  async replace(expectedVersion: number, templates: SharedShiftTemplate[]) {
    return read(await transport.put(endpoint, {
      expected_version: expectedVersion, templates,
    }, { token: sessionClient.getToken() }));
  },
};
