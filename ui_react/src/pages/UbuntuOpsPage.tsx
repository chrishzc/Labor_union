import { useEffect, useRef, useState, type ReactNode } from 'react';
import { ManagementPageHeader } from '../components/ManagementPageHeader';
import { useUnsavedDraft } from '../components/UnsavedChanges';
import { ubuntuOpsClient as api, type Backup, type Drive, type Operation, type Schedule, type UpdateMode, type Updater } from '../api/ubuntu_ops_client';
import { ApiHttpError } from '../api/shared/typed_errors';
import './UbuntuOpsPage.css';


function useStatus<T>(read: () => Promise<T>) {
  const [status, setStatus] = useState<T | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    read().then(value => { if (active) setStatus(value); })
      .catch(() => { if (active) setError('無法讀取狀態，請重新載入頁面。'); });
    return () => { active = false; };
  }, [read]);
  return { status, setStatus, error };
}

function Card({ title, error, children }: { title: string; error?: string; children: ReactNode }) {
  return <section className="ubuntu-ops-card"><h2>{title}</h2>
    {error && <p role="alert" className="ubuntu-ops-error">{error}</p>}
    {children}
  </section>;
}

function errorCopy(cause: unknown) {
  if (cause instanceof ApiHttpError && cause.status === 403) return '目前帳號無權執行這項操作。';
  if (cause instanceof ApiHttpError && cause.status === 422) return '輸入不符合要求，請重新核對。';
  if (cause instanceof ApiHttpError && cause.status === 409) return '狀態已變更，或另一項維運工作正在執行。請重新載入狀態。';
  return '無法確認操作結果，請先重新讀取狀態。';
}

function useMutation() {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const inflight = useRef(false);
  const [error, setError] = useState('');
  async function perform(action: () => Promise<void>, success = '') {
    if (inflight.current) return;
    inflight.current = true;
    setBusy(true); setError(''); setNotice('');
    try { await action(); setNotice(success); }
    catch (cause) { setError(errorCopy(cause)); }
    finally { inflight.current = false; setBusy(false); }
  }
  return { busy, notice, error, perform };
}

function ScheduleForm(props: (
  { area: 'backup'; status: Schedule } | { area: 'updater'; status: Updater }
) & { reload: () => Promise<void>; disabled?: boolean }) {
  const { area, status, reload, disabled } = props;
  const configuredMode: UpdateMode = props.area === 'updater' && props.status.mode === 'auto' ? 'auto' : 'notify';
  const [mode, setMode] = useState<UpdateMode>(configuredMode);
  const [enabled, setEnabled] = useState(status.enabled);
  const [time, setTime] = useState(status.time);
  const [stale, setStale] = useState(false);
  const m = useMutation();
  const label = area === 'backup' ? '每日自動備份' : '每日檢查更新';
  const draft = { enabled, time, ...(area === 'updater' ? { mode } : {}) };
  const baseline = { enabled: status.enabled, time: status.time, ...(area === 'updater' ? { mode: configuredMode } : {}) };
  useUnsavedDraft(label, draft, { baseline, busy: m.busy });
  const autoBlocked = props.area === 'updater' && enabled && mode === 'auto'
    && (!props.status.configured || !props.status.hooks_ready);
  return <form onSubmit={event => {
    event.preventDefault();
    if (stale || disabled || autoBlocked) return;
    void m.perform(async () => {
      try {
        await api.schedule(area, { ...draft, expected_version: status.version });
        await reload();
      } catch (cause) {
        setStale(true);
        throw cause;
      }
    }, '已儲存排程。');
  }}>
    <div className="ubuntu-ops-form-row">
      <label className="ubuntu-ops-toggle"><input className="ubuntu-ops-checkbox" type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} disabled={m.busy || disabled} /> 啟用{label}</label>
      <label className="ubuntu-ops-field">{label}時間（台北） <input className="ubuntu-ops-input" type="time" required value={time} onChange={e => setTime(e.target.value)} disabled={m.busy || disabled} /></label>
      {area === 'updater' && <label className="ubuntu-ops-field">更新模式
        <select className="ubuntu-ops-input" value={mode} onChange={e => setMode(e.target.value === 'auto' ? 'auto' : 'notify')} disabled={m.busy || disabled}>
          <option value="notify">只檢查，不安裝</option>
          <option value="auto">發現新版時自動安裝</option>
        </select>
      </label>}
      <button className="ubuntu-ops-primary" disabled={m.busy || stale || disabled || !time || autoBlocked}>儲存{label}排程</button>
      {stale && <button className="ubuntu-ops-secondary" type="button" disabled={m.busy} onClick={() => void m.perform(async () => { await reload(); setStale(false); }, '已讀取最新排程。原輸入已保留。')}>重新載入{label}排程</button>}
    </div>
    {area === 'updater' && mode === 'auto' && <p>自動安裝僅套用已驗證簽章的新版，更新期間可能短暫中斷服務；備份與資料庫檢查未通過時停止，啟動失敗時嘗試回滾。</p>}
    {autoBlocked && <p role="alert">更新來源或安全步驟尚未就緒，無法啟用自動安裝。</p>}
    {m.error && <p role="alert">{m.error}</p>}{m.notice && <p role="status">{m.notice}</p>}
  </form>;
}

const localTime = (t?: string | null) => t ? new Date(t).toLocaleString('zh-TW', { timeZone: 'Asia/Taipei' }) : '尚無時間紀錄';
const resultLabel = (status: string) => ({ passed: '成功', succeeded: '成功', success: '成功', failed: '失敗', rolled_back: '已回滾', running: '執行中', available: '有新版', current: '目前已是最新版本' })[status] ?? status;
const UPDATER_ERROR_LABELS: Record<string, string> = {
  schema_gate_failed: '資料庫結構檢查未通過（此版本包含資料庫變更，請先於主機執行資料庫 migration 後再更新）',
  schema_migrate_failed: '受控資料庫遷移未通過（本次更新已停止，請核對快照與資料庫狀態，必要時交由主機管理者人工維護）',
  candidate_health_failed: '新版本啟動健康檢查未通過，已自動回滾',
  stale_version: '版本狀態已變更，請重新檢查更新',
  update_worker_interrupted: '更新作業中斷，請先確認主機服務狀態',
  update_failed: '更新未完成，請檢查主機更新日誌',
};
export const updaterErrorLabel = (error?: string | null): string => (error ? (UPDATER_ERROR_LABELS[error] ?? error) : '');
function StatusResult({ value }: { value?: { status: string; time?: string | null; message?: string | null } | null }) {
  return <p>{value ? <>{resultLabel(value.status)}，{localTime(value.time)}{value.message ? `。 ${value.message}` : ''}</> : '尚無執行紀錄'}</p>;
}

type BackupTracking = { previousFinishedAt: string | null; startedAt: number; until: number; interruptedStart: boolean };
export type BackupPollOutcome = 'waiting' | 'succeeded' | 'failed';
export const backupPollResult = (status: Backup, previousFinishedAt: string | null): BackupPollOutcome => {
  if (!status.last_run || status.last_run.finished_at === previousFinishedAt) return 'waiting';
  return ['passed', 'succeeded', 'success'].includes(status.last_run.status) ? 'succeeded' : 'failed';
};

function BackupCard() {
  const { status, setStatus, error } = useStatus<Backup>(api.backup);
  const [confirm, setConfirm] = useState(false);
  const [tracking, setTracking] = useState<BackupTracking | null>(null);
  const [pollOutcome, setPollOutcome] = useState<'succeeded' | 'failed' | 'timeout' | null>(null);
  const m = useMutation();
  const reload = async () => {
    const next = await api.backup();
    setStatus(next);
    if (tracking) {
      const outcome = backupPollResult(next, tracking.previousFinishedAt);
      if (outcome !== 'waiting') {
        setTracking(null);
        setPollOutcome(outcome);
      }
    }
  };
  useEffect(() => {
    if (!tracking) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    const deadline = setTimeout(() => {
      active = false;
      clearTimeout(timer);
      setTracking(null);
      setPollOutcome('timeout');
    }, Math.max(0, tracking.until - Date.now()));
    const run = async () => {
      try {
        const next = await api.backup();
        if (!active) return;
        setStatus(next);
        const outcome = backupPollResult(next, tracking.previousFinishedAt);
        if (outcome !== 'waiting') {
          setTracking(null);
          setPollOutcome(outcome);
          return;
        }
      } catch (cause) {
        if (!active) return;
        if (cause instanceof ApiHttpError && (cause.status === 401 || cause.status === 403)) {
          setTracking(null);
          setPollOutcome('timeout');
          return;
        }
      }
      if (active) timer = setTimeout(() => void run(), 4000);
    };
    timer = setTimeout(() => void run(), 4000);
    return () => { active = false; clearTimeout(timer); clearTimeout(deadline); };
  }, [setStatus, tracking]);

  const busyOrTracking = m.busy || Boolean(tracking);
  const latestArchive = status?.recent_backups[0] ?? null;
  return <Card title="每日自動備份" error={error}>
    {status && <>
      <p>{status.enabled ? `每日 ${status.time}（台北）` : '每日排程未啟用'}，本機保留 {status.retention} 份</p>
      <p>最近一次備份</p><StatusResult value={status.last_run && { status: status.last_run.status, time: status.last_run.finished_at }} />
      <ul className="ubuntu-ops-archives">{status.recent_backups.map(file => <li key={file.archive}>{file.archive}，{file.bytes.toLocaleString()} bytes，{localTime(file.created_at)}，{file.uploaded ? '已上傳' : '尚未上傳'}</li>)}</ul>
      <ScheduleForm area="backup" status={status} reload={reload} disabled={Boolean(tracking)} />
      <p>備份會短暫暫停服務以確保資料一致。</p>
      <div className="ubuntu-ops-actions">
        <button className={confirm ? "ubuntu-ops-secondary" : "ubuntu-ops-primary"} type="button" disabled={busyOrTracking} onClick={() => setConfirm(true)}>立即執行備份</button>
        {confirm && <><button className="ubuntu-ops-primary" type="button" disabled={busyOrTracking} onClick={() => {
          const previousFinishedAt = status.last_run?.finished_at ?? null;
          setConfirm(false);
          setPollOutcome(null);
          void m.perform(async () => {
            try {
              await api.run();
              const startedAt = Date.now();
              setTracking({ previousFinishedAt, startedAt, until: startedAt + 300000, interruptedStart: false });
            } catch (cause) {
              if (cause instanceof ApiHttpError && [403, 409, 422].includes(cause.status)) throw cause;
              const startedAt = Date.now();
              setTracking({ previousFinishedAt, startedAt, until: startedAt + 300000, interruptedStart: true });
            }
          });
        }}>確認開始備份</button>
        <button className="ubuntu-ops-secondary" type="button" onClick={() => setConfirm(false)}>取消</button></>}
        <button className="ubuntu-ops-secondary" type="button" disabled={m.busy} onClick={() => void m.perform(reload)}>重新整理備份狀態</button>
      </div>
      {tracking && <p role="status">{tracking.interruptedStart ? '已送出備份要求；服務可能已短暫暫停進行備份，系統將自動輪詢結果。' : '正在執行備份並短暫暫停服務（約 1～2 分鐘），完成後將自動更新狀態，請勿關閉分頁。'}</p>}
      {!tracking && pollOutcome === 'succeeded' && <p role="status">備份完成{latestArchive ? `（${latestArchive.uploaded ? '已上傳雲端硬碟' : '尚未上傳雲端硬碟'}）` : ''}。</p>}
      {!tracking && pollOutcome === 'failed' && <p role="alert">備份失敗，請檢查主機備份日誌。</p>}
      {!tracking && pollOutcome === 'timeout' && <p role="alert">尚未確認備份結果，請稍後按「重新整理備份狀態」確認。</p>}
      {m.notice && <p role="status">{m.notice}</p>}{m.error && <p role="alert">{m.error}</p>}
    </>}
  </Card>;
}

function DriveForm({ status, reload }: { status: Drive; reload: () => Promise<void> }) {
  const [driveId, setDriveId] = useState(status.drive_id ?? '');
  const [folderId, setFolderId] = useState(status.folder_id ?? '');
  const [stale, setStale] = useState(false);
  const m = useMutation();
  useUnsavedDraft('Google 共用雲端硬碟設定', { driveId, folderId }, {
    baseline: { driveId: status.drive_id ?? '', folderId: status.folder_id ?? '' }, busy: m.busy,
  });
  return <>
    <form onSubmit={event => {
      event.preventDefault();
      if (stale) return;
      void m.perform(async () => {
        try {
          await api.saveDrive({ drive_id: driveId, folder_id: folderId, expected_version: status.version });
          await reload();
        } catch (cause) { setStale(true); throw cause; }
      }, '已儲存共用雲端硬碟設定。');
    }}>
      <div className="ubuntu-ops-form-row">
        <label className="ubuntu-ops-field">共用雲端硬碟 ID <input className="ubuntu-ops-input" value={driveId} onChange={e => setDriveId(e.target.value)} required disabled={m.busy} /></label>
        <label className="ubuntu-ops-field">資料夾 ID <input className="ubuntu-ops-input" value={folderId} onChange={e => setFolderId(e.target.value)} required disabled={m.busy} /></label>
        <button className="ubuntu-ops-primary" disabled={m.busy || stale}>儲存雲端設定</button>
        {stale && <button className="ubuntu-ops-secondary" type="button" onClick={() => void m.perform(async () => { await reload(); setStale(false); }, '已讀取最新設定。原輸入已保留。')} disabled={m.busy}>重新載入雲端設定</button>}
      </div>
    </form>
    <label className="ubuntu-ops-field">上傳 Service Account JSON <input className="ubuntu-ops-file" type="file" disabled={m.busy} accept=".json,application/json" onChange={event => {
      const field = event.currentTarget;
      const file = field.files?.[0];
      field.value = '';
      if (!file) return;
      void m.perform(async () => {
        if (file.size > 16384) throw new ApiHttpError(422, 'invalid_credential', '');
        let credentials: unknown;
        try { credentials = JSON.parse(await file.text()); }
        catch { throw new ApiHttpError(422, 'invalid_credential', ''); }
        await api.installCredentials(credentials, status.version);
        await reload();
      }, '已安裝憑證。');
    }} /></label>
    <div className="ubuntu-ops-actions"><button className="ubuntu-ops-secondary" type="button" disabled={m.busy || !status.configured || !status.credential_configured}
      onClick={() => void m.perform(async () => { await api.checkDrive(); await reload(); })}>測試連線</button></div>
    {m.notice && <p role="status">{m.notice}</p>}{m.error && <p role="alert">{m.error}</p>}
  </>;
}

function DriveCard() {
  const { status, setStatus, error } = useStatus<Drive>(api.drive);
  return <Card title="Google 共用雲端硬碟設定" error={error}>
    {status && <>
      <p>共用雲端硬碟：{status.drive_id ?? '未設定'}，資料夾：{status.folder_id ?? '未設定'}</p>
      <p>服務帳戶：{status.credential_configured ? status.client_email ?? '已安裝憑證' : '未設定'}</p>
      <p>最近上傳：{status.last_upload ? `${status.last_upload.archive}，${localTime(status.last_upload.created_at)}` : '尚無上傳紀錄'}</p>
      <p>最近連線測試</p><StatusResult value={status.last_test && { status: status.last_test.status, time: status.last_test.checked_at, message: status.last_test.error }} />
      <DriveForm status={status} reload={async () => setStatus(await api.drive())} />
    </>}
  </Card>;
}

type Tracking = { id: string; target: string; until: number };
type PollResult = 'waiting' | 'unknown' | Operation;
export const updateResult = (status: Updater, tracking: Tracking): PollResult => {
  const o = status.operation;
  if (!o || o.operation_id !== tracking.id || o.target_version !== tracking.target || o.status === 'running') return 'waiting';
  if (o.status === 'succeeded' && status.current !== tracking.target) return 'unknown';
  return o;
};

function UpdaterCard() {
  const { status, setStatus, error } = useStatus<Updater>(api.updater);
  const [confirm, setConfirm] = useState<{ current: string; target: string } | null>(null);
  const [tracking, setTracking] = useState<Tracking | null>(null);
  const [poll, setPoll] = useState<PollResult | null>(null);
  const [applyUnknown, setApplyUnknown] = useState(false);
  const submitted = useRef<Tracking | null>(null);
  const m = useMutation();
  const reload = async () => { setStatus(await api.updater()); };
  useEffect(() => {
    if (!tracking) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    const deadline = setTimeout(() => {
      active = false;
      clearTimeout(timer);
      setTracking(null); setPoll('unknown');
    }, Math.max(0, tracking.until - Date.now()));
    const run = async () => {
      try {
        const next = await api.updater();
        if (!active) return;
        setStatus(next);
        const result = updateResult(next, tracking);
        if (result !== 'waiting') { setTracking(null); setPoll(result); return; }
      } catch (cause) {
        if (!active) return;
        if (cause instanceof ApiHttpError && cause.status !== 502 && cause.status !== 503) {
          setTracking(null); setPoll('unknown'); return;
        }
      }
      if (active) timer = setTimeout(() => void run(), 4000);
    };
    timer = setTimeout(() => void run(), 4000);
    return () => { active = false; clearTimeout(timer); clearTimeout(deadline); };
  }, [setStatus, tracking]);

  const target = status?.last_check?.status === 'available' ? status.last_check.target_version : null;
  const ready = !!(status?.configured && status.current && target && target !== status.current && status.hooks_ready && status.check_fresh && status.missing_hooks.length === 0);
  const blocked = !!tracking || status?.operation?.status === 'running' || applyUnknown || poll === 'unknown';
  const accepted = poll && typeof poll !== 'string' ? poll : null;
  return <Card title="系統版本與更新檢查" error={error}>
    {status && <>
      <p>目前版本：{status.current ?? '未知'}；上一版：{status.previous ?? '無'}</p>
      <p>{status.enabled ? `每日 ${status.time}（台北）檢查新版` : '每日檢查未啟用'}。{status.mode === 'auto' ? '排程發現新版時自動安裝。' : status.mode === 'notify' ? '排程只檢查，不安裝。' : '更新模式未知，請核對設定。'}</p>
      <p>{status.configured ? `來源：${status.base_url ?? '未知'}；通道：${status.channel ?? '未知'}；模式：${status.mode ?? '未知'}` : '更新來源未就緒'}</p>
      <p>公鑰：{status.public_key_ready ? '已設定' : '未設定'}；下載金鑰：{status.download_key_ready ? '已設定' : '未設定'}</p>
      {!status.check_fresh && target && <p>新版檢查結果已過期，請重新檢查。</p>}
      {status.operation && !tracking && <p>最近更新：{status.operation.target_version}，{resultLabel(status.operation.status)}{status.operation.error ? `（${updaterErrorLabel(status.operation.error)}）` : ''}。</p>}
      {!!status.missing_hooks.length && <p>缺少安全步驟：{status.missing_hooks.join('、')}</p>}
      <StatusResult value={status.last_check && { status: status.last_check.status, time: status.last_check.checked_at }} />
      {target && <p>可更新版本：{target}</p>}
      <ScheduleForm area="updater" status={status} reload={reload} disabled={blocked} />
      <div className="ubuntu-ops-actions">
        <button className="ubuntu-ops-secondary" type="button" disabled={m.busy || blocked || !status.configured} onClick={() => void m.perform(async () => { await api.checkUpdate(); await reload(); })}>立即檢查更新</button>
        {target && <button className={confirm ? "ubuntu-ops-secondary" : "ubuntu-ops-primary"} type="button" disabled={m.busy || blocked || !ready} onClick={() => {
          if (status.current) setConfirm({ current: status.current, target });
        }}>手動更新至 {target}</button>}
        {(applyUnknown || poll === 'unknown' || status.operation?.status === 'running') && !tracking &&
          <button className="ubuntu-ops-secondary" type="button" disabled={m.busy} onClick={() => void m.perform(async () => {
            const latest = await api.updater();
            setStatus(latest);
            const op = latest.operation;
            if (op && submitted.current) {
              const pending = { ...submitted.current, until: Date.now() + 180000 };
              const outcome = updateResult(latest, pending);
              setPoll(outcome);
              if (outcome === 'waiting') setTracking(pending);
            }
            // If the acknowledgement was lost, the operation ID is unknown. Only show the server status.
          })}>查詢更新結果</button>}
      </div>
      {confirm && <div className="ubuntu-ops-confirm" role="region" aria-label="確認手動更新">
        <p>目前 {confirm.current} → 目標 {confirm.target}。系統可能中斷約 1 分鐘；若更新失敗，系統會嘗試回滾。</p>
        <div className="ubuntu-ops-actions">
          <button className="ubuntu-ops-primary" type="button" disabled={m.busy || blocked} onClick={() => {
            if (m.busy || blocked) return;
            const currentConfirm = confirm;
            setConfirm(null); setPoll(null);
            void m.perform(async () => {
              try {
                const operation = await api.apply({ target_version: currentConfirm.target, expected_current_version: currentConfirm.current });
                if (operation.target_version !== currentConfirm.target) { setApplyUnknown(true); setPoll('unknown'); return; }
                submitted.current = { id: operation.operation_id, target: currentConfirm.target, until: Date.now() + 180000 };
                setTracking(submitted.current);
                setPoll('waiting');
              } catch (cause) {
                if (!(cause instanceof ApiHttpError) || cause.status >= 500) {
                  setApplyUnknown(true); setPoll('unknown');
                }
                throw cause;
              }
            });
          }}>確認更新</button>
          <button className="ubuntu-ops-secondary" type="button" onClick={() => setConfirm(null)}>取消</button>
        </div>
      </div>}
      {m.error && <p role="alert">{m.error}</p>}
      {tracking && <p role="status">正在更新與重啟服務，請勿關閉分頁。</p>}
      {poll === 'unknown' && <p role="alert">更新狀態未知。請先查詢結果，不要重送更新。</p>}
      {accepted?.status === 'succeeded' && <div className="ubuntu-ops-actions"><p role="status">已更新至 {accepted.target_version}</p><button className="ubuntu-ops-secondary" type="button" onClick={() => window.location.reload()}>重新載入頁面</button></div>}
      {accepted && (accepted.status === 'rolled_back' || accepted.status === 'failed') &&
        <p role="alert">{accepted.status === 'rolled_back' ? '更新失敗，已回滾。' : '更新失敗。'}目前運作版本：{status.current ?? '未知'}。{updaterErrorLabel(accepted.error)}</p>}
    </>}
  </Card>;
}

export function UbuntuOpsPage() {
  return <>
    <ManagementPageHeader title="系統備份與維運" description="管理 Ubuntu 主機的備份、異地備份和版本。" />
    <div className="ubuntu-ops-page">
      <BackupCard /><DriveCard /><UpdaterCard />
    </div>
  </>;
}
