"""
Pictures from scans: a book's illustrations, found in a scanned edition, cut
out, and brought into the book.

A Gutenberg transcription often leaves its plates out, or carries them as
thumbnails. The same edition, or another one, is usually scanned on the
Internet Archive, or the user has a scan or PDF of their own. This package is
the deterministic half of bringing those pictures in:

- :mod:`sources.ia`, :mod:`sources.commons`, :mod:`sources.local`: where the scans come from (search,
  page images at any size, the page-number map, the OCR text).
- :mod:`leaves`: which leaves of a scan could be plates, and contact sheets of
  them for the agent to look at.
- :mod:`captions`: the list of illustrations read from the OCR text.
- :mod:`cut`: the picture cut out of its page, snapped to its printed frame,
  turned upright, toned and sized for the book.
- :mod:`quality`: measures that rank one scan's cut of a plate against another's.
- :mod:`match`: whether the cuts of one plate are the same picture, and whether
  a plate is a picture the book already has.
- :mod:`pipeline`: the commands, over one state file.

**Division of labour, as in the rest of image-pass.** Code fetches, measures and
cuts. The agent looks at the contact sheets and says which leaf is which plate
(``scans triage``). The user picks the scan each plate is taken from. Nothing
reaches the book from here: a new picture goes in through ``src/figures.py``
(``harness figures``), which writes the text; a better scan of a picture the book
already has goes in through ``image_pass.py apply``, under its own filename.

State lives in ``<project>/.harness/images/scans/``: ``scans.json`` (the sources,
the plates, the cuts and picks), ``cache/<source>/`` (downloaded pages: untrusted,
only ever decoded by Pillow), ``cuts/<plate>/<source>.jpg`` (book size) and
``full/<plate>/<source>.jpg`` (full resolution, kept).

**Public domain, by the date on the scan.** An edition scanned from a printing
dated before the US cutoff (published more than 95 years before this year) is in
the public domain there, and so are its pictures: a printing's date is never
earlier than the first publication's. A later printing may carry pictures first
published long before, but it may also carry new ones; it is offered only when
the user gives the year the pictures were first published.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any, Callable, Optional

from src.image_pass import work_dir

STATE_FILE = "scans.json"
STATE_VERSION = 1

# US: works published more than 95 years ago (before 1931, in 2026).
PD_TERM_YEARS = 95

# A generic client name: nothing about the user goes to an outside service.
USER_AGENT = "translate-books-image-pass/1.0 (public-domain illustration research)"

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

ROTATIONS = ("none", "cw", "ccw", "180")
TONES = ("auto", "gray", "color")

DEFAULT_MAX_WIDTH = 1000
DEFAULT_QUALITY = 80
FULL_QUALITY = 92

# ``.harness/config.json`` keys (``harness.py config-set``).
MAX_WIDTH_KEY = "figure_max_width"
QUALITY_KEY = "figure_quality"

Fetch = Callable[[str], bytes]


# ── paths and state ─────────────────────────────────────────────────────────


def scans_dir(project_dir: Path) -> Path:
    return work_dir(project_dir) / "scans"


def state_path(project_dir: Path) -> Path:
    return scans_dir(project_dir) / STATE_FILE


def cache_dir(project_dir: Path, source_id: str) -> Path:
    return scans_dir(project_dir) / "cache" / source_id


def cut_path(project_dir: Path, plate: str, source_id: str) -> Path:
    return scans_dir(project_dir) / "cuts" / plate / f"{source_id}.jpg"


def full_path(project_dir: Path, plate: str, source_id: str) -> Path:
    return scans_dir(project_dir) / "full" / plate / f"{source_id}.jpg"


def empty_state() -> dict[str, Any]:
    return {"version": STATE_VERSION, "query": {}, "sources": {}, "plates": {},
            "not_plates": {}}


def load_state(project_dir: Path) -> dict[str, Any]:
    path = state_path(project_dir)
    if not path.is_file():
        return empty_state()
    doc = json.loads(path.read_text(encoding="utf-8"))
    for key, value in empty_state().items():
        doc.setdefault(key, value)
    return doc


def save_state(project_dir: Path, state: dict[str, Any]) -> Path:
    path = state_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return path


def is_safe_id(value: Any) -> bool:
    return isinstance(value, str) and bool(SAFE_ID_RE.fullmatch(value))


def book_size(project_dir: Path) -> tuple[int, int]:
    """``(max_width, quality)`` for the copies that go in the book: the book's
    ``figure_max_width`` / ``figure_quality``, else 1000 px at 80. Kindle
    charges delivery by the megabyte, so a picture is no wider than a reader
    shows it."""
    width, quality = DEFAULT_MAX_WIDTH, DEFAULT_QUALITY
    try:
        doc = json.loads((Path(project_dir) / ".harness" / "config.json")
                         .read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        doc = {}
    if isinstance(doc, dict):
        try:
            width = int(doc.get(MAX_WIDTH_KEY) or width)
            quality = int(doc.get(QUALITY_KEY) or quality)
        except (TypeError, ValueError):
            pass
    return max(200, width), min(95, max(30, quality))


# ── public domain ───────────────────────────────────────────────────────────


def pd_cutoff(today: Optional[date] = None) -> int:
    """Published before this year: public domain in the US."""
    return (today or date.today()).year - PD_TERM_YEARS


def year_of(value: Any) -> Optional[int]:
    """The first plausible four-digit year in a date field ("1913", "1914-01-01",
    "[1920?]"), or None."""
    match = re.search(r"(?<!\d)(1[5-9]\d\d|20\d\d)(?!\d)", str(value or ""))
    return int(match.group(1)) if match else None


def public_domain(year: Optional[int], first_year: Optional[int] = None,
                  today: Optional[date] = None) -> tuple[Optional[bool], str]:
    """``(in the public domain?, why)``. None when it cannot be told.

    ``year`` is the printing's (the scan's); ``first_year`` the year the
    pictures were first published, when the user knows it."""
    cutoff = pd_cutoff(today)
    if year is not None and year < cutoff:
        return True, f"printed {year}, before {cutoff}"
    if first_year is not None:
        if first_year < cutoff:
            return True, (f"pictures first published {first_year}, before {cutoff}"
                          + (f" (this printing {year})" if year else ""))
        return False, f"pictures first published {first_year}, not before {cutoff}"
    if year is None:
        return None, "no date on the scan: give the year the pictures were first published"
    return False, (f"printed {year}, not before {cutoff}: offered only with the year "
                   "the pictures were first published")


# ── network ─────────────────────────────────────────────────────────────────


def http_get(url: str, *, timeout: int = 120, attempts: int = 4,
             sleep: Callable[[float], None] = time.sleep) -> bytes:
    """GET with retries and backoff. Raises the last error. A 404 or 403 is not
    retried: the file is not there, or not for us."""
    last: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code in (401, 403, 404, 410):
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
        if attempt + 1 < attempts:
            sleep(2.0 * (attempt + 1))
    assert last is not None
    raise last


def fetch_json(url: str, fetch: Fetch = http_get) -> Any:
    return json.loads(fetch(url).decode("utf-8"))


__all__ = [
    "DEFAULT_MAX_WIDTH", "DEFAULT_QUALITY", "FULL_QUALITY", "MAX_WIDTH_KEY", "QUALITY_KEY",
    "ROTATIONS", "TONES", "USER_AGENT", "book_size", "cache_dir", "cut_path", "empty_state",
    "fetch_json", "full_path", "http_get", "is_safe_id", "load_state", "pd_cutoff",
    "public_domain", "save_state", "scans_dir", "state_path", "year_of",
]
