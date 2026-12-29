"""
File: test_service_before_replacement_loader.py
Description: 驗證 RPRE production loader 的 BusinessClock、scenario 與 Matching source fail-closed 邊界。
"""

from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest

from domains.scheduling.service_before_replacement import (
    ReplacementRootIdentity,
    ReplacementRootKind,
    ReplacementResumeStep,
    ReplacementScenario,
    SuccessorRoundFact,
)
from infrastructure.mysql.service_before_replacement_loader import (
    MySqlServiceBeforeReplacementLoader,
    ServiceBeforeReplacementSourceUnavailable,
    _matching_sources_match_current,
    _mysql_time,
    _recipient_delivery_identity_present,
    _validate_exact_plan_segments,
    _validate_matching_event_binding,
    _validate_signback_row,
)
from infrastructure.mysql.matching_coordination_facts_adapter import (
    MatchingCoordinationFactsAdapterError,
    SOURCE_ORDER,
)
from shared_kernel.clock import FixedBusinessClock
from shared_kernel.fingerprints import fingerprint_payload


class _Loader(MySqlServiceBeforeReplacementLoader):
    def __init__(self, current_time):
        super().__init__(object(), object(), FixedBusinessClock(current_time))

    def _scheduling_base(self, case_no, *, for_update):
        assert case_no == "CASE-1"
        assert for_update is False
        return (
            {
                "service_start_time": time(8),
                "generation_id": 17,
                "generation_number": 4,
                "aggregate_version": 8,
                "prior_event_identity": "scheduling-rebuild-event:CASE-1:23",
                "event_version": 6,
            },
            (
                {"assignment_id": 31, "staff_id": 5, "assignment_sequence": 1, "assignment_status": "planned", "schedule_id": 41, "work_date": date(2026, 8, 27), "is_work_day": 1, "effective_marker": 1},
                {"assignment_id": 31, "staff_id": 5, "assignment_sequence": 1, "assignment_status": "planned", "schedule_id": 42, "work_date": date(2026, 8, 29), "is_work_day": 1, "effective_marker": 1},
            ),
        )

    def _scenario_roots(self, case_no, scenario, base, schedules, *, for_update):
        assert scenario is ReplacementScenario.R01
        return (
            ReplacementRootIdentity(ReplacementRootKind.CANDIDATE_BINDING, "pool:set", case_no),
            ReplacementRootIdentity(ReplacementRootKind.WILLINGNESS, "willingness:set", case_no),
        )

    def _candidate_reuse(self, case_no, base, *, for_update):
        return None


def test_loader_uses_explicit_scenario_and_only_started_official_moments():
    request = SimpleNamespace(
        case_no="CASE-1",
        scenario=ReplacementScenario.R01,
        reason="人工換人",
        evidence=("ticket:1",),
    )
    facts = _Loader(datetime(2026, 8, 28, 9, tzinfo=timezone.utc)).load_facts(
        request, for_update=False
    )

    assert facts.scenario is ReplacementScenario.R01
    assert facts.actual_service_dates == (date(2026, 8, 27),)
    assert date(2026, 8, 29) not in facts.actual_service_dates
    assert facts.prior_event_identity == "scheduling-rebuild-event:CASE-1:23"
    assert facts.replacement_reason == "人工換人"


def test_started_service_referral_does_not_require_an_old_matching_snapshot():
    class Loader(_Loader):
        def _candidate_reuse(self, *args, **kwargs):
            raise ServiceBeforeReplacementSourceUnavailable("replacement_matching_matching_criteria_snapshot_unavailable")

    request = SimpleNamespace(case_no="CASE-1", scenario=ReplacementScenario.R01)
    facts = Loader(datetime(2026, 8, 28, 9, tzinfo=timezone.utc)).load_facts(request, for_update=False)
    from domains.scheduling.service_before_replacement import preview_service_before_replacement, ReplacementOutcome
    candidate = preview_service_before_replacement(facts)
    assert candidate.outcome is ReplacementOutcome.SUBSTITUTION_REFERRAL
    assert candidate.blockers == ("actual_service_exists",)
    assert facts.actual_service_proof.service_dates == (date(2026, 8, 27),)
    assert facts.candidate_pool_reuse is None


def test_unstarted_replacement_still_requires_current_matching_facts():
    class Loader(_Loader):
        def _candidate_reuse(self, *args, **kwargs):
            raise ServiceBeforeReplacementSourceUnavailable("replacement_matching_matching_criteria_snapshot_unavailable")

    request = SimpleNamespace(case_no="CASE-1", scenario=ReplacementScenario.R01)
    with pytest.raises(ServiceBeforeReplacementSourceUnavailable, match="matching_criteria_snapshot_unavailable"):
        Loader(datetime(2026, 8, 26, 9, tzinfo=timezone.utc)).load_facts(request, for_update=False)


def test_r04_committed_successor_reads_immutable_history_without_rechecking_retired_schedule():
    successor = SuccessorRoundFact(
        "CASE-1",
        "successor-round:CASE-1:7",
        "replacement-generation:CASE-1:7",
        "replacement-event:CASE-1:7",
        7,
        9,
        1,
        None,
        ReplacementResumeStep.STEP_4,
    )

    class Loader(MySqlServiceBeforeReplacementLoader):
        def _scheduling_base(self, case_no, *, for_update):
            return ({
                "service_start_time": time(8), "generation_id": 70,
                "generation_number": 7, "aggregate_version": 7,
                "prior_event_identity": successor.event_identity, "event_version": 9,
            }, ())

        def _successor_round(self, case_no, *, base=None, expected_scenario, for_update):
            assert expected_scenario is ReplacementScenario.R04
            return successor

        def _successor_prior(self, case_no, base, for_update):
            return {
                "prior_generation_identity": "scheduling-generation:CASE-1:6:6",
                "prior_event_identity": "scheduling-rebuild-event:CASE-1:6",
                "expected_aggregate_version": 6,
                "expected_generation_version": 6,
                "expected_event_version": 8,
            }

        def _completed_r04_roots(self, case_no, loaded_successor, *, for_update):
            assert loaded_successor == successor
            return (
                (ReplacementRootIdentity(ReplacementRootKind.SUCCESSOR_ROUND, successor.round_identity, case_no),),
                tuple(
                    ReplacementRootIdentity(kind, f"{kind.value}:old", case_no, current=False)
                    for kind in (
                        ReplacementRootKind.EFFECTIVE_GENERATION,
                        ReplacementRootKind.ASSIGNMENT,
                        ReplacementRootKind.OFFICIAL_SCHEDULE,
                    )
                ),
            )

        def _started_service_dates(self, base, schedules):
            return ()

    facts = Loader(object(), object()).load_facts(
        SimpleNamespace(case_no="CASE-1", scenario=ReplacementScenario.R04),
        for_update=False,
    )

    assert facts.successor_round == successor
    assert facts.current_roots[0].root_id == successor.round_identity
    assert len(facts.retained_history) == 3
    assert facts.candidate_pool_reuse is None


def test_mysql_time_normalizes_driver_timedelta_without_changing_wall_time():
    assert _mysql_time(timedelta(hours=9, minutes=30)) == time(9, 30)


def test_loader_rejects_request_without_explicit_scenario():
    with pytest.raises(
        ServiceBeforeReplacementSourceUnavailable,
        match="replacement_scenario_invalid",
    ):
        _Loader(datetime(2026, 8, 28, 9, tzinfo=timezone.utc)).load_facts(
            SimpleNamespace(case_no="CASE-1", scenario=None), for_update=False
        )


def test_r03_apply_locks_staff_mutex_before_loading_fresh_owner_roots(monkeypatch):
    from infrastructure.mysql import service_before_replacement_loader as module

    order = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Connection:
        def cursor(self):
            return Cursor()

    class Loader(MySqlServiceBeforeReplacementLoader):
        def _scheduling_base(self, case_no, *, for_update):
            order.append("case_aggregate")
            return ({
                "generation_id": 17,
                "generation_number": 1,
                "aggregate_version": 1,
                "prior_event_identity": "scheduling-rebuild-event:CASE-1:1",
                "event_version": 1,
                "service_start_time": time(8),
            }, ())

        def _preflight_r03_staff_ids(self, case_no):
            order.append("preflight")
            return (5,)

        def _scenario_roots(
            self, case_no, scenario, base, schedules, *, for_update,
            locked_staff_ids=(),
        ):
            order.append(("fresh_roots", locked_staff_ids))
            return tuple(
                ReplacementRootIdentity(kind, f"{kind.value}:CASE-1", case_no)
                for kind in (
                    ReplacementRootKind.WAITING_LOCK,
                    ReplacementRootKind.COMMITMENT,
                    ReplacementRootKind.SIGNBACK,
                    ReplacementRootKind.RECIPIENT_BINDING,
                )
            )

        def _started_service_dates(self, base, schedules):
            return ()

        def _candidate_reuse(self, case_no, base, *, for_update):
            return None

    def lock_mutex(cursor, staff_ids):
        order.append(("staff_mutex", tuple(staff_ids)))
        return tuple(staff_ids)

    monkeypatch.setattr(module, "lock_staff_occupancy_mutex", lock_mutex)

    Loader(Connection(), object()).load_facts(
        SimpleNamespace(case_no="CASE-1", scenario=ReplacementScenario.R03),
        for_update=True,
    )

    assert order == [
        "case_aggregate",
        "preflight",
        ("staff_mutex", (5,)),
        ("fresh_roots", (5,)),
    ]


def test_matching_source_requires_package_bound_event():
    class MatchingFacts:
        def load_sources(self, case_no, *, for_update):
            sources = tuple(
                SimpleNamespace(
                    source_kind=kind,
                    source_id=f"{kind}:CASE-1",
                    version=1,
                    fingerprint="a" * 64,
                )
                for kind in SOURCE_ORDER
            )
            return SimpleNamespace(
                matching_criteria_snapshot=SimpleNamespace(
                    snapshot_id="snapshot:1",
                    criteria_version=1,
                    criteria={"service_days": 1},
                    fingerprint=fingerprint_payload({"snapshot": 1}),
                ),
                matching_package=SimpleNamespace(
                    package_id="package:1", candidate_results=()
                ),
                source_versions=sources,
                orders_service_dates=SimpleNamespace(current_dates=(date(2026, 9, 1),)),
            )

    loader = MySqlServiceBeforeReplacementLoader(object(), MatchingFacts())
    loader._one = lambda *args, **kwargs: None
    with pytest.raises(
        ServiceBeforeReplacementSourceUnavailable,
        match="replacement_matching_source_event_unavailable",
    ):
        loader.load_matching_source(
            SimpleNamespace(case_no="CASE-1", scenario=ReplacementScenario.R01),
            for_update=True,
        )


def test_matching_source_failure_cannot_be_interpreted_as_no_reuse():
    class MatchingFacts:
        def load_sources(self, case_no, *, for_update):
            raise RuntimeError("connection dropped")

    loader = MySqlServiceBeforeReplacementLoader(object(), MatchingFacts())
    with pytest.raises(
        ServiceBeforeReplacementSourceUnavailable,
        match="replacement_matching_sources_unavailable",
    ):
        loader._candidate_reuse(
            "CASE-1",
            {"generation_number": 1, "event_version": 1},
            for_update=True,
        )


def test_matching_source_preserves_exact_missing_source_code():
    class MatchingFacts:
        def load_sources(self, case_no, *, for_update):
            raise MatchingCoordinationFactsAdapterError(
                "orders_service_dates", "unavailable"
            )

    loader = MySqlServiceBeforeReplacementLoader(object(), MatchingFacts())
    with pytest.raises(
        ServiceBeforeReplacementSourceUnavailable,
        match="replacement_matching_orders_service_dates_unavailable",
    ):
        loader._candidate_reuse(
            "CASE-1",
            {"generation_number": 1, "event_version": 1},
            for_update=True,
        )


def test_matching_source_comparison_preserves_consulted_facts_without_self_reference():
    current = tuple(
        {
            "source_kind": kind,
            "source_id": f"{kind}:current",
            "version": 2,
            "fingerprint": "b" * 64,
        }
        for kind in SOURCE_ORDER
    )
    persisted = tuple(
        (
            {
                "source_kind": kind,
                "source_id": "not_consulted",
                "version": "not_consulted",
                "fingerprint": "not_consulted",
            }
            if kind not in {"orders_terms", "matching_package"}
            else {
                "source_kind": kind,
                "source_id": f"{kind}:current" if kind == "orders_terms" else "CASE-1",
                "version": 2 if kind == "orders_terms" else "absent",
                "fingerprint": "b" * 64 if kind == "orders_terms" else "a" * 64,
            }
        )
        for kind in SOURCE_ORDER
    )

    assert _matching_sources_match_current(
        persisted,
        current,
        ignored_source_kinds=("matching_package",),
    )
    drifted = tuple(
        {**item, "version": 3} if item["source_kind"] == "orders_terms" else item
        for item in persisted
    )
    assert not _matching_sources_match_current(
        drifted,
        current,
        ignored_source_kinds=("matching_package",),
    )


def test_exact_matching_package_segments_bind_current_plan_without_legacy_plan_fields():
    service_dates = (date(2026, 9, 1), date(2026, 9, 2))
    plan = {"id": 7}
    segments = (
        {
            "id": 8,
            "segment_order": 1,
            "staff_id": 9,
            "assigned_start_date": service_dates[0],
            "assigned_end_date": service_dates[-1],
        },
    )

    _validate_exact_plan_segments(
        {
            "segments": [
                {
                    "sequence": 1,
                    "staff_id": 9,
                    "service_dates": [item.isoformat() for item in service_dates],
                }
            ]
        },
        "CASE-1",
        plan,
        segments,
        service_dates,
        "matching_reply",
    )

    with pytest.raises(
        ServiceBeforeReplacementSourceUnavailable,
        match="replacement_matching_reply_binding_drift",
    ):
        _validate_exact_plan_segments(
            {
                "segments": [
                    {
                        "sequence": 1,
                        "staff_id": 10,
                        "service_dates": [item.isoformat() for item in service_dates],
                    }
                ]
            },
            "CASE-1",
            plan,
            segments,
            service_dates,
            "matching_reply",
        )


def test_recipient_delivery_identity_accepts_line_or_canonical_manual_proof():
    assert _recipient_delivery_identity_present(
        {"recipient_line_user_id": "U-fixture"},
        {},
    )
    assert _recipient_delivery_identity_present(
        {"recipient_line_user_id": None},
        {"manual_preparation": {"actor": "development-bypass", "reason": "phone"}},
    )
    assert not _recipient_delivery_identity_present(
        {"recipient_line_user_id": None},
        {"manual_preparation": {"actor": "", "reason": "phone"}},
    )


def test_r07_successor_must_match_current_generation_and_event_versions():
    class Loader(MySqlServiceBeforeReplacementLoader):
        def __init__(self, row):
            super().__init__(object(), object())
            self.row = row

        def _one(self, sql, params, for_update):
            return self.row

    row = {
        "successor_round_identity": "round:CASE-1:9",
        "replacement_generation_id": 99,
        "event_generation_id": 99,
        "scenario": "R-07",
        "replacement_generation_identity": "replacement-generation:CASE-1:9",
        "replacement_event_identity": "replacement-event:CASE-1:9",
        "resulting_generation_version": 9,
        "resulting_event_version": 12,
        "candidate_count": 0,
        "zero_candidate_disposition": "blocked_no_candidate",
    }
    with pytest.raises(
        ServiceBeforeReplacementSourceUnavailable,
        match="replacement_successor_current_binding_drift",
    ):
        Loader(row)._successor_round(
            "CASE-1",
            base={"generation_id": 100, "generation_number": 9, "event_version": 12},
            for_update=True,
        )


def test_r07_loader_requires_exact_matching_owner_receipt_and_assignment_intent():
    from domains.scheduling.matching_coordination import (
        MatchingPackage,
        MatchingPackageMode,
        MatchingPackageState,
        MatchingSourceVersion,
        SOURCE_KINDS,
    )

    versions = tuple(
        MatchingSourceVersion(kind, f"{kind}:CASE-1", 1, "a" * 64)
        for kind in SOURCE_KINDS
    )
    package = MatchingPackage(
        package_id="matching:CASE-1:no-candidate:proof",
        version=3,
        mode=MatchingPackageMode.SINGLE,
        segments=(),
        required_service_dates=(date(2026, 9, 1),),
        candidate_results=(),
        criteria_snapshot_id="snapshot:1",
        source_versions=versions,
        state=MatchingPackageState.NO_CANDIDATE,
        blockers=("no_legal_candidate",),
    )
    package_payload = {
        "package_id": package.package_id,
        "version": package.version,
        "state": package.state.value,
        "fingerprint": package.fingerprint.value,
    }

    class Loader(MySqlServiceBeforeReplacementLoader):
        def load_matching_source(self, request, *, for_update):
            return {
                "case_no": "CASE-1",
                "snapshot_id": "snapshot:1",
                "parent_package": package,
                "source_event_identity": "matching:event:zero-candidate",
                "source_event_version": 3,
                "source_event_type": "package_proposed",
                "source_event_fingerprint": "e" * 64,
                "matching_package_lineage_id": 41,
                "matching_event_id": 51,
            }

        def _all(self, sql, params, for_update):
            return (
                {
                    "receipt_id": "matching:zero:receipt",
                    "command_name": "ApplyZeroCandidateConfirmation",
                    "outcome_state": "applied",
                    "result_snapshot": {
                        "result_state": "zero_candidate_confirmed",
                        "resulting_package": package_payload,
                    },
                    "event_id": 51,
                    "package_lineage_id": 41,
                    "reference_id": "matching:zero:assignment",
                    "intent_type": "rematch_requested",
                    "target_owner": "assignment_workflow",
                    "intent_payload": {"resulting_package": package_payload},
                },
            )

    proof = Loader(object(), object())._matching_zero_candidate_proof(
        SimpleNamespace(case_no="CASE-1", scenario=ReplacementScenario.R07),
        for_update=True,
    )

    assert proof.package_identity == package.package_id
    assert proof.event_identity == "matching:event:zero-candidate"
    assert proof.receipt_identity == "matching:zero:receipt"
    assert proof.assignment_intent_identity == "matching:zero:assignment"


def test_malformed_schedule_row_is_source_unavailable_instead_of_ignored():
    loader = MySqlServiceBeforeReplacementLoader(
        object(), object(), FixedBusinessClock(datetime(2026, 8, 28, 9, tzinfo=timezone.utc))
    )
    with pytest.raises(
        ServiceBeforeReplacementSourceUnavailable,
        match="replacement_official_schedule_malformed",
    ):
        loader._started_service_dates(
            {"service_start_time": time(8)},
            ({"work_date": "2026-08-27"},),
        )


def test_matching_parent_source_accepts_package_proposed_event():
    snapshot = SimpleNamespace(snapshot_id="snapshot:1")
    package = SimpleNamespace(package_id="package:1")
    _validate_matching_event_binding(
        {
            "case_no": "CASE-1",
            "event_type": "package_proposed",
            "event_id": "matching:event:1",
            "criteria_snapshot_id": 7,
            "package_lineage_id": 8,
            "expected_snapshot_row_id": 7,
            "expected_snapshot_id": "snapshot:1",
            "expected_package_row_id": 8,
            "expected_package_id": "package:1",
            "resulting_version": 2,
            "event_payload": {"package_id": "package:1"},
            "package_snapshot": {
                "package_id": "package:1",
                "criteria_snapshot_id": "snapshot:1",
            },
        },
        "CASE-1",
        snapshot,
        package,
    )


def test_scheduling_base_rejects_malformed_rebuild_predecessor():
    class Loader(MySqlServiceBeforeReplacementLoader):
        def _one(self, sql, params, for_update):
            return {
                "case_no": "CASE-1",
                "aggregate_case_no": "CASE-1",
                "generation_case_no": "CASE-1",
                "status": "effective",
                "effective_marker": 1,
                "generation_id": 10,
                "generation_number": 2,
                "aggregate_version": 2,
                "generation_counter": 2,
                "rebuild_event_id": 20,
                "rebuild_case_no": "CASE-1",
                "new_generation_id": 10,
                "previous_generation_id": None,
                "expected_scheduling_version": 1,
                "resulting_scheduling_version": 2,
                "latest_replacement_identity": None,
            }

        def _all(self, sql, params, for_update):
            return ()

    with pytest.raises(
        ServiceBeforeReplacementSourceUnavailable,
        match="replacement_rebuild_predecessor_binding_drift",
    ):
        Loader(object(), object())._scheduling_base("CASE-1", for_update=False)


def test_scheduling_base_reports_initial_missing_rebuild_predecessor():
    class Loader(MySqlServiceBeforeReplacementLoader):
        def _one(self, sql, params, for_update):
            return {
                "case_no": "CASE-1", "aggregate_case_no": "CASE-1",
                "generation_case_no": "CASE-1", "status": "effective", "effective_marker": 1,
                "generation_id": 10, "generation_number": 1,
                "aggregate_version": 1, "generation_counter": 1,
                "rebuild_event_id": None, "latest_replacement_identity": None,
            }

    with pytest.raises(
        ServiceBeforeReplacementSourceUnavailable,
        match="replacement_prior_event_unavailable",
    ):
        Loader(object(), object())._scheduling_base("CASE-1", for_update=False)


def test_scheduling_base_uses_latest_replacement_without_rebuild_row():
    class Loader(MySqlServiceBeforeReplacementLoader):
        def _one(self, sql, params, for_update):
            return {
                "case_no": "CASE-1", "aggregate_case_no": "CASE-1",
                "generation_case_no": "CASE-1", "status": "effective", "effective_marker": 1,
                "generation_id": 10, "generation_number": 9,
                "aggregate_version": 9, "generation_counter": 9,
                "rebuild_event_id": None,
                "latest_replacement_identity": "replacement-event:CASE-1:14",
                "latest_replacement_generation_id": 10,
                "latest_replacement_generation_version": 9,
                "latest_replacement_aggregate_version": 9,
                "latest_replacement_version": 14,
            }

        def _all(self, sql, params, for_update):
            return ()

    base, schedules = Loader(object(), object())._scheduling_base("CASE-1", for_update=False)

    assert base["prior_event_identity"] == "replacement-event:CASE-1:14"
    assert base["event_version"] == 14
    assert schedules == ()


def test_scheduling_base_rejects_latest_replacement_generation_drift_without_rebuild_row():
    class Loader(MySqlServiceBeforeReplacementLoader):
        def _one(self, sql, params, for_update):
            return {
                "case_no": "CASE-1", "aggregate_case_no": "CASE-1",
                "generation_case_no": "CASE-1", "status": "effective", "effective_marker": 1,
                "generation_id": 10, "generation_number": 9,
                "aggregate_version": 9, "generation_counter": 9,
                "rebuild_event_id": None,
                "latest_replacement_identity": "replacement-event:CASE-1:14",
                "latest_replacement_generation_id": 11,
                "latest_replacement_generation_version": 9,
                "latest_replacement_aggregate_version": 9,
                "latest_replacement_version": 14,
            }

    with pytest.raises(
        ServiceBeforeReplacementSourceUnavailable,
        match="replacement_prior_event_generation_drift",
    ):
        Loader(object(), object())._scheduling_base("CASE-1", for_update=False)


def test_external_signback_requires_exact_source_receipt_and_session_lineage():
    row = _external_signback_row()
    _validate_signback_row(
        row,
        "CASE-1",
        11,
        21,
        external=True,
        session_database_id=31,
        session_identity="ces_" + "1" * 32,
    )

    stale = dict(row, receipt_session_id=99)
    with pytest.raises(
        ServiceBeforeReplacementSourceUnavailable,
        match="replacement_signback_lineage_invalid",
    ):
        _validate_signback_row(
            stale,
            "CASE-1",
            11,
            21,
            external=True,
            session_database_id=31,
            session_identity="ces_" + "1" * 32,
        )


def test_legacy_signback_query_projects_document_segment_owner_identity():
    class Loader(MySqlServiceBeforeReplacementLoader):
        def _all(self, sql, params, for_update):
            if "contract_external_signing_sessions" in sql:
                return ()
            assert "document.matching_segment_id AS document_segment_id" in sql
            return ({
                "document_id": 41,
                "document_case_no": "CASE-1",
                "document_plan_id": 11,
                "document_segment_id": 21,
                "document_scope": "staff_segment",
                "document_role": "signed_return",
                "version_number": 2,
                "sha256": "a" * 64,
                "event_id": 51,
                "event_case_no": "CASE-1",
                "event_plan_id": 11,
                "event_segment_id": 21,
                "event_key": "signback:51",
                "payload": {"command": "manual_attestation"},
                "receipt_id": 61,
                "receipt_case_no": "CASE-1",
                "receipt_document_id": 41,
                "receipt_event_id": 51,
                "idempotency_key": "signback:51",
                "result_snapshot": {"document_version_id": 41},
            },)

    rows = Loader(object(), object())._signback(
        "CASE-1",
        11,
        ({"id": 21},),
        False,
    )

    assert rows[0]["document_segment_id"] == 21


def _external_signback_row():
    session_identity = "ces_" + "1" * 32
    report_identity = "cer_" + "2" * 32
    return {
        "document_id": 41,
        "document_case_no": "CASE-1",
        "document_plan_id": 11,
        "matching_segment_id": 21,
        "document_segment_id": 21,
        "document_scope": "staff_segment",
        "document_role": "signed_return",
        "version_number": 1,
        "sha256": "a" * 64,
        "source_event_identity": "line:event:1",
        "source_payload_sha256": "b" * 64,
        "report_identity": report_identity,
        "report_id": 51,
        "receipt_id": 61,
        "report_case_no": "CASE-1",
        "report_session_id": 31,
        "receipt_session_id": 31,
        "receipt_report_id": 51,
        "receipt_identity": "cesr_" + "3" * 32,
        "outcome_state": "recorded",
        "resulting_status_version": 1,
        "source_kind": "verified_line",
        "line_inbox_event_id": 71,
        "verified_line_user_id": "U1",
        "inbox_id": 71,
        "inbox_event_identity": "line:event:1",
        "inbox_payload_fingerprint": "b" * 64,
        "inbox_source_user_id": "U1",
        "result_snapshot": {
            "session_id": session_identity,
            "scope": "staff",
            "matching_segment_id": 21,
            "report_id": report_identity,
            "resulting_status_version": 1,
            "command_type": "record_external_staff_signing_report",
        },
    }


@pytest.fixture
def r04_lineage_store():
    """Run the production loader SQL against relational synthetic owner facts."""
    import sqlite3
    from contextlib import contextmanager

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
      CREATE TABLE orders(case_no TEXT,status TEXT,actual_start_date TEXT,actual_end_date TEXT,service_start_time TEXT,service_days INT);
      CREATE TABLE scheduling_aggregates(case_no TEXT,effective_generation_id INT,generation_counter INT,aggregate_version INT);
      CREATE TABLE scheduling_generations(id INT,case_no TEXT,generation_number INT,resulting_aggregate_version INT,status TEXT,effective_marker INT);
      CREATE TABLE scheduling_rebuild_events(id INT,case_no TEXT,new_generation_id INT,previous_generation_id INT,expected_scheduling_version INT,resulting_scheduling_version INT);
      CREATE TABLE scheduling_service_before_replacement_events(id INT,case_no TEXT,scenario TEXT,replacement_generation_id INT,
        resulting_aggregate_version INT,resulting_generation_version INT,resulting_event_version INT,created_at TEXT,
        replacement_generation_identity TEXT,replacement_event_identity TEXT,prior_generation_identity TEXT,prior_event_identity TEXT,
        expected_aggregate_version INT,expected_generation_version INT,expected_event_version INT);
      CREATE TABLE scheduling_service_before_replacement_receipts(replacement_event_id INT,case_no TEXT);
      CREATE TABLE scheduling_service_before_replacement_successors(id INT,case_no TEXT,replacement_event_id INT,replacement_generation_id INT,
        scenario TEXT,resume_step TEXT,successor_round_identity TEXT,candidate_count INT,zero_candidate_disposition TEXT);
      CREATE TABLE scheduling_service_before_replacement_roots(root_identity TEXT,root_kind TEXT,disposition TEXT,
        case_no TEXT,replacement_event_id INT,canonical_ordinal INT);
      CREATE TABLE case_staff_assignments(id INT,case_no TEXT,generation_id INT,staff_id INT,assignment_sequence INT,status TEXT,created_at TEXT);
      CREATE TABLE staff_schedule(id INT,assignment_id INT,generation_id INT,work_date TEXT,is_work_day INT,effective_marker INT);
      CREATE TABLE order_service_data_locks(case_no TEXT);
      CREATE TABLE order_lifecycle_control_state(case_no TEXT,control_type TEXT,control_key TEXT,state TEXT);
      CREATE TABLE order_lifecycle_control_events(case_no TEXT,control_type TEXT,control_key TEXT,action TEXT,created_at TEXT);
      CREATE TABLE order_lifecycle_state_events(case_no TEXT,after_status TEXT,created_at TEXT);
      INSERT INTO orders VALUES ('CASE-1','訂單成立',NULL,NULL,'08:00:00',10);
      INSERT INTO scheduling_aggregates VALUES ('CASE-1',245,7,7);
      INSERT INTO scheduling_generations VALUES (241,'CASE-1',3,3,'cancelled',NULL),(245,'CASE-1',7,7,'effective',1);
      INSERT INTO scheduling_service_before_replacement_events VALUES
        (5,'CASE-1','R-04',241,3,3,5,'2026-08-21 01:00:00','replacement-generation:CASE-1:3','replacement-event:CASE-1:5',
        'scheduling-generation:CASE-1:240:2','scheduling-rebuild-event:CASE-1:7',2,2,4);
      INSERT INTO scheduling_service_before_replacement_receipts VALUES (5,'CASE-1');
      INSERT INTO scheduling_service_before_replacement_successors VALUES
        (5,'CASE-1',5,241,'R-04','step_2','successor-round:CASE-1:3',0,NULL);
    """)
    root_rows = [(f"historical:{kind.value}",kind.value,"superseded","CASE-1",5,idx)
                 for idx,kind in enumerate((ReplacementRootKind.EFFECTIVE_GENERATION,ReplacementRootKind.ASSIGNMENT,ReplacementRootKind.OFFICIAL_SCHEDULE))]
    root_rows.append(("successor-round:CASE-1:3",ReplacementRootKind.SUCCESSOR_ROUND.value,"created","CASE-1",5,3))
    db.executemany("INSERT INTO scheduling_service_before_replacement_roots VALUES (?,?,?,?,?,?)", root_rows)

    class Cursor:
        def execute(self, sql, params):
            self.cursor = db.execute(sql.replace(" FOR UPDATE","").replace("%s","?"), params)
        def fetchall(self):
            rows = tuple(dict(row) for row in self.cursor.fetchall())
            for row in rows:
                if 'service_start_time' in row:
                    row['service_start_time'] = time.fromisoformat(row['service_start_time'])
            return rows

    class Connection:
        @contextmanager
        def cursor(self):
            yield Cursor()

    yield db, MySqlServiceBeforeReplacementLoader(Connection(), object(), FixedBusinessClock(datetime(2026,8,21,4,tzinfo=timezone.utc)))
    db.close()


def _project_r04_resume(db):
    from infrastructure.mysql.orders_stage_projection_repository import _REPLACEMENT_SUCCESSOR_JOIN_SQL
    sql = _REPLACEMENT_SUCCESSOR_JOIN_SQL.replace("DATE(UTC_TIMESTAMP() + INTERVAL 8 HOUR)", "'2026-08-21'")
    return db.execute("SELECT replacement.resume_step FROM orders o JOIN scheduling_aggregates scheduling ON scheduling.case_no=o.case_no " + sql).fetchone()[0]


@pytest.mark.parametrize("for_update", [False, True])
def test_r04_successor_survives_empty_generation_advance_in_both_read_paths(r04_lineage_store, for_update):
    db, loader = r04_lineage_store
    facts = loader.load_facts(SimpleNamespace(case_no="CASE-1",scenario=ReplacementScenario.R04),for_update=for_update)
    assert facts.successor_round.round_identity == "successor-round:CASE-1:3"
    assert facts.successor_round.generation_version == 3
    assert facts.actual_service_proof.source_version == 7
    assert facts.generation_version == 2  # original predecessor, never rewritten
    assert _project_r04_resume(db) == "step_2"


@pytest.mark.parametrize("mutation", [
    "INSERT INTO case_staff_assignments VALUES (1,'CASE-1',242,3,1,'planned','2026-08-21 02:00:00')",
    "INSERT INTO case_staff_assignments VALUES (1,'CASE-1',245,3,1,'active','2026-08-21 02:00:00')",
    "INSERT INTO case_staff_assignments VALUES (1,'CASE-1',NULL,3,1,'completed','2026-08-21 02:00:00')",
    "INSERT INTO order_lifecycle_control_events VALUES ('CASE-1','cancellation','order_cancelled','activate','2026-08-21 02:00:00')",
    "INSERT INTO order_lifecycle_control_state VALUES ('CASE-1','cancellation','order_cancelled','active')",
    "INSERT INTO order_lifecycle_state_events VALUES ('CASE-1','服務中','2026-08-21 02:00:00')",
    "INSERT INTO order_service_data_locks VALUES ('CASE-1')",
    "UPDATE orders SET actual_start_date='2026-08-21'",
    "UPDATE orders SET actual_end_date='2026-08-22'",
    "UPDATE scheduling_generations SET case_no='CASE-2' WHERE id=241",
    "UPDATE scheduling_aggregates SET aggregate_version=8",
    "UPDATE scheduling_service_before_replacement_events SET replacement_generation_id=246",
    "DELETE FROM scheduling_service_before_replacement_receipts",
    "INSERT INTO scheduling_service_before_replacement_events SELECT 6,case_no,'R-07',242,4,4,6,'2026-08-21 02:00:00',replacement_generation_identity,replacement_event_identity,prior_generation_identity,prior_event_identity,expected_aggregate_version,expected_generation_version,expected_event_version FROM scheduling_service_before_replacement_events WHERE id=5",
])
def test_r04_successor_rejects_invalid_advanced_generation_in_both_read_paths(r04_lineage_store,mutation):
    db,loader=r04_lineage_store
    db.execute(mutation)
    with pytest.raises(ServiceBeforeReplacementSourceUnavailable):
        loader.load_facts(SimpleNamespace(case_no="CASE-1",scenario=ReplacementScenario.R04),for_update=False)
    assert _project_r04_resume(db) is None


@pytest.mark.parametrize("scenario,count,disposition,resume,valid", [
    (ReplacementScenario.R04,0,None,ReplacementResumeStep.STEP_2,True),
    (ReplacementScenario.R04,0,None,ReplacementResumeStep.STEP_3,False),
    (ReplacementScenario.R04,0,"blocked_no_candidate",ReplacementResumeStep.STEP_2,False),
    (ReplacementScenario.R07,0,None,ReplacementResumeStep.STEP_2,False),
    (ReplacementScenario.R07,0,"blocked_no_candidate",ReplacementResumeStep.STEP_2,True),
    (ReplacementScenario.R07,0,"unknown",ReplacementResumeStep.STEP_2,False),
    (ReplacementScenario.R07,1,"blocked_no_candidate",ReplacementResumeStep.STEP_2,False),
    (ReplacementScenario.R01,0,None,ReplacementResumeStep.STEP_2,False),
    (None,0,None,ReplacementResumeStep.STEP_2,False),
])
def test_successor_round_empty_r04_is_distinct_from_r07(scenario,count,disposition,resume,valid):
    args = ("CASE-1","round:1","generation:1","event:1",1,1,count,disposition,resume,scenario)
    if valid:
        assert SuccessorRoundFact(*args).candidate_count == 0
    else:
        with pytest.raises(ValueError):
            SuccessorRoundFact(*args)


def test_r04_ordinary_waiting_recommendation_points_to_existing_rematch():
    """Generic M3 successor preview must not promise an Apply it cannot own."""
    class WaitingLoader(MySqlServiceBeforeReplacementLoader):
        def _waiting_only_rematch(self, case_no, *, for_update):
            assert case_no == "CASE-1"
            return True

    loader = WaitingLoader(object(), None)
    with pytest.raises(ServiceBeforeReplacementSourceUnavailable, match="replacement_waiting_requires_rematch"):
        loader._scenario_roots("CASE-1", ReplacementScenario.R04, {}, (), for_update=False)
