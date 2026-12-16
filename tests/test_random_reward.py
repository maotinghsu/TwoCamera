"""Random reward/infusion tests: all I/O uses simulated devices."""

import dataclasses
import threading
import time

import pytest

from two_camera.controller import ControllerState
from two_camera.harp import Reg, PayloadType, build_harp_message
from two_camera.outputs import PULSE_COLUMNS
from two_camera.settings import (
    PROGRAM_ALIGNMENT, PROGRAM_RANDOM_REWARD, RandomRewardSettings,
    RecorderSettings, save_settings, load_settings,
)
from two_camera.trials import TrialCoordinator
from .test_controller import wait_state
from .test_harp import FakeSerial, wait_until, timestamped_analog_event
from .test_programs import controller_for, finished, rows


class DeliveryWire(FakeSerial):
    def __init__(self, fault=None):
        super().__init__()
        self.levels = {0: False, 1: False, 2: False, 3: False}
        self.edges = []
        self.original_mask = self.pulse_mask = 0x0010
        self.registers[int(Reg.OUTPUT_PULSE_ENABLE)] = self.original_mask
        self.fault = fault
        self._hw_lock = threading.Lock()
        self._hw_timers: dict[int, threading.Timer] = {}

    def _cancel_hw_timer(self, channel: int) -> None:
        timer = self._hw_timers.pop(channel, None)
        if timer is not None:
            timer.cancel()

    def _expire_hw(self, channels: tuple[int, ...]) -> None:
        now = time.perf_counter()
        with self._hw_lock:
            for channel in channels:
                self._hw_timers.pop(channel, None)
                if self.levels.get(channel):
                    self.levels[channel] = False
                    self.edges.append((channel, False, now))

    def close(self):
        with self._hw_lock:
            for timer in set(self._hw_timers.values()):
                timer.cancel()
            self._hw_timers.clear()
        super().close()

    def write(self, data):
        frame = bytes(data)
        mask = int.from_bytes(frame[5:7], "little")
        if frame[2] == Reg.OUTPUT_PULSE_ENABLE:
            self.writes.append(frame)
            if frame[0] == 2:
                self.pulse_mask = mask
                self.registers[int(Reg.OUTPUT_PULSE_ENABLE)] = mask
                if self.fault == "config" and mask != self.original_mask:
                    return len(frame)
            self.push(build_harp_message(frame[0], Reg.OUTPUT_PULSE_ENABLE,
                                         PayloadType.U16, self.pulse_mask))
            return len(frame)
        if frame[2] in (Reg.OUTPUT_SET, Reg.OUTPUT_CLEAR):
            high = frame[2] == Reg.OUTPUT_SET
            delivery = bool(mask & 0x1008)
            if delivery and high and self.fault == "serial":
                self.fault = None
                raise IOError("simulated delivery write failure")
            now = time.perf_counter()
            pulse_regs = {0: int(Reg.PULSE_SUPPLY_PORT0), 1: int(Reg.PULSE_SUPPLY_PORT1), 2: int(Reg.PULSE_DO2), 3: int(Reg.PULSE_DO3)}
            by_ms: dict[int, list[int]] = {}
            with self._hw_lock:
                for channel, bit in ((0, 8), (1, 16), (2, 4096), (3, 8192)):
                    if mask & bit:
                        self._cancel_hw_timer(channel)
                        if self.levels[channel] != high:
                            self.edges.append((channel, high, now))
                        self.levels[channel] = high
                        if high and (self.pulse_mask & bit):
                            ms = max(1, int(self.registers.get(pulse_regs[channel], 100)))
                            by_ms.setdefault(ms, []).append(channel)
                for ms, channels in by_ms.items():
                    ch_tuple = tuple(channels)
                    timer = threading.Timer(ms / 1000.0, self._expire_hw, args=(ch_tuple,))
                    timer.daemon = True
                    for channel in ch_tuple:
                        self._hw_timers[channel] = timer
                    timer.start()
            if delivery and ((high and self.fault in ("high_ack", "split_ack")) or
                            (not high and self.fault == "clear_ack")):
                self.writes.append(frame)
                return len(frame)
        return super().write(frame)


def reward_settings(tmp_path, output="p0", **profile_changes):
    profile = RandomRewardSettings(output=output, initial_delay_s=0.04, total_trials=2,
                                   p0_width_ms=70, do2_width_s=0.07,
                                   iti_min_s=0.03, iti_max_s=0.03, post_trial_s=0.04)
    base = RecorderSettings()
    return dataclasses.replace(
        base, data_root=str(tmp_path), program=PROGRAM_RANDOM_REWARD,
        random_reward=dataclasses.replace(profile, **profile_changes),
        # Hidden legacy fields must not affect this program or its validation.
        do2_enabled=False, do3_enabled=False, duration_s=1,
        do3_pulse_width_ms=500, do3_interval_s=0.1,
        cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras),
    )


def wait_finished(controller, tmp_path):
    wait_until(lambda: controller.state == ControllerState.IDLE and
               bool(list(tmp_path.rglob("recording_summary.json"))), timeout=5)
    return finished(tmp_path)


def test_defaults_legacy_and_profile_round_trip(tmp_path):
    legacy = RecorderSettings.from_dict({"do2_single_width_s": 9})
    assert legacy.program == PROGRAM_ALIGNMENT
    assert legacy.random_reward == RandomRewardSettings()
    settings = reward_settings(tmp_path, "do2", p0_width_ms=123, do2_width_s=1.234)
    save_settings(settings, tmp_path / "settings.json")
    assert load_settings(tmp_path / "settings.json") == settings
    assert settings.random_reward.width_s == 1.234
    assert dataclasses.replace(settings.random_reward, output="p0").width_s == 0.123


@pytest.mark.parametrize("change", [
    {"output": "both"}, {"total_trials": 0}, {"total_trials": 1.5}, {"total_trials": True},
    {"iti_min_s": 8, "iti_max_s": 7}, {"iti_min_s": -1}, {"iti_max_s": float("inf")},
    {"initial_delay_s": float("nan")}, {"post_trial_s": -1},
    {"p0_width_ms": 0}, {"p0_width_ms": 60001}, {"do2_width_s": 0},
])
def test_profile_validation(tmp_path, change):
    settings = reward_settings(tmp_path)
    assert not settings.validate()
    assert dataclasses.replace(settings, random_reward=dataclasses.replace(settings.random_reward, **change)).validate()


@pytest.mark.parametrize("output,mask,filename", [("p0", 0x0008, "P0Pulses.csv"),
                                                 ("do2", 0x1000, "DO2Pulses.csv")])
def test_complete_trials_use_combined_edges_and_matching_logs(tmp_path, output, mask, filename):
    wire = DeliveryWire()
    controller, ports = controller_for(wire)
    settings = reward_settings(tmp_path, output)
    channel = settings.random_reward.channel
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        origin = controller._recording_started_perf
        assert wire.pulse_mask == wire.original_mask | mask
        wire.push(timestamped_analog_event(100, 0, (80, 0, 0)))
        folder, summary = wait_finished(controller, tmp_path)
        assert summary["result"] == "completed"
        assert summary["trials"]["completed_trials"] == 2
        assert summary["trials"]["requested"]["output"] == output
        assert summary["piezo"]["sample_count"] == 1
        assert not ports and wire.closed and not any(wire.levels.values())
        assert wire.pulse_mask == wire.original_mask
        delivery = rows(folder / filename, PULSE_COLUMNS)
        assert [r["pulse_type"] for r in delivery] == ["single", "single"]
        assert not (folder / "DO3Pulses.csv").exists()
        assert not (folder / ("DO2Pulses.csv" if output == "p0" else "P0Pulses.csv")).exists()
        assert not (folder / "P1Pulses.csv").exists()
        assert not (folder / "SoundPlayback.csv").exists()
        rises = [t for c, high, t in wire.edges if c == channel and high]
        falls = [t for c, high, t in wire.edges if c == channel and not high]
        assert not any(c == 3 for c, _, _ in wire.edges)
        assert rises[0] - origin == pytest.approx(0.04, abs=0.04)
        assert rises[1] - falls[0] == pytest.approx(0.03, abs=0.04)
        assert all(fall - rise == pytest.approx(0.07, abs=0.04) for rise, fall in zip(rises, falls))
        assert summary["duration_s"] >= falls[-1] - origin + 0.04
        high_frames = [f for f in wire.writes if f[2] == Reg.OUTPUT_SET]
        assert len(high_frames) == 2
        assert all(int.from_bytes(f[5:7], "little") == mask for f in high_frames)
        assert summary["do3"]["pulse_total"] == 0
        assert summary[output]["set_confirmation"]["confirmed"] == 2
    finally:
        controller.shutdown()


def test_duration_limit_ignored_and_zero_delays_supported(tmp_path):
    wire = DeliveryWire()
    controller, _ = controller_for(wire)
    try:
        assert controller.start_recording(reward_settings(tmp_path, initial_delay_s=0,
            post_trial_s=0, p0_width_ms=600, iti_min_s=0, iti_max_s=0))
        _, summary = wait_finished(controller, tmp_path)
        assert summary["trials"]["completed_trials"] == 2
        assert summary["duration_s"] >= 1.2  # Saved duration_s=1 must not truncate.
        assert summary["p0"]["pulse_total"] == 2
        assert summary["do3"]["pulse_total"] == 0
    finally:
        controller.shutdown()


@pytest.mark.parametrize("output", ["p0", "do2"])
@pytest.mark.parametrize("phase", ["waiting", "active", "iti", "post_trial"])
def test_stop_and_close_clear_pair_at_every_phase(tmp_path, output, phase):
    wire = DeliveryWire()
    controller, _ = controller_for(wire)
    settings = reward_settings(tmp_path, output, initial_delay_s=0.4 if phase == "waiting" else 0,
        p0_width_ms=400, do2_width_s=0.4, iti_min_s=0.4, iti_max_s=0.4, post_trial_s=0.4)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        wait_until(lambda: controller.harp_snapshot().get("trials", {}).get("state") == phase, timeout=4)
        if phase == "active":
            wait_until(lambda: wire.levels[settings.random_reward.channel])
        if phase in ("active", "post_trial"):
            assert controller.shutdown()
        else:
            assert controller.stop_recording()
        folder, summary = wait_finished(controller, tmp_path)
        assert not any(wire.levels.values()) and wire.pulse_mask == wire.original_mask
        saved = rows(folder / "Trials.csv")
        if phase == "waiting":
            assert saved == []
        elif phase == "active":
            assert len(saved) == 1 and saved[0]["status"] == "aborted"
            assert summary["trials"]["aborted_trials"] == 1
        elif phase == "iti":
            assert len(saved) == 1 and saved[0]["status"] == "completed"
        else:
            assert len(saved) == 2
        primary = "P0Pulses.csv" if output == "p0" else "DO2Pulses.csv"
        assert (folder / primary).exists()
        assert not (folder / "DO3Pulses.csv").exists()
    finally:
        controller.shutdown()


@pytest.mark.parametrize("fault", ["serial", "high_ack", "clear_ack", "config"])
def test_failures_abort_and_restore_configuration(tmp_path, fault):
    wire = DeliveryWire(fault if fault == "config" else None)
    controller, _ = controller_for(wire)
    try:
        cfg = (
            reward_settings(tmp_path, output="do2", do2_width_s=0.0705, initial_delay_s=0.2)
            if fault == "clear_ack"
            else reward_settings(tmp_path, initial_delay_s=0.2)
        )
        assert controller.start_recording(cfg)
        if fault != "config":
            wait_state(controller, ControllerState.RECORDING, timeout=4)
            wire.fault = fault
        _, summary = wait_finished(controller, tmp_path)
        assert summary["result"] == ("startup_failed" if fault == "config" else "error")
        assert not any(wire.levels.values()) and wire.closed
        assert wire.pulse_mask == wire.original_mask
        if fault in ("high_ack", "split_ack"):
            assert len([f for f in wire.writes if f[2] == Reg.OUTPUT_SET]) == 3
        if fault != "config":
            assert summary["trials"]["completed_trials"] == 0
            assert summary["trials"]["error"]
    finally:
        controller.shutdown()


def test_stop_prevents_retry_of_unacknowledged_high(tmp_path):
    wire = DeliveryWire("high_ack")
    controller, _ = controller_for(wire)
    try:
        assert controller.start_recording(reward_settings(tmp_path, initial_delay_s=0.1))
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        wait_until(lambda: wire.levels[0])
        assert controller.stop_recording()
        wait_finished(controller, tmp_path)
        assert len([f for f in wire.writes if f[2] == Reg.OUTPUT_SET]) == 1
        assert not any(wire.levels.values())
    finally:
        controller.shutdown()


def test_reader_failure_interrupts_delivery_and_camera_recording(tmp_path):
    wire = DeliveryWire()
    controller, _ = controller_for(wire)
    settings = dataclasses.replace(reward_settings(tmp_path, p0_width_ms=2000),
                                    cameras=RecorderSettings().cameras)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        wait_until(lambda: wire.levels[0])
        controller._harp.reader_error = "simulated reader failure"
        _, summary = wait_finished(controller, tmp_path)
        assert summary["result"] == "error"
        assert summary["trials"]["completed_trials"] == 0
        assert "reader failure" in summary["trials"]["error"]
        assert not any(wire.levels.values()) and wire.closed
        assert wire.pulse_mask == wire.original_mask
        assert any(f[2] == Reg.START_CAMERAS for f in wire.writes)
        assert any(f[2] == Reg.STOP_CAMERAS for f in wire.writes)
    finally:
        controller.shutdown()


@pytest.mark.parametrize("filename", ["P0Pulses.csv", "DO3Pulses.csv", "Trials.csv"])
def test_log_open_failure_prevents_delivery_and_restores_board(tmp_path, monkeypatch, filename):
    import pathlib
    original = pathlib.Path.open
    def fail(path, *args, **kwargs):
        if path.name == filename:
            raise OSError("simulated log open failure")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(pathlib.Path, "open", fail)
    wire = DeliveryWire()
    controller, _ = controller_for(wire)
    try:
        assert controller.start_recording(
            dataclasses.replace(
                reward_settings(tmp_path),
                do3_enabled=True,
                do3_pulse_width_ms=10,
                do3_interval_s=0.1,
            )
            if filename == "DO3Pulses.csv"
            else reward_settings(tmp_path)
        )
        _, summary = wait_finished(controller, tmp_path)
        assert summary["result"] == "startup_failed"
        assert not any(high for _, high, _ in wire.edges)
        assert wire.pulse_mask == wire.original_mask and wire.closed
    finally:
        controller.shutdown()


@pytest.mark.parametrize("channel", [0, 2])
@pytest.mark.parametrize("preview", [False, True])
def test_delivery_test_uses_grouped_path_without_recording(tmp_path, channel, preview):
    wire = DeliveryWire()
    controller, ports = controller_for(wire)
    try:
        if preview:
            assert controller.start_preview(reward_settings(tmp_path))
            wait_state(controller, ControllerState.PREVIEWING)
        resets = wire.reset_count
        assert controller.test_delivery_pulse("COM5", 0.1, channel=channel)
        assert not controller.test_do3_pulse("COM5", 0.1)
        wait_state(controller, ControllerState.PREVIEWING if preview else ControllerState.IDLE, timeout=4)
        assert not ports and not list(tmp_path.rglob("*.csv"))
        assert wire.pulse_mask == wire.original_mask and not any(wire.levels.values())
        assert [c for c, high, _ in wire.edges if high] == [channel]
        if preview:
            assert wire.reset_count == resets and not wire.closed
    finally:
        controller.shutdown()


def test_random_iti_draws_and_tail_are_based_on_completed_pulse_edges(tmp_path):
    class FakeDelivery:
        reader_error = ""
        def request_syringe_stop(self): pass
        def trial_delivery_pulse(self):
            now = time.perf_counter()
            return {"completed": True, "edges": (now, now)}
    draws, tails, errors = [], [], []
    samples = iter([0.012, 0.027])
    def uniform(low, high):
        draws.append((low, high))
        return next(samples)
    settings = reward_settings(tmp_path, initial_delay_s=0, total_trials=3,
                               iti_min_s=0.01, iti_max_s=0.03, post_trial_s=0)
    coordinator = TrialCoordinator(settings, FakeDelivery(), on_tail=tails.append,
                                   on_error=errors.append, uniform=uniform)
    t0 = time.perf_counter()
    coordinator.open_log(tmp_path / "Trials.csv", t0=t0)
    coordinator.start(origin=t0)
    try:
        wait_until(lambda: bool(tails) or bool(errors))
    finally:
        coordinator.close()
    assert not errors and draws == [(0.01, 0.03)] * 2
    trials = rows(tmp_path / "Trials.csv")
    assert [float(r["preceding_iti_s"]) for r in trials] == [0, 0.012, 0.027]
    assert tails[0] - t0 == pytest.approx(float(trials[-1]["end_host_elapsed_s"]), abs=0.000001)


def test_onset_to_onset_iti_validation_and_persistence(tmp_path):
    from two_camera.settings import ITI_MODE_END_TO_START, ITI_MODE_ONSET_TO_ONSET

    assert RandomRewardSettings().iti_mode == ITI_MODE_END_TO_START
    # Legacy config dict without iti_mode defaults to end_to_start
    assert RandomRewardSettings.from_dict({"output": "do2"}).iti_mode == ITI_MODE_END_TO_START

    # Invalid mode rejected
    bad_mode = reward_settings(tmp_path, iti_mode="invalid")
    assert bad_mode.validate()

    # Onset-to-onset rejects ITI <= pulse width when total_trials > 1
    too_short = reward_settings(
        tmp_path,
        output="do2",
        do2_width_s=3.0,
        total_trials=3,
        iti_min_s=3.0,
        iti_max_s=5.0,
        iti_mode=ITI_MODE_ONSET_TO_ONSET,
    )
    assert too_short.validate()

    # Valid onset-to-onset passes and round-trips through JSON
    valid = reward_settings(
        tmp_path,
        output="do2",
        do2_width_s=0.06,
        total_trials=3,
        iti_min_s=0.12,
        iti_max_s=0.12,
        iti_mode=ITI_MODE_ONSET_TO_ONSET,
    )
    assert not valid.validate()
    save_settings(valid, tmp_path / "settings.json")
    assert load_settings(tmp_path / "settings.json") == valid


def test_onset_to_onset_iti_keeps_fixed_rhythm_and_records_startup_offset(tmp_path):
    from two_camera.settings import ITI_MODE_ONSET_TO_ONSET

    wire = DeliveryWire()
    controller, _ = controller_for(wire)
    settings = reward_settings(
        tmp_path,
        output="do2",
        initial_delay_s=0.03,
        total_trials=3,
        do2_width_s=0.06,
        iti_min_s=0.12,
        iti_max_s=0.12,
        post_trial_s=0.03,
        iti_mode=ITI_MODE_ONSET_TO_ONSET,
    )
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        folder, summary = wait_finished(controller, tmp_path)
        assert summary["result"] == "completed"
        assert summary["trials"]["completed_trials"] == 3
        assert summary["trials"]["requested"]["iti_mode"] == ITI_MODE_ONSET_TO_ONSET
        assert isinstance(summary["recording_start_host_elapsed_s"], float)
        assert summary["recording_start_host_elapsed_s"] >= 0.0
        rises = [t for c, high, t in wire.edges if c == 2 and high]
        assert len(rises) == 3
        # Onset-to-onset spacing is ~0.12 s, NOT 0.12 + 0.06 = 0.18 s
        assert rises[1] - rises[0] == pytest.approx(0.12, abs=0.035)
        assert rises[2] - rises[1] == pytest.approx(0.12, abs=0.035)
    finally:
        controller.shutdown()


def test_gui_random_reward_shows_rising_edge_high_and_iti_mode_control(tmp_path):
    from PySide6 import QtWidgets
    from two_camera.gui import MainWindow
    from two_camera.settings import ITI_MODE_END_TO_START, ITI_MODE_ONSET_TO_ONSET

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    wire = DeliveryWire()
    controller, _ = controller_for(wire)
    initial = reward_settings(tmp_path, output="do2", do2_width_s=3.0, iti_min_s=10.0, iti_max_s=10.0)
    window = MainWindow(
        controller=controller,
        initial_settings=initial,
        settings_path=tmp_path / "settings.json",
        layout_path_override=tmp_path / "layout.json",
    )
    try:
        assert window._reward_iti_mode.currentData() == ITI_MODE_END_TO_START
        assert "pulse ends" in window._trial_note.text()
        idx = window._reward_iti_mode.findData(ITI_MODE_ONSET_TO_ONSET)
        assert idx >= 0
        window._reward_iti_mode.setCurrentIndex(idx)
        assert "pulse onset" in window._trial_note.text()
        collected = window._collect_settings()
        assert collected.random_reward.iti_mode == ITI_MODE_ONSET_TO_ONSET

        # Simulate active HIGH delivery pulse before falling edge increments pulse_total
        window._controller._state = ControllerState.RECORDING
        fake_harp_snap = {
            "pulse_counts": {},
            "trials": {
                "program": PROGRAM_RANDOM_REWARD,
                "current_trial": 1,
                "total_trials": 5,
                "state": "active",
                "requested": {"output": "do2"},
            },
            "do2": {"enabled": True, "state": "high", "pulse_total": 0, "started_pulses": 1},
            "do3": {"enabled": True, "state": "high", "pulse_total": 0, "started_pulses": 1},
        }
        window._controller.harp_snapshot = lambda: fake_harp_snap
        window._refresh()
        assert "DO2: 0 pulses (HIGH — #1)" in window._program_status.text()

        # Once pulse falls, counter increments and HIGH badge clears
        fake_harp_snap["do2"] = {"enabled": True, "state": "completed", "pulse_total": 1, "started_pulses": 1}
        fake_harp_snap["do3"] = {"enabled": True, "state": "completed", "pulse_total": 1, "started_pulses": 1}
        window._refresh()
        assert "DO2: 1 pulses | DO3 alignment: 1 pulses" in window._program_status.text()
        assert "HIGH" not in window._program_status.text()
    finally:
        window.close()
        app.processEvents()
        controller.shutdown()

