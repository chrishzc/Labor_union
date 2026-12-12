# 第一批退役清理查核
固定 main `81f30ea80c17dcaa29b003ddc3f89750e21592f4`。下列記錄是開草稿前的 repo 來源查核，未執行正式服務。
- LibreOffice adapter 只有其隔離測試匯入。現行契約 wiring 使用 BrowserContractRenderer。只移除 LibreOffice 專屬 adapter、fixture 與環境範例；保留 HTML 列印、現用 PDF、已簽與歷史讀取。
- README 的 `deployment/nas/README.md` 不存在；`scripts/scripts_map.md` 仍存在並有效。只修前者，不暗示有等價 NAS 升級程序。
- 三個 React orphan 元件 `FileSettingsPage`、`StorageManagementPage`、`AlertGroupSecurity` 只有直測使用。正式規格 19 將這些 hash 導回有效預設，17A 退役 LINE 管理員告警。只移除頁面、專用樣式與孤立測試，保留退役 hash 的行為、實際檔案／管理頁、LINE FAQ 及相容 410。
- LLM 設定舊 router 未掛載；LINE 私聊 AI enqueue wrapper 僅舊測試使用。在確保正式題庫測試仍保留後，可隔離清理這兩項。Gemini adapter、金鑰 store 及 `GEMINI_MODEL` 仍接現役選配 worker，本批不刪。
- Google OIDC 套件與規格殘留須分開查 lock、安裝與認證契約；不在清理時放寬或改變認證權限。正式 API、資料庫程序、部署與本機維護都不在本批。

## 後續核對

- Caller graph 原有三個警示。服務日誌提醒的舊 API composition 與專用 MySQL adapter，以及 onboarding 的舊 schema 已無呼叫者；保留 410、稽核與既有 LINE 工作的停止規則。Registration verifier 仍由 Compose 的 Uvicorn 命令啟動，讓圖檢查認出實際入口，不加例外名單。
- 新裝驗證中不再拉 google-auth／cachecontrol。PyYAML 的直接宣告移至開發，且目前仍由 Chroma 的 runtime 依賴樹安裝，沒有承諾映像大小下降。規格 25 對照現行 17／18，僅釐清文字，不變更認證程式。
