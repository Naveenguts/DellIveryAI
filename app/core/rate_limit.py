"""
Minimal thread-safe sliding-window inbound rate limiter middleware.

Security guarantees:
- Uses `request.client.host` by default so arbitrary clients CANNOT spoof their
  rate-limit bucket via forged `X-Forwarded-For` headers.
- Only reads `X-Forwarded-For` (rightmost non-empty entry) when
  `TRUST_PROXY_HEADERS=true` is explicitly enabled behind a trusted reverse proxy.
- Skips `/health` and `OPTIONS` CORS preflights.
- Returns HTTP 429 with `Retry-After` and the standard JSON error envelope.
"""

from __future__ import annotations

from collections import defaultdict, deque
import math
import threading
import time

from fastapi import Request
from fastapi.responses import JSONResponse


class InboundRateLimiter:
    """Thread-safe in-memory sliding-window request limiter keyed by client IP."""

    def __init__(self, max_requests: int, window_seconds: float = 60.0) -> None:
        if max_requests < 1:
            raise ValueError("max_requests must be >= 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be > 0")
        self.max_requests = int(max_requests)
        self.window_seconds = float(window_seconds)
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str, *, now: float | None = None) -> tuple[bool, int]:
        """
        Record a request for `key`.
        Returns `(allowed, retry_after_seconds)`.
        """
        ts = time.monotonic() if now is None else now
        cutoff = ts - self.window_seconds
        with self._lock:
            dq = self._buckets[key]
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                retry_after = max(1, math.ceil(dq[0] + self.window_seconds - ts))
                return False, retry_after
            dq.append(ts)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


def resolve_client_ip(request: Request, *, trust_proxy_headers: bool) -> str:
    """
    Determine the client IP for rate limiting without allowing header spoofing.

    When `trust_proxy_headers` is `False` (default), ignores `X-Forwarded-For`
    completely and uses `request.client.host`. When `True` (behind a trusted
    reverse proxy like Render), uses the rightmost `X-Forwarded-For` entry
    appended by the proxy rather than the client-controlled leftmost entry.
    """
    direct_host = request.client.host if request.client and request.client.host else "unknown"
    if not trust_proxy_headers:
        return direct_host
    forwarded = request.headers.get("X-Forwarded-For")
    if not forwarded:
        return direct_host
    parts = [p.strip() for p in forwarded.split(",") if p.strip()]
    return parts[-1] if parts else direct_host


def rate_limit_exceeded_response(request: Request, retry_after: int) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    return JSONResponse(
        status_code=429,
        headers={"Retry-After": str(retry_after)},
        content={
            "error": {
                "code": "RATE_LIMITED",
                "message": "Too many requests. Please retry after a short wait.",
                "request_id": request_id,
            }
        },
    )
