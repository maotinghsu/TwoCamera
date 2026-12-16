"""Per-trial records and outcome enums.

These mirror the ``p2:TrialResponse`` and ``p2:StateTransition`` values used
in the Bonsai workflow.
"""

from __future__ import annotations

import dataclasses
import enum
from typing import Optional


class TrialType(enum.Enum):
    GO = "Go"
    NOGO = "NoGo"


class Response(enum.Enum):
    HIT = "Hit"                              # Go trial + response
    MISS = "Miss"                            # Go trial + no response
    CORRECT_REJECTION = "CorrectRejection"   # NoGo trial + no response
    FALSE_ALARM = "FalseAlarm"               # NoGo trial + response
    EARLY_RESPONSE = "EarlyResponse"         # Move during ITI -> penalty
    PULL_PENALTY = "PullPenalty"
    CATCH_HIT = "CatchHit"
    CATCH_MISS = "CatchMiss"


@dataclasses.dataclass
class TrialRecord:
    trial_index: int
    trial_type: TrialType
    is_catch: bool
    iti_duration: float
    penalty_duration: float
    response: Optional[Response] = None
    reaction_time_s: Optional[float] = None
    timestamp: float = 0.0
    harp_elapsed_s: Optional[float] = None
