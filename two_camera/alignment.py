"""Harp clock alignment utilities (B1 canonical clock, B2 P2DI -> B1 DO3)."""

from __future__ import annotations

import csv
import dataclasses
import os
import pathlib
import tempfile
from collections.abc import Sequence
from typing import Any

import numpy as np


@dataclasses.dataclass(frozen=True)
class HarpEdgeRecord:
    """One digital edge observed or commanded on a Harp Behavior board."""

    edge: str
    harp_elapsed_s: float
    host_elapsed_s: float
    state: int | None = None


@dataclasses.dataclass(frozen=True)
class LinearClockFit:
    """Linear clock mapping dst_time = slope * src_time + intercept_s."""

    status: str
    count: int
    slope: float
    intercept_s: float
    slope_offset_ppm: float
    resid_std_us: float
    resid_max_abs_us: float

    def map_time(self, value: float) -> float:
        return self.slope * float(value) + self.intercept_s

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "count": self.count,
            "slope": self.slope,
            "intercept_s": self.intercept_s,
            "slope_offset_ppm": self.slope_offset_ppm,
            "resid_std_us": self.resid_std_us,
            "resid_max_abs_us": self.resid_max_abs_us,
        }


IDENTITY_FIT = LinearClockFit(
    status="unaligned",
    count=0,
    slope=1.0,
    intercept_s=0.0,
    slope_offset_ppm=0.0,
    resid_std_us=0.0,
    resid_max_abs_us=0.0,
)


def fit_linear_clock(
    src_times: Sequence[float],
    dst_times: Sequence[float],
) -> LinearClockFit:
    """Fit dst = slope * src + intercept_s with safe 0-point and 1-point fallbacks."""
    src = np.asarray(src_times, dtype=np.float64)
    dst = np.asarray(dst_times, dtype=np.float64)
    valid_mask = np.isfinite(src) & np.isfinite(dst)
    src = src[valid_mask]
    dst = dst[valid_mask]
    count = int(len(src))
    if count == 0:
        return IDENTITY_FIT
    if count == 1 or float(np.ptp(src)) <= 1e-6:
        offset = float(np.mean(dst - src))
        resid = dst - (src + offset)
        return LinearClockFit(
            status="offset_only",
            count=count,
            slope=1.0,
            intercept_s=offset,
            slope_offset_ppm=0.0,
            resid_std_us=float(np.std(resid) * 1e6) if count > 1 else 0.0,
            resid_max_abs_us=float(np.max(np.abs(resid)) * 1e6) if count > 1 else 0.0,
        )
    slope, intercept = np.polyfit(src, dst, 1)
    pred = float(slope) * src + float(intercept)
    resid = dst - pred
    return LinearClockFit(
        status="aligned",
        count=count,
        slope=float(slope),
        intercept_s=float(intercept),
        slope_offset_ppm=float((float(slope) - 1.0) * 1e6),
        resid_std_us=float(np.std(resid) * 1e6),
        resid_max_abs_us=float(np.max(np.abs(resid)) * 1e6),
    )


def _match_polarity(
    b1_seq: list[HarpEdgeRecord],
    b2_seq: list[HarpEdgeRecord],
    *,
    max_host_diff_s: float,
) -> list[tuple[HarpEdgeRecord, HarpEdgeRecord]]:
    if not b1_seq or not b2_seq:
        return []
    matches: list[tuple[HarpEdgeRecord, HarpEdgeRecord]] = []
    i = 0
    j = 0
    n1 = len(b1_seq)
    n2 = len(b2_seq)
    while i < n1 and j < n2:
        diff = abs(b2_seq[j].host_elapsed_s - b1_seq[i].host_elapsed_s)
        if diff <= max_host_diff_s:
            if (
                i + 1 < n1
                and abs(b2_seq[j].host_elapsed_s - b1_seq[i + 1].host_elapsed_s) < diff
            ):
                i += 1
                continue
            if (
                j + 1 < n2
                and abs(b2_seq[j + 1].host_elapsed_s - b1_seq[i].host_elapsed_s) < diff
            ):
                j += 1
                continue
            matches.append((b1_seq[i], b2_seq[j]))
            i += 1
            j += 1
        elif b1_seq[i].host_elapsed_s < b2_seq[j].host_elapsed_s:
            i += 1
        else:
            j += 1
    return matches


def match_b1_b2_edges(
    b1_edges: Sequence[HarpEdgeRecord],
    b2_edges: Sequence[HarpEdgeRecord],
    *,
    max_host_diff_s: float = 0.25,
) -> list[tuple[HarpEdgeRecord, HarpEdgeRecord]]:
    """Match B1 DO3 edges to B2 P2DI edges by polarity and host arrival proximity."""
    b1_sorted = sorted(b1_edges, key=lambda rec: (rec.harp_elapsed_s, rec.host_elapsed_s))
    b2_sorted = sorted(b2_edges, key=lambda rec: (rec.harp_elapsed_s, rec.host_elapsed_s))
    b1_rise = [rec for rec in b1_sorted if rec.edge == "rising"]
    b2_rise = [rec for rec in b2_sorted if rec.edge == "rising"]
    b1_fall = [rec for rec in b1_sorted if rec.edge == "falling"]
    b2_fall = [rec for rec in b2_sorted if rec.edge == "falling"]

    matched = _match_polarity(b1_rise, b2_rise, max_host_diff_s=max_host_diff_s)
    matched.extend(_match_polarity(b1_fall, b2_fall, max_host_diff_s=max_host_diff_s))
    matched.sort(key=lambda pair: (pair[0].harp_elapsed_s, pair[1].harp_elapsed_s))
    return matched


def fit_b1_b2_alignment(
    b1_edges: Sequence[HarpEdgeRecord],
    b2_edges: Sequence[HarpEdgeRecord],
    *,
    max_host_diff_s: float = 0.25,
) -> tuple[LinearClockFit, list[tuple[HarpEdgeRecord, HarpEdgeRecord]]]:
    """Fit t_B1 = slope * t_B2 + intercept_s from matched DO3/P2DI edge pairs."""
    matched = match_b1_b2_edges(
        b1_edges, b2_edges, max_host_diff_s=max_host_diff_s
    )
    if not matched:
        return IDENTITY_FIT, []
    b2_times = [pair[1].harp_elapsed_s for pair in matched]
    b1_times = [pair[0].harp_elapsed_s for pair in matched]
    return fit_linear_clock(b2_times, b1_times), matched


def fit_host_to_harp(anchors: Sequence[tuple[float, float]]) -> LinearClockFit:
    """Fit harp_elapsed_s = slope * host_elapsed_s + intercept_s from B1 anchors."""
    if not anchors:
        return IDENTITY_FIT
    host_times = [pair[0] for pair in anchors]
    harp_times = [pair[1] for pair in anchors]
    initial = fit_linear_clock(host_times, harp_times)
    if initial.status != "aligned" or len(anchors) < 10:
        return initial
    residuals = np.asarray(
        [y - initial.map_time(x) for x, y in zip(host_times, harp_times)],
        dtype=np.float64,
    )
    median_r = float(np.median(residuals))
    mad = float(np.median(np.abs(residuals - median_r)))
    threshold = max(3.5 * 1.4826 * mad, 0.002)
    inliers = [
        (x, y)
        for x, y, r in zip(host_times, harp_times, residuals)
        if abs(float(r) - median_r) <= threshold
    ]
    if 2 <= len(inliers) < len(anchors):
        return fit_linear_clock([p[0] for p in inliers], [p[1] for p in inliers])
    return initial


def _atomic_write_csv(
    path: pathlib.Path,
    header: Sequence[str],
    rows: Sequence[Sequence[Any]],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.stem}_",
        suffix=".tmp",
    )
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(list(header))
            writer.writerows(rows)
            fh.flush()
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def rewrite_b2_p2di_csv(
    path: pathlib.Path,
    events: Sequence[HarpEdgeRecord],
    fit: LinearClockFit,
) -> None:
    """Write B2_P2DI_Events.csv with both B1-aligned and raw B2 Harp timestamps."""
    header = ["edge", "state", "harp_elapsed_s", "b2_harp_elapsed_s", "host_elapsed_s"]
    use_aligned = fit.status in ("aligned", "offset_only")
    rows: list[list[Any]] = []
    for ev in events:
        b1_t = f"{fit.map_time(ev.harp_elapsed_s):.6f}" if use_aligned else ""
        rows.append([
            ev.edge,
            "" if ev.state is None else int(ev.state),
            b1_t,
            f"{ev.harp_elapsed_s:.6f}",
            f"{ev.host_elapsed_s:.6f}",
        ])
    _atomic_write_csv(path, header, rows)


def rewrite_csv_harp_columns(
    path: pathlib.Path,
    columns: Sequence[str],
    fit: LinearClockFit,
) -> bool:
    """Transform specified timestamp columns in a CSV using ``fit`` atomically."""
    if not path.exists() or fit.status not in ("aligned", "offset_only"):
        return False
    with path.open("r", newline="", encoding="utf-8") as fh:
        reader = list(csv.reader(fh))
    if not reader:
        return False
    header = reader[0]
    col_indices = [header.index(col) for col in columns if col in header]
    if not col_indices:
        return False
    out_rows: list[list[str]] = []
    for row in reader[1:]:
        new_row = list(row)
        for idx in col_indices:
            if idx < len(new_row):
                raw = new_row[idx].strip()
                if raw:
                    try:
                        new_row[idx] = f"{fit.map_time(float(raw)):.6f}"
                    except ValueError:
                        pass
        out_rows.append(new_row)
    _atomic_write_csv(path, header, out_rows)
    return True


def backfill_host_to_harp_csv(
    path: pathlib.Path,
    column_pairs: Sequence[tuple[str, str]],
    fit: LinearClockFit,
    *,
    only_if_empty: bool = False,
) -> bool:
    """Populate or refine ``harp_col`` from ``host_col`` via a B1 host->Harp fit."""
    if not path.exists() or fit.status not in ("aligned", "offset_only"):
        return False
    with path.open("r", newline="", encoding="utf-8") as fh:
        reader = list(csv.reader(fh))
    if not reader:
        return False
    header = reader[0]
    active_pairs = [
        (header.index(host_col), header.index(harp_col))
        for host_col, harp_col in column_pairs
        if host_col in header and harp_col in header
    ]
    if not active_pairs:
        return False
    out_rows: list[list[str]] = []
    changed = False
    for row in reader[1:]:
        new_row = list(row)
        while len(new_row) < len(header):
            new_row.append("")
        for host_idx, harp_idx in active_pairs:
            raw_host = new_row[host_idx].strip()
            if not raw_host:
                continue
            if only_if_empty and new_row[harp_idx].strip():
                continue
            try:
                new_row[harp_idx] = f"{fit.map_time(float(raw_host)):.6f}"
                changed = True
            except ValueError:
                pass
        out_rows.append(new_row)
    if not changed:
        return False
    _atomic_write_csv(path, header, out_rows)
    return True


def align_video_timestamps_csv(
    video_path: pathlib.Path,
    pulses_path: pathlib.Path,
    b1_host_fit: LinearClockFit,
) -> dict[str, Any] | None:
    """Append B1-aligned ``harp_elapsed_s`` to ``VideoTimestamps_cam*.csv``."""
    if not video_path.exists():
        return None
    with video_path.open("r", newline="", encoding="utf-8") as fh:
        reader = list(csv.reader(fh))
    if not reader:
        return None
    header = reader[0]
    host_idx = header.index("host_elapsed_s") if "host_elapsed_s" in header else 0
    cam_idx = header.index("camera_timestamp_ns") if "camera_timestamp_ns" in header else 1
    video_rows = reader[1:]

    pulse_values: list[str] = []
    if pulses_path.exists():
        with pulses_path.open("r", newline="", encoding="utf-8") as pfh:
            p_reader = list(csv.reader(pfh))
        if p_reader:
            p_header = p_reader[0]
            p_idx = p_header.index("harp_elapsed_s") if "harp_elapsed_s" in p_header else 0
            for prow in p_reader[1:]:
                if p_idx < len(prow):
                    pulse_values.append(prow[p_idx].strip())

    use_1to1 = bool(video_rows) and len(video_rows) == len(pulse_values)
    use_host_fit = not use_1to1 and b1_host_fit.status in ("aligned", "offset_only")
    method = "camera_pulses_1to1" if use_1to1 else ("host_to_harp_fit" if use_host_fit else "unaligned")

    out_rows: list[list[str]] = []
    for idx, row in enumerate(video_rows):
        host_val = row[host_idx].strip() if host_idx < len(row) else ""
        cam_val = row[cam_idx].strip() if cam_idx < len(row) else ""
        harp_val = ""
        if use_1to1:
            harp_val = pulse_values[idx]
        elif use_host_fit and host_val:
            try:
                harp_val = f"{b1_host_fit.map_time(float(host_val)):.6f}"
            except ValueError:
                harp_val = ""
        out_rows.append([host_val, cam_val, harp_val])

    _atomic_write_csv(
        video_path,
        ["host_elapsed_s", "camera_timestamp_ns", "harp_elapsed_s"],
        out_rows,
    )
    return {
        "method": method,
        "frames": len(video_rows),
        "pulses": len(pulse_values),
    }


def align_session_outputs(
    session: Any,
    *,
    b1_harp: Any,
    b2_harp: Any = None,
    b2_camera_channels: Sequence[int] = (),
) -> dict[str, Any]:
    """Align session CSVs onto B1's Harp clock and return summary metadata."""
    b1_anchors = list(getattr(b1_harp, "host_harp_anchors", ()) or ())
    b1_host_fit = fit_host_to_harp(b1_anchors)
    b1_offset = getattr(b1_harp, "harp_offset", None)
    aligned_files: list[str] = []

    host_only_targets: list[tuple[pathlib.Path, list[tuple[str, str]], bool]] = [
        (
            session.trials_path(),
            [
                ("start_host_elapsed_s", "start_harp_elapsed_s"),
                ("end_host_elapsed_s", "end_harp_elapsed_s"),
                ("sound_start_host_elapsed_s", "sound_start_harp_elapsed_s"),
                ("sound_stop_host_elapsed_s", "sound_stop_harp_elapsed_s"),
            ],
            False,
        ),
        (
            session.sound_playback_path(),
            [
                ("start_host_elapsed_s", "start_harp_elapsed_s"),
                ("stop_host_elapsed_s", "stop_harp_elapsed_s"),
            ],
            False,
        ),
        (
            session.task_events_path(),
            [("host_elapsed_s", "harp_elapsed_s")],
            True,
        ),
        (
            session.folder / "GoTone_StateTransitions.csv",
            [("elapsed_time_s", "harp_elapsed_s")],
            True,
        ),
        (
            session.state_transitions_path(),
            [("elapsed_time_s", "harp_elapsed_s")],
            True,
        ),
        (
            session.folder / "ResponseStat.csv",
            [("timestamp_s", "harp_elapsed_s")],
            True,
        ),
        (
            session.folder / "sounds.csv",
            [("elapsed_time_s", "harp_elapsed_s")],
            True,
        ),
    ]
    for path in getattr(b1_harp, "output_log_paths", ()) or ():
        host_only_targets.append((
            pathlib.Path(path),
            [
                ("rising_host_elapsed_s", "rising_harp_elapsed_s"),
                ("falling_host_elapsed_s", "falling_harp_elapsed_s"),
            ],
            True,
        ))
    for path, pairs, only_empty in host_only_targets:
        if backfill_host_to_harp_csv(path, pairs, b1_host_fit, only_if_empty=only_empty):
            aligned_files.append(path.name)

    def _align_videos() -> dict[str, dict[str, Any]]:
        video_alignment: dict[str, dict[str, Any]] = {}
        for ch in (0, 1):
            vpath = session.video_timestamps_path(ch)
            if vpath.exists():
                info = align_video_timestamps_csv(
                    vpath, session.camera_pulses_path(ch), b1_host_fit
                )
                if info is not None:
                    video_alignment[f"cam{ch}"] = info
                    aligned_files.append(vpath.name)
        return video_alignment

    if b2_harp is None:
        video_alignment = _align_videos()
        return {
            "mode": "b1_only",
            "reference_clock": "B1_harp_elapsed_s",
            "status": "native_b1",
            "b1_harp_offset_s": b1_offset,
            "b1_host_to_harp_fit": b1_host_fit.as_dict(),
            "video_timestamps": video_alignment,
            "aligned_files": aligned_files,
            "warning": "",
        }

    b1_edges = list(getattr(b1_harp, "do3_alignment_edges", ()) or ())
    b2_edges = list(getattr(b2_harp, "p2di_events", ()) or ())
    b2_offset = getattr(b2_harp, "harp_offset", None)
    b2_fit, matched = fit_b1_b2_alignment(b1_edges, b2_edges)

    p2di_path = session.b2_p2di_events_path()
    rewrite_b2_p2di_csv(p2di_path, b2_edges, b2_fit)
    aligned_files.append(p2di_path.name)

    if b2_fit.status in ("aligned", "offset_only"):
        b2_piezo_path = session.piezo_trace_path(board_id="B2")
        if rewrite_csv_harp_columns(b2_piezo_path, ["harp_elapsed_s"], b2_fit):
            aligned_files.append(b2_piezo_path.name)
        for ch in b2_camera_channels:
            cam_path = session.camera_pulses_path(int(ch))
            if rewrite_csv_harp_columns(cam_path, ["harp_elapsed_s"], b2_fit):
                aligned_files.append(cam_path.name)
        for path in getattr(b2_harp, "output_log_paths", ()) or ():
            p = pathlib.Path(path)
            if backfill_host_to_harp_csv(
                p,
                [
                    ("rising_host_elapsed_s", "rising_harp_elapsed_s"),
                    ("falling_host_elapsed_s", "falling_harp_elapsed_s"),
                ],
                fit_host_to_harp(list(getattr(b2_harp, "host_harp_anchors", ()) or ())),
                only_if_empty=True,
            ):
                pass
            if rewrite_csv_harp_columns(
                p,
                ["rising_harp_elapsed_s", "falling_harp_elapsed_s"],
                b2_fit,
            ):
                aligned_files.append(p.name)

    warning = ""
    if b2_fit.status == "unaligned":
        warning = (
            "B1 <-> B2 clock alignment failed (no matched B1 DO3 / B2 P2DI edges). "
            "Check the B1 DO3 -> B2 P2DI jumper cable; B2 timestamps remain on B2's unaligned clock."
        )
    elif b2_fit.status == "offset_only":
        warning = (
            "B1 <-> B2 clock alignment used a constant offset only (< 2 matched B1 DO3 / B2 P2DI edges); "
            "relative crystal drift between B1 and B2 was not removed."
        )

    video_alignment = _align_videos()

    return {
        "mode": "b1_b2_do3_p2di",
        "reference_clock": "B1_harp_elapsed_s",
        "status": b2_fit.status,
        "b1_do3_edges": len(b1_edges),
        "b2_p2di_edges": len(b2_edges),
        "matched_edges": len(matched),
        "slope": b2_fit.slope,
        "slope_offset_ppm": b2_fit.slope_offset_ppm,
        "intercept_s": b2_fit.intercept_s,
        "resid_std_us": b2_fit.resid_std_us,
        "resid_max_abs_us": b2_fit.resid_max_abs_us,
        "b1_harp_offset_s": b1_offset,
        "b2_harp_offset_s": b2_offset,
        "b1_host_to_harp_fit": b1_host_fit.as_dict(),
        "video_timestamps": video_alignment,
        "aligned_files": aligned_files,
        "warning": warning,
    }
