# Ubuntu 網頁維護元件

新裝與空機還原由安裝器準備狀態目錄、systemd 單元與唯讀狀態權限。從既有版本升級時，先依原有簽章更新流程切換至含維護功能的版本，再由伺服器管理者執行：

```sh
sudo /opt/union/current/deploy/linux/install.sh --upgrade-ops
```

命令只接受目前既有安裝的 root 管理版本，不適用於任意匯出的程式碼。它安裝固定的單元及 drop-in、讀取初始狀態並啟用本機 Unix socket；不啟用排程、不啟動備份、不安裝新版。若主站目前正在執行，須在獨立的維護時段按既有流程重啟主站，才會讀入新環境與唯讀掛載設定。命令遇到同名但不同內容的本機自訂檔會拒絕覆蓋。

更新排程預設沿用原有只檢查模式（notify），不會擅自更改既有站點的設定。管理員可在「系統版本與更新檢查」選擇「發現新版時自動安裝」並儲存每日排程；啟用前會驗證更新來源、簽章及必要 hooks，儲存本身不安裝。啟用後每日排程以同一套驗簽、快照、schema 守門、重啟與健康檢查流程安裝 stable 通道的最新可信版本，可能短暫中斷服務，請選適合的維護時間。檢查或安裝失敗依原有規則停止或還原舊版，並顯示最近實際更新結果；「立即檢查更新」仍只檢查，手動更新入口保留。此模式不會自動配置 schema_migrate、擴大資料庫權限或改動下載憑證。若退回不含維護程式的舊版，網頁功能停用且 helper 呼叫失敗，不會回退成自動套用更新。應按既有 CLI 流程檢查服務，並在維護時段切回支援此元件的已簽章版本。

## Ubuntu 24.04 原生生產環境現況與發版備忘

### 目錄、服務與冷啟動

- `/opt/union/current` 指向已驗簽的 active release，包含 `runtime/bin/python3`（portable Python）及 `vendor/`。已安裝版本不覆寫；不要手改 `current` 代替受控切換。
- `/etc/union/` 保存 `union.env`、`updater.conf`、信任公鑰 `updater-pubkey.pem` 及 `secrets/`。設定以本機管理，不隨程式版本散布。
- `/usr/local/libexec/union-hooks/{snapshot,schema-migrate,schema-gate,restart,readiness}` 是標準 hook 樣板，位於 release 樹外，安裝時為 `root:root`、`0755`。新裝與 `--upgrade-ops` 建立缺少的樣板；權限正確的既有腳本不覆寫。安裝樣板不會改 `updater.conf` 或開啟排程。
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
- `schema-gate` 用候選版 portable Python 執行 `scripts.check_runtime_database --windows-production`。沿用 app 的 systemd EnvironmentFile，始終為唯讀最終把關，不執行 migration、不把環境內容輸出。
- `schema-migrate` **預設未啟用**。只在操作員明確於既有 `updater.conf` 新增下列選填欄位時，才在本機快照完成、`schema-gate` 之前執行；updater 須以同一輪已驗證的本機快照路徑 `UNION_SCHEMA_SNAPSHOT` 交給 hook，沒有這項證據時禁止 DDL：

  ```json
  {
    "schema_migrate": ["/usr/local/libexec/union-hooks/schema-migrate"]
  }
  ```

  不要用此片段覆蓋完整設定；新裝與 `--upgrade-ops` 只安裝缺少的樣板，不建立選填欄位或自動建立遷移帳號。未設定時原四步順序不變；已設定但命令不合法會拒絕更新，不能默默跳過。啟用後若採自訂 snapshot，亦必須在 root:root、0700 的 `/var/lib/union/backups` 中發布本輪唯一新增的、root:root 0600 普通 `pre-update-*.sql.gz`，不可同名覆寫或重用舊檔 inode；gzip／內容與來源須通過驗證。沒有合格快照或驗證結果不唯一時，禁止進入遷移。
- 受控遷移以候選版 CLI `scripts.apply_runtime_additive_schema --windows-production` 執行。只接受與實際舊版相容、可由既有 SQL 計畫證明為 `in_place_additive` 的操作，且資料庫必須是標準快照涵蓋的本機 `union_db`。新增不破壞舊程式的資料表、欄位、索引或觸發器仍須經相容性檢查；例如 1096 加強媒合檔期觸發器守門，若舊版寫入順序不相容，便不是可自動套用的變更。replacement／刪表／刪欄／縮窄或改型／無法證明相容的變更，以及歷史資料不變量（如孤兒鎖）未通過，均拒絕寫入、交由人工維護。候選版不健康時只回切程式，**不會回灌 SQL 快照**；若 MySQL 已部分提交安全 DDL，仍須由管理者核對 schema、遷移結果及備份，不可把停止更新當成資料庫已回滾。
- 建議專用 `/etc/union/migration.env`：`root:root`、`0600`、真正的普通檔案，不可為符號連結；設定 `APP_ENV=production`、本機 `DB_HOST`、`DB_DATABASE=union_db`、`DB_PORT` 及遷移專用 `DB_USER`、`DB_PASSWORD`。僅提供通過允許計畫所需的 MySQL 權限，不把遷移權限授給日常應用帳號；不把憑證內容貼到回報或命令列。專用檔案不存在才使用原本 `union.env`，檔案已存在卻權限不符則拒絕，絕不回退。原本安裝器建立的應用帳號未含一般 CREATE／ALTER 授權，因此 fallback 不保證能套用新增資料表或欄位；不得為了自動更新而自動擴大權限。
- 遷移 hook 由 systemd-run 讀取 EnvironmentFile（不以 shell source），使用 `ProtectSystem=strict`、`ProtectHome=yes`、`NoNewPrivileges=yes`；120 秒 service 執行上限、10 秒啟動、5 秒停止，外層 140 秒逾時；完整快照驗證另有 45 秒上限。僅啟用有效遷移 hook 的管理介面更新操作總等待上限從 1200 秒增加至 1385 秒，未啟用不變。既有短鎖與 DDL 執行上限仍由 CLI 控制。舊版與本輪快照路徑另以非機密 CLI 參數固定，避免 EnvironmentFile 覆蓋而誤用歷史證據。必要的遷移紀錄僅保存在 `/var/lib/union-schema-migrate`（root 私有，0700）；勿刪除此目錄當作重試或解除守門的方法。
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
| `/etc/union/migration.env` | 選填、`root:root 0600`；只含本機受控遷移專用設定，未啟用時不需建立 |
| `/etc/union/secrets/backup.key` | `0600`；另離線安全保存，還原受管備份時需要 |
| `/etc/union/secrets/updater-download-key` | `0600`；HTTPS 來源憑證，設定只引用檔案路徑 |
