# Two-Camera FLIR Recorder

Standalone Windows recorder for one or two FLIR Spinnaker cameras. The GUI
keeps session settings, both previews, recording controls, live frame-rate
measurements, elapsed time, output paths, and errors in one window.

The camera configuration and recording pipeline are derived from
`C:\Users\sippylab\Desktop\gonogo_task`. Recording uses the same validated Harp
Behavior camera registers and the required startup order:

1. Stop both Harp camera outputs.
2. Set the selected camera frequencies.
3. Arm every selected FLIR camera.
4. Start only the selected Harp camera outputs.
5. Run the selected Harp DO2 mode while camera triggers remain active.

The application does not open the Harp Sound Card, configure rewards, or poll
the lick detector. During recording it enables only the selected camera events,
puts the Behavior board in Active mode, and sends a one-second keepalive so the
board continues pushing hardware-timestamped camera pulses. Stop returns the
board to Standby.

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

1. Select Camera 0, Camera 1, or both.
2. Confirm serial numbers, frame rates, exposure, ROI, data root, subject, and
   session name. Select **Recording Markers** or **Single Delayed Pulse** and
   adjust that mode's enabled settings if needed.
   **Test DO2 Pulse** can be used before recording to send one immediate pulse
   with the selected mode's displayed width. It does not start the cameras or
   use the selected delay.
3. Click **Start Preview**. This is free-running and does not open the Harp
   board.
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
- Harp DO2 marker width: 100 ms
- Harp DO2 marker interval: 10 seconds
- Harp DO2 mode: Recording Markers
- Single-pulse delay: 30 seconds
- Single-pulse width: 15 seconds

DO2 is active-high and is driven through the Behavior board's direct
`OutputSet`/`OutputClear` registers with the `DigitalOutputs.DO2` mask. This
produces one continuous TTL-high interval per marker rather than a gated PWM
train. It remains off during preview. Periodic markers use absolute
elapsed-time deadlines so scheduling delays do not accumulate into drift.

The two modes are:

- **Recording Markers:** one pulse immediately after camera triggers start,
  periodic pulses at the configured interval, and a final pulse before camera
  triggers stop. Manual Stop lets an active marker finish before sending the
  distinct final marker.
- **Single Delayed Pulse:** exactly one pulse after the configured delay from
  camera-triggered recording start. It sends no start, periodic, or stop
  markers. Stopping before the delay produces no pulse; stopping while it is
  high immediately lowers DO2 and logs the shortened actual width. Automatic
  recording duration is never extended to finish this pulse.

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
        ├── DO2Pulses.csv
        ├── recording_settings.json
        └── recording_summary.json
```

Only selected camera channels produce camera-specific files. Selecting Camera
1 alone still uses Harp CameraOutput1, frequency register 95, and `_cam1`
filenames.

Frame timestamp columns are:

```text
frame_index,host_elapsed_s,camera_timestamp_ns
```

Harp pulse timestamp columns are:

```text
pulse_index,harp_elapsed_s
```

DO2 pulse columns are:

```text
pulse_index,pulse_type,rising_host_elapsed_s,falling_host_elapsed_s,actual_width_ms
```

In Recording Markers mode, `pulse_type` is `start`, `periodic`, or `stop`. The
final pulse is included inside an automatic duration; a periodic marker that
would overlap its reserved window is skipped. In Single Delayed Pulse mode,
the only possible row has `pulse_type=single`. Its measured width records the
full or truncated electrical pulse.

`host_elapsed_s` and `harp_elapsed_s` share the recording's
`time.perf_counter()` zero. Use `camera_timestamp_ns` for precise frame-to-frame
timing.

The Status panel shows live Harp camera pulse counts and either completed DO2
marker counts or the single-pulse state (`WAITING`, `HIGH`, `COMPLETED`,
`TRUNCATED`, or `ERROR`). A red warning after two seconds means video frames
are arriving but the board is not sending camera events. Recording Markers
mode also warns if its start or stop marker is missing. Stopping Single mode
before its delay is reported as `not reached`, not as an error.

Last-used GUI values are stored in:

```text
%LOCALAPPDATA%\two_camera\settings.json
```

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

- Record Camera 0 only, Camera 1 only, and both cameras.
- Confirm measured camera-clock rates stay within 5% of 200 Hz and 60 Hz.
- Confirm each AVI frame count agrees with its `VideoTimestamps` rows.
- Confirm `CameraPulses_cam0.csv` and `CameraPulses_cam1.csv` contain the
  selected Harp outputs.
- For a 25-second recording at 100 ms / 10 seconds, confirm DO2 pulses at the
  start, 10 seconds, 20 seconds, and immediately before Stop, and compare them
  with `DO2Pulses.csv`.
- In Single Delayed Pulse mode, record longer than 45 seconds with the defaults
  and confirm exactly one continuous plateau beginning 30 seconds after camera
  recording starts and lasting approximately 15 seconds.
- Test manual Stop, automatic Stop, closing during a recording, and repeated
  sessions.
- Confirm no process other than this application or SpinView holds the cameras,
  and close SpinView before recording.
