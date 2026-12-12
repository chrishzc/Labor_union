# 未簽合約 PDF 端點查核

固定 main `81f30ea80c17dcaa29b003ddc3f89750e21592f4`。規格 21 §3.2 保留兩條登入後、零業務寫入的 HTML 瀏覽器列印；§3.3 現行工作台只提供瀏覽器列印，送交不生成未簽 PDF。不能據此宣稱舊 HTTP 端點已停用。

`api/main.py` 仍掛載 Contract Signing router，路由在 `api/routes/contract_external_signing.py` L657–729：客戶／月嫂準備舊 PDF 的 POST 和下載 GET 均可達既有 app 依賴。既有客戶端呼叫在專屬模組，未見現行 UI 消費。此輪只先驗範圍；實作以相容退役回應為目標，不削弱原路徑的管理員驗證。

**保留：** HTML /print、已簽封存、歷史 metadata 相容讀取、歷史資料表、pypdfium2、Playwright 現行 Windows Node fallback 和依賴。移除鎖檔與 Chromium 自動安裝另驗證，不以本次 API 隔離測試宣稱已退。

**回歸：** 同版合法管理員與舊參數不能再啟動三條已退役路徑；驗依賴未組裝、未取檔或產檔。兩條 /print 驗登入、正確對象 HTML、no-store，仍不產 PDF。現有簽回與歷史 Query 沿用正向契約。先做隔離測試，不使用正式資料。
