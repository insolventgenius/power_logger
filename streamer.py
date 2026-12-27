"""Live feed server.

The logger saves a whole recording at once, about every 5 min 20 s. This replays each
new recording at its original speed to browsers over a WebSocket (RFC 6455), so the
live page runs smoothly but one recording's length behind.

Run:  python3 streamer.py [path/to/recording.powerlog]
      (default: follow the newest recording in RECORDINGS_DIR)
Env:  RECORDINGS_DIR (default ./recordings), WS_PORT (default 8765)

The live page is served by app.py at /live.

Protocol (server -> client, JSON text frames):
  {"type": "hello", "file": "12-27-2026_19-07.powerlog", "interval_ns": 1000000,
   "start_realtime_ns": 1797460343937594484}
      Sent first on each connection, and again after a break in the recordings.
      Resets the client's time origin.
  {"type": "samples", "file": "...", "t_ms": [0.0, 1.0, ...], "v": [0, 1, ...]}
      t_ms is milliseconds since start_realtime_ns, on the raw clock. It keeps counting
      from one recording to the next.
      v is the pin level, 0 or 1. A batch is sent every SEND_S seconds.
"""

import base64
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time
from pathlib import Path

import numpy as np

import pwrlog
from pwrlog import RECORDINGS_DIR

WS_PORT = int(os.environ.get("WS_PORT", "8765"))
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
SEND_S = 0.25        # how often a batch of samples is sent
STEP_MS = 1.0        # the live page expects evenly spaced samples
START_DELAY_S = 2.0  # start this long after a file is saved, so the next one is always ready in time
MAX_BREAK_MS = 2000  # a longer break between two recordings starts a new time origin

_clients = set()
_clients_lock = threading.Lock()
_send_lock = threading.Lock()
_hello = None  # JSON text sent first to each new client; set once the header is read


# ---------- WebSocket framing (RFC 6455, server side) ----------

def _recv_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("client closed")
        buf += chunk
    return bytes(buf)


def _make_frame(payload, opcode=0x1):
    """Build an unmasked server-to-client frame. FIN is always set."""
    n = len(payload)
    if n < 126:
        head = struct.pack("!BB", 0x80 | opcode, n)
    elif n < 65536:
        head = struct.pack("!BBH", 0x80 | opcode, 126, n)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 127, n)
    return head + payload


def _handshake(conn):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk or len(data) > 16384:
            return False
        data += chunk
    headers = {}
    for line in data.split(b"\r\n")[1:]:
        name, sep, value = line.partition(b":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    key = headers.get(b"sec-websocket-key")
    if key is None or b"websocket" not in headers.get(b"upgrade", b"").lower():
        conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
        return False
    accept = base64.b64encode(hashlib.sha1(key + WS_GUID.encode()).digest())
    conn.sendall(
        b"HTTP/1.1 101 Switching Protocols\r\n"
        b"Upgrade: websocket\r\n"
        b"Connection: Upgrade\r\n"
        b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n"
    )
    return True


def _drop(conn):
    with _clients_lock:
        _clients.discard(conn)
    try:
        conn.close()
    except OSError:
        pass


def _broadcast(text):
    frame = _make_frame(text.encode())
    with _clients_lock:
        targets = list(_clients)
    for conn in targets:
        try:
            with _send_lock:
                conn.sendall(frame)
        except OSError:
            _drop(conn)


def _serve(conn):
    """Handle one client: handshake, hello, then read frames until it leaves."""
    try:
        if not _handshake(conn):
            return
        # A client that stops reading (e.g. a sleeping laptop) must not stall the
        # broadcast for everyone: give up on a send after 5 s and drop that client.
        # (SO_SNDTIMEO only affects sends; reads may still block indefinitely.)
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("ll", 5, 0))
        while _hello is None:
            time.sleep(0.1)
        with _send_lock:
            conn.sendall(_make_frame(_hello.encode()))
        with _clients_lock:
            _clients.add(conn)
        while True:
            b0, b1 = _recv_exact(conn, 2)
            opcode = b0 & 0x0F
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", _recv_exact(conn, 2))[0]
            elif length == 127:
                length = struct.unpack("!Q", _recv_exact(conn, 8))[0]
            mask = _recv_exact(conn, 4) if b1 & 0x80 else None
            payload = _recv_exact(conn, length) if length else b""
            if mask:
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
            if opcode == 0x8:  # close
                break
            if opcode == 0x9:  # ping -> pong with the same payload
                with _send_lock:
                    conn.sendall(_make_frame(payload, 0xA))
            # Text/binary from the client is ignored; this feed is one-way.
    except (OSError, ConnectionError, struct.error):
        pass
    finally:
        _drop(conn)


# ---------- Replaying recordings ----------

class Player:
    """Replays recordings one after another on one continuous time axis."""

    def __init__(self):
        self.origin_ns = None  # raw-clock time that t_ms counts from
        self.end_ms = 0.0      # time and pin level at the end of the last recording
        self.level = 0

    def play(self, path, started):
        """Send the recording at its original speed. `started` is the time.monotonic() at which
        its first record was due; whatever should already have been sent is skipped.
        Returns False if the file is not a complete recording."""
        global _hello
        rec = pwrlog.load(path)
        if rec is None:
            return False
        adj, levels = rec["adj"], pwrlog.pin_levels(rec)

        gap_ms = None if self.origin_ns is None else (int(adj[0]) - self.origin_ns) / 1e6 - self.end_ms
        if gap_ms is None or not 0 <= gap_ms <= MAX_BREAK_MS:
            self.origin_ns = int(adj[0])
            _hello = json.dumps({"type": "hello", "file": path.name, "interval_ns": int(STEP_MS * 1e6),
                                 "start_realtime_ns": pwrlog.start_unix_ns(rec)})
            _broadcast(_hello)  # connected clients reset their time origin
            t_ms = (adj - self.origin_ns) / 1e6
        else:  # carry the last level over to this recording's first record
            t_ms = np.concatenate(([self.end_ms], (adj - self.origin_ns) / 1e6))
            levels = np.concatenate(([self.level], levels))

        first_ms, last_ms = t_ms[0], t_ms[-1]
        sent_ms = first_ms + max(0.0, time.monotonic() - started) * 1000
        while sent_ms < last_ms:
            time.sleep(SEND_S)
            due_ms = min(last_ms, first_ms + (time.monotonic() - started) * 1000)
            grid = np.arange(np.ceil(sent_ms / STEP_MS), np.ceil(due_ms / STEP_MS)) * STEP_MS
            if len(grid):
                v = levels[np.searchsorted(t_ms, grid, side="right") - 1]
                _broadcast(json.dumps({"type": "samples", "file": path.name,
                                       "t_ms": grid.tolist(), "v": v.tolist()}))
            sent_ms = max(sent_ms, due_ms)
        self.end_ms, self.level = float(last_ms), int(levels[-1])
        return True


def _follow_newest():
    """Replay the newest recording, then the next one, and so on."""
    player, played = Player(), None
    while True:
        files = pwrlog.list_recordings()
        path = max(files, key=lambda p: p.stat().st_mtime, default=None)
        if path is None or path == played:
            time.sleep(SEND_S)
            continue
        # The file was saved right after its last record, so timing the replay from then keeps
        # the delay constant and joins the end of one recording to the start of the next.
        age_s = max(0.0, time.time() - path.stat().st_mtime)
        if player.play(path, time.monotonic() - age_s + START_DELAY_S):
            played = path
        else:
            time.sleep(1)  # probably still being written


def main():
    if len(sys.argv) > 1:
        path = Path(sys.argv[1]).resolve()
        threading.Thread(target=Player().play, args=(path, time.monotonic()), daemon=True).start()
        what = str(path)
    else:
        threading.Thread(target=_follow_newest, daemon=True).start()
        what = f"newest recording in {RECORDINGS_DIR}"

    # Listen on IPv6 and IPv4 together, so hostnames that resolve to IPv6 work too.
    srv = socket.create_server(
        ("", WS_PORT), family=socket.AF_INET6, dualstack_ipv6=True, reuse_port=False
    )
    print(f"streaming {what} on ws://[::]:{WS_PORT} (IPv4 and IPv6)", flush=True)
    while True:
        conn, _addr = srv.accept()
        threading.Thread(target=_serve, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
