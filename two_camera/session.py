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

    def _csv_path(self, key: str, default_name: str) -> pathlib.Path:
        if self.settings.is_custom_task and self.settings.active_custom_task is not None:
            return self.folder / self.settings.active_custom_task.resolved_csv_filename(key)
        return self.folder / default_name

    def _board_port_key(self, base_port: str, board_id: str) -> str:
        return f"B2:{base_port}" if board_id == "B2" else base_port

    def _board_default_name(self, default_name: str, board_id: str) -> str:
        return f"B2_{default_name}" if board_id == "B2" else default_name

    def video_path(self, channel: int, *, encoder: str | None = None) -> pathlib.Path:
        resolved = encoder or self.settings.video_encoder
        ext = ".mp4" if resolved == VIDEO_ENCODER_NVENC_MP4 else ".avi"
        return self.folder / f"{self.session_name}_cam{channel}{ext}"

    def video_timestamps_path(self, channel: int) -> pathlib.Path:
        return self._csv_path(
            f"cam{channel}_timestamps", f"VideoTimestamps_cam{channel}.csv"
        )

    def camera_pulses_path(self, channel: int) -> pathlib.Path:
        return self._csv_path(
            f"cam{channel}_pulses", f"CameraPulses_cam{channel}.csv"
        )

    def do0_pulses_path(self, *, board_id: str = "B1") -> pathlib.Path:
        return self._csv_path(
            self._board_port_key("DO0", board_id),
            self._board_default_name("DO0Pulses.csv", board_id),
        )

    def do1_pulses_path(self, *, board_id: str = "B1") -> pathlib.Path:
        return self._csv_path(
            self._board_port_key("DO1", board_id),
            self._board_default_name("DO1Pulses.csv", board_id),
        )

    def do2_pulses_path(self, *, board_id: str = "B1") -> pathlib.Path:
        return self._csv_path(
            self._board_port_key("DO2", board_id),
            self._board_default_name("DO2Pulses.csv", board_id),
        )

    def do3_pulses_path(self, *, board_id: str = "B1") -> pathlib.Path:
        return self._csv_path(
            self._board_port_key("DO3", board_id),
            self._board_default_name("DO3Pulses.csv", board_id),
        )

    def p1_pulses_path(self, *, board_id: str = "B1") -> pathlib.Path:
        return self._csv_path(
            self._board_port_key("P1", board_id),
            self._board_default_name("P1Pulses.csv", board_id),
        )

    def p0_pulses_path(self, *, board_id: str = "B1") -> pathlib.Path:
        return self._csv_path(
            self._board_port_key("P0", board_id),
            self._board_default_name("P0Pulses.csv", board_id),
        )

    def optical_pulses_path(
        self, channel: str, *, board_id: str = "B1"
    ) -> pathlib.Path:
        b2_pwm_map = {
            "b2_do0": ("B2:DO0", "B2_DO0Pulses.csv"),
            "b2_do1": ("B2:DO1", "B2_DO1Pulses.csv"),
            "b2_do2": ("B2:DO2", "B2_DO2Pulses.csv"),
            "b2_do3": ("B2:DO3", "B2_DO3Pulses.csv"),
        }
        if channel in b2_pwm_map:
            key, name = b2_pwm_map[channel]
            return self._csv_path(key, name)
        port_keys = {
            "p2_do": "P2 DO",
            "p2_dio": "P2 DIO",
            "led0": "LED0",
            "led1": "LED1",
        }
        names = {
            "p2_do": "P2DOPulses.csv",
            "p2_dio": "P2DIOPulses.csv",
            "led0": "LED0Pulses.csv",
            "led1": "LED1Pulses.csv",
        }
        return self._csv_path(
            self._board_port_key(port_keys[channel], board_id),
            self._board_default_name(names[channel], board_id),
        )

    def trials_path(self) -> pathlib.Path:
        return self._csv_path("trials", "Trials.csv")

    def task_events_path(self) -> pathlib.Path:
        return self._csv_path("task_events", "TaskEvents.csv")

    def state_transitions_path(self) -> pathlib.Path:
        return self._csv_path("state_transitions", "StateTransitions.csv")

    def custom_task_path(self) -> pathlib.Path:
        return self.folder / "custom_task.json"

    def sound_playback_path(self) -> pathlib.Path:
        return self._csv_path("Sound Card", "SoundPlayback.csv")

    def piezo_trace_path(self, *, board_id: str = "B1") -> pathlib.Path:
        return self._csv_path(
            self._board_port_key("ADC0", board_id),
            self._board_default_name("PiezoTrace.csv", board_id),
        )

    def b2_p2di_events_path(self) -> pathlib.Path:
        return self._csv_path("B2:P2DI", "B2_P2DI_Events.csv")

    def finish(self, summary: dict[str, Any]) -> pathlib.Path:
        target = self.folder / "recording_summary.json"
        self._write_json(target, summary)
        return target

    @staticmethod
    def _write_json(path: pathlib.Path, value: dict[str, Any]) -> None:
        path.write_text(
            json.dumps(value, indent=2, sort_keys=True), encoding="utf-8"
        )
