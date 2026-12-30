"""
File: order_group_application.py
Description: 協調 LINE 訂單群組綁定、邀請、事件與唯讀 numbered query。
"""

from __future__ import annotations

from subsystems.line.delivery_contracts import REPLY_ONLY_WEBHOOK_SOURCE

import json
import re
from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable

from domains.line.canonical_payload import canonical_line_payload_json
from domains.line.delivery import (
    LineDeliveryRequest,
    LineDeliveryStatus,
    LineDeliveryTaskSnapshot,
    LineMessageKind,
    LineRecipient,
    LineRecipientType,
)
from domains.line.identities import LineDeliveryTaskId, LineGroupId, LineSourceType, LineUserId
from domains.line.order_group import (
    LineGroupInvitationRelay, LineOrderGroupBindingConflict, LineOrderGroupBindingNotFound,
    validate_invitation_url,
)
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
    IdempotencyReceipt,
)
from subsystems.line.capabilities import (
    LineCapability,
    LineCapabilityDeniedError,
    line_capabilities_for_role,
    require_line_capability,
)
from subsystems.line.order_group_contracts import (
    GROUP_BINDING_REPLY_TTL,
    GroupBindingReplyStage,
    OpeningGreetingSkipPage,
    PaidOrderGroupTodoPage,
    BindLineOrderGroupCommand,
    GetLineOrderGroupQuery,
    LineOrderGroupAudienceNotReady,
    LineOrderGroupCaseStatus,
    LineOrderGroupWorkspacePage,
    LineOrderGroupWorkspaceRecord,
    LineOrderGroupWorkspaceEventPage,
    UnbindLineOrderGroupCommand,
    SyncLineOrderGroupMembersCommand,
    DeleteLineOrderGroupHistoryCommand,
    group_binding_reply_key,
)
from subsystems.line.ports import LineAuditIntent, LineUnitOfWorkPort
from subsystems.line.delivery_admin_contracts import LineDeliveryAdminRecord
from subsystems.line.delivery_contracts import CancelLineDeliveryTaskCommand
from subsystems.line.message_configuration import LineMessageConfigurationError
from subsystems.line.message_copy import message_definition
from subsystems.line.message_copy_catalog import configured_payload, render_copy_payload
from subsystems.line.navigation_catalog import route_aliases

_BIND_FORMAT_COPY = "格式：{command} 案件編號 邀請網址\n例如：{command} 115000157 https://line.me/R/ti/g/xxxxx\n各項之間可用空白或換行，網址請完整貼上。"
_BIND_FORMAT = _BIND_FORMAT_COPY.format(command="綁定訂單")
_INVITATION_URL_REQUIRED = "請先設定本群組邀請網址。\n" + _BIND_FORMAT
_START_BINDING_COMMANDS = ("綁定訂單", "綁定群組")
_CASE_NO = re.compile(r"[A-Za-z0-9_-]{1,50}")
_CASE_PROMPT = "請輸入案件編號。"
_URL_PROMPT = "請輸入邀請連結。\n從右上角設定選擇「邀請」，再複製「邀請網址」。"

_BINDING_FORMAT_ERRORS = {
    "empty": "請填寫案件編號與邀請網址。",
    "case": "請填寫案件編號。",
    "url": "請貼上本群組邀請網址。",
    "spacing": "請在指令、案件編號與網址之間加空白或換行。",
    "case-url-spacing": "請在案件編號與網址之間加空白或換行。",
    "split": "請只填寫案件編號與一個完整邀請網址；網址中間不要換行或加空白。",
    "invalid-case": "案件編號格式不正確。",
    "invalid-url": "邀請網址格式不正確，請從本群組複製完整的 LINE 群組邀請連結。",
}
GROUP_OPERATOR_REPLY_COPY = {
    "group-bound": "已設定案件 {case_no} 的服務群組。",
    "group-guided-bound": "已設定案件 {case_no} 的服務群組。\n已將客戶及月嫂的群組邀請連結排入發送。",
    "group-invitations-queued": "訂單 {case_no} 的邀請已排入發送，共 {recipient_count} 位。",
    "group-format-invite": "邀請指令只需輸入「{invite_command}」。\n首次設定或更新網址請使用：\n{binding_format}",
    "group-format-guided-case": _CASE_PROMPT,
    "group-format-guided-url": "邀請連結格式不正確。\n" + _URL_PROMPT,
    **{f"group-format-{key}": reason + "\n" + _BIND_FORMAT_COPY for key, reason in _BINDING_FORMAT_ERRORS.items()},
}
_INVITE_COMMAND_FORMAT = GROUP_OPERATOR_REPLY_COPY["group-format-invite"].format(
    invite_command="發送邀請", binding_format=_BIND_FORMAT,
)
_DEFAULT_OPERATOR_REPLY_FORMAT = {
    "command": "綁定訂單", "invite_command": "發送邀請", "binding_format": _BIND_FORMAT,
}
_LINE_TEXT_UTF16_BYTE_LIMIT = 10_000


def _group_command_aliases() -> tuple[tuple[str, ...], tuple[str, ...]]:
    bind_aliases = tuple(route_aliases("order_group_bind") or ("綁定訂單",))
    invite_aliases = tuple(route_aliases("order_group_invite") or ("發送邀請",))
    return bind_aliases, invite_aliases


def _matched_prefix(text: str, prefixes: tuple[str, ...]) -> str | None:
    return next(
        (prefix for prefix in sorted(prefixes, key=len, reverse=True) if text.startswith(prefix)),
        None,
    )
_SAFE_RUNTIME_ERRORS = {
    "order_line_audience_not_ready", "cancelled_order_cannot_bind_line_group",
    "settled_deposit_required_for_line_group",
    "alert_group_registration_unavailable",
}
_SAFE_COMMAND_ERRORS = _SAFE_RUNTIME_ERRORS | {
    "linked_admin_required", "order_not_found", "group_not_bound",
}
_ALERT_TARGET_COMMAND = "設定異常通知群組"


class LineOrderGroupCommandRejected(ValueError):
    """A safe business rejection that can be returned to the source group."""


class LineOrderGroupFormatRejected(LineOrderGroupCommandRejected):
    def __init__(self, copy_key: str, **variables: str) -> None:
        super().__init__(GROUP_OPERATOR_REPLY_COPY[copy_key].format(**variables))
        self.copy_key = copy_key
        self.variables = variables


class LineOrderGroupApplication:
    def __init__(
        self,
        now: Callable[[], datetime],
        alert_group_registrar: Callable[[object, object, object], bool] | None = None,
        member_presence_checker: Callable[[str, tuple[str, ...]], dict[str, str]] | None = None,
    ) -> None:
        self._now = now
        self._alert_group_registrar = alert_group_registrar
        self._member_presence_checker = member_presence_checker

    def handle_reply(self, inbox, unit_of_work) -> bool:
        return self.handle_message(inbox, unit_of_work)

    def handle_message(self, inbox, unit_of_work) -> bool:
        event = inbox.event
        if event.source.source_type is not LineSourceType.GROUP:
            return False
        self.recognize_group_message(inbox, unit_of_work)
        text = _message_text(event)
        if text is None:
            return False
        bind_aliases, invite_aliases = _group_command_aliases()
        matched_bind = _matched_prefix(text, bind_aliases)
        matched_invite = _matched_prefix(text, invite_aliases)
        is_bind_command = matched_bind is not None
        is_invite_command = not is_bind_command and matched_invite is not None
        if text == _ALERT_TARGET_COMMAND:
            return True  # Retired command: no registration, reply or delivery intent.
        try:
            if text in _START_BINDING_COMMANDS:
                _linked_actor(inbox, unit_of_work, LineCapability.ORDER_GROUP_BIND)
                previous = unit_of_work.webhook_inbox.latest_group_binding_reply(event)
                if previous is None or previous.event.occurred_at < event.occurred_at:
                    self._reply_to_group(inbox, unit_of_work, _CASE_PROMPT, GroupBindingReplyStage.CASE)
            elif is_bind_command:
                case_no, invitation_url = _parse_binding(text, bind_aliases)
                self._bind(inbox, unit_of_work, case_no, invitation_url)
            elif is_invite_command:
                if text not in invite_aliases:
                    primary_invite = invite_aliases[0]
                    primary_bind = "綁定訂單" if "綁定訂單" in bind_aliases else bind_aliases[0]
                    binding_format = (
                        _BIND_FORMAT
                        if primary_invite == "發送邀請" and primary_bind == "綁定訂單"
                        else f"格式：{primary_bind} 案件編號 邀請網址"
                    )
                    raise LineOrderGroupFormatRejected(
                        "group-format-invite", invite_command=primary_invite, binding_format=binding_format,
                    )
                self._relay(inbox, unit_of_work)
            else:
                return self._continue_binding(inbox, unit_of_work, text)
        except (LookupError, PermissionError, RuntimeError, ValueError) as error:
            if not isinstance(error, (LineOrderGroupCommandRejected, LineCapabilityDeniedError)) and (
                str(error) not in _SAFE_COMMAND_ERRORS
            ):
                raise
            message = _safe_error_message(error)
            if isinstance(error, LineOrderGroupFormatRejected):
                message = _configured_operator_reply(unit_of_work, error.copy_key, error.variables)
            self._reply_to_group(inbox, unit_of_work, message, "error")
        return True

    @staticmethod
    def recognize_group_message(inbox, unit_of_work) -> None:
        event = inbox.event
        if event.source.source_type is not LineSourceType.GROUP or event.source.user_id is None:
            return
        user = event.source.user_id
        key = _membership_key("group-member-msg", event.event_id.value, user)
        # Presence is supplementary; do not consume the event. The same
        # message remains available for the original command/helper handlers.
        unit_of_work.order_groups.record_membership_event(
            group_id=event.source.source_id,
            line_user_id=user,
            event_type="member_joined",
            idempotency_key=key,
            occurred_at=event.occurred_at,
            only_if_changed=True,
            known_only=True,
        )

    def _continue_binding(self, inbox, unit_of_work, text: str) -> bool:
        event = inbox.event
        if event.source.user_id is None or not (
            _CASE_NO.fullmatch(text) or "://" in text or text.lower().startswith(("line.me/", "www.line.me/"))
        ):
            return False
        previous = unit_of_work.webhook_inbox.latest_group_binding_reply(event)
        if (
            previous is None
            or previous.stage is GroupBindingReplyStage.COMPLETE
            or event.occurred_at <= previous.event.occurred_at
            or self._now() - previous.event.occurred_at > GROUP_BINDING_REPLY_TTL
        ):
            return False
        _linked_actor(inbox, unit_of_work, LineCapability.ORDER_GROUP_BIND)
        if previous.stage is GroupBindingReplyStage.CASE:
            if not _CASE_NO.fullmatch(text):
                raise LineOrderGroupFormatRejected("group-format-guided-case")
            if unit_of_work.order_audiences.get(text) is None:
                raise LineOrderGroupCommandRejected("找不到指定案件。" + _CASE_PROMPT)
            self._reply_to_group(inbox, unit_of_work, _URL_PROMPT, GroupBindingReplyStage.URL)
            return True

        case_no = previous.case_no or _message_text(previous.event)
        if case_no is None:
            raise RuntimeError("group_binding_case_reply_missing_input")
        try:
            validate_invitation_url(text)
        except ValueError as error:
            raise LineOrderGroupFormatRejected("group-format-guided-url") from error
        self._bind(inbox, unit_of_work, case_no, text, guided=True)
        return True

    def handle_membership(self, inbox, unit_of_work) -> bool:
        event_type = inbox.event.event_type
        if event_type not in {"memberJoined", "memberLeft"}:
            return False
        if inbox.event.source.source_type is not LineSourceType.GROUP:
            return False
        payload = json.loads(inbox.event.payload_json)
        collection_name = "joined" if event_type == "memberJoined" else "left"
        members = payload.get(collection_name, {}).get("members", [])
        normalized_event = "member_joined" if event_type == "memberJoined" else "member_left"
        for item in members if isinstance(members, list) else []:
            user_id = str(item.get("userId") or "").strip() if isinstance(item, dict) else ""
            if not user_id:
                continue
            unit_of_work.order_groups.record_membership_event(
                group_id=inbox.event.source.source_id,
                line_user_id=LineUserId(user_id),
                event_type=normalized_event,
                idempotency_key=IdempotencyKey(
                    f"group-member:{inbox.event.event_id.value}:{user_id}"
                ),
                occurred_at=inbox.event.occurred_at,
            )
        return True

    def _bind(self, inbox, unit_of_work, case_no: str, invitation_url: str, *, guided: bool = False) -> None:
        actor = _linked_actor(inbox, unit_of_work, LineCapability.ORDER_GROUP_BIND)
        audience = unit_of_work.order_audiences.get(case_no)
        if audience is None:
            raise LookupError("order_not_found")
        current = unit_of_work.order_groups.get(case_no)
        expected_version = current.version if current else ExpectedVersion(0)
        before_group_id = current.group_id.value if current and current.group_id else None
        group_id = LineGroupId(inbox.event.source.source_id)
        occupied = unit_of_work.order_groups.get_by_group(group_id.value)
        if occupied is not None and occupied.case_no != case_no:
            raise LineOrderGroupCommandRejected("此群組已綁定其他訂單。")
        if before_group_id != group_id.value:
            unit_of_work.order_groups.bind(
                BindLineOrderGroupCommand(
                    case_no,
                    group_id,
                    expected_version,
                    actor,
                    IdempotencyKey(f"group-bind:{inbox.event.event_id.value}"),
                    CorrelationId(f"line-event:{inbox.event.event_id.value}"),
                )
            )
        binding = unit_of_work.order_groups.get(case_no)
        unit_of_work.order_groups.save_invitation_url(binding, invitation_url)
        unit_of_work.order_groups.sync_participants(audience)
        if self._member_presence_checker is not None:
            # Adapter bounds the total observation window. Membership evidence
            # must be recorded for this binding, not for a later replacement.
            checked_at = self._now()
            participants = tuple(sorted(
                {audience.customer_line_user_id.value, *(user.value for user in audience.staff_line_user_ids)},
            ))
            presences = _check_member_presences(self._member_presence_checker, group_id.value, participants)
            for user_id in participants:
                if presences.get(user_id) == "present":
                    user = LineUserId(user_id)
                    unit_of_work.order_groups.record_membership_event(
                        group_id=group_id.value, line_user_id=user, event_type="member_joined",
                        idempotency_key=_membership_key(
                            "group-member-sync",
                            f"{case_no}:{binding.version.value}:{inbox.event.event_id.value}", user,
                        ),
                        occurred_at=checked_at, expected_version=binding.version,
                        only_if_changed=True, known_only=True,
                    )
        unit_of_work.audit.append(
            LineAuditIntent("order_group.bind", actor.actor_id, "order", case_no)
        )
        if guided:
            self._queue_invitations(inbox, unit_of_work, actor, binding, invitation_url, audience)
        message = _configured_operator_reply(
            unit_of_work, "group-guided-bound" if guided else "group-bound", {"case_no": case_no},
        )
        self._reply_to_group(
            inbox,
            unit_of_work,
            message,
            GroupBindingReplyStage.COMPLETE if guided else "bound",
        )

    def _relay(self, inbox, unit_of_work) -> None:
        actor = _linked_actor(inbox, unit_of_work, LineCapability.ORDER_GROUP_BIND)
        binding = unit_of_work.order_groups.get_by_group(inbox.event.source.source_id)
        if binding is None or binding.group_id is None:
            raise LookupError("group_not_bound")
        audience = unit_of_work.order_audiences.get(binding.case_no)
        if audience is None:
            raise LookupError("order_not_found")
        settings = unit_of_work.order_groups.get_invitation(binding.case_no, lock=True)
        if settings is None or settings.binding.group_id != binding.group_id:
            raise LineOrderGroupBindingConflict("line_order_group_binding_conflict")
        if settings.invitation_url is None:
            raise LineOrderGroupCommandRejected(_INVITATION_URL_REQUIRED)
        binding = settings.binding
        unit_of_work.order_groups.sync_participants(audience)
        recipient_count = self._queue_invitations(
            inbox, unit_of_work, actor, binding, settings.invitation_url, audience,
        )
        self._reply_to_group(
            inbox,
            unit_of_work,
            _configured_operator_reply(
                unit_of_work, "group-invitations-queued",
                {"case_no": binding.case_no, "recipient_count": recipient_count},
            ),
            "invite-queued",
        )

    def _queue_invitations(self, inbox, unit_of_work, actor, binding, invitation_url, audience) -> int:
        recipients = tuple(
            sorted(
                {audience.customer_line_user_id, *audience.staff_line_user_ids},
                key=lambda item: item.value,
            )
        )
        event_identity = inbox.event.event_id.value
        correlation_id = CorrelationId(f"line-event:{event_identity}")
        relay = LineGroupInvitationRelay(
            binding.case_no,
            binding.group_id,
            invitation_url,
            recipients,
            actor,
            correlation_id,
        )
        relay_key = IdempotencyKey(f"group-invite:{event_identity}")
        unit_of_work.order_groups.record_invitation_relay(relay, relay_key)
        for recipient in relay.recipients:
            unit_of_work.delivery_tasks.enqueue(
                _invitation_delivery(
                    relay,
                    recipient,
                    event_identity,
                    inbox.event.occurred_at,
                    "媽媽" if recipient == audience.customer_line_user_id else "月嫂",
                    binding.version.value,
                    unit_of_work,
                )
            )
        unit_of_work.audit.append(
            LineAuditIntent(
                "order_group.invitation_relay",
                actor.actor_id,
                "order_group_invitation",
                relay.invitation_fingerprint.value,
            )
        )
        return len(recipients)

    def _reply_to_group(self, inbox, unit_of_work, text: str, suffix: str | GroupBindingReplyStage) -> None:
        event_identity = inbox.event.event_id.value
        key = f"group-reply:{event_identity}:{suffix}"
        if isinstance(suffix, GroupBindingReplyStage):
            key = group_binding_reply_key(inbox.event, suffix)
        unit_of_work.delivery_tasks.enqueue(
            LineDeliveryRequest(
                LineRecipient(
                    LineRecipientType.GROUP,
                    LineGroupId(inbox.event.source.source_id),
                ),
                LineMessageKind.TEXT,
                canonical_line_payload_json({"type": "text", "text": text}),
                inbox.event.occurred_at,
                IdempotencyKey(key),
                CorrelationId(f"line-event:{event_identity}"),
                REPLY_ONLY_WEBHOOK_SOURCE,
                event_identity,
            )
        )


def _check_member_presences(checker, group_id, users):
    if checker is None:
        return {}
    try:
        return checker(group_id, users)
    except (TimeoutError, OSError):
        # Transport failures are not membership evidence. Binding and the
        # existing command/reply path must still complete.
        return {}


def _membership_key(prefix, scope, user: LineUserId) -> IdempotencyKey:
    digest = fingerprint_payload({"scope": scope, "user": user.value}).value
    return IdempotencyKey(f"{prefix}:{digest}")


class LineOrderGroupAdminApplication:
    def __init__(
        self, unit_of_work_factory, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        member_presence_checker: Callable[[str, tuple[str, ...]], dict[str, str]] | None = None,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._clock = clock
        self._member_presence_checker = member_presence_checker

    def sync_members(self, command: SyncLineOrderGroupMembersCommand) -> tuple[LineOrderGroupWorkspaceRecord, int]:
        require_line_capability(command.actor, LineCapability.ORDER_GROUP_BIND)
        with self._unit_of_work_factory() as unit:
            binding = unit.order_groups.get(command.case_no)
            if binding is None or binding.group_id is None:
                raise LineOrderGroupBindingNotFound(command.case_no)
            if binding.version != command.expected_version:
                raise LineOrderGroupBindingConflict("LINE order-group binding is stale")
            targets = unit.order_groups.membership_targets(command.case_no)
        # No database locks held while contacting LINE.
        checked_at = self._clock()
        users = tuple(sorted({target.line_user_id.value for target in targets}))
        presences = _check_member_presences(self._member_presence_checker, binding.group_id.value, users)
        unknown = sum(presences.get(user) not in {"present", "absent"} for user in users)
        with self._unit_of_work_factory() as unit:
            current = unit.order_groups.get_invitation(command.case_no, lock=True)
            if current is None or current.binding.group_id is None:
                raise LineOrderGroupBindingConflict("LINE order-group binding is stale")
            if current.binding.group_id != binding.group_id or current.binding.version != command.expected_version:
                raise LineOrderGroupBindingConflict("LINE order-group binding is stale")
            if unit.order_groups.membership_targets(command.case_no) != targets:
                raise LineOrderGroupBindingConflict("LINE order-group participants changed")
            if unknown < len(users):
                unit.order_groups.sync_membership_targets(command.case_no, targets)
                for user_id in users:
                    presence = presences.get(user_id)
                    if presence not in {"present", "absent"}:
                        continue
                    user = LineUserId(user_id)
                    unit.order_groups.record_membership_event(
                        group_id=binding.group_id.value, line_user_id=user,
                        event_type="member_joined" if presence == "present" else "member_left",
                        idempotency_key=_membership_key(
                            "group-member-manual-sync", command.correlation_id.value, user,
                        ),
                        occurred_at=checked_at, expected_version=binding.version,
                        only_if_changed=True, known_only=True, require_joined=presence == "absent",
                    )
                unit.order_groups.refresh_membership_status(command.case_no)
                unit.audit.append(LineAuditIntent("order_group.members_sync", command.actor.actor_id, "order", command.case_no))
            result = unit.order_groups.workspace_get(command.case_no)
            if result is None:
                raise LineOrderGroupBindingNotFound(command.case_no)
            unit.commit()
        return result, unknown

    def resend_invitation(
        self, case_no: str, original_id: LineDeliveryTaskId, actor: ActorContext,
    ) -> tuple[LineDeliveryTaskId, LineDeliveryStatus]:
        require_line_capability(actor, LineCapability.ORDER_GROUP_BIND)
        retry_key = IdempotencyKey(f"group-invite-resend:{original_id.value}")
        fingerprint = fingerprint_payload({"case_no": case_no, "original_task_id": original_id.value})
        with self._unit_of_work_factory() as unit:
            original = unit.delivery_tasks.get(original_id, lock=True)
            if (original is None
                or original.request.source_aggregate_type != "line_order_group_invitation"
                or original.request.source_aggregate_identity.partition(":")[0] != case_no):
                raise LineOrderGroupBindingNotFound(case_no)

            receipt = unit.receipts.get(retry_key)
            if receipt is not None:
                prefix, _, task_id = receipt.result_reference.partition(":")
                if receipt.payload_fingerprint != fingerprint or prefix != "group-invite-resend" or not task_id.isdecimal():
                    raise LineOrderGroupBindingConflict("group_invitation_resend_receipt_conflict")
                successor = unit.delivery_tasks.get(LineDeliveryTaskId(int(task_id)))
                if successor is None:
                    raise LineOrderGroupBindingConflict("group_invitation_resend_receipt_unavailable")
                return successor.task_id, successor.status

            record = unit.delivery_tasks.get_admin(original_id)
            request = original.request
            recipient = request.recipient.identity
            context = _current_group_invitation_context(unit, original, lock=True)
            if (record is None or not group_invitation_confirmed_failure(unit, original, record)
                or request.recipient.recipient_type is not LineRecipientType.USER
                or not isinstance(recipient, LineUserId)
                or context is None
                or unit.delivery_tasks.latest_group_invitation(request.source_aggregate_identity, recipient) != original_id):
                raise LineOrderGroupBindingConflict("group_invitation_resend_not_current")

            relay, label, version = context
            correlation_id = CorrelationId(retry_key.value)
            successor = unit.delivery_tasks.enqueue(replace(
                _invitation_delivery(relay, recipient, str(original_id.value), self._clock(), label, version, unit),
                idempotency_key=retry_key, correlation_id=correlation_id,
            ))
            unit.delivery_tasks.cancel(CancelLineDeliveryTaskCommand(
                original_id, actor, IdempotencyKey(f"group-invite-replaced:{original_id.value}"), correlation_id,
            ))
            unit.receipts.append(
                IdempotencyReceipt(retry_key, fingerprint, f"group-invite-resend:{successor.task_id.value}"),
                result_snapshot={"original_task_id": original_id.value, "task_id": successor.task_id.value},
            )
            unit.audit.append(LineAuditIntent(
                "order_group.invitation_resend", actor.actor_id, "order_group_invitation", str(successor.task_id.value),
            ))
            unit.commit()
            return successor.task_id, successor.status

    def unbind(self, command: UnbindLineOrderGroupCommand) -> LineOrderGroupWorkspaceRecord:
        require_line_capability(command.actor, LineCapability.ORDER_GROUP_BIND)
        with self._unit_of_work_factory() as unit_of_work:
            unit_of_work.order_groups.unbind(command)
            result = unit_of_work.order_groups.workspace_get(command.case_no)
            if result is None:
                raise LineOrderGroupBindingNotFound(command.case_no)
            unit_of_work.commit()
        return result

    def delete_history(self, command: DeleteLineOrderGroupHistoryCommand) -> int:
        require_line_capability(command.actor, LineCapability.ORDER_GROUP_BIND)
        with self._unit_of_work_factory() as unit_of_work:
            deleted_events = unit_of_work.order_groups.delete_history(command)
            unit_of_work.commit()
        return deleted_events


class LineOrderGroupQueryApplication:
    def __init__(self, unit_of_work_factory) -> None:
        self._unit_of_work_factory = unit_of_work_factory

    def paid_uncreated_todos(self, actor: ActorContext, *, page: int, page_size: int) -> PaidOrderGroupTodoPage:
        require_line_capability(actor, LineCapability.ORDER_GROUP_READ)
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.order_groups.paid_uncreated_todos(page=page, page_size=page_size)

    def opening_greeting_skips(self, actor: ActorContext, *, page: int, page_size: int) -> OpeningGreetingSkipPage:
        require_line_capability(actor, LineCapability.ORDER_GROUP_READ)
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.order_groups.opening_greeting_skips(page=page, page_size=page_size)

    def case_status(self, actor: ActorContext, case_no: str) -> LineOrderGroupCaseStatus | None:
        require_line_capability(actor, LineCapability.ORDER_GROUP_READ)
        GetLineOrderGroupQuery(case_no)
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.order_groups.case_status(case_no)

    def workspace_list(
        self, actor: ActorContext, *, search: str | None, status: str | None,
        page: int, page_size: int,
    ) -> LineOrderGroupWorkspacePage:
        require_line_capability(actor, LineCapability.ORDER_GROUP_READ)
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.order_groups.workspace_list(
                search=search, status=status, page=page, page_size=page_size,
            )

    def workspace_get(self, actor: ActorContext, case_no: str) -> LineOrderGroupWorkspaceRecord | None:
        require_line_capability(actor, LineCapability.ORDER_GROUP_READ)
        GetLineOrderGroupQuery(case_no)
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.order_groups.workspace_get(case_no)

    def workspace_events(
        self, actor: ActorContext, case_no: str, *, page: int, page_size: int,
    ) -> LineOrderGroupWorkspaceEventPage | None:
        require_line_capability(actor, LineCapability.ORDER_GROUP_READ)
        GetLineOrderGroupQuery(case_no)
        with self._unit_of_work_factory() as unit_of_work:
            if unit_of_work.order_groups.workspace_get(case_no) is None:
                return None
            return unit_of_work.order_groups.workspace_events(case_no, page=page, page_size=page_size)

    def list(self, actor: ActorContext, *, status: str | None, limit: int):
        require_line_capability(actor, LineCapability.ORDER_GROUP_READ)
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.order_groups.list(status=status, limit=limit)

    def list_numbered(
        self,
        actor: ActorContext,
        *,
        status: str | None,
        page: int,
        page_size: int,
    ):
        require_line_capability(actor, LineCapability.ORDER_GROUP_READ)
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.order_groups.list_numbered(
                status=status,
                page=page,
                page_size=page_size,
            )

    def get(self, actor: ActorContext, case_no: str):
        require_line_capability(actor, LineCapability.ORDER_GROUP_READ)
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.order_groups.get(case_no)

    def events(self, actor: ActorContext, case_no: str, *, limit: int):
        require_line_capability(actor, LineCapability.ORDER_GROUP_READ)
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.order_groups.events(case_no, limit=limit)

    def events_numbered(
        self,
        actor: ActorContext,
        case_no: str,
        *,
        page: int,
        page_size: int,
    ):
        require_line_capability(actor, LineCapability.ORDER_GROUP_READ)
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.order_groups.events_numbered(
                case_no,
                page=page,
                page_size=page_size,
            )


def _linked_actor(inbox, unit_of_work, capability: LineCapability) -> ActorContext:
    line_user_id = inbox.event.source.user_id
    if line_user_id is None:
        raise PermissionError("linked_admin_required")
    admin = unit_of_work.admins.get_linked_admin(line_user_id)
    if admin is None:
        raise PermissionError("linked_admin_required")
    actor = ActorContext(
        f"admin:{admin.admin_user_id}",
        line_capabilities_for_role(admin.role),
    )
    require_line_capability(actor, capability)
    return actor


def _message_text(event) -> str | None:
    payload = json.loads(event.payload_json)
    message = payload.get("message")
    if not isinstance(message, dict) or message.get("type") != "text":
        return None
    text = message.get("text")
    return text.strip() if isinstance(text, str) and text.strip() else None


def _invitation_delivery(relay, recipient, event_identity, scheduled_at, label, binding_version, unit=None):
    payload = group_invitation_payload(relay.case_no, label, relay.invitation_url)
    if unit is not None:
        payload = configured_payload(unit, "group-invitation-customer" if label == "媽媽" else "group-invitation-staff", payload, {"case_no": relay.case_no})
    return LineDeliveryRequest(
        LineRecipient(LineRecipientType.USER, recipient),
        LineMessageKind.FLEX,
        canonical_line_payload_json(payload),
        scheduled_at,
        IdempotencyKey(f"group-invite-delivery:{event_identity}:{recipient.value}"),
        relay.correlation_id,
        "line_order_group_invitation",
        f"{relay.case_no}:{binding_version}:{relay.invitation_fingerprint.value}",
    )


def _safe_error_message(error: Exception) -> str:
    if isinstance(error, LineOrderGroupCommandRejected):
        return str(error)
    if isinstance(error, LineOrderGroupAudienceNotReady):
        return {
            "customer": "本案媽媽的 LINE 綁定未通過核對。請到後台「身分綁定」確認。",
            "staff": "本案沒有通過 LINE 綁定核對的指派月嫂。請到後台確認本案的月嫂指派及「身分綁定」。",
            "both": "本案媽媽的 LINE 綁定未通過核對，也沒有通過核對的指派月嫂。請到後台確認月嫂指派及雙方的「身分綁定」。",
        }[error.affected_side]
    messages = {
        "linked_admin_required": "此操作只允許已綁定 LINE 的工會人員使用。",
        "order_not_found": "找不到指定訂單。",
        "group_not_bound": "本群組尚未設定。\n" + _BIND_FORMAT,
        "cancelled_order_cannot_bind_line_group": "已取消的訂單不能綁定服務群組。",
        "settled_deposit_required_for_line_group": "客戶訂金尚未確認入帳，不能建立或邀請第三方服務群組。",
        "line_group_already_bound_to_another_order": "此群組已綁定其他訂單。",
    }
    return messages.get(str(error), "操作無法完成，請至 LINE 管理中心查看。")


def _parse_binding(text: str, bind_prefixes: tuple[str, ...] = ("綁定訂單",)) -> tuple[str, str]:
    matched = _matched_prefix(text, bind_prefixes)
    remainder = text[len(matched):] if matched is not None else text
    args = remainder.split() if (matched is not None and (remainder == "" or remainder[0].isspace())) else []
    failure = None
    if matched is None or (remainder != "" and not remainder[0].isspace()):
        failure = "spacing"
    elif len(args) == 0:
        failure = "empty"
    elif len(args) == 1:
        if args[0].startswith("http"):
            failure = "case"
        elif "https://" in args[0]:
            failure = "case-url-spacing"
        else:
            failure = "url"
    elif len(args) > 2:
        failure = "split"
    elif not _CASE_NO.fullmatch(args[0]):
        failure = "invalid-case"
    else:
        try:
            validate_invitation_url(args[1])
        except ValueError:
            failure = "invalid-url"
    if failure is not None:
        raise LineOrderGroupFormatRejected(f"group-format-{failure}", command=matched or "綁定訂單")
    return args[0], args[1]


def group_invitation_confirmed_failure(
    unit: LineUnitOfWorkPort, task: LineDeliveryTaskSnapshot, record: LineDeliveryAdminRecord,
) -> bool:
    if task.status is not LineDeliveryStatus.FAILED or record.error_code == "line_reply_outcome_uncertain":
        return False
    attempts = unit.delivery_tasks.attempts(task.task_id)
    return bool(attempts) and len(attempts) == task.completed_attempts and all(
        attempt.provider_message_id is None and attempt.provider_outcome_type in {"rejected", "rate_limited"}
        for attempt in attempts
    )


def current_group_invitation_delivery(
    unit_of_work: LineUnitOfWorkPort, task: LineDeliveryTaskSnapshot, *, lock: bool = False,
) -> bool:
    """Check the original invitation scope against the current case and recipient."""
    return _current_group_invitation_context(unit_of_work, task, lock=lock) is not None


def _current_group_invitation_context(
    unit_of_work: LineUnitOfWorkPort, task: LineDeliveryTaskSnapshot, *, lock: bool,
) -> tuple[LineGroupInvitationRelay, str, int] | None:
    request = task.request
    if request.source_aggregate_type != "line_order_group_invitation":
        return None
    case_no, separator, _ = request.source_aggregate_identity.partition(":")
    if not separator:
        return None
    try:
        audience = unit_of_work.order_audiences.get(case_no)
    except RuntimeError as error:
        if str(error) not in _SAFE_RUNTIME_ERRORS:
            raise
        audience = None
    settings = unit_of_work.order_groups.get_invitation(case_no, lock=lock)
    if audience is None or settings is None or not settings.binding.group_id or not settings.invitation_url:
        return None
    recipients = tuple(sorted({audience.customer_line_user_id, *audience.staff_line_user_ids}, key=lambda item: item.value))
    relay = LineGroupInvitationRelay(case_no, settings.binding.group_id, settings.invitation_url, recipients,
                                    ActorContext("line-group-worker"), request.correlation_id)
    version = settings.binding.version.value
    identity = f"{case_no}:{version}:{relay.invitation_fingerprint.value}"
    if (identity != request.source_aggregate_identity
            or request.recipient.recipient_type is not LineRecipientType.USER
            or request.recipient.identity not in recipients):
        return None
    label = "媽媽" if request.recipient.identity == audience.customer_line_user_id else "月嫂"
    return relay, label, version


def group_invitation_delivery_is_current(unit_of_work: LineUnitOfWorkPort, task: LineDeliveryTaskSnapshot) -> bool:
    """Suppress queued invitations after URL, group, payment or audience changes."""
    request = task.request
    if request.source_aggregate_type != "line_order_group_invitation":
        return True
    valid = current_group_invitation_delivery(unit_of_work, task, lock=True)
    if not valid:
        unit_of_work.delivery_tasks.cancel(CancelLineDeliveryTaskCommand(
            task.task_id, ActorContext("line-group-worker"),
            IdempotencyKey(f"group-invitation-stale:{task.task_id.value}"), request.correlation_id,
        ))
        unit_of_work.commit()
    return valid


__all__ = [
    "LineOrderGroupAdminApplication",
    "LineOrderGroupApplication",
    "LineOrderGroupCommandRejected",
    "LineOrderGroupQueryApplication",
]


def group_invitation_payload(case_no, label, invitation_url):
    payload = {
        "type": "flex",
        "altText": f"訂單 {case_no} 服務群組邀請",
        "contents": {
            "type": "bubble",
            "body": {
                "type": "box",
                "layout": "vertical",
                "spacing": "md",
                "contents": [
                    {"type": "text", "text": "服務群組邀請", "weight": "bold", "size": "xl"},
                    {"type": "text", "text": f"案件編號：{case_no}", "size": "sm"},
                    {"type": "text", "text": f"{label}您好，請點下方按鈕加入本案服務群組。", "wrap": True},
                ],
            },
            "footer": {
                "type": "box",
                "layout": "vertical",
                "contents": [
                    {
                        "type": "button",
                        "style": "primary",
                        "color": "#06C755",
                        "action": {
                            "type": "uri",
                            "label": "加入服務群組",
                            "uri": invitation_url,
                        },
                    }
                ],
            },
        },
    }
    return payload


def _configured_operator_reply(unit_of_work, key, variables):
    return render_group_operator_reply_copy(message_definition(unit_of_work), key, variables)


def render_group_operator_reply_copy(definition, key, variables, *, content=None):
    default = GROUP_OPERATOR_REPLY_COPY[key].format(**variables)
    rendered = render_copy_payload(
        definition, key, {"type": "text", "text": default}, variables, content,
    )["text"]
    if len(rendered.encode("utf-16-le")) <= _LINE_TEXT_UTF16_BYTE_LIMIT:
        return rendered
    if content is not None:
        raise LineMessageConfigurationError("群組 Reply 文案帶入變數後不可超過 LINE 字數上限。")
    if len(default.encode("utf-16-le")) <= _LINE_TEXT_UTF16_BYTE_LIMIT:
        return default
    # A configured command alias can also make the built-in hint too long.
    return GROUP_OPERATOR_REPLY_COPY[key].format(**{**variables, **_DEFAULT_OPERATOR_REPLY_FORMAT})
