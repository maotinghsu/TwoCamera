from __future__ import annotations

import dataclasses
import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtWidgets, QtGui

from two_camera.controller import ControllerState, RecordingController
from two_camera.gui import MainWindow
from two_camera.settings import RecorderSettings, load_settings
from two_camera.settings import (PROGRAM_ALIGNMENT, PROGRAM_P1, PROGRAM_SOUND,
                                 PROGRAM_RANDOM_REWARD, TrialSettings)

from .test_controller import FakeCapture, FakeHarp, wait_state


def test_program_dropdown_profiles_visibility_persistence_and_resizing(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    # Windows offscreen Qt does not discover system fonts automatically.
    if not QtGui.QFontDatabase.families():
        QtGui.QFontDatabase.addApplicationFont("C:/Windows/Fonts/arial.ttf")
        app.setFont(QtGui.QFont("Arial", 9))
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp)
    settings = dataclasses.replace(RecorderSettings(), do2_enabled=True, duration_s=60)
    window = MainWindow(controller=controller, initial_settings=settings,
                        settings_path=tmp_path / "settings.json", layout_path_override=tmp_path / "layout.json")
    try:
        window.show()
        app.processEvents()
        assert window._program.count() == 4
        assert window._trial_box.isHidden()
        window._program.setCurrentIndex(window._program.findData(PROGRAM_P1))
        app.processEvents()
        assert not window._p1_box.isHidden() and window._sound_box.isHidden()
        assert not window._duration_widget.isEnabled()
        assert window._do2_single_delay.isHidden()
        assert window._test_sound_button.isHidden()
        assert window._trial_delay.value() == 30 and window._post_trial.value() == 5
        window._trial_count.setValue(7)
        window._syringe_offset.setValue(-2)
        window._do2_single_width.setValue(0.4)
        window._p1_width.setValue(120)
        window._program.setCurrentIndex(window._program.findData(PROGRAM_SOUND))
        assert window._p1_box.isHidden() and not window._sound_box.isHidden()
        assert window._test_p1_button.isHidden()
        assert window._trial_count.value() == 1
        window._trial_count.setValue(3)
        window._sound_id.setValue(30)
        window._do2_single_width.setValue(0.8)
        window._program.setCurrentIndex(window._program.findData(PROGRAM_P1))
        assert window._trial_count.value() == 7
        assert window._syringe_offset.value() == -2
        assert window._do2_single_width.value() == 0.4
        window._apply_state(ControllerState.RECORDING)
        assert not window._program.isEnabled()
        assert not window._test_p1_button.isEnabled()
        assert not window._test_sound_button.isEnabled()
        assert window._stop_record_button.isEnabled()
        window._apply_state(ControllerState.IDLE)
        window.resize(1100, 720)
        window._main_splitter.setSizes([220, 240])
        app.processEvents()
        assert window._session_scroll.verticalScrollBar().maximum() > 0
        assert window._stop_record_button.isVisible() and window._error.isVisible()
        window.grab().save(str(tmp_path / "p1-gui.png"))
        window._program.setCurrentIndex(window._program.findData(PROGRAM_SOUND))
        app.processEvents()
        window.grab().save(str(tmp_path / "sound-gui.png"))
        window.resize(1450, 900)
        window._main_splitter.setSizes([510, 230])
        window._session_scroll.verticalScrollBar().setValue(window._session_scroll.verticalScrollBar().maximum())
        app.processEvents()
        window.grab().save(str(tmp_path / "sound-controls.png"))
        collected = window._collect_settings()
        assert collected.sound_trials.total_trials == 3
        assert collected.p1_trials.total_trials == 7
        assert collected.p1_trials.syringe_width_s == 0.4
        assert collected.sound_trials.syringe_width_s == 0.8
        assert collected.do2_single_width_s == 15
        assert collected.duration_s == 60
        assert controller.state == ControllerState.IDLE  # Switching never starts hardware.
    finally:
        window.close()
        app.processEvents()
    restored = load_settings(tmp_path / "settings.json")
    assert restored == collected
    controller2 = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp)
    window2 = MainWindow(controller=controller2, initial_settings=restored,
                         settings_path=tmp_path / "settings.json", layout_path_override=tmp_path / "layout.json")
    try:
        assert window2._program.currentData() == PROGRAM_SOUND
        assert window2._trial_count.value() == 3
        window2._program.setCurrentIndex(window2._program.findData(PROGRAM_ALIGNMENT))
        assert window2._duration_widget.isEnabled()
        assert window2._do2_single_width.value() == 15
    finally:
        window2.close()
        app.processEvents()


def test_program_test_buttons_use_displayed_values_only(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    class TestController(RecordingController):
        def __init__(self):
            super().__init__(camera_factory=FakeCapture, harp_factory=FakeHarp)
            self.calls = []
        def test_p1_pulse(self, port, width):
            self.calls.append(("p1", port, width))
            return True
        def test_sound(self, port, sound_id, duration_s, *, behavior_port):
            self.calls.append(("sound", port, sound_id, duration_s, behavior_port))
            return True
    controller = TestController()
    window = MainWindow(controller=controller, initial_settings=RecorderSettings(),
                        settings_path=tmp_path / "settings.json", layout_path_override=tmp_path / "layout.json")
    try:
        window._program.setCurrentIndex(window._program.findData(PROGRAM_P1))
        window._p1_width.setValue(50)
        window._test_p1_button.click()
        window._program.setCurrentIndex(window._program.findData(PROGRAM_SOUND))
        window._sound_id.setValue(12)
        window._sound_duration.setValue(0.3)
        window._test_sound_button.click()
        assert controller.calls == [("p1", "COM5", 0.05), ("sound", "COM3", 12, 0.3, "COM5")]
        assert not window._do2_enabled.isChecked()
    finally:
        window.close()
        app.processEvents()


def test_random_reward_gui_profiles_controls_and_test_button(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    class TestController(RecordingController):
        def __init__(self):
            super().__init__(camera_factory=FakeCapture, harp_factory=FakeHarp)
            self.calls = []
        def test_delivery_pulse(self, port, width, *, channel):
            self.calls.append((port, width, channel))
            return True
    controller = TestController()
    settings = dataclasses.replace(RecorderSettings(), duration_s=60,
                                   do2_enabled=False, do3_enabled=False)
    window = MainWindow(controller=controller, initial_settings=settings,
                        settings_path=tmp_path / "settings.json", layout_path_override=tmp_path / "layout.json")
    try:
        window.show()
        window._program.setCurrentIndex(window._program.findData(PROGRAM_RANDOM_REWARD))
        app.processEvents()
        assert window._program.currentText() == "Random reward/infusion"
        assert not window._duration_widget.isEnabled()
        assert window._reward_box.isVisible() and window._trial_box.isVisible()
        assert window._do2_enabled.isHidden() and window._do3_enabled.isHidden()
        assert window._do3_width.isHidden() and window._do3_interval.isHidden()
        assert window._syringe_offset.isHidden() and window._do2_single_width.isHidden()
        assert window._test_do2_button.isHidden() and window._test_do3_button.isHidden()
        assert window._reward_p0_width.isVisible() and window._reward_do2_width.isHidden()
        assert window._reward_p0_width.value() == 100
        assert window._reward_do2_width.value() == 15
        window._trial_count.setValue(7)
        window._trial_delay.setValue(0)
        window._post_trial.setValue(0)
        window._reward_p0_width.setValue(123)
        window._test_delivery_button.click()
        window.grab().save(str(tmp_path / "reward-p0.png"))
        window._reward_output.setCurrentIndex(window._reward_output.findData("do2"))
        assert window._reward_p0_width.isHidden() and window._reward_do2_width.isVisible()
        window._reward_do2_width.setValue(2.345)
        window._test_delivery_button.click()
        app.processEvents()
        window.grab().save(str(tmp_path / "reward-do2.png"))
        assert controller.calls == [("COM5", 0.123, 0), ("COM5", 2.345, 2)]
        window._program.setCurrentIndex(window._program.findData(PROGRAM_P1))
        assert window._trial_count.value() == 1
        window._program.setCurrentIndex(window._program.findData(PROGRAM_ALIGNMENT))
        assert window._duration_widget.isEnabled() and window._duration_enabled.isChecked()
        assert window._do2_single_width.value() == 15
        window._program.setCurrentIndex(window._program.findData(PROGRAM_RANDOM_REWARD))
        assert window._trial_count.value() == 7 and window._reward_output.currentData() == "do2"
        assert window._reward_p0_width.value() == 123 and window._reward_do2_width.value() == 2.345
        collected = window._collect_settings()
        assert not collected.validate()
        assert collected.duration_s == 60 and not collected.do2_enabled and not collected.do3_enabled
        window._apply_state(ControllerState.RECORDING)
        assert not window._reward_output.isEnabled() and not window._test_delivery_button.isEnabled()
        window._apply_state(ControllerState.IDLE)
        window._on_recording_stopped({"duration_s": 1, "program": PROGRAM_RANDOM_REWARD,
            "trials": {"program": PROGRAM_RANDOM_REWARD, "completed_trials": 7, "total_trials": 7,
                       "state": "completed"},
            "do3": {"enabled": True, "marker_mode": False, "pulse_counts": {"single": 7}, "pulse_total": 7}})
        assert "missing start or stop" not in window._error.text()
        assert "7/7" in window._program_status.text()
    finally:
        window.close()
        app.processEvents()
    restored = load_settings(tmp_path / "settings.json")
    assert restored == collected
    controller2 = TestController()
    window2 = MainWindow(controller=controller2, initial_settings=restored,
                         settings_path=tmp_path / "settings.json", layout_path_override=tmp_path / "layout.json")
    try:
        assert window2._program.currentData() == PROGRAM_RANDOM_REWARD
        assert window2._reward_output.currentData() == "do2"
        assert window2._trial_count.value() == 7
        window2._reward_output.setCurrentIndex(window2._reward_output.findData("p0"))
        assert window2._reward_p0_width.value() == 123
    finally:
        window2.close()
        app.processEvents()


def test_main_window_contains_setup_preview_and_recording_controls(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    settings = dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path),
        subject_id="test",
        session_name="gui",
    )
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
    )
    window = MainWindow(
        controller=controller,
        initial_settings=settings,
        settings_path=tmp_path / "settings.json",
        layout_path_override=tmp_path / "layout.json",
    )
    window.show()
    app.processEvents()

    assert window.centralWidget() is not None
    assert set(window._views) == {0, 1}
    assert window._preview_button.text() == "Start Preview"
    assert window._record_button.text() == "Start task"
    assert window._stop_record_button.text() == "Stop task"
    assert window._test_do2_button.text() == "Test DO2 Pulse"
    assert not window._do2_enabled.isChecked()
    assert window._do3_enabled.isChecked()
    assert window._test_do3_button.text() == "Test DO3 Pulse"
    assert window._do3_width.value() == 100
    assert window._do3_interval.value() == 10.0
    assert window._do3_width.isEnabled()
    assert not window._do2_single_delay.isEnabled()
    assert window._do2_single_delay.value() == 30.0
    assert window._do2_single_width.value() == 15.0
    assert window._piezo_box.isChecked()
    assert window._top_splitter.count() == 3
    assert window._preview_splitter.count() == 2
    assert window._main_splitter.count() == 2
    assert window._top_splitter.handleWidth() == 8
    assert window._preview_splitter.handleWidth() == 8
    assert window._main_splitter.handleWidth() == 8
    collected = window._collect_settings()
    assert not collected.do2_enabled
    assert collected.do3_enabled
    assert collected.do3_pulse_width_ms == 100
    assert collected.do3_interval_s == 10.0
    assert collected.piezo.enabled is True
    assert len([widget for widget in app.topLevelWidgets() if widget.isVisible()]) == 1

    window.close()
    app.processEvents()


def test_piezo_selection_and_splitter_layout_persist(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    settings = dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path),
    )
    layout_file = tmp_path / "layout.json"
    settings_file = tmp_path / "settings.json"
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
    )
    window = MainWindow(
        controller=controller,
        initial_settings=settings,
        settings_path=settings_file,
        layout_path_override=layout_file,
    )
    window.resize(1200, 800)
    window.show()
    app.processEvents()
    window._piezo_box.setChecked(False)
    assert window._collect_settings().piezo.enabled is False
    window._top_splitter.setSizes([250, 500, 390])
    window._preview_splitter.setSizes([430, 710])
    window._main_splitter.setSizes([310, 350])
    app.processEvents()
    expected = {
        "upper": window._top_splitter.sizes(),
        "previews": window._preview_splitter.sizes(),
        "main": window._main_splitter.sizes(),
    }
    window._save_layout()
    payload = json.loads(layout_file.read_text())
    assert payload["version"] == MainWindow.LAYOUT_VERSION
    window.close()
    app.processEvents()

    controller2 = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
    )
    window2 = MainWindow(
        controller=controller2,
        initial_settings=settings,
        settings_path=settings_file,
        layout_path_override=layout_file,
    )
    window2.show()
    app.processEvents()
    for actual, wanted in (
        (window2._top_splitter.sizes(), expected["upper"]),
        (window2._preview_splitter.sizes(), expected["previews"]),
        (window2._main_splitter.sizes(), expected["main"]),
    ):
        assert len(actual) == len(wanted)
        actual_total = sum(actual)
        wanted_total = sum(wanted)
        assert all(
            abs(a / actual_total - b / wanted_total) <= 0.08
            for a, b in zip(actual, wanted)
        )

    available = app.primaryScreen().availableGeometry()
    recovered = MainWindow._clamp_window_rect(
        available.translated(100_000, 100_000)
    )
    assert available.contains(recovered)
    window2.close()
    app.processEvents()


def test_corrupt_layout_uses_balanced_defaults(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    layout_file = tmp_path / "layout.json"
    layout_file.write_text("{not valid json", encoding="utf-8")
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
    )
    window = MainWindow(
        controller=controller,
        initial_settings=RecorderSettings(),
        settings_path=tmp_path / "settings.json",
        layout_path_override=layout_file,
    )
    window.show()
    app.processEvents()

    upper = window._top_splitter.sizes()
    assert len(upper) == 3
    assert all(size > 0 for size in upper)
    assert max(upper) / min(upper) < 2.0
    window.close()
    app.processEvents()


@pytest.mark.parametrize("channel, width", [(2, 2.5), (3, 0.125)])
def test_gui_test_button_uses_named_output_width_even_unchecked(tmp_path, channel, width):
    from .test_controller import FakePulseTester

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    settings = dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path),
        do2_enabled=False, do3_enabled=False,
        do3_pulse_width_ms=125,
        do2_single_width_s=2.5,
    )
    FakePulseTester.instances.clear()
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
        pulse_test_factory=FakePulseTester,
    )
    window = MainWindow(
        controller=controller,
        initial_settings=settings,
        settings_path=tmp_path / "settings.json",
        layout_path_override=tmp_path / "layout.json",
    )
    window.show()
    app.processEvents()

    getattr(window, f"_test_do{channel}_button").click()
    wait_state(controller, ControllerState.IDLE)
    app.processEvents()

    assert FakePulseTester.instances[-1].port == "COM5"
    assert FakePulseTester.instances[-1].width_s == width
    assert FakePulseTester.instances[-1].channel == channel
    assert "completed" in window._status.text().lower()

    window.close()
    app.processEvents()


def test_gui_selects_and_persists_single_pulse_controls(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    settings = dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path),
        do2_enabled=True, do3_enabled=False,
        do2_single_delay_s=45.5,
        do2_single_width_s=12.25,
    )
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
    )
    window = MainWindow(
        controller=controller,
        initial_settings=settings,
        settings_path=tmp_path / "settings.json",
        layout_path_override=tmp_path / "layout.json",
    )
    window.show()
    app.processEvents()

    assert window._do2_enabled.isChecked()
    assert not window._do3_enabled.isChecked()
    assert not window._do3_width.isEnabled()
    assert not window._do3_interval.isEnabled()
    assert window._do2_single_delay.isEnabled()
    assert window._do2_single_width.isEnabled()
    collected = window._collect_settings()
    assert collected.do2_enabled
    assert not collected.do3_enabled
    assert collected.do2_single_delay_s == 45.5
    assert collected.do2_single_width_s == 12.25
    window._do3_enabled.setChecked(True)
    assert window._do3_width.isEnabled()
    window._do3_width.setValue(120)
    window._do3_interval.setValue(12)

    window.close()
    app.processEvents()
    saved = load_settings(tmp_path / "settings.json")
    assert saved.do2_enabled and saved.do3_enabled
    assert saved.do3_pulse_width_ms == 120
    assert saved.do3_interval_s == 12
    assert saved.do2_single_delay_s == 45.5
    assert saved.do2_single_width_s == 12.25


def test_window_close_during_recording_sends_final_do3_and_releases(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    settings = dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path),
        subject_id="test",
        session_name="close",
    )
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
    )
    window = MainWindow(
        controller=controller,
        initial_settings=settings,
        settings_path=tmp_path / "settings.json",
        layout_path_override=tmp_path / "layout.json",
    )
    window.show()
    window._start_recording()
    wait_state(controller, ControllerState.RECORDING)

    window.close()
    app.processEvents()

    harp = FakeHarp.instances[-1]
    assert not window.isVisible()
    assert harp.calls[-3:] == [("outputs_stop", True), "stop", "close"]
    summary_path = next(tmp_path.rglob("recording_summary.json"))
    summary = json.loads(summary_path.read_text())
    assert summary["result"] == "application_closed"
    assert summary["do3"]["pulse_counts"]["stop"] == 1


def test_window_close_before_single_delay_emits_no_final_marker(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    settings = dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path),
        subject_id="test",
        session_name="single_close",
        do2_enabled=True, do3_enabled=False,
        do2_single_delay_s=30.0,
        do2_single_width_s=15.0,
    )
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
    )
    window = MainWindow(
        controller=controller,
        initial_settings=settings,
        settings_path=tmp_path / "settings.json",
        layout_path_override=tmp_path / "layout.json",
    )
    window.show()
    window._start_recording()
    wait_state(controller, ControllerState.RECORDING)

    window.close()
    app.processEvents()

    harp = FakeHarp.instances[-1]
    assert not window.isVisible()
    assert harp.calls[-3:] == [("outputs_stop", True), "stop", "close"]
    summary_path = next(tmp_path.rglob("recording_summary.json"))
    summary = json.loads(summary_path.read_text())
    assert summary["result"] == "application_closed"
    assert summary["do2"]["enabled"] is True
    assert summary["do3"]["enabled"] is False
    assert summary["do2"]["single_status"] == "not_reached"


def test_stop_button_and_output_specific_final_warnings(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp)
    window = MainWindow(
        controller=controller,
        initial_settings=dataclasses.replace(RecorderSettings(), data_root=str(tmp_path)),
        settings_path=tmp_path / "settings.json",
        layout_path_override=tmp_path / "layout.json",
    )
    try:
        window.show()
        app.processEvents()
        window._record_button.click()
        wait_state(controller, ControllerState.RECORDING)
        app.processEvents()
        assert not window._test_do2_button.isEnabled()
        assert not window._test_do3_button.isEnabled()
        window._stop_record_button.click()
        wait_state(controller, ControllerState.IDLE)
        app.processEvents()
        for selected in (False, True):
            window._on_recording_stopped({
                "do2": {"enabled": True, "single_status": "not_reached"},
                "do3": {"enabled": selected, "pulse_counts": {}},
            })
            assert "DO2 syringe: not reached" in window._status.text()
            assert ("missing start or stop" in window._error.text()) is selected
        assert window._test_do2_button.isEnabled()
        assert window._test_do3_button.isEnabled()
    finally:
        window.close()
        app.processEvents()


def test_task_camera_mode_persists_locks_and_distinguishes_triggered_preview(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp)
    settings = dataclasses.replace(RecorderSettings(), data_root=str(tmp_path), save_video=False)
    window = MainWindow(controller=controller, initial_settings=settings,
                        settings_path=tmp_path / "settings.json", layout_path_override=tmp_path / "layout.json")
    try:
        window.show()
        app.processEvents()
        assert window._camera_mode.currentText() == "Preview only"
        assert window._camera_mode.isEnabled()
        for card in window._camera_controls.values():
            card.enabled.setChecked(False)
        assert not window._camera_mode.isEnabled()
        assert window._camera_mode.currentData() is False
        window._camera_controls[0].enabled.setChecked(True)
        assert window._camera_mode.isEnabled()
        for program in (PROGRAM_P1, PROGRAM_SOUND, PROGRAM_RANDOM_REWARD, PROGRAM_ALIGNMENT):
            window._program.setCurrentIndex(window._program.findData(program))
            assert window._collect_settings().save_video is False
        window._record_button.click()
        wait_state(controller, ControllerState.RECORDING)
        app.processEvents()
        assert not window._camera_mode.isEnabled()
        assert "RUNNING" in window._recording_indicator.text()
        assert "PREVIEW ONLY" in window._recording_indicator.text()
        assert FakeCapture.instances[-1].save_video is False
        controller.capture_snapshot = lambda: {0: {
            "captured": 25, "saved": 0, "set_fps": 200, "fps_camera": 200,
            "fps_host": 200, "mode": "preview", "triggered": True, "save_video": False,
        }}
        window._refresh()
        assert "PASS" in window._metrics[0].text()
        assert "FREE-RUN" not in window._metrics[0].text()
        assert "no video saved" in window._metrics[0].text()
        app.processEvents()
        window.grab().save(str(tmp_path / "task-preview-only.png"))
        window._stop_record_button.click()
        wait_state(controller, ControllerState.IDLE)
        app.processEvents()
        assert window._camera_mode.isEnabled()
        assert "preview only" in window._status.text()
        assert "no video saved" in window._status.text()
        window._on_recording_stopped({"save_video": False,
            "cameras": {0: {"captured": 10, "saved": 0}}, "harp_pulse_counts": {0: 0}})
        assert "Camera frames arrived" in window._error.text()
        assert "Video was saved" not in window._error.text()
    finally:
        window.close()
        app.processEvents()
    assert load_settings(tmp_path / "settings.json").save_video is False
