#!/usr/bin/env python3
"""Delete old recordings. Meant to run from cron every 15 minutes.

A recording is deleted when it is finished (the logger is no longer writing it) and:
  1. it is older than --max-age-days (default 14), downloaded or not; or
  2. free space is below --min-free-gb (default 5): the oldest finished files go
     first until there is enough room.
The file being written is never deleted.

Usage: python3 cleanup.py [--dry-run] [--max-age-days D] [--min-free-gb G]
"""

import argparse
import fcntl
import shutil
import sys
import time
from datetime import datetime

import history
import pwrlog


def log(msg):
    print(f"{datetime.now().isoformat(timespec='seconds')} {msg}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="show what would be deleted, delete nothing")
    ap.add_argument("--max-age-days", type=float, default=14.0)
    ap.add_argument("--min-free-gb", type=float, default=5.0)
    args = ap.parse_args()

    if not pwrlog.RECORDINGS_DIR.is_dir():
        log(f"no recordings directory at {pwrlog.RECORDINGS_DIR}; nothing to do")
        return 0

    # One run at a time, in case a run is slow and cron starts the next.
    lock = open(pwrlog.RECORDINGS_DIR / ".cleanup.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another cleanup is running; skipping")
        return 0

    now = time.time()
    finished = sorted(
        (p for p in pwrlog.list_recordings() if not pwrlog.is_active(p, now)),
        key=lambda p: p.stat().st_mtime,
    )
    doomed = {}  # path -> reason
    for p in finished:
        age_days = (now - p.stat().st_mtime) / 86400
        if age_days > args.max_age_days:
            doomed[p] = f"older than {args.max_age_days:g} days"

    # Free-space floor: count what the rules above already free, then take the oldest.
    free = shutil.disk_usage(pwrlog.RECORDINGS_DIR).free + sum(p.stat().st_size for p in doomed)
    floor = args.min_free_gb * 1024**3
    for p in finished:
        if free >= floor:
            break
        if p not in doomed:
            doomed[p] = f"disk below {args.min_free_gb:g} GB free"
            free += p.stat().st_size

    freed = 0
    for p, reason in sorted(doomed.items(), key=lambda kv: kv[0].name):
        size = p.stat().st_size
        if args.dry_run:
            log(f"would delete {p.name} ({size / 1e6:.1f} MB): {reason}")
        else:
            # Keep the history browser's summary even after the raw file is gone.
            try:
                history.get_summary(p)
            except Exception as e:  # never let a bad file block cleanup
                log(f"could not summarize {p.name} before deleting: {e}")
            p.unlink()
            pwrlog.forget_fetched(p)
            log(f"deleted {p.name} ({size / 1e6:.1f} MB): {reason}")
        freed += size

    # Drop markers whose recording is gone (e.g. deleted by hand).
    if pwrlog.FETCHED_DIR.is_dir() and not args.dry_run:
        names = {p.name for p in pwrlog.list_recordings()}
        for m in pwrlog.FETCHED_DIR.iterdir():
            if m.name not in names:
                m.unlink()

    kept = len(pwrlog.list_recordings())
    verb = "would free" if args.dry_run else "freed"
    log(f"done: {len(doomed)} file(s), {verb} {freed / 1e6:.1f} MB; {kept} recording(s) on disk")
    return 0


if __name__ == "__main__":
    sys.exit(main())
