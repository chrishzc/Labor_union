# Ubuntu 網頁維護元件

新裝與空機還原由安裝器準備狀態目錄、systemd 單元與唯讀狀態權限。從既有版本升級時，先依原有簽章更新流程切換至含維護功能的版本，再由伺服器管理者執行：

```sh
sudo /opt/union/current/deploy/linux/install.sh --upgrade-ops
```

命令只接受目前既有安裝的 root 管理版本，不適用於任意匯出的程式碼。它安裝固定的單元及 drop-in、讀取初始狀態並啟用本機 Unix socket；不啟用排程、不啟動備份、不安裝新版。若主站目前正在執行，須在獨立的維護時段按既有流程重啟主站，才會讀入新環境與唯讀掛載設定。命令遇到同名但不同內容的本機自訂檔會拒絕覆蓋。

更新排程日後只檢查新版，不切換發版。若退回不含維護程式的舊版，網頁功能停用且 helper 呼叫失敗，不會回退成自動套用更新。應按既有 CLI 流程檢查服務，並在維護時段切回支援此元件的已簽章版本。

## Ubuntu 24.04 原生生產環境現況與發版備忘

### 目錄、服務與冷啟動

- `/opt/union/current` 指向已驗簽的 active release，包含 `runtime/bin/python3`（portable Python）及 `vendor/`。已安裝版本不覆寫；不要手改 `current` 代替受控切換。
- `/etc/union/` 保存 `union.env`、`updater.conf`、信任公鑰 `updater-pubkey.pem` 及 `secrets/`。設定以本機管理，不隨程式版本散布。
- `/usr/local/libexec/union-hooks/{snapshot,schema-gate,restart,readiness}` 是標準 hook 樣板，位於 release 樹外，安裝時為 `root:root`、`0755`。新裝與 `--upgrade-ops` 建立缺少的樣板；權限正確的既有腳本不覆寫。安裝樣板不會改 `updater.conf` 或開啟排程。
- `/var/lib/union/backups` 與 `/var/lib/union/backup-staging` 均為 root 私有目錄（`0700`）。`union-app.service` 提供 `http://127.0.0.1:8000/health`；`union-worker.service` 執行背景工作；`union-ops-helper.socket` 是受控維運入口，不對外暴露。
- v1.0.3 → v1.0.5 實機觀測：`ExecStartPre=schema-check` 約 40 秒，加上 Uvicorn 13～15 秒，冷啟動約 53～55 秒。同步重啟容易超過 hook 的 30 秒上限。標準 `restart` 只用 `systemctl restart --no-block` 排程兩個服務重啟；`readiness` 才等重啟工作結束、各服務分別 active、HTTP 確實回 200（不接受轉址或只看到其中一個 active）。新版預設等 120 秒；失敗還原舊指標後重新啟動，舊版預設最多等 90 秒。兩者每秒重試，單次探測最多 5 秒。

### 選用標準 hooks

在核對權限及保留原設定副本後，由操作員把以下欄位合併到既有 `/etc/union/updater.conf`；保留原信任公鑰及來源設定。不要在回報中貼整份設定。

```json
{
  "snapshot": ["/usr/local/libexec/union-hooks/snapshot"],
  "schema_gate": ["/usr/local/libexec/union-hooks/schema-gate"],
  "restart": ["/usr/local/libexec/union-hooks/restart"],
  "readiness": ["/usr/local/libexec/union-hooks/readiness"],
  "readiness_timeout_seconds": 120,
  "rollback_readiness_timeout_seconds": 90
}
```

- `snapshot` 使用本機 MySQL Unix socket，將交易一致的 `union_db` SQL 串流壓縮，核對 gzip 與非空後才發布 `pre-update-*.sql.gz`（`0600`）。它不再次取得 updater 正持有的 `.update.lock`，不啟動 `union-backup.service`，也不呼叫 `unionctl backup _capture`。它仍與資料庫還原互斥。維護窗口內不要並行修改 schema（`--single-transaction` 不保護 DDL）。
- 預更新快照是**未加密、僅限本機的資料庫快照**，含敏感生產資料，不得上傳或分享；不含附件、Redis 或機密檔，不可取代受管加密全備份，亦不會在回滾時自動匯入。納入本機磁碟與保留期限管理；更新前另行確認有可還原的全備份。
- `schema-gate` 用候選版 portable Python 執行 `scripts.check_runtime_database --windows-production`。沿用 app 的 systemd EnvironmentFile；不執行 migration、不把環境內容輸出。
- 從尚未支援這些修正的舊 updater 第一次跨版時，依 [發版驗證與更新](RELEASE_CLIENT.md) 先離線驗簽並解包至受控 staging，再由操作員審核／安裝候選樣板，以已驗簽候選 updater 執行更新。舊 updater 不會因為網路上有新版就自行取得新逾時或新請求標頭。候選不健康時，先依輸出核對舊版指標及健康結果；不得把「指標已復原」當成「服務已健康」。

### GitHub Actions 與 R2

- 推送 tag 只跑測試／建置，不發布到 R2。正式發布由 `release-linux.yml` 的 `workflow_dispatch`，選對 tag 並明確勾選 `publish: true`。
- `min_compatible_version` 是**允許直接升級的最低舊版**，一般發版維持 `1.0.0`。只有明確且驗證過相容性斷點才調高，不要填成這次的新版本號。
- 壓縮檔以 `--if-none-match '*'` 上傳，同一版號不可覆寫；壓縮檔成功後才發布簽章與 stable manifest。
- 如果 R2 前方有 Cloudflare，留意 Browser Integrity Check 的 403 / Error 1010。更新端固定送出產品標識 `User-Agent: union-update/1.0`，維持原有 `X-Union-Update-Key` 驗證、不跟隨轉址。以已授權的非生產請求驗收；若仍遭攔截，由站點管理員查安全事件與更新端點設定，不關閉全站防護，也不要貼請求的秘密標頭。

### 本機機密檔（只列路徑）

| 路徑 | 權限與備註 |
| --- | --- |
| `/etc/union/union.env` | `0600` |
| `/etc/union/secrets/backup.key` | `0600`；另離線安全保存，還原受管備份時需要 |
| `/etc/union/secrets/updater-download-key` | `0600`；HTTPS 來源憑證，設定只引用檔案路徑 |
