import { useUnsavedDraft, useUnsavedNavigation } from './UnsavedChanges';
import { useStaffIdentityLabels } from './StaffIdentityProvider';
/**
 * File: LineIdentityWorkbench.tsx
 * Description: 以三個任務分頁呈現真實 LINE 身分查詢、角色限定維護、人工審核與待配對流程。
 */
import { useEffect, useEffectEvent, useRef, useState } from 'react';
import { RefreshCw, Search } from 'lucide-react';
import type { LineIdentityClient } from '../api/line_identity/line_identity_client';
import { LineIdentityClientError } from '../api/line_identity/line_identity_errors';
import type {
  LineBindingSubjectType, LineIdentityBindingSort, LineIdentityBindingView, LineIdentityBindingPageView,
  LineIdentityCandidate,
  LineIdentityCandidatePage, LineIdentityReplacementPreviewView,
  LineIdentityReviewView, LineIdentityReviewPageView, LineIdentityReviewDecision,
  LineIdentityReviewPreviewView, LineIdentityReviewType, LineIdentityRoleCounts, UnboundPairingCandidatesView,
  UnboundProvisionalCandidate, UnboundOrderCandidate,
} from '../api/line_identity/line_identity_schemas';
import { adaptLineIdentityReplacementPreview, adaptLineIdentityRevocationPreview, maskLineUserId } from '../adapters/line_identity/line_identity_adapter';
import { Drawer } from './Drawer';
import './LineIdentityWorkbench.css';

type Client = Partial<LineIdentityClient>;
type Section = 'bindings' | 'reviews' | 'pairing';
const roles: Record<LineBindingSubjectType, string> = { customer: '客戶', staff: '月嫂', admin: '內部人員' };
const rolePillOrder: readonly LineBindingSubjectType[] = ['staff', 'customer', 'admin'];
const sortOptions: readonly { value: LineIdentityBindingSort; label: string }[] = [
  { value: 'updated_desc', label: '排序：更新時間（由新到舊）' },
  { value: 'updated_asc', label: '排序：更新時間（由舊到新）' },
  { value: 'code_asc', label: '排序：編號（由小到大）' },
  { value: 'code_desc', label: '排序：編號（由大到小）' },
];
const isValidSort = (value: string | null): value is LineIdentityBindingSort =>
  value === 'updated_desc' || value === 'updated_asc' || value === 'code_asc' || value === 'code_desc';
const reviewTypes = { client_rebind: '客戶重新綁定', staff_verification: '月嫂身分驗證', admin_binding: '內部人員綁定' };
const reviewTypeFilters = ['client_rebind', 'admin_binding'] as const;
const pageSize = 25;
const menuSyncRefreshIntervalMs = 2000;
const identity = () => globalThis.crypto.randomUUID();
const reference = (item: LineIdentityBindingView | LineIdentityCandidate) => item.subject_type === 'staff' ? '月嫂' : item.subject_display_reference || `${roles[item.subject_type]} #${item.subject_reference}`;
const phone = (value: string) => value.length > 4 ? `${value.slice(0, 2)}••••${value.slice(-3)}` : '••••';
function date(value?: string | null) {
  if (!value) return '—';
  const normalized = /(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value : `${value.replace(' ', 'T')}Z`;
  const parsed = new Date(normalized);
  return Number.isNaN(parsed.getTime()) ? '—' : parsed.toLocaleString('zh-TW', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Taipei' });
}
function errorText(error: unknown) {
  if (error instanceof LineIdentityClientError) {
    if (error.outcomeUnknown) return '操作結果尚未確認，請重新查詢最新狀態，避免重複提交。';
    if (error.code === 'UNAUTHENTICATED') return '登入已失效，請重新登入。';
    if (error.code === 'FORBIDDEN') return '目前帳號沒有執行這項操作的權限。請聯絡具權限的管理員處理。';
    if (error.domainCode === 'line_identity_menu_role_not_active') return '這個帳號目前未使用此身分，請先在 LINE 選擇要使用的身分。';
    if (error.domainCode === 'line_identity_binding_not_revoked') return '請先解除綁定，再永久刪除。';
    if (error.domainCode === 'line_identity_menu_operation_in_progress') return 'LINE 正在處理這筆選單工作，請稍後再刪除。';
    if (error.domainCode === 'line_identity_owner_projection_conflict') return '對象資料仍連結這個 LINE 帳號，請先確認解除已完成。';
    if (error.domainCode === 'line_identity_revocation_in_progress') return '這個帳號正在解除身分綁定，請等選單回復後再試。';
    if (error.domainCode === 'line_provisional_registration_has_history') return '這筆登記已有案件或匯入紀錄，無法刪除。';
    if (error.code === 'CONFLICT') return '資料已變更，請重新查詢後再次確認。';
    if (error.code === 'NOT_FOUND') return '找不到這筆資料，請重新整理清單。';
  }
  return '目前無法完成這項操作，請稍後重新查詢。';
}
const unavailable = () => new Error('identity client method unavailable');
const menuSyncLabels = {
  pending: '選單同步中',
  synced: '選單已同步',
  failed: '選單同步失敗',
  unverified: '選單同步未確認',
};
const menuSyncErrors: Record<string, string> = {
  line_http_400: 'LINE 拒絕此選單設定，請核對使用者 ID 與選單圖片',
  line_http_401: 'LINE 憑證無效',
  line_http_403: 'LINE 憑證權限不足',
  line_http_404: 'LINE 找不到指定選單或使用者',
  line_rich_menu_link_menu_missing: '目前發布的選單已不存在於這個 LINE 官方帳號',
  line_rich_menu_image_unavailable: '目前官方帳號的選單圖片無法讀取，請核對發布設定',
  line_rich_menu_readback_user_invalid: '目前的 LINE 官方帳號無法辨識此使用者 ID',
  rich_menu_binding_not_published: '圖文選單尚未發布',
  rich_menu_binding_attempts_exhausted: '已達重試上限',
  rich_menu_binding_deadline_exhausted: '已超過重試時限',
  rich_menu_binding_payload_invalid: '圖文選單工作資料無效',
  rich_menu_binding_user_not_reachable: '暫無法套用專屬選單，可能尚未加入官方帳號好友或已封鎖，請用戶確認；加入好友或解除封鎖後將自動同步',
  rich_menu_binding_readback_mismatch: '選單設定與 LINE 讀回結果不一致，請確認官方帳號選單及用戶好友狀態後重試',
};
const friendStatusLabels = {
  active: '已加入官方帳號好友',
  blocked: '已封鎖官方帳號',
  unknown: '好友狀態尚未確認',
};
function Status({ item }: { item: LineIdentityBindingView }) {
  const disabled = item.status === 'revocation_pending' || item.status === 'revoked';
  const label = item.status === 'bound' ? '已綁定' : disabled ? '身分已停用' : item.status === 'pending_review' ? '待審核' : '未綁定';
  const sync = item.status === 'bound' ? item.rich_menu_sync_status ?? 'unverified' : null;
  const reason = sync === 'failed' && item.rich_menu_sync_error_code
    ? menuSyncErrors[item.rich_menu_sync_error_code] ?? 'LINE 圖文選單設定失敗'
    : null;
  const syncLabel = sync === 'pending' && item.rich_menu_sync_stale ? '選單同步逾時' : sync ? menuSyncLabels[sync] : null;
  return <>
    <span className={`identity-status ${item.status === 'bound' ? 'good' : 'muted'}`}>{label}</span>
    <small className={`identity-secondary${item.friend_status === 'blocked' ? ' identity-warning-text' : ''}`}>
      {friendStatusLabels[item.friend_status ?? 'unknown']}
    </small>
    {syncLabel && <small className={`identity-secondary${sync === 'failed' || (sync === 'pending' && item.rich_menu_sync_stale) ? ' identity-warning-text' : ''}`}>
      {syncLabel}{reason && `（${reason}）`}
    </small>}
    {item.revocation_status === 'menu_reset_failed' || item.revocation_status === 'manual_completed'
      ? <small className="identity-secondary identity-warning-text">訪客選單待修復</small>
      : item.revocation_status === 'pending_menu_reset' ? <small className="identity-secondary">訪客選單回復中</small> : null}
  </>;
}
function Pagination({ page, pageSize: size, total, onPage }: { page: number; pageSize: number; total: number; onPage: (page: number) => void }) {
  const pages = Math.max(1, Math.ceil(total / size));
  return pages > 1 ? <nav className="identity-pagination" aria-label="清單分頁"><span>第 {page}／{pages} 頁，共 {total} 筆</span><div><button type="button" className="identity-button" disabled={page <= 1} onClick={() => onPage(page - 1)}>上一頁</button><button type="button" className="identity-button" disabled={page >= pages} onClick={() => onPage(page + 1)}>下一頁</button></div></nav> : null;
}
function Empty({ filtered, label, onClear }: { filtered: boolean; label: string; onClear: () => void }) {
  return <div className="identity-empty"><h3>{filtered ? '找不到符合條件的資料' : label}</h3>{filtered && <button type="button" className="identity-button" onClick={onClear}>清除篩選</button>}</div>;
}
function SearchField({ value, onChange, label }: { value: string; onChange: (value: string) => void; label: string }) {
  return <label className="identity-search"><span className="sr-only">{label}</span><Search aria-hidden="true" /><input type="search" maxLength={191} placeholder={label} value={value} onChange={event => onChange(event.target.value)} /></label>;
}

type UnverifiedBinding = { item: LineIdentityBindingView; version: number; requireRevocation: boolean };
const bindingKey = (item: LineIdentityBindingView) => `${item.line_user_id}:${item.subject_type}`;
const UNCONFIRMED_BINDING = '目前仍無法確認這筆綁定操作。可繼續處理其他綁定，請勿重送這筆操作。';
const UNCONFIRMED_REVIEW = '目前仍無法確認這筆審核。可關閉明細後再開啟查詢，請勿重新提交。';

export function LineIdentityWorkbench({ client }: { client: Client }) {
  const { requestLeave } = useUnsavedNavigation();
  const initial = useRef(new URLSearchParams(window.location.hash.split('?', 2)[1] ?? '')).current;
  const [section, setSection] = useState<Section>(() => initial.get('identity') === 'reviews' ? 'reviews' : initial.get('identity') === 'pairing' ? 'pairing' : 'bindings');
  const [reload, setReload] = useState(0);
  const [unverifiedBindings, setUnverifiedBindings] = useState<Record<string, UnverifiedBinding>>({});
  const unverifiedReviews = useRef(new Map<number, number>()).current;
  const updateUnverifiedBinding = (item: LineIdentityBindingView, value: UnverifiedBinding | null) => {
    setUnverifiedBindings(previous => {
      const { [bindingKey(item)]: _previous, ...rest } = previous;
      return value ? { ...rest, [bindingKey(item)]: value } : rest;
    });
  };
  const [pending, setPending] = useState<number | null>(null);
  useEffect(() => {
    const controller = new AbortController(); setPending(null);
    if (client.getReviewSummary) void client.getReviewSummary({ signal: controller.signal }).then(result => { if (!controller.signal.aborted) setPending(result.pending_total); }).catch(() => {});
    return () => controller.abort();
  }, [client, reload]);
  useEffect(() => {
    const [route, query = ''] = window.location.hash.split('?', 2);
    if (!['#line-management', '#/line-management', '#line', '#/line'].includes(route)) return;
    const params = new URLSearchParams(query); if (section === 'bindings') params.delete('identity'); else params.set('identity', section);
    const suffix = params.toString(); window.history.replaceState(window.history.state, '', `${window.location.pathname}${window.location.search}${route}${suffix ? `?${suffix}` : ''}`);
  }, [section]);
  const changed = () => setReload(value => value + 1);
  const labels = [['bindings', '身分綁定'], ['reviews', '待審核'], ['pairing', '待配對']] as const;
  return <section className="line-identity-workspace" aria-label="LINE 身分工作區"><h2>身分與授權</h2><div className="identity-card"><div className="identity-top"><div className="identity-tabs" role="tablist" aria-label="身分工作">{labels.map(([key, label], index) => <button type="button" key={key} id={`identity-tab-${key}`} role="tab" aria-selected={section === key} aria-controls="identity-panel" tabIndex={section === key ? 0 : -1} onClick={() => { if ((key) !== section) requestLeave(() => setSection(key)); }} onKeyDown={event => { const direction = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0; if (direction) { event.preventDefault(); const next = labels[(index + direction + labels.length) % labels.length][0]; requestLeave(() => { setSection(next); document.getElementById(`identity-tab-${next}`)?.focus(); }); } }}>{label}{key === 'reviews' && pending !== null && pending > 0 && <span className="identity-count">{pending}</span>}</button>)}</div><button type="button" className="identity-button" onClick={changed}><RefreshCw aria-hidden="true" />重新整理</button></div><section id="identity-panel" role="tabpanel" aria-labelledby={`identity-tab-${section}`}>
    {section === 'bindings' && <BindingPanel client={client} reload={reload} onChanged={changed} unverified={unverifiedBindings} onUnverified={updateUnverifiedBinding} />}
    {section === 'reviews' && <ReviewPanel client={client} reload={reload} onChanged={changed} unverified={unverifiedReviews} />}
    {section === 'pairing' && <PairingPanel client={client} reload={reload} onChanged={changed} />}
  </section></div></section>;
}

function useLineSubjectLabels() {
  const identities = useStaffIdentityLabels();
  return (item: { subject_type?: string | null; subject_reference?: string | null; subject_name?: string; display_name?: string; review_type?: string }) => {
    const name = item.subject_name || item.display_name || '姓名未設定';
    if (item.subject_type === 'staff' && /^[1-9][0-9]*$/.test(item.subject_reference ?? '')) return identities.label(Number(item.subject_reference), name);
    if (item.review_type === 'staff_verification') return `尚未連結 ${name}`;
    return name;
  };
}

function BindingPanel({ client, reload, onChanged, unverified, onUnverified }: {
  client: Client; reload: number; onChanged: () => void;
  unverified: Record<string, UnverifiedBinding>; onUnverified(item: LineIdentityBindingView, value: UnverifiedBinding | null): void;
}) {
  const subjectLabel = useLineSubjectLabels();
  const initial = useRef(new URLSearchParams(window.location.hash.split('?', 2)[1] ?? '')).current;
  const initialRole = initial.get('binding_role');
  const initialSort = initial.get('binding_sort');
  const [role, setRole] = useState<LineBindingSubjectType>(initialRole === 'customer' || initialRole === 'staff' || initialRole === 'admin' ? initialRole : 'staff');
  const [sort, setSort] = useState<LineIdentityBindingSort>(isValidSort(initialSort) ? initialSort : 'updated_desc');
  const [search, setSearch] = useState(initial.get('binding_q') ?? ''); const [page, setPage] = useState(() => { const value=Number(initial.get('binding_page'));return Number.isSafeInteger(value)&&value>0?value:1; });
  const [result, setResult] = useState<LineIdentityBindingPageView | null>(null); const [loading, setLoading] = useState(true); const [listError, setListError] = useState<string | null>(null);
  const [confirmation, setConfirmation] = useState<LineIdentityBindingView | null>(null);
  const [replacement, setReplacement] = useState<LineIdentityBindingView | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [rowBusy, setRowBusy] = useState(false);
  const [rowNotice, setRowNotice] = useState<string | null>(null);
  const [rowError, setRowError] = useState<string | null>(null);
  const confirmationDialog = useRef<HTMLDialogElement>(null);
  const rowController = useRef<AbortController | null>(null);
  useEffect(() => {
    const [route,query='']=window.location.hash.split('?',2);if(!['#line-management','#/line-management','#line','#/line'].includes(route))return;
    const params=new URLSearchParams(query);const set=(key:string,value:string,fallback:string)=>value===fallback||!value?params.delete(key):params.set(key,value);
    set('binding_q',search,'');set('binding_role',role,'staff');set('binding_sort',sort,'updated_desc');set('binding_page',String(page),'1');const suffix=params.toString();window.history.replaceState(window.history.state,'',`${window.location.pathname}${window.location.search}${route}${suffix?`?${suffix}`:''}`);
  },[role,sort,search,page]);
  useEffect(() => {
    const abort = new AbortController();
    setLoading(true);
    setListError(null);
    setResult(null);

    const query = { subject_type: role, search: search.trim() || undefined, sort, page, page_size: pageSize };
    let timer: number;
    async function readBindings(refreshingMenu: boolean): Promise<void> {
      let continueRefreshing = refreshingMenu;
      try {
        const value = await (client.listBindings?.(query, { signal: abort.signal }) ?? Promise.reject(unavailable()));
        if (abort.signal.aborted) return;
        setResult(value);
        setListError(null);
        continueRefreshing = value.items.some(
          item => item.status === 'bound' && item.rich_menu_sync_status === 'pending' && !item.rich_menu_sync_stale,
        );
      } catch (error) {
        if (abort.signal.aborted) return;
        setListError(errorText(error));
        if (error instanceof LineIdentityClientError && (error.code === 'UNAUTHENTICATED' || error.code === 'FORBIDDEN')) {
          continueRefreshing = false;
        }
      }
      setLoading(false);
      if (continueRefreshing) {
        timer = window.setTimeout(() => void readBindings(true), menuSyncRefreshIntervalMs);
      }
    }

    timer = window.setTimeout(() => void readBindings(false), 150);
    return () => {
      abort.abort();
      window.clearTimeout(timer);
    };
  }, [client, role, sort, search, page, reload]);
  useEffect(() => () => {
    rowController.current?.abort();
  }, []);
  useEffect(() => {
    if (!confirmation) return;
    const dialog = confirmationDialog.current;
    const trigger = document.activeElement;
    dialog?.showModal();
    dialog?.querySelector('button')?.focus();
    return () => {
      dialog?.close();
      if (trigger instanceof HTMLElement) trigger.focus();
    };
  }, [confirmation]);
  const readBinding = async (item: LineIdentityBindingView, signal: AbortSignal, version = item.version) => {
    const current = await (client.getBinding?.(item.line_user_id, { subjectType: item.subject_type, signal }) ?? Promise.reject(unavailable()));
    if (current.line_user_id !== item.line_user_id || current.subject_type !== item.subject_type || current.version < version) throw unavailable();
    return current;
  };

  const runRowAction = async (item: LineIdentityBindingView, action: 'revoke' | 'restore' | 'resync' | 'delete' | 'read') => {
    const uncertain = unverified[bindingKey(item)];
    if (rowController.current || (uncertain && action !== 'read')) return;
    const abort = new AbortController();
    rowController.current = abort;
    setRowBusy(true);
    setRowError(null);
    setRowNotice(null);
    let submitted = false;
    let version = uncertain?.version ?? item.version;
    try {
      const options = { subjectType: item.subject_type, signal: abort.signal };
      if (action === 'delete') {
        if (!item.updated_at) throw unavailable();
        await (client.deleteRevokedBinding?.(item.line_user_id, {
          expected_version: item.version, expected_updated_at: item.updated_at, idempotency_key: identity(),
        }, options) ?? Promise.reject(unavailable()));
        if (abort.signal.aborted) return;
        setRowNotice('已永久刪除停用綁定資料。');
        if (result?.items.length === 1 && page > 1) setPage(page - 1);
        onChanged();
        return;
      }
      if (action === 'revoke') {
        const value = await (client.previewRevocation?.(item.line_user_id, options) ?? Promise.reject(unavailable()));
        if (abort.signal.aborted) return;
        if (value.binding.line_user_id !== item.line_user_id || value.binding.subject_type !== item.subject_type
          || value.binding.subject_reference !== item.subject_reference || value.binding.version !== item.version) {
          setRowError('綁定資料已變更，請重新確認。');
          onChanged();
          return;
        }
        if (value.blockers.length) {
          setRowError(adaptLineIdentityRevocationPreview(value).blockers.join('。'));
          return;
        }
        const receipt = await (client.applyRevocation?.(item.line_user_id, {
          expected_version: version, reason: '', idempotency_key: identity(), correlation_id: identity(),
        }, options) ?? Promise.reject(unavailable()));
        version = receipt.pending_binding_version;
        submitted = true;
        setRowNotice('解除申請已受理，訪客選單仍需等待回復結果。');
      } else if (action === 'restore') {
        if (!item.revocation_request_id) throw unavailable();
        const receipt = await (client.retryRevocation?.(item.revocation_request_id, { reason: '' }, options) ?? Promise.reject(unavailable()));
        version = receipt.pending_binding_version;
        submitted = true;
        setRowNotice('已重新安排訪客選單回復。');
      }
      let current: LineIdentityBindingView;
      if (action === 'resync') {
        current = await (client.resyncMenu?.(item.line_user_id, {
          expected_version: item.version, idempotency_key: identity(),
        }, options) ?? Promise.reject(unavailable()));
        submitted = true;
        if (current.line_user_id !== item.line_user_id || current.subject_type !== item.subject_type) throw unavailable();
        setRowNotice('選單同步已受理。');
      } else {
        current = await readBinding(item, abort.signal, version);
      }
      if (abort.signal.aborted) return;
      if (uncertain?.requireRevocation && (!current.revocation_request_id || current.subject_reference !== item.subject_reference
        || (current.status !== 'revocation_pending' && current.status !== 'revoked'))) {
        setRowError(UNCONFIRMED_BINDING);
        return;
      }
      if (uncertain) onUnverified(item, null);
      setResult(previous => previous && {
        ...previous,
        items: previous.items.map(row => row.line_user_id === current.line_user_id && row.subject_type === current.subject_type ? current : row),
      });
      onChanged();
    } catch (error) {
      if (!abort.signal.aborted) {
        setRowError(uncertain ? UNCONFIRMED_BINDING : errorText(error));
        if (action === 'delete' && error instanceof LineIdentityClientError && error.outcomeUnknown) {
          onChanged();
        } else if (action !== 'read' && (submitted || (error instanceof LineIdentityClientError && error.outcomeUnknown))) {
          onUnverified(item, { item, version: !submitted && action === 'revoke' ? item.version + 1 : version, requireRevocation: action === 'revoke' });
        }
      }
    } finally {
      rowController.current = null;
      if (!abort.signal.aborted) {
        setRowBusy(false);
        setConfirmation(null);
      }
    }
  };

  const roleCounts: LineIdentityRoleCounts = result?.role_counts ?? {
    staff: role === 'staff' ? result?.total ?? 0 : 0,
    customer: role === 'customer' ? result?.total ?? 0 : 0,
    admin: role === 'admin' ? result?.total ?? 0 : 0,
  };
  const toggleColumnSort = (column: 'code' | 'updated') => {
    setSort(previous => column === 'code'
      ? (previous === 'code_asc' ? 'code_desc' : 'code_asc')
      : (previous === 'updated_desc' ? 'updated_asc' : 'updated_desc'));
    setPage(1);
  };
  const trimmedSearch = search.trim();
  const codeArrow = sort === 'code_asc' ? '↑' : sort === 'code_desc' ? '↓' : '↕';
  const updatedArrow = sort === 'updated_asc' ? '↑' : sort === 'updated_desc' ? '↓' : '↕';
  const codeAriaSort = sort === 'code_asc' ? 'ascending' : sort === 'code_desc' ? 'descending' : 'none';
  const updatedAriaSort = sort === 'updated_asc' ? 'ascending' : sort === 'updated_desc' ? 'descending' : 'none';

  return <>
    <div className="identity-filter-area">
      <div className="identity-role-pills" role="group" aria-label="身分分類">
        <span className="identity-group-label">身分分類</span>
        {rolePillOrder.map(key => (
          <button
            type="button"
            key={key}
            className={`identity-role-pill${role === key ? ' active' : ''}`}
            aria-pressed={role === key}
            onClick={() => { if (key !== role) { setRole(key); setPage(1); } }}
          >
            <span>{roles[key]}</span>
            <span className="identity-pill-count">{roleCounts[key]}</span>
          </button>
        ))}
      </div>
      <div className="identity-controls-row">
        <SearchField value={search} onChange={value=>{setSearch(value);setPage(1);}} label="搜尋姓名或案件編號" />
        <select
          className="identity-sort-select"
          aria-label="排序方式"
          value={sort}
          onChange={event => { setSort(event.target.value as LineIdentityBindingSort); setPage(1); }}
        >
          {sortOptions.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
        </select>
      </div>
    </div>
    {result && <div className="identity-result-meta">
      <span>{trimmedSearch ? `${roles[role]}：符合搜尋 ${result.total} 筆（此分類共 ${roleCounts[role]} 筆）` : `${roles[role]}：共 ${result.total} 筆`}</span>
      {trimmedSearch && <button type="button" className="identity-reset-link" onClick={() => { setSearch(''); setPage(1); }}>清除搜尋</button>}
    </div>}
    {rowNotice && <p className="identity-message" role="status">{rowNotice}</p>}
    {rowError && !confirmation && <p className="identity-message identity-error" role="alert">{rowError}</p>}
    {Object.values(unverified).map(({ item }) => <div key={bindingKey(item)} className="identity-message">
      <p>{subjectLabel(item)} · {roles[item.subject_type]}：操作結果尚未確認</p>
      <button type="button" className="identity-button" disabled={rowBusy} onClick={() => void runRowAction(item, 'read')}>重新查詢綁定狀態</button>
    </div>)}
    {loading && <p className="identity-message" role="status">正在載入身分綁定…</p>}{listError && <p className="identity-message identity-error" role="alert">{listError}</p>}
    {result && (result.items.length ? <><div className="identity-table-scroll"><table className="identity-table identity-binding-table" data-control-id="line.identity.table"><caption className="sr-only">LINE 身分綁定清單</caption><thead><tr><th aria-sort={codeAriaSort}><button type="button" className={`identity-sort-th${sort === 'code_asc' || sort === 'code_desc' ? ' active' : ''}`} onClick={() => toggleColumnSort('code')}>對象（編號） <span className="identity-sort-arrow" aria-hidden="true">{codeArrow}</span></button></th><th>角色</th><th>狀態</th><th aria-sort={updatedAriaSort}><button type="button" className={`identity-sort-th${sort === 'updated_asc' || sort === 'updated_desc' ? ' active' : ''}`} onClick={() => toggleColumnSort('updated')}>更新時間 <span className="identity-sort-arrow" aria-hidden="true">{updatedArrow}</span></button></th><th>操作</th></tr></thead><tbody>{result.items.map(item=><tr key={`${item.line_user_id}:${item.subject_type}`}><td><strong>{subjectLabel(item)}</strong><small className="identity-secondary">{item.subject_type === 'staff' ? '' : reference(item)}</small>{item.line_display_name && <small className="identity-secondary">LINE：{item.line_display_name}</small>}</td><td data-label="角色">{roles[item.subject_type]}</td><td data-label="狀態"><div className="identity-binding-status"><div><Status item={item} /></div>
        {item.status === 'bound' && client.resyncMenu && <button type="button" className="identity-button"
          disabled={rowBusy || !!unverified[bindingKey(item)] || (item.rich_menu_sync_status === 'pending' && !item.rich_menu_sync_stale)}
          onClick={() => void runRowAction(item, 'resync')}>重新同步選單</button>}
        {!!item.revocation_request_id && (item.revocation_status === 'menu_reset_failed' || item.revocation_status === 'manual_completed') &&
          <button type="button" className="identity-button" disabled={rowBusy || !!unverified[bindingKey(item)] || !client.retryRevocation} onClick={() => void runRowAction(item, 'restore')}>修復訪客選單</button>}
      </div></td><td data-label="更新時間">{date(item.updated_at)}</td><td className="identity-binding-actions"><div>
      {item.status === 'bound' && <>
        {item.subject_type === 'customer' && client.listReplacementCandidates && client.previewReplacement && client.applyReplacement && <button type="button" className="identity-button" disabled={rowBusy || !!unverified[bindingKey(item)]} onClick={() => setReplacement(item)}>更正綁定對象</button>}
        <button type="button" className="identity-button" disabled={rowBusy || !!unverified[bindingKey(item)] || !client.previewRevocation || !client.applyRevocation} onClick={() => { setRowError(null); setConfirmDelete(false); setConfirmation(item); }}>解除綁定</button>
      </>}
      {(item.status === 'revoked' || item.status === 'revocation_pending') && client.deleteRevokedBinding && <button type="button" className="identity-button identity-delete-action"
        disabled={rowBusy || !!unverified[bindingKey(item)] || !item.updated_at}
        onClick={() => { setRowError(null); setConfirmDelete(true); setConfirmation(item); }}>刪除停用資料</button>}
    </div></td></tr>)}</tbody></table></div><Pagination page={result.page} pageSize={result.page_size} total={result.total} onPage={setPage} /></> : <Empty filtered={!!trimmedSearch} label="目前沒有身分綁定紀錄" onClear={()=>{setSearch('');setPage(1);}} />)}
    {replacement && <ReplacementDialog item={replacement} client={client} onClose={() => setReplacement(null)} onChanged={(warning) => { setReplacement(null); setRowNotice(warning ? `綁定對象已更正，並已重新查詢確認。${warning}` : '綁定對象已更正，並已重新查詢確認。'); onChanged(); }} />}
    {confirmation && <dialog ref={confirmationDialog} className="identity-confirmation" aria-labelledby="identity-confirmation-title"
      onCancel={event => { event.preventDefault(); if (!rowBusy) setConfirmation(null); }}>
      <h2 id="identity-confirmation-title">{confirmDelete ? '永久刪除停用綁定資料？' : '是否確認解除綁定？'}</h2>
      <dl className="identity-facts">
        <dt>姓名</dt><dd>{subjectLabel(confirmation)}</dd>
        {confirmation.line_display_name && <><dt>LINE 名稱</dt><dd>{confirmation.line_display_name}</dd></>}
        <dt>綁定身分</dt><dd>{roles[confirmation.subject_type]}</dd>
      </dl>
      {confirmDelete && <p>這會永久刪除這個身分的綁定與解除紀錄。若訪客選單尚未回復，會取消後續回復工作。</p>}
      <div className="identity-confirmation-actions">
        <button type="button" className="identity-button" disabled={rowBusy} onClick={() => setConfirmation(null)}>取消</button>
        <button type="button" className="identity-row-action" disabled={rowBusy}
          onClick={() => void runRowAction(confirmation, confirmDelete ? 'delete' : 'revoke')}>
          {rowBusy ? '正在提交…' : confirmDelete ? '永久刪除' : '確認解除綁定'}
        </button>
      </div>
    </dialog>}
  </>;
}

function ReplacementDialog({ item, client, onClose, onChanged }: {
  item: LineIdentityBindingView; client: Client; onClose: () => void; onChanged: (warning?: string) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const request = useRef<AbortController | null>(null);
  const intent = useRef({ idempotency_key: identity(), correlation_id: identity() });
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(1);
  const [candidates, setCandidates] = useState<LineIdentityCandidatePage | null>(null);
  const [loading, setLoading] = useState(true);
  const [selection, setSelection] = useState<{ candidate: LineIdentityCandidate; preview: LineIdentityReplacementPreviewView } | null>(null);
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    const element = dialog.current;
    const trigger = document.activeElement;
    element?.showModal();
    element?.querySelector('button')?.focus();
    return () => { request.current?.abort(); element?.close(); if (trigger instanceof HTMLElement) trigger.focus(); };
  }, []);
  useEffect(() => {
    const abort = new AbortController();
    setLoading(true); setCandidates(null); setError(null);
    const timer = window.setTimeout(() => {
      void (client.listReplacementCandidates?.({ subject_type: item.subject_type, search: search.trim() || undefined, page, page_size: pageSize }, { signal: abort.signal }) ?? Promise.reject(unavailable()))
        .then(value => { if (!abort.signal.aborted) setCandidates(value); })
        .catch(value => { if (!abort.signal.aborted) setError(errorText(value)); })
        .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    }, 150);
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, [client, item.subject_type, search, page]);
  const choose = async (candidate: LineIdentityCandidate) => {
    if (request.current) return;
    const abort = new AbortController(); request.current = abort; setBusy(true); setError(null);
    try {
      const preview = await (client.previewReplacement?.(item.line_user_id, candidate.subject_reference, { subjectType: item.subject_type, signal: abort.signal }) ?? Promise.reject(unavailable()));
      if (abort.signal.aborted) return;
      intent.current = { idempotency_key: identity(), correlation_id: identity() };
      setSelection({ candidate, preview });
    } catch (value) { if (!abort.signal.aborted) setError(errorText(value)); }
    finally { if (!abort.signal.aborted) { request.current = null; setBusy(false); } }
  };
  const confirm = async (readOnly = false) => {
    if (!selection || request.current) return;
    const abort = new AbortController(); request.current = abort; setBusy(true); setError(null);
    let submitted = false;
    let backfillWarning: string | undefined;
    try {
      if (!readOnly) {
        const applied = await (client.applyReplacement?.(item.line_user_id, {
          expected_version: selection.preview.binding.version,
          target_subject_reference: selection.preview.target_subject_reference,
          reason: reason.trim(), ...intent.current,
        }, { subjectType: item.subject_type, signal: abort.signal }) ?? Promise.reject(unavailable()));
        backfillWarning = applied.questionnaire_backfill_warning ?? undefined;
        submitted = true;
      }
      const current = await (client.getBinding?.(item.line_user_id, { subjectType: item.subject_type, signal: abort.signal }) ?? Promise.reject(unavailable()));
      if (abort.signal.aborted) return;
      if (current.status !== 'bound' || current.line_user_id !== item.line_user_id || current.subject_type !== item.subject_type
        || current.subject_reference !== selection.preview.target_subject_reference || current.version <= selection.preview.binding.version) {
        setUncertain(true); setError('最新綁定尚未確認為所選對象，請重新查詢或關閉視窗後核對清單。'); return;
      }
      onChanged(backfillWarning);
    } catch (value) {
      if (!abort.signal.aborted) {
        setError(errorText(value));
        if (submitted || (value instanceof LineIdentityClientError && value.outcomeUnknown)) setUncertain(true);
      }
    } finally { if (!abort.signal.aborted) { request.current = null; setBusy(false); } }
  };
  const blockers = selection ? adaptLineIdentityReplacementPreview(selection.preview).blockers : [];
  return <dialog ref={dialog} className="identity-confirmation identity-replacement" aria-labelledby="identity-replacement-title" onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <h2 id="identity-replacement-title">更正綁定對象</h2>
    <p>目前綁定：{item.subject_name} · {reference(item)}</p>
    {item.line_display_name && <p className="identity-secondary">LINE：{item.line_display_name}</p>}
    {error && <p className="identity-error" role="alert">{error}</p>}
    {!selection ? <>
      <SearchField value={search} onChange={value => { setSearch(value); setPage(1); }} label="搜尋目標客戶姓名或案件編號" />
      {loading && <p role="status">正在查詢可更正對象…</p>}
      {candidates && <><div className="identity-order-options">{candidates.items.length ? candidates.items.map(candidate => <div className="identity-order-option" key={candidate.subject_reference}>
        <div><strong>{candidate.subject_name}</strong><small className="identity-secondary">{reference(candidate)}</small></div>
        <button type="button" className="identity-button" disabled={busy} onClick={() => void choose(candidate)} aria-label={`選擇${candidate.subject_name} ${reference(candidate)}`}>選擇</button>
      </div>) : <p>沒有符合的可更正客戶。</p>}</div><Pagination page={candidates.page} pageSize={candidates.page_size} total={candidates.total} onPage={setPage} /></>}
    </> : <>
      <div className="identity-comparison"><div><span>來源客戶</span><strong>{selection.preview.binding.subject_name}</strong><small>{reference(selection.preview.binding)}</small></div>
        <div><span>目標客戶</span><strong>{selection.preview.target_subject_name}</strong><small>{reference(selection.candidate)}</small></div></div>
      <p>請確認兩側為同一位客戶。確認後，原客戶的 LINE 綁定會轉移至目標客戶。</p>
      {blockers.length > 0 && <ul className="identity-error">{blockers.map(value => <li key={value}>{value}</li>)}</ul>}
      <label className="identity-field">更正原因（選填）<textarea rows={2} maxLength={1000} value={reason} disabled={busy || uncertain} onChange={event => setReason(event.target.value)} /></label>
    </>}
    <div className="identity-confirmation-actions">
      <button type="button" className="identity-button" disabled={busy} onClick={onClose}>關閉</button>
      {selection && !uncertain && <button type="button" className="identity-button" disabled={busy} onClick={() => { setSelection(null); setError(null); }}>重新選擇</button>}
      {selection && <button type="button" className="identity-row-action" disabled={busy || blockers.length > 0} onClick={() => void confirm(uncertain)}>{busy ? '正在處理…' : uncertain ? '重新查詢綁定結果' : '確認轉移綁定'}</button>}
    </div>
  </dialog>;
}

function DeletePendingRequest({ label, title, remove, onChanged }: {
  label: string;
  title: string;
  remove: (key: string) => Promise<void>;
  onChanged: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const key = useRef<string | null>(null);
  const inFlight = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    if (!key.current || inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    try {
      await remove(key.current);
      dialog.current?.close();
      onChanged();
    } catch (error) {
      setError(errorText(error));
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  };
  return <>
    <button type="button" className="identity-button identity-delete-action" aria-label={title} onClick={() => {
      key.current ??= identity();
      setError(null);
      dialog.current?.showModal();
    }}>刪除</button>
    <dialog ref={dialog} className="identity-confirmation" aria-label={title}
      onCancel={event => { if (busy) event.preventDefault(); }}>
      <h2>{title}？</h2>
      <p>確認後會永久刪除「{label}」的這筆請求。</p>
      {error && <p role="alert" className="identity-error">{error}</p>}
      <div className="identity-confirmation-actions">
        <button type="button" className="identity-button" disabled={busy} onClick={() => dialog.current?.close()}>取消</button>
        <button type="button" className="identity-button identity-delete-action" disabled={busy} onClick={() => void submit()}>
          {busy ? '正在刪除…' : '永久刪除'}
        </button>
      </div>
    </dialog>
  </>;
}

function ReviewPanel({ client, reload, onChanged, unverified }: { client: Client; reload: number; onChanged: () => void; unverified: Map<number, number> }) {
  const subjectLabel = useLineSubjectLabels();
  const [search,setSearch]=useState(''); const [type,setType]=useState<'all'|LineIdentityReviewType>('all'); const [page,setPage]=useState(1);
  const [result,setResult]=useState<LineIdentityReviewPageView|null>(null); const [loading,setLoading]=useState(true);const [listError,setListError]=useState<string|null>(null);
  const [requestId,setRequestId]=useState<number|null>(null);const [detail,setDetail]=useState<LineIdentityReviewView|null>(null);const [decision,setDecision]=useState<LineIdentityReviewDecision|null>(null);const [reason,setReason]=useState('');const [busy,setBusy]=useState(false);const [applying,setApplying]=useState(false);const [error,setError]=useState<string|null>(null);const [notice,setNotice]=useState<string|null>(null);const [uncertain,setUncertain]=useState(false);
  const controller=useRef<AbortController|null>(null);const key=useRef<string|null>(null);const locked=useRef(false);
  useEffect(()=>{const abort=new AbortController();setLoading(true);setResult(null);setListError(null);const timer=window.setTimeout(()=>{void(client.listReviews?.({review_status:'pending',review_type:type==='all'?undefined:type,search:search.trim()||undefined,page,page_size:pageSize},{signal:abort.signal})??Promise.reject(unavailable())).then(value=>{if(!abort.signal.aborted)setResult(value);}).catch(error=>{if(!abort.signal.aborted)setListError(errorText(error));}).finally(()=>{if(!abort.signal.aborted)setLoading(false);});},150);return()=>{abort.abort();window.clearTimeout(timer);};},[client,type,search,page,reload]);
  useEffect(()=>()=>controller.current?.abort(),[]);
  const load = async (id: number) => {
    controller.current?.abort();
    const abort = new AbortController();
    controller.current = abort;
    setBusy(true);
    setError(null);
    try {
      const value = await (client.getReview?.(id, { signal: abort.signal }) ?? Promise.reject(unavailable()));
      if (abort.signal.aborted) return;
      const minimumVersion = unverified.get(id);
      if (value.request_id !== id || (minimumVersion !== undefined && (value.version < minimumVersion || value.status === 'pending'))) {
        throw unavailable();
      }
      setDetail(value);
      setUncertain(false);
      if (unverified.delete(id)) onChanged();
    } catch (error) {
      if (!abort.signal.aborted) setError(unverified.has(id) ? UNCONFIRMED_REVIEW : errorText(error));
    } finally {
      if (!abort.signal.aborted) setBusy(false);
    }
  };
  const open = (id: number) => {
    if (locked.current) return;
    setRequestId(id);
    setDetail(null);
    setDecision(null);
    setReason('');
    setNotice(null);
    setUncertain(unverified.has(id));
    void load(id);
  };
  const openReviewFromLink = useEffectEvent((id: number) => open(id));
  useEffect(() => {
    const id = Number(new URLSearchParams(window.location.hash.split('?')[1] ?? '').get('review'));
    if (Number.isSafeInteger(id) && id > 0) openReviewFromLink(id);
  }, []);
  const close=()=>{if(locked.current)return;controller.current?.abort();setRequestId(null);};
  const runPreview=async()=>{if(!detail||detail.status!=='pending'||!decision||busy||uncertain)return;const abort=new AbortController();controller.current=abort;setBusy(true);setError(null);try{const value=await(client.previewReviewDecision?.(detail.request_id,decision,{expected_version:detail.version,reason:reason.trim()},{signal:abort.signal})??Promise.reject(unavailable()));if(!abort.signal.aborted){if(value.request_id!==detail.request_id||value.decision!==decision)throw unavailable();key.current=identity();await apply(value);}}catch(error){if(!abort.signal.aborted)setError(errorText(error));}finally{if(!abort.signal.aborted)setBusy(false);}};
  const apply=async(preview:LineIdentityReviewPreviewView)=>{if(!key.current||locked.current||uncertain)return;locked.current=true;setBusy(true);setApplying(true);setError(null);const abort=new AbortController();controller.current=abort;try{const receipt=await(client.applyReviewDecision?.(preview.request_id,preview.decision,{expected_version:preview.expected_version,reason:reason.trim(),preview_fingerprint:preview.preview_fingerprint,idempotency_key:key.current},{signal:abort.signal})??Promise.reject(unavailable()));unverified.set(preview.request_id,receipt.version);setDetail(null);setNotice('審核決定已受理，請以最新查詢結果確認。');setUncertain(true);onChanged();await load(preview.request_id);}catch(error){if(!abort.signal.aborted){setError(errorText(error));if(error instanceof LineIdentityClientError&&error.outcomeUnknown){unverified.set(preview.request_id,preview.expected_version+1);setUncertain(true);}}}finally{locked.current=false;setBusy(false);setApplying(false);}};
  useUnsavedDraft('LINE 身分審核', { '決定': decision, '原因': reason }, { enabled: !!requestId && !uncertain, busy: applying, resetKey: notice });

  return <><div className="identity-filters"><SearchField value={search} onChange={value=>{setSearch(value);setPage(1);}} label="搜尋申請人或案件編號" /><select aria-label="篩選審核類型" value={type} onChange={event=>{setType(event.target.value as typeof type);setPage(1);}}><option value="all">全部審核類型</option>{reviewTypeFilters.map(key=><option key={key} value={key}>{reviewTypes[key]}</option>)}</select></div>
    {requestId === null && [...unverified.keys()].map(id => <div className="identity-message" key={id}>
      <p>申請 #{id} 的審核結果尚未確認。</p>
      <button type="button" className="identity-button" onClick={() => open(id)}>重新查詢申請 #{id} 的審核結果</button>
    </div>)}
    {loading&&<p className="identity-message" role="status">正在載入待審核申請…</p>}{listError&&<p className="identity-message identity-error" role="alert">{listError}</p>}
    {result&&(result.items.length?<><table className="identity-table"><caption className="sr-only">LINE 待審核清單</caption><thead><tr><th>申請對象</th><th>申請事項</th><th>申請時間</th><th>操作</th></tr></thead><tbody>{result.items.map(item=><tr key={item.request_id}><td><strong>{subjectLabel(item)}</strong><small className="identity-secondary">{item.subject_display_reference||`申請 #${item.request_id}`}</small></td><td data-label="申請事項">{reviewTypes[item.review_type]}</td><td data-label="申請時間">{date(item.created_at)}</td><td><div className="identity-pending-actions"><button type="button" className="identity-row-action" aria-label={`審核${subjectLabel(item)}的綁定申請`} onClick={()=>open(item.request_id)}>審核</button>
      {unverified.has(item.request_id) && <small>審核結果尚未確認</small>}
      {client.deletePendingReview && !unverified.has(item.request_id) && <DeletePendingRequest label={subjectLabel(item)} title={`刪除${subjectLabel(item)}的待審核申請`}
        remove={key => client.deletePendingReview!(item.request_id, {expected_version: item.version, idempotency_key: key})}
        onChanged={() => { if (result.items.length === 1 && page > 1) setPage(page - 1); onChanged(); }} />}
    </div></td></tr>)}</tbody></table><Pagination page={result.page} pageSize={result.page_size} total={result.total} onPage={setPage} /></>:<Empty filtered={!!search.trim()||type!=='all'} label="目前沒有待審核申請" onClear={()=>{setSearch('');setType('all');setPage(1);}} />)}
    <Drawer className="identity-drawer" isOpen={requestId!==null} onClose={close} closeDisabled={busy} closeLabel="關閉審核明細" title="審核綁定申請" footer={detail?.status==='pending'&&!uncertain?<button type="button" className="identity-button primary" disabled={busy||!decision} onClick={()=>void runPreview()}>{applying?'正在提交…':'提交審核決定'}</button>:undefined}>
      {busy&&<p role="status">{applying?'正在提交審核…':'正在查詢審核資料…'}</p>}{error&&<p className="identity-error" role="alert">{error}</p>}{notice&&<p className="identity-note" role="status">{notice}</p>}{requestId!==null&&(error||uncertain||notice)&&!busy&&<button type="button" className="identity-button" onClick={()=>void load(requestId)}>重新查詢審核結果</button>}
      {detail&&<><div className="identity-person"><div><h3>{subjectLabel(detail)}</h3><small className="identity-secondary">{reviewTypes[detail.review_type]} · {detail.subject_display_reference||`申請 #${detail.request_id}`}</small></div><span className="identity-status attention">{detail.status==='pending'?'待審核':detail.status==='approved'?'已核准':detail.status==='rejected'?'已拒絕':detail.status==='cancelled'?'已取消':'已到期'}</span></div><div className="identity-comparison"><div><span>目前 LINE</span><strong>{detail.current_line_user_id?maskLineUserId(detail.current_line_user_id):'尚無可確認的綁定資料'}</strong></div><div><span>申請帳號</span><strong>{maskLineUserId(detail.line_user_id)}</strong></div></div>
      {detail.subject_type==='admin'&&<p className="identity-note">這項審核只更新 LINE 綁定，後台帳號權限維持原設定。</p>}
      {detail.status==='pending'&&!uncertain&&<><fieldset className="identity-decisions" disabled={busy}><legend>審核決定</legend>{(['approve','reject']as const).map(value=><label key={value}><input type="radio" name="identity-review-decision" checked={decision===value} onChange={()=>setDecision(value)} />{value==='approve'?'核准':'拒絕'}</label>)}</fieldset><label className="identity-field">審核原因（選填）<textarea value={reason} disabled={busy} maxLength={1000} rows={3} onChange={event=>setReason(event.target.value)} /></label></>}
      </>}
    </Drawer></>;
}

function PairingPanel({client,reload,onChanged}:{client:Client;reload:number;onChanged:()=>void}) {
  const [result,setResult]=useState<UnboundPairingCandidatesView|null>(null);const [loading,setLoading]=useState(true);const [listError,setListError]=useState<string|null>(null);const [search,setSearch]=useState('');const [page,setPage]=useState(1);
  const [registration,setRegistration]=useState<UnboundProvisionalCandidate|null>(null);const [order,setOrder]=useState<UnboundOrderCandidate|null>(null);const [orderSearch,setOrderSearch]=useState('');const [reason,setReason]=useState('');const [busy,setBusy]=useState(false);const [uncertain,setUncertain]=useState(false);const [error,setError]=useState<string|null>(null);const [notice,setNotice]=useState<string|null>(null);
  const mutation=useRef<AbortController|null>(null);const key=useRef<string|null>(null);const locked=useRef(false);
  useEffect(()=>{const abort=new AbortController();setLoading(true);setListError(null);setResult(null);void(client.listUnboundCandidates?.({signal:abort.signal})??Promise.reject(unavailable())).then(value=>{if(!abort.signal.aborted)setResult(value);}).catch(error=>{if(!abort.signal.aborted)setListError(errorText(error));}).finally(()=>{if(!abort.signal.aborted)setLoading(false);});return()=>abort.abort();},[client,reload]);
  useEffect(()=>()=>mutation.current?.abort(),[]);
  const candidates=(result?.provisional_registrations??[]).filter(item=>!search.trim()||item.name.includes(search.trim())||phone(item.phone).includes(search.trim()));
  const rows=candidates.slice((page-1)*pageSize,page*pageSize);
  const orders=(result?.orders??[]).filter(item=>!orderSearch.trim()||item.client_name.includes(orderSearch.trim())||item.case_no.toLowerCase().includes(orderSearch.trim().toLowerCase()));
  const close=()=>{if(locked.current)return;setRegistration(null);};
  const open=(item:UnboundProvisionalCandidate)=>{setRegistration(item);setOrder(null);setOrderSearch('');setReason('');setError(null);setNotice(null);setUncertain(false);key.current=identity();};
  const apply=async()=>{if(!registration||!order||locked.current||uncertain||!key.current)return;locked.current=true;setBusy(true);setError(null);const abort=new AbortController();mutation.current=abort;try{const value=await(client.pairProvisionalRegistration?.({provisional_registration_id:registration.registration_id,target_case_no:order.case_no,reason:reason.trim(),idempotency_key:key.current,correlation_id:key.current},{signal:abort.signal})??Promise.reject(unavailable()));if(abort.signal.aborted)return;setNotice(`已完成 ${value.case_no} 的身分配對，LINE 選單仍需等待套用結果。`);setRegistration(null);onChanged();}catch(error){if(!abort.signal.aborted){setError(errorText(error));if(error instanceof LineIdentityClientError&&error.outcomeUnknown)setUncertain(true);}}finally{locked.current=false;setBusy(false);}};
  const readBack=async()=>{if(!registration)return;setBusy(true);setError(null);try{const fresh=await(client.listUnboundCandidates?.()??Promise.reject(unavailable()));setResult(fresh);if(!fresh.provisional_registrations.some(item=>item.registration_id===registration.registration_id)){setNotice('這筆登記已離開待配對清單，請至身分綁定查詢最新結果。');setRegistration(null);onChanged();}else setError('這筆登記仍在待配對清單，操作結果尚未確認，請稍後再查詢。');}catch(error){setError(errorText(error));}finally{setBusy(false);}};
  useUnsavedDraft('LINE 報名配對', { '已選報名': !!registration, '已選案件': !!order, '原因': reason }, { busy: busy || uncertain, resetKey: notice });

  return <><div className="identity-filters"><SearchField value={search} onChange={value=>{setSearch(value);setPage(1);}} label="搜尋登記姓名或電話末碼" /></div>{loading&&<p className="identity-message" role="status">正在載入待配對登記…</p>}{listError&&<p className="identity-message identity-error" role="alert">{listError}</p>}{notice&&<p className="identity-message" role="status">{notice}</p>}
    {result&&(rows.length?<><table className="identity-table"><caption className="sr-only">LINE 待配對登記清單</caption><thead><tr><th>登記對象</th><th>待配對事項</th><th>登記時間</th><th>操作</th></tr></thead><tbody>{rows.map(item=><tr key={item.registration_id}><td><strong>{item.name}</strong><small className="identity-secondary">{phone(item.phone)}</small></td><td data-label="待配對事項">尚未對應正式訂單</td><td data-label="登記時間">{date(item.submitted_at)}</td><td><div className="identity-pending-actions"><button type="button" className="identity-row-action" aria-label={`為${item.name}尋找對應訂單`} onClick={()=>open(item)}>配對</button>
      {client.deletePendingPairing && item.version !== undefined && <DeletePendingRequest label={item.name} title={`刪除${item.name}的待配對登記`}
        remove={key => client.deletePendingPairing!(item.registration_id, {expected_version: item.version!, idempotency_key: key})}
        onChanged={() => { if (rows.length === 1 && page > 1) setPage(page - 1); onChanged(); }} />}
    </div></td></tr>)}</tbody></table><Pagination page={page} pageSize={pageSize} total={candidates.length} onPage={setPage} /></>:<Empty filtered={!!search.trim()} label="目前沒有待配對登記" onClear={()=>{setSearch('');setPage(1);}} />)}
    <Drawer className="identity-drawer" isOpen={registration!==null} onClose={close} closeDisabled={busy} closeLabel="關閉配對明細" title="配對客戶與訂單" footer={order&&!uncertain?<><button type="button" className="identity-button" disabled={busy} onClick={()=>{setOrder(null);}}>重新選擇</button><button type="button" className="identity-button primary" disabled={busy} onClick={()=>void apply()}>{busy?'正在配對…':'配對並綁定'}</button></>:undefined}>
      {error&&<p className="identity-error" role="alert">{error}</p>}{uncertain&&<button type="button" className="identity-button" disabled={busy} onClick={()=>void readBack()}>重新查詢配對結果</button>}
      {registration&&<><p className="identity-secondary">{order?'2 核對配對':'1 選擇訂單'}</p><div className="identity-person"><div><h3>{registration.name}</h3><small className="identity-secondary">LINE 登記 · {phone(registration.phone)}</small></div></div>
      {!order?<><SearchField value={orderSearch} onChange={setOrderSearch} label="搜尋訂單姓名或案件編號" /><div className="identity-order-options">{orders.length?orders.map(item=><div key={item.case_no} className="identity-order-option"><div><strong>{item.client_name}</strong><small className="identity-secondary">{item.case_no} · {phone(item.client_phone)}</small></div><button type="button" className="identity-button" aria-label={`選擇${item.client_name}的訂單`} onClick={()=>{setOrder(item);}}>選擇</button></div>):<p className="identity-note">找不到符合條件的訂單，尚無對應訂單時可先保留這筆登記。</p>}</div></>:<><div className="identity-comparison"><div><span>LINE 登記</span><strong>{registration.name}</strong><small>{phone(registration.phone)}</small></div><div><span>正式訂單</span><strong>{order.client_name}</strong><small>{phone(order.client_phone)}<br/>{order.case_no}</small></div></div>{registration.name!==order.client_name&&<p className="identity-note warning">兩側姓名有差異，請確認為同一位客戶後再配對。</p>}<><label className="identity-field">配對原因（選填）<textarea rows={3} maxLength={1000} value={reason} disabled={busy||uncertain} onChange={event=>{setReason(event.target.value);}} /></label></></>}
      </>}
    </Drawer>
  </>;
}
