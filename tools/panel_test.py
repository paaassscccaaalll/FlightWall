#!/usr/bin/env python3
"""FlightWall panel bring-up test (milestone 1).

Standalone: needs only Pillow and hzeller's rpi-rgb-led-matrix Python bindings
(`rgbmatrix`). Draws test patterns that make wiring/mapping problems obvious:

  1 grid      1-px border around all 128x64 pixels, column ticks every 8 px with
              labels 0/32/64/96/127, row ticks every 8 rows, coloured marker lines
              on rows 0 (red), 31 (green), 32 (blue), 63 (yellow), "TOP"/"BOTTOM"
              half labels, colour bars in the middle.
  2 scan      a bright line walks down all 64 rows with its row number.
  3 red / 4 green / 5 blue   solid fills at low intensity (dead pixels, colour order).
  6 gradient  hue across, brightness down (PWM depth, smoothness).
  7 text      sample text in the fonts the display uses.

What to look for
  * Border complete on all four sides -> rows/cols/chain are right.
  * Bottom half (rows 32-63) repeats the top half, "TOP" appears twice and the blue
    row-32 line is missing -> the E address line is not working: check the Bonnet's
    E jumper (soldered to pin 8 for 64-row panels).
  * Garbage, shifted or doubled columns -> wrong --led-gpio-mapping, or try
    --led-slowdown-gpio 1..4 (flicker too). Wrong colours -> --led-rgb-sequence.
  * Panel stays dark with FM6126A/FM6127 driver ICs -> try --led-panel-type=FM6126A.

  Once a setting works, put the same value into the renderer config (web UI or
  config.json "matrix" section); flag -> config field:
    --led-gpio-mapping -> hardware_mapping     --led-slowdown-gpio -> gpio_slowdown
    --led-rgb-sequence -> led_rgb_sequence     --led-panel-type    -> panel_type
    --led-pwm-bits     -> pwm_bits             --led-pwm-dither-bits -> pwm_dither_bits
    --led-multiplexing -> multiplexing         --led-row-addr-type -> row_address_type
    --led-scan-mode    -> scan_mode            --led-no-hardware-pulse -> disable_hardware_pulsing
    --led-brightness   -> display.brightness (max 70)

Exact command on the Pi (from the repository checkout; root is needed for GPIO):

    sudo python3 tools/panel_test.py --led-rows=64 --led-cols=128 --led-chain=1 \\
        --led-parallel=1 --led-gpio-mapping=adafruit-hat --led-slowdown-gpio=2 \\
        --led-brightness=50 --led-pwm-bits=7

  (use the venv python, e.g. /opt/flightwall/venv/bin/python, if the bindings were
  installed there; stop the renderer first: sudo systemctl stop flightwall-renderer)
  Show one pattern only: --pattern grid   (Ctrl+C to quit; the panel is cleared)

On a laptop (no matrix): write PNGs instead (scaled 6x with --scale 6):

    python tools/panel_test.py --emulator var/panel_test
"""

from __future__ import annotations

import argparse
import colorsys
import os
import signal
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

# Values the C++ library accepts (anything else makes it abort); keep in sync with flightwall/config.py
GPIO_MAPPINGS = ["regular", "adafruit-hat", "adafruit-hat-pwm", "regular-pi1", "classic", "classic-pi1",
                 "compute-module"]
PANEL_TYPES = ["", "FM6126A", "FM6127"]
RGB_SEQUENCES = ["RGB", "RBG", "GRB", "GBR", "BRG", "BGR"]
PATTERNS = ["grid", "scan", "red", "green", "blue", "gradient", "text"]
HARD_MAX_BRIGHTNESS = 70  # power budget (see flightwall.config.BRIGHTNESS_HARD_MAX)

_FONT_CACHE: dict[str, object] = {}


def _font(name: str = "4x6"):
    """Repo BDF font if available (crisp), else Pillow's built-in bitmap font."""
    if name in _FONT_CACHE:
        return _FONT_CACHE[name]
    f = None
    bdf = Path(__file__).resolve().parent.parent / "assets" / "fonts" / f"{name}.bdf"
    try:
        from PIL import BdfFontFile
        with bdf.open("rb") as fh:
            f = BdfFontFile.BdfFontFile(fh).to_imagefont()
    except Exception:
        try:
            f = ImageFont.load_default_imagefont()  # Pillow >= 10.1, bitmap
        except Exception:
            f = ImageFont.load_default()
    _FONT_CACHE[name] = f
    return f


def _label(d: ImageDraw.ImageDraw, xy, s: str, fill, font=None, anchor_right=False) -> None:
    font = font or _font()
    x, y = xy
    if anchor_right:
        x -= int(d.textlength(s, font=font))
    d.text((x, y), s, font=font, fill=fill)


def pattern_grid(img: Image.Image) -> None:
    w, h = img.size
    d = ImageDraw.Draw(img)
    white = (150, 150, 150)
    # colour bars (middle band)
    bars = [(150, 150, 150), (150, 150, 0), (0, 150, 150), (0, 150, 0),
            (150, 0, 150), (150, 0, 0), (0, 0, 150), (40, 40, 40)]
    bw = (w - 8 - 24) / len(bars)  # leave room for the R31/R32 labels
    for i, c in enumerate(bars):
        d.rectangle((8 + int(i * bw), 22, 8 + int((i + 1) * bw) - 1, 27), fill=c)
        d.rectangle((8 + int(i * bw), 36, 8 + int((i + 1) * bw) - 1, 41), fill=c)
    # marker rows: 0 red, 31 green, 32 blue, 63 yellow (drawn inside the border)
    d.line((1, 31, w - 2, 31), fill=(0, 140, 0))
    d.line((1, 32, w - 2, 32), fill=(0, 0, 200))
    # 1-px border around everything (row 0 red, row 63 yellow so they are distinct)
    d.line((0, 0, w - 1, 0), fill=(200, 0, 0))
    d.line((0, h - 1, w - 1, h - 1), fill=(200, 200, 0))
    d.line((0, 0, 0, h - 1), fill=white)
    d.line((w - 1, 0, w - 1, h - 1), fill=white)
    # column ticks every 8 px (longer every 32), at top and bottom
    for x in range(0, w, 8):
        ln = 4 if x % 32 == 0 else 2
        d.line((x, 1, x, ln), fill=white)
        d.line((x, h - 2, x, h - 1 - ln), fill=white)
    d.line((w - 1, 1, w - 1, 4), fill=white)
    # row ticks every 8 rows (longer every 16), left and right
    for y in range(0, h, 8):
        ln = 4 if y % 16 == 0 else 2
        d.line((1, y, ln, y), fill=white)
        d.line((w - 2, y, w - 1 - ln, y), fill=white)
    f = _font()
    for x in (32, 64, 96):
        _label(d, (x - 3, 5), str(x), (120, 120, 120), f)
    _label(d, (w - 2, 5), "127", (120, 120, 120), f, anchor_right=True)
    _label(d, (6, 5), "R0", (200, 0, 0), f)
    _label(d, (6, 13), "TOP r0-31", (160, 160, 160), f)
    _label(d, (w - 6, 25), "R31", (0, 170, 0), f, anchor_right=True)
    _label(d, (w - 6, 34), "R32", (60, 60, 255), f, anchor_right=True)
    _label(d, (6, 45), "BOTTOM r32-63", (160, 160, 160), f)
    _label(d, (6, 53), "R63", (200, 200, 0), f)
    _label(d, (w - 6, 53), f"{w}x{h}", (120, 120, 120), f, anchor_right=True)


def pattern_scan(img: Image.Image, t: float) -> None:
    w, h = img.size
    d = ImageDraw.Draw(img)
    row = int(t * 8) % h  # 8 rows per second
    d.line((0, row, w - 1, row), fill=(0, 180, 255) if row < 32 else (255, 140, 0))
    ty = row + 2 if row < h - 9 else row - 8
    _label(d, (w // 2 - 10, ty), f"row {row}", (180, 180, 180))
    d.line((0, 0, 0, h - 1), fill=(60, 60, 60))
    d.line((w - 1, 0, w - 1, h - 1), fill=(60, 60, 60))


def pattern_solid(img: Image.Image, color) -> None:
    img.paste(color, (0, 0, img.width, img.height))
    d = ImageDraw.Draw(img)
    _label(d, (2, 1), {(90, 0, 0): "RED", (0, 90, 0): "GREEN", (0, 0, 90): "BLUE"}.get(color, ""), (0, 0, 0))


def pattern_gradient(img: Image.Image) -> None:
    w, h = img.size
    hue = Image.new("RGB", (w, 1))
    hue.putdata([tuple(int(c * 255) for c in colorsys.hsv_to_rgb(x / w, 1, 1)) for x in range(w)])
    hue = hue.resize((w, h), Image.NEAREST)
    mask = Image.linear_gradient("L").rotate(180).resize((w, h))   # bright top -> dark bottom
    img.paste(hue, (0, 0), mask)


def pattern_text(img: Image.Image) -> None:
    d = ImageDraw.Draw(img)
    y = 1
    for name, color in (("6x10", (255, 176, 0)), ("5x7", (0, 200, 255)), ("4x6", (124, 255, 79))):
        _label(d, (2, y), "FlightWall test", color, _font(name))
        y += {"6x10": 11, "5x7": 9, "4x6": 7}[name]
    _label(d, (2, y + 2), "ZRH > LHR  FL350", (0, 200, 255), _font("7x13B"))
    _label(d, (2, 52), "Zurich Ä Ö Ü é ß", (200, 200, 200), _font("5x7"))


def render(name: str, size: tuple[int, int], t: float = 0.0) -> Image.Image:
    img = Image.new("RGB", size)
    if name == "grid":
        pattern_grid(img)
    elif name == "scan":
        pattern_scan(img, t)
    elif name == "red":
        pattern_solid(img, (90, 0, 0))
    elif name == "green":
        pattern_solid(img, (0, 90, 0))
    elif name == "blue":
        pattern_solid(img, (0, 0, 90))
    elif name == "gradient":
        pattern_gradient(img)
    elif name == "text":
        pattern_text(img)
    return img


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="FlightWall LED panel bring-up test")
    p.add_argument("--led-rows", type=int, default=64)
    p.add_argument("--led-cols", type=int, default=128)
    p.add_argument("--led-chain", type=int, default=1)
    p.add_argument("--led-parallel", type=int, default=1)
    p.add_argument("--led-gpio-mapping", default="adafruit-hat", choices=GPIO_MAPPINGS)
    p.add_argument("--led-slowdown-gpio", type=int, default=2)
    p.add_argument("--led-brightness", type=int, default=50, help=f"percent, capped at {HARD_MAX_BRIGHTNESS}")
    p.add_argument("--led-pwm-bits", type=int, default=7)
    p.add_argument("--led-pwm-lsb-nanoseconds", type=int, default=130)
    p.add_argument("--led-limit-refresh", type=int, default=0, help="Hz, 0 = unlimited")
    p.add_argument("--led-panel-type", default="", type=str.upper, choices=PANEL_TYPES,
                   help="FM6126A or FM6127 (leave empty unless needed)")
    p.add_argument("--led-multiplexing", type=int, default=0, choices=range(0, 25), metavar="0..24")
    p.add_argument("--led-row-addr-type", type=int, default=0, choices=range(0, 6), metavar="0..5")
    p.add_argument("--led-scan-mode", type=int, default=0, choices=(0, 1))
    p.add_argument("--led-rgb-sequence", default="RGB", type=str.upper, choices=RGB_SEQUENCES)
    p.add_argument("--led-pwm-dither-bits", type=int, default=0, choices=(0, 1, 2))
    p.add_argument("--led-no-hardware-pulse", action="store_true")
    p.add_argument("--led-show-refresh", action="store_true")
    p.add_argument("--pattern", choices=PATTERNS, help="show only this pattern")
    p.add_argument("--seconds", type=float, default=6.0, help="seconds per pattern when cycling")
    p.add_argument("--emulator", metavar="DIR", help="no matrix: write PNGs of all patterns to DIR")
    p.add_argument("--scale", type=int, default=1, help="PNG scale factor for --emulator")
    return p


def run_emulator(args) -> int:
    out = Path(args.emulator)
    out.mkdir(parents=True, exist_ok=True)
    size = (args.led_cols * args.led_chain, args.led_rows * args.led_parallel)
    for name in ([args.pattern] if args.pattern else PATTERNS):
        img = render(name, size, t=4.0)
        if args.scale > 1:
            img = img.resize((size[0] * args.scale, size[1] * args.scale), Image.NEAREST)
        path = out / f"panel_test_{name}.png"
        img.save(path)
        print(path)
    return 0


def run_matrix(args) -> int:
    try:
        from rgbmatrix import RGBMatrix, RGBMatrixOptions
    except ImportError:
        print("rgbmatrix bindings not found. Install hzeller/rpi-rgb-led-matrix Python bindings, "
              "or use --emulator DIR.", file=sys.stderr)
        return 2
    o = RGBMatrixOptions()
    o.rows, o.cols = args.led_rows, args.led_cols
    o.chain_length, o.parallel = args.led_chain, args.led_parallel
    o.hardware_mapping = args.led_gpio_mapping
    o.gpio_slowdown = args.led_slowdown_gpio
    o.brightness = max(1, min(HARD_MAX_BRIGHTNESS, args.led_brightness))
    o.pwm_bits = args.led_pwm_bits
    o.pwm_lsb_nanoseconds = args.led_pwm_lsb_nanoseconds
    o.limit_refresh_rate_hz = args.led_limit_refresh
    if args.led_panel_type:
        o.panel_type = args.led_panel_type
    o.multiplexing = args.led_multiplexing
    o.row_address_type = args.led_row_addr_type
    o.scan_mode = args.led_scan_mode
    o.led_rgb_sequence = args.led_rgb_sequence
    if hasattr(o, "pwm_dither_bits"):
        o.pwm_dither_bits = args.led_pwm_dither_bits
    if hasattr(o, "disable_hardware_pulsing"):
        o.disable_hardware_pulsing = bool(args.led_no_hardware_pulse)
    o.show_refresh_rate = 1 if args.led_show_refresh else 0
    if hasattr(o, "drop_privileges"):
        o.drop_privileges = False
    matrix = RGBMatrix(options=o)
    canvas = matrix.CreateFrameCanvas()
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    names = [args.pattern] if args.pattern else PATTERNS
    print(f"Showing {', '.join(names)} on {matrix.width}x{matrix.height}, brightness {o.brightness}%. Ctrl+C quits.")
    t0 = time.monotonic()
    last = None
    try:
        while not stop["flag"]:
            t = time.monotonic() - t0
            name = names[int(t / args.seconds) % len(names)]
            if name != last:
                print(f"  pattern: {name}")
                last = name
            img = render(name, (matrix.width, matrix.height), t)
            canvas.SetImage(img)
            canvas = matrix.SwapOnVSync(canvas)
            time.sleep(0.03)
    except KeyboardInterrupt:
        pass
    finally:
        matrix.Clear()
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.emulator:
        return run_emulator(args)
    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0:
        print("note: GPIO access usually needs root (sudo).", file=sys.stderr)
    return run_matrix(args)


if __name__ == "__main__":
    sys.exit(main())
