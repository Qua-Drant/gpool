"""Reusable cyber-minimalist TUI widgets: 3D GPOOL gradient logo, Braille waveform, progress bars, boxes."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .theme import Palette, fit_ansi, sanitize_glyphs, vis_width

SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

# Classic 3D ANSI Shadow GPOOL (43 cols x 6 rows, 100% AtlasEngine built-in 1-col geometric glyphs)
_GPOOL_SHADOW_3D = (
    " ██████╗ ██████╗  ██████╗  ██████╗ ██╗     ",
    "██╔════╝ ██╔══██╗██╔═══██╗██╔═══██╗██║     ",
    "██║  ███╗██████╔╝██║   ██║██║   ██║██║     ",
    "██║   ██║██╔═══╝ ██║   ██║██║   ██║██║     ",
    "╚██████╔╝██║     ╚██████╔╝╚██████╔╝███████╗",
    " ╚═════╝ ╚═╝      ╚═════╝  ╚═════╝ ╚══════╝",
)

# Braille dot bitmask for 2 columns (0=left, 1=right) x 4 rows (0=top .. 3=bottom)
_BRAILLE_BITS = (
    (0x01, 0x08),
    (0x02, 0x10),
    (0x04, 0x20),
    (0x40, 0x80),
)


_LOGO_CACHE: dict[tuple[bool, str], tuple[str, ...]] = {}


def render_3d_logo(pal: Palette) -> list[str]:
    """Render diagonal cyan -> indigo 3D shadow GPOOL brand banner (cached by color depth and theme)."""
    key = (bool(pal.truecolor), pal.theme)
    cached = _LOGO_CACHE.get(key)
    if cached is not None:
        return list(cached)
    rows_out: list[str] = []
    max_col = max(len(line) for line in _GPOOL_SHADOW_3D) - 1
    max_row = len(_GPOOL_SHADOW_3D) - 1
    for r_idx, line in enumerate(_GPOOL_SHADOW_3D):
        buf: list[str] = []
        for c_idx, ch in enumerate(line):
            if ch == " ":
                buf.append(" ")
            else:
                t = 0.72 * (c_idx / max_col) + 0.28 * (r_idx / max_row)
                is_shadow = ch != "█"
                buf.append(pal.grad_fg(t, shadow=is_shadow) + ch)
        buf.append(pal.RESET)
        rows_out.append("".join(buf))
    _LOGO_CACHE[key] = tuple(rows_out)
    return rows_out


def box_top(pal: Palette, title: str, width: int, *, right_tag: str = "") -> str:
    inner = max(2, width - 2)
    left = ""
    if title:
        safe = sanitize_glyphs(title)
        left = f"─ {pal.WHITE}{pal.BOLD}{safe}{pal.RESET}{pal.BORDER} "
    right = ""
    if right_tag:
        safe_r = sanitize_glyphs(right_tag)
        right = f" {safe_r}{pal.RESET}{pal.BORDER} ─"
    rem = max(0, inner - vis_width(left) - vis_width(right))
    if vis_width(left) + vis_width(right) > inner:
        # Gracefully drop right tag first on tight terminals
        right = ""
        max_tw = max(0, inner - 3)
        fitted = fit_ansi(sanitize_glyphs(title), min(vis_width(title), max_tw)).rstrip()
        left = f"─ {pal.WHITE}{pal.BOLD}{fitted}{pal.RESET}{pal.BORDER} "
        rem = max(0, inner - vis_width(left))
    return f"{pal.BORDER}┌{left}{'─' * rem}{right}┐{pal.RESET}"


def box_row(pal: Palette, content: str, width: int, *, bg: str = "") -> str:
    inner = max(0, width - 4)
    if bg:
        return f"{pal.BORDER}│{pal.RESET}{bg} {pal.RESET}{fit_ansi(content, inner, bg=bg)}{bg} {pal.RESET}{pal.BORDER}│{pal.RESET}"
    return f"{pal.BORDER}│{pal.RESET} {fit_ansi(content, inner)} {pal.BORDER}│{pal.RESET}"


def box_bottom(pal: Palette, width: int) -> str:
    inner = max(2, width - 2)
    return f"{pal.BORDER}└{'─' * inner}┘{pal.RESET}"


def quantize_usage_pct(used_pct: float | None, length: int = 10) -> tuple[int, str, float | None]:
    """Single source of truth for usage bar filled cells and percentage label.

    Strictly enforces: solid █ = used, hollow ░ = unused/remaining.
    """
    if used_pct is None:
        return 0, "--%", None
    clamped = max(0.0, min(100.0, float(used_pct)))
    if clamped <= 0.0:
        return 0, "0%", 0.0
    if clamped >= 100.0:
        return length, "100%", 100.0
    if clamped < 1.0:
        return (1 if length > 0 else 0), "<1%", clamped
    rounded = min(99, int(round(clamped)))
    max_partial = max(1, length - 1) if length >= 2 else length
    filled = max(1, min(max_partial, int(round((clamped / 100.0) * length))))
    return filled, f"{rounded}%", clamped


def progress_bar(pal: Palette, used_pct: float | None, length: int = 10) -> str:
    """Segmented usage bar: solid █ = used, hollow ░ = unused/remaining."""
    filled, _, clamped = quantize_usage_pct(used_pct, length)
    if clamped is None:
        return f"{pal.BORDER}[{pal.TRACK}{'░' * length}{pal.BORDER}]{pal.RESET}"
    color = pal.CORAL if clamped >= 85 else (pal.AMBER if clamped >= 65 else pal.CYAN)
    return f"{pal.BORDER}[{color}{'█' * filled}{pal.TRACK}{'░' * (length - filled)}{pal.BORDER}]{pal.RESET}"


def _resample(values: list[int], target_len: int) -> list[float]:
    if target_len <= 0:
        return []
    if not values:
        return [0.0] * target_len
    n = len(values)
    if n == target_len:
        return [float(v) for v in values]
    out: list[float] = []
    for i in range(target_len):
        lo = int(i * n / target_len)
        hi = max(lo + 1, int((i + 1) * n / target_len))
        slice_vals = values[lo:hi]
        out.append(float(max(slice_vals)) if slice_vals else 0.0)
    return out


def render_braille_waveform(
    pal: Palette,
    buckets_60s: list[int],
    avail_width: int,
    *,
    rows: int = 4,
    tick: int = 0,
    active_routing: bool = False,
) -> list[str]:
    """High-resolution 60s Braille dot-matrix waveform (U+2800..U+28FF) with cyan->purple gradient & axes."""
    # Y-axis prefix " 40 " is 4 cols wide
    axis_w = 4
    char_cols = max(12, min(36, avail_width - axis_w))
    sample_cols = char_cols * 2
    samples = _resample(buckets_60s, sample_cols)

    raw_peak = max(samples) if samples else 0.0
    # Smooth sensible scale ceiling (minimum 4 so single requests form crisp readable spikes)
    peak = max(4, int(raw_peak + 0.99))
    if peak > 4:
        # Round up to clean even number
        peak = ((peak + 3) // 4) * 4
    mid = peak // 2

    max_dots = rows * 4  # e.g., 4 rows * 4 dots = 16 levels (0..15)
    heights = [min(max_dots - 1, int(round((v / peak) * (max_dots - 1)))) if v > 0 else 0 for v in samples]

    y_labels = [f"{peak:>3} "] + ["    "] * max(0, rows - 2) + ["  0 "]
    if rows >= 4:
        y_labels[rows // 2] = f"{mid:>3} "

    lines: list[str] = []
    for r_idx in range(rows):
        # Vertical dot coordinate from bottom: 0 is very bottom dot, max_dots-1 is top dot
        row_top_y = (rows - r_idx) * 4 - 1
        row_bot_y = (rows - r_idx - 1) * 4
        cells: list[str] = []
        for cx in range(char_cols):
            h_left = heights[cx * 2]
            h_right = heights[cx * 2 + 1]
            mask = 0
            # Always illuminate a subtle baseline floor on the bottom-most row for crisp dot-matrix look
            if r_idx == rows - 1:
                mask |= _BRAILLE_BITS[3][0] | _BRAILLE_BITS[3][1]
            for sub_r in range(4):
                dot_y = row_top_y - sub_r
                if h_left > 0 and dot_y <= h_left:
                    mask |= _BRAILLE_BITS[sub_r][0]
                if h_right > 0 and dot_y <= h_right:
                    mask |= _BRAILLE_BITS[sub_r][1]
            ch = chr(0x2800 + mask)
            has_signal = (h_left >= row_bot_y and h_left > 0) or (h_right >= row_bot_y and h_right > 0)
            if has_signal:
                # Top peaks glow electric cyan, body flows smoothly into nebula purple across time
                t_pos = 0.55 * (cx / max(1, char_cols - 1)) + 0.45 * (r_idx / max(1, rows - 1))
                cells.append(pal.grad_fg(t_pos) + ch)
            elif r_idx == rows - 1:
                # Only play traveling shimmer pulse on the baseline when requests are actively routing
                shimmer = active_routing and (((cx + tick) % 10) == 0)
                cells.append((pal.CYAN if shimmer else pal.BORDER) + ch)
            else:
                cells.append(" ")
        lines.append(f"{pal.DIM}{y_labels[r_idx]}{pal.RESET}{''.join(cells)}{pal.RESET}")

    # X-axis time scale: 0s ... 20s ... 40s ... 60s
    x_buf = [" "] * char_cols
    marks = [(0, "0s"), (char_cols // 3, "20s"), ((2 * char_cols) // 3, "40s"), (max(0, char_cols - 3), "60s")]
    for pos, lbl in marks:
        for k, ch in enumerate(lbl):
            if 0 <= pos + k < char_cols:
                x_buf[pos + k] = ch
    lines.append(f"{pal.DIM}{' ' * axis_w}{''.join(x_buf)}{pal.RESET}")
    return lines


def fmt_uptime(seconds: int) -> str:
    days, rem = divmod(max(0, seconds), 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days:02d}d {hours:02d}h {mins:02d}m"
    return f"{hours:02d}h {mins:02d}m {secs:02d}s"


def fmt_latency(sec: float | None) -> str:
    if sec is None:
        return "-"
    if sec < 1.0:
        return f"{int(round(sec * 1000))}ms"
    return f"{sec:.1f}s"


def fmt_reset(iso_or_ts: Any, *, short_5h: bool = False, compact: bool = False) -> str:
    if not iso_or_ts:
        return "-"
    try:
        if isinstance(iso_or_ts, (int, float)):
            dt = datetime.fromtimestamp(iso_or_ts)
        else:
            dt = datetime.fromisoformat(str(iso_or_ts))
        if short_5h:
            return dt.strftime("%H:%M")
        if compact:
            return dt.strftime("%m-%d")
        now = datetime.now(dt.tzinfo)
        if dt.date() == now.date():
            return dt.strftime("%H:%M")
        return dt.strftime("%m-%d %H:%M")
    except Exception:
        return str(iso_or_ts)[:11]


def fmt_credits(val: Any) -> str:
    if not isinstance(val, (int, float)):
        return ""
    v = float(val)
    if v >= 10000:
        return f"{v / 1000.0:.1f}k"
    return f"{int(v)}"
