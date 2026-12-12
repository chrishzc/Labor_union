# 營運介面黑箱檢查：後續缺陷存證

本文件初版只記錄使用者回報的缺陷、固定版原始碼定位及待驗收條件。建檔基準為 `961ee3ac1f06d0fc577a3256e870e38185f48d4d`；節錄的程式位置以該版為準。使用者未在本批摘要另附測試 SHA、逐案結果、trace 或測資，故不把建檔基準當作原測試執行版本。建檔時未獨立重跑瀏覽器或 CI，也未修改功能。第一批四頁另見 [#556](https://github.com/chrishzc/Labor_union/pull/556)。

## High：3 項

### OPS-B2-H01｜LINE 營運：解除綁定結果未明，整表無法復原
- **情境／操作：** 在隔離測資中，解除綁定取得 500／503；回報情境為服務未寫入。點「重新查詢綁定狀態」，再核對右上角「重新整理」。
- **現象／定位：** 回報列出 `unverifiedRow` 期望下一版；讀到原版本時無法解除全表鎖定，整頁不能操作。[未明狀態、重查或刷新](../ui_react/src/components/LineIdentityWorkbench.tsx#L209-L213)；[版本檢查](../ui_react/src/components/LineIdentityWorkbench.tsx#L286-L288)；[列操作](../ui_react/src/components/LineIdentityWorkbench.tsx#L303-L318)。
- **驗收：** 明確未寫入、已寫入但回應遺失、仍未明三種結果分開驗。證據確認未寫入後原列可復原；已寫入只讀回、不重送；仍未明的受影響列保護保留，但不相關列不永久鎖死。不得僅以 500／503 或一次原版本讀回認定未寫入。刷新不得誤解鎖仍未明的寫入。

### OPS-B2-H02｜LINE 營運：審核抽屜重查不回復
- **情境／操作：** 在審核抽屜送出，回報 500／503 發生於未寫入情境，再點「重新查詢審核結果」。
- **現象／定位：** `minimumVersion` 預設要等下一版，未寫入時表單回不來；回報亦在猴子混沌操作遇到。[LineIdentityWorkbench.tsx:494–503](../ui_react/src/components/LineIdentityWorkbench.tsx#L494-L503)。與 H01 可能同源，但兩個入口分別驗。
- **驗收：** 確認未寫入才讓原表單可恢復；已完成回到正式結果，不暗中重送；未明時保留必要保護，能繼續查或清楚退出。核對原版本、晚到的正式結果及同一操作不重複寫入。

### OPS-B2-H03｜通知與發送：Flex 卡內容解析失敗帶倒整頁
- **情境／操作：** 以隔離替身提供空字串或無法解析的卡片內容，進入編輯並核對儲存驗證。
- **現象／定位：** 回報顯示渲染與儲存邊界直接解析，失敗時進入整頁 ErrorBoundary。[卡片編輯器](../ui_react/src/components/LineCardCopyEditor.tsx#L22)；[發送工作台](../ui_react/src/components/LineNotificationWorkbench.tsx#L294)。
- **驗收：** 內容不合法時只在卡片區顯示可理解錯誤、保留原內容供修正、不送出儲存且其他通知仍能操作；合法內容可顯示與依原規則儲存。

## Medium：11 項

| ID／範圍 | 回報現象及固定版位置 | 待驗收可觀察結果 |
| --- | --- | --- |
| M01 LINE 群組危險操作 | 「永久刪除群組歷程」和「解除群組綁定」單擊即送出，沒有二次確認。[操作流程](../ui_react/src/components/LineOrderGroupWorkbench.tsx#L124-L147)、[按鈕](../ui_react/src/components/LineOrderGroupWorkbench.tsx#L199-L207)。 | 確認頁說清對象與影響；取消不送請求；只以隔離替身驗確認後單次提交。已存在權限與不可逆保護不放寬。 |
| M02 LINE 待配對電話搜尋 | 比對的是已遮罩字串；常見末四碼或完整門號皆查不到，回報只見末三碼命中。[搜尋邏輯](../ui_react/src/components/LineIdentityWorkbench.tsx#L528-L536)。 | 先確認可支援的搜尋契約；合法搜尋正確命中，不將未遮罩門號帶到 UI 或日誌。無符合仍清楚提示。 |
| M03 資料中心跨分頁未儲存提示 | 非作用中分頁曾選檔會攔截客戶 BeClass 配對抽屜關閉；「捨棄變更並離開」後原選檔仍在。[DataImportPage](../ui_react/src/pages/DataImportPage.tsx#L259)、[Drawer](../ui_react/src/components/Drawer.tsx#L39)。 | 無關抽屜能關閉；真正離開有變更的分頁才提示。確認捨棄時相關選檔與狀態清空；取消時保留。 |
| M04 資料中心跨分頁鎖定 | 單一分頁的 503 結果未明被合成四分頁全域鎖，其餘分頁選檔無提示停用。[旗標](../ui_react/src/pages/DataImportPage.tsx#L145)、[入口](../ui_react/src/pages/DataImportPage.tsx#L343)、[合併點](../ui_react/src/pages/DataImportPage.tsx#L426)。 | 未明操作保留自身保護及重查入口；無關分頁可選檔，不因解除無關鎖而重送原寫入。 |
| M05 營運報表週數字 | 缺少前端非負整數檢查；負數、小數會送 PUT 後才吃到 422 泛用錯誤。[轉換](../ui_react/src/components/reports/WeeklyMetricsEditor.tsx#L32-L34)、[送出](../ui_react/src/components/reports/WeeklyMetricsEditor.tsx#L71-L80)、[欄位](../ui_react/src/components/reports/WeeklyMetricsEditor.tsx#L107-L109)。 | 負數與小數在欄位提示且不送 PUT；0、合法整數及既有可空規則維持。 |
| M06 營運報表月嫂排行 | 固定 106 px 姓名欄被無空白長字串撐出，回報量到 242 px 且覆蓋拆源金額。[樣式](../ui_react/src/components/reports/StaffPerformancePanel.css#L1)、[欄位](../ui_react/src/components/reports/StaffPerformancePanel.tsx#L138)。 | 長姓名不壓住金額，姓名仍可辨或可查完整；一般姓名和金額排列不退化。 |
| M07 通知卡片搜尋被清除 | 搜尋後點開未快取內建卡，非同步完成後搜尋框被清空、側欄篩選重置。[LineNotificationWorkbench.tsx:334–349](../ui_react/src/components/LineNotificationWorkbench.tsx#L334-L349)。 | 快取未命中或晚回應都維持查詢及篩選；只有明確清除才重置。 |
| M08 帳務深連結跳回別組 | 以 `?category=accounting` 開啟後，點帳務項目，手風琴收合並跳回「媒合到服務」。回報關聯第一個命中群組。[LineNotificationWorkbench.tsx:366–375](../ui_react/src/components/LineNotificationWorkbench.tsx#L366-L375)。 | 深連結與點選後保持帳務分組、選中項目和 URL 一致；其他群組正常。 |
| M09 內建卡失敗永久快取 | 首次 500／503 被快取為失敗，切出再進不重新載入，無單卡重試。[LineNotificationWorkbench.tsx:216–227](../ui_react/src/components/LineNotificationWorkbench.tsx#L216-L227)。 | 初次失敗有可理解提示及可達重試，恢復後顯示卡片；成功快取仍復用，不誤顯示另一卡的內容。 |
| M10 長卡名蓋住編輯區 | 80+ 字元無空白名稱使回報中 238 px 的側欄撐至 866 px，遮住中間編輯區。[側欄與名稱樣式](../ui_react/src/components/LineNotificationWorkbench.css#L9-L10)、[樣式 116](../ui_react/src/components/LineNotificationWorkbench.css#L116)、[樣式 147](../ui_react/src/components/LineNotificationWorkbench.css#L147)。 | 長名不能跨欄，編輯區仍可見、可操作，保留完整名稱的可讀途徑。 |
| M11 共用樣式宣告失效 | 回報三檔 `border-color` 前缺分號，影響 `white-space`、`cursor`、`font-weight` 與邊框；LINE 名稱也會擠壓角色欄與選鈕。[LINE 身分樣式 12](../ui_react/src/components/LineIdentityWorkbench.css#L12)、[49](../ui_react/src/components/LineIdentityWorkbench.css#L49)、[長名 43](../ui_react/src/components/LineIdentityWorkbench.css#L43)、[84](../ui_react/src/components/LineIdentityWorkbench.css#L84)；[通知 19](../ui_react/src/components/LineNotificationWorkbench.css#L19)、[41](../ui_react/src/components/LineNotificationWorkbench.css#L41)；[報表](../ui_react/src/pages/ReportsPage.css#L15)。 | 瀏覽器實際計算樣式保留預期宣告，按鈕文字不異常折行；長名不壓住角色與選鈕。 |

## Low：既有具名 3 項，另有 4 個未分級 UX 觀察

來源標題寫「5 項」，正文清楚列出下列 3 項，再列 4 個未分級 UX 觀察；本稿逐項保留，不自行改成五個已定級缺陷。

| ID | 回報與位置 | 待驗收結果 |
| --- | --- | --- |
| L01 | BeClass 人工配對遇不可重試錯誤後殘留空的「預覽結果」標題。[回報位置](../ui_react/src/pages/DataImportPage.tsx#L351-L355)、[預覽](../ui_react/src/pages/DataImportPage.tsx#L383)。 | 失敗時不留空白區塊，顯示應有的錯誤；成功預覽仍正常。 |
| L02 | 匯入完成或失敗後，檔案欄位未重置，不能直接再選同名檔案。[狀態處理](../ui_react/src/pages/DataImportPage.tsx#L152-L163)、[選檔](../ui_react/src/pages/DataImportPage.tsx#L342)、[386](../ui_react/src/pages/DataImportPage.tsx#L386)。 | 完成與明確失敗後都能重新選同一檔；未明結果仍維持現有提交防重。 |
| L03 | 月嫂排行姓名選擇器過寬，長名把「匯出 XLSX」擠至下一行。[StaffPerformancePanel.css](../ui_react/src/components/reports/StaffPerformancePanel.css#L1)。 | 在原回報寬度選擇器寬度受限、匯出入口保持可見可用。 |

未分級 UX 觀察：資料中心初始畫面同時顯示兩行紅色選檔提示；`scope="notifications"` 中「通知與發送」標題重複三層；待審核類型篩選缺少 `staff_verification`；`useSaveValidation` 仍使用原生 `window.alert`。待確認哪些是需求、哪些只是文案或元件一致性改善。

## 後續處理邊界

後續實作先重驗合法、可達的正常入口，記錄時間點、相同隔離測資、固定版本與具名結果；分清回報現象、程式定位與已實跑的驗收。不要用真實案件、電話、群組、帳務或正式 LINE 代替隔離素材。建檔時未授權實作；後續已授權在原草稿分支上實作，不包含合併。

## 已授權實作與驗證邊界

候選以 `e02ab26035841f1ddba84783083461b5493a0a78` 為主分支基準，保留初始存證及案號。

| 項目 | 行為及驗證 |
| --- | --- |
| H01 | 未明解除只保護該帳號的該角色，不鎖全表。刷新不清除保護；定點查原列，原版本或一次查無都不解鎖。有正式解除中或已解除的匹配狀態才結束本頁保護，不自動重送。 |
| H02 | 未明審核可關閉明細；工作區保留原申請重查入口，即使申請不再出現在待審清單。原版本或仍待審不能再提交；正式終態只顯示讀回結果，不自動重送。 |
| H03、M07–M09 | 保留非法 Flex 文案原值，卡片區顯示錯誤，非法草稿不寫入；合法內容沿原版號保存。查詢結果不清除搜尋。帳務深連結定位帳務範本。卡片讀取失敗可單卡重試，成功快取復用。 |
| M01 | 依 Global §2.4 與 LINE Gateway 規格 §3，兩操作保留一次點擊及原版本核對，不加額外確認。補清楚解除、永久刪除的影響和保留範圍。 |
| M03–M05、L01–L02 | 確認捨棄才清掉目前分頁選檔，其他分頁不受未明匯入鎖定；原匯入識別與既有查詢不變。週數值阻擋負數及小數，0 與空值有效。人工配對明確失敗不留空預覽；選檔後重設原生輸入，可再選同名檔案。 |
| M06、M10–M11、L03 | 限制名稱所在欄與選擇器寬度，允許長字串換行，修正失效 CSS 宣告。正式頁瀏覽器尺寸與計算樣式尚未驗收。 |

H01/H02 部分完成。現有定點 GET 提供資源狀態，不提供原命令明確未提交的證明。本次不把同版本、一次 404 或 5xx 當作可安全重送的依據。若須復原已確定未執行的同一列或審核表單，需由 LINE 身分 owner 決定原操作的查詢契約及權限；不能以新冪等鍵模擬復原。此次保護存在於開啟的身分工作區，未新增跨瀏覽器工作階段的原操作收據儲存。

M02 不變更。現有配對清單沒有搜尋參數；新增可驗證末四碼／全碼的工作流程，需先確認查詢資料及遮罩權限。不以把未遮罩內容加入畫面或日誌代替。未分級 UX 觀察不混入本次修正；「月嫂身分驗證」篩選依 LINE 身分規格 §8.1 明定不提供。

具名 Vitest 位於 `line_identity_workbench.test.tsx`、`line_identity_revocation_flow.test.tsx`、`line_notification_rules_mutation_panel.test.tsx`、`line_order_group_workbench.test.tsx`、`data_import_case_workbooks_preview_flow.test.tsx`、`weekly_metrics_editor_validation.test.tsx`。測試以隔離替身操作實際 React 元件，未連正式 LINE、MySQL 或其他服務。`Frontend full suite and API contract / frontend-full-vitest / Run every frontend test` 會選入上述檔案；須以候選提交的實際執行結果確認，不以 workflow 設定當作執行證據。
