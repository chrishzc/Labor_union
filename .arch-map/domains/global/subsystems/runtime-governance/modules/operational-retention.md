# Module: operational-retention

## Parent

- domain: `global`
- subsystem: `runtime-governance`

## Responsibility

以 positive registry 分類技術 log、技術紀錄與營運觀測來源，統一執行 30-day expiry、
configured high／low-water pressure cleanup、capacity readback 與 fingerprinted Manual
Preview／Apply。永久 denylist、production enablement、schema migration 與 physical DB compaction
不屬本 module 的隱含權限。

## Architecture status

- provenance: `architecture_declared`
- contract_revision: `18-retention-amendment-2026-09-09`

## Implementation

- primary:
  - `subsystems/runtime_governance/__init__.py`
  - `subsystems/runtime_governance/operational_retention.py`
  - `infrastructure/runtime/operational_retention.py`
  - `infrastructure/runtime/failure_log.py` — 排錯 log 只保存代碼與工作 ID 等欄位，由 API writer 輪替，已關閉備份由本模組清理。
  - `infrastructure/knowledge/chroma_gateway.py`
  - `api/dependencies/maintenance_operation.py`
  - `ui_react/src/pages/StorageManagementPage.tsx`
  - `ui_react/src/pages/StorageManagementPage.css`
- entrypoints:
  - `api/routes/operational_retention.py`
  - `api/schemas/operational_retention.py`
  - `api/dependencies/operational_retention.py`
  - `ui_react/src/api/system/operational_retention_client.ts`

## Direct dependencies

- Knowledge Retrieval：只提供 observation graph／index artifact typed adapter。
- Controlled Files：提供 owned-root 與 business-artifact protection facts；不把受控業務檔案交給 retention owner。
- Application Shell：UI 入口已於 2026-10-30 退役；後端 30-day 自動排程清理、capacity query 及 API 保留。
- NAS SQL adapter 委派 fixed-purpose knowledge cleanup procedures；索引沿用鎖定交易內清理舊 artifact 後才 commit，避免 MAX(index_version)+1 重用後誤刪新索引。檔案失敗不 commit，回報 reconciliation_required；不宣稱檔案能隨 DB 回滾。stale preview 若已變為 active index，不刪資料或檔案。

## Verification

- layout_status: `custom_current`
- test_root: `tests/domains/global/subsystems/runtime-governance/`
- integration_root: `ui_react/src/tests/domains/global/subsystems/runtime-governance/`
- default_boundary: Subsystem
- mandatory_oracles: `RET-AC-01..07`
- `test_runtime_failure_log.py` — 合成 API 失敗、欄位白名單、檔案大小與輪替淘汰。

## Change triggers

Reconcile when requirement `RET-001..010`、allow／deny classification、capacity semantics、public
surface、outer commit owner、reconciliation boundary or test root changes.
