"""Taskdesigner models, templates, JSON I/O, and rig-validated task runner."""

from __future__ import annotations

import copy
import csv
import dataclasses
import json
import math
import os
import pathlib
import random
import re
import struct
import threading
import time
import uuid
from collections import Counter, OrderedDict, deque
from typing import Any

from .settings import (
    LED0,
    LED1,
    LED_MAX_VOLTAGE_V,
    LED_MIN_VOLTAGE_V,
    led_voltage_to_current_ma,
)

CUSTOM_PROGRAM_PREFIX = "custom:"
STEP_KINDS = (
    "Wait",
    "Play sound",
    "Await response",
    "Branch",
    "Reward",
    "TTL pulse",
    "Optical train",
    "Marker",
    "Repeat",
)
TASK_OUTPUT_CHANNELS = ("P0", "P1", "DO2", "DO3", "P2 DO", "P2 DIO", "LED0", "LED1")
REWARD_OUTPUT_CHANNELS = ("P0", "DO2")
OPTICAL_OUTPUT_CHANNELS = ("P2 DO", "P2 DIO", "LED0", "LED1")
LED_OUTPUT_CHANNELS = ("LED0", "LED1")
CHANNEL_NAME_TO_ID: dict[str, int | str] = {
    "P0": 0,
    "P1": 1,
    "DO2": 2,
    "DO3": 3,
    "P2 DO": "p2_do",
    "P2 DIO": "p2_dio",
    "LED0": LED0,
    "LED1": LED1,
}
_LEGACY_OUTPUT_ALIASES = {
    "reward pump": "P0",
    "p0 reward": "P0",
    "p0": "P0",
    "p1": "P1",
    "ttl 1": "P1",
    "do2": "DO2",
    "do2 syringe": "DO2",
    "do2 syringe pump": "DO2",
    "syringe": "DO2",
    "syringe pump": "DO2",
    "do3": "DO3",
    "p2 do": "P2 DO",
    "p2_do": "P2 DO",
    "p2 dio": "P2 DIO",
    "p2_dio": "P2 DIO",
    "led0": "LED0",
    "l0": "LED0",
    "led 0": "LED0",
    "led1": "LED1",
    "l1": "LED1",
    "led 1": "LED1",
}

DO3_MODE_MARKERS = "markers"
DO3_MODE_MIRROR_REWARD = "mirror_reward"
DO3_MODE_MIRROR_SOUND = "mirror_sound"
DO3_MODE_STEP_ONLY = "step_only"
DO3_TASK_MODES = {
    DO3_MODE_MARKERS: "Periodic recording markers (DO3)",
    DO3_MODE_MIRROR_REWARD: "Mirror Reward pulses on DO3",
    DO3_MODE_MIRROR_SOUND: "Mirror Sound playback on DO3",
    DO3_MODE_STEP_ONLY: "Explicit DO3 steps only",
}
TRIAL_ORDERS = ("Fixed", "Shuffled blocks", "Weighted random")
TRIAL_ROLES = ("custom", "go", "nogo", "catch")
TRIAL_ROLE_LABELS = {
    "custom": "Custom condition",
    "go": "Go (Hit / Miss)",
    "nogo": "NoGo (False Alarm / Correct Rejection)",
    "catch": "Catch (CatchHit / CatchMiss)",
}
HARP_WHO_AM_I = {
    1216: "Harp Behavior",
    1280: "Harp Sound Card",
    1120: "Harp Timestamp Generator",
    1200: "Harp Load Cells",
    1408: "Harp Camera Controller",
}
HARP_PORT_SPECIFICATIONS: tuple[dict[str, str], ...] = (
    {
        "port": "DO0",
        "direction": "OUT",
        "hardware_signal": "Camera 0 Trigger (PWM / DO0)",
        "register_or_mask": "Reg 92/93 (CAMERA0_FREQUENCY)",
        "standard_role": "Camera 1 frame-sync trigger (Line0)",
        "notes": "Driven by Harp camera clock during tasks (10–250 Hz).",
    },
    {
        "port": "DO1",
        "direction": "OUT",
        "hardware_signal": "Camera 1 Trigger (PWM / DO1)",
        "register_or_mask": "Reg 94/95 (CAMERA1_FREQUENCY)",
        "standard_role": "Camera 2 frame-sync trigger (Line0)",
        "notes": "Driven by Harp camera clock during tasks (10–250 Hz).",
    },
    {
        "port": "P0",
        "direction": "OUT",
        "hardware_signal": "SupplyPort0 (12 V valve / solenoid)",
        "register_or_mask": "Mask 0x0008 (OUTPUT_SET/CLEAR)",
        "standard_role": "Primary water/lick-port reward output (+ manual reward)",
        "notes": "Supply output 0x0008 (NOT Port0 digital). Can mirror to DO3.",
    },
    {
        "port": "P1",
        "direction": "OUT",
        "hardware_signal": "SupplyPort1 (12 V auxiliary output)",
        "register_or_mask": "Mask 0x0010 (OUTPUT_SET/CLEAR)",
        "standard_role": "Auxiliary stimulus / whisker / air-puff / supply trigger",
        "notes": "Supply output 0x0010 (NOT DOPort1 0x0002).",
    },
    {
        "port": "DO2",
        "direction": "OUT",
        "hardware_signal": "Digital Output 2",
        "register_or_mask": "Mask 0x1000 (OUTPUT_SET/CLEAR)",
        "standard_role": "Acute infusion / syringe pump trigger or secondary reward",
        "notes": "Supports millisecond to hour-scale infusions.",
    },
    {
        "port": "DO3",
        "direction": "OUT",
        "hardware_signal": "Digital Output 3",
        "register_or_mask": "Mask 0x2000 (OUTPUT_SET/CLEAR)",
        "standard_role": "Sync / alignment marker (periodic, mirrored P0/Sound, or direct step)",
        "notes": "Shared edge mask with P0 or Play sound when mirroring is enabled.",
    },
    {
        "port": "P2 DO",
        "direction": "OUT",
        "hardware_signal": "DOPort2 (Digital Output)",
        "register_or_mask": "Mask 0x0004 (DOPORT2)",
        "standard_role": "Optical pulse train / LED driver channel 1",
        "notes": "Tested pulsing on Behavior FW >= 2.5 (min 2 ms HIGH / 2 ms LOW).",
    },
    {
        "port": "P2 DIO",
        "direction": "OUT",
        "hardware_signal": "SupplyPort2 / P2 Valve Mimic",
        "register_or_mask": "Mask 0x0020 (SUPPLYPORT2)",
        "standard_role": "Secondary optical pulse channel (requires Behavior FW >= 3.4)",
        "notes": "Verifies GPIO LOW before pulsing; leave unused P2 valve return open.",
    },
    {
        "port": "LED0",
        "direction": "OUT",
        "hardware_signal": "Led0 Current DAC (L0 A / K)",
        "register_or_mask": "Reg 73/75 + Mask 0x0040 (LED0)",
        "standard_role": "Laser / LED 0 programmable 0.10–5.00 V @ 50 Ω (2–100 mA)",
        "notes": "Wire 50 Ω shunt across A (Mod+) and K (Mod-); do not short K to GND.",
    },
    {
        "port": "LED1",
        "direction": "OUT",
        "hardware_signal": "Led1 Current DAC (L1 A / K)",
        "register_or_mask": "Reg 74/76 + Mask 0x0080 (LED1)",
        "standard_role": "Laser / LED 1 programmable 0.10–5.00 V @ 50 Ω (2–100 mA)",
        "notes": "Wire 50 Ω shunt across A (Mod+) and K (Mod-); do not short K to GND.",
    },
    {
        "port": "ADC0",
        "direction": "IN",
        "hardware_signal": "Analog Input 0",
        "register_or_mask": "Reg 44 (ANALOG_DATA, 1 kHz)",
        "standard_role": "Piezo lick sensor (Response window & Wait prolongation)",
        "notes": "Streamed continuously at 1000 Hz into PiezoTrace.csv.",
    },
    {
        "port": "Sound Card",
        "direction": "USB",
        "hardware_signal": "Harp Sound Card (WHO_AM_I 1280)",
        "register_or_mask": "Reg 32 Play / Reg 33 Stop / Reg 34 Atten",
        "standard_role": "Stored WAV cue playback (slots 0–31; e.g., Go=29, NoGo=30, Align=31)",
        "notes": "Connects on its own COM port alongside the Harp Behavior board.",
    },
)
ALL_REGISTERABLE_PORTS: tuple[str, ...] = tuple(spec["port"] for spec in HARP_PORT_SPECIFICATIONS)
DEFAULT_REGISTERED_PORTS: tuple[str, ...] = (
    "DO0",
    "DO1",
    "P0",
    "DO3",
    "ADC0",
    "Sound Card",
)
PORT_SECTION_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Camera Frame Sync (Harp PWM)", ("DO0", "DO1")),
    ("12 V Supply / Valve Outputs", ("P0", "P1")),
    ("Digital TTL & Sync Outputs", ("DO2", "DO3")),
    ("Port 2 Optical / Mimic Outputs", ("P2 DO", "P2 DIO")),
    ("LED / Laser DAC Outputs (0.10–5.00 V @ 50 Ω)", ("LED0", "LED1")),
    ("Analog Sensor & Companion Audio", ("ADC0", "Sound Card")),
)


def allowed_step_kinds_for_ports(registered_ports: Any) -> tuple[str, ...]:
    """Return Step kinds permitted by the user's registered Harp/Sound ports."""
    ports = {str(p) for p in (registered_ports or ())}
    allowed: list[str] = []
    for kind in STEP_KINDS:
        if kind == "Play sound":
            if "Sound Card" in ports:
                allowed.append(kind)
        elif kind == "Await response":
            if "ADC0" in ports:
                allowed.append(kind)
        elif kind == "Reward":
            if ports & set(REWARD_OUTPUT_CHANNELS):
                allowed.append(kind)
        elif kind == "TTL pulse":
            if ports & set(TASK_OUTPUT_CHANNELS):
                allowed.append(kind)
        elif kind == "Optical train":
            if ports & set(OPTICAL_OUTPUT_CHANNELS):
                allowed.append(kind)
        else:
            allowed.append(kind)
    return tuple(allowed)


def allowed_channels_for_kind(kind: str, registered_ports: Any) -> tuple[str, ...]:
    """Return output channels allowed for a step kind given registered ports."""
    ports = {str(p) for p in (registered_ports or ())}
    if kind == "Reward":
        base = REWARD_OUTPUT_CHANNELS
    elif kind == "Optical train":
        base = OPTICAL_OUTPUT_CHANNELS
    else:
        base = TASK_OUTPUT_CHANNELS
    return tuple(ch for ch in base if ch in ports)


OVERRIDE_PARAMETERS = (
    "sound_slot",
    "sound_id",
    "delay_ms",
    "duration_ms",
    "maximum_ms",
    "pulse_count",
    "interval_ms",
    "frequency_hz",
    "duty_cycle_pct",
    "voltage_v",
    "prolong_on_lick",
    "prolong_min_ms",
    "prolong_max_ms",
    "prolong_window_ms",
)
TASK_EVENT_COLUMNS = [
    "trial",
    "trial_type",
    "step_id",
    "step_name",
    "event_kind",
    "host_elapsed_s",
    "harp_elapsed_s",
    "detail",
    "value",
]


def _slugify_id(value: str, fallback: str = "task") -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", value.strip().lower()).strip("_")
    return cleaned or fallback


def _is_finite(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _normalize_output_name(value: Any) -> str:
    text = str(value or "P0").strip()
    return _LEGACY_OUTPUT_ALIASES.get(text.casefold(), text)


def _resolve_sound_slot(
    raw: dict[str, Any],
    *,
    sound_map: dict[str, int] | None = None,
    default_slot: int = 2,
) -> int:
    if "sound_slot" in raw and raw["sound_slot"] not in (None, ""):
        try:
            return int(raw["sound_slot"])
        except (TypeError, ValueError):
            return -1
    sound_id = raw.get("sound_id", "")
    if sound_map and str(sound_id) in sound_map:
        return int(sound_map[str(sound_id)])
    text = str(sound_id).strip()
    if text.isdigit():
        return int(text)
    return default_slot


@dataclasses.dataclass(frozen=True)
class TaskStep:
    """One step in a custom Taskdesigner trial flow."""

    name: str = "Wait"
    kind: str = "Wait"
    id: str = dataclasses.field(default_factory=lambda: uuid.uuid4().hex[:12])
    duration_ms: float = 500.0
    maximum_ms: float = 1000.0
    randomize: bool = False
    prolong_on_lick: bool = False
    prolong_min_ms: float = 2000.0
    prolong_max_ms: float = 4000.0
    prolong_window_ms: float = 2000.0
    sound_slot: int = 2
    sound_id: str = "cue"
    output: str = "P0"
    pulse_count: int = 1
    interval_ms: float = 1000.0
    delay_ms: float = 0.0
    voltage_v: float = 5.0
    true_target: str = ""
    false_target: str = ""
    repeat_target: str = ""
    repeat_count: int = 2

    @property
    def frequency_hz(self) -> float:
        return round(1000.0 / self.interval_ms, 2) if self.interval_ms > 0 else 1.0

    @property
    def duty_cycle_pct(self) -> float:
        if self.interval_ms <= 0:
            return 10.0
        return round(min(99.9, max(0.1, self.duration_ms / self.interval_ms * 100.0)), 1)

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(
        cls,
        raw: Any,
        *,
        sound_map: dict[str, int] | None = None,
    ) -> "TaskStep":
        if not isinstance(raw, dict):
            return cls()
        kind = str(raw.get("kind", "Wait"))
        sound_id = str(raw.get("sound_id", "cue"))
        sound_slot = _resolve_sound_slot(raw, sound_map=sound_map, default_slot=2)
        output = _normalize_output_name(raw.get("output", "P0"))
        if kind == "TTL pulse" and "output" not in raw:
            output = "P1"
        elif kind == "Optical train" and "output" not in raw:
            output = "P2 DO"
        interval_ms = float(raw.get("interval_ms", 1000.0))
        duration_ms = float(raw.get("duration_ms", 500.0))
        if "frequency_hz" in raw and _is_finite(raw["frequency_hz"]) and float(raw["frequency_hz"]) > 0:
            interval_ms = max(4.0, round(1000.0 / float(raw["frequency_hz"]), 3))
            if "duty_cycle_pct" not in raw and "duration_ms" not in raw:
                duration_ms = max(2.0, round(interval_ms * 0.5, 3))
        if "duty_cycle_pct" in raw and _is_finite(raw["duty_cycle_pct"]):
            duty = min(99.9, max(0.1, float(raw["duty_cycle_pct"])))
            max_w = max(2.0, interval_ms - 2.0)
            duration_ms = min(max_w, max(2.0, round(interval_ms * (duty / 100.0), 3)))
        return cls(
            name=str(raw.get("name", kind)),
            kind=kind,
            id=str(raw.get("id") or uuid.uuid4().hex[:12]),
            duration_ms=duration_ms,
            maximum_ms=float(raw.get("maximum_ms", 1000.0)),
            randomize=bool(raw.get("randomize", False)),
            prolong_on_lick=bool(raw.get("prolong_on_lick", False)),
            prolong_min_ms=float(raw.get("prolong_min_ms", 2000.0)),
            prolong_max_ms=float(raw.get("prolong_max_ms", 4000.0)),
            prolong_window_ms=float(raw.get("prolong_window_ms", 2000.0)),
            sound_slot=sound_slot,
            sound_id=sound_id,
            output=output,
            pulse_count=int(raw.get("pulse_count", 1)),
            interval_ms=interval_ms,
            delay_ms=float(raw.get("delay_ms", 0.0)),
            voltage_v=float(raw.get("voltage_v", 5.0)),
            true_target=str(raw.get("true_target", "")),
            false_target=str(raw.get("false_target", "")),
            repeat_target=str(raw.get("repeat_target", "")),
            repeat_count=int(raw.get("repeat_count", 2)),
        )


@dataclasses.dataclass(frozen=True)
class TaskTrialType:
    """Named trial condition with behavioral role, own step flow, and/or overrides."""

    name: str = "Condition A"
    weight: float = 1.0
    role: str = "custom"
    steps: tuple[TaskStep, ...] = ()
    overrides: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "weight": self.weight,
            "role": self.role,
            "steps": [step.as_dict() for step in self.steps],
            "overrides": copy.deepcopy(self.overrides),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Any,
        *,
        sound_map: dict[str, int] | None = None,
    ) -> "TaskTrialType":
        if not isinstance(raw, dict):
            return cls()
        overrides: dict[str, dict[str, Any]] = {}
        raw_overrides = raw.get("overrides", {})
        if isinstance(raw_overrides, dict):
            for step_id, changes in raw_overrides.items():
                if not isinstance(changes, dict):
                    continue
                cleaned: dict[str, Any] = {}
                for key, value in changes.items():
                    if key == "sound_id":
                        if sound_map and str(value) in sound_map:
                            cleaned["sound_slot"] = int(sound_map[str(value)])
                        elif str(value).strip().isdigit():
                            cleaned["sound_slot"] = int(str(value).strip())
                        else:
                            cleaned["sound_id"] = str(value)
                    elif key in ("sound_slot", "pulse_count"):
                        cleaned[key] = int(value)
                    elif key == "prolong_on_lick":
                        cleaned[key] = bool(value)
                    elif key in (
                        "duration_ms",
                        "maximum_ms",
                        "interval_ms",
                        "prolong_min_ms",
                        "prolong_max_ms",
                        "prolong_window_ms",
                    ):
                        cleaned[key] = float(value)
                    else:
                        cleaned[key] = value
                overrides[str(step_id)] = cleaned
        steps = tuple(
            TaskStep.from_dict(item, sound_map=sound_map)
            for item in raw.get("steps", ())
        )
        role = str(raw.get("role", "custom")).strip().lower() or "custom"
        return cls(
            name=str(raw.get("name", "Condition A")),
            weight=float(raw.get("weight", 1.0)),
            role=role,
            steps=steps,
            overrides=overrides,
        )


@dataclasses.dataclass(frozen=True)
class CustomTaskDefinition:
    """Complete Taskdesigner task compatible with TwoCamera recording sessions."""

    schema_version: int = 1
    id: str = dataclasses.field(default_factory=lambda: uuid.uuid4().hex[:10])
    name: str = "Sound -> response -> reward"
    trials: int = 10
    seed: int = 42
    randomize_seed: bool = False
    notes: str = ""
    initial_delay_s: float = 0.0
    post_trial_s: float = 5.0
    trial_order: str = "Fixed"
    do3_enabled: bool = True
    do3_mode: str = DO3_MODE_MARKERS
    do3_pulse_width_ms: int = 100
    do3_interval_s: float = 10.0
    lick_threshold_v: float = 0.1
    lick_debounce_ms: float = 60.0
    sound_attenuation_db: float = 0.0
    one_reward_per_trial: bool = True
    secondary_behavior_port: str = ""
    registered_ports: tuple[str, ...] | None = None
    steps: tuple[TaskStep, ...] = ()
    trial_types: tuple[TaskTrialType, ...] = ()

    def __post_init__(self) -> None:
        if self.registered_ports is None:
            merged = set(DEFAULT_REGISTERED_PORTS) | set(self.required_ports())
            normalized = tuple(p for p in ALL_REGISTERABLE_PORTS if p in merged)
        else:
            chosen = {str(p) for p in self.registered_ports}
            normalized = tuple(p for p in ALL_REGISTERABLE_PORTS if p in chosen)
        object.__setattr__(self, "registered_ports", normalized)

    def required_ports(self) -> tuple[str, ...]:
        """Return all Harp/Sound ports actively required by this task's steps and sync."""
        needed: set[str] = set()
        for step in self.all_steps():
            if step.kind == "Play sound":
                needed.add("Sound Card")
            elif step.kind == "Await response" or (step.kind == "Wait" and step.prolong_on_lick):
                needed.add("ADC0")
            elif step.kind in ("Reward", "TTL pulse", "Optical train"):
                if step.output in ALL_REGISTERABLE_PORTS:
                    needed.add(step.output)
        if self.task_do3_enabled:
            needed.add("DO3")
        return tuple(p for p in ALL_REGISTERABLE_PORTS if p in needed)

    @property
    def program_key(self) -> str:
        return f"{CUSTOM_PROGRAM_PREFIX}{self.id}"

    def all_steps(self) -> tuple[TaskStep, ...]:
        """Return default steps and every step inside per-condition step flows."""
        collected = list(self.steps)
        for trial_type in self.trial_types:
            collected.extend(trial_type.steps)
        return tuple(collected)

    @property
    def uses_sound(self) -> bool:
        return any(step.kind == "Play sound" for step in self.all_steps())

    @property
    def requires_piezo(self) -> bool:
        return any(
            step.kind == "Await response"
            or (step.kind == "Wait" and step.prolong_on_lick)
            for step in self.all_steps()
        )

    @property
    def has_behavioral_roles(self) -> bool:
        return any(
            trial_type.role in ("go", "nogo", "catch")
            for trial_type in self.trial_types
        )

    @property
    def used_channels(self) -> set[int | str]:
        channels: set[int | str] = set()
        for step in self.all_steps():
            if step.kind in ("Reward", "TTL pulse", "Optical train"):
                channel = CHANNEL_NAME_TO_ID.get(step.output)
                if channel is not None:
                    channels.add(channel)
        return channels

    @property
    def uses_independent_do3_markers(self) -> bool:
        return (
            self.do3_enabled
            and self.do3_mode == DO3_MODE_MARKERS
            and 3 not in self.used_channels
        )

    @property
    def uses_direct_do3(self) -> bool:
        return (3 in self.used_channels) or (
            self.do3_enabled
            and self.do3_mode in (DO3_MODE_MIRROR_REWARD, DO3_MODE_MIRROR_SOUND)
        )

    @property
    def task_do3_enabled(self) -> bool:
        return self.uses_independent_do3_markers or self.uses_direct_do3

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "name": self.name,
            "trials": self.trials,
            "seed": self.seed,
            "randomize_seed": self.randomize_seed,
            "notes": self.notes,
            "initial_delay_s": self.initial_delay_s,
            "post_trial_s": self.post_trial_s,
            "trial_order": self.trial_order,
            "do3_enabled": self.do3_enabled,
            "do3_mode": self.do3_mode,
            "do3_pulse_width_ms": self.do3_pulse_width_ms,
            "do3_interval_s": self.do3_interval_s,
            "lick_threshold_v": self.lick_threshold_v,
            "lick_debounce_ms": self.lick_debounce_ms,
            "sound_attenuation_db": self.sound_attenuation_db,
            "one_reward_per_trial": self.one_reward_per_trial,
            "secondary_behavior_port": self.secondary_behavior_port,
            "registered_ports": list(self.registered_ports or ()),
            "steps": [step.as_dict() for step in self.steps],
            "trial_types": [trial_type.as_dict() for trial_type in self.trial_types],
        }

    @classmethod
    def from_dict(
        cls,
        raw: Any,
        *,
        sound_map: dict[str, int] | None = None,
    ) -> "CustomTaskDefinition":
        if not isinstance(raw, dict):
            return cls.starter()
        version = raw.get("schema_version", 1)
        if version != 1:
            raise ValueError(f"Unsupported task schema_version: {version}")
        name = str(raw.get("name", "Custom task")).strip() or "Custom task"
        task_id = str(raw.get("id") or _slugify_id(name, fallback=uuid.uuid4().hex[:10]))
        steps = tuple(
            TaskStep.from_dict(item, sound_map=sound_map)
            for item in raw.get("steps", ())
        )
        trial_types = tuple(
            TaskTrialType.from_dict(item, sound_map=sound_map)
            for item in raw.get("trial_types", ())
        )
        return cls(
            schema_version=1,
            id=task_id,
            name=name,
            trials=int(raw.get("trials", 10)),
            seed=int(raw.get("seed", 42)),
            randomize_seed=bool(raw.get("randomize_seed", False)),
            notes=str(raw.get("notes", "")),
            initial_delay_s=float(raw.get("initial_delay_s", 0.0)),
            post_trial_s=float(raw.get("post_trial_s", 5.0)),
            trial_order=str(raw.get("trial_order", "Fixed")),
            do3_enabled=bool(raw.get("do3_enabled", True)),
            do3_mode=str(raw.get("do3_mode", DO3_MODE_MARKERS)),
            do3_pulse_width_ms=int(raw.get("do3_pulse_width_ms", 100)),
            do3_interval_s=float(raw.get("do3_interval_s", 10.0)),
            lick_threshold_v=float(raw.get("lick_threshold_v", 0.1)),
            lick_debounce_ms=float(raw.get("lick_debounce_ms", 60.0)),
            sound_attenuation_db=float(raw.get("sound_attenuation_db", 0.0)),
            one_reward_per_trial=bool(raw.get("one_reward_per_trial", True)),
            secondary_behavior_port=str(raw.get("secondary_behavior_port", "")).strip(),
            registered_ports=(
                tuple(str(p) for p in raw["registered_ports"])
                if isinstance(raw.get("registered_ports"), (list, tuple))
                else None
            ),
            steps=steps,
            trial_types=trial_types,
        )

    @classmethod
    def starter(cls) -> "CustomTaskDefinition":
        return cls(
            id="starter_sound_reward",
            name="Sound -> response -> reward",
            trials=10,
            seed=42,
            notes="Starter cue -> piezo response -> P0 reward task.",
            initial_delay_s=0.0,
            post_trial_s=5.0,
            do3_enabled=True,
            do3_mode=DO3_MODE_MARKERS,
            steps=(
                TaskStep(id="settle", name="Settle", kind="Wait", duration_ms=500.0),
                TaskStep(
                    id="cue",
                    name="Play cue",
                    kind="Play sound",
                    duration_ms=100.0,
                    sound_slot=2,
                    sound_id="cue",
                ),
                TaskStep(
                    id="response",
                    name="Wait for piezo",
                    kind="Await response",
                    duration_ms=1500.0,
                ),
                TaskStep(
                    id="choice",
                    name="Response received?",
                    kind="Branch",
                    true_target="reward",
                    false_target="iti",
                ),
                TaskStep(
                    id="reward",
                    name="Deliver reward",
                    kind="Reward",
                    duration_ms=40.0,
                    output="P0",
                ),
                TaskStep(
                    id="iti",
                    name="Intertrial interval",
                    kind="Wait",
                    duration_ms=500.0,
                    maximum_ms=1000.0,
                    randomize=True,
                ),
            ),
        )

    def _validate_steps(self, steps: tuple[TaskStep, ...]) -> list[str]:
        errors: list[str] = []
        if not steps:
            return ["Add at least one step."]
        ids = [step.id for step in steps]
        if len(set(ids)) != len(ids) or any(not step_id for step_id in ids):
            errors.append("Step identifiers must be unique and nonempty.")
        for index, step in enumerate(steps):
            if step.kind not in STEP_KINDS:
                errors.append(f"{step.name}: unsupported step type '{step.kind}'.")
                continue
            if (
                not _is_finite(step.duration_ms)
                or not _is_finite(step.maximum_ms)
                or not 0 <= step.duration_ms <= 3_600_000
                or (
                    step.randomize
                    and not step.duration_ms <= step.maximum_ms <= 3_600_000
                )
            ):
                errors.append(f"{step.name}: invalid duration range.")
            if step.kind == "Wait" and step.prolong_on_lick:
                if (
                    not _is_finite(step.prolong_min_ms)
                    or not _is_finite(step.prolong_max_ms)
                    or not 0 <= step.prolong_min_ms <= step.prolong_max_ms <= 3_600_000
                ):
                    errors.append(f"{step.name}: invalid lick-extension duration range.")
                if (
                    not _is_finite(step.prolong_window_ms)
                    or not 0 <= step.prolong_window_ms <= 3_600_000
                ):
                    errors.append(
                        f"{step.name}: lick-extension cutoff window must be 0–3,600,000 ms."
                    )
            if step.kind == "Play sound":
                if (
                    isinstance(step.sound_slot, bool)
                    or not isinstance(step.sound_slot, int)
                    or not 0 <= step.sound_slot <= 31
                ):
                    errors.append(f"{step.name}: select a Sound Card slot from 0 to 31.")
                if _is_finite(step.duration_ms) and step.duration_ms < 1:
                    errors.append(f"{step.name}: sound playback duration must be at least 1 ms.")
            elif step.kind == "Await response":
                if _is_finite(step.duration_ms) and step.duration_ms < 1:
                    errors.append(f"{step.name}: response window must be at least 1 ms.")
            elif step.kind == "Reward":
                if step.output not in REWARD_OUTPUT_CHANNELS:
                    errors.append(f"{step.name}: reward output must be P0 or DO2.")
                elif _is_finite(step.duration_ms):
                    upper = 60_000 if step.output == "P0" else 86_400_000
                    max_dur = step.maximum_ms if step.randomize else step.duration_ms
                    if step.duration_ms < 1 or max_dur > upper:
                        errors.append(
                            f"{step.name}: {step.output} pulse must be between 1 and {upper:,} ms."
                        )
            elif step.kind == "TTL pulse":
                if step.output not in TASK_OUTPUT_CHANNELS:
                    errors.append(
                        f"{step.name}: output must be one of {', '.join(TASK_OUTPUT_CHANNELS)}."
                    )
                else:
                    if _is_finite(step.duration_ms):
                        min_ms = 2 if step.output in OPTICAL_OUTPUT_CHANNELS else 1
                        upper = 86_400_000 if step.output == "DO2" else 60_000
                        max_dur = step.maximum_ms if step.randomize else step.duration_ms
                        if step.duration_ms < min_ms or max_dur > upper:
                            errors.append(
                                f"{step.name}: {step.output} pulse must be between {min_ms} and {upper:,} ms."
                            )
                    if step.output in LED_OUTPUT_CHANNELS and (
                        not _is_finite(step.voltage_v)
                        or not LED_MIN_VOLTAGE_V <= float(step.voltage_v) <= LED_MAX_VOLTAGE_V
                    ):
                        errors.append(
                            f"{step.name}: {step.output} laser voltage must be {LED_MIN_VOLTAGE_V:.2f}–{LED_MAX_VOLTAGE_V:.2f} V."
                        )
                if (
                    isinstance(step.pulse_count, bool)
                    or not isinstance(step.pulse_count, int)
                    or not 1 <= step.pulse_count <= 1_000_000
                ):
                    errors.append(f"{step.name}: pulse count must be 1–1,000,000.")
                elif step.pulse_count > 1:
                    if not _is_finite(step.interval_ms) or not 4 <= step.interval_ms <= 86_400_000:
                        errors.append(f"{step.name}: pulse interval must be 4–86,400,000 ms.")
                    elif _is_finite(step.duration_ms):
                        max_dur = step.maximum_ms if step.randomize else step.duration_ms
                        if step.interval_ms - max_dur < 2.0 - 1e-9:
                            errors.append(
                                f"{step.name}: interval must leave at least 2 ms LOW between pulses."
                            )
                if not _is_finite(step.delay_ms) or not 0 <= float(step.delay_ms) <= 3_600_000:
                    errors.append(f"{step.name}: onset delay must be 0–3,600,000 ms.")
            elif step.kind == "Optical train":
                if step.output not in OPTICAL_OUTPUT_CHANNELS:
                    errors.append(
                        f"{step.name}: optical train output must be one of {', '.join(OPTICAL_OUTPUT_CHANNELS)}."
                    )
                elif step.output in LED_OUTPUT_CHANNELS and (
                    not _is_finite(step.voltage_v)
                    or not LED_MIN_VOLTAGE_V <= float(step.voltage_v) <= LED_MAX_VOLTAGE_V
                ):
                    errors.append(
                        f"{step.name}: {step.output} laser voltage must be {LED_MIN_VOLTAGE_V:.2f}–{LED_MAX_VOLTAGE_V:.2f} V."
                    )
                if not _is_finite(step.delay_ms) or not 0 <= float(step.delay_ms) <= 3_600_000:
                    errors.append(f"{step.name}: onset delay must be 0–3,600,000 ms.")
                if _is_finite(step.duration_ms):
                    max_dur = step.maximum_ms if step.randomize else step.duration_ms
                    if step.duration_ms < 2 or max_dur > 60_000:
                        errors.append(f"{step.name}: optical pulse width must be 2–60,000 ms.")
                if (
                    isinstance(step.pulse_count, bool)
                    or not isinstance(step.pulse_count, int)
                    or not 1 <= step.pulse_count <= 1_000_000
                ):
                    errors.append(f"{step.name}: pulse count must be 1–1,000,000.")
                if not _is_finite(step.interval_ms) or not 4 <= step.interval_ms <= 86_400_000:
                    errors.append(f"{step.name}: pulse interval must be 4–86,400,000 ms.")
                elif step.pulse_count > 1 and _is_finite(step.duration_ms):
                    max_dur = step.maximum_ms if step.randomize else step.duration_ms
                    if step.interval_ms - max_dur < 2.0 - 1e-9:
                        errors.append(
                            f"{step.name}: interval must leave at least 2 ms LOW between pulses."
                        )
            elif step.kind == "Branch":
                if any(
                    target not in ids or ids.index(target) <= index
                    for target in (step.true_target, step.false_target)
                ):
                    errors.append(
                        f"{step.name}: branch targets must be later steps. Use Repeat for loops."
                    )
            elif step.kind == "Repeat":
                if (
                    step.repeat_target not in ids
                    or ids.index(step.repeat_target) >= index
                    or isinstance(step.repeat_count, bool)
                    or not isinstance(step.repeat_count, int)
                    or not 1 <= step.repeat_count <= 10_000
                ):
                    errors.append(
                        f"{step.name}: select an earlier repeat target and count 1–10,000."
                    )
        return errors

    def validate(self) -> list[str]:
        errors: list[str] = []
        if self.schema_version != 1:
            errors.append("Unsupported task schema version.")
        if not self.name.strip():
            errors.append("Task name is required.")
        if not self.id.strip():
            errors.append("Task ID is required.")
        if (
            isinstance(self.trials, bool)
            or not isinstance(self.trials, int)
            or not 1 <= self.trials <= 100_000
        ):
            errors.append("Trial count must be an integer from 1 to 100,000.")
        if not _is_finite(self.initial_delay_s) or not 0 <= self.initial_delay_s <= 86_400:
            errors.append("Initial delay must be between 0 and 86,400 seconds.")
        if not _is_finite(self.post_trial_s) or not 0 <= self.post_trial_s <= 86_400:
            errors.append("Post-trial recording must be between 0 and 86,400 seconds.")
        if self.trial_order not in TRIAL_ORDERS:
            errors.append("Choose a supported trial ordering.")
        if self.do3_mode not in DO3_TASK_MODES:
            errors.append("Choose a supported DO3 mode.")
        if not _is_finite(self.lick_threshold_v) or self.lick_threshold_v <= 0:
            errors.append("Piezo lick threshold must be positive.")
        if not _is_finite(self.lick_debounce_ms) or self.lick_debounce_ms < 0:
            errors.append("Piezo lick debounce cannot be negative.")
        if (
            not _is_finite(self.sound_attenuation_db)
            or not 0 <= self.sound_attenuation_db <= 130
        ):
            errors.append("Sound attenuation must be 0–130 dB.")
        if 3 in self.used_channels and self.do3_enabled and self.do3_mode != DO3_MODE_STEP_ONLY:
            errors.append(
                "Set DO3 mode to 'Explicit DO3 steps only' or disable automatic DO3 when a step drives DO3 directly."
            )
        if self.uses_independent_do3_markers:
            if (
                isinstance(self.do3_pulse_width_ms, bool)
                or not isinstance(self.do3_pulse_width_ms, int)
                or not 1 <= self.do3_pulse_width_ms <= 60_000
            ):
                errors.append("DO3 marker width must be between 1 and 60,000 ms.")
            if not _is_finite(self.do3_interval_s) or not 0.1 <= self.do3_interval_s <= 86_400:
                errors.append("DO3 marker interval must be between 0.1 and 86,400 seconds.")
            elif (
                _is_finite(self.do3_pulse_width_ms)
                and self.do3_interval_s <= self.do3_pulse_width_ms / 1000.0
            ):
                errors.append("DO3 marker interval must exceed the marker width.")
            if (
                _is_finite(self.post_trial_s)
                and _is_finite(self.do3_pulse_width_ms)
                and self.post_trial_s < 2.0 * self.do3_pulse_width_ms / 1000.0
            ):
                errors.append("Post-trial recording must be at least two DO3 marker widths.")

        registered_set = set(self.registered_ports or ())
        missing_ports = [p for p in self.required_ports() if p not in registered_set]
        if missing_ports:
            errors.append(
                "Register required port(s) in Step 1 before using them in the protocol: "
                + ", ".join(missing_ports)
                + "."
            )
        errors.extend(self._validate_steps(self.steps))

        if len({t.name for t in self.trial_types}) != len(self.trial_types):
            errors.append("Trial type names must be unique.")
        for trial_type in self.trial_types:
            if (
                not trial_type.name.strip()
                or not _is_finite(trial_type.weight)
                or trial_type.weight <= 0
            ):
                errors.append("Trial type names and positive finite weights are required.")
            if trial_type.role not in TRIAL_ROLES:
                errors.append(
                    f"{trial_type.name}: unsupported condition role '{trial_type.role}'."
                )
            base_steps = trial_type.steps if trial_type.steps else self.steps
            variant_steps = [copy.deepcopy(s) for s in base_steps]
            malformed = False
            for step_id, changes in trial_type.overrides.items():
                step_index = next(
                    (idx for idx, s in enumerate(variant_steps) if s.id == step_id),
                    None,
                )
                if step_index is None or not isinstance(changes, dict):
                    errors.append(f"{trial_type.name}: unknown step reference '{step_id}'.")
                    malformed = True
                    continue
                step_dict = variant_steps[step_index].as_dict()
                for key, value in changes.items():
                    if key not in OVERRIDE_PARAMETERS:
                        errors.append(
                            f"{trial_type.name}: unsupported override parameter '{key}'."
                        )
                        malformed = True
                    else:
                        step_dict[key] = value
                variant_steps[step_index] = TaskStep.from_dict(step_dict)
            if not malformed and (trial_type.steps or trial_type.overrides):
                for err in self._validate_steps(tuple(variant_steps)):
                    errors.append(f"{trial_type.name}: {err}")
        return errors


def _read_companion_sound_map(task_path: pathlib.Path) -> dict[str, int]:
    for candidate in (
        task_path.parent / "sounds.json",
        task_path.parent.parent / "sounds.json",
    ):
        if not candidate.is_file():
            continue
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(raw, list):
            mapping: dict[str, int] = {}
            for item in raw:
                if isinstance(item, dict) and "id" in item and "slot" in item:
                    try:
                        mapping[str(item["id"])] = int(item["slot"])
                    except (TypeError, ValueError):
                        pass
            if mapping:
                return mapping
    return {}


def load_task_file(path: pathlib.Path | str) -> CustomTaskDefinition:
    """Load a TwoCamera or Taskdesigner prototype JSON task file."""
    target = pathlib.Path(path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    sound_map = _read_companion_sound_map(target)
    return CustomTaskDefinition.from_dict(raw, sound_map=sound_map)


def save_task_file(path: pathlib.Path | str, task: CustomTaskDefinition) -> None:
    """Atomically write a CustomTaskDefinition JSON file."""
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(
        json.dumps(task.as_dict(), indent=2, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )
    os.replace(tmp, target)


def template_from_program(
    program_key: str, settings: Any | None = None
) -> CustomTaskDefinition:
    """Create an editable CustomTaskDefinition matching one of TwoCamera's programs."""
    if program_key == "starter":
        return CustomTaskDefinition.starter()
    if settings is None:
        from .settings import RecorderSettings

        settings = RecorderSettings()

    if program_key == "alignment":
        steps = [
            TaskStep(
                id="delay",
                name="Pre-infusion baseline",
                kind="Wait",
                duration_ms=float(settings.do2_single_delay_s) * 1000.0,
            ),
            TaskStep(
                id="infusion",
                name="DO2 Syringe infusion",
                kind="TTL pulse",
                duration_ms=float(settings.do2_single_width_s) * 1000.0,
                output="DO2",
            ),
        ]
        if not settings.do2_enabled:
            steps = [
                TaskStep(
                    id="record_wait",
                    name="Baseline recording",
                    kind="Wait",
                    duration_ms=max(1000.0, float(settings.duration_s or 10) * 1000.0),
                )
            ]
        return CustomTaskDefinition(
            id="tpl_acute_infusion",
            name="Acute infusion (custom)",
            trials=1,
            initial_delay_s=0.0,
            post_trial_s=max(1.0, float(settings.do3_pulse_width_ms) * 2 / 1000.0),
            do3_enabled=settings.do3_enabled,
            do3_mode=DO3_MODE_MARKERS,
            do3_pulse_width_ms=settings.do3_pulse_width_ms,
            do3_interval_s=settings.do3_interval_s,
            steps=tuple(steps),
        )

    if program_key == "p1":
        profile = settings.p1_trials
        steps = [
            TaskStep(
                id="whisker",
                name="P1 Whisker stimulus",
                kind="TTL pulse",
                duration_ms=float(settings.p1_pulse_width_ms),
                output="P1",
            ),
        ]
        if settings.do2_enabled:
            steps.append(
                TaskStep(
                    id="syringe",
                    name="DO2 Syringe infusion",
                    kind="TTL pulse",
                    duration_ms=float(profile.syringe_width_s) * 1000.0,
                    output="DO2",
                )
            )
        steps.append(
            TaskStep(
                id="iti",
                name="Intertrial interval",
                kind="Wait",
                duration_ms=float(profile.iti_min_s) * 1000.0,
                maximum_ms=float(profile.iti_max_s) * 1000.0,
                randomize=profile.iti_max_s > profile.iti_min_s,
            )
        )
        return CustomTaskDefinition(
            id="tpl_whisker_infusion",
            name="Acute infusion + Whisker (custom)",
            trials=profile.total_trials,
            initial_delay_s=float(profile.initial_delay_s),
            post_trial_s=float(profile.post_trial_s),
            do3_enabled=settings.do3_enabled,
            do3_mode=DO3_MODE_MARKERS,
            do3_pulse_width_ms=settings.do3_pulse_width_ms,
            do3_interval_s=settings.do3_interval_s,
            steps=tuple(steps),
        )

    if program_key == "sound":
        profile = settings.sound_trials
        steps = [
            TaskStep(
                id="sound",
                name="Play sound cue",
                kind="Play sound",
                duration_ms=float(settings.sound_duration_s) * 1000.0,
                sound_slot=int(settings.sound_id),
                sound_id=str(settings.sound_id),
            )
        ]
        if settings.do2_enabled:
            steps.append(
                TaskStep(
                    id="syringe",
                    name="DO2 Syringe infusion",
                    kind="TTL pulse",
                    duration_ms=float(profile.syringe_width_s) * 1000.0,
                    output="DO2",
                )
            )
        steps.append(
            TaskStep(
                id="iti",
                name="Intertrial interval",
                kind="Wait",
                duration_ms=float(profile.iti_min_s) * 1000.0,
                maximum_ms=float(profile.iti_max_s) * 1000.0,
                randomize=profile.iti_max_s > profile.iti_min_s,
            )
        )
        trial_types: tuple[TaskTrialType, ...] = ()
        total_trials = profile.total_trials
        trial_order = "Fixed"
        if settings.control_sound_enabled:
            total_trials = profile.total_trials + settings.control_sound_trials
            trial_order = "Shuffled blocks"
            trial_types = (
                TaskTrialType(
                    name="Paired",
                    weight=float(profile.total_trials),
                    overrides={
                        "sound": {
                            "sound_slot": int(settings.sound_id),
                            "duration_ms": float(settings.sound_duration_s) * 1000.0,
                        }
                    },
                ),
                TaskTrialType(
                    name="Control",
                    weight=float(settings.control_sound_trials),
                    overrides={
                        "sound": {
                            "sound_slot": int(settings.control_sound_id),
                            "duration_ms": float(settings.control_sound_duration_s) * 1000.0,
                        }
                    },
                ),
            )
        do3_mode = (
            DO3_MODE_MIRROR_SOUND
            if settings.sound_do3_mode == "sound"
            else DO3_MODE_MARKERS
        )
        return CustomTaskDefinition(
            id="tpl_sound_infusion",
            name="Acute infusion + Sound (custom)",
            trials=total_trials,
            initial_delay_s=float(profile.initial_delay_s),
            post_trial_s=float(profile.post_trial_s),
            trial_order=trial_order,
            do3_enabled=settings.do3_enabled,
            do3_mode=do3_mode,
            do3_pulse_width_ms=settings.do3_pulse_width_ms,
            do3_interval_s=settings.do3_interval_s,
            steps=tuple(steps),
            trial_types=trial_types,
        )

    if program_key == "random_reward":
        profile = settings.random_reward
        output = "P0" if profile.output == "p0" else "DO2"
        width_ms = (
            float(profile.p0_width_ms)
            if profile.output == "p0"
            else float(profile.do2_width_s) * 1000.0
        )
        return CustomTaskDefinition(
            id="tpl_random_reward",
            name="Random reward/infusion (custom)",
            trials=profile.total_trials,
            initial_delay_s=float(profile.initial_delay_s),
            post_trial_s=float(profile.post_trial_s),
            do3_enabled=True,
            do3_mode=DO3_MODE_MIRROR_REWARD,
            steps=(
                TaskStep(
                    id="delivery",
                    name=f"Deliver {output}",
                    kind="Reward",
                    duration_ms=width_ms,
                    output=output,
                ),
                TaskStep(
                    id="iti",
                    name="Intertrial interval",
                    kind="Wait",
                    duration_ms=float(profile.iti_min_s) * 1000.0,
                    maximum_ms=float(profile.iti_max_s) * 1000.0,
                    randomize=profile.iti_max_s > profile.iti_min_s,
                ),
            ),
        )

    if program_key == "gonogo":
        profile = settings.gonogo
        go_slot = min(31, max(0, int(profile.go_sound_index)))
        nogo_slot = min(31, max(0, int(profile.nogo_sound_index)))
        align_slot = min(31, max(0, int(profile.alignment_tone_index)))
        punish_slot = (
            min(31, max(0, int(profile.punishment_sound_index)))
            if getattr(profile, "punishment_tone_enabled", False)
            else align_slot
        )
        catch_pct = min(99.0, max(0.0, float(profile.percentage_catch_trials)))
        go_pct = min(100.0, max(0.0, float(profile.percentage_go_trials)))
        go_weight = max(1.0, round((1.0 - catch_pct / 100.0) * go_pct, 2))
        nogo_weight = max(1.0, round((1.0 - catch_pct / 100.0) * (100.0 - go_pct), 2))
        catch_weight = max(0.0, round(catch_pct, 2))

        iti_step = TaskStep(
            id="iti",
            name="ITI",
            kind="Wait",
            duration_ms=float(profile.iti_lower) * 1000.0,
            maximum_ms=float(profile.iti_upper) * 1000.0,
            randomize=profile.iti_upper > profile.iti_lower,
            prolong_on_lick=bool(profile.iti_prolongation_enabled),
            prolong_min_ms=float(profile.penalty_lower) * 1000.0,
            prolong_max_ms=float(profile.penalty_upper) * 1000.0,
            prolong_window_ms=2000.0,
        )
        go_steps = (
            iti_step,
            TaskStep(
                id="go_cue",
                name="Play Go tone",
                kind="Play sound",
                duration_ms=100.0,
                sound_slot=go_slot,
                sound_id=str(go_slot),
            ),
            TaskStep(
                id="go_resp",
                name="Go response window",
                kind="Await response",
                duration_ms=float(profile.go_response_window) * 1000.0,
            ),
            TaskStep(
                id="go_choice",
                name="Lick detected?",
                kind="Branch",
                true_target="go_align",
                false_target="go_end",
            ),
            TaskStep(
                id="go_align",
                name="Play alignment tone",
                kind="Play sound",
                duration_ms=100.0,
                sound_slot=align_slot,
                sound_id=str(align_slot),
            ),
            TaskStep(
                id="go_reward",
                name="Deliver P0 reward",
                kind="Reward",
                duration_ms=float(profile.reward_pulse_period_ms),
                output="P0",
            ),
            TaskStep(
                id="go_end",
                name="Trial end marker",
                kind="Marker",
            ),
        )
        nogo_steps = (
            iti_step,
            TaskStep(
                id="nogo_cue",
                name="Play NoGo tone",
                kind="Play sound",
                duration_ms=100.0,
                sound_slot=nogo_slot,
                sound_id=str(nogo_slot),
            ),
            TaskStep(
                id="nogo_resp",
                name="NoGo response window",
                kind="Await response",
                duration_ms=float(profile.nogo_response_window) * 1000.0,
            ),
            TaskStep(
                id="nogo_choice",
                name="False alarm lick?",
                kind="Branch",
                true_target="nogo_tone",
                false_target="nogo_end",
            ),
            TaskStep(
                id="nogo_tone",
                name="Play penalty / align tone",
                kind="Play sound",
                duration_ms=100.0,
                sound_slot=punish_slot,
                sound_id=str(punish_slot),
            ),
            TaskStep(
                id="nogo_penalty",
                name="Penalty timeout",
                kind="Wait",
                duration_ms=float(profile.response_timeout) * 1000.0,
            ),
            TaskStep(
                id="nogo_end",
                name="Trial end marker",
                kind="Marker",
            ),
        )
        catch_steps = (
            iti_step,
            TaskStep(
                id="catch_align",
                name="Play catch alignment marker",
                kind="Play sound",
                duration_ms=100.0,
                sound_slot=align_slot,
                sound_id=str(align_slot),
            ),
            TaskStep(
                id="catch_resp",
                name="Catch response window",
                kind="Await response",
                duration_ms=float(profile.go_response_window) * 1000.0,
            ),
            TaskStep(
                id="catch_end",
                name="Trial end marker",
                kind="Marker",
            ),
        )
        trial_types = [
            TaskTrialType(
                name="Go",
                weight=go_weight,
                role="go",
                steps=go_steps,
            ),
            TaskTrialType(
                name="NoGo",
                weight=nogo_weight,
                role="nogo",
                steps=nogo_steps,
            ),
        ]
        if catch_weight > 0:
            trial_types.append(
                TaskTrialType(
                    name="Catch",
                    weight=catch_weight,
                    role="catch",
                    steps=catch_steps,
                )
            )
        return CustomTaskDefinition(
            id="tpl_gonogo",
            name="Go/NoGo (custom)",
            trials=int(profile.number_of_trials),
            initial_delay_s=0.0,
            post_trial_s=float(profile.post_session_capture_s),
            trial_order="Weighted random",
            do3_enabled=profile.reward_sync_pulse_enabled,
            do3_mode=DO3_MODE_MIRROR_REWARD if profile.reward_sync_pulse_enabled else DO3_MODE_STEP_ONLY,
            lick_threshold_v=float(profile.lick_threshold),
            lick_debounce_ms=float(profile.lick_debounce_ms),
            sound_attenuation_db=float(profile.sound_attenuation_db),
            steps=go_steps,
            trial_types=tuple(trial_types),
        )

    if program_key == "aud_response":
        from .behavior_settings import parse_sound_spec

        profile = settings.aud_response
        parsed = parse_sound_spec(profile.sound_spec)
        total_trials = sum(count for _, count in parsed)
        first_slot = min(31, max(0, parsed[0][0])) if parsed else 2
        trial_types = tuple(
            TaskTrialType(
                name=f"Sound {sid}",
                weight=float(max(1, count)),
                overrides={"tone": {"sound_slot": min(31, max(0, sid))}},
            )
            for sid, count in parsed
            if count > 0
        )
        return CustomTaskDefinition(
            id="tpl_auditory_response",
            name="Auditory Response (custom)",
            trials=max(1, total_trials),
            initial_delay_s=0.0,
            post_trial_s=float(profile.post_session_capture_s),
            trial_order="Shuffled blocks",
            do3_enabled=profile.reward_sync_pulse_enabled,
            do3_mode=DO3_MODE_MIRROR_SOUND if profile.reward_sync_pulse_enabled else DO3_MODE_MARKERS,
            lick_threshold_v=float(profile.lick_threshold),
            lick_debounce_ms=float(profile.lick_debounce_ms),
            sound_attenuation_db=float(profile.sound_attenuation_db),
            steps=(
                TaskStep(
                    id="iti",
                    name="ITI",
                    kind="Wait",
                    duration_ms=float(profile.iti_lower) * 1000.0,
                    maximum_ms=float(profile.iti_upper) * 1000.0,
                    randomize=profile.iti_upper > profile.iti_lower,
                ),
                TaskStep(
                    id="tone",
                    name="Play stimulus",
                    kind="Play sound",
                    duration_ms=max(10.0, float(profile.tone_duration) * 1000.0),
                    sound_slot=first_slot,
                    sound_id=str(first_slot),
                ),
            ),
            trial_types=trial_types,
        )

    if program_key == "optical":
        profile = settings.optical
        steps = []
        for channel_key, label in (("p2_do", "P2 DO"), ("p2_dio", "P2 DIO"), ("led0", "LED0"), ("led1", "LED1")):
            train = getattr(profile, channel_key)
            if train.enabled:
                steps.append(
                    TaskStep(
                        id=f"{channel_key}_train",
                        name=f"{label} optical train",
                        kind="Optical train",
                        duration_ms=float(train.width_ms),
                        output=label,
                        pulse_count=int(train.pulse_count),
                        interval_ms=float(train.interval_s) * 1000.0,
                        delay_ms=float(train.delay_s) * 1000.0,
                        voltage_v=float(train.voltage_v),
                    )
                )
        if profile.do2_enabled:
            steps.append(
                TaskStep(
                    id="syringe",
                    name="DO2 Syringe infusion",
                    kind="TTL pulse",
                    duration_ms=float(profile.syringe_width_s) * 1000.0,
                    output="DO2",
                )
            )
        steps.append(
            TaskStep(
                id="iti",
                name="Intertrial interval",
                kind="Wait",
                duration_ms=float(profile.iti_min_s) * 1000.0,
                maximum_ms=float(profile.iti_max_s) * 1000.0,
                randomize=profile.iti_max_s > profile.iti_min_s,
            )
        )
        return CustomTaskDefinition(
            id="tpl_optical",
            name="Infusion + Optical Pulse (custom)",
            trials=profile.total_trials,
            initial_delay_s=float(profile.initial_delay_s),
            post_trial_s=float(profile.post_trial_s),
            do3_enabled=profile.do3_enabled,
            do3_mode=DO3_MODE_MARKERS,
            do3_pulse_width_ms=profile.do3_pulse_width_ms,
            do3_interval_s=profile.do3_interval_s,
            steps=tuple(steps),
        )

    return CustomTaskDefinition.starter()


def _natural_port_key(port_name: str) -> tuple[str, int, str]:
    match = re.match(r"^([A-Za-z]+)(\d+)$", port_name.strip())
    if match:
        return (match.group(1).upper(), int(match.group(2)), port_name)
    return (port_name.upper(), 0, port_name)


def _harp_read_register(
    serial_port: Any,
    address: int,
    payload_type: int,
    *,
    timeout_s: float = 0.25,
) -> int | None:
    """Send one read-only Harp register query and decode the matching reply."""
    body = bytes([0x01, 4, int(address), 0xFF, int(payload_type)])
    request = body + bytes([sum(body) & 0xFF])
    serial_port.write(request)
    if hasattr(serial_port, "flush"):
        try:
            serial_port.flush()
        except Exception:
            pass

    deadline = time.perf_counter() + max(0.05, float(timeout_s))
    buffer = b""
    while time.perf_counter() < deadline:
        waiting = int(getattr(serial_port, "in_waiting", 0) or 0)
        chunk = serial_port.read(max(1, waiting))
        if chunk:
            buffer += chunk
            while len(buffer) >= 6:
                msg_type = buffer[0]
                if msg_type not in (0x01, 0x02, 0x03, 0x04, 0x09, 0x0A):
                    buffer = buffer[1:]
                    continue
                length = int(buffer[1])
                if length < 4 or length > 126:
                    buffer = buffer[1:]
                    continue
                total = 2 + length
                if len(buffer) < total:
                    break
                frame = buffer[:total]
                if (sum(frame[:-1]) & 0xFF) != frame[-1]:
                    buffer = buffer[1:]
                    continue
                buffer = buffer[total:]
                if int(frame[2]) != int(address):
                    continue
                if int(frame[0]) == 0x09:
                    return None
                if int(frame[0]) != 0x01:
                    continue
                raw_pt = int(frame[4])
                offset = 11 if (raw_pt & 0x10) else 5
                data = frame[offset:-1]
                base_pt = raw_pt & 0xEF
                if base_pt == 0x01 and len(data) >= 1:
                    return int(data[0])
                if base_pt == 0x02 and len(data) >= 2:
                    return int(struct.unpack("<H", data[:2])[0])
                if base_pt == 0x82 and len(data) >= 2:
                    return int(struct.unpack("<h", data[:2])[0])
                if base_pt == 0x04 and len(data) >= 4:
                    return int(struct.unpack("<I", data[:4])[0])
                return None
        else:
            time.sleep(0.005)
    return None


def probe_harp_port(
    port: str,
    *,
    description: str = "",
    usb_serial: str = "",
    timeout_s: float = 0.25,
    serial_factory: Any = None,
) -> dict[str, Any]:
    """Read-only probe of one serial port for Harp core identity registers."""
    port_name = str(port or "").strip()
    factory = serial_factory
    if factory is None:
        import serial

        factory = serial.Serial

    info: dict[str, Any] = {
        "port": port_name,
        "status": "non_harp",
        "who_am_i": None,
        "board_name": "No Harp reply",
        "firmware": "",
        "fw_major": None,
        "fw_minor": None,
        "board_serial": "",
        "usb_serial": str(usb_serial or ""),
        "description": str(description or ""),
        "p2_dio_supported": None,
        "suggested_role": "",
        "error": "",
    }
    if not port_name:
        info["status"] = "error"
        info["board_name"] = "Invalid port"
        return info

    try:
        sp = factory(port_name, baudrate=1_000_000, timeout=0.05, write_timeout=0.5)
    except Exception as exc:
        info["status"] = "busy"
        info["board_name"] = "In use / Unavailable"
        info["error"] = str(exc)
        return info

    try:
        if hasattr(sp, "reset_input_buffer"):
            try:
                sp.reset_input_buffer()
            except Exception:
                pass
        who = _harp_read_register(sp, 0, 0x02, timeout_s=timeout_s)
        if who is None:
            return info
        fw_major = _harp_read_register(sp, 6, 0x01, timeout_s=timeout_s)
        fw_minor = _harp_read_register(sp, 7, 0x01, timeout_s=timeout_s)
        serial_num = _harp_read_register(sp, 13, 0x02, timeout_s=timeout_s)
        firmware = f"{fw_major}.{fw_minor}" if fw_major is not None and fw_minor is not None else ""
        p2_dio = (
            bool((fw_major, fw_minor) >= (3, 4))
            if who == 1216 and fw_major is not None and fw_minor is not None
            else None
        )
        suggested_role = (
            "Sound Card"
            if who == 1280
            else ("Behavior" if who == 1216 else "Harp")
        )
        info.update(
            {
                "status": "connected",
                "who_am_i": who,
                "board_name": HARP_WHO_AM_I.get(who, f"Harp Device ({who})"),
                "firmware": firmware,
                "fw_major": fw_major,
                "fw_minor": fw_minor,
                "board_serial": "" if serial_num is None else str(serial_num),
                "p2_dio_supported": p2_dio,
                "suggested_role": suggested_role,
            }
        )
        return info
    finally:
        try:
            sp.close()
        except Exception:
            pass


def scan_connected_harp_boards(
    *,
    serial_factory: Any = None,
    ports_provider: Any = None,
    timeout_s: float = 0.25,
) -> list[dict[str, Any]]:
    """Enumerate available COM ports and identify any connected Harp boards."""
    provider = ports_provider
    if provider is None:
        from serial.tools import list_ports

        provider = list_ports.comports

    ports = sorted(
        list(provider()),
        key=lambda item: _natural_port_key(str(getattr(item, "device", "") or "")),
    )
    results: list[dict[str, Any]] = []
    for item in ports:
        device = str(getattr(item, "device", "") or "").strip()
        if not device:
            continue
        desc = str(getattr(item, "description", "") or "")
        usb_ser = str(getattr(item, "serial_number", "") or "")
        results.append(
            probe_harp_port(
                device,
                description=desc,
                usb_serial=usb_ser,
                timeout_s=timeout_s,
                serial_factory=serial_factory,
            )
        )
    return results


def describe_task_port_mapping(
    task: CustomTaskDefinition,
    settings: Any | None = None,
    *,
    discovered_boards: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return a full port/pin mapping table combining hardware specs and active task usage."""
    behavior_port = str(getattr(settings, "behavior_port", "") or "").strip() if settings is not None else ""
    sound_port = str(getattr(settings, "sound_port", "") or "").strip() if settings is not None else ""
    secondary_port = str(task.secondary_behavior_port or "").strip()

    board_by_port = {
        str(b.get("port", "")).strip(): b
        for b in (discovered_boards or [])
        if str(b.get("port", "")).strip()
    }
    primary_board = board_by_port.get(behavior_port)

    all_steps = task.all_steps()
    output_steps: dict[str, list[str]] = {}
    led_voltages: dict[str, list[float]] = {}
    sound_slots: set[int] = set()
    for step in all_steps:
        if step.kind in ("Reward", "TTL pulse", "Optical train"):
            output_steps.setdefault(step.output, []).append(step.name)
            if step.output in LED_OUTPUT_CHANNELS:
                led_voltages.setdefault(step.output, []).append(float(step.voltage_v))
                for trial_type in task.trial_types:
                    ov_v = (trial_type.overrides or {}).get(step.id, {}).get("voltage_v")
                    if _is_finite(ov_v):
                        led_voltages[step.output].append(float(ov_v))
        elif step.kind == "Play sound":
            sound_slots.add(int(step.sound_slot))

    cameras = getattr(settings, "cameras", ()) if settings is not None else ()
    cam_by_ch = {int(getattr(cam, "channel", -1)): cam for cam in cameras}
    save_video = bool(getattr(settings, "save_video", True)) if settings is not None else True
    piezo_enabled = bool(getattr(getattr(settings, "piezo", None), "enabled", True)) if settings is not None else True

    def _board_label(port: str, fallback: str) -> str:
        if not port:
            return fallback
        board = board_by_port.get(port)
        if board and board.get("status") == "connected":
            fw = f" FW {board['firmware']}" if board.get("firmware") else ""
            return f"{port} ({board.get('board_name', 'Harp')}{fw})"
        if secondary_port and fallback.startswith("Primary"):
            return f"{port} (Primary; 2nd: {secondary_port})"
        return f"{port} ({fallback})"

    rows: list[dict[str, Any]] = []
    for spec in HARP_PORT_SPECIFICATIONS:
        port_key = spec["port"]
        assigned_board = _board_label(behavior_port, "Primary Behavior")
        if secondary_port and port_key in ("DO0", "DO1", "P0", "P1", "DO2", "DO3", "P2 DO", "P2 DIO", "LED0", "LED1", "ADC0"):
            assigned_board = (
                f"{behavior_port or '(unset)'} (Primary) · {secondary_port} (Secondary)"
            )
        task_usage = "Unused in this task"
        status = "Unused"

        if port_key in ("DO0", "DO1"):
            ch = 0 if port_key == "DO0" else 1
            cam = cam_by_ch.get(ch)
            if cam is not None and getattr(cam, "enabled", False):
                mode_label = "Save Video" if save_video else "Preview Only"
                task_usage = f"Camera {ch + 1} trigger @ {int(cam.frame_rate_hz)} Hz ({mode_label})"
                status = "Active"
            elif cam is not None:
                task_usage = f"Camera {ch + 1} disabled"
        elif port_key == "P0":
            used = output_steps.get("P0", [])
            if used:
                mirror = (
                    " + DO3 mirror"
                    if task.do3_enabled and task.do3_mode == DO3_MODE_MIRROR_REWARD
                    else ""
                )
                task_usage = f"Steps: {', '.join(dict.fromkeys(used))}{mirror}"
                status = "Active"
            else:
                task_usage = "Manual reward button only"
                status = "Standby"
        elif port_key in ("P1", "DO2", "P2 DO"):
            used = output_steps.get(port_key, [])
            if used:
                task_usage = f"Steps: {', '.join(dict.fromkeys(used))}"
                status = "Active"
        elif port_key in LED_OUTPUT_CHANNELS:
            used = output_steps.get(port_key, [])
            if used:
                vs = led_voltages.get(port_key) or [5.0]
                lo_v, hi_v = min(vs), max(vs)
                lo_ma, hi_ma = led_voltage_to_current_ma(lo_v), led_voltage_to_current_ma(hi_v)
                v_label = f"{lo_v:.2f} V ({lo_ma} mA)" if abs(hi_v - lo_v) < 1e-6 else f"{lo_v:.2f}–{hi_v:.2f} V ({lo_ma}–{hi_ma} mA)"
                task_usage = f"Steps: {', '.join(dict.fromkeys(used))} · {v_label}"
                status = "Active"
        elif port_key == "P2 DIO":
            used = output_steps.get("P2 DIO", [])
            fw_warn = (
                primary_board is not None
                and primary_board.get("status") == "connected"
                and primary_board.get("who_am_i") == 1216
                and primary_board.get("p2_dio_supported") is False
            )
            fw_str = str(primary_board.get("firmware", "")) if primary_board else ""
            if used and fw_warn:
                task_usage = (
                    f"Steps: {', '.join(dict.fromkeys(used))} "
                    f"(Requires Behavior FW >= 3.4; detected FW {fw_str})"
                )
                status = "Firmware Warning"
            elif used:
                task_usage = f"Steps: {', '.join(dict.fromkeys(used))}"
                status = "Active"
            elif fw_warn:
                task_usage = f"Unused (Board FW {fw_str} requires >= 3.4 for P2 DIO)"
                status = "Standby"
        elif port_key == "DO3":
            direct = output_steps.get("DO3", [])
            if direct:
                task_usage = f"Direct steps: {', '.join(dict.fromkeys(direct))}"
                status = "Active"
            elif task.do3_enabled and task.do3_mode == DO3_MODE_MARKERS:
                task_usage = (
                    f"Periodic markers ({task.do3_pulse_width_ms} ms every {task.do3_interval_s:g} s)"
                )
                status = "Active"
            elif task.do3_enabled and task.do3_mode == DO3_MODE_MIRROR_REWARD:
                task_usage = "Mirrors P0 / DO2 reward edges"
                status = "Active"
            elif task.do3_enabled and task.do3_mode == DO3_MODE_MIRROR_SOUND:
                task_usage = "Mirrors Sound Card Play edges"
                status = "Active"
            else:
                task_usage = "Disabled / step-only"
        elif port_key == "ADC0":
            if task.requires_piezo:
                task_usage = (
                    f"Active (Lick detection / prolongation, threshold {task.lick_threshold_v:g} V)"
                )
                status = "Active"
            elif piezo_enabled:
                task_usage = "Continuous recording (1 kHz passive stream)"
                status = "Standby"
            else:
                task_usage = "Piezo disabled in settings"
        elif port_key == "Sound Card":
            assigned_board = _board_label(sound_port, "Sound Card")
            if sound_slots:
                slot_list = ", ".join(str(s) for s in sorted(sound_slots))
                task_usage = f"Active (slots used: {slot_list})"
                status = "Active"
            else:
                task_usage = "Unused in this task"

        is_registered = port_key in set(task.registered_ports or ())
        if not is_registered and status in ("Unused", "Standby"):
            status = "Not Registered"
            task_usage = "Not registered (click port card in Step 1 to enable)"
        rows.append(
            {
                **spec,
                "registered": is_registered,
                "assigned_board": assigned_board,
                "task_usage": task_usage,
                "status": status,
            }
        )
    return rows


def scaffold_task_from_registered_ports(
    task: CustomTaskDefinition,
) -> CustomTaskDefinition:
    """Build a starter protocol tailored to the task's currently registered ports."""
    ports = set(task.registered_ports or ())
    has_piezo = "ADC0" in ports
    has_sound = "Sound Card" in ports

    steps: list[TaskStep] = [
        TaskStep(
            id="iti",
            name="ITI",
            kind="Wait",
            duration_ms=1000.0,
            maximum_ms=2000.0,
            randomize=True,
            prolong_on_lick=has_piezo,
            prolong_min_ms=2000.0,
            prolong_max_ms=4000.0,
            prolong_window_ms=2000.0,
        )
    ]
    if has_sound:
        steps.append(
            TaskStep(
                id="cue",
                name="Play cue",
                kind="Play sound",
                duration_ms=100.0,
                sound_slot=2,
                sound_id="cue",
            )
        )

    output_steps: list[TaskStep] = []
    if "P0" in ports or "DO2" in ports:
        reward_ch = "P0" if "P0" in ports else "DO2"
        output_steps.append(
            TaskStep(
                id="reward",
                name=f"Deliver {reward_ch} reward",
                kind="Reward",
                duration_ms=40.0,
                output=reward_ch,
            )
        )
    if "DO2" in ports and "P0" in ports:
        output_steps.append(
            TaskStep(
                id="do2_infuse",
                name="DO2 infusion pulse",
                kind="TTL pulse",
                duration_ms=500.0,
                output="DO2",
            )
        )
    if "P1" in ports:
        output_steps.append(
            TaskStep(
                id="p1_stim",
                name="P1 TTL stimulus",
                kind="TTL pulse",
                duration_ms=100.0,
                output="P1",
            )
        )
    if "P2 DO" in ports or "P2 DIO" in ports:
        opt_ch = "P2 DO" if "P2 DO" in ports else "P2 DIO"
        output_steps.append(
            TaskStep(
                id="optical",
                name=f"{opt_ch} pulse train",
                kind="Optical train",
                duration_ms=5.0,
                interval_ms=50.0,
                pulse_count=10,
                output=opt_ch,
            )
        )
    if "P2 DO" in ports and "P2 DIO" in ports:
        output_steps.append(
            TaskStep(
                id="optical_dio",
                name="P2 DIO pulse train",
                kind="Optical train",
                duration_ms=5.0,
                interval_ms=50.0,
                pulse_count=10,
                output="P2 DIO",
            )
        )
    for idx, led_ch in enumerate(("LED0", "LED1")):
        if led_ch in ports:
            output_steps.append(
                TaskStep(
                    id=f"laser_{idx}",
                    name=f"{led_ch} laser pulse train",
                    kind="Optical train",
                    duration_ms=5.0,
                    interval_ms=50.0,
                    pulse_count=10,
                    voltage_v=5.0,
                    output=led_ch,
                )
            )

    if has_piezo:
        steps.append(
            TaskStep(
                id="response",
                name="Response window",
                kind="Await response",
                duration_ms=1500.0,
            )
        )
        if output_steps:
            first_out = output_steps[0]
            steps.append(
                TaskStep(
                    id="choice",
                    name="Lick detected?",
                    kind="Branch",
                    true_target=first_out.id,
                    false_target="end_trial",
                )
            )
            steps.extend(output_steps)
    else:
        steps.extend(output_steps)

    steps.append(TaskStep(id="end_trial", name="Trial end marker", kind="Marker"))
    has_do3 = "DO3" in ports
    return dataclasses.replace(
        task,
        do3_enabled=has_do3,
        do3_mode=DO3_MODE_MARKERS if has_do3 else DO3_MODE_STEP_ONLY,
        steps=tuple(steps),
        trial_types=(),
    )


class CustomTaskRunner:
    """Execute a CustomTaskDefinition on TwoCamera's Harp/Sound/Piezo hardware."""

    def __init__(
        self,
        settings,
        harp,
        sound,
        session,
        *,
        t0: float,
        on_tail,
        on_error,
        uniform=None,
    ) -> None:
        from .behavior.performance import RollingPerformance
        from .behavior.runner import PiezoDetector

        task = settings.active_custom_task
        if task is None:
            raise ValueError("No active custom task is selected.")
        self.settings = settings
        self.task = task
        self.harp = harp
        self.sound = sound
        self.session = session
        self._t0 = t0
        self._on_tail = on_tail
        self._on_error = on_error
        self._uniform = uniform
        self._cancel = threading.Event()
        self._finish = threading.Event()
        self._closed = threading.Event()
        self._lock = threading.RLock()
        self._reward_lock = threading.Lock()
        self._manual_thread: threading.Thread | None = None
        self._thread: threading.Thread | None = None
        self._watchdog: threading.Thread | None = None
        self._origin: float | None = None
        self._ready = False
        self._failed = False
        self._states: deque[dict[str, Any]] = deque(maxlen=1500)
        self._trial_bounds: OrderedDict[int, dict[str, float | None]] = OrderedDict()
        self._display_end: float | None = None
        self._counts: Counter[str] = Counter()
        self._performance = RollingPerformance(
            window_size=20,
            minimum_total_trials=1 if task.trials < 50 else 50,
        )
        self._files: list[Any] = []
        self._file_lock = threading.Lock()
        self._stats: dict[str, Any] = {
            "program": settings.program,
            "program_label": settings.program_label,
            "task_name": task.name,
            "state": "waiting",
            "current_trial": 0,
            "total_trials": task.trials,
            "completed_trials": 0,
            "aborted_trials": 0,
            "rewarded_hits": 0,
            "rewards": 0,
            "manual_rewards": 0,
            "current_step": "",
            "error": "",
            "requested": task.as_dict(),
        }
        self.detector = PiezoDetector(task.lick_debounce_ms)
        if settings.piezo.enabled:
            self.harp.on_piezo_sample = self.detector.sample

        from .trials import TRIAL_COLUMNS

        try:
            self.session.custom_task_path().write_text(
                json.dumps(task.as_dict(), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            self._trials_writer = self._open_csv(self.session.trials_path(), TRIAL_COLUMNS)
            self._events_writer = self._open_csv(
                self.session.task_events_path(), TASK_EVENT_COLUMNS
            )
            self._states_writer = self._open_csv(
                self.session.folder / "StateTransitions.csv",
                ["trial", "state_id", "elapsed_time_s", "harp_elapsed_s"],
            )
        except Exception:
            self._close_files()
            raise

    def _open_csv(self, path: pathlib.Path, columns: list[str]):
        fh = path.open("w", newline="", encoding="utf-8")
        self._files.append(fh)
        writer = csv.writer(fh)
        writer.writerow(columns)
        fh.flush()
        return writer, fh

    def _write_csv(self, target, row: list[Any]) -> None:
        with self._file_lock:
            target[0].writerow(row)
            target[1].flush()

    def _close_files(self) -> None:
        failure = None
        for fh in self._files:
            try:
                fh.close()
            except Exception as exc:
                failure = failure or exc
        self._files.clear()
        if failure is not None:
            raise failure

    @property
    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            return {
                **self._stats,
                "states": list(self._states),
                "counts": dict(self._counts),
                "trial_bounds": {n: dict(b) for n, b in self._trial_bounds.items()},
                "elapsed_s": (
                    self._display_end
                    if self._display_end is not None
                    else time.perf_counter() - self._t0
                ),
                "finish_requested": self._finish.is_set(),
                "manual_busy": (
                    self._manual_thread is not None and self._manual_thread.is_alive()
                ),
                "performance": [dataclasses.asdict(p) for p in self._performance.points[-2000:]],
            }

    def _update(self, **values: Any) -> None:
        with self._lock:
            self._stats.update(values)

    def _log_state(
        self,
        trial: int,
        state: str,
        elapsed: float | None = None,
        harp_elapsed_s: float | None = None,
    ) -> None:
        t = (time.perf_counter() - self._t0) if elapsed is None else elapsed
        if harp_elapsed_s is None:
            harp_elapsed_s = self.detector.latest
        self._write_csv(
            self._states_writer,
            [
                trial,
                state,
                f"{t:.6f}",
                "" if harp_elapsed_s is None else f"{harp_elapsed_s:.6f}",
            ],
        )
        with self._lock:
            self._states.append({"trial": trial, "state": state, "t": t})
            if trial > 0 and state not in ("Lick", "ManualReward"):
                self._stats["state"] = state

    def _log_event(
        self,
        trial: int,
        trial_type: str,
        step_id: str,
        step_name: str,
        event_kind: str,
        detail: Any = "",
        value: Any = "",
    ) -> None:
        t = time.perf_counter() - self._t0
        harp_elapsed = self.detector.latest
        self._write_csv(
            self._events_writer,
            [
                trial,
                trial_type,
                step_id,
                step_name,
                event_kind,
                f"{t:.6f}",
                "" if harp_elapsed is None else f"{harp_elapsed:.6f}",
                detail,
                value,
            ],
        )

    def _health_error(self) -> str:
        diag = self.harp.diagnostics
        error = diag.get("reader_error") or (
            diag.get("piezo", {}).get("error") if self.settings.piezo.enabled else ""
        )
        if not error and self.sound is not None:
            error = self.sound.diagnostics.get("error", "")
        if error:
            return str(error)
        if self.task.requires_piezo:
            now = time.perf_counter()
            if self._ready and now - self.detector.received_perf > 1.0:
                return "Piezo stream stalled for one second"
            if not self._ready and self._origin is not None and now - self._origin > 2.0:
                return "No Piezo sample within two seconds of camera startup"
        return ""

    def check(self) -> None:
        if self._cancel.is_set():
            raise InterruptedError("Task cancelled")
        error = self._health_error()
        if error:
            raise IOError(error)

    def wait(self, duration_s: float) -> None:
        deadline = time.perf_counter() + max(0.0, duration_s)
        while time.perf_counter() < deadline:
            self.check()
            self._cancel.wait(min(0.01, max(0.0, deadline - time.perf_counter())))
        self.check()

    def start(self, *, origin: float) -> None:
        self._origin = origin
        self._watchdog = threading.Thread(
            target=self._monitor, name="custom-task-watchdog", daemon=True
        )
        self._thread = threading.Thread(
            target=self._run, name="custom-task-runner", daemon=True
        )
        self._watchdog.start()
        self._thread.start()

    def _monitor(self) -> None:
        while not self._closed.wait(0.02):
            if self._cancel.is_set():
                return
            try:
                error = self._health_error()
            except Exception as exc:
                error = str(exc)
            if error:
                self._fail(error)
                return

    def _fail(self, message: str) -> None:
        with self._lock:
            if self._failed:
                return
            self._failed = True
            self._stats.update(state="error", error=message)
        self.request_stop()
        self._on_error(message)

    def request_stop(self) -> None:
        self._cancel.set()
        self.harp.request_syringe_stop()
        with self.detector.condition:
            self.detector.condition.notify_all()

    def request_finish_trial(self) -> None:
        self._finish.set()

    def _default_manual_reward_s(self) -> float:
        for step in self.task.all_steps():
            if step.kind == "Reward" and step.output == "P0":
                return max(0.001, step.duration_ms / 1000.0)
        return 0.04

    def _deliver_pulse(
        self,
        output_name: str,
        duration_s: float,
        *,
        is_reward: bool,
        voltage_v: float = 5.0,
    ) -> dict[str, Any]:
        channel = CHANNEL_NAME_TO_ID[output_name]
        if output_name in LED_OUTPUT_CHANNELS:
            self.harp.set_led_voltage(str(channel), float(voltage_v))
        mirror_do3 = bool(
            is_reward
            and self.task.do3_enabled
            and self.task.do3_mode == DO3_MODE_MIRROR_REWARD
            and channel in (0, 2)
        )
        if channel == 0:
            while not self._reward_lock.acquire(timeout=0.02):
                self.check()
            try:
                self.check()
                result = self.harp.custom_pulse(
                    channel, duration_s, mirror_do3=mirror_do3
                )
            finally:
                self._reward_lock.release()
        else:
            self.check()
            result = self.harp.custom_pulse(
                channel, duration_s, mirror_do3=mirror_do3
            )
        if not result.get("completed", False):
            raise InterruptedError(f"{output_name} pulse cancelled")
        self.check()
        return result

    def manual_reward(self) -> bool:
        with self._lock:
            if (
                not self._ready
                or self._cancel.is_set()
                or self._closed.is_set()
                or self._finish.is_set()
                or self._stats["state"] in ("post_trial", "completed", "cancelled", "error")
                or (self._manual_thread is not None and self._manual_thread.is_alive())
            ):
                return False

            def reward() -> None:
                try:
                    width_s = self._default_manual_reward_s()
                    self._deliver_pulse("P0", width_s, is_reward=True)
                    self._log_state(0, "ManualReward")
                    self._log_event(
                        0,
                        "Manual",
                        "manual_reward",
                        "Manual reward",
                        "ManualReward",
                        "P0",
                        round(width_s * 1000.0, 3),
                    )
                    with self._lock:
                        self._stats["manual_rewards"] += 1
                except InterruptedError:
                    pass
                except Exception as exc:
                    self._fail(str(exc))

            self._manual_thread = threading.Thread(
                target=reward, name="custom-manual-reward", daemon=True
            )
            self._manual_thread.start()
            return True

    def _select_condition(
        self,
        trial_index: int,
        rng: random.Random,
        schedule: list[TaskTrialType],
    ) -> TaskTrialType | None:
        types = list(self.task.trial_types)
        if not types:
            return None
        if self.task.trial_order == "Weighted random":
            return rng.choices(types, weights=[t.weight for t in types])[0]
        if self.task.trial_order == "Fixed":
            return types[(trial_index - 1) % len(types)]
        if not schedule:
            schedule.extend(types)
            rng.shuffle(schedule)
        return schedule.pop(0)

    def _resolve_steps(self, condition: TaskTrialType | None) -> list[TaskStep]:
        base = condition.steps if (condition is not None and condition.steps) else self.task.steps
        steps = [copy.deepcopy(s) for s in base]
        if condition is not None and condition.overrides:
            for idx, step in enumerate(steps):
                overrides = condition.overrides.get(step.id)
                if overrides:
                    step_dict = step.as_dict()
                    step_dict.update(overrides)
                    if "frequency_hz" in overrides or "duty_cycle_pct" in overrides:
                        freq = max(1e-6, float(overrides.get("frequency_hz", step.frequency_hz)))
                        duty = min(99.9, max(0.1, float(overrides.get("duty_cycle_pct", step.duty_cycle_pct))))
                        if "frequency_hz" in overrides and "interval_ms" not in overrides:
                            step_dict["interval_ms"] = max(4.0, round(1000.0 / freq, 3))
                        interval_ms = float(step_dict["interval_ms"])
                        if "duration_ms" not in overrides:
                            max_w = max(2.0, interval_ms - 2.0)
                            step_dict["duration_ms"] = min(max_w, max(2.0, round(interval_ms * (duty / 100.0), 3)))
                        step_dict.pop("frequency_hz", None)
                        step_dict.pop("duty_cycle_pct", None)
                    steps[idx] = TaskStep.from_dict(step_dict)
        return steps

    def _run(self) -> None:
        from .trials import play_sound_with_optional_do3

        actual_seed = (
            random.SystemRandom().randint(0, 2_147_483_647)
            if self.task.randomize_seed
            else self.task.seed
        )
        rng = random.Random(actual_seed)
        self._update(actual_seed=actual_seed)
        schedule: list[TaskTrialType] = []
        trial_start: float | None = None
        trial = 0
        try:
            self._log_event(
                0,
                "Session",
                "",
                "",
                "SessionSeed",
                str(actual_seed),
                "random" if self.task.randomize_seed else "fixed",
            )
            if self.task.requires_piezo:
                while self.detector.received_perf < (self._origin or 0.0):
                    self.wait(0.01)
            self._ready = True
            if self.task.initial_delay_s > 0:
                self._update(state="initial_delay", current_step="Initial delay")
                self.wait(self.task.initial_delay_s)

            preceding_iti = 0.0
            for trial in range(1, self.task.trials + 1):
                if self._finish.is_set():
                    break
                self.check()
                condition = self._select_condition(trial, rng, schedule)
                cond_name = condition.name if condition else "Default"
                role = condition.role if condition is not None else "custom"
                steps = self._resolve_steps(condition)

                positions = {s.id: idx for idx, s in enumerate(steps)}
                self._update(current_trial=trial, state="active")
                trial_start = time.perf_counter()
                with self._lock:
                    self._trial_bounds[trial] = {
                        "start": trial_start - self._t0,
                        "end": None,
                    }
                    if len(self._trial_bounds) > self._states.maxlen:
                        self._trial_bounds.popitem(last=False)
                self._log_state(trial, "ITI", trial_start - self._t0)
                self._log_event(trial, cond_name, "", "", "TrialStarted", cond_name, role)

                response = False
                rewarded = False
                awaiting = False
                stimulus_logged = False
                last_outcome = ""
                repeat_counts: dict[str, int] = {}
                index = 0
                operations = 0
                trial_iti_s = 0.0

                while index < len(steps):
                    self.check()
                    operations += 1
                    if operations > 100_000:
                        raise RuntimeError("Trial exceeded its bounded execution limit.")
                    step = steps[index]
                    if step.randomize:
                        duration_ms = (
                            self._uniform(step.duration_ms, step.maximum_ms)
                            if self._uniform is not None
                            else rng.uniform(step.duration_ms, step.maximum_ms)
                        )
                    else:
                        duration_ms = step.duration_ms
                    self._update(current_step=step.name)
                    self._log_event(
                        trial,
                        cond_name,
                        step.id,
                        step.name,
                        "StepStarted",
                        step.kind,
                        round(duration_ms, 3),
                    )

                    if step.kind == "Wait":
                        lower = f"{step.name} {step.id}".casefold()
                        is_iti = "iti" in lower
                        is_penalty = "penalty" in lower or "timeout" in lower
                        state_label = "Penalty" if (is_penalty and not is_iti) else "ITI"
                        self._log_state(trial, state_label)
                        if step.prolong_on_lick and self.settings.piezo.enabled:
                            wait_start = time.perf_counter()
                            target_s = max(0.0, float(duration_ms)) / 1000.0
                            prolong_win_s = max(0.0, float(step.prolong_window_ms)) / 1000.0
                            while True:
                                self.check()
                                remaining = target_s - (time.perf_counter() - wait_start)
                                if remaining <= 0:
                                    break
                                stamp = self.detector.wait(
                                    self.task.lick_threshold_v,
                                    remaining,
                                    self.check,
                                )
                                if stamp is not None:
                                    self._log_state(trial, "Lick", stamp, stamp)
                                    actual_remaining = target_s - (time.perf_counter() - wait_start)
                                    if step.prolong_window_ms <= 0 or actual_remaining < prolong_win_s:
                                        ext_ms = (
                                            self._uniform(step.prolong_min_ms, step.prolong_max_ms)
                                            if self._uniform is not None
                                            else rng.uniform(step.prolong_min_ms, step.prolong_max_ms)
                                        )
                                        target_s += max(0.0, float(ext_ms)) / 1000.0
                                        self._log_event(
                                            trial,
                                            cond_name,
                                            step.id,
                                            step.name,
                                            "WaitProlonged",
                                            "lick",
                                            round(float(ext_ms), 3),
                                        )
                            if is_iti:
                                trial_iti_s += time.perf_counter() - wait_start
                        else:
                            if is_iti:
                                trial_iti_s += duration_ms / 1000.0
                            self.wait(duration_ms / 1000.0)

                    elif step.kind == "Play sound":
                        if self.sound is None:
                            raise RuntimeError("Sound Card is not open.")
                        if not stimulus_logged:
                            stim_state = {
                                "go": "Go",
                                "nogo": "NoGo",
                                "catch": "CatchTrial",
                            }.get(role, "Tone")
                            stimulus_logged = True
                        else:
                            stim_state = "Tone"
                        self._log_state(trial, stim_state)
                        slot = int(step.sound_slot)
                        self._log_event(
                            trial,
                            cond_name,
                            step.id,
                            step.name,
                            "SoundCommand",
                            f"slot_{slot}",
                            round(duration_ms, 3),
                        )
                        mirror_do3 = bool(
                            self.task.do3_enabled
                            and self.task.do3_mode == DO3_MODE_MIRROR_SOUND
                        )
                        result = play_sound_with_optional_do3(
                            self.sound,
                            self.harp,
                            sound_id=slot,
                            duration_s=duration_ms / 1000.0,
                            cancel=self._cancel,
                            mirror_do3=mirror_do3,
                            record_do3=True,
                        )
                        if not result.get("completed", False):
                            raise InterruptedError("Sound playback cancelled")
                        with self._lock:
                            self._counts[f"Sound {slot}"] += 1

                    elif step.kind == "Await response":
                        awaiting = True
                        resp_state = {
                            "go": "Go",
                            "nogo": "NoGo",
                            "catch": "CatchTrial",
                        }.get(role, "Go")
                        self._log_state(trial, resp_state)
                        stamp = self.detector.wait(
                            self.task.lick_threshold_v,
                            duration_ms / 1000.0,
                            self.check,
                        )
                        response = stamp is not None
                        if role == "nogo":
                            last_outcome = "FalseAlarm" if response else "CorrectRejection"
                        elif role == "catch":
                            last_outcome = "CatchHit" if response else "CatchMiss"
                        else:
                            last_outcome = "Hit" if response else "Miss"

                        if response:
                            self._log_state(trial, "Lick", stamp, stamp)
                            self._log_state(trial, last_outcome)
                            self._log_event(
                                trial,
                                cond_name,
                                step.id,
                                step.name,
                                "ResponseHit",
                                last_outcome,
                                f"{stamp:.6f}",
                            )
                        else:
                            self._log_state(trial, last_outcome)
                            self._log_event(
                                trial,
                                cond_name,
                                step.id,
                                step.name,
                                "ResponseTimeout",
                                last_outcome,
                            )

                    elif step.kind == "Branch":
                        target_id = step.true_target if response else step.false_target
                        index = positions[target_id]
                        continue

                    elif step.kind in ("Reward", "TTL pulse"):
                        is_reward = step.kind == "Reward"
                        if is_reward and self.task.one_reward_per_trial and rewarded:
                            self._log_event(
                                trial,
                                cond_name,
                                step.id,
                                step.name,
                                "RewardSuppressed",
                                "One reward per trial",
                            )
                        else:
                            self._log_event(
                                trial,
                                cond_name,
                                step.id,
                                step.name,
                                "RewardCommand" if is_reward else "TtlCommand",
                                step.output,
                                round(duration_ms, 3),
                            )
                            if step.delay_ms > 0:
                                self.wait(float(step.delay_ms) / 1000.0)
                            if (
                                not is_reward
                                and int(step.pulse_count) > 1
                                and step.output in OPTICAL_OUTPUT_CHANNELS
                            ):
                                channel = CHANNEL_NAME_TO_ID[step.output]
                                train_kwargs = (
                                    {"voltage_v": float(step.voltage_v)}
                                    if step.output in LED_OUTPUT_CHANNELS
                                    else {}
                                )
                                result = self.harp.custom_optical_train(
                                    channel,
                                    trial_index=trial,
                                    scheduled_start=time.perf_counter(),
                                    width_ms=duration_ms,
                                    interval_s=float(step.interval_ms) / 1000.0,
                                    pulse_count=int(step.pulse_count),
                                    **train_kwargs,
                                )
                                if not result.get("completed", False):
                                    raise InterruptedError(f"{step.output} pulse train cancelled")
                            elif not is_reward and int(step.pulse_count) > 1:
                                gap_s = max(
                                    0.002,
                                    (float(step.interval_ms) - duration_ms) / 1000.0,
                                )
                                for pulse_idx in range(int(step.pulse_count)):
                                    self._deliver_pulse(
                                        step.output,
                                        duration_ms / 1000.0,
                                        is_reward=False,
                                        voltage_v=float(step.voltage_v),
                                    )
                                    if pulse_idx + 1 < int(step.pulse_count):
                                        self.wait(gap_s)
                            else:
                                self._deliver_pulse(
                                    step.output,
                                    duration_ms / 1000.0,
                                    is_reward=is_reward,
                                    voltage_v=float(step.voltage_v),
                                )
                            if is_reward:
                                rewarded = True
                                with self._lock:
                                    self._stats["rewards"] += 1
                                    if awaiting and response:
                                        self._stats["rewarded_hits"] += 1

                    elif step.kind == "Optical train":
                        channel = CHANNEL_NAME_TO_ID[step.output]
                        v_tag = f"@{float(step.voltage_v):.2f}V" if step.output in LED_OUTPUT_CHANNELS else ""
                        self._log_event(
                            trial,
                            cond_name,
                            step.id,
                            step.name,
                            "OpticalTrainCommand",
                            step.output,
                            f"{int(step.pulse_count)}x{duration_ms:g}ms@{step.interval_ms:g}ms{v_tag}",
                        )
                        if step.delay_ms > 0:
                            self.wait(float(step.delay_ms) / 1000.0)
                        train_kwargs = (
                            {"voltage_v": float(step.voltage_v)}
                            if step.output in LED_OUTPUT_CHANNELS
                            else {}
                        )
                        result = self.harp.custom_optical_train(
                            channel,
                            trial_index=trial,
                            scheduled_start=time.perf_counter(),
                            width_ms=duration_ms,
                            interval_s=step.interval_ms / 1000.0,
                            pulse_count=int(step.pulse_count),
                            **train_kwargs,
                        )
                        if not result.get("completed", False):
                            raise InterruptedError("Optical train cancelled")

                    elif step.kind == "Marker":
                        self._log_event(
                            trial,
                            cond_name,
                            step.id,
                            step.name,
                            "Marker",
                            step.name,
                        )

                    elif step.kind == "Repeat":
                        count = repeat_counts.get(step.id, 1)
                        if count < step.repeat_count:
                            repeat_counts[step.id] = count + 1
                            index = positions[step.repeat_target]
                            continue
                        repeat_counts.pop(step.id, None)

                    index += 1

                trial_end = time.perf_counter()
                self._write_csv(
                    self._trials_writer,
                    [
                        f"{trial_start - self._t0:.6f}",
                        f"{trial_end - self._t0:.6f}",
                        f"{preceding_iti:.6f}",
                        "completed",
                    ],
                )
                self._log_event(
                    trial,
                    cond_name,
                    "",
                    "",
                    "TrialCompleted",
                    last_outcome.lower() if awaiting and last_outcome else "done",
                    int(rewarded),
                )
                preceding_iti = trial_iti_s
                trial_start = None
                with self._lock:
                    self._trial_bounds[trial]["end"] = trial_end - self._t0
                    self._stats["completed_trials"] += 1
                    if awaiting and last_outcome:
                        self._counts[last_outcome] += 1
                        if role in ("go", "nogo", "catch"):
                            self._performance.add_response(
                                trial=trial,
                                trial_type="NoGo" if role == "nogo" else "Go",
                                outcome=last_outcome,
                                is_catch=(role == "catch"),
                            )
                    elif not self.task.uses_sound:
                        self._counts["Completed"] += 1

            with self._lock:
                self._stats["state"] = "post_trial"
                self._stats["current_step"] = "Post-trial recording"
            if self._manual_thread is not None:
                self._manual_thread.join()
            self.check()
            tail_start = time.perf_counter()
            self._log_state(0, "PostSessionCapture", tail_start - self._t0)
            self._on_tail(tail_start + self.task.post_trial_s)
        except Exception as exc:
            if trial_start is not None:
                try:
                    status = (
                        "error"
                        if self._failed or not isinstance(exc, InterruptedError)
                        else "aborted"
                    )
                    self._write_csv(
                        self._trials_writer,
                        [
                            f"{trial_start - self._t0:.6f}",
                            f"{time.perf_counter() - self._t0:.6f}",
                            "",
                            status,
                        ],
                    )
                except Exception as log_exc:
                    exc = log_exc
                with self._lock:
                    if trial in self._trial_bounds:
                        self._trial_bounds[trial]["end"] = time.perf_counter() - self._t0
                    self._stats["aborted_trials"] += 1
            if not isinstance(exc, InterruptedError):
                self._fail(str(exc))
            elif not self._failed:
                self._update(state="cancelled")

    def close(self) -> None:
        from .behavior.performance import write_performance_csv

        self._closed.set()
        self.request_stop()
        for thread in (self._thread, self._manual_thread, self._watchdog):
            if thread is not None and thread is not threading.current_thread():
                thread.join()
        self.harp.on_piezo_sample = None
        with self._lock:
            self._display_end = time.perf_counter() - self._t0
            points = list(self._performance.points)
        try:
            if points:
                write_performance_csv(
                    self.session.folder / "performance_metrics.csv",
                    points,
                )
            if self.sound is not None:
                self.sound.stop()
        finally:
            self._close_files()
        if self._stats["state"] == "post_trial":
            self._update(state="completed")
