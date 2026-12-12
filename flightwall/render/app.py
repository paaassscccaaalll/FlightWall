"""flightwall-renderer: owns the LED matrix (or emulator) and runs the frame loop.

    python -m flightwall.render.app --emulator --fake-data      # laptop
    flightwall-renderer                                          # Pi (systemd)

Loop (steady config.matrix.fps on monotonic time):
  * every 0.5 s: ConfigWatcher.poll() -> apply live (brightness, theme, modes,
    tracker settings; matrix options re-init the matrix)
  * every frame: web commands (show_ip, test_pattern, reload, restart)
  * every ~2 s: status.json; every 5 s: network state (IP/QR screen on change)
  * render exceptions are logged and replaced by a fallback frame; never dies.
SIGTERM/SIGINT blank the panel and exit cleanly.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path

from PIL import Image

from .. import __version__, ipc
from ..config import BRIGHTNESS_HARD_MAX, Config, ConfigWatcher
from . import draw, fonts
from . import sysd
from .backends import Backend, RestartRequired, create_backend
from .context import Palette, RenderContext, WeatherCache, net_info
from .modes import create_all
from .scheduler import Scheduler, effective_brightness, is_night

log = logging.getLogger("flightwall.renderer")

EXIT_RESTART = 3          # non-zero so systemd (Restart=always) restarts us
TRANSITION_S = 0.45
STATUS_EVERY = 2.0
CONFIG_EVERY = 0.5
NET_EVERY = 5.0
FARES_MAX = 8             # routed flights per refresh we ask the fare cache about
LOGOS_MAX = 24            # flights per refresh we look up logos for (nearest first)
LOGO_SIZE = 16
DATA_EVERY = 0.5          # tracker snapshot refresh, done in a background thread


def _search_url(origin: str, dest: str) -> str | None:
    try:
        from ..data.fares import search_url
        return search_url(origin, dest)
    except Exception:
        return None


def make_tracker(cfg: Config, fake: bool):
    """Real or fixture tracker; a built-in sample stand-in if the data layer fails to import."""
    try:
        if fake:
            from ..data.fixture import FixtureTracker
            return FixtureTracker(cfg)
        from ..data.tracker import Tracker
        return Tracker(cfg)
    except Exception as e:  # pragma: no cover - only while the data layer is missing/broken
        log.error("data layer unavailable (%s); using built-in sample flights", e)
        from .samples import SampleTracker
        return SampleTracker(cfg)


def _flight_summary(f) -> dict:
    from . import flightinfo as fi
    r = f.route
    ac = f.aircraft
    return {
        "hex": ac.hex, "callsign": ac.callsign, "flight": fi.flight_number(f) or None,
        "airline": (r.airline.name if r and r.airline else None),
        "origin": fi.airport_code(r.origin if r else None) or None,
        "destination": fi.airport_code(r.destination if r else None) or None,
        "type": f.type_code, "registration": f.registration, "alt_ft": ac.alt_ft,
        "speed_kt": ac.ground_speed_kt, "distance_km": round(f.distance_km, 2),
        "bearing_deg": round(f.bearing_deg, 1), "track_deg": ac.track_deg, "squawk": ac.squawk,
        "tags": list(f.tags or []),
    }


class Renderer:
    def __init__(self, config_path: Path | None = None, emulator: bool = False, fake_data: bool = False,
                 preview: bool = True):
        self.watcher = ConfigWatcher(config_path)
        self.cfg: Config = self.watcher.config
        self.fake = fake_data
        self.started_at = time.time()
        self.stop_requested = False
        self.exit_code = 0
        self.errors: deque[dict] = deque(maxlen=20)
        self.screens = create_all()
        self.scheduler = Scheduler(self.screens)
        self.weather = WeatherCache()
        self.tracker = make_tracker(self.cfg, fake_data)
        self.clock = sysd.ClockCheck()
        self.brightness = effective_brightness(self.cfg, datetime.now(), self.clock.ok())
        self.backend: Backend = create_backend(self.cfg.matrix, "emulator" if emulator else None, preview,
                                               max(1, self.brightness))
        self.backend.set_brightness(self.brightness)
        self.palette = Palette.from_config(self.cfg)
        self.net = net_info()
        self._net_key = self.net.key()
        # transition state
        self._last_frame = Image.new("RGB", self.backend.size)
        self._last_key: tuple | None = None
        self._trans_from: Image.Image | None = None
        self._trans_start = 0.0
        self._trans_kind = "fade"
        self._fps_frames = 0
        self._fps_t0 = time.monotonic()
        self.fps = 0.0
        self.mode = "boot_info"
        self._render_failures = 0
        self._data: tuple[list, dict, bool] = ([], {}, False)
        self._fares: dict = {}
        self._current: tuple = ("boot_info", None)   # (screen id, flight shown) of the last frame
        self._logos: dict = {}
        self._logo_prep: dict[int, tuple] = {}   # id(source image) -> (source, draw.Logo | None)
        self._data_at = -1e9
        self._pump: threading.Thread | None = None
        self._pump_stop = threading.Event()
        now = time.monotonic()
        self._next_cfg = self._next_status = self._next_watchdog = now
        self._next_net = now + NET_EVERY
        self._watchdog_every = sysd.watchdog_interval()

    # ---------------------------------------------------------------- helpers
    def _error(self, msg: str) -> None:
        log.error(msg)
        self.errors.append({"ts": time.time(), "msg": msg})

    def apply_config(self, cfg: Config) -> None:
        old = self.cfg
        self.cfg = cfg
        self.palette = Palette.from_config(cfg)
        try:
            self.tracker.update_config(cfg)
        except Exception as e:
            self._error(f"tracker.update_config failed: {e}")
        if cfg.matrix != old.matrix:
            try:
                self.backend.reconfigure(cfg.matrix)
            except RestartRequired as e:
                log.info("%s: exiting so systemd restarts the renderer with the new options", e)
                self.request_stop(EXIT_RESTART)
            except Exception as e:
                self._error(f"matrix reconfigure failed: {e} - restarting")
                self.request_stop(EXIT_RESTART)
        log.info("config applied")

    def request_stop(self, code: int = 0) -> None:
        self.stop_requested = True
        self.exit_code = code

    def handle_command(self, c, now: float) -> None:
        """Execute one web command. Malformed input is logged and ignored; never raises."""
        try:
            self._handle_command(c, now)
        except Exception as e:
            self._error(f"command {c!r:.120} failed: {e}")

    def _handle_command(self, c, now: float) -> None:
        if not isinstance(c, dict):
            log.warning("ignoring malformed command %r", c)
            return
        cmd = c.get("cmd")
        args = c.get("args")
        if not isinstance(cmd, str):
            log.warning("ignoring command without name: %r", c)
            return
        if not isinstance(args, dict):
            args = {}
        log.info("command: %s %s", cmd, args)
        if cmd == "show_ip":
            self.net = net_info()
            self.scheduler.show("boot_info", max(10, self.cfg.display.boot_info_seconds or 30), now)
        elif cmd == "test_pattern":
            try:
                secs = float(args.get("seconds", 30))
                if secs != secs:  # NaN
                    secs = 30.0
            except (TypeError, ValueError, OverflowError):
                secs = 30.0
            self.scheduler.show("test_pattern", max(1.0, min(600.0, secs)), now)
        elif cmd == "reload":
            self.watcher = ConfigWatcher(self.watcher.path)
            self.apply_config(self.watcher.config)
        elif cmd == "restart":
            self.request_stop(EXIT_RESTART)
        else:
            log.warning("unknown command %r", cmd)

    def start_data_pump(self) -> None:
        """Refresh tracker snapshots off the frame loop, so a slow/locked data layer
        can never stall rendering (the loop only reads the last tuple)."""
        if self._pump is not None:
            return

        def pump():
            while not self._pump_stop.is_set():
                self._data = self._fetch_data()
                self._data_at = time.monotonic()
                self._pump_stop.wait(DATA_EVERY)

        self._pump = threading.Thread(target=pump, name="data-pump", daemon=True)
        self._pump.start()

    def _context(self, now: float) -> RenderContext:
        if self._pump is None and now - self._data_at >= DATA_EVERY:
            # no pump (tests / snapshots): fetch synchronously, throttled
            self._data, self._data_at = self._fetch_data(), now
        flights, stats, online = self._data
        wall = datetime.now()
        clock_ok = self.clock.ok()
        return RenderContext(config=self.cfg, palette=self.palette, flights=flights, online=online, stats=stats,
                             now=wall, mono=now, net=self.net, weather=self.weather,
                             night=clock_ok and is_night(self.cfg, wall), clock_ok=clock_ok, fares=self._fares,
                             logos=self._logos if self.cfg.widgets.airline_logos else {})

    def _fetch_data(self) -> tuple[list, dict, bool]:
        flights, stats, online = [], {}, False
        try:  # local air pressure for the altitude correction (cached, never blocks)
            w = self.weather.get(self.cfg.location.lat, self.cfg.location.lon) if self.weather else None
            q = w.get("pressure_hpa") if isinstance(w, dict) else getattr(w, "pressure_hpa", None)
            self.tracker.qnh_hpa = q
        except Exception:
            pass
        try:
            flights = list(self.tracker.flights())
        except Exception as e:
            self._error(f"tracker.flights failed: {e}")
        try:
            online = bool(self.tracker.online)
        except Exception:
            online = False
        try:
            stats = self.tracker.stats() or {}
        except Exception:
            stats = {}
        self._fares = fares = self._fetch_fares(flights)
        self._logos = self._fetch_logos(flights, fares)
        return flights, stats, online

    def _prepared_logo(self, im):
        """Prepare (convert/resize/mask) a tracker logo once per source image."""
        if im is None:
            return None
        hit = self._logo_prep.get(id(im))
        if hit is not None and hit[0] is im:
            return hit[1]
        if len(self._logo_prep) > 128:
            self._logo_prep.clear()
        lg = draw.prepare_logo(im, LOGO_SIZE)
        self._logo_prep[id(im)] = (im, lg)   # keeps `im` alive, so its id stays unique
        return lg

    def _fetch_logos(self, flights: list, fares: dict) -> dict:
        """{hex: Logo, "@IATA": Logo} for flights in range and fare airlines (non-blocking calls)."""
        if not getattr(self.cfg.widgets, "airline_logos", True):
            return {}
        logo_for = getattr(self.tracker, "logo_for", None)
        airline_logo = getattr(self.tracker, "airline_logo", None)
        out: dict = {}
        if logo_for is not None:
            # nearest flights, plus far ones the alert screens may show
            wanted = flights[:LOGOS_MAX] + [f for f in flights[LOGOS_MAX:] if f.tags or f.aircraft.is_military]
            for f in wanted[:LOGOS_MAX * 2]:
                try:
                    lg = self._prepared_logo(logo_for(f, LOGO_SIZE))
                except Exception as e:
                    log.debug("logo_for failed: %s", e)
                    continue
                if lg is not None:
                    out[f.aircraft.hex] = lg
        if airline_logo is not None:
            for fare, _url in fares.values():
                code = (getattr(fare, "airline", None) or "").strip().upper() if fare is not None else ""
                if not code or "@" + code in out:
                    continue
                try:
                    lg = self._prepared_logo(airline_logo(code, LOGO_SIZE))
                except Exception as e:
                    log.debug("airline_logo failed: %s", e)
                    continue
                if lg is not None:
                    out["@" + code] = lg
        return out

    def _fetch_fares(self, flights: list) -> dict:
        """{hex: (Fare | None, url | None)} for the nearest routed flights (cheap, cached calls)."""
        if not self.cfg.widgets.fare_finder:
            return {}
        out: dict = {}
        fare_for = getattr(self.tracker, "fare_for", None)
        url_for = getattr(self.tracker, "fare_search_url", None)
        for f in flights:
            if len(out) >= FARES_MAX:
                break
            r = f.route
            if not (r and r.origin and r.destination and r.origin.iata and r.destination.iata):
                continue
            fare = url = None
            try:
                fare = fare_for(f) if fare_for else None
            except Exception as e:
                log.debug("fare_for failed: %s", e)
            try:
                url = url_for(f) if url_for else _search_url(r.origin.iata, r.destination.iata)
            except Exception as e:
                log.debug("fare_search_url failed: %s", e)
            if fare is not None or url:
                out[f.aircraft.hex] = (fare, url)
        return out

    def _observe(self, ctx) -> None:
        """Let screens that keep history (radar trails) see every data update,
        also while another screen is shown. Cheap: they cache per data update."""
        for scr in self.screens.values():
            obs = getattr(scr, "observe", None)
            if obs is None or scr.id not in ctx.config.display.modes:
                continue
            try:
                obs(ctx)
            except Exception as e:
                log.debug("%s.observe failed: %s", scr.id, e)

    def render_frame(self, now: float) -> Image.Image:
        """Build the next frame (incl. transitions). Never raises."""
        size = self.backend.size
        if self._last_frame.size != size:  # matrix geometry changed: drop transition state
            self._last_frame, self._trans_from, self._last_key = Image.new("RGB", size), None, None
        try:
            ctx = self._context(now)
            sel = self.scheduler.select(ctx, now)
            self._observe(ctx)
            scr = sel.screen
            scr.update(ctx, sel.t)
            self.mode = scr.id
            try:
                shown = scr.shown_flight(ctx)
            except Exception:
                shown = None
            self._current = (scr.id, shown)
            img = Image.new("RGB", size)
            scr.render(img, sel.t, ctx)
            key = (scr.id, scr.content_key())
            if self._last_key is not None and key != self._last_key:
                same_screen = key[0] == self._last_key[0]
                if sel.overlay or self._last_key[0] in ("boot_info", "test_pattern", "emergency", "rare_alert"):
                    kind = "fade_black"
                elif same_screen:
                    kind = "slide_up"
                elif "idle" in (key[0], self._last_key[0]):
                    kind = "fade"
                else:
                    kind = "slide_left"
                self._trans_from, self._trans_start, self._trans_kind = self._last_frame, now, kind
            self._last_key = key
            out = img
            if self._trans_from is not None:
                p = (now - self._trans_start) / TRANSITION_S
                if p >= 1.0:
                    self._trans_from = None
                else:
                    out = draw.transition(self._trans_from, img, p, self._trans_kind)
            self._last_frame = img
            self._render_failures = 0
            return out
        except Exception as e:
            self._render_failures += 1
            if self._render_failures <= 3 or self._render_failures % 300 == 0:
                self._error(f"render failed: {e}\n{traceback.format_exc(limit=4)}")
            return self._fallback_frame(size)

    def _fallback_frame(self, size) -> Image.Image:
        """Plain clock: something sensible even if a screen is broken."""
        img = Image.new("RGB", size)
        try:
            f = fonts.get("6x10")
            now = datetime.now()
            s = now.strftime("%H:%M" if self.cfg.display.clock_24h else "%I:%M") if self.clock.ok() else "--:--"
            draw.text(img, size[0] // 2, 27, s, f, (255, 176, 0), align="center")
        except Exception:
            pass
        return img

    def _current_status(self) -> dict:
        """What the panel actually shows right now: screen id + that screen's flight."""
        screen, f = self._current
        out: dict = {"screen": screen, "hex": None, "flight": None}
        if f is not None:
            try:
                out["flight"] = _flight_summary(f)
                out["hex"] = f.aircraft.hex
            except Exception:
                pass
        return out

    def write_status(self) -> None:
        flights = self._data[0]
        status = {
            "version": __version__, "started_at": self.started_at, "fps": round(self.fps, 1),
            "mode": self.mode, "backend": self.backend.name,
            "online": bool(self._data[2]), "clock_synced": self.clock.ok(),
            "aircraft_in_range": len(flights),
            "flights": [_flight_summary(f) for f in flights[:30]],
            "current": self._current_status(),
            "night": self.clock.ok() and is_night(self.cfg, datetime.now()), "brightness": self.brightness,
            "net": {"ip": self.net.ip, "mode": self.net.mode, "hostname": self.net.hostname},
        }
        try:
            status["providers"] = self.tracker.provider_status()
        except Exception:
            status["providers"] = {}
        status["stats_today"] = self._data[1]
        errs = list(self.errors)
        try:
            errs = sorted(errs + list(self.tracker.errors() or []), key=lambda e: e.get("ts", 0))[-20:]
        except Exception:
            pass
        status["errors"] = errs
        try:
            ipc.write_status(status)
        except OSError as e:
            log.debug("status write failed: %s", e)

    # ---------------------------------------------------------------- loop
    def tick(self, now: float) -> int:
        """One iteration of the frame loop (config, commands, network, brightness,
        render, show, status). Returns the brightness used."""
        if now >= self._next_cfg:
            self._next_cfg = now + CONFIG_EVERY
            try:
                new = self.watcher.poll()
                if new is not None:
                    self.apply_config(new)
            except Exception as e:
                self._error(f"config poll failed: {e}")
            try:
                cmds = ipc.take_commands()
            except Exception as e:
                cmds = []
                self._error(f"reading commands failed: {e}")
            for c in cmds:
                self.handle_command(c, now)
        if now >= self._next_net:
            self._next_net = now + NET_EVERY
            self._check_network(now)

        b = effective_brightness(self.cfg, datetime.now(), self.clock.ok(now))
        if b != self.brightness:
            log.info("brightness %s -> %s", self.brightness, b)
            self.brightness = b
        self.backend.set_brightness(b)

        if b == 0:
            frame = Image.new("RGB", self.backend.size)
            self.mode = "night_off"
            # forget the pre-night frame: the morning must not fade in from stale content
            self._last_frame, self._trans_from, self._last_key = frame, None, None
        else:
            frame = self.render_frame(now)
        try:
            self.backend.show(frame)
        except Exception as e:
            self._error(f"backend.show failed: {e}")
        self._count_fps(now)
        if now >= self._next_status:
            self._next_status = now + STATUS_EVERY
            self.write_status()
        if now >= self._next_watchdog:
            self._next_watchdog = now + self._watchdog_every
            sysd.notify("WATCHDOG=1")
        return b

    def run(self) -> int:
        try:
            self.tracker.start()
        except Exception as e:
            self._error(f"tracker.start failed: {e}")
        self.start_data_pump()
        now = time.monotonic()
        if self.cfg.display.boot_info_seconds > 0:
            self.scheduler.show("boot_info", self.cfg.display.boot_info_seconds, now)
        self._next_cfg = self._next_status = self._next_watchdog = now
        self._next_net = now + NET_EVERY
        self._watchdog_every = sysd.watchdog_interval()
        next_frame = now
        sysd.notify("READY=1")
        try:
            while not self.stop_requested:
                b = 1
                try:
                    b = self.tick(time.monotonic())
                except Exception as e:  # backstop: log, breathe one frame, carry on
                    self._error(f"frame loop error: {e}\n{traceback.format_exc(limit=4)}")
                    time.sleep(1.0 / 30)
                    next_frame = time.monotonic()
                period = 1.0 / max(1, self.cfg.matrix.fps if b > 0 else 2)
                next_frame += period
                delay = next_frame - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                elif delay < -1.0:  # fell far behind (e.g. suspended): resync, don't spin
                    next_frame = time.monotonic()
        finally:
            sysd.notify("STOPPING=1")
            self.shutdown()
        return self.exit_code

    def _check_network(self, now: float) -> None:
        try:
            n = net_info()
        except Exception:
            return
        self.net = n
        if n.key() != self._net_key:
            log.info("network changed %s -> %s", self._net_key, n.key())
            self._net_key = n.key()
            if self.cfg.display.boot_info_seconds > 0:
                self.scheduler.show("boot_info", self.cfg.display.boot_info_seconds, now)

    def _count_fps(self, now: float) -> None:
        self._fps_frames += 1
        if now - self._fps_t0 >= 2.0:
            self.fps = self._fps_frames / (now - self._fps_t0)
            self._fps_frames, self._fps_t0 = 0, now

    def shutdown(self) -> None:
        log.info("shutting down")
        self._pump_stop.set()
        try:
            self.tracker.stop()
        except Exception:
            pass
        try:
            self.backend.close()
        except Exception:
            pass
        try:
            self.mode = "stopped"
            self.write_status()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="FlightWall renderer")
    p.add_argument("--emulator", action="store_true", help="no LED matrix: preview frames only")
    p.add_argument("--fake-data", action="store_true", help="replay recorded sample data (no network)")
    p.add_argument("--config", type=Path, help="config.json path (default: from FLIGHTWALL_CONFIG_DIR)")
    p.add_argument("--no-preview", action="store_true", help="do not write frame.png")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    r = Renderer(args.config, emulator=args.emulator, fake_data=args.fake_data, preview=not args.no_preview)

    def _stop(signum, _frame):
        log.info("signal %s", signum)
        r.request_stop(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("FlightWall renderer %s, backend=%s, %d fps, brightness %d%% (cap %d%%)", __version__,
             r.backend.name, r.cfg.matrix.fps, r.brightness, BRIGHTNESS_HARD_MAX)
    return r.run()


if __name__ == "__main__":
    sys.exit(main())
