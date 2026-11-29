import {readFileSync} from 'node:fs';
import {afterEach,beforeEach,expect,it,vi} from 'vitest';
import {render,screen,fireEvent,waitFor,cleanup,within} from '@testing-library/react';
import {NotificationTasksPage} from '../../../../../../pages/NotificationTasksPreviewPage';
import {notificationTasksClient as client, type NotificationItem} from '../../../../../../api/line_notifications/notification_tasks_client';
import {lineDeliveryQueryClient as delivery} from '../../../../../../api/line_delivery/line_delivery_query_client';
import type {LineDeliveryItem} from '../../../../../../api/line_delivery/line_delivery_query_schemas';
const item=(source:NotificationItem['source']):NotificationItem=>({id:'recommendation:7:reply_reminder',source,group:'support',title:'推薦確認待跟進',case_no:'115000001',
 reference_id:7,person:'合成人物',summary:'待處理',reason:'原 owner 待辦',time:'',tag:'待處理',recipient:null,message:null,
 unavailable_reason:null,expected_version:null,delivery_status:null,payment:null,log:null});
const task:LineDeliveryItem={task_id:1,id:1,task_type:'finance',source_type:'finance',status:'failed',updated_at:'2026-10-26T00:00:00Z',
 scheduled_at:'2026-10-26T00:00:00Z',created_at:'2026-10-26T00:00:00Z',completed_attempts:1,max_attempts:3,next_retry_at:null,sent_at:null,failed_at:'2026-10-26T00:00:00Z'};
beforeEach(()=>{
 window.matchMedia=vi.fn().mockReturnValue({matches:false}) as unknown as typeof matchMedia;
 vi.spyOn(client,'catalog').mockResolvedValue([]);vi.spyOn(client,'list').mockResolvedValue({items:[],total:0,next_cursor:null});
 vi.spyOn(delivery,'list').mockResolvedValue({items:[task],total:1,page:1,page_size:6,total_pages:1});
});
afterEach(()=>{cleanup();vi.restoreAllMocks();window.history.replaceState(null,'','/');});
it('正式頁完成後返回通知，重新查詢推薦來源',async()=>{
 vi.mocked(client.catalog).mockResolvedValue([{source:'recommendation',label:'推薦',group:'review'}]);
 vi.mocked(client.list).mockImplementation(async source=>({items:[item(source)],total:1,next_cursor:null}));
 const view=render(<NotificationTasksPage/>);await screen.findByRole('heading',{name:'推薦確認待跟進'});view.unmount();
 vi.mocked(client.list).mockResolvedValue({items:[],total:0,next_cursor:null});render(<NotificationTasksPage/>);
 await screen.findByRole('heading',{name:'目前沒有待辦事項'});
 expect(vi.mocked(client.list).mock.calls.filter(x=>x[0]==='recommendation')).toHaveLength(2);
 expect(client.list).toHaveBeenCalledTimes(2);
});
it('切換待辦分類不查詢歷史寄送紀錄',async()=>{
 vi.mocked(client.catalog).mockResolvedValue([{source:'payment_receipt',label:'入帳待確認',group:'reminder',category_id:'payments',category_label:'款項'}]);
 render(<NotificationTasksPage/>);
 const payments=await screen.findByRole('button',{name:/^款項/});
 fireEvent.click(payments);
 expect(payments).toHaveAttribute('aria-pressed','true');
 expect(screen.queryByRole('button',{name:/寄送紀錄/})).not.toBeInTheDocument();
 expect(delivery.list).not.toHaveBeenCalled();
});
it('寄送異常待辦可在原地核對或前往已確認的原作業',async()=>{
 vi.mocked(client.catalog).mockResolvedValue([{source:'delivery',label:'寄送異常',group:'support'}]);
 vi.mocked(client.list).mockResolvedValue({items:[{...item('delivery'),id:'delivery:1',reference_id:1,title:'LINE 寄送異常',delivery_status:'failed',work_area:'payments'}],total:1,next_cursor:null});
 vi.spyOn(delivery,'detail').mockResolvedValue({task,attempts:[],handling:{
  target_kind:'delivery_task',target_identity:'1',needs_attention:true,allowed_actions:[],blocked_reason:'寄送結果尚未確認',
 }});
 render(<NotificationTasksPage/>);await screen.findByRole('heading',{name:'LINE 寄送異常'});
 expect(screen.getByRole('link',{name:'前往原作業'})).toHaveAttribute('href','#finance?tab=client-receipts&case_no=115000001');
 fireEvent.click(screen.getByRole('button',{name:'核對與重送'}));
 expect(await screen.findByText('寄送結果尚未確認')).toBeVisible();
 expect(window.location.hash).not.toContain('tab=delivery');
 expect(screen.queryByRole('button',{name:'重送訊息'})).not.toBeInTheDocument();
 expect(delivery.list).not.toHaveBeenCalled();
});

it('手機空候選頁不顯示已無事項，跨多個空頁後只計算實際卡片',async()=>{
 const source=readFileSync('../line/static/mobile_admin.html','utf8');
 const start=source.indexOf('let notificationSequence = 0;');
 const end=source.indexOf('async function openNotificationItem(item,cursor)');
 const emptyStart=source.indexOf('function showEmpty(');
 const emptyEnd=source.indexOf('function updateReviewTotal(');
 const host=document.createElement('div');
 host.innerHTML='<div id="depositStatus"></div><div id="reviewTotal"></div><section id="reviewPane"><div class="workstream-list"></div></section><div id="notificationOperations"></div><div id="notificationSources"></div>';
 document.body.appendChild(host);
 const responses=[
  {items:[],total:null,next_cursor:'first-native-cursor'},
  {items:[],total:null,next_cursor:'second-native-cursor'},
  {items:[{...item('notification_failure'),id:'notification_failure:one',title:'有效通知'}],total:null,next_cursor:null},
 ];
 const post=vi.fn(async(path:string)=>path.endsWith('/notification-tasks')?
  [{source:'notification_failure',label:'通知異常',group:'support'}]:responses.shift());
 const load=new Function('document','postJson',"const target='staff_review';const showStatus=()=>{};"+
  source.slice(emptyStart,emptyEnd)+source.slice(start,end)+';return loadReviewWorkbench;')(document,post) as ()=>Promise<void>;
 try{
  await load();
  const section=host.querySelector('details')!;section.open=true;
  expect(within(host).queryByText('目前沒有此類待辦。')).not.toBeInTheDocument();
  expect(section.querySelector('small')).toHaveTextContent('已載入 0 件，尚有其他事項');
  fireEvent.click(within(host).getByRole('button',{name:'載入更多'}));
  await waitFor(()=>expect(post).toHaveBeenCalledTimes(3));
  await waitFor(()=>expect(within(host).getByRole('button',{name:'載入更多'})).toBeEnabled());
  fireEvent.click(within(host).getByRole('button',{name:'載入更多'}));
  await waitFor(()=>expect(host.querySelectorAll('[data-notification-id]')).toHaveLength(1));
  expect(section.querySelector('small')).toHaveTextContent('已載入 1 件');
  expect(within(host).queryByText('目前沒有此類待辦。')).not.toBeInTheDocument();
  expect(host.querySelector('#reviewTotal')).toHaveTextContent('1');
  expect(post.mock.calls.map(call=>call[0])).toEqual([
   '/api/v1/line/mobile-admin/notification-tasks',
   '/api/v1/line/mobile-admin/notification-tasks/notification_failure',
   '/api/v1/line/mobile-admin/notification-tasks/notification_failure',
   '/api/v1/line/mobile-admin/notification-tasks/notification_failure']);
 }finally{host.remove();}
});
