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
    HarpDO2PulseTester,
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
        self.writes.append(bytes(data))
        return len(data)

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
    rising = HarpCameraController._do2_frame(active=True)
    falling = HarpCameraController._do2_frame(active=False)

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


def test_standalone_do2_test_is_one_pulse_and_never_touches_cameras():
    fake = FakeSerial()
    tester = HarpDO2PulseTester(
        "COM5", serial_factory=lambda *args, **kwargs: fake
    )

    result = tester.run(
        width_s=0.005, stop_event=threading.Event()
    )

    addresses = [frame[2] for frame in fake.writes]
    assert addresses == [
        int(Reg.OUTPUT_CLEAR),
        int(Reg.EVENT_ENABLE),
        int(Reg.OPERATION_CONTROL),
        int(Reg.OPERATION_CONTROL),
        int(Reg.OUTPUT_SET),
        int(Reg.OUTPUT_CLEAR),
        int(Reg.OUTPUT_CLEAR),
        int(Reg.OPERATION_CONTROL),
        int(Reg.EVENT_ENABLE),
    ]
    assert fake.writes[1][5] == int(CameraEvents.CAMERA0)
    assert fake.writes[2][5] == OP_MODE_ACTIVE
    assert fake.writes[3][5] == OP_MODE_ACTIVE
    assert fake.writes[-2][5] == OP_MODE_STANDBY
    assert int(Reg.START_CAMERAS) not in addresses
    assert int(Reg.STOP_CAMERAS) not in addresses
    assert result["completed"] is True
    assert result["cancelled_before_start"] is False
    assert result["actual_width_s"] >= 0.004
    assert fake.closed


def test_standalone_long_do2_test_keeps_harp_active():
    fake = FakeSerial()
    tester = HarpDO2PulseTester(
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
    tester = HarpDO2PulseTester(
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

    result = controller.run_test_do2_pulse(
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
    assert rows[0] == "pulse_index,harp_elapsed_s"
    values = [float(row.split(",")[1]) for row in rows[1:]]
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
    values = [float(row.split(",")[1]) for row in rows]
    assert abs((values[1] - values[0]) - 0.004992) < 0.000001


def test_do2_start_periodic_and_final_pulses_are_logged(tmp_path):
    fake = FakeSerial()
    session = make_session(tmp_path, channels=(0,))
    controller = HarpCameraController(
        "COM5",
        {0},
        session,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    reset_count = fake.reset_count
    recording_start = time.perf_counter()
    controller.start_do2_markers(
        pulse_width_ms=5,
        interval_s=0.1,
        recording_start_perf=recording_start,
    )
    wait_until(
        lambda: controller.diagnostics["do2_pulse_counts"]["periodic"] >= 2
    )
    controller.stop_do2_markers(send_final=True)
    diagnostics = controller.diagnostics
    # Marker writes are full-duplex-safe and never clear camera event bytes.
    assert fake.reset_count == reset_count
    controller.close()

    with session.do2_pulses_path().open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    types = [row["pulse_type"] for row in rows]
    assert types[0] == "start"
    assert types[-1] == "stop"
    assert types.count("periodic") >= 2
    assert diagnostics["do2_pulse_counts"]["start"] == 1
    assert diagnostics["do2_pulse_counts"]["stop"] == 1
    assert all(
        float(row["falling_host_elapsed_s"])
        > float(row["rising_host_elapsed_s"])
        for row in rows
    )
    assert all(float(row["actual_width_ms"]) >= 5.0 for row in rows)


def test_do2_periodic_marker_is_suppressed_in_timed_final_window(tmp_path):
    fake = FakeSerial()
    session = make_session(tmp_path, channels=(0,))
    controller = HarpCameraController(
        "COM5",
        {0},
        session,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    recording_start = time.perf_counter()
    controller.start_do2_markers(
        pulse_width_ms=20,
        interval_s=0.1,
        recording_start_perf=recording_start,
        automatic_stop_perf=recording_start + 0.11,
    )
    time.sleep(0.04)
    controller.stop_do2_markers(send_final=True)
    counts = controller.diagnostics["do2_pulse_counts"]
    controller.close()

    assert counts == {
        "start": 1,
        "periodic": 0,
        "stop": 1,
        "single": 0,
    }


def test_manual_stop_during_periodic_pulse_keeps_final_distinct(tmp_path):
    fake = FakeSerial()
    session = make_session(tmp_path, channels=(0,))
    controller = HarpCameraController(
        "COM5",
        {0},
        session,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    recording_start = time.perf_counter()
    controller.start_do2_markers(
        pulse_width_ms=30,
        interval_s=0.1,
        recording_start_perf=recording_start,
    )
    wait_until(
        lambda: sum(
            frame[2] == int(Reg.OUTPUT_SET) for frame in fake.writes
        )
        >= 2
    )
    controller.stop_do2_markers(send_final=True)
    controller.close()

    with session.do2_pulses_path().open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert [row["pulse_type"] for row in rows] == [
        "start",
        "periodic",
        "stop",
    ]
    assert float(rows[1]["falling_host_elapsed_s"]) <= float(
        rows[2]["rising_host_elapsed_s"]
    )


def test_single_delayed_pulse_completes_once_without_markers(tmp_path):
    fake = FakeSerial()
    session = make_session(tmp_path, channels=(0,))
    controller = HarpCameraController(
        "COM5",
        {0},
        session,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    recording_start = time.perf_counter()
    controller.start_do2_markers(
        mode="single",
        pulse_width_ms=5,
        interval_s=0.1,
        single_delay_s=0.02,
        single_width_s=0.03,
        recording_start_perf=recording_start,
    )
    wait_until(
        lambda: controller.diagnostics["do2_single_status"] == "completed"
    )
    controller.stop_do2_markers(send_final=False)
    diagnostics = controller.diagnostics
    controller.close()

    with session.do2_pulses_path().open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert [row["pulse_type"] for row in rows] == ["single"]
    assert 25.0 <= float(rows[0]["actual_width_ms"]) <= 50.0
    assert diagnostics["do2_mode"] == "single"
    assert diagnostics["do2_single_status"] == "completed"
    assert diagnostics["do2_pulse_counts"] == {
        "start": 0,
        "periodic": 0,
        "stop": 0,
        "single": 1,
    }


def test_zero_delay_single_pulse_starts_immediately(tmp_path):
    fake = FakeSerial()
    session = make_session(tmp_path, channels=(0,))
    controller = HarpCameraController(
        "COM5",
        {0},
        session,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    recording_start = time.perf_counter()
    controller.start_do2_markers(
        mode="single",
        pulse_width_ms=5,
        interval_s=0.1,
        single_delay_s=0.0,
        single_width_s=0.02,
        recording_start_perf=recording_start,
    )
    wait_until(
        lambda: controller.diagnostics["do2_single_status"] == "completed"
    )
    controller.stop_do2_markers(send_final=False)
    controller.close()

    with session.do2_pulses_path().open(newline="") as fh:
        row = next(csv.DictReader(fh))
    assert float(row["rising_host_elapsed_s"]) >= 0.0
    assert row["pulse_type"] == "single"


def test_single_stop_before_delay_emits_no_pulse(tmp_path):
    fake = FakeSerial()
    session = make_session(tmp_path, channels=(0,))
    controller = HarpCameraController(
        "COM5",
        {0},
        session,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    controller.start_do2_markers(
        mode="single",
        pulse_width_ms=5,
        interval_s=0.1,
        single_delay_s=0.5,
        single_width_s=0.2,
        recording_start_perf=time.perf_counter(),
    )
    controller.stop_do2_markers(send_final=False)
    diagnostics = controller.diagnostics
    controller.close()

    with session.do2_pulses_path().open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert rows == []
    assert diagnostics["do2_single_status"] == "not_reached"


def test_single_stop_while_high_truncates_and_returns_promptly(tmp_path):
    fake = FakeSerial()
    session = make_session(tmp_path, channels=(0,))
    controller = HarpCameraController(
        "COM5",
        {0},
        session,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    controller.start_do2_markers(
        mode="single",
        pulse_width_ms=5,
        interval_s=0.1,
        single_delay_s=0.01,
        single_width_s=1.0,
        recording_start_perf=time.perf_counter(),
    )
    wait_until(
        lambda: controller.diagnostics["do2_single_status"] == "high"
    )
    stopped = time.perf_counter()
    controller.stop_do2_markers(send_final=False)
    stop_latency = time.perf_counter() - stopped
    diagnostics = controller.diagnostics
    controller.close()

    with session.do2_pulses_path().open(newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert stop_latency < 0.2
    assert [row["pulse_type"] for row in rows] == ["single"]
    assert float(rows[0]["actual_width_ms"]) < 200.0
    assert diagnostics["do2_single_status"] == "truncated"


def test_single_delayed_write_failure_reports_error_and_forces_low(tmp_path):
    class FailOnSetSerial(FakeSerial):
        def write(self, data):
            frame = bytes(data)
            if frame[2] == int(Reg.OUTPUT_SET):
                raise RuntimeError("DO2 set failed")
            return super().write(frame)

    fake = FailOnSetSerial()
    session = make_session(tmp_path, channels=(0,))
    controller = HarpCameraController(
        "COM5",
        {0},
        session,
        serial_factory=lambda *args, **kwargs: fake,
    )
    controller.open(t0=time.perf_counter())
    controller.start_do2_markers(
        mode="single",
        pulse_width_ms=5,
        interval_s=0.1,
        single_delay_s=0.0,
        single_width_s=0.02,
        recording_start_perf=time.perf_counter(),
    )
    wait_until(
        lambda: controller.diagnostics["do2_single_status"] == "error"
    )
    diagnostics = controller.diagnostics
    controller.stop_do2_markers(send_final=False)
    controller.close()

    assert "DO2 set failed" in diagnostics["do2_error"]
    assert any(
        frame[2] == int(Reg.OUTPUT_CLEAR) for frame in fake.writes
    )
