"""Shared HTTP session settings for every outgoing request.

A generic User-Agent is sent everywhere (some services reject requests without
one). It must never contain personal information.
"""

from __future__ import annotations

import requests

USER_AGENT = "FlightWall/0.1 (+https://github.com/paaassscccaaalll/FlightWall)"
TIMEOUT = (5, 15)  # (connect, read) seconds


def new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    return s
