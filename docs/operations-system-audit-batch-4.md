# 第四批營運與系統頁面：缺陷裁決與驗收存證

回報受測版 `961ee3ac1f06d0fc577a3256e870e38185f48d4d`；建檔及原始碼裁決版 `e02ab26035841f1ddba84783083461b5493a0a78`。本稿只記錄報告、可達性與裁決。未重跑瀏覽器、實機、API、資料庫或 CI，未改功能。前三批見 [#556](https://github.com/chrishzc/Labor_union/pull/556)、[#558](https://github.com/chrishzc/Labor_union/pull/558)、[#559](https://github.com/chrishzc/Labor_union/pull/559)。

## 報告範圍

| 頁面 | 黑箱案例 | 猴子步數 | API／隨機注入 |
| --- | ---: | ---: | ---: |
| 帳務通知設定 | 7 | 150 | 30／3 |
| 帳號權限 | 7 | 150 | 94／3 |
| 契約模板 | 8 | 150 | 37／0（另有定向 T7） |
| 資料庫備份 | 8 | 150 | 60／3 |
| 合計 | 30 | 600 | 221／9 |

交付摘要記錄這四頁截圖已人工檢視，沒有觀察到白屏、未攔截 JS、XSS 觸發或 Zod 錯誤；稱後台 16／16 頁已跑過。這是巡檢頁面範圍，不代表所有支援角色、資料來源、部署模式與錯誤分支都已驗收。未取得逐項 trace 或具名輸出。

## 先修（6）

| ID／入口 | 情境、依據與後續驗收 |
| --- | --- |
| B4-01 帳務通知：立即寄送被停用欄位卡住 | 清空訂金定時值後切回立即，欄位停用，前後端契約仍驗 HH:MM。[頁面](../ui_react/src/components/PaymentReminderSchedulePanel.tsx#L41-L46)、[後端時間契約](../api/routes/line_payment_reminder_settings.py#L28-L30)。以已保存的有效值或現有契約認可來源處理，不改 wire。驗立即可存與試算、每日定時仍必填。已送提醒快照不動。 |
| B4-02 帳號中心：建帳草稿殘留 | 成功或確認捨棄後重開，帳號及顯示名稱仍殘留。[帳號草稿狀態](../ui_react/src/pages/AccountManagementPage.tsx#L81-L144)、[守衛](../ui_react/src/pages/AccountManagementPage.tsx#L169)。成功／確定捨棄才清；送出失敗或取消離開要保留正確草稿，重開不把已放棄內容當新基線。 |
| B4-03 帳號中心：命令錯誤訊息及重試導引 | 頁面目前猜字串，混淆重複／版本衝突、欄位錯誤與提交結果未明。[錯誤處理](../ui_react/src/pages/AccountManagementPage.tsx#L38-L45)、[命令邊界](../api/routes/account_center.py#L195-L225)。按正式 typed 分類及可重試語義驗 409、422、503，各給正確下一步；衝突先讀，結果未明不盲重送。 |
| B4-04 帳號中心：密碼變更與操作鍵不一致 | 前端建帳意圖沒有區分換密碼，後端會拒絕同鍵、不同內容。[用戶端意圖](../ui_react/src/pages/AccountManagementPage.tsx#L90-L95)、[建帳送出](../ui_react/src/pages/AccountManagementPage.tsx#L135-L144)、[伺服器指紋](../subsystems/access/authentication_session.py#L463-L472)。提升原 Low。原意重試保留原鍵；已確定可新送的不同意圖才用新鍵，結果未明先確認。不得為辨別意圖把密碼原文放進長壽命 map、操作鍵或日誌，不放寬後端保護。 |
| B4-05 契約模板：拒絕或取消後無法重選同一檔 | 錯副檔名早退、守衛選繼續編輯時沒有清原生欄位。[檔案處理](../ui_react/src/pages/ContractTemplatesPage.tsx#L83-L93)、[選檔入口](../ui_react/src/pages/ContractTemplatesPage.tsx#L207)。保留原草稿，只重置原生欄位，下一次選同一個檔案可再觸發。不要把已有 finally 清理的伺服器拒檔混作同一缺陷。 |
| B4-06 資料庫備份：儲存錯誤顯示原始字串或解碼明細 | [頁面直接顯示 cause.message](../ui_react/src/pages/DatabaseBackupPage.tsx#L27-L36)，[client 直接解析回應](../ui_react/src/api/database_backup_client.ts#L16-L19)。以無敏感內容的隔離替身驗安全中文提示；保留 409 重讀入口、原時間草稿及欄位錯誤的可理解線索。不可只由 UI 程式斷言正式 API 已洩露內部資料。 |

## 可併修／排後（7）

| ID／範圍 | 待驗收 |
| --- | --- |
| B4-D01 帳務通知直接進頁按鈕樣式 | 不先造訪帳務中心也有一致樣式與焦點狀態。[借用的財務頁樣式](../ui_react/src/pages/FinancePage.css#L429-L467)。 |
| B4-D02 已載入後重讀提示 | 後續重讀失敗提示須符合畫面真正可點的「重新讀取」；初次載入失敗的「重新載入提醒排程」另保留。[錯誤文案](../ui_react/src/components/PaymentReminderSchedulePanel.tsx#L10-L13)、[既有按鈕](../ui_react/src/components/PaymentReminderSchedulePanel.tsx#L90)。 |
| B4-D03 帳號長字串 | 合法長帳號／名稱不得遮住狀態及必要操作，仍能讀完整字串。[卡片樣式](../ui_react/src/pages/AccountManagementPage.css#L253-L324)。若在支援尺寸遮住必要操作再升優先。 |
| B4-D04 帳號中心無懸掛 ARIA 引用 | Drawer 關閉不掛載說明節點；移除無作用引用或連回常駐且與該操作相關的說明。[使用點](../ui_react/src/pages/AccountManagementPage.tsx#L348-L375)、[Drawer](../ui_react/src/components/Drawer.tsx#L92)。 |
| B4-D05 模板啟用視窗的長檔名 | 保留完整合法檔名及版本，長字串可斷行；必要確認鍵不被遮住。[視窗](../ui_react/src/pages/ContractTemplatesPage.tsx#L224-L226)、[樣式](../ui_react/src/pages/ContractTemplatesPage.css#L7)。 |
| B4-D06 備份 409 重載按鈕樣式 | 衝突後清楚顯示重讀控制並保留焦點與間隔，不阻斷原輸入。[位置](../ui_react/src/pages/DatabaseBackupPage.tsx#L84)、[樣式作用域](../ui_react/src/pages/DatabaseBackupPage.css#L13-L16)。 |
| B4-D07 備份失敗警示區樣式 | 保留失敗語意、可讀提示與共用警示間距，無需改備份執行。[狀態畫面](../ui_react/src/pages/DatabaseBackupPage.tsx#L72)。 |

## 有條件（2）

- **B4-C01 裸區網 HTTP 的契約模板上傳。** [部署契約](../.arch-map/requirements/18_Global_Deployment與治理正式規格.md#L49-L61) 支援本機 loopback HTTP 及受控遠端 HTTPS；[Web Crypto](https://www.w3.org/TR/webcrypto/) 的安全語境限制並不等於支援裸區網 HTTP。若證實核准的正式工作依賴該入口，先修可信 HTTPS 再驗保存、啟用及原檔重送。可加清楚提示，不降低 SHA-256、原檔核對或重送契約。[程式入口](../ui_react/src/pages/ContractTemplatesPage.tsx#L146-L158)、[儲存契約](../infrastructure/file/contract_template_store.py#L180-L219)。
- **B4-C02 舊帳務通知 Hash 同頁改變。** [頁面](../ui_react/src/pages/PaymentReminderSettingsPage.tsx#L10-L13) 在掛載時處理相容轉址，現有[連結轉換](../ui_react/src/adapters/line_configuration/line_message_flow_adapter.ts#L13-L18) 指向通知發送。只有找到仍會同頁改此舊 Hash 的正式入口才新增監聽；直接貼上 URL 能轉址屬正常對照。

## 不按原案（2）

- **B4-X01 帳號安全快按不補額外確認或強制原因。** [Global §2.4](../.arch-map/requirements/00_Global_共同契約.md#L71-L78) 的現行裁決為單擊與理由選填；[既有測試](../ui_react/src/tests/account_management_no_fake_mutation.test.tsx#L50-L64) 也驗直接送出。root、目標版本及操作鍵仍須符合既有後端契約。應更正聲稱理由必填的頁面／過期說明；只有新的明確業務裁決才能改操作政策。
- **B4-X02 備份硬塞長 NAS 路徑。** [正式狀態組裝](../scripts/nas_database_maintenance.py#L1633-L1658) 以固定描述為主，成功備份實體路徑只在[本機命令輸出](../scripts/nas_database_maintenance.py#L1855-L1862)。UI 的失敗區用[固定提示](../ui_react/src/pages/DatabaseBackupPage.tsx#L72)。未找到可在此畫面送入該長路徑的正式來源；取得合法資料源再重開，不新增顯示實體路徑來造測資。

## 執行界線

這張只存證。後續如果授權實作，對同一合法入口做固定版、同一隔離資料的正反測試，分清實際執行與未驗證。不可操作正式帳號、NAS／DB、LINE、款項或客戶資料，不把 mock 或總操作數當每項已驗收。

## 後續實作

本節記錄在相同草稿加入的產品修正，不回填或改寫第一輪巡檢結果。

- B4-01：切回立即模式時，若停用的定時欄位無效，取回目前已儲存的合規時間；定時模式仍要求合法時間。
- B4-02–04：建立成功或確定捨棄才清草稿；依 typed 錯誤分類給下一步；編輯版本區分不同密碼，不保存原文於命令鍵。結果未定先讀清冊；即使未見帳號也不能推論未寫入，同一輸入須沿原鍵重送。
- B4-05：先取出所選 File，再重置原生欄位，延後上傳直到守衛同意。取消離開原草稿不變。
- B4-06：安全提示不顯示原始後端或解析內容；衝突／不確定保留草稿與重讀入口，不自動重送。
- D01–07：限按鈕樣式、重讀文案、合法長文字與 ARIA／視覺微調，不改業務規則。X01 改為正確的備註選填敘述；C01/C02/X02 不改。
