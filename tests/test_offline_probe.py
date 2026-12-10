"""Offline probe and loopback fixture_port end-to-end gateway tests."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import subprocess
import sys
import threading

from gemini_webapi.constants import COOKIE_1PSIDTS
import httpx
import pytest

from app.gemini_service import GeminiService
from app.main import create_app


def _make_batchexecute_response() -> str:
    part_body = [None] * 18
    part_body[14] = 1000  # AccountStatus.AVAILABLE
    part_body[15] = [
        [
            "m_fast",
            "hydrogen",
            "",
            None,
            None,
            None,
            None,
            None,
            None,
            1,
            "hydrogen",
            "Gemini 4 Hydrogen",
            "Fast model",
        ]
    ]
    part_body[16] = [8]  # PRO tier
    part_body[17] = []
    envelope = [["wrb.fr", "otAQ7b", json.dumps(part_body)]]
    return ")]}'\n\n" + json.dumps(envelope)


def _make_stream_generate_response(reply_text: str) -> str:
    candidate = ["rc_fixture", [reply_text], None, None, None, None, None, None, [2]]
    inner = [
        None,
        ["c_fixture", "r_fixture"],
        None,
        None,
        [candidate],
    ]
    payload = json.dumps([["wrb.fr", None, json.dumps(inner)]])
    return ")]}'\n\n" + f"{len(payload) + 1}\n{payload}\n"


class _MockGeminiHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # pragma: no cover - suppress test noise
        return

    def do_GET(self):
        if self.path == "/app":
            body = (
                '<html><script>window.WIZ_global_data={"SNlM0e":"fixture_token",'
                '"cfb2h":"fixture_bl","FdrFJe":"fixture_sid"};</script></html>'
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        if length > 0:
            self.rfile.read(length)
        if self.path.startswith("/_/BardChatUi/data/batchexecute"):
            body = _make_batchexecute_response().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate"):
            body = _make_stream_generate_response("Hello from offline fixture!").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/RotateCookies":
            body = b'["ok"]'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", f"{COOKIE_1PSIDTS}=fixture_ts_rotated; Path=/; Secure")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


@pytest.fixture()
def mock_gemini_fixture_port():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockGeminiHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_cli_offline_probe_succeeds():
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "app", "--offline-probe"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout.strip())
    assert data["production_mode_with_missing_cookies"] is True
    assert data["process_exit"] == 0
    assert data["winsock_refused"] == 10061


async def test_fixture_port_end_to_end_models_chat_and_rotation(mock_gemini_fixture_port: int):
    token = secrets.token_hex(32)
    service = GeminiService(fixture_port=mock_gemini_fixture_port, alias="fixture")
    status = await service.authorize("fixture_psid", "fixture_ts_initial")
    assert status == "active"

    app = create_app(token=token, fixture_port=mock_gemini_fixture_port, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as client:
            # Unauthorized rejected (401), wrong Host rejected (403)
            unauth = await client.get("/v1/models", headers={"Host": "127.0.0.1:48963"})
            assert unauth.status_code == 401
            bad_host = await client.get("/v1/models", headers={"Host": "localhost:48963", "Authorization": f"Bearer {token}"})
            assert bad_host.status_code == 403

            # Models endpoint returns fixture-discovered model
            models_resp = await client.get("/v1/models", headers=headers)
            assert models_resp.status_code == 200
            model_ids = [item["id"] for item in models_resp.json()["data"]]
            assert "gemini-hydrogen" in model_ids

            # Non-streaming chat completion via synthetic fixture
            chat_resp = await client.post(
                "/v1/chat/completions",
                headers={**headers, "Content-Type": "application/json"},
                json={
                    "model": "gemini-4-hydrogen",
                    "stream": False,
                    "messages": [{"role": "user", "content": "Say hello"}],
                },
            )
            assert chat_resp.status_code == 200
            payload = chat_resp.json()
            assert payload["choices"][0]["message"]["content"] == "Hello from offline fixture!"

            # Streaming chat completion via synthetic fixture
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                headers={**headers, "Content-Type": "application/json"},
                json={
                    "model": "gemini-4-hydrogen",
                    "stream": True,
                    "messages": [{"role": "user", "content": "Stream hello"}],
                },
            ) as stream_resp:
                assert stream_resp.status_code == 200
                body_text = (await stream_resp.aread()).decode("utf-8")
            assert "Hello from offline fixture!" in body_text
            assert "data: [DONE]" in body_text

            # Local OpenCode auto-title fast-path (<1ms, zero upstream call)
            title_resp = await client.post(
                "/v1/chat/completions",
                headers={**headers, "Content-Type": "application/json"},
                json={
                    "model": "gemini-4-hydrogen",
                    "stream": False,
                    "messages": [
                        {"role": "system", "content": "You name conversations so the user can find them later."},
                        {"role": "user", "content": "Reply with only the title:\n<message>Fix unit tests</message>"},
                    ],
                },
            )
            assert title_resp.status_code == 200
            assert title_resp.json()["choices"][0]["message"]["content"] == "Fix unit tests"

        # Cookie rotation verified in-memory via fixture_port
        rot = await service.verify_rotation()
        assert rot == "rotated_in_memory"
    finally:
        await service.close()
