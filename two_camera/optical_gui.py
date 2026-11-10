"""Compact independent optical protocols for the scrollable task editor."""
from PySide6 import QtWidgets

from .settings import PulseTrainSettings


class OpticalChannelControls(QtWidgets.QGroupBox):
    def __init__(self, label: str, profile: PulseTrainSettings):
        super().__init__(label)
        self.setCheckable(True)
        self.setChecked(profile.enabled)
        form = QtWidgets.QFormLayout(self)
        form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
        self.delay = self._number(0, 86_400, profile.delay_s, " s")
        self.width = self._number(2, 60_000, profile.width_ms, " ms")
        self.interval = self._number(0.004, 86_400, profile.interval_s, " s")
        self.count = QtWidgets.QSpinBox()
        self.count.setRange(1, 1_000_000)
        self.count.setValue(profile.pulse_count)
        self.interval.setToolTip("Requested onset-to-onset interval; leave at least 2 ms LOW. Late commands extend the train.")
        self.test_button = QtWidgets.QPushButton(f"Test {label} pulse")
        self.test_button.setToolTip("One immediate pulse at the displayed width; ignores train delay and count.")
        for name, widget in (("Delay from optical zero", self.delay), ("Pulse width", self.width),
                             ("Pulse interval", self.interval), ("Pulses per trial", self.count)):
            form.addRow(name, widget)
        form.addRow(self.test_button)
        self.count.valueChanged.connect(lambda count: self.interval.setEnabled(count > 1))
        self.interval.setEnabled(profile.pulse_count > 1)

    @staticmethod
    def _number(low, high, value, suffix):
        widget = QtWidgets.QDoubleSpinBox()
        widget.setDecimals(3)
        widget.setRange(low, high)
        widget.setSuffix(suffix)
        widget.setValue(value)
        return widget

    def value(self):
        return PulseTrainSettings(enabled=self.isChecked(), delay_s=self.delay.value(),
            width_ms=self.width.value(), interval_s=self.interval.value(), pulse_count=self.count.value())
