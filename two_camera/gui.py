"""Single-window PySide6 interface for previewing and recording FLIR cameras."""

from __future__ import annotations

import faulthandler
import base64
import dataclasses
import json
import logging
import math
import pathlib
import sys
import time
from typing import Any

import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets

from .controller import ControllerState, RecordingController
from .behavior_gui import BehavioralEditor, BehavioralDashboard
from .harp import HarpCameraController
from .optical_gui import OpticalChannelControls, OpticalPwmBurstControls
from .taskdesigner import (
    ALL_BOARD_PORTS,
    ALL_REGISTERABLE_PORTS,
    CHANNEL_NAME_TO_ID,
    CUSTOM_PROGRAM_PREFIX,
    CustomTaskDefinition,
    DO3_TASK_MODES,
    ALL_OPTICAL_OUTPUT_CHANNELS,
    LED_OUTPUT_CHANNELS,
    REWARD_OUTPUT_CHANNELS,
    SECONDARY_TASK_OUTPUT_CHANNELS,
    TASK_OUTPUT_CHANNELS,
    TaskStep,
    format_port_display,
    get_port_capability,
    is_led_port,
    is_secondary_port,
    port_to_channel_id,
    save_task_file,
)
from .taskdesigner_gui import TaskdesignerDialog, prompt_taskdesigner_on_startup
from .settings import (
    CameraSettings,
    ITI_MODE_END_TO_START,
    ITI_MODE_ONSET_TO_ONSET,
    RANDOM_REWARD_ITI_MODES,
    RecorderSettings,
    TrialSettings,
    RandomRewardSettings,
    PROGRAM_ALIGNMENT,
    PROGRAM_P1,
    PROGRAM_SOUND,
    PROGRAM_RANDOM_REWARD,
    PROGRAM_GONOGO,
    PROGRAM_AUDITORY,
    PROGRAM_OPTICAL,
    B2_DO0,
    B2_DO1,
    B2_DO2,
    B2_DO3,
    B2_PWM_CHANNELS,
    B2_PWM_LABELS,
    P2_DO,
    P2_DIO,
    LED0,
    LED1,
    LED_MAX_VOLTAGE_V,
    LED_MIN_VOLTAGE_V,
    OPTICAL_CHANNELS,
    OpticalSettings,
    PROGRAM_LABELS,
    SOUND_DO3_MARKERS,
    SOUND_DO3_SOUND,
    SOUND_DO3_MODES,
    SOUND_TRIAL_ORDERS,
    VIDEO_ENCODERS,
    config_path,
    do3_pwm_params,
    hw_pulse_width_ms,
    layout_path,
    led_voltage_to_current_ma,
    load_settings,
    save_settings,
)

log = logging.getLogger(__name__)
_FAULT_LOG_HANDLE = None


class AspectImage(QtWidgets.QLabel):
    """Draw a frame centered and letterboxed without changing its aspect."""

    def __init__(self, placeholder: str, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumSize(120, 90)
        self.setAlignment(QtCore.Qt.AlignCenter)
        self.setStyleSheet(
            "background:#111; color:#777; border:1px solid #333;"
        )
        self.setText(placeholder)
        self._image: QtGui.QImage | None = None
        self._pixmap: QtGui.QPixmap | None = None
        self._backing: Any = None

    def set_frame(
        self, frame: QtGui.QImage | QtGui.QPixmap, *, backing: Any = None
    ) -> None:
        if isinstance(frame, QtGui.QImage):
            self._image = frame
            self._pixmap = None
            self._backing = backing
        else:
            self._pixmap = frame
            self._image = None
            self._backing = None
        self.update()

    def paintEvent(self, event) -> None:
        if self._image is None and self._pixmap is None:
            super().paintEvent(event)
            return
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), QtGui.QColor("#111"))
        src = self._image if self._image is not None else self._pixmap
        target_size = src.size().scaled(
            self.size(),
            QtCore.Qt.KeepAspectRatio,
        )
        x = (self.width() - target_size.width()) // 2
        y = (self.height() - target_size.height()) // 2
        target_rect = QtCore.QRect(
            x, y, target_size.width(), target_size.height()
        )
        if self._image is not None:
            painter.drawImage(target_rect, self._image)
        else:
            painter.drawPixmap(target_rect, self._pixmap)


class CameraControls(QtWidgets.QWidget):
    """Widgets for one column in the compact Camera Settings table."""

    def __init__(self, camera: CameraSettings, parent=None) -> None:
        super().__init__(parent)
        self.channel = camera.channel
        self.trigger_port = camera.trigger_port
        self.enabled = QtWidgets.QCheckBox(f"Camera {camera.channel}")
        self.enabled.setChecked(camera.enabled)
        self.serial = QtWidgets.QLineEdit(camera.serial)
        self.serial.setMaximumWidth(112)
        self.frame_rate = QtWidgets.QSpinBox()
        self.frame_rate.setRange(1, 600)
        self.frame_rate.setSuffix(" Hz")
        self.frame_rate.setValue(camera.frame_rate_hz)
        self.frame_rate.setMaximumWidth(112)
        self.exposure = QtWidgets.QDoubleSpinBox()
        self.exposure.setRange(0, 1_000_000)
        self.exposure.setDecimals(1)
        self.exposure.setSingleStep(100)
        self.exposure.setSuffix(" us")
        self.exposure.setSpecialValueText("Auto (80% period)")
        self.exposure.setValue(camera.exposure_us)
        self.exposure.setMaximumWidth(148)
        self.video_mode = QtWidgets.QComboBox()
        self.video_mode.addItem("Follow", None)
        self.video_mode.addItem("Record", True)
        self.video_mode.addItem("Preview", False)
        self.video_mode.setMaximumWidth(112)
        mode_idx = self.video_mode.findData(camera.save_video)
        self.video_mode.setCurrentIndex(mode_idx if mode_idx >= 0 else 0)
        self.trigger_label = QtWidgets.QLabel(camera.resolved_trigger_port)
        self.trigger_label.setStyleSheet("font-family: Consolas, monospace; color: #334155;")

        roi = camera.roi or (0, 0, 0, 0)
        roi_widget = QtWidgets.QWidget()
        roi_layout = QtWidgets.QGridLayout(roi_widget)
        roi_layout.setContentsMargins(0, 0, 0, 0)
        roi_layout.setHorizontalSpacing(3)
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
            row, pair = divmod(column, 2)
            roi_layout.addWidget(QtWidgets.QLabel(label), row, pair * 2)
            roi_layout.addWidget(widget, row, pair * 2 + 1)

        self.roi_widget = roi_widget
        self.enabled.toggled.connect(self._set_controls_enabled)
        self._set_controls_enabled(camera.enabled)

    @staticmethod
    def _roi_spin(value: int) -> QtWidgets.QSpinBox:
        widget = QtWidgets.QSpinBox()
        widget.setRange(0, 10000)
        widget.setValue(int(value))
        widget.setMaximumWidth(50)
        return widget

    def set_camera(self, camera: CameraSettings) -> None:
        self.enabled.setChecked(camera.enabled)
        self.serial.setText(camera.serial)
        self.frame_rate.setValue(int(camera.frame_rate_hz))
        self.exposure.setValue(float(camera.exposure_us))
        roi = camera.roi or (0, 0, 0, 0)
        self.roi_width.setValue(int(roi[0]))
        self.roi_height.setValue(int(roi[1]))
        self.roi_x.setValue(int(roi[2]))
        self.roi_y.setValue(int(roi[3]))
        self.trigger_port = camera.trigger_port
        self.trigger_label.setText(camera.resolved_trigger_port)
        mode_idx = self.video_mode.findData(camera.save_video)
        self.video_mode.setCurrentIndex(mode_idx if mode_idx >= 0 else 0)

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
            trigger_port=self.trigger_port,
            save_video=self.video_mode.currentData(),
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
            self.video_mode,
            self.trigger_label,
        ):
            widget.setEnabled(enabled)


class MainWindow(QtWidgets.QMainWindow):
    """One window for all setup, preview, recording, and runtime status."""

    LAYOUT_VERSION = 2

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
        self._last_piezo_xrange: tuple[float, float] | None = None
        self._last_secondary_piezo_sample_count = -1
        self._last_secondary_piezo_xrange: tuple[float, float] | None = None
        self._text_refresh_interval_s = 0.10
        self._last_text_refresh_perf = 0.0
        self._label_cache: dict[int, str] = {}
        self._piezo_visual_enabled: bool | None = None
        self._secondary_piezo_visual_enabled: bool | None = None
        self._piezo_selected_for_run = self._initial.piezo.enabled
        self._secondary_piezo_enabled = self._initial.secondary_piezo.enabled
        self._secondary_piezo_selected_for_run = self._initial.secondary_piezo.enabled
        self._custom_syncing = False
        self._program_layouts: dict[str, dict[str, Any]] = {}
        self._layout_ready = False

        self._build_ui()
        self._connect_controller()
        self._apply_state(ControllerState.IDLE)
        self._restore_layout()

        self._refresh_timer = QtCore.QTimer(self)
        self._refresh_timer.setTimerType(QtCore.Qt.PreciseTimer)
        self._refresh_timer.timeout.connect(self._on_refresh_timer)
        self._refresh_timer.start(20)

    def _build_ui(self) -> None:
        root = QtWidgets.QWidget()
        outer = QtWidgets.QVBoxLayout(root)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(8)
        root.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Maximum)
        outer.setAlignment(QtCore.Qt.AlignBottom)
        self.setCentralWidget(root)

        self._session_box = QtWidgets.QGroupBox()
        session_form = QtWidgets.QFormLayout(self._session_box)
        # Let the visible rows determine the scroll content's minimum size.
        session_form.setSizeConstraint(QtWidgets.QLayout.SetMinimumSize)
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
        self._secondary_behavior_port = QtWidgets.QLineEdit(
            self._initial.secondary_behavior_port
        )
        self._secondary_behavior_port.setMaximumWidth(110)
        self._secondary_behavior_port.setPlaceholderText("(optional B2 COM)")
        self._secondary_behavior_port.editingFinished.connect(
            self._update_secondary_piezo_panel_visibility
        )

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
        self._duration_widget = duration_widget
        self._program_profiles = {PROGRAM_P1: self._initial.p1_trials,
                                  PROGRAM_SOUND: self._initial.sound_trials,
                                  PROGRAM_RANDOM_REWARD: self._initial.random_reward,
                                  PROGRAM_OPTICAL: self._initial.optical}
        self._legacy_outputs = {name: getattr(self._initial, name) for name in
                                ("do2_enabled", "do3_enabled", "do3_pulse_width_ms", "do3_interval_s", "do3_hardware_pwm")}
        self._alignment_width = self._initial.do2_single_width_s
        self._shown_program = PROGRAM_ALIGNMENT
        self._nonbehavior_piezo = self._initial.piezo.enabled
        self._custom_tasks: dict[str, CustomTaskDefinition] = dict(self._initial.custom_tasks)
        self._program = QtWidgets.QComboBox()
        self._rebuild_program_choices()
        self._program.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._program.setMinimumContentsLength(20)
        self._open_taskdesigner_button = QtWidgets.QPushButton("Open Taskdesigner…")
        self._open_taskdesigner_button.setToolTip(
            "Open Taskdesigner to build, load, edit, or export custom experimental tasks."
        )
        self._open_taskdesigner_button.clicked.connect(self._open_taskdesigner)
        self._camera_mode = QtWidgets.QComboBox()
        self._camera_mode.addItem("Record videos", True)
        self._camera_mode.addItem("Preview only", False)
        self._camera_mode.setCurrentIndex(self._camera_mode.findData(self._initial.save_video))
        self._camera_mode.setToolTip(
            "Applies to all selected cameras during a task. Preview only keeps live "
            "images and task logs, without AVI files or video frame timestamps."
        )

        self._do2_enabled = QtWidgets.QCheckBox("DO2 — Syringe pulse")
        self._do2_enabled.setChecked(self._initial.do2_enabled)
        self._do3_enabled = QtWidgets.QCheckBox("DO3 — Alignment markers")
        self._do3_enabled.setChecked(self._initial.do3_enabled)
        self._sound_do3_mode = QtWidgets.QComboBox()
        for key, label in SOUND_DO3_MODES.items():
            self._sound_do3_mode.addItem(label, key)
        self._sound_do3_mode.setCurrentIndex(
            max(0, self._sound_do3_mode.findData(SOUND_DO3_MARKERS))
        )
        self._sound_do3_mode.setVisible(False)

        self._do3_width = QtWidgets.QSpinBox()
        self._do3_width.setRange(1, 60_000)
        self._do3_width.setSuffix(" ms")
        self._do3_width.setValue(self._initial.do3_pulse_width_ms)
        self._do3_width.setToolTip(
            "Active-high Harp DO3 marker width."
        )
        self._do3_interval = QtWidgets.QDoubleSpinBox()
        self._do3_interval.setRange(0.1, 86_400.0)
        self._do3_interval.setDecimals(3)
        self._do3_interval.setSingleStep(1.0)
        self._do3_interval.setSuffix(" s")
        self._do3_interval.setValue(self._initial.do3_interval_s)
        self._do3_interval.setToolTip(
            "Elapsed time between periodic DO3 markers (1.0 s = 1 Hz on Hardware PWM)."
        )
        self._do3_hardware_pwm = QtWidgets.QCheckBox("Hardware PWM when eligible (1–500 Hz)")
        self._do3_hardware_pwm.setChecked(self._initial.do3_hardware_pwm)
        self._do3_hardware_pwm.setToolTip(
            "Use Harp DO3 on-board Hardware PWM when interval/width match 1–500 Hz and 1–99% duty; "
            "otherwise fall back to PC intervals with hardware single-pulse width."
        )
        self._do3_timing_hint = QtWidgets.QLabel("")
        self._do3_timing_hint.setWordWrap(True)
        self._do3_timing_hint.setStyleSheet("color:#475569; font-size:11px;")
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
        self._do2_enabled.toggled.connect(self._update_output_controls)
        self._do3_enabled.toggled.connect(self._update_output_controls)
        self._do3_width.valueChanged.connect(self._update_output_controls)
        self._do3_interval.valueChanged.connect(self._update_output_controls)
        self._do3_hardware_pwm.toggled.connect(self._update_output_controls)
        self._sound_do3_mode.currentIndexChanged.connect(self._update_output_controls)

        session_form.addRow("Data root", root_row)
        session_form.addRow("Subject ID", self._subject)
        session_form.addRow("Session name", self._session_name)
        session_form.addRow("Harp Behavior", self._behavior_port)
        session_form.addRow("Secondary Harp (B2)", self._secondary_behavior_port)
        session_form.addRow("Duration", duration_widget)
        session_form.addRow("Program", self._program)
        session_form.addRow("Taskdesigner", self._open_taskdesigner_button)
        session_form.addRow("Camera mode", self._camera_mode)
        session_form.addRow(self._do2_enabled)
        session_form.addRow("Syringe delay", self._do2_single_delay)
        session_form.addRow("Syringe width", self._do2_single_width)
        session_form.addRow(self._do3_enabled)
        session_form.addRow("DO3 mode", self._sound_do3_mode)
        session_form.addRow("Marker width", self._do3_width)
        session_form.addRow("Marker interval", self._do3_interval)
        session_form.addRow("DO3 timing", self._do3_hardware_pwm)
        session_form.addRow("", self._do3_timing_hint)
        self._trial_box = QtWidgets.QGroupBox("Paired trials")
        trial_form = QtWidgets.QFormLayout(self._trial_box)
        self._trial_form = trial_form
        self._trial_delay = self._seconds_control(0, 86_400, 30)
        self._trial_count = QtWidgets.QSpinBox()
        self._trial_count.setRange(1, 1_000_000)
        self._iti_min = self._seconds_control(0, 86_400, 5)
        self._iti_max = self._seconds_control(0, 86_400, 7)
        self._syringe_offset = self._seconds_control(-86_400, 86_400, 0)
        self._syringe_offset.setToolTip("Relative to P1/sound onset: negative = syringe first; positive = syringe later.")
        self._post_trial = self._seconds_control(0, 86_400, 5)
        for label, widget in (("Initial delay", self._trial_delay), ("Total trials", self._trial_count),
                              ("ITI minimum", self._iti_min), ("ITI maximum", self._iti_max),
                              ("Syringe offset", self._syringe_offset), ("Post-trial recording", self._post_trial)):
            trial_form.addRow(label, widget)
        self._trial_note = QtWidgets.QLabel()
        self._trial_note.setWordWrap(True)
        trial_form.addRow(self._trial_note)
        self._reward_box = QtWidgets.QGroupBox("Reward / infusion delivery")
        self._reward_form = QtWidgets.QFormLayout(self._reward_box)
        self._reward_output = QtWidgets.QComboBox()
        self._reward_output.addItem("P0 reward", "p0")
        self._reward_output.addItem("DO2 syringe pump", "do2")
        self._reward_output.setCurrentIndex(max(0, self._reward_output.findData(self._initial.random_reward.output)))
        self._reward_p0_width = QtWidgets.QSpinBox()
        self._reward_p0_width.setRange(1, 60_000)
        self._reward_p0_width.setSuffix(" ms")
        self._reward_p0_width.setValue(self._initial.random_reward.p0_width_ms)
        self._reward_do2_width = self._seconds_control(0.001, 86_400, self._initial.random_reward.do2_width_s)
        self._reward_iti_mode = QtWidgets.QComboBox()
        self._reward_iti_mode.setSizeAdjustPolicy(
            QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self._reward_iti_mode.setMinimumContentsLength(14)
        for key, label in RANDOM_REWARD_ITI_MODES.items():
            self._reward_iti_mode.addItem(label, key)
        self._reward_iti_mode.setCurrentIndex(
            max(0, self._reward_iti_mode.findData(self._initial.random_reward.iti_mode))
        )
        self._reward_iti_mode.setToolTip(
            "End-to-start waits ITI after the pulse ends (default). "
            "Onset-to-onset paces pulse onsets at a fixed rhythm without adding pulse width."
        )
        self._reward_form.addRow("Delivery output", self._reward_output)
        self._reward_form.addRow("P0 pulse width", self._reward_p0_width)
        self._reward_form.addRow("DO2 pulse width", self._reward_do2_width)
        self._reward_form.addRow("ITI timing", self._reward_iti_mode)
        reward_note = QtWidgets.QLabel(
            "Delivery pulses on P0/DO2 independently.\n"
            "B1 DO3 sends pure periodic alignment markers."
        )
        reward_note.setWordWrap(True)
        self._reward_form.addRow(reward_note)
        self._reward_output.currentIndexChanged.connect(self._update_delivery_controls)
        self._reward_iti_mode.currentIndexChanged.connect(self._update_trial_note)
        self._update_delivery_controls()
        self._p1_box = QtWidgets.QGroupBox("P1 — 12 V supply output")
        p1_form = QtWidgets.QFormLayout(self._p1_box)
        self._p1_width = QtWidgets.QSpinBox()
        self._p1_width.setRange(1, 60_000)
        self._p1_width.setSuffix(" ms")
        self._p1_width.setValue(self._initial.p1_pulse_width_ms)
        p1_form.addRow("Pulse width", self._p1_width)
        self._sound_box = QtWidgets.QGroupBox("Sound Card")
        sound_form = QtWidgets.QFormLayout(self._sound_box)
        self._sound_form = sound_form
        self._sound_port = QtWidgets.QLineEdit(self._initial.sound_port)
        self._sound_id = QtWidgets.QSpinBox()
        self._sound_id.setRange(0, 31)
        self._sound_id.setValue(self._initial.sound_id)
        self._sound_duration = self._seconds_control(0.001, 86_400, self._initial.sound_duration_s)
        self._control_sound_enabled = QtWidgets.QCheckBox("Control sound (no infusion)")
        self._control_sound_enabled.setChecked(self._initial.control_sound_enabled)
        self._control_sound_enabled.setToolTip(
            "Add a second stored sound played on separate trials without triggering DO2."
        )
        self._control_sound_id = QtWidgets.QSpinBox()
        self._control_sound_id.setRange(0, 31)
        self._control_sound_id.setValue(self._initial.control_sound_id)
        self._control_sound_duration = self._seconds_control(
            0.001, 86_400, self._initial.control_sound_duration_s
        )
        self._control_sound_trials = QtWidgets.QSpinBox()
        self._control_sound_trials.setRange(1, 1_000_000)
        self._control_sound_trials.setValue(self._initial.control_sound_trials)
        self._sound_trial_order = QtWidgets.QComboBox()
        for key, label in SOUND_TRIAL_ORDERS.items():
            self._sound_trial_order.addItem(label, key)
        self._sound_trial_order.setCurrentIndex(
            max(0, self._sound_trial_order.findData(self._initial.sound_trial_order))
        )
        self._control_sound_enabled.toggled.connect(self._update_sound_controls)
        sound_form.addRow("Port", self._sound_port)
        sound_form.addRow("Stored Sound ID", self._sound_id)
        sound_form.addRow("Playback duration", self._sound_duration)
        sound_form.addRow(self._control_sound_enabled)
        sound_form.addRow("Control Sound ID", self._control_sound_id)
        sound_form.addRow("Control duration", self._control_sound_duration)
        sound_form.addRow("Control trials", self._control_sound_trials)
        sound_form.addRow("Trial order", self._sound_trial_order)
        session_form.addRow(self._reward_box)
        session_form.addRow(self._trial_box)
        session_form.addRow(self._p1_box)
        session_form.addRow(self._sound_box)
        self._optical_box = QtWidgets.QGroupBox("P2 optical protocols — repeat each trial")
        optical_layout = QtWidgets.QVBoxLayout(self._optical_box)
        self._optical_controls = {}

        b2_box = QtWidgets.QGroupBox("Secondary Harp B2 (Hardware PWM Burst — DO0–DO3)")
        b2_layout = QtWidgets.QVBoxLayout(b2_box)
        b2_port_row = QtWidgets.QFormLayout()
        b2_port_row.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
        self._b2_pwm_port = QtWidgets.QLineEdit(self._initial.optical.b2_do2.port or "COM6")
        self._b2_pwm_port.setPlaceholderText("COM6")
        self._b2_pwm_port.setMaximumWidth(110)
        self._b2_pwm_port.setToolTip("Secondary Harp Behavior COM port shared by B2 DO0–DO3 Hardware PWM channels.")
        b2_port_row.addRow("Secondary COM port", self._b2_pwm_port)
        b2_layout.addLayout(b2_port_row)
        self._b2_pwm_tabs = QtWidgets.QTabWidget()
        self._b2_pwm_controls: dict[str, OpticalPwmBurstControls] = {}
        for ch in B2_PWM_CHANNELS:
            label = B2_PWM_LABELS[ch]
            short_name = label.split(" ", 1)[1]
            pwm_card = OpticalPwmBurstControls(
                getattr(self._initial.optical, ch),
                channel_label=label,
                shared_port_edit=self._b2_pwm_port,
            )
            pwm_card.test_button.clicked.connect(
                lambda checked=False, c=ch: self._test_b2_pwm(c)
            )
            tab_idx = self._b2_pwm_tabs.addTab(pwm_card, short_name)
            pwm_card.toggled.connect(
                lambda enabled, i=tab_idx, name=short_name: self._b2_pwm_tabs.setTabText(
                    i, f"{name} (ON)" if enabled else name
                )
            )
            pwm_card.toggled.connect(self._update_output_controls)
            if pwm_card.isChecked():
                self._b2_pwm_tabs.setTabText(tab_idx, f"{short_name} (ON)")
            self._b2_pwm_controls[ch] = pwm_card
        self._b2_pwm_tabs.setCurrentIndex(2)
        b2_layout.addWidget(self._b2_pwm_tabs)
        self._b2_do2_controls = self._b2_pwm_controls[B2_DO2]

        for channel, label, reg_name in (
            (P2_DO, "P2 DO", "PulseDOPort2"),
            (P2_DIO, "P2 DIO", "PulseSupplyPort2"),
            (LED0, "LED0 (Laser 0.10–5.00 V)", "PulseLed0"),
            (LED1, "LED1 (Laser 0.10–5.00 V)", "PulseLed1"),
        ):
            card = OpticalChannelControls(
                label,
                getattr(self._initial.optical, channel),
                adjustable_voltage=channel in (LED0, LED1),
                hardware_pulse=self._initial.optical.hardware_pulse_enabled(channel),
                allow_hardware_pulse_toggle=True,
                hardware_register_name=reg_name,
            )
            card.test_button.clicked.connect(lambda checked=False, c=channel: self._test_optical_pulse(c))
            self._optical_controls[channel] = card
            optical_layout.addWidget(card)
            if channel == P2_DO:
                optical_layout.addWidget(b2_box)
        optical_note = QtWidgets.QLabel(
            "B2 DO0–DO3 (Hardware PWM Burst) run autonomous finite PWM bursts on a secondary Harp Behavior board "
            "(default COM6) via PwmFrequencyDO*/PwmDutyCycleDO*/PulseDO*/PwmStart with zero inter-pulse USB jitter. "
            "P2 DO, P2 DIO, LED0, and LED1 default to Harp MCU single-pulse width timing (Pulse*, integer 1–60,000 ms) "
            "and can be switched individually to PC-timed. "
            "P2 DIO requires Harp firmware with the DIO mimic fix (leave P2 valve and supply-return unused). "
            "LED0 and LED1 regulate 2–100 mA constant current: connect a 50 Ω shunt resistor across A (+) and K (-) "
            "to generate 0.10–5.00 V for analog laser modulation (do not short K to GND).")
        optical_note.setWordWrap(True)
        optical_layout.addWidget(optical_note)
        session_form.addRow(self._optical_box)
        self._behavior_editors = {
            PROGRAM_GONOGO: BehavioralEditor(self._initial.gonogo),
            PROGRAM_AUDITORY: BehavioralEditor(self._initial.aud_response, self._initial.auditory_protocols),
        }
        for editor in self._behavior_editors.values():
            session_form.addRow(editor)
            editor.changed.connect(self._update_behavior_threshold)
            editor.protocols_changed.connect(lambda: save_settings(self._collect_settings(), self._settings_path))
        self._custom_task_box = QtWidgets.QGroupBox("Custom Task (Taskdesigner)")
        custom_layout = QtWidgets.QVBoxLayout(self._custom_task_box)
        self._custom_summary = QtWidgets.QLabel("")
        self._custom_summary.setWordWrap(True)
        custom_layout.addWidget(self._custom_summary)

        self._custom_task_form = QtWidgets.QFormLayout()
        self._custom_task_form.setFieldGrowthPolicy(
            QtWidgets.QFormLayout.AllNonFixedFieldsGrow
        )
        self._custom_trials_spin = QtWidgets.QSpinBox()
        self._custom_trials_spin.setRange(1, 100_000)
        self._custom_initial_delay_spin = self._seconds_control(0.0, 86_400.0, 0.0)
        self._custom_initial_delay_spin.setDecimals(2)
        self._custom_initial_delay_spin.setToolTip(
            "Delay from camera-triggered recording start before Trial 1 begins. Set to 0 s to start immediately."
        )
        self._custom_post_trial_spin = self._seconds_control(0.0, 86_400.0, 5.0)
        self._custom_post_trial_spin.setDecimals(2)
        self._custom_do3_check = QtWidgets.QCheckBox("Enable B1 DO3 alignment markers")

        self._custom_step_combo = QtWidgets.QComboBox()
        self._custom_step_output = QtWidgets.QComboBox()
        self._custom_step_voltage = QtWidgets.QDoubleSpinBox()
        self._custom_step_voltage.setRange(LED_MIN_VOLTAGE_V, LED_MAX_VOLTAGE_V)
        self._custom_step_voltage.setDecimals(2)
        self._custom_step_voltage.setSingleStep(0.05)
        self._custom_step_voltage.setValue(5.0)
        self._update_custom_voltage_suffix(5.0)
        self._custom_step_voltage.setToolTip(
            "Target voltage across a 50 Ω shunt resistor between A (+) and K (-): "
            "0.10–5.00 V (2–100 mA constant-current DAC)."
        )
        self._custom_step_delay = QtWidgets.QDoubleSpinBox()
        self._custom_step_delay.setRange(0.0, 3_600_000.0)
        self._custom_step_delay.setDecimals(1)
        self._custom_step_delay.setSuffix(" ms")
        self._custom_step_freq = QtWidgets.QDoubleSpinBox()
        self._custom_step_freq.setRange(0.01, 250.0)
        self._custom_step_freq.setDecimals(2)
        self._custom_step_freq.setSingleStep(1.0)
        self._custom_step_freq.setSuffix(" Hz")
        self._custom_step_freq.setToolTip("Pulse repetition frequency (updates Pulse period).")
        self._custom_step_duty = QtWidgets.QDoubleSpinBox()
        self._custom_step_duty.setRange(0.1, 99.9)
        self._custom_step_duty.setDecimals(1)
        self._custom_step_duty.setSingleStep(5.0)
        self._custom_step_duty.setSuffix(" %")
        self._custom_step_duty.setToolTip("Pulse HIGH percentage per period (updates Duration / width).")
        self._custom_step_duration = QtWidgets.QDoubleSpinBox()
        self._custom_step_duration.setRange(0.0, 3_600_000.0)
        self._custom_step_duration.setDecimals(1)
        self._custom_step_duration.setSuffix(" ms")
        self._custom_step_pulse_count = QtWidgets.QSpinBox()
        self._custom_step_pulse_count.setRange(1, 1_000_000)
        self._custom_step_interval = QtWidgets.QDoubleSpinBox()
        self._custom_step_interval.setRange(4.0, 86_400_000.0)
        self._custom_step_interval.setDecimals(1)
        self._custom_step_interval.setSuffix(" ms")
        self._custom_step_randomize = QtWidgets.QCheckBox("Randomize uniform range")
        self._custom_step_max_duration = QtWidgets.QDoubleSpinBox()
        self._custom_step_max_duration.setRange(0.0, 3_600_000.0)
        self._custom_step_max_duration.setDecimals(1)
        self._custom_step_max_duration.setSuffix(" ms")
        self._custom_step_sound_slot = QtWidgets.QSpinBox()
        self._custom_step_sound_slot.setRange(0, 31)

        self._custom_task_form.addRow("Trials", self._custom_trials_spin)
        self._custom_task_form.addRow("Initial delay", self._custom_initial_delay_spin)
        self._custom_task_form.addRow("Post-trial tail", self._custom_post_trial_spin)
        self._custom_task_form.addRow(self._custom_do3_check)
        self._custom_task_form.addRow("Stimulation / trial step", self._custom_step_combo)
        self._custom_task_form.addRow("Channel", self._custom_step_output)
        self._custom_task_form.addRow("Laser voltage (50 Ω)", self._custom_step_voltage)
        self._custom_task_form.addRow("Onset delay", self._custom_step_delay)
        self._custom_task_form.addRow("Frequency", self._custom_step_freq)
        self._custom_task_form.addRow("Duty cycle", self._custom_step_duty)
        self._custom_task_form.addRow("Duration / width", self._custom_step_duration)
        self._custom_task_form.addRow("Pulse count", self._custom_step_pulse_count)
        self._custom_task_form.addRow("Pulse period", self._custom_step_interval)
        self._custom_task_form.addRow(self._custom_step_randomize)
        self._custom_task_form.addRow("Maximum duration", self._custom_step_max_duration)
        self._custom_task_form.addRow("Sound slot (0-31)", self._custom_step_sound_slot)
        custom_layout.addLayout(self._custom_task_form)

        self._custom_test_step_button = QtWidgets.QPushButton("Test step pulse")
        self._custom_test_step_button.setToolTip(
            "Send one immediate pulse or sound using the displayed step settings."
        )
        self._custom_test_step_button.clicked.connect(self._test_custom_step_output)
        custom_layout.addWidget(self._custom_test_step_button)

        for widget in (
            self._custom_trials_spin,
            self._custom_initial_delay_spin,
            self._custom_post_trial_spin,
        ):
            widget.valueChanged.connect(self._commit_custom_task_fields)
        self._custom_do3_check.toggled.connect(self._commit_custom_task_fields)
        self._custom_step_combo.currentIndexChanged.connect(self._load_custom_step_fields)
        self._custom_step_output.currentIndexChanged.connect(lambda _idx=0: self._commit_custom_step_fields())
        self._custom_step_voltage.valueChanged.connect(self._update_custom_voltage_suffix)
        self._custom_step_voltage.valueChanged.connect(lambda _v=0: self._commit_custom_step_fields())
        self._custom_step_delay.valueChanged.connect(lambda _v=0: self._commit_custom_step_fields())
        self._custom_step_freq.valueChanged.connect(self._on_custom_step_freq_or_duty_changed)
        self._custom_step_duty.valueChanged.connect(self._on_custom_step_freq_or_duty_changed)
        self._custom_step_duration.valueChanged.connect(
            lambda _v=0: self._commit_custom_step_fields(sync_freq_duty=True)
        )
        self._custom_step_pulse_count.valueChanged.connect(lambda _v=0: self._commit_custom_step_fields())
        self._custom_step_interval.valueChanged.connect(
            lambda _v=0: self._commit_custom_step_fields(sync_freq_duty=True)
        )
        self._custom_step_randomize.toggled.connect(lambda _b=False: self._commit_custom_step_fields())
        self._custom_step_max_duration.valueChanged.connect(lambda _v=0: self._commit_custom_step_fields())
        self._custom_step_sound_slot.valueChanged.connect(lambda _v=0: self._commit_custom_step_fields())

        custom_btns = QtWidgets.QHBoxLayout()
        self._edit_custom_task_button = QtWidgets.QPushButton("Edit in Taskdesigner…")
        self._edit_custom_task_button.clicked.connect(self._open_taskdesigner)
        self._export_custom_task_button = QtWidgets.QPushButton("Export task JSON…")
        self._export_custom_task_button.clicked.connect(self._export_current_custom_task)
        custom_btns.addWidget(self._edit_custom_task_button)
        custom_btns.addWidget(self._export_custom_task_button)
        custom_layout.addLayout(custom_btns)
        session_form.addRow(self._custom_task_box)
        self._session_form = session_form
        self._program.currentIndexChanged.connect(self._change_program)
        self._video_encoder = QtWidgets.QComboBox()
        for key, label in VIDEO_ENCODERS.items():
            self._video_encoder.addItem(label, key)
        self._video_encoder.setCurrentIndex(
            max(0, self._video_encoder.findData(self._initial.video_encoder))
        )
        self._video_encoder.setToolTip(
            "GPU H.264 NVENC (.mp4) encodes Mono8 frames on the RTX GPU with -bf 0 "
            "frame-accurate seeking and fragmented MP4 crash resilience for DeepLabCut; "
            "falls back to CPU FMP4 (.avi) automatically if FFmpeg/NVENC is unavailable."
        )
        self._camera_mode.currentIndexChanged.connect(self._on_global_camera_mode_changed)
        session_form.addRow("Video format", self._video_encoder)
        self._update_output_controls()
        self._session_scroll = QtWidgets.QScrollArea()
        self._session_scroll.setWidgetResizable(True)
        self._session_scroll.setMinimumSize(230, 100)
        self._session_scroll.setWidget(self._session_box)

        self._camera_settings_box = QtWidgets.QGroupBox()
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
            card.enabled.toggled.connect(self._update_camera_mode)
            card.video_mode.currentIndexChanged.connect(self._update_camera_mode)
            camera_layout.addWidget(card.enabled, 0, channel + 1)
            camera_layout.addWidget(card.serial, 1, channel + 1)
            camera_layout.addWidget(card.frame_rate, 2, channel + 1)
            camera_layout.addWidget(card.exposure, 3, channel + 1)
            camera_layout.addWidget(card.roi_widget, 4, channel + 1)
            camera_layout.addWidget(card.video_mode, 5, channel + 1)
            camera_layout.addWidget(card.trigger_label, 6, channel + 1)
        for row, label in enumerate(
            ("Selected", "Serial", "Harp trigger", "Exposure", "ROI (W/H/X/Y)", "Save mode", "Trigger pin")
        ):
            camera_layout.addWidget(QtWidgets.QLabel(label), row, 0)
        camera_layout.setRowStretch(7, 1)
        self._camera_settings_scroll = QtWidgets.QScrollArea()
        self._camera_settings_scroll.setWidgetResizable(True)
        self._camera_settings_scroll.setMinimumSize(240, 100)
        self._camera_settings_scroll.setWidget(self._camera_settings_box)

        self._piezo_container = QtWidgets.QWidget()
        piezo_container_layout = QtWidgets.QVBoxLayout(self._piezo_container)
        piezo_container_layout.setContentsMargins(0, 0, 0, 0)
        piezo_container_layout.setSpacing(4)

        self._piezo_box = QtWidgets.QGroupBox("Piezo Detector")
        self._piezo_box.setCheckable(True)
        self._piezo_box.setChecked(self._initial.piezo.enabled)
        self._piezo_box.setMinimumSize(220, 134)
        piezo_layout = QtWidgets.QVBoxLayout(self._piezo_box)
        piezo_layout.setContentsMargins(6, 6, 6, 4)
        piezo_layout.setSpacing(2)
        (
            self._piezo_plot,
            self._piezo_zero_line,
            self._piezo_threshold_line,
            self._piezo_curve,
            self._piezo_metrics,
        ) = self._create_piezo_plot_widgets(
            self._initial.piezo,
            curve_color=(40, 120, 220),
        )
        self._last_piezo_xrange = (0.0, float(self._initial.piezo.trace_window_s))
        piezo_layout.addWidget(self._piezo_plot, 1)
        piezo_layout.addWidget(self._piezo_metrics)
        self._piezo_box.toggled.connect(self._on_piezo_toggled)
        piezo_container_layout.addWidget(self._piezo_box, 1)

        self._secondary_piezo_panel = QtWidgets.QGroupBox("Secondary Piezo (B2:ADC0)")
        self._secondary_piezo_panel.setCheckable(True)
        self._secondary_piezo_panel.setChecked(self._initial.secondary_piezo.enabled)
        self._secondary_piezo_panel.setMinimumSize(220, 134)
        sec_piezo_layout = QtWidgets.QVBoxLayout(self._secondary_piezo_panel)
        sec_piezo_layout.setContentsMargins(6, 6, 6, 4)
        sec_piezo_layout.setSpacing(2)
        (
            self._secondary_piezo_plot,
            self._secondary_piezo_zero_line,
            self._secondary_piezo_threshold_line,
            self._secondary_piezo_curve,
            self._secondary_piezo_metrics,
        ) = self._create_piezo_plot_widgets(
            self._initial.secondary_piezo,
            curve_color=(16, 185, 129),
        )
        self._last_secondary_piezo_xrange = (
            0.0,
            float(self._initial.secondary_piezo.trace_window_s),
        )
        sec_piezo_layout.addWidget(self._secondary_piezo_plot, 1)
        sec_piezo_layout.addWidget(self._secondary_piezo_metrics)
        self._secondary_piezo_panel.toggled.connect(self._on_secondary_piezo_toggled)
        self._secondary_piezo_panel.setVisible(self._initial.secondary_piezo.enabled)
        piezo_container_layout.addWidget(self._secondary_piezo_panel, 1)
        self._piezo_scroll = QtWidgets.QScrollArea()
        self._piezo_scroll.setWidgetResizable(True)
        self._piezo_scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        self._piezo_scroll.setMinimumSize(240, 115)
        self._piezo_scroll.setWidget(self._piezo_container)
        self._camera_panels = {}
        for channel in (0, 1):
            box = QtWidgets.QGroupBox()
            box.setMinimumSize(160, 120)
            layout = QtWidgets.QVBoxLayout(box)
            layout.setContentsMargins(6, 4, 6, 4)
            layout.setSpacing(3)
            view = AspectImage(f"Camera {channel}: preview not started")
            metrics = QtWidgets.QLabel("Idle")
            metrics.setTextFormat(QtCore.Qt.RichText)
            metrics.setWordWrap(True)
            metrics.setStyleSheet("font-family: Consolas, monospace;")
            layout.addWidget(view, 1)
            layout.addWidget(metrics)
            self._camera_panels[channel] = box
            self._views[channel] = view
            self._metrics[channel] = metrics
        self._behavior_dashboard = BehavioralDashboard()
        self._behavior_dashboard.hide()

        controls = QtWidgets.QHBoxLayout()
        self._preview_button = QtWidgets.QPushButton("Start Preview")
        self._preview_button.clicked.connect(self._start_preview)
        self._stop_preview_button = QtWidgets.QPushButton("Stop Preview")
        self._stop_preview_button.clicked.connect(
            self._controller.stop_preview
        )
        self._record_button = QtWidgets.QPushButton("Start task")
        self._record_button.setStyleSheet(
            "QPushButton { font-weight:bold; color:#b00020; }"
        )
        self._record_button.clicked.connect(self._start_recording)
        self._stop_record_button = QtWidgets.QPushButton("Stop task")
        self._stop_record_button.clicked.connect(
            self._controller.stop_recording
        )
        self._test_do2_button = QtWidgets.QPushButton("Test DO2 Pulse")
        self._test_do2_button.setToolTip(
            "Send one immediate DO2 pulse using the displayed syringe width."
        )
        self._test_do2_button.clicked.connect(self._test_do2_pulse)
        self._test_do3_button = QtWidgets.QPushButton("Test DO3 Pulse")
        self._test_do3_button.setToolTip(
            "Send one immediate DO3 pulse using the displayed marker width."
        )
        self._test_do3_button.clicked.connect(self._test_do3_pulse)
        self._test_p1_button = QtWidgets.QPushButton("Test P1 Pulse")
        self._test_p1_button.clicked.connect(self._test_p1_pulse)
        self._test_sound_button = QtWidgets.QPushButton("Test Sound")
        self._test_sound_button.clicked.connect(self._test_sound)
        self._test_control_sound_button = QtWidgets.QPushButton("Test Control Sound")
        self._test_control_sound_button.clicked.connect(self._test_control_sound)
        self._test_delivery_button = QtWidgets.QPushButton("Test delivery")
        self._test_delivery_button.clicked.connect(self._test_delivery_pulse)
        for button in (
            self._preview_button,
            self._stop_preview_button,
            self._record_button,
            self._stop_record_button,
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
        behavior_controls = QtWidgets.QHBoxLayout()
        self._finish_trial_button = QtWidgets.QPushButton("Finish current trial")
        self._finish_trial_button.clicked.connect(self._controller.finish_current_trial)
        self._manual_reward_button = QtWidgets.QPushButton("Manual reward (Shift+1)")
        self._manual_reward_button.clicked.connect(self._controller.manual_reward)
        self._reward_shortcut = QtGui.QShortcut(QtGui.QKeySequence("Shift+1"), self)
        self._reward_shortcut.setContext(QtCore.Qt.ApplicationShortcut)
        self._reward_shortcut.setAutoRepeat(False)
        self._reward_shortcut.activated.connect(self._controller.manual_reward)
        self._test_reward_button = QtWidgets.QPushButton("Test reward (P0)")
        self._test_reward_button.clicked.connect(lambda: self._controller.test_reward(self._collect_settings()))
        for button in (self._finish_trial_button, self._manual_reward_button, self._test_reward_button):
            behavior_controls.addWidget(button)
        self._behavior_controls = QtWidgets.QWidget()
        self._behavior_controls.setLayout(behavior_controls)
        outer.addWidget(self._behavior_controls)
        test_controls = QtWidgets.QHBoxLayout()
        for button in (self._test_do2_button, self._test_do3_button, self._test_p1_button,
                       self._test_sound_button, self._test_control_sound_button, self._test_delivery_button):
            button.setMinimumHeight(28)
            test_controls.addWidget(button)
        test_controls.addStretch(1)
        outer.addLayout(test_controls)

        status_box = QtWidgets.QGroupBox()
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
        self._program_status = QtWidgets.QLabel("")
        self._program_status.setWordWrap(True)
        status_layout.addWidget(self._status)
        status_layout.addWidget(self._output)
        status_layout.addWidget(self._harp_status)
        # Progress, critical errors and Stop stay outside the rearrangeable panels.
        outer.addWidget(self._program_status)
        outer.addWidget(self._error)
        self._status_scroll = QtWidgets.QScrollArea()
        self._status_scroll.setWidgetResizable(True)
        self._status_scroll.setMinimumSize(120, 45)
        self._status_scroll.setWidget(status_box)
        self._install_docks(self._status_scroll)

        self._settings_widgets = [
            self._session_box,
            self._camera_settings_box,
        ]
        self._set_piezo_visual_enabled(self._piezo_box.isChecked())
        self._set_secondary_piezo_visual_enabled(self._secondary_piezo_panel.isChecked())
        self._program.setCurrentIndex(max(0, self._program.findData(self._initial.program)))
        self._change_program()
        self._update_camera_mode()
        self.resize(1450, 900)

    @staticmethod
    def _create_piezo_plot_widgets(
        piezo_cfg,
        *,
        curve_color: tuple[int, int, int],
    ) -> tuple[pg.PlotWidget, pg.InfiniteLine, pg.InfiniteLine, pg.PlotDataItem, QtWidgets.QLabel]:
        class _CompactPiezoPlot(pg.PlotWidget):
            """Keep PlotWidget compact enough for stacked primary + secondary live traces."""

            def sizeHint(self) -> QtCore.QSize:
                return QtCore.QSize(280, 100)

            def minimumSizeHint(self) -> QtCore.QSize:
                return QtCore.QSize(180, 90)

        plot = _CompactPiezoPlot(background="#111111")
        plot.setMinimumSize(180, 90)
        plot.setMouseEnabled(x=False, y=False)
        plot.setMenuEnabled(False)
        plot.showGrid(x=True, y=True, alpha=0.18)
        plot.setLabel("left", "Voltage", units="V")
        plot.setLabel("bottom", "Time", units="s")
        plot.setYRange(piezo_cfg.display_min_v, piezo_cfg.display_max_v, padding=0)
        plot.setXRange(0.0, piezo_cfg.trace_window_s, padding=0)
        plot.enableAutoRange(x=False, y=False)
        for axis_name in ("left", "bottom"):
            plot.getPlotItem().getAxis(axis_name).setCacheMode(
                QtWidgets.QGraphicsItem.DeviceCoordinateCache
            )
        zero_line = pg.InfiniteLine(
            pos=0.0, angle=0, pen=pg.mkPen("#888888", width=1)
        )
        threshold_line = pg.InfiniteLine(
            pos=piezo_cfg.threshold_v,
            angle=0,
            pen=pg.mkPen("#ffb000", width=1, style=QtCore.Qt.DashLine),
        )
        plot.addItem(zero_line)
        plot.addItem(threshold_line)
        curve = plot.plot(pen=pg.mkPen(curve_color, width=1))
        metrics = QtWidgets.QLabel("Idle | 0.000 V | 0.0 Hz | 0 samples")
        metrics.setMinimumHeight(18)
        metrics.setWordWrap(True)
        metrics.setStyleSheet("font-family: Consolas, monospace;")
        return plot, zero_line, threshold_line, curve, metrics

    def _active_camera_trigger_ports(self) -> set[str]:
        ports: set[str] = set()
        for ch, card in self._camera_controls.items():
            if card.isChecked():
                trig = str(card.trigger_port or ("DO0" if ch == 0 else "DO1"))
                if trig:
                    ports.add(trig)
        return ports

    @staticmethod
    def _seconds_control(minimum, maximum, value):
        widget = QtWidgets.QDoubleSpinBox()
        widget.setRange(minimum, maximum)
        widget.setDecimals(3)
        widget.setSuffix(" s")
        widget.setValue(value)
        return widget

    @staticmethod
    def _is_custom_program(program: str | None) -> bool:
        return isinstance(program, str) and program.startswith(CUSTOM_PROGRAM_PREFIX)

    def _active_custom_task(self, program: str | None = None) -> CustomTaskDefinition | None:
        key = self._program.currentData() if program is None else program
        if not self._is_custom_program(key):
            return None
        return self._custom_tasks.get(key[len(CUSTOM_PROGRAM_PREFIX) :])

    def _program_display_label(self, program: str | None) -> str:
        if program in PROGRAM_LABELS:
            return PROGRAM_LABELS[program]
        task = self._active_custom_task(program)
        if task is not None:
            return task.name
        return str(program or "")

    def _rebuild_program_choices(self, selected: str | None = None) -> None:
        target = selected if selected is not None else self._program.currentData()
        blocker = QtCore.QSignalBlocker(self._program)
        self._program.clear()
        for key, label in PROGRAM_LABELS.items():
            self._program.addItem(label, key)
        for task in self._custom_tasks.values():
            self._program.addItem(f"Custom: {task.name}", task.program_key)
        if target is not None:
            idx = self._program.findData(target)
            if idx >= 0:
                self._program.setCurrentIndex(idx)
        del blocker

    def _open_taskdesigner(self) -> None:
        if self._controller.state not in (ControllerState.IDLE, ControllerState.PREVIEWING):
            return
        current = self._collect_settings()
        dialog = TaskdesignerDialog(current, initial_program=current.program, parent=self)
        if dialog.exec() == QtWidgets.QDialog.Accepted:
            updated = dialog.updated_settings(select_current=(dialog.selected_program_key is not None))
            self._behavior_port.setText(updated.behavior_port)
            self._secondary_behavior_port.setText(updated.secondary_behavior_port)
            self._sound_port.setText(updated.sound_port)
            for cam in updated.cameras:
                if cam.channel in self._camera_controls:
                    self._camera_controls[cam.channel].set_camera(cam)
            enc_idx = self._video_encoder.findData(updated.video_encoder)
            if enc_idx >= 0:
                self._video_encoder.setCurrentIndex(enc_idx)
            mode_idx = self._camera_mode.findData(updated.save_video)
            if mode_idx >= 0:
                b = QtCore.QSignalBlocker(self._camera_mode)
                self._camera_mode.setCurrentIndex(mode_idx)
                del b
            self._nonbehavior_piezo = updated.piezo.enabled
            self._piezo_box.setChecked(updated.piezo.enabled)
            self._secondary_piezo_enabled = updated.secondary_piezo.enabled
            self._secondary_piezo_panel.setChecked(updated.secondary_piezo.enabled)
            self._custom_tasks = dict(updated.custom_tasks)
            self._rebuild_program_choices(selected=updated.program)
            self._change_program()
            self._update_camera_mode()
            self._update_secondary_piezo_panel_visibility()
            save_settings(self._collect_settings(), self._settings_path)

    def _export_current_custom_task(self) -> None:
        task = self._active_custom_task()
        if task is None:
            return
        suggested = f"{task.id}.json"
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Export Custom Task JSON",
            suggested,
            "JSON files (*.json);;All files (*.*)",
        )
        if path:
            save_task_file(path, task)

    def _remember_profile(self) -> None:
        if self._is_custom_program(self._shown_program):
            return
        if self._shown_program != PROGRAM_OPTICAL:
            self._legacy_outputs = self._output_control_values()
        if self._shown_program in (PROGRAM_GONOGO, PROGRAM_AUDITORY):
            return
        if self._shown_program == PROGRAM_ALIGNMENT:
            self._alignment_width = self._do2_single_width.value()
        elif self._shown_program == PROGRAM_RANDOM_REWARD:
            self._program_profiles[PROGRAM_RANDOM_REWARD] = RandomRewardSettings(
                output=self._reward_output.currentData(), p0_width_ms=self._reward_p0_width.value(),
                do2_width_s=self._reward_do2_width.value(), initial_delay_s=self._trial_delay.value(),
                total_trials=self._trial_count.value(), iti_min_s=self._iti_min.value(),
                iti_max_s=self._iti_max.value(), post_trial_s=self._post_trial.value(),
                iti_mode=self._reward_iti_mode.currentData() or ITI_MODE_END_TO_START,
            )
        elif self._shown_program == PROGRAM_OPTICAL:
            self._program_profiles[PROGRAM_OPTICAL] = OpticalSettings(
                initial_delay_s=self._trial_delay.value(), total_trials=self._trial_count.value(),
                iti_min_s=self._iti_min.value(), iti_max_s=self._iti_max.value(),
                post_trial_s=self._post_trial.value(), syringe_offset_s=self._syringe_offset.value(),
                syringe_width_s=self._do2_single_width.value(),
                p2_do_hardware_pulse=self._optical_controls[P2_DO].hardware_pulse,
                p2_dio_hardware_pulse=self._optical_controls[P2_DIO].hardware_pulse,
                led0_hardware_pulse=self._optical_controls[LED0].hardware_pulse,
                led1_hardware_pulse=self._optical_controls[LED1].hardware_pulse,
                **{ch: card.value() for ch, card in self._b2_pwm_controls.items()},
                **self._output_control_values(),
                **{c: card.value() for c, card in self._optical_controls.items()})
        else:
            self._program_profiles[self._shown_program] = TrialSettings(
                initial_delay_s=self._trial_delay.value(), total_trials=self._trial_count.value(),
                iti_min_s=self._iti_min.value(), iti_max_s=self._iti_max.value(),
                syringe_offset_s=self._syringe_offset.value(), syringe_width_s=self._do2_single_width.value(),
                post_trial_s=self._post_trial.value())

    def _output_control_values(self):
        return dict(do2_enabled=self._do2_enabled.isChecked(), do3_enabled=self._do3_enabled.isChecked(),
                    do3_pulse_width_ms=self._do3_width.value(), do3_interval_s=self._do3_interval.value(),
                    do3_hardware_pwm=self._do3_hardware_pwm.isChecked())

    def _change_program(self, *_args) -> None:
        prev_program = self._shown_program
        program = self._program.currentData()
        if self._layout_ready and prev_program and prev_program != program:
            self._program_layouts[prev_program] = self._capture_program_layout()
        self._remember_profile()
        was_behavioral = self._shown_program in (PROGRAM_GONOGO, PROGRAM_AUDITORY)
        was_custom = self._active_custom_task(self._shown_program)
        was_piezo_locked = was_behavioral or (was_custom is not None and was_custom.requires_primary_piezo)
        custom_task = self._active_custom_task(program)
        is_custom = custom_task is not None
        behavioral = program in (PROGRAM_GONOGO, PROGRAM_AUDITORY)
        uses_dashboard = behavioral or is_custom
        requires_piezo = behavioral or (is_custom and custom_task.requires_primary_piezo)
        requires_sec_piezo = is_custom and custom_task.requires_secondary_piezo
        if requires_piezo and not was_piezo_locked:
            self._nonbehavior_piezo = self._piezo_box.isChecked()
        self._shown_program = program
        values = (dataclasses.asdict(self._program_profiles[PROGRAM_OPTICAL])
                  if program == PROGRAM_OPTICAL else self._legacy_outputs)
        self._do2_enabled.setChecked(values["do2_enabled"])
        self._do3_enabled.setChecked(values["do3_enabled"])
        self._do3_width.setValue(values["do3_pulse_width_ms"])
        self._do3_interval.setValue(values["do3_interval_s"])
        self._do3_hardware_pwm.setChecked(bool(values.get("do3_hardware_pwm", True)))
        self._optical_box.setVisible(program == PROGRAM_OPTICAL)
        is_trial = program != PROGRAM_ALIGNMENT and not behavioral and not is_custom
        is_reward = program == PROGRAM_RANDOM_REWARD
        if is_trial:
            profile = self._program_profiles[program]
            for widget, value in ((self._trial_delay, profile.initial_delay_s), (self._trial_count, profile.total_trials),
                                  (self._iti_min, profile.iti_min_s), (self._iti_max, profile.iti_max_s),
                                  (self._post_trial, profile.post_trial_s)):
                widget.setValue(value)
            if is_reward:
                self._reward_output.setCurrentIndex(self._reward_output.findData(profile.output))
                self._reward_p0_width.setValue(profile.p0_width_ms)
                self._reward_do2_width.setValue(profile.do2_width_s)
                self._reward_iti_mode.setCurrentIndex(
                    max(0, self._reward_iti_mode.findData(profile.iti_mode))
                )
            else:
                self._syringe_offset.setValue(profile.syringe_offset_s)
                self._do2_single_width.setValue(profile.syringe_width_s)
        elif not is_custom:
            self._do2_single_width.setValue(self._alignment_width)
        self._custom_task_box.setVisible(is_custom)
        if is_custom:
            if custom_task.secondary_behavior_port and not self._secondary_behavior_port.text().strip():
                self._secondary_behavior_port.setText(custom_task.secondary_behavior_port)
            self._load_custom_task_controls(custom_task)
        self._trial_box.setVisible(is_trial)
        self._trial_box.setTitle("Delivery trials" if is_reward else "Paired trials")
        self._update_trial_note()
        self._reward_box.setVisible(is_reward)
        self._syringe_offset.setVisible(not is_reward)
        self._trial_form.labelForField(self._syringe_offset).setVisible(not is_reward)
        for widget in (self._do2_enabled, self._do2_single_width):
            widget.setVisible(not is_reward)
            label = self._session_form.labelForField(widget)
            if label is not None:
                label.setVisible(not is_reward)
        for widget in (self._do3_enabled, self._do3_width, self._do3_interval,
                       self._do3_hardware_pwm, self._do3_timing_hint):
            widget.setVisible(not is_custom)
            label = self._session_form.labelForField(widget)
            if label is not None:
                label.setVisible(not is_custom)
        self._sound_do3_mode.setVisible(False)
        mode_label = self._session_form.labelForField(self._sound_do3_mode)
        if mode_label is not None:
            mode_label.setVisible(False)
        self._p1_box.setVisible(program == PROGRAM_P1)
        self._sound_box.setVisible(program == PROGRAM_SOUND)
        self._duration_widget.setEnabled(not is_trial and not is_custom)
        self._duration_widget.setToolTip(
            "Trial count plus post-trial recording controls automatic Stop." if (is_trial or is_custom) else ""
        )
        self._do2_single_delay.setVisible(not is_trial)
        self._session_form.labelForField(self._do2_single_delay).setVisible(not is_trial)
        self._do2_single_width.setToolTip("Syringe width for each trial." if is_trial else "Width of the single delayed syringe pulse.")
        self._test_p1_button.setVisible(program == PROGRAM_P1)
        self._test_sound_button.setVisible(program == PROGRAM_SOUND)
        self._test_control_sound_button.setVisible(program == PROGRAM_SOUND)
        self._test_delivery_button.setVisible(is_reward)
        self._test_do2_button.setVisible(not is_reward)
        self._test_do3_button.setVisible(not is_custom)
        self._update_sound_controls()
        self._update_output_controls()
        for key, editor in self._behavior_editors.items():
            editor.setVisible(key == program)
        self._behavior_dashboard.setVisible(uses_dashboard)
        restored_layout = False
        if (
            self._layout_ready
            and prev_program != program
            and program in self._program_layouts
        ):
            restored_layout = self._apply_program_layout(
                self._program_layouts[program]
            )
        if not restored_layout:
            self._docks["task_results"].setVisible(uses_dashboard)
            self._docks["task_results" if uses_dashboard else "status"].raise_()
        elif not uses_dashboard:
            self._docks["status"].raise_()
        self._behavior_controls.setVisible(behavioral or is_custom)
        self._reward_shortcut.setEnabled(behavioral or is_custom)
        if requires_piezo:
            self._piezo_box.setChecked(True)
            self._piezo_box.setToolTip("Required: the full Piezo stream is saved to CSV and binary.")
        elif was_piezo_locked:
            self._piezo_box.setChecked(self._nonbehavior_piezo)
            self._piezo_box.setToolTip("")
        if requires_sec_piezo:
            self._secondary_piezo_panel.setChecked(True)
            self._secondary_piezo_panel.setToolTip("Required: secondary B2:ADC0 stream is saved to CSV.")
        else:
            self._secondary_piezo_panel.setToolTip("")
        self._update_secondary_piezo_panel_visibility()
        for widget in (self._data_root.parentWidget(), self._subject, self._session_name):
            widget.setVisible(not behavioral)
            label = self._session_form.labelForField(widget)
            if label:
                label.setVisible(not behavioral)
        self._sound_box.setVisible(program == PROGRAM_SOUND or behavioral or (is_custom and custom_task.uses_sound))
        for widget in (
            self._sound_id,
            self._sound_duration,
            self._control_sound_enabled,
            self._control_sound_id,
            self._control_sound_duration,
            self._control_sound_trials,
            self._sound_trial_order,
        ):
            widget.setVisible(not behavioral and not is_custom)
            label = self._sound_box.layout().labelForField(widget)
            if label is not None:
                label.setVisible(not behavioral and not is_custom)
        if behavioral or is_custom:
            for widget in (self._do2_enabled, self._sound_do3_mode, self._do2_single_width,
                           self._do2_single_delay, self._duration_widget):
                widget.hide()
                label = self._session_form.labelForField(widget)
                if label:
                    label.hide()
            self._test_do2_button.hide()
            if is_custom:
                for widget in (self._do3_enabled, self._do3_width, self._do3_interval,
                               self._do3_hardware_pwm, self._do3_timing_hint):
                    widget.hide()
                    label = self._session_form.labelForField(widget)
                    if label:
                        label.hide()
                self._test_do3_button.hide()
            else:
                self._test_do3_button.show()
        else:
            self._duration_widget.show()
            self._session_form.labelForField(self._duration_widget).show()
        self._finish_trial_button.setEnabled(False)
        self._manual_reward_button.setEnabled(False)
        self._update_behavior_threshold()
        if self._layout_ready and prev_program and prev_program != program:
            self._save_layout()

    def _update_behavior_threshold(self):
        program = self._program.currentData()
        custom_task = self._active_custom_task(program)
        if custom_task is not None:
            value = custom_task.lick_threshold_v
        elif program in self._behavior_editors:
            value = self._behavior_editors[program].value().lick_threshold
        else:
            value = self._initial.piezo.threshold_v
        try:
            value = float(value)
            if np.isfinite(value):
                self._piezo_threshold_line.setValue(value)
                self._secondary_piezo_threshold_line.setValue(value)
        except (TypeError, ValueError):
            pass

    def _update_trial_note(self, *_args) -> None:
        is_reward = self._program.currentData() == PROGRAM_RANDOM_REWARD
        if is_reward:
            if self._reward_iti_mode.currentData() == ITI_MODE_ONSET_TO_ONSET:
                text = "ITI: pulse onset → next pulse onset (fixed rhythm)."
            else:
                text = "ITI: pulse ends → next pulse starts."
        else:
            text = "ITI: both activities finish → next trial starts."
        self._trial_note.setText(text + "\nEqual bounds give a fixed interval.")

    def _update_delivery_controls(self, *_args) -> None:
        is_p0 = self._reward_output.currentData() == "p0"
        for widget, visible in ((self._reward_p0_width, is_p0), (self._reward_do2_width, not is_p0)):
            widget.setVisible(visible)
            self._reward_form.labelForField(widget).setVisible(visible)

    def _update_custom_voltage_suffix(self, val: float) -> None:
        self._custom_step_voltage.setSuffix(
            f" V ({led_voltage_to_current_ma(val)} mA @ 50 Ω)"
        )

    def _update_custom_task_summary(self, task: CustomTaskDefinition) -> None:
        do3_text = (
            DO3_TASK_MODES.get(task.do3_mode, task.do3_mode)
            if task.do3_enabled
            else "DO3 disabled"
        )
        summary = (
            f"{task.name} — {task.trials} trial(s), {len(task.steps)} step(s), "
            f"delay {task.initial_delay_s:g} s, tail {task.post_trial_s:g} s, {do3_text}."
        )
        errors = task.validate()
        if errors:
            summary += f" [Check: {errors[0]}]"
        self._custom_summary.setText(summary)

    def _load_custom_task_controls(self, task: CustomTaskDefinition | None) -> None:
        if task is None:
            return
        self._custom_syncing = True
        try:
            self._update_custom_task_summary(task)
            self._custom_trials_spin.setValue(int(task.trials))
            self._custom_initial_delay_spin.setValue(float(task.initial_delay_s))
            self._custom_post_trial_spin.setValue(float(task.post_trial_s))
            self._custom_do3_check.setChecked(bool(task.do3_enabled))

            self._custom_step_combo.clear()
            default_idx = 0
            found_stim = False
            for idx, step in enumerate(task.steps):
                self._custom_step_combo.addItem(f"{idx + 1}. {step.name} [{step.kind}]", idx)
                if not found_stim and step.kind in ("Optical train", "TTL pulse", "Play sound", "Reward"):
                    default_idx = idx
                    found_stim = True
            if task.steps:
                self._custom_step_combo.setCurrentIndex(default_idx)
        finally:
            self._custom_syncing = False
        self._load_custom_step_fields()

    def _load_custom_step_fields(self, *_args) -> None:
        task = self._active_custom_task()
        if task is None or not task.steps:
            self._set_custom_step_visibility("", False, output="")
            self._custom_test_step_button.setVisible(False)
            return
        idx = self._custom_step_combo.currentIndex()
        if not (0 <= idx < len(task.steps)):
            idx = 0
        step = task.steps[idx]
        self._custom_syncing = True
        try:
            sec_enabled = bool(
                task.secondary_behavior_enabled
                or bool(self._secondary_behavior_port.text().strip())
                or is_secondary_port(step.output)
            )
            if step.kind == "Optical train":
                pool = ALL_OPTICAL_OUTPUT_CHANNELS if sec_enabled else tuple(
                    ch for ch in ALL_OPTICAL_OUTPUT_CHANNELS if not is_secondary_port(ch)
                )
            elif step.kind == "Reward":
                pool = REWARD_OUTPUT_CHANNELS + (
                    ("B2:P0", "B2:DO2") if sec_enabled else ()
                )
            else:
                pool = TASK_OUTPUT_CHANNELS + (
                    SECONDARY_TASK_OUTPUT_CHANNELS if sec_enabled else ()
                )
            triggers = self._active_camera_trigger_ports()
            channels = tuple(ch for ch in pool if ch not in triggers and ch != "DO3")
            self._custom_step_output.clear()
            for ch in channels:
                self._custom_step_output.addItem(
                    format_port_display(ch, task.port_devices),
                    ch,
                )
            if step.output and step.output not in channels and step.kind in ("Reward", "TTL pulse", "Optical train"):
                self._custom_step_output.addItem(
                    format_port_display(step.output, task.port_devices),
                    step.output,
                )
            out_idx = self._custom_step_output.findData(step.output)
            self._custom_step_output.setCurrentIndex(out_idx if out_idx >= 0 else 0)
            resolved_out = str(self._custom_step_output.currentData() or step.output)

            if step.kind in ("Reward", "TTL pulse", "Optical train"):
                cap = get_port_capability(resolved_out)
                min_w = 2.0 if (step.kind == "Optical train" or cap.min_pulse_ms >= 2.0) else float(cap.min_pulse_ms)
                self._custom_step_duration.setRange(min_w, float(cap.max_pulse_ms))
                self._custom_step_interval.setRange(min_w + float(cap.min_low_ms), 86_400_000.0)
                self._custom_step_freq.setRange(0.01, float(cap.max_software_hz))
            else:
                self._custom_step_duration.setRange(0.0, 3_600_000.0)
                self._custom_step_interval.setRange(1.0, 3_600_000.0)
                self._custom_step_freq.setRange(0.01, 250.0)

            self._custom_step_voltage.setValue(float(step.voltage_v))
            self._update_custom_voltage_suffix(float(step.voltage_v))
            self._custom_step_delay.setValue(float(step.delay_ms))
            self._custom_step_freq.setValue(min(float(self._custom_step_freq.maximum()), max(0.01, step.frequency_hz)))
            self._custom_step_duty.setValue(min(99.9, max(0.1, step.duty_cycle_pct)))
            self._custom_step_duration.setValue(float(step.duration_ms))
            self._custom_step_pulse_count.setValue(max(1, int(step.pulse_count)))
            self._custom_step_interval.setValue(max(float(self._custom_step_interval.minimum()), float(step.interval_ms)))
            self._custom_step_randomize.setChecked(bool(step.randomize))
            self._custom_step_max_duration.setValue(float(step.maximum_ms))
            self._custom_step_sound_slot.setValue(max(0, min(31, int(step.sound_slot))))
        finally:
            self._custom_syncing = False
        self._set_custom_step_visibility(
            step.kind,
            step.randomize,
            output=str(self._custom_step_output.currentData() or step.output),
        )
        self._update_custom_test_button(step)

    def _set_custom_step_visibility(
        self, kind: str, randomize: bool, *, output: str = ""
    ) -> None:
        show_map = {
            self._custom_step_output: kind in ("Optical train", "TTL pulse", "Reward"),
            self._custom_step_voltage: (
                kind in ("Optical train", "TTL pulse") and is_led_port(output)
            ),
            self._custom_step_delay: kind in ("Optical train", "TTL pulse", "Reward"),
            self._custom_step_freq: kind in ("Optical train", "TTL pulse"),
            self._custom_step_duty: kind in ("Optical train", "TTL pulse"),
            self._custom_step_duration: kind in (
                "Wait",
                "Play sound",
                "Await response",
                "Reward",
                "TTL pulse",
                "Optical train",
            ),
            self._custom_step_pulse_count: kind in ("Optical train", "TTL pulse"),
            self._custom_step_interval: kind in ("Optical train", "TTL pulse"),
            self._custom_step_randomize: kind == "Wait",
            self._custom_step_max_duration: kind == "Wait" and randomize,
            self._custom_step_sound_slot: kind == "Play sound",
        }
        for widget, visible in show_map.items():
            widget.setVisible(visible)
            label = self._custom_task_form.labelForField(widget)
            if label is not None:
                label.setVisible(visible)

    def _update_custom_test_button(self, step: TaskStep) -> None:
        testable = step.kind in ("Optical train", "TTL pulse", "Reward", "Play sound")
        self._custom_test_step_button.setVisible(testable)
        if not testable:
            return
        if step.kind == "Play sound":
            self._custom_test_step_button.setText("Test Sound")
        elif step.kind == "Reward" and step.output == "P0":
            self._custom_test_step_button.setText("Test P0 reward")
        else:
            self._custom_test_step_button.setText(f"Test {step.output} pulse")

    def _commit_custom_task_fields(self, *_args) -> None:
        if self._custom_syncing:
            return
        task = self._active_custom_task()
        if task is None:
            return
        updated = dataclasses.replace(
            task,
            trials=int(self._custom_trials_spin.value()),
            initial_delay_s=float(self._custom_initial_delay_spin.value()),
            post_trial_s=float(self._custom_post_trial_spin.value()),
            do3_enabled=bool(self._custom_do3_check.isChecked()),
        )
        merged = set(updated.registered_ports or ()) | set(updated.required_ports())
        updated = dataclasses.replace(
            updated,
            registered_ports=tuple(p for p in ALL_BOARD_PORTS if p in merged),
        )
        self._custom_tasks[task.id] = updated
        self._update_custom_task_summary(updated)

    def _on_custom_step_freq_or_duty_changed(self, *_args) -> None:
        if self._custom_syncing:
            return
        task = self._active_custom_task()
        idx = self._custom_step_combo.currentIndex()
        if task is None or not (0 <= idx < len(task.steps)):
            return
        step = task.steps[idx]
        output = str(
            self._custom_step_output.currentData()
            or self._custom_step_output.currentText()
            or step.output
        )
        min_w = 2.0 if (step.kind == "Optical train" or get_port_capability(output).min_pulse_ms >= 2.0) else 1.0
        freq = max(0.01, float(self._custom_step_freq.value()))
        duty = min(99.9, max(0.1, float(self._custom_step_duty.value())))
        interval_ms = max(4.0, round(1000.0 / freq, 1))
        max_w = max(min_w, interval_ms - min_w)
        width_ms = min(max_w, max(min_w, round(interval_ms * (duty / 100.0), 1)))
        b1 = QtCore.QSignalBlocker(self._custom_step_interval)
        b2 = QtCore.QSignalBlocker(self._custom_step_duration)
        self._custom_step_interval.setValue(interval_ms)
        self._custom_step_duration.setValue(width_ms)
        del b1, b2
        self._commit_custom_step_fields(sync_freq_duty=False)

    def _commit_custom_step_fields(self, *, sync_freq_duty: bool = False) -> None:
        if self._custom_syncing:
            return
        task = self._active_custom_task()
        idx = self._custom_step_combo.currentIndex()
        if task is None or not (0 <= idx < len(task.steps)):
            return
        old = task.steps[idx]
        output = str(
            self._custom_step_output.currentData()
            or self._custom_step_output.currentText()
            or old.output
        )
        duration_ms = float(self._custom_step_duration.value())
        interval_ms = float(self._custom_step_interval.value())
        if sync_freq_duty and old.kind in ("Optical train", "TTL pulse") and interval_ms > 0:
            b1 = QtCore.QSignalBlocker(self._custom_step_freq)
            b2 = QtCore.QSignalBlocker(self._custom_step_duty)
            self._custom_step_freq.setValue(min(250.0, max(0.01, round(1000.0 / interval_ms, 2))))
            self._custom_step_duty.setValue(
                round(min(99.9, max(0.1, duration_ms / interval_ms * 100.0)), 1)
            )
            del b1, b2
        updated_step = dataclasses.replace(
            old,
            output=output,
            voltage_v=float(self._custom_step_voltage.value()),
            delay_ms=float(self._custom_step_delay.value()),
            duration_ms=duration_ms,
            pulse_count=int(self._custom_step_pulse_count.value()),
            interval_ms=interval_ms,
            randomize=bool(self._custom_step_randomize.isChecked()),
            maximum_ms=float(self._custom_step_max_duration.value()),
            sound_slot=int(self._custom_step_sound_slot.value()),
        )
        new_steps = list(task.steps)
        new_steps[idx] = updated_step
        new_trial_types = tuple(
            dataclasses.replace(
                tt,
                steps=tuple(
                    updated_step if s.id == updated_step.id else s
                    for s in tt.steps
                ),
            )
            if tt.steps
            else tt
            for tt in task.trial_types
        )
        updated_task = dataclasses.replace(
            task,
            steps=tuple(new_steps),
            trial_types=new_trial_types,
        )
        merged = set(updated_task.registered_ports or ()) | set(updated_task.required_ports())
        updated_task = dataclasses.replace(
            updated_task,
            registered_ports=tuple(p for p in ALL_BOARD_PORTS if p in merged),
        )
        self._custom_tasks[task.id] = updated_task
        self._update_custom_task_summary(updated_task)
        self._set_custom_step_visibility(
            updated_step.kind,
            updated_step.randomize,
            output=updated_step.output,
        )
        self._update_custom_test_button(updated_step)

    def _test_custom_step_output(self) -> None:
        settings = self._collect_settings()
        task = settings.active_custom_task
        if task is None or not task.steps:
            return
        idx = self._custom_step_combo.currentIndex()
        if not (0 <= idx < len(task.steps)):
            return
        step = task.steps[idx]
        self._error.clear()
        started = False
        if step.kind == "Play sound":
            started = self._controller.test_sound(
                settings.sound_port,
                int(step.sound_slot),
                float(step.duration_ms) / 1000.0,
                behavior_port=settings.behavior_port,
                mirror_do3=False,
            )
        elif step.kind in ("Optical train", "TTL pulse", "Reward"):
            if step.output == "P0":
                started = self._controller.test_reward(settings)
            else:
                try:
                    board_id, channel_id = port_to_channel_id(step.output)
                except KeyError:
                    return
                target_port = (
                    settings.secondary_behavior_port
                    if board_id == "B2"
                    else settings.behavior_port
                )
                kwargs: dict[str, Any] = {"channel": channel_id}
                if is_led_port(step.output):
                    kwargs["voltage_v"] = float(step.voltage_v)
                started = self._controller.test_pulse(
                    target_port,
                    float(step.duration_ms) / 1000.0,
                    **kwargs,
                )
        if started:
            save_settings(settings, self._settings_path)

    def _install_docks(self, status_box):
        self.setDockOptions(QtWidgets.QMainWindow.AnimatedDocks | QtWidgets.QMainWindow.AllowNestedDocks
                            | QtWidgets.QMainWindow.AllowTabbedDocks | QtWidgets.QMainWindow.GroupedDragging)
        self.setTabPosition(QtCore.Qt.AllDockWidgetAreas, QtWidgets.QTabWidget.North)
        self.setStyleSheet("QMainWindow::separator { background:#6b6b6b; width:7px; height:7px; }"
                           "QMainWindow::separator:hover { background:#3498db; }"
                           "QDockWidget::title { padding:5px; background:#e4e8ed; font-weight:bold; }")
        panels = {
            "session": ("Recording Session", self._session_scroll),
            "camera_settings": ("Camera Settings", self._camera_settings_scroll),
            "piezo": ("Piezo Detector", self._piezo_scroll),
            "camera0": ("Camera 0 preview", self._camera_panels[0]),
            "camera1": ("Camera 1 preview", self._camera_panels[1]),
            "task_results": ("Task results", self._behavior_dashboard),
            "status": ("Status", status_box),
        }
        self._docks = {}
        for key, (title, widget) in panels.items():
            dock = QtWidgets.QDockWidget(title, self)
            if key == "session":
                # Match the standalone Go/NoGo setup dialog's platform font.
                dock.setFont(QtWidgets.QApplication.font("QDialog"))
            dock.setObjectName("two_camera_panel_" + key)
            dock.setAllowedAreas(QtCore.Qt.AllDockWidgetAreas)
            dock.setFeatures(QtWidgets.QDockWidget.DockWidgetMovable | QtWidgets.QDockWidget.DockWidgetFloatable)
            dock.setToolTip("Drag this title to move, stack, or float the panel. Drag a divider or floating-window edge to resize.")
            dock.setWidget(widget)
            # Panels cannot accidentally be closed from the native context menu.
            dock.toggleViewAction().setEnabled(False)
            self._docks[key] = dock
        d = self._docks
        self.addDockWidget(QtCore.Qt.TopDockWidgetArea, d["session"])
        # Build full-width rows first, then divide individual rows into columns.
        self.splitDockWidget(d["session"], d["camera0"], QtCore.Qt.Vertical)
        self.splitDockWidget(d["camera0"], d["task_results"], QtCore.Qt.Vertical)
        self.tabifyDockWidget(d["task_results"], d["status"])
        self.splitDockWidget(d["session"], d["camera_settings"], QtCore.Qt.Horizontal)
        self.splitDockWidget(d["camera_settings"], d["piezo"], QtCore.Qt.Horizontal)
        self.splitDockWidget(d["camera0"], d["camera1"], QtCore.Qt.Horizontal)
        self._default_dock_state = self.saveState(self.LAYOUT_VERSION)
        self._size_default_docks()
        menu = self.menuBar().addMenu("Layout")
        self._reset_layout_action = menu.addAction("Reset panel layout")
        self._reset_layout_action.triggered.connect(self._reset_panel_layout)
        menu.addAction("Save panel layout", self._save_layout)
        task_menu = self.menuBar().addMenu("Taskdesigner")
        self._taskdesigner_menu_action = task_menu.addAction("Open Taskdesigner…")
        self._taskdesigner_menu_action.triggered.connect(self._open_taskdesigner)

    def _size_default_docks(self):
        d = self._docks
        self.resizeDocks([d[k] for k in ("session", "camera_settings", "piezo")], [390, 560, 440], QtCore.Qt.Horizontal)
        self.resizeDocks([d["camera0"], d["camera1"]], [700, 700], QtCore.Qt.Horizontal)
        self.resizeDocks([d[k] for k in ("session", "camera0", "task_results")], [300, 240, 220], QtCore.Qt.Vertical)

    def _reset_panel_layout(self):
        self.restoreState(self._default_dock_state, self.LAYOUT_VERSION)
        self._show_program_docks()
        self._size_default_docks()
        program = self._program.currentData()
        uses_dashboard = program in (PROGRAM_GONOGO, PROGRAM_AUDITORY) or self._is_custom_program(program)
        self._docks["task_results" if uses_dashboard else "status"].raise_()
        if self._layout_ready and self._shown_program:
            self._program_layouts[self._shown_program] = self._capture_program_layout()
            self._save_layout()

    def _show_program_docks(self):
        program = self._program.currentData()
        uses_dashboard = program in (PROGRAM_GONOGO, PROGRAM_AUDITORY) or self._is_custom_program(program)
        for key, dock in self._docks.items():
            dock.setVisible(key != "task_results" or uses_dashboard)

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
        self._remember_profile()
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
            secondary_behavior_port=self._secondary_behavior_port.text().strip(),
            duration_s=duration,
            **self._legacy_outputs,
            do2_single_delay_s=self._do2_single_delay.value(),
            do2_single_width_s=self._alignment_width,
            program=self._program.currentData(),
            p1_trials=self._program_profiles[PROGRAM_P1],
            sound_trials=self._program_profiles[PROGRAM_SOUND],
            random_reward=self._program_profiles[PROGRAM_RANDOM_REWARD],
            optical=self._program_profiles[PROGRAM_OPTICAL],
            gonogo=self._behavior_editors[PROGRAM_GONOGO].value(),
            aud_response=self._behavior_editors[PROGRAM_AUDITORY].value(),
            auditory_protocols=dict(self._behavior_editors[PROGRAM_AUDITORY].protocols),
            p1_pulse_width_ms=self._p1_width.value(),
            sound_port=self._sound_port.text().strip(),
            sound_id=self._sound_id.value(),
            sound_duration_s=self._sound_duration.value(),
            sound_do3_mode=self._sound_do3_mode.currentData(),
            control_sound_enabled=self._control_sound_enabled.isChecked(),
            control_sound_id=self._control_sound_id.value(),
            control_sound_duration_s=self._control_sound_duration.value(),
            control_sound_trials=self._control_sound_trials.value(),
            sound_trial_order=self._sound_trial_order.currentData(),
            custom_tasks=dict(self._custom_tasks),
            save_video=bool(self._camera_mode.currentData()),
            video_encoder=str(self._video_encoder.currentData()),
            camera_codec="FMP4",
            pixel_format="Mono8",
            piezo=dataclasses.replace(
                self._initial.piezo,
                enabled=self._piezo_box.isChecked(),
            ),
            secondary_piezo=dataclasses.replace(
                self._initial.secondary_piezo,
                enabled=self._secondary_piezo_panel.isChecked(),
            ),
            cameras=tuple(
                self._camera_controls[channel].value()
                for channel in (0, 1)
            ),
        )

    @QtCore.Slot(bool)
    def _on_piezo_toggled(self, checked: bool) -> None:
        program = self._program.currentData()
        custom_task = self._active_custom_task(program)
        requires_piezo = program in (PROGRAM_GONOGO, PROGRAM_AUDITORY) or (
            custom_task is not None and custom_task.requires_primary_piezo
        )
        if not checked and requires_piezo:
            self._piezo_box.setChecked(True)
            return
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
        self._last_text_refresh_perf = 0.0

    @QtCore.Slot(bool)
    def _on_secondary_piezo_toggled(self, checked: bool) -> None:
        program = self._program.currentData()
        custom_task = self._active_custom_task(program)
        requires_sec = custom_task is not None and custom_task.requires_secondary_piezo
        if not checked and requires_sec:
            self._secondary_piezo_panel.setChecked(True)
            return
        active = self._controller.state not in (
            ControllerState.IDLE,
            ControllerState.PREVIEWING,
        )
        if active and checked != self._secondary_piezo_selected_for_run:
            blocker = QtCore.QSignalBlocker(self._secondary_piezo_panel)
            self._secondary_piezo_panel.setChecked(self._secondary_piezo_selected_for_run)
            del blocker
            return
        self._secondary_piezo_enabled = checked
        self._set_secondary_piezo_visual_enabled(checked)
        self._update_output_controls()
        self._last_text_refresh_perf = 0.0

    def _update_secondary_piezo_panel_visibility(self) -> None:
        program = self._program.currentData() if hasattr(self, "_program") else self._initial.program
        custom_task = self._active_custom_task(program)
        sec_port = self._secondary_behavior_port.text().strip() if hasattr(self, "_secondary_behavior_port") else ""
        has_sec = (
            self._secondary_piezo_panel.isChecked()
            or bool(sec_port)
            or (
                custom_task is not None
                and (
                    custom_task.uses_secondary_board
                    or "B2:ADC0" in (custom_task.registered_ports or ())
                )
            )
        )
        self._secondary_piezo_panel.setVisible(has_sec)
        if hasattr(self, "_session_form"):
            self._secondary_behavior_port.setVisible(has_sec)
            lbl = self._session_form.labelForField(self._secondary_behavior_port)
            if lbl is not None:
                lbl.setVisible(has_sec)

    def _set_label_text(self, label: QtWidgets.QLabel, text: str) -> None:
        key = id(label)
        if self._label_cache.get(key) != text:
            self._label_cache[key] = text
            label.setText(text)

    def _set_piezo_visual_enabled(self, enabled: bool) -> None:
        if self._piezo_visual_enabled is enabled:
            return
        self._piezo_visual_enabled = enabled
        color = (40, 120, 220) if enabled else "#777777"
        self._piezo_curve.setPen(pg.mkPen(color, width=1))
        if not enabled:
            self._piezo_curve.setData([], [])
            self._set_label_text(self._piezo_metrics, "Not selected")

    def _set_secondary_piezo_visual_enabled(self, enabled: bool) -> None:
        if self._secondary_piezo_visual_enabled is enabled:
            return
        self._secondary_piezo_visual_enabled = enabled
        color = (16, 185, 129) if enabled else "#777777"
        self._secondary_piezo_curve.setPen(pg.mkPen(color, width=1))
        if not enabled:
            self._secondary_piezo_curve.setData([], [])
            self._set_label_text(self._secondary_piezo_metrics, "Not selected")

    def _camera_saves_video(self, camera: CameraSettings) -> bool:
        return (
            bool(self._camera_mode.currentData())
            if camera.save_video is None
            else bool(camera.save_video)
        )

    @QtCore.Slot()
    def _on_global_camera_mode_changed(self, *_args) -> None:
        for card in self._camera_controls.values():
            blocker = QtCore.QSignalBlocker(card.video_mode)
            card.video_mode.setCurrentIndex(max(0, card.video_mode.findData(None)))
            del blocker
        self._update_camera_mode()

    @QtCore.Slot()
    def _update_camera_mode(self, *_args) -> None:
        selected = [card for card in self._camera_controls.values() if card.isChecked()]
        any_camera = bool(selected)
        any_saving = any(self._camera_saves_video(card.value()) for card in selected)
        self._camera_mode.setEnabled(any_camera)
        if hasattr(self, "_video_encoder"):
            self._video_encoder.setEnabled(any_camera and any_saving)
        self._update_output_controls()

    def _is_b2_active_in_ui(self, program: str | None = None) -> bool:
        prog = program if program is not None else (
            self._program.currentData() if hasattr(self, "_program") else self._initial.program
        )
        if hasattr(self, "_secondary_piezo_panel") and self._secondary_piezo_panel.isChecked():
            return True
        if hasattr(self, "_camera_controls"):
            for card in self._camera_controls.values():
                cam = card.value()
                if cam.enabled and cam.resolved_trigger_port.startswith("B2:"):
                    return True
        if prog == PROGRAM_OPTICAL and hasattr(self, "_b2_pwm_controls"):
            if any(card.isChecked() for card in self._b2_pwm_controls.values()):
                return True
        custom_task = self._active_custom_task(prog)
        if custom_task is not None and custom_task.uses_secondary_board:
            return True
        return False

    @QtCore.Slot()
    def _update_sound_controls(self, *_args) -> None:
        program = self._program.currentData() if hasattr(self, "_program") else self._initial.program
        is_sound = program == PROGRAM_SOUND
        is_reward = program == PROGRAM_RANDOM_REWARD
        control_active = is_sound and self._control_sound_enabled.isChecked()
        for widget in (
            self._control_sound_id,
            self._control_sound_duration,
            self._control_sound_trials,
            self._sound_trial_order,
        ):
            widget.setEnabled(self._control_sound_enabled.isChecked())
        if hasattr(self, "_trial_form"):
            trial_count_label = self._trial_form.labelForField(self._trial_count)
            if trial_count_label is not None:
                trial_count_label.setText(
                    "Infusion + sound trials" if control_active else "Total trials"
                )
            if program == PROGRAM_OPTICAL:
                note = ("Optical zero is shared by P2 DO and DIO; infusion may start before or after it.\n"
                        "ITI: infusion and both optical trains finish → next trial starts.")
            elif is_reward:
                note = "ITI: pulse ends → next pulse starts.\nEqual bounds give a fixed interval."
            elif control_active:
                note = (
                    "Control sound trials never trigger DO2.\n"
                    "ITI: trial ends → next trial starts. Equal bounds give a fixed interval."
                )
            else:
                note = "ITI: both activities finish → next trial starts.\nEqual bounds give a fixed interval."
            self._trial_note.setText(note)

    @QtCore.Slot()
    def _update_output_controls(self, *_args) -> None:
        program = self._program.currentData() if hasattr(self, "_program") else self._initial.program
        is_reward = program == PROGRAM_RANDOM_REWARD
        is_custom = self._is_custom_program(program)
        b2_active = self._is_b2_active_in_ui(program)
        self._do3_enabled.setText("DO3 — Alignment markers")
        if is_custom and hasattr(self, "_custom_do3_check"):
            if b2_active:
                blocker = QtCore.QSignalBlocker(self._custom_do3_check)
                self._custom_do3_check.setChecked(True)
                del blocker
                self._custom_do3_check.setEnabled(False)
                self._custom_do3_check.setToolTip("Required for B1 ↔ B2 clock alignment via B2 P2DI.")
            else:
                self._custom_do3_check.setEnabled(True)
                self._custom_do3_check.setToolTip("Periodic B1 DO3 alignment markers.")
        if b2_active and not is_custom:
            blocker = QtCore.QSignalBlocker(self._do3_enabled)
            self._do3_enabled.setChecked(True)
            del blocker
            self._do3_enabled.setEnabled(False)
            self._do3_enabled.setToolTip("Required for B1 ↔ B2 clock alignment via B2 P2DI.")
        else:
            self._do3_enabled.setEnabled(True)
            self._do3_enabled.setToolTip("Periodic B1 DO3 alignment pulses.")
        if hasattr(self, "_session_form"):
            self._sound_do3_mode.setVisible(False)
            mode_label = self._session_form.labelForField(self._sound_do3_mode)
            if mode_label is not None:
                mode_label.setVisible(False)
            show_markers = not is_custom
            for widget in (self._do3_enabled, self._do3_width, self._do3_interval,
                           self._do3_hardware_pwm, self._do3_timing_hint):
                widget.setVisible(show_markers)
                label = self._session_form.labelForField(widget)
                if label is not None:
                    label.setVisible(show_markers)
        do3_on = self._do3_enabled.isChecked()
        self._sound_do3_mode.setEnabled(False)
        self._do3_width.setEnabled(do3_on)
        self._do3_interval.setEnabled(do3_on)
        self._do3_hardware_pwm.setEnabled(do3_on)
        if hasattr(self, "_do3_timing_hint"):
            if not do3_on:
                self._do3_timing_hint.setText("")
            else:
                pwm = do3_pwm_params(self._do3_interval.value(), self._do3_width.value()) if self._do3_hardware_pwm.isChecked() else None
                base_hint = (
                    f"MCU Hardware PWM ({pwm[0]} Hz, {pwm[1]}% duty)"
                    if pwm is not None
                    else "PC interval + MCU hardware pulse width (PulseDO3)"
                )
                if b2_active:
                    base_hint = f"{base_hint} · Required for B1 ↔ B2 alignment (B2 P2DI)"
                self._do3_timing_hint.setText(base_hint)
        self._do2_single_delay.setEnabled(self._do2_enabled.isChecked())
        self._do2_single_width.setEnabled(self._do2_enabled.isChecked())
        if hasattr(self, "_syringe_offset"):
            self._syringe_offset.setEnabled(self._do2_enabled.isChecked())
        if hasattr(self, "_test_do3_button"):
            self._test_do3_button.setVisible(not is_custom)
        if hasattr(self, "_test_sound_button"):
            self._test_sound_button.setText("Test Sound")
            self._test_control_sound_button.setText("Test Control Sound")

    def _test_optical_pulse(self, channel: str) -> None:
        settings = self._collect_settings()
        profile = getattr(settings.optical, channel)
        self._error.clear()
        kwargs: dict[str, Any] = {"channel": channel}
        if settings.optical.hardware_pulse_enabled(channel):
            kwargs["hardware_pulse"] = True
        if channel in (LED0, LED1):
            kwargs["voltage_v"] = profile.voltage_v
        if self._controller.test_pulse(
            settings.behavior_port,
            profile.width_ms / 1000,
            **kwargs,
        ):
            save_settings(settings, self._settings_path)

    def _test_b2_do2_pwm(self) -> None:
        self._test_b2_pwm(B2_DO2)

    def _test_b2_pwm(self, channel: str) -> None:
        settings = self._collect_settings()
        profile = getattr(settings.optical, channel)
        self._error.clear()
        if profile.port.strip().casefold() == settings.behavior_port.strip().casefold():
            self._error.setText("Secondary Harp Behavior COM port must differ from Primary Behavior.")
            return
        if self._controller.test_pwm_burst(
            profile.port,
            channel=channel,
            frequency_hz=profile.frequency_hz,
            duty_cycle_pct=profile.duty_cycle_pct,
            pulse_count=profile.pulse_count,
        ):
            save_settings(settings, self._settings_path)

    def _start_preview(self) -> None:
        settings = self._collect_settings()
        self._piezo_selected_for_run = settings.piezo.enabled
        self._last_piezo_sample_count = -1
        self._last_piezo_xrange = None
        self._secondary_piezo_selected_for_run = settings.secondary_piezo.enabled
        self._last_secondary_piezo_sample_count = -1
        self._last_secondary_piezo_xrange = None
        self._error.clear()
        if self._controller.start_preview(settings):
            save_settings(settings, self._settings_path)

    def _start_recording(self) -> None:
        settings = self._collect_settings()
        self._piezo_selected_for_run = settings.piezo.enabled
        self._last_piezo_sample_count = -1
        self._last_piezo_xrange = None
        self._secondary_piezo_selected_for_run = settings.secondary_piezo.enabled
        self._last_secondary_piezo_sample_count = -1
        self._last_secondary_piezo_xrange = None
        self._error.clear()
        if self._controller.start_recording(settings):
            save_settings(settings, self._settings_path)

    def _test_do2_pulse(self) -> None:
        settings = self._collect_settings()
        width_s = settings.syringe_width_s
        self._error.clear()
        if self._controller.test_do2_pulse(
            settings.behavior_port, width_s
        ):
            save_settings(settings, self._settings_path)

    def _test_delivery_pulse(self) -> None:
        settings = self._collect_settings()
        profile = settings.random_reward
        self._error.clear()
        if self._controller.test_delivery_pulse(settings.behavior_port, profile.width_s,
                                                channel=profile.channel):
            save_settings(settings, self._settings_path)

    def _test_do3_pulse(self) -> None:
        settings = self._collect_settings()
        self._error.clear()
        if self._controller.test_do3_pulse(
            settings.behavior_port, settings.task_do3_width_ms / 1000.0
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

    def _test_p1_pulse(self) -> None:
        settings = self._collect_settings()
        self._error.clear()
        if self._controller.test_p1_pulse(settings.behavior_port, settings.p1_pulse_width_ms / 1000):
            save_settings(settings, self._settings_path)

    def _test_sound(self) -> None:
        settings = self._collect_settings()
        self._error.clear()
        if self._controller.test_sound(
            settings.sound_port,
            settings.sound_id,
            settings.sound_duration_s,
            behavior_port=settings.behavior_port,
            mirror_do3=False,
        ):
            save_settings(settings, self._settings_path)

    def _test_control_sound(self) -> None:
        settings = self._collect_settings()
        self._error.clear()
        if self._controller.test_sound(
            settings.sound_port,
            settings.control_sound_id,
            settings.control_sound_duration_s,
            behavior_port=settings.behavior_port,
            mirror_do3=False,
        ):
            save_settings(settings, self._settings_path)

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
            ControllerState.TESTING_OUTPUT,
        )
        recording = state == ControllerState.RECORDING
        previewing = state == ControllerState.PREVIEWING
        editable = not recording and not busy
        for widget in self._settings_widgets:
            widget.setEnabled(editable)
        if hasattr(self, "_taskdesigner_menu_action"):
            self._taskdesigner_menu_action.setEnabled(editable)
        self._preview_button.setEnabled(editable)
        self._preview_button.setText(
            "Restart Preview" if previewing else "Start Preview"
        )
        self._stop_preview_button.setEnabled(previewing)
        self._record_button.setEnabled(editable)
        self._stop_record_button.setEnabled(recording or state == ControllerState.STARTING_RECORDING)
        self._test_do2_button.setEnabled(editable)
        self._test_do3_button.setEnabled(editable)
        self._test_p1_button.setEnabled(editable)
        self._test_sound_button.setEnabled(editable)
        self._test_control_sound_button.setEnabled(editable)
        self._test_delivery_button.setEnabled(editable)
        self._test_reward_button.setEnabled(editable)
        self._custom_test_step_button.setEnabled(editable)
        self._finish_trial_button.setEnabled(recording)
        self._manual_reward_button.setEnabled(recording)

        if recording:
            selected_cams = [c.value() for c in self._camera_controls.values() if c.isChecked()]
            if not selected_cams:
                mode = "NO CAMERAS"
            else:
                saving_cnt = sum(
                    1 for cam in selected_cams if self._camera_saves_video(cam)
                )
                if saving_cnt == len(selected_cams):
                    mode = "SAVING VIDEO"
                elif saving_cnt == 0:
                    mode = "PREVIEW ONLY"
                else:
                    mode = "MIXED VIDEO + PREVIEW"
            self._recording_indicator.setText(f"● RUNNING · {mode}")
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
        self._last_text_refresh_perf = 0.0

    @QtCore.Slot(str)
    def _on_status(self, message: str) -> None:
        self._status.setText(message)

    @QtCore.Slot(str)
    def _on_error(self, message: str) -> None:
        self._error.setText(message)
        self._status.setText("Operation failed. See the error below.")

    @QtCore.Slot(str)
    def _on_warning(self, message: str) -> None:
        self._error.setText(message)

    @QtCore.Slot(str)
    def _on_recording_started(self, folder: str) -> None:
        self._behavior_dashboard.reset_cache()
        self._behavior_dashboard.show_result({})
        self._last_output_folder = folder
        self._output.setText(f"Output: {folder}")
        self._error.clear()
        self._set_label_text(
            self._program_status,
            self._program_display_label(self._program.currentData()),
        )
        self._last_text_refresh_perf = 0.0

    @QtCore.Slot(object)
    def _on_recording_stopped(self, summary: object) -> None:
        if not isinstance(summary, dict):
            return
        export_error = ""
        behavioral = summary.get("trials", {})
        if behavioral.get("program") in (PROGRAM_GONOGO, PROGRAM_AUDITORY):
            self._behavior_dashboard.show_result(behavioral)
            try:
                self._behavior_dashboard.export_performance(behavioral)
            except Exception as exc:
                export_error = f"Could not export performance plot: {exc}"
        elif self._is_custom_program(behavioral.get("program")):
            self._behavior_dashboard.show_result(behavioral)
        duration = float(summary.get("duration_s", 0.0))
        camera_parts = []
        warnings = [export_error] if export_error else []
        cameras = summary.get("cameras", {})
        if isinstance(cameras, dict):
            for channel, values in sorted(
                cameras.items(), key=lambda pair: int(pair[0])
            ):
                if isinstance(values, dict):
                    if values.get("save_video", summary.get("save_video", True)):
                        camera_parts.append(
                            f"cam{channel}: {values.get('saved', 0)} saved, "
                            f"{values.get('dropped', 0)} dropped"
                        )
                    else:
                        camera_parts.append(
                            f"cam{channel}: preview only, {values.get('captured', 0)} captured; no video saved"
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
        sec_piezo_summary = summary.get("secondary_piezo", {})
        if isinstance(sec_piezo_summary, dict) and sec_piezo_summary.get("selected"):
            camera_parts.append(
                "B2 Piezo: "
                f"{int(sec_piezo_summary.get('sample_count', 0))} samples, "
                f"{float(sec_piezo_summary.get('effective_rate_hz', 0.0)):.1f} Hz"
            )
            sec_piezo_error = str(sec_piezo_summary.get("error", "")).strip()
            if sec_piezo_error:
                warnings.append(f"B2 Piezo error: {sec_piezo_error}")
        detail = "; ".join(camera_parts)
        self._status.setText(
            f"Task finalized ({duration:.1f} s). {detail}"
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
                "Camera frames arrived, but no Harp pulse timestamps were received "
                "for Camera " + ", Camera ".join(missing_pulses) + "."
            )
        output_parts = []
        trials = summary.get("trials", {})
        if trials:
            extra = ""
            if trials.get("program") == PROGRAM_SOUND:
                extra = (
                    f" (infusion: {trials.get('completed_infusion_trials', 0)}, "
                    f"no infusion: {trials.get('completed_control_trials', 0)})"
                )
            self._set_label_text(
                self._program_status,
                f"{self._program_display_label(trials.get('program'))}: "
                f"{trials.get('completed_trials', 0)}/{trials.get('total_trials', 0)} trials completed{extra}; "
                f"{trials.get('aborted_trials', 0)} aborted. {trials.get('state', '')}",
            )
        else:
            self._set_label_text(self._program_status, "")
        self._last_text_refresh_perf = 0.0
        for key in ("do0", "do1", "p0", "p1", "sound", "trials", *OPTICAL_CHANNELS, B2_DO2):
            if summary.get(key, {}).get("error"):
                warnings.append(f"{key}: {summary[key]['error']}")
        sec_harp = summary.get("secondary_harp", {})
        if isinstance(sec_harp, dict):
            for key in ("do0", "do1", "p0", "p1", "do2", "do3", *OPTICAL_CHANNELS):
                if sec_harp.get(key, {}).get("error"):
                    warnings.append(f"B2:{key}: {sec_harp[key]['error']}")
            if sec_harp.get("reader_error"):
                warnings.append(f"B2 reader: {sec_harp['reader_error']}")
        if summary.get("error"):
            warnings.append(str(summary["error"]))
        for channel in (0, 2, 3):
            key = "p0" if channel == 0 else f"do{channel}"
            output = summary.get(key, {})
            if not isinstance(output, dict) or not output.get("enabled"):
                continue
            if channel == 0:
                output_parts.append(f"P0 reward: {output.get('pulse_total', 0)} pulses")
            elif channel == 2:
                state = str(output.get("single_status", "not_reached")).replace("_", " ")
                output_parts.append(f"DO2 syringe: {state}")
            else:
                do3_kind = "markers" if output.get("marker_mode", True) else "sound TTL"
                output_parts.append(f"DO3 {do3_kind}: {output.get('pulse_total', 0)}")
                counts = output.get("pulse_counts", {})
                if output.get("marker_mode", True) and (counts.get("start", 0) < 1 or counts.get("stop", 0) < 1):
                    warnings.append("DO3 alignment is incomplete: missing start or stop marker.")
            if output.get("error"):
                warnings.append(f"{key.upper()} output error: {output['error']}")
        for channel, label in ((P2_DO, "P2 DO"), (B2_DO2, "B2 DO2"), (P2_DIO, "P2 DIO"), (LED0, "LED0"), (LED1, "LED1")):
            output = summary.get(channel, {})
            if output.get("enabled"):
                v_note = f" @ {output['voltage_v']:.2f} V" if channel in (LED0, LED1) and "voltage_v" in output else ""
                output_parts.append(f"{label}{v_note}: {output.get('pulse_total', 0)} pulses")
        self._status.setText(
            f"Task finalized ({duration:.1f} s). "
            + "; ".join(filter(None, [detail, *output_parts]))
        )
        self._error.setText(" ".join(warnings))
        if self._last_output_folder:
            self._output.setText(
                f"Saved in: {self._last_output_folder}"
            )

    @QtCore.Slot()
    def _on_refresh_timer(self) -> None:
        self._refresh(force_text=False)

    def _refresh(self, *, force_text: bool = True) -> None:
        now = time.perf_counter()
        update_text = force_text or (
            now - self._last_text_refresh_perf >= self._text_refresh_interval_s
        )
        if update_text:
            self._last_text_refresh_perf = now
            elapsed = int(self._controller.elapsed_recording_s)
            hours, remainder = divmod(elapsed, 3600)
            minutes, seconds = divmod(remainder, 60)
            self._set_label_text(
                self._elapsed, f"{hours:02d}:{minutes:02d}:{seconds:02d}"
            )

        snapshot = self._controller.capture_snapshot()
        piezo_cnt_fn = getattr(self._controller, "piezo_sample_count", None)
        piezo_cnt = piezo_cnt_fn() if callable(piezo_cnt_fn) else None
        if update_text or piezo_cnt is None or piezo_cnt != self._last_piezo_sample_count:
            piezo = self._controller.piezo_snapshot(max_points=1000)
            self._refresh_piezo(piezo, update_text=update_text)
        if (
            self._secondary_piezo_panel.isVisible()
            or self._secondary_piezo_selected_for_run
            or self._secondary_piezo_panel.isChecked()
        ):
            sec_cnt_fn = getattr(self._controller, "secondary_piezo_sample_count", None)
            sec_cnt = sec_cnt_fn() if callable(sec_cnt_fn) else None
            if update_text or sec_cnt is None or sec_cnt != self._last_secondary_piezo_sample_count:
                sec_piezo = self._controller.secondary_piezo_snapshot(max_points=1000)
                self._refresh_secondary_piezo(sec_piezo, update_text=update_text)
        selected = {
            channel
            for channel, controls in self._camera_controls.items()
            if controls.isChecked()
        }
        if update_text:
            harp = self._controller.harp_snapshot()
            if self._controller.state == ControllerState.RECORDING:
                trials = harp.get("trials", {})
                if trials:
                    if trials.get("program") in (PROGRAM_GONOGO, PROGRAM_AUDITORY):
                        self._behavior_dashboard.show_result(trials)
                        active = trials.get("state") not in ("waiting", "post_trial", "error", "cancelled", "completed")
                        self._manual_reward_button.setEnabled(active and not trials.get("manual_busy") and not trials.get("finish_requested"))
                        self._finish_trial_button.setEnabled(active and not trials.get("finish_requested"))
                        activity = f"Rewarded Hits: {trials.get('rewarded_hits', 0)} | Manual rewards: {trials.get('manual_rewards', 0)}"
                        if trials.get("requested", {}).get("session_stop_mode") == "hit_trials":
                            activity += f" | Hit target: {trials['requested']['number_of_hit_trials']}"
                        if trials.get("finish_requested"):
                            activity += " | Finishing current trial"
                    elif trials.get("program") == PROGRAM_OPTICAL:
                        activity = " | ".join(
                            f"{label}: {harp.get(c, {}).get('state', 'idle')} "
                            f"{harp.get(c, {}).get('pulse_index', 0)}/{harp.get(c, {}).get('pulses_per_trial', 0)}"
                            for c, label in ((P2_DO, "P2 DO"), (B2_DO2, "B2 DO2"), (P2_DIO, "P2 DIO"), (LED0, "LED0"), (LED1, "LED1"))
                            if harp.get(c, {}).get("enabled"))
                    elif trials.get("program") == PROGRAM_RANDOM_REWARD:
                        selected_output = trials.get("requested", {}).get("output", "p0")
                        out_diag = harp.get(selected_output, {})
                        do3_diag = harp.get("do3", {})
                        done_pulses = int(out_diag.get("pulse_total", 0))
                        started_pulses = max(done_pulses, int(out_diag.get("started_pulses", 0)))
                        do3_done = int(do3_diag.get("pulse_total", 0))
                        if out_diag.get("state") == "high":
                            activity = (
                                f"{selected_output.upper()}: {done_pulses} pulses (HIGH — #{started_pulses}) | "
                                f"DO3 alignment: {do3_done} pulses"
                            )
                        else:
                            activity = (
                                f"{selected_output.upper()}: {done_pulses} pulses | "
                                f"DO3 alignment: {do3_done} pulses"
                            )
                    elif trials.get("program") == PROGRAM_SOUND:
                        sound_state = harp.get("sound", {}).get("state", "off")
                        current_id = trials.get("current_sound_id")
                        sync_label = (
                            "with infusion"
                            if trials.get("current_trial_infusion")
                            else "no infusion"
                        )
                        id_text = f" (ID {current_id}, {sync_label})" if current_id is not None else ""
                        activity = (
                            f"Sound: {sound_state}{id_text} | "
                            f"Infusion: {trials.get('completed_infusion_trials', 0)} | "
                            f"No infusion: {trials.get('completed_control_trials', 0)}"
                        )
                    elif self._is_custom_program(trials.get("program")):
                        self._behavior_dashboard.show_result(trials)
                        active = trials.get("state") not in ("waiting", "post_trial", "error", "cancelled", "completed")
                        self._manual_reward_button.setEnabled(active and not trials.get("manual_busy") and not trials.get("finish_requested"))
                        self._finish_trial_button.setEnabled(active and not trials.get("finish_requested"))
                        step_name = trials.get("current_step", "")
                        counts = trials.get("counts", {})
                        count_summary = ", ".join(f"{k}: {v}" for k, v in counts.items()) if counts else ""
                        requested = trials.get("requested", {})
                        req_steps = requested.get("steps", ()) if isinstance(requested, dict) else ()
                        all_req_steps = list(req_steps)
                        for tt in (requested.get("trial_types", ()) if isinstance(requested, dict) else ()):
                            if isinstance(tt, dict):
                                all_req_steps.extend(tt.get("steps", ()))
                        optical_parts = []
                        sec_diag_live = harp.get("secondary", {})
                        for board_prefix, diag_src in (("", harp), ("B2:", sec_diag_live if isinstance(sec_diag_live, dict) else {})):
                            for c, base_label in ((P2_DO, "P2 DO"), (P2_DIO, "P2 DIO"), (LED0, "LED0"), (LED1, "LED1")):
                                opt = diag_src.get(c, {})
                                if not isinstance(opt, dict) or not opt.get("enabled"):
                                    continue
                                full_lbl = f"{board_prefix}{base_label}"
                                state_str = str(opt.get("state", "idle"))
                                v_note = f" ({opt['voltage_v']:.2f} V)" if c in (LED0, LED1) and "voltage_v" in opt else ""
                                req_count = next(
                                    (int(s.get("pulse_count", 0)) for s in all_req_steps if isinstance(s, dict) and s.get("output") == full_lbl),
                                    0,
                                )
                                total_pulses = int(opt.get("pulses_per_trial", 0))
                                if state_str == "waiting" and req_count > total_pulses:
                                    total_pulses = req_count
                                optical_parts.append(
                                    f"{full_lbl}{v_note}: {state_str} {int(opt.get('pulse_index', 0))}/{total_pulses}"
                                )
                        p0_total = int(harp.get("p0", {}).get("pulse_total", 0) or 0)
                        uses_p0 = any(
                            isinstance(s, dict) and s.get("output") == "P0" and s.get("kind") in ("Reward", "TTL pulse")
                            for s in all_req_steps
                        )
                        p0_text = f"P0: {p0_total} pulses" if (p0_total > 0 or uses_p0) else ""
                        parts = [p for p in (step_name, *optical_parts, count_summary, p0_text) if p]
                        if trials.get("finish_requested"):
                            parts.append("Finishing current trial")
                        activity = " | ".join(parts)
                    else:
                        activity = (f"P1: {harp.get('p1', {}).get('pulse_total', 0)} pulses | "
                                    f"Sound: {harp.get('sound', {}).get('state', 'off')}")
                    self._set_label_text(
                        self._program_status,
                        f"{self._program_display_label(trials.get('program'))} | Trial "
                        f"{trials.get('current_trial', 0)}/{trials.get('total_trials', 0)} | "
                        f"{trials.get('state', '').replace('_', ' ')} | "
                        + activity,
                    )
                pulse_counts = harp.get("pulse_counts", {})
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
                sec_diag = harp.get("secondary", {})
                if self._secondary_piezo_selected_for_run and isinstance(sec_diag, dict):
                    sec_piezo_diag = sec_diag.get("piezo", {})
                    if isinstance(sec_piezo_diag, dict):
                        sec_text = (
                            f"B2 Piezo: {int(sec_piezo_diag.get('sample_count', 0))} "
                            f"@ {float(sec_piezo_diag.get('effective_rate_hz', 0.0)):.1f} Hz"
                        )
                        count_text = " | ".join(part for part in (count_text, sec_text) if part)
                        sec_err = str(sec_piezo_diag.get("error", "")).strip()
                        if sec_err and not piezo_error:
                            piezo_error = f"B2 Piezo: {sec_err}"
                output_errors = [f"{c.upper()}: {harp[c]['error']}" for c in (*OPTICAL_CHANNELS, "do0", "do1")
                                 if harp.get(c, {}).get("error")]
                if isinstance(sec_diag, dict):
                    for key in ("do0", "do1", "p0", "p1", "do2", "do3", *OPTICAL_CHANNELS):
                        if sec_diag.get(key, {}).get("error"):
                            output_errors.append(f"B2:{key.upper()}: {sec_diag[key]['error']}")
                    if sec_diag.get("reader_error"):
                        output_errors.append(f"B2: {sec_diag['reader_error']}")
                for channel in (0, 2, 3):
                    key = "p0" if channel == 0 else f"do{channel}"
                    output = harp.get(key, {})
                    if not output.get("enabled"):
                        continue
                    if channel == 0:
                        label = f"P0 reward: {output.get('state', 'waiting').upper()}"
                    elif channel == 2:
                        state = str(output.get("single_status", "waiting")).replace("_", " ").upper()
                        label = f"DO2 syringe: {state}"
                    else:
                        do3_kind = "markers" if output.get("marker_mode", True) else "sound TTL"
                        label = f"DO3 {do3_kind}: {output.get('pulse_total', 0)}"
                    count_text = " | ".join(filter(None, (count_text, label)))
                    if output.get("error"):
                        output_errors.append(f"{key.upper()}: {output['error']}")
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
                if output_errors:
                    self._set_label_text(
                        self._harp_status,
                        "<span style='color:#b00020'><b>HARP WARNING:</b> "
                        f"{'; '.join(output_errors)}</span> | {count_text}",
                    )
                elif piezo_error:
                    self._set_label_text(
                        self._harp_status,
                        "<span style='color:#b00020'><b>PIEZO WARNING:</b> "
                        f"{piezo_error}</span> | {count_text}",
                    )
                elif self._controller.elapsed_recording_s > 2.0 and missing:
                    self._set_label_text(
                        self._harp_status,
                        "<span style='color:#b00020'><b>HARP WARNING:</b> "
                        "no camera pulse events received</span> | " + count_text,
                    )
                else:
                    self._set_label_text(
                        self._harp_status,
                        "<span style='color:#208020'><b>Harp pulses</b></span> | "
                        + count_text,
                    )
            else:
                self._set_label_text(
                    self._harp_status, "Harp pulse logging: idle"
                )
        for channel in (0, 1):
            values = snapshot.get(channel)
            if values is None:
                if update_text:
                    self._set_label_text(
                        self._metrics[channel],
                        "Not active" if channel not in selected else "Waiting...",
                    )
                continue
            version = int(values.get("frame_version", 0))
            frame = values.get("frame")
            if (
                frame is not None
                and version != self._last_frame_versions.get(channel)
            ):
                self._last_frame_versions[channel] = version
                image, backing = self._array_to_image_zero_copy(frame)
                if image is not None:
                    self._views[channel].set_frame(image, backing=backing)

            if not update_text:
                continue
            set_fps = float(values.get("set_fps", 0.0))
            camera_fps = float(values.get("fps_camera", 0.0))
            host_fps = float(values.get("fps_host", 0.0))
            mode = str(values.get("mode", ""))
            triggered = bool(values.get("triggered", mode == "recording"))
            save_video = bool(values.get("save_video", mode == "recording"))
            if triggered and camera_fps > 0 and set_fps > 0:
                on_rate = abs(camera_fps - set_fps) / set_fps <= 0.05
                color = "#208020" if on_rate else "#b00020"
                rate_text = (
                    f"<span style='color:{color}'><b>"
                    f"{'PASS' if on_rate else 'WARN'}</b></span>"
                )
            elif not triggered and camera_fps > 0:
                rate_text = "FREE-RUN"
            else:
                rate_text = "MEASURING"
            error = str(values.get("error", ""))
            error_text = (
                f"<br><span style='color:#b00020'>{error}</span>"
                if error
                else ""
            )
            saving_text = (f"saved {values.get('saved', 0)} | dropped {values.get('dropped', 0)}"
                           if save_video else "preview only; no video saved")
            self._set_label_text(
                self._metrics[channel],
                f"{rate_text} | set {set_fps:.0f} Hz | camera "
                f"{camera_fps:.1f} Hz | PC {host_fps:.1f} Hz<br>"
                f"captured {values.get('captured', 0)} | "
                f"{saving_text}"
                f"{error_text}",
            )

    def _update_piezo_display(
        self,
        snapshot: dict[str, Any],
        *,
        selected: bool,
        set_visual_enabled,
        curve,
        plot,
        metrics_label: QtWidgets.QLabel,
        trace_window_s: float,
        last_sample_count: int,
        last_xrange: tuple[float, float] | None,
        update_text: bool,
    ) -> tuple[int, tuple[float, float] | None]:
        if not selected:
            set_visual_enabled(False)
            return last_sample_count, last_xrange
        set_visual_enabled(True)
        sample_count = int(snapshot.get("sample_count", 0))
        if sample_count != last_sample_count:
            times = np.asarray(snapshot.get("times", ()), dtype=float)
            volts = np.asarray(snapshot.get("volts", ()), dtype=float)
            if times.size and times.size == volts.size:
                if times.size > 1000:
                    times, volts = HarpCameraController._downsample_minmax(
                        times, volts, 1000
                    )
                latest = float(times[-1])
                curve.setData(times, volts, skipFiniteCheck=True)
                window = float(trace_window_s)
                if latest <= window:
                    x_range = (0.0, window)
                else:
                    right = math.ceil(latest * 10.0 - 1e-9) / 10.0
                    x_range = (round(right - window, 6), right)
                if x_range != last_xrange:
                    plot.setXRange(x_range[0], x_range[1], padding=0)
                    last_xrange = x_range
            last_sample_count = sample_count

        if not update_text:
            return last_sample_count, last_xrange
        voltage = snapshot.get("last_voltage_v")
        rate = float(snapshot.get("effective_rate_hz", 0.0))
        error = str(snapshot.get("error", "")).strip()
        active = self._controller.state in (
            ControllerState.PREVIEWING,
            ControllerState.RECORDING,
            ControllerState.TESTING_OUTPUT,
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
        self._set_label_text(
            metrics_label,
            f"{status} | {voltage_text} | {rate:.1f} Hz | "
            f"{sample_count} samples",
        )
        return last_sample_count, last_xrange

    def _refresh_piezo(
        self, snapshot: dict[str, Any], *, update_text: bool = True
    ) -> None:
        selected = (
            self._piezo_selected_for_run
            if self._controller.state
            not in (ControllerState.IDLE, ControllerState.PREVIEWING)
            else self._piezo_box.isChecked()
        )
        (
            self._last_piezo_sample_count,
            self._last_piezo_xrange,
        ) = self._update_piezo_display(
            snapshot,
            selected=selected,
            set_visual_enabled=self._set_piezo_visual_enabled,
            curve=self._piezo_curve,
            plot=self._piezo_plot,
            metrics_label=self._piezo_metrics,
            trace_window_s=self._initial.piezo.trace_window_s,
            last_sample_count=self._last_piezo_sample_count,
            last_xrange=self._last_piezo_xrange,
            update_text=update_text,
        )

    def _refresh_secondary_piezo(
        self, snapshot: dict[str, Any], *, update_text: bool = True
    ) -> None:
        selected = (
            self._secondary_piezo_selected_for_run
            if self._controller.state
            not in (ControllerState.IDLE, ControllerState.PREVIEWING)
            else self._secondary_piezo_panel.isChecked()
        )
        (
            self._last_secondary_piezo_sample_count,
            self._last_secondary_piezo_xrange,
        ) = self._update_piezo_display(
            snapshot,
            selected=selected,
            set_visual_enabled=self._set_secondary_piezo_visual_enabled,
            curve=self._secondary_piezo_curve,
            plot=self._secondary_piezo_plot,
            metrics_label=self._secondary_piezo_metrics,
            trace_window_s=self._initial.secondary_piezo.trace_window_s,
            last_sample_count=self._last_secondary_piezo_sample_count,
            last_xrange=self._last_secondary_piezo_xrange,
            update_text=update_text,
        )

    def _capture_program_layout(self) -> dict[str, Any]:
        return {
            "dock_state": bytes(self.saveState(self.LAYOUT_VERSION).toBase64()).decode("ascii"),
            "floating": {
                key: {"x": dock.x(), "y": dock.y(), "width": dock.width(), "height": dock.height()}
                for key, dock in self._docks.items() if dock.isFloating()
            },
        }

    def _apply_program_layout(
        self, entry: dict[str, Any], *, strict: bool = False
    ) -> bool:
        encoded = entry.get("dock_state", "") if isinstance(entry, dict) else ""
        ok = False
        try:
            state = QtCore.QByteArray(base64.b64decode(encoded, validate=True))
            ok = bool(self.restoreState(state, self.LAYOUT_VERSION))
        except (TypeError, ValueError):
            ok = False
        if not ok:
            self._reset_panel_layout()
            return False
        self._show_program_docks()
        floating = entry.get("floating", {})
        for key, dock in self._docks.items():
            saved = floating.get(key, {}) if isinstance(floating, dict) else {}
            if dock.isFloating():
                try:
                    rect = QtCore.QRect(
                        int(saved.get("x", dock.x())),
                        int(saved.get("y", dock.y())),
                        int(saved.get("width", dock.width())),
                        int(saved.get("height", dock.height())),
                    )
                except Exception:
                    if strict:
                        raise
                    log.warning("Could not restore floating dock geometry for %s; using defaults.", key)
                    self._reset_panel_layout()
                    return False
                dock.setGeometry(self._clamp_panel_rect(rect))
        return True

    def _save_layout(self) -> None:
        window_rect = (
            self.normalGeometry() if self.isMaximized() else self.geometry()
        )
        current_program = (
            self._shown_program
            or self._program.currentData()
            or PROGRAM_ALIGNMENT
        )
        current_entry = self._capture_program_layout()
        self._program_layouts[current_program] = current_entry
        payload = {
            "version": self.LAYOUT_VERSION,
            "active_program": current_program,
            "window": {
                "x": window_rect.x(),
                "y": window_rect.y(),
                "width": window_rect.width(),
                "height": window_rect.height(),
                "maximized": self.isMaximized(),
            },
            "dock_state": current_entry["dock_state"],
            "floating": current_entry["floating"],
            "programs": {
                k: v for k, v in self._program_layouts.items()
                if k != current_program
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
            if not isinstance(payload, dict):
                return
            version = int(payload.get("version", -1))
            # Old splitter layouts retain their window geometry and receive the
            # new default dock arrangement; no acquisition settings are changed.
            if version not in (1, self.LAYOUT_VERSION):
                return
            if version == self.LAYOUT_VERSION:
                programs = payload.get("programs", {})
                if isinstance(programs, dict):
                    for key, entry in programs.items():
                        if (
                            isinstance(key, str)
                            and key
                            and isinstance(entry, dict)
                            and isinstance(entry.get("dock_state"), str)
                        ):
                            self._program_layouts[key] = entry
                current_program = (
                    self._shown_program
                    or self._program.currentData()
                    or PROGRAM_ALIGNMENT
                )
                active_program = payload.get("active_program")
                top_entry = (
                    {
                        "dock_state": payload.get("dock_state", ""),
                        "floating": payload.get("floating", {}),
                    }
                    if "dock_state" in payload
                    else None
                )
                if top_entry is not None:
                    if isinstance(active_program, str) and active_program:
                        self._program_layouts[active_program] = top_entry
                    else:
                        self._program_layouts[current_program] = top_entry
                if current_program in self._program_layouts:
                    self._apply_program_layout(
                        self._program_layouts[current_program],
                        strict=True,
                    )
                else:
                    self._show_program_docks()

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
            self._reset_panel_layout()
            log.warning(
                "Could not restore GUI layout %s (%s); using defaults.",
                self._layout_path,
                exc,
            )
        finally:
            self._layout_ready = True

    @staticmethod
    def _clamp_panel_rect(rect):
        screens = QtWidgets.QApplication.screens()
        if not screens:
            return rect
        areas = [screen.availableGeometry() for screen in screens]
        area = max(areas, key=lambda item: item.intersected(rect).width() * item.intersected(rect).height())
        if area.intersected(rect).isEmpty():
            area = QtWidgets.QApplication.primaryScreen().availableGeometry()
        width = min(max(180, rect.width()), area.width())
        height = min(max(120, rect.height()), area.height())
        return QtCore.QRect(min(max(rect.x(), area.left()), area.right() - width + 1),
                            min(max(rect.y(), area.top()), area.bottom() - height + 1), width, height)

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
    def _array_to_image_zero_copy(array: Any) -> tuple[QtGui.QImage | None, Any]:
        """Build a QImage backed directly by a contiguous NumPy buffer (no extra memcpy)."""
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
                return None, None
            image = QtGui.QImage(
                contiguous.data,
                width,
                height,
                contiguous.strides[0],
                image_format,
            )
            return image, contiguous
        except Exception:
            log.exception("Could not convert camera frame for Qt")
            return None, None

    @staticmethod
    def _array_to_image(array: Any) -> QtGui.QImage | None:
        image, _backing = MainWindow._array_to_image_zero_copy(array)
        return image.copy() if image is not None else None

    @classmethod
    def _array_to_pixmap(cls, array: Any) -> QtGui.QPixmap | None:
        image = cls._array_to_image(array)
        return QtGui.QPixmap.fromImage(image) if image is not None else None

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
        QtWidgets.QApplication.processEvents()
        event.accept()


def main(argv: list[str] | None = None, *, prompt_startup: bool = True) -> int:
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
    initial_settings = load_settings(config_path())
    if prompt_startup:
        choice = prompt_taskdesigner_on_startup(task_count=len(initial_settings.custom_tasks))
        if choice == "cancel":
            return 0
        if choice == "taskdesigner":
            dialog = TaskdesignerDialog(initial_settings)
            if dialog.exec() == QtWidgets.QDialog.Accepted:
                initial_settings = dialog.updated_settings(
                    select_current=(dialog.selected_program_key is not None)
                )
                save_settings(initial_settings, config_path())
    window = MainWindow(initial_settings=initial_settings)
    window.show()
    return app.exec()
