# 名冊與報名審核：掃描存證

基線：`e4afe4ab21b51fee8996aa3000e7e4839b83a25c`。僅存證，未修產品、未查看真實存摺、未實跑瀏覽器。

## 客戶名冊 → 報名審核 → 存摺封面

- 可達：市民或補助申請在 `line/static/register.html:1360–1368,1540–1561` 上傳存摺封面；審核頁 `ClientRegistryPage.tsx:62` 掛載申請清單，能開啟正常待審明細。
- `RegistrationApplications.tsx:309–320` 將受保護圖片 URL 直接給 img 與另開檢視。明細經帶 Bearer 的 production client 讀取，但兩個原生請求不帶該標頭；圖片 endpoint `registration_applications.py:160–174` 走 require_admin，`admin_auth.py:98–114` 無 cookie 替代，會拒絕正常操作。
- 現有 `registration_applications.test.tsx` 未提供真實合法申請流程的存摺 URL，也不驗這兩個入口。後續用隔離合法申請和測試圖片，確認只向本系統認證 URL 取 blob、不將 token 放入 URL，內嵌及另開均可看；切換與卸載回收 Object URL，晚回覆不能覆蓋新申請，無圖不送請求，401 提示可理解。
