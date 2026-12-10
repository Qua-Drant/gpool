"""TrueColor / ANSI-256 palette, gradient interpolation, and exact CJK display-width helpers."""

from __future__ import annotations

import os
import re
import unicodedata

MIN_COLS = 84
MIN_ROWS = 24
MAX_COLS = 148
MAX_ROWS = 46
WIDE_SPLIT_COLS = 104

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
_CTRL_WS_RE = re.compile(r"\r\n|[\r\n\t]")
_CTRL_DROP_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Replace glyphs that fall back to double-wide CJK fonts on Chinese Windows with strict 1-col safe chars.
_AMBIGUOUS_SAFE_MAP = str.maketrans({
    "·": "|",
    "…": ".",
    "✓": "+",
    "–": "-",
    "—": "-",
    "⏱": "~",
})

_RAMP_256 = (39, 75, 111, 105, 99, 141)
_SHADOW_RAMP_256 = (24, 25, 61, 61, 60, 60)


def detect_truecolor() -> bool:
    colorterm = (os.environ.get("COLORTERM") or "").lower()
    if colorterm in ("truecolor", "24bit"):
        return True
    if os.environ.get("WT_SESSION"):
        return True
    term_prog = (os.environ.get("TERM_PROGRAM") or "").lower()
    if term_prog in ("wezterm", "vscode", "iterm.app", "hyper", "alacritty"):
        return True
    if os.name == "nt":
        # Windows 10 1703+ / Windows 11 conhost & Windows Terminal both support 24-bit VT sequences.
        return True
    return False


class Palette:
    """Cyber-minimalist terminal palette with seamless TrueColor -> ANSI-256 fallback."""

    def __init__(self, *, truecolor: bool | None = None):
        self.truecolor = detect_truecolor() if truecolor is None else bool(truecolor)
        self.RESET = "\x1b[0m"
        self.BOLD = "\x1b[1m"
        if self.truecolor:
            self.BORDER = "\x1b[38;2;75;85;99m"        # #4B5563
            self.DIM = "\x1b[38;2;107;114;128m"        # #6B7280
            self.TEXT = "\x1b[38;2;229;231;235m"       # #E5E7EB
            self.WHITE = "\x1b[38;2;248;250;252m"      # #F8FAFC
            self.CYAN = "\x1b[38;2;56;189;248m"        # #38BDF8
            self.PURPLE = "\x1b[38;2;129;140;248m"     # #818CF8
            self.MINT = "\x1b[38;2;52;211;153m"        # #34D399
            self.MINT_DIM = "\x1b[38;2;24;118;88m"     # breathing dim mint
            self.ICE = "\x1b[38;2;96;165;250m"         # #60A5FA
            self.AMBER = "\x1b[38;2;251;191;36m"       # #FBBF24
            self.CORAL = "\x1b[38;2;248;113;113m"      # #F87171
            self.BG_SELECT = "\x1b[48;2;30;36;51m"     # #1E2433
            self.BG_TAB = "\x1b[48;2;20;32;48m"        # subtle cyan-tinted tab surface
        else:
            self.BORDER = "\x1b[38;5;240m"
            self.DIM = "\x1b[38;5;244m"
            self.TEXT = "\x1b[38;5;253m"
            self.WHITE = "\x1b[38;5;255m"
            self.CYAN = "\x1b[38;5;39m"
            self.PURPLE = "\x1b[38;5;105m"
            self.MINT = "\x1b[38;5;42m"
            self.MINT_DIM = "\x1b[38;5;29m"
            self.ICE = "\x1b[38;5;75m"
            self.AMBER = "\x1b[38;5;214m"
            self.CORAL = "\x1b[38;5;203m"
            self.BG_SELECT = "\x1b[48;5;235m"
            self.BG_TAB = "\x1b[48;5;236m"

    def grad_fg(self, t: float, *, shadow: bool = False) -> str:
        """Interpolate Electric Cyan (#38BDF8) -> Nebula Purple (#818CF8) at t in [0, 1]."""
        clamped = max(0.0, min(1.0, t))
        if not self.truecolor:
            ramp = _SHADOW_RAMP_256 if shadow else _RAMP_256
            idx = min(len(ramp) - 1, int(round(clamped * (len(ramp) - 1))))
            return f"\x1b[38;5;{ramp[idx]}m"
        r = int(round(56 + (129 - 56) * clamped))
        g = int(round(189 + (140 - 189) * clamped))
        b = int(round(248 + (248 - 248) * clamped))
        if shadow:
            r = int(r * 0.52)
            g = int(g * 0.56)
            b = int(b * 0.68)
        return f"\x1b[38;2;{r};{g};{b}m"


def _sanitize_plain(segment: str) -> str:
    if not segment:
        return ""
    s = segment.translate(_AMBIGUOUS_SAFE_MAP)
    s = _CTRL_WS_RE.sub(" ", s)
    return _CTRL_DROP_RE.sub("", s)


def sanitize_glyphs(text: str) -> str:
    if not text:
        return ""
    if "\x1b" not in text:
        return _sanitize_plain(text)
    out: list[str] = []
    pos = 0
    for m in _ANSI_RE.finditer(text):
        if m.start() > pos:
            out.append(_sanitize_plain(text[pos : m.start()]))
        out.append(m.group(0))
        pos = m.end()
    if pos < len(text):
        out.append(_sanitize_plain(text[pos:]))
    return "".join(out)


def _ch_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def vis_width(text: str) -> int:
    if not text:
        return 0
    plain = _sanitize_plain(_ANSI_RE.sub("", text))
    return sum(_ch_width(ch) for ch in plain)


def fit_ansi(text: str, width: int, *, bg: str = "") -> str:
    """Truncate or pad an ANSI string to exact display columns, preserving full-width row highlight bg."""
    if width <= 0:
        return ""
    clean = sanitize_glyphs(text)
    tokens: list[tuple[str, int]] = [(bg, -1)] if bg else []
    used = 0
    i = 0
    n = len(clean)
    has_ansi = bool(bg)
    overflow = False
    while i < n:
        if clean[i] == "\x1b":
            m = _ANSI_RE.match(clean, i)
            if m:
                seq = m.group(0)
                tokens.append((seq, -1))
                if bg and seq == "\x1b[0m":
                    tokens.append((bg, -1))
                has_ansi = True
                i = m.end()
                continue
        ch = clean[i]
        cw = _ch_width(ch)
        if used + cw > width:
            overflow = True
            break
        tokens.append((ch, cw))
        used += cw
        i += 1

    if overflow:
        ell_min = 2 if width >= 2 else 1
        target = width - ell_min
        while tokens and used > target:
            _, tw = tokens.pop()
            if tw > 0:
                used -= tw
        rem = width - used
        if rem > 0:
            tokens.append(("." * rem, rem))
            used = width
    elif used < width:
        tokens.append((" " * (width - used), width - used))

    out = [part for part, _ in tokens]
    if has_ansi:
        out.append("\x1b[0m")
    return "".join(out)
