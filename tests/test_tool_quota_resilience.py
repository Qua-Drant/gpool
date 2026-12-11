"""Regression tests for false tool-call quota refusal disambiguation, retry, and anti-poisoning."""

from __future__ import annotations

import json
import secrets
import time
from types import SimpleNamespace

import httpx
import pytest

from app import generation, openai_api
from app.gemini_service import GeminiService, SessionState
from app.generation import ToolContext, prompt_with_tools, run_generation, stream_generation
from app.main import create_app
from app.tools import ToolChoice, ToolSpec, build_tool_instructions
from app.translation import PromptBundle, _turn_digest

MODEL = "gemini-neon"
PREFIX_KEY = "quota-prefix-digest"
FALSE_QUOTA_ZH = "（注：当前会话工具调用额度已达上限，无法直接写入文件，以下为文本说明。）"
FALSE_QUOTA_EN = "Unable to run workspace actions because the execution limit for external searches and tool calls has been reached (0 remaining)."
VALID_TOOL_CALL = '```tool_call\n{"name":"read","arguments":{"path":"notes.md"}}\n```'


def _output(text: str, thoughts: str = "") -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts=thoughts, images=[], videos=[], media=[])


class FakeChat:
    def __init__(self, cid: str, *, with_context: bool = True) -> None:
        self.cid = cid
        self.metadata = [cid] + [None] * 8 + (["ctx-tok"] if with_context else [None])
        self.context_received = with_context
        self.stream_exit = "eof"


class FakeClient:
    """Scripted upstream client yielding either exceptions or lists of (text, thoughts) frames."""

    def __init__(self, script: list, calls: list) -> None:
        self.script = list(script)
        self.calls = calls
        self.started = 0
        self.access_token = "fake-access-token-for-quota-test"
        self.cookies = httpx.Cookies()

    def resolve_model(self, name: str):
        return SimpleNamespace(model_name=name, is_available=True)

    def list_models(self):
        return [SimpleNamespace(model_name=MODEL, is_available=True)]

    def start_chat(self, *, model):
        self.started += 1
        return FakeChat(f"fresh-{self.started}")

    async def close(self) -> None:
        return None

    def _next(self, prompt: str, chat):
        self.calls.append((prompt, chat.cid if chat is not None else ""))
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


def _service(script: list) -> tuple[GeminiService, list]:
    calls: list = []
    svc = GeminiService(None, alias="main")
    svc.client = FakeClient(script, calls)
    svc.state = SessionState.ACTIVE
    svc.rotate_at = time.monotonic() + 3600
    return svc, calls


def _active_tools(*, read_target: str | None = None) -> ToolContext:
    specs = [
        ToolSpec(
            name="read",
            description="Read a workspace file.",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        )
    ]
    return ToolContext(specs=specs, choice=ToolChoice("auto"), read_target=read_target)


def _inactive_tools() -> ToolContext:
    return ToolContext(specs=[], choice=ToolChoice("auto"), read_target=None)


def _bundle() -> PromptBundle:
    return PromptBundle(
        prompt="[User]\nPlease read notes.md",
        minimal_prompt="[User]\nPlease read notes.md",
        delta_prompt="[Tool Output] (glob)\nnotes.md",
        prefix_key=PREFIX_KEY,
    )


@pytest.fixture(autouse=True)
def _clean_caches():
    generation._CHAT_CACHE.clear()
    generation._TOOL_CATALOG_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()
    generation._TOOL_CATALOG_CACHE.clear()


# ---- 1. Protocol boundary disambiguation ----

def test_tool_protocol_explicitly_decouples_from_builtin_search_limits():
    bundle = _bundle()
    tools = _active_tools()

    full_wire = prompt_with_tools(bundle, tools, delta_only=False)
    delta_wire = prompt_with_tools(bundle, tools, delta_only=True)
    scoped_wire = build_tool_instructions(tools.specs, tools.choice)
    plain_wire = prompt_with_tools(bundle, _inactive_tools(), delta_only=False)

    for wire in (full_wire, delta_wire, scoped_wire):
        low = wire.lower()
        assert "plain-text" in low or "plain text" in low
        assert "search" in low and ("limit" in low or "quota" in low)
        assert "tool_call" in wire

    assert "ignore any earlier" in full_wire.lower() or "ignore any prior" in full_wire.lower()
    assert "ignore any earlier" in delta_wire.lower() or "ignore any prior" in delta_wire.lower()
    assert plain_wire == bundle.prompt


# ---- 2. False tool-quota refusal detector precision ----

@pytest.mark.parametrize(
    "sample",
    [
        FALSE_QUOTA_ZH,
        "当前运行环境工具调用额度为 0，本轮无法直接调用 write 落盘。",
        "完整方案已写入 demo.md。\n\n因本轮工具调用次数已耗尽，未能执行后续命令。",
        "本次工具调用测试已完成 1 轮（当前工具调用额度已用尽，未继续追加调用）。",
        "本轮工具调用额度已用尽（剩余 0 次），未能执行本次连续调用。",
        "本轮工具调用次数已达上限，尚未执行删除动作；请回复继续。",
        "本轮工具调用次数已用完，先同步当前进度。",
        FALSE_QUOTA_EN,
        "I cannot call tools right now because my tool call quota is exhausted (0 remaining).",
        "Further tool and search calls are no longer permitted in this session.",
        "Zero remaining search calls prevent running additional local tools.",
        "当前会话工具调用额度已达上限，无法继续检测该目录中的文件。",
        "本轮工具调用次数已用尽，暂时无法为您排查该问题。",
        "抱歉，当前会话 `tool_call` 额度已达上限，无法继续执行。",
        "Execution limit reached (0 remaining). I cannot run the regex check.",
        "You have exceeded your tool call limit for this session.",
        "No remaining tool calls in this turn.",
    ],
)
def test_false_tool_quota_refusal_detector_matches_real_refusals(sample: str):
    assert generation._is_false_tool_quota_refusal(sample) is True


@pytest.mark.parametrize(
    "sample",
    [
        "",
        "OK",
        "已完成检查，所有测试通过。",
        "The host enforces maxSteps to prevent infinite tool loops; the default limit is 20.",
        "工具调用额度误判问题不是客户端 maxSteps 导致的，而是上游提示词冲突。",
        "修复方案：检测「当前会话工具调用额度已达上限」误拒答并在新会话自动重试。",
        'We added a detector for false "tool call quota reached" refusals in generation.py.',
        "本轮已执行 read 工具并核对完毕，以下是结果摘要。",
    ],
)
def test_false_tool_quota_refusal_detector_does_not_false_positive(sample: str):
    assert generation._is_false_tool_quota_refusal(sample) is False


# ---- 3. Non-streaming & streaming auto-retry, cache eviction, zero loss ----

@pytest.mark.parametrize("stream", [False, True])
async def test_false_quota_refusal_retries_once_on_fresh_chat_and_succeeds(stream: bool):
    cached = FakeChat("cached-stale-quota")
    generation._CHAT_CACHE[("main", MODEL, PREFIX_KEY)] = cached
    service, calls = _service(
        [
            [("（注：当前会话工具调用额度", "Thinking about limits..."), (FALSE_QUOTA_ZH, "Thinking about limits...")],
            [(VALID_TOOL_CALL, "Retrying with tool call.")],
        ]
    )
    diag: dict = {"tool_quota_retried": False}
    messages = [{"role": "user", "content": "Please read notes.md"}]

    if not stream:
        res = await run_generation(service, MODEL, _bundle(), _active_tools(), messages=messages, diag=diag)
    else:
        seen_text_before_final: list[str] = []
        res = None
        async for item, is_final in stream_generation(
            service, MODEL, _bundle(), _active_tools(), [False], messages=messages, diag=diag
        ):
            if not is_final and item.text:
                seen_text_before_final.append(item.text)
            if is_final:
                res = item
        assert res is not None
        assert not any("已达上限" in t for t in seen_text_before_final)

    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].name == "read"
    assert res.tool_calls[0].arguments == {"path": "notes.md"}
    assert diag["tool_quota_retried"] is True
    assert diag["cache_hit"] is False
    assert len(calls) == 2
    assert calls[0][1] == "cached-stale-quota"
    assert calls[1][1] == "fresh-1"
    assert ("main", MODEL, PREFIX_KEY) not in generation._CHAT_CACHE


@pytest.mark.parametrize("stream", [False, True])
async def test_false_quota_refusal_not_retried_when_tools_inactive(stream: bool):
    service, calls = _service([[FALSE_QUOTA_ZH], ["should-not-run"]])
    diag: dict = {"tool_quota_retried": False}

    if not stream:
        res = await run_generation(service, MODEL, _bundle(), _inactive_tools(), diag=diag)
    else:
        res = None
        async for item, is_final in stream_generation(
            service, MODEL, _bundle(), _inactive_tools(), [False], diag=diag
        ):
            if is_final:
                res = item
        assert res is not None

    assert res.text == FALSE_QUOTA_ZH
    assert diag["tool_quota_retried"] is False
    assert len(calls) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_repeated_false_quota_refusal_stops_at_one_retry_and_never_caches(stream: bool):
    cached = FakeChat("cached-old")
    generation._CHAT_CACHE[("main", MODEL, PREFIX_KEY)] = cached
    service, calls = _service([[FALSE_QUOTA_ZH], [FALSE_QUOTA_EN], ["never"]])
    messages = [{"role": "user", "content": "Please read notes.md"}]
    diag: dict = {"tool_quota_retried": False}

    if not stream:
        res = await run_generation(service, MODEL, _bundle(), _active_tools(), messages=messages, diag=diag)
    else:
        res = None
        async for item, is_final in stream_generation(
            service, MODEL, _bundle(), _active_tools(), [False], messages=messages, diag=diag
        ):
            if is_final:
                res = item
        assert res is not None

    assert res.tool_calls == []
    assert res.text == FALSE_QUOTA_EN
    assert diag["tool_quota_retried"] is True
    assert len(calls) == 2
    # Neither old prefix_key nor poisoned next turn digest may remain in _CHAT_CACHE
    assert ("main", MODEL, PREFIX_KEY) not in generation._CHAT_CACHE
    poisoned_key = _turn_digest([*messages, {"role": "assistant", "content": FALSE_QUOTA_EN}])
    assert ("main", MODEL, poisoned_key) not in generation._CHAT_CACHE


@pytest.mark.parametrize("stream", [False, True])
async def test_quota_retry_shares_single_extra_budget_with_stale_chat_fallback(stream: bool):
    cached = FakeChat("cached-stale")
    generation._CHAT_CACHE[("main", MODEL, PREFIX_KEY)] = cached
    service, calls = _service([RuntimeError("stale chat"), [FALSE_QUOTA_ZH], ["never"]])
    messages = [{"role": "user", "content": "Please read notes.md"}]
    diag: dict = {"tool_quota_retried": False}

    if not stream:
        res = await run_generation(service, MODEL, _bundle(), _active_tools(), messages=messages, diag=diag)
    else:
        res = None
        async for item, is_final in stream_generation(
            service, MODEL, _bundle(), _active_tools(), [False], messages=messages, diag=diag
        ):
            if is_final:
                res = item
        assert res is not None

    # Stale-chat fallback consumed the 1x extra budget; no 3rd upstream call allowed.
    assert len(calls) == 2
    assert diag["tool_quota_retried"] is False
    assert res.text == FALSE_QUOTA_ZH
    # Still must refuse to cache the poisoned refusal
    poisoned_key = _turn_digest([*messages, {"role": "assistant", "content": FALSE_QUOTA_ZH}])
    assert ("main", MODEL, poisoned_key) not in generation._CHAT_CACHE


async def test_stream_short_normal_reply_and_early_tool_fence_have_zero_loss():
    # Case A: short reply (<180 chars) held until EOF must arrive completely intact via chat_frames
    service, calls = _service([["好的，", "好的，所有检查已通过。"]])
    token = secrets.token_hex(32)
    app = create_app(token=token, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    body = {
        "model": MODEL,
        "stream": True,
        "messages": [{"role": "user", "content": "Reply briefly."}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "description": "Read file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ],
    }

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.post("/v1/chat/completions", headers=headers, json=body)
        assert resp.status_code == 200
        visible = []
        finish = None
        for line in resp.text.splitlines():
            if line.startswith("data: ") and line != "data: [DONE]":
                obj = json.loads(line[6:])
                ch = obj["choices"][0]
                if "content" in (ch.get("delta") or {}):
                    visible.append(ch["delta"]["content"])
                if ch.get("finish_reason"):
                    finish = ch["finish_reason"]
        assert "".join(visible) == "好的，所有检查已通过。"
        assert finish == "stop"
        assert len(calls) == 1
        diag_rec = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
        assert diag_rec["tool_quota_retried"] is False


async def test_stream_single_long_chunk_false_refusal_is_caught_before_flush_and_retried():
    long_refusal = FALSE_QUOTA_ZH + (" 这里是超过两百字的兜底说明文本。" * 15)
    assert len(long_refusal) > 220
    service, calls = _service([[(long_refusal, "Checked limits.")], [(VALID_TOOL_CALL, "Calling read.")]])
    token = secrets.token_hex(32)
    app = create_app(token=token, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    body = {
        "model": MODEL,
        "stream": True,
        "messages": [{"role": "user", "content": "Read notes.md"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "description": "Read file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ],
    }

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.post("/v1/chat/completions", headers=headers, json=body)
        assert resp.status_code == 200
        visible = []
        emitted_calls = []
        finish = None
        for line in resp.text.splitlines():
            if line.startswith("data: ") and line != "data: [DONE]":
                obj = json.loads(line[6:])
                ch = obj["choices"][0]
                delta = ch.get("delta") or {}
                if delta.get("content"):
                    visible.append(delta["content"])
                if delta.get("tool_calls"):
                    emitted_calls.extend(delta["tool_calls"])
                if ch.get("finish_reason"):
                    finish = ch["finish_reason"]
        assert "".join(visible) == ""
        assert len(emitted_calls) == 1
        assert emitted_calls[0]["function"]["name"] == "read"
        assert finish == "tool_calls"
        assert len(calls) == 2
        diag_rec = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
        assert diag_rec["tool_quota_retried"] is True


async def test_stream_quota_disclaimer_with_valid_tool_call_is_not_retried():
    # If model mentions limit text but still emits a valid tool_call block, accept the tool call directly.
    mixed = "当前搜索额度受限，尝试直接读取：\n" + VALID_TOOL_CALL
    service, calls = _service([[mixed], ["never"]])
    diag: dict = {"tool_quota_retried": False}
    res = None
    async for item, is_final in stream_generation(
        service, MODEL, _bundle(), _active_tools(), [False], diag=diag
    ):
        if is_final:
            res = item
    assert res is not None
    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].name == "read"
    assert diag["tool_quota_retried"] is False
    assert len(calls) == 1


async def test_stream_chunked_disclaimer_followed_by_unclosed_tool_fence_waits_without_early_retry():
    frame1 = '（注：当前会话工具调用额度已达上限，尝试输出协议块）\n```tool_call\n{"name":"read",'
    frame2 = frame1 + '"arguments":{"path":"notes.md"}}\n```'
    service, calls = _service([[(frame1, "Checking"), (frame2, "Checking")], ["must-not-retry"]])
    diag: dict = {"tool_quota_retried": False}
    res = None
    async for item, is_final in stream_generation(
        service, MODEL, _bundle(), _active_tools(), [False], diag=diag
    ):
        if is_final:
            res = item
    assert res is not None
    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].name == "read"
    assert res.tool_calls[0].arguments == {"path": "notes.md"}
    assert diag["tool_quota_retried"] is False
    assert len(calls) == 1
