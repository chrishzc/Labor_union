"""Named registration answers shared by query and effective corrections."""

import json
import re
from collections.abc import Mapping
from domains.case_import.refund_account import mask_refund_values

REGISTRATION_DETAIL_FIELDS = ("id_number", "holiday_double_pay", "ingredient_purchase")
INGREDIENT_PURCHASE_SURVEY_FIELD = "代購食材"
INGREDIENT_PURCHASE_OPTIONS = ("需月嫂代購(實報實銷)", "自行準備")
HOLIDAY_DOUBLE_PAY_SURVEY_FIELD = "三節假日是否願意支付雙倍薪水"
BIRTH_ORDER_SURVEY_FIELD = "第幾胎"
_MAX_SAFE_INTEGER = 9_007_199_254_740_991
_FULLWIDTH_ASCII = str.maketrans({chr(code): chr(code - 0xFEE0) for code in range(0xFF01, 0xFF5F)})


def mask_beclass_values(values: Mapping[str, object]) -> dict[str, object]:
    result = mask_refund_values(values)
    if result.get("id_number"):
        result["id_number"] = "**********"
    return result


def normalize_id_number(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("id_number_invalid")
    candidate = value.strip().translate(_FULLWIDTH_ASCII).upper()
    if not candidate:
        return None
    if not re.fullmatch(r"[A-Z][0-9]{9}", candidate):
        raise ValueError("id_number_invalid")
    return candidate


def normalize_holiday_double_pay(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("holiday_double_pay_invalid")
    candidate = value.strip()
    if not candidate:
        return None
    if candidate not in {"是", "否"}:
        raise ValueError("holiday_double_pay_invalid")
    return candidate


def normalize_ingredient_purchase(value: object) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or value.strip() not in INGREDIENT_PURCHASE_OPTIONS:
        raise ValueError("ingredient_purchase_invalid")
    return value.strip()


def _registration_survey(raw: object) -> Mapping[str, object]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = None
    return raw if isinstance(raw, Mapping) else {}


def normalize_birth_order(value: object) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or abs(value) > _MAX_SAFE_INTEGER:
        raise ValueError("birth_order_invalid")
    return value


def project_birth_order(raw: object) -> int | None:
    try:
        return normalize_birth_order(_registration_survey(raw).get(BIRTH_ORDER_SURVEY_FIELD))
    except ValueError:
        return None


def project_registration_details(raw: object) -> dict[str, str | None]:
    survey = _registration_survey(raw)
    try:
        id_number = normalize_id_number(survey.get("身分證字號"))
    except ValueError:
        id_number = None
    try:
        holiday_double_pay = normalize_holiday_double_pay(survey.get(HOLIDAY_DOUBLE_PAY_SURVEY_FIELD))
    except ValueError:
        holiday_double_pay = None
    try:
        ingredient_purchase = normalize_ingredient_purchase(survey.get(INGREDIENT_PURCHASE_SURVEY_FIELD))
    except ValueError:
        ingredient_purchase = None
    return {"id_number": id_number, "holiday_double_pay": holiday_double_pay, "ingredient_purchase": ingredient_purchase}
