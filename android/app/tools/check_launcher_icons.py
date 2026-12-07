#!/usr/bin/env python3
"""Check launcher resource identity, dimensions and transparent safe margins."""
import hashlib
import math
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image

APP = Path(__file__).resolve().parents[1]
RES = APP / "src/main/res"
A = "{http://schemas.android.com/apk/res/android}"
EXPECTED_SOURCE_SHA = "09294534d48c39e0206d777cbbc4d7f63930d19a8a016872edb353ded00b4e6b"
DENSITIES = {"mdpi": 48, "hdpi": 72, "xhdpi": 96, "xxhdpi": 144, "xxxhdpi": 192}
source_path = APP / "branding/cotyk-icon-source.png"
assert hashlib.sha256(source_path.read_bytes()).hexdigest() == EXPECTED_SOURCE_SHA
with Image.open(source_path) as image:
    source = image.convert("RGBA")

for density, size in DENSITIES.items():
    path = RES / f"mipmap-{density}/ic_launcher.png"
    with Image.open(path) as image:
        assert image.mode == "RGBA" and image.size == (size, size), path
        alpha = image.getchannel("A")
        assert alpha.getextrema() == (0, 255), path
        inset = round(size / 24)
        expected = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        expected.paste(source.resize((size - 2 * inset,) * 2, Image.Resampling.LANCZOS),
                       (inset, inset))
        assert image.tobytes() == expected.tobytes(), f"Wrong source or density: {path}"
        for edge in [(0, 0, size, 1), (0, size - 1, size, size),
                     (0, 0, 1, size), (size - 1, 0, size, size)]:
            assert alpha.crop(edge).getextrema() == (0, 0), f"Opaque presentation border: {path}"
        print(f"PASS {density}: {size}x{size}, alpha 0..255, transparent outer edge")

with Image.open(RES / "drawable-nodpi/cotyk_launcher_foreground.png") as image:
    assert image.mode == "RGBA" and image.size == (432, 432)
    alpha = image.getchannel("A")
    assert alpha.getextrema() == (0, 255)
    expected = Image.new("RGBA", (432, 432), (0, 0, 0, 0))
    expected.paste(source.resize((184, 184), Image.Resampling.LANCZOS), (124, 124))
    assert image.tobytes() == expected.tobytes(), "Adaptive artwork must use the same source"
    for y in range(image.height):
        for x in range(image.width):
            if alpha.getpixel((x, y)) > 0:
                assert math.hypot(x + 0.5 - 216, y + 0.5 - 216) <= 132, \
                    "Artwork escapes the 66dp adaptive safe circle"
    print(f"PASS adaptive foreground: {alpha.getbbox()}, transparent margin, inside safe circle")

background = ET.parse(RES / "drawable/ic_launcher_background.xml").getroot()
assert background.tag == "shape"
assert background.find("solid").get(A + "color") == "@android:color/transparent"
foreground = ET.parse(RES / "drawable/ic_launcher_foreground.xml").getroot()
assert foreground.tag == "bitmap"
assert foreground.get(A + "src") == "@drawable/cotyk_launcher_foreground"
for name in ["ic_launcher", "ic_launcher_round"]:
    root = ET.parse(RES / f"mipmap-anydpi-v26/{name}.xml").getroot()
    assert root.find("foreground").get(A + "drawable") == "@drawable/ic_launcher_foreground"
    assert root.find("background").get(A + "drawable") == "@drawable/ic_launcher_background"
    assert root.find("monochrome") is None, "Do not tint the whole square as a monochrome logo"
print("PASS both adaptive resources: new foreground, fully transparent background, no old K")
