"""Multi-account pool manager with lazy activation, hot-switching, auto-failover, and live metrics."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
import logging
import math
import os
import random
import re
import time
from typing import Any, Awaitable, Callable

from .errors import (
    ACCOUNT_BUSY,
    ClientDisconnectedError,
    MISSING,
    OVERLOADED,
    PINNED_RETRY_AFTER_MAX_S,
    QUEUE_FULL,
    QUEUE_TIMEOUT,
    UpstreamError,
    detached,
    overload_error,
    pinned_busy_error,
)
from .gemini_service import GeminiService, SessionState
from .model_selection import resolve as resolve_model_spec, split_reasoning_suffix

FAILOVER_ELIGIBLE_CODES = frozenset({
    "rate_limited",
    "usage_limit",
    "session_expired",
    "server_verification_required",
    "session_circuit_open",
})

UPSTREAM_ERROR_1095_CODE = 1095
UPSTREAM_ERROR_1155_CODE = 1155
UPSTREAM_ERROR_1211_CODE = 1211
UPSTREAM_1155_COOLDOWN_THRESHOLD = 2
UPSTREAM_1211_COOLDOWN_THRESHOLD = 2
UPSTREAM_GENERIC_COOLDOWN_THRESHOLD = 3
UPSTREAM_1155_COOLDOWN_S = 120.0
UPSTREAM_1211_FIRST_COOLDOWN_S = 20.0
UPSTREAM_1211_REPEAT_COOLDOWN_S = 60.0
UPSTREAM_GENERIC_COOLDOWN_S = 90.0
UPSTREAM_503_BACKOFF_BASE_S = 8.0
UPSTREAM_503_BACKOFF_MAX_S = 60.0
UPSTREAM_503_COOLDOWN_REASON = "503 过载"
# Single-account (pinned) routes cannot fail over: they shrink concurrency instead of cooling for long.
PINNED_MAX_WAIT_S = float(PINNED_RETRY_AFTER_MAX_S)
PINNED_RECOVER_SUCCESSES = 3
PINNED_RETRY_AFTER_S = 5.0
PINNED_PAUSE_REASON = "降并发"
# Multi-account sub-pools fail over instead: repeated 1095 on one account cools it for longer each time,
# until one successful generation clears the count.
SUBPOOL_1095_COOLDOWN_STEPS_S = (45.0, 180.0, 600.0, 1800.0)
SUBPOOL_1095_COOLDOWN_REASON = "1095 阶梯冷却"
BATCH_COALESCE_DEFAULT_MS = 250.0
BATCH_COALESCE_DEFAULT_MAX_CHARS = 12000
BATCH_COALESCE_DEFAULT_MAX_ITEMS = 48
RENEW_TRIGGER_CODES = frozenset({"session_expired", "auth_error"})
UPSTREAM_COOLDOWN_REASONS = frozenset({
    "连续1155·需续期",
    "连续上游报错",
    UPSTREAM_503_COOLDOWN_REASON,
    PINNED_PAUSE_REASON,
    SUBPOOL_1095_COOLDOWN_REASON,
})
_DISCONNECT_POLL_S = 0.2
_logger = logging.getLogger("gpool.pool")
_ACCOUNT_ALIAS_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$", re.ASCII)
_SAFE_CONFIG_CHAR_RE = re.compile(r"[^A-Za-z0-9_.,=+-]")


def _safe_config_token(raw: str) -> str:
    cleaned = _SAFE_CONFIG_CHAR_RE.sub("?", (raw or "").strip())
    return cleaned if len(cleaned) <= 28 else (cleaned[:26] + "..")


def _emit_config_warning(message: str, warn: Callable[[str], None] | None = None) -> None:
    _logger.warning(message)
    if warn is not None:
        warn(message)


def parse_account_min_intervals(
    raw: str,
    *,
    env_name: str = "GPOOL_ACCOUNT_MIN_INTERVAL_S",
    warn: Callable[[str], None] | None = None,
) -> dict[str, float]:
    """Parse comma-separated `alias=seconds` minimum dispatch interval overrides (case-insensitive)."""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    out: dict[str, float] = {}
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            continue
        alias_part, sep, val_part = entry.partition("=")
        alias = alias_part.strip()
        val_text = val_part.strip()
        if not sep or not alias or not _ACCOUNT_ALIAS_RE.fullmatch(alias) or not val_text:
            _emit_config_warning(
                f"{env_name}: 忽略非法条目 '{_safe_config_token(entry)}'",
                warn,
            )
            continue
        try:
            val = float(val_text)
        except ValueError:
            _emit_config_warning(
                f"{env_name}: 账号 '{alias}' 的间隔值 '{_safe_config_token(val_text)}' 非法，已忽略",
                warn,
            )
            continue
        if not math.isfinite(val) or val < 0.0:
            _emit_config_warning(
                f"{env_name}: 账号 '{alias}' 的间隔值 '{_safe_config_token(val_text)}' 必须为非负有限数，已忽略",
                warn,
            )
            continue
        out[alias.lower()] = 0.0 if val == 0.0 else val
    return out


def parse_account_concurrency_overrides(
    raw: str,
    *,
    env_name: str = "GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES",
    warn: Callable[[str], None] | None = None,
) -> dict[str, int]:
    """Parse comma-separated `alias=1..4` per-account concurrency overrides (case-insensitive)."""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    out: dict[str, int] = {}
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            continue
        alias_part, sep, val_part = entry.partition("=")
        alias = alias_part.strip()
        val_text = val_part.strip()
        if not sep or not alias or not _ACCOUNT_ALIAS_RE.fullmatch(alias) or not val_text:
            _emit_config_warning(
                f"{env_name}: 忽略非法条目 '{_safe_config_token(entry)}'",
                warn,
            )
            continue
        try:
            val = int(val_text)
        except ValueError:
            _emit_config_warning(
                f"{env_name}: 账号 '{alias}' 的并发值 '{_safe_config_token(val_text)}' 非法，已忽略",
                warn,
            )
            continue
        if val <= 0:
            _emit_config_warning(
                f"{env_name}: 账号 '{alias}' 的并发值 '{_safe_config_token(val_text)}' 必须为正整数，已忽略",
                warn,
            )
            continue
        if val > 4:
            _emit_config_warning(
                f"{env_name}: 账号 '{alias}' 的并发值 {val} 超出上限 4，已封顶为 4",
                warn,
            )
            val = 4
        out[alias.lower()] = val
    return out


def parse_float_setting(
    raw: str,
    *,
    env_name: str,
    default: float,
    allow_negative: bool = False,
    warn: Callable[[str], None] | None = None,
) -> float:
    """Parse one float setting; an invalid, non-finite or (unless allowed) negative value keeps the default."""
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return default
    try:
        val = float(text)
    except ValueError:
        val = math.nan
    if not math.isfinite(val) or (val < 0.0 and not allow_negative):
        _emit_config_warning(
            f"{env_name}: 值 '{_safe_config_token(text)}' 必须为{'有限数' if allow_negative else '非负有限数'}，已忽略",
            warn,
        )
        return default
    return 0.0 if val == 0.0 else val


def parse_int_setting(
    raw: str,
    *,
    env_name: str,
    default: int,
    warn: Callable[[str], None] | None = None,
) -> int:
    """Parse one positive integer setting; anything else keeps the default."""
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return default
    try:
        val = int(text)
    except ValueError:
        val = 0
    if val <= 0:
        _emit_config_warning(f"{env_name}: 值 '{_safe_config_token(text)}' 必须为正整数，已忽略", warn)
        return default
    return val


def parse_batch_min_interval(raw: str, *, warn: Callable[[str], None] | None = None) -> float:
    """Parse GPOOL_BATCH_MIN_INTERVAL_S (seconds); invalid, negative or non-finite values mean 0 with a warning."""
    return parse_float_setting(raw, env_name="GPOOL_BATCH_MIN_INTERVAL_S", default=0.0, warn=warn)


def format_safe_upstream_error(error_code: int | None = None, http_status: int | None = None) -> str:
    """Format a safe, numeric-only upstream error summary (never raw upstream text, cookies, or prompts)."""
    if type(error_code) is int:
        return f"upstream_error({error_code})"
    if type(http_status) is int:
        return f"upstream_error(http_{http_status})"
    return "upstream_error"


@dataclass
class SlotLease:
    alias: str
    queue_wait_ms: float = 0.0
    paced_ms: float = 0.0
    pinned_epoch: int = 0
    _released: bool = False


@dataclass
class AccountSlot:
    alias: str
    psid: str
    psidts: str
    jar: dict[str, str]
    service: GeminiService
    auth_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_error: str = ""
    consecutive_upstream_errors: int = 0
    consecutive_error_1155: int = 0
    consecutive_503: int = 0
    last_error_code: int | None = None
    needs_renew: bool = False
    renew_reason: str = ""
    error_epoch: int = 0
    model_cooldowns: dict[str, float] = field(default_factory=dict)
    consecutive_model_1211: dict[str, int] = field(default_factory=dict)
    reserved_generations: int = 0
    # Adaptive concurrency for pinned routes: the limit halves on upstream pressure and grows back
    # one step per PINNED_RECOVER_SUCCESSES consecutive successes. The epoch makes one burst of
    # concurrent failures count as a single reduction.
    pinned_limit: int = 0
    pinned_epoch: int = 0
    pinned_successes: int = 0
    pinned_pauses: int = 0

    def pinned_capacity(self) -> int:
        cap = self.service.max_concurrency
        return min(cap, self.pinned_limit) if self.pinned_limit > 0 else cap

    def in_flight_load(self) -> int:
        return max(self.reserved_generations, self.service.active_generations)

    def normalize_model_key(self, model: str | None) -> str:
        raw = (model or "").strip()
        if not raw:
            return ""
        client = self.service.client
        if self.service.state is SessionState.ACTIVE and client is not None:
            try:
                return resolve_model_spec(client, raw).served_name.strip().lower()
            except Exception:
                pass
        base_name, _ = split_reasoning_suffix(raw)
        return base_name.strip().lower()

    def model_cooldown_until(self, model: str | None) -> float:
        if not self.model_cooldowns:
            return 0.0
        mkey = self.normalize_model_key(model)
        return self.model_cooldowns.get(mkey, 0.0)

    def model_cooldown_remaining_s(self, model: str | None, *, now: float | None = None) -> int:
        until = self.model_cooldown_until(model)
        if until <= 0.0:
            return 0
        cur = time.monotonic() if now is None else now
        rem = until - cur
        return max(0, int(math.ceil(rem))) if rem > 0.0 else 0

    def effective_cooldown_until(self, model: str | None) -> float:
        return max(self.service.cooldown_until, self.model_cooldown_until(model))

    def has_active_model_cooldown(self, *, now: float | None = None) -> bool:
        if not self.model_cooldowns:
            return False
        cur = time.monotonic() if now is None else now
        return any(until > cur for until in self.model_cooldowns.values())

    def active_model_cooldowns(self, *, now: float | None = None) -> dict[str, int]:
        if not self.model_cooldowns:
            return {}
        cur = time.monotonic() if now is None else now
        out: dict[str, int] = {}
        for mkey, until in self.model_cooldowns.items():
            if mkey and until > cur:
                out[mkey] = max(1, int(math.ceil(until - cur)))
        return out

    def clear_error_state(
        self,
        *,
        clear_upstream_cooldown: bool = True,
        clear_model_cooldowns: bool = True,
    ) -> None:
        self.last_error = ""
        self.consecutive_upstream_errors = 0
        self.consecutive_error_1155 = 0
        self.consecutive_503 = 0
        self.last_error_code = None
        self.needs_renew = False
        self.renew_reason = ""
        if clear_model_cooldowns:
            self.model_cooldowns.clear()
            self.consecutive_model_1211.clear()
        if clear_upstream_cooldown and self.service.cooldown_reason in UPSTREAM_COOLDOWN_REASONS:
            self.service.cooldown_until = 0.0
            self.service.cooldown_reason = ""

    def effective_renew_state(self, badge: str | None = None) -> tuple[bool, str]:
        st = badge if badge is not None else self.status_badge()
        if self.needs_renew:
            return True, self.renew_reason or "建议续期"
        if st == "EXPIRED" or self.last_error in RENEW_TRIGGER_CODES:
            return True, self.renew_reason or "会话已失效"
        return False, ""

    def status_badge(self) -> str:
        if self.service.state is SessionState.AUTHENTICATING:
            return "AUTH"
        if self.service.state is SessionState.ACTIVE:
            if self.service.cooldown_remaining_s() > 0:
                return "COOL"
            return "ACTIVE"
        if self.service.state is SessionState.AWAITING_OPERATOR:
            return "IDLE"
        if self.service.state is SessionState.TRIPPED:
            return "EXPIRED"
        return "CLOSED"


def _slot_is_healthy(slot: AccountSlot) -> bool:
    """No upstream error since the last success: a cooled-down account with errors is still unproven."""
    return slot.consecutive_upstream_errors == 0 and slot.consecutive_503 == 0 and not slot.needs_renew


class AccountPool:
    """Drop-in facade compatible with GeminiService while managing multiple isolated Google accounts."""

    def __init__(
        self,
        *,
        fixture_port: int | None = None,
        auto_failover: bool = True,
        load_balance: bool = True,
        port: int = 48963,
        per_account_concurrency: int = 2,
        min_interval_s: float = 0.0,
        pacing_jitter_s: float = 0.0,
        post_finish_gap_s: float = 0.0,
        max_queue_depth: int = 0,
        queue_timeout_s: float = 0.0,
        backoff_503_base_s: float = UPSTREAM_503_BACKOFF_BASE_S,
        backoff_503_max_s: float = UPSTREAM_503_BACKOFF_MAX_S,
        reserved_accounts: tuple[str, ...] | list[str] | set[str] | frozenset[str] = (),
        account_min_interval_s: Mapping[str, float] | None = None,
        account_concurrency_overrides: Mapping[str, int] | None = None,
        batch_min_interval_s: float = 0.0,
        batch_coalesce_ms: float = BATCH_COALESCE_DEFAULT_MS,
        batch_coalesce_max_chars: int = BATCH_COALESCE_DEFAULT_MAX_CHARS,
        batch_coalesce_max_items: int = BATCH_COALESCE_DEFAULT_MAX_ITEMS,
        batch_text_anchor: str = "",
    ):
        self.fixture_port = fixture_port
        self.auto_failover = auto_failover
        self.load_balance = load_balance
        self.port = port
        self.per_account_concurrency = max(1, min(4, int(per_account_concurrency)))
        self.min_interval_s = max(0.0, float(min_interval_s))
        self.pacing_jitter_s = max(0.0, float(pacing_jitter_s))
        self.post_finish_gap_s = max(0.0, float(post_finish_gap_s))
        self.max_queue_depth = max(0, int(max_queue_depth))
        self.queue_timeout_s = max(0.0, float(queue_timeout_s))
        self.backoff_503_base_s = max(0.01, float(backoff_503_base_s))
        self.backoff_503_max_s = max(self.backoff_503_base_s, float(backoff_503_max_s))
        self.reserved_aliases: frozenset[str] = frozenset(
            a.strip() for a in (reserved_accounts or ()) if isinstance(a, str) and a.strip()
        )
        self.account_min_interval_s: dict[str, float] = {}
        if account_min_interval_s:
            for raw_k, raw_v in account_min_interval_s.items():
                alias = str(raw_k).strip() if isinstance(raw_k, str) else ""
                if not alias or not _ACCOUNT_ALIAS_RE.fullmatch(alias) or isinstance(raw_v, bool):
                    _logger.warning("account_min_interval_s: 忽略非法账号或值")
                    continue
                try:
                    val = float(raw_v)
                except (TypeError, ValueError):
                    _logger.warning("account_min_interval_s: 忽略账号 '%s' 的非法间隔值", alias)
                    continue
                if not math.isfinite(val) or val < 0.0:
                    _logger.warning("account_min_interval_s: 忽略账号 '%s' 的负值或非有限间隔", alias)
                    continue
                self.account_min_interval_s[alias.lower()] = 0.0 if val == 0.0 else val

        self.account_concurrency_overrides: dict[str, int] = {}
        if account_concurrency_overrides:
            for raw_k, raw_v in account_concurrency_overrides.items():
                alias = str(raw_k).strip() if isinstance(raw_k, str) else ""
                if not alias or not _ACCOUNT_ALIAS_RE.fullmatch(alias) or isinstance(raw_v, bool):
                    _logger.warning("account_concurrency_overrides: 忽略非法账号或值")
                    continue
                if isinstance(raw_v, float) and (not math.isfinite(raw_v) or not raw_v.is_integer()):
                    _logger.warning("account_concurrency_overrides: 忽略账号 '%s' 的非整数并发值", alias)
                    continue
                try:
                    cval = int(raw_v)
                except (TypeError, ValueError):
                    _logger.warning("account_concurrency_overrides: 忽略账号 '%s' 的非法并发值", alias)
                    continue
                if cval <= 0:
                    _logger.warning("account_concurrency_overrides: 忽略账号 '%s' 的非正并发值", alias)
                    continue
                self.account_concurrency_overrides[alias.lower()] = min(4, cval)
        batch_interval = float(batch_min_interval_s) if isinstance(batch_min_interval_s, (int, float)) else math.nan
        if not math.isfinite(batch_interval) or batch_interval < 0.0:
            _logger.warning("batch_min_interval_s: 忽略负值或非有限间隔")
            batch_interval = 0.0
        # Minimum gap before a background batch dispatch on any account; interactive traffic ignores it.
        self.batch_min_interval_s = batch_interval
        # JSON array micro-batch coalescing window for scoped non-streaming requests (<= 0 disables it).
        self.batch_coalesce_ms = float(batch_coalesce_ms)
        self.batch_coalesce_max_chars = max(1, int(batch_coalesce_max_chars))
        self.batch_coalesce_max_items = max(1, int(batch_coalesce_max_items))
        # Exact line that ends the instruction header of single-text requests ("" = heuristic split).
        self.batch_text_anchor = batch_text_anchor.rstrip() if isinstance(batch_text_anchor, str) else ""
        self._reserved_fallback_warned = False
        self._sched_waiters: list[asyncio.Event] = []
        # Interactive requests queued per account: background batch requests leave these accounts to them.
        self._interactive_waiting: dict[str, int] = {}
        self._queued_by_scope: dict[str, int] = {}
        self._queued_total = 0

        self.slots: list[AccountSlot] = []
        self._by_alias: dict[str, AccountSlot] = {}
        self.active_alias: str = ""
        self._switch_lock = asyncio.Lock()
        self._prewarm_task: asyncio.Task | None = None
        self._guard_slot_tuples: list[tuple[str, ...]] = []
        self._guard_secrets: tuple[str, ...] = ()

        # Live runtime telemetry (strictly in-memory ring buffers, zero disk writes, zero secrets)
        self.started_at = time.monotonic()
        self.total_requests = 0
        self.failed_requests = 0
        self.local_title_count = 0
        self.failover_count = 0
        self.traffic_timestamps: deque[float] = deque(maxlen=600)
        self.global_latencies: deque[float] = deque(maxlen=120)
        self.token_events: deque[tuple[float, int]] = deque(maxlen=240)
        self.model_counts: dict[str, int] = {}
        self.in_flight: dict[str, dict[str, Any]] = {}
        self.event_log: deque[dict[str, Any]] = deque(maxlen=60)
        self.last_notice = "就绪"

    def _notify_scheduler(self) -> None:
        if not self._sched_waiters:
            return
        for ev in list(self._sched_waiters):
            ev.set()

    def effective_min_interval_s(self, alias: str) -> float:
        key = (alias or "").strip().lower()
        if key in self.account_min_interval_s:
            return self.account_min_interval_s[key]
        return self.min_interval_s

    def effective_max_concurrency(self, alias: str) -> int:
        key = (alias or "").strip().lower()
        if key in self.account_concurrency_overrides:
            return self.account_concurrency_overrides[key]
        return self.per_account_concurrency

    def slot_earliest_dispatch_at(self, slot: AccountSlot) -> float:
        eff_interval = self.effective_min_interval_s(slot.alias)
        has_dispatched = getattr(slot.service, "_has_dispatched", False) or slot.service.last_dispatch_at > 0.0
        floor_at = (
            slot.service.last_dispatch_at + eff_interval
            if (eff_interval > 0.0 and has_dispatched)
            else 0.0
        )
        return max(slot.service.next_dispatch_at, floor_at)

    def record_config_warning(self, message: str) -> None:
        msg = message if message.startswith("警告:") else f"警告: {message}"
        self.last_notice = msg
        acc = self.active_alias or (self.slots[0].alias if self.slots else "main")
        self.append_log(
            method="SYS",
            path="/pool/config",
            account=acc,
            model="-",
            status_code=200,
            status_text="warn",
            latency_s=0.0,
            note=msg,
        )

    def add_slot(self, alias: str, psid: str, psidts: str, jar: dict[str, str]) -> AccountSlot:
        clean_alias = (alias or "main").strip()[:24] or "main"
        svc = GeminiService(
            self.fixture_port,
            alias=clean_alias,
            max_concurrency=self.effective_max_concurrency(clean_alias),
        )
        slot = AccountSlot(alias=clean_alias, psid=psid, psidts=psidts, jar=dict(jar or {}), service=svc)
        slot.pinned_limit = svc.max_concurrency
        if clean_alias in self._by_alias:
            old = self._by_alias[clean_alias]
            idx = self.slots.index(old)
            self.slots[idx] = slot
        else:
            self.slots.append(slot)
        self._by_alias[clean_alias] = slot
        if not self.active_alias:
            self.active_alias = clean_alias
        return slot

    def validate_reserved_accounts(self) -> bool:
        """Check GPOOL_RESERVED_ACCOUNTS safety; warn and fall back if all slots are reserved."""
        if not self.reserved_aliases or not self.slots:
            return True
        non_reserved = [s for s in self.slots if s.alias not in self.reserved_aliases]
        if non_reserved:
            return True
        if not self._reserved_fallback_warned:
            self._reserved_fallback_warned = True
            msg = "警告: GPOOL_RESERVED_ACCOUNTS 覆盖了全部账号，已回退保留默认池可用"
            self.last_notice = msg
            self.append_log(
                method="SYS",
                path="/pool/config",
                account=self.active_alias or self.slots[0].alias,
                model="-",
                status_code=200,
                status_text="warn",
                latency_s=0.0,
                note=msg,
            )
        return False

    def default_pool_slots(self) -> list[AccountSlot]:
        """Slots eligible for unscoped /v1 requests (excluding reserved slots unless all slots are reserved)."""
        if not self.reserved_aliases or not self.slots:
            return list(self.slots)
        non_reserved = [s for s in self.slots if s.alias not in self.reserved_aliases]
        if non_reserved:
            return non_reserved
        self.validate_reserved_accounts()
        return list(self.slots)

    def scoped_slots(self, allowed_aliases: tuple[str, ...] | None = None) -> list[AccountSlot]:
        if allowed_aliases is None:
            return self.default_pool_slots()
        return [self._by_alias[a] for a in allowed_aliases if a in self._by_alias]

    def get_slot(self, alias: str | None = None) -> AccountSlot | None:
        key = alias or self.active_alias
        if key and key in self._by_alias:
            return self._by_alias[key]
        return self.slots[0] if self.slots else None

    @property
    def active_slot(self) -> AccountSlot | None:
        return self.get_slot(self.active_alias)

    @property
    def active_service(self) -> GeminiService | None:
        slot = self.active_slot
        return slot.service if slot is not None else None

    @property
    def client(self):
        svc = self.active_service
        return svc.client if svc is not None else None

    async def ensure_active(self, alias: str, *, quiet: bool = False) -> str:
        slot = self.get_slot(alias)
        if slot is None:
            return "session_missing"
        if slot.service.state is SessionState.ACTIVE:
            return "active"
        async with slot.auth_lock:
            if slot.service.state is SessionState.ACTIVE:
                return "active"
            if not slot.psid:
                slot.last_error = "missing_psid"
                return "missing_psid"
            if not quiet:
                self.last_notice = f"正在激活账号 {slot.alias}..."
            status = await slot.service.authorize(slot.psid, slot.psidts, extra_cookies=slot.jar)
            if status == "active":
                slot.clear_error_state()
                if self.fixture_port is None:
                    slot.service.schedule_idle_quota_refresh(delay_s=5.0)
                return "active"
            slot.last_error = status
            slot.error_epoch += 1
            if status in RENEW_TRIGGER_CODES:
                slot.needs_renew = True
                slot.renew_reason = "会话已失效"
            return status

    @staticmethod
    def _prewarm_enabled() -> bool:
        raw = os.environ.get("GPOOL_PREWARM_ACCOUNTS", "1").strip().lower()
        return raw not in ("0", "false", "no", "off")

    def start_background_prewarm(self, *, stagger_s: float = 1.5) -> asyncio.Task | None:
        """Gently warm idle standby accounts in the background after the main account is listening."""
        if not self._prewarm_enabled() or len(self.slots) <= 1:
            return None
        if self._prewarm_task is not None and not self._prewarm_task.done():
            return self._prewarm_task

        async def _runner() -> None:
            try:
                standby = [
                    s
                    for s in self.slots
                    if s.alias != self.active_alias
                    and s.service.state is SessionState.AWAITING_OPERATOR
                    and s.psid
                ]
                for slot in standby:
                    if stagger_s > 0:
                        await asyncio.sleep(stagger_s)
                    if slot.service.state is not SessionState.AWAITING_OPERATOR:
                        continue
                    try:
                        status = await self.ensure_active(slot.alias, quiet=True)
                        if status == "active":
                            self.append_log(
                                method="SYS",
                                path="/pool/prewarm",
                                account=slot.alias,
                                model="-",
                                status_code=200,
                                status_text="warmed",
                                latency_s=0.0,
                                note=f"后台预热备用号 {slot.alias} 就绪",
                            )
                        else:
                            # Do not permanently disqualify a standby slot on a transient startup prewarm error:
                            # restore AWAITING_OPERATOR while preserving slot.last_error so failover can retry later.
                            async with slot.service.lock:
                                if slot.service.state is SessionState.TRIPPED:
                                    slot.service.state = SessionState.AWAITING_OPERATOR
                                    slot.service.error = MISSING
                                    slot.service.first_fault_pending = False
                                    slot.service.closed_to_reconnects = False
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        slot.last_error = type(exc).__name__
                        async with slot.service.lock:
                            if slot.service.state is SessionState.TRIPPED:
                                slot.service.state = SessionState.AWAITING_OPERATOR
                                slot.service.error = MISSING
                                slot.service.first_fault_pending = False
                                slot.service.closed_to_reconnects = False
            except asyncio.CancelledError:
                pass

        self._prewarm_task = asyncio.create_task(_runner())
        return self._prewarm_task

    async def activate_initial(self, preferred: str = "") -> str:
        self.validate_reserved_accounts()
        default_slots = self.default_pool_slots()
        if preferred and preferred in self._by_alias:
            self.active_alias = preferred
        elif default_slots:
            self.active_alias = default_slots[0].alias
        elif self.slots:
            self.active_alias = self.slots[0].alias
        if not self.active_alias:
            return "missing_psid"
        status = await self.ensure_active(self.active_alias)
        if status == "active":
            self.last_notice = f"活跃账号: {self.active_alias} · 监听 127.0.0.1:{self.port}"
            return "active"
        # If preferred slot failed and auto_failover is enabled, prefer default-pool slots before reserved ones.
        if self.auto_failover and len(self.slots) > 1:
            default_set = set(s.alias for s in default_slots)
            fallback_order = list(default_slots) + [s for s in self.slots if s.alias not in default_set]
            for slot in fallback_order:
                if slot.alias == self.active_alias:
                    continue
                alt_status = await self.ensure_active(slot.alias)
                if alt_status == "active":
                    prev = self.active_alias
                    self.active_alias = slot.alias
                    self.failover_count += 1
                    self.append_log(
                        method="SYS",
                        path="/pool/boot",
                        account=slot.alias,
                        model="-",
                        status_code=200,
                        status_text="failover",
                        latency_s=0.0,
                        note=f"启动时 {prev} 失效({status}) -> 自动切至 {slot.alias}",
                    )
                    self.last_notice = f"{prev} 失效，已自动切至 {slot.alias}"
                    return "active"
        return status

    async def switch_to(self, alias: str) -> tuple[bool, str]:
        target = self.get_slot(alias)
        if target is None:
            self.last_notice = f"未找到账号槽位: {alias}"
            return False, "not_found"
        async with self._switch_lock:
            if target.alias == self.active_alias and target.service.state is SessionState.ACTIVE:
                target.service.cooldown_until = 0.0
                target.service.cooldown_reason = ""
                target.model_cooldowns.clear()
                target.consecutive_model_1211.clear()
                self.last_notice = f"当前已是活跃账号: {target.alias}"
                return True, "active"
            status = await self.ensure_active(target.alias)
            if status == "active":
                prev = self.active_alias
                target.service.cooldown_until = 0.0
                target.service.cooldown_reason = ""
                target.model_cooldowns.clear()
                target.consecutive_model_1211.clear()
                self.active_alias = target.alias
                self.append_log(
                    method="SYS",
                    path="/pool/switch",
                    account=target.alias,
                    model="-",
                    status_code=200,
                    status_text="switched",
                    latency_s=0.0,
                    note=f"手动热切号: {prev} -> {target.alias}",
                )
                self.last_notice = f"已热切换至账号 {target.alias}（零停机）"
                return True, "active"
            self.append_log(
                method="SYS",
                path="/pool/switch",
                account=target.alias,
                model="-",
                status_code=403,
                status_text=status,
                latency_s=0.0,
                note=f"切换 {target.alias} 失败({status})，保持 {self.active_alias}",
            )
            self.last_notice = f"账号 {target.alias} 激活失败({status})，已保留 {self.active_alias}"
            return False, status

    def toggle_auto_failover(self) -> bool:
        self.auto_failover = not self.auto_failover
        state_str = "已开启" if self.auto_failover else "已关闭"
        self.last_notice = f"遇限自动切号 {state_str}"
        return self.auto_failover

    def toggle_load_balance(self) -> bool:
        self.load_balance = not self.load_balance
        state_str = "多号轮流" if self.load_balance else "单号固定"
        self.last_notice = f"账号调度模式已切为: {state_str}"
        return self.load_balance

    def accounts_without_model(self, model: str, *, allowed_aliases: tuple[str, ...] | None = None) -> list[str]:
        """Active accounts in scope whose discovered models cannot serve the requested model."""
        candidates = self.scoped_slots(allowed_aliases)
        return [s.alias for s in candidates if model and s.service.supports_model(model) is False]

    async def ensure_scope_ready(
        self,
        allowed_aliases: tuple[str, ...] | None = None,
        *,
        model: str = "",
    ) -> None:
        """Ensure at least one account in the requested scope is active (or fail with that scope's exact error)."""
        candidates = self.scoped_slots(allowed_aliases)
        if not candidates:
            raise detached(MISSING)

        if allowed_aliases is None:
            cur = self.active_slot
            if cur is not None and cur in candidates:
                try:
                    cur.service.check()
                    return
                except UpstreamError as exc:
                    if exc.code in ("session_expired", "server_verification_required", "session_circuit_open"):
                        await self.try_failover(cur.alias, exc.code, model=model, allowed_aliases=None)
                cur = self.active_slot
                if cur is not None and cur in candidates:
                    cur.service.check()
                    return
            # When active_alias points to a reserved slot outside the default pool, inspect default pool slots directly.
            if any(s.service.state is SessionState.ACTIVE for s in candidates):
                return
            for slot in candidates:
                if slot.service.state is SessionState.AWAITING_OPERATOR and slot.psid:
                    if await self.ensure_active(slot.alias) == "active":
                        self._notify_scheduler()
                        return
            candidates[0].service.check()
            return

        if any(s.service.state is SessionState.ACTIVE for s in candidates):
            return
        for slot in candidates:
            if slot.service.state is SessionState.AWAITING_OPERATOR and slot.psid:
                if await self.ensure_active(slot.alias) == "active":
                    self._notify_scheduler()
                    return
        candidates[0].service.check()

    def pinned_queue_budget_s(self) -> float:
        """Longest a pinned-route request waits in the local queue: the queue timeout, capped at 60s."""
        if self.queue_timeout_s > 0.0:
            return min(PINNED_MAX_WAIT_S, self.queue_timeout_s)
        return PINNED_MAX_WAIT_S

    def _can_enqueue(self, scope_key: str) -> bool:
        """Per-scope queue admission with dedicated headroom reserved for the unscoped default pool."""
        if self.max_queue_depth <= 0:
            return True
        per_scope_limit = self.max_queue_depth
        default_guaranteed = max(1, min(8, per_scope_limit // 3))
        global_limit = per_scope_limit + default_guaranteed
        default_used = self._queued_by_scope.get("", 0)
        if scope_key == "":
            return default_used < per_scope_limit and self._queued_total < global_limit
        scoped_total = self._queued_total - default_used
        return self._queued_by_scope.get(scope_key, 0) < per_scope_limit and scoped_total < per_scope_limit

    def release_slot(self, lease: SlotLease | None) -> None:
        """Release an atomically reserved slot lease and wake waiting requests in FIFO order."""
        if lease is None or lease._released:
            return
        lease._released = True
        slot = self.get_slot(lease.alias)
        if slot is not None:
            slot.reserved_generations = max(0, slot.reserved_generations - 1)
            if self.post_finish_gap_s > 0.0:
                slot.service.next_dispatch_at = max(
                    slot.service.next_dispatch_at,
                    time.monotonic() + self.post_finish_gap_s,
                )
        self._notify_scheduler()

    async def acquire_slot(
        self,
        *,
        sticky_alias: str | None = None,
        model: str = "",
        allowed_aliases: tuple[str, ...] | None = None,
        queue_scope_key: str | None = None,
        disconnect_check: Callable[[], Awaitable[bool]] | None = None,
        pinned: bool = False,
        batch: bool = False,
        bounded: bool = False,
        exclude: frozenset[str] = frozenset(),
        deadline_at: float | None = None,
    ) -> SlotLease:
        """Centralized pool scheduler: atomically select, reserve, pace, queue, or fast-fail within scope.

        ``pinned`` marks a single-account route: it honors the account's adaptive concurrency limit,
        always queues through cooldowns that end within its budget (at most PINNED_MAX_WAIT_S), and
        reports busy, cooling and queue limits as 429 instead of 503.

        ``bounded`` gives a multi-account sub-pool the same 429 budget (``deadline_at`` when given) and
        prefers healthy accounts: one still recovering from upstream errors is used only when no healthy
        account can dispatch within the budget. ``exclude`` skips accounts that already failed this request.

        ``batch`` marks background batch traffic: it also waits ``batch_min_interval_s`` after the account's
        last dispatch and leaves an account to interactive requests already queued for it.
        """
        is_scoped = allowed_aliases is not None
        limited = pinned or bounded
        if queue_scope_key is not None:
            scope_key = queue_scope_key
        else:
            scope_key = "" if not is_scoped else ",".join(sorted(allowed_aliases))
        start_mono = time.monotonic()
        if deadline_at is not None:
            deadline = deadline_at
        elif limited:
            deadline = start_mono + self.pinned_queue_budget_s()
        else:
            deadline = (start_mono + self.queue_timeout_s) if self.queue_timeout_s > 0.0 else None
        enqueued = False
        pacing_wait_s = 0.0
        woken_attempted: set[str] = set()
        interactive_hold: tuple[str, ...] = ()
        batch_gap = self.batch_min_interval_s if batch else 0.0

        def dispatch_at(slot: AccountSlot) -> float:
            return self.batch_dispatch_at(slot) if batch else self.slot_earliest_dispatch_at(slot)

        def hold_for_interactive(slots: list[AccountSlot]) -> None:
            nonlocal interactive_hold
            aliases = tuple(s.alias for s in slots)
            if aliases == interactive_hold:
                return
            self._drop_interactive_hold(interactive_hold)
            for alias in aliases:
                self._interactive_waiting[alias] = self._interactive_waiting.get(alias, 0) + 1
            interactive_hold = aliases

        def serves(slot: AccountSlot) -> bool:
            return not model or slot.service.supports_model(model) is not False

        def is_active(slot: AccountSlot) -> bool:
            return slot.service.state is SessionState.ACTIVE

        def capacity(slot: AccountSlot) -> int:
            return slot.pinned_capacity() if pinned else slot.service.max_concurrency

        def busy(base: UpstreamError, retry_after: float) -> UpstreamError:
            if limited:
                return pinned_busy_error(ACCOUNT_BUSY, retry_after=retry_after)
            return overload_error(base, retry_after=retry_after)

        def slot_ready_at(slot: AccountSlot) -> float:
            return max(slot.effective_cooldown_until(model), dispatch_at(slot))

        def pinned_hint(slots: list[AccountSlot], now_ts: float) -> float:
            waits = [slot_ready_at(s) - now_ts for s in slots]
            waits = [w for w in waits if w > 0.0]
            return min(waits) if waits else PINNED_RETRY_AFTER_S

        def non_pinned_hint(slots: list[AccountSlot], now_ts: float) -> float:
            waits = [slot_ready_at(s) - now_ts for s in slots]
            waits = [w for w in waits if w > 0.0]
            if waits:
                return max(1.0, min(waits))
            effs = [self.effective_min_interval_s(s.alias) for s in slots]
            return max(1.0, max(effs, default=0.0) or self.min_interval_s or 2.0)

        def claim(slot: AccountSlot, now_ts: float, *, update_global_active: bool) -> SlotLease:
            slot.reserved_generations += 1
            slot.service.last_dispatch_at = now_ts
            slot.service._has_dispatched = True
            eff_interval = self.effective_min_interval_s(slot.alias)
            if eff_interval > 0.0:
                jitter = (
                    max(0.0, random.uniform(0.0, self.pacing_jitter_s))
                    if self.pacing_jitter_s > 0.0
                    else 0.0
                )
                slot.service.next_dispatch_at = max(
                    slot.service.next_dispatch_at,
                    now_ts + eff_interval + jitter,
                )
            if update_global_active and not is_scoped:
                self.active_alias = slot.alias
            total_wait_ms = max(0.0, (now_ts - start_mono) * 1000.0)
            return SlotLease(
                alias=slot.alias,
                queue_wait_ms=round(total_wait_ms, 1),
                paced_ms=round(pacing_wait_s * 1000.0, 1),
                pinned_epoch=slot.pinned_epoch,
            )

        try:
            while True:
                if disconnect_check is not None and await disconnect_check():
                    raise ClientDisconnectedError()

                now = time.monotonic()
                candidates = self.scoped_slots(allowed_aliases)
                if exclude:
                    candidates = [s for s in candidates if s.alias not in exclude]
                    if not candidates:
                        raise busy(QUEUE_TIMEOUT, PINNED_RETRY_AFTER_S)
                if not candidates:
                    return SlotLease(alias=self.active_alias or "main", _released=True)

                # Determine the effective scheduling subset based on scope and load_balance mode.
                if is_scoped and len(candidates) == 1:
                    pool_slots = candidates
                    update_active = False
                elif not is_scoped and not self.load_balance:
                    cur = self.active_slot if self.active_slot in candidates else candidates[0]
                    sticky = self.get_slot(sticky_alias) if (sticky_alias and sticky_alias in {s.alias for s in candidates}) else None
                    if sticky is not None and is_active(sticky) and sticky.effective_cooldown_until(model) <= now and serves(sticky):
                        pool_slots = [sticky]
                    elif cur is not None and is_active(cur) and cur.effective_cooldown_until(model) <= now and serves(cur):
                        pool_slots = [cur]
                    elif model and len(candidates) > 1 and (self.auto_failover or cur is None or not serves(cur)):
                        pool_slots = candidates
                    else:
                        pool_slots = [cur] if cur is not None else candidates
                    update_active = False
                else:
                    pool_slots = candidates
                    update_active = (not is_scoped) and self.load_balance and len(candidates) > 1

                active_all = [s for s in pool_slots if is_active(s)]
                active_serving = [s for s in active_all if serves(s)]

                wake_alias: str | None = None
                if not active_serving and model:
                    idle_for_model = next(
                        (
                            s
                            for s in pool_slots
                            if s.service.state is SessionState.AWAITING_OPERATOR
                            and s.psid
                            and s.alias not in woken_attempted
                        ),
                        None,
                    )
                    if idle_for_model is not None:
                        wake_alias = idle_for_model.alias
                    elif active_all:
                        # No account in scope can serve the model: let one report model_unavailable.
                        active_serving = active_all
                elif not active_all:
                    idle_any = next(
                        (
                            s
                            for s in pool_slots
                            if s.service.state is SessionState.AWAITING_OPERATOR
                            and s.psid
                            and s.alias not in woken_attempted
                        ),
                        None,
                    )
                    if idle_any is not None:
                        wake_alias = idle_any.alias
                    else:
                        # All candidate slots are TRIPPED / CLOSED / MISSING: let operation() raise check().
                        return SlotLease(alias=pool_slots[0].alias, _released=True)

                if wake_alias is None and len(pool_slots) > 1 and (is_scoped or self.load_balance):
                    uncooled_tmp = [s for s in active_serving if s.effective_cooldown_until(model) <= now]
                    needs_stagger = (not uncooled_tmp) or all(
                        s.in_flight_load() > 0
                        or dispatch_at(s) > now
                        or (s.service.last_used_at > 0 and (now - s.service.last_used_at) < 10.0)
                        for s in uncooled_tmp
                    )
                    if needs_stagger:
                        idle_stagger = next(
                            (
                                s
                                for s in pool_slots
                                if s.service.state is SessionState.AWAITING_OPERATOR
                                and s.psid
                                and s.alias not in woken_attempted
                            ),
                            None,
                        )
                        if idle_stagger is not None:
                            wake_alias = idle_stagger.alias

                if wake_alias is not None:
                    woken_attempted.add(wake_alias)
                    st = await self.ensure_active(wake_alias)
                    if st == "active":
                        if len(pool_slots) > 1:
                            self.append_log(
                                method="SYS",
                                path="/pool/balance",
                                account=wake_alias,
                                model="-",
                                status_code=200,
                                status_text="warmed",
                                latency_s=0.0,
                                note=f"多号轮流已自动激活备用号 {wake_alias}",
                            )
                        self._notify_scheduler()
                    continue

                uncooled_serving = [s for s in active_serving if s.effective_cooldown_until(model) <= now]
                if bounded and len(uncooled_serving) > 1:
                    healthy = [s for s in uncooled_serving if _slot_is_healthy(s)]
                    if 0 < len(healthy) < len(uncooled_serving):
                        rem = (deadline - now) if deadline is not None else 0.0
                        if any(s.in_flight_load() < capacity(s) and dispatch_at(s) - now <= rem for s in healthy):
                            uncooled_serving = healthy
                ready = [
                    s
                    for s in uncooled_serving
                    if s.in_flight_load() < capacity(s) and now >= dispatch_at(s)
                ]
                if batch and self._interactive_waiting:
                    ready = [s for s in ready if not self._interactive_waiting.get(s.alias)]
                if ready:
                    sticky_match = (
                        next((s for s in ready if s.alias == sticky_alias), None)
                        if sticky_alias
                        else None
                    )
                    chosen = sticky_match or min(
                        ready,
                        key=lambda s: (s.in_flight_load(), s.service.last_used_at),
                    )
                    return claim(chosen, now, update_global_active=update_active)

                # Not immediately ready: check whether all eligible slots are cooling or busy/paced.
                waiting_for_pacing_only = False
                if not uncooled_serving:
                    min_cool_s = min(max(0.0, s.effective_cooldown_until(model) - now) for s in active_serving)
                    min_ready_s = min(max(0.0, slot_ready_at(s) - now) for s in active_serving)
                    enforce_cooldown = (
                        limited
                        or batch_gap > 0.0
                        or self.queue_timeout_s > 0.0
                        or self.min_interval_s > 0.0
                        or any(self.effective_min_interval_s(s.alias) > 0.0 for s in active_serving)
                        or self.max_queue_depth > 0
                        or any(
                            s.service.cooldown_reason == UPSTREAM_503_COOLDOWN_REASON
                            or s.model_cooldown_until(model) > now
                            for s in active_serving
                        )
                    )
                    if not enforce_cooldown:
                        # Bare test pool with non-503/non-1211 cooldown: preserve backward-compatible probe behavior.
                        chosen = min(
                            active_serving,
                            key=lambda s: (s.in_flight_load(), s.service.last_used_at),
                        )
                        return claim(chosen, now, update_global_active=update_active)
                    remaining_budget = (deadline - now) if deadline is not None else 0.0
                    if deadline is None or min_ready_s > remaining_budget:
                        raise busy(OVERLOADED, min_ready_s)
                    wait_s = min_cool_s
                else:
                    if deadline is not None:
                        rem_budget = deadline - now
                        if rem_budget <= 0.0:
                            raise busy(
                                QUEUE_TIMEOUT,
                                pinned_hint(active_serving, now) if limited else non_pinned_hint(active_serving, now),
                            )
                        min_det_wait = min(max(0.0, slot_ready_at(s) - now) for s in active_serving)
                        if min_det_wait > rem_budget:
                            raise busy(
                                QUEUE_TIMEOUT,
                                pinned_hint(active_serving, now) if limited else max(1.0, min_det_wait),
                            )
                    cooling_waits = [
                        slot_ready_at(s) - now
                        for s in active_serving
                        if s.effective_cooldown_until(model) > now
                    ]
                    paced_waits = [
                        dispatch_at(s) - now
                        for s in uncooled_serving
                        if s.in_flight_load() < capacity(s) and dispatch_at(s) > now
                    ]
                    if paced_waits:
                        min_paced = min(paced_waits)
                        if cooling_waits and min(cooling_waits) < min_paced:
                            wait_s = min(cooling_waits)
                            waiting_for_pacing_only = False
                        else:
                            wait_s = min_paced
                            waiting_for_pacing_only = True
                    elif cooling_waits:
                        wait_s = min(cooling_waits)
                        waiting_for_pacing_only = False
                    else:
                        wait_s = (deadline - now) if deadline is not None else 5.0

                if not enqueued:
                    if not self._can_enqueue(scope_key):
                        raise busy(
                            QUEUE_FULL,
                            pinned_hint(active_serving, now) if limited else non_pinned_hint(active_serving, now),
                        )
                    self._queued_total += 1
                    self._queued_by_scope[scope_key] = self._queued_by_scope.get(scope_key, 0) + 1
                    enqueued = True

                slice_s = wait_s
                if deadline is not None:
                    rem = deadline - now
                    if rem <= 0.0:
                        raise busy(
                            QUEUE_TIMEOUT,
                            pinned_hint(active_serving, now) if limited else non_pinned_hint(active_serving, now),
                        )
                    slice_s = min(slice_s, rem)
                if disconnect_check is not None:
                    slice_s = min(slice_s, _DISCONNECT_POLL_S)
                slice_s = max(0.005, slice_s)
                if not batch:
                    # Hold every serving account, cooling ones included, so a batch request cannot take one the
                    # moment its cooldown ends.
                    hold_for_interactive(active_serving)

                wait_ev = asyncio.Event()
                self._sched_waiters.append(wait_ev)
                t_w0 = time.monotonic()
                try:
                    with suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(wait_ev.wait(), timeout=slice_s)
                finally:
                    with suppress(ValueError):
                        self._sched_waiters.remove(wait_ev)
                if waiting_for_pacing_only:
                    pacing_wait_s += max(0.0, time.monotonic() - t_w0)
        finally:
            if enqueued:
                self._queued_total = max(0, self._queued_total - 1)
                left = self._queued_by_scope.get(scope_key, 0) - 1
                if left > 0:
                    self._queued_by_scope[scope_key] = left
                else:
                    self._queued_by_scope.pop(scope_key, None)
            if interactive_hold:
                self._drop_interactive_hold(interactive_hold)
                self._notify_scheduler()

    def _drop_interactive_hold(self, aliases: tuple[str, ...]) -> None:
        for alias in aliases:
            left = self._interactive_waiting.get(alias, 0) - 1
            if left > 0:
                self._interactive_waiting[alias] = left
            else:
                self._interactive_waiting.pop(alias, None)

    async def refresh_active_quota(self, *, force: bool = True) -> dict[str, Any]:
        svc = self.active_service
        if svc is None:
            return {}
        if force:
            self.last_notice = f"正在刷新 {svc.alias} 的网页端实时额度..."
        res = await svc.refresh_quota(force=force)
        if force:
            c5 = res.get("current_5h") or {}
            wk = res.get("weekly") or {}
            p5 = f"{c5['usage_percentage']}%" if c5.get("usage_percentage") is not None else "-"
            pw = f"{wk['usage_percentage']}%" if wk.get("usage_percentage") is not None else "-"
            self.last_notice = f"{svc.alias} 额度已同步 (5h: {p5} · 周: {pw})"
        return res

    def slot_error_epoch(self, alias: str) -> int:
        slot = self.get_slot(alias)
        return slot.error_epoch if slot is not None else 0

    def _notice_targets_slot(self, alias: str) -> bool:
        notice = self.last_notice or ""
        if not alias or alias not in notice:
            return False
        return any(
            tag in notice
            for tag in ("建议续期", "连续1155", "连续 1211", "上游 1211", "连续上游报错", "503 过载", "上游 1095")
        )

    def record_upstream_success(
        self,
        alias: str,
        *,
        expected_error_epoch: int | None = None,
        model: str = "",
    ) -> bool:
        """Reset error counters, upstream cooldown, and renew hint if no newer fault occurred since start."""
        slot = self.get_slot(alias)
        if slot is None:
            return False
        if expected_error_epoch is not None and slot.error_epoch != expected_error_epoch:
            return False
        mkey = slot.normalize_model_key(model) if model else ""
        had_slot_fault = bool(
            slot.needs_renew
            or slot.consecutive_upstream_errors > 0
            or slot.consecutive_503 > 0
            or slot.service.cooldown_reason in UPSTREAM_COOLDOWN_REASONS
            or (slot.last_error and slot.last_error_code != UPSTREAM_ERROR_1211_CODE)
        )
        if mkey:
            had_model_fault = (mkey in slot.model_cooldowns) or (slot.consecutive_model_1211.get(mkey, 0) > 0)
            slot.model_cooldowns.pop(mkey, None)
            slot.consecutive_model_1211.pop(mkey, None)
        else:
            had_model_fault = bool(slot.model_cooldowns or slot.consecutive_model_1211)
            slot.model_cooldowns.clear()
            slot.consecutive_model_1211.clear()

        if had_slot_fault:
            slot.clear_error_state(clear_upstream_cooldown=True, clear_model_cooldowns=False)
        elif had_model_fault and not slot.has_active_model_cooldown():
            slot.last_error = ""
            slot.last_error_code = None

        had_fault = had_slot_fault or had_model_fault
        if had_fault and not slot.has_active_model_cooldown() and self._notice_targets_slot(slot.alias):
            self.last_notice = f"账号 {slot.alias} 已恢复正常"
        if had_fault:
            self._notify_scheduler()
        return True

    def record_upstream_overloaded(
        self,
        alias: str,
        *,
        retry_after_s: float | None = None,
    ) -> float:
        """Record an upstream HTTP 503 overload and apply exponential backoff cooldown without marking needs_renew."""
        slot = self.get_slot(alias)
        base = max(0.01, float(self.backoff_503_base_s))
        cap = max(base, float(self.backoff_503_max_s))
        if slot is None or slot.service.state is not SessionState.ACTIVE:
            return max(base, float(retry_after_s or 0.0))
        slot.error_epoch += 1
        slot.consecutive_503 += 1
        slot.last_error_code = None
        slot.last_error = format_safe_upstream_error(None, 503)

        step = min(cap, base * (2 ** (slot.consecutive_503 - 1)))
        jitter = random.uniform(0.0, self.pacing_jitter_s) if self.pacing_jitter_s > 0.0 else 0.0
        backoff = min(cap, step + jitter)
        if retry_after_s is not None and float(retry_after_s) > backoff:
            backoff = min(cap * 2.0, float(retry_after_s))

        now = time.monotonic()
        target_until = now + backoff
        prev_until = slot.service.cooldown_until
        slot.service.cooldown_until = max(prev_until, target_until)
        if slot.needs_renew:
            if not slot.service.cooldown_reason:
                slot.service.cooldown_reason = "连续1155·需续期"
        elif prev_until > target_until and slot.service.cooldown_reason:
            pass
        else:
            slot.service.cooldown_reason = UPSTREAM_503_COOLDOWN_REASON
            self.last_notice = f"{slot.alias} 上游 503 过载，退避 {max(1, int(round(backoff)))}s"
        self._notify_scheduler()
        return backoff

    def record_pinned_fault(
        self,
        alias: str,
        *,
        lease_epoch: int,
        error_code: int | None = None,
        http_status: int | None = None,
    ) -> int:
        """Record upstream pressure (1095 / overload) seen on a pinned route; return a Retry-After in 1..60s.

        The first fault of a lease generation halves the account's pinned concurrency (4 -> 2 -> 1); at 1 it
        pauses the account with the 503 backoff, capped at 60s. Faults from leases granted before the last
        reduction only refresh the error summary, so one burst of concurrent failures counts once.
        """
        slot = self.get_slot(alias)
        if slot is None or slot.service.state is not SessionState.ACTIVE:
            return int(PINNED_RETRY_AFTER_S)
        err_code = error_code if type(error_code) is int else None
        http_code = http_status if type(http_status) is int else None
        slot.error_epoch += 1
        slot.last_error_code = err_code
        slot.last_error = format_safe_upstream_error(err_code, http_code)
        slot.pinned_successes = 0
        now = time.monotonic()
        if lease_epoch == slot.pinned_epoch:
            slot.pinned_epoch += 1
            if slot.pinned_capacity() > 1:
                slot.pinned_limit = max(1, slot.pinned_capacity() // 2)
                if not slot.needs_renew:
                    self.last_notice = f"{slot.alias} 上游吃紧，并发降至 {slot.pinned_limit}"
            else:
                slot.pinned_pauses += 1
                step = self.backoff_503_base_s * (2 ** (slot.pinned_pauses - 1))
                pause = min(PINNED_MAX_WAIT_S, self.backoff_503_max_s, step)
                target_until = now + pause
                prev_until = slot.service.cooldown_until
                slot.service.cooldown_until = max(prev_until, target_until)
                if slot.needs_renew:
                    if not slot.service.cooldown_reason:
                        slot.service.cooldown_reason = "连续1155·需续期"
                elif not (prev_until > target_until and slot.service.cooldown_reason):
                    slot.service.cooldown_reason = PINNED_PAUSE_REASON
                    self.last_notice = f"{slot.alias} 上游吃紧，并发 1 仍报错，暂停 {max(1, int(round(pause)))}s"
        self._notify_scheduler()
        ready_at = max(slot.service.cooldown_until, self.slot_earliest_dispatch_at(slot))
        remaining = ready_at - now
        hint = remaining if remaining > 0.0 else PINNED_RETRY_AFTER_S
        return min(int(PINNED_MAX_WAIT_S), max(1, math.ceil(hint)))

    def record_pinned_success(self, alias: str, *, lease_epoch: int) -> None:
        """Count a pinned-route success; every PINNED_RECOVER_SUCCESSES in a row add one step of concurrency."""
        slot = self.get_slot(alias)
        if slot is None:
            return
        slot.pinned_pauses = 0
        cap = slot.service.max_concurrency
        if slot.pinned_limit >= cap or lease_epoch != slot.pinned_epoch:
            return
        slot.pinned_successes += 1
        if slot.pinned_successes >= PINNED_RECOVER_SUCCESSES:
            slot.pinned_successes = 0
            slot.pinned_limit = min(cap, slot.pinned_limit + 1)
            self._notify_scheduler()

    def record_upstream_error(
        self,
        alias: str,
        *,
        error_code: int | None = None,
        http_status: int | None = None,
        model: str = "",
    ) -> bool:
        """Record a safe upstream_error summary and return True when consecutive failures trigger cooldown."""
        slot = self.get_slot(alias)
        if slot is None or slot.service.state is not SessionState.ACTIVE:
            return False
        err_code = error_code if type(error_code) is int else None
        http_code = http_status if type(http_status) is int else None
        slot.error_epoch += 1
        slot.last_error_code = err_code
        slot.last_error = format_safe_upstream_error(err_code, http_code)
        now = time.monotonic()

        if err_code == UPSTREAM_ERROR_1211_CODE:
            mkey = slot.normalize_model_key(model)
            count = slot.consecutive_model_1211.get(mkey, 0) + 1
            slot.consecutive_model_1211[mkey] = count
            cool_s = (
                UPSTREAM_1211_REPEAT_COOLDOWN_S
                if count >= UPSTREAM_1211_COOLDOWN_THRESHOLD
                else UPSTREAM_1211_FIRST_COOLDOWN_S
            )
            prev_model_until = slot.model_cooldowns.get(mkey, 0.0)
            slot.model_cooldowns[mkey] = max(prev_model_until, now + cool_s)
            if not slot.needs_renew:
                label = f"{slot.alias} ({mkey})" if mkey else slot.alias
                if count >= UPSTREAM_1211_COOLDOWN_THRESHOLD:
                    self.last_notice = f"{label} 连续 1211，短退避 {int(cool_s)}s"
                else:
                    self.last_notice = f"{label} 上游 1211，短退避 {int(cool_s)}s"
            self._notify_scheduler()
            return True

        slot.consecutive_upstream_errors += 1
        if err_code == UPSTREAM_ERROR_1155_CODE:
            slot.consecutive_error_1155 += 1
        else:
            slot.consecutive_error_1155 = 0

        prev_until = slot.service.cooldown_until
        if slot.consecutive_error_1155 >= UPSTREAM_1155_COOLDOWN_THRESHOLD:
            slot.service.cooldown_until = max(prev_until, now + UPSTREAM_1155_COOLDOWN_S)
            slot.service.cooldown_reason = "连续1155·需续期"
            slot.needs_renew = True
            slot.renew_reason = "连续1155报错"
            self.last_notice = f"{slot.alias} 连续1155报错已冷却，建议续期: {slot.alias} (↑/↓选中按 F2)"
            self._notify_scheduler()
            return True

        if slot.consecutive_upstream_errors >= UPSTREAM_GENERIC_COOLDOWN_THRESHOLD:
            target_until = now + UPSTREAM_GENERIC_COOLDOWN_S
            slot.service.cooldown_until = max(prev_until, target_until)
            if slot.needs_renew:
                if not slot.service.cooldown_reason:
                    slot.service.cooldown_reason = "连续1155·需续期"
                self.last_notice = f"{slot.alias} {slot.renew_reason or '连续上游报错'}已冷却，建议续期: {slot.alias} (↑/↓选中按 F2)"
            elif prev_until > target_until and slot.service.cooldown_reason:
                pass
            else:
                slot.service.cooldown_reason = "连续上游报错"
                self.last_notice = f"{slot.alias} 连续上游报错已冷却 {int(UPSTREAM_GENERIC_COOLDOWN_S)}s"
            self._notify_scheduler()
            return True

        return False

    def record_subpool_fault(
        self,
        alias: str,
        code: str,
        *,
        error_code: int | None = None,
        http_status: int | None = None,
        model: str = "",
    ) -> None:
        """Record a failover-eligible error seen by a multi-account sub-pool request on one account only.

        Upstream 1095 cools the account by SUBPOOL_1095_COOLDOWN_STEPS_S, one step further per consecutive
        upstream error; a successful generation resets the count. Other errors keep their usual bookkeeping.
        """
        if code == "upstream_overloaded":
            self.record_upstream_overloaded(alias)
            return
        if code != "upstream_error":
            self.record_failover_fault(alias, code, model=model)
            return
        if error_code != UPSTREAM_ERROR_1095_CODE:
            self.record_upstream_error(alias, error_code=error_code, http_status=http_status, model=model)
            return
        slot = self.get_slot(alias)
        if slot is None or slot.service.state is not SessionState.ACTIVE:
            return
        slot.error_epoch += 1
        slot.last_error_code = UPSTREAM_ERROR_1095_CODE
        slot.last_error = format_safe_upstream_error(UPSTREAM_ERROR_1095_CODE)
        slot.consecutive_upstream_errors += 1
        slot.consecutive_error_1155 = 0
        steps = SUBPOOL_1095_COOLDOWN_STEPS_S
        cool_s = steps[min(slot.consecutive_upstream_errors, len(steps)) - 1]
        prev_until = slot.service.cooldown_until
        target_until = time.monotonic() + cool_s
        slot.service.cooldown_until = max(prev_until, target_until)
        if slot.needs_renew:
            if not slot.service.cooldown_reason:
                slot.service.cooldown_reason = "连续1155·需续期"
        elif not (prev_until > target_until and slot.service.cooldown_reason):
            slot.service.cooldown_reason = SUBPOOL_1095_COOLDOWN_REASON
            self.last_notice = f"{slot.alias} 上游 1095，冷却 {int(cool_s)}s"
        self._notify_scheduler()

    def batch_dispatch_at(self, slot: AccountSlot) -> float:
        """Earliest background batch dispatch on a slot: its own pacing plus ``batch_min_interval_s``."""
        at = self.slot_earliest_dispatch_at(slot)
        svc = slot.service
        if self.batch_min_interval_s > 0.0 and (getattr(svc, "_has_dispatched", False) or svc.last_dispatch_at > 0.0):
            at = max(at, svc.last_dispatch_at + self.batch_min_interval_s)
        return at

    def subpool_retry_after_s(self, allowed_aliases: tuple[str, ...], *, model: str = "") -> int:
        """Retry-After (1..60s) for an exhausted scope: when its first account can take batch traffic again."""
        now = time.monotonic()
        waits = [
            max(slot.effective_cooldown_until(model), self.batch_dispatch_at(slot)) - now
            for slot in self.scoped_slots(allowed_aliases)
        ]
        waits = [w for w in waits if w > 0.0]
        hint = min(waits) if waits else PINNED_RETRY_AFTER_S
        return min(int(PINNED_MAX_WAIT_S), max(1, math.ceil(hint)))

    def record_failover_fault(self, failed_alias: str, error_code: str, *, model: str = "") -> AccountSlot | None:
        """Apply cooldown / renew markers to a failed slot without switching accounts."""
        failed = self.get_slot(failed_alias)
        if failed is None:
            return None
        now = time.monotonic()
        if error_code == "rate_limited":
            failed.service.cooldown_until = max(failed.service.cooldown_until, now + 45.0)
            if not failed.needs_renew:
                failed.service.cooldown_reason = "429 限流"
        elif error_code == "usage_limit":
            failed.service.cooldown_until = max(failed.service.cooldown_until, now + 300.0)
            if not failed.needs_renew:
                failed.service.cooldown_reason = "额度耗尽"
        elif error_code in RENEW_TRIGGER_CODES:
            failed.error_epoch += 1
            failed.last_error = error_code
            failed.needs_renew = True
            failed.renew_reason = "会话已失效"
        elif error_code == "upstream_overloaded":
            if failed.service.cooldown_until <= now:
                self.record_upstream_overloaded(failed_alias)
            elif not failed.last_error:
                failed.last_error = format_safe_upstream_error(None, 503)
        elif error_code == "upstream_error":
            if failed.effective_cooldown_until(model) <= now:
                failed.service.cooldown_until = now + UPSTREAM_GENERIC_COOLDOWN_S
                if failed.needs_renew:
                    failed.service.cooldown_reason = "连续1155·需续期"
                else:
                    failed.service.cooldown_reason = "连续上游报错"
            if not failed.last_error:
                failed.last_error = "upstream_error"
        else:
            failed.error_epoch += 1
            failed.last_error = error_code
        return failed

    async def try_failover(
        self,
        failed_alias: str,
        error_code: str,
        model: str = "",
        *,
        allowed_aliases: tuple[str, ...] | None = None,
    ) -> str | None:
        """Mark failed slot cooling/expired and lazily activate the next healthy account within scope."""
        failed = self.record_failover_fault(failed_alias, error_code, model=model)
        is_scoped = allowed_aliases is not None
        candidates = self.scoped_slots(allowed_aliases)

        if not self.auto_failover or len(candidates) <= 1:
            return None

        async with self._switch_lock:
            now = time.monotonic()
            # Another concurrent request may have already switched away from failed_alias (unscoped default pool only).
            if not is_scoped and self.active_alias != failed_alias:
                cur = self.active_slot
                if (
                    cur is not None
                    and cur in candidates
                    and cur.service.state is SessionState.ACTIVE
                    and cur.effective_cooldown_until(model) <= now
                    and (not model or cur.service.supports_model(model) is not False)
                ):
                    return cur.alias

            start_idx = 0
            found_failed = False
            for ix, s in enumerate(candidates):
                if s.alias == failed_alias:
                    start_idx = ix
                    found_failed = True
                    break

            if found_failed:
                ordered = [candidates[(start_idx + offset) % len(candidates)] for offset in range(1, len(candidates))]
            else:
                ordered = [s for s in candidates if s.alias != failed_alias]
            # Prefer clean accounts before accounts already flagged as needing renewal.
            ordered.sort(key=lambda s: 1 if s.effective_renew_state()[0] else 0)
            for cand in ordered:
                if cand.service.state is SessionState.TRIPPED or cand.service.state is SessionState.CLOSED:
                    continue
                if cand.effective_cooldown_until(model) > now:
                    continue
                status = await self.ensure_active(cand.alias)
                if status == "active" and model and cand.service.supports_model(model) is False:
                    continue
                if status == "active":
                    if not is_scoped:
                        self.active_alias = cand.alias
                    self.failover_count += 1
                    status_code_log = (
                        503
                        if error_code == "upstream_overloaded"
                        else (
                            429
                            if error_code in ("rate_limited", "usage_limit")
                            else (502 if error_code == "upstream_error" else 403)
                        )
                    )
                    err_label = (
                        failed.last_error
                        if (failed is not None and error_code in ("upstream_error", "upstream_overloaded") and failed.last_error)
                        else error_code
                    )
                    self.append_log(
                        method="FAIL",
                        path="/v1/chat/completions",
                        account=failed_alias,
                        model="-",
                        status_code=status_code_log,
                        status_text=err_label.upper(),
                        latency_s=0.0,
                        note=f"自动切换 -> {cand.alias} 重试中",
                    )
                    if failed is not None and failed.effective_renew_state()[0]:
                        self.last_notice = f"{failed_alias} ({err_label}) -> 已切至 {cand.alias}；建议续期: {failed_alias} (↑/↓选中按 F2)"
                    else:
                        self.last_notice = f"{failed_alias} ({err_label}) -> 已自动切换至 {cand.alias}"
                    self._notify_scheduler()
                    return cand.alias
        return None

    # ---- GeminiService-compatible delegation methods ----
    def check(self) -> None:
        svc = self.active_service
        if svc is None:
            raise detached(MISSING)
        svc.check()

    @asynccontextmanager
    async def operation(self, *, generate: bool = False, published=None, alias: str | None = None):
        slot = self.get_slot(alias)
        if slot is None:
            raise detached(MISSING)
        async with slot.service.operation(generate=generate, published=published) as ctx:
            yield ctx

    def get_guard_secrets(self) -> tuple[str, ...]:
        slot_tuples = [slot.service.get_guard_secrets() for slot in self.slots]
        if slot_tuples == self._guard_slot_tuples:
            return self._guard_secrets
        merged = tuple(dict.fromkeys(v for sec in slot_tuples for v in sec))
        self._guard_slot_tuples = slot_tuples
        self._guard_secrets = merged
        return merged

    def guard_output(self, text: str) -> None:
        if not text:
            return
        for value in self.get_guard_secrets():
            if value in text:
                raise ValueError("Credential-shaped data in upstream output.")

    async def close(self) -> None:
        task, self._prewarm_task = self._prewarm_task, None
        if task is not None and not task.done():
            task.cancel()
            with suppress(BaseException):
                await task
        for slot in self.slots:
            await slot.service.close()

    # ---- Telemetry helpers ----
    def begin_request(self, req_id: str, model: str, account: str | None = None) -> str:
        acc = account or self.active_alias or "main"
        now = time.monotonic()
        self.traffic_timestamps.append(now)
        self.in_flight[req_id] = {
            "time": time.strftime("%H:%M:%S"),
            "account": acc,
            "model": model,
            "started_at": now,
            "slot_at": None,
            "first_token_at": None,
        }
        return acc

    def mark_slot_acquired(self, req_id: str, alias: str) -> None:
        """Record the account serving a request; the first slot grant ends its queue phase."""
        item = self.in_flight.get(req_id)
        if item is None:
            return
        item["account"] = alias
        if item.get("slot_at") is None:
            item["slot_at"] = time.monotonic()

    def mark_first_token(self, req_id: str) -> None:
        """Record when upstream first returned content; ends the waiting-for-first-token phase."""
        item = self.in_flight.get(req_id)
        if item is None or item.get("first_token_at") is not None:
            return
        now = time.monotonic()
        if item.get("slot_at") is None:
            item["slot_at"] = now
        item["first_token_at"] = now

    @staticmethod
    def _phase_split(item: dict[str, Any], now: float) -> tuple[str, float, float | None, float | None]:
        """Split a request's elapsed time into (phase, queue_s, ttft_s, output_s) up to ``now``."""
        start = item["started_at"]
        slot_at = item.get("slot_at")
        first_at = item.get("first_token_at")
        if slot_at is None:
            return "queue", now - start, None, None
        if first_at is None:
            return "ttft", slot_at - start, now - slot_at, None
        return "output", slot_at - start, first_at - slot_at, now - first_at

    def finish_request(
        self,
        req_id: str,
        *,
        method: str = "POST",
        path: str = "/v1/chat/completions",
        account: str,
        model: str,
        status_code: int,
        status_text: str,
        ttft_s: float | None,
        total_s: float | None,
        note: str = "",
        is_local_title: bool = False,
        tokens_est: int = 0,
        expected_error_epoch: int | None = None,
        wire_chars: int = 0,
    ) -> None:
        item = self.in_flight.pop(req_id, None)
        queue_s = wait_s = output_s = None
        if item is not None and item.get("slot_at") is not None:
            _, queue_s, wait_s, output_s = self._phase_split(item, time.monotonic())
        is_client_cancel = status_code == 499
        self.total_requests += 1
        ok = 200 <= status_code < 400
        if not ok and not is_client_cancel:
            self.failed_requests += 1
        if is_local_title:
            self.local_title_count += 1
        elif not is_client_cancel:
            if total_s is not None and total_s >= 0:
                self.global_latencies.append(total_s)
            if tokens_est > 0:
                self.token_events.append((time.monotonic(), tokens_est))
            if model and model != "-":
                m_low = model.lower()
                if "hydrogen" in m_low:
                    m_bucket = "Hydrogen"
                elif "neon" in m_low:
                    m_bucket = "Neon"
                elif "carbon" in m_low:
                    m_bucket = "Carbon"
                else:
                    m_bucket = model.split("-")[-1].capitalize()
                self.model_counts[m_bucket] = self.model_counts.get(m_bucket, 0) + 1
        slot = self.get_slot(account)
        if slot is not None and not is_local_title and not is_client_cancel:
            slot.service.record_outcome(total_s, ok)
            if ok:
                self.record_upstream_success(
                    account,
                    expected_error_epoch=expected_error_epoch,
                    model=model if model and model != "-" else "",
                )
                if self.fixture_port is None and slot.service.state is SessionState.ACTIVE:
                    slot.service.schedule_idle_quota_refresh(delay_s=5.0)
        self.append_log(
            method=method,
            path=path,
            account=account,
            model=model,
            status_code=status_code,
            status_text=status_text,
            ttft_s=ttft_s,
            latency_s=total_s,
            note=note,
            tokens_est=tokens_est,
            queue_s=queue_s,
            wait_s=wait_s,
            output_s=output_s,
            wire_chars=wire_chars,
        )

    def _in_flight_view(self, item: dict[str, Any], now: float) -> dict[str, Any]:
        phase, queue_s, ttft_s, output_s = self._phase_split(item, now)
        return {
            "time": item["time"],
            "account": item["account"],
            "model": item["model"],
            "elapsed_s": round(now - item["started_at"], 1),
            "phase": phase,
            "queue_s": round(queue_s, 1),
            "ttft_s": None if ttft_s is None else round(ttft_s, 1),
            "output_s": None if output_s is None else round(output_s, 1),
        }

    def append_log(
        self,
        *,
        method: str,
        path: str,
        account: str,
        model: str,
        status_code: int,
        status_text: str,
        latency_s: float | None = None,
        ttft_s: float | None = None,
        note: str = "",
        tokens_est: int = 0,
        queue_s: float | None = None,
        wait_s: float | None = None,
        output_s: float | None = None,
        wire_chars: int = 0,
    ) -> None:
        self.event_log.append({
            "time": time.strftime("%H:%M:%S"),
            "method": method,
            "path": path,
            "account": account,
            "model": model,
            "status_code": status_code,
            "status": status_text,
            "ttft_s": ttft_s,
            "total_s": latency_s,
            "note": note,
            "tokens_est": tokens_est,
            "queue_s": queue_s,
            "wait_s": wait_s,
            "output_s": output_s,
            "wire_chars": wire_chars,
        })

    def clear_logs(self) -> None:
        self.event_log.clear()
        self.last_notice = "已清空界面请求日志"

    def sparkline_buckets(self, buckets: int = 20, window_s: float = 60.0) -> list[int]:
        now = time.monotonic()
        cutoff = now - window_s
        step = window_s / buckets
        counts = [0] * buckets
        for ts in self.traffic_timestamps:
            if ts >= cutoff:
                idx = min(buckets - 1, max(0, int((ts - cutoff) / step)))
                counts[idx] += 1
        return counts

    def _p95_latency(self) -> float | None:
        if not self.global_latencies:
            return None
        ordered = sorted(self.global_latencies)
        idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
        return round(ordered[idx], 2)

    def snapshot(self, *, include_model_fields: bool = True) -> dict[str, Any]:
        now = time.monotonic()
        uptime_s = max(0, int(now - self.started_at))
        cutoff = now - 60.0
        global_rpm = sum(1 for ts in self.traffic_timestamps if ts >= cutoff)
        recent_tokens = sum(tkn for ts, tkn in self.token_events if ts >= cutoff)
        tokens_per_sec = round(recent_tokens / 60.0, 1) if recent_tokens > 0 else 0.0

        active_svc = self.active_service
        slot_badges = [s.status_badge() for s in self.slots]
        active_count = sum(1 for b in slot_badges if b == "ACTIVE")
        cooling_count = sum(1 for b in slot_badges if b == "COOL")
        expired_count = sum(1 for b in slot_badges if b == "EXPIRED")
        idle_count = sum(1 for b in slot_badges if b == "IDLE")
        auth_count = sum(1 for b in slot_badges if b == "AUTH")
        closed_count = sum(1 for b in slot_badges if b == "CLOSED")
        healthy_count = active_count + idle_count
        pool_health_pct = round((healthy_count / len(self.slots)) * 100.0, 1) if self.slots else 0.0

        all_lat = list(self.global_latencies) or [lat for s in self.slots for lat in s.service.latencies]
        avg_lat = round(sum(all_lat) / len(all_lat), 2) if all_lat else None
        p95_lat = self._p95_latency()
        err_rate = round((self.failed_requests / self.total_requests) * 100.0, 2) if self.total_requests > 0 else 0.0
        succ_rate = round(100.0 - err_rate, 2) if self.total_requests > 0 else 100.0

        total_slot_reqs = sum(s.service.total_requests for s in self.slots)
        active_healthy_n = max(1, active_count)

        accounts_out = []
        renew_aliases: list[str] = []
        for idx, (slot, badge) in enumerate(zip(self.slots, slot_badges), 1):
            svc = slot.service
            needs_renew, renew_reason = slot.effective_renew_state(badge)
            if needs_renew:
                renew_aliases.append(slot.alias)
            if total_slot_reqs > 0:
                share_pct = int(round((svc.total_requests / total_slot_reqs) * 100))
            elif badge == "ACTIVE":
                share_pct = int(round(100 / active_healthy_n)) if self.load_balance else (100 if slot.alias == self.active_alias else 0)
            else:
                share_pct = 0
            accounts_out.append({
                "index": idx,
                "alias": slot.alias,
                "is_active": slot.alias == self.active_alias,
                "status": badge,
                "tier": svc.tier_label or "",
                "tier_source": svc.tier_source,
                "tier_id": svc.tier_id,
                "tier_capacity": svc.tier_capacity,
                "models": svc.model_names(),
                "models_locked": svc.locked_model_names(),
                "model_fields": svc.model_fields() if include_model_fields else {},
                "quota": svc.quota_summary(),
                "rpm": svc.rpm(),
                "avg_latency_s": svc.avg_latency_s(),
                "success_rate": svc.success_rate(),
                "total_requests": svc.total_requests,
                "route_share_pct": share_pct,
                "active_generations": svc.active_generations,
                "max_concurrency": svc.max_concurrency,
                "min_interval_s": self.effective_min_interval_s(slot.alias),
                "cooldown_s": svc.cooldown_remaining_s(),
                "cooldown_reason": svc.cooldown_reason,
                "model_cooldowns": slot.active_model_cooldowns(now=now),
                "last_error": slot.last_error,
                "consecutive_upstream_errors": slot.consecutive_upstream_errors,
                "consecutive_503": slot.consecutive_503,
                "last_error_code": slot.last_error_code,
                "needs_renew": needs_renew,
                "renew_reason": renew_reason,
                "reserved": slot.alias in self.reserved_aliases,
            })

        total_model_hits = sum(self.model_counts.values())
        model_dist = (
            [
                {"name": name, "pct": int(round((cnt / total_model_hits) * 100))}
                for name, cnt in sorted(self.model_counts.items(), key=lambda kv: -kv[1])[:4]
            ]
            if total_model_hits > 0
            else []
        )

        keepalive_in_s = (
            max(0, int(active_svc.next_keepalive_at - now))
            if (active_svc and active_svc.next_keepalive_at > 0)
            else None
        )
        return {
            "status": "RUNNING" if (active_svc and active_svc.state is SessionState.ACTIVE) else "DEGRADED",
            "host": "127.0.0.1",
            "port": self.port,
            "uptime_s": uptime_s,
            "proxy": active_svc.local_proxy_label() if active_svc else "直连",
            "active_alias": self.active_alias,
            "active_accounts": active_count,
            "cooling_accounts": cooling_count,
            "expired_accounts": expired_count,
            "idle_accounts": idle_count,
            "authenticating_accounts": auth_count,
            "closed_accounts": closed_count,
            "total_accounts": len(self.slots),
            "renew_accounts": renew_aliases,
            "renew_needed_count": len(renew_aliases),
            "pool_health_pct": pool_health_pct,
            "auto_failover": self.auto_failover,
            "load_balance": self.load_balance,
            "failover_count": self.failover_count,
            "rpm": global_rpm,
            "tokens_per_sec": tokens_per_sec,
            "avg_latency_s": avg_lat,
            "p95_latency_s": p95_lat,
            "total_requests": self.total_requests,
            "failed_requests": self.failed_requests,
            "queued_requests": self._queued_total,
            "batch_min_interval_s": self.batch_min_interval_s,
            "batch_text_anchor_set": bool(self.batch_text_anchor),
            "reserved_accounts": sorted(self.reserved_aliases),
            "error_rate": err_rate,
            "success_rate": succ_rate,
            "local_title_count": self.local_title_count,
            "keepalive_in_s": keepalive_in_s,
            "active_quota": active_svc.quota_summary() if active_svc else {},
            "accounts": accounts_out,
            "model_distribution": model_dist,
            "sparkline_60s": self.sparkline_buckets(20, 60.0),
            "braille_60s": self.sparkline_buckets(60, 60.0),
            "in_flight": [self._in_flight_view(item, now) for item in self.in_flight.values()],
            "recent_logs": list(self.event_log)[-40:],
            "notice": self.last_notice,
        }
