"""PySide6 Taskdesigner startup prompt, visual flow timeline, and task editor."""

from __future__ import annotations

import copy
import dataclasses
import html
import pathlib
import uuid
from collections.abc import Mapping
from typing import Any

from PySide6 import QtCore, QtGui, QtWidgets

from .settings import (
    CameraSettings,
    LED_MAX_VOLTAGE_V,
    LED_MIN_VOLTAGE_V,
    PROGRAM_LABELS,
    RecorderSettings,
    VIDEO_ENCODERS,
    led_voltage_to_current_ma,
)
from .taskdesigner import (
    ALL_BOARD_PORTS,
    ALL_OPTICAL_OUTPUT_CHANNELS,
    ALL_REGISTERABLE_PORTS,
    ALL_REWARD_OUTPUT_CHANNELS,
    ALL_TASK_OUTPUT_CHANNELS,
    ANALOG_SENSOR_PORTS,
    CUSTOM_PROGRAM_PREFIX,
    DEFAULT_CSV_FILENAMES,
    DO3_MODE_MARKERS,
    DO3_TASK_MODES,
    HARP_PORT_SPECIFICATIONS,
    LED_OUTPUT_CHANNELS,
    NATIVE_CAMERA_TRIGGER_PORTS,
    OPTICAL_OUTPUT_CHANNELS,
    OVERRIDE_PARAMETERS,
    PORT_SECTION_GROUPS,
    REWARD_OUTPUT_CHANNELS,
    SECONDARY_PORT_SECTION_GROUPS,
    SECONDARY_REGISTERABLE_PORTS,
    STEP_KINDS,
    TASK_OUTPUT_CHANNELS,
    TRIAL_ORDERS,
    TRIAL_ROLE_LABELS,
    TRIAL_ROLES,
    CustomTaskDefinition,
    TaskStep,
    TaskTrialType,
    _slugify_id,
    allowed_channels_for_kind,
    allowed_step_kinds_for_ports,
    describe_task_port_mapping,
    format_port_display,
    get_port_capability,
    is_led_port,
    is_secondary_port,
    load_task_file,
    normalize_csv_filename,
    save_task_file,
    scaffold_task_from_registered_ports,
    scan_connected_harp_boards,
    template_from_program,
    validate_csv_filename,
)

STEP_COLORS = {
    "Wait": "#4f6d7a",
    "Play sound": "#2a9d8f",
    "Await response": "#d97706",
    "Branch": "#7c3aed",
    "Reward": "#16a34a",
    "TTL pulse": "#2563eb",
    "Optical train": "#0891b2",
    "Marker": "#64748b",
    "Repeat": "#dc2626",
}


class StartupPromptDialog(QtWidgets.QDialog):
    """Startup chooser asking whether to launch Taskdesigner before recording."""

    def __init__(self, *, task_count: int = 0, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.choice = "cancel"
        self.setWindowTitle("TwoCamera Startup")
        self.setModal(True)
        self.resize(470, 210)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(18, 18, 18, 16)

        title = QtWidgets.QLabel("Start with Taskdesigner?")
        font = title.font()
        font.setPointSize(font.pointSize() + 3)
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)

        count_note = (
            f" ({task_count} custom task{'s' if task_count != 1 else ''} saved)"
            if task_count > 0
            else ""
        )
        body = QtWidgets.QLabel(
            "Would you like to open Taskdesigner to build, load, or edit a task "
            f"before entering the main recording window?{count_note}"
        )
        body.setWordWrap(True)
        layout.addWidget(body)
        layout.addStretch(1)

        buttons = QtWidgets.QHBoxLayout()
        buttons.setSpacing(8)
        self.open_taskdesigner_button = QtWidgets.QPushButton("Open Taskdesigner…")
        self.open_taskdesigner_button.setDefault(True)
        self.open_recorder_button = QtWidgets.QPushButton("Go to Recording Window")
        self.cancel_button = QtWidgets.QPushButton("Cancel")

        self.open_taskdesigner_button.clicked.connect(lambda: self._choose("taskdesigner"))
        self.open_recorder_button.clicked.connect(lambda: self._choose("recorder"))
        self.cancel_button.clicked.connect(self.reject)

        buttons.addStretch(1)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.open_recorder_button)
        buttons.addWidget(self.open_taskdesigner_button)
        layout.addLayout(buttons)

    def _choose(self, choice: str) -> None:
        self.choice = choice
        self.accept()


def prompt_taskdesigner_on_startup(
    parent: QtWidgets.QWidget | None = None,
    *,
    task_count: int = 0,
) -> str:
    """Prompt the user on startup; return 'taskdesigner', 'recorder', or 'cancel'."""
    dialog = StartupPromptDialog(task_count=task_count, parent=parent)
    if dialog.exec() == QtWidgets.QDialog.Accepted:
        return dialog.choice
    return "cancel"


class TimelineWidget(QtWidgets.QWidget):
    """Visual horizontal block diagram of TaskStep blocks and branch/repeat arcs."""

    step_selected = QtCore.Signal(int)

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._steps: tuple[TaskStep, ...] = ()
        self._selected = -1
        self._device_labels: dict[str, str] = {}
        self._rects: list[QtCore.QRectF] = []
        self.setMinimumHeight(136)
        self.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)

    def set_steps(
        self,
        steps: tuple[TaskStep, ...] | list[TaskStep],
        selected: int = -1,
        *,
        device_labels: Mapping[str, str] | None = None,
    ) -> None:
        self._steps = tuple(steps)
        self._selected = selected
        self._device_labels = {
            str(k): str(v).strip()
            for k, v in (device_labels or {}).items()
            if str(v or "").strip()
        }
        width = max(560, 28 + len(self._steps) * 182)
        self.setMinimumWidth(width)
        self.updateGeometry()
        self.update()

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        pos = event.position()
        for idx, rect in enumerate(self._rects):
            if rect.contains(pos):
                self._selected = idx
                self.step_selected.emit(idx)
                self.update()
                return
        super().mousePressEvent(event)

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        painter.fillRect(self.rect(), QtGui.QColor("#0f172a"))
        self._rects = []

        if not self._steps:
            painter.setPen(QtGui.QColor("#94a3b8"))
            painter.drawText(self.rect(), QtCore.Qt.AlignCenter, "No steps yet — add steps below")
            return

        positions = {step.id: idx for idx, step in enumerate(self._steps)}
        x = 16.0
        y = 22.0
        w = 162.0
        h = 54.0
        gap = 18.0

        for idx, step in enumerate(self._steps):
            rect = QtCore.QRectF(x, y, w, h)
            self._rects.append(rect)
            color = QtGui.QColor(STEP_COLORS.get(step.kind, "#475569"))
            painter.setBrush(color)
            pen_color = QtGui.QColor("#fbbf24") if idx == self._selected else QtGui.QColor("#e2e8f0")
            pen_width = 2.5 if idx == self._selected else 1.0
            painter.setPen(QtGui.QPen(pen_color, pen_width))
            painter.drawRoundedRect(rect, 8, 8)

            painter.setPen(QtGui.QColor("#ffffff"))
            font = painter.font()
            font.setBold(True)
            font.setPointSize(max(8, font.pointSize()))
            painter.setFont(font)
            title = step.name or step.kind
            painter.drawText(
                rect.adjusted(6, 5, -6, -24),
                QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter | QtCore.Qt.TextSingleLine,
                f"{idx + 1}. {title}",
            )

            font.setBold(False)
            font.setPointSize(max(7, font.pointSize() - 1))
            painter.setFont(font)
            painter.setPen(QtGui.QColor("#e2e8f0"))
            painter.drawText(
                rect.adjusted(6, 26, -6, -4),
                QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter | QtCore.Qt.TextSingleLine,
                self._step_subtitle(step),
            )

            if idx < len(self._steps) - 1:
                painter.setPen(QtGui.QPen(QtGui.QColor("#64748b"), 1.6))
                y_mid = y + h / 2
                painter.drawLine(QtCore.QPointF(x + w, y_mid), QtCore.QPointF(x + w + gap, y_mid))
            x += w + gap

        self._draw_jumps(painter, positions, y + h)

    def _step_subtitle(self, step: TaskStep) -> str:
        dev = self._device_labels.get(step.output, "")
        out_lbl = f"{step.output} [{dev}]" if dev else step.output
        sensor = getattr(step, "sensor", "ADC0")
        if step.kind == "Wait":
            base = (
                f"Wait {step.duration_ms:g}..{step.maximum_ms:g} ms"
                if step.randomize
                else f"Wait {step.duration_ms:g} ms"
            )
            ext = (" +B2ext" if sensor == "B2:ADC0" else " +ext") if step.prolong_on_lick else ""
            return f"{base}{ext}"
        if step.kind == "Play sound":
            return f"Sound slot {step.sound_slot}"
        if step.kind == "Await response":
            piezo_lbl = "B2 Piezo" if sensor == "B2:ADC0" else "Piezo"
            return f"{piezo_lbl} {step.duration_ms:g} ms"
        if step.kind == "Reward":
            return f"{out_lbl} {step.duration_ms:g} ms"
        if step.kind == "TTL pulse":
            v_note = f" @ {step.voltage_v:g}V" if is_led_port(step.output) else ""
            d_note = f" +{step.delay_ms:g}ms" if step.delay_ms > 0 else ""
            return f"{out_lbl} x{step.pulse_count}{v_note}{d_note}"
        if step.kind == "Optical train":
            v_note = f" @ {step.voltage_v:g}V" if is_led_port(step.output) else ""
            d_note = f" +{step.delay_ms:g}ms" if step.delay_ms > 0 else ""
            return f"{out_lbl} {step.frequency_hz:g}Hz {step.duty_cycle_pct:g}% x{step.pulse_count}{v_note}{d_note}"
        if step.kind == "Repeat":
            return f"Loop x{step.repeat_count}"
        return step.kind

    def _draw_jumps(
        self,
        painter: QtGui.QPainter,
        positions: dict[str, int],
        bottom_y: float,
    ) -> None:
        arcs: list[tuple[int, int, QtGui.QColor, str]] = []
        for idx, step in enumerate(self._steps):
            if step.kind == "Branch":
                if step.true_target in positions:
                    arcs.append((idx, positions[step.true_target], QtGui.QColor("#22c55e"), "hit"))
                if step.false_target in positions:
                    arcs.append((idx, positions[step.false_target], QtGui.QColor("#f59e0b"), "miss"))
            elif step.kind == "Repeat" and step.repeat_target in positions:
                arcs.append((idx, positions[step.repeat_target], QtGui.QColor("#f87171"), f"x{step.repeat_count}"))

        for row, (src_idx, dst_idx, color, label) in enumerate(arcs):
            if src_idx >= len(self._rects) or dst_idx >= len(self._rects):
                continue
            sx = self._rects[src_idx].center().x()
            dx = self._rects[dst_idx].center().x()
            arc_y = bottom_y + 14 + (row % 3) * 14
            painter.setPen(QtGui.QPen(color, 1.5))
            path = QtGui.QPainterPath()
            path.moveTo(sx, bottom_y)
            path.lineTo(sx, arc_y)
            path.lineTo(dx, arc_y)
            path.lineTo(dx, bottom_y + 3)
            painter.drawPath(path)
            painter.drawText(
                QtCore.QPointF((sx + dx) / 2 - 10, arc_y - 2),
                label,
            )


class _PortCardButton(QtWidgets.QPushButton):
    """Checkable port card with word-wrapped label so grids stay compact."""

    def __init__(self, text: str = "", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__("", parent)
        self._plain_text = text
        self._label = QtWidgets.QLabel(self)
        self._label.setWordWrap(True)
        self._label.setAlignment(QtCore.Qt.AlignLeft | QtCore.Qt.AlignTop)
        self._label.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents, True)
        self._label.setTextInteractionFlags(QtCore.Qt.NoTextInteraction)
        self._label.setStyleSheet("background: transparent; border: none;")
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.addWidget(self._label)
        self.setSizePolicy(
            QtWidgets.QSizePolicy.Expanding,
            QtWidgets.QSizePolicy.MinimumExpanding,
        )
        self.setMinimumWidth(140)
        self.setMinimumHeight(102)
        self.setText(text)

    def text(self) -> str:
        return self._plain_text

    def setText(self, text: str) -> None:
        self._plain_text = text
        lines = text.split("\n")
        if lines and lines[0]:
            first = html.escape(lines[0])
            rest = "<br/>".join(html.escape(line) for line in lines[1:])
            formatted = f"<b>{first}</b>" + (f"<br/>{rest}" if rest else "")
        else:
            formatted = html.escape(text)
        self._label.setText(formatted)

    def sizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(220, 106)

    def minimumSizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(140, 96)


class TaskdesignerDialog(QtWidgets.QDialog):
    """Taskdesigner dialog embedded inside TwoCamera for custom task authoring."""

    def __init__(
        self,
        settings: RecorderSettings,
        *,
        initial_program: str | None = None,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("TwoCamera Taskdesigner")
        self.setWindowFlags(
            self.windowFlags()
            | QtCore.Qt.WindowMaximizeButtonHint
            | QtCore.Qt.WindowMinimizeButtonHint
            | QtCore.Qt.WindowCloseButtonHint
        )
        self.setSizeGripEnabled(True)
        self.resize(1240, 860)
        self.setMinimumSize(820, 560)

        self._base_settings = settings
        self._tasks: dict[str, CustomTaskDefinition] = dict(settings.custom_tasks)
        self._selected_task_id: str = ""
        self._selected_step_idx: int = 0
        self._selected_type_idx: int = 0
        self._editing_scope: str = "__default__"
        self._discovered_boards: list[dict[str, Any]] = []
        self._camera_ports_touched = False
        self._port_card_disabled_camera: set[int] = set()
        self._port_cards: dict[str, QtWidgets.QPushButton] = {}
        self._secondary_port_cards: dict[str, QtWidgets.QPushButton] = {}
        self._selected_port_key: str = "DO0"
        self._cam_enabled: dict[int, QtWidgets.QCheckBox] = {}
        self._cam_mode_combo: dict[int, QtWidgets.QComboBox] = {}
        self._cam_trigger_combo: dict[int, QtWidgets.QComboBox] = {}
        self._cam_serial: dict[int, QtWidgets.QLineEdit] = {}
        self._cam_fps: dict[int, QtWidgets.QSpinBox] = {}
        self._cam_exp: dict[int, QtWidgets.QDoubleSpinBox] = {}
        self._cam_roi: dict[int, tuple[QtWidgets.QSpinBox, QtWidgets.QSpinBox, QtWidgets.QSpinBox, QtWidgets.QSpinBox]] = {}
        self._cam_pulses_csv_edit: dict[int, QtWidgets.QLineEdit] = {}
        self._cam_ts_csv_edit: dict[int, QtWidgets.QLineEdit] = {}
        self._undo_stack: list[CustomTaskDefinition] = []
        self._redo_stack: list[CustomTaskDefinition] = []
        self._syncing = False
        self.selected_program_key: str | None = None
        self._saved_requested = False

        if initial_program and initial_program.startswith(CUSTOM_PROGRAM_PREFIX):
            cid = initial_program[len(CUSTOM_PROGRAM_PREFIX) :]
            if cid in self._tasks:
                self._selected_task_id = cid
        if not self._selected_task_id and settings.is_custom_task and settings.active_custom_task is not None:
            self._selected_task_id = settings.active_custom_task.id
        if not self._selected_task_id and self._tasks:
            self._selected_task_id = next(iter(self._tasks))
        if not self._selected_task_id:
            if initial_program and not initial_program.startswith(CUSTOM_PROGRAM_PREFIX):
                starter = template_from_program(initial_program, settings)
            else:
                starter = CustomTaskDefinition.starter()
            self._tasks[starter.id] = starter
            self._selected_task_id = starter.id

        active = self._tasks[self._selected_task_id]
        if active.trial_types and active.trial_types[0].steps:
            self._editing_scope = "cond:0"

        self._build_ui()
        self._load_active_into_ui()

    def _unique_id(self, preferred: str) -> str:
        base = _slugify_id(preferred)
        candidate = base
        suffix = 2
        while candidate in self._tasks:
            candidate = f"{base}_{suffix}"
            suffix += 1
        return candidate

    def current_task(self) -> CustomTaskDefinition:
        return self._tasks[self._selected_task_id]

    def _enabled_cameras_set(self) -> set[int]:
        return {ch for ch in (0, 1) if ch in self._cam_enabled and self._cam_enabled[ch].isChecked()}

    def _active_camera_trigger_ports(self, task: CustomTaskDefinition | None = None) -> set[str]:
        active: set[str] = set()
        for ch in (0, 1):
            if ch in self._cam_enabled and self._cam_enabled[ch].isChecked():
                port = str(self._cam_trigger_combo[ch].currentData() or ("DO0" if ch == 0 else "DO1"))
                if port:
                    active.add(port)
        if not active and task is not None and not self._cam_enabled:
            active.update(p for p in task.camera_trigger_ports.values() if p)
        return active

    def updated_settings(self, *, select_current: bool = True) -> RecorderSettings:
        """Return RecorderSettings updated with edited custom tasks, cameras, Piezo, and COM ports."""
        task = self.current_task()
        program = task.program_key if select_current else self._base_settings.program
        if not select_current and self._base_settings.is_custom_task:
            if self._base_settings.program[len(CUSTOM_PROGRAM_PREFIX) :] not in self._tasks:
                program = next(iter(PROGRAM_LABELS))
        behavior_port = self._behavior_port_edit.text().strip() or self._base_settings.behavior_port
        sec_enabled = self._secondary_enabled_check.isChecked()
        secondary_behavior_port = (
            self._secondary_port_edit.text().strip()
            if sec_enabled
            else ""
        )
        sound_port = self._sound_port_edit.text().strip() or self._base_settings.sound_port

        cameras_list: list[CameraSettings] = []
        for idx, cam in enumerate(self._base_settings.cameras):
            if idx in self._cam_enabled:
                roi_w, roi_h, roi_x, roi_y = self._cam_roi[idx]
                w_val = roi_w.value()
                h_val = roi_h.value()
                roi = (
                    (w_val, h_val, roi_x.value(), roi_y.value())
                    if w_val > 0 and h_val > 0
                    else None
                )
                trig = str(
                    self._cam_trigger_combo[idx].currentData()
                    or cam.trigger_port
                    or ("DO0" if idx == 0 else "DO1")
                )
                save_cam = bool(self._cam_mode_combo[idx].currentData())
                cameras_list.append(
                    dataclasses.replace(
                        cam,
                        enabled=bool(self._cam_enabled[idx].isChecked()),
                        serial=self._cam_serial[idx].text().strip(),
                        frame_rate_hz=int(self._cam_fps[idx].value()),
                        exposure_us=float(self._cam_exp[idx].value()),
                        roi=roi,
                        trigger_port=trig,
                        save_video=save_cam,
                    )
                )
            else:
                cameras_list.append(cam)
        cameras = tuple(cameras_list)

        selected_cams = [c for c in cameras if c.enabled]
        if selected_cams:
            save_video = any(bool(c.save_video) for c in selected_cams)
        else:
            save_video = self._base_settings.save_video

        registered = set(task.registered_ports or ())
        primary_piezo_enabled = ("ADC0" in registered) or task.requires_primary_piezo
        secondary_piezo_enabled = (
            (sec_enabled and ("B2:ADC0" in registered))
            or task.requires_secondary_piezo
        )
        video_encoder = str(
            self._video_encoder_combo.currentData() or self._base_settings.video_encoder
        )

        return dataclasses.replace(
            self._base_settings,
            program=program,
            behavior_port=behavior_port,
            secondary_behavior_port=secondary_behavior_port,
            sound_port=sound_port,
            cameras=cameras,
            save_video=save_video,
            video_encoder=video_encoder,
            piezo=dataclasses.replace(
                self._base_settings.piezo,
                enabled=primary_piezo_enabled,
            ),
            secondary_piezo=dataclasses.replace(
                self._base_settings.secondary_piezo,
                enabled=secondary_piezo_enabled,
            ),
            custom_tasks=dict(self._tasks),
        )

    def _build_ui(self) -> None:
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        # Toolbar row
        toolbar = QtWidgets.QHBoxLayout()
        toolbar.setSpacing(4)
        toolbar.addWidget(QtWidgets.QLabel("Task:"))
        self._task_combo = QtWidgets.QComboBox()
        self._task_combo.setMinimumWidth(80)
        self._task_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._task_combo.setMinimumContentsLength(8)
        self._task_combo.currentIndexChanged.connect(self._on_task_selected)
        toolbar.addWidget(self._task_combo, 1)

        self._new_btn = QtWidgets.QPushButton("New")
        self._new_btn.clicked.connect(self._new_task)
        toolbar.addWidget(self._new_btn)

        self._dup_btn = QtWidgets.QPushButton("Duplicate")
        self._dup_btn.clicked.connect(self._duplicate_task)
        toolbar.addWidget(self._dup_btn)

        self._del_btn = QtWidgets.QPushButton("Delete")
        self._del_btn.clicked.connect(self._delete_task)
        toolbar.addWidget(self._del_btn)

        self._template_btn = QtWidgets.QToolButton()
        self._template_btn.setText("Templates…")
        self._template_btn.setToolTip("Load Starter or TwoCamera Program Template")
        self._template_btn.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        template_menu = QtWidgets.QMenu(self._template_btn)
        starter_action = template_menu.addAction("Starter (Sound -> Response -> Reward)")
        starter_action.triggered.connect(lambda: self.load_template("starter"))
        template_menu.addSeparator()
        for key, label in PROGRAM_LABELS.items():
            act = template_menu.addAction(label)
            act.triggered.connect(lambda _checked=False, k=key: self.load_template(k))
        self._template_btn.setMenu(template_menu)
        toolbar.addWidget(self._template_btn)

        self._import_btn = QtWidgets.QPushButton("Import…")
        self._import_btn.clicked.connect(self._prompt_import)
        toolbar.addWidget(self._import_btn)

        self._export_btn = QtWidgets.QPushButton("Export…")
        self._export_btn.clicked.connect(self._prompt_export)
        toolbar.addWidget(self._export_btn)

        self._port_map_btn = QtWidgets.QPushButton("Harp Ports…")
        self._port_map_btn.setToolTip("Jump to Step 1: Hardware, Devices & Port Setup")
        self._port_map_btn.clicked.connect(lambda: self._main_tabs.setCurrentIndex(0))
        toolbar.addWidget(self._port_map_btn)

        self._undo_btn = QtWidgets.QPushButton("Undo")
        self._undo_btn.clicked.connect(self.undo)
        self._redo_btn = QtWidgets.QPushButton("Redo")
        self._redo_btn.clicked.connect(self.redo)
        toolbar.addWidget(self._undo_btn)
        toolbar.addWidget(self._redo_btn)
        for tb_btn in (
            self._new_btn,
            self._dup_btn,
            self._del_btn,
            self._import_btn,
            self._export_btn,
            self._port_map_btn,
            self._undo_btn,
            self._redo_btn,
        ):
            tb_btn.setStyleSheet("padding: 3px 6px;")
        outer.addLayout(toolbar)

        self._main_tabs = QtWidgets.QTabWidget()
        outer.addWidget(self._main_tabs, 1)

        # Tab 1 widget ("2. Design Experiment Protocol")
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        workspace = QtWidgets.QWidget()
        ws_layout = QtWidgets.QVBoxLayout(workspace)
        ws_layout.setContentsMargins(6, 6, 6, 6)
        ws_layout.setSpacing(8)
        scroll.setWidget(workspace)

        reg_bar = QtWidgets.QFrame()
        reg_bar.setFrameShape(QtWidgets.QFrame.StyledPanel)
        reg_bar.setStyleSheet(
            "QFrame { background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 6px; }"
        )
        reg_bar_layout = QtWidgets.QHBoxLayout(reg_bar)
        reg_bar_layout.setContentsMargins(10, 6, 10, 6)
        reg_bar_layout.setSpacing(8)
        self._back_to_ports_btn = QtWidgets.QPushButton("← Step 1: Hardware && Ports")
        self._back_to_ports_btn.clicked.connect(lambda: self._main_tabs.setCurrentIndex(0))
        banners_col = QtWidgets.QVBoxLayout()
        banners_col.setSpacing(2)
        self._step2_ports_label = QtWidgets.QLabel("Step 2 — Enabled Ports:")
        self._step2_ports_label.setWordWrap(True)
        self._step2_ports_label.setStyleSheet("border: none; font-weight: 600; color: #0f172a;")
        self._step2_devices_label = QtWidgets.QLabel("")
        self._step2_devices_label.setWordWrap(True)
        self._step2_devices_label.setStyleSheet("border: none; color: #334155; font-size: 11px;")
        banners_col.addWidget(self._step2_ports_label)
        banners_col.addWidget(self._step2_devices_label)
        self._scaffold_from_ports_btn = QtWidgets.QPushButton(
            "Build Starter Flow from Registered Ports"
        )
        self._scaffold_from_ports_btn.clicked.connect(self._scaffold_from_registered_ports)
        reg_bar_layout.addWidget(self._back_to_ports_btn)
        reg_bar_layout.addLayout(banners_col, 1)
        reg_bar_layout.addWidget(self._scaffold_from_ports_btn)
        ws_layout.addWidget(reg_bar)

        # Top split: Task settings + Step flow / editor
        splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        ws_layout.addWidget(splitter, 1)

        # Left column: Task & hardware defaults
        left_panel = QtWidgets.QWidget()
        left_panel.setMaximumWidth(355)
        left_layout = QtWidgets.QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 4, 0)
        task_box = QtWidgets.QGroupBox("Task && Hardware Settings")
        task_form = QtWidgets.QFormLayout(task_box)
        task_form.setFieldGrowthPolicy(QtWidgets.QFormLayout.ExpandingFieldsGrow)

        self._name_edit = QtWidgets.QLineEdit()
        self._id_label = QtWidgets.QLabel()
        self._trials_spin = QtWidgets.QSpinBox()
        self._trials_spin.setRange(1, 10000)
        self._seed_spin = QtWidgets.QSpinBox()
        self._seed_spin.setRange(0, 2147483647)
        self._random_seed_check = QtWidgets.QCheckBox("New random seed each session")
        self._initial_delay_spin = QtWidgets.QDoubleSpinBox()
        self._initial_delay_spin.setRange(0.0, 3600.0)
        self._initial_delay_spin.setDecimals(2)
        self._initial_delay_spin.setSuffix(" s")
        self._post_trial_spin = QtWidgets.QDoubleSpinBox()
        self._post_trial_spin.setRange(0.0, 3600.0)
        self._post_trial_spin.setDecimals(2)
        self._post_trial_spin.setSuffix(" s")
        self._trial_order_combo = QtWidgets.QComboBox()
        for order in TRIAL_ORDERS:
            self._trial_order_combo.addItem(order)

        self._do3_enabled_check = QtWidgets.QCheckBox("Enable B1 DO3 alignment pulses")
        self._do3_mode_combo = QtWidgets.QComboBox()
        for mode_key, mode_label in DO3_TASK_MODES.items():
            self._do3_mode_combo.addItem(mode_label, mode_key)
        self._do3_mode_combo.setVisible(False)
        self._do3_width_spin = QtWidgets.QSpinBox()
        self._do3_width_spin.setRange(1, 5000)
        self._do3_width_spin.setSuffix(" ms")
        self._do3_interval_spin = QtWidgets.QDoubleSpinBox()
        self._do3_interval_spin.setRange(0.05, 3600.0)
        self._do3_interval_spin.setDecimals(2)
        self._do3_interval_spin.setSuffix(" s")
        self._do3_hardware_pwm_check = QtWidgets.QCheckBox("DO3 Hardware PWM when eligible (1–500 Hz)")
        self._do3_hardware_pwm_check.setChecked(True)

        self._lick_thresh_spin = QtWidgets.QDoubleSpinBox()
        self._lick_thresh_spin.setRange(0.001, 5.0)
        self._lick_thresh_spin.setDecimals(3)
        self._lick_thresh_spin.setSingleStep(0.01)
        self._lick_thresh_spin.setSuffix(" V")
        self._lick_debounce_spin = QtWidgets.QDoubleSpinBox()
        self._lick_debounce_spin.setRange(0.0, 5000.0)
        self._lick_debounce_spin.setDecimals(1)
        self._lick_debounce_spin.setSuffix(" ms")
        self._sound_atten_spin = QtWidgets.QDoubleSpinBox()
        self._sound_atten_spin.setRange(0.0, 130.0)
        self._sound_atten_spin.setDecimals(1)
        self._sound_atten_spin.setSuffix(" dB")
        self._one_reward_check = QtWidgets.QCheckBox("Max 1 automatic reward per trial")
        self._notes_edit = QtWidgets.QLineEdit()

        task_form.addRow("Task name", self._name_edit)
        task_form.addRow("Program ID", self._id_label)
        task_form.addRow("Trials", self._trials_spin)
        task_form.addRow("Random seed", self._seed_spin)
        task_form.addRow(self._random_seed_check)
        task_form.addRow("Initial delay", self._initial_delay_spin)
        task_form.addRow("Post-trial tail", self._post_trial_spin)
        task_form.addRow("Trial order", self._trial_order_combo)
        task_form.addRow(self._do3_enabled_check)
        task_form.addRow("DO3 pulse width", self._do3_width_spin)
        task_form.addRow("DO3 marker interval", self._do3_interval_spin)
        task_form.addRow("DO3 timing", self._do3_hardware_pwm_check)
        task_form.addRow("Piezo threshold", self._lick_thresh_spin)
        task_form.addRow("Piezo debounce", self._lick_debounce_spin)
        task_form.addRow("Sound attenuation", self._sound_atten_spin)
        task_form.addRow(self._one_reward_check)
        task_form.addRow("Notes", self._notes_edit)
        left_layout.addWidget(task_box)
        left_layout.addStretch(1)
        splitter.addWidget(left_panel)

        for widget in (
            self._name_edit,
            self._notes_edit,
        ):
            widget.editingFinished.connect(self._commit_task_fields)
        for widget in (
            self._trials_spin,
            self._seed_spin,
            self._initial_delay_spin,
            self._post_trial_spin,
            self._do3_width_spin,
            self._do3_interval_spin,
            self._lick_thresh_spin,
            self._lick_debounce_spin,
            self._sound_atten_spin,
        ):
            widget.valueChanged.connect(self._commit_task_fields)
        self._trial_order_combo.currentIndexChanged.connect(self._commit_task_fields)
        self._do3_mode_combo.currentIndexChanged.connect(self._commit_task_fields)
        self._do3_enabled_check.toggled.connect(self._commit_task_fields)
        self._do3_hardware_pwm_check.toggled.connect(self._commit_task_fields)
        self._one_reward_check.toggled.connect(self._commit_task_fields)
        self._random_seed_check.toggled.connect(self._commit_task_fields)

        # Right column: Flow-scope selector, Timeline, step list, step editor, and trial types
        right_panel = QtWidgets.QWidget()
        right_layout = QtWidgets.QVBoxLayout(right_panel)
        right_layout.setContentsMargins(4, 0, 0, 0)
        right_layout.setSpacing(8)

        scope_row = QtWidgets.QHBoxLayout()
        scope_row.setSpacing(6)
        scope_row.addWidget(QtWidgets.QLabel("Editing step flow for:"))
        self._flow_scope_combo = QtWidgets.QComboBox()
        self._flow_scope_combo.currentIndexChanged.connect(self._on_flow_scope_changed)
        scope_row.addWidget(self._flow_scope_combo, 1)
        self._copy_steps_btn = QtWidgets.QPushButton("Copy Steps From…")
        self._copy_steps_btn.clicked.connect(self._copy_steps_from_source)
        scope_row.addWidget(self._copy_steps_btn)
        self._reset_cond_steps_btn = QtWidgets.QPushButton("Use Shared Default Steps")
        self._reset_cond_steps_btn.clicked.connect(self._reset_condition_steps)
        scope_row.addWidget(self._reset_cond_steps_btn)
        right_layout.addLayout(scope_row)

        timeline_scroll = QtWidgets.QScrollArea()
        timeline_scroll.setWidgetResizable(True)
        timeline_scroll.setFixedHeight(156)
        self._timeline = TimelineWidget()
        self._timeline.step_selected.connect(self._select_step_index)
        timeline_scroll.setWidget(self._timeline)
        right_layout.addWidget(timeline_scroll)

        # Steps + step editor split
        step_row = QtWidgets.QHBoxLayout()
        step_row.setSpacing(8)

        step_list_box = QtWidgets.QGroupBox("Trial Steps")
        sl_layout = QtWidgets.QVBoxLayout(step_list_box)
        self._step_list = QtWidgets.QListWidget()
        self._step_list.setDragDropMode(QtWidgets.QAbstractItemView.InternalMove)
        self._step_list.currentRowChanged.connect(self._on_step_row_changed)
        self._step_list.model().rowsMoved.connect(self._on_steps_reordered)
        sl_layout.addWidget(self._step_list, 1)

        add_row = QtWidgets.QHBoxLayout()
        self._add_kind_combo = QtWidgets.QComboBox()
        for kind in STEP_KINDS:
            self._add_kind_combo.addItem(kind)
        self._add_step_btn = QtWidgets.QPushButton("Add Step")
        self._add_step_btn.clicked.connect(self._add_step)
        add_row.addWidget(self._add_kind_combo, 1)
        add_row.addWidget(self._add_step_btn)
        sl_layout.addLayout(add_row)

        move_row = QtWidgets.QHBoxLayout()
        self._dup_step_btn = QtWidgets.QPushButton("Duplicate")
        self._up_step_btn = QtWidgets.QPushButton("Up")
        self._down_step_btn = QtWidgets.QPushButton("Down")
        self._rm_step_btn = QtWidgets.QPushButton("Remove")
        self._dup_step_btn.clicked.connect(self._duplicate_step)
        self._up_step_btn.clicked.connect(lambda: self._move_step(-1))
        self._down_step_btn.clicked.connect(lambda: self._move_step(1))
        self._rm_step_btn.clicked.connect(self._remove_step)
        for btn in (self._dup_step_btn, self._up_step_btn, self._down_step_btn, self._rm_step_btn):
            move_row.addWidget(btn)
        sl_layout.addLayout(move_row)
        step_row.addWidget(step_list_box, 1)

        # Step property editor
        self._step_box = QtWidgets.QGroupBox("Selected Step")
        self._step_form = QtWidgets.QFormLayout(self._step_box)
        self._step_form.setFieldGrowthPolicy(QtWidgets.QFormLayout.ExpandingFieldsGrow)

        self._step_name_edit = QtWidgets.QLineEdit()
        self._step_kind_combo = QtWidgets.QComboBox()
        for kind in STEP_KINDS:
            self._step_kind_combo.addItem(kind)
        self._step_output_combo = QtWidgets.QComboBox()
        for ch in ALL_TASK_OUTPUT_CHANNELS:
            if ch != "DO3":
                self._step_output_combo.addItem(ch, ch)
        self._step_sensor_combo = QtWidgets.QComboBox()
        for sensor in ANALOG_SENSOR_PORTS:
            self._step_sensor_combo.addItem(sensor, sensor)
        self._step_port_limit_label = QtWidgets.QLabel("")
        self._step_port_limit_label.setWordWrap(True)
        self._step_port_limit_label.setStyleSheet(
            "color: #334155; background: #f1f5f9; border: 1px solid #cbd5e1; "
            "border-radius: 4px; padding: 4px 6px; font-size: 11px;"
        )
        self._step_voltage_spin = QtWidgets.QDoubleSpinBox()
        self._step_voltage_spin.setRange(LED_MIN_VOLTAGE_V, LED_MAX_VOLTAGE_V)
        self._step_voltage_spin.setSingleStep(0.05)
        self._step_voltage_spin.setDecimals(2)
        self._step_voltage_spin.setValue(5.0)
        self._step_voltage_spin.setSuffix(f" V ({led_voltage_to_current_ma(5.0)} mA @ 50 Ω)")
        self._step_voltage_spin.setToolTip(
            "Target laser/LED modulation voltage across a 50 Ω shunt resistor between A (+) and K (-): "
            "0.10–5.00 V (2–100 mA DAC current)."
        )
        self._step_delay_spin = QtWidgets.QDoubleSpinBox()
        self._step_delay_spin.setRange(0.0, 3_600_000.0)
        self._step_delay_spin.setDecimals(1)
        self._step_delay_spin.setSuffix(" ms")
        self._step_delay_spin.setToolTip("Delay before starting the pulse or train.")
        self._step_freq_spin = QtWidgets.QDoubleSpinBox()
        self._step_freq_spin.setRange(0.01, 250.0)
        self._step_freq_spin.setDecimals(2)
        self._step_freq_spin.setSingleStep(1.0)
        self._step_freq_spin.setSuffix(" Hz")
        self._step_freq_spin.setToolTip("Pulse repetition frequency (updates Pulse period).")
        self._step_duty_spin = QtWidgets.QDoubleSpinBox()
        self._step_duty_spin.setRange(0.1, 99.9)
        self._step_duty_spin.setDecimals(1)
        self._step_duty_spin.setSingleStep(5.0)
        self._step_duty_spin.setSuffix(" %")
        self._step_duty_spin.setToolTip("Pulse HIGH percentage per period (updates Duration / width).")
        self._step_duration_spin = QtWidgets.QDoubleSpinBox()
        self._step_duration_spin.setRange(0.0, 3_600_000.0)
        self._step_duration_spin.setDecimals(1)
        self._step_duration_spin.setSuffix(" ms")
        self._step_random_check = QtWidgets.QCheckBox("Randomize uniform range")
        self._step_max_spin = QtWidgets.QDoubleSpinBox()
        self._step_max_spin.setRange(0.0, 3_600_000.0)
        self._step_max_spin.setDecimals(1)
        self._step_max_spin.setSuffix(" ms")
        self._step_prolong_check = QtWidgets.QCheckBox("Extend wait if mouse licks (ITI / early-lick penalty)")
        self._step_prolong_min_spin = QtWidgets.QDoubleSpinBox()
        self._step_prolong_min_spin.setRange(0.0, 3_600_000.0)
        self._step_prolong_min_spin.setDecimals(1)
        self._step_prolong_min_spin.setSuffix(" ms")
        self._step_prolong_max_spin = QtWidgets.QDoubleSpinBox()
        self._step_prolong_max_spin.setRange(0.0, 3_600_000.0)
        self._step_prolong_max_spin.setDecimals(1)
        self._step_prolong_max_spin.setSuffix(" ms")
        self._step_prolong_win_spin = QtWidgets.QDoubleSpinBox()
        self._step_prolong_win_spin.setRange(0.0, 3_600_000.0)
        self._step_prolong_win_spin.setDecimals(1)
        self._step_prolong_win_spin.setSuffix(" ms")
        self._step_sound_slot_spin = QtWidgets.QSpinBox()
        self._step_sound_slot_spin.setRange(0, 31)
        self._step_sound_id_edit = QtWidgets.QLineEdit()
        self._step_pulse_count_spin = QtWidgets.QSpinBox()
        self._step_pulse_count_spin.setRange(1, 100000)
        self._step_interval_spin = QtWidgets.QDoubleSpinBox()
        self._step_interval_spin.setRange(1.0, 3_600_000.0)
        self._step_interval_spin.setDecimals(1)
        self._step_interval_spin.setSuffix(" ms")
        self._step_true_combo = QtWidgets.QComboBox()
        self._step_false_combo = QtWidgets.QComboBox()
        self._step_repeat_target_combo = QtWidgets.QComboBox()
        self._step_repeat_count_spin = QtWidgets.QSpinBox()
        self._step_repeat_count_spin.setRange(2, 10000)

        self._step_form.addRow("Step name", self._step_name_edit)
        self._step_form.addRow("Kind", self._step_kind_combo)
        self._step_form.addRow("Channel", self._step_output_combo)
        self._step_form.addRow("Sensor", self._step_sensor_combo)
        self._step_form.addRow("Port limits", self._step_port_limit_label)
        self._step_form.addRow("Laser voltage (50 Ω)", self._step_voltage_spin)
        self._step_form.addRow("Onset delay", self._step_delay_spin)
        self._step_form.addRow("Frequency", self._step_freq_spin)
        self._step_form.addRow("Duty cycle", self._step_duty_spin)
        self._step_form.addRow("Duration / width", self._step_duration_spin)
        self._step_form.addRow(self._step_random_check)
        self._step_form.addRow("Maximum duration", self._step_max_spin)
        self._step_form.addRow(self._step_prolong_check)
        self._step_form.addRow("Extension min", self._step_prolong_min_spin)
        self._step_form.addRow("Extension max", self._step_prolong_max_spin)
        self._step_form.addRow("Cutoff window (0 = all)", self._step_prolong_win_spin)
        self._step_form.addRow("Sound slot (0-31)", self._step_sound_slot_spin)
        self._step_form.addRow("Sound label", self._step_sound_id_edit)
        self._step_form.addRow("Pulse count", self._step_pulse_count_spin)
        self._step_form.addRow("Pulse period", self._step_interval_spin)
        self._step_form.addRow("Hit target step", self._step_true_combo)
        self._step_form.addRow("Miss target step", self._step_false_combo)
        self._step_form.addRow("Repeat start step", self._step_repeat_target_combo)
        self._step_form.addRow("Repeat count", self._step_repeat_count_spin)
        step_row.addWidget(self._step_box, 1)
        right_layout.addLayout(step_row, 1)

        self._step_name_edit.editingFinished.connect(self._commit_step_fields)
        self._step_sound_id_edit.editingFinished.connect(self._commit_step_fields)
        for combo in (
            self._step_kind_combo,
            self._step_output_combo,
            self._step_sensor_combo,
            self._step_true_combo,
            self._step_false_combo,
            self._step_repeat_target_combo,
        ):
            combo.currentIndexChanged.connect(self._commit_step_fields)
        for spin in (
            self._step_voltage_spin,
            self._step_delay_spin,
            self._step_duration_spin,
            self._step_max_spin,
            self._step_prolong_min_spin,
            self._step_prolong_max_spin,
            self._step_prolong_win_spin,
            self._step_sound_slot_spin,
            self._step_pulse_count_spin,
            self._step_interval_spin,
            self._step_repeat_count_spin,
        ):
            spin.valueChanged.connect(self._commit_step_fields)
        self._step_freq_spin.valueChanged.connect(self._on_step_freq_or_duty_changed)
        self._step_duty_spin.valueChanged.connect(self._on_step_freq_or_duty_changed)
        self._step_voltage_spin.valueChanged.connect(self._update_step_voltage_suffix)
        self._step_random_check.toggled.connect(self._commit_step_fields)
        self._step_prolong_check.toggled.connect(self._commit_step_fields)

        # Trial types / conditions box
        types_box = QtWidgets.QGroupBox("Trial Types && Parameter Overrides")
        types_layout = QtWidgets.QHBoxLayout(types_box)

        tt_left = QtWidgets.QVBoxLayout()
        self._type_list = QtWidgets.QListWidget()
        self._type_list.setMaximumHeight(110)
        self._type_list.currentRowChanged.connect(self._on_type_selected)
        tt_left.addWidget(self._type_list)
        tt_btns = QtWidgets.QHBoxLayout()
        self._add_type_btn = QtWidgets.QPushButton("Add Condition")
        self._rm_type_btn = QtWidgets.QPushButton("Remove")
        self._edit_cond_steps_btn = QtWidgets.QPushButton("Edit Steps…")
        self._add_type_btn.clicked.connect(self._add_trial_type)
        self._rm_type_btn.clicked.connect(self._remove_trial_type)
        self._edit_cond_steps_btn.clicked.connect(self._edit_selected_condition_steps)
        tt_btns.addWidget(self._add_type_btn)
        tt_btns.addWidget(self._rm_type_btn)
        tt_btns.addWidget(self._edit_cond_steps_btn)
        tt_left.addLayout(tt_btns)
        types_layout.addLayout(tt_left, 1)

        tt_right = QtWidgets.QVBoxLayout()
        tt_meta = QtWidgets.QHBoxLayout()
        self._type_name_edit = QtWidgets.QLineEdit()
        self._type_name_edit.setPlaceholderText("Condition name")
        self._type_weight_spin = QtWidgets.QDoubleSpinBox()
        self._type_weight_spin.setRange(0.01, 1000.0)
        self._type_weight_spin.setDecimals(2)
        self._type_weight_spin.setValue(1.0)
        self._type_role_combo = QtWidgets.QComboBox()
        for role_key in TRIAL_ROLES:
            self._type_role_combo.addItem(TRIAL_ROLE_LABELS[role_key], role_key)
        tt_meta.addWidget(QtWidgets.QLabel("Name:"))
        tt_meta.addWidget(self._type_name_edit, 1)
        tt_meta.addWidget(QtWidgets.QLabel("Weight:"))
        tt_meta.addWidget(self._type_weight_spin)
        tt_meta.addWidget(QtWidgets.QLabel("Role:"))
        tt_meta.addWidget(self._type_role_combo)
        tt_right.addLayout(tt_meta)

        self._type_name_edit.editingFinished.connect(self._commit_trial_type_fields)
        self._type_weight_spin.valueChanged.connect(self._commit_trial_type_fields)
        self._type_role_combo.currentIndexChanged.connect(self._commit_trial_type_fields)

        self._overrides_table = QtWidgets.QTableWidget(0, 3)
        self._overrides_table.setHorizontalHeaderLabels(["Step", "Parameter", "Value"])
        self._overrides_table.horizontalHeader().setStretchLastSection(True)
        self._overrides_table.setMaximumHeight(90)
        self._overrides_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        tt_right.addWidget(self._overrides_table)

        ov_add_row = QtWidgets.QHBoxLayout()
        self._ov_step_combo = QtWidgets.QComboBox()
        self._ov_param_combo = QtWidgets.QComboBox()
        for param in OVERRIDE_PARAMETERS:
            self._ov_param_combo.addItem(param)
        self._ov_value_edit = QtWidgets.QLineEdit()
        self._ov_value_edit.setPlaceholderText("Override value")
        self._ov_set_btn = QtWidgets.QPushButton("Set Override")
        self._ov_clear_btn = QtWidgets.QPushButton("Remove Selected")
        self._ov_set_btn.clicked.connect(self._set_override)
        self._ov_clear_btn.clicked.connect(self._remove_selected_override)
        ov_add_row.addWidget(self._ov_step_combo, 1)
        ov_add_row.addWidget(self._ov_param_combo)
        ov_add_row.addWidget(self._ov_value_edit, 1)
        ov_add_row.addWidget(self._ov_set_btn)
        ov_add_row.addWidget(self._ov_clear_btn)
        tt_right.addLayout(ov_add_row)
        types_layout.addLayout(tt_right, 2)
        right_layout.addWidget(types_box)

        splitter.addWidget(right_panel)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([330, 880])

        # Tab 0: Device-first Step 1 ("1. Hardware, Devices & Port Setup")
        map_scroll = QtWidgets.QScrollArea()
        map_scroll.setWidgetResizable(True)
        map_page = QtWidgets.QWidget()
        map_layout = QtWidgets.QVBoxLayout(map_page)
        map_layout.setContentsMargins(8, 8, 8, 8)
        map_layout.setSpacing(10)

        self._build_boards_box(map_layout)
        self._build_cameras_box(map_layout)
        self._build_port_map_box(map_layout)
        self._build_port_reference_box(map_layout)

        map_scroll.setWidget(map_page)
        self._main_tabs.addTab(map_scroll, "1. Hardware, Devices && Port Setup")
        self._main_tabs.addTab(scroll, "2. Design Experiment Protocol")

        # Validation + bottom actions
        self._validation_label = QtWidgets.QLabel("")
        self._validation_label.setWordWrap(True)
        outer.addWidget(self._validation_label)

        footer = QtWidgets.QHBoxLayout()
        self._validate_btn = QtWidgets.QPushButton("Validate Task")
        self._validate_btn.clicked.connect(self._show_validation_summary)
        self._save_only_btn = QtWidgets.QPushButton("Save to TwoCamera Programs")
        self._save_only_btn.clicked.connect(self._save_to_programs)
        self._save_use_btn = QtWidgets.QPushButton("Save && Use in Recorder →")
        self._save_use_btn.setDefault(True)
        self._save_use_btn.clicked.connect(self._save_and_use)
        self._close_btn = QtWidgets.QPushButton("Close")
        self._close_btn.clicked.connect(self._close_dialog)

        footer.addWidget(self._validate_btn)
        footer.addStretch(1)
        footer.addWidget(self._close_btn)
        footer.addWidget(self._save_only_btn)
        footer.addWidget(self._save_use_btn)
        outer.addLayout(footer)

    def _build_boards_box(self, parent_layout: QtWidgets.QVBoxLayout) -> None:
        assign_box = QtWidgets.QGroupBox(
            "Assigned Harp Boards && Sound Card (Primary B1, Optional Secondary B2, Sound Card)"
        )
        assign_v = QtWidgets.QVBoxLayout(assign_box)
        assign_v.setSpacing(6)

        assign_row = QtWidgets.QHBoxLayout()
        self._behavior_port_edit = QtWidgets.QLineEdit(self._base_settings.behavior_port)
        self._behavior_port_edit.setMaximumWidth(100)
        self._secondary_enabled_check = QtWidgets.QCheckBox("Secondary Behavior (B2):")
        self._secondary_enabled_check.setChecked(bool(self._base_settings.secondary_behavior_port))
        self._secondary_port_edit = QtWidgets.QLineEdit(self._base_settings.secondary_behavior_port)
        self._secondary_port_edit.setMaximumWidth(100)
        self._secondary_port_edit.setPlaceholderText("COMx")
        self._secondary_port_edit.setEnabled(self._secondary_enabled_check.isChecked())
        self._sound_port_edit = QtWidgets.QLineEdit(self._base_settings.sound_port)
        self._sound_port_edit.setMaximumWidth(100)
        self._scan_boards_btn = QtWidgets.QPushButton("Scan Connected Harp Boards")
        self._scan_boards_btn.clicked.connect(lambda: self.scan_harp_boards())

        assign_row.addWidget(QtWidgets.QLabel("Primary Behavior (B1):"))
        assign_row.addWidget(self._behavior_port_edit)
        assign_row.addSpacing(8)
        assign_row.addWidget(self._secondary_enabled_check)
        assign_row.addWidget(self._secondary_port_edit)
        assign_row.addSpacing(8)
        assign_row.addWidget(QtWidgets.QLabel("Sound Card:"))
        assign_row.addWidget(self._sound_port_edit)
        assign_row.addStretch(1)
        assign_row.addWidget(self._scan_boards_btn)
        assign_v.addLayout(assign_row)

        self._com_warning_label = QtWidgets.QLabel("")
        self._com_warning_label.setWordWrap(True)
        self._com_warning_label.setStyleSheet("color: #b91c1c; font-weight: bold;")
        self._com_warning_label.setVisible(False)
        assign_v.addWidget(self._com_warning_label)

        self._scan_status_label = QtWidgets.QLabel(
            "Click 'Scan Connected Harp Boards' to probe COM ports (WHO_AM_I, firmware, serial)."
        )
        self._scan_status_label.setWordWrap(True)
        assign_v.addWidget(self._scan_status_label)

        self._boards_table = QtWidgets.QTableWidget(0, 7)
        self._boards_table.setHorizontalHeaderLabels(
            ["COM Port", "Status", "WHO_AM_I", "Board Type", "Firmware", "Serial / USB", "Notes"]
        )
        self._boards_table.horizontalHeader().setStretchLastSection(True)
        self._boards_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self._boards_table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self._boards_table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self._boards_table.verticalHeader().setVisible(False)
        self._boards_table.setMinimumHeight(76)
        self._boards_table.setMaximumHeight(112)
        assign_v.addWidget(self._boards_table)

        assign_btns = QtWidgets.QHBoxLayout()
        self._assign_primary_btn = QtWidgets.QPushButton("Use Selected as Primary (B1)")
        self._assign_secondary_btn = QtWidgets.QPushButton("Use Selected as Secondary (B2)")
        self._assign_sound_btn = QtWidgets.QPushButton("Use Selected as Sound Card")
        self._assign_primary_btn.clicked.connect(lambda: self._assign_selected_board_port("primary"))
        self._assign_secondary_btn.clicked.connect(lambda: self._assign_selected_board_port("secondary"))
        self._assign_sound_btn.clicked.connect(lambda: self._assign_selected_board_port("sound"))
        assign_btns.addWidget(self._assign_primary_btn)
        assign_btns.addWidget(self._assign_secondary_btn)
        assign_btns.addWidget(self._assign_sound_btn)
        assign_btns.addStretch(1)
        assign_v.addLayout(assign_btns)
        parent_layout.addWidget(assign_box)

        self._behavior_port_edit.editingFinished.connect(self._on_com_ports_edited)
        self._sound_port_edit.editingFinished.connect(self._on_com_ports_edited)
        self._secondary_port_edit.editingFinished.connect(self._commit_task_fields)
        self._secondary_enabled_check.toggled.connect(self._on_secondary_board_toggled)

    def _build_cameras_box(self, parent_layout: QtWidgets.QVBoxLayout) -> None:
        cam_box = QtWidgets.QGroupBox(
            "Cameras, Frame Trigger Routing (Native DO0 / DO1 on B1 or B2) && Record vs. Preview Mode"
        )
        cam_v = QtWidgets.QVBoxLayout(cam_box)
        cam_v.setSpacing(6)

        top_bar = QtWidgets.QHBoxLayout()
        self._cam_mode_all_record_btn = QtWidgets.QPushButton("Record Both Cameras")
        self._cam_mode_all_preview_btn = QtWidgets.QPushButton("Preview-Only Both Cameras")
        self._cam_mode_all_record_btn.clicked.connect(lambda: self._set_all_cameras_mode(True))
        self._cam_mode_all_preview_btn.clicked.connect(lambda: self._set_all_cameras_mode(False))
        self._video_encoder_combo = QtWidgets.QComboBox()
        for key, label in VIDEO_ENCODERS.items():
            self._video_encoder_combo.addItem(label, key)
        enc_idx = self._video_encoder_combo.findData(self._base_settings.video_encoder)
        self._video_encoder_combo.setCurrentIndex(max(0, enc_idx))
        self._video_encoder_combo.currentIndexChanged.connect(lambda _i=0: self._update_camera_ui_state())

        top_bar.addWidget(self._cam_mode_all_record_btn)
        top_bar.addWidget(self._cam_mode_all_preview_btn)
        top_bar.addSpacing(12)
        top_bar.addWidget(QtWidgets.QLabel("Video encoder:"))
        top_bar.addWidget(self._video_encoder_combo)
        top_bar.addStretch(1)
        cam_v.addLayout(top_bar)

        cards_row = QtWidgets.QHBoxLayout()
        cards_row.setSpacing(10)
        cam_by_ch = {cam.channel: cam for cam in self._base_settings.cameras}
        for ch in (0, 1):
            cam = cam_by_ch.get(ch) or CameraSettings(
                channel=ch,
                enabled=False,
                serial="",
                frame_rate_hz=200 if ch == 0 else 60,
                exposure_us=0.0,
                roi=None,
            )
            card = QtWidgets.QGroupBox(f"Camera {ch}")
            form = QtWidgets.QFormLayout(card)
            form.setContentsMargins(8, 8, 8, 8)
            form.setVerticalSpacing(4)

            enabled_cb = QtWidgets.QCheckBox(f"Enable Camera {ch} acquisition")
            enabled_cb.setChecked(cam.enabled)

            mode_combo = QtWidgets.QComboBox()
            mode_combo.addItem("Record video + timestamps CSV", True)
            mode_combo.addItem("Preview only (live view + CameraPulses CSV)", False)
            mode_combo.setCurrentIndex(mode_combo.findData(self._base_settings.camera_saves_video(cam)))

            trig_combo = QtWidgets.QComboBox()
            for trig_port in NATIVE_CAMERA_TRIGGER_PORTS:
                trig_combo.addItem(trig_port, trig_port)
            trig_val = cam.resolved_trigger_port
            trig_idx = trig_combo.findData(trig_val)
            trig_combo.setCurrentIndex(max(0, trig_idx))
            trig_combo.setToolTip(
                "Only native hardware-timestamped DO0/DO1 outputs on Primary (B1) or Secondary (B2) can drive cameras."
            )

            serial_edit = QtWidgets.QLineEdit(cam.serial)
            fps_spin = QtWidgets.QSpinBox()
            fps_spin.setRange(1, 600)
            fps_spin.setSuffix(" Hz")
            fps_spin.setValue(int(cam.frame_rate_hz))

            exp_spin = QtWidgets.QDoubleSpinBox()
            exp_spin.setRange(0.0, 1_000_000.0)
            exp_spin.setDecimals(1)
            exp_spin.setSingleStep(100.0)
            exp_spin.setSuffix(" us")
            exp_spin.setSpecialValueText("Auto (80% period)")
            exp_spin.setValue(float(cam.exposure_us))

            roi_vals = cam.roi or (0, 0, 0, 0)
            roi_w_widget = QtWidgets.QWidget()
            roi_grid = QtWidgets.QHBoxLayout(roi_w_widget)
            roi_grid.setContentsMargins(0, 0, 0, 0)
            roi_grid.setSpacing(4)
            roi_spins = []
            for lbl, rval in zip(("W", "H", "X", "Y"), roi_vals):
                sp = QtWidgets.QSpinBox()
                sp.setRange(0, 10000)
                sp.setMaximumWidth(64)
                sp.setValue(int(rval))
                roi_grid.addWidget(QtWidgets.QLabel(lbl))
                roi_grid.addWidget(sp)
                roi_spins.append(sp)
            roi_tuple = (roi_spins[0], roi_spins[1], roi_spins[2], roi_spins[3])

            pulses_csv = QtWidgets.QLineEdit()
            pulses_csv.setPlaceholderText(DEFAULT_CSV_FILENAMES[f"cam{ch}_pulses"])
            ts_csv = QtWidgets.QLineEdit()
            ts_csv.setPlaceholderText(DEFAULT_CSV_FILENAMES[f"cam{ch}_timestamps"])

            self._cam_enabled[ch] = enabled_cb
            self._cam_mode_combo[ch] = mode_combo
            self._cam_trigger_combo[ch] = trig_combo
            self._cam_serial[ch] = serial_edit
            self._cam_fps[ch] = fps_spin
            self._cam_exp[ch] = exp_spin
            self._cam_roi[ch] = roi_tuple
            self._cam_pulses_csv_edit[ch] = pulses_csv
            self._cam_ts_csv_edit[ch] = ts_csv

            form.addRow(enabled_cb)
            form.addRow("Save mode", mode_combo)
            form.addRow("Trigger pin", trig_combo)
            form.addRow("Serial", serial_edit)
            form.addRow("Trigger FPS", fps_spin)
            form.addRow("Exposure", exp_spin)
            form.addRow("ROI", roi_w_widget)
            form.addRow("Trigger CSV", pulses_csv)
            form.addRow("Video timestamps CSV", ts_csv)

            enabled_cb.toggled.connect(lambda checked, c=ch: self._on_camera_enabled_toggled(c, checked))
            mode_combo.currentIndexChanged.connect(lambda _i=0, c=ch: self._on_camera_mode_or_settings_changed())
            trig_combo.currentIndexChanged.connect(lambda _i=0, c=ch: self._on_camera_trigger_changed(c))
            fps_spin.valueChanged.connect(lambda _v=0: self._on_camera_mode_or_settings_changed())
            serial_edit.editingFinished.connect(self._on_camera_mode_or_settings_changed)
            pulses_csv.editingFinished.connect(self._commit_device_and_csv_fields)
            ts_csv.editingFinished.connect(self._commit_device_and_csv_fields)

            cards_row.addWidget(card, 1)
        cam_v.addLayout(cards_row)
        parent_layout.addWidget(cam_box)

    def _populate_port_grid(
        self,
        groups: tuple[tuple[str, tuple[str, ...]], ...],
        card_store: dict[str, QtWidgets.QPushButton],
        spec_by_port: dict[str, dict[str, str]],
    ) -> QtWidgets.QWidget:
        container = QtWidgets.QWidget()
        board_grid = QtWidgets.QGridLayout(container)
        board_grid.setContentsMargins(6, 6, 6, 6)
        board_grid.setSpacing(8)
        board_grid.setColumnStretch(0, 1)
        board_grid.setColumnStretch(1, 1)
        for idx, (section_title, port_keys) in enumerate(groups):
            sec_box = QtWidgets.QGroupBox(section_title.replace("&", "&&"))
            sec_layout = QtWidgets.QHBoxLayout(sec_box)
            sec_layout.setContentsMargins(8, 8, 8, 8)
            sec_layout.setSpacing(8)
            for port_key in port_keys:
                _, base = port_key.split(":", 1) if ":" in port_key else ("", port_key)
                spec = spec_by_port.get(base, {})
                btn = _PortCardButton(port_key)
                btn.setCheckable(True)
                btn.setCursor(QtCore.Qt.PointingHandCursor)
                btn.setProperty("port_key", port_key)
                btn.setToolTip(
                    f"{spec.get('hardware_signal', '')} ({spec.get('register_or_mask', '')})\n"
                    f"Electrical: {spec.get('electrical_spec', '')}\n"
                    f"Limits: {spec.get('safety_warning', '')}"
                )
                btn.clicked.connect(
                    lambda checked=False, pk=port_key: self._toggle_port_registered(pk, checked)
                )
                card_store[port_key] = btn
                sec_layout.addWidget(btn, 1)
            row = idx // 2
            col = idx % 2
            board_grid.addWidget(sec_box, row, col)
        return container

    def _build_port_map_box(self, parent_layout: QtWidgets.QVBoxLayout) -> None:
        visual_box = QtWidgets.QGroupBox(
            "Step 1: Visual Harp Boards && Sound Card Port Map (Click Cards to Register && Configure Device / CSV)"
        )
        visual_layout = QtWidgets.QVBoxLayout(visual_box)
        visual_layout.setSpacing(8)

        self._reg_summary_label = QtWidgets.QLabel("")
        self._reg_summary_label.setWordWrap(True)
        self._reg_summary_label.setStyleSheet("font-weight: 600; color: #0f172a;")
        visual_layout.addWidget(self._reg_summary_label)

        reg_hdr = QtWidgets.QHBoxLayout()
        reg_hdr.setSpacing(6)
        self._reg_all_btn = QtWidgets.QPushButton("Register All Ports")
        self._reg_all_btn.clicked.connect(self._register_all_ports)
        self._reg_used_btn = QtWidgets.QPushButton("Register Only Used by Task")
        self._reg_used_btn.clicked.connect(self._register_only_used_ports)
        self._go_step2_btn = QtWidgets.QPushButton("Next: Design Experiment Protocol →")
        self._go_step2_btn.setStyleSheet(
            "QPushButton { background: #0284c7; color: white; font-weight: bold; "
            "padding: 6px 14px; border-radius: 4px; }"
            "QPushButton:hover { background: #0369a1; }"
        )
        self._go_step2_btn.clicked.connect(lambda: self._main_tabs.setCurrentIndex(1))
        reg_hdr.addWidget(self._reg_all_btn)
        reg_hdr.addWidget(self._reg_used_btn)
        reg_hdr.addStretch(1)
        reg_hdr.addWidget(self._go_step2_btn)
        visual_layout.addLayout(reg_hdr)

        spec_by_port = {entry["port"]: entry for entry in HARP_PORT_SPECIFICATIONS}
        self._port_cards.clear()
        self._secondary_port_cards.clear()

        self._board_map_tabs = QtWidgets.QTabWidget()
        primary_grid = self._populate_port_grid(PORT_SECTION_GROUPS, self._port_cards, spec_by_port)
        self._board_map_tabs.addTab(primary_grid, "Primary Behavior (B1) && Sound Card")

        self._secondary_tab_widget = QtWidgets.QWidget()
        sec_tab_layout = QtWidgets.QVBoxLayout(self._secondary_tab_widget)
        sec_tab_layout.setContentsMargins(4, 4, 4, 4)
        self._secondary_tab_note = QtWidgets.QLabel(
            "Enable 'Secondary Behavior (B2)' in Assigned Harp Boards above to configure secondary outputs, triggers, and B2:ADC0."
        )
        self._secondary_tab_note.setWordWrap(True)
        self._secondary_tab_note.setStyleSheet("color: #b45309; font-weight: 600; padding: 4px;")
        sec_tab_layout.addWidget(self._secondary_tab_note)
        self._secondary_grid_widget = self._populate_port_grid(
            SECONDARY_PORT_SECTION_GROUPS,
            self._secondary_port_cards,
            spec_by_port,
        )
        sec_tab_layout.addWidget(self._secondary_grid_widget)
        self._board_map_tabs.addTab(self._secondary_tab_widget, "Secondary Behavior (B2)")
        visual_layout.addWidget(self._board_map_tabs)

        # Assigned Device & CSV Editor Strip
        dev_frame = QtWidgets.QFrame()
        dev_frame.setFrameShape(QtWidgets.QFrame.StyledPanel)
        dev_frame.setStyleSheet(
            "QFrame { background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 6px; }"
        )
        dev_v = QtWidgets.QVBoxLayout(dev_frame)
        dev_v.setContentsMargins(10, 8, 10, 8)
        dev_v.setSpacing(6)

        row1 = QtWidgets.QHBoxLayout()
        self._device_port_combo = QtWidgets.QComboBox()
        for pk in ALL_BOARD_PORTS:
            self._device_port_combo.addItem(pk, pk)
        self._port_device_edit = QtWidgets.QLineEdit()
        self._port_device_edit.setPlaceholderText("e.g., 473 nm Laser, Sucrose Pump, Whisker Puff")
        self._port_csv_edit = QtWidgets.QLineEdit()
        self._port_csv_edit.setPlaceholderText("Default CSV filename")
        self._reset_csvs_btn = QtWidgets.QPushButton("Reset CSV Names")
        self._reset_csvs_btn.clicked.connect(self._reset_csv_filenames)

        row1.addWidget(QtWidgets.QLabel("Configure Port:"))
        row1.addWidget(self._device_port_combo)
        row1.addSpacing(8)
        row1.addWidget(QtWidgets.QLabel("Assigned Device:"))
        row1.addWidget(self._port_device_edit, 1)
        row1.addSpacing(8)
        row1.addWidget(QtWidgets.QLabel("Output CSV:"))
        row1.addWidget(self._port_csv_edit, 1)
        row1.addWidget(self._reset_csvs_btn)
        dev_v.addLayout(row1)

        self._port_cap_label = QtWidgets.QLabel("")
        self._port_cap_label.setWordWrap(True)
        self._port_cap_label.setStyleSheet("border: none; color: #334155; font-size: 11px;")
        dev_v.addWidget(self._port_cap_label)

        row2 = QtWidgets.QHBoxLayout()
        self._trials_csv_edit = QtWidgets.QLineEdit()
        self._trials_csv_edit.setPlaceholderText(DEFAULT_CSV_FILENAMES["trials"])
        self._events_csv_edit = QtWidgets.QLineEdit()
        self._events_csv_edit.setPlaceholderText(DEFAULT_CSV_FILENAMES["task_events"])
        self._states_csv_edit = QtWidgets.QLineEdit()
        self._states_csv_edit.setPlaceholderText(DEFAULT_CSV_FILENAMES["state_transitions"])
        row2.addWidget(QtWidgets.QLabel("Task Log CSVs — Trials:"))
        row2.addWidget(self._trials_csv_edit, 1)
        row2.addWidget(QtWidgets.QLabel("Events:"))
        row2.addWidget(self._events_csv_edit, 1)
        row2.addWidget(QtWidgets.QLabel("States:"))
        row2.addWidget(self._states_csv_edit, 1)
        dev_v.addLayout(row2)

        self._csv_warning_label = QtWidgets.QLabel("")
        self._csv_warning_label.setWordWrap(True)
        self._csv_warning_label.setStyleSheet("border: none; color: #b91c1c; font-weight: bold;")
        self._csv_warning_label.setVisible(False)
        dev_v.addWidget(self._csv_warning_label)
        visual_layout.addWidget(dev_frame)

        self._device_port_combo.currentIndexChanged.connect(self._on_selected_device_port_changed)
        self._port_device_edit.editingFinished.connect(self._commit_device_and_csv_fields)
        self._port_csv_edit.editingFinished.connect(self._commit_device_and_csv_fields)
        self._trials_csv_edit.editingFinished.connect(self._commit_device_and_csv_fields)
        self._events_csv_edit.editingFinished.connect(self._commit_device_and_csv_fields)
        self._states_csv_edit.editingFinished.connect(self._commit_device_and_csv_fields)

        parent_layout.addWidget(visual_box)

    def _build_port_reference_box(self, parent_layout: QtWidgets.QVBoxLayout) -> None:
        port_box = QtWidgets.QGroupBox("Harp Behavior Board Port && Pin Function Map (Limits, Devices && CSVs)")
        port_layout = QtWidgets.QVBoxLayout(port_box)
        self._port_map_table = QtWidgets.QTableWidget(0, 8)
        self._port_map_table.setHorizontalHeaderLabels(
            [
                "Port / Pin",
                "Dir",
                "Hardware Signal",
                "Harp Register / Mask",
                "Standard Experiment Function",
                "Assigned Board",
                "Current Task Usage & Status",
                "Assigned Device & Output CSV",
            ]
        )
        self._port_map_table.horizontalHeader().setStretchLastSection(True)
        self._port_map_table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self._port_map_table.verticalHeader().setVisible(False)
        self._port_map_table.setWordWrap(True)
        self._port_map_table.setMinimumHeight(300)
        for col, width in ((0, 82), (1, 46), (2, 165), (3, 155), (4, 210), (5, 145), (6, 230)):
            self._port_map_table.setColumnWidth(col, width)
        port_layout.addWidget(self._port_map_table, 1)
        parent_layout.addWidget(port_box, 1)

    def _push_undo(self) -> None:
        self._undo_stack.append(self.current_task())
        if len(self._undo_stack) > 50:
            self._undo_stack.pop(0)
        self._redo_stack.clear()
        self._update_undo_redo_buttons()

    def _update_undo_redo_buttons(self) -> None:
        self._undo_btn.setEnabled(bool(self._undo_stack))
        self._redo_btn.setEnabled(bool(self._redo_stack))

    def undo(self) -> None:
        if not self._undo_stack:
            return
        self._redo_stack.append(self.current_task())
        restored = self._undo_stack.pop()
        self._tasks[self._selected_task_id] = restored
        self._load_active_into_ui()

    def redo(self) -> None:
        if not self._redo_stack:
            return
        self._undo_stack.append(self.current_task())
        restored = self._redo_stack.pop()
        self._tasks[self._selected_task_id] = restored
        self._load_active_into_ui()

    def _apply_task(self, updated: CustomTaskDefinition, *, record_undo: bool = True) -> None:
        if record_undo and updated != self.current_task():
            self._push_undo()
        self._tasks[updated.id] = updated
        if updated.id != self._selected_task_id:
            self._tasks.pop(self._selected_task_id, None)
            self._selected_task_id = updated.id
        self._load_active_into_ui()

    def _refresh_task_combo(self) -> None:
        self._task_combo.blockSignals(True)
        self._task_combo.clear()
        for tid, task in self._tasks.items():
            self._task_combo.addItem(f"{task.name} ({tid})", tid)
        idx = self._task_combo.findData(self._selected_task_id)
        if idx >= 0:
            self._task_combo.setCurrentIndex(idx)
        self._task_combo.blockSignals(False)
        self._del_btn.setEnabled(len(self._tasks) > 0)

    def _active_condition_index(self, task: CustomTaskDefinition | None = None) -> int | None:
        task = task or self.current_task()
        if self._editing_scope.startswith("cond:"):
            try:
                idx = int(self._editing_scope.split(":", 1)[1])
            except ValueError:
                return None
            if 0 <= idx < len(task.trial_types):
                return idx
        return None

    def _active_steps(self, task: CustomTaskDefinition | None = None) -> tuple[TaskStep, ...]:
        task = task or self.current_task()
        cond_idx = self._active_condition_index(task)
        if cond_idx is not None:
            tt = task.trial_types[cond_idx]
            if tt.steps:
                return tt.steps
        return task.steps

    def _replace_active_steps(
        self,
        steps: tuple[TaskStep, ...],
        *,
        extra_types: tuple[TaskTrialType, ...] | None = None,
    ) -> CustomTaskDefinition:
        task = self.current_task()
        cond_idx = self._active_condition_index(task)
        if cond_idx is not None:
            items = list(task.trial_types)
            items[cond_idx] = dataclasses.replace(items[cond_idx], steps=steps)
            return dataclasses.replace(task, trial_types=tuple(items))
        return dataclasses.replace(
            task,
            steps=steps,
            trial_types=extra_types if extra_types is not None else task.trial_types,
        )

    @staticmethod
    def _clone_steps_with_new_ids(steps: tuple[TaskStep, ...]) -> tuple[TaskStep, ...]:
        id_map = {step.id: f"step_{uuid.uuid4().hex[:8]}" for step in steps}
        cloned = []
        for step in steps:
            cloned.append(
                dataclasses.replace(
                    step,
                    id=id_map[step.id],
                    true_target=id_map.get(step.true_target, step.true_target),
                    false_target=id_map.get(step.false_target, step.false_target),
                    repeat_target=id_map.get(step.repeat_target, step.repeat_target),
                )
            )
        return tuple(cloned)

    def _load_active_into_ui(self) -> None:
        self._syncing = True
        try:
            self._refresh_task_combo()
            task = self.current_task()
            self._name_edit.setText(task.name)
            self._id_label.setText(task.program_key)
            self._trials_spin.setValue(task.trials)
            self._seed_spin.setValue(task.seed)
            self._random_seed_check.setChecked(task.randomize_seed)
            self._seed_spin.setEnabled(not task.randomize_seed)
            self._initial_delay_spin.setValue(task.initial_delay_s)
            self._post_trial_spin.setValue(task.post_trial_s)
            order_idx = self._trial_order_combo.findText(task.trial_order)
            if order_idx >= 0:
                self._trial_order_combo.setCurrentIndex(order_idx)

            registered = set(task.registered_ports or ())
            sec_enabled = bool(
                task.secondary_behavior_enabled
                or bool(task.secondary_behavior_port)
                or any(is_secondary_port(p) for p in registered)
                or any(
                    is_secondary_port(self._cam_trigger_combo[ch].currentData())
                    for ch in (0, 1)
                    if ch in self._cam_enabled and self._cam_enabled[ch].isChecked()
                )
            )
            self._secondary_enabled_check.setChecked(sec_enabled)
            if task.secondary_behavior_port:
                self._secondary_port_edit.setText(task.secondary_behavior_port)
            self._secondary_port_edit.setEnabled(sec_enabled)
            self._secondary_grid_widget.setEnabled(sec_enabled)
            self._secondary_tab_note.setVisible(not sec_enabled)
            self._refresh_camera_trigger_options(sec_enabled)
            for ch in (0, 1):
                if ch in self._cam_trigger_combo:
                    trig = str(
                        task.camera_trigger_ports.get(ch)
                        or self._cam_trigger_combo[ch].currentData()
                        or ("DO0" if ch == 0 else "DO1")
                    )
                    t_idx = self._cam_trigger_combo[ch].findData(trig)
                    if t_idx >= 0:
                        self._cam_trigger_combo[ch].setCurrentIndex(t_idx)
                if ch in self._cam_pulses_csv_edit:
                    self._cam_pulses_csv_edit[ch].setText(task.csv_filenames.get(f"cam{ch}_pulses", ""))
                    self._cam_ts_csv_edit[ch].setText(task.csv_filenames.get(f"cam{ch}_timestamps", ""))
            self._trials_csv_edit.setText(task.csv_filenames.get("trials", ""))
            self._events_csv_edit.setText(task.csv_filenames.get("task_events", ""))
            self._states_csv_edit.setText(task.csv_filenames.get("state_transitions", ""))
            self._refresh_device_csv_editor(task)

            has_do3 = "DO3" in registered
            has_b2 = task.uses_secondary_board
            has_adc0 = bool(registered & set(ANALOG_SENSOR_PORTS))
            has_sound = "Sound Card" in registered

            self._do3_enabled_check.setChecked(True if has_b2 else task.do3_enabled)
            self._do3_enabled_check.setEnabled(has_do3 and not has_b2)
            self._do3_enabled_check.setToolTip(
                "Required for B1 ↔ B2 clock alignment via B2 P2DI."
                if has_b2
                else "Periodic B1 DO3 alignment pulses (B1 DO3 is reserved for alignment)."
            )
            mode_idx = self._do3_mode_combo.findData(DO3_MODE_MARKERS)
            if mode_idx >= 0:
                self._do3_mode_combo.setCurrentIndex(mode_idx)
            self._do3_width_spin.setValue(task.do3_pulse_width_ms)
            self._do3_interval_spin.setValue(task.do3_interval_s)
            self._do3_hardware_pwm_check.setChecked(bool(getattr(task, "do3_hardware_pwm", True)))
            do3_active = (has_do3 and task.do3_enabled) or has_b2
            self._do3_mode_combo.setEnabled(False)
            self._do3_width_spin.setEnabled(do3_active)
            self._do3_interval_spin.setEnabled(do3_active)
            self._do3_hardware_pwm_check.setEnabled(do3_active)

            self._lick_thresh_spin.setValue(task.lick_threshold_v)
            self._lick_debounce_spin.setValue(task.lick_debounce_ms)
            self._lick_thresh_spin.setEnabled(has_adc0)
            self._lick_debounce_spin.setEnabled(has_adc0)
            self._sound_atten_spin.setValue(task.sound_attenuation_db)
            self._sound_atten_spin.setEnabled(has_sound)
            self._one_reward_check.setChecked(task.one_reward_per_trial)
            self._notes_edit.setText(task.notes)

            triggers = self._active_camera_trigger_ports(task)
            allowed_kinds = allowed_step_kinds_for_ports(
                task.registered_ports,
                camera_trigger_ports=triggers,
            )
            prev_add_kind = self._add_kind_combo.currentText()
            self._add_kind_combo.clear()
            for kind in allowed_kinds:
                self._add_kind_combo.addItem(kind)
            if prev_add_kind in allowed_kinds:
                self._add_kind_combo.setCurrentText(prev_add_kind)
            self._add_step_btn.setEnabled(bool(allowed_kinds))

            self._flow_scope_combo.clear()
            self._flow_scope_combo.addItem("Shared Default Steps", "__default__")
            for idx, tt in enumerate(task.trial_types):
                flow_note = "own flow" if tt.steps else "inherits default"
                self._flow_scope_combo.addItem(
                    f"Condition {idx + 1}: {tt.name} ({tt.role}, {flow_note})",
                    f"cond:{idx}",
                )
            scope_idx = self._flow_scope_combo.findData(self._editing_scope)
            if scope_idx < 0:
                if task.trial_types and task.trial_types[0].steps:
                    self._editing_scope = "cond:0"
                else:
                    self._editing_scope = "__default__"
                scope_idx = max(0, self._flow_scope_combo.findData(self._editing_scope))
            self._flow_scope_combo.setCurrentIndex(scope_idx)

            cond_idx = self._active_condition_index(task)
            self._reset_cond_steps_btn.setEnabled(
                cond_idx is not None and bool(task.trial_types[cond_idx].steps)
            )
            self._copy_steps_btn.setEnabled(bool(task.trial_types))

            steps = self._active_steps(task)
            self._step_list.clear()
            for idx, step in enumerate(steps):
                self._step_list.addItem(f"{idx + 1}. {step.name} [{step.kind}]")
            if steps:
                self._selected_step_idx = max(0, min(self._selected_step_idx, len(steps) - 1))
                self._step_list.setCurrentRow(self._selected_step_idx)
            else:
                self._selected_step_idx = -1
            self._timeline.set_steps(steps, self._selected_step_idx, device_labels=task.port_devices)

            self._load_selected_step_fields(task)
            self._load_trial_types(task)
            self._update_camera_ui_state()
            self._update_com_warning(task)
            self._update_validation_banner(task)
            self._refresh_port_map_table()
            self._update_undo_redo_buttons()
        finally:
            self._syncing = False

    def _populate_step_target_combos(self, task: CustomTaskDefinition) -> None:
        steps = self._active_steps(task)
        for combo in (
            self._step_true_combo,
            self._step_false_combo,
            self._step_repeat_target_combo,
        ):
            combo.clear()
            combo.addItem("(none)", "")
        for idx, step in enumerate(steps):
            label = f"{idx + 1}. {step.name} ({step.id})"
            for combo in (
                self._step_true_combo,
                self._step_false_combo,
                self._step_repeat_target_combo,
            ):
                combo.addItem(label, step.id)

    def _apply_step_port_limits(self, kind: str, output: str, sensor: str) -> None:
        blockers = [
            QtCore.QSignalBlocker(w)
            for w in (
                self._step_duration_spin,
                self._step_interval_spin,
                self._step_freq_spin,
                self._step_voltage_spin,
            )
        ]
        try:
            if kind in ("Reward", "TTL pulse", "Optical train"):
                cap = get_port_capability(output)
                is_pwm_pin = output.endswith(("DO0", "DO1", "DO2", "DO3"))
                min_w = 1.0 if (is_pwm_pin or kind != "Optical train") else (2.0 if cap.min_pulse_ms >= 2.0 else float(cap.min_pulse_ms))
                if kind == "Optical train" and not is_pwm_pin:
                    min_w = 2.0
                max_w = float(cap.max_pulse_ms)
                self._step_duration_spin.setRange(min_w, max_w)
                self._step_interval_spin.setRange(min_w + float(cap.min_low_ms), 86_400_000.0)
                self._step_freq_spin.setRange(0.01, float(cap.max_software_hz))
                self._step_voltage_spin.setRange(LED_MIN_VOLTAGE_V, LED_MAX_VOLTAGE_V)
                warn = f" | {cap.safety_warning}" if cap.safety_warning else ""
                timing_tag = (
                    "Hardware PWM burst / MCU width (<=65s)"
                    if (kind == "Optical train" and is_pwm_pin)
                    else "MCU single-pulse width (<=65s int ms)"
                )
                self._step_port_limit_label.setText(
                    f"{output}: {cap.electrical_spec} | {timing_tag} | Width {min_w:g}–{max_w:,.0f} ms{warn}"
                )
            elif kind == "Await response" or (kind == "Wait" and self._step_prolong_check.isChecked()):
                cap = get_port_capability(sensor)
                self._step_duration_spin.setRange(1.0 if kind == "Await response" else 0.0, 3_600_000.0)
                self._step_interval_spin.setRange(1.0, 3_600_000.0)
                self._step_freq_spin.setRange(0.01, 250.0)
                self._step_port_limit_label.setText(
                    f"{sensor}: {cap.electrical_spec} | {cap.safety_warning}"
                )
            else:
                self._step_duration_spin.setRange(0.0, 3_600_000.0)
                self._step_interval_spin.setRange(1.0, 3_600_000.0)
                self._step_freq_spin.setRange(0.01, 250.0)
                self._step_port_limit_label.setText("")
        finally:
            del blockers

    def _load_selected_step_fields(self, task: CustomTaskDefinition) -> None:
        self._populate_step_target_combos(task)
        steps = self._active_steps(task)
        valid = 0 <= self._selected_step_idx < len(steps)
        self._step_box.setEnabled(valid)
        self._dup_step_btn.setEnabled(valid)
        self._rm_step_btn.setEnabled(valid and len(steps) > 1)
        self._up_step_btn.setEnabled(valid and self._selected_step_idx > 0)
        self._down_step_btn.setEnabled(valid and self._selected_step_idx < len(steps) - 1)
        if not valid:
            return

        step = steps[self._selected_step_idx]
        triggers = self._active_camera_trigger_ports(task)
        self._step_name_edit.setText(step.name)
        allowed_kinds = list(
            allowed_step_kinds_for_ports(task.registered_ports, camera_trigger_ports=triggers)
        )
        self._step_kind_combo.clear()
        for kind in allowed_kinds:
            self._step_kind_combo.addItem(kind)
        if step.kind not in allowed_kinds:
            self._step_kind_combo.addItem(step.kind)
        kind_idx = self._step_kind_combo.findText(step.kind)
        if kind_idx >= 0:
            self._step_kind_combo.setCurrentIndex(kind_idx)

        # Populate allowed output channels filtered by step kind, registered ports, and active triggers
        channels = list(
            allowed_channels_for_kind(
                step.kind,
                task.registered_ports,
                camera_trigger_ports=triggers,
            )
        )
        self._step_output_combo.clear()
        for ch in channels:
            self._step_output_combo.addItem(format_port_display(ch, task.port_devices), ch)
        if step.output and step.output not in channels and step.kind in ("Reward", "TTL pulse", "Optical train"):
            self._step_output_combo.addItem(
                format_port_display(step.output, task.port_devices), step.output
            )
        out_idx = self._step_output_combo.findData(step.output)
        self._step_output_combo.setCurrentIndex(out_idx if out_idx >= 0 else 0)

        registered = set(task.registered_ports or ())
        sensors = [s for s in ANALOG_SENSOR_PORTS if s in registered]
        cur_sensor = getattr(step, "sensor", "ADC0") or "ADC0"
        if cur_sensor not in sensors:
            sensors.append(cur_sensor)
        self._step_sensor_combo.clear()
        for s in sensors:
            self._step_sensor_combo.addItem(format_port_display(s, task.port_devices), s)
        s_idx = self._step_sensor_combo.findData(cur_sensor)
        self._step_sensor_combo.setCurrentIndex(s_idx if s_idx >= 0 else 0)

        resolved_out = str(self._step_output_combo.currentData() or step.output)
        self._step_prolong_check.setChecked(step.prolong_on_lick)
        self._apply_step_port_limits(step.kind, resolved_out, cur_sensor)

        b_spins = [
            QtCore.QSignalBlocker(w)
            for w in (
                self._step_voltage_spin,
                self._step_delay_spin,
                self._step_freq_spin,
                self._step_duty_spin,
                self._step_duration_spin,
                self._step_interval_spin,
            )
        ]
        try:
            self._step_voltage_spin.setValue(float(step.voltage_v))
            self._update_step_voltage_suffix(self._step_voltage_spin.value())
            self._step_delay_spin.setValue(float(step.delay_ms))
            self._step_freq_spin.setValue(step.frequency_hz)
            self._step_duty_spin.setValue(step.duty_cycle_pct)
            self._step_duration_spin.setValue(step.duration_ms)
            self._step_interval_spin.setValue(max(1.0, step.interval_ms))
        finally:
            del b_spins

        self._step_random_check.setChecked(step.randomize)
        self._step_max_spin.setValue(step.maximum_ms)
        self._step_prolong_min_spin.setValue(step.prolong_min_ms)
        self._step_prolong_max_spin.setValue(step.prolong_max_ms)
        self._step_prolong_win_spin.setValue(step.prolong_window_ms)
        self._step_sound_slot_spin.setValue(max(0, min(31, step.sound_slot)))
        self._step_sound_id_edit.setText(step.sound_id)
        self._step_pulse_count_spin.setValue(max(1, step.pulse_count))

        for combo, val in (
            (self._step_true_combo, step.true_target),
            (self._step_false_combo, step.false_target),
            (self._step_repeat_target_combo, step.repeat_target),
        ):
            idx = combo.findData(val)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._step_repeat_count_spin.setValue(max(2, step.repeat_count))

        self._set_step_field_visibility(
            step.kind,
            step.randomize,
            step.prolong_on_lick,
            output=resolved_out,
        )
        has_adc0 = bool(registered & set(ANALOG_SENSOR_PORTS))
        self._step_prolong_check.setEnabled(has_adc0)
        self._step_prolong_min_spin.setEnabled(has_adc0)
        self._step_prolong_max_spin.setEnabled(has_adc0)
        self._step_prolong_win_spin.setEnabled(has_adc0)
        self._step_sensor_combo.setEnabled(has_adc0)

    def _update_step_voltage_suffix(self, val: float) -> None:
        self._step_voltage_spin.setSuffix(f" V ({led_voltage_to_current_ma(val)} mA @ 50 Ω)")

    def _on_step_freq_or_duty_changed(self, *_args) -> None:
        if self._syncing:
            return
        freq = max(0.01, float(self._step_freq_spin.value()))
        duty = min(99.9, max(0.1, float(self._step_duty_spin.value())))
        interval_ms = max(4.0, round(1000.0 / freq, 1))
        out = str(self._step_output_combo.currentData() or "")
        min_w = 2.0 if (self._step_kind_combo.currentText() == "Optical train" or get_port_capability(out).min_pulse_ms >= 2.0) else 1.0
        width_ms = min(max(min_w, interval_ms - 2.0), max(min_w, round(interval_ms * (duty / 100.0), 1)))
        b1 = QtCore.QSignalBlocker(self._step_interval_spin)
        b2 = QtCore.QSignalBlocker(self._step_duration_spin)
        self._step_interval_spin.setValue(interval_ms)
        self._step_duration_spin.setValue(width_ms)
        del b1, b2
        self._commit_step_fields()

    def _set_step_field_visibility(
        self,
        kind: str,
        randomize: bool,
        prolong: bool = False,
        *,
        output: str = "",
    ) -> None:
        show_map = {
            self._step_output_combo: kind in ("Reward", "TTL pulse", "Optical train"),
            self._step_sensor_combo: kind == "Await response" or (kind == "Wait" and prolong),
            self._step_port_limit_label: (
                kind in ("Reward", "TTL pulse", "Optical train", "Await response")
                or (kind == "Wait" and prolong)
            ),
            self._step_voltage_spin: (
                kind in ("TTL pulse", "Optical train") and is_led_port(output)
            ),
            self._step_delay_spin: kind in ("Reward", "TTL pulse", "Optical train"),
            self._step_freq_spin: kind in ("TTL pulse", "Optical train"),
            self._step_duty_spin: kind in ("TTL pulse", "Optical train"),
            self._step_duration_spin: kind in ("Wait", "Play sound", "Await response", "Reward", "TTL pulse", "Optical train"),
            self._step_random_check: kind == "Wait",
            self._step_max_spin: kind == "Wait" and randomize,
            self._step_prolong_check: kind == "Wait",
            self._step_prolong_min_spin: kind == "Wait" and prolong,
            self._step_prolong_max_spin: kind == "Wait" and prolong,
            self._step_prolong_win_spin: kind == "Wait" and prolong,
            self._step_sound_slot_spin: kind == "Play sound",
            self._step_sound_id_edit: kind == "Play sound",
            self._step_pulse_count_spin: kind in ("TTL pulse", "Optical train"),
            self._step_interval_spin: kind in ("TTL pulse", "Optical train"),
            self._step_true_combo: kind == "Branch",
            self._step_false_combo: kind == "Branch",
            self._step_repeat_target_combo: kind == "Repeat",
            self._step_repeat_count_spin: kind == "Repeat",
        }
        for widget, visible in show_map.items():
            widget.setVisible(visible)
            label = self._step_form.labelForField(widget)
            if label is not None:
                label.setVisible(visible)

    def _load_trial_types(self, task: CustomTaskDefinition) -> None:
        self._type_list.clear()
        for tt in task.trial_types:
            tag = " · own flow" if tt.steps else ""
            self._type_list.addItem(f"{tt.name} [{tt.role}] (w={tt.weight:g}{tag})")
        if task.trial_types:
            self._selected_type_idx = max(0, min(self._selected_type_idx, len(task.trial_types) - 1))
            self._type_list.setCurrentRow(self._selected_type_idx)
        else:
            self._selected_type_idx = -1
        self._load_selected_trial_type_fields(task)

    def _load_selected_trial_type_fields(self, task: CustomTaskDefinition) -> None:
        valid = 0 <= self._selected_type_idx < len(task.trial_types)
        self._rm_type_btn.setEnabled(valid)
        self._edit_cond_steps_btn.setEnabled(valid)
        self._type_name_edit.setEnabled(valid)
        self._type_weight_spin.setEnabled(valid)
        self._type_role_combo.setEnabled(valid)
        self._overrides_table.setEnabled(valid)
        self._overrides_table.setRowCount(0)
        self._ov_step_combo.clear()
        if not valid:
            self._ov_set_btn.setEnabled(False)
            self._ov_clear_btn.setEnabled(False)
            self._type_name_edit.setText("")
            return
        tt = task.trial_types[self._selected_type_idx]
        cond_steps = tt.steps if tt.steps else task.steps
        for idx, step in enumerate(cond_steps):
            self._ov_step_combo.addItem(f"{idx + 1}. {step.name} ({step.id})", step.id)
        self._ov_set_btn.setEnabled(bool(cond_steps))
        self._ov_clear_btn.setEnabled(True)

        self._type_name_edit.setText(tt.name)
        self._type_weight_spin.setValue(tt.weight)
        role_idx = self._type_role_combo.findData(tt.role)
        self._type_role_combo.setCurrentIndex(role_idx if role_idx >= 0 else 0)
        step_names = {step.id: step.name for step in cond_steps}
        for step_id, changes in tt.overrides.items():
            for param, val in changes.items():
                row = self._overrides_table.rowCount()
                self._overrides_table.insertRow(row)
                step_item = QtWidgets.QTableWidgetItem(step_names.get(step_id, step_id))
                step_item.setData(QtCore.Qt.UserRole, step_id)
                param_item = QtWidgets.QTableWidgetItem(param)
                val_item = QtWidgets.QTableWidgetItem(str(val))
                self._overrides_table.setItem(row, 0, step_item)
                self._overrides_table.setItem(row, 1, param_item)
                self._overrides_table.setItem(row, 2, val_item)

    def _collect_com_warnings(self, task: CustomTaskDefinition | None = None) -> list[str]:
        t = task or self.current_task()
        b1 = self._behavior_port_edit.text().strip()
        sound = self._sound_port_edit.text().strip()
        sec_en = self._secondary_enabled_check.isChecked()
        b2 = self._secondary_port_edit.text().strip()
        reg = set(t.registered_ports or ())
        uses_sound = ("Sound Card" in reg) or t.uses_sound
        uses_b2 = sec_en and (
            t.uses_secondary_board
            or any(
                is_secondary_port(self._cam_trigger_combo[ch].currentData())
                for ch in (0, 1)
                if ch in self._cam_enabled and self._cam_enabled[ch].isChecked()
            )
            or any(is_secondary_port(p) for p in reg)
        )
        warnings: list[str] = []
        if not b1:
            warnings.append("Primary Behavior (B1) COM port is required.")
        if uses_sound and sound and b1 and sound.casefold() == b1.casefold():
            warnings.append("Sound Card COM port must differ from Primary Behavior (B1).")
        if sec_en and b2:
            if b1 and b2.casefold() == b1.casefold():
                warnings.append("Secondary Behavior (B2) COM port must differ from Primary Behavior (B1).")
            if uses_sound and sound and b2.casefold() == sound.casefold():
                warnings.append("Secondary Behavior (B2) COM port must differ from Sound Card.")
        elif uses_b2 and not b2:
            warnings.append("Enter or scan a COM port for Secondary Behavior (B2).")
        return warnings

    def _collect_dialog_errors(self, task: CustomTaskDefinition) -> list[str]:
        errors = list(task.validate(enabled_cameras=self._enabled_cameras_set()))
        for msg in self._collect_com_warnings(task):
            if msg not in errors:
                errors.append(msg)
        return errors

    def _update_com_warning(self, task: CustomTaskDefinition | None = None) -> None:
        warnings = self._collect_com_warnings(task)
        if warnings:
            self._com_warning_label.setText(" | ".join(warnings))
            self._com_warning_label.setVisible(True)
        else:
            self._com_warning_label.setText("")
            self._com_warning_label.setVisible(False)

    def _update_validation_banner(self, task: CustomTaskDefinition) -> list[str]:
        errors = self._collect_dialog_errors(task)
        if errors:
            self._validation_label.setText("Validation issues: " + " | ".join(errors))
            self._validation_label.setStyleSheet("color: #b91c1c; font-weight: bold;")
        else:
            active_steps = self._active_steps(task)
            cond_summary = (
                f", {len(task.trial_types)} condition(s)" if task.trial_types else ""
            )
            self._validation_label.setText(
                f"Valid task — {len(active_steps)} step(s) shown{cond_summary}, {task.trials} trial(s), "
                f"ports used: {', '.join(task.all_used_ports) or 'none'}"
            )
            self._validation_label.setStyleSheet("color: #15803d;")
        return errors

    def _on_task_selected(self) -> None:
        if self._syncing:
            return
        tid = self._task_combo.currentData()
        if isinstance(tid, str) and tid in self._tasks:
            self._selected_task_id = tid
            self._selected_step_idx = 0
            self._selected_type_idx = 0
            target_task = self.current_task()
            self._editing_scope = (
                "cond:0"
                if target_task.trial_types and target_task.trial_types[0].steps
                else "__default__"
            )
            self._undo_stack.clear()
            self._redo_stack.clear()
            self._load_active_into_ui()

    def _on_flow_scope_changed(self) -> None:
        if self._syncing:
            return
        self._editing_scope = str(self._flow_scope_combo.currentData() or "__default__")
        self._selected_step_idx = 0
        self._load_active_into_ui()

    def copy_steps_from(self, source_key: str) -> None:
        """Clone steps from default or another condition into the currently edited flow."""
        task = self.current_task()
        if source_key == "__default__":
            src_steps = task.steps
        elif source_key.startswith("cond:"):
            idx = int(source_key.split(":", 1)[1])
            src_tt = task.trial_types[idx]
            src_steps = src_tt.steps if src_tt.steps else task.steps
        else:
            return
        cloned = self._clone_steps_with_new_ids(src_steps)
        cond_idx = self._active_condition_index(task)
        if cond_idx is not None:
            items = list(task.trial_types)
            items[cond_idx] = dataclasses.replace(items[cond_idx], steps=cloned, overrides={})
            self._selected_step_idx = 0
            self._apply_task(dataclasses.replace(task, trial_types=tuple(items)))
        else:
            self._selected_step_idx = 0
            self._apply_task(dataclasses.replace(task, steps=cloned))

    def _copy_steps_from_source(self) -> None:
        task = self.current_task()
        menu = QtWidgets.QMenu(self)
        if self._active_condition_index(task) is not None:
            act = menu.addAction("Shared Default Steps")
            act.triggered.connect(lambda: self.copy_steps_from("__default__"))
        for idx, tt in enumerate(task.trial_types):
            if f"cond:{idx}" == self._editing_scope:
                continue
            act = menu.addAction(f"Condition {idx + 1}: {tt.name}")
            act.triggered.connect(lambda _c=False, k=f"cond:{idx}": self.copy_steps_from(k))
        if menu.isEmpty():
            return
        menu.exec(self._copy_steps_btn.mapToGlobal(QtCore.QPoint(0, self._copy_steps_btn.height())))

    def _reset_condition_steps(self) -> None:
        task = self.current_task()
        cond_idx = self._active_condition_index(task)
        if cond_idx is None:
            return
        items = list(task.trial_types)
        items[cond_idx] = dataclasses.replace(items[cond_idx], steps=())
        self._editing_scope = "__default__"
        self._selected_step_idx = 0
        self._apply_task(dataclasses.replace(task, trial_types=tuple(items)))

    def _edit_selected_condition_steps(self) -> None:
        task = self.current_task()
        if not (0 <= self._selected_type_idx < len(task.trial_types)):
            return
        idx = self._selected_type_idx
        tt = task.trial_types[idx]
        self._editing_scope = f"cond:{idx}"
        self._selected_step_idx = 0
        if not tt.steps:
            items = list(task.trial_types)
            items[idx] = dataclasses.replace(
                tt,
                steps=self._clone_steps_with_new_ids(task.steps),
            )
            self._apply_task(dataclasses.replace(task, trial_types=tuple(items)))
        else:
            self._load_active_into_ui()

    def _select_step_index(self, index: int) -> None:
        steps = self._active_steps()
        if 0 <= index < len(steps):
            self._selected_step_idx = index
            self._syncing = True
            try:
                self._step_list.setCurrentRow(index)
                self._load_selected_step_fields(self.current_task())
            finally:
                self._syncing = False

    def _on_step_row_changed(self, row: int) -> None:
        if self._syncing or row < 0:
            return
        self._selected_step_idx = row
        self._syncing = True
        try:
            steps = self._active_steps()
            self._timeline.set_steps(steps, row)
            self._load_selected_step_fields(self.current_task())
        finally:
            self._syncing = False

    def _on_steps_reordered(self, *_args) -> None:
        if self._syncing:
            return
        steps = self._active_steps()
        by_label = {f"{idx + 1}. {step.name} [{step.kind}]": step for idx, step in enumerate(steps)}
        reordered = []
        for i in range(self._step_list.count()):
            text = self._step_list.item(i).text()
            if text in by_label:
                reordered.append(by_label[text])
        if len(reordered) == len(steps):
            self._selected_step_idx = max(0, self._step_list.currentRow())
            self._apply_task(self._replace_active_steps(tuple(reordered)))

    def _commit_task_fields(self, *_args) -> None:
        if self._syncing:
            return
        task = self.current_task()
        name = self._name_edit.text().strip() or task.name
        sec_enabled = self._secondary_enabled_check.isChecked()
        sec_port = self._secondary_port_edit.text().strip() if sec_enabled else ""
        updated = dataclasses.replace(
            task,
            name=name,
            trials=int(self._trials_spin.value()),
            seed=int(self._seed_spin.value()),
            randomize_seed=self._random_seed_check.isChecked(),
            initial_delay_s=float(self._initial_delay_spin.value()),
            post_trial_s=float(self._post_trial_spin.value()),
            trial_order=self._trial_order_combo.currentText(),
            do3_enabled=(True if task.uses_secondary_board else self._do3_enabled_check.isChecked()),
            do3_mode=DO3_MODE_MARKERS,
            do3_pulse_width_ms=int(self._do3_width_spin.value()),
            do3_interval_s=float(self._do3_interval_spin.value()),
            do3_hardware_pwm=self._do3_hardware_pwm_check.isChecked(),
            lick_threshold_v=float(self._lick_thresh_spin.value()),
            lick_debounce_ms=float(self._lick_debounce_spin.value()),
            sound_attenuation_db=float(self._sound_atten_spin.value()),
            one_reward_per_trial=self._one_reward_check.isChecked(),
            secondary_behavior_enabled=sec_enabled,
            secondary_behavior_port=sec_port,
            notes=self._notes_edit.text(),
        )
        self._apply_task(updated)

    def _commit_step_fields(self, *_args) -> None:
        if self._syncing:
            return
        task = self.current_task()
        active_steps = self._active_steps(task)
        if not (0 <= self._selected_step_idx < len(active_steps)):
            return
        cond_idx = self._active_condition_index(task)
        # Materialize shared default into condition-owned steps on edit if not yet split
        working_steps = list(active_steps)
        old = working_steps[self._selected_step_idx]
        new_kind = self._step_kind_combo.currentText()
        output = str(
            self._step_output_combo.currentData()
            or self._step_output_combo.currentText()
            or old.output
        )
        sensor = str(
            self._step_sensor_combo.currentData()
            or getattr(old, "sensor", "ADC0")
            or "ADC0"
        )
        triggers = self._active_camera_trigger_ports(task)
        if new_kind != old.kind:
            allowed_ch = allowed_channels_for_kind(
                new_kind,
                task.registered_ports,
                camera_trigger_ports=triggers,
            )
            if allowed_ch:
                if output not in allowed_ch:
                    output = allowed_ch[0]
            elif new_kind == "Reward" and output not in ALL_REWARD_OUTPUT_CHANNELS:
                output = "P0"
            elif new_kind == "Optical train" and output not in ALL_OPTICAL_OUTPUT_CHANNELS:
                output = "P2 DO"
            elif new_kind == "TTL pulse" and output not in ALL_TASK_OUTPUT_CHANNELS:
                output = "P1"

        duration_ms = float(self._step_duration_spin.value())
        interval_ms = float(self._step_interval_spin.value())
        if new_kind in ("Reward", "TTL pulse", "Optical train") and (
            new_kind != old.kind or output != old.output
        ):
            cap = get_port_capability(output)
            min_w = 2.0 if (new_kind == "Optical train" or cap.min_pulse_ms >= 2.0) else float(cap.min_pulse_ms)
            max_w = float(cap.max_pulse_ms)
            duration_ms = min(max_w, max(min_w, duration_ms))
            if interval_ms < min_w + float(cap.min_low_ms):
                interval_ms = min_w + float(cap.min_low_ms)

        updated_step = dataclasses.replace(
            old,
            name=self._step_name_edit.text().strip() or new_kind,
            kind=new_kind,
            output=output,
            sensor=sensor,
            delay_ms=float(self._step_delay_spin.value()),
            voltage_v=float(self._step_voltage_spin.value()),
            duration_ms=duration_ms,
            randomize=self._step_random_check.isChecked(),
            maximum_ms=float(self._step_max_spin.value()),
            prolong_on_lick=self._step_prolong_check.isChecked(),
            prolong_min_ms=float(self._step_prolong_min_spin.value()),
            prolong_max_ms=float(self._step_prolong_max_spin.value()),
            prolong_window_ms=float(self._step_prolong_win_spin.value()),
            sound_slot=int(self._step_sound_slot_spin.value()),
            sound_id=self._step_sound_id_edit.text().strip() or f"slot_{self._step_sound_slot_spin.value()}",
            pulse_count=int(self._step_pulse_count_spin.value()),
            interval_ms=interval_ms,
            true_target=str(self._step_true_combo.currentData() or ""),
            false_target=str(self._step_false_combo.currentData() or ""),
            repeat_target=str(self._step_repeat_target_combo.currentData() or ""),
            repeat_count=int(self._step_repeat_count_spin.value()),
        )
        working_steps[self._selected_step_idx] = updated_step
        if cond_idx is not None:
            items = list(task.trial_types)
            items[cond_idx] = dataclasses.replace(items[cond_idx], steps=tuple(working_steps))
            self._apply_task(dataclasses.replace(task, trial_types=tuple(items)))
        else:
            self._apply_task(dataclasses.replace(task, steps=tuple(working_steps)))

    def _add_step(self) -> None:
        task = self.current_task()
        active_steps = self._active_steps(task)
        kind = self._add_kind_combo.currentText() or "Wait"
        triggers = self._active_camera_trigger_ports(task)
        allowed_ch = allowed_channels_for_kind(
            kind,
            task.registered_ports,
            camera_trigger_ports=triggers,
        )
        if allowed_ch:
            default_output = allowed_ch[0]
        else:
            default_output = "P2 DO" if kind == "Optical train" else ("P1" if kind == "TTL pulse" else "P0")
        default_duration = 5.0 if kind == "Optical train" else (40.0 if kind == "Reward" else 500.0)
        reg = set(task.registered_ports or ())
        default_sensor = "ADC0" if "ADC0" in reg else ("B2:ADC0" if "B2:ADC0" in reg else "ADC0")
        new_step = TaskStep(
            id=f"step_{uuid.uuid4().hex[:8]}",
            name=kind,
            kind=kind,
            output=default_output,
            sensor=default_sensor,
            duration_ms=default_duration,
            pulse_count=10 if kind == "Optical train" else 1,
            interval_ms=50.0 if kind == "Optical train" else 1000.0,
        )
        insert_at = self._selected_step_idx + 1 if 0 <= self._selected_step_idx < len(active_steps) else len(active_steps)
        steps = list(active_steps)
        steps.insert(insert_at, new_step)
        self._selected_step_idx = insert_at
        self._apply_task(self._replace_active_steps(tuple(steps)))

    def _duplicate_step(self) -> None:
        active_steps = self._active_steps()
        if not (0 <= self._selected_step_idx < len(active_steps)):
            return
        src = active_steps[self._selected_step_idx]
        clone = dataclasses.replace(src, id=f"step_{uuid.uuid4().hex[:8]}", name=f"{src.name} copy")
        steps = list(active_steps)
        steps.insert(self._selected_step_idx + 1, clone)
        self._selected_step_idx += 1
        self._apply_task(self._replace_active_steps(tuple(steps)))

    def _move_step(self, delta: int) -> None:
        active_steps = self._active_steps()
        idx = self._selected_step_idx
        dst = idx + delta
        if not (0 <= idx < len(active_steps) and 0 <= dst < len(active_steps)):
            return
        steps = list(active_steps)
        steps[idx], steps[dst] = steps[dst], steps[idx]
        self._selected_step_idx = dst
        self._apply_task(self._replace_active_steps(tuple(steps)))

    def _remove_step(self) -> None:
        task = self.current_task()
        active_steps = self._active_steps(task)
        if len(active_steps) <= 1 or not (0 <= self._selected_step_idx < len(active_steps)):
            return
        steps = list(active_steps)
        removed = steps.pop(self._selected_step_idx)
        cond_idx = self._active_condition_index(task)
        self._selected_step_idx = max(0, min(self._selected_step_idx, len(steps) - 1))
        if cond_idx is not None:
            items = list(task.trial_types)
            ov = {k: v for k, v in items[cond_idx].overrides.items() if k != removed.id}
            items[cond_idx] = dataclasses.replace(items[cond_idx], steps=tuple(steps), overrides=ov)
            self._apply_task(dataclasses.replace(task, trial_types=tuple(items)))
        else:
            new_types = []
            for tt in task.trial_types:
                ov = {k: v for k, v in tt.overrides.items() if k != removed.id}
                new_types.append(dataclasses.replace(tt, overrides=ov))
            self._apply_task(self._replace_active_steps(tuple(steps), extra_types=tuple(new_types)))

    def _on_type_selected(self, row: int) -> None:
        if self._syncing:
            return
        self._selected_type_idx = row
        task = self.current_task()
        if 0 <= row < len(task.trial_types) and task.trial_types[row].steps:
            self._editing_scope = f"cond:{row}"
            self._selected_step_idx = 0
            self._load_active_into_ui()
            return
        self._syncing = True
        try:
            self._load_selected_trial_type_fields(task)
        finally:
            self._syncing = False

    def _add_trial_type(self) -> None:
        task = self.current_task()
        idx = len(task.trial_types) + 1
        new_tt = TaskTrialType(name=f"Condition {idx}", weight=1.0, role="custom", steps=(), overrides={})
        self._selected_type_idx = len(task.trial_types)
        self._apply_task(dataclasses.replace(task, trial_types=task.trial_types + (new_tt,)))

    def _remove_trial_type(self) -> None:
        task = self.current_task()
        if not (0 <= self._selected_type_idx < len(task.trial_types)):
            return
        items = list(task.trial_types)
        items.pop(self._selected_type_idx)
        self._editing_scope = "__default__"
        self._selected_type_idx = max(0, min(self._selected_type_idx, len(items) - 1)) if items else -1
        self._apply_task(dataclasses.replace(task, trial_types=tuple(items)))

    def _commit_trial_type_fields(self, *_args) -> None:
        if self._syncing:
            return
        task = self.current_task()
        if not (0 <= self._selected_type_idx < len(task.trial_types)):
            return
        old = task.trial_types[self._selected_type_idx]
        updated = dataclasses.replace(
            old,
            name=self._type_name_edit.text().strip() or old.name,
            weight=float(self._type_weight_spin.value()),
            role=str(self._type_role_combo.currentData() or old.role),
        )
        items = list(task.trial_types)
        items[self._selected_type_idx] = updated
        self._apply_task(dataclasses.replace(task, trial_types=tuple(items)))

    def _set_override(self) -> None:
        task = self.current_task()
        if not (0 <= self._selected_type_idx < len(task.trial_types)):
            return
        step_id = self._ov_step_combo.currentData()
        param = self._ov_param_combo.currentText()
        raw_val = self._ov_value_edit.text().strip()
        if not step_id or not raw_val:
            return
        try:
            if param in ("sound_slot", "pulse_count"):
                val: Any = int(raw_val)
            elif param == "prolong_on_lick":
                val = raw_val.lower() in ("1", "true", "yes", "on")
            elif param in (
                "delay_ms",
                "duration_ms",
                "maximum_ms",
                "interval_ms",
                "frequency_hz",
                "duty_cycle_pct",
                "voltage_v",
                "prolong_min_ms",
                "prolong_max_ms",
                "prolong_window_ms",
            ):
                val = float(raw_val)
            else:
                val = raw_val
        except ValueError:
            QtWidgets.QMessageBox.warning(self, "Invalid Override", f"{param} requires a numeric value.")
            return
        tt = task.trial_types[self._selected_type_idx]
        ov = copy.deepcopy(tt.overrides)
        ov.setdefault(str(step_id), {})[param] = val
        items = list(task.trial_types)
        items[self._selected_type_idx] = dataclasses.replace(tt, overrides=ov)
        self._apply_task(dataclasses.replace(task, trial_types=tuple(items)))

    def _remove_selected_override(self) -> None:
        task = self.current_task()
        if not (0 <= self._selected_type_idx < len(task.trial_types)):
            return
        row = self._overrides_table.currentRow()
        if row < 0:
            return
        step_item = self._overrides_table.item(row, 0)
        param_item = self._overrides_table.item(row, 1)
        if step_item is None or param_item is None:
            return
        step_id = str(step_item.data(QtCore.Qt.UserRole))
        param = param_item.text()
        tt = task.trial_types[self._selected_type_idx]
        ov = copy.deepcopy(tt.overrides)
        if step_id in ov:
            ov[step_id].pop(param, None)
            if not ov[step_id]:
                ov.pop(step_id, None)
        items = list(task.trial_types)
        items[self._selected_type_idx] = dataclasses.replace(tt, overrides=ov)
        self._apply_task(dataclasses.replace(task, trial_types=tuple(items)))

    def scan_harp_boards(
        self,
        boards: list[dict[str, Any]] | None = None,
        *,
        scanner=None,
    ) -> list[dict[str, Any]]:
        """Scan COM ports (or accept pre-scanned results) and update the Harp board table."""
        if boards is None:
            try:
                boards = (scanner or scan_connected_harp_boards)()
            except Exception as exc:
                self._scan_status_label.setText(f"Scan error: {exc}")
                return []
        self._discovered_boards = list(boards)
        self._boards_table.setRowCount(0)
        connected_count = 0
        for board in self._discovered_boards:
            row = self._boards_table.rowCount()
            self._boards_table.insertRow(row)
            status = str(board.get("status", ""))
            if status == "connected":
                connected_count += 1
            who = board.get("who_am_i")
            serial_txt = " / ".join(
                part
                for part in (
                    str(board.get("board_serial") or ""),
                    str(board.get("usb_serial") or ""),
                )
                if part
            )
            notes = str(board.get("error") or board.get("description") or "")
            if board.get("p2_dio_supported") is False:
                notes = f"P2 DIO requires FW >= 3.4 | {notes}".strip(" |")
            elif board.get("p2_dio_supported") is True:
                notes = f"P2 DO & P2 DIO supported | {notes}".strip(" |")
            values = [
                str(board.get("port", "")),
                status,
                "" if who is None else str(who),
                str(board.get("board_name", "")),
                str(board.get("firmware", "")),
                serial_txt,
                notes,
            ]
            for col, text in enumerate(values):
                item = QtWidgets.QTableWidgetItem(text)
                if col == 1:
                    if status == "connected":
                        item.setForeground(QtGui.QColor("#15803d"))
                    elif status == "busy":
                        item.setForeground(QtGui.QColor("#b45309"))
                self._boards_table.setItem(row, col, item)
        if not self._discovered_boards:
            self._scan_status_label.setText("No serial/COM ports found on this PC.")
        else:
            self._scan_status_label.setText(
                f"Scanned {len(self._discovered_boards)} COM port(s): "
                f"{connected_count} Harp board(s) identified."
            )
        if self._discovered_boards:
            self._boards_table.selectRow(0)
        self._refresh_port_map_table()
        return list(self._discovered_boards)

    def _assign_selected_board_port(self, role: str) -> None:
        row = self._boards_table.currentRow()
        if row < 0:
            return
        item = self._boards_table.item(row, 0)
        if item is None:
            return
        port = item.text().strip()
        if not port:
            return
        if role == "primary":
            self._behavior_port_edit.setText(port)
            self._on_com_ports_edited()
        elif role == "sound":
            self._sound_port_edit.setText(port)
            self._on_com_ports_edited()
        elif role == "secondary":
            b = QtCore.QSignalBlocker(self._secondary_enabled_check)
            self._secondary_enabled_check.setChecked(True)
            del b
            self._secondary_port_edit.setEnabled(True)
            self._secondary_port_edit.setText(port)
            self._commit_task_fields()

    def _on_com_ports_edited(self) -> None:
        if self._syncing:
            return
        task = self.current_task()
        self._update_com_warning(task)
        self._refresh_port_map_table()
        self._update_validation_banner(task)

    def _refresh_camera_trigger_options(self, sec_enabled: bool) -> None:
        for ch, combo in self._cam_trigger_combo.items():
            model = combo.model()
            for i in range(combo.count()):
                pk = str(combo.itemData(i) or combo.itemText(i))
                item = model.item(i) if hasattr(model, "item") else None
                if item is not None:
                    item.setEnabled((not is_secondary_port(pk)) or sec_enabled)
            cur = str(combo.currentData() or "")
            if is_secondary_port(cur) and not sec_enabled:
                fallback = "DO0" if ch == 0 else "DO1"
                idx = combo.findData(fallback)
                if idx >= 0:
                    combo.setCurrentIndex(idx)

    def _on_secondary_board_toggled(self, checked: bool) -> None:
        if self._syncing:
            return
        task = self.current_task()
        self._secondary_port_edit.setEnabled(checked)
        self._secondary_grid_widget.setEnabled(checked)
        self._secondary_tab_note.setVisible(not checked)
        self._refresh_camera_trigger_options(checked)
        triggers = dict(task.camera_trigger_ports)
        if not checked:
            for ch in (0, 1):
                if is_secondary_port(triggers.get(ch, "")):
                    triggers[ch] = "DO0" if ch == 0 else "DO1"
        sec_port = self._secondary_port_edit.text().strip() if checked else ""
        updated = dataclasses.replace(
            task,
            secondary_behavior_enabled=checked,
            secondary_behavior_port=sec_port,
            camera_trigger_ports=triggers,
        )
        if updated != task:
            self._apply_task(updated)
        else:
            self._load_active_into_ui()

    def _on_camera_enabled_toggled(self, ch: int, checked: bool) -> None:
        if self._syncing:
            return
        self._port_card_disabled_camera.discard(ch)
        self._camera_ports_touched = True
        task = self.current_task()
        trig = str(self._cam_trigger_combo[ch].currentData() or ("DO0" if ch == 0 else "DO1"))
        triggers = dict(task.camera_trigger_ports)
        triggers[ch] = trig
        reg = set(task.registered_ports or ())
        if checked:
            reg.add(trig)
        sec_en = task.secondary_behavior_enabled or (checked and is_secondary_port(trig))
        ordered = tuple(p for p in ALL_BOARD_PORTS if p in reg)
        updated = dataclasses.replace(
            task,
            registered_ports=ordered,
            camera_trigger_ports=triggers,
            secondary_behavior_enabled=sec_en,
        )
        if updated != task:
            self._apply_task(updated)
        else:
            self._load_active_into_ui()

    def _on_camera_trigger_changed(self, ch: int) -> None:
        if self._syncing:
            return
        self._camera_ports_touched = True
        task = self.current_task()
        trig = str(self._cam_trigger_combo[ch].currentData() or ("DO0" if ch == 0 else "DO1"))
        triggers = dict(task.camera_trigger_ports)
        triggers[ch] = trig
        reg = set(task.registered_ports or ())
        if ch in self._cam_enabled and self._cam_enabled[ch].isChecked():
            reg.add(trig)
        sec_en = task.secondary_behavior_enabled or is_secondary_port(trig)
        ordered = tuple(p for p in ALL_BOARD_PORTS if p in reg)
        updated = dataclasses.replace(
            task,
            registered_ports=ordered,
            camera_trigger_ports=triggers,
            secondary_behavior_enabled=sec_en,
        )
        if updated != task:
            self._apply_task(updated)
        else:
            self._load_active_into_ui()

    def _set_all_cameras_mode(self, save_video: bool) -> None:
        self._syncing = True
        try:
            for combo in self._cam_mode_combo.values():
                idx = combo.findData(bool(save_video))
                if idx >= 0:
                    combo.setCurrentIndex(idx)
        finally:
            self._syncing = False
        self._on_camera_mode_or_settings_changed()

    def _on_camera_mode_or_settings_changed(self) -> None:
        if self._syncing:
            return
        self._camera_ports_touched = True
        self._update_camera_ui_state()
        self._refresh_port_map_table()
        self._update_validation_banner(self.current_task())

    def _update_camera_ui_state(self) -> None:
        any_recording = False
        for ch in (0, 1):
            if ch not in self._cam_enabled:
                continue
            enabled = self._cam_enabled[ch].isChecked()
            saving = bool(self._cam_mode_combo[ch].currentData())
            if enabled and saving:
                any_recording = True
            for w in (
                self._cam_mode_combo[ch],
                self._cam_trigger_combo[ch],
                self._cam_serial[ch],
                self._cam_fps[ch],
                self._cam_exp[ch],
                *self._cam_roi[ch],
                self._cam_pulses_csv_edit[ch],
            ):
                w.setEnabled(enabled)
            self._cam_ts_csv_edit[ch].setEnabled(enabled and saving)
        if hasattr(self, "_video_encoder_combo"):
            self._video_encoder_combo.setEnabled(any_recording)

    def _refresh_device_csv_editor(self, task: CustomTaskDefinition) -> None:
        idx = self._device_port_combo.findData(self._selected_port_key)
        if idx < 0:
            self._selected_port_key = "DO0"
            idx = 0
        self._device_port_combo.setCurrentIndex(idx)
        pk = self._selected_port_key
        cap = get_port_capability(pk)
        self._port_device_edit.setText(task.port_devices.get(pk, ""))
        default_csv = DEFAULT_CSV_FILENAMES.get(pk, "")
        self._port_csv_edit.setPlaceholderText(default_csv or "(none)")
        self._port_csv_edit.setText(task.csv_filenames.get(pk, ""))
        self._port_csv_edit.setEnabled(pk in DEFAULT_CSV_FILENAMES)
        warn = f" | Limit: {cap.safety_warning}" if cap.safety_warning else ""
        self._port_cap_label.setText(
            f"{pk}: {cap.hardware_signal} ({cap.register_or_mask}) — {cap.electrical_spec}{warn}"
        )
        csv_errs = [
            msg
            for msg in task.validate(enabled_cameras=self._enabled_cameras_set())
            if "CSV" in msg
        ]
        if csv_errs:
            self._csv_warning_label.setText(" | ".join(csv_errs))
            self._csv_warning_label.setVisible(True)
        else:
            self._csv_warning_label.setText("")
            self._csv_warning_label.setVisible(False)

    def _on_selected_device_port_changed(self) -> None:
        if self._syncing:
            return
        self._selected_port_key = str(self._device_port_combo.currentData() or "DO0")
        self._syncing = True
        try:
            self._refresh_device_csv_editor(self.current_task())
        finally:
            self._syncing = False

    def _commit_device_and_csv_fields(self, *_args) -> None:
        if self._syncing:
            return
        task = self.current_task()
        pk = str(self._device_port_combo.currentData() or self._selected_port_key)
        self._selected_port_key = pk
        devices = dict(task.port_devices)
        dev_name = self._port_device_edit.text().strip()
        if dev_name:
            devices[pk] = dev_name
        else:
            devices.pop(pk, None)

        csvs = dict(task.csv_filenames)
        field_pairs: list[tuple[str, QtWidgets.QLineEdit]] = [
            (pk, self._port_csv_edit),
            ("trials", self._trials_csv_edit),
            ("task_events", self._events_csv_edit),
            ("state_transitions", self._states_csv_edit),
        ]
        for ch in (0, 1):
            if ch in self._cam_pulses_csv_edit:
                field_pairs.append((f"cam{ch}_pulses", self._cam_pulses_csv_edit[ch]))
                field_pairs.append((f"cam{ch}_timestamps", self._cam_ts_csv_edit[ch]))
        for csv_key, edit in field_pairs:
            if csv_key not in DEFAULT_CSV_FILENAMES:
                continue
            raw_val = edit.text().strip()
            if not raw_val:
                csvs.pop(csv_key, None)
            elif validate_csv_filename(raw_val) is None:
                csvs[csv_key] = normalize_csv_filename(raw_val)
            else:
                csvs[csv_key] = raw_val

        updated = dataclasses.replace(task, port_devices=devices, csv_filenames=csvs)
        self._apply_task(updated)

    def _reset_csv_filenames(self) -> None:
        task = self.current_task()
        if not task.csv_filenames:
            return
        self._apply_task(dataclasses.replace(task, csv_filenames={}))

    def _toggle_port_registered(self, port_key: str, checked: bool) -> None:
        if self._syncing:
            return
        self._selected_port_key = port_key
        task = self.current_task()
        current = set(task.registered_ports or ())
        if checked:
            current.add(port_key)
        else:
            current.discard(port_key)
        ordered = tuple(port for port in ALL_BOARD_PORTS if port in current)

        if port_key in NATIVE_CAMERA_TRIGGER_PORTS:
            b = [QtCore.QSignalBlocker(w) for w in self._cam_enabled.values()]
            try:
                if not checked:
                    for ch in (0, 1):
                        if (
                            ch in self._cam_enabled
                            and self._cam_enabled[ch].isChecked()
                            and self._cam_trigger_combo[ch].currentData() == port_key
                        ):
                            self._cam_enabled[ch].setChecked(False)
                            self._port_card_disabled_camera.add(ch)
                            self._camera_ports_touched = True
                else:
                    for ch in list(self._port_card_disabled_camera):
                        if (
                            ch in self._cam_enabled
                            and self._cam_trigger_combo[ch].currentData() == port_key
                        ):
                            self._cam_enabled[ch].setChecked(True)
                            self._port_card_disabled_camera.discard(ch)
                            self._camera_ports_touched = True
            finally:
                del b

        sec_en = task.secondary_behavior_enabled or (checked and is_secondary_port(port_key))
        self._apply_task(
            dataclasses.replace(
                task,
                registered_ports=ordered,
                secondary_behavior_enabled=sec_en,
            )
        )

    def _register_all_ports(self) -> None:
        task = self.current_task()
        prev_reg = set(task.registered_ports or ())
        pool = ALL_BOARD_PORTS if self._secondary_enabled_check.isChecked() else ALL_REGISTERABLE_PORTS
        next_reg = tuple(pool)
        if ("DO0" in prev_reg) != ("DO0" in next_reg) or ("DO1" in prev_reg) != ("DO1" in next_reg):
            self._camera_ports_touched = True
        self._apply_task(dataclasses.replace(task, registered_ports=next_reg))

    def _register_only_used_ports(self) -> None:
        task = self.current_task()
        prev_reg = set(task.registered_ports or ())
        req_set = set(task.required_ports())
        ordered = tuple(port for port in ALL_BOARD_PORTS if port in req_set)
        if ("DO0" in prev_reg) != ("DO0" in ordered) or ("DO1" in prev_reg) != ("DO1" in ordered):
            self._camera_ports_touched = True
        self._apply_task(dataclasses.replace(task, registered_ports=ordered))

    def _scaffold_from_registered_ports(self) -> None:
        task = self.current_task()
        updated = scaffold_task_from_registered_ports(
            task,
            camera_trigger_ports=self._active_camera_trigger_ports(task),
        )
        self._selected_step_idx = 0
        if updated.trial_types and updated.trial_types[0].steps:
            self._editing_scope = "cond:0"
        else:
            self._editing_scope = "__default__"
        self._apply_task(updated)

    def _refresh_port_map_table(self) -> None:
        task = self.current_task()
        registered_list = list(task.registered_ports or ())
        preview_settings = self.updated_settings(select_current=False)
        mapping_rows = describe_task_port_mapping(
            task,
            preview_settings,
            discovered_boards=self._discovered_boards,
        )
        total_pool = (
            len(ALL_BOARD_PORTS)
            if self._secondary_enabled_check.isChecked()
            else len(ALL_REGISTERABLE_PORTS)
        )
        self._reg_summary_label.setText(
            f"Registered ({len(registered_list)}/{total_pool}): "
            f"{', '.join(registered_list) if registered_list else '(none)'}"
        )
        self._step2_ports_label.setText(
            f"Step 2 — Enabled Ports: "
            f"{', '.join(registered_list) if registered_list else '(none — return to Step 1 to register ports)'}"
        )
        cam_summaries = []
        for cam in preview_settings.cameras:
            if cam.enabled:
                mode_str = "Record" if preview_settings.camera_saves_video(cam) else "Preview"
                cam_summaries.append(f"Cam {cam.channel}: {mode_str} @ {cam.frame_rate_hz} Hz ({cam.resolved_trigger_port})")
        dev_summaries = [f"{k}={v}" for k, v in task.port_devices.items()]
        b2_note = (
            f" | B2={preview_settings.secondary_behavior_port or 'unassigned'}"
            if self._secondary_enabled_check.isChecked()
            else ""
        )
        self._step2_devices_label.setText(
            f"Hardware: B1={preview_settings.behavior_port}{b2_note} | Sound={preview_settings.sound_port}"
            + (f" | {' | '.join(cam_summaries)}" if cam_summaries else " | No cameras enabled")
            + (f" | Devices: {', '.join(dev_summaries)}" if dev_summaries else "")
        )

        self._port_map_table.setRowCount(0)
        status_colors = {
            "Active": "#15803d",
            "Standby": "#0369a1",
            "Firmware Warning": "#b91c1c",
            "Not Registered": "#94a3b8",
            "Unused": "#64748b",
        }
        all_cards = {**self._port_cards, **self._secondary_port_cards}
        for entry in mapping_rows:
            port_key = str(entry["port"])
            status = str(entry["status"])
            is_reg = bool(entry.get("registered", port_key in registered_list))
            assigned_dev = str(entry.get("assigned_device", "") or "").strip()
            csv_name = str(entry.get("csv_filename", "") or "").strip()
            elec = str(entry.get("electrical_spec", "") or "")
            card = all_cards.get(port_key)
            if card is not None:
                card.blockSignals(True)
                card.setChecked(is_reg)
                card.blockSignals(False)
                if status == "Firmware Warning":
                    badge = "[✓ REGISTERED · FW Warning]" if is_reg else "[FW Warning]"
                    card.setStyleSheet(
                        "QPushButton { text-align: left; border-radius: 6px; "
                        "border: 2px solid #dc2626; background: #fef2f2; }"
                        "QPushButton QLabel { background: transparent; border: none; "
                        "color: #991b1b; font-size: 11px; }"
                    )
                elif is_reg:
                    badge = "[✓ REGISTERED]"
                    card.setStyleSheet(
                        "QPushButton { text-align: left; border-radius: 6px; "
                        "border: 2px solid #16a34a; background: #f0fdf4; }"
                        "QPushButton QLabel { background: transparent; border: none; "
                        "color: #14532d; font-size: 11px; }"
                    )
                else:
                    badge = "[Click to register]"
                    card.setStyleSheet(
                        "QPushButton { text-align: left; border-radius: 6px; "
                        "border: 1px dashed #cbd5e1; background: #f8fafc; }"
                        "QPushButton QLabel { background: transparent; border: none; "
                        "color: #475569; font-size: 11px; }"
                    )
                role_or_dev = f"Device: {assigned_dev}" if assigned_dev else entry["standard_role"]
                csv_part = f" · CSV: {csv_name}" if csv_name else ""
                card.setText(
                    f"{port_key}  ({entry['direction']} · {elec})   {badge}\n"
                    f"{role_or_dev}\n"
                    f"{entry['assigned_board']} · {entry['task_usage']}{csv_part}"
                )

            row = self._port_map_table.rowCount()
            self._port_map_table.insertRow(row)
            reg_prefix = "Registered | " if is_reg else "Not Registered | "
            usage_text = f"[{status}] {reg_prefix}{entry['task_usage']} ({entry['notes']})"
            dev_csv_text = " | ".join(part for part in (assigned_dev, csv_name) if part) or "-"
            values = [
                entry["port"],
                entry["direction"],
                entry["hardware_signal"],
                entry["register_or_mask"],
                entry["standard_role"],
                entry["assigned_board"],
                usage_text,
                dev_csv_text,
            ]
            for col, text in enumerate(values):
                item = QtWidgets.QTableWidgetItem(text)
                if col == 0:
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                elif col == 6:
                    item.setForeground(QtGui.QColor(status_colors.get(status, "#334155")))
                self._port_map_table.setItem(row, col, item)
        self._port_map_table.resizeRowsToContents()

    def _new_task(self) -> None:
        starter = CustomTaskDefinition.starter()
        new_id = self._unique_id("custom_task")
        created = dataclasses.replace(starter, id=new_id, name=f"New Custom Task {len(self._tasks) + 1}")
        self._tasks[created.id] = created
        self._selected_task_id = created.id
        self._editing_scope = "__default__"
        self._selected_step_idx = 0
        self._selected_type_idx = 0
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._load_active_into_ui()

    def _duplicate_task(self) -> None:
        src = self.current_task()
        new_id = self._unique_id(f"{src.id}_copy")
        clone = dataclasses.replace(src, id=new_id, name=f"{src.name} (copy)")
        self._tasks[clone.id] = clone
        self._selected_task_id = clone.id
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._load_active_into_ui()

    def _delete_task(self) -> None:
        if self._selected_task_id not in self._tasks:
            return
        self._tasks.pop(self._selected_task_id, None)
        if self._tasks:
            self._selected_task_id = next(iter(self._tasks))
        else:
            starter = CustomTaskDefinition.starter()
            self._tasks[starter.id] = starter
            self._selected_task_id = starter.id
        active = self.current_task()
        self._editing_scope = "cond:0" if (active.trial_types and active.trial_types[0].steps) else "__default__"
        self._selected_step_idx = 0
        self._selected_type_idx = 0
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._load_active_into_ui()

    def load_template(self, program_key: str) -> None:
        """Load a Starter or TwoCamera program template as a new editable custom task."""
        tpl = template_from_program(program_key, self._base_settings)
        new_id = self._unique_id(tpl.id)
        loaded = dataclasses.replace(tpl, id=new_id)
        self._tasks[loaded.id] = loaded
        self._selected_task_id = loaded.id
        self._editing_scope = "cond:0" if (loaded.trial_types and loaded.trial_types[0].steps) else "__default__"
        self._selected_step_idx = 0
        self._selected_type_idx = 0
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._load_active_into_ui()

    def import_task_file(self, path: str | pathlib.Path) -> None:
        """Import a TwoCamera or Taskdesigner prototype JSON file into saved tasks."""
        loaded = load_task_file(path)
        new_id = loaded.id if loaded.id not in self._tasks else self._unique_id(loaded.id)
        loaded = dataclasses.replace(loaded, id=new_id)
        self._tasks[loaded.id] = loaded
        self._selected_task_id = loaded.id
        self._editing_scope = "cond:0" if (loaded.trial_types and loaded.trial_types[0].steps) else "__default__"
        self._selected_step_idx = 0
        self._selected_type_idx = 0
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._load_active_into_ui()

    def export_task_file(self, path: str | pathlib.Path) -> None:
        save_task_file(path, self.current_task())

    def _prompt_import(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Import Task JSON",
            str(pathlib.Path.cwd()),
            "JSON files (*.json);;All files (*.*)",
        )
        if not path:
            return
        try:
            self.import_task_file(path)
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "Import Failed", str(exc))

    def _prompt_export(self) -> None:
        suggested = f"{_slugify_id(self.current_task().name)}.json"
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Export Task JSON",
            suggested,
            "JSON files (*.json);;All files (*.*)",
        )
        if not path:
            return
        try:
            self.export_task_file(path)
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "Export Failed", str(exc))

    def _show_validation_summary(self) -> bool:
        errors = self._update_validation_banner(self.current_task())
        if errors:
            QtWidgets.QMessageBox.warning(
                self,
                "Task Validation Issues",
                "\n".join(f"• {err}" for err in errors),
            )
            return False
        return True

    def _save_to_programs(self) -> None:
        if not self._show_validation_summary():
            return
        self._saved_requested = True
        self.selected_program_key = self.current_task().program_key
        QtWidgets.QMessageBox.information(
            self,
            "Saved",
            f"Saved '{self.current_task().name}' to TwoCamera Programs ({self.selected_program_key}).",
        )

    def _save_and_use(self) -> None:
        if not self._show_validation_summary():
            return
        self._saved_requested = True
        self.selected_program_key = self.current_task().program_key
        self.accept()

    def _close_dialog(self) -> None:
        if self._saved_requested:
            self.accept()
        else:
            self.reject()


__all__ = [
    "STEP_COLORS",
    "StartupPromptDialog",
    "TaskdesignerDialog",
    "TimelineWidget",
    "prompt_taskdesigner_on_startup",
]
