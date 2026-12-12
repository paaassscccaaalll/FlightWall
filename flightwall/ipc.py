"""File-based IPC between renderer and web process (all files in paths.run_dir(), tmpfs on the Pi).

    frame.png      renderer -> web   current panel frame (128x64), rewritten every
                                      `preview_interval` seconds (1 s on the Pi, 0.1 s emulator)
    status.json    renderer -> web   see write_status() for the schema
    inbox/cmd-*.json web -> renderer   one file per command: {"cmd": str, "args": {...}, "ts": float}
                                      renderer executes and deletes it.

Commands understood by the renderer:
    show_ip        show the IP/QR boot screen now
    test_pattern   show the panel bring-up pattern for args.seconds (default 30)
    reload         re-read config (normally automatic)
    restart        exit cleanly; systemd restarts the service

Files work identically on Windows (dev) and Linux, need no extra daemons and
survive either side restarting. All writes are atomic (temp + rename).
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from . import paths
from .safeio import read_regular

FRAME_FILE = "frame.png"
STATUS_FILE = "status.json"
COMMAND_PREFIX = "cmd-"   # command files lie flat in the inbox: its parent (the run dir)
                          # is root-owned, so the inbox itself cannot be swapped for a link


def _replace(tmp: str, path: Path) -> None:
    """os.replace, retried briefly: on Windows (dev only) it fails with
    PermissionError while the other process has the target open."""
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 9:
                raise
            time.sleep(0.01)


def _atomic_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Atomic write. The temp file is created 0600 (mkstemp), so content is never
    readable by others before the final mode is applied; use mode=0o640 for secrets
    (the run dir is setgid flightwall-svc, so group = flightwall-svc). The mode is set on
    the open descriptor (fchmod), never by path."""
    # no fsync: run dir is tmpfs, durability is irrelevant, speed matters
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            if hasattr(os, "fchmod"):
                os.fchmod(f.fileno(), mode)
            else:  # Windows dev
                os.chmod(tmp, mode)
        _replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ----------------------------------------------------------------- renderer side

def write_frame_png(png: bytes) -> None:
    _atomic_bytes(paths.run_dir() / FRAME_FILE, png)


def write_status(status: dict[str, Any]) -> None:
    """Status schema (all keys optional for readers):
    {
      "ts": float, "version": str, "started_at": float, "fps": float,
      "mode": str,                       # current screen id, e.g. "overhead", "idle", "boot_info"
      "backend": "hardware" | "emulator",
      "online": bool,                    # last position poll succeeded
      "aircraft_in_range": int,
      "flights": [ {callsign, flight, airline, origin, destination, type, registration,
                    alt_ft, speed_kt, distance_km, bearing_deg, track_deg, squawk, tags} ],
      "providers": { name: {"last_success": float|None, "last_error": str|None,
                            "last_error_at": float|None, "calls": int, "failures": int} },
      "errors": [ {"ts": float, "msg": str} ],   # most recent last, max ~20
      "stats_today": {...},
      "night": bool, "brightness": int
    }
    """
    status = {**status, "ts": time.time()}
    _atomic_bytes(paths.run_dir() / STATUS_FILE, json.dumps(status, default=str).encode())


def take_commands() -> list[dict[str, Any]]:
    d = paths.inbox_dir()   # written by the web user: files read without following links
    out = []
    for f in sorted(d.glob(f"{COMMAND_PREFIX}*.json")):
        try:
            out.append(json.loads(read_regular(f, 64 * 1024)))
        except (OSError, ValueError):
            pass
        try:
            f.unlink()
        except OSError:
            pass
    return out


# ---------------------------------------------------------------------- web side

def read_frame_png() -> bytes | None:
    try:
        return (paths.run_dir() / FRAME_FILE).read_bytes()
    except OSError:
        return None


def read_status() -> dict[str, Any]:
    try:
        return json.loads((paths.run_dir() / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def send_command(cmd: str, **args: Any) -> None:
    d = paths.inbox_dir()
    name = f"{COMMAND_PREFIX}{time.time():.6f}-{uuid.uuid4().hex[:8]}.json"
    _atomic_bytes(d / name, json.dumps({"cmd": cmd, "args": args, "ts": time.time()}).encode())
