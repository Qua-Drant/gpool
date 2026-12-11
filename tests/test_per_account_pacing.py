"""Offline regression tests for per-account minimum dispatch interval and concurrency overrides."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
import time
from types import SimpleNamespace

from gemini_webapi.constants import COOKIE_1PSID, COOKIE_1PSIDTS
from gemini_webapi.exceptions import APIError
import httpx
import pytest

from app import generation
from app.__main__ import _build_pool_from_payload
from app.gemini_service import SessionState
from app.main import create_app
from app.pool import (
    PINNED_RECOVER_SUCCESSES,
    AccountPool,
)
from app.tui import Palette, UIState, render_frame

MODEL_COMMON = "gemini-4-hydrogen"
MODEL_PRO = "gemini-neon"
MODELS = (MODEL_COMMON, MODEL_PRO)
ERR_1095 = 1095
TOKEN = "a" * 64
HEADERS = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {TOKEN}"}


def _output(text: str) -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts="", images=[], videos=[], media=[])


class _FakeChat:
    def __init__(self, cid: str) -> None:
        self.cid = cid
        self.metadata = [cid]


class _VirtualClock:
    """Deterministic monotonic clock advancing across scheduler waits without real wall-clock sleeps."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta_s: float) -> None:
        if delta_s > 0.0:
            self.now += delta_s


def _install_virtual_clock(monkeypatch: pytest.MonkeyPatch, start: float = 1000.0) -> _VirtualClock:
    clock = _VirtualClock(start=start)
    for target in (
        "app.pool.time.monotonic",
        "app.gemini_service.time.monotonic",
        "app.generation.time.monotonic",
        "app.openai_api.time.monotonic",
    ):
        monkeypatch.setattr(target, clock)

    async def _fake_wait_for(coro, timeout):
        task = asyncio.ensure_future(coro)
        await asyncio.sleep(0)
        if task.done():
            return task.result()
        clock.advance(max(0.0, float(timeout or 0.0)))
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        raise asyncio.TimeoutError()

    monkeypatch.setattr("app.pool.asyncio.wait_for", _fake_wait_for)
    return clock


class _ScriptedMockClient:
    """Offline mock client recording dispatch timestamps and peak concurrency."""

    def __init__(
        self,
        alias: str,
        script: list | None = None,
        *,
        clock: _VirtualClock | None = None,
    ) -> None:
        self.alias = alias
        self.script = list(script or [])
        self.clock = clock
        self.calls = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.dispatch_times: list[float] = []
        self.access_token = f"tok-{alias}"
        self.cookies = httpx.Cookies()
        self.client = None
        self._models = [
            SimpleNamespace(model_name=m, is_available=True, locked=False, capacity=2)
            for m in MODELS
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

    async def _step(self):
        self.calls += 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        now_ts = self.clock() if self.clock is not None else time.monotonic()
        self.dispatch_times.append(now_ts)
        try:
            item = self.script.pop(0) if self.script else f"{self.alias}-ok-{self.calls}"
            if isinstance(item, tuple) and item[0] == "advance":
                if self.clock is not None:
                    self.clock.advance(float(item[1]))
                    await asyncio.sleep(0)
                else:
                    await asyncio.sleep(float(item[1]))
                item = item[2]
            if isinstance(item, tuple) and item[0] == "wait_event":
                await item[1].wait()
                item = item[2]
            if isinstance(item, BaseException):
                raise item
            return item
        finally:
            self.in_flight -= 1

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, chat=None):
        res = await self._step()
        if isinstance(res, list):
            return _output(res[-1])
        return _output(str(res))

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, chat=None):
        res = await self._step()
        chunks = res if isinstance(res, list) else [str(res)]
        for piece in chunks:
            if isinstance(piece, BaseException):
                raise piece
            yield _output(piece)


def _build_test_pool(
    specs: list[tuple[str, list | None]],
    *,
    clock: _VirtualClock | None = None,
    **pool_kwargs,
) -> tuple[AccountPool, dict[str, _ScriptedMockClient]]:
    pool = AccountPool(fixture_port=None, port=48963, **pool_kwargs)
    clients: dict[str, _ScriptedMockClient] = {}
    now = clock() if clock is not None else time.monotonic()
    for idx, (alias, script) in enumerate(specs):
        slot = pool.add_slot(alias, f"psid-{alias}", f"ts-{alias}", {})
        client = _ScriptedMockClient(alias, script, clock=clock)
        slot.service.client = client
        slot.service.state = SessionState.ACTIVE
        slot.service.rotate_at = now + 3600.0
        slot.service.last_used_at = now - (len(specs) - idx) * 20.0
        slot.service._detect_tier()
        clients[alias] = client
    return pool, clients


def _http_client(pool: AccountPool) -> httpx.AsyncClient:
    app = create_app(token=TOKEN, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963")


def _chat_body(*, stream: bool = False, text: str = "hello") -> dict:
    return {
        "model": MODEL_COMMON,
        "stream": stream,
        "messages": [{"role": "user", "content": text}],
    }


@pytest.fixture(autouse=True)
def _clean_chat_cache():
    generation._CHAT_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()


# ---- 1. Environment variable parsing (0, invalid, negative, NaN/Inf, case-insensitivity, warnings) ----

def test_env_parsing_min_interval_and_concurrency_overrides_with_warnings(monkeypatch, caplog):
    monkeypatch.setenv("GPOOL_MIN_INTERVAL_S", "2.0")
    monkeypatch.setenv("GPOOL_ACCOUNT_CONCURRENCY", "3")
    monkeypatch.setenv(
        "GPOOL_ACCOUNT_MIN_INTERVAL_S",
        " Batch = 35 , fast = 0 , slow = 12.5 , neg = -5 , bad_nan = NaN , "
        "bad_inf = inf , bad_ninf = -inf , broken = abc , missing_eq , =10 , bad$alias = 5 ",
    )
    monkeypatch.setenv(
        "GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES",
        " BATCH = 1 , Work = 2 , zero = 0 , neg = -2 , frac = 1.5 , bad_nan = nan , broken = xyz , empty = ",
    )
    monkeypatch.setenv("GPOOL_RESERVED_ACCOUNTS", "batch")

    payload = {
        "accounts": [
            {"alias": alias, "cookie": json.dumps({COOKIE_1PSID: f"p-{alias}", COOKIE_1PSIDTS: f"t-{alias}"})}
            for alias in ("main", "batch", "fast", "slow", "work")
        ]
    }

    with caplog.at_level(logging.WARNING):
        pool, _ = _build_pool_from_payload(48963, payload)

    assert pool.effective_min_interval_s("batch") == 35.0
    assert pool.effective_min_interval_s("BATCH") == 35.0
    assert pool.effective_min_interval_s("fast") == 0.0
    assert pool.effective_min_interval_s("slow") == 12.5
    assert pool.effective_min_interval_s("work") == 2.0
    assert pool.effective_min_interval_s("main") == 2.0

    assert pool.effective_max_concurrency("batch") == 1
    assert pool.get_slot("batch").service.max_concurrency == 1
    assert pool.get_slot("batch").pinned_limit == 1
    assert pool.get_slot("work").service.max_concurrency == 2
    assert pool.get_slot("work").pinned_limit == 2
    assert pool.get_slot("main").service.max_concurrency == 3
    assert pool.get_slot("fast").service.max_concurrency == 3

    warn_messages = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert any("GPOOL_ACCOUNT_MIN_INTERVAL_S" in m for m in warn_messages)
    assert any("GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES" in m for m in warn_messages)
    assert any(row["path"] == "/pool/config" and row["status"] == "warn" for row in pool.event_log)

    # Direct parser unit checks & bare AccountPool() zero-pacing guarantee.
    from app.pool import parse_account_concurrency_overrides, parse_account_min_intervals

    assert parse_account_min_intervals("") == {}
    assert parse_account_concurrency_overrides("   ") == {}
    bare = AccountPool()
    assert bare.min_interval_s == 0.0
    assert bare.effective_min_interval_s("batch") == 0.0
    assert bare.account_min_interval_s == {}
    assert bare.account_concurrency_overrides == {}


# ---- 2. 35s dispatch interval from last_dispatch_at: short waits, long skips extra wait, jitter never shrinks ----

async def test_short_generation_waits_35s_from_last_dispatch_and_long_generation_skips_extra_wait(monkeypatch):
    clock = _install_virtual_clock(monkeypatch, start=1000.0)
    pool, clients = _build_test_pool(
        [
            ("main", None),
            (
                "batch",
                [
                    ("advance", 4.0, "short-1"),
                    ("advance", 42.0, "long-2"),
                    ("advance", 1.0, "after-long-3"),
                ],
            ),
        ],
        clock=clock,
        per_account_concurrency=2,
        min_interval_s=2.0,
        pacing_jitter_s=0.0,
        post_finish_gap_s=0.5,
        max_queue_depth=16,
        queue_timeout_s=90.0,
        reserved_accounts=("batch",),
        account_min_interval_s={"batch": 35.0},
        account_concurrency_overrides={"batch": 1},
    )

    async with _http_client(pool) as http:
        # 1) Dispatched at t=1000.0, finishes at t=1004.0 (< 35s).
        r1 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="p1"))
        assert r1.status_code == 200
        assert r1.json()["choices"][0]["message"]["content"] == "short-1"
        assert clock() == pytest.approx(1004.0)

        # 2) Arrives at t=1005.0 -> must wait smoothly until t=1035.0 (35s since t=1000.0 dispatch) and return 200.
        clock.advance(1.0)
        r2 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="p2"))
        assert r2.status_code == 200
        assert r2.json()["choices"][0]["message"]["content"] == "long-2"
        # Dispatched at t=1035.0, ran for 42.0s -> finished at t=1077.0 (already > 1035 + 35 = 1070).
        assert clients["batch"].dispatch_times[1] == pytest.approx(1035.0)
        assert clock() == pytest.approx(1077.0)

        # 3) Arrives immediately at t=1077.0 -> elapsed since last_dispatch_at (1035.0) is 42s >= 35s,
        # so only the standard post_finish_gap_s (0.5s) applies -> dispatches at t=1077.5, NOT 1077 + 35!
        r3 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="p3"))
        assert r3.status_code == 200
        assert r3.json()["choices"][0]["message"]["content"] == "after-long-3"
        assert clients["batch"].dispatch_times[2] == pytest.approx(1077.5)

    assert clients["main"].calls == 0


async def test_jitter_only_adds_and_never_shortens_35s_min_interval(monkeypatch):
    clock = _install_virtual_clock(monkeypatch, start=500.0)
    # Include 0.0, positive values, and even a synthetic negative sample to verify clamping >= 0.
    jitter_samples = iter([0.0, 0.25, -0.2, 0.4, 0.1])
    monkeypatch.setattr("app.pool.random.uniform", lambda _a, _b: next(jitter_samples))

    pool, clients = _build_test_pool(
        [("batch", [("advance", 1.0, f"ok-{i}") for i in range(5)])],
        clock=clock,
        per_account_concurrency=1,
        pacing_jitter_s=0.4,
        post_finish_gap_s=0.0,
        queue_timeout_s=90.0,
        account_min_interval_s={"batch": 35.0},
    )

    async with _http_client(pool) as http:
        for i in range(5):
            resp = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text=f"j{i}"))
            assert resp.status_code == 200

    dispatches = clients["batch"].dispatch_times
    assert len(dispatches) == 5
    gaps = [b - a for a, b in zip(dispatches, dispatches[1:])]
    for gap in gaps:
        assert gap >= 35.0
    assert gaps[0] == pytest.approx(35.0)
    assert gaps[1] == pytest.approx(35.25)
    assert gaps[2] == pytest.approx(35.0)
    assert gaps[3] == pytest.approx(35.4)


async def test_interval_exceeding_pinned_queue_budget_returns_429_account_busy_without_spillover(monkeypatch):
    clock = _install_virtual_clock(monkeypatch, start=3000.0)
    pool, clients = _build_test_pool(
        [("main", None), ("batch", ["first-ok", "must-not-run"])],
        clock=clock,
        queue_timeout_s=20.0,  # min(20, 60) = 20s budget < 35s interval
        reserved_accounts=("batch",),
        account_min_interval_s={"batch": 35.0},
        account_concurrency_overrides={"batch": 1},
    )

    async with _http_client(pool) as http:
        r1 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="one"))
        assert r1.status_code == 200
        clock.advance(1.0)
        r2 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="two"))
        assert r2.status_code == 429
        assert r2.json()["error"]["code"] == "account_busy"
        assert 1 <= int(r2.headers["retry-after"]) <= 60

    assert clients["batch"].calls == 1
    assert clients["main"].calls == 0


# ---- 3. Per-account concurrency override caps initial pinned_limit and consecutive recovery ceiling ----

async def test_concurrency_override_1_caps_pinned_limit_initial_and_after_12_consecutive_wins():
    pool, clients = _build_test_pool(
        [
            ("main", None),
            ("batch", [f"b-{i}" for i in range(12)]),
            ("work", [APIError("busy", error_code=ERR_1095)] + [f"w-{i}" for i in range(12)]),
        ],
        per_account_concurrency=4,
        queue_timeout_s=5.0,
        backoff_503_base_s=0.05,
        backoff_503_max_s=0.2,
        account_concurrency_overrides={"batch": 1, "work": 2},
    )

    batch_slot = pool.get_slot("batch")
    work_slot = pool.get_slot("work")
    main_slot = pool.get_slot("main")
    assert main_slot.service.max_concurrency == 4
    assert main_slot.pinned_limit == 4
    assert batch_slot.service.max_concurrency == 1
    assert batch_slot.pinned_limit == 1
    assert batch_slot.pinned_capacity() == 1
    assert work_slot.service.max_concurrency == 2
    assert work_slot.pinned_limit == 2

    async with _http_client(pool) as http:
        for _ in range(12):
            resp = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body())
            assert resp.status_code == 200
            assert batch_slot.pinned_limit == 1
            assert batch_slot.pinned_capacity() == 1

        # Verify override=2 shrinks 2 -> 1 on 1095 and recovers at most back to 2 (never 4) across 12 wins.
        r_fault = await http.post("/a/work/v1/chat/completions", headers=HEADERS, json=_chat_body())
        assert r_fault.status_code == 429
        assert work_slot.pinned_limit == 1
        for _ in range(max(12, PINNED_RECOVER_SUCCESSES * 4)):
            r_ok = await http.post("/a/work/v1/chat/completions", headers=HEADERS, json=_chat_body())
            assert r_ok.status_code == 200
        assert work_slot.pinned_limit == 2
        assert work_slot.pinned_capacity() == 2

    assert clients["batch"].max_in_flight == 1


# ---- 4. After upstream 1095/overload, next request waits max(cooldown_until, last_dispatch_at + min_interval_s) ----

@pytest.mark.parametrize(
    ("backoff_base_s", "expected_second_dispatch"),
    [
        (8.0, 1035.0),   # cooldown_until = 1002 + 8 = 1010 < 1000 + 35 = 1035 -> waits until 1035.0
        (45.0, 1047.0),  # cooldown_until = 1002 + 45 = 1047 > 1000 + 35 = 1035 -> waits until 1047.0
    ],
)
async def test_1095_waits_max_of_cooldown_and_min_interval_without_spillover(
    monkeypatch,
    backoff_base_s: float,
    expected_second_dispatch: float,
):
    clock = _install_virtual_clock(monkeypatch, start=1000.0)
    pool, clients = _build_test_pool(
        [
            ("main", None),
            (
                "batch",
                [
                    ("advance", 2.0, APIError("busy-1095", error_code=ERR_1095)),
                    ("advance", 1.0, "recovered-ok"),
                ],
            ),
        ],
        clock=clock,
        per_account_concurrency=2,
        pacing_jitter_s=0.0,
        post_finish_gap_s=0.5,
        queue_timeout_s=90.0,
        backoff_503_base_s=backoff_base_s,
        backoff_503_max_s=60.0,
        reserved_accounts=("batch",),
        account_min_interval_s={"batch": 35.0},
        account_concurrency_overrides={"batch": 1},
    )

    async with _http_client(pool) as http:
        # 1st request dispatches at t=1000.0, fails with 1095 at t=1002.0 -> 429 upstream_busy.
        r1 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="try1"))
        assert r1.status_code == 429
        assert r1.json()["error"]["code"] == "upstream_busy"
        assert 1 <= int(r1.headers["retry-after"]) <= 60

        # 2nd request arrives at t=1003.0 -> queues smoothly until max(cooldown_until, 1000 + 35) and returns 200.
        clock.advance(1.0)
        r2 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="try2"))
        assert r2.status_code == 200
        assert r2.json()["choices"][0]["message"]["content"] == "recovered-ok"

    assert clients["batch"].dispatch_times == [pytest.approx(1000.0), pytest.approx(expected_second_dispatch)]
    assert clients["main"].calls == 0


# ---- 5. Synergy with GPOOL_RESERVED_ACCOUNTS without blocking /v1 or streaming on other accounts ----

async def test_reserved_35s_paced_slot_never_blocks_default_pool_or_streaming_routes():
    pool, clients = _build_test_pool(
        [
            ("main", [["main-sync-ok"]]),
            ("work", [["work-stream-head ", "work-stream-head work-stream-tail"], ["work-scoped-ok"]]),
            ("batch", ["batch-first", "batch-second-should-stay-queued"]),
        ],
        per_account_concurrency=2,
        min_interval_s=0.0,
        max_queue_depth=8,
        queue_timeout_s=90.0,
        reserved_accounts=("batch",),
        account_min_interval_s={"batch": 35.0},
        account_concurrency_overrides={"batch": 1},
    )

    async with _http_client(pool) as http:
        # Fire first batch request so batch enters its real 35s pacing window.
        r_b1 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="b1"))
        assert r_b1.status_code == 200

        # Enqueue second batch request (genuinely waiting on its 35s interval in the background).
        queued_batch = asyncio.create_task(
            http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="b2"))
        )
        await asyncio.sleep(0.03)
        assert not queued_batch.done()
        assert pool._queued_by_scope.get("batch") == 1

        # While batch is waiting, default /v1 non-streaming, /v1 SSE streaming, and /a/work/v1 complete immediately.
        t0 = time.monotonic()
        r_def = await http.post("/v1/chat/completions", headers=HEADERS, json=_chat_body(stream=False, text="d1"))
        assert r_def.status_code == 200
        assert r_def.json()["choices"][0]["message"]["content"] == "main-sync-ok"

        async with http.stream(
            "POST",
            "/v1/chat/completions",
            headers=HEADERS,
            json=_chat_body(stream=True, text="d2"),
        ) as s_resp:
            assert s_resp.status_code == 200
            sse_text = (await s_resp.aread()).decode("utf-8")
        assert "work-stream-tail" in sse_text
        assert "data: [DONE]" in sse_text

        r_work = await http.post("/a/work/v1/chat/completions", headers=HEADERS, json=_chat_body(text="w1"))
        assert r_work.status_code == 200
        assert r_work.json()["choices"][0]["message"]["content"] == "work-scoped-ok"
        assert (time.monotonic() - t0) < 1.0

        # Cancel background queued batch task cleanly.
        queued_batch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued_batch
        await asyncio.sleep(0.02)

    assert clients["batch"].calls == 1
    assert pool._queued_total == 0


# ---- 6. Client disconnect during 35s pacing wait returns 499 without advancing last_dispatch_at or cooling ----

async def test_disconnect_during_35s_pacing_wait_returns_499_without_advancing_timer_or_cooling(monkeypatch):
    pool, clients = _build_test_pool(
        [("main", None), ("batch", ["first-ok", "third-ok"])],
        per_account_concurrency=1,
        pacing_jitter_s=0.0,
        post_finish_gap_s=0.0,
        max_queue_depth=8,
        queue_timeout_s=90.0,
        reserved_accounts=("batch",),
        account_min_interval_s={"batch": 35.0},
        account_concurrency_overrides={"batch": 1},
    )
    disconnected = {"flag": False}

    async def _fake_is_disconnected(self) -> bool:
        return disconnected["flag"]

    monkeypatch.setattr("starlette.requests.Request.is_disconnected", _fake_is_disconnected)
    batch_slot = pool.get_slot("batch")

    async with _http_client(pool) as http:
        r1 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="req1"))
        assert r1.status_code == 200
        saved_last_dispatch = batch_slot.service.last_dispatch_at
        saved_next_dispatch = batch_slot.service.next_dispatch_at
        assert saved_last_dispatch > 0.0
        assert saved_next_dispatch >= saved_last_dispatch + 35.0

        # Start 2nd request which enters the 35s pacing queue, then disconnect client.
        t2 = asyncio.create_task(
            http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="req2"))
        )
        await asyncio.sleep(0.04)
        assert pool._queued_by_scope.get("batch") == 1
        disconnected["flag"] = True
        r2 = await t2
        assert r2.status_code == 499

        diag_entries = (await http.get("/v1/diag", headers=HEADERS)).json()["recent_requests"]
        assert diag_entries[-1]["status_code"] == 499
        assert diag_entries[-1]["status"] == "client_disconnected"

    assert clients["batch"].calls == 1
    assert batch_slot.service.last_dispatch_at == saved_last_dispatch
    assert batch_slot.service.next_dispatch_at == saved_next_dispatch
    assert batch_slot.service.cooldown_until == 0.0
    assert batch_slot.service.cooldown_remaining_s() == 0
    assert batch_slot.consecutive_upstream_errors == 0
    assert batch_slot.needs_renew is False
    assert pool.failed_requests == 0
    assert pool._queued_total == 0

    # When the original 35s window elapses, the next request dispatches immediately (no double-35s penalty).
    clock = _install_virtual_clock(monkeypatch, start=saved_next_dispatch)
    clients["batch"].clock = clock
    disconnected["flag"] = False
    async with _http_client(pool) as http:
        r3 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="req3"))
        assert r3.status_code == 200
        assert r3.json()["choices"][0]["message"]["content"] == "third-ok"
    assert clients["batch"].dispatch_times[-1] == pytest.approx(saved_next_dispatch)


# ---- 7. /v1/status non-destructive exposure of effective min_interval_s & max_concurrency ----

async def test_status_exposes_effective_per_account_pacing_and_concurrency_non_destructively():
    pool, _ = _build_test_pool(
        [("main", None), ("batch", None), ("fast", None)],
        per_account_concurrency=3,
        min_interval_s=2.0,
        reserved_accounts=("batch",),
        account_min_interval_s={"batch": 35.0, "fast": 0.0},
        account_concurrency_overrides={"batch": 1},
    )

    async with _http_client(pool) as http:
        resp = await http.get("/v1/status", headers=HEADERS)
        assert resp.status_code == 200
        snap = resp.json()

    assert snap["status"] == "RUNNING"
    assert snap["reserved_accounts"] == ["batch"]
    by_alias = {entry["alias"]: entry for entry in snap["accounts"]}
    assert set(by_alias) == {"main", "batch", "fast"}

    assert by_alias["main"]["min_interval_s"] == 2.0
    assert by_alias["main"]["max_concurrency"] == 3
    assert by_alias["main"]["reserved"] is False

    assert by_alias["batch"]["min_interval_s"] == 35.0
    assert by_alias["batch"]["max_concurrency"] == 1
    assert by_alias["batch"]["reserved"] is True

    assert by_alias["fast"]["min_interval_s"] == 0.0
    assert by_alias["fast"]["max_concurrency"] == 3

    # Existing per-account keys remain intact and TUI renders all 4 tabs cleanly without views.py changes.
    required_keys = {
        "index", "alias", "is_active", "status", "tier", "models", "quota",
        "rpm", "total_requests", "active_generations", "cooldown_s",
        "cooldown_reason", "needs_renew", "reserved", "min_interval_s", "max_concurrency",
    }
    for entry in snap["accounts"]:
        assert required_keys <= set(entry.keys())

    pal = Palette(truecolor=True)
    for tab in (1, 2, 3, 4):
        frame = render_frame(snap, 120, 35, ui=UIState(active_tab=tab), pal=pal)
        assert frame


async def test_503_overload_also_honors_max_of_cooldown_and_35s_interval(monkeypatch):
    clock = _install_virtual_clock(monkeypatch, start=4000.0)
    pool, clients = _build_test_pool(
        [
            ("main", None),
            (
                "batch",
                [
                    ("advance", 1.5, APIError("overload-503", status_code=503)),
                    ("advance", 1.0, "after-503-ok"),
                ],
            ),
        ],
        clock=clock,
        pacing_jitter_s=0.0,
        post_finish_gap_s=0.5,
        queue_timeout_s=90.0,
        backoff_503_base_s=8.0,
        backoff_503_max_s=60.0,
        reserved_accounts=("batch",),
        account_min_interval_s={"batch": 35.0},
        account_concurrency_overrides={"batch": 1},
    )

    async with _http_client(pool) as http:
        r1 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="s1"))
        assert r1.status_code == 429
        assert r1.json()["error"]["code"] == "upstream_busy"
        assert 1 <= int(r1.headers["retry-after"]) <= 60

        clock.advance(0.5)
        r2 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="s2"))
        assert r2.status_code == 200
        assert r2.json()["choices"][0]["message"]["content"] == "after-503-ok"

    assert clients["batch"].dispatch_times == [pytest.approx(4000.0), pytest.approx(4035.0)]
    assert clients["main"].calls == 0


async def test_streaming_disconnect_during_35s_pacing_wait_records_499_without_advancing_timer(monkeypatch):
    pool, clients = _build_test_pool(
        [("batch", [["first-stream"], ["never-dispatched"]])],
        pacing_jitter_s=0.0,
        post_finish_gap_s=0.0,
        max_queue_depth=4,
        queue_timeout_s=90.0,
        account_min_interval_s={"batch": 35.0},
        account_concurrency_overrides={"batch": 1},
    )
    disconnected = {"flag": False}

    async def _fake_is_disconnected(self) -> bool:
        return disconnected["flag"]

    monkeypatch.setattr("starlette.requests.Request.is_disconnected", _fake_is_disconnected)
    batch_slot = pool.get_slot("batch")

    async with _http_client(pool) as http:
        r1 = await http.post("/a/batch/v1/chat/completions", headers=HEADERS, json=_chat_body(text="s1"))
        assert r1.status_code == 200
        saved_last_dispatch = batch_slot.service.last_dispatch_at
        saved_next_dispatch = batch_slot.service.next_dispatch_at

        async def _open_stream():
            async with http.stream(
                "POST",
                "/a/batch/v1/chat/completions",
                headers=HEADERS,
                json=_chat_body(stream=True, text="s2"),
            ) as resp:
                return await resp.aread()

        t_stream = asyncio.create_task(_open_stream())
        await asyncio.sleep(0.05)
        assert pool._queued_by_scope.get("batch") == 1
        disconnected["flag"] = True
        await t_stream

        diag_entries = (await http.get("/v1/diag", headers=HEADERS)).json()["recent_requests"]
        assert diag_entries[-1]["status_code"] == 499
        assert diag_entries[-1]["status"] == "client_disconnected"

    assert clients["batch"].calls == 1
    assert batch_slot.service.last_dispatch_at == saved_last_dispatch
    assert batch_slot.service.next_dispatch_at == saved_next_dispatch
    assert batch_slot.service.cooldown_until == 0.0
    assert pool.failed_requests == 0


async def test_unreserved_paced_slot_is_bypassed_by_default_pool_while_in_35s_window():
    pool, clients = _build_test_pool(
        [("slow", ["slow-1", "slow-2"]), ("main", ["main-fast-1", "main-fast-2"])],
        per_account_concurrency=2,
        min_interval_s=0.0,
        pacing_jitter_s=0.0,
        queue_timeout_s=90.0,
        account_min_interval_s={"slow": 35.0},
    )
    # Make slow LRU first so request 1 dispatches on slow and puts it in a 35s window.
    pool.get_slot("slow").service.last_used_at = 1.0
    pool.get_slot("main").service.last_used_at = 100.0

    async with _http_client(pool) as http:
        r1 = await http.post("/v1/chat/completions", headers=HEADERS, json=_chat_body(text="u1"))
        assert r1.status_code == 200
        assert r1.json()["choices"][0]["message"]["content"] == "slow-1"

        t0 = time.monotonic()
        r2 = await http.post("/v1/chat/completions", headers=HEADERS, json=_chat_body(text="u2"))
        r3 = await http.post("/v1/chat/completions", headers=HEADERS, json=_chat_body(text="u3"))
        elapsed = time.monotonic() - t0
        assert r2.status_code == 200 and r3.status_code == 200
        assert r2.json()["choices"][0]["message"]["content"] == "main-fast-1"
        assert r3.json()["choices"][0]["message"]["content"] == "main-fast-2"
        assert elapsed < 0.5

    assert clients["slow"].calls == 1
    assert clients["main"].calls == 2

