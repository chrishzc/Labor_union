import { loadCurrentImportFieldIssuesForCases, type ImportFieldIssueCase } from '../api/case_import/import_field_issues';
/**
 * File: ClientRosterPage.tsx
 * Description: 呈現客戶名冊清單，支援分頁、Excel 式篩選、可調欄距與自訂顯示凍結欄位。
 */
import { useUnsavedNavigation } from '../components/UnsavedChanges';
import { RegistryDeletionPanel } from '../components/RegistryDeletionPanel';
import { useStaffIdentityLabels } from '../components/StaffIdentityProvider';
import React, { useCallback, useEffect, useId, useRef, useState } from 'react';
import { clientRegistryClient, type ClientRegistryListQuery } from '../api/client_registry/client_registry_client';
import type { ClientRegistryColumnFilter, ClientRegistryDetail, ClientRegistryFilterField, ClientRegistryPage as ClientRegistryPageData, ClientRegistrySortBy, ClientRegistrySortOrder } from '../api/client_registry/client_registry_schemas';
import { ClientRosterColumnFilter } from '../components/ClientRosterColumnFilter';
import {
  clientRosterColumns,
  rosterFilterColumns,
  rosterFilterSummary,
  type ClientRosterColumnConfig,
  type ClientRosterColumnId,
} from '../components/client_roster_filter_columns';
import {
  RosterColGroup,
  RosterColumnPicker,
  RosterColumnResizer,
  useRosterTableLayout,
} from '../components/RosterTableLayout';
import { ClientRegistryDetailEditor, type RegistryEditState } from '../components/ClientRegistryDetailEditor';
import { Drawer } from '../components/Drawer';
import { isCancellationTerminalStatus, OrderCancellationPanel } from '../components/OrderCancellationPanel';
import { OrderControlledReopenPanel } from '../components/OrderControlledReopenPanel';
import { ordersQueryClient } from '../api/orders/order_query_client';
import { ApiHttpError, ApiNetworkError, ApiTimeoutError } from '../api/shared/typed_errors';
import { sessionClient } from '../api/auth/session_client';
import { useAdminOperationsViews } from './admin_operations_view_cache';
import './ClientRosterPage.css';

type RosterFilters = {
  query: string;
  columnFilters: ClientRegistryColumnFilter[];
  sortBy: ClientRegistrySortBy;
  sortOrder: ClientRegistrySortOrder;
};

const defaultFilters: RosterFilters = {
  query: '', columnFilters: [], sortBy: 'case_no', sortOrder: 'asc',
};
const pageSize = 100;
const isAccessError = (error: unknown) => error instanceof ApiHttpError && (error.status === 401 || error.status === 403);
const isTransientListError = (error: unknown) => error instanceof ApiNetworkError || error instanceof ApiTimeoutError
  || (error instanceof ApiHttpError && error.status >= 500);

function toRequest(filters: RosterFilters, offset?: number): ClientRegistryListQuery {
  return {
    query: filters.query,
    ...(filters.columnFilters.length ? { columnFilters: filters.columnFilters } : {}),
    sortBy: filters.sortBy,
    sortOrder: filters.sortOrder,
    limit: pageSize,
    ...(offset === undefined ? {} : { offset }),
  };
}

function hasActiveFilter(filters: RosterFilters): boolean {
  return Boolean(filters.query.trim() || filters.columnFilters.length || filters.sortBy !== 'case_no' || filters.sortOrder !== 'asc');
}

const displayCooking = (value: boolean | null) => value === true ? '需要' : value === false ? '不需要' : '未登錄';
type RosterItem = ClientRegistryPageData['items'][number];
const staffObligationLabels: Record<string, string> = {
  service_pay: '薪資', adjustment: '調整', reversal: '沖正',
};

function clientDueDates(item: RosterItem, stage: NonNullable<RosterItem['client_obligation_dates']>[number]['obligation_type']) {
  if (item.client_obligation_dates === undefined) return '未載入';
  const dates = item.client_obligation_dates.filter((entry) => entry.obligation_type === stage);
  return dates.length ? dates.map((entry) => (
    <div key={entry.obligation_identity} title={entry.obligation_identity}>{entry.due_date ?? '無值'}</div>
  )) : '無值';
}

export interface ClientRosterPageProps {
  embedded?: boolean;
  initialCaseNo?: string;
  focusField?: string;
  onEditStateChange?: (state: RegistryEditState) => void;
  onReturnToCase?: (caseNo: string) => void;
  onOpenServiceArrangement?: (caseNo: string, recalculateDates: boolean) => void;
}

export const ClientRosterPage: React.FC<ClientRosterPageProps> = ({ embedded = false, initialCaseNo = '', focusField = '', onEditStateChange, onReturnToCase, onOpenServiceArrangement }) => {
  const views = useAdminOperationsViews();
  const staffIdentity = useStaffIdentityLabels();
  const initialSelection: RosterFilters = {
    query: views.clients.selection.query,
    columnFilters: views.clients.selection.columnFilters,
    sortBy: views.clients.selection.sortBy,
    sortOrder: views.clients.selection.sortOrder,
  };
  const [filters, setFilters] = useState<RosterFilters>(initialSelection);
  const tableTitleId = useId();
  const [appliedFilters, setAppliedFilters] = useState<RosterFilters>(initialSelection);
  const [pageOffset, setPageOffset] = useState(() => views.clients.selection.offset);
  const [page, setPage] = useState<ClientRegistryPageData | null>(() => {
    const cached = views.clients.roster.read(JSON.stringify({ ...initialSelection, offset: views.clients.selection.offset }));
    return cached && !cached.invalidated ? cached.data : null;
  });
  const hasPage = page !== null;
  const [loading, setLoading] = useState(() => {
    const cached = views.clients.roster.read(JSON.stringify({ ...initialSelection, offset: views.clients.selection.offset }));
    return !(cached && !cached.invalidated && Date.now() - cached.updatedAt < 30_000);
  });
  const [error, setError] = useState<string | null>(null);
  const caseScope = JSON.stringify([...new Set(page?.items.map(item => item.case_no))].sort());
  const [issueRevision, setIssueRevision] = useState(0);
  const [issueSnapshot, setIssueSnapshot] = useState<{
    scope: string;
    issues: ReadonlyMap<string, ImportFieldIssueCase>;
    failed: boolean;
    checkedAt: number;
  } | null>(null);
  const listIssues = issueSnapshot?.scope === caseScope ? issueSnapshot.issues : undefined;
  const listIssuesError = issueSnapshot?.scope === caseScope && issueSnapshot.failed;
  useEffect(() => {
    const caseNos = JSON.parse(caseScope) as string[];
    if (!caseNos.length) {
      setIssueSnapshot(null);
      return;
    }
    const controller = new AbortController();
    void loadCurrentImportFieldIssuesForCases(caseNos, { signal: controller.signal })
      .then(items => {
        if (!controller.signal.aborted) setIssueSnapshot({ scope: caseScope, issues: new Map(items.map(item => [item.case_no, item])), failed: false, checkedAt: Date.now() });
      })
      .catch(caught => {
        if (controller.signal.aborted) return;
        setIssueSnapshot(previous => ({
          scope: caseScope,
          issues: isTransientListError(caught) && previous?.scope === caseScope ? previous.issues : new Map(),
          failed: true,
          checkedAt: Date.now(),
        }));
      });
    return () => controller.abort();
  }, [caseScope, issueRevision]);
  const [selectedCaseNo, setSelectedCaseNo] = useState<string | null>(null);
  const [detail, setDetail] = useState<ClientRegistryDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const [exportMessage, setExportMessage] = useState<string | null>(null);
  const [exportError, setExportError] = useState<string | null>(null);
  const [editState, setEditState] = useState<RegistryEditState>({ dirty: false, busy: false });
  const [deletionBusy, setDeletionBusy] = useState(false);
  const [orderOperation, setOrderOperation] = useState<'cancel' | 'reopen' | 'historical-unserved' | null>(null);
  const [orderOperationBusy, setOrderOperationBusy] = useState(false);
  const [orderRefreshing, setOrderRefreshing] = useState(false);
  const [reopenObserved, setReopenObserved] = useState(false);
  const [orderRefreshError, setOrderRefreshError] = useState(false);
  const canManageOrder = sessionClient.getUser()?.capabilities.includes('system.administration') === true;
  const [linkedOrderStatus, setLinkedOrderStatus] = useState<{ caseNo: string; status: string } | null>(null);
  const listedOrder = page?.items.find(item => item.case_no === selectedCaseNo);
  const selectedOrderStatus = listedOrder
    ? listedOrder.order_status
    : linkedOrderStatus?.caseNo === selectedCaseNo ? linkedOrderStatus.status : undefined;
  const canCorrectHistoricalUnserved = canManageOrder && detail?.case_no === selectedCaseNo
    && selectedOrderStatus === '訂單取消' && !orderRefreshError;
  const canCancel = canManageOrder && detail?.case_no === selectedCaseNo && !isCancellationTerminalStatus(selectedOrderStatus);
  const canReopen = canManageOrder && selectedOrderStatus === '訂單取消' && !reopenObserved;
  const orderBusy = orderOperationBusy || orderRefreshing;
  useEffect(() => {
    if (!canManageOrder || !detail || listedOrder) return;
    const controller = new AbortController();
    void ordersQueryClient.getOrderDetail(detail.case_no, { signal: controller.signal }).then(order => {
      if (!controller.signal.aborted && order.case_no === detail.case_no) {
        setLinkedOrderStatus({ caseNo: order.case_no, status: order.order_status });
      }
    }).catch(() => { /* Keep the client detail available when the independent Orders lookup fails. */ });
    return () => controller.abort();
  }, [canManageOrder, detail, listedOrder]);
  useEffect(() => {
    onEditStateChange?.({ ...editState, busy: editState.busy || deletionBusy || orderBusy });
  }, [editState, deletionBusy, orderBusy, onEditStateChange]);
  const detailRequest = useRef(0);
  const listRequest = useRef(0);
  const tableViewport = useRef<HTMLDivElement>(null);
  const tableRef = useRef<HTMLTableElement>(null);
  const tableLayout = useRosterTableLayout({
    columns: clientRosterColumns,
    storageKey: 'lu.roster.layout.client.v1',
  });
  const [scrollRail, setScrollRail] = useState({ left: 0, max: 0, thumb: 100 });
  const syncScrollRail = useCallback(() => {
    const viewport = tableViewport.current;
    if (!viewport) return;
    const next = { left: viewport.scrollLeft, max: Math.max(0, viewport.scrollWidth - viewport.clientWidth),
      thumb: viewport.scrollWidth ? Math.max(24, Math.min(viewport.clientWidth - 24, viewport.clientWidth * viewport.clientWidth / viewport.scrollWidth)) : 24 };
    setScrollRail(previous => previous.left === next.left && previous.max === next.max && previous.thumb === next.thumb ? previous : next);
  }, []);
  useEffect(() => {
    const viewport = tableViewport.current;
    if (!viewport) return;
    const observer = new ResizeObserver(syncScrollRail);
    observer.observe(viewport);
    if (viewport.firstElementChild) observer.observe(viewport.firstElementChild);
    syncScrollRail();
    return () => observer.disconnect();
  }, [hasPage, tableLayout.totalWidth, tableLayout.orderedVisibleColumns.length, syncScrollRail]);

  const clearRosterAccess = () => {
    views.clients.roster.clear();
    ++detailRequest.current;
    setPage(null);
    setIssueSnapshot(null);
    setSelectedCaseNo(null);
    setDetail(null);
    setDetailLoading(false);
    setExportMessage(null);
  };

  const handleRosterListError = (caught: unknown) => {
    if (isAccessError(caught)) clearRosterAccess();
    else if (!isTransientListError(caught)) setPage(null);
    setError(caught instanceof Error ? caught.message : '客戶名冊清單載入失敗。');
  };

  const load = async (nextFilters: RosterFilters, nextOffset = 0, { force = true }: { force?: boolean } = {}) => {
    views.clients.selection = {
      ...views.clients.selection,
      query: nextFilters.query,
      columnFilters: nextFilters.columnFilters,
      sortBy: nextFilters.sortBy,
      sortOrder: nextFilters.sortOrder,
      offset: nextOffset,
    };
    const requestId = ++listRequest.current;
    const key = JSON.stringify({ ...nextFilters, offset: nextOffset });
    const cached = views.clients.roster.read(key);
    if (!force && cached && !cached.invalidated && Date.now() - cached.updatedAt < 30_000) {
      setPage(cached.data);
      setAppliedFilters(nextFilters);
      setPageOffset(nextOffset);
      setError(null);
      setLoading(false);
      return;
    }
    const cacheRevision = views.clients.roster.revision;
    const request = toRequest(nextFilters, nextOffset || undefined);
    setLoading(true);
    setError(null);
    try {
      const result = await clientRegistryClient.list(request);
      if (requestId !== listRequest.current) return;
      views.clients.roster.write(key, result, cacheRevision);
      setPage(result);
      setAppliedFilters(nextFilters);
      setPageOffset(nextOffset);
      if (listIssuesError || (issueSnapshot?.scope === caseScope && Date.now() - issueSnapshot.checkedAt >= 30_000)) {
        setIssueRevision(previous => previous + 1);
      }
    } catch (caught) {
      if (requestId !== listRequest.current) return;
      handleRosterListError(caught);
    } finally {
      if (requestId === listRequest.current) setLoading(false);
    }
  };

  useEffect(() => { void load(initialSelection, views.clients.selection.offset, { force: false }); }, []);

  const applyFilters = (event: React.FormEvent) => {
    event.preventDefault();
    views.clients.roster.invalidate();
    void load(filters);
  };
  const clearFilters = () => {
    setFilters(defaultFilters);
    views.clients.roster.invalidate();
    void load(defaultFilters);
  };
  const changeSort = (sortBy: ClientRegistrySortBy, order?: ClientRegistrySortOrder) => {
    const sortOrder: ClientRegistrySortOrder = order ?? (appliedFilters.sortBy === sortBy && appliedFilters.sortOrder === 'asc' ? 'desc' : 'asc');
    const nextFilters = { ...appliedFilters, sortBy, sortOrder };
    setFilters({ ...nextFilters, query: filters.query });
    void load(nextFilters);
  };
  const applyColumn = (field: ClientRegistryFilterField, predicate?: ClientRegistryColumnFilter) => {
    const columnFilters = appliedFilters.columnFilters.filter((item) => item.field !== field);
    if (predicate) columnFilters.push(predicate);
    const nextFilters = { ...appliedFilters, columnFilters };
    setFilters({ ...nextFilters, query: filters.query });
    views.clients.roster.invalidate();
    void load(nextFilters);
  };
  const renderHeaderCell = (col: ClientRosterColumnConfig) => {
    const thProps = tableLayout.getThProps(col.id);
    const sortBy = col.sortBy;
    const filterCol = col.filterField ? rosterFilterColumns.find((item) => item.field === col.filterField) : undefined;
    const isFrozen = tableLayout.frozenIds.has(col.id);
    const ariaSort = sortBy && appliedFilters.sortBy === sortBy
      ? appliedFilters.sortOrder === 'asc' ? 'ascending' : 'descending'
      : undefined;
    return (
      <th
        scope="col"
        key={col.id}
        title={col.headerTitle}
        aria-sort={ariaSort}
        className={thProps.className}
        style={thProps.style}
      >
        <div className="client-roster-column-heading">
          {sortBy ? (
            <button type="button" disabled={loading} onClick={() => changeSort(sortBy)}>{col.label}{sortLabel(sortBy)}</button>
          ) : (
            <span className="roster-column-label" title={col.label}>{col.label}</span>
          )}
          {filterCol && (
            <ClientRosterColumnFilter
              column={filterCol}
              active={appliedFilters.columnFilters.find((item) => item.field === filterCol.field)}
              disabled={loading}
              drawerOpen={selectedCaseNo !== null}
              isFrozen={isFrozen}
              canHide={!col.locked}
              onApply={(predicate) => applyColumn(filterCol.field, predicate)}
              onSort={sortBy ? (order) => changeSort(sortBy, order) : undefined}
              onToggleFreeze={() => tableLayout.toggleColumnFreeze(col.id)}
              onHideColumn={!col.locked ? () => tableLayout.hideColumn(col.id) : undefined}
              onAutoFitWidth={() => tableLayout.autoFitColumn(col.id, tableRef.current)}
            />
          )}
        </div>
        <RosterColumnResizer columnId={col.id} label={col.label} layout={tableLayout} tableRef={tableRef} />
      </th>
    );
  };
  const renderCellContent = (item: RosterItem, colId: ClientRosterColumnId): React.ReactNode => {
    switch (colId) {
      case 'case_no': return item.case_no;
      case 'virtual_account': {
        if (item.case_no.startsWith('A') && item.effective_virtual_account !== undefined
            && item.imported_virtual_accounts.length > 0) {
          return item.effective_virtual_account ?? '待確認';
        }
        return item.imported_virtual_accounts.length
          ? item.imported_virtual_accounts.map((value) => <div key={value} title={value}>{value}</div>)
          : item.built_in_virtual_account ?? '—';
      }
      case 'name': return item.name ?? '—';
      case 'identity_status': return item.identity_status ?? '尚未登錄';
      case 'phone': return item.phone ?? '—';
      case 'district': return item.district ?? '';
      case 'multi_birth_count': return item.multi_birth_count ?? '—';
      case 'service_days': return item.service_days ?? '—';
      case 'service_type': return item.service_type ?? '尚未登錄';
      case 'requires_cooking': return displayCooking(item.requires_cooking);
      case 'planned_start_date': return item.planned_start_date ?? '—';
      case 'order_status': return item.order_status ?? '—';
      case 'deposit_due_date': return clientDueDates(item, 'deposit');
      case 'first_due_date': return clientDueDates(item, 'first');
      case 'second_due_date': return clientDueDates(item, 'second');
      case 'staff_obligation_due_date': return item.staff_obligation_dates === undefined ? '未載入' : item.staff_obligation_dates.length ? item.staff_obligation_dates.map((entry) => (
        <div key={`${entry.obligation_identity}:${entry.due_date ?? ''}`} title={entry.obligation_identity}>
          {staffIdentity.label(entry.staff_id, entry.staff_name)}／{staffObligationLabels[entry.obligation_kind] ?? entry.obligation_kind}：{entry.due_date ?? '無值'}
        </div>
      )) : '無值';
      case 'subsidy_return_due_date': return clientDueDates(item, 'subsidy_return');
      case 'estimated_self_funded_staff_due_date': return item.estimated_self_funded_staff_due_date ?? '—';
      case 'claim_application_ym': return item.claim_application_year === undefined || item.claim_application_month === undefined ? '未載入'
        : item.claim_application_year !== null && item.claim_application_month !== null
        ? `${item.claim_application_year}-${String(item.claim_application_month).padStart(2, '0')}`
        : '無值';
    }
  };
  const previousPage = () => void load(appliedFilters, Math.max(0, pageOffset - pageSize));
  const nextPage = () => {
    if (page?.next_offset !== null && page?.next_offset !== undefined) {
      void load(appliedFilters, page.next_offset);
    }
  };
  const sortLabel = (sortBy: ClientRegistrySortBy) => appliedFilters.sortBy === sortBy ? (appliedFilters.sortOrder === 'asc' ? ' ↑' : ' ↓') : '';
  const readDetail = async (caseNo: string) => {
    const request = ++detailRequest.current;
    setOrderOperation(null); setOrderRefreshError(false); setLinkedOrderStatus(null); setReopenObserved(false);
    setSelectedCaseNo(caseNo); setDetail(null); setDetailError(null); setDetailLoading(true);
    try {
      const result = await clientRegistryClient.query(caseNo, undefined, true);
      if (detailRequest.current === request) setDetail(result);
    } catch (caught) {
      if (detailRequest.current === request) setDetailError(caught instanceof Error ? caught.message : '完整客戶資料載入失敗。');
    } finally {
      if (detailRequest.current === request) setDetailLoading(false);
    }
  };
  const openDetail = (caseNo: string) => requestLeave(() => { void readDetail(caseNo); });
  useEffect(() => {
    if (initialCaseNo) void openDetail(initialCaseNo);
  }, [initialCaseNo]);
  useEffect(() => () => { ++detailRequest.current; ++listRequest.current; }, []);
  const refreshDetail = async () => {
    if (!selectedCaseNo) throw new Error('未選取案件。');
    const request = ++detailRequest.current;
    const originalListId = listRequest.current;
    const result = await clientRegistryClient.query(selectedCaseNo, undefined, true);
    if (request !== detailRequest.current) throw new Error('案件已切換，請重新開啟。');
    setDetail(result);
    if (!loading && originalListId === listRequest.current) {
      const listId = ++listRequest.current;
      const cacheRevision = views.clients.roster.revision;
      try {
        const refreshedPage = await clientRegistryClient.list(toRequest(appliedFilters, pageOffset || undefined));
        if (listId === listRequest.current) {
          views.clients.roster.write(JSON.stringify({ ...appliedFilters, offset: pageOffset }), refreshedPage, cacheRevision);
          setPage(refreshedPage);
          setError(null);
          setIssueRevision(previous => previous + 1);
        }
      } catch (caught) {
        if (listId === listRequest.current) handleRosterListError(caught);
        throw caught;
      } finally {
        if (listId === listRequest.current) setLoading(false);
      }
    }
    return result;
  };
  const { requestLeave } = useUnsavedNavigation();
  const closeDetail = () => {
    if (editState.busy || deletionBusy || orderBusy) return;
    requestLeave(() => {
    setEditState({ dirty: false, busy: false });
    detailRequest.current += 1;
    setOrderOperation(null);
    setSelectedCaseNo(null); setDetail(null); setDetailError(null); setDetailLoading(false);
    });
  };
  const refreshAfterOrderOperation = async () => {
    setOrderRefreshError(false);
    setOrderRefreshing(true);
    if (orderOperation === 'historical-unserved') setLinkedOrderStatus(null);
    const request = detailRequest.current + 1;
    try { await refreshDetail(); }
    catch { if (detailRequest.current === request) setOrderRefreshError(true); }
    finally { setOrderRefreshing(false); }
  };
  const observedOrderOperation = () => {
    views.invalidateWorkbench();
    views.invalidateSchedulingMonths();
    views.invalidateClients();
    if (orderOperation === 'reopen') setReopenObserved(true);
    void refreshAfterOrderOperation();
  };
  const exportClientRoster = async () => {
    if (exporting) return;
    setExporting(true); setExportMessage(null); setExportError(null);
    try {
      const artifact = await clientRegistryClient.downloadClientRoster();
      const objectUrl = URL.createObjectURL(artifact.blob);
      const anchor = document.createElement('a');
      anchor.href = objectUrl; anchor.download = artifact.filename; anchor.click();
      URL.revokeObjectURL(objectUrl);
      setExportMessage('客戶名冊 Excel 已下載。');
    } catch (caught) {
      setExportError(caught instanceof Error ? caught.message : '客戶名冊匯出失敗。');
    } finally {
      setExporting(false);
    }
  };

  return <div className={`client-roster-page${embedded ? ' client-roster-page--embedded' : ''}`}>
    {!embedded && <header><div><h1>客戶名冊清單</h1><p>以案件為單位快速瀏覽與比較。💡 <strong>點選任一案件列即可開啟右側抽屜</strong>，查看詳細資料並於<strong>「客戶帳務」</strong>區塊直接補登或調整<strong>歷史服務天數</strong>與重算帳務。</p></div></header>}
    {page && <nav className="client-roster-pagination" aria-label="客戶名冊分頁">
      <button type="button" disabled={loading || pageOffset === 0} onClick={previousPage}>上一頁</button>
      <span aria-live="polite">第 {Math.floor(pageOffset / pageSize) + 1} 頁<span className="client-roster-page-count">（本頁 {page.items.length} 筆）</span></span>
      <button type="button" disabled={loading || page.next_offset == null} onClick={nextPage}>下一頁</button>
    </nav>}
    <form className="client-roster-filters" onSubmit={applyFilters}>
      <label>搜尋<input aria-label="搜尋客戶名冊清單" value={filters.query} placeholder="案件編號、姓名或電話" onChange={(event) => setFilters((value) => ({ ...value, query: event.target.value }))} /></label>
      <div className="client-roster-filter-actions"><button type="submit" disabled={loading}>搜尋</button><button type="button" disabled={exporting || loading || !!error} onClick={() => void exportClientRoster()}>{exporting ? '匯出中…' : '匯出客戶名冊'}</button></div>
    </form>
    <div className="client-roster-active-filters" aria-label="已套用篩選">
      <span className="client-roster-filter-help">點欄名旁的 ▾ 可篩選、隱藏或凍結；拖曳欄位右緣調整寬度（雙擊自動貼齊）。不同欄位的條件會同時套用。</span>
      {appliedFilters.query.trim() && <span className="client-roster-filter-chip">搜尋：{appliedFilters.query}<button type="button" disabled={loading} aria-label="清除搜尋條件" onClick={() => { const next = { ...appliedFilters, query: '' }; setFilters(next); void load(next); }}>×</button></span>}
      {appliedFilters.columnFilters.map((predicate) => <span className="client-roster-filter-chip" key={predicate.field}>{rosterFilterSummary(predicate)}<button type="button" disabled={loading} aria-label={`清除${rosterFilterColumns.find((item) => item.field === predicate.field)!.label}篩選`} onClick={() => applyColumn(predicate.field)}>×</button></span>)}
      {!loading && filters.query !== appliedFilters.query && <span role="status">搜尋文字已變更，請按「搜尋」更新清單。</span>}
    </div>
    {exportMessage && <p role="status" className="client-roster-message">{exportMessage}</p>}
    {exportError && <p role="alert" className="client-roster-message">{exportError}</p>}
    {error && !page && <p role="alert" className="client-roster-message">{error} 請按「搜尋」重新讀取清單。</p>}
    {listIssuesError && <p role="alert" className="client-roster-message">暫時無法確認哪些案件有進件欄位問題。請按「搜尋」重新讀取名冊。</p>}
    {loading && !page && <p id={`${tableTitleId}-loading`} role="status" className="client-roster-message">
      正在載入客戶名冊清單…
    </p>}
    {!loading && !error && page?.items.length === 0 && <p role="status" className="client-roster-message">{hasActiveFilter(appliedFilters) ? '沒有符合篩選條件的案件。' : '目前沒有可顯示的案件。'}</p>}
    {(page || error) && <div className="client-roster-table-frame">
      <div className="client-roster-table-title">
        <span id={tableTitleId}>客戶名冊清單{page && `（第 ${Math.floor(pageOffset / pageSize) + 1} 頁）`}</span>
        {page && <span id={`${tableTitleId}-loading`} role="status" className="client-roster-refresh-status">
          {loading ? `正在更新客戶名冊，暫時顯示上次查詢的第 ${Math.floor(pageOffset / pageSize) + 1} 頁與原篩選條件。` : error ? <span role="alert" title={error}>更新失敗，暫顯上次結果；請按搜尋重讀。</span> : ''}
        </span>}
        <div className="client-roster-table-actions">
          <RosterColumnPicker layout={tableLayout} disabled={loading} />
          <button type="button" disabled={loading} onClick={clearFilters}>清除全部篩選</button>
        </div>
      </div>
      {page && <div ref={tableViewport} id="client-roster-table-viewport" className="client-roster-table-wrap" role="region" aria-label="客戶名冊，可上下及左右捲動" aria-describedby={loading ? `${tableTitleId}-loading` : undefined} tabIndex={0} aria-busy={loading} onScroll={syncScrollRail}><table ref={tableRef} aria-labelledby={tableTitleId} className="roster-table-adjustable" style={{ width: `${tableLayout.totalWidth}px` }}>
      <RosterColGroup layout={tableLayout} />
      <thead><tr>{tableLayout.orderedVisibleColumns.map(renderHeaderCell)}</tr></thead>
      <tbody>{page.items.map((item) => <tr
        key={item.case_no}
        className={selectedCaseNo === item.case_no ? 'is-selected' : undefined}
        tabIndex={0}
        aria-haspopup="dialog"
        aria-expanded={selectedCaseNo === item.case_no}
        aria-label={`開啟案件 ${item.case_no} 詳細資料`}
        onClick={(event) => { event.currentTarget.focus(); void openDetail(item.case_no); }}
        onKeyDown={(event) => {
          if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            void openDetail(item.case_no);
          }
        }}
      >
        {tableLayout.orderedVisibleColumns.map((col) => {
          const tdProps = tableLayout.getTdProps(col.id);
          const content = renderCellContent(item, col.id);
          const cellTitle = typeof content === 'string' && content ? content : typeof content === 'number' ? String(content) : undefined;
          const issues = (listIssues?.get(item.case_no)?.issues ?? []).filter(issue => issue.field === col.id && (issue.owner !== 'order_terms' || col.id === 'requires_cooking'));
          const hasCookingIssue = col.id === 'requires_cooking' && issues.length > 0;
          return <td key={col.id} className={tdProps.className} style={tdProps.style} title={cellTitle} data-source-issue={hasCookingIssue || undefined}>{content}{issues.length > 0 && <small className="source-issue"> {issues.map(issue => issue.message).join('；')}</small>}</td>;
        })}
      </tr>)}</tbody>
    </table></div>}
    {page && scrollRail.max > 0 && <div className="client-roster-scroll-rail">
      <input type="range" aria-label="左右捲動客戶名冊" aria-controls="client-roster-table-viewport"
        aria-valuetext={`${Math.round(scrollRail.left / scrollRail.max * 100)}%`} min={0} max={scrollRail.max} step={1}
        value={Math.min(scrollRail.left, scrollRail.max)} style={{ '--roster-thumb-width': `${scrollRail.thumb}px` } as React.CSSProperties}
        onChange={event => { const left = Number(event.target.value); if (tableViewport.current) tableViewport.current.scrollLeft = left;
          setScrollRail(previous => ({ ...previous, left })); }} />
    </div>}
    </div>}
    <Drawer
      isOpen={selectedCaseNo !== null}
      onClose={closeDetail}
      title={selectedCaseNo ? `案件 ${selectedCaseNo} 詳細資料` : '案件詳細資料'}
      size="wide"
      closeLabel="關閉案件詳細資料"
      className="client-roster-detail-drawer"
      closeDisabled={editState.busy || deletionBusy || orderBusy}
    >
      {orderOperation && selectedCaseNo ? <>
        <div className="registry-return-row">
          <button type="button" disabled={orderBusy} onClick={() => requestLeave(() => setOrderOperation(null))}>返回案件詳細資料</button>
        </div>
        {orderOperation === 'reopen'
          ? <OrderControlledReopenPanel key={selectedCaseNo} caseNo={selectedCaseNo} startDisabled={reopenObserved}
              onObserved={observedOrderOperation} onBusyChange={setOrderOperationBusy} />
          : <OrderCancellationPanel key={selectedCaseNo} caseNo={selectedCaseNo} allowHistoricalRepair={false}
              historicalUnservedCorrection={orderOperation === 'historical-unserved'}
              onObserved={observedOrderOperation} onBusyChange={setOrderOperationBusy} />}
      </> : <>
      {canManageOrder && detail?.case_no === selectedCaseNo && <div className="registry-return-row">
        <button type="button" disabled={editState.busy || deletionBusy} onClick={() => requestLeave(() => {
          window.location.hash = `#clients?tab=applications&source_case=${encodeURIComponent(detail.case_no)}`;
        })}>以此案資料建立非市民新案</button>
      </div>}
      {(onReturnToCase || canCorrectHistoricalUnserved || canReopen || canCancel) && selectedCaseNo && <div className="registry-return-row">
      {onReturnToCase && <button type="button" disabled={editState.busy || deletionBusy} onClick={() => {
        if (editState.busy || deletionBusy) return;
        requestLeave(() => onReturnToCase(selectedCaseNo));
      }}>返回案件處理 →</button>}
      {canReopen && detail?.case_no === selectedCaseNo &&
        <button type="button" disabled={editState.busy || deletionBusy}
          onClick={() => requestLeave(() => setOrderOperation('reopen'))}>重開訂單</button>}
      {canCorrectHistoricalUnserved &&
        <button type="button" disabled={editState.busy || deletionBusy || orderBusy}
          onClick={() => requestLeave(() => setOrderOperation('historical-unserved'))}>更正歷史零服務</button>}
      {canCancel &&
        <button type="button" className="order-v2-danger" disabled={editState.busy || deletionBusy}
          onClick={() => requestLeave(() => { setReopenObserved(false); setOrderOperation('cancel'); })}>取消訂單</button>}
      </div>}
      {detailLoading && <p role="status" className="client-roster-message">正在載入完整客戶資料…</p>}
      {detailError && <p role="alert" className="client-roster-message">{detailError} 請關閉明細，再從名冊開啟同一筆案件。</p>}
      <div inert={deletionBusy}>
      {detail?.case_no === selectedCaseNo && <ClientRegistryDetailEditor key={detail.case_no} detail={detail} focusField={focusField} onRefresh={refreshDetail} onStateChange={setEditState} onOpenServiceArrangement={recalculateDates => {
        if (editState.busy) return;
        if (onOpenServiceArrangement) onOpenServiceArrangement(detail.case_no, recalculateDates);
        else window.location.hash = `#order-workbench-v2?case=${encodeURIComponent(detail.case_no)}&work=service&from=clients${recalculateDates ? '&recalculate=1' : ''}`;
      }} />}
      </div>
      {detail?.case_no === selectedCaseNo && <RegistryDeletionPanel key={`delete-${detail.case_no}`} kind="case" identity={detail.case_no} label={`案件 ${detail.case_no}`}
        disabled={editState.busy || editState.dirty} onBusyChange={setDeletionBusy} onDeleted={() => {
          ++detailRequest.current; ++listRequest.current;
          views.clients.roster.invalidate();
          setPage(current => current ? { ...current, items: current.items.filter(item => item.case_no !== detail.case_no) } : current);
          setSelectedCaseNo(null); setDetail(null); setDetailError(null); setEditState({ dirty: false, busy: false });
          void load(appliedFilters, pageOffset);
        }} />}
      </>}
      {orderRefreshError && <p role="alert">訂單異動已完成，名冊資料暫時無法更新。<button type="button" onClick={() => void refreshAfterOrderOperation()}>重新讀取名冊資料</button></p>}
    </Drawer>
  </div>;
};

export default ClientRosterPage;
