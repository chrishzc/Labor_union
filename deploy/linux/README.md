# Ubuntu 原生安裝與維運候選

此目錄提供隔離配置與首次啟動工具；既有 Windows 正式入口、資料遷移治理與 Cloudflare 設定都不變。合併程式並不代表已在 Ubuntu 主機部署。

## 安裝入口

- 不帶參數執行 `deploy/linux/install.sh` 只顯示計畫。安裝入口使用系統 `python3`，不代裝系統套件。請先確認 Ubuntu LTS 有 Python 3、MySQL **8.0** 與 Redis 7。應用服務使用包內 Python 與依賴，不需要在主機安裝 pip、Node.js 或 uv。不承接 MariaDB 或現行 Windows 資料庫，也不自動啟用公開 Tunnel。
- 可在首裝前先跑 `sudo deploy/linux/install.sh --check-host`。它與正式首裝共用主機門檻：Ubuntu LTS、磁碟、記憶體、必要指令、MySQL 版本、本機埠、專用空庫與現有發版指標。必要指令缺少時一次列出；沒有系統 Python 時由 shell 直接提示。這個模式只查本機與 MySQL Unix socket 上的唯讀資料，不寫設定、不改資料、不啟停服務。通過只代表當下的主機檢查，不等於驗簽、套件相容性或正式安裝通過。
- 用 `--prepare-only --root /tmp/<現有專用資料夾>` 查看隔離的 FHS 配置。這模式會生成測試秘密，但完全不連 MySQL、不執行 systemd、不啟用排程。相同配置可以重跑，保留已產生的秘密；同名但不同的設定不覆寫。
- `--wizard --prepare-only --root <隔離目錄>` 可互動輸入 HTTPS 網域及預覽；`--config <0600 檔案>` 可非互動提供其他外部整合欄位。使用純文字 `KEY=VALUE`；不支援 shell 注入或覆寫認證／資料庫設定。公開來源需為 HTTPS hostname。預覽只輸出設定路徑，不顯示秘密，也不打開公開網路。
- 首裝條件：支援 x86-64-v2 的 Ubuntu LTS 專用主機與空的 MySQL root Unix socket。精靈會在初始化前，用兩份套件自己的 Python 載入編譯依賴確認相容；不得佔用預定的 Redis／應用埠（Ubuntu 預裝的 Redis 預設服務若占用埠，須由操作者先確認並處理，工具不會代為停機）。準備兩個不同版號、獨立 React manifest 的已簽 release，與已離線核對的可信公鑰。以 sudo 首裝時，`--public-key` 須指向 root 擁有、群組和其他使用者都不能寫入的普通檔案（例如模式 `0644`）。不要用 SSH 複製後仍由一般使用者擁有的檔案直接驗簽。供已授權的操作員明確啟動：`sudo deploy/linux/install.sh --apply --release <current bundle dir> --previous-release <previous bundle dir> --public-key <offline trust anchor> --confirm-fresh 'INSTALL union_db'`。單一 bundle 不會繞過現行正式 artifact contract。
- 首裝先驗兩份包和 artifact，後以既有 owner 在不存在的本機 `union_db` 建 canonical schema，建同一庫範圍的非 root 應用帳號。對已存在的業務 DB 一律停止；不自動 migration、不 DROP、不接管。新程式與舊日誌不共用 Windows 路徑。若任一步出錯，保留寫入前後受控狀態供人工核對，不重新初始化。兩個版本及秘密檔位於 `/opt/union`、`/etc/union`、業務資料在 `/var/lib/union`；TOTP 和回執 HMAC 應另行離線保存，不在終端輸出值。

## 服務與維運

- 主站 FastAPI 與已驗 React 共用 `127.0.0.1:8000`。主站與登記 Redis 分開，登記使用雙 ACL；登記服務帳戶不讀主站 DB 環境，也不能向外連線。驗證 relay 仍走既有固定 LINE 驗證契約。無反向代理、Docker、Node.js 或 uv 的主機建置。預打包 runtime 路徑為 `runtime/bin/python3`，依賴位於 `vendor/`。
- `unionctl status`、`unionctl logs app -n 50`、`unionctl restart intake`。只可經本入口重啟應用服務；不經通用重啟指令停止或重啟原生 MySQL/Redis。 `unionctl config check` 不顯示內容；`unionctl config edit` 使用系統 `sudoedit`，不自動重啟。
- `unionctl update`、`rollback`、`backup` 轉交各子工具。未配置簽章更新 hooks 或異地憑證時，不假裝已完成；更新與備份 timer 預設不開。診斷包只匯出固定服務狀態，不包含原始日誌或秘密。公開端只提供待審的精確登記路徑設定；不自改原 Tunnel、SSH、OS 更新、公開部署或外部告警。一鍵復原限定專用空主機，`--restore` 不會在既有 DB 匯入。
- 隔離驗收：`python -m pytest -q tests/domains/global/subsystems/local-runtime/modules/runtime-supervision/test_ubuntu_runtime.py`。涵蓋 prefix 受控寫入、同次重跑、設定拒絕、具名日誌路由、單包不得啟動與空庫 SQL／唯讀 gate 接線。隔離測試不替代原生驗收。[#593 的 Ubuntu VM 首裝與重開機](https://github.com/chrishzc/Labor_union/pull/593)另有實跑證據，不代表 Windows 正式站或公開網域已驗。


## 發版、備份與正式啟用界線

- [發版驗證與更新](RELEASE_CLIENT.md)：CI 建立含獨立 Python、依賴與已驗 React 靜態檔的套件。PR／一般 tag 只交一次性測試公鑰的 build 證據，不是可發布成品。R2 發布須由操作者選定同名 tag、明確執行受保護的 `linux-release` 環境，先配置並保護 R2 寫入與簽章秘密、固定正式 origin 與已信任公鑰；安裝主機不信任從下載站取得的任意公鑰。成品地址不可覆寫；清單與簽章混讀時會拒絕啟用。
- Chroma 搜尋索引 worker 及 browser PDF 工具不含在此精簡包。啟動設定不開索引 worker，不變更 Windows 既有依賴或 FAQ 已發布 Reply。還需要搜尋索引或其他 server renderer 功能時，必須另驗其相容套件／入口。
- `unionctl backup now` 要提供現行工具產生的 canonical SQL ZIP、已停止寫入的受控檔案快照與已完成且通過檢查的登記 Redis RDB，並明確確認快照一致性。只加密封裝已取得的快照，不在背景自動擷取線上目錄。定時備份樣板預設不啟用；沒有可信的 `/etc/union/backup-snapshot` 就不執行。
- `unionctl backup upload --bucket BUCKET --token-file PATH FILE` 先重驗加密備份再以 create-only 向固定 GCS HTTPS 端點寫入。不跟 redirects、不刪或覆寫舊物；以寫入回覆核對物件 identity／長度／MD5。這不是雲端 SHA-256 獨立驗證；不要求老主機具有讀權。短效 token 取得／輪替與真 Bucket 權限、生命週期由部署端另配置，未啟用。
- `unionctl backup restore-plan` 驗證加密、檔案與受控的測試庫目標，不連或回復資料庫、不替換儲存、不啟動 Tunnel。處理實體主機及完整未備份使用者可用性仍須完成離線演練；正式資料庫異動沿既有保留資料升級／驗證／切換流程。
- 主站與 worker 使用獨立非登入系統身分，只把內部 API 憑證交給 worker，不讀資料庫或 TOTP 密鑰。設定先限制 loopback，公開入口模板仍待正式驗證與啟用。服務重啟設限、容量上限是防失效，不是對低規格主機的容量保證。現機停電自啟（BIOS）與外部告警未代為更改。

## 遠端備份取回與復原進度

### Google Workspace 共用雲端硬碟

以下命令只上傳已驗證的加密 `.backup`，不傳原始附件資料夾或密鑰。目的地是 Workspace **共用雲端硬碟**內的私人備份資料夾，不是個人「我的雲端硬碟」。例如 `/etc/union/backup-drive.json`：

```json
{"provider":"gdrive","drive_id":"Shared_Drive_ID","folder_id":"Private_Backup_Folder_ID"}
```

設定檔須為執行者持有且其他群組／帳號不可寫入；只允許這三欄，不放憑證或 URL，不與 `--bucket`／`--prefix` 混用。既有 GCS `{"bucket":"...","prefix":"..."}` 格式維持相容。

- 上傳身分使用 **Contributor**，可新增檔案但不可刪除；Drive 的角色本身仍可編輯部分內容，這支工具只執行新增，不更新或刪除既有檔案。
- 取回身分使用 **Viewer**（唯讀，且組織管理規則須允許下載）。兩端各自提供執行者持有的 `0600` 短效 OAuth2 access token 檔，不接受服務帳號 JSON。不要把 token 或備份解密金鑰寫進收據。

```sh
sudo unionctl backup upload <archive.backup> --remote-config /etc/union/backup-drive.json \
  --key-file /etc/union/secrets/backup.key --token-file <write-token-file> > <receipt.json>
sudo unionctl backup fetch <receipt.json> --remote-config /etc/union/backup-drive.json \
  --key-file /root/recovery/backup.key --token-file <read-token-file>
```

請把收據另存於可信位置，保留原檔案 ID、大小、SHA-256。取回要求原收據的共用硬碟及資料夾吻合；下載後驗證位元組、雜湊和 AES-GCM 內部清單，不覆寫本機檔案，不自動還原。如果雲端檔案被修改，會因位元組或雜湊不符而拒絕，不會改抓其他版本。這兩個 CLI 不會設定排程或換取 token。

選用原生自動備份時，把相同的 Drive 目的地設定存於 `/etc/union/backup-remote.json`，將公司允許的獨立上傳服務帳號 JSON 放在 root 持有的 `0600` `/etc/union/secrets/gdrive-backup-sa.json`。這是 `backup run`／timer 內部的短效換 token 憑證，不是 `backup upload --token-file` 的輸入。授予專用共用硬碟的 Contributor，不做全網域委派；只要求 `drive.file` scope。共用硬碟政策或資料夾未放行時，先用手動 `sudo unionctl backup run` 驗證，不擴大 scope。設定與憑證需配對，不可與 GCS 上傳憑證同時存在。手動備份、GCS 相容性及本機保留原則不變：`sudo unionctl backup schedule set 02:30` 設時間，`sudo unionctl backup schedule on` 明確開啟，遠端失敗不清理舊本機備份、不刪雲端檔。

在空的新主機上，原生安裝器 `--restore --restore-receipt <receipt.json> --remote-config <backup-drive.json> --gdrive-read-token-file <viewer-token-file>` 先列出唯讀計畫。另備妥下節的簽章發版、原金鑰與最高管理員私有密碼檔。只有輸入 `--confirm-restore 'RESTORE union_db'` 才下載指定 Drive 檔案，核對通過才進入同一套私有 MySQL 相容驗證與空機還原；不會自動套用到已有資料的主機。

### Google Cloud Storage（GCS）相容路徑

- 可把 GCS 的非機密設定集中在操作員持有的 JSON，例如 `{"bucket":"union-backups","prefix":"union-encrypted"}`，避免上傳與取回使用不同目的地。遠端設定檔只接受這兩欄，不存憑證、不指定其他端點。
- 上傳時用只准新增物件的短效憑證，將成功回傳的 JSON 收據存到另一個可取得的安全位置（避免主機毀損後只剩備份、找不到版本）。例如：
  `unionctl backup upload <archive> --remote-config <remote.json> --token-file <write-token> > <upload-receipt.json>`。
- 新主機可用獨立的唯讀憑證和原備份離線密鑰執行：
  `unionctl backup fetch <upload-receipt.json> --remote-config <remote.json> --token-file <read-token> --key-file <offline-key>`。
  取回收據的固定 generation，不猜「最新」、不跟轉址；比對大小、SHA-256 和加密備份內部清單後才寫入本機備份目錄，不覆寫同名檔案。
- 這一步只取回備份，**不會還原 MySQL、附件、Redis 或認證密鑰**。一鍵復原的驗收須在第二台乾淨 Ubuntu 按同一份備份復原 MySQL、附件及登記 Redis，使用獨立保管的原 TOTP／回執金鑰，驗管理頁登入與可讀資料；目標不是空庫時須在寫入前拒絕。只在還原及本機驗證通過後啟用核心服務開機自啟，並實際重開新主機，確認管理頁與資料仍可用。公開 Tunnel、開始排程和客戶通知都不是復原的一部分。

### 乾淨主機的一鍵復原

可直接從備份收據復原，不必先手動下載。將下方指令的 `--backup-file` 與
`--archive-sha256` 改為以下來源選項，其餘離線金鑰與簽章發版參數相同：

```sh
--restore-receipt /root/recovery/upload-receipt.json \
--remote-config /root/recovery/backup-remote.json \
--gcs-read-sa-file /root/recovery/gcs-read-sa.json
```

還原服務帳號只授予該 Bucket 的 `roles/storage.objectViewer`，與只持有
`roles/storage.objectCreator` 的上傳帳號分開。也可用
`--gcs-read-token-file` 取代唯讀服務帳號，兩種憑證都須由 root 持有且為 `0600`。
收據和原金鑰應異地保存，不要將存取 token 或私鑰放進指令、日誌或收據。
GCS 模式未帶確認時只檢查本機收據、設定與憑證格式／權限，列出固定 generation
及預期 SHA-256，不換 token、不連 GCS、不啟動服務。確認後才經 HTTPS 固定
generation 下載，比對檔案長度、SHA-256 與加密內容，再接同一套唯讀資料庫驗證
及正式復原；核對失敗不會寫入目標。

若選擇本機來源，先按上節以可信的遠端收據取回指定備份。新主機準備兩份已驗簽發版、離線信任公鑰、原備份金鑰、原 `totp-key` 和原 `account-receipt-hmac-key`。將離線金鑰放在 root 持有的 0600 檔案，備份放在 root 持有的 0700 目錄；不要把金鑰寫進指令、備份或部署設定。回執金鑰的 SHA-256 須來自獨立保管的原值，不要拿未知來源的檔案即時計算來代替身分核對。

```sh
sudo deploy/linux/install.sh --restore \
  --backup-file /root/recovery/union-20261215T031400Z-000000000000.backup \
  --archive-sha256 '<可信備份收據的 SHA-256>' \
  --backup-key-file /root/keys/backup-passphrase \
  --totp-key-file /root/keys/totp-key \
  --receipt-hmac-key-file /root/keys/account-receipt-hmac-key \
  --receipt-hmac-sha256 '<離線保管的原金鑰 SHA-256>' \
  --release /root/releases/current --previous-release /root/releases/previous \
  --public-key /root/keys/public.pem
```

本機來源不加確認時只讀主機清冊、驗簽和驗備份，並在無 TCP 監聽的臨時 MySQL 驗證實際匯入及結構；不改目標資料庫或管理設定、不啟動服務。正式套用會重做同一關卡。核對目標後，同一指令加上 `--confirm-restore 'RESTORE union_db' --root-password-file /root/keys/root-password` 才套用。密碼檔只在套用時需要，由 root 以 0600 保存原最高管理員密碼，復原後按維運規則移除。僅接受原生 `union_db` 的 canonical 資料快照、無事件排程、可通過目前發版結構，且有可核對原 TOTP 的最高管理員。復原會建立一個新資料庫，還原受控附件及登記 Redis；不執行資料遷移、不開 Tunnel、不改排程。服務與本機管理頁就緒後，安裝精靈會用原密碼和原 TOTP 做一次本機登入並登出；通過才啟用開機自啟。完畢後用原管理員認證登入、抽核原資料並重開主機查核。

只適用空的專用 Ubuntu。若碰到舊資料、舊設定或上一次未完成的操作，工具會拒絕，原樣保留。若寫入後中斷，核對 `/var/lib/union/restore-*.json` 記錄；未出現 completed 不能視作可用。不得原地清空重跑，另用一台乾淨 Ubuntu 或由維護人員按受管復原紀錄處理。


## 安裝設定與選用公開登記入口

- 將選填的管理 HTTPS origin、LINE origin 和憑證放入私有的 `KEY=VALUE` 檔，檔案權限 0600。可執行 `./deploy/linux/install.sh --wizard --plan-config --config ./operator.env` 檢視，管理和 LINE origin 提示若留空就保留檔案設定；LINE 密鑰、token 與 Google Maps API key 只標示已設定，不顯示值。確認後用相同設定文件執行首裝。安裝器保留固定的本機綁定、認證與資料庫邊界，不接受自訂覆寫。
- 安裝不接觸 Cloudflare。設定 LINE HTTPS origin 時只產生唯讀的登記路徑預覽。`sudo unionctl tunnel plan` 列出同一 hostname、四個既有登記路徑和本機 8080 目標；管理員頁面、其他 API、健康端點、資料庫和 SSH 均未公開，未匹配一律 404。
- 如已另外取得專用的 locally-managed Tunnel、已核可 hostname/DNS、root 持有的 0600 Tunnel JSON 憑證及信任來源安裝的 `/usr/bin/cloudflared`，可在本機健康通過後執行 `sudo unionctl tunnel enable --credentials /path/to/tunnel.json --confirm 'ENABLE TUNNEL line.example.test'`。此命令只管理專用的 `union-cloudflared.service`，不修改 Cloudflare 帳戶、DNS 或其他既有連接器。程序成功啟動不代表外部已可達，請獨立驗證所核可的登記路徑。
- `sudo unionctl tunnel disable` 僅停用該專用連接器及其開機自啟，保留本機設定與其他服務，也不刪除 Cloudflare 資源或 DNS。工具不替換既有不同的憑證或服務設定；換憑證須另行安排。

### 原生備份排程

先將具 32 bytes 隨機熵的獨立備份金鑰（建議 64 個十六進位 ASCII 字元）以 root
持有、`0600` 安裝於 `/etc/union/secrets/backup.key`，另行離線保存且不放入快照。
`sudo unionctl backup run` 手動走同一個 systemd 快照服務；`unionctl backup schedule status`
查詢，`sudo unionctl backup schedule set 02:30` 設台北時間，`on` 驗證本機前置再啟用，
`off` 停用。新安裝不自動開啟。預設保存最新 14 份本機備份；需要調整時，以 root
持有的 `0600` 純文字 `/etc/union/backup-retention` 設 1–365。上傳錯誤不刪舊檔，
排程不刪任何 GCS 物件。排程以 `union-alert@union-backup.service` 留下本機錯誤事件，
不對外傳送訊息。

要啟用 GCS 上傳，同時提供 `/etc/union/backup-remote.json`（只有
`{"bucket":"example-backups","prefix":"union"}`）及 root 持有、`0600` 的
`/etc/union/secrets/gcs-backup-sa.json`。上傳帳號只在該 Bucket 配
`roles/storage.objectCreator`；另用獨立唯讀帳號 `roles/storage.objectViewer` 還原。
下載時使用對應的可信收據；請將 `backups/receipts/` 內收據另接受控、異機保存，
並與備份金鑰分開。成功收據含件名、generation、長度及 SHA-256，可固定讀取同一版。

部署邊界：只支援專用原生主機。快照停止已啟動的 app、worker、intake、verifier，
只在明確啟用備份排程或手動執行時暫停服務，當下管理 API 與登記可能短暫不可用；
設定預覽及 GCS 上傳不暫停服務。以同機 MySQL 管理 socket 的全域讀鎖阻擋其他 SQL
寫入，最後在原生登記 Redis 取得
新鮮且通過驗證的 RDB。快照階段預算 10 分鐘，超時不發布並恢復先前服務；
大型資料集請先驗證可在維護時間窗內完成。不允許其他工具修改受控業務目錄、直接寫登記 Redis，
或與備份同時直接操作 systemd；不能保證這些未受協調的外部寫入者符合跨儲存一致性。
備份後先恢復原運行的服務，再做加密、GCS 傳輸與本機輪替。
老主機不可只換應用程式版本；若尚無更新的本機 `unionctl`、systemd 單元、
簽章版 Redis ACL 與獨立 `registration-backup` 憑證，快照不得啟用。
不得用 `registration-admin` 代替；請先透過受控主機維護完成原生配置同步。


## 完整互動安裝與復原

- 先執行 `install.sh --wizard --plan-config`。可帶私有 `--config ./operator.env`，精靈只補缺漏。不選整合即可完成本機安裝。LINE／Maps 密鑰不回顯；預覽不寫資料、不連線。
- 要驗證設定而不啟服務，使用 `--wizard --prepare-only --root <隔離目錄>`。正式首裝以 `--wizard --apply --release <目前套件> --previous-release <上一版套件> --public-key <信任公鑰>` 執行，確認設定後輸入 `INSTALL union_db`。
- Workspace 自動備份使用專用 Contributor 帳號及私人資料夾；可匯入既有備份金鑰或自動產生。備份排程預設停用，只有明確選擇且通過檢查才啟用。更新來源支援 `stable` 和選填 `download_key_file`（將 root 持有的 `0600` 憑證檔複製到 `/etc/union/secrets/`，不輸出值）；須通過 `unionctl update --check` 才另行開啟更新。Cloudflare Tunnel 只預覽四條登記路徑，不公開管理端、MySQL 或 SSH。
- `install.sh --wizard --restore --release <目前套件> --previous-release <上一版套件> --public-key <信任公鑰>` 可選本機或 Workspace 共用雲端硬碟。Workspace 使用獨立 Viewer 短效 token，以收據固定檔案 ID、大小與 SHA-256。先看唯讀計畫，只有確認 `RESTORE union_db` 才下載、驗證及復原；保留原最高管理員本機登入驗證。既有 GCS 非互動參數不變。
- 離線備份 `backup.key`、`totp-key`、`account-receipt-hmac-key`、金鑰指紋及上傳收據；安裝後先以 `unionctl status` 確認服務，再驗證本機登入。

### 舊 Windows 站離線搬入（內網 SCP）

1. 正式 Ubuntu 保持空主機，只做 --check-host、準備兩份可信的簽章套件與公鑰；不要執行 --apply。安排舊站停止寫入，取得同一截點的 canonical SQL ZIP、四類業務檔案、登記 Redis RDB。保留 ZIP 原本的月份資料夾及收據，不自行改檔或庫名。
2. 在舊站用專案的 Python 環境跑以下命令。可先把 --quiesced 換成 --dry-run 檢查輸入。移交目錄必須已存在、為空且權限私有：Windows 使用只有本人、SYSTEM 和 Administrators 可存取的 NTFS ACL，Linux 用 0700。舊 .env 也必須為私有檔案。

    python scripts/windows_migration_backup.py --quiesced --mysql-backup "<月份目錄>/<canonical SQL ZIP>" --storage-root "<業務檔案目錄>" --redis-rdb "<登記 Redis 的 dump.rdb>" --old-env "<舊站私有 .env>" --handoff-dir "<空的私有移交目錄>"

   工具不連網、不讀寫資料庫、不停服務，也不改原始檔。它讀回核對加密封包與內部清單；Ubuntu 正式復原前另用 redis-check-rdb 驗證完整 RDB。它只提取原生復原支援的原 v1 TOTP／HMAC，金鑰不進封包，遇輪替或不相容格式停止。由可信來源另行記錄封包 SHA-256 及原 HMAC 金鑰指紋，別在收件端重算後當成可信原值。
3. 用已核對主機指紋的內網 SSH／SCP 搬移加密封包，例如：

    scp -o StrictHostKeyChecking=yes <archive.backup> <operator>@<LAN-host>:<private-inbox>/

   不開公開 SSH 或停用主機驗證。原 backup.key、TOTP、HMAC、原最高管理員密碼檔與可信雜湊走分開的受控管道；到 Ubuntu 後由 root 持有，使用私有檔案權限。
4. 跑 --wizard --restore，選 **2 本機檔案**，或用上文的 --backup-file 指令先跑驗證。來源可為 lu_nas…，目的固定 union_db；不改寫收據或全文取代 SQL。若舊庫相依或目標發版不相容便停止。確認後輸入 RESTORE union_db，本機核對原登入、案件與附件、登記 Redis，重開機後再切流量。
5. 舊站停寫留作回復點，別雙邊接單。新站驗收後維持既有 unionctl backup run；本離線流程不設定 GCP、Workspace、Tunnel 或更新／備份排程。


離線復原也要先核對 **Redis 持久檔格式**，不能只比主版本號。例如來源
Redis 7.4 的 RDB 格式 12，Ubuntu 24.04 內建的 Redis 7.0 無法讀取。
復原會在寫入目標前指出不相容格式；請準備相容的 Redis 套件，再用同一份
備份重試。不要修改 RDB 檔頭，也不要為了通過檢查改用空快照。

### 既有主機的執行錯誤日誌

新裝與原生還原會在 `union.env` 設定
`UNION_RUNTIME_FAILURE_LOG_DIR=/var/lib/union/logs/runtime-failures`，並建立
`union-app:union-app` 所有、模式為 `0750` 的目錄。僅更新發版內容不會改寫既有
`/etc/union/union.env`。既有主機升級後，請由管理員確認路徑無符號連結，
建立 root 所有的 `/var/lib/union/logs`（模式 `0755`）及上述日誌目錄，
在 `union.env` 加入該設定，再於維護時段重啟 `union-app.service`。
未設定時仍使用原有路徑，Windows 不需調整。

### 管理端的 Cloudflare 來源 IP（預設關閉）

內建登記 Tunnel 不公開管理端，不需要此設定。若另外有受信任的本機
`cloudflared` 轉發管理端，僅在它是唯一可將外部要求送至管理端
loopback socket 的入口、且本機可直連該 socket 的程序也都受信任時，才在
`union-app.service` 的 systemd drop-in `[Service]` 區段設定
`Environment=UNION_TRUST_CLOUDFLARED_CLIENT_IP=1`；經核准重新載入及重啟服務後生效。
設定只影響登入限流和稽核來源，不會建立 Tunnel 或公開管理端。
啟用後原生管理端 Uvicorn 不採用轉發標頭改寫 ASGI peer，登入端只從
loopback peer 接受單一合法的 `CF-Connecting-IP`；若部署不能保證入口隔離，保持關閉。

### 受控檔案復原與慢速磁碟

原生復原會在暫存 MySQL 核對受控檔案的 SHA-256 與登錄資料。
若舊包缺少 `_staging` 中繼資料，請在原主機用新版備份工具重新打包；
不可只搬正式檔案或關閉核對。來源可能有尚未移出 staging 的登錄檔案，
因此也需要原始 `payload.bin`。Windows 舊 staging 目錄會在封包內轉成目前的路徑。
慢速磁碟可在復原時選用 `--restore-mysql-timeout-seconds`，預設 1800 秒。
