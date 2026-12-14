# LINE LIFF 入口同步工作包

- 狀態：已實作，候選版待遠端 CI 與人工驗收。基準 `9ed98ec8a9c6e548f2a2941e62f18277ee6ab2f4`。
- 範圍：表單設定、Rich Menu、兩入口導流、新純 Ubuntu 安裝器。不得改動既有受眾授權、對外 LINE 發送、正式部署、現有參數安全與帳務。

| 驗收 | 舊缺口與結果 |
| --- | --- |
| 資產目錄與結構預覽 | 月嫂服務入口（訪客、月嫂）、新月嫂申請（訪客）、訂金繳費及月嫂個人網頁（客戶）各有正確獨立頁、用途及對應預覽。訂金案號及月嫂推薦授權只沿正式入口，無參數不偽造真資料。 |
| Rich Menu 草稿及手機預覽 | 排班審核僅新增對應工會受眾的後端契約；月嫂資料更新用獨立頁。訪客的兩個月嫂入口僅在現行契約許可才一起加；不得把 anomalies_center 加回前端下拉。 |
| Identity 導流 | 非市民申請、月嫂入口、新月嫂申請從舊 identity URL 也導向對應獨立頁，保留既有導流及授權責任。 |
| Ubuntu 環境變數 | `LINE_STAFF_SCHEDULE_LIFF_ID`、`LINE_STAFF_ENTRY_LIFF_ID`、`LINE_STAFF_APPLICATION_LIFF_ID` 可匯入；未設定仍可省略，不改舊必填。 |

結案要求：固定版 TypeScript／Vite、指定三支 Vitest、LIFF 入口與 Ubuntu 測試以及 Rich Menu draft 驗證；列出未跑或與基線相同的失敗。未經使用者同意不合併。

本機：指定 Vitest 17/17；TypeScript（從 ui_react 執行）與 Vite 建置通過。按原樣從 repo 根目錄執行 npm --prefix 指令會在根目錄尋找設定，基線與修正版均不適用。Python 擴充測試 112 通過，另 2 項（Rich Menu 圖片位元比較、既有 Draft API alias 欄位）在固定 main 亦失敗，未改無關模組。Chromium 以隔離回應執行 3 個直接 target 與 3 個 nested liff.state 導流，舊版不跳、修正後 6/6；無 case_no 仍保留引導。未呼叫真實 LINE 或部署。

訪客 Rich Menu 沿規格 29 保留原「月嫂認證」；新月嫂相關頁可從授權入口進入但不新增訪客選單 target。匯款回報留在 LINE 提醒，不在唯讀的訂金 LIFF 增加按鈕。
