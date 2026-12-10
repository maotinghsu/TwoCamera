# Two-Camera FLIR Recorder

Standalone Windows recorder for one or two FLIR Spinnaker cameras and the Harp
Behavior AnalogInput0 Piezo detector. Camera 0, Camera 1, and Piezo can be
selected independently, including Piezo-only sessions; Go/NoGo and Auditory
Response require Piezo recording. The GUI keeps all
settings, previews, the live Piezo trace, recording controls, timing, output
paths, and errors in one window. Tasks can save camera videos or show live
camera previews while saving the other task data.

The camera configuration and recording pipeline are derived from
`C:\Users\sippylab\Desktop\gonogo_task`. Recording uses the same validated Harp
Behavior camera registers and the required startup order:

1. Stop both Harp camera outputs.
2. Set the selected camera frequencies.
3. Arm every selected FLIR camera.
4. Start only the selected Harp camera outputs.
5. Confirm that every selected camera has delivered a complete frame in
   triggered acquisition.
6. Start the selected program and its configured outputs.

TwoCamera allows up to two seconds for camera verification in both video modes.
If a selected camera misses the deadline, startup reports its channel and
serial number, stops the triggers, and releases the hardware before any task
trials or pulses begin. **Stop task** also cancels the frame check. Sessions
with no selected cameras skip this check.

The Sound Card on COM3 opens only for Acute infusion + Sound, Go/NoGo,
Auditory Response, or an explicit sound test. P0 rewards are available in Random
reward/infusion and the behavioral programs. Go/NoGo scores debounced Piezo licks;
Auditory Response records passive sound presentations with ITI lick monitoring.
During recording it enables only the selected camera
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
Python 3.10, PySide6, NumPy, OpenCV, `imageio-ffmpeg` (for `h264_nvenc`),
PySerial, PySpin, and pytest.

## Normal workflow

1. Select any combination of Camera 0, Camera 1, and Piezo Detector. At least
   one source must remain selected. The two behavioral programs require Piezo.
2. Confirm serial numbers, frame rates, exposure, ROI, data root, subject, and
   session name. Independently select **DO2 — Syringe pulse** and/or
   **DO3 — Recording markers**, or leave both unchecked for the infusion programs.
   Behavioral programs instead show their own session and reward settings.
   **Test DO2 Pulse** and **Test DO3 Pulse** each send one immediate pulse using
   that output's displayed width, even when its recording checkbox is unchecked.
   Tests ignore syringe delay, run one at a time, and are available only while
   idle or previewing. During Piezo Preview they reuse COM5 without resetting
   the incoming stream.
3. Click **Start Preview**. Camera-only Preview is free-running and does not
   open Harp. Piezo Preview streams from COM5; if it fails during a mixed
   Preview, the camera previews remain active and the warning is shown inline.
4. Adjust framing. Stop or restart preview after changing settings if desired.
5. Set **Camera mode** to **Record videos** or **Preview only** (and choose
   **Video format** — defaults to **GPU H.264 NVENC (.mp4)**, with
   **CPU FMP4 (.avi)** selectable), then click **Start task**. Standalone
   preview is released and the selected cameras restart with Harp hardware
   triggers in either mode.
6. Click **Stop task**, use an automatic `HH:MM:SS` duration in the alignment
   program, or let a trial program finish its trials and post-trial recording.

Task settings, including Camera mode and Video format, are locked while
running. After Stop, all hardware is released and the last displayed frames
remain visible. Start Preview explicitly for another framing check.

## Camera mode during a task

**Camera mode** applies to all selected cameras and is saved between launches.
It defaults to **Record videos**, including when loading older settings.

| Mode | Live camera images | Video file + frame timestamps | Other task data |
|---|---|---|---|
| Record videos | Yes | Saved for each selected camera | Saved |
| Preview only | Yes | Not created | Saved |

Both modes keep the configured Harp camera trigger rates, exposure and ROI,
all seven programs' pulse/trial timing, and their normal stopping behavior.
Preview-only tasks still create a session folder with `CameraPulses_cam*.csv`,
selected Piezo data, output/trial logs, settings, and the final summary.
They do not open video writers or create `VideoTimestamps_cam*.csv` files.

The separate **Start Preview** button is a framing check: cameras free-run,
no task program runs, and no session files are created. A **Preview only** task
instead uses hardware triggers and records the task data. The running indicator
and camera metrics state whether videos are saved; trigger-rate checks remain
active even when videos are not saved.

When **Record videos** is active, FLIR acquisition sets `StreamBufferHandlingMode` to **OldestFirst** (with manual 64-buffer allocation where supported) so burst-rate frames queue instead of being overwritten, while tracking FLIR hardware `GetFrameID()` gaps in `summary` diagnostics without changing CSV schemas; standalone preview and preview-only tasks keep **NewestOnly** for low latency. The Harp controller never calls `reset_input_buffer()` during trigger stop/frequency/start transitions and drains trailing camera-pulse, Piezo, and USB3 frames before closing on Stop. When **Record videos** is active, **Video format** selects between
**GPU H.264 NVENC (.mp4)** (default; out-of-process FFmpeg `h264_nvenc` with
`-bf 0`, full-range `pc` luma, `constqp` QP 20, short GOP, and fragmented
`.mp4` for DeepLabCut compatibility and crash tolerance) and
**CPU FMP4 (.avi)** (OpenCV fallback). If FFmpeg/`h264_nvenc` is unavailable,
fails to open, or a camera's ROI is smaller than `160 × 128` pixels (RTX 2060
NVENC hardware minimum), TwoCamera falls back automatically to
**CPU FMP4 (.avi)** and shows a warning in the status strip.

Choose the mode and format before **Start task**; changing them mid-task is not
supported. When neither camera is selected, both selectors are disabled and
retain their choices for the next camera task (**Video format** is also
disabled in **Preview only** mode). Piezo-only sessions continue to work
normally.

## Go/NoGo and Auditory Response

These programs run inside TwoCamera; the standalone task projects are not runtime
dependencies. They share TwoCamera's camera selection, video mode, exposure, ROI,
Behavior/Sound Card ports, and Piezo calibration. Selecting a program never fires
hardware. Task controls are locked while running.

Each program has independent Session, Trials, Lick / reward, and Sound tabs.
On first use, TwoCamera copies the task-specific settings from
`%LOCALAPPDATA%/gonogo_task/last_session.json` and
`%LOCALAPPDATA%/aud_response_task/last_session.json`, plus auditory sound protocols.
It then saves its own copies in `%LOCALAPPDATA%/two_camera/settings.json` without
modifying the originals. Shared camera/video/port settings are not imported.
Missing values use the original task defaults; invalid values are shown in the
settings panel and block Start until corrected. **Reset task settings to defaults**
clears a failed import. Legacy reward-sync DO2 settings migrate to DO3.

**Go/NoGo** retains independent Go and catch probability draws, catch scoring,
late-lick ITI prolongation, separate Go/NoGo response windows, and the false-alarm
timeout. Non-catch Hits earn P0 reward; misses and catch trials do not. Choose a
total-trial target or a rewarded-Hit target (which has no total-trial cap).
Alignment sounds remain on Hit and catch onset; a false alarm uses either the
alignment sound or the selected punishment sound. The results panel shows a state
raster and outcome counts. Rolling Hit/false-alarm rates and d-prime use the latest
20 non-catch Go and 20 non-catch NoGo trials, shown after 50 completed trials.

**Auditory Response** expands `ID:repeats`, shuffles the pool, and plays every
scheduled presentation. Zero-repeat entries are accepted if another sound has a
positive repeat count. Saved protocols can be selected, saved, or deleted. ITI
licks are logged with debounce; late licks can prolong the ITI up to the original
prolongation rule. Trials are passive: no scored response window or automatic
reward. The results panel shows a state raster and per-sound presentation counts,
including zero-repeat entries. A sound already presented remains in that count
if Stop interrupts its hold, while the trial is marked aborted. Tone hold
sets trial timing; stored clips play naturally, including into the recording tail.

The **State raster** shows up to the latest 10 trials with whole-number trial
labels and aligns each row to its own ITI start at **0 s**. Colored
horizontal bars show state durations; vertical colored marks identify transitions
and instantaneous outcomes. Yellow lick dots overlay the current state without
breaking its bar. An active bar grows live and ends when its trial completes or
is aborted, so it never extends through the recording tail. **Legend**, beside
the raster tabs, shows the color key without covering trials. These are display
coordinates only: the state CSVs and Piezo files retain their shared session clock.

**Manual reward (Shift+1)** delivers the program's P0 pulse during an active task.
Repeated requests cannot accumulate; reward requests are serialized with task
rewards. **Test reward (P0)** uses the same acknowledged output path while idle or
previewing, without resetting an active Piezo reader. Optional DO3 synchronization
uses one combined P0/DO3 command per edge. These programs do not drive DO2/P1 or
send independent start/periodic/stop DO3 markers. Output configuration is restored
on shutdown. Behavioral sound values retain the original 0–255 setting range. The
[Sound Card register specification](https://github.com/harp-tech/device.soundcard/blob/main/device.yml)
defines 0–31 as stored sound IDs and 32+ as frequencies in Hz; these values are
preserved rather than reinterpreted as extra stored slots. The card must acknowledge
each command, and Play is never automatically retried. Shutdown stops sound and
returns attenuation to the task's working level so idle muting does not silence
a later Acute infusion + Sound session.

**Stop task** is available during startup and cancels before the next startup
stage when a device operation is in progress. During a task it immediately
cancels the active trial and pending rewards, stops
sound, and finalizes without a recording tail. **Finish current trial** completes
the active trial, including any false-alarm timeout, then records the configured
tail. Immediate Stop remains available during that wait. Manual rewards are
disabled during stopping and the tail. Interrupted trials are marked aborted or
error in `Trials.csv` and are not counted as completed responses or rewarded Hits.

### Mandatory Piezo recording and behavioral files

Piezo is always enabled for these programs, including **Preview only** camera
mode and sessions without cameras. Every decoded Harp AnalogInput0 sample is
saved in `PiezoTrace.csv` with the unchanged `harp_elapsed_s,voltage_v` schema.
The UI can reduce display updates; it never decimates saved data. The same reader
also writes `GoNoGo.bin` or `AudResponse.bin` using the original little-endian
elapsed double followed by the original signed 16-bit ADC channel values.
There is no NI-board dependency for Piezo acquisition.

Trials wait for a valid sample after camera startup (two-second timeout). A
one-second sample stall, reader error, or required log write failure stops the task
and records an error. Host task events and re-anchored Harp sample timestamps use
the same session elapsed axis; lick-derived events retain accepted sample times.
Pulse CSV timestamps describe host commands, not measured electrical edges.

Each program retains its original folder hierarchy:

```
<data_root>/<experimenter>/<experiment>/<subject>_<experiment>_<timestamp>/
```

Names are sanitized and repeated timestamps receive a collision suffix. Files
include `recording_settings.json`, `recording_summary.json`, `task_parameters.txt`,
`PiezoTrace.csv`, the task's binary stream, `Trials.csv`, `sounds.csv`,
`P0Pulses.csv`, optional reward `DO3Pulses.csv`, and selected-camera trigger logs.
Go/NoGo retains `GoTone_StateTransitions.csv`, `ResponseStat.csv`, and the
configurable `performance_metrics.csv` / `.png` exports. Auditory Response retains
`StateTransitions.csv`. Existing behavioral CSV columns are preserved. PNG export
runs in the GUI after finalization, including window closure, and uses the complete
performance CSV. Preview-only tasks create no AVI or video frame-timestamp files.

Software tests use simulated serial/camera devices. Before animal use, verify on
the rig: continuous approximately 1 kHz Piezo data through rewards, P0 delivery and
optional DO3 electrical alignment, sound slots/levels, and actual camera rates.

### Silent Chords in the Sound Card utility

The current **Chords** protocol requests slots **2–9**; **Whitenoise** requests
**15–18**. A Play acknowledgement confirms that the card accepted the command,
not that a stored waveform is present or producing audio. If the same slot is
silent in the card's own utility and in both task applications, inspect the
card's stored audio and output path before changing task timing or sound IDs.

The original Chords files on this rig are in:

```text
C:\Users\sippylab\Desktop\Megha\Data\Behaviour And Sounds\BonsaiSounds\Chords
```

For restoring the current protocol's original ordered bank, the mapping is:

| Source file | Sound Card slot |
|---|---|
| chord_1.wav | 2 |
| chord_2.wav | 3 |
| chord_3.wav | 4 |
| chord_4.wav | 5 |
| chord_5.wav | 6 |
| chord_6.wav | 7 |
| chord_7.wav | 8 |
| chord_8.wav | 9 |

All eight originals contain nonzero, mono 16-bit PCM audio at 96 kHz, approximately
100 ms each. The higher-numbered Chords include ultrasonic frequencies; verify
electrical/acoustic output on the rig rather than relying on audibility alone.
Restore only the intended Chords slots, retaining the working white-noise and
Go/NoGo sounds. The [Harp Sound Card documentation](https://github.com/harp-tech/device.soundcard#interface)
describes its dedicated loading utility and separate USB connection for sound
loading. TwoCamera triggers stored sounds; it does not upload or replace them.

## Recording programs

Choose a program in the Recording Session dropdown. Changing the dropdown
never triggers hardware. Settings are retained independently for P1, sound,
random reward/infusion, Go/NoGo, Auditory Response, and optical trials, including their pulse widths. Existing installations default
to the original alignment program without changing saved output selections.

| Program | Activity | Automatic end |
|---|---|---|
| Acute infusion | One delayed syringe pulse, optional independent DO3 markers | Existing duration control, or manual Stop |
| Acute infusion + Whisker Stimulus | One P1 supply pulse and optional syringe pulse per trial | Trial count, then post-trial recording |
| Acute infusion + Sound | Paired sound + optional syringe pulse per trial, plus optional control-only sound trials; DO3 sends recording markers or sound playback TTLs | Trial count (paired + control), then post-trial recording |
| Random reward/infusion | One P0 reward or DO2 infusion pulse per trial, mirrored on DO3 | Trial count, then post-trial recording |
| Go/NoGo | Go/NoGo/catch trials, lick scoring, P0 rewards | Total trials or rewarded Hits, then recording tail |
| Auditory Response | Shuffled sound repetitions with Piezo recording | Sound pool exhausted, then recording tail |
| Infusion + Optical Pulse | Independent P2 DO/DIO pulse trains and optional DO2 infusion, with DO3 alignment markers | Trial count, then post-trial recording |

DO3 is selectable in the first three programs and the optical program, and always mirrors delivery in
Random reward/infusion. P1 and sound cannot be active together.
Unchecking DO2 permits stimulus-only trials. Trial modes disable, but preserve,
the old recording-duration setting. The P1/sound defaults are:

- Initial delay: 30 s; total trials: 1; ITI: uniformly sampled from 5–7 s.
- Syringe offset: 0 s; syringe width: the saved width (15 s for fresh settings).
- P1 width: 100 ms (range 1–60,000 ms).
- Sound Card: COM3; stored Sound ID 29 (range 0–31); playback duration: 1 s.
- Optional **Control sound (no infusion)**: unchecked by default; stored Control Sound ID 30 (range 0–31, must differ from Sound ID); control duration: 1 s; control trials: 1; trial order: Randomly shuffled (or Alternating, Control first, Infusion first).
- **DO3 mode** in Acute infusion + Sound: **Recording markers** (default) or **Sound playback TTL**.
- Post-trial recording: 5 s. With DO3 recording markers selected, this must be at least two marker widths.

The **initial delay** runs from camera-triggered recording start to the first
activity. A positive syringe offset starts the syringe after P1/sound; a
negative offset starts it first. Negative offsets never cause an output before
the initial delay. The **ITI** runs from the end of both activities to the next
trial's first activity; equal minimum/maximum values give a fixed interval.
There is no ITI after the last trial. The post-trial period includes the final
DO3 marker. All activities use the shared clock, but independent serial commands
can have millisecond-scale skew. Summary timing diagnostics report observed
command lateness and pairing-offset error; they are not electrical measurements.

P1 is **SupplyPort1**, mask `0x0010`, on the 12 V poke connector—not its digital
pin (`0x0002`). The app reads register 45, disables only P1's autonomous pulse
bit for direct Set/Clear control, and restores the original mask on close. It
does not change P0 in the P1 program or use PWM trains. P1 must be externally powered and connected
to a compatible load. Use 12 V-rated measurement equipment, not an unprotected
TTL input, for validation.

Sound playback uses the stored clip, unchanged in level/calibration. The app
sends Stop at the selected duration; a shorter clip can finish earlier and is
not looped. Sound IDs 32 and above are rejected because the card interprets
them as frequencies. Play is not retried automatically (which could replay the
clip); failed acknowledgements abort the trial program and trigger safe cleanup.
When **Control sound (no infusion)** is checked, the session schedules both the
paired sound trials (`Total trials` in Trial Timing) and the control sound trials
(`Control trials`) using the selected **Trial order** (`Randomly shuffled`,
`Alternating`, `Control first`, or `Infusion first`) and the shared ITI range.
Control sound trials never trigger a DO2 syringe pulse and ignore syringe offset.
When **DO3 mode** is set to **Sound playback TTL** (with DO3 enabled), DO3
sends a `single` TTL pulse matching each paired and control sound playback
instead of start, periodic, and stop alignment markers. The app clears DO3's
autonomous pulse bit in register 45 for the session and restores it on cleanup.

**Test P1 Pulse**, **Test Sound**, and **Test Control Sound** appear in their
corresponding programs. In Acute infusion + Sound with **DO3 mode** set to
**Sound playback TTL**, the sound test buttons become **Test Sound + DO3** and
**Test Control Sound + DO3** and also pulse DO3 on the Harp Behavior board.
They send one immediate stimulus using the displayed settings, without a syringe
pulse. All tests are mutually exclusive, work only while idle/previewing, and
never create a recording. Manual Stop, closure, or a trial error cancels pending
activity, lowers P1/DO2 and stops sound before finalizing DO3 and acquisition.
The settings panes scroll when resized; recording controls, trial progress, and
errors remain in the fixed control strip.

### Random reward/infusion

Select **P0 reward** or **DO2 syringe pump**. Only the selected delivery output
pulses, and **DO3 mirrors every pulse**, including an early falling edge on Stop.
There are no independent start, periodic, or final DO3 markers in this program.
The hidden DO2/DO3 selections and marker settings from other programs are
preserved and do not control this mode.

| Setting | Default | Range |
|---|---|---|
| Delivery output | P0 reward | P0 or DO2 |
| P0 pulse width | 100 ms | 1–60,000 ms |
| DO2 pulse width | 15 s | 0.001–86,400 s |
| Initial delay | 30 s | 0–86,400 s |
| Total trials | 1 | 1–1,000,000 |
| ITI minimum / maximum | 5 / 7 s | 0–86,400 s; minimum ≤ maximum |
| Post-trial recording | 5 s | 0–86,400 s |

P0 and DO2 remember separate widths when switching outputs. The first pulse
starts after the initial delay. After each completed pulse except the last,
the app samples a uniform random ITI in the chosen range and waits from that
pulse's falling edge to the next pulse's rising edge. Equal bounds give fixed
intervals. Recording ends after the last pulse plus post-trial recording;
initial and post-trial delays may both be zero. **Auto-stop after** is disabled
and ignored here, with its saved value retained for other programs.

P0 is the 12 V **SupplyPort0** reward output (`0x0008`), not the Port0 digital
pin. Each rising edge uses one U16 write to register 34, and each falling edge
uses one write to register 35: `0x2008` for P0 + DO3 or `0x3000` for DO2 + DO3.
This avoids separate serial-command spacing between delivery and alignment.
The app saves register 45, disables autonomous pulse timers only for the chosen
delivery output and DO3, and restores the saved configuration after cleanup.
Pulses use host timing, as in the other programs; scheduling/USB latency and
the shared transport's 2 ms command spacing limit very short pulse accuracy.
Physical edge skew and width must be checked on the rig, not inferred from CSVs.

**Test delivery + DO3** sends one paired pulse using the displayed output and
width while idle or previewing. It creates no recording and restores the board's
pulse configuration afterward. Stop, closure, and errors cancel future trials
and clear both lines together. Unconfirmed commands are retried up to three
times; cancellation prevents additional HIGH attempts.

The session contains `Trials.csv`, `DO3Pulses.csv`, and either `P0Pulses.csv` or
`DO2Pulses.csv`. Both pulse files use the existing four columns, `pulse_type=single`,
and identical confirmed command timestamps for each paired pulse. These are
host command times, not measurements of the output voltages. The summary stores
the `random_reward` settings, selected output, completed/aborted trial counts,
and `p0`/`do2`/`do3` acknowledgement, width, and error diagnostics. Trial rows
record the actual sampled ITI; the first row has preceding ITI zero.

### Infusion + Optical Pulse

This program uses the breakout connected to **P2** for optical triggering,
**DO2** for the syringe pump, and **DO3** for recording alignment. It never opens
the Sound Card. Its trial, pump, alignment, and optical settings are saved in an
independent `optical` profile; switching programs does not change another
program's pump or marker settings. Existing saved program selections are retained.

Each of **P2 DO** and **P2 DIO** has an independent enable selection, delay from
optical zero, pulse width, onset-to-onset interval, and pulses per trial. At least
one optical channel must be selected. A count of one gives a single pulse and
ignores the interval. Both enabled protocols repeat on every trial.

The channels share a scheduled **optical zero**, not an observed electrical edge.
Their nonnegative delays are measured from this reference. The syringe offset
can be negative or positive. As in the other paired programs, a negative syringe
offset shifts optical zero later so the syringe cannot start before the initial
delay or preceding ITI. For example, an offset of -0.5 s starts infusion first;
optical zero is 0.5 s later, and a P2 channel with a 0.2 s delay starts 0.7 s after
infusion. Each trial finishes only when the pump and both optical trains finish.
The random ITI starts then; the recording tail starts after the final trial.

Defaults are one trial after 30 s, ITI 5–7 s, a 5 s recording tail, and a
15 s infusion at zero offset. DO2, DO3, and P2 DO are selected initially; P2 DIO is
not. Each optical protocol defaults to one 100 ms pulse at zero delay, with a
1 s interval stored for repeated pulses. DO3 defaults to 100 ms markers every
10 s, plus start and final markers. Uncheck DO2 for optical-only trials.

- **B2 DO0–DO3 (Hardware PWM Burst)** (optional secondary Harp Behavior board,
  default `COM6`, tabbed `DO0`, `DO1`, `DO2`, and `DO3` channels sharing one
  COM port): programs `PwmFrequencyDO*` (`60`–`63`), `PwmDutyCycleDO*` (`64`–`67`),
  `PulseDO*` (`56`–`59`), and `OutputPulseEnable` (`45`), then fires an entire
  finite pulse train from a single `PwmStart` (`68`, mask `0x01`/`0x02`/`0x04`/`0x08`)
  command per trial with zero inter-pulse USB/PC jitter. Supports `1–500 Hz` and
  `1–99%` duty cycle leaving at least `2 ms` LOW between pulses (burst total
  `<= 65,000 ms`), records `B2_DO0Pulses.csv`–`B2_DO3Pulses.csv`, stops
  immediately via `PwmStop` (`69`) + `OutputClear` on Stop, and restores all
  registers on cleanup. `B2 DO0`/`B2 DO1` cannot run Hardware PWM while routed
  to trigger an enabled camera.
- **P2 DO**, **P2 DIO**, **LED0**, and **LED1** in **Infusion + Optical Pulse**
  each include a **Pulse timing** selector that defaults to **Hardware MCU**
  (`PulseDOPort2` reg `48`, `PulseSupplyPort2` reg `49`, `PulseLed0` reg `50`,
  `PulseLed1` reg `51`, paired with `OutputPulseEnable` reg `45`) and can be
  switched individually back to **PC-timed**:
- **Hardware MCU (`Pulse*`):** accepts whole-millisecond widths from `1–60,000 ms`
  (`>= 2 ms` LOW gap between pulses). Each pulse sends only an acknowledged
  `OutputSet`, and the board drives the falling edge automatically (while
  **Stop task** or cleanup sends `OutputClear` immediately to abort an active
  pulse). Multi-pulse onset intervals remain PC-triggered and anchored to the
  first pulse onset.
- **PC-timed:** software-timed `OutputSet`/`OutputClear` (`>= 2 ms` HIGH and LOW
  durations, supporting fractional milliseconds), where Windows scheduling,
  serial traffic, and acknowledgements can extend edges and late commands stretch
  the train while retaining its LOW gap.

**Test P2 DO pulse** and **Test P2 DIO pulse** each emit one immediate pulse at
the displayed width while idle or previewing (`P2 DO` honors the selected
**Pulse timing** mode), without resetting Piezo recording. Tests ignore delay
and count. Task settings and tests are locked while running. **Stop task**
cancels future pulses and clears active optical and pump outputs, without a
recording tail; the normal final DO3 marker is retained.

**P2 breakout wiring and firmware:** connect the LED driver's compatible TTL
input to the breakout's DO or DIO, and share GND. P2 DO uses `DOPort2` (`0x0004`),
which is distinct from the pump's main-board DO2 (`0x1000`). Current Harp firmware
does not implement direct DIO output commands. The DIO protocol therefore uses
`MimicPort2Valve = DIO2` (register 119, value 3), driven by `SupplyPort2` (`0x0020`),
as described in the [Harp mirroring documentation](https://github.com/harp-tech/device.behavior/blob/main/docs/articles/mimic-poke-signals.md).
This also switches the P2 valve/supply-return output: **leave P2's valve/load and
supply-return connection unused, and do not connect the TTL input to +12V**.
P0/P1 supply outputs are not used by this program.

Released Harp Behavior firmware through 3.3 can acknowledge mirroring commands
while leaving DIO as a pulled-up input. The [upstream DIO mimic fix](https://github.com/harp-tech/device.behavior/pull/52)
is in the 3.4 source. TwoCamera checks the reported firmware version before
writing the mimic register, then reads the board's DIO GPIO state after clearing
the source. If it still reads HIGH, the test or task stops with an error. Use
P2 DO until the board has firmware containing the fix. Harp provides
[3.4 preview binaries](https://github.com/harp-tech/device.behavior/actions/runs/42282438566)
for hardware revisions 1.1, 1.2, 2.0, and 2.1. Match the firmware to the Behavior
board revision. GPIO readback checks the board's logic state. Measure the
breakout voltage at DIO and GND separately.

Conflicting P2 encoder, serial timestamp, or mimic configurations block DIO
startup with a specific error. Only selected P2 outputs have their autonomous
pulse function disabled. Cleanup checks DIO LOW and restores saved pulse/mimic
settings; if LOW cannot be confirmed, it reports an error and retains the mimic
route so further clearing remains possible. The firmware cannot directly restore
DIO input direction: after use it remains driven LOW until another board
configuration or reset changes it. Check startup, shutdown, reset, and power-on
levels on the rig before using an LED driver; software cleanup is not an
electrical interlock. No firmware flashing is performed by TwoCamera.

Enabled channels create `P2DOPulses.csv`, `P2DIOPulses.csv`, `LED0Pulses.csv`,
and/or `LED1Pulses.csv`:

```text
trial_index,pulse_index,scheduled_host_elapsed_s,requested_width_ms,requested_interval_s,rising_host_elapsed_s,falling_host_elapsed_s,host_width_ms,status,error
```

**LED0 / LED1 analog laser modulation (e.g., CNI `MDL-III-635-200mW`):** Harp
Behavior `LED0` (`L0`, Reg `73`/`75`, mask `0x0040`) and `LED1` (`L1`, Reg
`74`/`76`, mask `0x0080`) regulate constant current (`2–100 mA`), with
configurable **delay**, **frequency (`Hz`)**, and **duty cycle (`%`)** in both
**Infusion + Optical Pulse** and **Taskdesigner**. Wire a **50 Ω
($\ge 0.5\text{ W}$) shunt resistor** directly across `A` (`Mod +`) and `K` (`Mod -`) in
parallel with the laser modulation input to produce a programmable **0.10–5.00 V**
modulation range in `0.05 V` steps (`0 V` when OFF). Note that terminal `A`
is always wired to `+5 V` on the Harp PCB and `K` is the regulated low-side sink,
so measuring `A` to `GND` or measuring without a `50 Ω` shunt resistor across
`A`–`K` will read continuous `5 V`. **Do not short `K` to Harp `GND`**, and verify
`Mod -` isolation before connecting the laser.

Indices are one-based within the session/trial. `scheduled_host_elapsed_s` is
the scheduled first onset or the next onset adjusted to retain the LOW gap after
an extended pulse. Times use the existing shared session clock and describe
acknowledged host commands, not measured electrical edges. Unconfirmed times are
blank. Attempted pulses are flushed with `completed`, `cancelled`, or `error`
status; pulses cancelled before their scheduled start are not emitted or counted.
`Trials.csv` retains the four-column paired-trial schema. Summary sections
`p2_do`, `p2_dio`, `led0`, and `led1` report counts, progress, widths,
voltages/currents, acknowledgements, and errors.

### Taskdesigner (custom tasks)

On launch (`run_two_camera.bat` or `python -m two_camera`), TwoCamera asks
whether to open **Taskdesigner** before entering the main recording window. You
can also open it at any time while idle via **Open Taskdesigner…** beside the
**Program** selector (or from the **Taskdesigner** menu). The Taskdesigner
dialog supports native maximize/minimize title-bar controls, a resize grip, and
scrollable steps so both compact (`820 × 560`) and full-screen layouts remain
easy to use.

- **Step 1 — Hardware, Devices & Port Setup**: Taskdesigner opens on the
  device-first **1. Hardware, Devices & Port Setup** tab so complete experiments
  can be configured in one place:
  - **Harp Boards & Sound Card**: Scan connected COM ports read-only (`WHO_AM_I`,
    firmware version, board serial) and assign **Primary Behavior (B1)**, optional
    **Secondary Behavior (B2)** (checkbox + COM port), and **Sound Card** with
    live duplicate-COM conflict checks.
  - **Cameras, Triggers & Save Mode**: Enable Camera 0 / Camera 1, choose
    per-camera **Record video** or **Preview only** (plus quick **Record Both**
    / **Preview-Only Both** buttons) and video encoder, and route each camera's
    frame trigger strictly to a native hardware-timestamped trigger pin (`DO0`,
    `DO1`, `B2:DO0`, or `B2:DO1`). Any `DO0`/`DO1`/`B2:DO0`/`B2:DO1` pin not
    claimed by an enabled camera is freed as a general **5 V TTL** step output.
  - **Interactive Port Cards, Assigned Devices & Renamable CSVs**: Click port
    cards across both **Primary Behavior (B1) & Sound Card** (`DO0`, `DO1`,
    `P0`, `P1`, `DO2`, `DO3`, `P2 DO`, `P2 DIO`, `LED0`, `LED1`, `ADC0`,
    `Sound Card`) and **Secondary Behavior (B2)** (`B2:DO0`–`B2:ADC0`), label
    each port with an **Assigned Device** name (shown on timeline blocks,
    Step 2 dropdowns, and the reference table), and customize per-port, camera,
    or task log (`Trials.csv`, `TaskEvents.csv`, `StateTransitions.csv`) CSV
    filenames with automatic invalid/duplicate filename checks.
  - **Electrical Limits & Firmware Guardrails**: Every port shows its verified
    limits: `DO0`–`DO3`, `P2 DO`, and `P2 DIO` are **fixed 5 V TTL** (not
    software-selectable 3.3 V; `P2 DIO` requires Behavior firmware `>= 3.4`),
    `P0`/`P1` are **fixed 12 V / 1 A** inductive/solenoid supply lines, and only
    `LED0`/`LED1` (`B1` & `B2`) support **adjustable 0.10–5.00 V** constant
    current (`2–100 mA` @ `50 Ω` shunt across `A`/`K`). Non-LED ports hide
    voltage controls and clamp pulse widths/periods to hardware limits.
- **Step 2 — Design Experiment Protocol**: Switch via **Next: Design Experiment
  Protocol →** (or the second tab) to view the active device summary banner and
  build protocols filtered to registered, non-camera-trigger ports across `B1`
  and `B2` (including `Await response` / lick-prolongation sensor selection on
  `ADC0` or `B2:ADC0`, `Play sound` slots `0–31`, `Branch`, `Reward` on
  `P0`/`DO2`/`B2:P0`/`B2:DO2`, `TTL pulse`, `Optical train`, `Marker`, and
  `Repeat`). Click **Build Starter Flow from Registered Ports** to scaffold a
  matching flow, and organize `custom`, `go`, `nogo`, or `catch` conditions with
  `Fixed`, `Shuffled blocks`, or `Weighted random` scheduling.
- **Load templates, import/export JSON, and sync with TwoCamera**: Use
  **Templates…**, **Import JSON…**, or **Export JSON…** to round-trip tasks
  (including B2 config, device names, camera trigger pins, and CSV filenames).
  Clicking **Save & Use in Recorder →** syncs all board COM ports, camera enable/FPS/exposure/ROI/trigger/save modes, video encoder, Primary Piezo (`ADC0`),
  Secondary Piezo (`B2:ADC0`, plotted live inside the **Piezo Detector**
  panel), and custom tasks back to the main Recorder window.
- **Run directly**: In the main Recorder window's **Custom Task (Taskdesigner)**
  panel, fine-tune task/step timing or test outputs (`B1` or `B2`) while idle or
  previewing. Custom task sessions record `TaskEvents.csv`, `StateTransitions.csv`,
  `Trials.csv`, `custom_task.json`, `B2_PiezoTrace.csv` (when `B2:ADC0` is
  enabled), and all enabled channel/Piezo/Sound CSVs (using custom filenames
  when configured) on the shared session clock.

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
- Video format: GPU H.264 NVENC (.mp4) default (`-bf 0`, `-color_range pc`, QP 20, fragmented MP4; CPU FMP4 `.avi` fallback)
- Trigger: Line0 / FrameStart / RisingEdge
- Data root: `C:\Users\sippylab\Desktop\Data\Videos`
- **DO3 — Recording markers:** default **100 ms width at 1.000 s interval (`1 Hz`,
  `10%` duty)** with **DO3 timing — Hardware PWM when eligible (1–500 Hz)**
  enabled across built-in tasks and Taskdesigner. When `do3_hardware_pwm` is
  checked and the interval/width resolve to integer `1–500 Hz` and `1–99%` duty
  cycle, `B1 DO3` starts at recording origin via `PwmStart` (`0x08`) and stops
  cleanly via `PwmStop` (`0x08`) with no extra out-of-phase final stop marker
  pulse (`DO3Pulses.csv` logs the start/scheduled cycles). For longer intervals
  (e.g., `10 s`) or when Hardware PWM is unchecked, `DO3` falls back to
  PC-scheduled intervals paired with MCU `PULSE_DO3` single-pulse width (when
  whole `1–65,000 ms`), retaining start, periodic, and distinct stop markers.
- **Single-pulse width timing (`P0`, `P1`, `DO2`, `DO3`, Taskdesigner steps):**
  any whole-millisecond single pulse (`1–65,000 ms`, independent of preceding
  delay—e.g., a `120 s` delay followed by a `3 s` `DO2` syringe pulse) arms the
  MCU `Pulse*` register and `OutputPulseEnable` bit so hardware drives the
  falling edge accurately; `DO2` (or other pulses) `> 65 s` or fractional widths
  fall back automatically to PC-timed `OutputClear`.
- **DO2 — Syringe pulse:** defaults to unchecked; delay `30 s`, width `15 s`
  (when `<= 65 s`, e.g., `3 s` after a `120 s` delay, MCU `PULSE_DO2` drives
  the pulse width).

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
- **DO3 — Recording markers:** a start marker once the selected cameras pass
  the startup check, periodic markers at absolute interval deadlines throughout recording,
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

Each task creates a session folder with the applicable files:

```text
C:\Users\sippylab\Desktop\Data\Videos\
└── <subject>\
    └── <subject>_<session>_<YYYY-MM-DDTHH-MM-SS>\
        ├── <session-base>_cam0.mp4 (or .avi; Record videos only)
        ├── <session-base>_cam1.mp4 (or .avi; Record videos only)
        ├── VideoTimestamps_cam0.csv (Record videos only)
        ├── VideoTimestamps_cam1.csv (Record videos only)
        ├── CameraPulses_cam0.csv
        ├── CameraPulses_cam1.csv
        ├── PiezoTrace.csv
        ├── B2_PiezoTrace.csv    (when Secondary Behavior B2:ADC0 is enabled)
        ├── DO2Pulses.csv
        ├── B2_DO0Pulses.csv .. B2_DO3Pulses.csv (optical/Taskdesigner, B2 PWM selected)
        ├── DO3Pulses.csv
        ├── P1Pulses.csv          (P1 program only)
        ├── P0Pulses.csv          (random reward, P0 selected)
        ├── P2DOPulses.csv        (optical program, P2 DO selected)
        ├── P2DIOPulses.csv       (optical program, P2 DIO selected)
        ├── Trials.csv            (all trial programs; includes sound columns in sound program)
        ├── recording_settings.json
        └── recording_summary.json
```

Custom Taskdesigner tasks allow overriding any port, camera, or task CSV filename cleanly inside the session folder (for example, renaming `LED0Pulses.csv` or `B2_PiezoTrace.csv`).

Only selected camera channels produce camera-specific files. Selecting Camera
1 alone still uses Harp CameraOutput1, frequency register 95, and `_cam1`
filenames. `PiezoTrace.csv` is created only when Piezo is selected. A Piezo-only
recording creates no video, frame timestamp, camera pulse, frequency, or camera
trigger activity; timed/manual stopping and the selected digital outputs still work.
`recording_settings.json` and `recording_summary.json` include the selected
`save_video` boolean and `video_encoder` identifier. Each camera summary also
reports `save_video`, `video_encoder`, `encoder_fallback`, and `triggered`,
independently of its captured/saved frame counts; zero saved frames are expected
in Preview only mode.

Piezo samples are the complete hardware-timestamped 1 kHz AnalogInput0 stream:

```text
harp_elapsed_s,voltage_v
```

Voltage is calculated internally using the Go/NoGo calibration
`voltage_v = (raw_counts - (-2.21)) / 795.95`. The live Piezo plot redraws at
50 Hz on a continuously advancing 10-second session-elapsed X-axis (updated in
10 Hz / 0.1 s quantized steps with cached axes; -0.1 to 0.4 V, with zero and
dashed 0.1 V reference lines) using peak-preserving min/max downsampling
(up to 1,000 plotted points), while full 1,000 Hz `PiezoTrace.csv`/`.bin`
saving (`harp_elapsed_s`) and 1 kHz lick detection remain unchanged. Camera
previews refresh via direct `QImage` painting at up to 50 Hz (Camera 0) and
30 Hz (Camera 1), and status, metrics, and elapsed labels refresh at 10 Hz.
The recording summary includes count, effective rate, voltage extrema, gaps
over 2 ms, maximum gap, and any writer or stream error.

Frame timestamp columns are:

```text
host_elapsed_s,camera_timestamp_ns
```

`VideoTimestamps_cam*.csv` flushes at 1 Hz during recording and is flushed and
closed on Stop.

Harp pulse timestamp columns are:

```text
harp_elapsed_s
```

Selected-output logs, `DO2Pulses.csv` and `DO3Pulses.csv`, use the same columns:

```text
pulse_type,rising_host_elapsed_s,falling_host_elapsed_s,actual_width_ms
```

These legacy frame and pulse schemas omit indices. Optical pulse logs add trial
and pulse indices as described above. Counts remain available in the live status
and recording summary; existing recordings are unchanged.

`P1Pulses.csv` uses the same four pulse columns and `pulse_type=single` for
each trial pulse. Trial programs likewise add one `single` row per delivered
syringe pulse to `DO2Pulses.csv`. Trial CSV columns are:

```text
Trials.csv (P1 / random reward / optical): start_host_elapsed_s,end_host_elapsed_s,preceding_iti_s,status
Trials.csv (Acute infusion + Sound): sound_id,start_host_elapsed_s,end_host_elapsed_s,sound_start_host_elapsed_s,sound_stop_host_elapsed_s,preceding_iti_s,status
```

In P1, Random reward/infusion, and Infusion + Optical Pulse, trial status is `completed`, `aborted`, or
`error`. In Acute infusion + Sound, `SoundPlayback.csv` is merged into
`Trials.csv` and `status` encodes both trial completion and whether the trial
was paired with a DO2 syringe infusion (`completed_with_infusion`,
`completed_no_infusion`, `aborted_with_infusion`, `aborted_no_infusion`,
`error_with_infusion`, `error_no_infusion`). The first trial has preceding ITI
zero (the initial delay is a separate setting). Unknown command times are blank
on error. Each completed event/trial is flushed. The summary includes program,
trial counts/state/timing diagnostics, P1 acknowledgement/width statistics, and
sound status/errors. Sound command times do not measure acoustic onset or
natural clip completion.

Only selected outputs create pulse CSVs. In the original alignment program, DO2 contains at most one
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

Every content panel (Recording Session, Camera Settings, Piezo Detector, each
camera preview, Task results, and Status) can be moved and resized:

- Drag a panel's title to place it in another row or column. Drop it over another
  panel to stack them as tabs; select a tab to bring that layer forward.
- Double-click a title or drag it out of the window to float it. Drag its title
  back into the main window to dock it again.
- Drag dividers to resize docked panels, or window edges to resize floating ones.
  Settings scroll when the panel is too small to display all fields.
- Use **Layout > Reset panel layout** to restore the default arrangement for the
  active program without altering other programs' saved layouts. Status and
  Task results share a tab group by default. **Save panel layout** saves
  immediately; switching programs and closing the application also save each
  program's layout automatically.

Panel movement remains available during tasks, while task settings stay locked.
Stop, trial progress, elapsed time, and critical errors stay in the main window's
fixed control strip. Window geometry and each program's panel sizes, positions,
tab groups, and floating windows (including Taskdesigner custom tasks) are
restored automatically from `%LOCALAPPDATA%\two_camera\layout.json`. Old layouts
receive the new default arrangement, malformed layouts reset safely, and panels
from a disconnected monitor are brought back onto an available screen.

Runtime and native-crash diagnostics are stored beside it in `recorder.log`
and `native_fault.log`.

## Automated tests

Run with the existing environment:

```powershell
C:\Users\sippylab\anaconda3\envs\rig\python.exe -m pytest
```

The automated suite uses fake serial, PySpin, and OpenCV devices; it does not
send triggers or open real cameras.
Tests cover both camera modes across all seven programs, source selections,
startup failure, Stop/restart, and settings/UI persistence. Generated test data
under `.pytest_tmp/` is ignored by Git. See [AGENTS.md](AGENTS.md) for repository
guidance for coding agents and contributors.

## Required on-rig checks

Before relying on a new installation for experiments:

- Record Camera 0 only, Camera 1 only, both cameras, Piezo only, and mixed
  camera/Piezo selections.
- Confirm measured camera-clock rates stay within 5% of 200 Hz and 60 Hz.
- Confirm each video file (`.mp4` NVENC and `.avi` FMP4) frame count agrees
  with its `VideoTimestamps_cam*.csv` rows, and open a recorded `.mp4` session
  in DeepLabCut to confirm clean video loading and pose-estimation compatibility.
- Run each program in **Preview only**: confirm live triggered frames, normal
  pulse/trial timing, saved task/Piezo/camera-trigger logs, and no video files
  or `VideoTimestamps_cam*.csv` files. Then switch back to **Record videos** for
  a new task.
- Confirm `CameraPulses_cam0.csv` and `CameraPulses_cam1.csv` contain the
  selected Harp outputs.
- Confirm selected Piezo recordings save approximately 1,000 rows per second
  in `PiezoTrace.csv`, and verify calibration within 10 mV using known inputs.
- Move and resize panels, stack them as tabs, and float a preview. Restart the
  application and confirm the arrangement returns; check **Reset panel layout**.
- With both outputs selected, record 50 seconds at the defaults. Confirm one
  DO2 plateau (e.g., `120 s` delay + `3 s` MCU-timed pulse or `30–45 s` default
  plateau), and verify **B1 DO3** emits a steady `1 Hz` (`100 ms`) Hardware PWM
  train (`PwmStart`/`PwmStop`) without an out-of-phase stop marker pulse, or
  start/periodic/stop markers when set to a `10 s` PC-timed interval. Compare
  with the separate pulse CSVs.
- Test each output button and confirm only its named line goes high.
- Verify P1's supply voltage/width with 12 V-rated equipment; check repeated
  P1/syringe trials with positive, zero and negative offsets.
- Verify sound IDs on COM3 (both paired and control sounds), requested playback
  stopping, pairing to DO2 on infusion trials only, and continuous camera/Piezo
  acquisition with either independent DO3 markers or **Sound playback TTL** mode
  on DO3. Confirm `DO3Pulses.csv` and electrical DO3 edges match each sound
  presentation when **Sound playback TTL** is selected.
- Verify the configured post-trial recording period and that manual Stop lowers
  active P1/DO2 outputs, stops sound, and releases both ports. Confirm COM3 is
  never opened in the alignment/P1 programs or ordinary Preview.
- Repeat with DO2 only, DO3 only, and neither selected.
- For Random reward/infusion, test both P0 and DO2 selections. Capture delivery
  and DO3 through suitable measurement connections and compare rising/falling
  edges, widths, ITIs, and trial counts; DO3 should have no extra markers.
  Use 12 V-rated equipment or appropriate level conversion for P0; do not connect
  its supply output directly to an unprotected NI TTL input. Confirm Stop during
  a pulse lowers both lines, and verify initial/post-trial delays and automatic
  trial completion while cameras/Piezo continue recording.
- Test manual Stop, automatic Stop, closing during a recording, and repeated
  sessions.
- For Infusion + Optical Pulse, verify `Reg.PULSE_DO_PORT2` (48) read/write and
  restoration on the physical FW 2.5 Behavior board, measure `P2 DO` on an
  oscilloscope/DAQ at `1 ms`, `10 ms`, and `100 ms` to confirm MCU-timed widths
  and clean return to `0 V`, and click **Stop task** during a long pulse (e.g.,
  `5,000 ms`) to confirm `OutputClear` immediately aborts the active hardware
  pulse. When using **B2 DO0–DO3 (Hardware PWM Burst)** on `COM6`, verify registers
  `56`–`69` and `OutputPulseEnable` restoration on `COM6`,
  measure the active `B2 DO*` pin on an oscilloscope/WaveSurfer to confirm exact pulse count
  `N`, pulse width, and `0.000 ms` inter-pulse jitter across trials, and confirm
  **Stop task** sends `PwmStop` immediately mid-burst. Measure P2 DO and DIO separately and together:
  confirm voltage/polarity and LED-driver response, pulse counts/widths/LOW gaps,
  independent delays, and positive/negative pump offsets. Leave the P2 valve
  connection unused when testing DIO mirroring. Check startup/Stop/reset/power-on
  transients, DIO remaining LOW after cleanup, DO3 alignment, real camera rates,
  and uninterrupted full-rate Piezo recording. Compare measurements with the
  host-command logs without treating those logs as physical edge measurements.
- For dual-board Taskdesigner experiments (`B1` + `B2`), confirm distinct USB serial ports, concurrent `PiezoTrace.csv` and `B2_PiezoTrace.csv` 1 kHz streaming, cross-board native camera triggers (`DO0`/`DO1` or `B2:DO0`/`B2:DO1`) with `CameraPulses_cam*.csv` matching enabled camera rates, per-camera **Record video** vs. **Preview only** behavior, and voltage/logic safety on any freed `DO0`/`DO1` 5 V TTL pin or `B2:P2 DIO` (`FW >= 3.4`).
- Confirm no process other than this application or SpinView holds the cameras,
  and close SpinView before recording.
