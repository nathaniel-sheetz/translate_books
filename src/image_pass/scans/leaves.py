"""
Which leaves of a scan could be plates, and contact sheets of them to look at.

On the Archive a plate is an unnumbered leaf (:func:`sources.ia.candidate_leaves`),
or a numbered one whose OCR is only a caption without its number (the page map
counted the plate as a page: :func:`sources.ia.misnumbered_leaves`); among those are the plates' blank backs, the half-title and the like. Here the
small page images are measured: a blank has almost no ink, a text page has many
OCR words, and a picture fills much of its page with mid-tones. The measures
drop the plain blanks and rank the rest; the agent decides by looking at the
sheets.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Sequence

BLANK_INK = 0.01  # less ink than this: a blank page
TEXT_WORDS = 120  # more OCR words than this: a text page
SHEET_PER = 40
SHEET_COLS = 8
THUMB_HEIGHT = 260


def ink_stats(page: Path) -> dict[str, Any]:
    """``{ink, mid, box_share}`` of a page image: the share of the page that is
    ink, the share in mid-tones (a halftone or a wash, not type), and how much
    of the page the found picture box covers."""
    import numpy as np
    from PIL import Image

    from src.image_pass.scans.cut import autobox, page_area

    with Image.open(page) as opened:
        gray = np.asarray(opened.convert("L"), dtype=np.float32)
    x0, y0, x1, y1 = page_area(gray)
    sub = gray[y0:y1, x0:x1]
    if sub.size == 0:
        return {"ink": 0.0, "mid": 0.0, "box_share": 0.0}
    paper = float(np.percentile(sub, 90))
    ink = float((sub < paper - 45).mean())
    mid = float(((sub < paper - 45) & (sub > 60)).mean())
    box = autobox(gray)
    share = 0.0
    if box:
        share = ((box[2] - box[0]) * (box[3] - box[1])) / max(1.0, float(sub.size))
    return {"ink": round(ink, 4), "mid": round(mid, 4), "box_share": round(min(1.0, share), 3)}


def verdict(stats: dict[str, Any], words: Optional[int]) -> Optional[str]:
    """Why a leaf is left off the sheets (``blank``, ``text``), or None to keep it."""
    if stats.get("ink", 0) < BLANK_INK:
        return "blank"
    if words is not None and words > TEXT_WORDS and stats.get("box_share", 0) < 0.35:
        return "text"
    return None


def score(stats: dict[str, Any]) -> float:
    """Higher: more like a picture."""
    return round(stats.get("mid", 0) * 2 + stats.get("box_share", 0), 4)


def contact_sheets(items: Sequence[tuple[str, Path]], out_stem: Path,
                   per_sheet: int = SHEET_PER, cols: int = SHEET_COLS,
                   thumb_height: int = THUMB_HEIGHT) -> list[Path]:
    """Labelled thumbnails, ``per_sheet`` to a sheet: ``<stem>_1.jpg`` ...
    Returns the sheet paths."""
    from PIL import Image, ImageDraw

    out_stem = Path(out_stem)
    out_stem.parent.mkdir(parents=True, exist_ok=True)
    sheets: list[Path] = []
    for n, start in enumerate(range(0, len(items), per_sheet), 1):
        batch = items[start:start + per_sheet]
        thumbs = []
        for label, path in batch:
            try:
                with Image.open(path) as opened:
                    image = opened.convert("RGB")
            except Exception:  # noqa: BLE001 - an unreadable download: a grey tile
                image = Image.new("RGB", (180, thumb_height), (128, 128, 128))
            scale = thumb_height / image.height
            thumbs.append((label, image.resize((max(1, round(image.width * scale)), thumb_height))))
        cell_w = max(t.width for _, t in thumbs) + 10
        cell_h = thumb_height + 28
        rows = (len(thumbs) + cols - 1) // cols
        sheet = Image.new("RGB", (cell_w * min(cols, len(thumbs)), cell_h * rows), "white")
        draw = ImageDraw.Draw(sheet)
        for i, (label, thumb) in enumerate(thumbs):
            x, y = (i % cols) * cell_w + 5, (i // cols) * cell_h + 22
            sheet.paste(thumb, (x, y))
            draw.text((x, y - 18), label, fill=(180, 0, 0))
        path = out_stem.with_name(f"{out_stem.name}_{n}.jpg")
        sheet.save(path, quality=82)
        sheets.append(path)
    return sheets
