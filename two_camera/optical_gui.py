"""Compact independent optical protocols for the scrollable task editor."""
from PySide6 import QtWidgets

from .settings import (
    LED_MAX_VOLTAGE_V,
    LED_MIN_VOLTAGE_V,
    PulseTrainSettings,
    led_voltage_to_current_ma,
)


class OpticalChannelControls(QtWidgets.QGroupBox):
    def __init__(self, label: str, profile: PulseTrainSettings, *, adjustable_voltage: bool = False):
        super().__init__(label)
        self.setCheckable(True)
        self.setChecked(profile.enabled)
        self.adjustable_voltage = adjustable_voltage
        self._syncing = False
        form = QtWidgets.QFormLayout(self)
        form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
        self.delay = self._number(0, 86_400, profile.delay_s, " s")
        self.width = self._number(2, 60_000, profile.width_ms, " ms")
        self.interval = self._number(0.004, 86_400, profile.interval_s, " s")
        self.frequency = QtWidgets.QDoubleSpinBox()
        self.frequency.setDecimals(2)
        self.frequency.setRange(0.01, 250.0)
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
        self.interval.setToolTip("Requested onset-to-onset interval; leave at least 2 ms LOW. Late commands extend the train.")
        self.test_button = QtWidgets.QPushButton(f"Test {label.split(' (', 1)[0]} pulse")
        self.test_button.setToolTip("One immediate pulse at the displayed width and voltage; ignores train delay and count.")
        for name, widget in (
            ("Trigger voltage (50 Ω)" if adjustable_voltage else "Trigger level", self.voltage),
            ("Delay from optical zero", self.delay),
            ("Frequency", self.frequency),
            ("Duty cycle", self.duty_cycle),
            ("Pulse width", self.width),
            ("Pulse interval", self.interval),
            ("Pulses per trial", self.count),
        ):
            form.addRow(name, widget)
        form.addRow(self.test_button)
        self.frequency.valueChanged.connect(self._on_freq_or_duty_changed)
        self.duty_cycle.valueChanged.connect(self._on_freq_or_duty_changed)
        self.width.valueChanged.connect(self._on_width_or_interval_changed)
        self.interval.valueChanged.connect(self._on_width_or_interval_changed)
        self.count.valueChanged.connect(lambda count: self.interval.setEnabled(count > 1))
        self.interval.setEnabled(profile.pulse_count > 1)

    def _on_freq_or_duty_changed(self, *_args) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            freq = max(0.01, float(self.frequency.value()))
            duty = min(99.9, max(0.1, float(self.duty_cycle.value())))
            interval_s = max(0.004, round(1.0 / freq, 6))
            max_width_ms = max(2.0, (interval_s - 0.002) * 1000.0)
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
            interval_s = max(0.004, float(self.interval.value()))
            width_ms = max(2.0, float(self.width.value()))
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
    def _number(low, high, value, suffix):
        widget = QtWidgets.QDoubleSpinBox()
        widget.setDecimals(3)
        widget.setRange(low, high)
        widget.setSuffix(suffix)
        widget.setValue(value)
        return widget

    def value(self):
        return PulseTrainSettings(
            enabled=self.isChecked(),
            delay_s=self.delay.value(),
            width_ms=self.width.value(),
            interval_s=self.interval.value(),
            pulse_count=self.count.value(),
            voltage_v=float(self.voltage.value()) if self.adjustable_voltage else 5.0,
        )
