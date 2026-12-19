"""
A scan of the user's own: a folder of page images, or a PDF.

There is no page-number map and no OCR, so every page is a candidate and the
pages are told apart by their ink (:mod:`src.image_pass.scans.leaves`). A
"leaf" is the page's position, from 1: in a folder, the image files in natural
name order; in a PDF, its pages.

A PDF needs PyMuPDF (``pip install pymupdf``), and only to render its pages;
without it a PDF source is refused with that instruction, and a folder of
images still works.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from src.image_pass import IMAGE_SUFFIXES

PDF_DPI = 300
SOURCE_SUFFIXES = tuple(IMAGE_SUFFIXES) + (".tif", ".tiff", ".jp2")


def _natural(path: Path) -> list:
    return [int(part) if part.isdigit() else part.lower()
            for part in re.split(r"(\d+)", path.name)]


def kind_of(path: Path) -> Optional[str]:
    path = Path(path)
    if path.is_dir():
        return "folder"
    if path.is_file() and path.suffix.lower() == ".pdf":
        return "pdf"
    return None


def folder_pages(path: Path) -> list[Path]:
    return sorted((p for p in Path(path).iterdir()
                   if p.is_file() and p.suffix.lower() in SOURCE_SUFFIXES), key=_natural)


def pdf_module():
    """PyMuPDF, or None when it is not installed."""
    try:
        import fitz  # type: ignore[import-not-found]
    except ImportError:
        return None
    return fitz


def page_count(path: Path) -> int:
    path = Path(path)
    if kind_of(path) == "folder":
        return len(folder_pages(path))
    fitz = pdf_module()
    if fitz is None:
        raise RuntimeError("reading a PDF needs PyMuPDF: pip install pymupdf")
    with fitz.open(path) as doc:
        return doc.page_count


def render_page(path: Path, leaf: int, out: Path, dpi: int = PDF_DPI) -> Path:
    """Page ``leaf`` (from 1) as an image file at ``out``; a folder's page is
    converted to JPEG, a PDF's rendered at ``dpi``."""
    from PIL import Image

    path, out = Path(path), Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if kind_of(path) == "folder":
        pages = folder_pages(path)
        if not 1 <= leaf <= len(pages):
            raise IndexError(f"page {leaf} is not in {path} ({len(pages)} pages)")
        with Image.open(pages[leaf - 1]) as image:
            image.convert("RGB").save(out, quality=95)
        return out
    fitz = pdf_module()
    if fitz is None:
        raise RuntimeError("reading a PDF needs PyMuPDF: pip install pymupdf")
    with fitz.open(path) as doc:
        if not 1 <= leaf <= doc.page_count:
            raise IndexError(f"page {leaf} is not in {path} ({doc.page_count} pages)")
        pix = doc[leaf - 1].get_pixmap(dpi=dpi)
        tmp = out.with_suffix(".png")
        pix.save(str(tmp))
    with Image.open(tmp) as image:
        image.convert("RGB").save(out, quality=95)
    tmp.unlink(missing_ok=True)
    return out
