"""Closed validation for effective Client BeClass corrections."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from math import isfinite
import re
from zoneinfo import ZoneInfo

from domains.case_import.order_information import ORDER_INFORMATION_KEYS, VALID_MULTI_BIRTH_COUNTS
from domains.case_import.refund_account import REFUND_FIELDS, normalize_refund_field
from domains.case_import.registration_details import REGISTRATION_DETAIL_FIELDS, normalize_holiday_double_pay, normalize_id_number, normalize_ingredient_purchase

_TAIPEI_TZ = ZoneInfo("Asia/Taipei")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_BIRTH_ORDERS = tuple(str(n) for n in range(1, 10))

BECLASS_CORRECTION_FIELDS = (
    "name", "birth_date", "email", "phone", "tel", "ext", "city", "zip_code", "address", "admin_notes",
    *ORDER_INFORMATION_KEYS, *REFUND_FIELDS, *REGISTRATION_DETAIL_FIELDS, "requires_cooking", "birth_order",
)
_MAXIMUMS = {
    "name": 100,
    "birth_date": 10,
    "email": 100,
    "phone": 20,
    "tel": 20,
    "ext": 10,
    "city": 50,
    "zip_code": 10,
    "address": 255,
    "admin_notes": 2000,
    "multi_birth_count": 4,
}
_MAXIMUMS.update({field: 2000 for field in ORDER_INFORMATION_KEYS if field != "multi_birth_count"})


class BeClassCorrectionError(ValueError):
    def __init__(self, code: str, field: str | None = None) -> None:
        self.code = code
        self.field = field
        super().__init__(code if field is None else f"{code}:{field}")


def _normalize_birth_date(raw_value: object) -> str | None:
    if raw_value is None:
        return None
    if isinstance(raw_value, date) and not isinstance(raw_value, datetime):
        parsed = raw_value
    elif isinstance(raw_value, str):
        value = raw_value.strip()
        if not value:
            return None
        if not _ISO_DATE_RE.fullmatch(value):
            raise BeClassCorrectionError("beclass_birth_date_invalid", "birth_date")
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise BeClassCorrectionError("beclass_birth_date_invalid", "birth_date") from None
    else:
        raise BeClassCorrectionError("beclass_birth_date_invalid", "birth_date")
    today = datetime.now(_TAIPEI_TZ).date()
    if parsed > today:
        raise BeClassCorrectionError("beclass_birth_date_in_future", "birth_date")
    return parsed.isoformat()


def _normalize_beclass_birth_order(raw_value: object) -> str | None:
    if raw_value is None:
        return None
    if isinstance(raw_value, str):
        value = raw_value.strip()
        if not value:
            return None
        if value in _VALID_BIRTH_ORDERS:
            return value
    elif isinstance(raw_value, int) and not isinstance(raw_value, bool) and 1 <= raw_value <= 9:
        return str(raw_value)
    raise BeClassCorrectionError("beclass_birth_order_invalid", "birth_order")


def normalize_beclass_changes(changes: Mapping[str, object]) -> dict[str, str | bool | int | float | None]:
    if not isinstance(changes, Mapping) or not changes:
        raise BeClassCorrectionError("beclass_changes_required")
    normalized: dict[str, str | bool | int | float | None] = {}
    for field, raw_value in changes.items():
        if field not in BECLASS_CORRECTION_FIELDS:
            raise BeClassCorrectionError("beclass_field_not_allowed", str(field))
        if field == "requires_cooking":
            if raw_value is not None and not isinstance(raw_value, bool):
                raise BeClassCorrectionError("beclass_cooking_requirement_invalid", field)
            normalized[field] = raw_value
            continue
        if field == "birth_order":
            normalized[field] = _normalize_beclass_birth_order(raw_value)
            continue
        if field == "birth_date":
            normalized[field] = _normalize_birth_date(raw_value)
            continue
        if field in REGISTRATION_DETAIL_FIELDS:
            try:
                normalized[field] = {"id_number": normalize_id_number, "holiday_double_pay": normalize_holiday_double_pay, "ingredient_purchase": normalize_ingredient_purchase}[field](raw_value)
            except ValueError as error:
                raise BeClassCorrectionError(str(error), field) from None
            continue
        if field in REFUND_FIELDS:
            try:
                normalized[field] = normalize_refund_field(raw_value, bank=field == "refund_bank_code")
            except ValueError as error:
                raise BeClassCorrectionError(str(error), field) from None
            continue
        if raw_value is None:
            if field in {"name", "multi_birth_count"}:
                raise BeClassCorrectionError("beclass_value_cannot_be_empty", field)
            normalized[field] = None
            continue
        if field in ORDER_INFORMATION_KEYS and field not in {"multi_birth_count", "stair_floor_fee_mode"} and isinstance(raw_value, (bool, int, float)):
            if isinstance(raw_value, float) and not isfinite(raw_value):
                raise BeClassCorrectionError("beclass_value_must_be_finite", field)
            normalized[field] = raw_value
            continue
        if not isinstance(raw_value, str):
            raise BeClassCorrectionError("beclass_value_must_be_text", field)
        value = raw_value.strip()
        if not value:
            if field in {"name", "multi_birth_count"}:
                raise BeClassCorrectionError("beclass_value_cannot_be_empty", field)
            normalized[field] = None
            continue
        if len(value) > _MAXIMUMS[field]:
            raise BeClassCorrectionError("beclass_value_too_long", field)
        if field == "email" and ("@" not in value or value.startswith("@") or value.endswith("@")):
            raise BeClassCorrectionError("beclass_email_invalid", field)
        if field == "multi_birth_count" and value not in VALID_MULTI_BIRTH_COUNTS:
            raise BeClassCorrectionError("beclass_multi_birth_count_invalid", field)
        normalized[field] = value
    return {key: normalized[key] for key in sorted(normalized)}


__all__ = [
    "BECLASS_CORRECTION_FIELDS", "BeClassCorrectionError",
    "VALID_MULTI_BIRTH_COUNTS", "normalize_beclass_changes",
]
