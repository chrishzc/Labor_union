"""第三步「詢問月嫂意願」薪資試算：可整合的純函式候選。

範圍與邊界（依本切片契約）：
- 只做試算，不建立正式應付或核銷，不寫資料庫，不改對外欄位、
  付款日期規則或第五步；本模組無任何 I/O。
- 模式必須明示（InquiryMode），候選人數不參與模式決定。
- 全案模式取本案有效預定服務日與全案樓層費；已存推薦分段模式
  取該月嫂負責的服務日與她的樓層費份額。分段缺失或不一致
  直接回錯，絕不退回全案，也不把缺失金額補 0。
- 輸入是已明確列出的服務日（ServiceDay），不從每週服務說明
  重新數天數。
- 每個服務日攜帶已由既有計價規則分好的適用時薪切片
  （RateSlice）；若有級距，分配結果已在切片中，本模組不重置
  級距、不另發明級距或樓層費分配。樓層費亦為已分配值。
- 公式：基本薪資（負責時數 × 適用時薪，逐切片加總）
  ＋假日加成（僅負責日期中「啟用且適用本案」的假日，
  按該日切片時薪補一倍；基本薪資已含該日，不重計，
  樓層費不加倍）＋樓層費份額。
- 預覽與寄送消費同一份 PreparedInquiry（同一詢問範圍與
  同一試算結果）；寄送入口由接線端注入，本模組不實作寄送。

金額與時數接受 Decimal / int / str；float 一律拒絕，
避免二進位浮點誤差被靜默帶入試算。本模組不做任何捨入，
回傳 Decimal 精確加總；既有系統若有捨入規則，須由接線端
依既有規則處理（待核，見交付說明）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Callable, Iterable, Optional, Tuple, TypeVar, Union

__all__ = [
    "TrialInputError",
    "FullCaseDataError",
    "SegmentDataError",
    "InquiryMode",
    "RateSlice",
    "ServiceDay",
    "Holiday",
    "FullCaseData",
    "SegmentData",
    "TrialInput",
    "TrialResult",
    "PreparedInquiry",
    "resolve_trial_input",
    "calculate_trial",
    "prepare_inquiry",
    "preview_estimate",
    "send_inquiry",
]

MoneyLike = Union[Decimal, int, str]


class TrialInputError(ValueError):
    """試算輸入缺失、不一致或不合法。"""


class FullCaseDataError(TrialInputError):
    """全案模式所需資料缺失或不一致。"""


class SegmentDataError(TrialInputError):
    """已存推薦分段資料缺失或不一致；不得退回全案。"""


class InquiryMode(Enum):
    FULL_CASE = "full_case"
    SAVED_SEGMENT = "saved_segment"


def _decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool):
        raise TrialInputError(f"{field} 不得為 bool")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except InvalidOperation as exc:
            raise TrialInputError(f"{field} 不是合法數字：{value!r}") from exc
    elif isinstance(value, float):
        raise TrialInputError(f"{field} 不接受 float，請改用 Decimal/int/str")
    else:
        raise TrialInputError(f"{field} 型別不支援：{type(value).__name__}")
    if not result.is_finite():
        raise TrialInputError(f"{field} 必須為有限數字")
    return result


def _check_date(value: object, field: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise TrialInputError(f"{field} 必須為 datetime.date")
    return value


@dataclass(frozen=True)
class RateSlice:
    """已分配好的適用時薪切片：一段時數乘以其適用時薪。

    級距分配已由既有計價規則完成並反映在切片中；
    同一天跨級距時以多個切片表示。
    """

    hours: MoneyLike
    hourly_rate: MoneyLike

    def __post_init__(self) -> None:
        hours = _decimal(self.hours, "RateSlice.hours")
        rate = _decimal(self.hourly_rate, "RateSlice.hourly_rate")
        if hours <= 0:
            raise TrialInputError("RateSlice.hours 必須大於 0")
        if rate < 0:
            raise TrialInputError("RateSlice.hourly_rate 不得為負數")
        object.__setattr__(self, "hours", hours)
        object.__setattr__(self, "hourly_rate", rate)

    @property
    def amount(self) -> Decimal:
        return self.hours * self.hourly_rate


@dataclass(frozen=True)
class ServiceDay:
    """一個明確列出的負責服務日，攜帶其時薪切片。"""

    service_date: date
    rate_slices: Tuple[RateSlice, ...]

    def __post_init__(self) -> None:
        _check_date(self.service_date, "ServiceDay.service_date")
        slices = tuple(self.rate_slices)
        if not slices:
            raise TrialInputError(
                f"{self.service_date} 缺少適用時薪切片，不得以預設時薪補齊"
            )
        for item in slices:
            if not isinstance(item, RateSlice):
                raise TrialInputError("ServiceDay.rate_slices 必須皆為 RateSlice")
        object.__setattr__(self, "rate_slices", slices)

    @property
    def hours(self) -> Decimal:
        return sum((s.hours for s in self.rate_slices), Decimal("0"))

    @property
    def amount(self) -> Decimal:
        return sum((s.amount for s in self.rate_slices), Decimal("0"))


@dataclass(frozen=True)
class Holiday:
    """假日條目：啟用與適用本案皆須明示，不設預設值。"""

    holiday_date: date
    enabled: bool
    applicable_to_case: bool

    def __post_init__(self) -> None:
        _check_date(self.holiday_date, "Holiday.holiday_date")
        if type(self.enabled) is not bool:
            raise TrialInputError("Holiday.enabled 必須為 bool")
        if type(self.applicable_to_case) is not bool:
            raise TrialInputError("Holiday.applicable_to_case 必須為 bool")

    @property
    def bonus_eligible(self) -> bool:
        return self.enabled and self.applicable_to_case


@dataclass(frozen=True)
class FullCaseData:
    """全案模式來源：本案有效預定服務日與全案樓層費。

    欄位允許 None 以表示資料缺失；缺失在 resolve 時回錯，
    不在此補 0 或以其他來源代替。
    """

    effective_service_days: Optional[Tuple[ServiceDay, ...]]
    floor_fee: Optional[MoneyLike]


@dataclass(frozen=True)
class SegmentData:
    """已存推薦分段：某月嫂負責的服務日與她的樓層費份額。

    declared_day_count 若提供，必須與 service_days 筆數一致；
    floor_fee_share 為 None 表示份額缺失（與已分配的 0 不同）。
    """

    caregiver_id: Optional[str]
    service_days: Optional[Tuple[ServiceDay, ...]]
    floor_fee_share: Optional[MoneyLike]
    declared_day_count: Optional[int] = None


@dataclass(frozen=True)
class TrialInput:
    """兩種模式整理後的同一試算輸入。"""

    service_days: Tuple[ServiceDay, ...]
    floor_fee: MoneyLike
    holidays: Tuple[Holiday, ...] = ()

    def __post_init__(self) -> None:
        days = _validated_service_days(
            self.service_days, TrialInputError, "TrialInput.service_days"
        )
        fee = _validated_floor_fee(
            self.floor_fee, TrialInputError, "TrialInput.floor_fee"
        )
        holidays = tuple(self.holidays)
        for item in holidays:
            if not isinstance(item, Holiday):
                raise TrialInputError("TrialInput.holidays 必須皆為 Holiday")
        _holiday_eligibility(holidays)
        object.__setattr__(self, "service_days", days)
        object.__setattr__(self, "floor_fee", fee)
        object.__setattr__(self, "holidays", holidays)


@dataclass(frozen=True)
class TrialResult:
    base_salary: Decimal
    holiday_bonus: Decimal
    floor_fee: Decimal
    total_estimate: Decimal
    responsible_day_count: int
    responsible_hours: Decimal
    holiday_bonus_dates: Tuple[date, ...]


@dataclass(frozen=True)
class PreparedInquiry:
    """一次詢問的範圍與試算，預覽與寄送共同消費此物件。"""

    mode: InquiryMode
    caregiver_id: Optional[str]
    trial_input: TrialInput
    trial_result: TrialResult


def _validated_service_days(raw, error_cls, label: str) -> Tuple[ServiceDay, ...]:
    if raw is None:
        raise error_cls(f"{label} 缺失")
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Iterable):
        raise error_cls(f"{label} 必須為 ServiceDay 序列")
    days = tuple(raw)
    if not days:
        raise error_cls(f"{label} 不得為空")
    seen = set()
    for day in days:
        if not isinstance(day, ServiceDay):
            raise error_cls(f"{label} 必須皆為 ServiceDay")
        if day.service_date in seen:
            raise error_cls(f"{label} 日期重複：{day.service_date}")
        seen.add(day.service_date)
    return days


def _validated_floor_fee(raw, error_cls, label: str) -> Decimal:
    if raw is None:
        raise error_cls(f"{label} 缺失，不得補 0")
    fee = _decimal(raw, label)
    if fee < 0:
        raise error_cls(f"{label} 不得為負數")
    return fee


def _holiday_eligibility(holidays: Tuple[Holiday, ...]) -> dict:
    eligibility = {}
    flags = {}
    for holiday in holidays:
        key = holiday.holiday_date
        current = (holiday.enabled, holiday.applicable_to_case)
        if key in flags and flags[key] != current:
            raise TrialInputError(f"假日 {key} 有互相矛盾的啟用/適用標記")
        flags[key] = current
        eligibility[key] = holiday.bonus_eligible
    return eligibility


def resolve_trial_input(
    mode: InquiryMode,
    *,
    holidays: Tuple[Holiday, ...] = (),
    full_case: Optional[FullCaseData] = None,
    segment: Optional[SegmentData] = None,
    caregiver_id: Optional[str] = None,
) -> TrialInput:
    """把全案或分段來源整理為同一 TrialInput。

    模式只由 mode 決定。分段模式下 full_case 若提供，
    僅用於一致性核對（分段日期必須落在全案有效日期內），
    絕不以全案天數、日期或樓層費補齊分段。
    """
    if not isinstance(mode, InquiryMode):
        raise TrialInputError("mode 必須為 InquiryMode，候選人數不得決定模式")
    holidays = tuple(holidays)

    if mode is InquiryMode.FULL_CASE:
        if full_case is None:
            raise FullCaseDataError("全案模式缺少 FullCaseData")
        days = _validated_service_days(
            full_case.effective_service_days,
            FullCaseDataError,
            "FullCaseData.effective_service_days",
        )
        fee = _validated_floor_fee(
            full_case.floor_fee, FullCaseDataError, "FullCaseData.floor_fee"
        )
        return TrialInput(service_days=days, floor_fee=fee, holidays=holidays)

    # SAVED_SEGMENT：缺失或不一致直接回錯，不退回全案。
    if segment is None:
        raise SegmentDataError("分段模式缺少已存推薦分段，不得退回全案")
    if not segment.caregiver_id:
        raise SegmentDataError("分段缺少 caregiver_id")
    if caregiver_id is not None and segment.caregiver_id != caregiver_id:
        raise SegmentDataError(
            f"分段 caregiver_id {segment.caregiver_id!r} 與詢問對象 {caregiver_id!r} 不一致"
        )
    days = _validated_service_days(
        segment.service_days, SegmentDataError, "SegmentData.service_days"
    )
    if segment.declared_day_count is not None:
        declared = segment.declared_day_count
        if isinstance(declared, bool) or not isinstance(declared, int):
            raise SegmentDataError("SegmentData.declared_day_count 必須為 int")
        if declared != len(days):
            raise SegmentDataError(
                f"分段宣告天數 {declared} 與實際服務日筆數 {len(days)} 不一致"
            )
    fee = _validated_floor_fee(
        segment.floor_fee_share, SegmentDataError, "SegmentData.floor_fee_share"
    )
    if full_case is not None:
        full_days = _validated_service_days(
            full_case.effective_service_days,
            SegmentDataError,
            "FullCaseData.effective_service_days（分段一致性核對）",
        )
        full_dates = {d.service_date for d in full_days}
        outside = [d.service_date for d in days if d.service_date not in full_dates]
        if outside:
            raise SegmentDataError(f"分段日期不在全案有效日期內：{outside}")
    return TrialInput(service_days=days, floor_fee=fee, holidays=holidays)


def calculate_trial(trial_input: TrialInput) -> TrialResult:
    """唯一一套試算：基本薪資＋假日加成＋樓層費份額。"""
    if not isinstance(trial_input, TrialInput):
        raise TrialInputError("calculate_trial 需要 TrialInput")
    eligibility = _holiday_eligibility(trial_input.holidays)
    base = Decimal("0")
    bonus = Decimal("0")
    hours = Decimal("0")
    bonus_dates = []
    for day in trial_input.service_days:
        base += day.amount
        hours += day.hours
        if eligibility.get(day.service_date, False):
            # 基本薪資已含該日；此處僅按該日切片時薪補一倍，
            # 樓層費不參與加成、不加倍。
            bonus += day.amount
            bonus_dates.append(day.service_date)
    floor_fee = trial_input.floor_fee
    return TrialResult(
        base_salary=base,
        holiday_bonus=bonus,
        floor_fee=floor_fee,
        total_estimate=base + bonus + floor_fee,
        responsible_day_count=len(trial_input.service_days),
        responsible_hours=hours,
        holiday_bonus_dates=tuple(bonus_dates),
    )


def prepare_inquiry(
    mode: InquiryMode,
    *,
    holidays: Tuple[Holiday, ...] = (),
    full_case: Optional[FullCaseData] = None,
    segment: Optional[SegmentData] = None,
    caregiver_id: Optional[str] = None,
) -> PreparedInquiry:
    """整理範圍並試算一次；預覽與寄送應消費回傳的同一物件。"""
    trial_input = resolve_trial_input(
        mode,
        holidays=holidays,
        full_case=full_case,
        segment=segment,
        caregiver_id=caregiver_id,
    )
    effective_caregiver_id = caregiver_id
    if effective_caregiver_id is None and segment is not None:
        effective_caregiver_id = segment.caregiver_id
    return PreparedInquiry(
        mode=mode,
        caregiver_id=effective_caregiver_id,
        trial_input=trial_input,
        trial_result=calculate_trial(trial_input),
    )


def preview_estimate(prepared: PreparedInquiry) -> Decimal:
    """預覽只讀 prepared 的試算，不重新整理範圍或重算。"""
    if not isinstance(prepared, PreparedInquiry):
        raise TrialInputError("preview_estimate 需要 PreparedInquiry")
    return prepared.trial_result.total_estimate


T = TypeVar("T")


def send_inquiry(
    prepared: PreparedInquiry, sender: Callable[[PreparedInquiry], T]
) -> T:
    """把同一份 prepared 交給既有寄送入口。

    sender 由實際接線提供（待核）；本函式不建立正式應付、
    核銷或任何持久化紀錄，只保證寄送消費的範圍與試算
    與預覽相同。
    """
    if not isinstance(prepared, PreparedInquiry):
        raise TrialInputError("send_inquiry 需要 PreparedInquiry")
    if not callable(sender):
        raise TrialInputError("sender 必須為可呼叫的既有寄送入口")
    return sender(prepared)
