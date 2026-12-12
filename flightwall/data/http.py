"""Shared HTTP session settings and a deadline-bounded request helper.

A generic User-Agent is sent everywhere (some services reject requests without
one). It must never contain personal information.

`requests` timeouts only bound connect and each individual socket read, so a
server trickling one byte every few seconds could hold a thread forever.
fetch() streams the body and aborts once an overall deadline has passed, and
also caps the body size (memory is tight on the Pi).
"""

from __future__ import annotations

import time

import requests

USER_AGENT = "FlightWall/0.1 (+https://github.com/paaassscccaaalll/FlightWall)"
TIMEOUT = (5, 15)          # (connect, per-read) seconds
DEADLINE_S = 20.0          # overall wall time for one request incl. body
MAX_BODY_BYTES = 4 * 1024 * 1024
SENSITIVE_HEADERS = {"authorization", "x-access-token", "x-api-key"}


class ResponseTooLarge(requests.RequestException):
    """The body exceeded max_bytes (a property of the resource, not a network hiccup)."""


def new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    return s


def fetch(session, method: str, url: str, deadline_s: float = DEADLINE_S,
          max_bytes: int = MAX_BODY_BYTES, **kw) -> requests.Response:
    """GET/POST with an overall deadline. Returns the response with its body
    already read (r.json()/r.text work). Raises requests.Timeout when the
    deadline passes, ResponseTooLarge (a RequestException) when the body
    exceeds max_bytes and requests.RequestException for other network errors."""
    t_end = time.monotonic() + deadline_s
    kw.setdefault("timeout", TIMEOUT)
    if any(k.lower() in SENSITIVE_HEADERS for k in (kw.get("headers") or {})):
        # requests only strips "Authorization" on cross-host redirects; custom key
        # headers would be forwarded. Never follow redirects with credentials:
        # the caller sees the 3xx status instead.
        kw["allow_redirects"] = False
    r = getattr(session, method.lower())(url, stream=True, **kw)
    if not hasattr(r, "iter_content"):  # test doubles without streaming
        return r
    chunks: list[bytes] = []
    size = 0
    try:
        for chunk in r.iter_content(chunk_size=16384):
            if chunk:
                chunks.append(chunk)
                size += len(chunk)
            if size > max_bytes:
                raise ResponseTooLarge(f"response larger than {max_bytes} bytes")
            if time.monotonic() > t_end:
                raise requests.Timeout(f"no complete response within {deadline_s:.0f} s")
    finally:
        try:
            r.close()
        except Exception:
            pass
    r._content = b"".join(chunks)
    r._content_consumed = True
    return r
