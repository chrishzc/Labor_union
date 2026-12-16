# Ubuntu 維運 API 與操作介面

**範圍：[PR #612](https://github.com/chrishzc/Labor_union/pull/612)。** 以 [PR #611](https://github.com/chrishzc/Labor_union/pull/611) 合併後的版本為基礎。本 PR 不包含正式部署。

## 權限與資料流

- 保留 union-app 的低權限設定（User=union-app、ProtectSystem=strict、NoNewPrivileges=yes）。FastAPI 只能讀 root:union-app 0640 的 `/var/lib/union/ops-status/{backup,updater}-status.json`；不得直接讀寫 /etc/union、密鑰或執行 systemctl。
- Root Helper 使用受限佇列或 Unix Socket；只執行封閉型別的白名單命令，拒絕未授權、未知欄位、任意路徑或命令。提供樂觀鎖、原子寫入與排他操作；不把子程序原始輸出、密碼、私鑰或 token 放進快照、回應或日誌。
- 所有已登入的管理員都可查狀態；修改、上傳與手動觸發使用與原備份排程相同的已持久化管理員驗證，不限最高管理員。新裝與升級都安裝必要的 Helper、systemd 單元與狀態目錄。Windows 延用既有 API 與工作流程。

## 介面與執行

1. 每日備份：沿用 database-backup API，Ubuntu 導向原生 timer；顯示台北時間、保留份數、版本、最近結果及檔案／上傳狀態。支援開關、設定時間、409 衝突重載、非同步立即備份。確認畫面提示備份時服務可能短暫暫停。
2. Google Workspace 共用雲端硬碟：以既有 DRIVE_ID 驗證 drive_id/folder_id，Helper 原子寫入 backup-remote.json。驗證 Service Account JSON 並寫 root:root 0600；private_key、backup.key、update-download.key 一律 write-only，只顯示設定旗標與可公開識別（如 client_email）。測試連線採短效 drive.file token，回傳去識別結果。
3. 更新檢查：顯示目前／上一版、updater 設定／憑證狀態、timer 與最近檢查結果。維持自動排程只檢查，不自動安裝。手動檢查發現相容新版本後顯示目標卡片。保留 useUnsavedDraft 與 409 樂觀鎖。

## 手動更新（取代原「網頁不可切換」限制）

- 只有已驗證的相容目標存在，且 snapshot、schema_gate、restart、readiness 四道 hook 全部就緒，才啟用。未就緒列出缺項。送出前顯示目前版 → 目標版、預計約 1 分鐘服務中斷及失敗回滾行為；操作員須在確認視窗輸入目標版本號，前後去空白後完全相符才能送出；不要求 TOTP，登入本身的 TOTP 防重放規則不變。
- `POST /api/v1/system/ubuntu-ops/updater/apply` 僅接受 `target_version`、`expected_current_version`；舊請求若仍帶 `totp_code` 或其他多餘欄位，回 422。Helper 在排他鎖內重驗目前版、目標與四道 hook；與備份或更新互斥，衝突 409。透過獨立 oneshot 非同步執行 `unionctl update --version <已驗目標>`，不追 latest。回 202（operation_id、target_version），不等服務重啟。狀態檔記錄同一 operation_id 的 running → succeeded / rolled_back / failed、時間、目標、目前版與去識別原因。僅在實際核對版本及可用性後顯示回滾成功。
- 前端每 3–5 秒查同一操作。502／503 或暫時斷線繼續重試，總限約 3 分鐘；超時顯示狀態未知，不自行重發 apply。服務恢復且 succeeded 與 current 等於 target 才顯示成功和重新載入；rolled_back／failed 顯示原因與實際版本。

## 驗收

- [ ] 一般管理員可執行全部維護操作；未登入回 401；含舊 TOTP 欄位的 apply 回 422。缺 hook、版本過期、不同目標、並發或備份占鎖仍拒絕。
- [ ] 從實際管理端確認 202 不等待重啟；故障時同 operation_id 狀態仍可讀，回滾／中斷後讀回目前版本；不回傳祕密。
- [ ] 前端查到新版、輸錯版本不可確認、正確版本確認、502／503／斷線後收斂、超時未知、成功及失敗畫面、Windows 回歸。
- [ ] pytest、Vitest、npm run build、React artifact 打包、隔離 Ubuntu 新裝與升級。
