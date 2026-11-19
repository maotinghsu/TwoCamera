"""Optical protocols tested against a simulated Behavior board, never a rig."""
import csv
import dataclasses
import json
import threading
import time

import pytest

from two_camera.controller import ControllerState, RecordingController
from two_camera.harp import HarpCameraController, Reg, PayloadType, build_harp_message
from two_camera.outputs import OPTICAL_PULSE_COLUMNS, PulseTrainOutput
from two_camera.session import RecordingSession
from two_camera.settings import (
    RecorderSettings, OpticalSettings, PulseTrainSettings, PROGRAM_OPTICAL,
    PROGRAM_ALIGNMENT, P2_DO, P2_DIO, LED0, LED1, led_voltage_to_current_ma,
    save_settings, load_settings,
)
from .test_controller import FakeCapture, wait_state
from .test_harp import wait_until, timestamped_analog_event
from .test_programs import BehaviorWire, controller_for, finished, rows


class OpticalWire(BehaviorWire):
    """Emulate implemented valve mirroring and LED0/LED1 current DAC registers."""
    def __init__(self):
        super().__init__()
        self.pulse_mask |= 0xE4
        self.config = {r: 0 for r in (82, 110, 111, 112, 113, 117, 118, 119)}
        self.config.update({
            Reg.FIRMWARE_MAJOR: 3,
            Reg.FIRMWARE_MINOR: 4,
            Reg.LED0_CURRENT: 10,
            Reg.LED1_CURRENT: 10,
            Reg.LED0_MAX_CURRENT: 30,
            Reg.LED1_MAX_CURRENT: 30,
        })
        self.levels.update({P2_DO: False, P2_DIO: False, LED0: False, LED1: False})
        self.drop_config = None
        self.source_high = False
        self.dio_stuck_high = False

    def write(self, data):
        frame = bytes(data)
        address = frame[2]
        if address == Reg.PORT_DIO_STATE and frame[0] == 1:
            self.writes.append(frame)
            value = 4 if self.levels[P2_DIO] or self.dio_stuck_high else 0
            self.push(build_harp_message(1, address, PayloadType.U8, value))
            return len(frame)
        if address in self.config:
            self.writes.append(frame)
            if frame[0] == 2:
                self.config[address] = frame[5]
            if address != self.drop_config:
                self.push(build_harp_message(frame[0], address, PayloadType.U8, self.config[address]))
            return len(frame)
        if address in (Reg.OUTPUT_SET, Reg.OUTPUT_CLEAR):
            mask = int.from_bytes(frame[5:7], "little")
            channel = {4: P2_DO, 32: P2_DIO, 64: LED0, 128: LED1}.get(mask)
            if channel:
                high = address == Reg.OUTPUT_SET
                self.writes.append(frame)
                if self.fail == (channel, high):
                    self.fail = None
                    raise IOError("simulated optical edge failure")
                if channel == P2_DIO:
                    self.source_high = high
                if channel in (P2_DO, LED0, LED1) or self.config[119] == 3:
                    if self.levels[channel] != high:
                        self.edges.append((channel, high, time.perf_counter()))
                    self.levels[channel] = high
                if self.drop != (channel, high):
                    self.push(frame)
                return len(frame)
        return super().write(frame)


def optical_settings(tmp_path, **changes):
    base = RecorderSettings()
    profile = OpticalSettings(initial_delay_s=0.03, total_trials=2, iti_min_s=0.03,
        iti_max_s=0.03, syringe_offset_s=0.02, syringe_width_s=0.025,
        post_trial_s=0.08, do3_pulse_width_ms=30, do3_interval_s=0.1,
        p2_do=PulseTrainSettings(width_ms=12, interval_s=0.035, pulse_count=3),
        p2_dio=PulseTrainSettings(delay_s=0.015, width_ms=18, interval_s=0.05, pulse_count=2))
    return dataclasses.replace(base, program=PROGRAM_OPTICAL, optical=dataclasses.replace(profile, **changes),
        data_root=str(tmp_path), cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras))


def optical_rows(path):
    with path.open(newline="") as stream:
        reader = csv.DictReader(stream)
        assert reader.fieldnames == OPTICAL_PULSE_COLUMNS
        return list(reader)


def test_optical_profile_roundtrip_and_legacy_defaults(tmp_path):
    legacy = RecorderSettings.from_dict({"program": "sound", "do2_enabled": False, "do3_pulse_width_ms": 37})
    assert legacy.program == "sound" and not legacy.do2_enabled
    assert legacy.optical == OpticalSettings()
    settings = optical_settings(tmp_path, do3_pulse_width_ms=23)
    save_settings(settings, tmp_path / "settings.json")
    assert load_settings(tmp_path / "settings.json") == settings
    assert settings.task_do2_enabled and not settings.do2_enabled
    assert settings.task_do3_width_ms == 23 and settings.do3_pulse_width_ms == 100
    assert not settings.validate()


@pytest.mark.parametrize("change", [
    {"delay_s": -1}, {"width_ms": 1}, {"width_ms": float("nan")},
    {"interval_s": float("inf")}, {"width_ms": 10, "interval_s": 0.011, "pulse_count": 2},
    {"pulse_count": 0}, {"pulse_count": True}, {"pulse_count": 1.2},
])
def test_optical_invalid_protocol_is_rejected(tmp_path, change):
    settings = optical_settings(tmp_path, p2_do=dataclasses.replace(PulseTrainSettings(), **change))
    assert settings.validate()
    assert not dataclasses.replace(settings, program=PROGRAM_ALIGNMENT).validate()


def test_requires_one_optical_channel(tmp_path):
    assert optical_settings(tmp_path, p2_do=PulseTrainSettings(enabled=False),
                            p2_dio=PulseTrainSettings(enabled=False)).validate()


@pytest.mark.parametrize("offset", [-0.04, 0, 0.04])
@pytest.mark.parametrize("channels", [(P2_DO,), (P2_DIO,), (P2_DO, P2_DIO)])
def test_optical_trials_independent_edges_logs_piezo_tail(tmp_path, offset, channels):
    settings = optical_settings(tmp_path, syringe_offset_s=offset)
    settings = dataclasses.replace(settings, optical=dataclasses.replace(settings.optical,
        **{c: dataclasses.replace(getattr(settings.optical, c), enabled=c in channels) for c in (P2_DO, P2_DIO)}))
    wire = OpticalWire()
    original_mask = wire.pulse_mask
    controller, ports = controller_for(wire)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        origin = controller._recording_started_perf
        resets = wire.reset_count
        wire.push(b"".join(timestamped_analog_event(100, i * 31, (80, 0, 0)) for i in range(100)))
        wait_state(controller, ControllerState.IDLE, timeout=5)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "completed"
        assert summary["trials"]["completed_trials"] == 2
        assert summary["piezo"]["sample_count"] == 100 and resets == wire.reset_count
        assert ports == []
        infusion = rows(folder / "DO2Pulses.csv")
        trials = rows(folder / "Trials.csv")
        for c, name in ((P2_DO, "P2DOPulses.csv"), (P2_DIO, "P2DIOPulses.csv")):
            assert (folder / name).exists() is (c in channels)
            if c not in channels:
                continue
            profile = getattr(settings.optical, c)
            pulses = optical_rows(folder / name)
            assert len(pulses) == 2 * profile.pulse_count
            assert all(row["status"] == "completed" for row in pulses)
            assert summary[c]["pulse_total"] == len(pulses)
            for trial_index in (1, 2):
                group = [r for r in pulses if int(r["trial_index"]) == trial_index]
                first = float(group[0]["rising_host_elapsed_s"])
                assert float(infusion[trial_index - 1]["rising_host_elapsed_s"]) - first == pytest.approx(offset - profile.delay_s, abs=0.025)
                for previous, following in zip(group, group[1:]):
                    gap = float(following["rising_host_elapsed_s"]) - float(previous["falling_host_elapsed_s"])
                    assert gap >= profile.interval_s - profile.width_ms / 1000 - 0.001
                assert float(trials[trial_index - 1]["end_host_elapsed_s"]) >= float(group[-1]["falling_host_elapsed_s"]) - 1e-6
            assert float(trials[1]["start_host_elapsed_s"]) - float(trials[0]["end_host_elapsed_s"]) >= 0.029
        assert min(t for c, high, t in wire.edges if high and c != 3) >= origin + 0.028
        markers = rows(folder / "DO3Pulses.csv")
        assert markers[0]["pulse_type"] == "start" and markers[-1]["pulse_type"] == "stop"
        assert float(markers[-1]["falling_host_elapsed_s"]) - float(trials[-1]["end_host_elapsed_s"]) == pytest.approx(0.08, abs=0.035)
        assert wire.pulse_mask == original_mask and wire.config[119] == 0
        assert not any(wire.levels.values()) and not wire.source_high
        assert not any(38 <= f[2] <= 42 for f in wire.writes)
        assert not any(int.from_bytes(f[5:7], "little") & 0x18 for f in wire.writes if f[2] == Reg.OUTPUT_SET)
    finally:
        controller.shutdown()


@pytest.mark.parametrize("register,value,match", [(82, 4, "encoder"), (110, 4, "timestamp"),
    (111, 3, "mimic source"), (112, 3, "mimic source"), (113, 3, "mimic source"),
    (117, 3, "mimic source"), (118, 3, "mimic source"), (119, 6, "another output")])
def test_dio_conflicts_rejected_without_changing_board(register, value, match):
    wire = OpticalWire()
    wire.config[register] = value
    original = dict(wire.config)
    harp = HarpCameraController("COM5", set(), None, camera_events=False, output_only=True,
                                serial_factory=lambda *a, **k: wire)
    try:
        harp.open(t0=time.perf_counter())
        with pytest.raises(ValueError, match=match):
            harp.run_test_pulse(channel=P2_DIO, width_s=0.02, stop_event=threading.Event())
        assert wire.config == original
        assert not any(f[2] == Reg.OUTPUT_SET for f in wire.writes)
        assert not any(f[0] == 2 and f[2] in (45, 119) for f in wire.writes)
    finally:
        harp.close()


def test_released_firmware_blocks_dio_without_changing_mimic_and_do_still_works():
    wire = OpticalWire()
    wire.config[Reg.FIRMWARE_MINOR] = 3
    harp = HarpCameraController("COM5", set(), None, camera_events=False, output_only=True,
                                serial_factory=lambda *a, **k: wire)
    try:
        harp.open(t0=time.perf_counter())
        with pytest.raises(ValueError, match=r"firmware 3\.3.*P2 DIO"):
            harp.run_test_pulse(channel=P2_DIO, width_s=0.02, stop_event=threading.Event())
        assert not any(f[0] == 2 and f[2] == Reg.MIMIC_PORT2_VALVE for f in wire.writes)
        assert not any(f[2] == Reg.OUTPUT_SET for f in wire.writes)
        result = harp.run_test_pulse(channel=P2_DO, width_s=0.02, stop_event=threading.Event())
        assert result["completed"]
        assert wire.config[Reg.MIMIC_PORT2_VALVE] == 0
    finally:
        harp.close()


def test_dio_high_readback_blocks_pulse_even_when_clear_is_acknowledged():
    wire = OpticalWire()
    wire.dio_stuck_high = True
    harp = HarpCameraController("COM5", set(), None, camera_events=False, output_only=True,
                                serial_factory=lambda *a, **k: wire)
    try:
        harp.open(t0=time.perf_counter())
        with pytest.raises(IOError, match="P2 DIO HIGH after clearing"):
            harp.run_test_pulse(channel=P2_DIO, width_s=0.02, stop_event=threading.Event())
        assert harp.diagnostics[P2_DIO]["clear_confirmation"]["confirmed"] >= 1
        assert not any(f[2] == Reg.OUTPUT_SET for f in wire.writes)
        assert wire.config[Reg.MIMIC_PORT2_VALVE] == 3
        wire.dio_stuck_high = False
        harp.restore_optical()
        assert wire.config[Reg.MIMIC_PORT2_VALVE] == 0
    finally:
        harp.close()


@pytest.mark.parametrize("stage", ["initial_delay", "high", "gap", "missing_ack"])
def test_stop_cancels_optical_train_without_further_highs(tmp_path, stage):
    settings = optical_settings(tmp_path, total_trials=1,
        initial_delay_s=1 if stage == "initial_delay" else 0,
        p2_do=PulseTrainSettings(width_ms=150 if stage == "high" else 15,
                                 interval_s=0.4, pulse_count=5),
        p2_dio=PulseTrainSettings(enabled=False), syringe_width_s=0.4)
    wire = OpticalWire()
    if stage == "missing_ack":
        wire.drop = (P2_DO, True)
    controller, _ = controller_for(wire)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        if stage in ("high", "missing_ack"):
            wait_until(lambda: wire.levels[P2_DO])
        elif stage == "gap":
            wait_until(lambda: any(c == P2_DO and not high for c, high, _ in wire.edges))
        assert controller.stop_recording()
        stopped = time.perf_counter()
        high_count_at_stop = sum(f[2] == Reg.OUTPUT_SET and int.from_bytes(f[5:7], "little") == 4 for f in wire.writes)
        wait_state(controller, ControllerState.IDLE, timeout=4)
        assert not any(c in (P2_DO, P2_DIO, 2) and high and t > stopped for c, high, t in wire.edges)
        highs = [f for f in wire.writes if f[2] == Reg.OUTPUT_SET and int.from_bytes(f[5:7], "little") == 4]
        assert len(highs) == high_count_at_stop
        if stage != "missing_ack":
            assert len(highs) == (0 if stage == "initial_delay" else 1)
        assert not any(wire.levels.values())
    finally:
        controller.shutdown()


def test_failed_optical_high_stops_other_outputs_and_reports_error(tmp_path):
    settings = optical_settings(tmp_path, total_trials=3, initial_delay_s=0,
        syringe_width_s=0.8, p2_dio=PulseTrainSettings(width_ms=500))
    wire = OpticalWire()
    wire.drop = (P2_DO, True)
    controller, _ = controller_for(wire)
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: bool(list(tmp_path.rglob("recording_summary.json"))), timeout=5)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "error" and "not confirmed" in summary[P2_DO]["error"]
        assert summary["trials"]["completed_trials"] == 0
        assert optical_rows(folder / "P2DOPulses.csv")[0]["status"] == "error"
        assert not any(wire.levels.values()) and wire.config[119] == 0
    finally:
        controller.shutdown()


@pytest.mark.parametrize("channel", [P2_DO, P2_DIO])
@pytest.mark.parametrize("preview", [False, True])
def test_individual_p2_test_preserves_preview_stream(tmp_path, channel, preview):
    settings = optical_settings(tmp_path)
    wire = OpticalWire()
    controller, ports = controller_for(wire)
    try:
        if preview:
            assert controller.start_preview(settings)
            wait_state(controller, ControllerState.PREVIEWING, timeout=3)
        resets = wire.reset_count
        assert controller.test_pulse("COM5", 0.15, channel=channel)
        wait_until(lambda: wire.levels[channel])
        if preview:
            wire.push(timestamped_analog_event(100, 0, (80, 0, 0)))
            wait_until(lambda: controller.harp_snapshot()["piezo"]["sample_count"] == 1)
        wait_state(controller, ControllerState.PREVIEWING if preview else ControllerState.IDLE, timeout=4)
        assert len([1 for c, high, _ in wire.edges if c == channel and high]) == 1
        assert wire.config[119] == 0 and not any(wire.levels.values())
        if preview:
            assert resets == wire.reset_count and not wire.closed
        assert ports == []
    finally:
        controller.shutdown()


def test_slow_edges_extend_train_preserving_low_gap(tmp_path):
    clock = [100.0]
    edges = []
    def write_level(channel, high):
        clock[0] += 0.03 if not high else 0
        edges.append((high, clock[0]))
        return clock[0]
    output = PulseTrainOutput(P2_DO, write_level,
                              PulseTrainSettings(width_ms=10, interval_s=0.025, pulse_count=3))
    def wait(deadline, stop=None):
        clock[0] = max(clock[0], deadline)
        return True
    output.wait_until = wait
    output.open_log(tmp_path / "pulses.csv", t0=100)
    output.arm_trials(origin=100)
    try:
        assert output.trial_train(trial_index=1, scheduled_start=100)["completed"]
        assert [high for high, _ in edges] == [True, False] * 3
        for previous, following in zip(edges[1::2], edges[2::2]):
            assert following[1] - previous[1] == pytest.approx(0.015)
        assert all(float(r["host_width_ms"]) == pytest.approx(40) for r in optical_rows(tmp_path / "pulses.csv"))
    finally:
        output.close()


def test_optical_gui_profiles_tests_locking_and_render(tmp_path):
    from PySide6 import QtWidgets, QtGui, QtCore
    from two_camera.gui import MainWindow
    from .test_controller import FakeHarp
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    if not QtGui.QFontDatabase.families():
        QtGui.QFontDatabase.addApplicationFont("C:/Windows/Fonts/arial.ttf")
        app.setFont(QtGui.QFont("Arial", 9))
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp)
    initial = dataclasses.replace(RecorderSettings(), do2_enabled=False, do3_pulse_width_ms=37)
    window = MainWindow(controller=controller, initial_settings=initial,
        settings_path=tmp_path / "settings.json", layout_path_override=tmp_path / "layout.json")
    try:
        window.show()
        window._program.setCurrentIndex(window._program.findData(PROGRAM_OPTICAL))
        app.processEvents()
        assert not window._optical_box.isHidden() and window._sound_box.isHidden()
        assert window._do2_enabled.isChecked() and window._do3_width.value() == 100
        window._trial_count.setValue(4)
        window._do3_width.setValue(47)
        window._syringe_offset.setValue(-0.2)
        do, dio = window._optical_controls[P2_DO], window._optical_controls[P2_DIO]
        led0 = window._optical_controls[LED0]
        assert not do.voltage.isEnabled() and not dio.voltage.isEnabled()
        do.count.setValue(5)
        do.width.setValue(20)
        dio.setChecked(True)
        dio.delay.setValue(0.3)
        dio.count.setValue(3)
        led0.setChecked(True)
        assert led0.voltage.isEnabled()
        led0.delay.setValue(0.1)
        led0.frequency.setValue(20.0)
        led0.duty_cycle.setValue(25.0)
        assert led0.interval.value() == pytest.approx(0.05)
        assert led0.width.value() == pytest.approx(12.5)
        led0.width.setValue(15)
        led0.voltage.setValue(2.50)
        assert led0.duty_cycle.value() == pytest.approx(30.0)
        requested = []
        controller.test_pulse = lambda port, width, **options: requested.append((port, width, options)) or True
        do.test_button.click()
        assert requested == [("COM5", 0.02, {"channel": P2_DO})]
        led0.test_button.click()
        assert requested[-1] == ("COM5", 0.015, {"channel": LED0, "voltage_v": 2.5})
        window._test_do3_button.click()
        assert requested[-1] == ("COM5", 0.047, {"channel": 3})
        collected = window._collect_settings()
        assert collected.optical.total_trials == 4 and collected.optical.p2_do.pulse_count == 5
        assert collected.optical.p2_dio.delay_s == 0.3 and collected.optical.do3_pulse_width_ms == 47
        assert collected.optical.led0.enabled and collected.optical.led0.delay_s == pytest.approx(0.1)
        assert collected.optical.led0.frequency_hz == pytest.approx(20.0)
        assert collected.optical.led0.voltage_v == pytest.approx(2.5)
        assert collected.do3_pulse_width_ms == 37 and not collected.do2_enabled
        window._program.setCurrentIndex(window._program.findData(PROGRAM_ALIGNMENT))
        assert window._do3_width.value() == 37 and not window._do2_enabled.isChecked()
        window._program.setCurrentIndex(window._program.findData(PROGRAM_OPTICAL))
        assert window._do3_width.value() == 47 and window._trial_count.value() == 4
        window._apply_state(ControllerState.RECORDING)
        assert not do.test_button.isEnabled() and not dio.test_button.isEnabled()
        assert not do.width.isEnabled() and window._stop_record_button.isEnabled()
        window._apply_state(ControllerState.IDLE)
        assert do.test_button.isEnabled() and dio.test_button.isEnabled()
        for width, height in ((1450, 900), (1100, 720)):
            window.resize(width, height)
            window.resizeDocks([window._docks["session"], window._docks["camera0"]], [440, 180],
                               QtCore.Qt.Vertical)
            window._session_scroll.ensureWidgetVisible(do)
            app.processEvents()
            assert window._session_scroll.verticalScrollBar().maximum() > 0
            assert window._stop_record_button.isVisible() and window._error.isVisible()
            assert window.grab().save(str(tmp_path / f"optical-{width}.png"))
        collected = window._collect_settings()
    finally:
        window.close()
        app.processEvents()
    restored = load_settings(tmp_path / "settings.json")
    assert restored == collected
    controller2 = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp)
    window2 = MainWindow(controller=controller2, initial_settings=restored,
        settings_path=tmp_path / "restored.json", layout_path_override=tmp_path / "layout2.json")
    try:
        assert window2._collect_settings() == restored
    finally:
        window2.close()


@pytest.mark.parametrize("save_video", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_optical_camera_gate_and_both_save_modes(tmp_path, monkeypatch, save_video, missing):
    from two_camera.cameras import SpinnakerRecorder
    from .test_cameras import FakeCamera, FakeImage, FakePySpin, FakeCv2
    monkeypatch.setattr("two_camera.controller.CAMERA_FRAME_TIMEOUT_S", 0.15)
    settings = optical_settings(tmp_path, total_trials=1)
    settings = dataclasses.replace(settings, save_video=save_video,
        cameras=tuple(dataclasses.replace(c, enabled=c.channel == 1) for c in settings.cameras))
    cameras = {c.serial: FakeCamera(c.serial, images=() if missing else (FakeImage(1000000000),))
               for c in settings.selected_cameras}
    cv2 = FakeCv2()
    capture = None
    def factory(specs, **options):
        nonlocal capture
        capture = SpinnakerRecorder(specs, **options, pyspin=FakePySpin(cameras), cv2_module=cv2)
        return capture
    wire = OpticalWire()
    controller = RecordingController(camera_factory=factory,
        harp_factory=lambda *a, **k: HarpCameraController(*a, **k, serial_factory=lambda *a, **k: wire),
        sound_factory=lambda *a: pytest.fail("Optical program opened Sound Card"))
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: bool(list(tmp_path.rglob("recording_summary.json"))), timeout=6)
        folder, summary = finished(tmp_path)
        assert summary["result"] == ("startup_failed" if missing else "completed")
        if missing:
            assert not any(frame[2] == Reg.OUTPUT_SET for frame in wire.writes)
            assert "Camera 1" in summary["error"]
        else:
            assert summary["trials"]["completed_trials"] == 1
            assert capture.triggered and capture.save_video is save_video
            assert len(cv2.calls) == int(save_video)
            assert (folder / "VideoTimestamps_cam1.csv").exists() is save_video
            assert not (folder / "VideoTimestamps_cam0.csv").exists()
            assert optical_rows(folder / "P2DOPulses.csv")
        assert wire.config[119] == 0 and wire.pulse_mask == 0x30fc
        assert not any(wire.levels.values())
    finally:
        controller.shutdown()


def test_unacknowledged_mimic_setup_rolls_back_without_highs(tmp_path):
    settings = optical_settings(tmp_path)
    wire = OpticalWire()
    wire.drop_config = 119
    controller, _ = controller_for(wire)
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: bool(list(tmp_path.rglob("recording_summary.json"))), timeout=5)
        _, summary = finished(tmp_path)
        assert summary["result"] == "startup_failed"
        assert "register 119" in summary["error"]
        assert not any(frame[2] == Reg.OUTPUT_SET for frame in wire.writes)
        assert wire.config[119] == 0 and not wire.source_high and not any(wire.levels.values())
    finally:
        controller.shutdown()


def test_u8_configuration_and_p2_replies_require_exact_match():
    harp = HarpCameraController("COM5", set(), None, camera_events=False, output_only=True)
    pending = {"event": threading.Event(), "payload_type": PayloadType.U8,
               "expected": 3, "value": None, "error": False}
    harp._pending_config[(2, 119)] = pending
    for address, payload_type, value in ((118, PayloadType.U8, 3), (119, PayloadType.U16, 3), (119, PayloadType.U8, 2)):
        harp._handle_config_reply(build_harp_message(2, address, payload_type, value))
        assert not pending["event"].is_set()
    harp._handle_config_reply(build_harp_message(2, 119, PayloadType.U8, 3))
    assert pending["event"].is_set() and pending["value"] == 3
    edge = {"event": threading.Event(), "error": False}
    harp._pending_outputs[(34, 32)] = edge
    for address, mask in ((34, 4), (34, 0x1000), (35, 32)):
        harp._handle_output_reply(build_harp_message(2, address, PayloadType.U16, mask))
        assert not edge["event"].is_set()
    harp._handle_output_reply(build_harp_message(2, 34, PayloadType.U16, 32))
    assert edge["event"].is_set()


def test_stop_during_camera_startup_never_fires_optical(tmp_path):
    settings = optical_settings(tmp_path, initial_delay_s=0)
    settings = dataclasses.replace(settings, cameras=RecorderSettings().cameras)
    entered = threading.Event()
    release = threading.Event()
    class SlowCapture(FakeCapture):
        def start(self, *args, **kwargs):
            entered.set()
            assert release.wait(3)
            super().start(*args, **kwargs)
    wire = OpticalWire()
    controller = RecordingController(camera_factory=SlowCapture,
        harp_factory=lambda *a, **k: HarpCameraController(*a, **k, serial_factory=lambda *a, **k: wire))
    try:
        assert controller.start_recording(settings)
        assert entered.wait(3)
        assert controller.stop_recording()
        release.set()
        wait_state(controller, ControllerState.IDLE, timeout=4)
        _, summary = finished(tmp_path)
        assert summary["result"] == "startup_cancelled"
        assert not any(f[2] == Reg.OUTPUT_SET for f in wire.writes)
        assert wire.config[119] == 0 and not any(wire.levels.values())
    finally:
        release.set()
        controller.shutdown()


def test_optical_only_uses_its_own_disabled_pump_and_alignment(tmp_path):
    settings = optical_settings(tmp_path, total_trials=1, do2_enabled=False, do3_enabled=False,
                                post_trial_s=0, p2_dio=PulseTrainSettings(enabled=False))
    settings = dataclasses.replace(settings, do2_enabled=True, do3_enabled=True)
    wire = OpticalWire()
    controller, _ = controller_for(wire)
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: bool(list(tmp_path.rglob("recording_summary.json"))), timeout=4)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "completed"
        assert not (folder / "DO2Pulses.csv").exists() and not (folder / "DO3Pulses.csv").exists()
        assert not (folder / "P2DIOPulses.csv").exists()
        assert len(optical_rows(folder / "P2DOPulses.csv")) == 3
        assert {c for c, high, _ in wire.edges if high} == {P2_DO}
    finally:
        controller.shutdown()


def test_led0_led1_modifiable_voltage_range_and_pulses(tmp_path):
    """Verify LED0/LED1 programmable 0.10–5.00 V (2–100 mA @ 50 Ω) control & logs."""
    assert PulseTrainSettings(voltage_v=0.05).validate("LED0")
    assert PulseTrainSettings(voltage_v=5.5).validate("LED0")
    assert not PulseTrainSettings(voltage_v=0.10).validate("LED0")
    assert not PulseTrainSettings(voltage_v=5.00).validate("LED1")
    assert led_voltage_to_current_ma(0.10) == 2
    assert led_voltage_to_current_ma(2.50) == 50
    assert led_voltage_to_current_ma(5.00) == 100

    settings = optical_settings(
        tmp_path,
        total_trials=1,
        initial_delay_s=0.02,
        do2_enabled=False,
        do3_enabled=False,
        post_trial_s=0.02,
        p2_do=PulseTrainSettings(enabled=False),
        p2_dio=PulseTrainSettings(enabled=False),
        led0=PulseTrainSettings(enabled=True, width_ms=10, interval_s=0.025, pulse_count=2, voltage_v=2.50),
        led1=PulseTrainSettings(enabled=True, width_ms=12, interval_s=0.03, pulse_count=1, voltage_v=1.25),
    )
    assert not settings.validate()

    wire = OpticalWire()
    controller, _ = controller_for(wire)
    try:
        assert not controller.test_pulse("COM5", 0.02, channel=LED0, voltage_v=0.05)
        assert controller.test_pulse("COM5", 0.015, channel=LED0, voltage_v=3.00)
        wait_state(controller, ControllerState.IDLE, timeout=4)
        assert wire.config[Reg.LED0_MAX_CURRENT] == 100
        assert wire.config[Reg.LED0_CURRENT] == 60
        assert not any(wire.levels.values())

        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.IDLE, timeout=5)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "completed", summary
        assert wire.config[Reg.LED0_MAX_CURRENT] == 100
        assert wire.config[Reg.LED0_CURRENT] == 50
        assert wire.config[Reg.LED1_MAX_CURRENT] == 100
        assert wire.config[Reg.LED1_CURRENT] == 25
        assert summary[LED0]["pulse_total"] == 2
        assert summary[LED0]["voltage_v"] == pytest.approx(2.50)
        assert summary[LED0]["current_ma"] == 50
        assert summary[LED1]["pulse_total"] == 1
        assert summary[LED1]["voltage_v"] == pytest.approx(1.25)
        assert summary[LED1]["current_ma"] == 25
        assert len(optical_rows(folder / "LED0Pulses.csv")) == 2
        assert len(optical_rows(folder / "LED1Pulses.csv")) == 1
        assert not (folder / "P2DOPulses.csv").exists()
        assert not any(wire.levels.values())
    finally:
        controller.shutdown()
