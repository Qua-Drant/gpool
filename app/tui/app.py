"""Decoupled TUI driver with native Win32 CONIN$ Virtual-Key input and on-demand routing animations."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys

from .theme import Palette
from .views import UIState, render_frame

# Windows Virtual-Key Codes (immune to VT escape sequences & RedirectStandardInput pipes)
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_F1 = 0x70
VK_F2 = 0x71
VK_F3 = 0x72
VK_F4 = 0x73
VK_F5 = 0x74
VK_F6 = 0x75
VK_F9 = 0x78


def _enable_windows_vt() -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return True
    except Exception:
        return False


class _Win32ConsoleReader:
    """Reads native Win32 KEY_EVENT records directly from CONIN$, completely unaffected by redirected stdin."""

    def __init__(self):
        self._k32 = None
        self._handle = None
        self._orig_mode = None
        self._InputRecord = None
        self._c_uint32 = None
        self._vt_buf = ""

    def open(self) -> bool:
        if os.name != "nt":
            return False
        try:
            import ctypes
            from ctypes import wintypes

            class _UChar(ctypes.Union):
                _fields_ = [("UnicodeChar", wintypes.WCHAR), ("AsciiChar", ctypes.c_char)]

            class _KeyEventRecord(ctypes.Structure):
                _fields_ = [
                    ("bKeyDown", wintypes.BOOL),
                    ("wRepeatCount", wintypes.WORD),
                    ("wVirtualKeyCode", wintypes.WORD),
                    ("wVirtualScanCode", wintypes.WORD),
                    ("uChar", _UChar),
                    ("dwControlKeyState", wintypes.DWORD),
                ]

            class _EventUnion(ctypes.Union):
                _fields_ = [("KeyEvent", _KeyEventRecord), ("_pad", ctypes.c_byte * 16)]

            class _InputRecord(ctypes.Structure):
                _fields_ = [("EventType", wintypes.WORD), ("Event", _EventUnion)]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateFileW.argtypes = (
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
            )
            k32.CreateFileW.restype = wintypes.HANDLE
            k32.GetConsoleMode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            k32.GetConsoleMode.restype = wintypes.BOOL
            k32.SetConsoleMode.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            k32.SetConsoleMode.restype = wintypes.BOOL
            k32.PeekConsoleInputW.argtypes = (
                wintypes.HANDLE, ctypes.POINTER(_InputRecord), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            )
            k32.PeekConsoleInputW.restype = wintypes.BOOL
            k32.ReadConsoleInputW.argtypes = (
                wintypes.HANDLE, ctypes.POINTER(_InputRecord), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            )
            k32.ReadConsoleInputW.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)
            k32.CloseHandle.restype = wintypes.BOOL

            GENERIC_READ = 0x80000000
            GENERIC_WRITE = 0x40000000
            FILE_SHARE_RW = 0x00000003
            OPEN_EXISTING = 3
            INVALID_HANDLE = wintypes.HANDLE(-1).value

            h = k32.CreateFileW("CONIN$", GENERIC_READ | GENERIC_WRITE, FILE_SHARE_RW, None, OPEN_EXISTING, 0, None)
            if not h or h == INVALID_HANDLE:
                return False

            mode = wintypes.DWORD()
            if not k32.GetConsoleMode(h, ctypes.byref(mode)):
                k32.CloseHandle(h)
                return False

            # Clear ENABLE_LINE_INPUT(0x2), ENABLE_ECHO_INPUT(0x4), ENABLE_VIRTUAL_TERMINAL_INPUT(0x200)
            # so Windows Terminal translates arrows & F1-F12 into clean Win32 wVirtualKeyCode events.
            new_mode = (mode.value & ~0x0206) | 0x0008  # keep WINDOW_BUFFER_SIZE_EVENT
            k32.SetConsoleMode(h, new_mode)

            self._k32 = k32
            self._handle = h
            self._orig_mode = mode.value
            self._InputRecord = _InputRecord
            self._c_uint32 = wintypes.DWORD
            return True
        except Exception:
            self.close()
            return False

    def close(self) -> None:
        if self._k32 is not None and self._handle is not None:
            try:
                if self._orig_mode is not None:
                    self._k32.SetConsoleMode(self._handle, self._orig_mode)
            except Exception:
                pass
            try:
                self._k32.CloseHandle(self._handle)
            except Exception:
                pass
        self._handle = None
        self._orig_mode = None

    def poll_events(self) -> tuple[list[tuple[int, str, int]], bool]:
        """Return ([(vk, ch, ctrl_state), ...], resized_flag) without blocking."""
        if self._k32 is None or self._handle is None:
            return [], False
        import ctypes

        events: list[tuple[int, str, int]] = []
        resized = False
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
                        events.append((int(ke.wVirtualKeyCode), str(ke.uChar.UnicodeChar or ""), int(ke.dwControlKeyState)))
        return events, resized


class DashboardTUI:
    """Alternate-screen TUI with native Win32 input and on-demand routing animations."""

    def __init__(self, pool, server):
        self.pool = pool
        self.server = server
        self.exit_action: str = "quit"  # "quit" | "add_refresh"
        self.ui = UIState()
        self.pal = Palette()
        self._stop = asyncio.Event()
        self._dirty = asyncio.Event()

    def _title_seq(self) -> str:
        alias = self.pool.active_alias or "main"
        return f"\x1b]0;GPool - Gemini Web Pool [{alias}] (127.0.0.1:{self.pool.port})\x07"

    @staticmethod
    def _has_active_animation(snap: dict) -> bool:
        if snap.get("in_flight"):
            return True
        for acc in snap.get("accounts") or []:
            if acc.get("active_generations", 0) > 0 or acc.get("status") in ("COOL", "AUTH"):
                return True
        return False

    async def run(self) -> None:
        if not sys.stdout.isatty():
            return
        _enable_windows_vt()
        if hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J\x1b[H" + self._title_seq())
        sys.stdout.flush()
        last_size = (0, 0)
        last_alias = ""
        input_task = asyncio.create_task(self._input_and_resize_loop())
        try:
            while not self._stop.is_set() and not self.server.should_exit:
                size = shutil.get_terminal_size((124, 34))
                cur_size = (size.columns, size.lines)
                prefix = "\x1b[2J\x1b[H" if cur_size != last_size else "\x1b[H"
                last_size = cur_size

                cur_alias = self.pool.active_alias or "main"
                title_upd = self._title_seq() if cur_alias != last_alias else ""
                last_alias = cur_alias

                snap = self.pool.snapshot()
                animating = self._has_active_animation(snap)
                if animating:
                    self.ui.tick = (self.ui.tick + 1) % 100000

                frame = render_frame(snap, size.columns, size.lines, ui=self.ui, pal=self.pal)
                sys.stdout.write(title_upd + prefix + frame + "\x1b[J")
                sys.stdout.flush()

                self._dirty.clear()
                dirty_wait = asyncio.create_task(self._dirty.wait())
                stop_wait = asyncio.create_task(self._stop.wait())
                # Fast 120ms tick ONLY while routing/cooling/activating; calm 500ms tick when idle!
                interval = 0.12 if animating else 0.50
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
            sys.stdout.write("\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()

    def stop(self) -> None:
        self._stop.set()

    def _trigger_add_refresh(self) -> None:
        self.exit_action = "add_refresh"
        self.server.should_exit = True
        self._stop.set()

    def _trigger_quit(self) -> None:
        self.exit_action = "quit"
        self.server.should_exit = True
        self._stop.set()

    def handle_vk(self, vk: int, ch: str = "", ctrl_state: int = 0) -> None:
        """Handle native Win32 Virtual-Key event cleanly (zero VT escape ambiguity)."""
        ctrl_pressed = bool(ctrl_state & 0x000C)  # LEFT_CTRL_PRESSED | RIGHT_CTRL_PRESSED
        if ctrl_pressed and (vk == 0x43 or ch == "\x03"):
            self._trigger_quit()
            return

        if vk == VK_UP:
            self._move_cursor(-1)
            self._dirty.set()
            return
        if vk == VK_DOWN:
            self._move_cursor(1)
            self._dirty.set()
            return
        if vk == VK_LEFT:
            self.ui.active_tab = ((self.ui.active_tab - 2) % 4) + 1
            self._dirty.set()
            return
        if vk == VK_RIGHT or vk == VK_TAB:
            self.ui.active_tab = (self.ui.active_tab % 4) + 1
            if self.ui.active_tab == 3:
                self.ui.log_scroll = 0
            self._dirty.set()
            return
        if vk in (VK_RETURN, VK_SPACE):
            self._activate_selected()
            self._dirty.set()
            return
        if vk == VK_ESCAPE:
            self.ui.active_tab = 1 if self.ui.active_tab != 1 else 4
            self._dirty.set()
            return
        if vk == VK_F1:
            self.ui.active_tab = 4
            self.pool.last_notice = "已打开设置与快捷键帮助 (按 1 或 ESC 返回总览)"
            self._dirty.set()
            return
        if vk == VK_F2:
            self._trigger_add_refresh()
            return
        if vk == VK_F3:
            self.ui.active_tab = 2
            self.pool.last_notice = "已切换到账号池详情页"
            self._dirty.set()
            return
        if vk == VK_F4:
            self.ui.active_tab = 3
            self.ui.log_scroll = 0
            self.pool.last_notice = "已切换到完整请求日志页"
            self._dirty.set()
            return
        if vk == VK_F5:
            self.pool.toggle_load_balance()
            self._dirty.set()
            return
        if vk == VK_F6:
            self.pool.toggle_auto_failover()
            self._dirty.set()
            return
        if vk == VK_F9:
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
                "?": VK_F5, "@": VK_F6, "C": VK_F9,
                "H": VK_UP, "P": VK_DOWN, "K": VK_LEFT, "M": VK_RIGHT,
            }
            if ext in ext_to_vk:
                self.handle_vk(ext_to_vk[ext])
            return

        if ch in ("q", "Q", "\x03"):
            self._trigger_quit()
            return
        if ch in ("a", "A"):
            self._trigger_add_refresh()
            return
        if ch in ("1", "2", "3", "4"):
            self.ui.active_tab = int(ch)
            if self.ui.active_tab == 3:
                self.ui.log_scroll = 0
            self._dirty.set()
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
        if ch in ("\r", "\n", " "):
            self.handle_vk(VK_RETURN)
            return
        if ch in ("r", "R"):
            self._schedule_quota_refresh()
            self._dirty.set()
            return
        if ch in ("l", "L"):
            self.pool.toggle_load_balance()
            self._dirty.set()
            return
        if ch in ("f", "F"):
            self.pool.toggle_auto_failover()
            self._dirty.set()
            return
        if ch in ("c", "C"):
            self.pool.clear_logs()
            self.ui.log_scroll = 0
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
                alias = self.pool.slots[self.ui.selected_account].alias
                self.pool.last_notice = f"已选中账号 [{alias}] (按 Enter 设为当前活跃账号, 按 F2/A 续期)"
        elif self.ui.active_tab == 3:
            n = len(self.pool.event_log)
            self.ui.log_scroll = max(0, min(max(0, n - 1), self.ui.log_scroll + delta))
        elif self.ui.active_tab == 4:
            self.ui.selected_setting = (self.ui.selected_setting + delta) % 4

    def _activate_selected(self) -> None:
        if self.ui.active_tab in (1, 2):
            if 0 <= self.ui.selected_account < len(self.pool.slots):
                alias = self.pool.slots[self.ui.selected_account].alias
                try:
                    asyncio.get_running_loop().create_task(self.pool.switch_to(alias))
                except RuntimeError:
                    pass
        elif self.ui.active_tab == 4:
            idx = self.ui.selected_setting
            if idx == 0:
                self.pool.toggle_load_balance()
            elif idx == 1:
                self.pool.toggle_auto_failover()
            elif idx == 2:
                self._schedule_quota_refresh()
            elif idx == 3:
                self._trigger_add_refresh()

    def _dispatch_vt_seq(self, seq: str) -> bool:
        """Fallback parser if a terminal emits ANSI VT escape sequences instead of Win32 VK codes."""
        vt_map = {
            "\x1b[A": VK_UP, "\x1bOA": VK_UP,
            "\x1b[B": VK_DOWN, "\x1bOB": VK_DOWN,
            "\x1b[C": VK_RIGHT, "\x1bOC": VK_RIGHT,
            "\x1b[D": VK_LEFT, "\x1bOD": VK_LEFT,
            "\x1bOP": VK_F1, "\x1b[11~": VK_F1,
            "\x1bOQ": VK_F2, "\x1b[12~": VK_F2,
            "\x1bOR": VK_F3, "\x1b[13~": VK_F3,
            "\x1bOS": VK_F4, "\x1b[14~": VK_F4,
            "\x1b[15~": VK_F5,
            "\x1b[17~": VK_F6,
            "\x1b[20~": VK_F9,
        }
        if seq in vt_map:
            self.handle_vk(vt_map[seq])
            return True
        return False

    async def _input_and_resize_loop(self) -> None:
        last_sz = shutil.get_terminal_size((124, 34))
        reader = _Win32ConsoleReader()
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
                        if vk in (0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C):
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
