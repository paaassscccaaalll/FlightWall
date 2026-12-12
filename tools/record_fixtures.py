#!/usr/bin/env python3
"""Record real API responses into tests/fixtures/ (used by unit tests and --fake-data).

Run rarely (it spends some of the keyless adsb.lol daily quota):
    python tools/record_fixtures.py [--snapshots 4] [--interval 15]

Writes:
  positions/<provider>_<area>_<n>.json   raw readsb-style / OpenSky responses
  adsbdb_routes.json      {callsign: {"status": int, "body": <json>}}
  adsbdb_aircraft.json    {hex: {"status": int, "body": <json>}}
  adsbdb_callsign_*.json, adsbdb_aircraft_*.json   single samples for parser tests
  openmeteo_*.json        weather samples
"""

from __future__ import annotations

import argparse
import json
import logging
import time
from pathlib import Path

import requests

REPO = Path(__file__).resolve().parent.parent
FIX = REPO / "tests" / "fixtures"
UA = "FlightWall/0.1 (+https://github.com/flightwall)"
log = logging.getLogger("record_fixtures")

AREAS = {"zrh": (47.45, 8.56)}


def _get(s: requests.Session, url: str) -> tuple[int, object]:
    r = s.get(url, timeout=20)
    try:
        body = r.json()
    except ValueError:
        body = r.text
    log.info("%s -> %s", url, r.status_code)
    return r.status_code, body


def _dump(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshots", type=int, default=4)
    ap.add_argument("--interval", type=float, default=15.0)
    args = ap.parse_args()

    s = requests.Session()
    s.headers["User-Agent"] = UA
    callsigns: set[str] = set()
    hexes: set[str] = set()

    for name, (lat, lon) in AREAS.items():
        for i in range(args.snapshots):
            for prov, url in (
                ("adsblol", f"https://api.adsb.lol/v2/point/{lat}/{lon}/15"),
                ("adsbfi", f"https://opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/15"),
            ):
                st, body = _get(s, url)
                if st == 200 and isinstance(body, dict):
                    _dump(FIX / "positions" / f"{prov}_{name}_{i}.json", body)
                    for a in body.get("ac") or []:
                        cs = (a.get("flight") or "").strip()
                        if cs:
                            callsigns.add(cs)
                        hexes.add(a["hex"].lstrip("~"))
                time.sleep(1.5)
            if i < args.snapshots - 1:
                time.sleep(args.interval)

    # One anonymous OpenSky sample (anonymous: 400 credits/day; a small bbox costs 1).
    st, body = _get(s, "https://opensky-network.org/api/states/all?lamin=47.2&lomin=8.2&lamax=47.7&lomax=8.9&extended=1")
    if st == 200:
        _dump(FIX / "positions" / "opensky_zrh_0.json", body)

    routes, aircraft = {}, {}
    for cs in sorted(callsigns):
        st, body = _get(s, f"https://api.adsbdb.com/v0/callsign/{cs}")
        routes[cs] = {"status": st, "body": body}
        time.sleep(0.5)
    for hx in sorted(hexes):
        st, body = _get(s, f"https://api.adsbdb.com/v0/aircraft/{hx}")
        aircraft[hx] = {"status": st, "body": body}
        time.sleep(0.5)
    _dump(FIX / "adsbdb_routes.json", routes)
    _dump(FIX / "adsbdb_aircraft.json", aircraft)

    for fname, url in (
        ("adsbdb_callsign_SWR318.json", "https://api.adsbdb.com/v0/callsign/SWR318"),
        ("adsbdb_callsign_unknown.json", "https://api.adsbdb.com/v0/callsign/ZZZ9999"),
        ("adsbdb_aircraft_4B1814.json", "https://api.adsbdb.com/v0/aircraft/4B1814"),
        ("adsbdb_aircraft_unknown.json", "https://api.adsbdb.com/v0/aircraft/000001"),
        ("openmeteo_zrh.json", "https://api.open-meteo.com/v1/forecast?latitude=47.45&longitude=8.56"
                               "&current=temperature_2m,weather_code,is_day&timezone=auto"),
        ("openmeteo_jfk.json", "https://api.open-meteo.com/v1/forecast?latitude=40.64&longitude=-73.78"
                               "&current=temperature_2m,weather_code,is_day&timezone=auto"),
    ):
        st, body = _get(s, url)
        _dump(FIX / fname, {"status": st, "body": body})
        time.sleep(0.5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
