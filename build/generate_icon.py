"""Generate a crisp multi-resolution Windows .ico icon for Muse Studio."""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in (
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
    ):
        p = Path(path)
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size=size)
            except OSError:
                pass
    return ImageFont.load_default()


def generate_icon(out_path: Path) -> Path:
    size = 512
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img, "RGBA")

    # Diagonal indigo -> violet -> pink gradient inside rounded square
    mask = Image.new("L", (size, size), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle((20, 20, size - 20, size - 20), radius=108, fill=255)

    grad = Image.new("RGBA", (size, size), (0, 0, 0, 255))
    c1 = (99, 102, 241)
    c2 = (236, 72, 153)
    for y in range(size):
        for x in range(size):
            t = (x + y) / (2 * (size - 1))
            r = int(c1[0] + (c2[0] - c1[0]) * t)
            g = int(c1[1] + (c2[1] - c1[1]) * t)
            b = int(c1[2] + (c2[2] - c1[2]) * t)
            grad.putpixel((x, y), (r, g, b, 255))

    img.paste(grad, (0, 0), mask)

    # Subtle inner border highlight
    draw.rounded_rectangle(
        (28, 28, size - 28, size - 28),
        radius=100,
        outline=(255, 255, 255, 95),
        width=6,
    )

    # Bold centered MS monogram
    font = _load_font(215)
    text = "MS"
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    tx = (size - tw) // 2 - bbox[0]
    ty = (size - th) // 2 - bbox[1] - 6
    draw.text((tx + 4, ty + 6), text, fill=(15, 23, 42, 90), font=font)
    draw.text((tx, ty), text, fill=(255, 255, 255, 255), font=font)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sizes = [(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    img.save(out_path, format="ICO", sizes=sizes)
    return out_path


if __name__ == "__main__":
    dest = Path(__file__).resolve().parent / "assets" / "muse_studio.ico"
    generate_icon(dest)
    print(f"ICON_WRITTEN: {dest}")
