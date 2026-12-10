"""Stable OpenAI error codes with fixed, credential-free messages."""

from gemini_webapi.exceptions import (
    AuthError, MissingSessionError, ModelInvalidError, ServerVerificationRequired,
    TemporarilyBlockedError, TimeoutError as GeminiTimeoutError, UsageLimitExceededError,
)


class UpstreamError(Exception):
    def __init__(self, message: str, status_code: int, code: str, *, cause=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.cause = cause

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
FAILED = UpstreamError("The upstream request failed. The session has stopped.", 502, "upstream_error")
BLOCKED = UpstreamError("The session is stopped. Provide a new session in the local operator console.",
                        423, "session_circuit_open")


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
    return FAILED


def circuit_open(error: UpstreamError) -> UpstreamError:
    if error is BLOCKED:
        return detached(BLOCKED)
    return UpstreamError(f"{BLOCKED.message} Cause: {error.message}",
                         BLOCKED.status_code, BLOCKED.code, cause=error)


def detached(error: UpstreamError) -> UpstreamError:
    # Exceptions used as state must never hold request tracebacks or cookie-bearing locals.
    return UpstreamError(error.message, error.status_code, error.code, cause=error.cause)


def _underlying(exc: BaseException) -> BaseException:
    if isinstance(exc, UpstreamError):
        inner = exc.__context__
        if inner is not None and not isinstance(inner, UpstreamError):
            return inner
    return exc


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
