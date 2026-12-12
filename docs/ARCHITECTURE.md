# FlightWall – architecture & implementation plan

Status: agreed starting point (see `plan.md` for the requirements). Change it here when a decision changes.

## Decisions

| Topic | Decision | Why |
|---|---|---|
| Language | Python 3.11+ everywhere (Pi OS Bookworm ships 3.11, Trixie 3.13) | One codebase for renderer + web; Pillow renders 128×64 frames at 30 fps easily on a Cortex-A53. |
| Matrix | hzeller `rpi-rgb-led-matrix` Python bindings; each frame is a Pillow `Image` pushed with `SetImage` onto an offscreen canvas + `SwapOnVSync` | Required by the plan; per-pixel Python calls avoided. |
| Emulator | Own lightweight backend: same Pillow frame, no matrix; frames exported to the web UI's live preview at 10 fps (`/dev` page shows a big, fast preview) | No pygame/extra deps; the "emulator" is the real preview pipeline, so the preview is tested daily during development. |
| Processes | `flightwall-renderer` (root, owns matrix + data fetching) and `flightwall-web` (user `flightwall-svc`, FastAPI + uvicorn, single worker) | As suggested in the plan. The renderer drops no privileges (`drop_privileges=False`) to keep file access simple; it touches only its own dirs. |
| Shared state | `config.json` (pydantic schema in `flightwall/config.py`, atomic write); renderer polls mtime every 0.5 s | Cross-platform (works on Windows dev box), no inotify dep, under 1 s latency. |
| Renderer → web | `/run/flightwall/frame.png` + `status.json` (tmpfs), atomic rename (`flightwall/ipc.py`) | Zero SD wear, survives either process restarting. |
| Web → renderer | `/run/flightwall/inbox/cmd-*.json` one file per command | Same reasons; tiny surface. |
| Fonts | hzeller BDF fonts (`4x6`, `5x7`, `6x10`, `7x13`…) bundled in `assets/fonts`, loaded with Pillow's BDF reader, no antialiasing | Crisp pixel text; same glyphs on hardware and emulator. |
| HTTP | `requests` with a shared session, explicit User-Agent, timeouts; caches in memory, flushed to `cache/` at most every 10 min | Minimise SD writes. |
| Airports | OurAirports CSV filtered to airports with IATA code, bundled as a compact CSV | Offline lookup, public domain. |
| Web UI | Vanilla HTML/CSS/JS (no build step), Leaflet vendored in `flightwall/web/static/vendor` | Works offline, cheap on RAM. |
| Web security | No PIN/login (decided 2026-12-12: LAN-only device in a private home, avoids lock-outs). Kept: custom-header check on every mutating request (blocks cross-site requests from web pages), Host-header check (DNS rebinding), secrets never sent to the browser. | Simple for a non-technical user; still safe against drive-by web attacks. |
| Network | NetworkManager (`nmcli`) for WiFi scan/join, static IP and the `FlightWall-Setup` hotspot; Avahi for `flightwall.local` | Pi OS Bookworm/Trixie default. |

## Repository layout

```
flightwall/
  config.py  models.py  ipc.py  paths.py  units.py
  data/      providers (adsblol, airplaneslive, opensky), adsbdb, airports, weather, cache, tracker, stats, fixture tracker
  render/    app.py (main loop), backends.py (hardware/emulator), fonts.py, draw.py (text/scroll/badge helpers),
             screens/modes: overhead, idle, boot_info (IP+QR), board, stats, destination, alerts, test_pattern
  web/       app.py (FastAPI), auth.py (PIN), static/ (index.html, app.js, style.css, vendor/leaflet)
  system/    health.py (vcgencmd, temp, uptime, wifi signal), network.py (nmcli), update.py
tools/panel_test.py           milestone 1 bring-up pattern (standalone, only needs the matrix bindings)
deploy/    install.sh, systemd units, journald/tmpfiles/sudoers/NetworkManager snippets, hotspot watchdog
assets/fonts/, assets/airports.csv
tests/     unit tests + tests/fixtures (recorded API responses)
docs/      ARCHITECTURE.md, DATA_SOURCES.md (API verification, ToS, "cheapest seat" decision)
```

## Internal interfaces (contracts between modules)

- `flightwall.config.Config`: the whole configuration. Web writes, renderer reads.
- `flightwall.models`: `Aircraft`, `Flight`, `Route`, `AircraftInfo`, `Airport`, `Airline`.
- `flightwall.data.tracker.Tracker(config)`: background thread(s):
  - `start()`, `stop()`, `update_config(config)`
  - `flights() -> list[Flight]`: in range, filtered, enriched, sorted by distance (thread-safe snapshot)
  - `online: bool`, `provider_status() -> dict`, `errors() -> list[dict]`
  - `stats() -> dict`: today's flights count, highest, fastest, furthest, most common airline (persisted every 10 min)
- `flightwall.data.fixture.FixtureTracker`: same interface, replays `tests/fixtures`; used by `--fake-data` in the emulator.
- `flightwall.data.weather.get_weather(lat, lon) -> Weather | None`: cached 15 min; Weather includes `utc_offset_seconds` (Open-Meteo `timezone=auto`) for destination local time.
- `flightwall.data.airports.lookup(code) -> Airport | None`: IATA or ICAO.
- Renderer screens: `Screen.render(img: Image, t: float, ctx) -> None`, with `duration` and `wants_display(ctx) -> bool`.

## Milestones

1. Panel bring-up script `tools/panel_test.py` (color bars, 1-px border, row/col counters).
2. Renderer (Overhead + Idle) running in the emulator on recorded fixtures; data providers + parsing tests.
3. Web UI: config pages, live preview, health; live config apply.
4. Networking: mDNS, IP/QR on boot, hotspot fallback + captive portal, static IP.
5. Fun widgets: rare/emergency alerts, destination weather/time, stats, departure board, night mode.
6. Installer, systemd units, update + rollback, README.

Milestones 1, 2 and 3 are built in parallel against the contracts above; 4 to 6 follow.

## Dev quick start (laptop)

```
uv venv ~/.venvs/flightwall && uv pip install -e ".[dev]" --python ~/.venvs/flightwall
python -m flightwall.render.app --emulator --fake-data   # renderer with recorded data
python -m flightwall.web.app --dev                        # http://localhost:8080, /dev for big preview
pytest
```


## Privilege split (file system)

The renderer and netwatch run as root, the web UI as the unprivileged `flightwall-svc`
user. Root never writes into a directory that `flightwall-svc` can modify, and reads
`flightwall-svc`-written files only through `safeio.read_regular` (no symlinks, no
FIFOs, no hard links, size-capped). Otherwise a bug in the web process could be
turned into root (symlink tricks on files root writes or reads).

| Path | Owner | Written by |
|---|---|---|
| `/var/lib/flightwall/config` | flightwall-svc, 2770 | web: `config.json`; admin: `secrets.json` |
| `/var/lib/flightwall/cache` | root, 0755 | renderer: data caches, logos, fonts |
| `/var/lib/flightwall/state` | root, 0700 | netwatch: hotspot password |
| `/run/flightwall` | root:flightwall-svc, 2755 | renderer/netwatch/update.sh: frame, status, network, scan, update state |
| `/run/flightwall/inbox` | flightwall-svc, 2770 | web: commands, WiFi join request, activity heartbeat, "update starting" |

update.sh keeps its rollback data in a fresh `mktemp -d` under `/run` (root only).
The service account is `flightwall-svc`, not `flightwall`: that is a common
login name, and a login user's sudo rights must never reach the web UI.
The polkit rule grants the web user only WiFi scan, system-connection changes and
network control. All three units use systemd sandboxing (ProtectSystem/Home, PrivateTmp).
