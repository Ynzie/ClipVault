"""Lock the mouse cursor to one monitor (for borderless-windowed games on a multi-monitor setup).

Done the way Dual Monitor Tools does it: a low-level mouse hook sees every move before the cursor goes
there, and a move that would leave the monitor is held at its edge instead. (ClipCursor isn't enough:
games, alt-tab and Windows clear it all the time, and the cursor slips across until it's set again.)

A low-level hook makes Windows wait for it on every mouse move, system-wide. So it runs in its own small
process (ClipVault.exe --cursor-lock ...) that does nothing else: ClipVault's busy recording/audio threads
can never add mouse lag, and if ClipVault hangs or closes, the helper notices and goes away with it.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading

IS_WIN = sys.platform == "win32"


class CursorLock:
    def __init__(self):
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    @property
    def locked(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def toggle(self) -> str:
        """Lock to the monitor the cursor is on, or unlock. Returns a short message for a toast."""
        with self._lock:
            if self.locked:
                self._unlock()
                return "Cursor unlocked"
            mon = _monitor_under_cursor()
            if mon is None:
                return "Couldn't find the monitor under the cursor"
            (l, t, r, b), idx = mon
            args = [str(v) for v in (l, t, r, b, os.getpid())]
            if getattr(sys, "frozen", False):
                cmd = [sys.executable, "--cursor-lock", *args]
                cwd = None
            else:  # from source
                cmd = [sys.executable, "-m", "clipvault", "--cursor-lock", *args]
                cwd = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            try:
                self._proc = subprocess.Popen(cmd, cwd=cwd, close_fds=True, creationflags=0x08000000,
                                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                              stderr=subprocess.DEVNULL)
            except OSError as e:
                self._proc = None
                return f"Couldn't lock the cursor: {e}"
            return f"Cursor locked to display {idx + 1}"

    def unlock(self):
        with self._lock:
            self._unlock()

    def _unlock(self):
        p, self._proc = self._proc, None
        if p is not None and p.poll() is None:
            p.terminate()  # (the hook goes away with the process)
            try:
                p.wait(2)
            except subprocess.TimeoutExpired:
                pass


# ----------------------------------------------------------------------------- Win32
if IS_WIN:
    import ctypes
    from ctypes import wintypes

    _u32 = ctypes.WinDLL("user32", use_last_error=True)
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    class _MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    _LRESULT = ctypes.c_ssize_t
    _HOOKPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
    _MONITORENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                          ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    _u32.MonitorFromPoint.restype = wintypes.HMONITOR
    _u32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    _u32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _u32.SetWindowsHookExW.restype = wintypes.HHOOK
    _u32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    _u32.CallNextHookEx.restype = _LRESULT
    _u32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    _u32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    _u32.MsgWaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL,
                                               wintypes.DWORD, wintypes.DWORD]
    _u32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
                                  wintypes.UINT]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]


def _monitor_under_cursor():
    """((left, top, right, bottom), display index) of the monitor the cursor is on."""
    if not IS_WIN:
        return None
    pt = wintypes.POINT()
    if not _u32.GetCursorPos(ctypes.byref(pt)):
        return None
    hmon = _u32.MonitorFromPoint(pt, 2)  # MONITOR_DEFAULTTONEAREST
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(_MONITORINFO)
    if not hmon or not _u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        return None
    r = mi.rcMonitor
    order: list[int] = []  # number the displays in enumeration order, like the recorder's monitor list
    cb = _MONITORENUMPROC(lambda h, _dc, _rc, _lp: order.append(h) or True)
    _u32.EnumDisplayMonitors(None, None, cb, 0)
    return (r.left, r.top, r.right, r.bottom), (order.index(hmon) if hmon in order else 0)


def hook_main(argv: list[str]) -> int:
    """The helper process: ClipVault.exe --cursor-lock LEFT TOP RIGHT BOTTOM PARENT_PID"""
    if not IS_WIN:
        return 1
    i = argv.index("--cursor-lock")
    left, top, right, bottom, ppid = (int(x) for x in argv[i + 1:i + 6])
    try:  # same (physical pixel) coordinates as ClipVault, which is per-monitor DPI aware
        _u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass
    try:  # the updater reads a leftover 'starting' flag as a failed start (the app itself is up by now)
        from .updater import update_dir
        (update_dir() / "starting").unlink(missing_ok=True)
    except Exception:
        pass
    xmax, ymax = right - 1, bottom - 1

    def proc(code, wparam, lparam):
        if code == 0 and wparam == 0x0200:  # HC_ACTION, WM_MOUSEMOVE
            pt = ctypes.cast(lparam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents.pt
            x, y = pt.x, pt.y
            if x < left or x > xmax or y < top or y > ymax:
                _u32.SetCursorPos(min(max(x, left), xmax), min(max(y, top), ymax))  # slide along the edge
                return 1  # swallow the move that would have left the monitor
        return _u32.CallNextHookEx(None, code, wparam, lparam)

    cb = _HOOKPROC(proc)  # (kept referenced for the hook's lifetime)
    hook = _u32.SetWindowsHookExW(14, cb, None, 0)  # WH_MOUSE_LL
    if not hook:
        return 1
    parent = _k32.OpenProcess(0x00100000, False, ppid)  # SYNCHRONIZE: exit when ClipVault does
    handles = (wintypes.HANDLE * 1)(parent) if parent else None
    msg = wintypes.MSG()
    try:
        while True:
            # low-level hooks are called through this thread's message queue: keep it pumping
            r = _u32.MsgWaitForMultipleObjects(1 if parent else 0, handles, False, 0xFFFFFFFF, 0x04FF)
            if parent and r == 0:
                break  # ClipVault is gone
            quit_ = False
            while _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
                if msg.message == 0x0012:  # WM_QUIT
                    quit_ = True
                    break
                _u32.TranslateMessage(ctypes.byref(msg))
                _u32.DispatchMessageW(ctypes.byref(msg))
            if quit_:
                break
    finally:
        _u32.UnhookWindowsHookEx(hook)
    return 0
