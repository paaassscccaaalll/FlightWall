"""Bring-up test pattern on demand (web "test_pattern" command).

Reuses tools/panel_test.py so the patterns are identical to the standalone script.
"""

from __future__ import annotations

import importlib.util
import logging
from functools import lru_cache

from PIL import Image

from ... import paths
from .base import Screen, register

log = logging.getLogger(__name__)
CYCLE = ["grid", "scan", "red", "green", "blue", "gradient", "text"]


@lru_cache(maxsize=1)
def _panel_test():
    path = paths.REPO_ROOT / "tools" / "panel_test.py"
    try:
        spec = importlib.util.spec_from_file_location("flightwall_panel_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod
    except Exception as e:  # tools/ missing in an odd install: plain border instead
        log.warning("panel_test unavailable: %s", e)
        return None


@register
class TestPatternScreen(Screen):
    id = "test_pattern"
    default_duration = 30.0
    seconds_per_pattern = 5.0

    def content_key(self) -> str | None:
        return "test"

    def render(self, img: Image.Image, t: float, ctx) -> None:
        mod = _panel_test()
        if mod is None:
            img.paste((120, 120, 120), (0, 0, img.width, 1))
            img.paste((120, 120, 120), (0, img.height - 1, img.width, img.height))
            img.paste((120, 120, 120), (0, 0, 1, img.height))
            img.paste((120, 120, 120), (img.width - 1, 0, img.width, img.height))
            return
        name = CYCLE[int(t / self.seconds_per_pattern) % len(CYCLE)]
        img.paste(mod.render(name, img.size, t))
