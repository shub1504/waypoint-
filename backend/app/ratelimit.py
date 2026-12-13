"""In-memory sliding-window rate limiter (per authenticated user, or per real client IP).

Limitations:
- This limiter stores counters in process memory, so limits apply per worker process,
  reset on server restart, and are not shared across multiple Render instances/replicas.
  (Multi-instance deployments should swap the store for Redis.)
"""
from __future__ import annotations

import ipaddress
import time
from collections import defaultdict, deque
from threading import Lock

from fastapi import HTTPException, Request


def get_client_ip(request: Request) -> str:
    """Extract the real client IP behind Render's proxy without trusting spoofed left-hand hops.

    Render's edge proxy appends the actual connecting IP at the right end of X-Forwarded-For.
    Attackers can forge leftmost entries (e.g. X-Forwarded-For: 1.2.3.4), so we take the
    rightmost valid IP from X-Forwarded-For when present, falling back to request.client.host.
    """
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        for part in reversed([p.strip() for p in xff.split(",") if p.strip()]):
            try:
                ipaddress.ip_address(part)
                return part
            except ValueError:
                continue
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class SlidingWindowLimiter:
    """Thread-safe in-memory sliding-window counter."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def check(self, key: str, limit: int, window_seconds: int) -> int | None:
        """Record one attempt for `key`. Returns None if allowed, else Retry-After seconds."""
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                retry = max(1, int(q[0] + window_seconds - now) + 1)
                return retry
            q.append(now)
            # Opportunistic cleanup so stale keys don't accumulate indefinitely
            if len(self._hits) > 10_000:
                stale = [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]
                for k in stale[:2000]:
                    del self._hits[k]
            return None

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = SlidingWindowLimiter()


def rate_limit(bucket: str, limit: int, window_seconds: int = 60):
    """FastAPI dependency enforcing a rate limit keyed by verified user ID or client IP."""
    def _dep(request: Request) -> None:
        member_id = getattr(request.state, "member_id", None)
        subject = f"user:{member_id}" if member_id else f"ip:{get_client_ip(request)}"
        key = f"{bucket}:{subject}"
        retry_after = limiter.check(key, limit, window_seconds)
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please wait a moment and try again.",
                headers={"Retry-After": str(retry_after)},
            )

    return _dep
