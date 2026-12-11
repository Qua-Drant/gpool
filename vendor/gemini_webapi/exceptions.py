# Modified 2026-12-09 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Added MissingSessionError and ServerVerificationRequired exception classes.
# Modified 2026-12-10: added optional numeric Gemini error_code field on APIError.
from typing import Any


class AuthError(Exception):
    """Exception for authentication errors caused by invalid credentials/cookies."""


class APIError(Exception):
    """Exception for package-level errors which need to be fixed in the future development (e.g. validation errors)."""

    def __init__(
        self,
        message: str = "",
        status_code: int | None = None,
        response: Any = None,
        error_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response = response
        self.error_code = error_code


class ImageGenerationError(APIError):
    """Exception for generated image parsing errors."""


class GeminiError(Exception):
    """Exception for errors returned from Gemini server which are not handled by the package."""


class TimeoutError(GeminiError):
    """Exception for request timeouts."""


class UsageLimitExceededError(GeminiError):
    """Exception for model usage limit exceeded errors."""


class ModelInvalidError(GeminiError):
    """Exception for invalid model header string errors."""


class TemporarilyBlockedError(GeminiError):
    """Exception for 429 Too Many Requests when IP is temporarily blocked."""


class MissingSessionError(AuthError):
    """The operator did not supply a cookie pair."""


class ServerVerificationRequired(AuthError):
    """The server requires interactive verification or denied access."""
