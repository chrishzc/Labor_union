/**
 * File: contract_external_signing_client.test.ts
 * Description: 驗證外部簽約 successor client 的 strict schema、PDF 下載、命令 identity 與安全 readback。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { sessionClient } from '../../../../../../../api/auth/session_client';
import { transport } from '../../../../../../../api/shared/transport';
import {
  contractExternalSigningClient,
  createExternalSigningCommandIdentity,
} from '../../../../../../../api/orders/contract_external_signing_client';

const sessionId = 'ces_1234567890abcdef1234567890abcdef';
const query = {
  case_no: 'CASE-001',
  session_id: sessionId,
  state: 'staff_reporting' as const,
  status_version: 3,
  handoff_recorded: true,
  matching_plan_id: 17,
  commitment_id: null,
  unsigned_document: {
    document_version_id: 31,
    filename: 'CASE-001-unsigned.pdf',
    mime_type: 'application/pdf' as const,
    size_bytes: 20,
  },
  staff_targets: [{
    matching_segment_id: 41,
    staff_subject_reference: 'STAFF-009',
    document_version_id: 31,
    reported: false,
  }],
  client_target: {
    client_subject_reference: 'CLIENT-001',
    document_version_id: 32,
    reported: false,
  },
};

const reportReceipt = {
  receipt_id: 'cesr_1234567890abcdef1234567890abcdef',
  command_type: 'record_staff_report' as const,
  schema_version: 'contract-external-signing-receipt.v1' as const,
  session_id: sessionId,
  outcome_state: 'recorded' as const,
  resulting_status_version: 4,
  resulting_state: 'staff_reports_complete' as const,
  matching_segment_id: 41,
  final_document_id: null,
  replayed: false,
  applied_at: '2026-08-26T10:00:00Z',
};

const envelope = (data: unknown) => ({ success: true, message: 'ok', data, error: null });

const signedTarget = { scope: 'client' as const, matching_segment_id: null, document_version_id: 32 };
const finalInput = { session_id: 'ces_1234567890abcdef1234567890abcdef', expected_status_version: 3, documents: [
  { ...signedTarget, staging_id: 'cfs_1234567890abcdef1234567890abcdef', expected_staging_version: 1 },
  { scope: 'staff' as const, matching_segment_id: 41, document_version_id: 31, staging_id: 'cfs_abcdefabcdefabcdefabcdefabcdefab', expected_staging_version: 1 },
] };
const signedPreviews = finalInput.documents.map(row => ({ ...row, filename: row.scope === 'client' ? 'client-signed.pdf' : 'staff-signed.pdf', mime_type: 'application/pdf' as const, size_bytes: 20, blockers: [], can_apply: true }));

describe('contractExternalSigningClient', () => {
  it('decodes normal preparation data without inventing a signing session', async () => {
    const preparing = {
      case_no: 'CASE-001', state: 'preparing',
      staff_segments: [{ segment_id: 41, staff_id: 9 }], documents: [],
    };
    vi.spyOn(transport, 'get').mockResolvedValueOnce(envelope(preparing))
      .mockResolvedValueOnce(envelope({ ...preparing, session_id: sessionId }));
    await expect(contractExternalSigningClient.query('CASE-001')).resolves.toEqual(preparing);
    await expect(contractExternalSigningClient.query('CASE-001')).rejects.toThrow();
  });

  beforeEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.spyOn(sessionClient, 'getToken').mockReturnValue('session-token');
  });

  it('strictly decodes the privacy-safe query and rejects storage locator drift', async () => {
    const get = vi.spyOn(transport, 'get').mockResolvedValueOnce(envelope(query));
    await expect(contractExternalSigningClient.query('CASE-001')).resolves.toEqual(query);
    expect(get).toHaveBeenCalledWith(
      '/api/v1/orders/CASE-001/contract-external-signing',
      expect.objectContaining({ token: 'session-token' }),
    );

    vi.mocked(get).mockResolvedValueOnce(envelope({ ...query, storage_locator: '/mnt/contracts' }));
    await expect(contractExternalSigningClient.query('CASE-001')).rejects.toThrow();

    vi.mocked(get).mockResolvedValueOnce(envelope({
      ...query,
      staff_targets: [query.staff_targets[0], { ...query.staff_targets[0] }],
    }));
    await expect(contractExternalSigningClient.query('CASE-001')).rejects.toThrow();

    vi.mocked(get).mockResolvedValueOnce(envelope({ ...query, case_no: 'CASE-002' }));
    await expect(contractExternalSigningClient.query('CASE-001')).rejects.toThrow(/案件識別不一致/);
  });

  it('reads the original signed archive result and rejects unbound or malformed proof', async () => {
    const binding = { case_no: 'CASE-001', idempotency_key: 'archive-1' };
    const file = { target: 'client', filename: 'original.pdf', file_id: 'cf_' + 'a'.repeat(32) };
    const committed = { ...binding, state: 'committed', files: [file] };
    const unresolved = { ...binding, state: 'unresolved' };
    const get = vi.spyOn(transport, 'get')
      .mockResolvedValueOnce(envelope(committed))
      .mockResolvedValueOnce(envelope(unresolved));
    const signal = new AbortController().signal;
    const queryResult = () => contractExternalSigningClient.querySignedArchiveResult('CASE-001', 'archive-1', signal);
    await expect(queryResult()).resolves.toEqual(committed);
    expect(get).toHaveBeenCalledWith('/api/v1/orders/CASE-001/contract-external-signing/signed-archive/result', {
      token: 'session-token', signal, cache: 'no-store', headers: { 'Idempotency-Key': 'archive-1' },
    });
    await expect(queryResult()).resolves.toEqual(unresolved);
    for (const invalid of [
      { ...committed, case_no: 'CASE-002' },
      { ...committed, idempotency_key: 'another-key' },
      { ...committed, files: [] },
      { ...committed, files: [{ ...file, file_id: 'invalid' }] },
      { ...unresolved, files: [file] },
    ]) {
      get.mockResolvedValueOnce(envelope(invalid));
      await expect(queryResult()).rejects.toThrow();
    }
  });

  it('records a staff completion report with expected versions and stable command identity', async () => {
    const post = vi.spyOn(transport, 'post').mockResolvedValue(envelope(reportReceipt));
    const identity = createExternalSigningCommandIdentity('staff-report');
    await expect(contractExternalSigningClient.recordStaffCompletionReport(
      'CASE-001',
      41,
      {
        expected_status_version: 3,
        expected_document_version_id: 31,
        confirmation_method: 'verified_other',
        reason: '已核對外部平台完成證據。',
      },
      identity,
    )).resolves.toEqual(reportReceipt);
    expect(post).toHaveBeenCalledWith(
      '/api/v1/orders/CASE-001/contract-external-signing/staff-segments/41/completion-reports',
      expect.objectContaining({ expected_status_version: 3, expected_document_version_id: 31 }),
      expect.objectContaining({
        token: 'session-token',
        headers: {
          'Idempotency-Key': identity.idempotencyKey,
          'X-Correlation-ID': identity.correlationId,
          'X-Receipt-ID': identity.receiptId,
        },
      }),
    );
  });

  it('strictly decodes complete legacy recovery lineage and rejects partial or duplicate targets', async () => {
    const recovery = {
      case_no: 'CASE-001',
      session_id: sessionId,
      matching_plan_id: 17,
      current_document_set_sha256: 'a'.repeat(64),
      commitment_id: null,
      state: 'staff_reporting' as const,
      status_version: 3,
      targets: [
        {
          scope: 'staff' as const,
          matching_segment_id: 41,
          target_subject_reference: 'STAFF-009',
          current_document_version_id: 31,
          reported: false,
          legacy_document_version_id: 21,
          signing_event_id: 51,
          command_receipt_id: 61,
          legacy_media_sha256: 'b'.repeat(64),
        },
        {
          scope: 'client' as const,
          matching_segment_id: null,
          target_subject_reference: 'CLIENT-001',
          current_document_version_id: 32,
          reported: false,
          legacy_document_version_id: 22,
          signing_event_id: 52,
          command_receipt_id: 62,
          legacy_media_sha256: 'c'.repeat(64),
        },
      ],
    };
    const get = vi.spyOn(transport, 'get').mockResolvedValueOnce(envelope(recovery));
    await expect(contractExternalSigningClient.queryLegacyRecovery('CASE-001')).resolves.toEqual(recovery);

    vi.mocked(get).mockResolvedValueOnce(envelope({
      ...recovery,
      targets: [{ ...recovery.targets[0], command_receipt_id: null }, recovery.targets[1]],
    }));
    await expect(contractExternalSigningClient.queryLegacyRecovery('CASE-001')).rejects.toThrow();

    vi.mocked(get).mockResolvedValueOnce(envelope({
      ...recovery,
      targets: [recovery.targets[0], { ...recovery.targets[0] }, recovery.targets[1]],
    }));
    await expect(contractExternalSigningClient.queryLegacyRecovery('CASE-001')).rejects.toThrow();
  });

  it('binds legacy recovery Preview and Apply to the exact typed command identity', async () => {
    const request = {
      scope: 'staff' as const,
      matching_segment_id: 41,
      legacy_document_version_id: 21,
      signing_event_id: 51,
      command_receipt_id: 61,
      confirmation_method: 'paper' as const,
      reason: '  已核對受控歷史紙本  ',
    };
    const preview = {
      preview_fingerprint: 'd'.repeat(64),
      session_id: sessionId,
      expected_status_version: 3,
      scope: 'staff' as const,
      matching_segment_id: 41,
      current_document_version_id: 31,
      current_document_set_sha256: 'a'.repeat(64),
      current_commitment_id: null,
      legacy_media_sha256: 'b'.repeat(64),
      blockers: [],
      can_apply: true,
    };
    const identity = createExternalSigningCommandIdentity('legacy-staff-41');
    const recoveryReceipt = { ...reportReceipt, receipt_id: identity.receiptId };
    const post = vi.spyOn(transport, 'post')
      .mockResolvedValueOnce(envelope(preview))
      .mockResolvedValueOnce(envelope(recoveryReceipt));

    await expect(contractExternalSigningClient.previewLegacyRecovery('CASE-001', request)).resolves.toEqual(preview);
    await expect(contractExternalSigningClient.applyLegacyRecovery('CASE-001', {
      ...request,
      preview_fingerprint: preview.preview_fingerprint,
      expected_status_version: preview.expected_status_version,
    }, identity)).resolves.toEqual(recoveryReceipt);

    expect(post.mock.calls[0][1]).toEqual({ ...request, reason: request.reason.trim() });
    expect(post.mock.calls[1][2]).toEqual(expect.objectContaining({
      headers: {
        'Idempotency-Key': identity.idempotencyKey,
        'X-Correlation-ID': identity.correlationId,
        'X-Receipt-ID': identity.receiptId,
      },
    }));
  });

  it('rejects a legacy recovery Apply receipt with an unexpected next status version', async () => {
    const identity = createExternalSigningCommandIdentity('legacy-staff-41');
    const post = vi.spyOn(transport, 'post').mockResolvedValueOnce(envelope({
      ...reportReceipt,
      receipt_id: identity.receiptId,
      resulting_status_version: 999,
    }));

    await expect(contractExternalSigningClient.applyLegacyRecovery('CASE-001', {
      scope: 'staff',
      matching_segment_id: 41,
      legacy_document_version_id: 21,
      signing_event_id: 51,
      command_receipt_id: 61,
      confirmation_method: 'paper',
      reason: '已核對受控歷史紙本',
      preview_fingerprint: 'd'.repeat(64),
      expected_status_version: 4,
    }, identity)).rejects.toThrow(/狀態版本/);
    expect(post).toHaveBeenCalledTimes(1);
  });

  it('keeps final Preview fingerprint private and uses an opaque preview token', async () => {
    const preview = { preview_token: `cp_${'A'.repeat(43)}`, session_id: finalInput.session_id, expected_status_version: 3, documents: signedPreviews, blockers: [], can_apply: true };
    const post = vi.spyOn(transport, 'post').mockResolvedValueOnce(envelope(preview));
    await expect(contractExternalSigningClient.previewFinalDocument('CASE-001', finalInput)).resolves.toEqual(preview);
    post.mockResolvedValueOnce(envelope({ ...preview, preview_fingerprint: 'a'.repeat(64) }));
    await expect(contractExternalSigningClient.previewFinalDocument('CASE-001', finalInput)).rejects.toThrow();
  });

  it('uses contract-owned staging and rejects any digest leaking from its response', async () => {
    const staged = {
      ...signedTarget,
      expected_staging_version: 1,
      staging_id: 'cfs_1234567890abcdef1234567890abcdef',
      filename: 'final-signed.pdf',
      mime_type: 'application/pdf' as const,
      size_bytes: 20,
      expires_at: '2026-08-26T10:30:00Z',
    };
    const post = vi.spyOn(transport, 'post').mockResolvedValueOnce(envelope(staged));
    const identity = createExternalSigningCommandIdentity('final-stage');
    const file = new File(['%PDF-1.7\n%%EOF'], staged.filename, { type: staged.mime_type });

    await expect(contractExternalSigningClient.stageFinalDocument('CASE-001', file, identity, signedTarget, { session_id: finalInput.session_id, expected_status_version: 3 })).resolves.toEqual(staged);
    expect(post).toHaveBeenCalledWith(
      '/api/v1/orders/CASE-001/contract-external-signing/final-document/staging',
      expect.any(FormData),
      expect.objectContaining({
        headers: {
          'Idempotency-Key': identity.idempotencyKey,
          'X-Correlation-ID': identity.correlationId,
        },
      }),
    );

    vi.mocked(post).mockResolvedValueOnce(envelope({ ...staged, sha256_digest: 'a'.repeat(64) }));
    await expect(contractExternalSigningClient.stageFinalDocument('CASE-001', file, identity, signedTarget, { session_id: finalInput.session_id, expected_status_version: 3 })).rejects.toThrow();
  });

  it('forwards typed retirement from all three legacy unsigned-PDF helpers', async () => {
    const identity = createExternalSigningCommandIdentity('unsigned-retired');
    const message = '未簽契約 PDF 產生及下載已停用，請使用瀏覽器列印。';
    const fetchStub = vi.fn().mockImplementation((_url: string, init: RequestInit) => {
      const correlationId = new Headers(init.headers).get('X-Correlation-ID');
      return Promise.resolve(Response.json({ detail: { error: {
        category: 'not_found', code: 'resource_retired', message, correlation_id: correlationId,
        retryable: false, field_errors: [], domain_blockers: [], current_version: null,
      } } }, { status: 410 }));
    });
    vi.stubGlobal('fetch', fetchStub);
    const assertRetired = { status: 410, code: 'resource_retired', message, retryable: false };
    await expect(contractExternalSigningClient.prepareClientUnsignedPdf('CASE-001', identity)).rejects.toMatchObject(assertRetired);
    await expect(contractExternalSigningClient.prepareStaffUnsignedPdf('CASE-001', 41, identity)).rejects.toMatchObject(assertRetired);
    await expect(contractExternalSigningClient.downloadUnsignedPdf('CASE-001', 31)).rejects.toMatchObject(assertRetired);
    expect(fetchStub.mock.calls.map(([url, init]) => [url, init.method])).toEqual([
      ['/api/v1/orders/CASE-001/contract-external-signing/client/unsigned-pdf', 'POST'],
      ['/api/v1/orders/CASE-001/contract-external-signing/staff-segments/41/unsigned-pdf', 'POST'],
      ['/api/v1/orders/CASE-001/contract-external-signing/unsigned-pdf', 'GET'],
    ]);
  });

  it('downloads only a current no-store PDF attachment with PDF magic and EOF', async () => {
    const pdf = new Blob(['%PDF-1.7\ncontract\n%%EOF'], { type: 'application/pdf' });
    const fetchStub = vi.fn().mockImplementation((_: string, init: RequestInit) => {
      const requestHeaders = new Headers(init.headers);
      return Promise.resolve(new Response(pdf, {
        status: 200,
        headers: {
          'content-type': 'application/pdf',
          'content-disposition': 'attachment; filename="CASE-001-unsigned.pdf"',
          'cache-control': 'no-store',
          'x-contract-document-version': '31',
          'x-correlation-id': requestHeaders.get('X-Correlation-ID') ?? '',
        },
      }));
    });
    vi.stubGlobal('fetch', fetchStub);

    await expect(contractExternalSigningClient.downloadUnsignedPdf('CASE-001', 31)).resolves.toMatchObject({
      filename: 'CASE-001-unsigned.pdf',
      mimeType: 'application/pdf',
    });
    expect(fetchStub).toHaveBeenCalledWith(
      '/api/v1/orders/CASE-001/contract-external-signing/unsigned-pdf',
      expect.objectContaining({
        method: 'GET',
        headers: expect.objectContaining({
          Authorization: 'Bearer session-token',
          'X-Expected-Document-Version': '31',
          'X-Correlation-ID': expect.stringMatching(/^contract-external-download-[0-9a-f]{32}$/),
        }),
      }),
    );
  });

  it('rejects a PDF response with a missing or mismatched correlation identity', async () => {
    const pdf = new Blob(['%PDF-1.7\ncontract\n%%EOF'], { type: 'application/pdf' });
    for (const responseCorrelation of [null, 'contract-external-download-wrong']) {
      const headers = new Headers({
        'content-type': 'application/pdf',
        'content-disposition': 'attachment; filename="CASE-001-unsigned.pdf"',
        'cache-control': 'no-store',
        'x-contract-document-version': '31',
      });
      if (responseCorrelation) headers.set('x-correlation-id', responseCorrelation);
      vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(pdf, { status: 200, headers })));

      await expect(contractExternalSigningClient.downloadUnsignedPdf('CASE-001', 31)).rejects.toThrow();
    }
  });

  it('rejects noncanonical Preview tokens in both Preview decode and Apply input', async () => {
    const post = vi.spyOn(transport, 'post');
    const invalidTokens = [
      `cp_${'A'.repeat(42)}`,
      `cp_${'A'.repeat(44)}`,
      `cp_${'A'.repeat(42)}+`,
      `cp_${'A'.repeat(42)}/`,
    ];
    const identity = createExternalSigningCommandIdentity('final-apply');

    for (const previewToken of invalidTokens) {
      post.mockResolvedValueOnce(envelope({ preview_token: previewToken, session_id: finalInput.session_id, expected_status_version: 3, documents: signedPreviews, blockers: [], can_apply: true }));
      await expect(contractExternalSigningClient.previewFinalDocument('CASE-001', finalInput)).rejects.toThrow();
      await expect(contractExternalSigningClient.applyFinalDocument('CASE-001', { ...finalInput, preview_token: previewToken, signatures_confirmed: true }, identity)).rejects.toThrow();
    }
  });

  it('rejects impossible command, outcome, and resulting-state receipt unions', async () => {
    const get = vi.spyOn(transport, 'get');
    const impossibleReceipts = [
      { ...reportReceipt, outcome_state: 'completed' },
      {
        ...reportReceipt,
        command_type: 'record_client_report',
        resulting_state: 'staff_reports_complete',
        matching_segment_id: null,
      },
      {
        ...reportReceipt,
        command_type: 'apply_final_signed_contract',
        outcome_state: 'recorded',
        resulting_state: 'completed',
        matching_segment_id: null,
        final_document_id: 'cfd_1234567890abcdef1234567890abcdef',
      },
    ];

    for (const value of impossibleReceipts) {
      get.mockResolvedValueOnce(envelope(value));
      await expect(contractExternalSigningClient.getReceipt('CASE-001', reportReceipt.receipt_id)).rejects.toThrow();
    }
  });

  it('decodes every legitimate receipt command and resulting-state union', async () => {
    const legitimateReceipts = [
      reportReceipt,
      {
        ...reportReceipt,
        command_type: 'record_client_report',
        resulting_state: 'client_reported_final_pdf_pending',
        matching_segment_id: null,
      },
      {
        ...reportReceipt,
        command_type: 'apply_final_signed_contract',
        outcome_state: 'completed',
        resulting_state: 'completed',
        matching_segment_id: null,
        final_document_id: 'cfd_1234567890abcdef1234567890abcdef',
      },
    ];
    const get = vi.spyOn(transport, 'get');

    for (const receipt of legitimateReceipts) {
      get.mockResolvedValueOnce(envelope(receipt));
      await expect(contractExternalSigningClient.getReceipt('CASE-001', reportReceipt.receipt_id)).resolves.toEqual(receipt);
    }
  });

  it('transports case-level handoff without a signing session', async () => {
    const identity = createExternalSigningCommandIdentity('handoff');
    const handoff = { session_id: null, resulting_status_version: 0, replayed: false, handoff_included_reminders: false };
    const post = vi.spyOn(transport, 'post').mockResolvedValueOnce(envelope(handoff));
    await expect(contractExternalSigningClient.recordHandoff('CASE-001', 0, identity)).resolves.toEqual(handoff);
    expect(post).toHaveBeenCalledTimes(1);
    vi.spyOn(transport, 'get').mockResolvedValueOnce(envelope({ case_no: 'CASE-001', state: 'preparing',
      handoff_logged: true, staff_segments: [], documents: [] }));
    await expect(contractExternalSigningClient.query('CASE-001')).resolves.toMatchObject({
      state: 'preparing', handoff_logged: true,
    });
  });

  it('queries a known receipt and final readback without raw cursor or path inputs', async () => {
    const readback = {
      case_no: 'CASE-001',
      session_id: sessionId,
      final_document_id: 'cfd_1234567890abcdef1234567890abcdef',
      controlled_file_id: 'cf_1234567890abcdef1234567890abcdef',
      version_number: 1,
      filename: 'final-signed.pdf',
      mime_type: 'application/pdf' as const,
      size_bytes: 20,
      status: 'completed' as const,
      integrity_verified: true as const,
    documents: [],
      applied_at: '2026-08-26T10:00:00Z',
    };
    const get = vi.spyOn(transport, 'get')
      .mockResolvedValueOnce(envelope(reportReceipt))
      .mockResolvedValueOnce(envelope(readback));

    await expect(contractExternalSigningClient.getReceipt('CASE-001', reportReceipt.receipt_id)).resolves.toEqual(reportReceipt);
    await expect(contractExternalSigningClient.getFinalDocumentReadback('CASE-001')).resolves.toEqual(readback);
    expect(get.mock.calls.map(([path]) => path)).toEqual([
      `/api/v1/orders/CASE-001/contract-external-signing/receipts/${reportReceipt.receipt_id}`,
      '/api/v1/orders/CASE-001/contract-external-signing/final-document/readback',
    ]);
  });

  it('rejects a schema-valid final readback belonging to another case', async () => {
    const get = vi.spyOn(transport, 'get').mockResolvedValueOnce(envelope({
      case_no: 'OTHER-CASE',
      session_id: sessionId,
      final_document_id: 'cfd_1234567890abcdef1234567890abcdef',
      controlled_file_id: 'cf_1234567890abcdef1234567890abcdef',
      version_number: 1,
      filename: 'final-signed.pdf',
      mime_type: 'application/pdf',
      size_bytes: 20,
      status: 'completed',
      integrity_verified: true,
      documents: [],
      applied_at: '2026-08-26T10:00:00Z',
    }));

    await expect(contractExternalSigningClient.getFinalDocumentReadback('CASE-001')).rejects.toThrow(/案件識別/);
    expect(get).toHaveBeenCalledTimes(1);
  });
});
