"""Isolated camera acquisition subprocess with zero-copy shared_memory preview.

Runs FLIR Spinnaker capture, frame timestamping, and video encoding inside a
dedicated spawned Python process (independent GIL, ABOVE_NORMAL priority, 1 ms
OS timer) while publishing live preview frames and real-time counters to the
GUI process via double-buffered ``multiprocessing.shared_memory`` segments.
"""

from __future__ import annotations

import dataclasses
import logging
import multiprocessing as mp
import pathlib
import struct
import threading
import time
from multiprocessing import shared_memory
from typing import Any

import numpy as np

from .cameras import CameraSpec, SpinnakerRecorder
from .runtime_tuning import RuntimeTuningScope
from .video_writer import VIDEO_ENCODER_FMP4_AVI, VIDEO_ENCODER_NVENC_MP4

log = logging.getLogger(__name__)

# Header layout inside each channel's SharedMemory segment (96 bytes packed,
# 128 bytes reserved before slot 0):
#   seq (Q): even = stable committed snapshot, odd = write in progress
#   active_slot (I): 0 or 1
#   width (I), height (I), depth (I)
#   frame_version (Q), captured (Q), saved (Q), dropped (Q),
#   timeouts (Q), frame_id_gaps (Q), missed_hardware_frames (Q)
#   fps_host (d), fps_camera (d)
HEADER_STRUCT = struct.Struct("<QIIIIQQQQQQQdd")
HEADER_SIZE = 128
assert HEADER_STRUCT.size <= HEADER_SIZE


@dataclasses.dataclass(frozen=True)
class _WorkerSessionPaths:
    """Picklable subset of RecordingSession needed by SpinnakerRecorder."""

    video_paths: dict[tuple[int, str], str]
    timestamp_paths: dict[int, str]
    default_encoder: str

    @classmethod
    def from_session(
        cls, session: Any, specs: tuple[CameraSpec, ...]
    ) -> "_WorkerSessionPaths":
        vpaths: dict[tuple[int, str], str] = {}
        tpaths: dict[int, str] = {}
        for spec in specs:
            for enc in (VIDEO_ENCODER_NVENC_MP4, VIDEO_ENCODER_FMP4_AVI):
                vpaths[(spec.channel, enc)] = str(
                    session.video_path(spec.channel, encoder=enc)
                )
            tpaths[spec.channel] = str(
                session.video_timestamps_path(spec.channel)
            )
        default_enc = str(
            getattr(
                getattr(session, "settings", None),
                "video_encoder",
                VIDEO_ENCODER_NVENC_MP4,
            )
        )
        return cls(
            video_paths=vpaths,
            timestamp_paths=tpaths,
            default_encoder=default_enc,
        )

    def video_path(
        self, channel: int, *, encoder: str | None = None
    ) -> pathlib.Path:
        enc = encoder or self.default_encoder
        return pathlib.Path(self.video_paths[(channel, enc)])

    def video_timestamps_path(self, channel: int) -> pathlib.Path:
        return pathlib.Path(self.timestamp_paths[channel])


class _ShmChannelWriter:
    """Double-buffered seqlock SharedMemory publisher for one camera channel."""

    def __init__(self, height: int, width: int, depth: int) -> None:
        self.height = max(1, int(height))
        self.width = max(1, int(width))
        self.depth = max(1, int(depth))
        self.slot_bytes = self.height * self.width * self.depth
        self.total_bytes = HEADER_SIZE + 2 * self.slot_bytes
        self._shm = shared_memory.SharedMemory(create=True, size=self.total_bytes)
        self.name = self._shm.name
        self._lock = threading.Lock()
        self._seq = 0
        self._active_slot = 0
        self._slot_views = (
            np.ndarray(
                (self.slot_bytes,),
                dtype=np.uint8,
                buffer=self._shm.buf,
                offset=HEADER_SIZE,
            ),
            np.ndarray(
                (self.slot_bytes,),
                dtype=np.uint8,
                buffer=self._shm.buf,
                offset=HEADER_SIZE + self.slot_bytes,
            ),
        )
        HEADER_STRUCT.pack_into(
            self._shm.buf,
            0,
            0,
            0,
            self.width,
            self.height,
            self.depth,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0.0,
            0.0,
        )

    def publish(self, frame: np.ndarray | None, metrics: dict[str, Any]) -> None:
        with self._lock:
            if self._shm is None:
                return
            buf = self._shm.buf
            target_slot = self._active_slot
            w, h, d = self.width, self.height, self.depth
            if frame is not None:
                arr = np.ascontiguousarray(frame, dtype=np.uint8)
                nbytes = int(arr.nbytes)
                if nbytes <= self.slot_bytes:
                    target_slot = 1 - self._active_slot
                    flat = arr.reshape(-1)
                    self._slot_views[target_slot][:nbytes] = flat
                    if arr.ndim == 2:
                        h, w, d = int(arr.shape[0]), int(arr.shape[1]), 1
                    elif arr.ndim == 3:
                        h, w, d = (
                            int(arr.shape[0]),
                            int(arr.shape[1]),
                            int(arr.shape[2]),
                        )
            # Seqlock: odd during header update, even once committed.
            self._seq += 1
            struct.pack_into("<Q", buf, 0, self._seq)
            self._active_slot = target_slot
            HEADER_STRUCT.pack_into(
                buf,
                0,
                self._seq,
                target_slot,
                w,
                h,
                d,
                int(metrics.get("frame_version", 0)),
                int(metrics.get("captured", 0)),
                int(metrics.get("saved", 0)),
                int(metrics.get("dropped", 0)),
                int(metrics.get("timeouts", 0)),
                int(metrics.get("frame_id_gaps", 0)),
                int(metrics.get("missed_hardware_frames", 0)),
                float(metrics.get("fps_host", 0.0)),
                float(metrics.get("fps_camera", 0.0)),
            )
            self._seq += 1
            struct.pack_into("<Q", buf, 0, self._seq)

    def close(self, *, unlink: bool = True) -> None:
        with self._lock:
            shm = self._shm
            self._shm = None
            self._slot_views = ()
        if shm is not None:
            try:
                shm.close()
            except Exception:
                pass
            if unlink:
                try:
                    shm.unlink()
                except Exception:
                    pass


class _ShmChannelReader:
    """Lock-free seqlock SharedMemory reader for one camera channel."""

    def __init__(self, name: str, slot_bytes: int) -> None:
        self.name = name
        self.slot_bytes = int(slot_bytes)
        self._shm: shared_memory.SharedMemory | None = shared_memory.SharedMemory(
            name=name, create=False
        )
        self._cached_version = -1
        self._cached_frame: np.ndarray | None = None
        self._last_metrics: dict[str, Any] = {
            "frame_version": 0,
            "captured": 0,
            "saved": 0,
            "dropped": 0,
            "timeouts": 0,
            "frame_id_gaps": 0,
            "missed_hardware_frames": 0,
            "fps_host": 0.0,
            "fps_camera": 0.0,
        }

    def read(self, *, include_frame: bool = True) -> tuple[dict[str, Any], np.ndarray | None]:
        shm = self._shm
        if shm is None:
            return dict(self._last_metrics), (
                self._cached_frame if include_frame else None
            )
        buf = shm.buf
        for _ in range(4):
            seq1 = struct.unpack_from("<Q", buf, 0)[0]
            if seq1 & 1:
                continue
            (
                _seq,
                active_slot,
                width,
                height,
                depth,
                frame_version,
                captured,
                saved,
                dropped,
                timeouts,
                frame_id_gaps,
                missed_hw,
                fps_host,
                fps_camera,
            ) = HEADER_STRUCT.unpack_from(buf, 0)
            frame_copy: np.ndarray | None = None
            need_copy = (
                include_frame
                and frame_version > 0
                and frame_version != self._cached_version
                and width > 0
                and height > 0
                and depth > 0
            )
            if need_copy:
                nbytes = int(width) * int(height) * int(depth)
                if nbytes <= self.slot_bytes:
                    offset = HEADER_SIZE + (
                        self.slot_bytes if active_slot == 1 else 0
                    )
                    raw = np.frombuffer(
                        buf, dtype=np.uint8, count=nbytes, offset=offset
                    ).copy()
                    shape = (height, width) if depth == 1 else (height, width, depth)
                    frame_copy = raw.reshape(shape)
            seq2 = struct.unpack_from("<Q", buf, 0)[0]
            if seq1 == seq2 and not (seq2 & 1):
                self._last_metrics = {
                    "frame_version": int(frame_version),
                    "captured": int(captured),
                    "saved": int(saved),
                    "dropped": int(dropped),
                    "timeouts": int(timeouts),
                    "frame_id_gaps": int(frame_id_gaps),
                    "missed_hardware_frames": int(missed_hw),
                    "fps_host": float(fps_host),
                    "fps_camera": float(fps_camera),
                }
                if frame_copy is not None:
                    self._cached_version = int(frame_version)
                    self._cached_frame = frame_copy
                return dict(self._last_metrics), (
                    self._cached_frame if include_frame else None
                )
        return dict(self._last_metrics), (
            self._cached_frame if include_frame else None
        )

    def close(self) -> None:
        shm = self._shm
        self._shm = None
        if shm is not None:
            try:
                shm.close()
            except Exception:
                pass


def _build_synthetic_pyspin(config: dict[str, Any]) -> Any:
    """In-worker synthetic PySpin backend used strictly by automated tests."""

    class _Node:
        def __init__(self, value=0, low=0, high=100_000, inc=1):
            self.value = value
            self.low = low
            self.high = high
            self.inc = inc

        def SetValue(self, v):
            self.value = v

        def GetValue(self):
            return self.value

        def GetMin(self):
            return self.low

        def GetMax(self):
            return self.high

        def GetInc(self):
            return self.inc

    class _StreamMap:
        def GetNode(self, _name):
            return self

        def GetEntryByName(self, _name):
            return self

        def GetValue(self):
            return 1

        def SetIntValue(self, _val):
            return None

    class _Image:
        def __init__(self, fid: int, ts_ns: int, w: int, h: int, val: int):
            self._fid = fid
            self._ts_ns = ts_ns
            self._w = w
            self._h = h
            self._val = val

        def IsIncomplete(self):
            return False

        def GetTimeStamp(self):
            return self._ts_ns

        def GetFrameID(self):
            return self._fid

        def GetNDArray(self):
            return np.full((self._h, self._w), self._val % 256, dtype=np.uint8)

        def Release(self):
            return None

    class _Camera:
        def __init__(self, serial: str, fps: int, width: int, height: int):
            self.serial = serial
            self._fps = max(1, int(fps))
            self._period_s = 1.0 / self._fps
            self._frame_id = 0
            self._next_perf = 0.0
            self._acquiring = False
            self.AcquisitionMode = _Node()
            self.ExposureAuto = _Node()
            self.GainAuto = _Node()
            self.ExposureMode = _Node()
            self.ExposureTime = _Node(1000.0, 20.0, 100_000.0, 1)
            self.PixelFormat = _Node()
            self.TriggerMode = _Node()
            self.TriggerSelector = _Node()
            self.TriggerSource = _Node()
            self.TriggerActivation = _Node()
            self.TriggerOverlap = _Node()
            self.Width = _Node(width, 16, 1920, 2)
            self.Height = _Node(height, 16, 1200, 2)
            self.OffsetX = _Node(0, 0, 1000, 2)
            self.OffsetY = _Node(0, 0, 1000, 2)

        def IsValid(self):
            return True

        def Init(self):
            return None

        def IsInitialized(self):
            return True

        def DeInit(self):
            return None

        def BeginAcquisition(self):
            self._acquiring = True
            self._next_perf = time.perf_counter()

        def EndAcquisition(self):
            self._acquiring = False

        def GetTLStreamNodeMap(self):
            return _StreamMap()

        def GetNextImage(self, timeout_ms: int):
            if not self._acquiring:
                raise RuntimeError("not acquiring")
            now = time.perf_counter()
            wait = self._next_perf - now
            if wait > 0:
                time.sleep(min(wait, timeout_ms / 1000.0))
            self._next_perf += self._period_s
            self._frame_id += 1
            ts_ns = int(self._frame_id * self._period_s * 1_000_000_000)
            return _Image(
                self._frame_id,
                ts_ns,
                int(self.Width.GetValue()),
                int(self.Height.GetValue()),
                self._frame_id,
            )

    specs_cfg = config.get("specs", ())
    cameras: dict[str, _Camera] = {}
    for spec in specs_cfg:
        roi = spec.roi
        w = int(roi[0]) if roi else 64
        h = int(roi[1]) if roi else 48
        cameras[spec.serial] = _Camera(spec.serial, spec.frame_rate_hz, w, h)

    class _CamList:
        def GetSize(self):
            return len(cameras)

        def GetBySerial(self, serial: str):
            return cameras.get(serial)

        def Clear(self):
            return None

    class _System:
        @staticmethod
        def GetInstance():
            return _System()

        def GetCameras(self):
            return _CamList()

        def ReleaseInstance(self):
            return None

    class _SyntheticPySpin:
        System = _System
        AcquisitionMode_Continuous = 1
        ExposureAuto_Off = 0
        GainAuto_Off = 0
        ExposureMode_Timed = 1
        PixelFormat_Mono8 = 1
        PixelFormat_BGR8 = 2
        TriggerMode_Off = 0
        TriggerMode_On = 1
        TriggerSelector_FrameStart = 1
        TriggerSource_Line0 = 1
        TriggerActivation_RisingEdge = 1
        TriggerOverlap_ReadOut = 1

        @staticmethod
        def CEnumerationPtr(node):
            return node

        @staticmethod
        def CIntegerPtr(node):
            return node

    return _SyntheticPySpin


def _camera_worker_main(conn: Any, config: dict[str, Any]) -> None:
    """Entry point executed inside the spawned camera worker subprocess."""
    tuning = RuntimeTuningScope()
    tuning.enter()
    writers: dict[int, _ShmChannelWriter] = {}
    recorder: SpinnakerRecorder | None = None
    last_errors: dict[int, str] = {}
    err_lock = threading.Lock()
    try:
        specs: tuple[CameraSpec, ...] = tuple(config["specs"])
        backend = config.get("worker_backend", "pyspin")
        pyspin_mod = (
            _build_synthetic_pyspin(config) if backend == "synthetic" else None
        )
        if config.get("log_path"):
            logging.basicConfig(
                level=logging.INFO,
                format="%(asctime)s %(levelname)-5s %(name)s[cam-proc]: %(message)s",
                handlers=[logging.FileHandler(config["log_path"], encoding="utf-8")],
                force=True,
            )

        def on_configured(shapes: dict[int, tuple[int, int, int]]) -> None:
            for ch, (h, w, d) in shapes.items():
                writers[ch] = _ShmChannelWriter(h, w, d)

        def on_channel_update(
            channel: int, frame: Any | None, metrics: dict[str, Any]
        ) -> None:
            writer = writers.get(channel)
            if writer is not None:
                writer.publish(frame, metrics)
            err = str(metrics.get("error", ""))
            with err_lock:
                if err != last_errors.get(channel, ""):
                    last_errors[channel] = err
                    try:
                        conn.send(("error_update", channel, err))
                    except Exception:
                        pass

        recorder = SpinnakerRecorder(
            specs,
            fourcc=config["fourcc"],
            pixel_format=config["pixel_format"],
            save_video=bool(config["save_video"]),
            video_encoder=config["video_encoder"],
            max_queue=int(config.get("max_queue", 200)),
            pyspin=pyspin_mod,
            on_configured=on_configured,
            on_channel_update=on_channel_update,
        )
        if config.get("preview_mode"):
            recorder.start_preview()
        else:
            recorder.start(
                config["session_paths"],
                t0=float(config["t0"]),
                triggered=bool(config["triggered"]),
            )
        initial_summary = recorder.summary()
        shm_info = {
            ch: {
                "name": w.name,
                "slot_bytes": w.slot_bytes,
                "width": w.width,
                "height": w.height,
                "depth": w.depth,
            }
            for ch, w in writers.items()
        }
        conn.send(
            (
                "started",
                {
                    "shm": shm_info,
                    "summary": initial_summary,
                    "mode": recorder.mode,
                    "triggered": recorder.triggered,
                },
            )
        )

        # Stay alive until parent requests stop or disconnects.
        while True:
            try:
                if not conn.poll(0.05):
                    continue
                msg = conn.recv()
            except (EOFError, OSError, BrokenPipeError):
                break
            if not isinstance(msg, tuple) or not msg:
                continue
            cmd = msg[0]
            if cmd == "stop":
                break
            if cmd == "summary":
                try:
                    conn.send(("summary", recorder.summary()))
                except Exception:
                    break
    except Exception as exc:
        try:
            conn.send(("start_error", f"{type(exc).__name__}: {exc}"))
        except Exception:
            pass
    finally:
        final_summary: dict[int, dict[str, Any]] = {}
        if recorder is not None:
            try:
                recorder.stop()
            except Exception:
                log.exception("Camera subprocess stop failed")
            try:
                final_summary = recorder.summary()
            except Exception:
                final_summary = {}
        try:
            conn.send(("stopped", final_summary))
        except Exception:
            pass
        # Wait briefly for parent to detach before unlinking SharedMemory.
        try:
            if conn.poll(0.5):
                conn.recv()
        except Exception:
            pass
        for writer in writers.values():
            writer.close(unlink=True)
        writers.clear()
        try:
            conn.close()
        except Exception:
            pass
        tuning.exit()


class SubprocessCameraRecorder:
    """SpinnakerRecorder-compatible facade backed by an isolated subprocess."""

    def __init__(
        self,
        specs: tuple[CameraSpec, ...] | list[CameraSpec],
        *,
        fourcc: str = "FMP4",
        pixel_format: str = "Mono8",
        save_video: bool,
        video_encoder: str = VIDEO_ENCODER_FMP4_AVI,
        max_queue: int = 200,
        worker_backend: str = "pyspin",
        log_path: str | None = None,
        startup_timeout_s: float = 20.0,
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
        self._worker_backend = str(worker_backend)
        self._log_path = log_path
        self._startup_timeout_s = float(startup_timeout_s)

        self.mode = "idle"
        self.triggered = False
        self._started = False
        self._proc: mp.Process | None = None
        self._conn: Any = None
        self._readers: dict[int, _ShmChannelReader] = {}
        self._static_meta: dict[int, dict[str, Any]] = {}
        self._errors: dict[int, str] = {spec.channel: "" for spec in ordered}
        self._final_summary: dict[int, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def start_preview(self) -> None:
        self._launch(
            session=None,
            t0=time.perf_counter(),
            triggered=False,
            preview_mode=True,
        )

    def start(
        self,
        session: Any | None,
        *,
        t0: float,
        triggered: bool,
    ) -> None:
        self._launch(
            session=session,
            t0=float(t0),
            triggered=bool(triggered),
            preview_mode=(not triggered and session is None),
        )

    def _launch(
        self,
        *,
        session: Any | None,
        t0: float,
        triggered: bool,
        preview_mode: bool,
    ) -> None:
        if self._started:
            raise RuntimeError("Camera recorder is already started")
        any_saving = (
            False
            if preview_mode
            else any(
                self.save_video if spec.save_video is None else bool(spec.save_video)
                for spec in self.specs
            )
        )
        if any_saving and session is None:
            raise ValueError("A recording session is required when saving video")

        ctx = mp.get_context("spawn")
        parent_conn, child_conn = ctx.Pipe(duplex=True)
        session_paths = (
            _WorkerSessionPaths.from_session(session, self.specs)
            if session is not None
            else None
        )
        config = {
            "specs": self.specs,
            "fourcc": self.fourcc,
            "pixel_format": self.pixel_format,
            "save_video": self.save_video,
            "video_encoder": self.video_encoder,
            "max_queue": self.max_queue,
            "t0": float(t0),
            "triggered": bool(triggered),
            "preview_mode": bool(preview_mode),
            "session_paths": session_paths,
            "worker_backend": self._worker_backend,
            "log_path": self._log_path,
        }
        proc = ctx.Process(
            target=_camera_worker_main,
            args=(child_conn, config),
            name="two-camera-capture-worker",
            daemon=True,
        )
        proc.start()
        child_conn.close()
        self._proc = proc
        self._conn = parent_conn
        try:
            deadline = time.perf_counter() + self._startup_timeout_s
            while True:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    raise TimeoutError(
                        "Camera worker subprocess timed out during startup"
                    )
                if parent_conn.poll(min(0.05, remaining)):
                    msg = parent_conn.recv()
                    if not isinstance(msg, tuple) or not msg:
                        continue
                    kind = msg[0]
                    if kind == "started":
                        payload = msg[1]
                        self.mode = str(payload.get("mode", "preview"))
                        self.triggered = bool(payload.get("triggered", triggered))
                        init_summary = payload.get("summary", {})
                        with self._lock:
                            self._static_meta = {
                                int(ch): dict(meta)
                                for ch, meta in init_summary.items()
                            }
                            self._final_summary = {
                                int(ch): dict(meta)
                                for ch, meta in init_summary.items()
                            }
                            for ch, info in payload.get("shm", {}).items():
                                self._readers[int(ch)] = _ShmChannelReader(
                                    info["name"], int(info["slot_bytes"])
                                )
                        self._started = True
                        return
                    if kind == "start_error":
                        raise RuntimeError(str(msg[1]))
                    if kind == "stopped":
                        raise RuntimeError(
                            "Camera worker subprocess stopped unexpectedly during startup"
                        )
                elif not proc.is_alive():
                    raise RuntimeError(
                        f"Camera worker subprocess exited during startup (code {proc.exitcode})"
                    )
        except Exception:
            self.stop()
            raise

    def _drain_pipe_updates_locked(self) -> None:
        conn = self._conn
        if conn is None:
            return
        while True:
            try:
                if not conn.poll(0.0):
                    break
                msg = conn.recv()
            except Exception:
                break
            if isinstance(msg, tuple) and len(msg) >= 3 and msg[0] == "error_update":
                self._errors[int(msg[1])] = str(msg[2])

    def _snapshot(self, *, include_frame: bool) -> dict[int, dict[str, Any]]:
        with self._lock:
            self._drain_pipe_updates_locked()
            proc = self._proc
            worker_dead = (
                self._started and proc is not None and not proc.is_alive()
            )
            if not self._readers:
                if include_frame:
                    return {
                        ch: {**dict(meta), "frame": None}
                        for ch, meta in self._final_summary.items()
                    }
                return {
                    ch: dict(meta) for ch, meta in self._final_summary.items()
                }
            result: dict[int, dict[str, Any]] = {}
            for spec in self.specs:
                ch = spec.channel
                base = dict(self._static_meta.get(ch, {}))
                reader = self._readers.get(ch)
                if reader is not None:
                    metrics, frame = reader.read(include_frame=include_frame)
                    base.update(metrics)
                else:
                    frame = None
                err = self._errors.get(ch, "")
                if not err and worker_dead:
                    err = (
                        f"Camera subprocess exited unexpectedly "
                        f"(code {proc.exitcode if proc is not None else '?'})"
                    )
                base["error"] = err
                base["mode"] = self.mode
                base["triggered"] = self.triggered
                base["set_fps"] = spec.frame_rate_hz
                if include_frame:
                    base["frame"] = frame
                result[ch] = base
            return result

    def preview_snapshot(self) -> dict[int, dict[str, Any]]:
        return self._snapshot(include_frame=True)

    def summary(self) -> dict[int, dict[str, Any]]:
        with self._lock:
            if not self._started and self._final_summary:
                return {ch: dict(meta) for ch, meta in self._final_summary.items()}
        return self._snapshot(include_frame=False)

    def stop(self) -> None:
        proc = self._proc
        conn = self._conn
        final_summary: dict[int, dict[str, Any]] = {}
        if self._started:
            try:
                final_summary = self.summary()
            except Exception:
                final_summary = {}
        if conn is not None:
            try:
                conn.send(("stop",))
            except Exception:
                pass
            deadline = time.perf_counter() + 15.0
            while time.perf_counter() < deadline:
                try:
                    if conn.poll(0.05):
                        msg = conn.recv()
                        if isinstance(msg, tuple) and msg:
                            if msg[0] == "stopped" and isinstance(msg[1], dict):
                                final_summary = {
                                    int(ch): dict(meta)
                                    for ch, meta in msg[1].items()
                                }
                                break
                            if msg[0] == "error_update" and len(msg) >= 3:
                                with self._lock:
                                    self._errors[int(msg[1])] = str(msg[2])
                    elif proc is not None and not proc.is_alive():
                        break
                except (EOFError, OSError, BrokenPipeError):
                    break
        with self._lock:
            for reader in self._readers.values():
                reader.close()
            self._readers.clear()
            if final_summary:
                for item in final_summary.values():
                    item["mode"] = "idle"
                self._final_summary = final_summary
        if conn is not None:
            try:
                conn.send(("detached",))
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
            self._conn = None
        if proc is not None:
            proc.join(timeout=5.0)
            if proc.is_alive():
                log.warning("Camera subprocess did not exit cleanly; terminating")
                try:
                    proc.terminate()
                    proc.join(timeout=2.0)
                except Exception:
                    pass
                if proc.is_alive():
                    try:
                        proc.kill()
                        proc.join(timeout=2.0)
                    except Exception:
                        pass
            self._proc = None
        self._started = False
        self.mode = "idle"
