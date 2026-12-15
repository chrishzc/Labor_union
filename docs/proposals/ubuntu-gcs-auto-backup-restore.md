# Ubuntu PR-A：每日備份、GCS 自動上傳與依收據復原

僅規格記錄。#602 已合併；等 #603 合併後，從最新 `main` 開始實作。 這個提交不改產品程式、設定、服務或排程。

## 每日快照與上傳
- 裝上原生 `union-backup-snapshot`，接既有 systemd 服務。用 flock 防止重疊，0700 暫存區內依序產出 canonical MySQL SQL ZIP（`validate_backup`）、受控附件快照與登記 Redis RDB。實證一致性，確實等 BGSAVE 成功且不取舊檔，不讓未受控寫入混在快照內。
- 用既有 `union-backup now`、`/etc/union/secrets/backup.key` 封裝 AES-GCM。GCS 選配沿用 `/etc/union/backup-remote.json` 的 bucket/prefix。沿用 create-only `ifGenerationMatch=0`、物件世代與 MD5/SHA 核對，原子保存既有格式可信收據（0600）。
- Service Account 只讀 root 擁有 0600 無 symlink 的 JSON，驗 RSA 私鑰與欄位，RS256 換固定 Google HTTPS 端點短效 token，不跟轉址。只用內建依賴，token 記憶體或私有即清暫存，不印任何秘密。上傳帳號僅桶級 objectCreator；還原用獨立唯讀帳號 objectViewer 或既有短效 token。
- 加 `unionctl backup run` 與 `backup schedule status|on|off|set HH:MM`，預設不開；驗密鑰／設定後才准 on，原子寫 timer drop-in。成功後才輪替本地，預設保留 14 份；不上傳成功就不刪舊檔，從不刪遠端。失敗非零，通知既有告警單元，留去識別診斷。

## 從 GCS 指定版本復原
- 與本機 `--backup-file` 互斥，使用 `--restore-receipt`、`--remote-config`，以及 `--gcs-read-sa-file`／`--gcs-read-token-file` 擇一。預覽只核對本機收據與憑證格式／權限，列 bucket/object/generation/SHA-256 與寫入範圍，不發遠端請求、不寫主機或 DB。
- 操作員明確確認後，沿 #601 fetch 取固定 generation 到私有 staging；驗大小、SHA-256、加密清單後才接入 #603 的私有 MySQL schema 預檢與還原、管理員登入、健康、自啟流程。下載、世代、摘要或密鑰錯誤在受管目標寫入前拒絕。

## 驗收
- 單元／契約：SA 權限、非 symlink、RS256、端點及轉址；完整正向與遠端失敗不輪替；手動執行、排程及預設停用；下載錯世代／摘要／密鑰與未確認零寫入。
- 乾淨隔離 Ubuntu 用實際指令與本地 HTTPS 替身，跑備份、上傳、收據、第二台還原、原帳號登入與真實重開讀回。更新 README（角色、收據異地保存、排程）。不使用宿主 Docker/Node/uv，不碰正式 GCP、回覆客戶、正式資料、合併或部署。
