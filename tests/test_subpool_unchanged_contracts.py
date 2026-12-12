"""Offline baseline tests: contracts that sub-pool batch handling must leave exactly as they were.

These tests use only interfaces that predate sub-pool batch handling, so the same file passes unchanged on the
previous revision: default ``/v1`` status codes and routing, streaming results, reserved-account isolation and
the single-account adaptive concurrency contract.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

from gemini_webapi.exceptions import APIError
import httpx
import pytest

from app.errors import UpstreamError
from app.gemini_service import SessionState
from app.generation import ToolContext, run_generation
from app.main import create_app
from app.pool import AccountPool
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


def _stream_error(resp: httpx.Response) -> dict | None:
    for line in resp.text.splitlines():
        if line.startswith("data: {") and '"error"' in line:
            err = json.loads(line[len("data: "):])["error"]
            return {"code": err["code"], "status": err["status"]}
    return None


def _clean(slot) -> bool:
    return (
        slot.consecutive_upstream_errors == 0
        and slot.consecutive_503 == 0
        and slot.last_error == ""
        and slot.service.cooldown_until == 0.0
        and not slot.model_cooldowns
    )



async def test_default_route_keeps_load_order_with_a_recovering_account():
    pool, ups = _make_pool(reserved_accounts=("main", "alt3"))
    sick, healthy = pool.get_slot("alt1"), pool.get_slot("alt2")
    sick.consecutive_upstream_errors = 1
    sick.service.last_used_at = 1.0
    healthy.service.next_dispatch_at = time.monotonic() + 0.2
    res = await run_generation(pool, MODEL, _bundle(), _tools())
    assert res.text == "ok-alt1"


# ---- Unchanged contracts ----

async def test_default_route_1095_still_502_after_one_attempt():
    pool, ups = _make_pool({"main": [_busy_1095()]}, reserved_accounts=("alt2", "alt3"))
    pool.active_alias = "main"
    pool.load_balance = False
    async with _http(pool) as http:
        resp = await http.post("/v1/chat/completions", headers=HEADERS, json=_body())
    assert resp.status_code == 502
    assert [ups[a].calls for a in ALIASES] == [1, 0, 0, 0]
    assert pool.get_slot("main").service.cooldown_until == 0.0


async def test_streaming_subpool_1095_keeps_its_previous_result():
    pool, ups = _make_pool({"alt1": [_busy_1095()]})
    pool.get_slot("alt2").service.last_used_at = time.monotonic()
    async with _http(pool) as http:
        resp = await http.post("/a/alt1,alt2/v1/chat/completions", headers=HEADERS, json=_body(stream=True))
    assert resp.status_code == 200
    assert _stream_error(resp) == {"code": "upstream_error", "status": 502}
    assert [ups[a].calls for a in ALIASES] == [0, 1, 0, 0]
    assert pool.get_slot("alt1").consecutive_upstream_errors == 1
    assert pool.get_slot("alt1").service.cooldown_until == 0.0


async def test_default_route_never_picks_reserved_accounts_and_subpool_never_leaves_scope():
    pool, ups = _make_pool(reserved_accounts=("alt2", "alt3"))
    async with _http(pool) as http:
        for _ in range(4):
            assert (await http.post("/v1/chat/completions", headers=HEADERS, json=_body())).status_code == 200
        for _ in range(4):
            r = await http.post("/a/alt2,alt3/v1/chat/completions", headers=HEADERS, json=_body())
            assert r.status_code == 200
    assert ups["main"].calls + ups["alt1"].calls == 4
    assert ups["alt2"].calls + ups["alt3"].calls == 4


async def test_single_account_route_keeps_adaptive_concurrency_contract():
    pool, ups = _make_pool({"alt1": [_busy_1095(), "after"]}, per_account_concurrency=4)
    slot = pool.get_slot("alt1")
    async with _http(pool) as http:
        first = await http.post("/a/alt1/v1/chat/completions", headers=HEADERS, json=_body())
        second = await http.post("/a/alt1/v1/chat/completions", headers=HEADERS, json=_body())
    _assert_429(first, "upstream_busy")
    assert second.status_code == 200
    assert slot.pinned_limit == 2
    assert slot.consecutive_upstream_errors == 0
    assert slot.service.cooldown_until == 0.0


async def test_status_keeps_existing_top_level_fields():
    pool, _ = _make_pool()
    async with _http(pool) as http:
        status = (await http.get("/v1/status", headers=HEADERS)).json()
    for key in ("status", "active_alias", "accounts", "queued_requests", "reserved_accounts", "recent_logs"):
        assert key in status


async def test_unscoped_run_generation_rejects_batch_specific_errors_unchanged():
    pool, ups = _make_pool({"main": [_overload_503()]}, reserved_accounts=("alt1", "alt2", "alt3"))
    pool.active_alias = "main"
    with pytest.raises(UpstreamError) as exc:
        await run_generation(pool, MODEL, _bundle(), _tools())
    assert exc.value.status_code == 503
    assert exc.value.code == "upstream_overloaded"


async def test_default_route_busy_beyond_queue_budget_keeps_503():
    pool, _ = _make_pool(per_account_concurrency=1, queue_timeout_s=0.1, work_s=0.5, reserved_accounts=("alt2", "alt3"))
    async with _http(pool) as http:
        held = [
            asyncio.create_task(http.post("/a/main/v1/chat/completions", headers=HEADERS, json=_body())),
            asyncio.create_task(http.post("/a/alt1/v1/chat/completions", headers=HEADERS, json=_body())),
        ]
        await asyncio.sleep(0.05)
        default = await http.post("/v1/chat/completions", headers=HEADERS, json=_body())
        await asyncio.gather(*held)
    assert default.status_code == 503
    assert default.json()["error"]["code"] == "gateway_queue_timeout"


async def test_streaming_subpool_busy_keeps_its_previous_result():
    pool, _ = _make_pool(per_account_concurrency=1, queue_timeout_s=0.1, work_s=0.5, reserved_accounts=("alt2", "alt3"))
    async with _http(pool) as http:
        held = [
            asyncio.create_task(http.post("/a/main/v1/chat/completions", headers=HEADERS, json=_body())),
            asyncio.create_task(http.post("/a/alt1/v1/chat/completions", headers=HEADERS, json=_body())),
        ]
        await asyncio.sleep(0.05)
        streamed = await http.post("/a/main,alt1/v1/chat/completions", headers=HEADERS, json=_body(stream=True))
        await asyncio.gather(*held)
    assert streamed.status_code == 200
    assert _stream_error(streamed) == {"code": "gateway_queue_timeout", "status": 503}


async def test_streaming_requests_ignore_coalescing_and_batch_pacing_settings():
    pool, ups = _make_pool(reserved_accounts=("main", "alt3"))
    for attr, value in (("batch_min_interval_s", 5.0), ("batch_coalesce_ms", 2000.0)):
        setattr(pool, attr, value)
    t0 = time.monotonic()
    async with _http(pool) as http:
        responses = await asyncio.gather(*(
            http.post("/a/alt1,alt2/v1/chat/completions", headers=HEADERS, json=_body(stream=True, text=f"[{{\"id\": {i}, \"input\": \"x\"}}]"))
            for i in range(3)
        ))
        default = [await http.post("/v1/chat/completions", headers=HEADERS, json=_body()) for _ in range(3)]
    assert time.monotonic() - t0 < 0.5
    assert all(r.status_code == 200 for r in responses + default)
    assert [ups[a].calls for a in ("main", "alt3")] == [0, 0]
    assert ups["alt1"].calls + ups["alt2"].calls == 6
