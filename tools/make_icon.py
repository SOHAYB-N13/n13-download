"""Generate the N13 icon and branding asset set.

The mark is a bold, condensed "N13" lettermark with a thin download chevron on
a subtly faceted tile.  One vector-style design is rendered from each of the
eight real theme palettes in ``ui/frontend/css/themes.css`` so every
application surface uses the same recognizable identity.

Outputs
-------
* ``assets/icon.png``                      1024x1024 default (Crimson) master
* ``assets/icons/icon-{16..256}.png``      default icon set
* ``assets/icon.ico``                      multi-resolution Windows icon
* ``assets/icons/themes/n13-{theme}.ico``  per-theme window/tray icons
* ``assets/icons/themes/n13-{theme}-256.png``
* ``ui/frontend/brand.png`` / ``favicon.png``
* ``extension/icon{size}.png`` and ``chrome_extension/icon{size}.png``

Requires Pillow.  Run with ``python tools/make_icon.py``.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
SIZES = [16, 20, 24, 32, 48, 64, 128, 256]
ICO_SIZES = [16, 20, 24, 32, 48, 64, 128, 256]
MASTER_SIZE = 1024

# Actual tokens from ui/frontend/css/themes.css.  The tile uses the elevated/app
# surface pair and the mark uses the theme's accent family.
THEMES = {
    "obsidian": {"bg_app": "#0A0C10", "bg_el": "#1B2028", "accent": "#C9D1DB", "accent_hi": "#E8EDF4", "text": "#F2F5F9", "light": False},
    "crimson": {"bg_app": "#0B0A0B", "bg_el": "#201A1C", "accent": "#C42B3F", "accent_hi": "#D13F52", "text": "#F6F1F2", "light": False},
    "midnight": {"bg_app": "#070C16", "bg_el": "#172236", "accent": "#4C86B8", "accent_hi": "#6AA3D2", "text": "#EEF3FA", "light": False},
    "evergreen": {"bg_app": "#070E0B", "bg_el": "#16251E", "accent": "#3FA57C", "accent_hi": "#5CC79C", "text": "#EDF6F1", "light": False},
    "noir": {"bg_app": "#0A0707", "bg_el": "#22181A", "accent": "#8E3B46", "accent_hi": "#AC5A65", "text": "#F5EEEA", "light": False},
    "titanium": {"bg_app": "#0F1113", "bg_el": "#24292E", "accent": "#A9B2BB", "accent_hi": "#CFD6DD", "text": "#F1F3F5", "light": False},
    "arctic": {"bg_app": "#E7EDF4", "bg_el": "#FBFCFE", "accent": "#2F6690", "accent_hi": "#245377", "text": "#0E1A28", "light": True},
    "ivory": {"bg_app": "#F0EADD", "bg_el": "#FCF9F2", "accent": "#8A6A3B", "accent_hi": "#6F5126", "text": "#2A2319", "light": True},
}
DEFAULT_THEME = "crimson"


def _rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _mix(a: str, b: str, t: float) -> tuple[int, int, int]:
    ra, ga, ba = _rgb(a)
    rb, gb, bb = _rgb(b)
    return (round(ra + (rb - ra) * t), round(ga + (gb - ga) * t), round(ba + (bb - ba) * t))


def _hex_mix(a: str, b: str, t: float) -> str:
    return "#%02x%02x%02x" % _mix(a, b, t)


def _linear_gradient(size: int, c1: str, c2: str, diagonal: bool = True) -> Image.Image:
    """Smooth two-stop gradient, built small and upscaled for speed."""
    small = 96
    img = Image.new("RGB", (small, small), c1)
    px = img.load()
    r1, g1, b1 = _rgb(c1)
    r2, g2, b2 = _rgb(c2)
    for y in range(small):
        for x in range(small):
            t = (x / (small - 1) * 0.35 + y / (small - 1) * 0.65) if diagonal else (y / (small - 1))
            px[x, y] = (
                round(r1 + (r2 - r1) * t),
                round(g1 + (g2 - g1) * t),
                round(b1 + (b2 - b1) * t),
            )
    return img.resize((size, size), Image.BICUBIC)


def _rounded_mask(size: int, radius: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, size - 1, size - 1), radius=radius, fill=255
    )
    return mask


def _scaled_mask(size: int, draw_fn) -> Image.Image:
    """Run *draw_fn* on a fresh L mask of *size* and return it."""
    mask = Image.new("L", (size, size), 0)
    draw_fn(ImageDraw.Draw(mask))
    return mask


FONT_CANDIDATES = [
    ("C:/Windows/Fonts/bahnschrift.ttf", "Bold SemiCondensed"),
    ("C:/Windows/Fonts/seguibl.ttf", None),
    ("C:/Windows/Fonts/arialbd.ttf", None),
]


def _load_font(px: int) -> ImageFont.ImageFont:
    for font_path, variation in FONT_CANDIDATES:
        path = Path(font_path)
        if not path.is_file():
            continue
        try:
            font = ImageFont.truetype(str(path), px)
            if variation:
                font.set_variation_by_name(variation)
            return font
        except Exception:
            continue
    return ImageFont.load_default()


def _wordmark_mask(s: int) -> Image.Image:
    """Render the N13 wordmark + download chevron on 512-space coordinates."""
    gm = Image.new("L", (s, s), 0)
    draw = ImageDraw.Draw(gm)
    target_w = s * 0.765
    lo, hi = 10, s
    font = _load_font(lo)
    bbox = draw.textbbox((0, 0), "N13", font=font)
    for _ in range(24):
        mid = (lo + hi) / 2
        candidate = _load_font(max(1, int(mid)))
        box = draw.textbbox((0, 0), "N13", font=candidate)
        if box[2] - box[0] < target_w:
            lo = mid
        else:
            hi = mid
        font, bbox = candidate, box
    bw = bbox[2] - bbox[0]
    bh = bbox[3] - bbox[1]
    tx = (s - bw) / 2 - bbox[0]
    ty = s * 0.455 - bh / 2 - bbox[1]
    draw.text((tx, ty), "N13", font=font, fill=255)

    # Small rounded chevron under the wordmark: a quiet download cue that
    # survives down to the 16 px icon without competing with the letters.
    u = s / 512.0
    w = max(1, int(round(22 * u)))
    pts = [
        (int(round(x * u)), int(round(y * u)))
        for x, y in [(226, 418), (256, 448), (286, 418)]
    ]
    draw.line(pts, fill=255, width=w, joint="curve")
    r = w / 2.0
    for px, py in pts:
        draw.ellipse((px - r, py - r, px + r, py + r), fill=255)
    return gm


def draw_icon(theme: str, size: int = MASTER_SIZE) -> Image.Image:
    """Render the N13 lettermark icon for *theme* at *size* (RGBA)."""
    p = THEMES[theme]
    s = size
    radius = int(s * 0.225)
    mask = _rounded_mask(s, radius)

    # --- Tile -------------------------------------------------------------
    bg_top = _hex_mix(p["bg_el"], p["bg_app"], 0.04 if p["light"] else 0.16)
    tile = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    tile.paste(_linear_gradient(s, bg_top, p["bg_app"]), (0, 0), mask)

    # Soft accent light behind the wordmark (subtle, never a neon bloom).
    ar, ag, ab = _rgb(p["accent"])
    glow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse(
        (s * 0.10, s * 0.04, s * 0.90, s * 0.72),
        fill=(ar, ag, ab, 26 if p["light"] else 48),
    )
    glow = glow.filter(ImageFilter.GaussianBlur(s * 0.14))
    tile = Image.alpha_composite(tile, Image.composite(glow, Image.new("RGBA", (s, s), (0, 0, 0, 0)), mask))

    # Quiet diagonal facet split across the tile.
    facet = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(facet).polygon([(0, 0), (s, 0), (0, s)], fill=(255, 255, 255, 10 if p["light"] else 8))
    tile = Image.alpha_composite(tile, Image.composite(facet, Image.new("RGBA", (s, s), (0, 0, 0, 0)), mask))

    # Hairline border + quiet top sheen.
    border = _hex_mix(p["bg_app"], p["text"], 0.12 if p["light"] else 0.17)
    ImageDraw.Draw(tile).rounded_rectangle(
        (2, 2, s - 3, s - 3),
        radius=radius,
        outline=(*_rgb(border), 255),
        width=max(2, int(s * 0.010)),
    )
    sheen = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(sheen).ellipse(
        (s * 0.04, s * 0.00, s * 0.96, s * 0.44),
        fill=(255, 255, 255, 26 if p["light"] else 10),
    )
    sheen = sheen.filter(ImageFilter.GaussianBlur(s * 0.09))
    tile = Image.alpha_composite(tile, Image.composite(sheen, Image.new("RGBA", (s, s), (0, 0, 0, 0)), mask))

    # --- Mark -------------------------------------------------------------
    gm = _wordmark_mask(s)

    # Soft depth shadow under the letterforms.
    sh = gm.filter(ImageFilter.GaussianBlur(s * 0.020))
    shadow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    shadow.putalpha(sh.point(lambda v: int(v * (0.22 if p["light"] else 0.42))))
    shadow = shadow.transform((s, s), Image.AFFINE, (1, 0, 0, 0, 1, -s * 0.016))
    tile = Image.alpha_composite(tile, Image.composite(shadow, Image.new("RGBA", (s, s), (0, 0, 0, 0)), mask))

    # Accent gradient fill derived from the theme palette.
    g_top = _hex_mix(p["accent_hi"], "#ffffff", 0.42 if p["light"] else 0.34)
    g_bot = _hex_mix(p["accent"], "#000000", 0.12 if p["light"] else 0.18)
    layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    layer.paste(_linear_gradient(s, g_top, g_bot), (0, 0), gm)
    tile = Image.alpha_composite(tile, layer)

    # Fine bevel: light seam on top edges, shade on bottom edges.
    shifted_down = Image.new("L", (s, s), 0)
    shifted_down.paste(gm, (0, int(s * 0.006)))
    top_edge = ImageChops.subtract(gm, shifted_down)
    top_layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    top_layer.paste((255, 255, 255), (0, 0), top_edge.point(lambda v: int(v * 0.30)))
    tile = Image.alpha_composite(tile, top_layer)

    shifted_up = Image.new("L", (s, s), 0)
    shifted_up.paste(gm, (0, -int(s * 0.005)))
    bot_edge = ImageChops.subtract(gm, shifted_up)
    bot_layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    bot_layer.paste((0, 0, 0), (0, 0), bot_edge.point(lambda v: int(v * (0.16 if p["light"] else 0.26))))
    tile = Image.alpha_composite(tile, bot_layer)
    return tile


def _save_ico(master: Image.Image, path: Path) -> None:
    """Write a multi-resolution .ico (largest image first for Pillow)."""
    images = [master.resize((n, n), Image.LANCZOS) for n in ICO_SIZES]
    images[-1].save(path, format="ICO", sizes=[(n, n) for n in ICO_SIZES], append_images=images[:-1])


def _save_png_set(master: Image.Image, dirs: list[Path], sizes: list[int], prefix: str = "icon-") -> None:
    for directory in dirs:
        directory.mkdir(parents=True, exist_ok=True)
        for n in sizes:
            master.resize((n, n), Image.LANCZOS).save(directory / f"{prefix}{n}.png", "PNG")


def main() -> int:
    masters = {theme: draw_icon(theme, MASTER_SIZE) for theme in THEMES}
    default = masters[DEFAULT_THEME]

    icons_dir = ROOT / "assets" / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)
    default.save(ROOT / "assets" / "icon.png", "PNG")
    _save_png_set(default, [icons_dir], SIZES)
    _save_ico(default, ROOT / "assets" / "icon.ico")

    theme_dir = icons_dir / "themes"
    theme_dir.mkdir(parents=True, exist_ok=True)
    for theme, master in masters.items():
        master.resize((256, 256), Image.LANCZOS).save(theme_dir / f"n13-{theme}-256.png", "PNG")
        _save_ico(master, theme_dir / f"n13-{theme}.ico")

    # Frontend fallbacks used before JS runs (the live logo itself is inline SVG).
    frontend = ROOT / "ui" / "frontend"
    default.resize((96, 96), Image.LANCZOS).save(frontend / "brand.png", "PNG")
    default.resize((48, 48), Image.LANCZOS).save(frontend / "favicon.png", "PNG")

    # The extension templates ship their own static copies of the default icon.
    for ext_name in ("extension", "chrome_extension"):
        ext_dir = ROOT / ext_name
        if ext_dir.is_dir():
            for n in SIZES:
                default.resize((n, n), Image.LANCZOS).save(ext_dir / f"icon{n}.png", "PNG")

    print("Generated N13 icon set:")
    print(f"  default: assets/icon.png, assets/icon.ico, assets/icons/icon-*.png ({len(SIZES)} sizes)")
    print(f"  themes:  {len(THEMES)} x assets/icons/themes/n13-*.ico + -256.png")
    print("  frontend: brand.png, favicon.png; extension + chrome_extension icon sets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
