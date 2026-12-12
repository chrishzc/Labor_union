# React 退役入口查核

固定 `81f30ea80c17dcaa29b003ddc3f89750e21592f4`。先查證、再開草稿，尚未修改正式前端。

- 規格 19 §2.2 (L44) 將 `#historical-service-accounting` 列為應回待辦看板的已退役 hash；`ui_react/src/App.tsx:90` 卻仍明列 alias `clients`。修正路由並以同一真 App 測例驗舊紅、新綠；保留真的 Data Browser/客戶名冊 alias 和現役歷史案件資料讀取。
- 現行 `App` 呼叫的 LINE 管理 scopes 都未傳 `runtimeOnly`，但 `LineManagementPage` 有該 prop 與 `runtime` 頁內容，原版 Vite source map 可見相關舊客戶端與元件。只清證實無正式 caller 的 presentation，保留 FAQ、通知、LIFF、群組與 routing、防呆及唯讀監控對外契約。
- `#line-management?tab=payment_overdue` 仍可經真實深連結，現僅導往 Finance「案件帳務」，不是死分支。除非另有相容裁決，本批不移除。
- 其餘散落檔案不按數量整批刪；須再逐組證明 route／lazy import／其他 Vite entry 都不可達。
