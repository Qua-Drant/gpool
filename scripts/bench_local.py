"""Offline local performance regression benchmark for gpool (zero network, zero credentials)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import secrets
import sys
import time
from types import SimpleNamespace

# Ensure repository root and vendored gemini_webapi take precedence over site-packages.
REPO_ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = REPO_ROOT / "vendor"
for p in (str(VENDOR_DIR), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import httpx  # noqa: E402
import orjson  # noqa: E402

import app.generation as generation  # noqa: E402
import app.local_boundary as local_boundary  # noqa: E402
import app.openai_api as openai_api  # noqa: E402
import app.translation as translation  # noqa: E402
from app.gemini_service import SessionState  # noqa: E402
from app.generation import (  # noqa: E402
    GenerationResult,
    ToolContext,
    _IncrementalOutputGuard,
    _IncrementalWidgetStripper,
    _supports_chat_kwarg,
    prompt_with_tools,
)
from app.main import create_app  # noqa: E402
from app.pool import AccountPool  # noqa: E402
from app.tools import ToolChoice, tools_from_openai  # noqa: E402
from gemini_webapi.client import GeminiClient  # noqa: E402
from gemini_webapi.constants import COOKIE_1PSID, COOKIE_1PSIDTS  # noqa: E402
from gemini_webapi.types.candidate import Candidate, IncrementalHtmlUnescaper  # noqa: E402
from gemini_webapi.utils.parsing import StreamingFrameParser  # noqa: E402

# Regression thresholds (milliseconds)
THRESH_STREAM_250_MS = 20.0
THRESH_INBOUND_200KB_HOT_MS = 1.0
THRESH_E2E_150_MS = 15.0


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le", "surrogatepass")) // 2


def _build_stream_corpus(n_frames: int, total_bytes: int) -> tuple[list[str], str]:
    """Generate cumulative Gemini streaming wire frames containing code, CJK, `<`, `&amp;`, and thoughts."""
    unit = (
        "def compute_item(x: list[int]) -> int:\n"
        "    # 中文注释与 HTML &amp; 比较 x < 100\n"
        "    return sum(v for v in x if v < 100)\n\n"
    )
    unit_bytes = len(unit.encode("utf-8"))
    step_bytes = max(40, total_bytes // n_frames)
    step_chars = max(32, int(step_bytes * len(unit) / unit_bytes))
    repeats = (step_chars // len(unit)) + 2
    chunk_piece = (unit * repeats)[:step_chars]
    thought_piece = "Checking constraints &amp; edge cases...\n"

    wire_chunks: list[str] = []
    acc_text = ""
    acc_thought = ""
    for i in range(n_frames):
        acc_text += chunk_piece
        if i < 40:
            acc_thought += thought_piece
        indicator = 2 if i == n_frames - 1 else 1
        cand = ["rc_bench", [acc_text], None, None, None, None, None, None, [indicator]]
        if acc_thought:
            cand.extend([None] * (37 - len(cand)))
            cand.append([[acc_thought]])
        inner = [None, ["c_bench", "r_bench"], None, None, [cand]]
        payload = orjson.dumps([["wrb.fr", None, orjson.dumps(inner).decode("utf-8")]]).decode("utf-8")
        prefix = ")]}'\n\n" if i == 0 else ""
        wire_chunks.append(f"{prefix}{_utf16_len(payload) + 1}\n{payload}\n")
    return wire_chunks, acc_text


def _make_pool_3_accounts() -> AccountPool:
    pool = AccountPool(fixture_port=None)
    for idx, alias in enumerate(("main", "alt1", "alt2"), 1):
        slot = pool.add_slot(
            alias,
            f"bench-psid-{idx}-" + ("a" * 32),
            f"bench-ts-{idx}-" + ("b" * 32),
            {"OSID": f"bench-osid-{idx}-" + ("c" * 24)},
        )
        c = SimpleNamespace(access_token=f"bench-at-{idx}-" + ("d" * 24), cookies=httpx.Cookies())
        c.cookies.set(COOKIE_1PSID, slot.psid, domain=".google.com")
        c.cookies.set(COOKIE_1PSIDTS, slot.psidts, domain=".google.com")
        slot.service.client = c
        slot.service.state = SessionState.ACTIVE
        slot.service.refresh_secret_cache()
    return pool


def _build_tools(n_tools: int) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": f"tool_{i}",
                "description": f"Workspace helper tool number {i} for structured project tasks.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "limit": {"type": "integer"},
                        "mode": {"type": "string", "enum": ["fast", "safe"]},
                    },
                    "required": ["path"],
                },
            },
        }
        for i in range(n_tools)
    ]


def _build_messages(target_bytes: int, n_turns: int) -> list[dict]:
    sys_msg = {
        "role": "system",
        "content": (
            "Instructions from: project/AGENTS.md\n"
            + ("# Guideline\nKeep implementations lossless and deterministic.\n" * 400)
            + "<env>\nWorking directory: /workspace/demo\n</env>\n"
        ),
    }
    msgs: list[dict] = [sys_msg]
    rem = max(1024, target_bytes - len(sys_msg["content"].encode("utf-8")))
    per_turn = max(256, rem // max(1, n_turns * 2))
    unit_u = "Please inspect module alpha and explain step-by-step. 中文测试代码。\n"
    unit_a = "Reviewed module alpha; no regressions detected in local checks.\n"
    body_u = (unit_u * ((per_turn // len(unit_u)) + 2))[:per_turn]
    body_a = (unit_a * ((per_turn // len(unit_a)) + 2))[:per_turn]
    for i in range(n_turns):
        msgs.append({"role": "user", "content": f"Turn {i}: {body_u}"})
        if i < n_turns - 1:
            msgs.append(
                {
                    "role": "assistant",
                    "content": f"Reply {i}: {body_a}",
                    "tool_calls": [
                        {
                            "id": f"call_{i}",
                            "type": "function",
                            "function": {"name": "tool_0", "arguments": '{"path":"src/app.py","limit":50}'},
                        }
                    ],
                }
            )
            msgs.append({"role": "tool", "tool_call_id": f"call_{i}", "content": f"ok turn {i}"})
    return msgs


async def bench_stream_250_frames() -> dict[str, float]:
    wire_chunks, _ = _build_stream_corpus(250, 30 * 1024)
    pool = _make_pool_3_accounts()
    client = GeminiClient("p", "t")
    resolved = SimpleNamespace(served_name="gemini-4-hydrogen")
    tool_ctx = ToolContext(specs=tools_from_openai(_build_tools(12)), choice=ToolChoice("auto"), read_target=None)

    async def _run_once() -> tuple[float, float]:
        parser = StreamingFrameParser()
        t_unesc = IncrementalHtmlUnescaper()
        th_unesc = IncrementalHtmlUnescaper()
        stripper = _IncrementalWidgetStripper()
        text_guard = _IncrementalOutputGuard()
        thought_guard = _IncrementalOutputGuard()

        json_decode_s = 0.0

        async def _upstream():
            nonlocal json_decode_s
            last_res = None
            for ch in wire_chunks:
                parts = parser.feed(ch)
                for part in parts:
                    inner_s = part[2]
                    tj0 = time.perf_counter()
                    inner = orjson.loads(inner_s)
                    json_decode_s += time.perf_counter() - tj0
                    cand_data = inner[4][0]
                    raw_t, raw_th, *_ = client._parse_candidate(cand_data, "c", "r", "rc_bench")
                    dec_t = t_unesc.feed(raw_t)
                    dec_th = th_unesc.feed(raw_th) if raw_th else None
                    cand = Candidate.model_construct(
                        rcid="rc_bench",
                        text=dec_t,
                        text_delta="",
                        thoughts=dec_th,
                        thoughts_delta="",
                        web_images=[],
                        generated_images=[],
                        generated_videos=[],
                        generated_media=[],
                        citations=[],
                        deep_research_plan=None,
                        deep_research_document=None,
                    )
                    clean_t = stripper.feed(cand.text)
                    clean_th = cand.thoughts or ""
                    frame_secrets = pool.get_guard_secrets()
                    text_guard.check(pool, clean_t, secrets=frame_secrets)
                    if clean_th:
                        thought_guard.check(pool, clean_th, secrets=frame_secrets)
                    last_res = GenerationResult(clean_t, resolved, thoughts=clean_th)
                    yield (last_res, False)
            if last_res is not None:
                yield (last_res, True)

        diag = {"ttft_s": None, "wire_chars": 40000}
        published = [False]
        t0 = time.perf_counter()
        async for _ in openai_api.chat_frames(_upstream(), "gemini-4-hydrogen", published, tool_ctx, diag):
            pass
        total_s = time.perf_counter() - t0
        return total_s * 1000.0, (total_s - json_decode_s) * 1000.0

    # Warmup
    await _run_once()
    samples_total = []
    samples_non_json = []
    for _ in range(5):
        tot_ms, non_json_ms = await _run_once()
        samples_total.append(tot_ms)
        samples_non_json.append(non_json_ms)
    samples_total.sort()
    samples_non_json.sort()
    return {
        "total_with_double_json_ms": round(samples_total[len(samples_total) // 2], 3),
        "median_ms": round(samples_non_json[len(samples_non_json) // 2], 3),
        "min_ms": round(samples_non_json[0], 3),
        "threshold_ms": THRESH_STREAM_250_MS,
    }


def bench_inbound_200kb() -> dict[str, float]:
    messages = _build_messages(200 * 1024, 20)
    tools_raw = _build_tools(20)
    body_dict = {"model": "gemini-4-hydrogen", "stream": True, "messages": messages, "tools": tools_raw}
    raw_bytes = orjson.dumps(body_dict)

    def _run_inbound() -> float:
        t0 = time.perf_counter()
        body = orjson.loads(raw_bytes)
        for m in body["messages"]:
            calls = m.get("tool_calls")
            if calls:
                for call in calls:
                    local_boundary.validate_call_item(call, read_target=None)
            m["content"] = local_boundary.normalize_content(m.get("content"), _no_surrogates=True)
        tool_ctx = ToolContext(specs=tools_from_openai(body["tools"]), choice=ToolChoice("auto"), read_target=None)
        bundle = translation.messages_to_prompt(body["messages"])
        _ = prompt_with_tools(bundle, tool_ctx)
        _ = _supports_chat_kwarg(GeminiClient.generate_content_stream)
        return (time.perf_counter() - t0) * 1000.0

    # Cold run
    translation._clean_system_chunk_cached.cache_clear()
    translation._clean_user_text_cached.cache_clear()
    generation._TOOL_CATALOG_CACHE.clear()
    cold_ms = _run_inbound()

    # Hot runs (multi-turn cache hit on system prompt, history turns & tool catalog)
    samples = [_run_inbound() for _ in range(10)]
    samples.sort()
    return {
        "cold_ms": round(cold_ms, 3),
        "hot_median_ms": round(samples[len(samples) // 2], 3),
        "hot_min_ms": round(samples[0], 3),
        "payload_bytes": len(raw_bytes),
        "threshold_ms": THRESH_INBOUND_200KB_HOT_MS,
    }


async def bench_offline_e2e_44kb_150_frames() -> dict[str, float]:
    wire_chunks, _ = _build_stream_corpus(150, 15 * 1024)
    messages = _build_messages(44 * 1024, 6)
    tools_raw = _build_tools(12)
    req_bytes = orjson.dumps(
        {"model": "gemini-4-hydrogen", "stream": True, "messages": messages, "tools": tools_raw}
    )

    pool = _make_pool_3_accounts()
    parser_client = GeminiClient("p", "t")
    fake_model = SimpleNamespace(model_name="gemini-4-hydrogen", is_available=True, locked=False, capacity=2)

    class _FastMockClient:
        def __init__(self, slot):
            self.access_token = slot.service.client.access_token
            self.cookies = slot.service.client.cookies

        def list_models(self):
            return [fake_model]

        def resolve_model(self, name: str):
            return fake_model

        def start_chat(self, *, model=None):
            return SimpleNamespace(cid="", metadata=[], stream_exit="", context_received=False)

        async def generate_content_stream(
            self,
            prompt,
            *,
            model,
            temporary=True,
            extended_thinking=False,
            chat=None,
            compute_deltas=False,
            expect_context_token=False,
        ):
            parser = StreamingFrameParser()
            t_unesc = IncrementalHtmlUnescaper()
            th_unesc = IncrementalHtmlUnescaper()
            for ch in wire_chunks:
                for part in parser.feed(ch):
                    inner = orjson.loads(part[2])
                    raw_t, raw_th, *_ = parser_client._parse_candidate(inner[4][0], "c", "r", "rc_bench")
                    yield SimpleNamespace(
                        text=t_unesc.feed(raw_t),
                        thoughts=th_unesc.feed(raw_th) if raw_th else "",
                        images=[],
                        videos=[],
                        media=[],
                    )

        async def close(self):
            return None

    for slot in pool.slots:
        slot.service.client = _FastMockClient(slot)
        slot.service.rotate_at = time.monotonic() + 3600.0
        slot.service.refresh_secret_cache()

    token = secrets.token_hex(32)
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {
        "Host": "127.0.0.1:48963",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        async def _call() -> float:
            t0 = time.perf_counter()
            async with http.stream("POST", "/v1/chat/completions", headers=headers, content=req_bytes) as resp:
                assert resp.status_code == 200
                body = await resp.aread()
            elapsed = (time.perf_counter() - t0) * 1000.0
            assert b"data: [DONE]" in body
            return elapsed

        # Warmup
        await _call()
        samples = [await _call() for _ in range(5)]
    await pool.close()
    samples.sort()
    return {
        "median_ms": round(samples[len(samples) // 2], 3),
        "min_ms": round(samples[0], 3),
        "payload_bytes": len(req_bytes),
        "threshold_ms": THRESH_E2E_150_MS,
    }


async def _main_async() -> int:
    # Ensure clean environment (no external prompt filter plugin)
    os.environ.pop("GPOOL_PROMPT_FILTER", None)
    generation._CHAT_CACHE.clear()

    stream_res = await bench_stream_250_frames()
    inbound_res = bench_inbound_200kb()
    e2e_res = await bench_offline_e2e_44kb_150_frames()

    passed = (
        stream_res["median_ms"] < THRESH_STREAM_250_MS
        and inbound_res["hot_median_ms"] < THRESH_INBOUND_200KB_HOT_MS
        and e2e_res["median_ms"] < THRESH_E2E_150_MS
    )
    import gemini_webapi

    report = {
        "gemini_webapi_file": str(getattr(gemini_webapi, "__file__", "")),
        "stream_250f_30kb": stream_res,
        "inbound_200kb_20t_20tools": inbound_res,
        "e2e_44kb_150f_15kb": e2e_res,
        "passed": passed,
    }
    print(json.dumps(report, indent=2))
    return 0 if passed else 1


def main() -> int:
    return asyncio.run(_main_async())


if __name__ == "__main__":
    raise SystemExit(main())
