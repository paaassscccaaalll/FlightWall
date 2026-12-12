"""Device health readings for the web UI's Health page.

Every reader degrades gracefully: on Windows/macOS (development) or when a tool
is missing, the value is None and the UI shows "n/a". Nothing here raises.

Pi notes for the installer:
  * `vcgencmd` needs access to /dev/vcio -> add the web user to the `video` group.
  * WiFi SSID/signal come from `nmcli` (read-only, no privileges needed), with
    /proc/net/wireless + `iwgetid` as fallback.
"""

from __future__ import annotations

import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from typing import Any

from .. import __version__, ipc, paths

STALE_AFTER_S = 10.0  # renderer status older than this = renderer not running/hung

# `vcgencmd get_throttled` bit -> flag name. Bits 0-3: right now, 16-19: since boot.
THROTTLE_BITS = {
    0: "undervoltage_now",
    1: "freq_capped_now",
    2: "throttled_now",
    3: "soft_temp_limit_now",
    16: "undervoltage_since_boot",
    17: "freq_capped_since_boot",
    18: "throttled_since_boot",
    19: "soft_temp_limit_since_boot",
}

IS_LINUX = sys.platform.startswith("linux")


def run(args: list[str], timeout: float = 3.0) -> str | None:
    """Run a command (argument list, never a shell); stdout on success, else None."""
    if not shutil.which(args[0]):
        return None
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    return p.stdout


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


# ------------------------------------------------------------------- readers

def hostname() -> str:
    try:
        return socket.gethostname()
    except OSError:
        return "n/a"


def ip_addresses() -> list[str]:
    ips: list[str] = []
    out = run(["hostname", "-I"]) if IS_LINUX else None
    if out:
        ips = [a for a in out.split() if ":" not in a and not a.startswith("127.")]
    if not ips:
        # Asks the OS which source address it would use; UDP connect sends no packets.
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.0.2.1", 9))  # TEST-NET-1, never routed anywhere
                a = s.getsockname()[0]
                if not a.startswith("127.") and a != "0.0.0.0":
                    ips.append(a)
        except OSError:
            pass
    return ips


def cpu_temp_c() -> float | None:
    raw = _read("/sys/class/thermal/thermal_zone0/temp")
    if raw:
        try:
            return round(int(raw.strip()) / 1000.0, 1)
        except ValueError:
            pass
    out = run(["vcgencmd", "measure_temp"])  # "temp=48.3'C"
    if out and "=" in out:
        try:
            return float(out.split("=", 1)[1].split("'", 1)[0])
        except ValueError:
            pass
    return None


def decode_throttled(value: int) -> dict[str, Any]:
    flags = {name: bool(value & (1 << bit)) for bit, name in THROTTLE_BITS.items()}
    return {
        "raw": hex(value),
        "ok": value == 0,
        "problem_now": bool(value & 0xF),
        "flags": flags,
        "active": [n for n, on in flags.items() if on],
    }


def throttled() -> dict[str, Any] | None:
    out = run(["vcgencmd", "get_throttled"])  # "throttled=0x50005"
    if not out or "=" not in out:
        return None
    try:
        return decode_throttled(int(out.split("=", 1)[1].strip(), 16))
    except ValueError:
        return None


def uptime_s() -> float | None:
    raw = _read("/proc/uptime")
    if raw:
        try:
            return float(raw.split()[0])
        except (ValueError, IndexError):
            pass
    if sys.platform == "win32":
        try:
            import ctypes

            return ctypes.windll.kernel32.GetTickCount64() / 1000.0  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            pass
    return None


def load_avg() -> list[float] | None:
    try:
        return [round(x, 2) for x in os.getloadavg()]
    except (AttributeError, OSError):
        return None


def memory() -> dict[str, Any] | None:
    raw = _read("/proc/meminfo")
    if not raw:
        return None
    vals: dict[str, int] = {}
    for line in raw.splitlines():
        k, _, rest = line.partition(":")
        try:
            vals[k] = int(rest.split()[0])  # kB
        except (ValueError, IndexError):
            pass
    total, avail = vals.get("MemTotal"), vals.get("MemAvailable")
    if not total or avail is None:
        return None
    return {
        "total_mb": round(total / 1024),
        "available_mb": round(avail / 1024),
        "used_pct": round(100 * (total - avail) / total),
    }


def process_rss_mb() -> float | None:
    raw = _read("/proc/self/status")
    if raw:
        for line in raw.splitlines():
            if line.startswith("VmRSS:"):
                try:
                    return round(int(line.split()[1]) / 1024, 1)
                except (ValueError, IndexError):
                    return None
    return None


def disk() -> dict[str, Any] | None:
    try:
        u = shutil.disk_usage(paths.config_dir())
    except OSError:
        return None
    return {
        "total_gb": round(u.total / 1e9, 1),
        "free_gb": round(u.free / 1e9, 1),
        "used_pct": round(100 * u.used / u.total) if u.total else None,
    }


def wifi() -> dict[str, Any] | None:
    """{"ssid", "signal" (0-100 %), "source"} of the active WiFi link, or None."""
    from . import network  # local import: network imports nothing from here

    out = run(["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi", "list", "--rescan", "no"])
    if out:
        for line in out.splitlines():
            f = network.split_terse(line)
            if len(f) >= 3 and f[0] == "yes":
                try:
                    sig = int(f[2])
                except ValueError:
                    sig = None
                return {"ssid": f[1], "signal": sig, "source": "nmcli"}
    raw = _read("/proc/net/wireless")
    if raw:
        for line in raw.splitlines()[2:]:
            parts = line.split()
            if len(parts) >= 4:
                try:
                    quality = float(parts[2].rstrip("."))
                except ValueError:
                    continue
                ssid = (run(["iwgetid", "-r"]) or "").strip() or None
                return {"ssid": ssid, "signal": min(100, round(quality * 100 / 70)), "source": "proc"}
    return None


_version_cache: dict[str, Any] | None = None


def version() -> dict[str, Any]:
    global _version_cache
    if _version_cache is None:
        git = None
        if (paths.REPO_ROOT / ".git").exists():
            out = run(["git", "-C", str(paths.REPO_ROOT), "rev-parse", "--short", "HEAD"])
            git = out.strip() if out else None
        _version_cache = {"version": __version__, "git": git}
    return _version_cache


def renderer_status(status: dict[str, Any] | None = None, now: float | None = None) -> dict[str, Any]:
    """Summary of the renderer's status.json plus a staleness verdict."""
    st = ipc.read_status() if status is None else status
    now = time.time() if now is None else now
    ts = st.get("ts")
    age = round(now - ts, 1) if isinstance(ts, (int, float)) else None
    return {
        "running": age is not None and age <= STALE_AFTER_S,
        "stale": age is None or age > STALE_AFTER_S,
        "age_s": age,
        "mode": st.get("mode"),
        "backend": st.get("backend"),
        "fps": st.get("fps"),
        "online": st.get("online"),
        "aircraft_in_range": st.get("aircraft_in_range"),
        "night": st.get("night"),
        "brightness": st.get("brightness"),
        "version": st.get("version"),
        "providers": st.get("providers") or {},
        "errors": (st.get("errors") or [])[-20:],
    }


# ------------------------------------------------------------------- summary

_cache: tuple[float, dict[str, Any]] | None = None
_CACHE_S = 2.0  # several open phones must not spawn a subprocess storm


def get_health(use_cache: bool = True) -> dict[str, Any]:
    global _cache
    now = time.time()
    if use_cache and _cache and now - _cache[0] < _CACHE_S:
        return _cache[1]
    h = {
        "time": now,
        "platform": platform.system().lower() or "n/a",
        "hostname": hostname(),
        "ips": ip_addresses(),
        "wifi": wifi(),
        "cpu_temp_c": cpu_temp_c(),
        "throttled": throttled(),
        "uptime_s": uptime_s(),
        "load": load_avg(),
        "memory": memory(),
        "web_rss_mb": process_rss_mb(),
        "disk": disk(),
        "version": version(),
        "renderer": renderer_status(now=now),
    }
    _cache = (now, h)
    return h
