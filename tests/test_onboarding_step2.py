"""Offline tests for the out-of-box onboarding step 2 (two-phase isolated-browser sign-in).

Phase 2 (``app.browser_auth``) is exercised against a loopback RFC 6455 CDP stand-in served
from this test process and a stub "browser" (a tiny Python child) that only writes
``DevToolsActivePort`` and then idles, so every test can assert the child is stopped and the
port file removed.  No real Chrome/Edge is ever started, no real browser profile is read and
nothing touches the clipboard or writes the registry.

The PowerShell launcher helpers (browser lookup with Edge fallback, phase-1 arguments and
proxy normalisation, ``-ManualCookie``, phase-2 result parsing and DPAPI save) run in Windows
PowerShell 5.1 against temporary directories with synthetic values only.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
import uuid

import pytest

from test_onboarding_step1 import (
    LAUNCHER,
    PS_EXE,
    REPO_ROOT,
    SYNTH_PORT,
    SYNTH_TOKEN,
    _make_junction,
    _ps_quote,
    _run_launcher,
    _run_ps_helpers,
    models_port,  # noqa: F401 - pytest fixture
    needs_windows_ps,
)

PSID = "__Secure-1PSID"
PSIDTS = "__Secure-1PSIDTS"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PSID_VALUE = "synthetic-psid-" + "a1" * 20
needs_windows = pytest.mark.skipif(os.name != "nt", reason="Windows-only (junctions / share modes)")


def _ba():
    import app.browser_auth as module

    return module


# ---------------------------------------------------------------- loopback CDP stand-in


def _server_frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
    b0 = (0x80 if fin else 0x00) | opcode
    n = len(payload)
    if n < 126:
        head = bytes([b0, n])
    elif n < 65536:
        head = bytes([b0, 126]) + n.to_bytes(2, "big")
    else:
        head = bytes([b0, 127]) + n.to_bytes(8, "big")
    return head + payload


def _length_class(n: int) -> str:
    return "7bit" if n < 126 else ("16bit" if n < 65536 else "64bit")


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def _read_client_frame(conn: socket.socket) -> tuple[int, bytes, bool]:
    b0, b1 = _recv_exact(conn, 2)
    masked = bool(b1 & 0x80)
    n = b1 & 0x7F
    if n == 126:
        n = int.from_bytes(_recv_exact(conn, 2), "big")
    elif n == 127:
        n = int.from_bytes(_recv_exact(conn, 8), "big")
    mask = _recv_exact(conn, 4) if masked else b"\0\0\0\0"
    data = _recv_exact(conn, n)
    return b0 & 0x0F, bytes(b ^ mask[i & 3] for i, b in enumerate(data)), masked


class FakeCdpServer(threading.Thread):
    """One-connection CDP browser endpoint on 127.0.0.1 with configurable framing."""

    def __init__(self, cookies=None, *, split=None, ping=False, bad_accept=False, error=False, event_first=False):
        super().__init__(daemon=True)
        self.cookies = cookies or []
        self.split = split
        self.ping = ping
        self.bad_accept = bad_accept
        self.error = error
        self.event_first = event_first
        self.lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(4)
        self.lsock.settimeout(20)
        self.port = self.lsock.getsockname()[1]
        self.path = "/devtools/browser/" + str(uuid.uuid4())
        self.request_line = ""
        self.headers: dict[str, str] = {}
        self.client_frames: list[tuple[int, bytes, bool]] = []
        self.sent_classes: list[str] = []
        self.payload_len = 0
        self.failure: Exception | None = None
        self.start()

    def run(self) -> None:
        conn = None
        try:
            conn, _ = self.lsock.accept()
            conn.settimeout(20)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            lines = data.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
            self.request_line = lines[0]
            for ln in lines[1:]:
                k, _, v = ln.partition(":")
                self.headers[k.strip().lower()] = v.strip()
            key = self.headers.get("sec-websocket-key", "")
            accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest())
            if self.bad_accept:
                accept = base64.b64encode(b"x" * 20)
            conn.sendall(
                b"HTTP/1.1 101 WebSocket Protocol Handshake\r\nUpgrade: WebSocket\r\nConnection: Upgrade\r\n"
                b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n"
            )
            if self.bad_accept:
                time.sleep(0.5)
                return
            frame = _read_client_frame(conn)
            self.client_frames.append(frame)
            req = json.loads(frame[1])
            if self.event_first:
                conn.sendall(_server_frame(0x1, json.dumps({"method": "Target.targetCreated", "params": {}}).encode()))
            if self.error:
                body = {"id": req["id"], "error": {"code": -32000, "message": "denied"}}
            else:
                body = {"id": req["id"], "result": {"cookies": self.cookies}}
            payload = json.dumps(body).encode("utf-8")
            self.payload_len = len(payload)
            sizes = list(self.split or [])
            chunks, pos = [], 0
            for size in sizes:
                chunks.append(payload[pos:pos + size])
                pos += size
            chunks.append(payload[pos:])
            for i, chunk in enumerate(chunks):
                opcode = 0x1 if i == 0 else 0x0
                conn.sendall(_server_frame(opcode, chunk, fin=(i == len(chunks) - 1)))
                self.sent_classes.append(_length_class(len(chunk)))
                if self.ping and i == 0:
                    conn.sendall(_server_frame(0x9, b"hb"))
            conn.settimeout(3)
            while True:
                try:
                    self.client_frames.append(_read_client_frame(conn))
                except (OSError, ConnectionError):
                    break
        except Exception as exc:  # pragma: no cover - surfaced through assertions
            self.failure = exc
        finally:
            if conn is not None:
                conn.close()
            self.lsock.close()


# ---------------------------------------------------------------- stub "browser" process

_STUB = r"""
import os, sys, time
profile, mode, port, path = sys.argv[1:5]
target = os.path.join(profile, "DevToolsActivePort")
time.sleep(0.3)
content = None
if mode == "write":
    content = port + "\n" + path
elif mode == "badport":
    content = "80\n" + path
elif mode == "bigport":
    content = "70000\n" + path
elif mode == "notnum":
    content = "12ab\n" + path
elif mode == "badpath":
    content = port + "\n/devtools/page/abc"
elif mode == "badpath2":
    content = port + "\n/devtools/browser/a b"
elif mode == "exit":
    sys.exit(3)
elif mode == "junction":
    import _winapi
    real = os.path.join(profile, "elsewhere")
    os.makedirs(real, exist_ok=True)
    _winapi.CreateJunction(real, target)
if content is not None:
    with open(target, "w", newline="") as fh:
        fh.write(content)
time.sleep(60)
"""


class StubBrowser:
    def __init__(self, mode: str = "write", server: FakeCdpServer | None = None):
        self.mode = mode
        self.server = server
        self.cmd: list[str] | None = None
        self.proc: subprocess.Popen | None = None
        self.port_file_absent_at_spawn: bool | None = None
        self.calls = 0

    def __call__(self, cmd: list[str]) -> subprocess.Popen:
        self.calls += 1
        self.cmd = list(cmd)
        profile = next(a for a in cmd if a.startswith("--user-data-dir=")).split("=", 1)[1]
        self.port_file_absent_at_spawn = not os.path.lexists(os.path.join(profile, "DevToolsActivePort"))
        port = str(self.server.port) if self.server else "1"
        path = self.server.path if self.server else "/devtools/browser/none"
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-c", _STUB, profile, self.mode, port, path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return self.proc

    def assert_stopped(self) -> None:
        assert self.proc is not None
        assert self.proc.poll() is not None, "headless browser child must be stopped"


def _never_spawn(cmd):  # pragma: no cover - must never be reached
    raise AssertionError("browser must not be launched")


def _make_profile(tmp_path: Path) -> tuple[Path, Path]:
    profile = tmp_path / "profiles" / "alt1"
    profile.mkdir(parents=True)
    exe = tmp_path / "Application" / "chrome.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ")
    return profile, exe


def _cookie(name: str, value: str, domain: str) -> dict:
    return {"name": name, "value": value, "domain": domain, "path": "/", "secure": True, "httpOnly": True}


def _google_cookies() -> list[dict]:
    return [
        _cookie("NID", "nid-value", ".google.com"),
        _cookie(PSID, "dup-from-subdomain", "gemini.google.com"),
        _cookie(PSID, PSID_VALUE, ".google.com"),
        _cookie(PSIDTS, "sidts-value", ".google.com"),
        _cookie("COMPASS", "gemini-value", "gemini.google.com"),
        _cookie("ACCOUNT_CHOOSER", "chooser", "accounts.google.com"),
        # accounts.google.com SSO cookies must never be sent to gemini.google.com (and must not
        # shadow gemini's own OSID, even though "accounts" sorts first).
        _cookie("OSID", "osid-accounts", "accounts.google.com"),
        _cookie("LSID", "lsid-accounts", "accounts.google.com"),
        _cookie("__Host-GAPS", "gaps-accounts", "accounts.google.com"),
        _cookie("PREF", "pref-root", ".google.com"),
        _cookie("OSID", "osid-gemini", "gemini.google.com"),
        _cookie("PREF", "pref-gemini", "gemini.google.com"),
        _cookie(PSIDTS, "dup-ts-from-subdomain", "gemini.google.com"),
        _cookie("TRACK", "evil-1", ".example.com"),
        _cookie("TRACK2", "evil-2", "google.com.evil.test"),
        _cookie("TRACK3", "evil-3", "evilgoogle.com"),
        _cookie("CRLF", "bad\r\nvalue", ".google.com"),
        _cookie("NUL", "bad\0value", ".google.com"),
        _cookie("EMPTY", "", ".google.com"),
        _cookie("", "noname", ".google.com"),
    ]


def _expected_header() -> str:
    return "; ".join([
        "NID=nid-value",
        f"{PSID}={PSID_VALUE}",
        f"{PSIDTS}=sidts-value",
        "COMPASS=gemini-value",
        "OSID=osid-gemini",
        "PREF=pref-gemini",
    ])


def _padding(total_bytes: int) -> list[dict]:
    out, size, i = [], 0, 0
    while size < total_bytes:
        c = _cookie(f"PAD{i}", "p" * 200, f"site{i}.example.net")
        out.append(c)
        size += 260
        i += 1
    return out


def _run_main(monkeypatch, capsys, stub, profile: Path, exe: Path, *extra: str):
    ba = _ba()
    monkeypatch.setattr(ba, "_spawn_browser", stub)
    started = time.monotonic()
    code = ba.main(["--profile-dir", str(profile), "--browser-exe", str(exe), *extra])
    elapsed = time.monotonic() - started
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 1, out
    return code, json.loads(lines[0]), out, elapsed


# ---------------------------------------------------------------- 3.1 full extraction


@pytest.mark.parametrize(
    ("label", "pad", "split", "expect_classes"),
    [
        ("16bit", 3000, None, {"16bit"}),
        ("64bit", 90000, None, {"64bit"}),
        ("fragmented", 90000, [70000, 300], {"64bit", "16bit"}),
    ],
)
def test_full_extraction_filters_google_cookies_frames_and_cleanup(monkeypatch, capsys, tmp_path, label, pad, split, expect_classes):
    profile, exe = _make_profile(tmp_path)
    server = FakeCdpServer(_google_cookies() + _padding(pad), split=split, ping=(label == "fragmented"), event_first=True)
    stub = StubBrowser("write", server)

    code, payload, out, _ = _run_main(monkeypatch, capsys, stub, profile, exe)
    server.join(10)

    assert server.failure is None
    assert code == 0
    assert payload == {"ok": True, "cookie": _expected_header()}
    assert "evil" not in out and "PAD0" not in out and "dup-from-subdomain" not in out
    for leaked in ("chooser", "osid-accounts", "lsid-accounts", "gaps-accounts", "pref-root", "dup-ts-from-subdomain"):
        assert leaked not in out, leaked
    assert expect_classes.issubset(set(server.sent_classes)), server.sent_classes
    if label != "16bit":
        assert server.payload_len > 65535

    # RFC 6455 handshake: loopback host only, no Origin header, masked client frames.
    assert server.request_line == f"GET {server.path} HTTP/1.1"
    assert "origin" not in server.headers
    assert server.headers["host"] == f"127.0.0.1:{server.port}"
    assert server.headers["upgrade"].lower() == "websocket"
    assert server.headers["connection"].lower() == "upgrade"
    assert server.headers["sec-websocket-version"] == "13"
    assert len(base64.b64decode(server.headers["sec-websocket-key"])) == 16
    opcodes = [f[0] for f in server.client_frames]
    assert all(f[2] for f in server.client_frames), "client frames must be masked"
    assert json.loads(server.client_frames[0][1]) == {"id": 1, "method": "Storage.getCookies"}
    if label == "fragmented":
        assert 0xA in opcodes, "ping between fragments must be answered with a pong"

    # Browser command: headless, ephemeral port, no remote-allow-origins.
    cmd = stub.cmd
    assert cmd[0] == str(exe)
    for flag in ("--headless=new", f"--user-data-dir={profile}", "--remote-debugging-port=0", "--no-first-run",
                 "--no-default-browser-check", "--disable-background-networking", "--disable-sync",
                 "--disable-extensions", "about:blank"):
        assert flag in cmd, flag
    assert any(a.startswith("--disable-features=EnableBoundSessionCredentials,") for a in cmd)
    assert not any("remote-allow-origins" in a for a in cmd)
    assert cmd[-1] == "about:blank"

    stub.assert_stopped()
    assert not (profile / "DevToolsActivePort").exists()


def test_cookie_header_filter_and_domain_rules():
    ba = _ba()
    for good in ("google.com", ".google.com", "gemini.google.com", ".GEMINI.Google.com", "GOOGLE.COM"):
        assert ba.is_google_domain(good), good
    for bad in ("", "evilgoogle.com", "google.com.evil.test", "example.com", None, 5, "google.co",
                "accounts.google.com", ".Accounts.GOOGLE.com", "myaccount.google.com", "x.gemini.google.com"):
        assert not ba.is_google_domain(bad), bad
    assert ba.build_cookie_header(_google_cookies()) == _expected_header()
    assert ba.build_cookie_header("not-a-list") == ""
    # __Secure-1PSID* keeps preferring the google.com root; other names prefer gemini.google.com.
    order_swapped = [
        _cookie("OSID", "osid-gemini", "gemini.google.com"),
        _cookie(PSID, "sub", "gemini.google.com"),
        _cookie("OSID", "osid-root", "google.com"),
        _cookie(PSID, "root", ".google.com"),
        _cookie("__Secure-1PSIDCC", "cc-sub", "gemini.google.com"),
        _cookie("__Secure-1PSIDCC", "cc-root", ".google.com"),
        _cookie("OSID", "osid-accounts", "accounts.google.com"),
    ]
    assert ba.build_cookie_header(order_swapped) == "; ".join(
        ["OSID=osid-gemini", f"{PSID}=root", "__Secure-1PSIDCC" + "=cc-root"]
    )
    assert ba.header_has_psid(_expected_header())
    assert not ba.header_has_psid(f"{PSIDTS}=x; NID=y")
    assert "Origin" not in ba.build_handshake(SYNTH_PORT, "/devtools/browser/abc", "a2V5").decode("ascii")
    assert ba.LOOPBACK_HOST == "127.0.0.1"


# ---------------------------------------------------------------- 3.1 stale / symlink / invalid


def test_stale_port_file_is_removed_before_launch(monkeypatch, capsys, tmp_path):
    profile, exe = _make_profile(tmp_path)
    (profile / "DevToolsActivePort").write_text("1025\n/devtools/browser/stale", encoding="ascii")
    server = FakeCdpServer(_google_cookies())
    stub = StubBrowser("write", server)

    code, payload, _out, _ = _run_main(monkeypatch, capsys, stub, profile, exe)
    server.join(10)

    assert stub.port_file_absent_at_spawn is True
    assert code == 0 and payload["ok"] is True
    stub.assert_stopped()
    assert not (profile / "DevToolsActivePort").exists()


@needs_windows
def test_profile_dir_junction_is_refused(monkeypatch, capsys, tmp_path):
    _profile, exe = _make_profile(tmp_path)
    real = tmp_path / "real_profile"
    link = tmp_path / "linked_profile"
    _make_junction(link, real)

    code, payload, _out, _ = _run_main(monkeypatch, capsys, _never_spawn, link, exe)

    assert code == 11
    assert payload["code"] == "cdp_unavailable" and payload["ok"] is False
    assert "重解析点" in payload["reason"]
    assert list(real.iterdir()) == []


@needs_windows
def test_existing_profile_under_junction_parent_is_refused(monkeypatch, capsys, tmp_path):
    _profile, exe = _make_profile(tmp_path)
    real_parent = tmp_path / "real_profiles"
    link_parent = tmp_path / "linked_profiles"
    _make_junction(link_parent, real_parent)
    (real_parent / "alt1").mkdir()

    code, payload, _out, _ = _run_main(monkeypatch, capsys, _never_spawn, link_parent / "alt1", exe)

    assert code == 11 and payload["code"] == "cdp_unavailable"
    assert "重解析点" in payload["reason"]
    assert list((real_parent / "alt1").iterdir()) == []


@needs_windows
def test_browser_exe_under_junction_parent_is_refused(monkeypatch, capsys, tmp_path):
    profile, _exe = _make_profile(tmp_path)
    real_dir = tmp_path / "real_app"
    link_dir = tmp_path / "linked_app"
    _make_junction(link_dir, real_dir)
    (real_dir / "chrome.exe").write_bytes(b"MZ")

    code, payload, _out, _ = _run_main(monkeypatch, capsys, _never_spawn, profile, link_dir / "chrome.exe")

    assert code == 11 and payload["code"] == "cdp_unavailable"
    assert "重解析点" in payload["reason"]


class _IdleProc:
    def poll(self):
        return None


def test_half_written_port_file_waits_for_a_stable_complete_read(monkeypatch, tmp_path):
    ba = _ba()
    profile, _exe = _make_profile(tmp_path)
    port_file = profile / "DevToolsActivePort"
    port_file.write_bytes(b"18080\n/devtools/bro")  # second line still being written
    sleeps: list[float] = []

    def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 1:
            port_file.write_bytes(b"18080\n/devtools/browser/abc-123")

    monkeypatch.setattr(ba.time, "sleep", _fake_sleep)
    deadline = time.monotonic() + 5
    assert ba._wait_port_file(profile, _IdleProc(), deadline) == (18080, "/devtools/browser/abc-123")
    assert len(sleeps) >= 2, "a changed read must be confirmed stable before it is used"


def test_stable_invalid_port_file_is_still_rejected_quickly(monkeypatch, tmp_path):
    ba = _ba()
    profile, _exe = _make_profile(tmp_path)
    (profile / "DevToolsActivePort").write_bytes(b"18080\n/devtools/bro")
    sleeps: list[float] = []
    monkeypatch.setattr(ba.time, "sleep", lambda s: sleeps.append(s))
    with pytest.raises(ba.CdpUnavailable) as exc:
        ba._wait_port_file(profile, _IdleProc(), time.monotonic() + 5)
    assert "路径非法" in exc.value.reason
    assert len(sleeps) == 1, "stable invalid content is rejected after exactly one confirming poll"


@needs_windows
def test_stale_port_file_junction_is_refused(monkeypatch, capsys, tmp_path):
    profile, exe = _make_profile(tmp_path)
    target = tmp_path / "port_target"
    _make_junction(profile / "DevToolsActivePort", target)
    (target / "keep.txt").write_text("keep", encoding="ascii")

    code, payload, _out, _ = _run_main(monkeypatch, capsys, _never_spawn, profile, exe)

    assert code == 11 and payload["code"] == "cdp_unavailable"
    assert "DevToolsActivePort" in payload["reason"]
    assert (target / "keep.txt").read_text(encoding="ascii") == "keep"


@needs_windows
def test_port_file_junction_created_after_launch_is_refused(monkeypatch, capsys, tmp_path):
    profile, exe = _make_profile(tmp_path)
    stub = StubBrowser("junction")

    code, payload, _out, elapsed = _run_main(monkeypatch, capsys, stub, profile, exe, "--timeout", "8")

    assert code == 11 and "DevToolsActivePort" in payload["reason"]
    assert elapsed < 6
    stub.assert_stopped()
    os.rmdir(profile / "DevToolsActivePort")


@pytest.mark.parametrize("mode", ["badport", "bigport", "notnum", "badpath", "badpath2"])
def test_invalid_port_or_path_is_refused(monkeypatch, capsys, tmp_path, mode):
    profile, exe = _make_profile(tmp_path)
    stub = StubBrowser(mode, FakeCdpServer([]))

    code, payload, _out, elapsed = _run_main(monkeypatch, capsys, stub, profile, exe, "--timeout", "8")

    assert code == 11 and payload["code"] == "cdp_unavailable"
    assert "DevToolsActivePort" in payload["reason"]
    assert elapsed < 6, "a complete but invalid port file must fail fast, not wait for the timeout"
    stub.assert_stopped()
    assert not (profile / "DevToolsActivePort").exists()


def test_parse_port_file_rules():
    ba = _ba()
    assert ba.parse_port_file(b"") is None
    assert ba.parse_port_file(b"18080") is None
    assert ba.parse_port_file(b"18080\n/devtools/browser/ab-12_c.d") == (18080, "/devtools/browser/ab-12_c.d")
    assert ba.parse_port_file(b"18080\r\n/devtools/browser/x\r\n") == (18080, "/devtools/browser/x")
    for raw in (b"1023\n/devtools/browser/x", b"65536\n/devtools/browser/x", b"-1\n/devtools/browser/x",
                b"18080\n/devtools/browser/", b"18080\n/devtools/browser/x/../y", b"18080\nhttp://evil/x",
                b"\xff\xfe\n/devtools/browser/x", b"1" * 5000):
        with pytest.raises(ba.CdpUnavailable):
            ba.parse_port_file(raw)


# ---------------------------------------------------------------- 3.1 TTY guard


class _FakeTTYOut:
    def __init__(self):
        self.writes: list[str] = []

    def isatty(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self.writes.append(text)
        return len(text)

    def flush(self) -> None:
        pass


def test_tty_stdout_is_refused_without_any_output(monkeypatch, capsys, tmp_path):
    ba = _ba()
    profile, exe = _make_profile(tmp_path)
    fake = _FakeTTYOut()
    monkeypatch.setattr(ba, "_spawn_browser", _never_spawn)
    monkeypatch.setattr(ba.sys, "stdout", fake)

    code = ba.main(["--profile-dir", str(profile), "--browser-exe", str(exe)])

    assert code != 0
    assert fake.writes == []
    err = capsys.readouterr().err
    assert "管道" in err and "pipe-only" in err
    assert PSID not in err

    monkeypatch.setattr(ba.sys, "stdout", None)
    assert ba.main(["--profile-dir", str(profile), "--browser-exe", str(exe)]) != 0


# ---------------------------------------------------------------- 3.1 missing_psid / cdp_unavailable


def test_missing_psid_returns_exit_10(monkeypatch, capsys, tmp_path):
    profile, exe = _make_profile(tmp_path)
    cookies = [c for c in _google_cookies() if c["name"] != PSID] + [_cookie(PSID, "", ".google.com")]
    server = FakeCdpServer(cookies)
    stub = StubBrowser("write", server)

    code, payload, out, _ = _run_main(monkeypatch, capsys, stub, profile, exe)
    server.join(10)

    assert code == 10
    assert payload == {"ok": False, "code": "missing_psid"}
    assert "nid-value" not in out and "sidts-value" not in out
    stub.assert_stopped()
    assert not (profile / "DevToolsActivePort").exists()


def test_timeout_returns_exit_11_and_kills_child(monkeypatch, capsys, tmp_path):
    profile, exe = _make_profile(tmp_path)
    stub = StubBrowser("never")

    code, payload, _out, elapsed = _run_main(monkeypatch, capsys, stub, profile, exe, "--timeout", "1")

    assert code == 11
    assert payload["ok"] is False and payload["code"] == "cdp_unavailable"
    assert "超时" in payload["reason"]
    assert elapsed < 4
    stub.assert_stopped()
    assert not (profile / "DevToolsActivePort").exists()


def test_timeout_covers_a_stalled_websocket_reply(monkeypatch, capsys, tmp_path):
    # A listener that accepts but never answers the handshake must still end within the timeout.
    profile, exe = _make_profile(tmp_path)
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(1)
    holder = type("H", (), {"port": silent.getsockname()[1], "path": "/devtools/browser/silent"})()
    stub = StubBrowser("write", holder)
    try:
        code, payload, _out, elapsed = _run_main(monkeypatch, capsys, stub, profile, exe, "--timeout", "2")
    finally:
        silent.close()
    assert code == 11 and payload["code"] == "cdp_unavailable"
    assert elapsed < 5
    stub.assert_stopped()


@pytest.mark.parametrize("kind", ["bad_accept", "error", "early_exit"])
def test_handshake_error_and_early_exit_are_cdp_unavailable(monkeypatch, capsys, tmp_path, kind):
    profile, exe = _make_profile(tmp_path)
    server = FakeCdpServer(_google_cookies(), bad_accept=(kind == "bad_accept"), error=(kind == "error"))
    stub = StubBrowser("exit" if kind == "early_exit" else "write", server)

    code, payload, out, elapsed = _run_main(monkeypatch, capsys, stub, profile, exe, "--timeout", "8")

    assert code == 11 and payload["code"] == "cdp_unavailable"
    assert elapsed < 6
    assert PSID_VALUE not in out and "nid-value" not in out
    if kind == "bad_accept":
        assert "Sec-WebSocket-Accept" in payload["reason"]
    elif kind == "early_exit":
        assert "提前退出" in payload["reason"]
    stub.assert_stopped()
    assert not (profile / "DevToolsActivePort").exists()


def _hold_lock(profile: Path):
    import _winapi

    # Same sharing as a running browser's singleton lock: write access, others may only read.
    return _winapi.CreateFile(str(profile / "lockfile"), _winapi.GENERIC_WRITE, 0x1, 0, 4, 0x80, 0)


@needs_windows
def test_profile_still_locked_after_close_is_bounded_and_falls_back(monkeypatch, capsys, tmp_path):
    import _winapi

    ba = _ba()
    profile, exe = _make_profile(tmp_path)
    handle = _hold_lock(profile)
    try:
        assert ba.profile_in_use(profile) is True
        code, payload, _out, elapsed = _run_main(
            monkeypatch, capsys, _never_spawn, profile, exe, "--lock-wait", "0.5", "--timeout", "8"
        )
    finally:
        _winapi.CloseHandle(handle)
    assert code == 11 and payload["code"] == "cdp_unavailable"
    assert "占用" in payload["reason"]
    assert elapsed < 3
    assert ba.profile_in_use(profile) is False


def test_browser_auth_is_stdlib_only_and_never_uses_clipboard_or_files_for_cookies():
    src = (REPO_ROOT / "app" / "browser_auth.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    allowed = {"__future__", "argparse", "base64", "hashlib", "json", "os", "pathlib", "re", "socket",
               "subprocess", "sys", "time", "typing"}
    assert imported <= allowed, imported - allowed
    for banned in ("clip.exe", "Set-Clipboard", "pyperclip", "write_text", "write_bytes", "shell=True",
                   "remote-allow-origins=*", '"Origin'):
        assert banned not in src, banned


# ---------------------------------------------------------------- PowerShell launcher (offline)


def _fake_tree(root: Path, rel: str) -> Path:
    exe = root / rel
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    return exe


@needs_windows_ps
def test_ps_resolve_browser_prefers_chrome_falls_back_to_edge_and_reports_missing(tmp_path: Path):
    pf, pf86, lad = tmp_path / "pf", tmp_path / "pf86", tmp_path / "lad"
    for d in (pf, pf86, lad):
        d.mkdir()
    chrome = _fake_tree(lad, r"Google\Chrome\Application\chrome.exe")
    edge = _fake_tree(pf86, r"Microsoft\Edge\Application\msedge.exe")
    dir_chrome = pf / "Google" / "Chrome" / "Application" / "chrome.exe"
    dir_chrome.mkdir(parents=True)
    wrong_name = _fake_tree(tmp_path, r"other\evil.exe")
    missing_key = f"HKCU:\\Software\\gpool-offline-test-{uuid.uuid4().hex}"
    body = f"""
$env:ProgramFiles = {_ps_quote(pf)}
${{env:ProgramFiles(x86)}} = {_ps_quote(pf86)}
$env:LocalAppData = {_ps_quote(lad)}
$env:GPOOL_T_ROOT = {_ps_quote(tmp_path)}
$cc = Get-GPoolBrowserCandidates -Kind chrome -RegistryKeys @('{missing_key}')
$ec = Get-GPoolBrowserCandidates -Kind edge -RegistryKeys @('{missing_key}')
Out-Result @{{ chrome = @($cc); edge = @($ec) }}
$r1 = Resolve-GPoolBrowser -ChromeCandidates $cc -EdgeCandidates $ec
$r2 = Resolve-GPoolBrowser -ChromeCandidates @({_ps_quote(dir_chrome)}, {_ps_quote(wrong_name)}, 'relative\\chrome.exe', '') -EdgeCandidates $ec
$msg = ''
try {{ Resolve-GPoolBrowser -ChromeCandidates @({_ps_quote(dir_chrome)}) -EdgeCandidates @({_ps_quote(tmp_path / 'nope' / 'msedge.exe')}) | Out-Null }} catch {{ $msg = $_.Exception.Message }}
Out-Result @{{ k1 = $r1.Kind; p1 = $r1.Path; k2 = $r2.Kind; p2 = $r2.Path; err = $msg;
               expanded = (ConvertFrom-GPoolAppPathValue '"%GPOOL_T_ROOT%\\x\\chrome.exe"');
               regMissing = (Get-GPoolAppPathRegistryValue '{missing_key}');
               keyExists = (Test-Path -LiteralPath '{missing_key}') }}
"""
    results, _ = _run_ps_helpers(tmp_path, body)
    cands, res = results
    assert cands["chrome"] == [str(dir_chrome), str(pf86 / r"Google\Chrome\Application\chrome.exe"), str(chrome)]
    assert cands["edge"] == [str(pf / r"Microsoft\Edge\Application\msedge.exe"), str(edge),
                             str(lad / r"Microsoft\Edge\Application\msedge.exe")]
    assert res["k1"] == "chrome" and res["p1"] == str(chrome)
    assert res["k2"] == "edge" and res["p2"] == str(edge)
    assert "未找到" in res["err"] and "Chrome" in res["err"] and "Edge" in res["err"]
    assert res["expanded"] == str(tmp_path / "x" / "chrome.exe")
    assert res["regMissing"] == "" and res["keyExists"] is False


@needs_windows_ps
def test_ps_phase1_args_proxy_normalisation_and_no_debug_flags(tmp_path: Path):
    profile = tmp_path / "profiles" / "alt1"
    body = f"""
$p = {_ps_quote(profile)}
Out-Result @{{
  socks5h = (ConvertTo-GPoolBrowserProxy 'socks5h://127.0.0.1:{SYNTH_PORT}');
  socks5 = (ConvertTo-GPoolBrowserProxy 'socks5://127.0.0.1:{SYNTH_PORT}');
  creds = (ConvertTo-GPoolBrowserProxy 'socks5h://user:secret@127.0.0.1:{SYNTH_PORT}');
  http = (ConvertTo-GPoolBrowserProxy 'http://127.0.0.1:{SYNTH_PORT}/');
  https = (ConvertTo-GPoolBrowserProxy 'https://proxy.example:{SYNTH_PORT}');
  ftp = (ConvertTo-GPoolBrowserProxy 'ftp://127.0.0.1:{SYNTH_PORT}');
  empty = (ConvertTo-GPoolBrowserProxy '')
}}
Out-Result @{{ a = @(Get-GPoolBrowserArgs -ProfileDir $p -ProxyUrl 'socks5h://127.0.0.1:{SYNTH_PORT}') }}
Out-Result @{{ a = @(Get-GPoolBrowserArgs -ProfileDir $p -ProxyUrl '') }}
Out-Result @{{ a = @(Get-GPoolBrowserArgs -ProfileDir $p -ProxyUrl 'http://127.0.0.1:{SYNTH_PORT}' -Manual) }}
"""
    results, out = _run_ps_helpers(tmp_path, body)
    proxies, with_proxy, direct, manual = results
    assert proxies == {
        "socks5h": f"socks5://127.0.0.1:{SYNTH_PORT}",
        "socks5": f"socks5://127.0.0.1:{SYNTH_PORT}",
        "creds": f"socks5://127.0.0.1:{SYNTH_PORT}",
        "http": f"http://127.0.0.1:{SYNTH_PORT}",
        "https": f"https://proxy.example:{SYNTH_PORT}",
        "ftp": "",
        "empty": "",
    }
    assert "secret" not in out
    dbsc = "--disable-features=" + _ba().DBSC_DISABLE_FEATURES
    assert with_proxy["a"] == [
        f'--user-data-dir="{profile}"',
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        dbsc,
        f'--proxy-server="socks5://127.0.0.1:{SYNTH_PORT}"',
        "https://gemini.google.com/app",
    ]
    assert direct["a"] == [a for a in with_proxy["a"] if not a.startswith("--proxy-server")]
    forbidden = ("--remote-debugging-port", "--remote-debugging-pipe", "--enable-automation",
                 "--auto-open-devtools-for-tabs", "--remote-allow-origins")
    for args in (with_proxy["a"], direct["a"]):
        assert not any(a.startswith(f) for a in args for f in forbidden)
    assert "--auto-open-devtools-for-tabs" in manual["a"]
    assert f'--proxy-server="http://127.0.0.1:{SYNTH_PORT}"' in manual["a"]
    assert not any(a.startswith(("--remote-debugging", "--enable-automation")) for a in manual["a"])


@needs_windows_ps
def test_ps_profile_dir_safety_lock_detection_and_cmdline_match(tmp_path: Path):
    import _winapi

    plain = tmp_path / "profiles" / "alt1"
    plain.mkdir(parents=True)
    real = tmp_path / "real"
    link = tmp_path / "linked"
    _make_junction(link, real)
    (real / "alt9").mkdir()  # an existing slot directory whose direct parent is a junction
    handle = _hold_lock(plain)
    try:
        body = f"""
Out-Result @{{
  plain = (Test-GPoolProfileDirSafe {_ps_quote(plain)});
  fresh = (Test-GPoolProfileDirSafe {_ps_quote(tmp_path / 'profiles' / 'new1')});
  junction = (Test-GPoolProfileDirSafe {_ps_quote(link)});
  under = (Test-GPoolProfileDirSafe {_ps_quote(link / 'new1')});
  busy = (Test-GPoolProfileInUse {_ps_quote(plain)});
  nolock = (Test-GPoolProfileInUse {_ps_quote(real)});
  waited = (Wait-GPoolProfileReleased -ProfileDir {_ps_quote(plain)} -TimeoutMs 300);
  m1 = (Test-GPoolProfileCommandLine 'chrome.exe --user-data-dir="C:\\p\\profiles\\alt1" --type=renderer' 'C:\\p\\profiles\\alt1');
  m2 = (Test-GPoolProfileCommandLine 'chrome.exe --user-data-dir=C:\\p\\profiles\\alt1 x' 'c:\\P\\profiles\\ALT1');
  m3 = (Test-GPoolProfileCommandLine 'chrome.exe --user-data-dir="C:\\p\\profiles\\alt10"' 'C:\\p\\profiles\\alt1');
  m4 = (Test-GPoolProfileCommandLine 'chrome.exe --profile-directory=Default' 'C:\\p\\profiles\\alt1');
  m5 = (Test-GPoolProfileCommandLine 'chrome.exe --user-data-dir="C:\\p\\chrome-profile backup" x' 'C:\\p\\chrome-profile');
  m6 = (Test-GPoolProfileCommandLine 'chrome.exe --foo--user-data-dir="C:\\p\\profiles\\alt1"' 'C:\\p\\profiles\\alt1');
  m7 = (Test-GPoolProfileCommandLine 'chrome.exe --user-data-dir="C:\\p\\profiles\\alt1 --type=renderer' 'C:\\p\\profiles\\alt1');
  m8 = (Test-GPoolProfileCommandLine '--user-data-dir="C:\\p\\chrome-profile"' 'C:\\p\\chrome-profile');
  m9 = (Test-GPoolProfileCommandLine 'msedge.exe --user-data-dir=C:\\p\\chrome-profile' 'C:\\p\\chrome-profile');
  existing = (Test-GPoolProfileDirSafe {_ps_quote(link / 'alt9')})
}}
"""
        results, _ = _run_ps_helpers(tmp_path, body)
    finally:
        _winapi.CloseHandle(handle)
    assert results == [{
        "plain": True, "fresh": True, "junction": False, "under": False,
        "busy": True, "nolock": False, "waited": False,
        "m1": True, "m2": True, "m3": False, "m4": False,
        "m5": False, "m6": False, "m7": False, "m8": True, "m9": True, "existing": False,
    }]
    after, _ = _run_ps_helpers(tmp_path, f"Out-Result @{{ busy = (Test-GPoolProfileInUse {_ps_quote(plain)}) }}\n")
    assert after == [{"busy": False}]


_FAKE_BROWSER_AUTH = r'''import json, os, sys
mode = os.environ.get("FAKE_AUTH_MODE", "ok")
with open(os.environ["FAKE_AUTH_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "tty": sys.stdout.isatty()}) + "\n")
psid = "__Secure-" + "1PSID"
if mode == "ok":
    print(json.dumps({"ok": True, "cookie": "NID=n1; " + psid + "=" + os.environ["FAKE_AUTH_VALUE"]}))
    sys.exit(0)
if mode == "missing":
    print(json.dumps({"ok": False, "code": "missing_psid"}))
    sys.exit(10)
if mode == "garbage":
    print("not json")
    sys.exit(1)
print(json.dumps({"ok": False, "code": "cdp_unavailable", "reason": "policy blocked"}))
sys.exit(11)
'''


@needs_windows_ps
def test_ps_phase2_pipe_result_parsing_and_dpapi_save_without_echo(tmp_path: Path):
    pool = tmp_path / "pool"
    (pool / "app").mkdir(parents=True)
    (pool / "app" / "__init__.py").write_text("", encoding="utf-8")
    (pool / "app" / "browser_auth.py").write_text(_FAKE_BROWSER_AUTH, encoding="utf-8")
    sessions = pool / ".sessions"
    sessions.mkdir()
    sec = sessions / "alt1.sec"
    profile = pool / "profiles" / "alt1"
    profile.mkdir(parents=True)
    exe = _fake_tree(tmp_path, r"Application\chrome.exe")
    log = tmp_path / "auth_log.jsonl"
    secret = "synthetic-cookie-" + uuid.uuid4().hex
    body = f"""
foreach ($fn in $fns) {{ if (@('Protect-DpapiFile', 'Unprotect-DpapiFile') -contains $fn.Name) {{ . ([ScriptBlock]::Create($fn.Extent.Text)) }} }}
Import-Module (Join-Path $PSHOME 'Modules\\Microsoft.PowerShell.Security') -ErrorAction Stop
$py = {_ps_quote(Path(sys.executable))}
$out = @{{}}
foreach ($mode in @('ok', 'missing', 'cdp', 'garbage')) {{
  $env:FAKE_AUTH_MODE = $mode
  $r = Invoke-GPoolBrowserAuth -PythonExe $py -WorkDir {_ps_quote(pool)} -ProfileDir {_ps_quote(profile)} -BrowserExe {_ps_quote(exe)} -TimeoutSec 10
  if ($r.Ok) {{ Save-GPoolCookieSec -SecFile {_ps_quote(sec)} -Cookie $r.Cookie }}
  $out[$mode] = @{{ ok = $r.Ok; code = $r.Code; reason = $r.Reason; exit = $r.ExitCode; hasCookie = [bool] $r.Cookie }}
}}
$plain = Unprotect-DpapiFile -FilePath {_ps_quote(sec)}
$out['secMatches'] = ($plain -ceq ('NID=n1; __Secure-1PSID' + '=' + $env:FAKE_AUTH_VALUE))
$rejected = $false
try {{ Save-GPoolCookieSec -SecFile {_ps_quote(sessions / 'x.sec')} -Cookie 'NID=only' }} catch {{ $rejected = $true }}
$out['rejectNoPsid'] = $rejected
$out['badPath'] = (Invoke-GPoolBrowserAuth -PythonExe $py -WorkDir {_ps_quote(pool)} -ProfileDir ({_ps_quote(profile)} + '\\') -BrowserExe {_ps_quote(exe)}).Code
Out-Result $out
"""
    results, out = _run_ps_helpers(
        tmp_path, body, {"FAKE_AUTH_LOG": str(log), "FAKE_AUTH_VALUE": secret}
    )
    res = results[0]
    assert res["ok"] == {"ok": True, "code": "ok", "reason": "", "exit": 0, "hasCookie": True}
    assert res["missing"] == {"ok": False, "code": "missing_psid", "reason": "", "exit": 10, "hasCookie": False}
    assert res["cdp"] == {"ok": False, "code": "cdp_unavailable", "reason": "policy blocked", "exit": 11,
                          "hasCookie": False}
    assert res["garbage"]["code"] == "cdp_unavailable" and res["garbage"]["ok"] is False
    assert res["secMatches"] is True
    assert res["rejectNoPsid"] is True
    assert res["badPath"] == "cdp_unavailable"
    assert secret not in out, "the cookie must never reach the console"
    assert secret.encode() not in sec.read_bytes(), ".sec must hold DPAPI ciphertext only"
    assert not (sessions / "x.sec").exists()
    calls = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 4
    assert all(c["tty"] is False for c in calls)
    assert calls[0]["argv"] == ["--profile-dir", str(profile), "--browser-exe", str(exe), "--timeout", "10"]


@needs_windows_ps
def test_ps_manual_cookie_switch_binds_and_is_wired(tmp_path: Path, models_port: int):  # noqa: F811
    # The launcher is a plain script (unknown switches fall into $args), so check its real metadata.
    body = f"""
$cmd = Get-Command -Name {_ps_quote(LAUNCHER)}
$p = $cmd.Parameters['ManualCookie']
Out-Result @{{ has = [bool] $p; isSwitch = ($p -and $p.ParameterType -eq [System.Management.Automation.SwitchParameter]) }}
"""
    results, _ = _run_ps_helpers(tmp_path, body)
    assert results == [{"has": True, "isSwitch": True}]

    oc = tmp_path / "oc" / "opencode.json"
    rc, out, err, _ = _run_launcher(
        tmp_path,
        ["-ManualCookie", "-SetupOpenCode", "-Port", str(models_port)],
        {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)},
    )
    assert rc == 0, out + err
    assert oc.is_file(), out + err
    assert SYNTH_TOKEN not in out + err


def _function_body(text: str, name: str) -> str:
    start = text.index(f"function {name}")
    nxt = re.search(r"^function ", text[start + 10:], re.M)
    return text[start:start + 10 + nxt.start()] if nxt else text[start:]


def test_ps_launcher_step2_static_contract():
    text = LAUNCHER.read_text(encoding="utf-8-sig")
    param_block = text[:text.index(")\n") if ")\n" in text else text.index(")\r\n")]
    assert "[switch] $ManualCookie" in param_block
    for forbidden in ("--remote-debugging-port", "--remote-debugging-pipe", "--enable-automation", "remote-allow-origins"):
        assert forbidden not in text, forbidden
    assert text.count("--auto-open-devtools-for-tabs") == 1
    args_fn = _function_body(text, "Get-GPoolBrowserArgs")
    assert 'if ($Manual) { $list += "--auto-open-devtools-for-tabs" }' in args_fn
    acquire = _function_body(text, "Acquire-AccountCookie")
    assert "if ($ManualCookie)" in acquire
    assert "Resolve-GPoolBrowser" in acquire and "Invoke-GPoolBrowserAuth" in acquire
    assert "Remove-Item" not in acquire, "cancel / missing_psid must never delete the existing .sec"
    assert "Set-Clipboard" not in acquire and "Get-Clipboard" not in acquire
    assert "[已自动导入并加密保存] 槽位 [$Alias] 已就绪（全程零明文回显、零剪贴板中转）。" in acquire
    assert "1. 在弹出的独立浏览器中登录 Google 账号并确认打开 Gemini 对话页" in acquire
    assert "完成后直接【关闭该浏览器窗口】（或切回本窗口按【回车】自动关闭并导入；按【M】改用手动剪贴板粘贴；按【Esc】取消）" in acquire
    manual = _function_body(text, "Invoke-ManualCookieCapture")
    assert "在 Network -> Doc 刷新后右键 app 请求 -> Copy as cURL (bash)（或直接复制请求头 Cookie 值）-> 切回终端按回车" in manual
    assert "Read-ZeroEchoCookie" in manual
    phase1 = _function_body(text, "Wait-GPoolPhase1Login")
    assert "CloseMainWindow" in _function_body(text, "Stop-GPoolProfileBrowser")
    assert "-GraceMs 4000" in phase1
    assert "Test-GPoolProfileInUse" in phase1
    # Registry stays read-only; no PS7-only operators.
    assert not re.search(r"(Set|New|Remove)-Item(Property)?\s+-LiteralPath\s+['\"]?HK", text)
    code_lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not any(" ?? " in ln or "?." in ln for ln in code_lines)


def test_readme_documents_auto_import_and_manual_fallback():
    zh = (REPO_ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
    en = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "登录完关窗即自动加密导入" in zh and "-ManualCookie" in zh and "Edge" in zh
    assert "-ManualCookie" in en and "Edge" in en
