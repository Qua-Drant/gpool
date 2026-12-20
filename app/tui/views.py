"""Four-view responsive TUI renderer matching the cyber-minimalist GPool console layout."""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any

from .theme import (
    MAX_COLS,
    MAX_ROWS,
    MIN_COLS,
    MIN_ROWS,
    WIDE_SPLIT_COLS,
    Palette,
    fit_ansi,
    vis_width,
)
from .widgets import (
    SPINNER_FRAMES,
    box_bottom,
    box_row,
    box_top,
    fmt_credits,
    fmt_latency,
    fmt_reset,
    fmt_uptime,
    progress_bar,
    quantize_usage_pct,
    render_3d_logo,
    render_braille_waveform,
)

TABS = (
    (1, "总览"),
    (2, "账号池"),
    (3, "日志"),
    (4, "设置"),
)

# Settings view items: 0=load balance, 1=auto failover, 2=quota sync, 3=add/renew, 4=copy client params, 5=remove slot
SETTINGS_COUNT = 6
SETTING_ADD_REFRESH = 3
SETTING_COPY_CLIENT = 4
SETTING_REMOVE_ACCOUNT = 5


@dataclass
class UIState:
    active_tab: int = 1        # 1=Overview, 2=Accounts, 3=Logs, 4=Settings
    selected_account: int = 0  # 0-based index into accounts list
    selected_setting: int = 0  # 0..SETTINGS_COUNT-1 inside Settings view
    log_scroll: int = 0        # 0 = newest at top
    tick: int = 0              # incremented every 120ms for smooth animations
    account_scroll: int = 0    # top visible index for account list viewport
    last_log_page_size: int = 10
    pending_exit_action: str | None = None
    pending_exit_until: float = 0.0
    pending_exit_notice: str = ""
    interactive_notice: str = ""
    interactive_notice_until: float = 0.0
    anchor: dict[str, Any] | None = None
    anchor_offset: int = 0
    anchor_lost: bool = False

    def reset_log_scroll(self) -> None:
        self.log_scroll = 0
        self.anchor = None
        self.anchor_offset = 0
        self.anchor_lost = False

    def follow_history(self, logs: list[dict[str, Any]]) -> None:
        if not self.log_scroll or not logs:
            self.reset_log_scroll()
            return
        # The pool copies the ring into a list but preserves event identities.
        if self.anchor is not None and self.log_scroll == self.anchor_offset:
            index = next((i for i, entry in enumerate(logs) if entry is self.anchor), None)
            if index is None:
                self.anchor_lost = True
                self.log_scroll = len(logs) - 1
            else:
                self.log_scroll = index
        else:
            self.anchor_lost = False
        self.log_scroll = min(self.log_scroll, len(logs) - 1)
        self.anchor_offset = self.log_scroll
        self.anchor = logs[self.log_scroll]

    def clamp(self, snap: dict[str, Any]) -> None:
        n_acc = len(snap.get("accounts") or [])
        if n_acc <= 0:
            self.selected_account = 0
            self.account_scroll = 0
        else:
            self.selected_account = max(0, min(n_acc - 1, self.selected_account))
            self.account_scroll = max(0, min(n_acc - 1, self.account_scroll))
        self.selected_setting = max(0, min(SETTINGS_COUNT - 1, self.selected_setting))
        n_logs = len(snap.get("recent_logs") or [])
        self.log_scroll = max(0, min(max(0, n_logs - 1), self.log_scroll))


def _sync_account_scroll(ui: UIState, total: int, visible_rows: int) -> tuple[int, int]:
    """Ensure ui.selected_account stays inside the visible [start, end) slice."""
    if total <= 0 or visible_rows <= 0:
        ui.account_scroll = 0
        return 0, 0
    max_scroll = max(0, total - visible_rows)
    scroll = max(0, min(max_scroll, ui.account_scroll))
    if ui.selected_account < scroll:
        scroll = ui.selected_account
    elif ui.selected_account >= scroll + visible_rows:
        scroll = ui.selected_account - visible_rows + 1
    scroll = max(0, min(max_scroll, scroll))
    ui.account_scroll = scroll
    return scroll, min(total, scroll + visible_rows)


def _render_tabs_pair(pal: Palette, active_tab: int, compact: bool = False) -> tuple[str, str]:
    """Return (tabs_line, underline_line) with electric-cyan underline under the active tab."""
    lbl_parts: list[str] = []
    und_parts: list[str] = []
    gap = " " if compact else "  "
    for num, name in TABS:
        raw = f"[{num}] {name}" if not compact else f"[{num}]{name}"
        w = vis_width(raw)
        if num == active_tab:
            lbl_parts.append(f"{pal.BG_TAB}{pal.CYAN}{pal.BOLD}{raw}{pal.RESET}")
            und_parts.append(f"{pal.CYAN}{'━' * w}{pal.RESET}")
        else:
            lbl_parts.append(f"{pal.DIM}{raw}{pal.RESET}")
            und_parts.append(f"{pal.BORDER}{'─' * w}{pal.RESET}")
        lbl_parts.append(gap)
        und_parts.append(f"{pal.BORDER}{'─' * len(gap)}{pal.RESET}")
    return "".join(lbl_parts).rstrip(), "".join(und_parts[: -1])


def _is_routing_now(snap: dict[str, Any]) -> bool:
    if snap.get("in_flight"):
        return True
    return any(acc.get("active_generations", 0) > 0 for acc in (snap.get("accounts") or []))


def _renew_needed_accounts(snap: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        acc
        for acc in (snap.get("accounts") or [])
        if bool(acc.get("needs_renew")) or acc.get("status") == "EXPIRED"
    ]


def _format_renew_names(renew_accounts: list[dict[str, Any]]) -> str:
    aliases = [str(acc.get("alias") or "-") for acc in renew_accounts]
    if len(aliases) <= 2:
        return ", ".join(aliases)
    return f"{aliases[0]}, {aliases[1]} 等{len(aliases)}个"


def _format_renew_hint(renew_accounts: list[dict[str, Any]], *, compact: bool = False) -> str:
    if not renew_accounts:
        return ""
    names = _format_renew_names(renew_accounts)
    if compact:
        return f"建议续期: {names} (↑/↓选中按F2)"
    return f"建议续期: {names} (↑/↓选中按 F2)"


def _render_header(pal: Palette, snap: dict[str, Any], ui: UIState, w: int, h: int) -> list[str]:
    st = snap.get("status", "RUNNING")
    st_ok = st == "RUNNING"
    st_col = pal.MINT if st_ok else pal.CORAL
    routing = _is_routing_now(snap)
    activating = any(acc.get("status") == "AUTH" for acc in (snap.get("accounts") or []))
    anim_live = routing or activating
    breath_dot = (pal.MINT if (not anim_live or (ui.tick // 4) % 2 == 0) else pal.MINT_DIM) if st_ok else pal.CORAL
    spin_badge = f"  {pal.CYAN}{SPINNER_FRAMES[ui.tick % len(SPINNER_FRAMES)]}{pal.RESET}" if anim_live else ""
    up_str = fmt_uptime(int(snap.get("uptime_s") or 0))
    rpm = snap.get("rpm", 0)
    # The shared ring also contains system events and intermediate failovers.
    codes = [
        r["status_code"] for r in snap.get("recent_logs") or []
        if r.get("method") == "POST" and r.get("status_code")
    ]
    successes = sum(200 <= code < 400 for code in codes)
    history = f"缓存POST成功 {successes}/{len(codes)}" if codes else "缓存POST暂无"
    port = snap.get("port", 48963)

    tabs_lbl, tabs_und = _render_tabs_pair(pal, ui.active_tab, compact=(w < 100))
    tabs_w = vis_width(tabs_lbl)

    lines: list[str] = []
    if h >= 28 and w >= 98 and ui.active_tab != 3:
        logo = render_3d_logo(pal)
        logo_w = 43
        right_w = max(24, w - logo_w - 2)
        r0 = ""
        r1 = f"{pal.WHITE}{pal.BOLD}Gemini Web Pool{pal.RESET} {pal.DIM}v2.0 (单进程零落盘){pal.RESET}"
        r2 = f"{breath_dot}•{pal.RESET} {st_col}{pal.BOLD}{st}{pal.RESET} {pal.DIM}:{port}{pal.RESET}{spin_badge}"
        r3 = (
            f"{pal.DIM}运行:{pal.RESET} {pal.TEXT}{up_str}{pal.RESET}  {pal.BORDER}|{pal.RESET}  "
            f"{pal.DIM}{history}{pal.RESET}"
        )
        pad_tab = " " * max(0, right_w - tabs_w)
        r4 = pad_tab + tabs_lbl
        r5 = f"{pal.BORDER}{'─' * max(0, right_w - tabs_w)}{pal.RESET}{tabs_und}"
        right_rows = (r0, r1, r2, r3, r4, r5)
        for lg, rr in zip(logo, right_rows):
            lines.append(f"{lg}  {fit_ansi(rr, right_w)}")
    else:
        # Compact 2-row header for tighter vertical/horizontal terminals
        brand = (
            f"{pal.CYAN}{pal.BOLD}GPOOL{pal.RESET} {breath_dot}•{pal.RESET} "
            f"{st_col}{st}{pal.RESET} {pal.DIM}:{port}{pal.RESET}{spin_badge} "
            f"{pal.DIM}{history}{pal.RESET}"
        )
        left_budget = max(20, w - tabs_w - 1)
        lines.append(f"{fit_ansi(brand, left_budget)} {tabs_lbl}")
        lines.append(f"{pal.BORDER}{'─' * max(0, w - tabs_w)}{pal.RESET}{tabs_und}")

    # Global Single-Line Summary Bar (explicitly shows used % + remaining credits)
    q = snap.get("active_quota") or {}
    c5 = q.get("current_5h") or {}
    p5_used = c5.get("usage_percentage")
    q_used_s = quantize_usage_pct(p5_used)[1] if p5_used is not None else "-"
    cr5 = fmt_credits(c5.get("remaining_credits"))
    q_pill = f"{q_used_s} (余{cr5})" if (cr5 and w >= 108) else q_used_s
    p95 = fmt_latency(snap.get("p95_latency_s"))

    if w >= 100:
        summary = (
            f"[{pal.DIM}账号: {pal.MINT}{snap.get('active_accounts', 0)}/{snap.get('total_accounts', 0)} 活跃{pal.BORDER}] "
            f"[{pal.DIM}RPM: {pal.TEXT}{rpm}{pal.BORDER}] "
            f"[{pal.DIM}P95延迟: {pal.AMBER}{p95}{pal.BORDER}] "
            f"[{pal.DIM}5h已用: {pal.CYAN}{q_pill}{pal.BORDER}] "
            f"[{pal.DIM}总请求: {pal.TEXT}{snap.get('total_requests', 0):,}{pal.BORDER}]{pal.RESET}"
        )
    else:
        summary = (
            f"[{pal.MINT}{snap.get('active_accounts', 0)}/{snap.get('total_accounts', 0)}活跃{pal.BORDER}] "
            f"[{pal.DIM}RPM:{pal.TEXT}{rpm}{pal.BORDER}] "
            f"[{pal.DIM}P95:{pal.AMBER}{p95}{pal.BORDER}] "
            f"[{pal.DIM}已用:{pal.CYAN}{q_used_s}{pal.BORDER}] "
            f"[{pal.DIM}总:{pal.TEXT}{snap.get('total_requests', 0)}{pal.BORDER}]{pal.RESET}"
        )
    live = snap.get("in_flight") or []
    if live:
        counts = " ".join(
            f"{label}{sum(r.get('phase') == phase for r in live)}"
            for phase, label in (("queue", "排队"), ("ttft", "等首字"), ("output", "输出"))
        )
        summary = f"{pal.CYAN}{counts}{pal.RESET}  {summary}"
    lines.append(fit_ansi(summary, w))
    return lines


def _status_cell(pal: Palette, acc: dict[str, Any], tick: int) -> str:
    st = acc.get("status", "IDLE")
    needs_renew = bool(acc.get("needs_renew")) or st == "EXPIRED"
    spin = SPINNER_FRAMES[tick % len(SPINNER_FRAMES)]
    if st == "ACTIVE":
        if needs_renew:
            return f"{pal.CORAL}! 需续期{pal.RESET}"
        if acc.get("model_cooldowns"):
            return f"{pal.AMBER}模型冷却×{len(acc['model_cooldowns'])}{pal.RESET}"
        return f"{pal.MINT}• ACTIVE{pal.RESET}"
    if st == "COOL":
        if needs_renew:
            return f"{pal.CORAL}冷却·需续期{pal.RESET}"
        return f"{pal.AMBER}{spin} COOL {acc.get('cooldown_s', 0)}s{pal.RESET}"
    if st == "AUTH":
        return f"{pal.CYAN}{spin} 激活中{pal.RESET}"
    if st == "EXPIRED":
        return f"{pal.CORAL}! 需续期{pal.RESET}"
    if needs_renew:
        return f"{pal.CORAL}! 需续期{pal.RESET}"
    return f"{pal.ICE}~ 待命{pal.RESET}"


def _quota_cell(pal: Palette, acc: dict[str, Any], bar_len: int) -> str:
    """Solid █ = used, hollow ░ = unused/remaining."""
    q = acc.get("quota") or {}
    c5 = q.get("current_5h") or {}
    p5 = c5.get("usage_percentage")
    if p5 is not None:
        _, pct_lbl, _ = quantize_usage_pct(p5, bar_len)
        bar = progress_bar(pal, p5, bar_len)
        return f"{bar} {pal.TEXT}{pct_lbl:>3}{pal.RESET}"
    return f"{pal.DIM}额度未知{pal.RESET}"


def _route_cell(pal: Palette, acc: dict[str, Any], tick: int) -> str:
    st = acc.get("status", "IDLE")
    needs_renew = bool(acc.get("needs_renew")) or st == "EXPIRED"
    if st == "ACTIVE":
        pct = int(acc.get("route_share_pct") or 0)
        if acc.get("active_generations", 0) > 0:
            # Play live Braille particle spinner ONLY when this account is actively routing a conversation
            spin = SPINNER_FRAMES[(tick + int(acc.get("index", 0)) * 2) % len(SPINNER_FRAMES)]
            return f"{pal.CYAN}{spin}{pal.RESET} {pal.CYAN}路由中{pal.RESET}"
        if needs_renew:
            return f"{pal.CORAL}需续期{pal.RESET}"
        dot_col = pal.MINT if acc.get("is_active") else pal.DIM
        return f"{dot_col}•{pal.RESET} {pal.TEXT}{pct:>3}%{pal.RESET}"
    if st == "COOL":
        if needs_renew:
            rem_s = int(acc.get("cooldown_s") or 0)
            return f"{pal.CORAL}{rem_s}s续期{pal.RESET}" if rem_s >= 100 else f"{pal.CORAL}{rem_s}s 续期{pal.RESET}"
        reason = str(acc.get("cooldown_reason") or "429 限流")
        if reason == "连续上游报错":
            reason = "连续报错"
        return f"{pal.CORAL if '限流' in reason else pal.AMBER}{reason}{pal.RESET}"
    if st == "EXPIRED":
        return f"{pal.CORAL}需续期{pal.RESET}"
    if st == "AUTH":
        return f"{pal.CYAN}{SPINNER_FRAMES[tick % len(SPINNER_FRAMES)]} 连接{pal.RESET}"
    if needs_renew:
        return f"{pal.CORAL}需续期{pal.RESET}"
    return f"{pal.DIM}待激活{pal.RESET}"


def _render_account_pool_box(pal: Palette, snap: dict[str, Any], ui: UIState, width: int, body_rows: int) -> list[str]:
    accounts = snap.get("accounts") or []
    # Reserve 2 rows at bottom of left panel: divider + total summary
    list_rows = max(1, body_rows - 4)
    start, end = _sync_account_scroll(ui, len(accounts), list_rows)
    right_tag = f"{pal.DIM}第 {start + 1}-{end} / {len(accounts)} 个{pal.RESET}" if len(accounts) > list_rows else ""

    lines = [box_top(pal, "账号池 | WEB ACCOUNT POOL", width, right_tag=right_tag)]
    inner = max(24, width - 4)
    show_idx = width >= 69
    show_lat = width >= 64

    c_idx = 3 if show_idx else 0
    c_tier = 5
    c_stat = 11
    c_lat = 5 if show_lat else 0
    c_route = 8
    # Account column includes "> " indicator
    fixed_seps = 2 * (4 + (1 if show_idx else 0) + (1 if show_lat else 0))
    rem = inner - c_idx - c_tier - c_stat - c_lat - c_route - fixed_seps
    c_name = max(9, min(14, rem // 3 + 2))
    c_quota = max(12, rem - c_name)
    bar_len = max(5, min(10, c_quota - 7))

    def _mk_row(idx_v, name_v, tier_v, stat_v, quota_v, lat_v, route_v) -> str:
        cols_arr = []
        if show_idx:
            cols_arr.append(fit_ansi(idx_v, c_idx))
        cols_arr.append(fit_ansi(name_v, c_name))
        cols_arr.append(fit_ansi(tier_v, c_tier))
        cols_arr.append(fit_ansi(stat_v, c_stat))
        cols_arr.append(fit_ansi(quota_v, c_quota))
        if show_lat:
            cols_arr.append(fit_ansi(lat_v, c_lat))
        cols_arr.append(fit_ansi(route_v, c_route))
        return f"{pal.BORDER}│ {pal.RESET}".join(cols_arr)

    sep_widths = ([c_idx] if show_idx else []) + [c_name, c_tier, c_stat, c_quota] + ([c_lat] if show_lat else []) + [c_route]
    sep_parts = [f"{'─' * sep_widths[0]}"] + [f"{'─' * (sw + 1)}" for sw in sep_widths[1:]]
    sep_line = f"{pal.BORDER}{'┼'.join(sep_parts)}{pal.RESET}"

    hdr = _mk_row(
        f"{pal.DIM}Idx{pal.RESET}",
        f"{pal.DIM}  账号{pal.RESET}",
        f"{pal.DIM}等级{pal.RESET}",
        f"{pal.DIM}状态{pal.RESET}",
        f"{pal.DIM}5小时已用{pal.RESET}",
        f"{pal.DIM}延迟{pal.RESET}",
        f"{pal.DIM}路由{pal.RESET}",
    )
    lines.append(box_row(pal, hdr, width))
    lines.append(box_row(pal, sep_line, width))

    for pos in range(start, end):
        acc = accounts[pos]
        is_sel = pos == ui.selected_account
        bg = pal.BG_SELECT if is_sel else ""
        ptr = f"{pal.CYAN}{pal.BOLD}>{pal.RESET} " if is_sel else ("* " if acc.get("is_active") else "  ")
        alias = str(acc.get("alias", "-"))
        name_col = pal.WHITE + pal.BOLD if (is_sel or acc.get("is_active")) else pal.TEXT
        tier_raw = (acc.get("tier") or (acc.get("quota") or {}).get("tier") or "-").upper()
        tier_col = pal.PURPLE if tier_raw == "ULTRA" else (pal.CYAN if tier_raw == "PRO" else pal.DIM)

        row_str = _mk_row(
            f"{pal.DIM}{acc.get('index', 0):02d}{pal.RESET}",
            f"{ptr}{name_col}{alias}{pal.RESET}",
            f"{tier_col}{tier_raw}{pal.RESET}",
            _status_cell(pal, acc, ui.tick),
            _quota_cell(pal, acc, bar_len),
            f"{pal.AMBER}{fmt_latency(acc.get('avg_latency_s'))}{pal.RESET}",
            _route_cell(pal, acc, ui.tick),
        )
        lines.append(box_row(pal, row_str, width, bg=bg))

    while len(lines) < body_rows - 1:
        lines.append(box_row(pal, "", width))

    # Bottom summary row inside left box (matching design mockup)
    lines.append(box_row(pal, f"{pal.BORDER}{'─' * inner}{pal.RESET}", width))
    parts = [
        f"{pal.MINT}{snap.get('active_accounts', 0)} 活跃{pal.DIM}",
        f"{pal.AMBER}{snap.get('cooling_accounts', 0)} 冷却{pal.DIM}",
        f"{pal.ICE}{snap.get('idle_accounts', 0)} 待命{pal.DIM}",
        f"{pal.CORAL}{snap.get('expired_accounts', 0)} 失效{pal.DIM}",
    ]
    auth_n = int(snap.get("authenticating_accounts") or 0)
    if auth_n > 0:
        parts.append(f"{pal.CYAN}{auth_n} 激活中{pal.DIM}")
    closed_n = int(snap.get("closed_accounts") or 0)
    if closed_n > 0:
        parts.append(f"{pal.DIM}{closed_n} 关闭")
    summary_txt = f"{pal.DIM}共 {pal.TEXT}{snap.get('total_accounts', 0)}{pal.DIM} 个账号 ({', '.join(parts)}){pal.RESET}"
    renew_accounts = _renew_needed_accounts(snap)
    if renew_accounts:
        renew_names = _format_renew_names(renew_accounts)
        summary_txt += f" {pal.BORDER}|{pal.RESET} {pal.CORAL}{pal.BOLD}! 建议续期: {renew_names}{pal.RESET}"
    lines.append(box_row(pal, summary_txt, width))
    lines.append(box_bottom(pal, width))
    return lines


def _redact_model_url(value: object) -> str:
    # The request's model field is client supplied, including on local responses.
    name = str(value)
    return "-" if "://" in name else name


def _render_telemetry_box(pal: Palette, snap: dict[str, Any], ui: UIState, width: int, body_rows: int) -> list[str]:
    lines = [box_top(pal, "实时遥测与健康 | LIVE TELEMETRY", width)]
    inner = max(24, width - 4)

    tkn_s = float(snap.get("tokens_per_sec") or 0.0)
    tkn_str = f"{tkn_s / 1000.0:.1f}k" if tkn_s >= 1000 else f"{int(round(tkn_s))}"
    line_thr = f"{pal.TEXT}估计输出速率: {pal.CYAN}~{tkn_str} tkn/s{pal.RESET}"

    err_rate = float(snap.get("error_rate") or 0.0)
    total = int(snap.get("total_requests") or 0)
    line_qual = (
        f"{pal.TEXT}本次运行失败率:{pal.RESET} {pal.MINT if err_rate < 1 else pal.CORAL}{err_rate:.1f}%{pal.RESET} "
        f"{pal.DIM}共{total}次{pal.RESET}"
    )

    # Heartbeat indicator: steady calm when idle, pulses actively only while routing conversations
    routing = _is_routing_now(snap)
    af_on = bool(snap.get("auto_failover", True))
    if af_on:
        heart_col = pal.MINT if (not routing or (ui.tick // 3) % 2 == 0) else pal.CYAN
        line_hb = (
            f"{pal.TEXT}自动切号守护:{pal.RESET} "
            f"{pal.BORDER}[{heart_col}♥{pal.RESET} {pal.MINT}运行正常 (遇限自动换号){pal.BORDER}]{pal.RESET}"
        )
    else:
        line_hb = (
            f"{pal.TEXT}自动切号守护:{pal.RESET} "
            f"{pal.BORDER}[{pal.AMBER}~ 已关闭 (仅手动切换){pal.BORDER}]{pal.RESET}"
        )

    wave_title = f"{pal.DIM}60秒实时脉冲波形 (Braille Dot-Matrix):{pal.RESET}"
    wave_rows_h = 4 if body_rows >= 11 else (3 if body_rows >= 9 else 2)
    wave_lines = render_braille_waveform(
        pal,
        snap.get("braille_60s") or [0] * 60,
        inner,
        rows=wave_rows_h,
        tick=ui.tick,
        active_routing=routing,
    )

    lb_on = bool(snap.get("load_balance", True))
    sched_txt = "多号轮流" if lb_on else "单号固定"
    af_tag = "[遇限自动切号]" if af_on else "[手动切号]"
    line_strat = f"{pal.DIM}调度方式:{pal.RESET} {pal.TEXT}{sched_txt}{pal.RESET} {pal.CYAN if af_on else pal.AMBER}{af_tag}{pal.RESET}"

    mdist = snap.get("model_distribution") or []
    if mdist:
        dist_s = ", ".join(f"{_redact_model_url(m['name'])} ({m['pct']}%)" for m in mdist[:3])
        line_dist = f"{pal.DIM}模型分布:{pal.RESET} {pal.TEXT}{dist_s}{pal.RESET}"
    else:
        keep_s = snap.get("keepalive_in_s")
        keep_txt = f"{keep_s // 60}m" if isinstance(keep_s, int) else "-"
        line_dist = f"{pal.DIM}网络出口:{pal.RESET} {pal.TEXT}{snap.get('proxy', '直连')}{pal.RESET} {pal.BORDER}|{pal.RESET} {pal.DIM}保活:{keep_txt} | 本地标题:{snap.get('local_title_count', 0)}{pal.RESET}"

    if body_rows >= 12:
        body = [line_thr, line_qual, line_hb, "", wave_title, *wave_lines, line_strat, line_dist]
    elif body_rows >= 11:
        body = [line_thr, line_qual, line_hb, wave_title, *wave_lines, line_strat, line_dist]
    elif body_rows >= 9:
        body = [line_thr, line_qual, line_hb, wave_title, *wave_lines, line_strat]
    else:
        body = [line_thr, line_qual, line_hb, line_strat, line_dist]

    for i in range(body_rows):
        lines.append(box_row(pal, body[i] if i < len(body) else "", width))
    lines.append(box_bottom(pal, width))
    return lines


_LIVE_PHASE_LABELS = {"queue": "排队中", "ttft": "等首字", "output": "输出中"}


def _secs(sec: float | None, *, unit: bool = True) -> str:
    if sec is None:
        return "-"
    return f"{sec:.1f}s" if unit else f"{sec:.1f}"


def _compact_chars(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _format_live_phase(pal: Palette, inf: dict[str, Any], *, wide: bool) -> str:
    elapsed_s = float(inf.get("elapsed_s") or 0.0)
    phase = inf.get("phase") or "queue"
    q = inf.get("queue_s")
    if q is None and "phase" not in inf:
        q = elapsed_s
    t, o = inf.get("ttft_s"), inf.get("output_s")
    label = _LIVE_PHASE_LABELS.get(phase, _LIVE_PHASE_LABELS["queue"])
    if wide:
        segs = f"排{_secs(q)} 首{_secs(t)} 出{_secs(o)}"
    else:
        segs = f"排{_secs(q, unit=False)}首{_secs(t, unit=False)}出{_secs(o, unit=False)}"
    return f"{pal.AMBER}{label}{pal.RESET} {pal.DIM}{segs}{pal.RESET} {pal.AMBER}共{elapsed_s:.1f}s{pal.RESET}"


def _format_log_entry(pal: Palette, entry: dict[str, Any], width: int) -> str:
    ts = str(entry.get("time", "--:--:--"))
    method = str(entry.get("method", "POST"))
    path = str(entry.get("path", "/v1/chat/completions"))
    acc = str(entry.get("account", "-"))
    model = _redact_model_url(entry.get("model", "-"))
    code = int(entry.get("status_code") or 200)
    st_txt = str(entry.get("status") or "ok")
    tot = entry.get("total_s")
    tkn = int(entry.get("tokens_est") or 0)
    note = str(entry.get("note") or "")

    if method == "FAIL" or code >= 400:
        st_s = f"{pal.CORAL}{code} ERR{pal.RESET}"
        if note:
            tail_s = (
                f"{pal.CORAL}{note}{pal.RESET}"
                if st_txt.lower() in note.lower()
                else f"{pal.CORAL}{st_txt} | {note}{pal.RESET}"
            )
        else:
            tail_s = f"{pal.CORAL}{st_txt}{pal.RESET}"
    elif method == "SYS":
        st_s = f"{pal.CYAN}SYS OK {pal.RESET}"
        tail_s = f"{pal.CYAN}{note or st_txt}{pal.RESET}"
    else:
        st_s = f"{pal.MINT}200 OK {pal.RESET}"
        lat_s = f"{pal.AMBER}{fmt_latency(tot):>5}{pal.RESET}"
        tkn_s = f"{pal.DIM}~{tkn:,} tkn{pal.RESET}" if tkn > 0 else f"{pal.DIM}-{pal.RESET}"
        note_s = f"{pal.MINT if '切号成功' in note else pal.CYAN}{note}{pal.RESET}" if note else ""
        extra = f" {pal.BORDER}|{pal.RESET} {note_s}" if note else ""
        if entry.get("queue_s") is None:
            tail_s = f"{lat_s} {pal.BORDER}|{pal.RESET} {tkn_s}{extra}"
        else:
            q, wt, out = entry.get("queue_s"), entry.get("wait_s"), entry.get("output_s")
            wire = int(entry.get("wire_chars") or 0)
            if width >= 106:
                seg_s = f"{pal.DIM}排{_secs(q)} 首{_secs(wt)} 出{_secs(out)}{pal.RESET}"
                wire_s = f"{pal.DIM}{wire:,}字{pal.RESET}" if wire > 0 else f"{pal.DIM}-{pal.RESET}"
                sep = f" {pal.BORDER}|{pal.RESET} "
                flags_s = f"{note_s}{sep}" if note else ""
                # Flags ahead of prompt size and token estimate so the box cut drops the latter first.
                tail_s = f"{lat_s} {seg_s}{sep}{flags_s}{wire_s}{sep}{tkn_s}"
            else:
                # Narrow: drop token estimate, unit-less segments; flags before prompt size so they survive truncation.
                seg_s = f"{pal.DIM}排{_secs(q, unit=False)}首{_secs(wt, unit=False)}出{_secs(out, unit=False)}{pal.RESET}"
                parts = [lat_s, seg_s]
                if note_s:
                    parts.append(note_s)
                if wire > 0:
                    parts.append(f"{pal.DIM}{_compact_chars(wire)}字{pal.RESET}")
                tail_s = " ".join(parts)

    if width >= 106:
        m_col = fit_ansi(f"{pal.TEXT}{method}{pal.RESET}", 4)
        p_col = fit_ansi(f"{pal.DIM}{path}{pal.RESET}", 20)
        a_col = fit_ansi(f"{pal.WHITE}{acc}{pal.RESET}", 7)
        md_col = fit_ansi(f"{pal.TEXT}{model}{pal.RESET}", 17)
        return (
            f"{pal.DIM}[{ts}]{pal.RESET} {m_col} {p_col} -> "
            f"{a_col} {pal.BORDER}|{pal.RESET} "
            f"{md_col} {pal.BORDER}|{pal.RESET} {st_s} {pal.BORDER}|{pal.RESET} {tail_s}"
        )
    a_col = fit_ansi(f"{pal.WHITE}{acc}{pal.RESET}", 6)
    md_col = fit_ansi(f"{pal.TEXT}{model}{pal.RESET}", 14)
    return (
        f"{pal.DIM}[{ts}]{pal.RESET} {a_col} {pal.BORDER}|{pal.RESET} "
        f"{md_col} {pal.BORDER}|{pal.RESET} {st_s} {pal.BORDER}|{pal.RESET} {tail_s}"
    )


_ERROR_LABELS = {
    (503, "gateway_queue_full"): "本机队满",
    (503, "gateway_queue_timeout"): "排队超时",
    (503, "upstream_overloaded"): "上游过载",
    (499, "client_disconnected"): "客户端断开",
}


def _render_logs_box(pal: Palette, snap: dict[str, Any], ui: UIState, width: int, max_rows: int, *, scrollable: bool = False) -> list[str]:
    logs = list(reversed(snap.get("recent_logs") or []))
    in_flights = snap.get("in_flight") or []
    live_shown = min(len(in_flights), max_rows)
    hist_capacity = max(0, max_rows - live_shown)
    if scrollable:
        ui.follow_history(logs)
        ui.last_log_page_size = max(1, hist_capacity)

    right_tag = ""
    if scrollable and logs:
        start = min(ui.log_scroll, max(0, len(logs) - 1))
        if hist_capacity <= 0:
            right_tag = f"{pal.DIM}实时 {live_shown} | 历史 0 / {len(logs)} (↑/↓ 滚动, C 清空){pal.RESET}"
        else:
            end = min(len(logs), start + hist_capacity)
            right_tag = f"{pal.DIM}显示 {start + 1}-{end} / {len(logs)} (↑/↓ 滚动, C 清空){pal.RESET}"

    if scrollable and ui.anchor_lost:
        right_tag = f"{pal.AMBER}超出缓存 · Home 跟随最新{pal.RESET}"

    lines = [box_top(pal, "实时请求流 | LIVE REQUEST STREAM", width, right_tag=right_tag)]
    rows: list[str] = []
    spin = SPINNER_FRAMES[ui.tick % len(SPINNER_FRAMES)]
    for inf in in_flights[:max_rows]:
        inf_acc = "待分配" if inf.get("phase") == "queue" else str(inf.get("account", "-"))
        inf_model = _redact_model_url(inf.get("model", "-"))
        phase_s = _format_live_phase(pal, inf, wide=width >= 106)
        if width >= 106:
            a_col = fit_ansi(f"{pal.WHITE}{inf_acc}{pal.RESET}", 7)
            md_col = fit_ansi(f"{pal.CYAN}{inf_model}{pal.RESET}", 17)
            rows.append(
                f"{pal.DIM}[{inf['time']}]{pal.RESET} {pal.CYAN}{spin} LIVE{pal.RESET} "
                f"{pal.DIM}{'/v1/chat/completions':<20}{pal.RESET} -> "
                f"{a_col} {pal.BORDER}|{pal.RESET} {md_col} "
                f"{pal.BORDER}|{pal.RESET} {phase_s}"
            )
        else:
            a_col = fit_ansi(f"{pal.WHITE}{inf_acc}{pal.RESET}", 6)
            md_col = fit_ansi(f"{pal.CYAN}{inf_model}{pal.RESET}", 14)
            rows.append(
                f"{pal.DIM}[{inf['time']}]{pal.RESET} {pal.CYAN}{spin} LIVE{pal.RESET} "
                f"{a_col} {pal.BORDER}|{pal.RESET} {md_col} "
                f"{pal.BORDER}|{pal.RESET} {phase_s}"
            )

    offset = ui.log_scroll if scrollable else 0
    for entry in logs[offset:]:
        if len(rows) >= max_rows:
            break
        label = _ERROR_LABELS.get((entry.get("status_code"), entry.get("status")))
        if label:
            entry = dict(entry, status=label)
        rows.append(_format_log_entry(pal, entry, width))

    if not rows:
        rows.append(f"{pal.DIM}等待 OpenCode / OpenAI 客户端请求接入 http://127.0.0.1:{snap.get('port', 48963)}/v1 ...{pal.RESET}")

    for i in range(max_rows):
        lines.append(box_row(pal, rows[i] if i < len(rows) else "", width))
    lines.append(box_bottom(pal, width))
    return lines


def _format_detail_quota(
    pal: Palette,
    used_pct: float | None,
    credits: str,
    reset_str: str,
    col_w: int,
) -> str:
    if used_pct is None:
        return f"{pal.DIM}额度未知 @{reset_str}{pal.RESET}"
    if col_w >= 30:
        bar_len = 8
    elif col_w >= 26:
        bar_len = 6
    else:
        bar_len = 5
    _, pct_lbl, _ = quantize_usage_pct(used_pct, bar_len)
    bar = progress_bar(pal, used_pct, bar_len)
    pct_part = f"{pct_lbl:>3}"
    full = f"{bar} {pct_part} {pal.DIM}余{credits or '-'} @{reset_str}{pal.RESET}"
    if col_w >= 28 or vis_width(full) <= col_w:
        return full
    return f"{bar} {pct_part} {pal.DIM}@{reset_str}{pal.RESET}"


def _render_accounts_detail_view(pal: Palette, snap: dict[str, Any], ui: UIState, w: int, avail_h: int) -> list[str]:
    """Tab [2] Expanded Accounts & Dual-Window Quota Detail View."""
    body_rows = max(6, avail_h - 2)
    accounts = snap.get("accounts") or []
    list_rows = max(1, body_rows - 4)
    start, end = _sync_account_scroll(ui, len(accounts), list_rows)

    title = "账号池详情与双窗口额度 | ACCOUNTS DETAIL"
    all_reserved = bool(accounts) and all(row.get("reserved") for row in accounts)
    if any(row.get("reserved") for row in accounts):
        title = "账号池 · " + ("全保留回退默认池" if all_reserved else "保留号不进默认池")
    if len(accounts) > list_rows:
        range_tag = f"{pal.CYAN}第 {start + 1}-{end} / {len(accounts)} 个{pal.RESET}"
        full_tag = f"{range_tag} {pal.BORDER}|{pal.RESET} {pal.DIM}↑/↓ 选号 | Enter 设为当前 | F2 续期{pal.RESET}"
        right_tag = full_tag if (vis_width(f"─ {title} ") + vis_width(f" {full_tag} ─") <= max(2, w - 2)) else range_tag
    else:
        right_tag = f"{pal.DIM}↑/↓ 选号 | Enter 设为当前 | R 同步额度 | F2 续期{pal.RESET}"

    lines = [box_top(pal, title, w, right_tag=right_tag)]
    inner = max(30, w - 4)

    c_name = 12
    c_tier = 6
    c_stat = 11
    # 4 column separators ("│ "), exact width = 8 columns
    rem = max(36, inner - c_name - c_tier - c_stat - 8)
    c_5h = rem // 2
    c_wk = rem - c_5h

    def _drow(a, b, c, d, e) -> str:
        return (
            f"{fit_ansi(a, c_name)}{pal.BORDER}│ {pal.RESET}"
            f"{fit_ansi(b, c_tier)}{pal.BORDER}│ {pal.RESET}"
            f"{fit_ansi(c, c_stat)}{pal.BORDER}│ {pal.RESET}"
            f"{fit_ansi(d, c_5h)}{pal.BORDER}│ {pal.RESET}"
            f"{fit_ansi(e, c_wk)}"
        )

    hdr = _drow(
        f"{pal.DIM}  账号别名{pal.RESET}",
        f"{pal.DIM}等级{pal.RESET}",
        f"{pal.DIM}状态{pal.RESET}",
        f"{pal.DIM}5小时已用 (余量/复位){pal.RESET}",
        f"{pal.DIM}本周已用 (余量/复位){pal.RESET}",
    )
    sep = f"{pal.BORDER}{'─' * c_name}┼{'─' * (c_tier + 1)}┼{'─' * (c_stat + 1)}┼{'─' * (c_5h + 1)}┼{'─' * (c_wk + 1)}{pal.RESET}"
    lines.append(box_row(pal, hdr, w))
    lines.append(box_row(pal, sep, w))

    for pos in range(start, end):
        acc = accounts[pos]
        is_sel = pos == ui.selected_account
        bg = pal.BG_SELECT if is_sel else ""
        ptr = f"{pal.CYAN}{pal.BOLD}>{pal.RESET} " if is_sel else ("* " if acc.get("is_active") else "  ")
        q = acc.get("quota") or {}
        c5 = q.get("current_5h") or {}
        wk = q.get("weekly") or {}

        p5 = c5.get("usage_percentage")
        cr5 = fmt_credits(c5.get("remaining_credits"))
        r5 = fmt_reset(c5.get("reset_at"), short_5h=True)
        txt5 = _format_detail_quota(pal, p5, cr5, r5, c_5h)

        pw = wk.get("usage_percentage")
        crw = fmt_credits(wk.get("remaining_credits"))
        rw = fmt_reset(wk.get("reset_at"), compact=True)
        txtw = _format_detail_quota(pal, pw, crw, rw, c_wk)

        tier_raw = (acc.get("tier") or q.get("tier") or "-").upper()
        tier_col = pal.PURPLE if tier_raw == "ULTRA" else (pal.CYAN if tier_raw == "PRO" else pal.DIM)
        scope = ""
        if acc.get("reserved"):
            scope = "回退" if all_reserved else "保留"
        row_s = _drow(
            f"{ptr}{pal.AMBER}{scope}{pal.WHITE}{pal.BOLD if is_sel else ''}{acc.get('alias', '-')}{pal.RESET}",
            f"{tier_col}{tier_raw}{pal.RESET}",
            _status_cell(pal, acc, ui.tick),
            txt5,
            txtw,
        )
        lines.append(box_row(pal, row_s, w, bg=bg))

    # Show selected account detail card at bottom
    while len(lines) < body_rows - 1:
        lines.append(box_row(pal, "", w))
    lines.append(box_row(pal, f"{pal.BORDER}{'─' * inner}{pal.RESET}", w))
    if accounts:
        sel = accounts[min(ui.selected_account, len(accounts) - 1)]
        stamp = (sel.get("quota") or {}).get("updated_at")
        cache = f"缓存时间 {stamp}" if stamp else "未同步"
        renew_accounts = _renew_needed_accounts(snap)
        sel_needs_renew = bool(sel.get("needs_renew")) or sel.get("status") == "EXPIRED"
        if sel_needs_renew:
            reason_s = f"({sel.get('renew_reason')})" if sel.get("renew_reason") else ""
            cool_s = f" 冷却{sel.get('cooldown_s', 0)}s" if sel.get("status") == "COOL" else ""
            det = (
                f"{pal.CORAL}{pal.BOLD}! 建议续期: {sel.get('alias')}{reason_s}{cool_s} (按 F2 续期){pal.RESET} "
                f"{pal.BORDER}|{pal.RESET} "
                f"{pal.DIM}总请求 {pal.TEXT}{sel.get('total_requests', 0)}{pal.DIM} | "
                f"成功率 {pal.MINT}{sel.get('success_rate') if sel.get('success_rate') is not None else '-'}%{pal.RESET}"
            )
        elif renew_accounts:
            hint_s = _format_renew_hint(renew_accounts, compact=(w < 104))
            if w >= 104:
                det = (
                    f"{pal.CYAN}选中槽位 [{sel.get('alias')}]:{pal.RESET} "
                    f"{pal.DIM}总请求 {pal.TEXT}{sel.get('total_requests', 0)}{pal.DIM} | "
                    f"成功率 {pal.MINT}{sel.get('success_rate') if sel.get('success_rate') is not None else '-'}%{pal.RESET} "
                    f"{pal.BORDER}|{pal.RESET} {pal.CORAL}{pal.BOLD}! {hint_s}{pal.RESET}"
                )
            else:
                det = (
                    f"{pal.CORAL}{pal.BOLD}! {hint_s}{pal.RESET} "
                    f"{pal.BORDER}|{pal.RESET} {pal.DIM}选中[{sel.get('alias')}]{pal.RESET}"
                )
        else:
            det = (
                f"{pal.CYAN}选中槽位 [{sel.get('alias')}]:{pal.RESET} "
                f"{pal.DIM}总请求 {pal.TEXT}{sel.get('total_requests', 0)}{pal.DIM} | "
                f"平均延迟 {pal.AMBER}{fmt_latency(sel.get('avg_latency_s'))}{pal.DIM} | "
                f"成功率 {pal.MINT}{sel.get('success_rate') if sel.get('success_rate') is not None else '-'}%{pal.RESET}"
            )
        lines.append(box_row(pal, f"{pal.DIM}{cache}{pal.RESET} | {det}", w))
    else:
        lines.append(box_row(pal, f"{pal.DIM}暂无账号，按 F2 添加第一个 Google 账号{pal.RESET}", w))
    lines.append(box_bottom(pal, w))
    return lines


def _render_settings_view(pal: Palette, snap: dict[str, Any], ui: UIState, w: int, avail_h: int) -> list[str]:
    """Tab [4] Interactive Settings & Shortcut Guide (also opened via F1 / ESC)."""
    body_rows = max(8, avail_h - 2)
    left_w = int(w * 0.54)
    right_w = w - left_w - 2

    lb_on = bool(snap.get("load_balance", True))
    af_on = bool(snap.get("auto_failover", True))
    items = [
        ("多号轮流调度", f"{pal.MINT}[已开启]{pal.RESET}" if lb_on else f"{pal.AMBER}[已关闭]{pal.RESET}", "新对话与并发任务在多个活跃账号间自动错峰"),
        ("遇限自动切号", f"{pal.MINT}[已开启]{pal.RESET}" if af_on else f"{pal.AMBER}[已关闭]{pal.RESET}", "遇到 429 限流或额度耗尽时自动切至备用号重试"),
        ("立即同步网页额度", f"{pal.CYAN}[回车执行]{pal.RESET}", "向当前活跃账号拉取最新 5 小时与本周算力余量"),
        ("添加或续期账号槽位", f"{pal.CYAN}[回车进入]{pal.RESET}", "打开隔离浏览器录入新号或刷新失效 Cookie"),
        ("复制客户端接入参数", f"{pal.CYAN}[回车复制]{pal.RESET}", "复制 Base URL 与 API Key 到剪贴板"),
        ("移除账号槽位", f"{pal.CORAL}[回车移除]{pal.RESET}", "停服后回到启动器，确认后删除凭据与隔离浏览器目录"),
    ]
    # Narrow/short terminals: drop description rows rather than clipping trailing items.
    with_desc = body_rows >= len(items) * 2

    l_lines = [box_top(pal, "运行设置 | SETTINGS (↑/↓ 选择 · Enter 切换)", left_w)]
    for idx, (title, badge, desc) in enumerate(items):
        is_sel = idx == ui.selected_setting
        bg = pal.BG_SELECT if is_sel else ""
        ptr = f"{pal.CYAN}{pal.BOLD}>{pal.RESET} " if is_sel else "  "
        title_cell = fit_ansi(f"{pal.WHITE}{pal.BOLD if is_sel else ''}{title}{pal.RESET}", 20, bg=bg)
        l_lines.append(box_row(pal, f"{ptr}{title_cell} {badge}", left_w, bg=bg))
        if with_desc:
            l_lines.append(box_row(pal, f"    {pal.DIM}{desc}{pal.RESET}", left_w, bg=bg))
    while len(l_lines) < body_rows + 1:
        l_lines.append(box_row(pal, "", left_w))
    l_lines.append(box_bottom(pal, left_w))

    help_rows = [
        f"{pal.CYAN}[1]-[4] / Tab{pal.RESET}   {pal.TEXT}切换顶部四个功能视图{pal.RESET}",
        f"{pal.CYAN}↑ / ↓ (j / k){pal.RESET}   {pal.TEXT}在账号池/日志/设置中移动光标{pal.RESET}",
        f"{pal.CYAN}Enter{pal.RESET}           {pal.TEXT}激活选中账号 或 确认当前设置项{pal.RESET}",
        f"{pal.CYAN}F2 / A{pal.RESET}          {pal.TEXT}添加新账号 或 续期已有账号 Cookie{pal.RESET}",
        f"{pal.CYAN}Delete / F8{pal.RESET}     {pal.TEXT}移除选中账号槽位 (回启动器确认){pal.RESET}",
        f"{pal.CYAN}R{pal.RESET}               {pal.TEXT}立即同步当前账号 5h/本周网页额度{pal.RESET}",
        f"{pal.CYAN}F5 / L{pal.RESET}          {pal.TEXT}开关「多号轮流」错峰调度{pal.RESET}",
        f"{pal.CYAN}F6 / F{pal.RESET}          {pal.TEXT}开关「遇限自动切号」保护{pal.RESET}",
        f"{pal.CYAN}T{pal.RESET}               {pal.TEXT}实时切换浅色/深色配色{pal.RESET}",
        f"{pal.CYAN}C / Q{pal.RESET}           {pal.TEXT}清空界面请求流 / 安全退出网关{pal.RESET}",
        "",
        f"{pal.DIM}监听地址: http://127.0.0.1:{snap.get('port', 48963)}/v1{pal.RESET}",
        f"{pal.DIM}客户端填 127.0.0.1 非 localhost{pal.RESET}",
        f"{pal.DIM}代理出口: {snap.get('proxy', '直连')} | 凭据存储: 本机 DPAPI 加密{pal.RESET}",
    ]
    r_lines = [box_top(pal, "快捷键速查与安全状态 | HELP", right_w)]
    for i in range(body_rows):
        r_lines.append(box_row(pal, help_rows[i] if i < len(help_rows) else "", right_w))
    r_lines.append(box_bottom(pal, right_w))

    return [f"{l}  {r}" for l, r in zip(l_lines, r_lines)]


def _render_footer(pal: Palette, snap: dict[str, Any], ui: UIState, w: int) -> list[str]:
    lb_s = f"{pal.MINT}开{pal.RESET}" if snap.get("load_balance", True) else f"{pal.AMBER}关{pal.RESET}"
    af_s = f"{pal.MINT}开{pal.RESET}" if snap.get("auto_failover", True) else f"{pal.AMBER}关{pal.RESET}"
    # Delete / F8 removal hints are shown on the [1] overview only; other views keep their footer.
    overview = ui.active_tab == 1
    del_key = f"{pal.CYAN}Del/F8{pal.RESET} {pal.DIM}删号{pal.RESET} {pal.BORDER}|{pal.RESET} " if overview else ""

    if w >= 106:
        # The full wide bar plus Del/F8 needs 109 columns; below that F6 uses the narrow label.
        af_label = "切号" if overview and w < 109 else "自动切号"
        hotkeys = (
            f"{pal.CYAN}F1{pal.RESET} {pal.DIM}帮助{pal.RESET} {pal.BORDER}|{pal.RESET} "
            f"{pal.CYAN}F2{pal.RESET} {pal.DIM}添加账号{pal.RESET} {pal.BORDER}|{pal.RESET} "
            f"{del_key}"
            f"{pal.CYAN}F3{pal.RESET} {pal.DIM}账号池{pal.RESET} {pal.BORDER}|{pal.RESET} "
            f"{pal.CYAN}F4{pal.RESET} {pal.DIM}日志{pal.RESET} {pal.BORDER}|{pal.RESET} "
            f"{pal.CYAN}F5{pal.RESET} {pal.DIM}轮流:{lb_s} {pal.BORDER}|{pal.RESET} "
            f"{pal.CYAN}F6{pal.RESET} {pal.DIM}{af_label}:{af_s} {pal.BORDER}|{pal.RESET} "
            f"{pal.CYAN}R{pal.RESET} {pal.DIM}同步额度{pal.RESET} {pal.BORDER}|{pal.RESET} "
            f"{pal.CYAN}Q{pal.RESET} {pal.DIM}退出{pal.RESET}"
        )
    else:
        hotkeys = (
            f"{pal.CYAN}F1{pal.RESET}{pal.DIM}帮助{pal.RESET} {pal.BORDER}|{pal.RESET} "
            f"{pal.CYAN}F2{pal.RESET}{pal.DIM}增号{pal.RESET} {pal.BORDER}|{pal.RESET} "
            f"{del_key}"
            f"{pal.CYAN}F5{pal.RESET}{pal.DIM}轮流:{lb_s} {pal.BORDER}|{pal.RESET} "
            f"{pal.CYAN}F6{pal.RESET}{pal.DIM}切号:{af_s} {pal.BORDER}|{pal.RESET} "
            f"{pal.CYAN}R{pal.RESET}{pal.DIM}额度{pal.RESET} {pal.BORDER}|{pal.RESET} "
            f"{pal.CYAN}Tab{pal.RESET}{pal.DIM}换页{pal.RESET} {pal.BORDER}|{pal.RESET} "
            f"{pal.CYAN}Q{pal.RESET}{pal.DIM}退出{pal.RESET}"
        )

    routing = _is_routing_now(snap)
    cursor = f"{pal.CYAN}█{pal.RESET}" if (not routing or (ui.tick // 4) % 2 == 0) else " "
    del_hint = ", Del/F8 移除" if overview else ""
    notice = str(snap.get("notice") or f"正在监听 :{snap.get('port', 48963)} (↑/↓ 选号, Enter 切换, F2/A 续期{del_hint})")
    now = time.monotonic()
    has_pending_exit = bool(
        ui.pending_exit_action and (ui.pending_exit_until <= 0.0 or now <= ui.pending_exit_until)
    )
    has_fresh_feedback = bool(ui.interactive_notice and now <= ui.interactive_notice_until)
    renew_accounts = _renew_needed_accounts(snap)
    if has_pending_exit:
        confirm_msg = ui.pending_exit_notice or notice
        cmd = f"{pal.MINT}{pal.BOLD}gpool{pal.RESET} {pal.CYAN}>{pal.RESET} {pal.AMBER}{pal.BOLD}{confirm_msg}{pal.RESET} {cursor}"
    elif renew_accounts:
        hint = _format_renew_hint(renew_accounts, compact=(w < 100))
        if w < 108 and has_fresh_feedback:
            names = _format_renew_names(renew_accounts)
            status_line = f"{pal.TEXT}{ui.interactive_notice}{pal.RESET} {pal.BORDER}|{pal.RESET} {pal.CORAL}! 续期:{names}{pal.RESET}"
        elif w >= 108 and notice and notice != "就绪" and "建议续期" not in notice:
            status_line = f"{pal.CORAL}{pal.BOLD}! {hint}{pal.RESET} {pal.BORDER}|{pal.RESET} {pal.DIM}{notice}{pal.RESET}"
        else:
            status_line = f"{pal.CORAL}{pal.BOLD}! {hint}{pal.RESET}"
        cmd = f"{pal.MINT}{pal.BOLD}gpool{pal.RESET} {pal.CYAN}>{pal.RESET} {status_line} {cursor}"
    else:
        cmd = f"{pal.MINT}{pal.BOLD}gpool{pal.RESET} {pal.CYAN}>{pal.RESET} {pal.TEXT}{notice}{pal.RESET} {cursor}"
    return [fit_ansi(hotkeys, w), fit_ansi(cmd, w)]


def _render_too_small(pal: Palette, snap: dict[str, Any], ui: UIState, cols: int, rows: int) -> str:
    w = max(28, min(cols, MIN_COLS - 1))
    st = snap.get("status", "RUNNING")
    st_col = pal.MINT if st == "RUNNING" else pal.CORAL
    spin = f" {pal.CYAN}{SPINNER_FRAMES[ui.tick % len(SPINNER_FRAMES)]}{pal.RESET}" if _is_routing_now(snap) else ""
    q = snap.get("active_quota") or {}
    p5 = (q.get("current_5h") or {}).get("usage_percentage")
    used_txt = quantize_usage_pct(p5)[1] if p5 is not None else "-"

    box = [
        box_top(pal, "GPOOL | 终端尺寸过小", w),
        box_row(pal, f"{pal.AMBER}当前 {cols}x{rows} (最小需要 {MIN_COLS}x{MIN_ROWS}){pal.RESET}", w),
        box_row(pal, f"{pal.TEXT}拉宽或拉高终端窗口后将自动恢复完整看板{pal.RESET}", w),
        box_row(pal, f"{pal.BORDER}{'─' * max(4, w - 4)}{pal.RESET}", w),
        box_row(pal, f"{st_col}• {st}{pal.RESET}{spin}  {pal.DIM}当前:{pal.WHITE}{snap.get('active_alias', 'main')}{pal.RESET}  {pal.DIM}5h已用:{pal.CYAN}{used_txt}{pal.RESET}", w),
        box_row(pal, f"{pal.DIM}快捷键仍可用: F2/A 增号续期 | R 同步额度 | Q 退出{pal.RESET}", w),
        box_bottom(pal, w),
    ]
    pad_top = max(0, (rows - len(box)) // 2)
    pad_left = " " * max(0, (cols - w) // 2)
    framed = ([""] * pad_top) + [f"{pad_left}{ln}" for ln in box]
    return "\r\n".join(framed[: max(1, rows)])


def render_frame(
    snap: dict[str, Any],
    cols: int = 124,
    rows: int = 34,
    *,
    ui: UIState | None = None,
    pal: Palette | None = None,
) -> str:
    """Pure responsive frame renderer supporting 4 views, TrueColor/256-color, and strict bounds."""
    palette = pal or Palette()
    state = ui or UIState()
    state.clamp(snap)

    if cols < MIN_COLS or rows < MIN_ROWS:
        return _render_too_small(palette, snap, state, cols, rows)

    w = min(cols, MAX_COLS)
    h = min(rows, MAX_ROWS)
    pad_left = " " * max(0, (cols - w) // 2)

    out: list[str] = []
    out.extend(_render_header(palette, snap, state, w, h))

    footer_h = 2
    avail_body = h - len(out) - footer_h

    if state.active_tab == 1:
        # Tab 1: Overview (Header + Middle Dual/Stacked + Bottom Request Stream)
        if w >= WIDE_SPLIT_COLS:
            left_w = int(w * 0.57)
            right_w = w - left_w - 2
            mid_body = 11 if avail_body >= 20 else (9 if avail_body >= 17 else 7)
            left_lines = _render_account_pool_box(palette, snap, state, left_w, mid_body)
            right_lines = _render_telemetry_box(palette, snap, state, right_w, mid_body)
            for l_ln, r_ln in zip(left_lines, right_lines):
                out.append(f"{l_ln}  {r_ln}")
        else:
            # Compact stacked layout for 84..103 cols
            acc_body = max(4, min(6, avail_body - 12))
            met_body = max(5, min(9, avail_body - (acc_body + 2) - 6))
            out.extend(_render_account_pool_box(palette, snap, state, w, acc_body))
            out.extend(_render_telemetry_box(palette, snap, state, w, met_body))

        rem_logs = h - len(out) - footer_h - 2
        log_rows = max(2, rem_logs)
        out.extend(_render_logs_box(palette, snap, state, w, log_rows, scrollable=False))

    elif state.active_tab == 2:
        out.extend(_render_accounts_detail_view(palette, snap, state, w, avail_body))

    elif state.active_tab == 3:
        log_rows = max(4, avail_body - 2)
        out.extend(_render_logs_box(palette, snap, state, w, log_rows, scrollable=True))

    else:
        out.extend(_render_settings_view(palette, snap, state, w, avail_body))

    out.extend(_render_footer(palette, snap, state, w))

    final_lines = [f"{pad_left}{ln}" if pad_left else ln for ln in out[:h]]
    return "\r\n".join(final_lines)
