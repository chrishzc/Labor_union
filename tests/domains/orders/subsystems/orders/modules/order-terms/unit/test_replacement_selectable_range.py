"""Started-service replacement accepts legitimate sparse dates without weakening other guards."""

from datetime import date, time, timedelta

import pytest

from domains.orders.terms import OrderAggregateFacts, OrderTerms, ServiceTimeTerms
from domains.scheduling.generation import EffectiveAssignmentSegment, SchedulingGenerationFacts
from shared_kernel.money import MoneyNTD
from subsystems.orders.terms_workflow import TermsWorkflowFacts, _replacement_facts


def _facts(start, original_dates):
    case_no = "CASE-RANGE-TEST"
    terms = OrderTerms(start, len(original_dates), 8, MoneyNTD(0), ServiceTimeTerms(time(9), time(17), 0))
    segment = EffectiveAssignmentSegment(1, 7, 1, len(original_dates), start, original_dates[-1], original_dates)
    return TermsWorkflowFacts(
        order=OrderAggregateFacts(case_no, 2, terms, False, "一般市民"),
        scheduling=SchedulingGenerationFacts(case_no, 3, 1, (segment,), service_started=True),
        planned_service_dates=original_dates,
        planned_end_date=original_dates[-1],
        client_finance=None,
        payroll=None,
        lifecycle=None,
        confirmed_service_date_version=1,
        confirmed_service_dates=original_dates,
    )


@pytest.mark.parametrize("existing_offset, proposed_offset, expected_error", [
    (100, 100, None),
    (100, 270, None),
    (100, 271, "replacement_service_date_outside_selectable_range"),
    (290, 290, None),
    (290, 291, "replacement_service_date_outside_selectable_range"),
])
def test_started_replacement_date_range_preserves_saved_last_date_and_bounds(
    existing_offset, proposed_offset, expected_error,
):
    start = date(2026, 10, 1)
    first_59 = tuple(start + timedelta(days=i) for i in range(59))
    original = (*first_59, start + timedelta(days=existing_offset))
    proposed = (*first_59, start + timedelta(days=proposed_offset))
    facts = _facts(start, original)

    def replace_dates():
        return _replacement_facts(
            facts, facts.order.terms, proposed, ((1, 60),),
            actual_start_date=start, assignment_dates=((1, proposed),),
        )

    if expected_error:
        with pytest.raises(ValueError, match=expected_error):
            replace_dates()
    else:
        candidate = replace_dates()
        assert candidate.planned_service_dates == proposed
        assert candidate.scheduling.segments[0].official_service_dates == proposed


def test_started_replacement_range_clamps_to_maximum_date():
    dates = (date(9999, 12, 30), date(9999, 12, 31))
    facts = _facts(dates[0], dates)
    result = _replacement_facts(
        facts, facts.order.terms, dates, ((1, 2),),
        actual_start_date=dates[0], assignment_dates=((1, dates),),
    )
    assert result.planned_service_dates == dates


def test_non_started_replacement_keeps_existing_range_guard():
    start = date(2026, 10, 1)
    original = tuple(start + timedelta(days=i) for i in range(60))
    proposed = (*original[:-1], start + timedelta(days=90))
    facts = _facts(start, original)
    with pytest.raises(ValueError, match="replacement_service_date_outside_selectable_range"):
        _replacement_facts(facts, facts.order.terms, proposed, ((1, 60),))
