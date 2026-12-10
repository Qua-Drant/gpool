"""Multi-account pool manager with lazy activation, hot-switching, auto-failover, and live metrics."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
import os
import time
from typing import Any

from .errors import MISSING, UpstreamError, detached
from .gemini_service import GeminiService, SessionState

FAILOVER_ELIGIBLE_CODES = frozenset({
    "rate_limited",
    "usage_limit",
    "session_expired",
    "server_verification_required",
    "session_circuit_open",
})

UPSTREAM_ERROR_1155_CODE = 1155
UPSTREAM_1155_COOLDOWN_THRESHOLD = 2
UPSTREAM_GENERIC_COOLDOWN_THRESHOLD = 3
UPSTREAM_1155_COOLDOWN_S = 120.0
UPSTREAM_GENERIC_COOLDOWN_S = 90.0
RENEW_TRIGGER_CODES = frozenset({"session_expired", "auth_error"})
UPSTREAM_COOLDOWN_REASONS = frozenset({"连续1155·需续期", "连续上游报错"})


def format_safe_upstream_error(error_code: int | None = None, http_status: int | None = None) -> str:
    """Format a safe, numeric-only upstream error summary (never raw upstream text, cookies, or prompts)."""
    if type(error_code) is int:
        return f"upstream_error({error_code})"
    if type(http_status) is int:
        return f"upstream_error(http_{http_status})"
    return "upstream_error"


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
    last_error_code: int | None = None
    needs_renew: bool = False
    renew_reason: str = ""
    error_epoch: int = 0

    def clear_error_state(self, *, clear_upstream_cooldown: bool = True) -> None:
        self.last_error = ""
        self.consecutive_upstream_errors = 0
        self.consecutive_error_1155 = 0
        self.last_error_code = None
        self.needs_renew = False
        self.renew_reason = ""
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


class AccountPool:
    """Drop-in facade compatible with GeminiService while managing multiple isolated Google accounts."""

    def __init__(
        self,
        *,
        fixture_port: int | None = None,
        auto_failover: bool = True,
        load_balance: bool = True,
        port: int = 48963,
    ):
        self.fixture_port = fixture_port
        self.auto_failover = auto_failover
        self.load_balance = load_balance
        self.port = port
        self.slots: list[AccountSlot] = []
        self._by_alias: dict[str, AccountSlot] = {}
        self.active_alias: str = ""
        self._switch_lock = asyncio.Lock()
        self._prewarm_task: asyncio.Task | None = None
        self._guard_slot_tuples: list[tuple[str, ...]] = []
        self._guard_secrets: tuple[str, ...] = ()
        self._guard_max_secret_len: int = 0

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

    def add_slot(self, alias: str, psid: str, psidts: str, jar: dict[str, str]) -> AccountSlot:
        clean_alias = (alias or "main").strip()[:24] or "main"
        svc = GeminiService(self.fixture_port, alias=clean_alias)
        slot = AccountSlot(alias=clean_alias, psid=psid, psidts=psidts, jar=dict(jar or {}), service=svc)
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
        if preferred and preferred in self._by_alias:
            self.active_alias = preferred
        elif self.slots:
            self.active_alias = self.slots[0].alias
        if not self.active_alias:
            return "missing_psid"
        status = await self.ensure_active(self.active_alias)
        if status == "active":
            self.last_notice = f"活跃账号: {self.active_alias} · 监听 127.0.0.1:{self.port}"
            return "active"
        # If preferred slot failed and auto_failover is enabled, try standby slots before giving up.
        if self.auto_failover and len(self.slots) > 1:
            for slot in self.slots:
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
                self.last_notice = f"当前已是活跃账号: {target.alias}"
                return True, "active"
            status = await self.ensure_active(target.alias)
            if status == "active":
                prev = self.active_alias
                target.service.cooldown_until = 0.0
                target.service.cooldown_reason = ""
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

    async def switch_by_index(self, one_based_index: int) -> tuple[bool, str]:
        if 1 <= one_based_index <= len(self.slots):
            return await self.switch_to(self.slots[one_based_index - 1].alias)
        self.last_notice = f"槽位 {one_based_index} 不存在（当前共 {len(self.slots)} 个账号）"
        return False, "out_of_range"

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

    def accounts_without_model(self, model: str) -> list[str]:
        """Active accounts whose discovered models cannot serve the requested model."""
        return [s.alias for s in self.slots if model and s.service.supports_model(model) is False]

    async def _wake_standby_for(self, model: str) -> AccountSlot | None:
        """Activate idle standby accounts in order until one can serve the model."""
        for slot in self.slots:
            if slot.service.state is not SessionState.AWAITING_OPERATOR or not slot.psid:
                continue
            if await self.ensure_active(slot.alias) == "active" and slot.service.supports_model(model) is not False:
                return slot
        return None

    async def select_account_for_request(self, sticky_alias: str | None = None, model: str = "") -> str:
        """Select optimal account: multi-turn sticky owner first, then LRU staggered load-balancing across healthy slots.

        Accounts whose discovered models cannot serve the requested model are skipped. Only when no account
        can serve it does the request go to an account anyway, which then reports the model as unavailable.
        """

        def serves(slot: AccountSlot) -> bool:
            return not model or slot.service.supports_model(model) is not False

        def healthy(slot: AccountSlot) -> bool:
            return slot.service.state is SessionState.ACTIVE and slot.service.cooldown_remaining_s() == 0

        if sticky_alias:
            sticky = self.get_slot(sticky_alias)
            if sticky is not None and healthy(sticky) and serves(sticky):
                return sticky.alias

        if not self.load_balance or len(self.slots) <= 1:
            cur = self.active_slot
            if cur is not None and healthy(cur) and serves(cur):
                return cur.alias
            if model and len(self.slots) > 1 and (self.auto_failover or cur is None or not serves(cur)):
                other = next((s for s in self.slots if healthy(s) and serves(s)), None)
                if other is None:
                    other = await self._wake_standby_for(model)
                if other is not None:
                    return other.alias
            return self.active_alias

        now = time.monotonic()
        all_healthy = [s for s in self.slots if healthy(s)]
        healthy_active = [s for s in all_healthy if serves(s)]
        if not healthy_active and model:
            woken = await self._wake_standby_for(model)
            if woken is not None:
                healthy_active = [woken]
            else:
                # No account can serve the model: let one report it as unavailable.
                healthy_active = all_healthy
        # If every active slot is busy or was used within Google's ~10s anti-burst window, lazily wake one IDLE standby.
        needs_stagger = (not healthy_active) or all(
            s.service.active_generations > 0 or (s.service.last_used_at > 0 and (now - s.service.last_used_at) < 10.0)
            for s in healthy_active
        )
        if needs_stagger:
            idle_cand = next(
                (s for s in self.slots if s.service.state is SessionState.AWAITING_OPERATOR and s.psid),
                None,
            )
            if idle_cand is not None:
                st = await self.ensure_active(idle_cand.alias)
                if st == "active" and serves(idle_cand):
                    healthy_active.append(idle_cand)
                    self.append_log(
                        method="SYS",
                        path="/pool/balance",
                        account=idle_cand.alias,
                        model="-",
                        status_code=200,
                        status_text="warmed",
                        latency_s=0.0,
                        note=f"多号轮流已自动激活备用号 {idle_cand.alias}",
                    )

        if not healthy_active:
            return self.active_alias

        chosen = min(
            healthy_active,
            key=lambda s: (s.service.active_generations, s.service.last_used_at),
        )
        self.active_alias = chosen.alias
        return chosen.alias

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
        return any(tag in notice for tag in ("建议续期", "连续1155", "连续上游报错"))

    def record_upstream_success(self, alias: str, *, expected_error_epoch: int | None = None) -> bool:
        """Reset error counters, upstream cooldown, and renew hint if no newer fault occurred since start."""
        slot = self.get_slot(alias)
        if slot is None:
            return False
        if expected_error_epoch is not None and slot.error_epoch != expected_error_epoch:
            return False
        had_fault = bool(
            slot.needs_renew
            or slot.last_error
            or slot.consecutive_upstream_errors > 0
            or slot.service.cooldown_reason in UPSTREAM_COOLDOWN_REASONS
        )
        slot.clear_error_state(clear_upstream_cooldown=True)
        if had_fault and self._notice_targets_slot(slot.alias):
            self.last_notice = f"账号 {slot.alias} 已恢复正常"
        return True

    def record_upstream_error(
        self,
        alias: str,
        *,
        error_code: int | None = None,
        http_status: int | None = None,
    ) -> bool:
        """Record a safe upstream_error summary and return True when consecutive failures trigger cooldown."""
        slot = self.get_slot(alias)
        if slot is None or slot.service.state is not SessionState.ACTIVE:
            return False
        err_code = error_code if type(error_code) is int else None
        http_code = http_status if type(http_status) is int else None
        slot.error_epoch += 1
        slot.consecutive_upstream_errors += 1
        slot.last_error_code = err_code
        slot.last_error = format_safe_upstream_error(err_code, http_code)
        if err_code == UPSTREAM_ERROR_1155_CODE:
            slot.consecutive_error_1155 += 1
        else:
            slot.consecutive_error_1155 = 0

        now = time.monotonic()
        if slot.consecutive_error_1155 >= UPSTREAM_1155_COOLDOWN_THRESHOLD:
            slot.service.cooldown_until = max(slot.service.cooldown_until, now + UPSTREAM_1155_COOLDOWN_S)
            slot.service.cooldown_reason = "连续1155·需续期"
            slot.needs_renew = True
            slot.renew_reason = "连续1155报错"
            self.last_notice = f"{slot.alias} 连续1155报错已冷却，建议续期: {slot.alias} (↑/↓选中按 F2)"
            return True

        if slot.consecutive_upstream_errors >= UPSTREAM_GENERIC_COOLDOWN_THRESHOLD:
            slot.service.cooldown_until = max(slot.service.cooldown_until, now + UPSTREAM_GENERIC_COOLDOWN_S)
            if slot.needs_renew:
                slot.service.cooldown_reason = "连续1155·需续期"
                self.last_notice = f"{slot.alias} 连续1155报错已冷却，建议续期: {slot.alias} (↑/↓选中按 F2)"
            else:
                slot.service.cooldown_reason = "连续上游报错"
                self.last_notice = f"{slot.alias} 连续上游报错已冷却 {int(UPSTREAM_GENERIC_COOLDOWN_S)}s"
            return True

        return False

    def record_failover_fault(self, failed_alias: str, error_code: str) -> AccountSlot | None:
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
        elif error_code == "upstream_error":
            if failed.service.cooldown_remaining_s() == 0:
                failed.service.cooldown_until = now + UPSTREAM_GENERIC_COOLDOWN_S
                failed.service.cooldown_reason = "连续1155·需续期" if failed.needs_renew else "连续上游报错"
            if not failed.last_error:
                failed.last_error = "upstream_error"
        else:
            failed.error_epoch += 1
            failed.last_error = error_code
        return failed

    async def try_failover(self, failed_alias: str, error_code: str, model: str = "") -> str | None:
        """Mark failed slot cooling/expired and lazily activate the next healthy account if Auto-Failover is ON."""
        failed = self.record_failover_fault(failed_alias, error_code)

        if not self.auto_failover or len(self.slots) <= 1:
            return None

        async with self._switch_lock:
            # Another concurrent request may have already switched away from failed_alias.
            if self.active_alias != failed_alias:
                cur = self.active_slot
                if (
                    cur is not None
                    and cur.service.state is SessionState.ACTIVE
                    and cur.service.cooldown_remaining_s() == 0
                    and (not model or cur.service.supports_model(model) is not False)
                ):
                    return cur.alias

            start_idx = 0
            for ix, s in enumerate(self.slots):
                if s.alias == failed_alias:
                    start_idx = ix
                    break

            ordered = [self.slots[(start_idx + offset) % len(self.slots)] for offset in range(1, len(self.slots))]
            # Prefer clean accounts before accounts already flagged as needing renewal.
            ordered.sort(key=lambda s: 1 if s.effective_renew_state()[0] else 0)
            for cand in ordered:
                if cand.service.state is SessionState.TRIPPED or cand.service.state is SessionState.CLOSED:
                    continue
                if cand.service.cooldown_remaining_s() > 0:
                    continue
                status = await self.ensure_active(cand.alias)
                if status == "active" and model and cand.service.supports_model(model) is False:
                    continue
                if status == "active":
                    self.active_alias = cand.alias
                    self.failover_count += 1
                    status_code_log = (
                        429
                        if error_code in ("rate_limited", "usage_limit")
                        else (502 if error_code == "upstream_error" else 403)
                    )
                    err_label = (
                        failed.last_error
                        if (failed is not None and error_code == "upstream_error" and failed.last_error)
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
        self._guard_max_secret_len = max((len(v) for v in merged), default=0)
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
        }
        return acc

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
    ) -> None:
        self.in_flight.pop(req_id, None)
        self.total_requests += 1
        ok = 200 <= status_code < 400
        if not ok:
            self.failed_requests += 1
        if is_local_title:
            self.local_title_count += 1
        else:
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
        if slot is not None and not is_local_title:
            slot.service.record_outcome(total_s, ok)
            if ok:
                self.record_upstream_success(account, expected_error_epoch=expected_error_epoch)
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
        )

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
                "cooldown_s": svc.cooldown_remaining_s(),
                "cooldown_reason": svc.cooldown_reason,
                "last_error": slot.last_error,
                "consecutive_upstream_errors": slot.consecutive_upstream_errors,
                "last_error_code": slot.last_error_code,
                "needs_renew": needs_renew,
                "renew_reason": renew_reason,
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
            "error_rate": err_rate,
            "success_rate": succ_rate,
            "local_title_count": self.local_title_count,
            "keepalive_in_s": keepalive_in_s,
            "active_quota": active_svc.quota_summary() if active_svc else {},
            "accounts": accounts_out,
            "model_distribution": model_dist,
            "sparkline_60s": self.sparkline_buckets(20, 60.0),
            "braille_60s": self.sparkline_buckets(60, 60.0),
            "in_flight": [
                {
                    "time": item["time"],
                    "account": item["account"],
                    "model": item["model"],
                    "elapsed_s": round(now - item["started_at"], 1),
                }
                for item in self.in_flight.values()
            ],
            "recent_logs": list(self.event_log)[-40:],
            "notice": self.last_notice,
        }
