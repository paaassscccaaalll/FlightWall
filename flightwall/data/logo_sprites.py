"""Hand-drawn 16x16 pixel sprites for airlines that are common around the
display and whose downloaded logo does not shrink well to 16 px.

A sprite always wins over the downloaded logo (and needs no network). Grids
are 16 rows of 16 characters, "." is transparent; colours stay within the
LED power cap (no channel above ~80 %, see logos.MAX_LEVEL).

ALIASES maps an airline code to another airline whose logo it flies with.
"""

from __future__ import annotations

from PIL import Image

RED = (204, 12, 20)
WHITE = (204, 204, 204)

SPRITES: dict[str, tuple[tuple[str, ...], dict[str, tuple[int, int, int]]]] = {
    # Swiss: red tail fin with a centred, symmetric white cross
    "LX": ((
        "................",
        ".........RRRRRRR",
        "........RRRRRRRR",
        "........RRRRRRRR",
        ".......RRRRRRRRR",
        "......RRRWWRRRR.",
        "......RRRWWRRRR.",
        ".....RRWWWWWWRR.",
        "....RRRWWWWWWRR.",
        "...RRRRRRWWRRR..",
        "...RRRRRRWWRRR..",
        "..RRRRRRRRRRRR..",
        ".RRRRRRRRRRRRR..",
        ".RRRRRRRRRRRR...",
        "RRRRRRRRRRRRR...",
        "................",
    ), {"R": RED, "W": WHITE}),
    # Edelweiss: red tail fin with a white edelweiss flower
    "WK": ((
        "................",
        ".........RRRRRRR",
        "........RRRRRRRR",
        "........RRRRRRRR",
        ".......RRRRRRRRR",
        "......RRRWRRRRR.",
        "......RWRWRWRRR.",
        ".....RRRWWWRRRR.",
        "....RRWWWYWWWRR.",
        "...RRRRRWWWRRR..",
        "...RRRRWRWRWRR..",
        "..RRRRRRRWRRRR..",
        ".RRRRRRRRRRRRR..",
        ".RRRRRRRRRRRR...",
        "RRRRRRRRRRRRR...",
        "................",
    ), {"R": RED, "W": WHITE, "Y": (204, 168, 40)}),
    # easyJet: orange tile with a bold white "e"
    "U2": ((
        ".OOOOOOOOOOOOOO.",
        "OOOOOOOOOOOOOOOO",
        "OOOOOOOOOOOOOOOO",
        "OOOOOWWWWWWOOOOO",
        "OOOOWWWWWWWWOOOO",
        "OOOWWWOOOOWWWOOO",
        "OOOWWOOOOOOWWOOO",
        "OOOWWWWWWWWWWOOO",
        "OOOWWWWWWWWWWOOO",
        "OOOWWOOOOOOOOOOO",
        "OOOWWOOOOOOOOOOO",
        "OOOWWWOOOOOWWOOO",
        "OOOOWWWWWWWWWOOO",
        "OOOOOWWWWWWOOOOO",
        "OOOOOOOOOOOOOOOO",
        ".OOOOOOOOOOOOOO.",
    ), {"O": (204, 80, 0), "W": WHITE}),
}

# easyJet Switzerland / easyJet Europe fly with the easyJet logo
ALIASES = {"DS": "U2", "EC": "U2"}

_cache: dict[tuple[str, int], Image.Image] = {}


def _render(grid, colours) -> Image.Image:
    img = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    px = img.load()
    for y, row in enumerate(grid):
        for x, ch in enumerate(row):
            if ch != ".":
                px[x, y] = (*colours[ch], 255)
    return img


def sprite(code: str, size: int = 16) -> Image.Image | None:
    """The hand-drawn logo for an airline (shared image: do not modify), or None."""
    spec = SPRITES.get(code)
    if spec is None:
        return None
    key = (code, size)
    img = _cache.get(key)
    if img is None:
        img = _render(*spec)
        if size != 16:
            img = img.resize((size, size), Image.NEAREST)
        _cache[key] = img
    return img
