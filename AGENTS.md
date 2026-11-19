# TwoCamera project guidance

## Current progress

- TwoCamera has seven programs. Acute infusion, Acute infusion + Whisker
  Stimulus, Acute infusion + Sound, Random reward/infusion, Go/NoGo, Auditory
  Response, and Infusion + Optical Pulse share camera modes and the task lifecycle.
- Acute infusion + Sound supports control trials without infusion and a choice
  of DO3 recording markers or sound playback TTL. `Trials.csv` records the sound
  ID, playback command times, and infusion status.
- Infusion + Optical Pulse saves independent P2 DO, P2 DIO, LED0, and LED1
  protocols with DO2 infusion and DO3 alignment markers, configurable delay,
  frequency (Hz), and duty cycle (%). LED0 and LED1 (`0x0040`/`0x0080`, Reg
  `73`–`76`) drive `2–100 mA` constant current (`0.10–5.00 V` in `0.05 V` steps
  across a `50 Ω` shunt resistor wired across `A`/`Mod+` and `K`/`Mod-`; never
  short `K` to `GND`). Each enabled channel records its own pulse CSV
  (`P2DOPulses.csv`, `P2DIOPulses.csv`, `LED0Pulses.csv`, `LED1Pulses.csv`).
  See [optical timing and wiring](README.md#infusion--optical-pulse).
- Taskdesigner (`taskdesigner.py`, `taskdesigner_gui.py`) adds custom
  multi-step/multi-condition tasks accessible via the startup prompt,
  **Open Taskdesigner…**, and the **Taskdesigner** menu. Step 1 provides
  read-only COM board scanning (`WHO_AM_I`, firmware, serial) and port
  registration across `DO0`, `DO1`, `P0`, `P1`, `DO2`, `DO3`, `P2 DO`,
  `P2 DIO`, `LED0`, `LED1`, `ADC0`, and Sound Card. Step 2 provides timeline
  protocols (`Wait` with optional lick-prolongation, `Play sound`, `Await
  response`, `Branch`, `Reward`, `TTL pulse`, `Optical train`, `Marker`,
  `Repeat`), named trial conditions (`Fixed`, `Shuffled blocks`, `Weighted
  random`), templates for all seven built-in programs, JSON import/export,
  inline parameter editing/testing in the main window, and custom session logs
  (`TaskEvents.csv`, `StateTransitions.csv`, `Trials.csv`, `custom_task.json`).
  See [Taskdesigner documentation](README.md#taskdesigner-custom-tasks).
- The behavioral programs have independent profiles, live trial rasters, and
  manual P0 reward. Go/NoGo scores responses from debounced Piezo licks and
  exports rolling performance. Auditory Response plays shuffled sound protocols
  and counts presentations. TwoCamera imports available settings and protocols
  on first use, then uses its own saved copies.
- Default video encoding uses out-of-process FFmpeg `h264_nvenc` fragmented `.mp4`
  (`video_writer.py`: direct-`nv12` with static `0x80` UV plane, `-bf 0`,
  `-color_range pc`, `constqp` QP `20`, short GOP) for DeepLabCut compatibility,
  with selectable `CPU FMP4 (.avi)` (`OpenCvVideoWriter`) and automatic fallback
  when FFmpeg/NVENC is unavailable or an ROI is below `160 × 128`. Live camera
  previews render directly via `QImage` at 50 Hz (Cam 0) / 30 Hz (Cam 1), the
  live Piezo trace plots continuous session-elapsed timestamps at 50 Hz (10 Hz /
  0.1 s quantized scrolling X-axis with cached axes) using peak-preserving
  min/max downsampling (`<= 1,000` points) backed by a NumPy ring buffer while saving the full 1,000 Hz `PiezoTrace.csv`/`.bin` stream
  unchanged, status/metrics labels refresh at 10 Hz, and
  `VideoTimestamps_cam*.csv` flushes at 1 Hz plus on Stop. Dock layouts
  (positions, sizes, tab groups, and floating panels) persist independently per
  program—including `custom:*` tasks—in `layout.json` across program switches
  and restarts (`Reset panel layout` resets only the active program).
- Software verification on 2026-11-19 passed all 396 simulated-device tests in
  `rig` using the workspace-local pytest temp directory below.
- Before experimental use, verify camera rates, continuous Piezo recording
  during rewards, P0/DO3 edge alignment, and Sound Card slots and levels.
  See the [rig checklist](README.md#required-on-rig-checks) and
  [behavioral checks](README.md#mandatory-piezo-recording-and-behavioral-files).
  For silent Chords in the card's own utility, start with the
  [stored-slot troubleshooting](README.md#silent-chords-in-the-sound-card-utility).

## Rig firmware and open issues

- The Behavior board reported firmware 2.5. P2 DO pulsed on the rig. Keep using
  P2 DO for the current workflow. The P2 DIO pin stayed near 5 V despite command
  acknowledgements. Harp fixed DIO mimic pin direction in the
  [3.4 preview source](https://github.com/harp-tech/device.behavior/pull/52).
  TwoCamera requires firmware 3.4 or newer for P2 DIO and checks GPIO LOW before
  pulsing and during cleanup. DIO uses the P2 valve mimic route. Leave the P2
  valve and supply-return connection unused. Verify actual voltages and pulse
  timing on the rig before using DIO.
- The Sound Card reported FW 2.000 and Harp core 1.004. The offered update is
  the [published 2.2 / core 1.13 release](https://github.com/harp-tech/device.soundcard/releases/tag/fw2.2-harp1.13).
  Match both the SoundCard and PIC32 images to the card's hardware revision.
  Retain the original WAV files and slot assignments and verify playback and
  levels after any upgrade.
- Sound Card Stop remains an open issue. TwoCamera writes zero to register 33.
  The [2.0](https://github.com/harp-tech/device.soundcard/blob/fw2.0-harp1.4/Firmware.ATXMEGA/SoundCard/app_funcs.c)
  and [2.2](https://github.com/harp-tech/device.soundcard/blob/fw2.2-harp1.13/Firmware/Firmware.ATXMEGA/SoundCard/app_funcs.c)
  handlers acknowledge zero and only forward a nonzero Stop to the audio
  processor. Verify actual audio cessation separately from acknowledgement.

## Environment and commands

- This is a Windows/Python 3.10 desktop application using PySide6, pyqtgraph,
  FLIR Spinnaker/PySpin, OpenCV, `imageio-ffmpeg`, PySerial, and Harp Behavior
  hardware.
- Use the existing `rig` environment. Do not replace PySpin or independently
  upgrade NumPy as part of a routine change; the installed native SDK and
  Python packages must remain compatible.
- Launch with `run_two_camera.bat`, or use the rig interpreter:

  ```powershell
  & 'C:\Users\sippylab\anaconda3\envs\rig\python.exe' -m two_camera
  & 'C:\Users\sippylab\anaconda3\envs\rig\python.exe' -m pytest
  ```

- If sandboxed pytest cannot access the default Windows temp directory, run
  from the repository root with a fresh path under the ignored `.pytest_tmp/`:

  ```powershell
  $testPath = Join-Path '.pytest_tmp' ('run-' + [guid]::NewGuid().ToString('N'))
  & 'C:\Users\sippylab\anaconda3\envs\rig\python.exe' -m pytest --basetemp $testPath
  ```

## Code organization

- `two_camera/gui.py` owns the main window, live camera/Piezo displays, status,
  dock layout, and inline custom-task controls. `behavior_gui.py` owns the
  behavioral editor and dashboard. `optical_gui.py` owns the P2/LED pulse
  controls. `taskdesigner.py` and `taskdesigner_gui.py` own custom-task
  models, board scanning/port registration, Taskdesigner JSON I/O, the visual
  protocol editor, and `CustomTaskRunner`.
- `settings.py` and `session.py`: validated persisted settings, session paths,
  metadata, and summary JSON. `behavior_settings.py` defines the behavioral
  profiles and sound protocol validation.
- `controller.py`: serialized lifecycle worker, preview/task transitions,
  output tests, stopping, and resource cleanup. Its recording lifecycle also
  runs tasks whose cameras are preview-only.
- `cameras.py` and `video_writer.py`: camera configuration, acquisition, preview,
  optional GPU `h264_nvenc` (`.mp4`) and OpenCV `FMP4` (`.avi`) video writers,
  automatic fallback for `< 160 × 128` ROIs or missing NVENC, and 1 Hz-flushed
  video frame timestamps.
- `harp.py` and `outputs.py`: board protocol, streaming, acknowledged output
  commands, pulse timing, cancellation, and pulse logs.
- `trials.py` schedules infusion, optical, and random delivery trials. `sound.py` handles
  acknowledged Sound Card commands. `behavior/runner.py` connects the Go/NoGo
  and Auditory Response engines to Harp, sound, rewards, and session logs. The
  `behavior` package also contains raster geometry and rolling performance logic.
- `tests/`: simulated serial, camera, writer, GUI, and program tests. Follow
  these dependency-injection patterns rather than opening real devices in tests.
  `test_video_mode.py` covers the camera startup gate and both save modes.
  `test_video_writer.py` covers NVENC detection, `NvencFfmpegWriter`, `.mp4`
  roundtrip, and automatic `FMP4 .avi` fallback.
  `test_behavioral*.py` covers behavior, settings import, logs, and results UI.
  `test_optical.py` covers P2/LED scheduling, firmware checks, and cleanup.
  `test_taskdesigner.py` covers port registration, templates, JSON I/O, and
  custom-task execution.

## Behavior to preserve

- Camera channels are logical hardware identities: Camera 1 remains channel 1
  and uses `_cam1` paths when it is the only selected camera.
- Retain the Harp startup order: stop camera outputs, configure frequencies,
  arm selected cameras, start their triggers, verify a complete frame from each
  selected camera within a shared two-second deadline, then start task outputs
  and trials. Stop cancels startup, and a failed frame check rolls back hardware
  and reports the missing channels and serial numbers. Piezo-only tasks skip the
  frame check.
- Camera mode is independent of triggering. During a task, both video-saving
  and preview-only cameras use Harp triggers. Standalone preview free-runs.
  Preview-only tasks retain camera-trigger/Piezo/output/trial logs but create
  no video files or video frame-timestamp files. In Record videos mode,
  preserve `video_encoder` default (`nvenc_h264` `.mp4`) with `fmp4_avi`
  `.avi` fallback, and keep `VideoTimestamps_cam*.csv` flushing at 1 Hz plus on
  Stop.
- Preserve 50/30 Hz direct-`QImage` camera previews, 50 Hz session-elapsed Piezo
  curve updates on a 10 Hz / 0.1 s quantized scrolling X-axis with cached axes
  (up to 1,000 peak-preserved points from the NumPy ring buffer; default `piezo_snapshot()` returns full
  unbinned history unless `max_points` is set), and 10 Hz throttled status/metrics
  label updates (while direct `_refresh()` refreshes text immediately). Do not
  alter the full 1,000 Hz Piezo saving (`PiezoTrace.csv`/`.bin`) or 1 kHz lick
  detection.
- Preserve backward-compatible defaults when adding settings or layout keys (`layout.json`
  stores per-program dock arrangements while retaining top-level v2 keys for the
  active program). Keep each program's parameters and saved panel layout
  independent, and lock task settings while running.
- Go/NoGo and Auditory Response require Piezo even without cameras. Wait for a
  valid sample within two seconds after camera startup and fail on a one-second
  stream stall. Preserve full-rate `PiezoTrace.csv` and the legacy binary stream
  on the same session clock. The raster's per-trial ITI zero is only a display
  coordinate.
- Behavioral **Stop task** cancels the active trial and pending rewards without
  a tail. **Finish current trial** lets the trial finish and records its tail.
  Serialize manual and automatic P0 rewards, and keep optional reward sync on
  the same P0/DO3 Set and Clear commands. Behavioral sound Play commands require
  acknowledgement and are sent once.
- P0/P1 are supply outputs (`0x0008`/`0x0010`), not Port0/Port1 digital pins.
  DO2 and DO3 are `0x1000` and `0x2000`. LED0 (`0x0040`) and LED1 (`0x0080`)
  program `2–100 mA` via registers `73–76` for `0.10–5.00 V` across a `50 Ω`
  shunt across `A`/`K`; never short `K` to `GND`. Random reward/infusion sends
  combined Set/Clear masks so delivery and DO3 share each edge command.
- Custom tasks (`custom:*`) run through `CustomTaskRunner` on the same Harp,
  Sound Card, Piezo, and camera startup/cleanup pipeline, honoring Stop, Finish
  current trial, manual reward, and registered-port safety constraints.
- Preserve acknowledgement matching, bounded retries, cancellation before
  further HIGH attempts, output clearing, and restoration of board settings.
- Keep the serial reader active while waiting for output acknowledgements.
  Do not reset the active Piezo stream during a shared-port output test.
- Join camera grab threads before native acquisition teardown; overlapping
  GetNextImage and EndAcquisition can cause native crashes.
- Keep CSV schemas and shared-clock semantics compatible unless the requested
  change explicitly requires a migration. Host command timestamps are not
  measurements of physical output edges.

## Validation and delivery

- Add meaningful simulated-device tests for changed behavior, then run the
  full suite for changes to acquisition, output timing, or lifecycle handling.
- Inspect rendered GUI changes, including smaller windows and scrollable
  settings. Keep task Stop controls and errors visible.
- Report physical rig checks separately from software checks. Electrical edge
  alignment, actual voltages, and real frame rates require measurements on the rig.
- Update README when controls, defaults, output files, or workflows change.
- Preserve existing work and review the staged diff before committing. Keep
  generated recordings, test data, screenshots, and caches out of commits;
  `.pytest_tmp/` is reserved for ignored test artifacts.
- Use the user's requested publication destination and do not force-push.
