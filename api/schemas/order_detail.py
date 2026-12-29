"""HTTP projection for a selected Order detail."""

from datetime import date
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from api.schemas.order_terms import ServicePricingQuotaView


class OrderDetailView(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    case_no: str
    client_id: int = Field(gt=0)
    staff_id: int | None = Field(default=None, gt=0)
    client_name: str
    staff_name: str | None
    staff_display_label: str | None = None
    order_status: str
    identity_status: str | None
    cancel_reason: str | None
    line_group_id: str | None
    contract_identity: str | None
    actual_start_date: date | None
    actual_end_date: date | None
    deposit_date: date | None
    start_date: date | None
    end_date: date | None
    service_days: int = Field(ge=0)
    service_hours_per_day: float = Field(ge=0, le=24, multiple_of=0.5)
    deposit_service_days: int | None = Field(default=None, ge=0)
    floor_fee: int = Field(ge=0)
    custom_rest_dates: str | None
    service_day_quotas: Annotated[list[ServicePricingQuotaView], Field(min_length=1)] | SkipJsonSchema[None] = Field(
        default=None, exclude_if=lambda value: value is None,
        description="Bound ordered service volume, truncated only by a current confirmed shortening receipt. "
                    "If quota days differ from service_days, the original volume is retained and current quotas require review.",
    )


__all__ = ["OrderDetailView"]
