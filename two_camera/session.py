"""Timestamped on-disk recording sessions."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
from typing import Any

from .settings import RecorderSettings, VIDEO_ENCODER_NVENC_MP4, safe_component


class RecordingSession:
    """Owns paths and metadata for one recording."""

    def __init__(
        self,
        settings: RecorderSettings,
        *,
        now: dt.datetime | None = None,
    ) -> None:
        moment = now or dt.datetime.now()
        self.timestamp = moment.strftime("%Y-%m-%dT%H-%M-%S")
        profile = settings.behavioral_settings if settings.is_behavioral else None
        subject = safe_component(profile.subject_id if profile else settings.subject_id, "subject")
        label = safe_component(profile.experiment_name if profile else settings.session_name, "session")
        requested_name = f"{subject}_{label}_{self.timestamp}"
        subject_folder = (pathlib.Path(profile.data_root) / safe_component(profile.experimenter)
                          / label if profile else pathlib.Path(settings.data_root) / subject)
        folder = subject_folder / requested_name
        suffix = 1
        while folder.exists():
            folder = subject_folder / f"{requested_name}_{suffix:02d}"
            suffix += 1
        folder.mkdir(parents=True, exist_ok=False)

        self.folder = folder
        self.session_name = folder.name
        self.settings = settings
        self._write_json(
            self.folder / "recording_settings.json",
            {
                "created_at": moment.isoformat(timespec="seconds"),
                **settings.as_dict(),
            },
        )

    def video_path(self, channel: int, *, encoder: str | None = None) -> pathlib.Path:
        resolved = encoder or self.settings.video_encoder
        ext = ".mp4" if resolved == VIDEO_ENCODER_NVENC_MP4 else ".avi"
        return self.folder / f"{self.session_name}_cam{channel}{ext}"

    def video_timestamps_path(self, channel: int) -> pathlib.Path:
        return self.folder / f"VideoTimestamps_cam{channel}.csv"

    def camera_pulses_path(self, channel: int) -> pathlib.Path:
        return self.folder / f"CameraPulses_cam{channel}.csv"

    def do2_pulses_path(self) -> pathlib.Path:
        return self.folder / "DO2Pulses.csv"

    def do3_pulses_path(self) -> pathlib.Path:
        return self.folder / "DO3Pulses.csv"

    def p1_pulses_path(self) -> pathlib.Path:
        return self.folder / "P1Pulses.csv"

    def p0_pulses_path(self) -> pathlib.Path:
        return self.folder / "P0Pulses.csv"

    def optical_pulses_path(self, channel: str) -> pathlib.Path:
        names = {
            "p2_do": "P2DOPulses.csv",
            "p2_dio": "P2DIOPulses.csv",
            "led0": "LED0Pulses.csv",
            "led1": "LED1Pulses.csv",
        }
        return self.folder / names[channel]

    def trials_path(self) -> pathlib.Path:
        return self.folder / "Trials.csv"

    def task_events_path(self) -> pathlib.Path:
        return self.folder / "TaskEvents.csv"

    def custom_task_path(self) -> pathlib.Path:
        return self.folder / "custom_task.json"

    def sound_playback_path(self) -> pathlib.Path:
        return self.folder / "SoundPlayback.csv"

    def piezo_trace_path(self) -> pathlib.Path:
        return self.folder / "PiezoTrace.csv"

    def finish(self, summary: dict[str, Any]) -> pathlib.Path:
        target = self.folder / "recording_summary.json"
        self._write_json(target, summary)
        return target

    @staticmethod
    def _write_json(path: pathlib.Path, value: dict[str, Any]) -> None:
        path.write_text(
            json.dumps(value, indent=2, sort_keys=True), encoding="utf-8"
        )
