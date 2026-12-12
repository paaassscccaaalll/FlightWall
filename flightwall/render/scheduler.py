"""Decides which screen is on the panel: overlays, alerts, rotation, idle; night mode."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from ..config import BRIGHTNESS_HARD_MAX, Config
from . import flightinfo as fi
from .modes.alerts import rare_kind
from .modes.base import Screen

log = logging.getLogger(__name__)

EMERGENCY_REPEAT_S = 120.0   # re-alert an ongoing emergency every 2 min
RARE_REPEAT_S = 30 * 60.0    # one rare-aircraft animation per aircraft per 30 min
RARE_MIN_GAP_S = 90.0        # and at most one rare animation every 90 s overall


# ------------------------------------------------------------------ night mode

def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def in_window(now: datetime, start: str, end: str) -> bool:
    """True if now's time of day lies in [start, end); handles windows over midnight.
    start == end means 'never'."""
    s, e = _minutes(start), _minutes(end)
    n = now.hour * 60 + now.minute
    if s == e:
        return False
    if s < e:
        return s <= n < e
    return n >= s or n < e


def is_night(cfg: Config, now: datetime) -> bool:
    nm = cfg.display.night
    return bool(nm.enabled and in_window(now, nm.start, nm.end))


def effective_brightness(cfg: Config, now: datetime, clock_ok: bool = True) -> int:
    """Brightness to apply right now (0 = panel off), always <= BRIGHTNESS_HARD_MAX.

    With an untrusted clock (no NTP sync yet) the panel is never switched off:
    a dark panel after a power cut would look broken. Night mode only dims then."""
    b = cfg.display.brightness
    if is_night(cfg, now):
        nm = cfg.display.night
        if nm.action == "off" and clock_ok:
            return 0
        b = min(b, nm.brightness)
    return max(0, min(BRIGHTNESS_HARD_MAX, int(b)))


# ------------------------------------------------------------------ scheduler

@dataclass
class Overlay:
    id: str
    start: float
    until: float
    hex: str | None = None
    focus_after: bool = False


@dataclass
class Selection:
    screen: Screen
    t: float          # seconds since this screen became active
    entered: bool     # True on the first frame of a new screen activation
    overlay: bool


class Scheduler:
    def __init__(self, screens: dict[str, Screen]):
        self.screens = screens
        self.overlay: Overlay | None = None
        self._alerted: dict[tuple[str, str], float] = {}
        self._cur: str | None = None
        self._since = 0.0
        self._alert_flight = None
        self._last_rare = -1e9

    # external triggers ------------------------------------------------
    def show(self, screen_id: str, seconds: float, now: float) -> None:
        if screen_id not in self.screens or seconds <= 0:
            return
        self.overlay = Overlay(screen_id, now, now + seconds)

    def cancel_overlay(self, screen_id: str | None = None) -> None:
        if self.overlay and (screen_id is None or self.overlay.id == screen_id):
            self.overlay = None

    # selection -----------------------------------------------------------
    def _check_alerts(self, ctx, now: float) -> None:
        w = ctx.config.widgets
        if len(self._alerted) > 500:  # forget old ones, hard bound
            keep = sorted(((v, k) for k, v in self._alerted.items() if now - v < RARE_REPEAT_S), reverse=True)
            self._alerted = {k: v for v, k in keep[:250]}
        if self.overlay and self.overlay.id in ("boot_info", "test_pattern", "emergency"):
            return
        if w.emergency_alert and "emergency" in self.screens:
            for f in ctx.flights:
                if fi.is_emergency(f):
                    k = ("emergency", f.aircraft.hex)
                    if now - self._alerted.get(k, -1e9) >= EMERGENCY_REPEAT_S:
                        self._alerted[k] = now
                        d = self.screens["emergency"].duration(ctx)
                        self.overlay = Overlay("emergency", now, now + d, f.aircraft.hex, focus_after=True)
                        return
        if self.overlay:
            return
        if w.rare_alert and "rare_alert" in self.screens and now - self._last_rare >= RARE_MIN_GAP_S:
            for f in ctx.flights:
                if rare_kind(f, w):
                    k = ("rare", f.aircraft.hex)
                    if now - self._alerted.get(k, -1e9) >= RARE_REPEAT_S:
                        self._alerted[k] = now
                        self._last_rare = now
                        d = self.screens["rare_alert"].duration(ctx)
                        self.overlay = Overlay("rare_alert", now, now + d, f.aircraft.hex, focus_after=True)
                        return

    def rotation(self, ctx) -> list[str]:
        cfg = ctx.config
        modes = [m for m in cfg.display.modes if m in self.screens and self.screens[m].enabled(ctx)]
        if not ctx.flights:
            empty_ok = [m for m in modes if self.screens[m].can_show_empty and self.screens[m].wants_display(ctx)]
            if empty_ok:
                return empty_ok
            out = ["idle"]
            if "stats" in modes and self.screens["stats"].wants_display(ctx):
                out.append("stats")
            return out
        out = [m for m in modes if self.screens[m].wants_display(ctx)]
        return out or ["idle"]

    def select(self, ctx, now: float) -> Selection:
        self._check_alerts(ctx, now)
        ov = self.overlay
        if ov is not None and now >= ov.until:
            if ov.focus_after and ov.hex:
                ctx.focus_hex = ov.hex
                self._cur = None  # restart rotation with overhead showing that flight
            self.overlay = ov = None
        if ov is not None:
            if ov.hex:
                f = next((x for x in ctx.flights if x.aircraft.hex == ov.hex), None)
                if f is not None:
                    self._alert_flight = f
                ctx.alert_flight = self._alert_flight
            scr = self.screens[ov.id]
            entered = self._cur != f"overlay:{ov.id}"
            self._cur = f"overlay:{ov.id}"
            if entered:
                scr.on_enter(ctx)
            return Selection(scr, now - ov.start, entered, True)

        rot = self.rotation(ctx)
        if ctx.focus_hex and "overhead" in rot:
            cur = "overhead" if self._cur != "overhead" else self._cur
        else:
            cur = self._cur
        entered = False
        if cur not in rot:
            # resume at the mode after the previous one, else from the start
            nxt = rot[0]
            if self._cur and self._cur in self.screens and self._cur in ctx.config.display.modes:
                order = ctx.config.display.modes
                after = order[order.index(self._cur) + 1:] + order
                nxt = next((m for m in after if m in rot), rot[0])
            if ctx.focus_hex and "overhead" in rot:
                nxt = "overhead"
            cur, entered = nxt, True
        elif cur != self._cur:
            entered = True
        else:
            scr = self.screens[cur]
            if now - self._since >= scr.duration(ctx) and len(rot) > 1:
                cur = rot[(rot.index(cur) + 1) % len(rot)]
                entered = True
        if entered:
            self._cur, self._since = cur, now
            self.screens[cur].on_enter(ctx)
        return Selection(self.screens[cur], now - self._since, entered, False)

    @property
    def current_id(self) -> str | None:
        if self._cur and self._cur.startswith("overlay:"):
            return self._cur.split(":", 1)[1]
        return self._cur
