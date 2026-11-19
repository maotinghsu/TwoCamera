"""Independent syringe and recording-marker schedulers sharing a Harp writer."""

from __future__ import annotations

import csv
import logging
import pathlib
import threading
import time
from collections.abc import Callable
from typing import Any

from .settings import LED0, LED1, P2_DO, P2_DIO, PulseTrainSettings, led_voltage_to_current_ma

log = logging.getLogger(__name__)
PULSE_COLUMNS = [
    "pulse_type", "rising_host_elapsed_s",
    "falling_host_elapsed_s", "actual_width_ms",
]


class PulseOutput:
    """Own one output's thread, cancellation, CSV and measured pulse state."""

    def __init__(
        self, channel: int, write_level: Callable[[int, bool], float | None], *,
        enabled: bool, width_s: float, delay_s: float = 0.0,
        interval_s: float = 10.0, marker_mode: bool | None = None,
    ) -> None:
        self.channel = channel
        self.label = {
            P2_DO: "P2 DO",
            P2_DIO: "P2 DIO",
            LED0: "LED0",
            LED1: "LED1",
        }.get(channel, f"P{channel}" if channel in (0, 1) else f"DO{channel}")
        self.marker_mode = channel == 3 if marker_mode is None else marker_mode
        self.enabled = enabled
        self.width_s = width_s
        self.delay_s = delay_s
        self.interval_s = interval_s
        self._write_level = write_level
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._pulse_lock = threading.Lock()
        self._file: Any = None
        self._writer: Any = None
        self._t0 = 0.0
        self._origin = 0.0
        self._deadline: float | None = None
        self._started = False
        self._final_attempted = False
        self._error = ""
        self._last_edges: tuple[float, float] | None = None
        self._state = "not_reached" if channel == 2 else "idle"
        self._counts = {"single": 0} if not self.marker_mode else {
            "start": 0, "periodic": 0, "stop": 0,
        }
        self._width_count = 0
        self._width_total = 0.0
        self._width_min: float | None = None
        self._width_max: float | None = None

    @property
    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "requested_single_delay_s": self.delay_s if self.channel == 2 else None,
                "requested_single_width_s": self.width_s if self.channel == 2 else None,
                "requested_pulse_width_ms": self.width_s * 1000 if self.channel != 2 else None,
                "requested_interval_s": self.interval_s if self.marker_mode else None,
                "marker_mode": self.marker_mode,
                "pulse_counts": dict(self._counts),
                "pulse_total": sum(self._counts.values()),
                "state": self._state,
                "single_status": self._state if self.channel == 2 else None,
                "error": self._error,
                "width_stats_ms": {
                    "count": self._width_count,
                    "minimum": self._width_min,
                    "maximum": self._width_max,
                    "mean": self._width_total / self._width_count if self._width_count else None,
                },
            }

    def open_log(self, path: pathlib.Path, *, t0: float) -> None:
        self._t0 = t0
        if not self.enabled:
            return
        try:
            self._file = path.open("w", newline="", encoding="utf-8")
            self._writer = csv.writer(self._file)
            self._writer.writerow(PULSE_COLUMNS)
            self._file.flush()
        except Exception as exc:
            self._record_error(exc)
            raise

    def start(self, *, origin: float, deadline: float | None) -> None:
        if not self.enabled:
            return
        if self._started:
            raise RuntimeError(f"{self.label} scheduler is already active")
        self._origin = origin
        self._deadline = deadline
        # Each recording owns fresh output objects. Never erase a cancellation
        # requested by window closure while startup is still in progress.
        if self.channel == 2 and self._stop.is_set():
            return
        self._started = True
        if self.marker_mode:
            # The complete start marker is part of atomic recording startup.
            self._emit("start")
            self._state = "running"
            target = self._marker_loop
        else:
            self._state = "waiting"
            target = self._single_loop
        self._thread = threading.Thread(
            target=target, name=f"harp-do{self.channel}", daemon=True
        )
        self._thread.start()

    def request_stop(self) -> None:
        self._stop.set()

    def arm_trials(self, *, origin: float) -> None:
        """Allow repeated externally scheduled pulses, without a single timer."""
        self._origin = origin
        self._started = True
        self._state = "waiting"

    def set_deadline(self, deadline: float) -> None:
        self._deadline = deadline

    def trial_pulse(self) -> dict[str, Any]:
        self._last_edges = None
        completed = self._emit("single", interruptible=True)
        self._state = "completed" if completed else "truncated"
        return {"completed": completed, "edges": self._last_edges}

    def rising_permitted(self) -> bool:
        """Do not retry a delayed HIGH after Stop or the recording endpoint."""
        if not self._started:
            return True  # Preview's explicit test pulse owns its cancellation.
        if not self.marker_mode and self._stop.is_set():
            return False
        return self._deadline is None or time.perf_counter() < self._deadline

    def cancel(self) -> None:
        self.request_stop()
        self._join()
        if self.channel == 2 and self._state == "waiting":
            self._state = "not_reached"

    def _join(self) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        self._thread = None

    def finish_markers(self, *, send_final: bool, deadline: float | None = None) -> None:
        self.cancel()
        if (
            send_final and self.enabled and self._started
            and not self._final_attempted
        ):
            self._final_attempted = True
            if deadline is not None:
                self.wait_until(deadline - self.width_s)
            try:
                self._emit("stop", end_perf=deadline)
            finally:
                self._started = False
        if not self._error:
            self._state = "stopped"
        self._started = False

    @staticmethod
    def wait_until(deadline: float, stop: threading.Event | None = None) -> bool:
        """Wait to an absolute deadline, yielding the GIL near the edge."""
        while True:
            if stop is not None and stop.is_set():
                return False
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return True
            if remaining > 0.002:
                if stop is None:
                    time.sleep(remaining - 0.002)
                elif stop.wait(remaining - 0.002):
                    return False
            else:
                time.sleep(0)

    def _single_loop(self) -> None:
        due = self._origin + self.delay_s
        if self._deadline is not None and due >= self._deadline:
            self._state = "not_reached"
            return
        if not self.wait_until(due, self._stop):
            self._state = "not_reached"
            return
        try:
            completed = self._emit(
                "single", interruptible=True, end_perf=self._deadline
            )
            self._state = "completed" if completed else (
                "truncated" if self._counts["single"] else "not_reached"
            )
        except Exception:
            # _emit records and clears a failed channel; other outputs continue.
            self._stop.set()

    def _marker_loop(self) -> None:
        occurrence = 1
        while not self._stop.is_set():
            due = self._origin + occurrence * self.interval_s
            final_start = (
                self._deadline - self.width_s if self._deadline is not None else None
            )
            if final_start is not None and due + self.width_s > final_start:
                return
            if not self.wait_until(due, self._stop):
                return
            now = time.perf_counter()
            # Do not start a late marker inside the final marker's window.
            final_start = self._deadline - self.width_s if self._deadline is not None else None
            if final_start is not None and now + self.width_s > final_start:
                return
            try:
                self._emit("periodic")
            except Exception:
                self._stop.set()
                return
            occurrence += 1
            now = time.perf_counter()
            while self._origin + occurrence * self.interval_s <= now:
                occurrence += 1

    def _emit(
        self, pulse_type: str, *, interruptible: bool = False,
        end_perf: float | None = None,
    ) -> bool:
        with self._pulse_lock:
            if pulse_type == "periodic" and self._stop.is_set():
                return False
            if interruptible and (
                self._stop.is_set()
                or (end_perf is not None and time.perf_counter() >= end_perf)
            ):
                return False
            rising: float | None = None
            falling: float | None = None
            failure: Exception | None = None
            completed = False
            try:
                sent = self._write_level(self.channel, True)
                rising = time.perf_counter() if sent is None else sent
                if not self.marker_mode:
                    self._state = "high"
                nominal_end = rising + self.width_s
                target = min(nominal_end, end_perf) if end_perf is not None else nominal_end
                uninterrupted = self.wait_until(target, self._stop if interruptible else None)
                sent = self._write_level(self.channel, False)
                falling = time.perf_counter() if sent is None else sent
                completed = uninterrupted and (
                    end_perf is None or nominal_end <= end_perf
                )
            except Exception as exc:
                failure = exc
                try:
                    sent = self._write_level(self.channel, False)
                    falling = time.perf_counter() if sent is None else sent
                except Exception as low_exc:
                    self._record_error(low_exc)
                self._record_error(exc)
            if rising is not None and falling is not None:
                try:
                    self._log_pulse(pulse_type, rising, falling)
                except Exception as exc:
                    failure = failure or exc
                    self._record_error(exc)
            if failure is not None:
                raise failure
            return completed

    def _log_pulse(self, pulse_type: str, rising: float, falling: float) -> None:
        if self._writer is None or self._file is None:
            raise RuntimeError(f"{self.label} pulse log is not open")
        width_ms = (falling - rising) * 1000
        with self._lock:
            index = sum(self._counts.values())
        self._writer.writerow([
            pulse_type, f"{rising - self._t0:.6f}",
            f"{falling - self._t0:.6f}", f"{width_ms:.3f}",
        ])
        self._file.flush()
        self._last_edges = (rising, falling)
        with self._lock:
            self._counts[pulse_type] += 1
            self._width_count += 1
            self._width_total += width_ms
            self._width_min = width_ms if self._width_min is None else min(self._width_min, width_ms)
            self._width_max = width_ms if self._width_max is None else max(self._width_max, width_ms)
        log.info("%s %s pulse %d at %.6f s (%.3f ms)",
                 self.label, pulse_type, index, rising - self._t0, width_ms)

    def _record_error(self, exc: Exception) -> None:
        with self._lock:
            message = str(exc)
            if message not in self._error:
                self._error = "; ".join(filter(None, (self._error, message)))
            self._state = "error"
        log.warning("%s output error: %s", self.label, exc)

    def close(self) -> None:
        self.cancel()
        if self._file is not None:
            try:
                self._file.flush()
            except Exception as exc:
                self._record_error(exc)
            finally:
                try:
                    self._file.close()
                except Exception as exc:
                    self._record_error(exc)
                self._file = None
                self._writer = None


OPTICAL_PULSE_COLUMNS = [
    "trial_index", "pulse_index", "scheduled_host_elapsed_s",
    "requested_width_ms", "requested_interval_s", "rising_host_elapsed_s",
    "falling_host_elapsed_s", "host_width_ms", "status", "error",
]


class PulseTrainOutput(PulseOutput):
    """Cancellable finite train; a late edge extends, never compresses, the train."""

    def __init__(self, channel: str, write_level, profile: PulseTrainSettings):
        super().__init__(channel, write_level, enabled=profile.enabled,
                         width_s=profile.width_ms / 1000, marker_mode=False)
        self.profile = profile
        self._trial_index = self._pulse_index = 0

    @property
    def diagnostics(self):
        return {
            **super().diagnostics,
            "trial_index": self._trial_index,
            "pulse_index": self._pulse_index,
            "pulses_per_trial": self.profile.pulse_count,
            "voltage_v": float(self.profile.voltage_v),
            "current_ma": (
                led_voltage_to_current_ma(self.profile.voltage_v)
                if self.channel in (LED0, LED1)
                else None
            ),
        }

    def open_log(self, path: pathlib.Path, *, t0: float) -> None:
        self._t0 = t0
        if self.enabled:
            self._file = path.open("w", newline="", encoding="utf-8")
            self._writer = csv.writer(self._file)
            self._writer.writerow(OPTICAL_PULSE_COLUMNS)
            self._file.flush()

    def _log_pulse(self, pulse_type, rising, falling):
        # The train writes the row after _emit returns its completion status.
        self._last_edges = (rising, falling)
        width = (falling - rising) * 1000
        with self._lock:
            self._counts["single"] += 1
            self._width_count += 1
            self._width_total += width
            self._width_min = width if self._width_min is None else min(width, self._width_min)
            self._width_max = width if self._width_max is None else max(width, self._width_max)

    def trial_train(self, *, trial_index: int, scheduled_start: float) -> dict[str, Any]:
        self._trial_index = trial_index
        first = last = None
        due = scheduled_start
        completed = False
        self._state = "running"
        for index in range(1, self.profile.pulse_count + 1):
            self._pulse_index = index
            if not self.wait_until(due, self._stop):
                break
            self._last_edges = None
            failure = None
            try:
                completed = self._emit("single", interruptible=True)
            except Exception as exc:
                failure = exc
                completed = False
            rising, falling = self._last_edges or (None, None)
            status = "error" if failure else "completed" if completed else "cancelled"
            try:
                if self._writer is None:
                    raise RuntimeError(f"{self.label} pulse log is not open")
                self._writer.writerow([
                    trial_index, index, f"{due - self._t0:.6f}", self.profile.width_ms,
                    self.profile.interval_s,
                    f"{rising - self._t0:.6f}" if rising is not None else "",
                    f"{falling - self._t0:.6f}" if falling is not None else "",
                    f"{(falling - rising) * 1000:.3f}" if rising is not None else "",
                    status, str(failure or ""),
                ])
                self._file.flush()
            except Exception as exc:
                self._record_error(exc)
                raise
            if rising is not None:
                first = rising if first is None else first
                last = falling
            if failure:
                raise failure
            if not completed:
                break
            # Always preserve the requested LOW duration after an acknowledged
            # falling edge, even if a slow reply made this pulse too long.
            due = falling + max(0.002, self.profile.interval_s - self.width_s)
        completed = completed and not self._stop.is_set() and self._pulse_index == self.profile.pulse_count
        self._state = "completed" if completed else "cancelled"
        return {"completed": completed, "edges": (first, last) if first is not None else None}


class MirroredPulseOutput(PulseOutput):
    """One timed operation and one transport command per edge for two lines."""

    def __init__(self, channel, write_level, *, mirror: PulseOutput, width_s: float,
                 record_pulses: bool = True, stop_event: threading.Event | None = None):
        super().__init__(channel, write_level, enabled=True, width_s=width_s)
        self.mirror = mirror
        self._record_pulses = record_pulses
        if stop_event is not None:
            self._stop = stop_event

    def trial_pulse(self) -> dict[str, Any]:
        try:
            return super().trial_pulse()
        finally:
            self.mirror._state = self._state

    def _log_pulse(self, pulse_type: str, rising: float, falling: float) -> None:
        if not self._record_pulses:
            self._last_edges = (rising, falling)
            return
        # Both logs describe the same serial transactions, not two schedulers.
        # Attempt both writes even if one disk write fails.
        failure = None
        for output in (self, self.mirror):
            if not output.enabled:
                continue
            try:
                PulseOutput._log_pulse(output, pulse_type, rising, falling)
            except Exception as exc:
                failure = failure or exc
        if failure is not None:
            raise failure

    def _record_error(self, exc: Exception) -> None:
        super()._record_error(exc)
        self.mirror._record_error(exc)
