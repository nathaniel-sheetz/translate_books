"""
The ``image_pass.py scans`` commands, over ``.harness/images/scans/scans.json``.

    search   find scans (Internet Archive), or add a scan or PDF of your own
    leaves   fetch each scan's candidate leaves small, measure them, make sheets
    triage   the agent's reading of the sheets: which leaf is which plate
    cut      fetch those leaves full size and cut each plate from each scan
    match    are a plate's cuts alike; is a plate one the book already has
    pick     which scan each plate is taken from
    drop     leave a scan out of the ranking and picks
    recut    (board only) one plate from one scan again, with a hand box
    candidates  a plate that is one of the book's pictures, as a candidate on its card
    import   the picked cuts into the figures plan (``harness figures``)
    status   where it all stands

Every command returns one JSON-able dict with ``status``. Downloads are cached
under ``cache/<source>/``, so a command run again fetches only what is missing.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from urllib.parse import urlencode
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from src.image_pass import scans as sc
from src.image_pass.scans import captions as caps
from src.image_pass.scans import cut as cutter
from src.image_pass.scans import leaves as lv
from src.image_pass.scans import match as mt
from src.image_pass.scans import quality as qa
from src.image_pass.scans.sources import commons
from src.image_pass.scans.sources import ia
from src.image_pass.scans.sources import local

THUMB_REDUCE = 3
DOWNLOAD_WORKERS = 4
LOCAL_SHEET_MAX = 80
LOCAL_THUMB_HEIGHT = 700


def _ok(**fields) -> dict[str, Any]:
    return {"status": "ok", **fields}


def _err(message: str, **fields) -> dict[str, Any]:
    return {"status": "error", "error": message, **fields}


def _rel(project_dir: Path, path: Path) -> str:
    try:
        return Path(path).resolve().relative_to(Path(project_dir).resolve()).as_posix()
    except ValueError:
        return str(path)


def _leaf_file(project_dir: Path, sid: str, leaf: int, size: str) -> Path:
    return sc.cache_dir(project_dir, sid) / size / f"leaf{leaf:04d}.jpg"


def _write_json(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _pd(source: dict[str, Any]) -> None:
    ok, why = sc.public_domain(source.get("year"), source.get("first_year"))
    source["public_domain"], source["pd_why"] = ok, why


# ── search ──────────────────────────────────────────────────────────────────


def search(project_dir: Path, *, title: Optional[str] = None, author: Optional[str] = None,
           ids: Optional[list[str]] = None, local_path: Optional[str] = None,
           local_id: Optional[str] = None, year: Optional[int] = None,
           first_year: Optional[int] = None, commons_query: Optional[str] = None,
           fetch: sc.Fetch = sc.http_get) -> dict[str, Any]:
    """Add sources: Archive scans matching ``title``/``author``, Archive items
    by ``ids``, a local folder or PDF, and/or the pictures a Wikimedia Commons
    search finds. Sources already known keep what was found in them."""
    project_dir = Path(project_dir)
    if not (title or ids or local_path or commons_query):
        return _err("give --title (and --author), --ids, --local or --commons")
    state = sc.load_state(project_dir)
    added, kept, errors = [], [], []
    if commons_query:
        slug = re.sub(r"[^a-z0-9]+", "-", commons_query.lower()).strip("-")[:50] or "search"
        sid = f"commons-{slug}"
        if sid in state["sources"]:
            kept.append(sid)
        else:
            try:
                got = commons.search(commons_query, fetch=fetch)
            except Exception as exc:  # noqa: BLE001
                return _err(f"Wikimedia Commons search failed: {exc}")
            state["sources"][sid] = {
                "id": sid, "kind": "commons", "title": f"Wikimedia Commons: {commons_query}",
                "query": commons_query, "files": got["files"], "rejected": got["rejected"],
                "imagecount": len(got["files"]), "restricted": False,
                "url": "https://commons.wikimedia.org/w/index.php?" + urlencode(
                    {"search": commons_query, "title": "Special:MediaSearch", "type": "image"}),
                # Each file's own licence was checked as it was found.
                "public_domain": True,
                "pd_why": "Wikimedia Commons: each picture under its own free licence",
            }
            added.append(sid)
            if not got["files"]:
                errors.append({"id": sid, "error": "no free single pictures found",
                               "left_out": len(got["rejected"])})
    found: list[dict[str, Any]] = []
    if title:
        state["query"] = {"title": title, "author": author}
        try:
            found = ia.search(title, author, fetch=fetch)
        except Exception as exc:  # noqa: BLE001 - one JSON error, never a traceback
            return _err(f"Internet Archive search failed: {exc}")
    for ident in ids or []:
        if not sc.is_safe_id(ident):
            errors.append({"id": ident, "error": "not an Archive identifier"})
            continue
        try:
            row = ia.item(ident, fetch=fetch)
        except Exception as exc:  # noqa: BLE001
            errors.append({"id": ident, "error": str(exc)})
            continue
        found.append(row)
    for row in found:
        sid = row["id"]
        if not sc.is_safe_id(sid):
            errors.append({"id": sid, "error": "not an Archive identifier"})
            continue
        source = state["sources"].get(sid)
        if source:
            # Named again with --first-year: a later printing the first search refused.
            if first_year and sid in (ids or []):
                source["first_year"] = first_year
                _pd(source)
            kept.append(sid)
            continue
        source = {"kind": "ia", **{k: row.get(k) for k in (
            "title", "creator", "date", "year", "holder", "publisher", "imagecount",
            "restricted", "url")}, "id": sid}
        if first_year:
            source["first_year"] = first_year
        _pd(source)
        state["sources"][sid] = source
        added.append(sid)
    if local_path:
        path = Path(local_path).expanduser().resolve()
        kind = local.kind_of(path)
        if not kind:
            return _err(f"--local must be a folder of page images or a PDF: {path}")
        sid = local_id or ("local-" + "".join(ch if ch.isalnum() else "-" for ch in path.stem.lower())[:60].strip("-"))
        if not sc.is_safe_id(sid):
            return _err(f"not a usable source id: {sid!r} (pass --local-id)")
        try:
            pages = local.page_count(path)
        except Exception as exc:  # noqa: BLE001
            return _err(str(exc))
        source = state["sources"].get(sid) or {"id": sid}
        source.update({"kind": "local", "path": str(path), "format": kind, "pages": pages,
                       "title": path.name, "year": year, "first_year": first_year,
                       "restricted": False})
        _pd(source)
        state["sources"][sid] = source
        added.append(sid)
    sc.save_state(project_dir, state)
    rows = [_source_row(s) for s in state["sources"].values()]
    usable = [r["id"] for r in rows if r["usable"]]
    return _ok(added=added, kept=kept, errors=errors, sources=rows, usable=usable,
               pd_cutoff=sc.pd_cutoff(),
               instructions=("Run `scans leaves` for the usable sources (or name the likely "
                             "ones with --sources: the plates' publisher, the earliest date, "
                             "the largest imagecount)."))


def _source_row(source: dict[str, Any]) -> dict[str, Any]:
    skip = None
    if source.get("dropped"):
        skip = "dropped on the board"
    elif source.get("restricted"):
        skip = "lending only (access-restricted): no page images"
    elif source.get("public_domain") is False:
        skip = source.get("pd_why")
    elif source.get("public_domain") is None:
        skip = source.get("pd_why")
    elif source.get("error"):
        skip = source["error"]
    return {
        "id": source["id"], "kind": source.get("kind"), "title": source.get("title"),
        "date": source.get("date"), "year": source.get("year"), "holder": source.get("holder"),
        "imagecount": source.get("imagecount") or source.get("pages"),
        "public_domain": source.get("public_domain"), "skip": skip, "usable": skip is None,
        "dropped": bool(source.get("dropped")),
        "candidates": len([c for c in source.get("candidates") or [] if not c.get("dropped")]),
        "sheets": source.get("sheets") or [], "url": source.get("url") or source.get("path"),
    }


# ── leaves ──────────────────────────────────────────────────────────────────


def _download(jobs: list[tuple[str, Path]], fetch: sc.Fetch) -> list[dict[str, Any]]:
    """Fetch ``(url, dest)`` pairs not already on disk; returns the failures."""
    todo = [(u, d) for u, d in jobs if not d.is_file()]
    failed: list[dict[str, Any]] = []

    def one(job):
        url, dest = job
        try:
            data = fetch(url)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            tmp.write_bytes(data)
            tmp.replace(dest)
        except Exception as exc:  # noqa: BLE001
            failed.append({"url": url, "error": str(exc)})

    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
        list(pool.map(one, todo))
    return failed


def _ia_leaves(project_dir: Path, source: dict[str, Any], fetch: sc.Fetch) -> dict[str, Any]:
    sid = source["id"]
    cache = sc.cache_dir(project_dir, sid)
    info = ia.item(sid, fetch=fetch)
    source.update({k: info[k] for k in ("zip", "restricted", "has_page_numbers", "has_hocr")})
    if info.get("year") and not source.get("year"):
        source["year"], source["date"] = info["year"], info["date"]
        _pd(source)
    if info["restricted"]:
        return {"skip": "lending only (access-restricted): no page images"}
    if not info["zip"]:
        source["error"] = "no page images (no _jp2.zip) in this item"
        return {"skip": source["error"]}
    numbers = _read_json(cache / "page_numbers.json")
    if numbers is None:
        numbers = ia.page_numbers(sid, fetch=fetch) if info["has_page_numbers"] else []
        if not numbers and info.get("imagecount"):
            numbers = [{"leaf": n, "number": ""} for n in range(1, info["imagecount"] + 1)]
        _write_json(cache / "page_numbers.json", numbers)
    pages = _read_json(cache / "hocr_pages.json")
    if pages is None:
        try:
            pages = ia.hocr_pages(sid, fetch=fetch) if info["has_hocr"] else []
        except Exception:  # noqa: BLE001 - the OCR is a help, not a need
            pages = []
        _write_json(cache / "hocr_pages.json", pages)
    words = ia.words_by_leaf(numbers, pages)
    listed = caps.parse(pages)
    if listed:
        source["list"] = listed
    rows = ia.candidate_leaves(numbers, words, ia.misnumbered_leaves(numbers, pages))
    failed = _download([(ia.leaf_url(sid, info["zip"], r["leaf"], THUMB_REDUCE),
                         _leaf_file(project_dir, sid, r["leaf"], "small")) for r in rows], fetch)
    return {"rows": rows, "failed": failed, "list": listed}


def _commons_leaves(project_dir: Path, source: dict[str, Any], fetch: sc.Fetch) -> dict[str, Any]:
    files = source.get("files") or []
    if not files:
        return {"skip": "no free single pictures in this search"}
    rows = [{"leaf": f["leaf"], "title": f["title"]} for f in files]
    failed = _download([(f["thumb"] or f["url"], _leaf_file(project_dir, source["id"], f["leaf"], "small"))
                        for f in files], fetch)
    return {"rows": rows, "failed": failed}


def _local_leaves(project_dir: Path, source: dict[str, Any]) -> dict[str, Any]:
    from PIL import Image

    sid, path = source["id"], Path(source["path"])
    rows, failed = [], []
    for leaf in range(1, int(source.get("pages") or 0) + 1):
        full = _leaf_file(project_dir, sid, leaf, "full")
        small = _leaf_file(project_dir, sid, leaf, "small")
        try:
            if not full.is_file():
                local.render_page(path, leaf, full)
            if not small.is_file():
                with Image.open(full) as opened:
                    image = opened.convert("RGB")
                image.thumbnail((LOCAL_THUMB_HEIGHT * 2, LOCAL_THUMB_HEIGHT))
                small.parent.mkdir(parents=True, exist_ok=True)
                image.save(small, quality=85)
        except Exception as exc:  # noqa: BLE001
            failed.append({"leaf": leaf, "error": str(exc)})
            continue
        rows.append({"leaf": leaf, "after": None, "words": None})
    return {"rows": rows, "failed": failed, "list": []}


def leaves(project_dir: Path, *, sources: Optional[list[str]] = None,
           fetch: sc.Fetch = sc.http_get) -> dict[str, Any]:
    """Each usable source's candidate leaves, fetched small and measured, and
    contact sheets of the ones worth looking at."""
    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    if not state["sources"]:
        return _err("no sources yet: run `scans search` first")
    chosen = sources or [s["id"] for s in state["sources"].values() if _source_row(s)["usable"]]
    unknown = [sid for sid in chosen if sid not in state["sources"]]
    if unknown:
        return _err(f"unknown source(s): {unknown}")
    report = []
    for sid in chosen:
        source = state["sources"][sid]
        row = _source_row(source)
        if not row["usable"] and not source.get("error"):
            report.append({"id": sid, "skipped": row["skip"]})
            continue
        source.pop("error", None)
        try:
            kind = source.get("kind")
            got = (_local_leaves(project_dir, source) if kind == "local"
                   else _commons_leaves(project_dir, source, fetch) if kind == "commons"
                   else _ia_leaves(project_dir, source, fetch))
        except Exception as exc:  # noqa: BLE001
            source["error"] = f"could not read the scan: {exc}"
            report.append({"id": sid, "skipped": source["error"]})
            continue
        if got.get("skip"):
            report.append({"id": sid, "skipped": got["skip"]})
            continue
        candidates, unreadable = [], []
        for r in got["rows"]:
            small = _leaf_file(project_dir, sid, r["leaf"], "small")
            if not small.is_file():
                continue
            try:
                stats = lv.ink_stats(small)
            except Exception as exc:  # noqa: BLE001
                # A damaged download: drop it, or every run would trip on the cached copy.
                small.unlink(missing_ok=True)
                unreadable.append({"leaf": r["leaf"], "error": f"unreadable page, deleted "
                                   f"so the next run fetches it again: {exc}"})
                continue
            # A Commons file is a picture by definition: none is a blank or text page.
            dropped = None if source.get("kind") == "commons" else lv.verdict(stats, r.get("words"))
            candidates.append({**r, **stats, "score": lv.score(stats), "dropped": dropped})
        keep = [c for c in candidates if not c["dropped"]]
        if source.get("kind") == "local" and len(keep) > LOCAL_SHEET_MAX:
            best = sorted(keep, key=lambda c: -c["score"])[:LOCAL_SHEET_MAX]
            cut_off = {c["leaf"] for c in keep} - {c["leaf"] for c in best}
            for c in candidates:
                if c["leaf"] in cut_off:
                    c["dropped"] = "ranked out"
            keep = sorted(best, key=lambda c: c["leaf"])
        labels = [(f"{c['leaf']}" + (f"  after p.{c['after']}" if c.get("after") else "")
                   + (f"  {c['title'][5:40]}" if c.get("title") else ""),
                   _leaf_file(project_dir, sid, c["leaf"], "small")) for c in keep]
        sheets = lv.contact_sheets(labels, sc.scans_dir(project_dir) / "sheets" / sid)
        source["candidates"] = candidates
        source["sheets"] = [_rel(project_dir, p) for p in sheets]
        report.append({
            "id": sid, "candidates": len(candidates), "on_sheets": len(keep),
            "dropped": {why: sum(1 for c in candidates if c["dropped"] == why)
                        for why in {c["dropped"] for c in candidates if c["dropped"]}},
            "sheets": [str(p) for p in sheets], "failed": got["failed"][:5],
            "failed_count": len(got["failed"]), "unreadable": unreadable,
            "list_of_illustrations": got.get("list") or [],
        })
    sc.save_state(project_dir, state)
    return _ok(sources=report, instructions=(
        "Read every sheet. Then write one `scans triage` row per plate leaf you can see "
        "({source, leaf, plate, rotate?, box?}); give each plate one id across all scans "
        "and its caption from the list of illustrations (case restored from the book)."))


# ── triage ──────────────────────────────────────────────────────────────────


def _box(value: Any) -> Optional[list[int]]:
    if value is None:
        return None
    if (isinstance(value, (list, tuple)) and len(value) == 4
            and all(isinstance(v, (int, float)) and math.isfinite(v) for v in value)):
        x0, y0, x1, y1 = (int(v) for v in value)
        if x1 > x0 and y1 > y0 and min(x0, y0) >= 0:
            return [x0, y0, x1, y1]
    raise ValueError("box is [x0, y0, x1, y1] in the full-size page's pixels")


def triage(project_dir: Path, rows: list[Any]) -> dict[str, Any]:
    """Record which leaf of which scan is which plate. All-or-nothing; merged by
    (source, leaf). A row with ``plate: null`` says the leaf is not a plate. A
    row with only ``plate`` and plate fields (caption, facing_page, order) sets
    those."""
    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    problems, clean = [], []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            problems.append({"row": i, "error": "not an object"})
            continue
        sid, plate = row.get("source"), row.get("plate")
        try:
            if plate is not None and not sc.is_safe_id(plate):
                raise ValueError("plate is an id of letters, digits, . _ -")
            if sid is not None:
                if sid not in state["sources"]:
                    raise ValueError(f"unknown source {sid!r}")
                if not isinstance(row.get("leaf"), int) or row["leaf"] < 1:
                    raise ValueError("leaf is the leaf number (an integer from 1)")
            elif plate is None:
                raise ValueError("give a source and leaf, or a plate")
            if row.get("rotate", "none") not in sc.ROTATIONS:
                raise ValueError(f"rotate is one of {list(sc.ROTATIONS)}")
            if row.get("tone", "auto") not in sc.TONES:
                raise ValueError(f"tone is one of {list(sc.TONES)}")
            box = _box(row.get("box"))
            if row.get("facing_page") is not None and not isinstance(row["facing_page"], (str, int)):
                raise ValueError("facing_page is the page number as printed, or 'frontispiece'")
        except ValueError as exc:
            problems.append({"row": i, "error": str(exc)})
            continue
        clean.append({**row, "box": box})
    if problems:
        return _err("no rows recorded: fix these and send the whole batch again",
                    problems=problems)
    touched: set[str] = set()
    for row in clean:
        sid, plate = row.get("source"), row.get("plate")
        if sid is not None:
            leaf = row["leaf"]
            for pid, p in state["plates"].items():  # a leaf belongs to one plate
                entry = p["sources"].get(sid)
                if entry and entry["leaf"] == leaf and pid != plate:
                    del p["sources"][sid]
            if plate is None:
                nots = state["not_plates"].setdefault(sid, [])
                if leaf not in nots:
                    nots.append(leaf)
                continue
            if leaf in state["not_plates"].get(sid, []):
                state["not_plates"][sid].remove(leaf)
        p = state["plates"].setdefault(plate, {"sources": {}, "order": len(state["plates"])})
        touched.add(plate)
        for field, key in (("caption", "caption_en"), ("facing_page", "facing_page"),
                           ("order", "order")):
            if row.get(field) is not None:
                p[key] = str(row[field]).strip() if field != "order" else row[field]
        if sid is not None:
            new = {"leaf": row["leaf"], "rotate": row.get("rotate", "none"),
                   "box": row.get("box"), "tone": row.get("tone", "auto")}
            old = p["sources"].get(sid) or {}
            if any(old.get(k) != v for k, v in new.items()):
                p["sources"][sid] = new  # changed: its cut is made again
            else:
                old.update(new)
    for pid in [pid for pid, p in state["plates"].items() if not p["sources"] and pid not in touched]:
        del state["plates"][pid]
    sc.save_state(project_dir, state)
    return _ok(plates=_plate_rows(project_dir, state), recorded=len(clean), instructions=(
        "Run `scans cut` (it fetches the leaves full size: say how many first with --dry-run)."))


# ── cut ─────────────────────────────────────────────────────────────────────


def _cut_key(entry: dict[str, Any], size: tuple[int, int]) -> str:
    sig = json.dumps([entry.get("leaf"), entry.get("rotate"), entry.get("box"),
                      entry.get("tone"), list(size)], sort_keys=True)
    return hashlib.sha1(sig.encode()).hexdigest()[:12]


# A box past every edge: the cutter clamps it to the picture.
WHOLE_PAGE = [0, 0, 10 ** 6, 10 ** 6]


def _full_page(project_dir: Path, source: dict[str, Any], leaf: int) -> tuple[Optional[str], Path]:
    """``(url to fetch or None, where the full page is)``."""
    path = _leaf_file(project_dir, source.get("id", ""), leaf, "full")
    if source.get("kind") == "local":
        return None, path
    if source.get("kind") == "commons":
        found = _commons_file(source, leaf)
        return (found or {}).get("url"), path
    if not source.get("zip"):  # leaves never ran, or the item lookup failed
        return None, path
    return ia.leaf_url(source["id"], source["zip"], leaf, 0), path


def _commons_file(source: dict[str, Any], leaf: int) -> Optional[dict[str, Any]]:
    files = source.get("files") or []
    return files[leaf - 1] if 1 <= leaf <= len(files) else None


def cut(project_dir: Path, *, plates: Optional[list[str]] = None,
        sources: Optional[list[str]] = None, dry_run: bool = False,
        fetch: sc.Fetch = sc.http_get) -> dict[str, Any]:
    """Fetch the plates' leaves full size and cut each plate from each scan;
    rank the cuts and pick the best for every plate the user has not picked."""
    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    if not state["plates"]:
        return _err("no plates yet: run `scans triage` first")
    size = sc.book_size(project_dir)
    work = []
    for pid, plate in state["plates"].items():
        if plates and pid not in plates:
            continue
        for sid, entry in plate["sources"].items():
            if sources and sid not in sources:
                continue
            source = state["sources"].get(sid) or {}
            if source.get("kind") == "ia" and not source.get("zip"):
                return _err(f"{sid}: run `scans leaves` for it first")
            fresh = (entry.get("cut_key") == _cut_key(entry, size)
                     and sc.cut_path(project_dir, pid, sid).is_file())
            work.append((pid, sid, entry, source, fresh))
    url_jobs = []
    for pid, sid, entry, source, fresh in work:
        url, path = _full_page(project_dir, source, entry["leaf"])
        if not fresh and url and not path.is_file():
            url_jobs.append((url, path))
    if dry_run:
        return _ok(dry_run=True, cuts=sum(1 for w in work if not w[4]),
                   unchanged=sum(1 for w in work if w[4]), downloads=len(url_jobs),
                   size={"max_width": size[0], "quality": size[1]})
    failed = _download(url_jobs, fetch)
    made, errors = [], []
    for pid, sid, entry, source, fresh in work:
        if fresh:
            continue
        url, page = _full_page(project_dir, source, entry["leaf"])
        if source.get("kind") == "local" and not page.is_file():
            try:
                local.render_page(Path(source["path"]), entry["leaf"], page)
            except Exception as exc:  # noqa: BLE001
                errors.append({"plate": pid, "source": sid, "error": str(exc)})
                continue
        if not page.is_file():
            errors.append({"plate": pid, "source": sid, "error": "page not downloaded"})
            continue
        # A Commons file is already the picture: all of it, unless boxed by hand.
        whole = source.get("kind") == "commons" and not entry.get("box")
        try:
            result = cutter.cut(page, box=WHOLE_PAGE if whole else entry.get("box"),
                                rotate=entry.get("rotate", "none"), snap_edges=not whole,
                                tone=entry.get("tone", "auto"), max_width=size[0], quality=size[1],
                                out_book=sc.cut_path(project_dir, pid, sid),
                                out_full=sc.full_path(project_dir, pid, sid),
                                full_quality=sc.FULL_QUALITY)
        except Exception as exc:  # noqa: BLE001
            # A damaged download: drop it, or every run would trip on the cached copy.
            page.unlink(missing_ok=True)
            errors.append({"plate": pid, "source": sid, "error": f"unreadable page, deleted "
                           f"so the next run fetches it again: {exc}"})
            continue
        if whole and not result.get("error"):
            result["box_from"] = "whole"
        if result.get("error"):
            entry.pop("cut", None)
            entry.pop("cut_key", None)
            errors.append({"plate": pid, "source": sid, "error": result["error"]})
            continue
        preview = sc.scans_dir(project_dir) / "previews" / pid / f"{sid}.jpg"
        cutter.preview(page, result["snapped"], preview)
        entry["cut"] = result
        entry["quality"] = qa.measure(sc.full_path(project_dir, pid, sid), page, result["snapped"])
        entry["cut_key"] = _cut_key(entry, size)
        made.append({"plate": pid, "source": sid, "box_from": result["box_from"],
                     "tone": result["tone"], "book_size": result["book_size"],
                     "kb": result["book_bytes"] // 1024})
    warnings = _rank_and_pick(project_dir, state)
    sc.save_state(project_dir, state)
    return _ok(made=made, errors=errors, download_failures=failed, warnings=warnings,
               plates=_plate_rows(project_dir, state), instructions=(
                   "Read each plate's picked cut and its preview (the box on the page). "
                   "A cut that missed its frame takes a `box` in a new triage row. Then `scans "
                   "match`, and give the user the picks."))


def _rank_and_pick(project_dir: Path, state: dict[str, Any]) -> list[dict[str, Any]]:
    warnings = []
    dropped = {sid for sid, s in state["sources"].items() if s.get("dropped")}
    for pid, plate in state["plates"].items():
        cut_entries = {sid: e for sid, e in plate["sources"].items()
                       if e.get("cut") and sid not in dropped}
        if not cut_entries:
            plate["rank"] = []
            continue
        plate["rank"] = qa.rank({sid: e.get("quality") or {} for sid, e in cut_entries.items()})
        if plate.get("pick_by") != "user" or plate.get("pick") not in cut_entries:
            plate["pick"], plate["pick_by"] = plate["rank"][0], "rank"
        likeness = mt.consistency({sid: sc.cut_path(project_dir, pid, sid) for sid in cut_entries},
                                  plate["pick"])
        for sid, score in likeness.items():
            cut_entries[sid]["likeness"] = score
            if score is not None and score < mt.SAME_PLATE:
                warnings.append({"plate": pid, "source": sid, "likeness": score,
                                 "warning": "not like the plate's other cuts: a different "
                                            "plate, or the box missed the picture"})
    return warnings


# ── match, pick ─────────────────────────────────────────────────────────────


def match(project_dir: Path) -> dict[str, Any]:
    """Which plates are pictures the book already has."""
    from src.image_pass import images_dir
    from src.image_pass.inventory import build_rows

    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    rows, _, _ = build_rows(project_dir)
    book = [(r["image"], images_dir(project_dir) / r["image"]) for r in rows
            if r.get("role") == "illustration" and (images_dir(project_dir) / r["image"]).is_file()]
    out = []
    for pid, plate in state["plates"].items():
        pick = plate.get("pick")
        if not pick or not sc.cut_path(project_dir, pid, pick).is_file():
            continue
        own = f"plate_{pid}.jpg"
        found = mt.book_matches(sc.cut_path(project_dir, pid, pick),
                                [(k, p) for k, p in book if k != own])
        plate["in_book"] = any(k == own for k, _ in book)
        plate["book_matches"] = found
        plate["replaces"] = found[0]["image"] if found else None
        out.append({"plate": pid, "in_book": plate["in_book"], "replaces": plate["replaces"],
                    "matches": found})
    sc.save_state(project_dir, state)
    return _ok(plates=out, book_images=len(book), instructions=(
        "A plate that `replaces` one of the book's images is a better scan of it, not a new "
        "figure: `scans import` leaves it out. The rest are new figures."))


def pick(project_dir: Path, picks: dict[str, str]) -> dict[str, Any]:
    """The user's choice of scan for each named plate."""
    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    problems = []
    for pid, sid in picks.items():
        plate = state["plates"].get(pid)
        if not plate:
            problems.append(f"unknown plate {pid!r}")
        elif not (plate["sources"].get(sid) or {}).get("cut"):
            problems.append(f"{pid}: no cut from {sid!r}")
        elif (state["sources"].get(sid) or {}).get("dropped"):
            problems.append(f"{pid}: {sid!r} was dropped")
    if problems:
        return _err("nothing picked: " + "; ".join(problems))
    for pid, sid in picks.items():
        state["plates"][pid]["pick"], state["plates"][pid]["pick_by"] = sid, "user"
    sc.save_state(project_dir, state)
    refreshed = [pid for pid in picks if _refresh_figure(project_dir, state, pid)]
    return _ok(plates=_plate_rows(project_dir, state), figures_refreshed=refreshed)


def drop(project_dir: Path, source_id: str, dropped: bool = True) -> dict[str, Any]:
    """Leave a scan out (or take it back): its cuts are no longer ranked or
    picked, and ``leaves`` passes it by. Plates whose pick it was are picked
    again from the rest."""
    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    source = state["sources"].get(source_id)
    if not source:
        return _err(f"unknown source {source_id!r}")
    if dropped:
        source["dropped"] = True
    else:
        source.pop("dropped", None)
    before = {pid: p.get("pick") for pid, p in state["plates"].items()}
    for plate in state["plates"].values():
        if dropped and plate.get("pick") == source_id:
            plate["pick"], plate["pick_by"] = None, None
    _rank_and_pick(project_dir, state)
    for plate in state["plates"].values():
        if plate.get("pick") and plate["pick"] not in (plate.get("rank") or []):
            plate["pick"], plate["pick_by"] = None, None
    sc.save_state(project_dir, state)
    moved = [pid for pid, p in state["plates"].items() if p.get("pick") != before[pid]]
    for pid in moved:
        _refresh_figure(project_dir, state, pid)
    return _ok(source=_source_row(source), repicked=moved,
               plates=_plate_rows(project_dir, state))


def _offline(url: str) -> bytes:
    raise OSError("not downloaded yet: run `scans cut` from the agent first")


def recut(project_dir: Path, plate_id: str, source_id: str, *,
          box: Optional[list[int]] = None, rotate: Optional[str] = None,
          tone: Optional[str] = None) -> dict[str, Any]:
    """Cut one plate from one scan again with a hand box (``None`` for the
    found one) and a turn. Works only from a page already on disk: nothing is
    downloaded."""
    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    plate = state["plates"].get(plate_id)
    entry = (plate or {}).get("sources", {}).get(source_id)
    if not entry:
        return _err(f"no cut of {plate_id!r} from {source_id!r}")
    try:
        box = _box(box)
    except ValueError as exc:
        return _err(str(exc))
    if rotate is not None and rotate not in sc.ROTATIONS:
        return _err(f"rotate is one of {list(sc.ROTATIONS)}")
    if tone is not None and tone not in sc.TONES:
        return _err(f"tone is one of {list(sc.TONES)}")
    source = state["sources"].get(source_id) or {}
    url, page = _full_page(project_dir, source, entry["leaf"])
    if url and not page.is_file():
        return _err("the page is not downloaded yet: ask the agent to run `scans cut`")
    # A re-cut that fails changes nothing: not the cut, the hand box, or the pick.
    before = copy.deepcopy(state)
    entry["box"] = box
    if rotate is not None:
        entry["rotate"] = rotate
    if tone is not None:
        entry["tone"] = tone
    sc.save_state(project_dir, state)
    done = cut(project_dir, plates=[plate_id], sources=[source_id], fetch=_offline)
    if done["status"] != "ok" or done["errors"]:
        sc.save_state(project_dir, before)
        if done["status"] != "ok":
            return done
        return _err(done["errors"][0]["error"], plates=_plate_rows(project_dir, before))
    return done


def _provenance(source: dict[str, Any], sid: str, entry: dict[str, Any]) -> dict[str, Any]:
    if source.get("kind") == "commons":
        found = _commons_file(source, entry["leaf"]) or {}
        return {"source": sid, "kind": "commons", "url": found.get("page"),
                "title": found.get("title"), "creator": found.get("artist"),
                "date": found.get("date"), "holder": "Wikimedia Commons",
                "leaf": entry["leaf"], "public_domain": found.get("licence"),
                "licence": found.get("licence"), "attribution": found.get("attribution")}
    return {"source": sid, "kind": source.get("kind"),
            "url": source.get("url") or source.get("path"),
            "title": source.get("title"), "creator": source.get("creator"),
            "date": source.get("date"), "holder": source.get("holder"),
            "leaf": entry["leaf"], "public_domain": source.get("pd_why")}


def _refresh_figure(project_dir: Path, state: dict[str, Any], plate_id: str) -> bool:
    """Point the plate's figure, if it has one not yet in the book, at the
    plate's picked cut."""
    from src import figures

    plate = state["plates"].get(plate_id) or {}
    sid = plate.get("pick")
    if not sid:
        return False
    plan = figures.load_plan(project_dir)
    fig = next((f for f in plan.get("figures", []) if f.get("id") == plate_id), None)
    path = sc.cut_path(project_dir, plate_id, sid)
    if not fig or fig.get("status") == "inserted" or not path.is_file():
        return False
    entry = plate["sources"][sid]
    fig["src"] = str(path.resolve())
    fig["leaf"] = entry["leaf"]
    fig["provenance"] = _provenance(state["sources"].get(sid) or {}, sid, entry)
    figures.save_plan(project_dir, plan)
    return True


# ── a better scan of a picture the book has: a candidate on its card ─────────

# Composites take 5 to 8 (after the 4 `generate` can fill); scan candidates
# start here, so neither ever sits in the other's slot.
FIRST_SCAN_CANDIDATE = 9
SCAN_SIDECAR = ".scan.json"


def scan_sidecar_path(candidate: Path) -> Path:
    return Path(candidate).with_name(Path(candidate).stem + SCAN_SIDECAR)


def load_scan_sidecar(candidate: Path) -> Optional[dict[str, Any]]:
    """What a scan candidate was cut from, or ``None`` for any other candidate
    (and for a file regenerated over it since)."""
    from src.image_pass import ledger

    doc = _read_json(scan_sidecar_path(candidate))
    if not isinstance(doc, dict) or not Path(candidate).is_file():
        return None
    if doc.get("sha256") != ledger.sha256_file(Path(candidate)):
        return None
    return doc


def candidates(project_dir: Path, *, plates: Optional[list[str]] = None,
               dry_run: bool = False) -> dict[str, Any]:
    """Each plate that ``match`` found to be one of the book's pictures, as a
    candidate on that picture's card: ``cand_NN.png`` (from 9) in its job's
    folder, with ``cand_NN.scan.json`` saying where it was cut from. A picture
    with no job gets a ``restore`` job prepared for it (nothing is drawn). The
    user picks it on the board and ``apply --from-board`` lands it."""
    from src.image_pass import image_key, images_dir, ledger
    from src.image_pass.jobs import candidate_path, existing_candidates, load_manifest
    from src.image_pass.jobs import prepare as prepare_jobs

    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    todo, skipped = [], []
    for pid, plate in sorted(state["plates"].items(), key=lambda kv: (kv[1].get("order", 0), kv[0])):
        if plates and pid not in plates:
            continue
        key = plate.get("replaces")
        if not key:
            continue
        sid = plate.get("pick")
        full = sc.full_path(project_dir, pid, sid) if sid else None
        if not sid or not full.is_file():
            skipped.append({"plate": pid, "why": "no cut picked: run `scans cut`"})
            continue
        if not (images_dir(project_dir) / image_key(key)).is_file():
            skipped.append({"plate": pid, "why": f"the book has no file {key!r} any more"})
            continue
        todo.append((pid, plate, sid, image_key(key), full))
    if not todo:
        return _err("no plate matches one of the book's pictures: run `scans match`",
                    skipped=skipped)

    jobs = {job["image"]: job for job in load_manifest(project_dir)["jobs"]}
    new_jobs = [{
        "image": key, "mode": "restore", "candidates": 1,
        "instruction": ("Restore this scanned illustration: clean the paper tone, specks and "
                        "halftone moire, keep every line of the drawing. (A better scan of it "
                        "is already a candidate on the board; draw this one only if asked.)"),
    } for key in sorted({t[3] for t in todo} - set(jobs))]
    if dry_run:
        return _ok(dry_run=True, planned=[{"plate": t[0], "image": t[3], "source": t[2]}
                                          for t in todo],
                   jobs_to_prepare=[j["image"] for j in new_jobs], skipped=skipped)
    if new_jobs:
        prepared = prepare_jobs(project_dir, new_jobs)
        if prepared.get("status") != "ok":
            return _err("could not prepare a job for the picture(s): "
                        + str(prepared.get("error")), prepare=prepared)
        jobs = {job["image"]: job for job in load_manifest(project_dir)["jobs"]}

    width, _quality = sc.book_size(project_dir)
    made = []
    for pid, plate, sid, key, full in todo:
        job_dir = Path(jobs[key]["job_dir"])
        number = None
        for n in existing_candidates(job_dir):
            side = _read_json(scan_sidecar_path(candidate_path(job_dir, n)))
            if isinstance(side, dict) and side.get("plate") == pid:
                number = n  # this plate's candidate: made again in place
        if number is None:
            number = max([FIRST_SCAN_CANDIDATE - 1, *existing_candidates(job_dir)]) + 1
        target = candidate_path(job_dir, number)
        from PIL import Image

        with Image.open(full) as opened:
            picture = cutter.shrink(opened.convert("RGB") if opened.mode not in ("L", "RGB")
                                    else opened.copy(), width)
        tmp = target.with_suffix(".tmp.png")
        picture.save(tmp, format="PNG", optimize=True)
        tmp.replace(target)
        entry = plate["sources"][sid]
        source = state["sources"].get(sid) or {}
        sidecar = {
            "version": 1, "created": ledger.now_stamp(), "sha256": ledger.sha256_file(target),
            "plate": pid, "caption": plate.get("caption_en"), "source": sid,
            "leaf": entry["leaf"], "box": (entry.get("cut") or {}).get("snapped"),
            "rotate": entry.get("rotate"), "size": list(picture.size),
            "provenance": _provenance(source, sid, entry),
        }
        side = scan_sidecar_path(target)
        tmp = side.with_name(f".{side.name}.tmp")
        tmp.write_text(json.dumps(sidecar, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(side)
        plate["candidate"] = {"image": key, "number": number, "sha256": sidecar["sha256"]}
        made.append({"plate": pid, "image": key, "candidate": number, "path": str(target),
                     "size": list(picture.size)})
    sc.save_state(project_dir, state)
    return _ok(made=made, jobs_prepared=[j["image"] for j in new_jobs], skipped=skipped,
               instructions=(
                   "Each is a candidate on its picture's card on the Existing images tab. Give "
                   f"the user /image-pass/{project_dir.name}#type=existing to pick, then "
                   "`apply --from-board`. Do not `generate` the restore job prepared for a "
                   "picture unless the user asks for a drawn restore as well."))


# ── import into the figures plan ────────────────────────────────────────────


def _facing_text(project_dir: Path, sid: str, page: Optional[str]) -> Optional[str]:
    if not page or page == "frontispiece":
        return None
    cache = sc.cache_dir(project_dir, sid)
    numbers, pages = _read_json(cache / "page_numbers.json"), _read_json(cache / "hocr_pages.json")
    if not numbers or not pages:
        return None
    return ia.facing_text(numbers, pages, str(page))


def to_figures(project_dir: Path, *, plates: Optional[list[str]] = None,
               include_matched: bool = False) -> dict[str, Any]:
    """The picked cut of each plate into ``figures.json`` (new figures, placed
    by ``src.figures``). Plates that are one of the book's images are left out
    unless ``include_matched``."""
    from src import figures

    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    rows, skipped = [], []
    ordered = sorted(state["plates"].items(), key=lambda kv: (kv[1].get("order", 0), kv[0]))
    for pid, plate in ordered:
        if plates and pid not in plates:
            continue
        sid = plate.get("pick")
        path = sc.cut_path(project_dir, pid, sid) if sid else None
        if not sid or not path.is_file():
            skipped.append({"plate": pid, "why": "no cut picked: run `scans cut`"})
            continue
        if plate.get("replaces") and not include_matched:
            skipped.append({"plate": pid, "why": f"a better scan of {plate['replaces']}, "
                                                 "not a new figure"})
            continue
        source = state["sources"].get(sid) or {}
        entry = plate["sources"][sid]
        rows.append({
            "name": pid, "image": _rel(project_dir / ".harness" / "images" / "scans", path),
            "captions": [{"text": plate["caption_en"]}] if plate.get("caption_en") else [],
            "leaf": entry["leaf"], "facing_page": plate.get("facing_page"),
            "facing_text": _facing_text(project_dir, sid, plate.get("facing_page")),
            "provenance": _provenance(source, sid, entry),
        })
    if not rows:
        return _err("no plate to import", skipped=skipped)
    plates_file = sc.scans_dir(project_dir) / "figures_plates.json"
    _write_json(plates_file, {"plates": rows})
    result = figures.import_figures(project_dir, plates_file)
    return _ok(**result, skipped=skipped, instructions=(
        "Draft captions_es (and alt_es, alt_en) for every figure from the translation's "
        "aligned sentences, write them with `harness figures set --file`, check the places, "
        f"then give the user the board at /image-pass/{project_dir.name}#type=new&ws=scans "
        "to approve."))


# ── status ──────────────────────────────────────────────────────────────────


def _plate_rows(project_dir: Path, state: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for pid, plate in sorted(state["plates"].items(), key=lambda kv: (kv[1].get("order", 0), kv[0])):
        out.append({
            "plate": pid, "caption": plate.get("caption_en"), "facing_page": plate.get("facing_page"),
            "sources": {sid: {"leaf": e["leaf"], "rotate": e.get("rotate"),
                              "cut": bool(e.get("cut")), "quality": e.get("quality"),
                              "likeness": e.get("likeness"),
                              "path": str(sc.cut_path(project_dir, pid, sid)) if e.get("cut") else None,
                              "preview": str(sc.scans_dir(project_dir) / "previews" / pid / f"{sid}.jpg")
                              if e.get("cut") else None}
                        for sid, e in plate["sources"].items()},
            "rank": plate.get("rank") or [], "pick": plate.get("pick"),
            "pick_by": plate.get("pick_by"), "replaces": plate.get("replaces"),
        })
    return out


def status(project_dir: Path) -> dict[str, Any]:
    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    return _ok(query=state.get("query"),
               sources=[_source_row(s) for s in state["sources"].values()],
               plates=_plate_rows(project_dir, state), pd_cutoff=sc.pd_cutoff(),
               state_path=str(sc.state_path(project_dir)))
