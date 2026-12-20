# Module: notification-rules-presentation

## Parent
- domain: `external-integration`
- subsystem: `line`

## Responsibility
「通知與發送」統一維護一般訊息及帳務提醒、開工純文字問候、取消結算範本。編輯工作台左側用直式流程圖依分類與業務順序導覽，未對應流程的範本收於「其他通知」。流程節點與帳務範本深連結均定位中央的原文案與右側公版預覽，沿用 revision、writer 與草稿。帳務保留排程入口。各期入帳確認以官方帳號人工發送呈現，系統不提供入帳範本；完工問卷公版沿群組 Reply 節點查閱，取消結算範本列在「取消與結算」流程。
統一 LINE-owned 通知與卡片內容維護，直接編輯各則文字並預覽。獨立規則面板依 Global §2.4 一次點擊送出、原因選填，內部沿用 zero-write Preview 與同一候選的 Save／Delete 及 closed 結果。加入好友歡迎訊息已退役（改由 LINE 官方帳號設定，舊歡迎詞管理端點不再掛載），通知工作台與公版目錄不再查詢或列出歡迎詞，並於目錄補入 `identity-customer-link`。卡片說明文字由新通知組裝時讀取目前訊息設定，案件欄位／回覆操作仍由原流程決定。一般畫面不得顯示typed error code、raw backend／provider detail；不得改寫revision、fingerprint、idempotency、已提交通知或工作快照。

「通知與發送」整合流程導覽、inline 編輯與即時手機預覽。右側手機直接顯示公版範例，以無業務 DB 能力的 typed sample port 重用原純組裝函式。預覽不建立投遞任務、操作憑證、異動稽核或 provider effect。既有 record API 保留原 readonly 契約。

訊息內文編輯框沿用 504px 高度，完整預覽與編輯外框沿單一頁面捲動，多張卡片使用前後切換。手機效果使用一般手機樣式。

依 2026-10-29 人工裁決，目前目錄全部訊息開放文案維護；卡片摘要、固定標題、說明與按鈕名稱採分欄編輯及同一 revision 儲存，多欄卡片使用單一大欄位切換。動態 owner 欄位及 action 不屬文案。客戶、月嫂及工會人員各有獨立綁定成功設定，直接完成與審核通過按實際身分選用；舊客戶／月嫂成功訊息 ID 分別解析到對應身分設定。只在建立新訊息時讀取設定，不改已提交的 payload；重複綁定沿原 key 查既有工作，避免重新以新文案入列。

2026-10-30 最新人工裁決取代單欄切換：所有可編輯卡片集中顯示標題、504px 自由說明與按鈕名稱，其他標籤／摘要收合；原本沒有說明節點的卡片也可新增段落，支援插入已知的顯示資料變數。正式客戶確認與初步候選月嫂承接各用原獨立 template ID 儲存，保留版本化 CAS 與草稿離頁保護；預覽預設顯示目前編輯的最後確認卡。動態資料及 action 保持原 owner，圖片唯讀。

2026-10-30 正式媒合目錄收斂：正式媒合的卡片僅列「正式媒合－客戶完整推薦確認包」，不再單列月嫂案件資訊卡（一）／（二）與月嫂資料及客戶確認卡；原三項編輯深連結導向完整推薦包。初步候選各項與不同身分／流程的文案仍獨立；既有唯讀單卡 preview、設定與發送操作未退役。

## Implementation

依 2026-10-30 人工裁決，初步候選與正式媒合推薦包的資訊一／二及每週安排改用系統資料表格圖片；預覽支援逐張選擇及放大。這些流程只維護最後確認卡的文字與按鈕名稱，每週安排唯讀。圖片資料與取用由 `table-image-delivery` module 擁有；此處只投影封閉 PNG 預覽節點，不回傳實際發送連結。
- primary: `ui_react/src/components/LineNotificationWorkbench.tsx`
  - `ui_react/src/components/LineCardCopyEditor.tsx` — 整張卡片標題／自由說明／按鈕集中編輯、插入顯示資料及同次儲存，不接收 provider actions。
  - `ui_react/src/components/LineMessageFlow.tsx`、`ui_react/src/components/LineMessageFlow.css` — 全頁流程呈現元件，由聚焦測試驗證流程節點說明。通知工作台使用左側直式流程導覽。
  - `ui_react/src/adapters/line_configuration/line_message_flow_adapter.ts` — 提供流程分類和順序，引用正式 descriptor／template，解析 current ID 與 enabled／流程控制呈現；「寄送案件資訊」引用單一整包公版。開工、延期衝突節點指向原案人工排班。
  - `ui_react/src/components/LineMessagePreviewWorkspace.tsx` — 即時公版預覽、abort／generation 與 display-only Flex／carousel renderer。
  - `ui_react/src/api/line_notification_rules/line_message_preview_client.ts` — authenticated closed preview catalog／subjects／preview transport。
  - `subsystems/line/message_preview.py` — LINE-owned typed preview contracts、純渲染協調與移除可執行 action 的 projection。
  - `subsystems/line/message_preview_samples.py` — 明列的公版值、無 DB sample port、卡片範例與帶入欄位對照。
  - `subsystems/line/message_copy.py` — 文案預設、三身分成功設定、原交易內設定讀取，以及僅 display text 的欄位投影／替換；不處理 provider action。
  - `subsystems/line/message_copy_catalog.py` — 明列目前內建訊息的虛擬 genesis、卡片欄位與共用純替換，保留動態區塊及舊工作快照。
  - `infrastructure/mysql/line_message_copy.py` — 借用原 connection 的設定 reader；不另開 writer／commit。
  - shared dependency: `subsystems/line/service_start_day.py` — 開工群組問候與第一期款提醒共用純文字組裝；代班／群組日期公版明列指定日期及月嫂欄位。
- `subsystems/line/service_start_messages.py` — 服務中換人意願詢問與步驟 5 案件群組小幫手選單、確認開工日、雙方合意延期及專員協助之純組裝與預設文案（客戶常見疑問改由共用 `faq:v1:*` 模組提供）。
  - `infrastructure/mysql/line_message_preview_repository.py` — readonly transaction、參數化分頁、owner facts 與既有付款 source 轉接。
  - `api/routes/line_message_preview.py`
  - `api/schemas/line_message_preview.py`
  - `ui_react/src/components/LineNotificationWorkbench.css`
  - `ui_react/src/pages/LineManagementPage.tsx` — 以 `scope="notifications"`（`#line-notifications`）組裝流程與內容設定。流程圖深連結導向 `tab=push_queue` 並顯示左側流程，`message=...` 定位編輯，頁內切換採用未儲存草稿保護。此工作台不查發送摘要與清單。
  - `ui_react/src/components/LineNotificationRulesMutationPanel.tsx` — 獨立規則 mutation 面板。
  - `ui_react/src/components/LineNotificationTemplateEditor.tsx`
  - `ui_react/src/api/line_notification_rules/line_notification_template_client.ts`
  - `api/routes/line_notification_rules.py`
  - `api/schemas/line_notification_rules.py`
  - `subsystems/line/message_configuration.py` — notification_description 消費同一版本化文字設定；genesis 沿用既有設定檔。
  - `subsystems/line/staff_leave_customer_coordination.py` — 新請假確認卡片只替換說明文字，不變更日期、對象或 postback。

完工問卷以群組小幫手 Reply，流程圖連至「通知與發送」的可編輯文字範本。小幫手選單提供共用文案編輯與獨立的完工唯讀公版。完工事件自動推播規則維持禁用。

簽約與訂金付款可先後交錯，訂金核銷後建群。左側流程步驟列出正式目錄可提供的範本。客服導覽提示直接在官方帳號留言；「其他問題」舊連結及 API 解析至唯一 `service-menu` 設定，目錄不再列獨立 `service-other`；訂單異動導覽只提供正式 LIFF URI，舊五按鈕文案作唯讀投影，服務流程及收費補助統一導向 AI 客服 LIFF；`service-flow`／`service-payment` 不再列入公版、文案編輯或預設模板，客服流程只保留維護位置說明。資料與訂單異動改由既有表單入口處理，舊客服範本與歷史設定保留供稽核。

補列 current 身分／登記模板、客服導覽及受理／結案、候選資訊一／二／每週說明、工會詢問／回覆及完整推薦確認包。卡片重用 `subsystems/scheduling/matching_line_cards.py` 純組裝；公版使用明列範例，訂單資訊欄位沿用 Orders owner `subsystems/orders/order_information.py` 的純格式化；既有 record API 透過 Orders／Matching owner 唯讀 projection。工會逐案詢問與回覆草稿僅預覽，共用卡片的標題、說明與按鈕名稱沿文案設定儲存。D+1～D+3 與未具正式用途的測試模板不列入。零候選固定協調通知已由現行人工協調取代，預覽、有效規則／模板與 bootstrap 均移除，writer 拒絕重新加入。補列訂金、服務群組成功／錯誤、配對回覆、請假回覆、進度與身分入口、完整去敏告警；公版共用原純組裝函式，欄位值明列，record API 對新增純公版項目明示不可用。告警收件者改稱已設定管理員個人對象，不寫死幹部群；群組告警已取消。

經 current source、規格及本機 DB 引用查核的 11 個舊身分／選單模板不再列 standalone 編輯及預覽入口，清單與範圍依規格 29 §3；原設定與歷史保留，若仍有有效 rule 引用則保留 rule-backed 維護。現行受理、身分成功及審核拒絕通知維持原設定。

## Contracts
- 共用訊息範本管理投影（`api/schemas/line_config.py`）沿用既有正式 template ID，設定內 ID 不可重複；通知 `category`／`usage` 只接受 schema 列舉值。投影與文案維護不重新命名原 owner 的身分識別。
- `.arch-map/requirements/17_External_Integration_LINE_Access正式規格.md` — LINE-PREVIEW-01～08、LINE-COPY-01～05、authenticated zero-write preview 與原版本化文案維護。
- `.arch-map/requirements/20_LINE客服與月嫂自助服務正式規格.md` — LINE notification configuration與delivery邊界。
- `.arch-map/requirements/12_Global_效能與UX體感架構.md` — 一般畫面資訊層級與closed error boundary。

## Verification
- layout_status: `custom_current`
- test_root: `tests/domains/external-integration/subsystems/line/modules/notification-rules-presentation/`
- test_root: `ui_react/src/tests/line_notification_rules_mutation_panel.test.tsx` — 既有模擬案例確認檢查失敗時不儲存；畫面顯示一般錯誤訊息，不顯示原始錯誤代碼或後端文字。
- contract_test: `tests/domains/external-integration/subsystems/line/subsystems/test_line_notification_rule_api.py`
- test_root: `tests/domains/external-integration/subsystems/line/subsystems/test_line_message_preview.py`
- integration_test: `tests/domains/scheduling/subsystems/scheduling/integration/test_staff_leave_inquiry_transaction.py`
- routing: `.arch-map/tests/domains/external-integration/subsystems/line/modules/notification-rules-presentation.md`

## Change triggers
Reconcile when unified notification content presentation、configured card copy、Preview／Confirm／Save／Delete gating、closed result/error或focused test location changes。

- test_root: `tests/domains/external-integration/subsystems/line/subsystems/test_line_onboarding_api.py`

2026-10-30：目錄與文案編輯清單排除重大客訴／系統異常管理員告警模板及 runtime-system-health。流程圖改為主動查看系統／客服狀態；保留歷史設定，不提供重新啟用 Push。

案件群組的綁定成功、邀請排入成功與格式錯誤維持 Reply-only，透過統一通知文案工作台提供編輯與公版預覽。引導動作以訊息深連結定位對應範本。業務拒絕維持固定 Reply，歷史停用文案保留且不重新套用。管理員告警 rule 文案 Query／PUT 維持關閉。契約見 [群組指令與驗收](../../../../../requirements/17A_LINE_Gateway_Inbox與通知投遞正式規格.md#3-服務群組綁定待辦與代班邀請)。

步驟 5（開始服務）提供案件群組小幫手選單卡（`helper-menu-card`）、開工日確認卡與自動排班回覆（`helper-confirm-start-*`）、未確認開工日排程提示（`helper-schedule-unconfirmed`）、雙方合意延期確認與回覆（`helper-postponement-*`）及專員協助受理與結案回覆（`helper-staff-assistance-*`）之文案編輯、變數插入與公版預覽支援；流程圖步驟 5 直接導向編輯工作台，小幫手選單與專員結案回覆並提示前往 `#line-interface?tab=guidance` 調整觸發／結案指令。「客戶常見疑問」節點改為唯讀說明，統一由「LINE 常見問答」維護題庫與分類版面。
