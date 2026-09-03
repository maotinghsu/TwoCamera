"""Single-window PySide6 interface for previewing and recording FLIR cameras."""

from __future__ import annotations

import faulthandler
import dataclasses
import json
import logging
import pathlib
import sys
import time
from typing import Any

import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets

from .controller import ControllerState, RecordingController
from .settings import (
    CameraSettings,
    DO2_MODE_MARKERS,
    DO2_MODE_SINGLE,
    RecorderSettings,
    config_path,
    layout_path,
    load_settings,
    save_settings,
)

log = logging.getLogger(__name__)
_FAULT_LOG_HANDLE = None


class AspectImage(QtWidgets.QLabel):
    """Draw a pixmap centered and letterboxed without changing its aspect."""

    def __init__(self, placeholder: str, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumSize(120, 90)
        self.setAlignment(QtCore.Qt.AlignCenter)
        self.setStyleSheet(
            "background:#111; color:#777; border:1px solid #333;"
        )
        self.setText(placeholder)
        self._pixmap: QtGui.QPixmap | None = None

    def set_frame(self, pixmap: QtGui.QPixmap) -> None:
        self._pixmap = pixmap
        self.update()

    def paintEvent(self, event) -> None:
        if self._pixmap is None:
            super().paintEvent(event)
            return
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), QtGui.QColor("#111"))
        scaled = self._pixmap.scaled(
            self.size(),
            QtCore.Qt.KeepAspectRatio,
            QtCore.Qt.SmoothTransformation,
        )
        x = (self.width() - scaled.width()) // 2
        y = (self.height() - scaled.height()) // 2
        painter.drawPixmap(x, y, scaled)


class CameraControls(QtWidgets.QWidget):
    """Widgets for one column in the compact Camera Settings table."""

    def __init__(self, camera: CameraSettings, parent=None) -> None:
        super().__init__(parent)
        self.channel = camera.channel
        self.enabled = QtWidgets.QCheckBox(f"Camera {camera.channel}")
        self.enabled.setChecked(camera.enabled)
        self.serial = QtWidgets.QLineEdit(camera.serial)
        self.frame_rate = QtWidgets.QSpinBox()
        self.frame_rate.setRange(1, 600)
        self.frame_rate.setSuffix(" Hz")
        self.frame_rate.setValue(camera.frame_rate_hz)
        self.exposure = QtWidgets.QDoubleSpinBox()
        self.exposure.setRange(0, 1_000_000)
        self.exposure.setDecimals(1)
        self.exposure.setSingleStep(100)
        self.exposure.setSuffix(" us")
        self.exposure.setSpecialValueText("Auto (80% period)")
        self.exposure.setValue(camera.exposure_us)

        roi = camera.roi or (0, 0, 0, 0)
        roi_widget = QtWidgets.QWidget()
        roi_layout = QtWidgets.QGridLayout(roi_widget)
        roi_layout.setContentsMargins(0, 0, 0, 0)
        roi_layout.setHorizontalSpacing(5)
        self.roi_width = self._roi_spin(roi[0])
        self.roi_height = self._roi_spin(roi[1])
        self.roi_x = self._roi_spin(roi[2])
        self.roi_y = self._roi_spin(roi[3])
        for column, (label, widget) in enumerate(
            (
                ("W", self.roi_width),
                ("H", self.roi_height),
                ("X", self.roi_x),
                ("Y", self.roi_y),
            )
        ):
            roi_layout.addWidget(QtWidgets.QLabel(label), 0, column * 2)
            roi_layout.addWidget(widget, 0, column * 2 + 1)

        self.roi_widget = roi_widget
        self.enabled.toggled.connect(self._set_controls_enabled)
        self._set_controls_enabled(camera.enabled)

    @staticmethod
    def _roi_spin(value: int) -> QtWidgets.QSpinBox:
        widget = QtWidgets.QSpinBox()
        widget.setRange(0, 10000)
        widget.setValue(int(value))
        widget.setMaximumWidth(88)
        return widget

    def value(self) -> CameraSettings:
        width = self.roi_width.value()
        height = self.roi_height.value()
        roi = (
            (
                width,
                height,
                self.roi_x.value(),
                self.roi_y.value(),
            )
            if width > 0 and height > 0
            else None
        )
        return CameraSettings(
            channel=self.channel,
            enabled=self.enabled.isChecked(),
            serial=self.serial.text().strip(),
            frame_rate_hz=self.frame_rate.value(),
            exposure_us=self.exposure.value(),
            roi=roi,
        )

    def isChecked(self) -> bool:
        return self.enabled.isChecked()

    def setChecked(self, checked: bool) -> None:
        self.enabled.setChecked(checked)

    @QtCore.Slot(bool)
    def _set_controls_enabled(self, enabled: bool) -> None:
        for widget in (
            self.serial,
            self.frame_rate,
            self.exposure,
            self.roi_widget,
        ):
            widget.setEnabled(enabled)


class MainWindow(QtWidgets.QMainWindow):
    """One window for all setup, preview, recording, and runtime status."""

    LAYOUT_VERSION = 1

    def __init__(
        self,
        *,
        controller: RecordingController | None = None,
        initial_settings: RecorderSettings | None = None,
        settings_path: pathlib.Path | None = None,
        layout_path_override: pathlib.Path | None = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle("Two-Camera FLIR Recorder")
        self._controller = controller or RecordingController()
        self._initial = initial_settings or load_settings(settings_path)
        self._settings_path = settings_path
        self._layout_path = layout_path_override or layout_path()
        self._last_frame_versions: dict[int, int] = {}
        self._views: dict[int, AspectImage] = {}
        self._metrics: dict[int, QtWidgets.QLabel] = {}
        self._last_output_folder = ""
        self._last_piezo_sample_count = -1
        self._last_piezo_render_perf = 0.0
        self._piezo_selected_for_run = self._initial.piezo.enabled

        self._build_ui()
        self._connect_controller()
        self._apply_state(ControllerState.IDLE)
        self._restore_layout()

        self._refresh_timer = QtCore.QTimer(self)
        self._refresh_timer.setTimerType(QtCore.Qt.PreciseTimer)
        self._refresh_timer.timeout.connect(self._refresh)
        self._refresh_timer.start(20)

    def _build_ui(self) -> None:
        root = QtWidgets.QWidget()
        outer = QtWidgets.QVBoxLayout(root)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(8)
        self.setCentralWidget(root)

        self._top_splitter = self._make_splitter(QtCore.Qt.Horizontal)

        self._session_box = QtWidgets.QGroupBox("Recording Session")
        self._session_box.setMinimumSize(230, 180)
        session_form = QtWidgets.QFormLayout(self._session_box)
        root_row = QtWidgets.QWidget()
        root_layout = QtWidgets.QHBoxLayout(root_row)
        root_layout.setContentsMargins(0, 0, 0, 0)
        self._data_root = QtWidgets.QLineEdit(self._initial.data_root)
        self._browse = QtWidgets.QPushButton("Browse...")
        self._browse.clicked.connect(self._browse_output)
        root_layout.addWidget(self._data_root, 1)
        root_layout.addWidget(self._browse)
        self._subject = QtWidgets.QLineEdit(self._initial.subject_id)
        self._session_name = QtWidgets.QLineEdit(self._initial.session_name)
        self._behavior_port = QtWidgets.QLineEdit(
            self._initial.behavior_port
        )
        self._behavior_port.setMaximumWidth(110)

        duration_widget = QtWidgets.QWidget()
        duration_layout = QtWidgets.QHBoxLayout(duration_widget)
        duration_layout.setContentsMargins(0, 0, 0, 0)
        self._duration_enabled = QtWidgets.QCheckBox("Auto-stop after")
        self._duration_enabled.setChecked(self._initial.duration_s > 0)
        self._duration = QtWidgets.QTimeEdit()
        self._duration.setDisplayFormat("HH:mm:ss")
        self._duration.setTime(
            QtCore.QTime(0, 0, 0).addSecs(self._initial.duration_s)
        )
        self._duration.setEnabled(self._duration_enabled.isChecked())
        self._duration_enabled.toggled.connect(self._duration.setEnabled)
        duration_layout.addWidget(self._duration_enabled)
        duration_layout.addWidget(self._duration)
        duration_layout.addStretch(1)

        self._do2_mode = QtWidgets.QComboBox()
        self._do2_mode.addItem("Recording Markers", DO2_MODE_MARKERS)
        self._do2_mode.addItem("Single Delayed Pulse", DO2_MODE_SINGLE)
        initial_mode_index = self._do2_mode.findData(
            self._initial.do2_mode
        )
        self._do2_mode.setCurrentIndex(max(0, initial_mode_index))

        self._do2_width = QtWidgets.QSpinBox()
        self._do2_width.setRange(1, 60_000)
        self._do2_width.setSuffix(" ms")
        self._do2_width.setValue(self._initial.do2_pulse_width_ms)
        self._do2_width.setToolTip(
            "Active-high Harp DO2 marker width."
        )
        self._do2_interval = QtWidgets.QDoubleSpinBox()
        self._do2_interval.setRange(0.1, 86_400.0)
        self._do2_interval.setDecimals(3)
        self._do2_interval.setSingleStep(1.0)
        self._do2_interval.setSuffix(" s")
        self._do2_interval.setValue(self._initial.do2_interval_s)
        self._do2_interval.setToolTip(
            "Elapsed time between drift-free periodic DO2 markers."
        )
        self._do2_single_delay = QtWidgets.QDoubleSpinBox()
        self._do2_single_delay.setRange(0.0, 86_400.0)
        self._do2_single_delay.setDecimals(3)
        self._do2_single_delay.setSingleStep(1.0)
        self._do2_single_delay.setSuffix(" s")
        self._do2_single_delay.setValue(
            self._initial.do2_single_delay_s
        )
        self._do2_single_delay.setToolTip(
            "Delay from camera-triggered recording start to the single pulse."
        )
        self._do2_single_width = QtWidgets.QDoubleSpinBox()
        self._do2_single_width.setRange(0.001, 86_400.0)
        self._do2_single_width.setDecimals(3)
        self._do2_single_width.setSingleStep(1.0)
        self._do2_single_width.setSuffix(" s")
        self._do2_single_width.setValue(
            self._initial.do2_single_width_s
        )
        self._do2_single_width.setToolTip(
            "Active-high width of the one delayed DO2 pulse."
        )
        self._do2_mode.currentIndexChanged.connect(
            self._update_do2_controls
        )

        session_form.addRow("Data root", root_row)
        session_form.addRow("Subject ID", self._subject)
        session_form.addRow("Session name", self._session_name)
        session_form.addRow("Harp Behavior", self._behavior_port)
        session_form.addRow("Duration", duration_widget)
        session_form.addRow("DO2 mode", self._do2_mode)
        session_form.addRow("Marker width", self._do2_width)
        session_form.addRow("Marker interval", self._do2_interval)
        session_form.addRow("Single pulse delay", self._do2_single_delay)
        session_form.addRow("Single pulse width", self._do2_single_width)
        session_form.addRow("Video format", QtWidgets.QLabel("Mono8 / FMP4 AVI"))
        self._update_do2_controls()
        self._top_splitter.addWidget(self._session_box)

        self._camera_settings_box = QtWidgets.QGroupBox("Camera Settings")
        self._camera_settings_box.setMinimumSize(300, 180)
        camera_layout = QtWidgets.QGridLayout(self._camera_settings_box)
        camera_layout.setColumnStretch(1, 1)
        camera_layout.setColumnStretch(2, 1)
        camera_layout.setHorizontalSpacing(8)
        camera_layout.setVerticalSpacing(5)
        cameras_by_channel = {
            camera.channel: camera for camera in self._initial.cameras
        }
        self._camera_controls: dict[int, CameraControls] = {}
        for channel in (0, 1):
            card = CameraControls(cameras_by_channel[channel])
            self._camera_controls[channel] = card
            camera_layout.addWidget(card.enabled, 0, channel + 1)
            camera_layout.addWidget(card.serial, 1, channel + 1)
            camera_layout.addWidget(card.frame_rate, 2, channel + 1)
            camera_layout.addWidget(card.exposure, 3, channel + 1)
            camera_layout.addWidget(card.roi_widget, 4, channel + 1)
        for row, label in enumerate(
            ("Selected", "Serial", "Harp trigger", "Exposure", "ROI (W/H/X/Y)")
        ):
            camera_layout.addWidget(QtWidgets.QLabel(label), row, 0)
        camera_layout.setRowStretch(5, 1)
        self._top_splitter.addWidget(self._camera_settings_box)

        self._piezo_box = QtWidgets.QGroupBox("Piezo Detector")
        self._piezo_box.setCheckable(True)
        self._piezo_box.setChecked(self._initial.piezo.enabled)
        self._piezo_box.setMinimumSize(260, 180)
        piezo_layout = QtWidgets.QVBoxLayout(self._piezo_box)
        self._piezo_plot = pg.PlotWidget(background="#111111")
        self._piezo_plot.setMinimumSize(180, 100)
        self._piezo_plot.setMouseEnabled(x=False, y=False)
        self._piezo_plot.setMenuEnabled(False)
        self._piezo_plot.showGrid(x=True, y=True, alpha=0.18)
        self._piezo_plot.setLabel("left", "Voltage", units="V")
        self._piezo_plot.setLabel("bottom", "Time", units="s")
        self._piezo_plot.setYRange(
            self._initial.piezo.display_min_v,
            self._initial.piezo.display_max_v,
            padding=0,
        )
        self._piezo_plot.setXRange(
            -self._initial.piezo.trace_window_s, 0.0, padding=0
        )
        self._piezo_zero_line = pg.InfiniteLine(
            pos=0.0, angle=0, pen=pg.mkPen("#888888", width=1)
        )
        self._piezo_threshold_line = pg.InfiniteLine(
            pos=self._initial.piezo.threshold_v,
            angle=0,
            pen=pg.mkPen("#ffb000", width=1, style=QtCore.Qt.DashLine),
        )
        self._piezo_plot.addItem(self._piezo_zero_line)
        self._piezo_plot.addItem(self._piezo_threshold_line)
        self._piezo_curve = self._piezo_plot.plot(
            pen=pg.mkPen((40, 120, 220), width=1)
        )
        self._piezo_metrics = QtWidgets.QLabel(
            "Idle | 0.000 V | 0.0 Hz | 0 samples"
        )
        self._piezo_metrics.setWordWrap(True)
        self._piezo_metrics.setStyleSheet("font-family: Consolas, monospace;")
        piezo_layout.addWidget(self._piezo_plot, 1)
        piezo_layout.addWidget(self._piezo_metrics)
        self._piezo_box.toggled.connect(self._on_piezo_toggled)
        self._top_splitter.addWidget(self._piezo_box)
        self._top_splitter.setSizes([420, 610, 420])

        self._preview_splitter = self._make_splitter(QtCore.Qt.Horizontal)
        for channel in (0, 1):
            box = QtWidgets.QGroupBox(f"Camera {channel} preview")
            box.setMinimumSize(160, 120)
            layout = QtWidgets.QVBoxLayout(box)
            view = AspectImage(f"Camera {channel}: preview not started")
            metrics = QtWidgets.QLabel("Idle")
            metrics.setTextFormat(QtCore.Qt.RichText)
            metrics.setWordWrap(True)
            metrics.setStyleSheet("font-family: Consolas, monospace;")
            layout.addWidget(view, 1)
            layout.addWidget(metrics)
            self._preview_splitter.addWidget(box)
            self._views[channel] = view
            self._metrics[channel] = metrics
        self._preview_splitter.setSizes([700, 700])

        self._main_splitter = self._make_splitter(QtCore.Qt.Vertical)
        self._main_splitter.addWidget(self._top_splitter)
        self._main_splitter.addWidget(self._preview_splitter)
        self._main_splitter.setSizes([390, 430])
        outer.addWidget(self._main_splitter, 1)

        controls = QtWidgets.QHBoxLayout()
        self._preview_button = QtWidgets.QPushButton("Start Preview")
        self._preview_button.clicked.connect(self._start_preview)
        self._stop_preview_button = QtWidgets.QPushButton("Stop Preview")
        self._stop_preview_button.clicked.connect(
            self._controller.stop_preview
        )
        self._record_button = QtWidgets.QPushButton("Record")
        self._record_button.setStyleSheet(
            "QPushButton { font-weight:bold; color:#b00020; }"
        )
        self._record_button.clicked.connect(self._start_recording)
        self._stop_record_button = QtWidgets.QPushButton("Stop Recording")
        self._stop_record_button.clicked.connect(
            self._controller.stop_recording
        )
        self._test_do2_button = QtWidgets.QPushButton("Test DO2 Pulse")
        self._test_do2_button.setToolTip(
            "Send one immediate Harp DO2 pulse using the width shown for "
            "the selected DO2 mode. Cameras are not started."
        )
        self._test_do2_button.clicked.connect(self._test_do2_pulse)
        for button in (
            self._preview_button,
            self._stop_preview_button,
            self._record_button,
            self._stop_record_button,
            self._test_do2_button,
        ):
            button.setMinimumHeight(34)
            controls.addWidget(button)
        controls.addStretch(1)
        self._recording_indicator = QtWidgets.QLabel("IDLE")
        self._recording_indicator.setAlignment(QtCore.Qt.AlignCenter)
        self._recording_indicator.setMinimumWidth(130)
        self._elapsed = QtWidgets.QLabel("00:00:00")
        self._elapsed.setStyleSheet(
            "font-family: Consolas, monospace; font-size:16px;"
        )
        controls.addWidget(self._recording_indicator)
        controls.addWidget(self._elapsed)
        outer.addLayout(controls)

        status_box = QtWidgets.QGroupBox("Status")
        status_layout = QtWidgets.QVBoxLayout(status_box)
        self._status = QtWidgets.QLabel("Ready.")
        self._status.setWordWrap(True)
        self._output = QtWidgets.QLabel("")
        self._output.setTextInteractionFlags(
            QtCore.Qt.TextSelectableByMouse
        )
        self._output.setWordWrap(True)
        self._harp_status = QtWidgets.QLabel(
            "Harp pulse logging: idle"
        )
        self._harp_status.setWordWrap(True)
        self._error = QtWidgets.QLabel("")
        self._error.setWordWrap(True)
        self._error.setStyleSheet("color:#b00020; font-weight:bold;")
        status_layout.addWidget(self._status)
        status_layout.addWidget(self._output)
        status_layout.addWidget(self._harp_status)
        status_layout.addWidget(self._error)
        outer.addWidget(status_box)

        self._settings_widgets = [
            self._session_box,
            self._camera_settings_box,
        ]
        self._set_piezo_visual_enabled(self._piezo_box.isChecked())
        self.resize(1450, 900)

    @staticmethod
    def _make_splitter(
        orientation: QtCore.Qt.Orientation,
    ) -> QtWidgets.QSplitter:
        splitter = QtWidgets.QSplitter(orientation)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(8)
        splitter.setStyleSheet(
            "QSplitter::handle { background: #6b6b6b; } "
            "QSplitter::handle:hover { background: #9a9a9a; }"
        )
        return splitter

    def _connect_controller(self) -> None:
        self._controller.state_changed.connect(self._on_state_changed)
        self._controller.status_message.connect(self._on_status)
        self._controller.warning_message.connect(self._on_warning)
        self._controller.error_message.connect(self._on_error)
        self._controller.recording_started.connect(
            self._on_recording_started
        )
        self._controller.recording_stopped.connect(
            self._on_recording_stopped
        )

    def _collect_settings(self) -> RecorderSettings:
        duration = (
            QtCore.QTime(0, 0, 0).secsTo(self._duration.time())
            if self._duration_enabled.isChecked()
            else 0
        )
        return RecorderSettings(
            data_root=self._data_root.text().strip(),
            subject_id=self._subject.text().strip(),
            session_name=self._session_name.text().strip(),
            behavior_port=self._behavior_port.text().strip(),
            duration_s=duration,
            do2_mode=str(self._do2_mode.currentData()),
            do2_pulse_width_ms=self._do2_width.value(),
            do2_interval_s=self._do2_interval.value(),
            do2_single_delay_s=self._do2_single_delay.value(),
            do2_single_width_s=self._do2_single_width.value(),
            camera_codec="FMP4",
            pixel_format="Mono8",
            piezo=dataclasses.replace(
                self._initial.piezo,
                enabled=self._piezo_box.isChecked(),
            ),
            cameras=tuple(
                self._camera_controls[channel].value()
                for channel in (0, 1)
            ),
        )

    @QtCore.Slot(bool)
    def _on_piezo_toggled(self, checked: bool) -> None:
        active = self._controller.state not in (
            ControllerState.IDLE,
            ControllerState.PREVIEWING,
        )
        if active and checked != self._piezo_selected_for_run:
            blocker = QtCore.QSignalBlocker(self._piezo_box)
            self._piezo_box.setChecked(self._piezo_selected_for_run)
            del blocker
            return
        self._set_piezo_visual_enabled(checked)

    def _set_piezo_visual_enabled(self, enabled: bool) -> None:
        color = (40, 120, 220) if enabled else "#777777"
        self._piezo_curve.setPen(pg.mkPen(color, width=1))
        if not enabled:
            self._piezo_curve.setData([], [])
            self._piezo_metrics.setText("Not selected")

    @QtCore.Slot()
    def _update_do2_controls(self) -> None:
        marker_mode = self._do2_mode.currentData() == DO2_MODE_MARKERS
        self._do2_width.setEnabled(marker_mode)
        self._do2_interval.setEnabled(marker_mode)
        self._do2_single_delay.setEnabled(not marker_mode)
        self._do2_single_width.setEnabled(not marker_mode)

    def _start_preview(self) -> None:
        settings = self._collect_settings()
        self._piezo_selected_for_run = settings.piezo.enabled
        self._last_piezo_sample_count = -1
        self._error.clear()
        if self._controller.start_preview(settings):
            save_settings(settings, self._settings_path)

    def _start_recording(self) -> None:
        settings = self._collect_settings()
        self._piezo_selected_for_run = settings.piezo.enabled
        self._last_piezo_sample_count = -1
        self._error.clear()
        if self._controller.start_recording(settings):
            save_settings(settings, self._settings_path)

    def _test_do2_pulse(self) -> None:
        settings = self._collect_settings()
        width_s = (
            settings.do2_pulse_width_ms / 1000.0
            if settings.do2_mode == DO2_MODE_MARKERS
            else settings.do2_single_width_s
        )
        self._error.clear()
        if self._controller.test_do2_pulse(
            settings.behavior_port, width_s
        ):
            save_settings(settings, self._settings_path)

    def _browse_output(self) -> None:
        selected = QtWidgets.QFileDialog.getExistingDirectory(
            self,
            "Choose video data root",
            self._data_root.text().strip(),
        )
        if selected:
            self._data_root.setText(selected)

    @QtCore.Slot(str)
    def _on_state_changed(self, state_text: str) -> None:
        try:
            state = ControllerState(state_text)
        except ValueError:
            return
        self._apply_state(state)

    def _apply_state(self, state: ControllerState) -> None:
        busy = state in (
            ControllerState.STARTING_PREVIEW,
            ControllerState.STARTING_RECORDING,
            ControllerState.STOPPING,
            ControllerState.TESTING_DO2,
        )
        recording = state == ControllerState.RECORDING
        previewing = state == ControllerState.PREVIEWING
        editable = not recording and not busy
        for widget in self._settings_widgets:
            widget.setEnabled(editable)
        self._preview_button.setEnabled(editable)
        self._preview_button.setText(
            "Restart Preview" if previewing else "Start Preview"
        )
        self._stop_preview_button.setEnabled(previewing)
        self._record_button.setEnabled(editable)
        self._stop_record_button.setEnabled(recording)
        self._test_do2_button.setEnabled(editable)

        if recording:
            self._recording_indicator.setText("● RECORDING")
            self._recording_indicator.setStyleSheet(
                "background:#b00020; color:white; font-weight:bold; "
                "padding:6px; border-radius:3px;"
            )
        elif busy:
            self._recording_indicator.setText(state.value.replace("_", " ").upper())
            self._recording_indicator.setStyleSheet(
                "background:#d28b00; color:white; font-weight:bold; padding:6px;"
            )
        elif previewing:
            self._recording_indicator.setText("PREVIEW")
            self._recording_indicator.setStyleSheet(
                "background:#1769aa; color:white; font-weight:bold; padding:6px;"
            )
        else:
            self._recording_indicator.setText("IDLE")
            self._recording_indicator.setStyleSheet(
                "background:#555; color:white; font-weight:bold; padding:6px;"
            )

    @QtCore.Slot(str)
    def _on_status(self, message: str) -> None:
        self._status.setText(message)

    @QtCore.Slot(str)
    def _on_error(self, message: str) -> None:
        self._error.setText(message)
        self._status.setText("Operation failed. Hardware was released.")

    @QtCore.Slot(str)
    def _on_warning(self, message: str) -> None:
        self._error.setText(message)

    @QtCore.Slot(str)
    def _on_recording_started(self, folder: str) -> None:
        self._last_output_folder = folder
        self._output.setText(f"Output: {folder}")
        self._error.clear()

    @QtCore.Slot(object)
    def _on_recording_stopped(self, summary: object) -> None:
        if not isinstance(summary, dict):
            return
        duration = float(summary.get("duration_s", 0.0))
        camera_parts = []
        warnings = []
        cameras = summary.get("cameras", {})
        if isinstance(cameras, dict):
            for channel, values in sorted(
                cameras.items(), key=lambda pair: int(pair[0])
            ):
                if isinstance(values, dict):
                    camera_parts.append(
                        f"cam{channel}: {values.get('saved', 0)} saved, "
                        f"{values.get('dropped', 0)} dropped"
                    )
        piezo_summary = summary.get("piezo", {})
        if isinstance(piezo_summary, dict) and piezo_summary.get("selected"):
            camera_parts.append(
                "Piezo: "
                f"{int(piezo_summary.get('sample_count', 0))} samples, "
                f"{float(piezo_summary.get('effective_rate_hz', 0.0)):.1f} Hz"
            )
            piezo_error = str(piezo_summary.get("error", "")).strip()
            if piezo_error:
                warnings.append(f"Piezo error: {piezo_error}")
        detail = "; ".join(camera_parts)
        self._status.setText(
            f"Recording finalized ({duration:.1f} s). {detail}"
        )
        pulse_counts = summary.get("harp_pulse_counts", {})
        missing_pulses = []
        if isinstance(cameras, dict) and isinstance(pulse_counts, dict):
            for channel, values in cameras.items():
                captured = (
                    int(values.get("captured", 0))
                    if isinstance(values, dict)
                    else 0
                )
                pulse_count = int(
                    pulse_counts.get(
                        channel, pulse_counts.get(str(channel), 0)
                    )
                )
                if captured > 0 and pulse_count == 0:
                    missing_pulses.append(str(channel))
        if missing_pulses:
            warnings.append(
                "Video was saved, but no Harp pulse timestamps were received "
                "for Camera " + ", Camera ".join(missing_pulses) + "."
            )
        do2 = summary.get("do2", {})
        if isinstance(do2, dict):
            do2_mode = str(do2.get("mode", DO2_MODE_MARKERS))
            do2_counts = do2.get("pulse_counts", {})
            if not isinstance(do2_counts, dict):
                do2_counts = {}
            do2_total = int(do2.get("pulse_total", 0))
            if do2_mode == DO2_MODE_SINGLE:
                single_status = str(
                    do2.get("single_status", "not_reached")
                )
                self._status.setText(
                    f"Recording finalized ({duration:.1f} s). {detail}; "
                    f"DO2 single pulse: {single_status.replace('_', ' ')}"
                )
            else:
                start_count = int(do2_counts.get("start", 0))
                stop_count = int(do2_counts.get("stop", 0))
                self._status.setText(
                    f"Recording finalized ({duration:.1f} s). {detail}; "
                    f"DO2 markers: {do2_total}"
                )
                if start_count < 1 or stop_count < 1:
                    warnings.append(
                        "DO2 sync logging is incomplete: the recording did "
                        "not contain both start and stop markers."
                    )
            do2_error = str(do2.get("error", "")).strip()
            if do2_error:
                warnings.append(f"DO2 output error: {do2_error}")
        self._error.setText(" ".join(warnings))
        if self._last_output_folder:
            self._output.setText(
                f"Saved in: {self._last_output_folder}"
            )

    def _refresh(self) -> None:
        elapsed = int(self._controller.elapsed_recording_s)
        hours, remainder = divmod(elapsed, 3600)
        minutes, seconds = divmod(remainder, 60)
        self._elapsed.setText(f"{hours:02d}:{minutes:02d}:{seconds:02d}")

        snapshot = self._controller.capture_snapshot()
        harp = self._controller.harp_snapshot()
        piezo = self._controller.piezo_snapshot()
        self._refresh_piezo(piezo)
        selected = {
            channel
            for channel, controls in self._camera_controls.items()
            if controls.isChecked()
        }
        if self._controller.state == ControllerState.RECORDING:
            pulse_counts = harp.get("pulse_counts", {})
            do2_total = int(harp.get("do2_pulse_total", 0))
            do2_error = str(harp.get("do2_error", "")).strip()
            do2_mode = str(harp.get("do2_mode", DO2_MODE_MARKERS))
            count_text = ", ".join(
                f"cam{channel}: "
                f"{int(pulse_counts.get(channel, pulse_counts.get(str(channel), 0)))}"
                for channel in sorted(selected)
            )
            piezo_diag = harp.get("piezo", {})
            piezo_error = ""
            if self._piezo_selected_for_run and isinstance(
                piezo_diag, dict
            ):
                piezo_text = (
                    f"Piezo: {int(piezo_diag.get('sample_count', 0))} "
                    f"@ {float(piezo_diag.get('effective_rate_hz', 0.0)):.1f} Hz"
                )
                count_text = " | ".join(
                    part for part in (count_text, piezo_text) if part
                )
                piezo_error = str(piezo_diag.get("error", "")).strip()
            if do2_mode == DO2_MODE_SINGLE:
                single_status = str(
                    harp.get("do2_single_status", "waiting")
                )
                count_text = " | ".join(
                    part
                    for part in (
                        count_text,
                        "DO2 single: "
                        + single_status.replace("_", " ").upper(),
                    )
                    if part
                )
            else:
                count_text = " | ".join(
                    part
                    for part in (count_text, f"DO2 markers: {do2_total}")
                    if part
                )
            missing = [
                channel
                for channel in selected
                if int(
                    pulse_counts.get(
                        channel, pulse_counts.get(str(channel), 0)
                    )
                )
                == 0
            ]
            if do2_error:
                self._harp_status.setText(
                    "<span style='color:#b00020'><b>HARP WARNING:</b> "
                    f"DO2 output error: {do2_error}</span> | {count_text}"
                )
            elif piezo_error:
                self._harp_status.setText(
                    "<span style='color:#b00020'><b>PIEZO WARNING:</b> "
                    f"{piezo_error}</span> | {count_text}"
                )
            elif self._controller.elapsed_recording_s > 2.0 and missing:
                self._harp_status.setText(
                    "<span style='color:#b00020'><b>HARP WARNING:</b> "
                    "no camera pulse events received</span> | " + count_text
                )
            else:
                self._harp_status.setText(
                    "<span style='color:#208020'><b>Harp pulses</b></span> | "
                    + count_text
                )
        else:
            self._harp_status.setText("Harp pulse logging: idle")
        for channel in (0, 1):
            values = snapshot.get(channel)
            if values is None:
                self._metrics[channel].setText(
                    "Not active" if channel not in selected else "Waiting..."
                )
                continue
            version = int(values.get("frame_version", 0))
            frame = values.get("frame")
            if (
                frame is not None
                and version != self._last_frame_versions.get(channel)
            ):
                self._last_frame_versions[channel] = version
                pixmap = self._array_to_pixmap(frame)
                if pixmap is not None:
                    self._views[channel].set_frame(pixmap)

            set_fps = float(values.get("set_fps", 0.0))
            camera_fps = float(values.get("fps_camera", 0.0))
            host_fps = float(values.get("fps_host", 0.0))
            mode = str(values.get("mode", ""))
            if mode == "recording" and camera_fps > 0 and set_fps > 0:
                on_rate = abs(camera_fps - set_fps) / set_fps <= 0.05
                color = "#208020" if on_rate else "#b00020"
                rate_text = (
                    f"<span style='color:{color}'><b>"
                    f"{'PASS' if on_rate else 'WARN'}</b></span>"
                )
            elif camera_fps > 0:
                rate_text = "FREE-RUN"
            else:
                rate_text = "MEASURING"
            error = str(values.get("error", ""))
            error_text = (
                f"<br><span style='color:#b00020'>{error}</span>"
                if error
                else ""
            )
            self._metrics[channel].setText(
                f"{rate_text} | set {set_fps:.0f} Hz | camera "
                f"{camera_fps:.1f} Hz | PC {host_fps:.1f} Hz<br>"
                f"captured {values.get('captured', 0)} | "
                f"saved {values.get('saved', 0)} | "
                f"dropped {values.get('dropped', 0)}"
                f"{error_text}"
            )

    def _refresh_piezo(self, snapshot: dict[str, Any]) -> None:
        selected = (
            self._piezo_selected_for_run
            if self._controller.state
            not in (ControllerState.IDLE, ControllerState.PREVIEWING)
            else self._piezo_box.isChecked()
        )
        if not selected:
            self._set_piezo_visual_enabled(False)
            return
        self._set_piezo_visual_enabled(True)
        now = time.perf_counter()
        sample_count = int(snapshot.get("sample_count", 0))
        if (
            sample_count != self._last_piezo_sample_count
            and now - self._last_piezo_render_perf >= 0.04
        ):
            times = np.asarray(snapshot.get("times", ()), dtype=float)
            volts = np.asarray(snapshot.get("volts", ()), dtype=float)
            if times.size and times.size == volts.size:
                latest = float(times[-1])
                self._piezo_curve.setData(times, volts)
                self._piezo_plot.setXRange(
                    max(
                        float(times[0]),
                        latest - self._initial.piezo.trace_window_s,
                    ),
                    latest,
                    padding=0,
                )
            self._last_piezo_sample_count = sample_count
            self._last_piezo_render_perf = now

        voltage = snapshot.get("last_voltage_v")
        rate = float(snapshot.get("effective_rate_hz", 0.0))
        error = str(snapshot.get("error", "")).strip()
        active = self._controller.state in (
            ControllerState.PREVIEWING,
            ControllerState.RECORDING,
            ControllerState.TESTING_DO2,
        )
        if error:
            status = f"ERROR: {error}"
        elif sample_count > 0:
            status = "Streaming"
        elif active:
            status = "Waiting"
        else:
            status = "Idle"
        voltage_text = (
            f"{float(voltage):.4f} V" if voltage is not None else "-- V"
        )
        self._piezo_metrics.setText(
            f"{status} | {voltage_text} | {rate:.1f} Hz | "
            f"{sample_count} samples"
        )

    def _save_layout(self) -> None:
        window_rect = (
            self.normalGeometry() if self.isMaximized() else self.geometry()
        )
        payload = {
            "version": self.LAYOUT_VERSION,
            "window": {
                "x": window_rect.x(),
                "y": window_rect.y(),
                "width": window_rect.width(),
                "height": window_rect.height(),
                "maximized": self.isMaximized(),
            },
            "splitters": {
                "main": {
                    "children": self._main_splitter.count(),
                    "sizes": self._main_splitter.sizes(),
                },
                "upper": {
                    "children": self._top_splitter.count(),
                    "sizes": self._top_splitter.sizes(),
                },
                "previews": {
                    "children": self._preview_splitter.count(),
                    "sizes": self._preview_splitter.sizes(),
                },
            },
        }
        try:
            self._layout_path.parent.mkdir(parents=True, exist_ok=True)
            self._layout_path.write_text(
                json.dumps(payload, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            log.warning("Could not save GUI layout %s (%s).", self._layout_path, exc)

    def _restore_layout(self) -> None:
        try:
            if not self._layout_path.exists():
                return
            payload = json.loads(self._layout_path.read_text(encoding="utf-8"))
            if (
                not isinstance(payload, dict)
                or int(payload.get("version", -1)) != self.LAYOUT_VERSION
            ):
                return
            splitters = payload.get("splitters", {})
            splitter_targets = {
                "main": self._main_splitter,
                "upper": self._top_splitter,
                "previews": self._preview_splitter,
            }
            if not isinstance(splitters, dict):
                return
            splitter_layout_valid = all(
                isinstance(splitters.get(name), dict)
                and int(splitters[name].get("children", -1))
                == splitter.count()
                and isinstance(splitters[name].get("sizes"), list)
                and len(splitters[name]["sizes"]) == splitter.count()
                for name, splitter in splitter_targets.items()
            )
            if splitter_layout_valid:
                for name, splitter in splitter_targets.items():
                    parsed = [
                        max(0, int(size))
                        for size in splitters[name]["sizes"]
                    ]
                    if sum(parsed) > 0:
                        splitter.setSizes(parsed)

            window = payload.get("window", {})
            if isinstance(window, dict):
                rect = QtCore.QRect(
                    int(window.get("x", self.x())),
                    int(window.get("y", self.y())),
                    max(640, int(window.get("width", self.width()))),
                    max(480, int(window.get("height", self.height()))),
                )
                rect = self._clamp_window_rect(rect)
                self.setGeometry(rect)
                if bool(window.get("maximized", False)):
                    self.setWindowState(
                        self.windowState() | QtCore.Qt.WindowMaximized
                    )
        except Exception as exc:
            log.warning(
                "Could not restore GUI layout %s (%s); using defaults.",
                self._layout_path,
                exc,
            )

    @staticmethod
    def _clamp_window_rect(rect: QtCore.QRect) -> QtCore.QRect:
        screens = QtWidgets.QApplication.screens()
        if not screens:
            return rect
        available = [screen.availableGeometry() for screen in screens]
        target = max(
            available,
            key=lambda screen_rect: (
                screen_rect.intersected(rect).width()
                * screen_rect.intersected(rect).height()
            ),
        )
        if target.intersected(rect).isEmpty():
            target = QtWidgets.QApplication.primaryScreen().availableGeometry()
        width = min(max(640, rect.width()), target.width())
        height = min(max(480, rect.height()), target.height())
        x = min(max(rect.x(), target.left()), target.right() - width + 1)
        y = min(max(rect.y(), target.top()), target.bottom() - height + 1)
        return QtCore.QRect(x, y, width, height)

    @staticmethod
    def _array_to_pixmap(array: Any) -> QtGui.QPixmap | None:
        try:
            contiguous = np.ascontiguousarray(array)
            if contiguous.ndim == 2:
                height, width = contiguous.shape
                image_format = QtGui.QImage.Format_Grayscale8
            elif contiguous.ndim == 3:
                height, width, channels = contiguous.shape
                image_format = (
                    QtGui.QImage.Format_RGB888
                    if channels == 3
                    else QtGui.QImage.Format_RGBA8888
                )
            else:
                return None
            image = QtGui.QImage(
                contiguous.data,
                width,
                height,
                contiguous.strides[0],
                image_format,
            )
            return QtGui.QPixmap.fromImage(image)
        except Exception:
            log.exception("Could not convert camera frame for Qt")
            return None

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        self._refresh_timer.stop()
        save_settings(self._collect_settings(), self._settings_path)
        self._save_layout()
        self._status.setText("Closing: stopping triggers and releasing hardware...")
        QtWidgets.QApplication.processEvents()
        if not self._controller.shutdown(timeout_s=20.0):
            self._error.setText(
                "Hardware shutdown did not finish. The window will remain open "
                "to avoid abandoning active camera triggers."
            )
            self._refresh_timer.start(20)
            event.ignore()
            return
        event.accept()


def main(argv: list[str] | None = None) -> int:
    del argv
    global _FAULT_LOG_HANDLE
    diagnostics_dir = config_path().parent
    diagnostics_dir.mkdir(parents=True, exist_ok=True)
    diagnostics_path = diagnostics_dir / "recorder.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-5s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(
                diagnostics_path, encoding="utf-8"
            ),
        ],
        force=True,
    )
    try:
        _FAULT_LOG_HANDLE = open(
            diagnostics_dir / "native_fault.log",
            "a",
            buffering=1,
            encoding="utf-8",
        )
        faulthandler.enable(file=_FAULT_LOG_HANDLE, all_threads=True)
    except Exception:
        log.exception("Could not enable native-fault diagnostics")
    log.info("Starting Two-Camera FLIR Recorder")
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    app.setApplicationName("Two-Camera FLIR Recorder")
    window = MainWindow()
    window.show()
    return app.exec()
