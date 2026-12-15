"""Cache auxiliary LINE names without coupling identity queries to Redis or LINE."""
from __future__ import annotations

import os
from functools import lru_cache
from hashlib import sha256

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from infrastructure.line.messaging_api_adapter import LineMessagingApiAdapter

_PROFILE_TIMEOUT_SECONDS = 1.5
_CACHE_TIMEOUT_SECONDS = 0.1
_POSITIVE_TTL_SECONDS = 7200
_NEGATIVE_TTL_SECONDS = 600


@lru_cache(maxsize=1)
def _cache_client(url: str) -> Redis:
    return Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=_CACHE_TIMEOUT_SECONDS,
        socket_timeout=_CACHE_TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), 0),
    )


def binding_display_names(user_ids: tuple[str, ...]) -> dict[str, str | None]:
    token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    if not token or not user_ids:
        return {}

    names: dict[str, str | None] = {}
    keys = {
        user_id: "line:binding-display-name:v1:" + sha256(user_id.encode("utf-8")).hexdigest()
        for user_id in user_ids
    }
    cache = None
    url = os.getenv("REDIS_URL", "").strip()
    if url:
        try:
            cache = _cache_client(url)
            values = cache.mget(list(keys.values()))
            # Redis nil is a miss; an empty string is a cached negative result.
            names.update(
                (user_id, value or None)
                for user_id, value in zip(keys, values, strict=True)
                if isinstance(value, str)
            )
        except (RedisError, ValueError):
            cache = None

    missing = tuple(user_id for user_id in keys if user_id not in names)
    if not missing:
        return names

    fetched = LineMessagingApiAdapter(token, timeout_seconds=_PROFILE_TIMEOUT_SECONDS).display_names(missing)
    names.update((user_id, fetched.get(user_id)) for user_id in missing)
    if cache is not None and fetched:
        try:
            with cache.pipeline(transaction=False) as batch:
                for user_id in missing:
                    if user_id in fetched:
                        name = fetched[user_id]
                        batch.set(keys[user_id], name or "", ex=_POSITIVE_TTL_SECONDS if name else _NEGATIVE_TTL_SECONDS)
                batch.execute()
        except RedisError:
            pass
    return names
