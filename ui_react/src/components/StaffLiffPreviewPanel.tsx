/**
 * File: StaffLiffPreviewPanel.tsx
 * Description: 提供管理員選擇任一月嫂，透過同源 iframe 與同源 postMessage 唯讀預覽其真實 LIFF 畫面。
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { CalendarDays, PackageSearch, RefreshCw, ShieldCheck, TriangleAlert, UserRound, WalletCards } from 'lucide-react';
import { compareStaffUnionNumbers, staffDisplayLabel } from '../adapters/staff/staff_directory_adapter';
import { sessionClient } from '../api/auth/session_client';
import {
  staffLiffPreviewClient,
  type StaffLiffPreviewClient,
} from '../api/line_staff_liff_preview/staff_liff_preview_client';
import type { StaffLiffPreviewContext } from '../api/line_staff_liff_preview/staff_liff_preview_schemas';
import { applicationUrl } from '../api/shared/application_fetch';
import {
  loadAllStaffDirectoryPages,
  staffDirectoryClient,
  type StaffDirectoryClient,
} from '../api/staff_directory/staff_directory_client';
import type { StaffDirectorySummary } from '../api/staff_directory/staff_directory_schemas';

export type StaffLiffPreviewTab = 'staff-schedule' | 'staff-orders' | 'staff-payout' | 'staff-profile';

const PREVIEW_TABS: ReadonlyArray<{
  id: StaffLiffPreviewTab;
  label: string;
  title: string;
  icon: React.ComponentType<{ 'aria-hidden'?: React.AriaAttributes['aria-hidden'] }>;
}> = [
  { id: 'staff-schedule', label: '排班月曆', title: '月嫂排班月曆唯讀預覽', icon: CalendarDays },
  { id: 'staff-orders', label: '案件查詢', title: '月嫂案件查詢唯讀預覽', icon: PackageSearch },
  { id: 'staff-payout', label: '薪資查詢', title: '月嫂薪資查詢唯讀預覽', icon: WalletCards },
  { id: 'staff-profile', label: '我的資料', title: '月嫂我的資料唯讀預覽', icon: UserRound },
];

export interface StaffLiffPreviewPanelProps {
  initialStaffId?: number | null;
  staffDirectory?: Pick<StaffDirectoryClient, 'queryPage'>;
  previewClient?: StaffLiffPreviewClient;
  getToken?: () => string | null;
}

function bindingBadge(context: StaffLiffPreviewContext) {
  if (context.binding_resolved) {
    return { className: 'is-bound', label: 'LINE 已綁定', icon: ShieldCheck };
  }
  if (!context.has_line_user_id && !context.binding_resolved) {
    return { className: 'is-unbound', label: 'LINE 未綁定', icon: TriangleAlert };
  }
  return { className: 'is-mismatch', label: 'LINE 綁定狀態異常，請檢查身分綁定', icon: TriangleAlert };
}

export const StaffLiffPreviewPanel: React.FC<StaffLiffPreviewPanelProps> = ({
  initialStaffId = null,
  staffDirectory = staffDirectoryClient,
  previewClient = staffLiffPreviewClient,
  getToken = () => sessionClient.getToken(),
}) => {
  const [directoryLoading, setDirectoryLoading] = useState(true);
  const [directoryError, setDirectoryError] = useState<string | null>(null);
  const [staffList, setStaffList] = useState<StaffDirectorySummary[]>([]);
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedStaffId, setSelectedStaffId] = useState<number | null>(
    initialStaffId && initialStaffId > 0 ? initialStaffId : null,
  );
  const [activeView, setActiveView] = useState<StaffLiffPreviewTab>('staff-schedule');
  const [contextLoading, setContextLoading] = useState(false);
  const [contextError, setContextError] = useState<string | null>(null);
  const [previewContext, setPreviewContext] = useState<StaffLiffPreviewContext | null>(null);
  const [reloadNonce, setReloadNonce] = useState(0);
  const iframeRef = useRef<HTMLIFrameElement | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setDirectoryLoading(true);
    setDirectoryError(null);
    loadAllStaffDirectoryPages(staffDirectory.queryPage.bind(staffDirectory), { pageSize: 200 }, { signal: controller.signal })
      .then((page) => {
        if (controller.signal.aborted) return;
        const sorted = [...page.items].sort((left, right) =>
          compareStaffUnionNumbers(
            { id: left.id, unionNo: left.union_no },
            { id: right.id, unionNo: right.union_no },
          ),
        );
        setStaffList(sorted);
        setSelectedStaffId((current) => {
          if (current !== null) return current;
          if (initialStaffId && initialStaffId > 0) return initialStaffId;
          return sorted[0]?.id ?? null;
        });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        setDirectoryError(error instanceof Error ? error.message : '無法讀取月嫂名冊。');
      })
      .finally(() => {
        if (!controller.signal.aborted) setDirectoryLoading(false);
      });
    return () => controller.abort();
  }, [initialStaffId, staffDirectory]);

  useEffect(() => {
    if (selectedStaffId === null) {
      setPreviewContext(null);
      setContextError(null);
      return;
    }
    const controller = new AbortController();
    setContextLoading(true);
    setContextError(null);
    previewClient
      .getContext(selectedStaffId, { signal: controller.signal })
      .then((ctx) => {
        if (!controller.signal.aborted) setPreviewContext(ctx);
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        setPreviewContext(null);
        setContextError(error instanceof Error ? error.message : '無法讀取月嫂預覽狀態。');
      })
      .finally(() => {
        if (!controller.signal.aborted) setContextLoading(false);
      });
    return () => controller.abort();
  }, [selectedStaffId, previewClient, reloadNonce]);

  const filteredStaff = useMemo(() => {
    const keyword = searchQuery.trim().toLowerCase();
    if (!keyword) return staffList;
    return staffList.filter((item) => {
      const unionNo = (item.union_no ?? '').toLowerCase();
      const name = (item.name ?? '').toLowerCase();
      return unionNo.includes(keyword) || name.includes(keyword) || String(item.id).includes(keyword);
    });
  }, [staffList, searchQuery]);

  useEffect(() => {
    if (directoryLoading || !searchQuery.trim()) return;
    if (filteredStaff.length === 0) return;
    if (selectedStaffId === null || !filteredStaff.some((item) => item.id === selectedStaffId)) {
      setSelectedStaffId(filteredStaff[0].id);
    }
  }, [directoryLoading, filteredStaff, searchQuery, selectedStaffId]);

  const sendAuthToIframe = useCallback(() => {
    const targetWindow = iframeRef.current?.contentWindow;
    const token = getToken();
    if (!targetWindow || !token) return;
    targetWindow.postMessage(
      { type: 'union:staff-liff-preview-auth', token },
      window.location.origin,
    );
  }, [getToken]);

  useEffect(() => {
    const handleMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin) return;
      if (event.source !== iframeRef.current?.contentWindow) return;
      if (!event.data || typeof event.data !== 'object') return;
      if ((event.data as { type?: unknown }).type !== 'union:staff-liff-preview-ready') return;
      sendAuthToIframe();
    };
    window.addEventListener('message', handleMessage);
    return () => window.removeEventListener('message', handleMessage);
  }, [sendAuthToIframe]);

  const activeTabMeta = PREVIEW_TABS.find((tab) => tab.id === activeView) ?? PREVIEW_TABS[0];
  const iframeSrc =
    selectedStaffId !== null && selectedStaffId > 0
      ? applicationUrl(`/api/v1/line/identity/studio-preview/${activeView}?admin_preview=1&staff_id=${selectedStaffId}`)
      : null;
  const badge = previewContext ? bindingBadge(previewContext) : null;
  const BadgeIcon = badge?.icon ?? ShieldCheck;

  return (
    <section className="line-table-container staff-liff-preview-panel" data-control-id="line.staff-liff-preview">
      <div className="line-section-heading">
        <div>
          <h2>月嫂 LIFF 唯讀預覽（除錯視角）</h2>
          <p>以手機寬度載入真實月嫂 LIFF 頁面檢視排班、訂單、薪資與個人資料。已停用所有寫入與送出動作。</p>
        </div>
        {selectedStaffId !== null && (
          <button
            type="button"
            className="line-secondary-btn"
            onClick={() => setReloadNonce((value) => value + 1)}
          >
            <RefreshCw aria-hidden="true" />
            重新載入預覽
          </button>
        )}
      </div>

      <div className="staff-liff-preview-controls">
        <div className="staff-liff-preview-field">
          <label htmlFor="staff-liff-preview-select">
            選擇月嫂（{filteredStaff.length} / {staffList.length}）
          </label>
          <select
            id="staff-liff-preview-select"
            value={selectedStaffId !== null ? String(selectedStaffId) : ''}
            onChange={(event) => {
              const next = Number.parseInt(event.target.value, 10);
              setSelectedStaffId(Number.isInteger(next) && next > 0 ? next : null);
            }}
            disabled={directoryLoading}
          >
            {directoryLoading ? (
              <option value="">正在載入月嫂清單…</option>
            ) : (
              filteredStaff.length === 0 && <option value="">無符合的月嫂</option>
            )}
            {filteredStaff.map((staff) => (
              <option key={staff.id} value={String(staff.id)}>
                {staffDisplayLabel(staff.union_no, staff.name ?? `月嫂 #${staff.id}`)} (#{staff.id})
              </option>
            ))}
          </select>
        </div>
        <div className="staff-liff-preview-field">
          <label htmlFor="staff-liff-preview-search">快速篩選（工會編號或姓名，選填）</label>
          <input
            id="staff-liff-preview-search"
            type="search"
            placeholder="例如：E038 或 林敏真"
            value={searchQuery}
            onChange={(event) => setSearchQuery(event.target.value)}
          />
        </div>
      </div>

      {directoryError && <div className="line-error" role="alert">{directoryError}</div>}

      {selectedStaffId !== null && (
        <div className="staff-liff-preview-diagnostics">
          {contextLoading && <span className="staff-liff-diagnostic-loading">正在讀取月嫂綁定診斷…</span>}
          {contextError && <div className="line-error" role="alert">{contextError}</div>}
          {previewContext && badge && (
            <>
              <div className="staff-liff-diagnostic-identity">
                <strong>{staffDisplayLabel(previewContext.union_no, previewContext.staff_name)}</strong>
                <span>系統編號 #{previewContext.staff_id}</span>
                {previewContext.status && <span>狀態：{previewContext.status}</span>}
              </div>
              <span className={`staff-liff-binding-badge ${badge.className}`} data-testid="staff-liff-binding-badge">
                <BadgeIcon aria-hidden="true" />
                {badge.label}
              </span>
            </>
          )}
        </div>
      )}

      <div className="staff-liff-preview-tabs" role="tablist" aria-label="LIFF 預覽頁面">
        {PREVIEW_TABS.map((tab) => {
          const TabIcon = tab.icon;
          const isSelected = activeView === tab.id;
          return (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={isSelected}
              className={`staff-liff-preview-tab ${isSelected ? 'active' : ''}`}
              onClick={() => setActiveView(tab.id)}
            >
              <TabIcon aria-hidden="true" />
              {tab.label}
            </button>
          );
        })}
      </div>

      <div className="staff-liff-preview-stage">
        {iframeSrc && previewContext !== null && !contextError ? (
          <div className="staff-liff-preview-phone-frame">
            <iframe
              key={`${selectedStaffId}:${activeView}:${reloadNonce}`}
              ref={iframeRef}
              className="staff-liff-preview-iframe"
              src={iframeSrc}
              title={activeTabMeta.title}
              referrerPolicy="no-referrer"
              sandbox="allow-scripts allow-same-origin"
              onLoad={sendAuthToIframe}
            />
          </div>
        ) : selectedStaffId === null && !directoryLoading ? (
          <p className="line-loading">請從上方選擇要預覽的月嫂。</p>
        ) : null}
      </div>
    </section>
  );
};

export default StaffLiffPreviewPanel;
