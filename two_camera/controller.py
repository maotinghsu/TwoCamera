"""Serialized preview/recording lifecycle controller for the Qt GUI."""

from __future__ import annotations

import datetime as dt
import enum
import inspect
import logging
import queue
import threading
import time
from collections.abc import Callable
from typing import Any

from PySide6 import QtCore

from .cameras import CameraSpec, SpinnakerRecorder
from .harp import HarpCameraController, HarpPulseTester
from .session import RecordingSession
from .settings import RecorderSettings

log = logging.getLogger(__name__)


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
        parent: QtCore.QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._camera_factory = camera_factory
        self._harp_factory = harp_factory
        self._pulse_test_factory = pulse_test_factory
        self._session_factory = session_factory
        self._commands: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._state_lock = threading.Lock()
        self._state = ControllerState.IDLE
        self._capture: SpinnakerRecorder | None = None
        self._harp: HarpCameraController | None = None
        self._session: RecordingSession | None = None
        self._recording_started_perf: float | None = None
        self._recording_started_wall: dt.datetime | None = None
        self._auto_stop_timer: threading.Timer | None = None
        self._automatic_stop_perf: float | None = None
        self._shutdown_complete = threading.Event()
        self._shutdown_requested = False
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
        if harp is None:
            return {}
        diagnostics = getattr(harp, "diagnostics", None)
        if diagnostics is not None:
            return dict(diagnostics)
        return {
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

    def piezo_snapshot(self) -> dict[str, Any]:
        """Return a bounded live Piezo trace without blocking the GUI."""
        with self._state_lock:
            harp = self._harp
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
            diagnostics = self.harp_snapshot().get("piezo", {})
            return dict(diagnostics)
        try:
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
        self.state_changed.emit(ControllerState.STARTING_RECORDING.value)
        self.status_message.emit(
            "Preparing session: stopping preview before Harp-triggered capture..."
        )
        self._commands.put(("start_recording", settings))
        return True

    def stop_recording(self, *, automatic: bool = False) -> bool:
        with self._state_lock:
            if self._state != ControllerState.RECORDING:
                return False
            self._state = ControllerState.STOPPING
        self._cancel_auto_stop()
        if not automatic and self._harp is not None:
            self._harp.request_syringe_stop()
        self.state_changed.emit(ControllerState.STOPPING.value)
        self.status_message.emit(
            "Stopping digital outputs and Harp triggers, then finalizing "
            "video files..."
        )
        self._commands.put(("stop_recording", "timed" if automatic else "completed"))
        return True

    def test_do2_pulse(self, behavior_port: str, width_s: float) -> bool:
        return self.test_pulse(behavior_port, width_s, channel=2)

    def test_do3_pulse(self, behavior_port: str, width_s: float) -> bool:
        return self.test_pulse(behavior_port, width_s, channel=3)

    def test_pulse(self, behavior_port: str, width_s: float, *, channel: int) -> bool:
        """Queue one immediate pulse while idle or previewing."""
        port = str(behavior_port).strip()
        width = float(width_s)
        if not port:
            self.error_message.emit("Harp Behavior port is required.")
            return False
        if channel not in (2, 3) or not 0.001 <= width <= (60.0 if channel == 3 else 86_400.0):
            self.error_message.emit(
                f"DO{channel} test pulse width is out of range."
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
        self.status_message.emit(
            f"Sending one {width:g}-second DO{channel} test pulse on {port}..."
        )
        self._commands.put(
            ("test_pulse", {"behavior_port": port, "width_s": width, "channel": channel})
        )
        return True

    def shutdown(self, timeout_s: float = 15.0) -> bool:
        if self._shutdown_requested:
            return self._shutdown_complete.wait(timeout_s)
        self._shutdown_requested = True
        if self._harp is not None:
            self._harp.request_syringe_stop()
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
                    summary = self._stop_resources(
                        finalize=True, result="completed", automatic=payload == "timed"
                    )
                    self._set_state(ControllerState.IDLE)
                    self.status_message.emit(
                        "Recording finalized. Hardware released."
                    )
                    self.recording_stopped.emit(summary)
                elif command == "test_pulse":
                    self._handle_test_pulse(payload)
                elif command == "shutdown":
                    result = (
                        "application_closed"
                        if self._session is not None
                        else "stopped"
                    )
                    self._stop_resources(
                        finalize=self._session is not None,
                        result=result,
                    )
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
                    if capture is None:
                        raise
                    self.warning_message.emit(
                        "Camera Preview is running, but Piezo Preview could "
                        f"not start: {exc}"
                    )
        except Exception:
            if capture is not None:
                capture.stop()
            raise
        with self._state_lock:
            self._capture = capture
            self._harp = harp
        self._set_state(ControllerState.PREVIEWING)
        selected = [
            f"Camera {camera.channel}" for camera in settings.selected_cameras
        ]
        if harp is not None:
            selected.append("Piezo")
        self.status_message.emit(
            f"Preview active: {', '.join(selected)}."
        )

    def _handle_test_pulse(self, payload: dict[str, Any]) -> None:
        return_state = self._pulse_test_return_state
        label = f"DO{payload['channel']}"
        try:
            with self._state_lock:
                shared_harp = self._harp
            if return_state == ControllerState.PREVIEWING and shared_harp is not None:
                result = shared_harp.run_test_pulse(
                    channel=payload["channel"],
                    width_s=float(payload["width_s"]),
                    stop_event=self._pulse_test_stop,
                )
            else:
                tester = self._pulse_test_factory(
                    payload["behavior_port"], channel=payload["channel"]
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
                        self._capture is not None or self._harp is not None
                    )
                if not preview_is_active:
                    return_state = ControllerState.IDLE
            self._set_state(return_state)

    def _handle_start_recording(self, settings: RecorderSettings) -> None:
        self._stop_resources(finalize=False, result="preview_to_record")
        session: RecordingSession | None = None
        harp: HarpCameraController | None = None
        capture: SpinnakerRecorder | None = None
        channels: set[int] = set()
        try:
            session = self._session_factory(settings)
            specs = tuple(
                CameraSpec.from_settings(camera)
                for camera in settings.selected_cameras
            )
            channels = {spec.channel for spec in specs}
            rates = {spec.channel: spec.frame_rate_hz for spec in specs}
            t0 = time.perf_counter()
            harp = self._make_harp(
                settings,
                channels=channels,
                session=session,
                camera_events=bool(channels),
            )
            if specs:
                capture = self._make_capture(settings, save_video=True)

            # Validated, sequence-sensitive rig order.
            harp.open(t0=t0)
            if channels:
                harp.stop_all_outputs()
                harp.set_frequencies(rates)
                if capture is None:
                    raise RuntimeError("Camera recorder was not created")
                capture.start(session, t0=t0, triggered=True)
                harp.start_selected_outputs()
            recording_started_perf = time.perf_counter()
            automatic_stop_perf = (
                recording_started_perf + settings.duration_s
                if settings.duration_s > 0
                else None
            )
            with self._state_lock:
                self._harp = harp
            if self._shutdown_requested:
                raise RuntimeError("Recording startup cancelled while closing")
            harp.start_recording_outputs(
                recording_start_perf=recording_started_perf,
                automatic_stop_perf=automatic_stop_perf,
            )

            with self._state_lock:
                self._session = session
                self._harp = harp
                self._capture = capture
                self._automatic_stop_perf = automatic_stop_perf
                self._recording_started_perf = recording_started_perf
                self._recording_started_wall = dt.datetime.now()
            self._set_state(ControllerState.RECORDING)
            self.recording_started.emit(str(session.folder))
            selected_sources = [
                f"Camera {camera.channel}"
                for camera in settings.selected_cameras
            ]
            if settings.piezo.enabled:
                selected_sources.append("Piezo")
            self.status_message.emit(
                f"Recording {', '.join(selected_sources)} to {session.folder}"
            )
            if settings.duration_s > 0:
                if settings.do3_enabled:
                    stop_command_perf = (
                        automatic_stop_perf
                        - settings.do3_pulse_width_ms / 1000.0
                    )
                else:
                    # With markers disabled there is no reserved final window.
                    stop_command_perf = automatic_stop_perf
                delay_s = max(
                    0.0, stop_command_perf - time.perf_counter()
                )
                self._auto_stop_timer = threading.Timer(
                    delay_s, lambda: self.stop_recording(automatic=True)
                )
                self._auto_stop_timer.daemon = True
                self._auto_stop_timer.start()
        except Exception as exc:
            if harp is not None:
                try:
                    harp.stop_recording_outputs(send_final=False)
                except Exception:
                    log.exception("Could not stop digital outputs after startup failure")
            if harp is not None and channels:
                try:
                    harp.stop_all_outputs()
                except Exception:
                    pass
            if capture is not None:
                try:
                    capture.stop()
                except Exception:
                    log.exception("Could not release cameras after startup failure")
            if harp is not None:
                try:
                    harp.close()
                except Exception:
                    log.exception("Could not release Harp after startup failure")
            with self._state_lock:
                self._harp = None
            if session is not None:
                try:
                    session.finish(
                        {
                            "result": "startup_failed",
                            "ended_at": dt.datetime.now().isoformat(
                                timespec="seconds"
                            ),
                            "error": str(exc),
                            "do2": harp.diagnostics["do2"] if harp is not None else {},
                            "do3": harp.diagnostics["do3"] if harp is not None else {},
                        }
                    )
                except Exception:
                    log.exception("Could not save startup-failure summary")
            raise

    def _make_capture(
        self, settings: RecorderSettings, *, save_video: bool
    ) -> SpinnakerRecorder:
        specs = tuple(
            CameraSpec.from_settings(camera)
            for camera in settings.selected_cameras
        )
        return self._camera_factory(
            specs,
            fourcc=settings.camera_codec,
            pixel_format=settings.pixel_format,
            save_video=save_video,
        )

    def _make_harp(
        self,
        settings: RecorderSettings,
        *,
        channels: set[int],
        session: RecordingSession | None,
        camera_events: bool,
    ) -> HarpCameraController:
        parameters = inspect.signature(self._harp_factory).parameters
        supports_options = (
            "piezo" in parameters
            or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )
        )
        if supports_options:
            return self._harp_factory(
                settings.behavior_port,
                channels,
                session,
                piezo=settings.piezo,
                camera_events=camera_events,
            )
        return self._harp_factory(
            settings.behavior_port,
            channels,
            session,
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
            session = self._session
            started_perf = self._recording_started_perf
            started_wall = self._recording_started_wall

        if harp is not None and started_perf is not None:
            try:
                harp.stop_recording_outputs(
                    send_final=True,
                    automatic_stop_perf=self._automatic_stop_perf if automatic else None,
                )
            except Exception:
                log.exception("Could not complete the final Harp DO3 marker")
        has_camera_outputs = bool(
            session is not None and session.settings.selected_cameras
        )
        if harp is not None and has_camera_outputs:
            try:
                harp.stop_all_outputs()
            except Exception:
                log.exception("Could not stop Harp outputs")
        if capture is not None:
            try:
                capture.stop()
            except Exception as exc:
                log.exception("Could not completely release cameras")
                error = "; ".join(filter(None, (error, str(exc))))
        try:
            camera_summary = capture.summary() if capture is not None else {}
        except Exception as exc:
            log.exception("Could not read final camera statistics")
            camera_summary = {}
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
        pulse_counts = harp_diagnostics.get(
            "pulse_counts",
            harp.pulse_counts if harp is not None else {},
        )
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
            "do2": dict(harp_diagnostics.get("do2", {})),
            "do3": dict(harp_diagnostics.get("do3", {})),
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
        }
        if error:
            summary["error"] = error
        with self._state_lock:
            self._capture = None
            self._harp = None
            self._session = None
            self._automatic_stop_perf = None
            self._recording_started_perf = None
            self._recording_started_wall = None
        if finalize and session is not None:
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
