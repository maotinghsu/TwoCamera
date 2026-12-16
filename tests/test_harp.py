from __future__ import annotations

import csv
import dataclasses
import struct
import threading
import time

import pytest

from two_camera.harp import (
    MSG_EVENT,
    MSG_WRITE,
    CameraOutputs,
    CameraEvents,
    DigitalOutputs,
    HarpCameraController,
    HarpPulseTester,
    OP_MODE_ACTIVE,
    OP_MODE_STANDBY,
    PayloadType,
    Reg,
    build_harp_message,
)
from two_camera.session import RecordingSession
from two_camera.settings import PiezoSettings, RecorderSettings


class FakeSerial:
    def __init__(self, *args, **kwargs):
        self.writes: list[bytes] = []
        self._incoming = bytearray()
        self._lock = threading.Lock()
        self.closed = False
        self.reset_count = 0
        self.registers: dict[int, int] = {
            int(Reg.DIGITAL_INPUT_STATE): 0,
            int(Reg.OUTPUT_PULSE_ENABLE): 0x3018,
            int(Reg.ENABLE_ENCODERS): 0,
            **{r: 500 for r in range(int(Reg.PULSE_DO_PORT0), int(Reg.PULSE_DO3) + 1)},
            **{r: 3000 for r in range(int(Reg.PWM_FREQUENCY_DO0), int(Reg.PWM_FREQUENCY_DO3) + 1)},
            **{r: 50 for r in range(int(Reg.PWM_DUTY_CYCLE_DO0), int(Reg.PWM_DUTY_CYCLE_DO3) + 1)},
        }

    @property
    def in_waiting(self):
        with self._lock:
            return len(self._incoming)

    def read(self, count):
        with self._lock:
            data = bytes(self._incoming[:count])
            del self._incoming[:count]
        return data

    def write(self, data):
        frame = bytes(data)
        self.writes.append(frame)
        addr = int(frame[2])
        # A real Behavior board echoes accepted output writes. Tests must
        # distinguish serial-driver success from device acceptance.
        if addr in (int(Reg.OUTPUT_SET), int(Reg.OUTPUT_CLEAR)):
            self.push(frame)
        elif addr in self.registers:
            is_u8 = (
                addr in range(int(Reg.PWM_DUTY_CYCLE_DO0), int(Reg.PWM_DUTY_CYCLE_DO3) + 1)
                or addr in (int(Reg.DIGITAL_INPUT_STATE), int(Reg.ENABLE_ENCODERS))
            )
            ptype = PayloadType.U8 if is_u8 else PayloadType.U16
            if frame[0] == MSG_WRITE:
                self.registers[addr] = frame[5] if is_u8 else int.from_bytes(frame[5:7], "little")
            self.push(build_harp_message(frame[0], addr, ptype, self.registers[addr]))
        elif addr in (int(Reg.PWM_START), int(Reg.PWM_STOP)):
            self.push(build_harp_message(frame[0], addr, PayloadType.U8, frame[5]))
        return len(frame)

    def flush(self):
        return None

    def reset_input_buffer(self):
        self.reset_count += 1
        with self._lock:
            self._incoming.clear()

    def close(self):
        self.closed = True

    def push(self, data: bytes):
        with self._lock:
            self._incoming.extend(data)


def wait_until(predicate, timeout=2.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition was not reached before timeout")


def timestamped_camera_event(channel: int, seconds: int, fraction: int = 0):
    address = Reg.CAMERA0_FRAME if channel == 0 else Reg.CAMERA1_FRAME
    payload_type = int(PayloadType.U8) | 0x10
    trailing = (
        bytes([int(address), 0xFF, payload_type])
        + struct.pack("<IH", seconds, fraction)
        + b"\x01"
    )
    length = len(trailing) + 1
    body = bytes([MSG_EVENT, length]) + trailing
    return body + bytes([sum(body) & 0xFF])


def timestamped_analog_event(
    seconds: int,
    fraction: int,
    values: tuple[int, ...] = (0, 0, 0),
):
    payload_type = int(PayloadType.S16) | 0x10
    payload = struct.pack("<" + "h" * len(values), *values)
    trailing = (
        bytes([int(Reg.ANALOG_DATA), 0xFF, payload_type])
        + struct.pack("<IH", seconds, fraction)
        + payload
    )
    length = len(trailing) + 1
    body = bytes([MSG_EVENT, length]) + trailing
    return body + bytes([sum(body) & 0xFF])


def make_session(tmp_path, channels=(0, 1)):
    base = RecorderSettings()
    cameras = tuple(
        dataclasses.replace(
            camera, enabled=camera.channel in set(channels)
        )
        for camera in base.cameras
    )
    settings = dataclasses.replace(
        base,
        data_root=str(tmp_path),
        subject_id="test",
        session_name="harp",
        cameras=cameras,
    )
    return RecordingSession(settings)


def test_harp_message_checksum_and_frequency_width():
    start = build_harp_message(
        MSG_WRITE,
        Reg.START_CAMERAS,
        PayloadType.U8,
        int(CameraOutputs.BOTH),
    )
    assert start[:6] == bytes(
        [MSG_WRITE, 5, int(Reg.START_CAMERAS), 0xFF, 1, 3]
    )
    assert start[-1] == sum(start[:-1]) & 0xFF

    frequency = build_harp_message(
        MSG_WRITE, Reg.CAMERA1_FREQUENCY, PayloadType.U16, 200
    )
    assert frequency[1] == 6
    assert struct.unpack("<H", frequency[5:7])[0] == 200
    assert frequency[-1] == sum(frequency[:-1]) & 0xFF


def test_do2_frames_use_direct_output_registers_and_mask():
    rising = HarpCameraController._output_frame(2, active=True)
    falling = HarpCameraController._output_frame(2, active=False)

    assert rising[:7] == bytes(
        [
            MSG_WRITE,
            6,
            int(Reg.OUTPUT_SET),
            0xFF,
            int(PayloadType.U16),
            0x00,
            0x10,
        ]
    )
    assert falling[:7] == bytes(
        [
            MSG_WRITE,
            6,
            int(Reg.OUTPUT_CLEAR),
            0xFF,
            int(PayloadType.U16),
            0x00,
            0x10,
        ]
    )
    assert rising[-1] == sum(rising[:-1]) & 0xFF
    assert falling[-1] == sum(falling[:-1]) & 0xFF


@pytest.mark.parametrize("channel, mask", [(2, 0x1000), (3, 0x2000)])
def test_standalone_output_test_is_one_named_pulse_and_never_touches_cameras(channel, mask):
    fake = FakeSerial()
    tester = HarpPulseTester(
        "COM5", channel=channel, serial_factory=lambda *args, **kwargs: fake
    )

    result = tester.run(
        width_s=0.005, stop_event=threading.Event()
    )

    addresses = [frame[2] for frame in fake.writes]
    assert addresses == [
        int(Reg.OUTPUT_CLEAR),
        int(Reg.OUTPUT_CLEAR),
        int(Reg.EVENT_ENABLE),
        int(Reg.OPERATION_CONTROL),
        int(Reg.OPERATION_CONTROL),
        int(Reg.OUTPUT_SET),
        int(Reg.OUTPUT_CLEAR),
        int(Reg.OUTPUT_CLEAR),
        int(Reg.OUTPUT_CLEAR),
        int(Reg.OPERATION_CONTROL),
        int(Reg.EVENT_ENABLE),
    ]
    assert fake.writes[2][5] == int(CameraEvents.CAMERA0)
    assert fake.writes[3][5] == OP_MODE_ACTIVE
    assert fake.writes[4][5] == OP_MODE_ACTIVE
    rising = [frame for frame in fake.writes if frame[2] == int(Reg.OUTPUT_SET)]
    assert len(rising) == 1
    assert int.from_bytes(rising[0][5:7], "little") == mask
    assert fake.writes[-2][5] == OP_MODE_STANDBY
    assert int(Reg.START_CAMERAS) not in addresses
    assert int(Reg.STOP_CAMERAS) not in addresses
    assert result["completed"] is True
    assert result["cancelled_before_start"] is False
    assert result["actual_width_s"] >= 0.004
    assert fake.closed


def test_standalone_long_do2_test_keeps_harp_active():
    fake = FakeSerial()
    tester = HarpPulseTester(
        "COM5",
        serial_factory=lambda *args, **kwargs: fake,
        heartbeat_interval_s=0.01,
    )

    result = tester.run(
        width_s=0.035, stop_event=threading.Event()
    )

    active_frames = [
        frame
        for frame in fake.writes
        if frame[2] == int(Reg.OPERATION_CONTROL)
        and frame[5] == OP_MODE_ACTIVE
    ]
    assert len(active_frames) >= 3
    assert result["completed"] is True


def test_standalone_do2_test_cancelled_before_start_does_not_open_port():
    opened = []
    tester = HarpPulseTester(
        "COM5",
        serial_factory=lambda *args, **kwargs: opened.append(True),
    )
    stop_event = threading.Event()
    stop_event.set()

    result = tester.run(width_s=1.0, stop_event=stop_event)

    assert result["cancelled_before_start"] is True
    assert opened == []


def test_selected_channel_uses_stop_set_arm_start_register_order(tmp_path):
    fake = FakeSerial()
    controller = HarpCameraController(
        "COM5",
        {1},
        make_session(tmp_path, channels=(1,)),
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    fake.writes.clear()
    controller.stop_all_outputs()
    controller.set_frequencies({1: 60})
    controller.start_selected_outputs()
    writes = list(fake.writes)
    controller.close()

    assert [frame[2] for frame in writes] == [
        int(Reg.STOP_CAMERAS),
        int(Reg.CAMERA1_FREQUENCY),
        int(Reg.START_CAMERAS),
    ]
    assert writes[0][5] == int(CameraOutputs.BOTH)
    assert writes[-1][5] == int(CameraOutputs.CAMERA1)


def test_open_enables_selected_events_active_keepalive_and_standby(tmp_path):
    fake = FakeSerial()
    controller = HarpCameraController(
        "COM5",
        {1},
        make_session(tmp_path, channels=(1,)),
        serial_factory=lambda *args, **kwargs: fake,
        heartbeat_interval_s=0.02,
    )
    controller.open(t0=time.perf_counter())
    wait_until(
        lambda: sum(
            frame[2] == int(Reg.OPERATION_CONTROL)
            and frame[5] == OP_MODE_ACTIVE
            for frame in fake.writes
        )
        >= 2
    )
    controller.close()

    event_writes = [
        frame for frame in fake.writes
        if frame[2] == int(Reg.EVENT_ENABLE)
    ]
    operation_writes = [
        frame for frame in fake.writes
        if frame[2] == int(Reg.OPERATION_CONTROL)
    ]
    assert event_writes[0][5] == int(CameraEvents.CAMERA1)
    assert event_writes[-1][5] == 0
    assert operation_writes[0][5] == OP_MODE_ACTIVE
    assert operation_writes[-1][5] == OP_MODE_STANDBY


def test_piezo_event_mask_calibration_timestamps_and_csv(tmp_path):
    fake = FakeSerial()
    session = make_session(tmp_path, channels=(0,))
    piezo = PiezoSettings(enabled=True)
    controller = HarpCameraController(
        "COM5",
        {0},
        session,
        piezo=piezo,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    event_enable = next(
        frame
        for frame in fake.writes
        if frame[2] == int(Reg.EVENT_ENABLE) and frame[5] != 0
    )
    assert event_enable[5] == int(
        CameraEvents.CAMERA0 | CameraEvents.ANALOG_DATA
    )

    fake.push(timestamped_analog_event(12, 0, (100, -2, 7)))
    fake.push(timestamped_analog_event(12, 31, (101, -2, 7)))
    fake.push(timestamped_analog_event(12, 125, (102, -2, 7)))
    wait_until(lambda: controller.diagnostics["piezo"]["sample_count"] == 3)
    snapshot = controller.piezo_snapshot()
    diagnostics = controller.diagnostics["piezo"]
    controller.close()

    assert snapshot["sample_count"] == 3
    assert snapshot["last_voltage_v"] == pytest.approx(
        (102 - (-2.21)) / 795.95
    )
    assert snapshot["times"][1] - snapshot["times"][0] == pytest.approx(
        31 * 32e-6
    )
    assert diagnostics["gap_count_over_2ms"] == 1
    assert diagnostics["maximum_gap_ms"] == pytest.approx(94 * 0.032)
    rows = list(csv.DictReader(session.piezo_trace_path().open()))
    assert len(rows) == 3
    assert list(rows[0]) == ["harp_elapsed_s", "voltage_v"]
    assert float(rows[0]["voltage_v"]) == pytest.approx(
        (100 - (-2.21)) / 795.95, abs=1e-6
    )


def test_piezo_only_stream_never_touches_camera_registers(tmp_path):
    fake = FakeSerial()
    session = make_session(tmp_path, channels=())
    controller = HarpCameraController(
        "COM5",
        set(),
        session,
        piezo=PiezoSettings(enabled=True),
        camera_events=False,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    fake.push(timestamped_analog_event(5, 0, (0, 0)))
    wait_until(lambda: controller.diagnostics["piezo"]["sample_count"] == 1)
    controller.close()

    addresses = [frame[2] for frame in fake.writes]
    assert int(Reg.START_CAMERAS) not in addresses
    assert int(Reg.STOP_CAMERAS) not in addresses
    assert int(Reg.CAMERA0_FREQUENCY) not in addresses
    assert int(Reg.CAMERA1_FREQUENCY) not in addresses
    assert session.piezo_trace_path().exists()


def test_shared_preview_do2_pulse_does_not_reset_piezo_stream():
    fake = FakeSerial()
    controller = HarpCameraController(
        "COM5",
        set(),
        None,
        piezo=PiezoSettings(enabled=True),
        camera_events=False,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    fake.push(timestamped_analog_event(3, 0, (10, 0, 0)))
    wait_until(lambda: controller.diagnostics["piezo"]["sample_count"] == 1)
    resets_before = fake.reset_count

    result = controller.run_test_pulse(
        channel=2,
        width_s=0.003, stop_event=threading.Event()
    )
    fake.push(timestamped_analog_event(3, 31, (11, 0, 0)))
    wait_until(lambda: controller.diagnostics["piezo"]["sample_count"] == 2)
    controller.close()

    assert result["completed"] is True
    assert fake.reset_count == resets_before


def test_piezo_runtime_csv_failure_stops_saving_but_keeps_streaming(tmp_path):
    class FailingWriter:
        def writerow(self, row):
            raise OSError("piezo disk full")

    fake = FakeSerial()
    session = make_session(tmp_path, channels=())
    controller = HarpCameraController(
        "COM5",
        set(),
        session,
        piezo=PiezoSettings(enabled=True),
        camera_events=False,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    controller._piezo_writer = FailingWriter()
    fake.push(timestamped_analog_event(7, 0, (20, 0, 0)))
    fake.push(timestamped_analog_event(7, 31, (21, 0, 0)))
    wait_until(lambda: controller.diagnostics["piezo"]["sample_count"] == 2)
    diagnostics = controller.diagnostics
    controller.close()

    assert diagnostics["piezo"]["sample_count"] == 2
    assert "disk full" in diagnostics["piezo"]["error"]


def test_piezo_buffer_is_bounded_and_corrupt_stream_recovers():
    controller = HarpCameraController(
        "COM5",
        set(),
        None,
        piezo=PiezoSettings(enabled=True),
        camera_events=False,
    )
    controller._t0 = time.perf_counter()
    first = timestamped_analog_event(1, 0, (0, 0, 0))
    remainder = controller._consume_frames(b"\x99\x88" + first)
    assert remainder == b""
    for index in range(1, 10_025):
        seconds, tick = divmod(index * 31, 31_250)
        controller._handle_frame(
            timestamped_analog_event(
                1 + seconds, tick, (index % 30_000, 0, 0)
            )
        )

    snapshot = controller.piezo_snapshot()
    assert controller.parser_errors >= 2
    assert snapshot["sample_count"] == 10_025
    assert len(snapshot["times"]) == 10_000
    assert len(snapshot["volts"]) == 10_000


def test_fragmented_corrupt_stream_resynchronizes_and_logs_pulses(tmp_path):
    fake = FakeSerial()
    session = make_session(tmp_path, channels=(1,))
    controller = HarpCameraController(
        "COM5",
        {1},
        session,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    first = timestamped_camera_event(1, 100)
    corrupt = bytearray(timestamped_camera_event(1, 99))
    corrupt[-1] ^= 0xFF
    second = timestamped_camera_event(1, 101)
    fake.push(b"\x99" + bytes(corrupt) + first[:5])
    time.sleep(0.02)
    fake.push(first[5:] + second)
    wait_until(lambda: controller.pulse_counts.get(1) == 2)
    controller.close()

    rows = session.camera_pulses_path(1).read_text().strip().splitlines()
    assert rows[0] == "harp_elapsed_s"
    values = [float(row) for row in rows[1:]]
    assert len(values) == 2
    assert abs((values[1] - values[0]) - 1.0) < 0.001
    assert controller.parser_errors > 0


def test_harp_fractional_timestamp_uses_32_microsecond_ticks(tmp_path):
    fake = FakeSerial()
    session = make_session(tmp_path, channels=(0,))
    controller = HarpCameraController(
        "COM5",
        {0},
        session,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    fake.push(timestamped_camera_event(0, 100, 0))
    fake.push(timestamped_camera_event(0, 100, 156))
    wait_until(lambda: controller.pulse_counts.get(0) == 2)
    controller.close()

    rows = session.camera_pulses_path(0).read_text().strip().splitlines()[1:]
    values = [float(row) for row in rows]
    assert abs((values[1] - values[0]) - 0.004992) < 0.000001


def test_piezo_ring_buffer_preserves_single_sample_spike_when_downsampled():
    controller = HarpCameraController(
        "COM5",
        set(),
        None,
        piezo=PiezoSettings(enabled=True),
        camera_events=False,
    )
    controller._t0 = time.perf_counter()
    # Push 10,050 samples (exceeding ring capacity of 10,000) with a single sharp spike
    spike_index = 4_321
    for index in range(1, 10_051):
        seconds, tick = divmod(index * 31, 31_250)
        adc_val = 4000 if index == spike_index else 0
        controller._handle_frame(
            timestamped_analog_event(1 + seconds, tick, (adc_val, 0, 0))
        )

    full = controller.piezo_snapshot()
    binned = controller.piezo_snapshot(max_points=1000)
    assert full["sample_count"] == 10_050
    assert len(full["times"]) == 10_000
    assert len(full["volts"]) == 10_000
    assert len(binned["times"]) <= 1000
    assert len(binned["times"]) == len(binned["volts"])
    assert binned["times"][0] == pytest.approx(full["times"][0])
    assert binned["times"][-1] == pytest.approx(full["times"][-1])
    assert float(binned["volts"].max()) == pytest.approx(float(full["volts"].max()))
    assert all(
        binned["times"][i] <= binned["times"][i + 1]
        for i in range(len(binned["times"]) - 1)
    )


def test_trigger_lifecycle_never_resets_serial_and_drains_trailing_events(tmp_path):
    """Trigger start/frequency/stop never call reset_input_buffer and stop/close drain trailing events."""
    fake = FakeSerial()
    session = make_session(tmp_path, channels=(0, 1))
    controller = HarpCameraController(
        "COM5",
        {0, 1},
        session,
        piezo=PiezoSettings(enabled=True),
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    try:
        assert fake.reset_count == 0
        controller.stop_all_outputs()
        controller.set_frequencies({0: 200, 1: 60})
        controller.start_selected_outputs()
        assert fake.reset_count == 0

        # Push trailing camera & piezo events right as trigger stop + drain_s runs.
        fake.push(
            timestamped_camera_event(0, 1, 0)
            + timestamped_camera_event(1, 1, 0)
            + timestamped_analog_event(1, 31, (150, 0, 0))
        )
        controller.stop_all_outputs(drain_s=0.05)
        fake.push(timestamped_camera_event(0, 2, 0))
    finally:
        controller.close()

    assert fake.reset_count == 0
    assert controller.pulse_counts[0] == 2
    assert controller.pulse_counts[1] == 1
    assert controller.diagnostics["piezo"]["sample_count"] == 1


def test_serial_buffer_enlarged_and_decoupled_disk_writer_flushes_burst(tmp_path):
    """Harp enlarges Windows serial RX/TX buffers and flushes high-rate bursts without loss."""
    buffer_calls: list[tuple[int, int]] = []

    class BufferedSerial(FakeSerial):
        def set_buffer_size(self, rx_size=None, tx_size=None):
            buffer_calls.append((int(rx_size), int(tx_size)))

    fake = BufferedSerial()
    session = make_session(tmp_path, channels=(0,))
    controller = HarpCameraController(
        "COM5",
        {0},
        session,
        piezo=PiezoSettings(enabled=True),
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    try:
        assert buffer_calls == [(131_072, 16_384)]
        # Push a burst of 1,500 Piezo frames + 150 camera pulses in large chunks
        payload = bytearray()
        for i in range(1, 1_501):
            sec, tick = divmod(i * 31, 31_250)
            payload.extend(timestamped_analog_event(10 + sec, tick, (i % 1000, 0, 0)))
            if i % 10 == 0:
                payload.extend(timestamped_camera_event(0, 10 + sec, tick))
        fake.push(bytes(payload))
        wait_until(lambda: controller.piezo_sample_count == 1_500 and controller.pulse_counts.get(0) == 150)
    finally:
        controller.close()

    piezo_rows = session.piezo_trace_path().read_text(encoding="utf-8").strip().splitlines()
    cam_rows = session.camera_pulses_path(0).read_text(encoding="utf-8").strip().splitlines()
    assert len(piezo_rows) == 1_501  # header + 1,500 samples
    assert len(cam_rows) == 151  # header + 150 pulses


def test_health_error_is_lightweight_and_does_not_block_on_output_lock(tmp_path):
    """health_error() reports errors promptly without contending with _output_reply_lock."""
    fake = FakeSerial()
    session = make_session(tmp_path, channels=())
    controller = HarpCameraController(
        "COM5",
        set(),
        session,
        piezo=PiezoSettings(enabled=True),
        camera_events=False,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    try:
        with controller._output_reply_lock:
            assert controller.health_error() == ""
            controller.reader_error = "simulated disconnect"
            assert controller.health_error() == "simulated disconnect"
            controller.reader_error = ""
            controller._piezo_error = "disk full"
            assert controller.health_error() == "disk full"
    finally:
        controller.close()


