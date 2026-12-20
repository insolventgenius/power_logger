"""Shared rules for recordings, used by app.py and cleanup.py."""

import os
import re
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
RECORDINGS_DIR = Path(os.environ.get("RECORDINGS_DIR", BASE_DIR / "recordings")).resolve()
FETCHED_DIR = RECORDINGS_DIR / ".fetched"  # one empty marker file per downloaded recording

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}\.bin$")

# The logger flushes at least once a second, so a file untouched for this long is finished.
ACTIVE_WINDOW_S = 120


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
