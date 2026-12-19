"""Current LINE identity binding message contract (separate from retired onboarding routes)."""

from domains.line.identity_flow import LineIdentityFlowPurpose
from subsystems.line.webhook_identity_handlers import _identity_link_message


def test_customer_binding_link_message_does_not_use_welcome_prose() -> None:
    msg = _identity_link_message(LineIdentityFlowPurpose.CUSTOMER_BINDING, "https://liff.test/abc", unit_of_work=None)
    assert "https://liff.test/abc" in msg
    assert "請開啟以下頁面完成客戶身分綁定或服務登記" in msg
    assert "歡迎加入" not in msg

