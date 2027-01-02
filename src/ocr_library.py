"""
The sister project ``ocr_texts`` as a source of books.

Each of its books is a folder, ``projects/<folder>/``, whose ``out/`` holds the
corrected text (``source.txt``) and its chapter headings (``headings.json``),
with ``report.md``, ``completeness.json`` and ``score-pages.md`` beside them
saying how far the text can be trusted. This module finds a book by the words a
person would use for it, says what is known about the text, and copies it into
a translation project. It never writes to the library.

``out/source.reviewed.txt`` is the text an older content review was written on,
not the corrected one, and is never imported.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import shutil
import tomllib
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from src.app_config import load_app_config
from src.site_texts import REVIEW_FILES

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_KEY = "ocr_library"
FIND_LIMIT = 20

_FILLER = {"the", "a", "an", "of", "and", "by", "book"}
_REVIEW_SHA_RE = re.compile(r"Source SHA-256[^`\n]*`([0-9a-fA-F]{64})`")
_WAITING_RE = re.compile(r"Waiting for review \(ocrt review\): (\d+)")
# A paragraph opening with a printed note mark. "* * *" is an ornament.
_NOTE_PARAGRAPH_RE = re.compile(r"(?:^|\n\s*\n)[ \t]*(?:\*{1,3}|†|‡)[ \t]?(?=[^\s*])")


class OcrLibraryError(ValueError):
    """The library or the book asked for cannot be used; the message says why."""


# ── finding a book ─────────────────────────────────────────────────────────

def library_root() -> Path:
    """The ``ocr_texts`` checkout: ``ocr_library`` in app_config.json, else the sibling folder."""
    configured = str(load_app_config().get(CONFIG_KEY) or "").strip()
    root = Path(configured).expanduser() if configured else REPO_ROOT.parent / "ocr_texts"
    if not (root / "projects").is_dir():
        raise OcrLibraryError(
            f"no OCR library at {root} (it needs a projects/ folder). Set \"{CONFIG_KEY}\" in "
            "app_config.json to the ocr_texts folder, or give setup a --url or --epub.")
    return root


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).replace("’", "'")
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", _fold(text).replace("'", ""))


def _toml(folder: Path) -> dict[str, Any]:
    try:
        return tomllib.loads((folder / "project.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}


def _table(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name)
    return value if isinstance(value, dict) else {}


def display_author(raw: str) -> str:
    """``Gatty, Margaret`` -> ``Margaret Gatty``; a catalog's dates and full names are dropped."""
    names = []
    for name in re.split(r"\s+/\s+", raw or ""):
        name = re.sub(r"\s*\([^)]*\)", "", name).strip()
        parts = [p.strip() for p in name.split(",")]
        if len(parts) == 2 and all(parts) and not re.fullmatch(r"(?i)(jr|sr|i+)\.?", parts[1]):
            name = f"{parts[1]} {parts[0]}"
        if name:
            names.append(name)
    return " and ".join(names)


def _folders() -> list[Path]:
    return sorted(p for p in (library_root() / "projects").iterdir() if p.is_dir())


def find(query: str, *, limit: int = FIND_LIMIT) -> dict[str, Any]:
    """The books whose folder, title or author holds every word of ``query``.

    A few filler words ("the", "book") are ignored, unless there is nothing
    else. Returns ``{query, library, total, matches}`` with at most ``limit``
    matches described; a title that is exactly the query comes first.
    """
    every = _words(query)
    if not every:
        raise OcrLibraryError("give some words of the book's title or author")
    wanted = [w for w in every if w not in _FILLER] or every
    hits = []
    for folder in _folders():
        book = _table(_toml(folder), "book")
        title = str(book.get("title") or "")
        have = set(_words(f"{folder.name} {title} {book.get('author') or ''}"))
        if all(w in have for w in wanted):
            named = [w for w in _words(title) if w not in _FILLER]
            hits.append((named != wanted, folder.name, folder))
    hits.sort(key=lambda h: h[:2])
    projects = _translate_projects()
    return {
        "query": query,
        "library": str(library_root()),
        "total": len(hits),
        "matches": [describe(folder, projects=projects) for *_, folder in hits[:limit]],
    }


def resolve(name: str) -> Path:
    """The book folder called exactly ``name``, holding a built text."""
    folders = {p.name: p for p in _folders()}
    folder = folders.get(name)
    if folder is None:
        near = difflib.get_close_matches(name, folders, n=5, cutoff=0.5)
        if _words(name):
            near += [m["folder"] for m in find(name, limit=5)["matches"] if m["folder"] not in near]
        hint = f" Near matches: {', '.join(near)}." if near else ""
        raise OcrLibraryError(
            f"no book folder named {name!r} in the OCR library.{hint} "
            "Look it up with: harness.py ocr-find \"<words of the title>\"")
    if not (folder / "out" / "source.txt").is_file():
        raise OcrLibraryError(f"{name} has no out/source.txt: its text has not been built yet")
    return folder


# ── what is known about a book ─────────────────────────────────────────────

def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _translate_projects() -> list[tuple[str, Optional[str]]]:
    """``(slug, the library folder it was imported from)`` for every translation project."""
    from src.harness.state import iter_project_dirs

    out = []
    for project_dir in iter_project_dirs():
        source = None
        try:
            data = json.loads((project_dir / "pipeline_state.json").read_text(encoding="utf-8"))
            source = _table(data, "ocr_source").get("folder")
        except (OSError, ValueError, AttributeError):
            pass
        out.append((project_dir.name, source))
    return out


def _reviews(out_dir: Path, source_sha: str) -> list[dict[str, Any]]:
    """The content reviews, and whether each was written on the text as it is now."""
    found = []
    for name in REVIEW_FILES:
        text = _read(out_dir / name)
        if text is None:
            continue
        recorded = _REVIEW_SHA_RE.search(text)
        found.append({
            "file": name,
            "matches_source": recorded.group(1).lower() == source_sha if recorded else None,
        })
    return found


def describe(folder: Path, *, projects: Optional[list[tuple[str, Optional[str]]]] = None
             ) -> dict[str, Any]:
    """What a person needs to say "yes, that one": the book, its text and its state."""
    from src.harness.state import slugify

    toml = _toml(folder)
    book = _table(toml, "book")
    out_dir = folder / "out"
    source = out_dir / "source.txt"
    title = str(book.get("title") or "").strip()
    slug = slugify(title) if title else None
    info: dict[str, Any] = {
        "folder": folder.name,
        "title": title or None,
        "author": display_author(str(book.get("author") or "")) or None,
        "archive_id": _table(toml, "source").get("ia_identifier"),
        "has_text": source.is_file(),
        "projects": [name for name, came_from in (
            _translate_projects() if projects is None else projects)
            if came_from == folder.name or (came_from is None and name == slug)],
    }
    if info["has_text"]:
        text = _read(source) or ""
        info["words"] = len(text.split())
        info["built"] = datetime.fromtimestamp(source.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        info["has_headings"] = (out_dir / "headings.json").is_file()
        info["images"] = _image_count(out_dir)
        info["reviews"] = _reviews(out_dir, _sha256(source))
        info["readiness"] = readiness(folder, text=text)
        info["warnings"] = readiness_warnings(info["readiness"])
    return info


def _image_count(out_dir: Path) -> int:
    images = out_dir / "images"
    return sum(p.is_file() for p in images.iterdir()) if images.is_dir() else 0


def _section(markdown: str, heading: str) -> Optional[list[str]]:
    """The ``- `` items under ``## heading``, or None when there is no such section."""
    match = re.search(rf"^## {re.escape(heading)}[ \t]*$(.*?)(?=^## |\Z)", markdown,
                      re.MULTILINE | re.DOTALL)
    if match is None:
        return None
    return [line[2:].strip() for line in match.group(1).splitlines() if line.startswith("- ")]


def _proofed(score: Optional[str]) -> Optional[dict[str, int]]:
    """The finished text's row of the score table: pages proofed, words, words wrong.

    That row is ``collated``, or ``source.txt`` in a table that scores the built text.
    """
    for name in ("collated", r"source\.txt"):
        row = re.search(rf"^\| {name} \| (\d+) \| (\d+) \| [\d.]+ \((\d+)\) \|", score or "",
                        re.MULTILINE)
        if row:
            return dict(zip(("pages", "words", "word_errors"), map(int, row.groups())))
    return None


def readiness(folder: Path, *, text: Optional[str] = None) -> dict[str, Any]:
    """What the library's own records say about the text. Null where there is no record."""
    out_dir = folder / "out"
    source = out_dir / "source.txt"
    if text is None:
        text = _read(source) or ""
    report = _read(out_dir / "report.md")

    needs = _section(report, "Needs a human") if report is not None else None
    if needs is not None:
        needs = [n for n in needs if not n.lower().startswith("nothing flagged")]
    waiting = _WAITING_RE.search(report or "")
    notes = _section(report, "Footnotes") if report is not None else None

    incomplete: Optional[dict[str, int]] = None
    try:
        data = json.loads((out_dir / "completeness.json").read_text(encoding="utf-8"))
        incomplete = {k: len(v) for k, v in data.items() if isinstance(v, list) and v}
    except (OSError, ValueError, AttributeError):
        pass

    corrections = folder / "corrections.jsonl"
    stale = None
    if corrections.is_file() and source.is_file():
        stale = corrections.stat().st_mtime > source.stat().st_mtime
    return {
        "needs_a_human": needs,
        "waiting_for_review": int(waiting.group(1)) if waiting else None,
        "incomplete": incomplete,
        "proofed": _proofed(_read(out_dir / "score-pages.md")),
        "corrections_newer_than_text": stale,
        "footnotes_inlined": None if notes is None else sum(", inlined" in n for n in notes),
        "note_paragraphs": len(_NOTE_PARAGRAPH_RE.findall(text)),
    }


def readiness_warnings(facts: dict[str, Any]) -> list[str]:
    """The facts that want a look before the book is translated. Advice, never a block."""
    out = []
    if facts["corrections_newer_than_text"]:
        out.append("corrections.jsonl is newer than source.txt: rebuild the text in ocr_texts "
                   "(ocrt run) before importing, or the latest corrections are left out.")
    if facts["waiting_for_review"]:
        out.append(f"{facts['waiting_for_review']} word(s) the readers disagreed on are still "
                   "waiting for review in ocr_texts (ocrt review).")
    needs = facts["needs_a_human"]
    if needs:
        shown = "; ".join(n if len(n) <= 140 else n[:137] + "..." for n in needs[:3])
        more = f" (+{len(needs) - 3} more in out/report.md)" if len(needs) > 3 else ""
        out.append(f"{len(needs)} item(s) flagged for a person in the OCR report: {shown}{more}")
    if facts["incomplete"]:
        listed = ", ".join(f"{k.replace('_', ' ')}: {n}" for k, n in facts["incomplete"].items())
        out.append(f"The completeness check has open entries ({listed}); see out/completeness.json.")
    if facts["proofed"] and facts["proofed"]["word_errors"]:
        p = facts["proofed"]
        out.append(f"{p['word_errors']} wrong word(s) in {p['words']} on the {p['pages']} proofed "
                   "page(s); see out/score-pages.md.")
    if facts["note_paragraphs"]:
        out.append(f"{facts['note_paragraphs']} paragraph(s) open with a note mark (*, †, ‡) and "
                   "are probably footnotes. This path does not import footnotes: they will read "
                   "as body text unless they are moved or removed.")
    if facts["footnotes_inlined"]:
        out.append(f"{facts['footnotes_inlined']} printed footnote(s) sit in the sentence they "
                   "belong to, in parentheses, not as notes.")
    return out


# ── importing ──────────────────────────────────────────────────────────────

def check_import(folder: Path, project_dir: Path) -> None:
    """Refuse to replace a project's text with a different one.

    Cuts approved before translation are made in the project's ``source.txt``,
    so importing over it would undo them without a word.
    """
    mine = project_dir / "source.txt"
    # errors="replace": a project text in another encoding differs, it does not crash.
    if mine.exists() and mine.read_text(encoding="utf-8", errors="replace") != (
            folder / "out" / "source.txt").read_text(encoding="utf-8"):
        raise OcrLibraryError(
            f"{project_dir.name} already has a source.txt that differs from the library's, and "
            "importing would undo any cuts made in it. To split it again, run split --project "
            f"{project_dir.name}, without --ocr. To start over from the library's text, move "
            "that source.txt away first.")


def _set_aside(path: Path) -> None:
    """Rename a file to ``<name>.bak`` (``.bak2``, ...), keeping earlier ones."""
    if not path.is_file():
        return
    n = 1
    while (backup := path.with_name(f"{path.name}.bak{n if n > 1 else ''}")).exists():
        n += 1
    path.rename(backup)


def import_book(folder: Path, project_dir: Path) -> dict[str, Any]:
    """Copy the text, headings, pictures and content reviews into ``project_dir``.

    A picture already in the project stays: image-pass replaces pictures under
    their own file names. Footnotes and headings of an earlier source are
    renamed to ``.bak`` when the text is new to the project. Returns ``{source,
    words, images}``; ``source`` is what ``pipeline_state.json`` keeps as
    ``ocr_source``.
    """
    check_import(folder, project_dir)
    out_dir = folder / "out"
    info = describe(folder, projects=[])
    if not (project_dir / "source.txt").exists():
        _set_aside(project_dir / "footnotes.json")
        if not info["has_headings"]:
            _set_aside(project_dir / "headings.json")
    shutil.copyfile(out_dir / "source.txt", project_dir / "source.txt")
    for name in ("headings.json", *REVIEW_FILES):
        if (out_dir / name).is_file():
            shutil.copyfile(out_dir / name, project_dir / name)
    if info["images"]:
        (project_dir / "images").mkdir(exist_ok=True)
        for picture in sorted((out_dir / "images").iterdir()):
            dest = project_dir / "images" / picture.name
            if picture.is_file() and not dest.exists():
                shutil.copyfile(picture, dest)
    return {
        "source": {
            "folder": folder.name,
            "archive_id": info["archive_id"],
            "source_sha256": _sha256(out_dir / "source.txt"),
            "built": info["built"],
        },
        "words": info["words"],
        "images": info["images"],
    }
