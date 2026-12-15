import { beforeEach, describe, expect, it, vi } from 'vitest';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { clientRegistryClient } from '../../../../../../../api/client_registry/client_registry_client';
import { transport } from '../../../../../../../api/shared/transport';

const response = { success: true, message: 'ok', data: { items: [], next_cursor: null, next_offset: null }, error: null };

describe('clientRegistryClient list query', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('test-token');
  });

  it('serializes list filters but exports every case and pages filter options', async () => {
    const columnFilters = [{ field: 'requires_cooking', operator: 'in', values: ['false', null] }] as const;
    const request = { columnFilters: [{ ...columnFilters[0], values: [...columnFilters[0].values] }] };
    const get = vi.spyOn(transport, 'get').mockResolvedValue(response);
    await clientRegistryClient.list(request);
    expect(get).toHaveBeenLastCalledWith('/api/v1/admin/registries/clients', expect.objectContaining({ params: expect.objectContaining({ column_filters: JSON.stringify(request.columnFilters) }) }));
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(new Blob(['test']), { headers: { 'Content-Type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' } }));
    await clientRegistryClient.downloadClientRoster();
    const url = new URL(String(fetchMock.mock.calls[0][0]), 'http://localhost');
    expect(url.pathname).toBe('/api/v1/admin/registries/clients/export/roster');
    expect(url.search).toBe('');
    get.mockResolvedValue({ success: true, message: 'ok', data: { values: [null, '東區'], next_offset: 200 }, error: null });
    const options = await clientRegistryClient.filterOptions('district', ' 區 ', 100);
    expect(get).toHaveBeenLastCalledWith('/api/v1/admin/registries/clients/filter-options', { token: 'test-token', params: { field: 'district', search: '區', limit: 100, offset: 100 } });
    expect(options).toEqual({ values: [null, '東區'], next_offset: 200 });
  });

  it('serializes structured server filters and preserves explicit false', async () => {
    const get = vi.spyOn(transport, 'get').mockResolvedValue(response);

    await clientRegistryClient.list({
      query: ' 王 ', multiBirthCount: '雙胞胎', orderStatus: '洽談中', requiresCooking: false,
      sortBy: 'service_days', sortOrder: 'desc', after: 'CASE-001',
    });

    expect(get).toHaveBeenCalledWith('/api/v1/admin/registries/clients', {
      token: 'test-token',
      params: {
        query: '王', multi_birth_count: '雙胞胎', order_status: '洽談中', requires_cooking: false,
        sort_by: 'service_days', sort_order: 'desc', limit: 100, after: 'CASE-001', offset: undefined,
      },
    });
  });

  it('omits all optional filters instead of converting all to false', async () => {
    const get = vi.spyOn(transport, 'get').mockResolvedValue(response);

    await clientRegistryClient.list();

    expect(get).toHaveBeenCalledWith('/api/v1/admin/registries/clients', {
      token: 'test-token',
      params: {
        query: undefined, multi_birth_count: undefined, order_status: undefined, requires_cooking: undefined,
        sort_by: undefined, sort_order: undefined, limit: 100, after: undefined, offset: undefined,
      },
    });
  });

  it('serializes an offset so every server-side sort can continue to the next page', async () => {
    const get = vi.spyOn(transport, 'get').mockResolvedValue(response);

    await clientRegistryClient.list({ sortBy: 'customer_name', sortOrder: 'asc', limit: 100, offset: 100 });

    expect(get).toHaveBeenCalledWith('/api/v1/admin/registries/clients', expect.objectContaining({
      params: expect.objectContaining({ sort_by: 'customer_name', sort_order: 'asc', limit: 100, offset: 100 }),
    }));
  });

  it('decodes saved service type alongside absent optional roster fields', async () => {
    vi.spyOn(transport, 'get').mockResolvedValue({
      success: true,
      message: 'ok',
      data: {
        items: [{
          client_id: 7,
          case_no: 'CASE-001',
          imported_virtual_accounts: [],
          built_in_virtual_account: null,
          name: '王小明',
          phone: '0912345678',
          city: '新竹市',
          service_type: '週休2日',
          planned_start_date: null,
          order_status: 'matching',
        }],
        next_cursor: null,
      },
      error: null,
    });

    await expect(clientRegistryClient.list()).resolves.toMatchObject({
      items: [{ multi_birth_count: null, service_days: null, requires_cooking: null, service_type: '週休2日' }],
    });
  });

  it('downloads the filtered order-accounting workbook as xlsx', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(new Blob(['xlsx']), {
      status: 200,
      headers: {
        'Content-Type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        'Content-Disposition': 'attachment; filename="client-roster.xlsx"',
      },
    }));
    vi.stubGlobal('fetch', fetchMock);

    const artifact = await clientRegistryClient.downloadClientRoster();

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/v1/admin/registries/clients/export/roster',
      { method: 'GET', headers: { Authorization: 'Bearer test-token' } },
    );
    expect(artifact.filename).toBe('client-roster.xlsx');
    expect(artifact.blob.size).toBeGreaterThan(0);
  });
  it.each([
    [500, 'text/plain', 'failure', 'HTTP 500'],
    [200, 'application/json', '{}', '不是 Excel'],
    [200, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', '', '檔案為空'],
  ] as const)('rejects invalid export responses (%s, %s)', async (status, type, body, message) => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(body, { status, headers: { 'content-type': type } }));
    await expect(clientRegistryClient.downloadClientRoster()).rejects.toThrow(message);
  });

});
