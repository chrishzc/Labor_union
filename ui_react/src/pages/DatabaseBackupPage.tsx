import { ManagementPageHeader } from '../components/ManagementPageHeader';
import { useEffect, useState } from 'react';
import { Database, Save } from 'lucide-react';
import { databaseBackupClient as client, type DatabaseBackupStatus } from '../api/database_backup_client';
import { ApiHttpError } from '../api/shared/typed_errors';
import { useUnsavedDraft } from '../components/UnsavedChanges';
import { UbuntuOpsPage } from "./UbuntuOpsPage";
import { ubuntuOpsClient } from "../api/ubuntu_ops_client";
import './DatabaseBackupPage.css';

const localDate = (value: string | null) => value ? new Date(value).toLocaleString('zh-TW', { timeZone: 'Asia/Taipei' }) : '尚無成功備份';

function WindowsDatabaseBackupPage() {
  const [status, setStatus] = useState<DatabaseBackupStatus | null>(null);
  const [time, setTime] = useState('18:00');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [stale, setStale] = useState(false);
  const [notice, setNotice] = useState('');
  useUnsavedDraft('每日資料庫備份時間', { '備份時間': time }, { baseline: { '備份時間': status?.time ?? '18:00' }, enabled: !!status, busy });

  useEffect(() => {
    let active = true;
    client.read().then(data => { if (active) { setStatus(data); setTime(data.time); } })
      .catch(() => { if (active) setError('無法讀取備份狀態，請稍後重新開啟此頁。'); });
    return () => { active = false; };
  }, []);

  async function save() {
    if (!status || busy || stale || !status.configured || !status.storage_ready) return;
    setBusy(true); setError(''); setNotice('');
    try {
      const data = await client.save(time, status.version);
      setStatus(data); setTime(data.time); setNotice(`已設定每天 ${data.time} 自動備份。`);
    } catch (cause) {
      if (cause instanceof ApiHttpError && cause.status === 422) {
        setError('請確認每天執行時間是否為有效時刻。原輸入已保留。');
      } else if (cause instanceof ApiHttpError && (cause.status === 401 || cause.status === 403)) {
        setError('目前帳號無法設定備份排程，請核對登入與權限。');
      } else if (cause instanceof ApiHttpError && cause.status === 409 && cause.code === 'backup_schedule_stale') {
        setStale(true);
        setError('備份排程已更新。請重新載入備份排程，原輸入已保留。');
      } else {
        setStale(true);
        setError('無法確認備份時間是否已儲存。請重新載入備份排程核對，原輸入已保留。');
      }
    } finally { setBusy(false); }
  }

  async function reloadLatestSchedule() {
    if (busy || !stale) return;
    setBusy(true);
    try {
      const data = await client.read();
      setStatus(data);
      setStale(false);
      setError('');
      setNotice('已讀取目前排程。請核對目前排程與你輸入的時間，再決定是否儲存。');
    } catch {
      setError('無法讀取最新備份排程。請重試，原輸入已保留。');
    } finally {
      setBusy(false);
    }
  }

  return <>
  <ManagementPageHeader title={<><Database size={24} aria-hidden="true" />資料庫備份</>} description="每天保留一份資料，供需要時復原。" />
  <div className="database-backup-page">
    {error && <div className="backup-message backup-error" role="alert">{error}</div>}
    {notice && <div className="backup-message backup-success" role="status">{notice}</div>}
    {!status && !error && <p role="status">正在讀取備份狀態…</p>}
    {status && <>
      <section className="backup-card" aria-labelledby="backup-status-title">
        <h2 id="backup-status-title">備份狀態</h2>
        <dl><div><dt>每日自動備份</dt><dd>{status.enabled ? `每天 ${status.time}` : '尚未啟用'}</dd></div>
          <div><dt>最近成功備份</dt><dd>{localDate(status.last_backup)}</dd></div></dl>
        <p className={status.storage_ready ? '' : 'backup-message backup-error'} role={status.storage_ready ? undefined : 'alert'}>{status.storage_message}</p>
        {!status.storage_ready && <p>請維護人員確認 NAS 備份區可連線後，再重新開啟此頁設定備份時間。</p>}
        <p>正式備份依月份存放在 NAS「05_資料庫冷備份」區，採壓縮與校驗格式。NAS 無法使用時會停止，不會改存本機。</p>
        <p>新版每日排程備份採滾動保存：最近 14 天全部保留，最近 8 週每週保留最新一份，最近 12 個月每月保留最新一份。同一份符合多項時只存一份，取最長期限。</p>
        <p>每週以週一開始，月份依臺灣日曆，當週及當月包含在保存期間內。只有新備份成功並通過檢查後，才清理過期的排程備份；既有備份、手動及升級前備份不自動刪除。</p>
        {!status.disaster_recovery_ready && <p>正式復原演練與備份隔離性仍待維護人員驗收。</p>}
        {status.last_result?.status === 'failed' && <p className="backup-message backup-error" role="alert">最近一次備份失敗，請通知維護人員。先前成功的備份仍保留。</p>}
        {status.last_result?.status === 'passed' && status.last_result.message && <p role="status">{status.last_result.message}</p>}
      </section>
      <section className="backup-card" aria-labelledby="backup-schedule-title">
        <h2 id="backup-schedule-title">每日備份時間</h2>
        {!status.configured && <p className="backup-message">尚未完成正式電腦的 NAS 備份設定，請由維護人員設定一次後再啟用。</p>}
        <p>請選電腦開機且已登入 Windows 的時段。若因關機錯過備份，下次登入後會補做。</p>
        <form onSubmit={event => { event.preventDefault(); void save(); }}>
          <label htmlFor="daily-backup-time">每天執行時間</label>
          <div className="backup-time-row"><input id="daily-backup-time" type="time" required value={time} disabled={busy || !status.configured || !status.storage_ready} onChange={event => setTime(event.target.value)} />
            <button type="submit" disabled={busy || stale || !status.configured || !status.storage_ready || !time}><Save size={17} aria-hidden="true" />{busy ? '儲存中…' : status.enabled ? '儲存時間' : '啟用每日備份'}</button></div>
        </form>
        {stale && <div className="backup-time-row backup-schedule-reload"><button type="button" disabled={busy} onClick={() => void reloadLatestSchedule()}>重新載入備份排程</button></div>}
      </section>
      <section className="backup-card"><h2>需要升級或復原時</h2><p>請先停止工會系統，使用電腦上的「資料庫安全升級」或「復原資料庫備份」腳本，依中文提示操作。這兩項操作需要人工確認。</p>
        <p>備份包含資料庫資料。照片、附件及登入驗證金鑰，請依正式電腦的備份安排一併保存。</p></section>
    </>}
  </div></>;
}

export function DatabaseBackupPage() {
  const [platform, setPlatform] = useState<'linux' | 'legacy' | 'error' | null>(null);
  useEffect(() => {
    let active = true;
    ubuntuOpsClient.availability().then(data => {
      if (active) setPlatform(data.available ? 'linux' : 'legacy');
    }).catch((cause: unknown) => {
      if (active) setPlatform(cause instanceof ApiHttpError && cause.status === 404 ? 'legacy' : 'error');
    });
    return () => { active = false; };
  }, []);
  if (platform === 'linux') return <UbuntuOpsPage />;
  if (platform === 'legacy') return <WindowsDatabaseBackupPage />;
  return platform === 'error'
    ? <p role="alert">無法確認主機維運功能，請稍後重新開啟此頁。</p>
    : <p role="status">正在讀取主機維運功能…</p>;
}
