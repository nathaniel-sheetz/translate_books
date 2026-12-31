"""Apply an approved findings board through the judge-apply path.

Mirrors :mod:`src.quotations.apply` (itself a mirror of ``scripts/run_judges.py``
``_cmd_apply``), per chunk: snapshot the chunk (``.chunk_edits/``) ->
:func:`~src.corrections_apply.apply_to_chunk` -> save ->
:func:`~src.corrections_apply.archive_applied_records` -> stale-mark the chunk's
evaluation; then per chapter recombine and realign (which re-anchors annotations).

- **Only an approved board whose fingerprint still holds.** The dry run
  (:func:`apply` without ``yes``) reads the choices in force and writes nothing.
- **A card lands whole or not at all**: an edit that would not land on the
  current text, or would repeat a word beside another edit, is reported and
  skipped, never forced. A chunk someone edited after the plan was made is left
  as they saved it, and its cards are skipped.
- **Linked cards are written as one edit** when the words they change are apart
  (:func:`src.book_review.findings_board.combine`); each card keeps its own ledger
  row and mark.
- **Resumable.** An edit already in the text (its new words present, its old
  ones gone) is recorded as applied without being written again, and a chapter
  whose alignment is older than its chunks gets its recombine/realign tail on
  the next ``yes`` run, approved board or not (the tail changes no text). Not a
  combined edit, though: after a kill between its save and its ledger rows, its
  cards come back as edits that would not land, to clear by hand (see TODOS.md).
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
         edit: dict | None = None, recovered: bool = False,
         floors: dict | None = None) -> dict[str, Any]:
    row = {
        "ts": ts, "key": card["key"], "action": action, "picked": picked,
        "state": choice["state"], "wording": choice.get("wording"),
        "judge": card["judge"], "source": card["source"], "status": card["status"],
        "chunk_id": card["chunk_id"], "chapter_id": card["chapter_id"],
        "vote": {k: (card.get("vote") or {}).get(k) for k in ("verdict", "confidence")},
        "default": fboard.default_choice(card, floors)["state"],
        "floor": fvote.floor_for(card["judge"], floors),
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


def _pending_tails(project_dir: Path) -> list[str]:
    """Chapters with applied cards whose alignment is older than their chunks."""
    from src.quotations.apply import alignment_is_stale

    chapters = {r.get("chapter_id") for r in fvote.latest_decisions(project_dir).values()
                if r.get("action") == "applied"}
    return [c for c in sorted(c for c in chapters if c) if alignment_is_stale(project_dir, c)]


def _finish_tails(project_dir: Path, chapters: list[str]) -> None:
    from src.corrections_apply import realign_chapter, recombine_chapter

    with contextlib.redirect_stdout(sys.stderr):
        for i, chapter_id in enumerate(chapters, start=1):
            print(f"[findings-apply] realigning {chapter_id} ({i}/{len(chapters)})", file=sys.stderr)
            recombine_chapter(project_dir, chapter_id)
            realign_chapter(project_dir, chapter_id)


def apply(project_dir: Path, *, yes: bool = False, no_realign: bool = False) -> dict[str, Any]:
    """The dry run (default) or the apply of an approved board."""
    from src.corrections_apply import archive_applied_records
    from src.quotations.apply import _write_chunk_snapshot
    from src.utils.file_io import load_chunk, save_chunk

    project_dir = Path(project_dir)
    doc = fvote.load_votes(project_dir)
    if doc is None:
        return {"status": "error", "error": "no votes.json; run `vote --yes` first"}
    if yes:
        choices, error = fboard.approved_choices(project_dir)
        if error:
            pending = [] if no_realign else _pending_tails(project_dir)
            _finish_tails(project_dir, pending)
            return {"status": "error", "error": error,
                    **({"chapters_realigned": pending} if pending else {})}
    else:
        saved = fboard.load(project_dir)
        choices = fboard.effective_choices(fboard._open_cards(project_dir, doc),
                                           saved["choices"], saved["floors"])
    board = fboard.load(project_dir)
    floors = board["floors"]
    cards = {c["key"]: c for c in fboard._open_cards(project_dir, doc)}
    picked_keys = set(fboard.live_picks(list(cards.values()), board["choices"], floors))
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
        if fboard.already_in(texts.text(card["chunk_id"]), edit):
            recovered.append(key)
            continue
        record = fboard.record_for(texts, card, edit)
        if record is None:
            skipped.append({"key": key, "reason": "its text is no longer in the chunk exactly once"})
            continue
        to_apply.setdefault(card["chunk_id"], []).append((key, record))

    # Dry pass on copies: a card whose edit would not land is skipped, not forced.
    bad: dict[str, str | None] = {}
    written: list[tuple[str, dict]] = []
    for chunk_id, items in to_apply.items():
        _updated, landed, refused = fboard.land(texts.chunk(chunk_id), items)
        written += landed
        bad.update(refused)
    for key, words in sorted(bad.items()):
        skipped.append({"key": key, "reason": f"it would repeat «{words}» beside another edit" if words
                        else "the edit would not land on the current text"})

    # Combined cards share one record, so each shows the one edit that is written.
    sharing: dict[int, list[str]] = {}
    for key, record in written:
        sharing.setdefault(id(record), []).append(key)
    plan = {
        "apply": [{"key": k, "chunk_id": cards[k]["chunk_id"], "old": r["original_es"],
                   "new": r["corrected_es"], "picked": k in picked_keys,
                   **({"combined_with": [o for o in sharing[id(r)] if o != k]} if len(sharing[id(r)]) > 1 else {})}
                  for k, r in written],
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
        rows.append(_row(card, choice, "dismissed", picked, ts, floors=floors))
        marks += int(_mark(project_dir, card, choice, "dismissed", picked))
        decided.append(key)
    for key in recovered:
        card, choice = cards[key], choices[key]
        picked = key in picked_keys
        rows.append(_row(card, choice, "applied", picked, ts, fboard.chosen_edit(card, choice), recovered=True,
                         floors=floors))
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
        chapter_id = items[0][1]["chapter_id"]
        chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
        updated, landed, refused = fboard.land(texts.chunk(chunk_id), items)
        # Combined cards share one record: one edit was made, so one is archived.
        records = [{k: v for k, v in r.items() if k != "card"}
                   for r in {id(r): r for _k, r in landed}.values()]
        _write_chunk_snapshot(project_dir, chapter_id, chunk_id, chunk_path, stamp)
        # Read again right before the save: an edit made in the reader since the
        # plan must survive.
        now = load_chunk(chunk_path)
        if (now.translated_text or "") != texts.text(chunk_id):
            skipped += [{"key": k, "reason": "its chunk was edited while the board was being applied"}
                        for k, _r in items]
            continue
        updated = now.model_copy(update={"translated_text": updated.translated_text})
        save_chunk(updated, chunk_path)
        texts.chunks[chunk_id] = updated
        archive_applied_records(project_dir, records, applied_at=ts)
        archived += len(records)
        mark_evaluation_stale(project_dir, chunk_id, "translated_text edited by book-review findings apply")
        if chapter_id not in affected:
            affected.append(chapter_id)
        for key, _record in landed:
            card, choice = cards[key], choices[key]
            picked = key in picked_keys
            rows.append(_row(card, choice, "applied", picked, ts, fboard.chosen_edit(card, choice),
                             floors=floors))
            marks += int(_mark(project_dir, card, choice, "applied", picked))
            decided.append(key)
        skipped += [{"key": key, "reason": "the edit did not land"} for key in refused]
        # The ledger as we go, so a kill leaves the record of what landed.
        _append_decisions(project_dir, rows)
        rows = []
        print(f"[findings-apply] {chunk_id}: {len(landed)} edit(s) written", file=sys.stderr)

    # Before the slow tail: every decision is in the ledger, so the picks are spent.
    fboard.clear_after_apply(project_dir, decided)
    tails = list(dict.fromkeys(affected + _pending_tails(project_dir)))
    if not no_realign:
        _finish_tails(project_dir, tails)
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
        "chapters_realigned": [] if no_realign else tails,
        "chapters_pending_realign": tails if no_realign else [],
    }
