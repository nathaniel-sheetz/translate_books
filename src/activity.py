"""When a person last worked on a book: the library's Recent section.

File times cannot answer that. A batch over the library rewrites files in every
book it touches, realign re-stamps annotations, and the nightly pass appends to
``annotations.jsonl`` unattended. So each deliberate action leaves an explicit
stamp in ``projects/<slug>/activity.json``, in one of two lanes::

    {"reading": {"at": "2026-12-25T18:46:00", "what": "bookmark"},
     "working": {"at": "2026-12-25T21:53:00", "what": "images"}}

*Reading* is what the user does in the reader (marks a chapter read, annotates,
corrects). *Working* is a pipeline step the user is driving. The web UI stamps
from one ``after_request`` hook and the scripts from their ``main()``. The
nightly pass goes through neither, so it never counts.

The file sits at the book's root because ``setup`` wipes ``.harness/``. It is
disposable: losing it costs only the order of the Recent section.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

_log = logging.getLogger(__name__)

ACTIVITY_FILE = "activity.json"
READING = "reading"
WORKING = "working"
LANES = (READING, WORKING)

# What a *working* stamp can say; web_ui/i18n.py has a label for each.
WORK_KINDS = (
    "setup", "translation", "editing", "review", "annotations", "footnotes",
    "quotations", "images", "publishing", "other",
)

RECENT_LIMIT = 5
# Places kept for the latest-read books, so a batch over many books cannot push
# out the one being read. A book last read longer ago than this holds no place.
READING_SLOTS = 2
READING_HOLD = timedelta(days=30)

# The server answers on several threads, and a stamp is a read-modify-write.
# Two *processes* can still race: a stamp made in the same instant can be lost,
# or can drop the other lane's. The Recent section can live without either.
_WRITE_LOCK = threading.Lock()


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _parse(value: Any) -> Optional[datetime]:
    """An ISO timestamp as naive local time, or ``None`` when it is not one."""
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
        # Windows cannot convert dates before 1970; one bad file must not take
        # the whole library page down.
        return at.astimezone().replace(tzinfo=None) if at.tzinfo else at
    except (ValueError, OverflowError, OSError):
        return None


def record(project_dir: Path, lane: str, what: str) -> None:
    """Stamp one lane with the current time. Best-effort: never raises, and never
    creates the book's folder."""
    try:
        project_dir = Path(project_dir)
        if lane not in LANES or not project_dir.is_dir():
            return
        path = project_dir / ACTIVITY_FILE
        with _WRITE_LOCK:
            data = _load(path)
            data[lane] = {"at": datetime.now().isoformat(timespec="seconds"), "what": what}
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            try:
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001 - a stamp must never fail the action it follows
        _log.debug("activity stamp failed for %s: %s", project_dir, exc)


def record_cli(args: Any, what: str, *, skip: Iterable[str] = ()) -> None:
    """Stamp the book a script just worked on, from its parsed arguments.

    Call it after the command succeeded. ``skip`` names the subcommands that only
    look. A dry run, an ``--estimate``, or a ``--yes`` gate that was not
    confirmed, only looks too.
    """
    try:
        project = getattr(args, "project", None)
        if (not project or getattr(args, "command", None) in skip
                or getattr(args, "dry_run", False) or getattr(args, "estimate", False)
                or getattr(args, "yes", None) is False):
            return
        from src.collection import resolve_book_or_collection

        record(resolve_book_or_collection(str(project)), WORKING, what)
    except Exception as exc:  # noqa: BLE001 - as in record()
        _log.debug("activity stamp failed: %s", exc)


def last_activity(project_dir: Path) -> dict[str, Optional[tuple[datetime, str]]]:
    """``{"reading": (when, what) | None, "working": ...}`` for one book.

    Reading also counts ``reviewed.json`` and ``bookmark.json``, which carry the
    time of the act itself. A book with no working stamp yet falls back to its
    last pipeline stage and its last applied correction, so books from before
    the stamps existed still rank. ``annotations.jsonl`` is never consulted:
    realign and the nightly pass both write fresh times into it.
    """
    project_dir = Path(project_dir)
    stamps = _load(project_dir / ACTIVITY_FILE)

    def stamped(lane: str) -> list[tuple[datetime, str]]:
        entry = stamps.get(lane)
        at = _parse(entry.get("at")) if isinstance(entry, dict) else None
        return [(at, str(entry.get("what") or "other"))] if at else []

    reading = stamped(READING)
    reading += [(at, "read") for v in _load(project_dir / "reviewed.json").values()
                if (at := _parse(v))]
    if at := _parse(_load(project_dir / "bookmark.json").get("timestamp")):
        reading.append((at, "bookmark"))

    working = stamped(WORKING)
    if not working:
        if at := _parse(_load(project_dir / "pipeline_state.json").get("updated_at")):
            working.append((at, "other"))
        try:
            mtime = (project_dir / "corrections_applied.jsonl").stat().st_mtime
            working.append((datetime.fromtimestamp(mtime), "editing"))
        except OSError:
            pass

    return {READING: max(reading, default=None), WORKING: max(working, default=None)}


def merge(activities: Iterable[dict]) -> dict[str, Optional[tuple[datetime, str]]]:
    """The newest of several books' activity, lane by lane (a collection's card)."""
    activities = list(activities)
    return {lane: max((a[lane] for a in activities if a.get(lane)), default=None)
            for lane in LANES}


def newest(activity: dict) -> Optional[tuple[datetime, str, str]]:
    """``(when, lane, what)`` for the latest activity in either lane."""
    return max(((entry[0], lane, entry[1]) for lane in LANES
                if (entry := activity.get(lane))), default=None)


def pick_recent(cards: list[dict], *, now: Optional[datetime] = None,
                limit: int = RECENT_LIMIT, reading_slots: int = READING_SLOTS) -> list[dict]:
    """The cards for the Recent section, newest first.

    The latest-read books get up to ``reading_slots`` places whatever else
    happened; the rest go to the newest activity of any kind. Archived books are
    left out. A library that would fit in the section whole gets none.
    """
    now = now or datetime.now()
    live = [c for c in cards if c["status"] != "archived"]
    if len(live) <= limit:
        return []

    def read_at(card: dict) -> datetime:
        return card["activity"][READING][0]

    def active_at(card: dict) -> datetime:
        return newest(card["activity"])[0]

    held = [c for c in live if c["activity"][READING] and now - read_at(c) <= READING_HOLD]
    picked = sorted(held, key=read_at, reverse=True)[:reading_slots]
    taken = {id(c) for c in picked}
    others = [c for c in live if id(c) not in taken and newest(c["activity"])]
    picked += sorted(others, key=active_at, reverse=True)[:limit - len(picked)]
    return sorted(picked, key=active_at, reverse=True)
