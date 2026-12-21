"""The findings board: every voted finding, its three-way choice, and the live diff.

``votes.json`` (:mod:`src.book_review.vote`) is what the model voted. :func:`build`
puts beside each card what the page needs: the default the vote sets, the choice
in force, each wording shown in a few sentences of context, whether the chosen
edit still lands, and the cards whose edits overlap it.

The page writes one file, ``findings_board.json``::

    {"choices": {card_key: {"state": "apply" | "abstain" | "dismiss",
                            "wording": "judge" | "harness" | null}},
     "saved_at": "...",
     "approved": {"fingerprint": "...", "at": "..."} | null}

**A card with no saved choice is on the model's default.** Any click saves,
including one that picks what the model already picked, so "the user said so"
(``saved``, and ``confirmed`` when it matches the default) is always told apart
from "left on the default". The marks the apply writes follow the same split
(:mod:`src.book_review.findings_apply`).

**Two wordings.** A card may carry the judge's suggestion and the model's own
wording; only one can be applied, so ``wording`` picks it. A card with one
usable wording has nothing to pick.

**Overlaps.** Two cards whose edits touch the same characters of one chunk
cannot both be applied. Saving one on apply moves the other off apply (to
abstain), and the response names it.

Saving different choices drops the approval. ``apply`` runs an approved board
only while its fingerprint (the votes, the choices, and the text of every chunk
a card touches) still matches, so what is written is what was approved. Every
change is appended to ``findings_board_history.jsonl``: ``{ts, key, before,
after, default}``, the rows a later calibration of the vote's floors reads.
"""

from __future__ import annotations

import functools
import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlencode

from src.book_review import review_dir
from src.book_review import vote as fvote

STATES = fvote.VERDICTS
WORDING_JUDGE = "judge"
WORDING_HARNESS = "harness"
SOURCE = "book-review"


def board_path(project_dir: Path) -> Path:
    return review_dir(project_dir) / "findings_board.json"


def history_path(project_dir: Path) -> Path:
    return review_dir(project_dir) / "findings_board_history.jsonl"


def _read_json(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def load(project_dir: Path) -> dict[str, Any]:
    saved = _read_json(board_path(Path(project_dir)))
    if not isinstance(saved, dict):
        saved = {}
    choices = saved.get("choices") if isinstance(saved.get("choices"), dict) else {}
    return {
        "choices": {k: v for k, v in choices.items() if isinstance(k, str) and isinstance(v, dict)},
        "saved_at": saved.get("saved_at"),
        "approved": saved.get("approved") if isinstance(saved.get("approved"), dict) else None,
    }


def _write(project_dir: Path, board: dict[str, Any]) -> None:
    path = board_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(board, ensure_ascii=False, indent=2), encoding="utf-8")


# ── wordings and choices ─────────────────────────────────────────────────────

def wordings(card: dict[str, Any]) -> dict[str, dict[str, str]]:
    """``{wording: {old, new}}`` for every wording this card can apply."""
    out: dict[str, dict[str, str]] = {}
    if card.get("splice") == "ok" and card.get("suggestion"):
        out[WORDING_JUDGE] = {"old": card["excerpt"], "new": card["suggestion"]}
    own = (card.get("vote") or {}).get("own")
    if isinstance(own, dict) and own.get("old") and own.get("new") is not None:
        out[WORDING_HARNESS] = {"old": own["old"], "new": own["new"]}
    return out


def default_choice(card: dict[str, Any]) -> dict[str, Any]:
    available = wordings(card)
    preferred = (card.get("vote") or {}).get("wording")
    wording = preferred if preferred in available else next(iter(available), None)
    state = fvote.default_state(card.get("vote") or {})
    if state == fvote.VERDICT_APPLY and wording is None:
        state = fvote.VERDICT_ABSTAIN
    return {"state": state, "wording": wording}


def clean_choice(card: dict[str, Any], raw: Any) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """A saved choice reduced to what this card can take, or why it cannot be saved."""
    if not isinstance(raw, dict):
        return None, "a choice must be an object"
    state = raw.get("state")
    if state not in STATES:
        return None, f"state must be one of {list(STATES)}"
    available = wordings(card)
    wording = raw.get("wording")
    if wording not in available:
        wording = default_choice(card)["wording"]
    if state == fvote.VERDICT_APPLY and wording is None:
        return None, "nothing to apply: no wording lands; abstain or dismiss it"
    return {"state": state, "wording": wording}, None


def chosen_edit(card: dict[str, Any], choice: dict[str, Any]) -> Optional[dict[str, str]]:
    """The edit this choice would write, whatever its state."""
    return wordings(card).get(choice.get("wording") or "")


# ── the book's text ──────────────────────────────────────────────────────────

class Texts:
    """Chunk texts, read once."""

    def __init__(self, project_dir: Path):
        self.project_dir = Path(project_dir)
        self.chunks: dict[str, Any] = {}

    def chunk(self, chunk_id: str):
        from src.utils.file_io import load_chunk

        if chunk_id not in self.chunks:
            path = self.project_dir / "chunks" / f"{chunk_id}.json"
            self.chunks[chunk_id] = load_chunk(path) if path.exists() else None
        return self.chunks[chunk_id]

    def text(self, chunk_id: str) -> str:
        chunk = self.chunk(chunk_id)
        return (chunk.translated_text if chunk else "") or ""


def span(texts: Texts, card: dict[str, Any], edit: Optional[dict[str, str]]) -> Optional[tuple[int, int]]:
    if not edit:
        return None
    text = texts.text(card["chunk_id"])
    if text.count(edit["old"]) != 1:
        return None
    start = text.find(edit["old"])
    return start, start + len(edit["old"])


def record_for(texts: Texts, card: dict[str, Any], edit: dict[str, str]) -> Optional[dict[str, Any]]:
    """The edit as a corrections record with chunk offsets, else ``None``."""
    where = span(texts, card, edit)
    if where is None:
        return None
    return {
        "chunk_id": card["chunk_id"],
        "chapter_id": card["chapter_id"],
        "project_id": texts.project_dir.name,
        "original_es": edit["old"],
        "corrected_es": edit["new"],
        "chunk_offset_start": where[0],
        "chunk_offset_end": where[1],
        "es_idx": None,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "source": f"{SOURCE}:{card['judge']}",
        "rule": card.get("rule") or None,
        "message": card.get("message") or None,
        "card": card["key"],
    }


def edit_context(texts: Texts, card: dict[str, Any], edit: dict[str, str]) -> Optional[dict[str, str]]:
    """``{before, after}`` over a sentence either side of the edit."""
    from src.quotations.board import context_window

    where = span(texts, card, edit)
    if where is None:
        return None
    text = texts.text(card["chunk_id"])
    start, end = where
    lo, hi, cut_left, cut_right = context_window(text, start, end)
    head, tail = ("…" if cut_left else ""), ("…" if cut_right else "")
    return {"before": head + text[lo:hi].strip() + tail,
            "after": head + (text[lo:start] + edit["new"] + text[end:hi]).strip() + tail}


def overlaps(texts: Texts, cards: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Card key -> keys of the cards whose possible edits touch the same characters."""
    by_chunk: dict[str, list[tuple[int, int, str]]] = {}
    for card in cards:
        for edit in wordings(card).values():
            where = span(texts, card, edit)
            if where:
                by_chunk.setdefault(card["chunk_id"], []).append((where[0], where[1], card["key"]))
    out: dict[str, set[str]] = {}
    for spans in by_chunk.values():
        spans.sort()
        for i, (s1, e1, k1) in enumerate(spans):
            for s2, e2, k2 in spans[i + 1:]:
                if s2 >= e1:
                    break
                if k1 != k2:
                    out.setdefault(k1, set()).add(k2)
                    out.setdefault(k2, set()).add(k1)
    return {k: sorted(v) for k, v in out.items()}


# ── fingerprint, save, approve ───────────────────────────────────────────────

def _open_cards(project_dir: Path, doc: dict[str, Any]) -> list[dict[str, Any]]:
    """The cards not decided by an earlier apply."""
    done = fvote.latest_decisions(project_dir)
    return [c for c in doc.get("cards") or []
            if (done.get(c["key"]) or {}).get("action") not in ("applied", "dismissed")]


def fingerprint(project_dir: Path, doc: dict[str, Any], choices: dict[str, dict]) -> str:
    digest = hashlib.sha256()
    cards = _open_cards(project_dir, doc)
    digest.update(json.dumps([(c["key"], c.get("vote")) for c in cards], sort_keys=True,
                             ensure_ascii=False).encode("utf-8"))
    digest.update(json.dumps(choices, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    texts = Texts(project_dir)
    for chunk_id in sorted({c["chunk_id"] for c in cards}):
        digest.update(chunk_id.encode())
        digest.update(texts.text(chunk_id).encode("utf-8"))
    return digest.hexdigest()[:16]


def effective_choices(cards: list[dict[str, Any]], saved: dict[str, dict]) -> dict[str, dict]:
    out = {}
    for card in cards:
        choice, _problem = clean_choice(card, saved[card["key"]]) if card["key"] in saved else (None, None)
        out[card["key"]] = choice or default_choice(card)
    return out


_BOARD_LOCK = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _BOARD_LOCK:
            return fn(*args, **kwargs)
    return wrapper


@_locked
def save(project_dir: Path, choices: dict[str, Any]) -> dict[str, Any]:
    """Store the page's choices for the cards it names; any change drops the approval.

    A card saved on apply moves every overlapping card that is on apply to
    abstain; ``moved`` names them.
    """
    project_dir = Path(project_dir)
    doc = fvote.load_votes(project_dir)
    if doc is None:
        return {"status": "error", "problems": ["no votes.json; run `vote --yes` first"]}
    cards = _open_cards(project_dir, doc)
    by_key = {c["key"]: c for c in cards}
    problems = [f"no open card: {k}" for k in choices if k not in by_key][:10]
    cleaned: dict[str, dict] = {}
    for key, raw in choices.items():
        if key not in by_key:
            continue
        choice, problem = clean_choice(by_key[key], raw)
        if problem:
            problems.append(f"{key}: {problem}")
        else:
            cleaned[key] = choice
    if problems:
        return {"status": "error", "problems": problems}

    board = load(project_dir)
    before = dict(board["choices"])
    board["choices"].update(cleaned)
    moved: list[str] = []
    applying = [k for k, c in cleaned.items() if c["state"] == fvote.VERDICT_APPLY]
    if applying:
        texts = Texts(project_dir)
        clashes = overlaps(texts, cards)
        in_force = effective_choices(cards, board["choices"])
        for key in applying:
            for other in clashes.get(key, []):
                if other in applying:
                    return {"status": "error",
                            "problems": [f"{key} and {other} change the same words: apply one"]}
                if in_force[other]["state"] == fvote.VERDICT_APPLY:
                    board["choices"][other] = {**in_force[other], "state": fvote.VERDICT_ABSTAIN}
                    moved.append(other)
    if board["choices"] != before:
        board["approved"] = None
    board["saved_at"] = datetime.now().isoformat(timespec="seconds")
    _write(project_dir, board)
    _log(project_dir, by_key, before, board, list(cleaned) + moved)
    return {"status": "ok", "moved": sorted(set(moved))}


def _log(project_dir: Path, by_key: dict, before: dict, board: dict, keys: list[str]) -> None:
    rows = []
    for key in dict.fromkeys(keys):
        if board["choices"].get(key) != before.get(key):
            rows.append({"ts": board["saved_at"], "key": key, "before": before.get(key),
                         "after": board["choices"][key],
                         "default": default_choice(by_key[key]),
                         "vote": {k: (by_key[key].get("vote") or {}).get(k)
                                  for k in ("verdict", "confidence")}})
    if rows:
        path = history_path(project_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")


@_locked
def reset(project_dir: Path, keys: list[str]) -> dict[str, Any]:
    """Put these cards back on the model's default (forget the user's pick)."""
    project_dir = Path(project_dir)
    board = load(project_dir)
    before = dict(board["choices"])
    for key in keys:
        board["choices"].pop(key, None)
    if board["choices"] != before:
        board["approved"] = None
        board["saved_at"] = datetime.now().isoformat(timespec="seconds")
        _write(project_dir, board)
    return {"status": "ok"}


@_locked
def approve(project_dir: Path) -> dict[str, Any]:
    """Approve the board as it stands. The saved picks stay picks; defaults stay defaults."""
    project_dir = Path(project_dir)
    doc = fvote.load_votes(project_dir)
    if doc is None:
        return {"status": "error", "problems": ["no votes.json; run `vote --yes` first"]}
    board = load(project_dir)
    cards = _open_cards(project_dir, doc)
    in_force = effective_choices(cards, board["choices"])
    clashes = overlaps(Texts(project_dir), cards)
    both = sorted({tuple(sorted((k, o))) for k, others in clashes.items() for o in others
                   if in_force[k]["state"] == in_force[o]["state"] == fvote.VERDICT_APPLY})
    if both:
        return {"status": "error",
                "problems": [f"{a} and {b} change the same words: apply one" for a, b in both]}
    board["approved"] = {"fingerprint": fingerprint(project_dir, doc, board["choices"]),
                         "at": datetime.now().isoformat(timespec="seconds")}
    _write(project_dir, board)
    return {"status": "ok", "approved": board["approved"]}


@_locked
def unapprove(project_dir: Path) -> dict[str, Any]:
    board = load(project_dir)
    board["approved"] = None
    _write(Path(project_dir), board)
    return {"status": "ok"}


@_locked
def clear_after_apply(project_dir: Path, keys: list[str]) -> None:
    """Drop the applied cards' picks and the approval."""
    board = load(project_dir)
    for key in keys:
        board["choices"].pop(key, None)
    board["approved"] = None
    _write(Path(project_dir), board)


def approved_choices(project_dir: Path) -> tuple[Optional[dict[str, dict]], Optional[str]]:
    """``(choices in force, None)`` for an approved board that still holds, else ``(None, why)``."""
    project_dir = Path(project_dir)
    doc = fvote.load_votes(project_dir)
    if doc is None:
        return None, "no votes.json; run `vote --yes` first"
    board = load(project_dir)
    if not board["approved"]:
        return None, "the board is not approved; approve it on the page first"
    if fingerprint(project_dir, doc, board["choices"]) != board["approved"].get("fingerprint"):
        return None, ("the board changed since it was approved (a re-vote, a pick, or a chapter "
                      "edited); open the page, check the diffs and approve again")
    return effective_choices(_open_cards(project_dir, doc), board["choices"]), None


# ── the page's state ─────────────────────────────────────────────────────────

def _moot_chapters(project_dir: Path) -> dict[str, str]:
    """Chapter -> the recommendation id whose picked ``retranslate`` covers it."""
    from src.book_review import board as review_board
    from src.book_review.apply import parse_selection
    from src.book_review.synthesize import recommendations_path

    doc = _read_json(recommendations_path(project_dir)) or {}
    try:
        chosen = parse_selection(review_board.load(project_dir)["selection"])
    except (ValueError, KeyError):
        return {}
    out: dict[str, str] = {}
    for rec in doc.get("recommendations") or []:
        if rec.get("id") not in chosen:
            continue
        numbers = chosen[rec["id"]]
        for n, patch in enumerate(rec.get("patches") or [], start=1):
            if patch.get("type") == "retranslate" and (numbers is None or n in numbers):
                for chapter in patch.get("chapters") or []:
                    out[chapter] = rec["id"]
    return out


def _reader_url(project_dir: Path, card: dict[str, Any], text: str) -> Optional[str]:
    """The reader at the card's sentence, flashed on landing."""
    at = text.find(card.get("excerpt") or "\0")
    if at < 0:
        return None
    anchor = text[at:at + 60]
    back = f"/book-review/{project_dir.name}/findings#card-{quote(card['key'], safe='')}"
    query = urlencode({"anchor": anchor, "hl": 1, "near": 1, "return_to": back})
    return f"/read/{project_dir.name}/{card['chapter_id']}?{query}"


def band(state: str) -> int:
    return {fvote.VERDICT_APPLY: 0, fvote.VERDICT_ABSTAIN: 1, fvote.VERDICT_DISMISS: 2}[state]


def build(project_dir: Path) -> dict[str, Any]:
    """Everything the page draws: cards in default-band order, most confident first."""
    from src.corrections_apply import apply_to_chunk

    project_dir = Path(project_dir)
    doc = fvote.load_votes(project_dir)
    if doc is None:
        return {"status": "empty", "project": project_dir.name, "cards": [], "counts": {}}
    board = load(project_dir)
    decisions = fvote.latest_decisions(project_dir)
    cards = _open_cards(project_dir, doc)
    choices = effective_choices(cards, board["choices"])
    texts = Texts(project_dir)
    clashes = overlaps(texts, cards)
    moot = _moot_chapters(project_dir)

    # The live dry run: every apply pick on in-memory copies, per chunk.
    per_chunk: dict[str, list[tuple[str, dict]]] = {}
    for card in cards:
        choice = choices[card["key"]]
        edit = chosen_edit(card, choice)
        if choice["state"] == fvote.VERDICT_APPLY and edit:
            record = record_for(texts, card, edit)
            if record:
                per_chunk.setdefault(card["chunk_id"], []).append((card["key"], record))
    lands: set[str] = set()
    for chunk_id, items in per_chunk.items():
        chunk = texts.chunk(chunk_id)
        if chunk is None:
            continue
        _u, _n, applied = apply_to_chunk(chunk.model_copy(deep=True),
                                         [{k: v for k, v in r.items() if k != "card"} for _k, r in items])
        lands.update(items[i][0] for i in applied)

    views = []
    counts: dict[str, Any] = {"cards": len(cards), "apply": 0, "abstain": 0, "dismiss": 0,
                              "picked": 0, "confirmed": 0, "not_landing": 0, "new": 0,
                              "by_judge": {}, "by_default": {"apply": 0, "abstain": 0, "dismiss": 0}}
    for card in cards:
        key = card["key"]
        default = default_choice(card)
        choice = choices[key]
        saved = key in board["choices"]
        text = texts.text(card["chunk_id"])
        view = {k: card.get(k) for k in (
            "key", "source", "judge", "status", "why", "chunk_id", "chapter_id", "rule",
            "category", "severity", "message", "excerpt", "suggestion", "splice", "vote")}
        view["wordings"] = [
            {"id": wid, "old": edit["old"], "new": edit["new"],
             "context": edit_context(texts, card, edit)}
            for wid, edit in wordings(card).items()
        ]
        if not view["wordings"]:
            # Nothing to apply; still show where the finding sits.
            where = text.find(card.get("excerpt") or "\0")
            if where >= 0:
                from src.quotations.board import context_window

                lo, hi, cl, cr = context_window(text, where, where + len(card["excerpt"]))
                view["context"] = ("…" if cl else "") + text[lo:hi].strip() + ("…" if cr else "")
        view["default"] = default
        view["choice"] = choice
        view["saved"] = saved
        # A pick that applies the other wording is the user's own choice, not a
        # confirmation, even though the state matches the default.
        other_wording = (choice["state"] == fvote.VERDICT_APPLY and len(view["wordings"]) > 1
                         and choice.get("wording") != default.get("wording"))
        view["confirmed"] = saved and choice["state"] == default["state"] and not other_wording
        view["rank"] = fvote.rank(card.get("vote") or {})
        view["overlaps_with"] = clashes.get(key, [])
        view["moot_by"] = moot.get(card["chapter_id"])
        view["lands"] = key in lands if choice["state"] == fvote.VERDICT_APPLY else None
        view["reader_url"] = _reader_url(project_dir, card, text)
        views.append(view)
        counts[choice["state"]] += 1
        counts["by_default"][default["state"]] += 1
        counts["picked"] += int(saved)
        counts["confirmed"] += int(view["confirmed"])
        counts["new"] += int(card["source"] == "harness")
        if view["lands"] is False:
            counts["not_landing"] += 1
        counts["by_judge"][card["judge"]] = counts["by_judge"].get(card["judge"], 0) + 1

    views.sort(key=lambda v: (band(v["default"]["state"]), -v["rank"], v["chapter_id"], v["key"]))
    approved = board["approved"]
    if approved and approved.get("fingerprint") != fingerprint(project_dir, doc, board["choices"]):
        approved = {**approved, "stale": True}
    done_count = sum(1 for r in decisions.values() if r.get("action") in ("applied", "dismissed"))
    return {
        "status": "ok",
        "project": project_dir.name,
        "worker_model": doc.get("worker_model"),
        "committed_at": doc.get("committed_at"),
        "floors": doc.get("floors"),
        "cards": views,
        "counts": counts,
        "decided_before": done_count,
        "saved_at": board["saved_at"],
        "approved": approved,
        "missing_jobs": doc.get("missing") or [],
        "failed_jobs": doc.get("failed") or [],
    }


def summary(project_dir: Path) -> dict[str, Any]:
    """What the CLI relays: counts, approval, and why not."""
    state = build(project_dir)
    if state["status"] != "ok":
        return {"cards": 0, "approved": False, "not_approved_because": "no votes yet"}
    _choices, problem = approved_choices(project_dir)
    return {
        "cards": state["counts"]["cards"],
        "counts": {k: state["counts"][k] for k in ("apply", "abstain", "dismiss", "picked",
                                                   "confirmed", "not_landing", "new")},
        "by_default": state["counts"]["by_default"],
        "approved": problem is None,
        "not_approved_because": problem,
    }
