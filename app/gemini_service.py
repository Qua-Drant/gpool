"""Own one authenticated client, decouple session state transitions from stateless generation."""

from __future__ import annotations

import asyncio
from collections import deque
import time
from contextlib import asynccontextmanager
from enum import Enum, auto
from typing import Any
from urllib.parse import urlsplit

from gemini_webapi import GeminiClient
from gemini_webapi.constants import COOKIE_1PSID, COOKIE_1PSIDTS
from gemini_webapi.utils import extract_cookie_value
from gemini_webapi.utils.local_transport import get_extra_cookies, set_extra_cookies

from .errors import BLOCKED, FAILED, MISSING, UpstreamError, circuit_open, classify_upstream, detached
from .model_selection import served_name, supports_model


class SessionState(Enum):
    AWAITING_OPERATOR = auto()
    AUTHENTICATING = auto()
    ACTIVE = auto()
    TRIPPED = auto()
    CLOSED = auto()


class GeminiService:
    def __init__(self, fixture_port: int | None, *, alias: str = "main"):
        self.fixture_port = fixture_port
        self.alias = alias
        self.state = SessionState.AWAITING_OPERATOR
        self.error = MISSING
        self.client: GeminiClient | None = None
        self._extra_cookies: dict[str, str] = {}
        self.lock = asyncio.Lock()
        self.gen_sem = asyncio.Semaphore(2)
        self.active_generations = 0
        self.idle_event = asyncio.Event()
        self.idle_event.set()
        self.rotate_at = 0.0
        self.next_keepalive_at = 0.0
        self.last_used_at = 0.0
        self.first_fault_pending = False
        self.closed_to_reconnects = False
        self.keepalive_task: asyncio.Task | None = None
        self._quota_debounce_task: asyncio.Task | None = None

        # Per-account runtime telemetry & web quota state (strictly in-memory)
        self.total_requests = 0
        self.failed_requests = 0
        self.latencies: deque[float] = deque(maxlen=20)
        self.req_timestamps: deque[float] = deque(maxlen=200)
        self.cooldown_until = 0.0
        self.cooldown_reason = ""
        self.tier_label = ""
        # Raw plan signals behind tier_label: Google's usage plan id and the model capacity flag.
        self.tier_id: int | None = None
        self.tier_capacity: int | None = None
        self.tier_source = ""
        # Listed models this session's upstream answers only with its canned error reply (see mark_model_unserved).
        self.unserved_models: set[str] = set()
        self.usage_info: dict[str, Any] = {}
        self.quotas: dict[str, Any] = {}
        self.quota_updated_str = ""
        self._quota_mono = 0.0
        self._quota_lock = asyncio.Lock()

    async def _keepalive_loop(self) -> None:
        """Keep HTTP/2 TLS connection warm every 180s (inside GFE ~4m idle drop) and rotate cookies every 540s."""
        next_rotate = time.monotonic() + 540.0
        while True:
            self.next_keepalive_at = time.monotonic() + 180.0
            await asyncio.sleep(180.0)
            await self.idle_event.wait()
            async with self.lock:
                if self.state is not SessionState.ACTIVE or self.client is None:
                    return
                if self.active_generations > 0:
                    continue
                now = time.monotonic()
                need_rotate = now >= next_rotate
                recently_active = self.last_used_at > 0 and (now - self.last_used_at) < 140.0
                if recently_active and not need_rotate:
                    continue
                try:
                    if need_rotate and extract_cookie_value(self.client.cookies, COOKIE_1PSIDTS):
                        await asyncio.wait_for(self.client.rotate_cookies(), timeout=15.0)
                        next_rotate = time.monotonic() + 540.0
                        self.rotate_at = next_rotate
                    elif hasattr(self.client, "_sync_activity"):
                        await asyncio.wait_for(self.client._sync_activity(), timeout=10.0)
                        if need_rotate:
                            next_rotate = time.monotonic() + 540.0
                            self.rotate_at = next_rotate
                    else:
                        await asyncio.wait_for(self.client._fetch_user_status(), timeout=12.0)
                        if need_rotate:
                            next_rotate = time.monotonic() + 540.0
                            self.rotate_at = next_rotate
                except Exception:
                    pass

    def schedule_idle_quota_refresh(self, delay_s: float = 5.0) -> None:
        """Debounce background quota refresh until account is idle >= delay_s, avoiding burst-pacing collisions."""
        if self.fixture_port is not None or self.state is not SessionState.ACTIVE:
            return
        if self._quota_mono > 0 and (time.monotonic() - self._quota_mono) < 180.0:
            return
        old = self._quota_debounce_task
        if old is not None and not old.done():
            old.cancel()

        async def _runner() -> None:
            try:
                await asyncio.sleep(delay_s)
                if self.state is not SessionState.ACTIVE or self.active_generations > 0:
                    return
                if self.last_used_at > 0 and (time.monotonic() - self.last_used_at) < (delay_s - 0.2):
                    return
                await self.refresh_quota(force=False)
            except asyncio.CancelledError:
                pass

        self._quota_debounce_task = asyncio.create_task(_runner())

    async def _close(self) -> None:
        for attr in ("keepalive_task", "_quota_debounce_task"):
            task = getattr(self, attr, None)
            setattr(self, attr, None)
            if task is not None:
                task.cancel()
        client, self.client = self.client, None
        if client is not None:
            await client.close()

    @staticmethod
    def _tier_from_capacity(capacity: int | None) -> str:
        if capacity is None:
            return ""
        if capacity == 4:
            return "PLUS"
        if capacity in (2, 3):
            return "PRO"
        return "FREE"

    def _detect_tier(self) -> None:
        """Derive the plan label from the latest signals every time, so a label they no longer support never lingers.

        Google's usage plan id wins when it maps to a known plan, except that it reports the same id for PRO and
        PLUS accounts: the Plus-only capability flag (capacity 4) then decides. Without a usage plan id the
        capacity flag decides alone.
        """
        models = (self.client.list_models() or []) if self.client is not None else []
        capacity = getattr(models[0], "capacity", None) if models else None
        self.tier_capacity = capacity if type(capacity) is int else None
        usage_tier = self.usage_info.get("tier") if isinstance(self.usage_info.get("tier"), dict) else {}
        tier_id = usage_tier.get("id")
        self.tier_id = tier_id if type(tier_id) is int else None
        usage_label = usage_tier.get("label")
        model_label = self._tier_from_capacity(self.tier_capacity)
        if usage_label and not (usage_label == "PRO" and model_label == "PLUS"):
            self.tier_label, self.tier_source = str(usage_label), "usage"
        elif model_label:
            self.tier_label, self.tier_source = model_label, "models"
        else:
            self.tier_label, self.tier_source = "", ""

    def supports_model(self, requested: str) -> bool | None:
        """Whether this account can serve the model; None while it is not active and its models are unknown."""
        client = self.client
        if self.state is not SessionState.ACTIVE or client is None or not requested:
            return None
        if not supports_model(client, requested):
            return False
        return served_name(client, requested) not in self.unserved_models

    def model_names(self) -> list[str]:
        """Models this account can serve: the discovered list minus the ones its upstream proved it does not serve."""
        client = self.client
        if self.state is not SessionState.ACTIVE or client is None:
            return []
        return [m.model_name for m in (client.list_models() or []) if m.model_name not in self.unserved_models]

    def mark_model_unserved(self, requested: str) -> str | None:
        """Stop routing a model here after the upstream answered it only with its canned error reply.

        Google's model list can include a model the account's plan cannot use, with no flag the client reads; the
        upstream then replies with a short canned error instead of an answer. The mark lasts until the next
        authorization, which discovers the models again.
        """
        client = self.client
        name = served_name(client, requested) if client is not None else None
        if name:
            self.unserved_models.add(name)
        return name

    async def authorize(
        self,
        psid: str,
        psidts: str,
        *,
        extra_cookies: dict[str, str] | None = None,
    ) -> str:
        async with self.lock:
            if self.state is SessionState.CLOSED:
                return "closed"
            await self._close()
            self.state = SessionState.AUTHENTICATING
            self.first_fault_pending = False
            self.closed_to_reconnects = False
            self.cooldown_until = 0.0
            self.cooldown_reason = ""
            # A new session may belong to a different plan: never carry the previous plan signals over.
            self.usage_info = {}
            self.unserved_models = set()
            self._detect_tier()
            if extra_cookies is not None:
                self._extra_cookies = {
                    k: v for k, v in extra_cookies.items() if k and v and k not in (COOKIE_1PSID, COOKIE_1PSIDTS)
                }
            candidate = GeminiClient(
                psid,
                psidts,
                fixture_port=self.fixture_port,
                extra_cookies=self._extra_cookies if extra_cookies is not None else None,
            )
            try:
                await candidate.init(timeout=60.0, watchdog_timeout=300.0, auto_refresh=False, verbose=False)
                candidate.timeout = 300.0
                candidate.watchdog_timeout = 300.0
                if candidate.client is not None:
                    candidate.client.timeout = 300.0
            except Exception as exc:
                self.error = classify_upstream(exc)
                self.state = SessionState.TRIPPED
                self.first_fault_pending = self.error.status_code == 429
                return self.error.code
            except BaseException:
                self.error = FAILED
                self.state = SessionState.TRIPPED
                await candidate.close()
                raise
            self.client = candidate
            self._detect_tier()
            self.rotate_at = time.monotonic() + 600
            self.next_keepalive_at = time.monotonic() + 540
            self.state = SessionState.ACTIVE
            if self.fixture_port is None:
                self.keepalive_task = asyncio.create_task(self._keepalive_loop())
            return "active"

    async def refresh_quota(self, *, force: bool = False) -> dict[str, Any]:
        """Lazily query Gemini's web usage/quota RPC without risking active generation or tripping the session."""
        if self.fixture_port is not None or self.state is not SessionState.ACTIVE or self.client is None:
            return self.quota_summary()
        now = time.monotonic()
        if not force and self._quota_mono > 0 and (now - self._quota_mono) < 180.0:
            return self.quota_summary()
        if self._quota_lock.locked():
            return self.quota_summary()
        async with self._quota_lock:
            client = self.client
            if self.state is not SessionState.ACTIVE or client is None:
                return self.quota_summary()
            try:
                if hasattr(client, "_fetch_usage_info"):
                    await asyncio.wait_for(client._fetch_usage_info(), timeout=12.0)
                    if client.usage_info:
                        self.usage_info = dict(client.usage_info)
                    self._detect_tier()
                if not self.usage_info or (
                    self.usage_info.get("current_5h") is None and self.usage_info.get("weekly") is None
                ):
                    if hasattr(client, "_fetch_quota"):
                        await asyncio.wait_for(client._fetch_quota(flash=True, advanced=True), timeout=12.0)
                        if client.quotas:
                            self.quotas = {
                                k: v for k, v in client.quotas.items() if k != "usage_info"
                            }
                self._quota_mono = time.monotonic()
                self.quota_updated_str = time.strftime("%H:%M:%S")
            except Exception:
                # Never trip an active session just because a non-critical usage RPC failed.
                self._quota_mono = time.monotonic()
        return self.quota_summary()

    def quota_summary(self) -> dict[str, Any]:
        u = self.usage_info or {}
        c5 = u.get("current_5h") if isinstance(u.get("current_5h"), dict) else None
        wk = u.get("weekly") if isinstance(u.get("weekly"), dict) else None
        fallback = []
        for qk, qv in (self.quotas or {}).items():
            if isinstance(qv, dict) and "label" in qv:
                fallback.append({
                    "id": qk,
                    "label": qv.get("label"),
                    "usage_percentage": qv.get("usage_percentage"),
                    "remaining": qv.get("remaining"),
                    "total": qv.get("total"),
                    "reset_time": qv.get("reset_time"),
                })
        return {
            "tier": self.tier_label or (u.get("tier") or {}).get("label") or "",
            "current_5h": c5,
            "weekly": wk,
            "ai_credits_remaining": u.get("ai_credits_remaining"),
            "fallback": fallback[:4],
            "updated_at": self.quota_updated_str,
        }

    def record_outcome(self, latency_s: float | None, ok: bool) -> None:
        now = time.monotonic()
        self.total_requests += 1
        self.req_timestamps.append(now)
        if not ok:
            self.failed_requests += 1
        if latency_s is not None and latency_s >= 0:
            self.latencies.append(latency_s)

    def rpm(self) -> int:
        cutoff = time.monotonic() - 60.0
        return sum(1 for ts in self.req_timestamps if ts >= cutoff)

    def avg_latency_s(self) -> float | None:
        if not self.latencies:
            return None
        return round(sum(self.latencies) / len(self.latencies), 2)

    def success_rate(self) -> float | None:
        if self.total_requests <= 0:
            return None
        return round(((self.total_requests - self.failed_requests) / self.total_requests) * 100.0, 1)

    def cooldown_remaining_s(self) -> int:
        rem = self.cooldown_until - time.monotonic()
        return int(rem) if rem > 0 else 0

    def local_proxy_label(self) -> str:
        if self.client and self.client.client is not None:
            p = getattr(self.client.client, "local_proxy", None)
            if p:
                parsed = urlsplit(str(p))
                if parsed.hostname:
                    return f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname
                return str(p).replace("http://", "")
        return "直连"

    def check(self) -> None:
        if self.state is not SessionState.ACTIVE:
            if self.first_fault_pending:
                self.first_fault_pending = False
                raise detached(self.error)
            if self.closed_to_reconnects or self.error.status_code == 429 or self.error is BLOCKED:
                raise circuit_open(self.error)
            raise detached(self.error)

    async def _trip(self, error: UpstreamError, *, published: bool) -> None:
        self.error = error
        self.first_fault_pending = False
        self.closed_to_reconnects = published
        self.state = SessionState.TRIPPED
        await self._close()
        if not self._extra_cookies:
            set_extra_cookies(None)

    def _is_transient_fault(self, exc: Exception, error: UpstreamError) -> bool:
        is_cred_leak = isinstance(exc, ValueError) and "Credential-shaped" in str(exc)
        if is_cred_leak:
            return False
        allowed = (
            {"model_unavailable", "rate_limited", "usage_limit", "upstream_timeout", "upstream_error"}
            if self.fixture_port is None
            else {"model_unavailable"}
        )
        return error.code in allowed

    @asynccontextmanager
    async def operation(self, *, generate: bool = False, published=None):
        if published is None:
            published = [False]
        if not generate:
            async with self.lock:
                self.check()
                try:
                    yield self.client, published
                except (GeneratorExit, asyncio.CancelledError):
                    raise
                except Exception as exc:
                    error = classify_upstream(exc)
                    if self._is_transient_fault(exc, error):
                        raise detached(error) from None
                    await self._trip(error, published=published[0])
                    raise detached(error) from None
            return

        async with self.gen_sem:
            async with self.lock:
                self.check()
                if self.active_generations == 0 and time.monotonic() >= self.rotate_at:
                    if extract_cookie_value(self.client.cookies, COOKIE_1PSIDTS):
                        if self.fixture_port is None and (self._extra_cookies or get_extra_cookies()):
                            try:
                                await asyncio.wait_for(self.client.rotate_cookies(), timeout=10.0)
                            except Exception:
                                pass
                        else:
                            await asyncio.wait_for(self.client.rotate_cookies(), timeout=10.0)
                    self.rotate_at = time.monotonic() + 600
                client = self.client
                self.active_generations += 1
                self.last_used_at = time.monotonic()
                self.idle_event.clear()
            try:
                yield client, published
            except (GeneratorExit, asyncio.CancelledError):
                raise
            except Exception as exc:
                error = classify_upstream(exc)
                if self._is_transient_fault(exc, error):
                    raise detached(error) from None
                async with self.lock:
                    if self.client is client and self.state is SessionState.ACTIVE:
                        await self._trip(error, published=published[0])
                raise detached(error) from None
            finally:
                async with self.lock:
                    self.active_generations = max(0, self.active_generations - 1)
                    self.last_used_at = time.monotonic()
                    if self.active_generations == 0:
                        self.idle_event.set()

    async def close(self) -> None:
        async with self.lock:
            self.state = SessionState.CLOSED
            self.error = BLOCKED
            await self._close()
            self._extra_cookies.clear()
            set_extra_cookies(None)

    async def verify_rotation(self) -> str:
        if self.fixture_port is None:
            return "disabled"
        try:
            async with self.operation() as (client, _):
                before = extract_cookie_value(client.cookies, COOKIE_1PSIDTS)
                await client.rotate_cookies()
                after = extract_cookie_value(client.cookies, COOKIE_1PSIDTS)
                return "rotated_in_memory" if before and after and before != after else "rotation_unchanged"
        except UpstreamError as exc:
            return exc.code

    def guard_output(self, text: str) -> None:
        extra = self._extra_cookies or get_extra_cookies()
        if self.client and any(
            value and value in text
            for value in (
                self.client.access_token,
                extract_cookie_value(self.client.cookies, COOKIE_1PSID),
                extract_cookie_value(self.client.cookies, COOKIE_1PSIDTS),
                extra.get("OSID"),
                extra.get("__Secure-OSID"),
            )
        ):
            raise ValueError("Credential-shaped data in upstream output.")
