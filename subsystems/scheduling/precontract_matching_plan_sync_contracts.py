"""Readback for precontract order-date alignment, including original decisions."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class MatchingPlanSyncResult:
    status: str
    reason: str | None = None
    expected_service_dates: tuple[str, ...] = ()
    matching_service_dates: tuple[str, ...] = ()
    can_align: bool = False
    plan_id: int | None = None
    plan_version: int | None = None
    matching_segment_id: int | None = None

    @classmethod
    def from_snapshot(cls, payload):
        if payload is None:
            return None
        return cls(**{**payload,
                      "expected_service_dates": tuple(payload["expected_service_dates"]),
                      "matching_service_dates": tuple(payload["matching_service_dates"])})
