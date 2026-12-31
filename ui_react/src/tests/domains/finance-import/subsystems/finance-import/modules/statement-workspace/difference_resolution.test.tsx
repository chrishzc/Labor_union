import {financeQueryError} from '../../../../../../fixtures/finance/typed_query_error';
import {ApiNetworkError,ApiHttpError} from '../../../../../../../api/shared/typed_errors';
import {act,fireEvent,render,screen,waitFor} from '@testing-library/react';
import {beforeEach,describe,expect,it,vi} from 'vitest';
import {AccountingDifferencePanel} from '../../../../../../../components/AccountingDifferencePanel';
import {differenceResolutionClient,type ClientDifferenceView} from '../../../../../../../api/client_finance/difference_resolution_client';
import {clientOverRefundRecoveryClient} from '../../../../../../../api/client_finance/client_over_refund_recovery_client';
vi.mock('../../../../../../../api/client_finance/difference_resolution_client',()=>({differenceResolutionClient:{client:vi.fn(),payroll:vi.fn(),staff:vi.fn(),apply:vi.fn()}}));
const view=():ClientDifferenceView=>({case_no:'CASE',version:4,items:[{identity:'first',label:'第一期',kind:'first',direction:'receivable_from_client',expected_ntd:10000,actual_ntd:9900,remaining_ntd:100,noncash_ntd:0,mode:'manual',computed_ntd:10100,effective_ntd:10000,status:'待處理',options:['loss','reduce_service_fee','union_bank_fee','manual_amount','adopt_calculation']}],events:[]});
beforeEach(()=>{vi.clearAllMocks();vi.mocked(differenceResolutionClient.client).mockResolvedValue(view());vi.mocked(differenceResolutionClient.payroll).mockResolvedValue({case_no:'CASE',version:1,items:[],events:[]});vi.mocked(differenceResolutionClient.staff).mockResolvedValue({case_no:'CASE',items:[],events:[]});vi.mocked(differenceResolutionClient.apply).mockResolvedValue(view());});
async function target(){fireEvent.change(await screen.findByLabelText('選擇款項'),{target:{value:'first'}});}
function select(action:string){fireEvent.change(screen.getByLabelText('處理方式'),{target:{value:action}});}
function confirm(){fireEvent.click(screen.getByRole('checkbox',{name:'我已核對款項、金額及處理方式'}));}
describe('explicit accounting difference choices',()=>{
 it('connects an open refund recovery to the existing cash owner without applying a noncash disposition',async()=>{
   const recovery=view();recovery.items=[{...recovery.items[0],identity:'recovery:1',kind:'over_refund_recovery',label:'客戶退款超付追償',options:['loss','absorb_overpayment']}];
   vi.mocked(differenceResolutionClient.client).mockResolvedValue(recovery);
   const query=vi.spyOn(clientOverRefundRecoveryClient,'query').mockResolvedValue({case_no:'CASE',recovery_identity:'recovery:1',remaining_amount_ntd:100,status:'open',recovery_version:1,account_version:4,source_row_reference:'bank:1',current_matchings:[]});
   render(<AccountingDifferencePanel caseNo="CASE" onChanged={vi.fn()}/>);
   const entry=await screen.findByText(/登記已追回的客戶退款/);fireEvent.click(entry);
   await screen.findByRole('heading',{name:'客戶退款超額追償'});
   expect(query).toHaveBeenCalledWith('CASE','recovery:1');
   expect(screen.queryByRole('button',{name:'授權人工調整'})).toBeNull();
   expect(differenceResolutionClient.apply).not.toHaveBeenCalled();query.mockRestore();
 });
 it('updates external receipt facts while preserving a draft and requiring its confirmation again',async()=>{
   const changed=vi.fn();const rendered=render(<AccountingDifferencePanel caseNo="CASE" onChanged={changed} refreshVersion={0}/>);
   await target();select('loss');fireEvent.change(screen.getByLabelText('本次處理差額'),{target:{value:'100'}});fireEvent.change(screen.getByLabelText('更正原因／處理依據（選填）'),{target:{value:'保留人員尚未送出的說明'}});confirm();
   const newer=view();newer.version=5;newer.items[0]={...newer.items[0],actual_ntd:9950,remaining_ntd:50};
   vi.mocked(differenceResolutionClient.client).mockResolvedValue(newer);
   rendered.rerender(<AccountingDifferencePanel caseNo="CASE" onChanged={changed} refreshVersion={1}/>);
   await screen.findByText('NT$ 9,950');
   expect(screen.getByLabelText('本次處理差額')).toHaveValue(100);
   expect(screen.getByLabelText('更正原因／處理依據（選填）')).toHaveValue('保留人員尚未送出的說明');
   expect(screen.getByRole('checkbox',{name:'我已核對款項、金額及處理方式'})).not.toBeChecked();
   expect(differenceResolutionClient.apply).not.toHaveBeenCalled();
 });
 it('separates automatic amount corrections from daily dispositions and hides restore',async()=>{
   const automatic=view();automatic.items=[{...automatic.items[0],mode:'automatic',computed_ntd:10000}];
   vi.mocked(differenceResolutionClient.client).mockResolvedValue(automatic);
   render(<AccountingDifferencePanel caseNo="CASE" onChanged={vi.fn()}/>);
   await target();
   expect(screen.getByLabelText('處理方式')).not.toHaveTextContent('人工更正系統金額');
   const advanced=screen.getByText('人工覆寫總額');
   expect(advanced.closest('details')).not.toHaveAttribute('open');
   fireEvent.click(advanced);
   const advancedSelect=screen.getByLabelText('人工更正方式');
   expect(advancedSelect).toHaveValue('');
   expect(advancedSelect).toHaveTextContent('人工更正系統金額');
   expect(advancedSelect).not.toHaveTextContent('採用最新計算');
   expect(differenceResolutionClient.apply).not.toHaveBeenCalled();
 });
 it('shows retained manual value and latest computation, without selecting a disposition',async()=>{render(<AccountingDifferencePanel caseNo="CASE" onChanged={vi.fn()}/>);await target();expect(screen.getByLabelText('處理方式')).toHaveValue('');expect(screen.getByText(/人工 NT\$ 10,000；最新計算 NT\$ 10,100/)).toBeVisible();fireEvent.click(screen.getByText('人工覆寫總額'));fireEvent.change(screen.getByLabelText('人工更正方式'),{target:{value:'adopt_calculation'}});fireEvent.change(screen.getByLabelText('更正原因／處理依據（選填）'),{target:{value:'已核對新計算'}});confirm();fireEvent.click(screen.getByRole('button',{name:'採用最新計算，恢復自動更新'}));await waitFor(()=>expect(differenceResolutionClient.apply).toHaveBeenCalledOnce());expect(vi.mocked(differenceResolutionClient.apply).mock.calls[0]).toMatchObject(['CASE','client',{identity:'first',action:'adopt_calculation',amount_ntd:null,expected_version:4}]);});
 it('requires amount and confirmation before reducing customer service fee and allows an empty reason',async()=>{const changed=vi.fn();render(<AccountingDifferencePanel caseNo="CASE" onChanged={changed}/>);await target();select('reduce_service_fee');expect(screen.getByText(/只減少客戶應收/)).toHaveTextContent('月嫂薪資不變');const button=screen.getByRole('button',{name:'同意減收服務費'});expect(button).toBeDisabled();fireEvent.change(screen.getByLabelText('本次處理差額'),{target:{value:'100'}});expect(button).toBeDisabled();confirm();expect(button).toBeEnabled();fireEvent.click(button);await waitFor(()=>expect(changed).toHaveBeenCalledOnce());expect(vi.mocked(differenceResolutionClient.apply).mock.calls[0][2]).toMatchObject({action:'reduce_service_fee',amount_ntd:100,reason:''});});
 it('preserves the exact original command after an unknown result',async()=>{vi.mocked(differenceResolutionClient.apply).mockRejectedValueOnce(new Error('timeout'));const changed=vi.fn();const rendered=render(<AccountingDifferencePanel caseNo="CASE" onChanged={changed} refreshVersion={0}/>);await target();select('loss');fireEvent.change(screen.getByLabelText('本次處理差額'),{target:{value:'100'}});fireEvent.change(screen.getByLabelText('更正原因／處理依據（選填）'),{target:{value:'確認收不回'}});confirm();fireEvent.click(screen.getByRole('button',{name:'確認收不回，記錄損失'}));const retry=await screen.findByRole('button',{name:'查回原次處理結果'});expect(screen.getByLabelText('處理方式')).toBeDisabled();rendered.rerender(<AccountingDifferencePanel caseNo="CASE" onChanged={changed} refreshVersion={1}/>);fireEvent.click(retry);await waitFor(()=>expect(differenceResolutionClient.apply).toHaveBeenCalledTimes(2));expect(vi.mocked(differenceResolutionClient.apply).mock.calls[0]).toEqual(vi.mocked(differenceResolutionClient.apply).mock.calls[1]);});
 it('closes only the selected customer refund and asks for no extra consent or waived amount record',async()=>{const refund=view();refund.items=[{...refund.items[0],kind:'refund',direction:'payable_to_client',label:'客戶退款',options:['close_refund']}];vi.mocked(differenceResolutionClient.client).mockResolvedValue(refund);render(<AccountingDifferencePanel caseNo="CASE" onChanged={vi.fn()}/>);await target();select('close_refund');expect(screen.queryByLabelText('本次處理差額')).toBeNull();expect(screen.queryByLabelText('更正原因／處理依據（選填）')).toBeNull();confirm();fireEvent.click(screen.getByRole('button',{name:'確認不用再補付／退款'}));await waitFor(()=>expect(differenceResolutionClient.apply).toHaveBeenCalledOnce());expect(vi.mocked(differenceResolutionClient.apply).mock.calls[0][2]).toMatchObject({identity:'first',action:'close_refund',amount_ntd:null,reason:''});});
});

describe('difference query errors',()=>{
 it('shows a typed conflict without leaking raw error text and can retry',async()=>{
   vi.mocked(differenceResolutionClient.client).mockRejectedValueOnce(financeQueryError(409,'accounting_difference_write_conflict','資料已由其他操作更新，請重新查詢。'));
   render(<AccountingDifferencePanel caseNo="CASE" onChanged={vi.fn()}/>);
   expect(await screen.findByRole('alert')).toHaveTextContent('資料已由其他操作更新，請重新查詢。');
   expect(screen.getByRole('alert')).toHaveTextContent('accounting_difference_write_conflict');
   expect(screen.queryByText('未公開的診斷資訊')).not.toBeInTheDocument();
   fireEvent.click(screen.getByRole('button',{name:'重新查詢差額'}));
   expect(await screen.findByText('NT$ 9,900')).toBeVisible();
   expect(screen.queryByRole('alert')).not.toBeInTheDocument();
 });
 it.each([new ApiNetworkError('private diagnostic'),new ApiHttpError(422,'HTTP_422','private diagnostic')])('keeps a safe fallback for unknown response %s',async error=>{
   vi.mocked(differenceResolutionClient.staff).mockRejectedValueOnce(error);
   render(<AccountingDifferencePanel caseNo="CASE" onChanged={vi.fn()}/>);
   expect(await screen.findByRole('alert')).toHaveTextContent('差額資料暫時無法取得，請重新查詢。');
   expect(screen.queryByText(/private diagnostic/)).not.toBeInTheDocument();
 });
 it('ignores an aborted older case read error',async()=>{
   let reject:(error:unknown)=>void=()=>{};
   vi.mocked(differenceResolutionClient.client).mockImplementationOnce(()=>new Promise((_,r)=>{reject=r;}));
   const rendered=render(<AccountingDifferencePanel caseNo="CASE" onChanged={vi.fn()}/>);
   await waitFor(()=>expect(differenceResolutionClient.client).toHaveBeenCalled());
   rendered.rerender(<AccountingDifferencePanel caseNo="CASE-B" onChanged={vi.fn()}/>);
   await screen.findByText('NT$ 9,900');
   await act(async()=>reject(financeQueryError(409,'old_case_error','舊案件錯誤')));
   expect(screen.queryByRole('alert')).not.toBeInTheDocument();
 });
});

describe('automatic amount drift',()=>{
 it.each([true,false])('客戶自動金額漂移顯示兩值但只允許後端提供的恢復動作：%s', async allowsAdopt=>{
   const automatic=view();
   automatic.items=[{...automatic.items[0],mode:'automatic',effective_ntd:28800,computed_ntd:24000,
      options:allowsAdopt?['manual_amount','adopt_calculation']:['manual_amount']}];
   vi.mocked(differenceResolutionClient.client).mockResolvedValue(automatic);
   render(<AccountingDifferencePanel caseNo="CASE" onChanged={vi.fn()}/>);
   await target();
   expect(screen.getByText(/目前有效.*28,800.*最新計算.*24,000/)).toBeVisible();
   fireEvent.click(screen.getByText('人工覆寫總額'));
   const select=screen.getByLabelText('人工更正方式');
   if(!allowsAdopt){
      expect(select).not.toHaveTextContent('採用最新計算');
      expect(differenceResolutionClient.apply).not.toHaveBeenCalled();return;
   }
   fireEvent.change(select,{target:{value:'adopt_calculation'}});confirm();
   fireEvent.click(screen.getByRole('button',{name:'採用最新計算，恢復自動更新'}));
   await waitFor(()=>expect(differenceResolutionClient.apply).toHaveBeenCalledOnce());
   expect(vi.mocked(differenceResolutionClient.apply).mock.calls[0]).toMatchObject(['CASE','client',{identity:'first',action:'adopt_calculation',amount_ntd:null,expected_version:4}]);
 });
 it.each([true,false])('月嫂薪資保留已允許的金額更正動作，僅漂移顯示採用最新計算：%s',async drift=>{
   vi.mocked(differenceResolutionClient.payroll).mockResolvedValue({case_no:'CASE',version:9,items:[{
    identity:'payroll:synthetic',party:'測試月嫂',mode:'automatic',effective_ntd:28800,computed_ntd:drift?24000:28800,actual_ntd:28800,remaining_ntd:0
   }],events:[]});
   render(<AccountingDifferencePanel caseNo="CASE" initialOwner="payroll" onChanged={vi.fn()}/>);
   fireEvent.change(await screen.findByLabelText('選擇款項'),{target:{value:'payroll:synthetic'}});
   fireEvent.click(screen.getByText('人工覆寫總額'));
   const select=screen.getByLabelText('人工更正方式');
   if(!drift){expect(select).not.toHaveTextContent('採用最新計算');return;}
   fireEvent.change(select,{target:{value:'adopt_calculation'}});confirm();
   fireEvent.click(screen.getByRole('button',{name:'採用最新計算，恢復自動更新'}));
   await waitFor(()=>expect(differenceResolutionClient.apply).toHaveBeenCalledOnce());
   expect(vi.mocked(differenceResolutionClient.apply).mock.calls[0]).toMatchObject(['CASE','payroll',{identity:'payroll:synthetic',action:'adopt_calculation',amount_ntd:null,expected_version:9}]);
 });
});
