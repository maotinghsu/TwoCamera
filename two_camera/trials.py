"""Qt-independent paired-trial coordination using the shared recording clock."""

from __future__ import annotations

import csv
import dataclasses
import random
import threading
import time
from typing import Any

from .outputs import PulseOutput
from .runtime_tuning import collect_gc_iti
from .settings import (
    B2_PWM_CHANNELS,
    B2_PWM_LABELS,
    ITI_MODE_ONSET_TO_ONSET,
    OPTICAL_CHANNELS,
    P2_DIO,
    P2_DO,
    PROGRAM_OPTICAL,
    PROGRAM_P1,
    PROGRAM_RANDOM_REWARD,
    PROGRAM_SOUND,
    SOUND_ORDER_ALTERNATING,
    SOUND_ORDER_CONTROL_FIRST,
    SOUND_ORDER_INFUSION_FIRST,
    RecorderSettings,
)

TRIAL_COLUMNS = ["start_host_elapsed_s", "end_host_elapsed_s", "preceding_iti_s", "status"]
SOUND_TRIAL_COLUMNS = [
    "sound_id",
    "start_host_elapsed_s",
    "end_host_elapsed_s",
    "sound_start_host_elapsed_s",
    "sound_stop_host_elapsed_s",
    "preceding_iti_s",
    "status",
]


def build_sound_trial_schedule(settings: RecorderSettings, *, shuffle=None) -> list[bool]:
    """Return True for infusion-paired sound trials and False for control sound trials."""
    paired_count = max(0, int(settings.sound_trials.total_trials))
    if not settings.control_sound_enabled:
        return [True] * paired_count
    control_count = max(0, int(settings.control_sound_trials))
    order = settings.sound_trial_order
    if order == SOUND_ORDER_ALTERNATING:
        common = min(paired_count, control_count)
        schedule: list[bool] = []
        for _ in range(common):
            schedule.extend((True, False))
        if paired_count > common:
            schedule.extend([True] * (paired_count - common))
        elif control_count > common:
            schedule.extend([False] * (control_count - common))
        return schedule
    if order == SOUND_ORDER_CONTROL_FIRST:
        return [False] * control_count + [True] * paired_count
    if order == SOUND_ORDER_INFUSION_FIRST:
        return [True] * paired_count + [False] * control_count
    schedule = [True] * paired_count + [False] * control_count
    (shuffle or random.Random().shuffle)(schedule)
    return schedule


def play_sound_with_optional_do3(
    sound,
    harp,
    *,
    sound_id: int,
    duration_s: float,
    cancel: threading.Event,
    mirror_do3: bool,
    record_do3: bool = True,
) -> dict[str, Any]:
    """Play a stored Sound Card clip and optionally mirror its window on Harp DO3."""
    if not mirror_do3 or harp is None:
        return sound.play(sound_id, duration_s, cancel)
    do3_rising: float | None = None
    do3_falling: float | None = None

    def on_started() -> None:
        nonlocal do3_rising
        try:
            do3_rising = harp.set_do3_sound_ttl(True, stop_event=cancel)
        except Exception as exc:
            harp.record_do3_sound_error(exc)
            raise

    def on_stopped(completed: bool) -> None:
        nonlocal do3_falling
        failure: Exception | None = None
        if do3_rising is not None or getattr(harp, "_do3_prepared", False):
            try:
                do3_falling = harp.set_do3_sound_ttl(False)
            except Exception as exc:
                failure = exc
                harp.record_do3_sound_error(exc)
        try:
            harp.finish_do3_sound_ttl(
                do3_rising,
                do3_falling,
                completed=completed and failure is None,
                record_pulses=record_do3,
            )
        except Exception as exc:
            failure = failure or exc
            harp.record_do3_sound_error(exc)
        if failure is not None:
            raise failure

    result = sound.play(
        sound_id,
        duration_s,
        cancel,
        on_started=on_started,
        on_stopped=on_stopped,
    )
    sound_edges = result.get("sound_edges") or result.get("edges") or (None, None)
    edges = result.get("edges")
    if edges is not None and do3_rising is not None and do3_falling is not None:
        edges = (min(edges[0], do3_rising), max(edges[1], do3_falling))
    return {
        **result,
        "edges": edges,
        "sound_edges": sound_edges,
        "do3_edges": (do3_rising, do3_falling) if do3_rising is not None else None,
    }


class TrialCoordinator:
    def __init__(self, settings: RecorderSettings, harp, sound=None, *,
                 secondary_harp=None, on_tail, on_error, uniform=None, shuffle=None):
        self.settings = settings
        self.profile = settings.trial_settings
        self.harp = harp
        self.secondary_harp = secondary_harp
        self.sound = sound
        self._on_tail = on_tail
        self._on_error = on_error
        self._uniform = uniform or random.Random().uniform
        self._shuffle = shuffle or random.Random().shuffle
        self._schedule = (
            build_sound_trial_schedule(settings, shuffle=self._shuffle)
            if settings.program == PROGRAM_SOUND
            else [True] * self.profile.total_trials
        )
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self._file = self._writer = None
        self._t0 = 0.0
        requested = dataclasses.asdict(self.profile)
        if settings.program == PROGRAM_SOUND:
            requested = {
                **requested,
                "sound_id": settings.sound_id,
                "sound_duration_s": settings.sound_duration_s,
                "do2_enabled": settings.do2_enabled,
                "sound_do3_mode": settings.sound_do3_mode,
                "control_sound_enabled": settings.control_sound_enabled,
                "control_sound_id": settings.control_sound_id,
                "control_sound_duration_s": settings.control_sound_duration_s,
                "control_sound_trials": (
                    settings.control_sound_trials if settings.control_sound_enabled else 0
                ),
                "sound_trial_order": settings.sound_trial_order,
            }
        self._stats = {"program": settings.program, "state": "waiting",
                       "requested": requested,
                       "total_trials": len(self._schedule), "current_trial": 0,
                       "completed_trials": 0, "aborted_trials": 0, "error": "",
                       "maximum_onset_lateness_ms": 0.0, "maximum_pair_offset_error_ms": 0.0}
        if settings.program == PROGRAM_SOUND:
            self._stats.update(
                completed_infusion_trials=0,
                completed_control_trials=0,
                current_sound_id=None,
                current_trial_infusion=False,
            )

    @property
    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._stats)

    def _update(self, **values) -> None:
        with self._lock:
            self._stats.update(values)

    def open_log(self, path, *, t0: float) -> None:
        self._t0 = t0
        self._file = path.open("w", newline="", encoding="utf-8")
        self._writer = csv.writer(self._file)
        columns = (
            SOUND_TRIAL_COLUMNS
            if self.settings.program == PROGRAM_SOUND
            else TRIAL_COLUMNS
        )
        self._writer.writerow(columns)
        self._file.flush()

    def start(self, *, origin: float) -> None:
        self._thread = threading.Thread(target=self._run, args=(origin,), name="paired-trials", daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        self._cancel.set()
        self.harp.request_syringe_stop()
        if self.secondary_harp is not None:
            self.secondary_harp.request_syringe_stop()

    def _wait_until(self, deadline: float) -> bool:
        while not self._cancel.is_set():
            error = getattr(self.harp, "reader_error", "")
            if error:
                raise IOError(f"Harp reader failed during trials: {error}")
            if self.secondary_harp is not None:
                sec_error = getattr(self.secondary_harp, "reader_error", "")
                if sec_error:
                    raise IOError(f"Secondary Harp reader failed during trials: {sec_error}")
            if time.perf_counter() >= deadline:
                return True
            PulseOutput.wait_until(min(deadline, time.perf_counter() + 0.05), self._cancel)
        return False

    def _run_activity(self, name, due, action, results, failures, result_lock) -> None:
        try:
            if not self._wait_until(due):
                return
            self._update(state="active")
            result = action()
            with result_lock:
                results[name] = result
            edges = result.get("edges")
            if edges is not None:
                with self._lock:
                    self._stats["maximum_onset_lateness_ms"] = max(
                        self._stats["maximum_onset_lateness_ms"], (edges[0] - due) * 1000)
        except Exception as exc:
            with result_lock:
                failures.append(exc)
            self.request_stop()  # promptly truncate the other member of the pair

    def _run(self, origin: float) -> None:
        try:
            due = origin + self.profile.initial_delay_s
            preceding_iti = 0.0
            end = origin
            for index, is_paired in enumerate(self._schedule):
                if not self._wait_until(due):
                    break
                offset = 0.0
                sound_id = self.settings.sound_id
                with_infusion = False
                if self.settings.program == PROGRAM_RANDOM_REWARD:
                    self._update(current_trial=index + 1, state="active")
                    activities = [("delivery", due, self.harp.trial_delivery_pulse)]
                elif self.settings.program == PROGRAM_OPTICAL:
                    self._update(current_trial=index + 1, state="active")
                    offset = self.profile.syringe_offset_s if self.settings.task_do2_enabled else 0.0
                    reference = due + max(0.0, -offset)
                    activities = []
                    for channel in OPTICAL_CHANNELS:
                        protocol = getattr(self.profile, channel)
                        if protocol.enabled:
                            optical_due = reference + protocol.delay_s
                            activities.append((channel, optical_due,
                                lambda c=channel, d=optical_due, t=index + 1:
                                    self.harp.trial_optical_train(c, trial_index=t, scheduled_start=d)))
                    for b2_ch in B2_PWM_CHANNELS:
                        b2_profile = getattr(self.profile, b2_ch)
                        if b2_profile.enabled:
                            if self.secondary_harp is None:
                                raise RuntimeError(
                                    f"Secondary Harp Behavior controller is required for {B2_PWM_LABELS[b2_ch]} PWM"
                                )
                            b2_due = reference + b2_profile.delay_s
                            activities.append((
                                b2_ch,
                                b2_due,
                                lambda ch=b2_ch, d=b2_due, t=index + 1:
                                    self.secondary_harp.trial_pwm_burst(ch, trial_index=t, scheduled_start=d),
                            ))
                    if self.settings.task_do2_enabled:
                        activities.append(("syringe", reference + offset, lambda: self.harp.trial_pulse(2)))
                elif self.settings.program == PROGRAM_P1:
                    self._update(current_trial=index + 1, state="active")
                    offset = self.profile.syringe_offset_s if self.settings.do2_enabled else 0.0
                    stimulus_due = due + max(0.0, -offset)
                    syringe_due = due + max(0.0, offset)
                    activities = [("stimulus", stimulus_due, lambda: self.harp.trial_pulse(1))]
                    if self.settings.do2_enabled:
                        activities.append(("syringe", syringe_due, lambda: self.harp.trial_pulse(2)))
                else:
                    sound_id = (
                        self.settings.sound_id
                        if is_paired
                        else self.settings.control_sound_id
                    )
                    sound_duration = (
                        self.settings.sound_duration_s
                        if is_paired
                        else self.settings.control_sound_duration_s
                    )
                    with_infusion = bool(is_paired and self.settings.do2_enabled)
                    self._update(
                        current_trial=index + 1,
                        state="active",
                        current_sound_id=sound_id,
                        current_trial_infusion=with_infusion,
                    )
                    offset = self.profile.syringe_offset_s if with_infusion else 0.0
                    stimulus_due = due + max(0.0, -offset)
                    syringe_due = due + max(0.0, offset)
                    stimulus = lambda sid=sound_id, dur=sound_duration: play_sound_with_optional_do3(
                        self.sound,
                        self.harp,
                        sound_id=sid,
                        duration_s=dur,
                        cancel=self._cancel,
                        mirror_do3=self.settings.sound_do3_ttl,
                        record_do3=True,
                    )
                    activities = [("stimulus", stimulus_due, stimulus)]
                    if with_infusion:
                        activities.append(("syringe", syringe_due, lambda: self.harp.trial_pulse(2)))
                results, failures = {}, []
                result_lock = threading.Lock()
                workers = [threading.Thread(target=self._run_activity,
                    args=(*activity, results, failures, result_lock), daemon=True,
                    name=f"trial-{activity[0]}") for activity in activities]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    while worker.is_alive():
                        worker.join(0.01)
                        reader_error = getattr(self.harp, "reader_error", "")
                        if reader_error and not self._cancel.is_set():
                            with result_lock:
                                failures.append(IOError(f"Harp reader failed: {reader_error}"))
                            self.request_stop()
                        if self.secondary_harp is not None:
                            sec_error = getattr(self.secondary_harp, "reader_error", "")
                            if sec_error and not self._cancel.is_set():
                                with result_lock:
                                    failures.append(IOError(f"Secondary Harp reader failed: {sec_error}"))
                                self.request_stop()
                        if self._cancel.is_set():
                            self.harp.request_syringe_stop()
                            if self.secondary_harp is not None:
                                self.secondary_harp.request_syringe_stop()
                edges = [result["edges"] for result in results.values() if result.get("edges")]
                completed = not failures and not self._cancel.is_set() and len(results) == len(activities) and all(r["completed"] for r in results.values())
                start = min(e[0] for e in edges) if edges else None
                end = max(e[1] for e in edges) if edges else time.perf_counter()
                with self._lock:
                    self._stats["completed_trials" if completed else "aborted_trials"] += 1
                    if completed and self.settings.program == PROGRAM_SOUND:
                        key = "completed_infusion_trials" if with_infusion else "completed_control_trials"
                        self._stats[key] += 1
                base_status = "error" if failures else "completed" if completed else "aborted"
                if self.settings.program == PROGRAM_SOUND:
                    stim_result = results.get("stimulus", {})
                    sound_edges = (
                        stim_result.get("sound_edges")
                        or stim_result.get("edges")
                        or next(
                            (
                                getattr(exc, "sound_edges", None)
                                for exc in failures
                                if getattr(exc, "sound_edges", None) is not None
                            ),
                            (None, None),
                        )
                    )
                    sound_rising, sound_falling = sound_edges
                    if start is None and sound_rising is not None:
                        start = sound_rising
                    if sound_falling is not None and not edges:
                        end = sound_falling
                    status = f"{base_status}_{'with_infusion' if with_infusion else 'no_infusion'}"
                    self._writer.writerow([
                        sound_id,
                        f"{start - self._t0:.6f}" if start is not None else "",
                        f"{end - self._t0:.6f}",
                        f"{sound_rising - self._t0:.6f}" if sound_rising is not None else "",
                        f"{sound_falling - self._t0:.6f}" if sound_falling is not None else "",
                        f"{preceding_iti:.6f}",
                        status,
                    ])
                else:
                    self._writer.writerow([
                        f"{start - self._t0:.6f}" if start is not None else "",
                        f"{end - self._t0:.6f}", f"{preceding_iti:.6f}",
                        base_status,
                    ])
                self._file.flush()
                with self._lock:
                    if all(results.get(k, {}).get("edges") for k in ("stimulus", "syringe")):
                        actual_offset = results["syringe"]["edges"][0] - results["stimulus"]["edges"][0]
                        self._stats["maximum_pair_offset_error_ms"] = max(
                            self._stats["maximum_pair_offset_error_ms"], abs(actual_offset - offset) * 1000)
                if failures:
                    raise failures[0]
                if not completed:
                    break
                if index + 1 < len(self._schedule):
                    preceding_iti = self._uniform(self.profile.iti_min_s, self.profile.iti_max_s)
                    if (
                        self.settings.program == PROGRAM_RANDOM_REWARD
                        and getattr(self.profile, "iti_mode", None) == ITI_MODE_ONSET_TO_ONSET
                        and start is not None
                    ):
                        due = max(start + preceding_iti, end + 0.002)
                    else:
                        due = end + preceding_iti
                    self._update(state="iti")
                    collect_gc_iti(0)
            if not self._cancel.is_set():
                self._update(state="post_trial")
                self._on_tail(end + self.profile.post_trial_s)
            else:
                self._update(state="cancelled")
        except Exception as exc:
            self.request_stop()
            self._update(state="error", error=str(exc))
            self._on_error(str(exc))

    def close(self) -> None:
        self.request_stop()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()
        if self._stats["state"] == "post_trial":
            self._update(state="completed")
        if self._file is not None:
            try:
                self._file.close()
            finally:
                self._file = self._writer = None
