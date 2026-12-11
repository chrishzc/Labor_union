"""Canonical new Staff application fields, independent of LINE and storage."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from typing import TypeVar

from domains.staff.bank_account import StaffBankAccountValidationError, normalize_bank_command
from domains.staff.case_preference_manual import RELATION_OPTIONS
from domains.staff.profile import StaffProfileValidationError, normalize_staff_profile_changes


_CITIES = ("新竹市", "新竹縣", "苗栗縣", "桃園市", "其他")
_HOURS = (4, 8)
_START_TIMES = ("08:00", "08:30", "09:00", "09:30")
_BABY_TYPES = ("單胞胎", "雙胞胎")
_HOLIDAYS = ("國定假日", "農曆春節", "中秋", "端午", "國定假日必休")
_TRANSPORTATION = ("機車", "自用小客車", "公車/客運", "步行/自行車", "家人接送")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_REQUIRED_PROFILE = ("name", "identity_card", "birthday", "phone", "email", "city", "address")
_T = TypeVar("_T", str, int)


class StaffOnboardingValidationError(ValueError):
    def __init__(self, code: str, field: str) -> None:
        self.code = code
        self.field = field
        super().__init__(code)


@dataclass(frozen=True, slots=True, repr=False)
class StaffOnboardingProfile:
    name: str
    identity_card: str
    birthday: str
    phone: str
    email: str
    city: str
    address: str
    tel: str | None = None
    tel_ext: str | None = None
    zip_code: str | None = None
    education: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class StaffOnboardingBank:
    bank_code: str
    branch_code: str
    account_no: str
    account_holder: str


@dataclass(frozen=True, slots=True, repr=False)
class StaffOnboardingPreferences:
    service_regions: tuple[str, ...]
    service_hours: tuple[int, ...]
    preferred_start_times: tuple[str, ...]
    min_days: int | None
    max_days: int | None
    rest_schedule: tuple[str, ...]
    baby_types: tuple[str, ...]
    holiday_availability: tuple[str, ...]
    transportation: tuple[str, ...]
    notes: str | None


@dataclass(frozen=True, slots=True, repr=False)
class StaffOnboardingApplication:
    profile: StaffOnboardingProfile
    bank: StaffOnboardingBank
    preferences: StaffOnboardingPreferences

    def canonical_payload(self) -> dict[str, object]:
        return asdict(self)


def normalize_staff_onboarding_application(raw: Mapping[str, object]) -> StaffOnboardingApplication:
    sections = _section(raw, "application", {"profile", "bank", "preferences"})
    profile = _section(sections.get("profile"), "profile", {f.name for f in fields(StaffOnboardingProfile)})
    bank = _section(sections.get("bank"), "bank", {f.name for f in fields(StaffOnboardingBank)})
    preferences = _section(
        sections.get("preferences"), "preferences", {f.name for f in fields(StaffOnboardingPreferences)},
    )
    return StaffOnboardingApplication(_profile(profile), _bank(bank), _preferences(preferences))


def _section(raw: object, field: str, allowed: set[str]) -> Mapping[str, object]:
    if not isinstance(raw, Mapping) or set(raw) - allowed:
        raise StaffOnboardingValidationError("staff_application_fields_invalid", field)
    return raw


def _present(value: str | None, field: str) -> str:
    if not value:
        raise StaffOnboardingValidationError("staff_application_value_required", field)
    return value


def _profile(raw: Mapping[str, object]) -> StaffOnboardingProfile:
    for field in _REQUIRED_PROFILE:
        value = raw.get(field)
        if value is None or isinstance(value, str) and not value.strip():
            raise StaffOnboardingValidationError("staff_application_value_required", f"profile.{field}")
    try:
        data = normalize_staff_profile_changes(raw)
    except StaffProfileValidationError as error:
        raise StaffOnboardingValidationError(error.code, f"profile.{error.field or 'value'}") from error
    name = _present(data.get("name"), "profile.name")
    identity_card = _present(data.get("identity_card"), "profile.identity_card")
    birthday = _present(data.get("birthday"), "profile.birthday")
    phone = _present(data.get("phone"), "profile.phone")
    email = _present(data.get("email"), "profile.email")
    city = _present(data.get("city"), "profile.city")
    address = _present(data.get("address"), "profile.address")
    if not _EMAIL.fullmatch(email):
        raise StaffOnboardingValidationError("staff_application_email_invalid", "profile.email")
    if city not in _CITIES:
        raise StaffOnboardingValidationError("staff_application_city_invalid", "profile.city")
    return StaffOnboardingProfile(
        name=name, identity_card=identity_card, birthday=birthday, phone=phone, email=email,
        city=city, address=address, tel=data.get("tel"), tel_ext=data.get("tel_ext"),
        zip_code=data.get("zip_code"), education=data.get("education"),
        emergency_contact_name=data.get("emergency_contact_name"),
        emergency_contact_phone=data.get("emergency_contact_phone"),
    )


def _bank(raw: Mapping[str, object]) -> StaffOnboardingBank:
    codes: dict[str, str] = {}
    for field in ("bank_code", "branch_code", "account_no"):
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip():
            raise StaffOnboardingValidationError("staff_application_bank_text_required", f"bank.{field}")
        codes[field] = value.strip()
    holder = _text(raw.get("account_holder"), "bank.account_holder", 100)
    if holder is None:
        raise StaffOnboardingValidationError("staff_application_value_required", "bank.account_holder")
    try:
        normalize_bank_command({"operation": "add", **codes})
    except StaffBankAccountValidationError as error:
        code = str(error)
        field = code.removeprefix("staff_bank_").removesuffix("_invalid")
        raise StaffOnboardingValidationError(code, f"bank.{field}") from error
    return StaffOnboardingBank(codes["bank_code"], codes["branch_code"], codes["account_no"], holder)


def _text(raw: object, field: str, maximum: int) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw.strip()) > maximum:
        raise StaffOnboardingValidationError("staff_application_text_invalid", field)
    return raw.strip() or None


def _choices(
    raw: object, field: str, allowed: tuple[_T, ...], *, required: bool = False,
) -> tuple[_T, ...]:
    if raw is None:
        raw = ()
    if not isinstance(raw, (list, tuple)):
        raise StaffOnboardingValidationError("staff_application_options_invalid", field)
    selected: set[_T] = set()
    for item in raw:
        if type(item) is not type(allowed[0]) or item not in allowed:
            raise StaffOnboardingValidationError("staff_application_options_invalid", field)
        selected.add(item)
    if required and not selected:
        raise StaffOnboardingValidationError("staff_application_selection_required", field)
    return tuple(value for value in allowed if value in selected)


def _selection_aliases(raw: object, aliases: Mapping[str, str]) -> object:
    if not isinstance(raw, (list, tuple)):
        return raw
    return tuple(aliases.get(item.strip(), item.strip()) if isinstance(item, str) else item for item in raw)


def _days(raw: object, field: str) -> int | None:
    if raw is None:
        return None
    if not isinstance(raw, int) or isinstance(raw, bool) or raw <= 0:
        raise StaffOnboardingValidationError("staff_application_days_invalid", field)
    return raw


def _preferences(raw: Mapping[str, object]) -> StaffOnboardingPreferences:
    holidays = _choices(
        raw.get("holiday_availability"), "preferences.holiday_availability", _HOLIDAYS, required=True,
    )
    if "國定假日必休" in holidays and len(holidays) != 1:
        raise StaffOnboardingValidationError("staff_application_holidays_conflict", "preferences.holiday_availability")
    minimum = _days(raw.get("min_days"), "preferences.min_days")
    maximum = _days(raw.get("max_days"), "preferences.max_days")
    if minimum is not None and maximum is not None and minimum > maximum:
        raise StaffOnboardingValidationError("staff_application_day_range_invalid", "preferences.max_days")
    return StaffOnboardingPreferences(
        service_regions=_choices(raw.get("service_regions"), "preferences.service_regions", RELATION_OPTIONS["service_regions"]),
        service_hours=_choices(raw.get("service_hours"), "preferences.service_hours", _HOURS),
        preferred_start_times=_choices(
            _selection_aliases(raw.get("preferred_start_times"), {"8:00": "08:00", "8:30": "08:30", "9:00": "09:00", "9:30": "09:30"}),
            "preferences.preferred_start_times", _START_TIMES,
        ),
        min_days=minimum,
        max_days=maximum,
        rest_schedule=_choices(
            _selection_aliases(raw.get("rest_schedule"), {"周休一日": "週休一日", "周休二日": "週休二日"}),
            "preferences.rest_schedule", RELATION_OPTIONS["rest_schedule"], required=True,
        ),
        baby_types=_choices(raw.get("baby_types"), "preferences.baby_types", _BABY_TYPES, required=True),
        holiday_availability=holidays,
        transportation=_choices(raw.get("transportation"), "preferences.transportation", _TRANSPORTATION),
        notes=_text(raw.get("notes"), "preferences.notes", 2000),
    )
