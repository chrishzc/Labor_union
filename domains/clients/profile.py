"""Closed validation and canonical payload rules for Client profile changes."""

from __future__ import annotations

import re
from datetime import date
from typing import Mapping


CLIENT_PROFILE_FIELDS = (
    "name", "gender", "phone", "email", "city", "district", "address",
    "residence_type", "delivery_type", "notes", "due_month", "reject_reason", "service_type",
    "admin_notes",
    "identity_status",
)
CLIENT_PROFILE_FIELD_SET = frozenset(CLIENT_PROFILE_FIELDS)
VALID_CITIZEN_DISTRICTS = frozenset({"東區", "北區", "香山"})
_HSINCHU_DISTRICT_MARKERS = (
    ("東區", "東區"),
    ("北區", "北區"),
    ("香山區", "香山"),
    ("香山", "香山"),
)


_OTHER_CITY_COUNTY_MARKERS = (
    "新竹縣", "苗栗", "桃園", "台北", "臺北", "新北", "基隆", "宜蘭",
    "台中", "臺中", "彰化", "南投", "雲林", "嘉義", "台南", "臺南",
    "高雄", "屏東", "花蓮", "台東", "臺東", "澎湖", "金門", "連江",
)


def derive_citizen_district(city: object, address: object, *, identity_status: object = None) -> str | None:
    """Derive Hsinchu citizen district (東區/北區/香山) or None when unknown/non-citizen."""
    if identity_status is not None and str(identity_status).strip() == "非市民":
        return None
    city_text = str(city or "").strip()
    address_text = str(address or "").strip()
    combined = f"{city_text}{address_text}"
    is_hsinchu_scope = (
        "新竹市" in combined
        or city_text in {"東區", "北區", "香山", "香山區"}
        or (city_text in {"", "新竹"} and not any(m in combined for m in _OTHER_CITY_COUNTY_MARKERS))
    )
    if is_hsinchu_scope:
        for marker, label in _HSINCHU_DISTRICT_MARKERS:
            if marker in combined:
                return label
    return None
IDENTITY_RECLASSIFICATION_TARGETS = {
    "補助市民": "一般市民",
    "原住民": "一般市民",
    "一般市民": "補助市民",
}
RECLASSIFIABLE_CLIENT_IDENTITIES = frozenset(IDENTITY_RECLASSIFICATION_TARGETS)
_SERVICE_STARTED_STATES = frozenset({
    "服務中", "訂單完成", "歷史訂單－服務中", "歷史訂單－服務完成", "歷史訂單－帳務完成",
})


def can_reclassify_client(identity, status, actual_start_date, actual_end_date, target=None) -> bool:
    allowed_target = IDENTITY_RECLASSIFICATION_TARGETS.get(identity)
    return (
        allowed_target is not None
        and (target is None or target == allowed_target)
        and (identity != "一般市民" or status in {"待補件", "洽談中", "訂單成立", "成立後未服務"})
        and status is not None
        and status not in _SERVICE_STARTED_STATES
        and actual_start_date is None
        and actual_end_date is None
    )
VALID_GENDERS = frozenset({"女", "男"})
VALID_RESIDENCE_TYPES = frozenset({"電梯大樓", "公寓", "透天", "其他"})
VALID_DELIVERY_TYPES = frozenset({"自然產", "剖腹產", "未定"})
CLIENT_PHONE_PATTERN = re.compile(r"(?:09[0-9]{8}|0[2-8][0-9]{7,8})")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_client_phone(value: str) -> str:
    """Canonicalize a mobile or landline contact number without inventing digits."""
    text = re.sub(r"[\s()（）-]", "", value)
    if text.startswith("+886"):
        text = "0" + text[4:]
    elif text.startswith("886"):
        text = "0" + text[3:]
    return text


class ClientProfileValidationError(ValueError):
    """Raised when a requested field is outside the closed Client contract."""

    def __init__(self, code: str, field: str | None = None) -> None:
        self.code = code
        self.field = field
        super().__init__(code if field is None else f"{code}:{field}")


def validate_changes(changes: Mapping[str, object]) -> dict[str, str]:
    if not isinstance(changes, Mapping) or not changes:
        raise ClientProfileValidationError("profile_changes_required")
    normalized: dict[str, str] = {}
    for field, value in changes.items():
        if field not in CLIENT_PROFILE_FIELD_SET:
            raise ClientProfileValidationError("profile_field_not_allowed", str(field))
        if field in {"admin_notes", "notes", "district"} and value is None:
            value = ""
        if not isinstance(value, str):
            raise ClientProfileValidationError("profile_value_must_be_text", field)
        value = value.strip()
        if field == "phone":
            value = normalize_client_phone(value)
        if not value and field not in {"admin_notes", "notes", "district"}:
            raise ClientProfileValidationError("profile_value_cannot_be_empty", field)
        maximum = {
            "name": 100, "phone": 10, "email": 100, "city": 20, "district": 20, "address": 255,
            "notes": 1000, "gender": 2,
            "residence_type": 10, "delivery_type": 10,
            "due_month": 10, "reject_reason": 500, "service_type": 100, "admin_notes": 2000,
            "identity_status": 10,
        }[field]
        if len(value) > maximum:
            raise ClientProfileValidationError("profile_value_too_long", field)
        if field == "district" and value and value not in VALID_CITIZEN_DISTRICTS:
            raise ClientProfileValidationError("profile_district_invalid", field)
        if field == "identity_status" and value not in {"一般市民", "補助市民"}:
            raise ClientProfileValidationError("profile_identity_status_invalid", field)
        if field == "gender" and value not in VALID_GENDERS:
            raise ClientProfileValidationError("profile_gender_invalid", field)
        if field == "phone" and not CLIENT_PHONE_PATTERN.fullmatch(value):
            raise ClientProfileValidationError("profile_phone_invalid", field)
        if field == "email" and not _EMAIL.fullmatch(value):
            raise ClientProfileValidationError("profile_email_invalid", field)
        if field == "residence_type" and value not in VALID_RESIDENCE_TYPES:
            raise ClientProfileValidationError("profile_residence_type_invalid", field)
        if field == "delivery_type" and value not in VALID_DELIVERY_TYPES:
            raise ClientProfileValidationError("profile_delivery_type_invalid", field)
        if field == "due_month":
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError
                date.fromisoformat(value)
            except ValueError as error:
                raise ClientProfileValidationError("profile_due_month_invalid", field) from error
        normalized[field] = value
    return {key: normalized[key] for key in sorted(normalized)}


def requested_before_values(profile: Mapping[str, object], changes: Mapping[str, str]) -> dict[str, str]:
    missing = [field for field in changes if field not in profile]
    if missing:
        raise ClientProfileValidationError("profile_source_field_missing", missing[0])
    return {field: str(profile[field]) for field in sorted(changes)}
