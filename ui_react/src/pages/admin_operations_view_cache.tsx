import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import type { OrderCoreStageWorkbenchViewModel } from '../adapters/orders/order_core_stage_projection_adapter';
import type { OrderSummaryCardViewModel } from '../adapters/orders/order_summary_adapter';
import type { StaffDirectoryCardViewModel } from '../adapters/staff/staff_directory_adapter';
import type { ImportFieldIssueCase } from '../api/case_import/import_field_issues';
import type { CoreStageCode } from '../api/orders/order_core_stage_projection_schemas';
import type { CaseStatisticsData } from '../api/reports/weekly_operations_report_schemas';
import { subscribeStaffAvailabilityChanges } from '../api/staff_availability/staff_availability_changes';
import { subscribeCaseAccountingChanges } from '../api/shared/case_accounting_changes';
import { subscribeClientRegistryChanges } from '../api/shared/client_registry_changes';
import { subscribeStaffDirectoryChanges } from '../api/shared/staff_directory_changes';
import { ADMIN_SESSION_UNAUTHORIZED_EVENT } from '../api/shared/transport';
import type { FinanceCaseListOrderStatus, FinanceCaseListPage } from '../api/finance_import/finance_accounting_client';
import type { AccountingRange, MonthlyAccountingReport } from '../api/finance_import/monthly_accounting_client';
import type {
  ClientRegistryColumnFilter,
  ClientRegistryPage as ClientRegistryPageData,
  ClientRegistrySortBy,
  ClientRegistrySortOrder,
} from '../api/client_registry/client_registry_schemas';
import type { adaptSubsidyReport } from '../adapters/reports/subsidy_report_query_adapter';
import type { adaptWeeklyOperationsReport } from '../adapters/reports/weekly_operations_report_adapter';
import type { NotificationCatalog, NotificationPage, NotificationSource } from '../api/line_notifications/notification_tasks_client';
import type { FinanceTab } from './FinancePage';
import type { HolidayRow } from '../adapters/scheduling/holiday_flow_adapter';
import type { CalendarMonthCacheEntry, CalendarCaseOptions, SchedulingViewSelection } from './SchedulingPage';

export const ADMIN_VIEW_FRESH_MS = 30_000;

interface Snapshot<T> {
  data: T;
  updatedAt: number;
  invalidated: boolean;
  partial?: boolean;
}

export function keepRecent<K, T>(entries: Map<K, T>, key: K, value: T, capacity: number): Map<K, T> {
  entries.delete(key);
  entries.set(key, value);
  if (entries.size > capacity) {
    const oldest = entries.keys().next();
    if (!oldest.done) entries.delete(oldest.value);
  }
  return entries;
}

class ViewCache<T> {
  private readonly entries = new Map<string, Snapshot<T>>();
  private readonly capacity: number;
  revision = 0;

  constructor(capacity: number) {
    this.capacity = capacity;
  }

  read(key: string): Snapshot<T> | undefined {
    return this.entries.get(key);
  }

  forget(key: string): void {
    this.entries.delete(key);
  }

  write(key: string, data: T, revision: number, complete = true): Snapshot<T> | undefined {
    if (revision !== this.revision) return undefined;
    const snapshot = { data, updatedAt: Date.now(), invalidated: false, ...(complete ? {} : { partial: true }) };
    keepRecent(this.entries, key, snapshot, this.capacity);
    return snapshot;
  }

  invalidate(matches: (key: string) => boolean = () => true): void {
    this.revision += 1;
    for (const [key, entry] of this.entries) {
      if (matches(key)) this.entries.set(key, { ...entry, invalidated: true });
    }
  }

  clear(): void {
    this.revision += 1;
    this.entries.clear();
  }
}

export function isFresh(snapshot: { updatedAt: number; invalidated: boolean; partial?: boolean } | undefined): boolean {
  return snapshot !== undefined && !snapshot.invalidated && !snapshot.partial && Date.now() - snapshot.updatedAt < ADMIN_VIEW_FRESH_MS;
}

export function isViewAccessDenied(error: unknown): error is Error & { status: 401 | 403 } {
  return error instanceof Error && 'status' in error && (error.status === 401 || error.status === 403);
}

export function viewTimestamp(updatedAt: number): string {
  return new Intl.DateTimeFormat('zh-TW', { hour: '2-digit', minute: '2-digit', second: '2-digit' }).format(updatedAt);
}

export type StatisticsPeriod = Pick<CaseStatisticsData, 'year'> & { quarter: number; month: number };

export type FinanceListSelection = {
  activeTab: FinanceTab | null;
  subTab: 'ongoing' | 'all';
  query: string;
  stage: string;
  orderStatus: FinanceCaseListOrderStatus | 'all';
  timing: 'all' | 'action' | 'future';
  cursorHistory: (string | null)[];
  monthlyRange: AccountingRange | null;
};

export type ClientRosterSelection = {
  activeTab: 'roster' | 'pending-citizens' | 'virtual-accounts' | 'applications';
  query: string;
  columnFilters: ClientRegistryColumnFilter[];
  sortBy: ClientRegistrySortBy;
  sortOrder: ClientRegistrySortOrder;
  offset: number;
};

export type StaffListSelection = {
  lifecycle: 'active' | 'retired';
  search: string;
};

export type ReportsViewSelection = {
  workspace: 'operations' | 'staff';
  reportKind: 'weekly' | 'quarterly' | 'annual';
  weeklyTab: 'cases' | 'subsidy' | 'service';
  startDate: string | null;
  endDate: string | null;
  year: number | null;
  quarter: number | null;
};

export type NotificationSnapshot = {
  catalog: NotificationCatalog;
  pools: Partial<Record<NotificationSource, NotificationPage>>;
  updatedAt: number;
};

class AdminOperationsViews {
  private workbenchRevision = 0;
  private readonly workbenchListeners = new Set<() => void>();

  readonly workbench = {
    selection: { stage: null as CoreStageCode | null, search: '' },
    core: new ViewCache<OrderCoreStageWorkbenchViewModel>(14),
    summaries: new ViewCache<ReadonlyMap<string, OrderSummaryCardViewModel>>(1),
    intake: new ViewCache<ReadonlyMap<string, ImportFieldIssueCase>>(14),
    statistics: new ViewCache<CaseStatisticsData>(8),
    statisticsPeriods: new Map<'subsidy' | 'non_citizen', StatisticsPeriod>(),
  };
  readonly scheduling = {
    selection: null as SchedulingViewSelection | null,
    directory: new ViewCache<{ staff: StaffDirectoryCardViewModel[]; nextCursor: number | null }>(1),
    options: new ViewCache<CalendarCaseOptions>(1),
    holidays: new ViewCache<readonly HolidayRow[]>(12),
    months: new Map<string, CalendarMonthCacheEntry>(),
  };
  readonly finance = {
    selection: {
      activeTab: null as FinanceTab | null,
      subTab: 'ongoing' as 'ongoing' | 'all',
      query: '',
      stage: 'all',
      orderStatus: 'all' as FinanceListSelection['orderStatus'],
      timing: 'all' as 'all' | 'action' | 'future',
      cursorHistory: [null] as (string | null)[],
      monthlyRange: null as AccountingRange | null,
    } satisfies FinanceListSelection,
    caseList: new ViewCache<FinanceCaseListPage>(20),
    monthly: new ViewCache<MonthlyAccountingReport>(6),
    subsidy: new ViewCache<ReturnType<typeof adaptSubsidyReport> | ReturnType<typeof adaptWeeklyOperationsReport>>(8),
  };
  readonly clients = {
    selection: {
      activeTab: 'roster' as 'roster' | 'pending-citizens' | 'virtual-accounts' | 'applications',
      query: '',
      columnFilters: [] as ClientRegistryColumnFilter[],
      sortBy: 'case_no' as ClientRegistrySortBy,
      sortOrder: 'asc' as ClientRegistrySortOrder,
      offset: 0,
    } satisfies ClientRosterSelection,
    roster: new ViewCache<ClientRegistryPageData>(12),
  };
  readonly staff = {
    selection: {
      lifecycle: 'active' as 'active' | 'retired',
      search: '',
    } satisfies StaffListSelection,
    directory: new ViewCache<StaffDirectoryCardViewModel[]>(4),
  };
  readonly reports = {
    selection: {
      workspace: 'operations' as 'operations' | 'staff',
      reportKind: 'weekly' as 'weekly' | 'quarterly' | 'annual',
      weeklyTab: 'cases' as 'cases' | 'subsidy' | 'service',
      startDate: null as string | null,
      endDate: null as string | null,
      year: null as number | null,
      quarter: null as number | null,
    } satisfies ReportsViewSelection,
    weekly: new ViewCache<ReturnType<typeof adaptWeeklyOperationsReport>>(8),
    subsidy: new ViewCache<ReturnType<typeof adaptSubsidyReport>>(8),
  };
  readonly notifications = {
    snapshot: null as NotificationSnapshot | null,
  };
  readonly scroll = new Map<'order-workbench-v2' | 'scheduling', number>();

  readonly getWorkbenchRevision = (): number => this.workbenchRevision;

  readonly subscribeWorkbench = (listener: () => void): (() => void) => {
    this.workbenchListeners.add(listener);
    return () => { this.workbenchListeners.delete(listener); };
  };

  invalidateWorkbench(scope: 'all' | 'actual-start-date' = 'all'): void {
    this.workbench.core.invalidate();
    this.workbench.summaries.invalidate();
    if (scope === 'all') {
      this.workbench.intake.invalidate();
      this.workbench.statistics.invalidate();
    }
    this.workbenchRevision += 1;
    this.workbenchListeners.forEach(listener => listener());
  }

  invalidateSchedulingMonths(staffId?: number): void {
    if (staffId === undefined) this.scheduling.options.invalidate();
    for (const [key, entry] of this.scheduling.months) {
      if (staffId === undefined || staffId === entry.target.staff.id) {
        this.scheduling.months.set(key, { ...entry, invalidated: true });
      }
    }
  }

  invalidateFinance(): void {
    this.finance.caseList.invalidate();
    this.finance.monthly.invalidate();
    this.finance.subsidy.invalidate();
    this.reports.weekly.invalidate();
    this.reports.subsidy.invalidate();
  }

  invalidateClients(): void {
    this.clients.roster.invalidate();
    this.workbench.summaries.invalidate();
    this.workbench.core.invalidate();
    this.workbench.intake.invalidate();
  }

  invalidateStaff(): void {
    this.staff.directory.invalidate();
    this.scheduling.directory.invalidate();
    this.scheduling.months.clear();
    this.scheduling.options.invalidate();
  }

  reset(): void {
    this.workbench.selection = { stage: null, search: '' };
    this.workbench.core.clear();
    this.workbench.summaries.clear();
    this.workbench.intake.clear();
    this.workbench.statistics.clear();
    this.workbench.statisticsPeriods.clear();
    this.scheduling.selection = null;
    this.scheduling.directory.clear();
    this.scheduling.options.clear();
    this.scheduling.holidays.clear();
    this.scheduling.months.clear();
    this.finance.selection = {
      activeTab: null, subTab: 'ongoing', query: '', stage: 'all', orderStatus: 'all', timing: 'all', cursorHistory: [null], monthlyRange: null,
    };
    this.finance.caseList.clear();
    this.finance.monthly.clear();
    this.finance.subsidy.clear();
    this.clients.selection = {
      activeTab: 'roster', query: '', columnFilters: [], sortBy: 'case_no', sortOrder: 'asc', offset: 0,
    };
    this.clients.roster.clear();
    this.staff.selection = { lifecycle: 'active', search: '' };
    this.staff.directory.clear();
    this.reports.selection = {
      workspace: 'operations', reportKind: 'weekly', weeklyTab: 'cases', startDate: null, endDate: null, year: null, quarter: null,
    };
    this.reports.weekly.clear();
    this.reports.subsidy.clear();
    this.notifications.snapshot = null;
    this.scroll.clear();
    this.workbenchRevision += 1;
    this.workbenchListeners.forEach(listener => listener());
  }
}

const AdminOperationsViewContext = createContext<AdminOperationsViews | null>(null);
const AdminOperationsViewResetContext = createContext<(() => void) | null>(null);

export function AdminOperationsViewProvider({ children }: { children: ReactNode }) {
  const [views, setViews] = useState(() => new AdminOperationsViews());
  const resetViews = useState(() => () => {
    setViews(current => {
      current.reset();
      return new AdminOperationsViews();
    });
  })[0];
  useEffect(() => subscribeStaffAvailabilityChanges(staffId => {
    views.invalidateSchedulingMonths(staffId);
    views.invalidateStaff();
  }), [views]);
  useEffect(() => subscribeCaseAccountingChanges(() => {
    views.invalidateWorkbench();
    views.invalidateFinance();
  }), [views]);
  useEffect(() => subscribeClientRegistryChanges(() => {
    views.invalidateClients();
  }), [views]);
  useEffect(() => subscribeStaffDirectoryChanges(() => {
    views.invalidateStaff();
  }), [views]);
  useEffect(() => {
    const onUnauthorized = () => resetViews();
    window.addEventListener(ADMIN_SESSION_UNAUTHORIZED_EVENT, onUnauthorized);
    return () => window.removeEventListener(ADMIN_SESSION_UNAUTHORIZED_EVENT, onUnauthorized);
  }, [resetViews]);
  return (
    <AdminOperationsViewResetContext.Provider value={resetViews}>
      <AdminOperationsViewContext.Provider value={views}>{children}</AdminOperationsViewContext.Provider>
    </AdminOperationsViewResetContext.Provider>
  );
}

export function useAdminOperationsViews(): AdminOperationsViews {
  const shared = useContext(AdminOperationsViewContext);
  const [standalone] = useState(() => shared ?? new AdminOperationsViews());
  return shared ?? standalone;
}

export function useOperationsScroll(views: AdminOperationsViews, page: 'order-workbench-v2' | 'scheduling', enabled: boolean) {
  useLayoutEffect(() => {
    if (!enabled) return;
    const saved = views.scroll.get(page);
    if (saved !== undefined && window.scrollY !== saved) window.scrollTo({ top: saved, behavior: 'instant' });
    const save = () => { views.scroll.set(page, window.scrollY); };
    window.addEventListener('scroll', save, { passive: true });
    return () => { window.removeEventListener('scroll', save); };
  }, [views, page, enabled]);
}

type QueryStatus = { kind: 'loading' } | { kind: 'ready' } | { kind: 'failed'; error: unknown };

export function useOperationsQuery<T>({ cache, queryKey, read, refreshKey = 0, enabled = true }: {
  cache: ViewCache<T>;
  queryKey: string;
  read: (signal: AbortSignal, publish: (data: T) => void) => Promise<T>;
  refreshKey?: number;
  enabled?: boolean;
}) {
  const resetViews = useContext(AdminOperationsViewResetContext);
  const views = useContext(AdminOperationsViewContext);
  const [status, setStatus] = useState<{ key: string; status: QueryStatus } | null>(null);
  const deniedRef = useRef<{ queryKey: string; deniedRefreshKey: number; resetPending: boolean; resetRefreshKey?: number; error: unknown } | null>(null);
  const snapshot = cache.read(queryKey);

  useLayoutEffect(() => {
    if (!enabled) return;
    const denied = deniedRef.current;
    if (denied?.queryKey === queryKey) {
      if (denied.resetPending && denied.resetRefreshKey === undefined) denied.resetRefreshKey = refreshKey;
      const preserveDenied = denied.resetPending
        ? denied.resetRefreshKey === refreshKey
        : denied.deniedRefreshKey === refreshKey;
      if (preserveDenied) {
        setStatus({ key: queryKey, status: { kind: 'failed', error: denied.error } });
        return;
      }
      deniedRef.current = null;
    } else if (denied) {
      deniedRef.current = null;
    }
    if (isFresh(cache.read(queryKey))) {
      setStatus({ key: queryKey, status: { kind: 'ready' } });
      return;
    }
    const controller = new AbortController();
    const revision = cache.revision;
    setStatus({ key: queryKey, status: { kind: 'loading' } });
    queueMicrotask(() => {
      if (controller.signal.aborted) return;
      void read(controller.signal, data => {
        if (!controller.signal.aborted && cache.write(queryKey, data, revision, false)) {
          setStatus({ key: queryKey, status: { kind: 'loading' } });
        }
      }).then(data => {
        if (!controller.signal.aborted && cache.write(queryKey, data, revision)) {
          setStatus({ key: queryKey, status: { kind: 'ready' } });
        }
      }).catch((error: unknown) => {
        if (!controller.signal.aborted && revision === cache.revision) {
          if (isViewAccessDenied(error)) {
            deniedRef.current = { queryKey, deniedRefreshKey: refreshKey, resetPending: error.status === 401 && Boolean(resetViews || views), error };
            cache.forget(queryKey);
            // A resource-level denial must not replace the provider and retry the same read.
            if (error.status === 401) {
              if (resetViews) resetViews();
              else views?.reset();
            }
          }
          setStatus({ key: queryKey, status: { kind: 'failed', error } });
        }
      });
    });
    return () => controller.abort();
  }, [cache, queryKey, read, refreshKey, enabled, resetViews, views]);

  const pending = status?.key === queryKey ? status.status : undefined;
  const currentStatus: QueryStatus = pending ?? (isFresh(snapshot) ? { kind: 'ready' } : { kind: 'loading' });
  return { snapshot, status: currentStatus };
}
