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
| `mode` | `auto` 或 `notify`；未設定時 `--auto` 只查檢查結果，不做切換 |
| `snapshot`、`schema_gate`、`restart`、`readiness` | 四個本機受信任命令，為 argv 陣列，以絕對路徑起始。每個命令收到 `UNION_OLD_RELEASE` 和 `UNION_CANDIDATE_RELEASE` |

`snapshot` 須先完成可用快照，`schema_gate` 須唯讀驗證兩版本與當前 schema 相容。無可靠驗證就讓它失敗；此工具不會執行 migration 或灌回 SQL。`restart` 須重啟預先配置的服務，`readiness` 須讀回實際本機服務，不可只回傳成功值。缺任何命令時不允許切換。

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
