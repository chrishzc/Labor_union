"""Atomic Redis intake and review for new staff applications."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from redis.exceptions import (
    AuthenticationError,
    ConnectionError,
    NoPermissionError,
    RedisError,
    ResponseError,
    TimeoutError,
)

logger = logging.getLogger(__name__)

PREFIX = "staff_application:"
RETENTION_MS = 14 * 24 * 60 * 60 * 1000
MAX_PAYLOAD_BYTES = 256 * 1024
StaffApplicationStatus = Literal["pending", "approving", "approved", "rejected", "expired"]


class StaffApplicationStagingError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class StaffApplicationRecord:
    id: str
    status: StaffApplicationStatus
    version: int
    submitted_at: datetime
    name: str | None = None
    bank_account_masked: str | None = None
    reason: str | None = None
    approved_union_no: str | None = None
    payload: dict[str, Any] | None = None
    line_user_id: str | None = None
    claim_id: str | None = None


# The metadata used by public replay, list and processed history never stores
# questionnaire data, applicant names, account digits or the raw LINE subject.
# These exist only in the expiring content key.
_COMMON = """
local prefix=ARGV[1]
local time=redis.call('TIME')
local now=tonumber(time[1])*1000+math.floor(tonumber(time[2])/1000)
local function metadata(id)
 local raw=redis.call('GET',prefix..'meta:'..id)
 if raw then return cjson.decode(raw) end
end
local function remove_active(m)
 local key=prefix..'active:'..m.subject
 if redis.call('GET',key)==m.id then redis.call('DEL',key) end
end
local function terminal(m,status)
 m.status=status
 m.version=m.version+1
 redis.call('DEL',prefix..'content:'..m.id)
 remove_active(m)
 redis.call('ZREM',prefix..'deadlines',m.id)
 redis.call('ZREM',prefix..'processing',m.id)
 redis.call('ZADD',prefix..'processed',now,m.id)
 redis.call('SET',prefix..'meta:'..m.id,cjson.encode(m),'PX',ARGV[2])
 redis.call('PEXPIRE',prefix..'submission:'..m.submission_id,ARGV[2])
end
local function expire(m)
 if m and m.status=='pending' and m.expires_ms<=now then terminal(m,'expired') end
 return m
end
-- Intake relies on expiring content/active keys. Project elapsed receipts
-- without mutating indexes; only the admin maintenance lane owns deletions.
local function visible(m)
 if m and m.status=='pending' and m.expires_ms<=now then
  m.status='expired'
  m.version=m.version+1
 end
 return m
end
local function content(m)
 if m.status~='pending' and m.status~='approving' then return '' end
 return redis.call('GET',prefix..'content:'..m.id)
end
"""

_SUBMIT = _COMMON + """
local subject, submission, id, fingerprint, payload = ARGV[3],ARGV[4],ARGV[5],ARGV[6],ARGV[7]
local key=prefix..'submission:'..submission
local original=redis.call('GET',key)
if original then
 local old=visible(metadata(original))
 if not old then return {'receipt_unavailable'} end
 if old.subject~=subject or old.fingerprint~=fingerprint then return {'submission_conflict'} end
 return {'ok',cjson.encode(old)}
end
local key_active=prefix..'active:'..subject
local active=redis.call('GET',key_active)
if active then
 local old=visible(metadata(active))
 if not old then return {'receipt_unavailable'} end
 if old.status=='pending' or old.status=='approving' then
  -- Never acknowledge a different idempotency key without a receipt. An
  -- ambiguous retry after terminal review could otherwise create a second application.
  return {'active_conflict'}
 end
end
local raw_id=prefix..'meta:'..id
if redis.call('EXISTS',raw_id)==1 then return {'receipt_unavailable'} end
local expires=now+tonumber(ARGV[2])
local m={id=id,status='pending',version=1,subject=subject,fingerprint=fingerprint,
         submission_id=submission,submitted_ms=now,expires_ms=expires}
redis.call('SET',prefix..'content:'..id,payload,'PXAT',expires)
local receipt_expires=expires+tonumber(ARGV[2])
redis.call('SET',raw_id,cjson.encode(m),'PXAT',receipt_expires)
redis.call('SET',key_active,id,'PXAT',expires)
redis.call('SET',key,id,'PXAT',receipt_expires)
redis.call('ZADD',prefix..'deadlines',expires,id)
return {'ok',cjson.encode(m)}
"""

_READ = _COMMON + """
local scope,id,subject,with_content=ARGV[3],ARGV[4],ARGV[5],ARGV[6]
if scope=='submission' then
 local original=redis.call('GET',prefix..'submission:'..id)
 id=original or ''
 if not original then id=redis.call('GET',prefix..'active:'..subject) or '' end
elseif scope=='current' then
 id=redis.call('GET',prefix..'active:'..subject) or ''
end
if id=='' then return {'missing'} end
local m=visible(metadata(id))
if not m or (scope~='admin' and m.subject~=subject) then return {'missing'} end
if with_content~='none' then
 local body=content(m)
 if not body then return {'content_missing'} end
 if body~='' and with_content=='summary' then
  local raw=cjson.decode(body).payload
  local account=raw.bank.account_no
  body=cjson.encode({summary={name=raw.profile.name,bank_account_masked='****'..string.sub(account,-4)}})
 end
 return {'ok',cjson.encode(m),body}
end
return {'ok',cjson.encode(m)}
"""

_DECIDE = _COMMON + """
local action,id,expected,arg=ARGV[3],ARGV[4],tonumber(ARGV[5]),ARGV[6]
local m=metadata(id)
if not m then return {'missing'} end
if action=='expire' then
 if m.status~='pending' or m.version~=expected or m.expires_ms>now then return {'stale'} end
 terminal(m,'expired')
 return {'ok',cjson.encode(m)}
end
m=expire(m)
local meta_key=prefix..'meta:'..id
local content_key=prefix..'content:'..id
if action=='claim' and m.claim_id==arg then
 if m.status=='approved' then return {'ok',cjson.encode(m)} end
 if m.status=='approving' then
  local body=content(m)
  if not body then return {'content_missing'} end
  return {'ok',cjson.encode(m),body}
 end
end
if action=='release' then
 if m.status~='approving' or m.claim_id~=arg then return {'stale'} end
 m.claim_id=nil
 if m.expires_ms<=now then
  terminal(m,'expired')
 else
  m.status='pending'
  m.version=m.version+1
  redis.call('ZREM',prefix..'processing',id)
  local receipt_expires=m.expires_ms+tonumber(ARGV[2])
  redis.call('ZADD',prefix..'deadlines',m.expires_ms,id)
  redis.call('PEXPIREAT',content_key,m.expires_ms)
  redis.call('PEXPIREAT',prefix..'active:'..m.subject,m.expires_ms)
  redis.call('PEXPIREAT',prefix..'submission:'..m.submission_id,receipt_expires)
  redis.call('SET',meta_key,cjson.encode(m),'PXAT',receipt_expires)
 end
 return {'ok',cjson.encode(m)}
end
if m.status=='expired' then return {'expired'} end
if m.status~='pending' or m.version~=expected then return {'stale'} end
if action=='reject' then
 m.reason=arg
 terminal(m,'rejected')
 return {'ok',cjson.encode(m)}
end
if action~='claim' then return {'stale'} end
local body=content(m)
if not body then return {'content_missing'} end
m.status='approving'
m.claim_id=arg
m.version=m.version+1
redis.call('PERSIST',content_key)
redis.call('PERSIST',prefix..'active:'..m.subject)
redis.call('PERSIST',prefix..'submission:'..m.submission_id)
redis.call('SET',meta_key,cjson.encode(m))
redis.call('ZREM',prefix..'deadlines',id)
redis.call('ZADD',prefix..'processing',now,id)
return {'ok',cjson.encode(m),body}
"""

_COMPLETE = _COMMON + """
local id,claim,union_no=ARGV[3],ARGV[4],ARGV[5]
local m=metadata(id)
if not m then return {'missing'} end
if m.claim_id~=claim then return {'stale'} end
if m.status=='approved' and m.approved_union_no==union_no then return {'ok',cjson.encode(m)} end
if m.status~='approving' then return {'stale'} end
m.approved_union_no=union_no
terminal(m,'approved')
return {'ok',cjson.encode(m)}
"""


_SWEEP = _COMMON + """
local limit=tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE',prefix..'processed','-inf',now-tonumber(ARGV[2]))
local ids=redis.call('ZRANGEBYSCORE',prefix..'deadlines','-inf',now,'LIMIT',0,limit)
for _,id in ipairs(ids) do
 local m=metadata(id)
 if m and m.status=='pending' then
  expire(m)
 else
  redis.call('ZREM',prefix..'deadlines',id)
 end
end
redis.call('ZREMRANGEBYSCORE',prefix..'processed','-inf',now-tonumber(ARGV[2]))
return #ids
"""

_ERROR_CODES = {
    "missing": "staff_application_not_found",
    "stale": "staff_application_stale",
    "expired": "staff_application_expired",
    "submission_conflict": "staff_application_submission_conflict",
    "active_conflict": "staff_application_active_conflict",
    "receipt_unavailable": "staff_application_receipt_unavailable",
    "content_missing": "staff_application_content_missing",
}


class StaffApplicationStagingRepository:
    def __init__(self, redis: Any) -> None:
        self.redis = redis

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return getattr(self.redis, method)(*args, **kwargs)
        except RedisError as error:
            logger.warning(
                "Staff application Redis call failed: method=%s exception=%s reason=%s",
                method,
                type(error).__name__,
                _redis_failure_reason(error),
            )
            raise StaffApplicationStagingError("staff_application_redis_unavailable") from None

    def _eval(self, script: str, *args: Any, missing_ok: bool = False) -> StaffApplicationRecord | None:
        result = self._call("eval", script, 0, PREFIX, RETENTION_MS, *args)
        outcome = _text(result[0])
        if outcome == "missing" and missing_ok:
            return None
        if outcome != "ok":
            raise StaffApplicationStagingError(_ERROR_CODES.get(outcome, "staff_application_redis_unavailable"))
        meta = json.loads(result[1])
        body = json.loads(result[2]) if len(result) > 2 and result[2] else {}
        payload = body.get("payload")
        summary = body.get("summary", {})
        if payload is not None:
            summary = {
                "name": payload["profile"]["name"],
                "bank_account_masked": "****" + payload["bank"]["account_no"][-4:],
            }
        return StaffApplicationRecord(
            id=meta["id"], status=meta["status"], version=meta["version"],
            submitted_at=datetime.fromtimestamp(meta["submitted_ms"] / 1000, UTC),
            name=summary.get("name"), bank_account_masked=summary.get("bank_account_masked"),
            reason=meta.get("reason"), approved_union_no=meta.get("approved_union_no"),
            payload=payload, line_user_id=body.get("line_user_id"), claim_id=meta.get("claim_id"),
        )

    def _mutate(self, script: str, *args: Any) -> StaffApplicationRecord:
        record = self._eval(script, *args)
        if record is None:
            raise StaffApplicationStagingError("staff_application_not_found")
        return record

    def submit(self, line_user_id: str, submission_id: str, payload: Mapping[str, Any]) -> StaffApplicationRecord:
        canonical = _json(dict(payload))
        raw = _json({"payload": dict(payload), "line_user_id": line_user_id})
        if len(raw.encode()) > MAX_PAYLOAD_BYTES:
            raise StaffApplicationStagingError("staff_application_payload_too_large")
        return self._mutate(
            _SUBMIT, _subject(line_user_id), _submission(submission_id), uuid4().hex,
            hashlib.sha256(canonical.encode()).hexdigest(), raw,
        )

    def current(self, line_user_id: str, submission_id: str | None = None) -> StaffApplicationRecord | None:
        return self._eval(
            _READ, "current" if submission_id is None else "submission",
            _submission(submission_id) if submission_id is not None else "",
            _subject(line_user_id), "none", missing_ok=True,
        )

    def get(self, application_id: str, *, include_payload: bool = True) -> StaffApplicationRecord | None:
        return self._eval(
            _READ, "admin", _application(application_id), "", "full" if include_payload else "summary",
            missing_ok=True,
        )

    def list(self, status: Literal["pending", "processed"] = "pending", *, limit: int = 100) -> tuple[StaffApplicationRecord, ...]:
        if status not in {"pending", "processed"} or not 1 <= limit <= 200:
            raise ValueError("staff_application_pagination_invalid")
        now = self._redis_now_ms()
        if status == "pending":
            active_ids = [
                *self._call("zrange", PREFIX + "processing", 0, limit - 1),
                *self._call("zrangebyscore", PREFIX + "deadlines", f"({now}", "+inf", start=0, num=limit),
            ]
            statuses = {"pending", "approving"}
        else:
            oldest = f"({now - RETENTION_MS}"
            active_ids = [
                *self._call("zrevrangebyscore", PREFIX + "processed", "+inf", oldest, start=0, num=limit),
                *self._call("zrevrangebyscore", PREFIX + "deadlines", now, oldest, start=0, num=limit),
            ]
            statuses = {"approved", "rejected", "expired"}
        records: list[StaffApplicationRecord] = []
        for id_ in dict.fromkeys(active_ids):
            application_id = _text(id_)
            try:
                record = self.get(application_id, include_payload=False)
            except StaffApplicationStagingError as error:
                if error.code != "staff_application_content_missing":
                    raise
                logger.warning("Staff application content missing: application_id=%s", application_id)
                continue
            if record is not None and record.status in statuses:
                records.append(record)
        return tuple(records[:limit])

    def count_pending(self) -> int:
        # Expired pending items are not counted even if a sweep has not
        # reached them yet. In-flight claims are in a separate index.
        now = self._redis_now_ms()
        return int(self._call("zcount", PREFIX + "deadlines", f"({now}", "+inf"))

    def claim(self, application_id: str, expected_version: int, claim_id: str) -> StaffApplicationRecord:
        return self._mutate(_DECIDE, "claim", _application(application_id), expected_version, _claim(claim_id))

    def complete(self, application_id: str, claim_id: str, approved_union_no: str) -> StaffApplicationRecord:
        return self._mutate(_COMPLETE, _application(application_id), _claim(claim_id), approved_union_no)

    def reject(self, application_id: str, expected_version: int, reason: str) -> StaffApplicationRecord:
        return self._mutate(_DECIDE, "reject", _application(application_id), expected_version, reason)

    def release(self, application_id: str, claim_id: str) -> StaffApplicationRecord:
        """Use only after the owner can establish the SQL mutation did not commit."""
        return self._mutate(_DECIDE, "release", _application(application_id), 0, _claim(claim_id))

    def expire(self, application_id: str, expected_version: int) -> StaffApplicationRecord:
        return self._mutate(_DECIDE, "expire", _application(application_id), expected_version, "")

    def _redis_now_ms(self) -> int:
        sec, usec = self._call("time")
        return int(sec) * 1000 + int(usec) // 1000

    def expire_due(self, *, limit: int = 200) -> int:
        if not 1 <= limit <= 200:
            raise ValueError("staff_application_pagination_invalid")
        return int(self._call("eval", _SWEEP, 0, PREFIX, RETENTION_MS, limit))

    def processing_ids(self, *, limit: int = 100) -> tuple[str, ...]:
        return tuple(_text(item) for item in self._call("zrange", PREFIX + "processing", 0, limit - 1))


def _redis_failure_reason(error: RedisError) -> str:
    if isinstance(error, NoPermissionError):
        return "NOPERM"
    # Redis wraps ACL denials from commands within Lua in a ResponseError.
    if isinstance(error, ResponseError) and str(error).startswith("ACL failure in script:"):
        return "NOPERM"
    if isinstance(error, AuthenticationError):
        return "authentication_failed"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, ConnectionError):
        return "connection_failed"
    return "redis_error"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _text(value: str | bytes) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else value


def _subject(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise StaffApplicationStagingError("staff_application_subject_invalid")
    return hashlib.sha256(value.encode()).hexdigest()


def _submission(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise StaffApplicationStagingError("staff_application_submission_id_invalid") from None


def _application(value: str) -> str:
    if re.fullmatch("[0-9a-f]{32}", value) is None:
        raise StaffApplicationStagingError("staff_application_id_invalid")
    return value


def _claim(value: str) -> str:
    if re.fullmatch("[0-9A-Za-z_-]{1,128}", value) is None:
        raise StaffApplicationStagingError("staff_application_claim_id_invalid")
    return value


RedisStaffApplicationStagingRepository = StaffApplicationStagingRepository
