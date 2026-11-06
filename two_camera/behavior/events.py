"""Event system: the seam between the trial engine and any consumer.

The engine does not know or care whether its output goes to a log file, a
terminal, or a live GUI. It just calls ``bus.emit(Event(...))``. Consumers
(the CLI summary, a PyQt GUI, a CSV logger) subscribe to the bus and react.

This keeps the engine free of GUI code and makes the GUI integration a matter
of adding a subscriber, not editing the engine.

Design notes:
- Thread-safe: the engine runs in a background thread (especially under a
  GUI); subscribers may live on another thread. emit() copies the subscriber
  list under a lock and calls each callback. Callbacks must be cheap and must
  not block - a GUI subscriber should just push to a queue and return.
- No external dependencies. The GUI layer adapts these events to Qt signals
  or a queue itself.
"""

from __future__ import annotations

import enum
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


class EventType(enum.Enum):
    """Kinds of events the engine emits."""
    SESSION_START = "session_start"      # data: folder, params
    SESSION_END = "session_end"          # data: records (list of TrialRecord-likes)
    TRIAL_START = "trial_start"          # data: trial, total
    STATE = "state"                      # data: trial, state, t   (ITI, Go, NoGo, Hit, ...)
    STIMULUS = "stimulus"                # data: trial, sound_index, label
    RESPONSE = "response"                # data: trial, outcome, rt (final classification)
    REWARD = "reward"                    # data: trial, pulse_ms
    LICK_SAMPLE = "lick_sample"          # data: t, voltage  (live trace; high-rate)
    INFO = "info"                        # data: message  (human-readable status line)
    CAMERA = "camera"                    # data: cam_index, frames, status


@dataclass
class Event:
    type: EventType
    data: dict[str, Any] = field(default_factory=dict)
    t: float = field(default_factory=time.perf_counter)


# A subscriber is any callable taking one Event.
Subscriber = Callable[[Event], None]


class EventBus:
    """Thread-safe fan-out of events to subscribers."""

    def __init__(self) -> None:
        self._subscribers: list[Subscriber] = []
        self._lock = threading.Lock()

    def subscribe(self, fn: Subscriber) -> Subscriber:
        """Register a subscriber. Returns it so it can be unsubscribed later."""
        with self._lock:
            self._subscribers.append(fn)
        return fn

    def unsubscribe(self, fn: Subscriber) -> None:
        with self._lock:
            if fn in self._subscribers:
                self._subscribers.remove(fn)

    def emit(self, event: Event) -> None:
        """Send an event to all subscribers.

        Subscriber exceptions are swallowed (a broken GUI subscriber must not
        crash the task). Copy the list under the lock, then call outside it so
        a slow subscriber doesn't hold the lock.
        """
        with self._lock:
            subs = list(self._subscribers)
        for fn in subs:
            try:
                fn(event)
            except Exception:
                # Never let a subscriber error interrupt the task.
                pass

    # Convenience helpers so the engine reads cleanly -------------------
    def emit_type(self, etype: EventType, **data: Any) -> None:
        self.emit(Event(etype, data))
