"""Filesystem locations shared by the renderer and the web process.

On the Pi (set via systemd Environment=). Privilege split: root services
(renderer, netwatch, updater) write only into root-owned directories; the web
user (`flightwall-svc`) writes only into its own config dir and inbox, which root
reads with safeio.read_regular (no symlinks, size-capped).
    FLIGHTWALL_CONFIG_DIR=/var/lib/flightwall/config  web-owned: config.json, secrets.json
    FLIGHTWALL_CACHE_DIR=/var/lib/flightwall/cache    root-owned persistent caches
    FLIGHTWALL_STATE_DIR=/var/lib/flightwall/state    root-only (0700): hotspot password
    FLIGHTWALL_RUN_DIR=/run/flightwall                tmpfs, root-owned: frame, status, network
    FLIGHTWALL_INBOX_DIR=/run/flightwall/inbox        tmpfs, web-owned: commands, join requests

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


def state_dir() -> Path:
    """Private state of the root services (never writable by the web user)."""
    return _dir("FLIGHTWALL_STATE_DIR", _DEV_VAR / "state")


def inbox_dir() -> Path:
    """Where the web process drops requests for the root services."""
    env = os.environ.get("FLIGHTWALL_INBOX_DIR")
    p = Path(env) if env else run_dir() / "inbox"
    p.mkdir(parents=True, exist_ok=True)
    return p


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
