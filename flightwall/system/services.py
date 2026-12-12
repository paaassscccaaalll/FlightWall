"""Reboot, renderer restart and software updates via systemd / deploy/update.sh.

The web process runs unprivileged, so these go through sudo. Each action is
exactly one fixed command matching deploy/sudoers-flightwall:

    /usr/bin/systemctl reboot
    /usr/bin/systemctl restart flightwall-renderer
    /opt/flightwall/app/deploy/update.sh --check
    /usr/bin/systemd-run --unit=flightwall-update --collect /opt/flightwall/app/deploy/update.sh

`sudo -n` never prompts; if a rule is missing the call fails fast. The renderer
restart then falls back to the IPC "restart" command (the renderer exits and
systemd's Restart=always brings it back). WiFi does not use sudo (polkit, see
network.py).

On a development machine (no systemd / no /opt/flightwall) reboot is skipped and
updates are simulated so the UI can be exercised.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from typing import Any

from .. import ipc, paths

SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_RUN = "/usr/bin/systemd-run"
UPDATE_SH = "/opt/flightwall/app/deploy/update.sh"
REBOOT_CMD = ["sudo", "-n", SYSTEMCTL, "reboot"]
RESTART_RENDERER_CMD = ["sudo", "-n", SYSTEMCTL, "restart", "flightwall-renderer"]
UPDATE_CHECK_CMD = ["sudo", "-n", UPDATE_SH, "--check"]
UPDATE_INSTALL_CMD = ["sudo", "-n", SYSTEMD_RUN, "--unit=flightwall-update", "--collect", UPDATE_SH]
UPDATE_STATE_FILE = "update.json"  # in run_dir, written by update.sh: {phase, message, ts}


def _on_pi() -> bool:
    return sys.platform.startswith("linux") and os.path.exists(SYSTEMCTL) and os.path.isdir("/run/systemd/system")


def _updates_real() -> bool:
    return _on_pi() and os.path.exists(UPDATE_SH)


def _sudo(cmd: list[str], timeout: float = 20) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def restart_renderer() -> str:
    """Returns "systemd" or "ipc" (which method was used)."""
    if _on_pi():
        p = _sudo(RESTART_RENDERER_CMD)
        if p is not None and p.returncode == 0:
            return "systemd"
    ipc.send_command("restart")
    return "ipc"


def reboot(delay: float = 1.5) -> bool:
    """Schedule a reboot after `delay` s so the HTTP response still reaches the phone.
    Returns False when not on a systemd Linux box (dev machine: nothing happens)."""
    if not _on_pi():
        return False

    def job():
        time.sleep(delay)
        _sudo(REBOOT_CMD)

    threading.Thread(target=job, daemon=True).start()
    return True


# ------------------------------------------------------------------ updates

def update_check() -> dict[str, Any]:
    """{"current", "latest", "available"} or {"error": str}. Takes a few seconds (git fetch)."""
    if not _updates_real():
        from .health import version

        v = version().get("git") or "dev"
        return {"current": v, "latest": v, "available": False, "simulated": True}
    p = _sudo(UPDATE_CHECK_CMD, timeout=90)
    if p is None:
        return {"error": "The update check did not finish."}
    try:
        data = json.loads((p.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": "The update check failed."}
    return data if isinstance(data, dict) else {"error": "The update check failed."}


def update_state() -> dict[str, Any]:
    try:
        return json.loads((paths.run_dir() / UPDATE_STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_state(phase: str, message: str) -> None:
    ipc._atomic_bytes(paths.run_dir() / UPDATE_STATE_FILE,
                      json.dumps({"phase": phase, "message": message, "ts": time.time()}).encode())


def update_install() -> dict[str, Any]:
    """Start update.sh detached (it restarts this web process). Progress: update_state()."""
    st = update_state()
    if st.get("phase") in ("installing", "rolling_back") and time.time() - st.get("ts", 0) < 600:
        return {"ok": False, "error": "An update is already running."}
    if not _updates_real():
        def fake():
            _write_state("installing", "Installing (simulated on the development computer)…")
            time.sleep(3)
            _write_state("done", "Simulated update finished. Nothing was changed.")

        threading.Thread(target=fake, daemon=True).start()
        return {"ok": True, "simulated": True}
    _write_state("starting", "Starting the update…")
    p = _sudo(UPDATE_INSTALL_CMD, timeout=20)
    if p is None or p.returncode != 0:
        _write_state("failed", "The update could not be started.")
        return {"ok": False, "error": "The update could not be started."}
    return {"ok": True}
