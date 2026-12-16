"""Trial phases ported from gonogo_task; acquisition is owned by TwoCamera."""
import random
import time
from typing import Optional
from .events import EventType
from .gonogo_records import Response, TrialRecord, TrialType
from ..runtime_tuning import pause_gc_window

class TrialPhases:
    def __init__(self, params, hw, session, bus, t0):
        self.p, self.hw, self.session, self.bus, self._t0 = params, hw, session, bus, t0

    def _elapsed(self) -> float:
        return time.perf_counter() - self._t0

    # ---- event + logging helpers -----------------------------------------
    def _latest_harp_elapsed(self) -> Optional[float]:
        getter = getattr(self.hw, "latest_harp_elapsed", None)
        return getter() if callable(getter) else None

    def _state(self, trial: int, label: str, t: float, *, harp_t: Optional[float] = None) -> None:
        """Log a state transition to the session CSV and emit a STATE event."""
        if harp_t is None:
            harp_t = self._latest_harp_elapsed()
        self.session.log_state(trial, label, t, harp_elapsed_s=harp_t)
        self.bus.emit_type(EventType.STATE, trial=trial, state=label, t=t)

    # ---- response waiting -------------------------------------------------
    def _wait_for_response(self, timeout_s: float) -> Optional[float]:
        """Wait for a lick response (piezo voltage crossing the threshold).

        Returns elapsed seconds at the moment the response fires, or
        ``None`` on timeout.
        """
        return self.hw.wait_for_lick_response(self.p.lick_threshold, timeout_s)

    # ---- stimulus + state logging ----------------------------------------
    def _present_stimulus(self, trial: int, sound_index: int, label: str) -> float:
        """Equivalent to the ``StimulusPresentation`` GroupWorkflow."""
        self.hw.check()
        t = self._elapsed()
        harp_t = self._latest_harp_elapsed()
        self._state(trial, label, t, harp_t=harp_t)        # "Go" / "NoGo"
        self.hw.play_sound(sound_index)
        self.session.log_sound(sound_index, t, harp_elapsed_s=harp_t)
        self.bus.emit_type(EventType.STIMULUS, trial=trial,
                           sound_index=sound_index, label=label, t=t)
        return t

    def _play_alignment_tone(self, trial: int) -> None:
        """Play the WaveSurfer alignment marker tone (slot 31 by default).

        Fired at three events to mark them in the audio recording: a Hit, a
        FalseAlarm, and the onset of a catch trial.
        """
        self.hw.check()
        t = self._elapsed()
        harp_t = self._latest_harp_elapsed()
        self.hw.play_sound(self.p.alignment_tone_index)
        self.session.log_sound(self.p.alignment_tone_index, t, harp_elapsed_s=harp_t)

    def _play_punishment_tone(self, trial: int) -> None:
        """Play and log the configured punishment sound for a FalseAlarm."""
        self.hw.check()
        t = self._elapsed()
        harp_t = self._latest_harp_elapsed()
        self.hw.play_sound(self.p.punishment_sound_index)
        self.session.log_sound(self.p.punishment_sound_index, t, harp_elapsed_s=harp_t)

    # ---- one full trial --------------------------------------------------
    def _run_one_trial(self, trial: int) -> TrialRecord:
        # --- 1. ITI Phase (Dynamic Prolongation) --------------------------
        target_iti = random.uniform(self.p.iti_lower, self.p.iti_upper)
        self._state(trial, "ITI", self._elapsed())

        iti_start = time.perf_counter()
        accumulated_penalty = 0.0

        # ITI with active monitoring: watch the lick detector during the ITI
        # and prolong it if the mouse responds near the end (early-response
        # discouragement, matching the Bonsai behavior).
        while True:
            self.hw.check()
            now = time.perf_counter()
            elapsed_iti = now - iti_start
            remaining_iti = target_iti - elapsed_iti

            # If the timer has run out, the ITI is successfully completed
            if remaining_iti <= 0:
                break

            # Wait for a lick, but only up to the remaining ITI time
            t_move = self.hw.wait_for_lick_response(self.p.iti_upper_threshold, remaining_iti)

            if t_move is not None:
                # The mouse licked during the ITI. Log it as a Lick on the same
                # clock as every other event (t_move is already elapsed-since-t0,
                # like t_resp in the response window). This replaces the old
                # "ITIProlonged" row: every prolongation was caused by exactly
                # this lick, so logging both would double-log one event.
                self._state(trial, "Lick", t_move)

                # Check how much time was remaining.
                actual_elapsed = time.perf_counter() - iti_start
                actual_remaining = target_iti - actual_elapsed

                # Only prolong the ITI if penalties are enabled and the
                # remaining time is less than 2 seconds. The prolongation still
                # happens; the added penalty is still recorded numerically in
                # rec.penalty_duration -> ResponseStat.csv (penalty_s) and in
                # the final iti_duration, so dropping the "ITIProlonged" label
                # loses no information.
                if self.p.iti_prolongation_enabled and actual_remaining < 2.0:
                    penalty = random.uniform(self.p.penalty_lower, self.p.penalty_upper)
                    target_iti += penalty  # Extend the required wait time
                    accumulated_penalty += penalty
            else:
                # Timeout reached without a lick. Break to start the trial.
                break

        # Calculate exactly how long the ITI actually took
        actual_iti_duration = time.perf_counter() - iti_start

        rec = TrialRecord(
            trial_index=trial,
            trial_type=TrialType.GO,   # filled below
            is_catch=False,
            iti_duration=actual_iti_duration,
            penalty_duration=accumulated_penalty,
            timestamp=self._elapsed(),
            harp_elapsed_s=self._latest_harp_elapsed(),
        )

        self.hw.check()
        # --- 2. Trial type draw  (Bonsai ll. 547-555) ----------------------
        roll_go = random.uniform(0.0, 100.0)
        rec.trial_type = (
            TrialType.GO if roll_go <= self.p.percentage_go_trials else TrialType.NOGO
        )
        rec.is_catch = random.uniform(0.0, 100.0) < self.p.percentage_catch_trials


        # --- 3. Stimulus + response window ---------------------------------
        if rec.trial_type == TrialType.GO:
            with pause_gc_window():
                if not rec.is_catch:
                    self._present_stimulus(trial, self.p.go_sound_index, "Go")
                else:
                    self._state(trial, "CatchTrial", self._elapsed())
                    self._play_alignment_tone(trial)
                    # Emit a STIMULUS event (no sound index) so the GUI counts this
                    # as a catch trial. Catch trials play no Go/NoGo tone, but the
                    # live panel still needs to tally them. (Go-vs-NoGo of the catch
                    # trial stays recoverable from ResponseStat.csv `trial_type`.)
                    self.bus.emit_type(EventType.STIMULUS, trial=trial,
                                       sound_index=None, label="CatchTrial",
                                       t=self._elapsed())

                t_resp = self._wait_for_response(self.p.go_response_window)
                self._classify_go_response(trial, rec, t_resp)
        else:
            with pause_gc_window():
                if not rec.is_catch:
                    self._present_stimulus(trial, self.p.nogo_sound_index, "NoGo")
                else:
                    self._state(trial, "CatchTrial", self._elapsed())
                    self._play_alignment_tone(trial)
                    self.bus.emit_type(EventType.STIMULUS, trial=trial,
                                       sound_index=None, label="CatchTrial",
                                       t=self._elapsed())

                t_resp = self._wait_for_response(self.p.nogo_response_window)
            self._classify_nogo_response(trial, rec, t_resp)

        return rec

    # ---- response classification -----------------------------------------
    def _classify_go_response(self, trial: int, rec: TrialRecord,
                              t_resp: Optional[float]) -> None:
        """Hit / Miss / CatchHit / CatchMiss."""
        if t_resp is not None:
            # Log the response lick as its own row before scoring the outcome,
            # so GoTone_StateTransitions.csv carries an explicit "Lick" event on
            # the same perf_counter clock as the Hit/CatchHit row that follows.
            self._state(trial, "Lick", t_resp)
            rec.reaction_time_s = t_resp - rec.timestamp
            if rec.is_catch:
                rec.response = Response.CATCH_HIT
                self._state(trial, "CatchHit", t_resp)
            else:
                rec.response = Response.HIT
                self._state(trial, "Hit", t_resp)
                self._play_alignment_tone(trial)
                self.hw.deliver_reward(self.p.reward_pulse_period_ms)
                self.bus.emit_type(EventType.REWARD, trial=trial,
                                   pulse_ms=self.p.reward_pulse_period_ms)
        else:
            if rec.is_catch:
                rec.response = Response.CATCH_MISS
                self._state(trial, "CatchMiss", self._elapsed())
            else:
                rec.response = Response.MISS
                self._state(trial, "Miss", self._elapsed())
                # No penalty for a Miss: the trial simply ends and we move on
                # (failing to earn the reward is the only consequence). No miss
                # tone and no timeout are applied.

    def _classify_nogo_response(self, trial: int, rec: TrialRecord,
                                t_resp: Optional[float]) -> None:
        """CorrectRejection / FalseAlarm.

        On a *catch* NoGo trial (no tone presented) the Bonsai workflow still
        scores the response but skips the FalseAlarm timeout penalty - the
        ``NotCatchTrial`` condition at line 1127 gates that branch.
        """
        if t_resp is None:
            if rec.is_catch:
                rec.response = Response.CATCH_MISS
                self._state(trial, "CatchMiss", self._elapsed())
            else:
                rec.response = Response.CORRECT_REJECTION
                self._state(trial, "CorrectRejection", self._elapsed())
        else:
            # Explicit response-lick row (see _classify_go_response); covers
            # both FalseAlarm and CatchHit on the NoGo branch.
            self._state(trial, "Lick", t_resp)
            rec.reaction_time_s = t_resp - rec.timestamp
            if rec.is_catch:
                rec.response = Response.CATCH_HIT
                self._state(trial, "CatchHit", t_resp)
            else:
                rec.response = Response.FALSE_ALARM
                self._state(trial, "FalseAlarm", t_resp)
                if self.p.punishment_tone_enabled:
                    # The punishment tone replaces the alignment tone here so
                    # two immediate Sound Card commands cannot interrupt one
                    # another. Its sounds.csv timestamp is the audio marker.
                    self._play_punishment_tone(trial)
                else:
                    self._play_alignment_tone(trial)
                self._run_penalty(trial, self.p.response_timeout)

    def _run_penalty(self, trial: int, duration_s: float) -> None:
        """Timeout phase - block until ``duration_s`` has elapsed, then log the
        ``Penalty`` row at the END of the window: an explicit marker of when the
        timeout completes (t = FalseAlarm + duration). Previously this row was
        logged at the START of the window.

        Finish current trial preserves this timeout. Immediate Stop interrupts
        the cancellable hardware wait and leaves the trial unscored.
        """
        end = time.perf_counter() + duration_s
        while True:
            remaining = end - time.perf_counter()
            if remaining <= 0:
                break
            self.hw.wait(min(0.05, remaining))
        self._state(trial, "Penalty", self._elapsed())
