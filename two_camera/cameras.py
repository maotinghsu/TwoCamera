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

log = logging.getLogger(__name__)

EXPOSURE_DUTY = 0.8


@dataclasses.dataclass(frozen=True)
class CameraSpec:
    channel: int
    serial: str
    frame_rate_hz: int
    exposure_us: float | None
    roi: tuple[int, int, int, int] | None

    @classmethod
    def from_settings(cls, settings: CameraSettings) -> "CameraSpec":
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
        max_queue: int = 200,
        pyspin: Any | None = None,
        cv2_module: Any | None = None,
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
        self.max_queue = int(max_queue)
        self._PySpin = pyspin
        self._cv2 = cv2_module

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

    def start_preview(self) -> None:
        self.start(session=None, t0=time.perf_counter(), triggered=False)

    def start(
        self,
        session: RecordingSession | None,
        *,
        t0: float,
        triggered: bool,
    ) -> None:
        if self._started:
            raise RuntimeError("Camera recorder is already started")
        if self.save_video and session is None:
            raise ValueError("A recording session is required when saving video")
        self._load_dependencies()
        self._stop_flag.clear()
        self._t0 = float(t0)
        self.triggered = bool(triggered)
        self.mode = "recording" if self.save_video else "preview"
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

            if self.save_video:
                for spec in self.specs:
                    self._open_outputs(spec, session)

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
                if self.save_video:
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
                    "fps_host": self._measured_fps_host.get(spec.channel, 0.0),
                    "fps_camera": self._measured_fps_camera.get(
                        spec.channel, 0.0
                    ),
                    "error": self._errors.get(spec.channel, ""),
                    "set_fps": spec.frame_rate_hz,
                    "mode": self.mode,
                    "triggered": self.triggered,
                    "save_video": self.save_video,
                }
                for spec in self.specs
            }

    def summary(self) -> dict[int, dict[str, Any]]:
        snapshot = self.preview_snapshot()
        for item in snapshot.values():
            item.pop("frame", None)
        return snapshot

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
        if self.save_video and self._cv2 is None:
            try:
                import cv2
            except ImportError as exc:
                raise RuntimeError(
                    "OpenCV is unavailable in the active environment."
                ) from exc
            self._cv2 = cv2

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
        codec = self._cv2.VideoWriter_fourcc(*self.fourcc)
        writer = self._cv2.VideoWriter(
            str(session.video_path(spec.channel)),
            codec,
            float(spec.frame_rate_hz),
            (width, height),
            isColor=is_color,
        )
        if hasattr(writer, "isOpened") and not writer.isOpened():
            try:
                writer.release()
            except Exception:
                pass
            raise RuntimeError(
                f"Could not open the AVI writer for Camera {spec.channel}: "
                f"{session.video_path(spec.channel)}"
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

        self._set_newest_only(camera, spec.channel)

    def _set_newest_only(self, camera: Any, channel: int) -> None:
        try:
            stream_map = camera.GetTLStreamNodeMap()
            handling = self._PySpin.CEnumerationPtr(
                stream_map.GetNode("StreamBufferHandlingMode")
            )
            entry = handling.GetEntryByName("NewestOnly")
            handling.SetIntValue(entry.GetValue())
        except Exception as exc:
            log.warning(
                "Camera %d StreamBufferHandlingMode failed: %s",
                channel,
                exc,
            )

    def _update_fps(
        self, channel: int, host_elapsed: float, camera_timestamp: int
    ) -> None:
        with self._metrics_lock:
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
            array = image.GetNDArray().copy()
            image.Release()
            self._update_fps(channel, host_elapsed, camera_timestamp)

            with self._metrics_lock:
                self._captured_frames[channel] = frame_index + 1
                self._errors[channel] = ""
                if frame_index % stride == 0:
                    self._latest_frames[channel] = array
                    self._latest_frame_counts[channel] += 1

            if frame_queue is not None:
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
            frame_index += 1

    def _save_loop(
        self, channel: int, frame_queue: queue.Queue
    ) -> None:
        writer = self._writers[channel]
        timestamp_writer = self._timestamp_writers[channel]
        timestamp_file = self._timestamp_files[channel]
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
                timestamp_file.flush()
                with self._metrics_lock:
                    self._saved_frames[channel] += 1
            except Exception as exc:
                with self._metrics_lock:
                    self._errors[channel] = f"Video write failed: {exc}"
                log.exception("Camera %d video write failed", channel)
