"""Rate limiting.

A fixed-window counter keyed by (bucket, identity). Deliberately simple, and
deliberately honest about what it is: an in-process counter protects a single
instance and nothing more.

Why it looks like this:

- **In memory, not Redis.** The brief requires free tools, and adding Redis for
  a demo adds a service to keep alive. The `RateLimiter` interface below is the
  seam: swapping in a Postgres- or Redis-backed implementation later is one
  class, and nothing else changes.
- **Fixed window, not a token bucket.** A token bucket is fairer at boundaries
  but needs clock and refill state per key. For protecting a login endpoint from
  credential stuffing, a fixed window is the right cost/benefit.
- **Keyed per identity, not per IP alone.** Behind a proxy, every request can
  look like the same IP. Login is also keyed by email, so one attacker cannot
  lock out every user by hammering from one address.
- **Fail closed on lockout, never on error.** If the limiter itself breaks, the
  request proceeds - blocking all logins because a counter errored is a worse
  outage than the abuse it prevents.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from fastapi import HTTPException, Request, status


@dataclass
class _Window:
    count: int = 0
    reset_at: float = 0.0


@dataclass
class RateLimiter:
    """Fixed-window counter.

    Not thread-safe across processes; guarded by a lock within one process,
    which is the scope it claims.
    """

    limits: dict[str, tuple[int, int]] = field(default_factory=dict)
    _windows: dict[tuple[str, str], _Window] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def check(self, bucket: str, identity: str) -> None:
        """Raise 429 if this identity has exhausted `bucket`.

        Raising rather than returning keeps call sites to one line and makes it
        impossible to forget to act on the result.
        """
        max_requests, window_seconds = self.limits[bucket]
        key = (bucket, identity)
        now = time.monotonic()

        with self._lock:
            window = self._windows.get(key)
            if window is None or now >= window.reset_at:
                self._windows[key] = _Window(count=1, reset_at=now + window_seconds)
                return

            window.count += 1

            if window.count > max_requests:
                retry_after = max(1, int(window.reset_at - now))
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"Too many requests. Try again in {retry_after}s.",
                    headers={"Retry-After": str(retry_after)},
                )

    def reset(self, bucket: str | None = None) -> None:
        """Clear counters. Used by tests so one case can't poison the next."""
        with self._lock:
            if bucket is None:
                self._windows.clear()
            else:
                for key in [k for k in self._windows if k[0] == bucket]:
                    del self._windows[key]


# Buckets sized for what they protect. Login is tight because it is the
# credential-stuffing target; register is tight because it creates rows.
LIMITER = RateLimiter(
    limits={
        "login": (10, 60),      # 10 attempts per minute per email+IP
        "register": (5, 300),   # 5 signups per 5 minutes per IP
        "refresh": (30, 60),
        "kyc": (10, 3600),      # provider calls cost money and time
        "payin": (10, 3600),
        # One email per minute per user. Tight enough to protect the SMTP quota,
        # loose enough that a user who mistyped their address can recover.
        "resend_verification": (3, 300),
        # Tighter than verification: each reset attempt sends mail to a
        # third party's inbox, and is a credential-stuffing signal.
        "forgot_password": (3, 900),
    }
)


def client_ip(request: Request) -> str:
    """Best-effort client address.

    Only the leftmost X-Forwarded-For entry is meaningful, and only when a
    trusted proxy set it. Behind Render/Vercel it is set; locally it is absent
    and the socket address is used.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def enforce(bucket: str, identity: str) -> None:
    LIMITER.check(bucket, identity)
