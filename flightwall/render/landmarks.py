"""Reference points for the radar scope: well-known cities, mountains and airports
(assets/landmarks.csv), so a viewer can tell where an aircraft actually is.

The list is generic (all of Switzerland and its border region); the radar shows
the best-known ones that fall inside its range around the configured location.
"""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .. import paths
from ..data import geo

log = logging.getLogger(__name__)

KINDS = ("city", "mountain", "airport")


@dataclass(frozen=True, slots=True)
class Landmark:
    kind: str
    label: str      # short panel text, upper case
    name: str
    lat: float
    lon: float
    rank: int       # 1 = best known


@lru_cache(maxsize=2)
def load(path: Path | None = None) -> tuple[Landmark, ...]:
    p = path or (paths.ASSETS_DIR / "landmarks.csv")
    try:
        with open(p, encoding="utf-8") as f:
            lines = [ln for ln in f if ln.strip() and not ln.lstrip().startswith("#")]
    except OSError as e:
        log.warning("landmarks unavailable: %s", e)
        return ()
    out = []
    for r in csv.DictReader(lines):
        try:
            kind = r["kind"].strip()
            label = r["label"].strip().upper()
            lat, lon, rank = float(r["lat"]), float(r["lon"]), int(r["rank"])
        except (KeyError, ValueError, AttributeError):
            continue
        if kind in KINDS and label and -90 <= lat <= 90 and -180 <= lon <= 180:
            out.append(Landmark(kind, label, r.get("name", "").strip(), lat, lon, rank))
    return tuple(out)


def nearby(lat: float, lon: float, radius_km: float,
           items: tuple[Landmark, ...] | None = None) -> list[tuple[Landmark, float, float]]:
    """(landmark, distance km, bearing deg) inside radius_km, best known first,
    then nearest first."""
    out = []
    for lm in (load() if items is None else items):
        d = geo.haversine_km(lat, lon, lm.lat, lm.lon)
        if d <= radius_km:
            out.append((lm, d, geo.bearing_deg(lat, lon, lm.lat, lm.lon)))
    out.sort(key=lambda t: (t[0].rank, t[1]))
    return out
