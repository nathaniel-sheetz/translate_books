"""
How good one scan's cut of a plate is, beside another scan's cut of it.

What told the Pollyanna scans apart (2026-12-18): resolution first (3267 px
against 1612 px tall), then grain in flat areas (one scan was banded and
noisy), then a yellow cast and halftone showing through. Stains and creases
are not measured; the user sees them on the board. The measures rank; they do
not decide.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

COMPARE_WIDTH = 1000


def measure(full_cut: Path, page: Path | None = None, box: list[int] | None = None) -> dict[str, Any]:
    """``{long_side, noise, yellow, contrast}`` of a full-resolution cut.

    ``noise`` is the grain left in the flattest quarter of the picture, at a
    common width (lower is cleaner). ``yellow`` is how much the paper leans to
    yellow in the *scan*, measured on the page under the box when given (the
    cut itself may have been toned grey)."""
    import numpy as np
    from PIL import Image, ImageFilter

    with Image.open(full_cut) as opened:
        long_side = max(opened.size)
        gray = opened.convert("L")
    if gray.width > COMPARE_WIDTH:
        gray = gray.resize((COMPARE_WIDTH, max(1, round(gray.height * COMPARE_WIDTH / gray.width))),
                           Image.Resampling.BOX)
    a = np.asarray(gray, dtype=np.float32)
    smooth = np.asarray(gray.filter(ImageFilter.GaussianBlur(1.5)), dtype=np.float32)
    high = a - smooth
    step = 16
    h, w = (a.shape[0] // step) * step, (a.shape[1] // step) * step
    noise = None
    if h and w:
        blocks = smooth[:h, :w].reshape(h // step, step, w // step, step).std(axis=(1, 3))
        grain = high[:h, :w].reshape(h // step, step, w // step, step).std(axis=(1, 3))
        flat = blocks <= np.percentile(blocks, 25)
        noise = round(float(np.median(grain[flat])), 3) if flat.any() else None
    contrast = round(float(np.percentile(a, 99.5) - np.percentile(a, 1)), 1)

    yellow = None
    if page is not None:
        with Image.open(page) as opened:
            rgb = opened.convert("RGB")
            if box:
                rgb = rgb.crop(tuple(box))
            rgb.thumbnail((600, 600))
            arr = np.asarray(rgb, dtype=np.float32)
        lum = arr.mean(axis=2)
        paper = lum >= np.percentile(lum, 90)
        if paper.any():
            yellow = round(float(((arr[..., 0] + arr[..., 1]) / 2 - arr[..., 2])[paper].mean()), 1)
    return {"long_side": long_side, "noise": noise, "yellow": yellow, "contrast": contrast}


def rank(cuts: dict[str, dict[str, Any]]) -> list[str]:
    """Source ids, best first: the larger scan (by steps of 500 px on the long
    side), then the cleaner, then the less yellow."""
    def key(item):
        _, q = item
        return (-(int(q.get("long_side") or 0) // 500),
                q.get("noise") if q.get("noise") is not None else 99.0,
                q.get("yellow") if q.get("yellow") is not None else 99.0)
    return [sid for sid, _ in sorted(cuts.items(), key=key)]
