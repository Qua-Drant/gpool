"""Offline tests for zero-disk pure in-memory image input, pruning, cookieless upload, failover, and security guards."""

from __future__ import annotations

import ast
import asyncio
import base64
from dataclasses import FrozenInstanceError
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import parse_qs, urlsplit

import curl_cffi
from curl_cffi.requests.exceptions import Timeout as CurlTimeout
from gemini_webapi import GeminiClient
from gemini_webapi.constants import (
    COOKIE_1PSID,
    COOKIE_1PSIDTS,
    DEFAULT_PUSH_ID,
    GRPC,
    MODEL_HEADER_KEY,
    Endpoint,
    Headers,
)
from gemini_webapi.exceptions import (
    APIError,
    AuthError,
    ServerVerificationRequired,
    TemporarilyBlockedError,
    TimeoutError as GeminiTimeoutError,
)
from gemini_webapi.types import RPCData
from gemini_webapi.utils import local_transport, upload_file, upload_file_bytes
import httpx
import pytest

from app import local_boundary, openai_api, prompt_filter, translation
from app.errors import UpstreamError, classify_upstream
from app.gemini_service import GeminiService, SessionState
from app.generation import ToolContext
from app.main import create_app
from app.pool import AccountPool
from app.tools import ToolChoice
from app.translation import EARLIER_IMAGE_OMITTED, InboundImage, PromptBundle, messages_to_prompt

REPO_ROOT = Path(__file__).resolve().parent.parent

# Minimal valid binary headers for all 4 allowed formats (constructed strictly in memory)
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"png-payload-1"
PNG_BYTES_2 = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"png-payload-2"
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\xff\xd9"
WEBP_BYTES = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00webp-ok!"
GIF87A_BYTES = b"GIF87a\x01\x00\x01\x00\x00\x00\x00;"
GIF89A_BYTES = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"


def _data_uri(data: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _img_block(data: bytes, mime: str = "image/png", *, detail: str | None = None) -> dict:
    payload: dict = {"url": _data_uri(data, mime)}
    if detail is not None:
        payload["detail"] = detail
    return {"type": "image_url", "image_url": payload}


def _frame(parts: list) -> str:
    payload = json.dumps(parts)
    return f"{len(payload) + 1}\n{payload}\n"


def _answer_frame(
    text: str,
    cid: str,
    *,
    with_generated_image: bool = False,
) -> str:
    candidate: list = ["rc_" + cid, [text], None, None, None, None, None, None, [2]]
    if with_generated_image:
        # Field.GENERATED_IMAGES = 7 inside candidate[12] (rich content)
        while len(candidate) <= 12:
            candidate.append(None)
        gen_img_entry = [[None, None, None, [None, None, "gen", "https://example.invalid/gen.png"]], ["img_0"]]
        rich = [None] * 8
        rich[7] = [[gen_img_entry]]
        candidate[12] = rich
    inner = [None, [cid, "r_" + cid], None, None, [candidate]]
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
    part_body[14] = 1000
    part_body[15] = [
        _model_row("m_hydrogen", "hydrogen", "Gemini 4 Hydrogen", 1),
        _model_row("m_neon", "neon", "Gemini 4 Neon", 3),
        _model_row("m_carbon", "carbon", "Gemini 4 Carbon", 8),
    ]
    part_body[16] = [8]
    part_body[17] = []
    envelope = [["wrb.fr", GRPC.GET_USER_STATUS, json.dumps(part_body)]]
    return ")]}'\n\n" + json.dumps(envelope)


class _ImageUpstreamState:
    def __init__(self, *, tag: str = "main", push_id: str | None = "feeds/test_push_id") -> None:
        self.tag = tag
        self.push_id = push_id
        self.lock = threading.Lock()
        self.uploads: list[dict] = []
        self.generates: list[dict] = []
        self.delete_cids: list[str] = []
        self.upload_counter = 0
        self.gen_counter = 0

        # Scriptable upload/generate behaviors
        self.upload_http_status: int = 200
        self.upload_empty_body: bool = False
        self.upload_response_content_type: str = "text/plain; charset=utf-8"
        self.upload_response_body: bytes | None = None
        self.upload_delay_s: float = 0.0
        self.upload_set_cookie: str | None = "upload_probe=should_be_discarded; Path=/"
        self.generate_http_status: int = 200
        self.generate_error_code: int | None = None
        self.generate_reply_text: str = f"Image reply from {tag}"
        self.emit_generated_image: bool = False

    async def wait_for_deletes(self, expected: int, timeout: float = 3.0) -> list[str]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if len(self.delete_cids) >= expected:
                    return list(self.delete_cids)
            await asyncio.sleep(0.01)
        with self.lock:
            return list(self.delete_cids)


class _ImageFixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # pragma: no cover
        return

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str = "application/json; charset=utf-8",
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self):
        up: _ImageUpstreamState = self.server.upstream
        if self.path == "/app":
            wiz = {
                "SNlM0e": f"token_{up.tag}",
                "cfb2h": f"bl_{up.tag}",
                "FdrFJe": f"sid_{up.tag}",
            }
            if up.push_id is not None:
                wiz["qKIAYe"] = up.push_id
            html = f"<html><script>window.WIZ_global_data={json.dumps(wiz)};</script></html>"
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            return
        self._send(404, b"")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        raw_bytes = self.rfile.read(length) if length > 0 else b""
        parsed_url = urlsplit(self.path)
        query = parse_qs(parsed_url.query)
        up: _ImageUpstreamState = self.server.upstream

        if parsed_url.path == "/upload":
            hdrs_lower = {k.lower(): v for k, v in self.headers.items()}
            with up.lock:
                up.upload_counter += 1
                handle = f"/contrib_service/{up.tag}/handle_{up.upload_counter}"
                status = up.upload_http_status
                empty_body = up.upload_empty_body
                resp_ct = up.upload_response_content_type
                resp_body = up.upload_response_body
                delay_s = up.upload_delay_s
                set_cookie = up.upload_set_cookie
                up.uploads.append(
                    {
                        "path": parsed_url.path,
                        "headers": hdrs_lower,
                        "cookie": self.headers.get("Cookie"),
                        "cookies_all": self.headers.get_all("Cookie") or [],
                        "x_tenant_id": self.headers.get("X-Tenant-Id"),
                        "push_id": self.headers.get("Push-ID"),
                        "content_type": self.headers.get("Content-Type") or "",
                        "raw_body": raw_bytes,
                        "handle": handle,
                    }
                )
            if delay_s > 0:
                time.sleep(delay_s)
            extra = {"Set-Cookie": set_cookie} if set_cookie else None
            if status != 200:
                err_body = b"upload error" if resp_body is None else resp_body
                self._send(status, err_body, resp_ct, extra_headers=extra)
                return
            if resp_body is not None:
                body = resp_body
            else:
                body = b"" if empty_body else handle.encode("utf-8")
            self._send(200, body, resp_ct, extra_headers=extra)
            return

        raw_text = raw_bytes.decode("utf-8")
        if parsed_url.path == "/_/BardChatUi/data/batchexecute":
            rpcids = (query.get("rpcids") or [""])[0]
            form = parse_qs(raw_text)
            freq_raw = (form.get("f.req") or [""])[0]
            rpcs = json.loads(freq_raw)[0] if freq_raw else []
            if rpcids == GRPC.GET_USER_STATUS:
                self._send(200, _make_user_status_response().encode("utf-8"))
                return
            if GRPC.DELETE_CONVERSATION in rpcids.split(","):
                deleted_now: list[str] = []
                for rpc in rpcs:
                    if isinstance(rpc, list) and len(rpc) >= 2 and rpc[0] == GRPC.DELETE_CONVERSATION:
                        payload = json.loads(rpc[1])
                        if isinstance(payload, list) and payload:
                            deleted_now.append(str(payload[0]))
                with up.lock:
                    up.delete_cids.extend(deleted_now)
                envelope = [["wrb.fr", GRPC.DELETE_CONVERSATION, "null"]]
                self._send(200, (")]}'\n\n" + json.dumps(envelope)).encode("utf-8"))
                return
            self._send(200, b")]}'\n\n[]")
            return

        if parsed_url.path == "/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate":
            form = parse_qs(raw_text)
            inner = json.loads(json.loads(form["f.req"][0])[1])
            raw_model_header = self.headers.get(MODEL_HEADER_KEY)
            parsed_model_header = json.loads(raw_model_header) if raw_model_header else None
            with up.lock:
                up.gen_counter += 1
                cid = f"c_{up.tag}_{up.gen_counter}"
                status = up.generate_http_status
                err_code = up.generate_error_code
                reply_text = up.generate_reply_text
                emit_gen_img = up.emit_generated_image
                up.generates.append(
                    {
                        "cid": cid,
                        "cookie": self.headers.get("Cookie"),
                        "cookies_all": self.headers.get_all("Cookie") or [],
                        "prompt": inner[0][0],
                        "req_file_data": inner[0][3],
                        "inner": inner,
                        "model_header": parsed_model_header,
                    }
                )
            if status != 200:
                self._send(status, b"{}")
                return
            if err_code is not None:
                body = (")]}'\n\n" + _error_frame(err_code)).encode("utf-8")
                self._send(200, body)
                return
            body = (")]}'\n\n" + _answer_frame(reply_text, cid, with_generated_image=emit_gen_img)).encode("utf-8")
            self._send(200, body)
            return

        self._send(404, b"")


def _start_fixture_server(*, tag: str = "main", push_id: str | None = "feeds/test_push_id"):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ImageFixtureHandler)
    server.daemon_threads = True
    server.upstream = _ImageUpstreamState(tag=tag, push_id=push_id)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop_fixture_server(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)


@pytest.fixture()
def image_upstream():
    server, thread = _start_fixture_server(tag="main", push_id="feeds/custom_push_main")
    try:
        yield server
    finally:
        _stop_fixture_server(server, thread)


@pytest.fixture()
async def gateway_client(image_upstream):
    port = image_upstream.server_address[1]
    token = secrets.token_hex(32)
    service = GeminiService(fixture_port=port, alias="main")
    status = await service.authorize(
        "fixture_psid_secret",
        "fixture_ts_secret",
        extra_cookies={"OSID": "fixture_osid_secret", "__Secure-OSID": "fixture_sec_osid_secret"},
    )
    assert status == "active"
    app = create_app(token=token, fixture_port=port, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {
        "Host": "127.0.0.1:48963",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
            yield http, headers, service, image_upstream.upstream
    finally:
        await service.close()


# ---- 1. Inbound boundary & negative validation tests ----


def test_inbound_image_immutable_and_magic_bytes_for_all_four_formats():
    assert local_boundary.MAX_BODY == 24 * 1024 * 1024
    assert local_boundary.MAX_IMAGE_BYTES == 8 * 1024 * 1024
    assert local_boundary.MAX_IMAGES_PER_REQUEST == 4

    for raw, mime in (
        (PNG_BYTES, "image/png"),
        (JPEG_BYTES, "image/jpeg"),
        (WEBP_BYTES, "image/webp"),
        (GIF87A_BYTES, "image/gif"),
        (GIF89A_BYTES, "image/gif"),
    ):
        img = local_boundary.parse_image_data_url(_data_uri(raw, mime))
        assert img.data == raw
        assert img.mime_type == mime
        assert img.sha256 == hashlib.sha256(raw).hexdigest()
        assert "png-payload" not in repr(img)
        with pytest.raises(FrozenInstanceError):
            img.data = b"mutated"  # type: ignore[misc]

    # Case-insensitive data URI prefix and MIME type are normalized to lowercase.
    upper_uri = f"DATA:IMAGE/PNG;BASE64,{base64.b64encode(PNG_BYTES).decode('ascii')}"
    img_upper = local_boundary.parse_image_data_url(upper_uri)
    assert img_upper.mime_type == "image/png"
    assert img_upper.data == PNG_BYTES


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "http://example.com/a.png",
        "https://example.com/a.png",
        "file:///C:/secret.png",
        "C:\\Windows\\win.ini",
        "/etc/passwd",
        "data:image/png,raw-not-base64",
        "data:image/png;base64,",
        "data:image/png;base64,!!!not-base64!!!",
        "data:image/png;base64,YWJj",  # valid b64 ("abc"), forged magic bytes
        "data:image/svg+xml;base64," + base64.b64encode(b"<svg></svg>").decode("ascii"),
        "data:image/bmp;base64," + base64.b64encode(b"BM12345678").decode("ascii"),
        "data:image/jpg;base64," + base64.b64encode(JPEG_BYTES).decode("ascii"),
        "data:text/plain;base64," + base64.b64encode(b"hello").decode("ascii"),
        "data:image/jpeg;base64," + base64.b64encode(PNG_BYTES).decode("ascii"),  # PNG disguised as JPEG
        "data:image/png;base64," + base64.b64encode(JPEG_BYTES).decode("ascii"),  # JPEG disguised as PNG
        "data:image/webp;base64," + base64.b64encode(b"RIFF\x00\x00\x00\x00AVI 1234").decode("ascii"),
        "data:image/gif;base64," + base64.b64encode(b"GIF99a1234").decode("ascii"),
        "data:image/png;base64," + base64.b64encode(b"\x89PNG").decode("ascii"),  # truncated magic
    ],
)
async def test_rejects_disallowed_urls_mimes_and_forged_magic_bytes(gateway_client, bad_url: str):
    http, headers, _, up = gateway_client
    resp = await http.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "gemini-4-hydrogen",
            "stream": False,
            "messages": [
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": bad_url}}]},
            ],
        },
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_request"
    assert up.uploads == []
    assert up.generates == []


@pytest.mark.parametrize("role", ["system", "developer", "assistant", "tool"])
async def test_rejects_image_url_for_non_user_roles(gateway_client, role: str):
    http, headers, _, up = gateway_client
    msg: dict = {"role": role, "content": [_img_block(PNG_BYTES, "image/png")]}
    if role == "tool":
        msg["tool_call_id"] = "call_1"
    resp = await http.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "gemini-4-hydrogen",
            "stream": False,
            "messages": [msg, {"role": "user", "content": "hi"}],
        },
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_request"
    assert up.uploads == []


async def test_rejects_oversized_single_image_more_than_4_images_and_body_over_24mib(gateway_client):
    http, headers, _, up = gateway_client

    # 1. Single image > 8 MiB -> 400 (exact 8 MiB is accepted at validation layer)
    exact_8m = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (8 * 1024 * 1024 - 8))
    parsed_exact = local_boundary.parse_image_data_url(_data_uri(exact_8m, "image/png"))
    assert len(parsed_exact.data) == 8 * 1024 * 1024

    over_8m = exact_8m + b"\x01"
    resp_over_8m = await http.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "gemini-4-hydrogen",
            "stream": False,
            "messages": [{"role": "user", "content": [_img_block(over_8m, "image/png")]}],
        },
    )
    assert resp_over_8m.status_code == 400
    assert "8 MiB" in resp_over_8m.json()["error"]["message"]

    # 2. 5 images in the retained user turn -> 400
    resp_5_imgs = await http.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "gemini-4-hydrogen",
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": [_img_block(PNG_BYTES, "image/png") for _ in range(5)],
                }
            ],
        },
    )
    assert resp_5_imgs.status_code == 400
    assert "4" in resp_5_imgs.json()["error"]["message"]

    # 3. Total HTTP request body > 24 MiB -> 413 body_too_large
    oversized_body = b'{"model":"gemini-4-hydrogen","messages":[{"role":"user","content":"' + (
        b"a" * (24 * 1024 * 1024)
    ) + b'"}]}'
    assert len(oversized_body) > local_boundary.MAX_BODY
    resp_413 = await http.post("/v1/chat/completions", headers=headers, content=oversized_body)
    assert resp_413.status_code == 413
    assert resp_413.json()["error"]["code"] == "body_too_large"
    assert up.uploads == []


# ---- 2. Multi-turn pruning, OpenCode synthetic read turn, LRU safety, prompt filter, tokens ----


def test_multi_turn_pruning_keeps_only_last_image_user_turn_and_omits_earlier():
    img1 = local_boundary.parse_image_data_url(_data_uri(PNG_BYTES, "image/png"))
    img2 = local_boundary.parse_image_data_url(_data_uri(JPEG_BYTES, "image/jpeg"))
    img3 = local_boundary.parse_image_data_url(_data_uri(WEBP_BYTES, "image/webp"))

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Turn 1 caption"},
                {"type": "image", "image": img1},
                {"type": "image", "image": img2},
            ],
        },
        {"role": "assistant", "content": "Analyzed turn 1."},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Turn 3 latest"},
                {"type": "image", "image": img3},
            ],
        },
    ]
    bundle = messages_to_prompt(messages)
    assert bundle.images == (img3,)
    assert bundle.prompt.count(EARLIER_IMAGE_OMITTED) == 2
    assert "Turn 1 caption" in bundle.prompt
    assert "Turn 3 latest" in bundle.prompt


def test_opencode_read_tool_synthetic_user_image_replaces_earlier_user_images():
    img_old = local_boundary.parse_image_data_url(_data_uri(PNG_BYTES, "image/png"))
    img_read = local_boundary.parse_image_data_url(_data_uri(GIF89A_BYTES, "image/gif"))
    messages = [
        {
            "role": "user",
            "content": [{"type": "text", "text": "Old screenshot"}, {"type": "image", "image": img_old}],
        },
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_read", "type": "function", "function": {"name": "read", "arguments": '{"path":"a.gif"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_read", "content": "Image read successfully"},
        {
            "role": "user",
            "content": [{"type": "text", "text": "Read tool image"}, {"type": "image", "image": img_read}],
        },
    ]
    bundle = messages_to_prompt(messages)
    assert bundle.images == (img_read,)
    assert EARLIER_IMAGE_OMITTED in bundle.prompt
    assert "Read tool image" in bundle.prompt


def test_lru_cache_bypassed_for_image_turns_and_prompt_filter_applies_only_to_text(monkeypatch, tmp_path: Path):
    plugin = tmp_path / "img_filter.py"
    plugin.write_text(
        "def filter_message(text, *, role, view):\n"
        "    return text.replace('SECRET_TAG', '<redacted>')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(prompt_filter.ENV_VAR, str(plugin))
    monkeypatch.setattr(prompt_filter, "_loaded", None)
    monkeypatch.setattr(prompt_filter, "_resolved_cache", None)
    translation._clean_user_text_cached.cache_clear()
    translation._clean_system_chunk_cached.cache_clear()

    img_a = local_boundary.parse_image_data_url(_data_uri(PNG_BYTES, "image/png"))
    img_b = local_boundary.parse_image_data_url(_data_uri(PNG_BYTES_2, "image/png"))

    for idx, img in enumerate((img_a, img_b)):
        bundle = messages_to_prompt(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"Check SECRET_TAG #{idx}"},
                        {"type": "image", "image": img},
                    ],
                }
            ]
        )
        assert "<redacted>" in bundle.prompt
        assert "SECRET_TAG" not in bundle.prompt
        assert bundle.images == (img,)

    # Image-bearing user turns never populate or bloat _clean_user_text_cached.
    assert translation._clean_user_text_cached.cache_info().currsize == 0


def test_estimate_tokens_adds_300_per_retained_image_only():
    base = openai_api.estimate_tokens("hello world")
    assert openai_api.estimate_tokens("hello world", image_count=1) == base + 300
    assert openai_api.estimate_tokens("hello world", image_count=3) == base + 900
    assert openai_api.estimate_tokens("", image_count=2) == 600

    img = local_boundary.parse_image_data_url(_data_uri(PNG_BYTES, "image/png"))
    tools = ToolContext(specs=[], choice=ToolChoice("none", ()))
    b0 = PromptBundle(prompt="hello world")
    b2 = PromptBundle(prompt="hello world", images=(img, img))
    assert openai_api._estimate_prompt_tokens(b2, tools) == openai_api._estimate_prompt_tokens(b0, tools) + 600


def test_followup_text_only_turn_retains_last_image_turn_and_bypasses_local_title():
    img1 = local_boundary.parse_image_data_url(_data_uri(PNG_BYTES, "image/png"))
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "Here is diagram"}, {"type": "image", "image": img1}]},
        {"role": "assistant", "content": "Got it."},
        {"role": "user", "content": "What color is the top arrow?"},
    ]
    bundle = messages_to_prompt(messages)
    assert bundle.images == (img1,)
    assert EARLIER_IMAGE_OMITTED not in bundle.prompt

    title_msgs_with_img = [
        {"role": "system", "content": "You name conversations so the user can find them later."},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Reply with only the title:\n<message>Analyze screenshot</message>"},
                {"type": "image", "image": img1},
            ],
        },
    ]
    assert openai_api._try_local_title(title_msgs_with_img, tools_active=False) is None


async def test_exact_4_images_boundary_succeeds_end_to_end(gateway_client):
    http, headers, _, up = gateway_client
    resp = await http.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "gemini-4-hydrogen",
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Compare all four"},
                        _img_block(PNG_BYTES, "image/png"),
                        _img_block(JPEG_BYTES, "image/jpeg"),
                        _img_block(WEBP_BYTES, "image/webp"),
                        _img_block(GIF89A_BYTES, "image/gif"),
                    ],
                }
            ],
        },
    )
    assert resp.status_code == 200
    assert len(up.uploads) == 4
    assert all(rec["cookie"] is None for rec in up.uploads)
    assert up.generates[0]["req_file_data"] == [
        [[up.uploads[0]["handle"]], "image_1.png"],
        [[up.uploads[1]["handle"]], "image_2.jpg"],
        [[up.uploads[2]["handle"]], "image_3.webp"],
        [[up.uploads[3]["handle"]], "image_4.gif"],
    ]
    expected_pt = openai_api.estimate_tokens(up.generates[0]["prompt"], image_count=4)
    assert resp.json()["usage"]["prompt_tokens"] == expected_pt


# ---- 3. Full loopback fixture_port E2E: cookieless upload, req_file_data, stream & non-stream ----


@pytest.mark.parametrize("stream", [False, True])
async def test_fixture_port_e2e_cookieless_upload_req_file_data_and_token_usage(
    gateway_client, monkeypatch, stream: bool
):
    http, headers, service, up = gateway_client

    # Inject extra non-google / loopback cookies on the transport jar to verify complete cookie isolation on /upload.
    transport = service.client.client
    transport.cookies.set("hostless_secret", "never_send_to_upload", domain="", secure=False)
    transport.cookies.set("loopback_secret", "never_send_to_upload_2", domain="127.0.0.1", secure=False)

    created_mimes: list[curl_cffi.CurlMime] = []
    orig_init = curl_cffi.CurlMime.__init__

    def _spy_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        created_mimes.append(self)

    monkeypatch.setattr(curl_cffi.CurlMime, "__init__", _spy_init)

    # Multi-turn request: turn 1 has 3 images (pruned), turn 3 has 2 images (uploaded, total across turns = 5 > 4).
    payload = {
        "model": "gemini-4-hydrogen",
        "stream": stream,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Old turn with 3 images"},
                    _img_block(PNG_BYTES, "image/png"),
                    _img_block(PNG_BYTES_2, "image/png"),
                    _img_block(GIF87A_BYTES, "image/gif"),
                ],
            },
            {"role": "assistant", "content": "Noted."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe these two new images"},
                    _img_block(JPEG_BYTES, "image/jpeg", detail="high"),
                    _img_block(WEBP_BYTES, "image/webp"),
                ],
            },
        ],
    }

    if not stream:
        resp = await http.post("/v1/chat/completions", headers=headers, json=payload)
        assert resp.status_code == 200
        body = resp.json()
        assert body["choices"][0]["message"]["content"] == "Image reply from main"
        usage = body["usage"]
    else:
        async with http.stream("POST", "/v1/chat/completions", headers=headers, json=payload) as resp:
            assert resp.status_code == 200
            raw_sse = (await resp.aread()).decode("utf-8")
        assert "Image reply from main" in raw_sse
        assert "data: [DONE]" in raw_sse
        usage = None
        for line in raw_sse.splitlines():
            if line.startswith("data: ") and line != "data: [DONE]":
                chunk = json.loads(line[6:])
                if "usage" in chunk:
                    usage = chunk["usage"]
        assert usage is not None

    # Only the 2 images from the latest image-bearing user turn were uploaded, and each CurlMime was closed explicitly.
    assert len(up.uploads) == 2
    assert len(created_mimes) == 2
    assert all(m._form == curl_cffi.ffi.NULL for m in created_mimes)

    for idx, (rec, expected_bytes, expected_mime, expected_name) in enumerate(
        zip(
            up.uploads,
            (JPEG_BYTES, WEBP_BYTES),
            ("image/jpeg", "image/webp"),
            ("image_1.jpg", "image_2.webp"),
        )
    ):
        # Zero account cookie leakage on Endpoint.UPLOAD!
        assert rec["cookie"] is None, f"Leaked Cookie header on upload #{idx}: {rec['cookie']!r}"
        assert rec["cookies_all"] == [], f"Leaked Cookie headers on upload #{idx}: {rec['cookies_all']!r}"
        assert "cookie" not in rec["headers"]
        assert rec["x_tenant_id"] == "bard-storage"
        assert rec["push_id"] == "feeds/custom_push_main"
        assert rec["content_type"].lower().startswith("multipart/form-data;")
        assert expected_bytes in rec["raw_body"]
        assert f'filename="{expected_name}"'.encode("ascii") in rec["raw_body"]
        assert expected_mime.encode("ascii") in rec["raw_body"]

    # Response Set-Cookie from /upload was discarded; cookieless upload session remains empty.
    assert transport._upload_session is not None
    assert len(transport._upload_session.cookies) == 0

    # StreamGenerate carries exact req_file_data [[[uri], filename], ...] and pruned prompt text.
    assert len(up.generates) == 1
    gen_req = up.generates[0]
    assert any(COOKIE_1PSID in c for c in gen_req["cookies_all"])
    assert gen_req["req_file_data"] == [
        [[up.uploads[0]["handle"]], "image_1.jpg"],
        [[up.uploads[1]["handle"]], "image_2.webp"],
    ]
    assert gen_req["prompt"].count(EARLIER_IMAGE_OMITTED) == 3
    assert "Describe these two new images" in gen_req["prompt"]

    # Usage prompt_tokens includes +300 per retained image (2 * 300 = 600).
    expected_prompt_tokens = openai_api.estimate_tokens(gen_req["prompt"], image_count=2)
    assert usage["prompt_tokens"] == expected_prompt_tokens
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]


async def test_upload_strips_explicit_cookie_header_uses_default_push_id_and_closes_mime_on_error(monkeypatch):
    server, thread = _start_fixture_server(tag="nopush", push_id=None)
    port = server.server_address[1]
    up: _ImageUpstreamState = server.upstream
    transport = local_transport.SessionTransport(fixture_port=port)
    transport.cookies.set(COOKIE_1PSID, "psid_val", domain=".google.com", secure=True)
    transport.cookies.set(COOKIE_1PSIDTS, "ts_val", domain=".google.com", secure=True)

    created_mimes: list[curl_cffi.CurlMime] = []
    orig_init = curl_cffi.CurlMime.__init__

    def _spy_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        created_mimes.append(self)

    monkeypatch.setattr(curl_cffi.CurlMime, "__init__", _spy_init)

    try:
        # Allowed endpoints check
        assert local_transport._ALLOWED[Endpoint.UPLOAD] == "POST"
        with pytest.raises(PermissionError):
            await transport.request("GET", Endpoint.UPLOAD)

        # Even if a caller injects a Cookie header on Endpoint.UPLOAD, SessionTransport strips it.
        mime = curl_cffi.CurlMime()
        try:
            mime.addpart(name="file", content_type="image/png", filename="strip.png", data=PNG_BYTES)
            resp = await transport.post(
                Endpoint.UPLOAD,
                headers={**Headers.UPLOAD.value, "Push-ID": DEFAULT_PUSH_ID, "Cookie": f"{COOKIE_1PSID}=leaked"},
                multipart=mime,
            )
            assert resp.status_code == 200
        finally:
            mime.close()
        assert up.uploads[-1]["cookie"] is None
        assert "cookie" not in up.uploads[-1]["headers"]

        # Blank push_id falls back to DEFAULT_PUSH_ID.
        handle = await upload_file_bytes(
            PNG_BYTES,
            "image/png",
            "fallback.png",
            transport=transport,
            push_id="",
        )
        assert handle == up.uploads[-1]["handle"]
        assert up.uploads[-1]["push_id"] == DEFAULT_PUSH_ID

        # Error paths still close CurlMime and raise appropriate exceptions.
        up.upload_empty_body = True
        with pytest.raises(APIError):
            await upload_file_bytes(PNG_BYTES, "image/png", "empty.png", transport=transport, push_id="feeds/p")
        up.upload_empty_body = False

        up.upload_http_status = 429
        with pytest.raises(TemporarilyBlockedError):
            await upload_file_bytes(PNG_BYTES, "image/png", "rate.png", transport=transport, push_id="feeds/p")

        up.upload_http_status = 403
        with pytest.raises(APIError) as exc_403:
            await upload_file_bytes(PNG_BYTES, "image/png", "deny.png", transport=transport, push_id="feeds/p")
        assert exc_403.value.status_code == 403
        assert not isinstance(exc_403.value, (ServerVerificationRequired, AuthError))

        up.upload_http_status = 500
        with pytest.raises(APIError):
            await upload_file_bytes(PNG_BYTES, "image/png", "err.png", transport=transport, push_id="feeds/p")

        # 1 manual + 5 upload_file_bytes calls = 6 CurlMime handles explicitly freed (while still strongly referenced)
        assert len(created_mimes) == 6
        assert all(m._form == curl_cffi.ffi.NULL for m in created_mimes)
    finally:
        await transport.close()
        assert transport._upload_session is None
        _stop_fixture_server(server, thread)


async def test_unauthenticated_transport_rejects_upload():
    transport = local_transport.SessionTransport(fixture_port=19999)
    try:
        with pytest.raises(AuthError):
            await upload_file_bytes(PNG_BYTES, "image/png", "a.png", transport=transport, push_id="feeds/p")
    finally:
        await transport.close()


@pytest.mark.parametrize("stream", [False, True])
async def test_upload_accepts_plain_text_handle_under_text_html_content_type(gateway_client, stream: bool):
    http, headers, _, up = gateway_client
    expected_handle = "/contrib_service/ttl_1d/synthetic_upload_handle_0001"
    up.upload_response_content_type = "text/html; charset=UTF-8"
    up.upload_response_body = (expected_handle + "\n").encode("utf-8")

    payload = {
        "model": "gemini-4-neon",
        "stream": stream,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Read the number in this PNG"},
                    _img_block(PNG_BYTES, "image/png"),
                ],
            }
        ],
    }
    if not stream:
        resp = await http.post("/v1/chat/completions", headers=headers, json=payload)
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == "Image reply from main"
    else:
        async with http.stream("POST", "/v1/chat/completions", headers=headers, json=payload) as resp:
            assert resp.status_code == 200
            raw_sse = (await resp.aread()).decode("utf-8")
        assert "Image reply from main" in raw_sse
        assert "data: [DONE]" in raw_sse

    assert len(up.uploads) == 1
    assert up.uploads[0]["cookie"] is None
    assert len(up.generates) == 1
    assert up.generates[0]["req_file_data"] == [[[expected_handle], "image_1.png"]]


async def test_upload_rejects_html_verification_invalid_handles_and_non_200_with_api_error(monkeypatch):
    server, thread = _start_fixture_server(tag="validate", push_id="feeds/val")
    port = server.server_address[1]
    up: _ImageUpstreamState = server.upstream
    transport = local_transport.SessionTransport(fixture_port=port)
    transport.cookies.set(COOKIE_1PSID, "psid_val", domain=".google.com", secure=True)

    created_mimes: list[curl_cffi.CurlMime] = []
    orig_init = curl_cffi.CurlMime.__init__

    def _spy_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        created_mimes.append(self)

    monkeypatch.setattr(curl_cffi.CurlMime, "__init__", _spy_init)

    try:
        # 1. HTTP 200 + text/html; charset=UTF-8 with valid plain-text handle succeeds.
        up.upload_http_status = 200
        up.upload_response_content_type = "text/html; charset=UTF-8"
        up.upload_response_body = b"  /contrib_service/ttl_1d/plain_handle_ok\r\n"
        handle = await upload_file_bytes(PNG_BYTES, "image/png", "ok.png", transport=transport, push_id="feeds/val")
        assert handle == "/contrib_service/ttl_1d/plain_handle_ok"

        # 2. HTTP 200 + HTML / verification / malformed handle bodies raise APIError(status_code=200).
        bad_200_bodies = (
            b"<!DOCTYPE html><html><body>Sign in</body></html>",
            b"<html><head><title>Before you continue</title></head><body>ok</body></html>",
            b'  <form action="https://accounts.google.com/signin"></form>',
            b"/sorry/index?continue=https://gemini.google.com",
            b"https://accounts.google.com/signin/v2/challenge/pwd",
            b"<div>unexpected markup</div>",
            b"/contrib_service/line1\n/contrib_service/line2",
            b"/contrib_service/line1\r/contrib_service/line2",
            b"/contrib_service/bad\x00handle",
            b"   \r\n\t  ",
        )
        for bad_body in bad_200_bodies:
            up.upload_http_status = 200
            up.upload_response_content_type = "text/html; charset=UTF-8"
            up.upload_response_body = bad_body
            with pytest.raises(APIError) as exc_info:
                await upload_file_bytes(PNG_BYTES, "image/png", "bad.png", transport=transport, push_id="feeds/val")
            assert exc_info.value.status_code == 200
            assert not isinstance(exc_info.value, (ServerVerificationRequired, AuthError))

        # 3. Non-200 statuses (other than 429) raise APIError(status_code=status), never ServerVerificationRequired/AuthError.
        for bad_status in (204, 302, 401, 403, 500, 503):
            up.upload_http_status = bad_status
            up.upload_response_content_type = "text/html; charset=UTF-8"
            up.upload_response_body = b"" if bad_status == 204 else b"<html><body>Denied</body></html>"
            with pytest.raises(APIError) as exc_info:
                await upload_file_bytes(PNG_BYTES, "image/png", "status.png", transport=transport, push_id="feeds/val")
            assert exc_info.value.status_code == bad_status
            assert not isinstance(exc_info.value, (ServerVerificationRequired, AuthError))

        # 4. HTTP 429 still raises TemporarilyBlockedError.
        up.upload_http_status = 429
        up.upload_response_body = b"Too Many Requests"
        with pytest.raises(TemporarilyBlockedError):
            await upload_file_bytes(PNG_BYTES, "image/png", "rate.png", transport=transport, push_id="feeds/val")

        expected_calls = 1 + len(bad_200_bodies) + 6 + 1
        assert len(created_mimes) == expected_calls
        assert all(m._form == curl_cffi.ffi.NULL for m in created_mimes)
    finally:
        await transport.close()
        _stop_fixture_server(server, thread)


async def test_upload_api_error_maps_to_upstream_error_and_preserves_active_production_session():
    for status in (200, 302, 401, 403, 500):
        err = classify_upstream(APIError(f"upload failed {status}", status_code=status))
        assert err.code == "upstream_error"
        assert err.status_code == 502

    # Production mode (fixture_port is None): upload APIError is transient and must NOT trip SessionState.ACTIVE.
    prod_svc = GeminiService(fixture_port=None, alias="prod-upload")
    dummy_client = GeminiClient("psid_prod", "ts_prod")
    prod_svc.client = dummy_client
    prod_svc.state = SessionState.ACTIVE
    for status in (403, 200):
        with pytest.raises(UpstreamError) as exc_info:
            async with prod_svc.operation(generate=True):
                raise APIError("Image upload failed.", status_code=status)
        assert exc_info.value.code == "upstream_error"
        assert exc_info.value.status_code == 502
        assert prod_svc.state is SessionState.ACTIVE
        assert prod_svc.client is dummy_client

    # Existing fixture_port contract in _is_transient_fault remains intact (only model_unavailable is transient).
    fixture_svc = GeminiService(fixture_port=19999, alias="fixture-contract")
    upload_exc = APIError("Image upload failed.", status_code=403)
    upload_err = classify_upstream(upload_exc)
    assert prod_svc._is_transient_fault(upload_exc, upload_err) is True
    assert fixture_svc._is_transient_fault(upload_exc, upload_err) is False


async def test_s1_curl_cffi_timeout_maps_to_gemini_timeout_error(monkeypatch):
    # 1. Real loopback slow /upload triggers curl_cffi Timeout -> GeminiTimeoutError and frees CurlMime.
    server, thread = _start_fixture_server(tag="slow", push_id="feeds/slow")
    port = server.server_address[1]
    up: _ImageUpstreamState = server.upstream
    up.upload_delay_s = 0.5
    transport = local_transport.SessionTransport(fixture_port=port)
    transport.timeout = 0.1
    transport.cookies.set(COOKIE_1PSID, "psid_val", domain=".google.com", secure=True)

    created_mimes: list[curl_cffi.CurlMime] = []
    orig_init = curl_cffi.CurlMime.__init__

    def _spy_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        created_mimes.append(self)

    monkeypatch.setattr(curl_cffi.CurlMime, "__init__", _spy_init)
    try:
        with pytest.raises(GeminiTimeoutError) as exc_info:
            await upload_file_bytes(PNG_BYTES, "image/png", "slow.png", transport=transport, push_id="feeds/slow")
        assert classify_upstream(exc_info.value).code == "upstream_timeout"
        assert len(created_mimes) == 1
        assert created_mimes[0]._form == curl_cffi.ffi.NULL
    finally:
        await transport.close()
        _stop_fixture_server(server, thread)

    # 2. GeminiClient._generate and _batch_execute catch base curl_cffi Timeout (not only ReadTimeout).
    client = GeminiClient("psid_timeout", "ts_timeout")
    client._running = True
    client.access_token = "tok"

    class _TimeoutTransport:
        def stream(self, *args, **kwargs):
            raise CurlTimeout("operation timed out")

        async def post(self, *args, **kwargs):
            raise CurlTimeout("operation timed out")

    client.client = _TimeoutTransport()  # type: ignore[assignment]
    with pytest.raises(GeminiTimeoutError):
        await client.generate_content("hello")
    with pytest.raises(GeminiTimeoutError):
        await client._batch_execute([RPCData(rpcid=GRPC.GET_USER_STATUS, payload="[]")])


async def test_s2_upload_strips_bytes_and_bytearray_cookie_headers():
    server, thread = _start_fixture_server(tag="bytes-cookie", push_id="feeds/bc")
    port = server.server_address[1]
    up: _ImageUpstreamState = server.upstream
    transport = local_transport.SessionTransport(fixture_port=port)
    transport.cookies.set(COOKIE_1PSID, "psid_val", domain=".google.com", secure=True)
    try:
        # Dict with bytes keys (including whitespace and mixed case)
        mime1 = curl_cffi.CurlMime()
        try:
            mime1.addpart(name="file", content_type="image/png", filename="b1.png", data=PNG_BYTES)
            resp1 = await transport.post(
                Endpoint.UPLOAD,
                headers={
                    b"Cookie": b"leaked_bytes=1",
                    b"  cOoKiE  ": b"leaked_ws=2",
                    b"X-Tenant-Id": b"bard-storage",
                    b"Push-ID": DEFAULT_PUSH_ID.encode("ascii"),
                },
                multipart=mime1,
            )
            assert resp1.status_code == 200
        finally:
            mime1.close()
        assert up.uploads[-1]["cookie"] is None
        assert up.uploads[-1]["cookies_all"] == []
        assert "cookie" not in up.uploads[-1]["headers"]
        assert up.uploads[-1]["x_tenant_id"] == "bard-storage"

        # Sequence of (key, value) pairs with bytes, bytearray, and whitespace str keys
        mime2 = curl_cffi.CurlMime()
        try:
            mime2.addpart(name="file", content_type="image/png", filename="b2.png", data=PNG_BYTES)
            resp2 = await transport.post(
                Endpoint.UPLOAD,
                headers=[
                    (b"Cookie", b"leaked_tuple_bytes=1"),
                    (bytearray(b" COOKIE "), b"leaked_bytearray=2"),
                    (" Cookie ", "leaked_str_ws=3"),
                    ("X-Tenant-Id", "bard-storage"),
                    ("Push-ID", DEFAULT_PUSH_ID),
                ],
                multipart=mime2,
            )
            assert resp2.status_code == 200
        finally:
            mime2.close()
        assert up.uploads[-1]["cookie"] is None
        assert up.uploads[-1]["cookies_all"] == []
        assert "cookie" not in up.uploads[-1]["headers"]
        assert up.uploads[-1]["x_tenant_id"] == "bard-storage"
    finally:
        await transport.close()
        _stop_fixture_server(server, thread)


# ---- 4. Per-account post-lease upload & Cross-account failover re-upload ----


@pytest.mark.parametrize(
    ("stream", "fail_mode"),
    [
        (False, "usage_limit"),
        (True, "usage_limit"),
        (False, "503"),
        (True, "503"),
        (False, "upload_429"),
    ],
)
async def test_cross_account_failover_reuploads_image_on_target_account(stream: bool, fail_mode: str):
    srv_a, th_a = _start_fixture_server(tag="accA", push_id="feeds/push_accA")
    srv_b, th_b = _start_fixture_server(tag="accB", push_id="feeds/push_accB")
    up_a: _ImageUpstreamState = srv_a.upstream
    up_b: _ImageUpstreamState = srv_b.upstream

    if fail_mode == "usage_limit":
        up_a.generate_error_code = 1037
    elif fail_mode == "upload_429":
        up_a.upload_http_status = 429
    else:
        up_a.generate_http_status = 503

    pool = AccountPool(fixture_port=None, auto_failover=True, min_interval_s=0.0, pacing_jitter_s=0.0, post_finish_gap_s=0.0)
    slot_a = pool.add_slot("accA", "psid_a", "ts_a", {})
    slot_b = pool.add_slot("accB", "psid_b", "ts_b", {})
    slot_a.service.fixture_port = srv_a.server_address[1]
    slot_b.service.fixture_port = srv_b.server_address[1]

    token = secrets.token_hex(32)
    app = create_app(token=token, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {
        "Host": "127.0.0.1:48963",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    try:
        assert await slot_a.service.authorize("psid_a", "ts_a") == "active"
        assert await slot_b.service.authorize("psid_b", "ts_b") == "active"
        pool.active_alias = "accA"

        req_payload = {
            "model": "gemini-4-hydrogen",
            "stream": stream,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Inspect this image"},
                        _img_block(PNG_BYTES, "image/png"),
                    ],
                }
            ],
        }

        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
            if not stream:
                resp = await http.post("/v1/chat/completions", headers=headers, json=req_payload)
                assert resp.status_code == 200
                assert resp.json()["choices"][0]["message"]["content"] == "Image reply from accB"
            else:
                async with http.stream("POST", "/v1/chat/completions", headers=headers, json=req_payload) as resp:
                    assert resp.status_code == 200
                    text = (await resp.aread()).decode("utf-8")
                assert "Image reply from accB" in text
                assert "data: [DONE]" in text

        # Account A uploaded with accA's Push-ID, failed on StreamGenerate; Account B re-uploaded fresh handle.
        assert len(up_a.uploads) == 1
        assert len(up_b.uploads) == 1
        assert up_a.uploads[0]["push_id"] == "feeds/push_accA"
        assert up_b.uploads[0]["push_id"] == "feeds/push_accB"
        assert up_a.uploads[0]["cookie"] is None
        assert up_b.uploads[0]["cookie"] is None
        assert PNG_BYTES in up_a.uploads[0]["raw_body"]
        assert PNG_BYTES in up_b.uploads[0]["raw_body"]

        handle_a = up_a.uploads[0]["handle"]
        handle_b = up_b.uploads[0]["handle"]
        assert handle_a != handle_b
        if fail_mode == "upload_429":
            assert up_a.generates == []
        else:
            assert up_a.generates[0]["req_file_data"] == [[[handle_a], "image_1.png"]]
        assert up_b.generates[0]["req_file_data"] == [[[handle_b], "image_1.png"]]
    finally:
        await pool.close()
        _stop_fixture_server(srv_a, th_a)
        _stop_fixture_server(srv_b, th_b)


async def test_no_upload_happens_when_slot_cannot_be_acquired():
    srv, th = _start_fixture_server(tag="unauth")
    up: _ImageUpstreamState = srv.upstream
    token = secrets.token_hex(32)
    service = GeminiService(fixture_port=srv.server_address[1], alias="main")  # never authorized
    app = create_app(token=token, fixture_port=srv.server_address[1], service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {
        "Host": "127.0.0.1:48963",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
            resp = await http.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "gemini-4-hydrogen",
                    "stream": False,
                    "messages": [{"role": "user", "content": [_img_block(PNG_BYTES, "image/png")]}],
                },
            )
        assert resp.status_code == 403
        assert up.uploads == []
    finally:
        await service.close()
        _stop_fixture_server(srv, th)


# ---- 5. Security stubs, PR #23 GzXR5e cleanup with images, media output block, zero-disk AST ----


@pytest.mark.parametrize("model_name", ["gemini-4-neon", "gemini-4-carbon"])
async def test_image_request_preserves_pr23_temp_isolation_and_gzxr5e_cleanup(gateway_client, model_name: str):
    http, headers, service, up = gateway_client
    resp = await http.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": model_name,
            "stream": False,
            "messages": [{"role": "user", "content": [_img_block(PNG_BYTES, "image/png")]}],
        },
    )
    assert resp.status_code == 200
    assert len(up.uploads) == 1
    assert len(up.generates) == 1
    gen = up.generates[0]
    assert gen["inner"][45] == 1
    assert gen["inner"][49] == 40
    assert gen["inner"][68] == 2
    assert gen["model_header"][7] == 1
    assert gen["req_file_data"] == [[[up.uploads[0]["handle"]], "image_1.png"]]
    assert "[Image attached]" in gen["prompt"]

    deleted = await up.wait_for_deletes(1)
    assert deleted == [gen["cid"]]


async def test_media_output_remains_blocked_on_image_input_request(gateway_client):
    http, headers, _, up = gateway_client
    up.emit_generated_image = True
    resp = await http.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "gemini-4-hydrogen",
            "stream": False,
            "messages": [{"role": "user", "content": [_img_block(PNG_BYTES, "image/png")]}],
        },
    )
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "upstream_error"


async def test_path_based_upload_stubs_and_zero_disk_ast_guards():
    # Path-based upload_file and client files= remain strictly fail-closed.
    with pytest.raises(PermissionError):
        await upload_file("foo.png", None, "feeds/p")  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        await upload_file(Path("foo.png"), None, "feeds/p")  # type: ignore[arg-type]

    transport = local_transport.SessionTransport()
    try:
        with pytest.raises(TypeError):
            await upload_file_bytes("foo.png", "image/png", "foo.png", transport=transport, push_id="p")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            await upload_file_bytes(Path("foo.png"), "image/png", "foo.png", transport=transport, push_id="p")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            await upload_file_bytes(PNG_BYTES, "image/png", "../escape.png", transport=transport, push_id="p")
    finally:
        await transport.close()

    client = GeminiClient("psid", "ts")
    with pytest.raises(PermissionError):
        await client.generate_content("hi", files=["foo.png"])
    with pytest.raises(PermissionError):
        async for _ in client.generate_content_stream("hi", files=["foo.png"]):
            pass

    # AST zero-disk guarantee across all image-handling modules (no tempfile, open, write_bytes, local_path=).
    checked_files = (
        "app/local_boundary.py",
        "app/translation.py",
        "app/openai_api.py",
        "app/generation.py",
        "vendor/gemini_webapi/constants.py",
        "vendor/gemini_webapi/utils/local_transport.py",
        "vendor/gemini_webapi/utils/upload_file.py",
        "vendor/gemini_webapi/utils/__init__.py",
        "vendor/gemini_webapi/client.py",
        "vendor/gemini_webapi/utils/image_fetch.py",
        "vendor/gemini_webapi/types/image.py",
        "app/image_generation.py",
    )
    for rel in checked_files:
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "tempfile", f"Forbidden tempfile import in {rel}"
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "tempfile", f"Forbidden tempfile import in {rel}"
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == "open":
                    raise AssertionError(f"Forbidden open() call in {rel}:{node.lineno}")
                if isinstance(node.func, ast.Attribute):
                    assert node.func.attr not in ("write_bytes", "write_text", "NamedTemporaryFile"), (
                        f"Forbidden disk write call {node.func.attr} in {rel}:{node.lineno}"
                    )
                    if node.func.attr == "addpart":
                        assert not any(kw.arg == "local_path" for kw in node.keywords), (
                            f"Forbidden local_path= in CurlMime.addpart at {rel}:{node.lineno}"
                        )

    # S3: unused IMAGE_MIME_EXTENSIONS removed from app.local_boundary
    assert not hasattr(local_boundary, "IMAGE_MIME_EXTENSIONS")

    # AGPL-3.0 §5(a) notices on all touched vendor files + THIRD_PARTY_NOTICES.md.
    for rel in (
        "vendor/gemini_webapi/constants.py",
        "vendor/gemini_webapi/utils/local_transport.py",
        "vendor/gemini_webapi/utils/upload_file.py",
        "vendor/gemini_webapi/utils/__init__.py",
        "vendor/gemini_webapi/client.py",
    ):
        head = "\n".join((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()[:12])
        assert "AGPL-3.0 §5(a)" in head, f"Missing AGPL-3.0 §5(a) header in {rel}"
        assert "2026-12-11" in head, f"Missing 2026-12-11 notice in {rel}"

    for rel in (
        "vendor/gemini_webapi/utils/upload_file.py",
        "vendor/gemini_webapi/utils/local_transport.py",
        "vendor/gemini_webapi/client.py",
    ):
        head = "\n".join((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()[:12])
        assert "2026-12-12" in head, f"Missing 2026-12-12 notice in {rel}"

    notices = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "upload_file_bytes" in notices
    assert "Endpoint.UPLOAD" in notices
    assert "2026-12-12" in notices
