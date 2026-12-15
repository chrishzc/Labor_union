# Linux 正式發版：React artifact 的版本識別

Linux current 與 previous 必須使用不同 artifact 識別。即使兩個版本的前端檔案完全相同，Linux workflow 也將有效的 Linux 發版版本傳給建置器。建置器用發版版本與前端檔案清單的摘要產生識別，不改前端檔案內容或簽章、逐檔雜湊與雙版本驗證。未指定 Linux 發版版本的呼叫（例如 Windows remote frontend）保留原本的內容識別。

發版版本在前端建置之前解析，React artifact 和簽章包使用同一版本。已簽署舊包不在原地修改；若兩份舊包的 artifact 識別相同，應以新版本搭配一份通過 API 相容性驗證的舊包，或使用兩份不同的新版本。不要覆蓋已有的 release 物件。

回歸測試使用同一份前端建新舊包，驗證兩份舊格式且撞識別時仍拒絕、新舊混搭和兩份新格式通過 installer gate。另一組測試驗證 runtime 選擇 previous 並保留篡改檔案拒絕。
