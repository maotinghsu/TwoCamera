"""Independent physical-line scheduling with fake serial, never real hardware."""

from __future__ import annotations

import csv
import dataclasses
import json
import pathlib
import threading
import time

import pytest

from two_camera.controller import ControllerState, RecordingController
from two_camera.harp import HarpCameraController, Reg
from two_camera.outputs import PULSE_COLUMNS, PulseOutput
from two_camera.session import RecordingSession
from two_camera.settings import RecorderSettings, do3_pwm_params, hw_pulse_width_ms
from .test_controller import FakeCapture, wait_state
from .test_harp import FakeSerial, timestamped_analog_event, wait_until


class WireSerial(FakeSerial):
    def __init__(self):
        super().__init__()
        self.edges = []
        self.levels = {2: False, 3: False}
        self.fail_channel = None
        self.fail_high = True
        self.fail_after = 0
        self.matches = 0
        self._hw_lock = threading.Lock()
        self._hw_timers: dict[int, threading.Timer] = {}

    def _cancel_hw_timer(self, channel: int) -> None:
        timer = self._hw_timers.pop(channel, None)
        if timer is not None:
            timer.cancel()

    def _expire_hw(self, channel: int) -> None:
        with self._hw_lock:
            self._hw_timers.pop(channel, None)
            if self.levels.get(channel):
                self.levels[channel] = False
                self.edges.append((channel, False, time.perf_counter()))

    def close(self):
        with self._hw_lock:
            for ch in list(self._hw_timers):
                self._cancel_hw_timer(ch)
        super().close()

    def write(self, data):
        frame = bytes(data)
        if frame[2] in (Reg.OUTPUT_SET, Reg.OUTPUT_CLEAR):
            mask = int.from_bytes(frame[5:7], "little")
            channel = {0x1000: 2, 0x2000: 3}[mask]
            high = frame[2] == Reg.OUTPUT_SET
            if channel == self.fail_channel and high == self.fail_high:
                self.matches += 1
                if self.matches > self.fail_after:
                    self.fail_channel = None  # one failed command, low retry works
                    raise OSError(f"DO{channel} simulated write failure")
            now = time.perf_counter()
            pulse_reg = int(Reg.PULSE_DO2) if channel == 2 else int(Reg.PULSE_DO3)
            with self._hw_lock:
                self._cancel_hw_timer(channel)
                self.edges.append((channel, high, now))
                self.levels[channel] = high
                if high and (self.registers.get(int(Reg.OUTPUT_PULSE_ENABLE), 0) & mask):
                    ms = max(1, int(self.registers.get(pulse_reg, 100)))
                    timer = threading.Timer(ms / 1000.0, self._expire_hw, args=(channel,))
                    timer.daemon = True
                    self._hw_timers[channel] = timer
                    timer.start()
        return super().write(frame)


def settings_for(tmp_path, **changes):
    defaults = dict(do2_enabled=True, do3_enabled=True, do3_hardware_pwm=False)
    defaults.update(changes)
    return dataclasses.replace(
        RecorderSettings(), data_root=str(tmp_path), subject_id="test",
        session_name="outputs",
        **defaults,
    )


def open_harp(tmp_path, *, serial=None, **changes):
    base = RecorderSettings()
    defaults = dict(
        do2_enabled=True, do3_enabled=True, do3_hardware_pwm=False,
        do2_single_delay_s=0.02, do2_single_width_s=0.3505,
        do3_pulse_width_ms=10, do3_interval_s=0.1,
    )
    defaults.update(changes)
    settings = dataclasses.replace(
        base, data_root=str(tmp_path), subject_id="test", session_name="outputs",
        **defaults,
    )
    session = RecordingSession(settings)
    wire = serial or WireSerial()
    harp = HarpCameraController(
        "COM5", {0, 1}, session, piezo=settings.piezo,
        serial_factory=lambda *args, **kwargs: wire,
    )
    t0 = time.perf_counter() - 1.5  # distinct shared session and recording zeros
    harp.open(t0=t0)
    return harp, wire, session, t0


def read_pulses(session, channel):
    with (session.folder / f"DO{channel}Pulses.csv").open(newline="") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == PULSE_COLUMNS == [
            "pulse_type", "rising_host_elapsed_s", "falling_host_elapsed_s",
            "actual_width_ms", "rising_harp_elapsed_s", "falling_harp_elapsed_s",
        ]
        rows = list(reader)
        assert all(None not in row and None not in row.values() for row in rows)
        return rows


@pytest.mark.parametrize("channel, high, expected", [
    (2, True, bytes.fromhex("02 06 22 ff 02 00 10 3b")),
    (2, False, bytes.fromhex("02 06 23 ff 02 00 10 3c")),
    (3, True, bytes.fromhex("02 06 22 ff 02 00 20 4b")),
    (3, False, bytes.fromhex("02 06 23 ff 02 00 20 4c")),
])
def test_exact_output_bytes(channel, high, expected):
    assert HarpCameraController._output_frame(channel, active=high) == expected


@pytest.mark.parametrize("do2, do3", [(False, False), (True, False), (False, True), (True, True)])
def test_all_output_selections_have_only_selected_logs_and_pulses(tmp_path, do2, do3):
    harp, wire, session, _ = open_harp(
        tmp_path, do2_enabled=do2, do3_enabled=do3,
        do2_single_delay_s=0, do2_single_width_s=0.01,
    )
    try:
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        if do2:
            wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "completed")
        harp.stop_recording_outputs(send_final=True)
        for channel, selected in ((2, do2), (3, do3)):
            assert (session.folder / f"DO{channel}Pulses.csv").exists() is selected
            assert any(c == channel and high for c, high, _ in wire.edges) is selected
            assert harp.diagnostics[f"do{channel}"]["enabled"] is selected
        if do2:
            assert [row["pulse_type"] for row in read_pulses(session, 2)] == ["single"]
        if do3:
            assert [row["pulse_type"] for row in read_pulses(session, 3)] == ["start", "stop"]
    finally:
        harp.close()
    assert wire.closed and not any(wire.levels.values())


def test_overlap_absolute_schedule_and_common_clock_with_live_piezo(tmp_path):
    harp, wire, session, t0 = open_harp(tmp_path)
    resets = wire.reset_count
    origin = time.perf_counter()
    try:
        harp.start_recording_outputs(recording_start_perf=origin)
        # Feed 1 kHz-equivalent timestamps while both schedulers run.
        wire.push(b"".join(timestamped_analog_event(100, round(i * 0.001 / 0.000032), (80, 7, 9)) for i in range(100)))
        wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "completed")
        harp.stop_recording_outputs(send_final=True)
        do2 = read_pulses(session, 2)
        do3 = read_pulses(session, 3)
        assert len(do2) == 1
        rise = float(do2[0]["rising_host_elapsed_s"])
        fall = float(do2[0]["falling_host_elapsed_s"])
        assert rise == pytest.approx(origin - t0 + 0.02, abs=0.05)
        assert fall - rise == pytest.approx(0.35, abs=0.05)
        periodic = [float(row["rising_host_elapsed_s"]) for row in do3 if row["pulse_type"] == "periodic"]
        assert len(periodic) >= 3
        for index, elapsed in enumerate(periodic, 1):
            assert elapsed == pytest.approx(origin - t0 + index * 0.1, abs=0.04)
        assert sum(rise < elapsed < fall for elapsed in periodic) >= 3
        for channel, rows in ((2, do2), (3, do3)):
            for row in rows:
                rising = float(row["rising_host_elapsed_s"])
                falling = float(row["falling_host_elapsed_s"])
                assert float(row["actual_width_ms"]) == pytest.approx((falling - rising) * 1000, abs=0.003)
                assert any(c == channel and high and abs(perf - t0 - rising) < 0.01 for c, high, perf in wire.edges)
        assert harp.diagnostics["piezo"]["sample_count"] == 100
        assert wire.reset_count == resets
    finally:
        harp.close()
    with session.piezo_trace_path().open() as fh:
        assert next(csv.reader(fh)) == ["harp_elapsed_s", "voltage_v"]


def test_manual_stop_lowers_syringe_before_finishing_active_marker(tmp_path):
    harp, wire, session, t0 = open_harp(
        tmp_path, do2_single_delay_s=0, do2_single_width_s=15,
        do3_pulse_width_ms=60, do3_interval_s=0.2,
    )
    try:
        origin = time.perf_counter()
        harp.start_recording_outputs(recording_start_perf=origin)
        wait_until(lambda: sum(c == 3 and high for c, high, _ in wire.edges) >= 2)
        assert wire.levels == {2: True, 3: True}
        stopping = time.perf_counter()
        harp.stop_recording_outputs(send_final=True)
        syringe = read_pulses(session, 2)[0]
        markers = read_pulses(session, 3)
        assert harp.diagnostics["do2"]["single_status"] == "truncated"
        assert float(syringe["falling_host_elapsed_s"]) + t0 - stopping < 0.05
        assert [row["pulse_type"] for row in markers] == ["start", "periodic", "stop"]
        assert float(markers[-1]["rising_host_elapsed_s"]) > float(markers[-2]["falling_host_elapsed_s"])
        assert float(markers[-2]["actual_width_ms"]) >= 59
        assert float(markers[-1]["actual_width_ms"]) >= 59
        assert float(syringe["falling_host_elapsed_s"]) < float(markers[-1]["rising_host_elapsed_s"])
    finally:
        harp.close()


def test_timed_final_window_keeps_syringe_until_endpoint(tmp_path):
    harp, wire, session, t0 = open_harp(
        tmp_path, do2_single_delay_s=0, do2_single_width_s=15,
        do3_pulse_width_ms=50, do3_interval_s=0.15,
    )
    origin = time.perf_counter()
    endpoint = origin + 0.52
    try:
        harp.start_recording_outputs(recording_start_perf=origin, automatic_stop_perf=endpoint)
        PulseOutput.wait_until(endpoint - 0.05)
        assert wire.levels[2]
        harp.stop_recording_outputs(send_final=True, automatic_stop_perf=endpoint)
        syringe = read_pulses(session, 2)[0]
        markers = read_pulses(session, 3)
        assert [row["pulse_type"] for row in markers] == ["start", "periodic", "periodic", "stop"]
        assert float(markers[-1]["rising_host_elapsed_s"]) + t0 == pytest.approx(endpoint - 0.05, abs=0.035)
        for row in (syringe, markers[-1]):
            assert float(row["falling_host_elapsed_s"]) + t0 == pytest.approx(endpoint, abs=0.035)
        assert float(syringe["falling_host_elapsed_s"]) > float(markers[-1]["rising_host_elapsed_s"])
        assert harp.diagnostics["do2"]["single_status"] == "truncated"
    finally:
        harp.close()


def test_zero_delay_syringe_not_postponed_by_initial_marker(tmp_path):
    harp, wire, session, t0 = open_harp(tmp_path, do2_single_delay_s=0, do3_pulse_width_ms=100, do3_interval_s=1)
    try:
        origin = time.perf_counter()
        harp.start_recording_outputs(recording_start_perf=origin)
        harp.stop_recording_outputs(send_final=True)
        rise = float(read_pulses(session, 2)[0]["rising_host_elapsed_s"]) + t0
        assert rise - origin < 0.08
    finally:
        harp.close()


@pytest.mark.parametrize("channel", [2, 3])
def test_runtime_output_failure_is_channel_local(tmp_path, channel):
    wire = WireSerial()
    harp, _, session, _ = open_harp(tmp_path, serial=wire, do2_single_delay_s=0.05)
    wire.fail_channel = channel
    wire.fail_after = 1 if channel == 3 else 0  # fail periodic, not start
    try:
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        wait_until(lambda: bool(harp.diagnostics[f"do{channel}"]["error"]))
        if channel == 3:
            wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "completed")
        else:
            wait_until(lambda: harp.diagnostics["do3"]["pulse_counts"]["periodic"] >= 2)
        assert not harp.diagnostics[f"do{5-channel}"]["error"]
        assert not wire.levels[channel]
        harp.stop_recording_outputs(send_final=True)
    finally:
        harp.close()
    assert not any(wire.levels.values())


@pytest.mark.parametrize("channel", [2, 3])
def test_csv_open_failure_rolls_back_before_camera_arm(tmp_path, monkeypatch, channel):
    wire = WireSerial()
    real_open = pathlib.Path.open

    def fail_selected(path, *args, **kwargs):
        if path.name == f"DO{channel}Pulses.csv":
            raise OSError("simulated pulse CSV failure")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", fail_selected)
    FakeCapture.instances.clear()
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=lambda *args, **kwargs: HarpCameraController(*args, **kwargs, serial_factory=lambda *a, **k: wire),
    )
    try:
        assert controller.start_recording(settings_for(tmp_path))
        wait_state(controller, ControllerState.IDLE)
        assert not any(capture.started for capture in FakeCapture.instances)
        assert wire.closed and not any(wire.levels.values())
        assert not any(frame[2] == Reg.START_CAMERAS for frame in wire.writes)
        summary = json.loads(next(tmp_path.rglob("recording_summary.json")).read_text())
        assert summary["result"] == "startup_failed"
    finally:
        assert controller.shutdown()


def test_initial_marker_failure_cancels_syringe_and_rolls_back(tmp_path):
    wire = WireSerial()
    wire.fail_channel = 3
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=lambda *args, **kwargs: HarpCameraController(*args, **kwargs, serial_factory=lambda *a, **k: wire),
    )
    try:
        assert controller.start_recording(settings_for(tmp_path, do2_single_delay_s=0))
        wait_state(controller, ControllerState.IDLE)
        assert wire.closed and not any(wire.levels.values())
        assert FakeCapture.instances[-1].stopped
        summary = json.loads(next(tmp_path.rglob("recording_summary.json")).read_text())
        assert summary["result"] == "startup_failed"
        assert "simulated write failure" in summary["do3"]["error"]
    finally:
        assert controller.shutdown()


def test_final_marker_failure_still_releases_both_outputs(tmp_path):
    harp, wire, session, _ = open_harp(tmp_path, do2_single_delay_s=0, do2_single_width_s=15)
    try:
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        wire.fail_channel = 3
        with pytest.raises(OSError, match="DO3"):
            harp.stop_recording_outputs(send_final=True)
        assert not any(wire.levels.values())
        assert harp.diagnostics["do3"]["pulse_counts"]["stop"] == 0
        assert harp.diagnostics["do2"]["single_status"] == "truncated"
    finally:
        harp.close()
    assert wire.closed


@pytest.mark.parametrize("channel", [2, 3])
def test_shared_preview_test_pulses_only_named_line_without_reset(tmp_path, channel):
    wire = WireSerial()
    harp = HarpCameraController("COM5", (), None, piezo=RecorderSettings().piezo,
                                serial_factory=lambda *a, **k: wire)
    harp.open(t0=time.perf_counter())
    try:
        resets = wire.reset_count
        wire.push(timestamped_analog_event(100, 0, (80, 0, 0)))
        result = harp.run_test_pulse(channel=channel, width_s=0.025, stop_event=threading.Event())
        wait_until(lambda: harp.piezo_snapshot()["sample_count"] == 1)
        assert result["completed"]
        assert [c for c, high, _ in wire.edges if high] == [channel]
        assert wire.reset_count == resets
        assert not harp.diagnostics["do2"]["enabled"]
        assert not harp.diagnostics["do3"]["enabled"]
    finally:
        harp.close()


@pytest.mark.parametrize("stop_kind", ["manual", "timed", "closure"])
@pytest.mark.parametrize("phase", ["waiting", "high", "completed"])
def test_syringe_stop_phases_and_repeated_sessions(tmp_path, stop_kind, phase):
    for run in range(2):
        harp, wire, session, _ = open_harp(
            tmp_path / str(run), do3_enabled=False,
            do2_single_delay_s=30 if phase == "waiting" else 0,
            do2_single_width_s=15 if phase == "high" else 0.01,
        )
        origin = time.perf_counter()
        endpoint = origin + 0.12 if stop_kind == "timed" else None
        try:
            harp.start_recording_outputs(recording_start_perf=origin, automatic_stop_perf=endpoint)
            if phase != "waiting":
                wait_until(lambda: harp.diagnostics["do2"]["single_status"] == phase)
            if stop_kind == "closure":
                harp.close()
            else:
                harp.stop_recording_outputs(send_final=True, automatic_stop_perf=endpoint)
            expected = {"waiting": "not_reached", "high": "truncated", "completed": "completed"}[phase]
            assert harp.diagnostics["do2"]["single_status"] == expected
            rows = read_pulses(session, 2)
            assert len(rows) == (0 if phase == "waiting" else 1)
            assert not (session.folder / "DO3Pulses.csv").exists()
            assert not any(wire.levels.values())
        finally:
            harp.close()


def test_tests_are_mutually_exclusive_and_forbidden_during_recording(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    class SlowTester:
        def __init__(self, port, *, channel):
            pass

        def run(self, *, width_s, stop_event):
            entered.set()
            release.wait(2)
            return {"completed": True, "actual_width_s": width_s}

    from .test_controller import FakeHarp
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp, pulse_test_factory=SlowTester)
    try:
        assert controller.test_do3_pulse("COM5", 0.1)
        assert entered.wait(1)
        assert not controller.test_do2_pulse("COM5", 0.1)
        assert not controller.start_recording(settings_for(tmp_path))
        release.set()
        wait_state(controller, ControllerState.IDLE)
        assert controller.start_recording(settings_for(tmp_path))
        wait_state(controller, ControllerState.RECORDING)
        assert not controller.test_do2_pulse("COM5", 0.1)
        assert not controller.test_do3_pulse("COM5", 0.1)
    finally:
        release.set()
        assert controller.shutdown()


def test_shutdown_requested_during_startup_cannot_rearm_syringe(tmp_path):
    harp, wire, session, _ = open_harp(tmp_path, do2_single_delay_s=0)
    try:
        harp.request_syringe_stop()
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        harp.stop_recording_outputs(send_final=True)
        assert not any(c == 2 and high for c, high, _ in wire.edges)
        assert read_pulses(session, 2) == []
        assert harp.diagnostics["do2"]["single_status"] == "not_reached"
    finally:
        harp.close()


@pytest.mark.parametrize("channel", [2, 3])
def test_falling_edge_failure_retries_low_and_keeps_other_channel_running(tmp_path, channel):
    harp, wire, session, _ = open_harp(tmp_path, do2_single_delay_s=0)
    try:
        if channel == 3:
            harp._outputs[3].hardware_pulse = False
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        wire.fail_channel = channel
        wire.fail_high = False
        wait_until(lambda: bool(harp.diagnostics[f"do{channel}"]["error"]))
        wait_until(lambda: not wire.levels[channel])
        assert not harp.diagnostics[f"do{5-channel}"]["error"]
        harp.stop_recording_outputs(send_final=True)
        assert read_pulses(session, channel)  # includes measured low retry
    finally:
        harp.close()


@pytest.mark.parametrize("channel", [2, 3])
def test_runtime_csv_failure_is_channel_local(tmp_path, channel):
    class FailedWriter:
        def writerow(self, row):
            raise OSError("simulated runtime pulse CSV failure")

    harp, wire, session, _ = open_harp(tmp_path, do2_single_width_s=0.05)
    try:
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        harp._outputs[channel]._writer = FailedWriter()
        wait_until(lambda: bool(harp.diagnostics[f"do{channel}"]["error"]))
        wait_until(lambda: not wire.levels[channel])
        if channel == 3:
            assert harp.diagnostics["do2"]["single_status"] == "completed"
        else:
            wait_until(lambda: harp.diagnostics["do3"]["pulse_counts"]["periodic"] >= 1)
        assert not harp.diagnostics[f"do{5-channel}"]["error"]
    finally:
        harp.close()


def test_real_schedulers_window_closure_and_camera_stop_exception_release_harp(tmp_path):
    wire = WireSerial()

    class StopFailureCapture(FakeCapture):
        def stop(self):
            super().stop()
            # Final alignment marker must already have fallen before acquisition.
            assert not any(wire.levels.values())
            assert sum(c == 3 and high for c, high, _ in wire.edges) >= 2
            raise RuntimeError("simulated camera cleanup failure")

    controller = RecordingController(
        camera_factory=StopFailureCapture,
        harp_factory=lambda *args, **kwargs: HarpCameraController(*args, **kwargs, serial_factory=lambda *a, **k: wire),
    )
    assert controller.start_recording(settings_for(tmp_path, do2_single_delay_s=0))
    wait_state(controller, ControllerState.RECORDING)
    assert wire.levels[2]
    assert controller.shutdown()
    assert wire.closed and not any(wire.levels.values())
    summary_path = next(tmp_path.rglob("recording_summary.json"))
    summary = json.loads(summary_path.read_text())
    assert summary["do2"]["single_status"] == "truncated"
    assert summary["do3"]["pulse_counts"]["stop"] == 1
    assert "camera cleanup failure" in summary["error"]


@pytest.mark.parametrize("channel", [2, 3])
def test_shared_test_cancel_while_high_preserves_preview_reader(tmp_path, channel):
    wire = WireSerial()
    harp = HarpCameraController("COM5", (), None, piezo=RecorderSettings().piezo,
                                serial_factory=lambda *a, **k: wire)
    harp.open(t0=time.perf_counter())
    stop = threading.Event()
    results = []
    worker = threading.Thread(target=lambda: results.append(harp.run_test_pulse(channel=channel, width_s=15, stop_event=stop)))
    try:
        resets = wire.reset_count
        worker.start()
        wait_until(lambda: wire.levels[channel])
        stopping = time.perf_counter()
        stop.set()
        worker.join(1)
        assert not worker.is_alive()
        assert time.perf_counter() - stopping < 0.1
        assert not results[0]["completed"]
        assert not wire.levels[channel]
        assert not wire.closed
        wire.push(timestamped_analog_event(100, 0, (80, 0, 0)))
        wait_until(lambda: harp.piezo_snapshot()["sample_count"] == 1)
        assert wire.reset_count == resets
    finally:
        stop.set()
        worker.join(1)
        harp.close()


def test_piezo_only_both_outputs_never_access_camera_registers(tmp_path):
    wire = WireSerial()
    base = RecorderSettings()
    settings = settings_for(tmp_path, cameras=tuple(dataclasses.replace(cam, enabled=False) for cam in base.cameras),
                            do2_single_delay_s=0, do2_single_width_s=0.01)
    FakeCapture.instances.clear()
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=lambda *args, **kwargs: HarpCameraController(*args, **kwargs, serial_factory=lambda *a, **k: wire),
    )
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING)
        assert controller.stop_recording()
        wait_state(controller, ControllerState.IDLE)
        assert not FakeCapture.instances
        forbidden = {Reg.START_CAMERAS, Reg.STOP_CAMERAS, Reg.CAMERA0_FREQUENCY, Reg.CAMERA1_FREQUENCY}
        assert not any(frame[2] in forbidden for frame in wire.writes)
        assert {c for c, high, _ in wire.edges if high} == {2, 3}
    finally:
        assert controller.shutdown()


class DroppedClearSerial(WireSerial):
    """Driver reports success but the board never applies the first DO2 clear."""

    def __init__(self, *, forever=False):
        super().__init__()
        self.forever = forever
        self.dropped = 0
        self.drop_perf = None

    def write(self, data):
        if (data[2] == Reg.OUTPUT_CLEAR and data[5:7] == b"\x00\x10"
                and self.levels[2] and (self.forever or self.dropped == 0)):
            self.writes.append(bytes(data))
            self.dropped += 1
            self.drop_perf = time.perf_counter()
            return len(data)  # no board reply and no electrical transition
        return super().write(data)


def test_lost_do2_clear_is_retried_without_postponing_do3(tmp_path):
    wire = DroppedClearSerial()
    harp, _, session, t0 = open_harp(
        tmp_path, serial=wire, do2_single_delay_s=0.1,
        do2_single_width_s=0.1005, do3_interval_s=0.1,
    )
    try:
        origin = time.perf_counter()
        harp.start_recording_outputs(recording_start_perf=origin)
        wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "completed")
        assert wire.dropped == 1
        assert not wire.levels[2]
        assert harp.diagnostics["do2"]["clear_confirmation"]["retries"] == 1
        assert harp.diagnostics["do2"]["clear_confirmation"]["confirmed"] >= 1
        do2 = read_pulses(session, 2)[0]
        # Log the successful retry's time, not the lost falling command.
        assert float(do2["falling_host_elapsed_s"]) + t0 >= wire.drop_perf + 0.045
        assert float(do2["actual_width_ms"]) >= 145
        markers = read_pulses(session, 3)
        assert len(markers) >= 3
        assert float(markers[2]["rising_host_elapsed_s"]) + t0 == pytest.approx(origin + 0.2, abs=0.035)
        assert float(markers[2]["rising_host_elapsed_s"]) < float(do2["falling_host_elapsed_s"])
        harp.stop_recording_outputs(send_final=True)
    finally:
        harp.close()


def test_missing_clear_confirmation_is_error_not_completed_and_do3_continues(tmp_path):
    wire = DroppedClearSerial(forever=True)
    harp, _, session, _ = open_harp(tmp_path, serial=wire, do2_single_delay_s=0, do2_single_width_s=0.0205)
    try:
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "error")
        assert "LOW was not confirmed" in harp.diagnostics["do2"]["error"]
        assert read_pulses(session, 2) == []  # cannot claim a falling edge
        wait_until(lambda: harp.diagnostics["do3"]["pulse_counts"]["periodic"] >= 3)
        assert not harp.diagnostics["do3"]["error"]
    finally:
        wire.forever = False  # reconnect hardware so cleanup can establish low
        harp.close()
    assert not any(wire.levels.values())


def test_final_do3_marker_does_not_join_a_slow_do2_clear(tmp_path):
    wire = DroppedClearSerial()
    harp, _, session, t0 = open_harp(tmp_path, serial=wire, do2_single_delay_s=0, do2_single_width_s=15)
    harp._output_reply_timeout_s = 0.2
    try:
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        stop_perf = time.perf_counter()
        harp.stop_recording_outputs(send_final=True)
        stop_marker = read_pulses(session, 3)[-1]
        syringe = read_pulses(session, 2)[0]
        assert stop_marker["pulse_type"] == "stop"
        assert float(stop_marker["rising_host_elapsed_s"]) + t0 - stop_perf < 0.08
        assert float(stop_marker["falling_host_elapsed_s"]) < float(syringe["falling_host_elapsed_s"])
    finally:
        harp.close()


def test_timestamped_error_reply_is_not_mistaken_for_clear_success(tmp_path):
    from two_camera.harp import MSG_ERROR_FLAG, MSG_WRITE, PayloadType

    class RejectOnceSerial(WireSerial):
        rejected = False

        def write(self, data):
            if (data[2] == Reg.OUTPUT_CLEAR and data[5:7] == b"\x00\x10"
                    and self.levels[2] and not self.rejected):
                self.rejected = True
                # Timestamped WRITE error, split/corrupt-prefix recovery tested
                # through the same camera/Piezo serial reader.
                body = bytes([MSG_WRITE | MSG_ERROR_FLAG, 12, Reg.OUTPUT_CLEAR, 255,
                              int(PayloadType.U16) | 0x10]) + b"\x64\0\0\0\0\0\x00\x10"
                self.push(b"\xfe" + body + bytes([sum(body) & 255]))
                return len(data)
            return super().write(data)

    wire = RejectOnceSerial()
    harp, _, _, _ = open_harp(tmp_path, serial=wire, do2_single_delay_s=0, do2_single_width_s=0.0105)
    try:
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "completed")
        assert wire.rejected and not wire.levels[2]
        assert harp.diagnostics["do2"]["clear_confirmation"]["retries"] == 1
    finally:
        harp.close()


class DroppedSetSerial(WireSerial):
    """A successful host write can still be lost before the board raises DO2."""

    def __init__(self, channel=2, *, forever=False, wrong_reply=False):
        super().__init__()
        self.channel = channel
        self.forever = forever
        self.wrong_reply = wrong_reply
        self.dropped = 0
        self.dropped_event = threading.Event()
        self.set_attempts = []

    def write(self, data):
        mask = int.from_bytes(data[5:7], "little")
        target = 0x1000 if self.channel == 2 else 0x2000
        if data[2] == Reg.OUTPUT_SET and mask == target:
            self.set_attempts.append(time.perf_counter())
            if self.forever or self.dropped == 0:
                self.writes.append(bytes(data))
                self.dropped += 1
                self.dropped_event.set()
                if self.wrong_reply:
                    # Neither a different channel nor a CLEAR may acknowledge
                    # the missing SET. Both share the same incoming stream.
                    self.push(HarpCameraController._output_frame(5 - self.channel, active=True))
                    self.push(HarpCameraController._output_frame(self.channel, active=False))
                return len(data)
        return super().write(data)


@pytest.mark.parametrize("wrong_reply", [False, True])
def test_lost_syringe_rising_edge_is_confirmed_and_retried(tmp_path, wrong_reply):
    wire = DroppedSetSerial(wrong_reply=wrong_reply)
    harp, _, session, t0 = open_harp(
        tmp_path, serial=wire, do2_single_delay_s=0.1,
        do2_single_width_s=0.2,
    )
    try:
        origin = time.perf_counter()
        harp.start_recording_outputs(recording_start_perf=origin)
        wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "completed")
        assert wire.dropped == 1 and len(wire.set_attempts) == 2
        syringe = read_pulses(session, 2)[0]
        rising = float(syringe["rising_host_elapsed_s"]) + t0
        assert rising == pytest.approx(wire.set_attempts[-1], abs=0.01)
        assert float(syringe["actual_width_ms"]) == pytest.approx(200, abs=20)
        assert [high for c, high, _ in wire.edges if c == 2].count(True) == 1
        assert not wire.levels[2]
        stats = harp.diagnostics["do2"]["set_confirmation"]
        assert stats == {"confirmed": 1, "retries": 1, "unconfirmed": 0}
        markers = read_pulses(session, 3)
        assert len(markers) >= 4
        assert float(markers[1]["rising_host_elapsed_s"]) + t0 == pytest.approx(origin + 0.1, abs=0.035)
        assert float(markers[1]["rising_host_elapsed_s"]) < float(syringe["rising_host_elapsed_s"])
    finally:
        harp.close()


def test_missing_syringe_high_is_an_error_not_a_logged_pulse(tmp_path):
    wire = DroppedSetSerial(forever=True)
    harp, _, session, _ = open_harp(tmp_path, serial=wire, do2_single_delay_s=0)
    try:
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "error")
        assert wire.dropped == 3
        assert read_pulses(session, 2) == []
        assert not wire.levels[2]
        assert "HIGH was not confirmed" in harp.diagnostics["do2"]["error"]
        assert harp.diagnostics["do2"]["set_confirmation"]["unconfirmed"] == 1
        wait_until(lambda: harp.diagnostics["do3"]["pulse_counts"]["periodic"] >= 2)
        assert not harp.diagnostics["do3"]["error"]
    finally:
        harp.close()


def test_missing_initial_marker_high_rolls_back_startup(tmp_path):
    wire = DroppedSetSerial(channel=3, forever=True)
    harp, _, _, _ = open_harp(tmp_path, serial=wire, do2_single_delay_s=0)
    try:
        with pytest.raises(OSError, match="DO3 HIGH was not confirmed"):
            harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        assert not any(wire.levels.values())
        assert harp.diagnostics["do3"]["pulse_counts"]["start"] == 0
    finally:
        harp.close()


def test_manual_stop_does_not_retry_unconfirmed_high_after_cancellation(tmp_path):
    wire = DroppedSetSerial(forever=True)
    harp, _, session, _ = open_harp(tmp_path, serial=wire, do2_single_delay_s=0.15)
    try:
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        assert wire.dropped_event.wait(1)
        harp.request_syringe_stop()
        harp.stop_recording_outputs(send_final=True)
        assert len(wire.set_attempts) == 1
        assert read_pulses(session, 2) == []
        assert not wire.levels[2]
        assert read_pulses(session, 3)[-1]["pulse_type"] == "stop"
    finally:
        harp.close()


def test_timed_endpoint_prevents_late_high_retry(tmp_path):
    wire = DroppedSetSerial(forever=True)
    harp, _, session, _ = open_harp(tmp_path, serial=wire, do2_single_delay_s=0.12,
                                     do3_enabled=False)
    try:
        origin = time.perf_counter()
        harp.start_recording_outputs(recording_start_perf=origin, automatic_stop_perf=origin + 0.15)
        wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "error")
        assert len(wire.set_attempts) == 1
        assert read_pulses(session, 2) == []
        assert not wire.levels[2]
    finally:
        harp.close()


def test_command_spacing_prevents_colliding_edges_with_heartbeat_and_piezo(tmp_path):
    class BusyBoardSerial(WireSerial):
        def __init__(self):
            super().__init__()
            self.command_times = []
            self.lost = 0

        def write(self, data):
            now = time.perf_counter()
            too_soon = bool(self.command_times) and now - self.command_times[-1] < 0.001
            self.command_times.append(now)
            if too_soon:
                self.writes.append(bytes(data))
                self.lost += 1
                return len(data)
            return super().write(data)

    wire = BusyBoardSerial()
    harp, _, session, t0 = open_harp(tmp_path, serial=wire, do2_single_delay_s=0.1,
                                     do2_single_width_s=0.2)
    harp._heartbeat_interval_s = 0.025
    resets = wire.reset_count
    try:
        origin = time.perf_counter()
        harp.start_recording_outputs(recording_start_perf=origin)
        wire.push(b"".join(timestamped_analog_event(100, round(i * 0.001 / 0.000032), (80, 7, 9)) for i in range(100)))
        wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "completed")
        assert wire.lost == 0
        assert min(b - a for a, b in zip(wire.command_times, wire.command_times[1:])) >= 0.0018
        assert harp.diagnostics["do2"]["set_confirmation"]["confirmed"] == 1
        assert harp.diagnostics["do2"]["set_confirmation"]["retries"] == 0
        assert harp.diagnostics["piezo"]["sample_count"] == 100
        assert wire.reset_count == resets
        periodic = [row for row in read_pulses(session, 3) if row["pulse_type"] == "periodic"]
        assert len(periodic) >= 2
        for index, row in enumerate(periodic, 1):
            assert float(row["rising_host_elapsed_s"]) + t0 == pytest.approx(origin + 0.1 * index, abs=0.035)
    finally:
        harp.close()


def test_do3_1hz_hardware_pwm_default_and_no_stop_marker(tmp_path):
    """Default 1 Hz / 100 ms DO3 alignment runs on Hardware PWM and omits out-of-phase stop marker."""
    wire = WireSerial()
    orig_mask = 0x1018
    wire.pulse_mask = orig_mask
    wire.registers[int(Reg.OUTPUT_PULSE_ENABLE)] = orig_mask
    wire.registers[int(Reg.PWM_FREQUENCY_DO3)] = 1000
    wire.registers[int(Reg.PWM_DUTY_CYCLE_DO3)] = 50
    base = RecorderSettings()
    assert base.do3_interval_s == pytest.approx(1.0)
    assert base.do3_pulse_width_ms == 100
    assert base.do3_hardware_pwm is True
    assert do3_pwm_params(base.do3_interval_s, base.do3_pulse_width_ms) == (1, 10)

    harp, _, session, _ = open_harp(
        tmp_path,
        serial=wire,
        do2_enabled=False,
        do3_enabled=True,
        do3_interval_s=0.1,
        do3_pulse_width_ms=10,
        do3_hardware_pwm=True,
    )
    try:
        origin = time.perf_counter()
        harp.start_recording_outputs(recording_start_perf=origin)
        assert wire.registers[int(Reg.PWM_FREQUENCY_DO3)] == 10
        assert wire.registers[int(Reg.PWM_DUTY_CYCLE_DO3)] == 10
        assert (wire.pulse_mask & 0x2000) == 0  # DO3 single-pulse bit cleared during PWM.
        assert any(f[2] == Reg.PWM_START and (f[5] & 0x08) for f in wire.writes)
        time.sleep(0.18)
        harp.stop_recording_outputs(send_final=True)
        assert any(f[2] == Reg.PWM_STOP and (f[5] & 0x08) for f in wire.writes)
    finally:
        harp.close()

    markers = read_pulses(session, 3)
    assert markers[0]["pulse_type"] == "start"
    assert all(row["pulse_type"] != "stop" for row in markers)
    assert harp.diagnostics["do3"]["timing_mode"] == "hardware_pwm"
    assert wire.pulse_mask == orig_mask
    assert wire.registers[int(Reg.PWM_FREQUENCY_DO3)] == 1000
    assert wire.registers[int(Reg.PWM_DUTY_CYCLE_DO3)] == 50


def test_do3_non_pwm_interval_falls_back_to_pc_intervals_with_mcu_pulse_width(tmp_path):
    """Intervals outside 1-500 Hz (e.g. 10 s) fall back to PC intervals with MCU PULSE_DO3 width."""
    base = RecorderSettings(do3_interval_s=10.0, do3_pulse_width_ms=100, do3_hardware_pwm=True)
    assert do3_pwm_params(base.do3_interval_s, base.do3_pulse_width_ms) is None
    assert hw_pulse_width_ms(3.0) == 3000
    assert hw_pulse_width_ms(70.0) is None

    wire = WireSerial()
    harp, _, session, _ = open_harp(
        tmp_path,
        serial=wire,
        do2_single_delay_s=0.05,
        do2_single_width_s=0.04,  # 40 ms MCU width independent of preceding delay
        do3_interval_s=10.0,
        do3_pulse_width_ms=20,
        do3_hardware_pwm=True,
    )
    try:
        origin = time.perf_counter()
        harp.start_recording_outputs(recording_start_perf=origin)
        wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "completed")
        harp.stop_recording_outputs(send_final=True)
    finally:
        harp.close()

    assert not any(f[2] in (Reg.PWM_START, Reg.PWM_STOP) for f in wire.writes)
    assert any(f[2] == Reg.PULSE_DO2 and int.from_bytes(f[5:7], "little") == 40 for f in wire.writes)
    assert harp.diagnostics["do2"]["timing_mode"] == "hardware_pulse"
    assert harp.diagnostics["do3"]["timing_mode"] == "hardware_pulse"
    markers = read_pulses(session, 3)
    assert markers[0]["pulse_type"] == "start" and markers[-1]["pulse_type"] == "stop"


def test_do3_hardware_pwm_finish_batches_large_cycle_log_fast(tmp_path):
    """Logging 10,000+ DO3 Hardware PWM cycles on Stop runs via single batched writerows/flush."""
    from two_camera.outputs import PulseOutput

    out = PulseOutput(
        3,
        lambda ch, active: time.perf_counter(),
        enabled=True,
        width_s=0.1,
        interval_s=1.0,
        marker_mode=True,
        hardware_pwm=True,
    )
    csv_path = tmp_path / "DO3Pulses.csv"
    t0 = time.perf_counter()
    out.open_log(csv_path, t0=t0)
    try:
        # Simulate a 3-hour (10,800 s) 1 Hz PWM run
        start_perf = t0 + 1.0
        out._pwm_active = True
        out._pwm_start_perf = start_perf
        out._log_pulse("start", start_perf, start_perf + 0.1)
        out._state = "running"
        t_begin = time.perf_counter()
        out._log_pwm_periodic_cycles(start_perf, start_perf + 10_800.05, period_s=1.0)
        elapsed_log_s = time.perf_counter() - t_begin
        assert elapsed_log_s < 0.5
    finally:
        out.close()

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    # 1 start row + 10,800 periodic rows (cycles 1..10,800)
    assert len(rows) == 10_801
    assert rows[0]["pulse_type"] == "start"
    assert rows[1]["pulse_type"] == "periodic"
    assert rows[-1]["pulse_type"] == "periodic"
    assert out.diagnostics["pulse_total"] == 10_801
    assert out.diagnostics["pulse_counts"] == {"start": 1, "periodic": 10_800, "stop": 0}


def test_started_pulses_increments_immediately_on_rising_edge(tmp_path):
    """started_pulses increments on rising edge before pulse_total increments on falling edge."""
    wire = WireSerial()
    harp, _, session, _ = open_harp(
        tmp_path,
        serial=wire,
        do2_enabled=True,
        do3_enabled=False,
        do2_single_delay_s=0.0,
        do2_single_width_s=0.25,
    )
    try:
        harp.start_recording_outputs(recording_start_perf=time.perf_counter())
        wait_until(lambda: harp.diagnostics["do2"]["state"] == "high")
        during = harp.diagnostics["do2"]
        assert during["started_pulses"] == 1
        assert during["pulse_total"] == 0
        wait_until(lambda: harp.diagnostics["do2"]["single_status"] == "completed")
        after = harp.diagnostics["do2"]
        assert after["started_pulses"] == 1
        assert after["pulse_total"] == 1
    finally:
        harp.close()


