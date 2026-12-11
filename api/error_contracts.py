"""Shared typed HTTP error contracts for thin API query boundaries."""

from __future__ import annotations

import logging
import sys
from uuid import uuid4

from fastapi import HTTPException, Request


def typed_http_error(
    status_code: int,
    category: str,
    code: str,
    message: str,
    correlation_id: str,
    *,
    retryable: bool = False,
) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={
            "error": {
                "category": category,
                "code": code,
                "message": message,
                "correlation_id": correlation_id,
                "field_errors": [],
                "domain_blockers": [],
                "retryable": retryable,
                "current_version": None,
            }
        },
    )


def query_correlation_id(request: Request) -> str:
    correlation_id = getattr(request.state, "correlation_id", None)
    return correlation_id if isinstance(correlation_id, str) and correlation_id else uuid4().hex


def internal_query_error(
    code: str,
    message: str,
    correlation_id: str,
) -> HTTPException:
    if sys.exc_info()[1] is not None:
        logging.getLogger("uvicorn.error").exception(
            "Internal query error code=%s correlation_id=%s", code, correlation_id,
        )
    return typed_http_error(500, "internal", code, message, correlation_id)
