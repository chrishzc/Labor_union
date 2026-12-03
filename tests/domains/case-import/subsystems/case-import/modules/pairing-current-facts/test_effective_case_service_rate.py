"""Effective BeClass birth-count corrections drive the shared service rate."""

from datetime import date

import pytest

from infrastructure.mysql.effective_case_service_rate import (
    load_explicit_case_service_rate,
)


class _Cursor:
    def __init__(self, responses):
        self._responses = iter(responses)
        self._current = None
        self.statements = []

    def execute(self, statement, parameters):
        self.statements.append((" ".join(statement.split()), parameters))
        self._current = next(self._responses)

    def fetchone(self):
        return self._current

    def fetchall(self):
        return self._current


def test_explicit_twins_correction_resolves_the_effective_450_policy():
    cursor = _Cursor(
        [
            {
                "identity_status": "一般市民",
                "start_date": date(2026, 10, 1),
                "effective_values_json": '{"multi_birth_count":"雙胞胎"}',
            },
            (
                {
                    "policy_version": "2026-twins",
                    "policy_kind": "twins",
                    "hourly_rate_ntd": 450,
                },
            ),
        ]
    )

    result = load_explicit_case_service_rate(cursor, "CASE-450", lock=True)

    assert result is not None
    assert result.multi_birth_count == "雙胞胎"
    assert result.policy_kind == "twins"
    assert result.hourly_rate_ntd == 450
    assert all("FOR UPDATE" in statement for statement, _ in cursor.statements)


def test_missing_explicit_birth_count_keeps_the_existing_rate_snapshot():
    cursor = _Cursor(
        [
            {
                "identity_status": "一般市民",
                "start_date": date(2026, 10, 1),
                "effective_values_json": '{"phone":"0912345678"}',
            }
        ]
    )

    assert load_explicit_case_service_rate(cursor, "CASE-300") is None
    assert len(cursor.statements) == 1


def test_undated_client_rate_resolves_only_the_cases_bound_policy_version():
    source = {
        "identity_status": "補助市民", "start_date": None,
        "effective_values_json": '{"multi_birth_count":"雙胞胎"}',
    }
    with pytest.raises(ValueError, match="planned_service_start_date_required"):
        load_explicit_case_service_rate(_Cursor([source]), "CASE-NO-DATE")
    cursor = _Cursor([source, ({
        "policy_version": "bound-v1", "policy_kind": "twins", "hourly_rate_ntd": 450,
    },)])
    rate = load_explicit_case_service_rate(
        cursor, "CASE-NO-DATE", lock=True, use_bound_policy_without_start=True,
    )
    assert (rate.policy_version, rate.hourly_rate_ntd) == ("bound-v1", 450)
    statement, parameters = cursor.statements[1]
    assert "policy.policy_version=snapshot.policy_version" in statement
    assert "FOR UPDATE" in statement
    assert parameters == ("CASE-NO-DATE", "twins")


def test_overlapping_effective_rate_policies_fail_closed():
    cursor = _Cursor(
        [
            {
                "identity_status": "一般市民",
                "start_date": date(2026, 10, 1),
                "effective_values_json": '{"multi_birth_count":"雙胞胎"}',
            },
            (
                {"policy_version": "a", "policy_kind": "twins", "hourly_rate_ntd": 450},
                {"policy_version": "b", "policy_kind": "twins", "hourly_rate_ntd": 450},
            ),
        ]
    )

    with pytest.raises(ValueError, match="payroll_rate_policy_not_found"):
        load_explicit_case_service_rate(cursor, "CASE-AMBIGUOUS")


def test_dated_client_rate_prefers_bound_policy_snapshot_when_present():
    source = {
        "identity_status": "一般市民",
        "start_date": date(2026, 12, 10),
        "effective_values_json": '{"multi_birth_count":"單胞胎"}',
    }
    cursor = _Cursor([source, ({
        "policy_version": "approved-rates-v1", "policy_kind": "citizen", "hourly_rate_ntd": 300,
    },)])
    rate = load_explicit_case_service_rate(
        cursor, "115000002", use_bound_policy_without_start=True,
    )
    assert rate is not None
    assert (rate.policy_version, rate.policy_kind, rate.hourly_rate_ntd) == ("approved-rates-v1", "citizen", 300)
    assert len(cursor.statements) == 2
    assert "case_payroll_rate_policy_snapshots" in cursor.statements[1][0]
