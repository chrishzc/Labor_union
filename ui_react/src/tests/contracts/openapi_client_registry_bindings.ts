import type { ZodType } from 'zod';
import {
  ApprovedPendingCaseCitizensPageSchema,
  ClientRegistryChangeHistorySchema,
  ClientRegistryDetailSchema,
  ClientRegistryFilterOptionsSchema,
  ClientRegistryPageSchema,
  RegistryMutationPreviewSchema,
  RegistryMutationReceiptSchema,
} from '../../api/client_registry/client_registry_schemas';

function response(
  method: 'get' | 'post',
  path: string,
  schemaName: string,
  schema: ZodType,
) {
  return { method, path, status: '200', schemaName, schema, envelope: 'data' } as const;
}

export const clientRegistryContractBindings = [
  response(
    'get',
    '/api/v1/admin/registries/clients',
    'ClientRegistryPageSchema',
    ClientRegistryPageSchema,
  ),
  response(
    'get',
    '/api/v1/admin/registries/clients/filter-options',
    'ClientRegistryFilterOptionsSchema',
    ClientRegistryFilterOptionsSchema,
  ),
  response(
    'get',
    '/api/v1/admin/registries/clients/approved-pending-case',
    'ApprovedPendingCaseCitizensPageSchema',
    ApprovedPendingCaseCitizensPageSchema,
  ),
  response(
    'get',
    '/api/v1/admin/registries/clients/{case_no}',
    'ClientRegistryDetailSchema',
    ClientRegistryDetailSchema,
  ),
  response(
    'get',
    '/api/v1/admin/registries/clients/{case_no}/change-history',
    'ClientRegistryChangeHistorySchema',
    ClientRegistryChangeHistorySchema,
  ),
  response(
    'post',
    '/api/v1/admin/registries/clients/{case_no}/profile/preview',
    'RegistryMutationPreviewSchema',
    RegistryMutationPreviewSchema,
  ),
  response(
    'post',
    '/api/v1/admin/registries/clients/{case_no}/profile/apply',
    'RegistryMutationReceiptSchema',
    RegistryMutationReceiptSchema,
  ),
  response(
    'post',
    '/api/v1/admin/registries/clients/{case_no}/beclass/preview',
    'RegistryMutationPreviewSchema',
    RegistryMutationPreviewSchema,
  ),
  response(
    'post',
    '/api/v1/admin/registries/clients/{case_no}/beclass/apply',
    'RegistryMutationReceiptSchema',
    RegistryMutationReceiptSchema,
  ),
] as const;
