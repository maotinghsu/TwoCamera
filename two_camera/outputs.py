"""Independent syringe and recording-marker schedulers sharing a Harp writer."""

from __future__ import annotations

import csv
import logging
import pathlib
import threading
import time
from collections.abc import Callable
from typing import Any

from .runtime_tuning import is_high_res_timer_active
from .settings import (
    B2_DO0,
    B2_DO1,
    B2_DO2,
    B2_DO3,
    B2_PWM_LABELS,
    LED0,
    LED1,
    P2_DIO,
    P2_DO,
    PulseTrainSettings,
    PwmBurstSettings,
    led_voltage_to_current_ma,
)

log = logging.getLogger(__name__)
PULSE_COLUMNS = [
    "pulse_type", "rising_host_elapsed_s",
    "falling_host_elapsed_s", "actual_width_ms",
]


class PulseCancelledBeforeSend(Exception):
    """Raised when a rising edge is cancelled before any byte is written."""


class PulseOutput:
    """Own one output's thread, cancellation, CSV and measured pulse state."""

    def __init__(
        self, channel: int | str, write_level: Callable[[int | str, bool], float | None], *,
        enabled: bool, width_s: float, delay_s: float = 0.0,
        interval_s: float = 10.0, marker_mode: bool | None = None,
        hardware_pulse: bool = False,
        hardware_pwm: bool = False,
        pwm_frequency_hz: int | None = None,
        pwm_duty_cycle_pct: int | None = None,
        write_pwm_state: Callable[[bool], float | None] | None = None,
    ) -> None:
        self.channel = channel
        self.label = {
            "do0": "DO0",
            "do1": "DO1",
            P2_DO: "P2 DO",
            P2_DIO: "P2 DIO",
            LED0: "LED0",
            LED1: "LED1",
            **B2_PWM_LABELS,
        }.get(channel, f"P{channel}" if channel in (0, 1) else f"DO{channel}")
        self.marker_mode = channel == 3 if marker_mode is None else marker_mode
        self.enabled = enabled
        self.width_s = width_s
        self.delay_s = delay_s
        self.interval_s = interval_s
        self.hardware_pulse = bool(hardware_pulse)
        self.hardware_pwm = bool(hardware_pwm and write_pwm_state is not None)
        self.pwm_frequency_hz = int(pwm_frequency_hz) if pwm_frequency_hz is not None else None
        self.pwm_duty_cycle_pct = int(pwm_duty_cycle_pct) if pwm_duty_cycle_pct is not None else None
        self._write_level = write_level
        self._write_pwm_state = write_pwm_state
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
        self._pwm_start_perf: float | None = None
        self._state = "not_reached" if channel == 2 else "idle"
        self._counts = {"single": 0} if not self.marker_mode else {
            "start": 0, "periodic": 0, "stop": 0,
        }
        self._started_pulses = 0
        self._width_count = 0
        self._width_total = 0.0
        self._width_min: float | None = None
        self._width_max: float | None = None

    @property
    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            timing_mode = (
                "hardware_pwm"
                if self.hardware_pwm
                else ("hardware_pulse" if self.hardware_pulse else "pc_timed")
            )
            diag = {
                "enabled": self.enabled,
                "timing_mode": timing_mode,
                "requested_single_delay_s": self.delay_s if self.channel == 2 else None,
                "requested_single_width_s": self.width_s if self.channel == 2 else None,
                "requested_pulse_width_ms": self.width_s * 1000 if self.channel != 2 else None,
                "requested_interval_s": self.interval_s if self.marker_mode else None,
                "marker_mode": self.marker_mode,
                "pulse_counts": dict(self._counts),
                "pulse_total": sum(self._counts.values()),
                "started_pulses": self._started_pulses,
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
            if self.hardware_pwm:
                diag["pwm_frequency_hz"] = self.pwm_frequency_hz
                diag["pwm_duty_cycle_pct"] = self.pwm_duty_cycle_pct
            return diag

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
        if self.marker_mode and self.hardware_pwm and self._write_pwm_state is not None:
            sent = self._write_pwm_state(True)
            rising = time.perf_counter() if sent is None else sent
            self._pwm_start_perf = rising
            self._state = "running"
            self._log_pulse("start", rising, rising + self.width_s)
            return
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
        if self.marker_mode and self.hardware_pwm and self._write_pwm_state is not None:
            if self._started and not self._final_attempted:
                self._final_attempted = True
                try:
                    if send_final and deadline is not None:
                        self.wait_until(deadline)
                    sent_stop = self._write_pwm_state(False)
                    stop_perf = time.perf_counter() if sent_stop is None else sent_stop
                    if self._pwm_start_perf is not None and self.pwm_frequency_hz:
                        self._log_pwm_periodic_cycles(
                            self._pwm_start_perf,
                            stop_perf,
                            period_s=1.0 / float(self.pwm_frequency_hz),
                        )
                except Exception as exc:
                    self._record_error(exc)
                finally:
                    self._started = False
            if not self._error:
                self._state = "stopped"
            self._started = False
            return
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
    def wait_until(
        deadline: float,
        stop: threading.Event | None = None,
        *,
        spin_margin_s: float = 0.002,
    ) -> bool:
        """Wait to an absolute deadline, yielding the GIL near the edge."""
        margin = max(0.002, float(spin_margin_s))
        while True:
            if stop is not None and stop.is_set():
                return False
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return True
            if remaining > margin:
                if stop is None:
                    time.sleep(remaining - margin)
                elif stop.wait(remaining - margin):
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
                with self._lock:
                    self._started_pulses += 1
                if not self.marker_mode:
                    self._state = "high"
                nominal_end = rising + self.width_s
                target = min(nominal_end, end_perf) if end_perf is not None else nominal_end
                uninterrupted = self.wait_until(target, self._stop if interruptible else None)
                if self.hardware_pulse and uninterrupted and (end_perf is None or nominal_end <= end_perf):
                    falling = nominal_end
                    completed = True
                else:
                    sent = self._write_level(self.channel, False)
                    falling = time.perf_counter() if sent is None else sent
                    completed = uninterrupted and (
                        end_perf is None or nominal_end <= end_perf
                    )
            except PulseCancelledBeforeSend:
                return False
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

    def _log_pwm_periodic_cycles(
        self,
        start_perf: float,
        stop_perf: float,
        *,
        period_s: float,
    ) -> None:
        """Batch-write reconstructed hardware PWM cycles with one flush and one log entry."""
        if self._writer is None or self._file is None:
            raise RuntimeError(f"{self.label} pulse log is not open")
        rows: list[list[str]] = []
        width_total = 0.0
        width_min: float | None = None
        width_max: float | None = None
        last_edges: tuple[float, float] | None = None
        index = 1
        while True:
            rise = start_perf + index * period_s
            if rise >= stop_perf - 1e-6:
                break
            fall = min(rise + self.width_s, stop_perf)
            width_ms = (fall - rise) * 1000.0
            rows.append([
                "periodic",
                f"{rise - self._t0:.6f}",
                f"{fall - self._t0:.6f}",
                f"{width_ms:.3f}",
            ])
            width_total += width_ms
            width_min = width_ms if width_min is None else min(width_min, width_ms)
            width_max = width_ms if width_max is None else max(width_max, width_ms)
            last_edges = (rise, fall)
            index += 1
        if not rows:
            return
        self._writer.writerows(rows)
        self._file.flush()
        self._last_edges = last_edges
        count = len(rows)
        with self._lock:
            self._counts["periodic"] += count
            self._width_count += count
            self._width_total += width_total
            if width_min is not None:
                self._width_min = (
                    width_min if self._width_min is None else min(self._width_min, width_min)
                )
            if width_max is not None:
                self._width_max = (
                    width_max if self._width_max is None else max(self._width_max, width_max)
                )
        log.info(
            "%s hardware PWM logged %d periodic pulse(s) through %.6f s",
            self.label,
            count,
            stop_perf - self._t0,
        )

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

    def __init__(
        self,
        channel: str,
        write_level,
        profile: PulseTrainSettings,
        *,
        hardware_pulse: bool = False,
    ):
        self.hardware_pulse = bool(hardware_pulse)
        self.hardware_pulse_ms = int(round(profile.width_ms)) if self.hardware_pulse else None
        width_s = (
            self.hardware_pulse_ms / 1000.0
            if self.hardware_pulse_ms is not None
            else profile.width_ms / 1000
        )
        super().__init__(channel, write_level, enabled=profile.enabled,
                         width_s=width_s, marker_mode=False,
                         hardware_pulse=self.hardware_pulse)
        self.profile = profile
        self._trial_index = self._pulse_index = 0

    @property
    def diagnostics(self):
        return {
            **super().diagnostics,
            "timing_mode": "hardware_pulse" if self.hardware_pulse else "pc_timed",
            "hardware_pulse_ms": self.hardware_pulse_ms,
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

    def _emit_hardware_pulse(
        self,
        *,
        interruptible: bool = True,
        end_perf: float | None = None,
    ) -> bool:
        with self._pulse_lock:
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
                with self._lock:
                    self._started_pulses += 1
                self._state = "high"
                nominal_end = rising + self.width_s
                target = min(nominal_end, end_perf) if end_perf is not None else nominal_end
                uninterrupted = self.wait_until(
                    target, self._stop if interruptible else None
                )
                if uninterrupted and (end_perf is None or nominal_end <= end_perf):
                    falling = nominal_end
                    completed = True
                else:
                    sent = self._write_level(self.channel, False)
                    falling = time.perf_counter() if sent is None else sent
                    completed = False
            except PulseCancelledBeforeSend:
                return False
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
                    self._log_pulse("single", rising, falling)
                except Exception as exc:
                    failure = failure or exc
                    self._record_error(exc)
            if failure is not None:
                raise failure
            return completed

    def trial_train(self, *, trial_index: int, scheduled_start: float) -> dict[str, Any]:
        self._trial_index = trial_index
        first = last = None
        due = scheduled_start
        completed = False
        self._state = "running"
        for index in range(1, self.profile.pulse_count + 1):
            self._pulse_index = index
            if self.hardware_pulse:
                margin = 0.003 if is_high_res_timer_active() else 0.015
                waited = self.wait_until(due, self._stop, spin_margin_s=margin)
            else:
                waited = self.wait_until(due, self._stop)
            if not waited:
                break
            self._last_edges = None
            failure = None
            try:
                if self.hardware_pulse:
                    completed = self._emit_hardware_pulse(interruptible=True)
                else:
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
            if self.hardware_pulse:
                due = max(first + index * self.profile.interval_s, falling + 0.002)
            else:
                # Always preserve the requested LOW duration after an acknowledged
                # falling edge, even if a slow reply made this pulse too long.
                due = falling + max(0.002, self.profile.interval_s - self.width_s)
        completed = completed and not self._stop.is_set() and self._pulse_index == self.profile.pulse_count
        self._state = "completed" if completed else "cancelled"
        return {"completed": completed, "edges": (first, last) if first is not None else None}


class PwmBurstOutput(PulseOutput):
    """Hardware-timed finite PWM burst on secondary Harp Behavior DO0–DO3."""

    def __init__(
        self,
        write_pwm: Callable[[bool], float | None],
        profile: PwmBurstSettings,
        *,
        channel: str = B2_DO2,
    ) -> None:
        super().__init__(
            channel,
            write_pwm,
            enabled=profile.enabled,
            width_s=profile.width_ms / 1000.0,
            marker_mode=False,
            hardware_pwm=True,
            pwm_frequency_hz=profile.frequency_hz,
            pwm_duty_cycle_pct=profile.duty_cycle_pct,
            write_pwm_state=write_pwm,
        )
        self.profile = profile
        self._trial_index = 0
        self._pulse_index = 0

    @property
    def diagnostics(self) -> dict[str, Any]:
        return {
            **super().diagnostics,
            "channel": self.channel,
            "timing_mode": "hardware_pwm_burst",
            "port": self.profile.port,
            "frequency_hz": self.profile.frequency_hz,
            "duty_cycle_pct": self.profile.duty_cycle_pct,
            "burst_ms": self.profile.burst_ms,
            "trial_index": self._trial_index,
            "pulse_index": self._pulse_index,
            "pulses_per_trial": self.profile.pulse_count,
        }

    def open_log(self, path: pathlib.Path, *, t0: float) -> None:
        self._t0 = t0
        if self.enabled:
            self._file = path.open("w", newline="", encoding="utf-8")
            self._writer = csv.writer(self._file)
            self._writer.writerow(OPTICAL_PULSE_COLUMNS)
            self._file.flush()

    def trial_burst(self, *, trial_index: int, scheduled_start: float) -> dict[str, Any]:
        self._trial_index = trial_index
        self._pulse_index = 0
        self._state = "running"
        margin = 0.003 if is_high_res_timer_active() else 0.015
        if not self.wait_until(scheduled_start, self._stop, spin_margin_s=margin):
            self._state = "cancelled"
            return {"completed": False, "edges": None}
        rising: float | None = None
        cancel_perf: float | None = None
        failure: Exception | None = None
        completed = False
        with self._pulse_lock:
            if self._stop.is_set():
                self._state = "cancelled"
                return {"completed": False, "edges": None}
            try:
                sent = self._write_level(True)
                rising = time.perf_counter() if sent is None else sent
                with self._lock:
                    self._started_pulses += 1
                self._state = "high"
                burst_end = rising + self.profile.burst_ms / 1000.0
                uninterrupted = self.wait_until(burst_end, self._stop)
                if uninterrupted:
                    completed = True
                else:
                    sent_stop = self._write_level(False)
                    cancel_perf = time.perf_counter() if sent_stop is None else sent_stop
                    completed = False
            except Exception as exc:
                failure = exc
                try:
                    sent_stop = self._write_level(False)
                    cancel_perf = time.perf_counter() if sent_stop is None else sent_stop
                except Exception as low_exc:
                    self._record_error(low_exc)
                self._record_error(exc)

        last_recorded_fall: float | None = None
        try:
            if self._writer is None or self._file is None:
                raise RuntimeError(f"{self.label} pulse log is not open")
            if rising is None:
                self._writer.writerow([
                    trial_index,
                    1,
                    f"{scheduled_start - self._t0:.6f}",
                    f"{self.profile.width_ms:.3f}",
                    f"{self.profile.interval_s:.6f}",
                    "",
                    "",
                    "",
                    "error",
                    str(failure or ""),
                ])
                self._file.flush()
            else:
                width_s = self.profile.width_ms / 1000.0
                interval_s = self.profile.interval_s
                for idx in range(1, self.profile.pulse_count + 1):
                    p_sched = scheduled_start + (idx - 1) * interval_s
                    p_rise = rising + (idx - 1) * interval_s
                    p_fall = p_rise + width_s
                    if cancel_perf is not None and p_rise >= cancel_perf:
                        break
                    if cancel_perf is not None and p_fall > cancel_perf:
                        p_fall = cancel_perf
                        row_status = "error" if failure else "cancelled"
                    else:
                        row_status = (
                            "error"
                            if failure
                            else (
                                "completed"
                                if (completed or (cancel_perf is not None and p_fall <= cancel_perf))
                                else "cancelled"
                            )
                        )
                    width_ms = (p_fall - p_rise) * 1000.0
                    self._pulse_index = idx
                    last_recorded_fall = p_fall
                    with self._lock:
                        self._counts["single"] += 1
                        self._width_count += 1
                        self._width_total += width_ms
                        self._width_min = width_ms if self._width_min is None else min(width_ms, self._width_min)
                        self._width_max = width_ms if self._width_max is None else max(width_ms, self._width_max)
                    self._writer.writerow([
                        trial_index,
                        idx,
                        f"{p_sched - self._t0:.6f}",
                        f"{self.profile.width_ms:.3f}",
                        f"{interval_s:.6f}",
                        f"{p_rise - self._t0:.6f}",
                        f"{p_fall - self._t0:.6f}",
                        f"{width_ms:.3f}",
                        row_status,
                        str(failure or ""),
                    ])
                self._file.flush()
        except Exception as exc:
            self._record_error(exc)
            raise
        if failure is not None:
            raise failure
        self._state = "completed" if completed else "cancelled"
        return {"completed": completed, "edges": (rising, last_recorded_fall or rising)}


class MirroredPulseOutput(PulseOutput):
    """One timed operation and one transport command per edge for two lines."""

    def __init__(self, channel, write_level, *, mirror: PulseOutput, width_s: float,
                 record_pulses: bool = True, stop_event: threading.Event | None = None,
                 hardware_pulse: bool = False):
        super().__init__(channel, write_level, enabled=True, width_s=width_s,
                         hardware_pulse=hardware_pulse)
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
