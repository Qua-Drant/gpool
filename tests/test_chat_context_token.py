"""Chat continuation needs the context token frame that trails a completed answer.

A loopback fixture server streams Google-shaped frames with controllable timing: the completed answer first,
then, after a delay, the context token frame. A continuation that carries a stale or missing token is rejected
with a Gemini error code, the way the real service refuses a temporary chat it cannot resume.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import threading
import time
from urllib.parse import parse_qs

import gemini_webapi.client as gemini_client
from gemini_webapi.client import STREAM_EXIT_CONTEXT, STREAM_EXIT_EOF, STREAM_EXIT_TAIL_TIMEOUT
from gemini_webapi.exceptions import APIError
import httpx
import pytest

from app import generation
from app.errors import FAILED, UpstreamError, detached, error_numbers
from app.gemini_service import GeminiService
from app.main import create_app
from test_offline_probe import _make_batchexecute_response

MODEL = "gemini-4-hydrogen"
REJECT_CODE = 9999


def _frame(parts: list) -> str:
    payload = json.dumps(parts)
    return f"{len(payload) + 1}\n{payload}\n"


def _answer_frame(text: str, cid: str) -> str:
    candidate = ["rc_" + cid, [text], None, None, None, None, None, None, [2]]
    inner = [None, [cid, "r_" + cid], None, None, [candidate]]
    return _frame([["wrb.fr", None, json.dumps(inner)]])


def _context_frame(token: str) -> str:
    inner = [None] * 26
    inner[25] = token
    return _frame([["wrb.fr", None, json.dumps(inner)]])


def _error_frame(code: int) -> str:
    return _frame([["wrb.fr", None, None, None, None, [None, None, [[None, [code]]]]]])


class _Upstream:
    """Scripted behaviour shared with the handler threads."""

    def __init__(self) -> None:
        self.context_delay = 0.0  # seconds between the completed answer and the context frame
        self.send_context = True
        self.hold_open = 0.0  # seconds the stream stays open after the last frame
        self.error_code: int | None = None
        self.http_status = 200
        self.reject_continuations = False
        self.issued: dict[str, str] = {}  # cid -> latest context token
        self.requests: list[dict] = []
        self.counter = 0


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # pragma: no cover - suppress test noise
        return

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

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
        if self.path.startswith("/_/BardChatUi/data/batchexecute"):
            self._send(200, _make_batchexecute_response().encode("utf-8"))
            return
        if not self.path.startswith("/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate"):
            self._send(404, b"")
            return

        up: _Upstream = self.server.upstream
        inner = json.loads(json.loads(parse_qs(raw)["f.req"][0])[1])
        metadata = inner[2] or []
        cid = metadata[0] if metadata else ""
        token = metadata[9] if len(metadata) > 9 else None
        up.requests.append({"prompt": inner[0][0], "cid": cid, "token": token, "inner": inner})

        if up.http_status != 200:
            self._send(up.http_status, b"{}")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(b")]}'\n\n")
        if up.error_code is not None:
            self.wfile.write(_error_frame(up.error_code).encode("utf-8"))
        elif cid and (up.reject_continuations or not token or token != up.issued.get(cid)):
            self.wfile.write(_error_frame(REJECT_CODE).encode("utf-8"))
        else:
            up.counter += 1
            cid = cid or f"c{up.counter}"
            self.wfile.write(_answer_frame(f"Answer {up.counter}", cid).encode("utf-8"))
            self.wfile.flush()
            if up.send_context:
                time.sleep(up.context_delay)
                fresh = f"ctx-{up.counter}"
                up.issued[cid] = fresh
                self.wfile.write(_context_frame(fresh).encode("utf-8"))
        self.wfile.flush()
        time.sleep(up.hold_open)


@pytest.fixture()
def upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.upstream = _Upstream()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.fixture(autouse=True)
def _clean_cache():
    generation._CHAT_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()


@pytest.fixture()
async def service(upstream):
    svc = GeminiService(fixture_port=upstream.server_address[1], alias="fixture")
    assert await svc.authorize("fixture_psid", "fixture_ts_initial") == "active"
    try:
        yield svc
    finally:
        await svc.close()


async def _drain(client, chat, prompt: str = "hello") -> float:
    started = time.monotonic()
    async for _ in client.generate_content_stream(prompt, chat=chat, temporary=True):
        pass
    return time.monotonic() - started


# ---- vendored client: how a stream ends ----

async def test_chat_stream_waits_for_a_delayed_context_frame(upstream, service):
    upstream.upstream.context_delay = 0.6  # well past the old 0.15 s idle cut-off
    chat = service.client.start_chat()

    await _drain(service.client, chat)

    assert chat.stream_exit == STREAM_EXIT_CONTEXT
    assert chat.context_received is True
    assert chat.metadata[9] == "ctx-1"


async def test_chat_stream_stops_at_the_context_frame_without_waiting_for_close(upstream, service):
    upstream.upstream.hold_open = 5.0
    chat = service.client.start_chat()

    elapsed = await _drain(service.client, chat)

    assert chat.stream_exit == STREAM_EXIT_CONTEXT
    assert elapsed < 2.0


async def test_chat_stream_gives_up_waiting_after_the_grace_period(upstream, service, monkeypatch):
    monkeypatch.setattr(gemini_client, "CONTEXT_FRAME_GRACE_S", 0.5)
    upstream.upstream.send_context = False
    upstream.upstream.hold_open = 5.0
    chat = service.client.start_chat()

    elapsed = await _drain(service.client, chat)

    assert chat.stream_exit == STREAM_EXIT_TAIL_TIMEOUT
    assert chat.context_received is False
    assert 0.4 <= elapsed < 2.5


def test_context_grace_period_is_bounded():
    assert 3.0 <= gemini_client.CONTEXT_FRAME_GRACE_S <= 5.0


async def test_stream_without_chat_keeps_the_short_idle_exit(upstream, service):
    upstream.upstream.send_context = False
    upstream.upstream.hold_open = 5.0

    elapsed = await _drain(service.client, None)

    assert elapsed < 1.5


async def test_chat_stream_closed_without_context_frame_ends_at_eof(upstream, service):
    upstream.upstream.send_context = False
    chat = service.client.start_chat()

    await _drain(service.client, chat)

    assert chat.stream_exit == STREAM_EXIT_EOF
    assert chat.context_received is False


# ---- vendored client: numeric error details ----

@pytest.mark.parametrize("code", [1013, 4242])
async def test_gemini_error_code_is_kept_as_a_number(upstream, service, code):
    upstream.upstream.error_code = code

    with pytest.raises(APIError) as info:
        await _drain(service.client, service.client.start_chat())

    assert info.value.error_code == code


async def test_http_status_is_kept_as_a_number(upstream, service):
    upstream.upstream.http_status = 500

    with pytest.raises(APIError) as info:
        await _drain(service.client, service.client.start_chat())

    assert info.value.status_code == 500
    assert error_numbers(info.value) == (None, 500)


def test_error_numbers_resolve_through_detached_upstream_errors():
    try:
        try:
            raise APIError("detail that must not be recorded", error_code=1013)
        except Exception:
            raise detached(FAILED) from None
    except UpstreamError as exc:
        assert error_numbers(exc) == (1013, None)
    # The gateway's own status code is not Google's HTTP status.
    assert error_numbers(detached(FAILED)) == (None, None)
    assert error_numbers(ValueError("x")) == (None, None)


# ---- gateway: two-turn continuation through /v1/chat/completions ----

async def _turn(http, headers, messages, *, stream: bool = True) -> str:
    body = {"model": MODEL, "stream": stream, "messages": messages}
    if not stream:
        resp = await http.post("/v1/chat/completions", headers=headers, json=body)
        assert resp.status_code == 200
        return resp.json()["choices"][0]["message"]["content"]
    text = ""
    async with http.stream("POST", "/v1/chat/completions", headers=headers, json=body) as resp:
        assert resp.status_code == 200
        async for line in resp.aiter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            for choice in json.loads(line[6:]).get("choices", []):
                text += (choice.get("delta") or {}).get("content") or ""
    return text


async def _two_turns(service, *, stream: bool = True) -> tuple[list[dict], list[dict]]:
    token = secrets.token_hex(32)
    app = create_app(token=token, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    messages = [{"role": "user", "content": "first question"}]
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        first = await _turn(http, headers, messages, stream=stream)
        messages += [{"role": "assistant", "content": first}, {"role": "user", "content": "second question"}]
        await _turn(http, headers, messages, stream=stream)
        records = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"]
    return records[-2:], messages


@pytest.mark.parametrize("stream", [True, False])
async def test_delayed_context_frame_lets_the_next_turn_continue_the_chat(upstream, service, stream):
    up = upstream.upstream
    up.context_delay = 0.6

    (first, second), _ = await _two_turns(service, stream=stream)

    assert first["stream_exit"] == STREAM_EXIT_CONTEXT
    assert first["context_token"] is True
    assert second["cache_hit"] is True
    assert second["error_type"] == ""
    assert second["delta_error_type"] == ""
    assert second["wire_chars"] == len(up.requests[1]["prompt"])
    # One upstream request per turn; the second one resumes the first chat with its token.
    assert [r["cid"] for r in up.requests] == ["", "c1"]
    assert up.requests[1]["token"] == "ctx-1"
    assert "first question" not in up.requests[1]["prompt"]
    assert "ctx-" not in json.dumps([first, second])


async def test_turn_without_a_context_token_is_not_cached(upstream, service, monkeypatch):
    monkeypatch.setattr(gemini_client, "CONTEXT_FRAME_GRACE_S", 0.3)
    up = upstream.upstream
    up.send_context = False
    up.hold_open = 2.0

    (first, second), _ = await _two_turns(service)

    assert first["stream_exit"] == STREAM_EXIT_TAIL_TIMEOUT
    assert first["context_token"] is False
    # No doomed continuation: the second turn goes straight to a fresh chat with the full prompt.
    assert second["cache_hit"] is False
    assert second["error_type"] == ""
    assert second["delta_wire_chars"] == 0
    assert [r["cid"] for r in up.requests] == ["", ""]
    assert "first question" in up.requests[1]["prompt"]


async def test_rejected_continuation_records_delta_fields_and_falls_back(upstream, service):
    up = upstream.upstream

    token = secrets.token_hex(32)
    app = create_app(token=token, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    messages = [{"role": "user", "content": "first question"}]
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        first = await _turn(http, headers, messages)
        up.reject_continuations = True
        messages += [{"role": "assistant", "content": first}, {"role": "user", "content": "second question"}]
        assert await _turn(http, headers, messages) == "Answer 2"
        record = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]

    assert record["delta_error_type"] == "APIError"
    assert record["delta_error_code"] == REJECT_CODE
    assert record["delta_http_status"] is None
    assert 0 < record["delta_wire_chars"] < record["wire_chars"]
    assert isinstance(record["delta_fail_s"], float)
    assert record["error_type"] == "APIError"
    assert record["error_code"] == REJECT_CODE
    assert record["cache_hit"] is False
    assert record["stream_exit"] == STREAM_EXIT_CONTEXT
    assert record["context_token"] is True
    assert "Unknown API error code" not in json.dumps(record)
    assert [r["cid"] for r in up.requests] == ["", "c1", ""]
