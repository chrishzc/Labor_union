/**
 * File: App.tsx
 * Description: 應用程式根元件，實作 Hash 路由、認證守衛、頁面切換與低頻頁面動態載入。
 */
import React, { Suspense, lazy, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { UnsavedChangesProvider, useUnsavedNavigation } from './components/UnsavedChanges';
import './styles/design-tokens.css';
import {
  MasterLayout,
  PAGE_SECTION_MAP,
  NAV_ITEMS,
  canNavigateToPage,
  type SectionType,
  type PageType,
} from './components/MasterLayout';
import { ErrorBoundary } from './components/ErrorBoundary';
import { StaffIdentityProvider } from './components/StaffIdentityProvider';
import { LoginPage } from './pages/LoginPage';
import { getAdminSessionScopeRevision, sessionClient, subscribeAdminSessionScope } from './api/auth/session_client';
import { AdminOperationsViewProvider } from './pages/admin_operations_view_cache';
import { ADMIN_SESSION_UNAUTHORIZED_EVENT } from './api/shared/transport';
import { OrderWorkbenchV2Page } from './pages/OrderWorkbenchV2Page';
import './pages/LineManagementPage.css';

const SchedulingPage = lazy(() =>
  import('./pages/SchedulingPage').then((m) => ({ default: m.SchedulingPage }))
);
const StaffPage = lazy(() =>
  import('./pages/StaffPage').then((m) => ({ default: m.StaffPage }))
);
const ClientRegistryPage = lazy(() =>
  import('./pages/ClientRegistryPage').then((m) => ({ default: m.ClientRegistryPage }))
);
const FinancePage = lazy(() =>
  import('./pages/FinancePage').then((m) => ({ default: m.FinancePage }))
);
const DataImportPage = lazy(() =>
  import('./pages/DataImportPage').then((m) => ({ default: m.DataImportPage }))
);
const ReportsPage = lazy(() =>
  import('./pages/ReportsPage').then((m) => ({ default: m.ReportsPage }))
);
const LineManagementPage = lazy(() =>
  import('./pages/LineManagementPage').then((m) => ({ default: m.LineManagementPage }))
);
const LineFaqStudioPage = lazy(() =>
  import('./pages/line_management/LineFaqStudioPage').then((m) => ({
    default: m.LineFaqStudioPage,
  }))
);
const AccountingParametersPage = lazy(() =>
  import('./pages/AccountingParametersPage').then((m) => ({
    default: m.AccountingParametersPage,
  }))
);
const PaymentReminderSettingsPage = lazy(() =>
  import('./pages/PaymentReminderSettingsPage').then((m) => ({
    default: m.PaymentReminderSettingsPage,
  }))
);
const AccountManagementPage = lazy(() =>
  import('./pages/AccountManagementPage').then((m) => ({ default: m.AccountManagementPage }))
);
const ContractTemplatesPage = lazy(() =>
  import('./pages/ContractTemplatesPage').then((m) => ({ default: m.ContractTemplatesPage }))
);
const DatabaseBackupPage = lazy(() =>
  import('./pages/DatabaseBackupPage').then((m) => ({ default: m.DatabaseBackupPage }))
);
const NotificationTasksPage = lazy(() =>
  import('./pages/NotificationTasksPreviewPage').then((m) => ({
    default: m.NotificationTasksPage,
  }))
);

export const HASH_ALIASES: Record<string, PageType> = {
  databrowser: 'clients',
  'data-browser': 'clients',
  'client-roster': 'clients',
  line: 'line-management',
  'line-management': 'line-management',
  'line-faq': 'line-faq',
  'line-ai': 'line-faq',
  'line-ai-events': 'line-faq',
  'line-notifications': 'line-notifications',
  'line-interface': 'line-interface',
  'line-studio': 'line-interface',
  'line-liff-studio': 'line-interface',
  'order-beta': 'order-workbench-v2',
  'historical-service-accounting': 'clients',
};

/** 舊版 #line-management?tab= 深連結依分頁責任導向新頁面。 */
const LINE_TAB_PAGES: Record<string, PageType> = {
  push_queue: 'line-notifications',
  richmenu: 'line-interface',
  message_flow: 'line-notifications',
  liff: 'line-interface',
};

const DEFAULT_PAGE: PageType = 'order-workbench-v2';

function getPageFromHash(): PageType {
  const [hashPath, hashQuery = ''] = window.location.hash.replace(/^#\/?/, '').split('?', 2);
  const tab = new URLSearchParams(hashQuery).get('tab') ?? '';
  if (tab === 'delivery' && ['line', 'line-management', 'line-notifications'].includes(hashPath)) return 'notifications';
  if (hashPath === 'line-interface' && tab === 'message_flow') return 'line-notifications';
  if (hashPath === 'line-management' || hashPath === 'line') {
    const tabPage = Object.hasOwn(LINE_TAB_PAGES, tab) ? LINE_TAB_PAGES[tab] : undefined;
    if (tabPage) return tabPage;
  }
  if (Object.hasOwn(HASH_ALIASES, hashPath)) {
    return HASH_ALIASES[hashPath];
  }
  if (Object.hasOwn(PAGE_SECTION_MAP, hashPath)) {
    return hashPath as PageType;
  }
  return DEFAULT_PAGE;
}

const AppContent: React.FC = () => {
  const { requestLeave } = useUnsavedNavigation();
  const committedHash = useRef(window.location.hash);
  const [isLoggedIn, setIsLoggedIn] = useState<boolean>(() => sessionClient.isAuthenticated());
  const sessionScope = useSyncExternalStore(subscribeAdminSessionScope, getAdminSessionScopeRevision);
  const [requestedPage, setRequestedPage] = useState<PageType>(getPageFromHash);
  const [lineManagementNavigation, setLineManagementNavigation] = useState(0);
  const [notificationNavigation, setNotificationNavigation] = useState(0);
  const [notificationTasksNavigation, setNotificationTasksNavigation] = useState(0);
  const [workbenchHomeRequest, setWorkbenchHomeRequest] = useState(0);
  const isRoot = sessionClient.getUser()?.is_root === true;
  const currentPage = canNavigateToPage(requestedPage, isRoot) ? requestedPage : DEFAULT_PAGE;

  // 永遠自當前頁面確定性派生所屬分區，杜絕 HMR 快取或非同步狀態脫鉤
  const currentSection: SectionType = PAGE_SECTION_MAP[currentPage] || 'operations';

  useEffect(() => {
    const handleHashChange = (event: HashChangeEvent) => {
      const nextHash = window.location.hash;
      const page = getPageFromHash();
      if ((page === 'line-management' || page === 'line-notifications' || page === 'notifications') && event.newURL && new URL(event.newURL).hash !== nextHash) return;
      const previousHash = event.oldURL ? new URL(event.oldURL).hash : committedHash.current;
      if (nextHash === committedHash.current && (page !== 'line-notifications' || nextHash === previousHash)) return;
      window.history.replaceState(null, '', previousHash || '#order-workbench-v2');
      requestLeave(() => {
        committedHash.current = nextHash;
        window.history.replaceState(null, '', nextHash);
        setRequestedPage(page);
        if (page === 'line-management') setLineManagementNavigation(value => value + 1);
        if (page === 'line-notifications') setNotificationNavigation(value => value + 1);
        if (page === 'notifications' && new URLSearchParams(nextHash.split('?')[1]).get('tab') === 'delivery') {
          setNotificationTasksNavigation(value => value + 1);
        }
        window.dispatchEvent(new HashChangeEvent('hashchange'));
      });
    };

    window.addEventListener('hashchange', handleHashChange, true);
    return () => {
      window.removeEventListener('hashchange', handleHashChange, true);
    };
  }, [requestLeave]);

  useEffect(() => {
    if (!isLoggedIn || requestedPage === currentPage) return;
    const allowedHash = `#${currentPage}`;
    committedHash.current = allowedHash;
    window.history.replaceState(null, '', allowedHash);
    setRequestedPage(currentPage);
  }, [currentPage, isLoggedIn, requestedPage]);

  useEffect(() => {
    const handleSessionUnauthorized = (event: Event) => {
      const rejectedToken = event instanceof CustomEvent
        ? (event.detail as { rejectedToken?: unknown } | null)?.rejectedToken
        : null;
      if (typeof rejectedToken !== 'string' || rejectedToken !== sessionClient.getToken()) return;
      sessionClient.clearSession();
      setIsLoggedIn(false);
      window.location.hash = '#login';
    };

    window.addEventListener(ADMIN_SESSION_UNAUTHORIZED_EVENT, handleSessionUnauthorized);
    return () => window.removeEventListener(ADMIN_SESSION_UNAUTHORIZED_EVENT, handleSessionUnauthorized);
  }, []);

  const handleSelectPage = (page: PageType) => {
    if (page === 'order-workbench-v2' && currentPage === page) {
      setWorkbenchHomeRequest(value => value + 1);
      return;
    }
    window.location.hash = `#${page}`;
  };

  const handleSelectSection = (section: SectionType) => {
    // 切換頂部大分區時，自動跳轉至該分區的第一個子頁面
    const firstPage = NAV_ITEMS.find(
      (item) => item.section === section && canNavigateToPage(item.id, isRoot),
    );
    if (firstPage) {
      handleSelectPage(firstPage.id);
    }
  };

  const handleLoginSuccess = (_username: string) => {
    setIsLoggedIn(true);
    const targetPage = getPageFromHash();
    const currentHash = window.location.hash;
    const targetHash = targetPage === 'order-workbench-v2'
      && currentHash.startsWith('#order-workbench-v2?')
      && new URLSearchParams(currentHash.split('?')[1]).has('substitute')
      ? currentHash
      : `#${targetPage}`;
    committedHash.current = targetHash;
    setRequestedPage(targetPage);
    window.location.hash = targetHash;
  };

  const handleLogout = () => {
    requestLeave(() => {
      void sessionClient.logout().finally(() => {
        setIsLoggedIn(false);
        committedHash.current = '#login';
        window.location.hash = '#login';
      });
    });
  };

  if (!isLoggedIn || !sessionClient.isAuthenticated()) {
    return (
      <ErrorBoundary>
        <LoginPage onLoginSuccess={handleLoginSuccess} />
      </ErrorBoundary>
    );
  }

  return (
    <ErrorBoundary>
      <MasterLayout
        currentSection={currentSection}
        currentPage={currentPage}
        onSelectSection={handleSelectSection}
        onSelectPage={handleSelectPage}
        onLogout={handleLogout}
      >
        <AdminOperationsViewProvider key={sessionScope}>
        <ErrorBoundary key={currentPage}>
        <StaffIdentityProvider key={currentPage} enabled={['order-workbench-v2', 'clients', 'finance', 'payment-reminder-settings', 'line-management', 'line-notifications', 'line-interface'].includes(currentPage)}>
        <Suspense fallback={<div className="app-route-loading" role="status" aria-live="polite">載入頁面中…</div>}>
        {/* Operations Section */}
        {currentPage === 'notifications' && <NotificationTasksPage key={notificationTasksNavigation} />}
        {currentPage === 'order-workbench-v2' && <OrderWorkbenchV2Page homeNavigationRequest={workbenchHomeRequest} />}
        {currentPage === 'scheduling' && <SchedulingPage />}
        {currentPage === 'staff' && <StaffPage />}
        {currentPage === 'clients' && <ClientRegistryPage />}
        {currentPage === 'data-import' && <DataImportPage />}
        {currentPage === 'reports' && <ReportsPage />}

        {/* LINE Hub Section */}
        {currentPage === 'line-management' && <LineManagementPage key={lineManagementNavigation} scope="service" />}
        {currentPage === 'line-notifications' && <LineManagementPage key={notificationNavigation} scope="notifications" />}
        {currentPage === 'line-interface' && <LineManagementPage scope="interface" />}
        {currentPage === 'line-faq' && <LineFaqStudioPage />}

        {/* Finance Section */}
        {currentPage === 'finance' && <FinancePage />}
        {currentPage === 'accounting-parameters' && <AccountingParametersPage />}
        {currentPage === 'payment-reminder-settings' && <PaymentReminderSettingsPage />}

        {/* Audit & System Section */}
        {currentPage === 'account-management' && <AccountManagementPage />}
        {currentPage === 'contract-templates' && <ContractTemplatesPage />}
        {currentPage === 'database-backup' && <DatabaseBackupPage />}
        </Suspense>
        </StaffIdentityProvider>
        </ErrorBoundary>
        </AdminOperationsViewProvider>
      </MasterLayout>
    </ErrorBoundary>
  );
};

export const App: React.FC = () => <UnsavedChangesProvider><AppContent /></UnsavedChangesProvider>;

export default App;
