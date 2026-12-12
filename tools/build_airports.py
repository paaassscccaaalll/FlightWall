#!/usr/bin/env python3
"""Rebuild the bundled lookup tables assets/airports.csv and assets/airlines.csv.

Sources (see docs/DATA_SOURCES.md):
  * OurAirports airports.csv: public domain
    https://davidmegginson.github.io/ourairports-data/airports.csv
  * OpenFlights airlines.dat: Open Database License (ODbL 1.0), contents DbCL
    https://raw.githubusercontent.com/jpatokal/openflights/master/data/airlines.dat
    The derived assets/airlines.csv is therefore also ODbL; keep the attribution
    header and the licence note in docs/DATA_SOURCES.md.

Usage:
    python tools/build_airports.py                 # download and rebuild both
    python tools/build_airports.py --airports-csv path/to/airports.csv --airlines-dat path/to/airlines.dat

Only the standard library and requests are needed. The output is sorted, so a
rebuild from the same input is byte-for-byte reproducible.
"""

from __future__ import annotations

import argparse
import csv
import io
import logging
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ASSETS = REPO / "assets"
AIRPORTS_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
AIRLINES_URL = "https://raw.githubusercontent.com/jpatokal/openflights/master/data/airlines.dat"
try:  # same generic User-Agent as the app (flightwall installed or run from the repo)
    sys.path.insert(0, str(REPO))
    from flightwall.data.http import USER_AGENT
except ImportError:  # pragma: no cover
    USER_AGENT = "FlightWall/0.1 (+https://github.com/paaassscccaaalll/FlightWall)"

log = logging.getLogger("build_airports")

_ICAO_RE = re.compile(r"^[A-Z0-9]{4}$")
_IATA_RE = re.compile(r"^[A-Z0-9]{3}$")
_AIRLINE_ICAO_RE = re.compile(r"^[A-Z]{3}$")
_AIRLINE_IATA_RE = re.compile(r"^[A-Z0-9]{2}$")


def _download(url: str) -> str:
    import requests  # local import: the conversion functions stay stdlib-only

    log.info("downloading %s", url)
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=60)
    r.raise_for_status()
    r.encoding = "utf-8"
    return r.text


def build_airports(text: str) -> list[list[str]]:
    """Filter OurAirports rows: keep anything with an IATA code, plus all large/medium airports."""
    rows: dict[str, list[str]] = {}
    for r in csv.DictReader(io.StringIO(text)):
        typ = r.get("type", "")
        if typ == "closed":
            continue
        iata = (r.get("iata_code") or "").strip().upper()
        if not _IATA_RE.match(iata):
            iata = ""
        if not iata and typ not in ("large_airport", "medium_airport"):
            continue
        # Prefer the official ICAO code, fall back to the GPS code / ident.
        icao = ""
        for cand in (r.get("icao_code"), r.get("gps_code"), r.get("ident")):
            cand = (cand or "").strip().upper()
            if _ICAO_RE.match(cand):
                icao = cand
                break
        if not icao:
            continue
        try:
            lat = f"{float(r['latitude_deg']):.4f}"
            lon = f"{float(r['longitude_deg']):.4f}"
        except (KeyError, ValueError):
            continue
        row = [icao, iata, (r.get("name") or "").strip(), (r.get("municipality") or "").strip(),
               (r.get("iso_country") or "").strip(), lat, lon]
        prev = rows.get(icao)
        # Duplicate ICAO (rare): keep the one that has an IATA code.
        if prev is None or (not prev[1] and iata):
            rows[icao] = row
    return [rows[k] for k in sorted(rows)]


def build_airlines(text: str) -> list[list[str]]:
    """Active OpenFlights airlines with a 3-letter ICAO code, one row per ICAO code."""
    best: dict[str, tuple[tuple, list[str]]] = {}
    for rec in csv.reader(io.StringIO(text)):
        if len(rec) < 8:
            continue
        rec = [("" if v == "\\N" else v.strip()) for v in rec]
        oid, name, _alias, iata, icao, callsign, country, active = rec[:8]
        icao = icao.upper()
        if not _AIRLINE_ICAO_RE.match(icao) or not name:
            continue
        iata = iata.upper() if _AIRLINE_IATA_RE.match(iata.upper()) else ""
        # OpenFlights has duplicates per ICAO code (e.g. SWR = Swiss and Swissair).
        # Heuristic ranking: active, has an upper-case radio callsign (the
        # currently used ones usually do), has IATA code, then lowest id.
        try:
            oid_n = int(oid)
        except ValueError:
            oid_n = 10**9
        rank = (active != "Y", not (callsign and callsign.isupper()), not iata, oid_n)
        row = [icao, iata, name, callsign.upper(), country]
        if icao not in best or rank < best[icao][0]:
            best[icao] = (rank, row)
    # Drop airlines that are inactive in every record: they only add noise.
    return [best[k][1] for k in sorted(best) if not best[k][0][0]]


def _write(path: Path, header: list[str], rows: list[list[str]], comment: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        f.write(comment)
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)
    log.info("wrote %s (%d rows, %d bytes)", path, len(rows), path.stat().st_size)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--airports-csv", type=Path, help="use a local OurAirports airports.csv instead of downloading")
    ap.add_argument("--airlines-dat", type=Path, help="use a local OpenFlights airlines.dat instead of downloading")
    ap.add_argument("--out-dir", type=Path, default=ASSETS)
    args = ap.parse_args(argv)

    a_text = args.airports_csv.read_text(encoding="utf-8") if args.airports_csv else _download(AIRPORTS_URL)
    _write(args.out_dir / "airports.csv", ["icao", "iata", "name", "city", "country", "lat", "lon"],
           build_airports(a_text),
           "# Source: OurAirports (https://ourairports.com/data/), public domain. Built by tools/build_airports.py\n")

    l_text = args.airlines_dat.read_text(encoding="utf-8") if args.airlines_dat else _download(AIRLINES_URL)
    _write(args.out_dir / "airlines.csv", ["icao", "iata", "name", "callsign", "country"],
           build_airlines(l_text),
           "# Source: OpenFlights airline database (https://openflights.org/data.php), "
           "Open Database License (ODbL 1.0). Built by tools/build_airports.py\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
