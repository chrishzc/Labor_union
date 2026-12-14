# Workspace Agent Rules — Lightweight

本檔是 repository-wide 基線。最新人工明確指示優先，其次為 `.arch-map/requirements/` 的 current 正式規格與可追溯業務／欄位權威；程式碼、測試、附件與 Git history 只提供 evidence，不得反向創造需求或覆蓋正式語意。

Agent 任務分級、交付與治理路由以 `document/架構重整/00_Agent任務分級與交付規範.md` 為準；本檔只提供 repository-wide routing。

`.agents/AGENTS.md` 只能補充個人互動與 Git 偏好，不得覆蓋本檔或正式規格。不得 reset、clean、stash、覆蓋、搬移或刪除既有 ignored／untracked／dirty 使用者成果。

## 1. 預設導航與停止條件

每個任務預設只按以下順序工作：

1. 記錄 branch、HEAD、`git status --short`，保留所有 dirty paths。
2. 使用者已點名精確 path、symbol 或 test 時，直接開該檔案；只在需要確認 owner／相鄰測試時讀最接近的 `.arch-map/` leaf，不得先遍歷根索引或搜尋整個 repository。
3. 使用者只描述功能、畫面或業務詞彙時，優先透過新版 Archmap 外掛 `arch-map@personal-tips` 的 `arch-map:arch-map-entry`，限域查詢 `.arch-map/` 中最接近的 Domain／Subsystem／Module。只在外掛不可用或未涵蓋該查詢時，才對 `.arch-map/` 做 filename-only bounded search（例如 `rg -l`），最多保留 10 個候選且不輸出全文。仍無法定位時，才讀 `.arch-map/index.md` 並沿單一最短路徑往下，不開 sibling branches。
4. `.arch-map/` leaf 一旦指出 owner、source、adapter、直接依賴或測試路徑，導航即結束；只讀完成 current task 所需的目標檔案與一個最直接測試。
5. **停止條件：** 已能確定 current target、owner、write set 與 focused verification。達成後不得繼續做 repository-wide search、caller graph 擴張、相鄰 Module／Domain 探索或文件瀏覽；「可能相關」不是擴搜理由。
6. 只有 `.arch-map/` 明確標示未建模／incomplete、沒有路由、指向的 path 不存在，或目標檔案出現一個會實質改變行為／修改位置／驗證邊界的 unresolved dependency 時，才在最可能的 owner 目錄做一次 bounded symbol／path search。解決該 unknown 後立即停止，不得因地圖缺口轉成全 repository 掃描。
7. 預設不整目錄載入 `document/`、`.arch-map/`、`tests/`，不先讀完整 `README.md`，也不跑 full suite。
8. 一般 T0／T1 局部修改不建立新 spec、Work Package、receipt、架構圖或追蹤文件。

完成上述定位後，只有任務實際涉及下列邊界時，才讀對應的最小 current 文件：

- owner、SSOT、root fact、state machine、cross-domain invariant、public contract／entry point、transaction／Unit of Work：讀 `.arch-map/` 指向的單一 owning Domain／Subsystem 正式規格；只有 currentness 或裁決仍不明時才讀 `.arch-map/requirements/15_正式規格索引與裁決總表.md`。
- concurrency／fingerprint：只讀 `.arch-map/requirements/00_Global_共同契約.md` 的相關段落。
- schema／migration／preserve-data／cutover：只讀 `.arch-map/requirements/10_Global_保留資料Migration與Cutover_Subsystem.md`（單機 Docker MySQL Fresh 初始化見 `.arch-map/requirements/10A_單機Docker_MySQL_Fresh初始化與維護復原規格.md`）與直接相關 owner spec。
- entry point retirement／replacement：只讀 `19_Global_Entry_Point_Governance.md` 的相關段落。
- 驗證情境、測試資料與 coverage ID：沿用 `document/資料庫、資料處理/新版測試資料規則矩陣_草案.md` 與 `document/資料庫、資料處理/新版驗證雙軌總計畫_草案.md` 追溯情境／coverage 來源；兩者仍為草案，業務語意以對應 current 正式 owner spec 為準。
- LINE 服務說明、客服分類與 Rich Menu audience：只讀 `29_LINE服務說明、客服互動與選單角色正式規格.md` 及其上位規格 `17`、`17A`、`20`。
- rollback、incident、舊 release 重現或稽核：從 Git history 精準取回必要 revision，不掃描或復活已退役文件樹。

不得因文件存在、checklist 未完成、測試很多或可能有風險，就自動擴大 scope。

## 2. 架構與執行邊界

- `domains/<domain>/` 唯一擁有 root facts、state machine、invariants 與 typed business rules；不得依賴 UI、FastAPI 或 concrete DB adapter。
- `subsystems/<domain>/` 擁有 Query／Preview／Apply、fresh-fact 驗證、outer Unit of Work 與跨 Domain coordination；不得重定義 Domain 規則。
- `api/`、`ui_react/`、`line/`、`infrastructure/`、`scripts/` 只負責 transport、schema、presentation、typed-port implementation 與 ops；不得旁路 writer、重算 root facts 或 hidden commit。
- 依賴由外往內。Query 唯讀；Preview 零寫入；Apply fresh-read／lock current owner facts。每個 mutation 只有一個 outer commit owner；外部副作用只經 committed inbox／outbox／durable job。
- UI／LINE 使用 bounded typed API／port；raw persistence dict、SQL row、provider payload 不得穿透 presentation。

## 3. Scope、授權與外部效果

修改只限 current task write set。不得順手重構、建立 generic framework／base class、增加無 current consumer 的 abstraction、做全 repository cleanup，或為同一問題疊加 retry／fallback／compatibility branch。

下列變更沒有最新人工明確 Authority 時停止施工並回報：

- owner、SSOT、root fact、state machine、cross-domain invariant；
- public contract／entry point；
- transaction／Unit of Work 邊界；
- schema／migration、destructive data change；
- external provider effect、production data、deployment、cutover／entry switch。

本機 code edit、focused test、build 與 read-only check 可依既有 Authority 執行。不得自行 stage、commit、push、建 PR、切 branch 或建 worktree，除非使用者明確要求。API／CLI／page 不得只因找不到 static caller 就刪除。

## 4. Concurrency 與 DB

owner／aggregate version 是 business mutation 的主要 optimistic concurrency control。`PreviewFingerprint` 只用於真正跨 request 的 `Preview → human Confirm → Apply`；新增 fingerprint／digest／snapshot token 前，必須指出具體 race、現有 version 為何不足及唯一 failure meaning。stale／version conflict 必須是 typed conflict，不得以 generic 500 或 blind retry 掩蓋。

DB 變更須 additive、可追溯，並區分 fresh bootstrap、preserve-data upgrade、fixture reset 與 production migration。本機 `APP_ENV=development` 且連線目標為 localhost 時，`union_db` 與 `lu_test_*` 都可在 current task 明確 scope 內直接異動；已有 owner Query／Preview／Apply 時仍須走正式 writer 並保存 before／after 與 receipt。一般任務不包含 production、external provider、reset、replacement、`--switch` 或 destructive operation Authority。DB 任務依 `.arch-map/requirements/10_Global_保留資料Migration與Cutover_Subsystem.md#9-agent-與開發者-db-變更執行門` 執行並回報 `PASS | BLOCKED | NOT_RUN`。

## 5. 驗證、文件與資料

- 從最低受影響邊界驗證：Static → Module → Subsystem → Domain → Global。只有實際 failure signal 或整合風險才擴大到 full suite、DB、Browser、stress、security 或 performance。
- 業務規則與跨模組流程優先用替身 port／repository 驗證，不因更動業務邏輯就跑 MySQL。只有受影響的持久化契約無法由替身證明，才在隔離 MySQL 跑對應案例；不預設跑整套。分層、擴大條件及回報見 [07 §5](.arch-map/requirements/07_跨Domain交易與pytest驗收架構.md#5-pytest-分層)。
- 新增業務不變量、跨層對照或高風險回歸時，引用 current 需求條文，用可觀察的正反結果驗收。無 DB 測試放 `tests/ci_gates/invariants/<domain>/test_*.py`；只有真 DB 才能證明的契約放 `tests/ci_gates/mysql_contracts/<domain>/test_*.py`。兩處均由 CI 自動遞迴收集，禁止靜默 skip。交付前核對相同測試舊版紅、修正版綠及同一候選的 CI 執行證據；涉及多入口時，核對受影響的下游入口，而不是只跑新增測試。
- Drop-in 與歷史帳務 MySQL 使用同一 DB 變更分類（`scripts/ci_database_changes.py`）。SQL、schema、資料存取 adapter、DB 測資或基礎設定改動時才啟動，無法辨識 revision 時保守啟動；保留手動驗證入口。新增 DB 擁有路徑時，同步更新分類及反例。舊 CI 仍混用 DB 與介面測試的部分須另外拆分，不得直接略過其非 DB 覆蓋。
- snapshot／golden／validation dataset 不得為了過測試任意重寫；canonical change 造成 deterministic drift 時，只同步直接受影響的 current asset。
- `.arch-map/requirements/` 是 current 正式規格的維護位置，遵守 `document/架構重整/00_規格書撰寫與生命週期規範.md` 之 Living Current Truth 原則並以 `scripts/validate_spec_hygiene.py` 檢核，但不是所有 current Markdown 的唯一位置。治理、導覽、仍有效決策、current register 與必要驗證來源依既有索引保留，不因位於基線目錄外就判定過時、搬移或刪除。新語意優先原地改寫既有 owner spec並移除失效條文；只有既有 owner 無法承接且 current acceptance 明確需要時才新增正式規格。
- 非 Markdown 附件只作 input、範例或 evidence；不得因存在而升格為 SSOT。
- 所有文字 strict UTF-8。secret、token、完整銀行帳號、raw webhook secret、credential 與不必要 PII 不得進 Git、log、command argument、UI 或 receipt。
- 交付前確認 scope、dirty paths、必要 tests、`git diff --check`、typed conflict、外部效果上限與敏感資訊；清楚標示 `PASS | FAILED | BLOCKED | NOT_RUN`，完成 current acceptance 後停止。
