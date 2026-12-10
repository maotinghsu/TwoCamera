from __future__ import annotations

import dataclasses
import datetime as dt
import json

from two_camera.session import RecordingSession
from two_camera.settings import (
    CameraSettings,
    PiezoSettings,
    RecorderSettings,
    VIDEO_ENCODER_FMP4_AVI,
    VIDEO_ENCODER_NVENC_MP4,
    load_settings,
    save_settings,
)


def test_defaults_match_validated_rig_configuration():
    settings = RecorderSettings()
    cam0, cam1 = settings.cameras
    assert settings.behavior_port == "COM5"
    assert settings.do2_enabled is False
    assert settings.do3_enabled is True
    assert settings.do3_pulse_width_ms == 100
    assert settings.do3_interval_s == 1.0
    assert settings.do3_hardware_pwm is True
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
        save_video=False,
        do3_pulse_width_ms=250,
        do3_interval_s=12.5,
        do2_enabled=True,
        do2_single_delay_s=20.5,
        do2_single_width_s=7.25,
        piezo=dataclasses.replace(RecorderSettings().piezo, enabled=False),
    )
    save_settings(settings, target)
    loaded = load_settings(target)
    assert loaded == settings


def test_video_mode_legacy_default_and_codec_validation(tmp_path):
    legacy = RecorderSettings.from_dict({})
    assert legacy.save_video is True
    assert legacy.video_encoder == VIDEO_ENCODER_NVENC_MP4
    invalid_codec = dataclasses.replace(legacy, camera_codec="invalid")
    assert any("codec" in error for error in invalid_codec.validate())
    assert not invalid_codec.validate(for_recording=False)
    assert not dataclasses.replace(invalid_codec, save_video=False).validate()
    invalid_encoder = dataclasses.replace(legacy, video_encoder="bad_enc")
    assert any("encoder" in error for error in invalid_encoder.validate())
    assert not invalid_encoder.validate(for_recording=False)
    assert not dataclasses.replace(invalid_encoder, save_video=False).validate()
    restored = RecorderSettings.from_dict({"save_video": False, "video_encoder": VIDEO_ENCODER_FMP4_AVI})
    assert restored.save_video is False
    assert restored.video_encoder == VIDEO_ENCODER_FMP4_AVI
    target = tmp_path / "enc_settings.json"
    save_settings(restored, target)
    assert load_settings(target).video_encoder == VIDEO_ENCODER_FMP4_AVI


def test_legacy_settings_migrate_to_independent_outputs(tmp_path):
    target = tmp_path / "settings.json"
    for mode in ("markers", "single"):
        legacy = {
            "do2_mode": mode,
            "do2_pulse_width_ms": 250,
            "do2_interval_s": 12.5,
            "do2_single_delay_s": 7.5,
            "do2_single_width_s": 2.5,
        }
        target.write_text(json.dumps(legacy), encoding="utf-8")
        loaded = load_settings(target)
        assert loaded.do2_enabled == (mode == "single")
        assert loaded.do3_enabled
        assert loaded.do3_pulse_width_ms == 250
        assert loaded.do3_interval_s == 12.5
        assert loaded.do2_single_delay_s == 7.5
        assert loaded.piezo == PiezoSettings()
        explicit = RecorderSettings.from_dict({
            **legacy, "do2_enabled": False, "do3_enabled": False,
            "do3_pulse_width_ms": 80, "do3_interval_s": 5.0,
        })
        assert not explicit.do2_enabled and not explicit.do3_enabled
        assert explicit.do3_pulse_width_ms == 80
        assert explicit.do3_interval_s == 5.0
        assert "do2_mode" not in explicit.as_dict()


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


def test_output_settings_validate_only_selected_channels():
    base = RecorderSettings()
    assert any("width" in e for e in dataclasses.replace(base, do3_pulse_width_ms=60_001).validate())
    assert any("exceed" in e for e in dataclasses.replace(
        base, do3_pulse_width_ms=200, do3_interval_s=0.2
    ).validate())
    assert any("two DO3" in e for e in dataclasses.replace(
        base, duration_s=1, do3_pulse_width_ms=600
    ).validate())
    assert dataclasses.replace(
        base, do2_enabled=False, do3_enabled=False,
        do3_pulse_width_ms=0, do3_interval_s=0,
        do2_single_width_s=0, do2_single_delay_s=-1,
    ).validate() == []
    assert any("syringe delay" in e for e in dataclasses.replace(
        base, do2_enabled=True, do2_single_delay_s=-1
    ).validate())
    assert any("syringe width" in e for e in dataclasses.replace(
        base, do2_enabled=True, do2_single_width_s=0
    ).validate())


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
    assert session.video_path(1).name.endswith("_cam1.mp4")
    assert session.video_path(1, encoder=VIDEO_ENCODER_FMP4_AVI).name.endswith("_cam1.avi")
    avi_session = RecordingSession(
        dataclasses.replace(settings, video_encoder=VIDEO_ENCODER_FMP4_AVI),
        now=dt.datetime(2026, 7, 27, 14, 31, 5),
    )
    assert avi_session.video_path(1).name.endswith("_cam1.avi")
    assert session.video_timestamps_path(1).name == "VideoTimestamps_cam1.csv"
    assert session.camera_pulses_path(1).name == "CameraPulses_cam1.csv"
    assert session.do2_pulses_path().name == "DO2Pulses.csv"
    assert session.do3_pulses_path().name == "DO3Pulses.csv"
    assert session.piezo_trace_path().name == "PiezoTrace.csv"
    saved = json.loads(
        (session.folder / "recording_settings.json").read_text()
    )
    assert saved["subject_id"] == "Mouse 01"
