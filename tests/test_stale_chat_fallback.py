"""A cached chat that fails before any output is evicted and the full prompt is resent exactly once."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from app import generation
from app.errors import FAILED, UpstreamError, detached, error_type_name
from app.main import create_app
from app.generation import ToolContext, run_generation, stream_generation
from app.tools import ToolChoice
from app.translation import PromptBundle

MODEL = "gemini-neon"
ALIAS = "main"
PREFIX_KEY = "prefix-digest"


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
    """Scripted upstream: each call pops one behavior (an exception, or a list of chunk texts)."""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls: list[tuple[str, str]] = []
        self.started = 0

    def resolve_model(self, name: str):
        return SimpleNamespace(model_name=name, is_available=True)

    def list_models(self):
        return []

    def start_chat(self, *, model):
        self.started += 1
        return FakeChat(f"fresh-{self.started}")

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


class FakeService:
    """Mirrors GeminiService.operation: raw upstream exceptions surface as detached UpstreamError."""

    alias = ALIAS

    def __init__(self, client: FakeClient) -> None:
        self.client = client

    def check(self) -> None:
        return None

    def guard_output(self, text: str) -> None:
        return None

    @asynccontextmanager
    async def operation(self, *, generate: bool = False, published=None):
        try:
            yield self.client, published or [False]
        except UpstreamError:
            raise
        except Exception:
            raise detached(FAILED) from None


@pytest.fixture(autouse=True)
def _clean_cache():
    generation._CHAT_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()


def _seed_cached_chat() -> FakeChat:
    chat = FakeChat("cached")
    generation._CHAT_CACHE[(ALIAS, MODEL, PREFIX_KEY)] = chat
    return chat


def _bundle() -> PromptBundle:
    return PromptBundle(prompt="FULL PROMPT", delta_prompt="DELTA ONLY", prefix_key=PREFIX_KEY)


def _tools() -> ToolContext:
    return ToolContext(specs=[], choice=ToolChoice(), read_target=None)


async def _drain(gen) -> list:
    return [item async for item in gen]


async def test_nonstream_stale_chat_generic_error_falls_back_to_full_prompt():
    _seed_cached_chat()
    client = FakeClient([StaleChatError("boom"), ["hello"]])
    diag: dict = {}

    res = await run_generation(FakeService(client), MODEL, _bundle(), _tools(), diag=diag)

    assert res.text == "hello"
    assert client.calls == [("DELTA ONLY", "cached"), ("FULL PROMPT", "fresh-1")]
    assert (ALIAS, MODEL, PREFIX_KEY) not in generation._CHAT_CACHE
    assert diag["cache_hit"] is False
    assert diag["wire_chars"] == len("FULL PROMPT")
    assert diag["error_type"] == "StaleChatError"


async def test_stream_stale_chat_generic_error_falls_back_to_full_prompt():
    _seed_cached_chat()
    client = FakeClient([StaleChatError("boom"), ["hel", "hello"]])
    diag: dict = {}

    items = await _drain(stream_generation(FakeService(client), MODEL, _bundle(), _tools(), [False], diag=diag))

    assert [(r.text, final) for r, final in items] == [("hel", False), ("hello", False), ("hello", True)]
    assert client.calls == [("DELTA ONLY", "cached"), ("FULL PROMPT", "fresh-1")]
    assert (ALIAS, MODEL, PREFIX_KEY) not in generation._CHAT_CACHE
    assert diag["cache_hit"] is False
    assert diag["error_type"] == "StaleChatError"


async def test_stream_stale_chat_error_mid_iteration_before_output_falls_back():
    _seed_cached_chat()
    client = FakeClient([[StaleChatError("boom")], ["ok"]])

    items = await _drain(stream_generation(FakeService(client), MODEL, _bundle(), _tools(), [False], diag={}))

    assert items[-1][0].text == "ok" and items[-1][1] is True
    assert client.calls == [("DELTA ONLY", "cached"), ("FULL PROMPT", "fresh-1")]


async def test_nonstream_fallback_failure_retries_only_once():
    _seed_cached_chat()
    client = FakeClient([StaleChatError("boom"), RetryError("again"), ["never"]])
    diag: dict = {}

    with pytest.raises(UpstreamError) as info:
        await run_generation(FakeService(client), MODEL, _bundle(), _tools(), diag=diag)

    assert info.value.code == "upstream_error"
    assert error_type_name(info.value) == "RetryError"
    assert len(client.calls) == 2
    assert (ALIAS, MODEL, PREFIX_KEY) not in generation._CHAT_CACHE


async def test_stream_fallback_failure_retries_only_once():
    _seed_cached_chat()
    client = FakeClient([StaleChatError("boom"), RetryError("again"), ["never"]])

    with pytest.raises(UpstreamError) as info:
        await _drain(stream_generation(FakeService(client), MODEL, _bundle(), _tools(), [False], diag={}))

    assert error_type_name(info.value) == "RetryError"
    assert len(client.calls) == 2
    assert (ALIAS, MODEL, PREFIX_KEY) not in generation._CHAT_CACHE


async def test_stream_failure_after_output_does_not_fall_back():
    cached = _seed_cached_chat()
    client = FakeClient([["partial", StaleChatError("boom")], ["never"]])
    seen: list = []

    with pytest.raises(UpstreamError):
        async for item in stream_generation(FakeService(client), MODEL, _bundle(), _tools(), [False], diag={}):
            seen.append(item)

    assert [(r.text, final) for r, final in seen] == [("partial", False)]
    assert client.calls == [("DELTA ONLY", "cached")]
    assert generation._CHAT_CACHE[(ALIAS, MODEL, PREFIX_KEY)] is cached


async def test_full_prompt_failure_without_cached_chat_is_not_retried():
    client = FakeClient([StaleChatError("boom"), ["never"]])

    with pytest.raises(UpstreamError):
        await run_generation(FakeService(client), MODEL, _bundle(), _tools(), diag={})

    assert client.calls == [("FULL PROMPT", "fresh-1")]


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
    client = FakeClient([StaleChatError("sensitive detail")])
    token = "t" * 32
    app = create_app(token=token, service=FakeService(client))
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
