/**
 * File: liff_target_catalog.ts
 * Description: 統一集中 LIFF 表單資產定義，並自動衍生 Rich Menu 的 LIFF 入口清單。
 */

export type LiffAssetType = 'liff';
export type LiffAudienceRole = 'visitor' | 'customer' | 'staff' | 'union_staff';

export interface LiffAssetItem {
  id: string;
  displayTitle: string;
  purpose: string;
  group: string;
  type: LiffAssetType;
  title: string;
  subtitle: string;
  badge: string;
  endpointUrl: string;
  launchPath?: string;
  previewPath?: string;
  launchNote?: string;
  authLevel: string;
  description: string;
  apiMapping: string;
  audienceRoles: LiffAudienceRole[];
}

export const ASSET_ITEMS: LiffAssetItem[] = [
  {
    id: 'gateway',
    displayTitle: "服務申請入口",
    purpose: "選擇身分及登記狀態，前往適合的服務。",
    group: "身分與服務入口",
    type: 'liff',
    title: '1. gateway.html',
    subtitle: '服務確認與身分先行導流',
    badge: '伺服器已驗證',
    endpointUrl: '/line-gateway',
    launchPath: '/line-gateway',
    authLevel: '後端驗證 LINE 登入憑證；網址列 userId 僅供導航，不具授權效果',
    description: '先選擇新竹市民或非新竹市民，再依市府登記或工會建案狀態前往申請或綁定。',
    apiMapping: '身分開啟、候選綁定檢查與確認流程示意',
    audienceRoles: ['visitor'],
  },
  {
    id: 'register',
    displayTitle: "需求調查",
    purpose: "填寫基本資料與到宅照護需求。",
    group: "身分與服務入口",
    type: 'liff',
    title: '2. register.html',
    subtitle: '產婦需求調查表單',
    badge: '檢查後送出',
    endpointUrl: '/line-registration',
    launchPath: '/line-registration',
    authLevel: '後端驗證 LINE 登入憑證；不接受網址列身分',
    description: '登記資料先顯示隱去個資的摘要，明確確認後才送出；完整建立服務需求調查。',
    apiMapping: '登記資料檢查、確認送出與結果回讀',
    audienceRoles: ['visitor'],
  },
  {
    id: 'bind',
    displayTitle: "連結客戶資料",
    purpose: "將 LINE 帳號連結既有客戶資料。",
    group: "身分與服務入口",
    type: 'liff',
    title: '3. bind.html',
    subtitle: '既有客戶綁定入口（正式身分分流）',
    badge: '檢查後送出',
    endpointUrl: '/line-bind',
    launchPath: '/line-bind',
    authLevel: '後端驗證 LINE 登入憑證；候選匹配後仍需明確確認',
    description: '正式入口先顯示登記選擇；選擇已登記後才進入候選資料檢查與明確確認，不以姓名、電話或網址列 userId 授權。',
    apiMapping: '候選綁定、資料檢查與確認送出流程示意',
    audienceRoles: ['visitor'],
  },
  {
    id: 'non_citizen_registration', displayTitle: '非市民服務申請', purpose: '填寫非市民服務需求，送工會核准建案。',
    group: '身分與服務入口', type: 'liff', title: '非市民服務申請', subtitle: '自費服務申請', badge: '待工會核准',
    endpointUrl: '/line-non-citizen-registration', launchPath: '/line-non-citizen-registration',
    authLevel: '後端驗證 LINE 登入憑證', description: '合併服務需求及報名問卷，工會核准後才建立正式案件。',
    apiMapping: '既有 registration Preview／Apply 及工會核准', audienceRoles: ['visitor', 'customer'],
  },
  {
    id: 'deposit_payment',
    displayTitle: '訂金繳費',
    purpose: '查看訂金虛擬帳號與入帳狀態。',
    group: '身分與服務入口', type: 'liff', title: 'deposit_payment.html',
    subtitle: '訂金虛擬帳號與繳費狀態', badge: '限定案件',
    endpointUrl: '/line-deposit-payment',
    launchNote: '請從 LINE 繳費提醒開啟，提醒會帶入案件編號（case_no）。不帶案件編號只會顯示引導，不會載入繳費資料。',
    authLevel: '後端驗證 LINE 登入憑證與案件歸屬',
    description: '未入帳時顯示虛擬帳號及繳費期限；工會確認入帳後顯示入帳日期。回報匯款請使用 LINE 提醒卡片的「已經匯款」。',
    apiMapping: '訂金繳費資料唯讀查詢', audienceRoles: ['customer'],
  },
  {
    id: 'staff_web_profile',
    displayTitle: '月嫂個人網頁',
    purpose: '從推薦通知查看月嫂簡介與履歷照片。',
    group: '身分與服務入口', type: 'liff', title: 'staff_web_profile.html',
    subtitle: '推薦月嫂簡介與照片', badge: '限定推薦通知',
    endpointUrl: '/line-staff-web-profile',
    launchNote: '請從 LINE 推薦訊息開啟，訊息會帶入授權參數；此處僅提供流程示意。',
    authLevel: '後端驗證 LINE 登入憑證與推薦授權',
    description: '只顯示該則推薦授權可見的月嫂簡介與照片。',
    apiMapping: '推薦月嫂資料與照片唯讀查詢', audienceRoles: ['customer'],
  },
  {
    id: 'staff_gateway',
    displayTitle: '月嫂服務入口',
    purpose: '選擇連結既有月嫂身分或提交新月嫂申請。',
    group: '月嫂服務', type: 'liff', title: 'staff_gateway.html',
    subtitle: '已有工會資料或首次加入', badge: '月嫂身分分流',
    endpointUrl: '/line-staff-gateway',
    launchPath: '/line-staff-gateway',
    authLevel: '後端驗證 LINE 登入憑證；綁定仍需核對既有月嫂資料',
    description: '已登記月嫂前往身分核對綁定；首次加入前往新月嫂申請。',
    apiMapping: '月嫂綁定與新月嫂申請分流', audienceRoles: ['visitor', 'staff'],
  },
  {
    id: 'staff_application',
    displayTitle: '新月嫂申請',
    purpose: '填寫首次加入工會的月嫂申請表。',
    group: '月嫂服務', type: 'liff', title: 'staff_application.html',
    subtitle: '基本身分、收款與接案資料', badge: '待工會審核',
    endpointUrl: '/line-staff-application',
    launchPath: '/line-staff-application',
    authLevel: '後端驗證 LINE 登入憑證；提交後待工會審核',
    description: '填寫個人資料、收款帳戶與接案偏好，確認後送交工會審核。',
    apiMapping: '新月嫂申請與工會審核', audienceRoles: ['visitor'],
  },
  {
    id: 'staff_order_search',
    displayTitle: "我的案件",
    purpose: "查詢已指派的案件與服務摘要。",
    group: "月嫂服務",
    type: 'liff',
    title: '8. staff_order_search.html',
    subtitle: '月嫂安全查單',
    badge: '正式指派資料',
    endpointUrl: '/line-staff-orders',
    launchPath: '/line-staff-orders',
    authLevel: '後端驗證 LINE 登入憑證與正式月嫂綁定',
    description: '只呈現正式月嫂自助服務回傳的案件欄位、狀態與鎖定原因；本設計頁不載入或合成案件資料。',
    apiMapping: '月嫂安全查單與案件狀態流程示意',
    audienceRoles: ['staff'],
  },
  {
    id: 'staff_schedule',
    displayTitle: "我的排班",
    purpose: "查看個人排班月曆，登記不接案日期區間。",
    group: "月嫂服務",
    type: 'liff',
    title: '9. staff_schedule.html',
    subtitle: '月嫂排班月曆與不接案登記',
    badge: '排班月曆',
    endpointUrl: '/line-staff-schedule',
    launchPath: '/line-staff-schedule',
    authLevel: '後端驗證 LINE 登入憑證與正式月嫂綁定',
    description: '呈現個人排班月曆與不可服務期間登記；雙方合意延期補班由案件服務群組小幫手選單開啟。',
    apiMapping: '排班月曆查詢與不接案日期登記',
    audienceRoles: ['staff'],
  },
  {
    id: 'staff_profile_update',
    displayTitle: '更新個人資料',
    purpose: '提出聯絡資料、收款帳戶及接案偏好異動。',
    group: '月嫂服務',
    type: 'liff',
    title: 'staff_profile_update.html',
    subtitle: '月嫂本人資料異動申請',
    badge: '工會審核',
    endpointUrl: '/line-staff-profile-update',
    launchPath: '/line-staff-profile-update',
    authLevel: '後端驗證 LINE 登入憑證與現役月嫂綁定',
    description: '送出整張申請，工會核准後一次更新所有異動。',
    apiMapping: '月嫂資料異動送件與工會核准',
    audienceRoles: ['staff'],
  },
  {
    id: 'staff_payout',
    displayTitle: "薪資與付款紀錄",
    purpose: "依月份查看逐案薪資與付款明細。",
    group: "月嫂服務",
    type: 'liff',
    title: '11. staff_payout.html',
    subtitle: '本人逐案薪資請款與付款紀錄',
    badge: '正式綁定唯讀',
    endpointUrl: '/line-staff-payout',
    launchPath: '/line-staff-payout',
    authLevel: '後端驗證 LINE 登入憑證與正式月嫂綁定；只能依本人 staff_id 查詢',
    description: '依目標付款月份顯示逐案應付金額、已付金額、狀態、目標付款日、實際付款日與交易紀錄。',
    apiMapping: '本人 staff_id ＋目標付款月份的 bounded typed query 流程示意',
    audienceRoles: ['staff'],
  },
  {
    id: 'identity',
    displayTitle: "身分認證",
    purpose: "登入 LINE，進入自己的服務。",
    group: "身分與服務入口",
    type: 'liff',
    title: '13. identity.html',
    subtitle: '通用身分認證與服務入口',
    badge: '伺服器已驗證',
    endpointUrl: '/line-identity',
    launchPath: '/line-identity',
    authLevel: '後端驗證 LINE 登入憑證；網址列 userId 僅供導航，不具授權效果',
    description: '依已驗證的 LINE 使用者開啟客戶、月嫂或管理員流程；驗證失敗時不顯示資料，並要求重新登入。',
    apiMapping: '身分開啟、綁定檢查與確認流程示意',
    audienceRoles: ['visitor', 'customer', 'staff', 'union_staff'],
  },
  {
    id: 'mobile_admin_staff_review',
    displayTitle: "待辦工作台",
    purpose: "查看身分審核與案件待辦。",
    group: "工會工作",
    type: 'liff',
    title: '14. mobile_admin.html · 待辦工作台',
    subtitle: '待辦工作台',
    badge: '月嫂身分待審',
    endpointUrl: '/line-mobile-admin?target=staff_review',
    launchPath: '/line-mobile-admin?target=staff_review',
    previewPath: '/line-mobile-admin?target=staff_review&studio_preview=1',
    authLevel: '後端驗證 LINE 登入憑證與正式管理員綁定',
    description: '呈現月嫂身分審核與案件待辦；工會查看目前待處理項目並決定是否發送提醒。',
    apiMapping: '月嫂身分審核 Query／Preview／Apply 與排班案號工具流程示意',
    audienceRoles: ['union_staff'],
  },
  {
    id: 'mobile_admin_order_tracking',
    displayTitle: "訂單進度",
    purpose: "依案件編號查詢目前進度。",
    group: "工會工作",
    type: 'liff',
    title: '16. mobile_admin.html · 狀態追蹤',
    subtitle: '狀態追蹤',
    badge: 'Orders 唯讀',
    endpointUrl: '/line-mobile-admin?target=order_tracking',
    launchPath: '/line-mobile-admin?target=order_tracking',
    previewPath: '/line-mobile-admin?target=order_tracking&studio_preview=1',
    authLevel: '後端驗證 LINE 登入憑證與正式管理員綁定；訂單進度為唯讀',
    description: '依案件編號查詢未完成訂單目前階段、最後更新與下一步；此入口不修改訂單。',
    apiMapping: 'Orders operational-stage projection bounded typed readback 流程示意',
    audienceRoles: ['union_staff'],
  },
  {
    id: 'mobile_admin_dashboard',
    displayTitle: "營運摘要",
    purpose: "查看本週的營運統計。",
    group: "工會工作",
    type: 'liff',
    title: '17. mobile_admin.html · 營運摘要',
    subtitle: '營運摘要',
    badge: '本週六項統計',
    endpointUrl: '/line-mobile-admin?target=dashboard',
    launchPath: '/line-mobile-admin?target=dashboard',
    previewPath: '/line-mobile-admin?target=dashboard&studio_preview=1',
    authLevel: '後端驗證 LINE 登入憑證與正式管理員綁定；只回傳本週彙總',
    description: '依 Asia／Taipei 業務週顯示本週六項營運統計、期間與產生時間。',
    apiMapping: 'operations-report.v3 本週 bounded summary query 流程示意',
    audienceRoles: ['union_staff'],
  },

];

export interface LiffTargetOption {
  value: string;
  label: string;
  audienceRoles: LiffAudienceRole[];
  audienceRestricted?: boolean;
}

/**
 * 依據既有 LIFF 資產 ID 映射為對應的 Rich Menu target 參數。
 */
// Only menu-approved targets: the visitor menu keeps its existing staff verification
// entry, and the deposit/profile pages require context from a notification.
const ASSET_TO_TARGET_MAP: Record<string, {
  value: string;
  overrideLabel?: string;
  allowedMenuAudiences?: LiffAudienceRole[];
}> = {
  gateway: { value: '?entry=gateway' },
  bind: { value: '?entry=registration' },
  staff_order_search: { value: '?target=staff_order_search' },
  staff_schedule: { value: '?target=staff_schedule' },
  staff_payout: { value: '?target=staff_payout' },
  staff_profile_update: { value: '?target=staff_profile_update' },
  identity: { value: '?target=staff_verification', overrideLabel: '月嫂身分綁定' },
  staff_gateway: {
    value: '?target=staff_entry',
    overrideLabel: '月嫂服務入口（新／舊月嫂分流）',
    allowedMenuAudiences: ['visitor'],
  },
  mobile_admin_staff_review: { value: '?target=staff_review' },
  mobile_admin_order_tracking: { value: '?target=order_tracking' },
  mobile_admin_dashboard: { value: '?target=dashboard' },
};

/**
 * 通用服務入口（不在獨立表單資產卡片內，但屬正式 LINE 入口）。
 */
const ADDITIONAL_TARGETS: LiffTargetOption[] = [
  { value: '?target=gateway', label: '服務申請入口（?target=gateway）', audienceRoles: ['visitor'] },
  { value: '?target=scheduling_review', label: '排班審核（?target=scheduling_review）', audienceRoles: ['union_staff'] },
];

/**
 * 動態從 ASSET_ITEMS 衍生所有標準的 LIFF targets。
 * 未來只要在 ASSET_ITEMS 更新表單名稱或新增項目，此處自動即時更新，不需手動維護寫死清單。
 */
export function buildLiffTargetsFromAssets(): LiffTargetOption[] {
  const targets: LiffTargetOption[] = [];
  const seenValues = new Set<string>();

  for (const item of ASSET_ITEMS) {
    const mapping = ASSET_TO_TARGET_MAP[item.id];
    if (!mapping) continue;

    const title = mapping.overrideLabel ?? item.displayTitle;
    const value = mapping.value;
    if (seenValues.has(value)) continue;
    seenValues.add(value);

    targets.push({
      value,
      label: `${title}（${value}）`,
      audienceRoles: mapping.allowedMenuAudiences ?? item.audienceRoles,
      ...(mapping.allowedMenuAudiences ? { audienceRestricted: true } : {}),
    });
  }

  for (const extra of ADDITIONAL_TARGETS) {
    if (!seenValues.has(extra.value)) {
      seenValues.add(extra.value);
      targets.push(extra);
    }
  }

  return targets;
}

export const CANONICAL_LIFF_TARGETS: LiffTargetOption[] = buildLiffTargetsFromAssets();

/**
 * 依選單適用對象（visitor, customer, staff, union_staff）智慧過濾 LIFF 目標。
 * 若指定角色，將該角色適用的項目排在最前或專屬呈現。
 */
export function getLiffTargetsForRole(role?: string | null): LiffTargetOption[] {
  const all = buildLiffTargetsFromAssets();
  if (!role || role === 'all') return all;

  const matched = all.filter((item) => item.audienceRoles.includes(role as LiffAudienceRole));
  const others = all.filter((item) => !item.audienceRestricted && !item.audienceRoles.includes(role as LiffAudienceRole));

  return [...matched, ...others];
}
