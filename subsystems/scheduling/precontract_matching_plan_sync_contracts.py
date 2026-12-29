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
    requires_date_reconfirmation: bool = False
    accounting_freeze_reminder: str | None = None
    accounting_due_date_account_version: int | None = None
    reason_code: str | None = None

    @classmethod
    def from_snapshot(cls, payload):
        if payload is None:
            return None
        return cls(**{**payload,
                      "expected_service_dates": tuple(payload["expected_service_dates"]),
                      "matching_service_dates": tuple(payload["matching_service_dates"])})


class MatchingPlanDatesStale(ValueError):
    pass


def allocate_expected_service_dates(expected, segments):
    """Produce exactly one real segment owner per expected service date."""
    # A wider predecessor is not aligned: its extra endpoints would still
    # appear in matching notifications and signing targets after shortening.
    if expected and segments and (
        min(segment["assigned_start_date"] for segment in segments) != expected[0]
        or max(segment["assigned_end_date"] for segment in segments) != expected[-1]
    ):
        raise MatchingPlanDatesStale("預期服務日期與目前月嫂區段邊界不一致。")
    allocations = []
    owners = set()
    for day in expected:
        candidates = tuple(segment for segment in segments
                           if segment["assigned_start_date"] <= day <= segment["assigned_end_date"])
        if len(candidates) != 1:
            raise MatchingPlanDatesStale("預期服務日期與目前月嫂區段不一致。")
        owners.add(int(candidates[0]["id"]))
        allocations.append((candidates[0], day))
    if expected and owners != {int(segment["id"]) for segment in segments}:
        raise MatchingPlanDatesStale("預期服務日期未完整涵蓋目前月嫂區段。")
    return tuple(allocations)
