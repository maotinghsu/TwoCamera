# Two-Camera FLIR Recorder

Standalone Windows recorder for one or two FLIR Spinnaker cameras, Harp Behavior
digital/analog I/O (including 1 kHz Piezo `AnalogInput0`), optional Secondary
Harp Behavior (`B2`), and Harp Sound Card playback. All settings, live camera
previews, live Piezo traces, trial/raster dashboards, controls, and errors live
in one dockable window.

*(For internal architecture, protocol details, and contributor/agent rules, see
[AGENTS.md](AGENTS.md).)*

## Run

Double-click `run_two_camera.bat`, or run from the existing `rig` environment:

```powershell
& 'C:\Users\sippylab\anaconda3\envs\rig\python.exe' -m two_camera
```

Do not replace PySpin or independently upgrade NumPy in `rig`.

## Normal workflow

1. Select any combination of **Camera 0**, **Camera 1**, and **Piezo Detector**
   (Go/NoGo and Auditory Response require Piezo).
2. Choose a **Program** (or open **Taskdesigner…**), confirm serials, trigger
   rates, exposure, ROI, COM ports, and output settings.
3. Click **Start Preview** to check framing (cameras free-run; Piezo streams
   from `COM5`). Use the **Test** buttons while idle or previewing to verify
   individual outputs without resetting an active Piezo stream.
4. Select **Camera mode** (**Record videos** or **Preview only**) and **Video
   format** (**GPU H.264 NVENC `.mp4`** default; **CPU FMP4 `.avi`**
   fallback), then click **Start task**.
   - Startup follows the validated Harp order: stop camera outputs → set
     frequencies → arm cameras → start selected triggers → verify a complete
     frame from each selected camera within 2 s → start task outputs/trials.
   - Real FLIR capture runs in an isolated subprocess (`camera_worker.log`) with
     double-buffered `shared_memory` preview so video encoding never blocks Harp
     serial or GUI timing.
5. Click **Stop task** (or let timed duration / trial count + post-trial tail
   complete automatically). Task settings lock while running; panels remain
   movable/resizable and persist per program in `layout.json`.

## Recording programs

| Program | Activity | Automatic end |
|---|---|---|
| **Acute infusion** | One delayed DO2 syringe pulse + optional DO3 alignment markers | Duration timer or manual Stop |
| **Acute infusion + Whisker Stimulus** | Paired P1 (12 V supply) + optional DO2 syringe per trial | Trial count + post-trial tail |
| **Acute infusion + Sound** | Paired Sound Card (`COM3`) + optional DO2 syringe + optional control-only sound trials; DO3 markers or sound TTL | Trial count + post-trial tail |
| **Random reward/infusion** | Repeated P0 (12 V) or DO2 pulses mirrored on DO3 in one combined command | Trial count + post-trial tail |
| **Go/NoGo** | Go/NoGo/catch trials, debounced 1 kHz Piezo lick scoring, P0 rewards, rolling d-prime | Trial or Hit target + tail |
| **Auditory Response** | Shuffled stored-sound protocols with ITI lick monitoring | Sound pool exhausted + tail |
| **Infusion + Optical Pulse** | Independent `P2 DO`, `P2 DIO`, `LED0`, `LED1`, and `B2 DO0–DO3` (Hardware PWM) trains + optional DO2 infusion | Trial count + post-trial tail |
| **Taskdesigner (`custom:*`)** | Custom multi-step / multi-condition protocols across B1, B2, and Sound Card | Trial count + post-trial tail |

### Random reward/infusion

- Select **P0 reward** (`0x0008`, 12 V supply) or **DO2 syringe pump**
  (`0x1000`, 5 V TTL); **DO3** (`0x2000`) mirrors every edge in the same serial
  command (`0x2008` or `0x3000`).
- **ITI timing** defaults to **End-to-start (after pulse ends)** and optionally
  supports **Onset-to-onset (fixed rhythm)** (e.g., every `600 s` without adding
  pulse width; requires `ITI min >= width + 2 ms` when `> 1` trial).
- While a pulse is HIGH, the live status strip immediately shows `(HIGH — #N)`
  before the completed count increments on the falling edge.

### Mandatory Piezo recording and behavioral files

- **Go/NoGo** and **Auditory Response** require `PiezoTrace.csv` (`1 kHz`) and
  the legacy binary stream (`GoNoGo.bin` / `AudResponse.bin`), even without
  cameras or in **Preview only** mode. Trials wait up to 2 s for the first valid
  sample and abort on a 1 s stream stall.
- **Stop task** cancels the active trial immediately with no tail; **Finish
  current trial** lets the active trial finish and records the tail. **Manual
  reward (`Shift+1`)** serializes with automatic P0 rewards.
- On first use, TwoCamera copies settings/protocols from
  `%LOCALAPPDATA%\gonogo_task` and `%LOCALAPPDATA%\aud_response_task` into its
  own `%LOCALAPPDATA%\two_camera\settings.json`.

### Silent Chords in the Sound Card utility

- **Chords** uses stored slots **2–9**; **Whitenoise** uses **15–18**. A Play
  acknowledgement confirms command receipt, not audio content.
- Original WAV files on this rig live in
  `C:\Users\sippylab\Desktop\Megha\Data\Behaviour And Sounds\BonsaiSounds\Chords`
  (`chord_1.wav` → slot `2`, …, `chord_8.wav` → slot `9`). Higher-numbered
  Chords include ultrasonic frequencies; verify electrically/acoustically.

### Infusion + Optical Pulse

- **B2 DO0–DO3 (Hardware PWM Burst)** on secondary Harp (`COM6`) fires finite
  `1–500 Hz` (`1–99%` duty, `<= 65,000 ms`) bursts autonomously from one
  `PwmStart` command per trial.
- **P2 DO**, **P2 DIO**, **LED0**, and **LED1** default to **Hardware MCU**
  (`Pulse*`, whole `1–60,000 ms`) and can switch individually to **PC-timed**.
- **P2 DIO safety:** uses `MimicPort2Valve = DIO2` (requires Behavior firmware
  `>= 3.4`; current rig board is FW `2.5` — keep using `P2 DO` until upgraded,
  and leave P2 valve/supply-return unused).
- **LED0 / LED1 laser modulation:** constant-current `2–100 mA` (`0.10–5.00 V`
  in `0.05 V` steps). Wire a **50 Ω (`>= 0.5 W`) shunt resistor** directly
  across `A` (`Mod+`) and `K` (`Mod-`). **Never short `K` to Harp `GND`.**

### Taskdesigner (custom tasks)

- Open via the startup prompt, **Open Taskdesigner…**, or the **Taskdesigner**
  menu.
- **Step 1 (Hardware & Ports):** read-only COM scan, B1/B2/Sound Card
  assignment, per-camera save mode and native trigger pin routing (`DO0`/`DO1`/
  `B2:DO0`/`B2:DO1`), device labels, and customizable CSV filenames.
- **Step 2 (Protocol):** build multi-step timelines (`Wait`, `Play sound`,
  `Await response`, `Branch`, `Reward`, `TTL pulse`, `Optical train`, `Marker`,
  `Repeat`), named conditions, built-in templates, and JSON import/export.

## Validated rig defaults

| Setting | Default |
|---|---|
| Camera 0 | Serial `20276339`, `200 Hz`, `1400 us`, ROI `480×360` at `(0, 60)` |
| Camera 1 | Serial `22038047`, `60 Hz`, `1400 us`, ROI `360×270` at `(236, 172)` |
| Ports | Primary Harp `COM5`, Secondary Harp `COM6`, Sound Card `COM3` |
| Video format | `GPU H.264 NVENC (.mp4)` (`-bf 0`, `-color_range pc`, QP 20, fragmented MP4); `CPU FMP4 (.avi)` fallback |
| DO3 markers | `100 ms` width, `1.000 s` interval (`1 Hz`, `10%` duty) Hardware PWM when eligible |
| Data root / logs | `C:\Users\sippylab\Desktop\Data\Videos`; app logs in `%LOCALAPPDATA%\two_camera\` (`recorder.log`, `camera_worker.log`, `native_fault.log`) |

## Saved data

Each session folder (`<data_root>\<subject>\<subject>_<session>_<timestamp>\`)
stores only the files applicable to the selected sources and program:

- **Videos & frame times (Record videos mode only):** `*_cam0.mp4`,
  `*_cam1.mp4`, `VideoTimestamps_cam0.csv`, `VideoTimestamps_cam1.csv`
  (`host_elapsed_s,camera_timestamp_ns`).
- **Harp hardware streams:** `CameraPulses_cam0.csv`, `CameraPulses_cam1.csv`
  (`harp_elapsed_s`), `PiezoTrace.csv` (`harp_elapsed_s,voltage_v`, 1 kHz), and
  optional `B2_PiezoTrace.csv` / behavioral `.bin`.
- **Outputs & trials:** `DO2Pulses.csv`, `DO3Pulses.csv`, `P0/P1/P2/LED/B2_DO*Pulses.csv`
  (`rising_host_elapsed_s`, `falling_host_elapsed_s`, …), `Trials.csv`, plus
  `recording_settings.json` and `recording_summary.json` (includes
  `recording_start_host_elapsed_s` for the camera-verification startup offset).

## Aligning Video, Piezo, Digital Outputs, and WaveSurfer

Four independent hardware clocks exist in a full rig session:

| Clock domain | Files | Notes |
|---|---|---|
| **PC clock** (`host_elapsed_s`) | `VideoTimestamps_cam*.csv` (col 1), `DO2Pulses.csv`, `DO3Pulses.csv`, `P0/P1/Optical/B2_DO*Pulses.csv`, `Trials.csv` | Shared `time.perf_counter() - t0` axis across all PC-logged events |
| **Harp clock** (`harp_elapsed_s`) | `CameraPulses_cam*.csv`, `PiezoTrace.csv` | 32 µs hardware ticks; anchored once to `t0` on the first Harp packet (~10–20 ms constant offset + ~35 ppm crystal drift vs. PC) |
| **FLIR camera clock** (`camera_timestamp_ns`) | `VideoTimestamps_cam*.csv` (col 2) | Best for checking exact frame-to-frame intervals |
| **NI / WaveSurfer clock** | `*.h5` (`Harp` = DO3, `Syringe` = DO2, `LFP`, `Cell`, `FP_*`) | Direct 20 kHz physical voltage recording (~50 ppm crystal drift vs. PC) |

### Recommended alignment workflow (sub-millisecond, zero drift)

1. **Check 1-to-1 frame integrity:** confirm `CameraPulses_cam*.csv` rows ==
   `VideoTimestamps_cam*.csv` rows == `.mp4` frame count (`dropped == 0`).
2. **Align NI / WaveSurfer ↔ PC clock (`host_elapsed_s`):**
   - Fit a linear regression (`t_PC = a1 * t_NI + b1`) between the DO3 rising
     edges on WaveSurfer's `Harp` channel and `rising_host_elapsed_s` in
     `DO3Pulses.csv`.
   - When frame counts match, **`VideoTimestamps_cam*.csv` (col 1,
     `host_elapsed_s`)** is already on this exact same `t_PC` clock as
     `DO3Pulses.csv`, `DO2Pulses.csv`, and `Trials.csv` (`~0.2 ms` STD, zero
     drift; only a constant ~1.4 ms camera exposure/readout offset).
3. **Align Harp (`PiezoTrace.csv` / `CameraPulses_cam*.csv`) ↔ PC clock:**
   - Fit a second linear regression (`t_PC = a2 * t_Harp + b2`) between
     `CameraPulses_cam0.csv` (`harp_elapsed_s`) and `VideoTimestamps_cam0.csv`
     (`host_elapsed_s`), and apply it to `PiezoTrace.csv` (or invert it to place
     everything on `t_Harp` or `t_NI`).
   - If you only need **Video ↔ Piezo** (without WaveSurfer), use
     `CameraPulses_cam*.csv` (`harp_elapsed_s`) directly — frame `i` matches row
     `i` on the exact same Harp crystal with zero drift.

## Automated tests

```powershell
$testPath = Join-Path '.pytest_tmp' ('run-' + [guid]::NewGuid().ToString('N'))
& 'C:\Users\sippylab\anaconda3\envs\rig\python.exe' -m pytest --basetemp $testPath
```

All tests use simulated serial, camera, and video devices (no real hardware is
opened).

## Required on-rig checks

Before relying on a new installation or hardware change for experiments:

- **FTDI Latency Timer (`1 ms`) & USB host controller split:**
  - Set **Latency Timer (msec) = `1`** in Device Manager (**Ports → USB Serial
    Port `COM3`/`COM5`/`COM6` → Properties → Port Settings → Advanced**).
  - Keep **FLIR USB3 cameras** on the motherboard **Intel USB 3.1** controller
    and **Harp Behavior boards (`COM5`/`COM6`)** on the separate **Renesas USB
    3.0** PCIe expansion card (verify in Device Manager → **View → Devices by
    connection**).
- **Acquisition & frame sync:** verify single-camera, dual-camera (`200 Hz` /
  `60 Hz`), Piezo-only (`~1,000 Hz`), and **Preview only** modes. Confirm
  `harp_parser_errors == 0`, exact row agreement between `CameraPulses_cam*.csv`,
  `VideoTimestamps_cam*.csv`, and `.mp4` frame counts, and DeepLabCut `.mp4`
  loading.
- **Outputs & electrical alignment:** verify DO2/DO3/P0/P1/optical/B2 PWM edges,
  widths, and Stop cancellation on WaveSurfer or an oscilloscope (use 12 V-rated
  equipment for P0/P1, a `50 Ω` shunt across `A`/`K` for LED0/LED1, and verify
  Sound Card slots/levels directly).
- **UI & cleanup:** verify panel docking/persistence across restarts, **Stop
  task** / **Finish current trial**, and that SpinView is closed before
  recording.
