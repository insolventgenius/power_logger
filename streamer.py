"""Live feed server.

Tails a recording that ./logger is still writing and streams new samples to
browsers over a WebSocket (RFC 6455). Standard library only.

Run:  python3 streamer.py [path/to/recording.bin]
      (default: the newest .bin in RECORDINGS_DIR)
Env:  RECORDINGS_DIR (default ./recordings), WS_PORT (default 8765)

The live page is served by app.py at /live.

Protocol (server -> client, JSON text frames):
  {"type": "hello", "file": "run1.bin", "interval_ns": 1000000,
   "start_realtime_ns": 1797460343937594484}
      Sent once per connection, first. Resets the client's time origin.
  {"type": "samples", "t_ms": [0.0, 1.0, ...], "v": [0, 1, ...]}
      t_ms is milliseconds since the recording's start_monotonic_ns.
      v is the pin level, 0 or 1. Batches arrive as the logger flushes (about 1 s).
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

BASE_DIR = Path(__file__).resolve().parent
RECORDINGS_DIR = Path(os.environ.get("RECORDINGS_DIR", BASE_DIR / "recordings")).resolve()
WS_PORT = int(os.environ.get("WS_PORT", "8765"))
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
POLL_S = 0.05  # how often the file is checked for new samples

# Must match log_format.h (same values as app.py)
HEADER_FMT = "<8sIIQQQ"
SAMPLE_FMT = "<QB7x"
HEADER_SIZE = struct.calcsize(HEADER_FMT)
SAMPLE_SIZE = struct.calcsize(SAMPLE_FMT)
MAGIC = b"PWRLOG1\0"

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


# ---------- Tailing the recording ----------

LIVE_STEP_MS = 1.0  # the live page expects evenly spaced samples


def _expand(records, state):
    """Turn edge records [(t_ms, level), ...] into 1 ms samples for the live page.

    `state` holds the next grid time and the level there, and is updated.
    """
    t_ms, levels = [], []
    for record_ms, level in records:
        if state["next_ms"] is None:
            state["next_ms"], state["level"] = record_ms, level
        while state["next_ms"] < record_ms:
            t_ms.append(state["next_ms"])
            levels.append(state["level"])
            state["next_ms"] += LIVE_STEP_MS
        state["level"] = level
    return t_ms, levels

def _newest_recording():
    files = list(RECORDINGS_DIR.glob("*.bin"))
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime).resolve()


def _follow_newest():
    """Tail the newest recording, switching when the logger starts a new file."""
    while True:
        path = _newest_recording()
        if path is None:
            time.sleep(1)
            continue
        _tail(path, follow=True)
        time.sleep(1)


def _tail(path, follow=False):
    global _hello
    with path.open("rb") as f:
        # Wait for the full header; the logger writes it in one go but may flush late.
        buf = bytearray()
        while len(buf) < HEADER_SIZE:
            chunk = f.read(HEADER_SIZE - len(buf))
            if not chunk:
                time.sleep(POLL_S)
                continue
            buf += chunk
        magic, header_size, record_size, interval_ns, start_rt, start_mono = struct.unpack(
            HEADER_FMT, bytes(buf)
        )
        if magic != MAGIC or header_size != HEADER_SIZE or record_size != SAMPLE_SIZE:
            print(f"{path} is not a power_logger recording", file=sys.stderr, flush=True)
            return
        _hello = json.dumps(
            {
                "type": "hello",
                "file": path.name,
                "interval_ns": interval_ns or int(LIVE_STEP_MS * 1e6),
                "start_realtime_ns": start_rt,
            }
        )
        # Tell connected clients about this file so they reset their time origin.
        _broadcast(_hello)

        # Start at the current end: clients get new samples only.
        end = f.seek(0, os.SEEK_END)
        offset = HEADER_SIZE + ((end - HEADER_SIZE) // SAMPLE_SIZE) * SAMPLE_SIZE

        state = {"next_ms": None, "level": 0}
        while True:
            if follow and _newest_recording() != path:
                return  # the logger started a new file; _follow_newest switches to it
            f.seek(offset)
            data = f.read()
            usable = (len(data) // SAMPLE_SIZE) * SAMPLE_SIZE  # ignore a partly written record
            if usable:
                offset += usable
                t_ms, levels = [], []
                for t_ns, level in struct.iter_unpack(SAMPLE_FMT, data[:usable]):
                    t_ms.append((t_ns - start_mono) / 1e6)
                    levels.append(level)
                if interval_ns == 0:
                    t_ms, levels = _expand(zip(t_ms, levels), state)
                _broadcast(json.dumps({"type": "samples", "t_ms": t_ms, "v": levels}))
            time.sleep(POLL_S)


def main():
    if len(sys.argv) > 1:
        path = Path(sys.argv[1]).resolve()
        threading.Thread(target=_tail, args=(path,), daemon=True).start()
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
