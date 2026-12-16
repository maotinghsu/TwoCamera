"""Behavioral settings and results widgets; hardware stays in the controller."""
from __future__ import annotations
import csv
import dataclasses
import pathlib

from PySide6 import QtCore, QtGui, QtWidgets
import pyqtgraph as pg
from .behavior_settings import parse_sound_spec
from .behavior.raster import RASTER_TRIAL_LIMIT, raster_geometry


LABELS = {
    "experimenter": "Experimenter", "subject_id": "Subject ID", "experiment_name": "Experiment",
    "data_root": "Data root", "session_stop_mode": "Stop session by", "number_of_trials": "Total trials",
    "number_of_hit_trials": "Rewarded Hit target", "percentage_go_trials": "Go trials (%)",
    "percentage_catch_trials": "Catch trials (%)", "iti_lower": "ITI minimum (s)", "iti_upper": "ITI maximum (s)",
    "penalty_lower": "ITI penalty minimum (s)", "penalty_upper": "ITI penalty maximum (s)",
    "iti_prolongation_enabled": "Prolong ITI on late licks", "lick_threshold": "Response lick threshold (V)",
    "iti_upper_threshold": "ITI lick threshold (V)", "lick_debounce_ms": "Lick debounce (ms)",
    "reward_pulse_period_ms": "P0 reward pulse (ms)", "reward_sync_pulse_enabled": "Mirror rewards on DO3",
    "sound_attenuation_db": "Sound attenuation (dB)", "sound_idle_mute": "Mute between sounds",
    "sound_idle_attenuation_db": "Idle attenuation (dB)", "post_session_capture_s": "Recording tail (s)",
    "go_response_window": "Go response window (s)", "nogo_response_window": "NoGo response window (s)",
    "response_timeout": "False-alarm timeout (s)", "go_sound_index": "Go sound slot",
    "nogo_sound_index": "NoGo sound slot", "alignment_tone_index": "Alignment sound slot",
    "punishment_tone_enabled": "Use punishment sound on false alarms", "punishment_sound_index": "Punishment sound slot",
    "performance_plot_filename": "Performance plot filename", "sound_spec": "Sounds (ID:repeats)",
    "iti_guard_window": "ITI guard window (s)", "max_iti_prolongation": "Maximum added ITI (s)",
    "tone_duration": "Tone hold (s)",
}


class BehavioralEditor(QtWidgets.QWidget):
    changed = QtCore.Signal()
    protocols_changed = QtCore.Signal()

    def __init__(self, profile, protocols=None):
        super().__init__()
        self.profile = profile
        self.protocols = dict(protocols or {})
        self.fields = {}
        self.edited = set()
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setMinimumWidth(0)
        self.tabs.setUsesScrollButtons(True)
        forms = {}
        for name in ("Session", "Trials", "Lick / reward", "Sound"):
            page = QtWidgets.QWidget()
            form = QtWidgets.QFormLayout(page)
            form.setRowWrapPolicy(QtWidgets.QFormLayout.WrapLongRows)
            forms[name] = form
            self.tabs.addTab(page, name)
        if hasattr(profile, "sound_spec"):
            row = QtWidgets.QWidget()
            layout = QtWidgets.QHBoxLayout(row)
            layout.setContentsMargins(0, 0, 0, 0)
            self.protocol = QtWidgets.QComboBox()
            self.protocol.setMinimumContentsLength(8)
            self.protocol.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
            self.protocol.addItem("Custom")
            self.protocol.addItems(sorted(self.protocols))
            self.protocol.activated.connect(self._select_protocol)
            save = QtWidgets.QPushButton("Save as…")
            delete = QtWidgets.QPushButton("Delete")
            save.clicked.connect(self._save_protocol)
            delete.clicked.connect(self._delete_protocol)
            for widget in (self.protocol, save, delete):
                layout.addWidget(widget)
            forms["Trials"].addRow("Sound protocol", row)
        for field in dataclasses.fields(profile):
            if field.name in ("reward_sync_do", "reward_sync_pulse_enabled", "import_error"):
                continue
            value = getattr(profile, field.name)
            if field.name == "session_stop_mode":
                widget = QtWidgets.QComboBox()
                widget.addItem("Total trials", "total_trials")
                widget.addItem("Rewarded Hit trials", "hit_trials")
                widget.setCurrentIndex(max(0, widget.findData(value)))
                signal = widget.currentIndexChanged
            elif isinstance(field.default, bool):
                widget = QtWidgets.QCheckBox()
                widget.setChecked(value is True)
                signal = widget.toggled
            else:
                widget = QtWidgets.QLineEdit(str(value))
                widget.setMinimumWidth(40)
                signal = widget.textChanged
            signal.connect(lambda *_, name=field.name: self._changed(name))
            if field.name.endswith("sound_index") or field.name == "alignment_tone_index" or field.name == "sound_spec":
                widget.setToolTip("Harp Sound Card: values 0–31 select stored sounds; values 32–255 generate that frequency in Hz. Legacy task values are preserved.")
            self.fields[field.name] = widget
            if field.name in ("experimenter", "subject_id", "experiment_name", "data_root", "performance_plot_filename", "post_session_capture_s"):
                group = "Session"
            elif "sound" in field.name or field.name in ("alignment_tone_index", "punishment_tone_enabled", "tone_duration"):
                group = "Trials" if field.name == "sound_spec" else "Sound"
            elif "reward" in field.name or "threshold" in field.name or "debounce" in field.name:
                group = "Lick / reward"
            else:
                group = "Trials"
            forms[group].addRow(LABELS.get(field.name, field.name), widget)
        outer.addWidget(self.tabs)
        self.note = QtWidgets.QLabel()
        self.note.setWordWrap(True)
        outer.addWidget(self.note)
        reset = QtWidgets.QPushButton("Reset task settings to defaults")
        reset.clicked.connect(self._reset)
        outer.addWidget(reset)
        self._validate()

    def _changed(self, name):
        self.edited.add(name)
        self._validate()
        self.changed.emit()

    def value(self):
        values = {}
        for field in dataclasses.fields(self.profile):
            if field.name not in self.fields or field.name not in self.edited:
                values[field.name] = getattr(self.profile, field.name)
                continue
            widget = self.fields[field.name]
            if isinstance(widget, QtWidgets.QCheckBox):
                value = widget.isChecked()
            elif isinstance(widget, QtWidgets.QComboBox):
                value = widget.currentData()
            else:
                value = widget.text().strip()
                try:
                    if isinstance(field.default, int):
                        value = int(value)
                    elif isinstance(field.default, float):
                        value = float(value)
                except ValueError:
                    pass  # validation reports the entered value, never silently coerces it
            values[field.name] = value
        return type(self.profile)(**values)

    def _validate(self):
        value = self.value()
        errors = value.validate()
        if hasattr(value, "session_stop_mode"):
            self.fields["number_of_trials"].setEnabled(value.session_stop_mode == "total_trials")
            self.fields["number_of_hit_trials"].setEnabled(value.session_stop_mode == "hit_trials")
        if errors:
            self.note.setText("\n".join(errors))
            self.note.setStyleSheet("color:#b00020")
        else:
            text = "Piezo is required and saved continuously at the Harp stream rate."
            if hasattr(value, "sound_spec"):
                text = f"{sum(n for _, n in parse_sound_spec(value.sound_spec))} presentations. " + text
            self.note.setText(text)
            self.note.setStyleSheet("")

    def _reset(self):
        self.profile = type(self.profile)()
        self.edited.clear()
        for name, widget in self.fields.items():
            value = getattr(self.profile, name)
            blocker = QtCore.QSignalBlocker(widget)
            if isinstance(widget, QtWidgets.QCheckBox):
                widget.setChecked(value)
            elif isinstance(widget, QtWidgets.QComboBox):
                widget.setCurrentIndex(widget.findData(value))
            else:
                widget.setText(str(value))
            del blocker
        self._validate()
        self.changed.emit()

    def _select_protocol(self):
        spec = self.protocols.get(self.protocol.currentText())
        if spec is not None:
            self.fields["sound_spec"].setText(spec)

    def _save_protocol(self):
        spec = self.fields["sound_spec"].text().strip()
        try:
            parse_sound_spec(spec)
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "Invalid sound set", str(exc))
            return
        name, accepted = QtWidgets.QInputDialog.getText(self, "Save sound protocol", "Protocol name:")
        name = name.strip()
        if accepted and name:
            self.protocols[name] = spec
            if self.protocol.findText(name) < 0:
                self.protocol.addItem(name)
            self.protocol.setCurrentText(name)
            self.changed.emit()
            self.protocols_changed.emit()

    def _delete_protocol(self):
        name = self.protocol.currentText()
        if name in self.protocols:
            del self.protocols[name]
            self.protocol.removeItem(self.protocol.currentIndex())
            self.changed.emit()
            self.protocols_changed.emit()


STATE_COLORS = {"ITI": "#999999", "Lick": "#ffcc00", "Go": "#4caf50", "NoGo": "#2196f3",
    "Tone": "#2196f3", "CatchTrial": "#ab47bc", "Hit": "#00cc88", "Miss": "#ff9800",
    "FalseAlarm": "#f44336", "CorrectRejection": "#00bcd4", "CatchHit": "#e040fb", "CatchMiss": "#9575cd",
    "Penalty": "#ef5350", "ManualReward": "#ffffff"}


class BehavioralDashboard(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.counts = QtWidgets.QLabel("Task results")
        self.counts.setWordWrap(True)
        layout.addWidget(self.counts)
        self.tabs = QtWidgets.QTabWidget()
        self.raster = pg.PlotWidget(title=f"Trial states and licks · latest {RASTER_TRIAL_LIMIT} trials")
        self.raster.setLabel("bottom", "Time from ITI start", units="s")
        self.raster.setLabel("left", "Trial")
        self.raster.showGrid(x=True, y=False, alpha=0.15)
        self.raster.enableAutoRange(x=False, y=False)
        for axis_name in ("left", "bottom"):
            self.raster.getPlotItem().getAxis(axis_name).setCacheMode(
                QtWidgets.QGraphicsItem.DeviceCoordinateCache
            )
        self.raster.setToolTip("Each row starts at that trial's ITI (0 s). Colored bars show state duration; "
                               "short vertical bars mark transitions/outcomes. Yellow dots are licks.")
        # Keep the legend out of the data area, including very small dock panels.
        self.raster_legend_button = QtWidgets.QToolButton()
        self.raster_legend_button.setText("Legend")
        self.raster_legend_button.setToolTip("State colors; dots mark licks")
        self.raster_legend_button.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        legend = QtWidgets.QMenu(self.raster_legend_button)
        self.raster_legend_button.setMenu(legend)
        self.tabs.setCornerWidget(self.raster_legend_button, QtCore.Qt.TopRightCorner)
        self.state_items, self.event_items = {}, {}
        for name, color in STATE_COLORS.items():
            if name != "Lick":
                bar = pg.BarGraphItem(x0=[], x1=[], y=[], height=0.64, brush=color, pen=None)
                self.raster.addItem(bar)
                self.state_items[name] = bar
            marker = self.raster.plot([], [], pen=None, symbol="o" if name == "Lick" else "|",
                symbolSize=6 if name == "Lick" else 12, symbolBrush=color,
                symbolPen=pg.mkPen("#111111", width=0.8) if name == "Lick" else pg.mkPen(color, width=3))
            marker.setZValue(10 if name == "Lick" else 5)
            self.event_items[name] = marker
            swatch = QtGui.QPixmap(18, 18)
            swatch.fill(QtCore.Qt.transparent)
            painter = QtGui.QPainter(swatch)
            painter.setPen(QtCore.Qt.NoPen)
            painter.setBrush(QtGui.QColor(color))
            if name == "Lick":
                painter.drawEllipse(5, 5, 8, 8)
            else:
                painter.drawRect(1, 6, 16, 6)
            painter.end()
            legend.addAction(QtGui.QIcon(swatch), name)
        self.tabs.addTab(self.raster, "State raster")
        self.performance = pg.PlotWidget(title="Latest 20 Go + 20 NoGo · after 50 completed trials")
        self.performance.setLabel("bottom", "Completed trial")
        self.performance.setLabel("left", "Rate", units="%")
        self.performance.setYRange(0, 100)
        self.performance.addLegend(offset=(10, 10), colCount=3)
        self.hit = self.performance.plot(pen=pg.mkPen("#00cc88", width=2), name="Hit rate")
        self.fa = self.performance.plot(pen=pg.mkPen("#f44336", width=2), name="False-alarm rate")
        self.dview = pg.ViewBox()
        self.performance.showAxis("right")
        self.performance.setLabel("right", "d-prime")
        self.performance.scene().addItem(self.dview)
        self.performance.getAxis("right").linkToView(self.dview)
        self.dview.setXLink(self.performance.getViewBox())
        self.dprime = pg.PlotCurveItem(pen=pg.mkPen("#42a5f5", width=2))
        self.dview.addItem(self.dprime)
        self.performance.getPlotItem().legend.addItem(self.dprime, "d-prime")
        self.performance.getPlotItem().legend.anchor((0, 0), (0, 0), offset=(10, 10))
        self.performance.getViewBox().sigResized.connect(self._resize_dview)
        self.tabs.addTab(self.performance, "Performance")
        layout.addWidget(self.tabs)
        self.setMinimumSize(200, 160)
        self._last_key = None
        self._last_struct_key = None
        self._last_elapsed_bucket = None
        self._last_trials_ticks = None
        self._last_raster_xrange = None
        self._last_raster_yrange = None
        self._active_bar_state = None
        self._last_perf_key = None
        self._full_rebuild_count = 0

    def reset_cache(self):
        self._last_key = None
        self._last_struct_key = None
        self._last_elapsed_bucket = None
        self._last_trials_ticks = None
        self._last_raster_xrange = None
        self._last_raster_yrange = None
        self._active_bar_state = None
        self._last_perf_key = None

    def _resize_dview(self):
        self.dview.setGeometry(self.performance.getViewBox().sceneBoundingRect())
        self.dview.linkedViewChanged(self.performance.getViewBox(), self.dview.XAxis)

    def _update_raster_ranges(self, trials, max_x):
        if trials:
            y_lo = float(trials[0]) - 0.6
            y_hi = float(trials[-1]) + 0.6
        else:
            y_lo, y_hi = 0.0, 1.0
        y_range = (y_lo, y_hi)
        if y_range != self._last_raster_yrange:
            self.raster.setYRange(y_lo, y_hi, padding=0)
            self._last_raster_yrange = y_range
        x_hi = max(1.0, float(max_x) * 1.05)
        # Quantize upward to 0.5 s buckets to avoid rescaling every tick.
        x_hi_q = max(1.0, int(x_hi * 2.0 + 0.999999) / 2.0)
        x_range = (-0.2, x_hi_q)
        if x_range != self._last_raster_xrange:
            self.raster.setXRange(x_range[0], x_range[1], padding=0)
            self._last_raster_xrange = x_range

    def show_result(self, result):
        if self._last_key is None:
            self._last_struct_key = None
            self._last_elapsed_bucket = None
            self._active_bar_state = None
        states = result.get("states", [])
        bounds = result.get("trial_bounds", {})
        cur_trial = result.get("current_trial")
        cur_bound = bounds.get(cur_trial, bounds.get(str(cur_trial), {})) if cur_trial is not None else {}
        struct_key = (
            cur_trial,
            result.get("completed_trials"),
            result.get("manual_rewards"),
            len(states),
            tuple(states[-1].items()) if states else (),
            result.get("state"),
            tuple(result.get("counts", {}).items()),
            cur_bound.get("end") is not None if isinstance(cur_bound, dict) else False,
        )
        elapsed_raw = result.get("elapsed_s")
        elapsed_bucket = int(round(float(elapsed_raw) * 4.0)) if elapsed_raw is not None else None
        key = (struct_key, elapsed_bucket)
        if key == self._last_key:
            return
        self._last_key = key

        perf = result.get("performance", [])
        self.tabs.setTabVisible(1, result.get("program") == "gonogo" or bool(perf))
        perf_key = (len(perf), perf[-1].get("trial") if perf else None)
        if perf_key != self._last_perf_key:
            self._last_perf_key = perf_key
            self.set_performance(perf)

        # Fast-path: only elapsed_s advanced on an open active trial bar.
        if (
            struct_key == self._last_struct_key
            and self._active_bar_state is not None
            and elapsed_raw is not None
        ):
            state_name, trial_start, x0_list, x1_list, y_list, trials_list, prev_max_x = self._active_bar_state
            new_end = float(elapsed_raw) - float(trial_start)
            if new_end > x0_list[-1]:
                new_x1 = list(x1_list)
                new_x1[-1] = new_end
                self.state_items[state_name].setOpts(x0=x0_list, x1=new_x1, y=y_list)
                new_max = max(prev_max_x, new_end)
                self._active_bar_state = (state_name, trial_start, x0_list, new_x1, y_list, trials_list, new_max)
                self._update_raster_ranges(trials_list, new_max)
            self._last_elapsed_bucket = elapsed_bucket
            return

        self._last_struct_key = struct_key
        self._last_elapsed_bucket = elapsed_bucket
        self._full_rebuild_count += 1
        self.counts.setText(" | ".join(f"{k}: {v}" for k, v in result.get("counts", {}).items())
                           + f" | Manual rewards: {result.get('manual_rewards', 0)}")
        spans, points = raster_geometry(result)
        trials = sorted({trial for events in points.values() for _, trial in events})
        if trials != self._last_trials_ticks:
            self._last_trials_ticks = list(trials)
            self.raster.getAxis("left").setTicks([[(trial, str(int(trial))) for trial in trials]])
        max_x = 0.0
        for state, item in self.state_items.items():
            selected = spans.get(state, [])
            x0s = [s[0] for s in selected]
            x1s = [s[1] for s in selected]
            ys = [s[2] for s in selected]
            item.setOpts(x0=x0s, x1=x1s, y=ys)
            if x1s:
                local_max = max(x1s)
                if local_max > max_x:
                    max_x = local_max
        for state, item in self.event_items.items():
            selected = points.get(state, [])
            xs = [p[0] for p in selected]
            ys = [p[1] for p in selected]
            item.setData(xs, ys)
            if xs:
                local_max = max(xs)
                if local_max > max_x:
                    max_x = local_max
        self._update_raster_ranges(trials, max_x)

        # Cache metadata for fast active-bar growth without full raster rebuild.
        self._active_bar_state = None
        if trials and states and elapsed_raw is not None:
            latest_trial = trials[-1]
            latest_bound = bounds.get(latest_trial, bounds.get(str(latest_trial), {}))
            if not isinstance(latest_bound, dict) or latest_bound.get("end") is None:
                trial_events = [e for e in states if e.get("trial") == latest_trial]
                trial_start = (
                    latest_bound.get("start")
                    if isinstance(latest_bound, dict) and latest_bound.get("start") is not None
                    else next((e["t"] for e in trial_events if e.get("state") == "ITI"), None)
                )
                phases = [e for e in trial_events if e.get("state") not in ("Lick", "ManualReward")]
                if trial_start is not None and phases:
                    active_state = phases[-1].get("state")
                    if active_state in self.state_items:
                        selected = spans.get(active_state, [])
                        if selected and selected[-1][2] == latest_trial:
                            self._active_bar_state = (
                                active_state,
                                float(trial_start),
                                [s[0] for s in selected],
                                [s[1] for s in selected],
                                [s[2] for s in selected],
                                list(trials),
                                max_x,
                            )

    def set_performance(self, points):
        for item, key in ((self.hit, "hit_rate_pct"), (self.fa, "false_alarm_rate_pct"), (self.dprime, "d_prime")):
            valid = [p for p in points if p.get(key) not in (None, "")]
            item.setData([float(p["trial"]) for p in valid], [float(p[key]) for p in valid])
        self._resize_dview()

    def export_performance(self, result):
        if not result.get("performance_csv"):
            return
        import pyqtgraph.exporters
        with pathlib.Path(result["performance_csv"]).open(newline="", encoding="utf-8") as fh:
            points = list(csv.DictReader(fh))
        # A dedicated offscreen layout keeps exports readable even when the
        # live performance tab is hidden or the main window is very small.
        canvas = BehavioralDashboard()
        canvas.setAttribute(QtCore.Qt.WA_DontShowOnScreen)
        canvas.resize(1400, 720)
        canvas.tabs.setCurrentIndex(1)
        try:
            canvas.show()
            QtWidgets.QApplication.processEvents()
            canvas.set_performance(points)
            exporter = pg.exporters.ImageExporter(canvas.performance.getPlotItem())
            exporter.parameters()["width"] = 1400
            exporter.export(result["performance_png"])
        finally:
            canvas.close()
            canvas.deleteLater()
