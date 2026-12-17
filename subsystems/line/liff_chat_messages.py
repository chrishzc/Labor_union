"""Canonical LIFF 1:1 chat message defaults, config resolution, and webhook matching."""

from __future__ import annotations

import re

from subsystems.line.message_copy import copy_template_id, message_definition

LIFF_CHAT_MESSAGE_SPECS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "liff-registration-submitted-citizen",
        "市民需求調查送出（LIFF 聊天室訊息）",
        "已完成市民需求調查填寫。",
        ("registration_id",),
    ),
    (
        "liff-registration-submitted-non-citizen",
        "非市民需求申請送出（LIFF 聊天室訊息）",
        "已完成非市民到宅月子服務申請。",
        ("registration_id",),
    ),
    (
        "liff-binding-completed-customer",
        "客戶身分綁定完成（LIFF 聊天室訊息）",
        "已完成客戶 LINE 身分綁定。",
        ("case_no",),
    ),
    (
        "liff-binding-completed-staff",
        "月嫂身分綁定完成（LIFF 聊天室訊息）",
        "已完成月嫂 LINE 身分綁定。",
        (),
    ),
    (
        "liff-staff-application-submitted",
        "新月嫂加入申請送出（LIFF 聊天室訊息）",
        "已送出新月嫂加入申請。",
        (),
    ),
    (
        "liff-binding-completed-admin",
        "工會帳號綁定完成（LIFF 聊天室訊息）",
        "已完成工會帳號 LINE 綁定。",
        (),
    ),
)

LIFF_CHAT_MESSAGE_DEFAULTS: dict[str, str] = {
    key: default for key, _, default, _ in LIFF_CHAT_MESSAGE_SPECS
}

LIFF_CHAT_MESSAGE_OPTIONAL_VARIABLES: dict[str, tuple[str, ...]] = {
    key: variables for key, _, _, variables in LIFF_CHAT_MESSAGE_SPECS if variables
}

_VARIABLE_PATTERN = re.compile(r"\{([A-Za-z][A-Za-z0-9_]*)\}")


def resolve_liff_chat_messages(definition: dict | None) -> dict[str, str]:
    """Resolve current configured text for each LIFF chat message, falling back to defaults."""
    resolved = dict(LIFF_CHAT_MESSAGE_DEFAULTS)
    if not isinstance(definition, dict):
        return resolved
    from subsystems.line.message_copy_catalog import effective_copy_definition

    effective = effective_copy_definition(definition)
    by_id = {
        template.get("id"): template
        for template in effective.get("templates", [])
        if isinstance(template, dict)
    }
    for key, default in LIFF_CHAT_MESSAGE_DEFAULTS.items():
        template = by_id.get(copy_template_id(key))
        content = template.get("content") if template else None
        if isinstance(content, str) and content.strip():
            resolved[key] = content
        else:
            resolved[key] = default
    return resolved


def matches_liff_chat_template(template: str, text: str) -> bool:
    """Match incoming webhook text against a fixed or variable-expanded LIFF chat template."""
    candidate = text.strip()
    source = template.strip()
    if not candidate or not source:
        return False
    if candidate == source:
        return True
    parts = _VARIABLE_PATTERN.split(source)
    if len(parts) == 1:
        return False
    regex = "".join(
        r"[^\r\n]+" if index % 2 == 1 else re.escape(part)
        for index, part in enumerate(parts)
    )
    if re.fullmatch(regex, candidate):
        return True
    # Also match when an optional variable (such as empty case_no) expands to "".
    empty_expanded = _VARIABLE_PATTERN.sub("", source).strip()
    return bool(empty_expanded) and candidate == empty_expanded


def is_liff_chat_message_text(unit_of_work, text: str | None) -> bool:
    """Return True if inbound text matches any default or currently configured LIFF chat message."""
    if not isinstance(text, str) or not text.strip():
        return False
    templates = list(LIFF_CHAT_MESSAGE_DEFAULTS.values())
    configured = resolve_liff_chat_messages(message_definition(unit_of_work))
    templates.extend(configured.values())
    return any(matches_liff_chat_template(template, text) for template in dict.fromkeys(templates))
