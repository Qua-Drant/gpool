"""Regression tests for canned refusal detection/anti-poisoning and upstream 1211 two-tier failover."""

from __future__ import annotations

import asyncio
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
from app.translation import PromptBundle, _turn_digest
from app.tui import Palette, UIState, _ANSI_RE, render_frame, vis_width

MODEL_PRO = "gemini-neon"
MODEL_COMMON = "gemini-4-hydrogen"
PRO_MODELS = (MODEL_COMMON, MODEL_PRO, "gemini-carbon")
PLUS_MODELS = (MODEL_COMMON,)
PREFIX_KEY = "refusal-1211-prefix"

CANNED_ENCOUNTERED = "I encountered an error doing what you asked. Could you try again?"
CANNED_SEEM = "I seem to be encountering an error. Can I try something else for you?"
CANNED_HARD_TIME = "I'm having a hard time fulfilling your request. Can I help you with something else instead?"


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _output(text: str, thoughts: str = "") -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts=thoughts, images=[], videos=[], media=[])


class _FakeChat:
    def __init__(self, cid: str, *, with_context: bool = True) -> None:
        self.cid = cid
        self.metadata = [cid] + [None] * 8 + (["ctx-tok"] if with_context else [None])
        self.context_received = with_context
        self.stream_exit = "context" if with_context else "tail_timeout"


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
        self.started = 0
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

    def start_chat(self, *, model):
        self.started += 1
        return _FakeChat(f"{self.alias}-fresh-{self.started}")

    async def close(self) -> None:
        return None

    def _next(self, prompt: str, chat):
        self.calls.append((self.alias, prompt, chat.cid if chat is not None else ""))
        return self.script.pop(0)

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, chat=None, **kwargs):
        step = self._next(prompt, chat)
        if isinstance(step, BaseException):
            raise step
        last = step[-1]
        if isinstance(last, tuple):
            return _output(last[0], last[1])
        return _output(last)

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, chat=None, **kwargs):
        step = self._next(prompt, chat)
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


def _bundle(*, with_delta: bool = False) -> PromptBundle:
    if with_delta:
        return PromptBundle(
            prompt="FULL PROMPT",
            minimal_prompt="MINIMAL PROMPT",
            delta_prompt="DELTA ONLY",
            prefix_key=PREFIX_KEY,
        )
    return PromptBundle(prompt="FULL PROMPT", minimal_prompt="MINIMAL PROMPT")


def _tools(*, active: bool = False) -> ToolContext:
    if not active:
        return ToolContext(specs=[], choice=ToolChoice(), read_target=None)
    specs = [
        ToolSpec(
            name="read",
            description="Read a workspace file.",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        )
    ]
    return ToolContext(specs=specs, choice=ToolChoice("auto"), read_target=None)


async def _run(
    pool: AccountPool,
    model: str,
    *,
    stream: bool,
    bundle: PromptBundle | None = None,
    tools: ToolContext | None = None,
    messages: list[dict] | None = None,
    diag: dict | None = None,
):
    b = bundle or _bundle()
    t = tools or _tools()
    d = {} if diag is None else diag
    if not stream:
        return (await run_generation(pool, model, b, t, messages=messages, diag=d)).text
    final = None
    async for res, is_final in stream_generation(pool, model, b, t, [False], messages=messages, diag=d):
        if is_final:
            final = res.text
    return final


@pytest.fixture(autouse=True)
def _clean_caches():
    generation._CHAT_CACHE.clear()
    generation._TOOL_CATALOG_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()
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


# ---- 2. Minimal-prompt retry, unresolved diag flag, anti-poisoning, streaming zero-loss ----

@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("canned", [CANNED_ENCOUNTERED, CANNED_SEEM])
async def test_new_canned_errors_trigger_minimal_retry_and_recover(stream: bool, canned: str):
    pool, calls = _make_pool([("main", [[canned[:18], canned], ["recovered-ok"]], PRO_MODELS)])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=stream, diag=diag)

    assert text == "recovered-ok"
    assert diag["refusal_retried"] is True
    assert diag["refusal_unresolved"] is False
    assert [c[1] for c in calls] == ["FULL PROMPT", "MINIMAL PROMPT"]


@pytest.mark.parametrize("stream", [False, True])
async def test_unresolved_refusal_after_minimal_retry_sets_diag_and_never_caches(stream: bool):
    cached = _FakeChat("cached-old", with_context=True)
    generation._CHAT_CACHE[("main", MODEL_PRO, PREFIX_KEY)] = cached
    pool, calls = _make_pool([("main", [[CANNED_ENCOUNTERED], [CANNED_SEEM], ["never"]], PRO_MODELS)])
    messages = [{"role": "user", "content": "hello"}]
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=stream, bundle=_bundle(with_delta=True), messages=messages, diag=diag)

    assert text == CANNED_SEEM
    assert diag["refusal_retried"] is True
    assert diag["refusal_unresolved"] is True
    assert len(calls) == 2
    assert ("main", MODEL_PRO, PREFIX_KEY) not in generation._CHAT_CACHE
    poisoned_key = _turn_digest([*messages, {"role": "assistant", "content": CANNED_SEEM}])
    assert ("main", MODEL_PRO, poisoned_key) not in generation._CHAT_CACHE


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


# ---- 3. Upstream 1211 two-tier failover, cooldown, renew hint, anti-amplification ----

@pytest.mark.parametrize("stream", [False, True])
async def test_1211_first_hit_cools_20s_fails_over_without_renew_and_second_hit_marks_renew_120s(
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

    # 1st 1211: 20s short cooldown ("1211退避"), needs_renew=False, immediate single-hop model-aware failover to main.
    diag1: dict = {}
    text1 = await _run(pool, MODEL_PRO, stream=stream, diag=diag1)
    assert text1 == "ok-after-1st-1211"
    assert alt1.consecutive_error_1211 == 1
    assert alt1.consecutive_upstream_errors == 1
    assert alt1.last_error == "upstream_error(1211)"
    assert alt1.service.cooldown_remaining_s() == 20
    assert alt1.service.cooldown_reason == "1211退避"
    assert vis_width(alt1.service.cooldown_reason) == 8
    assert alt1.needs_renew is False
    assert diag1["failover_from"] == "alt1"
    assert diag1["account"] == "main"
    assert [c[0] for c in calls] == ["alt1", "main"]

    # After 20s cooldown thaws, select alt1 again -> 2nd consecutive 1211: 120s cooldown + needs_renew=True + failover.
    now[0] += 25.0
    pool.active_alias = "alt1"
    diag2: dict = {}
    text2 = await _run(pool, MODEL_PRO, stream=stream, diag=diag2)
    assert text2 == "ok-after-2nd-1211"
    assert alt1.consecutive_error_1211 == 2
    assert alt1.service.cooldown_remaining_s() == 120
    assert alt1.service.cooldown_reason == "连续1211·需续期"
    assert alt1.needs_renew is True
    assert alt1.renew_reason == "连续1211报错"
    assert diag2["failover_from"] == "alt1"
    assert diag2["account"] == "main"
    assert [c[0] for c in calls] == ["alt1", "main", "alt1", "main"]
    assert "secret-raw-1211" not in str(pool.snapshot(include_model_fields=False))


@pytest.mark.parametrize("stream", [False, True])
async def test_1211_on_cached_chat_skips_same_account_retry_and_fails_over_once(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("e1211", error_code=1211)], PRO_MODELS),
        ("main", [["ok-main"]], PRO_MODELS),
    ])
    generation._CHAT_CACHE[("alt1", MODEL_PRO, PREFIX_KEY)] = _FakeChat("cached-alt1")

    text = await _run(pool, MODEL_PRO, stream=stream, bundle=_bundle(with_delta=True))
    assert text == "ok-main"
    # Must NOT resend full prompt on alt1; directly fail over once to main.
    assert [c[0] for c in calls] == ["alt1", "main"]
    assert ("alt1", MODEL_PRO, PREFIX_KEY) not in generation._CHAT_CACHE


@pytest.mark.parametrize("stream", [False, True])
async def test_1211_failover_plus_refusal_keeps_single_extra_budget_and_marks_unresolved(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("e1211", error_code=1211)], PRO_MODELS),
        ("main", [[CANNED_HARD_TIME], ["must-not-run-3rd-call"]], PRO_MODELS),
    ])
    diag: dict = {"refusal_retried": False, "refusal_unresolved": False}

    text = await _run(pool, MODEL_PRO, stream=stream, diag=diag)

    assert text == CANNED_HARD_TIME
    assert [c[0] for c in calls] == ["alt1", "main"]
    assert diag["failover_from"] == "alt1"
    assert diag["refusal_retried"] is False
    assert diag["refusal_unresolved"] is True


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
    assert pool.get_slot("alt1").service.cooldown_remaining_s() > 0
    assert pool.get_slot("alt2").service.cooldown_remaining_s() > 0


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
    assert pool.get_slot("alt1").service.cooldown_remaining_s() > 0


def test_1211_never_shrinks_longer_cooldown_and_success_clears_state(monkeypatch):
    now = [2000.0]
    monkeypatch.setattr("app.pool.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: now[0])

    pool = AccountPool(auto_failover=False, port=48963)
    slot = pool.add_slot("alt1", "p1", "t1", {})
    slot.service.state = SessionState.ACTIVE

    # Prime 1155 x2 (120s renew cooldown)
    pool.record_upstream_error("alt1", error_code=1155)
    pool.record_upstream_error("alt1", error_code=1155)
    assert slot.service.cooldown_remaining_s() == 120
    assert slot.service.cooldown_reason == "连续1155·需续期"

    # 5s later, 1st 1211 must NOT shrink 115s remaining or overwrite reason/needs_renew
    now[0] += 5.0
    assert pool.record_upstream_error("alt1", error_code=1211) is True
    assert slot.service.cooldown_remaining_s() == 115
    assert slot.service.cooldown_reason == "连续1155·需续期"
    assert slot.needs_renew is True

    # Genuine success clears 1211 counters, cooldown, needs_renew, and notice
    pool.record_upstream_success("alt1")
    assert slot.consecutive_error_1211 == 0
    assert slot.consecutive_upstream_errors == 0
    assert slot.service.cooldown_remaining_s() == 0
    assert slot.service.cooldown_reason == ""
    assert slot.needs_renew is False
    assert "恢复正常" in pool.last_notice


@pytest.mark.parametrize(("cols", "rows"), [(84, 24), (104, 28), (120, 35), (148, 46)])
@pytest.mark.parametrize("tab", [1, 2, 3, 4])
def test_tui_renders_1211_first_backoff_and_second_renew_without_truncation(cols: int, rows: int, tab: int, monkeypatch):
    fixed_now = 3000.0
    monkeypatch.setattr("app.pool.time.monotonic", lambda: fixed_now)
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: fixed_now)
    pal = Palette(truecolor=True)

    # First 1211: "1211退避", no renew noise
    pool1 = AccountPool(port=48963)
    s1 = pool1.add_slot("main", "p1", "t1", {})
    s2 = pool1.add_slot("alt1", "p2", "t2", {})
    s1.service.state = SessionState.ACTIVE
    s1.service.tier_label = "PRO"
    s2.service.state = SessionState.ACTIVE
    s2.service.tier_label = "PRO"
    pool1.record_upstream_error("alt1", error_code=1211)

    snap1 = pool1.snapshot(include_model_fields=False)
    total1 = (
        snap1["active_accounts"]
        + snap1["cooling_accounts"]
        + snap1["expired_accounts"]
        + snap1["idle_accounts"]
        + snap1["authenticating_accounts"]
        + snap1["closed_accounts"]
    )
    assert total1 == snap1["total_accounts"] == 2
    frame1 = render_frame(snap1, cols, rows, ui=UIState(active_tab=tab, selected_account=1), pal=pal)
    lines1 = frame1.splitlines()
    assert 1 <= len(lines1) <= rows
    for ln in lines1:
        assert vis_width(ln) <= cols
        plain_ln = _strip_ansi(ln).strip()
        if plain_ln.startswith("│"):
            assert plain_ln.endswith("│"), f"broken border: {plain_ln!r}"
    plain1 = _strip_ansi(frame1)
    assert "建议续期" not in plain1
    if tab == 1 and cols >= 104:
        assert "1211退避" in plain1
        assert "1211.." not in plain1

    # Second 1211: 120s + needs_renew
    pool1.record_upstream_error("alt1", error_code=1211)
    snap2 = pool1.snapshot(include_model_fields=False)
    assert snap2["renew_accounts"] == ["alt1"]
    frame2 = render_frame(snap2, cols, rows, ui=UIState(active_tab=tab, selected_account=1), pal=pal)
    lines2 = frame2.splitlines()
    assert 1 <= len(lines2) <= rows
    for ln in lines2:
        assert vis_width(ln) <= cols
    footer2 = _strip_ansi(lines2[-1])
    assert "建议续期" in footer2
    assert "alt1" in footer2
    if tab == 1 and cols >= 104:
        assert "120s续期" in _strip_ansi(frame2)
