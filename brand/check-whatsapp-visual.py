#!/usr/bin/env python3
"""Check a WhatsApp chat graphic against AI Society readability rules."""
import argparse
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter, ImageStat

WIDTH, HEIGHT = 1800, 1080
PREVIEW_WIDTH = 800
PREVIEW_QUALITY = 70
MIN_CONTRAST = 4.5
MAX_GRAIN = 0.03
EDGE_LIMIT = 24


def srgb_to_lin(channel):
    value = channel / 255
    if value <= 0.04045:
        return value / 12.92
    return ((value + 0.055) / 1.055) ** 2.4


def relative_luminance(pixel):
    red, green, blue = pixel[:3]
    return (
        0.2126 * srgb_to_lin(red)
        + 0.7152 * srgb_to_lin(green)
        + 0.0722 * srgb_to_lin(blue)
    )


def contrast_ratio(first, second):
    lighter, darker = (first, second) if first >= second else (second, first)
    return (lighter + 0.05) / (darker + 0.05)


def parse_box(value):
    parts = value.split(",")
    if len(parts) < 5:
        raise argparse.ArgumentTypeError("Use x,y,w,h,label")
    try:
        left, top, width, height = (int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3]))
    except ValueError as error:
        raise argparse.ArgumentTypeError("x, y, w and h must be integers") from error
    label = ",".join(parts[4:]).strip()
    if width <= 0 or height <= 0 or not label:
        raise argparse.ArgumentTypeError("Box needs a positive size and a label")
    return left, top, width, height, label


def clip_box(left, top, width, height, image_size):
    image_w, image_h = image_size
    x1 = max(0, left)
    y1 = max(0, top)
    x2 = min(image_w, left + width)
    y2 = min(image_h, top + height)
    if x2 <= x1 or y2 <= y1:
        raise ValueError(f"Box {left},{top},{width},{height} is outside the image")
    return x1, y1, x2, y2


def rgb_tuples(image):
    data = image.convert("RGB").tobytes()
    return [data[index:index + 3] for index in range(0, len(data), 3)]


def box_pixels(image, box):
    x1, y1, x2, y2 = box
    return rgb_tuples(image.crop((x1, y1, x2, y2)))


def ring_pixels(image, box, pad=6):
    x1, y1, x2, y2 = box
    ox1, oy1, ox2, oy2 = clip_box(
        x1 - pad, y1 - pad, (x2 - x1) + 2 * pad, (y2 - y1) + 2 * pad, image.size
    )
    pixels = []
    for y in range(oy1, oy2):
        for x in range(ox1, ox2):
            if x < x1 or x >= x2 or y < y1 or y >= y2:
                pixels.append(image.getpixel((x, y)))
    return pixels


def mean_luminance(pixels):
    if not pixels:
        return None
    return sum(relative_luminance(pixel) for pixel in pixels) / len(pixels)


def estimated_contrast(image, box):
    inner = box_pixels(image, box)
    background = ring_pixels(image, box)
    background_luma = mean_luminance(background) if background else mean_luminance(inner)
    deltas = [(abs(relative_luminance(pixel) - background_luma), pixel) for pixel in inner]
    deltas.sort(key=lambda item: item[0], reverse=True)
    text_count = max(1, len(deltas) // 5)
    text_luma = mean_luminance([pixel for _, pixel in deltas[:text_count]])
    return contrast_ratio(text_luma, background_luma), text_luma, background_luma


def print_contrast(image, boxes, heading):
    failed = False
    print()
    print(heading)
    for left, top, width, height, label in boxes:
        try:
            box = clip_box(left, top, width, height, image.size)
            ratio, text_luma, background_luma = estimated_contrast(image, box)
        except ValueError as error:
            print(f"  {label}: FAIL ({error})")
            failed = True
            continue
        state = "pass" if ratio >= MIN_CONTRAST else "FAIL"
        if ratio < MIN_CONTRAST:
            failed = True
        print(
            f"  {label}: {ratio:.2f}:1  {state}  "
            f"(text L={text_luma:.3f}, background L={background_luma:.3f})"
        )
    return failed


def grain_amount(image):
    luma = image.convert("L")
    blur = luma.filter(ImageFilter.GaussianBlur(radius=1.2))
    residual = ImageChops.difference(luma, blur)
    edges = luma.filter(ImageFilter.FIND_EDGES)
    calm = [
        residual_value
        for residual_value, edge_value in zip(residual.tobytes(), edges.tobytes())
        if edge_value < EDGE_LIMIT
    ]
    if not calm:
        return ImageStat.Stat(residual).rms[0] / 255
    mean_square = sum(value * value for value in calm) / len(calm)
    return mean_square ** 0.5 / 255


def write_preview(image, path):
    scale = PREVIEW_WIDTH / image.width
    height = max(1, round(image.height * scale))
    preview = image.convert("RGB").resize((PREVIEW_WIDTH, height), Image.Resampling.LANCZOS)
    path.parent.mkdir(parents=True, exist_ok=True)
    preview.save(path, format="JPEG", quality=PREVIEW_QUALITY, optimize=True, subsampling=2)
    return preview


def report_global(image):
    lumas = [relative_luminance(pixel) for pixel in rgb_tuples(image)]
    return min(lumas), sum(lumas) / len(lumas), max(lumas)


def scale_boxes(boxes, source_size, target_size):
    sx = target_size[0] / source_size[0]
    sy = target_size[1] / source_size[1]
    scaled = []
    for left, top, width, height, label in boxes:
        scaled.append((
            round(left * sx),
            round(top * sy),
            max(1, round(width * sx)),
            max(1, round(height * sy)),
            label,
        ))
    return scaled


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path, help="PNG export to check")
    parser.add_argument(
        "--box",
        action="append",
        type=parse_box,
        default=[],
        metavar="X,Y,W,H,LABEL",
        help="Text box to estimate contrast for. Repeat as needed.",
    )
    parser.add_argument(
        "--preview",
        type=Path,
        help="JPEG preview path. Defaults to <image>.whatsapp-preview.jpg",
    )
    args = parser.parse_args()

    failed = False
    try:
        with Image.open(args.image) as source:
            kind = source.format or "image"
            image = source.convert("RGB")
    except OSError as error:
        parser.error(f"Could not open {args.image}: {error}")

    print(f"{args.image}: {image.width}×{image.height} {kind}")
    if (image.width, image.height) != (WIDTH, HEIGHT):
        print(f"Size: FAIL (expected {WIDTH}×{HEIGHT})")
        failed = True
    else:
        print(f"Size: pass ({WIDTH}×{HEIGHT})")

    grain = grain_amount(image)
    grain_state = "pass" if grain <= MAX_GRAIN else "FAIL"
    if grain > MAX_GRAIN:
        failed = True
    print(f"Grain (approx, low-edge areas): {grain:.1%}  {grain_state} (max {MAX_GRAIN:.0%})")

    darkest, mean, lightest = report_global(image)
    print(f"Global luminance: min {darkest:.3f}, mean {mean:.3f}, max {lightest:.3f}")

    preview_path = args.preview or args.image.with_name(f"{args.image.stem}.whatsapp-preview.jpg")
    preview = write_preview(image, preview_path)
    print(
        f"Compression preview: {preview_path} "
        f"({preview.width}×{preview.height}, JPEG quality {PREVIEW_QUALITY})"
    )
    print("Inspect this file: every word must still be readable.")

    if args.box:
        heading = f"Contrast (WCAG, estimated text vs local background, min {MIN_CONTRAST}:1):"
        failed = print_contrast(image, args.box, heading) or failed
        preview_boxes = scale_boxes(args.box, image.size, preview.size)
        failed = print_contrast(
            preview,
            preview_boxes,
            "Contrast on the compression preview:",
        ) or failed

    print()
    print(
        "Text size is not measured from the PNG. Check the source against the "
        "1800×1080 minima: 32 px for any text, 56 px for key facts, 100 px for the title."
    )
    print("Keep grain off text under 56 px, and cut copy rather than shrinking it.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
