/** 營運報表與月嫂分析入口；補助報表唯一入口位於帳務工作台。 */
import React, {useState} from 'react';
import {OperationsReportsWorkspace} from '../components/reports/OperationsReportsWorkspace';
import {StaffPerformancePanel} from '../components/reports/StaffPerformancePanel';
import {useUnsavedNavigation} from '../components/UnsavedChanges';
import { ManagementPageHeader } from '../components/ManagementPageHeader';
import { useAdminOperationsViews } from './admin_operations_view_cache';

export const ReportsPage: React.FC = () => {
  const views = useAdminOperationsViews();
  const [initialStaffId] = useState(() => {
    const value = Number(new URLSearchParams(window.location.hash.split('?')[1] ?? '').get('staff_id'));
    return Number.isSafeInteger(value) && value > 0 ? value : undefined;
  });
  const [workspace, setWorkspaceState] = useState<'operations' | 'staff'>(
    initialStaffId ? 'staff' : views.reports.selection.workspace,
  );
  const setWorkspace = (next: 'operations' | 'staff') => {
    views.reports.selection.workspace = next;
    setWorkspaceState(next);
  };
  const { requestLeave } = useUnsavedNavigation();
  return <>
    <ManagementPageHeader
      title={workspace === 'operations' ? '📊 工會營運報表' : '月嫂表現分析'}
      description={workspace === 'operations'
        ? '查看案件受理與服務工時，或下載完整報表。補助請到「帳務中心」查詢。'
        : '接案數、排班工時與本期認列金額'}
    />
    <nav className="reports-analysis-navigation" aria-label="報表工作區">
    <button type="button" aria-pressed={workspace === 'operations'} onClick={() => requestLeave(() => setWorkspace('operations'))}>營運報表</button>
    <button type="button" aria-pressed={workspace === 'staff'} onClick={() => requestLeave(() => setWorkspace('staff'))}>月嫂表現分析</button>
  </nav>{workspace === 'operations' ? <OperationsReportsWorkspace mode="operations" /> : <StaffPerformancePanel initialStaffId={initialStaffId} />}</>;
};

export default ReportsPage;
