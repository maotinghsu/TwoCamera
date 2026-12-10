from __future__ import annotations

import dataclasses
import queue
import threading
import time

import numpy as np
import pytest

from two_camera.cameras import CameraSpec, SpinnakerRecorder
from two_camera.session import RecordingSession
from two_camera.settings import RecorderSettings


class FakeNode:
    def __init__(self, value=0, low=0, high=10000, increment=1):
        self.value = value
        self.low = low
        self.high = high
        self.increment = increment

    def SetValue(self, value):
        self.value = value

    def GetValue(self):
        return self.value

    def GetMin(self):
        return self.low

    def GetMax(self):
        return self.high

    def GetInc(self):
        return self.increment


class FakeStreamMap:
    def GetNode(self, name):
        return self

    def GetEntryByName(self, name):
        return self

    def GetValue(self):
        return 1

    def SetIntValue(self, value):
        self.value = value


class FakeImage:
    def __init__(self, timestamp):
        self.timestamp = timestamp
        self.released = False

    def IsIncomplete(self):
        return False

    def GetTimeStamp(self):
        return self.timestamp

    def GetNDArray(self):
        return np.full((8, 10), self.timestamp % 255, dtype=np.uint8)

    def Release(self):
        self.released = True


class FakeCamera:
    def __init__(self, serial, images=()):
        self.serial = serial
        self.images = queue.Queue()
        for image in images:
            self.images.put(image)
        self.initialized = False
        self.acquiring = False
        self.deinitialized = False
        self.AcquisitionMode = FakeNode()
        self.ExposureAuto = FakeNode()
        self.GainAuto = FakeNode()
        self.ExposureMode = FakeNode()
        self.ExposureTime = FakeNode(1000.0, 20.0, 100000.0, 1)
        self.PixelFormat = FakeNode()
        self.TriggerMode = FakeNode()
        self.TriggerSelector = FakeNode()
        self.TriggerSource = FakeNode()
        self.TriggerActivation = FakeNode()
        self.TriggerOverlap = FakeNode()
        self.Width = FakeNode(640, 64, 1920, 2)
        self.Height = FakeNode(480, 64, 1200, 2)
        self.OffsetX = FakeNode(0, 0, 1000, 2)
        self.OffsetY = FakeNode(0, 0, 1000, 2)

    def IsValid(self):
        return True

    def Init(self):
        self.initialized = True

    def IsInitialized(self):
        return self.initialized

    def DeInit(self):
        self.initialized = False
        self.deinitialized = True

    def BeginAcquisition(self):
        self.acquiring = True

    def EndAcquisition(self):
        self.acquiring = False

    def GetTLStreamNodeMap(self):
        return FakeStreamMap()

    def GetNextImage(self, timeout):
        try:
            return self.images.get_nowait()
        except queue.Empty as exc:
            time.sleep(0.002)
            raise RuntimeError("timeout") from exc


class BlockingCamera(FakeCamera):
    def __init__(self, serial):
        super().__init__(serial)
        self.inside_get = threading.Event()
        self.end_during_get = False

    def GetNextImage(self, timeout):
        self.inside_get.set()
        time.sleep(0.1)
        self.inside_get.clear()
        raise RuntimeError("bounded timeout")

    def EndAcquisition(self):
        if self.inside_get.is_set():
            self.end_during_get = True
        super().EndAcquisition()


class FakeCameraList:
    def __init__(self, cameras):
        self.cameras = cameras
        self.cleared = False

    def GetSize(self):
        return len(self.cameras)

    def GetBySerial(self, serial):
        return self.cameras.get(serial)

    def Clear(self):
        self.cleared = True


class FakeSystem:
    def __init__(self, cameras):
        self.camera_list = FakeCameraList(cameras)
        self.released = False

    def GetCameras(self):
        return self.camera_list

    def ReleaseInstance(self):
        self.released = True


class FakePySpin:
    AcquisitionMode_Continuous = 1
    ExposureAuto_Off = 2
    GainAuto_Off = 3
    ExposureMode_Timed = 4
    PixelFormat_Mono8 = 5
    TriggerMode_Off = 6
    TriggerMode_On = 7
    TriggerSelector_FrameStart = 8
    TriggerSource_Line0 = 9
    TriggerActivation_RisingEdge = 10
    TriggerOverlap_ReadOut = 11

    def __init__(self, cameras):
        system = FakeSystem(cameras)

        class Accessor:
            @staticmethod
            def GetInstance():
                return system

        self.System = Accessor
        self.system = system

    @staticmethod
    def CEnumerationPtr(value):
        return value


class FakeWriter:
    def __init__(self, opened=True):
        self.opened = opened
        self.frames = []
        self.released = False

    def isOpened(self):
        return self.opened

    def write(self, array):
        self.frames.append(array.copy())

    def release(self):
        self.released = True


class FakeCv2:
    def __init__(self, fail_marker=""):
        self.fail_marker = fail_marker
        self.calls = []
        self.writers = []

    @staticmethod
    def VideoWriter_fourcc(*codec):
        return 1234

    def VideoWriter(self, path, codec, fps, size, isColor):
        writer = FakeWriter(
            not self.fail_marker or self.fail_marker not in path
        )
        self.calls.append((path, codec, fps, size, isColor))
        self.writers.append(writer)
        return writer


def wait_until(predicate, timeout=2.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition was not reached before timeout")


def make_session(tmp_path, enabled=(0, 1)):
    base = RecorderSettings()
    settings = dataclasses.replace(
        base,
        data_root=str(tmp_path),
        subject_id="test",
        session_name="camera",
        cameras=tuple(
            dataclasses.replace(
                camera, enabled=camera.channel in set(enabled)
            )
            for camera in base.cameras
        ),
    )
    return settings, RecordingSession(settings)


def test_camera_one_only_keeps_cam1_paths_and_saves_timestamps(tmp_path):
    settings, session = make_session(tmp_path, enabled=(1,))
    camera = FakeCamera(
        "22038047",
        images=(FakeImage(1_000_000_000), FakeImage(1_016_666_667)),
    )
    pyspin = FakePySpin({"22038047": camera})
    cv2 = FakeCv2()
    spec = CameraSpec.from_settings(settings.selected_cameras[0])
    recorder = SpinnakerRecorder(
        (spec,),
        save_video=True,
        pyspin=pyspin,
        cv2_module=cv2,
    )
    recorder.start(session, t0=time.perf_counter(), triggered=True)
    wait_until(lambda: recorder.preview_snapshot()[1]["saved"] == 2)
    recorder.stop()

    assert "_cam1.avi" in cv2.calls[0][0]
    assert cv2.calls[0][2] == 60.0
    assert camera.TriggerSource.value == FakePySpin.TriggerSource_Line0
    assert camera.TriggerMode.value == FakePySpin.TriggerMode_Off
    assert camera.deinitialized
    rows = session.video_timestamps_path(1).read_text().strip().splitlines()
    assert rows[0] == "host_elapsed_s,camera_timestamp_ns"
    assert len(rows) == 3
    values = [row.split(",") for row in rows[1:]]
    assert all(len(row) == 2 for row in values)
    assert all(float(row[0]) >= 0 for row in values)
    assert [int(row[1]) for row in values] == [1_000_000_000, 1_016_666_667]


def test_writer_failure_rolls_back_every_initialized_camera(tmp_path):
    settings, session = make_session(tmp_path)
    cameras = {
        "20276339": FakeCamera("20276339"),
        "22038047": FakeCamera("22038047"),
    }
    pyspin = FakePySpin(cameras)
    cv2 = FakeCv2(fail_marker="_cam1.avi")
    specs = tuple(
        CameraSpec.from_settings(camera)
        for camera in settings.selected_cameras
    )
    recorder = SpinnakerRecorder(
        specs,
        save_video=True,
        pyspin=pyspin,
        cv2_module=cv2,
    )
    with pytest.raises(RuntimeError, match="AVI writer"):
        recorder.start(session, t0=time.perf_counter(), triggered=True)

    assert all(camera.deinitialized for camera in cameras.values())
    assert cv2.writers[0].released
    assert pyspin.system.released


def test_stop_waits_for_get_next_image_before_end_acquisition():
    camera = BlockingCamera("20276339")
    pyspin = FakePySpin({"20276339": camera})
    spec = CameraSpec(
        channel=0,
        serial="20276339",
        frame_rate_hz=200,
        exposure_us=1400.0,
        roi=(480, 360, 0, 60),
    )
    recorder = SpinnakerRecorder(
        (spec,),
        save_video=False,
        pyspin=pyspin,
    )
    recorder.start_preview()
    assert camera.inside_get.wait(timeout=1.0)
    recorder.stop()

    assert not camera.end_during_get
    assert camera.deinitialized
    assert pyspin.system.released


@pytest.mark.parametrize("triggered", [False, True])
def test_preview_acquires_without_video_dependencies_or_files(tmp_path, triggered):
    settings, session = make_session(tmp_path, enabled=(1,))
    camera = FakeCamera("22038047", images=(FakeImage(1_000_000_000), FakeImage(1_016_666_667)))
    pyspin = FakePySpin({"22038047": camera})
    recorder = SpinnakerRecorder(
        (CameraSpec.from_settings(settings.selected_cameras[0]),),
        save_video=False, pyspin=pyspin,
    )
    try:
        if triggered:
            recorder.start(session, t0=time.perf_counter(), triggered=True)
        else:
            recorder.start_preview()
        wait_until(lambda: recorder.preview_snapshot()[1]["captured"] == 2)
        snapshot = recorder.preview_snapshot()[1]
        assert snapshot["frame"] is not None and snapshot["saved"] == 0
        assert snapshot["triggered"] is triggered and snapshot["save_video"] is False
        assert camera.TriggerMode.value == (pyspin.TriggerMode_On if triggered else pyspin.TriggerMode_Off)
        assert not recorder._writers and not recorder._timestamp_files
        assert not recorder._queues and not recorder._save_threads
        assert recorder._cv2 is None  # Preview must not import/require OpenCV.
        assert not list(session.folder.glob("*.avi"))
        assert not list(session.folder.glob("VideoTimestamps*.csv"))
    finally:
        recorder.stop()
    assert recorder.summary()[1]["triggered"] is triggered
    assert camera.deinitialized and pyspin.system.released


def test_stream_buffer_mode_and_frame_id_gap_tracking(tmp_path):
    """Recording selects OldestFirst + 64 manual buffers; FrameID gaps update diagnostics only."""
    import csv

    class RecordingStreamMap:
        def __init__(self):
            self.nodes = {
                "StreamBufferHandlingMode": FakeNode(0),
                "StreamBufferCountMode": FakeNode(0),
                "StreamBufferCountManual": FakeNode(10, low=4, high=128, increment=1),
            }
            self.entries = {"OldestFirst": 11, "NewestOnly": 22, "Manual": 33}

        def GetNode(self, name):
            return self._Node(self, name)

        class _Node:
            def __init__(self, parent, name):
                self._parent = parent
                self._node = parent.nodes[name]

            def GetEntryByName(self, entry_name):
                val = self._parent.entries[entry_name]
                return FakeNode(val)

            def SetIntValue(self, value):
                self._node.SetValue(value)

            def GetValue(self):
                return self._node.GetValue()

            def SetValue(self, value):
                self._node.SetValue(value)

            def GetMin(self):
                return self._node.GetMin()

            def GetMax(self):
                return self._node.GetMax()

    class GapImage(FakeImage):
        def __init__(self, timestamp, frame_id):
            super().__init__(timestamp)
            self._frame_id = frame_id

        def GetFrameID(self):
            return self._frame_id

    class StreamCamera(FakeCamera):
        def __init__(self, serial, images=()):
            super().__init__(serial, images=images)
            self.stream_map = RecordingStreamMap()

        def GetTLStreamNodeMap(self):
            return self.stream_map

    class ExtendedPySpin(FakePySpin):
        @staticmethod
        def CIntegerPtr(value):
            return value

    # 1. Recording mode: OldestFirst + 64 buffers + FrameID gap detection (1 -> 2 -> 5 -> 6 misses 2 frames).
    settings, session = make_session(tmp_path, enabled=(0,))
    cam_rec = StreamCamera(
        "20276339",
        images=(
            GapImage(1_000_000_000, 1),
            GapImage(1_005_000_000, 2),
            GapImage(1_020_000_000, 5),
            GapImage(1_025_000_000, 6),
        ),
    )
    cv2_mod = FakeCv2()
    recorder = SpinnakerRecorder(
        (CameraSpec.from_settings(settings.selected_cameras[0]),),
        save_video=True,
        pyspin=ExtendedPySpin({"20276339": cam_rec}),
        cv2_module=cv2_mod,
        video_encoder="fmp4_avi",
    )
    try:
        recorder.start(session, t0=time.perf_counter(), triggered=True)
        wait_until(lambda: recorder.preview_snapshot()[0]["saved"] == 4)
        snap = recorder.preview_snapshot()[0]
        assert snap["buffer_handling_mode"] == "OldestFirst"
        assert snap["frame_id_gaps"] == 1
        assert snap["missed_hardware_frames"] == 2
    finally:
        recorder.stop()
    summary = recorder.summary()[0]
    assert summary["buffer_handling_mode"] == "OldestFirst"
    assert summary["frame_id_gaps"] == 1
    assert summary["missed_hardware_frames"] == 2
    assert cam_rec.stream_map.nodes["StreamBufferHandlingMode"].GetValue() == 11
    assert cam_rec.stream_map.nodes["StreamBufferCountMode"].GetValue() == 33
    assert cam_rec.stream_map.nodes["StreamBufferCountManual"].GetValue() == 64
    with session.video_timestamps_path(0).open(newline="") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == ["host_elapsed_s", "camera_timestamp_ns"]
        assert len(list(reader)) == 4

    # 2. Preview-only mode: NewestOnly without forcing manual buffer count.
    cam_prev = StreamCamera("20276339", images=(GapImage(1_000_000_000, 1),))
    previewer = SpinnakerRecorder(
        (CameraSpec.from_settings(settings.selected_cameras[0]),),
        save_video=False,
        pyspin=ExtendedPySpin({"20276339": cam_prev}),
    )
    try:
        previewer.start_preview()
        wait_until(lambda: previewer.preview_snapshot()[0]["captured"] == 1)
        assert previewer.preview_snapshot()[0]["buffer_handling_mode"] == "NewestOnly"
    finally:
        previewer.stop()
    assert cam_prev.stream_map.nodes["StreamBufferHandlingMode"].GetValue() == 22

