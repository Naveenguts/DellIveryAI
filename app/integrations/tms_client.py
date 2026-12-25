"""
Asynchronous HTTP client for the Dellivery TMS API.

Official sandbox documentation: https://d2fx6o52qv8n2b.cloudfront.net/
Documented endpoints:
- GET  /v1/ndr?status=open|closed&page=1&per_page=50   (paginated via `next_page`; `?awb=` for one)
- GET  /v1/shipments/{awb}
- POST /v1/shipments/{awb}/reattempt                   {"date","slot","note"}
- POST /v1/shipments/{awb}/address                     {"line1","landmark","city","pincode"}
- POST /v1/shipments/{awb}/payment-mode                {"mode":"prepaid"}
- POST /v1/shipments/{awb}/rto                         {"reason"}
- POST /v1/shipments/{awb}/opt-out                     {}
- GET  /v1/pincodes/{pincode}

Reliability & security guarantees:
- Authenticates with `Authorization: Bearer <key>` loaded from environment variables.
- Never logs API keys, `Authorization` headers, customer phone numbers, or full addresses.
- Enforces a 30 requests/minute sliding-window rate limit per API key.
- Retries temporary 5xx errors, timeouts, and connection failures with exponential backoff.
- Honors HTTP 429 `Retry-After` headers (numeric seconds or HTTP-date).
- Does NOT retry permanent 4xx errors (400, 401, 403, 404, 409, 422, etc.).
- Sends `Idempotency-Key` on every POST write and reuses the EXACT same key across retries.

Idempotency retention across timeouts and restarts:
- Generating a key inside a single `request()` call guarantees safe retries within
  that call. However, if a write times out after the TMS already committed it—or if
  the app process restarts before recording success—generating a fresh random UUID on
  a later call could repeat the write!
- In production, persist a row in a durable store (SQLite/PostgreSQL) BEFORE issuing
  the HTTP write, keyed by `(operation, awb, canonical_payload_hash)` with the generated
  `idempotency_key` and status (`pending` -> `succeeded` | `failed`). Callers can pass
  that persisted key via the `idempotency_key` parameter (or build a deterministic key
  with `generate_idempotency_key`) so retries after timeouts or restarts reuse the exact
  same key.

Note on response structures:
- The public docs at `/` specify endpoint paths, request bodies, `next_page` pagination,
  and `{"error":{"code":...,"message":...}}` error payloads (observed on 401). Exact
  success response schemas for NDR/shipment/pincode/write endpoints are not published
  in the root docs, so methods return the raw parsed JSON dict without inventing fields.
"""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
import math
import time
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx

from app.core.config import Settings, get_settings
from app.integrations.tms_exceptions import (
    TMSAuthenticationError,
    TMSClientError,
    TMSConfigurationError,
    TMSConnectionError,
    TMSInvalidResponseError,
    TMSRateLimitError,
    TMSServerError,
    TMSTimeoutError,
)

logger = logging.getLogger(__name__)

# Documented TMS rate limit: 30 requests per minute per API key.
DEFAULT_RATE_LIMIT_REQUESTS = 30
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 60.0
DEFAULT_BASE_BACKOFF_SECONDS = 0.5
DEFAULT_MAX_BACKOFF_SECONDS = 30.0
DEFAULT_MAX_RETRY_AFTER_SECONDS = 60.0


def generate_idempotency_key(
    operation: str | None = None,
    awb: str | None = None,
    payload: dict[str, Any] | None = None,
) -> str:
    """
    Generate an idempotency key for a logical TMS write operation.

    - If `operation` and `awb` are supplied, derives a deterministic SHA-256-based
      key from `(operation, awb, canonical JSON payload)` so callers can safely
      recompute the same key after a timeout or restart.
    - Otherwise returns a fresh UUID4 string.
    """
    if operation and awb:
        canonical = json.dumps(
            {
                "operation": operation.strip().lower(),
                "awb": awb.strip().upper(),
                "payload": payload or {},
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
        return f"{operation.strip().lower()}-{digest}"
    return str(uuid4())


def parse_retry_after(header_value: str | None) -> float | None:
    """
    Parse an HTTP `Retry-After` header into seconds to wait.

    Supports both standard RFC 9110 forms:
    - Delay-seconds (e.g., `"2"` or `"1.5"`)
    - HTTP-date (e.g., `"Wed, 21 Oct 2015 07:28:00 GMT"`)
    """
    if not header_value:
        return None
    cleaned = header_value.strip()
    if not cleaned:
        return None

    # Form 1: numeric delay-seconds (must be finite and non-negative)
    try:
        seconds = float(cleaned)
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return seconds
    except ValueError:
        pass

    # Form 2: HTTP-date
    try:
        target = parsedate_to_datetime(cleaned)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        delta = (target - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError):
        return None


class SlidingWindowRateLimiter:
    """
    Async sliding-window rate limiter enforcing N requests per time window.

    Uses monotonic time and an `asyncio.Lock` so concurrent coroutines sharing
    the same API key stay within 30 requests per 60 seconds.
    """

    def __init__(
        self,
        max_requests: int = DEFAULT_RATE_LIMIT_REQUESTS,
        window_seconds: float = DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if max_requests < 1:
            raise ValueError("max_requests must be >= 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be > 0")
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._clock = clock
        self._sleep = sleep
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        """Wait until a request slot is available in the rolling window."""
        while True:
            async with self._lock:
                now = self._clock()
                cutoff = now - self.window_seconds
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()

                if len(self._timestamps) < self.max_requests:
                    self._timestamps.append(now)
                    return

                wait_seconds = self.window_seconds - (now - self._timestamps[0])

            if wait_seconds > 0:
                await self._sleep(wait_seconds)


# Module-level limiters keyed by SHA-256 hash of API key (never raw keys).
_RATE_LIMITERS: dict[str, SlidingWindowRateLimiter] = {}


def _get_shared_rate_limiter(api_key: str) -> SlidingWindowRateLimiter:
    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    limiter = _RATE_LIMITERS.get(key_hash)
    if limiter is None:
        limiter = SlidingWindowRateLimiter(
            max_requests=DEFAULT_RATE_LIMIT_REQUESTS,
            window_seconds=DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
        )
        _RATE_LIMITERS[key_hash] = limiter
    return limiter


class DelliveryTMSClient:
    """
    Async HTTPX client wrapping the documented Dellivery TMS API endpoints.

    This class owns ONLY HTTP communication, authentication, rate limiting,
    retries, backoff, idempotency headers, and response error translation.
    Business rules live in `app/services/tms_service.py`.
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        *,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        base_backoff: float = DEFAULT_BASE_BACKOFF_SECONDS,
        max_backoff: float = DEFAULT_MAX_BACKOFF_SECONDS,
        max_retry_after: float = DEFAULT_MAX_RETRY_AFTER_SECONDS,
    ) -> None:
        cfg = settings or get_settings()

        resolved_base_url = (base_url if base_url is not None else cfg.tms_base_url).strip().rstrip("/")
        resolved_api_key = (api_key if api_key is not None else (cfg.tms_api_key or "")).strip()
        resolved_timeout = float(timeout if timeout is not None else cfg.tms_timeout)
        resolved_retries = int(max_retries if max_retries is not None else cfg.tms_max_retries)

        if not resolved_base_url or not resolved_base_url.startswith(("http://", "https://")):
            raise TMSConfigurationError("TMS_BASE_URL must be a valid http:// or https:// URL.")
        if not resolved_api_key:
            raise TMSConfigurationError("TMS_API_KEY is required to call the Dellivery TMS API.")
        if resolved_timeout <= 0:
            raise TMSConfigurationError("TMS_TIMEOUT must be greater than 0 seconds.")
        if resolved_retries < 0:
            raise TMSConfigurationError("TMS_MAX_RETRIES must be >= 0.")
        if not math.isfinite(max_retry_after) or max_retry_after < 0:
            raise TMSConfigurationError("max_retry_after must be a finite number >= 0 seconds.")

        self.base_url = resolved_base_url
        self._api_key = resolved_api_key
        self.timeout = resolved_timeout
        self.max_retries = resolved_retries
        self._base_backoff = max(0.0, base_backoff)
        self._max_backoff = max(self._base_backoff, max_backoff)
        self.max_retry_after = float(max_retry_after)
        self._sleep = sleep
        self._rate_limiter = rate_limiter or _get_shared_rate_limiter(resolved_api_key)

        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(
                connect=min(self.timeout, 10.0),
                read=self.timeout,
                write=self.timeout,
                pool=self.timeout,
            ),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Accept": "application/json",
            },
            transport=transport,
        )

    async def __aenter__(self) -> "DelliveryTMSClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying HTTPX connection pool."""
        await self._client.aclose()

    def _backoff_delay(self, attempt: int) -> float:
        """Compute capped exponential backoff delay for retry attempt `attempt` (0-indexed)."""
        return min(self._max_backoff, self._base_backoff * (2**attempt))

    @staticmethod
    def _extract_error_message(response: httpx.Response) -> tuple[str, dict[str, Any]]:
        """
        Safely extract upstream error code/message without leaking secrets or raw PII.

        Observed TMS error format (from 401 response):
        `{"error": {"code": "UNAUTHORIZED", "message": "Missing or invalid API key"}}`
        """
        details: dict[str, Any] = {"upstream_status": response.status_code}
        try:
            body = response.json()
            if isinstance(body, dict):
                err = body.get("error")
                if isinstance(err, dict):
                    code = err.get("code")
                    msg = err.get("message")
                    if code:
                        details["upstream_code"] = str(code)
                    if msg:
                        return str(msg), details
        except ValueError:
            pass
        return f"TMS returned HTTP {response.status_code}", details

    @staticmethod
    def _parse_json_object(response: httpx.Response, path: str) -> dict[str, Any]:
        """Parse a 2xx response body as a JSON object (dict)."""
        try:
            payload = response.json()
        except ValueError as exc:
            raise TMSInvalidResponseError(
                message="TMS returned invalid JSON.",
                details={"path": path, "upstream_status": response.status_code},
            ) from exc

        if not isinstance(payload, dict):
            raise TMSInvalidResponseError(
                message=f"Expected JSON object from TMS, got {type(payload).__name__}.",
                details={"path": path, "upstream_status": response.status_code},
            )
        return payload

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """
        Execute one logical TMS HTTP request with rate limiting, retries, and backoff.

        For POST write operations, ONE `Idempotency-Key` is selected before the retry
        loop and reused identically on every retry attempt.
        """
        headers: dict[str, str] = {}
        is_write = method.upper() in {"POST", "PUT", "PATCH"}
        if is_write:
            key = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else str(uuid4())
            headers["Idempotency-Key"] = key

        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            await self._rate_limiter.acquire()

            try:
                response = await self._client.request(
                    method=method,
                    url=path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    logger.warning(
                        "TMS timeout after %d attempt(s) on %s %s",
                        attempt + 1,
                        method,
                        path,
                    )
                    raise TMSTimeoutError(
                        message=f"TMS request timed out on {method} {path}.",
                        details={"method": method, "path": path, "attempts": attempt + 1},
                    ) from exc
                delay = self._backoff_delay(attempt)
                logger.warning(
                    "TMS timeout on %s %s (attempt %d/%d); retrying in %.2fs",
                    method,
                    path,
                    attempt + 1,
                    self.max_retries + 1,
                    delay,
                )
                await self._sleep(delay)
                continue
            except httpx.RequestError as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    logger.warning(
                        "TMS connection error after %d attempt(s) on %s %s: %s",
                        attempt + 1,
                        method,
                        path,
                        type(exc).__name__,
                    )
                    raise TMSConnectionError(
                        message=f"Failed to connect to TMS on {method} {path}.",
                        details={"method": method, "path": path, "attempts": attempt + 1},
                    ) from exc
                delay = self._backoff_delay(attempt)
                logger.warning(
                    "TMS connection error on %s %s (attempt %d/%d); retrying in %.2fs",
                    method,
                    path,
                    attempt + 1,
                    self.max_retries + 1,
                    delay,
                )
                await self._sleep(delay)
                continue

            status_code = response.status_code

            if 200 <= status_code < 300:
                return self._parse_json_object(response, path)

            message, details = self._extract_error_message(response)
            details["attempts"] = attempt + 1

            # Permanent auth failures: never retry.
            if status_code in (401, 403):
                logger.warning("TMS authentication failure (%d) on %s %s", status_code, method, path)
                raise TMSAuthenticationError(message=message, upstream_status=status_code, details=details)

            # Rate limiting: honor Retry-After header without sleeping indefinitely.
            if status_code == 429:
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                details["retry_after"] = retry_after
                details["max_retry_after"] = self.max_retry_after

                # Never sleep longer than max_retry_after and never retry earlier than
                # the server requested — surface a structured error so caller retries later.
                if retry_after is not None and retry_after > self.max_retry_after:
                    details["retry_after_exceeded"] = True
                    logger.warning(
                        "TMS rate limited (429) on %s %s; Retry-After %.2fs exceeds max wait %.2fs",
                        method,
                        path,
                        retry_after,
                        self.max_retry_after,
                    )
                    raise TMSRateLimitError(
                        message=(
                            f"{message} (Retry-After {retry_after:.2f}s exceeds maximum wait "
                            f"of {self.max_retry_after:.2f}s; retry later.)"
                        ),
                        retry_after=retry_after,
                        details=details,
                    )

                details["retry_after_exceeded"] = False
                delay = retry_after if retry_after is not None else self._backoff_delay(attempt)
                if attempt >= self.max_retries:
                    logger.warning(
                        "TMS rate limit (429) exhausted after %d attempt(s) on %s %s",
                        attempt + 1,
                        method,
                        path,
                    )
                    raise TMSRateLimitError(message=message, retry_after=retry_after, details=details)
                logger.warning(
                    "TMS rate limited (429) on %s %s (attempt %d/%d); retrying in %.2fs",
                    method,
                    path,
                    attempt + 1,
                    self.max_retries + 1,
                    delay,
                )
                await self._sleep(delay)
                continue

            # Temporary server errors: retry with exponential backoff.
            if 500 <= status_code < 600:
                if attempt >= self.max_retries:
                    logger.warning(
                        "TMS server error (%d) exhausted after %d attempt(s) on %s %s",
                        status_code,
                        attempt + 1,
                        method,
                        path,
                    )
                    raise TMSServerError(message=message, upstream_status=status_code, details=details)
                delay = self._backoff_delay(attempt)
                logger.warning(
                    "TMS server error (%d) on %s %s (attempt %d/%d); retrying in %.2fs",
                    status_code,
                    method,
                    path,
                    attempt + 1,
                    self.max_retries + 1,
                    delay,
                )
                await self._sleep(delay)
                continue

            # All other 4xx responses are permanent client errors: do NOT retry.
            logger.warning("TMS client error (%d) on %s %s", status_code, method, path)
            raise TMSClientError(message=message, upstream_status=status_code, details=details)

        # Defensive fallback (loop always returns or raises).
        raise TMSConnectionError(f"TMS request failed on {method} {path}: {last_exc}")

    # ------------------------------------------------------------------
    # Documented Read Endpoints
    # ------------------------------------------------------------------

    async def get_ndrs(
        self,
        *,
        status: str | None = None,
        page: int = 1,
        per_page: int = 50,
        awb: str | None = None,
    ) -> dict[str, Any]:
        """
        Call `GET /v1/ndr`.

        - Paginated mode: `?status=open|closed&page=1&per_page=50`
        - Single NDR lookup: `?awb={awb}` (omits pagination params when `awb` is given)
        """
        params: dict[str, Any] = {}
        if awb is not None:
            params["awb"] = awb.strip()
        else:
            if status is not None:
                params["status"] = status
            params["page"] = page
            params["per_page"] = per_page
        return await self._request("GET", "/v1/ndr", params=params)

    async def get_all_ndrs(
        self,
        *,
        status: str | None = None,
        per_page: int = 50,
        max_pages: int = 200,
    ) -> list[dict[str, Any]]:
        """
        Follow `GET /v1/ndr` pagination using `next_page` until it is `None`.

        Returns the list of raw page JSON dicts so no undocumented item-list key
        name is invented.
        """
        pages: list[dict[str, Any]] = []
        current_page: int | None = 1
        visited_pages: set[int] = set()

        while current_page is not None:
            if current_page in visited_pages:
                raise TMSInvalidResponseError(
                    message=f"Pagination loop detected: page {current_page} repeated.",
                    details={"page": current_page},
                )
            if len(pages) >= max_pages:
                raise TMSInvalidResponseError(
                    message=f"Pagination exceeded safety limit of {max_pages} pages.",
                    details={"max_pages": max_pages},
                )

            visited_pages.add(current_page)
            page_payload = await self.get_ndrs(status=status, page=current_page, per_page=per_page)
            pages.append(page_payload)

            if "next_page" not in page_payload:
                raise TMSInvalidResponseError(
                    message="TMS paginated NDR response is missing the documented 'next_page' field.",
                    details={"page": current_page},
                )

            next_page = page_payload["next_page"]
            if next_page is None:
                break
            if isinstance(next_page, bool) or not isinstance(next_page, int) or next_page < 1:
                raise TMSInvalidResponseError(
                    message="TMS returned an invalid 'next_page' value.",
                    details={"page": current_page, "next_page": next_page},
                )
            current_page = next_page

        return pages

    async def get_shipment(self, awb: str) -> dict[str, Any]:
        """Call `GET /v1/shipments/{awb}`."""
        safe_awb = quote(awb.strip(), safe="")
        return await self._request("GET", f"/v1/shipments/{safe_awb}")

    async def check_pincode(self, pincode: str) -> dict[str, Any]:
        """Call `GET /v1/pincodes/{pincode}`."""
        safe_pincode = quote(pincode.strip(), safe="")
        return await self._request("GET", f"/v1/pincodes/{safe_pincode}")

    # ------------------------------------------------------------------
    # Documented Write Endpoints (always send Idempotency-Key)
    # ------------------------------------------------------------------

    async def schedule_reattempt(
        self,
        awb: str,
        *,
        date: str,
        slot: str,
        note: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Call `POST /v1/shipments/{awb}/reattempt`."""
        safe_awb = quote(awb.strip(), safe="")
        body = {"date": date, "slot": slot, "note": note}
        return await self._request(
            "POST",
            f"/v1/shipments/{safe_awb}/reattempt",
            json_body=body,
            idempotency_key=idempotency_key,
        )

    async def update_address(
        self,
        awb: str,
        *,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Call `POST /v1/shipments/{awb}/address`."""
        safe_awb = quote(awb.strip(), safe="")
        body = {
            "line1": line1,
            "landmark": landmark,
            "city": city,
            "pincode": pincode,
        }
        return await self._request(
            "POST",
            f"/v1/shipments/{safe_awb}/address",
            json_body=body,
            idempotency_key=idempotency_key,
        )

    async def switch_payment_mode(
        self,
        awb: str,
        *,
        mode: str = "prepaid",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Call `POST /v1/shipments/{awb}/payment-mode`."""
        safe_awb = quote(awb.strip(), safe="")
        return await self._request(
            "POST",
            f"/v1/shipments/{safe_awb}/payment-mode",
            json_body={"mode": mode},
            idempotency_key=idempotency_key,
        )

    async def confirm_rto(
        self,
        awb: str,
        *,
        reason: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Call `POST /v1/shipments/{awb}/rto`."""
        safe_awb = quote(awb.strip(), safe="")
        return await self._request(
            "POST",
            f"/v1/shipments/{safe_awb}/rto",
            json_body={"reason": reason},
            idempotency_key=idempotency_key,
        )

    async def opt_out(
        self,
        awb: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Call `POST /v1/shipments/{awb}/opt-out` with body `{}`."""
        safe_awb = quote(awb.strip(), safe="")
        return await self._request(
            "POST",
            f"/v1/shipments/{safe_awb}/opt-out",
            json_body={},
            idempotency_key=idempotency_key,
        )
