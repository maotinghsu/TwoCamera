"""Clock alignment and pure B1 DO3 synchronization tests (all I/O simulated)."""

from __future__ import annotations

import csv
import dataclasses
import json
import struct
import threading
import time

import pytest

from two_camera.alignment import (
    HarpEdgeRecord,
    LinearClockFit,
    align_video_timestamps_csv,
    backfill_host_to_harp_csv,
    fit_b1_b2_alignment,
    fit_host_to_harp,
    fit_linear_clock,
    match_b1_b2_edges,
    rewrite_b2_p2di_csv,
    rewrite_csv_harp_columns,
)
from two_camera.behavior_settings import AuditoryResponseSettings, GoNoGoSettings
from two_camera.cameras import SpinnakerRecorder
from two_camera.controller import ControllerState, RecordingController
from two_camera.harp import (
    MSG_EVENT,
    MSG_READ,
    MSG_WRITE,
    P2_DI_BIT,
    PayloadType,
    Reg,
    HarpCameraController,
)
from two_camera.outputs import OPTICAL_PULSE_COLUMNS, PULSE_COLUMNS
from two_camera.settings import (
    B2_DO2,
    PROGRAM_ALIGNMENT,
    PROGRAM_RANDOM_REWARD,
    PROGRAM_SOUND,
    SOUND_DO3_MARKERS,
    SOUND_DO3_SOUND,
    PwmBurstSettings,
    RecorderSettings,
    TrialSettings,
)
from two_camera.sound import SoundCard
from two_camera.taskdesigner import (
    DO3_MODE_MIRROR_REWARD,
    DO3_MODE_MARKERS,
    CustomTaskDefinition,
    TaskStep,
    TaskTrialType,
    allowed_channels_for_kind,
)
from .test_behavioral import TaskSoundWire, TaskWire, task_settings as behavior_task_settings
from .test_cameras import FakeCamera, FakeCv2, FakeImage, FakePySpin
from .test_controller import FakeCapture, wait_state
from .test_harp import FakeSerial, timestamped_analog_event, timestamped_camera_event, wait_until
from .test_programs import BehaviorWire, SoundWire, controller_for, finished, rows
from .test_random_reward import DeliveryWire, reward_settings


def _raw_to_sec_frac(raw_s: float) -> tuple[int, int]:
    sec = int(raw_s)
    frac = round((raw_s - sec) / 32e-6)
    if frac >= 31250:
        sec += 1
        frac -= 31250
    return sec, frac


def timestamped_harp_message(
    msg_type: int,
    reg: int,
    payload_type: PayloadType,
    value: int,
    raw_harp_s: float,
) -> bytes:
    sec, frac = _raw_to_sec_frac(raw_harp_s)
    ptype_flag = int(payload_type) | 0x10
    if payload_type == PayloadType.U8:
        payload = struct.pack("<B", value & 0xFF)
    elif payload_type == PayloadType.U16:
        payload = struct.pack("<H", value & 0xFFFF)
    elif payload_type == PayloadType.U32:
        payload = struct.pack("<I", value & 0xFFFFFFFF)
    else:
        raise ValueError(f"Unsupported payload type {payload_type}")
    trailing = bytes([int(reg), 0xFF, ptype_flag]) + struct.pack("<IH", sec, frac) + payload
    body = bytes([msg_type, len(trailing) + 1]) + trailing
    return body + bytes([sum(body) & 0xFF])


def timestamped_p2di_event(raw_harp_s: float, state: int) -> bytes:
    return timestamped_harp_message(
        MSG_EVENT,
        int(Reg.DIGITAL_INPUT_STATE),
        PayloadType.U8,
        state,
        raw_harp_s,
    )


class DualBoardSyncWire(FakeSerial):
    """Fake Behavior board with deterministic Harp timestamps and optional B1->B2 P2DI wiring."""

    def __init__(
        self,
        *,
        clock_origin_s: float = 0.0,
        drift_ppm: float = 0.0,
        enable_encoders_init: int = 0,
        p2di_peer: "DualBoardSyncWire | None" = None,
    ):
        super().__init__()
        self.perf_t0 = time.perf_counter()
        self.clock_origin_s = float(clock_origin_s)
        self.drift_scale = 1.0 + float(drift_ppm) * 1e-6
        self.p2di_peer = p2di_peer
        self.registers[int(Reg.ENABLE_ENCODERS)] = enable_encoders_init
        self.registers[int(Reg.DIGITAL_INPUT_STATE)] = 0
        self.registers[int(Reg.EVENT_ENABLE)] = 0x22
        self.levels: dict[int, bool] = {0: False, 1: False, 2: False, 3: False}
        self.pulse_mask = self.registers[int(Reg.OUTPUT_PULSE_ENABLE)]
        self.pwm_running = False
        self.streaming = False

    def raw_harp_time(self, perf_now: float | None = None) -> float:
        now = time.perf_counter() if perf_now is None else perf_now
        return self.clock_origin_s + max(0.0, now - self.perf_t0) * self.drift_scale

    def emit_piezo_sample(self, perf_now: float | None = None, ch0: int = 100) -> float:
        raw_s = self.raw_harp_time(perf_now)
        sec, frac = _raw_to_sec_frac(raw_s)
        self.push(timestamped_analog_event(sec, frac, (ch0, 0, 0)))
        return raw_s

    def emit_camera_frame(self, channel: int, perf_now: float | None = None) -> float:
        raw_s = self.raw_harp_time(perf_now)
        sec, frac = _raw_to_sec_frac(raw_s)
        self.push(timestamped_camera_event(channel, sec, frac))
        return raw_s

    def _emit_p2di_for_do3(self, perf_now: float, high: bool) -> None:
        peer = self.p2di_peer
        if peer is None:
            return
        # B2 Behavior 2.5 suppresses PORTF_INT0 P2DI interrupts if Reg 82 bit 4 is still set.
        if peer.registers[int(Reg.ENABLE_ENCODERS)] & P2_DI_BIT:
            return
        if not (peer.registers[int(Reg.EVENT_ENABLE)] & 0x01):
            return
        state = P2_DI_BIT if high else 0
        peer.registers[int(Reg.DIGITAL_INPUT_STATE)] = state
        peer.push(timestamped_p2di_event(peer.raw_harp_time(perf_now), state))

    def write(self, data):
        frame = bytes(data)
        self.writes.append(frame)
        msg_type, addr = frame[0], frame[2]
        now = time.perf_counter()
        raw_now = self.raw_harp_time(now)

        if addr == int(Reg.OPERATION_CONTROL) and msg_type == MSG_WRITE:
            self.streaming = (frame[5] & 0x03) == 0x01
            self.push(timestamped_harp_message(msg_type, addr, PayloadType.U8, frame[5], raw_now))
            return len(frame)

        if addr in (
            int(Reg.ENABLE_ENCODERS),
            int(Reg.DIGITAL_INPUT_STATE),
            int(Reg.EVENT_ENABLE),
            int(Reg.STOP_CAMERAS),
            int(Reg.START_CAMERAS),
            int(Reg.PWM_START),
            int(Reg.PWM_STOP),
        ) or addr in range(int(Reg.PWM_DUTY_CYCLE_DO0), int(Reg.PWM_DUTY_CYCLE_DO3) + 1):
            if msg_type == MSG_WRITE:
                self.registers[addr] = frame[5]
                if addr == int(Reg.PWM_START) and (frame[5] & 0x04):
                    self.pwm_running = True
                if addr == int(Reg.PWM_STOP) and (frame[5] & 0x04):
                    self.pwm_running = False
            val = self.registers.get(addr, 0)
            self.push(timestamped_harp_message(msg_type, addr, PayloadType.U8, val, raw_now))
            return len(frame)

        if addr in (int(Reg.OUTPUT_SET), int(Reg.OUTPUT_CLEAR)):
            high = addr == int(Reg.OUTPUT_SET)
            mask = int.from_bytes(frame[5:7], "little")
            for ch, bit in ((0, 8), (1, 16), (2, 4096), (3, 8192)):
                if mask & bit:
                    self.levels[ch] = high
            if mask & 0x2000:
                self._emit_p2di_for_do3(now, high)
                if high and (self.pulse_mask & 0x2000):
                    width_s = max(1, int(self.registers.get(int(Reg.PULSE_DO3), 100))) / 1000.0
                    fall_perf = now + width_s
                    def _auto_fall(fall_at: float = fall_perf):
                        self.levels[3] = False
                        self._emit_p2di_for_do3(fall_at, False)
                    t = threading.Timer(width_s, _auto_fall)
                    t.daemon = True
                    t.start()
            self.push(timestamped_harp_message(msg_type, addr, PayloadType.U16, mask, raw_now))
            return len(frame)

        if addr in self.registers:
            if msg_type == MSG_WRITE:
                val = int.from_bytes(frame[5:7], "little")
                self.registers[addr] = val
                if addr == int(Reg.OUTPUT_PULSE_ENABLE):
                    self.pulse_mask = val
            self.push(
                timestamped_harp_message(
                    msg_type,
                    addr,
                    PayloadType.U16,
                    self.registers.get(addr, 0),
                    raw_now,
                )
            )
            return len(frame)

        return super().write(frame)


# ---------------------------------------------------------------------------
# Unit tests for two_camera.alignment
# ---------------------------------------------------------------------------


def test_fit_linear_clock_recovers_offset_and_drift():
    true_b2 = [1.0, 2.0, 3.0, 4.0, 5.0]
    true_slope = 1.0 + 42.5e-6
    true_intercept = 3.75
    b1 = [true_slope * t + true_intercept for t in true_b2]

    fit = fit_linear_clock(true_b2, b1)
    assert fit.status == "aligned"
    assert fit.count == 5
    assert fit.slope == pytest.approx(true_slope, rel=0, abs=1e-12)
    assert fit.intercept_s == pytest.approx(true_intercept, abs=1e-12)
    assert fit.slope_offset_ppm == pytest.approx(42.5, abs=1e-5)
    assert fit.resid_std_us < 1e-6

    neg_slope = 1.0 - 12.0e-6
    b1_neg = [neg_slope * t - 1.25 for t in true_b2]
    fit_neg = fit_linear_clock(true_b2, b1_neg)
    assert fit_neg.status == "aligned"
    assert fit_neg.slope_offset_ppm == pytest.approx(-12.0, abs=1e-5)
    assert fit_neg.intercept_s == pytest.approx(-1.25, abs=1e-12)


def test_fit_linear_clock_edge_cases():
    empty_fit = fit_linear_clock([], [])
    assert empty_fit.status == "unaligned"
    assert empty_fit.count == 0
    assert empty_fit.map_time(10.0) == pytest.approx(10.0)

    one_fit = fit_linear_clock([2.5], [7.0])
    assert one_fit.status == "offset_only"
    assert one_fit.count == 1
    assert one_fit.slope == pytest.approx(1.0)
    assert one_fit.intercept_s == pytest.approx(4.5)
    assert one_fit.map_time(10.0) == pytest.approx(14.5)


def test_match_b1_b2_edges_handles_extra_final_edge_and_mismatch():
    b1_edges = [
        HarpEdgeRecord("rising", 0.5000, 0.510),
        HarpEdgeRecord("falling", 0.5500, 0.560),
        HarpEdgeRecord("rising", 1.5000, 1.510),
        HarpEdgeRecord("falling", 1.5500, 1.560),
        HarpEdgeRecord("rising", 2.5000, 2.510),  # Extra trailing edge after B2 closed
    ]
    b2_edges = [
        HarpEdgeRecord("rising", 0.1000, 0.512, state=4),
        HarpEdgeRecord("falling", 0.1500, 0.562, state=0),
        HarpEdgeRecord("rising", 1.1000, 1.511, state=4),
        HarpEdgeRecord("falling", 1.1500, 1.563, state=0),
    ]
    fit, pairs = fit_b1_b2_alignment(b1_edges, b2_edges)
    assert len(pairs) == 4
    assert all(a.edge == b.edge for a, b in pairs)
    assert fit.status == "aligned"
    assert fit.intercept_s == pytest.approx(0.4, abs=1e-6)
    assert fit.slope_offset_ppm == pytest.approx(0.0, abs=1e-3)


def test_fit_host_to_harp_backfill_and_csv_rewrites(tmp_path):
    anchors = [(i * 1.0, i * 1.0 + 0.125) for i in range(5)]
    host_fit = fit_host_to_harp(anchors)
    assert host_fit.status == "aligned"

    pulse_csv = tmp_path / "P0Pulses.csv"
    with pulse_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(PULSE_COLUMNS)
        w.writerow(["single", "1.000000", "1.050000", "50.000", "", ""])
        w.writerow(["single", "2.000000", "2.050000", "50.000", "2.999000", ""])

    changed = backfill_host_to_harp_csv(
        pulse_csv,
        [("rising_host_elapsed_s", "rising_harp_elapsed_s"), ("falling_host_elapsed_s", "falling_harp_elapsed_s")],
        host_fit,
        only_if_empty=True,
    )
    assert changed is True
    r = rows(pulse_csv, PULSE_COLUMNS)
    assert float(r[0]["rising_harp_elapsed_s"]) == pytest.approx(1.125, abs=1e-5)
    assert float(r[0]["falling_harp_elapsed_s"]) == pytest.approx(1.175, abs=1e-5)
    assert float(r[1]["rising_harp_elapsed_s"]) == pytest.approx(2.999, abs=1e-6)  # Preserved existing non-empty value
    assert float(r[1]["falling_harp_elapsed_s"]) == pytest.approx(2.175, abs=1e-5)

    p2di_csv = tmp_path / "B2_P2DI_Events.csv"
    events = [
        HarpEdgeRecord("rising", 1.0, 1.5, state=P2_DI_BIT),
        HarpEdgeRecord("falling", 1.05, 1.55, state=0),
    ]
    shift_fit = LinearClockFit("aligned", 2, 1.0001, 0.25, 100.0, 0.0, 0.0)
    rewrite_b2_p2di_csv(p2di_csv, events, shift_fit)
    p2di_rows = rows(p2di_csv, ["edge", "state", "harp_elapsed_s", "b2_harp_elapsed_s", "host_elapsed_s"])
    assert len(p2di_rows) == 2
    assert float(p2di_rows[0]["b2_harp_elapsed_s"]) == pytest.approx(1.0, abs=1e-6)
    assert float(p2di_rows[0]["harp_elapsed_s"]) == pytest.approx(shift_fit.map_time(1.0), abs=1e-6)

    cam_csv = tmp_path / "CameraPulses_cam1.csv"
    with cam_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["harp_elapsed_s"])
        w.writerow(["1.000000"])
    assert rewrite_csv_harp_columns(cam_csv, ["harp_elapsed_s"], shift_fit)
    assert float(rows(cam_csv, ["harp_elapsed_s"])[0]["harp_elapsed_s"]) == pytest.approx(shift_fit.map_time(1.0), abs=1e-6)


# ---------------------------------------------------------------------------
# Simulated dual-board B1 + B2 recording alignment tests
# ---------------------------------------------------------------------------


def test_dual_board_recording_aligns_b2_to_b1_clock_and_writes_p2di_csv(tmp_path):
    b2_wire = DualBoardSyncWire(
        clock_origin_s=42.5,
        drift_ppm=500.0,  # Large synthetic drift (+500 ppm) to make clock correction unmistakable
        enable_encoders_init=4,  # Real Behavior 2.5 B2 default blocking P2DI until bit 4 cleared
    )
    b1_wire = DualBoardSyncWire(
        clock_origin_s=10.0,
        drift_ppm=0.0,
        enable_encoders_init=0,
        p2di_peer=b2_wire,
    )
    wires_by_port = {"COM5": b1_wire, "COM6": b2_wire}
    harp_by_port: dict[str, HarpCameraController] = {}

    def harp_factory(*args, **kwargs):
        port = args[0]
        controller_harp = HarpCameraController(
            *args,
            **kwargs,
            serial_factory=lambda *a, **k: wires_by_port[port],
        )
        harp_by_port[port] = controller_harp
        return controller_harp

    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=harp_factory,
    )
    base = RecorderSettings()
    settings = dataclasses.replace(
        base,
        data_root=str(tmp_path),
        subject_id="dual_mouse",
        session_name="sync1",
        behavior_port="COM5",
        secondary_behavior_port="COM6",
        program=PROGRAM_ALIGNMENT,
        cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras),
        piezo=dataclasses.replace(base.piezo, enabled=True),
        secondary_piezo=dataclasses.replace(base.secondary_piezo, enabled=True),
        duration_s=0.45,
        do2_enabled=False,
        do3_enabled=False,  # Must be automatically forced ON because B2 is active!
        do3_pulse_width_ms=15,
        do3_interval_s=0.14,  # Non-integer Hz triggers discrete PC pulses with rising+falling timestamps
    )
    assert settings.uses_secondary_harp is True
    assert settings.task_do3_enabled is True
    assert not settings.validate()

    stop_stream = threading.Event()

    def stream_both():
        # Emit B2 slightly before B1's first sample so B1 & B2 have intentionally distinct harp_offsets!
        b2_wire.emit_piezo_sample(ch0=25)
        time.sleep(0.05)
        while not stop_stream.is_set():
            if b1_wire.streaming or b2_wire.streaming:
                now = time.perf_counter()
                b1_wire.emit_piezo_sample(now, ch0=120)
                b2_wire.emit_piezo_sample(now, ch0=120)
            stop_stream.wait(0.03)

    feeder = threading.Thread(target=stream_both, daemon=True)
    feeder.start()
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        # B2 Reg 82 bit 4 must have been cleared during open() so P2DI edge events fire.
        assert (b2_wire.registers[int(Reg.ENABLE_ENCODERS)] & P2_DI_BIT) == 0
        wait_state(controller, ControllerState.IDLE, timeout=8)
    finally:
        stop_stream.set()
        feeder.join(timeout=2)
        controller.shutdown()

    # After close(), B2 Reg 82 must be restored to its original value (4).
    assert b2_wire.registers[int(Reg.ENABLE_ENCODERS)] == 4
    assert b1_wire.closed and b2_wire.closed
    assert not any(b1_wire.levels.values())

    folder, summary = finished(tmp_path)
    assert summary["result"] == "completed", summary
    align = summary["clock_alignment"]
    assert align["mode"] == "b1_b2_do3_p2di"
    assert align["reference_clock"] == "B1_harp_elapsed_s"
    assert align["status"] == "aligned"
    assert align["matched_edges"] >= 4
    # Because B2 runs +500 ppm faster than B1, mapping t_B2 -> t_B1 has slope ~ (1 / 1.0005) ~ -500 ppm
    assert align["slope_offset_ppm"] == pytest.approx(-500.0, abs=80.0)
    assert align["resid_std_us"] < 60.0

    # B2_P2DI_Events.csv exists and its aligned harp_elapsed_s matches DO3Pulses.csv rising/falling Harp times.
    p2di_rows = rows(
        folder / "B2_P2DI_Events.csv",
        ["edge", "state", "harp_elapsed_s", "b2_harp_elapsed_s", "host_elapsed_s"],
    )
    do3_rows = rows(folder / "DO3Pulses.csv", PULSE_COLUMNS)
    assert len(do3_rows) >= 2
    assert len(p2di_rows) >= 4
    assert all(r["rising_harp_elapsed_s"] and r["falling_harp_elapsed_s"] for r in do3_rows)

    first_p2di_rising = next(float(r["harp_elapsed_s"]) for r in p2di_rows if r["edge"] == "rising")
    first_do3_rising = float(do3_rows[0]["rising_harp_elapsed_s"])
    assert abs(first_p2di_rising - first_do3_rising) < 0.0001  # < 100 us alignment residual

    # Paired B1 and B2 Piezo samples emitted at the same true instant align tightly onto B1's Harp clock.
    b1_piezo = [float(r["harp_elapsed_s"]) for r in rows(folder / "PiezoTrace.csv")]
    b2_piezo = [float(r["harp_elapsed_s"]) for r in rows(folder / "B2_PiezoTrace.csv")]
    assert len(b1_piezo) >= 5 and len(b2_piezo) >= 5
    # Interior B2 samples (skipping initial offset-probe & trailing post-close sample) match B1 within < 100 us.
    max_diff_s = max(min(abs(t1 - t2) for t1 in b1_piezo) for t2 in b2_piezo[1:-1])
    assert max_diff_s < 0.0001  # < 100 us after offset + drift alignment


def test_b2_do2_pwm_optical_alignment_auto_enables_do3_and_aligns_pulses(tmp_path):
    b2_wire = DualBoardSyncWire(clock_origin_s=5.0, drift_ppm=250.0, enable_encoders_init=4)
    b1_wire = DualBoardSyncWire(clock_origin_s=0.0, drift_ppm=0.0, p2di_peer=b2_wire)
    wires_by_port = {"COM5": b1_wire, "COM6": b2_wire}

    def harp_factory(*args, **kwargs):
        port = args[0]
        return HarpCameraController(
            *args,
            **kwargs,
            serial_factory=lambda *a, **k: wires_by_port[port],
        )

    controller = RecordingController(camera_factory=FakeCapture, harp_factory=harp_factory)
    base = RecorderSettings()
    settings = dataclasses.replace(
        base,
        data_root=str(tmp_path),
        program="optical",
        cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras),
        optical=dataclasses.replace(
            base.optical,
            initial_delay_s=0.04,
            total_trials=2,
            iti_min_s=0.05,
            iti_max_s=0.05,
            post_trial_s=0.08,
            do2_enabled=False,
            do3_enabled=False,  # Auto-enabled by uses_secondary_harp
            do3_pulse_width_ms=15,
            do3_interval_s=0.14,
            p2_do=dataclasses.replace(base.optical.p2_do, enabled=False),
            p2_dio=dataclasses.replace(base.optical.p2_dio, enabled=False),
            b2_do2=PwmBurstSettings(enabled=True, port="COM6", delay_s=0.0, frequency_hz=100, duty_cycle_pct=50, pulse_count=3),
        ),
    )
    assert settings.uses_secondary_harp is True
    assert settings.task_do3_enabled is True
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.IDLE, timeout=8)
    finally:
        controller.shutdown()

    folder, summary = finished(tmp_path)
    assert summary["result"] == "completed", summary
    assert summary["clock_alignment"]["mode"] == "b1_b2_do3_p2di"
    assert (folder / "B2_P2DI_Events.csv").exists()
    with (folder / "B2_DO2Pulses.csv").open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == OPTICAL_PULSE_COLUMNS
        b2_pulses = list(reader)
    assert len(b2_pulses) == 6
    assert all(r["rising_harp_elapsed_s"] for r in b2_pulses)
    assert b2_wire.registers[int(Reg.ENABLE_ENCODERS)] == 4


# ---------------------------------------------------------------------------
# Simulated B1-only mode & no-mirroring verification across programs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("program", [PROGRAM_ALIGNMENT, PROGRAM_SOUND, PROGRAM_RANDOM_REWARD, "gonogo", "aud_response"])
def test_b1_only_mode_skips_b2_alignment_and_uses_pure_do3_markers(tmp_path, program):
    if program == "gonogo":
        sound = TaskSoundWire()
        wire = TaskWire(sound, lick=True)
        controller, _ = controller_for(wire, sound)
        settings = behavior_task_settings(
            tmp_path,
            program,
            number_of_trials=1,
            percentage_go_trials=100,
            go_response_window=0.12,
            reward_sync_pulse_enabled=True,  # Legacy flag must never mirror DO3
            post_session_capture_s=0.04,
        )
    elif program == "aud_response":
        sound = TaskSoundWire()
        wire = TaskWire(sound, lick=False)
        controller, _ = controller_for(wire, sound)
        settings = behavior_task_settings(
            tmp_path,
            program,
            sound_spec="2:1",
            tone_duration=0.02,
            reward_sync_pulse_enabled=True,  # Legacy flag must never mirror DO3
            post_session_capture_s=0.04,
        )
    elif program == PROGRAM_RANDOM_REWARD:
        wire = DualBoardSyncWire()
        controller, _ = controller_for(wire)
        settings = reward_settings(
            tmp_path,
            output="p0",
            total_trials=1,
            initial_delay_s=0.03,
            p0_width_ms=30,
            post_trial_s=0.05,
        )
        settings = dataclasses.replace(
            settings,
            do3_enabled=True,
            do3_pulse_width_ms=10,
            do3_interval_s=0.14,
        )
    elif program == PROGRAM_SOUND:
        wire = DualBoardSyncWire()
        card = SoundWire()
        controller, _ = controller_for(wire, card)
        base = RecorderSettings()
        settings = dataclasses.replace(
            base,
            data_root=str(tmp_path),
            program=PROGRAM_SOUND,
            cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras),
            do2_enabled=True,
            do3_enabled=True,
            do3_pulse_width_ms=10,
            do3_interval_s=0.14,
            sound_duration_s=0.03,
            sound_do3_mode=SOUND_DO3_SOUND,  # Legacy field must be ignored
            sound_trials=TrialSettings(initial_delay_s=0.02, total_trials=1, iti_min_s=0.02, iti_max_s=0.02, syringe_width_s=0.04, post_trial_s=0.04),
        )
    else:
        wire = DualBoardSyncWire()
        controller, _ = controller_for(wire)
        base = RecorderSettings()
        settings = dataclasses.replace(
            base,
            data_root=str(tmp_path),
            program=PROGRAM_ALIGNMENT,
            cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras),
            duration_s=0.25,
            do2_enabled=False,
            do3_enabled=True,
            do3_pulse_width_ms=10,
            do3_interval_s=0.14,
        )

    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.IDLE, timeout=8)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "completed", summary
        assert summary["clock_alignment"]["mode"] == "b1_only"
        assert summary["clock_alignment"]["status"] == "native_b1"
        assert not (folder / "B2_P2DI_Events.csv").exists()
        assert (folder / "DO3Pulses.csv").exists()
        do3_rows = rows(folder / "DO3Pulses.csv", PULSE_COLUMNS)
        assert do3_rows and all(r["pulse_type"] in ("start", "periodic", "stop") for r in do3_rows)
        if isinstance(wire, DualBoardSyncWire):
            assert all(r["rising_harp_elapsed_s"] and r["falling_harp_elapsed_s"] for r in do3_rows)
        if program == "gonogo":
            highs = [int.from_bytes(w[5:7], "little") for w in wire.writes if w[2] == Reg.OUTPUT_SET]
            assert 0x2008 not in highs
    finally:
        controller.shutdown()


# ---------------------------------------------------------------------------
# Legacy coercion & Taskdesigner B1 DO3 reservation tests
# ---------------------------------------------------------------------------


def test_legacy_mirroring_coercion_and_taskdesigner_do3_reservation():
    rec = RecorderSettings.from_dict({"sound_do3_mode": "sound"})
    assert rec.sound_do3_mode == SOUND_DO3_MARKERS

    gng = GoNoGoSettings.from_dict({"reward_sync_pulse_enabled": True})
    assert gng.reward_sync_pulse_enabled is False

    aud = AuditoryResponseSettings.from_dict({"reward_sync_pulse_enabled": True})
    assert aud.reward_sync_pulse_enabled is False

    coerced_custom = CustomTaskDefinition.from_dict(
        {
            "id": "legacy_custom",
            "name": "Legacy",
            "do3_enabled": True,
            "do3_mode": DO3_MODE_MIRROR_REWARD,
            "steps": [{"id": "s1", "name": "Wait", "kind": "Wait", "duration_ms": 20.0}],
            "trial_types": [{"name": "Trial", "weight": 1.0, "steps": []}],
        }
    )
    assert coerced_custom.do3_mode == DO3_MODE_MARKERS
    assert coerced_custom.uses_direct_do3 is False

    # Direct B1 DO3 step output is rejected by validate(), whereas B2:DO3 is permitted.
    bad_b1_do3 = CustomTaskDefinition(
        id="bad_do3",
        name="Bad DO3",
        registered_ports=("DO0", "DO3", "B2:DO3"),
        steps=(TaskStep(id="p", name="DO3 train", kind="Optical train", output="DO3", duration_ms=10.0),),
        trial_types=(TaskTrialType(name="T", weight=1.0),),
    )
    assert any("DO3" in err and "alignment" in err.lower() for err in bad_b1_do3.validate())
    assert "DO3" not in allowed_channels_for_kind("Optical train", ("DO0", "DO3", "B2:DO3"))
    assert "DO3" not in allowed_channels_for_kind("TTL pulse", ("DO0", "DO3", "B2:DO3"))
    assert "B2:DO3" in allowed_channels_for_kind("Optical train", ("DO0", "DO3", "B2:DO3"))

    good_b2_do3 = CustomTaskDefinition(
        id="good_b2_do3",
        name="Good B2 DO3",
        registered_ports=("DO0", "B2:DO3"),
        do3_enabled=False,
        steps=(TaskStep(id="p", name="B2 train", kind="Optical train", output="B2:DO3", duration_ms=10.0),),
        trial_types=(TaskTrialType(name="T", weight=1.0),),
    )
    assert good_b2_do3.validate() == []
    assert good_b2_do3.uses_secondary_board is True
    rec_with_b2 = dataclasses.replace(
        RecorderSettings(),
        program=good_b2_do3.program_key,
        secondary_behavior_port="COM6",
        custom_tasks={good_b2_do3.id: good_b2_do3},
    )
    assert rec_with_b2.uses_secondary_harp is True
    assert rec_with_b2.task_do3_enabled is True


def test_fit_host_to_harp_trims_startup_outliers():
    anchors = [(float(i), 1.0001 * float(i) + 0.015) for i in range(1, 21)]
    # Inject a 25 ms startup USB RX backlog outlier and one transient lag outlier.
    noisy_anchors = [(0.0, 0.015 + 0.025), (0.5, 1.0001 * 0.5 + 0.015 - 0.015), *anchors]
    fit = fit_host_to_harp(noisy_anchors)
    assert fit.status == "aligned"
    assert fit.count == 20
    assert fit.intercept_s == pytest.approx(0.015, abs=1e-5)
    assert fit.slope_offset_ppm == pytest.approx(100.0, abs=1e-2)
    assert fit.resid_max_abs_us < 10.0


def test_align_video_timestamps_csv_1to1_and_fit_fallback(tmp_path):
    host_fit = LinearClockFit("aligned", 10, 1.0, 0.020, 0.0, 0.0, 0.0)

    # 1. Exact frame-to-pulse match copies B1-aligned CameraPulses_cam*.csv 1-to-1.
    v_match = tmp_path / "VideoTimestamps_cam0.csv"
    p_match = tmp_path / "CameraPulses_cam0.csv"
    with v_match.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["host_elapsed_s", "camera_timestamp_ns"])
        w.writerows([["1.000000", "100"], ["1.005000", "5100"], ["1.010000", "10100"]])
    with p_match.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["harp_elapsed_s"])
        w.writerows([["1.021111"], ["1.026111"], ["1.031111"]])

    info = align_video_timestamps_csv(v_match, p_match, host_fit)
    assert info == {"method": "camera_pulses_1to1", "frames": 3, "pulses": 3}
    aligned_rows = rows(v_match, ["host_elapsed_s", "camera_timestamp_ns", "harp_elapsed_s"])
    assert [r["harp_elapsed_s"] for r in aligned_rows] == ["1.021111", "1.026111", "1.031111"]

    # 2. Row mismatch falls back to host_to_harp_fit.
    v_mismatch = tmp_path / "VideoTimestamps_cam1.csv"
    p_mismatch = tmp_path / "CameraPulses_cam1.csv"
    with v_mismatch.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["host_elapsed_s", "camera_timestamp_ns"])
        w.writerows([["1.000000", "100"], ["1.016667", "16767"], ["1.033333", "33433"]])
    with p_mismatch.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["harp_elapsed_s"])
        w.writerows([["1.020000"], ["1.036667"]])

    info2 = align_video_timestamps_csv(v_mismatch, p_mismatch, host_fit)
    assert info2 == {"method": "host_to_harp_fit", "frames": 3, "pulses": 2}
    fallback_rows = rows(v_mismatch, ["host_elapsed_s", "camera_timestamp_ns", "harp_elapsed_s"])
    assert float(fallback_rows[0]["harp_elapsed_s"]) == pytest.approx(1.020, abs=1e-6)
    assert float(fallback_rows[2]["harp_elapsed_s"]) == pytest.approx(1.053333, abs=1e-6)


def test_dual_board_b2_camera_and_video_timestamps_aligned_to_b1(tmp_path):
    b2_wire = DualBoardSyncWire(clock_origin_s=30.0, drift_ppm=500.0, enable_encoders_init=4)
    b1_wire = DualBoardSyncWire(clock_origin_s=10.0, drift_ppm=0.0, enable_encoders_init=0, p2di_peer=b2_wire)
    wires_by_port = {"COM5": b1_wire, "COM6": b2_wire}

    def harp_factory(*args, **kwargs):
        port = args[0]
        return HarpCameraController(*args, **kwargs, serial_factory=lambda *a, **k: wires_by_port[port])

    def camera_factory(specs, **kwargs):
        cameras = {
            s.serial: FakeCamera(
                s.serial,
                images=(
                    FakeImage(1_000_000_000),
                    FakeImage(1_000_000_000 + round(1e9 / s.frame_rate_hz)),
                ),
            )
            for s in specs
        }
        return SpinnakerRecorder(specs, **kwargs, pyspin=FakePySpin(cameras), cv2_module=FakeCv2())

    controller = RecordingController(camera_factory=camera_factory, harp_factory=harp_factory)
    base = RecorderSettings()
    cam0 = dataclasses.replace(base.cameras[0], enabled=True, trigger_port="DO0", save_video=True)
    cam1 = dataclasses.replace(base.cameras[1], enabled=True, trigger_port="B2:DO1", save_video=True)
    settings = dataclasses.replace(
        base,
        data_root=str(tmp_path),
        program=PROGRAM_ALIGNMENT,
        behavior_port="COM5",
        secondary_behavior_port="COM6",
        cameras=(cam0, cam1),
        piezo=dataclasses.replace(base.piezo, enabled=True),
        secondary_piezo=dataclasses.replace(base.secondary_piezo, enabled=False),
        duration_s=0.45,
        do2_enabled=False,
        do3_enabled=True,
        do3_pulse_width_ms=15,
        do3_interval_s=0.14,
    )
    assert settings.uses_secondary_harp is True

    frames_pushed = False
    try:
        assert controller.start_recording(settings)
        wait_until(
            lambda: any(f[2] == Reg.START_CAMERAS for f in b1_wire.writes)
            and any(f[2] == Reg.START_CAMERAS for f in b2_wire.writes),
            timeout=4,
        )
        # Emit simultaneous hardware trigger events for cam 0 (B1) and cam 1 (B2) plus piezo samples.
        t_pair1 = time.perf_counter()
        b1_wire.emit_piezo_sample(t_pair1, ch0=50)
        b1_wire.emit_camera_frame(0, t_pair1)
        b2_wire.emit_camera_frame(1, t_pair1)
        time.sleep(0.03)
        t_pair2 = time.perf_counter()
        b1_wire.emit_camera_frame(0, t_pair2)
        b2_wire.emit_camera_frame(1, t_pair2)
        frames_pushed = True
        wait_state(controller, ControllerState.RECORDING, timeout=4)
        wait_state(controller, ControllerState.IDLE, timeout=8)
    finally:
        assert frames_pushed
        controller.shutdown()

    folder, summary = finished(tmp_path)
    assert summary["result"] == "completed", summary
    align = summary["clock_alignment"]
    assert align["mode"] == "b1_b2_do3_p2di"
    assert align["video_timestamps"]["cam0"] == {"method": "camera_pulses_1to1", "frames": 2, "pulses": 2}
    assert align["video_timestamps"]["cam1"] == {"method": "camera_pulses_1to1", "frames": 2, "pulses": 2}

    v0 = rows(folder / "VideoTimestamps_cam0.csv", ["host_elapsed_s", "camera_timestamp_ns", "harp_elapsed_s"])
    v1 = rows(folder / "VideoTimestamps_cam1.csv", ["host_elapsed_s", "camera_timestamp_ns", "harp_elapsed_s"])
    p0 = rows(folder / "CameraPulses_cam0.csv", ["harp_elapsed_s"])
    p1 = rows(folder / "CameraPulses_cam1.csv", ["harp_elapsed_s"])
    assert [r["harp_elapsed_s"] for r in v0] == [r["harp_elapsed_s"] for r in p0]
    assert [r["harp_elapsed_s"] for r in v1] == [r["harp_elapsed_s"] for r in p1]
    # Simultaneous Cam 0 (B1) and Cam 1 (B2 -> aligned to B1) triggers agree within < 100 us.
    assert abs(float(v0[0]["harp_elapsed_s"]) - float(v1[0]["harp_elapsed_s"])) < 0.0001
    assert abs(float(v0[1]["harp_elapsed_s"]) - float(v1[1]["harp_elapsed_s"])) < 0.0001


@pytest.mark.parametrize("program", ["gonogo", "aud_response"])
def test_behavioral_gonogo_and_auditory_log_harp_elapsed_in_responsestat_and_sounds(tmp_path, program):
    sound = TaskSoundWire()
    wire = TaskWire(sound, lick=(program == "gonogo"))
    controller, _ = controller_for(wire, sound)
    settings = (
        behavior_task_settings(
            tmp_path,
            "gonogo",
            number_of_trials=2,
            percentage_go_trials=50,
            go_response_window=0.12,
            nogo_response_window=0.06,
            post_session_capture_s=0.04,
        )
        if program == "gonogo"
        else behavior_task_settings(
            tmp_path,
            "aud_response",
            sound_spec="2:1, 3:1",
            tone_duration=0.02,
            post_session_capture_s=0.04,
        )
    )
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.IDLE, timeout=8)
    finally:
        controller.shutdown()

    folder, summary = finished(tmp_path)
    assert summary["result"] == "completed", summary

    sound_rows = rows(folder / "sounds.csv", ["sound_index", "elapsed_time_s", "harp_elapsed_s"])
    assert len(sound_rows) >= 2
    assert all(r["harp_elapsed_s"] != "" for r in sound_rows)

    if program == "gonogo":
        resp_rows = rows(
            folder / "ResponseStat.csv",
            [
                "trial", "trial_type", "is_catch", "response",
                "reaction_time_s", "iti_s", "penalty_s", "timestamp_s", "harp_elapsed_s",
            ],
        )
        assert len(resp_rows) == 2
        assert all(r["harp_elapsed_s"] != "" for r in resp_rows)
        state_rows = rows(
            folder / "GoTone_StateTransitions.csv",
            ["trial", "state_id", "elapsed_time_s", "harp_elapsed_s"],
        )
        assert state_rows and all(r["harp_elapsed_s"] != "" for r in state_rows)
    else:
        state_rows = rows(
            folder / "StateTransitions.csv",
            ["trial", "state_id", "elapsed_time_s", "harp_elapsed_s"],
        )
        assert state_rows and all(r["harp_elapsed_s"] != "" for r in state_rows)


def test_pwm_periodic_cycles_stop_on_harp_bounds_preventing_phantom_row(tmp_path):
    from two_camera.outputs import PulseOutput

    out = PulseOutput(
        3,
        lambda ch, hi: 0.0,
        enabled=True,
        width_s=0.1,
        interval_s=1.0,
        marker_mode=True,
        hardware_pwm=True,
        pwm_frequency_hz=1,
        write_pwm_state=lambda hi: 0.0,
    )
    out.open_log(tmp_path / "DO3Pulses.csv", t0=0.0)
    try:
        # PC clock ran slightly fast (+40 ppm): stop_perf > 269.0 while stop_harp < 269.0.
        # Only periodic cycles 1..268 exist on Harp (total 268 rows); no phantom 269th row.
        out._log_pwm_periodic_cycles(
            start_perf=2.400000,
            stop_perf=271.400500,  # 269.000500 s on PC
            period_s=1.0,
            start_harp=2.430000,
            stop_harp=271.420000,  # 268.990000 s on Harp -> cycle 269 did NOT fire
        )
    finally:
        out.close()

    logged = rows(tmp_path / "DO3Pulses.csv", PULSE_COLUMNS)
    assert len(logged) == 268
    assert all(r["rising_harp_elapsed_s"] and r["falling_harp_elapsed_s"] for r in logged)
    assert len(out.alignment_edges) == 268 * 2


