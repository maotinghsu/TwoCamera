"""Windows real-time timer, process priority, serial buffer, and GC helpers."""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import gc
import logging
import sys
import threading
from typing import Any, Iterator

log = logging.getLogger(__name__)

NORMAL_PRIORITY_CLASS = 0x00000020
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
HIGH_PRIORITY_CLASS = 0x00000080

DEFAULT_GC_RECORDING_THRESHOLDS = (50_000, 20, 20)

_TIMER_LOCK = threading.Lock()
_TIMER_REFCOUNTS: dict[int, int] = {}
_WINMM: Any | None = None
_KERNEL32: Any | None = None


def _get_winmm() -> Any | None:
    global _WINMM
    if sys.platform != "win32":
        return None
    if _WINMM is None:
        try:
            _WINMM = ctypes.WinDLL("winmm")
        except Exception:
            _WINMM = False
    return _WINMM or None


def _get_kernel32() -> Any | None:
    global _KERNEL32
    if sys.platform != "win32":
        return None
    if _KERNEL32 is None:
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.GetPriorityClass.argtypes = [ctypes.c_void_p]
            k32.GetPriorityClass.restype = ctypes.c_uint32
            k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            k32.SetPriorityClass.restype = ctypes.c_int
            _KERNEL32 = k32
        except Exception:
            _KERNEL32 = False
    return _KERNEL32 or None


def acquire_high_res_timer(period_ms: int = 1) -> bool:
    """Request Windows 1 ms multimedia timer resolution (reference-counted)."""
    period = max(1, int(period_ms))
    winmm = _get_winmm()
    if winmm is None:
        return False
    with _TIMER_LOCK:
        count = _TIMER_REFCOUNTS.get(period, 0)
        if count == 0:
            try:
                res = int(winmm.timeBeginPeriod(ctypes.c_uint(period)))
            except Exception as exc:
                log.debug("timeBeginPeriod(%d) failed: %s", period, exc)
                return False
            if res != 0:
                log.debug("timeBeginPeriod(%d) returned error code %d", period, res)
                return False
        _TIMER_REFCOUNTS[period] = count + 1
        return True


def release_high_res_timer(period_ms: int = 1) -> None:
    """Release one reference to the Windows multimedia timer period."""
    period = max(1, int(period_ms))
    winmm = _get_winmm()
    if winmm is None:
        return
    with _TIMER_LOCK:
        count = _TIMER_REFCOUNTS.get(period, 0)
        if count <= 0:
            return
        if count == 1:
            _TIMER_REFCOUNTS.pop(period, None)
            try:
                winmm.timeEndPeriod(ctypes.c_uint(period))
            except Exception as exc:
                log.debug("timeEndPeriod(%d) failed: %s", period, exc)
        else:
            _TIMER_REFCOUNTS[period] = count - 1


def is_high_res_timer_active() -> bool:
    """Return True if a 1 ms OS timer resolution request is currently active."""
    with _TIMER_LOCK:
        return any(count > 0 for period, count in _TIMER_REFCOUNTS.items() if period <= 1)


def _cleanup_timers_at_exit() -> None:
    winmm = _get_winmm()
    if winmm is None:
        return
    with _TIMER_LOCK:
        periods = [p for p, c in _TIMER_REFCOUNTS.items() if c > 0]
        _TIMER_REFCOUNTS.clear()
    for period in periods:
        try:
            winmm.timeEndPeriod(ctypes.c_uint(period))
        except Exception:
            pass


atexit.register(_cleanup_timers_at_exit)


def boost_process_priority(
    priority_class: int = ABOVE_NORMAL_PRIORITY_CLASS,
) -> int | None:
    """Elevate the current Windows process priority; return previous class or None."""
    k32 = _get_kernel32()
    if k32 is None:
        return None
    try:
        handle = k32.GetCurrentProcess()
        prev = int(k32.GetPriorityClass(handle))
        if prev == 0:
            return None
        if prev == priority_class:
            return prev
        if k32.SetPriorityClass(handle, ctypes.c_uint32(priority_class)):
            return prev
    except Exception as exc:
        log.debug("SetPriorityClass(%#x) failed: %s", priority_class, exc)
    return None


def restore_process_priority(previous_class: int | None) -> None:
    """Restore a previously saved Windows process priority class."""
    if previous_class is None:
        return
    k32 = _get_kernel32()
    if k32 is None:
        return
    try:
        handle = k32.GetCurrentProcess()
        k32.SetPriorityClass(handle, ctypes.c_uint32(int(previous_class)))
    except Exception as exc:
        log.debug("Restore SetPriorityClass(%#x) failed: %s", previous_class, exc)


def configure_serial_buffers(
    serial_port: Any,
    *,
    rx_size: int = 131_072,
    tx_size: int = 16_384,
) -> bool:
    """Enlarge Windows serial driver RX/TX ring buffers when supported."""
    setter = getattr(serial_port, "set_buffer_size", None)
    if not callable(setter):
        return False
    try:
        setter(rx_size=int(rx_size), tx_size=int(tx_size))
        return True
    except Exception as exc:
        log.debug(
            "set_buffer_size(rx=%d, tx=%d) skipped: %s",
            rx_size,
            tx_size,
            exc,
        )
        return False


class RuntimeTuningScope:
    """Apply and cleanly restore OS timer, priority, and GC tuning for a run."""

    def __init__(
        self,
        *,
        timer_period_ms: int = 1,
        priority_class: int | None = ABOVE_NORMAL_PRIORITY_CLASS,
        gc_thresholds: tuple[int, int, int] | None = DEFAULT_GC_RECORDING_THRESHOLDS,
    ) -> None:
        self._timer_period_ms = timer_period_ms
        self._priority_class = priority_class
        self._gc_thresholds = gc_thresholds
        self._lock = threading.Lock()
        self._active = False
        self._timer_acquired = False
        self._prev_priority: int | None = None
        self._prev_gc_thresholds: tuple[int, int, int] | None = None

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def enter(self) -> None:
        with self._lock:
            if self._active:
                return
            self._active = True
            if self._timer_period_ms > 0:
                self._timer_acquired = acquire_high_res_timer(self._timer_period_ms)
            if self._priority_class is not None:
                self._prev_priority = boost_process_priority(self._priority_class)
            if self._gc_thresholds is not None:
                try:
                    self._prev_gc_thresholds = gc.get_threshold()
                    gc.set_threshold(*self._gc_thresholds)
                except Exception as exc:
                    log.debug("Could not raise GC thresholds: %s", exc)
                    self._prev_gc_thresholds = None

    def exit(self) -> None:
        with self._lock:
            if not self._active:
                return
            self._active = False
            if self._prev_gc_thresholds is not None:
                try:
                    gc.set_threshold(*self._prev_gc_thresholds)
                except Exception:
                    pass
                self._prev_gc_thresholds = None
            if self._prev_priority is not None:
                restore_process_priority(self._prev_priority)
                self._prev_priority = None
            if self._timer_acquired:
                release_high_res_timer(self._timer_period_ms)
                self._timer_acquired = False

    def __enter__(self) -> "RuntimeTuningScope":
        self.enter()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.exit()


@contextlib.contextmanager
def pause_gc_window() -> Iterator[None]:
    """Temporarily pause cyclic GC during a short critical response window."""
    was_enabled = gc.isenabled()
    if was_enabled:
        gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def collect_gc_iti(generation: int = 0) -> int:
    """Run a fast young-generation GC collection during an idle ITI gap."""
    try:
        return int(gc.collect(max(0, min(2, int(generation)))))
    except Exception:
        return 0
