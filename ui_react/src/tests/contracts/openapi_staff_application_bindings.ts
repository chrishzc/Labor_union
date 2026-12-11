import {
  StaffApplicationDetailSchema,
  StaffApplicationPageSchema,
  StaffApplicationReceiptSchema,
  StaffApplicationUnionNumberSchema,
} from '../../api/staff/staff_applications_client';

const root = '/api/v1/admin/staff-applications';

export const staffApplicationContractBindings = [
  { method: 'get', path: root, status: '200', schemaName: 'StaffApplicationPageSchema', schema: StaffApplicationPageSchema, envelope: 'data' },
  { method: 'get', path: root + '/{application_id}', status: '200', schemaName: 'StaffApplicationDetailSchema', schema: StaffApplicationDetailSchema, envelope: 'data' },
  { method: 'get', path: root + '/union-number-availability', status: '200', schemaName: 'StaffApplicationUnionNumberSchema', schema: StaffApplicationUnionNumberSchema, envelope: 'data' },
  ...['approve', 'reject'].map(action => ({
    method: 'post', path: root + '/{application_id}/' + action, status: '200',
    schemaName: 'StaffApplicationReceiptSchema', schema: StaffApplicationReceiptSchema, envelope: 'data' as const,
  })),
] as const;
