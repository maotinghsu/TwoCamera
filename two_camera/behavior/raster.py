"""Display geometry on a per-trial clock; recorded timestamps stay unchanged."""
from collections import defaultdict

RASTER_TRIAL_LIMIT = 10


def raster_geometry(result):
    """Return the latest trials' spans and events relative to their ITI starts.

    Licks and manual rewards overlay the active phase rather than ending it.
    Explicit trial ends prevent the final state from extending through the next
    trial or the recording tail. Bounds also retain the anchor when the live
    event buffer has discarded a long trial's initial ITI event.
    """
    grouped = defaultdict(list)
    for event in result.get("states", []):
        if event["trial"] > 0:
            grouped[event["trial"]].append(event)
    bounds = result.get("trial_bounds", {})
    spans, points = defaultdict(list), defaultdict(list)
    for trial in sorted(grouped)[-RASTER_TRIAL_LIMIT:]:
        events = grouped[trial]
        bound = bounds.get(trial, bounds.get(str(trial), {}))
        start = bound.get("start")
        if start is None:
            start = next((e["t"] for e in events if e["state"] == "ITI"), None)
        if start is None:
            continue  # Never fabricate a zero from a lick or a stimulus.
        end = bound.get("end")
        if end is None:
            end = result.get("elapsed_s", max(e["t"] for e in events))
        phases = [e for e in events if e["state"] not in ("Lick", "ManualReward")]
        for event in events:
            points[event["state"]].append((event["t"] - start, trial))
        for index, event in enumerate(phases):
            stop = phases[index + 1]["t"] if index + 1 < len(phases) else end
            # Host transitions and sample-timed licks share the session axis;
            # a slightly earlier sample must never produce a negative bar.
            stop = min(stop, end)
            if stop > event["t"]:
                spans[event["state"]].append((event["t"] - start, stop - start, trial))
    return dict(spans), dict(points)
