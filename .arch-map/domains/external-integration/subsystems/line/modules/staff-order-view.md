# Module: staff-order-view

## Parent
- domain: `external-integration`
- subsystem: `line`

## Responsibility
以已驗證的 LINE 月嫂身分查詢本人的正式指派與已成立未首排的現行已接受方案，並呈現訂單摘要。案件編號或客戶姓名只在可見集合內篩選。
- 未結案案件先列「服務中」及「歷史訂單－服務中」。每組採實際開始日，缺值才用約定開始日；依該日期與案件編號遞增，兩種日期皆缺排在該組最後。已結案及全部清單沿用實際開始日優先、缺值用約定開始日的遞減排序，同日案件編號遞減。保留最多 20 筆與既有可見範圍。

## Implementation
- primary:
  - `line/static/staff_order_search.html`
  - `api/routes/line_staff_self_service.py`
  - `api/routes/line_staff_self_service.py::order_search`
  - `api/schemas/line_staff_self_service.py::StaffOrderSearchRequest`
  - `infrastructure/mysql/customer_service_repository.py::MySqlCustomerServiceRepository.staff_orders`

## Dependencies
- outbound: `orders` — 讀取 typed 訂單與客戶摘要。
- outbound: `scheduling` — 提供正式指派與首排前仍有效的已接受媒合方案。
- outbound: `external-integration/line/module:line-identity-management` — 驗證 LINE identity 與 staff binding。

## Contracts
- `POST /api/v1/line/staff-self-service/orders` — `api/routes/line_staff_self_service.py`
- Staff Self-Service 訂單查詢 — `.arch-map/requirements/20_LINE客服與月嫂自助服務正式規格.md` §4.1

## Verification
- test_root: `tests/domains/external-integration/subsystems/line/modules/staff-order-view/` — 核對首排前及正式訂單的可見性、本人隔離、重複區段、現行方案變動及可選篩選。

## Provenance
- visibility and optional in-set filtering — `architecture_declared` — `.arch-map/requirements/20_LINE客服與月嫂自助服務正式規格.md` §4.1
- implementation and verification paths — `source_observed` — current repository.

## Change triggers
- Reconcile when staff order visibility, filter behavior, typed response, entrypoint, or focused verification path changes.
