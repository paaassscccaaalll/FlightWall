"""Tiny systemd helpers without dependencies: sd_notify and a wall-clock sanity check.

sd_notify: with Type=notify + WatchdogSec=30 in the unit, the renderer sends
READY=1 once the matrix is up and WATCHDOG=1 from the frame loop; if the loop
hangs, systemd kills and restarts the service.

clock_synced: the Pi has no RTC. Until NTP has synced the time may be stale
(fake-hwclock) or 1970, so the clock face shows "--:--" and night "off" is
not applied.
"""

from __future__ import annotations

import os
import socket
import sys
import time
from pathlib import Path

TIMESYNC_DIR = Path("/run/systemd/timesync")
MIN_YEAR = 2025


def notify(message: str) -> bool:
    """Send a datagram to $NOTIFY_SOCKET. Returns False if not running under systemd."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr or not hasattr(socket, "AF_UNIX"):
        return False
    if addr[0] == "@":  # abstract namespace
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.settimeout(0.5)
            s.sendto(message.encode(), addr)
        return True
    except OSError:
        return False


def watchdog_interval(default: float = 5.0) -> float:
    """How often to ping: half of WATCHDOG_USEC (if set), at most `default` seconds."""
    try:
        usec = int(os.environ.get("WATCHDOG_USEC", "0"))
    except ValueError:
        usec = 0
    if usec > 0:
        return max(0.5, min(default, usec / 2e6))
    return default


class ClockCheck:
    """Latched check whether the wall clock can be trusted (re-checked every 5 s)."""

    def __init__(self, timesync_dir: Path = TIMESYNC_DIR, platform: str = sys.platform):
        self.dir = timesync_dir
        self.linux = platform.startswith("linux")
        self._ok = False
        self._checked = -1e9

    def ok(self, now_mono: float | None = None) -> bool:
        if self._ok:
            return True
        now_mono = time.monotonic() if now_mono is None else now_mono
        if now_mono - self._checked < 5.0:
            return False
        self._checked = now_mono
        if time.localtime().tm_year < MIN_YEAR:
            return False
        if self.linux:
            try:
                if self.dir.is_dir():  # systemd-timesyncd in use: wait for its flag file
                    self._ok = (self.dir / "synchronized").exists()
                    return self._ok
            except OSError:
                pass
        self._ok = True  # no timesyncd (chrony, Windows dev box, ...): trust a plausible year
        return True
