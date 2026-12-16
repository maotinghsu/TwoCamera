import dataclasses
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtGui, QtWidgets
from two_camera.gui import MainWindow
from two_camera.controller import RecordingController, ControllerState
from two_camera.settings import RecorderSettings, load_settings, PROGRAM_LABELS
from two_camera.behavior.performance import RollingPerformance, write_performance_csv
from .test_controller import FakeCapture, FakeHarp


def test_behavioral_gui_settings_results_resizing_and_exports(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    if not QtGui.QFontDatabase.families():
        QtGui.QFontDatabase.addApplicationFont("C:/Windows/Fonts/arial.ttf")
        app.setFont(QtGui.QFont("Arial", 9))
    settings = RecorderSettings()
    settings = dataclasses.replace(settings, piezo=dataclasses.replace(settings.piezo, enabled=False),
        auditory_protocols={"Chords": "2:8, 3:8"})
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp)
    window = MainWindow(controller=controller, initial_settings=settings,
        settings_path=tmp_path / "settings.json", layout_path_override=tmp_path / "layout.json")
    try:
        window.show()
        for program in ("gonogo", "aud_response"):
            window._program.setCurrentIndex(window._program.findData(program))
            app.processEvents()
            assert window._piezo_box.isChecked()
            window._piezo_box.setChecked(False)
            assert window._piezo_box.isChecked()
            assert window._behavior_editors[program].isVisible()
            assert window._behavior_dashboard.isVisible()
            assert window._test_reward_button.isVisible()
            assert window._do2_enabled.isHidden() and not window._do3_enabled.isHidden()
            assert window._trial_box.isHidden()
            assert window._data_root.parentWidget().isHidden()
            editor = window._behavior_editors[program]
            editor.fields["reward_pulse_period_ms"].setText("17" if program == "gonogo" else "23")
            editor.fields["subject_id"].setText(program + "-subject")
            if program == "aud_response":
                editor.protocol.setCurrentText("Chords")
                editor._select_protocol()
                assert editor.value().sound_spec == "2:8, 3:8"
            collected = window._collect_settings()
            assert collected.cameras == settings.cameras
            assert collected.save_video == settings.save_video
            window._apply_state(ControllerState.STARTING_RECORDING)
            assert window._stop_record_button.isEnabled()
            window._apply_state(ControllerState.RECORDING)
            assert not editor.isEnabled()
            assert window._stop_record_button.isEnabled()
            window._apply_state(ControllerState.IDLE)
        collected = window._collect_settings()
        assert collected.gonogo.reward_pulse_period_ms == 17
        assert collected.aud_response.reward_pulse_period_ms == 23
        window._program.setCurrentIndex(window._program.findData("gonogo"))
        metrics = RollingPerformance()
        for trial in range(1, 81):
            go = trial % 2 == 0
            metrics.add_response(trial=trial, trial_type="Go" if go else "NoGo", is_catch=False,
                outcome=("Hit" if trial % 10 else "Miss") if go else ("FalseAlarm" if trial % 9 == 0 else "CorrectRejection"))
        result = dict(program="gonogo", completed_trials=80, current_trial=80, state="completed",
            counts={"Hit": 32, "Miss": 8, "CorrectRejection": 35, "FalseAlarm": 5}, manual_rewards=3,
            performance=[dataclasses.asdict(p) for p in metrics.points],
            states=[dict(trial=n, state=s, t=n * 3 + offset) for n in range(1, 10)
                for s, offset in (("ITI", 0), ("Go", 1), ("Lick", 1.2), ("Hit", 1.2))],
            performance_csv=str(tmp_path / "performance_metrics.csv"),
            performance_png=str(tmp_path / "performance_metrics.png"))
        write_performance_csv(tmp_path / "performance_metrics.csv", metrics.points)
        window._behavior_dashboard.show_result(result)
        window._behavior_dashboard.tabs.setCurrentIndex(1)
        app.processEvents()
        window._behavior_dashboard.export_performance(result)
        assert QtGui.QImage(result["performance_png"]).width() == 1400
        controller._set_state(ControllerState.RECORDING)
        window._program_status.setText("Go/NoGo: trial 80; 32 rewarded Hits")
        window._error.setText("Example error: Piezo stream stalled for one second")
        for size, name in (((1450, 1000), "normal"), ((960, 720), "small")):
            window.resize(*size)
            app.processEvents()
            app.processEvents()
            assert window.size() == QtCore.QSize(*size)
            for button in (window._stop_record_button, window._finish_trial_button, window._manual_reward_button,
                           window._program_status, window._error):
                rect = QtCore.QRect(button.mapTo(window, QtCore.QPoint()), button.size())
                assert window.rect().contains(rect)
            assert window._session_scroll.verticalScrollBar().maximum() > 0
            assert window.grab().save(str(tmp_path / f"behavior-{name}.png"))
        controller._set_state(ControllerState.IDLE)
        window._program.setCurrentIndex(window._program.findData("alignment"))
        assert not window._piezo_box.isChecked()
        assert window._data_root.parentWidget().isVisible()
        assert window._behavior_dashboard.isHidden()
        assert PROGRAM_LABELS["alignment"] == "Acute infusion"
        assert PROGRAM_LABELS["p1"] == "Acute infusion + Whisker Stimulus"
        assert PROGRAM_LABELS["sound"] == "Acute infusion + Sound"
    finally:
        window.close()
        app.processEvents()
    persisted = load_settings(tmp_path / "settings.json")
    assert persisted.gonogo.subject_id == "gonogo-subject"
    assert persisted.aud_response.subject_id == "aud_response-subject"
    assert persisted.auditory_protocols == {"Chords": "2:8, 3:8"}


def test_invalid_import_values_remain_visible_until_corrected(tmp_path):
    from two_camera.behavior_gui import BehavioralEditor
    from two_camera.behavior_settings import GoNoGoSettings
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    editor = BehavioralEditor(GoNoGoSettings.from_dict({"number_of_trials": "not an integer"}))
    assert "number_of_trials" in editor.note.text()
    assert editor.value().validate()
    editor.fields["number_of_trials"].setText("12")
    assert not editor.value().validate()
    editor.close()


def test_auditory_live_counts_refresh_during_same_tone():
    from two_camera.behavior_gui import BehavioralDashboard
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    dashboard = BehavioralDashboard()
    result = dict(program="aud_response", current_trial=1, completed_trials=0, state="Tone",
                  counts={"Sound 2": 0, "Sound 3": 0})
    dashboard.show_result(result)
    assert "Sound 2: 0" in dashboard.counts.text()
    dashboard.show_result({**result, "counts": {"Sound 2": 1, "Sound 3": 0}})
    assert "Sound 2: 1" in dashboard.counts.text()
    assert "Sound 3: 0" in dashboard.counts.text()
    dashboard.close()
    app.processEvents()


def test_raster_bars_lick_overlay_live_growth_and_rendering(tmp_path):
    from two_camera.behavior_gui import BehavioralDashboard
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    if not QtGui.QFontDatabase.families():
        QtGui.QFontDatabase.addApplicationFont("C:/Windows/Fonts/arial.ttf")
        app.setFont(QtGui.QFont("Arial", 9))
    dashboard = BehavioralDashboard()
    states, bounds = [], {}
    for trial in range(1, 13):
        origin = 100 + trial * 10
        stimulus = "Go" if trial % 2 else "NoGo"
        outcome = ("Hit" if trial % 3 else "Miss") if stimulus == "Go" else (
            "FalseAlarm" if trial % 4 else "CorrectRejection")
        phases = [("ITI", 0), ("Lick", 1.1), (stimulus, 3), ("Lick", 3.2), (outcome, 3.2)]
        if outcome == "FalseAlarm":
            phases += [("Penalty", 5.2)]
        states.extend(dict(trial=trial, state=name, t=origin + t) for name, t in phases)
        bounds[trial] = dict(start=origin, end=origin + (5.2 if outcome == "FalseAlarm" else 3.3))
    result = dict(program="gonogo", states=states, trial_bounds=bounds, elapsed_s=230,
                  current_trial=12, completed_trials=12, state="completed")
    try:
        dashboard.show_result(result)
        shown_trials = list(range(3, 13))
        assert dashboard.state_items["ITI"].opts["y"] == shown_trials
        assert dashboard.state_items["ITI"].opts["x0"] == [0] * 10
        assert dashboard.state_items["ITI"].opts["x1"] == [3] * 10
        assert dashboard.raster.getAxis("left")._tickLevels == [[(n, str(n)) for n in shown_trials]]
        assert "Lick" not in dashboard.state_items
        lick = dashboard.event_items["Lick"]
        assert lick.opts["symbol"] == "o"
        assert dashboard.event_items["Hit"].opts["symbol"] == "|"
        assert lick.zValue() > dashboard.state_items["ITI"].zValue()
        assert list(lick.getData()[1]) == [n for n in shown_trials for _ in range(2)]
        for size, name in (((1100, 600), "normal"), ((700, 360), "small")):
            dashboard.resize(*size)
            dashboard.show()
            app.processEvents()
            app.processEvents()
            assert dashboard.grab().save(str(tmp_path / f"raster-{name}.png"))
        live = dict(program="aud_response", current_trial=1, completed_trials=0, state="ITI",
                    states=[dict(trial=1, state="ITI", t=30)], elapsed_s=31)
        dashboard.show_result(live)
        assert dashboard.state_items["ITI"].opts["x1"] == [1]
        assert dashboard.raster.getAxis("left")._tickLevels == [[(1, "1")]]
        rebuilds_before = dashboard._full_rebuild_count
        # Advancing elapsed_s within the same open state uses the active-bar fast path
        dashboard.show_result({**live, "elapsed_s": 32})
        assert dashboard.state_items["ITI"].opts["x1"] == [2]
        assert dashboard._full_rebuild_count == rebuilds_before
        dashboard.show_result({**live, "elapsed_s": 32.5})
        assert dashboard.state_items["ITI"].opts["x1"] == [2.5]
        assert dashboard._full_rebuild_count == rebuilds_before
        # Structural change (new lick event) triggers a full rebuild
        dashboard.show_result({
            **live,
            "states": [
                dict(trial=1, state="ITI", t=30),
                dict(trial=1, state="Lick", t=32.1),
            ],
            "elapsed_s": 32.5,
        })
        assert dashboard._full_rebuild_count == rebuilds_before + 1
    finally:
        dashboard.close()
        app.processEvents()
