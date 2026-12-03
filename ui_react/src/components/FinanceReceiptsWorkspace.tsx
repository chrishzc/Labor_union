import { useState } from 'react';
import { useUnsavedNavigation } from './UnsavedChanges';
import { SubsidyPeriodWorkbench } from './SubsidyPeriodWorkbench';
import { FinanceReceivableItems, type ReceivableFilters } from './FinanceReceivableItems';
export const financeMoney = (value: number | bigint | null) => value === null ? '待確認' : `NT$ ${value.toLocaleString('zh-TW')}`;
type Props = { revision: number; initialSource?: 'client' | 'government'; initialRecovery?: boolean; initialFilters?:ReceivableFilters; onFiltersChange?:(filters:ReceivableFilters)=>void; onOpenCase: (caseNo: string) => void; onOpenSubsidy: (caseNo: string) => void };
export function FinanceReceiptsWorkspace({revision,initialSource='client',initialFilters,onFiltersChange,onOpenCase,onOpenSubsidy}:Props) {
  const {requestLeave}=useUnsavedNavigation();
  const [source,setSource]=useState(initialSource);
  const [refresh,setRefresh]=useState(0);
  return <section className="finance-workspace finance-collection" aria-label="收款清單">
    <div className="finance-section-heading"><div><h2>應收款</h2><p>依到期月份查看跨案件款項；單案完整資料由案件帳務查閱。</p></div><button type="button" className="finance-reload-btn" onClick={()=>setRefresh(value=>value+1)}>重新整理</button></div>
      <div className="finance-filter-bar"><label>收款來源<select className="finance-select" value={source} onChange={event=>{const value=event.target.value as typeof source;requestLeave(()=>setSource(value));}}><option value="client">客戶收款</option><option value="government">政府補助／代墊回收</option></select></label></div>
      {source==='government'?<SubsidyPeriodWorkbench revision={revision+refresh} onOpenCase={onOpenSubsidy}/>:<FinanceReceivableItems revision={revision+refresh} initialFilters={initialFilters} onFiltersChange={onFiltersChange} onCase={onOpenCase} onSubsidy={onOpenSubsidy}/>}
  </section>;
}
