"""
Wikimedia Commons: single pictures, each under its own licence.

A Commons search returns files, not books, and many of its hits for an old book
are the whole book again (a PDF or DjVu mirrored from the Internet Archive).
Only single raster pictures are kept: a whole book is better read from its
Archive item, which has page numbers and OCR.

Every file carries its licence in ``extmetadata``. One is offered only when it
is free to put in a book that is sold:

- public domain (``Copyrighted: False``, a ``pd`` licence) or CC0, or
- CC BY / CC BY-SA, with the attribution the licence asks for recorded beside
  the plate, for ``book-metadata`` to print, or
- no licence of its own but dated before the public-domain cutoff (the
  Archive's book pictures, mirrored through Flickr as "No restrictions").

Commons keeps only files free in the United States and their country of origin,
so its ``pd`` is taken as it stands. Everything else is left out and counted.

One search is one source; its files are its "leaves", numbered from 1 in the
order Commons ranked them.
"""

from __future__ import annotations

import html
import json
import re
import time
from typing import Any, Callable, Optional
from urllib.parse import urlencode

API = "https://commons.wikimedia.org/w/api.php"
SEARCH_LIMIT = 50
THUMB_WIDTH = 400
# Past this size, or in a format a browser or the cutter reads badly, the file
# is taken as Commons' own 3000 px rendering instead of the original.
BIG_WIDTH = 3000
MAX_ORIGINAL_BYTES = 40 * 1024 * 1024
RASTER = ("image/jpeg", "image/png", "image/gif", "image/webp", "image/tiff")
DIRECT = ("image/jpeg", "image/png")
BUSY_CODES = ("cirrussearch-too-busy-error", "maxlag", "ratelimited")
BUSY_WAITS = (5, 15, 30)
_FIELDS = ("LicenseShortName|License|Artist|Credit|DateTimeOriginal|ImageDescription|"
           "AttributionRequired|Copyrighted|UsageTerms|ObjectName")

Fetch = Callable[[str], bytes]


def strip_html(value: Any) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _meta(info: dict[str, Any], field: str) -> str:
    raw = (info.get("extmetadata") or {}).get(field)
    return strip_html(raw.get("value") if isinstance(raw, dict) else raw)


def licence_of(info: dict[str, Any], title: str = "") -> tuple[bool, str, Optional[str]]:
    """``(usable, why, attribution)``: ``attribution`` is the credit line a CC
    BY licence asks for, ``None`` when none is needed.

    A file under no licence of its own ("No known copyright restrictions", as
    the Archive's book pictures mirrored through Flickr are) is offered by the
    same rule as a scan: dated, or named with a year, before the cutoff."""
    from src.image_pass import scans as sc

    licence = _meta(info, "License").lower()
    short = _meta(info, "LicenseShortName") or licence or "no licence given"
    if _meta(info, "Copyrighted").lower() == "false" or licence.startswith("pd") \
            or licence == "cc0" or short.lower().startswith("public domain"):
        return True, f"Wikimedia Commons: {short}", None
    if re.fullmatch(r"cc-by(-sa)?(-\d(\.\d)?)?(-[a-z]+)?", licence):
        artist = _meta(info, "Artist") or _meta(info, "Credit") or "unknown author"
        return True, f"Wikimedia Commons: {short}", f"{artist}, {short}, via Wikimedia Commons"
    # Only for a file with no licence of its own: a GFDL or Free Art file asks for
    # a credit this rule would not give.
    labels = f"{licence} {_meta(info, 'LicenseShortName')}".lower()
    unlicensed = "no restriction" in labels or "no known copyright restriction" in labels \
        or not labels.strip()
    year = sc.year_of(_meta(info, "DateTimeOriginal")) or sc.year_of(title)
    if unlicensed and year and year < sc.pd_cutoff():
        return True, f"Wikimedia Commons: {short}; published {year}, before {sc.pd_cutoff()}", None
    return False, f"not a free licence for a sold book: {short}", None


def search_url(query: str, limit: int = SEARCH_LIMIT) -> str:
    return API + "?" + urlencode({
        "action": "query", "format": "json", "formatversion": "2",
        "generator": "search", "gsrnamespace": "6", "gsrlimit": str(limit),
        # Pictures only: Commons' own filter keeps the whole-book PDFs out.
        "gsrsearch": f"{query} filetype:bitmap",
        "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata",
        "iiurlwidth": str(THUMB_WIDTH), "iiextmetadatafilter": _FIELDS,
    })


def big_url(titles: list[str]) -> str:
    return API + "?" + urlencode({
        "action": "query", "format": "json", "formatversion": "2",
        "titles": "|".join(titles), "prop": "imageinfo", "iiprop": "url",
        "iiurlwidth": str(BIG_WIDTH),
    })


def _ask(url: str, fetch: Fetch, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """One API call, waited out while Commons says its search is busy."""
    for wait in (*BUSY_WAITS, None):
        doc = json.loads(fetch(url))
        error = doc.get("error") if isinstance(doc, dict) else None
        if not error:
            return doc
        if error.get("code") not in BUSY_CODES or wait is None:
            raise OSError(f"Commons: {error.get('info') or error.get('code')}")
        sleep(wait)
    raise OSError("Commons: still busy")  # pragma: no cover - the loop returns or raises


def search(query: str, fetch: Fetch, limit: int = SEARCH_LIMIT,
           sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """``{files, rejected}``: the usable pictures in Commons' order, and the
    hits left out with why."""
    doc = _ask(search_url(query, limit), fetch, sleep)
    pages = sorted((doc.get("query") or {}).get("pages") or [], key=lambda p: p.get("index", 0))
    files, rejected = [], []
    for page in pages:
        info = (page.get("imageinfo") or [{}])[0]
        title = page.get("title") or ""
        mime = info.get("mime") or ""
        if mime not in RASTER:
            rejected.append({"title": title, "why": f"not a single picture ({mime or 'unknown'})"})
            continue
        ok, why, attribution = licence_of(info, title)
        if not ok:
            rejected.append({"title": title, "why": why})
            continue
        direct = mime in DIRECT and (info.get("size") or 0) <= MAX_ORIGINAL_BYTES
        files.append({
            "leaf": len(files) + 1,
            "title": title,
            "page": info.get("descriptionurl"),
            "url": info.get("url") if direct else None,
            "thumb": info.get("thumburl"),
            "width": info.get("width"), "height": info.get("height"),
            "mime": mime, "bytes": info.get("size"),
            "licence": why, "attribution": attribution,
            "artist": _meta(info, "Artist") or None,
            "date": _meta(info, "DateTimeOriginal") or None,
            "description": _meta(info, "ImageDescription")[:300] or None,
        })
    need_big = [f for f in files if not f["url"]]
    for start in range(0, len(need_big), 50):
        batch = need_big[start:start + 50]
        got = _ask(big_url([f["title"] for f in batch]), fetch, sleep)
        by_title = {p.get("title"): (p.get("imageinfo") or [{}])[0]
                    for p in (got.get("query") or {}).get("pages") or []}
        for f in batch:
            f["url"] = by_title.get(f["title"], {}).get("thumburl")
    kept = [f for f in files if f["url"]]
    for leaf, f in enumerate(kept, 1):
        f["leaf"] = leaf
    return {"files": kept, "rejected": rejected}
