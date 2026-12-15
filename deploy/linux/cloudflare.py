"""Exact, opt-in ingress for the isolated registration listener."""
import re

_PREFIX = "/api/v1/line/identity/registration"
_TARGET = "http://127.0.0.1:8080"
_HOST = re.compile(r"[a-z0-9][a-z0-9.-]*[a-z0-9]")


def registration_routes() -> tuple[str, ...]:
    # Existing POST routes of api.registration_intake. The operator contract
    # test checks parity without exposing any future route automatically.
    return tuple(f"{_PREFIX}/{name}" for name in ("passbook", "preview", "apply", "status"))


def review_ingress(host: str) -> str:
    if not _HOST.fullmatch(host):
        raise ValueError("invalid ingress hostname")
    rules = ["ingress:\n"]
    for path in registration_routes():
        rules.append(f"  - hostname: {host}\n    path: ^{path}$\n    service: {_TARGET}\n")
    return "".join(rules) + "  - service: http_status:404\n"
