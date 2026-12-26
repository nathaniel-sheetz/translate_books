"""The book's GitHub release: which one is current, what the next step is, and doing it.

One release per edition, tagged ``<slug>-v<N>``. A changed EPUB is a new
edition and a new release; a PDF joins, or is replaced in, the release of the
EPUB it was made from.
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any, Callable, Optional

from src.free_release.book import file_hash

_TIMEOUT = 300


def gh(args: list[str]) -> str:
    done = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=_TIMEOUT)
    if done.returncode:
        raise RuntimeError(f"gh {' '.join(args[:3])}: {done.stderr.strip() or 'failed'}")
    return done.stdout


def releases(repo: str, slug: str, run: Callable[[list[str]], str] = gh) -> list[dict[str, Any]]:
    """The book's releases, oldest first: ``{tag, number, notes, assets: {name: sha256 or None}}``."""
    tag_re = re.compile(rf"{re.escape(slug)}-v(\d+)")
    found = []
    # --slurp keeps a second page of results one JSON document.
    pages = json.loads(run(["api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"]))
    for row in (r for page in pages for r in page):
        match = tag_re.fullmatch(row["tag_name"])
        if not match or row.get("draft"):
            continue
        assets = {}
        for asset in row.get("assets", []):
            kind, _, value = str(asset.get("digest") or "").partition(":")
            assets[asset["name"]] = value if kind == "sha256" else None
        found.append({"tag": row["tag_name"], "number": int(match.group(1)),
                      "notes": str(row.get("body") or ""), "assets": assets})
    return sorted(found, key=lambda r: r["number"])


def is_released(book: dict[str, Any], existing: list[dict[str, Any]]) -> bool:
    return bool(existing) and book["epub"].exists() and (
        existing[-1]["assets"].get(book["epub"].name) == file_hash(book["epub"]))


def _said_before(note: str, existing: list[dict[str, Any]]) -> Optional[str]:
    """The tag of the release that already carries this note, however GitHub wrapped its lines."""
    return next((r["tag"] for r in existing
                 if " ".join(str(r.get("notes") or "").split()) == " ".join(note.split())), None)


def plan(book: dict[str, Any], existing: list[dict[str, Any]]) -> dict[str, Any]:
    """``{action, tag, files}``: ``new_book``, ``new_edition``, ``add_pdf``, ``replace_pdf``
    or ``unchanged``."""
    epub, pdf = book["epub"], book["pdf"]
    status = (book["meta"]["edition"] or {}).get("status") or "beta"
    base = {"title": f"{book['meta']['title']} (edición {status})"}
    if not is_released(book, existing):
        number = existing[-1]["number"] + 1 if existing else 1
        note = str(book["release"].get("edition_note") or "").strip()
        out = {**base, "action": "new_edition" if existing else "new_book",
               "tag": f"{book['slug']}-v{number}", "files": [str(epub), str(pdf)],
               "notes": note or ("Primera edición publicada." if not existing else "")}
        if existing and not note:
            out["error"] = ("the EPUB differs from the released one, so this is a new edition: "
                            "say what changed in release.json edition_note")
        elif existing and (tag := _said_before(note, existing)):
            out["error"] = (f"release.json edition_note is still the note of {tag}: say what changed "
                            "in this edition")
        return out
    current = existing[-1]
    out = {**base, "tag": current["tag"], "files": []}
    if not pdf.exists() or current["assets"].get(pdf.name) == file_hash(pdf):
        return {**out, "action": "unchanged"}
    return {**out, "action": "replace_pdf" if pdf.name in current["assets"] else "add_pdf",
            "files": [str(pdf)]}


def publish(repo: str, step: dict[str, Any], run: Callable[[list[str]], str] = gh) -> Optional[str]:
    if step["action"] == "unchanged":
        return None
    if step["action"] in ("add_pdf", "replace_pdf"):
        return run(["release", "upload", step["tag"], *step["files"], "--repo", repo,
                    "--clobber"]).strip()
    return run(["release", "create", step["tag"], *step["files"], "--repo", repo,
                "--title", step["title"], "--notes", step["notes"]]).strip()
