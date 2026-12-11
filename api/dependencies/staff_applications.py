"""Compose the new staff intake and review boundaries with separate credentials."""

from functools import lru_cache

from api.error_contracts import typed_http_error
from infrastructure.mysql.staff_onboarding_application_repository import (
    MySqlStaffOnboardingApplicationRepository,
)
from infrastructure.redis.registration_connection import (
    RegistrationRedisConfigurationError,
    registration_redis_client,
)
from infrastructure.redis.staff_application_staging_repository import (
    StaffApplicationStagingRepository,
)
from subsystems.staff.onboarding_application_workflow import (
    StaffOnboardingApplicationWorkflow,
)


@lru_cache(maxsize=2)
def _workflow(role: str) -> StaffOnboardingApplicationWorkflow:
    return StaffOnboardingApplicationWorkflow(
        StaffApplicationStagingRepository(registration_redis_client(role=role)),
        MySqlStaffOnboardingApplicationRepository(),
    )


def _configured_workflow(role: str) -> StaffOnboardingApplicationWorkflow:
    try:
        return _workflow(role)
    except RegistrationRedisConfigurationError:
        from uuid import uuid4

        raise typed_http_error(
            503, "unavailable", "staff_application_storage_not_configured",
            "新月嫂申請暫存尚未設定。", uuid4().hex, retryable=True,
        ) from None


def staff_application_intake() -> StaffOnboardingApplicationWorkflow:
    return _configured_workflow("intake")


def staff_application_review() -> StaffOnboardingApplicationWorkflow:
    return _configured_workflow("admin")
