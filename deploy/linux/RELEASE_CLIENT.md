# Ubuntu 發版驗證與更新

`union-update` 只使用 Python 標準庫與系統 OpenSSL。沒有內建信任金鑰、外部服務或資料庫憑證。

首次安裝由安裝工具指定離線簽章、清單及發版檔；先驗清單原始位元組的 Ed25519 簽章，再驗檔案 SHA-256、解包路徑、版本與必要產物。磁碟上已存在的版本不覆寫。

```sh
deploy/linux/bin/union-update verify \
  --manifest manifest.json --signature manifest.json.sig \
  --artifact union-v1.2.0-linux-x64.tar.gz --public-key /etc/union/updater-pubkey.pem
```

可另外指定 `--prepare-dir /opt/union/releases/v1.2.0`，把已驗發版檔放到指定的新目錄，不改 `current` 或啟動服務。壓縮檔成員須從 `VERSION`、`runtime/`、`api/` 等直接開始，不可有 `./` 前綴、連結或裝置檔。

`/etc/union/updater.conf` 使用 JSON。信任公鑰、設定檔及本機執行程式必須由執行使用者管理，不可由其他使用者寫入：

| 設定 | 意義 |
| --- | --- |
| `public_key` | Ed25519 公鑰路徑 |
| `base_url` / `source_directory` | 選一：固定 HTTPS origin 或離線資料夾。兩者從 `stable/` 與 `releases/` 讀取 |
| `download_key_file` | 選填的 0600 憑證檔；HTTPS 客戶端僅向已設定 origin 傳送，不跟隨轉址 |
| `readiness_timeout_seconds` / `rollback_readiness_timeout_seconds` | 選填整數秒（1–900），預設新版 120 秒、回滾後舊版 90 秒 |
| `mode` | `auto` 或 `notify`；未設定時 `--auto` 只檢查，不做切換；`auto` 才會在每日排程安裝最新可信 stable 版本 |
| `snapshot`、`schema_gate`、`restart`、`readiness` | 四個必填本機受信任命令，為 argv 陣列，以絕對路徑起始。每個命令收到 `UNION_OLD_RELEASE` 和 `UNION_CANDIDATE_RELEASE` |
| `schema_migrate` | 選填、預設省略；標準樣板為 `["/usr/local/libexec/union-hooks/schema-migrate"]`。同樣是絕對路徑起始的本機受信任 argv，僅 update 時且快照完成後才執行 |

`snapshot` 須先完成可用快照。未啟用選填 `schema_migrate` 時，仍依 snapshot → schema_gate → restart → readiness 執行；啟用後在 snapshot 與 schema_gate 中間才增加 schema_migrate；同一輪已驗證的本機快照路徑以 `UNION_SCHEMA_SNAPSHOT` 交給受控 hook，不從過往快照任意挑選。沒有這項證據時只允許 schema 已最新的唯讀 no-op，不允許執行 DDL。若使用自訂 snapshot，啟用遷移時亦須在 root:root 0700 的 `/var/lib/union/backups` 發布本輪唯一、可驗證的新增 `pre-update-*.sql.gz`（root:root 0600 普通檔案，不得同名覆寫或重用 inode）；證據無效或不唯一即停止。不論是否啟用，`schema_gate` 始終唯讀驗證 schema，沒有可靠驗證就讓它失敗；rollback 不執行另一輪 migration。`restart` 須重啟預先配置的服務，`readiness` 須讀回實際本機服務，不可只回傳成功值。缺任一必填命令，或啟用的選填命令無效，均不允許切換。

`schema_migrate` 只有已證明向後相容的 `in_place_additive` 變更可以自動執行；不自動處理 replacement／刪除物件／縮窄或變更欄位型別／強化到舊版寫入不相容的觸發器。即使 DDL 類型看似 additive（如 1096 媒合觸發器），仍須與實際舊版程式判定相容，且前置資料不變量健檢零違規。標準 hook 僅對 snapshot 涵蓋的本機 `union_db` 執行；專用憑證檔 `/etc/union/migration.env`（普通檔案、root:root、0600）優先，不存在才使用 `union.env`，不自動擴大應用帳號權限。systemd-run 隔離遷移服務的執行上限為 120 秒，外層等待上限 140 秒，完整快照驗證另有 45 秒上限。只有配置有效遷移 hook 的管理介面更新操作增加這 185 秒等待額度（1200 → 1385 秒），原有未啟用行為不變。安裝樣板不等於啟用此功能；由操作員明確配置。

遷移拒絕、錯誤或逾時會以 `schema_migrate_failed` 停止切換，保留舊版指標，不呼叫 restart。不得把此結果理解成已提交的 MySQL DDL 自動回滾：該版本仍須人工核對資料庫、遷移紀錄及快照，破壞性或不明變更必須依受控人工維護流程。

管理員可在「系統版本與更新檢查」選擇更新模式並儲存每日排程。既有 notify 設定與新裝預設不變；切換到 auto 會先檢查可信來源與必要 hooks，不直接安裝，也不會自動啟用 schema_migrate。

`update --check` 只讀已簽清單，不下載壓縮檔。指定 `--version` 只接受清單內該版本；不根據版本字串猜下載路徑。變更版本使用排他鎖；重啟 hook 在 30 秒內返回；其後新版預設最多探測 120 秒。失敗時恢復舊指標、重新啟動，舊服務預設另輪詢最多 90 秒。失敗版本保留供檢查，不自動覆寫或清理。作業系統強制終止或斷電時仍需確認實際指標和服務；本工具未提供跨程序的停電復原。

標準 hooks 的設定、舊 updater 過渡及正式維運見 [Ubuntu 維運備忘](UBUNTU_OPS.md)。

已驗範圍是合成發版檔及本機受控命令。R2、正式公鑰、真的資料庫快照與 systemd 服務狀態須各自配置及驗收。

## 登記 Redis ACL 發版前檢查

更新前，新版 `union-update` 比對已驗簽候選版的 ACL 樣板與本機
`/etc/redis/union-registration-users.acl`，使用現有秘密驗證兩個身分，
並用管理端實際呼叫 `TIME` 與 `ZRANGE staff_application:processing 0 0`。
空清單是正常回應。若 ACL 不同或執行中的 Redis 尚未接受規則，更新會在
備份 hooks 或切換版本前停止，不修改 ACL、Redis 內容或版本指標。

從尚未含此檢查的版本升級時，不可直接呼叫舊版 `unionctl update`；
它會執行目前版本的 updater。操作員須先使用已安裝的可信 `union-update verify`，
以固定的離線信任公鑰驗證候選版 manifest、簽章與成品，使用
`--prepare-dir` 解到受控私有目錄下、名稱為候選版本的新目錄（不要解到正式 releases
目錄）。然後由同一位有權限的操作員直接執行該已驗簽候選版的
`runtime/bin/python3 deploy/linux/bin/union-update update`（兩個路徑都指向已驗簽
的候選目錄）。正式 updater 仍會驗證實際下載的發版內容。過渡期間先停用舊 updater
的自動排程，確認新版本生效後再由操作員恢復。

若檢查拒絕，請依已審核的運維變更程序，從已驗簽樣板以原秘密的 SHA-256
重建 ACL（只代入 `@INTAKE@`、`@ADMIN@`；不輪換、列印或傳出秘密），備份
既有 ACL，保留 `root:redis` 和 `0640`，並在維護窗口只重啟
`redis-server@registration.service`。驗證登記 Redis 成功載入規則後，再跑
上述更新；若 Redis 無法啟動，先還原備份 ACL 並重啟原服務，不切換版本。
目前沒有可安全執行 `ACL LOAD` 的專用運維身分，不應把該指令授權給
`registration-admin` 或 `registration-intake`。
