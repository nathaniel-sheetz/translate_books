"""
The "Pictures from scans" workspace on the image board (``/image-pass/<id>``,
New images tab, ``#type=new&ws=scans``).

Five steps, read from ``scans.json`` and ``figures.json`` as they are now:

1. **Sources**: the scans found, which are in use, which were left out and why.
2. **Plates**: every plate in every scan it was cut from, ranked; one is picked.
3. **Cuts**: the picked cut over its page, with the box it was cut by.
4. **Place & caption**: the figures plan (``src.figures``), one card per figure.
5. **In the book**: what is inserted.

What the page writes, and where:

- a scan left out, a plate's pick, a hand box: ``scans.json``, through
  :mod:`src.image_pass.scans.pipeline` (``drop``, ``pick``, ``recut``). A recut
  runs on a page already on disk; nothing is downloaded from the page.
- captions, place and approval: ``figures.json``, through the figures routes.

None of it changes the book. Inserting stays with ``harness figures apply``.
Pictures are named by their path inside the scans folder; the web UI turns that
into a URL and serves only pictures from that folder.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from src.image_pass import scans as sc

STEPS = ("sources", "plates", "cuts", "place", "book")


def _pic(project_dir: Path, path: Path, **extra: Any) -> Optional[dict[str, Any]]:
    """A picture inside the scans folder: its path there and its mtime (the
    page's cache key, since a recut keeps the filename)."""
    path = Path(path)
    if not path.is_file():
        return None
    try:
        rel = path.resolve().relative_to(sc.scans_dir(project_dir).resolve()).as_posix()
    except ValueError:
        return None
    return {"rel": rel, "v": int(path.stat().st_mtime), **extra}


def _figures_ready(fig: dict[str, Any]) -> bool:
    caps_es = fig.get("captions_es") or []
    return len(caps_es) == len(fig.get("captions_en") or []) and all(c.strip() for c in caps_es)


def counts(project_dir: Path) -> dict[str, Any]:
    """What the tab needs without dry-running every figure: whether there is a
    workspace at all, and how many figures wait for the user's approval."""
    from src import figures

    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    try:
        figs = figures.load_plan(project_dir).get("figures", [])
    except (OSError, ValueError):
        figs = []
    by = {"draft": 0, "approved": 0, "inserted": 0}
    for f in figs:
        by[f.get("status") or "draft"] = by.get(f.get("status") or "draft", 0) + 1
    waiting = sum(1 for f in figs if (f.get("status") or "draft") == "draft" and _figures_ready(f))
    return {
        "active": bool(state["sources"] or state["plates"] or figs),
        "sources": len(state["sources"]),
        "plates": len(state["plates"]),
        "figures": len(figs),
        **by,
        "waiting": waiting,
    }


def _sources(project_dir: Path, state: dict[str, Any]) -> list[dict[str, Any]]:
    from src.image_pass.scans.pipeline import _source_row

    used = {sid for p in state["plates"].values() for sid in p["sources"]}
    rows = []
    for source in state["sources"].values():
        row = _source_row(source)
        sheets = []
        for rel in row.pop("sheets"):
            pic = _pic(project_dir, project_dir / rel)
            if pic:
                sheets.append(pic)
        row["sheets"] = sheets
        row["plates"] = sum(1 for p in state["plates"].values() if source["id"] in p["sources"])
        row["looked_at"] = "candidates" in source
        row["in_use"] = source["id"] in used or row["looked_at"]
        if source.get("kind") == "ia":
            row["url"] = f"https://archive.org/details/{source['id']}"
        elif source.get("kind") == "commons":
            row["url"] = source.get("url")
        else:
            row["url"] = None  # a path on this computer: shown, not linked
            row["path"] = source.get("path")
        row["creator"] = source.get("creator")
        row["left_out"] = len(source.get("rejected") or [])
        rows.append(row)
    rows.sort(key=lambda r: (not r["in_use"], not r["usable"], -(r["plates"]), r["id"]))
    return rows


def _plates(project_dir: Path, state: dict[str, Any],
            figs: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    from src.image_pass.scans.pipeline import _full_page, _leaf_file

    dropped = {sid for sid, s in state["sources"].items() if s.get("dropped")}
    out = []
    ordered = sorted(state["plates"].items(), key=lambda kv: (kv[1].get("order", 0), kv[0]))
    for pid, plate in ordered:
        rank = plate.get("rank") or []
        cells = []
        for sid, entry in plate["sources"].items():
            source = state["sources"].get(sid) or {}
            made = entry.get("cut") or {}
            _url, page = _full_page(project_dir, source, entry["leaf"])
            cells.append({
                "source": sid,
                "leaf": entry["leaf"],
                "rotate": entry.get("rotate") or "none",
                "tone": entry.get("tone") or "auto",
                "hand_box": entry.get("box"),
                "box_from": made.get("box_from"),
                "snapped": made.get("snapped"),
                "page_size": made.get("page_size"),
                "full_size": made.get("full_size"),
                "book_size": made.get("book_size"),
                "kb": (made.get("book_bytes") or 0) // 1024 or None,
                "quality": entry.get("quality"),
                "likeness": entry.get("likeness"),
                "rank": rank.index(sid) + 1 if sid in rank else None,
                "dropped": sid in dropped,
                "cut": _pic(project_dir, sc.cut_path(project_dir, pid, sid)) if made else None,
                "preview": _pic(project_dir, sc.scans_dir(project_dir) / "previews" / pid
                                / f"{sid}.jpg") if made else None,
                "page": _pic(project_dir, page),
                "small": _pic(project_dir, _leaf_file(project_dir, sid, entry["leaf"], "small")),
            })
        cells.sort(key=lambda c: (c["rank"] is None, c["rank"] or 0, c["source"]))
        fig = figs.get(pid)
        out.append({
            "plate": pid,
            "caption": plate.get("caption_en"),
            "facing_page": plate.get("facing_page"),
            "pick": plate.get("pick"),
            "pick_by": plate.get("pick_by"),
            "replaces": plate.get("replaces"),
            "candidate": plate.get("candidate"),
            "in_book": plate.get("in_book"),
            "cells": cells,
            "figure": {"id": fig["id"], "status": fig.get("status") or "draft"} if fig else None,
        })
    return out


def build(project_dir: Path) -> dict[str, Any]:
    """The whole workspace in one payload."""
    from src import figures

    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    fig_state = figures.board_state(project_dir)
    figs = {f["id"]: f for f in fig_state["figures"]}
    sources = _sources(project_dir, state)
    plates = _plates(project_dir, state, figs)

    in_use = [s for s in sources if s["in_use"] and not s["dropped"]]
    picked = [p for p in plates if p["pick"]]
    cut_cells = [c for p in plates for c in p["cells"] if c["cut"]]
    unlike = [{"plate": p["plate"], "source": c["source"], "likeness": c["likeness"]}
              for p in plates for c in p["cells"]
              if c["cut"] and not c["dropped"] and c["likeness"] is not None
              and c["likeness"] < 0.80]
    figures_rows = fig_state["figures"]
    by = {"draft": 0, "approved": 0, "inserted": 0}
    for f in figures_rows:
        by[f.get("status") or "draft"] = by.get(f.get("status") or "draft", 0) + 1
    waiting = sum(1 for f in figures_rows
                  if (f.get("status") or "draft") == "draft" and not f.get("missing_es")
                  and not f.get("problem"))
    replacing = [p for p in plates if p["replaces"]]

    def step(sid: str, state_name: str, done: bool, **values: Any) -> dict[str, Any]:
        return {"id": sid, "state": state_name, "done": done, "values": values}

    steps = [
        step("sources", "found" if state["sources"] else "none", bool(in_use),
             used=len(in_use), found=len(sources),
             usable=sum(1 for s in sources if s["usable"]),
             skipped=sum(1 for s in sources if not s["usable"])),
        step("plates", "picked" if plates and len(picked) == len(plates)
             else ("some" if plates else "none"),
             bool(plates) and len(picked) == len(plates),
             n=len(plates), picked=len(picked),
             by_user=sum(1 for p in plates if p["pick_by"] == "user")),
        step("cuts", "made" if cut_cells else "none", bool(cut_cells) and not unlike,
             n=len(cut_cells),
             hand=sum(1 for p in plates for c in p["cells"]
                      if c["source"] == p["pick"] and c["box_from"] == "hand"),
             unlike=len(unlike)),
        step("place", "figures" if figures_rows else "none",
             bool(figures_rows) and by["draft"] == 0,
             total=len(figures_rows), approved=by["approved"], waiting=waiting,
             replacing=len(replacing)),
        step("book", "inserted" if by["inserted"] else "none",
             bool(figures_rows) and by["inserted"] == len(figures_rows),
             inserted=by["inserted"], approved=by["approved"], total=len(figures_rows)),
    ]
    return {
        "status": "ok",
        "active": bool(state["sources"] or state["plates"] or figures_rows),
        "query": state.get("query") or {},
        "pd_cutoff": sc.pd_cutoff(),
        "sources": sources,
        "plates": plates,
        "unlike": unlike,
        "figures": figures_rows,
        "chapters": fig_state["chapters"],
        "steps": steps,
        "waiting": waiting,
        "book_size": list(sc.book_size(project_dir)),
    }


def summary(project_dir: Path) -> dict[str, Any]:
    """For the agent's ``board`` call: what the user did in the workspace."""
    project_dir = Path(project_dir)
    state = sc.load_state(project_dir)
    tally = counts(project_dir)
    if not tally["active"]:
        return {"active": False}
    return {
        **tally,
        "dropped_sources": [sid for sid, s in state["sources"].items() if s.get("dropped")],
        "user_picks": {pid: p["pick"] for pid, p in state["plates"].items()
                       if p.get("pick_by") == "user"},
        "hand_boxes": [{"plate": pid, "source": sid, "box": e["box"]}
                       for pid, p in state["plates"].items()
                       for sid, e in p["sources"].items() if e.get("box")],
    }


def save(project_dir: Path, body: Any) -> dict[str, Any]:
    """One action from the page: ``{action: "pick", plate, source}``,
    ``{action: "drop", source, dropped}`` or ``{action: "recut", plate, source,
    box (or null for the found one), rotate?}``."""
    from src.image_pass.scans import pipeline

    if not isinstance(body, dict):
        return {"status": "error", "error": "send an object"}
    action = body.get("action")
    plate, source = body.get("plate"), body.get("source")
    if not sc.is_safe_id(source) or (plate is not None and not sc.is_safe_id(plate)):
        return {"status": "error", "error": "plate and source are ids"}
    if action == "pick":
        return pipeline.pick(project_dir, {plate: source})
    if action == "drop":
        if not isinstance(body.get("dropped"), bool):
            return {"status": "error", "error": "dropped is true or false"}
        return pipeline.drop(project_dir, source, dropped=body["dropped"])
    if action == "recut":
        if plate is None:
            return {"status": "error", "error": "recut needs a plate"}
        rotate = body.get("rotate")
        if rotate is not None and not isinstance(rotate, str):
            return {"status": "error", "error": "rotate is a string"}
        return pipeline.recut(project_dir, plate, source, box=body.get("box"), rotate=rotate)
    return {"status": "error", "error": "action is pick, drop or recut"}
