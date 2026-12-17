/**
 * File: line_message_flow_adapter.ts
 * Description: LINE 流程圖分類與狀態解析，引用正式目錄及規則，不保存文案或業務 gate。
 */
import type { PreviewDescriptor } from '../../api/line_notification_rules/line_message_preview_client';
import type { LineNotificationRuleModel } from './line_configuration_query_adapter';

export const FLOW_MANAGED_NOTIFICATION_EVENTS = new Set([
  'runtime.alert.review_required',
  'complaint.ingress.hold_high_ticket',
]);

export function notificationMessageHref(message?: string | null, category?: 'accounting'): string {
  const query = new URLSearchParams({ tab: 'push_queue' });
  if (message) query.set('message', message);
  if (category) query.set('category', category);
  return `#line-notifications?${query}`;
}

export type MessageFlowStatus = 'enabled' | 'disabled' | 'flow' | 'unavailable';
export function messageFlowStatus(descriptor: Pick<PreviewDescriptor, 'id' | 'builtin'>, rule?: LineNotificationRuleModel): MessageFlowStatus {
  if (rule) return FLOW_MANAGED_NOTIFICATION_EVENTS.has(rule.eventCode) ? 'flow' : rule.enabled ? 'enabled' : 'disabled';
  return descriptor.builtin ? 'flow' : 'unavailable';
}
export const MESSAGE_FLOW_STATUS_LABELS: Record<MessageFlowStatus, string> = {
  enabled: '已啟用', disabled: '已停用', flow: '由流程控制', unavailable: '狀態無法確認',
};

type MessageDeliveryMode = 'automatic' | 'manual' | 'reply' | 'liff';
export const MESSAGE_DELIVERY_LABELS: Record<MessageDeliveryMode, string> = {
  automatic: '自動推播',
  manual: '人工發送',
  reply: '只在聊天室回覆',
  liff: 'LIFF 送出至聊天室（0 Push 額度）',
};

export const LIFF_CHAT_MESSAGE_IDS = new Set([
  'liff-registration-submitted-citizen',
  'liff-registration-submitted-non-citizen',
  'liff-binding-completed-customer',
  'liff-binding-completed-staff',
  'liff-staff-application-submitted',
  'liff-binding-completed-admin',
]);

export const ORDER_GROUP_BIND_REPLY_TEMPLATES = [
  { id: 'group-bound', label: '單行綁定成功' },
  { id: 'group-guided-bound', label: '三步綁定成功' },
  { id: 'group-format-empty', label: '缺少案件編號與邀請網址' },
  { id: 'group-format-case', label: '缺少案件編號' },
  { id: 'group-format-url', label: '缺少邀請網址' },
  { id: 'group-format-spacing', label: '缺少分隔空白' },
  { id: 'group-format-case-url-spacing', label: '案件編號與網址之間缺少空白' },
  { id: 'group-format-split', label: '參數過多或網址被拆開' },
  { id: 'group-format-invalid-case', label: '案件編號格式錯誤' },
  { id: 'group-format-invalid-url', label: '邀請網址格式錯誤' },
  { id: 'group-format-guided-case', label: '三步綁定的案件編號格式錯誤' },
  { id: 'group-format-guided-url', label: '三步綁定的邀請網址格式錯誤' },
] as const;

export const ORDER_GROUP_INVITE_REPLY_TEMPLATES = [
  { id: 'group-invitations-queued', label: '邀請已排入發送' },
  { id: 'group-format-invite', label: '發送邀請指令格式錯誤' },
] as const;

interface FlowNodeDefinition {
  id: string;
  title: string;
  ids?: readonly string[];
  templates?: readonly string[];
  relatedIds?: readonly string[];
  relatedTemplates?: readonly string[];
  internal?: boolean;
  previewOnly?: boolean;
  alternatives?: boolean;
  delivery?: readonly MessageDeliveryMode[];
  summary?: string;
}
interface FlowStageDefinition { title: string; nodes: readonly FlowNodeDefinition[] }
export type FlowJourneyId = 'matching' | 'identity' | 'support' | 'cancellation';
interface FlowJourneyDefinition { id: FlowJourneyId; name: string; summary?: string; stages: readonly FlowStageDefinition[] }

export const LINE_MESSAGE_FLOWS: readonly FlowJourneyDefinition[] = [
  { id: 'matching', name: '媒合到服務', summary: '簽約與訂金付款可先後交錯；訂金正式核銷後即可建立案件群組，不必等簽約完成。正式日期與排班仍由既有前置條件檢查。', stages: [
    { title: '初步候選聯絡', nodes: [
      { id: 'candidate-info', title: '寄送案件資訊', delivery: ['manual'], ids: ['card-candidate-information-package'], relatedIds: ['card-candidate-information-1', 'card-candidate-information-2', 'card-candidate-information-3'] },
      { id: 'candidate-response', title: '月嫂意願受理', delivery: ['reply'], ids: ['candidate-willing-received'], previewOnly: true },
    ] },
    { title: '正式媒合與客戶確認', nodes: [
      { id: 'recommendation', title: '寄送完整推薦確認包', delivery: ['manual'], ids: ['card-customer-confirmation'] },
      { id: 'matching-willingness', title: '正式媒合－月嫂意願受理', delivery: ['reply'], ids: ['matching-willing-received'] },
      { id: 'customer-response', title: '接受配對及其他回覆', delivery: ['reply'], ids: ['matching-customer-accepted', 'matching-customer-response'] },
    ] },
    { title: '簽約', nodes: [
      { id: 'external-signing', title: '契約送交與簽回', summary: '工會人員在瀏覽器預覽、列印或另存契約 PDF，送交第三方平台簽署並在工作台記錄送交。收回並確認客戶與所有現行月嫂的簽署文件後，才記錄簽約完成。' },
      { id: 'signing-reminders', title: '簽署提醒', summary: '工會人員在 LINE 官方帳號聊天後台手動選用範本，發給需要提醒的客戶或月嫂。' },
    ] },
    { title: '收款與建群', nodes: [
      { id: 'deposit-reminder', title: '訂金繳費提醒', delivery: ['automatic'], ids: ['deposit-reminder'], summary: '雙方簽約完成且資料齊備後，依排程自動私訊客戶。' },
      { id: 'deposit-settled', title: '訂金確認入帳', summary: '確認入帳後，由工會人員在 LINE 官方帳號聊天後台使用預設訊息手動發送，並於系統內標記已通知以消除待辦。' },
      { id: 'deposit-overdue', title: '訂金逾期－私訊補寄與人工提醒', delivery: ['automatic'], ids: ['payment-overdue-deposit'], summary: '逾期且距原提醒滿 24 小時、客戶未回覆時自動補寄一次；任何私訊或按鈕回覆後停止自動補寄，未核銷款項保留待辦，如需再提醒由工會人員在 LINE 官方帳號聊天後台自行處理。' },
      { id: 'payment-reported', title: '已匯款回報受理', delivery: ['reply'], ids: ['payment-reminder-ack'], summary: '客戶從繳費提醒回報已匯款後，系統在原聊天室回覆受理。實際入帳仍需工會核對。' },
      { id: 'group-bind-replies', title: '案件群組綁定回覆', delivery: ['reply'], ids: ORDER_GROUP_BIND_REPLY_TEMPLATES.map(({ id }) => id) },
      { id: 'group-invitation-replies', title: '案件群組邀請指令回覆', delivery: ['reply'], ids: ORDER_GROUP_INVITE_REPLY_TEMPLATES.map(({ id }) => id) },
      { id: 'group-invitation', title: '寄送案件群組邀請', delivery: ['manual'], ids: ['group-invitation-customer', 'group-invitation-staff'], summary: '訂金正式核銷後，人員在案件群組設定綁定與邀請網址，再輸入「發送邀請」；不以簽約完成作為建群門檻。' },
    ] },
    { title: '開始服務', nodes: [
      { id: 'group-helper-menu', title: '群組小幫手選單', delivery: ['reply'], ids: ['helper-menu-card', 'helper-menu-completed'], alternatives: true, summary: '在案件群組輸入「工會」或「小幫手」，系統以 Reply 回覆選單。正式完工後，本案客戶與服務月嫂重新叫出選單即可看到「滿意度調查問卷」。' },
      { id: 'confirm-start-date', title: '確認開工日', delivery: ['reply'], ids: ['helper-confirm-start-card', 'helper-confirm-start-completed'], summary: '月嫂或客戶提議開工日，由對方確認後保存正式排班與一期款期限。遇到檔期衝突時，群組回覆原因，由工會人員從原案件調整排班。正式開工後選單隱藏此項。' },
      { id: 'opening-day-greeting', title: '開工當天群組問候', delivery: ['automatic'], ids: ['payment-first-greeting', 'payment-first-reminder'], alternatives: true, summary: '開工當天向案件群組發送一則純文字問候。第一期款尚未結清時，在同一則文字附上繳款提醒。' },
      { id: 'service-schedule', title: '服務排程', delivery: ['reply'], ids: ['helper-schedule-unconfirmed', 'service-start-result'], summary: '以 7 欄排班日曆卡片呈現多月嫂區段與固定排休日。未開工時提示預期排程或先確認開工日，開工後供雙方查看已服務天數、剩餘天數與排休日。' },
      { id: 'mutual-postponement', title: '雙方合意延期', delivery: ['reply'], ids: ['helper-postponement-card', 'helper-postponement-completed'], summary: '本案月嫂在 LIFF 選擇原服務日及補班日。客戶同意時重查檔期，無衝突才更新排班。遇到衝突時保留原班表，群組回覆原因，可重新協調日期或聯繫工會。' },
      { id: 'staff-assistance', title: '案件群組留言', internal: true, summary: '需要工會協助時，由月嫂或客戶在原案件群組留言。' },
      { id: 'group-guidelines', title: '客戶常見疑問', internal: true, summary: '共用「LINE 常見問答」題庫與分類版面；月嫂在案件群組小幫手點選「客戶常見疑問」，即以 Reply 回覆已發布的分類選單與標準回答（0 Push 額度）。' },
    ] },
    { title: '持續服務與異動', nodes: [
      { id: 'first-overdue', title: '第一期款逾期－私訊補寄與人工提醒', delivery: ['automatic'], ids: ['payment-overdue-first'], summary: '逾期且距原提醒滿 24 小時、客戶未回覆時自動私訊補寄一次；後續如需再提醒，由工會人員在 LINE 官方帳號聊天後台自行處理。' },
      { id: 'first-payment-settled', title: '第一期款確認入帳', summary: '工會在 LINE 官方帳號私聊手動發送入帳通知，並在系統標記已通知。' },
      { id: 'second-payment', title: '第二期款到期提醒', delivery: ['automatic'], ids: ['payment-second-reminder'], summary: '到期當天仍有餘額時，依排程自動私訊客戶；不需第二期或已結清不催繳。' },
      { id: 'second-payment-settled', title: '第二期款入帳收據', summary: '確認入帳後，由工會人員在 LINE 官方帳號聊天後台使用預設訊息手動發送，並於系統內標記已通知以消除待辦。' },
      { id: 'second-overdue', title: '第二期款逾期－私訊補寄與人工提醒', delivery: ['automatic'], ids: ['payment-overdue-second'], summary: '逾期且距原提醒滿 24 小時、客戶未回覆時自動補寄一次；回覆後停止自動補寄，未核銷款項保留待辦，如需再提醒由工會人員在 LINE 官方帳號聊天後台自行處理。' },
    ] },
    { title: '完工與結案', nodes: [
      { id: 'service-completion', title: '滿意度調查問卷', delivery: ['reply'], ids: ['helper-satisfaction-survey'], summary: '正式完工後，本案客戶與服務月嫂可從群組小幫手點選問卷。系統在原群組回覆目前範本文字。文案與問卷網址可在「通知與發送」編輯。' },
      { id: 'settlement', title: '帳務結算與結案', internal: true, summary: '一般退款、補助核銷與月嫂付款由帳務流程處理。' },
    ] },
  ] },
  { id: 'identity', name: '登記與身分', stages: [
    { title: '登記需求', nodes: [
      { id: 'liff-registration-submitted', title: '需求申請送出（LIFF 聊天室訊息）', delivery: ['liff'], ids: ['liff-registration-submitted-citizen', 'liff-registration-submitted-non-citizen'], summary: '客戶於 LIFF 首次送出申請時，由前端呼叫 liff.sendMessages() 送出純文字訊息至 1:1 聊天室（0 Push 額度），確保對話出現在官方帳號聊天清單。' },
      { id: 'registration-approved', title: '需求申請核准通知', delivery: ['automatic'], ids: ['registration-approved-citizen', 'registration-approved-non-citizen'], summary: '工會核准後私訊申請人。非市民核准通知包含正式案件編號，可於後台自訂核准文案。' },
    ] },
    { title: '身分確認', nodes: [
      { id: 'identity-links', title: '工會帳號綁定入口', delivery: ['reply'], ids: ['identity-admin-link'] },
      { id: 'liff-binding-completed', title: '各身分綁定與申請完成（LIFF 聊天室訊息）', delivery: ['liff'], ids: ['liff-binding-completed-customer', 'liff-binding-completed-staff', 'liff-staff-application-submitted', 'liff-binding-completed-admin'], summary: '客戶、月嫂或工會人員於 LIFF 首次完成綁定或送出加入申請時，由前端呼叫 liff.sendMessages() 送出純文字訊息至 1:1 聊天室（0 Push 額度）。' },
      { id: 'identity-pending', title: '身分申請受理', ids: ['identity-pending'], relatedTemplates: ['client_rebind_rejected', 'staff_verification_rejected'] },
    ] },
  ] },
  { id: 'support', name: '自助服務與留言', summary: '服務導覽和常見問答可直接開啟。一般詢問、客訴及客戶資料或訂單變更由工會人員在 LINE 官方帳號處理。', stages: [
    { title: '開啟服務', nodes: [
      { id: 'service-menu', title: '查看服務導覽', delivery: ['reply'], ids: ['service-menu'] },
      { id: 'service-explanations', title: '服務流程與收費說明', internal: true, summary: '統一在 AI 客服 LIFF 查看常見問答或提問；說明內容由 AI 客服工作室維護，不另設固定回覆。' },
      { id: 'service-progress', title: '查詢服務進度', delivery: ['reply'], ids: ['service-progress', 'service-progress-unbound'], summary: '查看已綁定案件的進度回覆，以及尚未綁定時的入口提示。' },
    ] },
    { title: '工會處理', nodes: [
      { id: 'official-account-chat', title: '官方帳號留言', internal: true, relatedIds: ['customer-service-ticket-reply'], summary: '工會人員回覆詢問與客訴，並確認客戶資料或訂單變更後於後台維護。' },
      { id: 'admin-status', title: '查看系統狀態', internal: true, summary: '工會人員在手機待辦工作台查看系統狀態。' },
    ] },
  ] },
  { id: 'cancellation', name: '取消與結算', stages: [
    { title: '確認取消結算', nodes: [
      { id: 'cancellation-settlement', title: '通知取消結算明細', ids: ['cancellation-notice-settlement'], summary: '案件正式取消後，由工會人員在 LINE 官方帳號聊天後台參考此範本自行發送；系統不建立 Push。' },
    ] },
    { title: '退款或補收完成', nodes: [
      { id: 'cancellation-refund', title: '通知退款完成', ids: ['cancellation-notice-refund'], summary: '退款全額核銷後，由工會人員在 LINE 官方帳號聊天後台參考此範本自行發送；系統不建立 Push。' },
      { id: 'cancellation-collection', title: '通知補收入帳', ids: ['cancellation-notice-collection'], summary: '補收全額核銷後，由工會人員在 LINE 官方帳號聊天後台參考此範本自行發送；系統不建立 Push。' },
    ] },
  ] },
];

export const FLOW_PREVIEW_ONLY_IDS = new Set([
  'helper-menu-completed',
  ...LINE_MESSAGE_FLOWS.flatMap(journey =>
    journey.stages.flatMap(stage => stage.nodes.flatMap(node => node.previewOnly ? node.ids ?? [] : []))
  ),
]);

export interface FlowMessage { descriptor: PreviewDescriptor; rule?: LineNotificationRuleModel; status: MessageFlowStatus }
type FlowMessageIdentity = Pick<PreviewDescriptor, 'id' | 'template_id'>;

function nodeIncludesMessage(node: FlowNodeDefinition, message: FlowMessageIdentity): boolean {
  return Boolean(node.ids?.includes(message.id) || (message.template_id !== null && node.templates?.includes(message.template_id)));
}

export function messageStageOrder(stage: FlowStageDefinition, message: FlowMessageIdentity): number {
  return stage.nodes.findIndex(node => nodeIncludesMessage(node, message) || node.relatedIds?.includes(message.id)
    || (message.template_id !== null && node.relatedTemplates?.includes(message.template_id)));
}

export function resolveFlowMessages(node: FlowNodeDefinition, descriptors: readonly PreviewDescriptor[], rules: readonly LineNotificationRuleModel[]): FlowMessage[] {
  return descriptors.filter(item => nodeIncludesMessage(node, item))
    .map(descriptor => {
      const rule = rules.find(value => value.id === descriptor.id);
      return { descriptor, rule, status: messageFlowStatus(descriptor, rule) };
    });
}
