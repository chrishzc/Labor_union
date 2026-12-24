import { useEffect, useRef, useState } from 'react';
import {
  registrationApplicationsClient as client,
  type ManualNonCitizenCaseInput,
  type NonCitizenCaseNumber,
  type RegistrationApplication,
} from '../api/registration_applications/client';
import { clientRegistryClient } from '../api/client_registry/client_registry_client';
import type { ClientRegistryDetail } from '../api/client_registry/client_registry_schemas';
import type { RegistryEditState } from './ClientRegistryDetailEditor';
import { ApiHttpError, isBusinessRejection } from '../api/shared/typed_errors';
import './RegistrationApplications.css';

const fieldLabels: Record<string, string> = {
  notes: '備註', line_id: 'LINE ID', baby_info: '胎數', service_time: '服務時段',
  service_type: '服務方式', delivery_type: '生產方式', residence_type: '居住型態',
  identity_status: '身分類別', service_start_date: '預計服務開始日',
};

type ManualCaseForm = Omit<ManualNonCitizenCaseInput, 'service_days' | 'idempotency_key'> & {
  service_days: number | '';
  startTime: string;
  endTime: string;
};

function clockMinutes(value: string): number {
  const [hours, minutes] = value.split(':').map(Number);
  return hours * 60 + minutes;
}

const defaultForm: ManualCaseForm = {
  name: '',
  phone: '',
  gender: '女',
  identity_status: '非市民',
  service_start_date: '',
  service_end_date: '',
  service_days: 10,
  service_time: '',
  startTime: '',
  endTime: '',
  service_type: '連續服務',
  delivery_type: '自然產',
  residence_type: '電梯大樓',
  baby_info: '單胞胎',
  city: '',
  address: '',
  due_month: '',
  birth_date: '',
  email: '',
  line_id: '',
  notes: '',
  requires_cooking: false,
  refund_bank_code: '',
  refund_account_no: '',
};

function formFromSource(detail: ClientRegistryDetail): ManualCaseForm {
  const profile = detail.client.values;
  const survey = detail.beclass.status === 'ready' ? detail.beclass.values : null;
  const terms = detail.order_terms.data?.terms;
  const hours = terms?.service_hours_per_day;
  const birthCount = detail.order_information.field_issues.multi_birth_count
    ? undefined : survey?.multi_birth_count ?? profile.baby_info;
  return {
    ...defaultForm,
    ...(survey ? { beclass_details: {
      tel: survey.tel, ext: survey.ext, zip_code: survey.zip_code, admin_notes: survey.admin_notes,
      ...(detail.order_information.status === 'ready' ? detail.order_information.values : {}),
    } } : {}),
    name: profile.name ?? '', phone: profile.phone ?? '', gender: profile.gender ?? '',
    email: profile.email ?? survey?.email ?? '', city: profile.city ?? '', address: profile.address ?? '',
    due_month: profile.due_month ?? '', birth_date: survey?.birth_date ?? '',
    notes: profile.notes ?? '', service_type: profile.service_type ?? detail.service_type ?? '',
    residence_type: profile.residence_type ?? '', delivery_type: profile.delivery_type ?? '',
    service_start_date: terms?.planned_start_date ?? detail.order_dates?.planned_start_date ?? '',
    service_days: terms?.service_days ?? '', service_end_date: '',
    service_time: hours === 4 ? '08:30-12:30 (4小時)' : hours === 8 ? '08:30-16:30 (8小時)' : '',
    startTime: terms?.service_time.start_time?.slice(0, 5) ?? '',
    endTime: terms?.service_time.end_time?.slice(0, 5) ?? '',
    requires_cooking: terms?.requires_cooking ?? false,
    baby_info: birthCount === '雙胞胎' ? '雙胞胎' : '單胞胎',
    refund_bank_code: detail.beclass.full_refund_account_visible !== false ? survey?.refund_bank_code ?? '' : '',
    refund_account_no: detail.beclass.full_refund_account_visible !== false ? survey?.refund_account_no ?? '' : '',
  };
}


function PassbookPreview({ registrationId, imagePath }: { registrationId: number; imagePath: string }) {
  const [preview, setPreview] = useState<{ status: 'loading' | 'failed' } | { status: 'ready'; url: string }>({ status: 'loading' });

  useEffect(() => {
    const controller = new AbortController();
    let objectUrl: string | undefined;
    void client.passbookImage(registrationId, imagePath, controller.signal).then(image => {
      if (controller.signal.aborted) return;
      objectUrl = URL.createObjectURL(image);
      setPreview({ status: 'ready', url: objectUrl });
    }).catch(() => {
      if (!controller.signal.aborted) setPreview({ status: 'failed' });
    });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [registrationId, imagePath]);

  return <div className="registration-applications__passbook">
    <h4>存摺封面（供核對銀行帳號與分行代碼）</h4>
    {preview.status === 'loading' && <p role="status">正在讀取存摺封面…</p>}
    {preview.status === 'failed' && <p role="alert">存摺封面暫時無法讀取。請重新開啟此筆申請。</p>}
    {preview.status === 'ready' && (
      <a href={preview.url} target="_blank" rel="noopener noreferrer">
        <img src={preview.url} alt={`申請 ${registrationId} 存摺封面`}
          style={{ maxWidth: '100%', maxHeight: '280px', borderRadius: '6px', border: '1px solid #d1d5db' }} />
      </a>
    )}
  </div>;
}

export function RegistrationApplications({ onEditStateChange, initialId, sourceCaseNo, onCommitted }: { onEditStateChange: (state: RegistryEditState) => void; initialId?: number; sourceCaseNo?: string; onCommitted?: () => Promise<void> }) {
  const [items, setItems] = useState<RegistrationApplication[]>([]);
  const [selected, setSelected] = useState<RegistrationApplication | null>(null);
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState(false);
  const [hasMore, setHasMore] = useState(false);
  const selection = useRef(0);

  // Manual creation state
  const [showManualModal, setShowManualModal] = useState(false);
  const [numberPreview, setNumberPreview] = useState<NonCitizenCaseNumber | null>(null);
  const [manualForm, setManualForm] = useState(defaultForm);
  const [manualBusy, setManualBusy] = useState(false);
  const manualSubmitLock = useRef(false);
  const manualOperation = useRef<ManualNonCitizenCaseInput | null>(null);
  const [manualError, setManualError] = useState('');
  const [manualSource, setManualSource] = useState('');

  useEffect(() => { onEditStateChange({ dirty: showManualModal, busy: busy || manualBusy }); }, [busy, manualBusy, showManualModal, onEditStateChange]);

  useEffect(() => {
    if (!showManualModal) return;
    let active = true;
    void client.nextNonCitizenNumber().then(result => {
      if (active) setNumberPreview(result);
    }).catch(failure => {
      if (active) setManualError(failure instanceof Error ? failure.message : '無法取得預估配號。');
    });
    return () => { active = false; };
  }, [showManualModal]);

  useEffect(() => {
    if (!sourceCaseNo) return;
    const controller = new AbortController();
    setManualBusy(true); setManualError(''); setManualSource(''); setShowManualModal(false);
    setError(false); setMessage('');
    void clientRegistryClient.query(sourceCaseNo, controller.signal, true).then(detail => {
      if (controller.signal.aborted) return;
      manualOperation.current = null;
      setManualForm(formFromSource(detail));
      setManualSource(detail.case_no);
      setNumberPreview(null);
      setShowManualModal(true);
    }).catch(failure => {
      if (controller.signal.aborted) return;
      setError(true);
      setMessage(failure instanceof Error ? failure.message : '來源案件暫時無法讀取。');
    }).finally(() => {
      if (!controller.signal.aborted) setManualBusy(false);
    });
    return () => controller.abort();
  }, [sourceCaseNo]);

  const openManual = () => {
    manualOperation.current = null;
    setManualError('');
    setNumberPreview(null);
    setManualForm(defaultForm);
    setManualSource('');
    setShowManualModal(true);
  };

  const run = async (operation: () => Promise<void>) => {
    setBusy(true); setError(false); setMessage('');
    try { await operation(); } catch (failure) {
      setError(true); setMessage(failure instanceof Error ? failure.message : '處理結果未確認，請重新查詢同一筆申請。');
    } finally { setBusy(false); }
  };

  const refresh = () => run(async () => { const next = await client.pending(); setItems(next); setHasMore(next.length === 50); });

  const loadDetail = (id: number) => {
    const current = ++selection.current; setSelected(null); setError(false); setMessage('');
    if (!Number.isSafeInteger(id) || id <= 0) { setError(true); setMessage('申請編號無效，請從通知事項重新開啟。'); return; }
    setBusy(true);
    void client.detail(id).then(detail => { if (current === selection.current) { setSelected(detail); setUnknown(false); } })
      .catch(failure => { if (current === selection.current) { setError(true); setMessage(failure instanceof Error ? failure.message : '申請暫時無法讀取，請重新查詢。'); } })
      .finally(() => { if (current === selection.current) setBusy(false); });
  };

  useEffect(() => { void refresh(); }, []);
  useEffect(() => {
    if (initialId === undefined) return;
    loadDetail(initialId);
    return () => { selection.current++; };
  }, [initialId]);

  const approve = () => {
    if (!selected || busy || selected.status !== 'pending') return;
    const submitted = selected;
    void run(async () => {
      setUnknown(true);
      const result = await client.approve(submitted); setSelected(result); setUnknown(false);
      setItems(previous => previous.filter(item => item.registration_id !== result.registration_id));
      setMessage(
        result.registration_kind === 'non_citizen'
          ? `非市民申請已核准，已建立正式案件 ${result.case_no}。`
          : result.case_no
            ? `需求申請已核准，已將問卷關聯至案件 ${result.case_no}。`
            : '需求申請已核准，已建立客戶與問卷資料（待市府匯入／建案後列入案件清單）。',
      );
      await onCommitted?.();
    });
  };

  const reject = () => {
    if (!selected || busy || unknown || selected.status !== 'pending') return;
    const original = selected;
    void run(async () => {
      setUnknown(true);
      const result = await client.reject(original); setSelected(result); setUnknown(false);
      setItems(previous => previous.filter(item => item.registration_id !== result.registration_id));
      setMessage(result.status === 'expired' ? '申請已到期，問卷內容已清除。' : '申請已拒絕，問卷內容已清除。');
    });
  };

  const serviceHours = Number(manualForm.service_time.match(/\(([48])小時\)$/)?.[1]);

  // Validate form fields before submitting
  const validateManualForm = (): string | null => {
    if (!manualForm.name.trim()) return '請輸入客戶姓名。';
    if (!manualForm.phone.trim()) return '請輸入連絡電話。';
    if (!manualForm.service_start_date) return '請選擇預計服務開始日。';
    if (!Number.isInteger(manualForm.service_days) || Number(manualForm.service_days) <= 0) return '服務天數必須為大於 0 的整數。';
    if (!manualForm.service_time) return '請選擇每日服務時數。';
    const windowMinutes = clockMinutes(manualForm.endTime) - clockMinutes(manualForm.startTime);
    if (!Number.isFinite(windowMinutes) || windowMinutes < serviceHours * 60) {
      return `起訖時間差須至少涵蓋所選的 ${serviceHours} 小時。`;
    }
    if (!manualForm.baby_info) return '請選擇胎數。';
    if (!manualForm.email.trim()) return '請輸入電子郵件。';
    if (!manualForm.refund_bank_code.trim()) return '請輸入退款銀行代號。';
    if (!manualForm.refund_account_no.trim()) return '請輸入退款銀行帳號。';
    return null;
  };

  // Submit manual creation
  const handleManualSubmit = async () => {
    if (manualSubmitLock.current || manualBusy || !numberPreview) return;
    const validationError = validateManualForm();
    if (validationError) {
      setManualError(validationError);
      return;
    }
    manualSubmitLock.current = true;
    setManualBusy(true); setManualError('');

    try {
      const { startTime, endTime, ...fields } = manualForm;
      const input: ManualNonCitizenCaseInput = {
        ...fields,
        mode: 'new',
        name: manualForm.name.trim(),
        phone: manualForm.phone.trim(),
        service_days: Number(manualForm.service_days),
        service_time: `${startTime}-${endTime} (${serviceHours}小時)`,
        idempotency_key: manualOperation.current?.idempotency_key ?? crypto.randomUUID(),
      };
      if (manualOperation.current && JSON.stringify(input) !== JSON.stringify(manualOperation.current)) {
        setManualError('前一次建案結果尚未確認，請先以原內容重試確認。');
        return;
      }
      manualOperation.current = input;
      const receipt = await client.createManualNonCitizen(input);
      manualOperation.current = null;
      setShowManualModal(false);
      setManualSource('');
      setManualForm(defaultForm);
      setMessage(`${receipt.message} 虛擬帳號 ${receipt.virtual_account}。`);
      setError(false);
      try {
        const next = await client.pending();
        setItems(next);
        setHasMore(next.length === 50);
      } catch {
        // background refresh failure
      }
      await onCommitted?.();
    } catch (caught) {
      if (caught instanceof ApiHttpError && caught.typedError
        && !caught.retryable && !caught.typedError.retryable
        && isBusinessRejection(caught.status, caught.typedError.category)
        && caught.typedError.category !== 'idempotency_mismatch'
        && ([400, 422].includes(caught.status)
          || (caught.status === 409 && caught.code === 'non_citizen_case_sequence_exhausted'))) {
        manualOperation.current = null;
      }
      setManualError(caught instanceof Error ? caught.message : '非市民案件建立失敗');
    } finally {
      manualSubmitLock.current = false;
      setManualBusy(false);
    }
  };

  const statuses = { pending: '待核准', approving: '建檔或清除確認中', approved: '已核准，問卷已清除', rejected: '已拒絕，問卷已清除', expired: '已到期，問卷已清除' };
  const time = (value: string) => new Intl.DateTimeFormat('zh-TW', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Taipei' }).format(new Date(value));

  return <section className="registration-applications" aria-label="非市民申請" aria-busy={busy}>
    <header className="registration-applications__header">
      <div>
        <h2>非市民申請</h2>
        <p>查看與核准非市民服務申請，或手動建立非市民新案。</p>
      </div>
      <div className="registration-applications__header-actions">
        <button
          type="button"
          className="registration-applications__manual-btn"
          disabled={busy || manualBusy}
          onClick={openManual}
        >
          新增非市民案件
        </button>
        <button type="button" disabled={busy} onClick={() => void refresh()}>重新查詢</button>
      </div>
    </header>

    {manualBusy && !showManualModal && <p role="status">正在帶入來源案件資料…</p>}
    {message && <p className="registration-applications__message" role={error ? 'alert' : 'status'}>{message}</p>}
    {busy && <p className="registration-applications__loading" role="status">正在處理需求申請…</p>}

    <div className="registration-applications__layout">
      <div className="registration-applications__queue">
        <ul className="registration-applications__list">{items.map(item => <li key={item.registration_id}>
          <button type="button" className="registration-applications__item" aria-pressed={selected?.registration_id === item.registration_id} disabled={busy} onClick={() => loadDetail(item.registration_id)}>
            <span>申請 {item.registration_id}：{item.name}／{item.phone}{item.registration_kind === 'non_citizen' && '（非市民）'}{item.matched_existing_case_no && ` · 已有案件 ${item.matched_existing_case_no}`}</span>
            <small>查看申請 <span aria-hidden="true">→</span></small>
          </button>
        </li>)}</ul>
        {!busy && !items.length && <p className="registration-applications__empty">目前沒有待核准的需求申請。</p>}
        {hasMore && <button type="button" disabled={busy} onClick={() => void run(async () => {
          const next = await client.pending(items.at(-1)?.registration_id ?? 0);
          setItems(previous => [...previous, ...next]); setHasMore(next.length === 50);
        })}>載入更多</button>}
      </div>

      {selected ? <section className="registration-applications__detail" aria-label={`需求申請 ${selected.registration_id}`}>
        <header className="registration-applications__detail-header">
          <h3>申請 {selected.registration_id}：{selected.name ?? '內容已清除'}</h3>
          <span className="registration-applications__badge">{statuses[selected.status]}</span>
        </header>
        {selected.registration_kind === 'non_citizen' && <p className="registration-applications__kind">非市民服務申請{selected.case_no && ` · 案件編號：${selected.case_no}`}</p>}
        {selected.existing_match_warning && <p className="registration-applications__message" role="alert">{selected.existing_match_warning}</p>}
        <p>送出：{time(selected.submitted_at_utc)}（台北時間） · 待審到期：{time(selected.expires_at_utc)}（台北時間）</p>
        <dl className="registration-applications__fields">
          {selected.fields.map((field, index) => <div key={`${field.label}-${index}`}>
            <dt>{fieldLabels[field.label] ?? field.label}</dt>
            <dd>{field.value}</dd>
          </div>)}
        </dl>
        {selected.passbook_image_url && (
          <PassbookPreview
            key={`${selected.registration_id}:${selected.version}:${selected.passbook_image_url}`}
            registrationId={selected.registration_id}
            imagePath={selected.passbook_image_url}
          />
        )}
        <footer className="registration-applications__actions">
          {selected.status === 'pending' && !unknown && <>
            <button type="button" className="registration-applications__approve" disabled={busy} onClick={approve}>
              {selected.registration_kind === 'non_citizen' ? '核准並建立案件' : '核准並建立客戶'}
            </button>
            <button type="button" disabled={busy} onClick={reject}>拒絕並清除問卷</button>
          </>}
          {(unknown || selected.status === 'approving') && <button type="button" disabled={busy} onClick={() => loadDetail(selected.registration_id)}>查詢原申請處理結果</button>}
          {selected.status !== 'pending' && <p>{statuses[selected.status]}</p>}
          {(unknown || selected.status === 'approving') && <p>請按「查詢原申請處理結果」核對這筆申請，避免重複處理。</p>}
        </footer>
      </section> : <div className="registration-applications__placeholder">
        <h3>查看申請內容</h3>
        <p>選擇一筆需求申請，確認填寫內容後再核准。</p>
      </div>}
    </div>

    {/* Manual Creation Modal */}
    {showManualModal && <div className="manual-case-overlay" role="dialog" aria-modal="true" aria-labelledby="manual-case-title">
      <div className="manual-case-modal">
        <header className="manual-case-modal__header">
          <h3 id="manual-case-title">新增非市民案件</h3>
          <button type="button" className="manual-case-modal__close" onClick={() => { if (!manualBusy) setShowManualModal(false); }}>✕</button>
        </header>

        {manualSource && <p role="status">資料來源案件：{manualSource}。請核對並補齊資料；此操作會建立新案，原案及 LINE 綁定不會變更。</p>}
        {manualError && <p className="manual-case-modal__error" role="alert">{manualError}</p>}

        <form onSubmit={e => { e.preventDefault(); void handleManualSubmit(); }} className="manual-case-form">
          <div className="manual-case-section">
            <h4>1. 基本身分與專屬帳號</h4>
            {numberPreview ? <>
              <dl className="manual-case-grid">
                <div><dt>預估案件編號</dt><dd>{numberPreview.case_no}</dd></div>
                <div><dt>預估虛擬帳號</dt><dd>{numberPreview.virtual_account}</dd></div>
              </dl>
              <p>送出後才正式配號，請以建立結果為準。</p>
            </> : !manualError && <p role="status">正在取得預估配號…</p>}
            <div className="manual-case-grid">
              <label>
                <span className="required">客戶姓名</span>
                <input
                  type="text"
                  required
                  placeholder="姓名"
                  value={manualForm.name}
                  onChange={e => setManualForm(prev => ({ ...prev, name: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>

              <label>
                <span className="required">連絡電話</span>
                <input
                  type="text"
                  required
                  placeholder="手機或市話"
                  value={manualForm.phone}
                  onChange={e => setManualForm(prev => ({ ...prev, phone: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>

              <label>
                <span>性別</span>
                <select
                  value={manualForm.gender}
                  onChange={e => setManualForm(prev => ({ ...prev, gender: e.target.value }))}
                  disabled={manualBusy}
                >
                  <option value="女">女</option>
                  <option value="男">男</option>
                </select>
              </label>

              <label>
                <span>身分資格</span>
                <input type="text" readOnly value="非市民" disabled className="readonly-input" />
              </label>
            </div>
          </div>

          <div className="manual-case-section">
            <h4>2. 服務條件設定</h4>
            <div className="manual-case-grid">
              <label>
                <span className="required">預計服務開始日</span>
                <input
                  type="date"
                  required
                  value={manualForm.service_start_date}
                  onChange={e => setManualForm(prev => ({ ...prev, service_start_date: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>

              <label>
                <span className="required">服務天數</span>
                <input
                  type="number"
                  required
                  min={1}
                  value={manualForm.service_days}
                  onChange={e => {
                    const days = e.currentTarget.valueAsNumber;
                    setManualForm(prev => ({ ...prev, service_days: Number.isNaN(days) ? '' : days }));
                  }}
                  disabled={manualBusy}
                />
              </label>

              <label className="full-width">
                <span className="required">每日服務時數（預設時段）</span>
                <select
                  required
                  value={manualForm.service_time}
                  onChange={e => {
                    const serviceTime = e.currentTarget.value;
                    setManualForm(prev => ({
                      ...prev, service_time: serviceTime,
                      startTime: serviceTime.slice(0, 5), endTime: serviceTime.slice(6, 11),
                    }));
                  }}
                  disabled={manualBusy}
                >
                  <option value="">請選擇每日服務時數</option>
                  <option value="08:30-12:30 (4小時)">4 小時（預設 08:30–12:30）</option>
                  <option value="08:30-16:30 (8小時)">8 小時（預設 08:30–16:30）</option>
                  <option value="09:00-17:00 (8小時)">8 小時（預設 09:00–17:00）</option>
                  <option value="13:00-17:00 (4小時)">4 小時（預設 13:00–17:00）</option>
                </select>
                <small className="hint">實際起訖時間可在下方調整，時間差須至少涵蓋所選時數；多出的時間可協調為休息，不增加服務時數。</small>
              </label>
              <label>
                <span className="required">每日開始時間</span>
                <input type="time" required value={manualForm.startTime} disabled={manualBusy || !manualForm.service_time}
                  onChange={e => setManualForm(prev => ({ ...prev, startTime: e.target.value }))} />
              </label>
              <label>
                <span className="required">每日結束時間</span>
                <input type="time" required value={manualForm.endTime} disabled={manualBusy || !manualForm.service_time}
                  onChange={e => setManualForm(prev => ({ ...prev, endTime: e.target.value }))} />
              </label>

              <label>
                <span>預計服務結束日（選填）</span>
                <input
                  type="date"
                  value={manualForm.service_end_date ?? ''}
                  placeholder="留空將自動由天數計算"
                  onChange={e => setManualForm(prev => ({ ...prev, service_end_date: e.target.value || null }))}
                  disabled={manualBusy}
                />
                <small className="hint">若留空，系統將依天數與休假規則自動推算</small>
              </label>

              <label>
                <span>服務方式</span>
                <select
                  value={manualForm.service_type}
                  onChange={e => setManualForm(prev => ({ ...prev, service_type: e.target.value }))}
                  disabled={manualBusy}
                >
                  <option value="連續服務">連續服務</option>
                  <option value="週休1日">週休1日</option>
                  <option value="週休2日">週休2日</option>
                </select>
              </label>

              <label>
                <span>生產方式</span>
                <select
                  value={manualForm.delivery_type}
                  onChange={e => setManualForm(prev => ({ ...prev, delivery_type: e.target.value }))}
                  disabled={manualBusy}
                >
                  <option value="自然產">自然產</option>
                  <option value="剖腹產">剖腹產</option>
                </select>
              </label>

              <label>
                <span>居住型態</span>
                <select
                  value={manualForm.residence_type}
                  onChange={e => setManualForm(prev => ({ ...prev, residence_type: e.target.value }))}
                  disabled={manualBusy}
                >
                  <option value="電梯大樓">電梯大樓</option>
                  <option value="公寓">公寓</option>
                  <option value="透天">透天</option>
                  <option value="其他">其他</option>
                </select>
              </label>

              <label>
                <span>服務縣市</span>
                <input
                  type="text"
                  placeholder="例如 台北市"
                  value={manualForm.city ?? ''}
                  onChange={e => setManualForm(prev => ({ ...prev, city: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>

              <label className="full-width">
                <span>詳細服務地址</span>
                <input
                  type="text"
                  placeholder="地址"
                  value={manualForm.address ?? ''}
                  onChange={e => setManualForm(prev => ({ ...prev, address: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>

              <label>
                <span>是否需要下廚</span>
                <select
                  value={manualForm.requires_cooking ? 'yes' : 'no'}
                  onChange={e => setManualForm(prev => ({ ...prev, requires_cooking: e.target.value === 'yes' }))}
                  disabled={manualBusy}
                >
                  <option value="yes">是</option>
                  <option value="no">否</option>
                </select>
              </label>
            </div>
          </div>

          <div className="manual-case-section">
            <h4>3. 其他資料</h4>
            <div className="manual-case-grid">
              <label>
                <span className="required">胎數</span>
                <select
                  required
                  value={manualForm.baby_info}
                  onChange={e => setManualForm(prev => ({ ...prev, baby_info: e.target.value }))}
                  disabled={manualBusy}
                >
                  <option value="">請選擇胎數</option>
                  <option value="單胞胎">單胞胎</option>
                  <option value="雙胞胎">雙胞胎</option>
                </select>
              </label>

              <label>
                <span>預產期／月份</span>
                <input
                  type="text"
                  placeholder="例如 2024-05"
                  value={manualForm.due_month ?? ''}
                  onChange={e => setManualForm(prev => ({ ...prev, due_month: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>

              <label>
                <span>客戶生日</span>
                <input
                  type="date"
                  value={manualForm.birth_date ?? ''}
                  onChange={e => setManualForm(prev => ({ ...prev, birth_date: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>

              <label>
                <span className="required">電子郵件</span>
                <input
                  type="email"
                  required
                  placeholder="Email"
                  value={manualForm.email ?? ''}
                  onChange={e => setManualForm(prev => ({ ...prev, email: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>

              <label>
                <span>LINE ID</span>
                <input
                  type="text"
                  placeholder="LINE ID"
                  value={manualForm.line_id ?? ''}
                  onChange={e => setManualForm(prev => ({ ...prev, line_id: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>

              <label>
                <span className="required">退款銀行代號（7碼）</span>
                <input
                  type="text"
                  required
                  inputMode="numeric"
                  placeholder="0000000"
                  value={manualForm.refund_bank_code ?? ''}
                  onChange={e => setManualForm(prev => ({ ...prev, refund_bank_code: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>

              <label>
                <span className="required">退款銀行帳號</span>
                <input
                  type="text"
                  required
                  inputMode="numeric"
                  placeholder="銀行帳號"
                  value={manualForm.refund_account_no ?? ''}
                  onChange={e => setManualForm(prev => ({ ...prev, refund_account_no: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>

              <label className="full-width">
                <span>三節假日雙薪意願（選填）</span>
                <select
                  value={manualForm.holiday_double_pay ?? ''}
                  onChange={event => {
                    const answer = event.currentTarget.value;
                    setManualForm(prev => ({ ...prev, holiday_double_pay: answer === '是' || answer === '否' ? answer : undefined }));
                  }}
                  disabled={manualBusy}
                >
                  <option value="">未填</option>
                  <option value="是">是</option>
                  <option value="否">否</option>
                </select>
                <small>詢問端午、中秋、除夕、初一及初二服務時的雙薪意願。答案只作紀錄，不影響帳務。</small>
              </label>

              <label className="full-width">
                <span>案件備註</span>
                <textarea
                  rows={2}
                  placeholder="案件註記"
                  value={manualForm.notes ?? ''}
                  onChange={e => setManualForm(prev => ({ ...prev, notes: e.target.value }))}
                  disabled={manualBusy}
                />
              </label>
            </div>
          </div>

          <footer className="manual-case-modal__footer">
            <button type="button" onClick={() => setShowManualModal(false)} disabled={manualBusy}>
              取消
            </button>
            <button type="submit" className="primary-btn" disabled={manualBusy || !numberPreview}>
              {manualBusy ? '處理中…' : '確認建立新案'}
            </button>
          </footer>
        </form>

      </div>
    </div>}
  </section>;
}
