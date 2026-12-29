"""Contract tests for the exact-target Full Contract Query/Preview boundary."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest
from openpyxl import Workbook, load_workbook

from subsystems.contract_signing.contract_renderer import render_contract_template
from subsystems.contract_signing.full_contract_preview import (
    ContractPreviewScope,
    FullContractOwnerProjection,
    FullContractPreviewApplication,
    FullContractPreviewError,
    _mapping_blockers,
    _mapping_validation,
)
from shared_kernel.clock import FixedBusinessClock
from infrastructure.mysql.contract_full_preview_repository import (
    _canonical_service_mode,
    _assignment_service_day_count,
    _assignment_staff_summary,
    _due_date_from_due_month,
    _load_client_email,
    _load_approved_subsidy_claim,
    _load_precontract_plan,
    _extend_precontract_staff_payroll,
    _project_subsidy_coverage,
    _special_holidays_text,
)
from subsystems.contract_signing.staff_contract_application import _rest_weekdays


@pytest.mark.parametrize("start,end,offset,expected", [
    (timedelta(hours=9), timedelta(hours=16), 0, "09:00–16:00"),
    (time(22), time(6), 1, "22:00–06:00（翌日）"),
    (None, None, None, None),
])
def test_contract_context_uses_current_order_time_instead_of_legacy_client_text(start, end, offset, expected):
    from infrastructure.mysql.contract_context_repository import MySqlContractContextRepository
    from infrastructure.mysql.contract_full_preview_repository import _common_facts

    row = {"case_no": "CASE-1", "service_time": "09:00-17:00",
           "service_start_time": start, "service_end_time": end,
           "service_end_day_offset": offset}

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            assert params == ("CASE-1",)
            assert all(f"o.{field}" in sql for field in (
                "service_start_time", "service_end_time", "service_end_day_offset"))

        def fetchone(self):
            return dict(row)

    case = MySqlContractContextRepository(SimpleNamespace(cursor=Cursor)).load_case_facts("CASE-1")
    assert _common_facts(case)["service_time"] == expected


@pytest.mark.parametrize("birth_date,identity_card", [
    (date(1990, 1, 2), "DEMO-IDENTITY"),
    (None, None),
])
def test_client_contract_identity_fields_reach_the_real_workbook_and_fingerprint(birth_date, identity_card):
    from infrastructure.mysql.contract_context_repository import MySqlContractContextRepository
    from infrastructure.mysql.contract_full_preview_repository import _common_facts, _owner_values
    from subsystems.contract_signing.full_contract_preview import projection_fingerprint

    row = {"case_no": "CASE-IDENTITY", "client_birth_date": birth_date,
           "client_identity_card": identity_card}

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def execute(self, sql, params):
            assert params == ("CASE-IDENTITY",)
            assert "b.birth_date AS client_birth_date" in sql
            assert "身分證字號" in sql and "AS client_identity_card" in sql
        def fetchone(self): return dict(row)

    case = MySqlContractContextRepository(SimpleNamespace(cursor=Cursor)).load_case_facts("CASE-IDENTITY")
    facts = _common_facts(case)
    root = Path(__file__).resolve().parents[6]
    content = render_contract_template(
        template_path=root / "db/templates/contracts/contract_client_copy.xlsx",
        mapping_path=root / "db/templates/contracts/contract_client_copy.json",
        facts=facts,
    )
    book = load_workbook(BytesIO(content))
    actual_birth = book.active["B179"].value
    assert (actual_birth.date() if isinstance(actual_birth, datetime) else actual_birth) == birth_date
    assert book.active["D179"].value == identity_card
    book.close()
    fingerprint = projection_fingerprint(_owner_values(facts, "client"))
    for key, updated in (("client_birth_date", date(1991, 2, 3)),
                         ("client_identity_card", "OTHER-DEMO-IDENTITY")):
        assert projection_fingerprint(_owner_values({**facts, key: updated}, "client")) != fingerprint


@pytest.mark.parametrize("scope,planned_hours,charge_days,expected_hours,expected_subsidy", [
    ("client", None, 20, Decimal("180"), Decimal("40")),
    ("client", Decimal("90"), 20, Decimal("90"), Decimal("40")),
    ("client", None, 0, None, None),
    ("staff", None, 20, None, None),
])
def test_client_contract_borrows_formal_service_hours_without_requiring_payroll(
    monkeypatch, scope, planned_hours, charge_days, expected_hours, expected_subsidy,
):
    from contextlib import nullcontext
    from infrastructure.mysql import contract_full_preview_repository as adapter
    from domains.client_finance.obligation_planning import (
        ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms,
    )
    from shared_kernel.money import MoneyNTD

    case = {"case_no": "CASE-HOURS", "service_days": 20, "service_hours_per_day": 9,
            "client_identity_status": "一般市民", "floor_fee": 0}
    assignment = {"assignment_id": 18, "staff_id": 1, "status": "planned",
                  "planned_hours": planned_hours}
    finance = ClientFinanceTermsFacts(
        "CASE-HOURS", 1, 9, MoneyNTD(0),
        tuple(ClientChargeDay(date(2026, 12, 1) + timedelta(days=i), False) for i in range(charge_days)),
        ClientPaymentTerms(5, MoneyNTD(300), date(2026, 11, 1), date(2026, 12, 1), None), (),
    )
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_case_facts", lambda *_: case)
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_assignments", lambda *_: (assignment,))
    monkeypatch.setattr(adapter, "_client_virtual_account", lambda *_: None)
    monkeypatch.setattr(adapter, "select_order", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(adapter, "load_contract_client_finance_facts", lambda *_args, **_kwargs: finance)
    for name in ("_load_client_email", "_load_approved_subsidy_claim"):
        monkeypatch.setattr(adapter, name, lambda *_: None)
    def unavailable_payroll(*_args):
        raise ValueError("payroll_bootstrap_required")
    monkeypatch.setattr(adapter, "load_preview_facts", unavailable_payroll)
    repository = adapter.MySqlFullContractProjectionRepository(SimpleNamespace(cursor=lambda: nullcontext(None)))
    projection = (repository.load_client_projection("CASE-HOURS") if scope == "client"
                  else repository.load_staff_projection("CASE-HOURS", 18))
    assert projection.facts.get("total_hours") == expected_hours
    assert projection.facts.get("subsidy_hours") == expected_subsidy
    if scope == "client":
        root = Path(__file__).resolve().parents[6]
        content = render_contract_template(
            template_path=root / "db/templates/contracts/contract_client_copy.xlsx",
            mapping_path=root / "db/templates/contracts/contract_client_copy.json",
            facts=projection.facts,
        )
        book = load_workbook(BytesIO(content))
        assert book.active["F25"].value == expected_hours
        assert book.active["B28"].value == expected_subsidy
        book.close()


def test_formal_staff_obligation_does_not_hide_committed_contract_dates(monkeypatch):
    from infrastructure.mysql import contract_full_preview_repository as adapter
    from domains.client_finance.obligation_planning import (
        ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms,
    )
    from subsystems.payroll.terms_impact import (
        ExistingStaffObligationTermsFact, StaffObligationDirection, StaffObligationKind,
    )
    from shared_kernel.money import MoneyNTD

    obligation = ExistingStaffObligationTermsFact(
        "staff:CASE-1:assignment:1", 1, 1, StaffObligationKind.SERVICE_PAY,
        StaffObligationDirection.PAYABLE_TO_STAFF, MoneyNTD(17500), MoneyNTD(17500),
        MoneyNTD(0), False, date(2026, 12, 15),
    )
    finance = ClientFinanceTermsFacts(
        "CASE-1", 7, 7, MoneyNTD(0),
        tuple(ClientChargeDay(date(2026, 11, day), False) for day in range(4, 10)),
        ClientPaymentTerms(4, MoneyNTD(400), date(2026, 9, 20), date(2026, 11, 4), None), (),
    )
    payroll = SimpleNamespace(payroll_version=1, staff_payment_due_date=date(2026, 12, 15),
                              source_terms=(), existing_obligations=(obligation,))
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *_): return False

    connection = SimpleNamespace(cursor=Cursor)
    monkeypatch.setattr(adapter, "select_order", lambda *_args, **_kwargs: {"case_no": "CASE-1"})
    monkeypatch.setattr(adapter, "load_contract_client_finance_facts", lambda *_args, **_kwargs: finance)
    monkeypatch.setattr(adapter, "load_preview_facts", lambda *_: SimpleNamespace(payroll=payroll))
    monkeypatch.setattr(adapter, "_load_commitment", lambda *_: {
        "id": 1, "matching_plan_id": 1, "plan_snapshot_sha256": "a" * 64,
        "start_date": date(2026, 10, 1), "end_date": date(2026, 10, 6), "service_day_count": 6,
    })
    for name in ("_load_client_email", "_load_approved_subsidy_claim", "_load_assignment_payroll_rate",
                 "load_explicit_case_service_rate", "_load_client_refund_destination"):
        monkeypatch.setattr(adapter, name, lambda *_: None)
    facts, owners = {"identity_status": "一般市民"}, {"scheduling": "b" * 64}
    adapter._extend_owner_facts(connection, "CASE-1", facts, owners, 1, 1)

    assert facts["staff_payable_total"] == 17500
    assert facts["staff_payable_due_date"] == date(2026, 12, 15)
    # Execution dates do not replace the original signed commitment dates.
    assert facts["committed_service_start_date"] == date(2026, 10, 1)
    assert facts["committed_service_end_date"] == date(2026, 10, 6)
    assert "staff_payables" in owners


@pytest.mark.parametrize(
    "identity,service_days,floor_fee,persisted_days,has_start,expected_amounts,service_mode,stored_second_due",
    [
        ("一般市民", 20, 0, 0, True, (12000, 45000, 3000, 60000), "連續服務", date(2026, 10, 20)),
        ("一般市民", 20, 1000, 0, True, (13000, 45000, 3000, 61000), "連續服務", date(2026, 10, 20)),
        ("低收入戶", 12, 0, 0, True, (2400, 4800, 0, 7200), "連續服務", date(2026, 10, 20)),
        ("低收入戶", 20, 0, 0, True, (2400, 18600, 3000, 24000), "連續服務", date(2026, 10, 20)),
        ("一般市民", 20, 0, 22, True, (12000, 45000, 3000, 60000), "連續服務", date(2026, 10, 20)),
        ("一般市民", 20, 0, 0, False, None, "連續服務", date(2026, 10, 20)),
        ("一般市民", 20, 0, 0, True, (12000, 45000, 3000, 60000), "無休", date(2026, 10, 20)),
        ("一般市民", 20, 0, 0, True, (12000, 45000, 3000, 60000), None, date(2026, 10, 20)),
        ("一般市民", 20, 0, 0, True, (12000, 45000, 3000, 60000), "", date(2026, 10, 20)),
        ("一般市民", 30, 0, 0, True, (12000, 45000, 33000, 90000), "無休", None),
        ("非市民", 30, 0, 0, True, (16000, 48000, 32000, 96000), "連續服務", None),
    ],
)
@pytest.mark.parametrize("case_no", ["CASE-1", "A115001"])
def test_candidate_payment_preview_without_plan_or_payroll(
    monkeypatch, identity, service_days, floor_fee, persisted_days, has_start, expected_amounts, service_mode, stored_second_due, case_no,
):
    from infrastructure.mysql import contract_full_preview_repository as adapter
    from infrastructure.mysql import order_information_repository as information
    from domains.client_finance.obligation_planning import (
        ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms,
    )
    from shared_kernel.money import MoneyNTD

    case = {
        "case_no": case_no, "start_date": date(2026, 10, 1) if has_start else None,
        "service_days": service_days, "service_hours_per_day": 10,
        "service_type": service_mode, "custom_rest_dates": [],
        "floor_fee": floor_fee, "client_identity_status": identity,
        "client_name": "測試客戶", "requires_cooking": False,
    }

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, statement, params):
            assert statement.lstrip().startswith("SELECT")
            self.row = (
                case if "FROM orders" in statement else
                {"staff_name": "測試月嫂", "assigned_start_date": case["start_date"],
                 "assigned_end_date": date(2026, 10, service_days)}
                if "FROM caregiver_candidate_contact_entries" in statement else None
            )

        def fetchone(self):
            return self.row

        def fetchall(self):
            return []

    connection = SimpleNamespace(cursor=Cursor)
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_case_facts", lambda *_: case)
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_assignments", lambda *_: ())
    monkeypatch.setattr(adapter, "_client_virtual_account", lambda *_: None)
    monkeypatch.setattr(adapter, "select_order", lambda *_args, **_kwargs: case)
    monkeypatch.setattr(adapter, "load_contract_client_finance_facts", lambda *_args, **_kwargs:
        ClientFinanceTermsFacts(
            case_no, 1, 10, MoneyNTD(floor_fee),
            tuple(ClientChargeDay(date(2026, 10, day), False)
                  for day in range(1, persisted_days + 1)),
            ClientPaymentTerms(5 if identity == "非市民" else 4, MoneyNTD(320 if identity == "非市民" else 300), date(2026, 9, 20),
                               date(2026, 10, 1), stored_second_due), (),
            client_service_charge_waived=identity == "低收入戶", identity_status=identity,
        ))

    def unavailable_payroll(*_args):
        raise ValueError("payroll_bootstrap_required")

    monkeypatch.setattr(adapter, "load_preview_facts", unavailable_payroll)
    if expected_amounts is None:
        projection = adapter.MySqlFullContractProjectionRepository(connection).load_client_projection("CASE-1")
        assert projection is not None
        assert all(projection.facts.get(key) is None for key in (
            "deposit_amount", "first_payment_amount", "second_payment_amount",
            "total_employer_self_pay_payable",
        ))
        return
    if persisted_days == 22:
        formal = adapter.MySqlFullContractProjectionRepository(connection).load_client_projection("CASE-1")
        assert formal.facts["second_payment_amount"] == 9000
        assert formal.facts["total_employer_self_pay_payable"] == 66000
    from subsystems.orders.order_information import _candidate_line_sections
    projected = {}
    original_build = information.build_candidate_information

    def capture_projection(case_no, candidate_id, info_type, facts, issues, recipient):
        projected.update(facts)
        return original_build(case_no, candidate_id, info_type, facts, issues, recipient)

    monkeypatch.setattr(information, "build_candidate_information", capture_projection)
    preview = information.MySqlOrderInformationRepository(connection).preview_candidate_information(
        case_no, 91, 1,
    )
    service = dict(next(section.rows for section in preview.line_sections
                        if section.title == "服務約定"))
    assert service["服務方式"] == "連續服務"
    assert all(section.title != "客戶付款約定" for section in preview.line_sections)
    customer_sections = _candidate_line_sections(1, projected, {}, audience="customer")
    payments = dict(next(section.rows for section in customer_sections
                         if section.title == "客戶付款約定"))
    for label, amount in zip(
        ("訂金金額", "第一期金額", "第二期金額", "客戶應付總額"), expected_amounts,
    ):
        assert payments[label] == f"NT$ {amount:,}"
    assert payments["樓層費"] == f"NT$ {floor_fee:,}"
    assert payments["預計訂金繳款日"] == "2026-09-20"
    assert payments["預計第一期繳款日"] == "2026-10-01"
    assert payments["預計第二期繳款日"] == ("2026-10-16" if expected_amounts[2] > 0 else "不適用")
    assert payments["樓層費預計繳款日"] == ("2026-09-20" if floor_fee else "不適用")


def test_precontract_projection_exposes_installment_dates_from_finance_stage_plan(monkeypatch):
    from contextlib import nullcontext
    from datetime import timedelta
    from infrastructure.mysql import contract_full_preview_repository as adapter
    from domains.client_finance.obligation_planning import ClientFinanceTermsFacts, ClientPaymentTerms
    from shared_kernel.money import MoneyNTD
    from subsystems.orders.order_information import _candidate_line_sections

    finance = ClientFinanceTermsFacts(
        "CASE-PRECONTRACT-SECOND", 1, 8, MoneyNTD(0), (),
        ClientPaymentTerms(5, MoneyNTD(400), date(2026, 11, 1), date(2026, 11, 5), None), (),
    )
    monkeypatch.setattr(adapter, "select_order", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(adapter, "load_contract_client_finance_facts", lambda *_args, **_kwargs: finance)
    segment = {"id": 1, "staff_name": "測試月嫂"}
    plan = {"id": 1, "segments": (segment,), "allocations": tuple(
        (segment, date(2026, 11, 5) + timedelta(days=i)) for i in range(30)
    )}
    facts = {"identity_status": "一般市民", "floor_fee": 0, "service_hours_per_day": 8}
    adapter._extend_precontract_facts(
        SimpleNamespace(cursor=lambda: nullcontext(None)), "CASE-PRECONTRACT-SECOND", facts, {}, plan,
    )
    assert facts["second_payment_amount"] == 32000
    assert facts["first_payment_due_date"] == date(2026, 11, 5)
    assert facts["second_payment_due_date"] == date(2026, 11, 20)
    sections = _candidate_line_sections(1, facts, {}, audience="customer")
    payments = dict(next(section.rows for section in sections if section.title == "客戶付款約定"))
    assert payments["預計第一期繳款日"] == "2026-11-05"
    assert payments["第二期金額"] == "NT$ 32,000"
    assert payments["預計第二期繳款日"] == "2026-11-20"


def test_current_candidate_payments_survive_stale_plan_and_old_commitment_days(monkeypatch):
    from contextlib import nullcontext
    from datetime import timedelta
    from infrastructure.mysql import contract_full_preview_repository as adapter
    from infrastructure.mysql import order_information_repository as information
    from domains.client_finance.obligation_planning import ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms
    from shared_kernel.money import MoneyNTD
    from subsystems.orders.order_information import _candidate_line_sections

    first = date(2026, 11, 3)
    case = {"case_no": "CASE-OLD", "start_date": first, "end_date": date(2026, 11, 22),
            "service_days": 20, "service_hours_per_day": 6, "floor_fee": 0,
            "identity_status": "一般市民", "service_type": "連續服務"}
    finance = ClientFinanceTermsFacts(
        "CASE-OLD", 4, 6, MoneyNTD(0),
        tuple(ClientChargeDay(date(2026, 11, 1) + timedelta(days=i), False) for i in range(30)),
        ClientPaymentTerms(5, MoneyNTD(300), date(2026, 10, 16), first, None), (),
    )
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_case_facts", lambda *_: case)
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_assignments", lambda *_: ())
    monkeypatch.setattr(adapter, "_client_virtual_account", lambda *_: None)
    monkeypatch.setattr(adapter, "select_order", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(adapter, "load_contract_client_finance_facts", lambda *_args, **_kwargs: finance)
    monkeypatch.setattr(adapter, "load_preview_facts", lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("payroll_bootstrap_required")))
    confirmed_dates = tuple(first + timedelta(days=i + (2 if i >= 10 else 0)) for i in range(20))
    monkeypatch.setattr(adapter, "_select_confirmed_service_dates", lambda *_: (2, confirmed_dates))
    def stale_plan(*_):
        raise FullContractPreviewError("contract_preview_service_dates_stale", "stale plan")
    monkeypatch.setattr(adapter, "_load_precontract_plan", stale_plan)
    connection = SimpleNamespace(cursor=lambda: nullcontext(None))
    facts = {"staff_name": "測試月嫂"}
    information._merge_contract_payment_facts(connection, "CASE-OLD", facts, use_current_order_payments=True)
    sections = _candidate_line_sections(1, facts, {}, audience="customer")
    payments = dict(next(section.rows for section in sections if section.title == "客戶付款約定"))
    assert payments["訂金金額"] == "NT$ 9,000"
    assert payments["第一期金額"] == "NT$ 27,000"
    assert payments["第二期金額"] == "NT$ 0"
    assert payments["預計第一期繳款日"] == "2026-11-03"
    assert payments["預計第二期繳款日"] == "不適用"
    with pytest.raises(FullContractPreviewError, match="stale plan"):
        adapter.MySqlFullContractProjectionRepository(connection).load_client_projection("CASE-OLD")


class _Repository:
    def __init__(self, projection):
        self.projection = projection

    def load_client_projection(self, case_no):
        return self.projection if self.projection and case_no == self.projection.case_no else None

    def load_staff_projection(self, case_no, assignment_id):
        return (
            self.projection
            if self.projection
            and case_no == self.projection.case_no
            and assignment_id == self.projection.assignment_id
            else None
        )

    def load_staff_projection_for_segment(self, case_no, matching_segment_id):
        return (
            self.projection
            if self.projection
            and case_no == self.projection.case_no
            and matching_segment_id == 41
            else None
        )


def _projection(scope=ContractPreviewScope.CLIENT, assignment_id=None):
    return FullContractOwnerProjection(
        case_no="CASE-1",
        scope=scope,
        assignment_id=assignment_id,
        facts={"case_no": "CASE-1", "typed_owner_fact": "value"},
        owner_fingerprints={"orders": "a" * 64},
    )


def _approved_mapping(tmp_path: Path):
    mapping = tmp_path / "mapping.json"
    mapping.write_text(
        json.dumps(
            {
                "id": "contract_client_copy",
                "param_mappings": {
                    "A1": {
                        "db_key": "typed_owner_fact",
                        "requiredness": "required",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    template = tmp_path / "contract.xlsx"
    Workbook().save(template)
    return mapping, template


def test_client_preview_uses_exact_target_and_returns_typed_cell_values(monkeypatch, tmp_path):
    mapping, template = _approved_mapping(tmp_path)
    monkeypatch.setattr(
        "subsystems.contract_signing.full_contract_preview.load_approved_template",
        lambda key: SimpleNamespace(
            template_key=key,
            mapping_sha256="b" * 64,
            template_sha256="c" * 64,
            template_filename=template.name,
            mapping_path=None, template_path=None,
        ),
    )
    monkeypatch.setattr(
        "subsystems.contract_signing.full_contract_preview.approved_template_mapping_path",
        lambda key: mapping,
    )
    result = FullContractPreviewApplication(
        _Repository(_projection()),
        FixedBusinessClock(datetime(2026, 9, 2, 9, 0, 0, tzinfo=UTC)),
    ).preview_client("CASE-1")

    assert result.scope is ContractPreviewScope.CLIENT
    assert result.assignment_id is None
    assert result.blockers == ()
    assert result.ready_to_print is True
    assert result.field_values == {"A1": "value"}
    assert result.workbook_content is not None
    rendered = load_workbook(BytesIO(result.workbook_content))
    assert rendered.active["A1"].value == "value"
    rendered.close()


def test_step5_contract_note_write_path_feeds_fresh_client_print_preview(monkeypatch, tmp_path):
    from shared_kernel.identities import ActorContext, CorrelationId, ExpectedVersion, IdempotencyKey
    from subsystems.client_profile.application import ClientProfileApplication

    mapping, template = _approved_mapping(tmp_path)
    mapping.write_text(
        json.dumps({
            "id": "contract_client_copy",
            "param_mappings": {
                "F41": {"db_key": "notes", "requiredness": "optional"},
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "subsystems.contract_signing.full_contract_preview.load_approved_template",
        lambda key: SimpleNamespace(
            template_key=key,
            mapping_sha256="b" * 64,
            template_sha256="c" * 64,
            template_filename=template.name,
            mapping_path=None, template_path=None,
        ),
    )
    monkeypatch.setattr(
        "subsystems.contract_signing.full_contract_preview.approved_template_mapping_path",
        lambda key: mapping,
    )

    class ProfileRepository:
        def __init__(self):
            self.profile = {
                "client_id": 7, "client_profile_version": 0, "name": "王小明",
                "gender": "女", "phone": "0912345678", "city": "新竹市",
                "address": "新竹市東區一號", "residence_type": "電梯大樓",
                "delivery_type": "自然產", "baby_info": "初生兒", "notes": "A",
            }
            self.receipts = {}
            self.claims = {}

        def load_profile_by_case_no(self, case_no, *, for_update=False):
            return dict(self.profile) if case_no == "CASE-1" else None

        def load_profile(self, client_id, *, for_update=False):
            return dict(self.profile) if client_id == self.profile["client_id"] else None

        def claim_admin_command(self, **kwargs):
            self.claims[kwargs["idempotency_key"]] = kwargs["command_fingerprint"]

        def find_admin_receipt(self, key, *, for_update=False):
            return self.receipts.get(key)

        def apply_admin_change(self, **kwargs):
            assert kwargs["expected_version"] == self.profile["client_profile_version"]
            self.profile.update(kwargs["requested"])
            self.profile["client_profile_version"] += 1
            return self.profile["client_profile_version"]

        def save_admin_receipt(self, **kwargs):
            self.receipts[kwargs["idempotency_key"]] = {
                "actor_id": kwargs["actor_id"], "reason": kwargs["reason"],
                "command_fingerprint": kwargs["command_fingerprint"],
                "preview_fingerprint": kwargs["preview_fingerprint"],
                "result": dict(kwargs["result"]),
            }

    class Uow:
        def __init__(self, repository):
            self.client_profiles = repository

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def commit(self):
            pass

    profile_repository = ProfileRepository()
    profile_application = ClientProfileApplication(lambda: Uow(profile_repository))

    class DynamicRepository:
        def load_client_projection(self, case_no):
            if case_no != "CASE-1":
                return None
            return FullContractOwnerProjection(
                case_no="CASE-1", scope=ContractPreviewScope.CLIENT, assignment_id=None,
                facts={"case_no": "CASE-1", "notes": profile_repository.profile["notes"]},
                owner_fingerprints={"orders": "a" * 64},
            )

    print_application = FullContractPreviewApplication(DynamicRepository())
    assert print_application.preview_client("CASE-1").field_values["F41"] == "A"

    for version, value, expected in ((0, "B", "B"), (1, None, "")):
        changes = {"notes": value}
        preview = profile_application.preview_admin("CASE-1", changes, ExpectedVersion(version))
        receipt = profile_application.apply_admin(
            "CASE-1", changes, ExpectedVersion(version), ActorContext("admin"),
            "第五步契約備註", preview.preview_fingerprint,
            IdempotencyKey(f"step5-contract-note-{version}"),
            CorrelationId(f"step5-contract-note-{version}"),
        )
        assert receipt.readback.values["notes"] == expected
        printed = print_application.preview_client("CASE-1")
        assert printed.ready_to_print is True
        assert printed.field_values.get("F41") == expected


def test_staff_segment_preview_uses_resolved_assignment_identity(monkeypatch, tmp_path):
    mapping, template = _approved_mapping(tmp_path)
    monkeypatch.setattr(
        "subsystems.contract_signing.full_contract_preview.load_approved_template",
        lambda key: SimpleNamespace(
            template_key=key,
            mapping_sha256="b" * 64,
            template_sha256="c" * 64,
            template_filename=template.name,
            mapping_path=None, template_path=None,
        ),
    )
    monkeypatch.setattr(
        "subsystems.contract_signing.full_contract_preview.approved_template_mapping_path",
        lambda key: mapping,
    )
    projection = _projection(ContractPreviewScope.STAFF, assignment_id=171)

    result = FullContractPreviewApplication(_Repository(projection)).preview_staff_segment(
        "CASE-1", 41
    )

    assert result.assignment_id == 171
    assert result.ready_to_print is True


def test_preview_reports_null_required_owner_fact_without_blocking(monkeypatch, tmp_path):
    mapping, template = _approved_mapping(tmp_path)
    mapping.write_text(
        json.dumps(
            {
                "id": "contract_client_copy",
                "param_mappings": {
                    "A1": {"db_key": "typed_owner_fact", "requiredness": "required"}
                },
            }
        ),
        encoding="utf-8",
    )
    import subsystems.contract_signing.full_contract_preview as module

    monkeypatch.setattr(module, "load_approved_template", lambda key: SimpleNamespace(
        template_key=key,
        mapping_sha256="b" * 64,
        template_sha256="c" * 64,
        template_filename=template.name,
            mapping_path=None, template_path=None,
    ))
    monkeypatch.setattr(module, "approved_template_mapping_path", lambda key: mapping)
    projection = FullContractOwnerProjection(
        case_no="CASE-1", scope=ContractPreviewScope.CLIENT, assignment_id=None,
        facts={"case_no": "CASE-1", "typed_owner_fact": None},
        owner_fingerprints={"orders": "a" * 64},
    )
    result = FullContractPreviewApplication(_Repository(projection)).preview_client("CASE-1")
    assert result.ready_to_print is True
    assert result.blockers == ()
    assert result.warnings == ("contract_pdf_field_missing:A1",)
    assert result.field_states["A1"] == "missing"


def test_client_preview_fingerprint_canonicalizes_native_owner_dates_and_amounts(
    monkeypatch, tmp_path,
):
    mapping, template = _approved_mapping(tmp_path)
    mapping.write_text(
        json.dumps(
            {
                "id": "contract_client_copy",
                "param_mappings": {
                    "A1": {"db_key": "service_date", "requiredness": "required"},
                    "A2": {"db_key": "amount", "requiredness": "required"},
                    "A3": {"db_key": "total_hours", "requiredness": "required"},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "subsystems.contract_signing.full_contract_preview.load_approved_template",
        lambda key: SimpleNamespace(
            template_key=key,
            mapping_sha256="b" * 64,
            template_sha256="c" * 64,
            template_filename=template.name,
            mapping_path=None, template_path=None,
        ),
    )
    monkeypatch.setattr(
        "subsystems.contract_signing.full_contract_preview.approved_template_mapping_path",
        lambda key: mapping,
    )
    projection = FullContractOwnerProjection(
        case_no="CASE-1",
        scope=ContractPreviewScope.CLIENT,
        assignment_id=None,
        facts={
            "service_date": date(2026, 3, 2),
            "amount": Decimal("12000.00"),
            "total_hours": 25.5,
        },
        owner_fingerprints={"orders": "a" * 64},
    )

    result = FullContractPreviewApplication(_Repository(projection)).preview_client("CASE-1")

    assert result.ready_to_print is True
    assert len(result.preview_fingerprint.value) == 64
    assert result.field_values == {
        "A1": date(2026, 3, 2),
        "A2": Decimal("12000.00"),
        "A3": 25.5,
    }


@pytest.mark.parametrize("value", ["休周六", "休周日", "週休2日", "連續服務"])
def test_client_service_type_is_an_exact_canonical_rest_mode(value):
    assert _canonical_service_mode(value) == value


@pytest.mark.parametrize("value", ["care", "居家", 42])
def test_ambiguous_service_type_is_not_reinterpreted(value):
    assert _canonical_service_mode(value) is None


@pytest.mark.parametrize("value", [None, "", "   ", "無休", " 無休 "])
def test_no_rest_selection_is_continuous_service(value):
    assert _canonical_service_mode(value) == "連續服務"


@pytest.mark.parametrize("value", ["週休1日", "週休一日"])
def test_legacy_weekly_one_is_canonicalized_to_rest_sunday(value):
    assert _canonical_service_mode(value) == "休周日"


def test_staff_contract_allocation_preserves_selected_single_rest_weekday():
    assert _rest_weekdays("休周六") == frozenset({5})
    assert _rest_weekdays("休周日") == frozenset({6})


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('["2026-09-07", "2026-09-14"]', "2026-09-07、2026-09-14"),
        (["2026-09-07"], "2026-09-07"),
        (None, None),
        ("not-json", None),
        ('{"date":"2026-09-07"}', None),
    ],
)
def test_orders_custom_rest_dates_are_projected_as_typed_text(value, expected):
    assert _special_holidays_text(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026/09/15", "2026-09-15"),
        ("2026-09-15", "2026-09-15"),
        (date(2026, 9, 15), "2026-09-15"),
        ("2026/02/30", None),
        ("2026/09", None),
        (None, None),
    ],
)
def test_legacy_due_month_only_projects_explicit_full_dates(value, expected):
    result = _due_date_from_due_month(value)
    assert (result.isoformat() if result else None) == expected


def test_contract_case_context_selects_due_month_for_template_projection():
    from infrastructure.mysql.contract_context_repository import _CASE_FACTS_SQL

    assert "c.due_month" in _CASE_FACTS_SQL


def test_conditional_unresolved_mapping_is_skipped_when_owner_says_not_applicable(tmp_path):
    mapping = tmp_path / "mapping.json"
    mapping.write_text(
        json.dumps(
            {
                "id": "contract_client_copy",
                "param_mappings": {
                    "C37": {
                        "db_key": "deposit_date",
                        "requiredness": "conditional",
                        "status": "unresolved",
                        "applicability": "floor_fee_positive",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert _mapping_blockers("contract_client_copy", mapping, {"floor_fee": 0}) == ()
    assert _mapping_blockers("contract_client_copy", mapping, {"floor_fee": 100}) == (
        "contract_pdf_required_mapping_unresolved",
    )


def test_absent_zero_amount_payment_stages_and_blank_notes_do_not_block_client_contract(tmp_path):
    mapping = tmp_path / "mapping.json"
    mapping.write_text(
        json.dumps(
            {
                "id": "contract_client_copy",
                "param_mappings": {
                    "F1": {
                        "db_key": "case_no",
                        "requiredness": "required",
                    },
                    "F41": {
                        "db_key": "notes",
                        "requiredness": "conditional",
                    },
                    "C34": {
                        "db_key": "deposit_due_date",
                        "requiredness": "conditional",
                        "applicability": "deposit_payment_positive",
                    },
                    "C35": {
                        "db_key": "first_payment_due_date",
                        "requiredness": "conditional",
                        "applicability": "first_payment_positive",
                    },
                    "C36": {
                        "db_key": "second_payment_due_date",
                        "requiredness": "conditional",
                        "applicability": "second_payment_positive",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    assert _mapping_blockers(
        "contract_client_copy",
        mapping,
        {
            "case_no": "CASE-1",
            "notes": None,
            "deposit_amount": 0,
            "first_payment_amount": 0,
            "second_payment_amount": 0,
        },
    ) == ()

    for amount_key in ("deposit_amount", "first_payment_amount", "second_payment_amount"):
        facts = {
            "case_no": "CASE-1",
            "notes": None,
            "deposit_amount": 0,
            "first_payment_amount": 0,
            "second_payment_amount": 0,
            amount_key: 1,
        }
        blockers, warnings, states = _mapping_validation(
            "contract_client_copy", mapping, facts
        )
        assert blockers == ()
        missing_cell = {
            "deposit_amount": "C34",
            "first_payment_amount": "C35",
            "second_payment_amount": "C36",
        }[amount_key]
        assert warnings == (f"contract_pdf_field_missing:{missing_cell}",)
        assert states[missing_cell] == "missing"


def test_subsidy_unresolved_mapping_blocks_only_for_typed_eligible_identity(tmp_path):
    mapping = tmp_path / "mapping.json"
    mapping.write_text(
        json.dumps(
            {
                "id": "contract_client_copy",
                "param_mappings": {
                    "B28": {
                        "db_key": "subsidy_hours",
                        "requiredness": "conditional",
                        "status": "unresolved",
                        "applicability": "subsidy_eligible",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert _mapping_blockers("contract_client_copy", mapping, {"identity_status": "待確認"}) == ()
    assert _mapping_blockers("contract_client_copy", mapping, {"identity_status": "補助市民"}) == (
        "contract_pdf_required_mapping_unresolved",
    )


def test_staff_legacy_funding_split_cells_stay_blank_and_whole_obligation_populates_totals(
    tmp_path,
):
    canonical_path = Path(__file__).resolve().parents[6] / "db/templates/contracts/contract_staff_service.json"
    canonical = json.loads(canonical_path.read_text(encoding="utf-8"))
    mapping = tmp_path / "mapping.json"
    split_cells = {}
    for cell in ("B15", "C15"):
        descriptor = canonical["param_mappings"][cell]
        assert descriptor["status"] == "not_applicable"
        assert descriptor["db_key"] == ""
        split_cells[cell] = descriptor
    split_cells.update(
        {
            "B13": canonical["param_mappings"]["B13"],
            "C13": canonical["param_mappings"]["C13"],
            "F10": {"db_key": "staff_payable_total", "requiredness": "required"},
            "B19": {"db_key": "staff_payable_total", "requiredness": "required"},
        }
    )
    mapping.write_text(
        json.dumps({"id": "contract_staff_service", "param_mappings": split_cells}),
        encoding="utf-8",
    )
    template = tmp_path / "contract.xlsx"
    Workbook().save(template)
    facts = {"staff_payable_total": 42000, "staff_payable_due_date": date(2026, 10, 15)}

    assert _mapping_blockers("contract_staff_service", mapping, facts) == ()
    rendered = render_contract_template(
        template_path=template,
        mapping_path=mapping,
        facts=facts,
    )
    worksheet = load_workbook(BytesIO(rendered), data_only=False).active
    for cell in ("B15", "C15"):
        assert worksheet[cell].value is None
    assert worksheet["B13"].value == 42000
    assert worksheet["C13"].value.date() == date(2026, 10, 15)
    assert worksheet["F10"].value == 42000
    assert worksheet["B19"].value == 42000


def test_real_staff_template_clears_legacy_funding_placeholders():
    root = Path(__file__).resolve().parents[6]
    template = root / "db/templates/contracts/staff_service_contract.xlsx"
    mapping = root / "db/templates/contracts/contract_staff_service.json"
    descriptors = json.loads(mapping.read_text(encoding="utf-8"))["param_mappings"]
    facts = {
        descriptor["db_key"]: "測試值"
        for descriptor in descriptors.values()
        if descriptor.get("db_key") and descriptor.get("requiredness") == "required"
    }
    facts.update(
        {
            "case_no": "CASE-1", "staff_name": "服務人員", "client_name": "客戶",
            "assigned_start_date": "2026-09-01", "assigned_end_date": "2026-09-10",
            "service_days": 10, "assignment_service_days": 10, "service_time": "09:00-17:00",
            "service_type": "週休1日", "service_unit_price": 300,
            "staff_payable_total": 24000, "staff_payable_due_date": date(2026, 10, 15),
            "payroll_payment_date": date(2026, 9, 15),
            "client_city": "新竹市", "client_address": "測試地址", "staff_phone": "0900000000",
            "contract_signed_date": "2026-09-01", "__today__": "2026-09-01",
        }
    )

    rendered = render_contract_template(
        template_path=template,
        mapping_path=mapping,
        facts=facts,
    )
    worksheet = load_workbook(BytesIO(rendered), data_only=False).active
    assert worksheet["C11"].value == "預計發薪日"
    assert worksheet["C13"].value.date() == date(2026, 10, 15)
    assert [worksheet[cell].value for cell in ("B13", "B15", "C15")] == [24000, None, None]


def test_real_templates_render_multi_staff_summary_and_personal_service_days():
    root = Path(__file__).resolve().parents[6]
    assignments = (
        {"staff_name": "月嫂甲", "assigned_start_date": date(2026, 9, 1),
         "assigned_end_date": date(2026, 9, 12), "planned_hours": 80},
        {"staff_name": "月嫂乙", "assigned_start_date": date(2026, 9, 13),
         "assigned_end_date": date(2026, 10, 8), "planned_hours": 160},
    )
    summary = _assignment_staff_summary(assignments, 8)

    client_content = render_contract_template(
        template_path=root / "db/templates/contracts/contract_client_copy.xlsx",
        mapping_path=root / "db/templates/contracts/contract_client_copy.json",
        facts={
            "staff_name": summary,
            "service_days": 30,
            "total_hours": 240,
            "service_time": "08:00-16:00",
            "total_employer_self_pay_payable": 120000,
            "email": "corrected@example.test",
        },
    )
    client_sheet = load_workbook(BytesIO(client_content), data_only=False).active
    assert client_sheet["C10"].value == summary
    merged_ranges = {str(item) for item in client_sheet.merged_cells.ranges}
    assert client_sheet["C10"].alignment.wrap_text is True
    assert "C10:E10" in merged_ranges
    assert "F10:G10" in merged_ranges
    assert "E34:G34" in merged_ranges
    assert "B181:D181" in merged_ranges
    assert "E181:G181" in merged_ranges
    assert all(
        getattr(side, "style", None) is None
        for side in (
            client_sheet["E34"].border.left,
            client_sheet["E34"].border.right,
            client_sheet["E34"].border.top,
            client_sheet["E34"].border.bottom,
        )
    )
    assert client_sheet["B181"].alignment.wrap_text is True
    assert client_sheet["F24"].value == 30
    assert client_sheet["F25"].value == 240
    assert client_sheet["E28"].value == "08:00-16:00"
    assert client_sheet["F30"].value == 120000
    assert client_sheet["B38"].value == 120000
    assert client_sheet["E34"].value == "corrected@example.test"

    staff_content = render_contract_template(
        template_path=root / "db/templates/contracts/staff_service_contract.xlsx",
        mapping_path=root / "db/templates/contracts/contract_staff_service.json",
        facts={
            "staff_name": "月嫂甲",
            "service_days": 30,
            "assignment_service_days": 5,
            "service_time": "08:00-16:00",
            "service_unit_price": 500,
            "staff_payable_total": 20000,
        },
    )
    staff_sheet = load_workbook(BytesIO(staff_content), data_only=False).active
    assert staff_sheet["C4"].value == "月嫂甲"
    assert staff_sheet["D6"].value == 30
    assert staff_sheet["G7"].value == 5
    assert staff_sheet["B8"].value == "08:00-16:00"
    assert staff_sheet["B10"].value == 500
    assert [staff_sheet[cell].value for cell in ("F10", "B13", "B19")] == [20000, 20000, 20000]


def test_client_contract_uses_planned_due_dates_and_per_case_virtual_account():
    root = Path(__file__).resolve().parents[6]
    mapping = json.loads((root / "db/templates/contracts/contract_client_copy.json").read_text(encoding="utf-8"))
    assert mapping["param_mappings"]["D36"] == {
        "label": "本案專屬虛擬帳號 (D36)",
        "db_table": "Client Finance per-case virtual account projection",
        "db_key": "client_virtual_account",
        "requiredness": "required",
        "status": "approved",
    }
    assert {
        cell: mapping["param_mappings"][cell]["db_key"]
        for cell in ("C34", "C35", "C36", "C37")
    } == {
        "C34": "deposit_due_date",
        "C35": "first_payment_due_date",
        "C36": "second_payment_due_date",
        "C37": "deposit_due_date",
    }


@pytest.mark.parametrize(
    ("filename", "print_area"),
    [("staff_service_contract.xlsx", "'工作表1'!$A$1:$H$97"), ("contract_client_copy.xlsx", "'客戶契約'!$A$1:$G$185")],
)
def test_contract_templates_print_one_page_wide_without_horizontal_fragment_pages(filename, print_area):
    root = Path(__file__).resolve().parents[6]
    worksheet = load_workbook(root / "db/templates/contracts" / filename).active
    assert str(worksheet.print_area) == print_area
    assert worksheet.page_setup.fitToWidth == 1
    assert worksheet.page_setup.fitToHeight == 0
    assert worksheet.page_setup.scale is None
    assert worksheet.sheet_properties.pageSetUpPr.fitToPage is True


@pytest.mark.parametrize(
    "identity,rule,service_days,daily_hours,total_cap,daily_cap,expected_covered,expected_amount",
    [
        ("社福", "social", 8, 10, 120, 8, 64, 16000),
        ("一般市民", "citizen", 6, 9, 40, 4, 24, 6000),
    ],
)
def test_contract_pricing_projects_daily_subsidy_cap(
    identity, rule, service_days, daily_hours, total_cap, daily_cap,
    expected_covered, expected_amount,
):
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule

    pricing = CasePricingTerms(
        identity, IdentityRule(rule), Decimal(total_cap), HourlyRates(250, 250),
        HourlyRates(250, 250), daily_subsidy_hours=Decimal(daily_cap),
    )
    total_hours = service_days * daily_hours
    facts = {
        "identity_status": identity, "total_hours": total_hours,
        "service_days": service_days, "service_hours_per_day": daily_hours, "floor_fee": 0,
    }
    owners = {"client_finance": "a" * 64}
    _project_subsidy_coverage(facts, owners, pricing)
    assert facts["subsidy_hours"] == expected_covered
    assert facts["projected_subsidy_amount"] == expected_amount
    assert facts["client_finance_self_pay_days"] == Decimal(total_hours - expected_covered) / daily_hours
    assert owners["client_finance"] != "a" * 64


@pytest.mark.parametrize(
    "identity,rule,total_cap,daily_cap,default_rate",
    [("社福", "social", 120, 8, 350), ("一般市民", "citizen", 40, 4, 300)],
)
def test_contract_default_and_bound_pricing_coverage_agree_with_equal_rates(
    identity, rule, total_cap, daily_cap, default_rate,
):
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule

    pricing = CasePricingTerms(
        identity, IdentityRule(rule), Decimal(total_cap),
        HourlyRates(default_rate, default_rate), HourlyRates(default_rate, default_rate),
        daily_subsidy_hours=Decimal(daily_cap),
    )
    facts = {
        "identity_status": identity, "total_hours": 63, "service_days": 7,
        "service_hours_per_day": 9, "floor_fee": 0,
    }
    bound, fallback = dict(facts), dict(facts)
    _project_subsidy_coverage(bound, {}, pricing)
    _project_subsidy_coverage(fallback, {})
    assert bound["subsidy_hours"] == fallback["subsidy_hours"] == min(total_cap, 7 * daily_cap)
    for field in ("projected_subsidy_amount", "client_finance_self_pay_days"):
        assert bound[field] == fallback[field]


def test_contract_pricing_without_daily_facts_keeps_aggregate_fallback():
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule

    pricing = CasePricingTerms(
        "社福", IdentityRule.SOCIAL, Decimal(120), HourlyRates(250, 250),
        HourlyRates(250, 250), daily_subsidy_hours=Decimal(8),
    )
    facts = {"identity_status": "社福", "total_hours": 80, "service_hours_per_day": 10}
    _project_subsidy_coverage(facts, {}, pricing)
    assert facts["subsidy_hours"] == 80
    assert facts["projected_subsidy_amount"] == 20000
    assert facts["client_finance_self_pay_days"] == 0


@pytest.mark.parametrize("pricing_bound", [True, False])
@pytest.mark.parametrize("daily_hours,service_days,daily_overrides,expected_covered,expected_excess", [
    (8, 2, (3, 13), 11, 5),
    (10, 8, (), 64, 16),
])
def test_contract_projection_daily_cap_matches_client_stage_amounts(
    monkeypatch, daily_hours, service_days, daily_overrides, expected_covered, expected_excess, pricing_bound,
):
    from contextlib import nullcontext
    from infrastructure.mysql import contract_full_preview_repository as adapter
    from domains.client_finance.obligation_planning import (
        ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms,
    )
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from shared_kernel.money import MoneyNTD

    case = {"case_no": "CASE-DAILY-CAP", "service_days": service_days, "service_hours_per_day": daily_hours,
            "client_identity_status": "社福", "floor_fee": 0}
    assignment = {"assignment_id": 18, "staff_id": 1, "status": "planned",
                  "planned_hours": Decimal(service_days * daily_hours)}
    finance = ClientFinanceTermsFacts(
        "CASE-DAILY-CAP", 1, daily_hours, MoneyNTD(0),
        tuple(ClientChargeDay(date(2026, 12, 1) + timedelta(days=i), False,
                              service_hours=Decimal(daily_overrides[i]) if daily_overrides else None)
              for i in range(service_days)),
        ClientPaymentTerms(1, MoneyNTD(250), date(2026, 11, 1), date(2026, 12, 1), None), (),
        identity_status="社福", client_service_charge_waived=not pricing_bound,
        pricing=CasePricingTerms(
            "社福", IdentityRule.SOCIAL, Decimal(120), HourlyRates(250, 250),
            HourlyRates(250, 250), daily_subsidy_hours=Decimal(8),
        ) if pricing_bound else None,
    )
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_case_facts", lambda *_: case)
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_assignments", lambda *_: (assignment,))
    monkeypatch.setattr(adapter, "_client_virtual_account", lambda *_: None)
    monkeypatch.setattr(adapter, "select_order", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(adapter, "load_contract_client_finance_facts", lambda *_args, **_kwargs: finance)
    for name in ("_load_client_email", "_load_approved_subsidy_claim"):
        monkeypatch.setattr(adapter, name, lambda *_: None)
    monkeypatch.setattr(adapter, "load_preview_facts", lambda *_: (_ for _ in ()).throw(ValueError("payroll_bootstrap_required")))

    repo = adapter.MySqlFullContractProjectionRepository(SimpleNamespace(cursor=lambda: nullcontext(None)))
    projection = repo.load_client_projection("CASE-DAILY-CAP")
    assert projection.facts["subsidy_hours"] == expected_covered
    assert projection.facts["projected_subsidy_amount"] == expected_covered * (250 if pricing_bound else 350)
    assert projection.facts["client_finance_self_pay_days"] == Decimal(expected_excess) / daily_hours
    assert projection.facts["total_employer_self_pay_payable"] == expected_excess * 250


def test_client_finance_coverage_projection_caps_citizen_subsidy_at_current_limit():
    facts = {
        "identity_status": "一般市民",
        "total_hours": 80,
        "service_hours_per_day": 8,
        "floor_fee": 0,
    }
    owners = {"client_finance": "a" * 64}
    _project_subsidy_coverage(facts, owners)
    assert facts["subsidy_hours"] == 40
    assert facts["client_finance_self_pay_days"] == 5
    assert facts["projected_subsidy_amount"] == 12000
    assert owners["client_finance"] != "a" * 64


@pytest.mark.parametrize(
    ("identity_status", "expected_self_pay_days"),
    [("一般市民", Decimal("15")), ("非市民", Decimal("20"))],
)
def test_client_contract_self_pay_days_follow_uncovered_service_hours(
    identity_status, expected_self_pay_days
):
    facts = {
        "identity_status": identity_status,
        "total_hours": 160,
        "service_hours_per_day": 8,
        "floor_fee": 0,
        "deposit_service_days": 5,
    }

    _project_subsidy_coverage(facts, {"client_finance": "a" * 64})

    assert facts["client_finance_self_pay_days"] == expected_self_pay_days


def test_client_contract_quantity_cells_use_total_service_facts():
    root = Path(__file__).resolve().parents[6]
    mapping_path = root / "db/templates/contracts/contract_client_copy.json"
    mapping = json.loads(
        mapping_path.read_text(
            encoding="utf-8"
        )
    )
    mappings = mapping["param_mappings"]

    for cell in ("B30", "B39"):
        assert mappings[cell]["db_key"] == "service_days"
    assert mappings["D30"]["db_key"] == "total_hours"
    assert mappings["D29"]["db_key"] == "client_hourly_rate"
    assert mappings["E39"]["db_key"] == "service_time"
    assert mappings["B40"]["db_key"] == "projected_subsidy_amount"

    facts = {
        "identity_status": "一般市民", "service_days": 10, "total_hours": 80,
        "service_hours_per_day": 8, "floor_fee": 0, "service_time": "09:00-17:00",
        "subsidy_salary": 9999,
        "client_hourly_rate": Decimal("310"), "assignment_hourly_rate": Decimal("280"),
    }
    _project_subsidy_coverage(facts, {"client_finance": "a" * 64})
    assert facts["client_finance_self_pay_days"] == 5
    content = render_contract_template(
        template_path=root / "db/templates/contracts/contract_client_copy.xlsx",
        mapping_path=mapping_path, facts=facts,
    )
    worksheet = load_workbook(BytesIO(content), data_only=False).active
    assert worksheet["F24"].value == worksheet["B30"].value == worksheet["B39"].value == 10
    assert worksheet["F25"].value == worksheet["D30"].value == 80
    assert worksheet["B25"].value == worksheet["D29"].value == 310
    assert worksheet["E28"].value == worksheet["E39"].value == "09:00-17:00"
    assert worksheet["D39"].value == "服務時段："
    assert worksheet["A40"].value == "預估補助金額"
    assert worksheet["B40"].value == 12000

    facts.pop("projected_subsidy_amount")
    _, warnings, states = _mapping_validation("contract_client_copy", mapping_path, facts)
    assert "contract_pdf_field_missing:B40" in warnings
    assert states["B40"] == "missing"
    content = render_contract_template(
        template_path=root / "db/templates/contracts/contract_client_copy.xlsx",
        mapping_path=mapping_path, facts=facts,
    )
    assert load_workbook(BytesIO(content), data_only=False).active["B40"].value is None


class _PayrollPolicyCursor:
    def execute(self, statement, _parameters=None):
        assert "FROM case_payroll_rate_policy_snapshots" in statement

    def fetchone(self):
        return {
            "policy_version": "approved-rates-v1",
            "policy_kind": "citizen",
            "hourly_rate_ntd": 300,
        }


class _PayrollPolicyConnection:
    class _Context:
        def __enter__(self):
            return _PayrollPolicyCursor()

        def __exit__(self, *_args):
            return False

    def cursor(self):
        return self._Context()


def test_precontract_staff_preview_projects_whole_payable_and_due_date():
    segment = {"id": 71, "staff_id": 8892}
    service_dates = tuple(date(2026, 9, day) for day in range(1, 6))
    plan = {
        "id": 51,
        "segments": (segment,),
        "allocations": tuple((segment, day) for day in service_dates),
    }
    facts = {
        "service_days": 5,
        "service_hours_per_day": Decimal("8.0"),
        "floor_fee": 0,
        "identity_status": "一般市民",
        "total_hours": 40,
        "total_employer_self_pay_payable": 12000,
    }
    owners = {}

    _extend_precontract_staff_payroll(
        _PayrollPolicyConnection(),
        "CASE-1",
        facts,
        owners,
        plan,
        71,
    )

    assert facts["service_unit_price"] == 300
    assert facts["staff_payable_total"] == 12000
    assert facts["staff_payable_due_date"] == date(2026, 10, 15)
    assert facts["payroll_payment_date"] == date(2026, 10, 15)
    assert "payroll" in owners


def test_client_finance_coverage_does_not_invent_subsidy_for_noneligible_identity():
    facts = {"identity_status": "非市民", "total_hours": 80, "floor_fee": 0}
    owners = {"client_finance": "a" * 64}
    _project_subsidy_coverage(facts, owners)
    assert "subsidy_hours" not in facts


class _Cursor:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, *_args):
        return None

    def fetchall(self):
        return self.rows


def test_effective_beclass_email_overrides_original_import_value():
    cursor = _Cursor([{
        "email": "old@example.test",
        "effective_values_json": json.dumps({"email": "new@example.test"}),
    }])

    assert _load_client_email(cursor, "CASE-1") == "new@example.test"


def test_effective_beclass_email_can_remain_missing_without_old_value_fallback():
    cursor = _Cursor([{
        "email": "old@example.test",
        "effective_values_json": json.dumps({"email": None}),
    }])

    assert _load_client_email(cursor, "CASE-1") is None


def test_assignment_service_days_use_planned_service_volume_not_calendar_span():
    assignment = {
        "assigned_start_date": date(2026, 9, 1),
        "assigned_end_date": date(2026, 9, 7),
        "planned_hours": Decimal("40"),
    }

    assert _assignment_service_day_count(assignment, Decimal("8")) == 5


def test_multi_staff_client_summary_keeps_each_segment_and_service_volume():
    assignments = (
        {"staff_name": "月嫂甲", "assigned_start_date": date(2026, 9, 1),
         "assigned_end_date": date(2026, 9, 12), "planned_hours": 80},
        {"staff_name": "月嫂乙", "assigned_start_date": date(2026, 9, 13),
         "assigned_end_date": date(2026, 10, 8), "planned_hours": 160},
    )

    assert _assignment_staff_summary(assignments, 8) == (
        "月嫂甲（2026-09-01～2026-09-12，10天）\n"
        "月嫂乙（2026-09-13～2026-10-08，20天）"
    )


class _PrecontractCursor:
    def __init__(self, segment_end=date(2026, 9, 7)):
        self.rows = ()
        self.segment_end = segment_end

    def execute(self, statement, _parameters=None):
        if "FROM caregiver_matching_plans plan" in statement:
            assert "plan.status IN ('proposed','accepted')" in statement
            assert "matching_response_events" not in statement
            self.rows = ({"id": 51, "status": "proposed"},)
        elif "FROM caregiver_matching_plan_segments segment" in statement:
            self.rows = ({
                "id": 71,
                "staff_id": 8892,
                "assigned_start_date": date(2026, 9, 1),
                "assigned_end_date": self.segment_end,
                "staff_name": "月嫂甲",
                "staff_phone": "0900000000",
            },)
        elif "FROM confirmed_service_date_versions" in statement:
            self.rows = ()
        else:
            raise AssertionError(statement)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class _PrecontractConnection:
    def __init__(self, segment_end=date(2026, 9, 7)):
        self.cursor_instance = _PrecontractCursor(segment_end)

    class _Context:
        def __init__(self, cursor):
            self.cursor = cursor

        def __enter__(self):
            return self.cursor

        def __exit__(self, *_args):
            return False

    def cursor(self):
        return self._Context(self.cursor_instance)


def test_precontract_preview_projects_expected_dates_without_formal_confirmation():
    result = _load_precontract_plan(
        _PrecontractConnection(),
        "CASE-1",
        {"start_date": date(2026, 9, 1), "service_days": 5, "service_type": "週休2日"},
    )

    assert result["id"] == 51
    assert tuple(day for _, day in result["allocations"]) == tuple(
        date(2026, 9, day) for day in (1, 2, 3, 4, 7)
    )


def test_precontract_preview_rejects_expected_dates_outside_current_segments():
    with pytest.raises(FullContractPreviewError) as captured:
        _load_precontract_plan(
            _PrecontractConnection(date(2026, 9, 4)),
            "CASE-1",
            {"start_date": date(2026, 9, 1), "service_days": 5, "service_type": "連續服務"},
        )

    assert captured.value.code == "contract_preview_service_dates_stale"


def test_precontract_preview_keeps_current_plan_when_date_inputs_are_missing():
    result = _load_precontract_plan(
        _PrecontractConnection(),
        "CASE-1",
        {"start_date": None, "service_days": 5, "service_type": "連續服務"},
    )

    assert result["id"] == 51
    assert result["allocations"] == ()


def test_government_claim_item_projection_requires_one_exact_approved_item():
    cursor = _Cursor(
        [
            {
                "id": 7,
                "batch_id": 9,
                "assignment_id": 11,
                "staff_id": 13,
                "claimed_hours": 40,
                "unit_price": 300,
                "requested_amount": 12000,
                "approved_amount": 11800,
                "aggregate_version": 2,
            }
        ]
    )
    result = _load_approved_subsidy_claim(cursor, "CASE-1", 11)
    assert result["claimed_hours"] == 40
    assert result["approved_amount"] == 11800
    assert _load_approved_subsidy_claim(_Cursor(cursor.rows * 2), "CASE-1", 11) is None


def test_case_import_named_projection_is_the_only_multi_birth_source():
    from infrastructure.mysql.contract_full_preview_repository import _common_facts

    facts = _common_facts(
        {
            "case_no": "CASE-1",
            "survey_details": '{"特殊計費:胎數":"雙胞胎"}',
        }
    )
    assert facts["multi_birth_count"] == "雙胞胎"
    assert "survey_details" not in facts


@pytest.mark.parametrize('bank_code', ['807', '812'])
def test_common_facts_projects_the_same_per_case_virtual_account_used_by_reconciliation(monkeypatch, bank_code, tmp_path):
    from infrastructure.mysql.contract_full_preview_repository import _common_facts
    from subsystems.client_finance.virtual_account_resolution import build_client_virtual_account

    monkeypatch.setenv('CLIENT_DEPOSIT_BANK_CODE', bank_code)
    facts = _common_facts({"case_no": "116000157", "survey_details": None})

    account = build_client_virtual_account('116000157')
    assert facts["client_virtual_account"] == f'({bank_code}) {account}'
    mapping, template = _approved_mapping(tmp_path)
    mapping.write_text(json.dumps({'id': 'contract_client_copy', 'param_mappings': {
        'D36': {'db_key': 'client_virtual_account', 'requiredness': 'required'}}}), encoding='utf-8')
    monkeypatch.setattr('subsystems.contract_signing.full_contract_preview.load_approved_template',
        lambda key: SimpleNamespace(template_key=key, mapping_sha256='b'*64, template_sha256='c'*64,
            template_filename=template.name, mapping_path=mapping, template_path=template))
    projection = FullContractOwnerProjection('116000157', ContractPreviewScope.CLIENT, None,
        facts, {'client_finance': 'a'*64})
    result = FullContractPreviewApplication(_Repository(projection)).preview_client('116000157')
    assert result.field_values['D36'] == f'({bank_code}) {account}'
    book = load_workbook(BytesIO(result.workbook_content))
    assert book.active['D36'].value == result.field_values['D36']
    book.close()


def test_contract_bank_code_does_not_create_a_missing_virtual_account(monkeypatch):
    from infrastructure.mysql.contract_full_preview_repository import _common_facts

    monkeypatch.setenv('CLIENT_DEPOSIT_BANK_CODE', '807')
    assert _common_facts({'case_no': '115000157', 'survey_details': None}, None)['client_virtual_account'] is None


def test_staff_preview_requires_exact_assignment_and_uses_no_client_fallback():
    application = FullContractPreviewApplication(
        _Repository(_projection(ContractPreviewScope.STAFF, 7)),
    )

    with pytest.raises(FullContractPreviewError) as captured:
        application.preview_staff("CASE-1", 8)

    assert captured.value.code == "contract_preview_target_not_found"


def test_preview_exposes_mapping_blocker(tmp_path):
    mapping, template = _approved_mapping(tmp_path)
    mapping.write_text(
        json.dumps(
            {
                "id": "contract_client_copy",
                "param_mappings": {
                    "A1": {"db_key": "typed_owner_fact"}
                },
            }
        ),
        encoding="utf-8",
    )
    import subsystems.contract_signing.full_contract_preview as module

    original_loader = module.load_approved_template
    original_mapping = module.approved_template_mapping_path
    module.load_approved_template = lambda key: SimpleNamespace(
        template_key=key,
        mapping_sha256="b" * 64,
        template_sha256="c" * 64,
        template_filename=template.name,
            mapping_path=None, template_path=None,
    )
    module.approved_template_mapping_path = lambda key: mapping
    try:
        result = FullContractPreviewApplication(_Repository(_projection())).preview_client("CASE-1")
    finally:
        module.load_approved_template = original_loader
        module.approved_template_mapping_path = original_mapping
    assert result.ready_to_print is False
    assert result.blockers == ("contract_pdf_required_mapping_unresolved",)


def test_customer_case_information_uses_calculable_holidays_while_contract_preview_stays_step5(monkeypatch):
    from contextlib import nullcontext
    from infrastructure.mysql import contract_full_preview_repository as adapter
    from infrastructure.mysql import order_information_repository as information
    from domains.client_finance.obligation_planning import (
        ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms,
    )
    from shared_kernel.money import MoneyNTD

    case = {
        "case_no": "CASE-HOLIDAY-CARD", "service_days": 2, "service_hours_per_day": 8,
        "client_identity_status": "一般市民", "service_type": "連續服務", "floor_fee": 0,
    }
    assignment = {"assignment_id": 18, "staff_id": 1, "status": "planned", "planned_hours": Decimal("16")}
    step5_finance = ClientFinanceTermsFacts(
        "CASE-HOLIDAY-CARD", 1, 8, MoneyNTD(0),
        (ClientChargeDay(date(2026, 12, 1), False), ClientChargeDay(date(2026, 12, 2), False)),
        ClientPaymentTerms(1, MoneyNTD(300), date(2026, 11, 1), date(2026, 12, 1), None), (),
    )
    fine_finance = ClientFinanceTermsFacts(
        "CASE-HOLIDAY-CARD", 2, 8, MoneyNTD(0),
        (ClientChargeDay(date(2026, 12, 1), True), ClientChargeDay(date(2026, 12, 2), False)),
        ClientPaymentTerms(1, MoneyNTD(300), date(2026, 11, 1), date(2026, 12, 1), None), (),
    )
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_case_facts", lambda *_: case)
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_assignments", lambda *_: (assignment,))
    monkeypatch.setattr(adapter, "_client_virtual_account", lambda *_: None)
    monkeypatch.setattr(adapter, "select_order", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(adapter, "load_contract_client_finance_facts", lambda *_args, **_kwargs: step5_finance)
    monkeypatch.setattr(adapter, "load_calculable_client_finance_facts", lambda *_args, **_kwargs: (fine_finance, None))
    for name in ("_load_client_email", "_load_approved_subsidy_claim"):
        monkeypatch.setattr(adapter, name, lambda *_: None)
    monkeypatch.setattr(adapter, "load_preview_facts", lambda *_args: (_ for _ in ()).throw(ValueError("payroll_bootstrap_required")))

    connection = SimpleNamespace(cursor=lambda: nullcontext(None))
    repo = adapter.MySqlFullContractProjectionRepository(connection)
    contract_proj = repo.load_client_projection("CASE-HOLIDAY-CARD")
    card_proj = repo.load_client_projection("CASE-HOLIDAY-CARD", use_current_order_payments=True)

    # Contract signing stays on Step 5 (2*8*300 = 4800); customer card reads formal holiday fine estimate (3*8*300 = 7200).
    assert contract_proj.facts["total_employer_self_pay_payable"] == 4800
    assert card_proj.facts["total_employer_self_pay_payable"] == 7200

    # Verify load_customer_case_information passes use_current_order_payments=True.
    seen = {}
    monkeypatch.setattr(information, "_apply_explicit_rate_correction", lambda c, row, _: row)
    monkeypatch.setattr(information, "_facts", lambda *_: ({}, {}))
    monkeypatch.setattr(information, "build_formal_information_sections", lambda *_: ())
    class CardCursor:
        def __init__(self):
            self.res = iter([{"case_no": "CASE-HOLIDAY-CARD", "client_name": "測試客戶"}, [{"staff_name": "月嫂A"}]])
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def execute(self, sql, params=()):
            pass
        def fetchone(self):
            return next(self.res)
        def fetchall(self):
            return next(self.res)
    monkeypatch.setattr(
        information, "_merge_contract_payment_facts",
        lambda conn, cn, facts, *, use_current_order_payments=False: seen.setdefault("flag", use_current_order_payments),
    )
    information.MySqlOrderInformationRepository(SimpleNamespace(cursor=lambda: CardCursor())).load_customer_case_information("CASE-HOLIDAY-CARD")
    assert seen["flag"] is True


@pytest.mark.parametrize("reverse", [False, True])
def test_ordered_contract_projects_only_eligible_hours_and_exact_stage_totals(monkeypatch, reverse):
    from contextlib import nullcontext
    from infrastructure.mysql import contract_full_preview_repository as adapter
    from domains.client_finance.obligation_planning import ClientChargeDay, ClientFinanceTermsFacts, ClientPaymentTerms
    from domains.client_finance.ordered_service_pricing import ServicePricingPlan
    from domains.client_finance.pricing_policy import CasePricingTerms, HourlyRates, IdentityRule
    from shared_kernel.money import MoneyNTD

    selfpay = CasePricingTerms("非市民", IdentityRule.NON_CITIZEN, Decimal(0),
                               HourlyRates(0, 350), HourlyRates(0, 320))
    eligible = CasePricingTerms("補助市民", IdentityRule.SOCIAL, Decimal(120),
                                HourlyRates(300, 350), HourlyRates(300, 320), daily_subsidy_hours=Decimal(8))
    plans = (ServicePricingPlan(3, Decimal(24), selfpay), ServicePricingPlan(4, Decimal(8), eligible))
    if reverse:
        plans = plans[::-1]
    dates = tuple(date(2027, 5, 26) + timedelta(days=i) for i in range(7))
    finance = ClientFinanceTermsFacts(
        "CASE-ORDERED", 1, 24, MoneyNTD(0), tuple(ClientChargeDay(day, False) for day in dates),
        ClientPaymentTerms(1, MoneyNTD(350), date(2027, 5, 1), dates[0], None), (),
        identity_status="補助市民", pricing=eligible, ordered_pricing_plans=plans,
    )
    case = {"case_no": "CASE-ORDERED", "service_days": 7, "service_hours_per_day": 24,
            "client_identity_status": "補助市民", "floor_fee": 0}
    assignment = {"assignment_id": 18, "staff_id": 1, "status": "planned", "planned_hours": Decimal(168)}
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_case_facts", lambda *_: case)
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_assignments", lambda *_: (assignment,))
    monkeypatch.setattr(adapter, "_client_virtual_account", lambda *_: None)
    monkeypatch.setattr(adapter, "select_order", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(adapter, "load_contract_client_finance_facts", lambda *_args, **_kwargs: finance)
    for name in ("_load_client_email", "_load_approved_subsidy_claim"):
        monkeypatch.setattr(adapter, name, lambda *_: None)
    monkeypatch.setattr(adapter, "load_preview_facts", lambda *_: (_ for _ in ()).throw(ValueError("payroll_bootstrap_required")))

    projection = adapter.MySqlFullContractProjectionRepository(SimpleNamespace(cursor=lambda: nullcontext(None))).load_client_projection("CASE-ORDERED")
    facts = projection.facts
    assert facts["total_hours"] == 104
    assert facts["subsidy_hours"] == 32
    assert facts["projected_subsidy_amount"] == 9600
    assert facts["client_finance_self_pay_days"] == 3
    assert facts["total_employer_self_pay_payable"] == 25200
    assert sum(facts.get(key) or 0 for key in ("deposit_amount", "first_payment_amount", "second_payment_amount")) == 25200
    assert facts["service_time"] == (
        "第1段 4天×8小時；第2段 3天×24小時" if reverse else "第1段 3天×24小時；第2段 4天×8小時")
    assert "350 元／時" in facts["client_hourly_rate"]
    assert "補助內免自付" in facts["client_hourly_rate"]

    # No formal assignments: the accepted plan uses the same payment candidate
    # and the same subsidy projection, not scalar 7 × 24 hours.
    precontract = {"id": 1, "allocations": tuple(({"id": 1}, day) for day in dates)}
    monkeypatch.setattr(adapter.MySqlContractContextRepository, "load_assignments", lambda *_: ())
    monkeypatch.setattr(adapter, "_load_precontract_plan", lambda *_: precontract)
    pre = adapter.MySqlFullContractProjectionRepository(SimpleNamespace(cursor=lambda: nullcontext(None))).load_client_projection("CASE-ORDERED")
    for key in ("total_hours", "subsidy_hours", "projected_subsidy_amount", "client_finance_self_pay_days",
                "total_employer_self_pay_payable", "service_time", "client_hourly_rate"):
        assert pre.facts[key] == facts[key]
