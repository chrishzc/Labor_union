import { ManagementPageHeader } from '../components/ManagementPageHeader';
import { useUnsavedNavigation } from '../components/UnsavedChanges';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { LegacyVirtualAccountImport } from '../components/LegacyVirtualAccountImport';
import { RegistrationApplications } from '../components/RegistrationApplications';
import { ClientRosterPage } from './ClientRosterPage';
import type { RegistryEditState } from '../components/ClientRegistryDetailEditor';
import { useAdminOperationsViews } from './admin_operations_view_cache';
import './ClientRegistryPage.css';

type RegistryTab = 'roster' | 'virtual-accounts' | 'applications';

export const ClientRegistryPage: React.FC = () => {
  const views = useAdminOperationsViews();
  const { requestLeave } = useUnsavedNavigation();
  const readLocation = () => {
    const params = new URLSearchParams(window.location.hash.split('?')[1] ?? '');
    const tab = params.get('tab');
    const activeTab: RegistryTab = tab === 'applications' || tab === 'virtual-accounts'
      ? tab
      : tab === 'roster'
        ? 'roster'
        : views.clients.selection.activeTab;
    return { caseNo: params.get('case') ?? '', field: params.get('field') ?? '', fromWorkbench: params.get('from') === 'workbench',
      tab: activeTab,
      sourceCaseNo: params.get('source_case') ?? '', registration:params.get('registration') ?? '' };
  };
  const [location, setLocation] = useState(readLocation);
  const [activeTab, setActiveTab] = useState<RegistryTab>(()=>readLocation().tab);
  const latestTab = useRef(activeTab);
  const editState = useRef<RegistryEditState>({ dirty: false, busy: false });
  const currentHash = useRef(window.location.hash);
  const onEditStateChange = useCallback((state: RegistryEditState) => { editState.current = state; }, []);
  const selectTab = (tab: RegistryTab) => {
    if (tab === latestTab.current || editState.current.busy) return;
    requestLeave(() => { editState.current = { dirty: false, busy: false }; latestTab.current = tab; views.clients.selection.activeTab = tab; setActiveTab(tab);
      const params=new URLSearchParams(window.location.hash.split('?')[1]);
      params.set('tab',tab);if(tab!=='applications'){params.delete('registration');params.delete('source_case');}
      window.history.replaceState(null,'',`#clients?${params}`);currentHash.current=window.location.hash;setLocation(readLocation());
    });
  };
  useEffect(() => {
    const navigate = () => {
      if (window.location.hash === currentHash.current) return;
      currentHash.current = window.location.hash;
      const next = readLocation();
      setLocation(next);
      latestTab.current = next.tab;
      setActiveTab(next.tab);
    };
    window.addEventListener('hashchange', navigate);
    return () => window.removeEventListener('hashchange', navigate);
  }, []);

  return <>
  <ManagementPageHeader title="客戶名冊" description="選擇案件後，可查看或編輯客戶資料、報名資料、照護與訂單條件。" />
  <div className="client-registry-hub">
    <div className="client-registry-tabs" role="tablist" aria-label="客戶名冊檢視">
      <button type="button" role="tab" aria-selected={activeTab === 'roster'} onClick={() => selectTab('roster')}>客戶清單</button>
      <button type="button" role="tab" aria-selected={activeTab === 'virtual-accounts'} onClick={() => selectTab('virtual-accounts')}>虛擬帳號匯入</button>
      <button type="button" role="tab" aria-selected={activeTab === 'applications'} onClick={() => selectTab('applications')}>非市民申請</button>
    </div>
    <section role="tabpanel" aria-label={activeTab === 'roster' ? '客戶清單' : activeTab === 'applications' ? '非市民申請' : '虛擬帳號匯入'}>
      {activeTab === 'roster' ? <ClientRosterPage embedded initialCaseNo={location.caseNo} focusField={location.field} onEditStateChange={onEditStateChange} onOpenServiceArrangement={(caseNo, recalculateDates) => { editState.current = { dirty: false, busy: false }; window.location.hash = `#order-workbench-v2?case=${encodeURIComponent(caseNo)}&work=service&from=clients${recalculateDates ? '&recalculate=1' : ''}`; }} onReturnToCase={location.fromWorkbench ? (caseNo) => { editState.current = { dirty: false, busy: false }; window.location.hash = `#order-workbench-v2?case=${encodeURIComponent(caseNo)}`; } : undefined} /> : activeTab === 'applications' ? <RegistrationApplications key={`${location.registration}:${location.sourceCaseNo}`} sourceCaseNo={location.sourceCaseNo || undefined} initialId={location.registration?Number(location.registration):undefined} onEditStateChange={onEditStateChange} /> : <LegacyVirtualAccountImport />}
    </section>
  </div></>;
};

export default ClientRegistryPage;
