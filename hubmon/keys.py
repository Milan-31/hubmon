"""System-wide keyboard and mouse monitor for the hub screen.

The hub can show which keys are held down right now, but Windows offers no
polling call that sees the keyboard the way games do. This module installs a
low-level keyboard hook (``WH_KEYBOARD_LL``) and a low-level mouse hook
(``WH_MOUSE_LL``) on a thread of its own and keeps the keys and buttons that are
currently down.

Both hooks are pure observers: every event is handed straight to the next hook
in the chain, so typing, clicking and games behave exactly as they did without
them. Only Windows is supported; elsewhere ``KeyWatcher.start`` quietly reports
an error and the screen simply shows nothing.
"""
from __future__ import annotations

import ctypes
import sys
import threading
import time
from ctypes import wintypes

# ------------------------------------------------------------- key naming ----
# Virtual-key code -> the token the renderer lays out its keyboard with. Letters
# and digits are handled arithmetically in ``key_name``; this table covers the
# punctuation and the named keys. Both sides of a modifier map to one token when
# Windows reports the generic code (0x10 / 0x11 / 0x12) instead of the sided one.
VK_NAMES = {
    0x08: "BKSP", 0x09: "TAB", 0x0D: "ENTER", 0x10: "LSHIFT",
    0x11: "LCTRL", 0x12: "LALT", 0x13: "PAUSE", 0x14: "CAPS",
    0x1B: "ESC", 0x20: "SPACE", 0x21: "PGUP", 0x22: "PGDN", 0x23: "END",
    0x24: "HOME", 0x25: "LEFT", 0x26: "UP", 0x27: "RIGHT", 0x28: "DOWN",
    0x2C: "PRTSC", 0x2D: "INS", 0x2E: "DEL",
    0x5B: "LWIN", 0x5C: "RWIN", 0x5D: "MENU",
    0x90: "NUMLK", 0x91: "SCRLK",
    0xA0: "LSHIFT", 0xA1: "RSHIFT", 0xA2: "LCTRL", 0xA3: "RCTRL",
    0xA4: "LALT", 0xA5: "RALT",
    0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/",
    0xC0: "`", 0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'",
}
VK_NAMES.update({0x70 + i: f"F{i + 1}" for i in range(24)})
VK_NAMES.update({0x60 + i: f"NUM{i}" for i in range(10)})
VK_NAMES.update({0x6A: "NUM*", 0x6B: "NUM+", 0x6D: "NUM-",
                 0x6E: "NUM.", 0x6F: "NUM/"})

# Human-readable cap labels for the tokens whose name is abbreviated on screen.
LABELS = {
    "ESC": "Esc", "BKSP": "Bksp", "CAPS": "Caps", "ENTER": "Enter",
    "TAB": "Tab", "SPACE": "Space", "MENU": "Menu",
    "LSHIFT": "Shift", "RSHIFT": "Shift", "LCTRL": "Ctrl", "RCTRL": "Ctrl",
    "LALT": "Alt", "RALT": "Alt", "LWIN": "Win", "RWIN": "Win",
    "PGUP": "PgUp", "PGDN": "PgDn", "PRTSC": "PrtSc", "INS": "Ins",
    "DEL": "Del", "NUMLK": "NumLk", "SCRLK": "ScrLk",
}


def label(token: str) -> str:
    """A token as it is printed on a key cap / the status line."""
    return LABELS.get(token, token)


def key_name(vk: int) -> str | None:
    """Token for a virtual-key code, or None for keys the screen does not track."""
    if 0x41 <= vk <= 0x5A:          # A..Z
        return chr(vk)
    if 0x30 <= vk <= 0x39:          # 0..9
        return chr(vk)
    return VK_NAMES.get(vk)


# ------------------------------------------------------------ hook listener --
_WM_KEYDOWN = 0x0100
_WM_SYSKEYDOWN = 0x0104
_WM_KEYUP = 0x0101
_WM_SYSKEYUP = 0x0105
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_RBUTTONDOWN = 0x0204
_WM_RBUTTONUP = 0x0205
_WM_QUIT = 0x0012
_WH_KEYBOARD_LL = 13
_WH_MOUSE_LL = 14


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = (("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t))


class KeyWatcher:
    """Thread-safe set of the keys and mouse buttons that are physically down.

    ``pressed`` returns the key tokens in the order they went down and
    ``mouse_pressed`` does the same for the mouse buttons ('L' / 'R'), which is
    what the renderer's HUD reads every frame. ``start`` installs both hooks once
    and reports whether the keyboard hook is live; ``stop`` wakes the hook thread
    with WM_QUIT.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._down = {}             # token -> time.perf_counter() when it went down
        self._mouse = {}            # 'L' / 'R' -> time.perf_counter() when it went down
        self._thread = None
        self._ready = threading.Event()
        self._user32 = None
        self._tid = 0
        self._hook = None
        self._proc = None           # keep the callback alive for the hook's lifetime
        self._mhook = None
        self._mproc = None
        self.error = None
        self.mouse_error = None

    # ------------------------------------------------------------------ api
    def start(self):
        """Install the hooks on their own thread; returns False when unavailable."""
        if self._thread is not None:
            return self.error is None
        self._thread = threading.Thread(target=self._run, name="hubmon-keys",
                                        daemon=True)
        self._thread.start()
        self._ready.wait(1.5)
        return self.error is None

    def pressed(self):
        """Tokens currently down, in the order they were pressed."""
        with self._lock:
            return tuple(self._down)

    def mouse_pressed(self):
        """Mouse buttons held right now ('L' and/or 'R'), in press order."""
        with self._lock:
            return tuple(self._mouse)

    def stop(self):
        user32, tid = self._user32, self._tid
        if user32 is not None and tid:
            try:
                user32.PostThreadMessageW(tid, _WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        self._thread = None

    # --------------------------------------------------------------- hook
    def _run(self):
        if sys.platform != "win32":
            self.error = "Windows only"
            self._ready.set()
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except Exception as e:
            self.error = str(e) or "user32 unavailable"
            self._ready.set()
            return
        self._user32 = user32
        self._tid = kernel32.GetCurrentThreadId()

        hookproc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                                      wintypes.WPARAM, wintypes.LPARAM)

        def _proc(n_code, w_param, l_param):
            if n_code == 0:         # HC_ACTION
                try:
                    kb = ctypes.cast(ctypes.c_void_p(l_param),
                                     ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                    self._event(kb.vkCode, w_param)
                except Exception:
                    pass
            return user32.CallNextHookEx(self._hook, n_code, w_param, l_param)

        self._proc = hookproc(_proc)
        # a thread needs a message queue before PostThreadMessageW can reach it
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        # WH_KEYBOARD_LL is a global hook installed by the OS itself, so the
        # module handle is not used; NULL is the documented form. Declaring the
        # restype matters: the default c_int truncates the 64-bit hook handle.
        user32.SetWindowsHookExW.argtypes = (ctypes.c_int, hookproc,
                                             ctypes.c_void_p, wintypes.DWORD)
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.CallNextHookEx.argtypes = (ctypes.c_void_p, ctypes.c_int,
                                          wintypes.WPARAM, wintypes.LPARAM)
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.UnhookWindowsHookEx.argtypes = (ctypes.c_void_p,)
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        self._hook = user32.SetWindowsHookExW(_WH_KEYBOARD_LL, self._proc,
                                              None, 0)
        if not self._hook:
            self.error = f"SetWindowsHookEx failed ({ctypes.get_last_error()})"
            self._ready.set()
            return
        # The mouse hook rides the same thread and message loop; a failure here
        # is not fatal (the keyboard HUD still works), so it is recorded aside.
        def _mproc(n_code, w_param, l_param):
            if n_code == 0:         # HC_ACTION
                try:
                    self._mouse_event(w_param)
                except Exception:
                    pass
            return user32.CallNextHookEx(self._mhook, n_code, w_param, l_param)

        self._mproc = hookproc(_mproc)
        self._mhook = user32.SetWindowsHookExW(_WH_MOUSE_LL, self._mproc,
                                               None, 0)
        if not self._mhook:
            self.mouse_error = f"mouse hook failed ({ctypes.get_last_error()})"
        self._ready.set()
        while True:
            got = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if got <= 0:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        for h in (self._hook, self._mhook):
            if h:
                try:
                    user32.UnhookWindowsHookEx(h)
                except Exception:
                    pass
        self._hook = None
        self._mhook = None

    def _event(self, vk, w_param):
        down = w_param in (_WM_KEYDOWN, _WM_SYSKEYDOWN)
        up = w_param in (_WM_KEYUP, _WM_SYSKEYUP)
        if not (down or up):
            return
        token = key_name(vk)
        if not token:
            return
        with self._lock:
            if down:
                # auto-repeat sends KEYDOWN again and again; the set is what the
                # screen reads, so a held key is recorded once
                if token not in self._down:
                    self._down[token] = time.perf_counter()
            else:
                self._down.pop(token, None)

    def _mouse_event(self, w_param):
        if w_param in (_WM_LBUTTONDOWN, _WM_LBUTTONUP):
            btn = "L"
        elif w_param in (_WM_RBUTTONDOWN, _WM_RBUTTONUP):
            btn = "R"
        else:
            return
        with self._lock:
            if w_param in (_WM_LBUTTONDOWN, _WM_RBUTTONDOWN):
                # like the keyboard, a held button is recorded once: the OS
                # repeats nothing here, but keeping the shape identical means
                # the renderer sees the same press order for both devices
                if btn not in self._mouse:
                    self._mouse[btn] = time.perf_counter()
            else:
                self._mouse.pop(btn, None)
