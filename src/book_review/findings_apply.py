"""Apply an approved findings board through the judge-apply path.

Mirrors :mod:`src.quotations.apply` (itself a mirror of ``scripts/run_judges.py``
``_cmd_apply``), per chunk: snapshot the chunk (``.chunk_edits/``) ->
:func:`~src.corrections_apply.apply_to_chunk` -> save ->
:func:`~src.corrections_apply.archive_applied_records` -> stale-mark the chunk's
evaluation; then per chapter recombine and realign (which re-anchors annotations).

- **Only an approved board whose fingerprint still holds.** The dry run
  (:func:`apply` without ``yes``) reads the choices in force and writes nothing.
- **A card lands whole or not at all**: an edit that would not land on the
  current text is reported and skipped, never forced.
- **Resumable.** An edit already in the text (its new words present, its old
  ones gone) is recorded as applied without being written again, and a chapter
  whose alignment is older than its chunks gets its recombine/realign tail on
  the next run.
- **The reader's ``corrections.jsonl`` queue is never touched.**

Marks on ``_feedback.jsonl``, for findings that have a slot to mark (kept judge
findings and coded findings): a card the user **picked** gets a human label
(``resolved`` via ``book_review_board``, or ``false_positive``); a card approved
on the model's **default** gets a machine mark (``applied`` or
``review_dismissed``), which hides it but is never read as a precision label.
Abstain writes nothing; the card stays on the board.

Every decision goes to ``.harness/book_review/findings_decisions.jsonl`` too,
since a retracted or filtered finding has no slot a mark could join.
"""

from __future__ import annotations

import contextlib
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from src.book_review import findings_board as fboard
from src.book_review import vote as fvote


def _append_decisions(project_dir: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    path = fvote.decisions_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _row(card: dict, choice: dict, action: str, picked: bool, ts: str,
         edit: dict | None = None, recovered: bool = False) -> dict[str, Any]:
    row = {
        "ts": ts, "key": card["key"], "action": action, "picked": picked,
        "state": choice["state"], "wording": choice.get("wording"),
        "judge": card["judge"], "source": card["source"], "status": card["status"],
        "chunk_id": card["chunk_id"], "chapter_id": card["chapter_id"],
        "vote": {k: (card.get("vote") or {}).get(k) for k in ("verdict", "confidence")},
        "default": fboard.default_choice(card)["state"],
    }
    if edit:
        row["edit"] = {"old": edit["old"], "new": edit["new"]}
    if recovered:
        row["recovered"] = True
    return row


def _markable(card: dict) -> bool:
    return (isinstance(card.get("issue_index"), int) and bool(card.get("issue_key"))
            and (card["source"] == "coded" or card["status"] == "kept"))


def _mark(project_dir: Path, card: dict, choice: dict, action: str, picked: bool) -> bool:
    from web_ui.evaluations import append_feedback

    if not _markable(card):
        return False
    note = "book-review board: " + ("picked" if picked else "model default approved")
    if action == "applied":
        if picked:
            used = {"judge": "verbatim", "harness": "edited"}.get(choice.get("wording") or "", "manual")
            if not card.get("suggestion"):
                used = "manual"
            append_feedback(project_dir, card["chunk_id"], card["judge"], card["issue_index"],
                            "resolved", message=card.get("message"), note=note,
                            key=card["issue_key"], via="book_review_board", suggestion_used=used)
        else:
            append_feedback(project_dir, card["chunk_id"], card["judge"], card["issue_index"],
                            "applied", message=card.get("message"), note=note, key=card["issue_key"])
    else:
        append_feedback(project_dir, card["chunk_id"], card["judge"], card["issue_index"],
                        "false_positive" if picked else "review_dismissed",
                        message=card.get("message"), note=note, key=card["issue_key"])
    return True


def _already_in(text: str, edit: dict) -> bool:
    """The edit is made: the new words are in the chunk and the old ones only inside them."""
    old, new = edit["old"], edit["new"]
    if not new or new not in text:
        return False
    if old in new:
        return text.count(old) == text.count(new) * new.count(old)
    return old not in text


def apply(project_dir: Path, *, yes: bool = False, no_realign: bool = False) -> dict[str, Any]:
    """The dry run (default) or the apply of an approved board."""
    from src.corrections_apply import (
        apply_to_chunk,
        archive_applied_records,
        realign_chapter,
        recombine_chapter,
    )
    from src.quotations.apply import _write_chunk_snapshot, alignment_is_stale
    from src.utils.file_io import save_chunk

    project_dir = Path(project_dir)
    doc = fvote.load_votes(project_dir)
    if doc is None:
        return {"status": "error", "error": "no votes.json; run `vote --yes` first"}
    if yes:
        choices, error = fboard.approved_choices(project_dir)
        if error:
            return {"status": "error", "error": error}
    else:
        choices = fboard.effective_choices(fboard._open_cards(project_dir, doc),
                                           fboard.load(project_dir)["choices"])
    picked_keys = set(fboard.load(project_dir)["choices"])
    cards = {c["key"]: c for c in fboard._open_cards(project_dir, doc)}
    texts = fboard.Texts(project_dir)

    to_apply: dict[str, list[tuple[str, dict]]] = {}
    recovered: list[str] = []
    dismiss: list[str] = []
    skipped: list[dict[str, str]] = []
    abstained = 0
    for key, card in cards.items():
        choice = choices[key]
        if choice["state"] == fvote.VERDICT_ABSTAIN:
            abstained += 1
            continue
        if choice["state"] == fvote.VERDICT_DISMISS:
            dismiss.append(key)
            continue
        edit = fboard.chosen_edit(card, choice)
        if not edit:
            skipped.append({"key": key, "reason": "no wording to apply"})
            continue
        if _already_in(texts.text(card["chunk_id"]), edit):
            recovered.append(key)
            continue
        record = fboard.record_for(texts, card, edit)
        if record is None:
            skipped.append({"key": key, "reason": "its text is no longer in the chunk exactly once"})
            continue
        to_apply.setdefault(card["chunk_id"], []).append((key, record))

    # Dry pass on copies: a card whose edit would not land is skipped, not forced.
    bad: set[str] = set()
    for chunk_id, items in to_apply.items():
        chunk = texts.chunk(chunk_id)
        _u, _n, landed = apply_to_chunk(chunk.model_copy(deep=True),
                                        [{k: v for k, v in r.items() if k != "card"} for _k, r in items])
        bad.update(items[i][0] for i in range(len(items)) if i not in landed)
    for key in sorted(bad):
        skipped.append({"key": key, "reason": "the edit would not land on the current text"})

    plan = {
        "apply": [{"key": k, "chunk_id": cards[k]["chunk_id"], "old": r["original_es"],
                   "new": r["corrected_es"], "picked": k in picked_keys}
                  for items in to_apply.values() for k, r in items if k not in bad],
        "dismiss": len(dismiss),
        "abstain": abstained,
        "already_in_text": recovered,
        "skipped": skipped,
    }
    if not yes:
        return {"status": "dry_run", **plan,
                "instructions": "Nothing written. The user approves on the page; then "
                                "`findings-apply --yes`."}

    ts = datetime.now().isoformat(timespec="seconds")
    stamp = time.strftime("%Y%m%dT%H%M%S")
    rows: list[dict] = []
    marks = 0
    decided: list[str] = []
    from web_ui.evaluations import mark_evaluation_stale

    for key in dismiss:
        card, choice = cards[key], choices[key]
        picked = key in picked_keys
        rows.append(_row(card, choice, "dismissed", picked, ts))
        marks += int(_mark(project_dir, card, choice, "dismissed", picked))
        decided.append(key)
    for key in recovered:
        card, choice = cards[key], choices[key]
        picked = key in picked_keys
        rows.append(_row(card, choice, "applied", picked, ts, fboard.chosen_edit(card, choice), recovered=True))
        marks += int(_mark(project_dir, card, choice, "applied", picked))
        decided.append(key)
    _append_decisions(project_dir, rows)
    rows = []

    affected: list[str] = []
    archived = 0
    for chunk_id in sorted(to_apply):
        items = [(k, r) for k, r in to_apply[chunk_id] if k not in bad]
        if not items:
            continue
        chunk = texts.chunk(chunk_id)
        chapter_id = items[0][1]["chapter_id"]
        chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
        records = [{k: v for k, v in r.items() if k != "card"} for _k, r in items]
        updated, _count, landed = apply_to_chunk(chunk, records)
        _write_chunk_snapshot(project_dir, chapter_id, chunk_id, chunk_path, stamp)
        save_chunk(updated, chunk_path)
        texts.chunks[chunk_id] = updated
        archive_applied_records(project_dir, [records[i] for i in landed], applied_at=ts)
        archived += len(landed)
        mark_evaluation_stale(project_dir, chunk_id, "translated_text edited by book-review findings apply")
        if chapter_id not in affected:
            affected.append(chapter_id)
        for i in landed:
            key = items[i][0]
            card, choice = cards[key], choices[key]
            picked = key in picked_keys
            rows.append(_row(card, choice, "applied", picked, ts, fboard.chosen_edit(card, choice)))
            marks += int(_mark(project_dir, card, choice, "applied", picked))
            decided.append(key)
        for i in range(len(items)):
            if i not in landed:
                skipped.append({"key": items[i][0], "reason": "the edit did not land"})
        # The ledger as we go, so a kill leaves the record of what landed.
        _append_decisions(project_dir, rows)
        rows = []
        print(f"[findings-apply] {chunk_id}: {len(landed)} edit(s) written", file=sys.stderr)

    applied_chapters = {r.get("chapter_id") for r in fvote.latest_decisions(project_dir).values()
                        if r.get("action") == "applied"}
    tails = list(dict.fromkeys(affected + [c for c in sorted(applied_chapters)
                                           if c and alignment_is_stale(project_dir, c)]))
    realigned: list[str] = []
    if not no_realign:
        with contextlib.redirect_stdout(sys.stderr):
            for i, chapter_id in enumerate(tails, start=1):
                print(f"[findings-apply] realigning {chapter_id} ({i}/{len(tails)})", file=sys.stderr)
                recombine_chapter(project_dir, chapter_id)
                realign_chapter(project_dir, chapter_id)
                realigned.append(chapter_id)

    fboard.clear_after_apply(project_dir, decided)
    applied_n = sum(1 for k in decided if k not in dismiss)
    return {
        "status": "ok" if not skipped else "partial",
        "applied": applied_n,
        "dismissed": len(dismiss),
        "abstained_left_on_board": abstained,
        "edits_archived": archived,
        "marks_written": marks,
        "skipped": skipped,
        "chapters_edited": affected,
        "chapters_realigned": realigned,
        "chapters_pending_realign": tails if no_realign else [],
    }
