"""Decoupled TUI driver with native Win32 CONIN$ Virtual-Key input and on-demand routing animations."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import time
from typing import Callable

from .theme import (
    THEME_DARK,
    THEME_LIGHT,
    Palette,
    _ReplyAbsorber,
    _stdout_console,
    _take_pending_reply_state,
    _win32_kernel32,
    normalize_theme,
    probe_terminal_theme,
    sanitize_glyphs,
)
from .views import SETTING_ADD_REFRESH, SETTING_COPY_CLIENT, SETTING_REMOVE_ACCOUNT, SETTINGS_COUNT, UIState, render_frame

# Windows Virtual-Key Codes (immune to VT escape sequences & RedirectStandardInput pipes)
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_PRIOR = 0x21
VK_NEXT = 0x22
VK_END = 0x23
VK_HOME = 0x24
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_DELETE = 0x2E
VK_F1 = 0x70
VK_F2 = 0x71
VK_F3 = 0x72
VK_F4 = 0x73
VK_F5 = 0x74
VK_F6 = 0x75
VK_F8 = 0x77
VK_F9 = 0x78

RECENT_LOGS_LIMIT = 40
_ENABLE_EXTENDED_FLAGS = 0x0080
_CONIN_CLEAR_MASK = 0x0246  # LINE_INPUT(0x02) | ECHO_INPUT(0x04) | QUICK_EDIT(0x40) | VT_INPUT(0x200)
_CONIN_SET_MASK = 0x0088    # WINDOW_INPUT(0x08) | EXTENDED_FLAGS(0x80)
_CTRL_ALT_MASK = 0x000F     # RIGHT_ALT(0x01) | LEFT_ALT(0x02) | RIGHT_CTRL(0x04) | LEFT_CTRL(0x08)
_MODIFIER_VKS = frozenset((0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C))  # Shift/Ctrl/Alt/CapsLock/Win
_SYNC_BEGIN = "\x1b[?2026h"
_SYNC_END = "\x1b[?2026l"


ClipboardWriter = Callable[[str], bool]


def _windows_clipboard_writer(text: str) -> bool:
    """Pipe text into the system clip.exe via stdin: no shell, no temp file, absolute System32 path."""
    if os.name != "nt":
        return False
    system_root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    clip_exe = os.path.join(system_root, "System32", "clip.exe")
    if not os.path.isfile(clip_exe):
        return False
    try:
        proc = subprocess.run(
            [clip_exe],
            input=text.encode("ascii"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def build_client_params(port: int, token: str) -> str:
    """Clipboard payload for OpenAI-compatible clients (always 127.0.0.1, never localhost)."""
    return f"Base URL: http://127.0.0.1:{int(port)}/v1\r\nAPI Key: {token}\r\n"


def _enable_windows_vt(*, kernel32=None) -> bool:
    """Turn on VT output for the stdout console; True only if VT processing is actually in effect."""
    if os.name != "nt" and kernel32 is None:
        return True
    try:
        k32 = _win32_kernel32(kernel32)
        console_out = _stdout_console(k32)
        if console_out is None:
            return False
        h_out, mode = console_out
        if mode & 0x0004:  # ENABLE_VIRTUAL_TERMINAL_PROCESSING already on
            return True
        return bool(k32.SetConsoleMode(h_out, mode | 0x0004))
    except Exception:
        return False


class _Win32ConsoleReader:
    """Reads native Win32 KEY_EVENT records directly from CONIN$, completely unaffected by redirected stdin.

    Terminal query replies (OSC 11 / DA1) that land in the input buffer after the theme probe are
    absorbed here so they never reach hotkey dispatch.
    """

    def __init__(
        self,
        *,
        kernel32=None,
        clock: Callable[[], float] | None = None,
        reply_state: int = _ReplyAbsorber.NORMAL,
    ):
        self._k32_override = kernel32
        self._clock = time.monotonic if clock is None else clock
        self._absorber = _ReplyAbsorber(reply_state)
        self._k32 = None
        self._handle = None
        self._orig_mode = None
        self._InputRecord = None
        self._c_uint32 = None

    def open(self) -> bool:
        if os.name != "nt" and self._k32_override is None:
            return False
        try:
            import ctypes
            if os.name == "nt":
                from ctypes import wintypes
                DWORD = wintypes.DWORD
                WORD = wintypes.WORD
                BOOL = wintypes.BOOL
                WCHAR = wintypes.WCHAR
                HANDLE = wintypes.HANDLE
                LPCWSTR = wintypes.LPCWSTR
                LPVOID = wintypes.LPVOID
            else:
                DWORD = ctypes.c_uint32
                WORD = ctypes.c_uint16
                BOOL = ctypes.c_int
                WCHAR = ctypes.c_wchar
                HANDLE = ctypes.c_void_p
                LPCWSTR = ctypes.c_wchar_p
                LPVOID = ctypes.c_void_p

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

            k32 = self._k32_override if self._k32_override is not None else ctypes.WinDLL("kernel32", use_last_error=True)
            if isinstance(k32, ctypes.CDLL):
                k32.CreateFileW.argtypes = (
                    LPCWSTR, DWORD, DWORD,
                    LPVOID, DWORD, DWORD, HANDLE,
                )
                k32.CreateFileW.restype = HANDLE
                k32.GetConsoleMode.argtypes = (HANDLE, ctypes.POINTER(DWORD))
                k32.GetConsoleMode.restype = BOOL
                k32.SetConsoleMode.argtypes = (HANDLE, DWORD)
                k32.SetConsoleMode.restype = BOOL
                k32.PeekConsoleInputW.argtypes = (
                    HANDLE, ctypes.POINTER(_InputRecord), DWORD, ctypes.POINTER(DWORD),
                )
                k32.PeekConsoleInputW.restype = BOOL
                k32.ReadConsoleInputW.argtypes = (
                    HANDLE, ctypes.POINTER(_InputRecord), DWORD, ctypes.POINTER(DWORD),
                )
                k32.ReadConsoleInputW.restype = BOOL
                k32.CloseHandle.argtypes = (HANDLE,)
                k32.CloseHandle.restype = BOOL

            GENERIC_READ = 0x80000000
            GENERIC_WRITE = 0x40000000
            FILE_SHARE_RW = 0x00000003
            OPEN_EXISTING = 3
            INVALID_HANDLE = HANDLE(-1).value

            h = k32.CreateFileW("CONIN$", GENERIC_READ | GENERIC_WRITE, FILE_SHARE_RW, None, OPEN_EXISTING, 0, None)
            if not h or h == INVALID_HANDLE:
                return False

            mode = DWORD()
            if not k32.GetConsoleMode(h, ctypes.byref(mode)):
                k32.CloseHandle(h)
                return False

            # Clear LINE_INPUT(0x2), ECHO_INPUT(0x4), QUICK_EDIT(0x40), VIRTUAL_TERMINAL_INPUT(0x200),
            # and set WINDOW_INPUT(0x8) | EXTENDED_FLAGS(0x80) so clicking the terminal cannot freeze stdout.
            new_mode = (mode.value & ~_CONIN_CLEAR_MASK) | _CONIN_SET_MASK
            k32.SetConsoleMode(h, new_mode)

            self._k32 = k32
            self._handle = h
            self._orig_mode = int(mode.value)
            self._InputRecord = _InputRecord
            self._c_uint32 = DWORD
            return True
        except Exception:
            self.close()
            return False

    def close(self) -> None:
        k32 = self._k32
        handle = self._handle
        orig_mode = self._orig_mode
        self._handle = None
        self._orig_mode = None
        if k32 is not None and handle is not None:
            try:
                if orig_mode is not None:
                    # Win32 requires ENABLE_EXTENDED_FLAGS (0x0080) when restoring ENABLE_QUICK_EDIT_MODE (0x0040).
                    k32.SetConsoleMode(handle, orig_mode | _ENABLE_EXTENDED_FLAGS)
                    if (orig_mode & _ENABLE_EXTENDED_FLAGS) == 0:
                        k32.SetConsoleMode(handle, orig_mode)
            except Exception:
                pass
            try:
                k32.CloseHandle(handle)
            except Exception:
                pass

    def poll_events(self) -> tuple[list[tuple[int, str, int]], bool]:
        """Return ([(vk, ch, ctrl_state), ...], resized_flag) without blocking."""
        if self._k32 is None or self._handle is None:
            return [], False
        import ctypes

        events: list[tuple[int, str, int]] = []
        resized = False
        keyed = False
        now = self._clock()
        buf = (self._InputRecord * 32)()
        count = self._c_uint32(0)

        while True:
            if not self._k32.PeekConsoleInputW(self._handle, buf, 32, ctypes.byref(count)) or count.value == 0:
                break
            to_read = count.value
            read_n = self._c_uint32(0)
            if not self._k32.ReadConsoleInputW(self._handle, buf, to_read, ctypes.byref(read_n)) or read_n.value == 0:
                break
            for i in range(read_n.value):
                rec = buf[i]
                if rec.EventType == 0x0004:  # WINDOW_BUFFER_SIZE_EVENT
                    resized = True
                elif rec.EventType == 0x0001:  # KEY_EVENT
                    ke = rec.Event.KeyEvent
                    if ke.bKeyDown:
                        evt = (int(ke.wVirtualKeyCode), str(ke.uChar.UnicodeChar or ""), int(ke.dwControlKeyState))
                        if evt[0] in _MODIFIER_VKS:
                            events.append(evt)
                            continue
                        keyed = True
                        events.extend(self._absorber.feed(evt[1], evt, now))
        if not keyed:
            events.extend(self._absorber.expire(now))
        return events, resized


class DashboardTUI:
    """Alternate-screen TUI with native Win32 input and on-demand routing animations."""

    def __init__(
        self,
        pool,
        server,
        *,
        token: str = "",
        clipboard_writer: ClipboardWriter | None = None,
        theme: str | None = None,
    ):
        self.pool = pool
        self.server = server
        self._token = str(token or "")
        self._clipboard_writer: ClipboardWriter = clipboard_writer or _windows_clipboard_writer
        self.exit_action: str = "quit"  # "quit" | "add_refresh" | "remove"
        self.exit_target_alias: str = ""
        self.ui = UIState()
        self._explicit_theme: str | None = normalize_theme(theme)
        self.pal = Palette(theme=self._explicit_theme)
        self._stop = asyncio.Event()
        self._dirty = asyncio.Event()
        self._pending_exit_action: str | None = None
        self._pending_exit_until: float = 0.0
        self._reader: _Win32ConsoleReader | None = None
        self._last_size: tuple[int, int] = (0, 0)
        self._last_alias: str = ""
        self._last_frame: str | None = None
        self._last_animating: bool = False

    def _title_seq(self) -> str:
        alias = sanitize_glyphs(self.pool.active_alias or "main")
        return f"\x1b]0;GPool - Gemini Web Pool [{alias}] (127.0.0.1:{self.pool.port})\x07"

    @staticmethod
    def _has_active_animation(snap: dict) -> bool:
        if snap.get("in_flight"):
            return True
        for acc in snap.get("accounts") or []:
            if acc.get("active_generations", 0) > 0 or acc.get("status") in ("COOL", "AUTH"):
                return True
        return False

    def render_step(self, cols: int, rows: int, *, stream=None) -> bool:
        """Render one frame and write via DEC 2026 sync output only when content/size/title changed."""
        now = time.monotonic()
        if self._pending_exit_action is not None and now > self._pending_exit_until:
            self._clear_pending_exit()
        if self.ui.interactive_notice and now > self.ui.interactive_notice_until:
            self.ui.interactive_notice = ""
            self.ui.interactive_notice_until = 0.0

        cur_size = (cols, rows)
        size_changed = cur_size != self._last_size
        cur_alias = self.pool.active_alias or "main"
        title_upd = self._title_seq() if cur_alias != self._last_alias else ""

        snap = self.pool.snapshot(include_model_fields=False)
        animating = self._has_active_animation(snap)
        if animating:
            self.ui.tick = (self.ui.tick + 1) % 100000

        frame = render_frame(snap, cols, rows, ui=self.ui, pal=self.pal)
        if not size_changed and not title_upd and frame == self._last_frame:
            self._last_animating = animating
            return False

        prefix = "\x1b[2J\x1b[H" if size_changed else "\x1b[H"
        payload = f"{_SYNC_BEGIN}{title_upd}{prefix}{frame}\x1b[J{_SYNC_END}"
        target = sys.stdout if stream is None else stream
        target.write(payload)
        target.flush()
        self._last_size = cur_size
        self._last_alias = cur_alias
        self._last_frame = frame
        self._last_animating = animating
        return True

    async def run(self) -> None:
        if not sys.stdout.isatty():
            return
        _enable_windows_vt()
        if hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        if self._explicit_theme is None:
            detected_theme = probe_terminal_theme()
            if detected_theme != self.pal.theme:
                self.pal = Palette(truecolor=self.pal.truecolor, theme=detected_theme)

        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J\x1b[H" + self._title_seq())
        sys.stdout.flush()
        self._last_size = (0, 0)
        self._last_alias = ""
        self._last_frame = None
        self._last_animating = False
        self._reader = _Win32ConsoleReader(reply_state=_take_pending_reply_state())
        input_task = asyncio.create_task(self._input_and_resize_loop(self._reader))
        try:
            while not self._stop.is_set() and not self.server.should_exit:
                size = shutil.get_terminal_size((124, 34))
                self.render_step(size.columns, size.lines)

                self._dirty.clear()
                dirty_wait = asyncio.create_task(self._dirty.wait())
                stop_wait = asyncio.create_task(self._stop.wait())
                # Fast 120ms tick ONLY while routing/cooling/activating; calm 500ms tick when idle!
                interval = 0.12 if self._last_animating else 0.50
                try:
                    await asyncio.wait({dirty_wait, stop_wait}, timeout=interval, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    dirty_wait.cancel()
                    stop_wait.cancel()
        finally:
            input_task.cancel()
            try:
                await input_task
            except BaseException:
                pass
            if self._reader is not None:
                self._reader.close()
                self._reader = None
            sys.stdout.write("\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()

    def stop(self) -> None:
        self._stop.set()

    def toggle_theme(self) -> str:
        """Switch live between dark and light palettes and force an immediate redraw."""
        next_theme = THEME_LIGHT if self.pal.theme == THEME_DARK else THEME_DARK
        self.pal = Palette(truecolor=self.pal.truecolor, theme=next_theme)
        self._last_frame = None
        label = "浅色" if next_theme == THEME_LIGHT else "深色"
        self._mark_interactive_notice(f"已切换为{label}终端配色 (按 T 可随时切换)")
        return next_theme

    def _mark_interactive_notice(self, msg: str | None = None, *, ttl_s: float = 2.5) -> None:
        text = str(self.pool.last_notice if msg is None else msg)
        if msg is not None:
            self.pool.last_notice = text
        self.ui.interactive_notice = text
        self.ui.interactive_notice_until = time.monotonic() + ttl_s

    def _clear_pending_exit(self) -> bool:
        had = self._pending_exit_action is not None
        self._pending_exit_action = None
        self._pending_exit_until = 0.0
        self.ui.pending_exit_action = None
        self.ui.pending_exit_until = 0.0
        self.ui.pending_exit_notice = ""
        return had

    def _request_exit(self, action: str) -> None:
        in_flight_n = len(getattr(self.pool, "in_flight", None) or {})
        if in_flight_n > 0:
            now = time.monotonic()
            if self._pending_exit_action == action and now <= self._pending_exit_until:
                self._clear_pending_exit()
            else:
                self._pending_exit_action = action
                self._pending_exit_until = now + 3.0
                if action == "add_refresh":
                    msg = f"当前有 {in_flight_n} 个流式请求进行中，3 秒内再按 F2/A 确认中断并续期 (按 ESC 取消)"
                elif action == "remove":
                    msg = f"当前有 {in_flight_n} 个流式请求进行中，3 秒内再按一次确认中断并移除账号 (按 ESC 取消)"
                else:
                    msg = f"当前有 {in_flight_n} 个流式请求进行中，3 秒内再按 Q 确认退出 (按 ESC 取消)"
                self.pool.last_notice = msg
                self.ui.pending_exit_action = action
                self.ui.pending_exit_until = self._pending_exit_until
                self.ui.pending_exit_notice = msg
                self._dirty.set()
                return
        else:
            self._clear_pending_exit()
        if action == "add_refresh":
            self._trigger_add_refresh()
        elif action == "remove":
            self._trigger_remove()
        else:
            self._trigger_quit()

    def _trigger_add_refresh(self) -> None:
        self._clear_pending_exit()
        self.exit_action = "add_refresh"
        if 0 <= self.ui.selected_account < len(self.pool.slots):
            self.exit_target_alias = self.pool.slots[self.ui.selected_account].alias
        else:
            self.exit_target_alias = ""
        self.server.should_exit = True
        self._stop.set()

    def _trigger_remove(self) -> None:
        """Stop serving and hand the highlighted slot back to the launcher (ExitCode=21); never touches the disk."""
        self._clear_pending_exit()
        self.exit_action = "remove"
        if 0 <= self.ui.selected_account < len(self.pool.slots):
            self.exit_target_alias = self.pool.slots[self.ui.selected_account].alias
        else:
            self.exit_target_alias = ""
        self.server.should_exit = True
        self._stop.set()

    def _request_remove_from_key(self) -> None:
        """Delete / F8: only on the [1] overview and [2] accounts views, where a slot is highlighted."""
        if self.ui.active_tab in (1, 2):
            self._request_exit("remove")
            return
        self._clear_pending_exit()
        self._mark_interactive_notice("移除账号请在 [1]/[2] 页选中槽位后按 Delete/F8，或在设置页选「移除账号槽位」按 Enter")
        self._dirty.set()

    def _trigger_quit(self) -> None:
        self._clear_pending_exit()
        self.exit_action = "quit"
        self.exit_target_alias = ""
        self.server.should_exit = True
        self._stop.set()

    def _switch_tab(self, tab: int, notice: str | None = None) -> None:
        self._clear_pending_exit()
        self.ui.active_tab = max(1, min(4, tab))
        self.ui.reset_log_scroll()
        if notice is not None:
            self.pool.last_notice = notice
        self._dirty.set()

    def _max_log_scroll(self) -> int:
        n = min(len(self.pool.event_log), RECENT_LOGS_LIMIT)
        return max(0, n - 1)

    def handle_vk(self, vk: int, ch: str = "", ctrl_state: int = 0) -> None:
        """Handle native Win32 Virtual-Key event cleanly (zero VT escape ambiguity)."""
        ctrl_pressed = bool(ctrl_state & 0x000C)  # LEFT_CTRL_PRESSED | RIGHT_CTRL_PRESSED
        alt_pressed = bool(ctrl_state & 0x0003)   # LEFT_ALT_PRESSED | RIGHT_ALT_PRESSED
        if ctrl_pressed and not alt_pressed and (vk == 0x43 or ch == "\x03"):
            self._trigger_quit()
            return
        if ctrl_state & _CTRL_ALT_MASK:
            return

        if vk == VK_ESCAPE:
            was_pending = self._pending_exit_action is not None
            still_valid = was_pending and time.monotonic() <= self._pending_exit_until
            self._clear_pending_exit()
            if still_valid:
                self._mark_interactive_notice("已取消退出操作")
                self._dirty.set()
                return
            if self.ui.active_tab != 1:
                self._switch_tab(1)
            return

        if vk == VK_F2:
            self._request_exit("add_refresh")
            return
        if vk in (VK_DELETE, VK_F8):
            self._request_remove_from_key()
            return

        if vk == VK_UP:
            self._clear_pending_exit()
            self._move_cursor(-1)
            self._dirty.set()
            return
        if vk == VK_DOWN:
            self._clear_pending_exit()
            self._move_cursor(1)
            self._dirty.set()
            return
        if vk in (VK_PRIOR, VK_NEXT, VK_HOME, VK_END):
            self._clear_pending_exit()
            if self.ui.active_tab == 3:
                max_scroll = self._max_log_scroll()
                page = max(1, getattr(self.ui, "last_log_page_size", 10))
                if vk == VK_PRIOR:
                    self.ui.log_scroll = max(0, self.ui.log_scroll - page)
                elif vk == VK_NEXT:
                    self.ui.log_scroll = min(max_scroll, self.ui.log_scroll + page)
                elif vk == VK_HOME:
                    self.ui.reset_log_scroll()
                else:
                    self.ui.log_scroll = max_scroll
                self._dirty.set()
            return
        if vk == VK_LEFT:
            self._switch_tab(((self.ui.active_tab - 2) % 4) + 1)
            return
        if vk == VK_RIGHT or vk == VK_TAB:
            self._switch_tab((self.ui.active_tab % 4) + 1)
            return
        if vk == VK_RETURN:
            self._activate_selected(from_space=False)
            self._dirty.set()
            return
        if vk == VK_SPACE:
            self._clear_pending_exit()
            self._activate_selected(from_space=True)
            self._dirty.set()
            return
        if vk == VK_F1:
            self._switch_tab(4, "已打开设置与快捷键帮助 (按 1 或 ESC 返回总览)")
            return
        if vk == VK_F3:
            self._switch_tab(2, "已切换到账号池详情页")
            return
        if vk == VK_F4:
            self._switch_tab(3, "已切换到完整请求日志页")
            return
        if vk == VK_F5:
            self._clear_pending_exit()
            self.pool.toggle_load_balance()
            self._mark_interactive_notice()
            self._dirty.set()
            return
        if vk == VK_F6:
            self._clear_pending_exit()
            self.pool.toggle_auto_failover()
            self._mark_interactive_notice()
            self._dirty.set()
            return
        if vk == VK_F9:
            self._clear_pending_exit()
            self._schedule_quota_refresh()
            self._dirty.set()
            return

        if ch and ch != "\x00":
            self.handle_key(ch)

    def handle_key(self, ch: str, ext: str = "") -> None:
        """Handle character key or legacy scan/VT code (callable from fallback & tests)."""
        if ext:
            ext_to_vk = {
                ";": VK_F1, "<": VK_F2, "=": VK_F3, ">": VK_F4,
                "?": VK_F5, "@": VK_F6, "B": VK_F8, "C": VK_F9, "S": VK_DELETE,
                "H": VK_UP, "P": VK_DOWN, "K": VK_LEFT, "M": VK_RIGHT,
                "I": VK_PRIOR, "Q": VK_NEXT, "G": VK_HOME, "O": VK_END,
            }
            if ext in ext_to_vk:
                self.handle_vk(ext_to_vk[ext])
            return

        if ch == "\x03":
            self._trigger_quit()
            return
        if ch in ("q", "Q"):
            self._request_exit("quit")
            return
        if ch in ("a", "A"):
            self._request_exit("add_refresh")
            return
        if ch in ("1", "2", "3", "4"):
            self._switch_tab(int(ch))
            return
        if ch == "\t":
            self.handle_vk(VK_TAB)
            return
        if ch == "\x1b":
            self.handle_vk(VK_ESCAPE)
            return
        if ch in ("k", "K"):
            self.handle_vk(VK_UP)
            return
        if ch in ("j", "J"):
            self.handle_vk(VK_DOWN)
            return
        if ch in ("\r", "\n"):
            self.handle_vk(VK_RETURN)
            return
        if ch == " ":
            self.handle_vk(VK_SPACE)
            return
        if ch in ("r", "R"):
            self._clear_pending_exit()
            self._schedule_quota_refresh()
            self._dirty.set()
            return
        if ch in ("l", "L"):
            self._clear_pending_exit()
            self.pool.toggle_load_balance()
            self._mark_interactive_notice()
            self._dirty.set()
            return
        if ch in ("f", "F"):
            self._clear_pending_exit()
            self.pool.toggle_auto_failover()
            self._mark_interactive_notice()
            self._dirty.set()
            return
        if ch in ("t", "T"):
            self._clear_pending_exit()
            self.toggle_theme()
            self._dirty.set()
            return
        if ch in ("c", "C"):
            self._clear_pending_exit()
            self.pool.clear_logs()
            self._mark_interactive_notice()
            self.ui.reset_log_scroll()
            self._dirty.set()
            return

    def _schedule_quota_refresh(self) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.pool.refresh_active_quota(force=True))
        except RuntimeError:
            pass

    def _move_cursor(self, delta: int) -> None:
        if self.ui.active_tab in (1, 2):
            n = len(self.pool.slots)
            if n > 0:
                self.ui.selected_account = (self.ui.selected_account + delta) % n
                slot = self.pool.slots[self.ui.selected_account]
                alias = slot.alias
                if slot.effective_renew_state()[0]:
                    self._mark_interactive_notice(f"已选中需续期账号 [{alias}] (按 F2/A 续期, 按 Enter 尝试切换, Del/F8 移除)")
                else:
                    self._mark_interactive_notice(f"已选中账号 [{alias}] (按 Enter 设为当前活跃账号, 按 F2/A 续期, Del/F8 移除)")
        elif self.ui.active_tab == 3:
            self.ui.log_scroll = max(0, min(self._max_log_scroll(), self.ui.log_scroll + delta))
        elif self.ui.active_tab == 4:
            self.ui.selected_setting = (self.ui.selected_setting + delta) % SETTINGS_COUNT

    def _activate_selected(self, *, from_space: bool = False) -> None:
        if self.ui.active_tab in (1, 2):
            self._clear_pending_exit()
            if 0 <= self.ui.selected_account < len(self.pool.slots):
                alias = self.pool.slots[self.ui.selected_account].alias
                try:
                    asyncio.get_running_loop().create_task(self.pool.switch_to(alias))
                except RuntimeError:
                    pass
        elif self.ui.active_tab == 4:
            idx = self.ui.selected_setting
            if idx == 0:
                self._clear_pending_exit()
                self.pool.toggle_load_balance()
                self._mark_interactive_notice()
            elif idx == 1:
                self._clear_pending_exit()
                self.pool.toggle_auto_failover()
                self._mark_interactive_notice()
            elif idx == 2:
                self._clear_pending_exit()
                self._schedule_quota_refresh()
            elif idx == SETTING_ADD_REFRESH:
                if from_space:
                    self._clear_pending_exit()
                    self._mark_interactive_notice("添加或续期账号请按 Enter 确认 (Space 仅用于切换开关)")
                    return
                self._request_exit("add_refresh")
            elif idx == SETTING_COPY_CLIENT:
                self._clear_pending_exit()
                if from_space:
                    self._mark_interactive_notice("复制接入参数请按 Enter 确认 (Space 仅用于切换开关)")
                    return
                self._copy_client_params()
            elif idx == SETTING_REMOVE_ACCOUNT:
                if from_space:
                    self._clear_pending_exit()
                    self._mark_interactive_notice("移除账号槽位请按 Enter 确认 (Space 仅用于切换开关)")
                    return
                self._request_exit("remove")

    def _copy_client_params(self) -> None:
        """Copy Base URL + API Key via the injected writer; the token itself never reaches the screen."""
        if not self._token:
            self._mark_interactive_notice("复制失败: 未获取到本机 API Token (可用 -CopyToken 单独复制)", ttl_s=4.0)
            return
        try:
            ok = bool(self._clipboard_writer(build_client_params(self.pool.port, self._token)))
        except Exception:
            ok = False
        if ok:
            self._mark_interactive_notice("已复制接入参数到剪贴板，客户端请填 127.0.0.1 勿填 localhost", ttl_s=5.0)
        else:
            self._mark_interactive_notice("复制失败: 剪贴板不可用 (可用 -CopyToken 单独复制 Token)", ttl_s=4.0)

    def _dispatch_vt_seq(self, seq: str) -> bool:
        """Fallback parser if a terminal emits ANSI VT escape sequences instead of Win32 VK codes."""
        vt_map = {
            "\x1b[A": VK_UP, "\x1bOA": VK_UP,
            "\x1b[B": VK_DOWN, "\x1bOB": VK_DOWN,
            "\x1b[C": VK_RIGHT, "\x1bOC": VK_RIGHT,
            "\x1b[D": VK_LEFT, "\x1bOD": VK_LEFT,
            "\x1b[5~": VK_PRIOR, "\x1b[6~": VK_NEXT,
            "\x1b[H": VK_HOME, "\x1b[1~": VK_HOME,
            "\x1b[F": VK_END, "\x1b[4~": VK_END,
            "\x1bOP": VK_F1, "\x1b[11~": VK_F1,
            "\x1bOQ": VK_F2, "\x1b[12~": VK_F2,
            "\x1bOR": VK_F3, "\x1b[13~": VK_F3,
            "\x1bOS": VK_F4, "\x1b[14~": VK_F4,
            "\x1b[15~": VK_F5,
            "\x1b[17~": VK_F6,
            "\x1b[19~": VK_F8,
            "\x1b[20~": VK_F9,
            "\x1b[3~": VK_DELETE,
        }
        if seq in vt_map:
            self.handle_vk(vt_map[seq])
            return True
        return False

    async def _input_and_resize_loop(self, reader: _Win32ConsoleReader | None = None) -> None:
        last_sz = shutil.get_terminal_size((124, 34))
        reader = reader if reader is not None else _Win32ConsoleReader()
        use_win32 = reader.open()
        msvcrt_mod = None
        if not use_win32 and os.name == "nt":
            import msvcrt as msvcrt_mod

        try:
            while not self._stop.is_set() and not self.server.should_exit:
                cur_sz = shutil.get_terminal_size((124, 34))
                if cur_sz != last_sz:
                    last_sz = cur_sz
                    self._dirty.set()

                if use_win32:
                    evts, resized = reader.poll_events()
                    if resized:
                        self._dirty.set()
                    for vk, ch, ctrl_state in evts:
                        # Ignore bare modifier key presses (Shift/Ctrl/Alt)
                        if vk in _MODIFIER_VKS:
                            continue
                        self.handle_vk(vk, ch, ctrl_state)
                        if self._stop.is_set() or self.server.should_exit:
                            return
                elif msvcrt_mod is not None:
                    while msvcrt_mod.kbhit():
                        ch = msvcrt_mod.getwch()
                        if ch in ("\x00", "\xe0"):
                            ext = msvcrt_mod.getwch()
                            self.handle_key("", ext=ext)
                        elif ch == "\x1b":
                            seq = "\x1b"
                            await asyncio.sleep(0.015)
                            while msvcrt_mod.kbhit() and len(seq) < 8:
                                seq += msvcrt_mod.getwch()
                            if seq == "\x1b":
                                self.handle_vk(VK_ESCAPE)
                            else:
                                self._dispatch_vt_seq(seq)
                        else:
                            self.handle_key(ch)
                        if self._stop.is_set() or self.server.should_exit:
                            return

                await asyncio.sleep(0.025)
        finally:
            reader.close()
