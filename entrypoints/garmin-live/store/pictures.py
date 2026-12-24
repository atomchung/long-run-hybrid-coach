#!/usr/bin/env python3
"""Draw PacePal Run's store pictures: cover, hero and five screenshots, into this folder.

    python3 entrypoints/garmin-live/store/pictures.py

faces/ holds the field's own screens, cut from simulator captures of the demo on a Forerunner 570
47 mm (`check_devices.py --shots`; the recap pages from a copy whose resources-zht holds the English
texts). They are set in the watch body from the Connect IQ SDK. The five screenshots are five
kilometres of one trail. Needs Google Chrome and ImageMagick.
"""

import base64
import math
from pathlib import Path
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
SPRITES = HERE.parent / "resources" / "drawables" / "sprites"
DEVICE = Path.home() / "Library/Application Support/Garmin/ConnectIQ/Devices/fr57047mm/device.png"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SKY, FAR, HILL, ROAD, INK, SOFT, CORAL = "#FFE3CB", "#F6C5A3", "#E9A07C", "#5A4038", "#2B1E1A", "#7A5648", "#E8503F"
# The body's picture, and its screen's middle and radius.
BODY_W, BODY_H, BODY_X, BODY_Y, BODY_R = 755, 840, 381, 417, 227
SIDE = 900
ids = 0


def uri(data: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(data).decode()


def body() -> str:
    """The SDK's watch without the white ground it stands on."""
    return uri(subprocess.run(
        ["magick", str(DEVICE), "-alpha", "set", "-bordercolor", "white", "-border", "1", "-fuzz", "8%", "-fill", "none",
         "-draw", "alpha 0,0 floodfill", "-shave", "1x1", "-channel", "A", "-blur", "0x0.7", "-level", "50%,100%",
         "+channel", "png:-"], check=True, capture_output=True).stdout)


BODY = body()


def watch(x, y, r, face, plain=False):
    """A watch whose screen has its middle at x, y and radius r; plain hides the maker's name."""
    global ids
    ids += 1
    k = r / BODY_R
    name = (f'<path d="M{-66 * k},{239 * k} A{248 * k},{248 * k} 0 0 0 {66 * k},{239 * k}" transform="translate({x},{y})" '
            f'fill="none" stroke="#3A3A3B" stroke-width="{25 * k}"/>') if plain else ""
    return (f'<g filter="url(#drop)"><image href="{BODY}" x="{x - BODY_X * k}" y="{y - BODY_Y * k}" width="{BODY_W * k}" height="{BODY_H * k}"/></g>{name}'
            f'<clipPath id="c{ids}"><circle cx="{x}" cy="{y}" r="{r}"/></clipPath><circle cx="{x}" cy="{y}" r="{r + 1}" fill="#000"/>'
            f'<image clip-path="url(#c{ids})" href="{uri((HERE / "faces" / f"{face}.png").read_bytes())}" x="{x - r}" y="{y - r}" width="{2 * r}" height="{2 * r}"/>')


def say(text, x, y, size, weight=800, fill=INK, anchor="middle"):
    return (f'<text x="{x}" y="{y}" font-family="Avenir Next Condensed, PingFang TC" font-weight="{weight}" font-size="{size}" '
            f'fill="{fill}" text-anchor="{anchor}">{text}</text>')


def label(top, low, x, y):
    return say(top, x, y, 44) + say(low, x, y + 40, 33, 600, SOFT)


def trail(x0, w, h, ground):
    """The part of the trail that starts at x0: two ranges of hills and the road."""
    def ridge(f, fill):
        points = " ".join(f"L{x},{f(x + x0):.1f}" for x in range(-10, w + 11, 10))
        return f'<path d="M-10,{h} {points} L{w + 10},{h} Z" fill="{fill}"/>'
    out = ridge(lambda x: ground - 120 - 60 * math.sin(x / 260) - 26 * math.sin(x / 90), FAR)
    out += ridge(lambda x: ground - 46 - 30 * math.sin(x / 170 + 1) - 12 * math.sin(x / 61), HILL)
    out += f'<rect y="{ground}" width="{w}" height="{h - ground}" fill="{ROAD}"/>'
    first = -(x0 % 120)
    return out + "".join(f'<rect x="{x}" y="{ground + (h - ground) * .55}" width="64" height="7" rx="3" fill="{SKY}" opacity=".75"/>' for x in range(first, w, 120))


def flag(x, ground, km):
    return (f'<path d="M{x},{ground} v-96" stroke="{INK}" stroke-width="6"/><path d="M{x},{ground - 98} h66 l-15,21 l15,21 h-66 Z" fill="{CORAL}" stroke="{INK}" stroke-width="5" stroke-linejoin="round"/>'
            + say(f"{km}", x + 25, ground - 64, 34, 800, "#FFF6EA"))


def mascot(name, x, ground, k):
    """A sprite of the field standing on the road, x its middle."""
    ride = name.split("_")[0] in ("scooter", "boxcar", "cape")
    w, h, middle, feet = (256, 146, 140, 116) if ride else (159, 136, 108, 125)
    return f'<image href="{uri((SPRITES / f"{name}.png").read_bytes())}" x="{x - middle * k}" y="{ground - feet * k}" width="{w * k}" height="{h * k}"/>'


def draw(name, w, h, inside, shot=False):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}"><defs><filter id="drop" x="-30%" y="-30%" width="160%" height="160%">'
           f'<feDropShadow dx="0" dy="12" stdDeviation="14" flood-color="#5A2A18" flood-opacity=".35"/></filter></defs><rect width="{w}" height="{h}" fill="{SKY}"/>{inside}</svg>')
    out = HERE / f"{name}.png"
    with tempfile.TemporaryDirectory() as folder:
        page = Path(folder) / "page.svg"
        page.write_text(svg, encoding="utf-8")
        subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
                        f"--user-data-dir={folder}/chrome", f"--window-size={w},{h}", f"--screenshot={out}", page.as_uri()],
                       check=True, capture_output=True)
    # Garmin takes at most 150 KB for a screenshot.
    colours = ["+dither", "-colors", "255"] if shot else []
    subprocess.run(["magick", str(out), *colours, "-strip", f"{'PNG8' if shot else 'PNG24'}:{out}"], check=True)
    print(out.name, out.stat().st_size)


def shot(number, name, title, low, inside, ground=800):
    draw(f"shot_{number}_{name}", SIDE, SIDE, trail((number - 1) * SIDE, SIDE, SIDE, ground) + inside
         + say(title, SIDE / 2, 100, 78) + say(low, SIDE / 2, 152, 38, 600, SOFT), shot=True)


def pointer(text, x, y, start, to, anchor):
    """A label beside the watch and a line from it to what it names."""
    line = f"M{start},{y} H{to}"
    return (f'<path d="{line}" stroke="{SKY}" stroke-width="10"/><path d="{line}" stroke="{CORAL}" stroke-width="5"/>'
            f'<circle cx="{to}" cy="{y}" r="8" fill="{CORAL}" stroke="{SKY}" stroke-width="3"/>' + say(text, x, y + 13, 38, anchor=anchor))


def main():
    draw("cover_500", 500, 500, trail(200, 500, 500, 430) + watch(250, 250, 178, "easy", plain=True))
    for name, first, second in (("hero_1440x720", "Your whole run on one screen,", "and a monster to run it with."),
                                ("hero_zht_1440x720", "一整趟都在同一個畫面，", "還有小怪陪你跑。")):
        draw(name, 1440, 720, trail(0, 1440, 720, 610) + say("PacePal Run", 64, 190, 122, anchor="start")
             + say(first, 68, 264, 50, 600, SOFT, "start") + say(second, 68, 324, 50, 600, SOFT, "start")
             + mascot("run_p1", 330, 616, 1.75) + flag(560, 612, 5)
             + watch(1304, 355, 100, "cape") + watch(960, 355, 196, "easy"))
    shot(1, "wear", "Run with a tiny monster", "It keeps your pace, all the way", mascot("run_p1", 95, 806, 1.15) + flag(805, 802, 1) + watch(450, 590, 211, "easy"))
    shot(2, "screen", "All you need, one screen", "Heart rate, pace, time and distance at a glance",
         flag(60, 802, 2) + watch(450, 540, 190, "scooter") + pointer("Target", 890, 384, 772, 540, "end")
         + pointer("Heart rate", 12, 455, 180, 336, "start") + pointer("Pace", 12, 526, 94, 304, "start") + pointer("Distance", 890, 526, 742, 594, "end"))
    shot(3, "speed", "Speed up, it gears up", "Faster than your own usual pace",
         watch(156, 415, 110, "scooter") + watch(450, 415, 110, "car") + watch(744, 415, 110, "cape")
         + mascot("scooter_1", 156, 806, 1.0) + mascot("boxcar_1", 440, 806, 1.0) + mascot("cape_1", 740, 790, 1.0)
         + say("A bit faster", 156, 672, 42) + say("Faster", 450, 672, 42) + say("Flying", 744, 672, 42))
    shot(4, "recap", "Stop, see how it went", "A short recap on the watch, with one thing to try",
         watch(232, 432, 134, "fast") + watch(668, 432, 134, "reps") + label("A steady run", "both halves compared", 232, 735) + label("Reps", "every rep’s pace", 668, 735) + flag(425, 832, 4), ground=830)
    shot(5, "target", "Hit your workout target", "The arc shows the range your step asks for",
         watch(232, 432, 134, "scooter") + watch(668, 432, 134, "done") + label("On target", "pace or heart rate", 232, 735) + label("Workout done", "in a Coach workout", 668, 735) + flag(425, 832, 5), ground=830)


if __name__ == "__main__":
    main()
