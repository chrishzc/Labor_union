// @vitest-environment node
import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { isDeepStrictEqual } from 'node:util';
import { beforeAll, expect, it } from 'vitest';
import type { ZodType } from 'zod';
import { orderContractBindings } from './openapi_orders_bindings';
import { financeContractBindings } from './openapi_finance_bindings';
import { staffApplicationContractBindings } from './openapi_staff_application_bindings';
import { clientRegistryContractBindings } from './openapi_client_registry_bindings';
import { lineIdentityContractBindings } from './openapi_line_identity_bindings';
import { LineOrderGroupWorkspacePageSchema, LineOrderGroupWorkspaceRecordSchema, LineOrderGroupMembersSyncSchema } from '../../api/line_order_groups/line_order_group_query_schemas';
import { registrationApplicationContractBindings } from './openapi_registration_applications_bindings';
import { schedulingContractBindings } from './openapi_scheduling_bindings';
import { LineIdentityRuntimeConfigSchema } from '../../api/line_identity/line_identity_runtime_config_client';
import { GlobalTypedErrorResponseSchema } from '../../api/shared/typed_errors';
import { responseSamples } from './openapi_response_samples';
import { UnsettledClientAdjustmentRowSchema } from '../../api/client_finance/accounting_pricing_client';
import { DepositReversalCommandSchema, DepositReversalSelectionSchema } from '../../api/client_finance/client_deposit_reversal_client';
import { ClientDueDateAdjustmentCommandSchema } from '../../api/client_finance/client_due_date_adjustment_client';

type Binding = {
  method: string;
  path: string;
  status: string;
  schemaName: string;
  schema: ZodType;
  envelope: 'data' | 'whole';
};

type Sample = ReturnType<typeof responseSamples>[number];
type Schema = Record<string, unknown>;

const repo = fileURLToPath(new URL('../../../../', import.meta.url));
const venvPython = process.platform === 'win32'
  ? join(repo, '.venv', 'Scripts', 'python.exe')
  : join(repo, '.venv', 'bin', 'python');
const python = process.env.OPENAPI_PYTHON ?? (existsSync(venvPython) ? venvPython : 'python');
const bindings: readonly Binding[] = [
  ...orderContractBindings,
  ...financeContractBindings,
  ...staffApplicationContractBindings,
  ...clientRegistryContractBindings,
  ...lineIdentityContractBindings,
  { method: 'get', path: '/api/v1/line/order-groups/workspace/numbered', status: '200', schemaName: 'LineOrderGroupWorkspacePageSchema', schema: LineOrderGroupWorkspacePageSchema, envelope: 'whole' },
  { method: 'get', path: '/api/v1/line/order-groups/workspace/{case_no}', status: '200', schemaName: 'LineOrderGroupWorkspaceRecordSchema', schema: LineOrderGroupWorkspaceRecordSchema, envelope: 'whole' },
  { method: 'post', path: '/api/v1/line/order-groups/workspace/{case_no}/sync-members', status: '200', schemaName: 'LineOrderGroupMembersSyncSchema', schema: LineOrderGroupMembersSyncSchema, envelope: 'whole' },
  ...registrationApplicationContractBindings,
  ...schedulingContractBindings,
  {
    method: 'get',
    path: '/api/v1/line/identity/runtime-config',
    status: '200',
    schemaName: 'LineIdentityRuntimeConfigSchema',
    schema: LineIdentityRuntimeConfigSchema,
    envelope: 'data',
  },
  {
    method: 'post',
    path: '/api/v1/orders/{case_no}/service-before-replacement/preview',
    status: '409',
    schemaName: 'GlobalTypedErrorResponseSchema',
    schema: GlobalTypedErrorResponseSchema,
    envelope: 'whole',
  },
];
const label = (binding: Binding) => `${binding.method.toUpperCase()} ${binding.path} ${binding.status} → ${binding.schemaName}`;

function record(value: unknown, context: string): Schema {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error(`${context}: missing or invalid schema object`);
  }
  return value as Schema;
}

function resolveRef(document: Schema, schema: Schema, context: string): Schema {
  const observed = new Set<string>();
  while (typeof schema.$ref === 'string') {
    const ref = schema.$ref;
    if (!ref.startsWith('#/') || observed.has(ref)) throw new Error(`${context}: invalid local reference ${ref}`);
    observed.add(ref);
    schema = record(ref.slice(2).split('/').reduce<unknown>((current, key) => {
      const name = decodeURIComponent(key).replaceAll('~1', '/').replaceAll('~0', '~');
      return record(current, context)[name];
    }, document), ref);
  }
  return schema;
}

function responseSchema(document: Schema, binding: Binding): Schema {
  const context = label(binding);
  const paths = record(document.paths, 'OpenAPI paths');
  const path = record(paths[binding.path], context);
  const operation = record(path[binding.method], context);
  const responses = record(operation.responses, context);
  const response = resolveRef(document, record(responses[binding.status], context), context);
  const content = record(response.content, context);
  const json = record(content['application/json'], context);
  const schema = record(json.schema, context);
  if (binding.envelope === 'whole') return schema;
  const properties = record(resolveRef(document, schema, context).properties, context);
  return record(properties.data, `${context} data`);
}

function schemaNames(schema: Schema): string {
  if (typeof schema.$ref === 'string') return schema.$ref.split('/').at(-1) ?? schema.$ref;
  const alternatives = schema.oneOf ?? schema.anyOf ?? schema.allOf;
  if (Array.isArray(alternatives)) {
    const names = alternatives.flatMap(value => {
      const nested = record(value, 'OpenAPI schema branch');
      return nested.type === 'null' ? [] : [schemaNames(nested)];
    });
    return [...new Set(names)].join(' | ') || 'inline schema';
  }
  return typeof schema.title === 'string' ? schema.title : 'inline schema';
}

function loadDocument(): Schema {
  const dir = mkdtempSync(join(tmpdir(), 'union-openapi-'));
  try {
    const generated = join(dir, 'openapi.json');
    const run = spawnSync(python, ['-m', 'scripts.export_openapi_schema', '--output', generated], {
      cwd: repo,
      encoding: 'utf8',
      timeout: 45_000,
    });
    if (run.status !== 0) throw new Error(`OpenAPI export failed: ${run.error?.message ?? run.stderr}`);
    const document: unknown = JSON.parse(readFileSync(generated, 'utf8'));
    const suppliedPath = process.env.OPENAPI_SCHEMA_PATH;
    if (suppliedPath && existsSync(resolve(suppliedPath))) {
      const supplied: unknown = JSON.parse(readFileSync(resolve(suppliedPath), 'utf8'));
      if (!isDeepStrictEqual(document, supplied)) {
        console.warn('OPENAPI_SCHEMA_PATH is stale; using the new export from this checkout.');
      }
    }
    return record(document, 'OpenAPI');
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const validateProducerSamples = `
import json
import sys
from jsonschema import Draft202012Validator

payload = json.load(sys.stdin)
base_validator = Draft202012Validator(
    {"components": payload["components"]},
    format_checker=Draft202012Validator.FORMAT_CHECKER,
)
errors = {}
for group in payload["groups"]:
    validator = base_validator.evolve(schema=group["schema"])
    group_errors = []
    for sample in group["samples"]:
        problem = next(validator.iter_errors(sample["value"]), None)
        if problem is not None:
            path = ".".join(map(str, problem.absolute_path))
            group_errors.append(f'{sample["label"]} at {path or "$"}: {problem.message}')
    if group_errors:
        errors[group["name"]] = group_errors
json.dump(errors, sys.stdout, ensure_ascii=False)
`;

let document: Schema;
const samplesByRoute = new Map<string, readonly Sample[]>();
const producerFailures = new Map<string, string[]>();
const preparationFailures = new Map<string, string>();
const producerNames = new Map<string, string>();

beforeAll(() => {
  document = loadDocument();
  if (bindings.length === 0 || new Set(bindings.map(label)).size !== bindings.length) {
    throw new Error('OpenAPI decoder bindings must be nonempty and unique.');
  }
  const groups = bindings.flatMap(binding => {
    const name = label(binding);
    try {
      const schema = responseSchema(document, binding);
      producerNames.set(name, schemaNames(schema));
      // BaseResponse.data may be null for errors; these bindings are the
      // production decoders for the successful body after envelope handling.
      const samples = responseSamples(document, schema).filter(sample => binding.envelope !== 'data' || sample.value !== null);
      if (!samples.length) throw new Error('no usable successful response sample');
      samplesByRoute.set(name, samples);
      return [{ name, schema, samples }];
    } catch (error) {
      preparationFailures.set(name, error instanceof Error ? error.message : String(error));
      return [];
    }
  });
  const run = spawnSync(python, ['-c', validateProducerSamples], {
    cwd: repo,
    input: JSON.stringify({ components: document.components, groups }),
    encoding: 'utf8',
    timeout: 120_000,
    maxBuffer: 16 * 1024 * 1024,
  });
  if (run.status !== 0) throw new Error(`OpenAPI sample verification failed: ${run.error?.message ?? run.stderr}`);
  const failures = record(JSON.parse(run.stdout), 'producer validation');
  for (const [name, errors] of Object.entries(failures)) {
    if (!Array.isArray(errors) || errors.some(error => typeof error !== 'string')) throw new Error('Invalid producer validation result');
    producerFailures.set(name, errors);
  }
}, 180_000);

function consumerIssues(binding: Binding, sample: Sample): string[] {
  const result = binding.schema.safeParse(sample.value);
  return result.success ? [] : result.error.issues.map(issue =>
    `${sample.label} at ${issue.path.join('.') || '$'}: ${issue.message}`,
  );
}

for (const binding of bindings) {
  it(label(binding), () => {
    const name = label(binding);
    const context = `${name}; OpenAPI ${producerNames.get(name) ?? 'unresolved'} → Zod ${binding.schemaName}`;
    expect(preparationFailures.get(name), context).toBeUndefined();
    expect(producerFailures.get(name), `${context}: generator produced out-of-contract samples`).toBeUndefined();
    const samples = samplesByRoute.get(name);
    if (!samples) throw new Error(`${name}: samples were not generated`);
    expect(samples.flatMap(sample => consumerIssues(binding, sample)).slice(0, 24), context).toEqual([]);
  });
}

it('does not publish the retired assignment-rest-date writer routes', () => {
  const paths = record(document.paths, 'OpenAPI paths');
  const root = '/api/v1/assignment-schedules/{assignment_id}/rest-dates';
  for (const suffix of ['', '/leave-resolution/preview', '/leave-resolution/apply',
    '/leave-resolution/batch-preview', '/leave-resolution/batch-apply']) {
    expect(paths[root + suffix]).toBeUndefined();
  }
});

it('rejects an injected unknown field in the actual-start production decoder', () => {
  const binding = orderContractBindings.find(item => item.path.endsWith('/actual-start/preview'));
  if (!binding) throw new Error('Actual-start preview binding is required');
  const samples = samplesByRoute.get(label(binding));
  const sample = samples?.find(item => item.value !== null && typeof item.value === 'object'
    && 'operation' in item.value && item.value.operation === 'date_only');
  if (!sample) throw new Error('Actual-start date-only preview sample was not generated');
  expect(consumerIssues(binding, sample)).toEqual([]);
  const mutated = { ...record(sample.value, 'date-only sample'), __undeclared_contract_field: true };
  expect(consumerIssues(binding, { label: 'injected field', value: mutated }).join('\n'))
    .toContain('__undeclared_contract_field');
});

it('keeps client adjustment actions aligned with the OpenAPI producer and accepts older rows', () => {
  const schemas = record(record(document.components, 'OpenAPI components').schemas, 'OpenAPI schemas');
  const view = record(schemas.UnsettledClientAdjustmentRow, 'client adjustment row');
  const properties = record(view.properties, 'client adjustment properties');
  const action = record(properties.action, 'client adjustment action');
  expect(action.enum).toEqual(['unchanged', 'adjust_unpaid', 'protected']);
  expect(action.default).toBe('unchanged');
  expect(view.required).not.toContain('action');

  const row = {
    obligation_identity: 'client:first', payment_stage: 'first', before_ntd: 12000, after_ntd: 11000,
    paid_ntd: 12000, remaining_before_ntd: 0, remaining_after_ntd: null,
  };
  for (const value of action.enum as string[]) {
    expect(UnsettledClientAdjustmentRowSchema.parse({ ...row, action: value }).action).toBe(value);
  }
  expect(UnsettledClientAdjustmentRowSchema.parse(row).action).toBeUndefined();
  expect(UnsettledClientAdjustmentRowSchema.safeParse({ ...row, action: 'create_missing' }).success).toBe(false);
  expect(UnsettledClientAdjustmentRowSchema.safeParse({ ...row, undeclared: true }).success).toBe(false);
});


it('keeps the unpaid installment due-date command aligned with the OpenAPI writer', () => {
  const path = '/api/v1/client-payments/{case_no}/due-date-adjustments';
  const operation = record(record(record(document.paths, 'OpenAPI paths')[path], path).post, 'due-date POST');
  const body = record(operation.requestBody, 'due-date request');
  const schema = record(record(record(body.content, 'due-date content')['application/json'], 'due-date JSON').schema, 'due-date schema');
  expect(schemaNames(schema)).toBe('InstallmentDueDateApplyBody');
  const shape = resolveRef(document, schema, 'due-date command');
  expect(shape.additionalProperties).toBe(false);
  expect(new Set(shape.required as string[])).toEqual(new Set(Object.keys(ClientDueDateAdjustmentCommandSchema.shape)));
  const valid = {obligation_identity:'client:first',new_due_date:'2027-01-11',expected_account_version:8,reason:'合成驗證'};
  expect(ClientDueDateAdjustmentCommandSchema.parse(valid)).toEqual(valid);
  expect(ClientDueDateAdjustmentCommandSchema.safeParse({...valid,reason:' '}).success).toBe(false);
  expect(ClientDueDateAdjustmentCommandSchema.safeParse({...valid,expected_account_version:-1}).success).toBe(false);
  expect(ClientDueDateAdjustmentCommandSchema.safeParse({...valid,new_due_date:'0999-12-31'}).success).toBe(false);
  expect(ClientDueDateAdjustmentCommandSchema.safeParse({...valid,amount_ntd:15000}).success).toBe(false);
});

it('keeps the dedicated deposit reversal commands aligned with the strict OpenAPI writer', () => {
  const path = '/api/v1/orders/{case_no}/client-finance/deposit-reversal';
  const paths = record(document.paths, 'OpenAPI paths');
  for (const [suffix, decoder] of [
    ['/preview', DepositReversalSelectionSchema], ['/apply', DepositReversalCommandSchema],
  ] as const) {
    const operation = record(record(paths[path + suffix], path + suffix).post, 'deposit reversal POST');
    const body = record(operation.requestBody, 'deposit reversal request');
    const schema = record(record(record(body.content, 'deposit reversal content')['application/json'], 'deposit reversal JSON').schema, 'deposit reversal schema');
    const shape = resolveRef(document, schema, 'deposit reversal command');
    expect(shape.additionalProperties).toBe(false);
    expect(new Set(Object.keys(record(shape.properties, 'command properties')))).toEqual(new Set(Object.keys(decoder.shape)));
  }
  const valid = {
    original_ledger_entry_id: 81, reversal_occurred_on:'2027-01-10',
    expected_account_version:8, preview_fingerprint:'a'.repeat(64), reason:'合成驗證',
  };
  expect(DepositReversalCommandSchema.parse(valid)).toEqual(valid);
  expect(DepositReversalCommandSchema.safeParse({...valid,reason:' '}).success).toBe(false);
  expect(DepositReversalCommandSchema.safeParse({...valid,original_ledger_entry_id:0}).success).toBe(false);
  expect(DepositReversalCommandSchema.safeParse({...valid,preview_fingerprint:'unsafe'}).success).toBe(false);
  expect(DepositReversalCommandSchema.safeParse({...valid,reversal_amount_ntd:600}).success).toBe(false);
});
