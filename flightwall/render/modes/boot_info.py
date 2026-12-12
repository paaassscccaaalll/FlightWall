"""Boot / "find me" screen: hostname, IP and a QR code to the setup page.

Shown for config.display.boot_info_seconds after start, whenever the network
mode or IP changes (state from flightwall.system.netwatch, network.json) and on
the "show_ip" command. In hotspot mode it shows the setup WiFi name + password
and a WiFi-join QR code; without network it explains what happens next.
"""

from __future__ import annotations

from functools import lru_cache

from PIL import Image

from .. import draw, fonts
from .base import Screen, register

W, H = 128, 64
QR_LIGHT = (118, 118, 118)  # dim grey "white": phones scan it fine, saves power


@lru_cache(maxsize=8)
def qr_mask(data: str, min_scale: int = 1) -> Image.Image | None:
    """'L' mask, 255 = light module (incl. quiet zone), as large as fits 64 px.
    None if the code cannot be drawn at `min_scale` px per module."""
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_L
    except ImportError:
        return None
    qr = qrcode.QRCode(version=None, error_correction=ERROR_CORRECT_L, border=0)
    qr.add_data(data)
    qr.make(fit=True)
    mat = qr.get_matrix()
    n = len(mat)
    scale, quiet = 1, 2
    for sc, qz in ((2, 2), (2, 1)):
        if (n + 2 * qz) * sc <= H:
            scale, quiet = sc, qz
            break
    if scale < min_scale:
        return None
    size = n + 2 * quiet
    m = Image.new("L", (size, size), 255)
    px = m.load()
    for y, row in enumerate(mat):          # once per distinct payload (cached)
        for x, dark in enumerate(row):
            if dark:
                px[x + quiet, y + quiet] = 0
    return m.resize((size * scale, size * scale), Image.NEAREST) if scale > 1 else m


def wifi_qr(ssid: str, password: str) -> str:
    """Standard WiFi-join QR payload (Android/iOS camera)."""
    def esc(v: str) -> str:
        for ch in "\\;,:\"":
            v = v.replace(ch, "\\" + ch)
        return v
    if password:
        return f"WIFI:T:WPA;S:{esc(ssid)};P:{esc(password)};;"
    return f"WIFI:T:nopass;S:{esc(ssid)};;"


def setup_url(ip: str) -> str:
    # upper-case => QR alphanumeric mode => smallest code (URLs are case-insensitive here)
    return f"HTTP://{ip}/"


def wrap2(s: str, font, w: int) -> list[str]:
    """Split a (case-sensitive, never altered) name into at most two lines that fit w,
    preferably after '-', '_', '.' or a space; one line (it will scroll) if impossible."""
    if not s or font.width(s) <= w:
        return [s]
    best = None
    for i in range(1, len(s)):
        a, b = s[:i], s[i:]
        if font.width(a) > w:
            break
        if font.width(b) <= w:
            score = (0 if (s[i - 1] in "-_. " or s[i] in "-_. ") else 1, abs(len(a) - len(b)))
            if best is None or score < best[0]:
                best = (score, a.rstrip(" "), b.lstrip(" "))
    return [best[1], best[2]] if best else [s]


@register
class BootInfoScreen(Screen):
    id = "boot_info"
    default_duration = 30.0

    def duration(self, ctx) -> float:
        return float(ctx.config.display.boot_info_seconds)

    def content_key(self) -> str | None:
        return "boot"

    def render(self, img: Image.Image, t: float, ctx) -> None:
        pal = ctx.palette
        net = ctx.net
        title = fonts.get("6x10")
        small = fonts.get("5x7")
        tiny = fonts.get("4x6")
        hs_ssid = net.hotspot_ssid or ctx.config.network.hotspot_ssid
        large = ctx.large
        if large:
            # labels in 5x7 caps; names/addresses in 6x10 (SSID and password are
            # case-sensitive, so never upper-cased; they scroll if too long)
            if net.hotspot:
                pw = net.hotspot_password or ""
                qr = qr_mask(wifi_qr(hs_ssid, pw))
                tw = W - qr.width - 2
                ssid_lines = [(part, title, pal.secondary) for part in wrap2(hs_ssid, title, tw)]
                lines = [("JOIN WIFI:", small, pal.muted), *ssid_lines,
                         ("PASSWORD:", small, pal.muted), (pw, title, pal.primary)]
                hint = "OR SCAN CODE"
            elif net.ip:
                qr = qr_mask(setup_url(net.ip))
                lines = [("SETUP PAGE:", small, pal.muted), (f"{net.hostname}.local", title, pal.secondary),
                         (net.ip, title, pal.secondary)]
                hint = "SCAN WITH PHONE"
            else:
                qr, lines, hint = None, [], ""
            if qr is None:
                draw.text(img, W // 2, 3, "FlightWall", title, pal.primary, align="center")
                if net.mode == "connecting":
                    msg = [("Connecting to WiFi", title, pal.secondary), ("IF SLOW, SETUP WIFI:", small, pal.muted),
                           (hs_ssid, title, pal.secondary)]
                else:
                    msg = [("No WiFi connection", title, pal.alert), ("SETUP WIFI SOON:", small, pal.muted),
                           (hs_ssid, title, pal.secondary)]
                self._render_offline(img, t, ctx, msg)
                return
            self._render_qr(img, t, ctx, qr, lines, hint, small)
            return

        if net.hotspot:
            pw = net.hotspot_password or ""
            qr = qr_mask(wifi_qr(hs_ssid, pw))
            lines = [
                ("Join WiFi:", tiny, pal.muted),
                (hs_ssid, small, pal.secondary),
                ("Password:", tiny, pal.muted),
                (pw, title, pal.primary),
            ]
            hint = "or scan code"
        elif net.ip:
            qr = qr_mask(setup_url(net.ip))
            lines = [
                ("Setup page:", tiny, pal.muted),
                (f"{net.hostname}.local", tiny, pal.secondary),
                (net.ip, small, pal.secondary),
            ]
            hint = "Scan with phone"
        else:
            qr = None
            lines = []
            hint = ""

        if qr is None:
            # no network (yet): text only, centred
            draw.text(img, W // 2, 3, "FlightWall", title, pal.primary, align="center")
            if net.mode == "connecting":
                msg = [("Connecting to WiFi", small, pal.secondary),
                       ("If this takes long, a", tiny, pal.muted),
                       ("setup WiFi appears:", tiny, pal.muted),
                       (hs_ssid, small, pal.secondary)]
            else:
                msg = [("No WiFi connection", small, pal.alert),
                       ("Setup WiFi will be:", tiny, pal.muted),
                       (hs_ssid, small, pal.secondary),
                       ("starting soon", tiny, pal.muted)]
            self._render_offline(img, t, ctx, msg)
            return

        if net.hotspot:
            lines[1] = (hs_ssid, next((f for f in (small, tiny) if f.width(hs_ssid) <= W - qr.width - 2), tiny),
                        pal.secondary)
        self._render_qr(img, t, ctx, qr, lines, hint, tiny)

    def _render_offline(self, img, t, ctx, msg) -> None:
        pal = ctx.palette
        y = 17
        for s_, f, c in msg:
            if f.width(s_) <= W - 4:
                draw.text(img, W // 2, y, s_, f, c, align="center")
            else:
                draw.Marquee(f, W - 4, speed=14, pause=2.0).draw(img, 2, y, s_, c, t)
            y += f.height + 3
        k = int(t * 3) % 4   # "working" dots
        for i in range(3):
            c = pal.primary if i < k else pal.dim
            img.paste(c, (W // 2 - 5 + i * 4, 59, W // 2 - 3 + i * 4, 61))

    def _render_qr(self, img, t, ctx, qr, lines, hint, hint_font) -> None:
        pal = ctx.palette
        net = ctx.net
        title = fonts.get("6x10")
        if net.hotspot:
            # QR flush right, text from x=1 (64 px)
            qx, tx = W - qr.width, 1
            tw = qx - 2
            y = 4
        else:
            qx, tx = W - qr.width - 2, 2
            tw = qx - 4
            draw.text(img, tx, 3, draw.fit("FlightWall", title, tw), title, pal.primary)
            y = 17
        qy = (H - qr.height) // 2
        img.paste(QR_LIGHT, (qx, qy), qr)
        compact = len(lines) > 4          # wrapped SSID: tighter spacing to keep it all
        if compact:
            y = 1
        prev_c = None
        for s_, f, c in lines:
            if compact and c == prev_c and f.height > 7:
                y -= 2                        # second half of a wrapped name: no gap
            if s_:
                draw.Marquee(f, tw, speed=14, pause=2.0).draw(img, tx, y, s_, c, t)
            y += f.height + (2 if compact else (3 if f.height > 6 else 2))
            prev_c = c
        if hint and hint_font.width(hint) > tw and hint == "SCAN WITH PHONE":
            hint = "SCAN CODE"
        draw.text(img, tx, H - 1 - hint_font.height, draw.fit(hint, hint_font, tw), hint_font, pal.muted)
