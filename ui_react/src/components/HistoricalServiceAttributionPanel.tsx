import './FinanceRemediationForms.css';
import { useState } from 'react';
import {
  historicalServiceAccountingClient as client,
  type HistoricalAssignmentServiceFact, type HistoricalAttributionCommand, type HistoricalAttributionPreview, type HistoricalServiceAccountingQuery,
} from '../api/orders/historical_service_accounting_client';
import { ApiHttpError } from '../api/shared/typed_errors';
import { OrderCaregiverScheduleCalendars } from './OrderCaregiverScheduleCalendars';
import { formatAccountingReasonForUser } from './case_accounting_presentation';
import { useStaffIdentityDirectory, useStaffIdentityLabels } from './StaffIdentityProvider';

type CorrectionMode = 'dates' | 'counts' | 'service-facts' | 'order-start';

function sameServiceFact(actual: HistoricalAssignmentServiceFact, expected: HistoricalAssignmentServiceFact): boolean {
  const time = (value: string) => value.length === 5 ? `${value}:00` : value;
  return actual.assignment_identity === expected.assignment_identity && actual.staff_id === expected.staff_id
    && actual.actual_start_date === expected.actual_start_date && actual.actual_end_date === expected.actual_end_date
    && time(actual.service_start_time) === time(expected.service_start_time)
    && time(actual.service_end_time) === time(expected.service_end_time)
    && actual.service_end_day_offset === expected.service_end_day_offset
    && Number(actual.service_hours_per_day) === Number(expected.service_hours_per_day);
}

export function HistoricalServiceAttributionPanel({ facts, onSaved, onBusyChange }: {
  facts: HistoricalServiceAccountingQuery;
  onSaved: (message: string) => void;
  onBusyChange: (busy: boolean) => void;
}) {
  const directory = useStaffIdentityDirectory();
  const staff = useStaffIdentityLabels();
  const schedulePeriod = facts.schedule_period;
  const today = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Taipei' }).format(new Date());
  const officialDates = facts.official_service_dates ?? [];
  const hasOfficialDates = officialDates.length > 0;
  const completed = facts.lifecycle_status === '歷史訂單－服務完成';
  const canCorrectOrderStart = completed && !hasOfficialDates && facts.can_correct_order_actual_start_date === true;
  const initialRows = () => facts.assignments.map(item => ({ staff_id: item.staff_id, actual_service_days: item.actual_service_days ?? 0 }));
  const [dateRows, setDateRows] = useState(initialRows);
  const [countRows, setCountRows] = useState(initialRows);
  const [mode, setMode] = useState<CorrectionMode>(completed || schedulePeriod || hasOfficialDates ? 'dates' : 'counts');
  const rows = mode === 'counts' ? countRows : dateRows;
  const setRows = mode === 'counts' ? setCountRows : setDateRows;
  const [allocation, setAllocation] = useState<Record<string, number>>(() => Object.fromEntries(
    officialDates.flatMap(item => item.service_dates.map(date => [date, item.staff_id])),
  ));
  const correctServiceFacts = mode === 'service-facts';
  const correctOrderStart = mode === 'order-start';
  const [orderStart, setOrderStart] = useState(facts.order_actual_start_date ?? '');
  const [serviceRows, setServiceRows] = useState(() => facts.assignments.map(item => ({
    enabled: false, assignment_identity: item.assignment_identity, staff_id: item.staff_id,
    actual_start_date: item.service_fact?.actual_start_date ?? item.adopted_start_date ?? '',
    actual_end_date: item.service_fact?.actual_end_date ?? item.adopted_end_date ?? '',
    service_start_time: item.service_fact?.service_start_time ?? '',
    service_end_time: item.service_fact?.service_end_time ?? '',
    service_end_day_offset: item.service_fact?.service_end_day_offset ?? 0,
    service_hours_per_day: item.service_fact?.service_hours_per_day ?? '',
  })));
  const [nextStaff, setNextStaff] = useState(0);
  const [evidence, setEvidence] = useState('');
  const [reason, setReason] = useState('');
  const [pending, setPending] = useState<{ command: HistoricalAttributionCommand; preview: HistoricalAttributionPreview; reason: string; key: string } | null>(null);
  const [submitted, setSubmitted] = useState(false);
  const [adoptCalculatedAmounts, setAdoptCalculatedAmounts] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  if (hasOfficialDates && !schedulePeriod) {
    return <section className="formal-recommendation-inline-form" aria-label="正式班表">
      <h3>正式班表</h3>
      <p>目前缺少可更正的服務期間或時段依據，僅供核對已保存的正式日期。</p>
      <ul>{officialDates.map(item => <li key={item.staff_id}>
        {staff.label(item.staff_id, facts.assignments.find(assignment => assignment.staff_id === item.staff_id)?.staff_name)} · {item.service_dates.join('、')}
      </li>)}</ul>
    </section>;
  }
  const originalStaff = new Set(facts.assignments.map(item => item.staff_id));
  const dates = Object.keys(allocation).sort();
  const latestSelectedDate = dates.at(-1);
  const totalServiceDays = facts.assignments.every(item => item.actual_service_days != null)
    ? facts.assignments.reduce((sum, item) => sum + (item.actual_service_days ?? 0), 0)
    : facts.contracted_service_days;
  const officialDateList = officialDates.flatMap(item => item.service_dates);
  const duplicateOfficialDates = new Set(officialDateList).size !== officialDateList.length;
  const useCalendar = !!schedulePeriod && mode === 'dates';
  const allowDaysOnly = !hasOfficialDates && mode === 'counts';
  const validationMessage = correctOrderStart ? (!canCorrectOrderStart ? '請重新開啟案件，核對目前的正式班表。'
    : !orderStart || orderStart === facts.order_actual_start_date ? '請填寫更正後的全案實際開始日。' : '')
    : correctServiceFacts ? (serviceRows.some(item => item.enabled) ? '' : '請選擇要更正的月嫂服務資料。')
    : mode === 'dates' && !schedulePeriod ? '缺少可核對的服務期間或時段，尚不能選取正式日期。請先核對來源，或使用其他更正方式。'
    : duplicateOfficialDates ? '原正式班表有重複服務日期，請先核對來源，不能直接覆蓋。'
    : rows.length === 0 ? '請先選擇月嫂。'
    : rows.length < 2 && (!useCalendar || !completed) ? (allowDaysOnly
      ? '請新增至少一位月嫂，再填寫各自的服務天數。' : '請新增至少一位月嫂，再分配各人的實際服務日期。')
    : useCalendar && dates.some(date => date > today) ? '歷史完工案不能選取未來服務日。'
    : useCalendar && dates.length !== totalServiceDays ? `已分配 ${dates.length}／全案 ${totalServiceDays} 天，${dates.length < totalServiceDays ? `尚差 ${totalServiceDays - dates.length} 天` : `多選 ${dates.length - totalServiceDays} 天`}。請依服務紀錄核對。`
    : useCalendar && rows.some(row => !dates.some(date => allocation[date] === row.staff_id)) ? '每位月嫂至少需選取一個實際服務日。'
    : allowDaysOnly && rows.some(item => !Number.isInteger(item.actual_service_days) || item.actual_service_days <= 0) ? '請填寫每位月嫂可證實的正整數天數。'
    : allowDaysOnly && rows.reduce((sum, item) => sum + item.actual_service_days, 0) !== totalServiceDays ? `各人天數合計須為全案 ${totalServiceDays} 天。`
    : !useCalendar && !allowDaysOnly ? '此案件無法使用只有天數的更正方式。' : '';
  const canPreview = !validationMessage;

  function addStaff(staffId: number) {
    setRows(current => [...current, { staff_id: staffId, actual_service_days: 0 }]);
    setNextStaff(0);
  }

  function removeStaff(staffId: number) {
    setRows(current => current.filter(item => item.staff_id !== staffId));
    if (mode !== 'counts') setAllocation(current => Object.fromEntries(Object.entries(current).filter(([, selectedStaff]) => selectedStaff !== staffId)));
  }

  function selectDate(date: string, staffId: number) {
    setAllocation(current => {
      const next = { ...current };
      if (next[date] === staffId) delete next[date];
      else next[date] = staffId;
      return next;
    });
  }

  async function submit() {
    setBusy(true);
    onBusyChange(true);
    setError('');
    try {
      if (pending) {
        setSubmitted(true);
        const receipt = await client.applyAttribution(facts.case_no, pending.command, pending.preview, pending.reason, pending.key, adoptCalculatedAmounts);
        if (receipt.case_no !== facts.case_no) {
          throw new Error('案件回執與本案不符，請以原操作重新確認。');
        }
        const expectedDates = pending.command.service_dates_by_staff;
        const manualStart = pending.command.order_actual_start_date;
        const expectedStart = pending.preview.order_actual_start_date_change?.after;
        const unconfirmedMessage = manualStart ? '已收到儲存回執，實際開始日讀回待確認。'
          : expectedDates ? '已收到儲存回執，班表讀回待確認。' : '已收到儲存回執，服務資料讀回待確認。';
        let message = unconfirmedMessage;
        try {
          const saved = await client.query(facts.case_no);
          const currentReceipt = saved.case_no === facts.case_no
            && saved.historical_day_revision >= receipt.resulting_historical_day_revision
            && saved.client_finance_version >= receipt.resulting_client_finance_version
            && saved.payroll_version >= receipt.resulting_payroll_version;
          const actualDates = saved.official_service_dates ?? [];
          const matches = manualStart ? 'order_actual_start_date' in receipt && receipt.order_actual_start_date === manualStart
            : expectedDates
            ? actualDates.length === expectedDates.length && expectedDates.every(item => actualDates.some(current =>
              current.staff_id === item.staff_id && [...current.service_dates].sort().join() === [...item.service_dates].sort().join()))
            : pending.command.service_facts?.length
              ? pending.preview.service_facts.length > 0 && pending.preview.service_facts.every(item => saved.assignments.some(current =>
                current.assignment_identity === item.assignment_identity && current.service_fact != null && sameServiceFact(current.service_fact, item.after)))
              : saved.assignments.length === pending.command.caregivers.length && pending.command.caregivers.every(item => saved.assignments.some(current =>
                current.staff_id === item.staff_id && current.actual_service_days === item.actual_service_days));
          if (currentReceipt && matches && (!expectedStart || saved.order_actual_start_date === expectedStart)) {
            const accountingPending = receipt.accounting_pending.length > 0 || (saved.accounting_pending?.length ?? 0) > 0;
            message = manualStart ? '全案實際開始日已更新。' : expectedDates
              ? accountingPending ? '已存班表，月嫂薪資待核對。' : '班表與薪資已更新。'
              : accountingPending ? '服務資料已儲存，月嫂薪資待核對。' : '服務資料與薪資已更新。';
          }
        } catch {
          message = unconfirmedMessage;
        }
        onSaved(message);
      } else {
        const schedule = useCalendar ? rows.map(item => ({
          staff_id: item.staff_id, service_dates: dates.filter(date => allocation[date] === item.staff_id),
        })) : undefined;
        const caregivers = correctOrderStart ? [] : correctServiceFacts
          ? facts.assignments.flatMap(item => item.actual_service_days == null ? []
            : [{ staff_id: item.staff_id, actual_service_days: item.actual_service_days }])
          : schedule?.map(item => ({ staff_id: item.staff_id, actual_service_days: item.service_dates.length })) ?? rows;
        const command: HistoricalAttributionCommand = {
          caregivers,
          evidence: evidence.trim(),
          ...(correctOrderStart ? { order_actual_start_date: orderStart } : {}),
          ...(schedule ? { service_dates_by_staff: schedule } : {}),
          ...(correctServiceFacts ? { service_facts: serviceRows.filter(item => item.enabled).map(({ enabled, ...item }) => {
            void enabled;
            return item;
          }) } : {}),
        };
        const preview = await client.previewAttribution(facts.case_no, command);
        if (correctOrderStart && preview.order_actual_start_date_change?.after !== orderStart) {
          throw new Error('實際開始日的預覽與輸入不一致，請重新預覽。');
        }
        const previewedDates = preview.official_service_dates;
        if (schedule && (!previewedDates || previewedDates.length !== schedule.length || schedule.some(item =>
          !previewedDates.some(current => current.staff_id === item.staff_id && current.service_dates.join() === item.service_dates.join()),
        ))) throw new Error('班表預覽和選定的日期不一致，請重新預覽。');
        setAdoptCalculatedAmounts(false);
        setPending({ command, preview, reason: reason.trim(), key: crypto.randomUUID() });
      }
    } catch (failure) {
      if (correctOrderStart && failure instanceof ApiHttpError && (
        failure.code === 'historical_attribution_preview_stale' ||
        failure.code === 'historical_order_actual_start_date_formal_schedule_exists'
      )) {
        onSaved('案件資料已變動。請重新開啟「更正排班與薪資」核對最新資料。');
        return;
      }
      if (pending && failure instanceof ApiHttpError && failure.status === 409
        && failure.code === 'historical_attribution_preview_stale') {
        // The server checks for an existing receipt before checking the fingerprint.
        // This conflict means the stored preview can no longer be applied.
        setPending(null);
        setSubmitted(false);
        setAdoptCalculatedAmounts(false);
      }
      setError(failure instanceof Error ? failure.message : '歷史服務歸屬未儲存。');
    } finally {
      setBusy(false);
      onBusyChange(false);
    }
  }
  const title = completed ? '更正排班與薪資' : schedulePeriod ? '多月嫂排班與帳務' : '按月嫂天數拆應付';
  return <section className="historical-attribution-form formal-recommendation-inline-form" aria-label={title}>
    <h3>{title}</h3>
    {hasOfficialDates && !!facts.accounting_pending?.length && <div role="status">
      <p>正式班表已儲存，以下原因使月嫂薪資尚未更新：</p>
      <ul>{facts.accounting_pending.map(code => <li key={code}>{formatAccountingReasonForUser(code, `薪資待核對（${code}）。`)}</li>)}</ul>
    </div>}
    {useCalendar && !hasOfficialDates && <p>尚未建立正式班表；選取的日期會在預覽並確認後儲存。</p>}
    {useCalendar && schedulePeriod && latestSelectedDate && latestSelectedDate > schedulePeriod.end_date &&
      <p role="status">已選日期晚於原結束日。確認儲存後，實際結束日將更新為 {latestSelectedDate}。</p>}
    {useCalendar ? <p>依服務紀錄選取實際服務日，請假日直接跳過。日期不受原起訖日限制。</p>
      : allowDaysOnly && <p>輸入各月嫂可證實的天數。逐日日期待核對時，先依天數處理應付。</p>}
    {!pending ? <fieldset className="historical-attribution-fields" disabled={busy}>
      {canCorrectOrderStart && !correctOrderStart && <button className="btn-secondary-action remediation-action" type="button" onClick={() => setMode('order-start')}>更正全案實際開始日</button>}
      {correctOrderStart && <>
        <p>目前全案實際開始日 {facts.order_actual_start_date ?? '未登記'}</p>
        <label>更正後的全案實際開始日 <input type="date" value={orderStart} onChange={event => setOrderStart(event.target.value)} /></label>
        <button className="btn-secondary-action remediation-action" type="button" onClick={() => setMode('dates')}>返回選擇實際排班日期</button>
      </>}
      {mode === 'dates' && !schedulePeriod && <p role="status">{validationMessage}</p>}
      {schedulePeriod && useCalendar && <OrderCaregiverScheduleCalendars
        caseNo={facts.case_no} actualStartDate={facts.order_actual_start_date ?? schedulePeriod.start_date}
        blocks={rows.map(row => ({ key: row.staff_id, staffId: row.staff_id, name: facts.assignments.find(item => item.staff_id === row.staff_id)?.staff_name }))}
        dates={dates} totalServiceDays={totalServiceDays} historicalDates={{ initialDate: schedulePeriod.start_date, through: today }} allocation={allocation}
        onSelect={selectDate} management={{
          options: [...(directory?.people.values() ?? [])].map(person => ({ staffId: person.id, name: person.name ?? undefined })),
          limit: 20, onAdd: addStaff, onRemove: removeStaff, canRemove: staffId => !originalStaff.has(staffId),
        }} />}
      {allowDaysOnly && rows.map(row => <div key={row.staff_id} className="order-case-action-row">
        <label>{staff.label(row.staff_id, facts.assignments.find(item => item.staff_id === row.staff_id)?.staff_name)} · 服務天數
          <input type="number" min={1} step={1} value={row.actual_service_days || ''}
            onChange={event => setRows(current => current.map(item => item.staff_id === row.staff_id
              ? { ...item, actual_service_days: Number(event.target.value) } : item))} />
        </label>
        {!originalStaff.has(row.staff_id) && <button className="btn-secondary-action remediation-action" type="button" onClick={() => removeStaff(row.staff_id)}>移除</button>}
      </div>)}
      {correctServiceFacts && serviceRows.map(row => <fieldset className="historical-attribution-fields" key={row.assignment_identity}>
        <p>{staff.label(row.staff_id, facts.assignments.find(item => item.staff_id === row.staff_id)?.staff_name)} · 已確認服務天數 {facts.assignments.find(item => item.assignment_identity === row.assignment_identity)?.actual_service_days ?? '待核對'}</p>
        <label><input type="checkbox" checked={row.enabled} onChange={event => setServiceRows(current => current.map(item => item.assignment_identity === row.assignment_identity ? { ...item, enabled: event.target.checked } : item))} />更正 {staff.label(row.staff_id)} 的已確認服務事實</label>
        {row.enabled && <>
          {(['actual_start_date', 'actual_end_date', 'service_start_time', 'service_end_time', 'service_hours_per_day'] as const).map(field => <label key={field}>
            {{ actual_start_date: '實際開始日', actual_end_date: '實際結束日', service_start_time: '開始時間', service_end_time: '結束時間', service_hours_per_day: '每日時數' }[field]}
            <input type={field.includes('date') ? 'date' : field.includes('time') ? 'time' : 'number'} min={field === 'service_hours_per_day' ? 0.5 : undefined} max={field === 'service_hours_per_day' ? 24 : undefined} step={field === 'service_hours_per_day' ? 0.5 : undefined} value={row[field]}
              onChange={event => setServiceRows(current => current.map(item => item.assignment_identity === row.assignment_identity ? { ...item, [field]: event.target.value } : item))} />
          </label>)}
          <label><input type="checkbox" checked={row.service_end_day_offset === 1} onChange={event => setServiceRows(current => current.map(item => item.assignment_identity === row.assignment_identity ? { ...item, service_end_day_offset: event.target.checked ? 1 : 0 } : item))} />結束時間為隔日</label>
        </>}
      </fieldset>)}
      {allowDaysOnly && <><label>新增月嫂 <select value={nextStaff} onChange={event => setNextStaff(Number(event.target.value))}>
        <option value={0}>選擇月嫂</option>
        {[...(directory?.people.values() ?? [])].filter(person => !rows.some(item => item.staff_id === person.id))
          .map(person => <option key={person.id} value={person.id}>{staff.label(person.id)}</option>)}
      </select></label>
      <button className="btn-secondary-action remediation-action" type="button" disabled={!nextStaff || rows.length >= 20} onClick={() => addStaff(nextStaff)}>加入月嫂</button></>}
      {!correctOrderStart && <details>
        <summary>其他更正方式</summary>
        <p>切換方式會保留各方式尚未儲存的內容；只有目前方式會送出預覽。</p>
        {mode !== 'dates' && <button className="btn-secondary-action remediation-action" type="button" onClick={() => setMode('dates')}>返回選擇實際排班日期</button>}
        {facts.lifecycle_status === '歷史訂單－服務完成' && <label><input type="radio" name="historical-correction-mode" checked={correctServiceFacts}
          onChange={() => setMode('service-facts')} />更正實際起訖、服務時段或每日時數</label>}
        {!hasOfficialDates && <label><input type="radio" name="historical-correction-mode" checked={allowDaysOnly}
          onChange={() => setMode('counts')} />只有天數、沒有日期</label>}
      </details>}
      {validationMessage && (useCalendar || mode !== 'dates') && <p role="status">{validationMessage}</p>}
      {!correctOrderStart && <p>排好後填寫依據及原因，再預覽薪資。預覽不會儲存。</p>}
      <label>{correctOrderStart || useCalendar ? '服務日期依據' : correctServiceFacts ? '服務更正依據' : '天數依據'} <input maxLength={500} value={evidence} onChange={event => setEvidence(event.target.value)} /></label>
      <label>更正原因（選填） <input maxLength={500} value={reason} onChange={event => setReason(event.target.value)} /></label>
    </fieldset> : <>
      {pending.preview.official_service_dates?.length ? <><h4>核對正式班表日期</h4>
        <ul>{pending.preview.official_service_dates.map(item => <li key={item.staff_id}>
          {staff.label(item.staff_id, facts.assignments.find(assignment => assignment.staff_id === item.staff_id)?.staff_name)} · {item.service_dates.join('、')}
        </li>)}</ul></> : null}
      {pending.preview.order_actual_start_date_change && <>
        <h4>核對全案實際開始日</h4>
        <p>原日期 {pending.preview.order_actual_start_date_change.before ?? '未登記'}，儲存日期 {pending.preview.order_actual_start_date_change.after}</p>
      </>}
      {!pending.command.order_actual_start_date && <h4>核對月嫂應付</h4>}
      {pending.preview.service_facts.map(item => <p key={item.assignment_identity}>{staff.label(item.after.staff_id)} · 原服務事實 {item.before ? `${item.before.actual_start_date} 至 ${item.before.actual_end_date}，${item.before.service_start_time} 至 ${item.before.service_end_time}，每日 ${item.before.service_hours_per_day} 小時` : '原逐人時段及時數尚未確認'}；更正為 {item.after.actual_start_date} 至 {item.after.actual_end_date}，{item.after.service_start_time} 至 {item.after.service_end_time}{item.after.service_end_day_offset ? ' 隔日' : ''}，每日 {item.after.service_hours_per_day} 小時。</p>)}
      {pending.command.service_facts?.length ? <p>客戶應收差額 NT$ {pending.preview.client_delta_ntd === null ? '待核對' : pending.preview.client_delta_ntd.toLocaleString('zh-TW')}；補助差額 NT$ {pending.preview.subsidy_delta_ntd === null ? '待核對' : pending.preview.subsidy_delta_ntd.toLocaleString('zh-TW')}。{pending.preview.accounting_pending.length > 0 && `待核對：${pending.preview.accounting_pending.join('、')}`}</p> : null}
      <p>更正依據：{pending.command.evidence}；更正原因：{pending.reason}</p>
      {pending.preview.caregivers.map(item => <div key={item.staff_id}>
        <p>{staff.label(item.staff_id)} · {item.actual_service_days === null ? '服務天數待核對' : `${item.actual_service_days} 日`} · {pending.preview.accounting_pending.length > 0 ? '更正後應付試算' : '更正後應付'} {item.entitlement_ntd === null ? '待核對' : `NT$ ${item.entitlement_ntd.toLocaleString('zh-TW')}`}
           {' · 原應付 '}{item.previous_entitlement_ntd == null ? '待核對' : `NT$ ${item.previous_entitlement_ntd.toLocaleString('zh-TW')}`} · 差額 {item.delta_ntd == null ? '待核對' : `NT$ ${item.delta_ntd.toLocaleString('zh-TW')}`}</p>
        {!pending.preview.paid_obligations.some(paid => paid.staff_id === item.staff_id) && <p>已付：待核對 · 待付：待核對 · 本次新增應追回：待核對</p>}
        {!pending.preview.funding.some(funding => funding.staff_id === item.staff_id) && <p>原核銷：待核對</p>}
      </div>)}
      {pending.preview.accounting_pending.includes('historical_attribution_actual_payout_evidence_missing') &&
        <p>服務天數可先儲存。原款項缺可核對的實付與核銷連結，補齊後請重新預覽帳務。</p>}
      {pending.preview.paid_obligations.map((item, index) => <p key={index}>{staff.label(item.staff_id)} · 已付 NT$ {item.paid_ntd.toLocaleString('zh-TW')} · 待付 NT$ {item.remaining_payable_ntd.toLocaleString('zh-TW')} · 本次新增應追回 NT$ {item.new_recovery_ntd.toLocaleString('zh-TW')}</p>)}
      {pending.preview.reopen_accounting && <p>確認後由原帳務流程承接差額，保留原服務完工紀錄。</p>}
      {pending.preview.manual_amounts.map((item, index) => <p key={index}>{staff.label(item.staff_id)} · 原人工金額 NT$ {item.manual_ntd.toLocaleString('zh-TW')} · 原系統計算 NT$ {item.previous_calculated_ntd.toLocaleString('zh-TW')}</p>)}
      {pending.preview.funding.map(item => <p key={`${item.staff_id}:${item.funding_kind}`}>{staff.label(item.staff_id)} · {item.funding_kind === 'client' ? '自備款' : '補助款'} · 應付 NT$ {item.entitlement_ntd.toLocaleString('zh-TW')} · 原核銷 NT$ {item.settled_ntd.toLocaleString('zh-TW')} · {item.due_date ?? '付款日待確認'}</p>)}
      {pending.preview.manual_amounts.length > 0 && <label>
        <input type="checkbox" checked={adoptCalculatedAmounts} disabled={busy || submitted}
          onChange={event => setAdoptCalculatedAmounts(event.target.checked)} />採用拆分後的新計算金額
      </label>}
      {!submitted && <button className="btn-secondary-action remediation-action" type="button" disabled={busy} onClick={() => setPending(null)}>返回編輯</button>}
    </>}
    <button className="btn-primary-action remediation-action" type="button" disabled={busy || (!!pending?.preview.manual_amounts.length && !adoptCalculatedAmounts) || (!pending && (!canPreview || !evidence.trim()))}
      onClick={() => void submit()}>{submitted ? '以原操作重新確認'
        : pending ? (pending.command.service_dates_by_staff ? '確認儲存班表與薪資' : '確認更正')
          : correctOrderStart ? '預覽實際開始日更正' : useCalendar ? '預覽班表與薪資' : '預覽帳務影響'}</button>
    {error && <p role="alert">{error}</p>}
  </section>;
}
