#!/usr/bin/env python3
"""Redeploy everything in this project.

    sudo python3 deploy.py                 build, install, restart, verify
    sudo python3 deploy.py --skip-logger   same, but leave the running logger alone
                                           (restarting it loses the edges not yet saved, up to 5 min 20 s)

Steps:
  1. Build the logger and clock_test with CMake and compile-check the Python files, as the
     project's owner. If anything fails here, nothing is restarted.
  2. Install the systemd units (logger, web app, live feed) and enable them at boot.
  3. Install the cron job (history summaries + cleanup every 15 min).
  4. Restart the services.
  5. Verify: services active, logger at realtime priority, web API
     answering, live feed accepting WebSocket connections.
"""

import argparse
import base64
import filecmp
import json
import os
import pwd
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
UNITS = ["power-logger.service", "power-stream.service", "power-web.service"]
SYSTEMD_DIR = Path("/etc/systemd/system")
PY_FILES = ["app.py", "streamer.py", "history.py", "cleanup.py", "pwrlog.py"]
WEB_PORT, WS_PORT = 5000, 8765
MAX_WRITE_AGE_S = 400  # the logger saves a file about every 320 s
CRON_LINE = (f"*/15 * * * * cd {PROJECT} && (/usr/bin/python3 history.py; /usr/bin/python3 cleanup.py)"
             f" >> {PROJECT}/logs/cleanup.log 2>&1")

GREEN, RED, AMBER, CYAN, DIM, BOLD, RESET = ("\033[92m", "\033[91m", "\033[93m", "\033[96m", "\033[2m", "\033[1m", "\033[0m") \
    if sys.stdout.isatty() else ("",) * 7


def step(msg):
    print(f"\n{CYAN}{BOLD}▶ {msg}{RESET}")


def ok(msg):
    print(f"  {GREEN}✔{RESET} {msg}")


def warn(msg):
    print(f"  {AMBER}!{RESET} {msg}")


def fail(msg):
    print(f"  {RED}✘ {msg}{RESET}")


def die(msg):
    fail(msg)
    print(f"\n{RED}{BOLD}Deploy stopped.{RESET} Services were not restarted by this run.")
    sys.exit(1)


def owner():
    """The non-root user who owns the project (and runs the services)."""
    name = os.environ.get("SUDO_USER")
    if not name or name == "root":
        name = pwd.getpwuid(PROJECT.stat().st_uid).pw_name
    return pwd.getpwnam(name)


def run(cmd, as_user=None, check=True, capture=False, **kw):
    """Run a command, optionally as another user (so build files aren't root-owned)."""
    if as_user is not None and os.geteuid() == 0 and as_user.pw_uid != 0:
        env = dict(os.environ, HOME=as_user.pw_dir, USER=as_user.pw_name, LOGNAME=as_user.pw_name)
        kw.update(user=as_user.pw_uid, group=as_user.pw_gid, extra_groups=os.getgrouplist(as_user.pw_name, as_user.pw_gid), env=env)
    res = subprocess.run(cmd, cwd=kw.pop("cwd", PROJECT), text=True,
                         capture_output=capture, **kw)
    if check and res.returncode != 0:
        out = ((res.stdout or "") + (res.stderr or "")).strip() if capture else ""
        die(f"{' '.join(map(str, cmd))} failed (exit {res.returncode})" + (f"\n{out}" if out else ""))
    return res


# ---------------------------------------------------------------- steps

def build(user):
    step("Building")
    build_dir = PROJECT / "build"
    if not shutil.which("cmake"):
        die("cmake is not installed: sudo apt install -y cmake")
    if not Path("/usr/include/zlib.h").exists():
        die("zlib's header is not installed: sudo apt install -y zlib1g-dev")
    # The units name a fixed folder and user; anything else would only fail after installing them.
    for unit in UNITS:
        lines = (PROJECT / "systemd" / unit).read_text().splitlines()
        for want in (f"WorkingDirectory={PROJECT}", f"User={user.pw_name}"):
            if want not in lines:
                die(f"systemd/{unit} does not say {want}: clone to the folder and user it names, or edit it")
    if not (build_dir / "CMakeCache.txt").exists():
        run(["cmake", "-S", str(PROJECT), "-B", str(build_dir)], as_user=user, capture=True)
    run(["cmake", "--build", str(build_dir)], as_user=user, capture=True)
    ok(f"logger built: {build_dir / 'logger'}")
    ok(f"clock_test built: {build_dir / 'clock_test'}")

    for name in PY_FILES:
        try:
            compile((PROJECT / name).read_text(), name, "exec")  # syntax check, writes nothing
        except SyntaxError as e:
            die(f"{name} has a syntax error, line {e.lineno}: {e.msg}")
    ok(f"python files compile: {', '.join(PY_FILES)}")

    # Import check catches missing modules (flask, numpy) before services crash on them.
    res = run([sys.executable, "-c", "import flask, numpy"], as_user=user, check=False, capture=True)
    if res.returncode != 0:
        die("python dependencies missing (flask / numpy): sudo apt install -y python3-flask python3-numpy")
    ok("python dependencies present (flask, numpy)")

    script = PROJECT / "systemd" / "run-logger.sh"
    if not os.access(script, os.X_OK):
        script.chmod(0o755)
        ok("made run-logger.sh executable")
    for d in ("recordings", "logs"):
        p = PROJECT / d
        if not p.exists():
            p.mkdir()
            os.chown(p, user.pw_uid, user.pw_gid)
            ok(f"created {d}/")


def install_units():
    step("Installing systemd units")
    changed = False
    for unit in UNITS:
        src, dst = PROJECT / "systemd" / unit, SYSTEMD_DIR / unit
        if not src.exists():
            die(f"missing {src}")
        if dst.exists() and filecmp.cmp(src, dst, shallow=False):
            ok(f"{unit} unchanged")
        else:
            shutil.copy2(src, dst)
            changed = True
            ok(f"{unit} installed")
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--quiet", *UNITS])
    ok("units enabled at boot" + (" (daemon reloaded)" if changed else ""))


def install_cron(user):
    step("Installing cron job")
    res = run(["crontab", "-u", user.pw_name, "-l"], check=False, capture=True)
    current = res.stdout.splitlines() if res.returncode == 0 else []
    # Replace any earlier version of our line (it always cds into this project), keep everything else.
    others = [l for l in current if str(PROJECT) not in l]
    new = others + [CRON_LINE]
    if current == new:
        ok("cron job already current")
        return
    run(["crontab", "-u", user.pw_name, "-"], input="\n".join(new) + "\n", capture=True)
    ok(f"cron job installed for {user.pw_name} (every 15 min: history summaries, then cleanup)")
    if len(others):
        ok(f"kept {len(others)} other crontab entr{'y' if len(others) == 1 else 'ies'} untouched")


def restart(skip_logger):
    step("Restarting services")
    order = ["power-stream.service", "power-web.service"] + ([] if skip_logger else ["power-logger.service"])
    for unit in order:
        run(["systemctl", "restart", unit])
        ok(f"{unit} restarted")
    if skip_logger:
        warn("power-logger left running (--skip-logger)")


# ---------------------------------------------------------------- verification

def check_ws(port):
    key = base64.b64encode(os.urandom(16)).decode()
    with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
        s.sendall(f"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        return s.recv(64).split(b"\r\n")[0].decode(errors="replace")


def verify(skip_logger):
    step("Verifying")
    problems = 0

    # Give services a moment, then retry for up to ~10 s.
    deadline = time.time() + 10
    for unit in UNITS:
        while True:
            state = run(["systemctl", "is-active", unit], check=False, capture=True).stdout.strip()
            if state == "active" or time.time() > deadline:
                break
            time.sleep(0.5)
        if state == "active":
            ok(f"{unit} active")
        else:
            fail(f"{unit} is {state}: journalctl -u {unit} -n 30")
            problems += 1

    pid = run(["systemctl", "show", "-p", "MainPID", "--value", "power-logger.service"], check=False, capture=True).stdout.strip()
    sched = run(["ps", "-o", "cls=,rtprio=", "-p", pid], check=False, capture=True).stdout.split() if pid and pid != "0" else []
    # MainPID is the wrapper's exec'd logger; ps prints e.g. "FF 50".
    if sched[:1] == ["FF"]:
        ok(f"logger running at realtime priority (SCHED_FIFO {sched[1] if len(sched) > 1 else '?'})")
    else:
        fail(f"logger not at realtime priority (got {' '.join(sched) or 'no process'})")
        problems += 1

    health = None
    while time.time() < deadline + 5:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{WEB_PORT}/api/health", timeout=2) as r:
                health = json.load(r)
            break
        except OSError:
            pass
        time.sleep(0.5)
    if health is None:
        fail(f"web app not answering on port {WEB_PORT}: journalctl -u power-web -n 30")
        problems += 1
    else:
        ok(f"web app answering on port {WEB_PORT}")
        age = health.get("newest_write_age_s")
        if age is not None and age < MAX_WRITE_AGE_S:
            ok(f"logger writing {health['newest_recording']} (last write {age:.1f} s ago)")
        else:
            # Not a failure: a logger that was just started has nothing to save yet.
            warn("no recent recording yet; the first one is saved about 5 min 20 s after the logger starts")
        for page in ("/", "/live", "/history", "/api/history"):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{WEB_PORT}{page}", timeout=10) as r:
                    r.read()
                ok(f"GET {page} → {r.status}")
            except OSError as e:
                fail(f"GET {page} failed: {e}")
                problems += 1

    try:
        line = check_ws(WS_PORT)
        if " 101 " in line + " ":
            ok(f"live feed accepting WebSocket connections on port {WS_PORT}")
        else:
            fail(f"live feed answered '{line}' on port {WS_PORT}")
            problems += 1
    except OSError as e:
        fail(f"live feed not reachable on port {WS_PORT}: {e}")
        problems += 1

    return problems


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--skip-logger", action="store_true", help="don't restart the logger (restarting it loses the edges not yet saved)")
    args = ap.parse_args()

    if os.geteuid() != 0:
        print(f"{AMBER}{BOLD}hey, sudo, remember? 🙂{RESET}")
        print("This installs services and restarts them, which needs root. Run:")
        print(f"\n    {BOLD}sudo python3 {PROJECT / 'deploy.py'}{' --skip-logger' if args.skip_logger else ''}{RESET}\n")
        sys.exit(1)

    user = owner()
    print(f"{BOLD}PWRLOG deploy{RESET} {DIM}· {PROJECT} · services run as {user.pw_name}{RESET}")
    t0 = time.time()
    build(user)
    install_units()
    install_cron(user)
    restart(args.skip_logger)
    problems = verify(args.skip_logger)

    host = socket.gethostname()
    if problems:
        print(f"\n{RED}{BOLD}Deployed with {problems} problem(s).{RESET} See the ✘ lines above.")
        sys.exit(2)
    print(f"\n{GREEN}{BOLD}All systems go{RESET} in {time.time() - t0:.1f} s · http://{host}:{WEB_PORT}/")


if __name__ == "__main__":
    main()
