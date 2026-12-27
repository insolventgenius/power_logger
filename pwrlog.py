"""Shared rules for recordings, and the one place that reads their format.

Used by app.py, streamer.py, history.py and cleanup.py.
"""

import gzip
import os
import re
import time
import zlib
from pathlib import Path

import numpy as np

BASE_DIR = Path(__file__).resolve().parent
RECORDINGS_DIR = Path(os.environ.get("RECORDINGS_DIR", BASE_DIR / "recordings")).resolve()
FETCHED_DIR = RECORDINGS_DIR / ".fetched"  # one empty marker file per downloaded recording

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}\.powerlog$")

# The logger writes a whole file in one go, so a file untouched for this long is finished.
ACTIVE_WINDOW_S = 5

# Must match log_format.h. A recording is a gzip-compressed struct PowerLogFile:
#   int64 file_creation_timestamp; PowerLogRecord records[RECORD_COUNT]; int32 index; 4 bytes padding
RECORDS_OFFSET = 8  # records[] comes right after file_creation_timestamp
TAIL_SIZE = 8       # index and the padding after it
RECORD = np.dtype([("ntp", "<i8"),     # record_timestamp_ntp: ns since 1970, for axis labels
                   ("type", "<i4"),    # event_type: 0 = quiet for 1 s, 1 = rising edge, 2 = falling edge
                   ("pad", "V4"),
                   ("adj", "<i8")])    # record_timestamp_adj: raw clock, ns since boot, for measuring


def load(path: Path):
    """The recording's records as a numpy array, or None if it isn't a complete recording."""
    try:
        with gzip.open(path) as f:
            raw = f.read()
    except (OSError, EOFError, zlib.error):  # not gzip, or cut short
        return None
    # RECORD_COUNT is worked out from the size, so it can change in log_format.h.
    capacity, rest = divmod(len(raw) - RECORDS_OFFSET - TAIL_SIZE, RECORD.itemsize)
    if capacity < 1 or rest:
        return None
    index = int(np.frombuffer(raw, "<i4", 1, len(raw) - TAIL_SIZE)[0])
    if not 1 <= index <= capacity:
        return None
    return np.frombuffer(raw, RECORD, index, RECORDS_OFFSET)


def pin_levels(records):
    """Pin level (0 or 1) from each record on. A quiet record keeps the level before it."""
    level = (records["type"] == 1).astype(np.uint8)
    edges = np.flatnonzero(records["type"] != 0)
    if not len(edges):
        return np.zeros(len(records), np.uint8)  # no edge at all: the level is unknown
    last_edge = np.searchsorted(edges, np.arange(len(records)), side="right") - 1
    # Before the first edge the pin was at the opposite of what that edge set it to.
    return np.where(last_edge >= 0, level[edges[last_edge]], 1 - level[edges[0]]).astype(np.uint8)


def start_unix_ns(records) -> int:
    """Wall-clock time of the first record. Counted back from the last record, because after a
    boot the Pi's clock may only be set by NTP partway through the file."""
    return int(records["ntp"][-1] - (records["adj"][-1] - records["adj"][0]))


def list_recordings():
    if not RECORDINGS_DIR.is_dir():
        return []
    return [p for p in RECORDINGS_DIR.iterdir() if p.is_file() and NAME_RE.fullmatch(p.name)]


def is_active(path: Path, now: float | None = None) -> bool:
    """True while the logger may still be writing to this file."""
    now = time.time() if now is None else now
    return now - path.stat().st_mtime < ACTIVE_WINDOW_S


def fetched_at(path: Path):
    """Unix time of the last full download of this recording, or None."""
    marker = FETCHED_DIR / path.name
    try:
        return marker.stat().st_mtime
    except FileNotFoundError:
        return None


def mark_fetched(path: Path) -> None:
    FETCHED_DIR.mkdir(parents=True, exist_ok=True)
    (FETCHED_DIR / path.name).touch()


def forget_fetched(path: Path) -> None:
    (FETCHED_DIR / path.name).unlink(missing_ok=True)
