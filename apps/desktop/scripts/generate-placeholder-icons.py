#!/usr/bin/env python3
"""Generate placeholder app icons when src-tauri/icons/ is missing files.

The real icons are binary files that are not committed to git, but a
Tauri build needs them even with ``--no-bundle``:

* Windows: tauri-build hard-fails when the ``.ico`` named in
  ``bundle.icon`` does not exist (it embeds it as a resource).
* Linux/macOS: ``tauri::generate_context!()`` embeds the first ``.png``
  in ``bundle.icon`` as the default window icon and panics when the
  file is missing; that PNG must be RGBA.

CI runs this script before building so a fresh checkout compiles
without the committed icons. Only missing files are written, so real
icons placed in ``src-tauri/icons/`` are never overwritten (pass
``--force`` to regenerate everything). Standard library only.

Usage: generate-placeholder-icons.py [--force] [icons-dir]
"""

import struct
import sys
import zlib
from pathlib import Path

BACKGROUND = (16, 20, 24, 255)      # #101418, matches frontend/index.html
FOREGROUND = (94, 234, 212, 255)    # teal play triangle


def _pixel(x, y, size):
    """Play-triangle glyph centred on a dark background."""
    # Triangle vertices in unit space: (0.36, 0.28), (0.36, 0.72), (0.72, 0.5)
    u = (x + 0.5) / size
    v = (y + 0.5) / size
    if 0.36 <= u <= 0.72:
        half_height = 0.22 * (0.72 - u) / 0.36
        if abs(v - 0.5) <= half_height:
            return FOREGROUND
    return BACKGROUND


def png_bytes(size):
    """Encode a square RGBA PNG (colour type 6, 8-bit) of `size` px."""
    raw = bytearray()
    for y in range(size):
        raw.append(0)  # filter: none
        for x in range(size):
            raw.extend(_pixel(x, y, size))

    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


def ico_bytes():
    """Multi-size ICO with PNG-compressed entries (Vista and later)."""
    sizes = [16, 24, 32, 48, 64, 128, 256]
    images = [png_bytes(size) for size in sizes]
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = len(header) + 16 * len(sizes)
    entries = bytearray()
    for size, image in zip(sizes, images):
        entries.extend(
            struct.pack(
                "<BBBBHHII",
                0 if size == 256 else size,  # width (0 means 256)
                0 if size == 256 else size,  # height
                0,                           # palette colours
                0,                           # reserved
                1,                           # colour planes
                32,                          # bits per pixel
                len(image),
                offset,
            )
        )
        offset += len(image)
    return header + bytes(entries) + b"".join(images)


def icns_bytes():
    """ICNS with PNG chunks: ic07=128, ic08=256, ic09=512, ic10=1024."""
    chunks = [(b"ic07", 128), (b"ic08", 256), (b"ic09", 512), (b"ic10", 1024)]
    body = bytearray()
    for tag, size in chunks:
        image = png_bytes(size)
        body.extend(tag + struct.pack(">I", len(image) + 8) + image)
    return b"icns" + struct.pack(">I", len(body) + 8) + bytes(body)


def main(argv):
    force = "--force" in argv
    positional = [arg for arg in argv if not arg.startswith("--")]
    if positional:
        icons_dir = Path(positional[0])
    else:
        icons_dir = Path(__file__).resolve().parent.parent / "src-tauri" / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)

    # Every path tauri.conf.json references (bundle.icon + NSIS icons),
    # plus icon.png, the conventional source/fallback icon.
    wanted = {
        "32x32.png": lambda: png_bytes(32),
        "128x128.png": lambda: png_bytes(128),
        "128x128@2x.png": lambda: png_bytes(256),
        "icon.png": lambda: png_bytes(512),
        "icon.ico": ico_bytes,
        "icon.icns": icns_bytes,
    }
    for name, make in wanted.items():
        path = icons_dir / name
        if path.exists() and not force:
            print(f"keep    {path} (already present)")
            continue
        path.write_bytes(make())
        print(f"created {path} ({path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
