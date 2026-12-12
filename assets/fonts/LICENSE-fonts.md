# Bundled bitmap fonts

All `*.bdf` files in this folder were copied unmodified from
<https://github.com/hzeller/rpi-rgb-led-matrix/tree/master/fonts> (December 2026).

| File(s) | Origin | Licence |
|---|---|---|
| `4x6.bdf`, `5x7.bdf`, `5x8.bdf`, `6x9.bdf`, `6x10.bdf`, `6x12.bdf`, `6x13.bdf`, `6x13B.bdf`, `7x13.bdf`, `7x13B.bdf`, `7x14B.bdf`, `8x13B.bdf`, `9x15B.bdf`, `10x20.bdf` | X11 "misc-fixed" Unicode fonts maintained by Markus Kuhn (see `README-misc-fixed.txt`, copied from the upstream `fonts/README`) | **Public domain.** Each file carries `COPYRIGHT "Public domain font. Share and enjoy."`; hzeller's `fonts/README.md`: "Fonts in this directory (except tom-thumb.bdf) are public domain". |
| `tom-thumb.bdf` | "Tom Thumb" 3x5 font by Robey Pointer, <https://robey.lag.net/2010/01/23/tiny-monospace-font.html> | **MIT licence** (per hzeller's `fonts/README.md`, linking <http://vt100.tarunz.org/LICENSE>; the BDF carries `COPYRIGHT "MIT"`). |

Deliberately **not** bundled from the upstream folder: `helvR12.bdf` (Adobe/DEC copyright
notice), `clR6x12.bdf` (copyright notice by Dale Schumacher / Robert Brady without a clear
licence statement) and `texgyre-27.bdf` (derived from TeX Gyre, GUST font licence) –
we do not need them and their terms are less clear-cut.

## MIT licence text (tom-thumb.bdf)

Note: the upstream README calls the font MIT-licensed but its link
(<http://vt100.tarunz.org/LICENSE>) actually serves a BSD-3-style licence of the vt100
project (Brian J. Swetland et al.). Both are permissive and only require keeping the
attribution/licence notice, which this file does. Standard MIT text, author Robey Pointer:

```
Copyright (c) Robey Pointer

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```

## How the renderer uses them

`flightwall/render/fonts.py` converts each BDF once with Pillow's `BdfFontFile` into
`.pil`/`.pbm` files in the cache directory and renders them without antialiasing.
Pillow keeps the Latin-1 range (U+0000–U+00FF); other characters are transliterated
(e.g. `Ł` → `L`, `–` → `-`).

## Modifications

The BDF files are subset to the characters FlightWall can display (ASCII, Latin-1, Latin Extended-A, punctuation, currency, arrows) with `tools/subset_fonts.py`. Glyph data is otherwise unchanged.
