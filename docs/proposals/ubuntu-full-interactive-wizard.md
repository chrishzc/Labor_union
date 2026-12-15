# Ubuntu PR-B：完整互動安裝與復原精靈

僅規格記錄。待 #602、#603、PR-A [#606](https://github.com/chrishzc/Labor_union/pull/606) 均已合併，再從最新 `main` 開始實作。 這個提交不改產品程式、設定、服務或排程。

## 安裝精靈
- 支援 `--wizard` 搭配 `--plan-config`／`--prepare-only`／`--apply`。既有 `--config <0600 檔>`、前檢、非互動流程和自動化測試維持相容；若已有 config 先載入，只提示缺漏，不靜默覆寫。
- 六步：站點與 LINE HTTPS origins；完整 EXTERNAL_VALUES 白名單（銀行預設 807、LINE 所有 ID／secret／token、Google Maps key）；選配 GCS bucket/prefix、產生或匯入私有備份金鑰、寫入 SA 檔、每日排程預設不開，時間預設 02:30；選配簽章更新來源 origin/通道/離線公鑰及檢查時間（須通過 `unionctl update --check` 方可啟用）；選配 #602 Tunnel（預設關閉，實列 4 條確切登記路徑，不公開 admin、MySQL、SSH，健康後另行明確啟用）；遮罩預覽、最終確認、原子寫入及下一步。
- Step 4：同步支援選填 `download_key_file`（驗證 `0600` 權限後複製到 `/etc/union/secrets/`，供私有 HTTPS 更新網域驗證使用）。
- 欄位標示必填或可留空、附格式範例、即時驗證並可重輸。敏感值只用可確認不回顯的 getpass，無法隱藏則停止；不留明文輸出、日誌或報表。遮罩預覽列實際路徑、權限、非敏感值與密鑰是否已設；`--plan-config` 零寫入。完成提示離線備份金鑰、`unionctl status` 與初始管理員驗證。

## 復原精靈
- `--wizard --restore` 選 GCS 指定收據與唯讀 SA/token，或本地已下載備份＋SHA-256。收集離線備份密鑰、原 TOTP／回執金鑰和獨立指紋，及 #603 既有私密登入必要輸入。先顯示唯讀復原計畫，只有輸入 `RESTORE union_db` 才執行；不得跳過任何 #603 或 PR-A 守門。拒絕、EOF、Ctrl+C 或前檢失敗均不寫入。

## 驗收
- 正例：完整互動、全選填略過、保留現有非互動流程、選 GCS 與本地預覽、確認後復原；檢查設定與檔案權限、stdout/stderr 無明文。
- 反例：格式錯誤可重輸、隱藏輸入失效、EOF/Ctrl+C、既有設定不覆寫、未確認復原零寫入、選填未啟用。真隔離 Ubuntu 跑精靈入口與資料還原，外部服務用替身。更新 deploy/linux/README.md 和 docs/client-reports/20261213-ubuntu-cli-installer.md，不動正式服務。
