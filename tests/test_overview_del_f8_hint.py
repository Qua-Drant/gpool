"""Overview footer hints for removing an account slot with Delete / F8.

The overview tab ([1]) shows ``Del/F8 删号`` in the hotkey bar and ``Del/F8 移除`` in the
default notice; selecting a slot with the cursor mentions ``Del/F8 移除`` as well. Every
other view, and the overview with a non-default notice, keeps its footer text unchanged.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from app.pool import AccountPool
from app.tui import DashboardTUI, Palette, UIState, _ANSI_RE, render_frame, vis_width
from app.tui.views import _render_footer

WIDTHS = [84, 105, 106, 124, 148]
ROWS = 34

NARROW_NEW = "F1帮助 | F2增号 | Del/F8 删号 | F5轮流:开 | F6切号:开 | R额度 | Tab换页 | Q退出"
WIDE_TIGHT_NEW = "F1 帮助 | F2 添加账号 | Del/F8 删号 | F3 账号池 | F4 日志 | F5 轮流:开 | F6 切号:开 | R 同步额度 | Q 退出"
WIDE_FULL_NEW = "F1 帮助 | F2 添加账号 | Del/F8 删号 | F3 账号池 | F4 日志 | F5 轮流:开 | F6 自动切号:开 | R 同步额度 | Q 退出"
DEFAULT_NOTICE_NEW = "正在监听 :48963 (↑/↓ 选号, Enter 切换, F2/A 续期, Del/F8 移除)"

# Footer text before the change, used for every branch that must stay the same.
NARROW_OLD = "F1帮助 | F2增号 | F5轮流:开 | F6切号:开 | R额度 | Tab换页 | Q退出"
WIDE_OLD = "F1 帮助 | F2 添加账号 | F3 账号池 | F4 日志 | F5 轮流:开 | F6 自动切号:开 | R 同步额度 | Q 退出"
DEFAULT_NOTICE_OLD = "正在监听 :48963 (↑/↓ 选号, Enter 切换, F2/A 续期)"


def _plain(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _snap(**extra) -> dict:
    snap = {
        "port": 48963,
        "load_balance": True,
        "auto_failover": True,
        "status": "RUNNING",
        "active_alias": "main",
        "accounts": [
            {"alias": "main", "status": "ACTIVE", "tier": "PRO", "active_generations": 0},
            {"alias": "alt1", "status": "IDLE", "tier": "PRO", "active_generations": 0},
        ],
    }
    snap.update(extra)
    return snap


def _ui(tab: int) -> UIState:
    ui = UIState()
    ui.active_tab = tab
    return ui


def _footer(tab: int, w: int, **snap_extra) -> list[str]:
    return [_plain(ln) for ln in _render_footer(Palette(), _snap(**snap_extra), _ui(tab), w)]


def _expected_overview_hotkeys(w: int) -> str:
    if w < 106:
        return NARROW_NEW
    return WIDE_TIGHT_NEW if w < 109 else WIDE_FULL_NEW


def _assert_untruncated(line: str, expected: str, w: int) -> None:
    assert vis_width(line) == w
    assert "…" not in line
    assert line.rstrip() == expected
    assert vis_width(expected) <= w


@pytest.mark.parametrize("w", WIDTHS + [107, 108, 109])
def test_overview_hotkey_bar_shows_del_f8_without_truncation(w: int):
    hotkeys, cmd = _footer(1, w)
    expected = _expected_overview_hotkeys(w)
    _assert_untruncated(hotkeys, expected, w)
    assert "Del/F8 删号" in hotkeys
    assert hotkeys.rstrip().endswith("Q退出" if w < 106 else "Q 退出")
    _assert_untruncated(cmd, f"gpool > {DEFAULT_NOTICE_NEW} █", w)


@pytest.mark.parametrize("w", WIDTHS)
def test_overview_frame_footer_shows_del_f8_hints(w: int):
    frame = render_frame(_snap(), cols=w, rows=ROWS, ui=_ui(1))
    hotkeys, cmd = [_plain(ln) for ln in frame.split("\r\n")[-2:]]
    _assert_untruncated(hotkeys, _expected_overview_hotkeys(w), w)
    _assert_untruncated(cmd, f"gpool > {DEFAULT_NOTICE_NEW} █", w)


@pytest.mark.parametrize("w", WIDTHS)
def test_overview_hotkey_widths_match_budget(w: int):
    hotkeys = _footer(1, w)[0].rstrip()
    q_last_col = vis_width(hotkeys)
    assert q_last_col == {84: 79, 105: 79, 106: 105, 124: 109, 148: 109}[w]
    assert q_last_col <= w


@pytest.mark.parametrize("tab", [2, 3, 4])
@pytest.mark.parametrize("w", WIDTHS)
def test_other_views_footer_unchanged(tab: int, w: int):
    hotkeys, cmd = _footer(tab, w)
    assert hotkeys.rstrip() == (NARROW_OLD if w < 106 else WIDE_OLD)
    assert cmd.rstrip() == f"gpool > {DEFAULT_NOTICE_OLD} █"
    assert "Del/F8" not in hotkeys + cmd


@pytest.mark.parametrize("tab", [1, 2, 3, 4])
@pytest.mark.parametrize("w", WIDTHS)
@pytest.mark.parametrize("notice", ["已切换至 alt1", "就绪"])
def test_non_default_notice_line_unchanged(tab: int, w: int, notice: str):
    cmd = _footer(tab, w, notice=notice)[1]
    assert cmd.rstrip() == f"gpool > {notice} █"


@pytest.mark.parametrize("tab", [1, 4])
@pytest.mark.parametrize("w", WIDTHS)
def test_pending_exit_notice_line_unchanged(tab: int, w: int):
    ui = _ui(tab)
    ui.pending_exit_action = "quit"
    ui.pending_exit_until = time.monotonic() + 60
    ui.pending_exit_notice = "当前有 1 个流式请求进行中，3 秒内再按 Q 确认退出 (按 ESC 取消)"
    cmd = _plain(_render_footer(Palette(), _snap(), ui, w)[1])
    assert cmd.rstrip() == f"gpool > {ui.pending_exit_notice} █"


def _tui() -> tuple[DashboardTUI, AccountPool]:
    pool = AccountPool(port=18080)
    pool.add_slot("main", "p0", "t0", {})
    pool.add_slot("alt1", "p1", "t1", {})
    pool.add_slot("alt2", "p2", "t2", {})
    return DashboardTUI(pool, SimpleNamespace(should_exit=False)), pool


def _assert_notice_fits_every_width(notice: str) -> None:
    for w in WIDTHS:
        cmd = _footer(1, w, notice=notice)[1]
        _assert_untruncated(cmd, f"gpool > {notice} █", w)


@pytest.mark.parametrize("tab", [1, 2])
def test_move_cursor_on_regular_slot_mentions_del_f8(tab: int):
    tui, pool = _tui()
    tui.ui.active_tab = tab
    tui._move_cursor(1)
    expected = "已选中账号 [alt1] (按 Enter 设为当前活跃账号, 按 F2/A 续期, Del/F8 移除)"
    assert tui.ui.interactive_notice == expected
    assert pool.last_notice == expected
    _assert_notice_fits_every_width(expected)


@pytest.mark.parametrize("tab", [1, 2])
def test_move_cursor_on_renew_slot_mentions_del_f8(tab: int):
    tui, pool = _tui()
    pool.slots[2].needs_renew = True
    tui.ui.active_tab = tab
    tui._move_cursor(-1)
    expected = "已选中需续期账号 [alt2] (按 F2/A 续期, 按 Enter 尝试切换, Del/F8 移除)"
    assert tui.ui.interactive_notice == expected
    assert pool.last_notice == expected
    _assert_notice_fits_every_width(expected)


@pytest.mark.parametrize("tab", [3, 4])
def test_move_cursor_outside_account_views_sets_no_slot_notice(tab: int):
    tui, _pool = _tui()
    tui.ui.active_tab = tab
    tui._move_cursor(1)
    assert tui.ui.interactive_notice == ""
