# COTYK Android launcher artwork

## Verified source

- Source: the desktop center repository `kimi-mobile-macos.git`,
  `packaging/icon.icns` at `0e113d49264fbfaa5bb62a21f1de6e81bd71c4e5` (1.1.3).
- Artwork update: `46f3d00`, 2026-11-17, “图标抠图重制：去展示背景、圆角透明”.
- The desktop build's `macOS.iconFile` actually references that ICNS. The older
  sibling `packaging/icon.iconset/*` and runtime `src/main/resources/icon.png`
  are **not** the updated artwork.
- Original ICNS SHA-256:
  `8999f21c8e466df61454e7ab9579c7aa3a530698165b71457d21e43eba49bc91`.
- `cotyk-icon-source.png` is its largest 1024×1024 RGBA representation, extracted
  without repainting or adding a canvas. SHA-256:
  `09294534d48c39e0206d777cbbc4d7f63930d19a8a016872edb353ded00b4e6b`.

## Reproduce (from the worktree root)

Requires Python 3 and Pillow:

```sh
python3 -I app/tools/generate_launcher_icons.py
python3 -I app/tools/check_launcher_icons.py
```

The generator writes 48/72/96/144/192px mipmap resources. A 2dp transparent optical
inset separates the brand's rounded square from the launcher canvas. The brand
artwork's own dark surface remains; there is no presentation background outside it.

The adaptive foreground is a 108dp layer rasterized at 4× with the rounded-square
mark centered at 46dp (`sqrt(2) * 46 < 66`, so even its corners remain within the
guaranteed safe circle). Its outer margin is transparent. The background drawable
is fully transparent. Both ordinary and round
adaptive resources use this same pair. No monochrome layer is provided: reusing the
full-color square as a monochrome alpha mask would tint an entire square rather
than the C mark.

## Acceptance boundaries

Pixel checks verify source identity, density sizes, genuine transparency, transparent
outer edges and adaptive safe placement. These do not replace checking launcher
rendering and cached icons on a physical Android device.
