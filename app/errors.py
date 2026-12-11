"""Stable OpenAI error codes with fixed, credential-free messages."""

import math
import os

from gemini_webapi.exceptions import (
    APIError, AuthError, MissingSessionError, ModelInvalidError, ServerVerificationRequired,
    TemporarilyBlockedError, TimeoutError as GeminiTimeoutError, UsageLimitExceededError,
)


class ClientDisconnectedError(Exception):
    """Raised when a non-streaming client disconnects while waiting in the local gateway queue."""


class UpstreamError(Exception):
    def __init__(
        self,
        message: str,
        status_code: int,
        code: str,
        *,
        cause=None,
        retry_after: int | None = None,
        should_retry: bool = False,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.cause = cause
        self.retry_after = retry_after
        self.should_retry = should_retry

    def payload(self) -> dict:
        info = {"message": self.message, "type": "upstream_error", "code": self.code,
                "status": self.status_code}
        if self.cause:
            info["cause"] = {"code": self.cause.code, "status": self.cause.status_code}
        return info


MISSING = UpstreamError("Provide a Google session in the local operator console.", 403, "session_missing")
EXPIRED = UpstreamError("The Google session expired. Provide a new session in the local operator console.",
                        403, "session_expired")
VERIFICATION = UpstreamError("Google requires operator verification. The session has stopped.",
                             403, "server_verification_required")
USAGE = UpstreamError("The Gemini account usage limit was reached. The session has stopped.", 429, "usage_limit")
RATE = UpstreamError("Gemini rate-limited the request. The session has stopped.", 429, "rate_limited")
TIMEOUT = UpstreamError("The upstream response timed out. The session has stopped.", 504, "upstream_timeout")
UNAVAILABLE = UpstreamError("The requested model was unavailable for this account.", 400, "model_unavailable")
OVERLOADED = UpstreamError("The upstream service is temporarily overloaded. Retry shortly.", 503, "upstream_overloaded")
QUEUE_FULL = UpstreamError("The local gateway request queue is full. Retry shortly.", 503, "gateway_queue_full")
QUEUE_TIMEOUT = UpstreamError("Timed out waiting in the local gateway queue. Retry shortly.",
                              503, "gateway_queue_timeout")
ACCOUNT_BUSY = UpstreamError("The requested account is busy or cooling down. Retry after the indicated delay.",
                             429, "account_busy")
UPSTREAM_BUSY = UpstreamError("The upstream service is under pressure for the requested account. "
                              "Retry after the indicated delay.", 429, "upstream_busy")
FAILED = UpstreamError("The upstream request failed. The session has stopped.", 502, "upstream_error")
BLOCKED = UpstreamError("The session is stopped. Provide a new session in the local operator console.",
                        423, "session_circuit_open")


def retryable_503_enabled() -> bool:
    raw = os.environ.get("GPOOL_RETRYABLE_503", "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def overload_error(base: UpstreamError, *, retry_after: float | int | None = None) -> UpstreamError:
    ra = max(1, math.ceil(float(retry_after))) if (retry_after is not None and float(retry_after) > 0) else 1
    return UpstreamError(
        base.message,
        base.status_code,
        base.code,
        cause=base.cause,
        retry_after=ra,
        should_retry=retryable_503_enabled(),
    )


PINNED_RETRY_AFTER_MAX_S = 60


def pinned_busy_error(base: UpstreamError, *, retry_after: float | int) -> UpstreamError:
    """A 429 for a single-account route; Retry-After stays within 1..60s so OpenAI SDKs honor it."""
    ra = min(PINNED_RETRY_AFTER_MAX_S, max(1, math.ceil(float(retry_after))))
    return UpstreamError(base.message, base.status_code, base.code, retry_after=ra)


def classify_upstream(exc: Exception) -> UpstreamError:
    if isinstance(exc, MissingSessionError):
        return MISSING
    if isinstance(exc, ServerVerificationRequired):
        return VERIFICATION
    if isinstance(exc, AuthError):
        return EXPIRED
    if isinstance(exc, UsageLimitExceededError):
        return USAGE
    if isinstance(exc, TemporarilyBlockedError):
        return RATE
    if isinstance(exc, (GeminiTimeoutError, TimeoutError)):
        return TIMEOUT
    if isinstance(exc, ModelInvalidError):
        return UNAVAILABLE
    if isinstance(exc, APIError) and getattr(exc, "status_code", None) == 503:
        return OVERLOADED
    return FAILED


def circuit_open(error: UpstreamError) -> UpstreamError:
    if error is BLOCKED:
        return detached(BLOCKED)
    return UpstreamError(f"{BLOCKED.message} Cause: {error.message}",
                         BLOCKED.status_code, BLOCKED.code, cause=error)


def detached(error: UpstreamError) -> UpstreamError:
    # Exceptions used as state must never hold request tracebacks or cookie-bearing locals.
    return UpstreamError(
        error.message,
        error.status_code,
        error.code,
        cause=error.cause,
        retry_after=error.retry_after,
        should_retry=error.should_retry,
    )


def _underlying(exc: BaseException) -> BaseException:
    # Follow mapped errors (e.g. a pinned-route 429 raised while handling a 502) down to the original failure.
    cur = exc
    while isinstance(cur, UpstreamError) and cur.__context__ is not None:
        cur = cur.__context__
    return exc if isinstance(cur, UpstreamError) else cur


def error_type_name(exc: BaseException) -> str:
    """Class name of the underlying failure for diagnostics; never the message, which may echo request data."""
    return type(_underlying(exc)).__name__


def _int_attr(exc: BaseException, name: str) -> int | None:
    value = getattr(exc, name, None)
    return value if type(value) is int else None


def error_numbers(exc: BaseException) -> tuple[int | None, int | None]:
    """Gemini error code and Google HTTP status of the underlying failure, numbers only, for diagnostics."""
    inner = _underlying(exc)
    if isinstance(inner, UpstreamError):
        return None, None
    return _int_attr(inner, "error_code"), _int_attr(inner, "status_code")
