# Case Import 與非市民 Redis 待審正式規格

## 1. 文件邊界與所有權

- 狀態：`current-spec`
- Owner：Case Import Domain（`domains/case_import/`、`subsystems/case_import/`）
- 單一負責範圍：多來源進件通道架構（HCM Web Upload、Client／Staff LIFF 與歷史匯入分軌）、非市民自費案件報名與 `A` 字頭配號（`NC-ENTRY-01～03`、`NC-FORM-01～02`、`NC-APPROVAL-01～02`、`NC-NUMBER-01～02`）、**核准前問卷不得進 MySQL 之專用 Redis 7 隔離持久化架構（`REG-BOUNDARY-01～06`、`REG-REDIS-01～09`、`REG-EXPIRY-01～04`、`REG-REFUND-01～03`）**、HCM 整批原子匯入與 7 項待補件欄位／四種服務方式規範、HCM 欄位警示重驗與逐欄略過（`HCM-REPAIR-01～03`）、客戶 BeClass 工作簿人工配對、`BECLASS-001／IMPORT-003` 配對決策矩陣，以及匯入完成統計／自動重查顯示邊界。
- 關聯引用：見 [Global 共同契約](00_Global_共同契約.md)、[Orders Domain](01_Orders_Domain.md)、[訂單看板、事前日期與歷史採納](01A_訂單看板與事前日期及歷史採納規格.md)、[Client Finance Domain](04_Client_Finance_Domain.md)、[Anomalies Domain](06_Anomalies_Domain.md)、[Global Migration 與 Cutover](10_Global_保留資料Migration與Cutover_Subsystem.md)、[External Integration / Access Control](17_External_Integration_LINE_Access正式規格.md)、[Contract Signing 正式規格](21_Contract_Signing_Commitment與正常驗收資料鏈正式規格.md)、[LINE 服務說明與選單角色](29_LINE服務說明、客服互動與選單角色正式規格.md)、[案件與月嫂整合名冊](33_案件與月嫂整合名冊正式規格.md)、[營運報表與統計口徑](34_營運報表與統計口徑正式規格.md)。

## 2. 多來源進件、工作簿原子性與彙整顯示

### 2.1 SSOT 與入口分流（`IMPORT-ENTRY-02`）

- Case Import 擁有 BeClass／HCM 原始 row identity、檔案摘要、正規化候選、驗證結果、accepted source→internal mapping 與 bootstrap receipt（不直接持有正式客戶、訂單、排班或帳務根事實；建案一律透過單一 outer UoW 委派各 owner）。
- **BeClass 照護欄位局部處理**。選填照護答案缺少或空白時只讓該欄留空，不阻擋其他有效資料寫入或名冊讀取；單一照護答案無效時保留該欄問題，其他有效照護欄位仍可顯示。原始題名與非空答案保留於來源，未辨識題名不得以空值覆寫其他有效欄位。必要基本欄位、來源歧義及版本檢查仍沿原驗證。
- **入口規則**：
  - **HCM**：僅限經認證後台 Web Upload（`WHOLE_WORKBOOK + archive_required`）；archive 成功若 DB 交易回滾必執行補償刪除。以非空合法 `查詢序號(案件編號)` 為唯一建案鍵：新案建立建置 policy 綁定與訂單；已存在案號同內容 exact replay、異內容 `skipped_existing` 零覆寫（唯允許對空白 `clients.email` 執行 email-only 補填）；不同案號但 `IP + 姓名` 命中既有客戶時照常建案並發非阻擋 link review 警示。
  - **Client BeClass／Staff**：現行來源透過 LIFF → owning Domain API；`Client／Staff Historical Adoption` 採 `ROW_ATOMIC_RESUMABLE + archive_required`（支援斷點續跑；同身分證＋姓名＋嚴格較新報名時間始更新歷史 Staff 純量，空值不覆蓋、`IP位址` 允許 `NULL`）。

### 2.2 匯入統計、未匯入明細與自動重查顯示契約

- **互斥統計（三類合計等於來源筆數）**：HCM、Client BeClass、Staff Historical 統一顯示「`來源筆數／成功匯入／重複略過／未匯入`」（歷史訂單則為 `成功寫入／資料已一致／未匯入`＋另列 `檔外取消`；Staff 歷史匯入依成功採納之不重複身分證累計 `成功匯入`，同人其餘成功列計 `重複略過`，保留逐列欄位合併與中斷續跑原始分類）。
- **未匯入明細（`row_issues`／`row_outcomes`）**：僅列實際未匯入項之位置（HCM 用資料序號，其餘用 Excel 列號）、案號／查號、問題欄位與去敏白話原因（禁止於匯入頁顯示成功但帶警示列、問題導覽或內嵌修正表單；Staff 明細禁洩漏身分證）。
- **Apply 超時自動重查**：HCM、Client BeClass、Staff Historical 與 Historical Order 四者 Apply 每次等待上限為 `180` 秒（協調鎖 `30` 秒）；遇等待逾時／斷線／502／504／鎖等待時每 `5` 秒依同快照與同 `idempotency_key` 背景重查（最多 `6` 次、顯示中性「匯入處理中」而不報錯），允許操作者自由切換分頁或離頁（不阻止導覽且離頁不取消已送出的 Apply，達上限改呈現「等待時間較長，尚未取得最終結果」與手動重查鈕）。

### 2.3 客戶 BeClass 工作簿的人工配對與確認匯入

- **候選範圍**。資料匯入中心的客戶 BeClass 工作簿預覽比對姓名與正規化電話，查找客戶及其 HCM 案件，以及符合下列首次匯入條件的手動新增非市民案件。姓名及電話皆精確命中，且唯一命中一筆客戶及一個可綁定案件時直接匯入。只有姓名或只有電話命中時，即使候選唯一也須透過既有連線抽屜人工確認。一筆客戶有多個案件，或命中多筆客戶而無法唯一確定案件時，將該問卷與可綁定案件列入人工配對。市民與非市民同名時沿用相同判定。姓名及電話均未命中時不得自動配對。已匯入且來源內容相同的問卷列為重複略過。不可補正的必要欄位格式錯誤、來源衝突或無可綁定案件的列保留原未匯入分類。BeClass 查詢序號識別來源問卷。報名時間、建檔時間、預計服務日期及縣市供人工核對，系統不得用日期接近程度或清單順序代為選案。
- **手動新增非市民案件的首次匯入**。資格限後台「新增非市民案件」建立的正式 `A` 案件，且同案、同客戶的 BeClass 資料列仍為建案時建立、尚未接受正式問卷的資料。符合資格時免同案號 HCM 來源，並沿用原 BeClass 資料列及案件綁定接收第一份問卷。Apply 重驗建案來源與首次匯入資格，在同一交易保存正式查詢序號、來源辨識及匯入收據。合法照護答案可補入未填欄位，並可取代可辨識的建案預設答案。既有人工補正、明確清空、建案採用的胎數及有效退款帳戶保留。空白或無效答案不覆寫既有有效值。首份問卷不改寫客戶主檔、Orders 條件、排班或帳務。
- **抽屜與左右核對**。匯入預覽顯示人工配對組數、待配對筆數及「開啟人工配對」。抽屜將直接或間接共用候選案號的問卷歸為同組，一次顯示一組，可切換組別或前往下一組待配對。切換組別或關閉抽屜保留本次預覽已建立的連線。抽屜沿用帳務核銷的左側來源、右側目標版型。左欄展開當組待配對問卷，顯示 Excel 列號、BeClass 查詢序號、姓名、遮蔽後的手機、縣市與問卷報名時間。右欄展開當組候選案件，每個案號只出現一次，並顯示姓名、遮蔽後的手機、縣市、建檔時間與預計服務日期。缺值明示「未提供」，日期時間以臺灣時間顯示。
- **連線與改配**。承辦人先點選左側問卷，再勾選右側同一位客戶的一個或多個案件。畫面為每個案件繪製連線，並在兩端顯示查詢序號與案號。已配給另一份問卷的案件顯示其配對對象且不可選。再次點選案件可解除該連線。預覽和連線操作皆為零寫入。
- **確認與套用**。每份待選問卷至少勾選一案或明確捨棄後，可點「檢查配對」核對 Excel 列號、查詢序號與各案號。確認畫面分別顯示人工配對的問卷數與套用案件數。點「確認匯入」後，Apply 重驗工作簿、同一客戶及所有已選案件的綁定資格。每案各存一筆正式來源，以「查詢序號＋綁定案號」防止重複，後續補正按案件獨立。符合首次匯入資格的手動新增非市民案件沿用原 BeClass 資料列。任一選案失效或已遭其他問卷綁定時，該問卷列整批以型別化衝突回報並須重新預覽。匯入分類按 Excel 列計數，人工綁定明細按案件列出成功的對應。結果未明時依 §2.2 以同一組已確認選案重查。
- **捨棄重複問卷**。承辦人可逐列捨棄本次預覽中待人工配對的問卷，捨棄即解除該列連線，確認前可恢復為待配對。所有人工列均完成配對或捨棄後才可確認，其他已配對與可直接匯入的列照常套用。確認畫面列出全部組別的配對及捨棄明細。Apply 僅接受待人工配對列的捨棄，禁止同列同時配對與捨棄；捨棄列不建立來源、案件綁定或補正，不刪除既有資料，收據以未匯入列及 `client_beclass_row_discarded` 原因回報。捨棄名單屬同鍵冪等命令的一部分，結果未明時沿原名單重查。
- **捨棄驗收**。S：同一客戶重複填表，待配對問卷多於可用案件，且同批其他列已完成配對或可直接匯入。T：捨棄多餘問卷並完成本批匯入。A：配對保留列，捨棄重複列，檢查全部明細後確認匯入並重播查詢。R：保留列正常匯入，捨棄列零業務寫入且明示未匯入原因，重播不重複寫入；未處理列仍阻擋確認，同列配對與捨棄及捨棄非人工列均拒絕。
- **重匯與既有資料保護**。同鍵重播、換鍵重匯，以及相同來源另存工作簿後重匯，只回讀原收據或保存匯入分類，不重新套用 Client、Orders 或 BeClass 既有資料。所有欄位的人工改值與已匯入後的明確清空均保留，原始問卷、有效補正、owner 版本及補正事件不因重匯改寫。首次配對可新增問卷來源副本；是否補填下廚需求依下列「煮食需求局部匯入」條件判定，不使已接受來源的重匯重新套用舊問卷。Web 與歷史工作簿入口均重驗案件綁定資格，不得以另一個查詢序號再綁同一案件而使原補正來源歧義。來源內容衝突沿既有拒絕條件處理，不藉重匯覆蓋既有值。
- **資料保護驗收**。S：問卷已綁定案件，客戶資料與訂單欄位已修改，BeClass 已有文字補正及明確清空。T：重新匯入原問卷並保留目前資料。A：依序以同鍵重播、不同鍵重匯、相同來源另存工作簿，以及另一查詢序號選取已綁定案件。R：前三者保留原資料與收據；另一查詢序號回報案件綁定衝突。完整客戶、訂單、原始問卷、補正狀態、補正事件與原收據均與操作前一致。
- **可補欄位局部匯入（`CLIENT-FIELD-REPAIR-01`）**。Email、縣市、退款銀行代號加分行與銀行帳號格式錯誤時，該正式來源欄位存 `NULL`，其餘合法欄位及唯一案件綁定照常匯入。銀行兩欄各自驗證。銀行代號加分行先將全形數字轉半形，再只保留 `[0-9]` 數字 並保留前導零，例如「銀行００４／分行１-２３４」正規化為 `0041234`；結果須恰為 7 碼，未取得數字或碼數不符均列為欄位問題，不補碼或截斷。銀行帳號仍為不超過 50 碼的數字文字，保留前導零，沿用空白、空格、連字號及全形數字的正規化，不得剝掉中文等非法字元後假裝合法。兩欄皆空白或只填一欄不新增匯入必填條件，退款可用性沿有效帳戶完整性判定。正規化只處理本次輸入，不自動回填已存在的來源或補正資料。查詢序號、姓名與電話比對及人工確認、案件配對、出生日期、報名時間、來源衝突與既有綁定仍沿原拒絕條件。
- **煮食需求局部匯入**。首次匯入配對時，只有同一案件恰有一筆 HCM 與一筆 BeClass 來源，且問卷答案可明確判定為是或否，才可由 Orders 既有命令補填未知的 `requires_cooking`。此處 `NULL` 視為未知，不區分是否曾被人工清空；已有 `true` 或 `false` 不覆蓋。服務資料已鎖仍可補填，不解除服務鎖、不改服務日期、時數、費用、排班或帳務。答案模糊時保留原值並進既有人工查核，不回滾 HCM 匯入。其他來源、版本、綁定及交易錯誤沿原失敗邊界。
- **成功列欄位警示證據**。同一列交易保存去敏欄位 issue code 與原查詢序號，不保存錯誤銀行原值。成功列 receipt 的 outcome 保持 `created`，以 `root_id` 與 `review_identity` 關聯來源及問題證據；計入成功匯入，不放進 `row_issues`。人工多案配對仍逐列原子，各案件成功 receipt 指向各自 accepted source 與適用的欄位警示。 既有收據保留當時的 `service_data_locked` 結果，不改寫，也不觸發自動回填。名冊與案件詳情讀回既有警示時，只有當目前 Orders 煮食需求仍未知才顯示；值成為 `true` 或 `false` 後，不再顯示該警示。此舊警示不代表現行規則禁止補填。
- **單項命中配對驗收**。S：姓名或電話只有一項命中既有 HCM 案件。T：由承辦人確認配對後匯入。A：預覽工作簿、在既有抽屜連線並確認匯入。R：預覽零寫入且不自動選案；確認後合法資料與有效綁定保存。姓名及電話皆命中且唯一時沿自動配對；兩者皆未命中時不得自動配對；來源或選案衝突不得降為單欄警示。
- **煮食需求補填驗收**。S：首次匯入配對，案件恰有一筆 HCM 與一筆 BeClass 來源，服務資料已鎖且煮食需求未知。T：依唯一問卷補填該欄。A：分別用明確的「是」與「否」確認匯入並讀回 Orders、服務鎖、排班及帳務，另以既有相反值、模糊答案及同鍵重播作對照。R：兩個正例各補入對應布林值，服務鎖、服務條件、排班及帳務不變；既有值不覆蓋，模糊答案送查核，重播不重複寫入。讀回舊收據保留原結果，不補寫歷史案件。
- **手動新增非市民首次匯入驗收**。S：後台手動新增的 `A` 案只有建案時的 BeClass 資料，另有市民案件與其同名。T：從現有工作簿入口匯入第一份需求問卷。A：預覽並確認姓名及電話唯一命中的工作簿。另以單項命中或多案候選的資料在既有抽屜選案，並試同一問卷另存重匯、第二份正式問卷及預覽後被先匯入的情況。R：唯一精確命中可直接匯入，歧義時僅套用人工確認的案件。預覽零寫入，成功後名冊可讀回第一份問卷，資料列、人工補正及受保護條件依首次匯入規則保留。同一問卷重匯不重寫，第二份正式問卷及失效選案回報既有綁定衝突。
- **結果回讀**。匯入結果沿用 §2.2 四項統計，另提供可展開的「人工綁定明細」，只列本次實際綁定成功的 Excel 列號、BeClass 查詢序號與案號。人工綁定成功屬「成功匯入」的一部分。未匯入明細與人工綁定明細各自依結果顯示，並可從結果頁選擇下一份檔案。
- **綁定失敗原因**。預覽及 Apply 能判定一個案件無法綁定時，未匯入明細區分既有問卷綁定（`client_beclass_case_already_bound`）、既有 BeClass 人工補登（`client_beclass_case_manually_registered`）與缺同案號 HCM 資料（`client_beclass_hcm_case_missing`）。其他選案失效仍使用 `case_import_candidate_stale`。原因不帶既有問卷或人工補登內容。

## 3. 非市民自費進件與專用 Redis 7 待審隔離架構

### 3.1 非市民進件與配號（`NC-ENTRY`、`NC-FORM`、`NC-APPROVAL`、`NC-NUMBER`、`NC-STAT`）

- **進件獨立性（`NC-ENTRY-01～03`）**：非市民可由 [服務閘道 §2](29_LINE服務說明、客服互動與選單角色正式規格.md#2-服務閘道gateway與登記入口規則) 的「非新竹市民 → 尚未申請」進入專屬 LINE LIFF 合併表單，經工會審核取得新 `A` 案號；亦可由承辦人依 §3.1.1 從既有案件帶入資料，透過後台手動非市民建案取得新 `A` 案號。原 HCM 報名及其審核結果保留，禁止沿用原 HCM 案號或假借補件覆活已作廢之補助案件。
- **必填與用語（`NC-FORM-01～02`）**：合併表單套用全部 HCM 必填欄位 ＋ BeClass 既有規則；統一稱「退款帳戶」供一般退款使用；送出僅存待審申請編號，經工會核准方建立正式 Client／BeClass／Order 與非市民費率綁定。一般需求調查（`/line-registration`）與非市民服務申請（`/line-non-citizen-registration`）皆於銀行帳號欄位固定備註「**請填入產婦本人銀行帳號**」，一般需求調查須必填上傳「**存摺封面**」圖片（JPG / PNG / WebP），供工會人員於審核／建檔時核對銀行帳號與分行代碼並一併歸檔至 Windows 主機受控根目錄下的存摺封面專區（實體路徑見[受控檔案正式規格 §8.2](30_Controlled_File_Storage正式規格.md#82-本機受控儲存目錄架構與檔案命名規範)）。非市民服務申請不提供「銀行存摺／存摺封面」圖片上傳控制項、預覽或上傳提示，管理端表單工作室的非市民唯讀預覽套用相同呈現規則；非市民送件不收集或上傳該圖片，Preview／Apply 不得因缺少該圖片而拒絕，核准建案亦不得要求補交。銀行帳號與分行代碼等文字欄位仍依既有規則填寫及驗證，既有圖片與正式歸檔資料依 §3.1.2、§3.2 及受控檔案規格保留；皆強制要求填選閉鎖**胎數**（`survey_details["特殊計費:胎數"]`，僅接受 `單胞胎` 或 `雙胞胎`）；非市民 LIFF 不重複渲染舊「寶寶資訊」文字欄位，亦不再向客戶索取 `LINE ID`（由客戶主動加入官方帳號並以 LIFF Token 識別；系統保留 `clients.line_id` 欄位供選填／相容）；`baby_info` 由所選胎數（`單胞胎`／`雙胞胎`）同步填入，`ProvisionalRegistration`／非市民檢核於 Preview／Apply 邊界拒絕缺漏、非「單胞胎／雙胞胎」或不一致之 `baby_info` 與「第幾胎」等其他文字，並於核准建檔時寫入 `beclass_records.survey_details` 供雙胞胎費率與整合名冊消費。
- **後台手動新案必填**。客戶姓名、連絡電話、預計服務開始日、服務天數、服務時段、胎數、電子郵件、退款銀行代號（含分行共 7 碼）及退款銀行帳號均為必填。胎數只接受單胞胎或雙胞胎；同一建案交易寫入 BeClass「特殊計費:胎數」，並以此胎數初始化客戶帳務及月嫂薪資。後台表單與建案 API 均拒絕缺漏或只有空白的值。
- **需求調查時薪**。市民與非市民 LIFF 在單胞胎及雙胞胎選項旁顯示 [Client Finance 計價政策](04_Client_Finance_Domain.md#2-核心不變量與計價規則) 的服務時薪。市民以一般市民費率為參考，區分補助內及用盡後費率。非市民顯示自費費率。
- **代購食材**。市民與非市民 LIFF 均必填，僅接受「需月嫂代購(實報實銷)」或「自行準備」，保存於 BeClass `survey_details` 的「代購食材」。後台 BeClass 可顯示及修正；歷史未填資料維持未登錄，不猜補答案。
- **訂單資訊 2 的 BeClass 欄位**。市民與非市民 LIFF 新申請均須填寫飲食習慣、蛋奶素接受意願、餐飲含酒比例、料理用油、過敏體質、特殊照護注意事項、餐點喜忌、烹煮與加熱工具、洗澡水準備、哺乳方式、胎數、服務樓層方式、停車位、服務時間內的其他寶寶、代購食材，以及另題的中藥補品接受度。文字題無內容時填「無」，複選題須至少勾一項；料理用油、烹煮與加熱工具、洗澡水準備分別提供「不適用」、「無上述設備」、「不需另外準備」。所有答案沿用原 BeClass 問卷欄位。Preview 與新申請 Apply 拒絕漏填並回傳 `registration_input_invalid`；已收件的原申請仍可依提交識別與原內容查詢或重送，核准沿用已保存的問卷。
- **照護與環境的可填答案**。透天服務僅一層樓可如實填選，無法提供停車位時可選「無（停車費另行確認）」。選擇沒有設備、不需另外準備、不適用或不接受中藥補品時，該答案與同題其他選項互斥。飲食習慣須與下廚需求一致。不需要下廚時選「不用料理/訂月餐」。
- **三節假日雙薪意願**。市民與非市民 LIFF 的「費用與同意條款」及後台手動非市民新案均提供選填欄位，記錄遇端午、中秋、除夕、初一或初二服務時的雙薪意願。可選「是」、「否」或未填。答案保存於需求調查，供名冊維護，業務語意依 [CRX-REGISTRATION-01](33_案件與月嫂整合名冊正式規格.md#52-client-profile-與-beclass-欄位及照護修正crx-account-01)。
- **非市民表單服務時段**。LIFF 與後台手動新案提供相同的生產方式及居住型態選項；服務方式方面，非市民 LIFF 僅提供「週休 1 日」與「週休 2 日」（不顯示「連續服務」），後台手動新案仍維持支援「連續服務」、「週休 1 日」與「週休 2 日」。每日服務時段提供 08:30–12:30（4 小時）、08:30–16:30（8 小時）、09:00–17:00（8 小時）、13:00–17:00（4 小時）。LIFF 表單及 Preview／Apply 僅接受這四個時段。後台手動新案及原案資料帶入可調整每日開始與結束時間，同日起訖時間差須大於或等於所選的 4 或 8 小時；多出的時間可供客戶與月嫂協調休息，不自動增加每日服務時數或扣除固定午休。服務時數與起訖時間分別保存，例如 08:00–17:00 選 8 小時時，每日服務時數仍為 8 小時。前端與手動建案 API 使用相同驗證。LIFF 依預計服務開始日、天數及休假規則推算結束日。退款帳號正規化後須有數字。
- **年度流水配號與後續對齊（`NC-NUMBER-01～02`、`NC-FLOW-01`、`NC-PAYMENT-01`）**：案號採 `A＋民國年度＋3碼流水號`，依正式建案日的臺灣時間年度自 `001` 起算。虛擬帳號依 [Client Finance 帳號規則](04_Client_Finance_Domain.md#23-非市民付款與案件類別篩選nc-fin-0106) 解析。LINE 申請在核准時正式配號。手動新案先唯讀顯示預估案號與帳號，送出時與 LINE 核准共用年度流水號，在同一建案交易內鎖定取號並跳過已使用的案號或帳號，成功後顯示實際配號。可表示的流水號用完時回報衝突。正式建案後的統計、推薦媒合、契約簽署、5 天訂金與分期計價及排班結算沿用既有 owner 流程（見 [營運報表與統計口徑 §5](34_營運報表與統計口徑正式規格.md#noncitizen-statistics-20261029)、[Client Finance §2.3](04_Client_Finance_Domain.md#23-非市民付款與案件類別篩選nc-fin-0106) 與 [Contract Signing](21_Contract_Signing_Commitment與正常驗收資料鏈正式規格.md)）。

#### 送件欄位與原申請查詢

- 非市民正式頁與表單工作室預覽依 `NC-FORM-01～02` 呈現。新非市民送件明確傳入 `registration_kind="non_citizen"`，省略 `passbook_image_id`，不選圖、不呼叫共用存摺上傳入口，也不以空字串或虛構圖片識別代替缺席欄位。銀行代號、分行代碼、帳號及其他必填資料仍須合法。
- 共用 `POST /api/v1/line/identity/registration/preview` 與 `POST /api/v1/line/identity/registration/apply` 的 request schema 及收件檢核依申請類型分流。`non_citizen` 可省略圖片欄位，兩入口均不得要求對應暫存圖；一般市民的 `subsidy` 類型維持圖片識別必填及同一已驗證 LINE 主體的暫存圖檢查。未指定類型維持既有 `subsidy` 語意，不因共用欄位可省略而放寬市民規則。非法銀行文字資料仍經原領域驗證拒絕，圖片移除不改身分、版本及同鍵重送契約。
- Preview 的 `status=ready` 僅表示可供送件。Apply 使用既有 `Idempotency-Key`。專用 Redis 保存申請內容、申請編號及待審清單索引後，才回傳收件回執。待審回執的 `status=pending`／`identity_status=pending_approval` 與 `registration_id` 表示工會可讀回同一筆待審申請，此時 `client_id`、`beclass_record_id`、`case_no` 為 null。頁面取得有效收件回執即顯示「申請已收到」、申請編號及可關閉頁面。核准、正式建案及歸檔由 §3.2 接續處理。
- Apply 結果不明時，保留當次送件資料與原識別，顯示「還不知道工會有沒有收到」並提供「確認送出結果」。同一時間只執行一次送件或查詢。按下後以同一 LINE 身分及原 `submission_id` 呼叫唯讀 `POST /api/v1/line/identity/registration/status`。有原回執即顯示該申請的實際狀態與編號。查詢成功且回 `not_received` 時，才以原識別與原內容重送 Apply。查詢故障維持未確認與重送入口，不視為未收件。若重新開頁且只剩原識別，先查原結果，確認目前未收件後才可重新填寫。問卷與憑證不寫入瀏覽器持久儲存。
- Apply 回 `409 registration_conflict` 時，頁面顯示申請衝突，只提供「查詢原申請」。以同一 LINE 身分及原 `submission_id` 查到有效回執時，顯示原申請狀態與編號。查詢回 `not_received` 時，維持衝突提示並停止送件，不再呼叫 Apply、換新識別或建立新申請。查詢失敗時仍只允許查詢。已知衝突與原識別可在同一瀏覽器工作階段重新開頁後使用，仍依此處理。
- Apply 仍須驗證 LINE 身分及請求內容。同一主體、同一識別及同內容回原申請，不覆寫或重複建件。原申請已存在時，回執可讀性不受暫存圖後續清理影響；需要首次收件才重驗圖片與目前送件條件。同鍵異內容回衝突；重新送出不使用修改後內容或另換識別。保留原收件操作，直到確認結果或由工會協助確認。
- 一般及非市民申請的收件和審核結果在 LIFF 完成頁顯示。頁面以同一 LINE 身分及原 `submission_id` 查閱最新狀態；已有有效收件回執時，可留存原隨機識別供同一裝置日後重新開頁查詢。完成頁顯示原申請編號，正式核准且有案號時才顯示正式案號。送件、核准與拒絕均不建立 LINE Push，既有待送申請通知在投遞前取消。

### 3.1.1 原案資料帶入與獨立操作（`NC-MANUAL-01～04`、`NC-SEPARATE-01`）

本節也包含下表既有的時段驗收 `NC-MANUAL-05`。

- 管理端提供「以此案資料建立非市民新案」。承辦人選定來源案，帶入該案可對應的客戶及問卷欄位至既有手動非市民新案表單，核對並補齊 §3.1 必填欄位後確認送出；缺值留待填寫，不猜補其他客戶或案件資料，不要求客戶重新填 LIFF。
- 新案沿既有手動非市民機制新增客戶、配發 A 案號、建立 BeClass 問卷及必要初始化。不改寫來源案號、身分、訂單及歷史，不搬移帳務、銷帳明細、排班或契約；不複製 `line_user_id`、binding 或其版本。退款資料沿既有受權限控制的表單處理，不進入日誌或收據。
- 正常作業由人員先取消洽談中的市民案，再建立非市民新案；歷史訂單重啟後發現身分不符時，由人員使用相同入口處理。系統不依來源案狀態、取消是否完成、歷史／重啟身分或銷帳狀態新增資格檢查，也不要求補救專用模式或原因。
- [取消訂單](01_Orders_Domain.md)、本節建案與 [LINE 綁定轉移](23_LINE身分管理與解除正式規格.md#81-權限與操作介面) 是獨立操作，由人員判斷及選擇。各入口既有權限、必填、版本及交易驗證保留；不自動串接，不新增防止漏取消、重複建案或選錯對象的流程規則，不擴充重送機制。
- 每個操作各自提交，失敗依其既有交易處理，先前成功的操作保留，由人員回讀後決定後續處理；不建立跨步驟回滾。沒有 LINE 綁定不影響建案。

| ID | S 情境與前提 | T 使用者任務 | A 可重現操作 | R 可判定結果 |
| --- | --- | --- | --- | --- |
| NC-MANUAL-01 | 洽談中的市民案 | 正常轉非市民新案 | 取消原案，帶入並補齊資料後確認 | 原案取消及歷史保留；新增客戶與 A 案，問卷及初始化符合 §3.1。 |
| NC-MANUAL-02 | 歷史案重啟後發現非市民，未銷帳且未綁定 LINE | 人工補救 | 依正式流程取消原案，再帶入建立新案 | 建立 A 案並保持未綁定，不要求客戶重填問卷。 |
| NC-MANUAL-03 | 有權限人員選到尚未取消的來源案 | 自行判斷建案 | 帶入、填妥並送出 | 不因原案未取消而拒絕，建案不改動原案狀態。 |
| NC-MANUAL-04 | 來源缺少既有必填欄位 | 補齊後建案 | 缺欄送出，再補齊送出 | 首次拒絕且零建案；補齊後成功。 |
| NC-MANUAL-05 | 後台手動新案或原案資料帶入，選定每日 8 小時且其餘必填完整 | 設定含休息空間的時段 | 依次填 08:00–17:00、08:00–16:00、08:00–15:59；另以手動 API 提交相同內容 | 前兩者可建案，起訖分別保存且每日服務時數仍為 8；第三者前後端均拒絕且零建案。同日起訖、合法時間及 4／8 小時選項限制保持。 |
| NC-SEPARATE-01 | 原案已取消 | 確認建案失敗結果 | 觸發既有建案失敗並回讀 | 原案仍取消；新案依既有交易回滾，不自動重開原案。 |

### 3.1.2 存摺圖片規則切換前的資料

切換前已送件的舊申請及已正式歸檔資料維持原處理流程。

| 資料情境 | 權威與處理規則 | 可觀察結果 |
| --- | --- | --- |
| 切換前已送件、待審申請已有暫存圖 | 依 §3.2 的既有有圖核准流程，由 Controlled File 納管，不因新表單移除圖片而刪除既有附件或要求重填。 | 核准以原申請／操作取得正式案號；圖片歸檔確認後才完成待審終態及暫存清理。若歸檔失敗，原申請可回讀已有的 SQL 回執，但不顯示核准完成。 |
| 已正式歸檔的存摺圖片 | 依[受控檔案規格 §3](30_Controlled_File_Storage正式規格.md#3-file_purpose_registry-與排除範圍)及 §8.2 保存既有 identity、版本與讀取位置；移除新非市民收集不觸發刪除、搬移或重寫。 | 具權限者仍可經受控 Query／Download 讀取原正式檔案；正式歸檔不受 Redis 問卷及暫存圖清理影響。 |

<a id="registration-storage-refund-projection"></a>

### 3.2 核准前問卷不得進 MySQL 與獨立 Redis 7 架構（`REG-BOUNDARY`、`REG-REDIS`、`REG-EXPIRY`）

<a id="registration-review-readback"></a>

- **待審清單及原申請讀回**。原審核清單以 Case Import 的 Redis 待審 Query 按 `registration_id` 分頁，只列正式收件且仍為 `pending` 的一般與非市民申請。Preview 不入列，同鍵重送只讀回原申請。`approving`、`approved`、`rejected`、`expired` 均不在待審清單內。申請轉入 `approving` 後，已開啟的原申請明細仍可憑同一 `registration_id` 查詢處理結果。明細以 `status` 區分處理中與可審核，只有 `pending` 且有原審核權限才提供核准操作。待審 Query 不可用時回傳查詢失敗，不能用空清單代替。
- **`REG-BOUNDARY-01～06`（儲存與邊界隔離）**：
  - 查到待審申請只表示收件，不表示已建正式案件。核准前待審問卷內容與完整申請候選**嚴禁寫入 MySQL 任何資料表、outbox、通知或稽核**。
  - 對外收件容器 `registration-intake` 僅持 LIFF token 驗證與專用 `registration-redis` 受限 ACL（僅可讀寫待審內容與計數器命名空間，完全不配置 MySQL 憑證、網路路徑或審核決策權限）；瀏覽器僅呼叫 bounded API。
  - 管理員以 `POST /api/v1/admin/registration-applications/{registration_id}/approve` 及目前 `expected_version` 核准原申請。MySQL 唯一 outer UoW 透過各 owning Domain writer 原子建立正式 Client／BeClass（含同步保存 `beclass_records.refund_bank_code` 與 `refund_account_no`，依 `REG-REFUND-01～03`）／Orders（含非市民建檔）與 LINE binding，並在同次交易保存原申請／操作的核准回執。SQL commit 與圖片歸檔、Redis 收尾是不同完成點，不以歸檔失敗宣稱 SQL 已回滾。
  - **有圖適用條件**：已合法收件且原待審申請含暫存圖，包含切換前已附圖的申請。SQL 提交後，透過 [Controlled File §5](30_Controlled_File_Storage正式規格.md#5-previewapplyidempotency-與-querydownload) 確認受控歸檔完成，實體定位依該規格 §8.2；僅有檔案登錄或 finalize intent 不足以清理原圖。歸檔確認後才完成 Redis `approved` 終態並清除問卷原文，再刪除暫存圖；正式歸檔仍保留。
  - **無圖適用條件**：依 §3.1 合法送件、沒有存摺圖片識別的新非市民申請。SQL 提交及原核准回執確認後，直接完成 Redis `approved` 終態與問卷清理，不建立或等待圖片歸檔結果，也沒有暫存圖刪除工作。無圖不得妨礙原申請收尾，其他儲存失敗仍依既有故障恢復處理。
  - **原申請與正式建案讀回**：承辦在非市民申請明細使用「查詢原申請處理結果」，經唯讀 `GET /api/v1/admin/registration-applications/{registration_id}` 查同一申請。SQL 已提交而收尾未完成時可回 `status=approving`、`approved=false`、原 `case_no` 與 `approved_at_utc`，不回問卷欄位；案號與核准時間只證明正式交易回執存在，不證明歸檔或 Redis 已完成。僅在該申請適用的有圖／無圖收尾條件完成後，原申請讀回 `status=approved`、`approved=true`，並保留同一正式案號。正式案件可再從案件／客戶名冊依該案號查詢，與原申請回執核對，不以待審申請編號冒充正式案號；LINE 通知投遞另依其 owner 契約判定。
- **`REG-REDIS-01～04`（持久化設定與編號）**：專用 `registration-redis`（Redis 7 獨立實例＋持久化卷，禁與 cache 共用；僅綁定 `127.0.0.1` loopback 供本機 Windows 管理端連線，禁止對外公開；設定 `appendonly yes`、`appendfsync always`、`noeviction`、`maxmemory 256mb`、`auto-aof-rewrite-percentage 100`、`auto-aof-rewrite-min-size 64mb`）。容量滿或 AOF 錯誤一律拒收而不退回 MySQL。專用 Redis 持久化計數器須於還原後與 MySQL 核對最大已用編號（禁擅自以空庫或已核准值重設）。
- **`REG-REDIS-05` & `REG-EXPIRY-01～04`（14 天自動清除與拒絕終態）**：
  - 待審申請自伺服器提交時起算固定 **14 × 24 小時（14 天）**，設定不可延長之絕對 `expires_at` 與 Redis TTL（重開／查詢不延長；到期立即清除問卷並釋放主體占用，保留最小「已到期」狀態供查「申請已到期，請重新申請」；轉入核准處理中立即解除 TTL 改受恢復索引保護以防 MySQL 交易中途遺失）。
  - 明確拒絕立終態並立即清除問卷原文（僅留申請號、拒絕時間與操作人供授權回讀）；拒絕或到期後可重新提出新申請（原號重送僅回原終態）。
- **`REG-REDIS-06～08`（兩儲存故障恢復、維護與 AOF 實體整理）**：
  - 核准中斷後先分清 MySQL 是否已提交。若未提交，恢復作業讀取處理中索引，以原操作識別續走冪等 MySQL writer；若已提交但 Redis 未清除，沿用同一申請／操作的 MySQL 回執，依上述有圖／無圖條件收尾。有圖先補做或確認受控歸檔，再完成 Redis 終態與問卷／暫存圖清理；無圖直接完成 Redis 終態與問卷清理。均不得重新配號或重建 Client、BeClass 或 Orders；唯讀查詢不觸發復原寫入。
  - 內部維運排程除設定原生 AOF rewrite 外，每小時偵測自上次整理後如有問卷清除則執行一次 `BGREWRITEAOF`，實體抹除舊 AOF 內容（禁止腳本手動刪 AOF）；獨立容器拓樸統一編排於根目錄 `docker-compose.yml`（`registration` profile，搭配 `REGISTRATION_REDIS_ADMIN_PASSWORD_FILE` 與 `REGISTRATION_REDIS_INTAKE_PASSWORD_FILE`，`registration-intake` 保持 `internal` 容器網路且不掛 `.env` 或 MySQL 憑證，由無憑證唯讀 `registration-loopback` 僅綁定 `127.0.0.1` loopback 轉送進入 `registration-ingress`），首次全新空實例以 `scripts.registration_maintenance --initialize-new-instance --once` 初始化並於一般啟動／還原核對既有 SQL 最大編號。

## 4. HCM 進件規範、欄位警示與 `BECLASS-001／IMPORT-003`

### 4.1 欄位規範與七項待補件觸發條件

- **7 項觸發 `partial intake / 待補件` 欄位**：僅 `姓名`、`身分資格`、`報名時間(建檔)`、`預計服務日期`、`希望服務天數`、`服務時間`、`服務方式`（`身分資格` 支援一般市民、補助市民／社福／低收入戶／中低收入戶、原住民〔含別名 `原民`、`原住民市民`，正規化為 `原住民`〕與非市民；其中 `服務方式` 僅缺欄／`NULL`／空白觸發待補件，**非空文字最多 100 字一律原文保留供排班參考而不觸發格式警示或清空**）。
- **零警示／容錯規則**：`縣市` 不產生任何警示或補件要求；`行動電話`（接受手機及含區碼市話）與位於「管理員註記」後一欄之空白表頭 `email` 格式異常時僅記 `NULL` ＋ 非阻擋欄位警示；只要具備合法 `案件編號`（且非已確認作廢之非市民 HCM 報名）即建案／補寫其餘合法 Orders 條款，不預設 `requires_cooking`（待 BeClass 唯一配對後方補寫）。
- **Canonical 服務方式與訂金期限**：`服務方式` 正規化為 `連續服務 | 休周六 | 休周日 | 週休2日`（嚴禁合併 `休周六` 與 `休周日`，全部下游排班／精算必須保留週六／週日差異）；訂金到期日固定 `min(報名時間日期 + 3 calendar days, 預計服務日期)`（急件照常建檔）。
- **Client 欄位投影**：客戶資料唯讀呈現 `identity_status`、`city`、`service_type`、`service_time`、`delivery_type`、`residence_type`（合法空值顯示「尚未登錄」）。

### 4.2 HCM 警示自動重驗、逐欄略過與 `BECLASS-001／IMPORT-003`

- **修正工作簿入口退役與自動重驗**：已退役 `/api/v1/case-import/hcm/resubmissions/{preview|apply}` 與獨立資料中心「目前待修正」清單（`current review.can_correct = false`、`unavailable_reason = hcm_workbook_correction_retired`）；操作者直接透過 [整合名冊](33_案件與月嫂整合名冊正式規格.md)（Client Profile ＋ `clients.due_month`／`clients.reject_reason` 與 Orders Terms）修改，Case Import review Query 即依據最新根事實自動逐欄重驗解除警示。
- **逐欄人工略過（`HCM-REPAIR-03`）**：管理員針對 current HCM review 尚未解決欄位，可經 `/api/v1/case-import/hcm/reviews/{review_identity}/skip-field/{preview|apply}`（及相容 `skip-missing-reject-reason`）逐欄確認略過，於 `case_import_hcm_correction_events` 寫入 `review.skip_field:<source_field>`（不改 Client／Order 業務值，顯示於名冊歷程，新 review 不繼承舊略過）；其他連結／未綁定／歷史警示仍可逐筆手動標記 `closed (manual_warning_skip)`。
- **異常決策矩陣（`BECLASS-001`／`IMPORT-003`）**：

| Code／subject | Active predicate | 唯一合法操作 | Completion predicate | Closed unresolved reasons |
|---|---|---|---|---|
| `BECLASS-001` / `case_no` | 有 HCM 來源但缺唯一 Client BeClass 配對 | 正確 counterpart 經 `IngestCaseImportSource → Preview/ApplyCaseImport`，客戶 BeClass 工作簿的歧義配對依 §2.3 | 形成唯一、一致 accepted mapping＋`recheck` 完成（含 `original_review → source_event → result` lineage） | `counterpart_missing`, `counterpart_ambiguous`, `mapping_conflict`, `owner_readback_incomplete` |
| `IMPORT-003` / `entity_kind + review_item_id` | 有 Client BeClass 但缺唯一 HCM 配對 | 同左（嚴禁於異常頁以姓名／電話手動湊配或強制標記結案） | 同左＋fresh readback 完整 | 同上 |

- **Validator Issue 代碼對齊**：已知驗證狀態不得誤為 unknown：`CLIENT-BECLASS-SOURCE-001`（`client_field_missing:<field_path>`／`client_field_invalid:<field_path>` 區分缺欄與格式錯誤，嚴禁保存錯誤原值）、`HCM-CASE-002/$source_row`（HCM 既有案指紋差異）、`IMPORT-004`（僅供 HCM 來源列驗證失敗，不得將缺少 Client BeClass 投影成 `IMPORT-004`）、`ORDER-HIST-FIELD-01/actual_start_date|actual_end_date`（歷史訂單起迄解析失敗）。
- **Unknown Issue 防護與 Typed Errors**：未登錄 issue code 必須交易回滾並進 3 次間隔 >= 1s 重試後進 dead-letter。Typed Errors：`case_import_source_conflict`、`case_import_row_invalid`、`case_import_identity_ambiguous`、`case_import_candidate_stale`、`case_import_already_applied`、`case_bootstrap_failed`、`import_warning_transition_not_allowed`、`import_warning_resubmission_association_invalid`、`import_warning_predicate_owner_unavailable`。

### 4.3 目前進件欄位問題 Query（`IMPORT-FIELD-QUERY-01`）

- `GET /api/v1/case-import/field-issues` 是經管理員認證的唯讀 Query。`case_no` 可選，`page` 為大於等於 1 的整數，`page_size` 為 1 至 100。回傳 `items[{case_no, issues}]`、`next_page` 與可為 `null` 的 `total`。每一 issue 提供 `source`、`owner`、正式欄位 `field`、中文來源 `source_field`、`code` 與去敏 `message`。
- 每案合併 current HCM 尚未解決且未人工略過的欄位，以及成功匯入 Client BeClass 的欄位警示。HCM 沿既有 current review、owner root 重驗與 skip 規則。BeClass 只透過 `created` receipt 的 `root_id`、`review_identity` 與 accepted `bound_case_no` 連結，不能把失敗重匯的同查詢序號 review 投射到舊案件。
- 查詢每次讀取正式 owner 值。BeClass 來源的 Email／縣市以 Client Profile 的 current value 及原驗證規則判定，`owner=client_profile`；銀行兩欄以 BeClass 有效修正獨立判定，`owner=client_beclass`。合法 owner 值解除該欄警示；銀行明確補正為合法選填空白也可解除，不改寫原來源與 review evidence。通知工作台與名冊共用此 Query，不另存問題狀態。
- 候選案件先去重且有界分頁，再依 current facts 過濾已解決欄位。即使本頁過濾後為空，仍保留候選的 `next_page`。Query／owner 讀取失敗必須回報錯誤，不得轉成空清單或零問題。

## 5. 驗收標準

1. **Redis 隔離與非市民進件**：實機 Redis 7 ＋ MySQL 驗證核准前零問卷入 MySQL、`registration-intake` 無 DB 憑證、AOF `always/noeviction` 容量拒絕與斷電重啟、14 天到期解除占用、`REG-REDIS-07` 全部故障點恢復、小時 `BGREWRITEAOF` 整理、`A` 案號跨年並發配號、`501+` 虛擬帳號與 `beclass_records` 退款帳戶同步。
2. **HCM 與雙軌配對**：驗證 7 項待補件／`縣市` 零警示／`服務方式` 原文保留與 4 種 weekday 隔離、`clients.email` 空白補齊、`BECLASS-001／IMPORT-003` 自動解除與不同來源解除 lineage、逐欄略過 CAS 409／同鍵重播，及 180 秒匯入超時跨分頁自動輪詢。
3. **客戶 BeClass 人工配對**。驗證共用候選案件的問卷逐組呈現，同案只顯示一次，切組與關閉保留連線。以同一客戶的兩案驗證一份問卷可勾選兩案、每案各存一筆、重播不增筆、兩案補正獨立，且任一選案失效時該列零寫入。另驗證跨客戶選案、同案重複配對、解除連線及確認前零寫入。無歧義的工作簿直接匯入。

4. `CLIENT-FIELD-REPAIR-01`／`IMPORT-FIELD-QUERY-01`。
   - S：唯一可綁定客戶的 BeClass 列含非法銀行代號或帳號，或 Email／縣市格式錯誤。T：匯入合法資料並補正該欄。A：Preview／Apply 後由共同 Query 與名冊查詢，再經正式 owner 修改單欄並重新查詢。R：列計成功、非法來源欄為 NULL、合法欄保留；各欄警示獨立顯示及解除，主檔合法自由文字縣市可解除，原 review 不變且不含錯誤銀行原值。
   - S：缺識別／唯一配對、既有來源衝突、失敗重匯或 owner Query 故障。T：避免錯綁、誤清警示及假成功。A：提交同查詢序號異內容、非法識別與多案失效案例，並讀取分頁。R：原拒絕與整列原子性保留，失敗 review 不掛入已成功案件，讀取錯誤不變成空結果；已解決候選空頁仍可沿 next_page 繼續。

5. 非市民存摺圖片移除與一般問卷隔離，依 §3.1 的 `NC-FORM-01～02`。

   | ID | S 情境與前提 | T 使用者任務 | A 可重現操作 | R 可判定結果 |
   | --- | --- | --- | --- | --- |
   | NC-PASSBOOK-01 | 非市民服務申請正式頁與表單工作室唯讀預覽 | 填寫或預覽需求調查 | 開啟 `/line-non-citizen-registration` 及表單工作室的非市民預覽，檢視銀行資料區 | 均無銀行存摺／存摺封面圖片的選檔、上傳、圖片預覽及必填提示；銀行帳號與分行代碼文字欄位保留。 |
   | NC-PASSBOOK-02 | 非市民其他必填資料均合法，未提供存摺圖片 | 完成送件與工會核准並查回原結果 | 依 §3.1 傳 `registration_kind="non_citizen"` 並省略圖片欄位，經正式頁及直接 API 分別走 Preview／Apply；以原送件識別查狀態，再核准並讀回原申請及正式案號 | Preview 可通過但不保存申請；Apply 回待審申請編號且正式 IDs／案號為 null；不觸發圖片上傳。核准 SQL 提交後不等待不存在的歸檔，原申請讀回 `approved`、正式案號且問卷已清理；正式名冊可查同案號。結果未明或收尾中斷時依 §3.2 查原回執並以同一操作恢復，不重複建案。 |
   | NC-PASSBOOK-03 | 一般需求調查其他必填資料均合法 | 維持市民存摺圖片規則 | 開啟 `/line-registration`，以 `subsidy` 及未指定類型分別省略圖片欄位、帶無效暫存圖識別呼叫 Preview／Apply；再以合法 JPG／PNG／WebP 圖片完成送件核准並讀回歸檔 | 頁面圖片仍必填；兩 API 均拒絕缺圖或未通過原暫存圖檢查的請求。合法圖片依 §3.2 與受控檔案規格納管，歸檔可讀後才完成對應待審收尾。 |
   | NC-PASSBOOK-04 | 非市民缺少、空白或格式不合法的銀行帳號／分行代碼等既有必填文字資料 | 防止圖片移除放寬銀行驗證 | 省略圖片欄位，逐項以缺值、空白及非法格式經正式頁與 Preview／Apply 送出 | 仍依原欄位規則拒絕且不建立待審申請，不以取消圖片上傳為由略過銀行資料驗證。 |

   切換前資料另依 §3.1.2 逐類驗收。有圖舊待審須覆蓋 SQL 已提交、歸檔失敗時讀回 `approving` 及原正式案號，再以原操作恢復歸檔和清理，最終讀回 `approved` 且不重複建案。已正式歸檔者須能由受控 Query／Download 依原 identity 讀取。

6. 收件確認與安全重送，依 §3.1「送件欄位與原申請查詢」。

   | S 情境與前提 | T 使用者任務 | A 可重現操作 | R 可判定結果 |
   | --- | --- | --- | --- |
   | 市民與非市民 LIFF 均有一份其他欄位完整的新申請 | 完成訂單資訊 2 及中藥補品問卷 | 分別開啟兩種正式表單，逐欄清空或取消全選後送出，再補齊送出。直接呼叫 Preview／Apply 再測逐欄漏填 | LIFF 提示漏填欄位，直接 API 回 `422 registration_input_invalid` 且不新增待審。補齊後可送出，待審問卷保留原欄名與各題答案。 |
   | 舊申請已依當時規則收件，缺少本次新增必填答案 | 查回已收件的申請 | 以原 LINE 身分、提交識別與內容查詢或重送 | 回原申請結果，待審只保留原筆。 |
   | 資料合法，服務可用 | 送件後離頁 | 送出並查工會待審清單 | 已保存才顯示申請編號與可關頁提示，工會讀回同筆待審申請。 |
   | Apply 已保存但回應中斷 | 確認原申請 | 按「重新送出」，另以同鍵同內容直接重送 Apply | 回原編號，只有一筆。市民暫存圖已清理也能讀回；同鍵異內容回衝突。 |
   | Apply 未送達，或暫存服務不可用 | 接續原送件 | 中斷請求、令狀態查詢失敗，再恢復服務並重送 | 查詢故障期間維持未確認與重送入口；確認目前未收件後，以原資料與識別成功建立一筆。 |
   | 同一 LINE 身分已有另一筆內容不同的待審申請，本次 Apply 回 `409 registration_conflict` | 確認本次是否收件 | 查詢本次原識別，讓查詢回 `not_received`，再以同一瀏覽器工作階段重新開頁查詢 | 持續顯示衝突，沒有第二次 Apply 或新送件識別，待審清單仍只有原本的申請。 |
   | 已確認收件 | 接續工會處理 | 重啟使用同一隔離資料卷的 Redis 後查原識別及待審清單 | 同一申請仍可讀回，重送無第二筆。 |
