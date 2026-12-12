# FlightWall ✈

A 128×64 LED wall display that shows the aircraft flying over your house: airline, flight number, route, aircraft type, altitude, speed and distance. When the sky is empty it shows a clock and the weather. Everything is configured from a phone, at **http://flightwall.local**.

Hardware: Raspberry Pi 3 Model A+, Adafruit RGB Matrix Bonnet (#3211 or a clone, with the E jumper on pin 8), P2.5 128×64 HUB75E panel, 5 V / 4 A power supply into the Bonnet.

---

## 1. Flash the SD card

1. Install **Raspberry Pi Imager** and choose **Raspberry Pi OS Lite (64-bit)**.
2. Open the settings (⚙ / "Edit settings") and set:
   - hostname `flightwall`
   - a username and password of your choice (any name except `flightwall`: the display reserves that one for itself)
   - the WiFi name and password, plus the WiFi country (e.g. `CH`)
   - under *Services*, enable **SSH**
3. Write the card, put it in the Pi and power it up. Wait about 2 minutes.

## 2. Install (one command)

```bash
ssh <user>@flightwall.local
curl -fsSL https://raw.githubusercontent.com/paaassscccaaalll/FlightWall/main/deploy/install.sh | sudo bash
```

This takes 10–20 minutes on a Pi 3 A+. The installer:

- installs the packages
- builds the LED matrix library
- turns off onboard audio and reserves CPU core 3 for the panel
- sets up `flightwall.local`
- installs the three services, then reboots

After the reboot the panel shows its address and a QR code for about 30 seconds.

## 3. First boot at a new home (no known WiFi)

If the display can't reach a known WiFi within about a minute, it opens its own network called **FlightWall-Setup**. The panel shows the WiFi password and a QR code:

1. Scan the QR code with the phone camera, or join `FlightWall-Setup` by hand.
2. The setup page opens by itself. If it doesn't, browse to `http://10.42.0.1`.
3. On **WiFi**, pick the home network and type its password.
4. The display switches over and shows its new address and QR code.

After a power cut the display reconnects by itself. If the router is still starting, the display offers the setup network for a while and keeps retrying the home WiFi every few minutes.

**Tip:** in the router, give `flightwall` a fixed address ("DHCP reservation"). The address then never changes. A static IP can also be set on the WiFi page.

## 4. Using it

Open **http://flightwall.local**, or the address shown on the panel. On some Android phones `.local` names don't work; use the IP address instead.

| Page | What you can do |
|---|---|
| Live | See what the panel shows right now |
| Location | Pick home on the map, set the radius (1–50 km), filter by altitude |
| Display | Choose modes and their order, units, brightness, night mode, colours |
| Fun stuff | Rare aircraft alerts, watchlist, departure board, statistics, destination weather |
| WiFi | Join another network, set a static IP |
| Health | Temperature, power warnings, WiFi signal, data sources |
| System | Restart, update, back up or restore settings, set a PIN |

## 5. Troubleshooting

| Symptom | Fix |
|---|---|
| Flicker or sparkling pixels | System → Advanced matrix settings: raise *GPIO slowdown* (try 1–4). |
| Garbage, shifted image, or only half the rows work | Check that the **E jumper** on the Bonnet is soldered to **pin 8**. Check that the mapping is `adafruit-hat` (`adafruit-hat-pwm` only with the GPIO4–GPIO18 jumper). Then run the panel test (below). |
| Dim, random reboots, or a ⚡ warning on Health | Undervoltage. Use the 5 V / 4 A supply and a short, thick cable, and lower the brightness. Check with `vcgencmd get_throttled` (`0x0` = all good). |
| Hot (Health shows > 75 °C) | Give the case some ventilation and lower the brightness. |
| `flightwall.local` not found | Use the IP shown on the panel at boot. System → "Show address on display" shows it again. |
| Nothing at all on the panel | `sudo systemctl status flightwall-renderer` and `journalctl -u flightwall-renderer -b` |

### Panel bring-up test (do this first with new hardware)

```bash
sudo systemctl stop flightwall-renderer
sudo /opt/flightwall/venv/bin/python /opt/flightwall/app/tools/panel_test.py --led-gpio-mapping=adafruit-hat --led-slowdown-gpio=2
```

You should see colour bars, a 1-pixel border on all four edges, and row/column markers. If the bottom half mirrors the top half, the E line isn't connected.

## 6. Development on a laptop (emulator)

```bash
uv venv ~/.venvs/flightwall
uv pip install -e ".[dev]" --python ~/.venvs/flightwall
python -m flightwall.render.app --emulator --fake-data   # renderer with recorded flights
python -m flightwall.web.app --dev                        # http://localhost:8080   (/dev = big live preview)
pytest
```

Drop `--fake-data` to use the live APIs. Configuration, caches and runtime files go to `./var/` during development.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for how it is built, and [docs/DATA_SOURCES.md](docs/DATA_SOURCES.md) for the data providers and their terms.

## Services on the Pi

| Service | Role |
|---|---|
| `flightwall-renderer` | Drives the panel, fetches flight data (root) |
| `flightwall-web` | Configuration website on port 80 (user `flightwall`) |
| `flightwall-netwatch` | WiFi watchdog and setup hotspot |

Paths:

- `/opt/flightwall/app`: code (git)
- `/var/lib/flightwall/config`: settings (`config.json`) and the optional `secrets.json` with API keys
- `/var/lib/flightwall/cache`, `/var/lib/flightwall/state`: caches and the hotspot password (root only)
- `/run/flightwall`: live frame and status (RAM)
- Logs are kept in RAM: `journalctl -u flightwall-*`

Updates: System → *Check for updates*. If the new version doesn't start, the update rolls back automatically.
