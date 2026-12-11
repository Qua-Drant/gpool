"""Regression tests for long-run tool task efficiency (#6 tool output truncation, #7 usage, #8 read-only batching)."""

from __future__ import annotations

import copy
import json
import re
import secrets
import time
from types import SimpleNamespace

import httpx
import pytest

from app import generation, openai_api, translation
from app.gemini_service import GeminiService, SessionState
from app.generation import ToolContext, _build_neutral_tool_catalog_impl, prompt_with_tools
from app.main import create_app
from app.tools import ToolChoice, ToolSpec, parse_tool_calls

MODEL = "gemini-neon"
TEST_HOST = "127.0.0.1:18080"
TEST_BASE_URL = f"http://{TEST_HOST}"


def _output(text: str, thoughts: str = "") -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts=thoughts, images=[], videos=[], media=[])


class _FakeClient:
    """Offline fake upstream client yielding scripted text/thoughts responses."""

    def __init__(self, script: list, calls: list) -> None:
        self.script = list(script)
        self.calls = calls
        self.access_token = "fake-access-token-longrun-test"
        self.cookies = httpx.Cookies()

    def resolve_model(self, name: str):
        return SimpleNamespace(model_name=name, is_available=True)

    def list_models(self):
        return [SimpleNamespace(model_name=MODEL, is_available=True)]

    def start_chat(self, *, model):
        return SimpleNamespace(cid="fake-cid", metadata=[], context_received=False, stream_exit="eof")

    async def close(self) -> None:
        return None

    def _next(self, prompt: str):
        self.calls.append(prompt)
        return self.script.pop(0)

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, chat=None, **kwargs):
        step = self._next(prompt)
        last = step[-1]
        if isinstance(last, tuple):
            return _output(last[0], last[1])
        return _output(last)

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, chat=None, **kwargs):
        step = self._next(prompt)
        for item in step:
            if isinstance(item, tuple):
                yield _output(item[0], item[1])
            else:
                yield _output(item)


def _make_service(script: list) -> tuple[GeminiService, list]:
    calls: list = []
    svc = GeminiService(None, alias="main")
    svc.client = _FakeClient(script, calls)
    svc.state = SessionState.ACTIVE
    svc.rotate_at = time.monotonic() + 3600
    return svc, calls


def _make_marked_blob(tag: str, total_len: int) -> str:
    """Create a deterministic text of exact length `total_len` with recognizable head, middle, and tail."""
    head_tag = f"HEAD<{tag}>:"
    mid_tag = f":MID<{tag}>:"
    tail_tag = f":TAIL<{tag}>"
    assert total_len >= len(head_tag) + len(mid_tag) + len(tail_tag) + 2
    rem = total_len - len(head_tag) - len(mid_tag) - len(tail_tag)
    left = rem // 2
    right = rem - left
    blob = f"{head_tag}{'a' * left}{mid_tag}{'z' * right}{tail_tag}"
    assert len(blob) == total_len
    return blob


def _build_multi_tool_messages(lengths: list[int]) -> list[dict]:
    msgs: list[dict] = [
        {"role": "system", "content": "Workspace assistant."},
        {"role": "user", "content": "Inspect all files and summarize."},
    ]
    for idx, length in enumerate(lengths):
        call_id = f"call_{idx}"
        msgs.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": f"read_{idx}", "arguments": json.dumps({"path": f"f{idx}.py"})},
                    }
                ],
            }
        )
        msgs.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "name": f"read_{idx}",
                "content": _make_marked_blob(f"T{idx}", length),
            }
        )
    msgs.append({"role": "user", "content": "Continue analysis."})
    return msgs


def _parse_sse(body_text: str) -> tuple[list[dict], bool]:
    chunks: list[dict] = []
    saw_done = False
    for line in body_text.splitlines():
        if line == "data: [DONE]":
            saw_done = True
        elif line.startswith("data: "):
            chunks.append(json.loads(line[6:]))
    return chunks, saw_done


@pytest.fixture(autouse=True)
def _reset_caches():
    generation._CHAT_CACHE.clear()
    generation._TOOL_CATALOG_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()
    generation._TOOL_CATALOG_CACHE.clear()


# ---- #6: Older tool output truncation ----


def test_older_tool_outputs_truncated_head_tail_while_last_3_kept_intact(monkeypatch):
    monkeypatch.delenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", raising=False)
    monkeypatch.delenv("GPOOL_TOOL_OUTPUT_MAX_CHARS", raising=False)

    lengths = [4000, 5000, 4200, 4500, 4800]
    msgs = _build_multi_tool_messages(lengths)
    blobs = [m["content"] for m in msgs if m["role"] == "tool"]

    bundle = translation.messages_to_prompt(msgs)

    # First two (older than last 3) exceed 3600 -> truncated to head 1500 + marker + tail 1500
    for idx, omitted in ((0, 1000), (1, 2000)):
        marker = f"[earlier tool output truncated: {omitted} chars omitted]"
        assert f"(read_{idx})\n{blobs[idx][:1500]}" in bundle.prompt
        assert marker in bundle.prompt
        assert blobs[idx][-1500:] in bundle.prompt
        assert f":MID<T{idx}>:" not in bundle.prompt
        assert marker in bundle.minimal_prompt
        assert f":MID<T{idx}>:" not in bundle.minimal_prompt

    # Most recent 3 tool outputs remain completely intact
    for idx in (2, 3, 4):
        assert blobs[idx] in bundle.prompt
        assert f":MID<T{idx}>:" in bundle.prompt
        assert blobs[idx] in bundle.minimal_prompt


def test_tool_output_threshold_boundary_3600_vs_3601(monkeypatch):
    monkeypatch.delenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", raising=False)
    monkeypatch.delenv("GPOOL_TOOL_OUTPUT_MAX_CHARS", raising=False)

    # 5 tool outputs: index 0 == 3600 (not truncated), index 1 == 3601 (truncated by 601), indices 2..4 kept
    msgs = _build_multi_tool_messages([3600, 3601, 200, 200, 200])
    blobs = [m["content"] for m in msgs if m["role"] == "tool"]

    bundle = translation.messages_to_prompt(msgs)

    assert blobs[0] in bundle.prompt
    assert ":MID<T0>:" in bundle.prompt

    assert blobs[1][:1500] in bundle.prompt
    assert "[earlier tool output truncated: 601 chars omitted]" in bundle.prompt
    assert blobs[1][-1500:] in bundle.prompt
    assert ":MID<T1>:" not in bundle.prompt


def test_tool_output_truncation_never_truncates_user_or_assistant_messages(monkeypatch):
    monkeypatch.delenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", raising=False)
    long_user = _make_marked_blob("USER0", 5000)
    long_asst = _make_marked_blob("ASST0", 5000)
    msgs = [
        {"role": "user", "content": long_user},
        {"role": "assistant", "content": long_asst},
        {"role": "tool", "tool_call_id": "c0", "name": "read", "content": _make_marked_blob("T0", 4200)},
        {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "ok1"},
        {"role": "tool", "tool_call_id": "c2", "name": "read", "content": "ok2"},
        {"role": "tool", "tool_call_id": "c3", "name": "read", "content": "ok3"},
    ]

    bundle = translation.messages_to_prompt(msgs)

    assert long_user in bundle.prompt
    assert long_asst in bundle.prompt
    assert "[earlier tool output truncated: 1200 chars omitted]" in bundle.prompt


def test_tool_output_truncation_env_config_and_disable_switch(monkeypatch):
    msgs = _build_multi_tool_messages([4000, 4100, 4200, 4300])
    blobs = [m["content"] for m in msgs if m["role"] == "tool"]

    # Keep only the latest 1 tool output -> first 3 are truncated
    monkeypatch.setenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", "1")
    monkeypatch.delenv("GPOOL_TOOL_OUTPUT_MAX_CHARS", raising=False)
    b_keep1 = translation.messages_to_prompt(msgs)
    for idx in (0, 1, 2):
        assert f":MID<T{idx}>:" not in b_keep1.prompt
    assert blobs[3] in b_keep1.prompt

    # Set to 0 -> disables truncation completely
    monkeypatch.setenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", "0")
    b_off = translation.messages_to_prompt(msgs)
    assert "[earlier tool output truncated:" not in b_off.prompt
    for blob in blobs:
        assert blob in b_off.prompt

    # Max chars = 0 -> also disables truncation
    monkeypatch.setenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", "1")
    monkeypatch.setenv("GPOOL_TOOL_OUTPUT_MAX_CHARS", "0")
    b_max0 = translation.messages_to_prompt(msgs)
    assert "[earlier tool output truncated:" not in b_max0.prompt

    # Small custom max_chars (< 3000) reserves space for marker + newlines and stays strictly <= max_chars
    monkeypatch.setenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", "1")
    monkeypatch.setenv("GPOOL_TOOL_OUTPUT_MAX_CHARS", "1000")
    small_msgs = _build_multi_tool_messages([1400, 1400])
    small_blobs = [m["content"] for m in small_msgs if m["role"] == "tool"]
    b_small = translation.messages_to_prompt(small_msgs)
    expected_small = translation._truncate_earlier_tool_output(small_blobs[0], 1000)
    assert len(expected_small) <= 1000
    assert len(expected_small) < len(small_blobs[0])
    assert expected_small in b_small.prompt
    assert "[earlier tool output truncated: 453 chars omitted]" in expected_small
    assert small_blobs[0][:473] in expected_small
    assert small_blobs[0][-474:] in expected_small
    assert small_blobs[1] in b_small.prompt

    # Invalid env values safely fall back to defaults (keep 3, threshold 3600)
    monkeypatch.setenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", "invalid")
    monkeypatch.setenv("GPOOL_TOOL_OUTPUT_MAX_CHARS", "bad")
    b_fallback = translation.messages_to_prompt(msgs)
    assert ":MID<T0>:" not in b_fallback.prompt
    for idx in (1, 2, 3):
        assert blobs[idx] in b_fallback.prompt


def test_truncate_earlier_tool_output_never_expands_or_exceeds_max_chars():
    marker_re = re.compile(r"\n\[earlier tool output truncated: (\d+) chars omitted\]\n")

    for max_chars in (1, 100, 1000, 3000):
        lengths = list(range(max_chars + 1, max_chars + 61)) + [max_chars + 400]
        for orig_len in lengths:
            text = ("H" if orig_len > 1 else "") + ("x" * max(0, orig_len - 2)) + ("T" if orig_len >= 2 else "H")
            assert len(text) == orig_len
            out = translation._truncate_earlier_tool_output(text, max_chars)

            # Never expand beyond the original text under any max_chars
            assert len(out) <= orig_len, f"expanded at max_chars={max_chars}, orig_len={orig_len}: {len(out)}"
            if max_chars == 1:
                assert out == text
                continue

            # For max_chars >= 100, truncation fits marker + head/tail within max_chars and shrinks text
            assert len(out) <= max_chars, f"exceeded max_chars={max_chars} at orig_len={orig_len}: {len(out)}"
            assert len(out) < orig_len, f"did not shrink at max_chars={max_chars}, orig_len={orig_len}: {len(out)}"
            m = marker_re.search(out)
            assert m is not None
            head = out[: m.start()]
            tail = out[m.end() :]
            omitted = int(m.group(1))
            assert head == text[: len(head)]
            assert tail == text[-len(tail) :]
            assert len(head) >= 1 and len(tail) >= 1
            assert len(head) + len(tail) + omitted == orig_len

    # Tightest budget boundary: 53 fits 1 head + "\n" + 49-char marker + "\n" + 1 tail; 52 returns original
    t54 = "A" + ("m" * 52) + "Z"
    out53 = translation._truncate_earlier_tool_output(t54, 53)
    assert len(out53) <= 53 and len(out53) < len(t54)
    assert out53 == "A\n[earlier tool output truncated: 52 chars omitted]\nZ"

    t53 = "A" + ("m" * 51) + "Z"
    assert translation._truncate_earlier_tool_output(t53, 52) == t53


def test_turn_digest_and_prefix_key_invariant_under_tool_truncation(monkeypatch):
    msgs = _build_multi_tool_messages([4600, 4800, 4000, 4000, 4000])
    snapshot_before = copy.deepcopy(msgs)

    monkeypatch.delenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", raising=False)
    b_on = translation.messages_to_prompt(msgs)

    monkeypatch.setenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", "0")
    b_off = translation.messages_to_prompt(msgs)

    raw_digest = translation._turn_digest(msgs)

    assert len(b_on.prompt) < len(b_off.prompt)
    assert b_on.full_key == b_off.full_key == raw_digest
    assert b_on.prefix_key == b_off.prefix_key
    assert msgs == snapshot_before  # never mutated in place

    # Mutating only the omitted middle of an earlier tool output must change _turn_digest / full_key
    msgs_changed = copy.deepcopy(msgs)
    for m in msgs_changed:
        if m.get("role") == "tool" and ":MID<T0>:" in m["content"]:
            m["content"] = m["content"].replace(":MID<T0>:", ":MID<X0>:")
            break
    monkeypatch.delenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", raising=False)
    b_changed = translation.messages_to_prompt(msgs_changed)
    assert b_changed.prompt == b_on.prompt  # omitted middle produces identical truncated prompt
    assert b_changed.full_key != b_on.full_key  # digest still reflects full original text


def test_tool_output_truncation_handles_list_content_blocks(monkeypatch):
    monkeypatch.delenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", raising=False)
    monkeypatch.delenv("GPOOL_TOOL_OUTPUT_MAX_CHARS", raising=False)
    part_a = "HEAD<LIST>:" + ("x" * 1990)
    part_b = ("y" * 1990) + ":TAIL<LIST>"
    msgs = [
        {"role": "user", "content": "Check list content."},
        {
            "role": "tool",
            "tool_call_id": "c0",
            "name": "read",
            "content": [{"type": "text", "text": part_a}, {"type": "text", "text": part_b}],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "recent 1"},
        {"role": "tool", "tool_call_id": "c2", "name": "read", "content": "recent 2"},
        {"role": "tool", "tool_call_id": "c3", "name": "read", "content": "recent 3"},
    ]
    joined = f"{part_a}\n{part_b}"
    expected_omitted = len(joined) - 3000

    bundle = translation.messages_to_prompt(msgs)
    assert f"[earlier tool output truncated: {expected_omitted} chars omitted]" in bundle.prompt
    assert joined[:1500] in bundle.prompt
    assert joined[-1500:] in bundle.prompt
    assert bundle.full_key == translation._turn_digest(msgs)


# ---- #7: Conservative mixed-language token estimation & usage ----


def test_estimate_tokens_mixed_cjk_english_nonnegative_and_conservative():
    est = openai_api.estimate_tokens

    assert est("") == 0
    assert est("", "") == 0

    en_100 = "abcd " * 20  # 100 ASCII chars
    zh_100 = "测试中文输出" * 16 + "测试中文"  # 100 CJK chars
    mixed = "Explain 函数 `messages_to_prompt` 在多轮工具调用中的截断行为。"

    en_tok = est(en_100)
    zh_tok = est(zh_100)
    mix_tok = est(mixed)

    for v in (en_tok, zh_tok, mix_tok):
        assert type(v) is int
        assert v > 0

    # Conservative English (~3 chars/tok -> 34) and higher density for CJK (~1.2 tok/char -> 120)
    assert 30 <= en_tok <= 40
    assert 100 <= zh_tok <= 140
    assert zh_tok > en_tok

    # Monotonicity and multi-part consistency
    assert est(mixed + " extra 内容") >= mix_tok
    assert est("hello ", "世界") == est("hello 世界")


def test_estimate_tokens_handles_lone_surrogates_without_error():
    est = openai_api.estimate_tokens

    only_surrogate = est("\ud800")
    mixed_surrogate = est("hello\ud800世界")
    ascii_many_surrogates = est("ab\ud800\ud801\ud802")

    assert type(only_surrogate) is int and only_surrogate == 0
    assert type(mixed_surrogate) is int and mixed_surrogate > 0
    assert type(ascii_many_surrogates) is int and ascii_many_surrogates >= 1


async def test_non_streaming_completion_returns_closed_usage_for_text_tool_calls_and_title():
    tool_reply = '```tool_call\n{"name":"read","arguments":{"path":"notes.md"}}\n```'
    service, _ = _make_service(
        [
            [("已完成检查，所有模块正常。", "先核对上下文与测试状态。")],
            [(tool_reply, "Need to read notes.md first.")],
        ]
    )
    token = secrets.token_hex(32)
    app = create_app(token=token, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": TEST_HOST, "Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as http:
        # 1) Normal text + reasoning reply
        r_text = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": MODEL,
                "stream": False,
                "messages": [{"role": "user", "content": "请总结本次改动。"}],
            },
        )
        assert r_text.status_code == 200
        d_text = r_text.json()
        u_text = d_text["usage"]
        assert type(u_text["prompt_tokens"]) is int and u_text["prompt_tokens"] > 0
        assert type(u_text["completion_tokens"]) is int and u_text["completion_tokens"] > 0
        assert u_text["total_tokens"] == u_text["prompt_tokens"] + u_text["completion_tokens"]

        # 2) Tool-call-only reply (content is None, completion_tokens must still count tool calls + thoughts)
        r_tool = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": MODEL,
                "stream": False,
                "messages": [{"role": "user", "content": "Read notes.md"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "read",
                            "description": "Read a workspace file.",
                            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                        },
                    }
                ],
            },
        )
        assert r_tool.status_code == 200
        d_tool = r_tool.json()
        assert d_tool["choices"][0]["finish_reason"] == "tool_calls"
        u_tool = d_tool["usage"]
        assert u_tool["prompt_tokens"] > 0
        assert u_tool["completion_tokens"] > 0
        assert u_tool["total_tokens"] == u_tool["prompt_tokens"] + u_tool["completion_tokens"]

        # 3) Local title fast-path
        r_title = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": MODEL,
                "stream": False,
                "messages": [
                    {"role": "system", "content": "You name conversations so the user can find them later."},
                    {"role": "user", "content": "Reply with only the title:\n<message>Refactor parser</message>"},
                ],
            },
        )
        assert r_title.status_code == 200
        d_title = r_title.json()
        assert d_title["choices"][0]["message"]["content"] == "Refactor parser"
        u_title = d_title["usage"]
        assert u_title["prompt_tokens"] > 0
        assert u_title["completion_tokens"] > 0
        assert u_title["total_tokens"] == u_title["prompt_tokens"] + u_title["completion_tokens"]


async def test_streaming_usage_on_end_frame_parity_and_stream_options_compatibility():
    reply_text = "检查完成：测试通过。"
    reply_thoughts = "核对各项指标。"
    service, _ = _make_service(
        [
            [(reply_text, reply_thoughts)],  # non-streaming baseline
            [("检查完成：", reply_thoughts), (reply_text, reply_thoughts)],  # stream default (no stream_options)
            [("检查完成：", reply_thoughts), (reply_text, reply_thoughts)],  # stream_options include_usage=True
            [("检查完成：", reply_thoughts), (reply_text, reply_thoughts)],  # stream_options include_usage=False
        ]
    )
    token = secrets.token_hex(32)
    app = create_app(token=token, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": TEST_HOST, "Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    base_msgs = [{"role": "user", "content": "Summarize check status in Chinese."}]

    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as http:
        # Baseline non-streaming usage
        non_stream = (
            await http.post(
                "/v1/chat/completions",
                headers=headers,
                json={"model": MODEL, "stream": False, "messages": base_msgs},
            )
        ).json()
        baseline_usage = non_stream["usage"]

        # Stream without stream_options -> usage on final finish chunk only, existing chunks intact
        resp_default = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL, "stream": True, "messages": base_msgs},
        )
        assert resp_default.status_code == 200
        chunks_default, done_default = _parse_sse(resp_default.text)
        assert done_default is True
        assert all(len(c["choices"]) == 1 for c in chunks_default)
        assert all("usage" not in c for c in chunks_default[:-1])
        assert chunks_default[-1]["choices"][0]["finish_reason"] == "stop"
        assert chunks_default[-1]["usage"] == baseline_usage
        visible = "".join((c["choices"][0].get("delta") or {}).get("content", "") for c in chunks_default)
        assert visible == reply_text

        # Stream with stream_options={"include_usage": True}
        resp_inc = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": MODEL,
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": base_msgs,
            },
        )
        assert resp_inc.status_code == 200
        chunks_inc, done_inc = _parse_sse(resp_inc.text)
        assert done_inc is True
        assert all(len(c["choices"]) == 1 for c in chunks_inc)
        assert all("usage" not in c for c in chunks_inc[:-1])
        assert chunks_inc[-1]["choices"][0]["finish_reason"] == "stop"
        assert chunks_inc[-1]["usage"] == baseline_usage

        # Stream with stream_options={"include_usage": False}
        resp_exc = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": MODEL,
                "stream": True,
                "stream_options": {"include_usage": False},
                "messages": base_msgs,
            },
        )
        assert resp_exc.status_code == 200
        chunks_exc, done_exc = _parse_sse(resp_exc.text)
        assert done_exc is True
        assert all("usage" not in c for c in chunks_exc)
        assert chunks_exc[-1]["choices"][0]["finish_reason"] == "stop"
        visible_exc = "".join((c["choices"][0].get("delta") or {}).get("content", "") for c in chunks_exc)
        assert visible_exc == reply_text

        # Local title fast-path streaming: default includes usage, include_usage=False omits it
        title_msgs = [
            {"role": "system", "content": "You name conversations so the user can find them later."},
            {"role": "user", "content": "Reply with only the title:\n<message>Update docs</message>"},
        ]
        r_t_on = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL, "stream": True, "messages": title_msgs},
        )
        t_chunks_on, t_done_on = _parse_sse(r_t_on.text)
        assert t_done_on is True
        assert all("usage" not in c for c in t_chunks_on[:-1])
        assert t_chunks_on[-1]["choices"][0]["finish_reason"] == "stop"
        u_t = t_chunks_on[-1]["usage"]
        assert u_t["total_tokens"] == u_t["prompt_tokens"] + u_t["completion_tokens"]
        assert u_t["prompt_tokens"] > 0 and u_t["completion_tokens"] > 0

        r_t_off = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": MODEL,
                "stream": True,
                "stream_options": {"include_usage": False},
                "messages": title_msgs,
            },
        )
        t_chunks_off, _ = _parse_sse(r_t_off.text)
        assert all("usage" not in c for c in t_chunks_off)


async def test_prompt_tokens_reflects_older_tool_output_truncation(monkeypatch):
    msgs = _build_multi_tool_messages([6000, 6000, 500, 500, 500])
    service, _ = _make_service([["Done."], ["Done."]])
    token = secrets.token_hex(32)
    app = create_app(token=token, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": TEST_HOST, "Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as http:
        monkeypatch.delenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", raising=False)
        r_trunc = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL, "stream": False, "messages": msgs},
        )
        monkeypatch.setenv("GPOOL_TOOL_OUTPUT_KEEP_RECENT", "0")
        r_full = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL, "stream": False, "messages": msgs},
        )
    assert r_trunc.status_code == 200 and r_full.status_code == 200
    assert r_trunc.json()["usage"]["prompt_tokens"] < r_full.json()["usage"]["prompt_tokens"]


async def test_stream_options_edge_values_and_stream_error_no_fake_usage():
    from app.errors import UpstreamError

    class _ErrorAfterStartClient(_FakeClient):
        async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, chat=None, **kwargs):
            step = self._next(prompt)
            for item in step:
                if isinstance(item, BaseException):
                    raise item
                yield _output(item)

    calls: list = []
    svc = GeminiService(None, alias="main")
    svc.client = _ErrorAfterStartClient(
        [
            ["Ok with null opts."],
            ["Ok with empty opts."],
            ["Ok with non-dict opts."],
            [UpstreamError("upstream boom", 502, "upstream_error")],
        ],
        calls,
    )
    svc.state = SessionState.ACTIVE
    svc.rotate_at = time.monotonic() + 3600

    token = secrets.token_hex(32)
    app = create_app(token=token, service=svc)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": TEST_HOST, "Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    msgs = [{"role": "user", "content": "Ping"}]

    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as http:
        for opts in (None, {}, "unexpected"):
            resp = await http.post(
                "/v1/chat/completions",
                headers=headers,
                json={"model": MODEL, "stream": True, "stream_options": opts, "messages": msgs},
            )
            assert resp.status_code == 200
            chunks, done = _parse_sse(resp.text)
            assert done is True
            u = chunks[-1]["usage"]
            assert u["total_tokens"] == u["prompt_tokens"] + u["completion_tokens"]

        resp_err = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL, "stream": True, "stream_options": {"include_usage": True}, "messages": msgs},
        )
        assert resp_err.status_code == 200
        err_chunks, err_done = _parse_sse(resp_err.text)
        assert err_done is True
        assert any("error" in c for c in err_chunks)
        assert all("usage" not in c for c in err_chunks)

    # Direct completion() helper without explicit prompt_tokens still returns valid non-negative closed usage
    direct = openai_api.completion(
        generation.GenerationResult("Hello", SimpleNamespace(served_name=MODEL)),
    )
    assert direct["usage"] == {"prompt_tokens": 0, "completion_tokens": 2, "total_tokens": 2}


# ---- #8: Tool catalog read-only batching hint & multi-tool_call parsing ----


def test_neutral_tool_catalog_snapshot_includes_readonly_batching_and_sequential_side_effects():
    specs = [
        ToolSpec(
            name="read",
            description="Read a file.",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        ),
        ToolSpec(
            name="write",
            description="Write a file.",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        ),
    ]

    expected_batching = (
        "Batching: For independent read-only operations (such as reading or searching multiple files), "
        "you may emit multiple separate fenced `tool_call` blocks in a single reply. "
        "Operations with dependencies, or any write/execution side effects, must be called sequentially in separate turns."
    )
    expected_auto = (
        "[Workspace Tools (! = required, ? = optional)]\n"
        "- `read(path!:str)`: Read the text contents of a workspace file.\n"
        "- `write(path!:str, content!:str)`: Create or overwrite a file in the workspace.\n"
        "\nRules: Reply naturally for greetings/general chat. "
        'When workspace action is needed, reply ONLY with:\n```tool_call\n{"name":"<tool>","arguments":{...}}\n```\n'
        "Escape literal triple backticks in JSON strings as `\\u0060\\u0060\\u0060`.\n"
        f"{expected_batching}\n"
        f"{generation._TOOL_PROTOCOL_BOUNDARY_NOTE}"
    )
    expected_required = (
        "[Workspace Tools (! = required, ? = optional)]\n"
        "- `read(path!:str)`: Read the text contents of a workspace file.\n"
        "- `write(path!:str, content!:str)`: Create or overwrite a file in the workspace.\n"
        '\nReply ONLY with:\n```tool_call\n{"name":"<tool>","arguments":{...}}\n```\n'
        "Escape literal triple backticks inside JSON strings as `\\u0060\\u0060\\u0060`.\n"
        f"{expected_batching}\n"
        f"{generation._TOOL_PROTOCOL_BOUNDARY_NOTE}"
    )

    auto_catalog = _build_neutral_tool_catalog_impl(specs, ToolChoice("auto"))
    req_catalog = _build_neutral_tool_catalog_impl(specs, ToolChoice("required"))

    assert auto_catalog == expected_auto
    assert req_catalog == expected_required

    note_low = generation._TOOL_PARALLEL_READONLY_NOTE.lower()
    assert "read-only" in note_low
    assert "independent" in note_low
    assert "multiple" in note_low and "tool_call" in note_low
    assert "depend" in note_low
    assert ("write" in note_low or "side effect" in note_low) and "sequential" in note_low

    # Scoped single-file read_target mode keeps single-call instructions and does not add batching hint
    scoped_wire = prompt_with_tools(
        translation.PromptBundle(prompt="[User]\nRead target"),
        ToolContext(specs=[specs[0]], choice=ToolChoice("auto"), read_target="notes.md"),
    )
    assert generation._TOOL_PARALLEL_READONLY_NOTE not in scoped_wire


async def test_multi_tool_call_parsing_and_end_to_end_delivery_stream_and_nonstream():
    multi_reply = (
        '```tool_call\n{"name":"read","arguments":{"path":"app/translation.py"}}\n```\n'
        '```tool_call\n{"name":"grep","arguments":{"pattern":"messages_to_prompt"}}\n```\n'
        '```tool_call\n{"name":"glob","arguments":{"pattern":"tests/test_*.py"}}\n```'
    )
    parsed, visible = parse_tool_calls(multi_reply)
    assert visible == ""
    assert [(c.name, c.arguments) for c in parsed] == [
        ("read", {"path": "app/translation.py"}),
        ("grep", {"pattern": "messages_to_prompt"}),
        ("glob", {"pattern": "tests/test_*.py"}),
    ]
    assert len({c.call_id for c in parsed}) == 3

    # End-to-end streaming & non-streaming with chunked arrival across multiple tool_call fences
    split1 = multi_reply[:45]
    split2 = multi_reply[:130]
    service, _ = _make_service(
        [
            [(multi_reply, "Batch independent read-only lookups.")],
            [
                (split1, "Batch independent read-only lookups."),
                (split2, "Batch independent read-only lookups."),
                (multi_reply, "Batch independent read-only lookups."),
            ],
        ]
    )
    token = secrets.token_hex(32)
    app = create_app(token=token, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": TEST_HOST, "Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    tools_payload = [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"Read-only {name}",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "pattern": {"type": "string"}}},
            },
        }
        for name in ("read", "grep", "glob")
    ]
    req_body = {
        "model": MODEL,
        "messages": [{"role": "user", "content": "Inspect translation module and related tests."}],
        "tools": tools_payload,
    }

    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as http:
        r_ns = await http.post("/v1/chat/completions", headers=headers, json={**req_body, "stream": False})
        assert r_ns.status_code == 200
        d_ns = r_ns.json()
        assert d_ns["choices"][0]["finish_reason"] == "tool_calls"
        assert d_ns["choices"][0]["message"]["content"] is None
        ns_calls = d_ns["choices"][0]["message"]["tool_calls"]
        assert [(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in ns_calls] == [
            ("read", {"path": "app/translation.py"}),
            ("grep", {"pattern": "messages_to_prompt"}),
            ("glob", {"pattern": "tests/test_*.py"}),
        ]
        assert len({c["id"] for c in ns_calls}) == 3
        assert d_ns["usage"]["completion_tokens"] > 0
        assert d_ns["usage"]["total_tokens"] == d_ns["usage"]["prompt_tokens"] + d_ns["usage"]["completion_tokens"]

        r_st = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={**req_body, "stream": True, "stream_options": {"include_usage": True}},
        )
        assert r_st.status_code == 200
        chunks, saw_done = _parse_sse(r_st.text)
        assert saw_done is True
        visible_text = "".join((c["choices"][0].get("delta") or {}).get("content", "") for c in chunks)
        assert visible_text == ""
        st_calls = []
        for c in chunks:
            delta = c["choices"][0].get("delta") or {}
            if delta.get("tool_calls"):
                st_calls.extend(delta["tool_calls"])
        assert [c["index"] for c in st_calls] == [0, 1, 2]
        assert [(c["function"]["name"], json.loads(c["function"]["arguments"])) for c in st_calls] == [
            ("read", {"path": "app/translation.py"}),
            ("grep", {"pattern": "messages_to_prompt"}),
            ("glob", {"pattern": "tests/test_*.py"}),
        ]
        assert len({c["id"] for c in st_calls}) == 3
        assert all("usage" not in c for c in chunks[:-1])
        assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
        assert chunks[-1]["usage"] == d_ns["usage"]
