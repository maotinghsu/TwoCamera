"""Integrated behavioral tests with simulated serial devices and no rig I/O."""
import csv
import dataclasses
import json
import struct
import threading
import time
from collections import Counter
from types import SimpleNamespace

import pytest

from two_camera.behavior_settings import GoNoGoSettings, AuditoryResponseSettings, parse_sound_spec
from two_camera.behavior.runner import PiezoDetector
from two_camera.behavior.gonogo_engine import TrialPhases
from two_camera.behavior.events import EventBus
from two_camera.controller import ControllerState
from two_camera.settings import RecorderSettings, load_settings, save_settings
from two_camera.harp import Reg, HarpCameraController
from two_camera.session import RecordingSession
from .test_random_reward import DeliveryWire
from .test_harp import FakeSerial, timestamped_analog_event, wait_until
from .test_programs import controller_for, finished, rows
from .test_controller import wait_state


class TaskSoundWire(FakeSerial):
    def __init__(self):
        super().__init__()
        self.last_cue = -1.0
        self.drop_play = False

    def write(self, data):
        data = bytes(data)
        self.writes.append(data)
        if data[2] == 32:
            if int.from_bytes(data[5:7], "little") in (29, 30):
                self.last_cue = time.perf_counter()
            if self.drop_play:
                return len(data)
        self.push(data)
        return len(data)


class TaskWire(DeliveryWire):
    def __init__(self, sound, *, lick=False):
        super().__init__()
        self.sound = sound
        self.lick = lick
        self.streaming = True
        self.ending = threading.Event()
        self.reader_fail = False
        self.led_regs = {73: 10, 74: 10, 75: 30, 76: 30}
        self.led_voltage_history: list[tuple[int, int]] = []
        self.feeder = threading.Thread(target=self._feed, daemon=True)
        self.feeder.start()

    def write(self, data):
        frame = bytes(data)
        if frame[2] in self.led_regs:
            self.writes.append(frame)
            if frame[0] == 2:
                self.led_regs[frame[2]] = frame[5]
                self.led_voltage_history.append((frame[2], frame[5]))
            from two_camera.harp import PayloadType, build_harp_message

            self.push(build_harp_message(frame[0], frame[2], PayloadType.U8, self.led_regs[frame[2]]))
            return len(frame)
        return super().write(data)

    def _feed(self):
        origin = time.perf_counter()
        while not self.ending.wait(0.001):
            if self.streaming and any(f[2] == Reg.OPERATION_CONTROL for f in self.writes):
                now = time.perf_counter()
                ticks = int((now - origin) / 32e-6)
                high = self.lick and 0.03 < now - self.sound.last_cue < 0.10
                self.push(timestamped_analog_event(ticks // 31250, ticks % 31250, (300 if high else 0, 10, -10)))

    def read(self, size=1):
        if self.reader_fail:
            raise IOError("simulated reader failure")
        return super().read(size)

    def close(self):
        self.ending.set()
        self.feeder.join()
        super().close()


def task_settings(tmp_path, program="gonogo", **changes):
    base = RecorderSettings()
    common = dict(data_root=str(tmp_path), experimenter="Tester", subject_id="mouse",
                  experiment_name=program, iti_lower=0.02, iti_upper=0.02,
                  iti_prolongation_enabled=False, post_session_capture_s=0.03,
                  reward_pulse_period_ms=12, lick_debounce_ms=5)
    if program == "gonogo":
        profile = GoNoGoSettings(**common, number_of_trials=2, percentage_go_trials=0,
            percentage_catch_trials=0, go_response_window=0.05, nogo_response_window=0.05, response_timeout=0.01)
    else:
        profile = AuditoryResponseSettings(**common, sound_spec="2:2, 3:1, 9:0", tone_duration=0.02)
    return dataclasses.replace(base, program=program,
        **{program: dataclasses.replace(profile, **changes)},
        cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras))


def wait_done(controller, root):
    wait_until(lambda: controller.state == ControllerState.IDLE and bool(list(root.rglob("recording_summary.json"))), timeout=6)
    return finished(root)


@pytest.mark.parametrize("program", ["gonogo", "aud_response"])
@pytest.mark.parametrize("save_video,channels", [(True, ()), (False, ()), (True, (1,)), (False, (1,)), (False, (0, 1))])
def test_complete_task_csv_binary_clock_and_camera_mode(tmp_path, program, save_video, channels):
    sound = TaskSoundWire()
    wire = TaskWire(sound)
    controller, ports = controller_for(wire, sound)
    settings = task_settings(tmp_path, program)
    settings = dataclasses.replace(settings, save_video=save_video,
        cameras=tuple(dataclasses.replace(c, enabled=c.channel in channels) for c in settings.cameras))
    try:
        assert controller.start_recording(settings)
        folder, summary = wait_done(controller, tmp_path)
        assert summary["trials"]["completed_trials"] == (2 if program == "gonogo" else 3)
        assert summary["trials"]["state"] == "completed"
        bounds = list(summary["trials"]["trial_bounds"].values())
        assert all(b["end"] >= b["start"] for b in bounds)
        assert all(a["end"] <= b["start"] for a, b in zip(bounds, bounds[1:]))
        assert bounds[-1]["end"] < summary["trials"]["elapsed_s"]
        assert folder.parent == tmp_path / "Tester" / program
        trace = rows(folder / "PiezoTrace.csv", ["harp_elapsed_s", "voltage_v"])
        binary = (folder / ("GoNoGo.bin" if program == "gonogo" else "AudResponse.bin")).read_bytes()
        samples = list(struct.iter_unpack("<dhhh", binary))
        assert len(samples) == len(trace) > 20
        for sample, row in zip(samples, trace):
            assert float(row["harp_elapsed_s"]) == pytest.approx(sample[0], abs=1e-6)
            assert float(row["voltage_v"]) == pytest.approx((sample[1] + 2.21) / 795.95, abs=1e-6)
            assert sample[2:] == (10, -10)
        assert all(float(b["harp_elapsed_s"]) > float(a["harp_elapsed_s"]) for a, b in zip(trace, trace[1:]))
        assert ports == ["COM3"]
        assert not (folder / "DO2Pulses.csv").exists()
        assert not (folder / "P1Pulses.csv").exists()
        assert not list(folder.glob("*.avi"))  # fake capture never writes video
        for channel in channels:
            assert (folder / f"CameraPulses_cam{channel}.csv").exists()
        if channels == (1,):
            assert not (folder / "CameraPulses_cam0.csv").exists()
        if program == "aud_response":
            assert Counter(r["sound_index"] for r in rows(folder / "sounds.csv")) == {"2": 2, "3": 1}
            assert not rows(folder / "P0Pulses.csv")
        assert not any(w[2] in (34, 35) and int.from_bytes(w[5:7], "little") & 0x1010 for w in wire.writes)
        assert wire.pulse_mask == wire.original_mask
    finally:
        controller.shutdown()
        wire.close()


@pytest.mark.parametrize("sync", [False, True])
def test_hit_target_reward_masks_and_continuous_stream(tmp_path, sync):
    sound = TaskSoundWire()
    wire = TaskWire(sound, lick=True)
    controller, _ = controller_for(wire, sound)
    settings = task_settings(tmp_path, percentage_go_trials=100, session_stop_mode="hit_trials",
        number_of_trials=1, number_of_hit_trials=3, reward_sync_pulse_enabled=sync, go_response_window=0.2)
    try:
        assert controller.start_recording(settings)
        folder, summary = wait_done(controller, tmp_path)
        assert summary["trials"]["rewarded_hits"] == 3
        assert len(rows(folder / "ResponseStat.csv")) == 3
        assert len(rows(folder / "P0Pulses.csv")) == 3
        highs = [int.from_bytes(w[5:7], "little") for w in wire.writes if w[2] == Reg.OUTPUT_SET]
        assert highs == [8] * 3
        assert (folder / "DO3Pulses.csv").exists()
        assert all(r["pulse_type"] in ("start", "periodic", "stop") for r in rows(folder / "DO3Pulses.csv"))
        assert wire.reset_count == 0
        trace = rows(folder / "PiezoTrace.csv")
        rewards = rows(folder / "P0Pulses.csv")
        assert float(trace[0]["harp_elapsed_s"]) < float(rewards[0]["rising_host_elapsed_s"])
        assert float(trace[-1]["harp_elapsed_s"]) > float(rewards[-1]["falling_host_elapsed_s"])
    finally:
        controller.shutdown()
        wire.close()


@pytest.mark.parametrize("graceful", [False, True])
@pytest.mark.parametrize("phase", ["ITI", "NoGo", "FalseAlarm"])
def test_stop_during_behavioral_phases(tmp_path, graceful, phase):
    sound = TaskSoundWire()
    wire = TaskWire(sound, lick=phase == "FalseAlarm")
    controller, _ = controller_for(wire, sound)
    settings = task_settings(tmp_path, iti_lower=0.12, iti_upper=0.12, nogo_response_window=0.15,
                             number_of_trials=100, response_timeout=0.2, post_session_capture_s=0.05)
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: controller.harp_snapshot().get("trials", {}).get("state") == phase, timeout=4)
        requested = time.perf_counter()
        if graceful:
            assert controller.finish_current_trial()
            assert not controller.manual_reward()
        else:
            assert controller.stop_recording()
        folder, summary = wait_done(controller, tmp_path)
        assert summary["trials"]["completed_trials"] == int(graceful)
        assert summary["trials"]["aborted_trials"] == int(not graceful)
        assert all(b["end"] is not None for b in summary["trials"]["trial_bounds"].values())
        assert len(rows(folder / "ResponseStat.csv")) == int(graceful)
        assert rows(folder / "Trials.csv")[0]["status"] == ("completed" if graceful else "aborted")
        states = rows(folder / "GoTone_StateTransitions.csv")
        assert any(r["state_id"] == "PostSessionCapture" for r in states) == graceful
        if phase == "FalseAlarm" and graceful:
            stamps = {r["state_id"]: float(r["elapsed_time_s"]) for r in states}
            assert "Penalty" in stamps
            # FalseAlarm is sample-timed; timeout duration is host-timed.
            assert time.perf_counter() - requested >= 0.2
        assert not any(wire.levels.values())
    finally:
        controller.shutdown()
        wire.close()


@pytest.mark.parametrize("failure", ["no_samples", "stall", "reader", "csv", "binary", "sound", "reward"])
def test_task_failures_stop_and_finalize(tmp_path, failure):
    sound = TaskSoundWire()
    wire = TaskWire(sound, lick=failure == "reward")
    controller, _ = controller_for(wire, sound)
    settings = task_settings(tmp_path, number_of_trials=100, percentage_go_trials=100, go_response_window=0.2)
    if failure == "no_samples":
        wire.streaming = False
    if failure == "sound":
        sound.drop_play = True
    if failure == "reward":
        wire.fault = "high_ack"
    try:
        assert controller.start_recording(settings)
        if failure in ("stall", "reader", "csv", "binary"):
            wait_until(lambda: controller.harp_snapshot().get("trials", {}).get("current_trial", 0) > 0, timeout=3)
            if failure == "stall":
                wire.streaming = False
            elif failure == "reader":
                wire.reader_fail = True
            else:
                class BadWriter:
                    def write(self, *args):
                        raise OSError("disk full")
                    writerow = write
                    def close(self):
                        pass
                if failure == "csv":
                    controller._harp._piezo_writer = BadWriter()
                else:
                    controller._harp._raw_piezo_file.close()
                    controller._harp._raw_piezo_file = BadWriter()
        folder, summary = wait_done(controller, tmp_path)
        assert summary["result"] == "error"
        assert summary["trials"]["error"]
        assert not any(wire.levels.values())
        if failure == "sound":
            assert len([f for f in sound.writes if f[2] == 32]) == 1
        if failure == "no_samples":
            assert not [f for f in sound.writes if f[2] == 32]
    finally:
        controller.shutdown()
        wire.close()


def test_import_once_preserves_shared_setup_and_legacy_files(tmp_path):
    legacy = tmp_path / "legacy"
    for name in ("gonogo_task", "aud_response_task"):
        folder = legacy / name
        folder.mkdir(parents=True)
        (folder / "last_session.json").write_text(json.dumps({"subject_id": name, "reward_pulse_period_ms": 42,
            "reward_sync_do": 2, "save_video": False, "behavior_port": "COM99", "camera_roi": []}))
    protocols = legacy / "aud_response_task" / "protocols.json"
    protocols.write_text(json.dumps({"Chords": {"sound_spec": "2:8, 3:8"}}))
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"save_video": True, "behavior_port": "COM5"}))
    settings = load_settings(settings_path, legacy_root=legacy)
    assert settings.gonogo.reward_pulse_period_ms == settings.aud_response.reward_pulse_period_ms == 42
    assert settings.aud_response.reward_sync_do == 3
    assert settings.save_video and settings.behavior_port == "COM5"
    assert settings.auditory_protocols == {"Chords": "2:8, 3:8"}
    protocols.write_text("{}")
    assert load_settings(settings_path, legacy_root=legacy) == settings
    original = json.loads((legacy / "aud_response_task" / "last_session.json").read_text())
    assert original["reward_sync_do"] == 2


@pytest.mark.parametrize("change", [{"number_of_trials": 1.2}, {"iti_lower": "bad"},
    {"percentage_go_trials": 101}, {"session_stop_mode": "bad"},
    {"session_stop_mode": "hit_trials", "percentage_go_trials": 0}, {"go_sound_index": 256}])
def test_invalid_behavioral_settings_rejected(tmp_path, change):
    assert task_settings(tmp_path, **change).validate()


def test_piezo_required_and_folder_collision(tmp_path):
    settings = task_settings(tmp_path)
    assert dataclasses.replace(settings, piezo=dataclasses.replace(settings.piezo, enabled=False)).validate()
    first, second = RecordingSession(settings), RecordingSession(settings)
    assert first.folder != second.folder


@pytest.mark.parametrize("spec", ["", "2:-1", "256:1", "2:0", "2:1:1"])
def test_invalid_sound_spec(spec):
    with pytest.raises(ValueError):
        parse_sound_spec(spec)


def test_detector_peak_baseline_and_debounce():
    detector = PiezoDetector(75)
    detector.sample(0, 1.0)
    def detect(stamp, voltage, timeout=0.04):
        timer = threading.Timer(0.005, lambda: detector.sample(stamp, voltage))
        timer.start()
        try:
            return detector.wait(0.1, timeout, lambda: None)
        finally:
            timer.join()
    assert detect(0.1, 1.3) == 0.1
    assert detect(0.12, 1.0) is None
    assert detect(0.20, 0.7) == 0.20


def test_manual_reward_serialization_and_natural_sound_during_tail(tmp_path):
    sound = TaskSoundWire()
    wire = TaskWire(sound)
    controller, _ = controller_for(wire, sound)
    settings = task_settings(tmp_path, "aud_response", sound_spec="2:1", tone_duration=0.3,
                             reward_pulse_period_ms=100, post_session_capture_s=0.2)
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: controller.harp_snapshot().get("trials", {}).get("state") == "Tone", timeout=3)
        assert controller.manual_reward()
        assert not controller.manual_reward()
        assert controller.finish_current_trial()
        wait_until(lambda: controller.harp_snapshot().get("trials", {}).get("state") == "post_trial", timeout=3)
        assert not controller.manual_reward()
        # Stop is sent at finalization, not at the beginning of the recording tail.
        play_index = next(i for i, f in enumerate(sound.writes) if f[2] == 32)
        assert not any(f[2] == 33 for f in sound.writes[play_index + 1:])
        folder, summary = wait_done(controller, tmp_path)
        assert summary["trials"]["manual_rewards"] == 1
        assert summary["trials"]["rewarded_hits"] == 0
        assert len(rows(folder / "P0Pulses.csv")) == 1
        assert any(r["trial"] == "0" and r["state_id"] == "ManualReward" for r in rows(folder / "StateTransitions.csv"))
    finally:
        controller.shutdown()
        wire.close()


@pytest.mark.parametrize("sync", [False, True])
def test_reward_test_shares_preview_reader_without_reset(tmp_path, sync):
    sound = TaskSoundWire()
    wire = TaskWire(sound)
    controller, _ = controller_for(wire, sound)
    settings = task_settings(tmp_path, reward_sync_pulse_enabled=sync)
    try:
        assert controller.start_preview(settings)
        wait_state(controller, ControllerState.PREVIEWING)
        wait_until(lambda: controller.piezo_snapshot()["sample_count"] > 3)
        original_harp = controller._harp
        before_count, before_reset = controller.piezo_snapshot()["sample_count"], wire.reset_count
        mark = len(wire.writes)
        assert controller.test_reward(settings)
        wait_state(controller, ControllerState.PREVIEWING)
        assert controller._harp is original_harp
        wait_until(lambda: controller.piezo_snapshot()["sample_count"] > before_count)
        assert wire.reset_count == before_reset
        assert wire.pulse_mask == wire.original_mask
        highs = [int.from_bytes(w[5:7], "little") for w in wire.writes[mark:] if w[2] == Reg.OUTPUT_SET]
        assert highs == [8]
        assert not list(tmp_path.rglob("*.csv"))
    finally:
        controller.shutdown()
        wire.close()


def test_stop_during_reward_prevents_high_retries(tmp_path):
    sound = TaskSoundWire()
    wire = TaskWire(sound, lick=True)
    wire.fault = "high_ack"
    controller, _ = controller_for(wire, sound)
    settings = task_settings(tmp_path, percentage_go_trials=100, go_response_window=0.2)
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: wire.levels[0], timeout=3)
        assert controller.stop_recording()
        folder, summary = wait_done(controller, tmp_path)
        highs = [w for w in wire.writes if w[2] == Reg.OUTPUT_SET]
        assert len(highs) == 1
        assert not any(wire.levels.values())
        assert not rows(folder / "ResponseStat.csv")
        assert summary["trials"]["rewarded_hits"] == 0
    finally:
        controller.shutdown()
        wire.close()


@pytest.mark.parametrize("phase_type", ["gonogo", "aud_response"])
def test_iti_guard_penalty_and_sample_times(monkeypatch, phase_type):
    from two_camera.behavior import gonogo_engine, auditory_engine
    module = gonogo_engine if phase_type == "gonogo" else auditory_engine
    clock = [0.0]
    samples = iter([1.0, 4.0, None])
    def wait_response(threshold, timeout):
        stamp = next(samples, None)
        if stamp is None:
            clock[0] += timeout
        else:
            clock[0] = stamp
        return stamp
    def wait(duration):
        clock[0] += duration
    states, sounds = [], []
    hw = SimpleNamespace(check=lambda: None, wait=wait, wait_for_lick_response=wait_response,
        play_sound=sounds.append, latest_harp_elapsed=lambda: clock[0], deliver_reward=lambda _: None)
    log = SimpleNamespace(log_state=lambda trial, state, stamp, **kw: states.append((state, stamp)), log_sound=lambda *args, **kw: None)
    monkeypatch.setattr(module, "time", SimpleNamespace(perf_counter=lambda: clock[0]))
    monkeypatch.setattr(module, "random", SimpleNamespace(uniform=lambda lo, hi: lo))
    cls = GoNoGoSettings if phase_type == "gonogo" else AuditoryResponseSettings
    p = dataclasses.replace(cls(), iti_lower=5, iti_upper=5, penalty_lower=2, penalty_upper=2)
    engine = module.TrialPhases(p, hw, log, EventBus(), 0)
    rec = engine._run_one_trial(1) if phase_type == "gonogo" else engine._run_one_trial(1, 2)
    assert rec.penalty_duration == 2
    assert rec.iti_duration == 7
    assert [(state, stamp) for state, stamp in states if state == "Lick"] == [("Lick", 1.0), ("Lick", 4.0)]


def test_performance_name_cannot_overwrite_task_data():
    assert dataclasses.replace(GoNoGoSettings(), performance_plot_filename="sounds.png").validate()


@pytest.mark.parametrize("phase", ["Tone", "post_trial"])
def test_immediate_stop_during_sound_or_tail(tmp_path, phase):
    sound = TaskSoundWire()
    wire = TaskWire(sound)
    controller, _ = controller_for(wire, sound)
    settings = task_settings(tmp_path, "aud_response", sound_spec="2:1, 3:0", tone_duration=0.3,
                             post_session_capture_s=10)
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: controller.harp_snapshot().get("trials", {}).get("state") == phase, timeout=3)
        wait_until(lambda: controller.harp_snapshot().get("trials", {}).get("counts", {}).get("Sound 2") == 1)
        started = time.perf_counter()
        assert controller.stop_recording()
        folder, summary = wait_done(controller, tmp_path)
        assert time.perf_counter() - started < 2
        assert summary["trials"]["completed_trials"] == int(phase == "post_trial")
        assert summary["trials"]["counts"] == {"Sound 2": 1, "Sound 3": 0}
        assert sound.closed and wire.closed
    finally:
        controller.shutdown()
        wire.close()


def test_repeated_sessions_and_shutdown_finish_files(tmp_path):
    from two_camera.controller import RecordingController
    from two_camera.sound import SoundCard
    from .test_controller import FakeCapture
    pairs = []
    def harp_factory(*args, **kwargs):
        sound = TaskSoundWire()
        wire = TaskWire(sound)
        pairs.append((wire, sound))
        return HarpCameraController(*args, **kwargs, serial_factory=lambda *a, **k: wire)
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=harp_factory,
        sound_factory=lambda port: SoundCard(port, serial_factory=lambda *a, **k: pairs[-1][1]))
    try:
        settings = task_settings(tmp_path, "aud_response", sound_spec="2:1")
        assert controller.start_recording(settings)
        wait_done(controller, tmp_path)
        second = dataclasses.replace(settings, aud_response=dataclasses.replace(settings.aud_response, tone_duration=10))
        assert controller.start_recording(second)
        wait_until(lambda: controller.harp_snapshot().get("trials", {}).get("state") == "Tone", timeout=3)
        assert controller.shutdown()
        summaries = [json.loads(p.read_text()) for p in tmp_path.rglob("recording_summary.json")]
        assert len(summaries) == 2
        assert {s["result"] for s in summaries} == {"completed", "application_closed"}
        assert all(wire.closed and sound.closed for wire, sound in pairs)
        assert sum(s["trials"]["aborted_trials"] for s in summaries) == 1
    finally:
        controller.shutdown()
        for wire, _ in pairs:
            wire.close()


def test_sound_failure_before_camera_arm_rolls_back(tmp_path):
    from .test_controller import FakeCapture
    sound = TaskSoundWire()
    wire = TaskWire(sound)
    class FailingSound:
        def __init__(self, port):
            pass
        def open(self, **kwargs):
            raise IOError("sound unavailable")
        def close(self):
            pass
        @property
        def diagnostics(self):
            return {"error": "sound unavailable"}
    from two_camera.controller import RecordingController
    FakeCapture.instances.clear()
    controller = RecordingController(camera_factory=FakeCapture,
        harp_factory=lambda *a, **kw: HarpCameraController(*a, **kw, serial_factory=lambda *a, **kw: wire),
        sound_factory=FailingSound)
    settings = task_settings(tmp_path)
    settings = dataclasses.replace(settings, cameras=RecorderSettings().cameras)
    try:
        assert controller.start_recording(settings)
        folder, summary = wait_done(controller, tmp_path)
        assert summary["result"] == "startup_failed"
        assert not FakeCapture.instances[-1].started
        assert wire.closed and not any(wire.levels.values())
    finally:
        controller.shutdown()
        wire.close()


@pytest.mark.parametrize("stage", ["board", "camera"])
def test_stop_during_startup_prevents_triggers_and_trials(tmp_path, stage):
    from two_camera.controller import RecordingController
    from two_camera.sound import SoundCard
    from .test_controller import FakeCapture
    entered, release = threading.Event(), threading.Event()
    sound = TaskSoundWire()
    wire = TaskWire(sound)
    original_mask = wire.pulse_mask
    class SlowHarp(HarpCameraController):
        def open(self, **kwargs):
            super().open(**kwargs)
            if stage == "board":
                entered.set()
                assert release.wait(5)
    class SlowCapture(FakeCapture):
        def start(self, *args, **kwargs):
            super().start(*args, **kwargs)
            if stage == "camera":
                entered.set()
                assert release.wait(5)
    controller = RecordingController(camera_factory=SlowCapture,
        harp_factory=lambda *a, **kw: SlowHarp(*a, **kw, serial_factory=lambda *a, **kw: wire),
        sound_factory=lambda port: SoundCard(port, serial_factory=lambda *a, **kw: sound))
    settings = dataclasses.replace(task_settings(tmp_path), cameras=RecorderSettings().cameras)
    try:
        assert controller.start_recording(settings)
        assert entered.wait(3)
        assert controller.state == ControllerState.STARTING_RECORDING
        assert controller.stop_recording()
        release.set()
        folder, summary = wait_done(controller, tmp_path)
        assert summary["result"] == "startup_cancelled"
        assert not summary["error"]
        assert not any(f[2] in (Reg.START_CAMERAS, Reg.OUTPUT_SET) for f in wire.writes)
        assert not any(f[2] == 32 for f in sound.writes)
        assert wire.closed and wire.pulse_mask == original_mask
        assert FakeCapture.instances[-1].stopped
        if (folder / "Trials.csv").exists():
            assert rows(folder / "Trials.csv") == []
    finally:
        release.set()
        controller.shutdown()
        wire.close()


def test_behavioral_sound_idle_mute_and_legacy_frequency_value():
    from two_camera.sound import SoundCard
    wire = TaskSoundWire()
    card = SoundCard("COM3", serial_factory=lambda *a, **k: wire)
    card.open(t0=time.perf_counter())
    card.configure_behavioral(attenuation_db=7, idle_mute=True, idle_attenuation_db=130)
    cancel = threading.Event()
    card.trigger(32, cancel, attenuation_db=7, idle_mute=True)
    assert len([f for f in wire.writes if f[2] == 32]) == 1
    card.close()
    # Closing cancels the background mute and leaves both channels at working level.
    attenuation = [int.from_bytes(f[5:7], "little") for f in wire.writes if f[2] in (34, 35)]
    assert attenuation[-2:] == [70, 70]
    assert wire.closed


@pytest.mark.parametrize("go,catch,lick,outcome,rewards", [
    (True, False, True, "Hit", 1), (True, False, False, "Miss", 0),
    (False, False, True, "FalseAlarm", 0), (False, False, False, "CorrectRejection", 0),
    (True, True, True, "CatchHit", 0), (True, True, False, "CatchMiss", 0),
    (False, True, True, "CatchHit", 0), (False, True, False, "CatchMiss", 0)])
def test_source_outcomes_and_sound_choices(go, catch, lick, outcome, rewards):
    from two_camera.behavior.gonogo_records import TrialRecord, TrialType
    sounds, delivered, states = [], [], []
    hw = SimpleNamespace(check=lambda: None, play_sound=sounds.append, deliver_reward=delivered.append,
                         wait=time.sleep, latest_harp_elapsed=lambda: 0.1)
    log = SimpleNamespace(log_state=lambda trial, state, *a, **k: states.append(state), log_sound=lambda *a, **k: None)
    p = dataclasses.replace(GoNoGoSettings(), response_timeout=0.001, punishment_tone_enabled=True, punishment_sound_index=16)
    engine = TrialPhases(p, hw, log, EventBus(), time.perf_counter())
    rec = TrialRecord(trial_index=1, trial_type=TrialType.GO if go else TrialType.NOGO,
                      is_catch=catch, iti_duration=0, penalty_duration=0, timestamp=0)
    classify = engine._classify_go_response if go else engine._classify_nogo_response
    classify(1, rec, 0.1 if lick else None)
    assert rec.response.value == outcome
    assert len(delivered) == rewards
    assert ("Lick" in states) == lick
    assert sounds == ([31] if outcome == "Hit" else [16] if outcome == "FalseAlarm" else [])
