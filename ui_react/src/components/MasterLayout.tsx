/**
 * File: MasterLayout.tsx
 * Description: 系統主版面容器元件，以 typed 效能快照、會話主體與 canonical 導航呈現管理端狀態。
 */
import React, { useEffect, useRef, useState } from 'react';
import {
  Bell,
  BookOpenText,
  CalendarDays,
  CircleDollarSign,
  ClipboardList,
  Database,
  FileBarChart,
  FileSpreadsheet,
  HeartHandshake,
  LayoutDashboard,
  LogOut,
  Menu,
  MessageCircle,
  PanelTop,
  Send,
  UserRound,
  UsersRound,
  X,
  type LucideIcon,
} from 'lucide-react';
import './MasterLayout.css';
import {
  fetchPerformanceSnapshot,
  type PerformanceSnapshot,
} from '../api/system/system_status_client';
import { sessionClient } from '../api/auth/session_client';
import { notificationTasksClient, NOTIFICATION_TASKS_CHANGED } from '../api/line_notifications/notification_tasks_client';

export type SectionType = 'operations' | 'line' | 'finance' | 'audit';
export type PageType = 
  | 'notifications'
  | 'order-workbench-v2'
  | 'scheduling'
  | 'staff'
  | 'clients'
  | 'data-import'
  | 'reports'
  | 'line-management'
  | 'line-faq'
  | 'line-notifications'
  | 'line-interface'
  | 'finance'
  | 'accounting-parameters'
  | 'payment-reminder-settings'
  | 'account-management'
  | 'contract-templates'
  | 'database-backup';

export const PAGE_SECTION_MAP: Record<PageType, SectionType> = {
  'notifications': 'operations',
  'order-workbench-v2': 'operations',
  'scheduling': 'operations',
  'staff': 'operations',
  'clients': 'operations',
  'data-import': 'operations',
  'reports': 'operations',

  'line-management': 'line',
  'line-faq': 'line',
  'line-notifications': 'line',
  'line-interface': 'line',

  'finance': 'finance',
  'accounting-parameters': 'finance',
  'payment-reminder-settings': 'finance',

  'account-management': 'audit',
  'contract-templates': 'audit',
  'database-backup': 'audit',
};

export interface NavItem {
  id: PageType;
  icon: LucideIcon;
  label: string;
  section: SectionType;
}

export const NAV_ITEMS: NavItem[] = [
  // Operations Section
  { id: 'order-workbench-v2', icon: LayoutDashboard, label: '待辦看板', section: 'operations' },
  { id: 'scheduling', icon: CalendarDays, label: '排班日曆', section: 'operations' },
  { id: 'staff', icon: UsersRound, label: '月嫂名冊', section: 'operations' },
  { id: 'clients', icon: HeartHandshake, label: '客戶名冊', section: 'operations' },
  { id: 'data-import', icon: Database, label: '資料中心', section: 'operations' },
  { id: 'reports', icon: FileBarChart, label: '營運報表', section: 'operations' },

  // LINE Section
  { id: 'line-management', icon: ClipboardList, label: 'LINE 營運', section: 'line' },
  { id: 'line-notifications', icon: Send, label: '通知與發送', section: 'line' },
  { id: 'line-interface', icon: PanelTop, label: 'LINE 介面設定', section: 'line' },
  { id: 'line-faq', icon: BookOpenText, label: 'LINE 常見問答', section: 'line' },

  // Finance Section
  { id: 'finance', icon: CircleDollarSign, label: '帳務中心', section: 'finance' },
  { id: 'accounting-parameters', icon: CircleDollarSign, label: '帳務參數設定', section: 'finance' },
  { id: 'payment-reminder-settings', icon: Bell, label: '帳務通知設定', section: 'finance' },

  // Audit & System Section
  { id: 'account-management', icon: UserRound, label: '帳號權限', section: 'audit' },
  { id: 'contract-templates', icon: FileSpreadsheet, label: '契約模板', section: 'audit' },
  { id: 'database-backup', icon: Database, label: '資料庫備份', section: 'audit' },
];

export function canNavigateToPage(page: PageType, isRoot: boolean): boolean {
  return page !== 'account-management' || isRoot;
}

const SECTION_LABELS: Record<SectionType, string> = {
  operations: '營運作業',
  line: 'LINE 專區',
  finance: '帳務作業',
  audit: '稽核與系統',
};

export interface MasterLayoutProps {
  currentSection: SectionType;
  currentPage: PageType;
  onSelectSection: (section: SectionType) => void;
  onSelectPage: (page: PageType) => void;
  onLogout: () => void;
  children?: React.ReactNode;
}

export const MasterLayout: React.FC<MasterLayoutProps> = ({
  currentSection,
  currentPage,
  onSelectSection,
  onSelectPage,
  onLogout,
  children,
}) => {
  const [systemOnline, setSystemOnline] = useState<boolean | null>(null);
  const [latencyText, setLatencyText] = useState<string>('查詢中');
  const [recentErrorsText, setRecentErrorsText] = useState('');
  const [isDegraded, setIsDegraded] = useState<boolean>(false);
  const [showLogoutModal, setShowLogoutModal] = useState<boolean>(false);
  const [isSidebarOpen, setIsSidebarOpen] = useState(false);
  const [notificationCount,setNotificationCount] = useState<number|null>(null);
  const [notificationCountLoading,setNotificationCountLoading] = useState(true);
  const notificationRefresh = useRef<() => void>(() => {});
  const previousPage = useRef(currentPage);
  useEffect(() => {
    const abort = new AbortController();
    let busy = false;
    let refreshAgain = false;
    const load = async () => {
      if (busy) { refreshAgain = true; return; }
      busy = true;
      setNotificationCountLoading(true);
      try {
        const count = await notificationTasksClient.pendingCount(abort.signal);
        if (!abort.signal.aborted) setNotificationCount(count);
      } catch {
        if (!abort.signal.aborted) setNotificationCount(null);
      } finally {
        busy = false;
        if (!abort.signal.aborted) {
          setNotificationCountLoading(false);
          if (refreshAgain) { refreshAgain = false; void load(); }
        }
      }
    };
    const refresh = () => { void load(); };
    const focus = () => { if (!busy) void load(); };
    notificationRefresh.current = refresh;
    window.addEventListener(NOTIFICATION_TASKS_CHANGED,refresh);
    window.addEventListener('focus',focus);
    void load();
    return () => {
      abort.abort();
      notificationRefresh.current = () => {};
      window.removeEventListener(NOTIFICATION_TASKS_CHANGED,refresh);
      window.removeEventListener('focus',focus);
    };
  },[]);
  useEffect(() => {
    if (previousPage.current !== currentPage && (previousPage.current === 'notifications' || currentPage === 'notifications')) {
      notificationRefresh.current();
    }
    previousPage.current = currentPage;
  },[currentPage]);
  const notificationCountLabel = notificationCountLoading ? '正在確認待辦數量' : notificationCount === null ? '待辦數量無法確認，點此查看' : `${notificationCount} 項待辦`;
  const logoutCancelRef = useRef<HTMLButtonElement | null>(null);
  const logoutTriggerRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    let isMounted = true;

    async function loadSystemStatus() {
      try {
        const snapshot: PerformanceSnapshot = await fetchPerformanceSnapshot({ timeoutMs: 4000 });
        if (!isMounted) return;

        setSystemOnline(true);
        const p95 = snapshot.p95_response_time_upper_bound_ms;
        const avg = snapshot.average_response_time_ms;
        const { recent_error_count: count, error_window_seconds: windowSeconds } = snapshot;
        setRecentErrorsText(count === undefined || windowSeconds === undefined
          ? '' : `近 ${windowSeconds / 60} 分鐘有 ${count} 筆 HTTP 錯誤。`);

        if (p95 !== null && p95 >= 2000) {
          setIsDegraded(true);
          setLatencyText(`${p95}ms (延遲偏高)`);
        } else if (avg !== null) {
          setIsDegraded(false);
          setLatencyText(`${avg}ms`);
        } else if (p95 !== null) {
          setIsDegraded(false);
          setLatencyText(`${p95}ms`);
        } else {
          setIsDegraded(false);
          setLatencyText('在線');
        }
      } catch {
        if (!isMounted) return;
        setSystemOnline(false);
        setIsDegraded(false);
        setLatencyText('離線');
        setRecentErrorsText('');
      }
    }

    loadSystemStatus();

    return () => {
      isMounted = false;
    };
  }, []);

  useEffect(() => {
    if (!showLogoutModal) return undefined;
    logoutCancelRef.current?.focus();
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      setShowLogoutModal(false);
      logoutTriggerRef.current?.focus();
    };
    document.body.classList.add('modal-open');
    window.addEventListener('keydown', handleEscape);
    return () => {
      document.body.classList.remove('modal-open');
      window.removeEventListener('keydown', handleEscape);
    };
  }, [showLogoutModal]);

  const currentUser = sessionClient.getUser();
  const isRoot = currentUser?.is_root === true;
  const visibleNavItems = NAV_ITEMS.filter(
    (item) => item.section === currentSection && canNavigateToPage(item.id, isRoot),
  );
  const sidebarCurrentPage = currentPage;

  const handleSectionClick = (section: SectionType) => {
    setIsSidebarOpen(false);
    onSelectSection(section);
  };

  return (
    <div className="app-shell">
      {/* Top Primary Navbar */}
      <header className="top-navbar">
        <button
          type="button"
          className="mobile-menu-toggle"
          aria-label={isSidebarOpen ? '關閉功能選單' : '開啟功能選單'}
          aria-controls="application-sidebar"
          aria-expanded={isSidebarOpen}
          onClick={() => setIsSidebarOpen((value) => !value)}
        >
          {isSidebarOpen ? <X aria-hidden="true" /> : <Menu aria-hidden="true" />}
        </button>
        <button type="button" className="brand-section" onClick={() => handleSectionClick('operations')}>
          <HeartHandshake className="brand-logo" aria-hidden="true" />
          <span>月子工會管理系統</span>
        </button>

        {/* Primary 4 Section Tabs */}
        <nav className="primary-section-tabs" aria-label="主要工作區">
          <button
            className={`section-tab-btn ${currentSection === 'operations' ? 'active' : ''}`}
            onClick={() => handleSectionClick('operations')}
          >
            營運作業
          </button>
          <button
            className={`section-tab-btn ${currentSection === 'line' ? 'active' : ''}`}
            onClick={() => handleSectionClick('line')}
          >
            <MessageCircle size={17} aria-hidden="true" /> LINE 專區
          </button>
          <button
            className={`section-tab-btn ${currentSection === 'finance' ? 'active' : ''}`}
            onClick={() => handleSectionClick('finance')}
          >
            帳務作業
          </button>
          <button
            className={`section-tab-btn ${currentSection === 'audit' ? 'active' : ''}`}
            onClick={() => handleSectionClick('audit')}
          >
            稽核與系統
          </button>
        </nav>

        <label className="mobile-section-picker">
          <span className="sr-only">選擇主要工作區</span>
          <select
            value={currentSection}
            onChange={(event) => handleSectionClick(event.target.value as SectionType)}
          >
            {(Object.keys(SECTION_LABELS) as SectionType[]).map((section) => (
              <option key={section} value={section}>{SECTION_LABELS[section]}</option>
            ))}
          </select>
        </label>

        {/* Top Navbar Right Controls */}
        <div className="top-navbar-right">
          <div
            className="system-status-indicator"
            data-testid="system-status-indicator"
            title={systemOnline === null ? '正在確認系統連線，請稍候。'
              : systemOnline ? `${isDegraded ? '系統已連線，回應較慢，請等候處理結果。' : '系統連線正常。'}${recentErrorsText}`
              : '目前無法連線。若剛送出操作，連線恢復後請先核對原操作結果。'}
          >
            <span
              className={`status-dot ${systemOnline === null ? 'pending' : systemOnline ? (isDegraded ? 'degraded' : 'online') : 'offline'}`}
            />
            <span className="system-status-label">{systemOnline === null ? '查詢中' : systemOnline ? '系統在線' : '系統離線'}</span>
            <span className="sr-only">{systemOnline ? `，目前延遲 ${latencyText}。${recentErrorsText}` : ''}</span>
          </div>

          <button
            type="button"
            className={`notification-entry-button${currentPage === 'notifications' ? ' active' : ''}`}
            aria-label="開啟通知事項"
            aria-current={currentPage === 'notifications' ? 'page' : undefined}
            title={notificationCountLabel}
            onClick={() => onSelectPage('notifications')}
          >
            <Bell size={17} aria-hidden="true" />
            <span className="notification-entry-label">通知事項</span>
            <span className="notification-entry-count" aria-label={notificationCountLabel} aria-live="polite">{notificationCountLoading ? '…' : notificationCount ?? '?'}</span>
          </button>

          <details className="user-profile-menu">
            <summary className="user-profile-capsule">
              <UserRound size={17} aria-hidden="true" />
              <span className="user-profile-name">
                {currentUser?.display_name || currentUser?.username || '已登入使用者'}
              </span>
            </summary>
            <div className="user-profile-popover">
            <button
              ref={logoutTriggerRef}
              type="button"
              className="logout-action-btn"
              onClick={() => setShowLogoutModal(true)}
            >
              <LogOut size={17} aria-hidden="true" /> 登出
            </button>
            </div>
          </details>
        </div>
      </header>

      {/* App Body: Slim Sidebar + Main Content */}
      <div className="app-body">
        <aside
          id="application-sidebar"
          className={`slim-sidebar ${isSidebarOpen ? 'open' : ''}`}
          aria-label={`${SECTION_LABELS[currentSection]}功能`}
        >
          {visibleNavItems.map((item) => (
            (() => {
              const Icon = item.icon;
              return (
            <button
              key={item.id}
              className={`sidebar-nav-item ${sidebarCurrentPage === item.id ? 'active' : ''}`}
              onClick={() => {
                setIsSidebarOpen(false);
                onSelectPage(item.id);
              }}
              aria-current={sidebarCurrentPage === item.id ? 'page' : undefined}
              title={item.label}
            >
              <Icon className="sidebar-nav-icon" aria-hidden="true" />
              <span className="sidebar-nav-label">{item.label}</span>
            </button>
              );
            })()
          ))}
        </aside>

        {isSidebarOpen && (
          <button
            type="button"
            className="sidebar-backdrop"
            aria-label="關閉功能選單"
            onClick={() => setIsSidebarOpen(false)}
          />
        )}

        <main className="main-workspace">{children}</main>
      </div>

      {/* Stitch Nurture Core Logout Confirmation Modal */}
      {showLogoutModal && (
        <div
          className="logout-modal-backdrop"
          onClick={(e) => {
            if (e.target === e.currentTarget) setShowLogoutModal(false);
          }}
        >
          <div
            className="logout-modal-card"
            role="dialog"
            aria-modal="true"
            aria-labelledby="logout-dialog-title"
          >
            <div className="logout-modal-icon"><LogOut aria-hidden="true" /></div>
            <h2 id="logout-dialog-title" className="logout-modal-title">要登出嗎？</h2>
            <p className="logout-modal-desc">
              登出後將清除當前工作會話，下次進入需重新進行雙重身分驗證。
            </p>
            <div className="logout-modal-actions">
              <button
                ref={logoutCancelRef}
                type="button"
                className="logout-btn-cancel"
                onClick={() => setShowLogoutModal(false)}
              >
                取消
              </button>
              <button
                type="button"
                className="logout-btn-confirm"
                onClick={() => {
                  setShowLogoutModal(false);
                  onLogout();
                }}
              >
                確認登出
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export default MasterLayout;
