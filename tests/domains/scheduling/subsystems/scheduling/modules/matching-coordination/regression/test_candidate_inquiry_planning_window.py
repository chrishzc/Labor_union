"""Regression coverage for inquiry versus official service-date windows."""

from datetime import date, timedelta

import pytest

from domains.scheduling.matching_communication import CandidateMatchingError
from infrastructure.mysql.segmented_availability_repository import (
    MySqlSegmentedAvailabilityFactsRepository,
)
from subsystems.scheduling import segmented_availability_query as query


def _repository_facts(monkeypatch, *, start_date="2026-09-01", end_date="2026-09-03", service_days=3,
                      service_type=None, rest_dates=None, candidate_inquiry=False):
    repository = MySqlSegmentedAvailabilityFactsRepository(lambda: None, candidate_inquiry=candidate_inquiry)
    loaded_windows = []
    monkeypatch.setattr(
        repository,
        "_load_confirmed_service_dates",
        lambda _cursor, _case_no: [{"service_date": "2026-08-01"}],
    )
    monkeypatch.setattr(
        repository,
        "_load_active_staff",
        lambda _cursor: [{"id": 12, "name": "月嫂甲"}],
    )

    def load_window(_cursor, window_start, window_end):
        loaded_windows.append((window_start, window_end))
        return []

    for name in (
        "_load_assignments",
        "_load_assignment_schedule_rows",
        "_load_legacy_schedule_rows",
        "_load_buffer_rows",
        "_load_active_lock_rows",
        "_load_waiting_buffer_rows",
        "_load_staff_unavailability_rows",
    ):
        monkeypatch.setattr(repository, name, load_window)

    for name in ("_load_recommended_plan_rows", "_load_candidate_contact_rows"):
        monkeypatch.setattr(repository, name, lambda cursor, _case, start, end: load_window(cursor, start, end))

    monkeypatch.setattr(
        "infrastructure.mysql.segmented_availability_repository.load_historical_reservation_rows",
        lambda _cursor, **_kwargs: [],
    )

    order = {
        "case_no": "CASE-RECONTACT",
        "status": "洽談中",
        "start_date": start_date,
        "end_date": end_date,
        "service_days": service_days,
        "service_type": service_type,
        "custom_rest_dates": rest_dates,
        "scheduling_version": 4,
        "requires_cooking": None,
    }
    return repository._load_negotiation_facts(object(), order), loaded_windows


def test_inquiry_projects_missing_end_from_orders_terms_without_confirming_dates(monkeypatch):
    facts, loaded_windows = _repository_facts(monkeypatch, end_date=None)
    assert facts["order"]["end_date"] == date(2026, 9, 3)
    result = query.search_candidate_inquiry_availability(
        "CASE-RECONTACT", [], "2026-08-31",
        facts_port=type("Facts", (), {"load_case_facts": lambda _self, _case_no: facts})(),
        filter_policy={"preferred_service_days": False, "daily_service_hours": False},
    )
    assert result["planned_end_date"] == "2026-09-03"
    assert result["candidate_options"][0]["required_service_dates"] == [
        "2026-09-01", "2026-09-02", "2026-09-03",
    ]
    assert facts["confirmed_service_dates"] == [{"service_date": "2026-08-01"}]
    assert set(loaded_windows) == {
        ("2026-08-01", "2026-09-03"),
        ("2026-07-31", "2026-09-04"),
    }


def test_missing_planned_end_uses_the_same_rest_rules_as_contract_dates(monkeypatch):
    facts, _ = _repository_facts(monkeypatch, end_date=None, service_days=5,
                                 service_type="週休2日", rest_dates='["2026-09-02"]',
                                 candidate_inquiry=True)
    assert facts["order"]["end_date"] == date(2026, 9, 8)
    assert facts["confirmed_service_dates"] == [{"service_date": "2026-08-01"}]


@pytest.mark.parametrize(("start", "end", "code"), [
    (None, None, "candidate_inquiry_dates_missing"),
    ("0000-00-00", "2026-09-03", "candidate_inquiry_dates_invalid"),
    ("2026-09-01", "2026-02-29", "candidate_inquiry_dates_invalid"),
    ("2026-09-01", "2026-08-31", "candidate_inquiry_dates_invalid"),
    ("2026-09-01", "2026-10-31", "candidate_inquiry_dates_too_long"),
])
def test_candidate_inquiry_rejects_unusable_orders_planning_dates(monkeypatch, start, end, code):
    with pytest.raises(CandidateMatchingError, match=code):
        _repository_facts(monkeypatch, start_date=start, end_date=end, candidate_inquiry=True)


def test_candidate_inquiry_rejects_selected_person_missing_from_active_roster(monkeypatch):
    facts, _ = _repository_facts(monkeypatch, candidate_inquiry=True)
    facts_port = type("Facts", (), {"load_case_facts": lambda _self, _case_no: facts})()
    with pytest.raises(CandidateMatchingError, match="candidate_staff_not_active"):
        query.search_candidate_inquiry_availability(
            "CASE-RECONTACT", [{"staff_id": 19}], "2026-08-31", facts_port=facts_port,
        )


def test_candidate_inquiry_keeps_current_order_window_while_loading_old_conflicts(
    monkeypatch,
):
    facts, loaded_windows = _repository_facts(monkeypatch)

    result = query.search_candidate_inquiry_availability(
        "CASE-RECONTACT",
        [{"start_date": "2026-09-01", "end_date": "2026-09-03"}],
        "2026-08-31",
        facts_port=type(
            "Facts",
            (),
            {"load_case_facts": lambda _self, _case_no: facts},
        )(),
        filter_policy={"preferred_service_days": False, "daily_service_hours": False},
    )

    assert facts["order"]["start_date"] == "2026-09-01"
    assert facts["order"]["end_date"] == "2026-09-03"
    assert set(loaded_windows) == {
        ("2026-08-01", "2026-09-03"),
        ("2026-07-31", "2026-09-04"),
    }
    assert result["candidate_options"][0]["required_service_dates"] == [
        "2026-09-01",
        "2026-09-02",
        "2026-09-03",
    ]
    assert result["candidate_options"][0]["full_case_coverage"] is True


def test_official_search_still_projects_confirmed_dates_outside_order_window(monkeypatch):
    facts, _loaded_windows = _repository_facts(monkeypatch)
    facts["confirmed_service_dates"] = [
        {"service_date": "2026-08-01"},
        {"service_date": "2026-08-02"},
        {"service_date": "2026-09-03"},
    ]
    captured = {}

    def derive(**kwargs):
        captured.update(kwargs)
        return {
            "validated_input": {
                "planned_start_date": kwargs["planned_start_date"],
                "planned_end_date": kwargs["planned_end_date"],
            },
            "complete_combinations": [],
            "segment_candidates": [],
            "conflicts": [],
        }

    monkeypatch.setattr(query, "derive_segment_availability", derive)
    query.search_segmented_caregiver_availability(
        "CASE-RECONTACT",
        1,
        [],
        "2026-08-31",
        facts_port=type(
            "Facts",
            (),
            {"load_case_facts": lambda _self, _case_no: facts},
        )(),
        filter_policy={
            "region": False,
            "preferred_service_days": False,
            "cooking": False,
            "daily_service_hours": False,
        },
    )

    assert captured["planned_start_date"] == "2026-08-01"
    assert captured["planned_end_date"] == "2026-09-03"


def test_official_search_accepts_the_full_orders_selectable_range(monkeypatch):
    facts, _loaded_windows = _repository_facts(monkeypatch)
    facts["order"].update({
        "start_date": "2026-12-01",
        "end_date": "2026-12-20",
        "service_days": 20,
    })
    service_dates = tuple(
        date(2026, 12, 1) + timedelta(days=offset) for offset in range(19)
    ) + (date(2027, 2, 3),)
    facts["confirmed_service_dates"] = [
        {"service_date": value.isoformat()} for value in service_dates
    ]
    captured = {}

    def derive(**kwargs):
        captured.update(kwargs)
        return {
            "validated_input": {
                "planned_start_date": kwargs["planned_start_date"],
                "planned_end_date": kwargs["planned_end_date"],
            },
            "complete_combinations": [],
            "segment_candidates": [],
            "conflicts": [],
        }

    monkeypatch.setattr(query, "derive_segment_availability", derive)
    query.search_segmented_caregiver_availability(
        "CASE-RECONTACT",
        1,
        [],
        "2026-11-30",
        facts_port=type(
            "Facts",
            (),
            {"load_case_facts": lambda _self, _case_no: facts},
        )(),
        filter_policy={
            "region": False,
            "preferred_service_days": False,
            "cooking": False,
            "daily_service_hours": False,
        },
    )

    assert captured["planned_start_date"] == "2026-12-01"
    assert captured["planned_end_date"] == "2027-02-03"


def _inquiry(facts):
    class Facts:
        def load_case_facts(self, _case_no):
            return facts

    return query.search_candidate_inquiry_availability(
        "CASE-RECONTACT", [], "2026-08-31", facts_port=Facts(),
        include_assignment_dates=True,
        filter_policy={"preferred_service_days": False, "daily_service_hours": False},
    )


def _negotiation(case_no, start="2026-09-01", end="2026-09-03"):
    return {"case_no": case_no, "staff_id": 12, "assigned_start_date": start, "assigned_end_date": end}


def test_inquiry_advisories_are_nonblocking_and_deduplicate_same_case_day(monkeypatch):
    facts, _ = _repository_facts(monkeypatch, candidate_inquiry=True)
    baseline = _inquiry(facts)
    facts["recommended_plan_rows"] = [_negotiation("RECOMMENDED"), _negotiation("CASE-RECONTACT")]
    facts["candidate_contact_rows"] = [_negotiation(case) for case in
                                      ("RECOMMENDED", "LOCKED", "INQUIRY", "CASE-RECONTACT")]
    facts["active_lock_rows"] = [
        {"case_no": "LOCKED", "staff_id": 12, "lock_date": "2026-09-02", "active_marker": 1},
    ]
    result = _inquiry(facts)
    assert result["candidate_options"] == baseline["candidate_options"]
    assert result["complete_combinations"] == baseline["complete_combinations"]
    seen = {(row.get("case_no"), row["work_date"], row["reason_code"]) for row in result["conflicts"]}
    assert seen == {
        *(("RECOMMENDED", day, "recommended_pending_deposit") for day in ("2026-09-01", "2026-09-02", "2026-09-03")),
        *(("INQUIRY", day, "candidate_contact_active") for day in ("2026-09-01", "2026-09-02", "2026-09-03")),
        ("LOCKED", "2026-09-01", "candidate_contact_active"),
        ("LOCKED", "2026-09-02", "active_lock"),
        ("LOCKED", "2026-09-03", "candidate_contact_active"),
    }


@pytest.mark.parametrize(("field", "extra", "reason"), [
    ("schedule_rows", {"assignment_id": 3, "source_confirmed": False}, "schedule"),
    ("schedule_rows", {"assignment_id": None, "source_confirmed": False}, "schedule"),
    ("schedule_rows", {"assignment_id": 3, "service_hours_override": 4}, "requires_review"),
    ("legacy_schedule_rows", {}, "legacy_schedule"),
    ("assignments", {"id": 3}, "assignment"),
])
def test_inquiry_missing_times_keep_real_conflicts_without_blanket_downgrade(monkeypatch, field, extra, reason):
    facts, _ = _repository_facts(monkeypatch, candidate_inquiry=True)
    assert _inquiry(facts)["conflicts"] == []
    facts[field] = [{
        **_negotiation("OTHER", "2026-09-02", "2026-09-02"), "work_date": "2026-09-02", **extra,
    }]
    conflicts = _inquiry(facts)["conflicts"]
    assert [(row["work_date"], row["reason_code"]) for row in conflicts if row.get("case_no") == "OTHER"] == [
        ("2026-09-02", reason),
    ]


def test_database_advisory_readers_filter_case_status_period_and_active_lock():
    import sqlite3

    data = sqlite3.connect(":memory:")
    data.row_factory = sqlite3.Row
    data.executescript("""
        CREATE TABLE orders (case_no TEXT, status TEXT, service_start_time TEXT,
                             service_end_time TEXT, service_end_day_offset INTEGER);
        CREATE TABLE confirmed_service_date_versions (id INTEGER, case_no TEXT, is_current INTEGER);
        CREATE TABLE confirmed_service_date_days (confirmed_version_id INTEGER, service_date TEXT, ordinal INTEGER);
        CREATE TABLE caregiver_matching_plans (id INTEGER, case_no TEXT, status TEXT, is_active INTEGER);
        CREATE TABLE caregiver_matching_plan_segments (plan_id INTEGER, staff_id INTEGER,
                                                       assigned_start_date TEXT, assigned_end_date TEXT);
        CREATE TABLE caregiver_availability_locks (plan_id INTEGER, status TEXT, is_active INTEGER);
        CREATE TABLE caregiver_candidate_contact_pools (id INTEGER, case_no TEXT);
        CREATE TABLE caregiver_candidate_contact_entries (pool_id INTEGER, staff_id INTEGER, status TEXT,
            active_marker INTEGER, service_start_date TEXT, service_end_date DATE);
        INSERT INTO orders (case_no,status) VALUES
            ('CURRENT','洽談中'),('PROPOSED','洽談中'),('LOCKED','洽談中'),('PAST','洽談中'),
            ('INACTIVE','洽談中'),('CONFIRMED','訂單成立'),('CONTACT','洽談中');
        INSERT INTO caregiver_matching_plans VALUES
            (1,'CURRENT','draft',1),(2,'PROPOSED','proposed',1),(3,'LOCKED','proposed',1),
            (4,'PAST','draft',1),(5,'INACTIVE','proposed',0),(6,'CONFIRMED','proposed',1);
        INSERT INTO caregiver_matching_plan_segments
            SELECT id,12,CASE id WHEN 4 THEN '2026-08-01' ELSE '2026-09-03' END,
                         CASE id WHEN 4 THEN '2026-08-03' ELSE '2026-09-05' END
            FROM caregiver_matching_plans;
        INSERT INTO caregiver_availability_locks VALUES (2,'released',NULL),(3,'active',1);
        INSERT INTO caregiver_candidate_contact_pools VALUES
            (1,'CURRENT'),(2,'CONTACT'),(3,'INACTIVE'),(4,'CONFIRMED'),(5,'PAST');
        INSERT INTO caregiver_candidate_contact_entries VALUES
            (1,12,'active',1,'2026-09-01','2026-09-03'),(2,12,'selected',1,'2026-09-01','2026-09-03'),
            (3,12,'withdrawn',NULL,'2026-09-01','2026-09-03'),(4,12,'active',1,'2026-09-01','2026-09-03'),
            (5,12,'active',1,'2026-08-01','2026-08-03');
    """)

    class Cursor:
        def execute(self, sql, params):
            self.rows = data.execute(sql.replace("%s", "?"), params).fetchall()

        def fetchall(self):
            return [dict(row) for row in self.rows]

    repo = MySqlSegmentedAvailabilityFactsRepository(lambda: None)
    try:
        assert [row["case_no"] for row in repo._load_recommended_plan_rows(
            Cursor(), "CURRENT", "2026-09-01", "2026-09-03",
        )] == ["PROPOSED"]
        assert [row["case_no"] for row in repo._load_candidate_contact_rows(
            Cursor(), "CURRENT", "2026-09-01", "2026-09-03",
        )] == ["CONTACT"]
    finally:
        data.close()
