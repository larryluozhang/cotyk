#!/usr/bin/env python3
"""Generate Android launcher resources from the verified desktop ICNS master.

Requires Pillow. Run with `python3 -I` from the worktree; all output is under app/.
The artwork keeps its own rounded-square surface. No presentation canvas or
additional adaptive background is added.
"""
import argparse
import hashlib
from pathlib import Path

from PIL import Image

APP = Path(__file__).resolve().parents[1]
DENSITIES = {"mdpi": 48, "hdpi": 72, "xhdpi": 96, "xxhdpi": 144, "xxxhdpi": 192}
DESKTOP_ICNS_SHA256 = "8999f21c8e466df61454e7ab9579c7aa3a530698165b71457d21e43eba49bc91"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desktop-icns", type=Path,
                        help="Import the verified desktop packaging/icon.icns; optional after import")
    args = parser.parse_args()
    source_path = APP / "branding/cotyk-icon-source.png"
    if args.desktop_icns:
        digest = hashlib.sha256(args.desktop_icns.read_bytes()).hexdigest()
        if digest != DESKTOP_ICNS_SHA256:
            raise ValueError("Desktop artwork differs from the reviewed master; verify provenance first")
        with Image.open(args.desktop_icns) as image:
            # Pillow selects the largest (1024x1024) representation by default.
            image.load()
            source = image.convert("RGBA")
        source_path.parent.mkdir(parents=True, exist_ok=True)
        source.save(source_path)
    else:
        with Image.open(source_path) as image:
            source = image.convert("RGBA")

    if source.size != (1024, 1024) or source.getchannel("A").getextrema() != (0, 255):
        raise ValueError("Expected 1024px artwork with genuine transparent rounded corners")
    for density, size in DENSITIES.items():
        target = APP / f"src/main/res/mipmap-{density}/ic_launcher.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        # A 2dp transparent optical inset keeps the rounded-square artwork separate
        # from a launcher's own canvas; never flatten against a presentation color.
        inset = round(size / 24)
        icon = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        mark = source.resize((size - 2 * inset, size - 2 * inset), Image.Resampling.LANCZOS)
        icon.paste(mark, (inset, inset))
        icon.save(target)
        print(f"{density}: {size}x{size}, transparent inset={inset}px")

    # The adaptive layer is 108dp. Its 46dp rounded-square mark fits entirely
    # inside the guaranteed 66dp safe circle (sqrt(2) * 46 < 66).
    viewport_px, artwork_px = 432, 184
    foreground = Image.new("RGBA", (viewport_px, viewport_px), (0, 0, 0, 0))
    mark = source.resize((artwork_px, artwork_px), Image.Resampling.LANCZOS)
    offset = (viewport_px - artwork_px) // 2
    foreground.paste(mark, (offset, offset))
    target = APP / "src/main/res/drawable-nodpi/cotyk_launcher_foreground.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    foreground.save(target)
    print(f"adaptive: {viewport_px}x{viewport_px}, artwork={artwork_px}px, transparent margin={offset}px")
    print(f"source sha256={hashlib.sha256(source_path.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
