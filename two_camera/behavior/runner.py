"""Behavioral trials using TwoCamera-owned acquisition, outputs and session clock."""
from __future__ import annotations

import csv
import dataclasses
import random
import threading
import time
from collections import Counter, deque, OrderedDict

from .events import EventBus, EventType
from .gonogo_engine import TrialPhases as GoNoGoPhases
from .auditory_engine import TrialPhases as AuditoryPhases
from .performance import RollingPerformance, PERFORMANCE_CSV_HEADER, performance_csv_filename, normalize_performance_png_filename
from ..behavior_settings import parse_sound_spec
from ..runtime_tuning import collect_gc_iti
from ..trials import TRIAL_COLUMNS, _format_harp_time


class PiezoDetector:
    """Capture peaks on the serial thread, consume them on the trial thread."""
    def __init__(self, debounce_ms):
        self.condition = threading.Condition()
        self.value = 0.0
        self.baseline = 0.0
        self.peak = 0.0
        self.peak_time = 0.0
        self.latest = None
        self.received_perf = 0.0
        self.last_accepted = -float("inf")
        self.debounce_s = debounce_ms / 1000
        self._waiters = 0
        self._wait_threshold = float("inf")

    def sample(self, elapsed, voltage):
        with self.condition:
            self.value = voltage
            self.latest = elapsed
            self.received_perf = time.perf_counter()
            deflection = voltage - self.baseline
            if abs(deflection) > abs(self.peak):
                self.peak, self.peak_time = deflection, elapsed
            if self._waiters > 0 and abs(self.peak) > self._wait_threshold:
                self.condition.notify_all()

    def wait(self, threshold, timeout, check):
        abs_thresh = abs(threshold)
        with self.condition:
            self.baseline, self.peak = self.value, 0.0
            self._waiters += 1
            prev_thresh = self._wait_threshold
            self._wait_threshold = min(prev_thresh, abs_thresh)
        deadline = time.perf_counter() + timeout
        try:
            while time.perf_counter() < deadline:
                check()
                with self.condition:
                    if abs(self.peak) > abs_thresh:
                        stamp = self.peak_time
                        self.peak = 0.0  # discard ringing even if inside debounce
                        if stamp - self.last_accepted >= self.debounce_s:
                            self.last_accepted = stamp
                            return stamp
                    self.condition.wait(min(0.02, max(0.0, deadline - time.perf_counter())))
            check()
            return None
        finally:
            with self.condition:
                self._waiters = max(0, self._waiters - 1)
                if self._waiters == 0:
                    self._wait_threshold = float("inf")


class BehavioralLog:
    def __init__(self, session):
        self.session = session
        self.folder = session.folder
        self.files = []
        self.lock = threading.Lock()
        self.gonogo = session.settings.program == "gonogo"
        self.performance = RollingPerformance()
        self.performance_writer = None
        self.profile = session.settings.behavioral_settings
        try:
            self.states = self.open("GoTone_StateTransitions.csv" if self.gonogo else "StateTransitions.csv",
                                    ["trial", "state_id", "elapsed_time_s", "harp_elapsed_s"])
            self.sounds = self.open("sounds.csv", ["sound_index", "elapsed_time_s", "harp_elapsed_s"])
            self.trials = self.open("Trials.csv", TRIAL_COLUMNS)
            if self.gonogo:
                self.responses = self.open("ResponseStat.csv", ["trial", "trial_type", "is_catch", "response",
                    "reaction_time_s", "iti_s", "penalty_s", "timestamp_s", "harp_elapsed_s"])
                self.performance_writer = self.open(performance_csv_filename(self.profile.performance_plot_filename), PERFORMANCE_CSV_HEADER)
            values = {**dataclasses.asdict(self.profile), "stream_mode": True,
                      "behavior_port": session.settings.behavior_port,
                      "soundcard_port": session.settings.sound_port,
                      "save_video": session.settings.save_video,
                      "cameras": [dataclasses.asdict(c) for c in session.settings.cameras],
                      "piezo": dataclasses.asdict(session.settings.piezo)}
            (self.folder / "task_parameters.txt").write_text(
                "".join(f"{k}: {v}\n" for k, v in values.items()), encoding="utf-8")
        except Exception:
            self.close()
            raise

    def open(self, name, columns):
        fh = (self.folder / name).open("w", newline="", encoding="utf-8")
        self.files.append(fh)
        writer = csv.writer(fh)
        writer.writerow(columns)
        fh.flush()
        return writer, fh

    def write(self, target, row):
        with self.lock:
            target[0].writerow(row)
            target[1].flush()

    def log_state(self, trial, state, elapsed, harp_elapsed_s=None):
        self.write(self.states, [trial, state, f"{elapsed:.6f}",
                               "" if harp_elapsed_s is None else f"{harp_elapsed_s:.6f}"])

    def log_sound(self, index, elapsed, harp_elapsed_s=None):
        self.write(self.sounds, [index, f"{elapsed:.6f}",
                                 "" if harp_elapsed_s is None else f"{harp_elapsed_s:.6f}"])

    def response(self, rec):
        harp_t = getattr(rec, "harp_elapsed_s", None)
        self.write(self.responses, [rec.trial_index, rec.trial_type.value, int(rec.is_catch), rec.response.value,
            "" if rec.reaction_time_s is None else f"{rec.reaction_time_s:.4f}",
            f"{rec.iti_duration:.3f}", f"{rec.penalty_duration:.3f}", f"{rec.timestamp:.4f}",
            "" if harp_t is None else f"{harp_t:.6f}"])
        point = self.performance.add_response(trial=rec.trial_index, trial_type=rec.trial_type.value,
            outcome=rec.response.value, is_catch=rec.is_catch)
        if point is not None:
            self.write(self.performance_writer, point.csv_row())

    def close(self):
        failure = None
        for fh in self.files:
            try:
                fh.close()
            except Exception as exc:
                failure = failure or exc
        self.files.clear()
        if failure:
            raise failure


class BehavioralRunner:
    def __init__(self, settings, harp, sound, session, *, t0, on_tail, on_error):
        self.settings, self.harp, self.sound = settings, harp, sound
        self.profile = settings.behavioral_settings
        self._t0 = t0
        self._on_tail, self._on_error = on_tail, on_error
        self._cancel = threading.Event()
        self._finish = threading.Event()
        self._closed = threading.Event()
        self._lock = threading.RLock()
        self._reward_lock = threading.Lock()
        self._manual_thread = None
        self._thread = self._watchdog = None
        self._origin = None
        self._ready = False
        self._failed = False
        self._states = deque(maxlen=1500)
        self._trial_bounds = OrderedDict()
        self._display_end = None
        self._counts = Counter()
        self._stats = dict(program=settings.program, state="waiting", current_trial=0,
            total_trials=self.profile.number_of_trials if settings.program == "gonogo" else 0,
            completed_trials=0, aborted_trials=0, rewarded_hits=0, manual_rewards=0, error="",
            requested=dataclasses.asdict(self.profile))
        self.detector = PiezoDetector(self.profile.lick_debounce_ms)
        self.log = BehavioralLog(session)
        self.bus = EventBus()
        self.bus.subscribe(self._event)
        phases = GoNoGoPhases if settings.program == "gonogo" else AuditoryPhases
        self.engine = phases(self.profile, self, self.log, self.bus, t0)
        self.sounds = []
        if settings.program == "aud_response":
            specification = parse_sound_spec(self.profile.sound_spec)
            self._counts.update({f"Sound {sid}": 0 for sid, _ in specification})
            self.sounds = [sid for sid, count in specification for _ in range(count)]
            random.shuffle(self.sounds)
            self._stats["total_trials"] = len(self.sounds)
        self.harp.on_piezo_sample = self.detector.sample

    @property
    def diagnostics(self):
        with self._lock:
            result = {**self._stats, "states": list(self._states), "counts": dict(self._counts),
                      "trial_bounds": {n: dict(bound) for n, bound in self._trial_bounds.items()},
                      "elapsed_s": self._display_end if self._display_end is not None else time.perf_counter() - self._t0,
                      "finish_requested": self._finish.is_set(),
                      "manual_busy": self._manual_thread is not None and self._manual_thread.is_alive(),
                      "performance": [dataclasses.asdict(p) for p in self.log.performance.points[-2000:]]}
        if self.settings.program == "gonogo":
            result["performance_csv"] = str(self.log.folder / performance_csv_filename(self.profile.performance_plot_filename))
            result["performance_png"] = str(self.log.folder / normalize_performance_png_filename(self.profile.performance_plot_filename))
        return result

    def _event(self, event):
        if event.type == EventType.STATE:
            with self._lock:
                self._states.append(dict(event.data))
                self._stats["state"] = event.data["state"]
                if event.data["state"] == "ITI":
                    self._trial_bounds[event.data["trial"]] = {"start": event.data["t"], "end": None}
                    if len(self._trial_bounds) > self._states.maxlen:
                        self._trial_bounds.popitem(last=False)
        elif event.type == EventType.STIMULUS and self.settings.program == "aud_response":
            # Count acknowledged presentations even if Stop interrupts the hold.
            # Completed trials are tracked separately and never include that trial.
            with self._lock:
                self._counts[f"Sound {event.data['sound_index']}"] += 1

    def _update(self, **values):
        with self._lock:
            self._stats.update(values)

    def _health_error(self):
        health_fn = getattr(self.harp, "health_error", None)
        if callable(health_fn):
            error = health_fn() or self.sound.diagnostics.get("error")
        else:
            diag = self.harp.diagnostics
            error = diag.get("reader_error") or diag.get("piezo", {}).get("error") or self.sound.diagnostics.get("error")
        if error:
            return str(error)
        now = time.perf_counter()
        if self._ready and now - self.detector.received_perf > 1.0:
            return "Piezo stream stalled for one second"
        if not self._ready and self._origin is not None and now - self._origin > 2.0:
            return "No Piezo sample within two seconds of camera startup"
        return ""

    def check(self):
        if self._cancel.is_set():
            raise InterruptedError("Task cancelled")
        error = self._health_error()
        if error:
            raise IOError(error)

    def wait(self, duration):
        deadline = time.perf_counter() + duration
        while time.perf_counter() < deadline:
            self.check()
            self._cancel.wait(min(0.02, max(0, deadline - time.perf_counter())))
        self.check()

    def wait_for_lick_response(self, threshold, timeout_s):
        return self.detector.wait(threshold, timeout_s, self.check)

    def latest_harp_elapsed(self):
        return self.detector.latest

    def play_sound(self, sound_index):
        self.check()
        self.sound.trigger(sound_index, self._cancel, attenuation_db=self.profile.sound_attenuation_db,
                           idle_mute=self.profile.sound_idle_mute,
                           idle_attenuation_db=self.profile.sound_idle_attenuation_db)

    def deliver_reward(self, pulse_period_ms):
        while not self._reward_lock.acquire(timeout=0.02):
            self.check()
        try:
            self.check()
            result = self.harp.trial_delivery_pulse()
            if not result["completed"]:
                raise InterruptedError("Reward cancelled")
            self.check()
        finally:
            self._reward_lock.release()

    def manual_reward(self):
        with self._lock:
            if (not self._ready or self._cancel.is_set() or self._closed.is_set() or self._finish.is_set()
                    or self._stats["state"] in ("post_trial", "completed", "cancelled", "error")
                    or (self._manual_thread is not None and self._manual_thread.is_alive())):
                return False
            def reward():
                try:
                    self.deliver_reward(self.profile.reward_pulse_period_ms)
                    self.log.log_state(0, "ManualReward", time.perf_counter() - self._t0, self.latest_harp_elapsed())
                    with self._lock:
                        self._stats["manual_rewards"] += 1
                except InterruptedError:
                    pass
                except Exception as exc:
                    self._fail(str(exc))
            self._manual_thread = threading.Thread(target=reward, name="manual-reward", daemon=True)
            self._manual_thread.start()
            return True

    def start(self, *, origin):
        self._origin = origin
        self._watchdog = threading.Thread(target=self._monitor, name="behavior-watchdog", daemon=True)
        self._thread = threading.Thread(target=self._run, name="behavior-trials", daemon=True)
        self._watchdog.start()
        self._thread.start()

    def _monitor(self):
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

    def _fail(self, message):
        with self._lock:
            if self._failed:
                return
            self._failed = True
            self._stats.update(state="error", error=message)
        self.request_stop()
        self._on_error(message)

    def request_stop(self):
        self._cancel.set()
        self.harp.request_syringe_stop()
        with self.detector.condition:
            self.detector.condition.notify_all()

    def request_finish_trial(self):
        self._finish.set()

    def _run(self):
        trial_start = None
        try:
            while self.detector.received_perf < self._origin:
                self.wait(0.01)
            self._ready = True
            trial = 0
            while not self._finish.is_set():
                self.check()
                if self.settings.program == "gonogo":
                    if self.profile.session_stop_mode == "total_trials":
                        if trial >= self.profile.number_of_trials:
                            break
                    elif self._stats["rewarded_hits"] >= self.profile.number_of_hit_trials:
                        break
                elif trial >= len(self.sounds):
                    break
                trial += 1
                if trial > 1:
                    collect_gc_iti(0)
                self._update(current_trial=trial)
                trial_start = time.perf_counter()
                rec = (self.engine._run_one_trial(trial) if self.settings.program == "gonogo"
                       else self.engine._run_one_trial(trial, self.sounds[trial - 1]))
                self.check()
                if self.settings.program == "gonogo":
                    self.log.response(rec)
                    outcome = rec.response.value
                else:
                    outcome = f"Sound {rec.sound_id}"
                trial_end = time.perf_counter()
                self.log.write(self.log.trials, [f"{trial_start - self._t0:.6f}",
                    f"{trial_end - self._t0:.6f}", f"{rec.iti_duration:.6f}", "completed",
                    _format_harp_time(self.harp, trial_start),
                    _format_harp_time(self.harp, trial_end)])
                trial_start = None
                with self._lock:
                    self._trial_bounds[trial]["end"] = time.perf_counter() - self._t0
                    if self.settings.program == "gonogo":
                        self._counts[outcome] += 1
                    self._stats["completed_trials"] += 1
                    if outcome == "Hit":
                        self._stats["rewarded_hits"] += 1
            with self._lock:
                self._stats["state"] = "post_trial"
            # A previously accepted manual reward finishes before the tail starts.
            if self._manual_thread is not None:
                self._manual_thread.join()
            self.check()
            tail_start = time.perf_counter()
            self.log.log_state(0, "PostSessionCapture", tail_start - self._t0, self.latest_harp_elapsed())
            self._on_tail(tail_start + self.profile.post_session_capture_s)
        except Exception as exc:
            if trial_start is not None:
                try:
                    trial_end = time.perf_counter()
                    self.log.write(self.log.trials, [f"{trial_start - self._t0:.6f}",
                        f"{trial_end - self._t0:.6f}", "", "error" if self._failed or not isinstance(exc, InterruptedError) else "aborted",
                        _format_harp_time(self.harp, trial_start),
                        _format_harp_time(self.harp, trial_end)])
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

    def close(self):
        self._closed.set()
        self.request_stop()
        for thread in (self._thread, self._manual_thread, self._watchdog):
            if thread is not None and thread is not threading.current_thread():
                thread.join()
        self.harp.on_piezo_sample = None
        with self._lock:
            self._display_end = time.perf_counter() - self._t0
        try:
            self.sound.stop()
        finally:
            self.log.close()
        if self._stats["state"] == "post_trial":
            self._update(state="completed")
