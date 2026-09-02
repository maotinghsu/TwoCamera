"""Single-window PySide6 interface for previewing and recording FLIR cameras."""

from __future__ import annotations

import faulthandler
import logging
import pathlib
import sys
from typing import Any

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets

from .controller import ControllerState, RecordingController
from .settings import (
    CameraSettings,
    DO2_MODE_MARKERS,
    DO2_MODE_SINGLE,
    RecorderSettings,
    config_path,
    load_settings,
    save_settings,
)

log = logging.getLogger(__name__)
_FAULT_LOG_HANDLE = None


class AspectImage(QtWidgets.QLabel):
    """Draw a pixmap centered and letterboxed without changing its aspect."""

    def __init__(self, placeholder: str, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumSize(320, 240)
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


class CameraControls(QtWidgets.QGroupBox):
    """Editable settings card for one logical camera channel."""

    def __init__(self, camera: CameraSettings, parent=None) -> None:
        super().__init__(f"Camera {camera.channel}", parent)
        self.channel = camera.channel
        self.setCheckable(True)
        self.setChecked(camera.enabled)

        form = QtWidgets.QFormLayout(self)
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

        form.addRow("Serial", self.serial)
        form.addRow("Harp trigger", self.frame_rate)
        form.addRow("Exposure", self.exposure)
        form.addRow("ROI (0 W/H = full)", roi_widget)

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
            enabled=self.isChecked(),
            serial=self.serial.text().strip(),
            frame_rate_hz=self.frame_rate.value(),
            exposure_us=self.exposure.value(),
            roi=roi,
        )


class MainWindow(QtWidgets.QMainWindow):
    """One window for all setup, preview, recording, and runtime status."""

    def __init__(
        self,
        *,
        controller: RecordingController | None = None,
        initial_settings: RecorderSettings | None = None,
        settings_path: pathlib.Path | None = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle("Two-Camera FLIR Recorder")
        self._controller = controller or RecordingController()
        self._initial = initial_settings or load_settings(settings_path)
        self._settings_path = settings_path
        self._last_frame_versions: dict[int, int] = {}
        self._views: dict[int, AspectImage] = {}
        self._metrics: dict[int, QtWidgets.QLabel] = {}
        self._last_output_folder = ""

        self._build_ui()
        self._connect_controller()
        self._apply_state(ControllerState.IDLE)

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

        setup_splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        setup_splitter.setChildrenCollapsible(False)

        session_box = QtWidgets.QGroupBox("Recording session")
        session_form = QtWidgets.QFormLayout(session_box)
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
        setup_splitter.addWidget(session_box)

        cameras_container = QtWidgets.QWidget()
        camera_layout = QtWidgets.QHBoxLayout(cameras_container)
        camera_layout.setContentsMargins(0, 0, 0, 0)
        cameras_by_channel = {
            camera.channel: camera for camera in self._initial.cameras
        }
        self._camera_controls: dict[int, CameraControls] = {}
        for channel in (0, 1):
            card = CameraControls(cameras_by_channel[channel])
            self._camera_controls[channel] = card
            camera_layout.addWidget(card)
        setup_splitter.addWidget(cameras_container)
        setup_splitter.setSizes([500, 900])
        outer.addWidget(setup_splitter)

        previews = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        previews.setChildrenCollapsible(False)
        for channel in (0, 1):
            box = QtWidgets.QGroupBox(f"Camera {channel} preview")
            layout = QtWidgets.QVBoxLayout(box)
            view = AspectImage(f"Camera {channel}: preview not started")
            metrics = QtWidgets.QLabel("Idle")
            metrics.setTextFormat(QtCore.Qt.RichText)
            metrics.setWordWrap(True)
            metrics.setStyleSheet("font-family: Consolas, monospace;")
            layout.addWidget(view, 1)
            layout.addWidget(metrics)
            previews.addWidget(box)
            self._views[channel] = view
            self._metrics[channel] = metrics
        previews.setSizes([700, 700])
        outer.addWidget(previews, 1)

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
            session_box,
            cameras_container,
        ]
        self.resize(1450, 900)

    def _connect_controller(self) -> None:
        self._controller.state_changed.connect(self._on_state_changed)
        self._controller.status_message.connect(self._on_status)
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
            cameras=tuple(
                self._camera_controls[channel].value()
                for channel in (0, 1)
            ),
        )

    @QtCore.Slot()
    def _update_do2_controls(self) -> None:
        marker_mode = self._do2_mode.currentData() == DO2_MODE_MARKERS
        self._do2_width.setEnabled(marker_mode)
        self._do2_interval.setEnabled(marker_mode)
        self._do2_single_delay.setEnabled(not marker_mode)
        self._do2_single_width.setEnabled(not marker_mode)

    def _start_preview(self) -> None:
        settings = self._collect_settings()
        self._error.clear()
        if self._controller.start_preview(settings):
            save_settings(settings, self._settings_path)

    def _start_recording(self) -> None:
        settings = self._collect_settings()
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
        detail = "; ".join(camera_parts)
        self._status.setText(
            f"Recording finalized ({duration:.1f} s). {detail}"
        )
        warnings = []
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
            if do2_mode == DO2_MODE_SINGLE:
                single_status = str(
                    harp.get("do2_single_status", "waiting")
                )
                count_text += (
                    " | DO2 single: "
                    + single_status.replace("_", " ").upper()
                )
            else:
                count_text += f" | DO2 markers: {do2_total}"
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
