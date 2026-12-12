"""Build a local gallery of airline logos as the panel would show them.

Downloads each airline's logo once (same source and processing as the device),
then writes var/logo_gallery/index.html with the original next to the 16×16
panel version (scaled up, pixelated). Everything stays in the gitignored var/.

    python tools/logo_gallery.py            # all airlines in assets/airlines.csv
    python tools/logo_gallery.py --limit 50
"""

from __future__ import annotations

import argparse
import base64
import csv
import html
import io
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from flightwall.data.http import USER_AGENT  # noqa: E402
from flightwall.data.logo_sprites import ALIASES, sprite  # noqa: E402
from flightwall.data.logos import open_png_safe, process_logo  # noqa: E402

OUT = ROOT / "var" / "logo_gallery"
RAW = OUT / "raw"
URL = "https://pics.avs.io/al_square/64/64/{code}.png"


def airlines() -> list[dict]:
    with open(ROOT / "assets" / "airlines.csv", encoding="utf-8") as f:
        rows = [l for l in f if not l.startswith("#")]
    seen, out = set(), []
    for r in csv.DictReader(rows):
        code = (r.get("iata") or "").strip().upper()
        if len(code) == 2 and code.isalnum() and code not in seen:
            seen.add(code)
            out.append({"code": code, "icao": r.get("icao", ""), "name": r.get("name", ""),
                        "country": r.get("country", "")})
    return sorted(out, key=lambda a: a["name"].lower())


def fetch(session: requests.Session, code: str) -> bytes | None:
    f = RAW / f"{code}.png"
    if f.exists():
        return f.read_bytes() or None
    try:
        r = session.get(URL.format(code=code), timeout=15)
        data = r.content if r.ok and r.headers.get("content-type", "").startswith("image/png") else b""
    except requests.RequestException:
        return None  # transient: not cached, retried next run
    f.write_bytes(data[:256_000])
    time.sleep(0.2)  # be gentle with the CDN
    return data or None


def png_b64(img) -> str:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    RAW.mkdir(parents=True, exist_ok=True)
    al = airlines()[: args.limit or None]
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    with ThreadPoolExecutor(4) as ex:
        raws = list(ex.map(lambda a: fetch(s, ALIASES.get(a["code"], a["code"])), al))

    cards, have, none_ = [], 0, 0
    for a, raw in zip(al, raws):
        orig = panel = ""
        if raw:
            try:
                im = open_png_safe(raw)
                orig = png_b64(im)
                p = process_logo(im, 16)
                if p is not None:
                    panel = png_b64(p)
            except Exception:  # rejected / broken image
                pass
        hand = sprite(ALIASES.get(a["code"], a["code"]), 16)
        if hand is not None:
            panel = png_b64(hand)
            a["name"] += " (hand-drawn)" if a["code"] not in ALIASES else f" (uses {ALIASES[a['code']]} logo)"
        have += bool(panel)
        none_ += not panel
        cards.append(
            f'<div class="c{"" if panel else " none"}">'
            f'<div class="imgs">{f"<img class=o src=data:image/png;base64,{orig}>" if orig else "<span class=o></span>"}'
            f'{f"<img class=p src=data:image/png;base64,{panel}>" if panel else "<span class=p>no logo</span>"}</div>'
            f'<b>{html.escape(a["code"])}</b> <span class=n>{html.escape(a["name"])}</span>'
            f'<div class=m>{html.escape(a["icao"])} · {html.escape(a["country"])}</div></div>')

    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>FlightWall airline logos</title>
<style>
body{{background:#0b0d10;color:#ddd;font:13px system-ui,sans-serif;margin:16px}}
h1{{font-size:18px;color:#ffb000}} .s{{color:#999;margin-bottom:12px}}
input{{background:#16191e;color:#eee;border:1px solid #333;padding:6px 10px;width:260px;border-radius:6px}}
label{{margin-left:12px;color:#aaa}}
.g{{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:8px;margin-top:12px}}
.c{{background:#14171c;border:1px solid #23272e;border-radius:8px;padding:8px}}
.imgs{{display:flex;gap:8px;align-items:center;margin-bottom:6px}}
.o{{width:48px;height:48px;background:#fff;border-radius:4px;display:inline-block}}
.p{{width:96px;height:96px;image-rendering:pixelated;background:#000;display:inline-flex;align-items:center;justify-content:center;color:#555;font-size:11px}}
.n{{color:#ccc}} .m{{color:#777;font-size:11px}} b{{color:#ffb000}}
.hide-none .none{{display:none}}
</style></head><body>
<h1>FlightWall airline logos</h1>
<div class=s>{len(al)} airlines · {have} with a panel logo · {none_} without (they show the coloured code badge). Left: original from the logo server · right: the 16×16 version on the LED panel, scaled up.</div>
<input id=q placeholder="Search name or code…"><label><input type=checkbox id=h> hide airlines without logo</label>
<div class=g id=g>{''.join(cards)}</div>
<script>
const q=document.getElementById('q'),g=document.getElementById('g'),h=document.getElementById('h');
q.oninput=()=>{{const t=q.value.toLowerCase();for(const c of g.children)c.style.display=c.textContent.toLowerCase().includes(t)?'':'none';}};
h.onchange=()=>g.classList.toggle('hide-none',h.checked);
</script></body></html>"""
    (OUT / "index.html").write_text(page, encoding="utf-8")
    print(f"{len(al)} airlines, {have} with logo, {none_} without -> {OUT / 'index.html'}")


if __name__ == "__main__":
    main()
