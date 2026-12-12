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
| LINE 客戶 | 服務入口的「新竹市民／非新竹市民」選擇 | [服務入口](02_line_liff_customer/01_customer_gateway.png) |
| LINE 客戶 | 需求調查從哪裡開始填 | [需求調查首屏](02_line_liff_customer/02_customer_register.png) |
| LINE 客戶 | 需求調查的各段落與填寫欄位 | [需求調查完整空白表單](02_line_liff_customer/02b_customer_register_full.png) |
| LINE 客戶 | 已申請市府平台、尚未申請和非市民的分流入口 | [申請服務或連結 LINE](02_line_liff_customer/03_customer_identity_bind.png) |
| LINE 客戶 | 訂金繳費畫面的狀態、繳費期限與複製帳號按鈕 | [訂金繳費](02_line_liff_customer/04_deposit_payment.png) |

要補新圖時，請使用可公開的測試資料或空白表單拍攝，再更新本表。
