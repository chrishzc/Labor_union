"""
File: test_segmented_availability_query_port.py
Description: 驗證媒合可用性查詢能透過注入的 fresh-facts port 執行。
"""

from datetime import date, timedelta

import pytest

from subsystems.scheduling import segmented_availability_query as service


class FactsPort:
    def __init__(self):
        self.case_numbers = []

    def load_case_facts(self, case_no):
        self.case_numbers.append(case_no)
        return {
            "order": {
                "case_no": case_no,
                "status": "洽談中",
                "start_date": "2026-07-01",
                "end_date": "2026-07-02",
                "requires_cooking": False,
                "service_days": 2,
            },
            "staff_rows": [{"id": 1}],
            "confirmed_service_dates": [
                {"service_date": "2026-07-01"},
                {"service_date": "2026-07-02"},
            ],
            "assignments": [],
            "schedule_rows": [],
            "legacy_schedule_rows": [],
            "buffer_rows": [],
            "active_lock_rows": [],
            "waiting_buffer_rows": [],
        }


def test_search_uses_injected_scheduling_facts_port():
    facts_port = FactsPort()

    result = service.search_segmented_caregiver_availability(
        "CASE-001", 1, [], date(2026, 7, 1), facts_port=facts_port
    )

    assert facts_port.case_numbers == ["CASE-001"]
    assert result["case_no"] == "CASE-001"


@pytest.mark.parametrize("last_offset, expected_span", [(91, 92), (189, 190), (190, None)])
def test_sparse_confirmed_service_dates_respect_expanded_range(last_offset, expected_span):
    start = date(2026, 7, 6)
    dates = [
        start + timedelta(days=offset)
        for offset in range(92)
        if (start + timedelta(days=offset)).weekday() in (0, 2, 4)
    ]
    assert len(dates) == 40
    dates[-1] = start + timedelta(days=last_offset)

    class SparseFactsPort(FactsPort):
        def load_case_facts(self, case_no):
            facts = super().load_case_facts(case_no)
            facts["order"].update(start_date=start.isoformat(), end_date=dates[-1].isoformat(), service_days=40)
            facts["confirmed_service_dates"] = [{"service_date": day.isoformat()} for day in dates]
            return facts

    def search():
        return service.search_segmented_caregiver_availability("CASE-SPARSE", 1, [], start, facts_port=SparseFactsPort())

    if expected_span is None:
        with pytest.raises(ValueError, match="service period exceeds the Orders selectable range"):
            search()
        return

    result = search()
    assert result["planned_start_date"] == start.isoformat()
    assert result["planned_end_date"] == dates[-1].isoformat()
    assert (dates[-1] - start).days + 1 == expected_span
    assert result["candidate_options"][0]["required_service_dates"] == [day.isoformat() for day in dates]
