"""Network watchdog: WiFi client mode with a setup-hotspot fallback.

Runs as root (systemd unit flightwall-netwatch). State machine:

  boot ──► wait up to BOOT_GRACE s for NetworkManager to bring up a known WiFi
             │ connected ─► CLIENT
             │ timeout   ─► HOTSPOT (SSID config.network.hotspot_ssid, WPA2 password
             │                       from <config_dir>/hotspot_password; shown on the panel)
  CLIENT   ── link lost for > LOST_GRACE s ─► HOTSPOT
  HOTSPOT  ── every RETRY_EVERY s, if no phone is connected to the hotspot and a saved
              WiFi exists, stop the hotspot and try the saved networks for TRY_FOR s
              (covers "router boots slower than the Pi after a power cut") ─► CLIENT or back
  HOTSPOT  ── the web UI joined a network (nmcli connection up) ─► CLIENT

The current state is published to <run_dir>/network.json for the renderer (IP/QR
screen) and the web UI:
  {"mode": "client"|"hotspot"|"connecting"|"none", "ssid": str|None, "ip": str|None,
   "hotspot_ssid": str, "hotspot_password": str, "ts": float}

Captive portal: deploy/nm-captive.conf makes NetworkManager's shared-mode dnsmasq
answer every DNS name with the Pi's address, and the web app redirects OS
captive-portal probes to the WiFi page.
"""

from __future__ import annotations

import json
import logging
import secrets
import subprocess
import time

from .. import config as cfgmod
from .. import ipc, paths

log = logging.getLogger("flightwall.netwatch")

HOTSPOT_CON = "FlightWall-Setup"
IFACE = "wlan0"
BOOT_GRACE = 60
LOST_GRACE = 90
RETRY_EVERY = 300
TRY_FOR = 45
POLL = 5

_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alikes (l/1, o/0)


def nmcli(*args: str, timeout: float = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("nmcli %s failed: %s", args, e)
        return 1, ""


def hotspot_password() -> str:
    """Per-device WPA2 password, generated once (no default passwords)."""
    f = paths.config_dir() / "hotspot_password"
    try:
        pw = f.read_text().strip()
        if len(pw) >= 8:
            return pw
    except OSError:
        pass
    pw = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    cfgmod.atomic_write_text(f, pw + "\n")
    return pw


def active_wifi() -> tuple[str | None, str | None]:
    """(connection name, type-of-mode) of the active connection on wlan0."""
    rc, out = nmcli("-t", "-f", "GENERAL.CONNECTION,GENERAL.STATE", "device", "show", IFACE)
    if rc != 0:
        return None, None
    fields = dict(line.split(":", 1) for line in out.splitlines() if ":" in line)
    con = fields.get("GENERAL.CONNECTION") or None
    state = fields.get("GENERAL.STATE", "")
    if not con or con == "--" or not state.startswith("100"):
        return None, None
    return con, ("hotspot" if con == HOTSPOT_CON else "client")


def ip_of(iface: str = IFACE) -> str | None:
    rc, out = nmcli("-g", "IP4.ADDRESS", "device", "show", iface)
    if rc != 0 or not out:
        return None
    return out.split("|")[0].split("/")[0].strip() or None


def saved_wifi() -> list[str]:
    rc, out = nmcli("-t", "-f", "NAME,TYPE", "connection", "show")
    if rc != 0:
        return []
    names = []
    for line in out.splitlines():
        name, _, typ = line.rpartition(":")
        if typ == "802-11-wireless" and name != HOTSPOT_CON:
            names.append(name.replace("\\:", ":"))
    return names


def hotspot_clients() -> int:
    """Number of stations associated with our AP (via `iw`; 0 if unknown)."""
    try:
        p = subprocess.run(["iw", "dev", IFACE, "station", "dump"], capture_output=True, text=True, timeout=5)
        return p.stdout.count("Station ")
    except (OSError, subprocess.TimeoutExpired):
        return 0


def start_hotspot(ssid: str, password: str) -> bool:
    log.info("starting setup hotspot %r", ssid)
    nmcli("connection", "delete", HOTSPOT_CON)  # recreate so SSID/password changes apply
    rc, _ = nmcli("connection", "add", "type", "wifi", "ifname", IFACE, "con-name", HOTSPOT_CON,
                  "autoconnect", "no", "ssid", ssid,
                  "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
                  "ipv4.method", "shared", "ipv4.addresses", "10.42.0.1/24",
                  "ipv6.method", "disabled",
                  "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password)
    if rc != 0:
        return False
    rc, _ = nmcli("connection", "up", HOTSPOT_CON, timeout=40)
    return rc == 0


def stop_hotspot() -> None:
    nmcli("connection", "down", HOTSPOT_CON)


def try_saved_networks() -> bool:
    """Let NetworkManager autoconnect to any saved network; wait up to TRY_FOR s."""
    nmcli("device", "wifi", "rescan", timeout=15)
    nmcli("device", "connect", IFACE, timeout=TRY_FOR)
    deadline = time.monotonic() + TRY_FOR
    while time.monotonic() < deadline:
        con, mode = active_wifi()
        if mode == "client":
            return True
        time.sleep(POLL)
    return False


def publish(mode: str, ssid: str | None, ip: str | None, hs_ssid: str, hs_pw: str) -> None:
    data = {"mode": mode, "ssid": ssid, "ip": ip, "hotspot_ssid": hs_ssid,
            "hotspot_password": hs_pw, "ts": time.time()}
    ipc._atomic_bytes(paths.run_dir() / "network.json", json.dumps(data).encode())


def read_network_state() -> dict:
    """For renderer / web: the last published state ({} if netwatch is not running)."""
    try:
        return json.loads((paths.run_dir() / "network.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def run() -> None:
    hs_pw = hotspot_password()
    boot = time.monotonic()
    lost_since: float | None = None
    hotspot_since: float | None = None
    last_retry = 0.0

    while True:
        hs_ssid = cfgmod.load_config().network.hotspot_ssid
        con, mode = active_wifi()
        now = time.monotonic()

        if mode == "client":
            lost_since = hotspot_since = None
            publish("client", con, ip_of(), hs_ssid, hs_pw)

        elif mode == "hotspot":
            hotspot_since = hotspot_since or now
            publish("hotspot", hs_ssid, "10.42.0.1", hs_ssid, hs_pw)
            if (now - last_retry > RETRY_EVERY and saved_wifi() and hotspot_clients() == 0):
                last_retry = now
                log.info("hotspot idle; retrying saved networks")
                publish("connecting", None, None, hs_ssid, hs_pw)
                stop_hotspot()
                if not try_saved_networks():
                    start_hotspot(hs_ssid, hs_pw)

        else:  # nothing active
            lost_since = lost_since or now
            grace = BOOT_GRACE if now - boot < BOOT_GRACE + 5 else LOST_GRACE
            publish("connecting" if now - lost_since < grace else "none", None, None, hs_ssid, hs_pw)
            if now - lost_since >= grace:
                if start_hotspot(hs_ssid, hs_pw):
                    hotspot_since = last_retry = time.monotonic()
                lost_since = None

        time.sleep(POLL)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
