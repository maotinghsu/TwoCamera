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
import queue
import struct
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

import numpy as np

from .alignment import HarpEdgeRecord
from .runtime_tuning import configure_serial_buffers, is_high_res_timer_active
from .session import RecordingSession
from .settings import (
    B2_DO0,
    B2_DO1,
    B2_DO2,
    B2_DO3,
    B2_PWM_CHANNELS,
    B2_PWM_LABELS,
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
    PwmBurstSettings,
    RecorderSettings,
    do3_pwm_params,
    hw_pulse_width_ms,
    led_voltage_to_current_ma,
)
from .outputs import (
    PulseCancelledBeforeSend,
    PulseOutput,
    PulseTrainOutput,
    PwmBurstOutput,
)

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
    DIGITAL_INPUT_STATE = 32
    OUTPUT_SET = 34
    OUTPUT_CLEAR = 35
    PORT_DIO_STATE = 43
    ANALOG_DATA = 44
    OUTPUT_PULSE_ENABLE = 45
    PULSE_DO_PORT0 = 46
    PULSE_DO_PORT1 = 47
    PULSE_DO_PORT2 = 48
    PULSE_SUPPLY_PORT0 = 49
    PULSE_SUPPLY_PORT1 = 50
    PULSE_SUPPLY_PORT2 = 51
    PULSE_LED0 = 52
    PULSE_LED1 = 53
    PULSE_DO0 = 56
    PULSE_DO1 = 57
    PULSE_DO2 = 58
    PULSE_DO3 = 59
    PWM_FREQUENCY_DO0 = 60
    PWM_FREQUENCY_DO1 = 61
    PWM_FREQUENCY_DO2 = 62
    PWM_FREQUENCY_DO3 = 63
    PWM_DUTY_CYCLE_DO0 = 64
    PWM_DUTY_CYCLE_DO1 = 65
    PWM_DUTY_CYCLE_DO2 = 66
    PWM_DUTY_CYCLE_DO3 = 67
    PWM_START = 68
    PWM_STOP = 69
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


class PwmOutputs(enum.IntFlag):
    DO0 = 0x01
    DO1 = 0x02
    DO2 = 0x04
    DO3 = 0x08


class CameraEvents(enum.IntFlag):
    PORT_DI = 0x01
    ANALOG_DATA = 0x04
    CAMERA0 = 0x08
    CAMERA1 = 0x10


P2_DI_BIT = 0x04


class DigitalOutputs(enum.IntFlag):
    DOPORT2 = 0x0004
    P0 = 0x0008  # SupplyPort0 (12 V reward valve).
    P1 = 0x0010  # SupplyPort1 (12 V), NOT DOPort1 (0x0002).
    SUPPLYPORT2 = 0x0020
    LED0 = 0x0040
    LED1 = 0x0080
    DO0 = 0x0400
    DO1 = 0x0800
    DO2 = 0x1000
    DO3 = 0x2000


OUTPUT_MASKS = {
    "do0": DigitalOutputs.DO0,
    "do1": DigitalOutputs.DO1,
    0: DigitalOutputs.P0,
    1: DigitalOutputs.P1,
    2: DigitalOutputs.DO2,
    3: DigitalOutputs.DO3,
    P2_DO: DigitalOutputs.DOPORT2,
    P2_DIO: DigitalOutputs.SUPPLYPORT2,
    LED0: DigitalOutputs.LED0,
    LED1: DigitalOutputs.LED1,
}

PULSE_WIDTH_REGISTERS: dict[int | str, Reg] = {
    "do0": Reg.PULSE_DO0,
    "do1": Reg.PULSE_DO1,
    0: Reg.PULSE_SUPPLY_PORT0,
    1: Reg.PULSE_SUPPLY_PORT1,
    2: Reg.PULSE_DO2,
    3: Reg.PULSE_DO3,
    P2_DO: Reg.PULSE_DO_PORT2,
    P2_DIO: Reg.PULSE_SUPPLY_PORT2,
    LED0: Reg.PULSE_LED0,
    LED1: Reg.PULSE_LED1,
}

PWM_CHANNEL_SPECS: dict[
    int | str, tuple[PwmOutputs, DigitalOutputs, int | str, Reg, Reg, Reg]
] = {
    "do0": (PwmOutputs.DO0, DigitalOutputs.DO0, "do0", Reg.PULSE_DO0, Reg.PWM_FREQUENCY_DO0, Reg.PWM_DUTY_CYCLE_DO0),
    "do1": (PwmOutputs.DO1, DigitalOutputs.DO1, "do1", Reg.PULSE_DO1, Reg.PWM_FREQUENCY_DO1, Reg.PWM_DUTY_CYCLE_DO1),
    2: (PwmOutputs.DO2, DigitalOutputs.DO2, 2, Reg.PULSE_DO2, Reg.PWM_FREQUENCY_DO2, Reg.PWM_DUTY_CYCLE_DO2),
    3: (PwmOutputs.DO3, DigitalOutputs.DO3, 3, Reg.PULSE_DO3, Reg.PWM_FREQUENCY_DO3, Reg.PWM_DUTY_CYCLE_DO3),
    B2_DO0: (PwmOutputs.DO0, DigitalOutputs.DO0, "do0", Reg.PULSE_DO0, Reg.PWM_FREQUENCY_DO0, Reg.PWM_DUTY_CYCLE_DO0),
    B2_DO1: (PwmOutputs.DO1, DigitalOutputs.DO1, "do1", Reg.PULSE_DO1, Reg.PWM_FREQUENCY_DO1, Reg.PWM_DUTY_CYCLE_DO1),
    B2_DO2: (PwmOutputs.DO2, DigitalOutputs.DO2, 2, Reg.PULSE_DO2, Reg.PWM_FREQUENCY_DO2, Reg.PWM_DUTY_CYCLE_DO2),
    B2_DO3: (PwmOutputs.DO3, DigitalOutputs.DO3, 3, Reg.PULSE_DO3, Reg.PWM_FREQUENCY_DO3, Reg.PWM_DUTY_CYCLE_DO3),
}


def output_label(channel: int | str) -> str:
    if channel in B2_PWM_LABELS:
        return B2_PWM_LABELS[str(channel)]
    if channel in ("do0", "do1"):
        return str(channel).upper()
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
    channels: set[int] | tuple[int, ...],
    *,
    include_piezo: bool = False,
    include_port_di: bool = False,
) -> int:
    mask = int(CameraEvents.ANALOG_DATA) if include_piezo else 0
    if include_port_di:
        mask |= int(CameraEvents.PORT_DI)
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
                port = factory(
                    self.behavior_port,
                    baudrate=1_000_000,
                    timeout=0.1,
                    write_timeout=2.0,
                )
                configure_serial_buffers(port, rx_size=131_072, tx_size=16_384)
                return port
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
        board_id: str = "B1",
        camera_pin_map: Mapping[int, int] | None = None,
        enable_p2di_sync: bool = False,
    ) -> None:
        selected = tuple(sorted(set(int(channel) for channel in channels)))
        piezo_settings = piezo or PiezoSettings(enabled=False)
        if any(channel not in (0, 1) for channel in selected):
            raise ValueError("channels may contain only Camera 0 and Camera 1")
        if not selected and not piezo_settings.enabled and not output_only:
            raise ValueError("select at least one camera event or Piezo")
        self.behavior_port = behavior_port
        self.board_id = str(board_id or "B1")
        self.channels = selected
        self._camera_pin_map = {
            int(phys): int(logical)
            for phys, logical in (
                camera_pin_map.items()
                if camera_pin_map is not None
                else ((ch, ch) for ch in selected)
            )
            if int(phys) in selected
        }
        for phys in selected:
            self._camera_pin_map.setdefault(phys, phys)
        self._logical_channels = tuple(sorted(set(self._camera_pin_map.values())))
        self.session = session
        self.piezo = piezo_settings
        self._camera_events = bool(camera_events and selected)
        self._output_only = output_only
        self._enable_p2di_sync = bool(enable_p2di_sync and session is not None)
        self._original_enable_encoders: int | None = None
        self._p2di_encoder_cleared = False
        self._p2di_encoder_restored = False
        self._p2di_file: Any | None = None
        self._p2di_writer: Any | None = None
        self._p2di_last_flush = 0.0
        self._last_p2di_high: bool | None = None
        self._p2di_events: list[HarpEdgeRecord] = []
        self._host_harp_anchors: list[tuple[float, float]] = []
        self._last_anchor_perf = -1.0
        self._last_reply_harp_elapsed: dict[tuple[Any, ...], float] = {}
        self._p1_prepared = False
        self._p1_original_pulse_mask: int | None = None
        self._do3_prepared = False
        self._do3_original_pulse_mask: int | None = None
        self._delivery_channels: tuple[int | str, ...] | None = None
        self._delivery_original_pulse_mask: int | None = None
        self._optical_owned: set[str] = set()
        self._optical_hw_pulse_channels: set[str] = set()
        self._optical_original_pulse_mask: int | None = None
        self._p2_do_original_pulse_ms: int | None = None
        self._optical_original_mimic: int | None = None
        self._initial_pulse_mask: int | None = None
        self._owned_pulse_mask_bits: int = 0
        self._original_pulse_widths: dict[Reg, int] = {}
        self._programmed_pulse_widths: dict[Reg, int] = {}
        self._pwm_original_regs: dict[int | str, tuple[int, int, int]] = {}
        self._pwm_prepared_channels: set[int | str] = set()
        self._pwm_burst_specs: dict[int | str, tuple[int, int, int | None]] = {}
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
            for channel in (*OUTPUT_MASKS, *B2_PWM_CHANNELS) for active in (False, True)
        }
        self._pause_reader = threading.Event()
        self._stop_reader = threading.Event()
        self._reader_thread: threading.Thread | None = None
        self._keepalive_thread: threading.Thread | None = None
        self._disk_queue: queue.Queue[list[tuple[Any, ...]] | None] = queue.Queue()
        self._disk_writer_thread: threading.Thread | None = None
        self._disk_cond = threading.Condition()
        self._disk_pending = 0
        self._t0 = 0.0
        self._harp_offset: float | None = None
        self._state_lock = threading.Lock()
        self._pulse_counts = {channel: 0 for channel in self._logical_channels}
        self._pulse_files: dict[int, Any] = {}
        self._pulse_writers: dict[int, Any] = {}
        self._last_flush = {channel: 0.0 for channel in self._logical_channels}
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
        self._reward_sync = False
        self._trial_program = session is not None and settings.is_trial_program
        self._random_reward = session is not None and settings.program == PROGRAM_RANDOM_REWARD
        self._sound_do3_ttl = False
        if self._custom_task is not None:
            used = self._custom_task.used_channels_for_board(self.board_id)
            marker_do3 = (
                bool(settings.task_do3_enabled)
                if self.board_id == "B1"
                else False
            )
            direct_do3 = (
                False
                if self.board_id == "B1"
                else (3 in used)
            )
            do3_width_s = self._custom_task.do3_pulse_width_ms / 1000.0
            do3_pwm = (
                do3_pwm_params(self._custom_task.do3_interval_s, self._custom_task.do3_pulse_width_ms)
                if (marker_do3 and getattr(self._custom_task, "do3_hardware_pwm", True))
                else None
            )
            do3_hw_pulse = bool(
                marker_do3
                and do3_pwm is None
                and hw_pulse_width_ms(do3_width_s) is not None
            )
            port_prefix = "B2:" if self.board_id == "B2" else ""
            first_led0_v = next(
                (
                    float(s.voltage_v)
                    for s in self._custom_task.all_steps()
                    if s.output == f"{port_prefix}LED0"
                ),
                5.0,
            )
            first_led1_v = next(
                (
                    float(s.voltage_v)
                    for s in self._custom_task.all_steps()
                    if s.output == f"{port_prefix}LED1"
                ),
                5.0,
            )
            self._outputs = {
                "do0": PulseOutput(
                    "do0",
                    self._write_output_level,
                    enabled=("do0" in used and 0 not in self.channels),
                    width_s=0.1,
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                "do1": PulseOutput(
                    "do1",
                    self._write_output_level,
                    enabled=("do1" in used and 1 not in self.channels),
                    width_s=0.1,
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                0: PulseOutput(
                    0,
                    self._write_output_level,
                    enabled=(True if self.board_id == "B1" else (0 in used)),
                    width_s=0.04,
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                1: PulseOutput(
                    1,
                    self._write_output_level,
                    enabled=(1 in used),
                    width_s=0.1,
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                2: PulseOutput(
                    2,
                    self._write_output_level,
                    enabled=(2 in used),
                    width_s=1.0,
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                3: PulseOutput(
                    3,
                    self._write_output_level,
                    enabled=(marker_do3 or direct_do3),
                    width_s=do3_width_s,
                    interval_s=self._custom_task.do3_interval_s,
                    marker_mode=marker_do3,
                    hardware_pulse=do3_hw_pulse,
                    hardware_pwm=(do3_pwm is not None),
                    pwm_frequency_hz=(do3_pwm[0] if do3_pwm is not None else None),
                    pwm_duty_cycle_pct=(do3_pwm[1] if do3_pwm is not None else None),
                    write_pwm_state=(
                        (lambda active: self._write_pwm_channel(3, start=active))
                        if do3_pwm is not None
                        else None
                    ),
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                P2_DO: PulseTrainOutput(
                    P2_DO,
                    self._write_output_level,
                    PulseTrainSettings(enabled=(P2_DO in used)),
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                P2_DIO: PulseTrainOutput(
                    P2_DIO,
                    self._write_output_level,
                    PulseTrainSettings(enabled=(P2_DIO in used)),
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                LED0: PulseTrainOutput(
                    LED0,
                    self._write_output_level,
                    PulseTrainSettings(enabled=(LED0 in used), voltage_v=first_led0_v),
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                LED1: PulseTrainOutput(
                    LED1,
                    self._write_output_level,
                    PulseTrainSettings(enabled=(LED1 in used), voltage_v=first_led1_v),
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
            }
            for b2_ch in B2_PWM_CHANNELS:
                self._outputs[b2_ch] = PwmBurstOutput(
                    lambda active, ch=b2_ch: self._write_pwm_level(ch, active),
                    PwmBurstSettings(enabled=False),
                    channel=b2_ch,
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                )
        else:
            is_b2_optical = (
                self.board_id == "B2"
                and session is not None
                and settings.program == PROGRAM_OPTICAL
            )
            p1_enabled = (not is_b2_optical) and session is not None and settings.program == PROGRAM_P1
            p1_width_s = settings.p1_pulse_width_ms / 1000
            do2_enabled = (not is_b2_optical) and session is not None and settings.task_do2_enabled
            do2_width_s = settings.syringe_width_s
            do3_enabled = (self.board_id != "B2") and session is not None and settings.task_do3_enabled
            do3_marker = True
            do3_width_s = settings.task_do3_width_ms / 1000.0
            do3_pwm = (
                do3_pwm_params(settings.task_do3_interval_s, settings.task_do3_width_ms)
                if (
                    do3_enabled
                    and settings.task_do3_hardware_pwm
                )
                else None
            )
            do3_hw_pulse = bool(
                do3_enabled
                and do3_pwm is None
                and hw_pulse_width_ms(do3_width_s) is not None
            )
            self._outputs = {
                "do0": PulseOutput(
                    "do0", self._write_output_level, enabled=False, width_s=0.1,
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                "do1": PulseOutput(
                    "do1", self._write_output_level, enabled=False, width_s=0.1,
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                0: PulseOutput(
                    0, self._write_output_level, enabled=False,
                    width_s=settings.random_reward.p0_width_ms / 1000,
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                1: PulseOutput(
                    1, self._write_output_level,
                    enabled=p1_enabled,
                    width_s=p1_width_s,
                    hardware_pulse=bool(p1_enabled and hw_pulse_width_ms(p1_width_s) is not None),
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                2: PulseOutput(
                    2, self._write_output_level,
                    enabled=do2_enabled,
                    width_s=do2_width_s,
                    delay_s=settings.do2_single_delay_s,
                    hardware_pulse=bool(
                        do2_enabled
                        and not self._random_reward
                        and hw_pulse_width_ms(do2_width_s) is not None
                    ),
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
                3: PulseOutput(
                    3, self._write_output_level,
                    enabled=do3_enabled,
                    width_s=do3_width_s,
                    interval_s=settings.task_do3_interval_s,
                    marker_mode=do3_marker,
                    hardware_pulse=do3_hw_pulse,
                    hardware_pwm=(do3_pwm is not None),
                    pwm_frequency_hz=(do3_pwm[0] if do3_pwm is not None else None),
                    pwm_duty_cycle_pct=(do3_pwm[1] if do3_pwm is not None else None),
                    write_pwm_state=(
                        (lambda active: self._write_pwm_channel(3, start=active))
                        if do3_pwm is not None
                        else None
                    ),
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                ),
            }
            for channel in OPTICAL_CHANNELS:
                profile = (getattr(settings.optical, channel)
                           if (not is_b2_optical) and session is not None and settings.program == PROGRAM_OPTICAL
                           else PulseTrainSettings(enabled=False))
                hw_pulse = bool(
                    (not is_b2_optical)
                    and session is not None
                    and settings.program == PROGRAM_OPTICAL
                    and settings.optical.hardware_pulse_enabled(channel)
                    and hw_pulse_width_ms(profile.width_ms / 1000.0) is not None
                )
                self._outputs[channel] = PulseTrainOutput(
                    channel,
                    self._write_output_level,
                    profile,
                    hardware_pulse=hw_pulse,
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                )
            for b2_ch in B2_PWM_CHANNELS:
                b2_profile = (
                    getattr(settings.optical, b2_ch)
                    if is_b2_optical
                    else PwmBurstSettings(enabled=False)
                )
                self._outputs[b2_ch] = PwmBurstOutput(
                    lambda active, ch=b2_ch: self._write_pwm_level(ch, active),
                    b2_profile,
                    channel=b2_ch,
                    resolve_harp_time=self._resolve_output_harp_elapsed,
                )
        self._delivery: PulseOutput | None = None
        if self._random_reward:
            channel = settings.random_reward.channel
            deliv_hw = hw_pulse_width_ms(settings.random_reward.width_s) is not None
            self._outputs[2].enabled = channel == 2
            self._delivery = self._make_delivery_output(
                channel, settings.random_reward.width_s,
                hardware_pulse=deliv_hw,
            )
            self._outputs[channel] = self._delivery
        self.parser_errors = 0
        if self._behavioral:
            width = settings.behavioral_settings.reward_pulse_period_ms / 1000
            rew_hw = hw_pulse_width_ms(width) is not None
            self._outputs[1].enabled = self._outputs[2].enabled = False
            self._delivery = self._make_delivery_output(
                0, width, hardware_pulse=rew_hw,
            )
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
    def piezo_sample_count(self) -> int:
        with self._state_lock:
            return self._piezo_sample_count

    @property
    def harp_offset(self) -> float | None:
        with self._state_lock:
            return self._harp_offset

    @property
    def host_harp_anchors(self) -> list[tuple[float, float]]:
        with self._state_lock:
            return list(self._host_harp_anchors)

    @property
    def p2di_events(self) -> list[HarpEdgeRecord]:
        with self._state_lock:
            return list(self._p2di_events)

    @property
    def do3_alignment_edges(self) -> list[HarpEdgeRecord]:
        return self._outputs[3].alignment_edges

    @property
    def output_log_paths(self) -> list[Any]:
        return [out.log_path for out in self._outputs.values() if getattr(out, "log_path", None) is not None]

    def _record_anchor_locked(self, host_elapsed: float, elapsed: float, *, force: bool = False) -> None:
        if len(self._host_harp_anchors) >= 4096 and not force:
            return
        if not force and self._last_anchor_perf >= 0.0 and (host_elapsed - self._last_anchor_perf) < 0.1:
            return
        self._last_anchor_perf = host_elapsed
        self._host_harp_anchors.append((float(host_elapsed), float(elapsed)))

    def _record_harp_reply_time(
        self,
        key: tuple[Any, ...],
        harp_time: float | None,
        sent_perf: float,
    ) -> float | None:
        if harp_time is None:
            return None
        host_elapsed = float(sent_perf - self._t0)
        with self._state_lock:
            if self._harp_offset is None:
                self._harp_offset = float(harp_time) - host_elapsed
            elapsed = float(harp_time) - self._harp_offset
            self._record_anchor_locked(host_elapsed, elapsed, force=True)
            self._last_reply_harp_elapsed[key] = elapsed
            return elapsed

    def host_to_harp_elapsed(self, perf: float) -> float | None:
        host_elapsed = float(perf - self._t0)
        with self._state_lock:
            if self._harp_offset is None:
                return None
            if self._host_harp_anchors:
                last_host, last_harp = self._host_harp_anchors[-1]
                return host_elapsed + (last_harp - last_host)
            return host_elapsed

    def _resolve_output_harp_elapsed(
        self,
        channel: int | str,
        active: bool,
        perf: float,
    ) -> float | None:
        with self._state_lock:
            for key in (("pwm", channel, bool(active)), ("io", channel, bool(active))):
                if key in self._last_reply_harp_elapsed:
                    return self._last_reply_harp_elapsed.pop(key)
        return self.host_to_harp_elapsed(perf)

    def health_error(self) -> str:
        """Fast lock-minimal health check for 50 Hz watchdogs (no output lock/dict copy)."""
        self._wait_disk_briefly()
        with self._state_lock:
            return self._piezo_error_text_locked()

    def _wait_disk_briefly(self, max_pending: int = 16, timeout_s: float = 0.005) -> None:
        if self._disk_writer_thread is None or not self._disk_writer_thread.is_alive():
            return
        with self._disk_cond:
            if 0 < self._disk_pending <= max_pending:
                self._disk_cond.wait(timeout=timeout_s)

    @property
    def diagnostics(self) -> dict[str, Any]:
        self._wait_disk_briefly()
        with self._output_reply_lock:
            output_stats = {key: dict(stats) for key, stats in self._output_stats.items()}
        with self._state_lock:
            piezo_rate_hz = self._piezo_rate_hz_locked()
            piezo_error = self._piezo_error_text_locked()
            return {
                "board_id": self.board_id,
                "pulse_counts": dict(self._pulse_counts),
                "parsed_frames": self.parsed_frames,
                "parsed_addresses": dict(self.parsed_addresses),
                "parser_errors": self.parser_errors,
                "reader_error": self.reader_error,
                **{channel: {**self._outputs[channel].diagnostics,
                             "set_confirmation": output_stats[channel, True],
                             "clear_confirmation": output_stats[channel, False]}
                   for channel in (*OPTICAL_CHANNELS, *B2_PWM_CHANNELS)},
                "do0": {**self._outputs["do0"].diagnostics,
                        "set_confirmation": output_stats["do0", True],
                        "clear_confirmation": output_stats["do0", False]},
                "do1": {**self._outputs["do1"].diagnostics,
                        "set_confirmation": output_stats["do1", True],
                        "clear_confirmation": output_stats["do1", False]},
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
                "p2di": {
                    "enabled": self._enable_p2di_sync,
                    "event_count": len(self._p2di_events),
                    "rising_count": sum(1 for e in self._p2di_events if e.edge == "rising"),
                    "falling_count": sum(1 for e in self._p2di_events if e.edge == "falling"),
                    "encoder_cleared": self._p2di_encoder_cleared,
                    "encoder_restored": self._p2di_encoder_restored,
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
                for channel in self._logical_channels:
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
                        self.session.optical_pulses_path(channel, board_id=self.board_id)
                        if channel in (*OPTICAL_CHANNELS, *B2_PWM_CHANNELS)
                        else self.session.do0_pulses_path(board_id=self.board_id) if channel == "do0"
                        else self.session.do1_pulses_path(board_id=self.board_id) if channel == "do1"
                        else self.session.p0_pulses_path(board_id=self.board_id) if channel == 0
                        else self.session.p1_pulses_path(board_id=self.board_id) if channel == 1
                        else self.session.do2_pulses_path(board_id=self.board_id) if channel == 2
                        else self.session.do3_pulses_path(board_id=self.board_id)
                    )
                    output.open_log(path, t0=self._t0)

            if self.piezo.enabled and self.session is not None:
                self._piezo_file = open(
                    self.session.piezo_trace_path(board_id=self.board_id),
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
                if self._behavioral and self.board_id == "B1":
                    name = "GoNoGo.bin" if self.session.settings.program == "gonogo" else "AudResponse.bin"
                    self._raw_piezo_file = open(self.session.folder / name, "wb")

            if self._enable_p2di_sync and self.session is not None:
                self._p2di_file = open(
                    self.session.b2_p2di_events_path(),
                    "w",
                    newline="",
                    encoding="utf-8",
                )
                self._p2di_writer = csv.writer(self._p2di_file)
                self._p2di_writer.writerow(
                    ["edge", "state", "harp_elapsed_s", "b2_harp_elapsed_s", "host_elapsed_s"]
                )
                self._p2di_file.flush()

            # Clear only this program's lines before enabling its outputs.
            if self._custom_task is not None:
                stop_cam_mask = (
                    (int(CameraOutputs.CAMERA0) if self._outputs["do0"].enabled else 0)
                    | (int(CameraOutputs.CAMERA1) if self._outputs["do1"].enabled else 0)
                )
                if stop_cam_mask:
                    self._write_frames(
                        [
                            build_harp_message(
                                MSG_WRITE,
                                Reg.STOP_CAMERAS,
                                PayloadType.U8,
                                stop_cam_mask,
                            )
                        ],
                        reset_input=False,
                        settle_s=0.02,
                    )
                startup_channels = tuple(
                    c
                    for c in ("do0", "do1", 0, 1, 2, 3, LED0, LED1)
                    if self._outputs[c].enabled
                )
            elif self._behavioral:
                startup_channels = (0, 3) if self._outputs[3].enabled else (0,)
            elif self.board_id == "B2":
                b2_enabled = [ch for ch in B2_PWM_CHANNELS if self._outputs[ch].enabled]
                if b2_enabled:
                    stop_pwm_mask = 0
                    clear_channels = []
                    for ch in b2_enabled:
                        pwm_bit, _, base_ch, _, _, _ = PWM_CHANNEL_SPECS[ch]
                        stop_pwm_mask |= int(pwm_bit)
                        clear_channels.append(base_ch)
                    self._write_frames(
                        [
                            build_harp_message(
                                MSG_WRITE,
                                Reg.PWM_STOP,
                                PayloadType.U8,
                                stop_pwm_mask,
                            )
                        ],
                        reset_input=False,
                        settle_s=0.02,
                    )
                    startup_channels = tuple(clear_channels)
                else:
                    startup_channels = ()
            else:
                startup_channels = (2, 3, *(c for c in (LED0, LED1) if self._outputs[c].enabled))
            if startup_channels:
                self._write_frames(
                    [self._output_frame(c, active=False) for c in startup_channels],
                    reset_input=False,
                    settle_s=0.02,
                )

            if self._output_only:
                ev_mask = (
                    int(CameraEvents.PORT_DI)
                    if self._enable_p2di_sync
                    else int(CameraEvents.CAMERA0)
                )
            else:
                ev_mask = event_mask(
                    self.channels if self._camera_events else (),
                    include_piezo=self.piezo.enabled,
                    include_port_di=self._enable_p2di_sync,
                )
            enable = build_harp_message(
                MSG_WRITE,
                Reg.EVENT_ENABLE,
                PayloadType.U8,
                ev_mask,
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
            if self.session is not None and (
                self._pulse_files or self._piezo_file is not None or self._p2di_file is not None
            ):
                self._disk_writer_thread = threading.Thread(
                    target=self._disk_writer_loop,
                    name=f"harp-disk-writer-{self.board_id}",
                    daemon=True,
                )
                self._disk_writer_thread.start()
            self._reader_thread = threading.Thread(
                target=self._read_loop,
                name="harp-camera-events",
                daemon=True,
            )
            self._reader_thread.start()
            self._keepalive_thread = threading.Thread(
                target=self._keepalive_loop,
                name=f"harp-keepalive-{self.board_id}",
                daemon=True,
            )
            self._keepalive_thread.start()
            if self._enable_p2di_sync:
                with self._config_lock:
                    orig_enc = self._read_config_u8(Reg.ENABLE_ENCODERS)
                    self._original_enable_encoders = orig_enc
                    if orig_enc & 0x04:
                        self._config_exchange(
                            MSG_WRITE,
                            orig_enc & (~0x04),
                            address=Reg.ENABLE_ENCODERS,
                            payload_type=PayloadType.U8,
                        )
                        if self._read_config_u8(Reg.ENABLE_ENCODERS) & 0x04:
                            raise IOError(
                                "Could not clear B2 ENABLE_ENCODERS bit 4 for P2DI sync"
                            )
                        self._p2di_encoder_cleared = True
                try:
                    init_di = self._read_config_u8(Reg.DIGITAL_INPUT_STATE)
                    init_high = bool(init_di & P2_DI_BIT)
                except Exception:
                    init_high = False
                with self._state_lock:
                    self._last_p2di_high = init_high
            optical_channels = tuple(c for c in OPTICAL_CHANNELS if self._outputs[c].enabled)
            if optical_channels:
                hw_channels = tuple(
                    c for c in optical_channels if getattr(self._outputs[c], "hardware_pulse", False)
                )
                hw_widths_ms = {
                    c: int(round(self._outputs[c].profile.width_ms))
                    for c in hw_channels
                }
                self.prepare_optical(
                    optical_channels,
                    hardware_pulse_channels=hw_channels,
                    hardware_pulse_widths_ms=hw_widths_ms or None,
                )
            if self._outputs[1].enabled:
                self.prepare_p1(
                    width_s=self._outputs[1].width_s,
                    hardware_pulse=self._outputs[1].hardware_pulse,
                )
            if self._custom_task is not None:
                if self._outputs[3].enabled and self._outputs[3].hardware_pwm:
                    self.prepare_pwm_burst(
                        3,
                        frequency_hz=self._outputs[3].pwm_frequency_hz or 1,
                        duty_cycle_pct=self._outputs[3].pwm_duty_cycle_pct or 10,
                        burst_ms=None,
                    )
                elif self._outputs[3].enabled and self._outputs[3].marker_mode:
                    w3_ms = hw_pulse_width_ms(self._outputs[3].width_s)
                    self._outputs[3].hardware_pulse = w3_ms is not None
                    self._configure_hw_pulse_channels({3: w3_ms})
                custom_delivery = tuple(
                    c for c in ("do0", "do1", 0, 2) if self._outputs[c].enabled
                )
                if custom_delivery:
                    self.prepare_custom_delivery(custom_delivery)
            else:
                if self._outputs[3].enabled and self._outputs[3].hardware_pwm:
                    self.prepare_pwm_burst(
                        3,
                        frequency_hz=self._outputs[3].pwm_frequency_hz or 1,
                        duty_cycle_pct=self._outputs[3].pwm_duty_cycle_pct or 10,
                        burst_ms=None,
                    )
                elif self._outputs[3].enabled and self._outputs[3].marker_mode:
                    w3_ms = hw_pulse_width_ms(self._outputs[3].width_s)
                    self._outputs[3].hardware_pulse = w3_ms is not None
                    self._configure_hw_pulse_channels({3: w3_ms})
                if self._delivery is not None:
                    self.prepare_delivery(
                        self._delivery.channel,
                        sync=False,
                        width_s=self._delivery.width_s,
                    )
                elif self._outputs[2].enabled and self.board_id != "B2":
                    w2_ms = hw_pulse_width_ms(self._outputs[2].width_s)
                    self._outputs[2].hardware_pulse = w2_ms is not None
                    self._configure_hw_pulse_channels({2: w2_ms})
                for b2_ch in B2_PWM_CHANNELS:
                    if self._outputs[b2_ch].enabled:
                        b2_profile = self._outputs[b2_ch].profile
                        self.prepare_pwm_burst(
                            b2_ch,
                            frequency_hz=b2_profile.frequency_hz,
                            duty_cycle_pct=b2_profile.duty_cycle_pct,
                            burst_ms=b2_profile.burst_ms,
                        )
            log.info(
                "Harp stream opened in Active mode "
                "(%s [%s]; camera_events=%s; piezo=%s)",
                self.behavior_port,
                self.board_id,
                self._logical_channels if self._camera_events else (),
                self.piezo.enabled,
            )
        except Exception:
            # Configuration can now fail after the reader starts. Stop/join it,
            # restore P1 configuration, and enter Standby before releasing COM5.
            self.close()
            raise

    def stop_all_outputs(self, *, drain_s: float = 0.02) -> None:
        """Stop both generators cleanly without dropping queued serial events."""
        reader_active = (
            self._reader_thread is not None and not self._stop_reader.is_set()
        )
        frame = build_harp_message(
            MSG_WRITE,
            Reg.STOP_CAMERAS,
            PayloadType.U8,
            int(CameraOutputs.BOTH),
        )
        self._write_frames(
            [frame],
            reset_input=False,
            settle_s=(float(drain_s) if reader_active else 0.02),
            pause_reader=not reader_active,
        )
        log.info("Stopped both Harp camera outputs (%s)", self.board_id)

    def set_frequencies(self, rates_hz: Mapping[int, int | float]) -> None:
        frames: list[bytes] = []
        for phys in self.channels:
            logical = self._camera_pin_map.get(phys, phys)
            if logical in rates_hz:
                raw_rate = rates_hz[logical]
            elif phys in rates_hz:
                raw_rate = rates_hz[phys]
            else:
                raise ValueError(f"Missing trigger frequency for Camera {logical}")
            rate = int(round(float(raw_rate)))
            if not 1 <= rate <= 600:
                raise ValueError(
                    f"Camera {logical} frequency {rate} Hz is outside [1, 600]"
                )
            register = (
                Reg.CAMERA0_FREQUENCY
                if phys == 0
                else Reg.CAMERA1_FREQUENCY
            )
            frames.append(
                build_harp_message(
                    MSG_WRITE, register, PayloadType.U16, rate
                )
            )
        reader_active = (
            self._reader_thread is not None and not self._stop_reader.is_set()
        )
        self._write_frames(
            frames,
            reset_input=False,
            settle_s=0.02,
            pause_reader=not reader_active,
        )
        log.info("Set Harp camera frequencies (%s): %s", self.board_id, dict(rates_hz))

    def start_selected_outputs(self) -> None:
        reader_active = (
            self._reader_thread is not None and not self._stop_reader.is_set()
        )
        frame = build_harp_message(
            MSG_WRITE,
            Reg.START_CAMERAS,
            PayloadType.U8,
            output_mask(self.channels),
        )
        self._write_frames(
            [frame],
            reset_input=False,
            settle_s=0.02,
            pause_reader=not reader_active,
        )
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
                for channel in ("do0", "do1", 0, 1, 2, *OPTICAL_CHANNELS):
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
                if on_trials_armed is not None:
                    on_trials_armed()
                if self._outputs[3].enabled:
                    self._outputs[3].start(
                        origin=recording_start_perf, deadline=automatic_stop_perf
                    )
                return
            if self.board_id == "B2":
                for b2_ch in B2_PWM_CHANNELS:
                    if self._outputs[b2_ch].enabled:
                        self._outputs[b2_ch].arm_trials(origin=recording_start_perf)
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
            self._outputs["do0"].cancel()
            self._outputs["do1"].cancel()
            self._outputs[0].cancel()
            self._outputs[1].cancel()
            self._outputs[2].cancel()
            self._outputs[3].cancel()
            for b2_ch in B2_PWM_CHANNELS:
                self._outputs[b2_ch].cancel()
            self._force_outputs_low()
            raise

    def request_syringe_stop(self) -> None:
        for channel in OPTICAL_CHANNELS:
            self._outputs[channel].request_stop()
        for b2_ch in B2_PWM_CHANNELS:
            self._outputs[b2_ch].request_stop()
        if self._delivery is not None:
            self._delivery.request_stop()
        self._outputs["do0"].request_stop()
        self._outputs["do1"].request_stop()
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

    def trial_pwm_burst(self, channel: str, *, trial_index: int, scheduled_start: float) -> dict[str, Any]:
        if channel not in B2_PWM_CHANNELS or not self._outputs[channel].enabled:
            raise ValueError(f"{output_label(channel)} PWM output is not enabled")
        return self._outputs[channel].trial_burst(
            trial_index=trial_index, scheduled_start=scheduled_start
        )

    def trial_b2_do2_pwm(self, *, trial_index: int, scheduled_start: float) -> dict[str, Any]:
        return self.trial_pwm_burst(B2_DO2, trial_index=trial_index, scheduled_start=scheduled_start)

    def custom_pulse(
        self,
        channel: int | str,
        width_s: float,
        *,
        trial_index: int = 1,
        mirror_do3: bool = False,
    ) -> dict[str, Any]:
        del mirror_do3  # B1 DO3 is reserved strictly for alignment pulses.
        if channel in OPTICAL_CHANNELS:
            return self.custom_optical_train(
                str(channel),
                trial_index=trial_index,
                scheduled_start=time.perf_counter(),
                width_ms=width_s * 1000.0,
                interval_s=max(0.004, width_s + 0.002),
                pulse_count=1,
            )
        if channel not in ("do0", "do1", 0, 1, 2, 3) or not self._outputs[channel].enabled:
            raise ValueError(f"{output_label(channel)} output is not enabled for this task")
        if self.board_id == "B1" and channel == 3:
            raise ValueError("B1 DO3 is reserved strictly for alignment pulses")
        primary = self._outputs[channel]
        primary.width_s = width_s
        w_ms = hw_pulse_width_ms(width_s)
        self._configure_hw_pulse_channels({channel: w_ms})
        primary.hardware_pulse = w_ms is not None
        return primary.trial_pulse()

    def custom_optical_train(
        self,
        channel: int | str,
        *,
        trial_index: int,
        scheduled_start: float,
        width_ms: float,
        interval_s: float,
        pulse_count: int,
        voltage_v: float | None = None,
    ) -> dict[str, Any]:
        if channel in PWM_CHANNEL_SPECS and channel not in B2_PWM_CHANNELS:
            if not self._outputs[channel].enabled:
                raise ValueError(f"{output_label(channel)} output is not enabled for this task")
            return self._custom_do_train(
                channel,
                trial_index=trial_index,
                scheduled_start=scheduled_start,
                width_ms=float(width_ms),
                interval_s=float(interval_s),
                pulse_count=int(pulse_count),
            )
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
        w_ms = hw_pulse_width_ms(float(width_ms) / 1000.0)
        self._configure_hw_pulse_channels({channel: w_ms})
        output.hardware_pulse = w_ms is not None
        output.hardware_pulse_ms = w_ms
        return output.trial_train(
            trial_index=trial_index, scheduled_start=scheduled_start
        )

    def _custom_do_train(
        self,
        channel: int | str,
        *,
        trial_index: int,
        scheduled_start: float,
        width_ms: float,
        interval_s: float,
        pulse_count: int,
    ) -> dict[str, Any]:
        primary = self._outputs[channel]
        margin = 0.003 if is_high_res_timer_active() else 0.015
        if not PulseOutput.wait_until(scheduled_start, primary._stop, spin_margin_s=margin):
            return {"completed": False, "edges": None}
        freq_f = 1.0 / interval_s if interval_s > 0 else 0.0
        freq = int(round(freq_f))
        duty_f = (width_ms / 1000.0) / interval_s * 100.0 if interval_s > 0 else 0.0
        duty = int(round(duty_f))
        pwm_candidate = None
        if (
            1 <= freq <= 500
            and abs(freq_f - freq) <= 1e-6
            and 1 <= duty <= 99
            and abs(duty_f - duty) <= 1e-6
        ):
            cand = PwmBurstSettings(
                enabled=True,
                port=self.behavior_port,
                delay_s=0.0,
                frequency_hz=freq,
                duty_cycle_pct=duty,
                pulse_count=pulse_count,
            )
            if not cand.validate():
                pwm_candidate = cand
        if pwm_candidate is not None:
            self.prepare_pwm_burst(
                channel,
                frequency_hz=pwm_candidate.frequency_hz,
                duty_cycle_pct=pwm_candidate.duty_cycle_pct,
                burst_ms=pwm_candidate.burst_ms,
            )
            rising: float | None = None
            cancel_perf: float | None = None
            completed = False
            with primary._pulse_lock:
                if primary._stop.is_set():
                    return {"completed": False, "edges": None}
                sent = self._write_pwm_channel(channel, start=True, stop_event=primary._stop)
                rising = time.perf_counter() if sent is None else sent
                rising_harp = self._resolve_output_harp_elapsed(channel, True, rising)
                cancel_harp: float | None = None
                primary._state = "high"
                burst_end = rising + pwm_candidate.burst_ms / 1000.0
                if PulseOutput.wait_until(burst_end, primary._stop):
                    completed = True
                else:
                    sent_stop = self._write_pwm_level(channel, False)
                    cancel_perf = time.perf_counter() if sent_stop is None else sent_stop
                    cancel_harp = self._resolve_output_harp_elapsed(channel, False, cancel_perf)
                    completed = False
            last_fall: float | None = None
            w_s = pwm_candidate.width_ms / 1000.0
            i_s = pwm_candidate.interval_s
            for idx in range(1, pulse_count + 1):
                p_rise = rising + (idx - 1) * i_s
                p_fall = p_rise + w_s
                if cancel_perf is not None and p_rise >= cancel_perf:
                    break
                truncated_fall = False
                if cancel_perf is not None and p_fall > cancel_perf:
                    p_fall = cancel_perf
                    truncated_fall = True
                if rising_harp is not None:
                    p_rise_harp: float | None = rising_harp + (idx - 1) * i_s
                    p_fall_harp: float | None = (
                        cancel_harp
                        if (truncated_fall and cancel_harp is not None)
                        else (p_rise_harp + (p_fall - p_rise))
                    )
                else:
                    p_rise_harp = None
                    p_fall_harp = None
                primary._log_pulse(
                    "single",
                    p_rise,
                    p_fall,
                    rising_harp=p_rise_harp,
                    falling_harp=p_fall_harp,
                )
                last_fall = p_fall
            primary._state = "completed" if completed else "cancelled"
            return {"completed": completed, "edges": (rising, last_fall or rising)}
        # Fallback for non-PWM DO trains: hardware single-pulse width (if integer ms) or PC-timed.
        first = last = None
        completed = False
        due = scheduled_start
        w_s = float(width_ms) / 1000.0
        for idx in range(1, pulse_count + 1):
            if idx > 1 and not PulseOutput.wait_until(due, primary._stop):
                break
            res = self.custom_pulse(channel, w_s, trial_index=trial_index, mirror_do3=False)
            edges = res.get("edges")
            if edges:
                first = edges[0] if first is None else first
                last = edges[1]
            completed = bool(res.get("completed", False))
            if not completed:
                break
            due = (last or due) + max(0.002, interval_s - w_s)
        return {"completed": completed and not primary._stop.is_set(), "edges": (first, last) if first is not None else None}

    def trial_delivery_pulse(self) -> dict[str, Any]:
        if self._delivery is None:
            raise ValueError("Random reward/infusion is not selected")
        return self._delivery.trial_pulse()

    def _make_delivery_output(self, channel, width_s, *,
                              stop_event=None,
                              hardware_pulse: bool = False):
        def write_level(ch, active):
            return self._write_output_mask_level(
                (ch,), active, stop_event=delivery._stop,
            )
        delivery = PulseOutput(
            channel,
            write_level,
            enabled=True,
            width_s=width_s,
            marker_mode=False,
            hardware_pulse=hardware_pulse,
            resolve_harp_time=self._resolve_output_harp_elapsed,
        )
        if stop_event is not None:
            delivery._stop = stop_event
        return delivery

    def set_recording_deadline(self, deadline: float) -> None:
        if self._outputs[3].enabled and self._outputs[3].marker_mode:
            self._outputs[3].set_deadline(deadline)

    def stop_recording_outputs(
        self, *, send_final: bool, automatic_stop_perf: float | None = None,
    ) -> None:
        for channel in OPTICAL_CHANNELS:
            self._outputs[channel].cancel()
        for b2_ch in B2_PWM_CHANNELS:
            self._outputs[b2_ch].cancel()
        if self._custom_task is None and self.board_id == "B2":
            self._force_outputs_low()
            return
        if self._random_reward or self._behavioral:
            if self._delivery is not None:
                self._delivery.cancel()
            try:
                if self._outputs[3].enabled and self._outputs[3].marker_mode:
                    self._outputs[3].finish_markers(
                        send_final=send_final, deadline=automatic_stop_perf
                    )
            finally:
                if automatic_stop_perf is not None:
                    PulseOutput.wait_until(automatic_stop_perf)
                self._force_outputs_low()
            return
        # Manual Stop requests syringe cancellation without delaying DO3.
        # Timed Stop leaves it available until its own absolute deadline.
        direct_do3 = False
        if automatic_stop_perf is None:
            # Signal DO2 immediately, but do not join its acknowledgement/retry
            # work before DO3 finishes its independent final-marker protocol.
            self._outputs["do0"].request_stop()
            self._outputs["do1"].request_stop()
            self._outputs[0].request_stop()
            self._outputs[2].request_stop()
            self._outputs[1].request_stop()
        try:
            self._outputs[3].finish_markers(
                send_final=send_final, deadline=automatic_stop_perf
            )
        finally:
            if automatic_stop_perf is not None:
                PulseOutput.wait_until(automatic_stop_perf)
            self._outputs["do0"].cancel()
            self._outputs["do1"].cancel()
            self._outputs[0].cancel()
            self._outputs[2].cancel()
            self._outputs[1].cancel()
            self._force_outputs_low()

    @staticmethod
    def _output_frame(channel: int | str, *, active: bool) -> bytes:
        if channel not in OUTPUT_MASKS:
            raise ValueError("Output must be DO0, DO1, P0, P1, DO2 or DO3")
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
                if attempt == 0:
                    raise PulseCancelledBeforeSend(
                        f"{label} HIGH cancelled before send"
                    )
                raise IOError(f"{label} HIGH cancelled before confirmation; forcing LOW")

        for attempt in range(3 if verify else 1):
            pending: dict[str, Any] = {
                "event": threading.Event(),
                "error": False,
                "harp_time": None,
            }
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
                    harp_t = pending.get("harp_time")
                    if harp_t is not None:
                        for channel in channels:
                            self._record_harp_reply_time(
                                ("io", channel, bool(active)),
                                float(harp_t),
                                sent_perf,
                            )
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
        harp_time: float | None = None
        if frame[4] & 0x10 and len(frame) >= 12:
            seconds, fraction = struct.unpack("<IH", frame[5:11])
            harp_time = seconds + fraction * 32e-6
        mask = int.from_bytes(frame[offset:offset + 2], "little")
        with self._output_reply_lock:
            pending = self._pending_outputs.get((int(frame[2]), mask))
            if pending is not None:
                pending["error"] = bool(frame[0] & MSG_ERROR_FLAG)
                pending["harp_time"] = harp_time
                pending["event"].set()

    def _force_outputs_low(self) -> None:
        if self._serial is None:
            return
        for pwm_ch in tuple(self._pwm_prepared_channels):
            try:
                self._write_pwm_level(pwm_ch, False)
            except Exception as exc:
                self._outputs[pwm_ch]._record_error(exc)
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
        if self._custom_task is not None:
            channels = tuple(
                c for c in ("do0", "do1", 0, 1, 2, 3) if self._outputs[c].enabled
            )
        elif self.board_id == "B2":
            channels = ()
        else:
            channels = (
                ((0, 3) if self._outputs[3].enabled else (0,))
                if self._behavioral
                else ((1, 2, 3) if self._p1_prepared else (2, 3))
            )
        for channel in channels:
            if self._delivery_channels is not None and channel in self._delivery_channels:
                continue
            try:
                self._write_output_level(channel, False)
            except Exception as exc:
                self._outputs[channel]._record_error(exc)

    def _configure_hw_pulse_channels(
        self, updates: Mapping[int | str, int | None]
    ) -> None:
        with self._config_lock:
            self._configure_hw_pulse_channels_locked(updates)

    def _configure_hw_pulse_channels_locked(
        self, updates: Mapping[int | str, int | None]
    ) -> None:
        if not updates:
            return
        current = self._config_exchange(MSG_READ)
        if self._initial_pulse_mask is None:
            self._initial_pulse_mask = current
        desired = current
        for channel, width_ms in updates.items():
            mask_bit = int(OUTPUT_MASKS[channel])
            self._owned_pulse_mask_bits |= mask_bit
            reg = PULSE_WIDTH_REGISTERS.get(channel)
            if width_ms is not None and reg is not None:
                w = int(width_ms)
                if reg not in self._original_pulse_widths:
                    self._original_pulse_widths[reg] = self._config_exchange(
                        MSG_READ, address=reg, payload_type=PayloadType.U16
                    )
                if self._programmed_pulse_widths.get(reg) != w:
                    self._config_exchange(
                        MSG_WRITE, w, address=reg, payload_type=PayloadType.U16
                    )
                    self._programmed_pulse_widths[reg] = w
                desired |= mask_bit
            else:
                desired &= ~mask_bit
        self._config_exchange(MSG_WRITE, desired)

    def _restore_channels_locked(self, channels: tuple[int | str, ...] | set[int | str]) -> None:
        mask_to_restore = 0
        for channel in channels:
            if channel in OUTPUT_MASKS:
                mask_to_restore |= int(OUTPUT_MASKS[channel])
            reg = PULSE_WIDTH_REGISTERS.get(channel)
            if reg is not None and reg in self._original_pulse_widths:
                orig_w = self._original_pulse_widths.pop(reg)
                self._programmed_pulse_widths.pop(reg, None)
                self._config_exchange(
                    MSG_WRITE, orig_w, address=reg, payload_type=PayloadType.U16
                )
        if self._initial_pulse_mask is not None and (self._owned_pulse_mask_bits & mask_to_restore):
            bits = self._owned_pulse_mask_bits & mask_to_restore
            current = self._config_exchange(MSG_READ)
            target = (current & ~bits) | (self._initial_pulse_mask & bits)
            if target != current:
                self._config_exchange(MSG_WRITE, target)
            self._owned_pulse_mask_bits &= ~bits

    def _restore_all_pulse_config_locked(self) -> None:
        for reg, orig_w in list(self._original_pulse_widths.items()):
            self._config_exchange(
                MSG_WRITE, orig_w, address=reg, payload_type=PayloadType.U16
            )
            self._original_pulse_widths.pop(reg, None)
            self._programmed_pulse_widths.pop(reg, None)
        if self._initial_pulse_mask is not None and self._owned_pulse_mask_bits:
            bits = self._owned_pulse_mask_bits
            current = self._config_exchange(MSG_READ)
            target = (current & ~bits) | (self._initial_pulse_mask & bits)
            if target != current:
                self._config_exchange(MSG_WRITE, target)
            self._owned_pulse_mask_bits = 0
            self._initial_pulse_mask = None

    def prepare_p1(
        self, *, width_s: float | None = None, hardware_pulse: bool = True
    ) -> None:
        """Configure P1 pulse timer (MCU hardware width when 1–65,000 integer ms)."""
        with self._config_lock:
            if self._p1_prepared:
                return
            self._p1_prepared = True
            self._write_output_level(1, False)
            w_s = self._outputs[1].width_s if width_s is None else float(width_s)
            w_ms = hw_pulse_width_ms(w_s) if hardware_pulse else None
            self._outputs[1].hardware_pulse = w_ms is not None
            self._configure_hw_pulse_channels_locked({1: w_ms})

    def prepare_do3_direct(self) -> None:
        """Disable only DO3's autonomous pulse timer so sound TTL holds its full width."""
        with self._config_lock:
            if self._do3_prepared:
                return
            self._do3_prepared = True
            self._write_output_level(3, False)
            self._configure_hw_pulse_channels_locked({3: None})

    def restore_do3_direct(self) -> None:
        with self._config_lock:
            if self._do3_prepared:
                self._restore_channels_locked((3,))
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

    def prepare_delivery(
        self, channel: int, *, sync: bool = False, width_s: float | None = None
    ) -> None:
        del sync  # B1 DO3 is reserved strictly for alignment pulses.
        if channel not in (0, 2):
            raise ValueError("Delivery output must be P0 or DO2")
        owned = (channel,)
        resolved_w = (
            width_s
            if width_s is not None
            else (self._delivery.width_s if self._delivery is not None else None)
        )
        w_ms = hw_pulse_width_ms(resolved_w) if resolved_w is not None else None
        self.prepare_custom_delivery(
            owned,
            hardware_pulse_widths_ms={c: w_ms for c in owned} if resolved_w is not None else None,
        )

    def prepare_custom_delivery(
        self,
        channels: tuple[int | str, ...],
        *,
        hardware_pulse_widths_ms: Mapping[int | str, int | None] | None = None,
    ) -> None:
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
            updates = (
                {c: hardware_pulse_widths_ms.get(c) for c in owned}
                if hardware_pulse_widths_ms is not None
                else {c: None for c in owned}
            )
            self._configure_hw_pulse_channels_locked(updates)

    def _restore_delivery(self) -> None:
        with self._config_lock:
            if self._delivery_channels is not None:
                self._restore_channels_locked(self._delivery_channels)
                self._delivery_channels = None

    def run_test_reward(self, *, width_s: float, sync: bool = False, stop_event: threading.Event):
        del sync  # B1 DO3 is reserved strictly for alignment pulses.
        if stop_event.is_set():
            return {"completed": False, "edges": None}
        hw = hw_pulse_width_ms(width_s) is not None
        pulse = self._make_delivery_output(
            0, width_s, stop_event=stop_event, hardware_pulse=hw,
        )
        try:
            self.prepare_delivery(0, sync=False, width_s=width_s)
            return pulse.trial_pulse()
        finally:
            try:
                self._write_output_mask_level((0,), False)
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
        hw = hw_pulse_width_ms(width_s) is not None
        delivery = self._make_delivery_output(
            channel, width_s, stop_event=stop_event, hardware_pulse=hw,
        )
        try:
            self.prepare_delivery(channel, sync=False, width_s=width_s)
            result = delivery.trial_pulse()
            edges = result["edges"]
            return {**result, "requested_width_s": width_s,
                    "actual_width_s": edges[1] - edges[0] if edges else 0.0,
                    "cancelled_before_start": edges is None}
        finally:
            try:
                self._write_output_mask_level((channel,), False)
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
        hardware_pulse_channels: tuple[str, ...] = (),
        hardware_pulse_widths_ms: Mapping[str, int] | None = None,
    ) -> None:
        """Reserve P2 and LED optical lines; supports MCU hardware pulse widths on all 4 lines."""
        if any(c not in OPTICAL_CHANNELS for c in channels):
            raise ValueError("Optical output must be P2 DO, P2 DIO, LED0, or LED1")
        if any(c not in OPTICAL_CHANNELS for c in hardware_pulse_channels):
            raise ValueError("Hardware pulse timing is only supported for P2 DO, P2 DIO, LED0, or LED1")
        with self._config_lock:
            new = set(channels) - self._optical_owned
            if not new:
                return
            hw_new = set(hardware_pulse_channels) & new
            hw_widths: dict[str, int | None] = {}
            for c in new:
                if c in hw_new:
                    raw_width = (
                        hardware_pulse_widths_ms[c]
                        if hardware_pulse_widths_ms and c in hardware_pulse_widths_ms
                        else self._outputs[c].profile.width_ms
                    )
                    if (
                        isinstance(raw_width, bool)
                        or not isinstance(raw_width, (int, float))
                        or not 1 <= float(raw_width) <= 60_000
                        or abs(float(raw_width) - round(float(raw_width))) > 1e-6
                    ):
                        raise ValueError(
                            f"{output_label(c)} hardware pulse width must be an integer from 1 to 60,000 ms"
                        )
                    hw_widths[c] = int(round(float(raw_width)))
                else:
                    hw_widths[c] = None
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
            # Claim ownership before writes so a partial setup is also cleared.
            self._optical_owned.update(new)
            self._optical_hw_pulse_channels.update(hw_new)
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
            self._configure_hw_pulse_channels_locked(hw_widths)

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
                self._restore_channels_locked(tuple(self._optical_owned))
            except Exception as exc:
                for channel in self._optical_owned:
                    self._outputs[channel]._record_error(exc)
                failures.append(exc)
            if failures:
                raise failures[0]
            self._optical_owned.clear()
            self._optical_hw_pulse_channels.clear()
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
        harp_time: float | None = None
        if frame[4] & 0x10 and len(frame) >= 12:
            seconds, fraction = struct.unpack("<IH", frame[5:11])
            harp_time = seconds + fraction * 32e-6
        value = int.from_bytes(frame[offset:offset + size], "little")
        with self._output_reply_lock:
            pending = self._pending_config.get(key)
            if pending is not None and pending["payload_type"] == payload_type and (pending["expected"] is None or pending["expected"] == value):
                pending["error"] = bool(frame[0] & MSG_ERROR_FLAG)
                pending["value"] = value
                pending["harp_time"] = harp_time
                pending["event"].set()

    def run_test_pulse(
        self,
        *,
        channel: int | str,
        width_s: float,
        stop_event: threading.Event,
        voltage_v: float = 5.0,
        hardware_pulse: bool = False,
    ) -> dict[str, Any]:
        """Test one line through the active reader without resetting input."""
        if channel not in OUTPUT_MASKS:
            raise ValueError("Test output must be DO0, DO1, P0, P1, DO2, DO3, P2 DO, P2 DIO, LED0 or LED1")
        width = float(width_s)
        hw_ms = hw_pulse_width_ms(width) if (hardware_pulse and channel in PULSE_WIDTH_REGISTERS) else None
        use_hw_pulse = bool(hw_ms is not None)
        if hardware_pulse and channel in OPTICAL_CHANNELS and not use_hw_pulse:
            raise ValueError(f"{output_label(channel)} hardware test pulse width must be a whole number of milliseconds (1–60,000 ms)")
        minimum = 0.001 if (use_hw_pulse or channel not in OPTICAL_CHANNELS) else 0.002
        if not minimum <= width <= (86_400.0 if channel == 2 else 60.0):
            raise ValueError(f"{output_label(channel)} test pulse width is out of range")
        wait_width = (hw_ms / 1000.0) if hw_ms is not None else width
        if stop_event.is_set():
            return {"actual_width_s": 0.0, "completed": False,
                    "cancelled_before_start": True}
        rising = None
        falling = None
        delivery_owned = False
        try:
            if channel in ("do0", "do1"):
                stop_cam = int(CameraOutputs.CAMERA0) if channel == "do0" else int(CameraOutputs.CAMERA1)
                self._write_frames(
                    [build_harp_message(MSG_WRITE, Reg.STOP_CAMERAS, PayloadType.U8, stop_cam)],
                    reset_input=False,
                    settle_s=0.02,
                )
            if channel in (0, "do0", "do1", 2, 3):
                self.prepare_custom_delivery(
                    (channel,),
                    hardware_pulse_widths_ms={channel: hw_ms},
                )
                delivery_owned = True
            elif channel == 1:
                self.prepare_p1(width_s=width, hardware_pulse=use_hw_pulse)
            elif channel in OPTICAL_CHANNELS:
                self.prepare_optical(
                    (str(channel),),
                    led_voltages={str(channel): float(voltage_v)} if channel in (LED0, LED1) else None,
                    hardware_pulse_channels=(str(channel),) if use_hw_pulse else (),
                    hardware_pulse_widths_ms={str(channel): hw_ms} if use_hw_pulse and hw_ms is not None else None,
                )
            try:
                rising = self._write_output_level(channel, True, stop_event=stop_event)
            except PulseCancelledBeforeSend:
                return {
                    "requested_width_s": width,
                    "actual_width_s": 0.0,
                    "completed": False,
                    "cancelled_before_start": True,
                }
            completed = PulseOutput.wait_until(rising + wait_width, stop_event)
            if use_hw_pulse and completed:
                falling = rising + wait_width
            else:
                falling = self._write_output_level(channel, False)
        finally:
            try:
                if channel in OPTICAL_CHANNELS:
                    self.restore_optical()
                else:
                    self._write_output_level(channel, False)
                    if channel == 1:
                        with self._config_lock:
                            self._restore_channels_locked((1,))
                            self._p1_prepared = False
            finally:
                if delivery_owned:
                    self._restore_delivery()
        return {
            "requested_width_s": width,
            "actual_width_s": (falling - rising) if (rising is not None and falling is not None) else 0.0,
            "completed": completed,
            "cancelled_before_start": False,
        }

    def _write_pwm_channel(
        self,
        channel: int | str,
        *,
        start: bool,
        stop_event: threading.Event | None = None,
    ) -> float:
        serial_port = self._serial
        if serial_port is None:
            raise RuntimeError("Harp controller is not open")
        pwm_bit, _, _, _, _, _ = PWM_CHANNEL_SPECS[channel]
        address = Reg.PWM_START if start else Reg.PWM_STOP
        mask = int(pwm_bit)
        frame = build_harp_message(MSG_WRITE, address, PayloadType.U8, mask)
        verify = (
            self._reader_thread is not None
            and not self._stop_reader.is_set()
        )
        key = (MSG_WRITE, int(address))
        action_name = "start" if start else "stop"
        label = output_label(channel)

        def check_start_allowed() -> None:
            if start and (
                (stop_event is not None and stop_event.is_set())
                or not self._outputs[channel].rising_permitted()
            ):
                raise IOError(f"{label} PWM start cancelled before confirmation; stopping PWM")

        for attempt in range(3 if verify else 1):
            pending: dict[str, Any] = {
                "event": threading.Event(),
                "error": False,
                "value": None,
                "harp_time": None,
                "payload_type": int(PayloadType.U8),
                "expected": mask,
            }
            if verify:
                with self._output_reply_lock:
                    self._pending_config[key] = pending
            try:
                with self._serial_lock:
                    sent_perf = self._write_command_locked(frame, before_write=check_start_allowed)
                if not verify:
                    return sent_perf
                reply_deadline = sent_perf + self._output_reply_timeout_s
                pending["event"].wait(max(0.0, reply_deadline - time.perf_counter()))
                if pending["event"].is_set() and not pending["error"]:
                    harp_t = pending.get("harp_time")
                    if harp_t is not None:
                        self._record_harp_reply_time(
                            ("pwm", channel, bool(start)),
                            float(harp_t),
                            sent_perf,
                        )
                    with self._output_reply_lock:
                        self._output_stats[channel, start]["confirmed"] += 1
                    log.info(
                        "%s PWM %s acknowledged (attempt %d, %.6f s)",
                        label,
                        action_name,
                        attempt + 1,
                        sent_perf - self._t0,
                    )
                    return sent_perf
                if attempt < 2:
                    with self._output_reply_lock:
                        self._output_stats[channel, start]["retries"] += 1
                    log.warning("%s PWM %s not acknowledged; retrying", label, action_name)
            finally:
                if verify:
                    with self._output_reply_lock:
                        if self._pending_config.get(key) is pending:
                            del self._pending_config[key]
        with self._output_reply_lock:
            self._output_stats[channel, start]["unconfirmed"] += 1
        raise IOError(f"{label} PWM {action_name} was not confirmed by Harp after 3 attempts")

    def _write_pwm_level(
        self,
        channel: int | str,
        active: bool,
        *,
        stop_event: threading.Event | None = None,
    ) -> float:
        if active:
            return self._write_pwm_channel(channel, start=True, stop_event=stop_event)
        _, _, base_ch, _, _, _ = PWM_CHANNEL_SPECS[channel]
        sent = self._write_pwm_channel(channel, start=False)
        self._write_output_level(base_ch, False)
        return sent

    def _write_pwm_do2(
        self,
        *,
        start: bool,
        stop_event: threading.Event | None = None,
    ) -> float:
        return self._write_pwm_channel(B2_DO2, start=start, stop_event=stop_event)

    def _write_b2_do2_pwm_level(
        self,
        active: bool,
        *,
        stop_event: threading.Event | None = None,
    ) -> float:
        return self._write_pwm_level(B2_DO2, active, stop_event=stop_event)

    def prepare_pwm_burst(
        self,
        channel: int | str,
        *,
        frequency_hz: int,
        duty_cycle_pct: int,
        burst_ms: int | None,
    ) -> None:
        """Configure a DO0–DO3 channel for hardware PWM (finite burst or continuous when burst_ms=None)."""
        if channel not in PWM_CHANNEL_SPECS:
            raise ValueError(f"{output_label(channel)} does not support Hardware PWM")
        freq = int(frequency_hz)
        duty = int(duty_cycle_pct)
        burst = int(burst_ms) if burst_ms is not None else None
        if not 1 <= freq <= 10_000:
            raise ValueError(f"{output_label(channel)} PWM frequency must be 1–10,000 Hz")
        if not 1 <= duty <= 99:
            raise ValueError(f"{output_label(channel)} PWM duty cycle must be 1–99%")
        if burst is not None and not 1 <= burst <= 65_535:
            raise ValueError(f"{output_label(channel)} PWM burst duration must be 1–65,535 ms")
        _, do_bit, base_ch, pulse_reg, freq_reg, duty_reg = PWM_CHANNEL_SPECS[channel]
        spec = (freq, duty, burst)
        with self._config_lock:
            if self._pwm_burst_specs.get(channel) == spec and channel in self._pwm_prepared_channels:
                return
            current_mask = self._config_exchange(MSG_READ)
            if self._initial_pulse_mask is None:
                self._initial_pulse_mask = current_mask
            self._owned_pulse_mask_bits |= int(do_bit)
            if channel not in self._pwm_original_regs:
                orig_pulse_ms = self._config_exchange(
                    MSG_READ, address=pulse_reg, payload_type=PayloadType.U16
                )
                orig_freq = self._config_exchange(
                    MSG_READ, address=freq_reg, payload_type=PayloadType.U16
                )
                orig_duty = self._config_exchange(
                    MSG_READ, address=duty_reg, payload_type=PayloadType.U8
                )
                self._pwm_original_regs[channel] = (orig_freq, orig_duty, orig_pulse_ms)
            self._pwm_prepared_channels.add(channel)
            self._write_pwm_level(channel, False)
            self._config_exchange(
                MSG_WRITE, freq, address=freq_reg, payload_type=PayloadType.U16
            )
            self._config_exchange(
                MSG_WRITE, duty, address=duty_reg, payload_type=PayloadType.U8
            )
            if burst is not None:
                self._config_exchange(
                    MSG_WRITE, burst, address=pulse_reg, payload_type=PayloadType.U16
                )
                target_mask = current_mask | int(do_bit)
            else:
                target_mask = current_mask & ~int(do_bit)
            self._config_exchange(MSG_WRITE, target_mask)
            self._pwm_burst_specs[channel] = spec

    def prepare_b2_do2_pwm(
        self,
        *,
        frequency_hz: int,
        duty_cycle_pct: int,
        burst_ms: int,
    ) -> None:
        """Configure secondary Harp Behavior DO2 for finite hardware-timed PWM bursts."""
        self.prepare_pwm_burst(
            B2_DO2,
            frequency_hz=frequency_hz,
            duty_cycle_pct=duty_cycle_pct,
            burst_ms=burst_ms,
        )

    def restore_pwm_bursts(self, channels: tuple[int | str, ...] | None = None) -> None:
        with self._config_lock:
            targets = (
                tuple(c for c in channels if c in self._pwm_prepared_channels)
                if channels is not None
                else tuple(self._pwm_prepared_channels)
            )
            if not targets:
                return
            failures: list[Exception] = []
            for ch in targets:
                try:
                    self._write_pwm_level(ch, False)
                except Exception as exc:
                    self._outputs[ch]._record_error(exc)
                    failures.append(exc)
            restore_bits = 0
            for ch in targets:
                _, do_bit, _, pulse_reg, freq_reg, duty_reg = PWM_CHANNEL_SPECS[ch]
                restore_bits |= int(do_bit)
                orig = self._pwm_original_regs.pop(ch, None)
                self._pwm_burst_specs.pop(ch, None)
                if orig is not None:
                    orig_freq, orig_duty, orig_pulse_ms = orig
                    try:
                        self._config_exchange(
                            MSG_WRITE, orig_freq, address=freq_reg, payload_type=PayloadType.U16
                        )
                        self._config_exchange(
                            MSG_WRITE, orig_duty, address=duty_reg, payload_type=PayloadType.U8
                        )
                        self._config_exchange(
                            MSG_WRITE, orig_pulse_ms, address=pulse_reg, payload_type=PayloadType.U16
                        )
                    except Exception as exc:
                        self._outputs[ch]._record_error(exc)
                        failures.append(exc)
                self._pwm_prepared_channels.discard(ch)
            if self._initial_pulse_mask is not None and (self._owned_pulse_mask_bits & restore_bits):
                try:
                    bits = self._owned_pulse_mask_bits & restore_bits
                    current = self._config_exchange(MSG_READ)
                    target = (current & ~bits) | (self._initial_pulse_mask & bits)
                    if target != current:
                        self._config_exchange(MSG_WRITE, target)
                    self._owned_pulse_mask_bits &= ~bits
                except Exception as exc:
                    failures.append(exc)
            if failures:
                raise failures[0]

    def restore_b2_do2_pwm(self) -> None:
        self.restore_pwm_bursts((B2_DO2,))

    def run_test_pwm_burst(
        self,
        *,
        channel: str = B2_DO2,
        frequency_hz: int,
        duty_cycle_pct: int,
        pulse_count: int,
        burst_ms: int,
        stop_event: threading.Event,
    ) -> dict[str, Any]:
        """Run one immediate hardware PWM burst on B2 DO0–DO3 without resetting any active stream."""
        if channel not in B2_PWM_CHANNELS:
            raise ValueError("PWM burst test channel must be B2 DO0, DO1, DO2, or DO3")
        if stop_event.is_set():
            return {
                "requested_burst_ms": int(burst_ms),
                "actual_width_s": 0.0,
                "completed": False,
                "cancelled_before_start": True,
            }
        rising: float | None = None
        falling: float | None = None
        completed = False
        try:
            self.prepare_pwm_burst(
                channel,
                frequency_hz=frequency_hz,
                duty_cycle_pct=duty_cycle_pct,
                burst_ms=burst_ms,
            )
            rising = self._write_pwm_channel(channel, start=True, stop_event=stop_event)
            completed = PulseOutput.wait_until(rising + burst_ms / 1000.0, stop_event)
            if completed:
                falling = rising + burst_ms / 1000.0
            else:
                falling = self._write_pwm_level(channel, False)
        finally:
            self.restore_pwm_bursts((channel,))
        return {
            "requested_burst_ms": int(burst_ms),
            "pulse_count": int(pulse_count),
            "actual_width_s": (falling - rising) if (rising is not None and falling is not None) else 0.0,
            "completed": completed,
            "cancelled_before_start": rising is None,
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
        try:
            self.restore_pwm_bursts()
        except Exception:
            log.exception("Could not restore PWM configuration")
        try:
            self.restore_do3_direct()
        except Exception as exc:
            self._outputs[3]._record_error(exc)
        try:
            self._restore_delivery()
        except Exception as exc:
            for channel in self._delivery_channels or ():
                self._outputs[channel]._record_error(exc)
        try:
            with self._config_lock:
                self._restore_all_pulse_config_locked()
        except Exception:
            log.exception("Could not restore Harp pulse configuration")
        if self._original_enable_encoders is not None and self._serial is not None:
            try:
                with self._config_lock:
                    self._config_exchange(
                        MSG_WRITE,
                        self._original_enable_encoders,
                        address=Reg.ENABLE_ENCODERS,
                        payload_type=PayloadType.U8,
                    )
                    self._p2di_encoder_restored = True
            except Exception:
                log.exception("Could not restore B2 ENABLE_ENCODERS")
        self._p1_prepared = False
        # Stop the keepalive and reader threads before writing Standby so
        # keepalive cannot immediately re-assert Active mode after cleanup.
        self._stop_reader.set()
        if self._keepalive_thread is not None:
            self._keepalive_thread.join(timeout=2.0)
            self._keepalive_thread = None
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=2.0)
        self._stop_disk_writer()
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
                port = factory(
                    self.behavior_port,
                    baudrate=1_000_000,
                    timeout=0.1,
                    write_timeout=2.0,
                )
                configure_serial_buffers(port, rx_size=131_072, tx_size=16_384)
                return port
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
        pause_reader: bool = True,
    ) -> None:
        serial_port = self._serial
        if serial_port is None:
            raise RuntimeError("Harp controller is not open")
        if pause_reader:
            self._pause_reader.set()
        try:
            if pause_reader:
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
            if pause_reader:
                self._pause_reader.clear()

    def _keepalive_loop(self) -> None:
        # Match the rig-validated streaming reader: re-assert Active
        # immediately after open, then keep the ~3 s board watchdog alive
        # from a dedicated thread so TX FlushFileBuffers never blocks RX.
        sent_initial = False
        while not self._stop_reader.is_set():
            if self._pause_reader.is_set():
                self._stop_reader.wait(0.005)
                continue
            try:
                self._write_active_keepalive()
                sent_initial = True
            except Exception as exc:
                self.reader_error = str(exc)
                log.warning("Harp Active keepalive failed: %s", exc)
            if self._stop_reader.wait(
                self._heartbeat_interval_s if sent_initial else 0.02
            ):
                break

    def _enqueue_disk_batch(self, batch: list[tuple[Any, ...]]) -> None:
        if not batch:
            return
        if self._disk_writer_thread is None:
            for item in batch:
                self._write_disk_record(item)
            return
        with self._disk_cond:
            self._disk_pending += len(batch)
        self._disk_queue.put(batch)

    def _stop_disk_writer(self) -> None:
        thread = self._disk_writer_thread
        if thread is None:
            return
        self._disk_queue.put(None)
        thread.join(timeout=5.0)
        self._disk_writer_thread = None

    def _disk_writer_loop(self) -> None:
        try:
            while True:
                batch = self._disk_queue.get()
                if batch is None:
                    self._disk_queue.task_done()
                    break
                try:
                    for item in batch:
                        self._write_disk_record(item)
                finally:
                    with self._disk_cond:
                        self._disk_pending = max(0, self._disk_pending - len(batch))
                        if self._disk_pending == 0:
                            self._disk_cond.notify_all()
                    self._disk_queue.task_done()
        finally:
            for fh in list(self._pulse_files.values()):
                try:
                    fh.flush()
                except Exception:
                    pass
            if self._piezo_file is not None:
                try:
                    self._piezo_file.flush()
                except Exception:
                    pass
            if self._raw_piezo_file is not None:
                try:
                    self._raw_piezo_file.flush()
                except Exception:
                    pass
            if self._p2di_file is not None:
                try:
                    self._p2di_file.flush()
                except Exception:
                    pass

    def _write_disk_record(self, item: tuple[Any, ...]) -> None:
        kind = item[0]
        if kind == "p2di":
            _, edge, state, elapsed, host_elapsed = item
            writer = self._p2di_writer
            fh = self._p2di_file
            if writer is None or fh is None:
                return
            writer.writerow([
                edge,
                int(state),
                f"{elapsed:.6f}",
                f"{elapsed:.6f}",
                f"{host_elapsed:.6f}",
            ])
            now = time.perf_counter()
            if now - self._p2di_last_flush >= 0.5:
                fh.flush()
                self._p2di_last_flush = now
            return
        if kind == "cam":
            _, channel, elapsed = item
            pulse_writer = self._pulse_writers.get(channel)
            fh = self._pulse_files.get(channel)
            if pulse_writer is None or fh is None:
                return
            pulse_writer.writerow([f"{elapsed:.6f}"])
            now = time.perf_counter()
            if now - self._last_flush.get(channel, 0.0) >= 1.0:
                fh.flush()
                self._last_flush[channel] = now
            return
        if kind == "piezo":
            _, elapsed, voltage_v, raw_payload = item
            writer = self._piezo_writer
            fh = self._piezo_file
            if writer is None or fh is None:
                return
            try:
                if self._raw_piezo_file is not None and raw_payload is not None:
                    self._raw_piezo_file.write(
                        struct.pack("<d", elapsed) + raw_payload
                    )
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

    def _read_loop(self) -> None:
        serial_port = self._serial
        buffer = bytearray()
        while not self._stop_reader.is_set():
            if self._pause_reader.is_set():
                time.sleep(0.002)
                continue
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
        if serial_port is not None:
            try:
                remaining = int(getattr(serial_port, "in_waiting", 0))
                if remaining > 0:
                    chunk = serial_port.read(remaining)
                    if chunk:
                        buffer.extend(chunk)
                        self._consume_bytearray(buffer)
            except Exception:
                pass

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
        disk_batch: list[tuple[Any, ...]] = []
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
                self._handle_frame(frame, _disk_batch=disk_batch)
        finally:
            if pos > 0:
                del buf[:pos]
            if disk_batch:
                self._enqueue_disk_batch(disk_batch)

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

    def _handle_frame(
        self,
        frame: bytes,
        *,
        _disk_batch: list[tuple[Any, ...]] | None = None,
    ) -> None:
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
                _disk_batch=_disk_batch,
            )
            return

        if address == int(Reg.DIGITAL_INPUT_STATE):
            disk_record: tuple[Any, ...] | None = None
            state_byte = (
                int(frame[11])
                if (payload_type & 0xEF) == int(PayloadType.U8) and len(frame) >= 13
                else None
            )
            with self._state_lock:
                self.parsed_frames += 1
                self.parsed_addresses[address] = (
                    self.parsed_addresses.get(address, 0) + 1
                )
                if self._harp_offset is None:
                    self._harp_offset = harp_time - host_elapsed
                elapsed = harp_time - self._harp_offset
                self._record_anchor_locked(host_elapsed, elapsed, force=self._enable_p2di_sync)
                if self._enable_p2di_sync and state_byte is not None:
                    cur_high = bool(state_byte & P2_DI_BIT)
                    if self._last_p2di_high is None or cur_high != self._last_p2di_high:
                        edge = "rising" if cur_high else "falling"
                        self._last_p2di_high = cur_high
                        self._p2di_events.append(
                            HarpEdgeRecord(
                                edge=edge,
                                harp_elapsed_s=elapsed,
                                host_elapsed_s=host_elapsed,
                                state=state_byte,
                            )
                        )
                        disk_record = ("p2di", edge, state_byte, elapsed, host_elapsed)
            if disk_record is not None:
                if _disk_batch is not None:
                    _disk_batch.append(disk_record)
                else:
                    self._enqueue_disk_batch([disk_record])
            return

        if address not in (int(Reg.CAMERA0_FRAME), int(Reg.CAMERA1_FRAME)):
            with self._state_lock:
                self.parsed_frames += 1
                self.parsed_addresses[address] = (
                    self.parsed_addresses.get(address, 0) + 1
                )
                if self._harp_offset is None:
                    self._harp_offset = harp_time - host_elapsed
                self._record_anchor_locked(host_elapsed, harp_time - self._harp_offset)
            return

        phys = 0 if address == int(Reg.CAMERA0_FRAME) else 1
        channel = self._camera_pin_map.get(phys, phys)
        pulse_writer = self._pulse_writers.get(channel)
        with self._state_lock:
            self.parsed_frames += 1
            self.parsed_addresses[address] = (
                self.parsed_addresses.get(address, 0) + 1
            )
            if self._harp_offset is None:
                self._harp_offset = harp_time - host_elapsed
            elapsed = harp_time - self._harp_offset
            self._record_anchor_locked(host_elapsed, elapsed)
            if pulse_writer is None:
                return
            pulse_index = self._pulse_counts[channel]
            self._pulse_counts[channel] = pulse_index + 1

        if pulse_index == 0:
            log.info(
                "First Harp Camera%d pulse received at %.6f s",
                channel,
                elapsed,
            )
        record = ("cam", channel, elapsed)
        if _disk_batch is not None:
            _disk_batch.append(record)
        else:
            self._enqueue_disk_batch([record])

    def _handle_piezo_sample(
        self,
        elapsed: float,
        payload: bytes,
        *,
        harp_time: float | None = None,
        host_elapsed: float | None = None,
        count_address: int | None = None,
        _disk_batch: list[tuple[Any, ...]] | None = None,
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
                self._record_anchor_locked(host_elapsed, elapsed)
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

        if self._piezo_writer is not None and self._piezo_file is not None:
            raw_bytes = (
                payload[: channel_count * 2]
                if self._raw_piezo_file is not None
                else None
            )
            record = ("piezo", elapsed, voltage_v, raw_bytes)
            if _disk_batch is not None:
                _disk_batch.append(record)
            else:
                self._enqueue_disk_batch([record])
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
        if self._p2di_file is not None:
            try:
                self._p2di_file.flush()
            except Exception:
                pass
            finally:
                try:
                    self._p2di_file.close()
                except Exception:
                    pass
            self._p2di_file = None
            self._p2di_writer = None
        for output in self._outputs.values():
            output.close()
        if self._serial is not None:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None
