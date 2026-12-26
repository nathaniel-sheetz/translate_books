"""The archive.org item's metadata, built from what book-metadata already wrote.

Only the subject tags, and a line about a new edition, are drafted for the
release (``.harness/release/release.json``). The rest is the book's own record.
"""

from __future__ import annotations

import re
from html import escape
from typing import Any, Optional
from urllib.parse import quote

from src.free_release.book import page_url

RELEASE_KEYS = ("subjects", "edition_note", "archive_id")
MAX_SUBJECTS = 10
#: The library sends metadata as HTTP headers when it creates an item, percent-encoded.
#: Servers commonly stop at 8 KB of headers in all.
MAX_HEADER_BYTES = 7000

#: The prefix in publish_defaults.example.json, which nobody means to publish under.
EXAMPLE_PREFIX = "my-library-"

_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{4,79}")
_DEED_RE = re.compile(r"/deed(?:\.[A-Za-z_-]+)?/?$")
#: archive.org prefers the three-letter MARC codes.
_LANGUAGES = {"es": "spa", "en": "eng", "fr": "fre", "pt": "por", "de": "ger", "it": "ita"}

_DEFAULT_CREDIT = ("Traducción al español de {translator}, hecha con ayuda de inteligencia "
                   "artificial.")
_DEFAULT_CREDIT_MODERNIZED = ("Edición modernizada por {translator}, hecha con ayuda de "
                              "inteligencia artificial.")


def settings(book: dict[str, Any]) -> dict[str, Any]:
    house = book["house"].get("archive")
    return house if isinstance(house, dict) else {}


def identifier(book: dict[str, Any]) -> str:
    """The item's permanent address: the one on record, else drafted, else prefix + slug."""
    return str(book["libro"].get("archive") or book["release"].get("archive_id")
               or f"{settings(book).get('identifier_prefix') or ''}{book['slug']}")


def subjects(book: dict[str, Any]) -> list[str]:
    """The house tags, then the drafted ones, without repeats."""
    drafted = book["release"].get("subjects")
    out: list[str] = []
    for tag in [*(settings(book).get("subjects") or []),
                *(drafted if isinstance(drafted, list) else [])]:
        tag = " ".join(str(tag).split())
        if tag and tag.lower() not in {t.lower() for t in out}:
            out.append(tag)
    return out


def license_url(book: dict[str, Any]) -> Optional[str]:
    """The license's own address: ``…/by-nc-sa/4.0/``, not its translated deed page."""
    license_ = book["meta"]["publish"]["license"] or {}
    url = str(license_.get("url") or "").strip()
    return _DEED_RE.sub("/", url) or None


def _paragraph(text: str) -> str:
    return f"<p>{text}</p>"


def scripture_notices(book: dict[str, Any]) -> list[str]:
    """Each quoted Bible version's notice, then the house line that leaves it out of the license."""
    notices = list(dict.fromkeys(str(r.get("notice") or "").strip() for r in book["scripture"]))
    notices = [n for n in notices if n]
    carveout = str((book["meta"]["publish"]["license"] or {}).get("scripture_carveout") or "").strip()
    return notices + ([carveout] if notices and carveout else [])


def description(book: dict[str, Any]) -> str:
    """The book's description, how the edition was made, and the way to its page, as HTML."""
    from markdown_it import MarkdownIt

    meta, libro, house = book["meta"], book["libro"], settings(book)
    path = book["book_dir"] / "descripcion.md"
    text = path.read_text(encoding="utf-8") if path.exists() else meta["description"]
    parts = [MarkdownIt("commonmark", {"html": False}).render(text)]

    original = libro.get("titulo_original") or meta["source_title"]
    if original:
        year = f" ({libro['anio_original']})" if libro.get("anio_original") else ""
        parts.append(_paragraph(f"Título original: <i>{escape(str(original), quote=False)}</i>{year}."))
    modernized = meta["publish"]["modernized"]
    credit = (house.get("credit_modernized") or _DEFAULT_CREDIT_MODERNIZED if modernized
              else house.get("credit") or _DEFAULT_CREDIT)
    status = (meta["edition"] or {}).get("status")
    read = house.get(f"status_{status}") if status else ""
    credit = credit.replace("{translator}", meta["translator"])
    parts.append(_paragraph(escape(" ".join(f"{credit} {read or ''}".split()), quote=False)))
    url = escape(page_url(book))
    line = str(house.get("page_line") or "Página del libro: {url}")
    parts.append(_paragraph(escape(line, quote=False).replace(
        "{url}", f'<a href="{url}">{url}</a>')))
    notices = scripture_notices(book)
    if notices:
        parts.append(_paragraph(escape(" ".join(notices), quote=False)))
    # One line: the first upload carries this in an HTTP header.
    return " ".join("".join(parts).split())


def authors(book: dict[str, Any]) -> list[str]:
    from src import collection as collection_mod

    if collection_mod.is_collection_dir(book["project_dir"]):
        names = collection_mod.member_authors(collection_mod.load_collection(book["project_dir"]))
        if names:
            return names
    return [book["meta"]["author"]]


def item(book: dict[str, Any]) -> dict[str, Any]:
    """The metadata as archive.org takes it; blank fields are left out."""
    meta, libro = book["meta"], book["libro"]
    rights = " ".join(t for t in [meta["rights"], *scripture_notices(book)] if t)
    language = meta["language"].split("-")[0].lower()
    names = authors(book)
    values = {
        "mediatype": "texts",
        "collection": settings(book).get("collection") or "opensource",
        "title": meta["title"],
        "creator": names if len(names) > 1 else names[0],
        "date": meta["date"],
        "publisher": meta["publisher"],
        "language": _LANGUAGES.get(language, language),
        "description": description(book),
        "subject": subjects(book),
        "licenseurl": license_url(book),
        "rights": rights,
        "source": page_url(book),
        "original-title": libro.get("titulo_original") or meta["source_title"],
        ("editor" if meta["publish"]["modernized"] else "translator"): meta["translator"],
        "edition": (meta["edition"] or {}).get("version"),
    }
    return {k: v for k, v in values.items() if v}


def header_bytes(values: dict[str, Any]) -> int:
    total = 0
    for key, value in values.items():
        for one in value if isinstance(value, list) else [value]:
            total += len(f"x-archive-meta00-{key}: uri({quote(str(one))})\r\n")
    return total


def check(book: dict[str, Any]) -> tuple[list[str], list[str]]:
    """``(errors, warnings)`` for the drafted release and the item it makes."""
    errors: list[str] = []
    warnings: list[str] = []
    release = book["release"]
    unknown = sorted(set(release) - set(RELEASE_KEYS))
    if unknown:
        errors.append(f"release.json has unknown keys {unknown} (known: {', '.join(RELEASE_KEYS)})")
    drafted = release.get("subjects")
    if not isinstance(drafted, list) or not drafted:
        errors.append("release.json has no subjects: draft the Spanish tags a reader would search")
    for tag in drafted if isinstance(drafted, list) else []:
        if re.search(r"[;/]|--", str(tag)):
            errors.append(f"subject {tag!r}: one plain Spanish phrase, not a catalog heading")
    tags = subjects(book)
    if len(tags) > MAX_SUBJECTS:
        errors.append(f"{len(tags)} subjects with the house tags; archive.org asks for at most "
                      f"{MAX_SUBJECTS}")
    ident = identifier(book)
    if not (book["libro"].get("archive") or release.get("archive_id")) and (
            settings(book).get("identifier_prefix") or EXAMPLE_PREFIX) == EXAMPLE_PREFIX:
        errors.append("set archive.identifier_prefix in prompts/publish_defaults.json: it starts the "
                      "item's permanent address")
    if not _ID_RE.fullmatch(ident):
        errors.append(f"identifier {ident!r}: 5 to 80 characters, lower case letters, digits, "
                      "'.', '_' or '-', starting with a letter or digit")
    if release.get("archive_id") and book["libro"].get("archive") not in (None, release["archive_id"]):
        warnings.append(f"libro.toml already names the item {ident!r}; release.json archive_id is ignored")
    values = item(book)
    for key in ("title", "creator", "date", "description", "licenseurl", "rights"):
        if not values.get(key):
            errors.append(f"the item has no {key}: it comes from the book's own record "
                          "(run book-metadata)")
    if len(authors(book)) == 1 and book["libro"].get("titulo") not in (None, book["meta"]["title"]):
        warnings.append(f"titles differ: libro.toml {book['libro']['titulo']!r}, "
                        f"project.json {book['meta']['title']!r}")
    status = (book["meta"]["edition"] or {}).get("status")
    if status and book["libro"].get("edicion") not in (None, status):
        warnings.append(f"the site's page says edicion = {book['libro']['edicion']!r} and the book is "
                        f"{status!r}: change it in libro.toml")
    from src.kdp.gutenberg import names_trademark

    if names_trademark(values.get("description", "")):
        errors.append("the description names Project Gutenberg")
    size = header_bytes(values)
    if size > MAX_HEADER_BYTES:
        errors.append(f"the metadata is {size} bytes encoded and the first upload takes about "
                      f"{MAX_HEADER_BYTES}: shorten the description")
    return errors, warnings


def open_library(book: dict[str, Any]) -> dict[str, Any]:
    """What to type into Open Library's «Add a book» form, which has no open API for this."""
    meta, libro = book["meta"], book["libro"]
    role = "Editor" if meta["publish"]["modernized"] else "Translator"
    return {
        "form": "https://openlibrary.org/books/add",
        "title": meta["title"], "subtitle": meta["subtitle"], "author": authors(book),
        "publisher": meta["publisher"], "publish_date": meta["date"], "language": "Spanish",
        "contributor": {role: meta["translator"]},
        "translated_from": None if role == "Editor" else libro.get("titulo_original"),
        "internet_archive_id": identifier(book),
        "note": "Look for the original work first and add this as an edition of it.",
    }
