# Two-Camera FLIR Recorder

Standalone Windows recorder for one or two FLIR Spinnaker cameras and the Harp
Behavior AnalogInput0 Piezo detector. Camera 0, Camera 1, and Piezo can be
selected independently, including Piezo-only sessions. The GUI keeps all
settings, previews, the live Piezo trace, recording controls, timing, output
paths, and errors in one window.

The camera configuration and recording pipeline are derived from
`C:\Users\sippylab\Desktop\gonogo_task`. Recording uses the same validated Harp
Behavior camera registers and the required startup order:

1. Stop both Harp camera outputs.
2. Set the selected camera frequencies.
3. Arm every selected FLIR camera.
4. Start only the selected Harp camera outputs.
5. Start the selected, independent DO2 syringe and DO3 marker schedules.

The application does not open the Harp Sound Card or configure rewards, sound,
debounce, or lick scoring. During recording it enables only the selected camera
events and the Piezo AnalogData stream when selected, puts the Behavior board
in Active mode, and sends a one-second keepalive. Stop returns the board to
Standby.

## Run

Double-click:

```text
run_two_camera.bat
```

The launcher directly uses:

```text
C:\Users\sippylab\anaconda3\envs\rig\python.exe
```

Alternatively:

```powershell
conda activate rig
cd C:\Users\sippylab\Desktop\TwoCamera
python -m two_camera
```

No new conda environment is needed. Do not install a second PySpin build or
upgrade NumPy independently: the existing `rig` environment already contains
Python 3.10, PySide6, NumPy, OpenCV, PySerial, PySpin, and pytest.

## Normal workflow

1. Select any combination of Camera 0, Camera 1, and Piezo Detector. At least
   one source must remain selected.
2. Confirm serial numbers, frame rates, exposure, ROI, data root, subject, and
   session name. Independently select **DO2 — Syringe pulse** and/or
   **DO3 — Recording markers**, or leave both unchecked.
   **Test DO2 Pulse** and **Test DO3 Pulse** each send one immediate pulse using
   that output's displayed width, even when its recording checkbox is unchecked.
   Tests ignore syringe delay, run one at a time, and are available only while
   idle or previewing. During Piezo Preview they reuse COM5 without resetting
   the incoming stream.
3. Click **Start Preview**. Camera-only Preview is free-running and does not
   open Harp. Piezo Preview streams from COM5; if it fails during a mixed
   Preview, the camera previews remain active and the warning is shown inline.
4. Adjust framing. Stop or restart preview after changing settings if desired.
5. Click **Record**. Preview is released and the selected cameras restart in
   hardware-triggered recording mode.
6. Click **Stop Recording**, or enable an automatic `HH:MM:SS` duration.

Recording settings are locked while recording. After Stop, all hardware is
released and the last displayed frames remain visible. Start Preview explicitly
for another framing check.

## Validated rig defaults

| Setting | Camera 0 | Camera 1 |
|---|---:|---:|
| Serial | `20276339` | `22038047` |
| Harp frequency | 200 Hz | 60 Hz |
| Exposure | 1400 us | 1400 us |
| ROI | 480 x 360 at (0, 60) | 360 x 270 at (236, 172) |

Other defaults:

- Harp Behavior port: `COM5`
- Pixel format: Mono8
- AVI codec: FMP4
- Trigger: Line0 / FrameStart / RisingEdge
- Data root: `C:\Users\sippylab\Desktop\Data\Videos`
- DO2 syringe: unchecked; delay 30 seconds, width 15 seconds
- DO3 recording markers: checked; width 100 ms, interval 10 seconds

Both lines are active-high and use direct `OutputSet` / `OutputClear`
registers 34/35 with U16 masks `0x1000` (DO2) and `0x2000` (DO3). Each pulse
is one continuous high interval, not a PWM train. Neither line emits automatic
pulses during Preview; both are forced low on initialization and cleanup.

The outputs are independent:

- **DO2 — Syringe pulse:** exactly one pulse after the configured delay from
  recording start. No start, periodic, or stop markers are sent on DO2.
  Stopping before the delay sends no pulse. Manual Stop or closure immediately
  cancels pending activity and lowers an active syringe pulse, logging its
  shortened width.
- **DO3 — Recording markers:** a start marker immediately after camera triggers
  start, periodic markers at absolute interval deadlines throughout recording,
  and a distinct final marker before acquisition stops. Markers continue even
  while DO2 is high. Manual Stop lets an active DO3 marker finish before the
  final marker.

For automatic duration, the last DO3 marker-width window is reserved for the
final marker. Periodic markers that would overlap that window are skipped.
DO2 may stay high throughout the final window but is lowered at the recording
endpoint. The recording is never extended to complete the syringe pulse.
With DO3 unchecked there is no reserved window or final marker.

While the Harp reader is active, both rising and falling commands require a
matching board reply for the named output **and** the requested SET/CLEAR
register. An unacknowledged or rejected command is retried up to three times.
Commands, including keepalives, are spaced at least 2 ms apart to avoid
back-to-back transmissions at coincident DO2/DO3 deadlines. This adds only
millisecond-scale command spacing, never a wait for the other pulse to end.
Reply waits never hold the serial write lock or pause the camera/Piezo stream,
and DO3's final marker does not wait for DO2's confirmation work. Stop cancels
unconfirmed HIGH retries. A missing confirmation is an inline error, not a
successfully completed syringe pulse. This uses the board's timestamped WRITE
replies and error flag from the [Harp binary protocol](https://harp-tech.org/protocol/BinaryProtocol-8bit.html).

Syringe delay accepts 0–86,400 s and width 0.001–86,400 s. Marker width accepts
1–60,000 ms and interval 0.1–86,400 s. Only selected outputs are validated:
DO3 interval must exceed its width, and timed recordings with DO3 selected
must last at least two marker widths.

Legacy saved settings migrate automatically: marker width/interval move from
DO2 to DO3, DO2 is enabled only for a saved Single Delayed Pulse mode, and DO3
is initially enabled. Explicit saved output selections take precedence.

An exposure value of zero selects the automatic safety cap of 80% of the
trigger period. An explicit exposure equal to or longer than the trigger period
is rejected because it can make a camera silently skip triggers.

## Saved data

Each recording creates:

```text
C:\Users\sippylab\Desktop\Data\Videos\
└── <subject>\
    └── <subject>_<session>_<YYYY-MM-DDTHH-MM-SS>\
        ├── <session-base>_cam0.avi
        ├── <session-base>_cam1.avi
        ├── VideoTimestamps_cam0.csv
        ├── VideoTimestamps_cam1.csv
        ├── CameraPulses_cam0.csv
        ├── CameraPulses_cam1.csv
        ├── PiezoTrace.csv
        ├── DO2Pulses.csv
        ├── DO3Pulses.csv
        ├── recording_settings.json
        └── recording_summary.json
```

Only selected camera channels produce camera-specific files. Selecting Camera
1 alone still uses Harp CameraOutput1, frequency register 95, and `_cam1`
filenames. `PiezoTrace.csv` is created only when Piezo is selected. A Piezo-only
recording creates no AVI, frame timestamp, camera pulse, frequency, or camera
trigger activity; timed/manual stopping and the selected digital outputs still work.

Piezo samples are the complete hardware-timestamped 1 kHz AnalogInput0 stream:

```text
harp_elapsed_s,voltage_v
```

Voltage is calculated internally using the Go/NoGo calibration
`voltage_v = (raw_counts - (-2.21)) / 795.95`. The live panel shows a scrolling
10-second trace from -0.1 to 0.4 V, with zero and dashed 0.1 V reference lines.
The recording summary includes count, effective rate, voltage extrema, gaps
over 2 ms, maximum gap, and any writer or stream error.

Frame timestamp columns are:

```text
host_elapsed_s,camera_timestamp_ns
```

Harp pulse timestamp columns are:

```text
harp_elapsed_s
```

Selected-output logs, `DO2Pulses.csv` and `DO3Pulses.csv`, use the same columns:

```text
pulse_type,rising_host_elapsed_s,falling_host_elapsed_s,actual_width_ms
```

Frame and pulse indices are not saved in new CSV files. Counts remain available
in the live status and recording summary; existing recordings are unchanged.

Only selected outputs create pulse CSVs. DO2 contains at most one
`pulse_type=single` row; DO3 uses `start`, `periodic`, and `stop`. Both edges
are host command times, not measured electrical feedback. Rows are flushed
after each completed pulse. The measured width includes early syringe
termination. `recording_settings.json` stores both outputs' selections and
requested parameters; separate `do2` and `do3` summary sections store counts,
measured-width statistics, states, and errors.
Each output summary includes separate `set_confirmation` and
`clear_confirmation` counts, retries, and unconfirmed commands. Each edge's
confirmation is also written to `recorder.log`. When an edge must be retried,
the pulse CSV uses the confirmed attempt's host send time; reply latency itself
is not added to the measured pulse width. If a reply (rather than the command)
was lost, the first physical transition may predate that retry, so treat pulse
timing with retries as uncertain. A board reply confirms
command acceptance, not the voltage at the external WaveSurfer input—physical
TTL verification is still necessary.

Failure to open a selected pulse CSV or complete the initial DO3 marker rolls
back recording startup. A later output failure forces that line low and warns
inline without stopping the other output, cameras, or Piezo. A failed final
marker is reported but never prevents hardware cleanup.

`host_elapsed_s` and `harp_elapsed_s` share the recording's
`time.perf_counter()` zero. Use `camera_timestamp_ns` for precise frame-to-frame
timing.

The Status panel shows live Harp camera pulse counts, DO2 syringe state
(`WAITING`, `HIGH`, `COMPLETED`, `TRUNCATED`, or `ERROR`), and completed DO3
marker counts separately. A red warning after two seconds means video frames
are arriving but the board is not sending camera events. Missing DO3 start or
stop markers warn only when DO3 was selected. Stopping before the syringe
delay is reported as `not reached`, not an error.

Last-used GUI values are stored in:

```text
%LOCALAPPDATA%\two_camera\settings.json
```

The three upper panels, both lower camera panels, and the boundary between the
upper and lower rows have visible drag handles. Window geometry and all panel
sizes are restored from `%LOCALAPPDATA%\two_camera\layout.json`; corrupt or
off-screen layouts fall back safely.

Runtime and native-crash diagnostics are stored beside it in `recorder.log`
and `native_fault.log`.

## Automated tests

Run with the existing environment:

```powershell
C:\Users\sippylab\anaconda3\envs\rig\python.exe -m pytest
```

The automated suite uses fake serial, PySpin, and OpenCV devices; it does not
send triggers or open real cameras.

## Required on-rig checks

Before relying on a new installation for experiments:

- Record Camera 0 only, Camera 1 only, both cameras, Piezo only, and mixed
  camera/Piezo selections.
- Confirm measured camera-clock rates stay within 5% of 200 Hz and 60 Hz.
- Confirm each AVI frame count agrees with its `VideoTimestamps` rows.
- Confirm `CameraPulses_cam0.csv` and `CameraPulses_cam1.csv` contain the
  selected Harp outputs.
- Confirm selected Piezo recordings save approximately 1,000 rows per second
  in `PiezoTrace.csv`, and verify calibration within 10 mV using known inputs.
- Drag every panel boundary, restart the application, and confirm the saved
  panel proportions return.
- With both outputs selected, record 50 seconds at the defaults. Confirm one
  DO2 plateau from approximately 30–45 seconds, with DO3 markers at start,
  10, 20, 30, 40 seconds and during the final 100 ms. Compare with the separate
  pulse CSVs.
- Test each output button and confirm only its named line goes high.
- Repeat with DO2 only, DO3 only, and neither selected.
- Test manual Stop, automatic Stop, closing during a recording, and repeated
  sessions.
- Confirm no process other than this application or SpinView holds the cameras,
  and close SpinView before recording.
