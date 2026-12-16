"""Unit, GUI, and simulated-hardware tests for Taskdesigner integration."""

from __future__ import annotations

import csv
import dataclasses
import json
import os
import struct
import threading
import time
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6 import QtCore, QtGui, QtWidgets

import two_camera.gui as gui_mod
from two_camera.cameras import SpinnakerRecorder
from two_camera.controller import ControllerState, RecordingController
from two_camera.gui import MainWindow
from two_camera.harp import HarpCameraController, Reg
from two_camera.settings import (
    CameraSettings,
    PROGRAM_LABELS,
    RecorderSettings,
    VIDEO_ENCODER_FMP4_AVI,
    load_settings,
    save_settings,
)
from two_camera.sound import SoundCard
from two_camera.taskdesigner import (
    ALL_BOARD_PORTS,
    DO3_MODE_MARKERS,
    DO3_MODE_MIRROR_REWARD,
    SECONDARY_REGISTERABLE_PORTS,
    CustomTaskDefinition,
    TaskStep,
    TaskTrialType,
    describe_task_port_mapping,
    get_port_capability,
    load_task_file,
    probe_harp_port,
    save_task_file,
    scan_connected_harp_boards,
    template_from_program,
)
from two_camera.taskdesigner_gui import (
    StartupPromptDialog,
    TaskdesignerDialog,
    prompt_taskdesigner_on_startup,
)
from .test_behavioral import TaskSoundWire, TaskWire
from .test_cameras import FakeCamera, FakeCv2, FakeImage, FakePySpin
from two_camera.taskdesigner import (
    ALL_REGISTERABLE_PORTS,
    allowed_channels_for_kind,
    allowed_step_kinds_for_ports,
    scaffold_task_from_registered_ports,
)
from .test_controller import FakeCapture, FakeHarp, wait_state
from .test_harp import timestamped_analog_event, timestamped_camera_event, wait_until
from .test_programs import controller_for, finished, rows


def _qt_app() -> QtWidgets.QApplication:
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    if not QtGui.QFontDatabase.families():
        font_path = "C:/Windows/Fonts/arial.ttf"
        if os.path.exists(font_path):
            QtGui.QFontDatabase.addApplicationFont(font_path)
            app.setFont(QtGui.QFont("Arial", 9))
    return app


def test_templates_for_starter_and_all_seven_programs_validate():
    settings = RecorderSettings()
    keys = ["starter", *PROGRAM_LABELS.keys()]
    seen_ids = set()
    for key in keys:
        task = template_from_program(key, settings)
        assert task.validate() == [], f"Template {key} failed validation"
        assert task.id not in seen_ids
        seen_ids.add(task.id)


def test_prototype_task_and_sounds_json_import_and_settings_persistence(tmp_path):
    sounds_path = tmp_path / "sounds.json"
    sounds_path.write_text(
        json.dumps([{"id": "cue", "slot": 29}, {"id": "nogo_tone", "slot": 30}]),
        encoding="utf-8",
    )
    task_path = tmp_path / "task.json"
    proto_task = {
        "schema_version": 1,
        "id": "proto_gonogo",
        "name": "Prototype GoNoGo",
        "trials": 6,
        "seed": 7,
        "post_trial_s": 1.5,
        "trial_order": "Fixed",
        "steps": [
            {"id": "s1", "name": "Cue", "kind": "Play sound", "sound_id": "cue", "duration_ms": 100},
            {"id": "s2", "name": "Wait lick", "kind": "Await response", "duration_ms": 500},
            {"id": "s3", "name": "Branch", "kind": "Branch", "true_target": "s4", "false_target": "s5"},
            {"id": "s4", "name": "Drop", "kind": "Reward", "output": "Reward pump", "duration_ms": 35},
            {"id": "s5", "name": "ITI", "kind": "Wait", "duration_ms": 200},
        ],
        "trial_types": [
            {"name": "Go", "weight": 1.0, "overrides": {}},
            {"name": "NoGo", "weight": 1.0, "overrides": {"s1": {"sound_id": "nogo_tone"}}},
        ],
    }
    task_path.write_text(json.dumps(proto_task), encoding="utf-8")

    loaded = load_task_file(task_path)
    assert loaded.validate() == []
    assert loaded.steps[0].sound_slot == 29
    assert loaded.steps[3].output == "P0"
    assert loaded.trial_types[1].overrides["s1"]["sound_slot"] == 30
    assert loaded.uses_sound
    assert loaded.requires_piezo

    exported_path = tmp_path / "exported_task.json"
    save_task_file(exported_path, loaded)
    reloaded = load_task_file(exported_path)
    assert reloaded.steps == loaded.steps

    settings_path = tmp_path / "settings.json"
    settings = RecorderSettings(
        program=loaded.program_key,
        custom_tasks={loaded.id: loaded},
    )
    assert settings.is_custom_task
    assert settings.is_trial_program
    assert settings.active_custom_task == loaded
    assert settings.program_label == "Task: Prototype GoNoGo"
    assert settings.validate() == []

    save_settings(settings, settings_path)
    restored = load_settings(settings_path)
    assert restored.program == loaded.program_key
    assert loaded.id in restored.custom_tasks
    assert restored.custom_tasks[loaded.id].steps[0].sound_slot == 29


def test_startup_prompt_dialog_and_main_routing(tmp_path, monkeypatch):
    app = _qt_app()

    # Drive StartupPromptDialog for each button choice
    for attr, expected in (
        ("open_taskdesigner_button", "taskdesigner"),
        ("open_recorder_button", "recorder"),
        ("cancel_button", "cancel"),
    ):
        dlg = StartupPromptDialog(task_count=2)
        QtCore.QTimer.singleShot(0, getattr(dlg, attr).click)
        dlg.exec()
        assert dlg.choice == expected

    # Verify main(prompt_startup=True) cancels cleanly when user picks cancel
    monkeypatch.setattr(gui_mod, "config_path", lambda: tmp_path / "settings.json")
    monkeypatch.setattr(gui_mod, "prompt_taskdesigner_on_startup", lambda **_kw: "cancel")
    assert gui_mod.main(argv=[], prompt_startup=True) == 0
    app.processEvents()


def test_taskdesigner_dialog_editing_undo_and_mainwindow_persistence(tmp_path):
    app = _qt_app()
    base = RecorderSettings(data_root=str(tmp_path))
    dialog = TaskdesignerDialog(base)
    dialog.show()
    app.processEvents()

    # Load from TwoCamera program template
    dialog.load_template("sound")
    app.processEvents()
    assert dialog.current_task().uses_sound

    # Register P2 DO in Step 1 so Optical train is enabled in Step 2, then edit step & test Undo/Redo
    dialog._port_cards["P2 DO"].click()
    app.processEvents()
    before_steps = len(dialog.current_task().steps)
    dialog._add_kind_combo.setCurrentText("Optical train")
    dialog._add_step()
    app.processEvents()
    assert len(dialog.current_task().steps) == before_steps + 1
    assert "p2_do" in dialog.current_task().used_channels

    dialog.undo()
    app.processEvents()
    assert len(dialog.current_task().steps) == before_steps

    dialog.redo()
    app.processEvents()
    assert len(dialog.current_task().steps) == before_steps + 1

    # Add condition + override
    dialog._add_trial_type()
    dialog._ov_step_combo.setCurrentIndex(0)
    dialog._ov_param_combo.setCurrentText("duration_ms")
    dialog._ov_value_edit.setText("250")
    dialog._set_override()
    assert dialog.current_task().trial_types[-1].overrides

    # Save and verify MainWindow displays & persists the custom task
    dialog._save_and_use()
    updated = dialog.updated_settings(select_current=True)
    assert updated.is_custom_task
    assert updated.validate() == []

    controller = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp)
    settings_file = tmp_path / "settings.json"
    window = MainWindow(
        controller=controller,
        initial_settings=updated,
        settings_path=settings_file,
        layout_path_override=tmp_path / "layout.json",
    )
    window.show()
    app.processEvents()

    assert window._program.currentData() == updated.program
    assert not window._custom_task_box.isHidden()
    assert window._duration_widget.isHidden()
    assert not window._docks["task_results"].isHidden()

    # Locking while active state
    window._apply_state(ControllerState.RECORDING)
    assert not window._open_taskdesigner_button.isEnabled()
    assert not window._custom_task_box.isEnabled()
    assert not window._taskdesigner_menu_action.isEnabled()
    window._apply_state(ControllerState.IDLE)

    window.close()
    restored = load_settings(settings_file)
    assert restored.program == updated.program
    assert updated.active_custom_task.id in restored.custom_tasks


def test_custom_task_end_to_end_simulated_hardware(tmp_path):
    sound_wire = TaskSoundWire()
    harp_wire = TaskWire(sound_wire, lick=True)

    task = CustomTaskDefinition(
        id="e2e_custom",
        name="E2E Custom Go Reward",
        trials=2,
        seed=1,
        post_trial_s=0.03,
        do3_enabled=True,
        do3_mode=DO3_MODE_MARKERS,
        do3_pulse_width_ms=10,
        do3_interval_s=0.1,
        lick_threshold_v=0.1,
        lick_debounce_ms=5.0,
        steps=(
            TaskStep(id="cue", name="Play cue", kind="Play sound", sound_slot=29, sound_id="cue", duration_ms=15.0),
            TaskStep(id="resp", name="Wait lick", kind="Await response", duration_ms=80.0),
            TaskStep(id="branch", name="Hit?", kind="Branch", true_target="rew", false_target="ttl"),
            TaskStep(id="rew", name="Reward", kind="Reward", output="P0", duration_ms=15.0),
            TaskStep(id="ttl", name="Marker pulse", kind="TTL pulse", output="P1", duration_ms=10.0, pulse_count=1, interval_ms=30.0),
            TaskStep(id="mark", name="Mark trial", kind="Marker"),
            TaskStep(id="iti", name="ITI", kind="Wait", duration_ms=20.0),
        ),
        trial_types=(TaskTrialType(name="Go", weight=1.0),),
    )

    base = RecorderSettings(
        data_root=str(tmp_path),
        subject_id="custom_mouse",
        session_name="run1",
        program=task.program_key,
        custom_tasks={task.id: task},
    )
    settings = dataclasses.replace(
        base,
        cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras),
    )

    reward_sound = TaskSoundWire()
    reward_ctrl, reward_sound_ports = controller_for(TaskWire(reward_sound, lick=False), reward_sound)
    try:
        assert reward_ctrl.test_reward(settings)
        wait_state(reward_ctrl, ControllerState.IDLE)
        assert reward_sound_ports == []
    finally:
        reward_ctrl.shutdown()

    controller, sound_ports = controller_for(harp_wire, sound_wire)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.IDLE, timeout=10.0)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "completed", summary
        assert sound_ports == ["COM3"]

        assert (folder / "custom_task.json").exists()
        assert (folder / "TaskEvents.csv").exists()
        assert (folder / "StateTransitions.csv").exists()
        assert (folder / "SoundPlayback.csv").exists()
        assert (folder / "P1Pulses.csv").exists()
        assert (folder / "PiezoTrace.csv").exists()

        trial_rows = rows(folder / "Trials.csv")
        assert len(trial_rows) == 2
        assert all(r["status"] == "completed" for r in trial_rows)

        event_rows = rows(folder / "TaskEvents.csv")
        assert any(r["event_kind"] == "SoundCommand" for r in event_rows)
        assert any(r["event_kind"] == "ResponseHit" for r in event_rows)
        assert any(r["event_kind"] == "RewardCommand" for r in event_rows)
        assert any(r["event_kind"] == "Marker" for r in event_rows)
        assert summary["p0"]["pulse_total"] >= 2
        assert summary["do3"]["pulse_total"] >= 1
        assert summary["p1"]["pulse_total"] == 2
        assert summary["trials"]["completed_trials"] == 2
    finally:
        controller.shutdown()


def test_custom_task_optical_repeat_finish_and_manual_reward(tmp_path):
    sound_wire = TaskSoundWire()
    harp_wire = TaskWire(sound_wire, lick=False)

    task = CustomTaskDefinition(
        id="opt_repeat",
        name="Optical + Repeat + Manual",
        trials=4,
        seed=2,
        post_trial_s=0.02,
        do3_enabled=False,
        steps=(
            TaskStep(id="opt", name="Blue LED", kind="Optical train", output="P2 DO", duration_ms=5.0, pulse_count=2, interval_ms=15.0),
            TaskStep(id="wait1", name="Wait", kind="Wait", duration_ms=25.0),
            TaskStep(id="rep", name="Loop wait", kind="Repeat", repeat_target="wait1", repeat_count=2),
        ),
    )

    base = RecorderSettings(
        data_root=str(tmp_path),
        subject_id="opt_mouse",
        session_name="opt1",
        program=task.program_key,
        custom_tasks={task.id: task},
    )
    settings = dataclasses.replace(
        base,
        cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras),
    )

    controller, sound_ports = controller_for(harp_wire, sound_wire)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING)
        for _ in range(50):
            if controller.manual_reward():
                break
            time.sleep(0.01)
        else:
            raise AssertionError("manual_reward did not become ready")
        assert controller.finish_current_trial()
        wait_state(controller, ControllerState.IDLE, timeout=10.0)
        folder, summary = finished(tmp_path)
        assert sound_ports == []
        assert summary["result"] == "completed", summary
        assert summary["trials"]["completed_trials"] >= 1
        assert summary["trials"]["completed_trials"] < 4
        assert summary["trials"]["manual_rewards"] == 1
        assert (folder / "P2DOPulses.csv").exists()
        assert summary["p2_do"]["pulse_total"] >= 2
    finally:
        controller.shutdown()


def test_wait_prolong_on_lick_and_gonogo_roles_and_catch(tmp_path):
    """Test ITI Wait prolongation, Go/NoGo/Catch per-condition flows, Penalty, and Performance."""
    _qt_app()

    # 1. Verify gonogo template generates Go, NoGo (with Penalty), and Catch conditions
    tpl = template_from_program("gonogo", RecorderSettings())
    assert tpl.validate() == []
    by_name = {tt.name: tt for tt in tpl.trial_types}
    assert set(by_name) == {"Go", "NoGo", "Catch"}
    assert by_name["Go"].role == "go"
    assert by_name["NoGo"].role == "nogo"
    assert by_name["Catch"].role == "catch"
    assert by_name["Go"].steps[0].prolong_on_lick is True
    assert any(step.name == "Penalty timeout" and step.kind == "Wait" for step in by_name["NoGo"].steps)
    assert any(step.sound_slot == 31 for step in by_name["Catch"].steps if step.kind == "Play sound")

    # 2. Verify Wait prolongation + Go Hit + NoGo FalseAlarm/Penalty + CatchHit execution
    class AllCueSoundWire(TaskSoundWire):
        def write(self, data):
            raw = bytes(data)
            res = super().write(raw)
            if len(raw) >= 7 and raw[2] == 32 and int.from_bytes(raw[5:7], "little") in (29, 30, 31):
                self.last_cue = time.perf_counter()
            return res

    sound_wire = AllCueSoundWire()

    class EarlyLickWire(TaskWire):
        def __init__(self, sound):
            super().__init__(sound, lick=True)
            self._active_at = 0.0

        def _feed(self):
            origin = time.perf_counter()
            while not self.ending.wait(0.001):
                if self.streaming and any(f[2] == 10 for f in self.writes):
                    now = time.perf_counter()
                    if not self._active_at:
                        self._active_at = now
                    ticks = int((now - origin) / 32e-6)
                    dt = now - self._active_at
                    iti_lick = (self.sound.last_cue <= 0) and ((0.10 < dt < 0.14) or (0.22 < dt < 0.26))
                    cue_lick = self.lick and 0.13 < now - self.sound.last_cue < 0.20
                    high = iti_lick or cue_lick
                    from .test_harp import timestamped_analog_event

                    self.push(timestamped_analog_event(ticks // 31250, ticks % 31250, (320 if high else 0, 10, -10)))

    harp_wire = EarlyLickWire(sound_wire)
    iti_step = TaskStep(
        id="iti",
        name="ITI",
        kind="Wait",
        duration_ms=220.0,
        prolong_on_lick=True,
        prolong_min_ms=90.0,
        prolong_max_ms=90.0,
        prolong_window_ms=220.0,
    )
    task = CustomTaskDefinition(
        id="gonogo_sim",
        name="Go/NoGo + Catch Sim",
        trials=3,
        trial_order="Fixed",
        randomize_seed=True,
        do3_mode=DO3_MODE_MARKERS,
        do3_pulse_width_ms=10,
        do3_interval_s=0.2,
        post_trial_s=0.05,
        lick_threshold_v=0.1,
        lick_debounce_ms=20.0,
        steps=(iti_step,),
        trial_types=(
            TaskTrialType(
                name="Go",
                role="go",
                weight=1.0,
                steps=(
                    iti_step,
                    TaskStep(id="g_cue", name="Go tone", kind="Play sound", sound_slot=29, duration_ms=120.0),
                    TaskStep(id="g_resp", name="Go resp", kind="Await response", duration_ms=160.0),
                    TaskStep(id="g_br", name="Branch", kind="Branch", true_target="g_rew", false_target="g_end"),
                    TaskStep(id="g_rew", name="Reward", kind="Reward", output="P0", duration_ms=20.0),
                    TaskStep(id="g_end", name="Done", kind="Marker"),
                ),
            ),
            TaskTrialType(
                name="NoGo",
                role="nogo",
                weight=1.0,
                steps=(
                    iti_step,
                    TaskStep(id="n_cue", name="NoGo tone", kind="Play sound", sound_slot=30, duration_ms=120.0),
                    TaskStep(id="n_resp", name="NoGo resp", kind="Await response", duration_ms=160.0),
                    TaskStep(id="n_br", name="Branch", kind="Branch", true_target="n_pen", false_target="n_end"),
                    TaskStep(id="n_pen", name="Penalty timeout", kind="Wait", duration_ms=70.0),
                    TaskStep(id="n_end", name="Done", kind="Marker"),
                ),
            ),
            TaskTrialType(
                name="Catch",
                role="catch",
                weight=1.0,
                steps=(
                    iti_step,
                    TaskStep(id="c_align", name="Catch align", kind="Play sound", sound_slot=31, duration_ms=120.0),
                    TaskStep(id="c_resp", name="Catch resp", kind="Await response", duration_ms=160.0),
                ),
            ),
        ),
    )

    base = RecorderSettings(
        data_root=str(tmp_path),
        subject_id="gng_mouse",
        session_name="gng1",
        program=task.program_key,
        custom_tasks={task.id: task},
    )
    settings = dataclasses.replace(
        base,
        cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras),
    )
    controller, _ = controller_for(harp_wire, sound_wire)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.RECORDING)
        wait_state(controller, ControllerState.IDLE, timeout=12.0)

        folder, summary = finished(tmp_path)
        assert summary["result"] == "completed", summary
        counts = summary["trials"]["counts"]
        assert counts.get("Hit", 0) == 1
        assert counts.get("FalseAlarm", 0) == 1
        assert counts.get("CatchHit", 0) == 1
        assert summary["trials"]["rewards"] == 1
        assert len(summary["trials"]["performance"]) == 3
        assert (folder / "performance_metrics.csv").exists()

        states = [row["state_id"] for row in rows(folder / "StateTransitions.csv")]
        assert {"ITI", "Go", "Hit", "NoGo", "FalseAlarm", "Penalty", "CatchTrial", "CatchHit"} <= set(states)

        events = rows(folder / "TaskEvents.csv")
        assert any(r["event_kind"] == "WaitProlonged" for r in events)
        assert any(r["event_kind"] == "SessionSeed" and r["value"] == "random" for r in events)
    finally:
        controller.shutdown()


def test_harp_port_scanner_and_port_function_mapping():
    """Test read-only Harp port probing, pin/function mapping, and Taskdesigner GUI controls."""
    _qt_app()

    def _reply_frame(addr: int, pt: int, payload: bytes) -> bytes:
        body = bytes([0x01, 4 + len(payload), addr, 0xFF, pt]) + payload
        return body + bytes([sum(body) & 0xFF])

    fake_registers = {
        "COM5": {0: struct.pack("<H", 1216), 6: bytes([2]), 7: bytes([5]), 13: struct.pack("<H", 101)},
        "COM7": {0: struct.pack("<H", 1216), 6: bytes([3]), 7: bytes([4]), 13: struct.pack("<H", 202)},
        "COM3": {0: struct.pack("<H", 1280), 6: bytes([2]), 7: bytes([0]), 13: struct.pack("<H", 303)},
    }

    class FakeProbeSerial:
        def __init__(self, port, **_kwargs):
            if port == "COM9":
                raise PermissionError("Port in use")
            self.port = port
            self.rx = bytearray()

        @property
        def in_waiting(self):
            return len(self.rx)

        def reset_input_buffer(self):
            self.rx.clear()

        def write(self, data: bytes):
            if self.port not in fake_registers or len(data) < 5:
                return
            addr = data[2]
            pt = data[4]
            payload = fake_registers[self.port].get(addr)
            if payload is not None:
                self.rx.extend(_reply_frame(addr, pt, payload))

        def read(self, n: int) -> bytes:
            out = bytes(self.rx[:n])
            del self.rx[:n]
            return out

        def close(self):
            pass

    ports_provider = lambda: [
        types.SimpleNamespace(device="COM3", description="Harp Sound Card", serial_number="SC-3"),
        types.SimpleNamespace(device="COM5", description="Harp Behavior", serial_number="HB-5"),
        types.SimpleNamespace(device="COM7", description="Harp Behavior 2", serial_number="HB-7"),
        types.SimpleNamespace(device="COM9", description="Busy port", serial_number="B-9"),
    ]
    scanned = scan_connected_harp_boards(serial_factory=FakeProbeSerial, ports_provider=ports_provider)
    by_port = {b["port"]: b for b in scanned}
    assert by_port["COM3"]["who_am_i"] == 1280
    assert by_port["COM3"]["suggested_role"] == "Sound Card"
    assert by_port["COM5"]["firmware"] == "2.5"
    assert by_port["COM5"]["p2_dio_supported"] is False
    assert by_port["COM7"]["firmware"] == "3.4"
    assert by_port["COM7"]["p2_dio_supported"] is True
    assert by_port["COM9"]["status"] == "busy"

    # Mapping warns when P2 DIO is used on FW 2.5 and becomes Active on FW 3.4
    dio_task = CustomTaskDefinition(
        id="opt_dio",
        name="Optical DIO test",
        steps=(TaskStep(id="dio", name="Blue LED", kind="Optical train", output="P2 DIO", duration_ms=5.0, interval_ms=50.0, pulse_count=4),),
    )
    rows_fw25 = {r["port"]: r for r in describe_task_port_mapping(dio_task, RecorderSettings(behavior_port="COM5", sound_port="COM3"), discovered_boards=scanned)}
    assert rows_fw25["P2 DIO"]["status"] == "Firmware Warning"
    assert "3.4" in rows_fw25["P2 DIO"]["task_usage"]

    rows_fw34 = {r["port"]: r for r in describe_task_port_mapping(dio_task, RecorderSettings(behavior_port="COM7", sound_port="COM3"), discovered_boards=scanned)}
    assert rows_fw34["P2 DIO"]["status"] == "Active"

    # GUI dialog integration: condition-specific steps + Wait prolongation + random seed + board assignment
    dialog = TaskdesignerDialog(RecorderSettings(behavior_port="COM5", sound_port="COM3"), initial_program="gonogo")
    try:
        # Select NoGo condition (index 1) and verify its Penalty timeout is shown in its own step flow
        dialog._type_list.setCurrentRow(1)
        assert dialog._active_condition_index() == 1
        assert any(s.name == "Penalty timeout" for s in dialog._active_steps())

        # Toggle random seed checkbox
        dialog._random_seed_check.setChecked(True)
        assert dialog.current_task().randomize_seed is True
        assert not dialog._seed_spin.isEnabled()

        # Scan & assign COM7 as Primary Behavior and COM3 as Sound Card
        dialog.scan_harp_boards(scanned)
        dialog._boards_table.selectRow(2)  # COM7
        dialog._assign_selected_board_port("primary")
        dialog._boards_table.selectRow(0)  # COM3
        dialog._assign_selected_board_port("sound")
        updated = dialog.updated_settings()
        assert updated.behavior_port == "COM7"
        assert updated.sound_port == "COM3"
    finally:
        dialog.close()


def test_port_first_pipeline_register_ports_and_design_protocol(tmp_path):
    """Test Step 1 visual port registration, Step 2 filtered protocol design, scaffolding, and execution."""
    app = _qt_app()
    base = RecorderSettings(data_root=str(tmp_path))
    dialog = TaskdesignerDialog(base, initial_program="starter")
    try:
        dialog.show()
        app.processEvents()

        # Lands on Step 1: Visual Harp Behavior Board & Port Registration
        assert dialog._main_tabs.currentIndex() == 0
        assert "1." in dialog._main_tabs.tabText(0)
        assert "2." in dialog._main_tabs.tabText(1)
        assert set(dialog._port_cards) == set(ALL_REGISTERABLE_PORTS)

        # Toggle P2 DO on, DO2 on, Sound Card off, and verify DO0 camera sync
        dialog._port_cards["P2 DO"].click()
        dialog._port_cards["DO2"].click()
        dialog._port_cards["Sound Card"].click()
        dialog._port_cards["DO0"].click()
        app.processEvents()

        reg = set(dialog.current_task().registered_ports or ())
        assert {"DO1", "P0", "DO2", "DO3", "P2 DO", "ADC0"} == reg
        assert not dialog.updated_settings().cameras[0].enabled
        assert dialog.updated_settings().cameras[1].enabled

        # Re-enable DO0 camera trigger and move to Step 2
        dialog._port_cards["DO0"].click()
        dialog._go_step2_btn.click()
        app.processEvents()
        assert dialog._main_tabs.currentIndex() == 1

        # Step kinds & hardware settings reflect registered ports
        add_kinds = [dialog._add_kind_combo.itemText(i) for i in range(dialog._add_kind_combo.count())]
        assert "Optical train" in add_kinds
        assert "Await response" in add_kinds
        assert "Play sound" not in add_kinds
        assert not dialog._sound_atten_spin.isEnabled()
        assert dialog._lick_thresh_spin.isEnabled()
        assert dialog._do3_enabled_check.isEnabled()

        assert allowed_channels_for_kind("Reward", dialog.current_task().registered_ports) == ("P0", "DO2")
        opt_allowed = allowed_channels_for_kind("Optical train", dialog.current_task().registered_ports)
        assert "P2 DO" in opt_allowed and "DO2" in opt_allowed and "DO3" not in opt_allowed

        # Build starter flow from currently registered ports -> optical train + piezo + reward, no sound
        dialog._scaffold_from_ports_btn.click()
        app.processEvents()
        scaffolded = dialog.current_task()
        assert scaffolded.validate() == []
        assert any(s.kind == "Optical train" and s.output == "P2 DO" for s in scaffolded.steps)
        assert not scaffolded.uses_sound

        # Inspect Optical train step output combo includes P2 DO and DO0–DO2 (B1 DO3 reserved)
        opt_idx = next(i for i, s in enumerate(scaffolded.steps) if s.kind == "Optical train")
        dialog._select_step_index(opt_idx)
        app.processEvents()
        opt_outputs = [dialog._step_output_combo.itemText(i) for i in range(dialog._step_output_combo.count())]
        assert "P2 DO" in opt_outputs and "DO2" in opt_outputs and "DO3" not in opt_outputs

        # Unregistering an active port surfaces clear validation errors and Not Registered table status
        dialog._port_cards["P2 DO"].click()
        app.processEvents()
        errs = dialog.current_task().validate()
        assert any("P2 DO" in err and "register required port" in err.lower() for err in errs)
        assert "Validation issues:" in dialog._validation_label.text()
        p2_rows = [
            dialog._port_map_table.item(r, 6).text()
            for r in range(dialog._port_map_table.rowCount())
            if dialog._port_map_table.item(r, 0).text() == "P2 DO"
        ]
        assert p2_rows and "Not Registered" in p2_rows[0]

        # Re-register P2 DO, verify Register All / Register Only Used, then execute scaffolded protocol
        dialog._reg_all_btn.click()
        app.processEvents()
        assert set(dialog.current_task().registered_ports or ()) == set(ALL_REGISTERABLE_PORTS)

        dialog._reg_used_btn.click()
        app.processEvents()
        assert set(dialog.current_task().registered_ports or ()) == set(dialog.current_task().required_ports())
        assert dialog.current_task().validate() == []

        # Run a compact 1-trial scaffolded protocol with cameras disabled on simulated Harp hardware
        compact = dataclasses.replace(
            dialog.current_task(),
            trials=1,
            do3_pulse_width_ms=80,
            do3_interval_s=0.3,
            post_trial_s=0.22,
            steps=tuple(
                dataclasses.replace(
                    s,
                    duration_ms=20.0 if s.kind != "Optical train" else 5.0,
                    pulse_count=2 if s.kind == "Optical train" else s.pulse_count,
                    interval_ms=25.0 if s.kind == "Optical train" else s.interval_ms,
                )
                for s in dialog.current_task().steps
            ),
        )
        assert compact.validate() == []
        run_settings = dataclasses.replace(
            dialog.updated_settings(),
            program=compact.program_key,
            cameras=tuple(dataclasses.replace(c, enabled=False) for c in dialog.updated_settings().cameras),
            custom_tasks={compact.id: compact},
        )
        sound_wire = TaskSoundWire()
        harp_wire = TaskWire(sound_wire, lick=True)
        controller, _ = controller_for(harp_wire, sound_wire)
        try:
            assert controller.start_recording(run_settings)
            wait_state(controller, ControllerState.IDLE, timeout=10.0)
            folder, summary = finished(tmp_path)
            assert summary["result"] == "completed", summary
            assert (folder / "P2DOPulses.csv").exists()
        finally:
            controller.shutdown()
    finally:
        dialog.close()


def test_taskdesigner_led_ports_and_voltage_modulation(tmp_path):
    """Test registering LED0/LED1 in Taskdesigner Step 1, editing voltage_v in Step 2, and per-condition execution."""
    app = _qt_app()
    base = RecorderSettings(data_root=str(tmp_path))
    dialog = TaskdesignerDialog(base, initial_program="starter")
    try:
        dialog.show()
        app.processEvents()

        # Step 1 exposes LED0 and LED1 cards alongside P2 DO / P2 DIO
        assert "LED0" in dialog._port_cards and "LED1" in dialog._port_cards
        dialog._port_cards["LED0"].click()
        dialog._port_cards["LED1"].click()
        dialog._go_step2_btn.click()
        app.processEvents()

        # Scaffold builds optical train steps for registered LED ports
        dialog._scaffold_from_ports_btn.click()
        app.processEvents()
        task = dialog.current_task()
        assert any(s.kind == "Optical train" and s.output == "LED0" for s in task.steps)
        assert any(s.kind == "Optical train" and s.output == "LED1" for s in task.steps)

        # Selecting an LED0 step reveals laser voltage spinbox; Wait step hides it
        led0_idx = next(i for i, s in enumerate(task.steps) if s.output == "LED0")
        wait_idx = next(i for i, s in enumerate(task.steps) if s.kind == "Wait")
        dialog._select_step_index(wait_idx)
        app.processEvents()
        assert dialog._step_voltage_spin.isHidden()

        dialog._select_step_index(led0_idx)
        app.processEvents()
        assert not dialog._step_voltage_spin.isHidden()
        assert not dialog._step_delay_spin.isHidden()
        assert not dialog._step_freq_spin.isHidden()
        assert not dialog._step_duty_spin.isHidden()
        dialog._step_voltage_spin.setValue(2.75)
        dialog._step_delay_spin.setValue(25.0)
        dialog._step_freq_spin.setValue(40.0)
        dialog._step_duty_spin.setValue(20.0)
        app.processEvents()
        edited_led0 = dialog.current_task().steps[led0_idx]
        assert edited_led0.voltage_v == pytest.approx(2.75)
        assert edited_led0.delay_ms == pytest.approx(25.0)
        assert edited_led0.interval_ms == pytest.approx(25.0)
        assert edited_led0.duration_ms == pytest.approx(5.0)

        port_rows = {r["port"]: r for r in describe_task_port_mapping(dialog.current_task(), dialog.updated_settings())}
        assert "2.75 V (55 mA)" in port_rows["LED0"]["task_usage"]

        # Out-of-range voltage is caught by validate()
        bad_step = dataclasses.replace(dialog.current_task().steps[led0_idx], voltage_v=6.0)
        bad_task = dataclasses.replace(dialog.current_task(), steps=(bad_step,))
        assert any("laser voltage" in err.lower() for err in bad_task.validate())

        # Execute 2 Fixed trials with per-condition laser voltage, delay, frequency, and duty overrides
        led0_step = TaskStep(
            id="laser_pulse",
            name="Laser train",
            kind="Optical train",
            output="LED0",
            delay_ms=10.0,
            duration_ms=8.0,
            interval_ms=20.0,
            pulse_count=2,
            voltage_v=2.75,
        )
        run_task = CustomTaskDefinition(
            id="laser_mod_task",
            name="Laser Voltage Modulation",
            trials=2,
            trial_order="Fixed",
            do3_enabled=False,
            post_trial_s=0.05,
            registered_ports=("LED0",),
            steps=(led0_step,),
            trial_types=(
                TaskTrialType(name="LowLaser", weight=1.0, overrides={"laser_pulse": {"voltage_v": 1.50, "frequency_hz": 50.0, "duty_cycle_pct": 25.0}}),
                TaskTrialType(name="HighLaser", weight=1.0, overrides={"laser_pulse": {"voltage_v": 4.00, "delay_ms": 15.0}}),
            ),
        )
        assert run_task.validate() == []

        settings = dataclasses.replace(
            dialog.updated_settings(),
            program=run_task.program_key,
            cameras=tuple(dataclasses.replace(c, enabled=False) for c in dialog.updated_settings().cameras),
            custom_tasks={run_task.id: run_task},
        )
        sound_wire = TaskSoundWire()
        harp_wire = TaskWire(sound_wire, lick=False)
        controller, _ = controller_for(harp_wire, sound_wire)
        try:
            assert controller.start_recording(settings)
            wait_state(controller, ControllerState.IDLE, timeout=10.0)
            folder, summary = finished(tmp_path)
            assert summary["result"] == "completed", summary
            assert (folder / "LED0Pulses.csv").exists()
            with (folder / "LED0Pulses.csv").open(newline="") as stream:
                pulse_rows = list(csv.DictReader(stream))
            assert len(pulse_rows) == 4
            assert float(pulse_rows[0]["requested_width_ms"]) == pytest.approx(5.0)
            assert float(pulse_rows[0]["requested_interval_s"]) == pytest.approx(0.02)
            assert (73, 30) in harp_wire.led_voltage_history
            assert (73, 80) in harp_wire.led_voltage_history
        finally:
            controller.shutdown()
    finally:
        dialog.close()


def test_recorder_inline_custom_task_stimulation_editing_and_test_pulse(tmp_path):
    """Verify custom task timing & stimulation parameters can be edited and tested directly in MainWindow."""
    app = _qt_app()
    task = CustomTaskDefinition(
        id="tpl_optical_copy",
        name="Optical Pulse _LED0",
        trials=1,
        initial_delay_s=30.0,
        post_trial_s=5.0,
        do3_enabled=False,
        registered_ports=("DO0", "DO1", "P0", "DO2", "DO3", "LED0", "ADC0", "Sound Card"),
        steps=(
            TaskStep(
                id="led0_train",
                name="LED0 optical train",
                kind="Optical train",
                output="LED0",
                delay_ms=0.0,
                duration_ms=500.0,
                interval_ms=1000.0,
                pulse_count=100,
                voltage_v=5.0,
            ),
            TaskStep(
                id="iti",
                name="Intertrial interval",
                kind="Wait",
                duration_ms=5000.0,
                maximum_ms=7000.0,
                randomize=True,
            ),
        ),
    )
    settings_file = tmp_path / "settings.json"
    initial = RecorderSettings(
        data_root=str(tmp_path),
        program=task.program_key,
        custom_tasks={task.id: task},
    )
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp)
    window = MainWindow(
        controller=controller,
        initial_settings=initial,
        settings_path=settings_file,
        layout_path_override=tmp_path / "layout.json",
    )
    try:
        window.show()
        app.processEvents()

        # Inline Recorder controls populate from the active custom optical task
        assert not window._custom_task_box.isHidden()
        assert window._custom_trials_spin.value() == 1
        assert window._custom_initial_delay_spin.value() == pytest.approx(30.0)
        assert window._custom_post_trial_spin.value() == pytest.approx(5.0)
        assert not window._custom_do3_check.isChecked()
        assert window._custom_step_combo.currentIndex() == 0
        assert window._custom_step_output.currentText() == "LED0"
        assert not window._custom_step_voltage.isHidden()
        assert window._custom_step_voltage.value() == pytest.approx(5.0)
        assert window._custom_step_freq.value() == pytest.approx(1.0)
        assert window._custom_step_duty.value() == pytest.approx(50.0)
        assert window._custom_step_duration.value() == pytest.approx(500.0)
        assert window._custom_step_pulse_count.value() == 100
        assert window._custom_step_interval.value() == pytest.approx(1000.0)
        assert window._custom_test_step_button.isVisible()
        assert window._custom_test_step_button.text() == "Test LED0 pulse"

        # Modify task timing & stimulation parameters directly in Recorder
        window._custom_initial_delay_spin.setValue(0.0)
        window._custom_trials_spin.setValue(3)
        window._custom_step_voltage.setValue(1.50)
        window._custom_step_freq.setValue(10.0)
        window._custom_step_duty.setValue(20.0)
        window._custom_step_pulse_count.setValue(25)
        app.processEvents()

        assert window._custom_step_interval.value() == pytest.approx(100.0)
        assert window._custom_step_duration.value() == pytest.approx(20.0)

        collected = window._collect_settings()
        edited_task = collected.active_custom_task
        assert edited_task is not None
        assert edited_task.validate() == []
        assert edited_task.initial_delay_s == pytest.approx(0.0)
        assert edited_task.trials == 3
        edited_step = edited_task.steps[0]
        assert edited_step.voltage_v == pytest.approx(1.50)
        assert edited_step.interval_ms == pytest.approx(100.0)
        assert edited_step.duration_ms == pytest.approx(20.0)
        assert edited_step.pulse_count == 25

        # Direct Test button fires controller.test_pulse with updated width & voltage
        requested = []
        controller.test_pulse = (
            lambda port, width, **opts: requested.append((port, width, opts)) or True
        )
        window._custom_test_step_button.click()
        app.processEvents()
        assert requested == [("COM5", pytest.approx(0.02), {"channel": "led0", "voltage_v": pytest.approx(1.50)})]

        # Test button persists settings.json & round-trips into TaskdesignerDialog
        restored = load_settings(settings_file)
        rt_task = restored.custom_tasks[task.id]
        assert rt_task.initial_delay_s == pytest.approx(0.0)
        assert rt_task.trials == 3
        assert rt_task.steps[0].voltage_v == pytest.approx(1.50)
        assert rt_task.steps[0].duration_ms == pytest.approx(20.0)
        assert rt_task.steps[0].interval_ms == pytest.approx(100.0)
        assert rt_task.steps[0].pulse_count == 25

        dialog = TaskdesignerDialog(restored, initial_program=restored.program)
        try:
            assert dialog._initial_delay_spin.value() == pytest.approx(0.0)
            assert dialog._trials_spin.value() == 3
            assert dialog._step_voltage_spin.value() == pytest.approx(1.50)
            assert dialog._step_freq_spin.value() == pytest.approx(10.0)
            assert dialog._step_duty_spin.value() == pytest.approx(20.0)
            assert dialog._step_pulse_count_spin.value() == 25
        finally:
            dialog.close()

        # Switching Channel to P2 DO hides laser voltage, auto-registers P2 DO, and updates Test button
        window._custom_step_output.setCurrentText("P2 DO")
        app.processEvents()
        assert window._custom_step_voltage.isHidden()
        assert window._custom_test_step_button.text() == "Test P2 DO pulse"
        p2_task = window._collect_settings().active_custom_task
        assert p2_task is not None
        assert "P2 DO" in (p2_task.registered_ports or ())
        assert p2_task.validate() == []

        # Live status reporting includes enabled optical channel state & voltage
        window._custom_step_output.setCurrentText("LED0")
        app.processEvents()
        orig_state = controller._state
        orig_capture_snapshot = controller.capture_snapshot
        orig_harp_snapshot = controller.harp_snapshot
        try:
            controller._state = ControllerState.RECORDING
            controller.capture_snapshot = lambda: {}
            controller.harp_snapshot = lambda: {
                "pulse_counts": {},
                "piezo": {"enabled": False},
                "led0": {
                    "enabled": True,
                    "state": "running",
                    "pulse_index": 5,
                    "pulses_per_trial": 25,
                    "voltage_v": 1.50,
                    "error": "",
                },
                "trials": {
                    "program": task.program_key,
                    "current_trial": 1,
                    "total_trials": 3,
                    "state": "active",
                    "current_step": "LED0 optical train",
                    "counts": {},
                    "requested": window._collect_settings().active_custom_task.as_dict(),
                },
            }
            window._refresh()
            status_text = window._program_status.text()
            assert "LED0 (1.50 V): running 5/25" in status_text
            assert "P0:" not in status_text
        finally:
            controller._state = orig_state
            controller.capture_snapshot = orig_capture_snapshot
            controller.harp_snapshot = orig_harp_snapshot

        # Smaller window / scrollable settings keeps Stop & error visible and locks test button while running
        window._apply_state(ControllerState.RECORDING)
        assert not window._custom_test_step_button.isEnabled()
        window._apply_state(ControllerState.IDLE)
        assert window._custom_test_step_button.isEnabled()
        window.resize(1100, 720)
        window._session_scroll.ensureWidgetVisible(window._custom_test_step_button)
        app.processEvents()
        assert window._session_scroll.verticalScrollBar().maximum() > 0
        assert window._stop_record_button.isVisible() and window._error.isVisible()
    finally:
        window.close()
        app.processEvents()


def test_ttl_pulse_step_executes_pulse_count_for_p2_do_and_p1(tmp_path):
    """Verify TTL pulse steps emit all pulse_count pulses at interval_ms for optical and digital channels."""
    sound_wire = TaskSoundWire()
    harp_wire = TaskWire(sound_wire, lick=False)

    task = CustomTaskDefinition(
        id="ttl_multi_pulse",
        name="TTL Multi-Pulse",
        trials=1,
        seed=1,
        post_trial_s=0.02,
        do3_enabled=False,
        registered_ports=("P2 DO", "P1"),
        steps=(
            TaskStep(
                id="p2_ttl",
                name="P2 DO multi-TTL",
                kind="TTL pulse",
                output="P2 DO",
                duration_ms=10.0,
                pulse_count=3,
                interval_ms=30.0,
            ),
            TaskStep(
                id="p1_ttl",
                name="P1 multi-TTL",
                kind="TTL pulse",
                output="P1",
                duration_ms=10.0,
                pulse_count=2,
                interval_ms=25.0,
            ),
        ),
    )
    assert task.validate() == []

    bad_task = dataclasses.replace(
        task,
        steps=(
            TaskStep(
                id="bad",
                name="Bad TTL interval",
                kind="TTL pulse",
                output="P2 DO",
                duration_ms=20.0,
                pulse_count=3,
                interval_ms=20.0,
            ),
        ),
    )
    assert any("2 ms LOW" in err for err in bad_task.validate())

    base = RecorderSettings(
        data_root=str(tmp_path),
        subject_id="ttl_mouse",
        session_name="multi1",
        program=task.program_key,
        custom_tasks={task.id: task},
    )
    settings = dataclasses.replace(
        base,
        cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras),
    )
    controller, _ = controller_for(harp_wire, sound_wire)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.IDLE, timeout=10.0)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "completed", summary
        assert summary["trials"]["completed_trials"] == 1
        assert summary["p2_do"]["pulse_total"] == 3
        assert summary["p1"]["pulse_total"] == 2
        with (folder / "P2DOPulses.csv").open(newline="") as stream:
            p2_rows = list(csv.DictReader(stream))
        p1_rows = rows(folder / "P1Pulses.csv")
        assert len(p2_rows) == 3
        assert len(p1_rows) == 2
    finally:
        controller.shutdown()


class _DualBoardWire(TaskWire):
    """Simulated Behavior board with camera-trigger echo, configurable licks, and DO0/DO1 tracking."""

    def __init__(self, sound, *, lick=False, fixed_lick_window=False):
        self.fixed_lick_window = fixed_lick_window
        self.freq_writes: dict[int, int] = {}
        self.active_cam_mask = 0
        self.fail_open = False
        super().__init__(sound, lick=lick)

    def write(self, data):
        frame = bytes(data)
        if len(frame) >= 5 and frame[0] == 2:
            if frame[2] in (Reg.CAMERA0_FREQUENCY, Reg.CAMERA1_FREQUENCY) and len(frame) >= 7:
                self.freq_writes[frame[2]] = int.from_bytes(frame[5:7], "little")
            elif frame[2] == Reg.START_CAMERAS:
                self.active_cam_mask |= int(frame[5])
            elif frame[2] == Reg.STOP_CAMERAS:
                self.active_cam_mask &= ~int(frame[5])
        return super().write(data)

    def _feed(self):
        stream_origin = None
        last_cam = 0.0
        while not self.ending.wait(0.002):
            if self.streaming and any(f[2] == Reg.OPERATION_CONTROL for f in self.writes):
                now = time.perf_counter()
                if stream_origin is None:
                    stream_origin = now
                ticks = int((now - stream_origin) / 32e-6)
                if self.fixed_lick_window:
                    elapsed = now - stream_origin
                    high = self.lick and elapsed > 0.02 and (elapsed % 0.08) >= 0.04
                else:
                    high = self.lick and 0.03 < now - self.sound.last_cue < 0.10
                self.push(
                    timestamped_analog_event(
                        ticks // 31250,
                        ticks % 31250,
                        (320 if high else 0, 10, -10),
                    )
                )
                if self.active_cam_mask and now - last_cam >= 0.01:
                    last_cam = now
                    events = b""
                    if self.active_cam_mask & 1:
                        events += timestamped_camera_event(0, ticks // 31250, ticks % 31250)
                    if self.active_cam_mask & 2:
                        events += timestamped_camera_event(1, ticks // 31250, ticks % 31250)
                    if events:
                        self.push(events)


def test_taskdesigner_window_maximizable_and_resizable(tmp_path):
    """Taskdesigner exposes native maximize/minimize buttons, size grip, and responsive sizing."""
    app = _qt_app()
    dialog = TaskdesignerDialog(RecorderSettings(data_root=str(tmp_path)), initial_program="starter")
    try:
        flags = dialog.windowFlags()
        assert bool(flags & QtCore.Qt.WindowMaximizeButtonHint)
        assert bool(flags & QtCore.Qt.WindowMinimizeButtonHint)
        assert bool(flags & QtCore.Qt.WindowCloseButtonHint)
        assert dialog.isSizeGripEnabled()

        dialog.show()
        app.processEvents()
        dialog.resize(820, 560)
        app.processEvents()
        assert dialog.width() >= 820 and dialog.height() >= 560
        assert dialog._save_use_btn.isVisible() and dialog._close_btn.isVisible()

        dialog.showMaximized()
        app.processEvents()
        dialog.resize(1920, 1080)
        app.processEvents()
        assert dialog.width() >= 1920 and dialog.height() >= 1080
        assert dialog._main_tabs.isVisible() and dialog._go_step2_btn.isVisible()
    finally:
        dialog.close()
        app.processEvents()


def test_secondary_board_dual_harp_execution_and_b2_piezo_stream(tmp_path):
    """Test B2 scanning, FW>=3.4 per board, B2:ADC0 live trace/licks, dual-board E2E & rollback."""
    app = _qt_app()
    base = RecorderSettings(data_root=str(tmp_path))
    dialog = TaskdesignerDialog(base, initial_program="starter")
    try:
        dialog.show()
        app.processEvents()

        boards = [
            {
                "port": "COM5",
                "status": "connected",
                "who_am_i": 1216,
                "board_name": "Harp Behavior",
                "firmware": "2.5",
                "board_serial": "101",
                "usb_serial": "",
                "p2_dio_supported": False,
                "error": "",
                "description": "",
            },
            {
                "port": "COM7",
                "status": "connected",
                "who_am_i": 1216,
                "board_name": "Harp Behavior",
                "firmware": "3.4",
                "board_serial": "202",
                "usb_serial": "",
                "p2_dio_supported": True,
                "error": "",
                "description": "",
            },
            {
                "port": "COM3",
                "status": "connected",
                "who_am_i": 1280,
                "board_name": "Harp Sound Card",
                "firmware": "2.0",
                "board_serial": "303",
                "usb_serial": "",
                "p2_dio_supported": None,
                "error": "",
                "description": "",
            },
        ]
        dialog.scan_harp_boards(boards=boards)
        dialog._boards_table.selectRow(1)
        dialog._assign_selected_board_port("secondary")
        app.processEvents()
        assert dialog._secondary_enabled_check.isChecked()
        assert dialog._secondary_port_edit.text() == "COM7"
        assert set(dialog._secondary_port_cards) == set(SECONDARY_REGISTERABLE_PORTS)

        # Register B2:ADC0, B2:LED0, B2:P0, B2:P2 DIO and verify per-board firmware check
        for pk in ("B2:ADC0", "B2:LED0", "B2:P0", "B2:P2 DIO"):
            if not dialog._secondary_port_cards[pk].isChecked():
                dialog._secondary_port_cards[pk].click()
        app.processEvents()

        row_task = CustomTaskDefinition(
            id="b2_dual_task",
            name="Dual Board B2 Lick Opto",
            trials=1,
            seed=5,
            initial_delay_s=0.0,
            post_trial_s=0.03,
            do3_enabled=False,
            secondary_behavior_enabled=True,
            secondary_behavior_port="COM7",
            registered_ports=("DO0", "DO1", "B2:ADC0", "B2:LED0", "B2:P0", "B2:P2 DIO"),
            steps=(
                TaskStep(
                    id="wait_b2_lick",
                    name="Await B2 Piezo",
                    kind="Await response",
                    sensor="B2:ADC0",
                    duration_ms=250.0,
                ),
                TaskStep(
                    id="branch",
                    name="Lick?",
                    kind="Branch",
                    true_target="b2_reward",
                    false_target="b2_opto",
                ),
                TaskStep(
                    id="b2_reward",
                    name="B2 Reward",
                    kind="Reward",
                    output="B2:P0",
                    duration_ms=20.0,
                ),
                TaskStep(
                    id="b2_opto",
                    name="B2 LED0 Train",
                    kind="Optical train",
                    output="B2:LED0",
                    duration_ms=5.0,
                    interval_ms=25.0,
                    pulse_count=2,
                    voltage_v=2.10,
                ),
            ),
        )
        assert row_task.validate(enabled_cameras=set()) == []
        assert row_task.requires_secondary_piezo
        assert not row_task.requires_primary_piezo
        assert row_task.uses_secondary_board

        # Per-board FW mapping: B2:P2 DIO on FW 3.4 shows no FW warning while P2 DIO on COM5 FW 2.5 does
        map_rows = {
            r["port"]: r
            for r in describe_task_port_mapping(
                row_task,
                dataclasses.replace(dialog.updated_settings(), secondary_behavior_port="COM7"),
                discovered_boards=boards,
            )
        }
        assert map_rows["P2 DIO"]["status"] != "Firmware Warning" or not map_rows["P2 DIO"]["registered"]
        assert "FW 3.4" in map_rows["B2:P2 DIO"]["assigned_board"]
        assert map_rows["B2:P2 DIO"]["status"] != "Firmware Warning"

        sound_wire = TaskSoundWire()
        b1_wire = _DualBoardWire(sound_wire, lick=False)
        b2_wire = _DualBoardWire(sound_wire, lick=True, fixed_lick_window=True)
        wires = {"COM5": b1_wire, "COM7": b2_wire}

        def harp_factory(port, channels, session, **kwargs):
            return HarpCameraController(
                port,
                channels,
                session,
                **kwargs,
                serial_factory=lambda p, **_kw: wires[p],
                heartbeat_interval_s=0.05,
                clear_reply_timeout_s=0.05,
            )

        run_settings = dataclasses.replace(
            base,
            program=row_task.program_key,
            secondary_behavior_port="COM7",
            cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras),
            piezo=dataclasses.replace(base.piezo, enabled=False),
            secondary_piezo=dataclasses.replace(base.secondary_piezo, enabled=True),
            custom_tasks={row_task.id: row_task},
        )
        controller = RecordingController(
            camera_factory=FakeCapture,
            harp_factory=harp_factory,
            sound_factory=lambda port: SoundCard(port, serial_factory=lambda *_a, **_k: sound_wire),
        )
        try:
            assert controller.start_recording(run_settings)
            wait_state(controller, ControllerState.RECORDING, timeout=4.0)
            wait_until(
                lambda: controller.secondary_piezo_snapshot(max_points=100)["sample_count"] > 0,
                timeout=3.0,
            )
            wait_state(controller, ControllerState.IDLE, timeout=10.0)
            folder, summary = finished(tmp_path)
            assert summary["result"] == "completed", summary
            assert (folder / "B2_PiezoTrace.csv").exists()
            assert (folder / "B2_P0Pulses.csv").exists()
            assert (folder / "B2_LED0Pulses.csv").exists()
            assert (folder / "StateTransitions.csv").exists()
            assert summary["trials"]["completed_trials"] == 1
            assert summary["secondary_piezo"]["sample_count"] > 0
            b2_p0_rows = rows(folder / "B2_P0Pulses.csv")
            assert len(b2_p0_rows) == 1

            # MainWindow renders Secondary Piezo plot and polls live B2 snapshot
            win = MainWindow(
                controller=controller,
                initial_settings=run_settings,
                settings_path=tmp_path / "settings.json",
                layout_path_override=tmp_path / "layout.json",
            )
            try:
                win.show()
                app.processEvents()
                assert not win._secondary_piezo_panel.isHidden()
                fake_sec_snap = {
                    "enabled": True,
                    "sample_count": 25,
                    "effective_rate_hz": 1000.0,
                    "last_voltage_v": 0.25,
                    "times": [0.001 * i for i in range(25)],
                    "volts": [0.02 * (i % 5) for i in range(25)],
                    "error": "",
                }
                orig_sec_snap = controller.secondary_piezo_snapshot
                controller.secondary_piezo_snapshot = lambda **_k: fake_sec_snap
                win._refresh(force_text=True)
                app.processEvents()
                assert "1000.0 Hz" in win._secondary_piezo_metrics.text()
                assert "25 samples" in win._secondary_piezo_metrics.text()
                controller.secondary_piezo_snapshot = orig_sec_snap
            finally:
                win.close()
                app.processEvents()
        finally:
            controller.shutdown()

        # Startup failure when secondary board raises must roll back B1 & cameras cleanly
        fail_b1 = _DualBoardWire(sound_wire, lick=False)

        def fail_harp_factory(port, channels, session, **kwargs):
            def _open_ser(p, **_kw):
                if p == "COM7":
                    raise IOError("Secondary board offline")
                return fail_b1

            return HarpCameraController(
                port,
                channels,
                session,
                **kwargs,
                serial_factory=_open_ser,
                clear_reply_timeout_s=0.05,
            )

        err_ctl = RecordingController(
            camera_factory=FakeCapture,
            harp_factory=fail_harp_factory,
        )
        errors: list[str] = []
        err_ctl.error_message.connect(errors.append, QtCore.Qt.DirectConnection)
        try:
            assert err_ctl.start_recording(dataclasses.replace(run_settings, session_name="fail_b2"))
            wait_state(err_ctl, ControllerState.IDLE, timeout=8.0)
            app.processEvents()
            assert any("Secondary board offline" in msg for msg in errors)
            assert fail_b1.closed
        finally:
            err_ctl.shutdown()
    finally:
        dialog.close()
        app.processEvents()


def test_cross_board_native_camera_triggers_and_free_do0_ttl(tmp_path):
    """Cam 0->DO1 (B1), Cam 1->B2:DO0 (B2), non-native triggers blocked, unused DO0 emits 5V TTL."""
    app = _qt_app()

    # Non-native camera trigger ports must be rejected
    bad_cam = CameraSettings(
        channel=0, enabled=True, serial="111", frame_rate_hz=100, exposure_us=0.0, roi=None, trigger_port="DO2"
    )
    assert any("native" in err.lower() for err in bad_cam.validate())

    dialog = TaskdesignerDialog(RecorderSettings(data_root=str(tmp_path)), initial_program="starter")
    try:
        dialog.show()
        app.processEvents()
        dialog._secondary_enabled_check.setChecked(True)
        dialog._secondary_port_edit.setText("COM7")
        dialog._commit_task_fields()
        app.processEvents()

        # Assign Cam 0 to DO1 and Cam 1 to B2:DO0 -> DO0 becomes free 5V TTL!
        dialog._cam_trigger_combo[0].setCurrentIndex(dialog._cam_trigger_combo[0].findData("DO1"))
        dialog._cam_trigger_combo[1].setCurrentIndex(dialog._cam_trigger_combo[1].findData("B2:DO0"))
        dialog._port_cards["DO0"].setChecked(True)
        if not dialog._port_cards["DO0"].isChecked():
            dialog._port_cards["DO0"].click()
        else:
            dialog._toggle_port_registered("DO0", True)
        app.processEvents()

        task_reg = set(dialog.current_task().registered_ports or ())
        triggers = dialog._active_camera_trigger_ports()
        assert triggers == {"DO1", "B2:DO0"}
        ttl_choices = allowed_channels_for_kind("TTL pulse", task_reg, camera_trigger_ports=triggers)
        assert "DO0" in ttl_choices
        assert "DO1" not in ttl_choices
        assert "B2:DO0" not in ttl_choices
    finally:
        dialog.close()
        app.processEvents()

    # Driving an active camera trigger pin in a step must fail validation
    conflict_task = CustomTaskDefinition(
        id="cam_conflict",
        name="Trigger Conflict",
        trials=1,
        do3_enabled=False,
        registered_ports=("DO1", "B2:DO0"),
        camera_trigger_ports={0: "DO1", 1: "B2:DO0"},
        steps=(TaskStep(id="bad", name="Drive trig", kind="TTL pulse", output="DO1", duration_ms=10.0),),
    )
    assert any("camera 0 trigger" in err.lower() for err in conflict_task.validate(enabled_cameras={0, 1}))

    # Execute simulated session: Cam 0 on B1:DO1 (CAMERA1_FRAME), Cam 1 on B2:DO0 (CAMERA0_FRAME), DO0 TTL
    cross_task = CustomTaskDefinition(
        id="cross_cam_do0_ttl",
        name="Cross-Board Cam + Free DO0 TTL",
        trials=1,
        seed=9,
        initial_delay_s=0.0,
        post_trial_s=0.02,
        do3_enabled=False,
        secondary_behavior_enabled=True,
        secondary_behavior_port="COM7",
        registered_ports=("DO0", "DO1", "B2:DO0"),
        camera_trigger_ports={0: "DO1", 1: "B2:DO0"},
        steps=(
            TaskStep(
                id="do0_ttl",
                name="DO0 TTL",
                kind="TTL pulse",
                output="DO0",
                duration_ms=15.0,
                pulse_count=2,
                interval_ms=30.0,
            ),
        ),
    )
    assert cross_task.validate(enabled_cameras={0, 1}) == []

    sound_wire = TaskSoundWire()
    b1_wire = _DualBoardWire(sound_wire, lick=False)
    b2_wire = _DualBoardWire(sound_wire, lick=False)
    wires = {"COM5": b1_wire, "COM7": b2_wire}
    harp_by_board: dict[str, HarpCameraController] = {}

    def harp_factory(port, channels, session, **kwargs):
        ctrl = HarpCameraController(
            port,
            channels,
            session,
            **kwargs,
            serial_factory=lambda p, **_kw: wires[p],
            heartbeat_interval_s=0.05,
            clear_reply_timeout_s=0.05,
        )
        harp_by_board[kwargs.get("board_id", "B1")] = ctrl
        return ctrl

    captures_cv2 = []

    def cam_factory(specs, **kwargs):
        cams = {
            s.serial: FakeCamera(
                s.serial,
                images=(FakeImage(1_000_000_000), FakeImage(1_000_000_000 + round(1e9 / s.frame_rate_hz))),
            )
            for s in specs
        }
        cv2 = FakeCv2()
        cap = SpinnakerRecorder(specs, **kwargs, pyspin=FakePySpin(cams), cv2_module=cv2)
        captures_cv2.append(cv2)
        return cap

    base = RecorderSettings(data_root=str(tmp_path))
    cams = (
        dataclasses.replace(base.cameras[0], enabled=True, frame_rate_hz=180, trigger_port="DO1"),
        dataclasses.replace(base.cameras[1], enabled=True, frame_rate_hz=45, trigger_port="B2:DO0"),
    )
    settings = dataclasses.replace(
        base,
        program=cross_task.program_key,
        secondary_behavior_port="COM7",
        cameras=cams,
        piezo=dataclasses.replace(base.piezo, enabled=False),
        save_video=False,
        custom_tasks={cross_task.id: cross_task},
    )
    controller = RecordingController(
        camera_factory=cam_factory,
        harp_factory=harp_factory,
        sound_factory=lambda port: SoundCard(port, serial_factory=lambda *_a, **_k: sound_wire),
    )
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.IDLE, timeout=10.0)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "completed", summary
        # B1 drove CAMERA1 (DO1) at 180 Hz for Cam 0; B2 drove CAMERA0 (B2:DO0) at 45 Hz for Cam 1
        assert b1_wire.freq_writes[Reg.CAMERA1_FREQUENCY] == 180
        assert b2_wire.freq_writes[Reg.CAMERA0_FREQUENCY] == 45
        assert summary["do0"]["pulse_total"] == 2
        assert len(rows(folder / "DO0Pulses.csv")) == 2
        assert len(rows(folder / "CameraPulses_cam0.csv")) >= 1
        assert len(rows(folder / "CameraPulses_cam1.csv")) >= 1
    finally:
        controller.shutdown()


def test_per_camera_record_vs_preview_and_mainwindow_sync(tmp_path, monkeypatch):
    """Per-camera Record vs Preview syncs through MainWindow._open_taskdesigner and writes only recorded videos."""
    app = _qt_app()
    base = RecorderSettings(data_root=str(tmp_path), video_encoder=VIDEO_ENCODER_FMP4_AVI)
    dialog = TaskdesignerDialog(base, initial_program="starter")
    try:
        dialog.show()
        app.processEvents()
        dialog._behavior_port_edit.setText("COM5")
        dialog._secondary_enabled_check.setChecked(True)
        dialog._secondary_port_edit.setText("COM7")
        dialog._sound_port_edit.setText("COM4")
        # Cam 0 Record @ 120 Hz on DO0; Cam 1 Preview-only @ 50 Hz on B2:DO1
        dialog._cam_enabled[0].setChecked(True)
        dialog._cam_mode_combo[0].setCurrentIndex(dialog._cam_mode_combo[0].findData(True))
        dialog._cam_fps[0].setValue(120)
        dialog._cam_serial[0].setText("CAM0SER")
        dialog._cam_trigger_combo[0].setCurrentIndex(dialog._cam_trigger_combo[0].findData("DO0"))

        dialog._cam_enabled[1].setChecked(True)
        dialog._cam_mode_combo[1].setCurrentIndex(dialog._cam_mode_combo[1].findData(False))
        dialog._cam_fps[1].setValue(50)
        dialog._cam_serial[1].setText("CAM1SER")
        dialog._cam_trigger_combo[1].setCurrentIndex(dialog._cam_trigger_combo[1].findData("B2:DO1"))

        if not dialog._secondary_port_cards["B2:ADC0"].isChecked():
            dialog._secondary_port_cards["B2:ADC0"].click()
        dialog._saved_requested = True
        dialog.selected_program_key = dialog.current_task().program_key
        app.processEvents()

        # Verify MainWindow._open_taskdesigner() syncs every updated field cleanly
        win = MainWindow(
            controller=RecordingController(camera_factory=FakeCapture, harp_factory=FakeHarp),
            initial_settings=base,
            settings_path=tmp_path / "settings.json",
            layout_path_override=tmp_path / "layout.json",
        )
        try:
            class _AcceptedProxy:
                def __init__(self, real_dialog):
                    self._d = real_dialog
                    self.selected_program_key = real_dialog.selected_program_key

                def exec(self):
                    return QtWidgets.QDialog.Accepted

                def updated_settings(self, *, select_current=True):
                    return self._d.updated_settings(select_current=select_current)

            monkeypatch.setattr("two_camera.gui.TaskdesignerDialog", lambda *_a, **_k: _AcceptedProxy(dialog))
            win._open_taskdesigner()
            app.processEvents()

            assert win._behavior_port.text() == "COM5"
            assert win._secondary_behavior_port.text() == "COM7"
            assert win._sound_port.text() == "COM4"
            assert win._camera_controls[0].value().serial == "CAM0SER"
            assert win._camera_controls[0].value().frame_rate_hz == 120
            assert win._camera_controls[0].value().save_video is True
            assert win._camera_controls[1].value().save_video is False
            assert win._camera_controls[1].trigger_port == "B2:DO1"
            assert win._secondary_piezo_panel.isChecked()
            assert not win._secondary_piezo_panel.isHidden()

            synced = win._collect_settings()
            assert synced.camera_saves_video(synced.cameras[0]) is True
            assert synced.camera_saves_video(synced.cameras[1]) is False
            assert synced.secondary_piezo.enabled is True
        finally:
            win.close()
            app.processEvents()
    finally:
        dialog.close()
        app.processEvents()

    # Verify real SpinnakerRecorder writes video+timestamps ONLY for Cam 0, never Cam 1
    mixed_task = CustomTaskDefinition(
        id="mixed_cam_mode",
        name="Mixed Cam Mode",
        trials=1,
        post_trial_s=0.02,
        do3_enabled=False,
        registered_ports=("DO0", "B2:DO1", "B2:ADC0"),
        camera_trigger_ports={0: "DO0", 1: "B2:DO1"},
        secondary_behavior_enabled=True,
        secondary_behavior_port="COM7",
        steps=(TaskStep(id="w", name="Wait", kind="Wait", duration_ms=40.0),),
    )
    sound_wire = TaskSoundWire()
    wires = {
        "COM5": _DualBoardWire(sound_wire, lick=False),
        "COM7": _DualBoardWire(sound_wire, lick=False),
    }
    cv2 = FakeCv2()

    def cam_factory(specs, **kwargs):
        cams = {
            s.serial: FakeCamera(
                s.serial,
                images=(FakeImage(1_000_000_000), FakeImage(1_020_000_000)),
            )
            for s in specs
        }
        return SpinnakerRecorder(specs, **kwargs, pyspin=FakePySpin(cams), cv2_module=cv2)

    mixed_settings = dataclasses.replace(
        base,
        program=mixed_task.program_key,
        secondary_behavior_port="COM7",
        save_video=True,
        cameras=(
            dataclasses.replace(base.cameras[0], enabled=True, frame_rate_hz=120, trigger_port="DO0", save_video=True),
            dataclasses.replace(base.cameras[1], enabled=True, frame_rate_hz=50, trigger_port="B2:DO1", save_video=False),
        ),
        piezo=dataclasses.replace(base.piezo, enabled=False),
        secondary_piezo=dataclasses.replace(base.secondary_piezo, enabled=True),
        custom_tasks={mixed_task.id: mixed_task},
    )
    ctl = RecordingController(
        camera_factory=cam_factory,
        harp_factory=lambda port, channels, session, **kw: HarpCameraController(
            port,
            channels,
            session,
            **kw,
            serial_factory=lambda p, **_k: wires[p],
            clear_reply_timeout_s=0.05,
        ),
        sound_factory=lambda port: SoundCard(port, serial_factory=lambda *_a, **_k: sound_wire),
    )
    try:
        assert ctl.start_recording(mixed_settings)
        wait_state(ctl, ControllerState.IDLE, timeout=10.0)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "completed", summary
        assert len(cv2.calls) == 1
        assert summary["cameras"]["0"]["save_video"] is True
        assert summary["cameras"]["1"]["save_video"] is False
        assert (folder / "VideoTimestamps_cam0.csv").exists()
        assert not (folder / "VideoTimestamps_cam1.csv").exists()
        assert (folder / "CameraPulses_cam0.csv").exists()
        assert (folder / "CameraPulses_cam1.csv").exists()
    finally:
        ctl.shutdown()


def test_assigned_devices_and_custom_csv_filenames_roundtrip(tmp_path):
    """Per-port device names and renamable CSVs display in UI, round-trip JSON, validate, and write to disk."""
    app = _qt_app()
    task = CustomTaskDefinition(
        id="dev_csv_task",
        name="Named Devices & CSVs",
        trials=1,
        post_trial_s=0.02,
        do3_enabled=False,
        secondary_behavior_enabled=True,
        secondary_behavior_port="COM7",
        registered_ports=("LED0", "P0", "B2:ADC0"),
        port_devices={"LED0": "473nm ChR2 Laser", "P0": "Sucrose Valve", "B2:ADC0": "Secondary Lick Sensor"},
        csv_filenames={
            "LED0": "BlueLaser.csv",
            "P0": "SucroseValve.csv",
            "B2:ADC0": "LickB2.csv",
            "trials": "SessionTrials.csv",
            "task_events": "EventsLog.csv",
            "state_transitions": "StatesLog.csv",
            "cam0_pulses": "Cam0Trig.csv",
        },
        steps=(
            TaskStep(id="opto", name="Opto", kind="Optical train", output="LED0", duration_ms=5.0, interval_ms=25.0, pulse_count=2, voltage_v=2.0),
            TaskStep(id="rew", name="Reward", kind="Reward", output="P0", duration_ms=15.0),
        ),
    )
    assert task.validate(enabled_cameras=set()) == []

    # Invalid & duplicate CSV filenames must fail validation
    bad_chars = dataclasses.replace(task, csv_filenames={**task.csv_filenames, "LED0": "../evil.csv"})
    assert any("csv filename" in err.lower() for err in bad_chars.validate(enabled_cameras=set()))
    bad_win = dataclasses.replace(task, csv_filenames={**task.csv_filenames, "LED0": "CON.csv"})
    assert any("reserved windows" in err.lower() for err in bad_win.validate(enabled_cameras=set()))
    dup_csv = dataclasses.replace(task, csv_filenames={**task.csv_filenames, "LED0": "Shared.csv", "P0": "shared.csv"})
    assert any("duplicate csv filename" in err.lower() for err in dup_csv.validate(enabled_cameras=set()))

    # JSON export -> import preserves device labels and CSV filenames
    json_file = tmp_path / "dev_csv_task.json"
    save_task_file(json_file, task)
    reloaded = load_task_file(json_file)
    assert reloaded.port_devices == task.port_devices
    assert reloaded.csv_filenames == task.csv_filenames

    settings = RecorderSettings(
        data_root=str(tmp_path),
        program=task.program_key,
        secondary_behavior_port="COM7",
        custom_tasks={task.id: task},
    )
    dialog = TaskdesignerDialog(settings, initial_program=task.program_key)
    try:
        dialog.show()
        app.processEvents()
        col7_led0 = next(
            dialog._port_map_table.item(r, 7).text()
            for r in range(dialog._port_map_table.rowCount())
            if dialog._port_map_table.item(r, 0).text() == "LED0"
        )
        assert "473nm ChR2 Laser" in col7_led0 and "BlueLaser.csv" in col7_led0

        dialog._select_step_index(0)
        app.processEvents()
        assert dialog._step_output_combo.currentText() == "LED0 — 473nm ChR2 Laser"
    finally:
        dialog.close()
        app.processEvents()

    # E2E simulated execution writes the renamed CSV files
    sound_wire = TaskSoundWire()
    wires = {
        "COM5": _DualBoardWire(sound_wire, lick=False),
        "COM7": _DualBoardWire(sound_wire, lick=False),
    }
    run_settings = dataclasses.replace(
        settings,
        cameras=tuple(dataclasses.replace(c, enabled=False) for c in settings.cameras),
        piezo=dataclasses.replace(settings.piezo, enabled=False),
        secondary_piezo=dataclasses.replace(settings.secondary_piezo, enabled=True),
    )
    ctl = RecordingController(
        camera_factory=FakeCapture,
        harp_factory=lambda port, channels, session, **kw: HarpCameraController(
            port,
            channels,
            session,
            **kw,
            serial_factory=lambda p, **_k: wires[p],
            clear_reply_timeout_s=0.05,
        ),
        sound_factory=lambda port: SoundCard(port, serial_factory=lambda *_a, **_k: sound_wire),
    )
    try:
        assert ctl.start_recording(run_settings)
        wait_state(ctl, ControllerState.IDLE, timeout=10.0)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "completed", summary
        for custom_name in ("BlueLaser.csv", "SucroseValve.csv", "LickB2.csv", "SessionTrials.csv", "EventsLog.csv", "StatesLog.csv"):
            assert (folder / custom_name).exists(), f"Missing {custom_name}"
    finally:
        ctl.shutdown()


def test_port_capability_guardrails_and_com_conflict_validation(tmp_path):
    """Port capabilities hide voltage on fixed pins, clamp widths, reject overrides & COM conflicts."""
    app = _qt_app()
    task = CustomTaskDefinition(
        id="caps_check",
        name="Capability Limits",
        trials=1,
        do3_enabled=False,
        secondary_behavior_enabled=True,
        secondary_behavior_port="COM7",
        registered_ports=ALL_BOARD_PORTS,
        steps=(
            TaskStep(id="do0", name="DO0 step", kind="TTL pulse", output="DO0", duration_ms=10.0),
            TaskStep(id="p0", name="P0 step", kind="Reward", output="P0", duration_ms=25.0),
            TaskStep(id="p2", name="P2 step", kind="Optical train", output="P2 DO", duration_ms=5.0, interval_ms=25.0, pulse_count=2),
            TaskStep(id="b2_do2", name="B2 DO2", kind="TTL pulse", output="B2:DO2", duration_ms=500.0),
            TaskStep(id="b2_led", name="B2 LED0", kind="Optical train", output="B2:LED0", duration_ms=5.0, interval_ms=25.0, pulse_count=2, voltage_v=2.5),
        ),
    )
    base = RecorderSettings(
        data_root=str(tmp_path),
        program=task.program_key,
        secondary_behavior_port="COM7",
        cameras=tuple(dataclasses.replace(c, enabled=False) for c in RecorderSettings().cameras),
        custom_tasks={task.id: task},
    )
    dialog = TaskdesignerDialog(base, initial_program=task.program_key)
    try:
        dialog.show()
        dialog._go_step2_btn.click()
        app.processEvents()

        # DO0: fixed 5V TTL, hides voltage, clamps [1, 60000]
        dialog._select_step_index(0)
        app.processEvents()
        assert dialog._step_voltage_spin.isHidden()
        assert dialog._step_duration_spin.minimum() == pytest.approx(1.0)
        assert dialog._step_duration_spin.maximum() == pytest.approx(60_000.0)
        assert "Fixed 5 V" in dialog._step_port_limit_label.text()

        # P0: 12V/1A warning, hides voltage, clamps [1, 60000]
        dialog._select_step_index(1)
        app.processEvents()
        assert dialog._step_voltage_spin.isHidden()
        assert "12 V" in dialog._step_port_limit_label.text()

        # P2 DO: optical min 2ms, hides voltage
        dialog._select_step_index(2)
        app.processEvents()
        assert dialog._step_voltage_spin.isHidden()
        assert dialog._step_duration_spin.minimum() == pytest.approx(2.0)

        # B2:DO2: max 86,400,000 ms, hides voltage
        dialog._select_step_index(3)
        app.processEvents()
        assert dialog._step_voltage_spin.isHidden()
        assert dialog._step_duration_spin.maximum() == pytest.approx(86_400_000.0)

        # B2:LED0: reveals 0.10-5.00 V DAC voltage
        dialog._select_step_index(4)
        app.processEvents()
        assert not dialog._step_voltage_spin.isHidden()
        assert dialog._step_voltage_spin.minimum() == pytest.approx(0.10)
        assert dialog._step_voltage_spin.maximum() == pytest.approx(5.00)
    finally:
        dialog.close()
        app.processEvents()

    # Override of voltage_v on fixed-voltage DO0 step is rejected by validate()
    bad_ov = dataclasses.replace(
        task,
        trial_types=(TaskTrialType(name="IllegalV", weight=1.0, overrides={"do0": {"voltage_v": 3.3}}),),
    )
    assert any("fixed-voltage" in err.lower() for err in bad_ov.validate(enabled_cameras=set()))

    # Optical train pulse < 2 ms is rejected
    bad_width = dataclasses.replace(
        task,
        steps=(TaskStep(id="p2", name="Short P2", kind="Optical train", output="P2 DO", duration_ms=1.0, interval_ms=10.0, pulse_count=2),),
    )
    assert any("2–60,000 ms" in err for err in bad_width.validate(enabled_cameras=set()))

    # Duplicate COM ports rejected by RecorderSettings
    assert any("differ from Primary" in e for e in dataclasses.replace(base, secondary_behavior_port="COM5").validate())
    assert any("required when secondary" in e for e in dataclasses.replace(base, secondary_behavior_port="").validate())
    assert get_port_capability("B2:DO0").fixed_voltage_v == pytest.approx(5.0)
    assert not get_port_capability("DO2").can_camera_trigger


def test_taskdesigner_optical_train_b2_do2_hardware_pwm_burst(tmp_path):
    """Taskdesigner Optical train targeting B2:DO2 runs as Hardware PWM burst on COM6 and restores registers."""
    from .test_optical import OpticalWire

    b1_wire = OpticalWire()
    b2_wire = OpticalWire()
    b2_orig_mask = b2_wire.pulse_mask
    opened_ports = []

    def harp_factory(port, *args, **kwargs):
        opened_ports.append(port)
        wire = b2_wire if port == "COM6" else b1_wire
        return HarpCameraController(port, *args, **kwargs, serial_factory=lambda *a, **k: wire, clear_reply_timeout_s=0.05)

    task = CustomTaskDefinition(
        id="td_b2_pwm",
        name="Taskdesigner B2 PWM",
        trials=1,
        registered_ports=("DO3", "B2:DO2"),
        do3_enabled=False,
        post_trial_s=0.02,
        steps=(
            TaskStep(
                id="b2_step",
                name="B2 Train",
                kind="Optical train",
                output="B2:DO2",
                duration_ms=20.0,
                interval_ms=40.0,
                pulse_count=3,
            ),
        ),
        trial_types=(TaskTrialType(name="Stim", weight=1.0),),
    )
    base = RecorderSettings(
        data_root=str(tmp_path),
        program=task.program_key,
        custom_tasks={task.id: task},
        secondary_behavior_port="COM6",
    )
    settings = dataclasses.replace(
        base,
        cameras=tuple(dataclasses.replace(c, enabled=False) for c in base.cameras),
    )
    controller = RecordingController(camera_factory=FakeCapture, harp_factory=harp_factory)
    try:
        assert controller.start_recording(settings)
        wait_state(controller, ControllerState.IDLE, timeout=5)
        folder, summary = finished(tmp_path)
        assert summary["result"] == "completed", summary
        assert set(opened_ports) == {"COM5", "COM6"}
        assert len(b2_wire.pwm_starts) == 1
        assert b2_wire.pwm_stops
        assert not b2_wire.pwm_running
        assert b2_wire.pulse_mask == b2_orig_mask
        assert (folder / "B2_DO2Pulses.csv").exists()
        with (folder / "B2_DO2Pulses.csv").open(newline="") as fh:
            assert len(list(csv.DictReader(fh))) == 3
    finally:
        controller.shutdown()

