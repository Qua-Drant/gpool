"""Phase 2 of the isolated-browser sign-in: read Google cookies over a local CDP socket.

The launcher (``Start-GeminiPool.ps1``) runs this module only after the user has signed in
inside the isolated browser profile and closed that window.  It then starts the same browser
headless on ``about:blank`` against the same ``--user-data-dir`` with an ephemeral
``--remote-debugging-port=0``, reads the port from ``DevToolsActivePort``, connects to the
hard-coded loopback address with a minimal RFC 6455 client (no ``Origin`` header, so
``--remote-allow-origins`` is never needed) and asks the browser for ``Storage.getCookies``.

The cookie header travels only through the stdout pipe of the parent launcher: this entry
point refuses to run when stdout is an interactive terminal, never writes cookies to disk or
the clipboard, and keeps cookie values out of every error ``reason``.

Pure standard library; no third-party dependencies.

Exit codes / stdout JSON (single line):
  0   {"ok": true, "cookie": "<k1=v1; k2=v2>"}
  10  {"ok": false, "code": "missing_psid"}
  11  {"ok": false, "code": "cdp_unavailable", "reason": "..."}
  2   stdout is an interactive TTY (nothing is printed to stdout)
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from typing import Callable

EXIT_OK = 0
EXIT_TTY_REFUSED = 2
EXIT_MISSING_PSID = 10
EXIT_CDP_UNAVAILABLE = 11

LOOPBACK_HOST = "127.0.0.1"
PORT_FILE_NAME = "DevToolsActivePort"
LOCK_FILE_NAME = "lockfile"
PSID_COOKIE_NAME = "__Secure-1PSID"
DEFAULT_TIMEOUT = 10.0
DEFAULT_LOCK_WAIT = 8.0
POLL_INTERVAL = 0.05
SHUTDOWN_WAIT = 1.0
GRACEFUL_EXIT_WAIT = 0.5

# Same DBSC opt-out list the launcher passes in phase 1 (the cookie store must stay unbound).
DBSC_DISABLE_FEATURES = (
    "EnableBoundSessionCredentials,DeviceBoundSessions,DeviceBoundSessionsFederatedRegistration,"
    "DeviceBoundSessionsForRestrictedSites,EnableBoundSessionCredentialsContinuity,"
    "EnableChromeRefreshTokenBinding,EnableChromeRefreshTokenBindingUpgrade,EnableCookieBindingCookieUpgrade"
)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_WS_PATH_RE = re.compile(r"^/devtools/browser/[A-Za-z0-9._-]+$")
_PORT_RE = re.compile(r"^[0-9]{1,5}$")
_PORT_FILE_MAX_BYTES = 4096
_HANDSHAKE_MAX_BYTES = 16384
_MESSAGE_MAX_BYTES = 32 * 1024 * 1024
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_NAME_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f;=,\"]")

TTY_REFUSED_HINT = (
    "[gpool] app.browser_auth 仅供 Start-GeminiPool.ps1 通过管道在内存中读取，拒绝在交互式终端中运行"
    "（不会输出任何凭据）。\n"
    "[gpool] app.browser_auth is a pipe-only helper for Start-GeminiPool.ps1 and refuses to run on an "
    "interactive terminal (no credentials are printed).\n"
)


class CdpUnavailable(Exception):
    """Phase 2 could not read cookies; ``reason`` never contains cookie values."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------- filesystem guards


def is_reparse_point(path: Path | str) -> bool:
    """True for symlinks, junctions and other reparse points (missing paths return False)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    try:
        return Path(path).is_symlink()
    except OSError:
        return True


def check_profile_dir(profile_dir: Path) -> Path:
    # The directory itself and its direct parent (``profiles\`` / pool root) must be real
    # directories; higher ancestors keep tolerating a relocated/junctioned checkout.
    if is_reparse_point(profile_dir) or is_reparse_point(profile_dir.parent):
        raise CdpUnavailable("隔离配置目录或其上级目录为符号链接/重解析点，已拒绝")
    if not profile_dir.is_dir():
        raise CdpUnavailable("隔离配置目录不存在")
    return profile_dir


def check_browser_exe(browser_exe: Path) -> Path:
    if not browser_exe.is_absolute():
        raise CdpUnavailable("浏览器路径必须为绝对路径")
    if is_reparse_point(browser_exe.parent):
        raise CdpUnavailable("浏览器所在目录为符号链接/重解析点，已拒绝")
    if is_reparse_point(browser_exe) or not browser_exe.is_file():
        raise CdpUnavailable("浏览器可执行文件不存在或不是普通文件")
    return browser_exe


def remove_port_file(profile_dir: Path) -> None:
    """Delete ``DevToolsActivePort``; refuse (raise) when it is a symlink/junction."""
    port_file = profile_dir / PORT_FILE_NAME
    if is_reparse_point(port_file):
        raise CdpUnavailable("DevToolsActivePort 为符号链接/重解析点，已拒绝")
    try:
        port_file.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise CdpUnavailable(f"无法删除旧的 DevToolsActivePort（{type(exc).__name__}）") from None


def profile_in_use(profile_dir: Path) -> bool:
    """True while another browser instance still holds the profile's singleton ``lockfile``."""
    lock = profile_dir / LOCK_FILE_NAME
    if is_reparse_point(lock):
        return True
    try:
        fd = os.open(lock, os.O_RDWR | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    os.close(fd)
    return False


def wait_profile_released(profile_dir: Path, lock_wait: float) -> None:
    deadline = time.monotonic() + max(0.0, lock_wait)
    while profile_in_use(profile_dir):
        if time.monotonic() >= deadline:
            raise CdpUnavailable("隔离配置目录仍被其他浏览器进程占用（请先完全关闭该独立浏览器窗口）")
        time.sleep(POLL_INTERVAL)


def parse_port_file(raw: bytes) -> tuple[int, str] | None:
    """Return ``(port, ws_path)``; ``None`` while the file is still incomplete.

    Raises :class:`CdpUnavailable` for a complete but invalid file.
    """
    if len(raw) > _PORT_FILE_MAX_BYTES:
        raise CdpUnavailable("DevToolsActivePort 内容异常（过大）")
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        raise CdpUnavailable("DevToolsActivePort 内容异常（非 ASCII）") from None
    lines = text.splitlines()
    if len(lines) < 2:
        return None
    port_text, path = lines[0].strip(), lines[1].strip()
    if not _PORT_RE.match(port_text):
        raise CdpUnavailable("DevToolsActivePort 端口非法")
    port = int(port_text)
    if port < 1024 or port > 65535:
        raise CdpUnavailable("DevToolsActivePort 端口超出 1024..65535")
    if not _WS_PATH_RE.match(path):
        raise CdpUnavailable("DevToolsActivePort 路径非法")
    return port, path


# ---------------------------------------------------------------- RFC 6455 client


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise CdpUnavailable("等待本地调试端口超时")
    return left


class _WebSocket:
    """Minimal blocking RFC 6455 client bound to the overall deadline."""

    def __init__(self, sock: socket.socket, deadline: float, buffered: bytes = b"") -> None:
        self.sock = sock
        self.deadline = deadline
        self.buf = bytearray(buffered)

    def _recv_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            self.sock.settimeout(_remaining(self.deadline))
            try:
                chunk = self.sock.recv(max(65536, n - len(self.buf)))
            except socket.timeout:
                raise CdpUnavailable("读取本地调试端口响应超时") from None
            except OSError as exc:
                raise CdpUnavailable(f"本地调试连接中断（{type(exc).__name__}）") from None
            if not chunk:
                raise CdpUnavailable("本地调试连接被关闭")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(length.to_bytes(2, "big"))
        else:
            header.append(0x80 | 127)
            header.extend(length.to_bytes(8, "big"))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.settimeout(_remaining(self.deadline))
        try:
            self.sock.sendall(bytes(header) + masked)
        except OSError as exc:
            raise CdpUnavailable(f"发送本地调试请求失败（{type(exc).__name__}）") from None

    def send_text(self, text: str) -> None:
        self.send_frame(0x1, text.encode("utf-8"))

    def _read_frame(self) -> tuple[bool, int, bytes]:
        b0, b1 = self._recv_exact(2)
        fin = bool(b0 & 0x80)
        if b0 & 0x70:
            raise CdpUnavailable("收到非法 WebSocket 帧（RSV 位非零）")
        opcode = b0 & 0x0F
        if b1 & 0x80:
            raise CdpUnavailable("收到非法 WebSocket 帧（服务端帧带掩码）")
        length = b1 & 0x7F
        if length == 126:
            length = int.from_bytes(self._recv_exact(2), "big")
        elif length == 127:
            length = int.from_bytes(self._recv_exact(8), "big")
            if length >> 63:
                raise CdpUnavailable("收到非法 WebSocket 帧（长度越界）")
        if opcode >= 0x8 and (length > 125 or not fin):
            raise CdpUnavailable("收到非法 WebSocket 控制帧")
        if length > _MESSAGE_MAX_BYTES:
            raise CdpUnavailable("WebSocket 消息过大")
        return fin, opcode, self._recv_exact(length)

    def recv_message(self) -> str:
        parts: list[bytes] = []
        total = 0
        started = False
        while True:
            fin, opcode, payload = self._read_frame()
            if opcode == 0x8:
                raise CdpUnavailable("本地调试端口关闭了连接")
            if opcode == 0x9:
                self.send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                if started:
                    raise CdpUnavailable("收到非法 WebSocket 分片序列")
                started = True
            elif opcode == 0x0:
                if not started:
                    raise CdpUnavailable("收到非法 WebSocket 续帧")
            else:
                raise CdpUnavailable("收到未知 WebSocket 操作码")
            total += len(payload)
            if total > _MESSAGE_MAX_BYTES:
                raise CdpUnavailable("WebSocket 消息过大")
            parts.append(payload)
            if fin:
                try:
                    return b"".join(parts).decode("utf-8")
                except UnicodeDecodeError:
                    raise CdpUnavailable("WebSocket 消息不是合法 UTF-8") from None


def build_handshake(port: int, path: str, key: str) -> bytes:
    # Deliberately no Origin header: CDP accepts origin-less local clients without
    # --remote-allow-origins, while cross-origin web pages stay locked out.
    return (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {LOOPBACK_HOST}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    ).encode("ascii")


def expected_accept(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")


def open_websocket(port: int, path: str, deadline: float) -> _WebSocket:
    if not _WS_PATH_RE.match(path) or not (1024 <= port <= 65535):
        raise CdpUnavailable("本地调试端点非法")
    try:
        sock = socket.create_connection((LOOPBACK_HOST, port), timeout=_remaining(deadline))
    except CdpUnavailable:
        raise
    except OSError as exc:
        raise CdpUnavailable(f"无法连接本地调试端口（{type(exc).__name__}）") from None
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        sock.settimeout(_remaining(deadline))
        sock.sendall(build_handshake(port, path, key))
        raw = bytearray()
        while b"\r\n\r\n" not in raw:
            if len(raw) > _HANDSHAKE_MAX_BYTES:
                raise CdpUnavailable("WebSocket 握手响应过大")
            sock.settimeout(_remaining(deadline))
            chunk = sock.recv(4096)
            if not chunk:
                raise CdpUnavailable("WebSocket 握手被关闭")
            raw.extend(chunk)
        head, _, rest = bytes(raw).partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        status = lines[0].split(" ", 2)
        if len(status) < 2 or not status[0].startswith("HTTP/1.1") or status[1] != "101":
            raise CdpUnavailable("WebSocket 握手失败（未返回 101 Switching Protocols）")
        headers: dict[str, str] = {}
        for ln in lines[1:]:
            name, sep, value = ln.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        if headers.get("upgrade", "").lower() != "websocket":
            raise CdpUnavailable("WebSocket 握手失败（Upgrade 头不符）")
        if "upgrade" not in [t.strip().lower() for t in headers.get("connection", "").split(",")]:
            raise CdpUnavailable("WebSocket 握手失败（Connection 头不符）")
        if headers.get("sec-websocket-accept", "") != expected_accept(key):
            raise CdpUnavailable("WebSocket 握手失败（Sec-WebSocket-Accept 校验不通过）")
        return _WebSocket(sock, deadline, rest)
    except CdpUnavailable:
        sock.close()
        raise
    except socket.timeout:
        sock.close()
        raise CdpUnavailable("WebSocket 握手超时") from None
    except OSError as exc:
        sock.close()
        raise CdpUnavailable(f"WebSocket 握手失败（{type(exc).__name__}）") from None


def cdp_call(ws: _WebSocket, msg_id: int, method: str) -> dict:
    ws.send_text(json.dumps({"id": msg_id, "method": method}, separators=(",", ":")))
    while True:
        text = ws.recv_message()
        try:
            msg = json.loads(text)
        except ValueError:
            raise CdpUnavailable("CDP 返回了无法解析的消息") from None
        if not isinstance(msg, dict) or msg.get("id") != msg_id:
            continue  # unrelated event
        if "error" in msg:
            err = msg.get("error")
            code = err.get("code") if isinstance(err, dict) else None
            raise CdpUnavailable(f"CDP {method} 返回错误（code={code if isinstance(code, int) else '?'}）")
        result = msg.get("result")
        if not isinstance(result, dict):
            raise CdpUnavailable(f"CDP {method} 返回结构异常")
        return result


# ---------------------------------------------------------------- cookie filtering


# Only cookies the gateway may legitimately send to gemini.google.com: the google.com root and
# gemini.google.com itself.  Other subdomains (accounts.google.com SSO cookies such as OSID,
# LSID or __Host-GAPS) are excluded so they can never shadow or leak into Gemini requests.
_ALLOWED_DOMAINS = ("google.com", "gemini.google.com")


def _normalized_domain(domain: object) -> str:
    return domain.lstrip(".").lower() if isinstance(domain, str) else ""


def is_google_domain(domain: object) -> bool:
    return _normalized_domain(domain) in _ALLOWED_DOMAINS


def _domain_rank(name: str, domain: str) -> int:
    # __Secure-1PSID* session cookies live on the google.com root; every other duplicated
    # name prefers the gemini.google.com host-specific value.
    if name.startswith(PSID_COOKIE_NAME):
        return 0 if domain == "google.com" else 1
    return 0 if domain == "gemini.google.com" else 1


def build_cookie_header(cookies: object) -> str:
    """``name=value; ...`` for google.com / gemini.google.com cookies, one value per name."""
    if not isinstance(cookies, list):
        return ""
    winners: dict[str, tuple[int, int, str]] = {}
    for idx, item in enumerate(cookies):
        if not isinstance(item, dict) or not is_google_domain(item.get("domain")):
            continue
        name, value = item.get("name"), item.get("value")
        if not isinstance(name, str) or not isinstance(value, str) or not name or not value:
            continue
        if _NAME_FORBIDDEN_RE.search(name) or _CTRL_RE.search(value) or ";" in value:
            continue
        rank = _domain_rank(name, _normalized_domain(item.get("domain")))
        best = winners.get(name)
        if best is None or (rank, idx) < best[:2]:
            winners[name] = (rank, idx, value)
    ordered = sorted(winners.items(), key=lambda kv: kv[1][1])
    return "; ".join(f"{name}={value}" for name, (_rank, _idx, value) in ordered)


def header_has_psid(header: str) -> bool:
    for part in header.split("; "):
        name, _, value = part.partition("=")
        if name == PSID_COOKIE_NAME and value:
            return True
    return False


# ---------------------------------------------------------------- browser process


def build_browser_command(browser_exe: Path, profile_dir: Path) -> list[str]:
    return [
        str(browser_exe),
        "--headless=new",
        f"--user-data-dir={profile_dir}",
        "--remote-debugging-port=0",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-sync",
        "--disable-extensions",
        f"--disable-features={DBSC_DISABLE_FEATURES}",
        "about:blank",
    ]


def _spawn_browser(cmd: list[str]) -> subprocess.Popen:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen(
        cmd,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )


def _stop_process(proc: subprocess.Popen | None, *, graceful: bool = False) -> None:
    if proc is None:
        return
    if graceful:
        try:
            proc.wait(timeout=GRACEFUL_EXIT_WAIT)
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=SHUTDOWN_WAIT)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
            proc.wait(timeout=SHUTDOWN_WAIT)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _wait_port_file(profile_dir: Path, proc: subprocess.Popen, deadline: float) -> tuple[int, str]:
    port_file = profile_dir / PORT_FILE_NAME
    previous: bytes | None = None
    while True:
        if is_reparse_point(port_file):
            raise CdpUnavailable("DevToolsActivePort 为符号链接/重解析点，已拒绝")
        try:
            raw = port_file.read_bytes() if port_file.is_file() else None
        except OSError:
            raw = None
        if raw is not None and raw == previous:
            # Judge the content only once two consecutive reads agree, so a file whose second
            # line is still being written gets one more poll; stable invalid content still
            # fails fast.
            parsed = parse_port_file(raw)
            if parsed is not None:
                return parsed
        previous = raw
        code = proc.poll()
        if code is not None:
            raise CdpUnavailable(f"无头浏览器进程提前退出（exit={code}，可能被策略禁用了远程调试）")
        if time.monotonic() >= deadline:
            raise CdpUnavailable("等待 DevToolsActivePort 超时（可能被策略禁用了远程调试）")
        time.sleep(POLL_INTERVAL)


def extract_cookie_header(
    profile_dir: Path | str,
    browser_exe: Path | str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    lock_wait: float = DEFAULT_LOCK_WAIT,
    spawn: Callable[[list[str]], subprocess.Popen] | None = None,
) -> str:
    """Return the Google cookie header (possibly without ``__Secure-1PSID``).

    Raises :class:`CdpUnavailable` on any failure.  ``timeout`` covers waiting for the port file,
    the WebSocket handshake and reading the reply; the browser is always stopped and
    ``DevToolsActivePort`` removed before returning.
    """
    profile = check_profile_dir(Path(profile_dir))
    exe = check_browser_exe(Path(browser_exe))
    wait_profile_released(profile, lock_wait)
    remove_port_file(profile)
    launcher = spawn or _spawn_browser
    proc: subprocess.Popen | None = None
    ws: _WebSocket | None = None
    graceful = False
    try:
        deadline = time.monotonic() + max(0.1, float(timeout))
        try:
            proc = launcher(build_browser_command(exe, profile))
        except OSError as exc:
            raise CdpUnavailable(f"无法启动无头浏览器（{type(exc).__name__}）") from None
        port, path = _wait_port_file(profile, proc, deadline)
        ws = open_websocket(port, path, deadline)
        result = cdp_call(ws, 1, "Storage.getCookies")
        header = build_cookie_header(result.get("cookies"))
        try:
            # Let the browser shut down cleanly (flushes its own state); termination follows anyway.
            ws.send_text(json.dumps({"id": 2, "method": "Browser.close"}, separators=(",", ":")))
            graceful = True
        except CdpUnavailable:
            pass
        return header
    finally:
        if ws is not None:
            try:
                ws.sock.close()
            except OSError:
                pass
        _stop_process(proc, graceful=graceful)
        try:
            remove_port_file(profile)
        except CdpUnavailable:
            pass


def run(
    profile_dir: Path | str,
    browser_exe: Path | str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    lock_wait: float = DEFAULT_LOCK_WAIT,
    spawn: Callable[[list[str]], subprocess.Popen] | None = None,
) -> tuple[int, dict]:
    try:
        header = extract_cookie_header(profile_dir, browser_exe, timeout=timeout, lock_wait=lock_wait, spawn=spawn)
    except CdpUnavailable as exc:
        return EXIT_CDP_UNAVAILABLE, {"ok": False, "code": "cdp_unavailable", "reason": exc.reason}
    except Exception as exc:  # noqa: BLE001 - never leak details that could carry cookie values
        return EXIT_CDP_UNAVAILABLE, {"ok": False, "code": "cdp_unavailable", "reason": f"内部错误（{type(exc).__name__}）"}
    if not header_has_psid(header):
        return EXIT_MISSING_PSID, {"ok": False, "code": "missing_psid"}
    return EXIT_OK, {"ok": True, "cookie": header}


def _stdout_is_tty() -> bool:
    out = sys.stdout
    if out is None:
        return True
    try:
        return bool(out.isatty())
    except (AttributeError, ValueError, OSError):
        return True


def main(argv: list[str] | None = None) -> int:
    if _stdout_is_tty():
        try:
            sys.stderr.write(TTY_REFUSED_HINT)
            sys.stderr.flush()
        except (AttributeError, OSError, UnicodeError, ValueError):
            pass
        return EXIT_TTY_REFUSED
    parser = argparse.ArgumentParser(prog="python -B -m app.browser_auth", add_help=True)
    parser.add_argument("--profile-dir", required=True)
    parser.add_argument("--browser-exe", required=True)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--lock-wait", type=float, default=DEFAULT_LOCK_WAIT)
    args = parser.parse_args(argv)
    timeout = min(max(args.timeout, 1.0), 120.0)
    lock_wait = min(max(args.lock_wait, 0.0), 60.0)
    code, payload = run(args.profile_dir, args.browser_exe, timeout=timeout, lock_wait=lock_wait)
    sys.stdout.write(json.dumps(payload, ensure_ascii=True, separators=(", ", ": ")) + "\n")
    sys.stdout.flush()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
