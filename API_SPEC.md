# power_logger API spec

Base URL: `http://<pi-address>:5000` (the Pi listens on all interfaces).
All responses are JSON except downloads. Times are UTC, ISO 8601 with a `Z` suffix.

## Endpoints

### `GET /` and `GET /live`
Home page (status and recordings) and the live feed page. HTML, for people, not scrapers.

### `GET /api/health`
Liveness and storage check.
```json
{
  "status": "ok",
  "logger_active": true,
  "recordings_dir": "/home/steve/Documents/power_logger/recordings",
  "recording_count": 3,
  "recordings_bytes": 16276104,
  "newest_recording": "12-27-2026_19-07.powerlog",
  "newest_write_age_s": 112.053,
  "disk_free_bytes": 110534709248,
  "disk_total_bytes": 125263417344
}
```
`logger_active` is whether systemd's `power-logger.service` is running. `newest_write_age_s` is measured on the Pi; the logger saves a file about every 320 s.

### `GET /api/recordings`
Lists recordings, newest first. `?limit=N` returns only the newest N.
```json
{
  "recordings": [
    {
      "name": "12-27-2026_19-07.powerlog",
      "size_bytes": 381281,
      "modified_utc": "2026-12-16T22:33:52.733103Z",
      "valid": true,
      "start_realtime_ns": 1797460343937594484,
      "record_count": 38400,
      "duration_s": 319.992
    }
  ]
}
```
Every entry also has:
- `active` (bool): the logger is still writing this file and it will keep growing. **Scrapers should skip active files** and fetch them once `active` is `false`.
- `fetched_utc` (string or null): when the finished file was last downloaded in full.

A file that is not a recognised recording has `"valid": false` and only `name`, `size_bytes`, `modified_utc`, `active` and `fetched_utc`.

## Rotation and deletion (important for scrapers)
- The logger saves a whole file each time its buffer fills up, about every 5 min 20 s, named by the time it was saved (UTC, `MM-DD-YYYY_HH-MM`), e.g. `12-27-2026_19-07.powerlog`. A file stops being `active` 5 seconds after it is saved.
- A **full** download (`GET /api/recordings/{name}` with no `Range` header) of a finished file marks it as fetched. Downloads of active files and `Range` requests do not count.
- `cleanup.py` runs every 15 minutes and deletes finished files older than 14 days, fetched or not. If free disk space drops below 5 GB, the oldest finished files are deleted sooner.
- So a scraper that polls at least every few days and downloads every finished file it hasn't fetched yet will never miss data.

### `GET /api/recordings/{name}/info`
Same object as one entry in the list above. Returns 400 or 404 on a bad or missing name.

### `GET /api/recordings/{name}`
Downloads the raw recording as `application/octet-stream` with
`Content-Disposition: attachment; filename="{name}"`.

### `GET /api/history`
Every recording ever summarized, including ones cleanup has deleted (`"on_pi": false`). Per recording: `start`/`end` (Unix s), `stats` (`mean`, `min`, `max`, `sd_mhz`), `minutes` (`[minute_start, min_hz, mean_hz, max_hz]`), `events`, `on_pi`, `active`. Also a flat `events` list with a `file` field on each.

Event types: `drop` / `rise` (frequency moved at least 30 mHz within 10 s, which is a possible generator trip or load loss), `excursion` (at least 50 mHz from nominal for 3 s or more), `gap` (logger not sampling), `nosignal` (no zero crossings). Fields: `start`, `end`, `at`, `delta_mhz`, `from_hz`, `to_hz`, `peak_hz`, `rate_mhz_s` (where they apply).

### `GET /api/history/{name}`
One recording's summary plus `f`: frequency once per second (Hz, or `null` for no reading), where element `i` is at Unix time `t0 + i`. Each value is a least-squares fit of zero-crossing times over a 2 s window (about 2 mHz noise).

## Naming rules for `{name}`
- Must match `^[A-Za-z0-9_.-]{1,128}\.powerlog$`.
- No slashes. Anything else returns **400**.

## Errors
Every error is JSON:
```json
{"error": "recording not found"}
```
- `400`: invalid recording name
- `404`: recording not found (or an unknown route)

## Binary format (for parsing downloads)
A recording is gzip-compressed. Uncompressed it is one `struct PowerLogFile` from `log_format.h`,
little-endian, 921616 bytes:

| Offset | Size | Field |
|---|---|---|
| 0 | 8 | file_creation_timestamp: when the file was saved (Unix time, seconds) |
| 8 | 38400 x 24 | records |
| 921608 | 4 | index: how many records are filled in |
| 921612 | 4 | padding |

Each record is 24 bytes (`struct` format `<qi4xq`):

| Offset | Size | Field |
|---|---|---|
| 0 | 8 | record_timestamp_ntp: Unix time, ns. For axis labels |
| 8 | 4 | event_type: 0 = nothing for one second, 1 = rising edge, 2 = falling edge |
| 12 | 4 | padding |
| 16 | 8 | record_timestamp_adj: raw clock, ns since boot. For measuring |

Python example:
```python
import gzip, struct
data = gzip.open("12-27-2026_19-07.powerlog").read()
(index,) = struct.unpack_from("<i", data, len(data) - 8)
records = list(struct.iter_unpack("<qi4xq", data[8:8 + index * 24]))  # (ntp, event_type, adj)
```

## Example client calls
```bash
curl http://<pi-address>:5000/api/health
curl http://<pi-address>:5000/api/recordings
curl -OJ http://<pi-address>:5000/api/recordings/12-27-2026_19-07.powerlog
```

## Running the server
```bash
cd /home/steve/Documents/power_logger
python3 -m pip install -r requirements.txt   # or: sudo apt install python3-flask
python3 app.py
```
Set `RECORDINGS_DIR` to change the folder served (default `./recordings`) and `PORT` to change the port (default `5000`).
The logger service writes to `recordings/` with `./build/logger recordings`.

## Notes
- There is no authentication. Anyone on the network who can reach port 5000 can download recordings. Keep it on a trusted LAN or add auth before exposing it further.
- The development server is single-user. For production use, run it under a WSGI server such as gunicorn.
