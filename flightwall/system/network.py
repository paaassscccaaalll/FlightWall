"""WiFi and IP settings through NetworkManager's `nmcli`.

All calls use an argument list (never shell=True), a timeout, and validated
input. On a machine without nmcli (Windows/macOS dev) or with
FLIGHTWALL_NETWORK_MOCK=1, an in-memory mock answers instead so the UI can be
developed; `is_mock()` tells the UI to show a "demo data" note.

Privileges (for the installer)
------------------------------
nmcli talks to NetworkManager over D-Bus and NetworkManager authorises each
action through polkit, so nmcli is run directly as the web user, *not* via
sudo. A sudoers rule cannot express these calls safely because SSID, password
and addresses are variable arguments (sudoers wildcards would match anything).
The installer installs deploy/polkit-flightwall.rules, which grants the
`flightwall` user all org.freedesktop.NetworkManager.* actions.

Commands issued (DEV = the WiFi device, usually wlan0; UUID = a connection UUID):
    read-only (no polkit action needed except the rescan):
        nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device
        nmcli -t -f IN-USE,SSID,SIGNAL,SECURITY device wifi list --rescan auto
        nmcli -t -f NAME,UUID,TYPE,ACTIVE,DEVICE connection show
        nmcli -t -g IP4.ADDRESS,IP4.GATEWAY,IP4.DNS device show DEV
        nmcli -t -g ipv4.method connection show UUID
    changing (polkit: network-control, settings.modify.system, wifi.scan):
        nmcli connection delete uuid UUID
        nmcli connection modify uuid UUID ipv4.method manual ipv4.addresses CIDR
              ipv4.gateway GW ipv4.dns "DNS1 DNS2"
        nmcli connection modify uuid UUID ipv4.method auto ipv4.addresses "" ipv4.gateway "" ipv4.dns ""
        nmcli --wait 30 connection up uuid UUID

Joining a network is NOT done here: the Pi has one radio, and while the setup
hotspot runs NetworkManager cannot scan and a join would kill the hotspot before
the phone sees the HTTP answer. So the web writes <run_dir>/wifi_join.json
({ssid, password, hidden, ts}, mode 0640) and netwatch (root) performs the switch,
deletes the file and publishes the result in network.json["join"]
({ssid, state: connecting|ok|failed, error, ts}). In hotspot mode scan results come
from netwatch's <run_dir>/scan.json; forget and static IP are refused (client mode only).
"""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import subprocess
import sys
import threading
import json
import time
from typing import Any

from .. import ipc, paths
from . import netwatch

NMCLI = "nmcli"
JOIN_FILE = "wifi_join.json"   # web -> netwatch join request (run dir)
SCAN_FILE = "scan.json"        # netwatch -> web scan list used in hotspot mode
HOTSPOT_CON = "FlightWall-Setup"  # netwatch's AP profile; managed there, hidden from the UI
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


class NetworkError(Exception):
    """Raised with a short, user-presentable message."""


# ------------------------------------------------------------------ helpers

def is_mock() -> bool:
    if os.environ.get("FLIGHTWALL_NETWORK_MOCK") == "1":
        return True
    return not sys.platform.startswith("linux") or shutil.which(NMCLI) is None


def split_terse(line: str) -> list[str]:
    """Split one line of `nmcli -t` output (':' separated, '\\:' and '\\\\' escaped)."""
    out, cur, i = [], [], 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur.append(line[i + 1])
            i += 2
            continue
        if c == ":":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur))
    return out


def _nmcli(args: list[str], timeout: float = 15.0) -> str:
    try:
        p = subprocess.run([NMCLI, *args], capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise NetworkError("The network change took too long. Please try again.") from e
    except OSError as e:
        raise NetworkError("NetworkManager is not available.") from e
    if p.returncode != 0:
        msg = (p.stderr or p.stdout or "").strip().splitlines()
        raise NetworkError(_friendly(msg[-1] if msg else f"nmcli failed ({p.returncode})"))
    return p.stdout


def _friendly(msg: str) -> str:
    low = msg.lower()
    if "secrets were required" in low or "802-1x" in low or "psk" in low:
        return "Wrong WiFi password (or the network refused the connection)."
    if "no network with ssid" in low:
        return "That network was not found. Move closer or check the name."
    if "not authorized" in low:
        return "The device is not allowed to change network settings (installer issue)."
    return msg.removeprefix("Error: ")


def validate_ssid(ssid: Any) -> str:
    if not isinstance(ssid, str):
        raise NetworkError("Network name missing.")
    if not 1 <= len(ssid.encode("utf-8")) <= 32:
        raise NetworkError("Network name must be 1 to 32 characters.")
    if any(ord(c) < 32 or ord(c) == 127 for c in ssid):
        raise NetworkError("Network name contains invalid characters.")
    return ssid


def validate_password(pw: Any) -> str:
    if pw in (None, ""):
        return ""
    if not isinstance(pw, str):
        raise NetworkError("Invalid password.")
    if _HEX64.match(pw):
        return pw
    if not 8 <= len(pw) <= 63:
        raise NetworkError("WiFi passwords are 8 to 63 characters long.")
    if any(not 32 <= ord(c) <= 126 for c in pw):
        raise NetworkError("The password contains characters WiFi does not allow.")
    return pw


def validate_static(address: Any, gateway: Any, dns: Any) -> tuple[str, str, list[str]]:
    """address 'a.b.c.d/nn' (or without /nn -> /24), gateway in the same subnet, dns list."""
    try:
        iface = ipaddress.IPv4Interface(str(address).strip() if "/" in str(address) else f"{str(address).strip()}/24")
    except ValueError as e:
        raise NetworkError("The address must look like 192.168.1.50/24.") from e
    net = iface.network
    if iface.ip in (net.network_address, net.broadcast_address) or net.prefixlen > 30:
        raise NetworkError("That address cannot be used in this network.")
    try:
        gw = ipaddress.IPv4Address(str(gateway).strip())
    except ValueError as e:
        raise NetworkError("The router address must look like 192.168.1.1.") from e
    if gw not in net or gw == iface.ip:
        raise NetworkError("The router address must be in the same network as the device address.")
    servers: list[str] = []
    for s in re.split(r"[,\s;]+", str(dns or "").strip()):
        if not s:
            continue
        try:
            servers.append(str(ipaddress.IPv4Address(s)))
        except ValueError as e:
            raise NetworkError(f"DNS server {s!r} is not a valid address.") from e
    if not servers:
        servers = [str(gw)]
    return iface.with_prefixlen, str(gw), servers[:3]


def _run_later(fn, delay: float = 1.5) -> None:
    """Apply a change after the HTTP response went out (it may cut our own connection)."""

    def job():
        time.sleep(delay)
        try:
            fn()
        except Exception:  # noqa: BLE001 - logged by caller's thread only
            pass

    threading.Thread(target=job, daemon=True).start()


# ------------------------------------------------------------------ mock

class _Mock:
    def __init__(self):
        self.networks = [
            {"ssid": "MockHome", "signal": 78, "security": "WPA2", "in_use": True},
            {"ssid": "Neighbour 5G", "signal": 52, "security": "WPA2 WPA3", "in_use": False},
            {"ssid": "Cafe Free WiFi", "signal": 31, "security": "", "in_use": False},
            {"ssid": "FRITZ!Box 7590 XY", "signal": 18, "security": "WPA2", "in_use": False},
        ]
        self.saved = [
            {"name": "MockHome", "uuid": "11111111-2222-3333-4444-555555555555", "active": True},
            {"name": "Old Office", "uuid": "66666666-7777-8888-9999-000000000000", "active": False},
        ]
        self.static: dict[str, Any] | None = None
        self.simulate_join = True  # dev: pretend netwatch joined at once

    def join(self, ssid: str) -> None:
        for s in self.saved:
            s["active"] = False
        existing = next((s for s in self.saved if s["name"] == ssid), None)
        if existing:
            existing["active"] = True
        else:
            self.saved.append({"name": ssid, "uuid": "aaaaaaaa-bbbb-cccc-dddd-%012d" % len(self.saved),
                               "active": True})
        for n in self.networks:
            n["in_use"] = n["ssid"] == ssid

    def current(self):
        active = next((s for s in self.saved if s["active"]), None)
        st = self.static
        return {
            "device": "wlan0",
            "connected": active is not None,
            "ssid": active["name"] if active else None,
            "uuid": active["uuid"] if active else None,
            "signal": 78,
            "addresses": [st["address"]] if st else ["192.168.1.42/24"],
            "gateway": st["gateway"] if st else "192.168.1.1",
            "dns": st["dns"] if st else ["192.168.1.1"],
            "method": "manual" if st else "auto",
        }


_mock = _Mock()


# ------------------------------------------------------------------ api

def wifi_device() -> str:
    if is_mock():
        return "wlan0"
    for line in _nmcli(["-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"]).splitlines():
        f = split_terse(line)
        if len(f) >= 2 and f[1] == "wifi":
            return f[0]
    raise NetworkError("No WiFi adapter found.")


def hotspot_mode() -> bool:
    return netwatch.read_network_state().get("mode") == "hotspot"


def _require_client_mode() -> None:
    if hotspot_mode():
        raise NetworkError("Not possible in setup mode. Join your home WiFi first.")


def scan_from_netwatch() -> list[dict[str, Any]]:
    """In hotspot mode the radio cannot scan: use the list netwatch saved before starting the AP."""
    try:
        data = json.loads((paths.run_dir() / SCAN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out: dict[str, dict[str, Any]] = {}
    for n in data.get("networks", []) if isinstance(data, dict) else []:
        if not isinstance(n, dict) or not n.get("ssid"):
            continue
        try:
            sig = int(n.get("signal") or 0)
        except (TypeError, ValueError):
            sig = 0
        e = {"ssid": str(n["ssid"]), "signal": sig, "security": str(n.get("security") or ""), "in_use": False}
        if e["ssid"] not in out or sig > out[e["ssid"]]["signal"]:
            out[e["ssid"]] = e
    return sorted(out.values(), key=lambda n: -n["signal"])


def scan() -> list[dict[str, Any]]:
    """Visible networks, strongest first, one entry per SSID."""
    if hotspot_mode():
        return scan_from_netwatch()
    if is_mock():
        return [dict(n) for n in _mock.networks]
    out = _nmcli(["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "auto"], timeout=30)
    best: dict[str, dict[str, Any]] = {}
    for line in out.splitlines():
        f = split_terse(line)
        if len(f) < 4 or not f[1]:
            continue  # hidden networks have no SSID
        try:
            sig = int(f[2])
        except ValueError:
            sig = 0
        n = {"ssid": f[1], "signal": sig, "security": f[3].strip(), "in_use": f[0].strip() == "*"}
        old = best.get(n["ssid"])
        if old is None or n["signal"] > old["signal"] or n["in_use"]:
            n["in_use"] = n["in_use"] or bool(old and old["in_use"])
            best[n["ssid"]] = n
    return sorted(best.values(), key=lambda n: (not n["in_use"], -n["signal"]))


def saved() -> list[dict[str, Any]]:
    if is_mock():
        return [dict(s) for s in _mock.saved]
    out = _nmcli(["-t", "-f", "NAME,UUID,TYPE,ACTIVE,DEVICE", "connection", "show"])
    res = []
    for line in out.splitlines():
        f = split_terse(line)
        if len(f) >= 4 and f[2] in ("802-11-wireless", "wifi") and f[0] != HOTSPOT_CON:
            res.append({"name": f[0], "uuid": f[1], "active": f[3] == "yes"})
    return res


def current() -> dict[str, Any]:
    if is_mock():
        return _mock.current()
    dev = wifi_device()
    info: dict[str, Any] = {"device": dev, "connected": False, "ssid": None, "uuid": None, "signal": None,
                            "addresses": [], "gateway": None, "dns": [], "method": None}
    active = next((s for s in saved() if s["active"]), None)
    if active:
        info.update(connected=True, ssid=active["name"], uuid=active["uuid"])
        m = _nmcli(["-t", "-g", "ipv4.method", "connection", "show", "uuid", active["uuid"]]).strip()
        info["method"] = m or None
    for line in _nmcli(["-t", "-f", "IP4.ADDRESS,IP4.GATEWAY,IP4.DNS", "device", "show", dev]).splitlines():
        key, _, val = line.partition(":")
        val = val.strip()
        if not val:
            continue
        if key.startswith("IP4.ADDRESS"):
            info["addresses"].append(val)
        elif key == "IP4.GATEWAY":
            info["gateway"] = val
        elif key.startswith("IP4.DNS"):
            info["dns"].append(val)
    for n in scan_cached():
        if n.get("in_use"):
            info["signal"] = n["signal"]
            if not info["ssid"]:
                info["ssid"] = n["ssid"]
    return info


def scan_cached() -> list[dict[str, Any]]:
    """Cheap list without forcing a rescan (for current())."""
    try:
        out = _nmcli(["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "no"])
    except NetworkError:
        return []
    res = []
    for line in out.splitlines():
        f = split_terse(line)
        if len(f) >= 3:
            try:
                res.append({"ssid": f[1], "signal": int(f[2]), "in_use": f[0].strip() == "*"})
            except ValueError:
                pass
    return res


def connect(ssid: Any, password: Any = "", hidden: bool = False) -> dict[str, Any]:
    """Queue a join for netwatch (it owns the single radio, see module docstring).

    Writes <run_dir>/wifi_join.json = {ssid, password, hidden, ts} (mode 0640) and returns
    at once: the switch usually cuts the phone's connection, so the outcome is read later
    from netwatch's network.json["join"]."""
    ssid = validate_ssid(ssid)
    password = validate_password(password)
    req = {"ssid": ssid, "password": password, "hidden": bool(hidden), "ts": time.time()}
    f = paths.run_dir() / JOIN_FILE
    ipc._atomic_bytes(f, json.dumps(req).encode())
    try:
        os.chmod(f, 0o640)  # contains the WiFi password
    except OSError:
        pass
    if is_mock() and _mock.simulate_join:
        _mock.join(ssid)
    return {"ok": True, "queued": True, "ssid": ssid}


def forget(uuid: Any) -> None:
    _require_client_mode()
    if not isinstance(uuid, str) or not _UUID.match(uuid):
        raise NetworkError("Unknown network.")
    entry = next((s for s in saved() if s["uuid"] == uuid), None)
    if entry is None:
        raise NetworkError("Unknown network.")
    if entry["active"]:
        raise NetworkError("This is the network the display is using right now. Join another one first.")
    if is_mock():
        _mock.saved = [s for s in _mock.saved if s["uuid"] != uuid]
        return
    _nmcli(["connection", "delete", "uuid", uuid])


def _active_uuid() -> str:
    cur = current()
    if not cur.get("uuid"):
        raise NetworkError("The display is not connected to a WiFi network.")
    return cur["uuid"]


def set_static_ip(address: Any, gateway: Any, dns: Any, apply_later: bool = True) -> dict[str, Any]:
    """Validate, then (after the response went out) switch the active connection to a fixed IP."""
    _require_client_mode()
    addr, gw, servers = validate_static(address, gateway, dns)
    if is_mock():
        _mock.static = {"address": addr, "gateway": gw, "dns": servers}
        return {"address": addr, "gateway": gw, "dns": servers}
    uuid = _active_uuid()
    mod = ["connection", "modify", "uuid", uuid, "ipv4.method", "manual", "ipv4.addresses", addr,
           "ipv4.gateway", gw, "ipv4.dns", " ".join(servers)]

    def apply():
        _nmcli(mod)
        _nmcli(["--wait", "30", "connection", "up", "uuid", uuid], timeout=40)

    _run_later(apply) if apply_later else apply()
    return {"address": addr, "gateway": gw, "dns": servers}


def clear_static_ip(apply_later: bool = True) -> None:
    _require_client_mode()
    if is_mock():
        _mock.static = None
        return
    uuid = _active_uuid()

    def apply():
        _nmcli(["connection", "modify", "uuid", uuid, "ipv4.method", "auto", "ipv4.addresses", "",
                "ipv4.gateway", "", "ipv4.dns", ""])
        _nmcli(["--wait", "30", "connection", "up", "uuid", uuid], timeout=40)

    _run_later(apply) if apply_later else apply()
