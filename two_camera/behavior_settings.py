"""Independent behavioral profiles and compatible auditory sound specifications."""
from __future__ import annotations

import dataclasses
import math
from typing import Any


def parse_sound_spec(spec: str) -> list[tuple[int, int]]:
    items = []
    for token in spec.replace(",", " ").split():
        parts = token.split(":")
        if len(parts) > 2:
            raise ValueError("Use sound IDs with repeats, for example 2:8, 3:8.")
        sound_id, repeats = int(parts[0]), int(parts[1]) if len(parts) == 2 else 1
        if not 0 <= sound_id <= 255 or not 0 <= repeats <= 1_000_000:
            raise ValueError("Sound IDs must be 0–255 and repeats 0–1,000,000.")
        items.append((sound_id, repeats))
    if not items or not 1 <= sum(n for _, n in items) <= 1_000_000:
        raise ValueError("The sound set must contain 1–1,000,000 presentations.")
    return items


@dataclasses.dataclass(frozen=True)
class BehavioralSettings:
    experimenter: str = "MTH"
    subject_id: str = "MTH065"
    experiment_name: str = ""
    data_root: str = ""
    iti_lower: float = 5.0
    iti_upper: float = 7.0
    penalty_lower: float = 2.0
    penalty_upper: float = 4.0
    iti_prolongation_enabled: bool = True
    lick_threshold: float = 0.1
    iti_upper_threshold: float = 0.1
    lick_debounce_ms: float = 75.0
    reward_pulse_period_ms: int = 10
    reward_sync_pulse_enabled: bool = False
    reward_sync_do: int = 3
    sound_attenuation_db: float = 0.0
    sound_idle_mute: bool = False
    sound_idle_attenuation_db: float = 130.0
    post_session_capture_s: float = 5.0
    import_error: str = ""

    @classmethod
    def from_dict(cls, raw: Any):
        if not isinstance(raw, dict):
            return cls()
        fields = {f.name for f in dataclasses.fields(cls)}
        values = {k: v for k, v in raw.items() if k in fields}
        if values.get("reward_sync_do") == 2:
            values["reward_sync_do"] = 3
        values["reward_sync_pulse_enabled"] = False
        return cls(**values)

    def validate(self) -> list[str]:
        errors = []
        if self.import_error:
            errors.append(self.import_error)
        for field in dataclasses.fields(self):
            value = getattr(self, field.name)
            default = field.default
            if isinstance(default, bool):
                valid = isinstance(value, bool)
            elif isinstance(default, (int, float)):
                valid = (not isinstance(value, bool) and isinstance(value, (int, float))
                         and math.isfinite(value) and 0 <= value <= 1_000_000)
                if isinstance(default, int):
                    valid = valid and isinstance(value, int)
            else:
                valid = isinstance(value, str)
            if not valid:
                errors.append(f"Invalid behavioral setting: {field.name}.")
        if errors:
            return errors
        for name in ("experimenter", "subject_id", "experiment_name", "data_root"):
            if not getattr(self, name).strip():
                errors.append(f"{name} is required for this task.")
        if self.iti_lower > self.iti_upper or self.penalty_lower > self.penalty_upper:
            errors.append("ITI and penalty lower bounds must not exceed upper bounds.")
        if not 1 <= self.reward_pulse_period_ms <= 60_000:
            errors.append("Reward pulse must be 1–60,000 ms.")
        if self.reward_sync_do != 3:
            errors.append("Reward synchronization must use DO3.")
        if self.lick_threshold <= 0 or self.iti_upper_threshold <= 0:
            errors.append("Lick thresholds must be positive.")
        if self.sound_attenuation_db > 130 or self.sound_idle_attenuation_db > 130:
            errors.append("Sound attenuation must be 0–130 dB.")
        return errors


@dataclasses.dataclass(frozen=True)
class GoNoGoSettings(BehavioralSettings):
    data_root: str = r"C:\Users\sippylab\Desktop\Data\Go_NoGo"
    experiment_name: str = "GoNoGoTone_Phase_D14"
    session_stop_mode: str = "total_trials"
    number_of_trials: int = 500
    number_of_hit_trials: int = 100
    percentage_go_trials: float = 40.0
    percentage_catch_trials: float = 20.0
    go_response_window: float = 1.0
    nogo_response_window: float = 1.0
    response_timeout: float = 15.0
    go_sound_index: int = 29
    nogo_sound_index: int = 30
    alignment_tone_index: int = 31
    punishment_tone_enabled: bool = False
    punishment_sound_index: int = 32
    performance_plot_filename: str = "performance_metrics.png"

    def validate(self):
        errors = super().validate()
        if errors:
            return errors
        if self.session_stop_mode not in ("total_trials", "hit_trials"):
            errors.append("Choose total trials or rewarded Hit trials.")
        if self.number_of_trials < 1 or self.number_of_hit_trials < 1:
            errors.append("Trial targets must be positive integers.")
        if not 0 <= self.percentage_go_trials <= 100 or not 0 <= self.percentage_catch_trials <= 100:
            errors.append("Go and catch percentages must be 0–100.")
        if self.session_stop_mode == "hit_trials" and (self.percentage_go_trials <= 0 or self.percentage_catch_trials >= 100):
            errors.append("Rewarded-Hit stopping requires non-catch Go trials.")
        if self.go_response_window <= 0 or self.nogo_response_window <= 0:
            errors.append("Response windows must be positive.")
        for name in ("go_sound_index", "nogo_sound_index", "alignment_tone_index", "punishment_sound_index"):
            if not 0 <= getattr(self, name) <= 255:
                errors.append(f"{name} must be 0–255.")
        from .behavior.performance import normalize_performance_png_filename
        try:
            name = normalize_performance_png_filename(self.performance_plot_filename)
            reserved = {"sounds", "trials", "responsestat", "gotone_statetransitions", "statetransitions", "piezotrace",
                        "p0pulses", "p1pulses", "do2pulses", "do3pulses", "camerapulses_cam0", "camerapulses_cam1",
                        "videotimestamps_cam0", "videotimestamps_cam1"}
            if name[:-4].casefold() in reserved:
                errors.append("Performance filename would overwrite a session CSV; choose another name.")
        except ValueError as exc:
            errors.append(str(exc))
        return errors


@dataclasses.dataclass(frozen=True)
class AuditoryResponseSettings(BehavioralSettings):
    data_root: str = r"C:\Users\sippylab\Desktop\Data\Aud_response"
    experiment_name: str = "AudResponse_Phase_D1"
    sound_spec: str = "2:6, 3:6, 4:6, 5:6, 6:6, 7:6, 8:6, 9:6"
    iti_lower: float = 3.0
    iti_upper: float = 5.0
    lick_threshold: float = 0.2
    iti_upper_threshold: float = 0.2
    reward_pulse_period_ms: int = 15
    iti_guard_window: float = 2.0
    max_iti_prolongation: float = 30.0
    tone_duration: float = 0.1

    def validate(self):
        errors = super().validate()
        try:
            parse_sound_spec(self.sound_spec)
        except (ValueError, TypeError, AttributeError) as exc:
            errors.append(f"Invalid sound set: {exc}")
        return errors
