# 帳務與 LINE 設定黑箱缺陷存證

使用者交付的第三批缺陷摘要。本 PR 最初只記錄 14 項問題（High 5、Medium 5、Low／中低 4）及後續驗收；以下保留修復前的定位。建檔及程式定位基準：`961ee3ac1f06d0fc577a3256e870e38185f48d4d`。原摘要明確以 `961ee3ac1` 確認「重新整理未結清帳務」的症狀；其餘項使用同版定位，但不假稱取得每項的原始瀏覽器證據。未獨立重跑、未操作正式資料。前兩批見 [#556](https://github.com/chrishzc/Labor_union/pull/556) 與 [#558](https://github.com/chrishzc/Labor_union/pull/558)。

## High（5）

### FLS-H01｜帳務中心：應付帳款匯出預檢被視窗裁切
- **情境／操作：** 從 #554 的正式匯出入口開預檢，使用有待核對、未選補助方案的隔離資料，另展開「補選補助方案」。回報 1440×900、可視高 757 px、卡片高 871 px，展開時 1131 px；標題和「取消／確認匯出 Excel」超出視窗、無法捲動。
- **定位：** [FinanceMonthlyAccounting.css:20–21](../ui_react/src/components/FinanceMonthlyAccounting.css#L20-L21)、[預檢視窗](../ui_react/src/components/FinanceMonthlyAccounting.tsx#L324-L393)。回報指出卡片未限制高度、未提供縱向捲動。
- **驗收：** 長內容或展開補選時仍能看到標題、捲到所有欄位與操作按鈕。鍵盤可到達取消與確認；取消不匯出；既有尚未通過預檢的阻擋不得放寬。回報 #555 每月收付總覽、前期逾期提示和「拉進區間查看」均正常，保留作正常對照，不列修復範圍。

### FLS-H02｜帳務中心：重新整理未結清帳務顯示內部錯誤
- **情境／現象：** 回報 500 時，前端可能把原始內部錯誤文字直接給使用者。[FinancePage.tsx:233–237](../ui_react/src/pages/FinancePage.tsx#L233-L237) 的錯誤分支未區分 5xx。
- **驗收：** 僅用無敏感內容的隔離替身驗 5xx 經既有安全錯誤格式顯示清楚的中文提示，不帶內部資料。保留既有 4xx 的使用者可理解阻擋原因；成功刷新不受影響。另核對正式 API 邊界，區分 UI 缺少防護與正式服務是否曾送出原始內部文字。

### FLS-H03｜LINE 常見問答：版面寫入未確認後，重整仍不能編輯
- **情境／現象：** 回報版面儲存遇 500／503 且未落盤時，pending 留在 `sessionStorage`；結果查詢 404 後沒有清除或合理復原，整頁重整仍鎖定。[FaqChatLayoutPanel.tsx:69](../ui_react/src/pages/line_management/FaqChatLayoutPanel.tsx#L69)、[201–222](../ui_react/src/pages/line_management/FaqChatLayoutPanel.tsx#L201-L222)、[245–255](../ui_react/src/pages/line_management/FaqChatLayoutPanel.tsx#L245-L255)、[284](../ui_react/src/pages/line_management/FaqChatLayoutPanel.tsx#L284)。
- **驗收：** 分別驗可證未寫入、已寫入但回應遺失、仍未明。只有證據確認未寫入才可解除待確認並保留草稿；已寫入只回讀且不重送；真正未明有清楚可達的復原流程。單次 404 不視為已確定未寫入，不繞過冪等或重複提交防線，包含跨頁重整。

### FLS-H04｜LINE 介面設定：切到 processing 後未儲存守衛脫鉤
- **情境／現象：** 編輯可寫角色的圖文選單後切至 processing 唯讀角色，再切其他分頁。回報原草稿未警告即消失，但頁頂刷新仍鎖。共用 dirty 和守衛掛載生命週期可能不同步。[角色切換 601–608](../ui_react/src/pages/LineManagementPage.tsx#L601-L608)、[653](../ui_react/src/pages/LineManagementPage.tsx#L653)、[1059–1065](../ui_react/src/pages/LineManagementPage.tsx#L1059-L1065)、[儲存列](../ui_react/src/components/LineRichMenuDraftSaveActions.tsx#L101)。
- **驗收：** processing 保持唯讀，但角色／分頁／刷新路徑不使其他角色的未儲存草稿悄悄消失；明確儲存或捨棄才放行。取消離開時保留草稿，真正乾淨才解除鎖定。

### FLS-H05｜帳務參數：「儲存變更並離開」成功後，畫面又退回舊值
- **情境／現象：** 修改參數後按「取消修改」，在確認視窗選「儲存變更並離開」。回報儲存已成功，之後 `proceed()` 使用舊 baseline 將畫面改回舊值並重新標 dirty。[AccountingParametersPage.tsx:107](../ui_react/src/pages/AccountingParametersPage.tsx#L107)、[UnsavedChanges.tsx:138–139](../ui_react/src/components/UnsavedChanges.tsx#L138-L139)。
- **驗收：** 同案成功回執與新版本讀回後，畫面及 baseline 反映新值，dirty 清除。只捨棄時才回原值；儲存失敗保留草稿，不離開或回報成功。不只斷言儲存 API 回 200。

## Medium（5）

| ID | 回報與定位 | 待驗收 |
| --- | --- | --- |
| FLS-M01 | 80+ 字無空白選單名壓擠「選單設定」成單字直排，右側名被裁切。[樣式](../ui_react/src/pages/line_management/LineRichMenuWorkspace.css#L33-L34)、[畫面](../ui_react/src/pages/LineManagementPage.tsx#L902)。 | 標題正常、長名稱可辨且不跨欄，其他操作仍可點。 |
| FLS-M02 | 「引導動作」的未儲存觸發指令改動沒有離頁守衛。[狀態](../ui_react/src/pages/line_management/AiEventStudio.tsx#L141-L145)、[編輯器](../ui_react/src/pages/line_management/AiEventStudio.tsx#L500-L587)。 | 改過再離頁提醒；取消保留，明確捨棄或成功儲存才離開；僅閱讀不詢問。 |
| FLS-M03 | 仍在「常見問答題庫」時再點同一分頁，也彈出離頁確認。[LineFaqStudioPage.tsx:25](../ui_react/src/pages/line_management/LineFaqStudioPage.tsx#L25)。 | 同分頁不彈窗、也不清內容；真正切去別頁且有未儲存變動才提示。 |
| FLS-M04 | 版面未儲存差異表把原始欄位名和全部分類塞給使用者。[版面差異來源](../ui_react/src/pages/line_management/FaqChatLayoutPanel.tsx#L70-L73)、[差異渲染](../ui_react/src/components/UnsavedChanges.tsx#L66-L69)。 | 只列有變更的項目，使用可讀中文標籤，不顯示原始 JSON 或未變分類。 |
| FLS-M05 | 「版本紀錄」表格沒有局部捲動容器，80+ 字操作人／說明撐到回報 1485 px，大於 1425 px 卡片並壓縮欄名。[表格](../ui_react/src/pages/AccountingParametersPage.tsx#L99)、[樣式](../ui_react/src/pages/AccountingParametersPage.css#L17-L20)。 | 長內容不讓整頁水平溢位、欄名可讀；必要時只讓表格區捲動。 |

## Low／中低（4）

| ID | 回報與定位 | 待驗收 |
| --- | --- | --- |
| FLS-L01 | 帳務參數 Zod 錯誤仍呈中性狀態；同時有 `subsidyError` 會有一橘一紅重複訊息。[驗證及訊息](../ui_react/src/pages/AccountingParametersPage.tsx#L50)、[渲染](../ui_react/src/pages/AccountingParametersPage.tsx#L96-L97)。 | 同一錯誤只顯示一次，使用正確的錯誤樣式及可及性語意；無效值不發出寫入。 |
| FLS-L02 | 發布圖文選單遇 503 直接顯示原始碼和訊息。[擷取](../ui_react/src/components/LineRichMenuPublicationActions.tsx#L64)、[使用](../ui_react/src/components/LineRichMenuPublicationActions.tsx#L238)。 | 對使用者顯示可理解的服務暫時無法使用提示，不直接呈現內部訊息；不把未確認發布報成成功。 |
| FLS-L03 | 離開「表單」分頁後，Hash 留下 `asset`、`role`、`q` 等 LIFF 專用查詢。[LineManagementPage.tsx:335–366](../ui_react/src/pages/LineManagementPage.tsx#L335-L366)。 | 切離時移除只屬於原分頁的參數；直接進入合法深連結及其他分頁自身參數仍可用。 |
| FLS-L04 | 「更多操作」點選後未收合，遮住成功提示。[CommonQaCatalogPanel.tsx:538–545](../ui_react/src/pages/line_management/CommonQaCatalogPanel.tsx#L538-L545)。 | 執行操作後選單不遮住提示，鍵盤操作及視覺焦點不退化。 |

## 後續證據要求

- 後續修復需各自固定真實可達入口、候選 SHA、具名正反例及實際輸出。會寫入或結果未明的流程，只能用隔離測資與替身，不碰正式帳務、LINE、權限或 DB。
- 不以摘要或 CI 綠燈當個別缺陷已排除。原始草稿只存證；以下另記修復批次仍存在的契約缺口。

## 修復批次的剩餘契約缺口

FLS-H03 已補上待確認狀態、可離開的唯讀畫面、原操作識別，以及回執與版本讀回驗收。現行 [版面契約](../.arch-map/domains/external-integration/subsystems/line/modules/faq-chat-contract.md) 只允許瀏覽器保留操作種類與識別，不得存放草稿內容。原鍵查詢只能讀出已提交的回執，不提供可查證的「原操作確定未寫入」結論。沒有回執時仍保留原鍵；不依單次 404 或現行版號猜測，不自動或換鍵重送。重整前的草稿仍留在當前畫面；跨重整則只能讀回伺服器版本。若要安全解除這類待確認，需要由版面寫入的 owner 提供原鍵終局拒絕證據，再按正式契約解鎖；本批不改 API、交易與儲存規則。
