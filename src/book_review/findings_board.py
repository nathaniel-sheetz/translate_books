"""The findings board: every voted finding, its three-way choice, and the live diff.

``votes.json`` (:mod:`src.book_review.vote`) is what the model voted. :func:`build`
puts beside each card what the page needs: the default the vote sets, the choice
in force, each wording shown in a few sentences of context, whether the chosen
edit still lands, and the cards whose edits overlap it.

The page writes one file, ``findings_board.json``::

    {"choices": {card_key: {"state": "apply" | "abstain" | "dismiss",
                            "wording": "judge" | "harness" | null,
                            "edit": {"old", "new"}}},     # on an apply
     "floors": {judge: 0.5..1.0},
     "saved_at": "...",
     "approved": {"fingerprint": "...", "at": "..."} | null}

**A card with no saved choice is on the model's default.** Any click saves,
including one that picks what the model already picked, so "the user said so"
(``saved``, and ``confirmed`` when it matches the default) is always told apart
from "left on the default". The marks the apply writes follow the same split
(:mod:`src.book_review.findings_apply`).

**A pick to apply holds only for the words it was made on** (``edit``). When a
re-vote or a re-judge leaves the card without them, the card goes back to its
default, unsaved, and says so (``pick_void``).

**Two wordings.** A card may carry the judge's suggestion and the model's own
wording; only one can be applied, so ``wording`` picks it. A card with one
usable wording has nothing to pick.

**Linked cards.** Cards whose edits cover some of the same characters of one chunk
are shown together (``groups``). What matters is the words each edit really changes
(:func:`hunks`): when those are apart, the edits combine into one
(:func:`land`), and when they meet, only one can be applied. Saving one on apply
then moves the other off apply (to abstain, with ``moved_by``), and the response
names it. A combination is only approved once every edit in it is a saved pick, so
nobody approves a merge they were not shown. Two edits that only sit side by side
can both be applied unless together they repeat a word ("se fue a" + "a casa"):
:func:`land` finds that, for the page and for the apply.

**Floors by type.** Where a card with no saved choice starts is its vote against
its type's floor (:func:`src.book_review.vote.floor_for`): the book's own from
``floors`` when the page set one, else the repo's. Moving a floor moves only the
cards still on their default; a saved pick stays put.

Saving different choices or floors drops the approval. ``apply`` runs an approved board
only while its fingerprint (the cards and votes, the choices, and the text of every
chunk a card touches) still matches, so what is written is what was approved. The
page sends back the fingerprint it drew, and :func:`approve` refuses another. Every
change is appended to ``findings_board_history.jsonl``: ``{ts, key, before,
after, default, vote}`` (``after`` is null when a card goes back to its default),
the rows a later calibration of the vote's floors reads, and
a floor change as ``{ts, floors: {before, after}}``.
"""

from __future__ import annotations

import difflib
import functools
import hashlib
import json
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlencode

from src.book_review import review_dir, write_json_atomic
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


class BoardUnreadable(ValueError):
    """``findings_board.json`` is there but cannot be read: never treat it as empty,
    or the next save would write that over the user's picks."""


def load(project_dir: Path) -> dict[str, Any]:
    path = board_path(Path(project_dir))
    saved = _read_json(path)
    if not isinstance(saved, dict):
        if path.exists():
            raise BoardUnreadable("findings_board.json cannot be read; repair it or move it "
                                  "aside (that forgets the picks)")
        saved = {}
    choices = saved.get("choices") if isinstance(saved.get("choices"), dict) else {}
    floors = saved.get("floors") if isinstance(saved.get("floors"), dict) else {}
    return {
        "choices": {k: v for k, v in choices.items() if isinstance(k, str) and isinstance(v, dict)},
        "floors": {k: float(v) for k, v in floors.items()
                   if isinstance(k, str) and _floor_ok(v)},
        "saved_at": saved.get("saved_at"),
        "approved": saved.get("approved") if isinstance(saved.get("approved"), dict) else None,
    }


def _floor_ok(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and fvote.FLOOR_MIN <= value <= fvote.FLOOR_MAX)


def _write(project_dir: Path, board: dict[str, Any]) -> None:
    write_json_atomic(board_path(project_dir), board)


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


def default_choice(card: dict[str, Any], floors: Optional[dict[str, float]] = None) -> dict[str, Any]:
    """The choice a card starts on; ``floors`` are the book's own (``load()["floors"]``)."""
    available = wordings(card)
    preferred = (card.get("vote") or {}).get("wording")
    wording = preferred if preferred in available else next(iter(available), None)
    state = fvote.default_state(card.get("vote") or {}, fvote.floor_for(card.get("judge"), floors))
    if state == fvote.VERDICT_APPLY and wording is None:
        state = fvote.VERDICT_ABSTAIN
    return {"state": state, "wording": wording}


def clean_choice(card: dict[str, Any], raw: Any,
                 floors: Optional[dict[str, float]] = None) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """A saved choice reduced to what this card can take, or why it cannot be saved."""
    if not isinstance(raw, dict):
        return None, "a choice must be an object"
    state = raw.get("state")
    if state not in STATES:
        return None, f"state must be one of {list(STATES)}"
    available = wordings(card)
    wording = raw.get("wording")
    if not isinstance(wording, str) or wording not in available:
        wording = default_choice(card, floors)["wording"]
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


_TOKEN = re.compile(r"\w+|\s+|[^\w\s]")


@functools.lru_cache(maxsize=1024)
def hunks(old: str, new: str) -> tuple[tuple[int, int, str], ...]:
    """The parts of ``old`` the edit really changes: ``(start, end, replacement)``.

    Two changes with only white space between them count as one.
    """
    a, b = _TOKEN.findall(old), _TOKEN.findall(new)
    at = [0]
    for token in a:
        at.append(at[-1] + len(token))
    out: list[tuple[int, int, str]] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        start, end, words = at[i1], at[i2], "".join(b[j1:j2])
        if out and not old[out[-1][1]:start].strip():
            words = out[-1][2] + old[out[-1][1]:start] + words
            start = out.pop()[0]
        out.append((start, end, words))
    return tuple(out)


def _placed(record: dict[str, Any]) -> set[tuple[int, int, str]]:
    base = record["chunk_offset_start"]
    return {(base + s, base + e, words) for s, e, words in hunks(record["original_es"], record["corrected_es"])}


def _share_text(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return (a["chunk_offset_start"] < b["chunk_offset_end"]
            and b["chunk_offset_start"] < a["chunk_offset_end"])


def conflict(a: Optional[dict[str, Any]], b: Optional[dict[str, Any]]) -> bool:
    """Whether two edits of one chunk (records) cannot both be made: the words they
    change meet, and they do not make the very same change there."""
    if not a or not b or not _share_text(a, b):
        return False
    return any(x != y and x[0] <= y[1] and y[0] <= x[1] for x in _placed(a) for y in _placed(b))


def combine(text: str, records: list[dict[str, Any]]) -> dict[str, Any]:
    """One record that makes every one of these edits, none of which conflict."""
    if len(records) == 1:
        return records[0]
    lo = min(r["chunk_offset_start"] for r in records)
    hi = max(r["chunk_offset_end"] for r in records)
    new = text[lo:hi]
    for start, end, words in sorted(set().union(*map(_placed, records)), reverse=True):
        new = new[:start - lo] + words + new[end - lo:]
    return {**records[0], "original_es": text[lo:hi], "corrected_es": new,
            "chunk_offset_start": lo, "chunk_offset_end": hi, "source": f"{SOURCE}:combined",
            "rule": " + ".join(dict.fromkeys(r["rule"] for r in records if r.get("rule"))) or None,
            "message": " | ".join(dict.fromkeys(r["message"] for r in records if r.get("message"))) or None}


def already_in(text: str, edit: dict[str, str]) -> bool:
    """The edit is made: the new words are in the chunk and the old ones only inside them."""
    old, new = edit["old"], edit["new"]
    if not new or new not in text:
        return False
    if old in new:
        return text.count(old) == text.count(new) * new.count(old)
    return old not in text


def _repeated(text: str, records: list[dict[str, Any]]) -> Optional[str]:
    """Words the edited ``text`` repeats at the edge of an edit, else ``None``.

    ``classify_fix`` clears each edit alone against the unedited text; two edits
    side by side can still repeat a word between them. ``records`` are in text
    order with offsets into the unedited text.
    """
    from src.judges.fixes import restated_context

    shift = 0
    for record in records:
        old, new = record["original_es"], record["corrected_es"]
        start = record["chunk_offset_start"] + shift
        shift += len(new) - len(old)
        if new and text[start:start + len(new)] == new:
            words = restated_context(text, start, start + len(new), new, baseline=old)
            if words:
                return words
    return None


def land(chunk, items: list[tuple[str, dict[str, Any]]]):
    """Apply ``(card key, record)`` edits to a copy of ``chunk``.

    Edits that cover the same text without changing the same words are made as one
    (:func:`combine`): their cards come back with one record, the same object. Of two
    that conflict, the first in the text is made and the other left out.

    Returns ``(updated chunk, landed items, {key: words | None})``. The last names
    the cards left out: with the words that card would repeat beside another
    edit, or ``None`` when its edit did not land.
    """
    from src.corrections_apply import apply_to_chunk

    def attempt(batch):
        records = [{k: v for k, v in r.items() if k != "card"} for _k, r in batch]
        updated, _n, applied = apply_to_chunk(chunk.model_copy(deep=True), records)
        return updated, [batch[i] for i in sorted(applied)]

    def by_card(units):
        return [(key, record) for keys, record in units for key in keys]

    refused: dict[str, Optional[str]] = {}
    clusters: list[list[tuple[str, dict[str, Any]]]] = []
    for key, record in sorted(items, key=lambda item: item[1]["chunk_offset_start"]):
        if clusters and record["chunk_offset_start"] < max(r["chunk_offset_end"] for _k, r in clusters[-1]):
            if any(conflict(record, r) for _k, r in clusters[-1]):
                refused[key] = None
            else:
                clusters[-1].append((key, record))
        else:
            clusters.append([(key, record)])
    text = chunk.translated_text or ""
    ordered = [([k for k, _r in cluster], combine(text, [r for _k, r in cluster])) for cluster in clusters]

    updated, landed = attempt(ordered)
    done = {k for k, _r in by_card(landed)}
    refused.update({k: None for k, _r in by_card(ordered) if k not in done})
    if _repeated(updated.translated_text or "", [r for _k, r in landed]) is None:
        return updated, by_card(landed), refused
    kept: list[tuple[list[str], dict[str, Any]]] = []
    for item in landed:
        trial, fitted = attempt(kept + [item])
        words = _repeated(trial.translated_text or "", [r for _k, r in fitted])
        if words or len(fitted) <= len(kept):
            refused.update({key: words for key in item[0]})
        else:
            kept.append(item)
    updated, landed = attempt(kept)
    return updated, by_card(landed), refused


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


def linked_groups(clashes: dict[str, list[str]]) -> list[list[str]]:
    """The cards :func:`overlaps` ties together, directly or through another."""
    out: list[list[str]] = []
    seen: set[str] = set()
    for key in sorted(clashes):
        if key in seen:
            continue
        group, todo = [], [key]
        while todo:
            at = todo.pop()
            if at not in seen:
                seen.add(at)
                group.append(at)
                todo += clashes.get(at, [])
        out.append(sorted(group))
    return out


def standoffs(texts: Texts, cards: list[dict[str, Any]], choices: dict[str, dict], picks: dict[str, dict],
              clashes: dict[str, list[str]]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """``(pairs on apply that conflict, pairs on apply that combine but were not all
    picked)``: what an approval refuses."""
    by_key = {c["key"]: c for c in cards}
    fighting, unseen = [], []
    for a in sorted(clashes):
        for b in clashes[a]:
            if a > b or not choices[a]["state"] == choices[b]["state"] == fvote.VERDICT_APPLY:
                continue
            ra, rb = (record_for(texts, by_key[k], chosen_edit(by_key[k], choices[k]) or {"old": "", "new": ""})
                      for k in (a, b))
            if not ra or not rb or not _share_text(ra, rb):
                continue
            if conflict(ra, rb):
                fighting.append((a, b))
            elif a not in picks or b not in picks:
                unseen.append((a, b))
    return fighting, unseen


# ── fingerprint, save, approve ───────────────────────────────────────────────

def _open_cards(project_dir: Path, doc: dict[str, Any]) -> list[dict[str, Any]]:
    """The cards not decided by an earlier apply."""
    done = fvote.latest_decisions(project_dir)
    return [c for c in doc.get("cards") or []
            if not fvote.is_decided(done, c["key"], c["chunk_id"])]


def fingerprint(project_dir: Path, doc: dict[str, Any], choices: dict[str, dict],
                floors: Optional[dict[str, float]] = None) -> str:
    """The cards, their votes and wordings, the choices, the floor each card starts
    on, and the text they touch."""
    digest = hashlib.sha256()
    cards = _open_cards(project_dir, doc)
    digest.update(json.dumps([(c["key"], c.get("vote"), c.get("excerpt"), c.get("suggestion"),
                               c.get("splice")) for c in cards],
                             sort_keys=True, ensure_ascii=False).encode("utf-8"))
    digest.update(json.dumps(choices, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    # The floors in force, repo defaults included, so a moved floor (on the page
    # or in vote.py) that moves a default voids the approval.
    in_force = {j: fvote.floor_for(j, floors) for j in sorted({c.get("judge") or "" for c in cards})}
    digest.update(json.dumps(in_force, sort_keys=True).encode("utf-8"))
    texts = Texts(project_dir)
    for chunk_id in sorted({c["chunk_id"] for c in cards}):
        digest.update(chunk_id.encode())
        digest.update(texts.text(chunk_id).encode("utf-8"))
    return digest.hexdigest()[:16]


def live_picks(cards: list[dict[str, Any]], saved: dict[str, dict],
               floors: Optional[dict[str, float]] = None) -> dict[str, dict]:
    """The saved picks that still mean what the user picked, as ``{state, wording}``.

    An apply is matched on the words it was made on: under the other wording's
    name when they moved there, and not at all when the card no longer has them.
    """
    out: dict[str, dict] = {}
    for card in cards:
        raw = saved.get(card["key"])
        choice = clean_choice(card, raw, floors)[0] if raw is not None else None
        if choice is None:
            continue
        edit = raw.get("edit")
        if choice["state"] == fvote.VERDICT_APPLY and edit is not None:
            available = wordings(card)
            if available.get(choice["wording"]) != edit:
                same = next((w for w, e in available.items() if e == edit), None)
                if same is None:
                    continue
                choice["wording"] = same
        out[card["key"]] = choice
    return out


def effective_choices(cards: list[dict[str, Any]], saved: dict[str, dict],
                      floors: Optional[dict[str, float]] = None) -> dict[str, dict]:
    picks = live_picks(cards, saved, floors)
    return {c["key"]: picks.get(c["key"]) or default_choice(c, floors) for c in cards}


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

    A card saved on apply moves every card on apply whose edit conflicts with its own
    to abstain; ``moved`` names them. An edit it can be combined with stays.
    """
    project_dir = Path(project_dir)
    doc = fvote.load_votes(project_dir)
    if doc is None:
        return {"status": "error", "problems": ["no votes.json; run `vote --yes` first"]}
    cards = _open_cards(project_dir, doc)
    by_key = {c["key"]: c for c in cards}
    board = load(project_dir)
    problems = [f"no open card: {k}" for k in choices if k not in by_key][:10]
    cleaned: dict[str, dict] = {}
    for key, raw in choices.items():
        if key not in by_key:
            continue
        choice, problem = clean_choice(by_key[key], raw, board["floors"])
        if problem:
            problems.append(f"{key}: {problem}")
        else:
            if choice["state"] == fvote.VERDICT_APPLY:
                choice["edit"] = chosen_edit(by_key[key], choice)
            cleaned[key] = choice
    if problems:
        return {"status": "error", "problems": problems}

    before = dict(board["choices"])
    board["choices"].update(cleaned)
    moved: list[str] = []
    applying = [k for k, c in cleaned.items() if c["state"] == fvote.VERDICT_APPLY]
    if applying:
        texts = Texts(project_dir)
        clashes = overlaps(texts, cards)
        in_force = effective_choices(cards, board["choices"], board["floors"])
        def record(key):
            return record_for(texts, by_key[key], chosen_edit(by_key[key], in_force[key]) or {"old": "", "new": ""})

        for key in applying:
            for other in clashes.get(key, []):
                if in_force[other]["state"] != fvote.VERDICT_APPLY or not conflict(record(key), record(other)):
                    continue
                if other in applying:
                    return {"status": "error",
                            "problems": [f"{key} and {other} change the same words: apply one"]}
                board["choices"][other] = {**in_force[other], "state": fvote.VERDICT_ABSTAIN, "moved_by": key}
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
            card = by_key.get(key) or {}
            rows.append({"ts": board["saved_at"], "key": key, "before": before.get(key),
                         "after": board["choices"].get(key),
                         "default": default_choice(card, board["floors"]) if card else None,
                         "vote": {k: (card.get("vote") or {}).get(k)
                                  for k in ("verdict", "confidence")}})
    if rows:
        path = history_path(project_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")


@_locked
def set_floors(project_dir: Path, floors: dict[str, Any]) -> dict[str, Any]:
    """Set this book's floor for each type named (``{judge: 0.5..1.0}``); ``None`` goes
    back to the repo's. A change drops the approval: cards on their default move."""
    project_dir = Path(project_dir)
    if not isinstance(floors, dict):
        return {"status": "error", "problems": ["floors must be an object"]}
    problems = [f"{judge}: a floor must be a number from {fvote.FLOOR_MIN} to {fvote.FLOOR_MAX}"
                for judge, value in floors.items()
                if not isinstance(judge, str) or not judge or (value is not None and not _floor_ok(value))]
    if problems:
        return {"status": "error", "problems": problems}
    board = load(project_dir)
    before = dict(board["floors"])
    for judge, value in floors.items():
        # A value equal to the repo's is no override: the type follows vote.py again.
        if value is None or round(float(value), 4) == round(fvote.floor_for(judge), 4):
            board["floors"].pop(judge, None)
        else:
            board["floors"][judge] = round(float(value), 4)
    if board["floors"] != before:
        board["approved"] = None
        board["saved_at"] = datetime.now().isoformat(timespec="seconds")
        _write(project_dir, board)
        path = history_path(project_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"ts": board["saved_at"],
                                     "floors": {"before": before, "after": board["floors"]}}) + "\n")
    return {"status": "ok", "floors": board["floors"]}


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
        doc = fvote.load_votes(project_dir) or {}
        _log(project_dir, {c["key"]: c for c in doc.get("cards") or []}, before, board, keys)
    return {"status": "ok"}


@_locked
def approve(project_dir: Path, *, shown: Optional[str] = None) -> dict[str, Any]:
    """Approve the board as it stands. The saved picks stay picks; defaults stay defaults.

    ``shown`` is the fingerprint the page drew (:func:`build`): another one means
    the user is approving something they have not seen, and is refused (``stale``).
    """
    project_dir = Path(project_dir)
    doc = fvote.load_votes(project_dir)
    if doc is None:
        return {"status": "error", "problems": ["no votes.json; run `vote --yes` first"]}
    board = load(project_dir)
    current = fingerprint(project_dir, doc, board["choices"], board["floors"])
    if shown is not None and shown != current:
        return {"status": "error", "stale": True,
                "problems": ["the board changed since this page was drawn; check it and approve again"]}
    cards = _open_cards(project_dir, doc)
    in_force = effective_choices(cards, board["choices"], board["floors"])
    texts = Texts(project_dir)
    both, unseen = standoffs(texts, cards, in_force, live_picks(cards, board["choices"], board["floors"]),
                             overlaps(texts, cards))
    if both or unseen:
        return {"status": "error",
                "problems": [f"{a} and {b} change the same words: apply one" for a, b in both]
                + [f"{a} and {b} would be combined: check the result and accept it" for a, b in unseen]}
    board["approved"] = {"fingerprint": current,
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
    if fingerprint(project_dir, doc, board["choices"], board["floors"]) != board["approved"].get("fingerprint"):
        return None, ("the board changed since it was approved (a re-vote, a pick, a floor, or a "
                      "chapter edited); open the page, check the diffs and approve again")
    return effective_choices(_open_cards(project_dir, doc), board["choices"], board["floors"]), None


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


def _group_view(texts: Texts, by_key: dict[str, dict], keys: list[str], choices: dict[str, dict],
                landing: dict[str, dict]) -> dict[str, Any]:
    """Linked cards in text order, the stretch they share as it is and as the choices in
    force would leave it, and which of them (each in its chosen wording) conflict."""
    from src.quotations.board import context_window

    text = texts.text(by_key[keys[0]]["chunk_id"])
    spans = {k: [s for s in (span(texts, by_key[k], e) for e in wordings(by_key[k]).values()) if s]
             for k in keys}
    keys = sorted(keys, key=lambda k: (min(spans[k]), k))
    records = {k: record_for(texts, by_key[k], chosen_edit(by_key[k], choices[k]) or {"old": "", "new": ""})
               for k in keys}
    lo, hi, cut_left, cut_right = context_window(text, min(s for k in keys for s, _e in spans[k]),
                                                 max(e for k in keys for _s, e in spans[k]), sentences=0)
    head, tail = ("…" if cut_left else ""), ("…" if cut_right else "")
    after = text[lo:hi]
    made = {id(landing[k]): landing[k] for k in keys if k in landing}
    for record in sorted(made.values(), key=lambda r: -r["chunk_offset_start"]):
        after = (after[:record["chunk_offset_start"] - lo] + record["corrected_es"]
                 + after[record["chunk_offset_end"] - lo:])
    return {"keys": keys, "before": head + text[lo:hi].strip() + tail, "after": head + after.strip() + tail,
            "conflicts": [[a, b] for i, a in enumerate(keys) for b in keys[i + 1:]
                          if conflict(records[a], records[b])]}


def build(project_dir: Path) -> dict[str, Any]:
    """Everything the page draws: cards in default-band order, most confident first."""
    project_dir = Path(project_dir)
    doc = fvote.load_votes(project_dir)
    if doc is None:
        return {"status": "empty", "project": project_dir.name, "cards": [], "counts": {}}
    board = load(project_dir)
    decisions = fvote.latest_decisions(project_dir)
    cards = _open_cards(project_dir, doc)
    floors = board["floors"]
    choices = effective_choices(cards, board["choices"], floors)
    picks = live_picks(cards, board["choices"], floors)
    texts = Texts(project_dir)
    clashes = overlaps(texts, cards)
    moot = _moot_chapters(project_dir)

    # The live dry run: every apply pick on in-memory copies, per chunk.
    # An edit already in the text (an apply cut off before its ledger row) lands:
    # the apply records it without writing it again.
    per_chunk: dict[str, list[tuple[str, dict]]] = {}
    made: set[str] = set()
    for card in cards:
        choice = choices[card["key"]]
        edit = chosen_edit(card, choice)
        if choice["state"] == fvote.VERDICT_APPLY and edit:
            if already_in(texts.text(card["chunk_id"]), edit):
                made.add(card["key"])
                continue
            record = record_for(texts, card, edit)
            if record:
                per_chunk.setdefault(card["chunk_id"], []).append((card["key"], record))
    lands: set[str] = set(made)
    repeats: dict[str, str] = {}
    landing: dict[str, dict] = {}
    for chunk_id, items in per_chunk.items():
        _updated, landed, refused = land(texts.chunk(chunk_id), items)
        lands.update(k for k, _r in landed)
        landing.update(landed)
        repeats.update({k: words for k, words in refused.items() if words})
    fighting, unseen = standoffs(texts, cards, choices, picks, clashes)
    blocks = {k: "combine" for pair in unseen for k in pair if k not in picks}
    blocks.update({k: "conflict" for pair in fighting for k in pair})

    views = []
    counts: dict[str, Any] = {"cards": len(cards), "apply": 0, "abstain": 0, "dismiss": 0,
                              "picked": 0, "confirmed": 0, "not_landing": 0, "blocking": 0, "new": 0,
                              "by_judge": {}, "by_default": {"apply": 0, "abstain": 0, "dismiss": 0},
                              "by_judge_default": {}}
    for card in cards:
        key = card["key"]
        default = default_choice(card, floors)
        choice = choices[key]
        saved = key in picks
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
        view["pick_void"] = key in board["choices"] and not saved
        # A pick that applies the other wording is the user's own choice, not a
        # confirmation, even though the state matches the default.
        other_wording = (choice["state"] == fvote.VERDICT_APPLY and len(view["wordings"]) > 1
                         and choice.get("wording") != default.get("wording"))
        view["confirmed"] = saved and choice["state"] == default["state"] and not other_wording
        view["rank"] = fvote.rank(card.get("vote") or {})
        view["overlaps_with"] = clashes.get(key, [])
        view["moot_by"] = moot.get(card["chapter_id"])
        view["lands"] = key in lands if choice["state"] == fvote.VERDICT_APPLY else None
        # What stops an approval at this card, and which pick took it off apply.
        view["blocks"] = blocks.get(key) or ("lands" if view["lands"] is False else None)
        view["moved_by"] = (board["choices"][key].get("moved_by") if saved else None)
        view["already_in"] = key in made
        view["repeats"] = repeats.get(key)
        view["reader_url"] = _reader_url(project_dir, card, text)
        views.append(view)
        counts[choice["state"]] += 1
        counts["by_default"][default["state"]] += 1
        counts["picked"] += int(saved)
        counts["confirmed"] += int(view["confirmed"])
        counts["new"] += int(card["source"] == "harness")
        if view["lands"] is False:
            counts["not_landing"] += 1
        counts["blocking"] += int(bool(view["blocks"]))
        counts["by_judge"][card["judge"]] = counts["by_judge"].get(card["judge"], 0) + 1
        per = counts["by_judge_default"].setdefault(card["judge"], {"apply": 0, "abstain": 0, "dismiss": 0})
        per[default["state"]] += 1

    views.sort(key=lambda v: (band(v["default"]["state"]), -v["rank"], v["chapter_id"], v["key"]))
    approved = board["approved"]
    current = fingerprint(project_dir, doc, board["choices"], floors)
    if approved and approved.get("fingerprint") != current:
        approved = {**approved, "stale": True}
    done_count = sum(1 for r in decisions.values() if r.get("action") in ("applied", "dismissed"))
    return {
        "status": "ok",
        "project": project_dir.name,
        "worker_model": doc.get("worker_model"),
        "committed_at": doc.get("committed_at"),
        # The floors the defaults below were computed with, one per type on the
        # board, not the ones stored at commit. ``book`` marks the page's own.
        "floors": {
            "default": fvote.DEFAULT_FLOOR, "min": fvote.FLOOR_MIN, "max": fvote.FLOOR_MAX,
            "calibrated": False,
            "by_type": {judge: {"floor": fvote.floor_for(judge, floors), "repo": fvote.floor_for(judge),
                                "book": judge in floors}
                        for judge in sorted(counts["by_judge"])},
        },
        "cards": views,
        "groups": [_group_view(texts, {c["key"]: c for c in cards}, keys, choices, landing)
                   for keys in linked_groups(clashes)],
        "counts": counts,
        "decided_before": done_count,
        "saved_at": board["saved_at"],
        "approved": approved,
        # What the page sends back to approve, so it approves what it drew.
        "fingerprint": current,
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
                                                   "confirmed", "not_landing", "blocking", "new")},
        "by_default": state["counts"]["by_default"],
        "floors": {j: f["floor"] for j, f in state["floors"]["by_type"].items()},
        "approved": problem is None,
        "not_approved_because": problem,
    }
