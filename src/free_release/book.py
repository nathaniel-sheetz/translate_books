"""One book as the free channels need it, and what stops it from going out."""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any, Optional

from src.book_metadata import load_book_metadata, load_publish_defaults, site_repo_dir

RELEASE_FILE = "release.json"


def work_dir(project_dir: Path) -> Path:
    return Path(project_dir) / ".harness" / "release"


def read_json(path: Path) -> dict[str, Any]:
    """The object in ``path``, or ``{}`` when there is no such file.

    A file that cannot be read raises ``ValueError``: taken as empty, a typo in
    kdp_listing.json would hide its KDP Select enrolment.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise ValueError(f"{path} is not readable JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def file_hash(path: Path, algorithm: str = "sha256") -> str:
    digest = hashlib.new(algorithm)
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return {}


def load(project_dir: Path) -> dict[str, Any]:
    """Everything a release reads: the book, its files, its site page and the house settings.

    Raises ``ValueError`` when the book has no page in the site repo yet: the
    page is where every other channel sends the reader.
    """
    from src import site_texts
    from src.quotations.record import read_record

    project_dir = Path(project_dir)
    repo = site_repo_dir()
    if not repo:
        raise ValueError("no site repo: set site.repo_dir in prompts/publish_defaults.json")
    meta = load_book_metadata(project_dir)
    slug = meta["site_slug"]
    book_dir = Path(repo) / "libros" / slug
    toml_path = book_dir / "libro.toml"
    if not toml_path.exists():
        raise ValueError(f"{toml_path} not found: create the book's folder in the site repo first "
                         "(book-metadata leaves a proposed libro.toml in metadata_draft.md)")
    libre = project_dir / "libre"
    dirs = [d for _, d in site_texts.works(project_dir)] or [project_dir]
    records = [r for r in (read_record(d) for d in dirs) if r]
    return {
        "project_dir": project_dir,
        "slug": slug,
        "meta": meta,
        "release": read_json(work_dir(project_dir) / RELEASE_FILE),
        "epub": libre / f"{slug}.epub",
        "pdf": libre / f"{slug}.pdf",
        "book_dir": book_dir,
        "libro_path": toml_path,
        "libro": _toml(toml_path),
        "sitio": _toml(Path(repo) / "sitio.toml"),
        "house": load_publish_defaults(),
        "scripture": [r for r in records if r.get("rows")],
    }


def page_url(book: dict[str, Any]) -> str:
    base = str(book["sitio"].get("url") or book["meta"]["publish"]["site"]["url"]).rstrip("/")
    return f"{base}/libros/{book['slug']}/"


def blockers(book: dict[str, Any], *, released: bool = False,
             pdf_record: Optional[dict[str, Any]] = None) -> tuple[list[str], list[str]]:
    """``(errors, warnings)``: what must be settled before any file goes public.

    ``released`` says this exact EPUB is already the site's download. A later
    edit in the project then only warns: what goes out is the edition readers
    already have.
    """
    from src import site_texts
    from src.collection import is_collection_dir
    from src.kdp.verify import LIBRE, verify

    errors: list[str] = []
    warnings: list[str] = []
    if read_json(book["project_dir"] / "kdp_listing.json").get("kdp_select") is True:
        errors.append("kdp_listing.json has kdp_select: true. KDP Select requires the ebook to be "
                      "exclusive to Amazon, so the book cannot be given away while it is enrolled")
    epub, project_dir = book["epub"], book["project_dir"]
    volume = is_collection_dir(project_dir)
    build = (f"python scripts/harness.py "
             f"{'collection-epub' if volume else 'epub --project'} {project_dir.name} --target libre")
    if not epub.exists():
        errors.append(f"{epub} not found: {build}")
        return errors, warnings
    checked = verify(project_dir, epub, target=LIBRE)
    for check in checked.get("checks", []):
        if not check["ok"]:
            errors.append(f"EPUB check {check['check']}: {check['detail']}")
    if checked.get("error"):
        errors.append(checked["error"])
    newer = site_texts.newer_than(epub, project_dir)
    if volume:  # its text is edited in the members' own folders
        newer += [f"{slug}/{name}" for slug, folder in site_texts.works(project_dir) if slug
                  for name in site_texts.newer_than(epub, folder)]
    if newer:
        text = f"the EPUB is older than {', '.join(newer)}"
        if released:
            warnings.append(f"{text}. It is the file already released, so it can still go out; "
                            "rebuild it to publish those changes as a new edition")
        else:
            errors.append(f"{text}: rebuild it with {build}")
    note = str(book["meta"].get("translator_note_body") or "")
    if note.strip() and "[LIBRE]" not in note.upper():
        text = ("translator_note.json has no [LIBRE] paragraph, so the free edition closes like the "
                "Kindle one: copy the house text in prompts/translator_note_default*.txt")
        (warnings if released else errors).append(text)
    if pdf_record is not None:
        from src.free_release import pdf

        errors.extend(pdf.problems(book, pdf_record))
    return errors, warnings
