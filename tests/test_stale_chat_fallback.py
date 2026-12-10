"""Stale cached chat fallback, exercised through the real GeminiService and AccountPool.

A cached chat that fails before any output is evicted and the full prompt is resent on a fresh chat at most
once per client request. Output-guard failures, account-level failures, and failures after output has started
never trigger that resend.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import httpx
import pytest

from gemini_webapi.exceptions import (
    AuthError,
    ServerVerificationRequired,
    TemporarilyBlockedError,
    TimeoutError as GeminiTimeoutError,
    UsageLimitExceededError,
)

from app import generation
from app.errors import FAILED, UpstreamError, detached, error_type_name
from app.gemini_service import GeminiService, SessionState
from app.generation import ToolContext, run_generation, stream_generation
from app.main import create_app
from app.pool import AccountPool
from app.tools import ToolChoice
from app.translation import PromptBundle

MODEL = "gemini-neon"
PREFIX_KEY = "prefix-digest"
FAKE_TOKEN = "fake-access-token-for-guard-test"
REFUSAL = "I'm sorry, but I can't fulfill this request."


class StaleChatError(RuntimeError):
    pass


class RetryError(ConnectionError):
    pass


def _output(text: str) -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts="", images=[], videos=[], media=[])


class FakeChat:
    def __init__(self, cid: str) -> None:
        self.cid = cid
        self.metadata = [cid]


class FakeClient:
    """Scripted upstream. Each call pops one step: an exception, or a list of chunk texts / exceptions."""

    def __init__(self, script: list, calls: list) -> None:
        self.script = list(script)
        self.calls = calls
        self.started = 0
        self.access_token = FAKE_TOKEN
        self.cookies = httpx.Cookies()

    def resolve_model(self, name: str):
        return SimpleNamespace(model_name=name, is_available=True)

    def list_models(self):
        return []

    def start_chat(self, *, model):
        self.started += 1
        return FakeChat(f"fresh-{self.started}")

    async def close(self) -> None:
        return None

    def _next(self, prompt: str, chat) -> object:
        self.calls.append((prompt, chat.cid if chat is not None else ""))
        return self.script.pop(0)

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, chat=None):
        step = self._next(prompt, chat)
        if isinstance(step, BaseException):
            raise step
        return _output(step[-1])

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, chat=None):
        step = self._next(prompt, chat)
        if isinstance(step, BaseException):
            raise step
        for item in step:
            if isinstance(item, BaseException):
                raise item
            yield _output(item)


def _activate(service: GeminiService, script: list, calls: list) -> FakeClient:
    client = FakeClient(script, calls)
    service.client = client
    service.state = SessionState.ACTIVE
    service.rotate_at = time.monotonic() + 3600
    return client


def _service(script: list) -> tuple[GeminiService, list]:
    calls: list = []
    service = GeminiService(None, alias="main")
    _activate(service, script, calls)
    return service, calls


def _pool(main_script: list, alt_script: list) -> tuple[AccountPool, list]:
    calls: list = []
    pool = AccountPool(fixture_port=None, auto_failover=True, load_balance=False)
    for alias, script in (("main", main_script), ("alt1", alt_script)):
        slot = pool.add_slot(alias, f"psid-{alias}", f"ts-{alias}", {})
        client = _activate(slot.service, script, calls)
        client.alias = alias
    return pool, calls


@pytest.fixture(autouse=True)
def _clean_cache():
    generation._CHAT_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()


def _seed_cached_chat(alias: str = "main") -> FakeChat:
    chat = FakeChat(f"cached-{alias}")
    generation._CHAT_CACHE[(alias, MODEL, PREFIX_KEY)] = chat
    return chat


def _cached(alias: str = "main") -> bool:
    return (alias, MODEL, PREFIX_KEY) in generation._CHAT_CACHE


def _bundle() -> PromptBundle:
    # Production bundles always carry a non-empty minimal prompt, which arms the refusal retry.
    return PromptBundle(
        prompt="FULL PROMPT", minimal_prompt="MINIMAL PROMPT", delta_prompt="DELTA ONLY", prefix_key=PREFIX_KEY
    )


def _tools() -> ToolContext:
    return ToolContext(specs=[], choice=ToolChoice(), read_target=None)


async def _run(service, *, stream: bool, diag: dict | None = None):
    """Run one client request; return the final text, or raise what the generation raised."""
    diag = {} if diag is None else diag
    if not stream:
        return (await run_generation(service, MODEL, _bundle(), _tools(), diag=diag)).text
    final = None
    async for result, is_final in stream_generation(service, MODEL, _bundle(), _tools(), [False], diag=diag):
        if is_final:
            final = result.text
    return final


# ---- generic failure on a cached chat: evict, resend full prompt once ----

@pytest.mark.parametrize("stream", [False, True])
async def test_stale_chat_generic_error_falls_back_to_full_prompt(stream):
    _seed_cached_chat()
    service, calls = _service([StaleChatError("boom"), ["hel", "hello"]])
    diag: dict = {}

    assert await _run(service, stream=stream, diag=diag) == "hello"

    assert calls == [("DELTA ONLY", "cached-main"), ("FULL PROMPT", "fresh-1")]
    assert not _cached()
    assert diag["cache_hit"] is False
    assert diag["wire_chars"] == len("FULL PROMPT")
    assert diag["error_type"] == "StaleChatError"
    assert service.state is SessionState.ACTIVE


async def test_stream_stale_chat_error_mid_iteration_before_output_falls_back():
    _seed_cached_chat()
    service, calls = _service([[StaleChatError("boom")], ["ok"]])

    assert await _run(service, stream=True) == "ok"
    assert calls == [("DELTA ONLY", "cached-main"), ("FULL PROMPT", "fresh-1")]


@pytest.mark.parametrize("stream", [False, True])
async def test_fallback_failure_retries_only_once(stream):
    _seed_cached_chat()
    service, calls = _service([StaleChatError("boom"), RetryError("again"), ["never"]])
    diag: dict = {}

    with pytest.raises(UpstreamError) as info:
        await _run(service, stream=stream, diag=diag)

    assert info.value.code == "upstream_error"
    assert error_type_name(info.value) == "RetryError"
    assert diag["error_type"] == "RetryError"
    assert len(calls) == 2
    assert not _cached()


async def test_stream_failure_after_output_does_not_fall_back_and_drops_cache():
    _seed_cached_chat()
    service, calls = _service([["partial", StaleChatError("boom")], ["never"]])
    seen: list = []

    with pytest.raises(UpstreamError):
        async for item in stream_generation(service, MODEL, _bundle(), _tools(), [False], diag={}):
            seen.append(item)

    assert [(r.text, final) for r, final in seen] == [("partial", False)]
    assert calls == [("DELTA ONLY", "cached-main")]
    # The chat advanced mid-turn upstream; reusing it would send the next delta after a half turn.
    assert not _cached()


@pytest.mark.parametrize("stream", [False, True])
async def test_full_prompt_failure_without_cached_chat_is_not_retried(stream):
    service, calls = _service([StaleChatError("boom"), ["never"]])

    with pytest.raises(UpstreamError):
        await _run(service, stream=stream)

    assert calls == [("FULL PROMPT", "fresh-1")]


# ---- review item 1: output-guard failures reach the session breaker untouched ----

@pytest.mark.parametrize("stream", [False, True])
async def test_leaked_credential_on_cached_chat_trips_session_without_retry(stream):
    _seed_cached_chat()
    service, calls = _service([[f"echo {FAKE_TOKEN}"], ["never"]])

    with pytest.raises(UpstreamError):
        await _run(service, stream=stream)

    assert calls == [("DELTA ONLY", "cached-main")]
    assert service.state is SessionState.TRIPPED


# ---- review item 2: account-level failures are never resent on the same account ----

ACCOUNT_LEVEL_ERRORS = [
    UsageLimitExceededError("x"),
    TemporarilyBlockedError("x"),
    AuthError("x"),
    ServerVerificationRequired("x"),
    GeminiTimeoutError("x"),
]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("error", ACCOUNT_LEVEL_ERRORS, ids=lambda e: type(e).__name__)
async def test_account_level_error_on_cached_chat_is_not_resent_on_same_account(stream, error):
    _seed_cached_chat()
    service, calls = _service([error, ["never"]])

    with pytest.raises(UpstreamError):
        await _run(service, stream=stream)

    assert calls == [("DELTA ONLY", "cached-main")]
    assert not _cached()


@pytest.mark.parametrize("stream", [False, True])
async def test_usage_limit_on_cached_chat_fails_over_with_a_single_full_prompt(stream):
    _seed_cached_chat("main")
    pool, calls = _pool([UsageLimitExceededError("x")], [["from alt"]])

    assert await _run(pool, stream=stream) == "from alt"
    assert calls == [("DELTA ONLY", "cached-main"), ("FULL PROMPT", "fresh-1")]
    assert pool.active_alias == "alt1"


@pytest.mark.parametrize("stream", [False, True])
async def test_rate_limit_on_both_cached_accounts_sends_one_request_per_account(stream):
    _seed_cached_chat("alt1")
    _seed_cached_chat("main")  # most recent entry wins the sticky account choice
    pool, calls = _pool([TemporarilyBlockedError("x")], [TemporarilyBlockedError("x")])

    with pytest.raises(UpstreamError) as info:
        await _run(pool, stream=stream)

    assert info.value.code == "rate_limited"
    assert calls == [("DELTA ONLY", "cached-main"), ("DELTA ONLY", "cached-alt1")]


@pytest.mark.parametrize("stream", [False, True])
async def test_stale_chat_fallback_budget_spans_account_failover(stream):
    _seed_cached_chat("alt1")
    _seed_cached_chat("main")  # most recent entry wins the sticky account choice
    pool, calls = _pool([StaleChatError("boom"), TemporarilyBlockedError("x")], [StaleChatError("boom"), ["never"]])

    with pytest.raises(UpstreamError):
        await _run(pool, stream=stream)

    assert calls == [
        ("DELTA ONLY", "cached-main"),
        ("FULL PROMPT", "fresh-1"),
        ("DELTA ONLY", "cached-alt1"),
    ]


# ---- review item 3: fallback and refusal retry share one extra request, in both paths ----

@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_after_fallback_is_not_retried_again(stream):
    _seed_cached_chat()
    service, calls = _service([StaleChatError("boom"), [REFUSAL], ["never"]])

    assert await _run(service, stream=stream) == REFUSAL
    assert calls == [("DELTA ONLY", "cached-main"), ("FULL PROMPT", "fresh-1")]


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_retry_without_fallback_still_uses_minimal_prompt(stream):
    service, calls = _service([[REFUSAL], ["fine"]])

    assert await _run(service, stream=stream) == "fine"
    assert calls == [("FULL PROMPT", "fresh-1"), ("MINIMAL PROMPT", "fresh-2")]


# ---- review item 4: an empty stream on a cached chat counts as a stale chat ----

async def test_stream_empty_cached_chat_is_evicted_and_falls_back():
    _seed_cached_chat()
    service, calls = _service([[], ["recovered"]])
    diag: dict = {}

    assert await _run(service, stream=True, diag=diag) == "recovered"
    assert calls == [("DELTA ONLY", "cached-main"), ("FULL PROMPT", "fresh-1")]
    assert diag["error_type"] == "ValueError"
    assert not _cached()


# ---- diag error_type ----

def test_error_type_name_reports_class_only():
    try:
        try:
            raise StaleChatError("sensitive detail")
        except Exception:
            raise detached(FAILED) from None
    except UpstreamError as exc:
        name = error_type_name(exc)
    assert name == "StaleChatError"
    assert error_type_name(ValueError("x")) == "ValueError"
    assert error_type_name(detached(FAILED)) == "UpstreamError"


async def test_diag_records_error_type_without_message():
    service, _ = _service([StaleChatError("sensitive detail")])
    token = "t" * 32
    app = create_app(token=token, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL, "stream": False, "messages": [{"role": "user", "content": "hi there"}]},
        )
        assert resp.status_code == 502
        record = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
    assert record["status"] == "upstream_error"
    assert record["error_type"] == "StaleChatError"
    assert "sensitive detail" not in str(record)
