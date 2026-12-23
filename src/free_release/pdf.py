"""The free edition as a PDF, made from the free EPUB with Calibre.

Archive.org builds its online reader, its search index and its plain-text file
from a PDF; an item that holds only an EPUB gets none of them. The page is half
a letter sheet, so a family can print two pages to a sheet.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote

from src.free_release.book import file_hash, read_json, work_dir

RECORD_FILE = "pdf.json"
#: Share of the EPUB's words the PDF's text may miss before the check fails.
MAX_MISSING = 0.005
_CALIBRE = Path(r"C:\Program Files\Calibre2\ebook-convert.exe")
_TIMEOUT = 600

EXTRA_CSS = """\
a { color: inherit; text-decoration: none; }
a[href^="http"] { text-decoration: underline; }
h1, h2 { page-break-after: avoid; }
p { widows: 2; orphans: 2; }
"""

OPTIONS = [
    "--custom-size", "5.5x8.5", "--unit", "inch",
    "--pdf-page-margin-left", "48", "--pdf-page-margin-right", "48",
    "--pdf-page-margin-top", "50", "--pdf-page-margin-bottom", "54",
    "--pdf-serif-family", "Georgia", "--pdf-standard-font", "serif",
    "--pdf-default-font-size", "15",
    "--pdf-page-numbers", "--preserve-cover-aspect-ratio",
]

_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
_HEAD_RE = re.compile(r"<head\b.*?</head>", re.IGNORECASE | re.DOTALL)
_IMG_RE = re.compile(r"<(?:img|image)\b", re.IGNORECASE)


def find_converter() -> Optional[str]:
    return shutil.which("ebook-convert") or (str(_CALIBRE) if _CALIBRE.exists() else None)


def _words(text: str) -> Counter:
    return Counter(_WORD_RE.findall(unicodedata.normalize("NFKC", text).lower()))


def epub_contents(epub: Path) -> tuple[Counter, int]:
    """``(words, pictures)`` of the pages in reading order."""
    from src.epub_readback import plain
    from src.kdp.verify import read_opf

    got = read_opf(epub)
    pages = [got["texts"].get(unquote(href), "") for href in got["spine"]]
    words: Counter = Counter()
    for page in pages:
        words.update(_words(plain(_HEAD_RE.sub(" ", page))))
    return words, sum(len(_IMG_RE.findall(page)) for page in pages)


def pdf_contents(pdf: Path) -> dict[str, Any]:
    """``{pages, words, pictures, cover}``. The cover is page 1: ``cover`` is the share of it
    a picture fills, and ``pictures`` counts the other pages, as the EPUB's reading order does."""
    try:
        import pymupdf
    except ImportError as exc:  # pragma: no cover - environment
        raise RuntimeError("checking the PDF needs PyMuPDF: pip install -r "
                           "requirements-release.txt") from exc
    words: Counter = Counter()
    pictures = 0
    cover = 0.0
    with pymupdf.open(pdf) as doc:
        for number, page in enumerate(doc):
            words.update(_words(page.get_text()))
            boxes = [pymupdf.Rect(i["bbox"]) & page.rect for i in page.get_image_info()]
            if number:
                pictures += len(boxes)
            elif boxes:
                cover = max(b.get_area() for b in boxes) / page.rect.get_area()
        return {"pages": len(doc), "words": words, "pictures": pictures, "cover": round(cover, 3)}


def compare(epub_words: Counter, epub_pictures: int, got: dict[str, Any]) -> list[dict[str, Any]]:
    missing = epub_words - got["words"]
    total = sum(epub_words.values())
    share = sum(missing.values()) / total if total else 1.0
    worst = ", ".join(w for w, _ in missing.most_common(8))
    return [
        {"check": "text", "ok": share <= MAX_MISSING,
         "detail": f"{sum(missing.values())} of {total} words missing"
                   + (f" ({worst})" if worst else "")},
        {"check": "pictures", "ok": got["pictures"] >= epub_pictures,
         "detail": f"{got['pictures']} in the PDF, {epub_pictures} in the EPUB"},
        {"check": "cover", "ok": got["cover"] >= 0.7,
         "detail": f"a picture fills {got['cover']:.0%} of page 1"},
    ]


def build(book: dict[str, Any], *, run=subprocess.run) -> dict[str, Any]:
    """Convert the free EPUB, check the result and record both files' hashes."""
    epub, pdf = book["epub"], book["pdf"]
    if not epub.exists():
        return {"ok": False, "error": f"{epub} not found: build it with --target libre"}
    converter = find_converter()
    if not converter:
        return {"ok": False, "error": "ebook-convert not found: install Calibre "
                                      "(https://calibre-ebook.com)"}
    with tempfile.TemporaryDirectory(prefix="free-release-") as tmp:
        css, out = Path(tmp) / "extra.css", Path(tmp) / "book.pdf"
        css.write_text(EXTRA_CSS, encoding="utf-8")
        done = run([converter, str(epub), str(out), *OPTIONS, "--extra-css", str(css)],
                   capture_output=True, text=True, encoding="utf-8", errors="replace",
                   timeout=_TIMEOUT)
        if done.returncode or not out.exists():
            tail = "\n".join(((done.stderr or "") + (done.stdout or "")).splitlines()[-8:])
            return {"ok": False, "error": f"ebook-convert failed: {tail}"}
        partial = pdf.with_suffix(".pdf.partial")
        shutil.copyfile(out, partial)
        os.replace(partial, pdf)
    got = pdf_contents(pdf)
    checks = compare(*epub_contents(epub), got)
    record = {
        "ok": all(c["ok"] for c in checks), "pdf": str(pdf), "pages": got["pages"],
        "bytes": pdf.stat().st_size, "epub_sha256": file_hash(epub),
        "pdf_sha256": file_hash(pdf), "checks": checks,
    }
    folder = work_dir(book["project_dir"])
    folder.mkdir(parents=True, exist_ok=True)
    (folder / RECORD_FILE).write_text(json.dumps(record, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    return record


def load_record(project_dir: Path) -> dict[str, Any]:
    return read_json(work_dir(project_dir) / RECORD_FILE)


def problems(book: dict[str, Any], record: dict[str, Any]) -> list[str]:
    """Why this PDF may not go out: missing, unchecked, failed, or made from another EPUB."""
    pdf = book["pdf"]
    if not pdf.exists():
        return [f"{pdf} not found: run the pdf command"]
    if not record or record.get("pdf_sha256") != file_hash(pdf):
        return [f"{pdf.name} was not made or checked by the pdf command: run it"]
    if record.get("epub_sha256") != file_hash(book["epub"]):
        return [f"{pdf.name} was made from another build of the EPUB: run the pdf command again"]
    return [f"PDF check {c['check']}: {c['detail']}" for c in record.get("checks", [])
            if not c["ok"]]
