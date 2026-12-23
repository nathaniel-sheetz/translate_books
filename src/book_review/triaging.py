"""The coded-checker triage pass, run as the book review's first wave.

The dictionary and grammar checkers are right about one time in ten. The book
review reads every finding a book has, and its findings board puts the coded
findings triage *kept* beside the judges' findings, so triage runs first: it is
the smallest wave and the board is not worth reading before it.

This is a thin wrapper. Everything the pass is lives in :mod:`src.triage.pass_`,
which keeps its own invariants and this module adds none and relaxes none: it
never deletes a finding, never edits prose, and runs on its own pinned CLI and
model (``triage_headless_cli`` / ``triage_worker_model``, else the calibrated
pair), never the book's review pair.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

#: Keys of ``triage.status`` a consent block needs, in the order to relay them.
_ESTIMATE_KEYS = (
    "triageable", "jobs", "by_eval", "effective", "model_source", "calibrated_model",
    "calibrated_effort", "floor", "preflight_error", "pending_drafts",
)


def estimate(project_dir: Path, *, chapters: Optional[list[str]] = None,
             check_cli: bool = True) -> dict[str, Any]:
    """What a triage wave would do. Writes nothing, spawns nothing."""
    from src.triage import pass_ as triage

    out = triage.status(Path(project_dir), chapters=chapters, check_cli=check_cli)
    if out.get("status") != "ok":
        return out
    block = {k: out.get(k) for k in _ESTIMATE_KEYS}
    effective = out.get("effective") or {}
    calibrated = (
        out.get("calibrated_model") is not None
        and effective.get("worker_model") == out.get("calibrated_model")
        and (out.get("calibrated_effort") is None
             or effective.get("effort") == out.get("calibrated_effort"))
    )
    return {"status": "ok", **block, "calibrated": calibrated,
            "nothing_to_do": not out.get("triageable")}


def run(project_dir: Path, *, chapters: Optional[list[str]] = None,
        concurrency: Optional[int] = None) -> dict[str, Any]:
    """prepare -> fanout -> commit. A clean scope is a no-op, not an error."""
    from src.triage import pass_ as triage

    project_dir = Path(project_dir)
    prep = triage.prepare(project_dir, chapters=chapters)
    if prep.get("status") == "error":
        if prep.get("reason") == "nothing_to_triage":
            return {"status": "ok", "nothing_to_do": True, "stamped": prep.get("stamped") or []}
        return {"status": "error", "error": prep.get("error") or "triage prepare failed",
                "prepare": prep}
    fan = triage.fanout(project_dir, concurrency=concurrency)
    if fan.get("error") and not fan.get("wrote") and not fan.get("failed"):
        return {"status": "error", "error": fan["error"], "fanout": fan}
    done = triage.commit(project_dir)
    counts = fan.get("counts") or {}
    clean = not counts.get("failed") and done.get("status") == "ok"
    return {
        "status": "ok" if clean else "partial",
        **({"error": done["error"]} if done.get("error") else {}),
        "nothing_to_do": False,
        "items": prep.get("items"),
        "jobs": prep.get("jobs"),
        "effective": prep.get("effective"),
        "fanout": {"counts": counts, "failed": fan.get("failed"), "usage": fan.get("usage")},
        "suppressed": done.get("suppressed"),
        "kept": done.get("kept"),
        "already_recorded": done.get("already_recorded"),
        "report_path": done.get("report_path"),
        "commit_status": done.get("status"),
    }
