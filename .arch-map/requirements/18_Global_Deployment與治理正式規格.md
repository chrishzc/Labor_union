# Global Deployment 與治理正式規格

## 1. 文件邊界與所有權

- 狀態：`current-spec`
- Owner：Global Deployment / Runtime Governance
- 單一負責範圍：單一 Windows 主機正式部署拓樸（應用端＋本機 Docker MySQL／Redis 容器端）、React 靜態產物與本機 runtime 邊界、Windows 遠端入口與獨立換版、Release orchestration、Runtime supervision 與 30 天營運技術資料保留治理。
- 關聯引用：見 [Global 共同契約](00_Global_共同契約.md)、[Global Migration 與 Cutover](10_Global_保留資料Migration與Cutover_Subsystem.md)、[External Integration / Access Control](17_External_Integration_LINE_Access正式規格.md)、[Global Entry Point Governance](19_Global_Entry_Point_Governance.md)

本文件定義部署、發布與維運契約，不構成任何特定 production target、credential、schema mutation、provider publication 或外部寫入的執行授權。

## 2. Deployment 不變量

1. MySQL 位於 private data zone，不公開 Port 3306。
2. Public edge 只暴露必要 HTTPS endpoint；管理端預設限制於 LAN、VPN 或受控 access。
3. TLS 由受管理 edge／reverse proxy 終止，edge 到 application 的信任邊界明確。
4. 管理端唯一正式前端產物為 React（`ui_react/`）。
5. FastAPI 是唯一正式 HTTP business／integration boundary。
6. Worker 與 monitor 不持有 DB credential，只透過 authenticated Private Operations API 執行已定義 operation。
7. Production secret 不進 Git、文件、log、process argument、browser bundle 或 receipt。
8. Schema 變更必須使用 preserve-data release manifest、backup、candidate、validation、switch 與 recovery receipt。
9. Release 未通過 post-start readback 不得標示完成。
10. 部署位置變更不得改變 Domain ownership、typed API contract、transaction 或資料語意。
11. Private Operations caller 統一使用 loopback `local_shared_key` 驗證（至少 32 字元之共享金鑰並搭配 `X-Internal-Service-Name` 操作端點綁定），不得暴露至公開邊界。
12. 外部副作用只由已提交的 outbox、inbox 或 durable job 執行。
13. 技術 log 與營運觀測資料以正向 allowlist 管理，最長保留 30 天；所有業務根事實、事件與稽核證據不受本政策刪除。

## 3. 正式部署拓樸

系統採「單一 Windows 主機一體部署」架構，應用層、MySQL 8.0 容器與 Redis 7 容器全部部署在同一台工會 Windows 主機：

- **工會 Windows 主機（應用層與管理入口）**：以根目錄 `Windows管理.bat`（`scripts/launchers/manage_windows.ps1` → `supervise_local_runtime.ps1`）統一先啟動根目錄 `docker-compose.yml` 內的本機 MySQL 8.0 與 Redis 7 容器，通過唯讀 schema 檢查後啟動並監督 FastAPI、React 入口、背景 Workers、LINE Webhook 與 Cloudflare Tunnel（詳見 `scripts/launchers/WINDOWS-REMOTE.md`）。主機間程式交付使用 `scripts/package_windows_runtime.py` 產生排除秘密與 runtime 資料的來源雜湊部署包。
- **本機 Docker 容器（MySQL 8.0、Redis 7 與公開 LINE 待審隔離專區）**：透過根目錄 `docker-compose.yml` 統一編排 MySQL 8.0（`db` 服務／`mysql_db` 容器與 `mysql-data` 持久化資料卷）、Redis 7（`redis` 服務／`union_redis` 容器），以及 `registration` profile 的公開 LINE 待審專區（`registration-redis`、`registration-intake` 與 `registration-token-verifier`），所有對主機暴露之通訊埠均強制只綁定 `127.0.0.1` loopback（`3306`、`6379`、`6380`、`8080`），不對區域網路或網際網路公開。
- **本機 SQL 備份與保留資料升級**：遠端維護人員登入工會 Windows 主機後，在該主機操作 Windows 管理入口。選項 `6 備份`、`7 安全升級`、`8 復原備份` 透過 `127.0.0.1` 連線到該主機的 Docker MySQL。正式升級依[保留資料升級契約](10_Global_保留資料Migration與Cutover_Subsystem.md#42-preflightbackupschema-state-與-runner)備份來源庫、還原新副本並驗證，通過後才切換。備份由維護人員配置本機儲存目錄，並定期異地複製。復原另依[同名復原契約](10A_單機Docker_MySQL_Fresh初始化與維護復原規格.md#windows-same-name-restore)。
- **API 組成與啟動補齊**：Windows 正式部署從 `api.main:app` 啟動管理與公開 LINE 路由，並以 `api/routes/admin_setup.py` 提供首次 root 建帳。管理端啟動時會補齊缺少的 5 份基準 LINE JSON 設定，並在已有 root 帳號時自動匯入內建知識庫內容。

### 3.1 Public edge、Application zone 與 Data zone

- **Public edge**：只允許 LINE webhook（`/webhook/line`）、LIFF callback／必要 public read、最小非敏感 health 與受控 React 管理端 HTTPS origin；禁止公開 MySQL、未驗證 admin mutation、debug 檢視或以 local bypass／shared key 當 production contract。
- **Application zone**：FastAPI 負責 HTTP Q/P/A、Webhook 與 Private Operations；React 為靜態 Presentation Adapter；Worker 執行 committed outbox／LINE／durable／inbox／retention tasks；Monitor 觀測並回報 Private Operations API；Migration runner 僅於維護窗獨立執行。FastAPI lifespan 不內嵌 worker。
- **Data / Archive zone**：Production DB credential 只交給 FastAPI composition 與 migration runner；React／worker／monitor／browser 不持有 DB credential；Backup 必須通過 restore rehearsal。

## 4. React 靜態產物與標準本機 Runtime

### 4.1 React production artifact

Current source 位於 `ui_react/`。Production artifact 必須具備：immutable artifact identity 與 digest、完整檔案 manifest、`index.html` current React root marker、被 current registry 接受的 API compatibility revision，以及 health readback 證明。

### 4.2 標準本機 Runtime

標準本機 topology：FastAPI `127.0.0.1:8000`、React/Vite `127.0.0.1:5173/admin/`、runtime monitor、durable job worker、incident worker 及依設定啟用的 LINE／knowledge workers。統一採 `local_auth` profile。

Windows 開發環境可使用主機 npm 或 Docker Vite；無主機 npm 時，`supervise_local_runtime.ps1` 將 Docker Vite 發布於動態 `127.0.0.1` port 並啟動 `scripts.launchers.local_react_gateway` 轉送 `/api`、`/line-`、`/webhook` 與 Vite WebSocket。`--dry-run` 只檢查 dependencies，不啟動供 readiness 使用的程序。`--smoke-test` 則建立本次管理的程序（owned process），執行 GET-only readiness，測完只清理該批程序。

## 5. Windows 遠端入口、獨立換版與統一管理

### 5.1 遠端登入與 LINE Webhook 入口

- **遠端管理路徑**：`https://chrishzc.com/test/` 使用專用 Windows Tunnel 與受 Cloudflare Access 指定信箱 Email PIN 保護的 origin；Worker 僅轉送 `/test` 路徑，不外傳原網站 session／cookies，保留 Bearer、版本、下載與 typed status；上游維持 `Cache-Control: no-store`（僅具 manifest 驗證與版本雜湊之純 JS／CSS 靜態檔可回 `private, max-age=31536000, immutable` 並剝除內部認證標頭）。本機同時保留 `http://localhost:5173/admin/`（公開 host 拒絕 `/admin/`）。
- **Access 與本機設定隔離**：`start_windows_remote.bat --connect` 啟動與本機一致的背景工作／推播與唯讀 DB schema gate；tunnel token 只存於 ACL 限制的 ignored token-file，不進 `.env`、命令列、映像或 log；Agent 不讀取或修改 `.env`。
- **LINE Webhook 公開入口**：`https://line.chrishzc.com/webhook/line` 經同一 Windows Tunnel 獨立 hostname 精確路徑轉送至 `127.0.0.1:8000`，不套人員 Email Access、保留 LINE 簽章／inbox／去重契約，catch-all 拒絕該 hostname 下所有非 `/webhook/line` 路徑。

### 5.2 前端獨立換版（`--update-frontend`）

- `start_windows_remote.bat --update-frontend` 先於隔離目錄建置並通過 manifest validator 後，透過 run-bound 本機控制檔提交重啟請求，不觸發 DB gate、Redis 或 Worker 重啟，不讀寫 `.env`。
- Supervisor 嚴格核對 `role`、PID 與 native start time；建置或新版 static manifest 回讀失敗時保留／回復原 artifact，不連帶影響 API、Workers 或 Tunnel。

### 5.3 統一管理與多機切換

- `Windows管理.bat` → `scripts/launchers/manage_windows.ps1` 提供整組啟停／更新、前端更新、狀態查詢、來源部署包與依賴安裝；停止時採 run-bound 控制通道與 native PID／start-time 核對後清理，關閉選單不停止背景服務。
- 專用 Windows 主機的「2 停止全部」及 `-Action stop` 先完成受管理程序的停機。停機成功或查無受管理程序時，才處理仍在監聽 TCP 8000、5173 的程序。管理器在終止前核對 PID、native start time 和監聽狀態，並重新查詢兩個埠，回報已釋放或仍占用的 PID。受管理停機失敗時停止操作。這項清理只由明確的停止指令觸發，適用於兩個埠專供工會系統使用的主機。
- 完整啟動接受 `APP_ENV=development|production`，依序採用呼叫端程序設定、`.env`、預設 `development`。兩種模式均強制正式管理員驗證。Windows 正式模式的唯讀 schema 檢查只接受 loopback MySQL；FastAPI 驗證交付給 Windows Gateway 的前端產物，由該閘道提供 UI 與獨立換版。
- 完整更新先建置成功再停啟，保留既有設定啟用的所有背景 worker；部署包排除 `.env*`、credential、runtime data 及 ignored 檔案（managed Vite build 關閉 envDir discovery）。
- 共用網址且多台主機資料獨立時，人工確認舊機整組停止且 connector 離線後才啟新機，不同步業務資料。

## 6. Release orchestration 與觀測

### 6.1 Release 狀態流與 Preflight

```text
prepared → preflight_passed → execution_approved → backup_verified
→ candidate_validated → release_approved → switched → restart_verified → released
```

任一步驟失敗轉 `failed`；`switched` 後失敗轉 `recovery_required → recovered | escalated`。Release manifest 須記錄 release version、Git ref、artifact digest、schema release identity／digest、source／candidate DB identity、backup／restore evidence、operator、window、correlation identity、required secret 名稱（不含值）與 rollback contract。

Preflight 強制檢核 target identity、secret、DB principal、schema drift／pending migration、backup／restore tool、FastAPI/React/worker/schema compatibility 與 approval 效期；Switch 必須原子並保留 before／after readback。`switched` 只表示已切換，不等於 `released`；仍須通過 `restart_verified`。

### 6.2 Runtime supervision

分別觀測 FastAPI、React `/admin/`、Worker heartbeat／queue lag／dead letter、inbox oldest pending、MySQL connectivity／pool、public edge／TLS／signature、controlled storage 可用性與容量、backup／restore rehearsal age。Private Operations client 僅依 typed `retryable` 有上限重試；Logs 須含 correlation identity、service、release version 與 error code，嚴禁洩漏敏感內容。

#### Windows 正式程序故障復原

- 正常手動啟動且 `APP_ENV=production` 的 Windows 管理 runtime 就緒後，監督程序對意外退出的 FastAPI、靜態閘道、已啟用的 Worker、Monitor 或 Tunnel 個別復原。先確認原程序識別與程序樹可安全清理，再沿用該元件的啟動設定與就緒查核。FastAPI 重啟後需通過原健康檢查與 Private API 認證握手，才能補啟動已退出的 Worker。
- 每個元件依序等待 5、15、30 秒，最多自動重啟三次。新程序穩定運行五分鐘後重置該元件的重試次數。確認安全清理失敗或重試耗盡時，由 Windows 管理器狀態與本機日誌回報，其他元件繼續運作。
- 「停止全部」優先於等待中的重啟。前端獨立換版沿用原確認與回復流程。這項復原只在本次手動啟動成功後生效，且只處理監督程序直接管理的應用程序。Cloudflare 若由 Windows 系統服務執行，則由 Windows 管理該程序。

#### 即時監測與排錯紀錄（#459）

- API 程序在記憶體保留每個已知元件最新健康狀態、最後一次 heartbeat、最多 500 筆狀態變化、程序啟動後的請求耗時彙總，以及最近 5 分鐘 HTTP 4xx／5xx 次數。管理員從既有系統狀態及效能快照入口讀取。背景程序經 authenticated Private Operations API 回報到同一個 API 程序，並由該程序讀取即時觀測。重啟後以新 heartbeat、健康探測及請求重新累積。
- `runtime_health_status`、`runtime_health_events`、`runtime_service_heartbeats`、`line_worker_heartbeats` 停止接收新觀測。既存資料由歷史流程按原用途讀取。LINE Worker 的歷史異常待解除時，沿用同來源既存恢復證據，或查核更新且仍在有效期內的連續兩次健康觀測。佇列狀態與業務結果仍讀各自正式來源。若未來增加長期趨勢，只保留需要的彙總數字。
- API、Durable Job、LINE 投遞與 Webhook Inbox 的排錯 log 只保存 UTC 時間、服務、版本、錯誤代碼和內部工作識別。禁止寫入請求內容、原始 Webhook、附件網址、訊息全文、外部傳入的 correlation ID、權杖或例外字串。單一部署 API writer 負責輪替。API 與 Windows 閘道關閉 HTTP access log，避免保留帶能力網址的 request target。

| 目前的 log | 用途及位置 | 上限及清理 |
| --- | --- | --- |
| Runtime 排錯 | `logs/runtime-failures/runtime-failures.log` 和 `.1` 至 `.4`，查代碼與工作 ID | 單檔 2 MiB，現用和四個備份總計最多 10 MiB。滿檔時 writer 輪替並淘汰最舊備份。備份納入 `managed-logs` 的既有 30 天／容量政策。 |
| Windows runtime 管理 | `scratch/windows-remote/runtime-<run>.log`、`runtime-<run>.stderr.log`，以及 frontend-control 採用工作輸出，供本機啟動、程序退出及換版核對 | 依管理器 run 建檔。倉庫未設定固定容量，依主機管理或顯式登記的 managed-log root 清理。先核對作用中 writer。 |
| 其他受管應用程式／worker logs | `OPERATIONAL_RETENTION_LOG_ROOTS` 所列主機目錄 | 使用設置的 segment 上限、高低水位及 30 天到期政策。清理只適用已分類及關閉的檔案。 |
| Docker service 輸出 | Compose 容器日誌，從 `docker logs` 查啟動和基礎服務事件 | 由部署主機 Docker logging driver 管理。倉庫的 Compose 未固定 driver 或上限，應以實際 daemon 設定查核。 |

驗收使用正常請求、HTTP 錯誤、具工作 ID 的合成失敗及連續多筆 log。確認錯誤計數與耗時在新程序重新累積，觀測週期無 DB 寫入，錯誤碼及工作 ID 可查且敏感資料缺席。縮小測試 segment 容量後，確認超限時淘汰最舊的備份。

## 7. Operational retention 與容量治理（30 天政策）

本節由 Global `runtime-governance / operational-retention` 擁有。

- `RET-001 — 分類登記`：所有可清理來源須登記於 versioned retention registry（含 owner、store、age 欄位、刪除順序、30 天規則、容量估算與驗證）。未分類來源標為 `blocked-unclassified`，嚴禁清理。
- `RET-002 — 30 天上限`：allowlist 來源以 UTC terminal time（無 terminal lifecycle 時採 creation time）滿 30 天進入到期候選，由 maintenance worker 分批回收；仍在合法 lease／active runtime 使用中物件先完成終態再候選。
- `RET-003 — 容量壓力`：部署 target 須設定 `0 < low-water < high-water`。超過 high-water 時依 oldest-first 回收 allowlist 至 low-water；候選不足回報 `retention_capacity_unrelieved` 並告警，絕不跨入 denylist。
- `RET-004 — 初始 allowlist`：(a) application／worker active 與 rotated log segments；(b) Knowledge terminal `knowledge_answer_requests`、`knowledge_jobs`、`knowledge_answer_receipts`、`knowledge_answer_sources`；(c) terminal Knowledge index-build job、failed／stale／已被較新 READY 取代之 index metadata 與 vector artifact（active READY index 與 published catalog 不可清理）。
- `RET-005 — 永久 denylist`：member／client／staff、order／schedule／case、finance／payment／payroll、contract、客服案件、業務 event／receipt、inbox／outbox／delivery task、admin／security audit 及 archive、controlled-file object／business artifact／cleanup or reconciliation evidence、schema migration、release、backup／restore 與 incident evidence 一律永久保留。
- `RET-006 — 自動清理與對帳`：獨立 maintenance worker 每日至少執行一次，按來源分批、單一 outer UoW 與 idempotent command identity；DB 與 filesystem 無法同 transaction 時須保存可重跑 reconciliation state。
- `RET-007 — 檔案輪替與路徑安全`：active log segment 達上限先 rotate，僅操作 registry 內 canonicalized owned roots；symlink／junction、root escape、active writer 與受控業務檔案 fail closed。
- `RET-008 — 後端執行與管理端邊界`：保留 30 天自動排程清理（`run_automatic_retention_cycle`）與既有 API；管理端側欄不呈現獨立「儲存空間管理」維護頁（依 [Entry Point Governance](19_Global_Entry_Point_Governance.md) 邊界執行）。
- `RET-009 — Manual Preview／Apply`：觸發人工清理操作時限 root 管理員權限，須先以 zero-write Preview 凍結 policy revision、source、cutoff、candidate upper bounds 與 digest，Apply 帶入 multi-root preview fingerprint，任何候選或 policy 改變皆回 typed stale conflict。
- `RET-010 — Aggregate Audit`：每次清理保留非敏感 aggregate audit evidence（actor/worker、mode、policy revision、source、cutoff、counts、logical bytes、時間、outcome、correlation identity），不受 30 天政策刪除。

## 8. 人工授權邊界與驗收標準

### 8.1 高風險操作授權邊界

production deployment、schema／data migration、backup restore／target switch、provider publication、credential 操作、付費資源異動與實際 destructive cleanup，均須取得針對精確 target 的最新人工明確授權；本機測試或 rehearsal 的通過結果只作驗證證據，不構成任何執行授權。

### 8.2 驗收標準

- Allowlist 來源滿 30 天可由 worker 分批刪除，第 29 天與 active runtime state 零誤刪；高水位壓力模擬時 oldest-first 降至 low-water 或回報 `retention_capacity_unrelieved`，denylist 零變更。
- Knowledge 回饋清理依 `source → receipt → terminal job → request` 順序執行，published catalog 與 READY index 保持不變。
- Log 達上限先 rotate；path escape、active writer 與未登記 root 均 fail closed；部分失敗可重跑對帳且 aggregate evidence 不含敏感資料。
- Windows 遠端與換版驗證：無權限／anonymous 請求正確 401/拒絕、`/test` 不外傳原網站 cookie、建置失敗保留原 5173 服務與 non-frontend PIDs、部署包零 `.env*` 與秘密洩漏。
- Windows 專用埠清理。S：隔離環境中，TCP 8000、5173 的監聽程序沒有管理紀錄。T：釋放兩個專用埠。A：執行一次「2 停止全部」。R：兩個埠均回報已釋放，其餘監聽程序保留。若受管理停機失敗或程序身分變更，拒絕終止無法安全確認的程序，並回報失敗。
- Windows 程序復原。S：隔離環境中的 Windows 正式模式 runtime 已啟動。T：恢復故障 Worker，並能在等待重試時停止整組服務。A：讓單一 Worker 退出，等待恢復，再次讓它退出後於重試等待中選「停止全部」。另測同一元件持續啟動失敗。R：第一次退出後只更換該 Worker 的 PID 與啟動時間。手動停止後整組程序結束且無後續重啟。持續失敗達三次時，管理狀態與本機日誌指向需人工處理的元件。
