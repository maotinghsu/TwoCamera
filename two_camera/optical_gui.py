"""Compact independent optical protocols for the scrollable task editor."""
import dataclasses
from PySide6 import QtWidgets

from .settings import (
    LED_MAX_VOLTAGE_V,
    LED_MIN_VOLTAGE_V,
    PulseTrainSettings,
    PwmBurstSettings,
    led_voltage_to_current_ma,
)


class OpticalChannelControls(QtWidgets.QGroupBox):
    def __init__(
        self,
        label: str,
        profile: PulseTrainSettings,
        *,
        adjustable_voltage: bool = False,
        hardware_pulse: bool = False,
        allow_hardware_pulse_toggle: bool = False,
        hardware_register_name: str = "PulseDOPort2",
    ):
        super().__init__(label)
        self.setCheckable(True)
        self.setChecked(profile.enabled)
        self.adjustable_voltage = adjustable_voltage
        self.hardware_pulse = bool(hardware_pulse)
        self._hardware_register_name = str(hardware_register_name or "PulseDOPort2")
        self._syncing = False
        form = QtWidgets.QFormLayout(self)
        form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
        self.timing_mode: QtWidgets.QComboBox | None = None
        if allow_hardware_pulse_toggle:
            self.timing_mode = QtWidgets.QComboBox()
            self.timing_mode.addItem(f"Hardware MCU ({self._hardware_register_name})", True)
            self.timing_mode.addItem("PC-timed", False)
            self.timing_mode.setCurrentIndex(self.timing_mode.findData(self.hardware_pulse))
            self.timing_mode.setToolTip(
                f"Hardware MCU times each pulse width on the Harp board ({self._hardware_register_name}, "
                "integer 1–60,000 ms; multi-pulse intervals remain PC-triggered). PC-timed uses host OutputSet/OutputClear (>= 2 ms width)."
            )
            self.timing_mode.currentIndexChanged.connect(self._on_timing_mode_changed)
        self.delay = self._number(0, 86_400, profile.delay_s, " s")
        if self.hardware_pulse:
            self.width = self._number(
                1,
                60_000,
                max(1, int(round(profile.width_ms))),
                " ms",
                decimals=0,
                step=1.0,
            )
            self.interval = self._number(0.003, 86_400, profile.interval_s, " s")
        else:
            self.width = self._number(2, 60_000, profile.width_ms, " ms")
            self.interval = self._number(0.004, 86_400, profile.interval_s, " s")
        self.frequency = QtWidgets.QDoubleSpinBox()
        self.frequency.setDecimals(2)
        self.frequency.setRange(0.01, 333.33 if self.hardware_pulse else 250.0)
        self.frequency.setSingleStep(1.0)
        self.frequency.setSuffix(" Hz")
        self.frequency.setValue(profile.frequency_hz)
        self.frequency.setToolTip("Pulse repetition frequency (updates Pulse interval).")
        self.duty_cycle = QtWidgets.QDoubleSpinBox()
        self.duty_cycle.setDecimals(1)
        self.duty_cycle.setRange(0.1, 99.9)
        self.duty_cycle.setSingleStep(5.0)
        self.duty_cycle.setSuffix(" %")
        self.duty_cycle.setValue(profile.duty_cycle_pct)
        self.duty_cycle.setToolTip("Pulse HIGH fraction per period (updates Pulse width while keeping >= 2 ms LOW).")
        self.count = QtWidgets.QSpinBox()
        self.count.setRange(1, 1_000_000)
        self.count.setValue(profile.pulse_count)
        self.voltage = QtWidgets.QDoubleSpinBox()
        self.voltage.setDecimals(2)
        self.voltage.setSingleStep(0.05)
        self.voltage.setRange(LED_MIN_VOLTAGE_V, LED_MAX_VOLTAGE_V)
        self.voltage.setValue(float(profile.voltage_v) if adjustable_voltage else 5.0)
        self._update_voltage_suffix(self.voltage.value())
        self.voltage.valueChanged.connect(self._update_voltage_suffix)
        if adjustable_voltage:
            self.voltage.setToolTip(
                "Target voltage across a 50 Ω shunt resistor between A (+) and K (-): "
                "0.10–5.00 V (2–100 mA constant-current DAC)."
            )
        else:
            self.voltage.setEnabled(False)
            self.voltage.setToolTip("Fixed 5.00 V CMOS/GPIO logic output.")
        self.test_button = QtWidgets.QPushButton(f"Test {label.split(' (', 1)[0]} pulse")
        rows: list[tuple[str, QtWidgets.QWidget]] = []
        if self.timing_mode is not None:
            rows.append(("Pulse timing", self.timing_mode))
        rows.extend([
            ("Trigger voltage (50 Ω)" if adjustable_voltage else "Trigger level", self.voltage),
            ("Delay from optical zero", self.delay),
            ("Frequency", self.frequency),
            ("Duty cycle", self.duty_cycle),
            ("Pulse width", self.width),
            ("Pulse interval", self.interval),
            ("Pulses per trial", self.count),
        ])
        for name, widget in rows:
            form.addRow(name, widget)
        form.addRow(self.test_button)
        self._apply_timing_mode_ui()
        self.frequency.valueChanged.connect(self._on_freq_or_duty_changed)
        self.duty_cycle.valueChanged.connect(self._on_freq_or_duty_changed)
        self.width.valueChanged.connect(self._on_width_or_interval_changed)
        self.interval.valueChanged.connect(self._on_width_or_interval_changed)
        self.count.valueChanged.connect(lambda count: self.interval.setEnabled(count > 1))
        self.interval.setEnabled(profile.pulse_count > 1)

    def _apply_timing_mode_ui(self) -> None:
        self._syncing = True
        try:
            width_val = float(self.width.value())
            interval_val = float(self.interval.value())
            if self.hardware_pulse:
                self.width.setDecimals(0)
                self.width.setRange(1, 60_000)
                self.width.setSingleStep(1.0)
                self.width.setValue(max(1, int(round(width_val))))
                self.interval.setRange(0.003, 86_400)
                self.frequency.setRange(0.01, 333.33)
                self.width.setToolTip(
                    f"Microcontroller hardware-timed pulse width ({self._hardware_register_name}, whole milliseconds 1–60,000 ms)."
                )
                self.interval.setToolTip(
                    "Requested onset-to-onset interval (PC-triggered); leave at least 2 ms LOW after each hardware pulse."
                )
                self.test_button.setToolTip(
                    "One immediate hardware-timed pulse at the displayed width; ignores train delay and count."
                )
            else:
                self.width.setDecimals(3)
                self.width.setRange(2, 60_000)
                self.width.setSingleStep(1.0)
                self.width.setValue(max(2.0, width_val))
                self.interval.setRange(0.004, 86_400)
                self.interval.setValue(max(0.004, interval_val))
                self.frequency.setRange(0.01, 250.0)
                self.width.setToolTip("PC-timed pulse width (2–60,000 ms).")
                self.interval.setToolTip(
                    "Requested onset-to-onset interval; leave at least 2 ms LOW. Late commands extend the train."
                )
                self.test_button.setToolTip(
                    "One immediate pulse at the displayed width and voltage; ignores train delay and count."
                )
            resolved_interval = float(self.interval.value())
            resolved_width = float(self.width.value())
            self.frequency.setValue(round(1.0 / resolved_interval, 2))
            self.duty_cycle.setValue(
                round(min(99.9, max(0.1, (resolved_width / 1000.0) / resolved_interval * 100.0)), 1)
            )
        finally:
            self._syncing = False

    def _on_timing_mode_changed(self, *_args) -> None:
        if self.timing_mode is None:
            return
        self.hardware_pulse = bool(self.timing_mode.currentData())
        self._apply_timing_mode_ui()

    def set_hardware_pulse(self, enabled: bool) -> None:
        flag = bool(enabled)
        if self.timing_mode is not None:
            idx = self.timing_mode.findData(flag)
            if idx >= 0 and self.timing_mode.currentIndex() != idx:
                self.timing_mode.setCurrentIndex(idx)
                return
        self.hardware_pulse = flag
        self._apply_timing_mode_ui()

    def _on_freq_or_duty_changed(self, *_args) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            freq = max(0.01, float(self.frequency.value()))
            duty = min(99.9, max(0.1, float(self.duty_cycle.value())))
            min_interval = 0.003 if self.hardware_pulse else 0.004
            interval_s = max(min_interval, round(1.0 / freq, 6))
            min_width_ms = 1.0 if self.hardware_pulse else 2.0
            max_width_ms = max(min_width_ms, (interval_s - 0.002) * 1000.0)
            if self.hardware_pulse:
                max_hw_ms = max(1, int(max_width_ms + 1e-9))
                width_ms = float(
                    min(max_hw_ms, max(1, int(round(interval_s * 1000.0 * (duty / 100.0)))))
                )
            else:
                width_ms = min(max_width_ms, max(2.0, round(interval_s * 1000.0 * (duty / 100.0), 3)))
            self.interval.setValue(interval_s)
            self.width.setValue(width_ms)
        finally:
            self._syncing = False

    def _on_width_or_interval_changed(self, *_args) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            min_interval = 0.003 if self.hardware_pulse else 0.004
            min_width_ms = 1.0 if self.hardware_pulse else 2.0
            interval_s = max(min_interval, float(self.interval.value()))
            width_ms = max(min_width_ms, float(self.width.value()))
            self.frequency.setValue(round(1.0 / interval_s, 2))
            self.duty_cycle.setValue(round(min(99.9, max(0.1, (width_ms / 1000.0) / interval_s * 100.0)), 1))
        finally:
            self._syncing = False

    def _update_voltage_suffix(self, val: float) -> None:
        if self.adjustable_voltage:
            self.voltage.setSuffix(f" V ({led_voltage_to_current_ma(val)} mA @ 50 Ω)")
        else:
            self.voltage.setSuffix(" V (fixed TTL)")

    @staticmethod
    def _number(low, high, value, suffix, *, decimals: int = 3, step: float | None = None):
        widget = QtWidgets.QDoubleSpinBox()
        widget.setDecimals(decimals)
        widget.setRange(low, high)
        if step is not None:
            widget.setSingleStep(step)
        widget.setSuffix(suffix)
        widget.setValue(value)
        return widget

    def value(self):
        width_ms = float(int(round(self.width.value()))) if self.hardware_pulse else self.width.value()
        return PulseTrainSettings(
            enabled=self.isChecked(),
            delay_s=self.delay.value(),
            width_ms=width_ms,
            interval_s=self.interval.value(),
            pulse_count=self.count.value(),
            voltage_v=float(self.voltage.value()) if self.adjustable_voltage else 5.0,
        )


class OpticalPwmBurstControls(QtWidgets.QGroupBox):
    """Controls for 100% hardware-timed finite PWM bursts on secondary Harp DO0–DO3."""

    def __init__(
        self,
        profile: PwmBurstSettings,
        *,
        channel_label: str = "B2 DO2",
        shared_port_edit: QtWidgets.QLineEdit | None = None,
    ):
        super().__init__(f"{channel_label} (Hardware PWM Burst)")
        self._channel_label = channel_label
        self._owns_port_row = shared_port_edit is None
        self.setCheckable(True)
        self.setChecked(profile.enabled)
        form = QtWidgets.QFormLayout(self)
        form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
        if shared_port_edit is None:
            self.port = QtWidgets.QLineEdit(profile.port or "COM6")
            self.port.setPlaceholderText("COM6")
            self.port.setMaximumWidth(110)
            self.port.setToolTip(f"Secondary Harp Behavior COM port dedicated to {channel_label} hardware PWM bursts.")
        else:
            self.port = shared_port_edit
        self.delay = OpticalChannelControls._number(0, 86_400, profile.delay_s, " s")
        self.delay.setToolTip(f"Delay from optical zero before triggering the {channel_label} hardware PWM burst.")
        self.frequency = QtWidgets.QSpinBox()
        self.frequency.setRange(1, 500)
        self.frequency.setSingleStep(1)
        self.frequency.setSuffix(" Hz")
        self.frequency.setValue(int(profile.frequency_hz))
        self.frequency.setToolTip(f"On-board PWM frequency on {channel_label} (1–500 Hz).")
        self.duty_cycle = QtWidgets.QSpinBox()
        self.duty_cycle.setRange(1, 99)
        self.duty_cycle.setSingleStep(1)
        self.duty_cycle.setSuffix(" %")
        self.duty_cycle.setValue(int(profile.duty_cycle_pct))
        self.duty_cycle.setToolTip("On-board PWM duty cycle percentage (1–99%).")
        self.count = QtWidgets.QSpinBox()
        self.count.setRange(1, 1_000_000)
        self.count.setValue(int(profile.pulse_count))
        self.count.setToolTip(f"Number of pulses in the finite hardware burst on {channel_label}.")
        self.computed_summary = QtWidgets.QLabel("")
        self.computed_summary.setWordWrap(True)
        self.test_button = QtWidgets.QPushButton(f"Test {channel_label} PWM")
        self.test_button.setToolTip(f"Send one immediate finite PWM burst on {channel_label} using the displayed settings.")
        rows: list[tuple[str, QtWidgets.QWidget]] = []
        if self._owns_port_row:
            rows.append(("Secondary COM port", self.port))
        rows.extend([
            ("Delay from optical zero", self.delay),
            ("Frequency", self.frequency),
            ("Duty cycle", self.duty_cycle),
            ("Pulses per trial", self.count),
            ("Computed burst", self.computed_summary),
        ])
        for name, widget in rows:
            form.addRow(name, widget)
        form.addRow(self.test_button)
        self.port.textChanged.connect(self._update_summary)
        self.frequency.valueChanged.connect(self._update_summary)
        self.duty_cycle.valueChanged.connect(self._update_summary)
        self.count.valueChanged.connect(self._update_summary)
        self._update_summary()

    def _update_summary(self, *_args) -> None:
        settings = self.value()
        errors = dataclasses.replace(settings, enabled=True).validate(self._channel_label)
        summary = (
            f"{settings.width_ms:.2f} ms ON / {settings.low_ms:.2f} ms OFF · "
            f"{settings.period_ms:.2f} ms period · {settings.burst_ms} ms MCU burst"
        )
        if errors:
            self.computed_summary.setText(f"{summary} ({errors[0]})")
        else:
            self.computed_summary.setText(summary)

    def value(self) -> PwmBurstSettings:
        return PwmBurstSettings(
            enabled=self.isChecked(),
            port=self.port.text().strip(),
            delay_s=self.delay.value(),
            frequency_hz=self.frequency.value(),
            duty_cycle_pct=self.duty_cycle.value(),
            pulse_count=self.count.value(),
        )
