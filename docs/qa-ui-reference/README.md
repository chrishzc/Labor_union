# 前端畫面索引（供 agent Q&A）

這裡是 Labor Union 的介面參考圖。先用下表找到對應畫面，再看圖回答「在哪裡點」「畫面上有哪些欄位」。截圖是 2026-12-12 的快照，拍攝 commit 未知。圖片中的姓名、電話、案件、金額及繳費帳號是測試資料，只用來辨識欄位；請勿照圖查案、聯絡或付款。

截圖不證明帳號權限、正式資料狀態或操作結果。問到現行業務規則時，以 [正式規格索引](../../.arch-map/requirements/15_正式規格索引與裁決總表.md) 與對應頁面現況為準。這裡不是 LINE 常見問答的正式題庫，不會被應用程式載入。

| 對象 | 想找什麼 | 截圖 |
| --- | --- | --- |
| 後台承辦 | 登入表單、雙重驗證的下一步 | [後台登入](01_admin_desktop/01_login.png) |
| 後台承辦 | 待辦看板的案件階段、搜尋與處理入口 | [待辦看板](01_admin_desktop/02_dashboard_todo.png) |
| 後台承辦 | 切換排班月份、查看排程與國定假日設定入口 | [排班日曆](01_admin_desktop/03_scheduling_calendar.png) |
| 後台承辦 | 搜尋月嫂、切換名冊分頁與欄位 | [月嫂名冊](01_admin_desktop/04_staff_roster.png) |
| 後台承辦 | 搜尋客戶、名冊欄位與匯出入口 | [客戶名冊](01_admin_desktop/05_client_roster.png) |
| 後台承辦 | 帳務中心的月份篩選、收款與付款總覽 | [每月帳務](01_admin_desktop/06_finance_monthly.png) |
| 後台承辦 | 匯出應付明細前的月份選擇、預覽與確認 | [匯出預檢](01_admin_desktop/07_finance_export_preflight.png) |
| 後台承辦 | LINE 營運的身分授權、身分綁定與案件群組入口 | [LINE 營運](01_admin_desktop/08_line_operations.png) |
| 後台承辦 | LINE 專區的通知分類與預覽入口 | [通知與發送](01_admin_desktop/09_line_notifications.png) |
| 後台承辦 | 案件帳務的搜尋、狀態與查看案件入口 | [案件帳務總覽](01_admin_desktop/10_finance_cases_overview.png) |
| 後台承辦 | 案件抽屜摘要、客戶帳務與計價入口 | [案件帳務抽屜](01_admin_desktop/11_finance_case_drawer.png) |
| 後台承辦 | 匯入永豐／台新對帳單、篩選與核對入口 | [銀行對帳](01_admin_desktop/12_finance_bank_import.png) |
| 後台承辦 | 核對交易的來源、金額與對應案件 | [核對交易](01_admin_desktop/13_finance_bank_reconcile_dialog.png) |
| 後台承辦 | 手動補登的交易方向、金額、日期與確認欄位 | [手動補登](01_admin_desktop/14_finance_manual_supplement.png) |
| 後台承辦 | 收付差額處理與人工金額更正 | [差額處理](01_admin_desktop/15_finance_difference_resolution.png) |
| 後台承辦 | 月嫂應付與各期出款紀錄 | [月嫂薪資](01_admin_desktop/16_finance_staff_payable.png) |
| 後台承辦 | 政府補助款的季度篩選與對應案件 | [政府補助清單](01_admin_desktop/17_finance_government_subsidy.png) |
| 後台承辦 | 區分一般退款與原補助退款 | [退款項目](01_admin_desktop/18_finance_refund_vs_subsidy_return.png) |
| 後台承辦 | 案件處理的步驟區與服務日期、排班入口 | [案件處理及排班](01_admin_desktop/19_order_sop_11_steps.png) |
| 後台承辦 | 內部人員帳號、啟用狀態與安全管理入口 | [系統帳號與安全管理](01_admin_desktop/20_account_management.png) |
| 後台承辦 | 銀行對帳展開檔案選擇與「匯入銀行交易明細」送出面板 | [銀行匯入檔案選擇](01_admin_desktop/21_finance_bank_import_upload.png) |
| 後台承辦 | 銀行對帳匯入完成後的自動核銷、新增流水與略過重複統計 | [銀行匯入批次完成](01_admin_desktop/22_finance_bank_import_batch_complete.png) |
| 後台承辦 | 匯入紀錄抽屜的歷次上傳檔案、結果與筆數統計 | [銀行匯入紀錄](01_admin_desktop/23_finance_bank_import_history.png) |
| 後台承辦 | 核對完成後的已核銷交易明細（唯讀查閱與核對紀錄） | [已核銷交易明細](01_admin_desktop/24_finance_bank_reconcile_result.png) |
| 後台承辦 | 月嫂應付核銷完成後的已結清總覽與雙期出款紀錄 | [月嫂薪資核銷完成](01_admin_desktop/25_finance_staff_payable_reconcile_result.png) |
| 後台承辦 | 政府補助整期核銷完成後的已核銷摘要與本期原款結清 | [政府補助整期核銷完成](01_admin_desktop/26_finance_government_subsidy_reconcile_result.png) |
| 後台承辦 | 案件處理 5 大辦理事項（對應 11 步）與服務完成結案確認 | [案件處理完整步驟與結案](01_admin_desktop/27_order_sop_completion_steps.png) |
| 後台承辦 | 月嫂名冊「新月嫂申請」分頁、待審核與已處理清單 | [新月嫂申請審核清單](01_admin_desktop/28_staff_application_review.png) |
| 後台承辦 | 申請明細、收款帳戶欄位及核准／拒絕入口 | [新月嫂申請審核明細](01_admin_desktop/29_staff_application_detail.png) |
| LINE 客戶 | 服務入口的「新竹市民／非新竹市民」選擇 | [服務入口](02_line_liff_customer/01_customer_gateway.png) |
| LINE 客戶 | 需求調查從哪裡開始填 | [需求調查首屏](02_line_liff_customer/02_customer_register.png) |
| LINE 客戶 | 需求調查的各段落與填寫欄位 | [需求調查完整空白表單](02_line_liff_customer/02b_customer_register_full.png) |
| LINE 客戶 | 已申請市府平台、尚未申請和非市民的分流入口 | [申請服務或連結 LINE](02_line_liff_customer/03_customer_identity_bind.png) |
| LINE 客戶 | 訂金繳費畫面的狀態、繳費期限與複製帳號按鈕 | [訂金繳費](02_line_liff_customer/04_deposit_payment.png) |
| LINE 月嫂 | 分辨新月嫂申請與舊月嫂身分綁定 | [月嫂服務入口](03_line_liff_staff/01_staff_liff_gateway.png) |
| LINE 月嫂 | 新月嫂申請的身分資料、收款帳戶及接案偏好欄位 | [新月嫂申請表單](03_line_liff_staff/02_staff_liff_application.png) |

要補新圖時，請使用可公開的測試資料或空白表單拍攝，再更新本表。

## 原缺圖清單（PM 盤點，2026-12-12）

保留原盤點供後續核對。第二批新增 11 張入口與操作畫面（10～20），第三批補入 7 張步驟層級與操作完成結果畫面（21～27；附件記載以 `main` `12cd96cc1` 及測試資料擷取），涵蓋銀行匯入檔案選擇／批次完成／匯入紀錄、已核銷交易明細、月嫂薪資核銷結清、政府補助整期核銷完成，以及案件處理完整 5 大辦理事項（對應 11 步）與結案確認。

| 原優先度 | 原盤點畫面 | 對應問題 |
| --- | --- | --- |
| 高 | 銀行流水匯入（檔案選擇、「匯入銀行交易明細」、批次完成狀態） | 帳務怎麼核銷 |
| 高 | 待核對清單三標籤與「核對交易」對話框 | 為什麼沒自動核銷 |
| 高 | 帳務工作台四大入口與案件抽屜三區塊 | 進行中案件怎麼看 |
| 中 | 手動補登表單 | 沒有銀行流水時怎麼登錄 |
| 中 | 差額處置（少收／超收退款）畫面 | 金額對不上怎麼辦 |
| 中 | 月嫂應付核銷畫面 | 月嫂薪資怎麼核銷 |
| 中 | 政府補助整期核銷畫面 | 補助怎麼核銷 |
| 中 | 一般退款 vs 補助退還畫面 | 退款走哪個入口 |
| 低 | 訂單進度 11 步 SOP 畫面 | 案件進度到哪一步 |
| 低 | 權限帳號管理畫面 | 帳號開通與權限 |

另註：LINE 客戶版 5 張屬用戶端（產婦）畫面，與 LINE 月嫂版及後台承辦（工會行政）客服範圍分開使用，引用時勿混淆對象。
