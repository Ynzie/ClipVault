"""Lock the mouse cursor to one monitor (for borderless-windowed games on a multi-monitor setup).

Windows' ClipCursor confines the cursor, but anything can clear it: a game releasing its own clip,
alt-tab, UAC, Ctrl+Alt+Del. So while the lock is on, a small thread re-applies it whenever the current
clip no longer keeps the cursor on the locked monitor. A game that clips the cursor tighter (to its own
window inside that monitor) is left alone.
"""
from __future__ import annotations

import sys
import threading

IS_WIN = sys.platform == "win32"


class CursorLock:
    def __init__(self):
        self._rect = None          # (left, top, right, bottom) of the locked monitor
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def locked(self) -> bool:
        return self._rect is not None

    def toggle(self) -> str:
        """Lock to the monitor the cursor is on, or unlock. Returns a short message for a toast."""
        with self._lock:
            if self._rect is not None:
                self._unlock()
                return "Cursor unlocked"
            mon = _monitor_under_cursor()
            if mon is None:
                return "Couldn't find the monitor under the cursor"
            rect, idx = mon
            self._rect = rect
            self._stop.clear()
            _clip(rect)
            self._thread = threading.Thread(target=self._keep, daemon=True, name="CursorLock")
            self._thread.start()
            return f"Cursor locked to display {idx + 1}"

    def unlock(self):
        with self._lock:
            if self._rect is not None:
                self._unlock()

    def _unlock(self):
        self._rect = None
        self._stop.set()
        _clip(None)

    def _keep(self):
        while not self._stop.wait(0.05):
            rect = self._rect
            if rect is None:
                break
            cur = _current_clip()
            if cur is None or not _inside(cur, rect):
                _clip(rect)


# ----------------------------------------------------------------------------- Win32
if IS_WIN:
    import ctypes
    from ctypes import wintypes

    _u32 = ctypes.WinDLL("user32", use_last_error=True)

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    _u32.MonitorFromPoint.restype = wintypes.HMONITOR
    _u32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    _u32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _u32.ClipCursor.argtypes = [ctypes.POINTER(wintypes.RECT)]
    _u32.GetClipCursor.argtypes = [ctypes.POINTER(wintypes.RECT)]
    _MONITORENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                          ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)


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
    rect = (r.left, r.top, r.right, r.bottom)
    # number the displays the way the recorder's monitor list does (enumeration order)
    order: list[int] = []
    cb = _MONITORENUMPROC(lambda h, dc, rc, lp: order.append(h) or True)
    _u32.EnumDisplayMonitors(None, None, cb, 0)
    idx = order.index(hmon) if hmon in order else 0
    return rect, idx


def _clip(rect):
    if not IS_WIN:
        return
    if rect is None:
        _u32.ClipCursor(None)
    else:
        _u32.ClipCursor(ctypes.byref(wintypes.RECT(*rect)))


def _current_clip():
    if not IS_WIN:
        return None
    r = wintypes.RECT()
    if not _u32.GetClipCursor(ctypes.byref(r)):
        return None
    return (r.left, r.top, r.right, r.bottom)


def _inside(inner, outer) -> bool:
    return inner[0] >= outer[0] and inner[1] >= outer[1] and inner[2] <= outer[2] and inner[3] <= outer[3]
