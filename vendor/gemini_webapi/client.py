# Modified 2026-12-09 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Enforced in-memory-only credentials and restricted SessionTransport, optional
# __Secure-1PSIDTS/extra_cookies/fixture_port, strict verification checks, and guaranteed cleanup on close.
# Modified 2026-12-10: incremental HTML unescaping, model_construct fast path, _parse_candidate short-circuits.
# Modified 2026-12-11: error_card detection; field 49=40 tool flag for 4 Neon/4 Carbon; temporary-chat memory
# isolation (inner[68]=2, model header [7]=1) and bounded async GzXR5e (DELETE_CONVERSATION) cleanup on exit;
# stream_diag exit reporting; Stage 2B thorough slimming; optional zero-disk pure-bytes images upload via
# upload_file_bytes into StreamGenerate req_file_data while keeping path-based files fail-closed.
# Modified 2026-12-12: Scoped inner[68]=2 and model_header[7]=1 strictly to field 49=40 (needs_temp_cleanup) temporary chats;
# catch curl_cffi.requests.exceptions.Timeout instead of unused ReadTimeout.
# Modified 2026-12-13: added generate_image (temporary chat, generated_images only, in-memory pinned-chain fetch via
# utils.image_fetch, then shielded bounded GzXR5e cleanup in finally for any returned cid) and the private
# _generate cleanup_sink/upload_settle_s options; existing chat calls keep their wire protocol and cleanup timing.
# Modified 2026-12-14: generate_image attaches the returned reply text to ImageGenerationError in memory only
# (never in its message) so the caller can record a sanitized reply category.
# Modified 2026-12-20: model discovery (GET_USER_STATUS) sends hl=MODEL_DISCOVERY_LANGUAGE while chat keeps the page
# language; a retired model name (RETIRED_MODEL_MODES) or gemini-mode<N> resolves to the model serving that mode as a last resort.
import asyncio
import builtins
import codecs
import contextlib
import random
import time
import uuid
from asyncio import Task
from collections.abc import AsyncGenerator, Iterator, Sequence
from datetime import UTC, datetime
from textwrap import shorten
from typing import Any

import orjson as json
from curl_cffi.requests import AsyncSession, BrowserTypeLiteral, Cookies, Response
from curl_cffi.requests.exceptions import Timeout

from .constants import (
    ARTIFACTS_RE,
    CARD_CONTENT_RE,
    COOKIE_1PSID,
    COOKIE_1PSIDTS,
    DEFAULT_LANGUAGE,
    DEFAULT_METADATA,
    DEFAULT_PUSH_ID,
    GEMINI_ADVANCED_QUOTA_PAYLOAD,
    GEMINI_FLASH_QUOTA_PAYLOAD,
    GRPC,
    MODEL_DISCOVERY_LANGUAGE,
    MODEL_HEADER_KEY,
    MODEL_HEADER_TEMPORARY_FLAG_DEFAULT,
    MODEL_HEADER_TEMPORARY_FLAG_INDEX,
    MODEL_HEADER_TEMPORARY_FLAG_ISOLATED,
    MODEL_PREFIX_RE,
    MODEL_TOOL_FLAGS,
    MODE_SELECTOR_RE,
    RETIRED_MODEL_MODES,
    STREAMING_FLAG_INDEX,
    TEMPORARY_CHAT_FLAG_INDEX,
    TEMPORARY_MEMORY_FLAG_DEFAULT,
    TEMPORARY_MEMORY_FLAG_INDEX,
    TEMPORARY_MEMORY_FLAG_ISOLATED,
    TOOL_FLAG_INDEX,
    TOOL_FLAG_REQUIRING_TEMP_CLEANUP,
    AccountStatus,
    Endpoint,
    ErrorCode,
    Field,
    Headers,
    format_http_version,
)
from .exceptions import (
    APIError,
    AuthError,
    GeminiError,
    ImageGenerationError,
    ModelInvalidError,
    ServerVerificationRequired,
    TemporarilyBlockedError,
    TimeoutError,
    UsageLimitExceededError,
)
from .types import (
    AvailableModel,
    Candidate,
    Citation,
    GeneratedImage,
    GeneratedMedia,
    GeneratedVideo,
    ModelOutput,
    RPCData,
    WebImage,
)
from .types.candidate import IncrementalHtmlUnescaper
from .utils import (
    StreamingFrameParser,
    extract_citations,
    extract_json_from_response,
    get_access_token,
    get_field,
    get_nested_value,
    logger,
    rotate_1psidts,
    upload_file_bytes,
)
from .utils.image_fetch import (
    DEFAULT_SIZE_SUFFIX,
    SIZE_SUFFIXES,
    ImageGenerationResult,
    fetch_generated_image,
)
from .utils.local_transport import check_response, check_stream_fragment

# How a generation stream ended, recorded in `stream_diag["stream_exit"]`.
STREAM_EXIT_CONTEXT = "context"  # the context token frame arrived after the completed answer
STREAM_EXIT_EOF = "eof"  # the server closed the stream
STREAM_EXIT_TAIL_TIMEOUT = "tail_timeout"  # the answer completed, then no frame arrived in time
# After a completed answer, stop at the first idle gap this long.
POST_COMPLETE_IDLE_S = 0.15
# Best-effort cleanup bounds for temporary chats whose field 49=40 overrides field 45 on the server.
TEMP_CLEANUP_TIMEOUT_S = 10.0
TEMP_CLEANUP_MAX_TASKS = 32

_IMAGE_MIME_EXTENSIONS: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def _default_image_filename(index: int, mime_type: str) -> str:
    ext = _IMAGE_MIME_EXTENSIONS.get(mime_type)
    if ext is None:
        raise ValueError(f"Unsupported upload MIME type: {mime_type!r}.")
    return f"image_{index}{ext}"


def is_error_card(candidate_data: Any) -> bool:
    """An error card: the reply slot holds a card link and slot 22 the notice the web app shows with a retry button."""
    if not isinstance(candidate_data, list) or len(candidate_data) <= 22:
        return False
    slot1 = candidate_data[1]
    link = slot1[0] if isinstance(slot1, list) and slot1 else None
    notice = candidate_data[22]
    return (
        isinstance(link, str)
        and CARD_CONTENT_RE.match(link) is not None
        and isinstance(notice, list)
        and bool(notice)
        and bool(notice[0])
    )


class GeminiClient:
    """Async requests client interface for gemini.google.com using operator-supplied in-memory cookies."""

    __slots__ = [
        "_cookies",
        "_lock",
        "_model_registry",
        "_quotas",
        "_reqid",
        "_running",
        "_sessionid",
        "_temp_cleanup_tasks",
        "_usage_info",
        "access_token",
        "account_status",
        "build_label",
        "client",
        "impersonate",
        "kwargs",
        "language",
        "proxy",
        "push_id",
        "session_id",
        "timeout",
        "verbose",
        "watchdog_timeout",
    ]

    def __init__(
        self,
        secure_1psid: str | None = None,
        secure_1psidts: str | None = None,
        proxy: str | None = None,
        **kwargs,
    ):
        self.proxy = proxy
        self.client: AsyncSession | None = None
        self.access_token: str | None = None
        self.build_label: str | None = None
        self.session_id: str | None = None
        self.language: str = DEFAULT_LANGUAGE
        self.push_id: str = DEFAULT_PUSH_ID
        self.account_status: AccountStatus = AccountStatus.AVAILABLE
        self.timeout: float = 450
        self.watchdog_timeout: float = 120  # seconds before declaring a zombie stream
        self.impersonate: BrowserTypeLiteral | None = None
        self.verbose: bool = False
        self._running: bool = False
        self._cookies = Cookies()
        self._sessionid = str(uuid.uuid4()).upper()
        self._reqid: int = random.randint(10000, 99999)
        self._model_registry: dict[str, AvailableModel] = {}
        self._lock = asyncio.Lock()
        self._quotas: dict[str, dict] = {}
        self._temp_cleanup_tasks: dict[str, Task] = {}
        self._usage_info: dict[str, Any] = {}
        self.kwargs = kwargs

        if secure_1psid:
            self._cookies.set(COOKIE_1PSID, secure_1psid, domain=".google.com", secure=True)
            if secure_1psidts:
                self._cookies.set(COOKIE_1PSIDTS, secure_1psidts, domain=".google.com", secure=True)

    @property
    def quotas(self) -> dict[str, dict]:
        """Get the current account quotas/limits (fallback to `usage_info`)."""
        return self._quotas

    @property
    def usage_info(self) -> dict[str, Any]:
        """Get the current compute-usage metrics from Gemini usage info."""
        return self._usage_info

    @property
    def _live_client(self) -> AsyncSession:
        """Returns the underlying http session, which only exists while the client is running."""
        if self.client is None:
            raise APIError(
                "Invalid request: client is not initialized. Call `GeminiClient.init()` first."
            )
        return self.client

    @property
    def cookies(self) -> Cookies:
        """Returns the cookies used for the current session."""
        return self.client.cookies if self.client else self._cookies

    @cookies.setter
    def cookies(self, value: Cookies | dict):
        """Set the cookies to use for the session."""
        if isinstance(value, Cookies):
            self._cookies.update(value)
        elif isinstance(value, dict):
            for k, v in value.items():
                self._cookies.set(k, v, domain=".google.com", secure=True)

        if self.client:
            self.client.cookies.update(self._cookies)

    async def init(
        self,
        timeout: float = 450,
        watchdog_timeout: float = 120,
        impersonate: BrowserTypeLiteral | None = None,
        verbose: bool = False,
    ) -> None:
        """Fetch SNlM0e access token and discover available models for the authenticated account."""
        async with self._lock:
            if self._running:
                return

            try:
                self.verbose = verbose
                self.watchdog_timeout = watchdog_timeout
                self.impersonate = impersonate
                init_session = await get_access_token(
                    base_cookies=self.cookies,
                    proxy=self.proxy,
                    verbose=self.verbose,
                    impersonate=impersonate,
                    verify=self.kwargs.get("verify", True),
                    fixture_port=self.kwargs.get("fixture_port"),
                    extra_cookies=self.kwargs.get("extra_cookies"),
                )

                init_session.client.timeout = timeout
                self.client = init_session.client
                self._cookies.update(self.client.cookies)
                self.access_token = init_session.access_token
                self.build_label = init_session.build_label
                self.session_id = init_session.session_id
                self.language = init_session.language or DEFAULT_LANGUAGE
                self.push_id = init_session.push_id or DEFAULT_PUSH_ID
                self._running = True
                self._sessionid = str(uuid.uuid4()).upper()
                self._reqid = random.randint(10000, 99999)
                self.timeout = timeout

                await self._init_rpc()

                logger.success("Gemini client initialized successfully.")
            except Exception:
                self._running = False
                await self.close()
                raise

    async def close(self) -> None:
        """Close the client, drain pending temporary-chat cleanup tasks, and clear in-memory credentials."""
        self._running = False

        current_task = asyncio.current_task()
        cleanup_tasks = list(self._temp_cleanup_tasks.values())
        self._temp_cleanup_tasks.clear()
        pending_cleanup: list[Task] = []
        for task in cleanup_tasks:
            if task is not current_task and not task.done():
                task.cancel()
                pending_cleanup.append(task)

        client, self.client = self.client, None
        self._cookies.clear()
        self.access_token = None
        self.session_id = None
        try:
            if pending_cleanup:
                await asyncio.gather(*pending_cleanup, return_exceptions=True)
        finally:
            if client:
                client.cookies.clear()
                extra = getattr(client, "_extra_cookies", None)
                if isinstance(extra, dict):
                    extra.clear()
                await client.close()

    def _on_temp_cleanup_done(self, cid: str, task: Task) -> None:
        if self._temp_cleanup_tasks.get(cid) is task:
            self._temp_cleanup_tasks.pop(cid, None)
        if not task.cancelled():
            with contextlib.suppress(Exception):
                task.exception()

    async def _delete_temporary_chat(self, cid: str) -> None:
        if not self._running or self.client is None or not self.access_token:
            return
        try:
            await asyncio.wait_for(
                self._batch_execute(
                    [
                        RPCData(
                            rpcid=GRPC.DELETE_CONVERSATION,
                            payload=json.dumps([cid]).decode("utf-8"),
                        ),
                    ],
                ),
                timeout=TEMP_CLEANUP_TIMEOUT_S,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.verbose:
                logger.debug(f"Best-effort temporary chat cleanup failed for {cid!r}: {exc}")

    def _schedule_temporary_chat_cleanup(self, cid: str) -> Task | None:
        if not isinstance(cid, str) or not cid.strip():
            return None
        if not self._running or self.client is None or not self.access_token:
            return None
        if cid in self._temp_cleanup_tasks:
            return None
        if len(self._temp_cleanup_tasks) >= max(0, TEMP_CLEANUP_MAX_TASKS):
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        if loop.is_closed():
            return None
        task = loop.create_task(self._delete_temporary_chat(cid))
        self._temp_cleanup_tasks[cid] = task
        task.add_done_callback(
            lambda done_task, _cid=cid: self._on_temp_cleanup_done(_cid, done_task)
        )
        return task

    async def rotate_cookies(self) -> None:
        await rotate_1psidts(self._live_client)

    def _parse_rpc_results(self, response_text: str, target_id: str) -> Iterator[Any]:
        """Extract parts from a batch response and yield only those matching the target RPC ID."""
        try:
            response_json = extract_json_from_response(response_text)
            for part in response_json:
                if get_nested_value(part, [1]) != target_id:
                    continue

                reject_code = get_nested_value(part, [5, 0])
                if reject_code == 7:
                    self.account_status = AccountStatus.UNAUTHENTICATED
                    logger.warning(
                        f"RPC request {target_id} failed: Permission denied or unauthenticated."
                    )
                    break

                part_body_str = get_nested_value(part, [2])
                if not part_body_str:
                    continue

                try:
                    yield json.loads(part_body_str)
                except (json.JSONDecodeError, TypeError):
                    continue
        except Exception as e:
            if self.verbose:
                logger.debug(f"Failed to extract JSON from response: {e}")

    async def _init_rpc(self) -> None:
        """Send initial RPC calls to set up the session."""
        await self._fetch_user_status()

    async def _fetch_user_status(self) -> None:
        """Fetch user status and parse available models dynamically from the Gemini API."""
        response = await self._batch_execute(
            [
                RPCData(
                    rpcid=GRPC.GET_USER_STATUS,
                    payload="[]",
                )
            ],
            language=MODEL_DISCOVERY_LANGUAGE,
        )

        for part_body in self._parse_rpc_results(response.text, GRPC.GET_USER_STATUS):
            status_code = get_nested_value(part_body, [14])
            self.account_status = AccountStatus.from_status_code(status_code)

            if self.account_status == AccountStatus.UNAUTHENTICATED:
                raise AuthError("The Google session has expired.")
            if self.account_status != AccountStatus.AVAILABLE:
                raise ServerVerificationRequired("Google denied account access or requires verification.")

            models_list = get_nested_value(part_body, [15])
            if isinstance(models_list, list):
                tier_flags = get_nested_value(part_body, [16], [])
                tier_flags = tier_flags if isinstance(tier_flags, list) else []
                capability_flags = get_nested_value(part_body, [17], [])
                capability_flags = capability_flags if isinstance(capability_flags, list) else []
                capacity, capacity_field = AvailableModel.compute_capacity(
                    tier_flags, capability_flags
                )
                policy = AvailableModel.parse_policy(part_body)

                for model_data in models_list:
                    if isinstance(model_data, list) and (
                        model := AvailableModel.from_rpc(
                            model_data,
                            capacity=capacity,
                            capacity_field=capacity_field,
                            policy=policy,
                        )
                    ):
                        self._model_registry[model.model_id] = model

                if self._model_registry:
                    return
            raise AuthError("Authenticated model discovery failed.")
        raise AuthError("Google did not confirm an authenticated account.")

    async def _fetch_quota(
        self,
        flash: bool = False,
        advanced: bool = False,
    ) -> None:
        """Fetch fallback quota limits for Gemini Flash and/or Pro models."""
        if not self._check_account_status():
            return

        if not any([flash, advanced]):
            flash = True
            advanced = True
        to_fetch: list[tuple[str, str]] = []
        if flash:
            to_fetch.append((GEMINI_FLASH_QUOTA_PAYLOAD, "Flash"))
        if advanced:
            to_fetch.append((GEMINI_ADVANCED_QUOTA_PAYLOAD, "Pro"))

        for payload_str, category in to_fetch:
            try:
                response = await self._batch_execute(
                    [
                        RPCData(
                            rpcid=GRPC.CHECK_GEMINI_QUOTA,
                            payload=payload_str,
                        )
                    ]
                )

                for part_body in self._parse_rpc_results(response.text, GRPC.CHECK_GEMINI_QUOTA):
                    quota_items = get_nested_value(part_body, [0])

                    if not isinstance(quota_items, list):
                        continue

                    for item in quota_items:
                        quota_id_list = get_nested_value(item, [0], [])
                        action_id = get_nested_value(item, [0, 1])
                        usage_level = get_nested_value(item, [2])
                        reset_ts = get_nested_value(item, [3, 0])
                        total = get_nested_value(item, [4])
                        remaining = get_nested_value(item, [5])

                        quota_id = "-".join(map(str, quota_id_list))

                        action_labels = {
                            4: "Gemini Pro",
                            11: "Gemini Flash",
                            15: "Gemini Flash Thinking",
                        }
                        label = action_labels.get(action_id, f"Gemini {category}")
                        display_target = f"{label} [{quota_id}]"

                        quota_data = {
                            "usage_percentage": usage_level,
                            "reset_time": reset_ts,
                            "total": total,
                            "remaining": remaining,
                            "action_id": action_id,
                            "label": display_target,
                            "window": self._resolve_usage_window(reset_ts),
                        }

                        self._quotas[quota_id] = quota_data

                        if isinstance(usage_level, (int, float)):
                            reset_str = ""
                            if reset_ts:
                                try:
                                    reset_dt = datetime.fromtimestamp(reset_ts, tz=UTC).astimezone()
                                    reset_str = (
                                        f" (Resets: {reset_dt.strftime('%Y-%m-%d %H:%M:%S %Z')})"
                                    )
                                except (ValueError, OSError, OverflowError):
                                    reset_str = f" (Resets at timestamp: {reset_ts})"

                            quota_display = (
                                "Unlimited"
                                if (total == 0 and remaining == 0)
                                else f"{remaining}/{total} credits remaining"
                            )
                            logger.info(
                                f"Account quota updated: {display_target} - {quota_display}{reset_str}"
                            )

                            if usage_percentage := usage_level:
                                if usage_percentage >= 100:
                                    logger.error(
                                        f"Account quota EXHAUSTED for {display_target}: {quota_display}.{reset_str}"
                                    )
                                elif usage_percentage >= 90:
                                    logger.warning(
                                        f"Account quota critical: Usage is at {usage_percentage:.1f}% for {display_target} ({quota_display}).{reset_str}"
                                    )
                                elif usage_percentage >= 75:
                                    logger.warning(
                                        f"Account quota warning: Usage is at {usage_percentage:.1f}% for {display_target} ({quota_display}).{reset_str}"
                                    )

            except Exception as e:
                logger.error(
                    f"Failed to fetch quota for payload {shorten(payload_str, width=60)}: {e}"
                )
                continue

    async def _fetch_usage_info(self) -> None:
        """Fetch compute-based usage limits shown in Gemini's usage limits window."""
        if not self._check_account_status():
            return

        response = await self._batch_execute(
            [
                RPCData(
                    rpcid=GRPC.GET_USAGE_INFO,
                    payload="[]",
                )
            ],
            source_path="/usage",
        )

        usage_info: dict[str, Any] = {}
        tier_labels = {
            1: "FREE",
            2: "PRO",
            3: "ULTRA",
            4: "PLUS",
            6: "ULTRA",
        }
        metric_windows = {
            1: ("current_5h", "5h"),
            2: ("weekly", "weekly"),
        }

        for part_body in self._parse_rpc_results(response.text, GRPC.GET_USAGE_INFO):
            tier_id = get_nested_value(part_body, [0])
            usage_items = get_nested_value(part_body, [1], [])
            use_overage_ai_credits = get_nested_value(part_body, [2])

            usage_info = {
                "tier": {
                    "id": tier_id,
                    "label": tier_labels.get(tier_id),
                },
                "use_overage_ai_credits": use_overage_ai_credits,
                "current_5h": None,
                "weekly": None,
            }

            if not isinstance(usage_items, list):
                continue

            for item in usage_items:
                remaining = get_nested_value(item, [0])
                metric_type = get_nested_value(item, [2])
                usage_level = get_nested_value(item, [1])
                reset_ts = get_nested_value(item, [3, 0, 0])
                reset_at = None
                if reset_ts:
                    reset_at = datetime.fromtimestamp(reset_ts, tz=UTC).astimezone().isoformat()

                if metric_type == 3:
                    usage_info["ai_credits_remaining"] = remaining
                    continue

                metric_label, window = metric_windows.get(
                    metric_type, (f"type_{metric_type}", "unknown")
                )
                usage_percentage = (
                    round(usage_level * 100) if isinstance(usage_level, (int, float)) else None
                )
                metric_info = {
                    "type": metric_type,
                    "window": window,
                    "remaining_credits": remaining,
                    "usage_level": usage_level,
                    "usage_percentage": usage_percentage,
                    "reset_at": reset_at,
                }
                usage_info[metric_label] = metric_info

        self._usage_info = usage_info
        self._quotas["usage_info"] = usage_info

        if self.verbose and usage_info:
            logger.info(f"Usage info updated: {usage_info}")

    async def _sync_activity(self) -> None:
        """Sync user activity status and maintain session heartbeat."""
        if not self._check_account_status():
            return

        await self._batch_execute(
            [
                RPCData(
                    rpcid=GRPC.READ_USER_PREFERENCES,
                    payload='[[["bard_activity_enabled"]]]',
                )
            ]
        )

    def list_models(self) -> list[AvailableModel] | None:
        """List all available models discovered for the current account."""
        return list(self._model_registry.values()) if self._model_registry else None

    def resolve_model(self, name: str) -> AvailableModel:
        """Resolve a model name, alias, display name or hex id against this client's registry."""
        return self._resolve_model_by_name(name)

    def _resolve_model_by_name(self, name: str) -> AvailableModel:
        """Resolve a model name against the models this account discovered."""
        if name in self._model_registry:
            return self._model_registry[name]

        target = name.lower().strip()

        # 1st priority: Exact match on model_id, model_name, or display_name
        for m in self._model_registry.values():
            if (
                m.model_name.lower() == target
                or m.display_name.lower() == target
                or m.model_id.lower() == target
            ):
                return m

        # 2nd priority: Alias match
        for m in self._model_registry.values():
            if target in m.aliases:
                return m

        # 3rd priority: Version-agnostic normalized match against dynamic registry
        norm_target = MODEL_PREFIX_RE.sub("", target).replace("_", "-")
        for m in self._model_registry.values():
            norm_model = MODEL_PREFIX_RE.sub("", m.model_name.lower()).replace("_", "-")
            if norm_target == norm_model or norm_target in norm_model.split("-"):
                return m

        # 4th priority: a retired model name or `mode<N>` resolves to the model serving that mode
        mode = RETIRED_MODEL_MODES.get(norm_target)
        if mode is None and (selector := MODE_SELECTOR_RE.fullmatch(norm_target)):
            mode = int(selector.group(1))
        if mode is not None:
            same_mode = [m for m in self._model_registry.values() if m.model_number == mode]
            if same_mode:
                return next((m for m in same_mode if m.is_available), same_mode[0])

        available_names = [m.model_name for m in self._model_registry.values()]
        raise ValueError(
            f"Unknown model name: '{name}'. Available registered models: "
            f"{', '.join(available_names) if available_names else 'None (call client.init() first)'}"
        )

    def _resolve_usage_window(self, reset_ts: int | float | None) -> str | None:
        """Name the usage window a quota bucket is reporting by matching its reset timestamp."""
        if not reset_ts:
            return None

        for window in ("current_5h", "weekly"):
            metric = self._usage_info.get(window)
            if not isinstance(metric, dict) or not (reset_at := metric.get("reset_at")):
                continue

            with contextlib.suppress(ValueError, TypeError):
                if abs(datetime.fromisoformat(reset_at).timestamp() - reset_ts) <= 60:
                    return window

        return None

    def _check_account_status(self, raise_error: bool = False) -> bool:
        """Return whether the account is AVAILABLE, optionally raising GeminiError."""
        is_available = self.account_status == AccountStatus.AVAILABLE
        if not is_available and raise_error:
            raise GeminiError(
                f"Permission denied. Account status: {self.account_status.name} - {self.account_status.description}"
            )
        return is_available

    async def generate_content(
        self,
        prompt: str,
        files: Any = None,
        model: AvailableModel | str | dict | None = None,
        gem: Any = None,
        temporary: bool = False,
        deep_research: bool = False,
        extended_thinking: bool = False,
        stream_diag: dict[str, Any] | None = None,
        images: Sequence[tuple[bytes, str] | tuple[bytes, str, str]] | None = None,
    ) -> ModelOutput:
        """Generate content for a single stateless prompt with optional in-memory images."""
        if files or gem or deep_research:
            raise PermissionError("This build only accepts plain-text generation.")

        output = None
        async with contextlib.aclosing(
            self._generate(
                prompt=prompt,
                model=model,
                temporary=temporary,
                extended_thinking=extended_thinking,
                stream_diag=stream_diag,
                images=images,
            )
        ) as gen:
            async for chunk in gen:
                output = chunk

        if output is None:
            raise GeminiError("Failed to generate contents. No output data found in response.")

        return output

    async def generate_content_stream(
        self,
        prompt: str,
        files: Any = None,
        model: AvailableModel | str | dict | None = None,
        gem: Any = None,
        temporary: bool = False,
        deep_research: bool = False,
        extended_thinking: bool = False,
        stream_diag: dict[str, Any] | None = None,
        images: Sequence[tuple[bytes, str] | tuple[bytes, str, str]] | None = None,
    ) -> AsyncGenerator[ModelOutput, None]:
        """Generate content in streaming mode, yielding cumulative ModelOutput frames."""
        if files or gem or deep_research:
            raise PermissionError("This build only accepts plain-text generation.")

        async with contextlib.aclosing(
            self._generate(
                prompt=prompt,
                model=model,
                temporary=temporary,
                extended_thinking=extended_thinking,
                stream_diag=stream_diag,
                images=images,
            )
        ) as gen:
            async for output in gen:
                yield output

    async def generate_image(
        self,
        prompt: str,
        model: AvailableModel | str | dict | None = None,
        images: Sequence[tuple[bytes, str] | tuple[bytes, str, str]] | None = None,
        *,
        size_suffix: str = DEFAULT_SIZE_SUFFIX,
        upload_settle_s: float = 0.0,
        stream_diag: dict[str, Any] | None = None,
    ) -> ImageGenerationResult:
        """Generate one image in a temporary chat, fetch its bytes into memory, then delete the chat."""
        if size_suffix not in SIZE_SUFFIXES:
            raise ValueError("Unsupported image size suffix.")
        cleanup: dict[str, str] = {}
        try:
            output = None
            async with contextlib.aclosing(
                self._generate(
                    prompt=prompt,
                    model=model,
                    temporary=True,
                    stream_diag=stream_diag,
                    images=images,
                    upload_settle_s=upload_settle_s,
                    cleanup_sink=cleanup,
                )
            ) as gen:
                async for chunk in gen:
                    output = chunk
            if output is None or not output.candidates:
                raise GeminiError("Failed to generate contents. No output data found in response.")
            candidate = output.candidates[output.chosen]
            generated = [img for img in (candidate.generated_images or []) if isinstance(img, GeneratedImage)]
            if not generated:
                err = ImageGenerationError("Gemini returned no generated image.")
                # In-memory only, for the caller's sanitized reply category; never part of the message.
                err.reply_text = candidate.text or ""
                raise err
            fetched = await fetch_generated_image(
                generated[0].url,
                transport=self._live_client,
                source_cookies=self.cookies,
                size_suffix=size_suffix,
            )
            return ImageGenerationResult(image=fetched, text=candidate.text or "")
        finally:
            cid = cleanup.get("cid")
            if cid:
                await self._delete_temporary_chat_shielded(cid)

    async def _delete_temporary_chat_shielded(self, cid: str) -> None:
        """Delete a temporary chat after its image was fetched; cancellation of the caller never stops it."""
        if not self._running or self.client is None or not self.access_token:
            return
        task = asyncio.ensure_future(self._delete_temporary_chat(cid))
        key = f"image:{cid}"
        self._temp_cleanup_tasks[key] = task
        task.add_done_callback(lambda done_task, _key=key: self._on_temp_cleanup_done(_key, done_task))
        await asyncio.shield(task)

    async def _generate(
        self,
        prompt: str,
        model: AvailableModel | str | dict | None = None,
        temporary: bool = False,
        extended_thinking: bool = False,
        stream_diag: dict[str, Any] | None = None,
        images: Sequence[tuple[bytes, str] | tuple[bytes, str, str]] | None = None,
        *,
        upload_settle_s: float = 0.0,
        cleanup_sink: dict[str, str] | None = None,
    ) -> AsyncGenerator[ModelOutput, None]:
        """Send a StreamGenerate request and yield incrementally parsed ModelOutput frames.

        ``cleanup_sink`` (image generation only) hands the returned cid to the caller instead of scheduling the
        49=40 cleanup on exit, so the caller deletes the chat only after it has fetched the image bytes.
        """
        if not self.access_token or not self._check_account_status():
            raise AuthError("There is no authenticated Google session.")
        assert prompt, "Prompt cannot be empty."

        selected: AvailableModel | None
        if model is None or isinstance(model, AvailableModel):
            selected = model
        elif isinstance(model, str):
            selected = self._resolve_model_by_name(model)
        elif isinstance(model, dict):
            selected = AvailableModel.from_dict(model)
        else:
            raise TypeError(
                f"'model' must be an `AvailableModel`, string, dictionary or None; "
                f"got `{type(model).__name__}`"
            )

        model_label = selected.model_name if selected else "the default model"

        if selected is not None and not selected.is_available:
            raise GeminiError(
                f"{model_label} is not available for use. Account status: {self.account_status.name} - {self.account_status.description}"
            )

        req_file_data: list[list[Any]] | None = None
        if images:
            if isinstance(images, (str, bytes, bytearray)):
                raise TypeError("'images' must be a sequence of (bytes, mime_type) tuples.")
            transport = self._live_client
            upload_proxy = self.proxy if self.proxy is not None else getattr(transport, "local_proxy", None)
            upload_push_id = self.push_id or DEFAULT_PUSH_ID
            uploaded: list[list[Any]] = []
            for idx, item in enumerate(images, start=1):
                if not isinstance(item, tuple) or len(item) not in (2, 3):
                    raise TypeError(
                        "Each image entry must be (data, mime_type) or (data, mime_type, filename)."
                    )
                if len(item) == 2:
                    img_bytes, img_mime = item
                    img_name = _default_image_filename(idx, img_mime)
                else:
                    img_bytes, img_mime, img_name = item
                uri = await upload_file_bytes(
                    img_bytes,
                    img_mime,
                    img_name,
                    transport=transport,
                    push_id=upload_push_id,
                    proxy=upload_proxy,
                )
                uploaded.append([[uri], img_name])
            if uploaded:
                req_file_data = uploaded
                if upload_settle_s > 0:
                    await asyncio.sleep(upload_settle_s)

        _reqid = self._reqid
        self._reqid += 100000

        if stream_diag is not None:
            stream_diag["stream_exit"] = ""

        message_content = [prompt, 0, None, req_file_data, None, None, 0]

        params: dict[str, Any] = {"hl": self.language, "_reqid": _reqid, "rt": "c"}
        if self.build_label:
            params["bl"] = self.build_label
        if self.session_id:
            params["f.sid"] = self.session_id

        needs_temp_cleanup = False
        cleanup_cid = ""
        try:
            inner_req_list: list[Any] = [None] * 81
            inner_req_list[0] = message_content
            inner_req_list[1] = [self.language]
            inner_req_list[2] = DEFAULT_METADATA
            inner_req_list[6] = [1]
            inner_req_list[STREAMING_FLAG_INDEX] = 1
            inner_req_list[10] = 1
            inner_req_list[11] = 0
            inner_req_list[17] = [[0]]
            inner_req_list[18] = 0
            inner_req_list[27] = 1
            inner_req_list[30] = [4]
            inner_req_list[41] = [1]
            if temporary:
                inner_req_list[TEMPORARY_CHAT_FLAG_INDEX] = 1
            inner_req_list[53] = 0
            inner_req_list[61] = []
            inner_req_list[79] = 1
            inner_req_list[80] = 2 if extended_thinking else 1

            uuid_val = str(uuid.uuid4()).upper()
            inner_req_list[59] = uuid_val

            model_headers = selected.model_header.copy() if selected else {}
            model_header: Any = None
            if MODEL_HEADER_KEY in model_headers:
                model_header = json.loads(model_headers[MODEL_HEADER_KEY])
                model_number = model_header[-1] if model_header else None
                if isinstance(model_number, int):
                    inner_req_list[79] = model_number

            inner_req_list[TOOL_FLAG_INDEX] = MODEL_TOOL_FLAGS.get(inner_req_list[79])

            needs_temp_cleanup = bool(
                temporary
                and inner_req_list[TOOL_FLAG_INDEX] == TOOL_FLAG_REQUIRING_TEMP_CLEANUP
            )
            inner_req_list[TEMPORARY_MEMORY_FLAG_INDEX] = (
                TEMPORARY_MEMORY_FLAG_ISOLATED
                if needs_temp_cleanup
                else TEMPORARY_MEMORY_FLAG_DEFAULT
            )
            if MODEL_HEADER_KEY in model_headers:
                if (
                    isinstance(model_header, list)
                    and len(model_header) > MODEL_HEADER_TEMPORARY_FLAG_INDEX
                ):
                    model_header[MODEL_HEADER_TEMPORARY_FLAG_INDEX] = (
                        MODEL_HEADER_TEMPORARY_FLAG_ISOLATED
                        if needs_temp_cleanup
                        else MODEL_HEADER_TEMPORARY_FLAG_DEFAULT
                    )
                model_header.append(2 if extended_thinking else 1)
                model_header.append(self._sessionid)
                model_headers[MODEL_HEADER_KEY] = json.dumps(model_header).decode("utf-8")

            request_headers = {
                **Headers.GEMINI.value,
                **model_headers,
                "x-goog-ext-525005358-jspb": f'["{uuid_val}",1]',
                **Headers.SAME_DOMAIN.value,
            }

            request_data = {
                "at": self.access_token,
                "f.req": json.dumps(
                    [
                        None,
                        json.dumps(inner_req_list).decode("utf-8"),
                    ]
                ).decode("utf-8"),
            }

            async with self._live_client.stream(
                "POST",
                Endpoint.GENERATE,
                params=params,
                headers=request_headers,
                data=request_data,
            ) as response:
                if self.verbose:
                    logger.debug(
                        f"HTTP Request: POST {Endpoint.GENERATE} [{response.status_code}] (HTTP/{format_http_version(response.http_version)})"
                    )
                check_response(response, stream=True)

                stream_parser = StreamingFrameParser()
                _raw_response_parts = []
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                text_unescapers: dict[str, IncrementalHtmlUnescaper] = {}
                thought_unescapers: dict[str, IncrementalHtmlUnescaper] = {}

                last_progress_time: float = time.time()

                is_thinking = False
                is_queueing = False
                has_candidates = False
                is_completed = False
                is_final_chunk = False
                cid = ""
                rid = ""

                async def _process_parts(
                    parts: list[Any],
                ) -> AsyncGenerator[ModelOutput, None]:
                    nonlocal \
                        is_thinking, \
                        is_queueing, \
                        has_candidates, \
                        is_completed, \
                        is_final_chunk, \
                        cid, \
                        rid, \
                        cleanup_cid
                    for part in parts:
                        error_code = get_nested_value(part, [5, 2, 0, 1, 0])
                        if error_code:
                            match error_code:
                                case ErrorCode.USAGE_LIMIT_EXCEEDED:
                                    raise UsageLimitExceededError(
                                        f"Usage limit exceeded for model '{model_label}'. "
                                        "You can switch to a different model (e.g., Gemini Flash), "
                                        "or check your account limits on gemini.google.com."
                                    )
                                case ErrorCode.MODEL_INCONSISTENT:
                                    raise ModelInvalidError(
                                        "The specified model is inconsistent with the conversation history."
                                    )
                                case ErrorCode.MODEL_HEADER_INVALID:
                                    raise ModelInvalidError(
                                        f"The model '{model_label}' is currently unavailable or the request structure is outdated."
                                    )
                                case ErrorCode.IP_TEMPORARILY_BLOCKED:
                                    raise TemporarilyBlockedError(
                                        "Your IP address has been temporarily flagged or blocked by Google. "
                                        "Please try using a proxy, a different network, or wait for a while before retrying."
                                    )
                                case 1016:
                                    raise AuthError("The Google session has expired.")
                                case 1021 | 1033 | 1040 | 1042 | 1054 | 1057:
                                    raise ServerVerificationRequired("Google requires verification or denied access.")
                                case ErrorCode.TEMPORARY_ERROR_1013:
                                    raise APIError(
                                        "Gemini encountered a temporary error (1013).",
                                        error_code=int(error_code),
                                    )
                                case _:
                                    raise APIError(
                                        f"Failed to generate contents (stream). Unknown API error code: {error_code}. "
                                        "This might be a temporary Google service issue.",
                                        error_code=error_code if type(error_code) is int else None,
                                    )

                        status = get_nested_value(part, [5])
                        if isinstance(status, list) and status and not is_thinking:
                            is_queueing = True
                            if not has_candidates:
                                logger.debug("Model is in a waiting state (queueing)...")

                        inner_json_str = get_nested_value(part, [2])
                        if inner_json_str:
                            try:
                                part_json = json.loads(inner_json_str)
                                m_data = get_nested_value(part_json, [1])
                                if m_data:
                                    _new_cid = get_nested_value(m_data, [0])
                                    _new_rid = get_nested_value(m_data, [1])
                                    if _new_cid:
                                        cid = _new_cid
                                        if isinstance(_new_cid, str) and _new_cid.strip():
                                            cleanup_cid = _new_cid
                                    if _new_rid:
                                        rid = _new_rid

                                tool_name = get_nested_value(part_json, [6, 1, 0])
                                if tool_name == "data_analysis_tool":
                                    is_thinking = True
                                    is_queueing = False
                                    if not has_candidates:
                                        logger.debug("Model is active (thinking/analyzing)...")

                                context_str = get_nested_value(part_json, [25])
                                if isinstance(context_str, str):
                                    is_final_chunk = True
                                    is_thinking = False
                                    is_queueing = False

                                candidates_list = get_nested_value(part_json, [4], [])
                                if candidates_list:
                                    output_candidates = []
                                    for candidate_data in candidates_list:
                                        rcid = get_nested_value(candidate_data, [0])
                                        if not rcid:
                                            continue

                                        (
                                            text,
                                            thoughts,
                                            web_images,
                                            generated_images,
                                            generated_videos,
                                            generated_media,
                                            citations,
                                        ) = self._parse_candidate(
                                            candidate_data, cid, rid, rcid
                                        )

                                        indicator = get_nested_value(candidate_data, [8, 0])
                                        is_completed = indicator == 2

                                        if (
                                            text
                                            or thoughts
                                            or web_images
                                            or generated_images
                                            or generated_videos
                                            or generated_media
                                        ):
                                            has_candidates = True

                                        t_unesc = text_unescapers.get(rcid)
                                        if t_unesc is None:
                                            t_unesc = IncrementalHtmlUnescaper()
                                            text_unescapers[rcid] = t_unesc
                                        decoded_text = t_unesc.feed(text)

                                        if thoughts:
                                            th_unesc = thought_unescapers.get(rcid)
                                            if th_unesc is None:
                                                th_unesc = IncrementalHtmlUnescaper()
                                                thought_unescapers[rcid] = th_unesc
                                            decoded_thoughts: str | None = th_unesc.feed(thoughts) or None
                                        else:
                                            decoded_thoughts = None

                                        output_candidates.append(
                                            Candidate.model_construct(
                                                rcid=rcid,
                                                text=decoded_text,
                                                thoughts=decoded_thoughts,
                                                web_images=web_images,
                                                generated_images=generated_images,
                                                generated_videos=generated_videos,
                                                generated_media=generated_media,
                                                citations=citations,
                                                error_card=is_error_card(candidate_data),
                                            )
                                        )

                                    if output_candidates:
                                        is_thinking = False
                                        is_queueing = False
                                        yield ModelOutput.model_construct(
                                            metadata=[cid, rid],
                                            candidates=output_candidates,
                                            chosen=0,
                                        )
                            except json.JSONDecodeError:
                                continue

                chunk_iterator = response.aiter_content().__aiter__()
                stream_exit = ""
                while True:
                    post_complete = (
                        is_completed
                        and not is_thinking
                        and not is_queueing
                        and stream_parser.expected_units is None
                    )
                    if post_complete and is_final_chunk:
                        stream_exit = STREAM_EXIT_CONTEXT
                        break
                    stall_threshold = (
                        self.timeout
                        if (is_thinking or is_queueing)
                        else min(self.timeout, self.watchdog_timeout)
                    )
                    wait_timeout = POST_COMPLETE_IDLE_S if post_complete else stall_threshold + 5
                    try:
                        chunk = await asyncio.wait_for(
                            chunk_iterator.__anext__(), timeout=wait_timeout
                        )
                    except StopAsyncIteration:
                        stream_exit = STREAM_EXIT_EOF
                        break
                    except builtins.TimeoutError:
                        if post_complete:
                            stream_exit = STREAM_EXIT_TAIL_TIMEOUT
                            break
                        raise TimeoutError("Google stream stalled.") from None

                    decoded_chunk = decoder.decode(chunk, final=False)
                    if self.verbose:
                        _raw_response_parts.append(decoded_chunk)
                    check_stream_fragment(decoded_chunk)
                    if stream_parser.expected_units is None:
                        head = stream_parser.peek_remaining(512)
                        if head and head.lstrip().startswith("<"):
                            check_stream_fragment(head + decoded_chunk[:512])
                    parsed_parts = stream_parser.feed(decoded_chunk)

                    got_update = False
                    async for out in _process_parts(parsed_parts):
                        yield out
                        got_update = True

                    if got_update:
                        last_progress_time = time.time()
                    else:
                        stall_threshold = (
                            self.timeout
                            if (is_thinking or is_queueing)
                            else min(self.timeout, self.watchdog_timeout)
                        )
                        if (time.time() - last_progress_time) > stall_threshold:
                            raise TimeoutError("Google stream stalled.")

                final_decoded = decoder.decode(b"", final=True)
                if self.verbose:
                    _raw_response_parts.append(final_decoded)
                parsed_parts = stream_parser.feed(final_decoded)
                parsed_parts.extend(stream_parser.flush())
                async for out in _process_parts(parsed_parts):
                    yield out

                if stream_diag is not None:
                    stream_diag["stream_exit"] = stream_exit

                if not is_completed or is_thinking or is_queueing:
                    raise APIError("The Google stream ended before completion.")

                if self.verbose:
                    _raw_response = "".join(_raw_response_parts)
                    debug_parser = StreamingFrameParser()
                    _parsed_full = debug_parser.feed(_raw_response)
                    _parsed_full.extend(debug_parser.flush())
                    logger.debug(
                        f"Full raw response received (parsed into {len(_parsed_full)} parts)"
                    )

        except Timeout:
            raise TimeoutError(
                "The request timed out while waiting for Gemini to respond. "
                "Try increasing the 'timeout' value when initializing GeminiClient."
            ) from None
        except (AuthError, GeminiError, APIError):
            raise
        except Exception:
            raise APIError("Google response parsing failed.") from None
        finally:
            if cleanup_sink is not None:
                if cleanup_cid:
                    cleanup_sink["cid"] = cleanup_cid
            elif needs_temp_cleanup and cleanup_cid:
                self._schedule_temporary_chat_cleanup(cleanup_cid)

    def _parse_candidate(
        self, candidate_data: list[Any], cid: str, rid: str, rcid: str
    ) -> tuple[
        str,
        str,
        list[WebImage],
        list[GeneratedImage],
        list[GeneratedVideo],
        list[GeneratedMedia],
        list[Citation],
    ]:
        """Parse individual candidate data from the Gemini response."""
        c_len = len(candidate_data) if isinstance(candidate_data, list) else 0
        slot1 = candidate_data[1] if c_len > 1 else None
        text = slot1[0] if isinstance(slot1, list) and slot1 and slot1[0] is not None else ""
        if text and text.startswith("http") and CARD_CONTENT_RE.match(text):
            slot22 = candidate_data[22] if c_len > 22 else None
            if isinstance(slot22, list) and slot22 and slot22[0]:
                text = slot22[0]

        if text and "googleusercontent.com" in text:
            text = ARTIFACTS_RE.sub("", text)

        thoughts = ""
        if c_len > 37:
            s37 = candidate_data[37]
            if isinstance(s37, list) and s37 and isinstance(s37[0], list) and s37[0] and s37[0][0]:
                thoughts = s37[0][0]

        rich = candidate_data[12] if c_len > 12 else None
        if not isinstance(rich, list) or not rich:
            return text, thoughts, [], [], [], [], []

        web_images = []
        for img_idx, web_img_data in enumerate(get_field(rich, Field.WEB_IMAGES, [])):
            url = get_nested_value(web_img_data, [0, 0, 0])
            if url:
                web_images.append(
                    WebImage(
                        url=url,
                        title=f"[Image {img_idx + 1}]",
                        alt=get_nested_value(web_img_data, [0, 4], ""),
                        proxy=self.proxy,
                        client=self.client,
                    )
                )

        generated_images = []
        for img_idx, gen_img_data in enumerate(
            get_nested_value(get_field(rich, Field.GENERATED_IMAGES), [0], [])
        ):
            url = get_nested_value(gen_img_data, [0, 3, 3])
            if url:
                image_id = (
                    get_nested_value(gen_img_data, [1, 0])
                    or f"http://googleusercontent.com/image_generation_content/{img_idx}"
                )
                generated_images.append(
                    GeneratedImage(
                        url=url,
                        title=f"[Generated Image {img_idx}]",
                        alt=get_nested_value(gen_img_data, [0, 3, 2], ""),
                        proxy=self.proxy,
                        client=self.client,
                        client_ref=self,
                        cid=cid,
                        rid=rid,
                        rcid=rcid,
                        image_id=image_id,
                    )
                )

        generated_videos = []
        video_info = get_nested_value(get_field(rich, Field.VIDEO), [0, 0, 0], [])
        if video_info:
            urls = get_nested_value(video_info, [0, 7], [])
            if len(urls) >= 2:
                generated_videos.append(
                    GeneratedVideo(
                        url=urls[1],
                        thumbnail=urls[0],
                        cid=cid,
                        rid=rid,
                        rcid=rcid,
                        client_ref=self,
                        proxy=self.proxy,
                    )
                )

        generated_media = []
        media_data = get_field(rich, Field.MEDIA, [])
        if media_data:
            mp3_url = ""
            mp3_thumb = ""
            mp3_list = get_nested_value(media_data, [0, 1, 7], [])
            if len(mp3_list) >= 2:
                mp3_thumb = mp3_list[0]
                mp3_url = mp3_list[1]

            mp4_url = ""
            mp4_thumb = ""
            mp4_list = get_nested_value(media_data, [1, 1, 7], [])
            if len(mp4_list) >= 2:
                mp4_thumb = mp4_list[0]
                mp4_url = mp4_list[1]

            if mp3_url or mp4_url:
                generated_media.append(
                    GeneratedMedia(
                        url=mp4_url,
                        thumbnail=mp4_thumb,
                        mp3_url=mp3_url,
                        mp3_thumbnail=mp3_thumb,
                        cid=cid,
                        rid=rid,
                        rcid=rcid,
                        client_ref=self,
                        proxy=self.proxy,
                    )
                )

        raw_citations = get_field(rich, Field.CITATIONS)
        citations = (
            [Citation(**source) for source in extract_citations(raw_citations)]
            if raw_citations
            else []
        )

        return (
            text,
            thoughts,
            web_images,
            generated_images,
            generated_videos,
            generated_media,
            citations,
        )

    async def _batch_execute(
        self,
        payloads: list[RPCData],
        source_path: str = "/app",
        language: str | None = None,
    ) -> Response:
        """Execute a batch of RPC calls against Gemini's batchexecute endpoint (`hl` defaults to the page language)."""
        _reqid = self._reqid
        self._reqid += 100000

        try:
            params: dict[str, Any] = {
                "rpcids": ",".join([p.rpcid for p in payloads]),
                "hl": language or self.language,
                "_reqid": _reqid,
                "rt": "c",
                "source-path": source_path,
            }
            if self.build_label:
                params["bl"] = self.build_label
            if self.session_id:
                params["f.sid"] = self.session_id

            batch_exec_headers = Headers.BATCH_EXEC.value.copy()
            batch_exec_header = json.loads(batch_exec_headers[MODEL_HEADER_KEY])
            batch_exec_header.append(self._sessionid)
            batch_exec_headers[MODEL_HEADER_KEY] = json.dumps(batch_exec_header).decode("utf-8")

            request_headers = {
                **Headers.GEMINI.value,
                **batch_exec_headers,
                **Headers.SAME_DOMAIN.value,
            }

            response = await self._live_client.post(
                Endpoint.BATCH_EXEC,
                params=params,
                headers=request_headers,
                data={
                    "at": self.access_token,
                    "f.req": json.dumps([[payload.serialize() for payload in payloads]]).decode(
                        "utf-8"
                    ),
                },
            )

            if self.verbose:
                logger.debug(
                    f"HTTP Request: POST {Endpoint.BATCH_EXEC} [{response.status_code}] (HTTP/{format_http_version(response.http_version)})"
                )
        except Timeout:
            raise TimeoutError(
                "The request timed out while waiting for Gemini to respond. "
                "Try increasing the 'timeout' value when initializing GeminiClient."
            ) from None

        check_response(response)
        return response
