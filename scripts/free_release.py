#!/usr/bin/env python3
"""
Take a finished book public on the free channels: GitHub, the site, archive.org.

``book_metadata.py`` writes the book and its site texts and builds the free
EPUB; this comes after. Subcommands, each printing exactly one JSON object:

    status   what is released, what differs, and what stops a release (no writes)
    pdf      make libre/<slug>.pdf from the free EPUB, and check it
    check    validate .harness/release/release.json and show the archive.org item
    github   create the edition's release, or add the PDF to the current one
    site     write release, archivo, pdf and archive in the site's libro.toml
    archive  create or update the archive.org item (--test: a throwaway item)
    verify   read the public archive.org item back

``github``, ``site`` and ``archive`` take ``--dry-run``. What they publish is
public at once, and an archive.org identifier is permanent: the free-release
skill runs them only after its approval gate.
"""

from __future__ import annotations

import argparse
import json
import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

warnings.filterwarnings("ignore", message=r".*doesn't match a supported version.*")

from src import activity  # noqa: E402
from src import collection as collection_mod  # noqa: E402
from src.free_release import archive, github, metadata, pdf, site_page  # noqa: E402
from src.free_release import book as book_mod  # noqa: E402

_TEST_FILE = "archive_test.json"


def _emit(payload: dict, project_dir: Path | None, command: str) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if project_dir is None:  # the project itself was not found
        print(text)
        return
    folder = book_mod.work_dir(project_dir)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"last_output.{command}.json").write_text(text, encoding="utf-8")
    except OSError as exc:
        print(f"warning: could not write last_output: {exc}", file=sys.stderr)
    print(text)


def _repo(book: dict) -> str:
    repo = str(book["sitio"].get("repo") or "")
    if not repo:
        raise ValueError("sitio.toml has no repo")
    return repo


def _gate(book: dict, existing: list[dict]) -> tuple[list[str], list[str]]:
    """Everything that must hold before any file goes public."""
    errors, notes = book_mod.blockers(book, released=github.is_released(book, existing),
                                      pdf_record=pdf.load_record(book["project_dir"]))
    more, more_notes = metadata.check(book)
    return errors + more, notes + more_notes


def _site_values(book: dict, existing: list[dict]) -> dict[str, str]:
    """The release lines for what is public now: GitHub's current release, and the item's id."""
    values = {"archive": metadata.identifier(book)}
    if existing:
        assets = existing[-1]["assets"]
        values["release"] = existing[-1]["tag"]
        for field, path in (("archivo", book["epub"]), ("pdf", book["pdf"])):
            if path.name in assets:
                values[field] = path.name
    return values


def cmd_status(args: argparse.Namespace, book: dict) -> dict:
    existing = github.releases(_repo(book), book["slug"])
    errors, notes = _gate(book, existing)
    out = {
        "project": book["project_dir"].name, "slug": book["slug"], "page": book_mod.page_url(book),
        "edition": book["meta"]["edition"],
        "epub": {"path": str(book["epub"]), "exists": book["epub"].exists(),
                 "released": github.is_released(book, existing)},
        "pdf": {"path": str(book["pdf"]), "exists": book["pdf"].exists()},
        "blockers": errors, "warnings": notes,
        "site": {k: book["libro"].get(k) for k in site_page.FIELDS},
    }
    if book["epub"].exists():
        out["github"] = github.plan(book, existing)
    identifier, values = archive.target(book)
    try:
        client = archive.Client()
        step = archive.plan(book, identifier, values, client.read(identifier), client.account())
        out["archive"] = {"action": step["action"], "identifier": identifier, "url": step["url"],
                          "files": sorted(step["files"]), "fields": sorted(step["metadata"]),
                          "errors": step["errors"]}
    except Exception as exc:  # noqa: BLE001 - a report, whatever archive.org does
        out["archive"] = {"identifier": identifier, "error": str(exc)}
    return out


def cmd_pdf(args: argparse.Namespace, book: dict) -> dict:
    return pdf.build(book)


def cmd_check(args: argparse.Namespace, book: dict) -> dict:
    errors, notes = metadata.check(book)
    identifier, values = archive.target(book)
    return {"ok": not errors, "errors": errors, "warnings": notes, "identifier": identifier,
            "url": f"https://archive.org/details/{identifier}", "metadata": values}


def cmd_github(args: argparse.Namespace, book: dict) -> dict:
    repo = _repo(book)
    existing = github.releases(repo, book["slug"])
    errors, notes = _gate(book, existing)
    step = github.plan(book, existing) if book["epub"].exists() else {"action": "blocked"}
    if step.get("error"):
        errors.append(step.pop("error"))
    out = {"ok": not errors, "errors": errors, "warnings": notes, "dry_run": args.dry_run, **step}
    if errors or args.dry_run:
        return out
    out["result"] = github.publish(repo, step)
    return out


def _after_github(book: dict, existing: list[dict]) -> list[dict]:
    """The releases as they will be once ``github`` has run, for a dry run before it."""
    step = github.plan(book, existing)
    held = existing[-1]["assets"] if existing and existing[-1]["tag"] == step["tag"] else {}
    return [*existing, {"tag": step["tag"],
                        "assets": {**held, **{Path(f).name: None for f in step["files"]}}}]


def cmd_site(args: argparse.Namespace, book: dict) -> dict:
    existing = github.releases(_repo(book), book["slug"])
    notes = []
    if args.dry_run and book["epub"].exists() and (
            github.plan(book, existing)["action"] != "unchanged"):
        existing = _after_github(book, existing)
        notes.append("these are the lines after github has run: run it first")
    if not existing:
        return {"ok": False, "error": "no GitHub release yet: run github first, so the page never "
                                      "links to a file that is not there"}
    values = _site_values(book, existing)
    if not book["libro"].get("archive"):
        if not args.with_archive:
            del values["archive"]
        elif not archive.Client().read(values["archive"]):
            text = (f"no item {values['archive']} on archive.org yet: run archive first (a new one "
                    "can take a few minutes)")
            if not args.dry_run:
                return {"ok": False, "error": text}
            notes.append(text)
    result = site_page.write(book["libro_path"], values, dry_run=args.dry_run)
    return {"ok": True, "warnings": notes, **result,
            "next": "commit and push in the site repo; nothing here does that"}


def _test_id(book: dict) -> str:
    return str(book_mod.read_json(book_mod.work_dir(book["project_dir"]) / _TEST_FILE)
               .get("identifier") or "")


def cmd_archive(args: argparse.Namespace, book: dict) -> dict:
    existing = github.releases(_repo(book), book["slug"])
    errors, notes = _gate(book, existing)
    if not args.test and book["epub"].exists():
        ahead = github.plan(book, existing)["action"]
        if ahead != "unchanged":
            # The approval gate shows this dry run before anything is public.
            (notes if args.dry_run else errors).append(
                f"GitHub does not have these files yet ({ahead}): run github first")
    client = archive.Client()
    identifier, values = archive.target(book, test=args.test)
    step = archive.plan(book, identifier, values, client.read(identifier), client.account())
    errors += step.pop("errors")
    out = {"ok": not errors, "errors": errors, "warnings": notes, "dry_run": args.dry_run,
           "test": args.test, **step}
    if errors or args.dry_run or step["action"] == "unchanged":
        return out
    if args.test:
        folder = book_mod.work_dir(book["project_dir"])
        folder.mkdir(parents=True, exist_ok=True)
        (folder / _TEST_FILE).write_text(json.dumps({"identifier": identifier}), encoding="utf-8")
    archive.publish(client, step)
    return {**out, "published": True,
            "next": "archive.org makes the reader's files in minutes to hours: then run verify"}


def cmd_verify(args: argparse.Namespace, book: dict) -> dict:
    test_id = _test_id(book) if args.test else ""
    if args.test and not test_id:
        return {"ok": False, "error": "no test item on record: run archive --test first"}
    identifier, values = archive.target(book, test=args.test, test_id=test_id)
    words, _ = pdf.epub_contents(book["epub"])
    out = archive.verify(book, archive.Client(), identifier, values, words)
    if not args.test:
        out["open_library"] = metadata.open_library(book)
    return out


_COMMANDS = {"status": cmd_status, "pdf": cmd_pdf, "check": cmd_check, "github": cmd_github,
             "site": cmd_site, "archive": cmd_archive, "verify": cmd_verify}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_ in (
            ("status", "What is released, what differs, what stops a release"),
            ("pdf", "Make and check the PDF of the free EPUB"),
            ("check", "Validate release.json and show the archive.org item"),
            ("github", "Create the edition's release, or add the PDF to it"),
            ("site", "Write the release lines of the site's libro.toml"),
            ("archive", "Create or update the archive.org item"),
            ("verify", "Read the public archive.org item back")):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--project", required=True, help="Project slug or path (a collection too)")
        if name in ("github", "site", "archive"):
            p.add_argument("--dry-run", action="store_true", help="Report without publishing")
        if name in ("archive", "verify"):
            p.add_argument("--test", action="store_true",
                           help="A throwaway item in test_collection, deleted after about 30 days")
        if name == "site":
            p.add_argument("--with-archive", action="store_true",
                           help="Link the archive.org item too (once it exists)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    project_dir = None
    try:
        project_dir = collection_mod.resolve_book_or_collection(args.project)
        payload = _COMMANDS[args.command](args, book_mod.load(project_dir))
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        payload = {"status": "error", "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - the network's errors, still one JSON object
        payload = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    _emit(payload, project_dir, args.command)
    failed = payload.get("ok") is False or bool(payload.get("error"))
    if not failed:
        activity.record_cli(args, "publishing", skip=("status", "check", "verify"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
