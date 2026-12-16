"""Run task lifecycles through simulated cameras, Harp, and sound hardware."""

import dataclasses
import json

import pytest

from two_camera.cameras import SpinnakerRecorder
from two_camera.controller import ControllerState, RecordingController
from two_camera.harp import HarpCameraController, Reg
from two_camera.settings import (
    PROGRAM_ALIGNMENT, PROGRAM_P1, PROGRAM_SOUND, PROGRAM_RANDOM_REWARD,
    SOUND_DO3_SOUND, SOUND_ORDER_ALTERNATING,
    RecorderSettings, TrialSettings, RandomRewardSettings,
)
from two_camera.sound import SoundCard
from two_camera.trials import SOUND_TRIAL_COLUMNS, TRIAL_COLUMNS
from .test_cameras import FakeCamera, FakeImage, FakePySpin, FakeCv2
from .test_controller import wait_state
from .test_harp import wait_until, timestamped_camera_event, timestamped_analog_event
from .test_programs import SoundWire, rows
from .test_random_reward import DeliveryWire


def task_settings(tmp_path, *, save_video, program=PROGRAM_RANDOM_REWARD, channels=(0, 1), piezo=True):
    base = RecorderSettings()
    profile = TrialSettings(initial_delay_s=0.08, total_trials=2, iti_min_s=0.03,
                            iti_max_s=0.03, syringe_width_s=0.04, post_trial_s=0.08)
    return dataclasses.replace(
        base, data_root=str(tmp_path), save_video=save_video, program=program,
        cameras=tuple(dataclasses.replace(c, enabled=c.channel in channels) for c in base.cameras),
        piezo=dataclasses.replace(base.piezo, enabled=piezo), duration_s=1,
        do2_enabled=True, do2_single_delay_s=0.04, do2_single_width_s=0.04,
        do3_pulse_width_ms=10, do3_interval_s=0.1, p1_pulse_width_ms=30,
        sound_duration_s=0.03, p1_trials=profile, sound_trials=profile,
        random_reward=RandomRewardSettings(initial_delay_s=0.08, total_trials=2,
            p0_width_ms=40, iti_min_s=0.03, iti_max_s=0.03, post_trial_s=0.08),
    )


def make_controller(*, fail_capture=False, missing_channels=()):
    captures, wires, cards = [], [], []
    def camera_factory(specs, **kwargs):
        cameras = {s.serial: FakeCamera(s.serial, images=() if s.channel in missing_channels else (
            FakeImage(1_000_000_000), FakeImage(1_000_000_000 + round(1e9 / s.frame_rate_hz)),
        )) for s in specs}
        cv2 = FakeCv2()
        capture = SpinnakerRecorder(specs, **kwargs, pyspin=FakePySpin(cameras), cv2_module=cv2)
        captures.append((capture, cv2))
        if fail_capture:
            original = capture.start
            def fail(*args, **options):
                original(*args, **options)
                raise IOError("simulated acquisition startup failure")
            capture.start = fail
        return capture
    def harp_factory(*args, **kwargs):
        wire = DeliveryWire()
        wires.append(wire)
        return HarpCameraController(*args, **kwargs, serial_factory=lambda *a, **k: wire)
    def sound_factory(port):
        assert port == "COM3"
        wire = SoundWire()
        cards.append(wire)
        return SoundCard(port, serial_factory=lambda *a, **k: wire)
    controller = RecordingController(camera_factory=camera_factory, harp_factory=harp_factory,
                                     sound_factory=sound_factory)
    return controller, captures, wires, cards


@pytest.mark.parametrize("save_video", [False, True])
@pytest.mark.parametrize("program", [PROGRAM_ALIGNMENT, PROGRAM_P1, PROGRAM_SOUND, PROGRAM_RANDOM_REWARD])
def test_all_programs_keep_acquisition_and_output_logs_in_both_modes(tmp_path, save_video, program):
    controller, captures, wires, cards = make_controller()
    settings = task_settings(tmp_path, save_video=save_video, program=program)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        folder = controller._session.folder
        wire = wires[-1]
        wire.push(timestamped_camera_event(0, 100) + timestamped_camera_event(1, 100)
                  + timestamped_analog_event(100, 0, (80, 0, 0)))
        wait_until(lambda: controller.harp_snapshot().get("piezo", {}).get("sample_count") == 1)
        wait_state(controller, ControllerState.IDLE, timeout=5)
        summary = json.loads((folder / "recording_summary.json").read_text())
        assert summary["result"] == "completed"
        assert summary["save_video"] is save_video
        assert json.loads((folder / "recording_settings.json").read_text())["save_video"] is save_video
        capture, cv2 = captures[-1]
        assert capture.save_video is save_video and capture.triggered
        assert len(cv2.calls) == (2 if save_video else 0)
        for channel in (0, 1):
            assert len(rows(folder / f"CameraPulses_cam{channel}.csv")) == 1
            assert (folder / f"VideoTimestamps_cam{channel}.csv").exists() is save_video
            assert summary["cameras"][str(channel)]["captured"] == 2
            assert summary["cameras"][str(channel)]["saved"] == (2 if save_video else 0)
            assert summary["cameras"][str(channel)]["triggered"] is True
        if not save_video:
            assert not list(folder.glob("*.avi"))
            assert not list(folder.glob("*.mp4"))
        assert len(rows(folder / "PiezoTrace.csv")) == 1
        assert rows(folder / "DO3Pulses.csv")
        if program == PROGRAM_RANDOM_REWARD:
            assert len(rows(folder / "P0Pulses.csv")) == 2
            assert all(r["pulse_type"] in ("start", "periodic", "stop") for r in rows(folder / "DO3Pulses.csv"))
        else:
            assert len(rows(folder / "DO2Pulses.csv")) == (1 if program == PROGRAM_ALIGNMENT else 2)
        if program != PROGRAM_ALIGNMENT:
            assert summary["trials"]["completed_trials"] == 2
            expected_cols = SOUND_TRIAL_COLUMNS if program == PROGRAM_SOUND else TRIAL_COLUMNS
            assert len(rows(folder / "Trials.csv", expected_cols)) == 2
        assert not (folder / "SoundPlayback.csv").exists()
        assert len(cards) == (1 if program == PROGRAM_SOUND else 0)
        assert wire.closed and not any(wire.levels.values())
    finally:
        controller.shutdown()


@pytest.mark.parametrize("save_video", [False, True])
def test_sound_program_with_control_sound_and_do3_sound_ttl_in_both_video_modes(tmp_path, save_video):
    controller, captures, wires, cards = make_controller()
    base = task_settings(tmp_path, save_video=save_video, program=PROGRAM_SOUND)
    profile = dataclasses.replace(base.sound_trials, total_trials=1, post_trial_s=0.04)
    settings = dataclasses.replace(
        base, sound_trials=profile,
        control_sound_enabled=True, control_sound_id=30,
        control_sound_duration_s=0.03, control_sound_trials=1,
        sound_trial_order=SOUND_ORDER_ALTERNATING,
        sound_do3_mode=SOUND_DO3_SOUND,
    )
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        folder = controller._session.folder
        wire = wires[-1]
        wire.push(timestamped_camera_event(0, 100) + timestamped_camera_event(1, 100)
                  + timestamped_analog_event(100, 0, (80, 0, 0)))
        wait_until(lambda: controller.harp_snapshot().get("piezo", {}).get("sample_count") == 1)
        wait_state(controller, ControllerState.IDLE, timeout=5)
        summary = json.loads((folder / "recording_summary.json").read_text())
        assert summary["result"] == "completed"
        assert summary["save_video"] is save_video
        assert summary["trials"]["completed_trials"] == 2
        assert summary["trials"]["completed_infusion_trials"] == 1
        assert summary["trials"]["completed_control_trials"] == 1
        assert summary["do3"]["marker_mode"] is True
        do3_rows = rows(folder / "DO3Pulses.csv")
        assert len(do3_rows) >= 2
        assert all(r["pulse_type"] in ("start", "periodic", "stop") for r in do3_rows)
        assert not (folder / "SoundPlayback.csv").exists()
        assert len(rows(folder / "DO2Pulses.csv")) == 1
        assert len(rows(folder / "DO3Pulses.csv")) >= 2
        trial_rows = rows(folder / "Trials.csv", SOUND_TRIAL_COLUMNS)
        assert [r["sound_id"] for r in trial_rows] == ["29", "30"]
        assert [r["status"] for r in trial_rows] == ["completed_with_infusion", "completed_no_infusion"]
        assert wire.pulse_mask == wire.original_mask
        assert wire.closed and not any(wire.levels.values())
    finally:
        controller.shutdown()


@pytest.mark.parametrize("channels,piezo", [((0,), False), ((1,), True), ((), True)])
def test_preview_only_source_selections(tmp_path, channels, piezo):
    controller, captures, wires, _ = make_controller()
    try:
        assert controller.start_recording(task_settings(tmp_path, save_video=False, channels=channels, piezo=piezo))
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        folder = controller._session.folder
        wait_state(controller, ControllerState.IDLE, timeout=4)
        summary = json.loads((folder / "recording_summary.json").read_text())
        assert set(summary["cameras"]) == {str(c) for c in channels}
        assert len(captures) == bool(channels)
        assert (folder / "PiezoTrace.csv").exists() is piezo
        assert not list(folder.glob("VideoTimestamps*.csv"))
        assert len(list(folder.glob("CameraPulses*.csv"))) == len(channels)
        assert any(f[2] == Reg.START_CAMERAS for f in wires[0].writes) is bool(channels)
    finally:
        controller.shutdown()


def test_standalone_preview_and_consecutive_tasks_switch_saving_mode(tmp_path):
    controller, captures, wires, _ = make_controller()
    try:
        for save_video in (True, False, True):
            settings = task_settings(tmp_path, save_video=save_video)
            assert controller.start_preview(settings)
            wait_state(controller, ControllerState.PREVIEWING)
            preview = captures[-1][0]
            assert not preview.save_video and not preview.triggered
            assert controller.start_recording(settings)
            wait_state(controller, ControllerState.RECORDING, timeout=4)
            folder = controller._session.folder
            assert preview._system is None
            assert captures[-1][0].save_video is save_video
            assert captures[-1][0].triggered
            assert controller.stop_recording()
            wait_state(controller, ControllerState.IDLE, timeout=4)
            assert (folder / "VideoTimestamps_cam0.csv").exists() is save_video
            assert all(w.closed for w in wires)
            assert all(c._system is None for c, _ in captures)
    finally:
        controller.shutdown()


def test_preview_only_startup_failure_cleans_up_and_reports_mode(tmp_path):
    controller, captures, wires, _ = make_controller(fail_capture=True)
    try:
        assert controller.start_recording(task_settings(tmp_path, save_video=False))
        wait_until(lambda: controller.state == ControllerState.IDLE and
                   bool(list(tmp_path.rglob("recording_summary.json"))), timeout=4)
        summary = json.loads(next(tmp_path.rglob("recording_summary.json")).read_text())
        assert summary["result"] == "startup_failed" and summary["save_video"] is False
        assert "acquisition startup failure" in summary["error"]
        assert all(w.closed and not any(w.levels.values()) for w in wires)
        assert all(c._system is None for c, _ in captures)
        assert not list(tmp_path.rglob("VideoTimestamps*.csv"))
    finally:
        controller.shutdown()


@pytest.mark.parametrize("save_video", [False, True])
def test_task_waits_for_a_complete_frame_from_each_camera(tmp_path, save_video):
    controller, captures, wires, _ = make_controller(missing_channels=(0,))
    settings = task_settings(tmp_path, save_video=save_video, program=PROGRAM_ALIGNMENT)
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: wires and any(f[2] == Reg.START_CAMERAS for f in wires[-1].writes))
        capture = captures[-1][0]
        incomplete = FakeImage(1_000_000_000)
        incomplete.IsIncomplete = lambda: True
        capture._cameras[0].images.put(incomplete)
        wait_until(lambda: incomplete.released and capture.summary()[1]["captured"] > 0)
        assert controller.state == ControllerState.STARTING_RECORDING
        assert all(f[2] not in (Reg.OUTPUT_SET, Reg.PWM_START) for f in wires[-1].writes)

        capture._cameras[0].images.put(FakeImage(1_005_000_000))
        wait_state(controller, ControllerState.RECORDING)
        assert capture.summary()[0]["captured"] == 1
        assert any(f[2] in (Reg.OUTPUT_SET, Reg.PWM_START) for f in wires[-1].writes)
        assert controller.stop_recording()
        wait_state(controller, ControllerState.IDLE)
    finally:
        controller.shutdown()


@pytest.mark.parametrize("end", ["timeout", "stop", "shutdown"])
def test_failed_or_cancelled_camera_check_never_starts_task(tmp_path, end):
    controller, captures, wires, _ = make_controller(missing_channels=(0,))
    settings = task_settings(tmp_path, save_video=False)
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: wires and any(f[2] == Reg.START_CAMERAS for f in wires[-1].writes))
        wire = wires[-1]
        if end == "timeout":
            # Harp trigger events can arrive even when the camera cable fails.
            wire.push(timestamped_camera_event(0, 100) + timestamped_camera_event(1, 100))
        elif end == "stop":
            assert controller.stop_recording()
        else:
            assert controller.shutdown(timeout_s=1.5)
        wait_state(controller, ControllerState.IDLE, timeout=4)
        summary_path = next(tmp_path.rglob("recording_summary.json"))
        summary = json.loads(summary_path.read_text())
        if end == "timeout":
            assert summary["result"] == "startup_failed"
            assert f"Camera 0 (serial {settings.cameras[0].serial})" in summary["error"]
            assert "Camera 1" not in summary["error"]
            assert summary["cameras"]["0"]["captured"] == 0
            assert summary["cameras"]["1"]["captured"] > 0
            assert len(rows(summary_path.parent / "CameraPulses_cam0.csv")) == 1
        else:
            assert summary["result"] == "startup_cancelled"
        assert rows(summary_path.parent / "Trials.csv") == []
        registers = [f[2] for f in wire.writes]
        assert Reg.OUTPUT_SET not in registers
        assert Reg.STOP_CAMERAS in registers[registers.index(Reg.START_CAMERAS) + 1:]
        assert wire.closed and not any(wire.levels.values())
        assert captures[-1][0]._system is None
    finally:
        controller.shutdown()
