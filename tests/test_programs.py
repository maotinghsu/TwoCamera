"""Program tests use simulated serial ports only; no hardware is opened."""

from __future__ import annotations

import csv
import dataclasses
import json
import threading
import time

import pytest

from two_camera.controller import ControllerState, RecordingController
from two_camera.harp import HarpCameraController, Reg, PayloadType, build_harp_message
from two_camera.settings import (
    RecorderSettings, TrialSettings, PROGRAM_ALIGNMENT, PROGRAM_P1, PROGRAM_SOUND,
    save_settings, load_settings,
)
from two_camera.sound import SoundCard, SOUND_COLUMNS
from two_camera.trials import TRIAL_COLUMNS, TrialCoordinator
from .test_controller import FakeCapture, wait_state
from .test_harp import FakeSerial, wait_until, timestamped_analog_event


class BehaviorWire(FakeSerial):
    def __init__(self):
        super().__init__()
        self.levels = {1: False, 2: False, 3: False}
        self.edges = []
        self.pulse_mask = 0x1018  # P0 + P1 + DO2; only P1 may be modified.
        self.fail = None
        self.drop = None

    def write(self, data):
        frame = bytes(data)
        if frame[2] == Reg.OUTPUT_PULSE_ENABLE:
            self.writes.append(frame)
            if self.drop == "config":
                return len(frame)
            if frame[0] == 2:
                self.pulse_mask = int.from_bytes(frame[5:7], "little")
            self.push(build_harp_message(frame[0], Reg.OUTPUT_PULSE_ENABLE, PayloadType.U16, self.pulse_mask))
            return len(frame)
        if frame[2] in (Reg.OUTPUT_SET, Reg.OUTPUT_CLEAR):
            mask = int.from_bytes(frame[5:7], "little")
            channel = {0x10: 1, 0x1000: 2, 0x2000: 3}[mask]
            high = frame[2] == Reg.OUTPUT_SET
            if self.drop == (channel, high):
                self.writes.append(frame)
                return len(frame)
            if self.fail == (channel, high):
                self.fail = None
                raise IOError("simulated trial edge failure")
            if self.levels[channel] != high:
                self.edges.append((channel, high, time.perf_counter()))
            self.levels[channel] = high
        return super().write(frame)


class SoundWire(FakeSerial):
    def __init__(self):
        super().__init__()
        self.edges = []
        self.playing = False
        self.drop_play = False
        self.drop_stop = False
        self.corrupt_prefix = False

    def write(self, data):
        frame = bytes(data)
        self.writes.append(frame)
        assert frame[2] in (32, 33)  # Never change attenuation or other settings.
        if frame[2] == 32 and self.drop_play or frame[2] == 33 and self.drop_stop:
            return len(frame)
        self.playing = frame[2] == 32
        self.edges.append((self.playing, time.perf_counter()))
        self.push((b"\x02\x7d\x99" if self.corrupt_prefix else b"") + frame)
        return len(frame)


def program_settings(tmp_path, program=PROGRAM_P1, **changes):
    base = RecorderSettings()
    profile = TrialSettings(initial_delay_s=0.04, total_trials=2, iti_min_s=0.03,
                            iti_max_s=0.03, syringe_offset_s=0.02,
                            syringe_width_s=0.09, post_trial_s=0.15)
    values = dict(data_root=str(tmp_path), subject_id="program", session_name="fake",
                  program=program, do2_enabled=True, do3_enabled=True,
                  p1_trials=profile, sound_trials=profile, p1_pulse_width_ms=25,
                  sound_duration_s=0.04, do3_pulse_width_ms=30, do3_interval_s=0.1,
                  cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras))
    values.update(changes)
    return dataclasses.replace(base, **values)


def controller_for(wire, sound_wire=None, **options):
    sound_ports = []
    def harp_factory(*args, **kwargs):
        return HarpCameraController(*args, **kwargs, serial_factory=lambda *a, **k: wire,
                                    clear_reply_timeout_s=0.05)
    def sound_factory(port):
        sound_ports.append(port)
        assert port == "COM3"
        assert sound_wire is not None, "Sound Card must not open in other programs"
        return SoundCard(port, serial_factory=lambda *a, **k: sound_wire, reply_timeout_s=0.1)
    return RecordingController(camera_factory=FakeCapture, harp_factory=harp_factory,
                               sound_factory=sound_factory, **options), sound_ports


def rows(path, fields=None):
    with path.open(newline="") as fh:
        reader = csv.DictReader(fh)
        if fields is not None:
            assert reader.fieldnames == fields
        assert "pulse_index" not in reader.fieldnames
        assert "frame_index" not in reader.fieldnames
        return list(reader)


def finished(tmp_path):
    path = next(tmp_path.rglob("recording_summary.json"))
    return path.parent, json.loads(path.read_text())


def test_profiles_legacy_migration_and_persistence(tmp_path):
    legacy = RecorderSettings.from_dict({"do2_enabled": True, "do2_single_width_s": 8.5})
    assert legacy.program == PROGRAM_ALIGNMENT
    assert legacy.p1_trials.syringe_width_s == legacy.sound_trials.syringe_width_s == 8.5
    assert legacy.p1_trials.total_trials == 1
    settings = dataclasses.replace(legacy, program=PROGRAM_SOUND,
        p1_trials=dataclasses.replace(legacy.p1_trials, total_trials=7),
        sound_trials=dataclasses.replace(legacy.sound_trials, syringe_offset_s=-3, post_trial_s=5))
    save_settings(settings, tmp_path / "settings.json")
    assert load_settings(tmp_path / "settings.json") == settings


@pytest.mark.parametrize("change", [
    {"iti_min_s": 8, "iti_max_s": 7}, {"initial_delay_s": float("nan")},
    {"total_trials": 0}, {"total_trials": 1.5}, {"syringe_width_s": 0},
    {"syringe_offset_s": float("inf")}, {"post_trial_s": 0.01},
])
def test_trial_validation(tmp_path, change):
    settings = program_settings(tmp_path)
    assert not settings.validate()
    bad = dataclasses.replace(settings, p1_trials=dataclasses.replace(settings.p1_trials, **change))
    assert bad.validate()
    assert not dataclasses.replace(bad, program=PROGRAM_ALIGNMENT).validate()


def test_only_relevant_program_settings_are_validated(tmp_path):
    settings = program_settings(tmp_path, sound_id=32, sound_port="COM5", duration_s=-1)
    assert not settings.validate()
    assert dataclasses.replace(settings, program=PROGRAM_SOUND).validate()
    profile = dataclasses.replace(settings.p1_trials, syringe_width_s=-1, syringe_offset_s=float("nan"))
    assert not dataclasses.replace(settings, p1_trials=profile, do2_enabled=False).validate()


@pytest.mark.parametrize("high, expected", [
    (True, "02 06 22 ff 02 10 00 3b"), (False, "02 06 23 ff 02 10 00 3c")])
def test_p1_exact_supply_bytes(high, expected):
    assert HarpCameraController._output_frame(1, active=high) == bytes.fromhex(expected)


@pytest.mark.parametrize("program", [PROGRAM_P1, PROGRAM_SOUND])
@pytest.mark.parametrize("offset", [-0.04, 0, 0.04])
def test_complete_paired_trials_shared_clock_offsets_tail_and_do3(tmp_path, program, offset):
    settings = program_settings(tmp_path, program)
    profile = dataclasses.replace(settings.trial_settings, syringe_offset_s=offset)
    settings = dataclasses.replace(settings, p1_trials=profile, sound_trials=profile, duration_s=1)
    wire, sound_wire = BehaviorWire(), SoundWire()
    controller, ports = controller_for(wire, sound_wire)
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
        assert summary["trials"]["aborted_trials"] == 0
        assert summary["piezo"]["sample_count"] == 100
        assert wire.reset_count == resets
        assert len(rows(folder / "DO2Pulses.csv")) == 2
        trials = rows(folder / "Trials.csv", TRIAL_COLUMNS)
        assert len(trials) == 2
        assert float(trials[1]["start_host_elapsed_s"]) - float(trials[0]["end_host_elapsed_s"]) == pytest.approx(0.03, abs=0.04)
        assert float(trials[1]["preceding_iti_s"]) == 0.03
        syringe_rises = [t for c, high, t in wire.edges if c == 2 and high]
        stimulus_rises = ([t for c, high, t in wire.edges if c == 1 and high] if program == PROGRAM_P1
                           else [t for high, t in sound_wire.edges if high])
        assert len(stimulus_rises) == len(syringe_rises) == 2
        for syringe, stimulus in zip(syringe_rises, stimulus_rises):
            assert syringe - stimulus == pytest.approx(offset, abs=0.04)
        assert min(syringe_rises[0], stimulus_rises[0]) - origin == pytest.approx(0.04, abs=0.04)
        markers = rows(folder / "DO3Pulses.csv")
        assert markers[0]["pulse_type"] == "start"
        assert markers[-1]["pulse_type"] == "stop"
        assert any(r["pulse_type"] == "periodic" for r in markers)
        assert float(markers[-1]["falling_host_elapsed_s"]) - float(trials[-1]["end_host_elapsed_s"]) == pytest.approx(0.15, abs=0.04)
        assert (folder / "P1Pulses.csv").exists() is (program == PROGRAM_P1)
        assert (folder / "SoundPlayback.csv").exists() is (program == PROGRAM_SOUND)
        assert ports == (["COM3"] if program == PROGRAM_SOUND else [])
        if program == PROGRAM_SOUND:
            assert len(rows(folder / "SoundPlayback.csv", SOUND_COLUMNS)) == 2
            assert not any(c == 1 and high for c, high, _ in wire.edges)
        assert not any(wire.levels.values()) and not sound_wire.playing
        assert wire.pulse_mask == 0x1018
        assert not any(f[2] in (78, 79, 93, 95) for f in wire.writes)  # Piezo-only
    finally:
        assert controller.shutdown()


@pytest.mark.parametrize("program", [PROGRAM_P1, PROGRAM_SOUND])
def test_stimulus_only_ignores_syringe_offset_and_does_not_create_do2_log(tmp_path, program):
    settings = program_settings(tmp_path, program, do2_enabled=False, do3_enabled=False)
    profile = dataclasses.replace(settings.trial_settings, initial_delay_s=0, syringe_offset_s=-100,
                                  total_trials=1, post_trial_s=0)
    settings = dataclasses.replace(settings, p1_trials=profile, sound_trials=profile)
    wire, card = BehaviorWire(), SoundWire()
    controller, _ = controller_for(wire, card)
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: controller.state == ControllerState.IDLE and bool(list(tmp_path.rglob("recording_summary.json"))), timeout=4)
        folder, summary = finished(tmp_path)
        assert summary["trials"]["completed_trials"] == 1
        assert not (folder / "DO2Pulses.csv").exists()
        assert not (folder / "DO3Pulses.csv").exists()
        assert not any(c == 2 and high for c, high, _ in wire.edges)
    finally:
        controller.shutdown()


@pytest.mark.parametrize("program", [PROGRAM_P1, PROGRAM_SOUND])
@pytest.mark.parametrize("phase", ["waiting", "active", "iti", "post_trial"])
def test_manual_stop_and_closure_at_each_trial_phase(tmp_path, program, phase):
    settings = program_settings(tmp_path, program, p1_pulse_width_ms=300, sound_duration_s=0.3)
    profile = dataclasses.replace(settings.trial_settings, initial_delay_s=0.4 if phase == "waiting" else 0,
                                  syringe_width_s=0.3, iti_min_s=0.4, iti_max_s=0.4, post_trial_s=0.4)
    settings = dataclasses.replace(settings, p1_trials=profile, sound_trials=profile)
    wire, card = BehaviorWire(), SoundWire()
    controller, _ = controller_for(wire, card)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        wait_until(lambda: controller.harp_snapshot().get("trials", {}).get("state") == phase, timeout=4)
        started = time.perf_counter()
        if phase in ("waiting", "iti"):
            assert controller.stop_recording()
            wait_state(controller, ControllerState.IDLE, timeout=3)
        else:
            assert controller.shutdown()
        assert time.perf_counter() - started < 1.0
        folder, summary = finished(tmp_path)
        assert not any(wire.levels.values()) and not card.playing
        trial_rows = rows(folder / "Trials.csv")
        if phase == "waiting":
            assert trial_rows == []
        elif phase == "active":
            assert len(trial_rows) == 1 and trial_rows[0]["status"] == "aborted"
        elif phase == "iti":
            assert len(trial_rows) == 1
    finally:
        controller.shutdown()


@pytest.mark.parametrize("failure", ["p1", "syringe", "sound", "p1_ack", "sound_ack"])
def test_trial_failure_cancels_pair_and_safely_finalizes(tmp_path, failure):
    program = PROGRAM_SOUND if "sound" in failure else PROGRAM_P1
    wire, card = BehaviorWire(), SoundWire()
    settings = program_settings(tmp_path, program, p1_pulse_width_ms=500, sound_duration_s=0.5)
    profile = dataclasses.replace(settings.trial_settings, initial_delay_s=0.3, syringe_offset_s=0, syringe_width_s=0.5)
    settings = dataclasses.replace(settings, p1_trials=profile, sound_trials=profile)
    controller, _ = controller_for(wire, card)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        if failure == "p1": wire.fail = (1, True)
        if failure == "syringe": wire.fail = (2, True)
        if failure == "p1_ack": wire.drop = (1, True)
        if "sound" in failure: card.drop_play = True
        wait_state(controller, ControllerState.IDLE, timeout=4)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "error"
        assert summary["trials"]["error"]
        assert summary["trials"]["completed_trials"] == 0
        assert not any(wire.levels.values()) and not card.playing
        assert rows(folder / "Trials.csv")[-1]["status"] == "error"
        if program == PROGRAM_SOUND:
            assert sum(f[2] == 32 for f in card.writes) == 1  # Never replay unacknowledged audio.
    finally:
        controller.shutdown()


def test_shared_preview_p1_test_preserves_stream_and_restores_configuration():
    wire = BehaviorWire()
    harp = HarpCameraController("COM5", set(), None, piezo=RecorderSettings().piezo,
                                 serial_factory=lambda *a, **k: wire)
    try:
        harp.open(t0=time.perf_counter())
        resets = wire.reset_count
        wire.push(timestamped_analog_event(100, 0, (80, 0, 0)))
        result = harp.run_test_pulse(channel=1, width_s=0.025, stop_event=threading.Event())
        assert result["completed"]
        wait_until(lambda: harp.diagnostics["piezo"]["sample_count"] == 1)
        assert wire.pulse_mask == 0x1008
        assert wire.reset_count == resets
        assert [c for c, high, _ in wire.edges if high] == [1]
    finally:
        harp.close()
    assert wire.pulse_mask == 0x1018 and wire.closed


@pytest.mark.parametrize("program", [PROGRAM_P1, PROGRAM_SOUND])
def test_trial_csv_creation_failure_rolls_back_before_camera_arm(tmp_path, monkeypatch, program):
    import pathlib
    original = pathlib.Path.open
    def fail(path, *args, **kwargs):
        if path.name == "Trials.csv":
            raise OSError("trial CSV unavailable")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(pathlib.Path, "open", fail)
    wire, card = BehaviorWire(), SoundWire()
    controller, _ = controller_for(wire, card)
    try:
        assert controller.start_recording(program_settings(tmp_path, program))
        wait_until(lambda: controller.state == ControllerState.IDLE and bool(list(tmp_path.rglob("recording_summary.json"))), timeout=4)
        _, summary = finished(tmp_path)
        assert summary["result"] == "startup_failed"
        assert not any(high for _, high, _ in wire.edges)
        assert wire.closed and (card.closed or program == PROGRAM_P1)
    finally:
        controller.shutdown()


def test_sound_bytes_corrupt_recovery_and_truncation(tmp_path):
    wire = SoundWire()
    wire.corrupt_prefix = True
    card = SoundCard("COM3", serial_factory=lambda *a, **k: wire)
    stop = threading.Event()
    t0 = time.perf_counter() - 2
    card.open(t0=t0, path=tmp_path / "SoundPlayback.csv")
    timer = threading.Timer(0.03, stop.set)
    timer.start()
    try:
        result = card.play(29, 2, stop)
        assert not result["completed"]
        assert result["edges"][1] - result["edges"][0] < 0.2
        assert bytes.fromhex("02 06 20 ff 02 1d 00 46") in wire.writes
        assert bytes.fromhex("02 05 21 ff 01 00 28") in wire.writes
    finally:
        timer.join()
        card.close()
    saved = rows(tmp_path / "SoundPlayback.csv", SOUND_COLUMNS)
    assert saved[0]["status"] == "truncated"
    assert float(saved[0]["start_host_elapsed_s"]) >= 2


def test_random_iti_draws_are_logged_without_extra_final_draw(tmp_path):
    class FakeTrialHarp:
        def request_syringe_stop(self): pass
        def trial_pulse(self, channel):
            now = time.perf_counter()
            return {"completed": True, "edges": (now, now)}
    settings = program_settings(tmp_path, do2_enabled=False, do3_enabled=False)
    profile = dataclasses.replace(settings.p1_trials, initial_delay_s=0, total_trials=3,
                                  iti_min_s=0.01, iti_max_s=0.03, post_trial_s=0)
    settings = dataclasses.replace(settings, p1_trials=profile)
    draws, tails, errors = [], [], []
    def uniform(low, high):
        draws.append((low, high))
        return 0.02
    coordinator = TrialCoordinator(settings, FakeTrialHarp(), on_tail=tails.append,
                                   on_error=errors.append, uniform=uniform)
    t0 = time.perf_counter()
    coordinator.open_log(tmp_path / "Trials.csv", t0=t0)
    coordinator.start(origin=t0)
    wait_until(lambda: bool(tails))
    coordinator.close()
    assert draws == [(0.01, 0.03), (0.01, 0.03)] and not errors
    assert [float(row["preceding_iti_s"]) for row in rows(tmp_path / "Trials.csv")] == [0, 0.02, 0.02]


def test_p1_configuration_failure_stops_reader_and_releases_port(tmp_path):
    wire = BehaviorWire()
    wire.drop = "config"
    controller, _ = controller_for(wire)
    try:
        assert controller.start_recording(program_settings(tmp_path))
        wait_until(lambda: controller.state == ControllerState.IDLE and wire.closed, timeout=4)
        _, summary = finished(tmp_path)
        assert summary["result"] == "startup_failed"
        assert "configuration" in summary["error"]
        assert not any(wire.levels.values())
        writes_after_close = len(wire.writes)
        time.sleep(0.1)
        assert len(wire.writes) == writes_after_close
    finally:
        controller.shutdown()


def test_sound_open_failure_never_arms_camera(tmp_path):
    wire = BehaviorWire()
    capture_count = len(FakeCapture.instances)
    def fail_open(port):
        raise IOError("COM3 unavailable")
    controller = RecordingController(camera_factory=FakeCapture,
        harp_factory=lambda *a, **k: HarpCameraController(*a, **k, serial_factory=lambda *a, **k: wire),
        sound_factory=fail_open)
    settings = program_settings(tmp_path, PROGRAM_SOUND, cameras=RecorderSettings().cameras)
    try:
        assert controller.start_recording(settings)
        wait_until(lambda: controller.state == ControllerState.IDLE and wire.closed, timeout=4)
        assert not any(c.started for c in FakeCapture.instances[capture_count:])
        _, summary = finished(tmp_path)
        assert summary["result"] == "startup_failed"
        assert "COM3 unavailable" in summary["error"]
    finally:
        controller.shutdown()


def test_zero_delay_trial_not_postponed_by_do3_start_marker(tmp_path):
    settings = program_settings(tmp_path, do3_pulse_width_ms=200, do3_interval_s=1)
    settings = dataclasses.replace(settings, p1_trials=dataclasses.replace(settings.p1_trials,
        initial_delay_s=0, total_trials=1, syringe_offset_s=0, post_trial_s=0.5))
    wire = BehaviorWire()
    controller, _ = controller_for(wire)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        p1_start = next(t for c, high, t in wire.edges if c == 1 and high)
        marker_start = next(t for c, high, t in wire.edges if c == 3 and high)
        marker_end = next(t for c, high, t in wire.edges if c == 3 and not high)
        assert p1_start < marker_end
        assert abs(p1_start - marker_start) < 0.05
        wait_state(controller, ControllerState.IDLE, timeout=4)
    finally:
        controller.shutdown()


def test_preview_tests_and_repeated_recordings_are_mutually_exclusive(tmp_path):
    wires, cards, ports = [], [], []
    def make_harp(*args, **kwargs):
        wire = BehaviorWire()
        wires.append(wire)
        return HarpCameraController(*args, **kwargs, serial_factory=lambda *a, **k: wire)
    def make_sound(port):
        ports.append(port)
        card = SoundWire()
        cards.append(card)
        return SoundCard(port, serial_factory=lambda *a, **k: card)
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=make_harp, sound_factory=make_sound)
    settings = program_settings(tmp_path, PROGRAM_SOUND)
    try:
        assert controller.start_preview(settings)
        wait_state(controller, ControllerState.PREVIEWING)
        assert ports == []  # Preview alone never opens COM3.
        resets = wires[0].reset_count
        assert controller.test_p1_pulse("COM5", 0.05)
        assert not controller.test_sound("COM3", 29, 0.1, behavior_port="COM5")
        wait_state(controller, ControllerState.PREVIEWING)
        assert wires[0].reset_count == resets
        assert controller.test_sound("COM3", 29, 0.05, behavior_port="COM5")
        assert not controller.test_p1_pulse("COM5", 0.1)
        wait_state(controller, ControllerState.PREVIEWING)
        assert not wires[0].closed and cards[0].closed
        for _ in range(2):
            assert controller.start_recording(settings)
            wait_state(controller, ControllerState.RECORDING)
            assert not controller.test_sound("COM3", 29, 0.1, behavior_port="COM5")
            assert not controller.test_p1_pulse("COM5", 0.1)
            wait_state(controller, ControllerState.IDLE, timeout=4)
        assert len(list(tmp_path.rglob("recording_summary.json"))) == 2
        assert all(w.closed and not any(w.levels.values()) for w in wires)
        assert all(c.closed and not c.playing for c in cards)
    finally:
        controller.shutdown()


def test_runtime_trial_csv_failure_stops_all_outputs(tmp_path):
    class BrokenWriter:
        def writerow(self, row):
            raise OSError("trial disk failure")
    settings = program_settings(tmp_path)
    settings = dataclasses.replace(settings, p1_trials=dataclasses.replace(settings.p1_trials, initial_delay_s=0.25))
    wire = BehaviorWire()
    controller, _ = controller_for(wire)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING)
        controller._trials._writer = BrokenWriter()
        wait_state(controller, ControllerState.IDLE, timeout=4)
        _, summary = finished(tmp_path)
        assert summary["result"] == "error"
        assert "trial disk failure" in summary["trials"]["error"]
        assert not any(wire.levels.values()) and wire.closed
    finally:
        controller.shutdown()
