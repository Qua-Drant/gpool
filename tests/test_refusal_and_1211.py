"""Regression tests for canned refusal detection/anti-poisoning and upstream 1211 two-tier failover."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta
import json
import secrets
import time
from types import SimpleNamespace

from gemini_webapi.exceptions import APIError
import httpx
import pytest

from app import generation
from app.errors import UpstreamError
from app.gemini_service import GeminiService, SessionState
from app.generation import ToolContext, run_generation, stream_generation
from app.main import create_app
from app.pool import AccountPool
from app.tools import ToolChoice, ToolSpec
from app.translation import PromptBundle
from app.tui import Palette, UIState, _ANSI_RE, render_frame, vis_width

MODEL_PRO = "gemini-neon"
MODEL_COMMON = "gemini-4-hydrogen"
PRO_MODELS = (MODEL_COMMON, MODEL_PRO, "gemini-carbon")
PLUS_MODELS = (MODEL_COMMON,)

CANNED_ENCOUNTERED = "I encountered an error doing what you asked. Could you try again?"
CANNED_SEEM = "I seem to be encountering an error. Can I try something else for you?"
CANNED_HARD_TIME = "I'm having a hard time fulfilling your request. Can I help you with something else instead?"


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _output(text: str, thoughts: str = "") -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts=thoughts, images=[], videos=[], media=[])


class _ScriptedClient:
    def __init__(
        self,
        alias: str,
        script: list,
        calls: list,
        *,
        models: tuple[str, ...] = PRO_MODELS,
    ) -> None:
        self.alias = alias
        self.script = list(script)
        self.calls = calls
        self.access_token = f"fake-token-{alias}"
        self.cookies = httpx.Cookies()
        self.client = None
        self._models = [
            SimpleNamespace(model_name=m, is_available=True, locked=False, capacity=2 if len(models) > 1 else 4)
            for m in models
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

    def _next(self, prompt: str):
        self.calls.append((self.alias, prompt))
        return self.script.pop(0)

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, **kwargs):
        step = self._next(prompt)
        if isinstance(step, tuple) and len(step) == 3 and step[0] == "delay":
            await asyncio.sleep(step[1])
            step = step[2]
        if isinstance(step, BaseException):
            raise step
        last = step[-1]
        if isinstance(last, tuple):
            return _output(last[0], last[1])
        return _output(last)

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, **kwargs):
        step = self._next(prompt)
        if isinstance(step, BaseException):
            raise step
        for item in step:
            if isinstance(item, BaseException):
                raise item
            if isinstance(item, tuple):
                yield _output(item[0], item[1])
            else:
                yield _output(item)


def _make_pool(
    specs: list[tuple[str, list, tuple[str, ...]]],
    *,
    auto_failover: bool = True,
    load_balance: bool = False,
) -> tuple[AccountPool, list]:
    calls: list = []
    pool = AccountPool(fixture_port=None, auto_failover=auto_failover, load_balance=load_balance, port=48963)
    now = time.monotonic()
    for idx, (alias, script, models) in enumerate(specs):
        slot = pool.add_slot(alias, f"psid-{alias}", f"ts-{alias}", {})
        client = _ScriptedClient(alias, script, calls, models=models)
        slot.service.client = client
        slot.service.state = SessionState.ACTIVE
        slot.service.rotate_at = now + 3600.0
        slot.service.last_used_at = now - (len(specs) - idx) * 10.0
        slot.service._detect_tier()
    return pool, calls


def _bundle() -> PromptBundle:
    return PromptBundle(prompt="FULL PROMPT")


def _tools(*, active: bool = False) -> ToolContext:
    if not active:
        return ToolContext(specs=[], choice=ToolChoice())
    specs = [
        ToolSpec(
            name="read",
            description="Read a workspace file.",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        )
    ]
    return ToolContext(specs=specs, choice=ToolChoice("auto"))


async def _run(
    pool: AccountPool,
    model: str,
    *,
    stream: bool,
    bundle: PromptBundle | None = None,
    tools: ToolContext | None = None,
    diag: dict | None = None,
):
    b = bundle or _bundle()
    t = tools or _tools()
    d = {} if diag is None else diag
    if not stream:
        return (await run_generation(pool, model, b, t, diag=d)).text
    final = None
    async for res, is_final in stream_generation(pool, model, b, t, [False], diag=d):
        if is_final:
            final = res.text
    return final


@pytest.fixture(autouse=True)
def _clean_caches():
    generation._TOOL_CATALOG_CACHE.clear()
    yield
    generation._TOOL_CATALOG_CACHE.clear()


# ---- 1. Refusal detector precision & guards ----

@pytest.mark.parametrize("sample", [CANNED_ENCOUNTERED, CANNED_SEEM, CANNED_HARD_TIME])
def test_refusal_detector_matches_new_and_existing_canned_errors(sample: str):
    assert generation._is_refusal(sample) is True
    assert generation._is_refusal(f"  {sample.upper()}  ") is True


def test_refusal_detector_guards_thoughts_and_long_explanations():
    assert generation._is_refusal(CANNED_ENCOUNTERED, thoughts="Investigating root cause.") is False
    assert generation._is_refusal(CANNED_SEEM, thoughts="Step 1") is False
    long_reply = CANNED_ENCOUNTERED + " " + ("Here is the detailed analysis of why this occurred. " * 6)
    assert len(long_reply) > 240
    assert generation._is_refusal(long_reply) is False
    assert generation._is_refusal("Why do you say 'I seem to be encountering an error'?") is False
    assert generation._might_be_refusal_prefix("I encountered", thoughts="Thinking...") is False
    assert generation._might_be_refusal_prefix(long_reply) is False
    assert generation._might_be_refusal_prefix("I seem to be") is True


# ---- 2. Full-prompt retry, unresolved diag flag, anti-poisoning, streaming zero-loss ----

@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("canned", [CANNED_ENCOUNTERED, CANNED_SEEM])
async def test_new_canned_errors_trigger_full_prompt_retry_and_recover(stream: bool, canned: str):
    pool, calls = _make_pool([("main", [[canned[:18], canned], ["recovered-ok"]], PRO_MODELS)])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=stream, diag=diag)

    assert text == "recovered-ok"
    assert diag["refusal_retried"] is True
    assert diag["refusal_unresolved"] is False
    assert [c[1] for c in calls] == ["FULL PROMPT", "FULL PROMPT"]


@pytest.mark.parametrize("stream", [False, True])
async def test_unresolved_refusal_after_retry_sets_diag_flag(stream: bool):
    pool, calls = _make_pool([("main", [[CANNED_ENCOUNTERED], [CANNED_SEEM], ["never"]], PRO_MODELS)])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=stream, diag=diag)

    assert text == CANNED_SEEM
    assert diag["refusal_retried"] is True
    assert diag["refusal_unresolved"] is True
    assert len(calls) == 2


async def test_stream_long_answer_starting_with_refusal_prefix_flushes_without_false_retry():
    long_body = CANNED_ENCOUNTERED + " " + ("Here is the full troubleshooting walkthrough. " * 6)
    assert len(long_body) > 240
    pool, calls = _make_pool(
        [("main", [[CANNED_ENCOUNTERED[:30], CANNED_ENCOUNTERED, long_body], ["must-not-retry"]], PRO_MODELS)]
    )
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=True, tools=_tools(active=True), diag=diag)

    assert text == long_body
    assert diag["refusal_retried"] is False
    assert diag["refusal_unresolved"] is False
    assert len(calls) == 1


async def test_stream_short_prefix_reply_has_zero_loss_via_http():
    pool, calls = _make_pool([("main", [["I"], ["never"]], PRO_MODELS)])
    token = secrets.token_hex(32)
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    body = {"model": MODEL_PRO, "stream": True, "messages": [{"role": "user", "content": "Say I"}]}

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.post("/v1/chat/completions", headers=headers, json=body)
        assert resp.status_code == 200
        visible = []
        for line in resp.text.splitlines():
            if line.startswith("data: ") and line != "data: [DONE]":
                ch = json.loads(line[6:])["choices"][0]
                if "content" in (ch.get("delta") or {}):
                    visible.append(ch["delta"]["content"])
        assert "".join(visible) == "I"
        assert len(calls) == 1
        rec = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
        assert rec["refusal_retried"] is False
        assert rec["refusal_unresolved"] is False


@pytest.mark.parametrize("stream", [False, True])
async def test_http_diag_and_log_note_mark_refusal_unresolved(stream: bool):
    pool, _ = _make_pool([("main", [[CANNED_ENCOUNTERED], [CANNED_SEEM]], PRO_MODELS)])
    token = secrets.token_hex(32)
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    body = {"model": MODEL_PRO, "stream": stream, "messages": [{"role": "user", "content": "hello"}]}

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.post("/v1/chat/completions", headers=headers, json=body)
        assert resp.status_code == 200
        rec = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
        assert rec["refusal_retried"] is True
        assert rec["refusal_unresolved"] is True
        assert "refusal" in list(pool.event_log)[-1]["note"]


async def test_local_title_diag_includes_refusal_unresolved_false():
    pool, _ = _make_pool([("main", [["unused"]], PRO_MODELS)])
    token = secrets.token_hex(32)
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    body = {
        "model": MODEL_PRO,
        "stream": False,
        "messages": [
            {"role": "system", "content": "You name conversations so the user can find them later."},
            {"role": "user", "content": "Reply with only the title.\n<message>Fix gateway tests</message>"},
        ],
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.post("/v1/chat/completions", headers=headers, json=body)
        assert resp.status_code == 200
        rec = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
        assert rec["status"] == "local_title"
        assert rec["refusal_unresolved"] is False


# ---- 3. Upstream 1211 per-model short cooldown (never needs_renew), fast failover, anti-amplification ----

@pytest.mark.parametrize("stream", [False, True])
async def test_1211_per_model_first_20s_second_60s_never_marks_renew_and_fails_over(
    stream: bool, monkeypatch
):
    now = [1000.0]
    monkeypatch.setattr("app.pool.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: now[0])

    err1 = APIError("secret-raw-1211-1", error_code=1211)
    err2 = APIError("secret-raw-1211-2", error_code=1211)
    pool, calls = _make_pool([
        ("alt1", [err1, err2], PRO_MODELS),
        ("alt2", [["wrong-plan"]], PLUS_MODELS),
        ("main", [["ok-after-1st-1211"], ["ok-after-2nd-1211"]], PRO_MODELS),
    ])
    alt1 = pool.get_slot("alt1")
    assert alt1 is not None

    # 1st 1211 on gemini-neon: 20s model-only cooldown, slot stays ACTIVE, needs_renew=False, single-hop failover to main.
    diag1: dict = {}
    text1 = await _run(pool, MODEL_PRO, stream=stream, diag=diag1)
    assert text1 == "ok-after-1st-1211"
    assert alt1.consecutive_model_1211.get(MODEL_PRO) == 1
    assert alt1.model_cooldown_remaining_s(MODEL_PRO) == 20
    assert alt1.model_cooldown_remaining_s(MODEL_COMMON) == 0
    assert alt1.service.cooldown_remaining_s() == 0
    assert alt1.status_badge() == "ACTIVE"
    assert alt1.consecutive_upstream_errors == 0
    assert alt1.last_error == "upstream_error(1211)"
    assert alt1.needs_renew is False
    assert alt1.renew_reason == ""
    assert diag1["failover_from"] == "alt1"
    assert diag1["account"] == "main"
    assert [c[0] for c in calls] == ["alt1", "main"]

    # After 20s thaw, 2nd consecutive 1211 on gemini-neon: 60s model-only cooldown, STILL ACTIVE and needs_renew=False.
    now[0] += 25.0
    pool.active_alias = "alt1"
    diag2: dict = {}
    text2 = await _run(pool, MODEL_PRO, stream=stream, diag=diag2)
    assert text2 == "ok-after-2nd-1211"
    assert alt1.consecutive_model_1211.get(MODEL_PRO) == 2
    assert alt1.model_cooldown_remaining_s(MODEL_PRO) == 60
    assert alt1.model_cooldown_remaining_s(MODEL_COMMON) == 0
    assert alt1.service.cooldown_remaining_s() == 0
    assert alt1.status_badge() == "ACTIVE"
    assert alt1.needs_renew is False
    assert alt1.renew_reason == ""
    assert diag2["failover_from"] == "alt1"
    assert diag2["account"] == "main"
    assert [c[0] for c in calls] == ["alt1", "main", "alt1", "main"]
    snap = pool.snapshot(include_model_fields=False)
    assert snap["renew_accounts"] == []
    assert "secret-raw-1211" not in str(snap)


def test_1211_neutral_last_notice_without_failover_or_renew_claim(monkeypatch):
    now = [1500.0]
    monkeypatch.setattr("app.pool.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: now[0])

    pool = AccountPool(auto_failover=False, port=48963)
    slot = pool.add_slot("alt1", "p1", "t1", {})
    slot.service.state = SessionState.ACTIVE

    assert pool.record_upstream_error("alt1", error_code=1211, model=MODEL_PRO) is True
    assert "短退避 20s" in pool.last_notice
    assert "并切号" not in pool.last_notice
    assert "建议续期" not in pool.last_notice
    assert slot.needs_renew is False
    assert slot.status_badge() == "ACTIVE"

    assert pool.record_upstream_error("alt1", error_code=1211, model=MODEL_PRO) is True
    assert "短退避 60s" in pool.last_notice
    assert "并切号" not in pool.last_notice
    assert "建议续期" not in pool.last_notice
    assert slot.needs_renew is False
    assert slot.status_badge() == "ACTIVE"


@pytest.mark.parametrize("stream", [False, True])
async def test_1211_on_one_model_never_blocks_other_model_and_other_model_success_preserves_cooldown(
    stream: bool, monkeypatch
):
    now = [1800.0]
    monkeypatch.setattr("app.pool.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: now[0])

    pool, calls = _make_pool([
        ("alt1", [APIError("e1211-1", error_code=1211), ["h2-ok-1"], APIError("e1211-2", error_code=1211), ["h2-ok-2"]], PRO_MODELS),
        ("main", [["neon-main-1"], ["neon-main-2"]], PRO_MODELS),
    ])
    alt1 = pool.get_slot("alt1")
    assert alt1 is not None

    # 1st 1211 on gemini-neon fails over to main; alt1 cools 20s on gemini-neon only.
    assert await _run(pool, MODEL_PRO, stream=stream) == "neon-main-1"
    assert alt1.model_cooldown_remaining_s(MODEL_PRO) == 20
    assert alt1.status_badge() == "ACTIVE"

    # Immediately call gemini-4-hydrogen pinned to alt1 -> must succeed with zero wait and preserve neon cooldown!
    diag_h2: dict = {}
    if not stream:
        res_h2 = (
            await run_generation(
                pool,
                MODEL_COMMON,
                _bundle(),
                _tools(),
                diag=diag_h2,
                allowed_aliases=("alt1",),
            )
        ).text
    else:
        res_h2 = None
        async for res, is_final in stream_generation(
            pool,
            MODEL_COMMON,
            _bundle(),
            _tools(),
            [False],
            diag=diag_h2,
            allowed_aliases=("alt1",),
        ):
            if is_final:
                res_h2 = res.text
    assert res_h2 == "h2-ok-1"
    assert diag_h2["account"] == "alt1"
    assert alt1.consecutive_model_1211.get(MODEL_PRO) == 1
    assert alt1.model_cooldown_remaining_s(MODEL_PRO) == 20

    # After 25s thaw, 2nd 1211 on gemini-neon escalates to 60s (proving h2 success did NOT reset neon counter).
    now[0] += 25.0
    pool.active_alias = "alt1"
    assert await _run(pool, MODEL_PRO, stream=stream) == "neon-main-2"
    assert alt1.consecutive_model_1211.get(MODEL_PRO) == 2
    assert alt1.model_cooldown_remaining_s(MODEL_PRO) == 60
    assert alt1.needs_renew is False

    # Even during 60s neon cooldown, alt1 still serves gemini-4-hydrogen immediately.
    res_h2_2 = (
        await run_generation(
            pool,
            MODEL_COMMON,
            _bundle(),
            _tools(),
            diag={},
            allowed_aliases=("alt1",),
        )
    ).text
    assert res_h2_2 == "h2-ok-2"
    assert alt1.model_cooldown_remaining_s(MODEL_PRO) == 60
    assert alt1.needs_renew is False


async def test_1211_reasoning_suffix_shares_canonical_model_cooldown(monkeypatch):
    now = [1900.0]
    monkeypatch.setattr("app.pool.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: now[0])

    pool, calls = _make_pool([
        ("alt1", [APIError("e1211", error_code=1211), ["h2-on-alt1"]], PRO_MODELS),
        ("main", [["neon-failover"], ["neon-direct-main"]], PRO_MODELS),
    ])
    alt1 = pool.get_slot("alt1")
    assert alt1 is not None

    assert await _run(pool, f"{MODEL_PRO}-high", stream=False) == "neon-failover"
    assert alt1.model_cooldown_remaining_s(MODEL_PRO) == 20
    assert alt1.model_cooldown_remaining_s(f"{MODEL_PRO}-deep") == 20

    # Subsequent base gemini-neon request skips cooling alt1 even if active_alias points back to alt1.
    pool.active_alias = "alt1"
    assert await _run(pool, MODEL_PRO, stream=False) == "neon-direct-main"
    assert [c[0] for c in calls] == ["alt1", "main", "main"]

    # Common model on alt1 remains unaffected.
    assert (
        await run_generation(pool, MODEL_COMMON, _bundle(), _tools(), allowed_aliases=("alt1",))
    ).text == "h2-on-alt1"


async def test_1211_same_model_success_and_clear_reset_while_epoch_blocks_stale_success(monkeypatch):
    now = [2100.0]
    monkeypatch.setattr("app.pool.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: now[0])

    pool = AccountPool(auto_failover=False, port=48963)
    slot = pool.add_slot("alt1", "p1", "t1", {})
    slot.service.state = SessionState.ACTIVE

    stale_epoch = pool.slot_error_epoch("alt1")
    assert pool.record_upstream_error("alt1", error_code=1211, model=MODEL_PRO) is True
    assert slot.model_cooldown_remaining_s(MODEL_PRO) == 20
    assert slot.consecutive_model_1211.get(MODEL_PRO) == 1

    # Concurrent slow success started before the 1211 must NOT overwrite the newer cooldown/counter.
    assert pool.record_upstream_success("alt1", expected_error_epoch=stale_epoch, model=MODEL_PRO) is False
    assert slot.model_cooldown_remaining_s(MODEL_PRO) == 20
    assert slot.consecutive_model_1211.get(MODEL_PRO) == 1

    # Genuine success on the same model with current epoch clears cooldown, counter, and notice.
    cur_epoch = pool.slot_error_epoch("alt1")
    assert pool.record_upstream_success("alt1", expected_error_epoch=cur_epoch, model=MODEL_PRO) is True
    assert slot.model_cooldown_remaining_s(MODEL_PRO) == 0
    assert slot.consecutive_model_1211.get(MODEL_PRO, 0) == 0
    assert "恢复正常" in pool.last_notice

    # Next 1211 starts back at 20s (not 60s), and clear_error_state() / re-auth wipes model cooldowns too.
    assert pool.record_upstream_error("alt1", error_code=1211, model=MODEL_PRO) is True
    assert slot.model_cooldown_remaining_s(MODEL_PRO) == 20
    slot.clear_error_state()
    assert slot.model_cooldowns == {}
    assert slot.consecutive_model_1211 == {}


async def test_1211_concurrent_slow_http_success_cannot_overwrite_newer_model_cooldown():
    pool, _ = _make_pool([
        ("alt1", [("delay", 0.08, ["slow-neon-ok"]), APIError("newer-1211", error_code=1211)], PRO_MODELS),
        ("main", [["failover-neon-ok"]], PRO_MODELS),
    ])
    token = secrets.token_hex(32)
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        req_slow = asyncio.create_task(
            http.post(
                "/v1/chat/completions",
                headers=headers,
                json={"model": MODEL_PRO, "stream": False, "messages": [{"role": "user", "content": "slow req"}]},
            )
        )
        await asyncio.sleep(0.015)
        r_1211 = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_PRO, "stream": False, "messages": [{"role": "user", "content": "1211 req"}]},
        )
        assert r_1211.status_code == 200
        assert r_1211.json()["choices"][0]["message"]["content"] == "failover-neon-ok"
        r_slow = await req_slow
        assert r_slow.status_code == 200
        assert r_slow.json()["choices"][0]["message"]["content"] == "slow-neon-ok"

    alt1 = pool.get_slot("alt1")
    assert alt1 is not None
    assert alt1.consecutive_model_1211.get(MODEL_PRO) == 1
    assert alt1.model_cooldown_remaining_s(MODEL_PRO) > 0
    assert alt1.needs_renew is False
    assert alt1.status_badge() == "ACTIVE"


async def test_1211_all_supporting_slots_cooling_never_hammers_and_never_blocks_other_model():
    pool, calls = _make_pool(
        [
            ("alt1", [["h2-alt1"]], PRO_MODELS),
            ("main", [["h2-main"]], PRO_MODELS),
            ("alt2", [["h2-alt2"]], PLUS_MODELS),
        ],
        load_balance=True,
    )
    pool.record_upstream_error("alt1", error_code=1211, model=MODEL_PRO)
    pool.record_upstream_error("main", error_code=1211, model=MODEL_PRO)

    # All PRO slots are in gemini-neon cooldown: bare pool cleanly returns 503 with Retry-After and ZERO upstream hits.
    with pytest.raises(UpstreamError) as exc:
        await _run(pool, MODEL_PRO, stream=False)
    assert exc.value.status_code == 503
    assert exc.value.code == "upstream_overloaded"
    assert exc.value.retry_after is not None and exc.value.retry_after > 0
    assert calls == []

    # Common model on alt1 & main is 100% unblocked and succeeds immediately.
    assert (await run_generation(pool, MODEL_COMMON, _bundle(), _tools(), allowed_aliases=("alt1",))).text == "h2-alt1"
    assert (await run_generation(pool, MODEL_COMMON, _bundle(), _tools(), allowed_aliases=("main",))).text == "h2-main"

    # With sufficient queue_timeout_s budget, waits cleanly until the shortest model cooldown thaws and succeeds.
    wait_pool, wait_calls = _make_pool([("alt1", [["neon-after-thaw"]], PRO_MODELS)], load_balance=False)
    wait_pool.queue_timeout_s = 1.0
    alt1_w = wait_pool.get_slot("alt1")
    assert alt1_w is not None
    alt1_w.model_cooldowns[MODEL_PRO] = time.monotonic() + 0.05
    alt1_w.consecutive_model_1211[MODEL_PRO] = 1
    assert await _run(wait_pool, MODEL_PRO, stream=False) == "neon-after-thaw"
    assert [c[0] for c in wait_calls] == ["alt1"]
    assert alt1_w.model_cooldown_remaining_s(MODEL_PRO) == 0
    assert alt1_w.consecutive_model_1211.get(MODEL_PRO, 0) == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_1211_skips_same_account_retry_and_fails_over_once(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("e1211", error_code=1211)], PRO_MODELS),
        ("main", [["ok-main"]], PRO_MODELS),
    ])

    text = await _run(pool, MODEL_PRO, stream=stream)
    assert text == "ok-main"
    # Must NOT resend on alt1; directly fail over once to main.
    assert [c[0] for c in calls] == ["alt1", "main"]


@pytest.mark.parametrize("stream", [False, True])
async def test_1211_failover_then_refusal_still_retries_on_same_account(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("e1211", error_code=1211)], PRO_MODELS),
        ("main", [[CANNED_HARD_TIME], ["recovered-after-failover"], ["must-not-run-4th-call"]], PRO_MODELS),
    ])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=stream, diag=diag)

    # alt1 sits in its 1211 model cooldown, so the refusal retry stays on main with the full prompt.
    assert text == "recovered-after-failover"
    assert [(c[0], c[1]) for c in calls] == [("alt1", "FULL PROMPT"), ("main", "FULL PROMPT"), ("main", "FULL PROMPT")]
    assert diag["failover_from"] == "alt1"
    assert diag["refusal_retried"] is True
    assert diag["refusal_unresolved"] is False


@pytest.mark.parametrize("stream", [False, True])
async def test_1211_never_cascades_beyond_one_failover_hop(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("a", error_code=1211)], PRO_MODELS),
        ("alt2", [APIError("b", error_code=1211)], PRO_MODELS),
        ("main", [["must-not-cascade"]], PRO_MODELS),
    ])

    with pytest.raises(UpstreamError) as exc:
        await _run(pool, MODEL_PRO, stream=stream)
    assert exc.value.status_code == 502
    assert [c[0] for c in calls] == ["alt1", "alt2"]
    assert pool.get_slot("alt1").model_cooldown_remaining_s(MODEL_PRO) > 0
    assert pool.get_slot("alt2").model_cooldown_remaining_s(MODEL_PRO) > 0
    assert pool.get_slot("alt1").service.cooldown_remaining_s() == 0
    assert pool.get_slot("alt2").service.cooldown_remaining_s() == 0
    assert pool.get_slot("alt1").needs_renew is False
    assert pool.get_slot("alt2").needs_renew is False


async def test_1211_stream_after_output_started_never_retries():
    pool, calls = _make_pool([
        ("alt1", [["partial-text", APIError("mid-1211", error_code=1211)]], PRO_MODELS),
        ("main", [["must-not-run"]], PRO_MODELS),
    ])
    seen = []
    with pytest.raises(UpstreamError) as exc:
        async for res, is_final in stream_generation(pool, MODEL_PRO, _bundle(), _tools(), [False], diag={}):
            seen.append((res.text, is_final))
    assert exc.value.status_code == 502
    assert seen == [("partial-text", False)]
    assert [c[0] for c in calls] == ["alt1"]
    assert pool.get_slot("alt1").model_cooldown_remaining_s(MODEL_PRO) > 0
    assert pool.get_slot("alt1").service.cooldown_remaining_s() == 0
    assert pool.get_slot("alt1").needs_renew is False


def test_1211_never_shrinks_longer_cooldown_and_success_clears_state(monkeypatch):
    now = [2000.0]
    monkeypatch.setattr("app.pool.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: now[0])

    pool = AccountPool(auto_failover=False, port=48963)
    slot = pool.add_slot("alt1", "p1", "t1", {})
    slot.service.state = SessionState.ACTIVE

    # Prime 1155 x2 (120s whole-slot renew cooldown)
    pool.record_upstream_error("alt1", error_code=1155)
    pool.record_upstream_error("alt1", error_code=1155)
    assert slot.service.cooldown_remaining_s() == 120
    assert slot.service.cooldown_reason == "连续1155·需续期"

    # 5s later, 1211 on gemini-neon must NOT shrink 115s whole-slot cooldown or overwrite reason/needs_renew
    now[0] += 5.0
    assert pool.record_upstream_error("alt1", error_code=1211, model=MODEL_PRO) is True
    assert slot.service.cooldown_remaining_s() == 115
    assert slot.service.cooldown_reason == "连续1155·需续期"
    assert slot.needs_renew is True
    assert slot.model_cooldown_remaining_s(MODEL_PRO) == 20
    assert slot.effective_cooldown_until(MODEL_PRO) == now[0] + 115.0

    # Genuine unscoped success clears whole-slot + model 1211 state and notice
    pool.record_upstream_success("alt1")
    assert slot.consecutive_model_1211 == {}
    assert slot.model_cooldowns == {}
    assert slot.consecutive_upstream_errors == 0
    assert slot.service.cooldown_remaining_s() == 0
    assert slot.service.cooldown_reason == ""
    assert slot.needs_renew is False
    assert "恢复正常" in pool.last_notice


@pytest.mark.parametrize(("cols", "rows"), [(84, 24), (104, 28), (120, 35), (148, 46)])
@pytest.mark.parametrize("tab", [1, 2, 3, 4])
def test_tui_and_status_six_state_invariant_under_1211_model_cooldown(cols: int, rows: int, tab: int, monkeypatch):
    fixed_now = 3000.0
    monkeypatch.setattr("app.pool.time.monotonic", lambda: fixed_now)
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: fixed_now)
    pal = Palette(truecolor=True)

    pool1 = AccountPool(port=48963)
    s1 = pool1.add_slot("main", "p1", "t1", {})
    s2 = pool1.add_slot("alt1", "p2", "t2", {})
    s1.service.state = SessionState.ACTIVE
    s1.service.tier_label = "PRO"
    s2.service.state = SessionState.ACTIVE
    s2.service.tier_label = "PRO"

    for expected_cool in (20, 60):
        pool1.record_upstream_error("alt1", error_code=1211, model=MODEL_PRO)
        snap = pool1.snapshot(include_model_fields=False)
        total = (
            snap["active_accounts"]
            + snap["cooling_accounts"]
            + snap["expired_accounts"]
            + snap["idle_accounts"]
            + snap["authenticating_accounts"]
            + snap["closed_accounts"]
        )
        assert total == snap["total_accounts"] == 2
        assert snap["active_accounts"] == 2
        assert snap["cooling_accounts"] == 0
        assert snap["renew_accounts"] == []
        assert snap["renew_needed_count"] == 0
        alt1_row = next(a for a in snap["accounts"] if a["alias"] == "alt1")
        assert alt1_row["status"] == "ACTIVE"
        assert alt1_row["needs_renew"] is False
        assert alt1_row["model_cooldowns"] == {MODEL_PRO: expected_cool}

        frame = render_frame(snap, cols, rows, ui=UIState(active_tab=tab, selected_account=1), pal=pal)
        lines = frame.splitlines()
        assert 1 <= len(lines) <= rows
        for ln in lines:
            assert vis_width(ln) <= cols
            plain_ln = _strip_ansi(ln).strip()
            if plain_ln.startswith("│"):
                assert plain_ln.endswith("│"), f"broken border: {plain_ln!r}"
        plain = _strip_ansi(frame)
        assert "建议续期" not in plain
        assert "并切号" not in plain


# ---- 4. Localized whole-sentence detection, separate refusal budget, account-switching retry, diag samples ----

CANNED_ZH = "由于程序代码的局限，我没法办到。"


@pytest.mark.parametrize(
    "sample",
    [
        CANNED_ZH,
        "  由于程序代码的局限,我没法办到。  ",
        "由于程序代码的局限， 我没法办到",
        "身为一个语言模型，我没办法提供这方面的帮助。",
        "我是一个语言模型，这超出了我的设计用途。",
        "我只会生成文本，你提出的问题超出了我的程序逻辑范畴。",
        "I’m a text-based AI and can’t help with that.",
        "I'm a language model and don't have the capacity to help with that.",
        "I’m having a hard time fulfilling your request. Can I help you with something else instead?",
    ],
)
def test_refusal_detector_matches_localized_whole_sentences(sample: str):
    assert generation._is_refusal(sample) is True


def test_refusal_detector_localized_guards():
    assert generation._is_refusal("由于程序代码的局限") is False
    assert generation._might_be_refusal_prefix("由于") is True
    assert generation._might_be_refusal_prefix("由于程序代码的局限，我") is True
    assert generation._is_refusal("为什么你会说「由于程序代码的局限，我没法办到」？") is False
    assert generation._is_refusal(CANNED_ZH, thoughts="先读文件。") is False
    long_zh = CANNED_ZH + "下面是详细的原因分析和替代方案，" * 20
    assert len(long_zh) > 240
    assert generation._is_refusal(long_zh) is False
    assert generation._might_be_refusal_prefix("由于网络原因，下载失败了。") is False
    assert generation._is_refusal("我是一个语言模型，可以帮你整理这份清单：") is False
    assert generation._is_refusal("我只会生成文本，图片需要你另行准备。") is False


ZH_STEM_SAMPLES = [
    "我只是一个语言模型，不具备这方面的信息或能力，因此没法帮到你。",
    "我只是一个语言模型，无法提供这方面的帮助。",
    "身为一个语言模型，我没办法帮你处理这个请求。",
    "我是一个语言模型，帮不了你这个忙。",
    "我是一个文本 AI，这超出了我的能力范围。",
    "我只是一个文本AI，无法提供这方面的帮助。",
    "我只会生成文本，这个问题超出了我的能力范围。",
]


@pytest.mark.parametrize("sample", ZH_STEM_SAMPLES)
def test_refusal_detector_matches_reworded_chinese_canned_replies(sample: str):
    assert generation._is_refusal(sample) is True
    assert generation._might_be_refusal_prefix(sample[:3]) is True


@pytest.mark.parametrize(
    "sample",
    [
        "我是一个语言模型，由 Google 训练。",
        "我是一个语言模型，无法直接访问网页。不过你可以把内容贴给我，我来总结。",
        "我只是一个语言模型，无法提供这方面的帮助" + "，但下面列出几条可以自己核对的线索" * 4,
        "作为参考：我是一个语言模型，无法提供这方面的帮助。",
        "我是一个文本 AI，可以帮你写代码。",
        "我是一个文本 AI，无法直接看图。你可以把文字贴给我，我来分析。",
    ],
)
def test_reworded_chinese_detection_keeps_real_answers(sample: str):
    assert generation._is_refusal(sample) is False
    assert generation._is_refusal(ZH_STEM_SAMPLES[1], thoughts="先想一想。") is False


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("first_reply", "expected_calls"),
    [
        pytest.param("我是一个文本 AI，无法直接看图，但可以根据描述帮你分析。", 1, id="offers-help"),
        pytest.param("我是一个文本 AI，不能直接运行代码，但可以逐行解释它", 1, id="no-final-punctuation"),
        pytest.param("我是一个文本 AI，无法直接看图，不过，你可以贴出图中文字。", 1, id="suggests-workaround"),
        pytest.param("我是一个文本 AI，无法直接看图，但我能根据描述帮你分析。", 1, id="offers-concrete-help"),
        pytest.param("我只是一个文本AI，无法读取附件，不过建议你贴出关键段落", 1, id="gives-advice"),
        pytest.param("我是一个文本 AI，无法读取附件，先核对文件末尾是否有空行。", 1, id="answers-after-limitation"),
        pytest.param("我是一个文本 AI，无法执行命令：先运行 git status 查看工作区", 1, id="answers-after-colon"),
        pytest.param("我是一个文本 AI，无法提供这方面的帮助，先贴出你无法解析的段落", 1, id="answer-with-another-limitation-cue"),
        pytest.param("我是一个文本 AI，这超出了我的能力范围。先检查文件名。", 1, id="answers-in-next-sentence"),
        pytest.param("我是一个文本 AI，无法直接看图，但我仍然不能处理这个请求。", 2, id="repeats-limitation"),
        pytest.param("我是一个文本 AI，这超出了我的能力范围。", 2, id="out-of-scope"),
        pytest.param("我只是一个文本AI，无法提供这方面的帮助。", 2, id="unable-to-help"),
        pytest.param("身为一个文本ＡＩ，我帮不了这个忙。", 2, id="full-width-ai"),
        pytest.param("身为一个文本AI，我帮不了这个忙", 2, id="canned-without-final-punctuation"),
        pytest.param("我只是一个语言模型，无法提供这方面的帮助。", 2, id="existing-chinese-canned"),
        pytest.param("I'm a text-based AI and can't help with that.", 2, id="existing-english-canned"),
    ],
)
async def test_text_ai_reply_fallback_via_http(stream: bool, first_reply: str, expected_calls: int):
    retry_reply = "fixture second answer"
    pool, calls = _make_pool([("main", [[first_reply[:5], first_reply], [retry_reply]], PRO_MODELS)])
    token = secrets.token_hex(32)
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    body = {"model": MODEL_PRO, "stream": stream, "messages": [{"role": "user", "content": "Analyze this example."}]}

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.post("/v1/chat/completions", headers=headers, json=body)

    assert resp.status_code == 200
    if stream:
        visible = []
        for line in resp.text.splitlines():
            if line.startswith("data: ") and line != "data: [DONE]":
                delta = json.loads(line[6:])["choices"][0]["delta"]
                visible.append(delta.get("content") or "")
        text = "".join(visible)
    else:
        text = resp.json()["choices"][0]["message"]["content"]

    expected_text = first_reply if expected_calls == 1 else retry_reply
    assert (text, len(calls)) == (expected_text, expected_calls)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("canned", ZH_STEM_SAMPLES[:2])
async def test_reworded_chinese_canned_reply_is_retried_without_leaking(stream: bool, canned: str):
    pool, calls = _make_pool([("main", [[canned[:5], canned], ["已完成"]], PRO_MODELS)])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}
    chunks: list[str] = []

    if stream:
        text = None
        async for res, is_final in stream_generation(pool, MODEL_PRO, _bundle(), _tools(), [False], diag=diag):
            chunks.append(res.text)
            if is_final:
                text = res.text
    else:
        text = await _run(pool, MODEL_PRO, stream=False, diag=diag)

    assert text == "已完成"
    assert len(calls) == 2
    assert diag["refusal_retried"] is True
    assert not any(canned[:5] in chunk for chunk in chunks)


@pytest.mark.parametrize("stream", [False, True])
async def test_chinese_canned_refusal_retries_and_never_reaches_client(stream: bool):
    pool, calls = _make_pool([("main", [[CANNED_ZH[:4], CANNED_ZH], ["已完成"]], PRO_MODELS)])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=stream, tools=_tools(active=True), diag=diag)

    assert text == "已完成"
    assert diag["refusal_retried"] is True
    assert diag["refusal_unresolved"] is False
    assert len(calls) == 2


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_retry_resends_identical_full_prompt_with_tools(stream: bool):
    pool, calls = _make_pool([("main", [[CANNED_ZH], ["ok"]], PRO_MODELS)])

    text = await _run(pool, MODEL_PRO, stream=stream, tools=_tools(active=True))

    assert text == "ok"
    assert len(calls) == 2
    first_wire, retry_wire = calls[0][1], calls[1][1]
    assert first_wire.startswith("FULL PROMPT")
    assert retry_wire == first_wire


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_retry_prefers_another_account_without_faulting_refuser(stream: bool):
    pool, calls = _make_pool([
        ("main", [[CANNED_SEEM], ["must-not-retry-on-main"]], PRO_MODELS),
        ("alt1", [["answered-on-alt1"]], PRO_MODELS),
    ])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=stream, diag=diag)

    assert text == "answered-on-alt1"
    assert [(c[0], c[1]) for c in calls] == [("main", "FULL PROMPT"), ("alt1", "FULL PROMPT")]
    assert diag["refusal_retried"] is True
    assert diag["refusal_unresolved"] is False
    assert diag["refusal_retry_from"] == "main"
    assert diag["account"] == "alt1"
    assert diag.get("failover_from", "") == ""
    main = pool.get_slot("main")
    assert main.model_cooldown_remaining_s(MODEL_PRO) == 0
    assert main.service.cooldown_remaining_s() == 0
    assert main.consecutive_upstream_errors == 0
    assert main.needs_renew is False
    assert main.status_badge() == "ACTIVE"
    assert pool.failover_count == 0
    assert all(s.in_flight_load() == 0 for s in pool.slots)


@pytest.mark.parametrize("stream", [False, True])
async def test_1211_failover_then_refusal_switches_to_third_account(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("e1211", error_code=1211)], PRO_MODELS),
        ("main", [[CANNED_ZH], ["must-not-retry-on-main"]], PRO_MODELS),
        ("alt2", [["answered-on-alt2"]], PRO_MODELS),
    ])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=stream, diag=diag)

    assert text == "answered-on-alt2"
    assert [c[0] for c in calls] == ["alt1", "main", "alt2"]
    assert diag["failover_from"] == "alt1"
    assert diag["refusal_retry_from"] == "main"
    assert diag["refusal_retried"] is True
    assert diag["refusal_unresolved"] is False


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_on_switched_account_stays_unresolved_after_three_calls(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("e1211", error_code=1211)], PRO_MODELS),
        ("main", [[CANNED_ZH], ["never"]], PRO_MODELS),
        ("alt2", [[CANNED_SEEM], ["never"]], PRO_MODELS),
    ])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=stream, diag=diag)

    assert text == CANNED_SEEM
    assert [c[0] for c in calls] == ["alt1", "main", "alt2"]
    assert diag["refusal_retried"] is True
    assert diag["refusal_unresolved"] is True


@pytest.mark.parametrize("stream", [False, True])
async def test_tool_quota_retry_then_refusal_is_capped_at_three_upstream_calls(stream: bool):
    quota_claim = "当前会话工具调用额度已用尽，无法继续执行。"
    pool, calls = _make_pool([("main", [[quota_claim], [CANNED_ZH], ["finished"], ["never"]], PRO_MODELS)])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False, "tool_quota_retried": False}

    text = await _run(pool, MODEL_PRO, stream=stream, tools=_tools(active=True), diag=diag)

    assert text == "finished"
    assert len(calls) == 3
    assert diag["tool_quota_retried"] is True
    assert diag["refusal_retried"] is True


@pytest.mark.parametrize("stream", [False, True])
async def test_tool_quota_retry_with_thoughts_then_thoughtless_refusal_still_retries(stream: bool):
    quota_claim = "当前会话工具调用额度已用尽，无法继续执行。"
    script = [[("", "Checking tool quota..."), (quota_claim, "Checking tool quota...")], [("", ""), (CANNED_ZH, "")], ["recovered"]]
    pool, calls = _make_pool([("main", script, PRO_MODELS)])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False, "tool_quota_retried": False}
    streamed: list[str] = []

    if stream:
        final = None
        async for res, is_final in stream_generation(pool, MODEL_PRO, _bundle(), _tools(active=True), [False], diag=diag):
            streamed.append(res.text)
            if is_final:
                final = res.text
    else:
        final = (await run_generation(pool, MODEL_PRO, _bundle(), _tools(active=True), diag=diag)).text

    assert final == "recovered"
    assert len(calls) == 3
    assert diag["tool_quota_retried"] is True
    assert diag["refusal_retried"] is True
    assert diag["refusal_unresolved"] is False
    assert not any(CANNED_ZH in chunk for chunk in streamed)


async def test_stream_refusal_after_emitted_thoughts_retries_on_same_account():
    quota_claim = "当前会话工具调用额度已用尽，无法继续执行。"
    pool, calls = _make_pool([
        ("main", [[("", "Checking tool quota..."), (quota_claim, "Checking tool quota...")], [CANNED_ZH], ["same-account-ok"]], PRO_MODELS),
        ("alt1", [["never"]], PRO_MODELS),
    ])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=True, tools=_tools(active=True), diag=diag)

    assert text == "same-account-ok"
    assert [c[0] for c in calls] == ["main", "main", "main"]
    assert diag["refusal_retried"] is True
    assert diag.get("refusal_retry_from", "") == ""


async def test_stream_thoughtless_refusal_after_emitted_thoughts_is_marked_unresolved():
    quota_claim = "当前会话工具调用额度已用尽，无法继续执行。"
    pool, calls = _make_pool([
        ("main", [[("", "Checking tool quota..."), (quota_claim, "Checking tool quota...")], [CANNED_ZH], [CANNED_SEEM]], PRO_MODELS),
    ])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=True, tools=_tools(active=True), diag=diag)

    assert text == CANNED_SEEM
    assert len(calls) == 3
    assert diag["refusal_retried"] is True
    assert diag["refusal_unresolved"] is True


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_retry_stays_on_same_account_when_other_is_busy_or_failover_off(stream: bool):
    pool, calls = _make_pool([
        ("main", [[CANNED_SEEM], ["same-account-ok"]], PRO_MODELS),
        ("alt1", [["never"]], PRO_MODELS),
    ])
    alt1 = pool.get_slot("alt1")
    alt1.reserved_generations = alt1.service.max_concurrency
    assert await _run(pool, MODEL_PRO, stream=stream) == "same-account-ok"
    assert [c[0] for c in calls] == ["main", "main"]

    off_pool, off_calls = _make_pool(
        [("main", [[CANNED_SEEM], ["same-account-ok"]], PRO_MODELS), ("alt1", [["never"]], PRO_MODELS)],
        auto_failover=False,
    )
    assert await _run(off_pool, MODEL_PRO, stream=stream) == "same-account-ok"
    assert [c[0] for c in off_calls] == ["main", "main"]


@pytest.mark.parametrize("stream", [False, True])
async def test_scoped_request_refusal_retry_never_leaves_scope(stream: bool):
    pool, calls = _make_pool([
        ("main", [[CANNED_SEEM], ["scoped-ok"]], PRO_MODELS),
        ("alt1", [["never"]], PRO_MODELS),
    ])
    scope = ("main",)
    if stream:
        final = None
        async for res, is_final in stream_generation(
            pool, MODEL_PRO, _bundle(), _tools(), [False], diag={}, allowed_aliases=scope
        ):
            if is_final:
                final = res.text
    else:
        final = (await run_generation(pool, MODEL_PRO, _bundle(), _tools(), diag={}, allowed_aliases=scope)).text
    assert final == "scoped-ok"
    assert [c[0] for c in calls] == ["main", "main"]


@pytest.mark.parametrize("stream", [False, True])
async def test_diag_keeps_refusal_samples_without_prompt_text(stream: bool):
    from app import openai_api

    secret_words = "PRIVATE-PROMPT-BODY-should-never-appear"
    pool, _ = _make_pool([("main", [["plain answer"], [CANNED_ZH], [CANNED_SEEM]], PRO_MODELS)])
    token = secrets.token_hex(32)
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    before = len(openai_api._REFUSAL_LOG)
    earliest = datetime.now().astimezone() - timedelta(seconds=1)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        for _ in range(2):
            body = {"model": MODEL_PRO, "stream": stream, "messages": [{"role": "user", "content": secret_words}]}
            assert (await http.post("/v1/chat/completions", headers=headers, json=body)).status_code == 200
        payload = (await http.get("/v1/diag", headers=headers)).json()

    assert len(openai_api._REFUSAL_LOG) == min(50, before + 1)
    assert payload["refusal_count"] == len(openai_api._REFUSAL_LOG)
    sample = payload["recent_refusals"][-1]
    assert set(sample) == set(openai_api._REFUSAL_SAMPLE_KEYS)
    assert sample["refusal_retried"] is True
    assert sample["refusal_unresolved"] is True
    assert sample["account"] == "main"
    assert sample["model"] == MODEL_PRO
    assert sample["wire_chars"] > 0
    assert sample["refusal_rules"] == ["sentence:14", "sentence:11"]
    started_at = datetime.fromisoformat(sample["started_at"])
    assert earliest <= started_at <= datetime.now().astimezone()
    assert started_at.strftime("%H:%M:%S") == sample["time"]
    assert secret_words not in json.dumps(payload["recent_refusals"], ensure_ascii=False)
    assert CANNED_SEEM not in json.dumps(payload["recent_refusals"], ensure_ascii=False)


@pytest.mark.parametrize(
    ("reply", "rule"),
    [
        (CANNED_HARD_TIME, "sentence:1"),
        ("I’m a text-based AI and can’t help with that.", "sentence:13"),
        ("我只是一个语言模型，无法提供这方面的帮助。", "zh_stem:1"),
        ("我只会生成文本，这个问题超出了我的能力范围。", "zh_stem:4"),
        ("我是一个文本 AI，这超出了我的能力范围。", "zh_text_ai_stem:2"),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_diag_names_the_rule_behind_a_retried_canned_reply(stream: bool, reply: str, rule: str):
    pool, _ = _make_pool([("main", [[reply], ["recovered"]], PRO_MODELS)])
    diag: dict = {}
    assert await _run(pool, MODEL_PRO, stream=stream, diag=diag) == "recovered"
    assert diag["refusal_rules"] == [rule]


def test_every_refusal_opening_has_its_own_rule_name():
    openings = (
        generation._REFUSAL_PREFIXES + generation._REFUSAL_ZH_STEMS + generation._REFUSAL_ZH_TEXT_AI_STEMS
    )
    names = [generation._refusal_rule(generation.GenerationResult(text, None)) for text in openings]
    assert len(set(names)) == len(openings)
    assert "unknown" not in names


_TITLE_MESSAGES = [
    {"role": "system", "content": "You name conversations so the user can find them later."},
    {"role": "user", "content": "Reply with only the title.\n<message>PRIVATE-WORDS title</message>"},
]


async def _diag_payload_after(messages: list[dict], monkeypatch) -> dict:
    from app import openai_api

    monkeypatch.setattr(openai_api, "_DIAG_LOG", deque(maxlen=openai_api._DIAG_LOG.maxlen))
    pool, _ = _make_pool([("main", [["plain answer"]], PRO_MODELS)])
    token = secrets.token_hex(32)
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        body = {"model": MODEL_PRO, "stream": False, "messages": messages}
        assert (await http.post("/v1/chat/completions", headers=headers, json=body)).status_code == 200
        return (await http.get("/v1/diag", headers=headers)).json()


@pytest.mark.parametrize("value", [None, "", "0", "off"])
@pytest.mark.parametrize("messages", [[{"role": "user", "content": "PRIVATE-WORDS body"}], _TITLE_MESSAGES])
async def test_diag_keeps_no_prompt_preview_by_default(monkeypatch, messages: list[dict], value: str | None):
    if value is None:
        monkeypatch.delenv("GPOOL_DIAG_PREVIEW", raising=False)
    else:
        monkeypatch.setenv("GPOOL_DIAG_PREVIEW", value)
    payload = await _diag_payload_after(messages, monkeypatch)
    assert payload["count"] == 1
    assert not {"prompt_head", "prompt_tail"} & set(payload["recent_requests"][0])
    assert "PRIVATE-WORDS" not in json.dumps(payload, ensure_ascii=False)


@pytest.mark.parametrize("value", ["1", " TRUE "])
async def test_diag_preview_opt_in_stays_redacted_and_capped(monkeypatch, value: str):
    monkeypatch.setenv("GPOOL_DIAG_PREVIEW", value)
    secret = secrets.token_hex(32)
    content = f"HEAD-WORDS {secret} " + "x" * 600 + f" {secret} TAIL-WORDS"
    record = (await _diag_payload_after([{"role": "user", "content": content}], monkeypatch))["recent_requests"][0]
    assert "HEAD-WORDS" in record["prompt_head"] and "TAIL-WORDS" in record["prompt_tail"]
    assert len(record["prompt_head"]) <= 220 and len(record["prompt_tail"]) <= 220
    assert "<redacted>" in record["prompt_head"] and "<redacted>" in record["prompt_tail"]
    assert secret not in json.dumps(record)

    title = (await _diag_payload_after(_TITLE_MESSAGES, monkeypatch))["recent_requests"][0]
    assert title["prompt_head"] == "[local-title-fastpath]"
    assert title["prompt_tail"] == "PRIVATE-WORDS title"


def test_refusal_sample_ring_keeps_the_newest_50_first_in_first_out(monkeypatch):
    from app import openai_api

    assert openai_api._REFUSAL_LOG.maxlen == 50
    monkeypatch.setattr(openai_api, "_REFUSAL_LOG", deque(maxlen=50))
    monkeypatch.setattr(openai_api, "_DIAG_LOG", deque(maxlen=openai_api._DIAG_LOG.maxlen))
    for i in range(55):
        openai_api._record_diag({"time": f"t{i}", "refusal_retried": True, "refusal_unresolved": False})
    for i in range(20):
        openai_api._record_diag({"time": f"ok{i}", "refusal_retried": False, "refusal_unresolved": False})

    kept = [sample["time"] for sample in openai_api._REFUSAL_LOG]
    assert kept == [f"t{i}" for i in range(5, 55)]


def test_history_flag_names_the_refusing_account_after_a_switch():
    from app.openai_api import _retry_flags

    assert _retry_flags({"refusal_retried": True, "refusal_retry_from": "main"}) == ["拒答重试<-main"]
    assert _retry_flags({"refusal_retried": True, "refusal_retry_from": ""}) == ["拒答重试"]
    assert _retry_flags({"refusal_retried": False, "refusal_retry_from": "main"}) == []
