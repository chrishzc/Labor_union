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
| `mode` | `auto` 或 `notify`；未設定時 `--auto` 只查檢查結果，不做切換 |
| `snapshot`、`schema_gate`、`restart`、`readiness` | 四個本機受信任命令，為 argv 陣列，以絕對路徑起始。每個命令收到 `UNION_OLD_RELEASE` 和 `UNION_CANDIDATE_RELEASE` |

`snapshot` 須先完成可用快照，`schema_gate` 須唯讀驗證兩版本與當前 schema 相容。無可靠驗證就讓它失敗；此工具不會執行 migration 或灌回 SQL。`restart` 須重啟預先配置的服務，`readiness` 須讀回實際本機服務，不可只回傳成功值。缺任何命令時不允許切換。

`update --check` 只讀已簽清單，不下載壓縮檔。指定 `--version` 只接受清單內該版本；不根據版本字串猜下載路徑。變更版本使用排他鎖；服務重啟後最多探測 30 秒，失敗恢復舊指標並再探測舊服務。失敗版本保留供檢查，不自動覆寫或清理。作業系統強制終止或斷電時仍需確認實際指標和服務；本工具未提供跨程序的停電復原。

已驗範圍是合成發版檔及本機受控命令。R2、正式公鑰、真的資料庫快照與 systemd 服務狀態須各自配置及驗收。
