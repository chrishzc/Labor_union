"""
File: notification_tasks.py
Description: 定義桌面與 LIFF 待辦工作台之唯讀投影與入帳待辦結構描述。
"""
from enum import StrEnum
from datetime import date, datetime
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, BeforeValidator, PrivateAttr
from api.schemas.import_field_issues import ImportFieldIssueView
from api.schemas.line_tasks import NotificationHandlingView


class PaymentSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_no: str = Field(min_length=1, max_length=50)
    payment_stage: Literal["deposit", "first", "second"]
    obligation_identity: str = Field(min_length=1, max_length=191)
    projection_version: int = Field(ge=0)
    obligation_event_id: int = Field(gt=0)
    due_date: date
    remaining_amount_ntd: int = Field(gt=0)


class LastReminderView(BaseModel):
    requested_at: datetime
    status: str
    task_id: int | None = Field(default=None, gt=0)


class ReminderItemView(BaseModel):
    payment: PaymentSnapshot
    overdue_days: int
    recipient_label: str
    can_send: bool
    unavailable_reason: str | None
    last_reminder: LastReminderView | None


class ReminderPageView(BaseModel):
    items: list[ReminderItemView]
    total: int
    page: int
    page_size: int


class ReminderReceiptView(BaseModel):
    task_id: int
    status: str


class LogReminderContext(BaseModel):
    case_no: str
    staff_id: int
    missing_from: date
    missing_through: date


NotificationCursor = Annotated[
    Annotated[int, Field(ge=0)] | Annotated[str, Field(min_length=1, max_length=2048)],
    BeforeValidator(lambda value: int(value) if isinstance(value, str) and value.isdecimal() else value),
]


class NotificationFailureContext(BaseModel):
    model_config = ConfigDict(extra='forbid')
    issue_key: str = Field(pattern=r'^ci_[0-9a-f]{64}$')
    notification_reason: Literal['recipient_unavailable', 'template_or_schedule_invalid']
    related_task_ids: list[int] = Field(default_factory=list)


class NotificationFailureSourceView(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_event_id: int = Field(gt=0)
    event_code: str
    can_replay: bool
    unavailable_reason: str | None


class NotificationFailureDetailView(BaseModel):
    handling: NotificationHandlingView
    model_config = ConfigDict(extra='forbid')
    case_no: str
    notification_reason: Literal['recipient_unavailable', 'template_or_schedule_invalid']
    sources: list[NotificationFailureSourceView]
    related_task_ids: list[int]


class NotificationSource(StrEnum):
    REGISTRATION = 'registration'
    IDENTITY = 'identity'
    CUSTOMER_BINDING = 'customer_binding'
    STAFF_BINDING = 'staff_binding'
    STAFF_PROFILE = 'staff_profile'
    STAFF_APPLICATION = 'staff_application'
    IMPORT_FIELDS = 'import_fields'
    FOLLOWUP = 'followup'
    RECOMMENDATION = 'recommendation'
    SERVICE_START = 'service_start'
    LEAVE = 'leave'
    DEPOSIT = 'deposit'
    RECEIPT = 'payment_receipt'
    GROUP = 'group'
    OVERDUE = 'overdue'
    LOG = 'log'
    CUSTOMER_SERVICE = 'customer_service'
    DELIVERY = 'delivery'
    NOTIFICATION_FAILURE = 'notification_failure'
    RUNTIME = 'runtime'


NotificationCategory = Literal['applications', 'identity', 'coordination', 'payments', 'groups', 'delivery_issues']


class NotificationWorkSource(StrEnum):
    CANDIDATE = 'candidate_matching_willingness_card'
    CONFIRMATION = 'matching_notification_intent'
    GROUP_INVITATION = 'line_order_group_invitation'
    STAFF_INVITATION = 'service_start_invitation'
    GREETING = 'order_service_start_greeting'
    SCHEDULE = 'service_start_schedule'
    PAYMENT_INITIAL = 'client_payment_initial_reminder'
    PAYMENT_FOLLOWUP = 'client_payment_automatic_followup'
    PAYMENT_MANUAL = 'manual_payment_overdue_reminder'
    DEPOSIT = 'client_deposit_reminder'
    CANCELLATION = 'manual_client_cancellation_notice'
    STAFF_EXPIRY = 'staff_web_expiry_reminder'


class ReceiptNotificationContext(BaseModel):
    model_config = ConfigDict(extra='forbid')
    payment_stage: Literal['deposit','first','second']
    settlement_identity: str = Field(min_length=1,max_length=128)
    amount_ntd: int | None = Field(default=None,ge=1)
    source_version: int | None = Field(default=None,ge=1)
    source_reference: str | None = Field(default=None,min_length=1,max_length=128)


class NotificationItem(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str
    source: NotificationSource
    group: Literal['review', 'reminder', 'support']
    title: str
    case_no: str | None = None
    reference_id: int | None = None
    person: str = ''
    summary: str
    reason: str
    time: str = ''
    tag: str = '待處理'
    recipient: str | None = None
    message: str | None = None
    unavailable_reason: str | None = None
    expected_version: int | None = None
    delivery_status: str | None = None
    work_area: Literal['groups', 'scheduling', 'payments'] | None = None
    can_dismiss: bool = False
    dismissal_id: str | None = None
    _dismissal_member_ids: tuple[str, ...] = PrivateAttr(default=())
    payment: PaymentSnapshot | None = None
    log: LogReminderContext | None = None
    failure: NotificationFailureContext | None = None
    receipt: ReceiptNotificationContext | None = None
    import_field_issues: list[ImportFieldIssueView] = Field(default_factory=list)


class NotificationPage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    items: list[NotificationItem]
    total: int | None = None
    next_cursor: NotificationCursor | None = None

    @property
    def has_more(self) -> bool:
        return self.next_cursor is not None


class NotificationSourceView(BaseModel):
    source: NotificationSource
    label: str
    group: Literal['review', 'reminder', 'support']
    category_id: NotificationCategory
    category_label: str


class MobileNotificationQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    line_id_token: str = Field(min_length=1, max_length=4096)
    cursor: NotificationCursor = 0
