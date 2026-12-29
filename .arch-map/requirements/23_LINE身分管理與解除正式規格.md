# LINE 身分管理與解除正式規格

## 1. 文件邊界與所有權

- 狀態：`current-spec`
- Owner：LINE Integration（Identity / Revocation / Role Scope）
- 單一負責範圍：`line_identity_role_bindings` role-scoped binding、目前選定角色狀態、綁定失敗計數、解除 saga（含 default Rich Menu 回復）與 Orders 結案自動回復月嫂選單契約。
- 關聯引用：見 [Global 共同契約](00_Global_共同契約.md)、[External Integration / Access Control](17_External_Integration_LINE_Access正式規格.md)、[Case Import 與非市民待審](17B_Case_Import與非市民Redis待審正式規格.md)、[LINE 客服與月嫂自助服務](20_LINE客服與月嫂自助服務正式規格.md)、[LINE 服務說明與選單角色](29_LINE服務說明、客服互動與選單角色正式規格.md)

## 2. Global 與 Domain 邊界

1. `line_identity_role_bindings` 與 role binding events 是 LINE User ID 與 `customer`、`staff`、`admin` subject 關係的 SSOT（由 LINE Identity application 作唯一 writer）。
2. `clients.line_user_id`、`staff.line_user_id`、`admin_users.linked_line_user_id` 僅作 owner projection，不得取代 binding root fact。
3. 解除不刪除個人、訂單、排班、客服、審核或歷史事件；只停用 binding，並在 Rich Menu 回復成功後清除 owner projection。
4. 外部 LINE API 與 MySQL 不能假設原子交易；解除採 durable saga，以同帳號的 provider 操作鎖序列化選單設定與解除。解除在交易外呼叫 LINE，並在呼叫前與保存結果前核對租約及最新工作。
5. 管理端 UI 只呼叫 Identity Binding bounded API 並顯示 typed views，不直接讀寫 binding 或 owner table。
6. 同一 LINE User ID 可同時具有 `customer` 與 `staff` 兩個 active binding，雙角色合法且不構成 conflict 或 `LINE-004`；每個 binding 以各自的 subject type/reference、version、capability 與 owner projection 獨立驗證，request context 必須明確選定角色，不得合併或反向繼承權限。只有同一 subject type 指向互斥／多個 active subject、owner projection 不一致或 replacement lineage 斷裂時才是 binding conflict。
7. 需求問卷 registration 由 Case Import 擁有，儲存與清除依 [Case Import 與非市民待審](17B_Case_Import與非市民Redis待審正式規格.md)（核准前不進 MySQL）；onboarding 是 binding projection outcome，不得直接提升角色或覆蓋其他 Domain root。

## 3. 根事實與狀態機

根事實包含 LINE User ID、subject type/reference、binding version、解除請求 ID、預期版本、操作者、原因、default menu publication/provider ID、attempt、error、requested/menu-reset/completed timestamps 與 idempotency/correlation ID。

```text
bound
  └─ request revoke → revocation_pending
                           ├─ menu reset succeeded → revoked
                           ├─ retryable failure → revocation_pending
                           └─ nonretryable failure → revocation_pending + manual entry
```

`revocation_pending` 從建立時即不是有效授權身分；owner projection 暫留 User ID，只供 saga 完成與人工追蹤。完成時先確認 default Rich Menu provider 成功，再清除 owner projection、轉為 `revoked` 並追加事件。

## 4. Role-Scoped 身分與角色選擇

### 4.1 唯一 root 與共用契約

1. LINE Identity 以 `(line_user_id, subject_type)` 為 role-scoped binding identity；`customer` 與 `staff` 可同時各有一個 active binding，同一 subject type 僅允許一個 active subject，`admin` 與 `customer`/`staff` 維持互斥。
2. 所有角色共用一套 typed Query／Preview／Apply／receipt／fresh readback，差異只由 `subject_type` 與既有 owner projection port 表達；不得依角色拆建平行 repository 或 event type。
3. 每個 role binding 擁有獨立 version、status、subject reference 與 event lineage；查詢同一 LINE User ID 必須回傳全部 role bindings。
4. 月嫂身分證明只有在唯一配對且該 staff subject 尚無其他有效 LINE binding 時，才可在同一 outer UoW 直接建立 `bound` binding 與 owner projection（不另設人工審核）；若已綁定其他 LINE 帳號則 fail closed 回 typed conflict。
5. 客戶於 `/line-bind` 核對姓名與電話後，未綁定者完成綁定，已綁定同一帳號者顯示「您已完成綁定，可直接返回 LINE 使用」。若需更換 LINE 帳號，系統拒絕直接改綁並顯示「拒絕重新綁定，請聯絡工會人員確認身分解除舊綁定。在用新帳號綁定」。原綁定保留，不新增審核申請。工會人員確認身分並完成解除舊綁定後，客戶用新 LINE 帳號走原綁定流程。
6. 工會人員用新 LINE 帳號發起工會帳號改綁，通過原有一次性 LINE 流程及工會帳號密碼驗證後，由同一交易停用原 LINE 的工會身分並綁定新 LINE，保存綁定事件及結果。操作不建立人工審核申請。驗證失敗、原綁定已變更或新 LINE 已有互斥身分時，原綁定保留，回傳對應的錯誤。

- **依角色查證**。同一 LINE 帳號可同時有客戶、月嫂身分。查整體結果時沒有單一角色狀態，不能據此判定未綁定；查某一身分時，使用該角色的綁定結果及版本，不以另一角色或名冊的 LINE ID 替代。
- **聊天室綁定入口**。月嫂從訪客圖文選單「月嫂認證」開啟身分綁定 LIFF。客戶從訪客圖文選單「預約與登記」開啟客戶綁定。退役「我是月嫂」「我要綁定月嫂」「服務登記」、私聊「綁定訂單」及其歷史別名。這些文字不建立身分流程，也不回覆綁定連結。查詢服務進度時如需綁定，只提示從「預約與登記」進入。工會帳號綁定指令及案件群組的「綁定訂單」依各自流程處理。加入好友歡迎訊息由 LINE 官方帳號設定。
- **正反驗收**。同一合成帳號先有客戶、月嫂兩個有效綁定。經辦只發起月嫂解除，再查兩個角色：月嫂顯示解除中且已不具該角色權限，客戶仍可用。選單回復確認並完成解除後，月嫂才是已解除。整體查不到單一狀態，不可把客戶或月嫂一起判為未綁定；不得以重送建立第二次解除作業。

### 4.2 生效角色與圖文選單

1. 目前選定角色由 LINE Identity 擁有，每個 LINE User ID 至多有一個 nullable `customer | staff` 狀態；它不是一般 session 或多裝置設定。
2. 單一 active 角色直接使用對應的業務權限及圖文選單。同時具有 active `customer` 與 `staff` binding 時，沿用已選定且仍有效的角色。未選定時拒絕需身分的操作，由工會人員在後台解除不再使用的綁定；需換成其他身分時，解除後依目標身分重新綁定。
3. 私聊退役「切換選單」「客戶選單」「訪客選單」「月嫂專區」「工會選單」及各組切換別名。輸入這些文字不切換選單、不寫入選定角色，也不回覆切換說明。後台 LINE 身分管理的解除及原角色綁定流程負責變更身分，完成後依現行綁定自動同步圖文選單。
4. 綁定成功須驗合法 status、非空 receipt identity 與相同 preview fingerprint。新連結優先於過期暫存，保留 15 分鐘有效期與一次性限制。
5. LIFF 綁定 Apply 的操作識別為本次產生的 UUID。原綁定交易同時保存精簡回執。若 Apply 結果不明，以已驗證的同一 LINE 身分、角色、原 flow_id 及操作識別唯讀查回。只顯示原交易回執，查無回執或查詢故障保持未確認。查詢不重開或重送綁定。瀏覽器工作階段只保留必要識別，不保存帳密、身分憑證或衍生自驗證資料的指紋。
6. 驗收以客戶、月嫂、工會三種身分各提交一次綁定。交易已提交但 Apply 回應遺失時，重開同一頁可查到原結果而不再送 Apply。不同 LINE 身分、不同角色、不同操作識別不得取得該回執。
7. 綁定與既有人工身分審核的結果顯示於原 LIFF。綁定完成由 Apply 或同一操作回執確認。回到相應的 LIFF 頁面時，唯讀 `POST /api/v1/line/identity/review/status` 以已驗證的 LINE 身分及頁面角色查本人最近一筆審核，只回傳未有申請、待審、核准、拒絕、取消或失效的狀態。查詢失敗顯示可重新查詢的提示。查詢不接受指定他人 LINE 身分，也不回傳審核原因或身分資料。綁定與審核結果均不排入 LINE Push，既有待送結果在投遞前取消。個人圖文選單同步沿用 §6.1。

| 情境（S） | 任務（T） | 操作（A） | 可觀察結果（R） |
| --- | --- | --- | --- |
| 客戶、月嫂或工會人員完成綁定，或既有本人身分審核已受理 | 查閱綁定及審核結果 | 完成綁定；使用同一 LINE 身分回到對應 LIFF 複查並模擬審核核准、拒絕與查詢故障；另用不同身分查詢 | 顯示實際綁定結果、本人狀態或查詢故障。他人結果不可見。結果顯示不建立額外 Push。 |

### 4.3 綁定失敗與人工協助

1. 每個 LINE User ID 最多保留一筆 current binding-failure streak（count 上限 2，保存 opaque fingerprint，不存 raw proof）。
2. 綁定失敗不得自動建立客服案件、escalation、hold 或告警；失敗畫面只顯示資料核對提示及「返回修改／呼叫專員」。
3. 只有使用者明確點選「呼叫專員」或在官方聊天室提出需求才由客服流程受理；綁定成功清除同 scope 失敗計數，但不刪除既有客服案件。

## 5. Commands、Queries 與 typed errors

- Queries：binding list、binding detail、revocation detail、`GET /api/v1/line/identity-bindings/replacement-candidates`（依 `subject_type` 查同角色可替換候選，排除已有 active binding 者）。
- Commands：replacement preview/apply（同 subject type 修正 subject reference）、revocation preview/apply、retry、manual complete、個人選單重新同步及停用綁定永久刪除。
- Typed errors：`line_identity_binding_not_found`、`line_identity_binding_version_conflict`、`line_identity_revocation_in_progress`、`line_identity_default_menu_not_published`、`line_identity_owner_projection_conflict`、`line_identity_menu_reset_failed`、`line_identity_manual_completion_forbidden`。

## 6. 解除交易、冪等、Retry 與 Rich Menu SSOT

1. **解除 apply**：鎖 binding，驗證 `bound` 與 expected version，建立解除 root、轉 `revocation_pending`、追加事件/audit/outbox，同交易 commit。
2. **worker 與 retry**：以解除 request ID claim，向目前設定的 LINE 帳號確認已設定 Messaging API 預設選單，再解除該使用者的個人圖文選單，讓 LINE 顯示帳號現行預設。背景服務回讀個人選單，確認已無個人選單才完成回復。timeout／429／5xx 沿既有重試機制處理。手動重試保留最新 canonical `default_menu` 發布參照，實際回復以 LINE 當前預設為準。
3. **完成與 crash replay**：provider 確認回復後鎖 request、binding 與 owner projection，清除 owner User ID、轉 `revoked` 並完成 request。未完成的 request 可重試解除個人選單；已完成的 request 只確認待辦完成。
4. **人工緊急覆寫**：限 `line.identity.binding.override` 於後端在 nonretryable／重試耗盡後填寫原因並留存 audit，不在一般管理 UI 呈現；只撤銷系統授權，後續重新發布可用 `default_menu` 時仍可再排入選單修復。
5. **Rich Menu publication SSOT**：`config/line_menu.json` 僅供 bootstrap；既有環境由 MySQL `line_configuration_current` 決定。個人同步、結案回復與解除優先使用已發布的 canonical 設定版本，由設定版本及發布 ID 依序降冪選取。新解除請求固定指向 `line_rich_menu_publication_tasks`，訪客選單的按鈕與操作依 [LINE 服務說明與選單角色 §5](29_LINE服務說明、客服互動與選單角色正式規格.md#5-四大角色圖文選單rich-menu-audiences) 維護；已由人工修改之 divergent revision 不得自動覆蓋。

### 6.1 個人圖文選單同步

- 個人選單使用同一 Messaging API channel 的憑證讀回與套用。套用回傳 400 時，可用唯讀的個人選單及選單圖片查詢區分無效使用者 ID 與圖片無法讀取。套用回傳 404 表示該 channel 查無指定選單。失敗工作保留操作階段、HTTP 狀態與 LINE request ID 供查證。

- 身分綁定與個人選單同步分別保存結果。綁定交易將切換工作寫入既有 LINE outbox，背景 worker 以 LINE 個人選單 GET 讀回預期選單 ID 後才記錄同步完成。POST 回應成功只代表 LINE 接受請求。讀回確認 LINE 端的連結，手機顯示由 LINE App 決定。個人選單 link 不使用 `X-Line-Retry-Key`。
- 首次設定後讀回。逾時、網路失敗或 5xx 結果不明時先讀回。每次重試或租約回收後先讀回，確認不符或未設定才再次 link。429、5xx、網路故障及讀回未確認可有限重試，使用 15 秒起算的指數退避與 jitter，合法 `Retry-After` 為最早重試時間。
- POST 接受後兩次個人選單 GET（最多一次短暫延遲回讀）均為 404 無個人選單，且好友狀態非 active，或連續兩次成功 link 均得到相同 404，終止工作並標記 `rich_menu_binding_user_not_reachable`。不同選單、未知 POST 結果、逾時、429 或其他暫時性錯誤不得被誤判，維持原重試及讀回契約。身分管理 query 回傳 LINE platform user 的好友狀態，無資料為 unknown。
- 新工作最多五次總嘗試，期限為 outbox 建立後十分鐘。領取租約時即持久化計入本次嘗試，租約回收與重複入列沿用原工作及上限。無效憑證、未發布選單、永久 HTTP 拒絕、次數耗盡或期限耗盡進入終止狀態並保留錯誤原因。新綁定、有效角色選擇或選單重新發布可產生新工作。最新有效 follow 同交易將尚無已驗證目標選單的已綁定使用者補派同一 outbox；不復活缺失或撤銷身分、不回捲舊事件、同一 follow 冪等、同目標進行中或已完成且讀回驗證的工作不重複派送；但已保存的 blocked→active follow 會使該事件之前的個人選單讀回證據失效，僅此情境依原事件補派一次。事件後已讀回驗證、一般 active follow 或未知前態均不重複派送。
- 同一 LINE 使用者的個人選單設定與解除在送出前檢查租約與已提交工作的順序。正常解除待回復時，較新的設定工作等待解除回復結果。較新的有效意圖可取代舊設定或舊的手動修復工作。角色選擇的工作以選擇版本識別，切回同一角色仍是新意圖。重新發布只重新套用目前生效角色的選單。LINE 已收到的在途請求沒有可用的遠端版本鎖。

## 7. Orders 結案自動回復與 Staff 退役連動

### 7.1 Staff 退役連動

Staff 退役時於同一 Staff outer UoW 透過 typed port 僅解除 `staff` role；若仍有 active `customer` role，以 revocation request ID 冪等建立 customer menu intent（不與原 role-bind intent 碰撞），否則回復 `default_menu`。

### 7.2 Orders terminal closure auto-restore

Orders 在其 lifecycle aggregate outer UoW 提交 terminal closure event／receipt 時建立對 LINE Identity 的 outbox handoff（identity 由 `case_no`、`terminal_kind` 與 Orders lifecycle version 組成）。

- LINE consumer 核對 source subject、Orders 版本與 capability：一般客戶無 staff binding（含 source subject 為 NULL 且案件 owner 未綁定 LINE）時保存 `noop_not_staff` receipt（若 owner 已有非空 LINE User ID 而 source subject 為 NULL，則屬 subject mismatch 零寫入）。
- 存在有效 staff binding 時，僅在 (1) staff binding 仍為 `active`、(2) 該 LINE User ID 所有 active client-role case 皆經 owner readback 證明 terminal、(3) source event 未處理且版本一致時，才建立一次 `staff_default_restore` menu intent／receipt；任一條件不滿足則保存對應 typed decision（`blocked_active_client_case`、`blocked_revoked_staff`、`noop_replay`）。
- 已保存 receipt 的 source 不再重複喚醒；不阻擋 [LINE 客服與月嫂自助服務 §4.4](20_LINE客服與月嫂自助服務正式規格.md#44-滿意度調查問卷) 的群組小幫手問卷 Reply 流程。

## 8. 管理 UI 與驗收標準

### 8.1 權限與操作介面

- 權限分層：`line.identity.binding.read`（查詢）、`line.identity.binding.manage`（replacement／正常解除／retry／重新同步選單／永久刪除停用綁定）、`line.identity.binding.override`（僅後端緊急覆寫）。
- 客戶與月嫂未綁定的人工提醒入口依 [通知事項契約](20_LINE客服與月嫂自助服務正式規格.md#511-通知事項分類與處理入口)；客戶的歷史案件資格由 [歷史通知接續責任分界](27_歷史訂單生命週期與服務天數帳務正式規格.md#81-歷史案件接續通知的責任分界) 擁有。這只決定是否需要提醒，不改變本人綁定、人工審核、解除或 replacement 的原資格。
- 管理端以「身分綁定／待審核／待配對」分頁呈現，一次僅掛載目前任務，依使用者點選列傳遞 `subject_type`，綁定清單不提供明細抽屜；審核不預選核准，申請受理、系統停用與選單回復完成分開呈現。
- 客戶綁定列提供「更正綁定對象」，由具管理權限人員選擇目標客戶，沿既有 replacement Preview／Apply 核對來源與目標姓名及案號後確認。人員負責核對是否同一人，不按姓名或電話自動選人或轉綁；不依取消、新案建立、歷史／重啟身分或銷帳狀態新增前置檢查。操作與 [Case Import 資料帶入建案](17B_Case_Import與非市民Redis待審正式規格.md#311-原案資料帶入與獨立操作nc-manual-0104nc-separate-01) 各自獨立。
- 客戶 replacement 沿既有版本驗證，在同一交易更換 customer binding 的 subject reference、清除原客戶投影及設定目標客戶投影，保存事件、稽核及選單工作，保留其他角色。LINE 綁定對象為客戶，不直接綁案號；不建立同角色雙重有效綁定或多案件選擇介面。未綁定者不需轉移；轉移失敗不回滾先前建立的新案。後端既有理由、權限與版本契約保留，不新增補救原因或轉換流程專用欄位。
- 綁定列表直接提供「解除綁定」與「修復訪客選單」。解除需在置中視窗核對姓名與綁定身分後確認，回復失敗才顯示修復按鈕。兩項操作皆不需填寫原因。
- 綁定清單與單筆查詢可附 LINE 顯示名稱（`line_display_name`），作為既有姓名旁的輔助資訊，不作身分證據。只讀取本次回傳的 LINE 帳號；名稱查不到時回 `null`，不影響原查詢，不寫入正式綁定或其他業務資料。
- 綁定列表分別顯示「已綁定」與該 LINE 帳號的選單同步狀態。同步工作待處理或重試時顯示「選單同步中」，LINE 讀回相符時顯示「選單已同步」，終止失敗時顯示「選單同步失敗」及原因。無讀回證據的歷史結果顯示「選單同步未確認」。
- 已綁定列提供「重新同步選單」。操作送出該列角色、綁定版本與冪等鍵。伺服器重新確認該角色目前生效且沒有進行中的解除，同一操作或已有同步工作時不重複排入。人工同步沿用個人選單 outbox，先讀回目前選單，只有不一致或未連結才套用目前發布的角色選單。受理與同步完成分開顯示。
- 已進入解除（`revocation_pending`）或已完成解除（`revoked`）的列可由具身分管理權限的人員確認後永久刪除。伺服器鎖定 LINE 帳號及選單操作，驗證所選角色、版本和更新時間。解除中的對象若仍指向該 LINE 帳號，同一交易清除該投影並取消尚未執行的選單回復，不呼叫 LINE。已完成解除的列仍需確認對象投影已清除。刪除涵蓋該角色的綁定根、綁定事件、解除請求及所屬選單工作。保留其他角色、LINE 平台帳號、業務資料與刪除稽核。已在執行的 LINE 選單操作先結束，再允許刪除。受限權限環境的停用綁定、待審核及待配對刪除均透過各自的 management 專用程序執行，與稽核及收據由同一應用層交易提交。
- 待審核與待配對清單提供逐筆確認的永久刪除。刪除依原審核或配對權限核對請求狀態與版本，保留稽核及重送收據。待審核只移除申請，保留已消耗的驗證流程與現有身分。待配對只移除登記及其衝突明細，保留客戶、表單和訂單。仍有正式案件或匯入紀錄引用的登記回傳衝突。
- 桌面待審核的審核類型篩選移除「月嫂身分驗證」。既有歷史申請仍依原契約呈現名稱及處理。

| 情境（S） | 任務（T） | 操作（A） | 可驗收結果（R） |
| --- | --- | --- | --- |
| NC-BIND-01：原客戶有有效 customer binding，目標新案客戶可接受轉移 | 轉移綁定 | 選定來源及目標，預覽後確認 | binding 指向目標客戶，舊投影清除；LINE 案件資訊取得新案，不自動取得舊客戶案件權限，其他角色保留。 |
| NC-BIND-02：預覽後 binding 版本改變，或目標已有互斥綁定 | 保護既有綁定不變量 | 確認轉移 | 沿既有驗證拒絕，不產生部分轉移，先前成功的新案保留。 |
| 客戶原 LINE 綁定仍有效 | 使用新 LINE 重新綁定 | 從新 LINE 開啟綁定頁，提交相符的姓名及電話 | 顯示 §4.1 指定提示，原綁定保留，不建立待審核申請。工會確認身分並完成解除後，新帳號可按原流程綁定。 |
| LINE 訪客準備認證月嫂或辦理服務登記 | 從圖文選單開啟對應流程 | 分別點「月嫂認證」與「預約與登記」，再輸入退役指令及含「我是月嫂」的普通句子 | 按鈕開啟對應流程。退役文字不建立身分流程或回覆綁定連結。 |
| 客戶已登記，尚未綁定 LINE | 核對客戶綁定入口 | 先在私聊輸入「綁定訂單」與舊別名，再查詢服務進度，最後點圖文選單「預約與登記」 | 私聊指令不開啟身分流程。查詢進度只提示由圖文選單進入，不發出綁定連結。點圖文選單後仍可選擇對應身分並完成原有綁定。 |
| 工會帳號已有原 LINE 綁定，新 LINE 無互斥身分 | 改綁工會帳號 | 用新 LINE 開啟綁定連結並輸入正確工會帳密 | 新 LINE 成為有效的工會身分，原 LINE 失去該身分，待審核清單不新增申請。 |
| 工會帳密錯誤、原綁定已變更或新 LINE 身分衝突 | 保護工會身分 | 嘗試送出改綁 | 原綁定保留，畫面顯示驗證失敗或衝突。 |
| 工會人員開啟任何桌面待審核類型篩選器 | 檢視現行篩選 | 打開類型選單 | 無「月嫂身分驗證」選項。若從全部查看舊資料，仍可辨識舊申請的類型。 |

### 8.2 驗收標準

1. 同一 LINE User ID 的 `customer` 與 `staff` 綁定獨立查證；同 type 衝突與 admin 互斥 fail closed。私聊輸入或重送已退役的選單切換文字，不新增角色選擇或選單同步工作。工會人員在後台解除舊身分並依需要重綁後，單一生效角色套用對應選單。
2. 解除建立後專屬 API 立即拒絕該身分；default menu 成功套用前 owner projection 不清除；成功後 binding 轉 `revoked` 且 owner projection 為 NULL。
3. 每個 LINE User ID 最多保留一筆目前的綁定失敗紀錄，失敗次數上限為 2。綁定失敗不自動開單或告警；在失敗畫面，只有使用者明確點選「呼叫專員」才建客服單。官方聊天室的人工協助入口仍依 §4.3。
4. Staff retirement 與 staff-role 解除同一 commit 提交並保留 customer role；Orders 結案自動回復嚴格驗證全部 active client case 皆 terminal，replay 回原 decision receipt。
5. 管理工作區搜尋／分頁由 server 執行，角色隔離、replace candidate 查詢零寫入，且不預選核准或於未知結果時盲目重送。
6. 以隔離替身驗證 link 200 後讀回一致／不一致、逾時已生效、429／5xx 恢復、永久錯誤、次數／期限耗盡、重啟及租約回收、舊工作晚到及 A→B→A 切換。後台同步狀態以讀回證據為準。
7. 後台可對已綁定但選單未同步的客戶單筆排入修復。重複送出只保留一筆同步工作，角色或版本已變更時拒絕操作。
8. 永久刪除接受解除中或已解除的角色。解除中仍指向該帳號的對象投影在同一交易清除，訪客選單回復不構成刪除前提。同一帳號的其他角色不受影響，重送同一確認不會再次刪除。
