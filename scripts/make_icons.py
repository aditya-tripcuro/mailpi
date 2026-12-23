"""Generate the mailpi PWA icon set as PNGs.

Pillow is NOT a project dependency (see pyproject.toml) — it is only ever
used ephemerally, at generation time, via `uv run --with ...`. Invoke this
script as:

    uv run --with pillow python scripts/make_icons.py

The design is pure geometry (no fonts, no text, no randomness): a rounded
square in the app background color (#0f1115) with a simple envelope glyph
drawn from rectangles/lines in the app accent color (#4f8cff). The same
geometry is mirrored by hand in mailpi/static/icons/icon.svg, which is the
canonical design reference.
"""

import sys
from pathlib import Path

try:
    from PIL import Image, ImageDraw
except ImportError:
    sys.exit("run with: uv run --with pillow python scripts/make_icons.py")

# -- theme colors (verified from mailpi/static/app.css) ----------------------
BG = (0x0F, 0x11, 0x15, 255)      # --bg:     #0f1115
ACCENT = (0x4F, 0x8C, 0xFF, 255)  # --accent: #4f8cff

# -- geometry, expressed as fractions of the canvas size ---------------------
CORNER_RADIUS_FRAC = 0.22
ENVELOPE_LEFT_FRAC = 0.22
ENVELOPE_TOP_FRAC = 0.32
ENVELOPE_RIGHT_FRAC = 0.78
ENVELOPE_BOTTOM_FRAC = 0.68
FLAP_APEX_FRAC = 0.42  # fraction of envelope height, down from the top edge
STROKE_FRAC = 0.045

SUPERSAMPLE = 4  # render at this multiple, then downsample for anti-aliasing

ICONS_DIR = Path(__file__).resolve().parents[1] / "mailpi" / "static" / "icons"


def _stroke_width(size: int) -> int:
    return max(1, round(size * STROKE_FRAC))


def _draw_envelope(draw: "ImageDraw.ImageDraw", size: int, color: tuple[int, int, int, int]) -> None:
    """Draw the envelope glyph (rectangle body + V-shaped flap lines)."""
    left = size * ENVELOPE_LEFT_FRAC
    top = size * ENVELOPE_TOP_FRAC
    right = size * ENVELOPE_RIGHT_FRAC
    bottom = size * ENVELOPE_BOTTOM_FRAC
    width = _stroke_width(size)

    draw.rectangle([left, top, right, bottom], outline=color, width=width)

    cx = (left + right) / 2
    apex_y = top + FLAP_APEX_FRAC * (bottom - top)
    draw.line([(left, top), (cx, apex_y)], fill=color, width=width)
    draw.line([(right, top), (cx, apex_y)], fill=color, width=width)


def _render_badge(size: int) -> "Image.Image":
    """Standalone icon art: rounded-square bg, transparent outside it, envelope on top."""
    ss = size * SUPERSAMPLE
    img = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([0, 0, ss - 1, ss - 1], radius=ss * CORNER_RADIUS_FRAC, fill=BG)
    _draw_envelope(draw, ss, ACCENT)
    return img.resize((size, size), Image.LANCZOS)


def make_any_icon(size: int) -> "Image.Image":
    """purpose=any: RGBA, transparent corners outside the rounded square."""
    return _render_badge(size)


def make_maskable_icon(size: int) -> "Image.Image":
    """purpose=maskable: full-bleed bg, badge art at ~80% scale, centered (safe zone)."""
    canvas = Image.new("RGBA", (size, size), BG)
    inner_size = round(size * 0.80)
    badge = _render_badge(inner_size)
    offset = ((size - inner_size) // 2, (size - inner_size) // 2)
    canvas.alpha_composite(badge, dest=offset)
    return canvas


def make_apple_touch_icon(size: int) -> "Image.Image":
    """Opaque icon: solid bg filling the whole square, no transparency."""
    ss = size * SUPERSAMPLE
    img = Image.new("RGBA", (ss, ss), BG)
    draw = ImageDraw.Draw(img)
    _draw_envelope(draw, ss, ACCENT)
    return img.resize((size, size), Image.LANCZOS).convert("RGB")


def main() -> None:
    ICONS_DIR.mkdir(parents=True, exist_ok=True)

    make_any_icon(192).save(ICONS_DIR / "icon-192.png")
    make_any_icon(512).save(ICONS_DIR / "icon-512.png")
    make_maskable_icon(192).save(ICONS_DIR / "icon-maskable-192.png")
    make_maskable_icon(512).save(ICONS_DIR / "icon-maskable-512.png")
    make_apple_touch_icon(180).save(ICONS_DIR / "apple-touch-icon.png")
    make_any_icon(32).save(ICONS_DIR / "favicon-32.png")

    print(f"wrote 6 icons to {ICONS_DIR}")


if __name__ == "__main__":
    main()
