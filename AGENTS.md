# TwoCamera project guidance

## Environment and commands

- This is a Windows/Python 3.10 desktop application using PySide6, pyqtgraph,
  FLIR Spinnaker/PySpin, OpenCV, PySerial, and Harp Behavior hardware.
- Use the existing `rig` environment. Do not replace PySpin or independently
  upgrade NumPy as part of a routine change; the installed native SDK and
  Python packages must remain compatible.
- Launch with `run_two_camera.bat`, or use the rig interpreter:

  ```powershell
  & 'C:\Users\sippylab\anaconda3\envs\rig\python.exe' -m two_camera
  & 'C:\Users\sippylab\anaconda3\envs\rig\python.exe' -m pytest
  ```

## Code organization

- `two_camera/gui.py`: controls, live camera/Piezo displays, status, and layout.
- `settings.py` and `session.py`: validated persisted settings, session paths,
  metadata, and summary JSON.
- `controller.py`: serialized lifecycle worker, preview/task transitions,
  output tests, stopping, and resource cleanup. Its recording lifecycle also
  runs tasks whose cameras are preview-only.
- `cameras.py`: camera configuration, acquisition, preview, optional video
  writers, and video frame timestamps.
- `harp.py` and `outputs.py`: board protocol, streaming, acknowledged output
  commands, pulse timing, cancellation, and pulse logs.
- `trials.py` and `sound.py`: trial scheduling and stored Sound Card playback.
- `tests/`: simulated serial, camera, writer, GUI, and program tests. Follow
  these dependency-injection patterns rather than opening real devices in tests.

## Behavior to preserve

- Camera channels are logical hardware identities: Camera 1 remains channel 1
  and uses `_cam1` paths when it is the only selected camera.
- Retain the Harp startup order: stop camera outputs, configure frequencies,
  arm selected cameras, start their triggers, then start the task program.
- Camera mode is independent of triggering. During a task, both video-saving
  and preview-only cameras use Harp triggers. Standalone preview free-runs.
  Preview-only tasks retain camera-trigger/Piezo/output/trial logs but create
  no AVI files or video frame-timestamp files.
- Preserve backward-compatible defaults when adding settings. Keep each
  program's parameters independent, and lock task settings while running.
- P0/P1 are supply outputs (`0x0008`/`0x0010`), not Port0/Port1 digital pins.
  DO2 and DO3 are `0x1000` and `0x2000`. Random reward/infusion sends combined
  Set/Clear masks so delivery and DO3 share each edge command.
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
