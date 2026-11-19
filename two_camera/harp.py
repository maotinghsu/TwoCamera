"""Camera/piezo Harp Behavior controller.

This contains no lick scoring or sound-card behavior. P0/P1 supply pulses use
the same paced output transport as DO2/DO3. Camera setup retains the validated
Go/NoGo rig sequence.
"""

from __future__ import annotations

import csv
import dataclasses
import enum
import logging
import struct
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

import numpy as np

from .session import RecordingSession
from .settings import (
    LED0,
    LED1,
    OPTICAL_CHANNELS,
    P2_DIO,
    P2_DO,
    PROGRAM_OPTICAL,
    PROGRAM_P1,
    PROGRAM_RANDOM_REWARD,
    PiezoSettings,
    PulseTrainSettings,
    RecorderSettings,
    led_voltage_to_current_ma,
)
from .outputs import PulseOutput, MirroredPulseOutput, PulseTrainOutput

log = logging.getLogger(__name__)

MSG_READ = 0x01
MSG_WRITE = 0x02
MSG_EVENT = 0x03
MSG_ERROR = 0x04
MSG_ERROR_FLAG = 0x08
VALID_MESSAGE_TYPES = (MSG_READ, MSG_WRITE, MSG_EVENT, MSG_ERROR,
                       MSG_READ | MSG_ERROR_FLAG, MSG_WRITE | MSG_ERROR_FLAG)
OP_MODE_STANDBY = 0x00
OP_MODE_ACTIVE = 0x01


class Reg(enum.IntEnum):
    FIRMWARE_MAJOR = 6
    FIRMWARE_MINOR = 7
    OPERATION_CONTROL = 10
    OUTPUT_SET = 34
    OUTPUT_CLEAR = 35
    PORT_DIO_STATE = 43
    ANALOG_DATA = 44
    OUTPUT_PULSE_ENABLE = 45
    EVENT_ENABLE = 77
    START_CAMERAS = 78
    STOP_CAMERAS = 79
    ENABLE_ENCODERS = 82
    CAMERA0_FRAME = 92
    CAMERA0_FREQUENCY = 93
    CAMERA1_FRAME = 94
    CAMERA1_FREQUENCY = 95
    LED0_CURRENT = 73
    LED1_CURRENT = 74
    LED0_MAX_CURRENT = 75
    LED1_MAX_CURRENT = 76
    ENABLE_SERIAL_TIMESTAMP = 110
    MIMIC_PORT0_IR = 111
    MIMIC_PORT1_IR = 112
    MIMIC_PORT2_IR = 113
    MIMIC_PORT0_VALVE = 117
    MIMIC_PORT1_VALVE = 118
    MIMIC_PORT2_VALVE = 119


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
    DOPORT2 = 0x0004
    P0 = 0x0008  # SupplyPort0 (12 V reward valve).
    P1 = 0x0010  # SupplyPort1 (12 V), NOT DOPort1 (0x0002).
    SUPPLYPORT2 = 0x0020
    LED0 = 0x0040
    LED1 = 0x0080
    DO2 = 0x1000
    DO3 = 0x2000


OUTPUT_MASKS = {0: DigitalOutputs.P0, 1: DigitalOutputs.P1,
                2: DigitalOutputs.DO2, 3: DigitalOutputs.DO3,
                P2_DO: DigitalOutputs.DOPORT2, P2_DIO: DigitalOutputs.SUPPLYPORT2,
                LED0: DigitalOutputs.LED0, LED1: DigitalOutputs.LED1}


def output_label(channel: int | str) -> str:
    if channel in OPTICAL_CHANNELS:
        return {P2_DO: "P2 DO", P2_DIO: "P2 DIO", LED0: "LED0", LED1: "LED1"}[str(channel)]
    return f"P{channel}" if channel in (0, 1) else f"DO{channel}"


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


class HarpPulseTester:
    """Send one immediate pulse on the selected digital output."""

    def __init__(
        self,
        behavior_port: str,
        *,
        channel: int = 2,
        serial_factory: Callable[..., Any] | None = None,
        heartbeat_interval_s: float = 1.0,
    ) -> None:
        if channel not in (2, 3):
            raise ValueError("Test output must be DO2 or DO3")
        self.channel = channel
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
        """Run one active-high pulse and always leave the output low."""
        requested_width_s = float(width_s)
        if not self.behavior_port:
            raise ValueError("Harp Behavior port is required")
        maximum = 60.0 if self.channel == 3 else 86_400.0
        if not 0.001 <= requested_width_s <= maximum:
            raise ValueError(f"DO{self.channel} test width must be 0.001–{maximum:g} seconds")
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
            self._clear_both(serial_port)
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

            self._write(serial_port, self._output_frame(active=True))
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

            self._write(serial_port, self._output_frame(active=False))
            falling_perf = time.perf_counter()
            completed = not interrupted
            log.info(
                "Harp DO%d test pulse completed on %s (%.3f ms%s)",
                self.channel,
                self.behavior_port,
                (falling_perf - rising_perf) * 1000.0,
                " truncated" if interrupted else "",
            )
        finally:
            # A second clear is harmless and protects against exceptions after
            # the rising edge. It cannot create an additional TTL pulse.
            try:
                self._clear_both(serial_port)
            except Exception:
                log.exception("Could not force DO%d low after test pulse", self.channel)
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

    def _output_frame(self, *, active: bool) -> bytes:
        return build_harp_message(
            MSG_WRITE,
            Reg.OUTPUT_SET if active else Reg.OUTPUT_CLEAR,
            PayloadType.U16,
            int(DigitalOutputs.DO2 if self.channel == 2 else DigitalOutputs.DO3),
        )

    def _clear_both(self, serial_port: Any) -> None:
        failure = None
        for channel in (2, 3):
            try:
                self._write(serial_port, HarpCameraController._output_frame(channel, active=False))
            except Exception as exc:
                failure = exc
        if failure is not None:
            raise failure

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
        written = serial_port.write(frame)
        if written != len(frame):
            raise IOError("Incomplete Harp test output write")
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
        reward_test_sync: bool | None = None,
        camera_events: bool = True,
        serial_factory: Callable[..., Any] | None = None,
        heartbeat_interval_s: float = 1.0,
        clear_reply_timeout_s: float = 0.05,
        output_only: bool = False,
    ) -> None:
        selected = tuple(sorted(set(int(channel) for channel in channels)))
        piezo_settings = piezo or PiezoSettings(enabled=False)
        if any(channel not in (0, 1) for channel in selected):
            raise ValueError("channels may contain only Camera 0 and Camera 1")
        if not selected and not piezo_settings.enabled and not output_only:
            raise ValueError("select at least one camera event or Piezo")
        self.behavior_port = behavior_port
        self.channels = selected
        self.session = session
        self.piezo = piezo_settings
        self._camera_events = bool(camera_events and selected)
        self._output_only = output_only
        self._p1_prepared = False
        self._p1_original_pulse_mask: int | None = None
        self._do3_prepared = False
        self._do3_original_pulse_mask: int | None = None
        self._delivery_channels: tuple[int, int] | None = None
        self._delivery_original_pulse_mask: int | None = None
        self._optical_owned: set[str] = set()
        self._optical_original_pulse_mask: int | None = None
        self._optical_original_mimic: int | None = None
        self._led_configured_ma: dict[str, int] = {}
        self._config_lock = threading.Lock()
        self._pending_config: dict[tuple[int, int], dict[str, Any]] = {}
        self._serial_factory = serial_factory
        self._heartbeat_interval_s = max(
            0.01, float(heartbeat_interval_s)
        )

        self._serial = None
        self._serial_lock = threading.Lock()
        self._last_command_perf = 0.0
        self._command_gap_s = 0.002
        self._output_reply_timeout_s = max(0.005, float(clear_reply_timeout_s))
        self._output_reply_lock = threading.Lock()
        self._pending_outputs: dict[tuple[int, int], dict[str, Any]] = {}
        self._output_stats = {
            (channel, active): {"confirmed": 0, "retries": 0, "unconfirmed": 0}
            for channel in OUTPUT_MASKS for active in (False, True)
        }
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
        self._piezo_capacity = piezo_buffer_size
        self._piezo_times_buf = np.empty(piezo_buffer_size, dtype=np.float64)
        self._piezo_volts_buf = np.empty(piezo_buffer_size, dtype=np.float64)
        self._piezo_write_idx = 0
        self._piezo_buf_count = 0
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
        self._piezo_last_received_perf = 0.0
        self._raw_piezo_file = None
        self.on_piezo_sample = None
        settings = session.settings if session is not None else RecorderSettings()
        self._custom_task = (
            settings.active_custom_task
            if (session is not None and settings.is_custom_task)
            else None
        )
        self._behavioral = reward_test_sync is not None or (session is not None and settings.is_behavioral)
        self._reward_sync = reward_test_sync if reward_test_sync is not None else (self._behavioral and settings.behavioral_settings.reward_sync_pulse_enabled)
        self._trial_program = session is not None and settings.is_trial_program
        self._random_reward = session is not None and settings.program == PROGRAM_RANDOM_REWARD
        self._sound_do3_ttl = session is not None and settings.sound_do3_ttl
        if self._custom_task is not None:
            used = self._custom_task.used_channels
            marker_do3 = self._custom_task.uses_independent_do3_markers
            direct_do3 = self._custom_task.uses_direct_do3
            first_led0_v = next(
                (float(s.voltage_v) for s in self._custom_task.all_steps() if s.output == "LED0"),
                5.0,
            )
            first_led1_v = next(
                (float(s.voltage_v) for s in self._custom_task.all_steps() if s.output == "LED1"),
                5.0,
            )
            self._outputs = {
                0: PulseOutput(
                    0,
                    self._write_output_level,
                    enabled=True,
                    width_s=0.04,
                ),
                1: PulseOutput(1, self._write_output_level, enabled=(1 in used), width_s=0.1),
                2: PulseOutput(2, self._write_output_level, enabled=(2 in used), width_s=1.0),
                3: PulseOutput(
                    3,
                    self._write_output_level,
                    enabled=(marker_do3 or direct_do3),
                    width_s=self._custom_task.do3_pulse_width_ms / 1000.0,
                    interval_s=self._custom_task.do3_interval_s,
                    marker_mode=marker_do3,
                ),
                P2_DO: PulseTrainOutput(
                    P2_DO,
                    self._write_output_level,
                    PulseTrainSettings(enabled=(P2_DO in used)),
                ),
                P2_DIO: PulseTrainOutput(
                    P2_DIO,
                    self._write_output_level,
                    PulseTrainSettings(enabled=(P2_DIO in used)),
                ),
                LED0: PulseTrainOutput(
                    LED0,
                    self._write_output_level,
                    PulseTrainSettings(enabled=(LED0 in used), voltage_v=first_led0_v),
                ),
                LED1: PulseTrainOutput(
                    LED1,
                    self._write_output_level,
                    PulseTrainSettings(enabled=(LED1 in used), voltage_v=first_led1_v),
                ),
            }
        else:
            self._outputs = {
                0: PulseOutput(0, self._write_output_level, enabled=False,
                               width_s=settings.random_reward.p0_width_ms / 1000),
                1: PulseOutput(
                    1, self._write_output_level,
                    enabled=session is not None and settings.program == PROGRAM_P1,
                    width_s=settings.p1_pulse_width_ms / 1000,
                ),
                2: PulseOutput(
                    2, self._write_output_level,
                    enabled=session is not None and settings.task_do2_enabled,
                    width_s=settings.syringe_width_s,
                    delay_s=settings.do2_single_delay_s,
                ),
                3: PulseOutput(
                    3, self._write_output_level,
                    enabled=session is not None and settings.task_do3_enabled,
                    width_s=(
                        settings.sound_duration_s
                        if self._sound_do3_ttl
                        else settings.task_do3_width_ms / 1000.0
                    ),
                    interval_s=settings.task_do3_interval_s,
                    marker_mode=not self._sound_do3_ttl,
                ),
            }
            for channel in OPTICAL_CHANNELS:
                profile = (getattr(settings.optical, channel)
                           if session is not None and settings.program == PROGRAM_OPTICAL
                           else PulseTrainSettings(enabled=False))
                self._outputs[channel] = PulseTrainOutput(channel, self._write_output_level, profile)
        self._delivery: MirroredPulseOutput | None = None
        if self._random_reward:
            channel = settings.random_reward.channel
            self._outputs[2].enabled = channel == 2
            self._outputs[3] = PulseOutput(
                3, self._write_output_level, enabled=True,
                width_s=settings.random_reward.width_s, marker_mode=False,
            )
            self._delivery = self._make_delivery_output(
                channel, settings.random_reward.width_s, self._outputs[3],
            )
            self._outputs[channel] = self._delivery
        self.parser_errors = 0
        if self._behavioral:
            width = settings.behavioral_settings.reward_pulse_period_ms / 1000
            self._outputs[1].enabled = self._outputs[2].enabled = False
            self._outputs[3] = PulseOutput(3, self._write_output_level,
                enabled=self._reward_sync, width_s=width, marker_mode=False)
            self._delivery = self._make_delivery_output(0, width, self._outputs[3], sync=self._reward_sync)
            self._outputs[0] = self._delivery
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
        with self._output_reply_lock:
            output_stats = {key: dict(stats) for key, stats in self._output_stats.items()}
        with self._state_lock:
            piezo_rate_hz = self._piezo_rate_hz_locked()
            piezo_error = self._piezo_error_text_locked()
            return {
                "pulse_counts": dict(self._pulse_counts),
                "parsed_frames": self.parsed_frames,
                "parsed_addresses": dict(self.parsed_addresses),
                "parser_errors": self.parser_errors,
                "reader_error": self.reader_error,
                **{channel: {**self._outputs[channel].diagnostics,
                             "set_confirmation": output_stats[channel, True],
                             "clear_confirmation": output_stats[channel, False]}
                   for channel in OPTICAL_CHANNELS},
                "do2": {**self._outputs[2].diagnostics,
                        "set_confirmation": output_stats[2, True],
                        "clear_confirmation": output_stats[2, False]},
                "do3": {**self._outputs[3].diagnostics,
                        "set_confirmation": output_stats[3, True],
                        "clear_confirmation": output_stats[3, False]},
                "p1": {**self._outputs[1].diagnostics,
                       "set_confirmation": output_stats[1, True],
                       "clear_confirmation": output_stats[1, False]},
                "p0": {**self._outputs[0].diagnostics,
                       "set_confirmation": output_stats[0, True],
                       "clear_confirmation": output_stats[0, False]},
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
                    "last_received_perf": self._piezo_last_received_perf,
                },
            }

    @staticmethod
    def _downsample_minmax(
        times: np.ndarray, volts: np.ndarray, max_points: int
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return a peak-preserving min/max envelope with exact endpoints."""
        n = int(times.size)
        if n <= max_points or max_points < 6:
            return times, volts
        mid_t = times[1:-1]
        mid_v = volts[1:-1]
        mid_n = int(mid_v.size)
        total_bins = (max_points - 2) // 2
        if mid_n <= total_bins * 2:
            return times, volts
        step = (mid_n + total_bins - 1) // total_bins
        bulk_bins = mid_n // step
        bulk_n = bulk_bins * step
        t2 = mid_t[:bulk_n].reshape(bulk_bins, step)
        v2 = mid_v[:bulk_n].reshape(bulk_bins, step)
        imin = np.argmin(v2, axis=1)
        imax = np.argmax(v2, axis=1)
        lo = np.minimum(imin, imax)
        hi = np.maximum(imin, imax)
        rows = np.arange(bulk_bins)
        rem = mid_n - bulk_n
        out_len = 2 + bulk_bins * 2 + (2 if rem else 0)
        out_t = np.empty(out_len, dtype=np.float64)
        out_v = np.empty(out_len, dtype=np.float64)
        out_t[0] = times[0]
        out_v[0] = volts[0]
        end_bulk = 1 + bulk_bins * 2
        out_t[1:end_bulk:2] = t2[rows, lo]
        out_t[2:end_bulk:2] = t2[rows, hi]
        out_v[1:end_bulk:2] = v2[rows, lo]
        out_v[2:end_bulk:2] = v2[rows, hi]
        if rem:
            tv = mid_v[bulk_n:]
            tt = mid_t[bulk_n:]
            ri_min = int(np.argmin(tv))
            ri_max = int(np.argmax(tv))
            r_lo, r_hi = (ri_min, ri_max) if ri_min <= ri_max else (ri_max, ri_min)
            out_t[-3] = tt[r_lo]
            out_v[-3] = tv[r_lo]
            out_t[-2] = tt[r_hi]
            out_v[-2] = tv[r_hi]
        out_t[-1] = times[-1]
        out_v[-1] = volts[-1]
        return out_t, out_v

    def piezo_snapshot(self, *, max_points: int | None = None) -> dict[str, Any]:
        """Return one consistent copy of the bounded live trace."""
        with self._state_lock:
            count = self._piezo_buf_count
            if count == 0:
                times = np.empty(0, dtype=np.float64)
                volts = np.empty(0, dtype=np.float64)
                last_voltage_v = None
            elif count < self._piezo_capacity:
                times = self._piezo_times_buf[:count].copy()
                volts = self._piezo_volts_buf[:count].copy()
                last_voltage_v = float(volts[-1])
            else:
                idx = self._piezo_write_idx
                if idx == 0:
                    times = self._piezo_times_buf.copy()
                    volts = self._piezo_volts_buf.copy()
                else:
                    cap = self._piezo_capacity
                    tail = cap - idx
                    times = np.empty(cap, dtype=np.float64)
                    volts = np.empty(cap, dtype=np.float64)
                    times[:tail] = self._piezo_times_buf[idx:]
                    times[tail:] = self._piezo_times_buf[:idx]
                    volts[:tail] = self._piezo_volts_buf[idx:]
                    volts[tail:] = self._piezo_volts_buf[:idx]
                last_voltage_v = float(volts[-1])
            sample_count = self._piezo_sample_count
            effective_rate_hz = self._piezo_rate_hz_locked()
            error = self._piezo_error_text_locked()
        if max_points is not None and times.size > max_points:
            times, volts = self._downsample_minmax(times, volts, int(max_points))
        return {
            "enabled": self.piezo.enabled,
            "sample_count": sample_count,
            "effective_rate_hz": effective_rate_hz,
            "last_voltage_v": last_voltage_v,
            "times": times,
            "volts": volts,
            "error": error,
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
                    writer.writerow(["harp_elapsed_s"])
                    fh.flush()
                    self._pulse_files[channel] = fh
                    self._pulse_writers[channel] = writer

            if self.session is not None:
                for channel, output in self._outputs.items():
                    path = (
                        self.session.optical_pulses_path(channel) if channel in OPTICAL_CHANNELS
                        else self.session.p0_pulses_path() if channel == 0
                        else self.session.p1_pulses_path() if channel == 1
                        else self.session.do2_pulses_path() if channel == 2
                        else self.session.do3_pulses_path()
                    )
                    output.open_log(path, t0=self._t0)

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
                if self._behavioral:
                    name = "GoNoGo.bin" if self.session.settings.program == "gonogo" else "AudResponse.bin"
                    self._raw_piezo_file = open(self.session.folder / name, "wb")

            # Clear only this program's lines before enabling its outputs.
            if self._custom_task is not None:
                startup_channels = tuple(c for c in (0, 1, 2, 3, LED0, LED1) if self._outputs[c].enabled)
            elif self._behavioral:
                startup_channels = (0, 3) if self._reward_sync else (0,)
            else:
                startup_channels = (2, 3, *(c for c in (LED0, LED1) if self._outputs[c].enabled))
            if startup_channels:
                self._write_frames(
                    [self._output_frame(c, active=False) for c in startup_channels],
                    reset_input=False,
                    settle_s=0.02,
                )

            enable = build_harp_message(
                MSG_WRITE,
                Reg.EVENT_ENABLE,
                PayloadType.U8,
                int(CameraEvents.CAMERA0) if self._output_only else event_mask(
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
            optical_channels = tuple(c for c in OPTICAL_CHANNELS if self._outputs[c].enabled)
            if optical_channels:
                self.prepare_optical(optical_channels)
            if self._outputs[1].enabled:
                self.prepare_p1()
            if self._custom_task is not None:
                if self._custom_task.uses_direct_do3:
                    self.prepare_do3_direct()
                custom_delivery = tuple(c for c in (0, 2) if self._outputs[c].enabled)
                if custom_delivery:
                    self.prepare_custom_delivery(custom_delivery)
            else:
                if self._sound_do3_ttl:
                    self.prepare_do3_direct()
                if self._delivery is not None:
                    self.prepare_delivery(self._delivery.channel, sync=self._reward_sync if self._behavioral else True)
            log.info(
                "Harp stream opened in Active mode "
                "(%s; camera_events=%s; piezo=%s)",
                self.behavior_port,
                self.channels if self._camera_events else (),
                self.piezo.enabled,
            )
        except Exception:
            # Configuration can now fail after the reader starts. Stop/join it,
            # restore P1 configuration, and enter Standby before releasing COM5.
            self.close()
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

    def start_recording_outputs(
        self, *, recording_start_perf: float,
        automatic_stop_perf: float | None = None,
        on_trials_armed: Callable[[], None] | None = None,
    ) -> None:
        # DO2 is armed before waiting for the complete DO3 start marker. Its
        # zero-delay deadline must not be postponed by the marker width.
        try:
            if self._custom_task is not None:
                for channel in (0, 1, 2, *OPTICAL_CHANNELS):
                    if self._outputs[channel].enabled:
                        self._outputs[channel].arm_trials(origin=recording_start_perf)
                if self._outputs[3].enabled and not self._outputs[3].marker_mode:
                    self._outputs[3].arm_trials(origin=recording_start_perf)
                if on_trials_armed is not None:
                    on_trials_armed()
                if self._outputs[3].enabled and self._outputs[3].marker_mode:
                    self._outputs[3].start(
                        origin=recording_start_perf, deadline=automatic_stop_perf
                    )
                return
            if self._delivery is not None:
                self._delivery.arm_trials(origin=recording_start_perf)
                self._outputs[3].arm_trials(origin=recording_start_perf)
                if on_trials_armed is not None:
                    on_trials_armed()
                return
            if self._trial_program:
                for channel in (1, 2):
                    self._outputs[channel].arm_trials(origin=recording_start_perf)
                for channel in OPTICAL_CHANNELS:
                    if self._outputs[channel].enabled:
                        self._outputs[channel].arm_trials(origin=recording_start_perf)
                if self._sound_do3_ttl:
                    self._outputs[3].arm_trials(origin=recording_start_perf)
                if on_trials_armed is not None:
                    on_trials_armed()
            else:
                self._outputs[2].start(
                    origin=recording_start_perf, deadline=automatic_stop_perf
                )
            if not self._sound_do3_ttl:
                self._outputs[3].start(
                    origin=recording_start_perf, deadline=automatic_stop_perf
                )
        except Exception:
            if self._delivery is not None:
                self._delivery.cancel()
            self._outputs[0].cancel()
            self._outputs[1].cancel()
            self._outputs[2].cancel()
            self._outputs[3].cancel()
            self._force_outputs_low()
            raise

    def request_syringe_stop(self) -> None:
        for channel in OPTICAL_CHANNELS:
            self._outputs[channel].request_stop()
        if self._delivery is not None:
            self._delivery.request_stop()
        self._outputs[0].request_stop()
        self._outputs[2].request_stop()
        self._outputs[1].request_stop()
        if self._sound_do3_ttl or (self._custom_task is not None and not self._outputs[3].marker_mode):
            self._outputs[3].request_stop()

    def trial_pulse(self, channel: int) -> dict[str, Any]:
        if channel not in (1, 2) or not self._outputs[channel].enabled:
            raise ValueError("Trial output is not selected")
        return self._outputs[channel].trial_pulse()

    def trial_optical_train(self, channel: str, *, trial_index: int, scheduled_start: float) -> dict[str, Any]:
        if channel not in OPTICAL_CHANNELS or not self._outputs[channel].enabled:
            raise ValueError("Optical output is not selected")
        return self._outputs[channel].trial_train(trial_index=trial_index, scheduled_start=scheduled_start)

    def custom_pulse(
        self,
        channel: int | str,
        width_s: float,
        *,
        trial_index: int = 1,
        mirror_do3: bool = False,
    ) -> dict[str, Any]:
        if channel in OPTICAL_CHANNELS:
            return self.custom_optical_train(
                str(channel),
                trial_index=trial_index,
                scheduled_start=time.perf_counter(),
                width_ms=width_s * 1000.0,
                interval_s=max(0.004, width_s + 0.002),
                pulse_count=1,
            )
        if channel not in (0, 1, 2, 3) or not self._outputs[channel].enabled:
            raise ValueError(f"{output_label(channel)} output is not enabled for this task")
        primary = self._outputs[channel]
        primary.width_s = width_s
        if (
            mirror_do3
            and channel in (0, 2)
            and self._outputs[3].enabled
            and not self._outputs[3].marker_mode
        ):
            mirror = self._outputs[3]
            mirror.width_s = width_s
            def write_level(_channel, active):
                sent = self._write_output_mask_level(
                    (channel, 3), active, stop_event=primary._stop,
                )
                if active:
                    mirror._state = "high"
                return sent
            delivery = MirroredPulseOutput(
                channel,
                write_level,
                mirror=mirror,
                width_s=width_s,
                record_pulses=True,
                stop_event=primary._stop,
            )
            delivery._file = primary._file
            delivery._writer = primary._writer
            delivery._t0 = primary._t0
            delivery._started = primary._started
            delivery._deadline = primary._deadline
            try:
                return delivery.trial_pulse()
            finally:
                primary._counts["single"] += delivery._counts["single"]
                primary._width_count += delivery._width_count
                primary._width_total += delivery._width_total
                if delivery._width_min is not None:
                    primary._width_min = (
                        delivery._width_min
                        if primary._width_min is None
                        else min(primary._width_min, delivery._width_min)
                    )
                if delivery._width_max is not None:
                    primary._width_max = (
                        delivery._width_max
                        if primary._width_max is None
                        else max(primary._width_max, delivery._width_max)
                    )
                primary._last_edges = delivery._last_edges
                primary._state = delivery._state
                if delivery._error:
                    primary._record_error(RuntimeError(delivery._error))
        return primary.trial_pulse()

    def custom_optical_train(
        self,
        channel: str,
        *,
        trial_index: int,
        scheduled_start: float,
        width_ms: float,
        interval_s: float,
        pulse_count: int,
        voltage_v: float | None = None,
    ) -> dict[str, Any]:
        if channel not in OPTICAL_CHANNELS or not self._outputs[channel].enabled:
            raise ValueError(f"{output_label(channel)} output is not enabled for this task")
        output = self._outputs[channel]
        if channel in (LED0, LED1) and voltage_v is not None:
            self.set_led_voltage(channel, float(voltage_v))
        resolved_v = float(voltage_v if voltage_v is not None else output.profile.voltage_v)
        output.profile = PulseTrainSettings(
            enabled=True,
            delay_s=0.0,
            width_ms=float(width_ms),
            interval_s=float(interval_s),
            pulse_count=int(pulse_count),
            voltage_v=resolved_v,
        )
        output.width_s = float(width_ms) / 1000.0
        return output.trial_train(
            trial_index=trial_index, scheduled_start=scheduled_start
        )

    def trial_delivery_pulse(self) -> dict[str, Any]:
        if self._delivery is None:
            raise ValueError("Random reward/infusion is not selected")
        return self._delivery.trial_pulse()

    def _make_delivery_output(self, channel, width_s, mirror, *,
                              record_pulses=True, stop_event=None, sync=True):
        def write_level(_channel, active):
            sent = self._write_output_mask_level(
                (channel, 3) if sync else (channel,), active, stop_event=delivery._stop,
            )
            if active:
                mirror._state = "high"
            return sent
        delivery = MirroredPulseOutput(
            channel, write_level, mirror=mirror, width_s=width_s,
            record_pulses=record_pulses, stop_event=stop_event,
        )
        return delivery

    def set_recording_deadline(self, deadline: float) -> None:
        if not self._random_reward and not self._behavioral:
            self._outputs[3].set_deadline(deadline)

    def stop_recording_outputs(
        self, *, send_final: bool, automatic_stop_perf: float | None = None,
    ) -> None:
        for channel in OPTICAL_CHANNELS:
            self._outputs[channel].cancel()
        if self._random_reward or self._behavioral:
            self._delivery.cancel()
            if automatic_stop_perf is not None:
                PulseOutput.wait_until(automatic_stop_perf)
            self._force_outputs_low()
            return
        # Manual Stop requests syringe cancellation without delaying DO3.
        # Timed Stop leaves it available until its own absolute deadline.
        direct_do3 = self._sound_do3_ttl or (
            self._custom_task is not None and not self._outputs[3].marker_mode
        )
        if automatic_stop_perf is None:
            # Signal DO2 immediately, but do not join its acknowledgement/retry
            # work before DO3 finishes its independent final-marker protocol.
            self._outputs[0].request_stop()
            self._outputs[2].request_stop()
            self._outputs[1].request_stop()
            if direct_do3:
                self._outputs[3].request_stop()
        try:
            if direct_do3:
                self._outputs[3].cancel()
            else:
                self._outputs[3].finish_markers(
                    send_final=send_final, deadline=automatic_stop_perf
                )
        finally:
            if automatic_stop_perf is not None:
                PulseOutput.wait_until(automatic_stop_perf)
            self._outputs[0].cancel()
            self._outputs[2].cancel()
            self._outputs[1].cancel()
            self._force_outputs_low()

    @staticmethod
    def _output_frame(channel: int, *, active: bool) -> bytes:
        if channel not in OUTPUT_MASKS:
            raise ValueError("Output must be P0, P1, DO2 or DO3")
        return build_harp_message(
            MSG_WRITE,
            Reg.OUTPUT_SET if active else Reg.OUTPUT_CLEAR,
            PayloadType.U16,
            int(OUTPUT_MASKS[channel]),
        )

    def _write_command_locked(
        self, frame: bytes, *, before_write: Callable[[], None] | None = None,
    ) -> float:
        """One short, paced transaction; caller holds only the write lock."""
        serial_port = self._serial
        if serial_port is None:
            raise RuntimeError("Harp controller is not open")
        # USB/serial writes can be coalesced even when Python writes are locked.
        # Separate commands by 2 ms, including heartbeat and setup commands.
        # This never waits for a pulse's width, another scheduler, or a reply.
        PulseOutput.wait_until(self._last_command_perf + self._command_gap_s)
        if before_write is not None:
            before_write()
        written = serial_port.write(frame)
        if written != len(frame):
            raise IOError(f"Short Harp write to register {frame[2]}")
        serial_port.flush()
        self._last_command_perf = time.perf_counter()
        return self._last_command_perf

    def _write_output_level(
        self, channel: int, active: bool, *, stop_event: threading.Event | None = None,
    ) -> float:
        return self._write_output_mask_level((channel,), active, stop_event=stop_event)

    def _write_output_mask_level(
        self, channels: tuple[int, ...], active: bool, *,
        stop_event: threading.Event | None = None,
    ) -> float:
        serial_port = self._serial
        if serial_port is None:
            raise RuntimeError("Harp controller is not open")
        mask = sum(int(OUTPUT_MASKS[channel]) for channel in channels)
        frame = build_harp_message(MSG_WRITE, Reg.OUTPUT_SET if active else Reg.OUTPUT_CLEAR,
                                   PayloadType.U16, mask)
        # The serial driver's success is not proof that the board accepted a
        # command. Match BOTH register and mask, so DO3 SET cannot confirm DO2
        # SET, and a CLEAR reply cannot confirm a rising edge.
        # Never hold the write lock while waiting: DO3 and Piezo remain live.
        verify = (
            self._reader_thread is not None
            and not self._stop_reader.is_set()
        )
        key = (int(frame[2]), mask)
        edge_name = "set" if active else "clear"
        level_name = "HIGH" if active else "LOW"
        label = " + ".join(output_label(channel) for channel in channels)

        def check_rising_allowed() -> None:
            if active and (
                (stop_event is not None and stop_event.is_set())
                or any(not self._outputs[channel].rising_permitted() for channel in channels)
            ):
                raise IOError(f"{label} HIGH cancelled before confirmation; forcing LOW")

        for attempt in range(3 if verify else 1):
            pending: dict[str, Any] = {"event": threading.Event(), "error": False}
            if verify:
                with self._output_reply_lock:
                    self._pending_outputs[key] = pending
            try:
                with self._serial_lock:
                    sent_perf = self._write_command_locked(frame, before_write=check_rising_allowed)
                if not verify:
                    return sent_perf
                reply_deadline = sent_perf + self._output_reply_timeout_s
                # A sent HIGH may already be on the wire when Stop arrives.
                # Allow this bounded reply wait to finish; the pulse scheduler
                # clears immediately afterward. Check cancellation before any
                # new transmission, so Stop never causes a HIGH retry.
                pending["event"].wait(max(0.0, reply_deadline - time.perf_counter()))
                if pending["event"].is_set() and not pending["error"]:
                    with self._output_reply_lock:
                        for channel in channels:
                            self._output_stats[channel, active]["confirmed"] += 1
                    log.info("%s %s command acknowledged (attempt %d, %.6f s)",
                             label, level_name, attempt + 1, sent_perf - self._t0)
                    return sent_perf
                if attempt < 2:
                    with self._output_reply_lock:
                        for channel in channels:
                            self._output_stats[channel, active]["retries"] += 1
                    log.warning("%s %s not acknowledged; retrying only %s", label, edge_name, label)
            finally:
                if verify:
                    with self._output_reply_lock:
                        if self._pending_outputs.get(key) is pending:
                            del self._pending_outputs[key]
        with self._output_reply_lock:
            for channel in channels:
                self._output_stats[channel, active]["unconfirmed"] += 1
        raise IOError(f"{label} {level_name} was not confirmed by Harp after 3 {edge_name} attempts; check the physical output line")

    def _handle_output_reply(self, frame: bytes) -> None:
        self._handle_config_reply(frame)
        if frame[2] not in (int(Reg.OUTPUT_SET), int(Reg.OUTPUT_CLEAR)) or (frame[0] & ~MSG_ERROR_FLAG) != MSG_WRITE:
            return
        if (frame[4] & ~0x10) != int(PayloadType.U16):
            return
        offset = 11 if frame[4] & 0x10 else 5
        if len(frame) != offset + 3:
            return
        mask = int.from_bytes(frame[offset:offset + 2], "little")
        with self._output_reply_lock:
            pending = self._pending_outputs.get((int(frame[2]), mask))
            if pending is not None:
                pending["error"] = bool(frame[0] & MSG_ERROR_FLAG)
                pending["event"].set()

    def _force_outputs_low(self) -> None:
        if self._serial is None:
            return
        for channel in tuple(self._optical_owned):
            try:
                self._write_output_level(channel, False)
            except Exception as exc:
                self._outputs[channel]._record_error(exc)
        if self._delivery_channels is not None:
            try:
                self._write_output_mask_level(self._delivery_channels, False)
            except Exception as exc:
                for channel in self._delivery_channels:
                    self._outputs[channel]._record_error(exc)
        channels = ((0, 3) if self._reward_sync else (0,)) if self._behavioral else ((1, 2, 3) if self._p1_prepared else (2, 3))
        for channel in channels:
            if self._delivery_channels is not None and channel in self._delivery_channels:
                continue
            try:
                self._write_output_level(channel, False)
            except Exception as exc:
                self._outputs[channel]._record_error(exc)

    def prepare_p1(self) -> None:
        """Disable only P1's autonomous pulse timer; keep all other bits intact."""
        with self._config_lock:
            if self._p1_prepared:
                return
            # Flag before I/O so cleanup also clears a partially configured line.
            self._p1_prepared = True
            self._write_output_level(1, False)
            original = self._config_exchange(MSG_READ)
            self._p1_original_pulse_mask = original
            self._config_exchange(MSG_WRITE, original & ~int(DigitalOutputs.P1))

    def prepare_do3_direct(self) -> None:
        """Disable only DO3's autonomous pulse timer so sound TTL holds its full width."""
        with self._config_lock:
            if self._do3_prepared:
                return
            self._do3_prepared = True
            self._write_output_level(3, False)
            original = self._config_exchange(MSG_READ)
            self._do3_original_pulse_mask = original
            self._config_exchange(MSG_WRITE, original & ~int(DigitalOutputs.DO3))

    def restore_do3_direct(self) -> None:
        with self._config_lock:
            if self._do3_original_pulse_mask is not None:
                self._config_exchange(MSG_WRITE, self._do3_original_pulse_mask)
                self._do3_original_pulse_mask = None
            self._do3_prepared = False

    def set_do3_sound_ttl(
        self, active: bool, *, stop_event: threading.Event | None = None
    ) -> float:
        sent = self._write_output_level(3, active, stop_event=stop_event)
        if active:
            self._outputs[3]._state = "high"
        return sent

    def finish_do3_sound_ttl(
        self,
        rising: float | None,
        falling: float | None,
        *,
        completed: bool,
        record_pulses: bool = True,
    ) -> None:
        output = self._outputs[3]
        if rising is not None and falling is not None and record_pulses and output.enabled:
            output._log_pulse("single", rising, falling)
        if not output._error:
            output._state = "completed" if completed else "truncated"

    def record_do3_sound_error(self, exc: Exception) -> None:
        self._outputs[3]._record_error(exc)

    def prepare_delivery(self, channel: int, *, sync: bool = True) -> None:
        if channel not in (0, 2):
            raise ValueError("Delivery output must be P0 or DO2")
        owned = (channel, 3) if sync else (channel,)
        self.prepare_custom_delivery(owned)

    def prepare_custom_delivery(self, channels: tuple[int, ...]) -> None:
        with self._config_lock:
            owned = tuple(dict.fromkeys(channels))
            if not owned:
                return
            if self._delivery_channels == owned:
                return
            if self._delivery_channels is not None:
                raise RuntimeError("A different delivery output is already prepared")
            # Track ownership before I/O so even partial startup is cleared.
            self._delivery_channels = owned
            self._write_output_mask_level(self._delivery_channels, False)
            original = self._config_exchange(MSG_READ)
            self._delivery_original_pulse_mask = original
            mask = sum(int(OUTPUT_MASKS[c]) for c in owned)
            self._config_exchange(MSG_WRITE, original & ~mask)

    def _restore_delivery(self) -> None:
        with self._config_lock:
            if self._delivery_original_pulse_mask is not None:
                self._config_exchange(MSG_WRITE, self._delivery_original_pulse_mask)
                self._delivery_original_pulse_mask = None
            self._delivery_channels = None

    def run_test_reward(self, *, width_s: float, sync: bool, stop_event: threading.Event):
        if stop_event.is_set():
            return {"completed": False, "edges": None}
        mirror = PulseOutput(3, self._write_output_level, enabled=sync, width_s=width_s, marker_mode=False)
        pulse = self._make_delivery_output(0, width_s, mirror, sync=sync,
                                          record_pulses=False, stop_event=stop_event)
        try:
            self.prepare_delivery(0, sync=sync)
            return pulse.trial_pulse()
        finally:
            try:
                self._write_output_mask_level((0, 3) if sync else (0,), False)
            finally:
                self._restore_delivery()

    def run_test_delivery(self, *, channel: int, width_s: float,
                          stop_event: threading.Event) -> dict[str, Any]:
        """Use the recording pulse path without opening recording files."""
        if channel not in (0, 2) or not 0.001 <= width_s <= (60 if channel == 0 else 86_400):
            raise ValueError("Delivery test pulse width is out of range")
        if stop_event.is_set():
            return {"actual_width_s": 0.0, "completed": False,
                    "cancelled_before_start": True}
        mirror = PulseOutput(3, self._write_output_level, enabled=True,
                             width_s=width_s, marker_mode=False)
        delivery = self._make_delivery_output(channel, width_s, mirror,
                                             record_pulses=False, stop_event=stop_event)
        try:
            self.prepare_delivery(channel)
            result = delivery.trial_pulse()
            edges = result["edges"]
            return {**result, "requested_width_s": width_s,
                    "actual_width_s": edges[1] - edges[0] if edges else 0.0,
                    "cancelled_before_start": edges is None}
        finally:
            # Restore only after clearing the pair, even when HIGH was unconfirmed.
            try:
                self._write_output_mask_level((channel, 3), False)
            finally:
                self._restore_delivery()

    def set_led_voltage(self, channel: str, voltage_v: float) -> int:
        """Set Harp LED0/LED1 DAC current corresponding to 0.10–5.00 V across 50 Ω."""
        if channel not in (LED0, LED1):
            raise ValueError("LED voltage control requires LED0 or LED1")
        target_ma = led_voltage_to_current_ma(voltage_v)
        max_reg = Reg.LED0_MAX_CURRENT if channel == LED0 else Reg.LED1_MAX_CURRENT
        cur_reg = Reg.LED0_CURRENT if channel == LED0 else Reg.LED1_CURRENT
        with self._config_lock:
            if channel not in self._led_configured_ma:
                self._config_exchange(MSG_WRITE, 100, address=max_reg, payload_type=PayloadType.U8)
            if self._led_configured_ma.get(channel) != target_ma:
                self._config_exchange(MSG_WRITE, target_ma, address=cur_reg, payload_type=PayloadType.U8)
                self._led_configured_ma[channel] = target_ma
        self._outputs[channel].profile = dataclasses.replace(
            self._outputs[channel].profile, voltage_v=float(voltage_v)
        )
        return target_ma

    def prepare_optical(
        self,
        channels: tuple[str, ...],
        *,
        led_voltages: Mapping[str, float] | None = None,
    ) -> None:
        """Reserve P2 and LED optical lines; P2 DIO uses the firmware's valve mimic path."""
        if any(c not in OPTICAL_CHANNELS for c in channels):
            raise ValueError("Optical output must be P2 DO, P2 DIO, LED0, or LED1")
        with self._config_lock:
            new = set(channels) - self._optical_owned
            if not new:
                return
            original_mimic = None
            if P2_DIO in new:
                firmware = (self._read_config_u8(Reg.FIRMWARE_MAJOR),
                            self._read_config_u8(Reg.FIRMWARE_MINOR))
                # Harp Behavior #52 fixed the wrong GPIO direction in 3.4 source.
                # Older writes can acknowledge while leaving DIO pulled high.
                if firmware < (3, 4):
                    raise ValueError(
                        f"Harp Behavior firmware {firmware[0]}.{firmware[1]} cannot drive P2 DIO reliably. "
                        "Use P2 DO or install firmware containing the Harp DIO mimic fix (#52)."
                    )
                if self._read_config_u8(Reg.ENABLE_ENCODERS) & 4:
                    raise ValueError("P2 DIO is in use by the P2 encoder; disable the encoder before optical triggering.")
                if self._read_config_u8(Reg.ENABLE_SERIAL_TIMESTAMP) & 4:
                    raise ValueError("P2 valve output is in use by serial timestamp TX; disable it before DIO mirroring.")
                for register in (Reg.MIMIC_PORT0_IR, Reg.MIMIC_PORT1_IR, Reg.MIMIC_PORT2_IR,
                                 Reg.MIMIC_PORT0_VALVE, Reg.MIMIC_PORT1_VALVE, Reg.MIMIC_PORT2_VALVE):
                    value = self._read_config_u8(register)
                    if register == Reg.MIMIC_PORT2_VALVE:
                        if value not in (0, 3):
                            raise ValueError("P2 valve is already mirrored to another output; clear that mapping before optical triggering.")
                        original_mimic = value
                    elif value == 3:
                        raise ValueError(f"P2 DIO already has a mimic source (register {int(register)}); clear it before optical triggering.")
            original_mask = self._config_exchange(MSG_READ)
            # Claim ownership before writes so a partial setup is also cleared.
            if self._optical_original_pulse_mask is None:
                self._optical_original_pulse_mask = original_mask
            self._optical_owned.update(new)
            if P2_DIO in new:
                self._optical_original_mimic = original_mimic
            for channel in new:
                self._write_output_level(channel, False)
            if P2_DIO in new:
                self._config_exchange(MSG_WRITE, 3, address=Reg.MIMIC_PORT2_VALVE, payload_type=PayloadType.U8)
                self._write_output_level(P2_DIO, False)
                self._verify_p2_dio_low()
            for led_ch in (LED0, LED1):
                if led_ch in new:
                    voltage = (
                        float(led_voltages[led_ch])
                        if led_voltages and led_ch in led_voltages
                        else float(self._outputs[led_ch].profile.voltage_v)
                    )
                    max_reg = Reg.LED0_MAX_CURRENT if led_ch == LED0 else Reg.LED1_MAX_CURRENT
                    cur_reg = Reg.LED0_CURRENT if led_ch == LED0 else Reg.LED1_CURRENT
                    target_ma = led_voltage_to_current_ma(voltage)
                    self._config_exchange(MSG_WRITE, 100, address=max_reg, payload_type=PayloadType.U8)
                    self._config_exchange(MSG_WRITE, target_ma, address=cur_reg, payload_type=PayloadType.U8)
                    self._led_configured_ma[led_ch] = target_ma
                    self._outputs[led_ch].profile = dataclasses.replace(
                        self._outputs[led_ch].profile, voltage_v=voltage
                    )
            owned_mask = sum(int(OUTPUT_MASKS[c]) for c in self._optical_owned)
            self._config_exchange(MSG_WRITE, original_mask & ~owned_mask)

    def restore_optical(self) -> None:
        with self._config_lock:
            if not self._optical_owned:
                return
            failures = []
            low_confirmed = set()
            for channel in tuple(self._optical_owned):
                try:
                    self._write_output_level(channel, False)
                    if channel == P2_DIO and self._optical_original_mimic is not None:
                        self._verify_p2_dio_low()
                    low_confirmed.add(channel)
                except Exception as exc:
                    self._outputs[channel]._record_error(exc)
                    failures.append(exc)
            try:
                # Do not disconnect a mimic whose LOW could not be confirmed.
                if self._optical_original_mimic is not None and P2_DIO in low_confirmed:
                    self._config_exchange(MSG_WRITE, self._optical_original_mimic,
                                          address=Reg.MIMIC_PORT2_VALVE, payload_type=PayloadType.U8)
                    self._optical_original_mimic = None
                if self._optical_original_pulse_mask is not None:
                    mask = sum(int(OUTPUT_MASKS[c]) for c in self._optical_owned)
                    current = self._config_exchange(MSG_READ)
                    self._config_exchange(MSG_WRITE, (current & ~mask) | (self._optical_original_pulse_mask & mask))
            except Exception as exc:
                for channel in self._optical_owned:
                    self._outputs[channel]._record_error(exc)
                failures.append(exc)
            if failures:
                raise failures[0]
            self._optical_owned.clear()
            self._optical_original_pulse_mask = None
            self._led_configured_ma.clear()

    def _read_config_u8(self, register: Reg) -> int:
        return self._config_exchange(MSG_READ, address=register, payload_type=PayloadType.U8)

    def _verify_p2_dio_low(self) -> None:
        # The pin-state register samples the GPIO, while OutputClear replies
        # acknowledge only the source command.
        if self._read_config_u8(Reg.PORT_DIO_STATE) & 4:
            raise IOError(
                "Harp still reads P2 DIO HIGH after clearing the valve source. "
                "Check that the firmware includes the DIO mimic fix (#52) "
                "and check DIO to GND with the LED driver disconnected."
            )

    def _config_exchange(self, msg_type: int, value: int = 0, *,
                         address: int = Reg.OUTPUT_PULSE_ENABLE,
                         payload_type: PayloadType = PayloadType.U16) -> int:
        address = int(address)
        if msg_type == MSG_READ:
            body = bytes([MSG_READ, 4, address, 0xFF, int(payload_type)])
            frame = body + bytes([sum(body) & 0xFF])
        else:
            frame = build_harp_message(MSG_WRITE, address, payload_type, value)
        key = (msg_type, address)
        for _ in range(3):
            pending = {"event": threading.Event(), "error": False, "value": None,
                       "payload_type": int(payload_type),
                       "expected": value if msg_type == MSG_WRITE else None}
            with self._output_reply_lock:
                self._pending_config[key] = pending
            try:
                with self._serial_lock:
                    self._write_command_locked(frame)
                if pending["event"].wait(self._output_reply_timeout_s) and not pending["error"]:
                    return pending["value"]
            finally:
                with self._output_reply_lock:
                    self._pending_config.pop(key, None)
        raise IOError(f"Could not confirm output direct-control configuration (register {address})")

    def _handle_config_reply(self, frame: bytes) -> None:
        key = (frame[0] & ~MSG_ERROR_FLAG, frame[2])
        offset = 11 if frame[4] & 0x10 else 5
        payload_type = frame[4] & ~0x10
        size = {PayloadType.U8: 1, PayloadType.U16: 2}.get(payload_type)
        if size is None or len(frame) != offset + size + 1:
            return
        value = int.from_bytes(frame[offset:offset + size], "little")
        with self._output_reply_lock:
            pending = self._pending_config.get(key)
            if pending is not None and pending["payload_type"] == payload_type and (pending["expected"] is None or pending["expected"] == value):
                pending["error"] = bool(frame[0] & MSG_ERROR_FLAG)
                pending["value"] = value
                pending["event"].set()

    def run_test_pulse(
        self,
        *,
        channel: int | str,
        width_s: float,
        stop_event: threading.Event,
        voltage_v: float = 5.0,
    ) -> dict[str, Any]:
        """Test one line through the active reader without resetting input."""
        if channel not in OUTPUT_MASKS:
            raise ValueError("Test output must be P1, DO2, DO3, P2 DO, P2 DIO, LED0 or LED1")
        width = float(width_s)
        if not (0.002 if channel in OPTICAL_CHANNELS else 0.001) <= width <= (86_400.0 if channel == 2 else 60.0):
            raise ValueError(f"{output_label(channel)} test pulse width is out of range")
        if stop_event.is_set():
            return {"actual_width_s": 0.0, "completed": False,
                    "cancelled_before_start": True}
        rising = None
        falling = None
        try:
            if channel == 1:
                self.prepare_p1()
            if channel in OPTICAL_CHANNELS:
                self.prepare_optical(
                    (str(channel),),
                    led_voltages={str(channel): float(voltage_v)} if channel in (LED0, LED1) else None,
                )
            rising = self._write_output_level(channel, True, stop_event=stop_event)
            completed = PulseOutput.wait_until(rising + width, stop_event)
            falling = self._write_output_level(channel, False)
        finally:
            if channel in OPTICAL_CHANNELS:
                self.restore_optical()
            else:
                self._write_output_level(channel, False)
        return {
            "requested_width_s": width,
            "actual_width_s": falling - rising,
            "completed": completed,
            "cancelled_before_start": False,
        }

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.stop_recording_outputs(send_final=False)
        except Exception:
            log.exception("Could not stop the Harp output schedulers")
        if self._serial is not None:
            try:
                self._force_outputs_low()
            except Exception:
                log.exception("Could not force Harp outputs low during close")
        if self._serial is not None and self._camera_events:
            try:
                self.stop_all_outputs()
            except Exception:
                log.exception("Could not stop Harp camera outputs during close")
        try:
            self.restore_optical()
        except Exception:
            log.exception("Could not restore P2 optical configuration")
        if self._p1_original_pulse_mask is not None:
            try:
                self._config_exchange(MSG_WRITE, self._p1_original_pulse_mask)
            except Exception as exc:
                self._outputs[1]._record_error(exc)
        try:
            self.restore_do3_direct()
        except Exception as exc:
            self._outputs[3]._record_error(exc)
        try:
            self._restore_delivery()
        except Exception as exc:
            for channel in self._delivery_channels or ():
                self._outputs[channel]._record_error(exc)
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
                    self._write_command_locked(frame)
            if settle_s:
                time.sleep(settle_s)
        finally:
            self._pause_reader.clear()

    def _read_loop(self) -> None:
        serial_port = self._serial
        buffer = bytearray()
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
                buffer.extend(chunk)
                self._consume_bytearray(buffer)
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
            self._write_command_locked(frame)

    def _consume_frames(self, buffer: bytes) -> bytes:
        """Parse complete frames and resynchronize after corrupt boundaries."""
        buf = bytearray(buffer)
        self._consume_bytearray(buf)
        return bytes(buf)

    def _consume_bytearray(self, buf: bytearray) -> None:
        """Parse complete frames in-place and delete consumed prefix once."""
        pos = 0
        n = len(buf)
        try:
            while True:
                if n - pos < 2:
                    return
                if buf[pos] not in VALID_MESSAGE_TYPES:
                    pos += 1
                    self.parser_errors += 1
                    continue
                length = int(buf[pos + 1])
                if length < 4 or length > 126:
                    pos += 1
                    self.parser_errors += 1
                    continue
                total = 2 + length
                if n - pos < total:
                    # A corrupt byte can look like a valid message type followed by
                    # a plausible-but-wrong length. Do not wait indefinitely when a
                    # later complete, checksum-valid frame is already present.
                    recovered = self._find_complete_frame_start(buf, start=pos)
                    if recovered is not None:
                        self.parser_errors += recovered - pos
                        pos = recovered
                        continue
                    return
                if (sum(memoryview(buf)[pos : pos + total - 1]) & 0xFF) != buf[pos + total - 1]:
                    pos += 1
                    self.parser_errors += 1
                    continue
                frame = bytes(buf[pos : pos + total])
                pos += total
                self._handle_frame(frame)
        finally:
            if pos > 0:
                del buf[:pos]

    @staticmethod
    def _find_complete_frame_start(
        buffer: bytes | bytearray, *, start: int = 0
    ) -> int | None:
        n = len(buffer)
        view = memoryview(buffer)
        for index in range(start + 1, max(start + 1, n - 1)):
            if buffer[index] not in VALID_MESSAGE_TYPES:
                continue
            length = int(buffer[index + 1])
            if length < 4 or length > 126:
                continue
            total = 2 + length
            if index + total > n:
                continue
            if (sum(view[index : index + total - 1]) & 0xFF) == buffer[index + total - 1]:
                return index
        return None

    def _handle_frame(self, frame: bytes) -> None:
        if len(frame) < 6:
            return
        address = int(frame[2])
        if int(frame[0]) != MSG_EVENT:
            with self._state_lock:
                self.parsed_frames += 1
                self.parsed_addresses[address] = (
                    self.parsed_addresses.get(address, 0) + 1
                )
            self._handle_output_reply(frame)
            return
        payload_type = int(frame[4])
        timestamped = bool(payload_type & 0x10)
        if not timestamped or len(frame) < 12:
            with self._state_lock:
                self.parsed_frames += 1
                self.parsed_addresses[address] = (
                    self.parsed_addresses.get(address, 0) + 1
                )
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
            with self._state_lock:
                self.parsed_frames += 1
                self.parsed_addresses[address] = (
                    self.parsed_addresses.get(address, 0) + 1
                )
            return
        host_elapsed = time.perf_counter() - self._t0

        if address == int(Reg.ANALOG_DATA):
            self._handle_piezo_sample(
                0.0,
                frame[11:-1],
                harp_time=harp_time,
                host_elapsed=host_elapsed,
                count_address=address,
            )
            return

        if address not in (int(Reg.CAMERA0_FRAME), int(Reg.CAMERA1_FRAME)):
            with self._state_lock:
                self.parsed_frames += 1
                self.parsed_addresses[address] = (
                    self.parsed_addresses.get(address, 0) + 1
                )
                if self._harp_offset is None:
                    self._harp_offset = harp_time - host_elapsed
            return

        channel = 0 if address == int(Reg.CAMERA0_FRAME) else 1
        pulse_writer = self._pulse_writers.get(channel)
        with self._state_lock:
            self.parsed_frames += 1
            self.parsed_addresses[address] = (
                self.parsed_addresses.get(address, 0) + 1
            )
            if self._harp_offset is None:
                self._harp_offset = harp_time - host_elapsed
            elapsed = harp_time - self._harp_offset
            if pulse_writer is None:
                return
            pulse_index = self._pulse_counts[channel]
            self._pulse_counts[channel] = pulse_index + 1

        pulse_writer.writerow(
            [f"{elapsed:.6f}"]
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
        self,
        elapsed: float,
        payload: bytes,
        *,
        harp_time: float | None = None,
        host_elapsed: float | None = None,
        count_address: int | None = None,
    ) -> None:
        if not self.piezo.enabled or len(payload) < 2:
            if count_address is not None:
                with self._state_lock:
                    self.parsed_frames += 1
                    self.parsed_addresses[count_address] = (
                        self.parsed_addresses.get(count_address, 0) + 1
                    )
                    if harp_time is not None and host_elapsed is not None and self._harp_offset is None:
                        self._harp_offset = harp_time - host_elapsed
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
        self._piezo_last_received_perf = time.perf_counter()

        with self._state_lock:
            if count_address is not None:
                self.parsed_frames += 1
                self.parsed_addresses[count_address] = (
                    self.parsed_addresses.get(count_address, 0) + 1
                )
            if harp_time is not None and host_elapsed is not None:
                if self._harp_offset is None:
                    self._harp_offset = harp_time - host_elapsed
                elapsed = harp_time - self._harp_offset
            previous_elapsed = self._piezo_last_elapsed
            if self._piezo_first_elapsed is None:
                self._piezo_first_elapsed = elapsed
            self._piezo_last_elapsed = elapsed
            self._piezo_sample_count += 1
            idx = self._piezo_write_idx
            self._piezo_times_buf[idx] = elapsed
            self._piezo_volts_buf[idx] = voltage_v
            cap = self._piezo_capacity
            self._piezo_write_idx = (idx + 1) % cap
            if self._piezo_buf_count < cap:
                self._piezo_buf_count += 1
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
                if self._raw_piezo_file is not None:
                    self._raw_piezo_file.write(struct.pack("<d", elapsed) + payload[:channel_count * 2])
                writer.writerow(
                    [
                        f"{elapsed:.6f}",
                        f"{voltage_v:.6f}",
                    ]
                )
                now = time.perf_counter()
                if now - self._piezo_last_flush >= 1.0:
                    fh.flush()
                    if self._raw_piezo_file is not None:
                        self._raw_piezo_file.flush()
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
        callback = self.on_piezo_sample
        if callback is not None and not self._piezo_error:
            callback(elapsed, voltage_v)

    def _close_files_and_serial(self) -> None:
        if self._raw_piezo_file is not None:
            try:
                self._raw_piezo_file.close()
            except Exception as exc:
                self._piezo_error = str(exc)
            self._raw_piezo_file = None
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
            except Exception as exc:
                self._piezo_error = str(exc)
            finally:
                try:
                    self._piezo_file.close()
                except Exception as exc:
                    self._piezo_error = str(exc)
            self._piezo_file = None
            self._piezo_writer = None
        for output in self._outputs.values():
            output.close()
        if self._serial is not None:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None
