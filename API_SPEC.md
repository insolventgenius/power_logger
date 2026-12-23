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
  "recordings_dir": "/home/steve/Documents/power_logger/recordings",
  "recording_count": 3,
  "recordings_bytes": 16276104,
  "newest_recording": "20261216T230000Z.bin",
  "newest_write_age_s": 0.053,
  "disk_free_bytes": 110534709248,
  "disk_total_bytes": 125263417344
}
```
`newest_write_age_s` is measured on the Pi. Under about 5 means the logger is running.

### `GET /api/recordings`
Lists recordings, newest first.
```json
{
  "recordings": [
    {
      "name": "run1.bin",
      "size_bytes": 79688,
      "modified_utc": "2026-12-16T22:33:52.733103Z",
      "valid": true,
      "interval_ns": 1000000,
      "start_realtime_ns": 1797460343937594484,
      "start_monotonic_ns": 1015580919460,
      "record_count": 4978,
      "duration_s": 4.978
    }
  ]
}
```
Every entry also has:
- `active` (bool): the logger is still writing this file and it will keep growing. **Scrapers should skip active files** and fetch them once `active` is `false`.
- `fetched_utc` (string or null): when the finished file was last downloaded in full.

A file that is not a recognised recording has `"valid": false` and only `name`, `size_bytes`, `modified_utc`, `active` and `fetched_utc`.

## Rotation and deletion (important for scrapers)
- The logger starts a new file every hour, on the hour (UTC), named by its start time, e.g. `20261216T230000Z.bin`. A file stops being `active` about 2 minutes after it is finished.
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
- Must match `^[A-Za-z0-9_.-]{1,128}\.bin$`.
- No slashes. Anything else returns **400**.

## Errors
Every error is JSON:
```json
{"error": "recording not found"}
```
- `400`: invalid recording name
- `404`: recording not found (or an unknown route)

## Binary format (for parsing downloads)
All values are little-endian. Matches `log_format.h`.

Header, 40 bytes, at offset 0 (`struct` format `<8sIIQQQ`):

| Offset | Size | Field |
|---|---|---|
| 0 | 8 | file_type_signature, always `PWRLOG1\0` |
| 8 | 4 | header_size_bytes (always 40) |
| 12 | 4 | sample_size_bytes (always 16) |
| 16 | 8 | requested_sample_interval_ns; `0` means one record per edge (see below) |
| 24 | 8 | file_opened_system_time_unix_ns (Unix time, ns) |
| 32 | 8 | file_opened_sample_clock_ns |

Then zero or more records, 16 bytes each (`struct` format `<QB7x`):

| Offset | Size | Field |
|---|---|---|
| 0 | 8 | pin_read_sample_clock_ns (when the pin was read) |
| 8 | 1 | gpio_pin_level (0 or 1) |
| 9 | 7 | padding |

When `requested_sample_interval_ns` is `0`, each record is a level change and
`gpio_pin_level` is the level after it. A record repeating the previous level is
written when the pin has been quiet for one second. Records are not evenly
spaced, so take the duration from the timestamps.

Sample count = `(file_size - 40) / 16`, rounded down. A truncated last record is ignored.

Python example:
```python
import struct
HDR = struct.Struct("<8sIIQQQ")
REC = struct.Struct("<QB7x")
data = open("run1.bin", "rb").read()
magic, hsz, rsz, interval_ns, start_rt, start_mono = HDR.unpack_from(data, 0)
samples = [REC.unpack_from(data, HDR.size + i * REC.size)
           for i in range((len(data) - HDR.size) // REC.size)]
```

## Example client calls
```bash
curl http://<pi-address>:5000/api/health
curl http://<pi-address>:5000/api/recordings
curl -OJ http://<pi-address>:5000/api/recordings/run1.bin
```

## Running the server
```bash
cd /home/steve/Documents/power_logger
python3 -m pip install -r requirements.txt   # or: sudo apt install python3-flask
python3 app.py
```
Set `RECORDINGS_DIR` to change the folder served (default `./recordings`) and `PORT` to change the port (default `5000`).
The logger service writes to `recordings/` with `./build/logger recordings 1000 3600` (1 ms samples, a new file every hour).

## Notes
- There is no authentication. Anyone on the network who can reach port 5000 can download recordings. Keep it on a trusted LAN or add auth before exposing it further.
- The development server is single-user. For production use, run it under a WSGI server such as gunicorn.
