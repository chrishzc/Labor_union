"""Union-only overdue list and one-click durable manual reminder commands."""
from dataclasses import asdict
from datetime import date, datetime
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from api.dependencies.admin_auth import admin_actor_context, require_customer_service_handler
from api.dependencies.payment_overdue_reminders import get_payment_overdue_reminders
from api.error_contracts import typed_http_error
from api.schemas.base import BaseResponse
from subsystems.access.authentication_session import AdminPrincipal
from subsystems.client_finance.overdue_payment_query import OverdueClientPayment
from subsystems.line.payment_overdue_reminders import PaymentOverdueReminderApplication, PaymentOverdueReminderConflict

router = APIRouter(prefix='/api/v1/line/payment-overdue-reminders',tags=['LINE Payment Overdue Reminders'])
from api.routes.line_payment_reminder_settings import router as settings_router
router.include_router(settings_router)
from api.routes.line_payment_receipt_notifications import router as receipt_router
router.include_router(receipt_router)


class PaymentSnapshot(BaseModel):
    model_config = ConfigDict(extra='forbid')
    case_no: str = Field(min_length=1,max_length=50)
    payment_stage: Literal['deposit','first','second']
    obligation_identity: str = Field(min_length=1,max_length=191)
    projection_version: int = Field(ge=0)
    obligation_event_id: int = Field(gt=0)
    due_date: date
    remaining_amount_ntd: int = Field(gt=0)


class ReminderSend(PaymentSnapshot):
    idempotency_key: str = Field(min_length=1,max_length=100)


CaseNumber = Annotated[str, Field(min_length=1, max_length=50)]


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


class ReminderHistoryView(BaseModel):
    model_config = ConfigDict(extra='forbid')
    task_id: int
    requested_at: datetime
    sent_at: datetime | None
    status: str
    content: str | None
    actor: str | None = None


class CaseReminderPaymentSnapshot(PaymentSnapshot):
    remaining_amount_ntd: int = Field(ge=0)


class CaseReminderView(BaseModel):
    model_config = ConfigDict(extra='forbid')
    case_no: str
    payment_stage: Literal['deposit','first','second']
    payment: CaseReminderPaymentSnapshot | None
    recipient_label: str
    can_send: bool
    unavailable_reason: str | None
    message: str | None
    history: list[ReminderHistoryView]
    last_sent_at: datetime | None = None


class CaseReminderBatchRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    case_nos: list[CaseNumber] = Field(min_length=1, max_length=100)

    @field_validator('case_nos')
    @classmethod
    def require_unique_case_numbers(cls, value: list[CaseNumber]) -> list[CaseNumber]:
        if len(value) != len(set(value)):
            raise ValueError('case_nos must be unique')
        return value


class CaseReminderBatchSuccessView(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: Literal['success']
    case_no: str
    notices: list[CaseReminderView]


class CaseReminderBatchFailureView(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: Literal['error']
    case_no: str
    error_code: Literal['reminder_read_failed']


CaseReminderBatchResultView = Annotated[
    CaseReminderBatchSuccessView | CaseReminderBatchFailureView,
    Field(discriminator='status'),
]


class ReminderPageView(BaseModel):
    items: list[ReminderItemView]
    total: int
    page: int
    page_size: int


class ReminderReceiptView(BaseModel):
    task_id: int
    status: str


def _retired_manual_payment_notice() -> None:
    raise typed_http_error(
        410,
        'gone',
        'manual_payment_notification_retired',
        '手動帳務通知已退役，系統僅保留繳款提醒排程。',
        'payment-overdue-reminder',
    )


@router.get('', response_model=BaseResponse[ReminderPageView])
def list_reminders(page: int=Query(1,ge=1),page_size: int=Query(25,ge=1,le=100),
    principal: AdminPrincipal=Depends(require_customer_service_handler),application=Depends(get_payment_overdue_reminders)):
    _retired_manual_payment_notice()


@router.post('/send', response_model=BaseResponse[ReminderReceiptView])
def send_reminder(body: ReminderSend,principal: AdminPrincipal=Depends(require_customer_service_handler),
                  application=Depends(get_payment_overdue_reminders)):
    _retired_manual_payment_notice()


@router.get('/cases/{case_no}', response_model=BaseResponse[list[CaseReminderView]])
def case_reminders(case_no: str,principal: AdminPrincipal=Depends(require_customer_service_handler),application=Depends(get_payment_overdue_reminders)):
    _retired_manual_payment_notice()


@router.post('/cases/batch', response_model=BaseResponse[list[CaseReminderBatchResultView]])
def case_reminders_batch(body: CaseReminderBatchRequest,principal: AdminPrincipal=Depends(require_customer_service_handler),
                         application: PaymentOverdueReminderApplication=Depends(get_payment_overdue_reminders)) -> BaseResponse[list[CaseReminderBatchResultView]]:
    _retired_manual_payment_notice()


@router.post('/cases/send', response_model=BaseResponse[ReminderReceiptView])
def send_case_reminder(body: ReminderSend,principal: AdminPrincipal=Depends(require_customer_service_handler),application=Depends(get_payment_overdue_reminders)):
    _retired_manual_payment_notice()
