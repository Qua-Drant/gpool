"""Offline regression tests for smooth queuing/pacing, per-scope queue fairness, and upstream HTTP 503 backoff."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

from gemini_webapi.constants import COOKIE_1PSID, COOKIE_1PSIDTS
from gemini_webapi.exceptions import APIError, TemporarilyBlockedError
import httpx
import pytest

from app import generation
from app.__main__ import _build_pool_from_payload
from app.errors import UpstreamError
from app.gemini_service import SessionState
from app.generation import ToolContext, run_generation, stream_generation
from app.main import create_app
from app.openai_api import chat_frames
from app.pool import AccountPool, UPSTREAM_503_COOLDOWN_REASON
from app.tools import ToolChoice
from app.translation import PromptBundle
from app.tui import Palette, UIState, _ANSI_RE, render_frame, vis_width

MODEL_COMMON = "gemini-4-hydrogen"
MODEL_PRO = "gemini-neon"
PRO_MODELS = (MODEL_COMMON, MODEL_PRO)


def _output(text: str) -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts="", images=[], videos=[], media=[])


class _FakeChat:
    def __init__(self, cid: str) -> None:
        self.cid = cid
        self.metadata = [cid]


class _PacingMockClient:
    """Offline mock Gemini client tracking dispatch timestamps and concurrency."""

    def __init__(
        self,
        alias: str,
        script: list,
        events: list,
        *,
        models: tuple[str, ...] = PRO_MODELS,
    ) -> None:
        self.alias = alias
        self.script = list(script)
        self.events = events
        self.in_flight = 0
        self.max_in_flight = 0
        self.access_token = f"tok-{alias}"
        self.cookies = httpx.Cookies()
        self.client = None
        self._models = [
            SimpleNamespace(model_name=m, is_available=True, locked=False, capacity=2)
            for m in models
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

    async def _run_step(self):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        self.events.append((self.alias, time.monotonic()))
        try:
            step = self.script.pop(0) if self.script else ["ok"]
            if isinstance(step, tuple) and step[0] == "delay":
                await asyncio.sleep(step[1])
                step = step[2]
            if isinstance(step, tuple) and step[0] == "wait_event":
                await step[1].wait()
                step = step[2]
            if isinstance(step, BaseException):
                raise step
            return step
        finally:
            self.in_flight -= 1

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, chat=None):
        step = await self._run_step()
        return _output(step[-1])

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, chat=None):
        step = await self._run_step()
        for item in step:
            if isinstance(item, BaseException):
                raise item
            yield _output(item)


def _make_pool(
    specs: list[tuple[str, list]],
    **pool_kwargs,
) -> tuple[AccountPool, list, dict[str, _PacingMockClient]]:
    events: list = []
    clients: dict[str, _PacingMockClient] = {}
    pool = AccountPool(fixture_port=None, port=48963, **pool_kwargs)
    now = time.monotonic()
    for idx, (alias, script) in enumerate(specs):
        slot = pool.add_slot(alias, f"psid-{alias}", f"ts-{alias}", {})
        client = _PacingMockClient(alias, script, events)
        slot.service.client = client
        slot.service.state = SessionState.ACTIVE
        slot.service.rotate_at = now + 3600.0
        slot.service.last_used_at = now - (len(specs) - idx) * 20.0
        slot.service._detect_tier()
        clients[alias] = client
    return pool, events, clients


def _bundle(*, prefix_key: str = "") -> PromptBundle:
    if prefix_key:
        return PromptBundle(
            prompt="FULL PROMPT",
            minimal_prompt="MINIMAL PROMPT",
            delta_prompt="DELTA ONLY",
            prefix_key=prefix_key,
        )
    return PromptBundle(prompt="FULL PROMPT", minimal_prompt="MINIMAL PROMPT")


def _tools() -> ToolContext:
    return ToolContext(specs=[], choice=ToolChoice(), read_target=None)


@pytest.fixture(autouse=True)
def _clean_chat_cache():
    generation._CHAT_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()


# ---- 1. Single-account serialization + min_interval_s pacing ----

async def test_single_account_concurrency_1_and_min_interval_pacing():
    pool, events, clients = _make_pool(
        [("main", [["r1"], ["r2"], ["r3"], ["r4"]])],
        per_account_concurrency=1,
        min_interval_s=0.12,
        post_finish_gap_s=0.04,
        max_queue_depth=8,
        queue_timeout_s=5.0,
    )
    diags = [{} for _ in range(4)]

    async def _one(i: int):
        res = await run_generation(pool, MODEL_COMMON, _bundle(), _tools(), diag=diags[i])
        return res.text

    results = await asyncio.gather(*(_one(i) for i in range(4)))
    assert sorted(results) == ["r1", "r2", "r3", "r4"]
    assert clients["main"].max_in_flight == 1
    assert len(events) == 4

    times = [ts for _, ts in events]
    for prev_t, cur_t in zip(times, times[1:]):
        assert (cur_t - prev_t) >= 0.10
    assert any(d.get("queue_wait_ms", 0.0) >= 80.0 for d in diags)
    assert any(d.get("paced_ms", 0.0) >= 50.0 for d in diags)
    assert pool._queued_total == 0
    assert pool.get_slot("main").reserved_generations == 0


# ---- 2. Queue full & per-scope quota anti-starvation ----

async def test_pinned_queue_full_returns_429_and_scoped_queue_cannot_starve_default_pool():
    release_batch = asyncio.Event()
    pool, events, _ = _make_pool(
        [
            ("main", [["default-ok-1"], ["default-ok-2"]]),
            ("alt2", [("wait_event", release_batch, ["b1"]), ["b2"], ["b3"], ["b4"]]),
        ],
        per_account_concurrency=1,
        min_interval_s=0.0,
        max_queue_depth=2,
        queue_timeout_s=5.0,
        reserved_accounts=("alt2",),
    )
    token = "a" * 64
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    payload = {"model": MODEL_COMMON, "stream": False, "messages": [{"role": "user", "content": "hi"}]}

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        # 1 in-flight on alt2 + 2 queued on /a/alt2/v1 fills scoped queue depth=2.
        t_active = asyncio.create_task(http.post("/a/alt2/v1/chat/completions", headers=headers, json=payload))
        await asyncio.sleep(0.02)
        t_q1 = asyncio.create_task(http.post("/a/alt2/v1/chat/completions", headers=headers, json=payload))
        t_q2 = asyncio.create_task(http.post("/a/alt2/v1/chat/completions", headers=headers, json=payload))
        await asyncio.sleep(0.03)

        # 4th request to single-account /a/alt2/v1 hits scoped queue_full -> 429 with Retry-After <= 60.
        r_full = await http.post("/a/alt2/v1/chat/completions", headers=headers, json=payload)
        assert r_full.status_code == 429
        assert r_full.json()["error"]["code"] == "account_busy"
        assert 1 <= int(r_full.headers["retry-after"]) <= 60
        assert r_full.headers["x-should-retry"] == "false"

        # Default /v1 still succeeds immediately via main and is NOT starved by full scoped queue!
        r_default = await http.post("/v1/chat/completions", headers=headers, json=payload)
        assert r_default.status_code == 200
        assert r_default.json()["choices"][0]["message"]["content"] == "default-ok-1"

        release_batch.set()
        done_batch = await asyncio.gather(t_active, t_q1, t_q2)
        assert [r.status_code for r in done_batch] == [200, 200, 200]

    assert pool._queued_total == 0
    assert pool._queued_by_scope == {}


async def test_default_pool_keeps_dedicated_queue_headroom_even_when_main_busy():
    release_main = asyncio.Event()
    release_alt2 = asyncio.Event()
    pool, _, _ = _make_pool(
        [
            ("main", [("wait_event", release_main, ["m1"]), ["m2"]]),
            ("alt2", [("wait_event", release_alt2, ["b1"]), ["b2"], ["b3"]]),
        ],
        per_account_concurrency=1,
        max_queue_depth=2,
        queue_timeout_s=5.0,
        reserved_accounts=("alt2",),
    )
    # Occupy main (1 in-flight) and alt2 (1 in-flight + 2 queued = scoped queue full).
    t_m1 = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools()))
    t_b1 = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools(), allowed_aliases=("alt2",)))
    await asyncio.sleep(0.02)
    t_b2 = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools(), allowed_aliases=("alt2",)))
    t_b3 = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools(), allowed_aliases=("alt2",)))
    await asyncio.sleep(0.03)

    # Scoped queue is full (2/2), so a 3rd queued alt2 request is rejected immediately.
    with pytest.raises(UpstreamError) as exc_full:
        await run_generation(pool, MODEL_COMMON, _bundle(), _tools(), allowed_aliases=("alt2",))
    assert exc_full.value.status_code == 429
    assert exc_full.value.code == "account_busy"

    # Default /v1 request MUST still be allowed to enqueue behind main!
    t_m2 = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools()))
    await asyncio.sleep(0.03)
    assert pool._queued_by_scope.get("", 0) == 1

    release_main.set()
    release_alt2.set()
    res = await asyncio.gather(t_m1, t_m2, t_b1, t_b2, t_b3)
    assert [r.text for r in res] == ["m1", "m2", "b1", "b2", "b3"]
    assert pool._queued_total == 0


# ---- 3. Queue timeout ----

async def test_queue_timeout_returns_503_and_skips_upstream():
    blocker = asyncio.Event()
    pool, events, _ = _make_pool(
        [("main", [("wait_event", blocker, ["first"]), ["should-not-run"]])],
        per_account_concurrency=1,
        max_queue_depth=4,
        queue_timeout_s=0.08,
    )
    t1 = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools()))
    await asyncio.sleep(0.02)

    with pytest.raises(UpstreamError) as exc:
        await run_generation(pool, MODEL_COMMON, _bundle(), _tools())
    assert exc.value.status_code == 503
    assert exc.value.code == "gateway_queue_timeout"
    assert (exc.value.retry_after or 0) >= 1

    blocker.set()
    assert (await t1).text == "first"
    assert len(events) == 1
    assert pool._queued_total == 0


# ---- 4. Non-streaming & streaming client disconnect during queue wait ----

async def test_non_streaming_disconnect_cancels_queue_wait_without_upstream_or_fault(monkeypatch):
    blocker = asyncio.Event()
    pool, events, _ = _make_pool(
        [("main", [("wait_event", blocker, ["first"]), ["never-called"]])],
        per_account_concurrency=1,
        max_queue_depth=4,
        queue_timeout_s=5.0,
    )
    disconnected = {"flag": False}

    async def fake_is_disconnected(self) -> bool:
        return disconnected["flag"]

    monkeypatch.setattr("starlette.requests.Request.is_disconnected", fake_is_disconnected)

    token = "b" * 64
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    payload = {"model": MODEL_COMMON, "stream": False, "messages": [{"role": "user", "content": "hi"}]}

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        t1 = asyncio.create_task(http.post("/v1/chat/completions", headers=headers, json=payload))
        await asyncio.sleep(0.02)
        t2 = asyncio.create_task(http.post("/v1/chat/completions", headers=headers, json=payload))
        await asyncio.sleep(0.03)
        disconnected["flag"] = True
        r2 = await t2
        assert r2.status_code == 499

        disconnected["flag"] = False
        blocker.set()
        r1 = await t1
        assert r1.status_code == 200

    assert len(events) == 1
    assert pool.failed_requests == 0
    assert pool.get_slot("main").service.failed_requests == 0
    assert pool.get_slot("main").service.cooldown_remaining_s() == 0
    assert pool._queued_total == 0


async def test_streaming_cancel_during_queue_releases_queue_and_reservation():
    blocker = asyncio.Event()
    pool, events, _ = _make_pool(
        [("main", [("wait_event", blocker, ["first"]), ["never-streamed"]])],
        per_account_concurrency=1,
        max_queue_depth=4,
        queue_timeout_s=5.0,
    )
    t1 = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools()))
    await asyncio.sleep(0.02)

    async def _consume_stream():
        async for _ in stream_generation(pool, MODEL_COMMON, _bundle(), _tools(), [False], diag={}):
            pass

    t_stream = asyncio.create_task(_consume_stream())
    await asyncio.sleep(0.03)
    assert pool._queued_total == 1
    t_stream.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_stream

    blocker.set()
    assert (await t1).text == "first"
    assert len(events) == 1
    assert pool._queued_total == 0
    assert pool.get_slot("main").reserved_generations == 0


# ---- 5. Upstream 503 exponential backoff, TUI 8-col width, and 1155 non-interference ----

def test_503_exponential_backoff_never_sets_needs_renew_and_fits_tui_8_cols(monkeypatch):
    pool = AccountPool(
        auto_failover=False,
        backoff_503_base_s=8.0,
        backoff_503_max_s=60.0,
        pacing_jitter_s=0.0,
    )
    slot = pool.add_slot("main", "p1", "t1", {})
    slot.service.state = SessionState.ACTIVE
    slot.service.tier_label = "PRO"

    now = [1000.0]
    monkeypatch.setattr("app.pool.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: now[0])

    expected = [8.0, 16.0, 32.0, 60.0, 60.0]
    for step, exp in enumerate(expected, 1):
        backoff = pool.record_upstream_overloaded("main")
        assert backoff == exp
        assert slot.consecutive_503 == step
        assert slot.needs_renew is False
        assert slot.last_error == "upstream_error(http_503)"
        assert slot.service.cooldown_reason == UPSTREAM_503_COOLDOWN_REASON
        assert slot.service.cooldown_remaining_s() == int(exp)

    # TUI route column width check (c_route=8) with zero truncation at 120x35.
    assert vis_width(UPSTREAM_503_COOLDOWN_REASON) == 8
    frame = render_frame(
        pool.snapshot(include_model_fields=False),
        120,
        35,
        ui=UIState(active_tab=1),
        pal=Palette(truecolor=True),
    )
    plain = _ANSI_RE.sub("", frame)
    assert "503 过载" in plain
    assert "503 过.." not in plain

    # Single success clears consecutive_503, cooldown, and notice.
    pool.record_upstream_success("main")
    assert slot.consecutive_503 == 0
    assert slot.service.cooldown_remaining_s() == 0
    assert slot.service.cooldown_reason == ""
    assert "503 过载" not in pool.last_notice


def test_503_never_shrinks_or_overwrites_1155_renew_cooldown(monkeypatch):
    pool = AccountPool(auto_failover=False, backoff_503_base_s=8.0, backoff_503_max_s=60.0)
    slot = pool.add_slot("alt1", "p1", "t1", {})
    slot.service.state = SessionState.ACTIVE

    now = [2000.0]
    monkeypatch.setattr("app.pool.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: now[0])

    pool.record_upstream_error("alt1", error_code=1155)
    pool.record_upstream_error("alt1", error_code=1155)
    assert slot.needs_renew is True
    assert slot.service.cooldown_remaining_s() == 120
    assert slot.service.cooldown_reason == "连续1155·需续期"

    now[0] += 5.0
    pool.record_upstream_overloaded("alt1")
    assert slot.needs_renew is True
    assert slot.service.cooldown_remaining_s() == 115
    assert slot.service.cooldown_reason == "连续1155·需续期"
    assert "建议续期" in pool.last_notice


# ---- 6. 503 stale-chat exclusion & single-hop failover anti-amplification ----

@pytest.mark.parametrize("stream", [False, True])
async def test_503_skips_stale_chat_retry_and_fails_over_at_most_once(stream: bool):
    pool, events, _ = _make_pool(
        [
            ("alt1", [APIError("overload", status_code=503)]),
            ("alt2", [APIError("overload2", status_code=503)]),
            ("main", [["should-not-cascade"]]),
        ],
        auto_failover=True,
        load_balance=False,
        backoff_503_base_s=10.0,
    )
    generation._CHAT_CACHE[("alt1", MODEL_COMMON, "pk-503")] = _FakeChat("cached-alt1")

    with pytest.raises(UpstreamError) as exc:
        if stream:
            async for _ in stream_generation(pool, MODEL_COMMON, _bundle(prefix_key="pk-503"), _tools(), [False], diag={}):
                pass
        else:
            await run_generation(pool, MODEL_COMMON, _bundle(prefix_key="pk-503"), _tools(), diag={})

    assert exc.value.status_code == 503
    assert exc.value.code == "upstream_overloaded"
    assert (exc.value.retry_after or 0) >= 10
    # Must NOT resend full prompt on alt1, and must NOT cascade beyond 1 failover hop to main.
    assert [alias for alias, _ in events] == ["alt1", "alt2"]
    assert pool.get_slot("alt1").needs_renew is False
    assert pool.get_slot("alt2").needs_renew is False


async def test_503_stream_never_retries_after_output_started():
    pool, events, _ = _make_pool(
        [
            ("alt1", [["partial", APIError("mid-503", status_code=503)]]),
            ("main", [["must-not-run"]]),
        ],
        auto_failover=True,
        load_balance=False,
    )
    seen = []
    with pytest.raises(UpstreamError) as exc:
        async for res, _ in stream_generation(pool, MODEL_COMMON, _bundle(), _tools(), [False], diag={}):
            seen.append(res.text)
    assert exc.value.status_code == 503
    assert seen == ["partial"]
    assert [a for a, _ in events] == ["alt1"]
    assert pool.get_slot("alt1").service.cooldown_remaining_s() > 0


# ---- 7. All-cooling stop-bleeding (fast-fail vs wait-for-thaw) ----

async def test_all_cooling_fast_fails_when_cooldown_exceeds_budget():
    pool, events, _ = _make_pool(
        [("main", [["should-not-hit-upstream"]])],
        queue_timeout_s=0.05,
        backoff_503_base_s=12.0,
    )
    pool.record_upstream_overloaded("main")

    with pytest.raises(UpstreamError) as exc:
        await run_generation(pool, MODEL_COMMON, _bundle(), _tools())
    assert exc.value.status_code == 503
    assert exc.value.code == "upstream_overloaded"
    assert (exc.value.retry_after or 0) >= 11
    assert events == []


async def test_all_cooling_waits_and_recovers_when_cooldown_within_budget():
    pool, events, _ = _make_pool(
        [("main", [["thawed-ok"]])],
        queue_timeout_s=2.0,
        backoff_503_base_s=0.08,
        backoff_503_max_s=1.0,
    )
    pool.record_upstream_overloaded("main")

    res = await run_generation(pool, MODEL_COMMON, _bundle(), _tools())
    assert res.text == "thawed-ok"
    assert len(events) == 1
    assert pool.get_slot("main").consecutive_503 == 0


# ---- 8. HTTP 503 Retry-After & x-should-retry policy (default false, env opt-in true; 429 always false) ----

@pytest.mark.parametrize("env_val,expected_503_retry", [("0", "false"), ("1", "true")])
async def test_http_503_headers_and_429_contract(monkeypatch, env_val: str, expected_503_retry: str):
    monkeypatch.setenv("GPOOL_RETRYABLE_503", env_val)
    pool, _, _ = _make_pool(
        [
            ("alt1", [APIError("busy", status_code=503)]),
            ("alt2", [TemporarilyBlockedError("rate")]),
        ],
        auto_failover=False,
        load_balance=False,
        backoff_503_base_s=9.0,
    )
    token = "c" * 64
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    body = {"model": MODEL_COMMON, "stream": False, "messages": [{"role": "user", "content": "hi"}]}

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        # Unscoped default pool (alt1 is the active account); single-account routes answer 429 instead.
        r503 = await http.post("/v1/chat/completions", headers=headers, json=body)
        assert r503.status_code == 503
        assert r503.headers["x-should-retry"] == expected_503_retry
        assert int(r503.headers["retry-after"]) >= 9
        assert r503.json()["error"]["code"] == "upstream_overloaded"

        r429 = await http.post("/a/alt2/v1/chat/completions", headers=headers, json=body)
        assert r429.status_code == 429
        assert r429.headers["x-should-retry"] == "false"


# ---- 9. Production defaults injected only by app/__main__.py ----

def test_main_build_pool_injects_conservative_production_defaults(monkeypatch):
    for var in (
        "GPOOL_ACCOUNT_CONCURRENCY",
        "GPOOL_MIN_INTERVAL_S",
        "GPOOL_PACING_JITTER_S",
        "GPOOL_POST_FINISH_GAP_S",
        "GPOOL_MAX_QUEUE_DEPTH",
        "GPOOL_QUEUE_TIMEOUT_S",
        "GPOOL_503_BACKOFF_BASE_S",
        "GPOOL_503_BACKOFF_MAX_S",
        "GPOOL_RESERVED_ACCOUNTS",
    ):
        monkeypatch.delenv(var, raising=False)

    payload = {
        "accounts": [
            {"alias": "main", "cookie": json.dumps({COOKIE_1PSID: "ps1", COOKIE_1PSIDTS: "ts1"})},
            {"alias": "work", "cookie": json.dumps({COOKIE_1PSID: "ps2", COOKIE_1PSIDTS: "ts2"})},
        ]
    }
    pool, _ = _build_pool_from_payload(48963, payload)
    assert pool.per_account_concurrency == 1
    assert pool.min_interval_s == 2.0
    assert pool.pacing_jitter_s == 0.25
    assert pool.post_finish_gap_s == 0.5
    assert pool.max_queue_depth == 24
    assert pool.queue_timeout_s == 90.0
    assert pool.backoff_503_base_s == 8.0
    assert pool.backoff_503_max_s == 60.0
    assert pool.get_slot("main").service.max_concurrency == 1

    # Bare AccountPool() keeps zero pacing for offline benchmarks & unit tests.
    bare = AccountPool()
    assert bare.min_interval_s == 0.0
    assert bare.max_queue_depth == 0
    assert bare.queue_timeout_s == 0.0


# ---- 10. G1: Aborted streaming / cancelled non-streaming must record 499 and preserve cooldown/needs_renew ----

async def test_g1_stream_disconnect_during_queue_records_499_and_preserves_1155_and_503():
    pool, events, _ = _make_pool(
        [("main", [["should-not-run"]])],
        auto_failover=False,
        queue_timeout_s=30.0,
        backoff_503_base_s=10.0,
    )
    # Mark main as needing renew + 1155 cooldown (wait in queue until stream closes).
    pool.record_upstream_error("main", error_code=1155)
    pool.record_upstream_error("main", error_code=1155)
    main_slot = pool.get_slot("main")
    main_slot.service.cooldown_until = time.monotonic() + 20.0
    assert main_slot.needs_renew is True

    published = [False]
    diag = {
        "account": "main",
        "route_scope": "",
        "ttft_s": None,
        "total_s": None,
        "status_code": 0,
        "status": "pending",
        "wire_chars": 10,
        "thought_chars": 0,
    }
    req_id = "req-g1-stream"
    pool.begin_request(req_id, MODEL_COMMON, "main")
    upstream = stream_generation(pool, MODEL_COMMON, _bundle(), _tools(), published, diag=diag, req_id=req_id)
    frames = chat_frames(upstream, MODEL_COMMON, published, _tools(), diag, service=pool, req_id=req_id)

    # Consume initial role & thinking placeholder frames, start waiting for frame 3 so pump enters queue, then close.
    await frames.__anext__()
    await frames.__anext__()
    third = asyncio.create_task(frames.__anext__())
    await asyncio.sleep(0.05)
    assert pool._queued_total == 1
    third.cancel()
    with pytest.raises(asyncio.CancelledError):
        await third
    await frames.aclose()
    await upstream.aclose()

    assert events == []
    assert pool._queued_total == 0
    assert diag["status_code"] == 499
    assert diag["status"] == "client_disconnected"
    assert main_slot.needs_renew is True
    assert main_slot.service.cooldown_remaining_s() > 0
    assert main_slot.service.cooldown_reason == "连续1155·需续期"
    assert list(pool.event_log)[-1]["status_code"] == 499
    assert "恢复正常" not in pool.last_notice


async def test_g1_non_streaming_cancelled_error_records_499_and_preserves_503_cooldown():
    pool, events, _ = _make_pool(
        [("main", [["should-not-run"]])],
        auto_failover=False,
        queue_timeout_s=30.0,
        backoff_503_base_s=10.0,
    )
    pool.record_upstream_overloaded("main")
    main_slot = pool.get_slot("main")
    assert main_slot.consecutive_503 == 1
    assert main_slot.service.cooldown_remaining_s() > 0

    token = "f" * 64
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    body = {"model": MODEL_COMMON, "stream": False, "messages": [{"role": "user", "content": "hi"}]}

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        task = asyncio.create_task(http.post("/v1/chat/completions", headers=headers, json=body))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.03)
        diag = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]

    assert events == []
    assert diag["status_code"] == 499
    assert diag["status"] == "client_disconnected"
    assert main_slot.consecutive_503 == 1
    assert main_slot.service.cooldown_remaining_s() > 0
    assert main_slot.service.cooldown_reason == UPSTREAM_503_COOLDOWN_REASON


# ---- 11. G2: Default /v1 failover retry keeps default queue scope (anti-starvation) ----

async def test_g2_default_pool_failover_retry_not_starved_by_full_scoped_queue():
    release_alt1 = asyncio.Event()
    release_alt2 = asyncio.Event()
    pool, _, _ = _make_pool(
        [
            ("main", [APIError("503", status_code=503)]),
            ("alt1", [("wait_event", release_alt1, ["alt1-busy"]), ["alt1-failover-ok"]]),
            ("alt2", [("wait_event", release_alt2, ["b1"]), ["b2"], ["b3"]]),
        ],
        per_account_concurrency=1,
        max_queue_depth=2,
        queue_timeout_s=5.0,
        load_balance=False,
        auto_failover=True,
        reserved_accounts=("alt2",),
    )
    pool.active_alias = "main"

    # Occupy alt1 (1 in-flight) and saturate scoped /a/alt2/v1 queue (1 in-flight + 2 queued = 2/2).
    t_alt1 = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools(), allowed_aliases=("alt1",)))
    t_b1 = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools(), allowed_aliases=("alt2",)))
    await asyncio.sleep(0.02)
    t_b2 = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools(), allowed_aliases=("alt2",)))
    t_b3 = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools(), allowed_aliases=("alt2",)))
    await asyncio.sleep(0.03)

    # Default /v1 request hits main 503 -> fails over to busy alt1 -> must wait in default headroom, NOT 503 queue_full!
    diag: dict = {}
    t_def = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools(), diag=diag))
    await asyncio.sleep(0.04)
    assert not t_def.done()
    assert pool._queued_by_scope.get("", 0) == 1

    release_alt1.set()
    release_alt2.set()
    res_def = await t_def
    await asyncio.gather(t_alt1, t_b1, t_b2, t_b3)
    assert res_def.text == "alt1-failover-ok"
    assert diag["account"] == "alt1"
    # S4: retry_after_s must be cleared back to None when failover succeeds with 200.
    assert diag.get("retry_after_s") is None


# ---- 12. G3: Streaming queue wakes immediately when a short-cooled slot thaws ----

async def test_g3_stream_queue_wakes_on_short_cooldown_thaw_while_other_slot_busy():
    release_main = asyncio.Event()
    pool, _, _ = _make_pool(
        [
            ("main", [("wait_event", release_main, ["slow-main"])]),
            ("alt1", [["fast-thawed-alt1"]]),
        ],
        per_account_concurrency=1,
        max_queue_depth=4,
        queue_timeout_s=1.5,
        backoff_503_base_s=0.12,
        backoff_503_max_s=1.0,
    )
    pool.record_upstream_overloaded("alt1")
    t_main = asyncio.create_task(run_generation(pool, MODEL_COMMON, _bundle(), _tools()))
    await asyncio.sleep(0.02)

    t0 = time.monotonic()
    chunks = []
    async for res, is_final in stream_generation(pool, MODEL_COMMON, _bundle(), _tools(), [False], diag={}):
        if is_final:
            chunks.append(res.text)
    elapsed = time.monotonic() - t0

    assert chunks == ["fast-thawed-alt1"]
    assert elapsed < 0.8
    assert not t_main.done()

    release_main.set()
    assert (await t_main).text == "slow-main"


# ---- 13. S1 & S2: base=1.0s single 503 not double-counted; stream diag records retry_after_s ----

async def test_s1_base_1s_single_503_not_double_counted_during_failover():
    pool, _, _ = _make_pool(
        [
            ("alt1", [APIError("503", status_code=503)]),
            ("main", [["ok-main"]]),
        ],
        auto_failover=True,
        load_balance=False,
        backoff_503_base_s=1.0,
        backoff_503_max_s=60.0,
        pacing_jitter_s=0.0,
    )
    diag: dict = {}
    res = await run_generation(pool, MODEL_COMMON, _bundle(), _tools(), diag=diag)
    assert res.text == "ok-main"
    assert pool.get_slot("alt1").consecutive_503 == 1
    assert diag.get("retry_after_s") is None


async def test_s2_stream_all_cooling_503_records_retry_after_in_diag():
    pool, _, _ = _make_pool(
        [("main", [["never"]])],
        auto_failover=False,
        queue_timeout_s=0.05,
        backoff_503_base_s=15.0,
    )
    pool.record_upstream_overloaded("main")

    token = "f" * 64
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    body = {"model": MODEL_COMMON, "stream": True, "messages": [{"role": "user", "content": "hi"}]}

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.post("/v1/chat/completions", headers=headers, json=body)
        assert resp.status_code == 200
        assert '"upstream_overloaded"' in resp.text
        diag = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
        assert diag["status_code"] == 503
        assert (diag["retry_after_s"] or 0) >= 14

