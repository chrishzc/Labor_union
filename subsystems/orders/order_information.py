"""Typed Query/Preview contract for the two staff order-information sheets.

The JSON files under ``db/templates/tpl_info_*.json`` are presentation
templates only.  This module owns the bounded projection contract used by the
API and UI; it deliberately has no access to survey JSON or template formulas.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
import hashlib
import json
from pathlib import Path
from typing import Literal, Protocol

from shared_kernel.fingerprints import PreviewFingerprint, fingerprint_payload
from shared_kernel.validation import require_canonical_text, require_positive_integer


TEMPLATE_DIRECTORY = Path(__file__).resolve().parents[2] / "db" / "templates"


class OrderInformationTemplate(StrEnum):
    INFO_01 = "tpl_info_01"
    INFO_02 = "tpl_info_02"


class OrderInformationError(ValueError):
    def __init__(self, code: str, message: str, *, not_found: bool = False) -> None:
        self.code = code
        self.not_found = not_found
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class OrderInformationOwnerSnapshot:
    case_no: str
    assignment_id: int
    facts: Mapping[str, object]
    owner_fingerprints: Mapping[str, str]
    field_issues: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        require_canonical_text(self.case_no, "case number", 50)
        require_positive_integer(self.assignment_id, "assignment id")
        if not isinstance(self.facts, Mapping):
            raise TypeError("order information facts must be a mapping")
        if not isinstance(self.owner_fingerprints, Mapping):
            raise TypeError("order information owner fingerprints must be a mapping")
        if not isinstance(self.field_issues, Mapping):
            raise TypeError("order information field issues must be a mapping")


class OrderInformationRepository(Protocol):
    def load_owner_snapshot(
        self, case_no: str, assignment_id: int | None = None
    ) -> OrderInformationOwnerSnapshot | None: ...


@dataclass(frozen=True, slots=True)
class OrderInformationFieldView:
    field_id: str
    label: str
    owner: str
    source: str | None
    requiredness: str
    status: str
    value: object


@dataclass(frozen=True, slots=True)
class OrderInformationResult:
    template_id: OrderInformationTemplate
    case_no: str
    assignment_id: int
    fields: tuple[OrderInformationFieldView, ...]
    owner_fingerprints: Mapping[str, str]
    blockers: tuple[str, ...]
    warnings: tuple[str, ...]
    preview_fingerprint: PreviewFingerprint

    @property
    def can_render(self) -> bool:
        return not self.blockers


class OrderInformationQueryService:
    """Exact-target, zero-write query and preview for ``tpl_info_01/02``."""

    def __init__(self, repository: OrderInformationRepository) -> None:
        self._repository = repository

    def query(
        self,
        template_id: OrderInformationTemplate | str,
        case_no: str,
        assignment_id: int | None = None,
    ) -> OrderInformationResult:
        return self._build(template_id, case_no, assignment_id)

    def preview(
        self,
        template_id: OrderInformationTemplate | str,
        case_no: str,
        assignment_id: int | None = None,
    ) -> OrderInformationResult:
        return self._build(template_id, case_no, assignment_id)

    def _build(
        self,
        template_id: OrderInformationTemplate | str,
        case_no: str,
        assignment_id: int | None,
    ) -> OrderInformationResult:
        try:
            template = OrderInformationTemplate(template_id)
        except (TypeError, ValueError) as error:
            raise OrderInformationError(
                "order_information_template_not_found",
                "訂單資訊模板不存在。",
                not_found=True,
            ) from error
        canonical_case_no = require_canonical_text(case_no, "case number", 50)
        if assignment_id is not None:
            require_positive_integer(assignment_id, "assignment id")
        snapshot = self._repository.load_owner_snapshot(canonical_case_no, assignment_id)
        if snapshot is None:
            raise OrderInformationError(
                "order_information_target_not_found",
                "找不到指定案件或服務人員指派。",
                not_found=True,
            )
        if snapshot.case_no != canonical_case_no:
            raise OrderInformationError(
                "order_information_target_mismatch",
                "訂單資訊預覽對象身分不一致。",
            )
        if assignment_id is not None and snapshot.assignment_id != assignment_id:
            raise OrderInformationError(
                "order_information_target_mismatch",
                "訂單資訊預覽對象身分不一致。",
            )
        fields, blockers, warnings = _project_fields(
            template, snapshot.facts, snapshot.field_issues
        )
        fingerprint = fingerprint_payload(
            {
                "template_id": template.value,
                "case_no": snapshot.case_no,
                "assignment_id": snapshot.assignment_id,
                "owner_fingerprints": dict(sorted(snapshot.owner_fingerprints.items())),
                "fields": [
                    {"id": field.field_id, "status": field.status, "value": _fingerprint_value(field.value)}
                    for field in fields
                ],
                "blockers": list(blockers),
                "warnings": list(warnings),
            }
        )
        return OrderInformationResult(
            template,
            snapshot.case_no,
            snapshot.assignment_id,
            fields,
            dict(sorted(snapshot.owner_fingerprints.items())),
            blockers,
            warnings,
            fingerprint,
        )


@dataclass(frozen=True, slots=True)
class CandidateInformationSection:
    title: str
    rows: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class CandidateInformationPreview:
    case_no: str
    candidate_id: int
    info_type: int
    staff_name: str
    text: str
    line_sections: tuple[CandidateInformationSection, ...]
    preview_fingerprint: str


@dataclass(frozen=True, slots=True)
class CaseInformationPreview:
    case_no: str
    info_type: int
    start_date: date | None
    line_sections: tuple[CandidateInformationSection, ...]
    content_fingerprint: str
    send_allowed: bool


def build_case_information(case_no, info_type, facts, issues):
    require_canonical_text(case_no, "case number", 50)
    if info_type not in (1, 2):
        raise ValueError("info_type_invalid")
    sections = _candidate_line_sections(info_type, facts, issues)
    return case_information_preview(case_no, info_type, facts.get("assigned_start_date"), sections, True)


def case_information_preview(case_no, info_type, start_date, sections, send_allowed):
    return CaseInformationPreview(case_no, info_type, start_date, sections,
        projection_fingerprint({"case_no": case_no, "info_type": info_type,
                                "sections": [{"title": section.title, "rows": section.rows} for section in sections]}), send_allowed)


def build_weekly_information(case_no, start_date, weekly):
    def weekly_details(row):
        details = (f"每日 {row['service_hours_per_day']:g} 小時 · "
                   f"{row['weekly_work_days']} 天 · 共 {row['weekly_hours']:g} 小時")
        reminder = row.get("special_leave_text")
        return f"{details}\n{reminder}" if reminder else details

    rows = tuple((f"{row['week_start_date']} ～ {row['week_end_date']}", weekly_details(row))
                 for row in weekly["rows"])
    sections = tuple(CandidateInformationSection("每週服務說明", rows[index:index + 30]) for index in range(0, len(rows), 30))
    if not sections:
        sections = (CandidateInformationSection("每週服務說明", (("預計服務日期", "尚未保存"),)),)
    return case_information_preview(case_no, 3, start_date, sections,
                                    weekly["date_basis"] == "confirmed" and not weekly["warnings"] and bool(rows))


def bind_weekly_information(common, candidate_id, staff_name, recipient, *, require_saved_dates=True):
    if require_saved_dates and not common.send_allowed:
        raise ValueError("candidate_weekly_service_dates_not_ready")
    fingerprint = projection_fingerprint({"case_no": common.case_no, "candidate_id": candidate_id,
        "info_type": 3, "content": common.content_fingerprint, "recipient": recipient})
    text = "\n".join(f"{label}：{value}" for section in common.line_sections for label, value in section.rows)
    return CandidateInformationPreview(common.case_no, candidate_id, 3, staff_name, text, common.line_sections, fingerprint)


def build_candidate_information(case_no, candidate_id, info_type, facts, field_issues, recipient_identity):
    """Reuse sheet projection without inventing an assignment or payroll fact."""
    require_canonical_text(case_no, "case number", 50)
    require_positive_integer(candidate_id, "candidate id")
    if info_type not in (1, 2):
        raise ValueError("info_type_invalid")
    text, blockers = build_order_information_message(
        info_type, facts, field_issues,
        "初步接案意願詢問；日期為預計期間，未確認需求請再與工會確認。",
        audience='staff',
    )
    if "order_information_template_invalid" in blockers:
        raise ValueError("order_information_template_invalid")
    line_sections = _candidate_line_sections(info_type, facts, field_issues)
    fingerprint = projection_fingerprint({"case_no": case_no, "candidate_id": candidate_id,
                                          "info_type": info_type, "text": text,
                                          "line_sections": [
                                              {"title": section.title, "rows": section.rows}
                                              for section in line_sections
                                          ], "recipient": recipient_identity})
    return CandidateInformationPreview(
        case_no, candidate_id, info_type, str(facts["staff_name"]), text,
        line_sections, fingerprint,
    )


def _candidate_line_sections(
    info_type: int,
    facts: Mapping[str, object],
    field_issues: Mapping[str, str],
    *,
    include_contact_details: bool = False,
    audience: Literal['staff', 'customer'] = 'staff',
) -> tuple[CandidateInformationSection, ...]:
    template = OrderInformationTemplate.INFO_01 if info_type == 1 else OrderInformationTemplate.INFO_02
    fields, blockers, _warnings = _project_fields(template, facts, field_issues)
    if blockers:
        raise ValueError(blockers[0])
    # Candidate information one includes the service address. Keep customer
    # names, phone numbers and the duplicate address in sheet two out of these rows.
    excluded = {
        "f_101_c1", "f_102_c2", "f_103_c3",
        "f_201_e1", "f_202_e2", "f_203_e3", "f_205_e5",
    }
    info_two_diet = {
        "f_206_e6", "f_207_e7", "f_208_e8", "f_209_e9", "f_210_ea",
        "f_211_eb", "f_212_ec", "f_221_f5",
    }
    info_one_payments = {
        "f_112_cc", "f_113_cd", "f_116_cg", "f_117_ch", "f_118_ci",
        "f_119_cj", "f_120_ck", "f_121_cl", "f_122_cm",
    }
    info_one_other = {"f_114_ce", "f_115_cf"}
    grouped: dict[str, list[tuple[str, str]]] = {}
    labels = {
        "f_104_c4": "預計服務開始日", "f_105_c5": "預計服務結束日",
        "f_106_c6": "每日服務時數", "f_107_c7": "希望服務天數",
        "f_109_c9": "下廚需求", "f_114_ce": "特殊休假日",
        "f_115_cf": "注意事項",
        "f_112_cc": "訂金金額", "f_113_cd": "預計訂金繳款日",
        "f_116_cg": "第一期金額", "f_117_ch": "預計第一期繳款日",
        "f_118_ci": "第二期金額", "f_119_cj": "預計第二期繳款日",
        "f_120_ck": "樓層費",
        "f_122_cm": "客戶應付總額",
    }
    for item in fields:
        if item.field_id in excluded and not include_contact_details:
            continue
        if info_type == 1 and audience == 'staff' and item.field_id in info_one_payments:
            continue
        section = (
            (
                "客戶付款約定" if item.field_id in info_one_payments
                else "其他約定" if item.field_id in info_one_other
                else "服務約定"
            )
            if info_type == 1
            else "飲食與照護需求" if item.field_id in info_two_diet else "服務環境與費用約定"
        )
        grouped.setdefault(section, []).append(
            (labels.get(item.field_id, item.label.rstrip("：")), _candidate_field_value(item))
        )
    if info_type == 1 and audience == 'staff':
        unit = facts.get('staff_salary_unit')
        grouped['月嫂薪資'] = [
            ('薪資單價', f'NT$ {unit:,}／時' if isinstance(unit, int) else str(unit or '待確認')),
            ('預估總薪資', str(facts.get('staff_salary_total') or '待確認')),
            ('預計付款日', str(facts.get('staff_salary_due') or '待確認')),
        ]
    return tuple(
        CandidateInformationSection(title, tuple(rows))
        for title, rows in grouped.items()
        if rows
    )


def _candidate_field_value(item: OrderInformationFieldView) -> str:
    if item.field_id in {"f_114_ce", "f_115_cf"} and (
        item.status in {"absent", "missing"} or _is_missing(item.value)
    ):
        return "無"
    if item.status == "absent":
        return "不適用" if item.requiredness == "conditional" else "待確認"
    if item.status in {"missing", "unresolved"} or _is_missing(item.value):
        return "待確認"
    if item.field_id == "f_109_c9" and isinstance(item.value, bool):
        return "需要下廚" if item.value else "不需要下廚"
    if item.field_id in {
        "f_112_cc", "f_116_cg", "f_118_ci", "f_120_ck", "f_122_cm"
    } and isinstance(item.value, (int, float, Decimal)) and not isinstance(item.value, bool):
        return f"NT$ {int(item.value):,}"
    return str(_fingerprint_value(item.value))


def build_formal_information_sections(info_type, facts, field_issues):
    """Full customer sheet projection for the formal recommendation."""
    if info_type not in (1, 2):
        raise ValueError("info_type_invalid")
    return _candidate_line_sections(info_type, facts, field_issues, include_contact_details=True, audience='customer')


def build_order_information_message(
    info_type: int,
    facts: Mapping[str, object],
    field_issues: Mapping[str, str],
    introduction: str,
    *,
    audience: Literal['staff', 'customer'] = 'customer',
) -> tuple[str, tuple[str, ...]]:
    """Render the canonical sheet fields for any bounded recipient workflow.

    Candidate staff sheets show Payroll estimates; customer sheets show Client
    Finance payment terms. Their financial sections are never interchangeable.
    """
    if info_type not in (1, 2):
        raise ValueError("info_type_invalid")
    template = OrderInformationTemplate.INFO_01 if info_type == 1 else OrderInformationTemplate.INFO_02
    fields, blockers, _warnings = _project_fields(template, facts, field_issues)
    lines = [f"訂單資訊－{info_type}", introduction]
    if info_type == 1 and audience == 'staff':
        labels = {'預計服務開始日': '預計服務開始日期', '預計服務結束日': '預計服務結束日期'}
        lines.extend(f"{labels.get(label, label)}：{value}" for section in _candidate_line_sections(info_type, facts, field_issues)
                     for label, value in section.rows)
        text = '\n'.join(lines)
        if len(text.encode('utf-16-le')) // 2 > 5000:
            raise ValueError('candidate_information_message_too_long')
        return text, blockers
    labels = {"f_104_c4": "預計服務開始日期", "f_105_c5": "預計服務結束日期", "f_106_c6": "每日服務時數"}
    for item in fields:
        lines.append(f"{labels.get(item.field_id, item.label)}：{_candidate_field_value(item)}")
    if info_type == 2:
        lines.extend(("食材準備參考（請另確認需求，非全部必購）：",
                      "中藥／食材：四物、四君、四神、枸杞、紅棗、黃耆、杜仲、大豐草、黑豆、紅豆、白木耳、紫米、桂圓肉、米酒、麻油",
                      "肉品：雞腿、雞胸、排骨、豬／牛肉絲、絞肉、雞蛋、魚排",
                      "蔬菜：青菜、紅蘿蔔、薑、香菇、其他菇類、豆製品"))
    text = "\n".join(lines)
    if len(text.encode("utf-16-le")) // 2 > 5000:
        raise ValueError("candidate_information_message_too_long")
    return text, blockers


def _project_fields(
    template: OrderInformationTemplate,
    facts: Mapping[str, object],
    field_issues: Mapping[str, str],
) -> tuple[
    tuple[OrderInformationFieldView, ...], tuple[str, ...], tuple[str, ...]
]:
    path = TEMPLATE_DIRECTORY / f"{template.value}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise OrderInformationError(
            "order_information_template_invalid", "訂單資訊模板無法讀取。"
        ) from error
    raw_fields = payload.get("fields") if isinstance(payload, dict) else None
    if not isinstance(raw_fields, list):
        raise OrderInformationError(
            "order_information_template_invalid", "訂單資訊模板欄位不正確。"
        )
    projected: list[OrderInformationFieldView] = []
    blockers: set[str] = set()
    warnings: set[str] = set()
    for raw in raw_fields:
        if not isinstance(raw, Mapping):
            blockers.add("order_information_template_invalid")
            continue
        field_id = raw.get("id")
        label = raw.get("label")
        owner = raw.get("owner")
        source = raw.get("source")
        requiredness = raw.get("requiredness")
        status = raw.get("status", "resolved")
        key = raw.get("db_key")
        if (
            not isinstance(field_id, str)
            or not isinstance(label, str)
            or not isinstance(owner, str)
            or (source is not None and not isinstance(source, str))
            or requiredness not in {"required", "conditional", "optional"}
            or status not in {"resolved", "unresolved"}
            or not isinstance(key, str)
        ):
            blockers.add("order_information_template_invalid")
            continue
        value = facts.get(key)
        field_status = status
        issue = field_issues.get(key)
        if issue:
            warnings.add(f"order_information_source_{issue}:{field_id}")
            field_status = "missing"
        elif status == "unresolved":
            warnings.add(f"order_information_source_unresolved:{field_id}")
        elif requiredness == "required" and _is_missing(value):
            warnings.add(f"order_information_required_field_missing:{field_id}")
            field_status = "missing"
        elif requiredness == "conditional" and _is_missing(value):
            field_status = "absent"
        elif requiredness == "optional" and _is_missing(value):
            field_status = "absent"
        projected.append(
            OrderInformationFieldView(
                field_id, label, owner, source, requiredness, field_status, value
            )
        )
    return tuple(projected), tuple(sorted(blockers)), tuple(sorted(warnings))


def _is_missing(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _fingerprint_value(value: object) -> object:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _fingerprint_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_fingerprint_value(item) for item in value]
    return value


def projection_fingerprint(values: Mapping[str, object]) -> str:
    payload = json.dumps(
        values, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


__all__ = [
    "CandidateInformationSection",
    "OrderInformationError",
    "OrderInformationFieldView",
    "OrderInformationOwnerSnapshot",
    "OrderInformationQueryService",
    "OrderInformationRepository",
    "OrderInformationResult",
    "OrderInformationTemplate",
    "build_order_information_message",
    "projection_fingerprint",
]
