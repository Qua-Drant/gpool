"""Offline regression tests for dual-theme (light/dark) TUI palette, probing, and live toggle."""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import hashlib
import io
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

import app.tui.app as tui_app
import app.tui.theme as theme_mod
from app.gemini_service import SessionState
from app.pool import AccountPool
from app.tui import (
    MAX_COLS,
    MAX_ROWS,
    MIN_COLS,
    MIN_ROWS,
    THEME_DARK,
    THEME_LIGHT,
    DashboardTUI,
    Palette,
    UIState,
    _ANSI_RE,
    detect_env_theme,
    probe_terminal_theme,
    render_frame,
    vis_width,
)
from app.tui.theme import (
    detect_colorfgbg_theme,
    is_light_rgb,
    normalize_theme,
    parse_osc11_response,
)
from app.tui.widgets import _LOGO_CACHE, progress_bar, render_3d_logo

REPO_ROOT = Path(__file__).resolve().parent.parent


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _sample_pool() -> AccountPool:
    pool = AccountPool(port=48963)
    s1 = pool.add_slot("main", "p1", "t1", {})
    s2 = pool.add_slot("alt1", "p2", "t2", {})
    s1.service.state = SessionState.ACTIVE
    s1.service.tier_label = "PRO"
    s2.service.state = SessionState.ACTIVE
    s2.service.tier_label = "ULTRA"
    pool.append_log(
        method="POST",
        path="/v1/chat/completions",
        account="main",
        model="gemini-4-hydrogen",
        status_code=200,
        status_text="ok",
        latency_s=1.2,
        tokens_est=240,
    )
    return pool


# ---------------- OSC 11 / COLORFGBG / GPOOL_THEME parsing & precedence ----------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("\x1b]11;rgb:ffff/ffff/ffff\x07", (1.0, 1.0, 1.0)),
        ("\x1b]11;rgb:0000/0000/0000\x1b\\", (0.0, 0.0, 0.0)),
        ("noise\x1b]11;rgb:fa/fa/fa\x07\x1b[?61;4c", (250 / 255, 250 / 255, 250 / 255)),
        ("\x1b]11;rgb:f/f/f\x07", (1.0, 1.0, 1.0)),
        ("\x1b]11;rgb:0c0c/0c0c/0c0c\x07", (0x0C0C / 0xFFFF, 0x0C0C / 0xFFFF, 0x0C0C / 0xFFFF)),
        ("\x1b[?61;4c", None),
        ("", None),
        ("garbage", None),
        # Truncated replies without an explicit BEL / ST terminator are never trusted.
        ("\x1b]11;rgb:0000/0000/f", None),
        ("\x1b]11;rgb:fafa/fafa/fa", None),
        ("\x1b]11;rgb:ffff/ffff/ffff", None),
        ("\x1b]11;rgb:ffff/ffff/ffff\x1b", None),
    ],
)
def test_parse_osc11_response(raw: str, expected: tuple[float, float, float] | None):
    got = parse_osc11_response(raw)
    if expected is None:
        assert got is None
    else:
        assert got is not None
        assert got == pytest.approx(expected, abs=1e-4)


@pytest.mark.parametrize(
    ("rgb", "expected_light"),
    [
        ((1.0, 1.0, 1.0), True),              # Pure white
        ((0.98, 0.98, 0.98), True),           # One Half Light
        ((0.99, 0.96, 0.89), True),           # Solarized Light
        ((0.75, 0.75, 0.75), True),           # Classic light conhost
        ((0.0, 0.0, 0.0), False),             # Pure black
        ((0.05, 0.07, 0.10), False),          # Dark slate
        ((0.16, 0.17, 0.20), False),          # One Dark
    ],
)
def test_is_light_rgb_classification(rgb: tuple[float, float, float], expected_light: bool):
    assert is_light_rgb(*rgb) is expected_light


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0;15", THEME_LIGHT),
        ("0;7", THEME_LIGHT),
        ("0;default;15", THEME_LIGHT),
        ("15;0", THEME_DARK),
        ("7;8", THEME_DARK),
        ("15;default;0", THEME_DARK),
        ("", None),
        ("bad", None),
        ("0;99", None),
    ],
)
def test_detect_colorfgbg_theme(raw: str, expected: str | None):
    assert detect_colorfgbg_theme(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("light", THEME_LIGHT),
        (" LIGHT ", THEME_LIGHT),
        ("dark", THEME_DARK),
        ("Dark", THEME_DARK),
        ("auto", None),
        ("", None),
        ("solarized", None),
    ],
)
def test_normalize_theme(raw: str, expected: str | None):
    assert normalize_theme(raw) == expected


def test_detect_env_theme_priority():
    assert detect_env_theme(env={"GPOOL_THEME": "light", "COLORFGBG": "15;0"}) == THEME_LIGHT
    assert detect_env_theme(env={"GPOOL_THEME": "dark", "COLORFGBG": "0;15"}) == THEME_DARK
    assert detect_env_theme(env={"GPOOL_THEME": "auto", "COLORFGBG": "0;15"}) == THEME_LIGHT
    assert detect_env_theme(env={"COLORFGBG": "0;15"}) == THEME_LIGHT
    assert detect_env_theme(env={"COLORFGBG": "15;0"}) == THEME_DARK
    assert detect_env_theme(env={}) == THEME_DARK


def test_probe_terminal_theme_precedence_and_fallbacks():
    osc_calls = [0]

    def spy_osc_light() -> str:
        osc_calls[0] += 1
        return "\x1b]11;rgb:ffff/ffff/ffff\x07\x1b[?1;0c"

    def spy_osc_dark() -> str:
        osc_calls[0] += 1
        return "\x1b]11;rgb:0c0c/0c0c/0c0c\x1b\\\x1b[?1;0c"

    def spy_osc_empty() -> str:
        osc_calls[0] += 1
        return "\x1b[?1;0c"

    # 1. Explicit GPOOL_THEME short-circuits OSC 11 completely
    assert probe_terminal_theme(env={"GPOOL_THEME": "dark"}, osc11_query=spy_osc_light) == THEME_DARK
    assert osc_calls[0] == 0
    assert probe_terminal_theme(env={"GPOOL_THEME": "light"}, osc11_query=spy_osc_dark) == THEME_LIGHT
    assert osc_calls[0] == 0

    # 2. OSC 11 overrides stale COLORFGBG when GPOOL_THEME is auto/unset
    assert (
        probe_terminal_theme(
            env={"GPOOL_THEME": "auto", "COLORFGBG": "15;0"},
            osc11_query=spy_osc_light,
            conhost_bg_rgb=lambda: (0.0, 0.0, 0.0),
        )
        == THEME_LIGHT
    )
    assert osc_calls[0] == 1

    assert (
        probe_terminal_theme(
            env={"COLORFGBG": "0;15"},
            osc11_query=spy_osc_dark,
            conhost_bg_rgb=lambda: (1.0, 1.0, 1.0),
        )
        == THEME_DARK
    )

    # 3. OSC 11 unavailable -> COLORFGBG fallback
    assert (
        probe_terminal_theme(
            env={"COLORFGBG": "0;15"},
            osc11_query=spy_osc_empty,
            conhost_bg_rgb=lambda: (0.0, 0.0, 0.0),
        )
        == THEME_LIGHT
    )

    # 4. OSC 11 & COLORFGBG unavailable -> Win32 conhost RGB fallback
    assert (
        probe_terminal_theme(
            env={},
            osc11_query=spy_osc_empty,
            conhost_bg_rgb=lambda: (0.95, 0.95, 0.95),
        )
        == THEME_LIGHT
    )
    assert (
        probe_terminal_theme(
            env={},
            osc11_query=spy_osc_empty,
            conhost_bg_rgb=lambda: (0.05, 0.05, 0.05),
        )
        == THEME_DARK
    )

    # 5. All probes raise/unavailable -> safe dark default
    def _boom():
        raise OSError("no console")

    assert probe_terminal_theme(env={}, osc11_query=_boom, conhost_bg_rgb=_boom) == THEME_DARK


# ---------------- Scheme B light palette & dark backward compatibility ----------------


def test_light_scheme_b_and_dark_palette_contracts():
    light_tc = Palette(truecolor=True, theme=THEME_LIGHT)
    assert light_tc.is_light is True
    assert light_tc.theme == THEME_LIGHT
    assert light_tc.BG_TAB == ""  # Scheme B: minimalist underline-only active tab
    assert light_tc.BG_SELECT == "\x1b[48;2;232;238;245m"  # #E8EEF5 cool slate row highlight
    assert light_tc.WHITE == "\x1b[38;2;15;23;42m"
    assert light_tc.TEXT == "\x1b[38;2;30;41;59m"
    assert light_tc.TRACK != light_tc.DIM

    light_256 = Palette(truecolor=False, theme=THEME_LIGHT)
    assert light_256.is_light is True
    assert light_256.BG_TAB == ""
    assert light_256.BG_SELECT == "\x1b[48;5;254m"

    # Dark mode remains strictly preserved
    dark_tc = Palette(truecolor=True, theme=THEME_DARK)
    assert dark_tc.is_light is False
    assert dark_tc.BG_TAB == "\x1b[48;2;20;32;48m"
    assert dark_tc.BG_SELECT == "\x1b[48;2;30;36;51m"
    assert dark_tc.WHITE == "\x1b[38;2;248;250;252m"
    assert dark_tc.TRACK == dark_tc.DIM

    dark_256 = Palette(truecolor=False, theme=THEME_DARK)
    assert dark_256.BG_TAB == "\x1b[48;5;236m"
    assert dark_256.BG_SELECT == "\x1b[48;5;235m"


# Values and gradient digests captured from the single-theme palette that predates light mode.
_DARK_BASELINE = {
    True: {
        "BORDER": "\x1b[38;2;75;85;99m",
        "DIM": "\x1b[38;2;107;114;128m",
        "TEXT": "\x1b[38;2;229;231;235m",
        "WHITE": "\x1b[38;2;248;250;252m",
        "CYAN": "\x1b[38;2;56;189;248m",
        "PURPLE": "\x1b[38;2;129;140;248m",
        "MINT": "\x1b[38;2;52;211;153m",
        "MINT_DIM": "\x1b[38;2;24;118;88m",
        "ICE": "\x1b[38;2;96;165;250m",
        "AMBER": "\x1b[38;2;251;191;36m",
        "CORAL": "\x1b[38;2;248;113;113m",
        "BG_SELECT": "\x1b[48;2;30;36;51m",
        "BG_TAB": "\x1b[48;2;20;32;48m",
        "RESET": "\x1b[0m",
        "BOLD": "\x1b[1m",
    },
    False: {
        "BORDER": "\x1b[38;5;240m",
        "DIM": "\x1b[38;5;244m",
        "TEXT": "\x1b[38;5;253m",
        "WHITE": "\x1b[38;5;255m",
        "CYAN": "\x1b[38;5;39m",
        "PURPLE": "\x1b[38;5;105m",
        "MINT": "\x1b[38;5;42m",
        "MINT_DIM": "\x1b[38;5;29m",
        "ICE": "\x1b[38;5;75m",
        "AMBER": "\x1b[38;5;214m",
        "CORAL": "\x1b[38;5;203m",
        "BG_SELECT": "\x1b[48;5;235m",
        "BG_TAB": "\x1b[48;5;236m",
        "RESET": "\x1b[0m",
        "BOLD": "\x1b[1m",
    },
}
_DARK_GRAD_SHA256 = {
    True: "6797dab7e95796a5cdcc0ebde97924d15fbcc2cd857f47f4717188da33a56ea4",
    False: "2063f6ad11fc7b2652fc713aa54735446016e2bb6ed6ae16db7b24250dab2dcb",
}


@pytest.mark.parametrize("truecolor", [True, False])
def test_dark_palette_and_gradient_match_pre_light_baseline(truecolor: bool):
    pal = Palette(truecolor=truecolor, theme=THEME_DARK)
    assert {name: getattr(pal, name) for name in _DARK_BASELINE[truecolor]} == _DARK_BASELINE[truecolor]
    assert pal.TRACK == pal.DIM
    blob = "|".join(pal.grad_fg(i / 100, shadow=s) for s in (False, True) for i in range(101))
    assert hashlib.sha256(blob.encode()).hexdigest() == _DARK_GRAD_SHA256[truecolor]


def test_logo_cache_isolated_across_themes():
    _LOGO_CACHE.clear()
    dark_pal = Palette(truecolor=True, theme=THEME_DARK)
    light_pal = Palette(truecolor=True, theme=THEME_LIGHT)
    dark_logo = render_3d_logo(dark_pal)
    light_logo = render_3d_logo(light_pal)
    assert dark_logo != light_logo
    assert [_strip_ansi(r) for r in dark_logo] == [_strip_ansi(r) for r in light_logo]
    assert (True, THEME_DARK) in _LOGO_CACHE
    assert (True, THEME_LIGHT) in _LOGO_CACHE


def test_progress_bar_uses_track_in_light_mode():
    light_pal = Palette(truecolor=True, theme=THEME_LIGHT)
    bar = progress_bar(light_pal, 25.0, 8)
    assert light_pal.TRACK in bar
    assert _strip_ansi(bar) == "[██░░░░░░]"


@pytest.mark.parametrize(
    ("cols", "rows"),
    [
        (60, 20),
        (MIN_COLS, MIN_ROWS),
        (104, 28),
        (124, 34),
        (MAX_COLS + 16, MAX_ROWS + 8),
    ],
)
@pytest.mark.parametrize("tab", [1, 2, 3, 4])
@pytest.mark.parametrize("truecolor", [True, False])
def test_light_theme_frame_bounds_and_highlights(cols: int, rows: int, tab: int, truecolor: bool):
    pool = _sample_pool()
    snap = pool.snapshot(include_model_fields=False)
    pal = Palette(truecolor=truecolor, theme=THEME_LIGHT)
    frame = render_frame(snap, cols, rows, ui=UIState(active_tab=tab, selected_account=0), pal=pal)

    lines = frame.splitlines()
    assert 1 <= len(lines) <= rows
    for ln in lines:
        assert vis_width(ln) <= cols

    # Never leak hardcoded dark highlight backgrounds in light mode
    assert "\x1b[48;2;30;36;51m" not in frame
    assert "\x1b[48;2;20;32;48m" not in frame
    assert "\x1b[48;5;235m" not in frame
    assert "\x1b[48;5;236m" not in frame

    # Views with selectable lists use light BG_SELECT when above minimum terminal size
    if cols >= MIN_COLS and rows >= MIN_ROWS and tab in (1, 2, 4):
        assert pal.BG_SELECT in frame
    if cols >= MIN_COLS and rows >= MIN_ROWS and tab == 4:
        plain = _strip_ansi(frame)
        assert "实时切换浅色" in plain
        if cols >= 104:
            assert "实时切换浅色/深色配色" in plain


# ---------------- Live T-key toggle & Startup Banner AST check ----------------


def test_tui_t_key_toggles_theme_and_forces_redraw(monkeypatch):
    monkeypatch.delenv("GPOOL_THEME", raising=False)
    monkeypatch.delenv("COLORFGBG", raising=False)
    pool = _sample_pool()
    server = SimpleNamespace(should_exit=False)
    tui = DashboardTUI(pool, server)
    assert tui.pal.theme == THEME_DARK

    buf = io.StringIO()
    assert tui.render_step(120, 34, stream=buf) is True
    assert "\x1b[48;2;30;36;51m" in buf.getvalue()

    # T key switches live to light mode and forces a fresh render
    tui.handle_key("t")
    assert tui.pal.theme == THEME_LIGHT
    assert "浅色" in tui.ui.interactive_notice
    buf2 = io.StringIO()
    assert tui.render_step(120, 34, stream=buf2) is True
    assert "\x1b[48;2;232;238;245m" in buf2.getvalue()
    assert "\x1b[48;2;30;36;51m" not in buf2.getvalue()

    # Ctrl+T / Alt+T must NOT toggle theme
    tui.handle_vk(0x54, "t", ctrl_state=0x0008)  # Left Ctrl+T
    assert tui.pal.theme == THEME_LIGHT
    tui.handle_vk(0x54, "t", ctrl_state=0x0002)  # Left Alt+T
    assert tui.pal.theme == THEME_LIGHT

    # T again switches back to dark
    tui.handle_key("T")
    assert tui.pal.theme == THEME_DARK
    assert "深色" in tui.ui.interactive_notice


def test_launcher_banner_avoids_hardcoded_white_and_valid_ps1_ast():
    ps1_path = REPO_ROOT / "Start-GeminiPool.ps1"
    ps1_text = ps1_path.read_text(encoding="utf-8")
    assert "1;38;2;248;250;252mGemini Web Pool v2.0" not in ps1_text
    assert "$e[1mGemini Web Pool v2.0$e[0m" in ps1_text

    if os.name == "nt":
        ps_cmd = (
            "$err = $null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{ps1_path}', [ref]$null, [ref]$err); "
            "if ($err.Count -ne 0) { throw ('AST errors: ' + $err.Count) }"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


# ---------------- Win32 console probing: OSC 11 / DA1, VT gating, late-reply absorption ----------------

_STDOUT_H = 7
_CONIN_H = 42
_INVALID_H = wintypes.HANDLE(-1).value
_OSC11_QUERY = "\x1b]11;?\x07\x1b[c"
_DA1 = "\x1b[?1;0c"
_MODIFIER_VKS = (0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C)
_PUNCT_VK = {"\x1b": 0x1B, "]": 0xDD, "[": 0xDB, "?": 0xBF, "/": 0xBF, ";": 0xBA, ":": 0xBA, "\\": 0xDC}
_SHIFTED = frozenset("?:")


class _FakeClock:
    def __init__(self, start: float = 0.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _FakeStream:
    def __init__(self, *, tty: bool = True, write_exc: BaseException | None = None, flush_exc: BaseException | None = None):
        self.tty = tty
        self.write_exc = write_exc
        self.flush_exc = flush_exc
        self.writes: list[str] = []
        self.flushes = 0

    def isatty(self) -> bool:
        return self.tty

    def write(self, text: str) -> int:
        if self.write_exc is not None:
            raise self.write_exc
        self.writes.append(text)
        return len(text)

    def flush(self) -> None:
        self.flushes += 1
        if self.flush_exc is not None:
            raise self.flush_exc


def _key_record(ch: str, *, vk_zero: bool = False) -> tuple[int, str, int]:
    """Key event a console synthesizes for one reply character (VkKeyScan-style, or VK 0 when unmapped)."""
    if vk_zero:
        return (0, ch, 0)
    if ch == "\x07":
        return (0x47, ch, 0x0008)  # BEL arrives as Ctrl+G
    if ch.isascii() and ch.isalnum():
        return (ord(ch.upper()), ch, 0)
    return (_PUNCT_VK.get(ch, 0), ch, 0x0010 if ch in _SHIFTED else 0)


class _FakeConsole:
    """Deterministic kernel32 double: std handles, console modes, CONIN$ input records and CSBIEX."""

    def __init__(
        self,
        *,
        clock: _FakeClock | None = None,
        out_handle=_STDOUT_H,
        out_mode: int = 0x0007,
        in_mode: int = 0x0167,
        create_result=_CONIN_H,
        fail: tuple[str, ...] = (),
        raise_on: dict[str, BaseException] | None = None,
        csbi: tuple[int, list[int]] | None = None,
    ):
        self.clock = clock if clock is not None else _FakeClock()
        self.out_handle = out_handle
        self.out_mode = out_mode
        self.in_mode = in_mode
        self.create_result = create_result
        self.fail = set(fail)
        self.raise_on = dict(raise_on or {})
        self.csbi = csbi
        self.csbi_size_seen: int | None = None
        self.calls: list[str] = []
        self.set_calls: list[tuple[int, int]] = []
        self.closed: list[int] = []
        self.queue: list[tuple[float, int, bool, tuple[int, str, int]]] = []

    # ---- scripted input ----
    def type_text(self, text: str, *, at: float = 0.0, vk_zero: bool = False, shift_records: bool = False) -> None:
        for ch in text:
            key = _key_record(ch, vk_zero=vk_zero)
            if shift_records and ch in _SHIFTED:
                self.queue.append((at, 1, True, (0x10, "\x00", 0x0010)))
            self.queue.append((at, 1, True, key))
            self.queue.append((at, 1, False, key))

    def press(self, vk: int, ch: str = "\x00", ctrl: int = 0, *, at: float = 0.0) -> None:
        self.queue.append((at, 1, True, (vk, ch, ctrl)))
        self.queue.append((at, 1, False, (vk, ch, ctrl)))

    def resize(self, *, at: float = 0.0) -> None:
        self.queue.append((at, 4, False, (0, "\x00", 0)))

    def _ready(self) -> list[int]:
        now = self.clock()
        return [i for i, item in enumerate(self.queue) if item[0] <= now]

    def _enter(self, name: str) -> None:
        self.calls.append(name)
        exc = self.raise_on.get(name)
        if exc is not None:
            raise exc

    def _which(self, handle) -> str:
        return "out" if handle == self.out_handle else "in"

    # ---- kernel32 surface ----
    def GetStdHandle(self, which):
        self._enter("GetStdHandle")
        assert int(getattr(which, "value", which)) & 0xFFFFFFFF == 0xFFFFFFF5  # STD_OUTPUT_HANDLE
        return self.out_handle

    def GetConsoleMode(self, handle, mode_ptr):
        which = self._which(handle)
        self._enter(f"GetConsoleMode:{which}")
        if f"get_{which}" in self.fail:
            return 0
        mode_ptr._obj.value = self.out_mode if which == "out" else self.in_mode
        return 1

    def SetConsoleMode(self, handle, mode):
        which = self._which(handle)
        self._enter(f"SetConsoleMode:{which}")
        self.set_calls.append((int(handle), int(mode)))
        if f"set_{which}" in self.fail:
            return 0
        if which == "out":
            self.out_mode = int(mode)
        return 1

    def CreateFileW(self, name, access, share, sec, disp, flags, tmpl):
        self._enter("CreateFileW")
        assert name == "CONIN$"
        return self.create_result

    def PeekConsoleInputW(self, handle, buf, n, count_ptr):
        self._enter("PeekConsoleInputW")
        count_ptr._obj.value = min(int(n), len(self._ready()))
        return 1

    def ReadConsoleInputW(self, handle, buf, n, read_ptr):
        self._enter("ReadConsoleInputW")
        idx = self._ready()[: int(n)]
        for slot, qi in enumerate(idx):
            _, etype, down, (vk, ch, ctrl) = self.queue[qi]
            rec = buf[slot]
            rec.EventType = etype
            ke = rec.Event.KeyEvent
            ke.bKeyDown = 1 if down else 0
            ke.wRepeatCount = 1
            ke.wVirtualKeyCode = vk
            ke.wVirtualScanCode = 0
            ke.uChar.UnicodeChar = ch[:1] if ch else "\x00"
            ke.dwControlKeyState = ctrl
        for qi in reversed(idx):
            del self.queue[qi]
        read_ptr._obj.value = len(idx)
        return 1

    def CloseHandle(self, handle):
        self._enter("CloseHandle")
        self.closed.append(int(handle))
        return 1

    def GetConsoleScreenBufferInfoEx(self, handle, info_ptr):
        self._enter("GetConsoleScreenBufferInfoEx")
        info = info_ptr._obj
        self.csbi_size_seen = int(info.cbSize)
        if "csbi" in self.fail or self.csbi is None:
            return 0
        attrs, table = self.csbi
        info.wAttributes = attrs
        for i, value in enumerate(table):
            info.ColorTable[i] = value
        return 1


@pytest.fixture(autouse=True)
def _drain_reply_carry():
    yield
    take = getattr(theme_mod, "_take_pending_reply_state", None)
    if take is not None:
        take()


def _run_probe(console: _FakeConsole, stream: _FakeStream | None = None, **kwargs):
    stream = _FakeStream() if stream is None else stream
    raw = theme_mod._query_osc11_windows(
        kernel32=console, stream=stream, clock=console.clock, sleep=console.clock.sleep, **kwargs
    )
    return raw, stream


def _probe_mode(orig: int) -> int:
    return (orig & ~0x0007) | 0x0200 | 0x0080


def _restore_calls(orig: int) -> list[tuple[int, int]]:
    calls = [(_CONIN_H, orig | 0x0080)]
    if not orig & 0x0080:
        calls.append((_CONIN_H, orig))
    return calls


def _reply(rgb: str, term: str = "\x07", da1: str = _DA1) -> str:
    return f"\x1b]11;rgb:{rgb}{term}{da1}"


_REPLY_BACKGROUNDS = [
    pytest.param("fafa/fafa/fafa", THEME_LIGHT, id="fafafa"),
    pytest.param("f8f8/fafa/fcfc", THEME_LIGHT, id="f8fafc"),
    pytest.param("0f0f/1717/2a2a", THEME_DARK, id="0f172a"),
    pytest.param("2828/2a2a/3636", THEME_DARK, id="282a36"),
]
_TERMINATORS = [pytest.param("\x07", id="bel"), pytest.param("\x1b\\", id="st")]


def test_win32_probe_default_signatures_stay_compatible():
    assert theme_mod._query_osc11_windows.__defaults__ == (0.08,)
    assert theme_mod._query_conhost_bg_rgb_windows.__defaults__ is None
    assert tui_app._enable_windows_vt.__defaults__ is None


@pytest.mark.parametrize(("rgb", "expected"), _REPLY_BACKGROUNDS)
@pytest.mark.parametrize("term", _TERMINATORS)
@pytest.mark.parametrize("in_mode", [0x0167, 0x01F7], ids=["no-ext-flags", "ext-flags"])
def test_osc11_probe_reads_fragmented_reply_and_restores_conin(rgb: str, expected: str, term: str, in_mode: int):
    reply = _reply(rgb, term)
    console = _FakeConsole(in_mode=in_mode)
    cut1, cut2 = 5, len(reply) - 4
    console.type_text(reply[:cut1], at=0.002)
    console.type_text(reply[cut1:cut2], at=0.004, shift_records=True)
    console.type_text(reply[cut2:], at=0.006)

    raw, stream = _run_probe(console)

    assert raw == reply
    assert stream.writes == [_OSC11_QUERY]
    assert stream.flushes >= 1
    assert console.clock.now < 0.08  # returns as soon as the DA1 sentinel completes
    assert console.calls.index("GetConsoleMode:out") < console.calls.index("CreateFileW")
    assert console.set_calls == [(_CONIN_H, _probe_mode(in_mode))] + _restore_calls(in_mode)
    assert console.closed == [_CONIN_H]
    assert console.queue == []
    assert theme_mod._take_pending_reply_state() == theme_mod._ReplyAbsorber.NORMAL
    assert probe_terminal_theme(env={}, osc11_query=lambda: raw, conhost_bg_rgb=lambda: None) == expected


@pytest.mark.parametrize("typed", ["", "x"], ids=["silent", "user-key"])
def test_osc11_probe_times_out_without_escape_and_skips_grace(typed: str):
    console = _FakeConsole()
    if typed:
        console.type_text(typed, at=0.01)
    raw, stream = _run_probe(console)
    assert raw == typed
    assert stream.writes == [_OSC11_QUERY]
    assert 0.08 <= console.clock.now <= 0.08 + 0.006
    assert console.set_calls[1:] == _restore_calls(0x0167)
    assert console.closed == [_CONIN_H]
    assert theme_mod._take_pending_reply_state() == theme_mod._ReplyAbsorber.NORMAL


@pytest.mark.parametrize(
    ("head", "tail"),
    [
        pytest.param("\x1b]11;rgb:fafa/fa", "fa/fafa\x07" + _DA1, id="mid-osc"),
        pytest.param("\x1b]11;rgb:fafa/fafa/fafa\x07", _DA1, id="late-da1"),
        pytest.param("\x1b]11;rgb:fafa/fafa/fafa\x1b\\\x1b[?1", ";0c", id="mid-da1-st"),
    ],
)
def test_osc11_probe_drains_half_reply_within_grace(head: str, tail: str):
    console = _FakeConsole()
    console.type_text(head, at=0.07)
    console.type_text(tail, at=0.10)
    raw, _ = _run_probe(console)
    assert raw == head + tail
    assert console.clock.now < 0.08 + 0.035
    assert console.queue == []
    assert parse_osc11_response(raw) == pytest.approx((0xFAFA / 0xFFFF,) * 3)
    assert theme_mod._take_pending_reply_state() == theme_mod._ReplyAbsorber.NORMAL


def _hotkey_tui() -> DashboardTUI:
    tui = DashboardTUI(_sample_pool(), SimpleNamespace(should_exit=False))
    tui.ui.active_tab = 3
    return tui


def _shared_state(tui: DashboardTUI) -> dict:
    return {
        "auto_failover": tui.pool.auto_failover,
        "load_balance": tui.pool.load_balance,
        "exit_action": tui.exit_action,
        "should_exit": tui.server.should_exit,
        "logs": len(tui.pool.event_log),
        "active_tab": tui.ui.active_tab,
        "pending_exit": tui._pending_exit_action,
        "theme": tui.pal.theme,
    }


def _drive(tui: DashboardTUI, events) -> None:
    """Dispatch reader events exactly like DashboardTUI._input_and_resize_loop does."""
    for vk, ch, ctrl in events:
        if vk in _MODIFIER_VKS:
            continue
        tui.handle_vk(vk, ch, ctrl)
        if tui._stop.is_set() or tui.server.should_exit:
            return


def _open_reader(console: _FakeConsole, **kwargs):
    reader = tui_app._Win32ConsoleReader(kernel32=console, clock=console.clock, **kwargs)
    assert reader.open() is True
    return reader


def _poll_until(reader, console: _FakeConsole, until: float, step: float = 0.025) -> list[tuple[int, str, int]]:
    events: list[tuple[int, str, int]] = []
    while True:
        evts, _ = reader.poll_events()
        events.extend(evts)
        if console.clock.now >= until:
            return events
        console.clock.now = round(console.clock.now + step, 6)


def _keys_only(events) -> list[tuple[int, str, int]]:
    return [e for e in events if e[0] not in _MODIFIER_VKS]


@pytest.mark.parametrize(
    ("head", "tail", "carry"),
    [
        pytest.param("\x1b]11;rgb:fafa/fa", "fa/fafa\x07" + _DA1, "OSC", id="mid-osc"),
        pytest.param("\x1b]11;rgb:fafa/fafa/fafa\x1b", "\\" + _DA1, "OSC_ESC", id="mid-st"),
        pytest.param("\x1b]11;rgb:fafa/fafa/fafa\x07", _DA1, "NORMAL", id="late-da1"),
        pytest.param("\x1b]11;rgb:fafa/fafa/fafa\x07\x1b", "[?1;0c", "ESC", id="after-da1-esc"),
        pytest.param("\x1b]11;rgb:fafa/fafa/fafa\x07\x1b[?1", ";0c", "CSI", id="mid-da1"),
    ],
)
def test_osc11_probe_grace_expiry_hands_reply_tail_to_reader(head: str, tail: str, carry: str):
    console = _FakeConsole()
    console.type_text(head, at=0.07)
    console.type_text(tail, at=0.5)
    raw, _ = _run_probe(console)
    assert raw == head
    assert 0.114 <= console.clock.now <= 0.121
    assert (parse_osc11_response(raw) is not None) is ("\x07" in raw)
    state = theme_mod._take_pending_reply_state()
    assert state == getattr(theme_mod._ReplyAbsorber, carry)
    assert theme_mod._take_pending_reply_state() == theme_mod._ReplyAbsorber.NORMAL

    tui = _hotkey_tui()
    before = _shared_state(tui)
    console.clock.now = 0.5
    reader = _open_reader(console, reply_state=state)
    events = _poll_until(reader, console, until=1.0)
    _drive(tui, events)
    assert _keys_only(events) == []
    assert _shared_state(tui) == before
    reader.close()


def test_unfiltered_late_reply_would_fire_hotkeys():
    """Counter-example kept from review: the raw reply typed into handle_vk flips failover and exits."""
    tui = _hotkey_tui()
    failover_before = tui.pool.auto_failover
    _drive(tui, [_key_record(ch) for ch in _reply("fafa/fafa/fafa")])
    assert tui.pool.auto_failover is (not failover_before)
    assert tui.exit_action == "add_refresh"
    assert tui.server.should_exit is True
    tui_b = _hotkey_tui()
    logs_before = len(tui_b.pool.event_log)
    _drive(tui_b, [_key_record(ch) for ch in _DA1])
    assert tui_b.ui.active_tab == 1
    assert len(tui_b.pool.event_log) == 0 < logs_before


@pytest.mark.parametrize("raise_on", [{}, {"PeekConsoleInputW": OSError("peek")}], ids=["ok", "peek-error"])
@pytest.mark.parametrize(
    "stream_kwargs",
    [
        pytest.param({"write_exc": BrokenPipeError()}, id="write-brokenpipe"),
        pytest.param({"flush_exc": OSError("flush")}, id="flush-oserror"),
    ],
)
def test_osc11_probe_io_errors_restore_conin_and_return_empty(stream_kwargs: dict, raise_on: dict):
    console = _FakeConsole(raise_on=raise_on)
    raw, stream = _run_probe(console, _FakeStream(**stream_kwargs))
    assert raw == ""
    assert console.set_calls[0] == (_CONIN_H, _probe_mode(0x0167))
    assert console.set_calls[1:] == _restore_calls(0x0167)
    assert console.closed == [_CONIN_H]


def test_osc11_probe_read_error_restores_conin():
    console = _FakeConsole(raise_on={"ReadConsoleInputW": OSError("read")})
    console.type_text("\x1b]", at=0.0)
    raw, stream = _run_probe(console)
    assert raw == ""
    assert stream.writes == [_OSC11_QUERY]
    assert console.set_calls[1:] == _restore_calls(0x0167)
    assert console.closed == [_CONIN_H]


@pytest.mark.parametrize(
    ("where", "console_kwargs", "stream_kwargs"),
    [
        pytest.param("write", {}, {"write_exc": KeyboardInterrupt()}, id="write"),
        pytest.param("peek", {"raise_on": {"PeekConsoleInputW": KeyboardInterrupt()}}, {}, id="peek"),
    ],
)
def test_osc11_probe_keyboard_interrupt_propagates_after_cleanup(where: str, console_kwargs: dict, stream_kwargs: dict):
    console = _FakeConsole(**console_kwargs)
    with pytest.raises(KeyboardInterrupt):
        _run_probe(console, _FakeStream(**stream_kwargs))
    assert console.set_calls == [(_CONIN_H, _probe_mode(0x0167))] + _restore_calls(0x0167)
    assert console.closed == [_CONIN_H]


@pytest.mark.parametrize(
    ("console_kwargs", "closed", "set_calls"),
    [
        pytest.param({"create_result": _INVALID_H}, [], [], id="create-invalid"),
        pytest.param({"create_result": None}, [], [], id="create-null"),
        pytest.param({"fail": ("get_in",)}, [_CONIN_H], [], id="get-conin-mode"),
        pytest.param(
            {"fail": ("set_in",)},
            [_CONIN_H],
            [(_CONIN_H, _probe_mode(0x0167))] + _restore_calls(0x0167),
            id="set-conin-mode",
        ),
    ],
)
def test_osc11_probe_conin_failures_never_write_query(console_kwargs: dict, closed: list, set_calls: list):
    console = _FakeConsole(**console_kwargs)
    raw, stream = _run_probe(console)
    assert raw == ""
    assert stream.writes == []
    assert console.closed == closed
    assert console.set_calls == set_calls
    assert console.clock.now == 0.0


@pytest.mark.parametrize(
    ("console_kwargs", "stream_kwargs"),
    [
        pytest.param({"out_handle": _INVALID_H}, {}, id="stdout-invalid"),
        pytest.param({"out_handle": None}, {}, id="stdout-null"),
        pytest.param({"fail": ("get_out",)}, {}, id="stdout-not-console"),
        pytest.param({"out_mode": 0x0003}, {}, id="stdout-no-vt"),
        pytest.param({}, {"tty": False}, id="not-tty"),
    ],
)
def test_osc11_probe_skips_when_stdout_is_not_a_vt_console(console_kwargs: dict, stream_kwargs: dict):
    console = _FakeConsole(**console_kwargs)
    raw, stream = _run_probe(console, _FakeStream(**stream_kwargs))
    assert raw == ""
    assert stream.writes == []
    assert "CreateFileW" not in console.calls
    assert console.set_calls == []
    assert console.closed == []
    assert console.clock.now == 0.0


@pytest.mark.skipif(os.name != "nt", reason="NUL device tty semantics are Windows specific")
def test_osc11_probe_skips_nul_redirect_even_though_isatty_is_true():
    console = _FakeConsole(fail=("get_out",))
    with open(os.devnull, "w", encoding="utf-8") as nul:
        assert nul.isatty() is True
        raw = theme_mod._query_osc11_windows(
            kernel32=console, stream=nul, clock=console.clock, sleep=console.clock.sleep
        )
    assert raw == ""
    assert "CreateFileW" not in console.calls
    assert console.clock.now == 0.0


def test_win32_struct_layouts_match_abi():
    csbiex = theme_mod._CSBIEX
    assert ctypes.sizeof(csbiex) == 96
    assert {name: getattr(csbiex, name).offset for name, _ in csbiex._fields_} == {
        "cbSize": 0,
        "dwSize": 4,
        "dwCursorPosition": 8,
        "wAttributes": 12,
        "srWindow": 14,
        "dwMaximumWindowSize": 22,
        "wPopupAttributes": 26,
        "bFullscreenSupported": 28,
        "ColorTable": 32,
    }
    assert ctypes.sizeof(theme_mod._InputRecord) == 20
    assert theme_mod._InputRecord.Event.offset == 4
    assert ctypes.sizeof(theme_mod._KeyEventRecord) == 16
    assert theme_mod._KeyEventRecord.uChar.offset == 10
    assert theme_mod._KeyEventRecord.dwControlKeyState.offset == 12


@pytest.mark.parametrize(
    ("attrs", "colorref", "expected"),
    [
        pytest.param(0x00F0, 0x00F2F1F0, (0xF0 / 255, 0xF1 / 255, 0xF2 / 255), id="slot15-light"),
        pytest.param(0x0007, 0x000C0C0C, (0x0C / 255,) * 3, id="slot0-dark"),
        pytest.param(0x0070, 0x00336699, (0x99 / 255, 0x66 / 255, 0x33 / 255), id="slot7-bgr-order"),
    ],
)
def test_conhost_bg_rgb_unpacks_active_colorref(attrs: int, colorref: int, expected: tuple[float, float, float]):
    table = [0x00123456] * 16
    table[(attrs >> 4) & 0x0F] = colorref
    console = _FakeConsole(csbi=(attrs, table))
    got = theme_mod._query_conhost_bg_rgb_windows(kernel32=console)
    assert got == pytest.approx(expected)
    assert console.csbi_size_seen == 96


@pytest.mark.parametrize(
    "console_kwargs",
    [
        pytest.param({"out_handle": _INVALID_H}, id="invalid-handle"),
        pytest.param({"out_handle": None}, id="null-handle"),
        pytest.param({"fail": ("csbi",)}, id="csbi-fails"),
        pytest.param({"raise_on": {"GetConsoleScreenBufferInfoEx": OSError("boom")}}, id="csbi-raises"),
    ],
)
def test_conhost_bg_rgb_failures_return_none(console_kwargs: dict):
    console = _FakeConsole(csbi=(0x00F0, [0x00FFFFFF] * 16), **console_kwargs)
    assert theme_mod._query_conhost_bg_rgb_windows(kernel32=console) is None


@pytest.mark.parametrize(
    ("console_kwargs", "expected", "set_calls"),
    [
        pytest.param({"out_mode": 0x0003}, True, [(_STDOUT_H, 0x0007)], id="set-ok"),
        pytest.param({"out_mode": 0x0003, "fail": ("set_out",)}, False, [(_STDOUT_H, 0x0007)], id="set-fails"),
        pytest.param({"out_mode": 0x0007}, True, [], id="already-vt"),
        pytest.param({"fail": ("get_out",)}, False, [], id="not-console"),
        pytest.param({"out_handle": _INVALID_H}, False, [], id="invalid-handle"),
        pytest.param({"out_handle": None}, False, [], id="null-handle"),
        pytest.param({"raise_on": {"GetStdHandle": OSError("boom")}}, False, [], id="raises"),
    ],
)
def test_enable_windows_vt_reports_actual_console_mode(console_kwargs: dict, expected: bool, set_calls: list):
    console = _FakeConsole(**console_kwargs)
    assert tui_app._enable_windows_vt(kernel32=console) is expected
    assert console.set_calls == set_calls


_LATE_REPLY_CASES = [
    pytest.param([(0.0, _reply("fafa/fafa/fafa"))], id="bel-da1-fafafa"),
    pytest.param([(0.0, _reply("f8f8/fafa/fcfc", "\x1b\\"))], id="st-da1-f8fafc"),
    pytest.param([(0.0, _reply("0f0f/1717/2a2a"))], id="bel-da1-0f172a"),
    pytest.param([(0.0, _reply("2828/2a2a/3636", "\x1b\\"))], id="st-da1-282a36"),
    pytest.param([(0.0, _DA1)], id="da1-only"),
    pytest.param([(0.0, "\x1b[?61;4c")], id="da1-vt400"),
    pytest.param([(0.0, "\x1b"), (0.02, "]11;rgb:fa"), (0.15, "fa/fafa/fafa\x07"), (0.3, _DA1)], id="fragmented"),
    pytest.param([(0.0, "\x1b]11;rgb:fafa/fafa/fafa\x07\x1b"), (0.03, "[?1;0c")], id="split-da1-esc"),
]


@pytest.mark.parametrize("vk_zero", [False, True], ids=["vk", "vk0"])
@pytest.mark.parametrize("shift_records", [False, True], ids=["plain", "shift"])
@pytest.mark.parametrize("pieces", _LATE_REPLY_CASES)
def test_reader_absorbs_late_terminal_replies_without_hotkeys(pieces, vk_zero: bool, shift_records: bool):
    console = _FakeConsole()
    for at, text in pieces:
        console.type_text(text, at=at, vk_zero=vk_zero, shift_records=shift_records)
    console.resize(at=0.0)
    reader = _open_reader(console)
    tui = _hotkey_tui()
    before = _shared_state(tui)

    first, resized = reader.poll_events()
    events = first + _poll_until(reader, console, until=1.0)
    _drive(tui, events)

    assert resized is True
    assert _keys_only(events) == []
    assert _shared_state(tui) == before
    reader.close()
    assert console.closed == [_CONIN_H]


_ORDINARY_KEYS = [
    pytest.param((0x41, "a", 0), id="a"),
    pytest.param((0x46, "f", 0), id="f"),
    pytest.param((0x43, "c", 0), id="c"),
    pytest.param((0x31, "1", 0), id="1"),
    pytest.param((0x54, "t", 0), id="t"),
    pytest.param((0x51, "q", 0), id="q"),
    pytest.param((0x26, "\x00", 0), id="up"),
    pytest.param((0x28, "\x00", 0), id="down"),
    pytest.param((0x25, "\x00", 0), id="left"),
    pytest.param((0x27, "\x00", 0), id="right"),
    pytest.param((0x70, "\x00", 0), id="f1"),
    pytest.param((0x71, "\x00", 0), id="f2"),
    pytest.param((0x2E, "\x00", 0), id="delete"),
    pytest.param((0x77, "\x00", 0), id="f8"),
    pytest.param((0x54, "\x14", 0x0008), id="ctrl-t"),
    pytest.param((0x54, "t", 0x0002), id="alt-t"),
    pytest.param((0x10, "\x00", 0x0010), id="bare-shift"),
]


@pytest.mark.parametrize("key", _ORDINARY_KEYS)
def test_reader_passes_ordinary_keys_through_unchanged(key: tuple[int, str, int]):
    console = _FakeConsole()
    console.press(*key)
    reader = _open_reader(console)
    events, resized = reader.poll_events()
    assert events == [key]
    assert resized is False

    via_reader = _hotkey_tui()
    direct = _hotkey_tui()
    _drive(via_reader, events)
    _drive(direct, [key])
    assert _shared_state(via_reader) == _shared_state(direct)


def test_reader_keeps_order_of_mixed_ordinary_keys_in_one_batch():
    keys = [p.values[0] for p in _ORDINARY_KEYS]
    console = _FakeConsole()
    for key in keys:
        console.press(*key)
    reader = _open_reader(console)
    events, _ = reader.poll_events()
    assert events == keys


def test_reader_delivers_standalone_escape_after_short_hold():
    console = _FakeConsole()
    console.press(0x1B, "\x1b")
    reader = _open_reader(console)
    assert reader.poll_events() == ([], False)
    console.clock.now = 0.025
    assert reader.poll_events() == ([], False)
    console.clock.now = 0.05
    events, _ = reader.poll_events()
    assert events == [(0x1B, "\x1b", 0)]

    tui = _hotkey_tui()
    _drive(tui, events)
    assert tui.ui.active_tab == 1


@pytest.mark.parametrize(
    ("follow", "expected_tail"),
    [
        pytest.param([(0x31, "1", 0)], [(0x31, "1", 0)], id="esc-then-1"),
        pytest.param([(0x1B, "\x1b", 0)], [(0x1B, "\x1b", 0)], id="esc-esc"),
        pytest.param([(0xDB, "[", 0), (0x41, "a", 0)], [(0xDB, "[", 0), (0x41, "a", 0)], id="esc-bracket-a"),
        pytest.param([(0x26, "\x00", 0)], [(0x26, "\x00", 0)], id="esc-up"),
    ],
)
def test_reader_releases_escape_when_no_reply_follows(follow, expected_tail):
    console = _FakeConsole()
    console.press(0x1B, "\x1b")
    for key in follow:
        console.press(*key)
    reader = _open_reader(console)
    assert _poll_until(reader, console, until=0.1) == [(0x1B, "\x1b", 0)] + expected_tail


def test_reader_escape_still_cancels_pending_exit():
    tui = _hotkey_tui()
    tui.pool.in_flight = {"req": object()}
    tui.handle_key("q")
    assert tui._pending_exit_action == "quit"
    console = _FakeConsole()
    console.press(0x1B, "\x1b")
    reader = _open_reader(console)
    _drive(tui, _poll_until(reader, console, until=0.1))
    assert tui._pending_exit_action is None
    assert tui.server.should_exit is False


@pytest.mark.parametrize(
    ("garbage", "follow_at"),
    [
        pytest.param("\x1b]11;rgb:fa", 0.5, id="unterminated-osc"),
        pytest.param("\x1b[?1;0", 0.5, id="unterminated-csi"),
    ],
)
def test_reader_recovers_after_unterminated_reply(garbage: str, follow_at: float):
    console = _FakeConsole()
    console.type_text(garbage, at=0.0)
    console.press(0x31, "1", at=follow_at)
    reader = _open_reader(console)
    assert _keys_only(_poll_until(reader, console, until=follow_at + 0.05)) == [(0x31, "1", 0)]


def test_reader_navigation_key_interrupts_reply_absorption():
    console = _FakeConsole()
    console.type_text("\x1b]11;rgb:fa", at=0.0)
    console.press(0x26, "\x00", at=0.0)
    reader = _open_reader(console)
    assert _keys_only(_poll_until(reader, console, until=0.05)) == [(0x26, "\x00", 0)]


def test_input_loop_absorbs_late_reply_and_keeps_handling_hotkeys():
    console = _FakeConsole()
    console.type_text(_reply("fafa/fafa/fafa"))
    console.press(0x32, "2")
    tui = _hotkey_tui()
    before = _shared_state(tui)
    reader = tui_app._Win32ConsoleReader(kernel32=console)

    async def scenario() -> None:
        task = asyncio.create_task(tui._input_and_resize_loop(reader))
        await asyncio.sleep(0.25)
        tui.stop()
        await asyncio.wait_for(task, 2.0)

    asyncio.run(scenario())
    assert _shared_state(tui) == {**before, "active_tab": 2}
    assert console.closed == [_CONIN_H]


def test_run_hands_probe_reply_state_to_console_reader(monkeypatch):
    captured: dict = {}

    class _RecordingReader(tui_app._Win32ConsoleReader):
        def __init__(self, **kwargs):
            captured.update(kwargs)
            super().__init__(**kwargs)

        def open(self) -> bool:
            return False

    def fake_probe() -> str:
        console = _FakeConsole()
        console.type_text("\x1b]11;rgb:fafa/fa", at=0.07)
        _run_probe(console)
        return THEME_DARK

    monkeypatch.setattr(tui_app, "_Win32ConsoleReader", _RecordingReader)
    monkeypatch.setattr(tui_app, "probe_terminal_theme", fake_probe)
    monkeypatch.setattr(tui_app, "_enable_windows_vt", lambda: True)
    monkeypatch.setattr(tui_app.sys, "stdout", _FakeStream())
    tui = DashboardTUI(_sample_pool(), SimpleNamespace(should_exit=True))
    asyncio.run(tui.run())
    assert captured["reply_state"] == theme_mod._ReplyAbsorber.OSC
    assert theme_mod._take_pending_reply_state() == theme_mod._ReplyAbsorber.NORMAL
