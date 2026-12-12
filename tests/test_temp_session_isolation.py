"""Temporary chat privacy and isolation regression tests (fully offline loopback fixture).

Covers:
1. Best-effort bounded GRPC.DELETE_CONVERSATION (GzXR5e) cleanup on _generate exit for temporary
   requests carrying StreamGenerate field 49=40 (4 Neon mode=3, 4 Carbon mode=8) once a cid arrives,
   across streaming, non-streaming, mid-stream cancellation, and error-card / refusal retries.
2. Non-49=40 models (4 Hydrogen mode=1, Auto mode=6, default model) and temporary=False never send GzXR5e.
3. GzXR5e 500 errors, timeouts, task-cap saturation, and client.close() cancellation never fail user
   responses, never close the shared client, never trip or cool down GeminiService, and leak zero tasks.
4. Temporary session memory-isolation flags: inner[68]=2 and x-goog-ext-525001261-jspb[7]=1 are
   scoped strictly to temporary requests carrying field 49=40 (4 Neon mode=3, 4 Carbon mode=8), while
   non-49=40 models (4 Hydrogen mode=1, Auto mode=6, default model) and temporary=False stay on
   inner[68]=1 and model_header[7]=0 with strict [0..16] slot count/order, plus AST, AGPL §5(a),
   constant, and call-site guards.
"""

from __future__ import annotations

import ast
import asyncio
from contextlib import aclosing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from urllib.parse import parse_qs, urlsplit

import gemini_webapi.client as gemini_client
from gemini_webapi import constants as gw_constants
from gemini_webapi.constants import GRPC, MODEL_HEADER_KEY, build_model_header
from gemini_webapi.types import AvailableModel
import pytest

from app import generation
from app.gemini_service import GeminiService, SessionState
from app.generation import ToolContext, run_generation, stream_generation
from app.tools import ToolChoice, ToolSpec
from app.translation import PromptBundle, messages_to_prompt

REPO_ROOT = Path(__file__).resolve().parent.parent
CARD_LINK = "http://googleusercontent.com/card_content/0"


def _frame(parts: list) -> str:
    payload = json.dumps(parts)
    return f"{len(payload) + 1}\n{payload}\n"


def _answer_frame(text: str, cid: str, *, completed: bool = True, context_token: str | None = None) -> str:
    status = [2] if completed else [1]
    candidate = ["rc_" + cid, [text], None, None, None, None, None, None, status]
    if context_token is not None:
        inner: list = [None] * 26
        inner[1] = [cid, "r_" + cid]
        inner[4] = [candidate]
        inner[25] = context_token
    else:
        inner = [None, [cid, "r_" + cid], None, None, [candidate]]
    return _frame([["wrb.fr", None, json.dumps(inner)]])


def _error_card_frame(notice: str, cid: str) -> str:
    candidate = [None] * 23
    candidate[0] = "rc_" + cid
    candidate[1] = [CARD_LINK]
    candidate[8] = [2]
    candidate[22] = [notice]
    inner = [None, [cid, "r_" + cid], None, None, [candidate]]
    return _frame([["wrb.fr", None, json.dumps(inner)]])


def _context_frame(token: str) -> str:
    inner = [None] * 26
    inner[25] = token
    return _frame([["wrb.fr", None, json.dumps(inner)]])


def _error_frame(code: int) -> str:
    return _frame([["wrb.fr", None, None, None, None, [None, None, [[None, [code]]]]]])


def _model_row(model_id: str, slug: str, display: str, mode: int) -> list:
    row = [None] * 18
    row[0] = model_id
    row[1] = slug
    row[2] = ""
    row[9] = mode
    row[10] = slug
    row[11] = display
    row[12] = f"{display} fixture"
    row[17] = mode
    return row


def _make_user_status_response() -> str:
    part_body = [None] * 18
    part_body[14] = 1000  # AccountStatus.AVAILABLE
    part_body[15] = [
        _model_row("m_hydrogen", "hydrogen", "Gemini 4 Hydrogen", 1),
        _model_row("m_neon", "neon", "Gemini 4 Neon", 3),
        _model_row("m_auto", "auto", "Gemini Auto", 6),
        _model_row("m_carbon", "carbon", "Gemini 4 Carbon", 8),
    ]
    part_body[16] = [8]  # PRO tier (capacity=2)
    part_body[17] = []
    envelope = [["wrb.fr", GRPC.GET_USER_STATUS, json.dumps(part_body)]]
    return ")]}'\n\n" + json.dumps(envelope)


def _model(model_number: int) -> AvailableModel:
    return AvailableModel(
        model_id=f"fixture{model_number:02d}",
        model_name=f"gemini-fixture-{model_number}",
        display_name=f"Fixture {model_number}",
        description="",
        capacity=2,
        model_number=model_number,
    )


class _IsolationUpstream:
    """Thread-safe scripted loopback Gemini upstream recording StreamGenerate and BatchExecute calls."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.generate_requests: list[dict] = []
        self.batch_requests: list[dict] = []
        self.delete_cids: list[str] = []
        self.counter = 0

        # StreamGenerate scripting
        self.generate_http_status: int = 200
        self.generate_error_code: int | None = None
        self.scripted_replies: list[str] = []  # "CARD:<notice>" or plain text; popped FIFO
        self.partial_then_block: bool = False
        self.partial_release = threading.Event()
        self.send_context: bool = True
        self.inline_context_in_answer: bool = False
        self.hold_open: float = 0.0
        self.reject_deleted_continuations: bool = True
        self.issued_tokens: dict[str, str] = {}

        # GzXR5e (DELETE_CONVERSATION) scripting
        self.delete_http_status: int = 200
        self.delete_delay: float = 0.0
        self.delete_gate: threading.Event | None = None
        self.delete_entered = threading.Event()
        self.delete_entered_count = 0

    async def wait_for_deletes(self, expected: int, timeout: float = 3.0) -> list[str]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.cond:
                if len(self.delete_cids) >= expected:
                    return list(self.delete_cids)
            await asyncio.sleep(0.01)
        with self.cond:
            return list(self.delete_cids)


class _IsolationHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # pragma: no cover - quiet test logs
        return

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8") -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self):
        if self.path == "/app":
            body = (
                '<html><script>window.WIZ_global_data={"SNlM0e":"fixture_token",'
                '"cfb2h":"fixture_bl","FdrFJe":"fixture_sid"};</script></html>'
            ).encode("utf-8")
            self._send(200, body, "text/html; charset=utf-8")
            return
        self._send(404, b"")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
        parsed_url = urlsplit(self.path)
        query = parse_qs(parsed_url.query)
        up: _IsolationUpstream = self.server.upstream

        if parsed_url.path == "/_/BardChatUi/data/batchexecute":
            rpcids = (query.get("rpcids") or [""])[0]
            form = parse_qs(raw)
            freq_raw = (form.get("f.req") or [""])[0]
            rpcs = json.loads(freq_raw)[0] if freq_raw else []
            with up.cond:
                up.batch_requests.append({"rpcids": rpcids, "rpcs": rpcs})

            if rpcids == GRPC.GET_USER_STATUS:
                self._send(200, _make_user_status_response().encode("utf-8"))
                return

            if GRPC.DELETE_CONVERSATION in rpcids.split(","):
                with up.cond:
                    up.delete_entered_count += 1
                    up.delete_entered.set()
                    gate = up.delete_gate
                    delay = up.delete_delay
                    status = up.delete_http_status
                if gate is not None:
                    gate.wait(timeout=3.0)
                elif delay > 0:
                    time.sleep(delay)
                deleted_now: list[str] = []
                for rpc in rpcs:
                    if isinstance(rpc, list) and len(rpc) >= 2 and rpc[0] == GRPC.DELETE_CONVERSATION:
                        payload = json.loads(rpc[1])
                        if isinstance(payload, list) and payload:
                            deleted_now.append(str(payload[0]))
                with up.cond:
                    up.delete_cids.extend(deleted_now)
                    up.cond.notify_all()
                if status != 200:
                    self._send(status, b"{}")
                    return
                envelope = [["wrb.fr", GRPC.DELETE_CONVERSATION, "null"]]
                self._send(200, (")]}'\n\n" + json.dumps(envelope)).encode("utf-8"))
                return

            self._send(200, b")]}'\n\n[]")
            return

        if parsed_url.path != "/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate":
            self._send(404, b"")
            return

        form = parse_qs(raw)
        inner = json.loads(json.loads(form["f.req"][0])[1])
        metadata = inner[2] or []
        req_cid = metadata[0] if metadata else ""
        req_token = metadata[9] if len(metadata) > 9 else None
        raw_model_header = self.headers.get(MODEL_HEADER_KEY)
        parsed_model_header = json.loads(raw_model_header) if raw_model_header else None

        with up.cond:
            status = up.generate_http_status
            err_code = up.generate_error_code
            partial_block = up.partial_then_block
            send_context = up.send_context
            inline_context = up.inline_context_in_answer
            hold_open = up.hold_open
            cid_was_deleted = bool(req_cid and req_cid in up.delete_cids)
            reject_continuation = bool(
                req_cid
                and (
                    (up.reject_deleted_continuations and cid_was_deleted)
                    or not req_token
                    or req_token != up.issued_tokens.get(req_cid)
                )
            )
            scripted = None if reject_continuation else (up.scripted_replies.pop(0) if up.scripted_replies else None)
            up.counter += 1
            cid = req_cid if (req_cid and not reject_continuation) else f"c_iso_{up.counter}"
            up.generate_requests.append(
                {
                    "cid_assigned": cid,
                    "req_cid": req_cid,
                    "req_token": req_token,
                    "req_cid_was_deleted": cid_was_deleted,
                    "prompt": inner[0][0],
                    "inner": inner,
                    "model_header_raw": raw_model_header,
                    "model_header": parsed_model_header,
                }
            )

        if status != 200:
            self._send(status, b"{}")
            return

        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(b")]}'\n\n")
            if err_code is not None:
                self.wfile.write(_error_frame(err_code).encode("utf-8"))
                self.wfile.flush()
                return
            if reject_continuation:
                self.wfile.write(_error_frame(9999).encode("utf-8"))
                self.wfile.flush()
                return
            if partial_block:
                self.wfile.write(_answer_frame("partial chunk", cid, completed=False).encode("utf-8"))
                self.wfile.flush()
                up.partial_release.wait(timeout=3.0)
                self.wfile.write(_answer_frame("partial chunk done", cid, completed=True).encode("utf-8"))
                self.wfile.flush()
                return
            ctx_tok = f"ctx-{cid}"
            if scripted is not None and scripted.startswith("CARD:"):
                self.wfile.write(_error_card_frame(scripted[5:], cid).encode("utf-8"))
            else:
                text = scripted if scripted is not None else f"Answer {cid}"
                self.wfile.write(
                    _answer_frame(
                        text,
                        cid,
                        completed=True,
                        context_token=ctx_tok if (send_context and inline_context) else None,
                    ).encode("utf-8")
                )
            self.wfile.flush()
            if send_context:
                with up.cond:
                    up.issued_tokens[cid] = ctx_tok
                if not inline_context:
                    self.wfile.write(_context_frame(ctx_tok).encode("utf-8"))
                    self.wfile.flush()
            if hold_open > 0:
                time.sleep(hold_open)
        except OSError:
            pass


@pytest.fixture()
def iso_upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _IsolationHandler)
    server.daemon_threads = True
    up = _IsolationUpstream()
    server.upstream = up
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        up.partial_release.set()
        if up.delete_gate is not None:
            up.delete_gate.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.fixture(autouse=True)
def _clean_generation_caches():
    generation._TOOL_CATALOG_CACHE.clear()
    yield
    generation._TOOL_CATALOG_CACHE.clear()


@pytest.fixture()
async def iso_service(iso_upstream):
    svc = GeminiService(fixture_port=iso_upstream.server_address[1], alias="fixture")
    assert await svc.authorize("fixture_psid", "fixture_ts_initial") == "active"
    try:
        yield svc
    finally:
        await svc.close()


async def _wait_tasks_empty(client, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while getattr(client, "_temp_cleanup_tasks", None) and time.monotonic() < deadline:
        await asyncio.sleep(0.02)


# ---- 1. Field 49=40 temporary-chat GzXR5e cleanup ----


@pytest.mark.parametrize("model_number", [3, 8])
async def test_neon_and_carbon_temp_stream_triggers_single_delete_rpc(iso_upstream, iso_service, model_number: int):
    up: _IsolationUpstream = iso_upstream.upstream
    client = iso_service.client

    async for _ in client.generate_content_stream("hello", model=_model(model_number), temporary=True):
        pass

    expected_cid = up.generate_requests[-1]["cid_assigned"]
    deleted = await up.wait_for_deletes(1)
    await _wait_tasks_empty(client)

    assert deleted == [expected_cid]
    delete_batches = [b for b in up.batch_requests if GRPC.DELETE_CONVERSATION in b["rpcids"]]
    assert len(delete_batches) == 1
    assert delete_batches[0]["rpcids"] == GRPC.DELETE_CONVERSATION
    assert len(delete_batches[0]["rpcs"]) == 1
    assert delete_batches[0]["rpcs"][0][0] == GRPC.DELETE_CONVERSATION
    assert json.loads(delete_batches[0]["rpcs"][0][1]) == [expected_cid]
    assert not any("qWymEb" in b["rpcids"] for b in up.batch_requests)
    assert len(client._temp_cleanup_tasks) == 0


@pytest.mark.parametrize("model_number", [3, 8])
async def test_neon_and_carbon_temp_non_stream_triggers_delete_rpc(iso_upstream, iso_service, model_number: int):
    up: _IsolationUpstream = iso_upstream.upstream
    client = iso_service.client

    out = await client.generate_content("hello", model=_model(model_number), temporary=True)
    assert out.text

    expected_cid = up.generate_requests[-1]["cid_assigned"]
    deleted = await up.wait_for_deletes(1)
    await _wait_tasks_empty(client)

    assert deleted == [expected_cid]
    assert len(client._temp_cleanup_tasks) == 0


@pytest.mark.parametrize("model_number", [3, 8])
async def test_neon_and_carbon_mid_stream_disconnect_still_deletes_cid(iso_upstream, iso_service, model_number: int):
    up: _IsolationUpstream = iso_upstream.upstream
    up.partial_then_block = True
    client = iso_service.client

    stream = client.generate_content_stream("hello", model=_model(model_number), temporary=True)
    async with aclosing(stream):
        async for chunk in stream:
            assert chunk.text == "partial chunk"
            break  # disconnect after cid arrived, before completion

    expected_cid = up.generate_requests[-1]["cid_assigned"]
    deleted = await up.wait_for_deletes(1)
    up.partial_release.set()
    await _wait_tasks_empty(client)

    assert deleted == [expected_cid]
    assert len(client._temp_cleanup_tasks) == 0


async def test_mid_stream_task_cancel_after_cid_still_deletes_cid(iso_upstream, iso_service):
    up: _IsolationUpstream = iso_upstream.upstream
    up.partial_then_block = True
    client = iso_service.client
    got_first = asyncio.Event()

    async def _consumer() -> None:
        async for chunk in client.generate_content_stream("hello", model=_model(8), temporary=True):
            assert chunk.text == "partial chunk"
            got_first.set()

    task = asyncio.create_task(_consumer())
    await asyncio.wait_for(got_first.wait(), timeout=2.0)
    await asyncio.sleep(0.02)  # let consumer re-enter awaiting next stream chunk
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    expected_cid = up.generate_requests[-1]["cid_assigned"]
    deleted = await up.wait_for_deletes(1)
    up.partial_release.set()
    await _wait_tasks_empty(client)

    assert deleted == [expected_cid]
    assert len(client._temp_cleanup_tasks) == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_error_card_retry_deletes_both_initial_and_retry_cids(iso_upstream, iso_service, stream: bool):
    up: _IsolationUpstream = iso_upstream.upstream
    up.scripted_replies = ["CARD:Something went wrong.", "Recovered answer"]
    bundle = PromptBundle(prompt="hello")
    tools = ToolContext(specs=[], choice=ToolChoice("none", ()))

    if not stream:
        res = await run_generation(iso_service, "gemini-4-carbon", bundle, tools)
        assert res.text == "Recovered answer"
    else:
        final_text = ""
        async for res, is_final in stream_generation(iso_service, "gemini-4-carbon", bundle, tools, [False]):
            if is_final:
                final_text = res.text
        assert final_text == "Recovered answer"

    expected_cids = [r["cid_assigned"] for r in up.generate_requests]
    assert len(expected_cids) == 2
    deleted = await up.wait_for_deletes(2)
    await _wait_tasks_empty(iso_service.client)

    assert sorted(deleted) == sorted(expected_cids)


async def test_canned_refusal_retry_deletes_both_initial_and_retry_cids(iso_upstream, iso_service):
    up: _IsolationUpstream = iso_upstream.upstream
    up.scripted_replies = ["I'm unable to fulfill this request.", "Recovered after refusal"]
    bundle = PromptBundle(prompt="hello")
    tools = ToolContext(specs=[], choice=ToolChoice("none", ()))

    res = await run_generation(iso_service, "gemini-4-neon", bundle, tools)
    assert res.text == "Recovered after refusal"

    expected_cids = [r["cid_assigned"] for r in up.generate_requests]
    assert len(expected_cids) == 2
    deleted = await up.wait_for_deletes(2)
    await _wait_tasks_empty(iso_service.client)

    assert sorted(deleted) == sorted(expected_cids)


async def test_no_delete_when_upstream_fails_before_cid(iso_upstream, iso_service):
    up: _IsolationUpstream = iso_upstream.upstream
    up.generate_error_code = 1013
    client = iso_service.client

    with pytest.raises(Exception):
        await client.generate_content("hello", model=_model(8), temporary=True)

    await asyncio.sleep(0.15)
    assert up.delete_cids == []
    assert not any(GRPC.DELETE_CONVERSATION in b["rpcids"] for b in up.batch_requests)


# ---- 2. Non-49=40 models and temporary=False never send GzXR5e ----


@pytest.mark.parametrize("model", [_model(1), _model(6), None])
async def test_non_40_models_and_default_never_send_delete_rpc(iso_upstream, iso_service, model):
    up: _IsolationUpstream = iso_upstream.upstream
    client = iso_service.client

    await client.generate_content("hello", model=model, temporary=True)
    async for _ in client.generate_content_stream("hello stream", model=model, temporary=True):
        pass

    await asyncio.sleep(0.15)
    assert up.delete_cids == []
    assert not any(GRPC.DELETE_CONVERSATION in b["rpcids"] for b in up.batch_requests)


@pytest.mark.parametrize("model_number", [3, 8])
async def test_non_temporary_neon_and_carbon_never_send_delete_rpc(iso_upstream, iso_service, model_number: int):
    up: _IsolationUpstream = iso_upstream.upstream
    client = iso_service.client

    await client.generate_content("hello", model=_model(model_number), temporary=False)
    async for _ in client.generate_content_stream("hello stream", model=_model(model_number), temporary=False):
        pass

    await asyncio.sleep(0.15)
    assert up.delete_cids == []
    assert not any(GRPC.DELETE_CONVERSATION in b["rpcids"] for b in up.batch_requests)


# ---- 3. Fault isolation: 500, timeout, task cap, client.close() ----


@pytest.mark.parametrize("delete_status", [500, 403])
async def test_delete_http_error_is_silent_and_does_not_trip_or_close_service(
    iso_upstream, iso_service, delete_status: int
):
    up: _IsolationUpstream = iso_upstream.upstream
    up.delete_http_status = delete_status
    client = iso_service.client
    bundle = PromptBundle(prompt="hello")
    tools = ToolContext(specs=[], choice=ToolChoice("none", ()))

    res1 = await run_generation(iso_service, "gemini-4-carbon", bundle, tools)
    assert res1.text.startswith("Answer ")
    assert await up.wait_for_deletes(1) == [up.generate_requests[-1]["cid_assigned"]]
    await _wait_tasks_empty(client)

    assert iso_service.state is SessionState.ACTIVE
    assert iso_service.cooldown_until == 0.0
    assert iso_service.failed_requests == 0
    assert client.client is not None
    assert client.account_status.value == 1000
    assert len(client._temp_cleanup_tasks) == 0

    # Shared client remains healthy for subsequent requests.
    res2 = await run_generation(iso_service, "gemini-4-neon", bundle, tools)
    assert res2.text.startswith("Answer ")
    assert len(await up.wait_for_deletes(2)) == 2
    await _wait_tasks_empty(client)
    assert iso_service.state is SessionState.ACTIVE
    assert len(client._temp_cleanup_tasks) == 0


async def test_delete_timeout_does_not_block_response_or_leak_tasks(iso_upstream, iso_service, monkeypatch):
    monkeypatch.setattr(gemini_client, "TEMP_CLEANUP_TIMEOUT_S", 0.15)
    up: _IsolationUpstream = iso_upstream.upstream
    up.delete_delay = 1.5
    client = iso_service.client

    started = time.monotonic()
    out = await client.generate_content("hello", model=_model(8), temporary=True)
    elapsed = time.monotonic() - started

    assert out.text.startswith("Answer ")
    assert elapsed < 0.8  # response returns immediately without waiting for slow GzXR5e
    await _wait_tasks_empty(client, timeout=1.0)
    total_elapsed = time.monotonic() - started

    assert up.delete_entered.is_set()
    assert total_elapsed < 1.2  # timed out promptly well before the 1.5s server delay
    assert len(client._temp_cleanup_tasks) == 0
    assert iso_service.state is SessionState.ACTIVE
    assert iso_service.cooldown_until == 0.0
    assert client.client is not None


async def test_client_close_cancels_inflight_delete_tasks_without_leaks(iso_upstream, iso_service):
    up: _IsolationUpstream = iso_upstream.upstream
    gate = threading.Event()
    up.delete_gate = gate
    client = iso_service.client

    out = await client.generate_content("hello", model=_model(8), temporary=True)
    assert out.text.startswith("Answer ")
    # Give event loop a tick so the background task starts and enters the server handler.
    for _ in range(50):
        if up.delete_entered.is_set():
            break
        await asyncio.sleep(0.02)
    assert up.delete_entered.is_set()
    inflight = list(client._temp_cleanup_tasks.values())
    assert len(inflight) == 1

    close_started = time.monotonic()
    await client.close()
    close_elapsed = time.monotonic() - close_started
    gate.set()

    assert close_elapsed < 1.5
    assert len(client._temp_cleanup_tasks) == 0
    assert all(task.done() for task in inflight)
    # Scheduling after close is a silent no-op and spawns nothing.
    assert client._schedule_temporary_chat_cleanup("c_after_close") is None
    assert len(client._temp_cleanup_tasks) == 0


async def test_cleanup_task_cap_bounds_concurrent_tasks(iso_upstream, iso_service, monkeypatch):
    monkeypatch.setattr(gemini_client, "TEMP_CLEANUP_MAX_TASKS", 2)
    up: _IsolationUpstream = iso_upstream.upstream
    gate = threading.Event()
    up.delete_gate = gate
    client = iso_service.client

    for i in range(4):
        await client.generate_content(f"msg {i}", model=_model(8), temporary=True)

    assert len(client._temp_cleanup_tasks) == 2
    existing_cid = next(iter(client._temp_cleanup_tasks))
    assert client._schedule_temporary_chat_cleanup(existing_cid) is None
    gate.set()
    await _wait_tasks_empty(client, timeout=2.0)
    assert len(client._temp_cleanup_tasks) == 0


# ---- 4. Memory-isolation flags (inner[68] and model header [7]) + static guards ----


@pytest.mark.parametrize("model_number", [1, 3, 6, 8])
@pytest.mark.parametrize("temporary", [True, False])
@pytest.mark.parametrize("stream", [False, True])
async def test_temporary_memory_isolation_flags_and_model_header_layout(
    iso_upstream, iso_service, model_number: int, temporary: bool, stream: bool
):
    up: _IsolationUpstream = iso_upstream.upstream
    client = iso_service.client
    model = _model(model_number)
    has_tool_flag_40 = model_number in (3, 8)
    needs_40_isolation = temporary and has_tool_flag_40

    if not stream:
        await client.generate_content("hello", model=model, temporary=temporary)
    else:
        async for _ in client.generate_content_stream("hello", model=model, temporary=temporary):
            pass

    req = up.generate_requests[-1]
    inner = req["inner"]
    header = req["model_header"]

    assert inner[45] == (1 if temporary else None)
    assert inner[49] == (40 if has_tool_flag_40 else None)
    assert inner[68] == (2 if needs_40_isolation else 1)
    assert inner[79] == model_number

    assert isinstance(header, list)
    assert len(header) == 17  # strict [0..16] layout, no unverified extra slots
    assert header[0] == 1
    assert header[1:4] == [None, None, None]
    assert header[4] == model.model_id
    assert header[5:7] == [None, None]
    assert header[7] == (1 if needs_40_isolation else 0)
    assert header[8] == [4, 5, 6, 8]
    assert header[9:11] == [None, None]
    assert header[11] == model.capacity
    assert header[12:14] == [None, None]
    assert header[14] == model_number
    assert header[15] == 1
    assert header[16] == client._sessionid

    if needs_40_isolation:
        assert await up.wait_for_deletes(1) == [req["cid_assigned"]]
        await _wait_tasks_empty(client)
    else:
        await asyncio.sleep(0.05)
        assert up.delete_cids == []


@pytest.mark.parametrize("temporary", [True, False])
@pytest.mark.parametrize("stream", [False, True])
async def test_default_model_keeps_baseline_inner_68_without_injecting_model_header(
    iso_upstream, iso_service, temporary: bool, stream: bool
):
    up: _IsolationUpstream = iso_upstream.upstream
    client = iso_service.client

    if not stream:
        await client.generate_content("hello", model=None, temporary=temporary)
    else:
        async for _ in client.generate_content_stream("hello", model=None, temporary=temporary):
            pass

    req = up.generate_requests[-1]
    assert req["inner"][45] == (1 if temporary else None)
    assert req["inner"][49] is None
    assert req["inner"][68] == 1
    assert req["model_header"] is None


@pytest.mark.parametrize("model_number", [1, 3, 6, 8])
@pytest.mark.parametrize("temporary", [True, False])
async def test_dict_model_scopes_header_slot_7_and_inner_68_to_field_49_40(
    iso_upstream, iso_service, model_number: int, temporary: bool
):
    up: _IsolationUpstream = iso_upstream.upstream
    client = iso_service.client
    needs_40_isolation = temporary and model_number in (3, 8)
    model = {
        "model_name": f"gemini-dict-{model_number}",
        "model_header": build_model_header(f"fixture{model_number:02d}", 2, model_number),
    }

    await client.generate_content("hello", model=model, temporary=temporary)

    req = up.generate_requests[-1]
    assert req["inner"][45] == (1 if temporary else None)
    assert req["inner"][49] == (40 if model_number in (3, 8) else None)
    assert req["inner"][68] == (2 if needs_40_isolation else 1)
    assert len(req["model_header"]) == 17
    assert req["model_header"][7] == (1 if needs_40_isolation else 0)
    assert req["model_header"][14] == model_number


async def test_dict_model_non_40_normalizes_pre_tainted_header_slot_7_back_to_zero(
    iso_upstream, iso_service
):
    up: _IsolationUpstream = iso_upstream.upstream
    client = iso_service.client
    tainted_header = build_model_header("fixture01", 2, 1)
    raw_list = json.loads(tainted_header[MODEL_HEADER_KEY])
    raw_list[7] = 1
    tainted_header[MODEL_HEADER_KEY] = json.dumps(raw_list)
    model = {"model_name": "gemini-hydrogen-tainted-dict", "model_header": tainted_header}

    await client.generate_content("hello", model=model, temporary=True)

    req = up.generate_requests[-1]
    assert req["inner"][45] == 1
    assert req["inner"][49] is None
    assert req["inner"][68] == 1
    assert len(req["model_header"]) == 17
    assert req["model_header"][7] == 0
    assert req["model_header"][14] == 1


@pytest.mark.parametrize(
    ("model_name", "expected_mode", "expect_40_isolation"),
    [
        ("gemini-4-hydrogen", 1, False),
        ("gemini-auto", 6, False),
        ("gemini-4-neon", 3, True),
        ("gemini-4-carbon", 8, True),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_generation_entry_points_wire_protocol_flags_by_model(
    iso_upstream, iso_service, model_name: str, expected_mode: int, expect_40_isolation: bool, stream: bool
):
    up: _IsolationUpstream = iso_upstream.upstream
    res = await _run_turn(
        iso_service,
        model_name,
        [{"role": "user", "content": "Wire check"}],
        stream=stream,
    )
    assert res.text.startswith("Answer ")

    req = up.generate_requests[-1]
    assert req["inner"][45] == 1
    assert req["inner"][49] == (40 if expect_40_isolation else None)
    assert req["inner"][68] == (2 if expect_40_isolation else 1)
    assert req["inner"][79] == expected_mode
    assert len(req["model_header"]) == 17
    assert req["model_header"][7] == (1 if expect_40_isolation else 0)
    assert req["model_header"][14] == expected_mode

    if expect_40_isolation:
        assert await up.wait_for_deletes(1) == [req["cid_assigned"]]
        await _wait_tasks_empty(iso_service.client)
    else:
        await asyncio.sleep(0.05)
        assert up.delete_cids == []


def test_constants_and_agpl_headers_and_generation_call_sites():
    assert gw_constants.TEMPORARY_CHAT_FLAG_INDEX == 45
    assert gw_constants.TOOL_FLAG_INDEX == 49
    assert gw_constants.TEMPORARY_MEMORY_FLAG_INDEX == 68
    assert gw_constants.TEMPORARY_MEMORY_FLAG_DEFAULT == 1
    assert gw_constants.TEMPORARY_MEMORY_FLAG_ISOLATED == 2
    assert gw_constants.MODEL_HEADER_TEMPORARY_FLAG_INDEX == 7
    assert gw_constants.MODEL_HEADER_TEMPORARY_FLAG_DEFAULT == 0
    assert gw_constants.MODEL_HEADER_TEMPORARY_FLAG_ISOLATED == 1
    assert gw_constants.TOOL_FLAG_REQUIRING_TEMP_CLEANUP == 40
    assert gw_constants.MODEL_TOOL_FLAGS == {3: 40, 8: 40}

    assert 0 < gemini_client.TEMP_CLEANUP_TIMEOUT_S <= 15.0
    assert 1 <= gemini_client.TEMP_CLEANUP_MAX_TASKS <= 128

    # build_model_header scopes temporary=True -> [7]=1 strictly to field 49=40 models (3, 8);
    # non-40 models (1, 6) and temporary=False always emit [7]=0 without adding slots.
    for mode in (1, 3, 6, 8):
        hdr_default = json.loads(build_model_header("m1", 2, mode)[MODEL_HEADER_KEY])
        hdr_temp = json.loads(build_model_header("m1", 2, mode, temporary=True)[MODEL_HEADER_KEY])
        assert len(hdr_default) == 15 and hdr_default[7] == 0
        assert len(hdr_temp) == 15 and hdr_temp[7] == (1 if mode in (3, 8) else 0)

    # AGPL-3.0 §5(a) modification notices in vendor headers reflect the 2026-12-11 and 2026-12-12 changes.
    for rel in ("vendor/gemini_webapi/constants.py", "vendor/gemini_webapi/client.py"):
        head = "\n".join((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()[:15])
        assert "AGPL-3.0 §5(a)" in head, f"Missing AGPL header in {rel}"
        assert "2026-12-11" in head, f"Missing 2026-12-11 notice in {rel}"
        assert "2026-12-12" in head, f"Missing 2026-12-12 notice in {rel}"
        assert "68" in head or "isolation" in head.lower() or "memory" in head.lower(), f"Missing isolation summary in {rel}"

    # Deterministic static AST anti-regression guard: inner[68] and model_header[7] in
    # GeminiClient._generate must be gated on needs_temp_cleanup (computed after TOOL_FLAG_INDEX),
    # never on bare `temporary`.
    client_tree = ast.parse((REPO_ROOT / "vendor/gemini_webapi/client.py").read_text(encoding="utf-8"))
    gen_fn = next(
        node
        for node in ast.walk(client_tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_generate"
    )
    needs_assign_lines: list[int] = []
    mem_flag_assigns: list[tuple[int, ast.expr]] = []
    hdr_flag_assigns: list[tuple[int, ast.expr]] = []
    for node in ast.walk(gen_fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if isinstance(tgt, ast.Name) and tgt.id == "needs_temp_cleanup" and isinstance(node.value, ast.Call):
                needs_assign_lines.append(node.lineno)
            elif isinstance(tgt, ast.Subscript) and isinstance(tgt.slice, ast.Name):
                if tgt.slice.id == "TEMPORARY_MEMORY_FLAG_INDEX":
                    mem_flag_assigns.append((node.lineno, node.value))
                elif tgt.slice.id == "MODEL_HEADER_TEMPORARY_FLAG_INDEX":
                    hdr_flag_assigns.append((node.lineno, node.value))
    assert len(needs_assign_lines) == 1
    needs_line = needs_assign_lines[0]
    assert len(mem_flag_assigns) == 1
    assert len(hdr_flag_assigns) == 1
    for flag_line, flag_val in (mem_flag_assigns[0], hdr_flag_assigns[0]):
        assert flag_line > needs_line, "Memory/header temp flags must be assigned after needs_temp_cleanup"
        assert isinstance(flag_val, ast.IfExp)
        assert isinstance(flag_val.test, ast.Name) and flag_val.test.id == "needs_temp_cleanup"

    # build_model_header in constants.py must also gate temporary flag on TOOL_FLAG_REQUIRING_TEMP_CLEANUP.
    const_tree = ast.parse((REPO_ROOT / "vendor/gemini_webapi/constants.py").read_text(encoding="utf-8"))
    bmh_fn = next(
        node
        for node in ast.walk(const_tree)
        if isinstance(node, ast.FunctionDef) and node.name == "build_model_header"
    )
    bmh_names = {n.id for n in ast.walk(bmh_fn) if isinstance(n, ast.Name)}
    assert "MODEL_TOOL_FLAGS" in bmh_names and "TOOL_FLAG_REQUIRING_TEMP_CLEANUP" in bmh_names

    client_head = "\n".join(
        (REPO_ROOT / "vendor/gemini_webapi/client.py").read_text(encoding="utf-8").splitlines()[:15]
    )
    assert "GzXR5e" in client_head or "DELETE_CONVERSATION" in client_head

    # Every generate_content / generate_content_stream call in app/generation.py must explicitly pass temporary=True,
    # never pass chat=..., and app/generation.py must never call start_chat(...).
    gen_tree = ast.parse((REPO_ROOT / "app/generation.py").read_text(encoding="utf-8"))
    gen_calls = [
        node
        for node in ast.walk(gen_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("generate_content", "generate_content_stream")
    ]
    assert len(gen_calls) >= 4
    for call in gen_calls:
        temp_kw = next((kw for kw in call.keywords if kw.arg == "temporary"), None)
        assert temp_kw is not None, f"Missing temporary=True at app/generation.py:{call.lineno}"
        assert isinstance(temp_kw.value, ast.Constant) and temp_kw.value.value is True, (
            f"Expected temporary=True at app/generation.py:{call.lineno}"
        )
        assert not any(kw.arg == "chat" for kw in call.keywords), (
            f"Unexpected chat= kwarg at app/generation.py:{call.lineno}"
        )
    start_chat_calls = [
        node
        for node in ast.walk(gen_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "start_chat"
    ]
    assert start_chat_calls == []


# ---- 5. Multi-turn cache isolation (G1) and _recent_chats exclusion (S1) ----


async def _run_turn(
    svc,
    model_name: str,
    messages: list[dict],
    *,
    stream: bool,
    tools: ToolContext | None = None,
    diag: dict | None = None,
):
    bundle = messages_to_prompt(messages)
    t = tools or ToolContext(specs=[], choice=ToolChoice("none", ()))
    if not stream:
        return await run_generation(svc, model_name, bundle, t, diag=diag)
    final_res = None
    async for res, is_final in stream_generation(svc, model_name, bundle, t, [False], diag=diag):
        if is_final:
            final_res = res
    assert final_res is not None
    return final_res


@pytest.mark.parametrize("model_name", ["gemini-4-neon", "gemini-4-carbon"])
@pytest.mark.parametrize("stream", [False, True])
async def test_neon_and_carbon_two_turn_never_reuses_deleted_cid_and_preserves_retry_budget(
    iso_upstream, iso_service, model_name: str, stream: bool
):
    up: _IsolationUpstream = iso_upstream.upstream
    up.scripted_replies = [
        "Noted the secret.",
        "I'm unable to fulfill this request.",
        "SECRET_TURN1_TOKEN recovered",
    ]

    messages1 = [{"role": "user", "content": "Remember SECRET_TURN1_TOKEN"}]
    diag1: dict = {}
    res1 = await _run_turn(iso_service, model_name, messages1, stream=stream, diag=diag1)
    assert res1.text == "Noted the secret."
    cid1 = up.generate_requests[0]["cid_assigned"]
    assert await up.wait_for_deletes(1) == [cid1]
    await _wait_tasks_empty(iso_service.client)

    messages2 = [
        *messages1,
        {"role": "assistant", "content": res1.text},
        {"role": "user", "content": "What was the secret?"},
    ]
    diag2: dict = {}
    res2 = await _run_turn(iso_service, model_name, messages2, stream=stream, diag=diag2)
    assert res2.text == "SECRET_TURN1_TOKEN recovered"

    expected_cids = [r["cid_assigned"] for r in up.generate_requests]
    assert len(expected_cids) == 3
    deleted = await up.wait_for_deletes(3)
    await _wait_tasks_empty(iso_service.client)

    assert sorted(deleted) == sorted(expected_cids)
    assert diag2.get("refusal_retried") is True
    assert diag2.get("refusal_unresolved") is not True
    assert up.generate_requests[1]["req_cid"] == ""
    assert up.generate_requests[1]["req_cid_was_deleted"] is False
    assert "SECRET_TURN1_TOKEN" in up.generate_requests[1]["prompt"]


async def test_carbon_stream_turn2_preserves_extra_used_for_tool_quota_retry(
    iso_upstream, iso_service
):
    up: _IsolationUpstream = iso_upstream.upstream
    up.scripted_replies = [
        "Ready to inspect.",
        "当前会话工具调用额度已用尽，剩余 0 次。",
        '```tool_call\n{"name":"read","arguments":{"path":"a.txt"}}\n```',
    ]
    tools = ToolContext(
        specs=[ToolSpec(name="read", description="Read file", parameters={"type": "object", "properties": {"path": {"type": "string"}}})],
        choice=ToolChoice("auto", ()),
    )

    messages1 = [{"role": "user", "content": "Remember TARGET_FILE_ALPHA"}]
    res1 = await _run_turn(iso_service, "gemini-4-carbon", messages1, stream=True, tools=tools, diag={})
    assert res1.text == "Ready to inspect."
    assert len(await up.wait_for_deletes(1)) == 1

    messages2 = [
        *messages1,
        {"role": "assistant", "content": res1.text},
        {"role": "user", "content": "Read a.txt now."},
    ]
    diag2: dict = {}
    res2 = await _run_turn(iso_service, "gemini-4-carbon", messages2, stream=True, tools=tools, diag=diag2)
    assert len(res2.tool_calls) == 1
    assert res2.tool_calls[0].name == "read"
    assert diag2.get("tool_quota_retried") is True
    assert up.generate_requests[1]["req_cid"] == ""
    assert "TARGET_FILE_ALPHA" in up.generate_requests[1]["prompt"]

    expected_cids = [r["cid_assigned"] for r in up.generate_requests]
    assert len(expected_cids) == 3
    assert sorted(await up.wait_for_deletes(3)) == sorted(expected_cids)
    await _wait_tasks_empty(iso_service.client)


@pytest.mark.parametrize("model_number", [3, 8])
async def test_neon_and_carbon_skip_context_frame_grace_wait(
    iso_upstream, iso_service, model_number: int
):
    up: _IsolationUpstream = iso_upstream.upstream
    up.send_context = False
    up.hold_open = 2.0
    client = iso_service.client
    stream_diag: dict = {}

    started = time.monotonic()
    async for _ in client.generate_content_stream(
        "hello", model=_model(model_number), temporary=True, stream_diag=stream_diag
    ):
        pass
    elapsed = time.monotonic() - started

    assert elapsed < 0.8
    assert stream_diag["stream_exit"] == gemini_client.STREAM_EXIT_TAIL_TIMEOUT
    expected_cid = up.generate_requests[-1]["cid_assigned"]
    assert await up.wait_for_deletes(1) == [expected_cid]
    await _wait_tasks_empty(client)


async def test_temporary_chat_has_no_recent_chats_history_cache(iso_upstream, iso_service):
    up: _IsolationUpstream = iso_upstream.upstream
    up.inline_context_in_answer = True
    client = iso_service.client
    assert not hasattr(client, "_recent_chats")
    assert "_recent_chats" not in gemini_client.GeminiClient.__slots__

    await client.generate_content("temp carbon", model=_model(8), temporary=True)
    await client.generate_content("temp hydrogen", model=_model(1), temporary=True)
    assert await up.wait_for_deletes(1) == [up.generate_requests[0]["cid_assigned"]]
    await _wait_tasks_empty(client)

    await client.generate_content("normal hydrogen", model=_model(1), temporary=False)
    assert not hasattr(client, "_recent_chats")
    assert len(up.delete_cids) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_hydrogen_control_two_turn_stateless_temp_never_deletes_and_sends_full_prompt(
    iso_upstream, iso_service, stream: bool
):
    up: _IsolationUpstream = iso_upstream.upstream
    up.scripted_replies = ["Noted hydrogen.", "Continued cleanly."]

    messages1 = [{"role": "user", "content": "Remember SECRET_HYDROGEN_42"}]
    diag1: dict = {}
    res1 = await _run_turn(iso_service, "gemini-4-hydrogen", messages1, stream=stream, diag=diag1)
    assert res1.text == "Noted hydrogen."
    assert diag1.get("stream_exit") in ("context", "eof", "tail_timeout")

    messages2 = [
        *messages1,
        {"role": "assistant", "content": res1.text},
        {"role": "user", "content": "Second turn question"},
    ]
    diag2: dict = {}
    res2 = await _run_turn(iso_service, "gemini-4-hydrogen", messages2, stream=stream, diag=diag2)
    assert res2.text == "Continued cleanly."

    await asyncio.sleep(0.15)
    assert up.delete_cids == []
    assert up.generate_requests[1]["req_cid"] == ""
    assert "SECRET_HYDROGEN_42" in up.generate_requests[1]["prompt"]
    assert diag2.get("stream_exit") in ("context", "eof", "tail_timeout")
    for req in up.generate_requests:
        assert req["inner"][45] == 1
        assert req["inner"][49] is None
        assert req["inner"][68] == 1
        assert req["model_header"][7] == 0
        assert req["model_header"][14] == 1
