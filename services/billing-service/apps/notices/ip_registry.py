"""Addresses each staff member has signed in from (for "admin login from a new IP")."""

from __future__ import annotations

from apps.core.redis import get_redis

KEY = "notices:staff_ips:{}"
MAX_IPS = 200  # per person; the set is reset beyond this, which only costs one extra notice


def remember(user_key: str, ip: str) -> bool:
    """Record ``ip`` for ``user_key``; True when it was not known before."""
    redis = get_redis()
    key = KEY.format(user_key)
    added = redis.sadd(key, ip)
    if added and redis.scard(key) > MAX_IPS:
        redis.delete(key)
        redis.sadd(key, ip)
    return bool(added)
