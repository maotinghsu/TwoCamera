from two_camera.behavior.raster import raster_geometry


def event(trial, state, timestamp):
    return dict(trial=trial, state=state, t=timestamp)


def test_trials_align_to_iti_and_licks_overlay_unbroken_phase_bars():
    states = [event(1, "ITI", 100), event(1, "Lick", 101), event(1, "Go", 103),
              event(1, "Lick", 103.2), event(1, "Hit", 103.2),
              event(2, "ITI", 107), event(2, "Go", 110), event(2, "Miss", 111)]
    result = dict(states=states, elapsed_s=120, trial_bounds={
        1: dict(start=100, end=103.3), 2: dict(start=107, end=111)})
    spans, points = raster_geometry(result)
    assert spans["ITI"] == [(0, 3, 1), (0, 3, 2)]
    assert points["Go"] == [(3, 1), (3, 2)]
    assert points["Lick"] == [(1, 1), (103.2 - 100, 1)]
    assert spans["Go"] == [(3, 103.2 - 100, 1), (3, 4, 2)]
    assert "Lick" not in spans
    assert "Miss" not in spans  # Instantaneous outcome remains a vertical mark.
    assert points["Miss"] == [(4, 2)]
    assert spans["Hit"] == [(103.2 - 100, 103.3 - 100, 1)]
    assert states[0]["t"] == 100  # Never rewrite the session clock.


def test_active_state_grows_until_trial_end_and_ignores_recording_tail():
    result = dict(states=[event(1, "ITI", 10), event(1, "Tone", 13)],
                  trial_bounds={1: dict(start=10, end=None)}, elapsed_s=13.2)
    assert raster_geometry(result)[0]["Tone"] == [(3, 13.2 - 10, 1)]
    result["elapsed_s"] = 13.5
    assert raster_geometry(result)[0]["Tone"] == [(3, 3.5, 1)]
    result["trial_bounds"][1]["end"] = 13.5
    result["elapsed_s"] = 20
    assert raster_geometry(result)[0]["Tone"] == [(3, 3.5, 1)]


def test_long_trial_retains_iti_anchor_after_event_buffer_truncation():
    result = dict(states=[event(15, "Lick", 302), event(15, "Tone", 305)],
                  trial_bounds={"15": dict(start=300, end=306)}, elapsed_s=308)
    spans, points = raster_geometry(result)
    assert points["Lick"] == [(2, 15)]
    assert spans["Tone"] == [(5, 6, 15)]
    result.pop("trial_bounds")
    assert raster_geometry(result) == ({}, {})


def test_timeout_ends_at_penalty_marker_and_manual_reward_does_not_split_it():
    result = dict(states=[event(1, "ITI", 10), event(1, "NoGo", 11),
        event(1, "Lick", 11.5), event(1, "FalseAlarm", 11.5),
        event(1, "ManualReward", 12), event(1, "Penalty", 13.5)],
        trial_bounds={1: dict(start=10, end=13.5)}, elapsed_s=15)
    spans, points = raster_geometry(result)
    assert spans["FalseAlarm"] == [(1.5, 3.5, 1)]
    assert points["Penalty"] == [(3.5, 1)]
    assert points["ManualReward"] == [(2, 1)]
    assert "ManualReward" not in spans
