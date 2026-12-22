"""Shared special-rest and national-holiday presentation read model."""

from collections.abc import Iterable
from datetime import date


def load_special_leave_reminders(
    connection, start: date, end: date, custom_dates: Iterable[date],
) -> tuple[tuple[date, str], ...]:
    custom = {day for day in custom_dates if start <= day <= end}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT holiday_date,holiday_name FROM holidays "
            "WHERE holiday_date BETWEEN %s AND %s ORDER BY holiday_date",
            (start, end),
        )
        holidays = {
            date.fromisoformat(str(row["holiday_date"])[:10]): str(row["holiday_name"])
            for row in cursor.fetchall() or ()
        }

    reminders = []
    for day in sorted(custom | set(holidays)):
        if day in holidays:
            suffix = "（原特殊休假）" if day in custom else ""
            text = f"{day.isoformat()} {holidays[day]}{suffix}"
        else:
            text = f"{day.isoformat()}：原特殊休假"
        reminders.append((day, text))
    return tuple(reminders)
