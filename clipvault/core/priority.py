"""Keep recording smooth while a game uses the whole CPU.

Windows gives a fullscreen game the CPU first, and slows down programs that sit in the tray (Windows 11 also makes
their timers coarse). Recording needs very little CPU, but it needs it on time: a few late milliseconds are fine,
a few hundred are lost audio and frames.
"""
from __future__ import annotations

import logging
import sys

log = logging.getLogger("clipvault.priority")

IS_WIN = sys.platform == "win32"
ABOVE_NORMAL_PRIORITY_CLASS = 0x8000


def _k32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.GetCurrentThread.restype = wintypes.HANDLE
    k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
    return k


def boost_process(handle=None, priority: bool = True):
    """Above-normal priority and no background throttling, for this process or a child's handle. Never raises."""
    if not IS_WIN:
        return
    try:
        import ctypes
        from ctypes import wintypes
        k = _k32()
        h = wintypes.HANDLE(int(handle)) if handle is not None else k.GetCurrentProcess()
        if priority and not k.SetPriorityClass(h, ABOVE_NORMAL_PRIORITY_CLASS):
            log.info("couldn't raise the priority (error %d)", ctypes.get_last_error())

        class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]
        k.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        # control EXECUTION_SPEED | IGNORE_TIMER_RESOLUTION, both off; older Windows 10 only knows the first
        for mask in (0x1 | 0x4, 0x1):
            st = PROCESS_POWER_THROTTLING_STATE(1, mask, 0)
            if k.SetProcessInformation(h, 4, ctypes.byref(st), ctypes.sizeof(st)):  # ProcessPowerThrottling
                break
    except Exception:
        log.info("couldn't change the process priority", exc_info=True)


def boost_thread():
    """For threads that move audio along: they do almost nothing, but have to do it on time."""
    if not IS_WIN:
        return
    try:
        k = _k32()
        k.SetThreadPriority(k.GetCurrentThread(), 2)  # THREAD_PRIORITY_HIGHEST
    except Exception:
        pass
