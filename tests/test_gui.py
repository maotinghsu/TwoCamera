from __future__ import annotations

import dataclasses
import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtWidgets, QtGui, QtCore

from two_camera.controller import ControllerState, RecordingController
from two_camera.gui import MainWindow
from two_camera.settings import RecorderSettings, load_settings
from two_camera.settings import (PROGRAM_ALIGNMENT, PROGRAM_P1, PROGRAM_SOUND,
                                 PROGRAM_RANDOM_REWARD, SOUND_DO3_MARKERS, SOUND_DO3_SOUND,
                                 SOUND_ORDER_ALTERNATING, TrialSettings)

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
        assert window._program.count() == 7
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
        assert window._reward_shortcut.context() == QtCore.Qt.ApplicationShortcut
        window._apply_state(ControllerState.IDLE)
        window.resize(1100, 720)
        window.resizeDocks([window._docks["session"], window._docks["camera0"]], [220, 240], QtCore.Qt.Vertical)
        app.processEvents()
        assert window._session_scroll.verticalScrollBar().maximum() > 0
        assert window._stop_record_button.isVisible() and window._error.isVisible()
        window.grab().save(str(tmp_path / "p1-gui.png"))
        window._program.setCurrentIndex(window._program.findData(PROGRAM_SOUND))
        app.processEvents()
        window.grab().save(str(tmp_path / "sound-gui.png"))
        window.resize(1450, 900)
        window.resizeDocks([window._docks["session"], window._docks["camera0"]], [510, 230], QtCore.Qt.Vertical)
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
        def test_sound(self, port, sound_id, duration_s, *, behavior_port, mirror_do3=False):
            self.calls.append(("sound", port, sound_id, duration_s, behavior_port, mirror_do3))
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
        window._control_sound_id.setValue(14)
        window._control_sound_duration.setValue(0.5)
        window._test_control_sound_button.click()
        window._sound_do3_mode.setCurrentIndex(window._sound_do3_mode.findData(SOUND_DO3_SOUND))
        window._test_sound_button.click()
        window._test_control_sound_button.click()
        assert controller.calls == [
            ("p1", "COM5", 0.05),
            ("sound", "COM3", 12, 0.3, "COM5", False),
            ("sound", "COM3", 14, 0.5, "COM5", False),
            ("sound", "COM3", 12, 0.3, "COM5", True),
            ("sound", "COM3", 14, 0.5, "COM5", True),
        ]
        assert not window._do2_enabled.isChecked()
    finally:
        window.close()
        app.processEvents()


def test_sound_control_and_do3_mode_gui_visibility_persistence_and_status(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp)
    window = MainWindow(controller=controller, initial_settings=RecorderSettings(),
                        settings_path=tmp_path / "settings.json", layout_path_override=tmp_path / "layout.json")
    try:
        window.show()
        app.processEvents()
        # In alignment program, _sound_do3_mode is hidden.
        assert window._sound_do3_mode.isHidden()
        assert window._do3_enabled.text() == "DO3 — Recording markers"
        window._program.setCurrentIndex(window._program.findData(PROGRAM_SOUND))
        app.processEvents()
        assert not window._sound_do3_mode.isHidden()
        assert window._sound_do3_mode.currentData() == SOUND_DO3_MARKERS
        assert not window._do3_width.isHidden() and not window._do3_interval.isHidden()
        assert not window._test_sound_button.isHidden()
        assert not window._test_control_sound_button.isHidden()
        assert window._test_sound_button.text() == "Test Sound"
        assert window._test_control_sound_button.text() == "Test Control Sound"
        assert not window._control_sound_id.isEnabled()
        assert not window._control_sound_duration.isEnabled()
        assert not window._control_sound_trials.isEnabled()
        assert not window._sound_trial_order.isEnabled()
        # Enable control sound and switch DO3 to Sound playback TTL.
        window._control_sound_enabled.setChecked(True)
        assert window._control_sound_id.isEnabled()
        assert window._control_sound_duration.isEnabled()
        assert window._control_sound_trials.isEnabled()
        assert window._sound_trial_order.isEnabled()
        window._control_sound_id.setValue(31)
        window._control_sound_duration.setValue(1.25)
        window._control_sound_trials.setValue(4)
        window._sound_trial_order.setCurrentIndex(window._sound_trial_order.findData(SOUND_ORDER_ALTERNATING))
        window._sound_do3_mode.setCurrentIndex(window._sound_do3_mode.findData(SOUND_DO3_SOUND))
        app.processEvents()
        assert window._do3_enabled.text() == "DO3 — Sound TTL / markers"
        assert window._do3_width.isHidden() and window._do3_interval.isHidden()
        assert window._test_sound_button.text() == "Test Sound + DO3"
        assert window._test_control_sound_button.text() == "Test Control Sound + DO3"
        # Switching to Go/NoGo hides all sound trial controls while keeping sound port visible.
        window._program.setCurrentIndex(window._program.findData("gonogo"))
        app.processEvents()
        assert not window._sound_box.isHidden()
        assert not window._sound_port.isHidden()
        assert window._sound_id.isHidden()
        assert window._control_sound_enabled.isHidden()
        assert window._control_sound_id.isHidden()
        assert window._sound_trial_order.isHidden()
        assert window._test_sound_button.isHidden()
        assert window._test_control_sound_button.isHidden()
        # Switch back to Acute infusion + Sound and verify status summary formatting.
        window._program.setCurrentIndex(window._program.findData(PROGRAM_SOUND))
        app.processEvents()
        window._on_recording_stopped({
            "duration_s": 2.0, "program": PROGRAM_SOUND,
            "trials": {
                "program": PROGRAM_SOUND, "completed_trials": 5, "total_trials": 5,
                "completed_infusion_trials": 1, "completed_control_trials": 4,
                "state": "completed",
            },
            "do3": {"enabled": True, "marker_mode": False,
                    "pulse_counts": {"single": 5}, "pulse_total": 5},
        })
        assert "missing start or stop" not in window._error.text()
        assert "DO3 sound TTL: 5" in window._status.text()
        assert "(infusion: 1, no infusion: 4)" in window._program_status.text()
        collected = window._collect_settings()
        assert collected.control_sound_enabled is True
        assert collected.control_sound_id == 31
        assert collected.control_sound_duration_s == 1.25
        assert collected.control_sound_trials == 4
        assert collected.sound_trial_order == SOUND_ORDER_ALTERNATING
        assert collected.sound_do3_mode == SOUND_DO3_SOUND
    finally:
        window.close()
        app.processEvents()
    restored = load_settings(tmp_path / "settings.json")
    assert restored == collected


@pytest.mark.parametrize("floating", [False, True])
def test_short_recording_session_keeps_full_height_rows_for_every_program(tmp_path, floating):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    if not QtGui.QFontDatabase.families():
        QtGui.QFontDatabase.addApplicationFont("C:/Windows/Fonts/arial.ttf")
        app.setFont(QtGui.QFont("Arial", 9))
    window = MainWindow(
        controller=RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp),
        initial_settings=RecorderSettings(),
        settings_path=tmp_path / "settings.json", layout_path_override=tmp_path / "layout.json",
    )
    dock = window._docks["session"]
    try:
        window.show()
        if floating:
            dock.setFloating(True)
            dock.resize(480, 235)
        else:
            window.resize(1100, 720)
            window.resizeDocks([dock, window._docks["camera0"]], [220, 250], QtCore.Qt.Vertical)
        scroll = window._session_scroll
        form = window._session_form
        last_field = form.itemAt(form.rowCount() - 1, QtWidgets.QFormLayout.FieldRole).widget()
        for index in range(window._program.count()):
            window._program.setCurrentIndex(index)
            app.processEvents()
            assert window._session_box.height() >= form.minimumSize().height()
            for field in (window._behavior_port, window._program, window._camera_mode):
                assert field.height() >= field.minimumSizeHint().height()
            if window._program.currentData() not in ("gonogo", "aud_response"):
                assert form.labelForField(window._duration_widget).isVisible()
            bar = scroll.verticalScrollBar()
            assert bar.maximum() > 0
            if window._program.currentData() == PROGRAM_ALIGNMENT:
                bar.setValue(0)
                assert dock.grab().save(str(tmp_path / "session-short.png"))
            bar.setValue(bar.maximum())
            top = last_field.mapTo(scroll.viewport(), QtCore.QPoint()).y()
            assert 0 <= top and top + last_field.height() <= scroll.viewport().height()
    finally:
        dock.setFloating(False)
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
    assert window._do3_interval.value() == 1.0
    assert window._do3_hardware_pwm.isChecked()
    assert window._do3_width.isEnabled()
    assert not window._do2_single_delay.isEnabled()
    assert window._do2_single_delay.value() == 30.0
    assert window._do2_single_width.value() == 15.0
    assert window._piezo_box.isChecked()
    assert set(window._docks) == {"session", "camera_settings", "piezo", "camera0", "camera1", "task_results", "status"}
    assert window.isDockNestingEnabled()
    for dock in window._docks.values():
        assert dock.features() & QtWidgets.QDockWidget.DockWidgetMovable
        assert dock.features() & QtWidgets.QDockWidget.DockWidgetFloatable
        assert not dock.features() & QtWidgets.QDockWidget.DockWidgetClosable
    collected = window._collect_settings()
    assert not collected.do2_enabled
    assert collected.do3_enabled
    assert collected.do3_pulse_width_ms == 100
    assert collected.do3_interval_s == 1.0
    assert collected.do3_hardware_pwm is True
    assert collected.piezo.enabled is True
    assert len([widget for widget in app.topLevelWidgets() if widget.isVisible()]) == 1

    window.close()
    app.processEvents()


def test_piezo_selection_and_dock_layout_persist(tmp_path):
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
    window.tabifyDockWidget(window._docks["session"], window._docks["camera_settings"])
    window.addDockWidget(QtCore.Qt.RightDockWidgetArea, window._docks["piezo"])
    window._docks["camera1"].setFloating(True)
    window._docks["camera1"].setGeometry(100, 100, 440, 270)
    app.processEvents()
    expected_float = window._docks["camera1"].size()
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
    assert window2._docks["camera_settings"] in window2.tabifiedDockWidgets(window2._docks["session"])
    assert window2.dockWidgetArea(window2._docks["piezo"]) == QtCore.Qt.RightDockWidgetArea
    assert window2._docks["camera1"].isFloating()
    assert abs(window2._docks["camera1"].width() - expected_float.width()) < 10
    assert abs(window2._docks["camera1"].height() - expected_float.height()) < 10
    window2._reset_panel_layout()
    app.processEvents()
    assert all(not dock.isFloating() for dock in window2._docks.values())
    assert not window2.tabifiedDockWidgets(window2._docks["session"])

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

    upper = [window._docks[k].width() for k in ("session", "camera_settings", "piezo")]
    assert len(upper) == 3
    assert all(size > 0 for size in upper)
    assert max(upper) / min(upper) < 2.0
    window.close()
    app.processEvents()


def test_panels_move_and_resize_during_task_without_unlocking_settings(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = MainWindow(
        controller=RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp),
        initial_settings=dataclasses.replace(RecorderSettings(), program="gonogo"),
        settings_path=tmp_path / "settings.json", layout_path_override=tmp_path / "layout.json")
    try:
        window.show()
        window._apply_state(ControllerState.RECORDING)
        window.addDockWidget(QtCore.Qt.LeftDockWidgetArea, window._docks["piezo"])
        window.splitDockWidget(window._docks["piezo"], window._docks["camera0"], QtCore.Qt.Vertical)
        window.tabifyDockWidget(window._docks["session"], window._docks["camera_settings"])
        window._docks["camera1"].setFloating(True)
        window._docks["camera1"].resize(440, 280)
        app.processEvents()
        assert window.dockWidgetArea(window._docks["camera0"]) == QtCore.Qt.LeftDockWidgetArea
        assert window._docks["camera1"].size() == QtCore.QSize(440, 280)
        assert not window._session_box.isEnabled()
        assert not window._camera_settings_box.isEnabled()
        assert all(dock.isEnabled() for dock in window._docks.values())
        assert window.centralWidget().isAncestorOf(window._stop_record_button)
        assert window.centralWidget().isAncestorOf(window._program_status)
        assert window.centralWidget().isAncestorOf(window._error)
        assert window._stop_record_button.isEnabled()
        window._apply_state(ControllerState.IDLE)
        for program in ("aud_response", "alignment", "gonogo"):
            window._program.setCurrentIndex(window._program.findData(program))
            assert window._docks["camera1"].isFloating()
            assert window.dockWidgetArea(window._docks["camera0"]) == QtCore.Qt.LeftDockWidgetArea
        window._reset_layout_action.trigger()
        app.processEvents()
        assert all(not dock.isFloating() for dock in window._docks.values())
        assert window._docks["status"] in window.tabifiedDockWidgets(window._docks["task_results"])
    finally:
        window.close()
        app.processEvents()


@pytest.mark.parametrize("variant", ["legacy", "offscreen", "malformed"])
def test_layout_migration_and_floating_panel_recovery(tmp_path, variant):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    path = tmp_path / "layout.json"
    def create():
        return MainWindow(
            controller=RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp),
            initial_settings=RecorderSettings(), settings_path=tmp_path / "settings.json",
            layout_path_override=path)
    window = create()
    window.show()
    window._docks["camera1"].setFloating(True)
    window._docks["camera1"].setGeometry(100, 100, 400, 240)
    window.close()
    app.processEvents()
    payload = json.loads(path.read_text())
    if variant == "legacy":
        payload = {"version": 1, "window": {"x": 20, "y": 20, "width": 960, "height": 720},
                   "splitters": {"top": [200, 500, 300]}}
    elif variant == "offscreen":
        payload["floating"]["camera1"] = {"x": 100000, "y": -100000, "width": 400, "height": 240}
    else:
        payload["floating"]["camera1"] = "malformed geometry"
    path.write_text(json.dumps(payload))
    restored = create()
    try:
        restored.show()
        app.processEvents()
        panel = restored._docks["camera1"]
        if variant == "offscreen":
            assert panel.isFloating()
            assert app.primaryScreen().availableGeometry().contains(panel.geometry())
        else:
            assert not panel.isFloating()
            assert all(restored.dockWidgetArea(dock) == QtCore.Qt.TopDockWidgetArea
                       for dock in restored._docks.values())
    finally:
        restored.close()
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


def test_gui_aspect_image_video_encoder_and_throttled_refresh(tmp_path, monkeypatch):
    import numpy as np
    from two_camera.gui import AspectImage
    from two_camera.settings import VIDEO_ENCODER_FMP4_AVI, VIDEO_ENCODER_NVENC_MP4

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    view = AspectImage("placeholder")
    view.resize(240, 120)
    frame = np.full((60, 120), 180, dtype=np.uint8)
    qimg = MainWindow._array_to_image(frame)
    assert isinstance(qimg, QtGui.QImage)
    view.set_frame(qimg)
    rendered = view.grab()
    assert rendered.size() == QtCore.QSize(240, 120)
    view.close()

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
        assert window._video_encoder.currentData() == VIDEO_ENCODER_NVENC_MP4
        assert window._video_encoder.isEnabled()

        # Preview-only disables encoder selector; Record videos re-enables it
        window._camera_mode.setCurrentIndex(window._camera_mode.findData(False))
        assert not window._video_encoder.isEnabled()
        window._camera_mode.setCurrentIndex(window._camera_mode.findData(True))
        assert window._video_encoder.isEnabled()
        window._video_encoder.setCurrentIndex(
            window._video_encoder.findData(VIDEO_ENCODER_FMP4_AVI)
        )
        assert window._collect_settings().video_encoder == VIDEO_ENCODER_FMP4_AVI

        # Unchecking both cameras disables encoder selector too
        for card in window._camera_controls.values():
            card.enabled.setChecked(False)
        assert not window._video_encoder.isEnabled()
        window._camera_controls[0].enabled.setChecked(True)
        assert window._video_encoder.isEnabled()

        # Guarded _set_piezo_visual_enabled skips redundant setPen calls
        pen_calls = []
        orig_set_pen = window._piezo_curve.setPen
        monkeypatch.setattr(
            window._piezo_curve,
            "setPen",
            lambda *a, **kw: (pen_calls.append(a), orig_set_pen(*a, **kw))[1],
        )
        window._set_piezo_visual_enabled(True)
        window._set_piezo_visual_enabled(False)
        window._set_piezo_visual_enabled(False)
        window._set_piezo_visual_enabled(True)
        assert len(pen_calls) == 2

        # 10 Hz label throttle skips immediate second _on_refresh_timer tick, while _refresh() forces update
        snap_calls = []
        monkeypatch.setattr(
            controller,
            "harp_snapshot",
            lambda: (snap_calls.append(1), {})[1],
        )
        window._last_text_refresh_perf = 0.0
        window._on_refresh_timer()
        assert len(snap_calls) == 1
        window._on_refresh_timer()  # < 0.10 s later: skipped
        assert len(snap_calls) == 1
        window._refresh()  # direct call forces text update
        assert len(snap_calls) == 2

        # Live Piezo plots continuous session-elapsed timestamps with 10 Hz (0.1 s) quantized XRange updates
        window._piezo_box.setChecked(True)
        window._last_piezo_sample_count = -1
        xrange_calls = []
        orig_set_xrange = window._piezo_plot.setXRange
        monkeypatch.setattr(
            window._piezo_plot,
            "setXRange",
            lambda *a, **kw: (xrange_calls.append((a, kw)), orig_set_xrange(*a, **kw))[1],
        )
        window._refresh_piezo({
            "sample_count": 3,
            "times": [0.5, 2.0, 3.5],
            "volts": [0.1, 0.8, 0.2],
            "last_voltage_v": 0.2,
            "effective_rate_hz": 1000.0,
        })
        assert len(xrange_calls) == 0
        x_data, y_data = window._piezo_curve.getData()
        assert list(x_data) == pytest.approx([0.5, 2.0, 3.5])
        assert list(y_data) == pytest.approx([0.1, 0.8, 0.2])
        x_min, x_max = window._piezo_plot.viewRange()[0]
        assert x_min == pytest.approx(0.0)
        assert x_max == pytest.approx(window._initial.piezo.trace_window_s)

        window._refresh_piezo({
            "sample_count": 4,
            "times": [10.0, 11.5, 12.02],
            "volts": [0.1, 0.8, 0.25],
            "last_voltage_v": 0.25,
            "effective_rate_hz": 1000.0,
        })
        assert len(xrange_calls) == 1
        assert xrange_calls[-1][0] == pytest.approx((2.1, 12.1))
        assert xrange_calls[-1][1] == {"padding": 0}
        assert list(window._piezo_curve.getData()[0]) == pytest.approx([10.0, 11.5, 12.02])

        # Same 0.1 s bucket updates curve at 50 Hz without repeating setXRange
        window._refresh_piezo({
            "sample_count": 5,
            "times": [10.0, 11.5, 12.08],
            "volts": [0.1, 0.8, 0.3],
            "last_voltage_v": 0.3,
            "effective_rate_hz": 1000.0,
        })
        assert len(xrange_calls) == 1
        assert list(window._piezo_curve.getData()[0]) == pytest.approx([10.0, 11.5, 12.08])

        # Advancing to the next 0.1 s bucket advances the X-axis cleanly
        window._refresh_piezo({
            "sample_count": 6,
            "times": [10.0, 11.5, 12.12],
            "volts": [0.1, 0.8, 0.35],
            "last_voltage_v": 0.35,
            "effective_rate_hz": 1000.0,
        })
        assert len(xrange_calls) == 2
        assert xrange_calls[-1][0] == pytest.approx((2.2, 12.2))

        window._apply_state(ControllerState.RECORDING)
        assert not window._video_encoder.isEnabled()
        window._apply_state(ControllerState.IDLE)
    finally:
        window.close()
        app.processEvents()
    assert load_settings(tmp_path / "settings.json").video_encoder == VIDEO_ENCODER_FMP4_AVI


def test_per_program_dock_layout_persists_across_switches_and_restarts(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    layout_file = tmp_path / "layout.json"
    settings_file = tmp_path / "settings.json"
    gonogo_settings = dataclasses.replace(
        RecorderSettings(), data_root=str(tmp_path), program="gonogo"
    )
    alignment_settings = dataclasses.replace(
        RecorderSettings(), data_root=str(tmp_path), program="alignment"
    )

    def make_window(initial):
        return MainWindow(
            controller=RecordingController(
                camera_factory=FakeCapture, harp_factory=FakeHarp
            ),
            initial_settings=initial,
            settings_path=settings_file,
            layout_path_override=layout_file,
        )

    window = make_window(gonogo_settings)
    try:
        window.resize(1200, 800)
        window.show()
        app.processEvents()

        # Customize Go/NoGo layout
        window.tabifyDockWidget(
            window._docks["session"], window._docks["camera_settings"]
        )
        window.addDockWidget(QtCore.Qt.LeftDockWidgetArea, window._docks["piezo"])
        window._docks["camera1"].setFloating(True)
        window._docks["camera1"].setGeometry(120, 120, 420, 260)
        app.processEvents()
        gonogo_float_size = window._docks["camera1"].size()

        # Switch to Alignment and give it a different layout (reset first, then dock Piezo Right)
        window._program.setCurrentIndex(window._program.findData("alignment"))
        app.processEvents()
        window._reset_panel_layout()
        window.addDockWidget(QtCore.Qt.RightDockWidgetArea, window._docks["piezo"])
        app.processEvents()
        assert not window._docks["camera1"].isFloating()
        assert (
            window.dockWidgetArea(window._docks["piezo"])
            == QtCore.Qt.RightDockWidgetArea
        )

        # Switch back to Go/NoGo -> Go/NoGo custom layout returns
        window._program.setCurrentIndex(window._program.findData("gonogo"))
        app.processEvents()
        assert window._docks["camera1"].isFloating()
        assert (
            abs(window._docks["camera1"].width() - gonogo_float_size.width()) < 10
        )
        assert (
            abs(window._docks["camera1"].height() - gonogo_float_size.height()) < 10
        )
        assert (
            window.dockWidgetArea(window._docks["piezo"])
            == QtCore.Qt.LeftDockWidgetArea
        )
        assert (
            window._docks["camera_settings"]
            in window.tabifiedDockWidgets(window._docks["session"])
        )
        assert window._docks["task_results"].isVisible()

        # Switch to Alignment -> Alignment layout returns
        window._program.setCurrentIndex(window._program.findData("alignment"))
        app.processEvents()
        assert not window._docks["camera1"].isFloating()
        assert (
            window.dockWidgetArea(window._docks["piezo"])
            == QtCore.Qt.RightDockWidgetArea
        )
        assert not window.tabifiedDockWidgets(window._docks["session"])
        assert not window._docks["task_results"].isVisible()

        # Resetting Alignment leaves Go/NoGo layout intact, then re-customize Alignment
        window._reset_layout_action.trigger()
        app.processEvents()
        assert (
            window.dockWidgetArea(window._docks["piezo"])
            == QtCore.Qt.TopDockWidgetArea
        )
        window._program.setCurrentIndex(window._program.findData("gonogo"))
        app.processEvents()
        assert window._docks["camera1"].isFloating()
        assert (
            window.dockWidgetArea(window._docks["piezo"])
            == QtCore.Qt.LeftDockWidgetArea
        )
        window._program.setCurrentIndex(window._program.findData("alignment"))
        app.processEvents()
        window.addDockWidget(QtCore.Qt.RightDockWidgetArea, window._docks["piezo"])
        app.processEvents()
    finally:
        window.close()
        app.processEvents()

    saved_payload = json.loads(layout_file.read_text(encoding="utf-8"))
    assert saved_payload["active_program"] == "alignment"
    assert "gonogo" in saved_payload["programs"]

    # Restart on Alignment -> restores Alignment; switching to Go/NoGo restores Go/NoGo
    window2 = make_window(alignment_settings)
    try:
        window2.show()
        app.processEvents()
        assert not window2._docks["camera1"].isFloating()
        assert (
            window2.dockWidgetArea(window2._docks["piezo"])
            == QtCore.Qt.RightDockWidgetArea
        )
        assert not window2._docks["task_results"].isVisible()

        window2._program.setCurrentIndex(window2._program.findData("gonogo"))
        app.processEvents()
        assert window2._docks["camera1"].isFloating()
        assert (
            window2.dockWidgetArea(window2._docks["piezo"])
            == QtCore.Qt.LeftDockWidgetArea
        )
        assert (
            window2._docks["camera_settings"]
            in window2.tabifiedDockWidgets(window2._docks["session"])
        )
        assert window2._docks["task_results"].isVisible()

        # Switch back to Alignment before closing so active_program in layout.json is alignment
        window2._program.setCurrentIndex(window2._program.findData("alignment"))
        app.processEvents()
    finally:
        window2.close()
        app.processEvents()

    # Open directly on Go/NoGo even though active_program on disk was Alignment
    window3 = make_window(gonogo_settings)
    try:
        window3.show()
        app.processEvents()
        assert window3._docks["camera1"].isFloating()
        assert (
            window3.dockWidgetArea(window3._docks["piezo"])
            == QtCore.Qt.LeftDockWidgetArea
        )
        assert (
            window3._docks["camera_settings"]
            in window3.tabifiedDockWidgets(window3._docks["session"])
        )
        assert window3._docks["task_results"].isVisible()
    finally:
        window3.close()
        app.processEvents()

    # Legacy v2 layout.json (without active_program / programs) still restores cleanly
    legacy_payload = json.loads(layout_file.read_text(encoding="utf-8"))
    legacy_payload.pop("active_program", None)
    legacy_payload.pop("programs", None)
    layout_file.write_text(json.dumps(legacy_payload), encoding="utf-8")
    window4 = make_window(gonogo_settings)
    try:
        window4.show()
        app.processEvents()
        assert window4._docks["camera1"].isFloating()
        assert (
            window4.dockWidgetArea(window4._docks["piezo"])
            == QtCore.Qt.LeftDockWidgetArea
        )
    finally:
        window4.close()
        app.processEvents()
