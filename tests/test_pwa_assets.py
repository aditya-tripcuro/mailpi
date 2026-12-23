"""Stdlib-only checks for the PWA icon set and offline page.

No Pillow / third-party dependency is required to run these tests: PNG
dimensions are read directly from the IHDR chunk, and the SVG/HTML checks
are plain text inspection. Reviewers can run this file with nothing beyond
the project's existing dev dependencies.
"""

import re
import struct
from pathlib import Path

REPO_ROOT = Path(__file__).parents[1]
ICONS_DIR = REPO_ROOT / "mailpi" / "static" / "icons"
OFFLINE_HTML = REPO_ROOT / "mailpi" / "static" / "offline.html"
ICON_SVG = ICONS_DIR / "icon.svg"

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# (filename, width, height)
ICON_PNGS = [
    ("icon-192.png", 192, 192),
    ("icon-512.png", 512, 512),
    ("icon-maskable-192.png", 192, 192),
    ("icon-maskable-512.png", 512, 512),
    ("apple-touch-icon.png", 180, 180),
    ("favicon-32.png", 32, 32),
]


def test_icon_pngs_valid_and_sized():
    for name, width, height in ICON_PNGS:
        path = ICONS_DIR / name
        data = path.read_bytes()
        assert data[:8] == PNG_MAGIC, f"{name}: missing PNG magic header"
        # IHDR chunk: 4-byte length, 4-byte type "IHDR", then 4-byte width,
        # 4-byte height, both big-endian, starting at byte offset 16.
        ihdr_width, ihdr_height = struct.unpack(">II", data[16:24])
        assert (ihdr_width, ihdr_height) == (width, height), (
            f"{name}: expected {width}x{height}, got {ihdr_width}x{ihdr_height}"
        )


def test_offline_page_self_contained():
    html = OFFLINE_HTML.read_text(encoding="utf-8")

    assert "lang=" in html
    assert "<title>" in html

    # No external resource references in any src= / href= attribute.
    resource_refs = re.findall(r'(?:src|href)\s*=\s*["\']([^"\']*)["\']', html, re.IGNORECASE)
    for ref in resource_refs:
        assert not ref.lower().startswith("http://"), f"external http:// reference found: {ref}"
        assert not ref.lower().startswith("https://"), f"external https:// reference found: {ref}"

    assert "<script" not in html.lower()


def test_icon_svg_exists():
    svg = ICON_SVG.read_text(encoding="utf-8")
    assert svg.strip() != ""

    stripped = svg.strip()
    stripped = re.sub(r"^<\?xml[^?]*\?>\s*", "", stripped)
    assert stripped.lstrip().startswith("<svg")
