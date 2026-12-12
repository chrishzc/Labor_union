# 前端畫面索引（供 agent Q&A）

這裡是 Labor Union 的介面參考圖。先用下表找到對應畫面，再看圖回答「在哪裡點」「畫面上有哪些欄位」。截圖是 2026-12-12 的快照，拍攝 commit 未知；它不證明帳號權限、資料狀態、金額、繳費帳號或操作成功。問到現行業務規則時，以 [正式規格索引](../../.arch-map/requirements/15_正式規格索引與裁決總表.md) 與對應頁面現況為準。

| 對象 | 想找什麼 | 截圖 |
| --- | --- | --- |
| 後台承辦 | LINE 專區的「通知與發送」、訊息分類和預覽入口 | [通知與發送](01_admin_desktop/09_line_notifications.png) |
| LINE 客戶 | 服務入口的「新竹市民／非新竹市民」選擇 | [服務入口](02_line_liff_customer/01_customer_gateway.png) |
| LINE 客戶 | 需求調查從哪裡開始填 | [需求調查首屏](02_line_liff_customer/02_customer_register.png) |
| LINE 客戶 | 需求調查各段落：基本資料、照護與環境、飲食偏好、居家設備、費用與同意條款 | [需求調查完整空白表單](02_line_liff_customer/02b_customer_register_full.png) |
| LINE 客戶 | 已申請市府平台、尚未申請和非市民的分流入口 | [申請服務或連結 LINE](02_line_liff_customer/03_customer_identity_bind.png) |

只收空白或不含個人／案件／付款實際資料的畫面。要補新圖時，先用可公開的測試資料拍攝，再更新本表。這裡不是 LINE 常見問答的正式題庫，不會被應用程式載入。
