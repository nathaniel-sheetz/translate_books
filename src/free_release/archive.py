"""The book's archive.org item: what would change, the upload, and reading it back.

An item's identifier, media type and uploader are permanent and public, so an
upload is refused when the account is not the site's, and when the identifier
is someone else's item. A new edition replaces the files in the same item and
archive.org keeps the old ones under ``history/files/``.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any, Optional

from src.free_release import metadata
from src.free_release.book import file_hash

TEST_COLLECTION = "test_collection"
USER_AGENT_SUFFIX = "free-release/1.0 (Claude Code)"
#: Set when the item is made; archive.org does not let an uploader change them.
FIXED_FIELDS = ("mediatype", "collection")
KEEP_OLD = {"x-archive-keep-old-version": "1"}

_WORD_RE = re.compile(r"[^\W\d_]{4,}", re.UNICODE)


class Client:
    """The few calls this makes to archive.org, so the tests can stand in for it."""

    def __init__(self) -> None:
        try:
            import internetarchive
        except ImportError as exc:  # pragma: no cover - environment
            raise RuntimeError("archive.org needs its library: pip install -r "
                               "requirements-release.txt") from exc
        self._ia = internetarchive
        self._session = internetarchive.get_session(
            config={"general": {"user_agent_suffix": USER_AGENT_SUFFIX}})

    def account(self) -> str:
        """The signed-in account's email, or ``""``."""
        keys = self._session.config.get("s3") or {}
        if not (keys.get("access") and keys.get("secret")):
            return ""
        return self._ia.get_username(keys["access"], keys["secret"])

    def read(self, identifier: str) -> dict[str, Any]:
        """``{metadata, files}``, or ``{}`` when there is no such item.

        An address can be taken and still not readable: an item being created, or
        one whose servers are down. That raises, so it is not read as someone else's.
        """
        item = self._session.get_item(identifier)
        if not item.exists:
            return {}
        data = dict(item.item_metadata)
        if not data.get("metadata"):
            raise RuntimeError(f"archive.org cannot show {identifier} right now "
                               f"({data.get('error') or 'no metadata'}): try again later, and keep "
                               "the same archive_id")
        return data

    def upload(self, identifier: str, files: dict[str, str], values: Optional[dict[str, Any]],
               headers: dict[str, str]) -> None:
        item = self._session.get_item(identifier)
        for response in item.upload(files, metadata=values, headers=headers, verify=True,
                                    retries=5, retries_sleep=20, validate_identifier=True):
            response.raise_for_status()

    def modify(self, identifier: str, changes: dict[str, Any]) -> None:
        response = self._session.get_item(identifier).modify_metadata(changes)
        response.raise_for_status()

    def text(self, identifier: str, name: str) -> str:
        response = self._session.get(f"https://archive.org/download/{identifier}/{name}", timeout=60)
        response.raise_for_status()
        return response.content.decode("utf-8", "replace")


def expected_account(book: dict[str, Any]) -> str:
    return str(metadata.settings(book).get("uploader") or book["sitio"].get("correo") or "").strip()


def files_of(book: dict[str, Any]) -> dict[str, str]:
    """``{name in the item: local path}``."""
    out = {f"{book['slug']}.epub": str(book["epub"]), f"{book['slug']}.pdf": str(book["pdf"])}
    cover = book["book_dir"] / "portada.jpg"
    if cover.exists():
        out[f"{book['slug']}-portada.jpg"] = str(cover)
    return out


def _as_list(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


def _differs(held: Any, ours: Any) -> bool:
    """Whether a public field is not what we drafted.

    archive.org writes ``rel="ugc nofollow"`` into every link of a description.
    """
    return [v.replace(' rel="ugc nofollow"', "") for v in _as_list(held)] != _as_list(ours)


def test_identifier(book: dict[str, Any], today: Optional[date] = None) -> str:
    stamp = (today or date.today()).strftime("%Y%m%d")
    return f"{metadata.settings(book).get('identifier_prefix') or ''}test-{book['slug']}-{stamp}"


test_identifier.__test__ = False  # not a pytest test, whatever its name says


def target(book: dict[str, Any], *, test: bool = False,
           test_id: str = "") -> tuple[str, dict[str, Any]]:
    """``(identifier, metadata)`` of the live item, or of the throwaway one."""
    values = metadata.item(book)
    if not test:
        return metadata.identifier(book), values
    return test_id or test_identifier(book), {**values, "collection": TEST_COLLECTION}


def plan(book: dict[str, Any], identifier: str, values: dict[str, Any], remote: dict[str, Any],
         account: str) -> dict[str, Any]:
    """What an upload would do now: ``create``, ``update`` or ``unchanged``, or why it may not."""
    errors = []
    wanted = expected_account(book)
    if not account:
        errors.append("no archive.org keys: run `ia configure` in your own terminal, signed in as "
                      f"{wanted or 'the site account'}")
    elif not wanted:
        errors.append("no expected account: set correo in sitio.toml, or archive.uploader in "
                      "prompts/publish_defaults.json. archive.org shows the uploader's email on "
                      "every item")
    elif account.lower() != wanted.lower():
        errors.append(f"signed in to archive.org with another account than {wanted}. archive.org "
                      "shows the uploader's email on every item, for good: run `ia configure` again")
    local = files_of(book)
    out: dict[str, Any] = {"identifier": identifier, "url": f"https://archive.org/details/{identifier}",
                           "errors": errors}
    if not remote:
        return {**out, "action": "create", "files": local, "metadata": values}
    held = remote.get("metadata") or {}
    if str(held.get("uploader") or "").lower() != wanted.lower():
        errors.append(f"{identifier} already exists and is not this account's item: choose another "
                      "archive_id in release.json")
    remote_md5 = {f["name"]: f.get("md5") for f in remote.get("files", [])}
    # A missing file counts as changed: the release gate says which one, and how to make it.
    files = {n: p for n, p in local.items()
             if not Path(p).exists() or remote_md5.get(n) != file_hash(p, "md5")}
    changes = {k: v for k, v in values.items()
               if k not in FIXED_FIELDS and _differs(held.get(k), v)}
    for key in FIXED_FIELDS:
        if values.get(key) and values[key] not in _as_list(held.get(key)):
            errors.append(f"{key} is {held.get(key)!r} on archive.org and cannot be changed to "
                          f"{values[key]!r}")
    return {**out, "action": "update" if files or changes else "unchanged",
            "files": files, "metadata": changes}


def publish(client: Any, step: dict[str, Any]) -> None:
    # The library adds its own headers to the dict it is given, so each upload gets a copy.
    if step["action"] == "create":
        client.upload(step["identifier"], step["files"], step["metadata"], dict(KEEP_OLD))
        return
    if step["files"]:
        client.upload(step["identifier"], step["files"], None, dict(KEEP_OLD))
    if step["metadata"]:
        client.modify(step["identifier"], step["metadata"])


def _words(text: str) -> set[str]:
    return set(_WORD_RE.findall(unicodedata.normalize("NFC", text).lower()))


def verify(book: dict[str, Any], client: Any, identifier: str, values: dict[str, Any],
           epub_words: Any) -> dict[str, Any]:
    """Read the public item back.

    ``processing`` is true while archive.org has not made the reader's files
    yet, or still has the ones of the PDF this one replaced. That takes minutes
    to hours. ``epub_words`` counts the EPUB's words:
    the text archive.org made from the PDF has to hold them, accents and all.
    """
    remote = client.read(identifier)
    if not remote:
        return {"ok": False, "identifier": identifier, "checks": [],
                "error": f"no item {identifier} on archive.org (a new one can take a few minutes)"}
    held, files = remote.get("metadata") or {}, {f["name"]: f for f in remote.get("files", [])}
    checks = []

    def _check(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    for name, path in files_of(book).items():
        row = files.get(name) or {}
        same = row.get("md5") == file_hash(path, "md5") and row.get("source") == "original"
        _check(f"file {name}", same, "ours, unchanged" if same
               else ("replaced or altered" if row else "missing"))
    differ = [k for k, v in values.items()
              if (values[k] not in _as_list(held.get(k)) if k in FIXED_FIELDS
                  else _differs(held.get(k), v))]
    _check("metadata", not differ, f"differs in {differ}" if differ else "as drafted")
    text_name = f"{book['slug']}_djvu.txt"
    pdf_row = files.get(f"{book['slug']}.pdf") or {}
    processing = (text_name not in files
                  or int(files[text_name].get("mtime") or 0) < int(pdf_row.get("mtime") or 0))
    if not processing:
        accented = {w for w in epub_words if len(w) >= 4 and not w.isascii()}
        missing = accented - _words(client.text(identifier, text_name))
        share = len(missing) / len(accented) if accented else 0.0
        _check("reader text", share <= 0.03,
               f"{len(missing)} of {len(accented)} accented words not in archive.org's text"
               + (f" ({', '.join(sorted(missing)[:8])})" if missing else ""))
        _check("reader pages", any(n.endswith("_page_numbers.json") or n.endswith("_scandata.xml")
                                   for n in files), "page data for the online reader")
    return {"ok": all(c["ok"] for c in checks) and not processing, "identifier": identifier,
            "url": f"https://archive.org/details/{identifier}", "processing": processing,
            "checks": checks}
