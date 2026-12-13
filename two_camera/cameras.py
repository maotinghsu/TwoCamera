"""FLIR Spinnaker capture with independent logical camera channels."""

from __future__ import annotations

import csv
import dataclasses
import logging
import queue
import threading
import time
from collections import deque
from typing import Any

from .session import RecordingSession
from .settings import CameraSettings
from .video_writer import (
    MIN_NVENC_HEIGHT,
    MIN_NVENC_WIDTH,
    VIDEO_ENCODER_FMP4_AVI,
    VIDEO_ENCODER_NVENC_MP4,
    NvencFfmpegWriter,
    OpenCvVideoWriter,
    detect_nvenc_ffmpeg,
)

log = logging.getLogger(__name__)

EXPOSURE_DUTY = 0.8


@dataclasses.dataclass(frozen=True)
class CameraSpec:
    channel: int
    serial: str
    frame_rate_hz: int
    exposure_us: float | None
    roi: tuple[int, int, int, int] | None
    trigger_port: str = ""
    save_video: bool | None = None

    @classmethod
    def from_settings(
        cls,
        settings: CameraSettings,
        *,
        save_video_override: bool | None = None,
    ) -> "CameraSpec":
        save_flag = (
            save_video_override
            if save_video_override is not None
            else getattr(settings, "save_video", None)
        )
        return cls(
            channel=settings.channel,
            serial=settings.serial,
            frame_rate_hz=int(settings.frame_rate_hz),
            exposure_us=(
                float(settings.exposure_us)
                if settings.exposure_us > 0
                else None
            ),
            roi=settings.roi,
            trigger_port=str(getattr(settings, "resolved_trigger_port", "") or ""),
            save_video=save_flag,
        )


class SpinnakerRecorder:
    """Acquire, preview, timestamp, and optionally save selected FLIR cameras."""

    def __init__(
        self,
        specs: tuple[CameraSpec, ...] | list[CameraSpec],
        *,
        fourcc: str = "FMP4",
        pixel_format: str = "Mono8",
        save_video: bool,
        video_encoder: str = VIDEO_ENCODER_FMP4_AVI,
        max_queue: int = 200,
        pyspin: Any | None = None,
        cv2_module: Any | None = None,
        nvenc_writer_factory: Any | None = None,
        on_configured: Any | None = None,
        on_channel_update: Any | None = None,
    ) -> None:
        ordered = tuple(sorted(specs, key=lambda spec: spec.channel))
        channels = [spec.channel for spec in ordered]
        if not ordered or len(channels) != len(set(channels)):
            raise ValueError("Provide one or two unique camera channel specs")
        if any(channel not in (0, 1) for channel in channels):
            raise ValueError("Camera channels must be 0 or 1")
        self.specs = ordered
        self.fourcc = fourcc
        self.pixel_format = pixel_format
        self.save_video = bool(save_video)
        self.video_encoder = str(video_encoder)
        self.max_queue = int(max_queue)
        self._PySpin = pyspin
        self._cv2 = cv2_module
        self._cv2_injected = cv2_module is not None
        self._nvenc_writer_factory = nvenc_writer_factory
        self._on_configured = on_configured
        self._on_channel_update = on_channel_update
        self._channel_shapes: dict[int, tuple[int, int, int]] = {}
        self._resolved_encoder = (
            self.video_encoder if self.save_video else "preview"
        )
        self._nvenc_ffmpeg_path: str | None = None
        self._encoder_fallback_reason = ""

        self._system = None
        self._camera_list = None
        self._cameras: dict[int, Any] = {}
        self._acquiring: set[int] = set()
        self._writers: dict[int, Any] = {}
        self._timestamp_files: dict[int, Any] = {}
        self._timestamp_writers: dict[int, Any] = {}
        self._queues: dict[int, queue.Queue] = {}
        self._grab_threads: dict[int, threading.Thread] = {}
        self._save_threads: dict[int, threading.Thread] = {}
        self._stop_flag = threading.Event()
        self._t0 = 0.0
        self._started = False
        self._force_preview = False
        self.mode = "idle"
        self.triggered = False

        self._metrics_lock = threading.Lock()
        self._latest_frames: dict[int, Any] = {}
        self._latest_frame_counts: dict[int, int] = {
            spec.channel: 0 for spec in ordered
        }
        self._captured_frames: dict[int, int] = {
            spec.channel: 0 for spec in ordered
        }
        self._saved_frames: dict[int, int] = {
            spec.channel: 0 for spec in ordered
        }
        self._dropped_frames: dict[int, int] = {
            spec.channel: 0 for spec in ordered
        }
        self._timeouts: dict[int, int] = {
            spec.channel: 0 for spec in ordered
        }
        self._errors: dict[int, str] = {
            spec.channel: "" for spec in ordered
        }
        self._fps_windows: dict[int, deque[tuple[float, int]]] = {
            spec.channel: deque(maxlen=240) for spec in ordered
        }
        self._measured_fps_host: dict[int, float] = {}
        self._measured_fps_camera: dict[int, float] = {}
        self._last_frame_id: dict[int, int | None] = {
            spec.channel: None for spec in ordered
        }
        self._frame_id_gaps: dict[int, int] = {
            spec.channel: 0 for spec in ordered
        }
        self._missed_hardware_frames: dict[int, int] = {
            spec.channel: 0 for spec in ordered
        }

    def _spec_saves_video(self, spec: CameraSpec) -> bool:
        if self._force_preview:
            return False
        if spec.save_video is not None:
            return bool(spec.save_video)
        return self.save_video

    def _any_saving(self) -> bool:
        return any(self._spec_saves_video(spec) for spec in self.specs)

    def start_preview(self) -> None:
        self._force_preview = True
        try:
            self.start(session=None, t0=time.perf_counter(), triggered=False)
        except Exception:
            self._force_preview = False
            raise

    def start(
        self,
        session: RecordingSession | None,
        *,
        t0: float,
        triggered: bool,
    ) -> None:
        if self._started:
            raise RuntimeError("Camera recorder is already started")
        if not triggered and session is None:
            self._force_preview = True
        any_saving = self._any_saving()
        if any_saving and session is None:
            raise ValueError("A recording session is required when saving video")
        self._load_dependencies()
        self._stop_flag.clear()
        self._t0 = float(t0)
        self.triggered = bool(triggered)
        self.mode = "recording" if any_saving else "preview"
        try:
            self._system = self._PySpin.System.GetInstance()
            self._camera_list = self._system.GetCameras()
            log.info(
                "Spinnaker detected %d camera(s)",
                self._camera_list.GetSize(),
            )

            # Configure every selected camera before opening acquisition on any
            # camera. A failure therefore rolls back as one atomic startup.
            for spec in self.specs:
                camera = self._camera_list.GetBySerial(spec.serial)
                if camera is None or not camera.IsValid():
                    raise RuntimeError(
                        f"Camera {spec.channel} with serial {spec.serial!r} "
                        "was not found"
                    )
                self._initialize_with_retry(camera, spec, triggered)
                self._cameras[spec.channel] = camera
                w = int(camera.Width.GetValue())
                h = int(camera.Height.GetValue())
                ch_depth = 1 if self.pixel_format.lower() == "mono8" else 3
                self._channel_shapes[spec.channel] = (h, w, ch_depth)

            saving_specs = [s for s in self.specs if self._spec_saves_video(s)]
            if saving_specs:
                if (
                    self._resolved_encoder == VIDEO_ENCODER_NVENC_MP4
                    and self._nvenc_writer_factory is None
                    and any(
                        int(self._cameras[s.channel].Width.GetValue()) < MIN_NVENC_WIDTH
                        or int(self._cameras[s.channel].Height.GetValue()) < MIN_NVENC_HEIGHT
                        for s in saving_specs
                    )
                ):
                    self._resolved_encoder = VIDEO_ENCODER_FMP4_AVI
                    self._encoder_fallback_reason = (
                        f"Camera ROI is smaller than NVENC minimum "
                        f"({MIN_NVENC_WIDTH}x{MIN_NVENC_HEIGHT}); fell back to CPU FMP4 AVI."
                    )
                    log.warning("%s", self._encoder_fallback_reason)
                    self._ensure_cv2()
                for spec in saving_specs:
                    self._open_outputs(spec, session)

            if self._on_configured is not None:
                self._on_configured(dict(self._channel_shapes))

            for spec in self.specs:
                channel = spec.channel
                camera = self._cameras[channel]
                camera.BeginAcquisition()
                self._acquiring.add(channel)
                frame_queue = self._queues.get(channel)
                grabber = threading.Thread(
                    target=self._grab_loop,
                    args=(spec, camera, frame_queue),
                    name=f"spin-grab-{channel}",
                    daemon=True,
                )
                self._grab_threads[channel] = grabber
                if frame_queue is not None:
                    saver = threading.Thread(
                        target=self._save_loop,
                        args=(channel, frame_queue),
                        name=f"spin-save-{channel}",
                        daemon=True,
                    )
                    self._save_threads[channel] = saver
                    saver.start()
                grabber.start()
            self._started = True
            log.info(
                "Started selected camera channels %s (%s)",
                [spec.channel for spec in self.specs],
                self.mode,
            )
        except Exception:
            log.exception("Camera startup failed; rolling back all selected cameras")
            self.stop()
            raise

    def stop(self) -> None:
        self._stop_flag.set()
        # Let each grab loop leave GetNextImage on its own before calling any
        # other PySpin method on that CameraPtr. Calling EndAcquisition while a
        # second thread is inside GetNextImage can crash in the native Spinnaker
        # runtime (there is no Python exception to catch).
        for thread in list(self._grab_threads.values()):
            thread.join(timeout=1.0)
        still_grabbing = {
            channel
            for channel, thread in self._grab_threads.items()
            if thread.is_alive()
        }
        # GetNextImage has a bounded timeout, so this is only a failsafe for a
        # wedged driver call. EndAcquisition normally runs after every grabber
        # has already exited.
        for channel in still_grabbing:
            camera = self._cameras.get(channel)
            if camera is not None and channel in self._acquiring:
                try:
                    camera.EndAcquisition()
                except Exception:
                    pass
            del camera
        for channel in still_grabbing:
            self._grab_threads[channel].join(timeout=2.0)

        for channel in tuple(self._acquiring):
            camera = self._cameras.get(channel)
            if camera is not None:
                try:
                    camera.EndAcquisition()
                except Exception:
                    pass
            del camera
        self._acquiring.clear()

        for channel, frame_queue in list(self._queues.items()):
            try:
                frame_queue.put_nowait(None)
            except queue.Full:
                log.warning(
                    "Camera %d save queue remained full during shutdown",
                    channel,
                )
        for thread in list(self._save_threads.values()):
            thread.join(timeout=5.0)

        for writer in list(self._writers.values()):
            try:
                writer.release()
            except Exception:
                pass
        for fh in list(self._timestamp_files.values()):
            try:
                fh.flush()
                fh.close()
            except Exception:
                pass

        # PySpin requires every CameraPtr wrapper to be destroyed before
        # CameraList.Clear() / System.ReleaseInstance(). In particular, Python
        # keeps a for-loop variable alive after the loop; explicitly deleting
        # it here prevents a deterministic native ucrtbase.dll crash on Stop.
        PySpin = self._PySpin
        camera_refs = list(self._cameras.values())
        self._cameras.clear()
        for camera in camera_refs:
            if PySpin is not None:
                try:
                    camera.TriggerMode.SetValue(PySpin.TriggerMode_Off)
                except Exception:
                    pass
            try:
                camera.DeInit()
            except Exception:
                pass
            del camera
        camera_refs.clear()

        if self._camera_list is not None:
            try:
                self._camera_list.Clear()
            except Exception:
                pass
        if self._system is not None:
            try:
                self._system.ReleaseInstance()
            except Exception:
                pass
        self._camera_list = None
        self._system = None
        self._writers.clear()
        self._timestamp_files.clear()
        self._timestamp_writers.clear()
        self._queues.clear()
        self._grab_threads.clear()
        self._save_threads.clear()
        self._started = False
        self._force_preview = False
        self.mode = "idle"

    def preview_snapshot(self) -> dict[int, dict[str, Any]]:
        with self._metrics_lock:
            return {
                spec.channel: {
                    "frame": self._latest_frames.get(spec.channel),
                    "frame_version": self._latest_frame_counts.get(
                        spec.channel, 0
                    ),
                    "captured": self._captured_frames.get(spec.channel, 0),
                    "saved": self._saved_frames.get(spec.channel, 0),
                    "dropped": self._dropped_frames.get(spec.channel, 0),
                    "timeouts": self._timeouts.get(spec.channel, 0),
                    "frame_id_gaps": self._frame_id_gaps.get(spec.channel, 0),
                    "missed_hardware_frames": self._missed_hardware_frames.get(
                        spec.channel, 0
                    ),
                    "buffer_handling_mode": (
                        "OldestFirst"
                        if self._spec_saves_video(spec)
                        else "NewestOnly"
                    ),
                    "fps_host": self._measured_fps_host.get(spec.channel, 0.0),
                    "fps_camera": self._measured_fps_camera.get(
                        spec.channel, 0.0
                    ),
                    "error": self._errors.get(spec.channel, ""),
                    "set_fps": spec.frame_rate_hz,
                    "mode": self.mode,
                    "triggered": self.triggered,
                    "save_video": self._spec_saves_video(spec),
                    "video_encoder": (
                        self._resolved_encoder
                        if self._spec_saves_video(spec)
                        else "preview"
                    ),
                    "encoder_fallback": (
                        self._encoder_fallback_reason
                        if self._spec_saves_video(spec)
                        else ""
                    ),
                }
                for spec in self.specs
            }

    def summary(self) -> dict[int, dict[str, Any]]:
        snapshot = self.preview_snapshot()
        for item in snapshot.values():
            item.pop("frame", None)
        return snapshot

    @property
    def channel_shapes(self) -> dict[int, tuple[int, int, int]]:
        return dict(self._channel_shapes)

    def _notify_channel_update(
        self, channel: int, frame: Any | None = None
    ) -> None:
        cb = self._on_channel_update
        if cb is None:
            return
        with self._metrics_lock:
            metrics = {
                "frame_version": self._latest_frame_counts.get(channel, 0),
                "captured": self._captured_frames.get(channel, 0),
                "saved": self._saved_frames.get(channel, 0),
                "dropped": self._dropped_frames.get(channel, 0),
                "timeouts": self._timeouts.get(channel, 0),
                "frame_id_gaps": self._frame_id_gaps.get(channel, 0),
                "missed_hardware_frames": self._missed_hardware_frames.get(channel, 0),
                "fps_host": self._measured_fps_host.get(channel, 0.0),
                "fps_camera": self._measured_fps_camera.get(channel, 0.0),
                "error": self._errors.get(channel, ""),
            }
        try:
            cb(channel, frame, metrics)
        except Exception:
            log.debug("Camera %d update callback failed", channel, exc_info=True)

    def _ensure_cv2(self) -> None:
        if self._cv2 is None:
            try:
                import cv2
            except ImportError as exc:
                raise RuntimeError(
                    "OpenCV is unavailable in the active environment."
                ) from exc
            self._cv2 = cv2

    def _load_dependencies(self) -> None:
        if self._PySpin is None:
            try:
                import PySpin
            except ImportError as exc:
                raise RuntimeError(
                    "PySpin is unavailable. Run this project with the existing "
                    "rig conda environment and installed Spinnaker SDK."
                ) from exc
            self._PySpin = PySpin
        if not self._any_saving():
            return
        self._encoder_fallback_reason = ""
        use_nvenc = self.video_encoder == VIDEO_ENCODER_NVENC_MP4 and (
            self._nvenc_writer_factory is not None or not self._cv2_injected
        )
        if use_nvenc:
            if self._nvenc_writer_factory is None:
                ffmpeg_path = detect_nvenc_ffmpeg()
                if ffmpeg_path is None:
                    self._resolved_encoder = VIDEO_ENCODER_FMP4_AVI
                    self._encoder_fallback_reason = (
                        "GPU H.264 NVENC (FFmpeg) is unavailable; fell back to CPU FMP4 AVI."
                    )
                    log.warning("%s", self._encoder_fallback_reason)
                else:
                    self._resolved_encoder = VIDEO_ENCODER_NVENC_MP4
                    self._nvenc_ffmpeg_path = ffmpeg_path
            else:
                self._resolved_encoder = VIDEO_ENCODER_NVENC_MP4
        else:
            self._resolved_encoder = VIDEO_ENCODER_FMP4_AVI
        if self._resolved_encoder == VIDEO_ENCODER_FMP4_AVI:
            self._ensure_cv2()

    def _initialize_with_retry(
        self, camera: Any, spec: CameraSpec, triggered: bool
    ) -> None:
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                camera.Init()
                self._configure_camera(camera, spec, triggered)
                return
            except Exception as exc:
                last_error = exc
                log.warning(
                    "Camera %d (%s) init attempt %d/3 failed: %s",
                    spec.channel,
                    spec.serial,
                    attempt,
                    exc,
                )
                try:
                    if camera.IsInitialized():
                        camera.DeInit()
                except Exception:
                    pass
                time.sleep(1.0)
        raise RuntimeError(
            f"Camera {spec.channel} ({spec.serial}) failed to initialize after "
            f"3 attempts: {last_error}. Close SpinView/Python, then unplug both "
            "USB3 cables for 10 seconds if the link is wedged."
        ) from last_error

    def _open_outputs(
        self, spec: CameraSpec, session: RecordingSession
    ) -> None:
        camera = self._cameras[spec.channel]
        width = int(camera.Width.GetValue())
        height = int(camera.Height.GetValue())
        is_color = self.pixel_format.lower() != "mono8"
        writer = None
        if self._resolved_encoder == VIDEO_ENCODER_NVENC_MP4:
            mp4_path = session.video_path(
                spec.channel, encoder=VIDEO_ENCODER_NVENC_MP4
            )
            try:
                if self._nvenc_writer_factory is not None:
                    writer = self._nvenc_writer_factory(
                        mp4_path,
                        width,
                        height,
                        float(spec.frame_rate_hz),
                        pixel_format=self.pixel_format,
                    )
                else:
                    writer = NvencFfmpegWriter(
                        mp4_path,
                        width,
                        height,
                        float(spec.frame_rate_hz),
                        ffmpeg_path=str(self._nvenc_ffmpeg_path),
                        pixel_format=self.pixel_format,
                    )
                if hasattr(writer, "isOpened") and not writer.isOpened():
                    raise RuntimeError(
                        f"NVENC writer failed to open for Camera {spec.channel}: {mp4_path}"
                    )
            except Exception as exc:
                if writer is not None:
                    try:
                        writer.release()
                    except Exception:
                        pass
                    writer = None
                if self._nvenc_writer_factory is not None or self._writers:
                    raise RuntimeError(
                        f"Could not open the MP4 NVENC writer for Camera {spec.channel}: {exc}"
                    ) from exc
                self._resolved_encoder = VIDEO_ENCODER_FMP4_AVI
                self._encoder_fallback_reason = (
                    f"GPU H.264 NVENC failed to open ({exc}); fell back to CPU FMP4 AVI."
                )
                log.warning("%s", self._encoder_fallback_reason)
                self._ensure_cv2()

        if writer is None:
            avi_path = session.video_path(
                spec.channel, encoder=VIDEO_ENCODER_FMP4_AVI
            )
            writer = OpenCvVideoWriter(
                self._cv2,
                avi_path,
                self.fourcc,
                float(spec.frame_rate_hz),
                width,
                height,
                is_color=is_color,
                channel=spec.channel,
            )
        self._writers[spec.channel] = writer

        fh = open(
            session.video_timestamps_path(spec.channel),
            "w",
            newline="",
        )
        timestamp_writer = csv.writer(fh)
        timestamp_writer.writerow(
            ["host_elapsed_s", "camera_timestamp_ns"]
        )
        fh.flush()
        self._timestamp_files[spec.channel] = fh
        self._timestamp_writers[spec.channel] = timestamp_writer
        self._queues[spec.channel] = queue.Queue(maxsize=self.max_queue)

    def _apply_exposure(
        self, camera: Any, spec: CameraSpec, exposure_us: float
    ) -> None:
        PySpin = self._PySpin
        try:
            camera.ExposureMode.SetValue(PySpin.ExposureMode_Timed)
        except Exception as exc:
            log.warning(
                "Camera %d ExposureMode Timed failed: %s",
                spec.channel,
                exc,
            )
        low = float(camera.ExposureTime.GetMin())
        high = float(camera.ExposureTime.GetMax())
        value = min(max(float(exposure_us), low), high)
        camera.ExposureTime.SetValue(value)
        log.info(
            "Camera %d exposure %.1f us (requested %.1f)",
            spec.channel,
            camera.ExposureTime.GetValue(),
            exposure_us,
        )

    @staticmethod
    def _snap_node(node: Any, requested: int) -> int:
        increment = int(node.GetInc() or 1)
        low = int(node.GetMin())
        high = int(node.GetMax())
        value = min(max(int(requested), low), high)
        return low + ((value - low) // increment) * increment

    def _apply_roi(self, camera: Any, spec: CameraSpec) -> None:
        if spec.roi is None:
            return
        width, height, offset_x, offset_y = spec.roi
        for node in (camera.OffsetX, camera.OffsetY):
            node.SetValue(node.GetMin())
        camera.Width.SetValue(self._snap_node(camera.Width, width))
        camera.Height.SetValue(self._snap_node(camera.Height, height))
        camera.OffsetX.SetValue(self._snap_node(camera.OffsetX, offset_x))
        camera.OffsetY.SetValue(self._snap_node(camera.OffsetY, offset_y))
        log.info(
            "Camera %d ROI %dx%d @ (%d,%d)",
            spec.channel,
            camera.Width.GetValue(),
            camera.Height.GetValue(),
            camera.OffsetX.GetValue(),
            camera.OffsetY.GetValue(),
        )

    def _configure_camera(
        self, camera: Any, spec: CameraSpec, triggered: bool
    ) -> None:
        PySpin = self._PySpin
        camera.AcquisitionMode.SetValue(PySpin.AcquisitionMode_Continuous)
        camera.ExposureAuto.SetValue(PySpin.ExposureAuto_Off)
        camera.GainAuto.SetValue(PySpin.GainAuto_Off)
        self._apply_roi(camera, spec)

        exposure = spec.exposure_us
        if exposure is None:
            exposure = EXPOSURE_DUTY * 1_000_000.0 / spec.frame_rate_hz
        self._apply_exposure(camera, spec, exposure)

        pixel_value = getattr(PySpin, f"PixelFormat_{self.pixel_format}")
        camera.PixelFormat.SetValue(pixel_value)
        camera.TriggerMode.SetValue(PySpin.TriggerMode_Off)

        if triggered:
            camera.TriggerSelector.SetValue(PySpin.TriggerSelector_FrameStart)
            camera.TriggerSource.SetValue(PySpin.TriggerSource_Line0)
            camera.TriggerActivation.SetValue(
                PySpin.TriggerActivation_RisingEdge
            )
            try:
                camera.TriggerOverlap.SetValue(PySpin.TriggerOverlap_ReadOut)
            except Exception as exc:
                log.warning(
                    "Camera %d TriggerOverlap ReadOut failed: %s",
                    spec.channel,
                    exc,
                )
            camera.TriggerMode.SetValue(PySpin.TriggerMode_On)

        self._configure_stream_buffers(
            camera,
            spec.channel,
            oldest_first=self._spec_saves_video(spec),
        )

    def _configure_stream_buffers(
        self, camera: Any, channel: int, *, oldest_first: bool
    ) -> None:
        mode_name = "OldestFirst" if oldest_first else "NewestOnly"
        try:
            stream_map = camera.GetTLStreamNodeMap()
            handling = self._PySpin.CEnumerationPtr(
                stream_map.GetNode("StreamBufferHandlingMode")
            )
            entry = handling.GetEntryByName(mode_name)
            handling.SetIntValue(entry.GetValue())
        except Exception as exc:
            log.warning(
                "Camera %d StreamBufferHandlingMode (%s) failed: %s",
                channel,
                mode_name,
                exc,
            )
        if oldest_first:
            try:
                stream_map = camera.GetTLStreamNodeMap()
                count_mode = self._PySpin.CEnumerationPtr(
                    stream_map.GetNode("StreamBufferCountMode")
                )
                manual_entry = count_mode.GetEntryByName("Manual")
                count_mode.SetIntValue(manual_entry.GetValue())
                buf_count = self._PySpin.CIntegerPtr(
                    stream_map.GetNode("StreamBufferCountManual")
                )
                target = max(
                    int(buf_count.GetMin()), min(64, int(buf_count.GetMax()))
                )
                buf_count.SetValue(target)
            except Exception:
                pass

    def _update_fps(
        self, channel: int, host_elapsed: float, camera_timestamp: int
    ) -> None:
        with self._metrics_lock:
            self._update_fps_locked(channel, host_elapsed, camera_timestamp)

    def _update_fps_locked(
        self, channel: int, host_elapsed: float, camera_timestamp: int
    ) -> None:
        window = self._fps_windows[channel]
        window.append((host_elapsed, camera_timestamp))
        if len(window) < 2:
            return
        first_host, first_camera = window[0]
        last_host, last_camera = window[-1]
        if last_host > first_host:
            self._measured_fps_host[channel] = (
                len(window) - 1
            ) / (last_host - first_host)
        if (
            first_camera
            and last_camera
            and last_camera > first_camera
        ):
            self._measured_fps_camera[channel] = (
                len(window) - 1
            ) / ((last_camera - first_camera) / 1_000_000_000.0)

    def _grab_loop(
        self,
        spec: CameraSpec,
        camera: Any,
        frame_queue: queue.Queue | None,
    ) -> None:
        channel = spec.channel
        frame_index = 0
        consecutive_timeouts = 0
        last_report = time.perf_counter()
        last_gap_log = 0.0
        gap_log_count = 0
        suppressed_gaps = 0
        suppressed_missed = 0
        preview_target_hz = 50.0 if channel == 0 else 30.0
        stride = max(
            1, int(round(float(spec.frame_rate_hz) / preview_target_hz))
        )
        while not self._stop_flag.is_set():
            try:
                # A short bounded wait keeps Stop responsive and lets the grab
                # thread exit before native acquisition teardown begins.
                image = camera.GetNextImage(250)
            except Exception as exc:
                if self._stop_flag.is_set():
                    break
                consecutive_timeouts += 1
                with self._metrics_lock:
                    self._timeouts[channel] += 1
                    if consecutive_timeouts >= 3:
                        self._errors[channel] = (
                            "No frames arriving; check Harp trigger output, "
                            "wiring, and Line0 trigger configuration."
                        )
                self._notify_channel_update(channel, None)
                if (
                    consecutive_timeouts in (1, 3)
                    or time.perf_counter() - last_report > 5.0
                ):
                    log.warning(
                        "Camera %d has %d consecutive frame timeouts: %s",
                        channel,
                        consecutive_timeouts,
                        exc,
                    )
                    last_report = time.perf_counter()
                continue
            consecutive_timeouts = 0
            if image.IsIncomplete():
                image.Release()
                continue
            host_elapsed = time.perf_counter() - self._t0
            try:
                camera_timestamp = int(image.GetTimeStamp())
            except Exception:
                camera_timestamp = 0
            try:
                frame_id: int | None = int(image.GetFrameID())
            except Exception:
                frame_id = None
            want_preview = (frame_index % stride == 0)
            want_save = (frame_queue is not None)
            array = image.GetNDArray().copy() if (want_preview or want_save) else None
            image.Release()

            gap_warning: tuple[int, int, int] | None = None
            with self._metrics_lock:
                self._update_fps_locked(channel, host_elapsed, camera_timestamp)
                self._captured_frames[channel] = frame_index + 1
                self._errors[channel] = ""
                if frame_id is not None:
                    prev_id = self._last_frame_id.get(channel)
                    if prev_id is not None and frame_id > prev_id + 1:
                        missed = frame_id - prev_id - 1
                        self._frame_id_gaps[channel] += 1
                        self._missed_hardware_frames[channel] += missed
                        gap_warning = (prev_id, frame_id, missed)
                    self._last_frame_id[channel] = frame_id
                if want_preview and array is not None:
                    self._latest_frames[channel] = array
                    self._latest_frame_counts[channel] += 1

            if gap_warning is not None:
                prev_id, cur_id, missed = gap_warning
                now_gap = time.perf_counter()
                gap_log_count += 1
                if gap_log_count <= 3 or (now_gap - last_gap_log >= 5.0):
                    extra = (
                        f" (+{suppressed_gaps} suppressed gap(s), {suppressed_missed} missed frame(s))"
                        if suppressed_gaps
                        else ""
                    )
                    log.warning(
                        "Camera %d hardware FrameID gap: %d -> %d (%d missed frame(s))%s",
                        channel,
                        prev_id,
                        cur_id,
                        missed,
                        extra,
                    )
                    last_gap_log = now_gap
                    suppressed_gaps = 0
                    suppressed_missed = 0
                else:
                    suppressed_gaps += 1
                    suppressed_missed += missed

            if want_save and array is not None:
                try:
                    frame_queue.put_nowait(
                        (
                            frame_index,
                            host_elapsed,
                            camera_timestamp,
                            array,
                        )
                    )
                except queue.Full:
                    with self._metrics_lock:
                        self._dropped_frames[channel] += 1
                    log.warning(
                        "Camera %d save queue full; dropping frame %d",
                        channel,
                        frame_index,
                    )
            self._notify_channel_update(
                channel, array if want_preview else None
            )
            frame_index += 1

    def _save_loop(
        self, channel: int, frame_queue: queue.Queue
    ) -> None:
        writer = self._writers[channel]
        timestamp_writer = self._timestamp_writers[channel]
        timestamp_file = self._timestamp_files[channel]
        last_flush = time.perf_counter()
        try:
            while True:
                try:
                    item = frame_queue.get(timeout=0.5)
                except queue.Empty:
                    if self._stop_flag.is_set():
                        return
                    continue
                if item is None:
                    return
                _frame_index, host_elapsed, camera_timestamp, array = item
                try:
                    writer.write(array)
                    timestamp_writer.writerow(
                        [
                            f"{host_elapsed:.6f}",
                            camera_timestamp,
                        ]
                    )
                    now = time.perf_counter()
                    if now - last_flush >= 1.0:
                        timestamp_file.flush()
                        last_flush = now
                    with self._metrics_lock:
                        self._saved_frames[channel] += 1
                    self._notify_channel_update(channel, None)
                except Exception as exc:
                    with self._metrics_lock:
                        self._errors[channel] = f"Video write failed: {exc}"
                    self._notify_channel_update(channel, None)
                    log.exception("Camera %d video write failed", channel)
        finally:
            try:
                timestamp_file.flush()
            except Exception:
                pass
