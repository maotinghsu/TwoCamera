"""Hardware (NVENC via FFmpeg) and OpenCV video writers for TwoCamera."""

from __future__ import annotations

import logging
import os
import pathlib
import shutil
import subprocess
import sys
from typing import Any

import numpy as np

log = logging.getLogger(__name__)

VIDEO_ENCODER_NVENC_MP4 = "nvenc_h264"
VIDEO_ENCODER_FMP4_AVI = "fmp4_avi"
VIDEO_ENCODERS: dict[str, str] = {
    VIDEO_ENCODER_NVENC_MP4: "GPU H.264 NVENC (.mp4)",
    VIDEO_ENCODER_FMP4_AVI: "CPU FMP4 (.avi)",
}
MIN_NVENC_WIDTH = 160
MIN_NVENC_HEIGHT = 128

_NVENC_CACHE: dict[str, Any] = {"probed": False, "path": None}


def find_ffmpeg_candidates() -> list[str]:
    """Return unique candidate ffmpeg executables in preference order."""
    candidates: list[str] = []
    seen: set[str] = set()

    def add(path_like: str | pathlib.Path | None) -> None:
        if not path_like:
            return
        text = str(path_like).strip()
        if not text:
            return
        resolved = os.path.normcase(os.path.abspath(text))
        if resolved in seen:
            return
        if os.path.isfile(text):
            seen.add(resolved)
            candidates.append(text)

    add(os.environ.get("TWOCAMERA_FFMPEG"))
    add(shutil.which("ffmpeg"))
    try:
        import imageio_ffmpeg

        add(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        pass
    prefix = pathlib.Path(sys.prefix)
    add(prefix / "Library" / "bin" / "ffmpeg.exe")
    # Also check sibling conda envs (e.g. conda base/envs/*/Library/bin/ffmpeg.exe)
    envs_dir = prefix.parent
    if envs_dir.is_dir() and envs_dir.name.lower() == "envs":
        for env_dir in sorted(envs_dir.iterdir()):
            if env_dir.is_dir():
                add(env_dir / "Library" / "bin" / "ffmpeg.exe")
    return candidates


def probe_nvenc_ffmpeg(ffmpeg_path: str) -> bool:
    """Verify that ``ffmpeg_path`` can initialize ``h264_nvenc`` on this GPU."""
    if not ffmpeg_path or not os.path.isfile(ffmpeg_path):
        return False
    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=256x256:r=30",
        "-frames:v",
        "1",
        "-pix_fmt",
        "nv12",
        "-c:v",
        "h264_nvenc",
        "-preset",
        "p4",
        "-bf",
        "0",
        "-color_range",
        "pc",
        "-f",
        "null",
        "-",
    ]
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": 5.0,
    }
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if creationflags:
        kwargs["creationflags"] = creationflags
    try:
        result = subprocess.run(cmd, **kwargs)
    except Exception as exc:
        log.debug("NVENC probe failed for %s: %s", ffmpeg_path, exc)
        return False
    if result.returncode != 0:
        log.debug(
            "NVENC probe returned %d for %s: %s",
            result.returncode,
            ffmpeg_path,
            (result.stderr or "").strip(),
        )
        return False
    return True


def detect_nvenc_ffmpeg(*, refresh: bool = False) -> str | None:
    """Return a cached ffmpeg path supporting ``h264_nvenc``, or ``None``."""
    if not refresh and _NVENC_CACHE["probed"]:
        cached = _NVENC_CACHE["path"]
        if cached is None or os.path.isfile(cached):
            return cached
    found: str | None = None
    for candidate in find_ffmpeg_candidates():
        if probe_nvenc_ffmpeg(candidate):
            found = candidate
            break
    _NVENC_CACHE["probed"] = True
    _NVENC_CACHE["path"] = found
    return found


class NvencFfmpegWriter:
    """Stream raw Mono8/BGR frames to an out-of-process FFmpeg ``h264_nvenc`` pipe."""

    def __init__(
        self,
        output_path: str | pathlib.Path,
        width: int,
        height: int,
        fps: float,
        *,
        ffmpeg_path: str,
        pixel_format: str = "Mono8",
        qp: int = 20,
        preset: str = "p4",
        popen_factory: Any = subprocess.Popen,
    ) -> None:
        self.output_path = pathlib.Path(output_path)
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps)
        self.pixel_format = str(pixel_format)
        self.qp = int(qp)
        self.preset = str(preset)
        self.ffmpeg_path = str(ffmpeg_path)
        self._is_mono = self.pixel_format.lower() == "mono8"
        self._direct_nv12 = (
            self._is_mono and (self.width % 2 == 0) and (self.height % 2 == 0)
        )
        self._uv: bytes | None = (
            bytes([128]) * (self.width * self.height // 2)
            if self._direct_nv12
            else None
        )
        self.command = self._build_command()
        self._closed = False

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": max(1024 * 1024, self.width * self.height * 3),
        }
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if creationflags:
            popen_kwargs["creationflags"] = creationflags
        self._proc = popen_factory(self.command, **popen_kwargs)
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError(
                f"Could not open FFmpeg stdin pipe for {self.output_path}"
            )
        if self._proc.poll() is not None:
            err = self._drain_stderr()
            raise RuntimeError(
                f"NVENC FFmpeg exited immediately (code {self._proc.returncode}): {err}"
            )

    def _build_command(self) -> list[str]:
        input_pix_fmt = (
            "nv12"
            if self._direct_nv12
            else ("gray" if self._is_mono else "bgr24")
        )
        gop = min(max(1, int(round(self.fps))), 60)
        return [
            self.ffmpeg_path,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            input_pix_fmt,
            "-color_range",
            "pc",
            "-s",
            f"{self.width}x{self.height}",
            "-r",
            f"{self.fps:g}",
            "-i",
            "-",
            "-c:v",
            "h264_nvenc",
            "-preset",
            self.preset,
            "-rc",
            "constqp",
            "-qp",
            str(self.qp),
            "-bf",
            "0",
            "-g",
            str(gop),
            "-color_range",
            "pc",
            "-pix_fmt",
            "nv12",
            "-movflags",
            "+frag_keyframe+empty_moov+default_base_moof",
            str(self.output_path),
        ]

    def isOpened(self) -> bool:
        return (
            not self._closed
            and self._proc is not None
            and self._proc.poll() is None
        )

    def write(self, array: np.ndarray) -> None:
        if self._closed or self._proc is None or self._proc.stdin is None:
            raise RuntimeError("NVENC FFmpeg writer is closed")
        frame = np.asarray(array)
        if self._is_mono:
            if frame.ndim != 2 or frame.shape != (self.height, self.width):
                raise ValueError(
                    f"Expected Mono8 frame ({self.height}, {self.width}), got {frame.shape}"
                )
        else:
            if frame.ndim != 3 or frame.shape[:2] != (self.height, self.width):
                raise ValueError(
                    f"Expected color frame ({self.height}, {self.width}, 3), got {frame.shape}"
                )
        if frame.dtype != np.uint8:
            frame = frame.astype(np.uint8, copy=False)
        frame = np.ascontiguousarray(frame)
        try:
            self._proc.stdin.write(memoryview(frame))
            if self._uv is not None:
                self._proc.stdin.write(self._uv)
        except (BrokenPipeError, OSError, ValueError) as exc:
            err = self._drain_stderr()
            detail = err or str(exc)
            raise RuntimeError(f"NVENC FFmpeg write failed: {detail}") from exc

    def _drain_stderr(self) -> str:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return ""
        try:
            if proc.poll() is None:
                proc.wait(timeout=2.0)
            raw = proc.stderr.read()
        except Exception:
            raw = b""
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace").strip()
        return str(raw or "").strip()

    def release(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        err_text = ""
        try:
            if proc.stdin is not None:
                try:
                    proc.stdin.flush()
                except Exception:
                    pass
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                proc.wait(timeout=10.0)
            except Exception:
                log.warning("NVENC FFmpeg did not finish within 10s; terminating")
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
            if proc.stderr is not None:
                try:
                    raw = proc.stderr.read()
                    err_text = (
                        raw.decode("utf-8", errors="replace").strip()
                        if isinstance(raw, bytes)
                        else str(raw or "").strip()
                    )
                except Exception:
                    pass
                finally:
                    try:
                        proc.stderr.close()
                    except Exception:
                        pass
            if proc.returncode not in (0, None):
                log.warning(
                    "NVENC FFmpeg exited with code %s for %s%s",
                    proc.returncode,
                    self.output_path,
                    f": {err_text}" if err_text else "",
                )
        finally:
            self._proc = None


class OpenCvVideoWriter:
    """Thin adapter around ``cv2.VideoWriter`` with unified error handling."""

    def __init__(
        self,
        cv2_module: Any,
        output_path: str | pathlib.Path,
        fourcc: str,
        fps: float,
        width: int,
        height: int,
        *,
        is_color: bool,
        channel: int,
    ) -> None:
        codec = cv2_module.VideoWriter_fourcc(*fourcc)
        writer = cv2_module.VideoWriter(
            str(output_path),
            codec,
            float(fps),
            (int(width), int(height)),
            isColor=bool(is_color),
        )
        if hasattr(writer, "isOpened") and not writer.isOpened():
            try:
                writer.release()
            except Exception:
                pass
            raise RuntimeError(
                f"Could not open the AVI writer for Camera {channel}: {output_path}"
            )
        self._writer = writer

    def isOpened(self) -> bool:
        if hasattr(self._writer, "isOpened"):
            return bool(self._writer.isOpened())
        return True

    def write(self, array: np.ndarray) -> None:
        self._writer.write(array)

    def release(self) -> None:
        if self._writer is not None:
            self._writer.release()
