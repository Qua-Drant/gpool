"""Offline regression tests for dual-theme (light/dark) TUI palette, probing, and live toggle."""

from __future__ import annotations

import io
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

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
