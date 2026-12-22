"""Pure Flex renderers for matching invitations and profile decisions."""

from __future__ import annotations

from typing import Mapping, Sequence

from domains.line.canonical_payload import canonical_line_payload_json
from domains.scheduling.matching_communication import MatchingNotificationKind

MATCHING_ASSISTANCE_DIRECTIONS = "如有配對疑問，請直接在此官方帳號聊天室留言。"


def caregiver_information_card(
    kind: MatchingNotificationKind,
    facts: Mapping[str, object],
    interaction_token: str,
) -> str:
    title = "服務案件資訊（一）" if kind is MatchingNotificationKind.CAREGIVER_INFO_1 else "服務案件資訊（二）"
    rows = _caregiver_fact_rows(kind, facts)
    contents = [_title(title), *(_fact_row(label, value) for label, value in rows)]
    contents.append(_notice("請確認檔期與條件後回覆是否願意承接。"))
    return canonical_line_payload_json(
        _bubble_payload(title, contents, _caregiver_actions(interaction_token))
    )


def candidate_contact_information_card(
    case_no: str,
    info_type: int,
    information_sections: Sequence[tuple[str, Sequence[tuple[str, str]]]],
    interaction_reference: str,
) -> str:
    """Render redacted candidate information as readable table sections."""
    if not isinstance(case_no, str) or not case_no.strip():
        raise ValueError("candidate order number is required")
    if info_type not in {1, 2, 3}:
        raise ValueError("candidate information type is invalid")
    if not information_sections:
        raise ValueError("candidate information sections are required")
    if not isinstance(interaction_reference, str) or not interaction_reference.strip():
        raise ValueError("candidate interaction reference is required")
    title = f"訂單編號：{case_no.strip()}"
    body = [_title(title)]
    body.extend(_information_table_section(section_title, rows) for section_title, rows in information_sections)
    if info_type == 2:
        body.append(_information_table_section("食材準備參考", (
            ("中藥／食材", "四物、四君、四神、枸杞、紅棗、黃耆、杜仲、大豐草、黑豆、紅豆、白木耳、紫米、桂圓肉、米酒、麻油"),
            ("肉品", "雞腿、雞胸、排骨、豬／牛肉絲、絞肉、雞蛋、魚排"),
            ("蔬菜", "青菜、紅蘿蔔、薑、香菇、其他菇類、豆製品"),
        )))
    if info_type == 3:
        body.append(_notice("預計服務日期說明；正式排班仍須由工會確認。"))
        return canonical_line_payload_json(_bubble_payload(title, body, []))
    body.append(_notice("請確認檔期與條件後回覆是否願意承接。"))
    body.append(_notice("有疑問請直接聯絡工會。"))
    actions = [
        _candidate_contact_button("可以接案", interaction_reference, "willing", "#06C755"),
        _candidate_contact_button("無法接案", interaction_reference, "unwilling", "#6B7280"),
    ]
    return canonical_line_payload_json(_bubble_payload(title, body, actions))


def _information_table_section(title: str, rows: Sequence[tuple[str, str]]) -> dict[str, object]:
    if not isinstance(title, str) or not title.strip() or not rows:
        raise ValueError("candidate information table section is invalid")
    contents: list[dict[str, object]] = [{
        "type": "text", "text": title.strip(), "weight": "bold", "size": "md",
        "color": "#7A4E2D", "wrap": True,
    }]
    for index, row in enumerate(rows):
        if not isinstance(row, tuple) or len(row) != 2:
            raise ValueError("candidate information table row is invalid")
        label, value = row
        if index:
            contents.append({"type": "separator", "margin": "sm", "color": "#E5E7EB"})
        contents.append({
            "type": "box", "layout": "vertical", "spacing": "xs", "margin": "sm",
            "contents": [
                {"type": "text", "text": str(label), "size": "xs", "color": "#6B7280", "wrap": True},
                {"type": "text", "text": str(value), "size": "sm", "color": "#222222", "wrap": True},
            ],
        })
    return {
        "type": "box", "layout": "vertical", "spacing": "xs", "margin": "lg",
        "contents": contents,
    }


def customer_profiles_card(
    case_no: str,
    profiles: Sequence[Mapping[str, object]],
    interaction_token: str,
    note: str,
) -> str:
    bubbles = [_profile_bubble(profile) for profile in profiles]
    bubbles.append(_customer_decision_bubble(case_no, interaction_token, note))
    payload = {
        "type": "flex",
        "altText": f"案件 {case_no} 的月嫂資料與確認",
        "contents": {"type": "carousel", "contents": bubbles},
    }
    return canonical_line_payload_json(payload)


def customer_confirmation_card(
    case_no: str,
    profiles: Sequence[Mapping[str, object]],
    order_information_1: Sequence[Mapping[str, object]],
    order_information_2: Sequence[Mapping[str, object]],
    weekly_service_rows: Sequence[Mapping[str, object]],
    interaction_token: str,
    note: str,
    *,
    bank_account_info: Mapping[str, str] | None = None,
) -> str:
    """Build the confirmation Flex card for the single delivery package."""
    unique_profiles: dict[int, Mapping[str, object]] = {}
    for profile in profiles:
        staff_id = int(profile["id"])
        unique_profiles.setdefault(staff_id, profile)
    bubbles = [_profile_bubble(profile) for profile in unique_profiles.values()]
    bubbles.extend((
        _text_bubble("訂單資訊－1", _package_text(order_information_1)),
        _text_bubble("訂單資訊－2", _package_text(order_information_2)),
        _text_bubble("每周服務中說明", _weekly_text(weekly_service_rows)),
        _customer_decision_bubble(case_no, interaction_token, note, bank_account_info),
    ))
    if len(bubbles) > 12:
        raise ValueError("customer confirmation package exceeds LINE carousel limit")
    return canonical_line_payload_json({
        "type": "flex", "altText": f"案件 {case_no} 的完整確認資訊",
        "contents": {"type": "carousel", "contents": bubbles},
    })


def _caregiver_fact_rows(kind, facts):
    common = (
        ("案件編號", facts.get("case_no")),
        ("服務區間", f"{facts.get('start_date')} ～ {facts.get('end_date')}"),
        ("服務縣市", facts.get("city") or "未提供"),
    )
    if kind is MatchingNotificationKind.CAREGIVER_INFO_1:
        rows = [*common, ("服務方式", facts.get("service_type") or "未提供")]
        if facts.get("staff_salary_total"):
            rows.append(("預估總薪資", facts.get("staff_salary_total")))
        if facts.get("staff_salary_due"):
            rows.append(("預計付款日", facts.get("staff_salary_due")))
        return tuple(rows)
    return (
        *common,
        ("服務時段", facts.get("service_time") or "未提供"),
        ("胎數", facts.get("multi_birth_count") or "未提供"),
        ("居住型態", facts.get("residence_type") or "未提供"),
    )


def _profile_bubble(profile):
    name = str(profile.get("name") or "月嫂")
    if profile.get("staff_web_url"):
        return _bubble([_title(name), _notice("開啟網頁後，照片可能需要一點時間才會顯示，請稍等。")], [{
            "type": "button", "style": "link",
            "action": {"type": "uri", "label": "查看月嫂個人網頁", "uri": profile["staff_web_url"]},
        }])
    rows = (
        ("居住地", profile.get("city") or "未提供"),
        ("照護寶寶數", profile.get("care_babies") or 1),
        ("嬰幼兒按摩證書", "有" if profile.get("has_massage_cert") else "未登記"),
        ("服務區域", _list_text(profile.get("service_regions"))),
        ("技能與偏好", _list_text(profile.get("special_skills"))),
    )
    body = [_title(name), *(_fact_row(label, value) for label, value in rows)]
    return _bubble(body)


def _text_bubble(title, text):
    return _bubble([_title(title), {"type": "text", "text": text, "size": "sm", "wrap": True}])


def _package_text(items):
    return "\n\n".join(str(item.get("text") or "") for item in items) or "目前無法產生資料。"


def _weekly_text(rows):
    return "\n\n".join(
        "\n".join((
            f"週數：{row.get('week_number')}", f"序號：{row.get('serial_number')}",
            f"市府案號：{row.get('case_no')}", f"雇主：{row.get('employer_name')}",
            f"每週起始日：{row.get('week_start_date')}", f"每週結束日：{row.get('week_end_date')}",
            f"服務時數：{row.get('service_hours_per_day')}", f"每周工作日數：{row.get('weekly_work_days')}",
            f"每周工時：{row.get('weekly_hours')}",
            *((f"特殊休假：{row.get('special_leave_text')}",) if row.get('special_leave_text') else ()),
        )) for row in rows
    ) or "目前無法產生每周服務中說明。"


def _customer_decision_bubble(case_no, token, note, bank_account_info=None):
    body = [
        _title("請確認配對方案"),
        _fact_row("案件編號", case_no),
        _notice(note),
    ]
    actions = _customer_actions(token)
    if bank_account_info is not None:
        account = bank_account_info["virtual_account"]
        if account.isascii() and account.isdigit():
            bank = bank_account_info["bank_name"].replace("商業銀行", "").replace("銀行", "")
            code = bank_account_info["bank_code"]
            actions.append({
                "type": "button", "style": "secondary", "height": "sm",
                "color": "#1E40AF",
                "action": {"type": "clipboard", "label": f"📋 複製帳號 ({bank}{code})",
                           "clipboardText": account},
            })
    return _bubble(body, actions)


def _bubble_payload(alt_text, body, footer):
    return {
        "type": "flex",
        "altText": alt_text,
        "contents": _bubble(body, footer),
    }


def _bubble(body, footer=None):
    bubble = {
        "type": "bubble",
        "body": {"type": "box", "layout": "vertical", "spacing": "md", "contents": body},
    }
    if footer:
        bubble["footer"] = {"type": "box", "layout": "vertical", "spacing": "sm", "contents": footer}
    return bubble


def _title(text):
    return {"type": "text", "text": str(text), "weight": "bold", "size": "xl", "wrap": True}


def _fact_row(label, value):
    return {
        "type": "box",
        "layout": "baseline",
        "contents": [
            {"type": "text", "text": str(label), "size": "sm", "color": "#666666", "flex": 3},
            {"type": "text", "text": str(value), "size": "sm", "wrap": True, "flex": 5},
        ],
    }


def _notice(text):
    return {"type": "text", "text": str(text), "size": "sm", "wrap": True, "color": "#444444"}


def _caregiver_actions(token):
    return [
        _postback_button("願意承接", token, "willing", "#06C755"),
        _postback_button("目前無法承接", token, "unwilling", "#888888"),
    ]


def _customer_actions(token):
    return [
        _postback_button("接受此配對", token, "accepted", "#06C755"),
        _notice(MATCHING_ASSISTANCE_DIRECTIONS),
    ]


def _postback_button(label, token, decision, color):
    return {
        "type": "button",
        "style": "primary",
        "color": color,
        "action": {
            "type": "postback",
            "label": label,
            "data": f"matching:{token}:{decision}",
            "displayText": label,
        },
    }


def _candidate_contact_button(label, reference, willingness, color):
    return {
        "type": "button",
        "style": "primary",
        "color": color,
        "action": {
            "type": "postback",
            "label": label,
            "data": f"candidate-contact:{reference}:{willingness}",
            "displayText": label,
        },
    }


def _list_text(value):
    if isinstance(value, (list, tuple)):
        return "、".join(str(item) for item in value if item) or "未提供"
    return str(value or "未提供")


__all__ = [
    "candidate_contact_information_card",
    "caregiver_information_card",
    "customer_profiles_card",
    "customer_confirmation_card",
]
