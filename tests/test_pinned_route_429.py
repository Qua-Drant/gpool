"""Offline regression tests for single-account (pinned) routes under upstream pressure.

A pinned route (one alias in the path or header scope) cannot fail over, so busy, cooling and
overloaded states must surface as 429 + Retry-After (<= 60s) instead of 502/503, and upstream
faults shrink the account's concurrency adaptively instead of freezing it for a long cooldown.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from gemini_webapi.exceptions import APIError
import httpx
import pytest

from app import generation
from app.errors import UpstreamError
from app.gemini_service import SessionState
from app.generation import ToolContext, run_generation
from app.main import create_app
from app.pool import (
    PINNED_MAX_WAIT_S,
    PINNED_RECOVER_SUCCESSES,
    AccountPool,
)
from app.tools import ToolChoice
from app.translation import PromptBundle

MODEL = "gemini-4-hydrogen"
MODELS = (MODEL, "gemini-neon")
ERR_1095 = 1095
TOKEN = "f" * 64


def _output(text: str) -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts="", images=[], videos=[], media=[])


class _FakeChat:
    def __init__(self, cid: str) -> None:
        self.cid = cid
        self.metadata = [cid]


class _UpstreamMock:
    """Mock upstream: scripted steps, or a capacity limit beyond which it answers 1095."""

    def __init__(self, alias: str, *, script: list | None = None, capacity: int | None = None,
                 work_s: float = 0.05, fail_s: float = 0.02) -> None:
        self.alias = alias
        self.script = list(script or [])
        self.capacity = capacity
        self.work_s = work_s
        self.fail_s = fail_s
        self.in_flight = 0
        self.calls = 0
        self.access_token = f"tok-{alias}"
        self.cookies = httpx.Cookies()
        self.client = None
        self._models = [
            SimpleNamespace(model_name=m, is_available=True, locked=False, capacity=2) for m in MODELS
        ]

    def list_models(self):
        return list(self._models)

    def resolve_model(self, name: str):
        for m in self._models:
            if m.model_name == name:
                return m
        raise ValueError(f"unknown model {name}")

    def start_chat(self, *, model):
        return _FakeChat(f"{self.alias}-chat")

    async def close(self) -> None:
        return None

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, chat=None):
        self.calls += 1
        self.in_flight += 1
        try:
            if self.capacity is not None:
                if self.in_flight > self.capacity:
                    await asyncio.sleep(self.fail_s)
                    raise APIError("over capacity", error_code=ERR_1095)
                await asyncio.sleep(self.work_s)
                return _output(f"ok-{self.calls}")
            step = self.script.pop(0) if self.script else "ok"
            if isinstance(step, BaseException):
                raise step
            return _output(step)
        finally:
            self.in_flight -= 1


def _make_pool(alt2: _UpstreamMock, **kwargs) -> AccountPool:
    opts = dict(
        fixture_port=None,
        port=48963,
        per_account_concurrency=4,
        max_queue_depth=24,
        queue_timeout_s=1.0,
        backoff_503_base_s=0.05,
        backoff_503_max_s=0.2,
        reserved_accounts=("alt2",),
    )
    opts.update(kwargs)
    pool = AccountPool(**opts)
    now = time.monotonic()
    for idx, (alias, client) in enumerate((("main", _UpstreamMock("main")), ("alt2", alt2))):
        slot = pool.add_slot(alias, f"psid-{alias}", f"ts-{alias}", {})
        slot.service.client = client
        slot.service.state = SessionState.ACTIVE
        slot.service.rotate_at = now + 3600.0
        slot.service.last_used_at = now - (2 - idx) * 20.0
        slot.service._detect_tier()
    return pool


def _http(pool: AccountPool) -> httpx.AsyncClient:
    app = create_app(token=TOKEN, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963")


_HEADERS = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {TOKEN}"}
_BODY = {"model": MODEL, "stream": False, "messages": [{"role": "user", "content": "translate this"}]}


async def _post_pinned(http: httpx.AsyncClient) -> httpx.Response:
    return await http.post("/a/alt2/v1/chat/completions", headers=_HEADERS, json=_BODY)


def _assert_200_or_429(responses: list[httpx.Response]) -> None:
    for r in responses:
        assert r.status_code in (200, 429), (r.status_code, r.text)
        if r.status_code == 429:
            retry_after = int(r.headers["retry-after"])
            assert 1 <= retry_after <= 60


def _bundle() -> PromptBundle:
    return PromptBundle(prompt="FULL PROMPT", minimal_prompt="MINIMAL PROMPT")


def _tools() -> ToolContext:
    return ToolContext(specs=[], choice=ToolChoice(), read_target=None)


@pytest.fixture(autouse=True)
def _clean_chat_cache():
    generation._CHAT_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()


# ---- 1. Five concurrent pinned requests against an upstream that only holds two ----

async def test_five_concurrent_pinned_requests_get_only_200_or_429():
    upstream = _UpstreamMock("alt2", capacity=2)
    pool = _make_pool(upstream)
    async with _http(pool) as http:
        responses = await asyncio.gather(*(_post_pinned(http) for _ in range(5)))

    _assert_200_or_429(responses)
    codes = [r.status_code for r in responses]
    assert 200 in codes
    assert 429 in codes
    for r in responses:
        if r.status_code == 429:
            assert r.json()["error"]["code"] == "upstream_busy"
    # Two failures from the same burst halve the limit once (4 -> 2), not twice.
    slot = pool.get_slot("alt2")
    assert slot.pinned_limit == 2
    # The pinned route never spilled onto the default pool account.
    assert pool.get_slot("main").service.client.calls == 0


# ---- 2. Consecutive upstream 1095 on a pinned route ----

async def test_consecutive_1095_returns_429_and_halves_concurrency():
    upstream = _UpstreamMock("alt2", script=[APIError("busy", error_code=ERR_1095)] * 5 + ["done"])
    pool = _make_pool(upstream)
    slot = pool.get_slot("alt2")
    limits = []
    async with _http(pool) as http:
        responses = []
        for _ in range(6):
            responses.append(await _post_pinned(http))
            limits.append(slot.pinned_limit)

    _assert_200_or_429(responses)
    assert [r.status_code for r in responses] == [429] * 5 + [200]
    assert limits[:3] == [2, 1, 1]
    # Errors never escalate into the long generic cooldown on a pinned route.
    assert slot.consecutive_upstream_errors == 0
    assert slot.service.cooldown_remaining_s() == 0
    assert upstream.calls == 6


async def test_pinned_upstream_overload_503_maps_to_429():
    upstream = _UpstreamMock("alt2", script=[APIError("overload", status_code=503), "after"])
    pool = _make_pool(upstream)
    async with _http(pool) as http:
        first = await _post_pinned(http)
        second = await _post_pinned(http)
    _assert_200_or_429([first, second])
    assert first.status_code == 429
    assert first.json()["error"]["code"] == "upstream_busy"
    assert second.status_code == 200


# ---- 3. Requests arriving while the pinned account is cooling ----

async def test_requests_during_adaptive_pause_queue_instead_of_failing():
    # Three 1095s take the limit 4 -> 2 -> 1 and then pause the account briefly.
    upstream = _UpstreamMock("alt2", script=[APIError("busy", error_code=ERR_1095)] * 3)
    pool = _make_pool(upstream, backoff_503_base_s=0.15, backoff_503_max_s=0.3, queue_timeout_s=0.3)
    slot = pool.get_slot("alt2")
    async with _http(pool) as http:
        for _ in range(3):
            assert (await _post_pinned(http)).status_code == 429
        assert slot.pinned_limit == 1
        assert slot.service.cooldown_until > time.monotonic()

        t0 = time.monotonic()
        responses = await asyncio.gather(*(_post_pinned(http) for _ in range(3)))
        waited = time.monotonic() - t0

    _assert_200_or_429(responses)
    assert responses[0].status_code == 200
    assert waited >= 0.1  # queued through the pause rather than failing at once


async def test_long_cooldown_on_pinned_route_returns_429_capped_at_60s():
    upstream = _UpstreamMock("alt2", script=["never"])
    pool = _make_pool(upstream, queue_timeout_s=90.0)
    pool.record_failover_fault("alt2", "usage_limit")  # 300s account cooldown
    async with _http(pool) as http:
        r = await _post_pinned(http)
    _assert_200_or_429([r])
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "account_busy"
    assert int(r.headers["retry-after"]) == 60
    assert upstream.calls == 0


# ---- 4. Queue limits on a pinned route: at most 60s, busy answers are 429 ----

async def test_pinned_queue_timeout_and_queue_full_return_429():
    upstream = _UpstreamMock("alt2", capacity=1, work_s=0.4)
    pool = _make_pool(upstream, per_account_concurrency=1, queue_timeout_s=0.08, max_queue_depth=1)
    async with _http(pool) as http:
        first = asyncio.create_task(_post_pinned(http))
        await asyncio.sleep(0.02)
        queued = asyncio.create_task(_post_pinned(http))
        await asyncio.sleep(0.01)
        overflow = await _post_pinned(http)
        timed_out = await queued
        ok = await first

    _assert_200_or_429([ok, timed_out, overflow])
    assert ok.status_code == 200
    assert timed_out.status_code == 429
    assert overflow.status_code == 429
    assert {timed_out.json()["error"]["code"], overflow.json()["error"]["code"]} == {"account_busy"}


def test_pinned_queue_budget_never_exceeds_60s():
    assert PINNED_MAX_WAIT_S == 60.0
    assert AccountPool(queue_timeout_s=90.0).pinned_queue_budget_s() == 60.0
    assert AccountPool(queue_timeout_s=30.0).pinned_queue_budget_s() == 30.0
    assert AccountPool(queue_timeout_s=0.0).pinned_queue_budget_s() == 60.0


def test_adaptive_pause_retry_after_capped_at_60s_with_production_backoff():
    pool = AccountPool(backoff_503_base_s=8.0, backoff_503_max_s=60.0)
    slot = pool.add_slot("alt2", "p", "t", {})
    slot.service.state = SessionState.ACTIVE
    retry_afters = []
    for _ in range(10):
        retry_afters.append(pool.record_pinned_fault("alt2", lease_epoch=slot.pinned_epoch))
    assert all(1 <= ra <= 60 for ra in retry_afters)
    assert slot.service.cooldown_remaining_s() <= 60


# ---- 5. Recovery: consecutive successes add concurrency back step by step ----

def test_successes_restore_concurrency_gradually():
    pool = AccountPool(per_account_concurrency=4)
    slot = pool.add_slot("alt2", "p", "t", {})
    slot.service.state = SessionState.ACTIVE
    pool.record_pinned_fault("alt2", lease_epoch=slot.pinned_epoch)
    pool.record_pinned_fault("alt2", lease_epoch=slot.pinned_epoch)
    assert slot.pinned_limit == 1

    seen = []
    for _ in range(PINNED_RECOVER_SUCCESSES * 3):
        pool.record_pinned_success("alt2", lease_epoch=slot.pinned_epoch)
        seen.append(slot.pinned_limit)
    assert seen[PINNED_RECOVER_SUCCESSES - 1] == 2
    assert seen[2 * PINNED_RECOVER_SUCCESSES - 1] == 3
    assert seen[-1] == 4

    # A success from a lease granted before the last reduction does not count.
    pool.record_pinned_fault("alt2", lease_epoch=slot.pinned_epoch)
    stale = slot.pinned_epoch - 1
    for _ in range(PINNED_RECOVER_SUCCESSES):
        pool.record_pinned_success("alt2", lease_epoch=stale)
    assert slot.pinned_limit == 2


# ---- 6. Unscoped default pool keeps its existing contract ----

async def test_unscoped_route_keeps_502_for_1095():
    pool = _make_pool(_UpstreamMock("alt2"), reserved_accounts=())
    pool.get_slot("main").service.client.script = [APIError("busy", error_code=ERR_1095)]
    pool.load_balance = False
    pool.auto_failover = False
    with pytest.raises(UpstreamError) as exc:
        await run_generation(pool, MODEL, _bundle(), _tools())
    assert exc.value.status_code == 502
    assert pool.get_slot("main").pinned_limit == 4
