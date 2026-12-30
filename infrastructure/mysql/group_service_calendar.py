"""Canonical group-start dates, shared by a read-only estimate and formal writer."""
from datetime import date, timedelta

from domains.orders.actual_start import calculate_service_dates
from domains.orders.terms import canonical_service_mode
from domains.scheduling.service_start import ServiceStartConflict
from infrastructure.mysql.contract_full_preview_repository import _special_holiday_dates
from infrastructure.mysql.scheduling_holiday_query import MySqlSchedulingHolidayQuery
from subsystems.scheduling.holiday_calendar_query import HolidayCalendarUnavailable


def parse_group_service_calendar(
    service_type: object, custom_rest_dates: object, *, allow_estimate: bool = False,
) -> tuple[str, tuple[date, ...]]:
    mode = canonical_service_mode(service_type)
    special_rest = _special_holiday_dates(custom_rest_dates)
    if mode is None or special_rest is None:
        if not allow_estimate:
            raise ServiceStartConflict(
                "service_start_calendar_invalid",
                "本案的服務方式或特殊休假資料有誤，請聯繫工會。",
            )
        # Unknown legacy modes previously used a continuous rough estimate.
        # Preserve any independently valid scheduling facts.
        return mode or "連續服務", special_rest or ()
    return mode, special_rest


def calculate_group_service_dates(
    connection, day: date, service_days: int, mode: str, special_rest: tuple[date, ...],
    *, lock: bool, allow_holiday_estimate: bool = False,
) -> tuple[date, ...]:
    horizon = day + timedelta(days=service_days * 4 + len(special_rest) + 30)
    try:
        calendar = MySqlSchedulingHolidayQuery(connection).query(day, horizon, lock=lock)
    except HolidayCalendarUnavailable as error:
        if not allow_holiday_estimate or lock:
            raise ServiceStartConflict(
                "holiday_calendar_unavailable", "目前無法核對國定假日，請稍後再確認。",
            ) from error
        # Never open a second connection to the same unavailable holiday table.
        # Only the read-only estimate may omit unknown holidays.
        holidays = ()
    else:
        holidays = tuple(item.holiday_date for item in calendar.holidays)
    dates = calculate_service_dates(day, service_days, mode, holidays, manual_rest_dates=special_rest)
    if dates[-1] > horizon:
        raise ServiceStartConflict("service_start_calendar_horizon", "目前無法算出完整服務日期，請聯繫工會。")
    return dates
