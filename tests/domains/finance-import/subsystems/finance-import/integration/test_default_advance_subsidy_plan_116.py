"""Unit tests for ROC 116+ default scheme='advance' subsidy plan seeding."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from domains.client_finance.subsidy_coverage import (
    SYSTEM_DEFAULT_ADVANCE_OPERATION_PREFIX,
    SYSTEM_DEFAULT_SUBSIDY_PLAN_ACTOR,
    is_default_advance_case_no,
    should_seed_default_advance_subsidy_plan,
)
from infrastructure.mysql import government_subsidy_period_repository
from infrastructure.mysql.accounting_workspace_repository import _subsidy_plan_event
from infrastructure.mysql.automatic_client_accounting import ensure_default_advance_subsidy_plan


@pytest.mark.parametrize(
    ("case_no", "expected"),
    [
        ("116000001", True),
        ("116999999", True),
        ("117000001", True),
        ("115000999", False),
        ("114000054", False),
        ("A116001", False),
        ("a116001", False),
        ("", False),
    ],
)
def test_is_default_advance_case_no(case_no: str, expected: bool) -> None:
    assert is_default_advance_case_no(case_no) is expected


def test_should_seed_default_advance_subsidy_plan_guards() -> None:
    assert should_seed_default_advance_subsidy_plan(
        case_no="116000001", identity_status="一般市民", subsidy_ntd=12000,
        full_subsidy=False, existing_plan_version=0,
    ) is True
    # Full subsidy must never be seeded as advance.
    assert should_seed_default_advance_subsidy_plan(
        case_no="116000002", identity_status="弱勢市民", subsidy_ntd=36000,
        full_subsidy=True, existing_plan_version=0,
    ) is False
    # Unknown full_subsidy stays conservative.
    assert should_seed_default_advance_subsidy_plan(
        case_no="116000003", identity_status="一般市民", subsidy_ntd=12000,
        full_subsidy=None, existing_plan_version=0,
    ) is False
    # Non-citizen or zero subsidy must not seed.
    assert should_seed_default_advance_subsidy_plan(
        case_no="A116001", identity_status="非市民", subsidy_ntd=0,
        full_subsidy=False, existing_plan_version=0,
    ) is False
    assert should_seed_default_advance_subsidy_plan(
        case_no="116000004", identity_status="一般市民", subsidy_ntd=0,
        full_subsidy=False, existing_plan_version=0,
    ) is False
    # ROC 115 stays untouched.
    assert should_seed_default_advance_subsidy_plan(
        case_no="115000999", identity_status="一般市民", subsidy_ntd=12000,
        full_subsidy=False, existing_plan_version=0,
    ) is False
    # Existing events are never overwritten.
    assert should_seed_default_advance_subsidy_plan(
        case_no="116000001", identity_status="一般市民", subsidy_ntd=12000,
        full_subsidy=False, existing_plan_version=1,
    ) is False


def test_ensure_default_advance_subsidy_plan_idempotent_and_strict_guards(monkeypatch) -> None:
    events: dict[str, list[tuple]] = {}

    class _FakeCursor:
        def __init__(self):
            self.connection = object()
            self.rowcount = 0
            self._last = None
            self.executed: list[tuple[str, tuple]] = []

        def execute(self, sql: str, params: tuple = ()):
            self.executed.append((sql, params))
            if sql.startswith("SELECT version FROM finance_case_subsidy_plan_events"):
                case_no = params[0]
                rows = events.get(case_no, [])
                self._last = {"version": rows[-1][1]} if rows else None
                self.rowcount = 1 if self._last else 0
            elif sql.startswith("INSERT IGNORE INTO finance_case_subsidy_plan_events"):
                case_no, actor, op_key = params
                rows = events.setdefault(case_no, [])
                if any(r[1] == 1 for r in rows):
                    self.rowcount = 0
                else:
                    rows.append((case_no, 1, "advance", actor, op_key))
                    self.rowcount = 1

        def fetchone(self):
            return self._last

    subsidy_by_case = {
        "116000001": 12000,
        "116000002": 36000,
        "A116001": 0,
        "115000999": 12000,
    }
    monkeypatch.setattr(
        government_subsidy_period_repository,
        "query_case_subsidy_amount",
        lambda _conn, case_no, **_kw: SimpleNamespace(amount_ntd=subsidy_by_case[case_no]),
    )

    def _facts(identity_status: str, *, full_subsidy: bool):
        return SimpleNamespace(
            identity_status=identity_status,
            pricing=SimpleNamespace(is_full_subsidy=lambda _h, *, floor_fee: full_subsidy),
            total_charge_hours=Decimal(240),
            floor_fee=SimpleNamespace(amount=0),
            client_service_charge_waived=full_subsidy,
        )

    cursor = _FakeCursor()

    # 1. Eligible 116000001 -> seeds version=1 advance
    assert ensure_default_advance_subsidy_plan(cursor, "116000001", facts=_facts("一般市民", full_subsidy=False)) is True
    assert events["116000001"] == [
        ("116000001", 1, "advance", SYSTEM_DEFAULT_SUBSIDY_PLAN_ACTOR, f"{SYSTEM_DEFAULT_ADVANCE_OPERATION_PREFIX}:116000001"),
    ]

    # 2. Idempotent replay -> no duplicate insert
    before_len = len(cursor.executed)
    assert ensure_default_advance_subsidy_plan(cursor, "116000001", facts=_facts("一般市民", full_subsidy=False)) is False
    assert len(events["116000001"]) == 1
    assert all("INSERT" not in sql for sql, _ in cursor.executed[before_len:])

    # 3. Full-subsidy 116000002 -> not seeded
    assert ensure_default_advance_subsidy_plan(cursor, "116000002", facts=_facts("弱勢市民", full_subsidy=True)) is False
    assert "116000002" not in events

    # 4. Non-citizen A116001 and ROC 115 -> short-circuit with zero SQL
    before_short = len(cursor.executed)
    assert ensure_default_advance_subsidy_plan(cursor, "A116001", facts=_facts("非市民", full_subsidy=False)) is False
    assert ensure_default_advance_subsidy_plan(cursor, "115000999", facts=_facts("一般市民", full_subsidy=False)) is False
    assert len(cursor.executed) == before_short

    # 5. Event decoding remains compatible with manual/bank/receipt API & Zod schema
    decoded = _subsidy_plan_event({
        "version": 1,
        "scheme": "advance",
        "actor": SYSTEM_DEFAULT_SUBSIDY_PLAN_ACTOR,
        "operation_key": f"{SYSTEM_DEFAULT_ADVANCE_OPERATION_PREFIX}:116000001",
        "created_epoch": 1797724800,
    })
    assert (decoded.version, decoded.scheme, decoded.actor, decoded.source) == (
        1, "advance", "system_default", "manual",
    )
