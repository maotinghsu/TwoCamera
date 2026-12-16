"""Serialized preview/recording lifecycle controller for the Qt GUI."""

from __future__ import annotations

import datetime as dt
import enum
import inspect
import logging
import queue
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from PySide6 import QtCore

from .alignment import align_session_outputs
from .camera_process import SubprocessCameraRecorder
from .cameras import CameraSpec, SpinnakerRecorder
from .harp import HarpCameraController, HarpPulseTester, PULSE_WIDTH_REGISTERS, output_label
from .runtime_tuning import RuntimeTuningScope
from .session import RecordingSession
from .settings import (
    B2_DO2,
    B2_PWM_CHANNELS,
    B2_PWM_LABELS,
    LED0,
    LED1,
    LED_MAX_VOLTAGE_V,
    LED_MIN_VOLTAGE_V,
    OPTICAL_CHANNELS,
    P2_DIO,
    P2_DO,
    PROGRAM_OPTICAL,
    PROGRAM_SOUND,
    PiezoSettings,
    PwmBurstSettings,
    RecorderSettings,
    config_path,
    do3_pwm_params,
    hw_pulse_width_ms,
)
from .sound import SoundCard
from .taskdesigner import CustomTaskRunner
from .trials import TrialCoordinator, play_sound_with_optional_do3
from .behavior.runner import BehavioralRunner

log = logging.getLogger(__name__)
CAMERA_FRAME_TIMEOUT_S = 2.0


class ControllerState(str, enum.Enum):
    IDLE = "idle"
    STARTING_PREVIEW = "starting_preview"
    PREVIEWING = "previewing"
    STARTING_RECORDING = "starting_recording"
    RECORDING = "recording"
    STOPPING = "stopping"
    TESTING_OUTPUT = "testing_output"
    ERROR = "error"


CameraFactory = Callable[..., SpinnakerRecorder]
HarpFactory = Callable[..., HarpCameraController]
PulseTestFactory = Callable[..., HarpPulseTester]
SessionFactory = Callable[[RecorderSettings], RecordingSession]


class RecordingController(QtCore.QObject):
    """Own hardware on one worker thread and expose safe Qt signals."""

    state_changed = QtCore.Signal(str)
    status_message = QtCore.Signal(str)
    warning_message = QtCore.Signal(str)
    error_message = QtCore.Signal(str)
    recording_started = QtCore.Signal(str)
    recording_stopped = QtCore.Signal(object)

    def __init__(
        self,
        *,
        camera_factory: CameraFactory = SpinnakerRecorder,
        harp_factory: HarpFactory = HarpCameraController,
        pulse_test_factory: PulseTestFactory = HarpPulseTester,
        session_factory: SessionFactory = RecordingSession,
        sound_factory: Callable[..., SoundCard] = SoundCard,
        use_camera_subprocess: bool = True,
        parent: QtCore.QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._camera_factory = camera_factory
        self._harp_factory = harp_factory
        self._pulse_test_factory = pulse_test_factory
        self._session_factory = session_factory
        self._sound_factory = sound_factory
        self._use_camera_subprocess = bool(use_camera_subprocess)
        self._runtime_tuning = RuntimeTuningScope()
        self._sound: SoundCard | None = None
        self._trials: TrialCoordinator | BehavioralRunner | CustomTaskRunner | None = None
        self._commands: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._state_lock = threading.Lock()
        self._state = ControllerState.IDLE
        self._capture: SpinnakerRecorder | None = None
        self._harp: HarpCameraController | None = None
        self._secondary_harp: HarpCameraController | None = None
        self._session: RecordingSession | None = None
        self._session_t0: float | None = None
        self._recording_started_perf: float | None = None
        self._recording_started_wall: dt.datetime | None = None
        self._auto_stop_timer: threading.Timer | None = None
        self._automatic_stop_perf: float | None = None
        self._shutdown_complete = threading.Event()
        self._shutdown_requested = False
        self._startup_stop = threading.Event()
        self._pulse_test_stop = threading.Event()
        self._pulse_test_return_state = ControllerState.IDLE
        self._worker = threading.Thread(
            target=self._command_loop,
            name="recorder-lifecycle",
            daemon=True,
        )
        self._worker.start()

    @property
    def state(self) -> ControllerState:
        with self._state_lock:
            return self._state

    @property
    def elapsed_recording_s(self) -> float:
        started = self._recording_started_perf
        if started is None:
            return 0.0
        return max(0.0, time.perf_counter() - started)

    def capture_snapshot(self) -> dict[int, dict[str, Any]]:
        with self._state_lock:
            capture = self._capture
        if capture is None:
            return {}
        try:
            return capture.preview_snapshot()
        except Exception:
            log.exception("Could not read camera preview snapshot")
            return {}

    def harp_snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            harp = self._harp
            secondary_harp = self._secondary_harp
        if harp is None and secondary_harp is None:
            return {}
        if harp is not None:
            diagnostics = getattr(harp, "diagnostics", None)
            if diagnostics is not None:
                result = dict(diagnostics)
            else:
                result = {
                    "pulse_counts": dict(getattr(harp, "pulse_counts", {})),
                    "parsed_frames": 0,
                    "parsed_addresses": {},
                    "parser_errors": getattr(harp, "parser_errors", 0),
                    "reader_error": getattr(harp, "reader_error", ""),
                    "do2": {}, "do3": {},
                    "piezo": {
                        "enabled": False,
                        "sample_count": 0,
                        "effective_rate_hz": 0.0,
                        "error": "",
                    },
                }
        else:
            result = {
                "pulse_counts": {},
                "parsed_frames": 0,
                "parsed_addresses": {},
                "parser_errors": 0,
                "reader_error": "",
                "do2": {},
                "do3": {},
                "piezo": {
                    "enabled": False,
                    "sample_count": 0,
                    "effective_rate_hz": 0.0,
                    "error": "",
                },
            }
        if secondary_harp is not None:
            sec_diag = dict(getattr(secondary_harp, "diagnostics", None) or {})
            if sec_diag:
                result["secondary"] = sec_diag
                for ch in B2_PWM_CHANNELS:
                    if ch in sec_diag:
                        result[ch] = dict(sec_diag[ch])
            sec_counts = sec_diag.get(
                "pulse_counts", getattr(secondary_harp, "pulse_counts", {})
            )
            if isinstance(sec_counts, Mapping):
                merged = dict(result.get("pulse_counts", {}))
                for ch, count in sec_counts.items():
                    merged[ch] = merged.get(ch, 0) + count
                result["pulse_counts"] = merged
        result["trials"] = self._trials.diagnostics if self._trials is not None else {}
        result["sound"] = self._sound.diagnostics if self._sound is not None else {}
        return result

    def _read_piezo_snapshot(
        self, harp: HarpCameraController | None, *, max_points: int | None = None
    ) -> dict[str, Any]:
        if harp is None:
            return {
                "enabled": False,
                "sample_count": 0,
                "effective_rate_hz": 0.0,
                "last_voltage_v": None,
                "times": (),
                "volts": (),
                "error": "",
            }
        snapshot = getattr(harp, "piezo_snapshot", None)
        if snapshot is None:
            diagnostics = dict(getattr(harp, "diagnostics", None) or {}).get("piezo", {})
            return dict(diagnostics)
        try:
            if max_points is not None:
                params = inspect.signature(snapshot).parameters
                if "max_points" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in params.values()
                ):
                    return dict(snapshot(max_points=max_points))
            return dict(snapshot())
        except Exception:
            log.exception("Could not read Piezo preview snapshot")
            return {
                "enabled": True,
                "sample_count": 0,
                "effective_rate_hz": 0.0,
                "last_voltage_v": None,
                "times": (),
                "volts": (),
                "error": "Could not read Piezo trace",
            }

    def piezo_sample_count(self) -> int | None:
        """Return the current primary Piezo sample count without copying trace arrays."""
        with self._state_lock:
            harp = self._harp
        if harp is None:
            return None
        count = getattr(harp, "piezo_sample_count", None)
        return int(count) if isinstance(count, int) else None

    def secondary_piezo_sample_count(self) -> int | None:
        """Return the current secondary Piezo sample count without copying trace arrays."""
        with self._state_lock:
            secondary_harp = self._secondary_harp
        if secondary_harp is None:
            return None
        count = getattr(secondary_harp, "piezo_sample_count", None)
        return int(count) if isinstance(count, int) else None

    def piezo_snapshot(self, *, max_points: int | None = None) -> dict[str, Any]:
        """Return a bounded live primary Piezo trace without blocking the GUI."""
        with self._state_lock:
            harp = self._harp
        return self._read_piezo_snapshot(harp, max_points=max_points)

    def secondary_piezo_snapshot(self, *, max_points: int | None = None) -> dict[str, Any]:
        """Return a bounded live secondary Piezo (B2:ADC0) trace without blocking the GUI."""
        with self._state_lock:
            secondary_harp = self._secondary_harp
        return self._read_piezo_snapshot(secondary_harp, max_points=max_points)

    def start_preview(self, settings: RecorderSettings) -> bool:
        errors = settings.validate(for_recording=False)
        if errors:
            self.error_message.emit(" ".join(errors))
            return False
        with self._state_lock:
            if self._state not in (
                ControllerState.IDLE,
                ControllerState.PREVIEWING,
            ):
                return False
            self._state = ControllerState.STARTING_PREVIEW
        self.state_changed.emit(ControllerState.STARTING_PREVIEW.value)
        self.status_message.emit("Opening selected Preview sources...")
        self._commands.put(("start_preview", settings))
        return True

    def stop_preview(self) -> bool:
        with self._state_lock:
            if self._state != ControllerState.PREVIEWING:
                return False
            self._state = ControllerState.STOPPING
        self.state_changed.emit(ControllerState.STOPPING.value)
        self.status_message.emit("Stopping Preview and releasing hardware...")
        self._commands.put(("stop_preview", None))
        return True

    def start_recording(self, settings: RecorderSettings) -> bool:
        errors = settings.validate(for_recording=True)
        if errors:
            self.error_message.emit(" ".join(errors))
            return False
        with self._state_lock:
            if self._state not in (
                ControllerState.IDLE,
                ControllerState.PREVIEWING,
            ):
                return False
            self._state = ControllerState.STARTING_RECORDING
            self._startup_stop.clear()
        self.state_changed.emit(ControllerState.STARTING_RECORDING.value)
        self.status_message.emit(
            "Preparing session: stopping preview before Harp-triggered capture..."
        )
        self._commands.put(("start_recording", settings))
        return True

    def stop_recording(self, *, automatic: bool = False) -> bool:
        with self._state_lock:
            if self._state not in (ControllerState.STARTING_RECORDING, ControllerState.RECORDING):
                return False
            if self._state == ControllerState.STARTING_RECORDING:
                self._startup_stop.set()
            self._state = ControllerState.STOPPING
        self._cancel_auto_stop()
        if self._trials is not None:
            self._trials.request_stop()
        if not automatic:
            if self._harp is not None:
                self._harp.request_syringe_stop()
            if self._secondary_harp is not None:
                self._secondary_harp.request_syringe_stop()
        self.state_changed.emit(ControllerState.STOPPING.value)
        self.status_message.emit(
            "Stopping digital outputs and Harp triggers, then finalizing "
            "video files..."
        )
        self._commands.put(("stop_recording", "timed" if automatic else "completed"))
        return True

    def test_do2_pulse(self, behavior_port: str, width_s: float) -> bool:
        return self.test_pulse(behavior_port, width_s, channel=2)

    def finish_current_trial(self) -> bool:
        runner = self._trials
        if self.state != ControllerState.RECORDING or not isinstance(runner, (BehavioralRunner, CustomTaskRunner)):
            return False
        runner.request_finish_trial()
        self.status_message.emit("Finishing the current trial, then recording its tail. Stop task remains available.")
        return True

    def manual_reward(self) -> bool:
        runner = self._trials
        return bool(self.state == ControllerState.RECORDING and isinstance(runner, (BehavioralRunner, CustomTaskRunner)) and runner.manual_reward())

    def test_reward(self, settings: RecorderSettings) -> bool:
        task = settings.active_custom_task if settings.is_custom_task else None
        if task is not None:
            errors = task.validate()
        else:
            errors = settings.behavioral_settings.validate()
        if errors or not settings.behavior_port.strip():
            self.error_message.emit(" ".join(errors) or "Behavior port is required.")
            return False
        with self._state_lock:
            if self._state not in (ControllerState.IDLE, ControllerState.PREVIEWING):
                return False
            self._pulse_test_return_state = self._state
            self._state = ControllerState.TESTING_OUTPUT
        self._pulse_test_stop.clear()
        self.state_changed.emit(ControllerState.TESTING_OUTPUT.value)
        self._commands.put(("test_reward", settings))
        return True

    def test_do3_pulse(self, behavior_port: str, width_s: float) -> bool:
        return self.test_pulse(
            behavior_port,
            width_s,
            channel=3,
            hardware_pulse=(hw_pulse_width_ms(width_s) is not None),
        )

    def test_p1_pulse(self, behavior_port: str, width_s: float) -> bool:
        return self.test_pulse(
            behavior_port,
            width_s,
            channel=1,
            hardware_pulse=(hw_pulse_width_ms(width_s) is not None),
        )

    def test_delivery_pulse(self, behavior_port: str, width_s: float, *, channel: int) -> bool:
        return self.test_pulse(behavior_port, width_s, channel=channel, mirror_do3=True)

    def test_sound(
        self,
        port: str,
        sound_id: int,
        duration_s: float,
        *,
        behavior_port: str,
        mirror_do3: bool = False,
    ) -> bool:
        if (
            not port.strip()
            or (mirror_do3 and not behavior_port.strip())
            or port.strip().casefold() == behavior_port.strip().casefold()
            or isinstance(sound_id, bool)
            or not isinstance(sound_id, int)
            or not 0 <= sound_id <= 31
            or not 0.001 <= duration_s <= 86_400
        ):
            self.error_message.emit("Sound test requires a separate COM port, Sound ID 0–31, and a valid duration.")
            return False
        with self._state_lock:
            if self._state not in (ControllerState.IDLE, ControllerState.PREVIEWING):
                return False
            self._pulse_test_return_state = self._state
            self._state = ControllerState.TESTING_OUTPUT
        self._pulse_test_stop.clear()
        self.state_changed.emit(ControllerState.TESTING_OUTPUT.value)
        suffix = f" + DO3 on {behavior_port.strip()}" if mirror_do3 else ""
        self.status_message.emit(f"Playing Sound ID {sound_id} on {port}{suffix}...")
        self._commands.put(
            ("test_sound", (port.strip(), sound_id, duration_s, behavior_port.strip(), bool(mirror_do3)))
        )
        return True

    def test_pulse(
        self,
        behavior_port: str,
        width_s: float,
        *,
        channel: int | str,
        mirror_do3: bool = False,
        voltage_v: float = 5.0,
        hardware_pulse: bool = False,
    ) -> bool:
        """Queue one immediate pulse while idle or previewing."""
        port = str(behavior_port).strip()
        width = float(width_s)
        if not port:
            self.error_message.emit("Harp Behavior port is required.")
            return False
        del mirror_do3
        mirror_do3 = False
        allowed = (0, 1, 2, 3, "do0", "do1", *OPTICAL_CHANNELS)
        hw_ms = hw_pulse_width_ms(width) if (hardware_pulse and channel in PULSE_WIDTH_REGISTERS) else None
        use_hw_pulse = bool(hw_ms is not None)
        minimum = 0.001 if (use_hw_pulse or channel not in OPTICAL_CHANNELS) else 0.002
        if channel not in allowed or not minimum <= width <= (86_400.0 if channel == 2 else 60.0):
            self.error_message.emit(
                f"{output_label(channel)} test pulse width is out of range."
            )
            return False
        if hardware_pulse and channel in OPTICAL_CHANNELS and not use_hw_pulse:
            self.error_message.emit(
                f"{output_label(channel)} hardware pulse width must be a whole number of milliseconds (1–60,000 ms)."
            )
            return False
        if channel in (LED0, LED1) and not LED_MIN_VOLTAGE_V <= float(voltage_v) <= LED_MAX_VOLTAGE_V:
            self.error_message.emit(
                f"{output_label(channel)} voltage must be between "
                f"{LED_MIN_VOLTAGE_V:.2f} and {LED_MAX_VOLTAGE_V:.2f} V."
            )
            return False
        with self._state_lock:
            if self._state not in (
                ControllerState.IDLE,
                ControllerState.PREVIEWING,
            ):
                return False
            self._pulse_test_return_state = self._state
            self._state = ControllerState.TESTING_OUTPUT
        self._pulse_test_stop.clear()
        self.state_changed.emit(ControllerState.TESTING_OUTPUT.value)
        voltage_note = f" at {float(voltage_v):.2f} V" if channel in (LED0, LED1) else ""
        self.status_message.emit(
            f"Sending one {width:g}-second {output_label(channel)} test pulse{voltage_note} on {port}..."
        )
        payload: dict[str, Any] = {
            "behavior_port": port,
            "width_s": width,
            "channel": channel,
            "mirror_do3": mirror_do3,
        }
        if channel in (LED0, LED1):
            payload["voltage_v"] = float(voltage_v)
        if use_hw_pulse:
            payload["hardware_pulse"] = True
        self._commands.put(("test_pulse", payload))
        return True

    def test_pwm_burst(
        self,
        behavior_port: str,
        *,
        channel: str = B2_DO2,
        frequency_hz: int,
        duty_cycle_pct: int,
        pulse_count: int,
    ) -> bool:
        """Queue one immediate hardware PWM burst test on secondary Harp DO0–DO3."""
        if channel not in B2_PWM_CHANNELS:
            self.error_message.emit("PWM burst channel must be B2 DO0, DO1, DO2, or DO3.")
            return False
        label = B2_PWM_LABELS[channel]
        port = str(behavior_port).strip()
        profile = PwmBurstSettings(
            enabled=True,
            port=port,
            delay_s=0.0,
            frequency_hz=int(frequency_hz),
            duty_cycle_pct=int(duty_cycle_pct),
            pulse_count=int(pulse_count),
        )
        errors = profile.validate(f"{label} (Hardware PWM)")
        if errors:
            self.error_message.emit(" ".join(errors))
            return False
        with self._state_lock:
            if self._state not in (ControllerState.IDLE, ControllerState.PREVIEWING):
                return False
            self._pulse_test_return_state = self._state
            self._state = ControllerState.TESTING_OUTPUT
        self._pulse_test_stop.clear()
        self.state_changed.emit(ControllerState.TESTING_OUTPUT.value)
        self.status_message.emit(
            f"Sending {label} PWM burst ({profile.pulse_count} pulses @ {profile.frequency_hz} Hz, "
            f"{profile.duty_cycle_pct}% duty, {profile.burst_ms} ms) on {port}..."
        )
        self._commands.put(
            (
                "test_pwm_burst",
                {
                    "channel": channel,
                    "behavior_port": port,
                    "frequency_hz": profile.frequency_hz,
                    "duty_cycle_pct": profile.duty_cycle_pct,
                    "pulse_count": profile.pulse_count,
                    "burst_ms": profile.burst_ms,
                },
            )
        )
        return True

    def shutdown(self, timeout_s: float = 15.0) -> bool:
        if self._shutdown_requested:
            return self._shutdown_complete.wait(timeout_s)
        self._shutdown_requested = True
        self._startup_stop.set()
        if self._trials is not None:
            self._trials.request_stop()
        if self._harp is not None:
            self._harp.request_syringe_stop()
        if self._secondary_harp is not None:
            self._secondary_harp.request_syringe_stop()
        self._pulse_test_stop.set()
        self._cancel_auto_stop()
        self._commands.put(("shutdown", None))
        return self._shutdown_complete.wait(timeout_s)

    def _command_loop(self) -> None:
        while True:
            command, payload = self._commands.get()
            try:
                if command == "start_preview":
                    self._handle_start_preview(payload)
                elif command == "stop_preview":
                    self._stop_resources(finalize=False, result="stopped")
                    self._set_state(ControllerState.IDLE)
                    self.status_message.emit("Preview stopped. Hardware released.")
                elif command == "start_recording":
                    self._handle_start_recording(payload)
                elif command == "stop_recording":
                    had_session = self._session is not None
                    summary = self._stop_resources(
                        finalize=True, result="completed", automatic=payload == "timed"
                    )
                    self._set_state(ControllerState.IDLE)
                    if had_session:
                        self.status_message.emit("Recording finalized. Hardware released.")
                        self.recording_stopped.emit(summary)
                elif command == "test_pulse":
                    self._handle_test_pulse(payload)
                elif command == "test_pwm_burst":
                    self._handle_test_pwm_burst(payload)
                elif command == "test_sound":
                    self._handle_test_sound(payload)
                elif command == "test_reward":
                    self._handle_test_reward(payload)
                elif command == "trial_tail":
                    session, deadline = payload
                    if self._session is session and self.state == ControllerState.RECORDING:
                        self._schedule_stop(deadline, session.settings)
                elif command == "trial_error":
                    session, message = payload
                    if self._session is session:
                        self._set_state(ControllerState.STOPPING)
                        summary = self._stop_resources(finalize=True, result="error", error=message)
                        self._set_state(ControllerState.IDLE)
                        self.recording_stopped.emit(summary)
                        self.error_message.emit(f"Trial program stopped: {message}")
                elif command == "shutdown":
                    result = (
                        "application_closed"
                        if self._session is not None
                        else "stopped"
                    )
                    summary = self._stop_resources(
                        finalize=self._session is not None,
                        result=result,
                    )
                    if result == "application_closed":
                        self.recording_stopped.emit(summary)
                    self._set_state(ControllerState.IDLE)
                    return
            except Exception as exc:
                log.exception("Lifecycle command %s failed", command)
                self._set_state(ControllerState.ERROR)
                self.error_message.emit(str(exc))
                try:
                    self._stop_resources(
                        finalize=self._session is not None,
                        result="error",
                        error=str(exc),
                    )
                except Exception:
                    log.exception("Cleanup after lifecycle failure also failed")
                self._set_state(ControllerState.IDLE)
            finally:
                self._commands.task_done()
                if command == "shutdown":
                    self._shutdown_complete.set()

    def _handle_start_preview(self, settings: RecorderSettings) -> None:
        self._stop_resources(finalize=False, result="preview_restarted")
        capture: SpinnakerRecorder | None = None
        harp: HarpCameraController | None = None
        secondary_harp: HarpCameraController | None = None
        if settings.selected_cameras:
            capture = self._make_capture(settings, save_video=False)
        t0 = time.perf_counter()
        try:
            if capture is not None:
                capture.start_preview()
            if settings.piezo.enabled:
                try:
                    harp = self._make_harp(
                        settings,
                        channels=set(),
                        session=None,
                        camera_events=False,
                    )
                    harp.open(t0=t0)
                except Exception as exc:
                    if harp is not None:
                        harp.close()
                    harp = None
                    if capture is None and not settings.secondary_piezo.enabled:
                        raise
                    self.warning_message.emit(
                        "Preview is running, but Piezo Preview could "
                        f"not start: {exc}"
                    )
            if settings.secondary_piezo.enabled:
                try:
                    secondary_harp = self._make_harp(
                        settings,
                        channels=set(),
                        session=None,
                        camera_events=False,
                        behavior_port=settings.secondary_behavior_port,
                        piezo=settings.secondary_piezo,
                        board_id="B2",
                    )
                    secondary_harp.open(t0=t0)
                except Exception as exc:
                    if secondary_harp is not None:
                        secondary_harp.close()
                    secondary_harp = None
                    if capture is None and harp is None:
                        raise
                    self.warning_message.emit(
                        "Preview is running, but Secondary Piezo (B2:ADC0) Preview could "
                        f"not start: {exc}"
                    )
        except Exception:
            if secondary_harp is not None:
                secondary_harp.close()
            if harp is not None:
                harp.close()
            if capture is not None:
                capture.stop()
            raise
        with self._state_lock:
            self._capture = capture
            self._harp = harp
            self._secondary_harp = secondary_harp
        self._set_state(ControllerState.PREVIEWING)
        selected = [
            f"Camera {camera.channel}" for camera in settings.selected_cameras
        ]
        if harp is not None:
            selected.append("Piezo")
        if secondary_harp is not None:
            selected.append("Secondary Piezo")
        self.status_message.emit(
            f"Preview active: {', '.join(selected)}."
        )

    def _handle_test_pulse(self, payload: dict[str, Any]) -> None:
        return_state = self._pulse_test_return_state
        mirrored = False
        label = output_label(payload['channel'])
        target_port = str(payload["behavior_port"]).strip()
        try:
            with self._state_lock:
                candidates = (self._harp, self._secondary_harp)
                shared_harp = next(
                    (
                        h
                        for h in candidates
                        if h is not None
                        and str(
                            getattr(h, "behavior_port", getattr(h, "port", ""))
                        ).strip().casefold()
                        == target_port.casefold()
                    ),
                    None,
                )
            if mirrored:
                tester = shared_harp
                owned = tester is None
                try:
                    if owned:
                        tester = self._harp_factory(target_port, set(), None,
                                                    camera_events=False, output_only=True)
                        tester.open(t0=time.perf_counter())
                    result = tester.run_test_delivery(
                        channel=payload["channel"], width_s=payload["width_s"],
                        stop_event=self._pulse_test_stop,
                    )
                finally:
                    if owned and tester is not None:
                        tester.close()
            elif return_state == ControllerState.PREVIEWING and shared_harp is not None:
                kwargs: dict[str, Any] = (
                    {"voltage_v": float(payload.get("voltage_v", 5.0))}
                    if payload["channel"] in (LED0, LED1)
                    else {}
                )
                if payload.get("hardware_pulse"):
                    kwargs["hardware_pulse"] = True
                result = shared_harp.run_test_pulse(
                    channel=payload["channel"],
                    width_s=float(payload["width_s"]),
                    stop_event=self._pulse_test_stop,
                    **kwargs,
                )
            elif payload["channel"] in (0, 1, "do0", "do1", *OPTICAL_CHANNELS):
                tester = self._harp_factory(target_port, set(), None,
                                            camera_events=False, output_only=True)
                try:
                    tester.open(t0=time.perf_counter())
                    kwargs = (
                        {"voltage_v": float(payload.get("voltage_v", 5.0))}
                        if payload["channel"] in (LED0, LED1)
                        else {}
                    )
                    if payload.get("hardware_pulse"):
                        kwargs["hardware_pulse"] = True
                    result = tester.run_test_pulse(
                        channel=payload["channel"],
                        width_s=payload["width_s"],
                        stop_event=self._pulse_test_stop,
                        **kwargs,
                    )
                finally:
                    tester.close()
            else:
                tester = self._pulse_test_factory(
                    target_port, channel=payload["channel"]
                )
                result = tester.run(
                    width_s=float(payload["width_s"]),
                    stop_event=self._pulse_test_stop,
                )
            actual_ms = float(result.get("actual_width_s", 0.0)) * 1000.0
            if bool(result.get("cancelled_before_start", False)):
                self.status_message.emit(f"{label} test pulse cancelled.")
            elif bool(result.get("completed", False)):
                self.status_message.emit(
                    f"{label} test pulse completed: {actual_ms:.3f} ms."
                )
            else:
                self.status_message.emit(
                    f"{label} test pulse stopped early: {actual_ms:.3f} ms."
                )
        except Exception as exc:
            log.exception("%s test pulse failed", label)
            self.error_message.emit(f"{label} test pulse failed: {exc}")
        finally:
            self._pulse_test_stop.clear()
            if return_state == ControllerState.PREVIEWING:
                with self._state_lock:
                    preview_is_active = (
                        self._capture is not None
                        or self._harp is not None
                        or self._secondary_harp is not None
                    )
                if not preview_is_active:
                    return_state = ControllerState.IDLE
            self._set_state(return_state)

    def _handle_test_pwm_burst(self, payload: dict[str, Any]) -> None:
        return_state = self._pulse_test_return_state
        channel = str(payload.get("channel") or B2_DO2)
        label = B2_PWM_LABELS.get(channel, "B2 DO2")
        target_port = str(payload["behavior_port"]).strip()
        try:
            with self._state_lock:
                candidates = (self._harp, self._secondary_harp)
                shared_harp = next(
                    (
                        h
                        for h in candidates
                        if h is not None
                        and str(
                            getattr(h, "behavior_port", getattr(h, "port", ""))
                        ).strip().casefold()
                        == target_port.casefold()
                    ),
                    None,
                )
            tester = shared_harp if (return_state == ControllerState.PREVIEWING and shared_harp is not None) else None
            owned = tester is None
            try:
                if owned:
                    tester = self._make_harp(
                        RecorderSettings(behavior_port=target_port),
                        channels=set(),
                        session=None,
                        camera_events=False,
                        behavior_port=target_port,
                        piezo=PiezoSettings(enabled=False),
                        board_id="B2",
                        output_only=True,
                    )
                    tester.open(t0=time.perf_counter())
                result = tester.run_test_pwm_burst(
                    channel=channel,
                    frequency_hz=int(payload["frequency_hz"]),
                    duty_cycle_pct=int(payload["duty_cycle_pct"]),
                    pulse_count=int(payload["pulse_count"]),
                    burst_ms=int(payload["burst_ms"]),
                    stop_event=self._pulse_test_stop,
                )
            finally:
                if owned and tester is not None:
                    tester.close()
            actual_ms = float(result.get("actual_width_s", 0.0)) * 1000.0
            if bool(result.get("cancelled_before_start", False)):
                self.status_message.emit(f"{label} PWM burst test cancelled.")
            elif bool(result.get("completed", False)):
                self.status_message.emit(
                    f"{label} PWM burst completed ({payload['pulse_count']} pulses, {actual_ms:.1f} ms)."
                )
            else:
                self.status_message.emit(
                    f"{label} PWM burst stopped early ({actual_ms:.1f} ms)."
                )
        except Exception as exc:
            log.exception("%s PWM burst test failed", label)
            self.error_message.emit(f"{label} PWM burst test failed: {exc}")
        finally:
            self._pulse_test_stop.clear()
            if return_state == ControllerState.PREVIEWING:
                with self._state_lock:
                    preview_is_active = (
                        self._capture is not None
                        or self._harp is not None
                        or self._secondary_harp is not None
                    )
                if not preview_is_active:
                    return_state = ControllerState.IDLE
            self._set_state(return_state)

    def _handle_test_sound(self, payload) -> None:
        port, sound_id, duration_s = payload[0], payload[1], payload[2]
        behavior_port = payload[3] if len(payload) > 3 else ""
        mirror_do3 = False
        del behavior_port
        card = self._sound_factory(port)
        tester = None
        owned = False
        label = "Sound + DO3 test" if mirror_do3 else "Sound test"
        try:
            t0 = time.perf_counter()
            if mirror_do3:
                with self._state_lock:
                    tester = self._harp
                owned = tester is None
                if owned:
                    tester = self._harp_factory(
                        behavior_port, set(), None, camera_events=False, output_only=True
                    )
                    tester.open(t0=t0)
                elif tester.behavior_port.casefold() != behavior_port.casefold():
                    raise ValueError("Stop Preview before changing the Behavior port.")
                tester.prepare_do3_direct()
            card.open(t0=t0)
            result = play_sound_with_optional_do3(
                card,
                tester,
                sound_id=sound_id,
                duration_s=duration_s,
                cancel=self._pulse_test_stop,
                mirror_do3=mirror_do3,
                record_do3=False,
            )
            self.status_message.emit(
                f"{label} completed." if result["completed"] else f"{label} cancelled."
            )
        except Exception as exc:
            log.exception("%s failed", label)
            self.error_message.emit(f"{label} failed: {exc}")
        finally:
            card.close()
            if tester is not None:
                try:
                    if owned:
                        tester.close()
                    else:
                        try:
                            tester.set_do3_sound_ttl(False)
                        finally:
                            tester.restore_do3_direct()
                except Exception:
                    log.exception("Could not clean up DO3 after sound test")
            self._pulse_test_stop.clear()
            self._set_state(self._pulse_test_return_state)

    def _handle_test_reward(self, settings):
        tester = self._harp
        owned = tester is None
        task = settings.active_custom_task if settings.is_custom_task else None
        if task is not None:
            reward_step = next((step for step in task.steps if step.kind == "Reward" and step.output == "P0"), None)
            width_ms = float(reward_step.duration_ms if reward_step is not None else 40.0)
        else:
            profile = settings.behavioral_settings
            width_ms = profile.reward_pulse_period_ms
        sync = False
        try:
            if self._pulse_test_stop.is_set():
                return
            if owned:
                tester = self._harp_factory(settings.behavior_port, set(), None,
                    camera_events=False, output_only=True, reward_test_sync=sync)
                tester.open(t0=time.perf_counter())
            elif tester.behavior_port.casefold() != settings.behavior_port.strip().casefold():
                raise ValueError("Stop Preview before changing the Behavior port.")
            result = tester.run_test_reward(width_s=width_ms / 1000,
                sync=sync, stop_event=self._pulse_test_stop)
            self.status_message.emit("P0 reward test completed." if result["completed"] else "P0 reward test cancelled.")
        except Exception as exc:
            self.error_message.emit(f"Reward test failed: {exc}")
        finally:
            if owned and tester is not None:
                tester.close()
            self._pulse_test_stop.clear()
            self._set_state(self._pulse_test_return_state)

    def _handle_start_recording(self, settings: RecorderSettings) -> None:
        self._stop_resources(finalize=False, result="preview_to_record")
        session: RecordingSession | None = None
        harp: HarpCameraController | None = None
        secondary_harp: HarpCameraController | None = None
        capture: SpinnakerRecorder | None = None
        sound: SoundCard | None = None
        trials: TrialCoordinator | BehavioralRunner | CustomTaskRunner | None = None
        channels: set[int] = set()
        b1_channels: set[int] = set()
        b2_channels: set[int] = set()
        camera_status: dict[int, dict[str, Any]] = {}

        def check_start():
            if self._startup_stop.is_set() or self._shutdown_requested:
                raise InterruptedError("Recording startup cancelled")
        try:
            check_start()
            session = self._session_factory(settings)
            specs = tuple(
                CameraSpec.from_settings(
                    camera,
                    save_video_override=settings.camera_saves_video(camera),
                )
                for camera in settings.selected_cameras
            )
            channels = {spec.channel for spec in specs}
            rates = {spec.channel: spec.frame_rate_hz for spec in specs}
            b1_pin_map: dict[int, int] = {}
            b2_pin_map: dict[int, int] = {}
            for spec in specs:
                trig = spec.trigger_port or ("DO0" if spec.channel == 0 else "DO1")
                if trig.startswith("B2:"):
                    phys = 0 if trig == "B2:DO0" else 1
                    b2_pin_map[phys] = spec.channel
                else:
                    phys = 0 if trig == "DO0" else 1
                    b1_pin_map[phys] = spec.channel
            b1_channels = set(b1_pin_map)
            b2_channels = set(b2_pin_map)
            t0 = time.perf_counter()
            harp = self._make_harp(
                settings,
                channels=b1_channels,
                session=session,
                camera_events=bool(b1_channels),
                board_id="B1",
                camera_pin_map=b1_pin_map,
                output_only=(not b1_channels and not settings.piezo.enabled),
            )
            if settings.uses_secondary_harp:
                secondary_harp = self._make_harp(
                    settings,
                    channels=b2_channels,
                    session=session,
                    camera_events=bool(b2_channels),
                    behavior_port=settings.resolved_secondary_behavior_port,
                    piezo=settings.secondary_piezo,
                    board_id="B2",
                    camera_pin_map=b2_pin_map,
                    output_only=(not b2_channels and not settings.secondary_piezo.enabled),
                    enable_p2di_sync=True,
                )
            if specs:
                any_saving = any(
                    settings.camera_saves_video(camera)
                    for camera in settings.selected_cameras
                )
                capture = self._make_capture(settings, save_video=any_saving)

            # Validated, sequence-sensitive rig order.
            check_start()
            self._runtime_tuning.enter()
            harp.open(t0=t0)
            if secondary_harp is not None:
                check_start()
                secondary_harp.open(t0=t0)
            check_start()
            custom_task = settings.active_custom_task
            if settings.program == PROGRAM_SOUND or settings.is_behavioral or (custom_task is not None and custom_task.uses_sound):
                sound = self._sound_factory(settings.sound_port)
                sound_path = (
                    session.sound_playback_path()
                    if (custom_task is not None and custom_task.uses_sound)
                    else None
                )
                sound.open(t0=t0, path=sound_path)
                if settings.is_behavioral:
                    profile = settings.behavioral_settings
                    sound.configure_behavioral(attenuation_db=profile.sound_attenuation_db,
                        idle_mute=profile.sound_idle_mute, idle_attenuation_db=profile.sound_idle_attenuation_db)
                elif custom_task is not None and custom_task.uses_sound:
                    sound.configure_behavioral(
                        attenuation_db=custom_task.sound_attenuation_db,
                        idle_mute=False,
                        idle_attenuation_db=0.0,
                    )
            check_start()
            if settings.is_trial_program:
                def tail_ready(deadline):
                    harp.set_recording_deadline(deadline)
                    if secondary_harp is not None:
                        secondary_harp.set_recording_deadline(deadline)
                    self._commands.put(("trial_tail", (session, deadline)))
                on_error = lambda message: self._commands.put(("trial_error", (session, message)))
                if custom_task is not None:
                    trials = CustomTaskRunner(
                        settings,
                        harp,
                        sound,
                        session,
                        t0=t0,
                        secondary_harp=secondary_harp,
                        on_tail=tail_ready,
                        on_error=on_error,
                    )
                elif settings.is_behavioral:
                    trials = BehavioralRunner(settings, harp, sound, session, t0=t0,
                                              on_tail=tail_ready, on_error=on_error)
                else:
                    trials = TrialCoordinator(
                        settings,
                        harp,
                        sound,
                        secondary_harp=secondary_harp,
                        on_tail=tail_ready,
                        on_error=on_error,
                    )
                    trials.open_log(session.trials_path(), t0=t0)
                with self._state_lock:
                    self._trials = trials
                    self._sound = sound
            check_start()
            if channels:
                if b1_channels:
                    harp.stop_all_outputs()
                    harp.set_frequencies(rates)
                if secondary_harp is not None and b2_channels:
                    secondary_harp.stop_all_outputs()
                    secondary_harp.set_frequencies(rates)
                check_start()
                if capture is None:
                    raise RuntimeError("Camera recorder was not created")
                capture.start(session, t0=t0, triggered=True)
                check_start()
                if b1_channels:
                    harp.start_selected_outputs()
                if secondary_harp is not None and b2_channels:
                    secondary_harp.start_selected_outputs()
                names = ", ".join(f"Camera {spec.channel}" for spec in specs)
                self.status_message.emit(f"Waiting for triggered frames from {names}...")
                deadline = time.perf_counter() + CAMERA_FRAME_TIMEOUT_S
                while True:
                    check_start()
                    camera_status = capture.summary()
                    missing = [spec for spec in specs
                               if camera_status.get(spec.channel, {}).get("captured", 0) == 0]
                    if not missing:
                        break
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0:
                        missing_names = ", ".join(f"Camera {spec.channel} (serial {spec.serial})" for spec in missing)
                        raise TimeoutError(
                            f"No complete triggered frame from {missing_names} within "
                            f"{CAMERA_FRAME_TIMEOUT_S:g} seconds. Check the Harp trigger cable and Line0 input."
                        )
                    self._startup_stop.wait(min(0.02, remaining))
                log.info("Verified triggered camera frames from %s", names)
            recording_started_perf = time.perf_counter()
            automatic_stop_perf = (
                recording_started_perf + settings.duration_s
                if settings.duration_s > 0 and not settings.is_trial_program
                else None
            )
            with self._state_lock:
                self._harp = harp
                self._secondary_harp = secondary_harp
            check_start()
            output_options = {}
            if trials is not None:
                def start_trials():
                    check_start()
                    trials.start(origin=recording_started_perf)
                output_options["on_trials_armed"] = start_trials
            if secondary_harp is not None:
                secondary_harp.start_recording_outputs(
                    recording_start_perf=recording_started_perf,
                    automatic_stop_perf=automatic_stop_perf,
                )
            harp.start_recording_outputs(
                recording_start_perf=recording_started_perf,
                automatic_stop_perf=automatic_stop_perf,
                **output_options,
            )
            check_start()

            with self._state_lock:
                self._session = session
                self._harp = harp
                self._secondary_harp = secondary_harp
                self._capture = capture
                self._automatic_stop_perf = automatic_stop_perf
                self._session_t0 = t0
                self._recording_started_perf = recording_started_perf
                self._recording_started_wall = dt.datetime.now()
            self._set_state(ControllerState.RECORDING)
            self.recording_started.emit(str(session.folder))
            fallback_reason = next(
                (
                    str(item.get("encoder_fallback", "")).strip()
                    for item in camera_status.values()
                    if isinstance(item, dict) and item.get("encoder_fallback")
                ),
                "",
            )
            if fallback_reason:
                self.warning_message.emit(fallback_reason)
            selected_sources = [
                f"Camera {camera.channel}"
                for camera in settings.selected_cameras
            ]
            if settings.piezo.enabled:
                selected_sources.append("Piezo")
            if settings.secondary_piezo.enabled:
                selected_sources.append("Secondary Piezo")
            if not specs:
                camera_mode = "no cameras selected"
            else:
                saving_count = sum(
                    1
                    for camera in settings.selected_cameras
                    if settings.camera_saves_video(camera)
                )
                if saving_count == len(specs):
                    camera_mode = "saving videos"
                elif saving_count == 0:
                    camera_mode = "cameras preview only; no videos saved"
                else:
                    saving_cams = ", ".join(
                        f"Cam {c.channel}"
                        for c in settings.selected_cameras
                        if settings.camera_saves_video(c)
                    )
                    preview_cams = ", ".join(
                        f"Cam {c.channel}"
                        for c in settings.selected_cameras
                        if not settings.camera_saves_video(c)
                    )
                    camera_mode = f"saving: {saving_cams}; preview only: {preview_cams}"
            self.status_message.emit(
                f"Task running: {', '.join(selected_sources)} ({camera_mode}). Data: {session.folder}"
            )
            if automatic_stop_perf is not None:
                self._schedule_stop(automatic_stop_perf, settings)
        except Exception as exc:
            cancelled = isinstance(exc, InterruptedError) and (
                self._startup_stop.is_set() or self._shutdown_requested
            )
            for resource in (trials, sound):
                if resource is not None:
                    try:
                        resource.close()
                    except Exception:
                        log.exception("Could not close trial/sound resource after startup failure")
            if secondary_harp is not None:
                try:
                    secondary_harp.stop_recording_outputs(send_final=False)
                except Exception:
                    log.exception("Could not stop secondary digital outputs after startup failure")
            if harp is not None:
                try:
                    harp.stop_recording_outputs(send_final=False)
                except Exception:
                    log.exception("Could not stop digital outputs after startup failure")
            if harp is not None and b1_channels:
                try:
                    harp.stop_all_outputs()
                except Exception:
                    pass
            if secondary_harp is not None and b2_channels:
                try:
                    secondary_harp.stop_all_outputs()
                except Exception:
                    pass
            if capture is not None:
                try:
                    capture.stop()
                except Exception:
                    log.exception("Could not release cameras after startup failure")
            if secondary_harp is not None:
                try:
                    secondary_harp.close()
                except Exception:
                    log.exception("Could not release secondary Harp after startup failure")
            if harp is not None:
                try:
                    harp.close()
                except Exception:
                    log.exception("Could not release Harp after startup failure")
            self._runtime_tuning.exit()
            with self._state_lock:
                self._harp = None
                self._secondary_harp = None
                self._trials = None
                self._sound = None
                self._session_t0 = None
            if session is not None:
                try:
                    harp_diag = dict(getattr(harp, "diagnostics", None) or {}) if harp is not None else {}
                    sec_diag = dict(getattr(secondary_harp, "diagnostics", None) or {}) if secondary_harp is not None else {}
                    summary = {
                            "result": "startup_cancelled" if cancelled else "startup_failed",
                            "save_video": (
                                any(settings.camera_saves_video(c) for c in settings.selected_cameras)
                                if settings.selected_cameras
                                else settings.save_video
                            ),
                            "ended_at": dt.datetime.now().isoformat(
                                timespec="seconds"
                            ),
                            "error": "" if cancelled else str(exc),
                            "cameras": camera_status,
                            "do0": harp_diag.get("do0", {}),
                            "do1": harp_diag.get("do1", {}),
                            "do2": harp_diag.get("do2", {}),
                            "do3": harp_diag.get("do3", {}),
                            "p1": harp_diag.get("p1", {}),
                            "p0": harp_diag.get("p0", {}),
                            **{c: harp_diag.get(c, {}) for c in OPTICAL_CHANNELS},
                            "secondary_harp": sec_diag,
                            "sound": sound.diagnostics if sound is not None else {},
                            "trials": trials.diagnostics if trials is not None else {},
                        }
                    session.finish(summary)
                    if cancelled:
                        self.recording_stopped.emit(summary)
                except Exception:
                    log.exception("Could not save startup-failure summary")
            if cancelled:
                # The already queued Stop command transitions to IDLE. Doing
                # that here would admit a new Start before the old Stop runs.
                self.status_message.emit("Task startup cancelled; hardware released.")
                return
            raise

    def _schedule_stop(self, deadline: float, settings: RecorderSettings) -> None:
        self._cancel_auto_stop()
        self._automatic_stop_perf = deadline
        do3_is_pwm = bool(
            settings.independent_do3_markers
            and settings.task_do3_hardware_pwm
            and do3_pwm_params(settings.task_do3_interval_s, settings.task_do3_width_ms) is not None
        )
        lead_s = (
            0.0
            if do3_is_pwm
            else (settings.task_do3_width_ms / 1000 if settings.independent_do3_markers else 0)
        )
        due = deadline - lead_s
        self._auto_stop_timer = threading.Timer(max(0.0, due - time.perf_counter()),
                                               lambda: self.stop_recording(automatic=True))
        self._auto_stop_timer.daemon = True
        self._auto_stop_timer.start()

    def _make_capture(
        self, settings: RecorderSettings, *, save_video: bool
    ) -> SpinnakerRecorder:
        specs = tuple(
            CameraSpec.from_settings(
                camera,
                save_video_override=(
                    False if not save_video else settings.camera_saves_video(camera)
                ),
            )
            for camera in settings.selected_cameras
        )
        kwargs: dict[str, Any] = {
            "fourcc": settings.camera_codec,
            "pixel_format": settings.pixel_format,
            "save_video": save_video,
        }
        if self._use_camera_subprocess and self._camera_factory is SpinnakerRecorder:
            kwargs["video_encoder"] = settings.video_encoder
            kwargs["log_path"] = str(config_path().with_name("camera_worker.log"))
            return SubprocessCameraRecorder(specs, **kwargs)  # type: ignore[return-value]
        parameters = inspect.signature(self._camera_factory).parameters
        if "video_encoder" in parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        ):
            kwargs["video_encoder"] = settings.video_encoder
        return self._camera_factory(specs, **kwargs)

    def _make_harp(
        self,
        settings: RecorderSettings,
        *,
        channels: set[int],
        session: RecordingSession | None,
        camera_events: bool,
        behavior_port: str | None = None,
        piezo: Any | None = None,
        board_id: str = "B1",
        camera_pin_map: Mapping[int, int] | None = None,
        output_only: bool = False,
        enable_p2di_sync: bool = False,
    ) -> HarpCameraController:
        port = settings.behavior_port if behavior_port is None else behavior_port
        piezo_cfg = settings.piezo if piezo is None else piezo
        parameters = inspect.signature(self._harp_factory).parameters
        accepts_var_kw = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        kwargs: dict[str, Any] = {}
        optional: dict[str, Any] = {
            "piezo": piezo_cfg,
            "camera_events": camera_events,
            "board_id": board_id,
            "camera_pin_map": dict(camera_pin_map) if camera_pin_map is not None else None,
            "output_only": output_only,
            "enable_p2di_sync": enable_p2di_sync,
        }
        for name, value in optional.items():
            if value is None and name == "camera_pin_map":
                continue
            if accepts_var_kw or name in parameters:
                kwargs[name] = value
        return self._harp_factory(
            port,
            channels,
            session,
            **kwargs,
        )

    def _stop_resources(
        self,
        *,
        finalize: bool,
        result: str,
        error: str = "",
        automatic: bool = False,
    ) -> dict[str, Any]:
        self._cancel_auto_stop()
        with self._state_lock:
            capture = self._capture
            harp = self._harp
            secondary_harp = self._secondary_harp
            session = self._session
            session_t0 = self._session_t0
            started_perf = self._recording_started_perf
            started_wall = self._recording_started_wall

        trials, sound = self._trials, self._sound
        if trials is not None:
            try:
                trials.close()
            except Exception as exc:
                log.exception("Could not finalize trials")
                error = "; ".join(filter(None, (error, str(exc))))

        if harp is not None and started_perf is not None:
            try:
                harp.stop_recording_outputs(
                    send_final=True,
                    automatic_stop_perf=self._automatic_stop_perf if automatic else None,
                )
            except Exception:
                log.exception("Could not complete the final Harp DO3 marker")
            if secondary_harp is not None:
                # Allow B2's serial reader to capture B1's final DO3 falling edge on P2DI.
                time.sleep(0.05)
        if secondary_harp is not None and started_perf is not None:
            try:
                secondary_harp.stop_recording_outputs(
                    send_final=True,
                    automatic_stop_perf=self._automatic_stop_perf if automatic else None,
                )
            except Exception:
                log.exception("Could not stop secondary Harp outputs")
        selected_cams = (
            session.settings.selected_cameras
            if session is not None
            else ()
        )
        b1_has_camera_outputs = any(
            not cam.resolved_trigger_port.startswith("B2:") for cam in selected_cams
        )
        b2_has_camera_outputs = any(
            cam.resolved_trigger_port.startswith("B2:") for cam in selected_cams
        )
        if harp is not None and b1_has_camera_outputs:
            try:
                if "drain_s" in inspect.signature(harp.stop_all_outputs).parameters:
                    harp.stop_all_outputs(drain_s=0.05)
                else:
                    harp.stop_all_outputs()
            except Exception:
                log.exception("Could not stop Harp outputs")
        if secondary_harp is not None and b2_has_camera_outputs:
            try:
                if "drain_s" in inspect.signature(secondary_harp.stop_all_outputs).parameters:
                    secondary_harp.stop_all_outputs(drain_s=0.05)
                else:
                    secondary_harp.stop_all_outputs()
            except Exception:
                log.exception("Could not stop secondary Harp outputs")
        if capture is not None:
            try:
                capture.stop()
            except Exception as exc:
                log.exception("Could not completely release cameras")
                error = "; ".join(filter(None, (error, str(exc))))
        # Trial cancellation already stops active playback. Port closure's
        # redundant Stop handshake must not consume DO3's reserved final window.
        if sound is not None:
            try:
                sound.close()
            except Exception as exc:
                log.exception("Could not close Sound Card")
                error = "; ".join(filter(None, (error, str(exc))))
        try:
            camera_summary = capture.summary() if capture is not None else {}
        except Exception as exc:
            log.exception("Could not read final camera statistics")
            camera_summary = {}
            error = "; ".join(filter(None, (error, str(exc))))
        if secondary_harp is not None:
            try:
                secondary_harp.close()
            except Exception as exc:
                log.exception("Could not completely release secondary Harp")
                error = "; ".join(filter(None, (error, str(exc))))
        if harp is not None:
            try:
                harp.close()
            except Exception as exc:
                log.exception("Could not completely release Harp")
                error = "; ".join(filter(None, (error, str(exc))))
        harp_diagnostics = (
            dict(getattr(harp, "diagnostics", {}))
            if harp is not None
            else {}
        )
        sec_diagnostics = (
            dict(getattr(secondary_harp, "diagnostics", {}))
            if secondary_harp is not None
            else {}
        )
        pulse_counts = dict(
            harp_diagnostics.get(
                "pulse_counts",
                harp.pulse_counts if harp is not None else {},
            )
        )
        sec_counts = sec_diagnostics.get(
            "pulse_counts",
            secondary_harp.pulse_counts if secondary_harp is not None else {},
        )
        if isinstance(sec_counts, Mapping):
            for ch, cnt in sec_counts.items():
                pulse_counts[ch] = pulse_counts.get(ch, 0) + cnt
        parser_errors = harp_diagnostics.get(
            "parser_errors",
            harp.parser_errors if harp is not None else 0,
        )
        reader_error = harp_diagnostics.get(
            "reader_error",
            harp.reader_error if harp is not None else "",
        )

        duration = (
            max(0.0, time.perf_counter() - started_perf)
            if started_perf is not None
            else 0.0
        )
        summary: dict[str, Any] = {
            "result": result,
            "started_at": (
                started_wall.isoformat(timespec="seconds")
                if started_wall is not None
                else None
            ),
            "ended_at": dt.datetime.now().isoformat(timespec="seconds"),
            "duration_s": round(duration, 6),
            "recording_start_host_elapsed_s": (
                round(max(0.0, started_perf - session_t0), 6)
                if started_perf is not None and session_t0 is not None
                else None
            ),
            "save_video": (
                any(
                    session.settings.camera_saves_video(c)
                    for c in session.settings.selected_cameras
                )
                if (session is not None and session.settings.selected_cameras)
                else (session.settings.save_video if session is not None else False)
            ),
            "video_encoder": (
                next(
                    (
                        item.get("video_encoder")
                        for item in camera_summary.values()
                        if isinstance(item, dict) and item.get("video_encoder")
                    ),
                    session.settings.video_encoder,
                )
                if session is not None
                else None
            ),
            "cameras": camera_summary,
            "harp_pulse_counts": pulse_counts,
            "harp_parsed_frames": harp_diagnostics.get(
                "parsed_frames", 0
            ),
            "harp_parsed_addresses": harp_diagnostics.get(
                "parsed_addresses", {}
            ),
            "harp_parser_errors": parser_errors,
            "harp_reader_error": reader_error,
            "do0": dict(harp_diagnostics.get("do0", {})),
            "do1": dict(harp_diagnostics.get("do1", {})),
            "do2": dict(harp_diagnostics.get("do2", {})),
            "do3": dict(harp_diagnostics.get("do3", {})),
            "p1": dict(harp_diagnostics.get("p1", {})),
            "p0": dict(harp_diagnostics.get("p0", {})),
            **{c: dict(harp_diagnostics.get(c, {})) for c in OPTICAL_CHANNELS},
            **{ch: dict(sec_diagnostics.get(ch, {})) for ch in B2_PWM_CHANNELS},
            "secondary_harp": sec_diagnostics,
            "sound": sound.diagnostics if sound is not None else {},
            "trials": trials.diagnostics if trials is not None else {},
            "program": session.settings.program if session is not None else None,
            "piezo": {
                "selected": (
                    session.settings.piezo.enabled
                    if session is not None
                    else bool(
                        harp_diagnostics.get("piezo", {}).get(
                            "enabled", False
                        )
                    )
                ),
                "channel": (
                    session.settings.piezo.channel
                    if session is not None
                    else 0
                ),
                "calibration": {
                    "adc_offset_counts": (
                        session.settings.piezo.adc_offset_counts
                        if session is not None
                        else -2.21
                    ),
                    "adc_gain_counts_per_v": (
                        session.settings.piezo.adc_gain_counts_per_v
                        if session is not None
                        else 795.95
                    ),
                },
                "expected_rate_hz": (
                    session.settings.piezo.expected_rate_hz
                    if session is not None
                    else 1000
                ),
                "display_voltage_range_v": (
                    [
                        session.settings.piezo.display_min_v,
                        session.settings.piezo.display_max_v,
                    ]
                    if session is not None
                    else [-0.1, 0.4]
                ),
                **dict(harp_diagnostics.get("piezo", {})),
            },
            "secondary_piezo": {
                "selected": (
                    session.settings.secondary_piezo.enabled
                    if session is not None
                    else bool(
                        sec_diagnostics.get("piezo", {}).get(
                            "enabled", False
                        )
                    )
                ),
                "channel": (
                    session.settings.secondary_piezo.channel
                    if session is not None
                    else 0
                ),
                "calibration": {
                    "adc_offset_counts": (
                        session.settings.secondary_piezo.adc_offset_counts
                        if session is not None
                        else -2.21
                    ),
                    "adc_gain_counts_per_v": (
                        session.settings.secondary_piezo.adc_gain_counts_per_v
                        if session is not None
                        else 795.95
                    ),
                },
                "expected_rate_hz": (
                    session.settings.secondary_piezo.expected_rate_hz
                    if session is not None
                    else 1000
                ),
                "display_voltage_range_v": (
                    [
                        session.settings.secondary_piezo.display_min_v,
                        session.settings.secondary_piezo.display_max_v,
                    ]
                    if session is not None
                    else [-0.1, 0.4]
                ),
                **dict(sec_diagnostics.get("piezo", {})),
            },
        }
        if error:
            summary["error"] = error
        if session is not None and session.settings.is_behavioral:
            failures = [summary.get(key, {}).get("error", "") for key in ("piezo", "p0", "do3", "sound", "trials")]
            if error or any(failures):
                summary["result"] = "error"
        if session is not None and session.settings.program == PROGRAM_OPTICAL:
            failures = [
                summary.get(key, {}).get("error", "")
                for key in (P2_DO, P2_DIO, LED0, LED1, B2_DO2, "do2", "do3", "trials")
            ]
            if sec_diagnostics.get("reader_error"):
                failures.append(str(sec_diagnostics["reader_error"]))
            if error or any(failures):
                summary["result"] = "error"
        if session is not None and session.settings.is_custom_task:
            failures = [
                summary.get(key, {}).get("error", "")
                for key in (
                    "piezo",
                    "secondary_piezo",
                    "do0",
                    "do1",
                    "p0",
                    "p1",
                    "do2",
                    "do3",
                    P2_DO,
                    P2_DIO,
                    LED0,
                    LED1,
                    "sound",
                    "trials",
                )
            ]
            if sec_diagnostics:
                failures.extend(
                    sec_diagnostics.get(key, {}).get("error", "")
                    for key in ("piezo", "do0", "do1", "p0", "p1", "do2", "do3", P2_DO, P2_DIO, LED0, LED1)
                )
                if sec_diagnostics.get("reader_error"):
                    failures.append(str(sec_diagnostics["reader_error"]))
            if error or any(failures):
                summary["result"] = "error"
        with self._state_lock:
            self._capture = None
            self._harp = None
            self._secondary_harp = None
            self._session = None
            self._trials = None
            self._sound = None
            self._automatic_stop_perf = None
            self._session_t0 = None
            self._recording_started_perf = None
            self._recording_started_wall = None
        self._runtime_tuning.exit()
        if finalize and session is not None:
            if harp is not None:
                b2_cam_channels = [
                    cam.channel
                    for cam in selected_cams
                    if cam.resolved_trigger_port.startswith("B2:")
                ]
                try:
                    clock_alignment = align_session_outputs(
                        session,
                        b1_harp=harp,
                        b2_harp=secondary_harp,
                        b2_camera_channels=b2_cam_channels,
                    )
                except Exception as exc:
                    log.exception("Could not run post-recording clock alignment")
                    clock_alignment = {
                        "mode": "b1_b2_do3_p2di" if secondary_harp is not None else "b1_only",
                        "reference_clock": "B1_harp_elapsed_s",
                        "status": "error",
                        "warning": f"Clock alignment failed: {exc}",
                    }
                summary["clock_alignment"] = clock_alignment
                warning_msg = str(clock_alignment.get("warning") or "").strip()
                if warning_msg:
                    self.warning_message.emit(warning_msg)
            session.finish(summary)
        return summary

    def _cancel_auto_stop(self) -> None:
        timer = self._auto_stop_timer
        self._auto_stop_timer = None
        if timer is not None:
            timer.cancel()

    def _set_state(self, state: ControllerState) -> None:
        with self._state_lock:
            self._state = state
        self.state_changed.emit(state.value)
