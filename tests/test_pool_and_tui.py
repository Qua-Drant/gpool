"""Tests for multi-account AccountPool scheduling/failover and responsive TUI rendering boundaries."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from app.gemini_service import SessionState
from app.pool import AccountPool
from app.tui import DashboardTUI, MAX_COLS, MAX_ROWS, MIN_COLS, MIN_ROWS, Palette, UIState, render_frame, vis_width
from app.tui.app import VK_DOWN, VK_F1, VK_F2, VK_F3, VK_F4, VK_F5, VK_F6, VK_UP


async def test_pool_load_balance_sticky_and_failover():
    pool = AccountPool(fixture_port=19999, auto_failover=True, load_balance=True, port=48963)
    s1 = pool.add_slot("main", "psid_1", "ts_1", {})
    s2 = pool.add_slot("alt1", "psid_2", "ts_2", {})

    # Simulate both accounts active with distinct last_used_at timestamps
    now = time.monotonic()
    s1.service.state = SessionState.ACTIVE
    s1.service.last_used_at = now
    s2.service.state = SessionState.ACTIVE
    s2.service.last_used_at = now - 30.0

    # Sticky owner wins when healthy and reserves/releases slot cleanly
    sticky_lease = await pool.acquire_slot(sticky_alias="main")
    assert sticky_lease.alias == "main"
    assert s1.reserved_generations == 1
    pool.release_slot(sticky_lease)
    assert s1.reserved_generations == 0

    # Without sticky owner, least-recently-used healthy slot is chosen
    lru_lease = await pool.acquire_slot()
    assert lru_lease.alias == "alt1"
    assert s2.reserved_generations == 1
    pool.release_slot(lru_lease)
    assert s2.reserved_generations == 0

    # Rate-limit failover puts alt1 in cooldown and routes to main
    next_alias = await pool.try_failover("alt1", "rate_limited")
    assert next_alias == "main"
    assert s2.service.cooldown_remaining_s() > 0
    assert pool.failover_count == 1

    # Snapshot telemetry structure is well-formed
    pool.begin_request("req1", "gemini-4-hydrogen", "main")
    pool.finish_request(
        "req1",
        account="main",
        model="gemini-4-hydrogen",
        status_code=200,
        status_text="ok",
        ttft_s=0.4,
        total_s=1.2,
        tokens_est=300,
    )
    snap = pool.snapshot()
    assert snap["total_accounts"] == 2
    assert snap["active_accounts"] == 1
    assert snap["cooling_accounts"] == 1
    assert snap["total_requests"] == 1
    assert snap["accounts"][0]["alias"] == "main"


def test_pool_toggle_flags():
    pool = AccountPool()
    assert pool.toggle_load_balance() is False
    assert pool.toggle_load_balance() is True
    assert pool.toggle_auto_failover() is False
    assert pool.toggle_auto_failover() is True


@pytest.mark.parametrize(
    ("cols", "rows"),
    [
        (60, 20),             # Below minimum -> too-small box
        (MIN_COLS, MIN_ROWS), # Exact compact stacked boundary (84x24)
        (104, 28),            # Wide split boundary
        (124, 34),            # Default desktop size
        (MAX_COLS + 32, MAX_ROWS + 14),  # Clamped large terminal
    ],
)
@pytest.mark.parametrize("tab", [1, 2, 3, 4])
@pytest.mark.parametrize("truecolor", [True, False])
def test_tui_render_frame_boundaries(cols: int, rows: int, tab: int, truecolor: bool):
    pool = AccountPool(port=48963)
    s1 = pool.add_slot("main", "p1", "t1", {})
    s2 = pool.add_slot("alt1", "p2", "t2", {})
    s1.service.state = SessionState.ACTIVE
    s1.service.tier_label = "PRO"
    s1.service.active_generations = 1
    s2.service.state = SessionState.TRIPPED
    pool.begin_request("live1", "gemini-4-hydrogen", "main")
    pool.append_log(
        method="POST",
        path="/v1/chat/completions",
        account="main",
        model="gemini-4-hydrogen",
        status_code=200,
        status_text="ok",
        latency_s=1.4,
        tokens_est=420,
    )

    snap = pool.snapshot()
    ui = UIState(active_tab=tab, selected_account=0, tick=5)
    pal = Palette(truecolor=truecolor)
    frame = render_frame(snap, cols, rows, ui=ui, pal=pal)

    lines = frame.split("\r\n")
    assert 1 <= len(lines) <= rows
    for line in lines:
        assert vis_width(line) <= cols


def test_tui_hotkeys_update_state_and_exit_actions():
    pool = AccountPool(port=48963)
    pool.add_slot("main", "p1", "t1", {})
    pool.add_slot("alt1", "p2", "t2", {})
    server = SimpleNamespace(should_exit=False)
    tui = DashboardTUI(pool, server)

    tui.handle_vk(VK_DOWN)
    assert tui.ui.selected_account == 1
    tui.handle_vk(VK_UP)
    assert tui.ui.selected_account == 0
    tui.handle_vk(VK_F3)
    assert tui.ui.active_tab == 2
    tui.handle_vk(VK_F4)
    assert tui.ui.active_tab == 3
    tui.handle_vk(VK_F1)
    assert tui.ui.active_tab == 4
    tui.handle_vk(VK_F5)
    assert pool.load_balance is False
    tui.handle_vk(VK_F6)
    assert pool.auto_failover is False

    tui.handle_vk(VK_F2)
    assert tui.exit_action == "add_refresh"
    assert server.should_exit is True

    server.should_exit = False
    tui.handle_key("q")
    assert tui.exit_action == "quit"
    assert server.should_exit is True
