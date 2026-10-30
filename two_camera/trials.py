"""Qt-independent paired-trial coordination using the shared recording clock."""

from __future__ import annotations

import csv
import dataclasses
import random
import threading
import time
from typing import Any

from .outputs import PulseOutput
from .settings import PROGRAM_P1, PROGRAM_RANDOM_REWARD, RecorderSettings

TRIAL_COLUMNS = ["start_host_elapsed_s", "end_host_elapsed_s", "preceding_iti_s", "status"]


class TrialCoordinator:
    def __init__(self, settings: RecorderSettings, harp, sound=None, *,
                 on_tail, on_error, uniform=None):
        self.settings = settings
        self.profile = settings.trial_settings
        self.harp = harp
        self.sound = sound
        self._on_tail = on_tail
        self._on_error = on_error
        self._uniform = uniform or random.Random().uniform
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self._file = self._writer = None
        self._t0 = 0.0
        self._stats = {"program": settings.program, "state": "waiting",
                       "requested": dataclasses.asdict(self.profile),
                       "total_trials": self.profile.total_trials, "current_trial": 0,
                       "completed_trials": 0, "aborted_trials": 0, "error": "",
                       "maximum_onset_lateness_ms": 0.0, "maximum_pair_offset_error_ms": 0.0}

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
        self._writer.writerow(TRIAL_COLUMNS)
        self._file.flush()

    def start(self, *, origin: float) -> None:
        self._thread = threading.Thread(target=self._run, args=(origin,), name="paired-trials", daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        self._cancel.set()
        self.harp.request_syringe_stop()

    def _wait_until(self, deadline: float) -> bool:
        while not self._cancel.is_set():
            error = getattr(self.harp, "reader_error", "")
            if error:
                raise IOError(f"Harp reader failed during trials: {error}")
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
            for index in range(self.profile.total_trials):
                if not self._wait_until(due):
                    break
                self._update(current_trial=index + 1, state="active")
                offset = 0.0
                if self.settings.program == PROGRAM_RANDOM_REWARD:
                    activities = [("delivery", due, self.harp.trial_delivery_pulse)]
                else:
                    offset = self.profile.syringe_offset_s if self.settings.do2_enabled else 0.0
                    stimulus_due = due + max(0.0, -offset)
                    syringe_due = due + max(0.0, offset)
                    if self.settings.program == PROGRAM_P1:
                        stimulus = lambda: self.harp.trial_pulse(1)
                    else:
                        stimulus = lambda: self.sound.play(
                            self.settings.sound_id, self.settings.sound_duration_s, self._cancel)
                    activities = [("stimulus", stimulus_due, stimulus)]
                    if self.settings.do2_enabled:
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
                        if self._cancel.is_set():
                            self.harp.request_syringe_stop()
                edges = [result["edges"] for result in results.values() if result.get("edges")]
                completed = not failures and not self._cancel.is_set() and len(results) == len(activities) and all(r["completed"] for r in results.values())
                start = min(e[0] for e in edges) if edges else None
                end = max(e[1] for e in edges) if edges else time.perf_counter()
                with self._lock:
                    self._stats["completed_trials" if completed else "aborted_trials"] += 1
                self._writer.writerow([
                    f"{start - self._t0:.6f}" if start is not None else "",
                    f"{end - self._t0:.6f}", f"{preceding_iti:.6f}",
                    "error" if failures else "completed" if completed else "aborted",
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
                if index + 1 < self.profile.total_trials:
                    preceding_iti = self._uniform(self.profile.iti_min_s, self.profile.iti_max_s)
                    due = end + preceding_iti
                    self._update(state="iti")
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
