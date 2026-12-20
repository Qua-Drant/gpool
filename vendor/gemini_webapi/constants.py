# Modified 2026-12-11 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Added TOOL_FLAG_INDEX / MODEL_TOOL_FLAGS (StreamGenerate field 49=40 for 4 Neon
# and 4 Carbon), TOOL_FLAG_REQUIRING_TEMP_CLEANUP, temporary-chat memory-isolation constants
# (TEMPORARY_MEMORY_FLAG_INDEX=68, MODEL_HEADER_TEMPORARY_FLAG_INDEX=7), optional temporary flag
# support in build_model_header, Endpoint.UPLOAD and Headers.UPLOAD for zero-disk in-memory image
# uploads, and removed deprecated Model enum, loguru import, and unused RPC/Field/Endpoint constants.
# Modified 2026-12-12: Scoped inner[68]=2 and build_model_header temporary flag [7]=1 to field 49=40 models only.
# Modified 2026-12-20: Added MODEL_DISCOVERY_LANGUAGE, LOCALIZED_MODEL_LABELS, RETIRED_MODEL_MODES and MODE_SELECTOR_RE so
# model discovery yields ASCII model names and a retired name or `gemini-mode<N>` resolves to the model serving that mode.
import re
from enum import Enum, IntEnum, StrEnum

from curl_cffi import CurlHttpVersion

STREAMING_FLAG_INDEX = 7
TEMPORARY_CHAT_FLAG_INDEX = 45
TOOL_FLAG_INDEX = 49
TEMPORARY_MEMORY_FLAG_INDEX = 68
TEMPORARY_MEMORY_FLAG_DEFAULT = 1
TEMPORARY_MEMORY_FLAG_ISOLATED = 2

MODEL_HEADER_TEMPORARY_FLAG_INDEX = 7
MODEL_HEADER_TEMPORARY_FLAG_DEFAULT = 0
MODEL_HEADER_TEMPORARY_FLAG_ISOLATED = 1

# Field 49 values the web app sends for a model number when no other tool is requested. Without it,
# 4 Neon (3) and 4 Carbon (8) answer with canned "I'm just a language model" or "I seem to be
# encountering an error" replies (same finding upstream: HanaokaYuzu/Gemini-API#385).
# Carrying 49=40 causes the server to ignore field 45 (temporary chat), so temporary requests with
# this tool flag require inner[68]=2, model_header[7]=1, and best-effort post-exit deletion via
# GRPC.DELETE_CONVERSATION. Non-40 models (e.g. 4 Hydrogen) honor field 45 natively and stay on
# inner[68]=1 / model_header[7]=0.
TOOL_FLAG_REQUIRING_TEMP_CLEANUP = 40
MODEL_TOOL_FLAGS: dict[int, int] = {
    3: TOOL_FLAG_REQUIRING_TEMP_CLEANUP,
    8: TOOL_FLAG_REQUIRING_TEMP_CLEANUP,
}


class Field(IntEnum):
    """Field numbers inside Gemini's JSPB candidate rich-content arrays."""

    WEB_IMAGES = 1
    GENERATED_IMAGES = 7
    CITATIONS = 43
    VIDEO = 59
    MEDIA = 86


CARD_CONTENT_RE = re.compile(r"^https?://googleusercontent\.com/card_content/\d+")
# Placeholder links Gemini leaves in reply text where a rendered attachment belongs.
ARTIFACTS_RE = re.compile(r"https?://googleusercontent\.com/(?:\w+/)+\d+\n*")
MODEL_PREFIX_RE = re.compile(r"^gemini-(?:\d+(?:\.\d+)?-)?")
DEFAULT_METADATA = ["", "", "", None, None, None, None, None, None, ""]

MODEL_HEADER_KEY = "x-goog-ext-525001261-jspb"

DEFAULT_LANGUAGE = "en"
# Model discovery (GET_USER_STATUS) asks for English labels whatever the page language is; chat requests
# keep the page language so replies follow the account's language.
MODEL_DISCOVERY_LANGUAGE = "en"
# Localized model labels Google may still return outside English, mapped token by token to their English
# names so model names stay ASCII. Observed: zh-CN "自动" (mode 6) and "氦" (mode 1); the rest are their
# zh-TW / ja / ko spellings and the other element names of the same model family.
LOCALIZED_MODEL_LABELS: dict[str, str] = {
    "自动": "auto",
    "自動": "auto",
    "자동": "auto",
    "氢": "hydrogen",
    "氫": "hydrogen",
    "水素": "hydrogen",
    "수소": "hydrogen",
    "氦": "helium",
    "ヘリウム": "helium",
    "헬륨": "helium",
    "氖": "neon",
    "ネオン": "neon",
    "네온": "neon",
    "碳": "carbon",
    "炭素": "carbon",
    "탄소": "carbon",
}
# Retired model names (after MODEL_PREFIX_RE normalization) and the model mode that replaced them. A retired
# name resolves to the account's model serving that mode only when no discovered model matches it by name.
RETIRED_MODEL_MODES: dict[str, int] = {"hydrogen": 1}
# `gemini-mode<N>` (after MODEL_PREFIX_RE normalization: `mode<N>`) selects the account's model serving mode N;
# it is also the name of a model whose localized label has no known English name.
MODE_SELECTOR_RE = re.compile(r"mode(\d{1,4})")
DEFAULT_PUSH_ID = "feeds/mcudyrk2a4khkz"

COOKIE_1PSID = "__Secure-1PSID"
COOKIE_1PSIDTS = "__Secure-1PSIDTS"

# Gemini Flash Quota: Targeted at Gemini Flash & Flash Lite models
GEMINI_FLASH_QUOTA_PAYLOAD = "[[[1,11],[2,11],[6,11]]]"

# Gemini Advanced Quota: Targeted at Gemini Pro models & Extended Thinking level
GEMINI_ADVANCED_QUOTA_PAYLOAD = "[[[1,4],[6,6],[1,15]]]"


def build_model_header(
    model_id: str,
    capacity_tail: str | int,
    model_number: int,
    *,
    temporary: bool = False,
) -> dict[str, str]:
    """Builds the complete HTTP header dictionary required for model selection."""
    temp_flag = (
        MODEL_HEADER_TEMPORARY_FLAG_ISOLATED
        if temporary
        and MODEL_TOOL_FLAGS.get(model_number) == TOOL_FLAG_REQUIRING_TEMP_CLEANUP
        else MODEL_HEADER_TEMPORARY_FLAG_DEFAULT
    )
    return {
        MODEL_HEADER_KEY: f'[1,null,null,null,"{model_id}",null,null,{temp_flag},[4,5,6,8],null,null,{capacity_tail}, null,null,{model_number}]',
        "x-goog-ext-73010989-jspb": "[0]",
        "x-goog-ext-73010990-jspb": "[0,0,0]",
    }


class Endpoint(StrEnum):
    INIT = "https://gemini.google.com/app"
    GENERATE = "https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate"
    ROTATE_COOKIES = "https://accounts.google.com/RotateCookies"
    UPLOAD = "https://content-push.googleapis.com/upload"
    BATCH_EXEC = "https://gemini.google.com/_/BardChatUi/data/batchexecute"


class GRPC(StrEnum):
    """Google RPC ids used by gpool's vendored Gemini API client."""

    DELETE_CONVERSATION = "GzXR5e"
    GET_USER_STATUS = "otAQ7b"
    CHECK_GEMINI_QUOTA = "qpEbW"
    READ_USER_PREFERENCES = "ESY5D"
    GET_USAGE_INFO = "jSf9Qc"


# Header sets are built here rather than inline in `Headers` so that every enum
# member is a plain reference, keeping them recognizable as members to linters
_REFERER_HEADERS = {
    "Origin": "https://gemini.google.com",
    "Referer": "https://gemini.google.com/",
}
_SAME_DOMAIN_HEADERS = {
    "X-Same-Domain": "1",
}
_GEMINI_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
    **_REFERER_HEADERS,
}
_ROTATE_COOKIES_HEADERS = {
    "Content-Type": "application/json",
    "Origin": "https://accounts.google.com",
}
_UPLOAD_HEADERS = {
    "X-Tenant-Id": "bard-storage",
}
_BATCH_EXEC_HEADERS = {
    MODEL_HEADER_KEY: "[1,null,null,null,null,null,null,null,[4,5,6,8],null,null,null,null,null,null,null]",
    "x-goog-ext-73010989-jspb": "[0]",
}


class Headers(Enum):
    REFERER = _REFERER_HEADERS
    SAME_DOMAIN = _SAME_DOMAIN_HEADERS
    GEMINI = _GEMINI_HEADERS
    ROTATE_COOKIES = _ROTATE_COOKIES_HEADERS
    UPLOAD = _UPLOAD_HEADERS
    BATCH_EXEC = _BATCH_EXEC_HEADERS


class AccountStatus(IntEnum):
    """Numeric status codes returned by the GetUserStatus RPC and their descriptions."""

    description: str  # Second element of each member value, assigned in __new__

    AVAILABLE = 1000, "Account is authorized and has normal access."

    ACCESS_TEMPORARILY_UNAVAILABLE = (
        1014,
        "Access is restricted, possibly due to regional or temporary session issues.",
    )

    UNAUTHENTICATED = (
        1016,
        "Session is not authenticated or cookies have expired. Please check your cookies.",
    )

    ACCOUNT_REJECTED = (
        1021,
        "Account access is rejected. Please check your Google Account settings.",
    )

    ACCOUNT_UNTRUSTED = (
        1033,
        "Account did not pass safety or trust checks for some features.",
    )

    TOS_PENDING = (
        1040,
        "You need to accept the latest Terms of Service to continue.",
    )

    TOS_OUT_OF_DATE = (
        1042,
        "Terms of Service are out of date; please accept the new ones.",
    )

    ACCOUNT_REJECTED_BY_GUARDIAN = (
        1054,
        "Access is blocked by a parent or guardian.",
    )

    GUARDIAN_APPROVAL_REQUIRED = (
        1057,
        "Access requires parent or guardian approval.",
    )

    LOCATION_REJECTED = (
        1060,
        "Gemini is not currently supported in your country/region.",
    )

    def __new__(cls, value: int, description: str):
        obj = int.__new__(cls, value)
        obj._value_ = value
        obj.description = description
        return obj

    @classmethod
    def from_status_code(cls, status_code: int | None) -> "AccountStatus":
        """Map numeric account status codes to AccountStatus enum members."""
        if status_code is None or status_code == 1000:
            return cls.AVAILABLE

        try:
            return cls(status_code)
        except ValueError:
            return cls.ACCOUNT_REJECTED


class ErrorCode(IntEnum):
    """Known error codes returned from server."""

    TEMPORARY_ERROR_1013 = (
        1013  # Randomly raised when generating with certain models, but disappears soon after
    )
    USAGE_LIMIT_EXCEEDED = 1037
    MODEL_INCONSISTENT = 1050
    MODEL_HEADER_INVALID = 1052
    IP_TEMPORARILY_BLOCKED = 1060


def format_http_version(version_int: int) -> str:
    """Format the raw HTTP version integer from curl_cffi into a human-readable string."""
    try:
        return CurlHttpVersion(version_int).name
    except ValueError:
        return str(version_int)
