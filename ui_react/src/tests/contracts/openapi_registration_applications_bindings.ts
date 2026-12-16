import type { ZodType } from 'zod';
import {
  ManualNonCitizenCaseReceiptViewSchema,
  NonCitizenCaseNumberViewSchema,
  RegistrationApplicationListSchema,
  RegistrationApplicationViewSchema,
} from '../../api/registration_applications/client';

function response(
  method: 'get' | 'post',
  path: string,
  schemaName: string,
  schema: ZodType,
) {
  return { method, path, status: '200', schemaName, schema, envelope: 'data' } as const;
}

export const registrationApplicationContractBindings = [
  response(
    'get',
    '/api/v1/admin/registration-applications',
    'RegistrationApplicationListSchema',
    RegistrationApplicationListSchema,
  ),
  response(
    'get',
    '/api/v1/admin/registration-applications/{registration_id}',
    'RegistrationApplicationViewSchema',
    RegistrationApplicationViewSchema,
  ),
  response(
    'post',
    '/api/v1/admin/registration-applications/{registration_id}/approve',
    'RegistrationApplicationViewSchema',
    RegistrationApplicationViewSchema,
  ),
  response(
    'post',
    '/api/v1/admin/registration-applications/{registration_id}/reject',
    'RegistrationApplicationViewSchema',
    RegistrationApplicationViewSchema,
  ),
  response(
    'get',
    '/api/v1/admin/registration-applications/manual-non-citizen/next-number',
    'NonCitizenCaseNumberViewSchema',
    NonCitizenCaseNumberViewSchema,
  ),
  response(
    'post',
    '/api/v1/admin/registration-applications/manual-non-citizen',
    'ManualNonCitizenCaseReceiptViewSchema',
    ManualNonCitizenCaseReceiptViewSchema,
  ),
] as const;
