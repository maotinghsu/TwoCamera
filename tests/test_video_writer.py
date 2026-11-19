"""Tests for NVENC FFmpeg writer, OpenCV fallback, and real-GPU MP4 fidelity."""

from __future__ import annotations

import dataclasses
import io
import time

import cv2
import numpy as np
import pytest

import two_camera.cameras as cameras_mod
from two_camera.cameras import CameraSpec, SpinnakerRecorder
from two_camera.session import RecordingSession
from two_camera.settings import (
    RecorderSettings,
    VIDEO_ENCODER_FMP4_AVI,
    VIDEO_ENCODER_NVENC_MP4,
)
from two_camera.video_writer import NvencFfmpegWriter, detect_nvenc_ffmpeg

from .test_cameras import FakeCamera, FakeCv2, FakeImage, FakePySpin, wait_until


class _TrackBuffer(io.BytesIO):
    def close(self) -> None:
        self.closed_flag = True
        self.final_bytes = self.getvalue()
        super().close()


class _FakeProc:
    def __init__(self, *, fail_write: bool = False, stderr_bytes: bytes = b"") -> None:
        self.stdin = _TrackBuffer()
        if fail_write:
            def _broken(_data):
                raise BrokenPipeError("broken pipe")
            self.stdin.write = _broken  # type: ignore[method-assign]
        self.stderr = io.BytesIO(stderr_bytes)
        self.returncode: int | None = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15


def test_nvenc_writer_command_flags_direct_nv12_and_release(tmp_path):
    captured = {}

    def fake_popen(cmd, **kwargs):
        proc = _FakeProc()
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return proc

    out_path = tmp_path / "cam0.mp4"
    writer = NvencFfmpegWriter(
        out_path,
        480,
        360,
        200.0,
        ffmpeg_path="ffmpeg.exe",
        popen_factory=fake_popen,
    )
    assert writer.isOpened()
    cmd = captured["cmd"]
    assert cmd[0] == "ffmpeg.exe"
    assert "-pix_fmt" in cmd
    assert cmd[cmd.index("-pix_fmt") + 1] == "nv12"
    assert cmd[cmd.index("-color_range") + 1] == "pc"
    assert cmd[cmd.index("-c:v") + 1] == "h264_nvenc"
    assert cmd[cmd.index("-preset") + 1] == "p4"
    assert cmd[cmd.index("-rc") + 1] == "constqp"
    assert cmd[cmd.index("-qp") + 1] == "20"
    assert cmd[cmd.index("-bf") + 1] == "0"
    assert cmd[cmd.index("-g") + 1] == "60"
    assert "+frag_keyframe+empty_moov+default_base_moof" in cmd
    assert cmd[-1] == str(out_path)

    frame0 = np.full((360, 480), 42, dtype=np.uint8)
    frame1 = np.full((360, 480), 210, dtype=np.uint8)
    writer.write(frame0)
    writer.write(frame1)
    writer.release()
    writer.release()  # idempotent
    assert not writer.isOpened()

    y_size = 480 * 360
    uv_size = y_size // 2
    raw = writer._proc if writer._proc is not None else None
    assert raw is None
    data = captured["kwargs"]  # sanity
    assert "stdin" in data
    # Inspect captured bytes before close via _TrackBuffer.final_bytes
    # Re-create via helper ref not needed if we grab proc from closure:


def test_nvenc_writer_direct_nv12_payload_layout_and_odd_fallback(tmp_path):
    procs: list[_FakeProc] = []

    def fake_popen(cmd, **_kwargs):
        proc = _FakeProc()
        procs.append((cmd, proc))
        return proc

    writer = NvencFfmpegWriter(
        tmp_path / "even.mp4",
        480,
        360,
        60.0,
        ffmpeg_path="ffmpeg.exe",
        popen_factory=fake_popen,
    )
    frame = np.full((360, 480), 77, dtype=np.uint8)
    writer.write(frame)
    writer.release()
    raw = procs[-1][1].stdin.final_bytes
    y_size = 480 * 360
    uv_size = y_size // 2
    assert len(raw) == y_size + uv_size
    assert raw[:y_size] == bytes([77]) * y_size
    assert raw[y_size:] == bytes([128]) * uv_size

    odd_writer = NvencFfmpegWriter(
        tmp_path / "odd.mp4",
        361,
        271,
        60.0,
        ffmpeg_path="ffmpeg.exe",
        popen_factory=fake_popen,
    )
    cmd = procs[-1][0]
    assert cmd[cmd.index("-pix_fmt") + 1] == "gray"
    assert odd_writer._uv is None
    odd_writer.write(np.zeros((271, 361), dtype=np.uint8))
    odd_writer.release()
    assert len(procs[-1][1].stdin.final_bytes) == 361 * 271


def test_nvenc_writer_reports_stderr_on_broken_pipe(tmp_path):
    def failing_popen(_cmd, **_kwargs):
        return _FakeProc(fail_write=True, stderr_bytes=b"simulated nvenc error\n")

    writer = NvencFfmpegWriter(
        tmp_path / "broken.mp4",
        480,
        360,
        60.0,
        ffmpeg_path="ffmpeg.exe",
        popen_factory=failing_popen,
    )
    with pytest.raises(RuntimeError, match="simulated nvenc error"):
        writer.write(np.zeros((360, 480), dtype=np.uint8))
    writer.release()


def test_recorder_uses_nvenc_factory_and_rolls_back_on_error(tmp_path):
    base = RecorderSettings()
    settings = dataclasses.replace(
        base,
        data_root=str(tmp_path),
        subject_id="nv",
        session_name="mp4",
        video_encoder=VIDEO_ENCODER_NVENC_MP4,
    )
    session = RecordingSession(settings)
    cameras = {
        "20276339": FakeCamera("20276339", images=(FakeImage(1_000_000_000),)),
        "22038047": FakeCamera("22038047", images=(FakeImage(1_000_000_000),)),
    }
    created = []

    class FakeNvenc:
        def __init__(self, path, width, height, fps, *, pixel_format):
            self.path = str(path)
            self.frames = []
            self.released = False
            created.append(self)

        def isOpened(self):
            return True

        def write(self, arr):
            self.frames.append(arr.copy())

        def release(self):
            self.released = True

    recorder = SpinnakerRecorder(
        tuple(CameraSpec.from_settings(c) for c in settings.selected_cameras),
        save_video=True,
        video_encoder=VIDEO_ENCODER_NVENC_MP4,
        pyspin=FakePySpin(cameras),
        nvenc_writer_factory=lambda *a, **kw: FakeNvenc(*a, **kw),
    )
    recorder.start(session, t0=time.perf_counter(), triggered=True)
    wait_until(lambda: recorder.preview_snapshot()[0]["saved"] == 1 and recorder.preview_snapshot()[1]["saved"] == 1)
    recorder.stop()
    assert created[0].path.endswith("_cam0.mp4")
    assert created[1].path.endswith("_cam1.mp4")
    assert all(w.released for w in created)
    assert recorder.summary()[0]["video_encoder"] == VIDEO_ENCODER_NVENC_MP4

    # Rollback when second camera NVENC writer fails to open
    created.clear()
    session2 = RecordingSession(settings)
    cameras2 = {
        "20276339": FakeCamera("20276339"),
        "22038047": FakeCamera("22038047"),
    }

    def fail_second(path, *args, **kwargs):
        w = FakeNvenc(path, *args, **kwargs)
        if "_cam1.mp4" in str(path):
            w.isOpened = lambda: False
        return w

    recorder2 = SpinnakerRecorder(
        tuple(CameraSpec.from_settings(c) for c in settings.selected_cameras),
        save_video=True,
        video_encoder=VIDEO_ENCODER_NVENC_MP4,
        pyspin=FakePySpin(cameras2),
        nvenc_writer_factory=fail_second,
    )
    with pytest.raises(RuntimeError, match="MP4 NVENC writer"):
        recorder2.start(session2, t0=time.perf_counter(), triggered=True)
    assert all(c.deinitialized for c in cameras2.values())
    assert created[0].released


def test_recorder_falls_back_to_fmp4_when_nvenc_unavailable_or_roi_too_small(tmp_path, monkeypatch):
    base = RecorderSettings()
    settings = dataclasses.replace(
        base,
        data_root=str(tmp_path),
        subject_id="fb",
        session_name="avi",
        video_encoder=VIDEO_ENCODER_NVENC_MP4,
        cameras=(
            dataclasses.replace(base.cameras[0], enabled=True),
            dataclasses.replace(base.cameras[1], enabled=False),
        ),
    )
    session = RecordingSession(settings)
    fake_cv2 = FakeCv2()
    monkeypatch.setattr(cameras_mod, "detect_nvenc_ffmpeg", lambda: None)

    recorder = SpinnakerRecorder(
        (CameraSpec.from_settings(settings.selected_cameras[0]),),
        save_video=True,
        video_encoder=VIDEO_ENCODER_NVENC_MP4,
        pyspin=FakePySpin({"20276339": FakeCamera("20276339", images=(FakeImage(1_000_000_000),))}),
    )
    # Force fallback path without cv2_injected short-circuit by supplying cv2 only on _ensure_cv2:
    monkeypatch.setattr(
        recorder,
        "_ensure_cv2",
        lambda: setattr(recorder, "_cv2", fake_cv2),
    )
    recorder.start(session, t0=time.perf_counter(), triggered=True)
    wait_until(lambda: recorder.preview_snapshot()[0]["saved"] == 1)
    summary = recorder.summary()
    recorder.stop()
    assert summary[0]["video_encoder"] == VIDEO_ENCODER_FMP4_AVI
    assert "unavailable" in summary[0]["encoder_fallback"]
    assert fake_cv2.calls[0][0].endswith("_cam0.avi")

    # Small ROI (< 160x128) fallback
    monkeypatch.setattr(cameras_mod, "detect_nvenc_ffmpeg", lambda: "ffmpeg.exe")
    small_settings = dataclasses.replace(
        settings,
        cameras=(
            dataclasses.replace(base.cameras[0], enabled=True, roi=(128, 128, 0, 0)),
            dataclasses.replace(base.cameras[1], enabled=False),
        ),
    )
    small_cam = FakeCamera("20276339", images=(FakeImage(1_000_000_000),))
    fake_cv2_2 = FakeCv2()
    session2 = RecordingSession(small_settings)
    recorder2 = SpinnakerRecorder(
        (CameraSpec.from_settings(small_settings.selected_cameras[0]),),
        save_video=True,
        video_encoder=VIDEO_ENCODER_NVENC_MP4,
        pyspin=FakePySpin({"20276339": small_cam}),
    )
    monkeypatch.setattr(
        recorder2,
        "_ensure_cv2",
        lambda: setattr(recorder2, "_cv2", fake_cv2_2),
    )
    recorder2.start(session2, t0=time.perf_counter(), triggered=True)
    wait_until(lambda: recorder2.preview_snapshot()[0]["saved"] == 1)
    summary2 = recorder2.summary()
    recorder2.stop()
    assert summary2[0]["video_encoder"] == VIDEO_ENCODER_FMP4_AVI
    assert "160x128" in summary2[0]["encoder_fallback"]
    assert fake_cv2_2.calls[0][0].endswith("_cam0.avi")


def test_real_nvenc_mp4_roundtrip_frame_count_seek_and_full_range(tmp_path):
    ffmpeg_path = detect_nvenc_ffmpeg()
    if ffmpeg_path is None:
        pytest.skip("No working h264_nvenc FFmpeg available on this host")
    out_path = tmp_path / "real_nvenc_cam0.mp4"
    n_frames = 60
    writer = NvencFfmpegWriter(
        out_path,
        480,
        360,
        200.0,
        ffmpeg_path=ffmpeg_path,
        pixel_format="Mono8",
    )
    expected = [min(255, i * 4) for i in range(n_frames - 1)] + [255]
    for val in expected:
        writer.write(np.full((360, 480), val, dtype=np.uint8))
    writer.release()

    cap = cv2.VideoCapture(str(out_path))
    try:
        assert cap.isOpened()
        assert int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) == n_frames
        assert cap.get(cv2.CAP_PROP_FPS) == pytest.approx(200.0, abs=0.5)
        decoded = []
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            decoded.append(int(round(float(frame[:, :, 0].mean()))))
        assert len(decoded) == n_frames
        assert all(abs(a - b) <= 2 for a, b in zip(decoded, expected))
        assert min(decoded) <= 2 and max(decoded) >= 253
        for idx in (0, 17, 42, 59):
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            assert ok
            assert abs(int(round(float(frame[:, :, 0].mean()))) - expected[idx]) <= 2
    finally:
        cap.release()
