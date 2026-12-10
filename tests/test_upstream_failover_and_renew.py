"""Regression tests for consecutive upstream_error cooldown/failover and active TUI renew hints."""

from __future__ import annotations

import asyncio
import io
import time
from types import SimpleNamespace

import httpx
import pytest

from gemini_webapi.exceptions import APIError, AuthError, TemporarilyBlockedError

from app import generation
from app.errors import UpstreamError
from app.gemini_service import GeminiService, SessionState
from app.generation import ToolContext, run_generation, stream_generation
from app.main import create_app
from app.pool import AccountPool
from app.tools import ToolChoice
from app.translation import PromptBundle
from app.tui import DashboardTUI, Palette, UIState, _ANSI_RE, render_frame, vis_width
from app.tui.app import VK_DOWN, VK_ESCAPE, VK_F2, VK_F5

MODEL_PRO = "gemini-neon"
MODEL_COMMON = "gemini-4-hydrogen"
PRO_MODELS = (MODEL_COMMON, MODEL_PRO, "gemini-carbon")
PLUS_MODELS = (MODEL_COMMON,)
PREFIX_KEY = "prefix-failover-test"


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _output(text: str, thoughts: str = "") -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts=thoughts, images=[], videos=[], media=[])


class _FakeChat:
    def __init__(self, cid: str) -> None:
        self.cid = cid
        self.metadata = [cid]


class _ScriptedClient:
    """Offline scripted Gemini client with configurable model list and response/error queue."""

    def __init__(self, alias: str, script: list, calls: list, *, models: tuple[str, ...] = PRO_MODELS) -> None:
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

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, chat=None):
        step = self._next(prompt, chat)
        if isinstance(step, tuple) and step[0] == "delay":
            await asyncio.sleep(step[1])
            step = step[2]
        if isinstance(step, BaseException):
            raise step
        return _output(step[-1])

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, chat=None):
        step = self._next(prompt, chat)
        if isinstance(step, tuple) and step[0] == "delay":
            await asyncio.sleep(step[1])
            step = step[2]
        if isinstance(step, BaseException):
            raise step
        for item in step:
            if isinstance(item, BaseException):
                raise item
            yield _output(item)


def _activate(service: GeminiService, client: _ScriptedClient, *, last_used: float = 0.0) -> None:
    service.client = client
    service.state = SessionState.ACTIVE
    service.rotate_at = time.monotonic() + 3600.0
    service.last_used_at = last_used
    service._detect_tier()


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
        _activate(slot.service, client, last_used=now - (len(specs) - idx) * 10.0)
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


def _tools() -> ToolContext:
    return ToolContext(specs=[], choice=ToolChoice(), read_target=None)


async def _run(pool: AccountPool, model: str, *, stream: bool, bundle: PromptBundle | None = None, diag: dict | None = None):
    b = bundle or _bundle()
    d = {} if diag is None else diag
    if not stream:
        return (await run_generation(pool, model, b, _tools(), diag=d)).text
    final = None
    async for res, is_final in stream_generation(pool, model, b, _tools(), [False], diag=d):
        if is_final:
            final = res.text
    return final


@pytest.fixture(autouse=True)
def _clean_chat_cache():
    generation._CHAT_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()


# ---- 1. Consecutive 1155 (2x) -> cooldown + needs_renew + model-aware 1x failover ----

@pytest.mark.parametrize("stream", [False, True])
async def test_consecutive_1155_cools_marks_renew_and_fails_over_model_aware(stream: bool):
    raw_secret = "RAW_UPSTREAM_SENSITIVE_COOKIE_ECHO_XYZ"
    err1 = APIError(raw_secret, status_code=200, error_code=1155)
    err2 = APIError(raw_secret, status_code=200, error_code=1155)
    # alt2 is PLUS (cannot serve gemini-neon) and sits between alt1 and main; failover must skip alt2 -> main.
    pool, calls = _make_pool([
        ("alt1", [err1, err2], PRO_MODELS),
        ("alt2", [["wrong-plan"]], PLUS_MODELS),
        ("main", [["ok-from-main"]], PRO_MODELS),
    ])
    alt1 = pool.get_slot("alt1")
    assert alt1 is not None

    # 1st 1155: record safe summary only, no cooldown, no failover, no needs_renew yet.
    with pytest.raises(UpstreamError) as exc1:
        await _run(pool, MODEL_PRO, stream=stream)
    assert exc1.value.status_code == 502
    assert exc1.value.code == "upstream_error"
    assert alt1.consecutive_upstream_errors == 1
    assert alt1.last_error == "upstream_error(1155)"
    assert alt1.service.cooldown_remaining_s() == 0
    assert alt1.needs_renew is False
    assert pool.failover_count == 0
    assert raw_secret not in alt1.last_error
    assert raw_secret not in pool.last_notice

    # 2nd 1155: triggers cooldown + needs_renew + fails over once to model-supporting main.
    diag: dict = {}
    text = await _run(pool, MODEL_PRO, stream=stream, diag=diag)
    assert text == "ok-from-main"
    assert alt1.consecutive_upstream_errors == 2
    assert alt1.last_error == "upstream_error(1155)"
    assert 85 <= alt1.service.cooldown_remaining_s() <= 120
    assert alt1.service.cooldown_reason
    assert alt1.needs_renew is True
    assert alt1.renew_reason
    assert pool.active_alias == "main"
    assert pool.failover_count == 1
    assert diag["failover_from"] == "alt1"
    assert diag["account"] == "main"
    assert [c[0] for c in calls] == ["alt1", "alt1", "main"]
    assert raw_secret not in str(pool.snapshot())


# ---- 2. Consecutive generic upstream_error (3x) -> cooldown + failover (without false needs_renew) ----

@pytest.mark.parametrize("stream", [False, True])
async def test_consecutive_generic_upstream_error_threshold_3(stream: bool):
    raw_msg = "raw internal upstream payload should never leak"
    pool, calls = _make_pool([
        ("alt1", [RuntimeError(raw_msg), RuntimeError(raw_msg), RuntimeError(raw_msg)], PRO_MODELS),
        ("main", [["recovered-on-main"]], PRO_MODELS),
    ])
    alt1 = pool.get_slot("alt1")
    assert alt1 is not None

    # 1st and 2nd generic errors: no cooldown, no failover.
    for expected_cnt in (1, 2):
        with pytest.raises(UpstreamError) as exc:
            await _run(pool, MODEL_PRO, stream=stream)
        assert exc.value.status_code == 502
        assert alt1.consecutive_upstream_errors == expected_cnt
        assert alt1.last_error == "upstream_error"
        assert alt1.service.cooldown_remaining_s() == 0
        assert alt1.needs_renew is False
        assert raw_msg not in alt1.last_error

    # 3rd generic error: cools down alt1 and fails over once to main (needs_renew remains False).
    diag: dict = {}
    text = await _run(pool, MODEL_PRO, stream=stream, diag=diag)
    assert text == "recovered-on-main"
    assert alt1.consecutive_upstream_errors == 3
    assert 85 <= alt1.service.cooldown_remaining_s() <= 120
    assert alt1.service.cooldown_reason
    assert alt1.needs_renew is False
    assert pool.active_alias == "main"
    assert pool.failover_count == 1
    assert [c[0] for c in calls] == ["alt1", "alt1", "alt1", "main"]
    assert raw_msg not in str(pool.snapshot())


# ---- 3. Occasional 1x error does not trip, and success clears counters / last_error / needs_renew ----

@pytest.mark.parametrize("stream", [False, True])
async def test_occasional_error_does_not_trip_and_success_resets_state(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("x", error_code=1155), ["healthy-ok"], APIError("x", error_code=1155)], PRO_MODELS),
        ("main", [["unused"]], PRO_MODELS),
    ])
    alt1 = pool.get_slot("alt1")
    assert alt1 is not None

    with pytest.raises(UpstreamError):
        await _run(pool, MODEL_PRO, stream=stream)
    assert alt1.consecutive_upstream_errors == 1
    assert alt1.last_error == "upstream_error(1155)"

    # Success clears counters, last_error, and needs_renew.
    alt1.needs_renew = True
    alt1.renew_reason = "test"
    assert await _run(pool, MODEL_PRO, stream=stream) == "healthy-ok"
    assert alt1.consecutive_upstream_errors == 0
    assert alt1.last_error == ""
    assert alt1.last_error_code is None
    assert alt1.needs_renew is False
    assert alt1.renew_reason == ""

    # Next single 1155 starts fresh at 1 and does not cool down or fail over.
    with pytest.raises(UpstreamError):
        await _run(pool, MODEL_PRO, stream=stream)
    assert alt1.consecutive_upstream_errors == 1
    assert alt1.service.cooldown_remaining_s() == 0
    assert alt1.needs_renew is False
    assert pool.failover_count == 0
    assert [c[0] for c in calls] == ["alt1", "alt1", "alt1"]


# ---- 4. Streaming: NEVER retry after any content has been yielded ----

async def test_stream_never_retries_after_output_started_even_when_threshold_hit():
    pool, calls = _make_pool([
        ("alt1", [APIError("e1", error_code=1155), ["partial-chunk", APIError("e2", error_code=1155)]], PRO_MODELS),
        ("main", [["next-req-ok"]], PRO_MODELS),
    ])
    alt1 = pool.get_slot("alt1")
    assert alt1 is not None

    with pytest.raises(UpstreamError):
        await _run(pool, MODEL_PRO, stream=True)
    assert alt1.consecutive_upstream_errors == 1

    seen: list[tuple[str, bool]] = []
    with pytest.raises(UpstreamError) as exc:
        async for res, is_final in stream_generation(pool, MODEL_PRO, _bundle(), _tools(), [False], diag={}):
            seen.append((res.text, is_final))
    assert exc.value.status_code == 502
    assert seen == [("partial-chunk", False)]
    # Must NOT have retried on main during the already-started stream!
    assert [c[0] for c in calls] == ["alt1", "alt1"]
    assert pool.failover_count == 0
    # Yet alt1 WAS cooled down and flagged needs_renew so the next request routes to main.
    assert alt1.service.cooldown_remaining_s() > 0
    assert alt1.needs_renew is True

    assert await _run(pool, MODEL_PRO, stream=True) == "next-req-ok"
    assert [c[0] for c in calls] == ["alt1", "alt1", "main"]


# ---- 5. Never amplify retries: max 1 upstream_error failover, never stacks with stale-chat fallback ----

@pytest.mark.parametrize("stream", [False, True])
async def test_upstream_failover_retries_at_most_once_across_multiple_failing_slots(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("a", error_code=1155)], PRO_MODELS),
        ("alt2", [APIError("b", error_code=1155)], PRO_MODELS),
        ("main", [["should-not-be-called-in-same-req"]], PRO_MODELS),
    ])
    # Prime alt1 and alt2 to 1 prior 1155 each so next failure hits threshold on both.
    pool.record_upstream_error("alt1", error_code=1155)
    pool.record_upstream_error("alt2", error_code=1155)

    with pytest.raises(UpstreamError) as exc:
        await _run(pool, MODEL_PRO, stream=stream)
    assert exc.value.status_code == 502
    # Must attempt alt1 -> failover once to alt2 -> stop (never cascade to main in the same client request).
    assert [c[0] for c in calls] == ["alt1", "alt2"]
    assert pool.get_slot("alt1").service.cooldown_remaining_s() > 0
    assert pool.get_slot("alt2").service.cooldown_remaining_s() > 0


@pytest.mark.parametrize("stream", [False, True])
async def test_stale_chat_fallback_does_not_stack_upstream_failover(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [RuntimeError("delta-fail"), RuntimeError("fresh-fail")], PRO_MODELS),
        ("main", [["must-not-stack"]], PRO_MODELS),
    ])
    # Prime alt1 with 2 generic upstream_errors so the fallback failure hits threshold=3.
    pool.record_upstream_error("alt1")
    pool.record_upstream_error("alt1")
    generation._CHAT_CACHE[("alt1", MODEL_PRO, PREFIX_KEY)] = _FakeChat("cached-alt1")

    with pytest.raises(UpstreamError) as exc:
        await _run(pool, MODEL_PRO, stream=stream, bundle=_bundle(with_delta=True))
    assert exc.value.status_code == 502
    # Strictly 2 upstream calls (delta + fresh full prompt), never a 3rd call via failover!
    assert [c[0] for c in calls] == ["alt1", "alt1"]
    assert pool.get_slot("alt1").service.cooldown_remaining_s() > 0


@pytest.mark.parametrize("stream", [False, True])
async def test_1155_on_cached_chat_does_not_waste_same_account_retry(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("e1", error_code=1155), APIError("e2", error_code=1155)], PRO_MODELS),
        ("main", [["ok-main"]], PRO_MODELS),
    ])
    generation._CHAT_CACHE[("alt1", MODEL_PRO, PREFIX_KEY)] = _FakeChat("cached-alt1")

    with pytest.raises(UpstreamError):
        await _run(pool, MODEL_PRO, stream=stream, bundle=_bundle(with_delta=True))
    # 1155 is account/session-level: must NOT resend full prompt on alt1.
    assert [c[0] for c in calls] == ["alt1"]

    # 2nd 1155 hits threshold and fails over once to main cleanly.
    assert await _run(pool, MODEL_PRO, stream=stream, bundle=_bundle(with_delta=True)) == "ok-main"
    assert [c[0] for c in calls] == ["alt1", "alt1", "main"]


# ---- 6. No available backup or auto_failover=False returns 502 cleanly without looping ----

@pytest.mark.parametrize("stream", [False, True])
async def test_auto_failover_false_cools_but_returns_502_without_switching(stream: bool):
    pool, calls = _make_pool(
        [
            ("alt1", [APIError("e1", error_code=1155), APIError("e2", error_code=1155)], PRO_MODELS),
            ("main", [["must-not-run"]], PRO_MODELS),
        ],
        auto_failover=False,
    )
    for _ in range(2):
        with pytest.raises(UpstreamError) as exc:
            await _run(pool, MODEL_PRO, stream=stream)
        assert exc.value.status_code == 502

    assert [c[0] for c in calls] == ["alt1", "alt1"]
    assert pool.active_alias == "alt1"
    assert pool.failover_count == 0
    assert pool.get_slot("alt1").service.cooldown_remaining_s() > 0
    assert pool.get_slot("alt1").needs_renew is True


@pytest.mark.parametrize("stream", [False, True])
async def test_no_model_compatible_backup_returns_502_without_loop(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("e1", error_code=1155), APIError("e2", error_code=1155)], PRO_MODELS),
        ("alt2", [["wrong-plan"]], PLUS_MODELS),
    ])
    for _ in range(2):
        with pytest.raises(UpstreamError) as exc:
            await _run(pool, MODEL_PRO, stream=stream)
        assert exc.value.status_code == 502

    assert [c[0] for c in calls] == ["alt1", "alt1"]
    assert pool.failover_count == 0
    assert pool.get_slot("alt1").needs_renew is True


# ---- 7. needs_renew lifecycle (EXPIRED / session_expired / auth_error / 1155) + /v1/status invariant ----

async def test_needs_renew_triggers_clears_and_status_endpoint_compat(monkeypatch):
    pool = AccountPool(fixture_port=None, auto_failover=True, load_balance=True, port=48963)
    s_main = pool.add_slot("main", "p1", "t1", {})
    s_cool = pool.add_slot("alt1", "p2", "t2", {})
    s_exp = pool.add_slot("alt2", "p3", "t3", {})
    s_idle = pool.add_slot("alt3", "p4", "t4", {})
    s_auth = pool.add_slot("alt4", "p5", "t5", {})

    s_main.service.state = SessionState.ACTIVE
    s_cool.service.state = SessionState.ACTIVE
    s_exp.service.state = SessionState.TRIPPED
    s_idle.service.state = SessionState.AWAITING_OPERATOR
    s_auth.service.state = SessionState.AUTHENTICATING

    # 2x 1155 triggers cooldown + needs_renew on alt1
    assert pool.record_upstream_error("alt1", error_code=1155) is False
    assert pool.record_upstream_error("alt1", error_code=1155) is True

    # Auth failure on alt3 via ensure_active marks needs_renew
    async def fake_auth_fail(psid, psidts, extra_cookies=None):
        s_idle.service.state = SessionState.TRIPPED
        return "auth_error"

    monkeypatch.setattr(s_idle.service, "authorize", fake_auth_fail)
    assert await pool.ensure_active("alt3", quiet=True) == "auth_error"
    assert s_idle.needs_renew is True

    # Query /v1/status via FastAPI to verify HTTP contract & mutually exclusive sum invariant
    token = "a" * 64
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.get("/v1/status", headers=headers)
        assert resp.status_code == 200
        snap = resp.json()

    total_sum = (
        snap["active_accounts"]
        + snap["cooling_accounts"]
        + snap["expired_accounts"]
        + snap["idle_accounts"]
        + snap["authenticating_accounts"]
        + snap["closed_accounts"]
    )
    assert total_sum == snap["total_accounts"] == 5
    by_alias = {a["alias"]: a for a in snap["accounts"]}
    assert by_alias["main"]["needs_renew"] is False
    assert by_alias["alt1"]["status"] == "COOL"
    assert by_alias["alt1"]["needs_renew"] is True
    assert by_alias["alt1"]["renew_reason"]
    assert by_alias["alt2"]["status"] == "EXPIRED"
    assert by_alias["alt2"]["needs_renew"] is True
    assert by_alias["alt3"]["needs_renew"] is True
    assert set(snap["renew_accounts"]) == {"alt1", "alt2", "alt3"}
    assert snap["renew_needed_count"] == 3

    # Re-authorization clears needs_renew on alt3
    async def fake_auth_ok(psid, psidts, extra_cookies=None):
        s_idle.service.state = SessionState.ACTIVE
        return "active"

    monkeypatch.setattr(s_idle.service, "authorize", fake_auth_ok)
    assert await pool.ensure_active("alt3") == "active"
    assert s_idle.needs_renew is False
    assert s_idle.last_error == ""
    assert s_idle.consecutive_upstream_errors == 0

    # Successful request clears needs_renew on alt1
    pool.record_upstream_success("alt1")
    assert s_cool.needs_renew is False
    assert s_cool.renew_reason == ""
    assert s_cool.last_error == ""
    assert s_cool.consecutive_upstream_errors == 0


async def test_session_expired_during_generation_marks_needs_renew_and_fails_over():
    pool, calls = _make_pool([
        ("alt1", [AuthError("expired")], PRO_MODELS),
        ("main", [["ok-main"]], PRO_MODELS),
    ])
    alt1 = pool.get_slot("alt1")
    assert alt1 is not None

    assert await _run(pool, MODEL_PRO, stream=False) == "ok-main"
    assert alt1.service.state is SessionState.TRIPPED
    assert alt1.needs_renew is True
    assert [c[0] for c in calls] == ["alt1", "main"]


# ---- 8. TUI active renew hints: multi-size x 4 tabs x dual color depth, zero noise when healthy ----

@pytest.mark.parametrize(
    ("cols", "rows"),
    [
        (84, 24),
        (104, 28),
        (120, 35),
        (148, 46),
    ],
)
@pytest.mark.parametrize("tab", [1, 2, 3, 4])
@pytest.mark.parametrize("truecolor", [True, False])
def test_tui_renew_hint_rendering_bounds_and_zero_noise(cols: int, rows: int, tab: int, truecolor: bool):
    pal = Palette(truecolor=truecolor)

    # Part A: Healthy pool -> ZERO renew noise, strict frame bounds
    healthy_pool = AccountPool(port=48963)
    h1 = healthy_pool.add_slot("main", "p1", "t1", {})
    h2 = healthy_pool.add_slot("alt1", "p2", "t2", {})
    h1.service.state = SessionState.ACTIVE
    h1.service.tier_label = "PRO"
    h2.service.state = SessionState.ACTIVE
    h2.service.tier_label = "PRO"

    healthy_snap = healthy_pool.snapshot(include_model_fields=False)
    healthy_frame = render_frame(healthy_snap, cols, rows, ui=UIState(active_tab=tab, selected_account=0), pal=pal)
    h_lines = healthy_frame.splitlines()
    assert 1 <= len(h_lines) <= rows
    for ln in h_lines:
        assert vis_width(ln) <= cols
        plain_ln = _strip_ansi(ln).strip()
        if plain_ln.startswith("│"):
            assert plain_ln.endswith("│"), f"broken box border: {plain_ln!r}"
    h_plain = _strip_ansi(healthy_frame)
    assert "建议续期" not in h_plain
    assert "冷却|需续期" not in h_plain
    assert "! 需续期" not in h_plain

    # Part B: Pool with alt1 cooled due to 2x 1155 -> prominent renew hints on Tab 1, Tab 2, and footer
    warn_pool = AccountPool(port=48963)
    w1 = warn_pool.add_slot("main", "p1", "t1", {})
    w2 = warn_pool.add_slot("alt1", "p2", "t2", {})
    w1.service.state = SessionState.ACTIVE
    w1.service.tier_label = "PRO"
    w2.service.state = SessionState.ACTIVE
    w2.service.tier_label = "PRO"
    warn_pool.record_upstream_error("alt1", error_code=1155)
    warn_pool.record_upstream_error("alt1", error_code=1155)
    # Simulate user switching notice to something generic; footer must still keep renew prompt visible.
    warn_pool.last_notice = "就绪"

    warn_snap = warn_pool.snapshot(include_model_fields=False)
    warn_frame = render_frame(warn_snap, cols, rows, ui=UIState(active_tab=tab, selected_account=1), pal=pal)
    w_lines = warn_frame.splitlines()
    assert 1 <= len(w_lines) <= rows
    for ln in w_lines:
        assert vis_width(ln) <= cols
        plain_ln = _strip_ansi(ln).strip()
        if plain_ln.startswith("│"):
            assert plain_ln.endswith("│"), f"broken box border: {plain_ln!r}"

    w_plain = _strip_ansi(warn_frame)
    # Footer across all 4 tabs must highlight the renew hint with alias & F2
    footer_plain = _strip_ansi(w_lines[-1])
    assert "建议续期" in footer_plain
    assert "alt1" in footer_plain
    assert "F2" in footer_plain

    if tab in (1, 2):
        assert "需续期" in w_plain
        assert "冷却" in w_plain


def test_tui_renew_hint_preserves_idle_dedup_dec2026_and_f2_target(monkeypatch):
    pool = AccountPool(port=48963)
    s1 = pool.add_slot("main", "p1", "t1", {})
    s2 = pool.add_slot("alt1", "p2", "t2", {})
    s1.service.state = SessionState.ACTIVE
    s2.service.state = SessionState.TRIPPED  # EXPIRED -> needs_renew, NOT animated

    fixed_now = pool.started_at + 10.0
    monkeypatch.setattr("app.pool.time.monotonic", lambda: fixed_now)

    server = SimpleNamespace(should_exit=False)
    tui = DashboardTUI(pool, server)
    buf = io.StringIO()

    assert DashboardTUI._has_active_animation(pool.snapshot(include_model_fields=False)) is False
    assert tui.render_step(120, 35, stream=buf) is True
    out1 = buf.getvalue()
    assert "\x1b[?2026h" in out1 and "\x1b[?2026l" in out1
    assert "建议续期" in _strip_ansi(out1)
    assert "alt1" in _strip_ansi(out1)
    # Second identical idle frame must still be skipped (0 extra bytes)
    assert tui.render_step(120, 35, stream=buf) is False
    assert buf.getvalue() == out1

    # Arrow down selects alt1 and F2 records alt1 as renew target
    tui.handle_vk(VK_DOWN)
    assert tui.ui.selected_account == 1
    tui.handle_vk(VK_F2)
    assert tui.exit_action == "add_refresh"
    assert tui.exit_target_alias == "alt1"
    assert server.should_exit is True


# ---- 9. G1: No bidirectional 429 <-> upstream_error stacking & clean loop exhaustion ----

@pytest.mark.parametrize("stream", [False, True])
async def test_g1_no_bidirectional_429_and_upstream_error_stacking(stream: bool):
    # Direction A: 429 -> alt2 (2nd 1155) must NOT stack a 3rd call to main
    pool_a, calls_a = _make_pool([
        ("alt1", [TemporarilyBlockedError("429")], PRO_MODELS),
        ("alt2", [APIError("e1155", error_code=1155)], PRO_MODELS),
        ("main", [["must-not-stack"]], PRO_MODELS),
    ])
    pool_a.record_upstream_error("alt2", error_code=1155)
    with pytest.raises(UpstreamError) as exc_a:
        await _run(pool_a, MODEL_PRO, stream=stream)
    assert exc_a.value.status_code == 502
    assert [c[0] for c in calls_a] == ["alt1", "alt2"]
    assert pool_a.get_slot("alt2").needs_renew is True
    assert pool_a.get_slot("alt2").service.cooldown_remaining_s() > 0

    # Direction B: 1155 -> alt2 (429) must NOT stack a 3rd call to main
    pool_b, calls_b = _make_pool([
        ("alt1", [APIError("e1155", error_code=1155)], PRO_MODELS),
        ("alt2", [TemporarilyBlockedError("429")], PRO_MODELS),
        ("main", [["must-not-stack"]], PRO_MODELS),
    ])
    pool_b.record_upstream_error("alt1", error_code=1155)
    with pytest.raises(UpstreamError) as exc_b:
        await _run(pool_b, MODEL_PRO, stream=stream)
    assert exc_b.value.status_code == 429
    assert [c[0] for c in calls_b] == ["alt1", "alt2"]
    assert pool_b.get_slot("alt2").service.cooldown_remaining_s() > 0


@pytest.mark.parametrize("stream", [False, True])
async def test_g1_two_slot_loop_exhaustion_returns_429_and_preserves_needs_renew(stream: bool):
    pool, calls = _make_pool([
        ("alt1", [APIError("e1155", error_code=1155), ["never"]], PRO_MODELS),
        ("alt2", [TemporarilyBlockedError("429")], PRO_MODELS),
    ])
    pool.record_upstream_error("alt1", error_code=1155)
    orig_gen = pool.get_slot("alt2").service.client.generate_content
    orig_stream = pool.get_slot("alt2").service.client.generate_content_stream

    async def hook_gen(prompt, *, model, temporary, extended_thinking, chat=None):
        pool.get_slot("alt1").service.cooldown_until = 0.0
        return await orig_gen(prompt, model=model, temporary=temporary, extended_thinking=extended_thinking, chat=chat)

    async def hook_stream(prompt, *, model, temporary, extended_thinking, chat=None):
        pool.get_slot("alt1").service.cooldown_until = 0.0
        async for item in orig_stream(
            prompt, model=model, temporary=temporary, extended_thinking=extended_thinking, chat=chat
        ):
            yield item

    pool.get_slot("alt2").service.client.generate_content = hook_gen
    pool.get_slot("alt2").service.client.generate_content_stream = hook_stream

    token = "d" * 64
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": MODEL_PRO,
                "stream": stream,
                "messages": [{"role": "user", "content": "hello world test"}],
            },
        )
    assert [c[0] for c in calls] == ["alt1", "alt2"]
    assert pool.get_slot("alt1").needs_renew is True
    assert pool.get_slot("alt1").consecutive_upstream_errors == 2
    if not stream:
        assert resp.status_code == 429
        assert resp.headers.get("x-should-retry") == "false"
    else:
        assert resp.status_code == 200
        assert '"rate_limited"' in resp.text
        assert '"status":429' in resp.text


# ---- 10. G2: Tab 1 120x35 route column must never truncate across 84..148 ----

def test_g2_tab1_120x35_no_route_truncation_and_full_width_sweep(monkeypatch):
    pool = AccountPool(port=48963)
    s1 = pool.add_slot("main", "p1", "t1", {})
    s2 = pool.add_slot("alt1", "p2", "t2", {})
    s1.service.state = SessionState.ACTIVE
    s1.service.tier_label = "PRO"
    s2.service.state = SessionState.ACTIVE
    s2.service.tier_label = "PRO"
    fixed_now = 1000.0
    monkeypatch.setattr("app.pool.time.monotonic", lambda: fixed_now)
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: fixed_now)
    pool.record_upstream_error("alt1", error_code=1155)
    pool.record_upstream_error("alt1", error_code=1155)
    snap = pool.snapshot(include_model_fields=False)

    pal = Palette(truecolor=True)
    frame_120 = render_frame(snap, 120, 35, ui=UIState(active_tab=1, selected_account=1), pal=pal)
    plain_120 = _strip_ansi(frame_120)
    assert "路由 .." not in plain_120
    assert "120s..." not in plain_120
    assert "• 100.." not in plain_120
    assert "120s续期" in plain_120
    assert "• 100%" in plain_120

    # Sweep all terminal widths 84..148 on Tab 1 and verify route column never gets truncated
    for cols in range(84, 149):
        fr = render_frame(snap, cols, 35, ui=UIState(active_tab=1, selected_account=1), pal=pal)
        pl = _strip_ansi(fr)
        assert "路由 .." not in pl, f"route header truncated at cols={cols}"
        assert "120s..." not in pl, f"120s续期 truncated at cols={cols}"
        assert "• 100.." not in pl, f"route share truncated at cols={cols}"


# ---- 11. G3 & S2: Recovery clears upstream cooldown/notice, epoch blocks stale slow-ok, generic error keeps 120s ----

async def test_g3_genuine_recovery_clears_upstream_cooldown_and_stale_notice():
    pool, _ = _make_pool([
        ("alt1", [APIError("e1", error_code=1155), APIError("e2", error_code=1155), ["recovered"]], PRO_MODELS),
    ], auto_failover=False)
    for _ in range(2):
        with pytest.raises(UpstreamError):
            await _run(pool, MODEL_PRO, stream=False)

    alt1 = pool.get_slot("alt1")
    assert alt1.needs_renew is True
    assert alt1.service.cooldown_remaining_s() > 0
    assert "建议续期" in pool.last_notice

    # Genuine later request succeeds -> clears needs_renew, upstream cooldown, and stale renew notice
    assert await _run(pool, MODEL_PRO, stream=False) == "recovered"
    snap = pool.snapshot(include_model_fields=False)
    a1 = snap["accounts"][0]
    assert a1["status"] == "ACTIVE"
    assert a1["cooldown_s"] == 0
    assert a1["cooldown_reason"] == ""
    assert a1["needs_renew"] is False
    assert a1["consecutive_upstream_errors"] == 0
    assert "建议续期" not in snap["notice"]


async def test_g3_concurrent_slow_success_cannot_overwrite_newer_1155_fault():
    pool, _ = _make_pool([
        ("alt1", [("delay", 0.08, ["slow-ok"]), APIError("e1", error_code=1155), APIError("e2", error_code=1155)], PRO_MODELS),
        ("main", [["failover-ok"]], PRO_MODELS),
    ])
    token = "e" * 64
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        req_a = asyncio.create_task(
            http.post(
                "/v1/chat/completions",
                headers=headers,
                json={"model": MODEL_PRO, "stream": False, "messages": [{"role": "user", "content": "slow req A"}]},
            )
        )
        await asyncio.sleep(0.015)
        r_b = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_PRO, "stream": False, "messages": [{"role": "user", "content": "req B"}]},
        )
        assert r_b.status_code == 502
        r_c = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_PRO, "stream": False, "messages": [{"role": "user", "content": "req C"}]},
        )
        assert r_c.status_code == 200
        assert r_c.json()["choices"][0]["message"]["content"] == "failover-ok"

        r_a = await req_a
        assert r_a.status_code == 200
        assert r_a.json()["choices"][0]["message"]["content"] == "slow-ok"

    alt1 = pool.get_slot("alt1")
    assert alt1.needs_renew is True
    assert alt1.service.cooldown_remaining_s() > 0
    assert alt1.service.cooldown_reason == "连续1155·需续期"
    assert alt1.status_badge() == "COOL"


def test_s2_generic_error_during_1155_cooldown_never_shrinks_duration_or_overwrites_reason(monkeypatch):
    pool = AccountPool(auto_failover=False, port=48963)
    s1 = pool.add_slot("alt1", "p1", "t1", {})
    s1.service.state = SessionState.ACTIVE
    now = [2000.0]
    monkeypatch.setattr("app.pool.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.gemini_service.time.monotonic", lambda: now[0])

    pool.record_upstream_error("alt1", error_code=1155)
    pool.record_upstream_error("alt1", error_code=1155)
    assert s1.service.cooldown_remaining_s() == 120
    assert s1.service.cooldown_reason == "连续1155·需续期"
    assert s1.needs_renew is True

    now[0] = 2005.0
    pool.record_upstream_error("alt1", error_code=None)
    assert s1.service.cooldown_remaining_s() == 115
    assert s1.service.cooldown_reason == "连续1155·需续期"
    assert s1.needs_renew is True


# ---- 12. S1: Explicit exit confirm priority under concurrent 1155 & narrow interactive feedback ----

def test_s1_explicit_exit_confirm_survives_concurrent_1155_and_narrow_feedback(monkeypatch):
    pool = AccountPool(port=48963)
    s1 = pool.add_slot("main", "p1", "t1", {})
    s2 = pool.add_slot("alt1", "p2", "t2", {})
    s1.service.state = SessionState.ACTIVE
    s2.service.state = SessionState.TRIPPED
    pool.begin_request("r1", MODEL_PRO, "main")

    now = [500.0]
    monkeypatch.setattr("app.tui.app.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.tui.views.time.monotonic", lambda: now[0])
    monkeypatch.setattr("app.pool.time.monotonic", lambda: now[0])

    server = SimpleNamespace(should_exit=False)
    tui = DashboardTUI(pool, server)
    pal = Palette(truecolor=True)

    # Start 3s F2 confirmation while in-flight
    tui.handle_vk(VK_F2)
    assert tui.ui.pending_exit_action == "add_refresh"

    # Concurrent 1155 overwrites pool.last_notice during the 3s confirm window
    pool.record_upstream_error("main", error_code=1155)
    pool.record_upstream_error("main", error_code=1155)
    fr_confirm = render_frame(pool.snapshot(include_model_fields=False), 120, 35, ui=tui.ui, pal=pal)
    footer_confirm = _strip_ansi(fr_confirm.splitlines()[-1])
    assert "确认中断" in footer_confirm
    assert "建议续期" not in footer_confirm

    # ESC cancels confirm -> interactive feedback shown briefly on narrow (84x24 & 104x28)
    tui.handle_vk(VK_ESCAPE)
    assert tui.ui.pending_exit_action is None
    tui.handle_vk(VK_F5)
    fr_narrow = render_frame(pool.snapshot(include_model_fields=False), 104, 28, ui=tui.ui, pal=pal)
    footer_narrow = _strip_ansi(fr_narrow.splitlines()[-1])
    assert "单号固定" in footer_narrow

    # After interactive feedback TTL expires, full renew hint returns
    now[0] = 504.0
    fr_after = render_frame(pool.snapshot(include_model_fields=False), 104, 28, ui=tui.ui, pal=pal)
    footer_after = _strip_ansi(fr_after.splitlines()[-1])
    assert "建议续期" in footer_after
    assert "F2" in footer_after

