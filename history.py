#!/usr/bin/env python3
"""Per-recording frequency summaries and deviation events, for the history browser.

A summary is computed once per finished recording and cached as JSON in
recordings/.summary/. Summaries are kept after cleanup.py deletes the recording,
so history reaches back further than the files on disk.

Run from cron (see crontab) to summarize finished recordings ahead of time:
    python3 history.py
"""

import json
import os
import sys
import time
import warnings

import numpy as np

import pwrlog

SUMMARY_DIR = pwrlog.RECORDINGS_DIR / ".summary"
VERSION = 1

HEADER = np.dtype([("magic", "S8"), ("header_size", "<u4"), ("record_size", "<u4"),
                   ("interval_ns", "<u8"), ("start_realtime_ns", "<u8"), ("start_monotonic_ns", "<u8")])
SAMPLE = np.dtype([("t", "<u8"), ("v", "u1"), ("pad", "V7")])

# Frequency: one point per second, least-squares fit of zero-crossing times over a
# 2 s window centred on it. Measured noise on this hardware is about 2 mHz.
FIT_WINDOW_S = 2.0
MIN_EDGES = 60          # fewer rising edges than this in a window: no estimate

# What counts as a large deviation. Tune here; summaries are recomputed when VERSION changes.
EXCURSION_HZ = 0.050    # |f - nominal| at least this ...
EXCURSION_MIN_S = 3     # ... for at least this many seconds
STEP_HZ = 0.030         # a fall (possible generator trip) or rise (load loss) this big ...
STEP_WINDOW_S = 10      # ... within this many seconds (trips are fast; normal drift is not)
MERGE_S = 30            # step events closer than this are one event
ACTIVE_REFRESH_S = 30   # how stale a summary of the file being written may be


def _write_json(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":")))
    os.replace(tmp, path)


def _runs(mask):
    """Start/end indices (end exclusive) of runs of True in a boolean array."""
    if not mask.any():
        return []
    d = np.diff(np.concatenate(([0], mask.astype(np.int8), [0])))
    return list(zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)))


def analyze(path):
    head = np.fromfile(path, dtype=HEADER, count=1)
    if len(head) != 1 or head["magic"][0] != b"PWRLOG1" or head["record_size"][0] != SAMPLE.itemsize:
        return None
    h = head[0]
    st = path.stat()
    n = (st.st_size - HEADER.itemsize) // SAMPLE.itemsize
    rec = np.fromfile(path, dtype=SAMPLE, count=n, offset=HEADER.itemsize)
    if n < 2000:
        return None

    rt0 = h["start_realtime_ns"] / 1e9
    mono0 = h["start_monotonic_ns"] / 1e9
    interval = h["interval_ns"] / 1e9
    t = rec["t"].astype(np.float64) / 1e9 - mono0          # seconds since recording start
    v = rec["v"]

    # interval 0: one record per edge (plus one per second while the pin is quiet).
    edge_mode = interval == 0

    # Missed samples (logger stalls). Not meaningful for edge recordings.
    dt = np.diff(t)
    missed = 0 if edge_mode else int(np.sum(np.round(dt[dt > 1.5 * interval] / interval) - 1))

    # Rising-edge (zero-crossing) times. Edge records carry the time itself; for
    # sampled recordings take the midpoint between the 0 and the 1 sample.
    r = np.flatnonzero((v[:-1] == 0) & (v[1:] == 1))
    edges = t[r + 1] if edge_mode else (t[r] + t[r + 1]) / 2

    first_s = int(np.ceil(t[0] + rt0))
    last_s = int(np.floor(t[-1] + rt0))
    secs = np.arange(first_s, last_s + 1)
    rel = secs - rt0                                         # same seconds, recording time

    # Per-second frequency by least squares (time vs cycle index) over the window.
    lo = np.searchsorted(edges, rel - FIT_WINDOW_S / 2)
    hi = np.searchsorted(edges, rel + FIT_WINDOW_S / 2)
    f = np.full(len(secs), np.nan)
    for k in range(len(secs)):
        i, j = lo[k], hi[k]
        if j - i < MIN_EDGES:
            continue
        y = edges[i:j] - edges[i]
        # Number each crossing by elapsed whole cycles, not by position in the list:
        # an edge lost in a logger stall (or a doubled glitch edge) would otherwise
        # shift every later index by one and read as a ~0.5 Hz jump.
        steps = np.diff(y)
        period = np.median(steps)
        cyc = np.round(steps / period)
        keep = np.concatenate(([True], cyc > 0))
        x = np.concatenate(([0.0], np.cumsum(cyc)))[keep]
        y = y[keep]
        x -= x.mean()
        f[k] = (x @ x) / (x @ (y - y.mean()))

    # Samples and edges per second, to tell "no signal" from "no data".
    s_lo = np.searchsorted(t, rel - 0.5)
    s_hi = np.searchsorted(t, rel + 0.5)
    n_samples = s_hi - s_lo
    n_edges = np.searchsorted(edges, rel + 0.5) - np.searchsorted(edges, rel - 0.5)
    if edge_mode:
        # A running logger writes at least once a second, signal or not.
        n_samples = (np.searchsorted(t, rel + 1.5) > np.searchsorted(t, rel - 1.5)).astype(int)
        expected = 1.0
    else:
        expected = 1.0 / interval

    valid = f[~np.isnan(f)]
    nominal = 60.0
    if valid.size and abs(valid.mean() - 50) < abs(valid.mean() - 60):
        nominal = 50.0

    events = []
    # Data gaps: the logger was not sampling.
    for a, b in _runs(n_samples < 0.5 * expected):
        events.append({"type": "gap", "start": int(secs[a]), "end": int(secs[b - 1]) + 1,
                       "note": "logger not sampling"})
    # No signal: samples arrive but the pin does not toggle (detector unpowered or unplugged).
    for a, b in _runs((n_samples >= 0.5 * expected) & (n_edges < nominal * 0.5)):
        if b - a >= 2:
            events.append({"type": "nosignal", "start": int(secs[a]), "end": int(secs[b - 1]) + 1,
                           "note": "no zero crossings"})

    # Excursions: sustained distance from nominal.
    dev = np.where(np.isnan(f), 0, f - nominal)
    for a, b in _runs(np.abs(dev) >= EXCURSION_HZ):
        if b - a >= EXCURSION_MIN_S:
            seg = f[a:b]
            k = int(np.nanargmax(np.abs(seg - nominal)))
            peak = float(seg[k])
            events.append({"type": "excursion", "start": int(secs[a]), "end": int(secs[b - 1]) + 1,
                           "at": int(secs[a + k]), "peak_hz": round(peak, 4),
                           "delta_mhz": round((peak - nominal) * 1000, 1)})

    # Steps: a fast fall (possible generator trip) or rise (possible load loss).
    if valid.size > STEP_WINDOW_S:
        w = STEP_WINDOW_S
        pad = np.concatenate((np.full(w, np.nan), f))
        windows = np.lib.stride_tricks.sliding_window_view(pad, w)[: len(f)]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN windows at the start
            prev_max = np.nanmax(windows, axis=1)
            prev_min = np.nanmin(windows, axis=1)
        for kind, cand, sign in (("drop", f - prev_max <= -STEP_HZ, -1), ("rise", f - prev_min >= STEP_HZ, 1)):
            idx = np.flatnonzero(cand & ~np.isnan(f))
            groups, cur = [], []
            for k in idx:
                if cur and k - cur[-1] > MERGE_S:
                    groups.append(cur); cur = []
                cur.append(k)
            if cur:
                groups.append(cur)
            for g in groups:
                a = max(0, g[0] - w)
                b = min(len(f), g[-1] + 1)
                seg = f[a:b]
                k_ext = a + int(np.nanargmin(seg) if sign < 0 else np.nanargmax(seg))
                pre = f[a:k_ext + 1]
                k_from = a + int(np.nanargmax(pre) if sign < 0 else np.nanargmin(pre))
                f_from, f_to = float(f[k_from]), float(f[k_ext])
                span = max(1, k_ext - k_from)
                events.append({"type": kind, "start": int(secs[k_from]), "end": int(secs[k_ext]) + 1,
                               "at": int(secs[k_ext]), "from_hz": round(f_from, 4), "to_hz": round(f_to, 4),
                               "peak_hz": round(f_to, 4),
                               "delta_mhz": round((f_to - f_from) * 1000, 1),
                               "rate_mhz_s": round(float((f_to - f_from) * 1000 / span), 2)})
    events.sort(key=lambda e: e["start"])

    # Minute aggregates for the overview.
    minutes = []
    m0 = first_s - first_s % 60
    for m in range(m0, last_s + 1, 60):
        seg = f[(secs >= m) & (secs < m + 60)]
        seg = seg[~np.isnan(seg)]
        if seg.size:
            minutes.append([m, round(float(seg.min()), 4), round(float(seg.mean()), 4), round(float(seg.max()), 4)])

    return {
        "version": VERSION,
        "name": path.name,
        "source_size": st.st_size,
        "source_mtime": st.st_mtime,
        "start": round(rt0 + t[0], 3),
        "end": round(rt0 + t[-1], 3),
        "interval_ns": int(h["interval_ns"]),
        "samples": int(n),
        "missed_samples": missed,
        "cycles": int(len(edges)),
        "nominal": nominal,
        "stats": {
            "mean": round(float(valid.mean()), 5) if valid.size else None,
            "min": round(float(valid.min()), 5) if valid.size else None,
            "max": round(float(valid.max()), 5) if valid.size else None,
            "sd_mhz": round(float(valid.std()) * 1000, 2) if valid.size else None,
        },
        "t0": first_s,
        "f": [None if np.isnan(x) else round(float(x), 5) for x in f],
        "minutes": minutes,
        "events": events,
    }


def get_summary(path, now=None):
    """Cached summary for a recording on disk; recomputed when stale."""
    now = time.time() if now is None else now
    SUMMARY_DIR.mkdir(parents=True, exist_ok=True)
    cache = SUMMARY_DIR / f"{path.name}.json"
    st = path.stat()
    if cache.exists():
        try:
            s = json.loads(cache.read_text())
            fresh = s.get("version") == VERSION and s.get("source_size") == st.st_size \
                and s.get("source_mtime") == st.st_mtime
            if fresh or (s.get("version") == VERSION and pwrlog.is_active(path, now)
                         and now - cache.stat().st_mtime < ACTIVE_REFRESH_S):
                return s
        except (ValueError, OSError):
            pass
    s = analyze(path)
    if s is not None:
        _write_json(cache, s)
    return s


def cached_summaries():
    """Summaries of every recording ever seen, including ones no longer on disk."""
    out = {}
    if SUMMARY_DIR.is_dir():
        for p in SUMMARY_DIR.glob("*.bin.json"):
            try:
                s = json.loads(p.read_text())
                if s.get("version") == VERSION:
                    out[s["name"]] = s
            except (ValueError, OSError, KeyError):
                pass
    return out


def summarize_finished():
    """Summarize every finished recording that has no current summary (for cron)."""
    done = 0
    now = time.time()
    for p in sorted(pwrlog.list_recordings()):
        if pwrlog.is_active(p, now):
            continue
        cache = SUMMARY_DIR / f"{p.name}.json"
        before = cache.stat().st_mtime if cache.exists() else None
        get_summary(p, now)
        if cache.exists() and cache.stat().st_mtime != before:
            done += 1
    return done


if __name__ == "__main__":
    t0 = time.time()
    n = summarize_finished()
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} summarized {n} recording(s) in {time.time() - t0:.1f} s", flush=True)
    sys.exit(0)
