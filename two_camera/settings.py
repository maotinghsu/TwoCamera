"""Recorder settings, validation, and last-used-setting persistence."""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import pathlib
import re
from typing import Any, Iterable

log = logging.getLogger(__name__)

DEFAULT_DATA_ROOT = r"C:\Users\sippylab\Desktop\Data\Videos"
DO2_MODE_MARKERS = "markers"
DO2_MODE_SINGLE = "single"
DO2_MODES = (DO2_MODE_MARKERS, DO2_MODE_SINGLE)
_SAFE_COMPONENT = re.compile(r"[^A-Za-z0-9._-]+")


def safe_component(value: str, fallback: str = "session") -> str:
    """Return a Windows-safe, single-path-component representation."""
    cleaned = _SAFE_COMPONENT.sub("_", value.strip()).strip(" ._")
    return cleaned or fallback


@dataclasses.dataclass(frozen=True)
class CameraSettings:
    """Configuration for one fixed logical Harp/camera channel."""

    channel: int
    enabled: bool
    serial: str
    frame_rate_hz: int
    exposure_us: float
    roi: tuple[int, int, int, int] | None

    def validate(self) -> list[str]:
        errors: list[str] = []
        label = f"Camera {self.channel}"
        if self.channel not in (0, 1):
            errors.append(f"{label}: channel must be 0 or 1.")
        if not self.enabled:
            return errors
        if not self.serial.strip():
            errors.append(f"{label}: serial number is required.")
        if not 1 <= int(self.frame_rate_hz) <= 600:
            errors.append(f"{label}: trigger rate must be between 1 and 600 Hz.")
        if self.exposure_us < 0:
            errors.append(f"{label}: exposure cannot be negative.")
        period_us = 1_000_000.0 / max(1, int(self.frame_rate_hz))
        if self.exposure_us > 0 and self.exposure_us >= period_us:
            errors.append(
                f"{label}: exposure ({self.exposure_us:g} us) must be shorter "
                f"than its {period_us:.1f} us trigger period."
            )
        if self.roi is not None:
            width, height, offset_x, offset_y = self.roi
            if width <= 0 or height <= 0:
                errors.append(f"{label}: ROI width and height must both be positive.")
            if offset_x < 0 or offset_y < 0:
                errors.append(f"{label}: ROI offsets cannot be negative.")
        return errors


def default_cameras() -> tuple[CameraSettings, CameraSettings]:
    return (
        CameraSettings(
            channel=0,
            enabled=True,
            serial="20276339",
            frame_rate_hz=200,
            exposure_us=1400.0,
            roi=(480, 360, 0, 60),
        ),
        CameraSettings(
            channel=1,
            enabled=True,
            serial="22038047",
            frame_rate_hz=60,
            exposure_us=1400.0,
            roi=(360, 270, 236, 172),
        ),
    )


@dataclasses.dataclass(frozen=True)
class RecorderSettings:
    """Complete settings snapshot used for a preview or recording."""

    data_root: str = DEFAULT_DATA_ROOT
    subject_id: str = "MTH065"
    session_name: str = "Video"
    behavior_port: str = "COM5"
    duration_s: int = 0
    do2_mode: str = DO2_MODE_MARKERS
    do2_pulse_width_ms: int = 100
    do2_interval_s: float = 10.0
    do2_single_delay_s: float = 30.0
    do2_single_width_s: float = 15.0
    camera_codec: str = "FMP4"
    pixel_format: str = "Mono8"
    cameras: tuple[CameraSettings, ...] = dataclasses.field(default_factory=default_cameras)

    @property
    def selected_cameras(self) -> tuple[CameraSettings, ...]:
        return tuple(camera for camera in self.cameras if camera.enabled)

    def validate(self, *, for_recording: bool = True) -> list[str]:
        errors: list[str] = []
        selected = self.selected_cameras
        if not selected:
            errors.append("Select Camera 0, Camera 1, or both.")
        channels = [camera.channel for camera in self.cameras]
        if len(channels) != len(set(channels)):
            errors.append("Camera channel numbers must be unique.")
        for camera in self.cameras:
            errors.extend(camera.validate())
        if len(self.camera_codec) != 4:
            errors.append("The video codec must contain exactly four characters.")
        if self.duration_s < 0:
            errors.append("Automatic recording duration cannot be negative.")
        if self.do2_mode not in DO2_MODES:
            errors.append("DO2 mode must be Recording Markers or Single Pulse.")
        elif self.do2_mode == DO2_MODE_MARKERS:
            width_ms = int(self.do2_pulse_width_ms)
            interval_s = float(self.do2_interval_s)
            if not 1 <= width_ms <= 60_000:
                errors.append(
                    "DO2 marker width must be between 1 and 60,000 ms."
                )
            if (
                not math.isfinite(interval_s)
                or not 0.1 <= interval_s <= 86_400
            ):
                errors.append(
                    "DO2 marker interval must be between 0.1 and 86,400 "
                    "seconds."
                )
            elif interval_s <= width_ms / 1000.0:
                errors.append(
                    "DO2 marker interval must exceed the marker width."
                )
            if (
                self.duration_s > 0
                and self.duration_s < 2.0 * width_ms / 1000.0
            ):
                errors.append(
                    "Automatic recording duration must be at least two DO2 "
                    "marker widths."
                )
        elif self.do2_mode == DO2_MODE_SINGLE:
            delay_s = float(self.do2_single_delay_s)
            width_s = float(self.do2_single_width_s)
            if (
                not math.isfinite(delay_s)
                or not 0.0 <= delay_s <= 86_400.0
            ):
                errors.append(
                    "DO2 single-pulse delay must be between 0 and 86,400 "
                    "seconds."
                )
            if (
                not math.isfinite(width_s)
                or not 0.001 <= width_s <= 86_400.0
            ):
                errors.append(
                    "DO2 single-pulse width must be between 0.001 and "
                    "86,400 seconds."
                )
        if for_recording:
            if not self.data_root.strip():
                errors.append("Data root is required.")
            if not self.subject_id.strip():
                errors.append("Subject ID is required.")
            if not self.session_name.strip():
                errors.append("Session name is required.")
            if not self.behavior_port.strip():
                errors.append("The Harp Behavior COM port is required.")
        return errors

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "RecorderSettings":
        base = cls()
        camera_values = value.get("cameras", ())
        cameras: list[CameraSettings] = []
        if isinstance(camera_values, Iterable) and not isinstance(
            camera_values, (str, bytes, dict)
        ):
            for raw in camera_values:
                if not isinstance(raw, dict):
                    continue
                try:
                    roi_value = raw.get("roi")
                    roi = (
                        tuple(int(part) for part in roi_value)
                        if roi_value is not None
                        else None
                    )
                    if roi is not None and len(roi) != 4:
                        continue
                    cameras.append(
                        CameraSettings(
                            channel=int(raw["channel"]),
                            enabled=bool(raw.get("enabled", True)),
                            serial=str(raw.get("serial", "")),
                            frame_rate_hz=int(raw.get("frame_rate_hz", 60)),
                            exposure_us=float(raw.get("exposure_us", 0.0)),
                            roi=roi,
                        )
                    )
                except (KeyError, TypeError, ValueError):
                    continue
        if {camera.channel for camera in cameras} != {0, 1}:
            cameras = list(base.cameras)
        return cls(
            data_root=str(value.get("data_root", base.data_root)),
            subject_id=str(value.get("subject_id", base.subject_id)),
            session_name=str(value.get("session_name", base.session_name)),
            behavior_port=str(value.get("behavior_port", base.behavior_port)),
            duration_s=int(value.get("duration_s", base.duration_s) or 0),
            do2_mode=str(value.get("do2_mode", base.do2_mode)),
            do2_pulse_width_ms=int(
                value.get(
                    "do2_pulse_width_ms",
                    base.do2_pulse_width_ms,
                )
                or base.do2_pulse_width_ms
            ),
            do2_interval_s=float(
                value.get("do2_interval_s", base.do2_interval_s)
                or base.do2_interval_s
            ),
            do2_single_delay_s=float(
                value.get("do2_single_delay_s", base.do2_single_delay_s)
            ),
            do2_single_width_s=float(
                value.get("do2_single_width_s", base.do2_single_width_s)
            ),
            camera_codec=str(value.get("camera_codec", base.camera_codec)),
            pixel_format=str(value.get("pixel_format", base.pixel_format)),
            cameras=tuple(sorted(cameras, key=lambda camera: camera.channel)),
        )


def config_path() -> pathlib.Path:
    base = os.environ.get("LOCALAPPDATA")
    root = pathlib.Path(base) if base else pathlib.Path.home() / ".config"
    return root / "two_camera" / "settings.json"


def load_settings(path: pathlib.Path | None = None) -> RecorderSettings:
    target = path or config_path()
    if not target.exists():
        return RecorderSettings()
    try:
        value = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("settings root is not an object")
        return RecorderSettings.from_dict(value)
    except Exception as exc:
        log.warning("Could not load %s (%s); using defaults.", target, exc)
        return RecorderSettings()


def save_settings(
    settings: RecorderSettings, path: pathlib.Path | None = None
) -> None:
    """Persist settings best-effort; a config failure never blocks recording."""
    target = path or config_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(settings.as_dict(), indent=2), encoding="utf-8"
        )
    except Exception as exc:
        log.warning("Could not save %s (%s).", target, exc)
