"""Offline tests for background batch pacing, interactive priority and sub-pool backpressure.

Scoped non-streaming requests are background batch traffic: they honor ``batch_min_interval_s`` on top of the
account interval, yield shared accounts to queued interactive requests, walk every account of their sub-pool on
failover-eligible errors (healthy accounts first), and answer busy or exhausted sub-pools with 429 + Retry-After
in 1..60s. Default ``/v1`` and every streaming request keep their previous behavior.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace

from gemini_webapi.constants import COOKIE_1PSID, COOKIE_1PSIDTS
from gemini_webapi.exceptions import APIError
import httpx
import pytest

from app.__main__ import _build_pool_from_payload
from app.errors import UpstreamError
from app.gemini_service import SessionState
from app.generation import ToolContext, run_generation
from app.main import create_app
from app.pool import SUBPOOL_1095_COOLDOWN_STEPS_S, AccountPool, parse_batch_min_interval
from app.tools import ToolChoice
from app.translation import PromptBundle

MODEL = "gemini-4-hydrogen"
MODELS = (MODEL, "gemini-neon")
ERR_1095 = 1095
TOKEN = "d" * 64
HEADERS = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {TOKEN}"}


def _output(text: str) -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts="", images=[], videos=[], media=[])


class _Upstream:
    def __init__(self, alias: str, script: list | None = None, *, work_s: float = 0.0) -> None:
        self.alias = alias
        self.script = list(script or [])
        self.work_s = work_s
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

    async def close(self) -> None:
        return None

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, **_kw):
        self.calls += 1
        if self.work_s:
            await asyncio.sleep(self.work_s)
        step = self.script.pop(0) if self.script else f"ok-{self.alias}"
        if isinstance(step, BaseException):
            raise step
        return _output(step)

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, **_kw):
        yield await self.generate_content(
            prompt, model=model, temporary=temporary, extended_thinking=extended_thinking
        )


ALIASES = ("main", "alt1", "alt2", "alt3")


def _make_pool(scripts: dict[str, list] | None = None, *, work_s: float = 0.0, **kwargs):
    opts = dict(
        fixture_port=None,
        port=48963,
        per_account_concurrency=2,
        max_queue_depth=24,
        queue_timeout_s=1.0,
        backoff_503_base_s=8.0,
        backoff_503_max_s=60.0,
        batch_coalesce_ms=0.0,
    )
    opts.update(kwargs)
    pool = AccountPool(**opts)
    now = time.monotonic()
    ups: dict[str, _Upstream] = {}
    for idx, alias in enumerate(ALIASES):
        up = _Upstream(alias, (scripts or {}).get(alias), work_s=work_s)
        ups[alias] = up
        slot = pool.add_slot(alias, f"psid-{alias}", f"ts-{alias}", {})
        slot.service.client = up
        slot.service.state = SessionState.ACTIVE
        slot.service.rotate_at = now + 3600.0
        slot.service.last_used_at = now - (len(ALIASES) - idx) * 20.0
        slot.service._detect_tier()
    return pool, ups


def _http(pool: AccountPool) -> httpx.AsyncClient:
    app = create_app(token=TOKEN, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963")


def _body(*, stream: bool = False, text: str = "translate this") -> dict:
    return {"model": MODEL, "stream": stream, "messages": [{"role": "user", "content": text}]}


def _bundle() -> PromptBundle:
    return PromptBundle(prompt="FULL PROMPT")


def _tools() -> ToolContext:
    return ToolContext(specs=[], choice=ToolChoice())


def _busy_1095() -> APIError:
    return APIError("busy", error_code=ERR_1095)


def _overload_503() -> APIError:
    return APIError("overload", status_code=503)


def _assert_429(resp: httpx.Response, code: str) -> int:
    assert resp.status_code == 429, (resp.status_code, resp.text)
    assert resp.json()["error"]["code"] == code
    retry_after = int(resp.headers["retry-after"])
    assert 1 <= retry_after <= 60
    return retry_after


def _clean(slot) -> bool:
    return (
        slot.consecutive_upstream_errors == 0
        and slot.consecutive_503 == 0
        and slot.last_error == ""
        and slot.service.cooldown_until == 0.0
        and not slot.model_cooldowns
    )


# ---- 1. Batch pacing: max(account interval, batch interval); interactive traffic is not slowed ----

async def test_batch_interval_spaces_scoped_dispatches_but_not_interactive_ones():
    pool, _ = _make_pool(batch_min_interval_s=0.3)
    lease = await pool.acquire_slot(model=MODEL, allowed_aliases=("alt1",), batch=True)
    pool.release_slot(lease)

    t0 = time.monotonic()
    lease = await pool.acquire_slot(model=MODEL, allowed_aliases=("alt1",))
    assert time.monotonic() - t0 < 0.05  # interactive: only the account interval (0s here)
    pool.release_slot(lease)

    t0 = time.monotonic()
    lease = await pool.acquire_slot(model=MODEL, allowed_aliases=("alt1",), batch=True)
    assert time.monotonic() - t0 >= 0.25
    assert lease.alias == "alt1"
    pool.release_slot(lease)


async def test_account_interval_longer_than_batch_interval_still_applies_to_batch():
    pool, _ = _make_pool(batch_min_interval_s=0.05, account_min_interval_s={"alt1": 0.3})
    pool.release_slot(await pool.acquire_slot(model=MODEL, allowed_aliases=("alt1",), batch=True))
    t0 = time.monotonic()
    pool.release_slot(await pool.acquire_slot(model=MODEL, allowed_aliases=("alt1",), batch=True))
    assert time.monotonic() - t0 >= 0.25


async def test_queued_interactive_request_takes_a_shared_account_before_queued_batch():
    pool, _ = _make_pool(per_account_concurrency=1, queue_timeout_s=3.0, reserved_accounts=("alt2", "alt3"))
    order: list[str] = []
    holders = [
        await pool.acquire_slot(model=MODEL, allowed_aliases=("main",)),
        await pool.acquire_slot(model=MODEL, allowed_aliases=("alt1",)),
    ]

    async def batch() -> None:
        lease = await pool.acquire_slot(model=MODEL, allowed_aliases=("main", "alt1"), batch=True)
        order.append(f"batch:{lease.alias}")

    async def interactive() -> None:
        lease = await pool.acquire_slot(model=MODEL)
        order.append(f"interactive:{lease.alias}")

    tb = asyncio.create_task(batch())
    await asyncio.sleep(0.05)
    ti = asyncio.create_task(interactive())
    await asyncio.sleep(0.05)
    pool.release_slot(holders[0])
    await asyncio.wait_for(ti, 1.0)
    assert order == ["interactive:main"]
    assert not tb.done()
    pool.release_slot(holders[1])
    await asyncio.wait_for(tb, 1.0)
    assert order == ["interactive:main", "batch:alt1"]


def test_batch_min_interval_parsing_ignores_invalid_values_with_warning():
    warnings: list[str] = []
    assert parse_batch_min_interval("", warn=warnings.append) == 0.0
    assert parse_batch_min_interval(" 1.5 ", warn=warnings.append) == 1.5
    assert warnings == []
    for raw in ("abc", "-1", "inf", "nan", "-inf"):
        assert parse_batch_min_interval(raw, warn=warnings.append) == 0.0
    assert len(warnings) == 5
    assert all("GPOOL_BATCH_MIN_INTERVAL_S" in w for w in warnings)
    assert AccountPool().batch_min_interval_s == 0.0
    assert AccountPool(batch_min_interval_s=-2.0).batch_min_interval_s == 0.0
    assert AccountPool(batch_min_interval_s=float("nan")).batch_min_interval_s == 0.0


def _payload() -> dict:
    return {
        "accounts": [
            {"alias": alias, "cookie": json.dumps({COOKIE_1PSID: f"p-{alias}", COOKIE_1PSIDTS: f"t-{alias}"})}
            for alias in ("main", "alt1")
        ]
    }


@pytest.mark.parametrize(
    ("raw", "expected", "warned"),
    [(None, 0.0, False), ("4", 4.0, False), ("-4", 0.0, True), ("oops", 0.0, True)],
)
async def test_batch_min_interval_env_and_status_field(monkeypatch, caplog, raw, expected, warned):
    if raw is None:
        monkeypatch.delenv("GPOOL_BATCH_MIN_INTERVAL_S", raising=False)
    else:
        monkeypatch.setenv("GPOOL_BATCH_MIN_INTERVAL_S", raw)
    with caplog.at_level(logging.WARNING):
        pool, _ = _build_pool_from_payload(48963, _payload())
    assert pool.batch_min_interval_s == expected
    has_warning = any("GPOOL_BATCH_MIN_INTERVAL_S" in r.getMessage() for r in caplog.records)
    assert has_warning is warned
    async with _http(pool) as http:
        status = (await http.get("/v1/status", headers=HEADERS)).json()
    assert status["batch_min_interval_s"] == expected


# ---- 2. Sub-pool traversal, healthy accounts first, 1095 ladder, deterministic 429 ----

async def test_subpool_walks_every_account_then_answers_429_on_upstream_pressure():
    pool, ups = _make_pool({a: [_busy_1095()] for a in ("alt1", "alt2", "alt3")})
    async with _http(pool) as http:
        first = await http.post("/a/alt1,alt2,alt3/v1/chat/completions", headers=HEADERS, json=_body())
        second = await http.post("/a/alt1,alt2,alt3/v1/chat/completions", headers=HEADERS, json=_body())

    _assert_429(first, "upstream_busy")
    assert [ups[a].calls for a in ("alt1", "alt2", "alt3")] == [1, 1, 1]
    # Every account is now cooling past the queue budget: 429 at once, no further upstream call.
    _assert_429(second, "account_busy")
    assert [ups[a].calls for a in ("alt1", "alt2", "alt3")] == [1, 1, 1]
    assert ups["main"].calls == 0
    assert _clean(pool.get_slot("main"))


async def test_subpool_mixed_pressure_fails_over_to_the_next_distinct_account():
    pool, ups = _make_pool({"alt1": [_busy_1095()], "alt2": [_overload_503()]})
    pool.get_slot("alt3").service.last_used_at = time.monotonic()  # least preferred by load order
    async with _http(pool) as http:
        resp = await http.post("/a/alt1,alt2,alt3/v1/chat/completions", headers=HEADERS, json=_body())
    assert resp.status_code == 200
    assert resp.json()["choices"][0]["message"]["content"] == "ok-alt3"
    assert [ups[a].calls for a in ("main", "alt1", "alt2", "alt3")] == [0, 1, 1, 1]
    assert pool.get_slot("alt1").consecutive_upstream_errors == 1
    assert pool.get_slot("alt2").consecutive_503 == 1
    assert _clean(pool.get_slot("main"))


async def test_subpool_overload_on_every_account_is_429_never_503():
    pool, ups = _make_pool({a: [_overload_503()] for a in ("alt1", "alt2")})
    async with _http(pool) as http:
        resp = await http.post("/a/alt1,alt2/v1/chat/completions", headers=HEADERS, json=_body())
    _assert_429(resp, "upstream_busy")
    assert [ups[a].calls for a in ("alt1", "alt2")] == [1, 1]


async def test_subpool_busy_beyond_budget_is_429():
    pool, _ = _make_pool(per_account_concurrency=1, queue_timeout_s=0.1, work_s=0.5, reserved_accounts=("alt2", "alt3"))
    async with _http(pool) as http:
        held = [
            asyncio.create_task(http.post("/a/main/v1/chat/completions", headers=HEADERS, json=_body())),
            asyncio.create_task(http.post("/a/alt1/v1/chat/completions", headers=HEADERS, json=_body())),
        ]
        await asyncio.sleep(0.05)
        scoped = await http.post("/a/main,alt1/v1/chat/completions", headers=HEADERS, json=_body())
        await asyncio.gather(*held)
    _assert_429(scoped, "account_busy")


async def test_subpool_prefers_paced_healthy_account_over_recovering_one():
    pool, ups = _make_pool()
    sick, healthy = pool.get_slot("alt1"), pool.get_slot("alt2")
    sick.consecutive_upstream_errors = 1  # cooldown already over, not yet proven healthy
    sick.service.last_used_at = 1.0  # load order alone would pick it
    healthy.service.next_dispatch_at = time.monotonic() + 0.2
    t0 = time.monotonic()
    res = await run_generation(pool, MODEL, _bundle(), _tools(), allowed_aliases=("alt1", "alt2"))
    assert res.text == "ok-alt2"
    assert time.monotonic() - t0 >= 0.15
    assert ups["alt1"].calls == 0


def test_1095_ladder_cools_longer_each_time_and_resets_after_success():
    pool, _ = _make_pool()
    slot = pool.get_slot("alt1")
    assert SUBPOOL_1095_COOLDOWN_STEPS_S == (45.0, 180.0, 600.0, 1800.0)
    seen = []
    for _ in range(5):
        pool.record_subpool_fault("alt1", "upstream_error", error_code=ERR_1095, model=MODEL)
        seen.append(slot.service.cooldown_remaining_s())
        slot.service.cooldown_until = 0.0  # let the next fault land on an expired cooldown
    for got, want in zip(seen, (45, 180, 600, 1800, 1800)):
        assert want - 1 <= got <= want

    assert pool.record_upstream_success("alt1", model=MODEL)
    assert slot.consecutive_upstream_errors == 0
    pool.record_subpool_fault("alt1", "upstream_error", error_code=ERR_1095, model=MODEL)
    assert 44 <= slot.service.cooldown_remaining_s() <= 45
    assert _clean(pool.get_slot("alt2"))


async def test_subpool_1095_ladder_survives_across_requests_until_a_success():
    pool, ups = _make_pool({"alt1": [_busy_1095()]})
    slot = pool.get_slot("alt1")
    res = await run_generation(pool, MODEL, _bundle(), _tools(), allowed_aliases=("alt1", "alt2"))
    assert res.text == "ok-alt2"
    assert slot.consecutive_upstream_errors == 1
    assert 40 <= slot.service.cooldown_remaining_s() <= 45
    assert _clean(pool.get_slot("alt2"))
    assert _clean(pool.get_slot("main"))


# ---- 4. Canned-reply retries, success bookkeeping, model support and Retry-After on sub-pools ----

CANNED = "I seem to be encountering an error. Can I try something else for you?"


async def test_subpool_canned_reply_moves_on_to_an_untried_account():
    pool, ups = _make_pool({"alt1": [APIError("boom", error_code=1037)], "alt2": [CANNED]})
    async with _http(pool) as http:
        resp = await http.post("/a/alt1,alt2,alt3/v1/chat/completions", headers=HEADERS, json=_body())
    assert resp.status_code == 200, resp.text
    assert resp.json()["choices"][0]["message"]["content"] == "ok-alt3"
    assert [ups[a].calls for a in ("alt1", "alt2", "alt3")] == [1, 1, 1]


async def test_subpool_canned_reply_retry_honors_the_batch_interval():
    pool, ups = _make_pool({"alt1": [CANNED]}, batch_min_interval_s=10.0, queue_timeout_s=0.2)
    busy = pool.get_slot("alt2").service
    busy.last_dispatch_at = time.monotonic()
    busy._has_dispatched = True
    async with _http(pool) as http:
        resp = await http.post("/a/alt1,alt2,alt3/v1/chat/completions", headers=HEADERS, json=_body())
    assert resp.status_code == 200, resp.text
    assert resp.json()["choices"][0]["message"]["content"] == "ok-alt3"
    assert [ups[a].calls for a in ("alt1", "alt2", "alt3")] == [1, 0, 1]


async def test_kept_canned_reply_never_counts_as_a_subpool_success():
    pool, _ = _make_pool({"alt1": [CANNED] * 3, "alt2": [CANNED] * 3})
    for alias in ("alt1", "alt2"):
        slot = pool.get_slot(alias)
        slot.consecutive_upstream_errors = 3
        slot.last_error = "upstream_error(1095)"
    res = await run_generation(pool, MODEL, _bundle(), _tools(), allowed_aliases=("alt1", "alt2"), keep_canned_reply=True)
    assert res.text == CANNED
    assert [pool.get_slot(a).consecutive_upstream_errors for a in ("alt1", "alt2")] == [3, 3]
    assert pool.get_slot("alt1").last_error == "upstream_error(1095)"


async def test_kept_canned_reply_never_restores_single_account_concurrency():
    pool, _ = _make_pool({"alt1": [CANNED] * 3}, per_account_concurrency=4)
    slot = pool.get_slot("alt1")
    slot.pinned_limit, slot.pinned_pauses, slot.pinned_successes = 1, 2, 2
    res = await run_generation(pool, MODEL, _bundle(), _tools(), allowed_aliases=("alt1",), keep_canned_reply=True)
    assert res.text == CANNED
    assert (slot.pinned_limit, slot.pinned_pauses, slot.pinned_successes) == (1, 2, 2)


async def test_subpool_pressure_then_account_without_the_model_is_still_429():
    pool, ups = _make_pool({"alt1": [_busy_1095()]})
    ups["alt2"]._models = [m for m in ups["alt2"]._models if m.model_name != MODEL]
    async with _http(pool) as http:
        resp = await http.post("/a/alt1,alt2/v1/chat/completions", headers=HEADERS, json=_body())
    _assert_429(resp, "upstream_busy")
    assert [ups[a].calls for a in ("alt1", "alt2")] == [1, 0]


async def test_interactive_request_beats_queued_batch_when_a_cooldown_ends():
    pool, _ = _make_pool(per_account_concurrency=1, queue_timeout_s=3.0, reserved_accounts=("alt1", "alt2", "alt3"))
    main = pool.get_slot("main").service
    main.cooldown_until = time.monotonic() + 0.25
    main.cooldown_reason = "503 过载"
    order: list[str] = []

    async def batch() -> None:
        await pool.acquire_slot(model=MODEL, allowed_aliases=("main",), pinned=True, batch=True)
        order.append("batch")

    async def interactive() -> None:
        await pool.acquire_slot(model=MODEL)
        order.append("interactive")

    tb = asyncio.create_task(batch())
    await asyncio.sleep(0.05)
    ti = asyncio.create_task(interactive())
    await asyncio.wait_for(ti, 1.0)
    assert order == ["interactive"]
    tb.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tb


async def test_exhausted_subpool_retry_after_includes_the_batch_interval():
    pool, _ = _make_pool({"alt1": [CANNED] * 3, "alt2": [CANNED] * 3}, batch_min_interval_s=30.0)
    async with _http(pool) as http:
        resp = await http.post("/a/alt1,alt2/v1/chat/completions", headers=HEADERS, json=_body())
    retry_after = _assert_429(resp, "upstream_busy")
    assert 25 <= retry_after <= 30
