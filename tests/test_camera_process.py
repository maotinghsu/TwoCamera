"""Tests for isolated camera subprocess, shared_memory preview, and runtime tuning."""

from __future__ import annotations

import csv
import dataclasses
import gc
import time

import numpy as np
import pytest

from two_camera.camera_process import SubprocessCameraRecorder
from two_camera.cameras import CameraSpec, SpinnakerRecorder
from two_camera.controller import RecordingController
from two_camera.runtime_tuning import (
    RuntimeTuningScope,
    collect_gc_iti,
    configure_serial_buffers,
    is_high_res_timer_active,
    pause_gc_window,
)
from two_camera.session import RecordingSession
from two_camera.settings import CameraSettings, RecorderSettings
from two_camera.video_writer import VIDEO_ENCODER_FMP4_AVI


def _wait_until(predicate, timeout: float = 10.0) -> None:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Condition was not met before timeout")


def _synthetic_specs(*, save_video: bool) -> tuple[CameraSpec, CameraSpec]:
    return (
        CameraSpec(
            channel=0,
            serial="SYN-0",
            frame_rate_hz=40,
            exposure_us=1000.0,
            roi=(160, 128, 0, 0),
            save_video=save_video,
        ),
        CameraSpec(
            channel=1,
            serial="SYN-1",
            frame_rate_hz=25,
            exposure_us=1000.0,
            roi=(160, 128, 0, 0),
            save_video=save_video,
        ),
    )


def test_subprocess_preview_shared_memory_frames(tmp_path):
    specs = _synthetic_specs(save_video=False)
    rec = SubprocessCameraRecorder(
        specs,
        save_video=False,
        video_encoder=VIDEO_ENCODER_FMP4_AVI,
        worker_backend="synthetic",
        log_path=str(tmp_path / "camera_worker.log"),
    )
    rec.start_preview()
    try:
        assert rec.mode == "preview"
        assert rec.triggered is False
        _wait_until(
            lambda: all(
                rec.preview_snapshot().get(ch, {}).get("frame_version", 0) >= 3
                for ch in (0, 1)
            ),
            timeout=10.0,
        )
        snap = rec.preview_snapshot()
        for ch in (0, 1):
            info = snap[ch]
            frame = info["frame"]
            assert isinstance(frame, np.ndarray)
            assert frame.shape == (128, 160)
            assert frame.dtype == np.uint8
            assert info["captured"] >= 3
            assert info["saved"] == 0
            assert info["error"] == ""

        # Verify subsequent frames advance version and pixel values
        first_v = snap[0]["frame_version"]
        _wait_until(
            lambda: rec.preview_snapshot().get(0, {}).get("frame_version", 0) > first_v,
            timeout=5.0,
        )
        summary = rec.summary()
        assert "frame" not in summary[0]
        assert summary[0]["captured"] >= snap[0]["captured"]
    finally:
        rec.stop()

    assert rec.mode == "idle"
    final = rec.summary()
    assert final[0]["captured"] >= 3
    assert final[1]["captured"] >= 3
    assert (tmp_path / "camera_worker.log").exists()


def test_subprocess_triggered_recording_writes_videos_and_two_column_timestamps(tmp_path):
    base = RecorderSettings()
    settings = dataclasses.replace(
        base,
        data_root=str(tmp_path),
        subject_id="SubProc",
        session_name="Rec",
        save_video=True,
        video_encoder=VIDEO_ENCODER_FMP4_AVI,
        cameras=(
            CameraSettings(
                channel=0,
                enabled=True,
                serial="SYN-0",
                frame_rate_hz=40,
                exposure_us=1000.0,
                roi=(160, 128, 0, 0),
                save_video=True,
            ),
            CameraSettings(
                channel=1,
                enabled=True,
                serial="SYN-1",
                frame_rate_hz=25,
                exposure_us=1000.0,
                roi=(160, 128, 0, 0),
                save_video=True,
            ),
        ),
    )
    session = RecordingSession(settings)
    specs = _synthetic_specs(save_video=True)
    rec = SubprocessCameraRecorder(
        specs,
        save_video=True,
        video_encoder=VIDEO_ENCODER_FMP4_AVI,
        worker_backend="synthetic",
        log_path=str(tmp_path / "camera_worker.log"),
    )
    t0 = time.perf_counter()
    rec.start(session, t0=t0, triggered=True)
    try:
        assert rec.mode == "recording"
        assert rec.triggered is True
        _wait_until(
            lambda: all(
                rec.summary().get(ch, {}).get("saved", 0) >= 6 for ch in (0, 1)
            ),
            timeout=10.0,
        )
        snap = rec.preview_snapshot()
        assert snap[0]["frame"] is not None
        assert snap[1]["frame"] is not None
    finally:
        rec.stop()

    final = rec.summary()
    for ch in (0, 1):
        assert final[ch]["captured"] >= 6
        assert final[ch]["saved"] == final[ch]["captured"]
        assert final[ch]["dropped"] == 0
        assert final[ch]["error"] == ""

        video_path = session.video_path(ch, encoder=VIDEO_ENCODER_FMP4_AVI)
        assert video_path.exists()
        assert video_path.stat().st_size > 0

        ts_path = session.video_timestamps_path(ch)
        assert ts_path.exists()
        with ts_path.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
        # Exact 2-column schema preserved for backward compatibility
        assert rows[0] == ["host_elapsed_s", "camera_timestamp_ns"]
        data_rows = rows[1:]
        assert len(data_rows) == final[ch]["saved"]
        elapsed = [float(r[0]) for r in data_rows]
        cam_ns = [int(r[1]) for r in data_rows]
        assert all(0.0 <= t < 30.0 for t in elapsed)
        assert all(b >= a for a, b in zip(elapsed, elapsed[1:]))
        assert all(b > a for a, b in zip(cam_ns, cam_ns[1:]))


def test_subprocess_triggered_preview_only_writes_no_video_or_timestamps(tmp_path):
    base = RecorderSettings()
    settings = dataclasses.replace(
        base,
        data_root=str(tmp_path),
        subject_id="SubProc",
        session_name="PrevOnly",
        save_video=False,
        cameras=(
            CameraSettings(
                channel=0,
                enabled=True,
                serial="SYN-0",
                frame_rate_hz=40,
                exposure_us=1000.0,
                roi=(160, 128, 0, 0),
                save_video=False,
            ),
            CameraSettings(
                channel=1,
                enabled=False,
                serial="SYN-1",
                frame_rate_hz=25,
                exposure_us=1000.0,
                roi=(160, 128, 0, 0),
                save_video=False,
            ),
        ),
    )
    session = RecordingSession(settings)
    specs = (_synthetic_specs(save_video=False)[0],)
    rec = SubprocessCameraRecorder(
        specs,
        save_video=False,
        video_encoder=VIDEO_ENCODER_FMP4_AVI,
        worker_backend="synthetic",
        log_path=str(tmp_path / "camera_worker.log"),
    )
    rec.start(session, t0=time.perf_counter(), triggered=True)
    try:
        _wait_until(
            lambda: rec.summary().get(0, {}).get("captured", 0) >= 5,
            timeout=10.0,
        )
    finally:
        rec.stop()

    assert not list(session.folder.glob("*.avi"))
    assert not list(session.folder.glob("*.mp4"))
    assert not list(session.folder.glob("VideoTimestamps_cam*.csv"))


def test_controller_uses_subprocess_capture_when_real_spinnaker_default():
    settings = RecorderSettings()
    ctrl_sub = RecordingController(
        camera_factory=SpinnakerRecorder,
        use_camera_subprocess=True,
    )
    ctrl_inproc = RecordingController(
        camera_factory=SpinnakerRecorder,
        use_camera_subprocess=False,
    )
    try:
        cap_sub = ctrl_sub._make_capture(settings, save_video=True)
        cap_inproc = ctrl_inproc._make_capture(settings, save_video=True)
        assert isinstance(cap_sub, SubprocessCameraRecorder)
        assert isinstance(cap_inproc, SpinnakerRecorder)
    finally:
        ctrl_sub.shutdown()
        ctrl_inproc.shutdown()


def test_runtime_tuning_scope_gc_windows_and_serial_buffer():
    before_thresh = gc.get_threshold()
    scope = RuntimeTuningScope(gc_thresholds=(40_000, 15, 15))
    assert not scope.active
    scope.enter()
    try:
        assert scope.active
        assert gc.get_threshold() == (40_000, 15, 15)
        assert is_high_res_timer_active()
        # Idempotent re-enter
        scope.enter()
        assert scope.active
    finally:
        scope.exit()
    assert not scope.active
    assert gc.get_threshold() == before_thresh
    # Idempotent exit
    scope.exit()

    # Nested pause_gc_window restores GC cleanly
    assert gc.isenabled()
    with pause_gc_window():
        assert not gc.isenabled()
        with pause_gc_window():
            assert not gc.isenabled()
        assert not gc.isenabled()
    assert gc.isenabled()

    assert collect_gc_iti(0) >= 0

    class DummySerial:
        def __init__(self):
            self.calls = []

        def set_buffer_size(self, rx_size=None, tx_size=None):
            self.calls.append((rx_size, tx_size))

    port = DummySerial()
    assert configure_serial_buffers(port, rx_size=131_072, tx_size=16_384) is True
    assert port.calls == [(131_072, 16_384)]
    assert configure_serial_buffers(object()) is False
