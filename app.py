"""Flask API for downloading power_logger recordings.

Recordings are the binary files written by ./logger (format in log_format.h, read by pwrlog.py).
Run:  python3 app.py            (listens on 0.0.0.0:5000)
Config (environment variables):
    RECORDINGS_DIR  folder holding .powerlog files (default: ./recordings)
    PORT            port to listen on (default: 5000)
"""

import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_from_directory

import history
import pwrlog
from pwrlog import BASE_DIR, NAME_RE, RECORDINGS_DIR

def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = None  # downloads only; no uploads accepted


def _resolve_recording(name: str) -> Path:
    """Return the path for a valid recording name, or abort with 400/404."""
    if not NAME_RE.fullmatch(name) or name in (".", ".."):
        abort(400, description="invalid recording name")
    path = (RECORDINGS_DIR / name).resolve()
    if path.parent != RECORDINGS_DIR or not path.is_file():
        abort(404, description="recording not found")
    return path


def _describe(path: Path, known: dict) -> dict:
    """What the recording contains. `known` is history.overviews(), so that finished
    recordings don't have to be decompressed again."""
    stat = path.stat()
    size = stat.st_size
    fetched = pwrlog.fetched_at(path)
    info = {
        "name": path.name,
        "size_bytes": size,
        "modified_utc": _iso(stat.st_mtime),
        # Still being written by the logger: its size will keep growing.
        "active": pwrlog.is_active(path),
        # Last full download of the finished file.
        "fetched_utc": _iso(fetched) if fetched else None,
        "valid": False,
    }
    s = known.get(path.name) or history.get_summary(path)
    if s is not None:
        info.update(
            {
                "valid": True,
                "start_realtime_ns": s["start_realtime_ns"],
                "record_count": s["samples"],
                "duration_s": s["duration_s"],
            }
        )
    return info


@app.get("/")
def home_page():
    return send_from_directory(BASE_DIR / "static", "index.html")


@app.get("/live")
def live_page():
    return send_from_directory(BASE_DIR / "static", "live.html")


@app.get("/history")
def history_page():
    return send_from_directory(BASE_DIR / "static", "history.html")


@app.get("/api/history")
def history_overview():
    """Every recording ever summarized: minute aggregates and events, no per-second data."""
    now = time.time()
    summaries = history.overviews()
    on_pi = {}
    for p in pwrlog.list_recordings():
        s = summaries.get(p.name) or history.get_summary(p, now)
        if s is not None:
            summaries[p.name] = s
            on_pi[p.name] = pwrlog.is_active(p, now)
    files, events = [], []
    for name, s in sorted(summaries.items(), key=lambda kv: kv[1]["start"]):
        overview = {k: v for k, v in s.items() if k not in ("f", "source_size", "source_mtime", "version")}
        overview["on_pi"] = name in on_pi
        overview["active"] = on_pi.get(name, False)
        files.append(overview)
        events.extend({**e, "file": name} for e in s["events"])
    nominal = files[-1]["nominal"] if files else 60.0
    return jsonify(nominal=nominal, files=files, events=events)


@app.get("/api/history/<name>")
def history_detail(name: str):
    """One recording's summary including the per-second frequency series `f` (t0 + index seconds)."""
    if not NAME_RE.fullmatch(name):
        abort(400, description="invalid recording name")
    path = (RECORDINGS_DIR / name).resolve()
    if path.parent == RECORDINGS_DIR and path.is_file():
        s = history.get_summary(path)
        on_pi = True
    else:
        s = history.archived_summary(name)
        on_pi = False
    if s is None:
        abort(404, description="no history for this recording")
    out = {k: v for k, v in s.items() if k not in ("source_size", "source_mtime", "version")}
    out["on_pi"] = on_pi
    return jsonify(out)


@app.get("/api/health")
def health():
    RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    files = [p for p in RECORDINGS_DIR.iterdir() if p.is_file() and NAME_RE.fullmatch(p.name)]
    newest = max(files, key=lambda p: p.stat().st_mtime, default=None)
    disk = shutil.disk_usage(RECORDINGS_DIR)
    logger = subprocess.run(["systemctl", "is-active", "--quiet", "power-logger.service"], check=False)
    return jsonify(
        status="ok",
        logger_active=logger.returncode == 0,
        recordings_dir=str(RECORDINGS_DIR),
        recording_count=len(files),
        recordings_bytes=sum(p.stat().st_size for p in files),
        newest_recording=newest.name if newest else None,
        # Seconds since the logger last wrote (it writes about every 5 min 20 s); measured on the Pi, so viewer clocks don't matter.
        newest_write_age_s=round(time.time() - newest.stat().st_mtime, 3) if newest else None,
        disk_free_bytes=disk.free,
        disk_total_bytes=disk.total,
    )


@app.get("/api/recordings")
def list_recordings():
    limit = request.args.get("limit", type=int)  # newest N only; default: all
    RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(
        (p for p in RECORDINGS_DIR.iterdir() if p.is_file() and NAME_RE.fullmatch(p.name)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    known = history.overviews()
    return jsonify(recordings=[_describe(p, known) for p in files[:limit]])


@app.get("/api/recordings/<name>/info")
def recording_info(name: str):
    return jsonify(_describe(_resolve_recording(name), history.overviews()))


@app.get("/api/recordings/<name>")
def download_recording(name: str):
    path = _resolve_recording(name)
    # Count it as fetched only when a finished file is sent whole (no Range request);
    # A partial or early copy never counts.
    if not pwrlog.is_active(path) and "Range" not in request.headers:
        pwrlog.mark_fetched(path)
    return send_from_directory(
        RECORDINGS_DIR, path.name, as_attachment=True, mimetype="application/octet-stream"
    )


@app.errorhandler(400)
@app.errorhandler(404)
def json_error(err):
    return jsonify(error=err.description), err.code


if __name__ == "__main__":
    RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    # "::" listens on IPv6 and, on Linux, IPv4 too (dual stack), so hostnames
    # that resolve to the Pi's IPv6 address work as well.
    app.run(host=os.environ.get("HOST", "::"), port=int(os.environ.get("PORT", "5000")))
