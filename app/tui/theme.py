"""TrueColor / ANSI-256 dual-theme palette, terminal background probing, and exact CJK width helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import os
import re
import sys
import time
import unicodedata

MIN_COLS = 84
MIN_ROWS = 24
MAX_COLS = 148
MAX_ROWS = 46
WIDE_SPLIT_COLS = 104

THEME_DARK = "dark"
THEME_LIGHT = "light"
VALID_THEMES = (THEME_DARK, THEME_LIGHT)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
_OSC11_RE = re.compile(
    r"\x1b\]11;rgb:([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})(?:\x07|\x1b\\|$)"
)
_DA1_RE = re.compile(r"\x1b\[[?0-9;]*c")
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
_LIGHT_RAMP_256 = (31, 32, 33, 62, 62, 61)
_LIGHT_SHADOW_RAMP_256 = (24, 24, 25, 60, 60, 60)
_ENABLE_EXTENDED_FLAGS = 0x0080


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


def normalize_theme(value: str | None) -> str | None:
    """Return 'dark' or 'light' for explicit theme strings; None for 'auto', empty, or invalid values."""
    if not value:
        return None
    cleaned = str(value).strip().lower()
    if cleaned in VALID_THEMES:
        return cleaned
    return None


def parse_osc11_response(raw: str) -> tuple[float, float, float] | None:
    """Parse an OSC 11 terminal background reply (rgb:R/G/B) into normalized [0.0, 1.0] RGB channels."""
    if not raw:
        return None
    m = _OSC11_RE.search(raw)
    if not m:
        return None
    channels: list[float] = []
    for part in m.groups():
        denom = float((16 ** len(part)) - 1)
        if denom <= 0.0:
            return None
        channels.append(int(part, 16) / denom)
    return channels[0], channels[1], channels[2]


def is_light_rgb(r: float, g: float, b: float) -> bool:
    """Classify normalized RGB [0.0, 1.0] background luminance as light (>= 0.5) or dark."""
    luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return luma >= 0.5


def detect_colorfgbg_theme(value: str | None = None, *, env: Mapping[str, str] | None = None) -> str | None:
    """Parse standard COLORFGBG ('fg;bg' or 'fg;extra;bg') into 'light' or 'dark'."""
    raw = value if value is not None else (os.environ if env is None else env).get("COLORFGBG", "")
    if not raw:
        return None
    parts = [p.strip() for p in str(raw).split(";") if p.strip()]
    if not parts:
        return None
    try:
        bg_idx = int(parts[-1])
    except ValueError:
        return None
    if bg_idx in (7, 15):
        return THEME_LIGHT
    if (0 <= bg_idx <= 6) or bg_idx == 8:
        return THEME_DARK
    return None


def detect_env_theme(*, env: Mapping[str, str] | None = None) -> str:
    """Pure, side-effect-free theme resolution from GPOOL_THEME / COLORFGBG (defaults to 'dark')."""
    source = os.environ if env is None else env
    explicit = normalize_theme(source.get("GPOOL_THEME"))
    if explicit is not None:
        return explicit
    cfgbg = detect_colorfgbg_theme(env=source)
    if cfgbg is not None:
        return cfgbg
    return THEME_DARK


def _query_osc11_windows(timeout_s: float = 0.08) -> str:
    """Send OSC 11 + DA1 sentinel on stdout and read reply via Win32 CONIN$ with strict timeout."""
    if os.name != "nt":
        return ""
    if not sys.stdout.isatty():
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        DWORD = wintypes.DWORD
        WORD = wintypes.WORD
        BOOL = wintypes.BOOL
        WCHAR = wintypes.WCHAR
        HANDLE = wintypes.HANDLE
        LPCWSTR = wintypes.LPCWSTR
        LPVOID = wintypes.LPVOID

        class _UChar(ctypes.Union):
            _fields_ = [("UnicodeChar", WCHAR), ("AsciiChar", ctypes.c_char)]

        class _KeyEventRecord(ctypes.Structure):
            _fields_ = [
                ("bKeyDown", BOOL),
                ("wRepeatCount", WORD),
                ("wVirtualKeyCode", WORD),
                ("wVirtualScanCode", WORD),
                ("uChar", _UChar),
                ("dwControlKeyState", DWORD),
            ]

        class _EventUnion(ctypes.Union):
            _fields_ = [("KeyEvent", _KeyEventRecord), ("_pad", ctypes.c_byte * 16)]

        class _InputRecord(ctypes.Structure):
            _fields_ = [("EventType", WORD), ("Event", _EventUnion)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = (LPCWSTR, DWORD, DWORD, LPVOID, DWORD, DWORD, HANDLE)
        k32.CreateFileW.restype = HANDLE
        k32.GetConsoleMode.argtypes = (HANDLE, ctypes.POINTER(DWORD))
        k32.GetConsoleMode.restype = BOOL
        k32.SetConsoleMode.argtypes = (HANDLE, DWORD)
        k32.SetConsoleMode.restype = BOOL
        k32.PeekConsoleInputW.argtypes = (HANDLE, ctypes.POINTER(_InputRecord), DWORD, ctypes.POINTER(DWORD))
        k32.PeekConsoleInputW.restype = BOOL
        k32.ReadConsoleInputW.argtypes = (HANDLE, ctypes.POINTER(_InputRecord), DWORD, ctypes.POINTER(DWORD))
        k32.ReadConsoleInputW.restype = BOOL
        k32.CloseHandle.argtypes = (HANDLE,)
        k32.CloseHandle.restype = BOOL

        invalid_handle = HANDLE(-1).value
        h_in = k32.CreateFileW("CONIN$", 0xC0000000, 0x00000003, None, 3, 0, None)
        if not h_in or h_in == invalid_handle:
            return ""

        orig_mode = DWORD()
        if not k32.GetConsoleMode(h_in, ctypes.byref(orig_mode)):
            k32.CloseHandle(h_in)
            return ""

        orig_val = int(orig_mode.value)
        # Clear PROCESSED_INPUT(0x1) | LINE_INPUT(0x2) | ECHO_INPUT(0x4) and enable VIRTUAL_TERMINAL_INPUT(0x200).
        probe_mode = (orig_val & ~0x0007) | 0x0200 | _ENABLE_EXTENDED_FLAGS
        try:
            if not k32.SetConsoleMode(h_in, probe_mode):
                return ""
            sys.stdout.write("\x1b]11;?\x07\x1b[c")
            sys.stdout.flush()

            deadline = time.monotonic() + max(0.01, float(timeout_s))
            chunks: list[str] = []
            buf_arr = (_InputRecord * 64)()
            count = DWORD(0)
            read_n = DWORD(0)
            while time.monotonic() < deadline:
                if k32.PeekConsoleInputW(h_in, buf_arr, 64, ctypes.byref(count)) and count.value > 0:
                    if k32.ReadConsoleInputW(h_in, buf_arr, count.value, ctypes.byref(read_n)) and read_n.value > 0:
                        for i in range(read_n.value):
                            rec = buf_arr[i]
                            if rec.EventType == 0x0001:  # KEY_EVENT
                                ke = rec.Event.KeyEvent
                                if ke.bKeyDown:
                                    ch = str(ke.uChar.UnicodeChar or "")
                                    if ch and ch != "\x00":
                                        chunks.append(ch * max(1, int(ke.wRepeatCount)))
                        joined = "".join(chunks)
                        if _DA1_RE.search(joined):
                            return joined
                        continue
                time.sleep(0.005)
            return "".join(chunks)
        finally:
            try:
                k32.SetConsoleMode(h_in, orig_val | _ENABLE_EXTENDED_FLAGS)
                if (orig_val & _ENABLE_EXTENDED_FLAGS) == 0:
                    k32.SetConsoleMode(h_in, orig_val)
            except Exception:
                pass
            try:
                k32.CloseHandle(h_in)
            except Exception:
                pass
    except Exception:
        return ""


def _query_conhost_bg_rgb_windows() -> tuple[float, float, float] | None:
    """Inspect classic Windows conhost active background slot RGB via GetConsoleScreenBufferInfoEx."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _COORD(ctypes.Structure):
            _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

        class _SMALL_RECT(ctypes.Structure):
            _fields_ = [
                ("Left", ctypes.c_short),
                ("Top", ctypes.c_short),
                ("Right", ctypes.c_short),
                ("Bottom", ctypes.c_short),
            ]

        class _CSBIEX(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.ULONG),
                ("dwSize", _COORD),
                ("dwCursorPosition", _COORD),
                ("wAttributes", wintypes.WORD),
                ("srWindow", _SMALL_RECT),
                ("dwMaximumWindowSize", _COORD),
                ("wPopupAttributes", wintypes.WORD),
                ("bFullscreenSupported", wintypes.BOOL),
                ("ColorTable", wintypes.DWORD * 16),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetStdHandle.argtypes = (wintypes.DWORD,)
        k32.GetStdHandle.restype = wintypes.HANDLE
        k32.GetConsoleScreenBufferInfoEx.argtypes = (wintypes.HANDLE, ctypes.POINTER(_CSBIEX))
        k32.GetConsoleScreenBufferInfoEx.restype = wintypes.BOOL

        h_out = k32.GetStdHandle(wintypes.DWORD(-11))  # STD_OUTPUT_HANDLE
        if not h_out or h_out == wintypes.HANDLE(-1).value:
            return None
        info = _CSBIEX()
        info.cbSize = ctypes.sizeof(_CSBIEX)
        if not k32.GetConsoleScreenBufferInfoEx(h_out, ctypes.byref(info)):
            return None
        bg_idx = (int(info.wAttributes) >> 4) & 0x0F
        colorref = int(info.ColorTable[bg_idx])  # 0x00BBGGRR
        r = (colorref & 0xFF) / 255.0
        g = ((colorref >> 8) & 0xFF) / 255.0
        b = ((colorref >> 16) & 0xFF) / 255.0
        return r, g, b
    except Exception:
        return None


def probe_terminal_theme(
    *,
    env: Mapping[str, str] | None = None,
    osc11_query: Callable[[], str] | None = None,
    conhost_bg_rgb: Callable[[], tuple[float, float, float] | None] | None = None,
) -> str:
    """Detect interactive terminal theme: GPOOL_THEME -> OSC 11 -> COLORFGBG -> Win32 conhost -> 'dark'."""
    source = os.environ if env is None else env
    explicit = normalize_theme(source.get("GPOOL_THEME"))
    if explicit is not None:
        return explicit

    query_fn = _query_osc11_windows if osc11_query is None else osc11_query
    try:
        osc_raw = query_fn()
    except Exception:
        osc_raw = ""
    rgb = parse_osc11_response(osc_raw)
    if rgb is not None:
        return THEME_LIGHT if is_light_rgb(*rgb) else THEME_DARK

    cfgbg = detect_colorfgbg_theme(env=source)
    if cfgbg is not None:
        return cfgbg

    conhost_fn = _query_conhost_bg_rgb_windows if conhost_bg_rgb is None else conhost_bg_rgb
    try:
        bg_rgb = conhost_fn()
    except Exception:
        bg_rgb = None
    if bg_rgb is not None:
        return THEME_LIGHT if is_light_rgb(*bg_rgb) else THEME_DARK

    return THEME_DARK


class Palette:
    """Cyber-minimalist dual-theme terminal palette with seamless TrueColor -> ANSI-256 fallback."""

    def __init__(self, *, truecolor: bool | None = None, theme: str | None = None):
        self.truecolor = detect_truecolor() if truecolor is None else bool(truecolor)
        resolved = normalize_theme(theme) if theme is not None else None
        self.theme = resolved if resolved is not None else detect_env_theme()
        self.is_light = self.theme == THEME_LIGHT
        self.RESET = "\x1b[0m"
        self.BOLD = "\x1b[1m"
        if self.is_light:
            if self.truecolor:
                self.BORDER = "\x1b[38;2;148;163;184m"     # #94A3B8 (soft slate border)
                self.DIM = "\x1b[38;2;82;96;116m"          # #526074 (AA on white & #E8EEF5)
                self.TRACK = "\x1b[38;2;148;163;184m"      # #94A3B8 (airy empty progress track)
                self.TEXT = "\x1b[38;2;30;41;59m"          # #1E293B (deep ink body)
                self.WHITE = "\x1b[38;2;15;23;42m"         # #0F172A (crisp heading / active emphasis)
                self.CYAN = "\x1b[38;2;3;105;161m"         # #0369A1 (Sky-700)
                self.PURPLE = "\x1b[38;2;79;70;229m"       # #4F46E5 (Indigo-600)
                self.MINT = "\x1b[38;2;4;120;87m"          # #047857 (Emerald-700)
                self.MINT_DIM = "\x1b[38;2;16;185;129m"    # #10B981 (breathing soft emerald)
                self.ICE = "\x1b[38;2;29;78;216m"          # #1D4ED8 (Blue-700)
                self.AMBER = "\x1b[38;2;168;74;8m"         # #A84A08 (warm amber-ochre)
                self.CORAL = "\x1b[38;2;200;30;30m"        # #C81E1E (Red-700)
                self.BG_SELECT = "\x1b[48;2;232;238;245m"  # #E8EEF5 (restrained cool slate highlight)
                self.BG_TAB = ""                           # minimalist underline-only active tab
            else:
                self.BORDER = "\x1b[38;5;246m"
                self.DIM = "\x1b[38;5;240m"
                self.TRACK = "\x1b[38;5;246m"
                self.TEXT = "\x1b[38;5;235m"
                self.WHITE = "\x1b[38;5;232m"
                self.CYAN = "\x1b[38;5;25m"
                self.PURPLE = "\x1b[38;5;62m"
                self.MINT = "\x1b[38;5;29m"
                self.MINT_DIM = "\x1b[38;5;36m"
                self.ICE = "\x1b[38;5;26m"
                self.AMBER = "\x1b[38;5;130m"
                self.CORAL = "\x1b[38;5;160m"
                self.BG_SELECT = "\x1b[48;5;254m"
                self.BG_TAB = ""
        elif self.truecolor:
            self.BORDER = "\x1b[38;2;75;85;99m"        # #4B5563
            self.DIM = "\x1b[38;2;107;114;128m"        # #6B7280
            self.TRACK = self.DIM                      # #6B7280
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
            self.TRACK = self.DIM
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
        """Interpolate cyan -> indigo brand gradient at t in [0, 1], tuned for dark or light canvas."""
        clamped = max(0.0, min(1.0, t))
        if not self.truecolor:
            if self.is_light:
                ramp = _LIGHT_SHADOW_RAMP_256 if shadow else _LIGHT_RAMP_256
            else:
                ramp = _SHADOW_RAMP_256 if shadow else _RAMP_256
            idx = min(len(ramp) - 1, int(round(clamped * (len(ramp) - 1))))
            return f"\x1b[38;5;{ramp[idx]}m"
        if self.is_light:
            # Sky-600 (#0284C7) -> Indigo-600 (#4F46E5) for crisp white-background contrast
            r = int(round(2 + (79 - 2) * clamped))
            g = int(round(132 + (70 - 132) * clamped))
            b = int(round(199 + (229 - 199) * clamped))
            if shadow:
                r = int(r * 0.55)
                g = int(g * 0.58)
                b = int(b * 0.72)
            return f"\x1b[38;2;{r};{g};{b}m"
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
