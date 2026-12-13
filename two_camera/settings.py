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
from .behavior_settings import GoNoGoSettings, AuditoryResponseSettings
from .video_writer import (
    VIDEO_ENCODER_FMP4_AVI,
    VIDEO_ENCODER_NVENC_MP4,
    VIDEO_ENCODERS,
)

P2_DO = "p2_do"
P2_DIO = "p2_dio"
LED0 = "led0"
LED1 = "led1"
B2_DO0 = "b2_do0"
B2_DO1 = "b2_do1"
B2_DO2 = "b2_do2"
B2_DO3 = "b2_do3"
B2_PWM_CHANNELS = (B2_DO0, B2_DO1, B2_DO2, B2_DO3)
B2_PWM_LABELS = {
    B2_DO0: "B2 DO0",
    B2_DO1: "B2 DO1",
    B2_DO2: "B2 DO2",
    B2_DO3: "B2 DO3",
}
OPTICAL_CHANNELS = (P2_DO, P2_DIO, LED0, LED1)
LED_SHUNT_OHMS = 50.0
LED_MIN_VOLTAGE_V = 0.10
LED_MAX_VOLTAGE_V = 5.00


def hw_pulse_width_ms(width_s: float) -> int | None:
    """Return integer milliseconds in [1, 65000] if width_s can use Harp OutputPulseEnable."""
    try:
        val = float(width_s)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    ms_float = val * 1000.0
    rounded = int(round(ms_float))
    if not 1 <= rounded <= 65_000:
        return None
    if abs(ms_float - rounded) > 1e-6:
        return None
    return rounded


def do3_pwm_params(interval_s: float, width_ms: int | float) -> tuple[int, int] | None:
    """Return (frequency_hz, duty_cycle_pct) if DO3 timing matches Harp PWM (1-500 Hz, 1-99%)."""
    try:
        interval = float(interval_s)
        width = float(width_ms)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(interval) or not math.isfinite(width) or interval <= 0 or width <= 0:
        return None
    freq_f = 1.0 / interval
    freq = int(round(freq_f))
    if not 1 <= freq <= 500 or abs(freq_f - freq) > 1e-6:
        return None
    duty_f = (width / 1000.0) / interval * 100.0
    duty = int(round(duty_f))
    if not 1 <= duty <= 99 or abs(duty_f - duty) > 1e-6:
        return None
    return freq, duty


def led_voltage_to_current_ma(voltage_v: float) -> int:
    """Convert 0.10–5.00 V across a 50 Ω load into Harp LED current (2–100 mA)."""
    if not math.isfinite(float(voltage_v)):
        return 100
    return max(2, min(100, int(round(float(voltage_v) * (1000.0 / LED_SHUNT_OHMS)))))


def led_current_ma_to_voltage(current_ma: int | float) -> float:
    """Convert Harp LED current (2–100 mA) across a 50 Ω load into volts (0.10–5.00 V)."""
    return round(float(current_ma) * LED_SHUNT_OHMS / 1000.0, 2)


from .taskdesigner import (
    CUSTOM_PROGRAM_PREFIX,
    CustomTaskDefinition,
    DO3_MODE_MIRROR_SOUND,
    NATIVE_CAMERA_TRIGGER_PORTS,
)

log = logging.getLogger(__name__)

DEFAULT_DATA_ROOT = r"C:\Users\sippylab\Desktop\Data\Videos"
DO2_MODE_SINGLE = "single"
PROGRAM_ALIGNMENT = "alignment"
PROGRAM_P1 = "p1"
PROGRAM_SOUND = "sound"
PROGRAM_RANDOM_REWARD = "random_reward"
PROGRAM_GONOGO = "gonogo"
PROGRAM_AUDITORY = "aud_response"
PROGRAM_OPTICAL = "optical"
PROGRAM_LABELS = {
    PROGRAM_ALIGNMENT: "Acute infusion",
    PROGRAM_P1: "Acute infusion + Whisker Stimulus",
    PROGRAM_SOUND: "Acute infusion + Sound",
    PROGRAM_RANDOM_REWARD: "Random reward/infusion",
    PROGRAM_GONOGO: "Go/NoGo",
    PROGRAM_AUDITORY: "Auditory Response",
    PROGRAM_OPTICAL: "Infusion + Optical Pulse",
}
SOUND_ORDER_SHUFFLED = "shuffled"
SOUND_ORDER_ALTERNATING = "alternating"
SOUND_ORDER_CONTROL_FIRST = "control_first"
SOUND_ORDER_INFUSION_FIRST = "infusion_first"
SOUND_TRIAL_ORDERS = {
    SOUND_ORDER_SHUFFLED: "Randomly shuffled",
    SOUND_ORDER_ALTERNATING: "Alternating",
    SOUND_ORDER_CONTROL_FIRST: "Control first",
    SOUND_ORDER_INFUSION_FIRST: "Infusion first",
}
SOUND_DO3_MARKERS = "markers"
SOUND_DO3_SOUND = "sound"
SOUND_DO3_MODES = {
    SOUND_DO3_MARKERS: "Recording markers (alignment)",
    SOUND_DO3_SOUND: "Sound playback TTL",
}
ITI_MODE_END_TO_START = "end_to_start"
ITI_MODE_ONSET_TO_ONSET = "onset_to_onset"
RANDOM_REWARD_ITI_MODES = {
    ITI_MODE_END_TO_START: "End-to-start (after pulse ends)",
    ITI_MODE_ONSET_TO_ONSET: "Onset-to-onset (fixed rhythm)",
}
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
    trigger_port: str = ""
    save_video: bool | None = None

    @property
    def resolved_trigger_port(self) -> str:
        port = str(self.trigger_port or "").strip()
        return port or ("DO0" if self.channel == 0 else "DO1")

    def validate(self) -> list[str]:
        errors: list[str] = []
        label = f"Camera {self.channel}"
        if self.channel not in (0, 1):
            errors.append(f"{label}: channel must be 0 or 1.")
        if self.trigger_port and self.trigger_port not in NATIVE_CAMERA_TRIGGER_PORTS:
            errors.append(
                f"{label}: trigger port '{self.trigger_port}' must be native DO0, DO1, B2:DO0, or B2:DO1."
            )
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


@dataclasses.dataclass(frozen=True)
class PiezoSettings:
    """Validated calibration and display settings for Harp AnalogInput0."""

    enabled: bool = True
    channel: int = 0
    expected_rate_hz: int = 1000
    adc_offset_counts: float = -2.21
    adc_gain_counts_per_v: float = 795.95
    trace_window_s: float = 10.0
    threshold_v: float = 0.1
    display_min_v: float = -0.1
    display_max_v: float = 0.4

    def validate(self) -> list[str]:
        errors: list[str] = []
        if self.channel != 0:
            errors.append("Piezo channel must be Harp AnalogInput0 (channel 0).")
        if self.expected_rate_hz <= 0:
            errors.append("Piezo expected sample rate must be positive.")
        if (
            not math.isfinite(self.adc_offset_counts)
            or not math.isfinite(self.adc_gain_counts_per_v)
            or self.adc_gain_counts_per_v <= 0
        ):
            errors.append("Piezo ADC calibration values are invalid.")
        if not math.isfinite(self.trace_window_s) or self.trace_window_s <= 0:
            errors.append("Piezo trace window must be positive.")
        if (
            not math.isfinite(self.display_min_v)
            or not math.isfinite(self.display_max_v)
            or self.display_min_v >= self.display_max_v
        ):
            errors.append("Piezo display range is invalid.")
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
class TrialSettings:
    """Independent persisted profile for each paired-trial program."""

    initial_delay_s: float = 30.0
    total_trials: int = 1
    iti_min_s: float = 5.0
    iti_max_s: float = 7.0
    syringe_offset_s: float = 0.0
    syringe_width_s: float = 15.0
    post_trial_s: float = 5.0

    @classmethod
    def from_dict(cls, value: Any, *, syringe_width_s: float) -> "TrialSettings":
        base = cls(syringe_width_s=syringe_width_s)
        raw = value if isinstance(value, dict) else {}
        return cls(**{
            field.name: (int if field.name == "total_trials" else float)(
                raw.get(field.name, getattr(base, field.name))
            ) for field in dataclasses.fields(cls)
        })

    def validate(self, *, syringe: bool, marker_width_s: float) -> list[str]:
        errors = []
        for name in ("initial_delay_s", "iti_min_s", "iti_max_s", "post_trial_s"):
            value = getattr(self, name)
            if not math.isfinite(value) or not 0 <= value <= 86_400:
                errors.append(f"{name} must be between 0 and 86,400 seconds.")
        if self.iti_min_s > self.iti_max_s:
            errors.append("ITI minimum must not exceed its maximum.")
        if isinstance(self.total_trials, bool) or not isinstance(self.total_trials, int) or not 1 <= self.total_trials <= 1_000_000:
            errors.append("Total trials must be an integer from 1 to 1,000,000.")
        if syringe:
            if not math.isfinite(self.syringe_offset_s) or not -86_400 <= self.syringe_offset_s <= 86_400:
                errors.append("Syringe offset must be between -86,400 and 86,400 seconds.")
            if not math.isfinite(self.syringe_width_s) or not 0.001 <= self.syringe_width_s <= 86_400:
                errors.append("Trial syringe width must be between 0.001 and 86,400 seconds.")
        if self.post_trial_s < 2 * marker_width_s:
            errors.append("Post-trial recording must be at least two DO3 marker widths.")
        return errors


@dataclasses.dataclass(frozen=True)
class RandomRewardSettings:
    """Independent profile for repeated delivery with a mirrored DO3 pulse."""

    output: str = "p0"
    p0_width_ms: int = 100
    do2_width_s: float = 15.0
    initial_delay_s: float = 30.0
    total_trials: int = 1
    iti_min_s: float = 5.0
    iti_max_s: float = 7.0
    post_trial_s: float = 5.0
    iti_mode: str = ITI_MODE_END_TO_START

    @property
    def channel(self) -> int:
        return 0 if self.output == "p0" else 2

    @property
    def width_s(self) -> float:
        return self.p0_width_ms / 1000 if self.output == "p0" else self.do2_width_s

    @classmethod
    def from_dict(cls, value: Any) -> "RandomRewardSettings":
        base = cls()
        raw = value if isinstance(value, dict) else {}
        # Do not coerce fractional trial counts into valid integers.
        return cls(**{field.name: raw.get(field.name, getattr(base, field.name))
                      for field in dataclasses.fields(cls)})

    def validate(self) -> list[str]:
        errors = TrialSettings(
            initial_delay_s=self.initial_delay_s, total_trials=self.total_trials,
            iti_min_s=self.iti_min_s, iti_max_s=self.iti_max_s,
            post_trial_s=self.post_trial_s,
        ).validate(syringe=False, marker_width_s=0)
        if self.output not in ("p0", "do2"):
            errors.append("Select P0 reward or DO2 syringe pump.")
        if not math.isfinite(self.p0_width_ms) or not 1 <= self.p0_width_ms <= 60_000:
            errors.append("P0 pulse width must be between 1 and 60,000 ms.")
        if not math.isfinite(self.do2_width_s) or not 0.001 <= self.do2_width_s <= 86_400:
            errors.append("DO2 pulse width must be between 0.001 and 86,400 seconds.")
        if self.iti_mode not in RANDOM_REWARD_ITI_MODES:
            errors.append("ITI timing mode must be end_to_start or onset_to_onset.")
        elif (
            self.iti_mode == ITI_MODE_ONSET_TO_ONSET
            and isinstance(self.total_trials, int)
            and not isinstance(self.total_trials, bool)
            and self.total_trials > 1
            and math.isfinite(self.iti_min_s)
            and math.isfinite(self.width_s)
            and self.iti_min_s < self.width_s + 0.002 - 1e-12
        ):
            errors.append(
                "Onset-to-onset ITI minimum must exceed the pulse width by at least 2 ms."
            )
        return errors


@dataclasses.dataclass(frozen=True)
class PulseTrainSettings:
    enabled: bool = True
    delay_s: float = 0.0
    width_ms: float = 100.0
    interval_s: float = 1.0
    pulse_count: int = 1
    voltage_v: float = 5.0

    @property
    def frequency_hz(self) -> float:
        return round(1.0 / self.interval_s, 4) if self.interval_s > 0 else 1.0

    @property
    def duty_cycle_pct(self) -> float:
        if self.interval_s <= 0:
            return 10.0
        return round(min(99.9, max(0.1, (self.width_ms / 1000.0) / self.interval_s * 100.0)), 2)

    @classmethod
    def from_dict(cls, value: Any, *, enabled: bool = True) -> "PulseTrainSettings":
        base = cls(enabled=enabled)
        raw = value if isinstance(value, dict) else {}
        return cls(**{f.name: raw.get(f.name, getattr(base, f.name))
                      for f in dataclasses.fields(cls)})

    def validate(self, label: str, *, hardware_pulse: bool = False) -> list[str]:
        if not self.enabled:
            return []
        errors = []
        min_width = 1 if hardware_pulse else 2
        min_interval = 0.003 if hardware_pulse else 0.004
        for name, low, high in (("delay_s", 0, 86_400), ("width_ms", min_width, 60_000),
                                ("interval_s", min_interval, 86_400)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
                if hardware_pulse and name == "width_ms":
                    errors.append(f"{label}: hardware pulse width_ms must be an integer from 1 to 60,000.")
                else:
                    errors.append(f"{label}: {name} must be between {low:g} and {high:g}.")
            elif hardware_pulse and name == "width_ms" and abs(float(value) - round(float(value))) > 1e-6:
                errors.append(f"{label}: hardware pulse width_ms must be an integer from 1 to 60,000.")
        if (
            isinstance(self.voltage_v, bool)
            or not isinstance(self.voltage_v, (int, float))
            or not math.isfinite(self.voltage_v)
            or not LED_MIN_VOLTAGE_V <= float(self.voltage_v) <= LED_MAX_VOLTAGE_V
        ):
            errors.append(
                f"{label}: voltage_v must be between {LED_MIN_VOLTAGE_V:.2f} and {LED_MAX_VOLTAGE_V:.2f} V."
            )
        if isinstance(self.pulse_count, bool) or not isinstance(self.pulse_count, int) or not 1 <= self.pulse_count <= 1_000_000:
            errors.append(f"{label}: pulse count must be an integer from 1 to 1,000,000.")
        if not errors and self.pulse_count > 1 and self.interval_s - self.width_ms / 1000 < 0.002 - 1e-12:
            errors.append(f"{label}: interval must leave at least 2 ms LOW between pulses.")
        return errors


@dataclasses.dataclass(frozen=True)
class PwmBurstSettings:
    """Hardware-timed finite PWM burst on secondary Harp Behavior DO2 (e.g. COM6)."""

    enabled: bool = False
    port: str = "COM6"
    delay_s: float = 0.0
    frequency_hz: int = 10
    duty_cycle_pct: int = 5
    pulse_count: int = 5

    @property
    def period_ms(self) -> float:
        freq = max(1, int(self.frequency_hz)) if not isinstance(self.frequency_hz, bool) else 1
        return 1000.0 / freq

    @property
    def interval_s(self) -> float:
        return self.period_ms / 1000.0

    @property
    def width_ms(self) -> float:
        duty = max(1, min(99, int(self.duty_cycle_pct))) if not isinstance(self.duty_cycle_pct, bool) else 1
        return self.period_ms * (duty / 100.0)

    @property
    def low_ms(self) -> float:
        return self.period_ms - self.width_ms

    @property
    def last_fall_ms(self) -> float:
        count = max(1, int(self.pulse_count)) if not isinstance(self.pulse_count, bool) else 1
        return (count - 1) * self.period_ms + self.width_ms

    @property
    def next_rise_ms(self) -> float:
        count = max(1, int(self.pulse_count)) if not isinstance(self.pulse_count, bool) else 1
        return count * self.period_ms

    @property
    def burst_ms(self) -> int:
        last_fall = self.last_fall_ms
        next_rise = self.next_rise_ms
        midpoint = int(round((last_fall + next_rise) / 2.0))
        capped = int(math.ceil(last_fall)) + 25
        lower = max(1, int(math.ceil(last_fall)) + 1)
        upper = max(1, int(math.floor(next_rise)) - 1)
        return max(lower, min(upper, min(midpoint, capped)))

    @classmethod
    def from_dict(cls, value: Any) -> "PwmBurstSettings":
        base = cls()
        raw = value if isinstance(value, dict) else {}
        return cls(
            enabled=bool(raw.get("enabled", base.enabled)),
            port=str(raw.get("port", base.port) or "").strip(),
            delay_s=raw.get("delay_s", base.delay_s),
            frequency_hz=raw.get("frequency_hz", base.frequency_hz),
            duty_cycle_pct=raw.get("duty_cycle_pct", base.duty_cycle_pct),
            pulse_count=raw.get("pulse_count", base.pulse_count),
        )

    def validate(self, label: str = "B2 DO2 (Hardware PWM)") -> list[str]:
        if not self.enabled:
            return []
        errors: list[str] = []
        if not str(self.port or "").strip():
            errors.append(f"{label}: COM port is required.")
        if (
            isinstance(self.delay_s, bool)
            or not isinstance(self.delay_s, (int, float))
            or not math.isfinite(self.delay_s)
            or not 0 <= float(self.delay_s) <= 86_400
        ):
            errors.append(f"{label}: delay_s must be between 0 and 86,400.")
        if isinstance(self.frequency_hz, bool) or not isinstance(self.frequency_hz, int) or not 1 <= self.frequency_hz <= 500:
            errors.append(f"{label}: frequency_hz must be an integer from 1 to 500.")
        if isinstance(self.duty_cycle_pct, bool) or not isinstance(self.duty_cycle_pct, int) or not 1 <= self.duty_cycle_pct <= 99:
            errors.append(f"{label}: duty_cycle_pct must be an integer from 1 to 99.")
        if isinstance(self.pulse_count, bool) or not isinstance(self.pulse_count, int) or not 1 <= self.pulse_count <= 1_000_000:
            errors.append(f"{label}: pulse count must be an integer from 1 to 1,000,000.")
        if not errors:
            if (
                self.low_ms < 2.0 - 1e-9
                or int(math.ceil(self.last_fall_ms)) + 1 > int(math.floor(self.next_rise_ms)) - 1
            ):
                errors.append(
                    f"{label}: frequency/duty cycle must leave at least 2 ms LOW between pulses for clean burst stopping."
                )
            elif not 1 <= self.burst_ms <= 65_000:
                errors.append(
                    f"{label}: total burst duration ({self.burst_ms} ms) must be between 1 and 65,000 ms."
                )
        return errors


@dataclasses.dataclass(frozen=True)
class OpticalSettings(TrialSettings):
    """The optical program owns all its output settings, including alignment."""

    do2_enabled: bool = True
    do3_enabled: bool = True
    do3_pulse_width_ms: int = 100
    do3_interval_s: float = 1.0
    do3_hardware_pwm: bool = True
    p2_do_hardware_pulse: bool = True
    p2_dio_hardware_pulse: bool = True
    led0_hardware_pulse: bool = True
    led1_hardware_pulse: bool = True
    p2_do: PulseTrainSettings = dataclasses.field(default_factory=PulseTrainSettings)
    p2_dio: PulseTrainSettings = dataclasses.field(default_factory=lambda: PulseTrainSettings(enabled=False))
    led0: PulseTrainSettings = dataclasses.field(default_factory=lambda: PulseTrainSettings(enabled=False))
    led1: PulseTrainSettings = dataclasses.field(default_factory=lambda: PulseTrainSettings(enabled=False))
    b2_do0: PwmBurstSettings = dataclasses.field(default_factory=PwmBurstSettings)
    b2_do1: PwmBurstSettings = dataclasses.field(default_factory=PwmBurstSettings)
    b2_do2: PwmBurstSettings = dataclasses.field(default_factory=PwmBurstSettings)
    b2_do3: PwmBurstSettings = dataclasses.field(default_factory=PwmBurstSettings)

    def hardware_pulse_enabled(self, channel: str) -> bool:
        return bool(getattr(self, f"{channel}_hardware_pulse", False))

    @property
    def b2_pwm_channels_enabled(self) -> tuple[str, ...]:
        return tuple(ch for ch in B2_PWM_CHANNELS if getattr(self, ch).enabled)

    @classmethod
    def from_dict(cls, value: Any) -> "OpticalSettings":
        base = cls()
        raw = value if isinstance(value, dict) else {}
        values = {f.name: raw.get(f.name, getattr(base, f.name)) for f in dataclasses.fields(cls)}
        values["do3_hardware_pwm"] = bool(raw.get("do3_hardware_pwm", base.do3_hardware_pwm))
        for channel in OPTICAL_CHANNELS:
            flag_name = f"{channel}_hardware_pulse"
            values[flag_name] = bool(raw.get(flag_name, getattr(base, flag_name)))
            parsed = PulseTrainSettings.from_dict(raw.get(channel), enabled=channel == P2_DO)
            if values[flag_name]:
                w = parsed.width_ms
                if (
                    not isinstance(w, bool)
                    and isinstance(w, (int, float))
                    and math.isfinite(w)
                    and 1 <= w <= 60_000
                    and abs(float(w) - round(float(w))) > 1e-6
                ):
                    parsed = dataclasses.replace(parsed, width_ms=float(int(round(w))))
            values[channel] = parsed
        b2_default_port = str(
            (raw.get("b2_do2") or {}).get("port", "")
            if isinstance(raw.get("b2_do2"), dict)
            else ""
        ).strip() or "COM6"
        for ch in B2_PWM_CHANNELS:
            item_raw = raw.get(ch)
            parsed_pwm = PwmBurstSettings.from_dict(item_raw)
            if ch != B2_DO2 and not isinstance(item_raw, dict):
                parsed_pwm = dataclasses.replace(parsed_pwm, port=b2_default_port)
            values[ch] = parsed_pwm
        return cls(**values)

    def validate(self, **_kwargs) -> list[str]:
        errors = super().validate(syringe=self.do2_enabled,
                                 marker_width_s=self.do3_pulse_width_ms / 1000 if self.do3_enabled else 0)
        for channel, label in ((P2_DO, "P2 DO"), (P2_DIO, "P2 DIO"), (LED0, "LED0"), (LED1, "LED1")):
            errors.extend(
                getattr(self, channel).validate(
                    label,
                    hardware_pulse=self.hardware_pulse_enabled(channel),
                )
            )
        for ch in B2_PWM_CHANNELS:
            errors.extend(getattr(self, ch).validate(f"{B2_PWM_LABELS[ch]} (Hardware PWM)"))
        if not any(getattr(self, channel).enabled for channel in OPTICAL_CHANNELS) and not self.b2_pwm_channels_enabled:
            errors.append("Enable P2 DO, P2 DIO, LED0, LED1, or B2 DO0–DO3 for the optical program.")
        return errors


@dataclasses.dataclass(frozen=True)
class RecorderSettings:
    """Complete settings snapshot used for a preview or recording."""

    data_root: str = DEFAULT_DATA_ROOT
    subject_id: str = "MTH065"
    session_name: str = "Video"
    behavior_port: str = "COM5"
    duration_s: int = 0
    do2_enabled: bool = False
    do3_enabled: bool = True
    do3_pulse_width_ms: int = 100
    do3_interval_s: float = 1.0
    do3_hardware_pwm: bool = True
    do2_single_delay_s: float = 30.0
    do2_single_width_s: float = 15.0
    program: str = PROGRAM_ALIGNMENT
    p1_trials: TrialSettings = dataclasses.field(default_factory=TrialSettings)
    sound_trials: TrialSettings = dataclasses.field(default_factory=TrialSettings)
    random_reward: RandomRewardSettings = dataclasses.field(default_factory=RandomRewardSettings)
    optical: OpticalSettings = dataclasses.field(default_factory=OpticalSettings)
    gonogo: GoNoGoSettings = dataclasses.field(default_factory=GoNoGoSettings)
    aud_response: AuditoryResponseSettings = dataclasses.field(default_factory=AuditoryResponseSettings)
    auditory_protocols: dict[str, str] = dataclasses.field(default_factory=dict)
    p1_pulse_width_ms: int = 100
    sound_port: str = "COM3"
    sound_id: int = 29
    sound_duration_s: float = 1.0
    sound_do3_mode: str = SOUND_DO3_MARKERS
    control_sound_enabled: bool = False
    control_sound_id: int = 30
    control_sound_duration_s: float = 1.0
    control_sound_trials: int = 1
    sound_trial_order: str = SOUND_ORDER_SHUFFLED
    save_video: bool = True
    video_encoder: str = VIDEO_ENCODER_NVENC_MP4
    camera_codec: str = "FMP4"
    pixel_format: str = "Mono8"
    piezo: PiezoSettings = dataclasses.field(default_factory=PiezoSettings)
    secondary_behavior_port: str = ""
    secondary_piezo: PiezoSettings = dataclasses.field(
        default_factory=lambda: PiezoSettings(enabled=False)
    )
    cameras: tuple[CameraSettings, ...] = dataclasses.field(default_factory=default_cameras)
    custom_tasks: dict[str, CustomTaskDefinition] = dataclasses.field(default_factory=dict)

    @property
    def selected_cameras(self) -> tuple[CameraSettings, ...]:
        return tuple(camera for camera in self.cameras if camera.enabled)

    def camera_saves_video(self, camera: CameraSettings) -> bool:
        return bool(self.save_video) if camera.save_video is None else bool(camera.save_video)

    @property
    def optical_b2_do2_active(self) -> bool:
        return self.program == PROGRAM_OPTICAL and self.optical.b2_do2.enabled

    @property
    def optical_b2_pwm_active(self) -> bool:
        return self.program == PROGRAM_OPTICAL and bool(self.optical.b2_pwm_channels_enabled)

    @property
    def resolved_secondary_behavior_port(self) -> str:
        if self.optical_b2_pwm_active:
            for ch in self.optical.b2_pwm_channels_enabled:
                port = str(getattr(self.optical, ch).port or "").strip()
                if port:
                    return port
            return str(self.optical.b2_do2.port or "").strip()
        return str(self.secondary_behavior_port or "").strip()

    @property
    def uses_secondary_harp(self) -> bool:
        if self.optical_b2_pwm_active:
            return True
        if self.secondary_piezo.enabled:
            return True
        if any(cam.resolved_trigger_port.startswith("B2:") for cam in self.selected_cameras):
            return True
        if self.is_custom_task:
            task = self.active_custom_task
            if task is not None and task.uses_secondary_board:
                return True
        return False

    @property
    def is_custom_task(self) -> bool:
        return self.program.startswith(CUSTOM_PROGRAM_PREFIX)

    @property
    def active_custom_task(self) -> CustomTaskDefinition | None:
        if not self.is_custom_task:
            return None
        return self.custom_tasks.get(self.program[len(CUSTOM_PROGRAM_PREFIX):])

    @property
    def program_label(self) -> str:
        if self.is_custom_task:
            task = self.active_custom_task
            return f"Task: {task.name}" if task is not None else "Custom task"
        return PROGRAM_LABELS.get(self.program, self.program)

    @property
    def is_trial_program(self) -> bool:
        return (
            self.program in (PROGRAM_P1, PROGRAM_SOUND, PROGRAM_RANDOM_REWARD, PROGRAM_GONOGO, PROGRAM_AUDITORY, PROGRAM_OPTICAL)
            or self.is_custom_task
        )

    @property
    def task_do2_enabled(self) -> bool:
        if self.is_custom_task:
            task = self.active_custom_task
            return bool(task is not None and 2 in task.used_channels)
        return self.optical.do2_enabled if self.program == PROGRAM_OPTICAL else self.do2_enabled

    @property
    def task_do3_enabled(self) -> bool:
        if self.is_custom_task:
            task = self.active_custom_task
            return bool(task is not None and task.task_do3_enabled)
        return self.optical.do3_enabled if self.program == PROGRAM_OPTICAL else self.do3_enabled

    @property
    def task_do3_width_ms(self) -> int:
        if self.is_custom_task and self.active_custom_task is not None:
            return self.active_custom_task.do3_pulse_width_ms
        return self.optical.do3_pulse_width_ms if self.program == PROGRAM_OPTICAL else self.do3_pulse_width_ms

    @property
    def task_do3_interval_s(self) -> float:
        if self.is_custom_task and self.active_custom_task is not None:
            return self.active_custom_task.do3_interval_s
        return self.optical.do3_interval_s if self.program == PROGRAM_OPTICAL else self.do3_interval_s

    @property
    def task_do3_hardware_pwm(self) -> bool:
        if self.is_custom_task and self.active_custom_task is not None:
            return getattr(self.active_custom_task, "do3_hardware_pwm", True)
        return self.optical.do3_hardware_pwm if self.program == PROGRAM_OPTICAL else self.do3_hardware_pwm

    @property
    def is_behavioral(self) -> bool:
        return self.program in (PROGRAM_GONOGO, PROGRAM_AUDITORY)

    @property
    def behavioral_settings(self):
        return self.gonogo if self.program == PROGRAM_GONOGO else self.aud_response

    @property
    def sound_do3_ttl(self) -> bool:
        if self.is_custom_task:
            task = self.active_custom_task
            return bool(
                task is not None
                and task.do3_enabled
                and task.do3_mode == DO3_MODE_MIRROR_SOUND
            )
        return (
            self.program == PROGRAM_SOUND
            and self.do3_enabled
            and self.sound_do3_mode == SOUND_DO3_SOUND
        )

    @property
    def independent_do3_markers(self) -> bool:
        if self.is_custom_task:
            task = self.active_custom_task
            return bool(task is not None and task.uses_independent_do3_markers)
        return (
            self.task_do3_enabled
            and self.program != PROGRAM_RANDOM_REWARD
            and not self.is_behavioral
            and not self.sound_do3_ttl
        )

    @property
    def trial_settings(self) -> TrialSettings | RandomRewardSettings | GoNoGoSettings | AuditoryResponseSettings:
        if self.is_behavioral:
            return self.behavioral_settings
        if self.program == PROGRAM_RANDOM_REWARD:
            return self.random_reward
        if self.program == PROGRAM_OPTICAL:
            return self.optical
        return self.p1_trials if self.program == PROGRAM_P1 else self.sound_trials

    @property
    def syringe_width_s(self) -> float:
        if self.is_behavioral:
            return self.do2_single_width_s
        if self.program == PROGRAM_RANDOM_REWARD:
            return self.random_reward.do2_width_s
        return self.trial_settings.syringe_width_s if self.is_trial_program else self.do2_single_width_s

    def validate(self, *, for_recording: bool = True) -> list[str]:
        errors: list[str] = []
        selected = self.selected_cameras
        if not selected and not self.piezo.enabled and not self.secondary_piezo.enabled:
            errors.append("Select Camera 0, Camera 1, or Piezo.")
        channels = [camera.channel for camera in self.cameras]
        if len(channels) != len(set(channels)):
            errors.append("Camera channel numbers must be unique.")
        for camera in self.cameras:
            errors.extend(camera.validate())
        selected_triggers = [camera.resolved_trigger_port for camera in selected]
        if len(selected_triggers) != len(set(selected_triggers)):
            errors.append("Enabled cameras cannot share the same Harp trigger port.")
        errors.extend(self.piezo.validate())
        errors.extend(self.secondary_piezo.validate())
        any_saving = any(self.camera_saves_video(camera) for camera in selected)
        if for_recording and selected and any_saving:
            if self.video_encoder not in VIDEO_ENCODERS:
                errors.append("Select a supported video encoder.")
            if len(self.camera_codec) != 4:
                errors.append("The video codec must contain exactly four characters.")
        if not self.is_trial_program and self.duration_s < 0:
            errors.append("Automatic recording duration cannot be negative.")
        if self.independent_do3_markers:
            width_ms = self.task_do3_width_ms
            interval_s = self.task_do3_interval_s
            if not math.isfinite(width_ms) or not 1 <= width_ms <= 60_000:
                errors.append("DO3 marker width must be between 1 and 60,000 ms.")
            if not math.isfinite(interval_s) or not 0.1 <= interval_s <= 86_400:
                errors.append("DO3 marker interval must be between 0.1 and 86,400 seconds.")
            elif interval_s <= width_ms / 1000.0:
                errors.append("DO3 marker interval must exceed the marker width.")
            if not self.is_trial_program and 0 < self.duration_s < 2.0 * width_ms / 1000.0:
                errors.append("Automatic recording duration must be at least two DO3 marker widths.")
        if self.do2_enabled and not self.is_trial_program:
            if (
                not math.isfinite(self.do2_single_delay_s)
                or not 0.0 <= self.do2_single_delay_s <= 86_400.0
            ):
                errors.append("DO2 syringe delay must be between 0 and 86,400 seconds.")
            if (
                not math.isfinite(self.do2_single_width_s)
                or not 0.001 <= self.do2_single_width_s <= 86_400.0
            ):
                errors.append("DO2 syringe width must be between 0.001 and 86,400 seconds.")
        if for_recording:
            if self.is_custom_task:
                task = self.active_custom_task
                if task is None:
                    errors.append("Select a supported recording program.")
                else:
                    enabled_cam_set = {cam.channel for cam in selected}
                    errors.extend(task.validate(enabled_cameras=enabled_cam_set))
                    trigger_owner = {
                        cam.resolved_trigger_port: cam.channel for cam in selected
                    }
                    for step in task.all_steps():
                        if (
                            step.kind in ("Reward", "TTL pulse", "Optical train")
                            and step.output in trigger_owner
                        ):
                            msg = (
                                f"{step.name}: {step.output} is assigned to Camera "
                                f"{trigger_owner[step.output]} trigger and cannot also be driven by a protocol step."
                            )
                            if msg not in errors:
                                errors.append(msg)
                    if task.requires_primary_piezo and not self.piezo.enabled:
                        errors.append("Piezo recording is required for tasks with an Await response step.")
                    if task.requires_secondary_piezo and not self.secondary_piezo.enabled:
                        errors.append("Secondary Piezo recording (B2:ADC0) is required for tasks using B2:ADC0.")
                    if task.uses_sound and (
                        not self.sound_port.strip()
                        or self.sound_port.strip().casefold() == self.behavior_port.strip().casefold()
                    ):
                        errors.append("Sound Card requires a separate COM port from Harp Behavior.")
            elif self.program not in PROGRAM_LABELS:
                errors.append("Select a supported recording program.")
            if self.uses_secondary_harp:
                sec_port = self.resolved_secondary_behavior_port
                if not sec_port:
                    errors.append(
                        "Secondary Harp Behavior COM port is required when secondary board ports or cameras are active."
                    )
                else:
                    if sec_port.casefold() == self.behavior_port.strip().casefold():
                        errors.append(
                            "Secondary Harp Behavior COM port must differ from Primary Behavior."
                        )
                    if self.optical_b2_pwm_active:
                        b2_ports = {
                            str(getattr(self.optical, ch).port or "").strip().casefold()
                            for ch in self.optical.b2_pwm_channels_enabled
                            if str(getattr(self.optical, ch).port or "").strip()
                        }
                        if len(b2_ports) > 1:
                            errors.append(
                                "All enabled B2 Hardware PWM channels must use the same Secondary Harp Behavior COM port."
                            )
                        trigger_map = {
                            cam.resolved_trigger_port: cam.channel for cam in selected
                        }
                        for ch, base_port in ((B2_DO0, "B2:DO0"), (B2_DO1, "B2:DO1")):
                            if getattr(self.optical, ch).enabled and base_port in trigger_map:
                                errors.append(
                                    f"{B2_PWM_LABELS[ch]} cannot run Hardware PWM while {base_port} triggers Camera {trigger_map[base_port]}."
                                )
                    if (
                        self.optical_b2_pwm_active
                        and (
                            self.secondary_piezo.enabled
                            or any(cam.resolved_trigger_port.startswith("B2:") for cam in selected)
                        )
                        and self.secondary_behavior_port.strip()
                        and self.secondary_behavior_port.strip().casefold() != sec_port.casefold()
                    ):
                        errors.append(
                            "Secondary Harp Behavior COM port must match the B2 Hardware PWM COM port when Secondary Piezo or B2 cameras are also active."
                        )
                    uses_sound_now = (
                        self.program == PROGRAM_SOUND
                        or self.is_behavioral
                        or (
                            self.is_custom_task
                            and self.active_custom_task is not None
                            and self.active_custom_task.uses_sound
                        )
                    )
                    if uses_sound_now and self.sound_port.strip() and sec_port.casefold() == self.sound_port.strip().casefold():
                        errors.append(
                            "Secondary Harp Behavior COM port must differ from Sound Card."
                        )
            if self.is_behavioral:
                errors.extend(self.behavioral_settings.validate())
                if not self.piezo.enabled:
                    errors.append("Piezo recording is required for behavioral tasks.")
            elif self.program == PROGRAM_RANDOM_REWARD:
                errors.extend(self.random_reward.validate())
            elif self.is_trial_program and not self.is_custom_task:
                errors.extend(self.trial_settings.validate(
                    syringe=self.task_do2_enabled,
                    marker_width_s=self.task_do3_width_ms / 1000 if self.independent_do3_markers else 0,
                ))
            if self.program == PROGRAM_P1 and (
                not math.isfinite(self.p1_pulse_width_ms) or not 1 <= self.p1_pulse_width_ms <= 60_000
            ):
                errors.append("P1 width must be between 1 and 60,000 ms.")
            if self.program == PROGRAM_SOUND or self.is_behavioral:
                if not self.sound_port.strip() or self.sound_port.strip().casefold() == self.behavior_port.strip().casefold():
                    errors.append("Sound Card requires a separate COM port from Harp Behavior.")
                if not self.is_behavioral and (
                    isinstance(self.sound_id, bool)
                    or not isinstance(self.sound_id, int)
                    or not 0 <= self.sound_id <= 31
                ):
                    errors.append("Stored Sound ID must be between 0 and 31.")
                if not self.is_behavioral and (
                    isinstance(self.sound_duration_s, bool)
                    or not math.isfinite(self.sound_duration_s)
                    or not 0.001 <= self.sound_duration_s <= 86_400
                ):
                    errors.append("Sound duration must be between 0.001 and 86,400 seconds.")
            if self.program == PROGRAM_SOUND:
                if self.do3_enabled and self.sound_do3_mode not in SOUND_DO3_MODES:
                    errors.append("Select a supported DO3 mode for Acute infusion + Sound.")
                if self.control_sound_enabled:
                    if (
                        isinstance(self.control_sound_id, bool)
                        or not isinstance(self.control_sound_id, int)
                        or not 0 <= self.control_sound_id <= 31
                    ):
                        errors.append("Control Sound ID must be between 0 and 31.")
                    elif self.control_sound_id == self.sound_id:
                        errors.append("Control Sound ID must differ from the paired Stored Sound ID.")
                    if (
                        isinstance(self.control_sound_duration_s, bool)
                        or not math.isfinite(self.control_sound_duration_s)
                        or not 0.001 <= self.control_sound_duration_s <= 86_400
                    ):
                        errors.append("Control sound duration must be between 0.001 and 86,400 seconds.")
                    if (
                        isinstance(self.control_sound_trials, bool)
                        or not isinstance(self.control_sound_trials, int)
                        or not 1 <= self.control_sound_trials <= 1_000_000
                    ):
                        errors.append("Control sound trials must be an integer from 1 to 1,000,000.")
                    elif (
                        not isinstance(self.sound_trials.total_trials, bool)
                        and isinstance(self.sound_trials.total_trials, int)
                        and self.sound_trials.total_trials + self.control_sound_trials > 1_000_000
                    ):
                        errors.append("Combined infusion and control sound trials must not exceed 1,000,000.")
                    if self.sound_trial_order not in SOUND_TRIAL_ORDERS:
                        errors.append("Select a supported sound trial order.")
            if not self.is_behavioral and not self.data_root.strip():
                errors.append("Data root is required.")
            if not self.is_behavioral and not self.subject_id.strip():
                errors.append("Subject ID is required.")
            if not self.is_behavioral and not self.session_name.strip():
                errors.append("Session name is required.")
            if not self.behavior_port.strip():
                errors.append("The Harp Behavior COM port is required.")
        else:
            if self.piezo.enabled and not self.behavior_port.strip():
                errors.append("Piezo Preview requires the Harp Behavior COM port.")
            if self.secondary_piezo.enabled:
                if not self.secondary_behavior_port.strip():
                    errors.append("Secondary Piezo Preview requires the Secondary Harp Behavior COM port.")
                elif self.secondary_behavior_port.strip().casefold() == self.behavior_port.strip().casefold():
                    errors.append("Secondary Harp Behavior COM port must differ from Primary Behavior.")
        return errors

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @staticmethod
    def _parse_piezo(raw: Any, default: PiezoSettings) -> PiezoSettings:
        if not isinstance(raw, dict):
            return default
        try:
            return PiezoSettings(
                enabled=bool(raw.get("enabled", default.enabled)),
                channel=int(raw.get("channel", default.channel)),
                expected_rate_hz=int(raw.get("expected_rate_hz", default.expected_rate_hz)),
                adc_offset_counts=float(raw.get("adc_offset_counts", default.adc_offset_counts)),
                adc_gain_counts_per_v=float(
                    raw.get("adc_gain_counts_per_v", default.adc_gain_counts_per_v)
                ),
                trace_window_s=float(raw.get("trace_window_s", default.trace_window_s)),
                threshold_v=float(raw.get("threshold_v", default.threshold_v)),
                display_min_v=float(raw.get("display_min_v", default.display_min_v)),
                display_max_v=float(raw.get("display_max_v", default.display_max_v)),
            )
        except (TypeError, ValueError):
            return default

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "RecorderSettings":
        base = cls()
        piezo = cls._parse_piezo(value.get("piezo", {}), base.piezo)
        secondary_piezo = cls._parse_piezo(
            value.get("secondary_piezo", {}), base.secondary_piezo
        )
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
                    raw_save_video = raw.get("save_video")
                    cameras.append(
                        CameraSettings(
                            channel=int(raw["channel"]),
                            enabled=bool(raw.get("enabled", True)),
                            serial=str(raw.get("serial", "")),
                            frame_rate_hz=int(raw.get("frame_rate_hz", 60)),
                            exposure_us=float(raw.get("exposure_us", 0.0)),
                            roi=roi,
                            trigger_port=str(raw.get("trigger_port", "") or "").strip(),
                            save_video=(
                                None if raw_save_video is None else bool(raw_save_video)
                            ),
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
            secondary_behavior_port=str(
                value.get("secondary_behavior_port", base.secondary_behavior_port)
            ),
            duration_s=int(value.get("duration_s", base.duration_s) or 0),
            program=str(value.get("program", PROGRAM_ALIGNMENT)),
            p1_trials=TrialSettings.from_dict(value.get("p1_trials"), syringe_width_s=float(value.get("do2_single_width_s", 15))),
            sound_trials=TrialSettings.from_dict(value.get("sound_trials"), syringe_width_s=float(value.get("do2_single_width_s", 15))),
            random_reward=RandomRewardSettings.from_dict(value.get("random_reward")),
            optical=OpticalSettings.from_dict(value.get("optical")),
            gonogo=GoNoGoSettings.from_dict(value.get("gonogo")),
            aud_response=AuditoryResponseSettings.from_dict(value.get("aud_response")),
            auditory_protocols=value.get("auditory_protocols", {}) if isinstance(value.get("auditory_protocols", {}), dict) else {},
            p1_pulse_width_ms=int(value.get("p1_pulse_width_ms", 100)),
            sound_port=str(value.get("sound_port", "COM3")),
            sound_id=int(value.get("sound_id", 29)),
            sound_duration_s=float(value.get("sound_duration_s", 1)),
            sound_do3_mode=str(value.get("sound_do3_mode", base.sound_do3_mode)),
            control_sound_enabled=bool(
                value.get("control_sound_enabled", base.control_sound_enabled)
            ),
            control_sound_id=int(
                value.get("control_sound_id", base.control_sound_id)
            ),
            control_sound_duration_s=float(
                value.get(
                    "control_sound_duration_s", base.control_sound_duration_s
                )
            ),
            control_sound_trials=int(
                value.get("control_sound_trials", base.control_sound_trials)
            ),
            sound_trial_order=str(
                value.get("sound_trial_order", base.sound_trial_order)
            ),
            do2_enabled=bool(value.get(
                "do2_enabled", value.get("do2_mode") == DO2_MODE_SINGLE
            )),
            do3_enabled=bool(value.get("do3_enabled", True)),
            do3_pulse_width_ms=int(value.get(
                "do3_pulse_width_ms", value.get("do2_pulse_width_ms", 100)
            )),
            do3_interval_s=float(value.get(
                "do3_interval_s", value.get("do2_interval_s", 1.0)
            )),
            do3_hardware_pwm=bool(value.get("do3_hardware_pwm", base.do3_hardware_pwm)),
            do2_single_delay_s=float(
                value.get("do2_single_delay_s", base.do2_single_delay_s)
            ),
            do2_single_width_s=float(
                value.get("do2_single_width_s", base.do2_single_width_s)
            ),
            save_video=bool(value.get("save_video", base.save_video)),
            video_encoder=str(value.get("video_encoder", base.video_encoder)),
            camera_codec=str(value.get("camera_codec", base.camera_codec)),
            pixel_format=str(value.get("pixel_format", base.pixel_format)),
            piezo=piezo,
            secondary_piezo=secondary_piezo,
            cameras=tuple(sorted(cameras, key=lambda camera: camera.channel)),
            custom_tasks=cls._parse_custom_tasks(value.get("custom_tasks")),
        )

    @staticmethod
    def _parse_custom_tasks(raw: Any) -> dict[str, CustomTaskDefinition]:
        if not isinstance(raw, dict):
            return {}
        parsed: dict[str, CustomTaskDefinition] = {}
        for key, item in raw.items():
            try:
                task = CustomTaskDefinition.from_dict(item)
                parsed[task.id or str(key)] = task
            except Exception as exc:
                log.warning("Skipping invalid custom task %r (%s).", key, exc)
        return parsed


def config_path() -> pathlib.Path:
    base = os.environ.get("LOCALAPPDATA")
    root = pathlib.Path(base) if base else pathlib.Path.home() / ".config"
    return root / "two_camera" / "settings.json"


def layout_path() -> pathlib.Path:
    """Return the versioned GUI-layout file beside the saved settings."""
    return config_path().with_name("layout.json")


def load_settings(path: pathlib.Path | None = None, *, legacy_root: pathlib.Path | None = None) -> RecorderSettings:
    target = path or config_path()
    value = {}
    persist_import = True
    try:
        if target.exists():
            value = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("settings root is not an object")
    except Exception as exc:
        log.warning("Could not load %s (%s); using defaults.", target, exc)
        value = {}
        persist_import = False
    root = legacy_root or (target.parent if path is not None else target.parent.parent)
    imported = False
    for key, source in (("gonogo", "gonogo_task"), ("aud_response", "aud_response_task")):
        if key not in value:
            imported = True
            legacy = root / source / "last_session.json"
            try:
                raw = json.loads(legacy.read_text(encoding="utf-8")) if legacy.exists() else {}
                if not isinstance(raw, dict):
                    raise ValueError("expected a settings object")
                value[key] = raw
            except Exception as exc:
                value[key] = {"import_error": f"Could not import {source}: {exc}"}
    if "auditory_protocols" not in value:
        imported = True
        value["auditory_protocols"] = {}
        legacy = root / "aud_response_task" / "protocols.json"
        try:
            raw = json.loads(legacy.read_text(encoding="utf-8")) if legacy.exists() else {}
            if isinstance(raw, dict):
                for name, body in raw.items():
                    spec = body.get("sound_spec") if isinstance(body, dict) else body
                    if isinstance(spec, str):
                        value["auditory_protocols"][str(name)] = spec
        except Exception as exc:
            log.warning("Could not import auditory protocols: %s", exc)
    try:
        settings = RecorderSettings.from_dict(value)
    except Exception as exc:
        log.warning("Invalid recorder settings: %s", exc)
        settings = RecorderSettings()
        persist_import = False
    if imported and persist_import:
        save_settings(settings, target)
    return settings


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
