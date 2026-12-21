"""Contract tests for the verified staff payout LIFF view."""

import shutil
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from api.routes import line_staff_self_service
from api.schemas.line_staff_self_service import StaffLiffRequest
from domains.line.identities import LineUserId
from subsystems.staff_payables.staff_payout_self_service_query import StaffPayoutItemView


ROOT = next(
    parent
    for parent in Path(__file__).resolve().parents
    if (parent / "requirements.txt").is_file() and (parent / "subsystems").is_dir()
)


@pytest.mark.parametrize(
    ("amount_paid", "amount_remaining", "payment_status"),
    [(0, 3000, "payable"), (1200, 1800, "partially_paid"), (3000, 0, "completed")],
)
def test_staff_payout_query_uses_verified_binding_and_due_month(
    monkeypatch, amount_paid, amount_remaining, payment_status
) -> None:
    recorded = {}
    payment = StaffPayoutItemView(
        assignment_id=17,
        case_no="CASE-7",
        staff_id=3,
        total_payable=Decimal("3000"),
        amount_paid=Decimal(amount_paid),
        amount_remaining=Decimal(amount_remaining),
        due_date=date(2026, 8, 15),
        paid_at=date(2026, 8, 14),
        payment_status=payment_status,
    )

    class PaymentQueries:
        def query_by_staff_and_payment_month(self, staff_id, year, month):
            recorded["query"] = (staff_id, year, month)
            return (payment,)

    class UnitOfWork:
        customer_service = SimpleNamespace(
            staff_subject=lambda line_user_id: {
                "staff_id": 3,
                "staff_name": "測試月嫂",
            }
        )
        staff_payout_self_service = PaymentQueries()

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    monkeypatch.setattr(
        line_staff_self_service,
        "_verified_line_user_id",
        lambda _: LineUserId("U-staff"),
    )
    monkeypatch.setattr(
        line_staff_self_service,
        "open_line_unit_of_work",
        lambda: UnitOfWork(),
    )

    response = line_staff_self_service.monthly_payouts(
        StaffLiffRequest(line_id_token="signed-token"), year=2026, month=8
    )

    assert recorded["query"] == (3, 2026, 8)
    assert response.data.staff_id == 3
    assert response.data.items[0].case_no == "CASE-7"
    assert response.data.items[0].amount_paid == Decimal(amount_paid)
    assert response.data.items[0].amount_remaining == Decimal(amount_remaining)
    assert response.data.items[0].payment_status == payment_status


def test_staff_payout_page_is_safe_and_shows_required_payment_fields() -> None:
    source = (ROOT / "line" / "static" / "staff_payout.html").read_text(encoding="utf-8")

    assert "/api/v1/line/staff-self-service/payouts" in source
    assert "預計付款月份" in source
    assert "預計付款日" in source
    assert "實際付款日" in source
    assert "已付金額" in source
    assert 'detailRow(details, "還沒付的金額", money(item.amount_remaining))' in source
    assert 'partially_paid: "部分付款"' in source
    assert "payment_status" in source
    assert "replaceChildren" in source
    assert ".innerHTML" not in source
    assert 'development_line_user_id: ""' in source
    assert 'get("userId")' not in source
    assert "已建帳、預計付款日待確定" in source


def test_staff_payout_route_exposes_unscheduled_items_without_fabricating_month(monkeypatch) -> None:
    unscheduled = StaffPayoutItemView(
        assignment_id=22,
        case_no="CASE-UNDATED",
        staff_id=3,
        total_payable=Decimal("24000"),
        amount_paid=Decimal("0"),
        amount_remaining=Decimal("24000"),
        due_date=None,
        paid_at=None,
        payment_status="payable",
    )

    class PaymentQueries:
        def query_by_staff_and_payment_month(self, staff_id, year, month):
            return ()

        def query_unscheduled_by_staff(self, staff_id):
            return (unscheduled,)

    class UnitOfWork:
        customer_service = SimpleNamespace(
            staff_subject=lambda _: {"staff_id": 3, "staff_name": "測試月嫂"}
        )
        staff_payout_self_service = PaymentQueries()

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    monkeypatch.setattr(line_staff_self_service, "_verified_line_user_id", lambda _: LineUserId("U-staff"))
    monkeypatch.setattr(line_staff_self_service, "open_line_unit_of_work", lambda: UnitOfWork())

    response = line_staff_self_service.monthly_payouts(
        StaffLiffRequest(line_id_token="signed-token"), year=2026, month=8
    )

    assert response.data.items == []
    assert len(response.data.unscheduled_items) == 1
    assert response.data.unscheduled_items[0].case_no == "CASE-UNDATED"
    assert response.data.unscheduled_items[0].due_date is None


def test_staff_payout_card_renders_transfers_and_only_notices_unpaid_balance() -> None:
    if shutil.which("node") is None:
        pytest.skip("Node.js is required to exercise the payout card renderer")
    source = (ROOT / "line" / "static" / "staff_payout.html").read_text(encoding="utf-8")
    script = source.split("<script>", 1)[1].split(
        'document.getElementById("loadPayouts").addEventListener', 1
    )[0]
    runner = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const document = {createElement: () => ({
  children: [],
  style: {},
  append(...nodes) { this.children.push(...nodes); },
  appendChild(node) { this.append(node); },
})};
const context = {document, URLSearchParams, location: {search: ""}};
vm.runInNewContext(fs.readFileSync(0, "utf8"), context);
const render = (payment_status, amount_remaining, transactions = []) =>
  context.renderPaymentCard({
    case_no: "CASE-TEST", total_payable: 3000, amount_paid: 3000 - Number(amount_remaining),
    amount_remaining, payment_status, transactions,
  });
const completed = render("completed", 0, [
  {transaction_status: "succeeded", amount: 3000},
  {transaction_status: "failed", amount: 3000},
  {transaction_status: "reversed", amount: 3000},
]);
const rows = completed.children.find(node => node.className === "transactions").children;
assert.deepEqual(rows.map(row => row.textContent.split("｜")[1]), ["已匯款", "匯款失敗", "已沖正"]);
const notice = card => card.children.find(node => node.className === "hint");
assert.equal(notice(completed), undefined);
assert.equal(notice(render("completed", "0")), undefined);
assert.match(notice(render("partially_paid", "1800")).textContent, /跨行匯款/);
"""
    subprocess.run(["node", "-e", runner], input=script, text=True, encoding="utf-8", check=True)
