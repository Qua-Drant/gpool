"""Offline regression tests for the 10 curated TUI UX improvements (UX-01/02/03/04/06/07/11/12/16/17)."""

from __future__ import annotations

import ctypes
import io
import os
from pathlib import Path
import re
import subprocess
import time
from types import SimpleNamespace

import pytest

from app.__main__ import _is_valid_renew_alias, _write_renew_target
from app.gemini_service import SessionState
from app.pool import AccountPool
from app.tui import DashboardTUI, MAX_COLS, MIN_COLS, MIN_ROWS, Palette, UIState, _ANSI_RE, fit_ansi, render_frame, vis_width
from app.tui.app import (
    VK_DOWN,
    VK_END,
    VK_ESCAPE,
    VK_F2,
    VK_HOME,
    VK_LEFT,
    VK_NEXT,
    VK_PRIOR,
    VK_RETURN,
    VK_SPACE,
    _Win32ConsoleReader,
)
from app.tui.theme import sanitize_glyphs
from app.tui.views import _render_logs_box
from app.tui.widgets import _LOGO_CACHE, progress_bar, quantize_usage_pct, render_3d_logo

REPO_ROOT = Path(__file__).resolve().parent.parent


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _make_pool_with_n_accounts(n: int) -> AccountPool:
    pool = AccountPool(port=48963)
    for i in range(n):
        alias = "main" if i == 0 else f"alt{i}"
        slot = pool.add_slot(alias, f"p{i}", f"t{i}", {})
        slot.service.state = SessionState.ACTIVE if i == 0 else SessionState.AWAITING_OPERATOR
        slot.service.tier_label = "PRO"
    return pool


# ---------------- UX-01: Renew target alias passthrough ----------------

def test_ux01_f2_records_selected_target_alias():
    pool = _make_pool_with_n_accounts(3)
    server = SimpleNamespace(should_exit=False)
    tui = DashboardTUI(pool, server)

    tui.handle_vk(VK_DOWN)
    assert tui.ui.selected_account == 1
    tui.handle_vk(VK_F2)
    assert tui.exit_action == "add_refresh"
    assert tui.exit_target_alias == "alt1"
    assert server.should_exit is True

    server.should_exit = False
    tui.handle_key("q")
    assert tui.exit_action == "quit"
    assert tui.exit_target_alias == ""


@pytest.mark.parametrize(
    "bad_alias",
    [
        "",
        "../evil",
        "..\\evil",
        "a;calc",
        "a$(whoami)",
        "CON",
        "con",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "com9",
        "LPT1",
        "lpt9",
        "a" * 21,
        "has space",
        ".hidden",
    ],
)
def test_ux01_write_renew_target_rejects_invalid_and_reserved(tmp_path: Path, bad_alias: str):
    sessions = tmp_path / ".sessions"
    sessions.mkdir()
    assert _is_valid_renew_alias(bad_alias) is False
    assert _write_renew_target(bad_alias, sessions_dir=sessions) is False
    assert not (sessions / ".renew_target").exists()


def test_ux01_write_renew_target_rejects_symlink_and_missing_dir(tmp_path: Path, monkeypatch):
    missing = tmp_path / "no_sessions"
    assert _write_renew_target("alt1", sessions_dir=missing) is False

    sessions = tmp_path / ".sessions"
    sessions.mkdir()
    target = sessions / ".renew_target"

    orig_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self == target:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    assert _write_renew_target("alt1", sessions_dir=sessions) is False
    assert not target.exists()


def test_ux01_write_read_delete_roundtrip_and_ps1_ast(tmp_path: Path):
    sessions = tmp_path / ".sessions"
    sessions.mkdir()
    assert _write_renew_target("alt1", sessions_dir=sessions) is True
    target = sessions / ".renew_target"
    assert target.is_file()
    raw = target.read_bytes()
    assert len(raw) <= 64
    assert raw.decode("ascii").strip() == "alt1"
    target.unlink()
    assert not target.exists()

    ps1_path = REPO_ROOT / "Start-GeminiPool.ps1"
    ps1_text = ps1_path.read_text(encoding="utf-8")
    assert "$aliases -contains $renewTarget" in ps1_text
    assert "-LiteralPath $RenewTargetFile" in ps1_text
    assert "finally {" in ps1_text
    assert "Remove-Item -LiteralPath $RenewTargetFile -Force -ErrorAction SilentlyContinue" in ps1_text

    if os.name == "nt":
        # Verify PowerShell AST has zero syntax errors and simulate safe read/cleanup in tmp_path.
        probe_target = sessions / ".renew_target"
        probe_target.write_text("alt1\n", encoding="ascii")
        ps_cmd = (
            "$err = $null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{ps1_path}', [ref]$null, [ref]$err); "
            "if ($err.Count -ne 0) { throw ('AST errors: ' + $err.Count) }; "
            f"$f = '{probe_target}'; $aliases = @('main','alt1'); $activeAlias = 'main'; $defaultRenew = $activeAlias; "
            "try { "
            "  $info = Get-Item -LiteralPath $f -Force; "
            "  if ($info.Length -le 64) { "
            "    $txt = Get-Content -LiteralPath $f -Raw -Encoding Ascii; "
            "    $cand = (($txt -split '`r?`n', 2)[0]).Trim(); "
            "    if ($cand -match '^[A-Za-z0-9_-]{1,20}$' -and ($aliases -contains $cand)) { $defaultRenew = $cand } "
            "  } "
            "} finally { Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue }; "
            "Write-Output $defaultRenew"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "alt1"
        assert not probe_target.exists()


# ---------------- UX-02: Disable Win32 CONIN$ QuickEdit & safe restore ----------------

class _FakeKernel32:
    def __init__(self, initial_mode: int):
        self.initial_mode = initial_mode
        self.set_calls: list[tuple[int, int]] = []
        self.closed_handles: list[int] = []

    def CreateFileW(self, name, access, share, sec, disp, flags, tmpl):
        assert name == "CONIN$"
        return 42

    def GetConsoleMode(self, handle, mode_ptr):
        assert handle == 42
        obj = mode_ptr._obj
        obj.value = self.initial_mode
        return 1

    def SetConsoleMode(self, handle, dw_mode):
        self.set_calls.append((int(handle), int(dw_mode)))
        return 1

    def CloseHandle(self, handle):
        self.closed_handles.append(int(handle))
        return 1


def test_ux02_win32_console_reader_disables_quickedit_and_restores_with_extended_flags():
    # Case 1: Original mode has QUICK_EDIT(0x40), LINE_INPUT(0x2), ECHO(0x4), VT_INPUT(0x200), NO EXTENDED_FLAGS(0x80)
    orig_without_ext = 0x0247
    k32 = _FakeKernel32(orig_without_ext)
    reader = _Win32ConsoleReader(kernel32=k32)
    assert reader.open() is True
    assert len(k32.set_calls) == 1
    _, open_mode = k32.set_calls[0]
    assert (open_mode & 0x0040) == 0  # QuickEdit cleared
    assert (open_mode & 0x0080) != 0  # EXTENDED_FLAGS set
    assert (open_mode & 0x0206) == 0  # LINE_INPUT | ECHO_INPUT | VT_INPUT cleared
    assert (open_mode & 0x0008) != 0  # WINDOW_INPUT set

    reader.close()
    assert len(k32.set_calls) == 3
    assert k32.set_calls[1] == (42, orig_without_ext | 0x0080)
    assert k32.set_calls[2] == (42, orig_without_ext)
    assert k32.closed_handles == [42]

    # Idempotent repeated close
    reader.close()
    assert len(k32.set_calls) == 3
    assert k32.closed_handles == [42]

    # Case 2: Original mode already includes EXTENDED_FLAGS(0x80) + QUICK_EDIT(0x40)
    orig_with_ext = 0x00E7
    k32_b = _FakeKernel32(orig_with_ext)
    reader_b = _Win32ConsoleReader(kernel32=k32_b)
    assert reader_b.open() is True
    reader_b.close()
    assert k32_b.set_calls[-1] == (42, orig_with_ext)
    assert (k32_b.set_calls[-1][1] & 0x0080) != 0


# ---------------- UX-03: Alt/Ctrl interception, Space decoupling, in-flight 3s confirm ----------------

def test_ux03_alt_ctrl_intercept_and_ctrl_c_passthrough():
    pool = _make_pool_with_n_accounts(2)
    server = SimpleNamespace(should_exit=False)
    tui = DashboardTUI(pool, server)

    # Alt+A, RightAlt+A, Alt+Q, Ctrl+Q, RightCtrl+A must not exit
    for vk, ch, ctrl in (
        (0x41, "a", 0x0002),  # Left Alt+A
        (0x41, "a", 0x0001),  # Right Alt+A
        (0x51, "q", 0x0002),  # Left Alt+Q
        (0x51, "q", 0x0008),  # Left Ctrl+Q
        (0x41, "a", 0x0004),  # Right Ctrl+A
        (VK_F2, "", 0x0002),  # Alt+F2
    ):
        tui.handle_vk(vk, ch, ctrl_state=ctrl)
        assert server.should_exit is False

    # Ctrl+C exits immediately even when in_flight is non-empty
    pool.begin_request("r1", "gemini-4-hydrogen", "main")
    tui.handle_vk(0x43, "\x03", ctrl_state=0x0008)
    assert server.should_exit is True
    assert tui.exit_action == "quit"


def test_ux03_tab4_item4_decouples_space_from_enter():
    pool = _make_pool_with_n_accounts(2)
    server = SimpleNamespace(should_exit=False)
    tui = DashboardTUI(pool, server)
    tui.ui.active_tab = 4
    tui.ui.selected_setting = 3

    tui.handle_vk(VK_SPACE)
    assert server.should_exit is False
    tui.handle_key(" ")
    assert server.should_exit is False

    tui.handle_vk(VK_RETURN)
    assert server.should_exit is True
    assert tui.exit_action == "add_refresh"


def test_ux03_inflight_requires_3s_double_confirm(monkeypatch):
    pool = _make_pool_with_n_accounts(2)
    pool.begin_request("r1", "gemini-4-hydrogen", "main")
    server = SimpleNamespace(should_exit=False)
    tui = DashboardTUI(pool, server)

    now = [100.0]
    monkeypatch.setattr("app.tui.app.time.monotonic", lambda: now[0])

    # First Q warns without exiting
    tui.handle_key("q")
    assert server.should_exit is False
    assert "确认" in pool.last_notice

    # After 3.5s confirmation expires -> re-arms without exiting
    now[0] = 103.5
    tui.handle_key("q")
    assert server.should_exit is False

    # Within 3s -> second Q exits
    now[0] = 105.0
    tui.handle_key("q")
    assert server.should_exit is True
    assert tui.exit_action == "quit"

    # Same for F2
    server.should_exit = False
    tui.ui.selected_account = 1
    tui.handle_vk(VK_F2)
    assert server.should_exit is False
    assert "确认" in pool.last_notice
    now[0] = 106.5
    tui.handle_vk(VK_F2)
    assert server.should_exit is True
    assert tui.exit_action == "add_refresh"
    assert tui.exit_target_alias == "alt1"


# ---------------- UX-04: ESC semantics, _switch_tab reset, scroll bound 40, PgUp/PgDn/Home/End ----------------

def test_ux04_esc_tab_switch_and_log_scroll_navigation():
    pool = _make_pool_with_n_accounts(2)
    for i in range(60):
        pool.append_log(
            method="POST",
            path="/v1/chat/completions",
            account="main",
            model="gemini-4-hydrogen",
            status_code=200,
            status_text="ok",
            latency_s=0.5,
            note=f"log-{i}",
        )
    server = SimpleNamespace(should_exit=False)
    tui = DashboardTUI(pool, server)

    # Tab 1 pending exit -> ESC cancels pending exit and stays on Tab 1
    pool.begin_request("r1", "gemini-4-hydrogen", "main")
    tui.handle_key("q")
    assert tui._pending_exit_action == "quit"
    tui.handle_vk(VK_ESCAPE)
    assert tui.ui.active_tab == 1
    assert tui._pending_exit_action is None

    # Tab 1 idle ESC stays on Tab 1 (does not jump to Tab 4)
    tui.handle_vk(VK_ESCAPE)
    assert tui.ui.active_tab == 1

    # Tab 2/3/4 ESC returns to Tab 1
    for tab in (2, 3, 4):
        tui.ui.active_tab = tab
        tui.handle_vk(VK_ESCAPE)
        assert tui.ui.active_tab == 1

    # Tab 3 scroll -> Tab 4 -> VK_LEFT back to Tab 3 resets log_scroll to 0
    tui.handle_key("3")
    for _ in range(10):
        tui.handle_vk(VK_DOWN)
    assert tui.ui.log_scroll == 10
    tui.handle_key("4")
    tui.handle_vk(VK_LEFT)
    assert tui.ui.active_tab == 3
    assert tui.ui.log_scroll == 0

    # 55x VK_DOWN on 60 logs caps at 39 (aligned with 40 recent_logs display limit)
    for _ in range(55):
        tui.handle_vk(VK_DOWN)
    assert tui.ui.log_scroll == 39

    # Home / PgDn / End / PgUp navigation on Tab 3
    tui.handle_vk(VK_HOME)
    assert tui.ui.log_scroll == 0
    tui.handle_vk(VK_NEXT)
    assert tui.ui.log_scroll == tui.ui.last_log_page_size
    tui.handle_vk(VK_END)
    assert tui.ui.log_scroll == 39
    tui.handle_vk(VK_PRIOR)
    assert tui.ui.log_scroll == 39 - tui.ui.last_log_page_size


# ---------------- UX-06: Account list viewport scrolling ----------------

@pytest.mark.parametrize(("cols", "rows"), [(84, 24), (120, 35)])
@pytest.mark.parametrize("tab", [1, 2])
def test_ux06_account_scroll_follows_selection_with_range_indicator(cols: int, rows: int, tab: int):
    pool = AccountPool(port=48963)
    for i in range(10):
        slot = pool.add_slot(f"slot_{i:02d}", f"p{i}", f"t{i}", {})
        slot.service.state = SessionState.ACTIVE if i == 0 else SessionState.AWAITING_OPERATOR
        slot.service.tier_label = "PRO"
    snap = pool.snapshot()
    pal = Palette(truecolor=True)
    ui = UIState(active_tab=tab, selected_account=0)

    for idx in range(10):
        ui.selected_account = idx
        frame = render_frame(snap, cols, rows, ui=ui, pal=pal)
        lines = frame.splitlines()
        assert 1 <= len(lines) <= rows
        for ln in lines:
            assert vis_width(ln) <= cols
        plain = _strip_ansi(frame)
        alias = f"slot_{idx:02d}"
        assert alias in plain
        assert f"> {alias}" in plain
        # At (84, 24) Tab 1 (2 rows) and (120, 35) Tab 1 (7 rows), 10 accounts overflow and show '/ 10'
        if tab == 1:
            assert "/ 10" in plain


def test_ux06_tab2_shows_range_tag_when_overflowing():
    pool = AccountPool(port=48963)
    for i in range(16):
        slot = pool.add_slot(f"slot{i:02d}", f"p{i}", f"t{i}", {})
        slot.service.state = SessionState.ACTIVE
    snap = pool.snapshot()
    ui = UIState(active_tab=2, selected_account=15)
    frame = render_frame(snap, 84, 24, ui=ui, pal=Palette(truecolor=True))
    plain = _strip_ansi(frame)
    assert "/ 16" in plain
    assert "> slot15" in plain


# ---------------- UX-07: Tab 2 exact column widths & narrow compact quota ----------------

@pytest.mark.parametrize(("cols", "rows"), [(84, 24), (104, 28), (120, 35), (148, 46)])
def test_ux07_tab2_separator_matches_inner_width_zero_trailing_gap(cols: int, rows: int):
    pool = _make_pool_with_n_accounts(2)
    snap = pool.snapshot()
    frame = render_frame(snap, cols, rows, ui=UIState(active_tab=2), pal=Palette(truecolor=True))
    inner = min(cols, MAX_COLS) - 4
    plain_lines = [_strip_ansi(ln).strip() for ln in frame.splitlines()]
    sep_lines = [ln for ln in plain_lines if "┼" in ln and ln.startswith("│") and ln.endswith("│")]
    assert len(sep_lines) == 1
    # Inside "│ <content> │", content must be strictly inner dashes/crosses with zero trailing spaces
    content = sep_lines[0][2:-2]
    assert vis_width(content) == inner
    assert not content.endswith(" ")


def test_ux07_narrow_84x24_preserves_pct_and_reset_times():
    pool = _make_pool_with_n_accounts(1)
    snap = pool.snapshot()
    snap["accounts"][0]["quota"] = {
        "current_5h": {"usage_percentage": 42.0, "remaining_credits": 2, "reset_at": "2026-12-10T21:30:00"},
        "weekly": {"usage_percentage": 18.0, "remaining_credits": 12, "reset_at": "2026-12-14T09:00:00"},
    }
    frame = render_frame(snap, 84, 24, ui=UIState(active_tab=2), pal=Palette(truecolor=True))
    plain = _strip_ansi(frame)
    assert "42%" in plain
    assert "@21:30" in plain
    assert "18%" in plain
    assert "@12-14" in plain


# ---------------- UX-11: Mutually exclusive status counts & unified progress quantization ----------------

def test_ux11_mutually_exclusive_counts_and_status_compat():
    pool = AccountPool(port=48963)
    s_act = pool.add_slot("act", "p", "t", {})
    s_cool = pool.add_slot("cool", "p", "t", {})
    s_idle = pool.add_slot("idle", "p", "t", {})
    s_exp = pool.add_slot("exp", "p", "t", {})
    s_auth = pool.add_slot("auth", "p", "t", {})

    s_act.service.state = SessionState.ACTIVE
    s_cool.service.state = SessionState.ACTIVE
    s_cool.service.cooldown_until = time.monotonic() + 60.0
    s_idle.service.state = SessionState.AWAITING_OPERATOR
    s_exp.service.state = SessionState.TRIPPED
    s_auth.service.state = SessionState.AUTHENTICATING

    snap = pool.snapshot()
    assert snap["total_accounts"] == 5
    assert snap["active_accounts"] == 1
    assert snap["cooling_accounts"] == 1
    assert snap["idle_accounts"] == 1
    assert snap["expired_accounts"] == 1
    assert snap["authenticating_accounts"] == 1
    assert snap["closed_accounts"] == 0
    total_sum = (
        snap["active_accounts"]
        + snap["cooling_accounts"]
        + snap["idle_accounts"]
        + snap["expired_accounts"]
        + snap["authenticating_accounts"]
        + snap["closed_accounts"]
    )
    assert total_sum == snap["total_accounts"]
    assert isinstance(snap["pool_health_pct"], float)

    # Tab 1 summary includes authenticating count when > 0
    frame = render_frame(snap, 120, 35, ui=UIState(active_tab=1), pal=Palette(truecolor=True))
    plain = _strip_ansi(frame)
    assert "1 激活中" in plain


def test_ux11_quota_bar_polarity_and_cross_tab_consistency():
    pal = Palette(truecolor=True)
    # Polarity guard: solid █ = used, hollow ░ = unused/remaining
    bar0 = _strip_ansi(progress_bar(pal, 0.0, 8))
    assert bar0 == "[░░░░░░░░]"
    assert quantize_usage_pct(0.0, 8)[1] == "0%"

    bar100 = _strip_ansi(progress_bar(pal, 100.0, 8))
    assert bar100 == "[████████]"
    assert quantize_usage_pct(100.0, 8)[1] == "100%"

    bar42 = _strip_ansi(progress_bar(pal, 42.0, 8))
    inner42 = bar42[1:-1]
    assert "█" in inner42 and "░" in inner42
    assert inner42.index("█") < inner42.index("░")
    assert set(inner42) == {"█", "░"}
    assert re.fullmatch(r"█+░+", inner42)

    # 0.4% consistency across Tab 1 and Tab 2 (1 solid block + <1% on both views)
    pool = _make_pool_with_n_accounts(1)
    snap = pool.snapshot()
    snap["accounts"][0]["quota"] = {
        "current_5h": {"usage_percentage": 0.4, "remaining_credits": 99, "reset_at": "2026-12-10T21:30:00"},
        "weekly": {"usage_percentage": 0.0, "remaining_credits": 100, "reset_at": "2026-12-14T09:00:00"},
    }
    f1 = _strip_ansi(render_frame(snap, 120, 35, ui=UIState(active_tab=1), pal=pal))
    f2 = _strip_ansi(render_frame(snap, 120, 35, ui=UIState(active_tab=2), pal=pal))
    assert "<1%" in f1 and "<1%" in f2
    assert re.search(r"\[█░+\]\s*<1%", f1)
    assert re.search(r"\[█░+\]\s*<1%", f2)


# ---------------- UX-12: Real error notes, narrow LIVE elapsed, alignment, Tab 3 pagination ----------------

def test_ux12_error_notes_live_elapsed_and_tab3_pagination():
    pool = _make_pool_with_n_accounts(2)
    pool.append_log(
        method="SYS",
        path="/pool/switch",
        account="expired_acc",
        model="-",
        status_code=403,
        status_text="session_expired",
        note="切换 expired_acc 失败(session_expired)，保持 main",
    )
    pool.append_log(
        method="FAIL",
        path="/v1/chat/completions",
        account="alt1",
        model="gemini-4-hydrogen",
        status_code=429,
        status_text="RATE_LIMITED",
        note="自动切换 -> main 重试中",
    )
    snap = pool.snapshot()
    pal = Palette(truecolor=True)

    f_logs_wide = _strip_ansi(render_frame(snap, 140, 34, ui=UIState(active_tab=3), pal=pal))
    log_data_lines = [
        ln for ln in f_logs_wide.splitlines()
        if "403 ERR" in ln or "429 ERR" in ln
    ]
    assert len(log_data_lines) == 2
    err403_line = next(ln for ln in log_data_lines if "403 ERR" in ln)
    err429_line = next(ln for ln in log_data_lines if "429 ERR" in ln)
    assert "切换 expired_acc 失败(session_expired)，保持 main" in err403_line
    assert "自动切号" not in err403_line
    assert "-> main" in err429_line

    # Fixed-width acc/model columns keep vertical '|' separators aligned across short and long aliases
    pipe_cols = [[i for i, ch in enumerate(ln) if ch == "|"] for ln in log_data_lines]
    assert pipe_cols[0][:3] == pipe_cols[1][:3]

    # Narrow (84, 24) LIVE row preserves elapsed seconds
    snap["in_flight"] = [
        {"time": "20:00:01", "account": "main", "model": "gemini-4-hydrogen", "elapsed_s": 12.4},
    ]
    f_narrow = _strip_ansi(render_frame(snap, 84, 24, ui=UIState(active_tab=3), pal=pal))
    assert "12.4s" in f_narrow

    # Tab 3 pagination subtracts in_flight rows (2 LIVE rows + max_rows=24 + 40 logs => 1-22 / 40)
    pool40 = _make_pool_with_n_accounts(1)
    for i in range(40):
        pool40.append_log(
            method="POST",
            path="/v1/chat/completions",
            account="main",
            model="gemini-4-hydrogen",
            status_code=200,
            status_text="ok",
            latency_s=0.3,
        )
    snap40 = pool40.snapshot()
    snap40["in_flight"] = [
        {"time": "20:00:01", "account": "main", "model": "gemini-4-hydrogen", "elapsed_s": 1.2},
        {"time": "20:00:02", "account": "main", "model": "gemini-4-hydrogen", "elapsed_s": 2.3},
    ]
    box_lines = _render_logs_box(pal, snap40, UIState(active_tab=3), 120, 24, scrollable=True)
    header_plain = _strip_ansi(box_lines[0])
    assert "1-22 / 40" in header_plain
    assert "1-24 / 40" not in header_plain


# ---------------- UX-16: Logo cache, idle frame dedup, DEC 2026, snapshot(include_model_fields=False) ----------------

def test_ux16_logo_cache_and_snapshot_model_fields_toggle(monkeypatch):
    _LOGO_CACHE.clear()
    pal_tc = Palette(truecolor=True)
    calls = [0]
    orig_grad = pal_tc.grad_fg

    def counted_grad(t: float, *, shadow: bool = False) -> str:
        calls[0] += 1
        return orig_grad(t, shadow=shadow)

    monkeypatch.setattr(pal_tc, "grad_fg", counted_grad)
    first = render_3d_logo(pal_tc)
    first_calls = calls[0]
    assert first_calls > 0
    second = render_3d_logo(pal_tc)
    assert second == first
    assert calls[0] == first_calls  # cache hit: grad_fg not called again

    # Pool snapshot skips svc.model_fields() when include_model_fields=False
    pool = _make_pool_with_n_accounts(1)
    mf_calls = [0]

    def spy_model_fields():
        mf_calls[0] += 1
        return {"gemini-4-hydrogen": {"available": True}}

    monkeypatch.setattr(pool.slots[0].service, "model_fields", spy_model_fields)
    snap_tui = pool.snapshot(include_model_fields=False)
    assert mf_calls[0] == 0
    assert snap_tui["accounts"][0]["model_fields"] == {}
    snap_api = pool.snapshot()
    assert mf_calls[0] == 1
    assert "gemini-4-hydrogen" in snap_api["accounts"][0]["model_fields"]


def test_ux16_idle_frame_dedup_sync_output_and_on_demand_animation(monkeypatch):
    pool = _make_pool_with_n_accounts(1)
    # Pin monotonic clock so uptime_s stays constant across two consecutive idle frames
    fixed_now = pool.started_at + 10.0
    monkeypatch.setattr("app.pool.time.monotonic", lambda: fixed_now)

    snap_idle = pool.snapshot(include_model_fields=False)
    assert DashboardTUI._has_active_animation(snap_idle) is False

    server = SimpleNamespace(should_exit=False)
    tui = DashboardTUI(pool, server)
    buf = io.StringIO()

    wrote1 = tui.render_step(120, 35, stream=buf)
    assert wrote1 is True
    out1 = buf.getvalue()
    assert "\x1b[?2026h" in out1
    assert "\x1b[?2026l" in out1

    # Second identical idle frame must be skipped (0 new bytes written)
    wrote2 = tui.render_step(120, 35, stream=buf)
    assert wrote2 is False
    assert buf.getvalue() == out1

    # Animation activates ONLY when routing (in_flight or active_generations > 0)
    pool.begin_request("r1", "gemini-4-hydrogen", "main")
    assert DashboardTUI._has_active_animation(pool.snapshot(include_model_fields=False)) is True
    pool.in_flight.clear()
    pool.slots[0].service.active_generations = 1
    assert DashboardTUI._has_active_animation(pool.snapshot(include_model_fields=False)) is True


# ---------------- UX-17: Sanitize control chars, vis_width parity, fix fit_ansi ellipsis ----------------

def test_ux17_fit_ansi_ellipsis_and_vis_width_parity():
    s1 = fit_ansi("打开隔离浏览器录入新号或刷新失效 Cookie", 37)
    assert s1.endswith("..")
    assert vis_width(s1) == 37

    s2 = fit_ansi("切换顶部四个功能视图", 17)
    assert s2.endswith("..")
    assert vis_width(s2) == 17

    assert vis_width("a\nb") == vis_width(sanitize_glyphs("a\nb"))
    assert "\n" not in sanitize_glyphs("a\nb\r\nc\td")
    assert "\r" not in sanitize_glyphs("a\nb\r\nc\td")
    assert "\t" not in sanitize_glyphs("a\nb\r\nc\td")


@pytest.mark.parametrize(
    ("cols", "rows"),
    [
        (60, 20),
        (MIN_COLS, MIN_ROWS),
        (104, 28),
        (120, 35),
        (MAX_COLS, 46),
    ],
)
@pytest.mark.parametrize("tab", [1, 2, 3, 4])
def test_ux17_dirty_control_chars_never_break_box_or_row_bounds(cols: int, rows: int, tab: int):
    dirty = "a\nb\r\nc\td"
    pool = AccountPool(port=48963)
    slot = pool.add_slot(dirty, "p1", "t1", {})
    slot.service.state = SessionState.ACTIVE
    slot.last_error = dirty
    pool.last_notice = f"notice {dirty}"
    pool.append_log(
        method="POST",
        path="/v1/chat/completions",
        account=dirty,
        model=f"model-{dirty}",
        status_code=500,
        status_text=dirty,
        note=f"第一行\n第二行炸框测试 {dirty}",
    )

    snap = pool.snapshot(include_model_fields=False)
    frame = render_frame(snap, cols, rows, ui=UIState(active_tab=tab), pal=Palette(truecolor=True))
    # Must use splitlines() so embedded \n or \r cannot hide behind split("\r\n")
    lines = frame.splitlines()
    assert 1 <= len(lines) <= rows
    for ln in lines:
        assert vis_width(ln) <= cols
        plain = _strip_ansi(ln).strip()
        if plain.startswith("│"):
            assert plain.endswith("│"), f"broken box border: {plain!r}"
