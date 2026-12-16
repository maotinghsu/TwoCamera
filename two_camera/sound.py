"""Isolated Harp Sound Card transport; never opens the Behavior port."""

from __future__ import annotations

import csv
import threading
import time
from typing import Any

from .harp import MSG_WRITE, MSG_ERROR_FLAG, PayloadType, build_harp_message, HarpCameraController
from .outputs import PulseOutput
from .runtime_tuning import configure_serial_buffers

SOUND_COLUMNS = [
    "sound_id",
    "start_host_elapsed_s",
    "stop_host_elapsed_s",
    "status",
    "start_harp_elapsed_s",
    "stop_harp_elapsed_s",
]


class SoundCard:
    def __init__(self, port: str, *, serial_factory=None, reply_timeout_s: float = 0.1):
        self.port = port
        self._factory = serial_factory
        self._reply_timeout = reply_timeout_s
        self._serial = None
        self._lock = threading.Lock()
        self._buffer = bytearray()
        self._last_write = 0.0
        self._file = None
        self._writer = None
        self._t0 = 0.0
        self._stats = {"enabled": True, "port": port, "state": "idle", "completed": 0, "truncated": 0, "error": ""}
        self._control_lock = threading.RLock()
        self._mute_timer = None
        self._generation = 0
        self._working_attenuation_db = None

    def configure_behavioral(self, *, attenuation_db: float, idle_mute: bool, idle_attenuation_db: float):
        """Keep idle muting from leaving later timed-playback sessions silent."""
        self._working_attenuation_db = attenuation_db
        self.set_attenuation(idle_attenuation_db if idle_mute else attenuation_db)

    def _cancel_mute(self):
        self._generation += 1
        if self._mute_timer is not None:
            self._mute_timer.cancel()
            self._mute_timer = None

    def set_attenuation(self, db: float) -> None:
        counts = max(0, min(1023, round(db * 10)))
        for address in (34, 35):
            self._exchange(address, PayloadType.U16, counts)

    def trigger(self, sound_id: int, cancel: threading.Event, *, attenuation_db=0.0,
                idle_mute=False, idle_attenuation_db=130.0) -> float:
        """Trigger the legacy sound value without blocking its response window.

        Sound Card register 32 treats 0–31 as stored IDs, and 32+ as Hz.
        Keep the task's accepted 0–255 range for existing configurations.
        """
        if isinstance(sound_id, bool) or not isinstance(sound_id, int) or not 0 <= sound_id <= 255:
            raise ValueError("Behavioral sound slot must be 0–255")
        with self._control_lock:
            if cancel.is_set():
                raise InterruptedError("Sound cancelled")
            self._cancel_mute()
            self._working_attenuation_db = attenuation_db
            self.set_attenuation(attenuation_db)
            sent = self._exchange(32, PayloadType.U16, sound_id, cancel=cancel)
            self._stats.update(state="playing", requested_sound_id=sound_id)
            if idle_mute:
                generation = self._generation
                def mute():
                    with self._control_lock:
                        if generation != self._generation or cancel.is_set():
                            return
                        try:
                            self.set_attenuation(idle_attenuation_db)
                            self._stats["state"] = "muted"
                        except Exception as exc:
                            self._stats["error"] = str(exc)
                self._mute_timer = threading.Timer(1.0, mute)
                self._mute_timer.daemon = True
                self._mute_timer.start()
            return sent

    @property
    def diagnostics(self) -> dict[str, Any]:
        return dict(self._stats)

    def open(self, *, t0: float, path=None) -> None:
        self._t0 = t0
        try:
            if path is not None:
                self._file = path.open("w", newline="", encoding="utf-8")
                self._writer = csv.writer(self._file)
                self._writer.writerow(SOUND_COLUMNS)
                self._file.flush()
            factory = self._factory
            if factory is None:
                import serial
                factory = serial.Serial
            self._serial = factory(self.port, baudrate=1_000_000, timeout=0.01, write_timeout=2.0)
            configure_serial_buffers(self._serial, rx_size=16_384, tx_size=4_096)
            self.stop()
        except Exception:
            self.close()
            raise

    def _exchange(self, address: int, payload_type: PayloadType, value: int,
                  *, cancel: threading.Event | None = None) -> float:
        frame = build_harp_message(MSG_WRITE, address, payload_type, value)
        with self._lock:
            if self._serial is None:
                raise RuntimeError("Sound Card is not open")
            PulseOutput.wait_until(self._last_write + 0.002)
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Sound playback cancelled before Play")
            if self._serial.write(frame) != len(frame):
                raise IOError("Short Sound Card write")
            self._serial.flush()
            sent = self._last_write = time.perf_counter()
            deadline = sent + self._reply_timeout
            while time.perf_counter() < deadline:
                chunk = self._serial.read(max(1, int(self._serial.in_waiting)))
                if chunk:
                    self._buffer.extend(chunk)
                while len(self._buffer) >= 2:
                    length = self._buffer[1] + 2
                    if self._buffer[0] not in (1, 2, 3, 9, 10) or not 6 <= length <= 128:
                        del self._buffer[:1]
                        continue
                    if len(self._buffer) < length:
                        recovered = HarpCameraController._find_complete_frame_start(self._buffer)
                        if recovered is not None:
                            del self._buffer[:recovered]
                            continue
                        break
                    reply = bytes(self._buffer[:length])
                    if sum(reply[:-1]) & 0xFF != reply[-1]:
                        del self._buffer[:1]
                        continue
                    del self._buffer[:length]
                    offset = 11 if reply[4] & 0x10 else 5
                    if (reply[0] & ~MSG_ERROR_FLAG) != MSG_WRITE or reply[2] != address:
                        continue
                    if (reply[4] & ~0x10) != payload_type or reply[offset:-1] != frame[5:-1]:
                        continue
                    if reply[0] & MSG_ERROR_FLAG:
                        raise IOError(f"Sound Card rejected register {address}")
                    return sent
                if not chunk:
                    time.sleep(0.001)
        raise IOError(f"Sound Card did not acknowledge register {address}")

    def stop(self) -> float:
        with self._control_lock:
            self._cancel_mute()
            return self._stop_locked()

    def _stop_locked(self) -> float:
        # Stop is idempotent; never retry Play, which could restart a stored clip.
        failure = None
        for _ in range(3):
            try:
                sent = self._exchange(33, PayloadType.U8, 0)
                self._stats["state"] = "idle"
                return sent
            except Exception as exc:
                failure = exc
        raise IOError(f"Sound Stop failed: {failure}")

    def play(
        self,
        sound_id: int,
        duration_s: float,
        cancel: threading.Event,
        *,
        on_started=None,
        on_stopped=None,
    ) -> dict[str, Any]:
        if isinstance(sound_id, bool) or not isinstance(sound_id, int) or not 0 <= sound_id <= 31 or not 0.001 <= duration_s <= 86_400:
            raise ValueError("Sound ID must be 0–31 and duration 0.001–86,400 seconds")
        if cancel.is_set():
            return {"completed": False, "edges": None, "sound_edges": (None, None)}
        self._stats.update(requested_sound_id=sound_id, requested_duration_s=duration_s)
        rising = falling = None
        completed = False
        failure = None
        try:
            rising = self._exchange(32, PayloadType.U16, sound_id, cancel=cancel)
            self._stats["state"] = "playing"
            if on_started is not None:
                on_started()
            completed = PulseOutput.wait_until(rising + duration_s, cancel)
        except InterruptedError:
            pass
        except Exception as exc:
            failure = exc
            cancel.set()  # Let the coordinator cancel the paired syringe now.
        finally:
            try:
                falling = self.stop()
            except Exception as exc:
                failure = failure or exc
            if on_stopped is not None:
                try:
                    on_stopped(completed and failure is None)
                except Exception as exc:
                    failure = failure or exc
                    cancel.set()
            status = "error" if failure else ("completed" if completed else "truncated")
            if self._writer is not None and (rising is not None or failure):
                try:
                    self._writer.writerow([sound_id,
                        f"{rising - self._t0:.6f}" if rising is not None else "",
                        f"{falling - self._t0:.6f}" if falling is not None else "",
                        status, "", ""])
                    self._file.flush()
                except Exception as exc:
                    failure = failure or exc
            self._stats["state"] = "error" if failure else status
            if failure:
                self._stats["error"] = str(failure)
            elif rising is not None:
                self._stats[status] += 1
        if failure:
            failure.sound_edges = (rising, falling)
            raise failure
        return {
            "completed": completed,
            "edges": (rising, falling) if rising is not None else None,
            "sound_edges": (rising, falling),
        }

    def close(self) -> None:
        if self._serial is not None:
            try:
                self.stop()
            except Exception as exc:
                self._stats["error"] = str(exc)
            finally:
                if self._working_attenuation_db is not None:
                    try:
                        self.set_attenuation(self._working_attenuation_db)
                    except Exception as exc:
                        self._stats["error"] = str(exc)
                try:
                    self._serial.close()
                except Exception as exc:
                    self._stats["error"] = str(exc)
                finally:
                    self._serial = None
        if self._file is not None:
            try:
                self._file.close()
            except Exception as exc:
                self._stats["error"] = str(exc)
            finally:
                self._file = self._writer = None
