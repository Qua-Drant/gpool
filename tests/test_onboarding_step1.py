"""Offline tests for the out-of-box onboarding step 1.

Covers the interactive-TTY guard of the pipe-only entry point, the dashboard
"copy client params" settings action, and the PowerShell launcher helpers
(.sessions/config.json precedence and reparse-point refusal, Windows system
proxy string parsing, -SetupOpenCode incremental merge) plus gpool.cmd.

Every PowerShell test runs against temporary directories with a synthetic
token and port; nothing touches the real registry (read-only lookups of a
non-existent key only), clipboard, profile or OpenCode config.
"""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

import app.__main__ as gpool_main
from app.pool import AccountPool
from app.tui import DashboardTUI, Palette, UIState, _ANSI_RE, render_frame, vis_width
from app.tui.app import VK_DOWN, VK_RETURN, VK_SPACE, VK_UP, _windows_clipboard_writer, build_client_params
from app.tui.views import SETTING_COPY_CLIENT, SETTINGS_COUNT

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = REPO_ROOT / "Start-GeminiPool.ps1"
SYNTH_PORT = 18080
SYNTH_TOKEN = "0123456789abcdef" * 4
PROXY_ENV_NAMES = ("GPOOL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")

PS_EXE = shutil.which("powershell.exe") or shutil.which("powershell")
needs_windows_ps = pytest.mark.skipif(
    os.name != "nt" or not PS_EXE, reason="requires Windows PowerShell 5.1"
)


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


# ---------------- A3: pipe-only entry point never blocks on an interactive TTY ----------------


class _FakeTTY:
    def isatty(self) -> bool:
        return True

    def readline(self) -> str:  # pragma: no cover - must never be reached
        raise AssertionError("readline() must not be called on an interactive TTY")


def test_entry_tty_returns_2_immediately_with_bilingual_hint(monkeypatch, capsys):
    called = []

    async def _fake_serve(*args, **kwargs):  # pragma: no cover - must never be reached
        called.append(args)
        return 0

    monkeypatch.setattr(gpool_main, "_serve", _fake_serve)
    monkeypatch.setattr(gpool_main.sys, "argv", ["gpool"])
    monkeypatch.setattr(gpool_main.sys, "stdin", _FakeTTY())

    assert gpool_main.main() == 2
    err = capsys.readouterr().err
    assert "gpool.cmd" in err
    assert "Start-GeminiPool.ps1" in err
    assert "管道" in err
    assert not called


def test_entry_piped_json_payload_still_reaches_serve(monkeypatch):
    seen: list[tuple[int, dict, bool]] = []

    async def _fake_serve(port, payload, *, no_tui=False):
        seen.append((port, payload, no_tui))
        return 0

    payload = {"token": SYNTH_TOKEN, "accounts": [], "tui": False}
    monkeypatch.setattr(gpool_main, "_serve", _fake_serve)
    monkeypatch.setattr(gpool_main.sys, "argv", ["gpool", "--port", str(SYNTH_PORT), "--no-tui"])
    monkeypatch.setattr(gpool_main.sys, "stdin", io.StringIO(json.dumps(payload) + "\n"))

    assert gpool_main.main() == 0
    assert seen == [(SYNTH_PORT, payload, True)]


def test_entry_empty_or_invalid_pipe_keeps_exit_2(monkeypatch):
    async def _fake_serve(*args, **kwargs):  # pragma: no cover - must never be reached
        raise AssertionError("must not serve")

    monkeypatch.setattr(gpool_main, "_serve", _fake_serve)
    monkeypatch.setattr(gpool_main.sys, "argv", ["gpool"])
    monkeypatch.setattr(gpool_main.sys, "stdin", io.StringIO(""))
    assert gpool_main.main() == 2
    monkeypatch.setattr(gpool_main.sys, "stdin", io.StringIO("not-json\n"))
    assert gpool_main.main() == 2


def test_entry_tty_guard_on_real_console_subprocess_is_skipped_offline_probe_unaffected():
    # --offline-probe stays ahead of the TTY guard so CI/launcher probes keep working.
    src = (REPO_ROOT / "app" / "__main__.py").read_text(encoding="utf-8")
    probe_at = src.index("if args.offline_probe:")
    guard_at = src.index("stdin.isatty()")
    read_at = src.index("sys.stdin.readline()")
    assert probe_at < guard_at < read_at


# ---------------- C2: dashboard [4] settings "copy client params" ----------------


def _make_tui(writes: list[str], *, token: str = SYNTH_TOKEN, writer=None):
    pool = AccountPool(port=SYNTH_PORT)
    pool.add_slot("main", "p0", "t0", {})
    server = SimpleNamespace(should_exit=False)

    def _fake_writer(text: str) -> bool:
        writes.append(text)
        return True

    tui = DashboardTUI(pool, server, token=token, clipboard_writer=writer or _fake_writer)
    tui.ui.active_tab = 4
    tui.ui.selected_setting = SETTING_COPY_CLIENT
    return tui, pool, server


def test_copy_client_params_enter_triggers_writer_with_loopback_ip():
    writes: list[str] = []
    tui, _pool, server = _make_tui(writes)

    tui.handle_vk(VK_RETURN)

    assert writes == [build_client_params(SYNTH_PORT, SYNTH_TOKEN)]
    assert f"Base URL: http://127.0.0.1:{SYNTH_PORT}/v1" in writes[0]
    assert f"API Key: {SYNTH_TOKEN}" in writes[0]
    assert "localhost" not in writes[0]
    assert server.should_exit is False
    assert "已复制" in tui.ui.interactive_notice
    assert "127.0.0.1" in tui.ui.interactive_notice and "localhost" in tui.ui.interactive_notice
    assert SYNTH_TOKEN not in tui.ui.interactive_notice


def test_copy_client_params_space_never_triggers():
    writes: list[str] = []
    tui, _pool, server = _make_tui(writes)

    tui.handle_vk(VK_SPACE)
    tui.handle_key(" ")

    assert writes == []
    assert server.should_exit is False
    assert "Enter" in tui.ui.interactive_notice

    tui.handle_key("\r")
    assert len(writes) == 1


def test_copy_client_params_failure_and_missing_token_are_reported_without_token():
    writes: list[str] = []

    def _broken_writer(text: str) -> bool:
        raise OSError("clipboard busy")

    tui, _pool, _server = _make_tui(writes, writer=_broken_writer)
    tui.handle_vk(VK_RETURN)
    assert "复制失败" in tui.ui.interactive_notice
    assert SYNTH_TOKEN not in tui.ui.interactive_notice

    tui2, _pool2, _server2 = _make_tui(writes, token="")
    tui2.handle_vk(VK_RETURN)
    assert writes == []
    assert "复制失败" in tui2.ui.interactive_notice


def test_settings_cursor_wraps_over_six_items_and_add_refresh_unchanged():
    writes: list[str] = []
    tui, _pool, server = _make_tui(writes)
    # Item [5] "remove slot" was appended after the original five; their indices are unchanged.
    assert SETTINGS_COUNT == 6
    assert SETTING_COPY_CLIENT == 4
    tui.ui.selected_setting = 3
    tui.handle_vk(VK_DOWN)
    assert tui.ui.selected_setting == SETTING_COPY_CLIENT
    tui.handle_vk(VK_DOWN)
    assert tui.ui.selected_setting == 5
    tui.handle_vk(VK_DOWN)
    assert tui.ui.selected_setting == 0
    tui.handle_vk(VK_UP)
    assert tui.ui.selected_setting == 5
    tui.handle_vk(VK_UP)
    assert tui.ui.selected_setting == SETTING_COPY_CLIENT

    # Item [3] keeps its Enter-only add/renew behaviour.
    tui.ui.selected_setting = 3
    tui.handle_vk(VK_SPACE)
    assert server.should_exit is False
    tui.handle_vk(VK_RETURN)
    assert server.should_exit is True
    assert tui.exit_action == "add_refresh"
    assert writes == []


@pytest.mark.parametrize(("cols", "rows"), [(84, 24), (104, 28), (120, 35), (148, 46)])
def test_settings_view_copy_item_renders_in_bounds_without_token(cols: int, rows: int):
    writes: list[str] = []
    tui, pool, _server = _make_tui(writes)
    tui.handle_vk(VK_RETURN)
    assert writes

    frame = render_frame(pool.snapshot(include_model_fields=False), cols, rows, ui=tui.ui, pal=Palette(truecolor=True))
    lines = frame.split("\r\n")
    assert 1 <= len(lines) <= rows
    for ln in lines:
        assert vis_width(ln) <= cols
    plain = _strip_ansi(frame)
    assert SYNTH_TOKEN not in plain
    assert not re.search(r"[0-9a-f]{32}", plain), "token-like hex must never reach the screen"
    for title in ("多号轮流调度", "遇限自动切号", "立即同步网页额度", "添加或续期账号槽位", "复制客户端接入参数"):
        assert title in plain
    assert "[回车复制]" in plain
    assert "复制 Base URL 与 API Key 到剪贴板" in plain
    assert "已复制接入参数到剪贴板，客户端请填 127.0.0.1 勿填 localhost" in plain


def test_settings_view_short_body_drops_descriptions_instead_of_items():
    ui = UIState(active_tab=4, selected_setting=SETTING_COPY_CLIENT)
    pool = AccountPool(port=SYNTH_PORT)
    from app.tui.views import _render_settings_view

    lines = _render_settings_view(Palette(truecolor=True), pool.snapshot(include_model_fields=False), ui, 84, 9)
    plain = _strip_ansi("\n".join(lines))
    assert "复制客户端接入参数" in plain


def test_default_clipboard_writer_is_shell_free_clip_exe():
    src = (REPO_ROOT / "app" / "tui" / "app.py").read_text(encoding="utf-8")
    body = src[src.index("def _windows_clipboard_writer"):src.index("def build_client_params")]
    assert "shell=True" not in body
    assert "clip.exe" in body
    assert "System32" in body
    pool = AccountPool(port=SYNTH_PORT)
    tui = DashboardTUI(pool, SimpleNamespace(should_exit=False), token=SYNTH_TOKEN)
    assert tui._clipboard_writer is _windows_clipboard_writer


# ---------------- gpool.cmd / setup.ps1 ----------------


def test_gpool_cmd_exists_with_crlf_and_bypass_launch():
    cmd = REPO_ROOT / "gpool.cmd"
    assert cmd.is_file()
    data = cmd.read_bytes()
    assert b"\r\n" in data
    assert data.count(b"\n") == data.count(b"\r\n"), "gpool.cmd must use CRLF line endings"
    text = data.decode("ascii")
    assert text.lower().startswith("@echo off")
    assert 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-GeminiPool.ps1" %*' in text
    assert "exit /b %ERRORLEVEL%" in text


def test_setup_ps1_runtime_default_and_dev_switch():
    text = (REPO_ROOT / "scripts" / "setup.ps1").read_text(encoding="utf-8")
    assert "[switch] $Dev" in text
    assert '"${RepoRoot}[dev]"' in text
    assert '-e "${RepoRoot}"' in text
    dev_idx = text.index("if ($Dev) {")
    else_idx = text.index("} else {", dev_idx)
    assert dev_idx < text.index('-e "${RepoRoot}[dev]"') < else_idx < text.index('-e "${RepoRoot}"')
    assert "setup.ps1 -Dev" in text


# ---------------- PowerShell launcher helpers (offline, temp-dir isolated) ----------------


_PS_PRELUDE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$src = '__LAUNCHER__'
$tokens = $null; $errs = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($src, [ref]$tokens, [ref]$errs)
if ($errs.Count -ne 0) { throw ('AST errors: ' + $errs.Count) }
$fns = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
foreach ($fn in $fns) {
    if ($fn.Name -like '*-GPool*') { . ([ScriptBlock]::Create($fn.Extent.Text)) }
}
function Out-Result($obj) { Write-Output ('@@RESULT@@' + (ConvertTo-Json -InputObject $obj -Depth 10 -Compress)) }
"""


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in {n.upper() for n in PROXY_ENV_NAMES}}
    env.pop("GPOOL_OPENCODE_CONFIG", None)
    env.pop("GPOOL_TOKEN", None)
    if extra:
        env.update(extra)
    return env


def _run_ps_helpers(tmp_path: Path, body: str, env_extra: dict[str, str] | None = None):
    driver = tmp_path / f"driver_{uuid.uuid4().hex[:8]}.ps1"
    driver.write_text(_PS_PRELUDE.replace("__LAUNCHER__", str(LAUNCHER)) + body, encoding="utf-8-sig")
    proc = subprocess.run(
        [PS_EXE, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(driver)],
        capture_output=True,
        timeout=90,
        env=_clean_env(env_extra),
        cwd=str(tmp_path),
        check=False,
    )
    out = proc.stdout.decode("utf-8", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"stdout={out}\nstderr={err}"
    results = [json.loads(ln[len("@@RESULT@@"):]) for ln in out.splitlines() if ln.startswith("@@RESULT@@")]
    return results, out + err


def _make_junction(link: Path, target: Path) -> None:
    import _winapi

    target.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))


def _ps_quote(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


@needs_windows_ps
def test_ps_config_port_and_proxy_precedence(tmp_path: Path):
    sessions = tmp_path / ".sessions"
    sessions.mkdir()
    cfg = sessions / "config.json"
    cfg.write_text(
        json.dumps({
            "port": 18081,
            "proxy": "socks5h://127.0.0.1:18082",
            "proxy_prompt_dismissed": True,
            "token": SYNTH_TOKEN,
            "cookie": "synthetic-cookie-value",
        }),
        encoding="utf-8",
    )
    bad = sessions / "bad.json"
    bad.write_text(json.dumps({"port": 80, "proxy": "ftp://127.0.0.1:18082"}), encoding="utf-8")
    bad2 = sessions / "bad2.json"
    bad2.write_text(json.dumps({"port": "18083", "proxy": "http://host name:1"}), encoding="utf-8")
    broken = sessions / "broken.json"
    broken.write_text("{not json", encoding="utf-8")

    body = f"""
$c = Read-GPoolConfig -Path {_ps_quote(cfg)}
Out-Result @{{ keys = @($c.Keys | Sort-Object); port = $c['port']; proxy = $c['proxy']; dismissed = $c['proxy_prompt_dismissed'] }}
Out-Result @{{ explicit = (Resolve-GPoolPort -Explicit $true -CliPort {SYNTH_PORT} -Config $c -Default 48963);
               fromcfg = (Resolve-GPoolPort -Explicit $false -CliPort {SYNTH_PORT} -Config $c -Default 48963) }}
$b = Read-GPoolConfig -Path {_ps_quote(bad)}
$b2 = Read-GPoolConfig -Path {_ps_quote(bad2)}
$br = Read-GPoolConfig -Path {_ps_quote(broken)}
Out-Result @{{ bad = $b.Count; bad2 = $b2.Count; broken = $br.Count;
               def = (Resolve-GPoolPort -Explicit $false -CliPort {SYNTH_PORT} -Config $b -Default 48963) }}
$direct = Resolve-GPoolProxy -EnvProxy '' -Config @{{}}
$fromCfg = Resolve-GPoolProxy -EnvProxy (Get-GPoolEnvProxy) -Config $c
$env:HTTPS_PROXY = 'http://127.0.0.1:18084'
$fromEnv = Resolve-GPoolProxy -EnvProxy (Get-GPoolEnvProxy) -Config $c
Out-Result @{{ d = $direct.Source; c = $fromCfg.Source; cu = $fromCfg.Url; e = $fromEnv.Source; eu = $fromEnv.Url }}
"""
    results, _ = _run_ps_helpers(tmp_path, body)
    first, ports, invalid, proxies = results
    assert first["keys"] == ["port", "proxy", "proxy_prompt_dismissed"]
    assert first["port"] == 18081
    assert first["proxy"] == "socks5h://127.0.0.1:18082"
    assert first["dismissed"] is True
    assert ports == {"explicit": SYNTH_PORT, "fromcfg": 18081}
    assert invalid == {"bad": 0, "bad2": 0, "broken": 0, "def": 48963}
    assert proxies == {
        "d": "direct",
        "c": "config",
        "cu": "socks5h://127.0.0.1:18082",
        "e": "env",
        "eu": "http://127.0.0.1:18084",
    }


@needs_windows_ps
def test_ps_config_write_whitelists_fields_and_refuses_reparse_points(tmp_path: Path):
    sessions = tmp_path / ".sessions"
    cfg = sessions / "config.json"
    # Junction standing in for config.json, and a junctioned .sessions directory.
    jdir = tmp_path / "jsess"
    jdir.mkdir()
    jcfg = jdir / "config.json"
    _make_junction(jcfg, tmp_path / "elsewhere")
    jsessions = tmp_path / "linked_sessions"
    real_sessions = tmp_path / "real_sessions"
    _make_junction(jsessions, real_sessions)
    (real_sessions / "config.json").write_text(json.dumps({"port": 18081}), encoding="utf-8")
    big = tmp_path / "big" / "config.json"
    big.parent.mkdir()
    big.write_text(json.dumps({"port": 18081, "pad": "x" * 70000}), encoding="utf-8")

    body = f"""
Write-GPoolConfig -Path {_ps_quote(cfg)} -Config @{{ proxy = 'http://127.0.0.1:{SYNTH_PORT}'; port = 18081; proxy_prompt_dismissed = $true; token = '{SYNTH_TOKEN}'; cookie = 'x' }}
$r1 = Read-GPoolConfig -Path {_ps_quote(jcfg)}
$threw = $false
try {{ Write-GPoolConfig -Path {_ps_quote(jcfg)} -Config @{{ port = 18081 }} }} catch {{ $threw = $true }}
$r2 = Read-GPoolConfig -Path {_ps_quote(jsessions / 'config.json')}
$threw2 = $false
try {{ Write-GPoolConfig -Path {_ps_quote(jsessions / 'config.json')} -Config @{{ port = 18085 }} }} catch {{ $threw2 = $true }}
$r3 = Read-GPoolConfig -Path {_ps_quote(big)}
Out-Result @{{ junctionRead = $r1.Count; junctionWriteThrew = $threw; dirRead = $r2.Count; dirWriteThrew = $threw2; bigRead = $r3.Count;
               isReparse = (Test-GPoolReparsePoint {_ps_quote(jcfg)}); plainReparse = (Test-GPoolReparsePoint {_ps_quote(cfg)});
               missingReparse = (Test-GPoolReparsePoint {_ps_quote(tmp_path / 'missing' / 'x.json')}) }}
"""
    results, _ = _run_ps_helpers(tmp_path, body)
    raw = cfg.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "config.json must be UTF-8 without BOM"
    saved = json.loads(raw.decode("utf-8"))
    assert saved == {"proxy": f"http://127.0.0.1:{SYNTH_PORT}", "port": 18081, "proxy_prompt_dismissed": True}
    assert SYNTH_TOKEN not in raw.decode("utf-8")
    assert results == [{
        "junctionRead": 0,
        "junctionWriteThrew": True,
        "dirRead": 0,
        "dirWriteThrew": True,
        "bigRead": 0,
        "isReparse": True,
        "plainReparse": False,
        "missingReparse": False,
    }]
    assert json.loads((real_sessions / "config.json").read_text(encoding="utf-8")) == {"port": 18081}


@needs_windows_ps
def test_ps_system_proxy_string_parsing_and_readonly_registry_lookup(tmp_path: Path):
    cases = {
        f"127.0.0.1:{SYNTH_PORT}": f"http://127.0.0.1:{SYNTH_PORT}",
        f"http://127.0.0.1:{SYNTH_PORT}": f"http://127.0.0.1:{SYNTH_PORT}",
        f"http://127.0.0.1:{SYNTH_PORT}/": f"http://127.0.0.1:{SYNTH_PORT}",
        f"https=127.0.0.1:{SYNTH_PORT};http=127.0.0.1:18081": f"http://127.0.0.1:{SYNTH_PORT}",
        f"http=proxy.example:18081;https=proxy.example:{SYNTH_PORT};ftp=proxy.example:18082": f"http://proxy.example:{SYNTH_PORT}",
        f"http=127.0.0.1:{SYNTH_PORT}": f"http://127.0.0.1:{SYNTH_PORT}",
        f"socks=127.0.0.1:{SYNTH_PORT}": f"socks5://127.0.0.1:{SYNTH_PORT}",
        f"ftp=127.0.0.1:18081;socks=127.0.0.1:{SYNTH_PORT}": f"socks5://127.0.0.1:{SYNTH_PORT}",
        f" ; https=127.0.0.1:{SYNTH_PORT} ; ": f"http://127.0.0.1:{SYNTH_PORT}",
        "": "",
        "   ": "",
        "bad host:1": "",
        "ftp=127.0.0.1:18081": "",
    }
    lines = []
    for idx, (raw, _expected) in enumerate(cases.items()):
        quoted = "'" + raw.replace("'", "''") + "'"
        lines.append(f"$out['{idx}'] = ConvertFrom-GPoolWinProxyServer {quoted}")
    missing_key = f"HKCU:\\Software\\gpool-offline-test-{uuid.uuid4().hex}"
    body = "$out = @{}\n" + "\n".join(lines) + f"""
Out-Result $out
Out-Result @{{
    off = (Get-GPoolSystemProxyFromValues 0 '127.0.0.1:{SYNTH_PORT}');
    empty = (Get-GPoolSystemProxyFromValues 1 '');
    none = (Get-GPoolSystemProxyFromValues $null '127.0.0.1:{SYNTH_PORT}');
    on = (Get-GPoolSystemProxyFromValues 1 '127.0.0.1:{SYNTH_PORT}');
    missingKey = (Get-GPoolWindowsSystemProxy -KeyPath '{missing_key}');
    keyExists = (Test-Path -LiteralPath '{missing_key}')
}}
Out-Result @{{
    ok1 = (Test-GPoolProxyUrl 'socks5h://127.0.0.1:{SYNTH_PORT}');
    bad1 = (Test-GPoolProxyUrl 'ftp://127.0.0.1:{SYNTH_PORT}');
    bad2 = (Test-GPoolProxyUrl "http://127.0.0.1:{SYNTH_PORT}`t");
    bad3 = (Test-GPoolProxyUrl 'http://');
    masked = (Format-GPoolProxyDisplay 'http://user:secret@127.0.0.1:{SYNTH_PORT}')
}}
"""
    results, _ = _run_ps_helpers(tmp_path, body)
    parsed, values, validity = results
    for idx, expected in enumerate(cases.values()):
        assert parsed[str(idx)] == expected, list(cases)[idx]
    assert values == {
        "off": "",
        "empty": "",
        "none": "",
        "on": f"http://127.0.0.1:{SYNTH_PORT}",
        "missingKey": "",
        "keyExists": False,
    }
    assert validity == {
        "ok1": True,
        "bad1": False,
        "bad2": False,
        "bad3": False,
        "masked": f"http://***@127.0.0.1:{SYNTH_PORT}",
    }


def _run_launcher(tmp_path: Path, args: list[str], env_extra: dict[str, str]):
    pool_root = tmp_path / "pool"
    pool_root.mkdir(exist_ok=True)
    shutil.copy2(LAUNCHER, pool_root / "Start-GeminiPool.ps1")
    proc = subprocess.run(
        [PS_EXE, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
         str(pool_root / "Start-GeminiPool.ps1"), *args],
        capture_output=True,
        timeout=90,
        env=_clean_env(env_extra),
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
        check=False,
    )
    out = proc.stdout.decode("utf-8", errors="replace") + proc.stdout.decode("gbk", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace") + proc.stderr.decode("gbk", errors="replace")
    return proc.returncode, out, err, pool_root


LIVE_MODEL_IDS = ("gemini-auto", "gemini-helium", "gemini-neon", "gemini-carbon")


class _ModelsHandler(BaseHTTPRequestHandler):
    """Loopback stand-in for the gateway's GET /v1/models (OpenAI list shape the gateway itself returns)."""

    def log_message(self, format, *args):  # pragma: no cover - quiet test logs
        return

    def do_GET(self):
        server = self.server
        with server.lock:
            server.requests.append({"path": self.path, "auth": self.headers.get("Authorization")})
        if server.delay:
            time.sleep(server.delay)
        if self.path != "/v1/models":
            status, ctype, body = 404, "application/json", b"{}"
        else:
            status, ctype, body = server.status, server.content_type, server.body
        try:
            self.send_response(status)
            if ctype is not None:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass


def models_body(ids) -> bytes:
    data = [{"id": i, "object": "model", "created": 0, "owned_by": "gemini"} for i in ids]
    return json.dumps({"object": "list", "data": data}).encode("utf-8")


@contextmanager
def serve_models(ids=LIVE_MODEL_IDS, *, status=200, content_type="application/json", body=None, delay=0.0):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ModelsHandler)
    server.daemon_threads = True
    server.lock = threading.Lock()
    server.requests = []
    server.status, server.content_type, server.delay = status, content_type, delay
    server.body = models_body(ids) if body is None else body
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.fixture()
def models_port():
    with serve_models() as server:
        yield server.server_address[1]


@needs_windows_ps
def test_ps_setup_opencode_merges_incrementally_with_backup_and_no_token_echo(tmp_path: Path, models_port: int):
    oc_dir = tmp_path / "home" / ".config" / "opencode"
    oc_dir.mkdir(parents=True)
    oc = oc_dir / "opencode.json"
    original = {
        "$schema": "https://example.invalid/config.json",
        "model": "other/model-x",
        "theme": "custom-theme",
        "plugin": ["plugin-a"],
        "instructions": [],
        "providers": {
            "other": {
                "name": "Other",
                "settings": {"baseURL": "http://127.0.0.1:18081/v1", "apiKey": "other-key"},
                "models": {"m1": {"name": "M1", "limit": {"context": 1000, "output": 10}}},
            }
        },
        "custom": {"nested": {"flag": True, "list": [1, 2, 3]}},
    }
    original_bytes = json.dumps(original, indent=2).encode("utf-8")
    oc.write_bytes(original_bytes)

    rc, out, err, pool_root = _run_launcher(
        tmp_path,
        ["-SetupOpenCode", "-Port", str(models_port)],
        {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)},
    )
    assert rc == 0, out + err
    assert SYNTH_TOKEN not in out and SYNTH_TOKEN not in err
    assert (oc_dir / "opencode.json.bak").read_bytes() == original_bytes
    assert not (pool_root / ".sessions").exists(), "env token path must not create local state"
    assert not (pool_root / ".venv").exists()

    raw = oc.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    merged = json.loads(raw.decode("utf-8"))
    assert merged["model"] == "other/model-x"
    assert merged["small_model"] == "gemini-web/gemini-auto"
    for key in ("$schema", "theme", "plugin", "instructions", "custom"):
        assert merged[key] == original[key], key
    assert merged["providers"]["other"] == original["providers"]["other"]
    gw = merged["providers"]["gemini-web"]
    assert gw["settings"] == {
        "baseURL": f"http://127.0.0.1:{models_port}/v1",
        "apiKey": SYNTH_TOKEN,
        "timeout": False,
        "headerTimeout": False,
        "chunkTimeout": False,
    }
    assert list(gw["models"]) == list(LIVE_MODEL_IDS)
    assert gw["models"]["gemini-helium"]["capabilities"] == {"tools": True}

    # Re-running is idempotent and keeps user extras inside gemini-web itself.
    merged["providers"]["gemini-web"]["models"]["my-extra"] = {"name": "Extra"}
    oc.write_text(json.dumps(merged), encoding="utf-8")
    rc2, out2, err2, _ = _run_launcher(
        tmp_path,
        ["-SetupOpenCode", "-Port", str(models_port)],
        {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)},
    )
    assert rc2 == 0, out2 + err2
    assert SYNTH_TOKEN not in out2 and SYNTH_TOKEN not in err2
    again = json.loads(oc.read_text(encoding="utf-8"))
    assert "my-extra" in again["providers"]["gemini-web"]["models"]
    assert again["providers"]["other"] == original["providers"]["other"]


@needs_windows_ps
def test_ps_setup_opencode_creates_new_file_without_backup(tmp_path: Path, models_port: int):
    oc = tmp_path / "fresh" / "opencode" / "opencode.json"
    rc, out, err, _ = _run_launcher(
        tmp_path,
        ["-SetupOpenCode", "-Port", str(models_port)],
        {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)},
    )
    assert rc == 0, out + err
    assert SYNTH_TOKEN not in out and SYNTH_TOKEN not in err
    assert not (oc.parent / "opencode.json.bak").exists()
    data = json.loads(oc.read_text(encoding="utf-8"))
    assert data["model"] == "gemini-web/gemini-auto"
    assert data["small_model"] == "gemini-web/gemini-auto"
    assert list(data["providers"]["gemini-web"]["models"]) == list(LIVE_MODEL_IDS)
    assert data["providers"]["gemini-web"]["settings"]["baseURL"] == f"http://127.0.0.1:{models_port}/v1"


@needs_windows_ps
@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '"just a string"', ""])
def test_ps_setup_opencode_refuses_invalid_json_without_touching_file(tmp_path: Path, content: str, models_port: int):
    oc = tmp_path / "oc" / "opencode.json"
    oc.parent.mkdir()
    oc.write_text(content, encoding="utf-8")
    before = oc.read_bytes()
    rc, out, err, _ = _run_launcher(
        tmp_path,
        ["-SetupOpenCode", "-Port", str(models_port)],
        {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)},
    )
    assert rc != 0
    assert "JSON" in out + err
    assert oc.read_bytes() == before
    assert not (oc.parent / "opencode.json.bak").exists()
    assert SYNTH_TOKEN not in out and SYNTH_TOKEN not in err


@needs_windows_ps
def test_ps_setup_opencode_refuses_reparse_point_directory(tmp_path: Path, models_port: int):
    real = tmp_path / "real_oc"
    link = tmp_path / "linked_oc"
    _make_junction(link, real)
    oc = link / "opencode.json"
    rc, out, err, _ = _run_launcher(
        tmp_path,
        ["-SetupOpenCode", "-Port", str(models_port)],
        {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)},
    )
    assert rc != 0
    assert list(real.iterdir()) == []
    assert SYNTH_TOKEN not in out and SYNTH_TOKEN not in err


@needs_windows_ps
def test_ps_missing_venv_bootstraps_via_setup_and_reports_failure(tmp_path: Path):
    pool_root = tmp_path / "pool"
    (pool_root / "scripts").mkdir(parents=True)
    marker = tmp_path / "setup-called.txt"
    (pool_root / "scripts" / "setup.ps1").write_text(
        f"Set-Content -LiteralPath {_ps_quote(marker)} -Value 'called'\r\n"
        "$global:LASTEXITCODE = 7\r\n"
        "throw 'synthetic setup failure'\r\n",
        encoding="utf-8",
    )

    # -ShowToken keeps returning before the .venv check (no bootstrap side effects).
    rc0, out0, _err0, _ = _run_launcher(tmp_path, ["-ShowToken"], {"GPOOL_TOKEN": SYNTH_TOKEN})
    assert rc0 == 0
    assert out0.splitlines()[0].strip() == SYNTH_TOKEN
    assert not marker.exists()

    rc, out, err, _ = _run_launcher(tmp_path, ["-NoTui", "-Port", str(SYNTH_PORT)], {"GPOOL_TOKEN": SYNTH_TOKEN})
    assert rc != 0
    assert marker.exists(), "missing .venv must trigger scripts\\setup.ps1"
    combined = out + err
    assert "synthetic setup failure" in combined
    assert "ExitCode=7" in combined
    assert SYNTH_TOKEN not in combined


@needs_windows_ps
def test_ps_proxy_param_persists_and_direct_clears(tmp_path: Path, models_port: int):
    pool_root = tmp_path / "pool"
    env = {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(tmp_path / "oc" / "opencode.json")}
    # Combine with -SetupOpenCode so the launcher exits before the gateway/bootstrap stage.
    rc, out, err, _ = _run_launcher(
        tmp_path, ["-Proxy", f"http://127.0.0.1:{SYNTH_PORT}", "-SetupOpenCode", "-Port", str(models_port)], env
    )
    assert rc == 0, out + err
    cfg = pool_root / ".sessions" / "config.json"
    assert json.loads(cfg.read_text(encoding="utf-8")) == {"proxy": f"http://127.0.0.1:{SYNTH_PORT}"}

    rc2, out2, err2, _ = _run_launcher(tmp_path, ["-Proxy", "direct", "-SetupOpenCode", "-Port", str(models_port)], env)
    assert rc2 == 0, out2 + err2
    assert json.loads(cfg.read_text(encoding="utf-8")) == {"proxy_prompt_dismissed": True}

    rc3, _out3, _err3, _ = _run_launcher(tmp_path, ["-Proxy", "ftp://127.0.0.1:1", "-SetupOpenCode"], env)
    assert rc3 != 0
    assert json.loads(cfg.read_text(encoding="utf-8")) == {"proxy_prompt_dismissed": True}
    assert not (pool_root / ".sessions" / ".token.sec").exists()


def test_ps_launcher_static_contract():
    text = LAUNCHER.read_text(encoding="utf-8-sig")
    assert '$PSBoundParameters.ContainsKey("Port")' in text
    assert "[switch] $SetupOpenCode" in text
    assert "[string] $Proxy" in text
    assert "ExitCode=11" in text and "Invoke-SystemProxyOffer" in text
    assert "是否将其保存为 gpool 上游代理？[Y/n]" in text
    assert 'Join-Path $PoolRoot "scripts\\setup.ps1"' in text
    assert "GPOOL_OPENCODE_CONFIG" in text
    # Registry access stays read-only.
    assert not re.search(r"(Set|New|Remove)-ItemProperty", text)
    # CopyToken/ShowToken keep returning before the .venv check / bootstrap.
    assert text.index("if ($ShowToken) {") < text.index("if (-not (Test-Path -LiteralPath $PythonExe))")
    # PS7-only operators are not allowed (Windows PowerShell 5.1 compatibility).
    code_lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not any(" ?? " in ln or "?." in ln for ln in code_lines)


# ---------------- Round-1 rework regressions (G1 / G2 / S1 / S2 / S3) ----------------

PWSH_EXE = shutil.which("pwsh.exe") or shutil.which("pwsh")
needs_windows_ps_and_pwsh = pytest.mark.skipif(
    os.name != "nt" or not PS_EXE or not PWSH_EXE,
    reason="requires Windows PowerShell 5.1 and PowerShell 7 (pwsh)",
)
TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace") + data.decode("gbk", errors="replace")


def _make_pool_copy(tmp_path: Path) -> Path:
    pool_root = tmp_path / "pool"
    pool_root.mkdir(exist_ok=True)
    shutil.copy2(LAUNCHER, pool_root / "Start-GeminiPool.ps1")
    shutil.copy2(REPO_ROOT / "gpool.cmd", pool_root / "gpool.cmd")
    return pool_root


def _first_token_line(text: str) -> str:
    for ln in text.splitlines():
        if TOKEN_RE.match(ln.strip()):
            return ln.strip()
    return ""


def _ps7_module_dir() -> str:
    proc = subprocess.run(
        [PWSH_EXE, "-NoProfile", "-NonInteractive", "-Command", "[Console]::Out.Write($PSHOME)"],
        capture_output=True,
        timeout=60,
        check=True,
    )
    home = proc.stdout.decode("utf-8", errors="replace").strip()
    assert home, "pwsh must report $PSHOME"
    return str(Path(home) / "Modules")


@needs_windows_ps_and_pwsh
def test_g1_gpool_cmd_from_pwsh7_uses_real_dpapi_without_env_token(tmp_path: Path, models_port: int):
    pool_root = _make_pool_copy(tmp_path)
    oc = tmp_path / "oc" / "opencode.json"
    env = _clean_env({"GPOOL_OPENCODE_CONFIG": str(oc)})
    cmd_path = _ps_quote(pool_root / "gpool.cmd")

    def _run(args: str):
        proc = subprocess.run(
            [PWSH_EXE, "-NoProfile", "-NonInteractive", "-Command", f"& {cmd_path} {args}; exit $LASTEXITCODE"],
            capture_output=True,
            timeout=120,
            env=env,
            cwd=str(tmp_path),
            stdin=subprocess.DEVNULL,
            check=False,
        )
        return proc.returncode, _decode(proc.stdout) + _decode(proc.stderr)

    rc, out = _run(f"-SetupOpenCode -Port {models_port}")
    assert rc == 0, out
    assert "CouldNotAutoloadMatchingModule" not in out
    assert (pool_root / ".sessions" / ".token.sec").is_file(), "DPAPI token file must be created"
    api_key = json.loads(oc.read_text(encoding="utf-8"))["providers"]["gemini-web"]["settings"]["apiKey"]
    assert TOKEN_RE.match(api_key)
    assert api_key not in out, "token must never be echoed by -SetupOpenCode"

    rc2, out2 = _run("-ShowToken")
    assert rc2 == 0, out2
    assert "无法解密" not in out2
    assert _first_token_line(out2) == api_key


@needs_windows_ps_and_pwsh
def test_g1_launcher_under_inherited_ps7_module_path_decrypts_with_dpapi(tmp_path: Path):
    pool_root = _make_pool_copy(tmp_path)
    inherited = os.environ.get("PSModulePath", "")
    env = _clean_env({"PSModulePath": _ps7_module_dir() + (";" + inherited if inherited else "")})

    def _run():
        proc = subprocess.run(
            [PS_EXE, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
             str(pool_root / "Start-GeminiPool.ps1"), "-ShowToken"],
            capture_output=True,
            timeout=120,
            env=env,
            cwd=str(tmp_path),
            stdin=subprocess.DEVNULL,
            check=False,
        )
        return proc.returncode, _decode(proc.stdout) + _decode(proc.stderr)

    rc, out = _run()
    assert rc == 0, out
    first = _first_token_line(out)
    assert first, out
    assert (pool_root / ".sessions" / ".token.sec").is_file()
    rc2, out2 = _run()
    assert rc2 == 0, out2
    assert "无法解密" not in out2
    assert _first_token_line(out2) == first


def test_g1_gpool_cmd_isolates_ps_module_path():
    text = (REPO_ROOT / "gpool.cmd").read_bytes().decode("ascii")
    lines = [ln.strip().lower() for ln in text.splitlines()]
    assert "setlocal" in lines
    assert 'set "psmodulepath="' in lines
    launch = next(i for i, ln in enumerate(lines) if ln.startswith("powershell.exe"))
    assert lines.index("setlocal") < lines.index('set "psmodulepath="') < launch
    src = LAUNCHER.read_text(encoding="utf-8-sig")
    assert "$PSVersionTable.PSEdition -eq 'Desktop'" in src
    assert "Import-Module (Join-Path $PSHOME 'Modules\\Microsoft.PowerShell.Security') -ErrorAction Stop" in src
    assert src.index("Import-Module (Join-Path $PSHOME") < src.index("function Unprotect-DpapiFile")


_FAKE_APP_MAIN = '''import json
import os
import sys

sys.stdin.readline()
with open("child_env.jsonl", "a", encoding="utf-8") as fh:
    fh.write(json.dumps({k: os.environ.get(k) for k in ("GPOOL_PROXY", "HTTPS_PROXY", "HTTP_PROXY")}) + "\\n")
sys.exit(0)
'''


def _make_fake_gateway_pool(tmp_path: Path) -> Path:
    """Pool copy whose .venv python runs a stub ``app`` that only records its proxy env."""
    pool_root = _make_pool_copy(tmp_path)
    subprocess.run(
        [os.sys.executable, "-m", "venv", "--without-pip", str(pool_root / ".venv")],
        check=True,
        timeout=180,
        capture_output=True,
    )
    assert (pool_root / ".venv" / "Scripts" / "python.exe").is_file()
    (pool_root / "app").mkdir()
    (pool_root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (pool_root / "app" / "__main__.py").write_text(_FAKE_APP_MAIN, encoding="utf-8")
    (pool_root / ".sessions").mkdir()
    return pool_root


@needs_windows_ps
def test_g2_same_process_proxy_then_direct_never_leaks_env_and_goes_direct(tmp_path: Path):
    pool_root = _make_fake_gateway_pool(tmp_path)
    launcher = _ps_quote(pool_root / "Start-GeminiPool.ps1")
    sec = _ps_quote(pool_root / ".sessions" / "main.sec")
    proxy = f"http://127.0.0.1:{SYNTH_PORT}"
    body = f"""
Import-Module (Join-Path $PSHOME 'Modules\\Microsoft.PowerShell.Security') -ErrorAction Stop
$enc = ConvertTo-SecureString -String 'synthetic-cookie-value' -AsPlainText -Force | ConvertFrom-SecureString
Set-Content -LiteralPath {sec} -Value $enc -Encoding ASCII -NoNewline
$seen = @{{ before = $env:GPOOL_PROXY }}
& {launcher} -Proxy '{proxy}' -NoTui -Port {SYNTH_PORT}
$seen['afterProxy'] = $env:GPOOL_PROXY
& {launcher} -NoTui -Port {SYNTH_PORT}
$seen['afterConfig'] = $env:GPOOL_PROXY
& {launcher} -Proxy 'direct' -NoTui -Port {SYNTH_PORT}
$seen['afterDirect'] = $env:GPOOL_PROXY
Out-Result $seen
"""
    env = _clean_env({"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(tmp_path / "oc" / "opencode.json")})
    env.pop("PSModulePath", None)
    driver = tmp_path / "driver_g2.ps1"
    driver.write_text(_PS_PRELUDE.replace("__LAUNCHER__", str(LAUNCHER)) + body, encoding="utf-8-sig")
    proc = subprocess.run(
        [PS_EXE, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(driver)],
        capture_output=True,
        timeout=180,
        env=env,
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
        check=False,
    )
    out = _decode(proc.stdout) + _decode(proc.stderr)
    assert proc.returncode == 0, out
    results = [json.loads(ln[len("@@RESULT@@"):]) for ln in proc.stdout.decode("utf-8", "replace").splitlines()
               if ln.startswith("@@RESULT@@")]
    assert results == [{"before": None, "afterProxy": None, "afterConfig": None, "afterDirect": None}]
    assert "当前进程仍设置了代理环境变量" not in out
    assert SYNTH_TOKEN not in out

    records = [json.loads(ln) for ln in (pool_root / "child_env.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["GPOOL_PROXY"] for r in records] == [proxy, proxy, None]
    assert all(r["HTTPS_PROXY"] is None and r["HTTP_PROXY"] is None for r in records)
    assert json.loads((pool_root / ".sessions" / "config.json").read_text(encoding="utf-8")) == {
        "proxy_prompt_dismissed": True
    }


def test_g2_launcher_never_writes_process_proxy_env():
    src = LAUNCHER.read_text(encoding="utf-8-sig")
    assert not re.search(r"\$env:GPOOL_PROXY\s*=", src)
    assert not re.search(r"SetEnvironmentVariable\(\s*['\"]GPOOL_PROXY", src)
    gw = src[src.index("function Start-PoolGateway"):]
    gw = gw[:gw.index("\n}\n") if "\n}\n" in gw else gw.index("\r\n}\r\n")]
    assert '$psi.EnvironmentVariables["GPOOL_PROXY"]' in gw


@needs_windows_ps
def test_s1_legacy_singular_provider_config_is_refused_untouched(tmp_path: Path, models_port: int):
    oc = tmp_path / "oc" / "opencode.json"
    oc.parent.mkdir()
    legacy = {
        "$schema": "https://example.invalid/config.json",
        "provider": {"other": {"npm": "@ai-sdk/openai-compatible", "options": {"baseURL": "http://127.0.0.1:18081/v1"}}},
        "model": "other/m1",
    }
    oc.write_text(json.dumps(legacy, indent=2), encoding="utf-8")
    before = oc.read_bytes()
    rc, out, err, _ = _run_launcher(
        tmp_path,
        ["-SetupOpenCode", "-Port", str(models_port)],
        {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)},
    )
    assert rc != 0
    assert "1.x" in out + err
    assert oc.read_bytes() == before
    assert not (oc.parent / "opencode.json.bak").exists()
    assert not (oc.parent / "opencode.json.gpool.tmp").exists()
    assert SYNTH_TOKEN not in out and SYNTH_TOKEN not in err

    # Both keys present: the v2 "providers" object is merged as usual, "provider" kept verbatim.
    both = dict(legacy, providers={})
    oc.write_text(json.dumps(both), encoding="utf-8")
    rc2, out2, err2, _ = _run_launcher(
        tmp_path,
        ["-SetupOpenCode", "-Port", str(models_port)],
        {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)},
    )
    assert rc2 == 0, out2 + err2
    merged = json.loads(oc.read_text(encoding="utf-8"))
    assert merged["provider"] == legacy["provider"]
    assert "gemini-web" in merged["providers"]


@needs_windows_ps
def test_s1_has_provider_detects_singular_and_plural_gemini_web(tmp_path: Path):
    files = {
        "legacy_gw": {"provider": {"gemini-web": {"npm": "@ai-sdk/openai-compatible"}}},
        "legacy_other": {"provider": {"other": {}}},
        "v2_gw": {"providers": {"gemini-web": {}}},
        "v2_other": {"providers": {"other": {}}},
        "empty": {},
    }
    lines = ["$o = @{}"]
    for name, data in files.items():
        p = tmp_path / f"{name}.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        lines.append(f"$o['{name}'] = (Test-GPoolOpenCodeHasProvider -Path {_ps_quote(p)})")
    lines.append(f"$o['missing'] = (Test-GPoolOpenCodeHasProvider -Path {_ps_quote(tmp_path / 'missing.json')})")
    lines.append("Out-Result $o")
    results, _ = _run_ps_helpers(tmp_path, "\n".join(lines) + "\n")
    assert results == [{
        "legacy_gw": True,
        "legacy_other": False,
        "v2_gw": True,
        "v2_other": False,
        "empty": False,
        "missing": False,
    }]


@needs_windows_ps
def test_s2_relative_opencode_path_resolves_against_ps_location(tmp_path: Path, models_port: int):
    pool_root = _make_pool_copy(tmp_path)
    sub = tmp_path / "work"
    sub.mkdir()
    launcher = _ps_quote(pool_root / "Start-GeminiPool.ps1")
    # PowerShell's location moves to .\work while the process current directory stays at tmp_path.
    body = f"""
Set-Location -LiteralPath {_ps_quote(sub)}
& {launcher} -SetupOpenCode -Port {models_port}
$j = Get-Content -LiteralPath rel_oc.json -Raw | ConvertFrom-Json
$j.providers.'gemini-web'.settings.baseURL = 'http://127.0.0.1:1/v1'
[System.IO.File]::WriteAllText((Join-Path (Get-Location).Path 'rel_oc.json'), (ConvertTo-Json -InputObject $j -Depth 64))
& {launcher} -SetupOpenCode -Port {models_port}
Out-Result @{{ pwd = (Get-Location).Path; cwd = [Environment]::CurrentDirectory }}
"""
    results, out = _run_ps_helpers(
        tmp_path, body, {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": "rel_oc.json"}
    )
    assert results[0]["pwd"] != results[0]["cwd"]
    target = sub / "rel_oc.json"
    assert target.is_file(), out
    assert (sub / "rel_oc.json.bak").is_file(), "second run must merge the same resolved file"
    assert "127.0.0.1:1/v1" in (sub / "rel_oc.json.bak").read_text(encoding="utf-8")
    assert not (tmp_path / "rel_oc.json").exists()
    assert not (tmp_path / "rel_oc.json.gpool.tmp").exists()
    assert not (sub / "rel_oc.json.gpool.tmp").exists()
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["providers"]["gemini-web"]["settings"]["baseURL"] == f"http://127.0.0.1:{models_port}/v1"
    assert SYNTH_TOKEN not in out


@needs_windows_ps
def test_s2_missing_dirs_under_ancestor_junction_are_refused(tmp_path: Path, models_port: int):
    real = tmp_path / "real_target"
    link = tmp_path / "linked"
    _make_junction(link, real)
    oc = link / "new1" / "new2" / "opencode.json"
    rc, out, err, _ = _run_launcher(
        tmp_path,
        ["-SetupOpenCode", "-Port", str(models_port)],
        {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)},
    )
    assert rc != 0
    assert "符号链接" in out + err
    assert list(real.iterdir()) == [], "nothing may be created through the ancestor junction"
    assert SYNTH_TOKEN not in out and SYNTH_TOKEN not in err

    cfg = link / "s1" / "config.json"
    body = f"""
$threw = $false
try {{ Write-GPoolConfig -Path {_ps_quote(cfg)} -Config @{{ port = 18081 }} }} catch {{ $threw = $true }}
$plain = {_ps_quote(tmp_path / 'plain_parent' / 'deeper' / 'config.json')}
Write-GPoolConfig -Path $plain -Config @{{ port = 18081 }}
Out-Result @{{ threw = $threw; plainOk = (Test-Path -LiteralPath $plain -PathType Leaf) }}
"""
    results, _ = _run_ps_helpers(tmp_path, body)
    assert results == [{"threw": True, "plainOk": True}]
    assert list(real.iterdir()) == []


@needs_windows_ps
def test_s2_failed_move_removes_plaintext_temp_file(tmp_path: Path, models_port: int):
    oc = tmp_path / "oc" / "opencode.json"
    oc.parent.mkdir()
    original = json.dumps({"providers": {"other": {}}}).encode("utf-8")
    oc.write_bytes(original)
    # Hold the target open without FILE_SHARE_DELETE so replacing it fails mid-write.
    with open(oc, "rb"):
        rc, out, err, _ = _run_launcher(
            tmp_path,
            ["-SetupOpenCode", "-Port", str(models_port)],
            {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)},
        )
    assert rc != 0, out + err
    assert not (oc.parent / "opencode.json.gpool.tmp").exists(), "temp file with the API key must be removed"
    assert oc.read_bytes() == original
    assert SYNTH_TOKEN not in out and SYNTH_TOKEN not in err


def test_s3_gitattributes_pins_cmd_crlf():
    attrs = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.cmd text eol=crlf" in [ln.strip() for ln in attrs.splitlines()]
    data = (REPO_ROOT / "gpool.cmd").read_bytes()
    assert data.count(b"\n") == data.count(b"\r\n"), "checked-out gpool.cmd must use CRLF"
    git = shutil.which("git")
    if not git or not (REPO_ROOT / ".git").exists():
        return
    proc = subprocess.run(
        [git, "check-attr", "text", "eol", "--", "gpool.cmd"],
        cwd=str(REPO_ROOT), capture_output=True, text=True, check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        assert "gpool.cmd: text: set" in proc.stdout
        assert "gpool.cmd: eol: crlf" in proc.stdout
