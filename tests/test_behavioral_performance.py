"""Ported regression tests for the original Go/NoGo performance calculations."""
import csv
import math
from statistics import NormalDist
import pytest
from two_camera.behavior.performance import (PERFORMANCE_CSV_HEADER, RollingPerformance,
    normalize_performance_png_filename, performance_csv_filename, write_performance_csv)

def test_metrics_wait_for_50_total_and_use_independent_20_trial_buffers():
    rolling = RollingPerformance()
    assert rolling.window_size == 20
    assert rolling.minimum_total_trials == 50

    for trial in range(1, 21):
        point = rolling.add_response(
            trial=trial, trial_type="NoGo", outcome="CorrectRejection",
            is_catch=False)
        assert point is None
    for trial in range(21, 41):
        point = rolling.add_response(
            trial=trial, trial_type="Go", outcome="Hit", is_catch=False)
        assert point is None
    for trial in range(41, 50):
        point = rolling.add_response(
            trial=trial, trial_type="Go", outcome="CatchMiss", is_catch=True)
        assert point is None

    assert rolling.total_trials_seen == 49
    assert rolling.current_go_size == 20
    assert rolling.current_nogo_size == 20
    assert rolling.points == []

    point = rolling.add_response(
        trial=50, trial_type="NoGo", outcome="CatchMiss", is_catch=True)
    assert point is not None
    assert point.trial == 50
    assert point.go_window_start_trial == 21
    assert point.go_window_end_trial == 40
    assert point.nogo_window_start_trial == 1
    assert point.nogo_window_end_trial == 20
    assert point.go_trials == 20
    assert point.nogo_trials == 20
    assert point.hit_rate_pct == 100.0
    assert point.false_alarm_rate_pct == 0.0
    expected = (
        NormalDist().inv_cdf((point.hits + 0.5) / (point.go_trials + 1))
        - NormalDist().inv_cdf(
            (point.false_alarms + 0.5) / (point.nogo_trials + 1))
    )
    assert math.isclose(point.d_prime, expected, rel_tol=1e-12)
    assert math.isfinite(point.d_prime)


def test_each_type_evicts_independently_and_catch_only_advances_display():
    rolling = RollingPerformance(window_size=20, minimum_total_trials=50)
    for trial in range(1, 21):
        rolling.add_response(
            trial=trial, trial_type="Go", outcome="Hit", is_catch=False)
    for trial in range(21, 41):
        rolling.add_response(
            trial=trial, trial_type="NoGo", outcome="FalseAlarm",
            is_catch=False)
    for trial in range(41, 50):
        rolling.add_response(
            trial=trial, trial_type="Go", outcome="CatchHit", is_catch=True)

    first = rolling.add_response(
        trial=50, trial_type="NoGo", outcome="CatchMiss", is_catch=True)
    assert first is not None
    assert first.go_window_start_trial == 1
    assert first.go_window_end_trial == 20
    assert first.nogo_window_start_trial == 21
    assert first.nogo_window_end_trial == 40

    after_go = rolling.add_response(
        trial=51, trial_type="Go", outcome="Miss", is_catch=False)
    assert after_go is not None
    assert after_go.go_window_start_trial == 2
    assert after_go.go_window_end_trial == 51
    assert after_go.nogo_window_start_trial == 21
    assert after_go.nogo_window_end_trial == 40

    after_catch = rolling.add_response(
        trial=52, trial_type="Go", outcome="CatchHit", is_catch=True)
    assert after_catch is not None
    assert after_catch.go_window_start_trial == 2
    assert after_catch.go_window_end_trial == 51
    assert after_catch.nogo_window_start_trial == 21
    assert after_catch.nogo_window_end_trial == 40

    after_nogo = rolling.add_response(
        trial=53, trial_type="NoGo", outcome="CorrectRejection",
        is_catch=False)
    assert after_nogo is not None
    assert after_nogo.go_window_start_trial == 2
    assert after_nogo.go_window_end_trial == 51
    assert after_nogo.nogo_window_start_trial == 22
    assert after_nogo.nogo_window_end_trial == 53
    assert len(rolling.points) == 4


def test_50_total_gate_displays_available_single_type_rate():
    rolling = RollingPerformance()
    for trial in range(1, 51):
        point = rolling.add_response(
            trial=trial, trial_type="Go",
            outcome="Hit" if trial > 30 else "Miss", is_catch=False)

    assert point is not None
    assert point.go_trials == 20
    assert point.hits == 20
    assert point.hit_rate_pct == 100.0
    assert point.go_window_start_trial == 31
    assert point.go_window_end_trial == 50
    assert point.nogo_trials == 0
    assert point.false_alarm_rate_pct is None
    assert point.d_prime is None


def test_50_catch_trials_reach_gate_but_have_blank_metrics():
    rolling = RollingPerformance()
    for trial in range(1, 51):
        point = rolling.add_response(
            trial=trial,
            trial_type="Go" if trial % 2 else "NoGo",
            outcome="CatchMiss",
            is_catch=True,
        )

    assert point is not None
    assert point.go_trials == 0
    assert point.nogo_trials == 0
    assert point.hit_rate_pct is None
    assert point.false_alarm_rate_pct is None
    assert point.d_prime is None
    row = point.csv_row()
    assert row[1:5] == ("", "", "", "")
    assert row[7] == ""
    assert row[10] == ""
    assert row[11] == ""


@pytest.mark.parametrize(
    "value",
    ["", "folder/plot.png", r"folder\plot.png", "plot.jpg", "bad?.png",
     "CON.png", ".png", "plot. "],
)
def test_invalid_performance_filenames(value):
    with pytest.raises(ValueError):
        normalize_performance_png_filename(value)


def test_performance_filename_pair():
    assert normalize_performance_png_filename("mouse_42") == "mouse_42.png"
    assert normalize_performance_png_filename("mouse_42.PNG") == "mouse_42.PNG"
    assert performance_csv_filename("mouse_42.png") == "mouse_42.csv"


def test_performance_csv_schema_values_and_empty_file(tmp_path):
    empty_path = tmp_path / "empty.csv"
    write_performance_csv(empty_path, [])
    with open(empty_path, newline="") as fh:
        assert list(csv.reader(fh)) == [list(PERFORMANCE_CSV_HEADER)]

    rolling = RollingPerformance(window_size=20, minimum_total_trials=50)
    for trial in range(1, 21):
        rolling.add_response(
            trial=trial, trial_type="Go", outcome="Miss", is_catch=False)
    for trial in range(21, 41):
        rolling.add_response(
            trial=trial, trial_type="NoGo", outcome="FalseAlarm",
            is_catch=False)
    for trial in range(41, 50):
        rolling.add_response(
            trial=trial, trial_type="Go", outcome="CatchMiss", is_catch=True)
    assert rolling.points == []
    rolling.add_response(
        trial=50, trial_type="NoGo", outcome="CatchMiss", is_catch=True)
    output = tmp_path / "performance.csv"
    write_performance_csv(output, rolling.points)

    with open(output, newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert tuple(rows[0].keys()) == PERFORMANCE_CSV_HEADER
    assert len(rows) == 1
    assert rows[0]["trial"] == "50"
    assert rows[0]["hit_rate_pct"] == "0.000000"
    assert rows[0]["false_alarm_rate_pct"] == "100.000000"
    assert rows[0]["go_window_start_trial"] == "1"
    assert rows[0]["go_window_end_trial"] == "20"
    assert rows[0]["nogo_window_start_trial"] == "21"
    assert rows[0]["nogo_window_end_trial"] == "40"
    assert rows[0]["go_trials"] == "20"
    assert rows[0]["nogo_trials"] == "20"
    assert len(rows[0]["d_prime"].split(".")[1]) == 6
