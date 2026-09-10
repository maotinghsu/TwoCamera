from __future__ import annotations

import dataclasses
import csv
import json
import time

import pytest

from two_camera.controller import ControllerState, RecordingController
from two_camera.harp import HarpCameraController, Reg
from two_camera.session import RecordingSession
from two_camera.settings import RecorderSettings

from .test_harp import FakeSerial


lifecycle_calls = []


class FakeCapture:
    instances = []

    def __init__(self, specs, **kwargs):
        self.specs = specs
        self.save_video = kwargs["save_video"]
        self.started = False
        self.stopped = False
        FakeCapture.instances.append(self)

    def start_preview(self):
        self.started = True

    def start(self, session, *, t0, triggered):
        assert triggered
        self.started = True
        lifecycle_calls.append("capture_start")

    def stop(self):
        self.stopped = True
        lifecycle_calls.append("capture_stop")

    def preview_snapshot(self):
        return {}

    def summary(self):
        return {
            spec.channel: {
                "captured": 10,
                "saved": 10 if self.save_video else 0,
                "dropped": 0,
            }
            for spec in self.specs
        }


class FakeHarp:
    instances = []

    def __init__(
        self,
        port,
        channels,
        session,
        *,
        piezo=None,
        camera_events=True,
    ):
        self.port = port
        self.channels = set(channels)
        self.session = session
        self.piezo = piezo
        self.camera_events = camera_events
        self.calls = []
        self.parser_errors = 0
        self.reader_error = ""
        self.pulse_counts = {channel: 10 for channel in channels}
        self.settings = session.settings if session else RecorderSettings()
        self.do3_counts = {"start": 0, "periodic": 0, "stop": 0}
        self.do3_error = ""
        self.do2_single_status = "not_reached"
        FakeHarp.instances.append(self)

    def open(self, *, t0):
        self.calls.append("open")

    def stop_all_outputs(self):
        self.calls.append("stop")

    def set_frequencies(self, rates):
        self.calls.append(("set", dict(rates)))

    def start_selected_outputs(self):
        self.calls.append("start")
        lifecycle_calls.append("camera_outputs_start")

    def start_recording_outputs(self, **kwargs):
        self.calls.append(("outputs_start", dict(kwargs)))
        if self.settings.do3_enabled:
            self.do3_counts["start"] += 1
        if self.settings.do2_enabled:
            self.do2_single_status = "waiting"
        lifecycle_calls.append("outputs_start")

    def request_syringe_stop(self):
        self.do2_single_status = "not_reached"

    def stop_recording_outputs(self, *, send_final, automatic_stop_perf=None):
        self.calls.append(("outputs_stop", send_final))
        if automatic_stop_perf is not None:
            time.sleep(max(0, automatic_stop_perf - time.perf_counter()))
        if send_final and self.settings.do3_enabled:
            self.do3_counts["stop"] += 1
            lifecycle_calls.append("outputs_stop")
        self.do2_single_status = "not_reached"

    def close(self):
        self.calls.append("close")

    def piezo_snapshot(self):
        return {
            "enabled": bool(self.piezo and self.piezo.enabled),
            "sample_count": 0,
            "effective_rate_hz": 0.0,
            "last_voltage_v": None,
            "times": (),
            "volts": (),
            "error": "",
        }

    def run_test_pulse(self, *, channel, width_s, stop_event):
        self.calls.append(("test", channel, width_s))
        return {
            "requested_width_s": width_s,
            "actual_width_s": width_s,
            "completed": not stop_event.is_set(),
            "cancelled_before_start": stop_event.is_set(),
        }

    @property
    def diagnostics(self):
        return {
            "pulse_counts": dict(self.pulse_counts),
            "parsed_frames": 20,
            "parsed_addresses": {},
            "parser_errors": self.parser_errors,
            "reader_error": self.reader_error,
            "do2": {
                "enabled": self.settings.do2_enabled,
                "single_status": self.do2_single_status,
                "pulse_counts": {"single": 0}, "pulse_total": 0, "error": "",
            },
            "do3": {
                "enabled": self.settings.do3_enabled,
                "pulse_counts": dict(self.do3_counts),
                "pulse_total": sum(self.do3_counts.values()),
                "error": self.do3_error,
            },
            "piezo": {
                "enabled": bool(self.piezo and self.piezo.enabled),
                "sample_count": 0,
                "effective_rate_hz": 0.0,
                "first_elapsed_s": None,
                "last_elapsed_s": None,
                "minimum_v": None,
                "maximum_v": None,
                "gap_count_over_2ms": 0,
                "maximum_gap_ms": 0.0,
                "error": "",
            },
        }


class FakePulseTester:
    instances = []

    def __init__(self, port, *, channel=2):
        self.channel = channel
        self.port = port
        self.width_s = None
        FakePulseTester.instances.append(self)

    def run(self, *, width_s, stop_event):
        self.width_s = width_s
        assert not stop_event.is_set()
        return {
            "requested_width_s": width_s,
            "actual_width_s": width_s,
            "completed": True,
            "cancelled_before_start": False,
        }


def wait_state(controller, state, timeout=3.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if controller.state == state:
            return
        time.sleep(0.01)
    raise AssertionError(
        f"controller remained {controller.state}, expected {state}"
    )


def make_settings(tmp_path, duration=0):
    return dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path),
        subject_id="test",
        session_name="controller",
        duration_s=duration,
    )


def test_do2_test_pulse_runs_without_starting_camera_or_recording(tmp_path):
    FakeCapture.instances.clear()
    FakeHarp.instances.clear()
    FakePulseTester.instances.clear()
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
        pulse_test_factory=FakePulseTester,
        session_factory=RecordingSession,
    )

    assert controller.test_do2_pulse("COM5", 0.25)
    wait_state(controller, ControllerState.IDLE)

    tester = FakePulseTester.instances[-1]
    assert tester.port == "COM5"
    assert tester.width_s == 0.25
    assert FakeCapture.instances == []
    assert FakeHarp.instances == []
    assert controller.shutdown()


def test_preview_source_combinations_and_shared_do2_test(tmp_path):
    base = make_settings(tmp_path)
    no_cameras = tuple(
        dataclasses.replace(camera, enabled=False)
        for camera in base.cameras
    )

    FakeCapture.instances.clear()
    FakeHarp.instances.clear()
    FakePulseTester.instances.clear()
    piezo_only = dataclasses.replace(base, cameras=no_cameras)
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
        pulse_test_factory=FakePulseTester,
    )
    assert controller.start_preview(piezo_only)
    wait_state(controller, ControllerState.PREVIEWING)
    assert FakeCapture.instances == []
    harp = FakeHarp.instances[-1]
    assert harp.camera_events is False
    assert harp.piezo.enabled is True

    assert controller.test_do2_pulse("COM5", 0.01)
    wait_state(controller, ControllerState.PREVIEWING)
    assert ("test", 2, 0.01) in harp.calls
    assert FakePulseTester.instances == []
    assert controller.stop_preview()
    wait_state(controller, ControllerState.IDLE)
    assert controller.shutdown()

    FakeCapture.instances.clear()
    FakeHarp.instances.clear()
    camera_only = dataclasses.replace(
        base,
        piezo=dataclasses.replace(base.piezo, enabled=False),
    )
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
    )
    assert controller.start_preview(camera_only)
    wait_state(controller, ControllerState.PREVIEWING)
    assert len(FakeCapture.instances) == 1
    assert FakeHarp.instances == []
    assert controller.shutdown()


def test_piezo_only_recording_skips_camera_capture_and_trigger_calls(tmp_path):
    base = make_settings(tmp_path)
    settings = dataclasses.replace(
        base,
        cameras=tuple(
            dataclasses.replace(camera, enabled=False)
            for camera in base.cameras
        ),
    )
    FakeCapture.instances.clear()
    FakeHarp.instances.clear()
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
        session_factory=RecordingSession,
    )

    assert controller.start_recording(settings)
    wait_state(controller, ControllerState.RECORDING)
    harp = FakeHarp.instances[-1]
    assert FakeCapture.instances == []
    assert harp.channels == set()
    assert harp.camera_events is False
    assert not any(
        call == "stop"
        or call == "start"
        or (isinstance(call, tuple) and call[0] == "set")
        for call in harp.calls
    )
    assert controller.stop_recording()
    wait_state(controller, ControllerState.IDLE)
    assert controller.shutdown()

    summary_path = next(tmp_path.rglob("recording_summary.json"))
    summary = json.loads(summary_path.read_text())
    assert summary["cameras"] == {}
    assert summary["piezo"]["selected"] is True


def test_mixed_preview_keeps_cameras_when_piezo_open_fails(tmp_path):
    class PreviewFailHarp(FakeHarp):
        def open(self, *, t0):
            raise RuntimeError("piezo port unavailable")

    FakeCapture.instances.clear()
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=PreviewFailHarp,
    )
    assert controller.start_preview(make_settings(tmp_path))
    wait_state(controller, ControllerState.PREVIEWING)
    assert FakeCapture.instances[-1].started
    assert controller.piezo_snapshot()["enabled"] is False
    assert controller.shutdown()


def test_piezo_only_preview_failure_returns_idle(tmp_path):
    class PreviewFailHarp(FakeHarp):
        def open(self, *, t0):
            raise RuntimeError("piezo port unavailable")

    base = make_settings(tmp_path)
    settings = dataclasses.replace(
        base,
        cameras=tuple(
            dataclasses.replace(camera, enabled=False)
            for camera in base.cameras
        ),
    )
    FakeCapture.instances.clear()
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=PreviewFailHarp,
    )
    assert controller.start_preview(settings)
    wait_state(controller, ControllerState.IDLE)
    assert FakeCapture.instances == []
    assert controller.shutdown()


def test_preview_to_recording_to_stop_is_serialized(tmp_path):
    FakeCapture.instances.clear()
    FakeHarp.instances.clear()
    lifecycle_calls.clear()
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
        session_factory=RecordingSession,
    )
    settings = make_settings(tmp_path)
    assert controller.start_preview(settings)
    wait_state(controller, ControllerState.PREVIEWING)
    preview = FakeCapture.instances[-1]
    assert preview.started

    assert controller.start_recording(settings)
    wait_state(controller, ControllerState.RECORDING)
    assert preview.stopped
    harp = FakeHarp.instances[-1]
    assert harp.calls[:4] == [
        "open",
        "stop",
        ("set", {0: 200, 1: 60}),
        "start",
    ]
    assert harp.calls[4][0] == "outputs_start"
    assert lifecycle_calls.index("capture_start") < lifecycle_calls.index(
        "camera_outputs_start"
    )
    assert lifecycle_calls.index("camera_outputs_start") < lifecycle_calls.index(
        "outputs_start"
    )

    assert controller.stop_recording()
    wait_state(controller, ControllerState.IDLE)
    assert harp.calls[-3:] == [("outputs_stop", True), "stop", "close"]
    assert max(
        index
        for index, value in enumerate(lifecycle_calls)
        if value == "outputs_stop"
    ) < max(
        index
        for index, value in enumerate(lifecycle_calls)
        if value == "capture_stop"
    )
    assert controller.shutdown()


def test_optional_duration_stops_recording_automatically(tmp_path):
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
        session_factory=RecordingSession,
    )
    settings = make_settings(tmp_path, duration=1)
    started = time.perf_counter()
    assert controller.start_recording(settings)
    wait_state(controller, ControllerState.RECORDING)
    wait_state(controller, ControllerState.IDLE, timeout=3.0)
    assert time.perf_counter() - started >= 0.95
    assert FakeHarp.instances[-1].do3_counts["stop"] == 1
    assert controller.shutdown()


def test_syringe_only_uses_delay_width_without_markers(tmp_path):
    settings = dataclasses.replace(
        make_settings(tmp_path, duration=1),
        do2_enabled=True, do3_enabled=False,
    )
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp)
    assert controller.start_recording(settings)
    wait_state(controller, ControllerState.RECORDING)
    harp = FakeHarp.instances[-1]
    assert harp.settings.do2_single_delay_s == 30
    assert harp.settings.do2_single_width_s == 15
    started = time.perf_counter()
    wait_state(controller, ControllerState.IDLE)
    assert time.perf_counter() - started >= 0.9
    assert harp.do3_counts == {"start": 0, "periodic": 0, "stop": 0}
    summary = json.loads(next(tmp_path.rglob("recording_summary.json")).read_text())
    assert summary["do2"]["single_status"] == "not_reached"
    assert summary["do3"]["enabled"] is False
    assert controller.shutdown()


def test_single_pulse_is_truncated_at_automatic_stop(tmp_path):
    serial_port = FakeSerial()

    def harp_factory(port, channels, session):
        return HarpCameraController(
            port,
            channels,
            session,
            serial_factory=lambda *args, **kwargs: serial_port,
        )

    settings = dataclasses.replace(
        make_settings(tmp_path, duration=1),
        do2_enabled=True,
        do2_single_delay_s=0.1,
        do2_single_width_s=2.0,
    )
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=harp_factory,
        session_factory=RecordingSession,
    )
    assert controller.start_recording(settings)
    wait_state(controller, ControllerState.RECORDING)
    deadline = time.perf_counter() + 2.0
    while time.perf_counter() < deadline:
        if controller.harp_snapshot().get("do2", {}).get("single_status") == "high":
            break
        time.sleep(0.01)
    else:
        raise AssertionError("single DO2 pulse never went high")

    wait_state(controller, ControllerState.IDLE, timeout=3.0)
    summary_path = next(tmp_path.rglob("recording_summary.json"))
    summary = json.loads(summary_path.read_text())
    with (summary_path.parent / "DO2Pulses.csv").open(newline="") as fh:
        rows = list(csv.DictReader(fh))

    assert summary["do2"]["single_status"] == "truncated"
    assert summary["do2"]["pulse_counts"]["single"] == 1
    assert [row["pulse_type"] for row in rows] == ["single"]
    actual_width_ms = float(rows[0]["actual_width_ms"])
    assert 700.0 <= actual_width_ms < 1_200.0
    assert controller.shutdown()


def test_delayed_single_write_failure_does_not_stop_video(tmp_path):
    class FailOnSetSerial(FakeSerial):
        def write(self, data):
            frame = bytes(data)
            if frame[2] == int(Reg.OUTPUT_SET) and frame[5:7] == b"\x00\x10":
                raise RuntimeError("delayed DO2 write failed")
            return super().write(frame)

    serial_port = FailOnSetSerial()

    def harp_factory(port, channels, session):
        return HarpCameraController(
            port,
            channels,
            session,
            serial_factory=lambda *args, **kwargs: serial_port,
        )

    settings = dataclasses.replace(
        make_settings(tmp_path),
        do2_enabled=True,
        do2_single_delay_s=0.0,
        do2_single_width_s=0.1,
    )
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=harp_factory,
        session_factory=RecordingSession,
    )
    assert controller.start_recording(settings)
    wait_state(controller, ControllerState.RECORDING)
    deadline = time.perf_counter() + 2.0
    while time.perf_counter() < deadline:
        snapshot = controller.harp_snapshot()
        if snapshot.get("do2", {}).get("single_status") == "error":
            break
        time.sleep(0.01)
    else:
        raise AssertionError("delayed DO2 failure was not reported")

    assert controller.state == ControllerState.RECORDING
    assert "delayed DO2 write failed" in snapshot["do2"]["error"]
    assert controller.stop_recording()
    wait_state(controller, ControllerState.IDLE)
    summary_path = next(tmp_path.rglob("recording_summary.json"))
    summary = json.loads(summary_path.read_text())
    assert summary["do2"]["single_status"] == "error"
    assert "delayed DO2 write failed" in summary["do2"]["error"]
    assert controller.shutdown()


class InitialMarkerFailHarp(FakeHarp):
    def start_recording_outputs(self, **kwargs):
        self.calls.append(("outputs_start", dict(kwargs)))
        raise RuntimeError("initial DO3 marker failed")


class FinalMarkerFailHarp(FakeHarp):
    def stop_recording_outputs(self, *, send_final, automatic_stop_perf=None):
        self.calls.append(("outputs_stop", send_final))
        self.do3_error = "final DO3 marker failed"
        raise RuntimeError(self.do3_error)


def test_initial_do3_failure_rolls_back_recording_start(tmp_path):
    FakeCapture.instances.clear()
    FakeHarp.instances.clear()
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=InitialMarkerFailHarp,
        session_factory=RecordingSession,
    )
    assert controller.start_recording(make_settings(tmp_path))
    wait_state(controller, ControllerState.IDLE)

    capture = FakeCapture.instances[-1]
    harp = FakeHarp.instances[-1]
    assert capture.stopped
    assert harp.calls[-2:] == ["stop", "close"]
    summaries = list(tmp_path.rglob("recording_summary.json"))
    assert len(summaries) == 1
    summary = json.loads(summaries[0].read_text())
    assert summary["result"] == "startup_failed"
    assert "initial DO3 marker failed" in summary["error"]
    assert controller.shutdown()


def test_final_do3_failure_is_reported_but_hardware_is_released(tmp_path):
    FakeCapture.instances.clear()
    FakeHarp.instances.clear()
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FinalMarkerFailHarp,
        session_factory=RecordingSession,
    )
    assert controller.start_recording(make_settings(tmp_path))
    wait_state(controller, ControllerState.RECORDING)
    assert controller.stop_recording()
    wait_state(controller, ControllerState.IDLE)

    capture = FakeCapture.instances[-1]
    harp = FakeHarp.instances[-1]
    assert capture.stopped
    assert harp.calls[-2:] == ["stop", "close"]
    summaries = list(tmp_path.rglob("recording_summary.json"))
    summary = json.loads(summaries[0].read_text())
    assert summary["do3"]["error"] == "final DO3 marker failed"
    assert controller.shutdown()
