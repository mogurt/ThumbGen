"""Render the 1280x640 GitHub Social Preview image from checked-in assets."""
import argparse
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    candidates = (
        [
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for path in candidates:
        if Path(path).is_file():
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def crop_panel(image: Image.Image, box: tuple[int, int, int, int], target_size: tuple[int, int]) -> Image.Image:
    cropped = image.crop(box).convert("RGB")
    tw, th = target_size
    sw, sh = cropped.size
    scale = max(tw / sw, th / sh)
    resized = cropped.resize((round(sw * scale), round(sh * scale)), Image.Resampling.LANCZOS)
    left = (resized.width - tw) // 2
    top = (resized.height - th) // 2
    return resized.crop((left, top, left + tw, top + th))


def rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return mask


def paste_card(canvas: Image.Image, panel: Image.Image, xy: tuple[int, int], radius: int, label: str, font) -> None:
    x, y = xy
    w, h = panel.size
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((x - 3, y - 3, x + w + 3, y + h + 3), radius=radius + 3, fill=(38, 57, 89))
    mask = rounded_mask((w, h), radius)
    canvas.paste(panel, (x, y), mask)

    # Label pill in bottom-left of card
    bbox = draw.textbbox((0, 0), label, font=font)
    pw = (bbox[2] - bbox[0]) + 36
    ph = (bbox[3] - bbox[1]) + 20
    px, py = x + 20, y + h - ph - 18
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    odraw.rounded_rectangle((px, py, px + pw, py + ph), radius=14, fill=(11, 18, 32, 218), outline=(71, 102, 148, 200), width=2)
    odraw.text((px + 18, py + 7), label, font=font, fill=(241, 245, 249, 255))
    canvas.alpha_composite(overlay)


def render(output_path: Path) -> None:
    # Supersample at 2x (2560 x 1280) and downsample to 1280 x 640
    W, H = 2560, 1280
    canvas = Image.new("RGBA", (W, H), (11, 19, 34, 255))
    draw = ImageDraw.Draw(canvas)

    # Subtle vertical background gradient + subtle accent glow
    for y in range(H):
        t = y / (H - 1)
        r = round(11 * (1 - t) + 17 * t)
        g = round(19 * (1 - t) + 30 * t)
        b = round(34 * (1 - t) + 52 * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b, 255))

    # Top accent bar
    draw.rectangle((0, 0, W, 10), fill=(37, 99, 235, 255))
    draw.rectangle((0, 0, 920, 10), fill=(6, 182, 212, 255))

    # Fonts (2x scale)
    f_brand = load_font(76, bold=True)
    f_tag_pill = load_font(28, bold=True)
    f_title = load_font(86, bold=True)
    f_sub = load_font(38, bold=False)
    f_chip = load_font(29, bold=True)
    f_card_lbl = load_font(27, bold=True)
    f_bench_hdr = load_font(28, bold=True)
    f_bench_row = load_font(26, bold=False)
    f_bench_val = load_font(26, bold=True)

    # Left column: Icon + Brand
    left_x = 128
    icon = Image.open(ROOT / "docs/assets/branding/thumbgen-icon-concept-v1.png").convert("RGBA")
    # Crop tight around non-transparent bounds if needed, then resize
    bbox = icon.getbbox()
    if bbox:
        icon = icon.crop(bbox)
    icon_sz = 148
    icon = icon.resize((icon_sz, icon_sz), Image.Resampling.LANCZOS)
    icon_mask = rounded_mask((icon_sz, icon_sz), 34)
    # Trim the outer white padding from the raw concept artwork
    icon_crop = icon.crop((8, 8, icon_sz - 8, icon_sz - 8)).resize((icon_sz, icon_sz), Image.Resampling.LANCZOS)
    canvas.paste(icon_crop, (left_x, 118), icon_mask)

    draw.text((left_x + icon_sz + 34, 126), "ThumbGen", font=f_brand, fill=(248, 250, 252))

    pill_text = "C++17  ·  OpenImageIO  ·  OpenColorIO"
    pb = draw.textbbox((0, 0), pill_text, font=f_tag_pill)
    px, py = left_x + icon_sz + 36, 218
    pw, ph = (pb[2] - pb[0]) + 36, (pb[3] - pb[1]) + 18
    draw.rounded_rectangle((px, py, px + pw, py + ph), radius=14, fill=(23, 43, 69), outline=(56, 189, 248), width=2)
    draw.text((px + 18, py + 6), pill_text, font=f_tag_pill, fill=(125, 211, 252))

    # Headline
    draw.text((left_x, 336), "Fast OpenEXR & Image", font=f_title, fill=(255, 255, 255))
    draw.text((left_x, 442), "Previews for Pipelines", font=f_title, fill=(56, 189, 248))

    # Subtitle
    draw.text(
        (left_x, 578),
        "Single-decode multi-size CLI with Cryptomatte,\nDeep EXR, Z-depth & ACES / OCIO color views.",
        font=f_sub,
        fill=(203, 213, 225),
        spacing=18,
    )

    # Benchmark mini-card on left column above chips
    bx, by, bw, bh = left_x, 738, 1120, 250
    draw.rounded_rectangle((bx, by, bx + bw, by + bh), radius=24, fill=(17, 29, 49), outline=(45, 68, 105), width=2)
    draw.text((bx + 34, by + 24), "EXR Still Batch (7 complex EXRs → 2 sizes, lower is faster)", font=f_bench_hdr, fill=(226, 232, 240))

    bars = [
        ("ThumbGen", 1.435, "7/7 · full canvas", (6, 182, 212), (255, 255, 255)),
        ("ImageMagick", 2.674, "6/7 · 1 unreadable", (71, 85, 105), (148, 163, 184)),
        ("libvips linear", 6.789, "6/7 · color issue", (71, 85, 105), (148, 163, 184)),
    ]
    max_s = 7.2
    bar_x0 = bx + 235
    bar_max_w = 530
    for idx, (name, secs, note, bar_col, txt_col) in enumerate(bars):
        ry = by + 84 + idx * 50
        draw.text((bx + 34, ry), name, font=f_bench_val if idx == 0 else f_bench_row, fill=txt_col)
        w_bar = max(24, round((secs / max_s) * bar_max_w))
        draw.rounded_rectangle((bar_x0, ry + 6, bar_x0 + w_bar, ry + 32), radius=10, fill=bar_col)
        draw.text((bar_x0 + w_bar + 18, ry), f"{secs:.2f}s  ({note})", font=f_bench_val if idx == 0 else f_bench_row, fill=txt_col)

    # Bottom chips
    chips = [
        "Prebuilt Win x64 & Linux glibc 2.17+",
        "No Python Runtime",
        "Apache-2.0",
    ]
    cx = left_x
    cy = 1044
    for chip in chips:
        cb = draw.textbbox((0, 0), chip, font=f_chip)
        cw, ch = (cb[2] - cb[0]) + 42, (cb[3] - cb[1]) + 24
        draw.rounded_rectangle((cx, cy, cx + cw, cy + ch), radius=16, fill=(30, 58, 95), outline=(59, 130, 246), width=2)
        draw.text((cx + 21, cy + 9), chip, font=f_chip, fill=(241, 245, 249))
        cx += cw + 22

    # Right column: Visual showcase cards from real ThumbGen EXR outputs
    rx = 1330
    card_w = 1102
    crypto_src = Image.open(ROOT / "docs/assets/features/cryptomatte.png")
    ocio_src = Image.open(ROOT / "docs/assets/features/ocio.png")
    depth_src = Image.open(ROOT / "docs/assets/features/depth.png")

    # Top-right wide card: OCIO ACES 1.0 SDR Video
    ocio_panel = crop_panel(ocio_src, (802, 54, 1352, 434), (card_w, 460))
    paste_card(canvas, ocio_panel, (rx, 118), radius=26, label="OCIO · ACES 1.0 SDR Video", font=f_card_lbl)

    # Bottom-right split: Cryptomatte fine edges + Z-Depth preview
    half_w = (card_w - 34) // 2
    crypto_panel = crop_panel(crypto_src, (732, 52, 1420, 436), (half_w, 494))
    paste_card(canvas, crypto_panel, (rx, 614), radius=26, label="Cryptomatte ID & Coverage", font=f_card_lbl)

    depth_panel = crop_panel(depth_src, (760, 52, 1390, 436), (half_w, 494))
    paste_card(canvas, depth_panel, (rx + half_w + 34, 614), radius=26, label="Fixed-Range Z Depth", font=f_card_lbl)

    # Subtle outer frame
    draw.rounded_rectangle((24, 24, W - 25, H - 25), radius=28, outline=(30, 41, 59), width=3)

    final = canvas.convert("RGB").resize((1280, 640), Image.Resampling.LANCZOS)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    final.save(output_path, format="PNG", optimize=True)
    print(f"Saved {output_path} ({final.size[0]}x{final.size[1]})")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "docs/assets/branding/social-preview.png",
    )
    args = parser.parse_args()
    render(args.output)


if __name__ == "__main__":
    main()
