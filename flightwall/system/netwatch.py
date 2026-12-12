"""Network watchdog: WiFi client mode with a setup-hotspot fallback.

Runs as root (systemd unit flightwall-netwatch). The Pi has ONE radio: while the
setup hotspot runs, NetworkManager cannot scan, and joining a network tears the
hotspot down. So this process owns every mode switch; the web UI only drops
request files into the run dir.

State machine
  boot ──► wait up to BOOT_GRACE s for NetworkManager to bring up a saved WiFi
             │ connected ─► CLIENT
             │ timeout   ─► scan, save scan.json, start HOTSPOT
  CLIENT   ── link lost for > LOST_GRACE s ─► scan, HOTSPOT
  HOTSPOT  ── every RETRY_EVERY s, unless the setup page was used in the last
              ACTIVITY_GRACE s (and at the latest every FORCE_RETRY s): stop the
              hotspot, rescan, try the saved networks for TRY_FOR s ─► CLIENT or HOTSPOT
              (covers "router boots slower than the Pi after a power cut")
  any      ── wifi_join.json request from the web UI ─► join; on failure delete
              the new profile and restore the hotspot at once, report the error.

Files in the run dir (tmpfs):
  network.json   (written) {"mode": "client"|"hotspot"|"connecting"|"none", "ssid",
                  "ip", "hotspot_ssid", "hotspot_password", "ts",
                  "join": {"ssid","state": "connecting"|"ok"|"failed","error","ts"} | null}
  scan.json      (written) {"ts", "networks": [{"ssid","signal","security"}]}
  wifi_join.json (read+deleted) {"ssid","password","hidden","ts"}
  web_activity   (read mtime) touched by the web app on requests

Captive portal: deploy/nm-captive.conf makes NetworkManager's shared-mode dnsmasq
answer every DNS name with the Pi's address; the web app redirects OS probes.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import time

from .. import config as cfgmod
from .. import ipc, paths
from ..safeio import read_regular

log = logging.getLogger("flightwall.netwatch")

HOTSPOT_CON = "FlightWall-Setup"
IFACE = "wlan0"
HOTSPOT_IP = "10.42.0.1"
BOOT_GRACE = 60
LOST_GRACE = 90
RETRY_EVERY = 300
FORCE_RETRY = 900
ACTIVITY_GRACE = 120
TRY_FOR = 45
JOIN_TIMEOUT = 45
POLL = 3

_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alikes (l/1, o/0)


# ------------------------------------------------------------------ nmcli helpers

_SECRET_ARGS = {"wifi-sec.psk", "802-11-wireless-security.psk", "password"}


def _redact(args) -> list[str]:
    """nmcli arguments for logs: the value after a password key is hidden."""
    out, hide = [], False
    for a in args:
        out.append("***" if hide else a)
        hide = a in _SECRET_ARGS
    return out


def nmcli(*args: str, timeout: float = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            log.debug("nmcli %s -> %s: %s", _redact(args), p.returncode, p.stderr.strip())
        return p.returncode, (p.stdout.strip() if p.returncode == 0 else p.stderr.strip())
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("nmcli %s failed: %s", _redact(args), type(e).__name__)
        return 1, "nmcli did not finish" if isinstance(e, subprocess.TimeoutExpired) else str(e)


def split_terse(line: str) -> list[str]:
    """Split one `nmcli -t` line on unescaped ':' and unescape '\\:' and '\\\\'."""
    out, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


def hotspot_password() -> str:
    """Per-device WPA2 password, generated once (no default passwords). Kept in the
    root-only state dir; 12 characters (~59 bits) resist offline cracking of a
    captured handshake."""
    f = paths.state_dir() / "hotspot_password"
    try:
        pw = read_regular(f, 256).decode("ascii").strip()
        if len(pw) >= 12 and all(c in _ALPHABET for c in pw):
            return pw
    except (OSError, UnicodeDecodeError):
        pass
    pw = "".join(secrets.choice(_ALPHABET) for _ in range(12))
    cfgmod.atomic_write_text(f, pw + "\n")
    return pw


def active_wifi() -> tuple[str | None, str | None]:
    """(connection name, "client"|"hotspot") active on wlan0, or (None, None)."""
    rc, out = nmcli("-t", "-f", "GENERAL.CONNECTION,GENERAL.STATE", "device", "show", IFACE)
    if rc != 0:
        return None, None
    fields = {}
    for line in out.splitlines():
        k, _, v = line.partition(":")
        fields[k] = v
    con = fields.get("GENERAL.CONNECTION") or None
    state = fields.get("GENERAL.STATE", "")
    if not con or con == "--" or not state.startswith("100"):
        return None, None
    return con, ("hotspot" if con == HOTSPOT_CON else "client")


def ssid_of(con: str) -> str:
    """Real SSID of a connection profile (Imager names its profile 'preconfigured').
    Looked up by UUID so profile names that are nmcli keywords can't confuse it."""
    uuid = next((u for u, n in wifi_profiles() if n == con), None)
    return (ssid_of_uuid(uuid) if uuid else None) or con


def ip_of(iface: str = IFACE) -> str | None:
    rc, out = nmcli("-g", "IP4.ADDRESS", "device", "show", iface)
    if rc != 0 or not out:
        return None
    return out.split("|")[0].split("/")[0].strip() or None


def wifi_profiles() -> list[tuple[str, str]]:
    """(uuid, name) of all saved WiFi client profiles (not the hotspot)."""
    rc, out = nmcli("-t", "-f", "UUID,NAME,TYPE", "connection", "show")
    if rc != 0:
        return []
    res = []
    for line in out.splitlines():
        parts = split_terse(line)
        if len(parts) == 3 and parts[2] == "802-11-wireless" and parts[1] != HOTSPOT_CON:
            res.append((parts[0], parts[1]))
    return res


def ssid_of_uuid(uuid: str) -> str | None:
    rc, out = nmcli("-g", "802-11-wireless.ssid", "connection", "show", "uuid", uuid)
    return out.strip() if rc == 0 and out.strip() else None


def saved_wifi() -> list[str]:
    rc, out = nmcli("-t", "-f", "NAME,TYPE", "connection", "show")
    if rc != 0:
        return []
    names = []
    for line in out.splitlines():
        parts = split_terse(line)
        if len(parts) == 2 and parts[1] == "802-11-wireless" and parts[0] != HOTSPOT_CON:
            names.append(parts[0])
    return names


def scan() -> list[dict]:
    """Rescan (only possible while NOT in AP mode) and return visible networks."""
    rc, out = nmcli("-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                    "ifname", IFACE, "--rescan", "yes", timeout=30)
    if rc != 0:
        return []
    best: dict[str, dict] = {}
    for line in out.splitlines():
        parts = split_terse(line)
        if len(parts) != 3 or not parts[0]:
            continue
        ssid, sig, sec = parts
        sig_i = int(sig) if sig.isdigit() else 0
        if ssid not in best or sig_i > best[ssid]["signal"]:
            best[ssid] = {"ssid": ssid, "signal": sig_i, "security": sec or "open"}
    return sorted(best.values(), key=lambda n: -n["signal"])


def save_scan(networks: list[dict]) -> None:
    if networks:  # keep the previous list rather than overwrite it with nothing
        _write("scan.json", {"ts": time.time(), "networks": networks})


# ------------------------------------------------------------------ hotspot

def start_hotspot(ssid: str, password: str) -> bool:
    log.info("starting setup hotspot %r", ssid)
    nmcli("connection", "delete", HOTSPOT_CON)  # recreate so SSID/password changes apply
    rc, err = nmcli(
        "connection", "add", "type", "wifi", "ifname", IFACE, "con-name", HOTSPOT_CON,
        "autoconnect", "no", "ssid", ssid,
        "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg", "802-11-wireless.channel", "6",
        "ipv4.method", "shared", "ipv4.addresses", f"{HOTSPOT_IP}/24", "ipv6.method", "disabled",
        # WPA2-only (like `nmcli device wifi hotspot`); PMF off: brcmfmac AP is flaky with it
        "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.proto", "rsn",
        "wifi-sec.pairwise", "ccmp", "wifi-sec.group", "ccmp", "wifi-sec.pmf", "disable",
        "wifi-sec.psk", password)
    if rc != 0:
        log.error("creating hotspot failed: %s", err)
        return False
    rc, err = nmcli("connection", "up", HOTSPOT_CON, timeout=40)
    if rc != 0:
        log.error("starting hotspot failed: %s", err)
    return rc == 0


def stop_hotspot() -> None:
    nmcli("connection", "down", HOTSPOT_CON)


def try_saved_networks() -> bool:
    """Let NetworkManager autoconnect to any saved network; wait up to TRY_FOR s."""
    save_scan(scan())
    nmcli("device", "connect", IFACE, timeout=TRY_FOR)
    deadline = time.monotonic() + TRY_FOR
    while time.monotonic() < deadline:
        if active_wifi()[1] == "client":
            return True
        time.sleep(POLL)
    return False


def hotspot_clients() -> int:
    try:
        p = subprocess.run(["iw", "dev", IFACE, "station", "dump"], capture_output=True, text=True, timeout=5)
        return p.stdout.count("Station ")
    except (OSError, subprocess.TimeoutExpired):
        return 0


def web_recently_used(grace: float = ACTIVITY_GRACE) -> bool:
    try:
        return time.time() - (paths.inbox_dir() / "web_activity").lstat().st_mtime < grace
    except OSError:
        return False


# ------------------------------------------------------------------ join requests

def take_join_request() -> dict | None:
    f = paths.inbox_dir() / "wifi_join.json"
    try:
        req = json.loads(read_regular(f, 16 * 1024))  # web-written: no symlinks
    except (OSError, ValueError):
        return None
    finally:
        try:
            f.unlink()
        except OSError:
            pass
    if not isinstance(req, dict):
        return None
    ssid = str(req.get("ssid", ""))
    pw = str(req.get("password", ""))
    if not (1 <= len(ssid.encode()) <= 32) or len(pw) > 63 or (pw and len(pw) < 8):
        return {"ssid": ssid, "invalid": True}
    return {"ssid": ssid, "password": pw, "hidden": bool(req.get("hidden"))}


def do_join(req: dict) -> tuple[bool, str | None]:
    """Join a network from a web request. Returns (ok, error message for the user)."""
    if req.get("invalid"):
        return False, "The network name or password is not valid (passwords have 8–63 characters)."
    ssid, pw = req["ssid"], req["password"]
    log.info("joining %r on request of the web UI", ssid)
    stop_hotspot()
    time.sleep(2)
    # Add under a temporary name and address it by UUID only: SSIDs like "id",
    # "help" or a UUID would otherwise be read as nmcli keywords. Existing profiles
    # for this SSID are kept until the new one has actually connected, so a typo
    # never destroys working credentials.
    tmp_name = f"fw-join-{secrets.token_hex(4)}"
    args = ["connection", "add", "type", "wifi", "ifname", IFACE, "con-name", tmp_name,
            "ssid", ssid, "autoconnect", "yes", "connection.autoconnect-priority", "10"]
    if req["hidden"]:
        args += ["802-11-wireless.hidden", "yes"]
    if pw:
        args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", pw]
    rc, err = nmcli(*args)
    new_uuid = next((u for u, n in wifi_profiles() if n == tmp_name), None) if rc == 0 else None
    if new_uuid:
        rc, err = nmcli("connection", "up", "uuid", new_uuid, timeout=JOIN_TIMEOUT)
    else:
        rc = rc or 1
    if rc == 0 and active_wifi()[1] == "client":
        for u, n in wifi_profiles():  # now replace older profiles of the same network
            if u != new_uuid and ssid_of_uuid(u) == ssid:
                nmcli("connection", "delete", "uuid", u)
        nmcli("connection", "modify", "uuid", new_uuid, "connection.id", ssid)
        return True, None
    if new_uuid:
        nmcli("connection", "delete", "uuid", new_uuid)  # don't keep retrying a wrong password
    low = (err or "").lower()
    if "secrets" in low or "password" in low or "802-1x" in low:
        msg = f"Could not join “{ssid}”: the password seems to be wrong."
    elif "not found" in low or "no network" in low:
        msg = f"Could not find the network “{ssid}”. Is it in range? Check the spelling."
    else:
        msg = f"Could not join “{ssid}”. Please check the password and try again."
    return False, msg


# ------------------------------------------------------------------ state publishing

def _write(name: str, data: dict, mode: int = 0o644) -> None:
    ipc._atomic_bytes(paths.run_dir() / name, json.dumps(data).encode(), mode=mode)


class Publisher:
    def __init__(self, hs_pw: str):
        self.hs_pw = hs_pw
        self.join: dict | None = None

    def __call__(self, mode: str, ssid: str | None, ip: str | None, hs_ssid: str) -> None:
        _write("network.json", {"mode": mode, "ssid": ssid, "ip": ip, "hotspot_ssid": hs_ssid,
                                "hotspot_password": self.hs_pw, "ts": time.time(), "join": self.join},
               mode=0o640)  # contains the hotspot password: root + group flightwall-svc only


def read_network_state() -> dict:
    """For renderer / web: the last published state ({} if netwatch is not running)."""
    try:
        return json.loads((paths.run_dir() / "network.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------------ main loop

def run() -> None:
    pub = Publisher(hotspot_password())
    boot = time.monotonic()
    lost_since: float | None = None
    last_retry = time.monotonic()

    while True:
        hs_ssid = cfgmod.load_config().network.hotspot_ssid
        now = time.monotonic()

        req = take_join_request()
        if req:
            was_client = active_wifi()[1] == "client"
            pub.join = {"ssid": req["ssid"], "state": "connecting", "error": None, "ts": time.time()}
            pub("connecting", None, None, hs_ssid)
            ok, err = do_join(req)
            pub.join = {"ssid": req["ssid"], "state": "ok" if ok else "failed", "error": err, "ts": time.time()}
            # failed while on the home WiFi: go back to it; only fall back to the hotspot
            # if no saved network comes up
            if not ok and not (was_client and try_saved_networks()):
                save_scan(scan())
                start_hotspot(hs_ssid, pub.hs_pw)
            last_retry = time.monotonic()
            lost_since = None
            continue

        con, mode = active_wifi()
        if mode == "client":
            lost_since = None
            pub("client", ssid_of(con), ip_of(), hs_ssid)

        elif mode == "hotspot":
            pub("hotspot", hs_ssid, HOTSPOT_IP, hs_ssid)
            since = now - last_retry
            busy = web_recently_used()
            if saved_wifi() and ((since > RETRY_EVERY and not busy) or since > FORCE_RETRY):
                last_retry = now
                log.info("retrying saved networks (stations on hotspot: %d)", hotspot_clients())
                pub("connecting", None, None, hs_ssid)
                stop_hotspot()
                if not try_saved_networks():
                    start_hotspot(hs_ssid, pub.hs_pw)

        else:  # nothing active on wlan0
            lost_since = lost_since or now
            grace = BOOT_GRACE if now - boot < BOOT_GRACE + 5 else LOST_GRACE
            waited = now - lost_since
            pub("connecting" if waited < grace else "none", None, None, hs_ssid)
            if waited >= grace:
                save_scan(scan())
                start_hotspot(hs_ssid, pub.hs_pw)
                last_retry = time.monotonic()
                lost_since = None

        time.sleep(POLL)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    os.umask(0o022)
    try:
        run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
