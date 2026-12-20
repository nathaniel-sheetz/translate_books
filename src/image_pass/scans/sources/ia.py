"""
The Internet Archive: search for scans of a book, and read one scan's pages.

What a scan offers, and how it is reached (all public, no login):

- ``/advancedsearch.php``: items by title and creator.
- ``/metadata/<id>``: the item's date, holder, lending status and file list.
  An ``access-restricted-item`` is lent, not downloadable: it is skipped.
- ``<id>_page_numbers.json``: the printed page number the Archive read on each
  leaf. A plate is printed apart from the text, on a leaf with no number.
- ``<id>_hocr_searchtext.txt.gz`` + ``<id>_hocr_pageindex.json.gz``: the OCR
  text, page by page (for the list of illustrations, and to drop text pages).
- a page image: a member of the item's ``_jp2.zip``, served as a JPEG at
  ``reduce`` 0 (full size) to 5 (1/32).

A leaf number here is the number in the page image's name (``<id>_0035.jp2`` is
leaf 35), which is also what ``_page_numbers.json`` calls ``leafNum``.
"""

from __future__ import annotations

import gzip
import json
import urllib.parse
from typing import Any, Optional

from src.image_pass.scans import Fetch, fetch_json, http_get, year_of

BASE = "https://archive.org"
SEARCH_FIELDS = ("identifier", "title", "creator", "date", "year", "contributor",
                 "publisher", "imagecount", "access-restricted-item")


def _quote_term(text: str) -> str:
    """A search term with the query syntax's own characters taken out."""
    cleaned = "".join(ch if ch.isalnum() or ch in " -'" else " " for ch in text)
    return " ".join(cleaned.split())


def search_url(title: str, author: Optional[str] = None, rows: int = 100) -> str:
    query = f"title:({_quote_term(title)}) AND mediatype:texts"
    if author:
        query += f" AND creator:({_quote_term(author)})"
    params = [("q", query), ("rows", str(rows)), ("page", "1"), ("output", "json")]
    params += [("fl[]", field) for field in SEARCH_FIELDS]
    return f"{BASE}/advancedsearch.php?{urllib.parse.urlencode(params)}"


def _first(value: Any) -> Any:
    return value[0] if isinstance(value, list) and value else value


def search(title: str, author: Optional[str] = None, *, rows: int = 100,
           fetch: Fetch = http_get) -> list[dict[str, Any]]:
    """Scans whose title (and creator) match, newest metadata as the Archive
    gives it. Each: ``{id, title, creator, date, year, holder, imagecount,
    restricted, url}``."""
    doc = fetch_json(search_url(title, author, rows), fetch)
    out = []
    for row in (doc.get("response") or {}).get("docs") or []:
        ident = row.get("identifier")
        if not ident:
            continue
        date = _first(row.get("date")) or _first(row.get("year"))
        out.append({
            "id": ident,
            "title": _first(row.get("title")),
            "creator": _first(row.get("creator")),
            "date": date,
            "year": year_of(date),
            "holder": _first(row.get("contributor")),
            "publisher": _first(row.get("publisher")),
            "imagecount": _int(row.get("imagecount")),
            "restricted": str(_first(row.get("access-restricted-item")) or "").lower() == "true",
            "url": f"{BASE}/details/{ident}",
        })
    return out


def _int(value: Any) -> Optional[int]:
    try:
        return int(_first(value))
    except (TypeError, ValueError):
        return None


def zip_name(ident: str, files: list[dict[str, Any]]) -> Optional[str]:
    """The page-image archive: the derivative ``_jp2.zip`` (never the uncropped
    ``_orig_jp2``), a ``.zip`` before a ``.tar``. Some uploads put spaces or
    brackets in the name ("Grandfather Frog (1922)_jp2.zip"), so it is read from
    the file list, not guessed. None when the item has none."""
    names = [str(f.get("name") or "") for f in files]
    names = [n for n in names if "/" not in n]
    found = [n for n in names if n.endswith(("_jp2.zip", "_jp2.tar"))
             and not n.endswith(("_orig_jp2.zip", "_orig_jp2.tar"))]
    found.sort(key=lambda n: not n.endswith(".zip"))
    return found[0] if found else None


def item(ident: str, fetch: Fetch = http_get) -> dict[str, Any]:
    """One scan's metadata: ``{id, title, creator, date, year, holder,
    restricted, imagecount, zip, has_page_numbers, has_hocr}``."""
    doc = fetch_json(f"{BASE}/metadata/{urllib.parse.quote(ident)}", fetch)
    meta = doc.get("metadata") or {}
    files = doc.get("files") or []
    names = {str(f.get("name") or "") for f in files}
    date = _first(meta.get("date")) or _first(meta.get("year"))
    return {
        "id": ident,
        "title": _first(meta.get("title")),
        "creator": _first(meta.get("creator")),
        "date": date,
        "year": year_of(date),
        "holder": _first(meta.get("contributor")),
        "publisher": _first(meta.get("publisher")),
        "restricted": str(_first(meta.get("access-restricted-item")) or "").lower() == "true",
        "imagecount": _int(meta.get("imagecount")),
        "zip": zip_name(ident, files),
        "has_page_numbers": f"{ident}_page_numbers.json" in names,
        "has_hocr": f"{ident}_hocr_searchtext.txt.gz" in names
        and f"{ident}_hocr_pageindex.json.gz" in names,
        "url": f"{BASE}/details/{ident}",
    }


def page_numbers(ident: str, fetch: Fetch = http_get) -> list[dict[str, Any]]:
    """``[{leaf, number}]`` in scan order; ``number`` is "" on an unnumbered leaf."""
    doc = fetch_json(f"{BASE}/download/{urllib.parse.quote(ident)}/"
                     f"{urllib.parse.quote(ident)}_page_numbers.json", fetch)
    out = []
    for page in doc.get("pages") or []:
        leaf = _int(page.get("leafNum"))
        if leaf is not None:
            out.append({"leaf": leaf, "number": str(page.get("pageNumber") or "")})
    return out


def hocr_pages(ident: str, fetch: Fetch = http_get) -> list[str]:
    """The OCR text of each page, in scan order (the order of
    ``_page_numbers.json``'s pages)."""
    q = urllib.parse.quote(ident)
    text = gzip.decompress(fetch(f"{BASE}/download/{q}/{q}_hocr_searchtext.txt.gz"))
    index = json.loads(gzip.decompress(fetch(f"{BASE}/download/{q}/{q}_hocr_pageindex.json.gz")))
    body = text.decode("utf-8", errors="replace")
    return [body[int(row[0]):int(row[1])] for row in index if isinstance(row, list) and len(row) >= 2]


def leaf_url(ident: str, zip_file: str, leaf: int, reduce: int = 0) -> str:
    """A page image as a JPEG. ``reduce`` halves the size that many times."""
    folder = zip_file[: -len(".zip")]  # or .tar: the same length
    stem = folder[: -len("_jp2")]
    member = f"{folder}/{stem}_{leaf:04d}.jp2"
    return (f"{BASE}/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(zip_file)}/"
            f"{urllib.parse.quote(member, safe='')}?ext=jpg&reduce={int(reduce)}")


CAPTION_WORDS = 40  # at most this many OCR words: a page that may hold only a caption
NEAR_LEAVES = 4  # how far the page map can be off where it counted plates as pages


def candidate_leaves(numbers: list[dict[str, Any]],
                     words: Optional[dict[int, int]] = None,
                     misnumbered: Optional[set[int]] = None) -> list[dict[str, Any]]:
    """Leaves that could carry a plate: those with no printed number, from the
    first numbered page's neighbourhood on (a frontispiece faces the title
    page, so a few leaves before page 1 are kept), each with the page it
    follows. The covers and the endpapers before them are left out.

    A leaf in ``misnumbered`` (:func:`misnumbered_leaves`) is taken as
    unnumbered: its row carries ``numbered_as``, and its number is not the page
    the leaves after it follow."""
    misnumbered = misnumbered or set()
    numbered = [i for i, row in enumerate(numbers)
                if row["number"] and row["leaf"] not in misnumbered]
    if not numbered:
        return [{"leaf": row["leaf"], "after": None, "words": (words or {}).get(row["leaf"])}
                for row in numbers]
    start = max(0, numbered[0] - 12)
    out, previous = [], None
    for i, row in enumerate(numbers):
        if row["number"] and row["leaf"] not in misnumbered:
            previous = row["number"]
            continue
        if i < start:
            continue
        found = {"leaf": row["leaf"], "after": previous,
                 "words": (words or {}).get(row["leaf"])}
        if row["number"]:
            found["numbered_as"] = row["number"]
        out.append(found)
    return out


def misnumbered_leaves(numbers: list[dict[str, Any]], pages: list[str]) -> set[int]:
    """Numbered leaves that are probably plates. The Archive's page map can
    number a run of leaves straight through, a plate and its blank back
    included (dealingswithfair00macd: the plate after p. 88 numbered 89, the
    real p. 89 two leaves on), and :func:`candidate_leaves` would then never
    offer the plate. Such a leaf's OCR is no longer than a caption and does not
    show the number the map gave it. Empty where the OCR cannot be lined up."""
    index = page_index(numbers, pages)
    out = set()
    for row in numbers:
        i = index.get(row["leaf"])
        if not row["number"] or i is None:
            continue
        text = pages[i]
        if len(text.split()) <= CAPTION_WORDS and not _shows_number(text, row["number"]):
            out.add(row["leaf"])
    return out


def _shows_number(text: str, number: str) -> bool:
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    edge = lines[:3] + lines[-3:]
    return any(number in ln.replace(",", " ").replace(".", " ").split() for ln in edge)


def page_index(numbers: list[dict[str, Any]], pages: list[str]) -> dict[int, int]:
    """``{leaf: index into pages}``. The OCR is sometimes one page per entry of
    the page-number map and sometimes one per image of the scan (from image 0,
    the map skipping some): the mapping kept is the one under which most
    numbered leaves' OCR shows their own printed number in a head or foot
    line. Empty when none does."""
    if not pages or not numbers:
        return {}
    ways = {
        "position": {row["leaf"]: i for i, row in enumerate(numbers)},
        "leaf": {row["leaf"]: row["leaf"] for row in numbers},
        "leaf-1": {row["leaf"]: row["leaf"] - 1 for row in numbers},
    }
    numbered = [row for row in numbers if row["number"].isdigit()]
    sample = numbered[:: max(1, len(numbered) // 60)]
    best, best_hits = {}, 0
    for way in ways.values():
        hits = sum(1 for row in sample if 0 <= way[row["leaf"]] < len(pages)
                   and _shows_number(pages[way[row["leaf"]]], row["number"]))
        if hits > best_hits:
            best, best_hits = way, hits
    if not sample or best_hits < max(2, len(sample) // 3):
        return {}
    return {leaf: i for leaf, i in best.items() if 0 <= i < len(pages)}


def words_by_leaf(numbers: list[dict[str, Any]], pages: list[str]) -> dict[int, int]:
    """Word count of each leaf's OCR text; empty where the OCR cannot be lined
    up with the leaves (then nothing is dropped for having text)."""
    index = page_index(numbers, pages)
    return {leaf: len(pages[i].split()) for leaf, i in index.items()}


def facing_text(numbers: list[dict[str, Any]], pages: list[str], page: str) -> Optional[str]:
    """The OCR text of the printed page numbered ``page``, or None.

    Where the page map counted a plate as a page, the leaf it calls ``page``
    is not that page: then the nearest leaf whose OCR shows the number in a
    head or foot line is taken instead (the map's own leaf when none does)."""
    page = str(page)
    index = page_index(numbers, pages)
    for pos, row in enumerate(numbers):
        if row["number"] != page or row["leaf"] not in index:
            continue
        text = pages[index[row["leaf"]]]
        if _shows_number(text, page):
            return text
        near = range(max(0, pos - NEAR_LEAVES), min(len(numbers), pos + NEAR_LEAVES + 1))
        for k in sorted(near, key=lambda k: abs(k - pos)):
            leaf = numbers[k]["leaf"]
            if leaf in index and _shows_number(pages[index[leaf]], page):
                return pages[index[leaf]]
        return text
    return None
