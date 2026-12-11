"""Golden byte-for-byte lossless equivalence and concurrency/prewarm regression tests for PR-1."""

from __future__ import annotations

import asyncio
import html
import json
import secrets
import time
from types import SimpleNamespace

import httpx
import pytest

import app.generation as generation
import app.local_boundary as local_boundary
import app.openai_api as openai_api
import app.pool as pool_mod
import app.prompt_filter as prompt_filter
import app.translation as translation
from app.gemini_service import KEEPALIVE_INTERVAL_S, GeminiService, SessionState
from app.generation import (
    ToolContext,
    _IncrementalOutputGuard,
    _IncrementalWidgetStripper,
    strip_web_widgets,
)
from app.main import create_app
from app.pool import AccountPool
from app.tools import ToolChoice, ToolSpec
from gemini_webapi.client import POST_COMPLETE_IDLE_S, STREAM_EXIT_TAIL_TIMEOUT, GeminiClient
from gemini_webapi.constants import COOKIE_1PSID, COOKIE_1PSIDTS
from gemini_webapi.types.candidate import Candidate, IncrementalHtmlUnescaper
from gemini_webapi.utils import parsing as parsing_mod
from gemini_webapi.utils.local_transport import set_extra_cookies
from gemini_webapi.utils.parsing import StreamingFrameParser


# ---- Reference naive UTF-16 frame parser for golden comparison ----

def _utf16_len(s: str) -> int:
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in s)


def _encode_frames(envelopes: list[list]) -> str:
    parts = [")]}'\n\n"]
    for env in envelopes:
        payload = json.dumps(env, ensure_ascii=False)
        units = _utf16_len(payload) + 1  # includes the leading '\n'
        parts.append(f"{units}\n{payload}\n")
    return "".join(parts)


def _naive_parse_chunks(chunks: list[str]) -> list:
    buf = ""
    expected = None
    payload_start = 0
    scanned_chars = 0
    scanned_units = 0
    prefix_checked = False
    out = []

    for content in chunks:
        if content:
            buf += content
        if not prefix_checked:
            prefix = ")]}'"
            if len(buf) < len(prefix) and prefix.startswith(buf):
                continue
            if buf.startswith(prefix):
                buf = buf[len(prefix) :].lstrip()
            prefix_checked = True
        while True:
            if expected is None:
                buf = buf.lstrip()
                if not buf:
                    break
                m = parsing_mod._LENGTH_MARKER_PATTERN.match(buf)
                if not m:
                    break
                expected = int(m.group(1))
                payload_start = len(m.group(1))
                scanned_chars = 0
                scanned_units = 0
            idx = payload_start + scanned_chars
            limit = len(buf)
            while scanned_units < expected and idx < limit:
                u = 2 if ord(buf[idx]) > 0xFFFF else 1
                if scanned_units + u > expected:
                    break
                scanned_units += u
                scanned_chars += 1
                idx += 1
            if scanned_units < expected:
                break
            end_pos = payload_start + scanned_chars
            chunk = buf[payload_start:end_pos]
            buf = buf[end_pos:]
            expected = None
            payload_start = 0
            scanned_chars = 0
            scanned_units = 0
            if not chunk.strip():
                continue
            parsed = json.loads(chunk)
            if isinstance(parsed, list):
                out.extend(parsed)
            else:
                out.append(parsed)
    return out


# ---- 1. StreamingFrameParser: ASCII / CJK / 4-byte Emoji across arbitrary splits ----

@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 7, 17, 64, 512, 4096])
def test_streaming_frame_parser_lossless_ascii_cjk_emoji_splits(chunk_size: int):
    envelopes = [
        [["wrb.fr", None, json.dumps({"msg": "pure ascii frame " + ("abc123 " * 12)})]],
        [["wrb.fr", None, json.dumps({"msg": "中文混合ASCII代码: def foo(x): return x < 10 # 注释" * 8})]],
        [["wrb.fr", None, json.dumps({"msg": "🚀 Emoji start 👨‍👩‍👧‍👦 middle 𐐷 end 🎉🔥✨ 中文" * 6})]],
        [["wrb.fr", None, json.dumps({"msg": "a" * 3000 + "🚀" + "中文" * 500 + "🧪"})]],
    ]
    wire = _encode_frames(envelopes)
    chunks = [wire[i : i + chunk_size] for i in range(0, len(wire), chunk_size)]

    parser = StreamingFrameParser()
    got = []
    for ch in chunks:
        got.extend(parser.feed(ch))
    got.extend(parser.flush())

    expected = _naive_parse_chunks(chunks)
    assert got == expected
    assert parser.buffer == ""


def test_streaming_frame_parser_one_unit_remaining_before_non_bmp():
    # Length marker asks for 3 UTF-16 units: '\n' (1) + 'a' (1) + '🚀' (2) -> 2+2=4 > 3 so must stop at 2 units.
    parser = StreamingFrameParser()
    parser.prefix_checked = True
    out = parser.feed("3\na🚀")
    assert out == []
    assert parser.expected_units == 3
    assert parser.scanned_units == 2
    assert parser.scanned_chars == 2


def test_streaming_frame_parser_delayed_compaction_over_threshold():
    # Exceed 64KB compaction threshold across many frames and verify exact decode and clean tail.
    envelopes = [[["wrb.fr", None, json.dumps({"i": i, "s": "x" * 2048})]] for i in range(45)]
    wire = _encode_frames(envelopes)
    parser = StreamingFrameParser()
    got = []
    step = 4096
    for i in range(0, len(wire), step):
        got.extend(parser.feed(wire[i : i + step]))
    got.extend(parser.flush())
    assert len(got) == 45
    assert [json.loads(item[2])["i"] for item in got] == list(range(45))
    assert parser.peek_remaining(16) == ""
    assert parser.buffer == ""


# ---- 2. IncrementalHtmlUnescaper & _parse_candidate ----

def test_incremental_html_unescaper_lossless_across_entities_and_rollback():
    frames = [
        "Hello ",
        "Hello &",
        "Hello &am",
        "Hello &amp",
        "Hello &amp; world &lt;div&gt; ",
        "Hello &amp; world &lt;div&gt; &#x1F680; &CounterClockwiseContour",
        "Hello &amp; world &lt;div&gt; &#x1F680; &CounterClockwiseContourIntegral; ok &",
        "Hello &amp; world &lt;div&gt; &#x1F680; &CounterClockwiseContourIntegral; ok &gt; 0",
        # Prefix rollback / edit must automatically fall back to full unescape:
        "Edited &quot;prefix&quot; &amp; &lt;tag&gt;",
        "Short &amp;",
        "",
    ]
    unesc = IncrementalHtmlUnescaper()
    for raw in frames:
        assert unesc.feed(raw) == html.unescape(raw)
        assert Candidate(rcid="r1", text=raw).text == html.unescape(raw)


def test_parse_candidate_precheck_and_empty_rich_shortcircuit():
    client = GeminiClient("p", "t")
    # Normal candidate with empty rich block and no googleusercontent URL
    cand_plain = ["rc1", ["Hello <T> &amp; world"], None, None, None, None, None, None, [2]]
    text, thoughts, web_imgs, gen_imgs, vids, media, cites = client._parse_candidate(cand_plain, "c1", "r1", "rc1")
    assert (text, thoughts, web_imgs, gen_imgs, vids, media, cites) == (
        "Hello <T> &amp; world",
        "",
        [],
        [],
        [],
        [],
        [],
    )
    # Candidate with googleusercontent artifact still stripped identically
    cand_art = [
        "rc2",
        ["Before http://googleusercontent.com/image_collection/image_retrieval/12345\nAfter"],
        None,
        None,
        None,
        None,
        None,
        None,
        [2],
    ]
    text2, *_ = client._parse_candidate(cand_art, "c1", "r1", "rc2")
    assert text2 == "Before After"


# ---- 3. compute_deltas=False skips get_delta_by_fp_len; default True preserves compatibility ----

async def test_compute_deltas_false_skips_delta_and_default_true_keeps_compat(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from test_offline_probe import _make_batchexecute_response

    def _mk_stream() -> bytes:
        c1 = ["rc1", ["Hello &amp; "], None, None, None, None, None, None, [1]]
        c2 = ["rc1", ["Hello &amp; world 🚀"], None, None, None, None, None, None, [2]]
        f1 = json.dumps([["wrb.fr", None, json.dumps([None, ["c1", "r1"], None, None, [c1]])]])
        f2 = json.dumps([["wrb.fr", None, json.dumps([None, ["c1", "r1"], None, None, [c2]])]])
        return (")]}'\n\n" + f"{_utf16_len(f1) + 1}\n{f1}\n{_utf16_len(f2) + 1}\n{f2}\n").encode("utf-8")

    class _H(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            body = b'<html><script>window.WIZ_global_data={"SNlM0e":"tok","cfb2h":"bl","FdrFJe":"sid"};</script></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            if "batchexecute" in self.path:
                body = _make_batchexecute_response().encode("utf-8")
            else:
                body = _mk_stream()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    svc = GeminiService(fixture_port=server.server_address[1], alias="fix")
    try:
        assert await svc.authorize("psid", "ts") == "active"

        # Default compute_deltas=True: populates text_delta
        deltas_true = []
        texts_true = []
        async for out in svc.client.generate_content_stream("hi", temporary=True):
            texts_true.append(out.text)
            deltas_true.append(out.text_delta)
        assert texts_true == ["Hello & ", "Hello & world 🚀"]
        # Matches original Candidate validator behavior: decode_html applies to text/thoughts, not text_delta.
        assert deltas_true == ["Hello &amp; ", "world 🚀"]

        # compute_deltas=False: must NOT call get_delta_by_fp_len at all, yet text is identical
        import gemini_webapi.client as gclient

        def _forbid(*args, **kwargs):
            raise AssertionError("get_delta_by_fp_len must not run when compute_deltas=False")

        monkeypatch.setattr(gclient, "get_delta_by_fp_len", _forbid)
        texts_false = []
        async for out in svc.client.generate_content_stream("hi", temporary=True, compute_deltas=False):
            texts_false.append(out.text)
        assert texts_false == texts_true
    finally:
        await svc.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


# ---- 4. Incremental strip_web_widgets ----

def test_incremental_widget_stripper_byte_identical_including_rollback():
    frames = [
        "def f(a: list[int]) -> bool:\n    return a < 10 ",
        "def f(a: list[int]) -> bool:\n    return a < 10 and b < c   ",
        "def f(a: list[int]) -> bool:\n    return a < 10 and b < c   <Exp",
        "def f(a: list[int]) -> bool:\n    return a < 10 and b < c   <Expans",
        'def f(a: list[int]) -> bool:\n    return a < 10 and b < c   <Expansion term="alpha">ignored',
        'def f(a: list[int]) -> bool:\n    return a < 10 and b < c   <Expansion term="alpha">ignored</Expansion> ok ',
        'def f(a: list[int]) -> bool:\n    return a < 10 and b < c   <Expansion term="alpha">ignored</Expansion> ok   <FollowU',
        'def f(a: list[int]) -> bool:\n    return a < 10 and b < c   <Expansion term="alpha">ignored</Expansion> ok   <FollowUp/>',
        'def f(a: list[int]) -> bool:\n    return a < 10 and b < c   <Expansion term="alpha">ignored</Expansion> ok   <FollowUp/>  <ElicitationsGroup>x</ElicitationsGroup>',
        # Prefix shortening / rollback
        "Short <Expansion>kept</Expansion> tail",
        "",
    ]
    stripper = _IncrementalWidgetStripper()
    for raw in frames:
        assert stripper.feed(raw) == strip_web_widgets(raw)


# ---- 5. Incremental guard_output: split secret, rollback injection, mid-stream rotation ----

def test_incremental_guard_catches_split_rollback_and_rotated_secrets():
    secret_tok = "synthetic-access-token-secret-99112233"
    secret_psid = "synthetic-psid-value-44556677"
    secret_ts_old = "synthetic-ts-old-value-112233"
    secret_ts_new = "synthetic-ts-rotated-value-998877"

    pool = AccountPool(fixture_port=None)
    s1 = pool.add_slot("main", secret_psid, secret_ts_old, {"OSID": "synthetic-osid-778899"})
    s2 = pool.add_slot("alt1", "synthetic-alt-psid", "synthetic-alt-ts", {})

    c1 = SimpleNamespace(access_token=secret_tok, cookies=httpx.Cookies())
    c1.cookies.set(COOKIE_1PSID, secret_psid, domain=".google.com")
    c1.cookies.set(COOKIE_1PSIDTS, secret_ts_old, domain=".google.com")
    s1.service.client = c1
    s1.service.state = SessionState.ACTIVE
    s1.service.refresh_secret_cache()

    c2 = SimpleNamespace(access_token="synthetic-alt-token-xyz", cookies=httpx.Cookies())
    s2.service.client = c2
    s2.service.state = SessionState.ACTIVE
    s2.service.refresh_secret_cache()

    # Case A: Secret split right across two streaming frames
    guard = _IncrementalOutputGuard()
    prefix = "Safe output prefix " * 20
    half = len(secret_tok) // 2
    guard.check(pool, prefix + secret_tok[:half])
    with pytest.raises(ValueError, match="Credential-shaped"):
        guard.check(pool, prefix + secret_tok)

    # Case B: Prefix rollback / edit injects secret into already-checked earlier range
    guard2 = _IncrementalOutputGuard()
    base = "A" * 200 + "B" * 200
    guard2.check(pool, base)
    injected = "A" * 10 + secret_psid + "A" * 190 + "B" * 200 + "C"
    with pytest.raises(ValueError, match="Credential-shaped"):
        guard2.check(pool, injected)

    # Case C: Text shortening with secret present
    guard3 = _IncrementalOutputGuard()
    guard3.check(pool, "X" * 300)
    with pytest.raises(ValueError, match="Credential-shaped"):
        guard3.check(pool, "short " + "synthetic-alt-token-xyz")

    # Case D: Mid-stream cookie rotation refreshes cache and immediately catches new rotated cookie
    guard4 = _IncrementalOutputGuard()
    safe_before_rot = "Header " + secret_ts_new + " trailer"
    guard4.check(pool, safe_before_rot)  # not a secret yet before rotation
    c1.cookies.set(COOKIE_1PSIDTS, secret_ts_new, domain=".google.com")
    s1.service.refresh_secret_cache()
    with pytest.raises(ValueError, match="Credential-shaped"):
        guard4.check(pool, safe_before_rot + " more")

    # Case E: Global extra cookies change detected via version bump
    set_extra_cookies({"__Secure-OSID": "synthetic-global-osid-12345"})
    try:
        s3 = GeminiService(None, alias="solo")
        s3.client = SimpleNamespace(access_token="solo-tok", cookies=httpx.Cookies())
        s3.state = SessionState.ACTIVE
        with pytest.raises(ValueError, match="Credential-shaped"):
            s3.guard_output("leak synthetic-global-osid-12345 here")
    finally:
        set_extra_cookies(None)


# ---- 6. Tool fence incremental cursor in chat_frames ----

async def _collect_sse_frames(chunks: list[str], *, final_text: str | None = None, tool_calls=None):
    resolved = SimpleNamespace(served_name="gemini-4-hydrogen")
    tools = ToolContext(specs=[ToolSpec(name="read")], choice=ToolChoice("auto"), read_target=None)

    async def _upstream():
        for ch in chunks:
            yield (generation.GenerationResult(ch, resolved), False)
        ft = chunks[-1] if final_text is None else final_text
        yield (generation.GenerationResult(ft, resolved, tool_calls=tool_calls or []), True)

    diag = {"ttft_s": None, "wire_chars": 100}
    published = [False]
    visible_parts: list[str] = []
    emitted_calls = []
    finish_reason = None
    async for raw_frame in openai_api.chat_frames(_upstream(), "gemini-4-hydrogen", published, tools, diag):
        assert isinstance(raw_frame, bytes)
        line = raw_frame.decode("utf-8").strip()
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        obj = json.loads(line[6:])
        choice = obj["choices"][0]
        delta = choice.get("delta") or {}
        if "content" in delta:
            visible_parts.append(delta["content"])
        if "tool_calls" in delta:
            emitted_calls.extend(delta["tool_calls"])
        if choice.get("finish_reason"):
            finish_reason = choice["finish_reason"]
    return "".join(visible_parts), emitted_calls, finish_reason


async def test_chat_frames_incremental_tool_fence_and_code_blocks():
    # Regular python fence followed by split json tool_call fence
    acc = ""
    steps = [
        "Intro text.\n```python\nprint(1)\n```\nDone.\n",
        "```js",
        'on\n{"na',
        'me": "read", "arguments": {"path": "a.py"}\n}\n```',
    ]
    frames = []
    for s in steps:
        acc += s
        frames.append(acc)

    from app.tools import ParsedToolCall

    visible, calls, finish = await _collect_sse_frames(
        frames,
        final_text="Intro text.\n```python\nprint(1)\n```\nDone.",
        tool_calls=[ParsedToolCall(name="read", arguments={"path": "a.py"}, call_id="call_1")],
    )
    assert visible == "Intro text.\n```python\nprint(1)\n```\nDone.\n"
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "read"
    assert finish == "tool_calls"


async def test_chat_frames_non_tool_json_fence_streams_normally():
    frames = [
        "Here is JSON:\n```json\n",
        'Here is JSON:\n```json\n{"other": 123}\n```\nEnd.',
    ]
    visible, calls, finish = await _collect_sse_frames(frames)
    assert visible == frames[-1]
    assert calls == []
    assert finish == "stop"


async def test_chat_frames_leading_whitespace_brace_holds_immediately():
    frames = ["   ", "   {", '   {"name": "read", "arguments": {"path": "x"}}']
    from app.tools import ParsedToolCall

    visible, calls, finish = await _collect_sse_frames(
        frames,
        final_text="",
        tool_calls=[ParsedToolCall(name="read", arguments={"path": "x"}, call_id="call_2")],
    )
    # Leading spaces before '{' may have been emitted on frame 1 (matching original behavior), but JSON body is held.
    assert "{" not in visible
    assert len(calls) == 1
    assert finish == "tool_calls"


async def test_chat_frames_emits_reasoning_placeholder_immediately():
    resolved = SimpleNamespace(served_name="gemini-4-hydrogen")
    tools = ToolContext(specs=[], choice=ToolChoice("none"), read_target=None)

    async def _upstream():
        yield (generation.GenerationResult("ok", resolved), True)

    diag = {"ttft_s": None, "wire_chars": 10}
    published = [False]
    deltas: list[dict] = []
    async for raw_frame in openai_api.chat_frames(_upstream(), "gemini-4-hydrogen", published, tools, diag):
        line = raw_frame.decode("utf-8").strip()
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        obj = json.loads(line[6:])
        deltas.append(obj["choices"][0].get("delta") or {})

    assert deltas[0] == {"role": "assistant", "content": ""}
    assert deltas[1] == {"reasoning_content": openai_api.REASONING_PLACEHOLDER}
    assert openai_api.REASONING_PLACEHOLDER == "哈基米思考中…\n"


# ---- 7. Inbound local_boundary: orjson, lone surrogates, clean_text, read_target ----

async def test_local_boundary_surrogates_nul_and_non_finite_json():
    token = secrets.token_hex(32)
    svc = GeminiService(None, alias="solo")
    svc.client = SimpleNamespace(
        access_token="tok",
        cookies=httpx.Cookies(),
        list_models=lambda: [],
        resolve_model=lambda m: SimpleNamespace(model_name=m, is_available=True),
    )
    svc.state = SessionState.ACTIVE
    app = create_app(token=token, service=svc)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {
        "Host": "127.0.0.1:48963",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    # Direct clean_text checks
    assert local_boundary.clean_text("plain ascii") == "plain ascii"
    assert local_boundary.clean_text("a\x00b") == "ab"
    assert local_boundary.clean_text("中文🚀\ud800\x00end") == "中文🚀end"

    # Lone surrogate in raw JSON falls back cleanly to stdlib json and strips surrogate
    raw_surrogate = b'{"model":"gemini-4-hydrogen","messages":[{"role":"user","content":"hi \\ud800\\u0000 ok"}]}'
    parsed = local_boundary.decode_json(raw_surrogate)
    assert local_boundary.normalize_content(parsed["messages"][0]["content"]) == "hi  ok"

    # Non-finite numbers (NaN / Infinity) remain rejected
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.post(
            "/v1/chat/completions",
            headers=headers,
            content=b'{"model":"gemini-4-hydrogen","temperature":NaN,"messages":[{"role":"user","content":"hi"}]}',
        )
        assert resp.status_code == 400


def test_validate_call_item_skips_decode_when_read_target_none(monkeypatch):
    def _forbid(*args, **kwargs):
        raise AssertionError("decode_json must be skipped when read_target is None")

    monkeypatch.setattr(local_boundary, "decode_json", _forbid)
    call = {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": '{"cmd":"ls"}'}}
    assert local_boundary.validate_call_item(call, read_target=None) == "c1"


# ---- 8. PromptBundle lazy evaluation & GPOOL_PROMPT_FILTER keyed LRU caching ----

def test_prompt_bundle_lazy_properties_not_evaluated_eagerly(monkeypatch):
    called = {"digest": 0, "delta": 0}
    orig_digest = translation._turn_digest
    orig_delta = translation._extract_trailing_delta

    def _spy_digest(msgs):
        called["digest"] += 1
        return orig_digest(msgs)

    def _spy_delta(msgs):
        called["delta"] += 1
        return orig_delta(msgs)

    monkeypatch.setattr(translation, "_turn_digest", _spy_digest)
    monkeypatch.setattr(translation, "_extract_trailing_delta", _spy_delta)

    msgs = [
        {"role": "system", "content": "Workspace instructions"},
        {"role": "user", "content": "Turn 1"},
        {"role": "assistant", "content": "Reply 1"},
        {"role": "user", "content": "Turn 2"},
    ]
    bundle = translation.messages_to_prompt(msgs)
    assert bundle.prompt
    assert called == {"digest": 0, "delta": 0}
    assert bundle._minimal_prompt is None
    assert bundle._full_key is None
    assert bundle._delta_prompt is None

    # Accessing properties lazily computes exact values once and caches them
    assert bundle.delta_prompt == "[User]\nTurn 2"
    assert len(bundle.prefix_key) == 24
    assert called["delta"] == 1
    _ = bundle.delta_prompt
    assert called["delta"] == 1  # cached!

    assert len(bundle.full_key) == 24
    assert called["digest"] == 2  # once inside _extract_trailing_delta + once for full_key
    _ = bundle.full_key
    assert called["digest"] == 2  # cached!


def test_prompt_filter_uses_keyed_lru_caches_and_invalidates_on_edit(monkeypatch, tmp_path):
    import os

    plugin = tmp_path / "counter_filter.py"
    plugin.write_text(
        "COUNT = {'mask': 0, 'section': 0, 'message': 0}\n"
        "def mask_text(t):\n"
        "    COUNT['mask'] += 1\n"
        "    return t\n"
        "def filter_section(s):\n"
        "    COUNT['section'] += 1\n"
        "    return None\n"
        "def filter_message(t, *, role, view):\n"
        "    COUNT['message'] += 1\n"
        "    return t\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(prompt_filter.ENV_VAR, str(plugin))
    monkeypatch.setattr(prompt_filter, "_loaded", None)
    monkeypatch.setattr(prompt_filter, "_warned", set())
    monkeypatch.setattr(prompt_filter, "_pending", [])
    translation._clean_system_chunk_cached.cache_clear()
    translation._clean_user_text_cached.cache_clear()

    msgs = [
        {"role": "system", "content": "Instructions from: demo.md\nBe accurate."},
        {"role": "user", "content": "Repeated message <system-reminder>hi</system-reminder>"},
    ]
    b1 = translation.messages_to_prompt(msgs)
    counts_after_first = dict(prompt_filter._loaded[1]["filter_message"].__globals__["COUNT"])
    b2 = translation.messages_to_prompt(msgs)
    counts_after_second = dict(prompt_filter._loaded[1]["filter_message"].__globals__["COUNT"])
    assert b1.prompt == b2.prompt
    # Identical call with unchanged plugin hits LRU caches (zero additional hook calls).
    assert counts_after_first["section"] >= 1
    assert counts_after_first["mask"] >= 1
    assert counts_after_first["message"] >= 1
    assert counts_after_second == counts_after_first

    # Editing the plugin changes (mtime_ns, size), invalidates caches, and runs updated hooks.
    st_before = os.stat(plugin)
    plugin.write_text(
        "def mask_text(t): return t\n"
        "def filter_section(s): return '[Updated Section]'\n"
        "def filter_message(t, *, role, view): return '[updated] ' + t\n",
        encoding="utf-8",
    )
    st_after = os.stat(plugin)
    if st_after.st_mtime_ns == st_before.st_mtime_ns:
        os.utime(plugin, ns=(st_after.st_atime_ns, st_before.st_mtime_ns + 2_000_000_000))
    b3 = translation.messages_to_prompt(msgs)
    assert "[Updated Section]" in b3.prompt
    assert "[updated] Repeated message" in b3.prompt


# ---- 9. Batch C: expect_context_token=False, lock-free keepalive, _rotate_lock, conservative prewarm ----

async def test_expect_context_token_false_eliminates_tail_wait():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from test_offline_probe import _make_batchexecute_response

    hold_event = threading.Event()

    class _HoldHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            body = b'<html><script>window.WIZ_global_data={"SNlM0e":"tok","cfb2h":"bl","FdrFJe":"sid"};</script></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            if "batchexecute" in self.path:
                body = _make_batchexecute_response().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            cand = ["rc1", ["Fast done"], None, None, None, None, None, None, [2]]
            payload = json.dumps([["wrb.fr", None, json.dumps([None, ["c1", "r1"], None, None, [cand]])]])
            self.wfile.write(b")]}'\n\n" + f"{len(payload) + 1}\n{payload}\n".encode("utf-8"))
            self.wfile.flush()
            # Simulate server keeping stream open for 5s with no context frame
            hold_event.wait(timeout=5.0)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _HoldHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    svc = GeminiService(fixture_port=server.server_address[1], alias="fix")
    try:
        assert await svc.authorize("psid", "ts") == "active"
        chat = svc.client.start_chat()
        t0 = time.monotonic()
        chunks = []
        async for out in svc.client.generate_content_stream(
            "hi", chat=chat, temporary=True, compute_deltas=False, expect_context_token=False
        ):
            chunks.append(out.text)
        elapsed = time.monotonic() - t0
        assert chunks == ["Fast done"]
        assert chat.stream_exit == STREAM_EXIT_TAIL_TIMEOUT
        # Keeps the short 0.15s POST_COMPLETE_IDLE_S window instead of the 4.0s context-token wait.
        assert POST_COMPLETE_IDLE_S * 0.5 <= elapsed < 1.2
    finally:
        hold_event.set()
        await svc.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


async def test_keepalive_interval_is_180s_and_rotate_lock_serializes_outside_main_lock():
    assert KEEPALIVE_INTERVAL_S == 180.0

    svc = GeminiService(None, alias="main")
    in_flight = 0
    max_concurrent = 0
    rotate_calls = 0
    started_evt = asyncio.Event()
    release_evt = asyncio.Event()

    class _FakeRotateClient:
        def __init__(self):
            self.access_token = "tok-1"
            self.cookies = httpx.Cookies()
            self.cookies.set(COOKIE_1PSID, "psid-val", domain=".google.com")
            self.cookies.set(COOKIE_1PSIDTS, "ts-v1", domain=".google.com")

        async def rotate_cookies(self):
            nonlocal in_flight, max_concurrent, rotate_calls
            rotate_calls += 1
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
            started_evt.set()
            await release_evt.wait()
            self.cookies.set(COOKIE_1PSIDTS, f"ts-v{rotate_calls + 1}", domain=".google.com")
            in_flight -= 1

    client = _FakeRotateClient()
    svc.client = client
    svc.state = SessionState.ACTIVE
    svc.rotate_at = time.monotonic() - 1.0  # force rotation due
    svc.refresh_secret_cache()
    assert "ts-v1" in svc.get_guard_secrets()

    # Launch two concurrent serialized rotations
    t1 = asyncio.create_task(svc._rotate_cookies_serialized(client, timeout=5.0))
    t2 = asyncio.create_task(svc._rotate_cookies_serialized(client, timeout=5.0))
    await started_evt.wait()

    # While rotation RPC is blocked in flight, `operation(generate=True)` MUST NOT block on `self.lock`!
    t0 = time.monotonic()
    async with svc.operation(generate=True) as (op_client, _):
        assert op_client is client
    assert (time.monotonic() - t0) < 0.2

    release_evt.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1 is True and r2 is True
    assert max_concurrent == 1  # strictly serialized by _rotate_lock
    assert rotate_calls == 1  # second waiter deduplicated after fresh rotation
    assert "ts-v2" in svc.get_guard_secrets()  # secret cache atomically refreshed!


async def test_conservative_prewarm_stagger_disable_and_silent_failure(monkeypatch):
    # 1. Disabled via GPOOL_PREWARM_ACCOUNTS=0
    monkeypatch.setenv("GPOOL_PREWARM_ACCOUNTS", "0")
    pool_off = AccountPool(fixture_port=None)
    pool_off.add_slot("main", "p1", "t1", {})
    pool_off.add_slot("alt1", "p2", "t2", {})
    assert pool_off.start_background_prewarm(stagger_s=0.01) is None

    # 2. Enabled: staggers standby activation, silent failure on bad slot does not affect main
    monkeypatch.setenv("GPOOL_PREWARM_ACCOUNTS", "1")
    pool = AccountPool(fixture_port=None)
    s_main = pool.add_slot("main", "p1", "t1", {})
    s_bad = pool.add_slot("alt_bad", "p2", "t2", {})
    s_good = pool.add_slot("alt_good", "p3", "t3", {})
    s_main.service.state = SessionState.ACTIVE
    pool.active_alias = "main"
    pool.last_notice = "活跃账号: main"

    call_times: list[tuple[str, float]] = []

    async def _fake_authorize(self, psid, psidts, *, extra_cookies=None):
        call_times.append((self.alias, time.monotonic()))
        if self.alias == "alt_bad":
            self.state = SessionState.TRIPPED
            return "session_expired"
        self.state = SessionState.ACTIVE
        return "active"

    quota_delays: list[float] = []

    def _spy_schedule_quota(self, delay_s: float = 5.0):
        quota_delays.append(delay_s)

    monkeypatch.setattr(GeminiService, "authorize", _fake_authorize)
    monkeypatch.setattr(GeminiService, "schedule_idle_quota_refresh", _spy_schedule_quota)

    task = pool.start_background_prewarm(stagger_s=0.04)
    assert task is not None
    await task

    assert [a for a, _ in call_times] == ["alt_bad", "alt_good"]
    assert (call_times[1][1] - call_times[0][1]) >= 0.03
    assert s_main.service.state is SessionState.ACTIVE
    assert pool.active_alias == "main"
    assert pool.last_notice == "活跃账号: main"  # quiet prewarm did not clobber notice
    assert s_bad.last_error == "session_expired"
    assert s_good.service.state is SessionState.ACTIVE
    assert quota_delays == [5.0]  # post-activation quota refresh delayed by 5.0s


# ---- 10. Rework Round 1 regressions (G1, G2, G3, G4, S4, S6) ----

async def test_g1_guard_cache_catches_r1_r2_r3_without_manual_refresh():
    def _mk_client(tok: str, psid: str, ts: str):
        c = SimpleNamespace(access_token=tok, cookies=httpx.Cookies())
        c.cookies.set(COOKIE_1PSID, psid, domain=".google.com")
        c.cookies.set(COOKIE_1PSIDTS, ts, domain=".google.com")
        return c

    # R1: direct jar 1PSIDTS update (e.g. Set-Cookie on any response) without manual refresh
    svc = GeminiService(None, alias="main")
    svc.client = _mk_client("tok-r1", "psid-r1", "ts-r1-old")
    svc.state = SessionState.ACTIVE
    svc.refresh_secret_cache()
    svc.client.cookies.set(COOKIE_1PSIDTS, "ts-r1-new-setcookie", domain=".google.com")
    with pytest.raises(ValueError, match="Credential-shaped"):
        svc.guard_output("leak ts-r1-new-setcookie end")

    # R2: rotate_cookies writes new 1PSIDTS into jar then raises -> suppressed, must still guard new value
    class _RotFailClient:
        def __init__(self):
            self.access_token = "tok-r2"
            self.cookies = httpx.Cookies()
            self.cookies.set(COOKIE_1PSID, "psid-r2", domain=".google.com")
            self.cookies.set(COOKIE_1PSIDTS, "ts-r2-old", domain=".google.com")

        async def rotate_cookies(self):
            self.cookies.set(COOKIE_1PSIDTS, "ts-r2-rotated-before-error", domain=".google.com")
            raise RuntimeError("check_response failed after Set-Cookie")

    svc2 = GeminiService(None, alias="r2")
    c2 = _RotFailClient()
    svc2.client = c2
    svc2.state = SessionState.ACTIVE
    svc2.refresh_secret_cache()
    ok = await svc2._rotate_cookies_serialized(c2, timeout=2.0, suppress_errors=True)
    assert ok is False
    with pytest.raises(ValueError, match="Credential-shaped"):
        svc2.guard_output("prefix ts-r2-rotated-before-error suffix")

    # R3: pool-level guard and streaming guard must catch per-slot access_token change immediately
    pool = AccountPool(fixture_port=None)
    slot = pool.add_slot("main", "psid-r3", "ts-r3", {})
    slot.service.client = _mk_client("tok-r3-v1", "psid-r3", "ts-r3")
    slot.service.state = SessionState.ACTIVE
    slot.service.refresh_secret_cache()
    pool.get_guard_secrets()

    slot.service.client.access_token = "tok-r3-v2-refreshed"
    with pytest.raises(ValueError, match="Credential-shaped"):
        pool.guard_output("out tok-r3-v2-refreshed")

    stream_guard = _IncrementalOutputGuard()
    stream_guard.check(pool, "hello ")
    with pytest.raises(ValueError, match="Credential-shaped"):
        stream_guard.check(pool, "hello tok-r3-v2-refreshed")


def test_g2_incremental_unescaper_and_widget_stripper_rewrite_equivalence():
    # Repro 1: "&&am" -> "&#38;"
    u1 = IncrementalHtmlUnescaper()
    for s in ("&&am", "&#38;"):
        assert u1.feed(s) == html.unescape(s)

    # Repro 2: "Tom &&lt" -> "Tom &lt;b"
    u2 = IncrementalHtmlUnescaper()
    for s in ("Tom &&lt", "Tom &lt;b"):
        assert u2.feed(s) == html.unescape(s)

    # Repro 3: "<Follow\n" -> "<Follow" -> "<FollowUp><Follow"
    w = _IncrementalWidgetStripper()
    for s in ("<Follow\n", "<Follow", "<FollowUp><Follow"):
        assert w.feed(s) == strip_web_widgets(s)


async def test_g3_prewarm_failure_restores_idle_for_failover_retry(monkeypatch):
    monkeypatch.setenv("GPOOL_PREWARM_ACCOUNTS", "1")
    calls: list[str] = []

    async def _fake_authorize(self, psid, psidts, *, extra_cookies=None):
        calls.append(self.alias)
        if self.alias == "alt1" and calls.count("alt1") == 1:
            self.state = SessionState.TRIPPED
            return "network_error"
        self.state = SessionState.ACTIVE
        return "active"

    monkeypatch.setattr(GeminiService, "authorize", _fake_authorize)
    monkeypatch.setattr(GeminiService, "schedule_idle_quota_refresh", lambda self, delay_s=5.0: None)

    pool = AccountPool(fixture_port=None, auto_failover=True)
    pool.add_slot("main", "p1", "t1", {})
    alt1 = pool.add_slot("alt1", "p2", "t2", {})
    pool.active_alias = "main"
    assert await pool.ensure_active("main") == "active"

    task = pool.start_background_prewarm(stagger_s=0.0)
    assert task is not None
    await task

    assert alt1.service.state is SessionState.AWAITING_OPERATOR
    assert alt1.last_error == "network_error"

    nxt = await pool.try_failover("main", "rate_limited")
    assert nxt == "alt1"
    assert calls == ["main", "alt1", "alt1"]


def test_g4_vendor_package_version_bumped():
    from pathlib import Path

    pyproject = (Path(__file__).resolve().parent.parent / "vendor" / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.0.post2+gpool"' in pyproject


async def test_s4_chat_frames_rewrite_stream_resets_tool_fence_cursor():
    from app.tools import ParsedToolCall

    # Case 1: frame 1 is normal non-brace text, frame 2 rewrites prefix into a raw JSON tool call
    frames1 = ["hello", '   {"name": "read", "arguments": {"path": "a.py"}}']
    visible1, calls1, finish1 = await _collect_sse_frames(
        frames1,
        final_text="",
        tool_calls=[ParsedToolCall(name="read", arguments={"path": "a.py"}, call_id="c1")],
    )
    assert "{" not in visible1
    assert len(calls1) == 1 and finish1 == "tool_calls"

    # Case 2: frame 1 has ```python (cursor skips past it), frame 2 rewrites equal-length into ```tool_call
    frames2 = [
        "```python\nprint(123456)\n```",
        '```tool_call\n{"name":"read","arguments":{"path":"a.py"}}\n```',
    ]
    visible2, calls2, finish2 = await _collect_sse_frames(
        frames2,
        final_text="",
        tool_calls=[ParsedToolCall(name="read", arguments={"path": "a.py"}, call_id="c2")],
    )
    assert "tool_call" not in visible2
    assert len(calls2) == 1 and finish2 == "tool_calls"


def test_s6_translation_lru_caps_large_entry_memory():
    assert translation._MAX_CACHE_TEXT_LEN <= 65536
    translation._clean_system_chunk_cached.cache_clear()
    translation._clean_user_text_cached.cache_clear()

    small_sys = "Instructions from: small.md\n" + ("Keep concise.\n" * 10)
    big_sys = "Instructions from: big.md\n" + ("x" * 70000)
    translation._clean_system_chunk(small_sys)
    translation._clean_system_chunk(big_sys)
    assert translation._clean_system_chunk_cached.cache_info().currsize == 1


# ---- 11. Rework Round 2 regressions (G-r2-1 & S-r2-1) ----

def test_multidomain_same_name_1psidts_all_guarded_and_shared_per_frame():
    svc = GeminiService(None, alias="main")
    cookies = httpx.Cookies()
    cookies.set(COOKIE_1PSID, "psid-multi-domain", domain=".google.com")
    cookies.set(COOKIE_1PSIDTS, "ts-dot-google-val", domain=".google.com")
    cookies.set(COOKIE_1PSIDTS, "ts-gemini-host-val", domain="gemini.google.com")
    svc.client = SimpleNamespace(access_token="tok-multi", cookies=cookies)
    svc.state = SessionState.ACTIVE

    secrets_tuple = svc.get_guard_secrets()
    assert "ts-dot-google-val" in secrets_tuple
    assert "ts-gemini-host-val" in secrets_tuple

    # Both domain values must trigger guard_output
    with pytest.raises(ValueError, match="Credential-shaped"):
        svc.guard_output("leak ts-dot-google-val here")
    with pytest.raises(ValueError, match="Credential-shaped"):
        svc.guard_output("leak ts-gemini-host-val here")

    # Shared per-frame secrets parameter works cleanly for both text & thoughts guards
    pool = AccountPool(fixture_port=None)
    slot = pool.add_slot("main", "psid-multi-domain", "ts-dot-google-val", {})
    slot.service.client = svc.client
    slot.service.state = SessionState.ACTIVE

    t_guard = _IncrementalOutputGuard()
    th_guard = _IncrementalOutputGuard()
    frame_secrets = pool.get_guard_secrets()
    t_guard.check(pool, "safe text ", secrets=frame_secrets)
    th_guard.check(pool, "safe thought ", secrets=frame_secrets)
    with pytest.raises(ValueError, match="Credential-shaped"):
        th_guard.check(pool, "safe thought ts-gemini-host-val", secrets=frame_secrets)


