# Linux 正式發版：React artifact 的版本識別

本 PR 先記錄需求供平行檢查，實作將推到同一分支。

- 兩套前端內容相同、Linux 版本不同時，必須通過 installer dual artifact manifest gate 與 production loader。保留原本目錄、版本識別、manifest 及逐檔雜湊驗證。
- Linux workflow 在前端建置前決定實際發版版本，同一值傳給 React builder 與 Linux 簽章打包。Builder 未指定 Linux 發版版本時，保持現有內容識別（包含 Windows remote）。
- 已簽舊包不可就地修改或覆蓋。發新版時，可與相容舊版配對。

驗收：同一 dist 建兩版、拒絕重複識別與破壞檔案、測舊版搭新版、驗 current/previous、兩個真簽章測試包走正常 Linux installer，以及 Windows frontend update 回歸。
