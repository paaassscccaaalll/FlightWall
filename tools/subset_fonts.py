"""Trim the bundled BDF fonts to the characters FlightWall can show.

flightwall.render.fonts transliterates anything else (e.g. Łódź -> Lodz), so the
full-Unicode upstream files (4 MB) are not needed. Kept ranges: ASCII, Latin-1,
Latin Extended-A, general punctuation, currency symbols, arrows, a few symbols.

    python tools/subset_fonts.py            # rewrites assets/fonts/*.bdf in place
"""

from __future__ import annotations

from pathlib import Path

FONTS = Path(__file__).resolve().parent.parent / "assets" / "fonts"
KEEP = [(0x20, 0x7E), (0xA0, 0x17F), (0x2010, 0x206F), (0x20A0, 0x20CF), (0x2190, 0x21FF),
        (0x2022, 0x2022), (0x2600, 0x2603), (0x2708, 0x2708)]


def keep(cp: int) -> bool:
    return any(a <= cp <= b for a, b in KEEP)


def subset(path: Path) -> tuple[int, int]:
    lines = path.read_text(encoding="latin-1").splitlines()
    header, glyphs, cur, cp = [], [], [], None
    in_glyph = False
    for line in lines:
        if line.startswith("STARTCHAR"):
            in_glyph, cur, cp = True, [line], None
            continue
        if in_glyph:
            cur.append(line)
            if line.startswith("ENCODING"):
                cp = int(line.split()[1])
            if line.startswith("ENDCHAR"):
                in_glyph = False
                if cp is not None and cp >= 0 and keep(cp):
                    glyphs.append(cur)
            continue
        if line.startswith("CHARS ") or line.startswith("ENDFONT"):
            continue
        header.append(line)
    before = sum(1 for l in lines if l.startswith("STARTCHAR"))
    out = header + [f"CHARS {len(glyphs)}"] + [l for g in glyphs for l in g] + ["ENDFONT"]
    path.write_text("\n".join(out) + "\n", encoding="latin-1", newline="\n")
    return before, len(glyphs)


if __name__ == "__main__":
    for f in sorted(FONTS.glob("*.bdf")):
        b, a = subset(f)
        print(f"{f.name}: {b} -> {a} glyphs")
