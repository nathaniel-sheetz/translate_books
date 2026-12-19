"""
Whether pictures are the same picture.

Two uses, both on upright cuts and both with
:func:`src.image_pass.inventory.picture_similarity` (a 16 x 16 grey signature,
correlated; 1.0 is identical):

- **One plate, several scans.** The agent groups leaves into plates by looking
  at small contact sheets. A cut that does not resemble the plate's other cuts
  is a misread leaf, or a different plate: it is reported, not dropped.
- **A plate the book already has.** A Gutenberg book may carry some of the
  plates already, often as small or poor copies. A plate that matches one of
  the book's images is a better scan of that image (it replaces it, under its
  own filename), not a new figure.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from src.image_pass.inventory import picture_similarity

SAME_PLATE = 0.80  # below this, a cut is not like the plate's other cuts
SAME_AS_BOOK = 0.85  # at or above this, a plate is one of the book's images


def consistency(cuts: dict[str, Path], reference: Optional[str] = None) -> dict[str, Optional[float]]:
    """Each cut's likeness to the ``reference`` cut (default: the first)."""
    if not cuts:
        return {}
    ref = reference if reference in cuts else next(iter(cuts))
    return {sid: (1.0 if sid == ref else _round(picture_similarity(cuts[ref], path)))
            for sid, path in cuts.items()}


def book_matches(cut: Path, book_images: list[tuple[str, Path]],
                 threshold: float = SAME_AS_BOOK) -> list[dict[str, Any]]:
    """The book's images this cut looks like, best first: ``[{image, score}]``."""
    out = []
    for key, path in book_images:
        score = picture_similarity(cut, path)
        if score is not None and score >= threshold:
            out.append({"image": key, "score": _round(score)})
    return sorted(out, key=lambda row: -row["score"])


def _round(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 3)
