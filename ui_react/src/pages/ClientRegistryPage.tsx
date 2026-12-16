import { ManagementPageHeader } from '../components/ManagementPageHeader';
import { useUnsavedNavigation } from '../components/UnsavedChanges';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { clientRegistryClient } from '../api/client_registry/client_registry_client';
import type { ApprovedPendingCaseCitizensPage } from '../api/client_registry/client_registry_schemas';
import { LegacyVirtualAccountImport } from '../components/LegacyVirtualAccountImport';
import { RegistrationApplications } from '../components/RegistrationApplications';
import { ClientRosterPage } from './ClientRosterPage';
import type { RegistryEditState } from '../components/ClientRegistryDetailEditor';
import { formatTaipeiDateTime } from '../shared/taipeiTime';
import { useAdminOperationsViews } from './admin_operations_view_cache';
import './ClientRegistryPage.css';

type RegistryTab = 'roster' | 'pending-citizens' | 'virtual-accounts' | 'applications';

function PendingCaseCitizensPanel() {
  const [query, setQuery] = useState('');
  const [search, setSearch] = useState('');
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<ApprovedPendingCaseCitizensPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError('');
    void clientRegistryClient.approvedPendingCase(search, offset, 25, controller.signal)
      .then(result => {
        if (!controller.signal.aborted) setPage(result);
      })
      .catch(caught => {
        if (!controller.signal.aborted) setError(caught instanceof Error ? caught.message : '無法讀取已核准待建案市民。');
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [search, offset]);

  return <section className="client-registry-page" aria-label="已核准待建案市民">
    <header>
      <div>
        <h2>已核准待建案市民</h2>
        <p>已核准並建立客戶與問卷資料，但尚未由市府匯入案件編號（case_no）之市民清單。</p>
      </div>
      <form onSubmit={event => { event.preventDefault(); setOffset(0); setSearch(query.trim()); }}>
        <input type="search" aria-label="搜尋待建案市民" placeholder="搜尋姓名或電話" value={query} onChange={e => setQuery(e.target.value)} />
        <button type="submit" disabled={loading}>搜尋</button>
      </form>
    </header>
    {error && <p className="registration-applications__message" role="alert">{error}</p>}
    {loading ? <p role="status">正在載入已核准待建案市民…</p> : page && (page.items.length ? <>
      <table className="legacy-va-results">
        <thead>
          <tr><th>客戶編號</th><th>申請編號</th><th>姓名</th><th>電話</th><th>身分類別</th><th>問卷狀態</th><th>LINE 綁定</th><th>建檔時間</th></tr>
        </thead>
        <tbody>
          {page.items.map(item => <tr key={item.client_id}>
            <td>#{item.client_id}</td>
            <td>{item.registration_id ?? '—'}</td>
            <td>{item.name ?? '未填寫'}</td>
            <td>{item.phone ?? '—'}</td>
            <td>{item.identity_status ?? '一般市民'}</td>
            <td>{item.has_questionnaire ? '已建問卷（待匯入建案後關聯）' : '尚無問卷'}</td>
            <td>{item.line_bound ? '已綁定' : '未綁定'}</td>
            <td>{item.approved_at || item.created_at ? formatTaipeiDateTime(item.approved_at ?? item.created_at ?? '') : '—'}</td>
          </tr>)}
        </tbody>
      </table>
      <div className="registry-actions">
        <button type="button" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - 25))}>上一頁</button>
        <span>共 {page.total} 筆</span>
        <button type="button" disabled={page.next_offset === null} onClick={() => { if (page.next_offset !== null) setOffset(page.next_offset); }}>下一頁</button>
      </div>
    </> : <p>目前沒有已核准待建案的市民資料。</p>)}
  </section>;
}

export const ClientRegistryPage: React.FC = () => {
  const views = useAdminOperationsViews();
  const { requestLeave } = useUnsavedNavigation();
  const readLocation = () => {
    const params = new URLSearchParams(window.location.hash.split('?')[1] ?? '');
    const tab = params.get('tab');
    const activeTab: RegistryTab = tab === 'applications' || tab === 'virtual-accounts' || tab === 'pending-citizens'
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
      <button type="button" role="tab" aria-selected={activeTab === 'pending-citizens'} onClick={() => selectTab('pending-citizens')}>已核准待建案市民</button>
      <button type="button" role="tab" aria-selected={activeTab === 'virtual-accounts'} onClick={() => selectTab('virtual-accounts')}>虛擬帳號匯入</button>
      <button type="button" role="tab" aria-selected={activeTab === 'applications'} onClick={() => selectTab('applications')}>非市民申請</button>
    </div>
    <section role="tabpanel" aria-label={activeTab === 'roster' ? '客戶清單' : activeTab === 'pending-citizens' ? '已核准待建案市民' : activeTab === 'applications' ? '非市民申請' : '虛擬帳號匯入'}>
      {activeTab === 'roster' ? <ClientRosterPage embedded initialCaseNo={location.caseNo} focusField={location.field} onEditStateChange={onEditStateChange} onOpenServiceArrangement={(caseNo, recalculateDates) => { editState.current = { dirty: false, busy: false }; window.location.hash = `#order-workbench-v2?case=${encodeURIComponent(caseNo)}&work=service&from=clients${recalculateDates ? '&recalculate=1' : ''}`; }} onReturnToCase={location.fromWorkbench ? (caseNo) => { editState.current = { dirty: false, busy: false }; window.location.hash = `#order-workbench-v2?case=${encodeURIComponent(caseNo)}`; } : undefined} /> : activeTab === 'pending-citizens' ? <PendingCaseCitizensPanel /> : activeTab === 'applications' ? <RegistrationApplications key={`${location.registration}:${location.sourceCaseNo}`} sourceCaseNo={location.sourceCaseNo || undefined} initialId={location.registration?Number(location.registration):undefined} onEditStateChange={onEditStateChange} /> : <LegacyVirtualAccountImport />}
    </section>
  </div></>;
};

export default ClientRegistryPage;
