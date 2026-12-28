"""Stable public preview projection shared by Orders scheduling commands.

Nominal per-day allocation belongs to domain validation, not the public
assignment representation. Keep additive internal fields out of strict clients.
"""
from domains.scheduling.generation import SchedulingGenerationCandidate

_ASSIGNMENT_FIELDS = (
    "candidate_key", "source_assignment_id", "staff_id", "sequence",
    "assigned_start_date", "assigned_end_date", "service_dates", "actual_hours",
    "lineage_source_assignment_ids", "double_pay_dates", "service_hours_overrides",
)


def scheduling_preview_payload(candidate, materialize):
    if candidate is None:
        return None
    if not isinstance(candidate, SchedulingGenerationCandidate):
        # Preserve existing route test doubles and structural ports.
        return materialize(candidate)
    return {
        "case_no": candidate.case_no,
        "generation_number": candidate.generation_number,
        "expected_aggregate_version": candidate.expected_aggregate_version,
        "resulting_aggregate_version": candidate.resulting_aggregate_version,
        "cancelled_assignment_ids": materialize(candidate.cancelled_assignment_ids),
        "assignments": [
            {name: materialize(getattr(item, name)) for name in _ASSIGNMENT_FIELDS}
            for item in candidate.assignments
        ],
        "buffers": materialize(candidate.buffers),
    }
