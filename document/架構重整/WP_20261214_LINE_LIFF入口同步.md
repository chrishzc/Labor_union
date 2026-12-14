# LINE LIFF 入口同步工作包

- 狀態：已核准，待實作與驗收。基準 `9ed98ec8a9c6e548f2a2941e62f18277ee6ab2f4`。
- 範圍：表單設定、Rich Menu、兩入口導流、新純 Ubuntu 安裝器。不得改動既有受眾授權、對外 LINE 發送、正式部署、現有參數安全與帳務。

| 驗收 | 舊缺口與結果 |
| --- | --- |
| 資產目錄與結構預覽 | 月嫂服務入口（訪客、月嫂）、新月嫂申請（訪客）、訂金繳費及月嫂個人網頁（客戶）各有正確獨立頁、用途及對應預覽。訂金案號及月嫂推薦授權只沿正式入口，無參數不偽造真資料。 |
| Rich Menu 草稿及手機預覽 | 排班審核僅新增對應工會受眾的後端契約；月嫂資料更新用獨立頁。訪客的兩個月嫂入口僅在現行契約許可才一起加；不得把 anomalies_center 加回前端下拉。 |
| Identity 導流 | 非市民申請、月嫂入口、新月嫂申請從舊 identity URL 也導向對應獨立頁，保留既有導流及授權責任。 |
| Ubuntu 環境變數 | `LINE_STAFF_SCHEDULE_LIFF_ID`、`LINE_STAFF_ENTRY_LIFF_ID`、`LINE_STAFF_APPLICATION_LIFF_ID` 可匯入；未設定仍可省略，不改舊必填。 |

結案要求：固定版 TypeScript／Vite、指定三支 Vitest、LIFF 入口與 Ubuntu 測試以及 Rich Menu draft 驗證；列出未跑或與基線相同的失敗。未經使用者同意不合併。
