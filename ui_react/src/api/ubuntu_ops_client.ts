import { z } from 'zod';
import { sessionClient } from './auth/session_client';
import { request } from './shared/transport';

const base = '/api/v1/system/ubuntu-ops';

export type Schedule = { enabled: boolean; time: string; version: number };
export type UpdateMode = 'notify' | 'auto';
type Archive = { archive: string; bytes: number; created_at: string; uploaded: boolean };
type DriveTest = { status: string; checked_at: string; error: string | null; version: number };
export type Backup = Schedule & {
  retention: number;
  last_run: { status: string; finished_at: string } | null;
  recent_backups: { archive: string; bytes: number; created_at: string; uploaded: boolean }[];
};
export type Drive = {
  configured: boolean;
  drive_id: string | null;
  folder_id: string | null;
  version: number;
  credential_configured: boolean;
  client_email: string | null;
  last_upload: Archive | null;
  last_test: DriveTest | null;
};
export type Operation = {
  operation_id: string;
  target_version: string;
  status: 'running' | 'succeeded' | 'rolled_back' | 'failed';
  error?: string | null;
};
export type Updater = Schedule & {
  current: string | null;
  previous: string | null;
  configured: boolean;
  base_url: string | null;
  channel: string | null;
  mode: string | null;
  public_key_ready: boolean;
  download_key_ready: boolean;
  hooks_ready: boolean;
  check_fresh: boolean;
  missing_hooks: string[];
  last_check: { status: string; target_version: string | null; checked_at: string } | null;
  operation: Operation | null;
};

const scheduleSchema = z.object({ enabled: z.boolean(), time: z.string(), version: z.number().int() });
const archiveSchema = z.object({ archive: z.string(), bytes: z.number(), created_at: z.string(), uploaded: z.boolean() });
const driveTestSchema = z.object({ status: z.string(), checked_at: z.string(), error: z.string().nullable(), version: z.number().int() });
const availabilitySchema = z.object({ available: z.boolean() });
const backupSchema = scheduleSchema.extend({
  retention: z.number().int(), last_run: z.object({ status: z.string(), finished_at: z.string() }).nullable(),
  recent_backups: z.array(archiveSchema),
});
const driveSchema = z.object({
  configured: z.boolean(), drive_id: z.string().nullable(), folder_id: z.string().nullable(), version: z.number().int(),
  credential_configured: z.boolean(), client_email: z.string().nullable(), last_upload: archiveSchema.nullable(),
  last_test: driveTestSchema.nullable(),
});
const operationResponseSchema = z.object({ operation_id: z.string().min(1), target_version: z.string().min(1) });
const operationSchema = operationResponseSchema.extend({
  status: z.enum(['running', 'succeeded', 'rolled_back', 'failed']), error: z.string().nullish(),
});
const updaterSchema = scheduleSchema.extend({
  current: z.string().nullable(), previous: z.string().nullable(), configured: z.boolean(),
  base_url: z.string().nullable(), channel: z.string().nullable(), mode: z.string().nullable(),
  public_key_ready: z.boolean(), download_key_ready: z.boolean(), hooks_ready: z.boolean(), check_fresh: z.boolean(), missing_hooks: z.array(z.string()),
  last_check: z.object({ status: z.string(), target_version: z.string().nullable(), checked_at: z.string() }).nullable(),
  operation: operationSchema.nullable(),
});

async function call(path: string, method: 'GET' | 'PUT' | 'POST' = 'GET', body?: Record<string, unknown>, schema: z.ZodType = z.unknown()): Promise<unknown> {
  const raw = await request(base + path, {
    method, body, cache: 'no-store', token: sessionClient.getToken(), timeoutMs: method === 'GET' ? 9000 : 45000,
  });
  return schema.parse(raw);
}

export const ubuntuOpsClient = {
  availability: () => call('', 'GET', undefined, availabilitySchema) as Promise<{ available: boolean }>,
  backup: () => call('/backup', 'GET', undefined, backupSchema) as Promise<Backup>,
  drive: () => call('/drive', 'GET', undefined, driveSchema) as Promise<Drive>,
  updater: () => call('/updater', 'GET', undefined, updaterSchema) as Promise<Updater>,
  schedule: (section: 'backup' | 'updater', body: { enabled: boolean; time: string; expected_version: number; mode?: UpdateMode }) =>
    call('/' + section, 'PUT', body),
  run: () => call('/backup/run', 'POST'),
  saveDrive: (body: { drive_id: string; folder_id: string; expected_version: number }) =>
    call('/drive', 'PUT', body),
  installCredentials: (credentials: unknown, expected_version: number) => call('/drive/credentials', 'POST', { credentials, expected_version }),
  checkDrive: () => call('/drive/check', 'POST'),
  checkUpdate: () => call('/updater/check', 'POST'),
  apply: (body: { target_version: string; expected_current_version: string }) =>
    call('/updater/apply', 'POST', body, operationResponseSchema) as Promise<z.infer<typeof operationResponseSchema>>,
};
