"""Screen base class and registry.

A screen draws one full 128x64 frame. The scheduler (render/scheduler.py)
decides which screen is active; screens only answer:

    wants_display(ctx) -> bool     is there anything worth showing right now?
    duration(ctx) -> float         seconds to stay when part of the rotation
    update(ctx, t)                 advance internal state (e.g. which flight); optional
    content_key() -> str | None    changes when the content changes enough to animate
    render(img, t, ctx)            draw into a black RGB image; t = seconds on screen
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from PIL import Image

if TYPE_CHECKING:
    from ..context import RenderContext

REGISTRY: dict[str, type["Screen"]] = {}


def register(cls: type["Screen"]) -> type["Screen"]:
    REGISTRY[cls.id] = cls
    return cls


class Screen:
    id: ClassVar[str] = "base"
    widget: ClassVar[str | None] = None  # config.widgets attribute that enables it
    default_duration: ClassVar[float] = 10.0
    can_show_empty: ClassVar[bool] = False  # may appear with no flights in range (see Scheduler.rotation)

    def enabled(self, ctx: "RenderContext") -> bool:
        return self.widget is None or bool(getattr(ctx.config.widgets, self.widget, True))

    def wants_display(self, ctx: "RenderContext") -> bool:
        return True

    def duration(self, ctx: "RenderContext") -> float:
        return self.default_duration

    def on_enter(self, ctx: "RenderContext") -> None:
        pass

    def update(self, ctx: "RenderContext", t: float) -> None:
        pass

    def content_key(self) -> str | None:
        return None

    def shown_flight(self, ctx: "RenderContext"):
        """The flight this screen is showing right now (for status.json), if any."""
        return None

    def render(self, img: Image.Image, t: float, ctx: "RenderContext") -> None:
        raise NotImplementedError


def _load_all() -> None:
    from . import (alerts, board, boot_info, destination, fares, idle, overhead, radar,  # noqa: F401
                   stats, test_pattern)


def create_all() -> dict[str, Screen]:
    _load_all()
    return {k: cls() for k, cls in REGISTRY.items()}


def enabled_modes(ctx: "RenderContext") -> list[str]:
    """config.display.modes that would actually rotate: known screens whose widget is on."""
    _load_all()
    out = []
    for m in ctx.config.display.modes:
        cls = REGISTRY.get(m)
        if cls is None:
            continue
        if cls.widget is None or bool(getattr(ctx.config.widgets, cls.widget, True)):
            out.append(m)
    return out
