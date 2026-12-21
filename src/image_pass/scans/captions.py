"""
The list of illustrations, read from a scan's OCR text.

A period edition lists its plates near the front, one per entry, each closed by
where the plate is: "Frontispiece", or the page it faces::

    ILLUSTRATIONS
    "SHE FOUND HERSELF IN THE GREAT DIM LIBRARY" . . . Frontispiece
    "ARE YOU MISS—POLLYANNA?" SHE FALTERED . . . . . . 18
    FLUNG HERSELF INTO HER AUNT'S SCANDALIZED,
        UNYIELDING LAP . . . . . . . . . . . . . . . . 26

An entry may run over two lines. Leader dots, the "PAGE" column heading and the
running head are dropped. Captions in small capitals come back in capitals; the
agent restores their case from the book's text.
"""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence

HEADING_RE = re.compile(r"\b(LIST\s+OF\s+)?ILLUSTRATIONS\b|\bLIST\s+OF\s+PLATES\b", re.I)
END_RE = re.compile(
    r"^(?P<text>.*?)[\s.·•…_]*\b(?:(?P<front>frontispiece)|(?:facing\s+(?:page\s+)?)?(?P<page>\d{1,4}|[ivxlc]{1,7}))\s*$",
    re.I)
SKIP_RE = re.compile(r"^\s*(page|facing\s+page|illustrations?|list of illustrations)\s*$", re.I)
SEARCH_PAGES = 30
CHAPTER_RE = re.compile(r"^\s*(chapter|contents)\b", re.I)
MAX_CAPTION = 160  # longer is prose run together by the OCR, not an entry


def find_list(pages: Sequence[str]) -> Optional[int]:
    """The index of the page that opens the list, among the first pages."""
    for i, text in enumerate(pages[:SEARCH_PAGES]):
        head = "\n".join(text.strip().splitlines()[:6])
        if HEADING_RE.search(head):
            return i
    return None


def _clean(text: str) -> str:
    text = re.sub(r"[.·•…_]{2,}", " ", text)
    text = re.sub(r"(\s\.){2,}", " ", text)
    return " ".join(text.split()).strip(" .,")


def parse(pages: Sequence[str]) -> list[dict[str, Any]]:
    """``[{caption, facing_page}]`` in list order; ``facing_page`` is
    ``"frontispiece"`` or the page number as printed. Empty when there is no
    list."""
    start = find_list(pages)
    if start is None:
        return []
    out: list[dict[str, Any]] = []
    pending: list[str] = []
    for n, text in enumerate(pages[start:start + 3]):
        lines = [ln.strip() for ln in text.splitlines()]
        if n and (not out or any(CHAPTER_RE.match(ln) for ln in lines[:4])):
            break  # the list ended: the text begins
        for line in lines:
            if CHAPTER_RE.match(line):
                return out
            if not line or SKIP_RE.match(line) or HEADING_RE.fullmatch(line.strip()):
                continue
            match = END_RE.match(line)
            if match and (match.group("front") or match.group("page")):
                caption = _clean(" ".join(pending + [match.group("text")]))
                pending = []
                if (len(caption.split()) < 2 or len(caption) > MAX_CAPTION
                        or HEADING_RE.fullmatch(caption)):
                    continue  # a running head, a "CHAPTER 1"
                where = "frontispiece" if match.group("front") else match.group("page")
                out.append({"caption": caption, "facing_page": where.lower()})
            else:
                pending.append(line)
                if len(pending) > 3:  # not an entry running on: prose, a heading
                    pending = pending[-1:]
    return out
