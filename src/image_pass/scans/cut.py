"""
A plate's picture, cut out of its page.

Measured on the Pollyanna plates (pollyanna00port_2, 2026-12-18), eight
halftones on a black scanner backdrop, two of them printed sideways:

1. **Box.** Leave out the backdrop (rows and columns mostly darker than 70),
   and a margin more for the book's edge. Ink is anything 45 grey levels darker
   than the paper (the page's 90th percentile). The picture is the longest run
   of rows dense with ink (more than 12%), then the longest run of columns
   inside those rows. Trimming by *bright* rows instead cut into dark pictures.
2. **Snap.** Each edge moves to the darkest line within ``width / 120`` pixels:
   the printed frame, so the cut keeps the frame and nothing outside it. A
   vignette with no frame snaps to nothing much and wants a box by hand.
3. **Upright.** ``cw`` turns a plate printed sideways (top at the page's left
   edge) clockwise.
4. **Tone.** ``gray``: levels stretched from the 1st to the 99.5th percentile
   onto 2..252, so yellowed paper reads white and the ink black. ``color``
   keeps the picture as scanned. ``auto`` takes ``color`` only for a picture of
   several hues; one hue (sepia ink, yellowed paper) is ``gray``.
5. **Size.** Shrinking a fine halftone screen makes moiré, so a picture shrunk
   by more than 1.6 is softened first (Gaussian, radius 0.35 x the factor),
   then resized (Lanczos) and saved as a progressive JPEG.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Sequence

Box = tuple[int, int, int, int]

BACKDROP_LEVEL = 70
BACKDROP_SHARE = 0.6
EDGE_MARGIN = 20
INK_BELOW_PAPER = 45
INK_ROW_SHARE = 0.12
SOFTEN_ABOVE = 1.6


def _np():
    import numpy as np

    return np


def longest_run(mask: Sequence[bool], gap: int) -> tuple[int, int]:
    """The longest stretch of True, bridging gaps of up to ``gap`` False:
    ``(first, last)`` index, ``(0, 0)`` when there is none."""
    best, start, last = (0, 0), None, None
    found = False
    for i, value in enumerate(mask):
        if not value:
            continue
        if start is None or i - last - 1 > gap:
            start = i
        last = i
        if not found or last - start > best[1] - best[0]:
            best, found = (start, last), True
    return best


def _trim(backdrop) -> tuple[int, int]:
    lo, hi = 0, len(backdrop)
    while lo < hi and backdrop[lo]:
        lo += 1
    while hi > lo and backdrop[hi - 1]:
        hi -= 1
    return lo, hi


def page_area(gray) -> Box:
    """The page inside a scan: the black backdrop around it left out, and a
    margin more for the book's edge. ``(x0, y0, x1, y1)``."""
    black = gray < BACKDROP_LEVEL
    r0, r1 = _trim(black.mean(axis=1) > BACKDROP_SHARE)
    c0, c1 = _trim(black.mean(axis=0) > BACKDROP_SHARE)
    h, w = gray.shape
    margin = max(2, round(EDGE_MARGIN * max(h, w) / 5000))
    x0, y0 = min(w - 1, c0 + margin), min(h - 1, r0 + margin)
    x1, y1 = max(x0 + 1, c1 - margin), max(y0 + 1, r1 - margin)
    return x0, y0, x1, y1


def autobox(gray) -> Optional[Box]:
    """Where the picture is on a page (a numpy grey array): ``(x0, y0, x1, y1)``,
    or None when nothing on the page is dense enough to be one."""
    np = _np()
    h, w = gray.shape
    x0, y0, x1, y1 = page_area(gray)
    sub = gray[y0:y1, x0:x1].astype(np.int16)
    if sub.size == 0:
        return None
    paper = np.percentile(sub, 90)
    ink = sub < paper - INK_BELOW_PAPER
    rows = ink.mean(axis=1) > INK_ROW_SHARE
    if not rows.any():
        return None
    ry0, ry1 = longest_run(rows, max(3, h // 300))
    cols = ink[ry0:ry1 + 1].mean(axis=0) > INK_ROW_SHARE
    if not cols.any():
        return None
    cx0, cx1 = longest_run(cols, max(3, w // 300))
    if ry1 - ry0 < 8 or cx1 - cx0 < 8:
        return None
    return int(x0 + cx0), int(y0 + ry0), int(x0 + cx1), int(y0 + ry1)


def snap(gray, box: Box, window: Optional[int] = None) -> Box:
    """Each edge moved to the darkest line within ``window`` pixels of it: the
    printed frame line, when there is one."""
    np = _np()
    h, w = gray.shape
    window = window or max(8, w // 120)
    x0, y0, x1, y1 = box

    def darkest(lo: int, hi: int, axis: str, a: int, b: int) -> int:
        limit = (w if axis == "x" else h) - 1
        lo, hi = max(0, lo), min(limit, hi)
        a, b = max(0, a), max(a + 1, b)
        if axis == "x":
            profile = gray[a:b, lo:hi + 1].mean(axis=0)
        else:
            profile = gray[lo:hi + 1, a:b].mean(axis=1)
        return lo + int(np.argmin(profile))

    nx0 = darkest(x0 - window, x0 + window, "x", y0, y1)
    nx1 = darkest(x1 - window, x1 + window, "x", y0, y1)
    ny0 = darkest(y0 - window, y0 + window, "y", x0, x1)
    ny1 = darkest(y1 - window, y1 + window, "y", x0, x1)
    if nx1 - nx0 < (x1 - x0) * 0.8 or ny1 - ny0 < (y1 - y0) * 0.8:
        return box  # the "frame" found was inside the picture: keep the box
    return nx0, ny0, nx1, ny1


def is_color(image) -> bool:
    """True for a picture of several hues; one hue (sepia, yellowed paper) is
    not colour."""
    np = _np()
    small = image.convert("RGB")
    small.thumbnail((400, 400))
    hsv = np.asarray(small.convert("HSV"), dtype=np.float32)
    hue, sat, val = hsv[..., 0] / 255.0 * 2 * np.pi, hsv[..., 1], hsv[..., 2]
    vivid = (sat > 60) & (val > 40) & (val < 235)
    if vivid.mean() < 0.05:
        return False
    angles = hue[vivid]
    spread = 1.0 - float(np.hypot(np.cos(angles).mean(), np.sin(angles).mean()))
    return spread > 0.06  # circular variance: 0 one hue, 1 all hues


def _rotate(image, rotate: str):
    from PIL import Image

    if rotate == "cw":
        return image.transpose(Image.Transpose.ROTATE_270)
    if rotate == "ccw":
        return image.transpose(Image.Transpose.ROTATE_90)
    if rotate == "180":
        return image.transpose(Image.Transpose.ROTATE_180)
    return image


def _gray_levels(image):
    from PIL import Image

    np = _np()
    a = np.asarray(image.convert("L"), dtype=np.float32)
    lo, hi = np.percentile(a, 1), np.percentile(a, 99.5)
    a = np.clip((a - lo) / max(1.0, hi - lo), 0, 1) * 250 + 2
    return Image.fromarray(a.astype(np.uint8), "L")


def shrink(image, max_width: int):
    """At most ``max_width`` wide; a big reduction softened first, against moiré."""
    from PIL import Image, ImageFilter

    if image.width <= max_width:
        return image
    scale = image.width / max_width
    if scale > SOFTEN_ABOVE:
        image = image.filter(ImageFilter.GaussianBlur(radius=0.35 * scale))
    return image.resize((max_width, max(1, round(image.height / scale))), Image.Resampling.LANCZOS)


def cut(page: Path, *, box: Optional[Sequence[int]] = None, rotate: str = "none",
        tone: str = "auto", snap_edges: bool = True, max_width: int = 1000,
        quality: int = 80, out_book: Path, out_full: Path,
        full_quality: int = 92) -> dict[str, Any]:
    """Cut the picture out of ``page`` and save it twice: at book size and at
    full resolution. ``box`` (page pixels, before any turn) overrides the found
    one. Returns what was done; ``error`` when no picture was found."""
    from PIL import Image

    np = _np()
    with Image.open(page) as opened:
        image = opened.convert("RGB")
    gray = np.asarray(image.convert("L"), dtype=np.float32)
    found = None
    if box:
        x0, y0, x1, y1 = (int(v) for v in box)
        x0, x1 = sorted((max(0, x0), min(image.width, x1)))
        y0, y1 = sorted((max(0, y0), min(image.height, y1)))
        found = (x0, y0, x1, y1)
        source = "hand"
    else:
        found = autobox(gray)
        source = "auto"
    if not found:
        return {"error": "no picture found on the page: give a box by hand",
                "page_size": [image.width, image.height]}
    final = snap(gray, found) if snap_edges else found
    picture = _rotate(image.crop(final), rotate)
    chosen = tone if tone in ("gray", "color") else ("color" if is_color(picture) else "gray")
    picture = _gray_levels(picture) if chosen == "gray" else picture
    out_full, out_book = Path(out_full), Path(out_book)
    out_full.parent.mkdir(parents=True, exist_ok=True)
    out_book.parent.mkdir(parents=True, exist_ok=True)
    picture.save(out_full, quality=full_quality, optimize=True)
    small = shrink(picture, max_width)
    small.save(out_book, quality=quality, optimize=True, progressive=True)
    return {
        "box": list(found), "box_from": source, "snapped": list(final),
        "rotate": rotate, "tone": chosen,
        "page_size": [image.width, image.height],
        "full_size": [picture.width, picture.height],
        "book_size": [small.width, small.height],
        "book_bytes": out_book.stat().st_size,
    }


def preview(page: Path, box: Sequence[int], out: Path, height: int = 600) -> Path:
    """A small copy of the page with the box drawn on it."""
    from PIL import Image, ImageDraw

    with Image.open(page) as opened:
        image = opened.convert("RGB")
    scale = height / image.height
    small = image.resize((max(1, round(image.width * scale)), height))
    ImageDraw.Draw(small).rectangle([v * scale for v in box], outline=(220, 30, 30), width=3)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    small.save(out, quality=85)
    return out
