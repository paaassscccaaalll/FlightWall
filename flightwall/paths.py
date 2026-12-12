"""Filesystem locations shared by the renderer and the web process.

On the Pi (set via systemd Environment=):
    FLIGHTWALL_CONFIG_DIR=/var/lib/flightwall      persistent, on SD (rare writes)
    FLIGHTWALL_CACHE_DIR=/var/lib/flightwall/cache persistent caches (batched writes)
    FLIGHTWALL_RUN_DIR=/run/flightwall             tmpfs: frame, status, commands

In development everything defaults to <repo>/var/... so nothing touches the system.
"""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = REPO_ROOT / "assets"
FONTS_DIR = ASSETS_DIR / "fonts"

_DEV_VAR = REPO_ROOT / "var"


def _dir(env: str, default: Path) -> Path:
    p = Path(os.environ.get(env, str(default)))
    p.mkdir(parents=True, exist_ok=True)
    return p


def config_dir() -> Path:
    return _dir("FLIGHTWALL_CONFIG_DIR", _DEV_VAR / "config")


def cache_dir() -> Path:
    return _dir("FLIGHTWALL_CACHE_DIR", _DEV_VAR / "cache")


def run_dir() -> Path:
    return _dir("FLIGHTWALL_RUN_DIR", _DEV_VAR / "run")


def config_file() -> Path:
    return config_dir() / "config.json"


def secrets_file() -> Path:
    """Optional JSON file with API keys/tokens (see secrets.example.json). Never committed.

    FLIGHTWALL_SECRETS_FILE if set; on the Pi <config_dir>/secrets.json;
    in development (no FLIGHTWALL_CONFIG_DIR) <repo>/secrets.json, gitignored.
    """
    if os.environ.get("FLIGHTWALL_SECRETS_FILE"):
        return Path(os.environ["FLIGHTWALL_SECRETS_FILE"])
    if os.environ.get("FLIGHTWALL_CONFIG_DIR"):
        return config_dir() / "secrets.json"
    return REPO_ROOT / "secrets.json"
