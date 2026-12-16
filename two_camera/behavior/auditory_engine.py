"""Trial phases ported from aud_response_task; acquisition is owned by TwoCamera."""
import random
import time
from typing import Optional
from .events import EventType
from .auditory_records import TrialRecord

class TrialPhases:
    def __init__(self, params, hw, session, bus, t0):
        self.p, self.hw, self.session, self.bus, self._t0 = params, hw, session, bus, t0

    def _elapsed(self) -> float:
        return time.perf_counter() - self._t0

    # ---- helpers ---------------------------------------------------------
    def _state(self, trial: int, label: str, t: float, *, harp_t: Optional[float] = None) -> None:
        if harp_t is None:
            getter = getattr(self.hw, "latest_harp_elapsed", None)
            if callable(getter):
                harp_t = getter()
        self.session.log_state(trial, label, t, harp_elapsed_s=harp_t)
        self.bus.emit_type(EventType.STATE, trial=trial, state=label, t=t)

    def _present_stimulus(self, trial: int, sound_index: int) -> float:
        self.hw.check()
        t = self._elapsed()
        getter = getattr(self.hw, "latest_harp_elapsed", None)
        harp_t = getter() if callable(getter) else None
        self._state(trial, "Tone", t, harp_t=harp_t)
        self.hw.play_sound(sound_index)
        self.session.log_sound(sound_index, t, harp_elapsed_s=harp_t)
        self.bus.emit_type(EventType.STIMULUS, trial=trial,
                           sound_index=sound_index, label=f"Tone{sound_index}", t=t)
        return t

    # ---- one full trial --------------------------------------------------
    def _run_one_trial(self, trial: int, sound_id: int) -> TrialRecord:
        # --- 1. ITI with anti-licking prolongation ------------------------
        target_iti = random.uniform(self.p.iti_lower, self.p.iti_upper)
        self._state(trial, "ITI", self._elapsed())
        iti_start = time.perf_counter()
        accumulated_penalty = 0.0
        # Debounce guard: after a detected lick, ignore further crossings for
        # lick_debounce_ms. The piezo is a dynamic sensor: one lick bout can
        # produce multiple threshold-crossing spikes, so this single parameter
        # is used consistently for hardware detection, Lick-row logging, and
        # ITI prolongation. One accepted bout = one Lick row / one penalty.
        debounce_s = max(0.0, self.p.lick_debounce_ms) / 1000.0
        debounce_until = 0.0
        log_debounce_until = 0.0

        while True:
            remaining_iti = target_iti - (time.perf_counter() - iti_start)
            if remaining_iti <= 0:
                break
            t_lick = self.hw.wait_for_lick_response(self.p.iti_upper_threshold,
                                                    remaining_iti)
            if t_lick is not None:
                self.hw.check()
                now = time.perf_counter()

                # Log every lick bout as an explicit "Lick" event (debounced to
                # one row per bout), regardless of where in the ITI it falls.
                # This replaces the old "ITIProlonged" row: each prolongation
                # was caused by exactly one of these licks, so logging both
                # would double-log one event. The prolongation still happens
                # below and is still recorded numerically in penalty_duration ->
                # ResponseStat (no information lost). t_lick is already
                # elapsed-since-t0, like every other logged timestamp.
                if now >= log_debounce_until:
                    self._state(trial, "Lick", t_lick)
                    log_debounce_until = now + debounce_s

                # Only licks in the FINAL guard window of the ITI prolong it
                # (matches the Go/NoGo task). A lick earlier in the ITI is
                # ignored for prolongation, so a mouse that licks then settles
                # isn't penalized and a continuous licker isn't prolonged
                # indefinitely - it only has to hold still for the guard window
                # before the tone.
                actual_remaining = target_iti - (now - iti_start)
                if actual_remaining > self.p.iti_guard_window:
                    self.hw.wait(0.02)   # avoid busy-spin on an oscillating signal
                    continue   # lick too early to prolong; keep waiting
                if now < debounce_until:
                    # Still within the debounce window from the previous
                    # accepted detection - same lick bout, do not add another penalty.
                    # Sleep briefly so we don't busy-spin while an oscillating
                    # piezo keeps returning immediate crossings.
                    self.hw.wait(0.02)
                    continue
                if (self.p.iti_prolongation_enabled
                        and accumulated_penalty < self.p.max_iti_prolongation):
                    penalty = random.uniform(self.p.penalty_lower, self.p.penalty_upper)
                    target_iti += penalty
                    accumulated_penalty += penalty
                    # Debounce: ignore licks for the debounce window so a
                    # single bout of rapid spikes counts as one prolongation.
                    debounce_until = now + debounce_s
            else:
                break  # ITI completed with no lick

        actual_iti = time.perf_counter() - iti_start

        rec = TrialRecord(
            trial_index=trial,
            sound_id=sound_id,
            iti_duration=actual_iti,
            penalty_duration=accumulated_penalty,
            timestamp=self._elapsed(),
        )

        self.hw.check()
        # --- 2. Present the sound -----------------------------------------
        # Passive tone presentation: play the sound, hold for the tone
        # duration, then the trial ends. No response window, no reward - this
        # task only plays tones to observe the mouse's (separately recorded)
        # response.
        self._present_stimulus(trial, sound_id)
        if self.p.tone_duration > 0:
            self.hw.wait(self.p.tone_duration)

        return rec
