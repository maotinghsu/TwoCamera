"""Per-trial record for the Auditory Stimuli Response task.

This task is passive tone presentation: each trial plays a sound after an ITI.
We record the sound played and the ITI/prolongation timing. There is no
response classification or reward.
"""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass
class TrialRecord:
    trial_index: int
    sound_id: int
    iti_duration: float
    penalty_duration: float           # total ITI prolongation accrued this trial
    timestamp: float = 0.0
