from __future__ import annotations

import dataclasses
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtWidgets

from two_camera.controller import ControllerState, RecordingController
from two_camera.gui import MainWindow
from two_camera.settings import (
    DO2_MODE_MARKERS,
    DO2_MODE_SINGLE,
    RecorderSettings,
)

from .test_controller import FakeCapture, FakeHarp, wait_state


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
    )
    window.show()
    app.processEvents()

    assert window.centralWidget() is not None
    assert set(window._views) == {0, 1}
    assert window._preview_button.text() == "Start Preview"
    assert window._record_button.text() == "Record"
    assert window._stop_record_button.text() == "Stop Recording"
    assert window._test_do2_button.text() == "Test DO2 Pulse"
    assert window._do2_mode.currentData() == DO2_MODE_MARKERS
    assert window._do2_width.value() == 100
    assert window._do2_interval.value() == 10.0
    assert window._do2_width.isEnabled()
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
    assert collected.do2_mode == DO2_MODE_MARKERS
    assert collected.do2_pulse_width_ms == 100
    assert collected.do2_interval_s == 10.0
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


def test_gui_test_button_uses_width_for_selected_do2_mode(tmp_path):
    from .test_controller import FakeDO2Tester

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    settings = dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path),
        do2_mode=DO2_MODE_SINGLE,
        do2_single_width_s=2.5,
    )
    FakeDO2Tester.instances.clear()
    controller = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=FakeHarp,
        do2_test_factory=FakeDO2Tester,
    )
    window = MainWindow(
        controller=controller,
        initial_settings=settings,
        settings_path=tmp_path / "settings.json",
    )
    window.show()
    app.processEvents()

    window._test_do2_button.click()
    wait_state(controller, ControllerState.IDLE)
    app.processEvents()

    assert FakeDO2Tester.instances[-1].port == "COM5"
    assert FakeDO2Tester.instances[-1].width_s == 2.5
    assert "completed" in window._status.text().lower()

    window.close()
    app.processEvents()


def test_gui_selects_and_persists_single_pulse_controls(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    settings = dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path),
        do2_mode=DO2_MODE_SINGLE,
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
    )
    window.show()
    app.processEvents()

    assert window._do2_mode.currentData() == DO2_MODE_SINGLE
    assert not window._do2_width.isEnabled()
    assert not window._do2_interval.isEnabled()
    assert window._do2_single_delay.isEnabled()
    assert window._do2_single_width.isEnabled()
    collected = window._collect_settings()
    assert collected.do2_mode == DO2_MODE_SINGLE
    assert collected.do2_single_delay_s == 45.5
    assert collected.do2_single_width_s == 12.25

    window.close()
    app.processEvents()


def test_window_close_during_recording_sends_final_do2_and_releases(tmp_path):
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
    )
    window.show()
    window._start_recording()
    wait_state(controller, ControllerState.RECORDING)

    window.close()
    app.processEvents()

    harp = FakeHarp.instances[-1]
    assert not window.isVisible()
    assert harp.calls[-3:] == [("do2_stop", True), "stop", "close"]
    summary_path = next(tmp_path.rglob("recording_summary.json"))
    summary = json.loads(summary_path.read_text())
    assert summary["result"] == "application_closed"
    assert summary["do2"]["pulse_counts"]["stop"] == 1


def test_window_close_before_single_delay_emits_no_final_marker(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    settings = dataclasses.replace(
        RecorderSettings(),
        data_root=str(tmp_path),
        subject_id="test",
        session_name="single_close",
        do2_mode=DO2_MODE_SINGLE,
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
    )
    window.show()
    window._start_recording()
    wait_state(controller, ControllerState.RECORDING)

    window.close()
    app.processEvents()

    harp = FakeHarp.instances[-1]
    assert not window.isVisible()
    assert harp.calls[-3:] == [("do2_stop", False), "stop", "close"]
    summary_path = next(tmp_path.rglob("recording_summary.json"))
    summary = json.loads(summary_path.read_text())
    assert summary["result"] == "application_closed"
    assert summary["do2"]["mode"] == DO2_MODE_SINGLE
    assert summary["do2"]["single_status"] == "not_reached"
