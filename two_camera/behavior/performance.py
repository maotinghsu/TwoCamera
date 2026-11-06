"""Rolling behavioral-performance calculations and file export helpers.

This module deliberately has no Qt dependency so the live GUI and automated
tests use exactly the same calculations and CSV representation.
"""

from __future__ import annotations

import csv
import pathlib
from collections import deque
from dataclasses import dataclass
from statistics import NormalDist
from typing import Iterable, Optional


PERFORMANCE_CSV_HEADER = (
    "trial",
    "go_window_start_trial",
    "go_window_end_trial",
    "nogo_window_start_trial",
    "nogo_window_end_trial",
    "go_trials",
    "hits",
    "hit_rate_pct",
    "nogo_trials",
    "false_alarms",
    "false_alarm_rate_pct",
    "d_prime",
)


@dataclass(frozen=True)
class PerformancePoint:
    """One rolling-performance sample after a completed trial."""

    trial: int
    go_window_start_trial: Optional[int]
    go_window_end_trial: Optional[int]
    nogo_window_start_trial: Optional[int]
    nogo_window_end_trial: Optional[int]
    go_trials: int
    hits: int
    hit_rate_pct: Optional[float]
    nogo_trials: int
    false_alarms: int
    false_alarm_rate_pct: Optional[float]
    d_prime: Optional[float]

    def csv_row(self) -> tuple[object, ...]:
        """Return the stable on-disk representation for this point."""

        def _metric(value: Optional[float]) -> str:
            return "" if value is None else f"{value:.6f}"

        def _boundary(value: Optional[int]) -> object:
            return "" if value is None else value

        return (
            self.trial,
            _boundary(self.go_window_start_trial),
            _boundary(self.go_window_end_trial),
            _boundary(self.nogo_window_start_trial),
            _boundary(self.nogo_window_end_trial),
            self.go_trials,
            self.hits,
            _metric(self.hit_rate_pct),
            self.nogo_trials,
            self.false_alarms,
            _metric(self.false_alarm_rate_pct),
            _metric(self.d_prime),
        )


@dataclass(frozen=True)
class _ScoredTrial:
    trial: int
    trial_type: str
    outcome: str


class RollingPerformance:
    """Calculate performance from independent rolling Go and NoGo windows."""

    def __init__(self, window_size: int = 20, minimum_total_trials: int = 50):
        if window_size <= 0:
            raise ValueError("window_size must be positive")
        if minimum_total_trials <= 0:
            raise ValueError("minimum_total_trials must be positive")
        self.window_size = int(window_size)
        self.minimum_total_trials = int(minimum_total_trials)
        self._total_trials_seen = 0
        self._go_window: deque[_ScoredTrial] = deque(maxlen=self.window_size)
        self._nogo_window: deque[_ScoredTrial] = deque(maxlen=self.window_size)
        self.points: list[PerformancePoint] = []

    @property
    def total_trials_seen(self) -> int:
        """Number of completed trials, including catch trials."""
        return self._total_trials_seen

    @property
    def current_go_size(self) -> int:
        """Number of non-catch Go trials currently in the rolling buffer."""
        return len(self._go_window)

    @property
    def current_nogo_size(self) -> int:
        """Number of non-catch NoGo trials currently in the rolling buffer."""
        return len(self._nogo_window)

    def add_response(
        self,
        *,
        trial: int,
        trial_type: str,
        outcome: str,
        is_catch: bool,
    ) -> Optional[PerformancePoint]:
        """Add one response and return a point after the total-trial warm-up.

        Catch trials count toward ``minimum_total_trials`` but enter neither
        behavioral buffer. After warm-up, every completed trial produces a
        point using up to the latest ``window_size`` non-catch trials of each
        type.
        """

        if trial_type not in ("Go", "NoGo"):
            raise ValueError(f"unknown trial type: {trial_type!r}")

        self._total_trials_seen += 1
        if not is_catch:
            scored_trial = _ScoredTrial(int(trial), trial_type, outcome)
            if trial_type == "Go":
                self._go_window.append(scored_trial)
            else:
                self._nogo_window.append(scored_trial)

        if self._total_trials_seen < self.minimum_total_trials:
            return None

        go_trials = len(self._go_window)
        hits = sum(item.outcome == "Hit" for item in self._go_window)
        nogo_trials = len(self._nogo_window)
        false_alarms = sum(
            item.outcome == "FalseAlarm" for item in self._nogo_window
        )

        hit_rate_pct = 100.0 * hits / go_trials if go_trials else None
        false_alarm_rate_pct = (
            100.0 * false_alarms / nogo_trials if nogo_trials else None
        )

        d_prime: Optional[float] = None
        if go_trials and nogo_trials:
            corrected_hit = (hits + 0.5) / (go_trials + 1.0)
            corrected_fa = (false_alarms + 0.5) / (nogo_trials + 1.0)
            normal = NormalDist()
            d_prime = (
                normal.inv_cdf(corrected_hit)
                - normal.inv_cdf(corrected_fa)
            )

        point = PerformancePoint(
            trial=int(trial),
            go_window_start_trial=(
                self._go_window[0].trial if self._go_window else None),
            go_window_end_trial=(
                self._go_window[-1].trial if self._go_window else None),
            nogo_window_start_trial=(
                self._nogo_window[0].trial if self._nogo_window else None),
            nogo_window_end_trial=(
                self._nogo_window[-1].trial if self._nogo_window else None),
            go_trials=go_trials,
            hits=hits,
            hit_rate_pct=hit_rate_pct,
            nogo_trials=nogo_trials,
            false_alarms=false_alarms,
            false_alarm_rate_pct=false_alarm_rate_pct,
            d_prime=d_prime,
        )
        self.points.append(point)
        return point


def normalize_performance_png_filename(value: str) -> str:
    """Validate a filename-only PNG name and append ``.png`` when omitted."""

    name = str(value).strip()
    if not name:
        raise ValueError("Enter a filename for the performance plot.")
    if any(ch in name for ch in '<>:"/\\|?*'):
        raise ValueError("Use a filename only, without folders or invalid characters.")
    if name != name.rstrip(". ") or name.lower() == ".png":
        raise ValueError("Enter a valid Windows filename before the .png extension.")
    if name in (".", "..") or pathlib.PureWindowsPath(name).is_reserved():
        raise ValueError("That filename is reserved by Windows.")

    suffix = pathlib.PureWindowsPath(name).suffix
    if suffix:
        if suffix.lower() != ".png":
            raise ValueError("The performance plot filename must use .png.")
    else:
        name += ".png"

    if not pathlib.PureWindowsPath(name).stem.strip(". "):
        raise ValueError("Enter a filename before the .png extension.")
    return name


def performance_csv_filename(png_filename: str) -> str:
    """Return the paired CSV filename for a validated PNG filename."""

    normalized = normalize_performance_png_filename(png_filename)
    return str(pathlib.PureWindowsPath(normalized).with_suffix(".csv"))


def write_performance_csv(
    path: pathlib.Path,
    points: Iterable[PerformancePoint],
) -> None:
    """Write the complete rolling trajectory, including a header if empty."""

    with open(path, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(PERFORMANCE_CSV_HEADER)
        for point in points:
            writer.writerow(point.csv_row())
