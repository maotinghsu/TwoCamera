from __future__ import annotations

import dataclasses
import datetime as dt
import json

from two_camera.session import RecordingSession
from two_camera.settings import (
    CameraSettings,
    DO2_MODE_MARKERS,
    DO2_MODE_SINGLE,
    PiezoSettings,
    RecorderSettings,
    load_settings,
    save_settings,
)


def test_defaults_match_validated_rig_configuration():
    settings = RecorderSettings()
    cam0, cam1 = settings.cameras
    assert settings.behavior_port == "COM5"
    assert settings.do2_mode == DO2_MODE_MARKERS
    assert settings.do2_pulse_width_ms == 100
    assert settings.do2_interval_s == 10.0
    assert settings.do2_single_delay_s == 30.0
    assert settings.do2_single_width_s == 15.0
    assert settings.piezo.enabled is True
    assert settings.piezo.channel == 0
    assert settings.piezo.expected_rate_hz == 1000
    assert settings.piezo.adc_offset_counts == -2.21
    assert settings.piezo.adc_gain_counts_per_v == 795.95
    assert (cam0.serial, cam0.frame_rate_hz, cam0.exposure_us, cam0.roi) == (
        "20276339",
        200,
        1400.0,
        (480, 360, 0, 60),
    )
    assert (cam1.serial, cam1.frame_rate_hz, cam1.exposure_us, cam1.roi) == (
        "22038047",
        60,
        1400.0,
        (360, 270, 236, 172),
    )


def test_camera_one_can_be_selected_without_renumbering():
    base = RecorderSettings()
    settings = dataclasses.replace(
        base,
        cameras=(
            dataclasses.replace(base.cameras[0], enabled=False),
            dataclasses.replace(base.cameras[1], enabled=True),
        ),
    )
    assert [camera.channel for camera in settings.selected_cameras] == [1]
    assert settings.validate() == []


def test_validation_rejects_exposure_longer_than_trigger_period():
    camera = CameraSettings(
        channel=0,
        enabled=True,
        serial="123",
        frame_rate_hz=200,
        exposure_us=5000,
        roi=None,
    )
    errors = camera.validate()
    assert any("must be shorter" in error for error in errors)


def test_settings_round_trip(tmp_path):
    target = tmp_path / "settings.json"
    settings = dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path / "Videos"),
        subject_id="Subject 1",
        session_name="Face and body",
        duration_s=12,
        do2_pulse_width_ms=250,
        do2_interval_s=12.5,
        do2_mode=DO2_MODE_SINGLE,
        do2_single_delay_s=20.5,
        do2_single_width_s=7.25,
        piezo=dataclasses.replace(RecorderSettings().piezo, enabled=False),
    )
    save_settings(settings, target)
    loaded = load_settings(target)
    assert loaded == settings


def test_legacy_settings_receive_do2_defaults(tmp_path):
    target = tmp_path / "settings.json"
    legacy = RecorderSettings().as_dict()
    legacy.pop("do2_pulse_width_ms")
    legacy.pop("do2_interval_s")
    legacy.pop("do2_mode")
    legacy.pop("do2_single_delay_s")
    legacy.pop("do2_single_width_s")
    legacy.pop("piezo")
    target.write_text(json.dumps(legacy), encoding="utf-8")

    loaded = load_settings(target)

    assert loaded.do2_pulse_width_ms == 100
    assert loaded.do2_interval_s == 10.0
    assert loaded.do2_mode == DO2_MODE_MARKERS
    assert loaded.do2_single_delay_s == 30.0
    assert loaded.do2_single_width_s == 15.0
    assert loaded.piezo == PiezoSettings()


def test_piezo_only_is_valid_and_all_unselected_is_rejected():
    base = RecorderSettings()
    disabled_cameras = tuple(
        dataclasses.replace(camera, enabled=False)
        for camera in base.cameras
    )
    piezo_only = dataclasses.replace(base, cameras=disabled_cameras)
    none_selected = dataclasses.replace(
        piezo_only,
        piezo=dataclasses.replace(base.piezo, enabled=False),
    )

    assert piezo_only.validate() == []
    assert any("Camera 0, Camera 1, or Piezo" in error for error in none_selected.validate())


def test_do2_settings_validation():
    base = RecorderSettings()
    too_wide = dataclasses.replace(base, do2_pulse_width_ms=60_001)
    overlap = dataclasses.replace(
        base,
        do2_pulse_width_ms=200,
        do2_interval_s=0.2,
    )
    too_short = dataclasses.replace(
        base,
        duration_s=1,
        do2_pulse_width_ms=600,
    )

    assert any("width" in error for error in too_wide.validate())
    assert any("exceed" in error for error in overlap.validate())
    assert any("two DO2" in error for error in too_short.validate())

    single = dataclasses.replace(
        base,
        do2_mode=DO2_MODE_SINGLE,
        do2_single_delay_s=30.0,
        do2_single_width_s=15.0,
        # Inactive marker values must not block single-pulse recording.
        do2_pulse_width_ms=60_001,
        do2_interval_s=0.1,
    )
    bad_delay = dataclasses.replace(single, do2_single_delay_s=-1.0)
    bad_single_width = dataclasses.replace(
        single, do2_single_width_s=0.0
    )
    assert single.validate() == []
    assert any("delay" in error for error in bad_delay.validate())
    assert any("single-pulse width" in error for error in bad_single_width.validate())


def test_session_paths_use_subject_and_logical_channel(tmp_path):
    settings = dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path),
        subject_id="Mouse 01",
        session_name="Free / behavior",
    )
    session = RecordingSession(
        settings, now=dt.datetime(2026, 7, 27, 14, 30, 5)
    )
    assert session.folder.parent.name == "Mouse_01"
    assert session.folder.name == "Mouse_01_Free_behavior_2026-07-27T14-30-05"
    assert session.video_path(1).name.endswith("_cam1.avi")
    assert session.video_timestamps_path(1).name == "VideoTimestamps_cam1.csv"
    assert session.camera_pulses_path(1).name == "CameraPulses_cam1.csv"
    assert session.do2_pulses_path().name == "DO2Pulses.csv"
    assert session.piezo_trace_path().name == "PiezoTrace.csv"
    saved = json.loads(
        (session.folder / "recording_settings.json").read_text()
    )
    assert saved["subject_id"] == "Mouse 01"
