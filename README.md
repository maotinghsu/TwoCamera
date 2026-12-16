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
| **Acute infusion + Whisker Stimulus** | Paired P1 (12 V supply) + optional DO2 syringe per trial + DO3 alignment markers | Trial count + post-trial tail |
| **Acute infusion + Sound** | Paired Sound Card (`COM3`) + optional DO2 syringe + optional control-only sound trials + DO3 alignment markers | Trial count + post-trial tail |
| **Random reward/infusion** | Repeated P0 (12 V) or DO2 pulses + independent DO3 alignment markers | Trial count + post-trial tail |
| **Go/NoGo** | Go/NoGo/catch trials, debounced 1 kHz Piezo lick scoring, P0 rewards, rolling d-prime + DO3 alignment markers | Trial or Hit target + tail |
| **Auditory Response** | Shuffled stored-sound protocols with ITI lick monitoring + DO3 alignment markers | Sound pool exhausted + tail |
| **Infusion + Optical Pulse** | Independent `P2 DO`, `P2 DIO`, `LED0`, `LED1`, and `B2 DO0–DO3` (Hardware PWM) trains + optional DO2 infusion + DO3 alignment markers | Trial count + post-trial tail |
| **Taskdesigner (`custom:*`)** | Custom multi-step / multi-condition protocols across B1, B2, and Sound Card + DO3 alignment markers | Trial count + post-trial tail |

### Random reward/infusion

- Select **P0 reward** (`0x0008`, 12 V supply) or **DO2 syringe pump**
  (`0x1000`, 5 V TTL); **B1 DO3** (`0x2000`) runs independently as pure
  periodic alignment pulses (DO3 mirroring is permanently disabled).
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
  (written live as `host_elapsed_s,camera_timestamp_ns`, then aligned on Stop to
  `host_elapsed_s,camera_timestamp_ns,harp_elapsed_s` from B1-aligned
  `CameraPulses_cam*.csv` 1-to-1 or via host-to-Harp linear fit fallback).
- **Harp hardware streams:** `CameraPulses_cam0.csv`, `CameraPulses_cam1.csv`
  (`harp_elapsed_s`), `PiezoTrace.csv` (`harp_elapsed_s,voltage_v`, 1 kHz), and
  behavioral `.bin`. When Secondary Harp (`B2`) is enabled: `B2_P2DI_Events.csv`
  (`edge,state,harp_elapsed_s,b2_harp_elapsed_s,host_elapsed_s`), optional
  `B2_PiezoTrace.csv` (`harp_elapsed_s,voltage_v`), and B2-triggered
  `CameraPulses_cam*.csv` are automatically aligned onto **B1's Harp clock** on
  Stop.
- **Outputs & trials:** `DO2Pulses.csv`, `DO3Pulses.csv`, `P0/P1/P2/LED/B2_DO*Pulses.csv`
  keep existing `rising_host_elapsed_s` / `falling_host_elapsed_s` columns and
  append B1-aligned `rising_harp_elapsed_s` / `falling_harp_elapsed_s` columns;
  `Trials.csv`, `SoundPlayback.csv`, `ResponseStat.csv`, `sounds.csv`, and
  `GoTone_StateTransitions.csv`/`StateTransitions.csv` likewise preserve their
  legacy host-clock columns (`elapsed_time_s` / `timestamp_s`) and include
  B1-aligned `*_harp_elapsed_s` / `harp_elapsed_s` columns;
  `recording_settings.json` and `recording_summary.json` (including
  `recording_start_host_elapsed_s` and `clock_alignment`) record full metadata.

## Aligning Video, Piezo, Digital Outputs, and WaveSurfer

TwoCamera uses **B1's Harp clock (`harp_elapsed_s`)** as the canonical session
clock across all programs (all 7 built-in programs + Taskdesigner):

- **Hardware wiring:** tee **B1 `DO3`** to both **B2 `P2DI`** (`Port 2 DI`) and
  **WaveSurfer `AI19`** (`Harp` channel). B1 `DO3` is reserved strictly for
  pure periodic alignment pulses; all DO3 mirroring modes (reward sync, sound
  TTL, Random reward mirror, and Taskdesigner DO3 steps/mirroring) are
  disabled.
- **B1-only tasks (B2 disabled):** no board-to-board alignment is performed
  (`clock_alignment.mode == "b1_only"`, no `B2_P2DI_Events.csv`); B1 Harp
  streams use B1's Harp clock directly.
- **Dual-board tasks (B2 enabled):** B1 `DO3` alignment pulses are forced ON
  automatically. B2 clears `ENABLE_ENCODERS` (`Reg 82`) bit `4` for the run
  (restoring it on Stop — B2 Port 2 cannot simultaneously act as a quadrature
  encoder), records every `P2DI` transition to `B2_P2DI_Events.csv`, and on
  Stop fits `t_B1 = slope * t_B2 + intercept_s` from matched `(B2 P2DI, B1 DO3)`
  Harp edges (~9–14 µs accuracy, zero relative drift) to align `B2_PiezoTrace.csv`,
  B2-triggered `CameraPulses_cam*.csv`, `B2_P2DI_Events.csv`, and `B2_DO*` pulse
  logs onto B1's Harp clock. `recording_summary.json["clock_alignment"]`
  stores the exact `slope`, `intercept_s`, `slope_offset_ppm`, and residuals.
- **WaveSurfer (`*.h5`):** WaveSurfer recording stays unchanged (20 kHz
  `AI19 = Harp`).

| Clock domain | Files | Notes |
|---|---|---|
| **B1 Harp clock** (`harp_elapsed_s`, canonical) | `CameraPulses_cam*.csv`, `VideoTimestamps_cam*.csv` (col 3), `PiezoTrace.csv`, `B2_PiezoTrace.csv` (aligned), `B2_P2DI_Events.csv` (`harp_elapsed_s`), `*_harp_elapsed_s` in `DO*/P*/Optical/B2_DO*/Trials/SoundPlayback`, `harp_elapsed_s` in `ResponseStat.csv`, `sounds.csv`, `*StateTransitions.csv`, `TaskEvents.csv` | 32 µs hardware ticks anchored once to `t0`; all B2 Harp streams aligned to B1 via `B1 DO3 → B2 P2DI` |
| **PC clock** (`host_elapsed_s`, `elapsed_time_s`, `timestamp_s`) | `VideoTimestamps_cam*.csv` (col 1), `rising_host_elapsed_s`/`falling_host_elapsed_s` in pulse/trial CSVs, `elapsed_time_s` in `sounds.csv` & `*StateTransitions.csv`, `timestamp_s` in `ResponseStat.csv` | PC `time.perf_counter() - t0`; preserved for backward compatibility (e.g., `FP_wavesurfer_viewer`) |
| **FLIR camera clock** (`camera_timestamp_ns`) | `VideoTimestamps_cam*.csv` (col 2) | Best for checking exact frame-to-frame intervals |
| **NI / WaveSurfer clock** | `*.h5` (`Harp` = B1 DO3 on `AI19`, `Syringe` = DO2, `LFP`, `Cell`, `FP_*`) | Direct 20 kHz physical voltage recording (unchanged) |

### Recommended alignment workflow (sub-millisecond, zero drift)

1. **Check 1-to-1 frame integrity:** confirm `CameraPulses_cam*.csv` rows ==
   `VideoTimestamps_cam*.csv` rows == `.mp4` frame count (`dropped == 0`).
2. **Align NI / WaveSurfer ↔ B1 Harp clock (`harp_elapsed_s`):**
   - Fit a linear regression (`t_B1 = a * t_NI + b`) between WaveSurfer `AI19`
     (`Harp`) edges and `DO3Pulses.csv` (`rising_harp_elapsed_s`) — or
     `B2_P2DI_Events.csv` (`harp_elapsed_s`) when B2 is enabled (~14 µs STD, zero
     drift across B1, B2, and WaveSurfer).
   - For legacy tools reading `host_elapsed_s` (e.g. `FP_wavesurfer_viewer`),
     `DO3Pulses.csv` (`rising_host_elapsed_s`), `P0Pulses.csv`, `Trials.csv`, and
     `VideoTimestamps_cam*.csv` col 1 remain unchanged.
3. **Align Video ↔ B1 Harp clock:**
   - `VideoTimestamps_cam*.csv` already includes `harp_elapsed_s` (col 3) directly
     on B1's Harp clock (copied 1-to-1 from B1-aligned `CameraPulses_cam*.csv`,
     or mapped via the robust host-to-Harp fit if frame counts differ), so
     video frame `i`, `PiezoTrace.csv`, `B2_PiezoTrace.csv`, `B2_P2DI_Events.csv`,
     `ResponseStat.csv`, `sounds.csv`, `*StateTransitions.csv`, and all
     `*_harp_elapsed_s` columns share the same `B1_harp_elapsed_s` axis.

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
