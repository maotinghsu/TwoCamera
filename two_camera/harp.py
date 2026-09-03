"""Camera/piezo Harp Behavior controller.

This intentionally contains no lick, reward, or sound-card behavior.  It uses
the same camera registers and pause/flush timing as the validated Go/NoGo rig
implementation.
"""

from __future__ import annotations

import csv
import enum
import logging
import struct
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any

from .session import RecordingSession
from .settings import PiezoSettings

log = logging.getLogger(__name__)

MSG_READ = 0x01
MSG_WRITE = 0x02
MSG_EVENT = 0x03
MSG_ERROR = 0x04
OP_MODE_STANDBY = 0x00
OP_MODE_ACTIVE = 0x01


class Reg(enum.IntEnum):
    OPERATION_CONTROL = 10
    OUTPUT_SET = 34
    OUTPUT_CLEAR = 35
    ANALOG_DATA = 44
    EVENT_ENABLE = 77
    START_CAMERAS = 78
    STOP_CAMERAS = 79
    CAMERA0_FRAME = 92
    CAMERA0_FREQUENCY = 93
    CAMERA1_FRAME = 94
    CAMERA1_FREQUENCY = 95


class PayloadType(enum.IntEnum):
    U8 = 0x01
    U16 = 0x02
    S16 = 0x82


class CameraOutputs(enum.IntFlag):
    CAMERA0 = 0x01
    CAMERA1 = 0x02
    BOTH = 0x03


class CameraEvents(enum.IntFlag):
    ANALOG_DATA = 0x04
    CAMERA0 = 0x08
    CAMERA1 = 0x10


class DigitalOutputs(enum.IntFlag):
    DO2 = 0x1000


_TYPE_STRUCT = {
    PayloadType.U8: "B",
    PayloadType.U16: "<H",
    PayloadType.S16: "<h",
}


def build_harp_message(
    msg_type: int,
    address: int | Reg,
    payload_type: PayloadType,
    payload: int,
) -> bytes:
    """Build one Harp 8-bit-protocol frame with its modulo-256 checksum."""
    payload_bytes = struct.pack(_TYPE_STRUCT[payload_type], payload)
    length = 4 + len(payload_bytes)
    body = bytes(
        [int(msg_type), length, int(address), 0xFF, int(payload_type)]
    ) + payload_bytes
    return body + bytes([sum(body) & 0xFF])


def output_mask(channels: set[int] | tuple[int, ...]) -> int:
    mask = 0
    if 0 in channels:
        mask |= int(CameraOutputs.CAMERA0)
    if 1 in channels:
        mask |= int(CameraOutputs.CAMERA1)
    return mask


def event_mask(
    channels: set[int] | tuple[int, ...], *, include_piezo: bool = False
) -> int:
    mask = int(CameraEvents.ANALOG_DATA) if include_piezo else 0
    if 0 in channels:
        mask |= int(CameraEvents.CAMERA0)
    if 1 in channels:
        mask |= int(CameraEvents.CAMERA1)
    return mask


class HarpDO2PulseTester:
    """Send one immediate DO2 pulse without touching camera outputs."""

    def __init__(
        self,
        behavior_port: str,
        *,
        serial_factory: Callable[..., Any] | None = None,
        heartbeat_interval_s: float = 1.0,
    ) -> None:
        self.behavior_port = str(behavior_port).strip()
        self._serial_factory = serial_factory
        self._heartbeat_interval_s = max(
            0.01, float(heartbeat_interval_s)
        )

    def run(
        self,
        *,
        width_s: float,
        stop_event: threading.Event,
    ) -> dict[str, Any]:
        """Run one active-high pulse and always leave DO2 low."""
        requested_width_s = float(width_s)
        if not self.behavior_port:
            raise ValueError("Harp Behavior port is required")
        if not 0.001 <= requested_width_s <= 86_400.0:
            raise ValueError(
                "DO2 test pulse width must be between 0.001 and "
                "86,400 seconds"
            )
        if stop_event.is_set():
            return {
                "requested_width_s": requested_width_s,
                "actual_width_s": 0.0,
                "completed": False,
                "cancelled_before_start": True,
            }

        serial_port = self._open_serial_with_retry()
        rising_perf: float | None = None
        falling_perf: float | None = None
        completed = False
        try:
            try:
                serial_port.reset_input_buffer()
            except Exception:
                pass
            # Mirror the rig-validated recording activation handshake. This
            # firmware needs a non-zero event mask to settle before Active and
            # a follow-up Active write before physical outputs respond
            # reliably. Enabling Camera0 *events* does not start its trigger
            # output; START_CAMERAS is deliberately never written here.
            self._write(serial_port, self._do2_frame(active=False))
            self._write(serial_port, self._test_event_enable_frame())
            time.sleep(0.2)
            self._write(serial_port, self._operation_frame(active=True))
            time.sleep(0.02)
            self._write(serial_port, self._operation_frame(active=True))
            time.sleep(0.02)
            if stop_event.is_set():
                return {
                    "requested_width_s": requested_width_s,
                    "actual_width_s": 0.0,
                    "completed": False,
                    "cancelled_before_start": True,
                }

            self._write(serial_port, self._do2_frame(active=True))
            rising_perf = time.perf_counter()
            target = rising_perf + requested_width_s
            interrupted = False
            next_heartbeat = rising_perf + self._heartbeat_interval_s
            while not interrupted:
                deadline = min(target, next_heartbeat)
                coarse_wait = deadline - time.perf_counter() - 0.020
                if coarse_wait > 0 and stop_event.wait(coarse_wait):
                    interrupted = True
                    break
                while time.perf_counter() < deadline:
                    if stop_event.is_set():
                        interrupted = True
                        break
                if interrupted or deadline >= target:
                    break
                # Keep the board's ~3-second Active watchdog alive for long
                # test widths without changing the absolute falling deadline.
                self._write(serial_port, self._operation_frame(active=True))
                try:
                    serial_port.reset_input_buffer()
                except Exception:
                    pass
                next_heartbeat += self._heartbeat_interval_s

            self._write(serial_port, self._do2_frame(active=False))
            falling_perf = time.perf_counter()
            completed = not interrupted
            log.info(
                "Harp DO2 test pulse completed on %s (%.3f ms%s)",
                self.behavior_port,
                (falling_perf - rising_perf) * 1000.0,
                " truncated" if interrupted else "",
            )
        finally:
            # A second clear is harmless and protects against exceptions after
            # the rising edge. It cannot create an additional TTL pulse.
            try:
                self._write(serial_port, self._do2_frame(active=False))
            except Exception:
                log.exception("Could not force DO2 low after test pulse")
            try:
                self._write(serial_port, self._operation_frame(active=False))
                self._write(serial_port, self._event_disable_frame())
            except Exception:
                log.exception(
                    "Could not return Harp to Standby after test pulse"
                )
            try:
                serial_port.close()
            except Exception:
                log.exception("Could not close Harp after test pulse")

        actual_width_s = (
            max(0.0, falling_perf - rising_perf)
            if rising_perf is not None and falling_perf is not None
            else 0.0
        )
        return {
            "requested_width_s": requested_width_s,
            "actual_width_s": actual_width_s,
            "completed": completed,
            "cancelled_before_start": rising_perf is None,
        }

    @staticmethod
    def _do2_frame(*, active: bool) -> bytes:
        return build_harp_message(
            MSG_WRITE,
            Reg.OUTPUT_SET if active else Reg.OUTPUT_CLEAR,
            PayloadType.U16,
            int(DigitalOutputs.DO2),
        )

    @staticmethod
    def _operation_frame(*, active: bool) -> bytes:
        return build_harp_message(
            MSG_WRITE,
            Reg.OPERATION_CONTROL,
            PayloadType.U8,
            OP_MODE_ACTIVE if active else OP_MODE_STANDBY,
        )

    @staticmethod
    def _event_disable_frame() -> bytes:
        return build_harp_message(
            MSG_WRITE,
            Reg.EVENT_ENABLE,
            PayloadType.U8,
            0,
        )

    @staticmethod
    def _test_event_enable_frame() -> bytes:
        return build_harp_message(
            MSG_WRITE,
            Reg.EVENT_ENABLE,
            PayloadType.U8,
            int(CameraEvents.CAMERA0),
        )

    @staticmethod
    def _write(serial_port: Any, frame: bytes) -> None:
        serial_port.write(frame)
        serial_port.flush()

    def _open_serial_with_retry(
        self, attempts: int = 10, delay_s: float = 0.3
    ) -> Any:
        factory = self._serial_factory
        if factory is None:
            try:
                import serial
            except ImportError as exc:
                raise RuntimeError(
                    "PySerial is required in the rig environment"
                ) from exc
            factory = serial.Serial

        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return factory(
                    self.behavior_port,
                    baudrate=1_000_000,
                    timeout=0.1,
                    write_timeout=2.0,
                )
            except Exception as exc:
                last_error = exc
                text = str(exc).lower()
                if any(
                    marker in text
                    for marker in (
                        "access is denied",
                        "permissionerror",
                        "could not open port",
                    )
                ):
                    log.warning(
                        "Port %s busy (%d/%d); retrying",
                        self.behavior_port,
                        attempt,
                        attempts,
                    )
                    time.sleep(delay_s)
                    continue
                raise
        raise RuntimeError(
            f"Could not open Harp Behavior on {self.behavior_port} after "
            f"{attempts} attempts: {last_error}"
        )


class HarpCameraController:
    """Stream selected Harp camera events and optional AnalogInput0 piezo."""

    def __init__(
        self,
        behavior_port: str,
        channels: set[int] | tuple[int, ...],
        session: RecordingSession | None,
        *,
        piezo: PiezoSettings | None = None,
        camera_events: bool = True,
        serial_factory: Callable[..., Any] | None = None,
        heartbeat_interval_s: float = 1.0,
    ) -> None:
        selected = tuple(sorted(set(int(channel) for channel in channels)))
        piezo_settings = piezo or PiezoSettings(enabled=False)
        if any(channel not in (0, 1) for channel in selected):
            raise ValueError("channels may contain only Camera 0 and Camera 1")
        if not selected and not piezo_settings.enabled:
            raise ValueError("select at least one camera event or Piezo")
        self.behavior_port = behavior_port
        self.channels = selected
        self.session = session
        self.piezo = piezo_settings
        self._camera_events = bool(camera_events and selected)
        self._serial_factory = serial_factory
        self._heartbeat_interval_s = max(
            0.01, float(heartbeat_interval_s)
        )

        self._serial = None
        self._serial_lock = threading.Lock()
        self._pause_reader = threading.Event()
        self._stop_reader = threading.Event()
        self._reader_thread: threading.Thread | None = None
        self._t0 = 0.0
        self._harp_offset: float | None = None
        self._state_lock = threading.Lock()
        self._pulse_counts = {channel: 0 for channel in selected}
        self._pulse_files: dict[int, Any] = {}
        self._pulse_writers: dict[int, Any] = {}
        self._last_flush = {channel: 0.0 for channel in selected}
        piezo_buffer_size = max(
            1,
            int(
                round(
                    piezo_settings.expected_rate_hz
                    * piezo_settings.trace_window_s
                )
            ),
        )
        self._piezo_times: deque[float] = deque(maxlen=piezo_buffer_size)
        self._piezo_volts: deque[float] = deque(maxlen=piezo_buffer_size)
        self._piezo_file: Any | None = None
        self._piezo_writer: Any | None = None
        self._piezo_sample_count = 0
        self._piezo_first_elapsed: float | None = None
        self._piezo_last_elapsed: float | None = None
        self._piezo_min_v: float | None = None
        self._piezo_max_v: float | None = None
        self._piezo_gap_count = 0
        self._piezo_max_gap_ms = 0.0
        self._piezo_last_flush = 0.0
        self._piezo_error = ""
        self._do2_file: Any | None = None
        self._do2_writer: Any | None = None
        self._do2_thread: threading.Thread | None = None
        self._do2_stop = threading.Event()
        self._do2_lock = threading.Lock()
        self._do2_started = False
        self._do2_final_sent = False
        self._do2_recording_start_perf: float | None = None
        self._do2_automatic_stop_perf: float | None = None
        self._do2_mode = "markers"
        self._do2_width_s = 0.1
        self._do2_interval_s = 10.0
        self._do2_single_delay_s = 30.0
        self._do2_single_width_s = 15.0
        self._do2_single_status = "not_reached"
        self._do2_pulse_index = 0
        self._do2_pulse_counts = {
            "start": 0,
            "periodic": 0,
            "stop": 0,
            "single": 0,
        }
        self._do2_width_count = 0
        self._do2_width_total_ms = 0.0
        self._do2_width_min_ms: float | None = None
        self._do2_width_max_ms: float | None = None
        self._do2_error = ""
        self.parser_errors = 0
        self.reader_error = ""
        self.parsed_frames = 0
        self.parsed_addresses: dict[int, int] = {}
        self._closed = False

    @property
    def pulse_counts(self) -> dict[int, int]:
        with self._state_lock:
            return dict(self._pulse_counts)

    @property
    def diagnostics(self) -> dict[str, Any]:
        with self._state_lock:
            width_mean = (
                self._do2_width_total_ms / self._do2_width_count
                if self._do2_width_count
                else None
            )
            piezo_rate_hz = self._piezo_rate_hz_locked()
            piezo_error = self._piezo_error_text_locked()
            return {
                "pulse_counts": dict(self._pulse_counts),
                "parsed_frames": self.parsed_frames,
                "parsed_addresses": dict(self.parsed_addresses),
                "parser_errors": self.parser_errors,
                "reader_error": self.reader_error,
                "do2_pulse_counts": dict(self._do2_pulse_counts),
                "do2_pulse_total": self._do2_pulse_index,
                "do2_width_stats_ms": {
                    "count": self._do2_width_count,
                    "minimum": self._do2_width_min_ms,
                    "maximum": self._do2_width_max_ms,
                    "mean": width_mean,
                },
                "do2_error": self._do2_error,
                "do2_active": self._do2_started,
                "do2_mode": self._do2_mode,
                "do2_single_status": self._do2_single_status,
                "piezo": {
                    "enabled": self.piezo.enabled,
                    "sample_count": self._piezo_sample_count,
                    "effective_rate_hz": piezo_rate_hz,
                    "first_elapsed_s": self._piezo_first_elapsed,
                    "last_elapsed_s": self._piezo_last_elapsed,
                    "minimum_v": self._piezo_min_v,
                    "maximum_v": self._piezo_max_v,
                    "gap_count_over_2ms": self._piezo_gap_count,
                    "maximum_gap_ms": self._piezo_max_gap_ms,
                    "error": piezo_error,
                },
            }

    def piezo_snapshot(self) -> dict[str, Any]:
        """Return one consistent copy of the bounded live trace."""
        with self._state_lock:
            return {
                "enabled": self.piezo.enabled,
                "sample_count": self._piezo_sample_count,
                "effective_rate_hz": self._piezo_rate_hz_locked(),
                "last_voltage_v": (
                    self._piezo_volts[-1] if self._piezo_volts else None
                ),
                "times": tuple(self._piezo_times),
                "volts": tuple(self._piezo_volts),
                "error": self._piezo_error_text_locked(),
            }

    def _piezo_error_text_locked(self) -> str:
        errors = []
        for message in (self._piezo_error, self.reader_error):
            if message and message not in errors:
                errors.append(message)
        return "; ".join(errors)

    def _piezo_rate_hz_locked(self) -> float:
        first = self._piezo_first_elapsed
        last = self._piezo_last_elapsed
        if self._piezo_sample_count < 2 or first is None or last is None:
            return 0.0
        duration = last - first
        return (
            (self._piezo_sample_count - 1) / duration
            if duration > 0
            else 0.0
        )

    def open(self, *, t0: float) -> None:
        if self._serial is not None:
            raise RuntimeError("Harp controller is already open")
        self._closed = False
        self._stop_reader.clear()
        self._pause_reader.clear()
        self._t0 = float(t0)
        self._harp_offset = None
        self._serial = self._open_serial_with_retry()
        try:
            if self._camera_events and self.session is not None:
                for channel in self.channels:
                    fh = open(
                        self.session.camera_pulses_path(channel),
                        "w",
                        newline="",
                    )
                    writer = csv.writer(fh)
                    writer.writerow(["pulse_index", "harp_elapsed_s"])
                    fh.flush()
                    self._pulse_files[channel] = fh
                    self._pulse_writers[channel] = writer

            if self.session is not None:
                self._do2_file = open(
                    self.session.do2_pulses_path(),
                    "w",
                    newline="",
                )
                self._do2_writer = csv.writer(self._do2_file)
                self._do2_writer.writerow(
                    [
                        "pulse_index",
                        "pulse_type",
                        "rising_host_elapsed_s",
                        "falling_host_elapsed_s",
                        "actual_width_ms",
                    ]
                )
                self._do2_file.flush()

            if self.piezo.enabled and self.session is not None:
                self._piezo_file = open(
                    self.session.piezo_trace_path(),
                    "w",
                    newline="",
                )
                self._piezo_writer = csv.writer(self._piezo_file)
                self._piezo_writer.writerow(
                    [
                        "harp_elapsed_s",
                        "voltage_v",
                    ]
                )
                self._piezo_file.flush()

            # A previous process could have exited while DO2 was high. Force
            # the line low before enabling any recording-time marker.
            self._write_frames(
                [self._do2_frame(active=False)],
                reset_input=False,
                settle_s=0.02,
            )

            enable = build_harp_message(
                MSG_WRITE,
                Reg.EVENT_ENABLE,
                PayloadType.U8,
                event_mask(
                    self.channels if self._camera_events else (),
                    include_piezo=self.piezo.enabled,
                ),
            )
            active = build_harp_message(
                MSG_WRITE,
                Reg.OPERATION_CONTROL,
                PayloadType.U8,
                OP_MODE_ACTIVE,
            )
            # EVENT_ENABLE chooses the camera event addresses; Active mode is
            # the required second step that makes the board push those events.
            # Keep these as separate transactions.  The rig's Behavior
            # firmware needs the event-mask write to settle before entering
            # Active mode.  The Go/NoGo startup path naturally has this delay
            # while it configures other hardware; this camera-only controller
            # must provide it explicitly.
            self._write_frames(
                [enable], reset_input=False, settle_s=0.2
            )
            self._write_frames(
                [active], reset_input=False, settle_s=0.02
            )
            self._reader_thread = threading.Thread(
                target=self._read_loop,
                name="harp-camera-events",
                daemon=True,
            )
            self._reader_thread.start()
            log.info(
                "Harp stream opened in Active mode "
                "(%s; camera_events=%s; piezo=%s)",
                self.behavior_port,
                self.channels if self._camera_events else (),
                self.piezo.enabled,
            )
        except Exception:
            if self._serial is not None:
                try:
                    self._write_do2_level(False)
                    self._write_frames(
                        [
                            build_harp_message(
                                MSG_WRITE,
                                Reg.OPERATION_CONTROL,
                                PayloadType.U8,
                                OP_MODE_STANDBY,
                            ),
                            build_harp_message(
                                MSG_WRITE,
                                Reg.EVENT_ENABLE,
                                PayloadType.U8,
                                0,
                            ),
                        ],
                        reset_input=False,
                        settle_s=0.0,
                    )
                except Exception:
                    log.exception(
                        "Could not return Harp to Standby after open failure"
                    )
            self._close_files_and_serial()
            raise

    def stop_all_outputs(self) -> None:
        """Stop both generators so new frequency values can latch cleanly."""
        frame = build_harp_message(
            MSG_WRITE,
            Reg.STOP_CAMERAS,
            PayloadType.U8,
            int(CameraOutputs.BOTH),
        )
        self._write_frames([frame], reset_input=True, settle_s=0.02)
        log.info("Stopped both Harp camera outputs")

    def set_frequencies(self, rates_hz: Mapping[int, int | float]) -> None:
        frames: list[bytes] = []
        for channel in self.channels:
            if channel not in rates_hz:
                raise ValueError(f"Missing trigger frequency for Camera {channel}")
            rate = int(round(float(rates_hz[channel])))
            if not 1 <= rate <= 600:
                raise ValueError(
                    f"Camera {channel} frequency {rate} Hz is outside [1, 600]"
                )
            register = (
                Reg.CAMERA0_FREQUENCY
                if channel == 0
                else Reg.CAMERA1_FREQUENCY
            )
            frames.append(
                build_harp_message(
                    MSG_WRITE, register, PayloadType.U16, rate
                )
            )
        self._write_frames(frames, reset_input=True, settle_s=0.02)
        log.info("Set Harp camera frequencies: %s", dict(rates_hz))

    def start_selected_outputs(self) -> None:
        frame = build_harp_message(
            MSG_WRITE,
            Reg.START_CAMERAS,
            PayloadType.U8,
            output_mask(self.channels),
        )
        self._write_frames([frame], reset_input=True, settle_s=0.02)
        log.info("Started Harp camera outputs %s", self.channels)

    def start_do2_markers(
        self,
        *,
        mode: str = "markers",
        pulse_width_ms: int,
        interval_s: float,
        single_delay_s: float = 30.0,
        single_width_s: float = 15.0,
        recording_start_perf: float,
        automatic_stop_perf: float | None = None,
    ) -> None:
        """Start either recording markers or one delayed DO2 pulse."""
        if self._do2_started or self._do2_thread is not None:
            raise RuntimeError("Harp DO2 marker scheduler is already active")
        if mode not in ("markers", "single"):
            raise ValueError(f"Unknown DO2 mode: {mode}")
        width_s = int(pulse_width_ms) / 1000.0
        interval = float(interval_s)
        single_delay = float(single_delay_s)
        single_width = float(single_width_s)
        if mode == "markers":
            if not 0.001 <= width_s <= 60.0:
                raise ValueError("DO2 pulse width is outside [1, 60000] ms")
            if not 0.1 <= interval <= 86_400.0:
                raise ValueError(
                    "DO2 pulse interval is outside [0.1, 86400] seconds"
                )
            if interval <= width_s:
                raise ValueError("DO2 pulse interval must exceed its width")
        else:
            if not 0.0 <= single_delay <= 86_400.0:
                raise ValueError(
                    "DO2 single-pulse delay is outside [0, 86400] seconds"
                )
            if not 0.001 <= single_width <= 86_400.0:
                raise ValueError(
                    "DO2 single-pulse width is outside [0.001, 86400] seconds"
                )

        self._do2_mode = mode
        self._do2_width_s = width_s
        self._do2_interval_s = interval
        self._do2_single_delay_s = single_delay
        self._do2_single_width_s = single_width
        self._do2_recording_start_perf = float(recording_start_perf)
        self._do2_automatic_stop_perf = (
            float(automatic_stop_perf)
            if automatic_stop_perf is not None
            else None
        )
        self._do2_final_sent = False
        self._do2_stop.clear()

        # Marker-mode startup remains atomic: this method does not return or
        # launch the scheduler unless the complete initial pulse succeeds.
        # Single mode intentionally returns while its one pulse is waiting.
        if mode == "markers":
            self._do2_single_status = "not_reached"
            self._emit_do2_pulse("start")
        else:
            self._do2_single_status = "waiting"
        with self._state_lock:
            self._do2_started = True
        self._do2_thread = threading.Thread(
            target=self._do2_loop,
            name="harp-do2-markers",
            daemon=True,
        )
        self._do2_thread.start()
        log.info(
            "Harp DO2 mode started (%s; marker_width=%d ms, "
            "interval=%.6g s, single_delay=%.6g s, single_width=%.6g s)",
            mode,
            pulse_width_ms, interval, single_delay, single_width,
        )

    def stop_do2_markers(self, *, send_final: bool) -> None:
        """Stop periodic markers and optionally send one distinct final pulse."""
        self._do2_stop.set()
        thread = self._do2_thread
        if thread is not None and thread is not threading.current_thread():
            # Marker mode lets an active periodic pulse finish before its
            # distinct final marker. Single mode observes _do2_stop and lowers
            # DO2 immediately, logging the shortened width.
            thread.join()
        self._do2_thread = None

        should_send_final = False
        with self._state_lock:
            should_send_final = (
                send_final
                and self._do2_mode == "markers"
                and self._do2_started
                and not self._do2_final_sent
            )
        if should_send_final:
            self._emit_do2_pulse("stop")
            with self._state_lock:
                self._do2_final_sent = True
        with self._state_lock:
            self._do2_started = False
        if self._serial is not None:
            self._write_do2_level(False)

    def _do2_loop(self) -> None:
        if self._do2_mode == "single":
            self._do2_single_loop()
            return
        recording_start = self._do2_recording_start_perf
        if recording_start is None:
            return
        occurrence = 1
        while not self._do2_stop.is_set():
            due = recording_start + occurrence * self._do2_interval_s
            automatic_stop = self._do2_automatic_stop_perf
            if automatic_stop is not None:
                final_start = automatic_stop - self._do2_width_s
                # Reserve a non-overlapping window for the final timed marker.
                if due + self._do2_width_s > final_start:
                    return

            delay = due - time.perf_counter()
            if delay > 0 and self._do2_stop.wait(delay):
                return
            if self._do2_stop.is_set():
                return
            try:
                self._emit_do2_pulse("periodic")
            except Exception as exc:
                self._record_do2_error(exc)
                self._do2_stop.set()
                return

            occurrence += 1
            # Use absolute deadlines and skip missed slots instead of sending
            # a burst after host scheduling delays.
            now = time.perf_counter()
            while (
                recording_start + occurrence * self._do2_interval_s
                <= now
            ):
                occurrence += 1

    def _do2_single_loop(self) -> None:
        recording_start = self._do2_recording_start_perf
        if recording_start is None:
            return
        due = recording_start + self._do2_single_delay_s
        delay = due - time.perf_counter()
        if delay > 0 and self._do2_stop.wait(delay):
            with self._state_lock:
                if self._do2_single_status == "waiting":
                    self._do2_single_status = "not_reached"
            return
        if self._do2_stop.is_set():
            with self._state_lock:
                if self._do2_single_status == "waiting":
                    self._do2_single_status = "not_reached"
            return
        try:
            completed = self._emit_do2_pulse(
                "single", interruptible=True
            )
            with self._state_lock:
                self._do2_single_status = (
                    "completed" if completed else "truncated"
                )
        except Exception:
            with self._state_lock:
                self._do2_single_status = "error"
            self._do2_stop.set()

    def _emit_do2_pulse(
        self, pulse_type: str, *, interruptible: bool = False
    ) -> bool:
        if pulse_type not in self._do2_pulse_counts:
            raise ValueError(f"Unknown DO2 pulse type: {pulse_type}")
        with self._do2_lock:
            rising_perf: float | None = None
            interrupted = False
            try:
                self._write_do2_level(True)
                rising_perf = time.perf_counter()
                if pulse_type == "single":
                    with self._state_lock:
                        self._do2_single_status = "high"
                requested_width_s = (
                    self._do2_single_width_s
                    if pulse_type == "single"
                    else self._do2_width_s
                )
                target = rising_perf + requested_width_s
                # Windows sleep can overshoot by a scheduler quantum (often
                # 10-16 ms). Sleep only the coarse portion, then use the same
                # perf_counter spin strategy as the rig-validated explicit
                # output pulse path for an accurate falling edge.
                coarse_wait = requested_width_s - 0.020
                if coarse_wait > 0:
                    if interruptible:
                        interrupted = self._do2_stop.wait(coarse_wait)
                    else:
                        time.sleep(coarse_wait)
                while time.perf_counter() < target:
                    if interruptible and self._do2_stop.is_set():
                        interrupted = True
                        break
                self._write_do2_level(False)
                falling_perf = time.perf_counter()
            except Exception as exc:
                self._record_do2_error(exc)
                try:
                    self._write_do2_level(False)
                except Exception as low_exc:
                    self._record_do2_error(low_exc)
                raise

            if rising_perf is None:
                raise RuntimeError("DO2 rising edge was not sent")
            rising_elapsed = rising_perf - self._t0
            falling_elapsed = falling_perf - self._t0
            actual_width_ms = (falling_perf - rising_perf) * 1000.0
            with self._state_lock:
                pulse_index = self._do2_pulse_index

            writer = self._do2_writer
            fh = self._do2_file
            if writer is None or fh is None:
                error = RuntimeError("DO2 pulse log is not open")
                self._record_do2_error(error)
                raise error
            try:
                writer.writerow(
                    [
                        pulse_index,
                        pulse_type,
                        f"{rising_elapsed:.6f}",
                        f"{falling_elapsed:.6f}",
                        f"{actual_width_ms:.3f}",
                    ]
                )
                fh.flush()
            except Exception as exc:
                self._record_do2_error(exc)
                raise

            with self._state_lock:
                self._do2_pulse_index += 1
                self._do2_pulse_counts[pulse_type] += 1
                self._do2_width_count += 1
                self._do2_width_total_ms += actual_width_ms
                self._do2_width_min_ms = (
                    actual_width_ms
                    if self._do2_width_min_ms is None
                    else min(self._do2_width_min_ms, actual_width_ms)
                )
                self._do2_width_max_ms = (
                    actual_width_ms
                    if self._do2_width_max_ms is None
                    else max(self._do2_width_max_ms, actual_width_ms)
                )
            log.info(
                "Harp DO2 %s marker %d at %.6f s (%.3f ms)",
                pulse_type,
                pulse_index,
                rising_elapsed,
                actual_width_ms,
            )
            return not interrupted

    @staticmethod
    def _do2_frame(*, active: bool) -> bytes:
        return build_harp_message(
            MSG_WRITE,
            Reg.OUTPUT_SET if active else Reg.OUTPUT_CLEAR,
            PayloadType.U16,
            int(DigitalOutputs.DO2),
        )

    def _write_do2_level(self, active: bool) -> None:
        """Write a DO2 edge without pausing/resetting the event stream."""
        serial_port = self._serial
        if serial_port is None:
            raise RuntimeError("Harp controller is not open")
        frame = self._do2_frame(active=active)
        with self._serial_lock:
            serial_port.write(frame)
            serial_port.flush()

    def run_test_do2_pulse(
        self, *, width_s: float, stop_event: threading.Event
    ) -> dict[str, Any]:
        """Pulse DO2 through this active stream without resetting its input."""
        requested_width_s = float(width_s)
        if not 0.001 <= requested_width_s <= 86_400.0:
            raise ValueError(
                "DO2 test pulse width must be between 0.001 and "
                "86,400 seconds"
            )
        if stop_event.is_set():
            return {
                "requested_width_s": requested_width_s,
                "actual_width_s": 0.0,
                "completed": False,
                "cancelled_before_start": True,
            }
        with self._do2_lock:
            rising_perf: float | None = None
            falling_perf: float | None = None
            interrupted = False
            try:
                self._write_do2_level(True)
                rising_perf = time.perf_counter()
                target = rising_perf + requested_width_s
                coarse_wait = requested_width_s - 0.020
                if coarse_wait > 0:
                    interrupted = stop_event.wait(coarse_wait)
                while not interrupted and time.perf_counter() < target:
                    if stop_event.is_set():
                        interrupted = True
                        break
                self._write_do2_level(False)
                falling_perf = time.perf_counter()
            finally:
                try:
                    self._write_do2_level(False)
                except Exception:
                    log.exception("Could not force DO2 low after shared test")
        actual_width_s = (
            max(0.0, falling_perf - rising_perf)
            if rising_perf is not None and falling_perf is not None
            else 0.0
        )
        return {
            "requested_width_s": requested_width_s,
            "actual_width_s": actual_width_s,
            "completed": not interrupted and rising_perf is not None,
            "cancelled_before_start": rising_perf is None,
        }

    def _record_do2_error(self, exc: Exception) -> None:
        message = str(exc)
        with self._state_lock:
            if self._do2_mode == "single":
                self._do2_single_status = "error"
            if not self._do2_error:
                self._do2_error = message
            elif message and message not in self._do2_error:
                self._do2_error += f"; {message}"
        log.warning("Harp DO2 marker error: %s", exc)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.stop_do2_markers(send_final=False)
        except Exception:
            log.exception("Could not stop the Harp DO2 marker scheduler")
        if self._serial is not None:
            try:
                self._write_do2_level(False)
            except Exception:
                log.exception("Could not force Harp DO2 low during close")
        if self._serial is not None and self._camera_events:
            try:
                self.stop_all_outputs()
            except Exception:
                log.exception("Could not stop Harp camera outputs during close")
        # Stop the keepalive reader before writing Standby so it cannot
        # immediately re-assert Active mode after cleanup.
        self._stop_reader.set()
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=2.0)
        if self._serial is not None:
            try:
                standby = build_harp_message(
                    MSG_WRITE,
                    Reg.OPERATION_CONTROL,
                    PayloadType.U8,
                    OP_MODE_STANDBY,
                )
                disable = build_harp_message(
                    MSG_WRITE, Reg.EVENT_ENABLE, PayloadType.U8, 0
                )
                self._write_frames(
                    [standby, disable],
                    reset_input=False,
                    settle_s=0.02,
                )
            except Exception:
                log.exception(
                    "Could not return Harp to Standby/disable camera events"
                )
        self._close_files_and_serial()
        log.info("Harp camera controller closed")

    def _open_serial_with_retry(self, attempts: int = 10, delay_s: float = 0.3):
        factory = self._serial_factory
        if factory is None:
            try:
                import serial
            except ImportError as exc:
                raise RuntimeError(
                    "PySerial is required in the rig environment"
                ) from exc
            factory = serial.Serial

        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return factory(
                    self.behavior_port,
                    baudrate=1_000_000,
                    timeout=0.1,
                    write_timeout=2.0,
                )
            except Exception as exc:
                last_error = exc
                text = str(exc).lower()
                if any(
                    marker in text
                    for marker in (
                        "access is denied",
                        "permissionerror",
                        "could not open port",
                    )
                ):
                    log.warning(
                        "Port %s busy (%d/%d); retrying",
                        self.behavior_port,
                        attempt,
                        attempts,
                    )
                    time.sleep(delay_s)
                    continue
                raise
        raise RuntimeError(
            f"Could not open {self.behavior_port} after {attempts} attempts: "
            f"{last_error}"
        )

    def _write_frames(
        self,
        frames: list[bytes],
        *,
        reset_input: bool,
        settle_s: float,
    ) -> None:
        serial_port = self._serial
        if serial_port is None:
            raise RuntimeError("Harp controller is not open")
        self._pause_reader.set()
        try:
            time.sleep(0.02)
            with self._serial_lock:
                if reset_input:
                    try:
                        serial_port.reset_input_buffer()
                    except Exception:
                        pass
                for frame in frames:
                    serial_port.write(frame)
                serial_port.flush()
            if settle_s:
                time.sleep(settle_s)
        finally:
            self._pause_reader.clear()

    def _read_loop(self) -> None:
        serial_port = self._serial
        buffer = b""
        # Match the rig-validated streaming reader: re-assert Active
        # immediately after the reader starts.  On this Behavior firmware the
        # first OperationControl write made during setup is acknowledged, but
        # camera event delivery does not begin reliably until this follow-up
        # write.  Subsequent writes keep the ~3 s board watchdog alive.
        last_heartbeat = 0.0
        while not self._stop_reader.is_set():
            if self._pause_reader.is_set():
                time.sleep(0.002)
                continue
            now = time.perf_counter()
            if now - last_heartbeat >= self._heartbeat_interval_s:
                try:
                    self._write_active_keepalive()
                    last_heartbeat = now
                except Exception as exc:
                    self.reader_error = str(exc)
                    log.warning("Harp Active keepalive failed: %s", exc)
            try:
                count = max(1, int(getattr(serial_port, "in_waiting", 0)))
                chunk = serial_port.read(count)
            except Exception as exc:
                self.reader_error = str(exc)
                log.warning("Harp camera event read failed: %s", exc)
                time.sleep(0.01)
                continue
            if chunk:
                buffer += bytes(chunk)
                buffer = self._consume_frames(buffer)
            else:
                time.sleep(0.001)

    def _write_active_keepalive(self) -> None:
        """Keep the board Active; it returns to Standby after host silence."""
        serial_port = self._serial
        if serial_port is None:
            return
        frame = build_harp_message(
            MSG_WRITE,
            Reg.OPERATION_CONTROL,
            PayloadType.U8,
            OP_MODE_ACTIVE,
        )
        # Called by the reader thread itself: serialize the full-duplex write,
        # but never pause/reset the incoming event stream.
        with self._serial_lock:
            serial_port.write(frame)
            serial_port.flush()

    def _consume_frames(self, buffer: bytes) -> bytes:
        """Parse complete frames and resynchronize after corrupt boundaries."""
        while True:
            if len(buffer) < 2:
                return buffer
            if buffer[0] not in (
                MSG_READ,
                MSG_WRITE,
                MSG_EVENT,
                MSG_ERROR,
            ):
                buffer = buffer[1:]
                self.parser_errors += 1
                continue
            length = int(buffer[1])
            if length < 4 or length > 126:
                buffer = buffer[1:]
                self.parser_errors += 1
                continue
            total = 2 + length
            if len(buffer) < total:
                # A corrupt byte can look like a valid message type followed by
                # a plausible-but-wrong length. Do not wait indefinitely when a
                # later complete, checksum-valid frame is already present.
                recovered = self._find_complete_frame_start(buffer)
                if recovered is not None:
                    buffer = buffer[recovered:]
                    self.parser_errors += recovered
                    continue
                return buffer
            frame = buffer[:total]
            if (sum(frame[:-1]) & 0xFF) != frame[-1]:
                buffer = buffer[1:]
                self.parser_errors += 1
                continue
            buffer = buffer[total:]
            self._handle_frame(frame)

    @staticmethod
    def _find_complete_frame_start(buffer: bytes) -> int | None:
        for index in range(1, max(1, len(buffer) - 1)):
            if buffer[index] not in (
                MSG_READ,
                MSG_WRITE,
                MSG_EVENT,
                MSG_ERROR,
            ):
                continue
            length = int(buffer[index + 1])
            if length < 4 or length > 126:
                continue
            total = 2 + length
            if index + total > len(buffer):
                continue
            candidate = buffer[index : index + total]
            if (sum(candidate[:-1]) & 0xFF) == candidate[-1]:
                return index
        return None

    def _handle_frame(self, frame: bytes) -> None:
        if len(frame) < 6:
            return
        address = int(frame[2])
        with self._state_lock:
            self.parsed_frames += 1
            self.parsed_addresses[address] = (
                self.parsed_addresses.get(address, 0) + 1
            )
        if int(frame[0]) != MSG_EVENT:
            return
        payload_type = int(frame[4])
        timestamped = bool(payload_type & 0x10)
        if not timestamped or len(frame) < 12:
            return
        seconds, fraction = struct.unpack("<IH", frame[5:11])
        # This Behavior firmware reports the fractional timestamp in 32-us
        # ticks (the same conversion used by the rig-validated streaming
        # reader in gonogo_task).
        harp_time = seconds + fraction * 32e-6
        if (
            address == int(Reg.ANALOG_DATA)
            and (payload_type & 0xEF) != int(PayloadType.S16)
        ):
            return
        host_elapsed = time.perf_counter() - self._t0
        with self._state_lock:
            if self._harp_offset is None:
                self._harp_offset = harp_time - host_elapsed
            elapsed = harp_time - self._harp_offset

        if address == int(Reg.ANALOG_DATA):
            self._handle_piezo_sample(elapsed, frame[11:-1])
            return
        if address not in (int(Reg.CAMERA0_FRAME), int(Reg.CAMERA1_FRAME)):
            return
        channel = 0 if address == int(Reg.CAMERA0_FRAME) else 1
        if channel not in self._pulse_writers:
            return

        with self._state_lock:
            pulse_index = self._pulse_counts[channel]
            self._pulse_counts[channel] = pulse_index + 1

        self._pulse_writers[channel].writerow(
            [pulse_index, f"{elapsed:.6f}"]
        )
        if pulse_index == 0:
            log.info(
                "First Harp Camera%d pulse received at %.6f s",
                channel,
                elapsed,
            )
        now = time.perf_counter()
        if now - self._last_flush[channel] >= 1.0:
            self._pulse_files[channel].flush()
            self._last_flush[channel] = now

    def _handle_piezo_sample(
        self, elapsed: float, payload: bytes
    ) -> None:
        if not self.piezo.enabled or len(payload) < 2:
            return
        channel_count = len(payload) // 2
        channels = struct.unpack(
            "<" + "h" * channel_count,
            payload[: channel_count * 2],
        )
        channel = self.piezo.channel
        raw_counts = channels[channel] if channel < channel_count else channels[0]
        voltage_v = (
            raw_counts - self.piezo.adc_offset_counts
        ) / self.piezo.adc_gain_counts_per_v

        with self._state_lock:
            previous_elapsed = self._piezo_last_elapsed
            if self._piezo_first_elapsed is None:
                self._piezo_first_elapsed = elapsed
            self._piezo_last_elapsed = elapsed
            self._piezo_sample_count += 1
            self._piezo_times.append(elapsed)
            self._piezo_volts.append(voltage_v)
            self._piezo_min_v = (
                voltage_v
                if self._piezo_min_v is None
                else min(self._piezo_min_v, voltage_v)
            )
            self._piezo_max_v = (
                voltage_v
                if self._piezo_max_v is None
                else max(self._piezo_max_v, voltage_v)
            )
            if previous_elapsed is not None:
                gap_ms = max(0.0, elapsed - previous_elapsed) * 1000.0
                self._piezo_max_gap_ms = max(
                    self._piezo_max_gap_ms, gap_ms
                )
                if gap_ms > 2.0:
                    self._piezo_gap_count += 1

        writer = self._piezo_writer
        fh = self._piezo_file
        if writer is not None and fh is not None:
            try:
                writer.writerow(
                    [
                        f"{elapsed:.6f}",
                        f"{voltage_v:.6f}",
                    ]
                )
                now = time.perf_counter()
                if now - self._piezo_last_flush >= 1.0:
                    fh.flush()
                    self._piezo_last_flush = now
            except Exception as exc:
                with self._state_lock:
                    self._piezo_error = str(exc)
                log.warning("Piezo CSV write failed: %s", exc)
                try:
                    fh.close()
                except Exception:
                    pass
                self._piezo_file = None
                self._piezo_writer = None

    def _close_files_and_serial(self) -> None:
        for fh in self._pulse_files.values():
            try:
                fh.flush()
                fh.close()
            except Exception:
                pass
        self._pulse_files.clear()
        self._pulse_writers.clear()
        if self._piezo_file is not None:
            try:
                self._piezo_file.flush()
                self._piezo_file.close()
            except Exception:
                pass
            self._piezo_file = None
            self._piezo_writer = None
        if self._do2_file is not None:
            try:
                self._do2_file.flush()
                self._do2_file.close()
            except Exception:
                pass
            self._do2_file = None
            self._do2_writer = None
        if self._serial is not None:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None
