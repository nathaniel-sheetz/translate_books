"""The findings vote, its board and its apply.

What matters:
- every open finding reaches the board (kept, retracted, filtered), and nothing a
  person already marked or that the text has moved past;
- a vote cannot put an edit on the board that would not land, and a vote to
  apply with no wording that lands starts on abstain;
- the board tells the vote's default apart from the user's pick, even a pick
  equal to the default, and an approval covers exactly what was shown;
- the apply writes only an approved board, never twice, and marks a picked
  card with a human label but a default one with a machine mark.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.book_review import findings_board as fboard
from src.book_review import vote as fvote
from src.book_review.findings_apply import apply as apply_findings
from tests.test_book_review.conftest import Book, issue

ES_1 = "El perro corrió por el campo. La niña lo miraba desde la ventana con los ojos tristes."
ES_2 = "Dijo que vendria mañana. El sol se puso detrás de las colinas."


@pytest.fixture
def book(tmp_path):
    b = Book(tmp_path, "votebook")
    b.glossary([]).style("Usa español de México.")
    b.chunk("chapter_01_chunk_000", "The dog ran across the field. The girl watched sadly.", ES_1)
    b.chunk("chapter_02_chunk_000", "He said he would come tomorrow. The sun set.", ES_2)
    kept = issue("calque", "«con los ojos tristes» is stiff", "con los ojos tristes",
                 "con tristeza", category="NATURALNESS", finding_key="k-kept")
    marked = issue("accent", "missing accent", "vendria", "vendría", finding_key="k-marked")
    gone = issue("typo", "not in the text any more", "texto que ya no existe", "otro",
                 finding_key="k-gone")
    b.judge("chapter_01_chunk_000", "editorial", [kept, gone],
            retracted=[{"finding_key": "k-retr", "rule": "agreement", "excerpt": "La niña lo miraba",
                        "reason": "fine as is"}])
    b.judge("chapter_02_chunk_000", "editorial", [marked],
            filtered=[{"rule": "accent", "excerpt": "Dijo que vendria", "message": "accent on vendría",
                       "suggestion": "Dijo que vendría", "drop_reason": "below_confidence",
                       "confidence": "medium", "finding_key": "k-filt"}])
    b.mark("chapter_02_chunk_000", "editorial", marked, "false_positive")
    return b


def _keys(cards):
    return {c["key"] for c in cards}


def test_collect_takes_every_open_finding_and_skips_marked_and_moved(book):
    cards, skipped = fvote.collect(book.dir)
    assert _keys(cards) == {"editorial:k-kept@chapter_01_chunk_000", "editorial:k-retr@chapter_01_chunk_000", "editorial:k-filt@chapter_02_chunk_000"}
    assert skipped["marked"] == 1
    assert skipped["text_changed"] == 1
    by = {c["key"]: c for c in cards}
    assert by["editorial:k-kept@chapter_01_chunk_000"]["splice"] == "ok"
    assert by["editorial:k-retr@chapter_01_chunk_000"]["status"] == "retracted"
    assert by["editorial:k-retr@chapter_01_chunk_000"]["why"] == "fine as is"
    assert by["editorial:k-retr@chapter_01_chunk_000"]["splice"] == "no_suggestion"
    assert by["editorial:k-filt@chapter_02_chunk_000"]["why"].startswith("below_confidence")


def _prepare(book):
    out = fvote.prepare(book.dir, cli="claude")
    assert out["status"] == "ok", out
    return json.loads((fvote.vote_dir(book.dir) / "manifest.json").read_text(encoding="utf-8"))


def _draft(manifest, payloads: dict[str, dict]):
    for job in manifest["jobs"]:
        if job["id"] in payloads:
            Path(job["draft_path"]).write_text(json.dumps(payloads[job["id"]]), encoding="utf-8")


def _n(manifest, key):
    for job in manifest["jobs"]:
        if key in job["cards"]:
            return job["id"], job["cards"].index(key) + 1
    raise KeyError(key)


def _vote_all(book, votes: dict[str, dict], new_findings=None):
    manifest = _prepare(book)
    payloads: dict[str, dict] = {}
    for key, vote in votes.items():
        job, n = _n(manifest, key)
        payloads.setdefault(job, {"votes": [], "new_findings": []})["votes"].append({"n": n, **vote})
    if new_findings:
        job = manifest["jobs"][0]["id"]
        payloads.setdefault(job, {"votes": [], "new_findings": []})["new_findings"] = new_findings
    _draft(manifest, payloads)
    return fvote.commit(book.dir)


def test_prepare_keeps_a_draft_whose_job_is_unchanged(book):
    manifest = _prepare(book)
    job = manifest["jobs"][0]
    Path(job["draft_path"]).write_text('{"votes": []}', encoding="utf-8")
    again = fvote.prepare(book.dir, cli="claude")
    assert again["resumed_drafts"] == 1
    assert Path(job["draft_path"]).exists()


def test_commit_validates_wordings_and_holds_unlandable_applies(book):
    out = _vote_all(book, {
        "editorial:k-kept@chapter_01_chunk_000": {"verdict": "apply", "confidence": 0.95, "wording": "judge", "reason": "r"},
        # No suggestion of its own, and an own wording that is not in the text.
        "editorial:k-retr@chapter_01_chunk_000": {"verdict": "apply", "confidence": 0.9, "wording": "own",
                             "old": "no está en el texto", "new": "x", "reason": "r"},
        # Its own, smaller wording sits beside the judge's.
        "editorial:k-filt@chapter_02_chunk_000": {"verdict": "apply", "confidence": 0.85, "wording": "own",
                             "old": "vendria mañana", "new": "vendría mañana", "reason": "r"},
    }, new_findings=[
        {"chunk_id": "chapter_01_chunk_000", "old": "El perro corrió", "new": "El perro corría",
         "message": "tense", "category": "fidelity", "confidence": 0.9},
        {"old": "nowhere to be found", "new": "x", "message": "bad", "confidence": 0.9},
    ])
    assert out["status"] in ("ok", "partial")
    doc = fvote.load_votes(book.dir)
    by = {c["key"]: c for c in doc["cards"]}
    assert by["editorial:k-kept@chapter_01_chunk_000"]["vote"]["wording"] == "judge"
    retr = by["editorial:k-retr@chapter_01_chunk_000"]["vote"]
    assert retr["verdict"] == "abstain" and "own" not in retr
    assert any("hand edit" in n for n in retr["notes"])
    assert by["editorial:k-filt@chapter_02_chunk_000"]["vote"]["own"] == {"old": "vendria mañana", "new": "vendría mañana"}
    assert by["editorial:k-filt@chapter_02_chunk_000"]["vote"]["wording"] == "harness"
    new = [c for c in doc["cards"] if c["source"] == "harness"]
    assert len(new) == 1 and new[0]["vote"]["own"]["old"] == "El perro corrió"
    assert out["rejected_new_findings"] == 1


def test_missing_votes_start_on_abstain(book):
    manifest = _prepare(book)
    # A wave that left nothing readable writes no board at all.
    out = fvote.commit(book.dir)
    assert out["status"] == "error" and fvote.load_votes(book.dir) is None
    _draft(manifest, {job["id"]: {"votes": []} for job in manifest["jobs"]})
    out = fvote.commit(book.dir)
    assert out["unvoted"] == 3
    assert all(c["vote"]["verdict"] == "abstain" for c in fvote.load_votes(book.dir)["cards"])


@pytest.mark.parametrize("verdict,conf,state", [
    ("apply", fvote.DEFAULT_FLOOR, "apply"),
    ("apply", fvote.DEFAULT_FLOOR - 0.01, "abstain"),
    ("dismiss", fvote.DEFAULT_FLOOR, "dismiss"),
    ("dismiss", 0.5, "abstain"),
    ("abstain", 0.99, "abstain"),
])
def test_default_state_follows_the_floors(verdict, conf, state):
    assert fvote.default_state({"verdict": verdict, "confidence": conf}) == state


def test_floor_for_prefers_the_book_then_the_repo(monkeypatch):
    monkeypatch.setattr(fvote, "FLOORS", {"address": 0.8})
    assert fvote.floor_for("editorial") == fvote.DEFAULT_FLOOR
    assert fvote.floor_for("address") == 0.8
    assert fvote.floor_for("address", {"address": 0.7}) == 0.7
    assert fvote.default_state({"verdict": "apply", "confidence": 0.75}, 0.8) == "abstain"
    assert fvote.default_state({"verdict": "dismiss", "confidence": 0.75}, 0.7) == "dismiss"


def test_rank_runs_from_confident_apply_to_confident_dismiss():
    order = [fvote.rank(v) for v in (
        {"verdict": "apply", "confidence": 0.99}, {"verdict": "apply", "confidence": 0.6},
        {"verdict": "abstain", "confidence": 0.3}, {"verdict": "dismiss", "confidence": 0.6},
        {"verdict": "dismiss", "confidence": 0.99},
    )]
    assert order == sorted(order, reverse=True)


@pytest.fixture
def voted(book):
    _vote_all(book, {
        "editorial:k-kept@chapter_01_chunk_000": {"verdict": "apply", "confidence": 0.95, "wording": "judge", "reason": "r"},
        "editorial:k-retr@chapter_01_chunk_000": {"verdict": "dismiss", "confidence": 0.9, "reason": "r"},
        "editorial:k-filt@chapter_02_chunk_000": {"verdict": "apply", "confidence": 0.6, "wording": "judge", "reason": "r"},
    })
    return book


def _card(state, key):
    return next(c for c in state["cards"] if c["key"] == key)


def test_board_tells_default_from_pick_and_confirmation(voted):
    state = fboard.build(voted.dir)
    kept = _card(state, "editorial:k-kept@chapter_01_chunk_000")
    assert kept["choice"]["state"] == "apply" and not kept["saved"]
    assert [c["default"]["state"] for c in state["cards"]] == ["apply", "abstain", "dismiss"]

    fboard.save(voted.dir, {"editorial:k-kept@chapter_01_chunk_000": {"state": "apply"}})
    kept = _card(fboard.build(voted.dir), "editorial:k-kept@chapter_01_chunk_000")
    assert kept["saved"] and kept["confirmed"]

    # No wording lands for a retracted finding with no own wording.
    out = fboard.save(voted.dir, {"editorial:k-retr@chapter_01_chunk_000": {"state": "apply"}})
    assert out["status"] == "error"

    fboard.save(voted.dir, {"editorial:k-retr@chapter_01_chunk_000": {"state": "abstain"}})
    retr = _card(fboard.build(voted.dir), "editorial:k-retr@chapter_01_chunk_000")
    assert retr["saved"] and not retr["confirmed"]
    fboard.reset(voted.dir, ["editorial:k-retr@chapter_01_chunk_000"])
    assert not _card(fboard.build(voted.dir), "editorial:k-retr@chapter_01_chunk_000")["saved"]


def test_picking_the_other_wording_is_not_a_confirmation(book):
    _vote_all(book, {
        "editorial:k-kept@chapter_01_chunk_000": {"verdict": "apply", "confidence": 0.95, "wording": "own",
                             "old": "con los ojos tristes", "new": "con mirada triste", "reason": "r"},
    })
    kept = _card(fboard.build(book.dir), "editorial:k-kept@chapter_01_chunk_000")
    assert [w["id"] for w in kept["wordings"]] == ["judge", "harness"]
    assert kept["default"] == {"state": "apply", "wording": "harness"}

    fboard.save(book.dir, {"editorial:k-kept@chapter_01_chunk_000": {"state": "apply", "wording": "judge"}})
    kept = _card(fboard.build(book.dir), "editorial:k-kept@chapter_01_chunk_000")
    assert kept["saved"] and not kept["confirmed"]

    fboard.save(book.dir, {"editorial:k-kept@chapter_01_chunk_000": {"state": "apply", "wording": "harness"}})
    assert _card(fboard.build(book.dir), "editorial:k-kept@chapter_01_chunk_000")["confirmed"]


def _linked(book, retr_old, retr_new):
    """k-kept («con los ojos tristes» -> «con tristeza») and k-retr on shared text, both suggested apply."""
    _vote_all(book, {
        "editorial:k-kept@chapter_01_chunk_000": {"verdict": "apply", "confidence": 0.95, "wording": "judge", "reason": "r"},
        "editorial:k-retr@chapter_01_chunk_000": {"verdict": "apply", "confidence": 0.9, "wording": "own",
                             "old": retr_old, "new": retr_new, "reason": "r"},
        "editorial:k-filt@chapter_02_chunk_000": {"verdict": "dismiss", "confidence": 0.9, "reason": "r"},
    })
    return "editorial:k-kept@chapter_01_chunk_000", "editorial:k-retr@chapter_01_chunk_000"


def _three_linked(book):
    """k-kept and a finding of the vote's own change the same word; k-retr combines with either.
    All three are suggested apply."""
    text = "lo miraba desde la ventana con los ojos"
    _vote_all(book, {
        "editorial:k-kept@chapter_01_chunk_000": {"verdict": "apply", "confidence": 0.95, "wording": "judge", "reason": "r"},
        "editorial:k-retr@chapter_01_chunk_000": {"verdict": "apply", "confidence": 0.9, "wording": "own", "old": text,
                                                  "new": text.replace("lo miraba", "la observaba"), "reason": "r"},
        "editorial:k-filt@chapter_02_chunk_000": {"verdict": "dismiss", "confidence": 0.9, "reason": "r"},
    }, new_findings=[{"chunk_id": "chapter_01_chunk_000", "old": "ojos tristes", "new": "ojos llorosos",
                      "message": "m", "category": "fidelity", "confidence": 0.9}])
    new = next(c["key"] for c in fvote.load_votes(book.dir)["cards"] if c["source"] == "harness")
    return "editorial:k-kept@chapter_01_chunk_000", "editorial:k-retr@chapter_01_chunk_000", new


def test_of_three_linked_cards_the_conflicting_one_is_left_out_and_the_rest_combine(book):
    kept, retr, new = _three_linked(book)
    state = fboard.build(book.dir)
    group = state["groups"][0]
    assert set(group["keys"]) == {kept, retr, new} and [set(p) for p in group["conflicts"]] == [{kept, new}]
    assert group["after"].endswith("La niña la observaba desde la ventana con tristeza.")
    assert _card(state, retr)["blocks"] == "combine"
    assert _card(state, kept)["blocks"] == _card(state, new)["blocks"] == "conflict"
    assert [_card(state, k)["lands"] for k in (kept, retr, new)] == [True, True, False]


def test_the_dry_run_shows_the_combined_edit(book):
    kept, retr = _linked(book, "lo miraba desde la ventana con los ojos", "la observaba desde la ventana con los ojos")
    rows = {row["key"]: row for row in apply_findings(book.dir)["apply"]}
    assert rows[kept]["combined_with"] == [retr] and rows[retr]["combined_with"] == [kept]
    for row in rows.values():
        assert row["old"] == "lo miraba desde la ventana con los ojos tristes"
        assert row["new"] == "la observaba desde la ventana con tristeza"

    fboard.save(book.dir, {retr: {"state": "dismiss"}})
    alone, = apply_findings(book.dir)["apply"]
    assert alone["new"] == "con tristeza" and "combined_with" not in alone


def test_an_apply_moves_a_card_that_changes_the_same_words_to_abstain(book):
    kept, retr = _linked(book, "lo miraba desde la ventana con los ojos", "lo miraba desde la ventana con sus ojos")
    state = fboard.build(book.dir)
    assert _card(state, kept)["overlaps_with"] == [retr]
    assert state["groups"][0]["keys"] == [retr, kept] and state["groups"][0]["conflicts"] == [[retr, kept]]
    # Both start on apply; approving that is refused.
    assert {_card(state, k)["blocks"] for k in (kept, retr)} == {"conflict"} and state["counts"]["blocking"] == 2
    assert "same words" in fboard.approve(book.dir)["problems"][0]
    both = fboard.save(book.dir, {k: {"state": "apply"} for k in (kept, retr)})
    assert both["status"] == "error" and fboard.load(book.dir)["choices"] == {}

    assert fboard.save(book.dir, {retr: {"state": "apply"}})["moved"] == [kept]
    state = fboard.build(book.dir)
    assert _card(state, kept)["choice"]["state"] == "abstain" and _card(state, kept)["moved_by"] == retr
    assert _card(state, retr)["moved_by"] is None and state["counts"]["blocking"] == 0
    assert state["groups"][0]["after"].endswith("con sus ojos tristes.")
    assert fboard.approve(book.dir)["status"] == "ok"


def test_edits_of_the_same_text_that_change_other_words_are_made_as_one(book):
    kept, retr = _linked(book, "lo miraba desde la ventana con los ojos", "la observaba desde la ventana con los ojos")
    group = fboard.build(book.dir)["groups"][0]
    assert group["conflicts"] == [] and group["after"].endswith("La niña la observaba desde la ventana con tristeza.")

    # Nobody has looked at the combination, so it is not approved on the vote's word.
    assert "combined" in fboard.approve(book.dir)["problems"][0]
    assert fboard.save(book.dir, {retr: {"state": "apply"}})["moved"] == []
    state = fboard.build(book.dir)
    assert _card(state, retr)["blocks"] is None and _card(state, kept)["blocks"] == "combine"
    fboard.save(book.dir, {kept: {"state": "apply"}})
    assert fboard.build(book.dir)["counts"]["blocking"] == 0
    assert fboard.approve(book.dir)["status"] == "ok"

    out = apply_findings(book.dir, yes=True, no_realign=True)
    assert out["status"] == "ok" and out["applied"] == 2 and out["edits_archived"] == 1
    text = json.loads((book.dir / "chunks" / "chapter_01_chunk_000.json").read_text(encoding="utf-8"))["translated_text"]
    assert text == "El perro corrió por el campo. La niña la observaba desde la ventana con tristeza."
    done = fvote.latest_decisions(book.dir)
    assert done[kept]["action"] == done[retr]["action"] == "applied"


@pytest.mark.parametrize("a, b, clash", [
    (("uno dos tres", "uno DOS tres"), ("tres cuatro", "tres CUATRO"), False),
    (("uno dos tres", "uno DOS tres"), ("dos tres", "2 tres"), True),
    (("uno dos tres", "uno DOS tres"), ("dos tres", "DOS tres"), False),     # the same change twice
    (("uno dos", "uno, dos"), ("uno dos tres", "uno; dos tres"), True),      # two insertions at one place
    (("uno dos", "uno y dos"), ("dos tres", "tres"), True),                  # one ends where the other begins
    (("uno dos", "UNO dos"), ("tres cuatro", "3 cuatro"), False),            # no shared text
])
def test_edits_conflict_only_where_the_words_they_change_meet(a, b, clash):
    text = "uno dos tres cuatro"

    def record(edit):
        at = text.index(edit[0])
        return {"original_es": edit[0], "corrected_es": edit[1], "chunk_offset_start": at,
                "chunk_offset_end": at + len(edit[0]), "rule": None, "message": None}

    assert fboard.conflict(record(a), record(b)) is clash is fboard.conflict(record(b), record(a))


def test_an_edit_to_the_text_voids_the_approval(voted):
    assert fboard.approve(voted.dir)["status"] == "ok"
    assert fboard.approved_choices(voted.dir)[1] is None
    path = voted.dir / "chunks" / "chapter_02_chunk_000.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["translated_text"] = doc["translated_text"].replace("colinas", "lomas")
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    assert "changed" in fboard.approved_choices(voted.dir)[1]


def test_a_type_floor_moves_only_that_types_cards_on_their_default(voted):
    # k-filt: apply at 0.6, under the 0.65 default, so it starts on abstain.
    assert _card(fboard.build(voted.dir), "editorial:k-filt@chapter_02_chunk_000")["default"]["state"] == "abstain"
    fboard.save(voted.dir, {"editorial:k-retr@chapter_01_chunk_000": {"state": "abstain"}})  # a pick stays put
    assert fboard.approve(voted.dir)["status"] == "ok"

    out = fboard.set_floors(voted.dir, {"editorial": 0.6})
    assert out == {"status": "ok", "floors": {"editorial": 0.6}}
    state = fboard.build(voted.dir)
    assert _card(state, "editorial:k-filt@chapter_02_chunk_000")["choice"]["state"] == "apply"
    assert _card(state, "editorial:k-retr@chapter_01_chunk_000")["choice"]["state"] == "abstain"
    assert state["floors"]["by_type"]["editorial"] == {"floor": 0.6, "repo": fvote.DEFAULT_FLOOR,
                                                       "book": True}
    assert state["counts"]["by_judge_default"]["editorial"] == {"apply": 2, "abstain": 0, "dismiss": 1}
    # The defaults moved, so the approval went with them.
    assert state["approved"] is None
    assert "not approved" in fboard.approved_choices(voted.dir)[1]

    # Raising it past the kept finding's 0.95 sends that one to abstain too.
    fboard.set_floors(voted.dir, {"editorial": 1.0})
    assert _card(fboard.build(voted.dir), "editorial:k-kept@chapter_01_chunk_000")["default"]["state"] == "abstain"

    # Back to the repo's: by name or with null; both leave no override.
    assert fboard.set_floors(voted.dir, {"editorial": fvote.DEFAULT_FLOOR})["floors"] == {}
    fboard.set_floors(voted.dir, {"editorial": 0.9})
    assert fboard.set_floors(voted.dir, {"editorial": None})["floors"] == {}
    rows = [json.loads(line) for line in
            fboard.history_path(voted.dir).read_text(encoding="utf-8").splitlines()]
    assert [r["floors"]["after"] for r in rows if "floors" in r] == [
        {"editorial": 0.6}, {"editorial": 1.0}, {}, {"editorial": 0.9}, {}]


@pytest.mark.parametrize("value", [0.4, 1.2, "0.7", True])
def test_a_floor_out_of_range_is_refused(voted, value):
    assert fboard.set_floors(voted.dir, {"editorial": value})["status"] == "error"
    assert fboard.load(voted.dir)["floors"] == {}


def test_an_approval_voids_when_a_repo_floor_moves(voted, monkeypatch):
    assert fboard.approve(voted.dir)["status"] == "ok"
    monkeypatch.setattr(fvote, "FLOORS", {"editorial": 0.6})
    assert "changed" in fboard.approved_choices(voted.dir)[1]


def test_apply_uses_the_books_floors(voted):
    fboard.set_floors(voted.dir, {"editorial": 0.6})
    dry = apply_findings(voted.dir)
    assert sorted(a["key"] for a in dry["apply"]) == ["editorial:k-filt@chapter_02_chunk_000", "editorial:k-kept@chapter_01_chunk_000"]
    assert fboard.approve(voted.dir)["status"] == "ok"
    out = apply_findings(voted.dir, yes=True, no_realign=True)
    assert out["applied"] == 2
    rows = fvote.latest_decisions(voted.dir)
    assert rows["editorial:k-filt@chapter_02_chunk_000"]["default"] == "apply" and rows["editorial:k-filt@chapter_02_chunk_000"]["floor"] == 0.6


def _feedback(book):
    path = book.dir / "evaluations" / "_feedback.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_apply_writes_only_an_approved_board_once_with_the_right_marks(voted, capsys):
    assert apply_findings(voted.dir, yes=True)["status"] == "error"
    dry = apply_findings(voted.dir)
    assert dry["status"] == "dry_run"
    assert [a["key"] for a in dry["apply"]] == ["editorial:k-kept@chapter_01_chunk_000"]
    assert dry["dismiss"] == 1 and dry["abstain"] == 1

    fboard.save(voted.dir, {"editorial:k-retr@chapter_01_chunk_000": {"state": "dismiss"}})  # a confirmed pick
    assert fboard.approve(voted.dir)["status"] == "ok"
    before = len(_feedback(voted))
    capsys.readouterr()
    out = apply_findings(voted.dir, yes=True, no_realign=True)
    assert out["status"] == "ok", out
    assert capsys.readouterr().out == ""  # stdout carries only the CLI's JSON
    assert out["applied"] == 1 and out["dismissed"] == 1 and out["abstained_left_on_board"] == 1
    text = json.loads((voted.dir / "chunks" / "chapter_01_chunk_000.json").read_text(encoding="utf-8"))
    assert "La niña lo miraba desde la ventana con tristeza." in text["translated_text"]

    marks = _feedback(voted)[before:]
    # The kept finding, applied on the vote's default: a machine mark.
    assert [m["feedback_type"] for m in marks] == ["applied"]
    # The retracted one has no slot to mark; the ledger has it, as picked.
    rows = fvote.latest_decisions(voted.dir)
    assert rows["editorial:k-retr@chapter_01_chunk_000"]["action"] == "dismissed" and rows["editorial:k-retr@chapter_01_chunk_000"]["picked"]
    assert rows["editorial:k-kept@chapter_01_chunk_000"]["action"] == "applied" and not rows["editorial:k-kept@chapter_01_chunk_000"]["picked"]

    # Decided cards leave the board; the abstained one stays.
    left = fboard.build(voted.dir)
    assert _keys(left["cards"]) == {"editorial:k-filt@chapter_02_chunk_000"}
    # A re-vote does not ask about them again: one by its mark, one by the ledger.
    cards, skipped = fvote.collect(voted.dir)
    assert _keys(cards) == {"editorial:k-filt@chapter_02_chunk_000"}
    assert skipped["decided"] == 1


def test_a_picked_dismissal_of_a_kept_finding_is_a_human_label(voted):
    fboard.save(voted.dir, {"editorial:k-kept@chapter_01_chunk_000": {"state": "dismiss"}})
    fboard.approve(voted.dir)
    before = len(_feedback(voted))
    apply_findings(voted.dir, yes=True, no_realign=True)
    assert [m["feedback_type"] for m in _feedback(voted)[before:]] == ["false_positive"]


def test_defaults_pin_triage_and_vote_on_the_book():
    from src.harness import defaults

    resolved = defaults._merge(defaults.BUILTIN, {"review": {
        "triage_headless_cli": "cursor", "triage_worker_model": "cursor-grok-4.6-medium",
        "vote_headless_cli": "claude", "vote_worker_model": "claude-opus-5-5"}})
    writes = defaults.config_writes(resolved)
    assert writes["triage_headless_cli"] == "cursor"
    assert writes["triage_worker_model"] == "cursor-grok-4.6-medium"
    assert writes["vote_headless_cli"] == "claude"
    assert writes["vote_worker_model"] == "claude-opus-5-5"
    assert defaults.validate({"version": 1, "flow": {"findings_vote": "auto"}}) == []


def test_vote_profile_defaults_to_opus_and_reads_the_pins(book):
    from src.harness import state as hstate

    prof = fvote.resolve_vote_profile(book.dir, cfg={})
    assert (prof.cli, prof.worker_model) == ("claude", "claude-opus-5-6")
    assert prof.cli_source == "repo-default"
    prof = fvote.resolve_vote_profile(book.dir, cfg={"vote_headless_cli": "claude",
                                                     "vote_worker_model": "claude-sonnet-5-5"})
    assert prof.worker_model == "claude-sonnet-5-5" and prof.cli_source == "config"
    assert hstate.command_effort_default("book_review_vote") == "high"


# --- edits side by side, and text that moves under the apply ------------------

PLAIN = {"verdict": "apply", "confidence": 0.95, "wording": "judge", "reason": "r"}


def _small_book(tmp_path, chunks: dict[str, tuple[str, list[tuple[str, str, str]]]]):
    """``{chunk_id: (Spanish, [(finding key, excerpt, suggestion)])}``, every finding voted apply."""
    b = Book(tmp_path, "small")
    b.glossary([]).style("Usa español de México.")
    keys = []
    for chunk_id, (text, found) in chunks.items():
        b.chunk(chunk_id, "Some English.", text)
        b.judge(chunk_id, "editorial",
                [issue(f"r-{k}", f"message {k}", old, new, finding_key=k) for k, old, new in found])
        keys += [f"editorial:{k}@{chunk_id}" for k, _o, _n in found]
    _vote_all(b, {k: PLAIN for k in keys})
    return b


def _chunk_path(book, chunk_id):
    return book.dir / "chunks" / f"{chunk_id}.json"


def _text(book, chunk_id):
    return json.loads(_chunk_path(book, chunk_id).read_text(encoding="utf-8"))["translated_text"]


def _edit_text(book, chunk_id, old, new):
    path = _chunk_path(book, chunk_id)
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert old in doc["translated_text"]
    doc["translated_text"] = doc["translated_text"].replace(old, new)
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


C1, C2 = "chapter_01_chunk_000", "chapter_02_chunk_000"


def test_two_neighbouring_edits_never_repeat_a_word(tmp_path):
    book = _small_book(tmp_path, {C1: ("Ella se fue casa muy triste.", [
        ("ka", "se fue", "se fue a"), ("kb", "casa muy", "a casa muy")])})
    state = fboard.build(book.dir)
    first, second = _card(state, f"editorial:ka@{C1}"), _card(state, f"editorial:kb@{C1}")
    assert first["lands"] and not first["repeats"] and first["overlaps_with"] == []
    assert second["lands"] is False and second["repeats"] == "a"
    assert state["counts"]["not_landing"] == 1

    assert fboard.approve(book.dir)["status"] == "ok"
    out = apply_findings(book.dir, yes=True, no_realign=True)
    assert out["status"] == "partial" and out["applied"] == 1
    assert [s["key"] for s in out["skipped"]] == [f"editorial:kb@{C1}"] and "repeat" in out["skipped"][0]["reason"]
    assert _text(book, C1) == "Ella se fue a casa muy triste."


def test_neighbouring_edits_that_repeat_nothing_both_land(tmp_path):
    book = _small_book(tmp_path, {C1: ("Ella se fue casa muy triste.", [
        ("ka", "se fue", "se marchó"), ("kb", "casa muy", "a casa muy")])})
    assert fboard.build(book.dir)["counts"]["not_landing"] == 0
    fboard.approve(book.dir)
    assert apply_findings(book.dir, yes=True, no_realign=True)["applied"] == 2
    assert _text(book, C1) == "Ella se marchó a casa muy triste."


def test_a_reader_edit_during_the_apply_survives(tmp_path, monkeypatch):
    import src.quotations.apply as qapply

    book = _small_book(tmp_path, {
        C1: ("Ella estaba muy triste. El sol brillaba.", [("ka", "muy triste", "tristísima")]),
        C2: ("El perro corrio al campo.", [("kb", "corrio", "corrió")])})
    fboard.approve(book.dir)
    snapshot = qapply._write_chunk_snapshot

    def reader_saves_first(project_dir, chapter_id, chunk_id, *rest):
        if chunk_id == C1:
            _edit_text(book, C1, "brillaba", "resplandecía")
        return snapshot(project_dir, chapter_id, chunk_id, *rest)

    monkeypatch.setattr(qapply, "_write_chunk_snapshot", reader_saves_first)
    out = apply_findings(book.dir, yes=True, no_realign=True)
    assert _text(book, C1) == "Ella estaba muy triste. El sol resplandecía."
    assert _text(book, C2) == "El perro corrió al campo."
    assert out["status"] == "partial" and out["applied"] == 1
    assert "edited while" in out["skipped"][0]["reason"]
    assert f"editorial:ka@{C1}" not in fvote.latest_decisions(book.dir)


# --- picks across a re-vote ---------------------------------------------------

KEPT = "editorial:k-kept@chapter_01_chunk_000"
OWN = {"verdict": "apply", "confidence": 0.95, "wording": "own", "old": "con los ojos tristes", "reason": "r"}


def test_a_pick_is_void_when_a_revote_drops_its_wording(book):
    _vote_all(book, {KEPT: {**OWN, "new": "con mirada triste"}})
    fboard.save(book.dir, {KEPT: {"state": "apply", "wording": "harness"}})
    assert fboard.load(book.dir)["choices"][KEPT]["edit"]["new"] == "con mirada triste"

    # The same option, other words: never what the user picked.
    _vote_all(book, {KEPT: {**OWN, "new": "con gesto triste"}})
    kept = _card(fboard.build(book.dir), KEPT)
    assert kept["pick_void"] and not kept["saved"] and not kept["confirmed"]

    # A dismissal by default leaves a machine mark, not the user's label.
    _vote_all(book, {KEPT: {"verdict": "dismiss", "confidence": 0.95, "reason": "r"}})
    assert _card(fboard.build(book.dir), KEPT)["choice"]["state"] == "dismiss"
    assert fboard.approve(book.dir)["status"] == "ok"
    before = len(_feedback(book))
    apply_findings(book.dir, yes=True, no_realign=True)
    assert "review_dismissed" in [m["feedback_type"] for m in _feedback(book)[before:]]
    assert "false_positive" not in [m["feedback_type"] for m in _feedback(book)[before:]]
    assert not fvote.latest_decisions(book.dir)[KEPT]["picked"]


def test_a_pick_follows_its_words_to_the_other_option():
    card = {"key": "k", "judge": "editorial", "excerpt": "a b", "suggestion": "a c", "splice": "ok",
            "vote": {"verdict": "apply", "confidence": 0.9, "wording": "judge"}}
    pick = {"state": "apply", "wording": "harness", "edit": {"old": "a b", "new": "a c"}}
    assert fboard.live_picks([card], {"k": pick}) == {"k": {"state": "apply", "wording": "judge"}}


# --- merging one vote into the last -------------------------------------------

RETR = "editorial:k-retr@chapter_01_chunk_000"
FILT = "editorial:k-filt@chapter_02_chunk_000"


def _verdicts(book):
    return {c["key"]: c["vote"]["verdict"] for c in fvote.load_votes(book.dir)["cards"]}


def test_a_scoped_vote_keeps_the_other_chapters_and_the_votes_own_findings(voted):
    own = {"chunk_id": C1, "old": "El perro corrió", "new": "El perro corría", "message": "tense",
           "confidence": 0.9}
    _vote_all(voted, {KEPT: PLAIN, RETR: {"verdict": "dismiss", "confidence": 0.9, "reason": "r"},
                      FILT: PLAIN}, new_findings=[own])
    fvote.prepare(voted.dir, chapters=["chapter_02"], cli="claude")
    manifest = json.loads((fvote.vote_dir(voted.dir) / "manifest.json").read_text(encoding="utf-8"))
    assert [k for j in manifest["jobs"] for k in j["cards"]] == [FILT]
    _draft(manifest, {manifest["jobs"][0]["id"]: {"votes": [{"n": 1, "verdict": "dismiss", "confidence": 0.9}]}})
    out = fvote.commit(voted.dir)
    assert out["carried"] == 3 and out["new_findings"] == 0

    after = _verdicts(voted)
    assert after[KEPT] == "apply" and after[RETR] == "dismiss" and after[FILT] == "dismiss"
    assert sum(1 for k in after if k.startswith("harness:")) == 1
    kept = list((fvote.review_dir(voted.dir) / "votes_previous").glob("votes_*.json"))
    assert kept


def test_the_votes_own_finding_goes_once_its_words_do(voted):
    _vote_all(voted, {KEPT: PLAIN}, new_findings=[
        {"chunk_id": C1, "old": "El perro corrió", "new": "El perro corría", "message": "tense", "confidence": 0.9}])
    _edit_text(voted, C1, "El perro corrió", "El can corrió")
    _vote_all(voted, {KEPT: PLAIN})
    assert not [k for k in _verdicts(voted) if k.startswith("harness:")]


def test_a_job_without_a_draft_keeps_earlier_votes_and_a_dead_wave_changes_nothing(voted):
    before = fvote.votes_path(voted.dir).read_text(encoding="utf-8")
    manifest = _prepare(voted)
    for job in manifest["jobs"]:
        Path(job["draft_path"]).unlink(missing_ok=True)
    out = fvote.commit(voted.dir)
    assert out["status"] == "error" and out["missing"]
    assert fvote.votes_path(voted.dir).read_text(encoding="utf-8") == before

    # A draft that skips every finding: the votes they had still stand.
    _draft(manifest, {j["id"]: {"votes": []} for j in manifest["jobs"]})
    assert fvote.commit(voted.dir)["unvoted"] == 0
    assert _verdicts(voted) == {KEPT: "apply", RETR: "dismiss", FILT: "apply"}


def test_the_same_new_finding_twice_is_one_card(book):
    own = {"chunk_id": C1, "old": "El perro corrió", "new": "El perro corría", "message": "tense", "confidence": 0.9}
    assert _vote_all(book, {KEPT: PLAIN}, new_findings=[own, own])["new_findings"] == 1


def test_a_chapter_edited_during_the_wave_holds_its_card_on_abstain(book):
    manifest = _prepare(book)
    job, n = _n(manifest, KEPT)
    _edit_text(book, C1, "con los ojos tristes", "con la cara triste")
    _draft(manifest, {job: {"votes": [{"n": n, **PLAIN}]}})
    fvote.commit(book.dir)
    assert _verdicts(book)[KEPT] == "abstain"


# --- keys ---------------------------------------------------------------------

def _twins(tmp_path):
    return _small_book(tmp_path, {
        C1: ("La niña Edith sonrió.", [("same", "niña Edith", "pequeña Edith")]),
        C2: ("Llegó la niña Edith.", [("same", "niña Edith", "pequeña Edith")])})


def test_the_same_words_in_two_chunks_are_two_cards(tmp_path):
    book = _twins(tmp_path)
    one, two = f"editorial:same@{C1}", f"editorial:same@{C2}"
    fboard.save(book.dir, {two: {"state": "abstain"}})
    fboard.approve(book.dir)
    assert apply_findings(book.dir, yes=True, no_realign=True)["applied"] == 1
    assert _text(book, C2) == "Llegó la niña Edith."
    assert _keys(fboard.build(book.dir)["cards"]) == {two}
    assert _keys(fvote.collect(book.dir)[0]) == {two}
    assert one in fvote.latest_decisions(book.dir)


def test_a_ledger_row_from_before_keys_named_their_chunk_still_decides(tmp_path):
    book = _twins(tmp_path)
    fvote.decisions_path(book.dir).write_text(json.dumps(
        {"key": "editorial:same", "action": "dismissed", "chunk_id": C1}) + "\n", encoding="utf-8")
    assert _keys(fvote.collect(book.dir)[0]) == {f"editorial:same@{C2}"}


# --- finishing what a run left ------------------------------------------------

def test_the_next_run_realigns_what_no_realign_left(voted, monkeypatch):
    import src.corrections_apply as capply

    done = []
    monkeypatch.setattr(capply, "recombine_chapter", lambda _p, c: done.append(("recombine", c)))
    monkeypatch.setattr(capply, "realign_chapter", lambda _p, c: done.append(("realign", c)))
    fboard.approve(voted.dir)
    out = apply_findings(voted.dir, yes=True, no_realign=True)
    assert out["chapters_pending_realign"] == ["chapter_01"] and not done

    # Not approved any more: the text stays, the chapter is finished.
    text = _text(voted, C1)
    out = apply_findings(voted.dir, yes=True)
    assert out["status"] == "error" and "not approved" in out["error"]
    assert out["chapters_realigned"] == ["chapter_01"]
    assert done == [("recombine", "chapter_01"), ("realign", "chapter_01")]
    assert _text(voted, C1) == text


def test_an_edit_already_in_the_text_can_be_approved_and_is_only_recorded(voted):
    # The state a kill leaves between the chunk save and the ledger row.
    _edit_text(voted, C1, "con los ojos tristes", "con tristeza")
    state = fboard.build(voted.dir)
    kept = _card(state, KEPT)
    assert kept["lands"] and kept["already_in"] and state["counts"]["not_landing"] == 0
    assert fboard.approve(voted.dir)["status"] == "ok"
    text = _text(voted, C1)
    out = apply_findings(voted.dir, yes=True, no_realign=True)
    assert out["applied"] == 1 and out["edits_archived"] == 0 and _text(voted, C1) == text
    assert fvote.latest_decisions(voted.dir)[KEPT]["recovered"]


# --- the coded checkers -------------------------------------------------------

def test_coded_findings_triage_left_live_reach_the_board_and_take_marks(tmp_path):
    from tests.test_triage.test_findings import _alignment, _evaluation, _ni as coded
    from web_ui.evaluations import append_triage, issue_key

    text = "El perro corrio al campo.\n\nLa nube tapaba el solsticioo.\n\nLlegó el jardinerito."
    b = Book(tmp_path, "coded").glossary([]).style("x")
    b.chunk(C1, "Some English.", text)
    _alignment(b.dir, "chapter_01", C1, text)
    found = [coded("grammar", "corrio", text, index=0), coded("dictionary", "solsticioo", text, index=1),
             coded("dictionary", "jardinerito", text, index=2)]
    found[0]["suggestion"] = "corrió"
    _evaluation(b.dir, C1, found)
    for ni, verdict in ((found[0], "keep"), (found[2], "suppress")):
        append_triage(b.dir, C1, ni["eval_name"], ni["issue_index"], verdict, confidence=0.99,
                      reason="r", key=issue_key(ni["eval_name"], ni))

    cards, skipped = fvote.collect(b.dir)
    by = {c["excerpt"]: c for c in cards}
    assert set(by) == {"corrio", "solsticioo"} and skipped["coded_triage_suppressed"] == 1
    assert by["corrio"]["status"] == "triage_kept" and by["corrio"]["splice"] == "ok"
    assert by["solsticioo"]["status"] == "untriaged"

    fix, word = by["corrio"]["key"], by["solsticioo"]["key"]
    _vote_all(b, {fix: PLAIN, word: {"verdict": "dismiss", "confidence": 0.9, "reason": "r"}})
    fboard.save(b.dir, {fix: {"state": "apply"}})
    fboard.approve(b.dir)
    out = apply_findings(b.dir, yes=True, no_realign=True)
    assert out["applied"] == 1 and out["marks_written"] == 2
    assert "corrió al campo" in _text(b, C1)
    marks = {m["feedback_type"]: m for m in _feedback(b)}
    assert set(marks) == {"resolved", "review_dismissed"}
    assert marks["resolved"]["via"] == "book_review_board" and marks["resolved"]["suggestion_used"] == "verbatim"


# --- small guards -------------------------------------------------------------

@pytest.mark.parametrize("cli_pin", [{}, {"vote_headless_cli": "auto"}, {"vote_headless_cli": "claude"}])
def test_another_cli_never_takes_the_pinned_claude_model(book, cli_pin):
    cfg = {"vote_worker_model": "claude-sonnet-5-5", **cli_pin}
    assert fvote.resolve_vote_profile(book.dir, cfg=cfg).worker_model == "claude-sonnet-5-5"
    prof = fvote.resolve_vote_profile(book.dir, cli="cursor", cfg=cfg)
    assert prof.cli == "cursor" and "claude" not in (prof.worker_model or "")


@pytest.mark.parametrize("value,read", [(0.9, 0.9), ("0.7", 0.7), (90, 0.0), (-1, 0.0),
                                        (float("nan"), 0.0), (None, 0.0), ("high", 0.0)])
def test_a_confidence_out_of_range_is_no_confidence(value, read):
    assert fvote._confidence(value) == read


def test_going_back_to_the_suggestion_is_logged(voted):
    fboard.save(voted.dir, {KEPT: {"state": "dismiss"}})
    fboard.reset(voted.dir, [KEPT, "no-such-card"])
    rows = [json.loads(line) for line in
            fboard.history_path(voted.dir).read_text(encoding="utf-8").splitlines()]
    assert [r["key"] for r in rows] == [KEPT, KEPT]
    assert rows[-1]["before"]["state"] == "dismiss" and rows[-1]["after"] is None


def test_an_unreadable_board_is_never_read_as_empty(voted):
    fboard.save(voted.dir, {KEPT: {"state": "dismiss"}})
    path = fboard.board_path(voted.dir)
    path.write_text(path.read_text(encoding="utf-8")[:20], encoding="utf-8")
    cut = path.read_text(encoding="utf-8")
    for call in (fboard.load, fboard.build, lambda p: fboard.save(p, {KEPT: {"state": "apply"}})):
        with pytest.raises(fboard.BoardUnreadable):
            call(voted.dir)
    assert path.read_text(encoding="utf-8") == cut


# --- triage as the first wave -------------------------------------------------

def _stub_triage(monkeypatch, *, prepare=None, fanout=None, commit=None):
    from src.triage import pass_

    monkeypatch.setattr(pass_, "prepare", lambda *a, **k: prepare or {"status": "ok", "items": 2, "jobs": 1})
    monkeypatch.setattr(pass_, "fanout", lambda *a, **k: fanout or {"counts": {"wrote": 1, "failed": 0}})
    monkeypatch.setattr(pass_, "commit", lambda *a, **k: commit or {"status": "ok", "suppressed": 1, "kept": 1})


def test_triage_reports_what_went_wrong(tmp_path, monkeypatch):
    from src.book_review import triaging

    _stub_triage(monkeypatch)
    assert triaging.run(tmp_path)["status"] == "ok"
    _stub_triage(monkeypatch, commit={"status": "error", "error": "no manifest"})
    out = triaging.run(tmp_path)
    assert out["status"] == "partial" and out["error"] == "no manifest"
    _stub_triage(monkeypatch, fanout={"counts": {"wrote": 1, "failed": 1}})
    assert triaging.run(tmp_path)["status"] == "partial"
    _stub_triage(monkeypatch, prepare={"status": "error", "reason": "nothing_to_triage"})
    out = triaging.run(tmp_path)
    assert out["status"] == "ok" and out["nothing_to_do"]
    _stub_triage(monkeypatch, fanout={"error": "not signed in"})
    assert triaging.run(tmp_path)["error"] == "not signed in"
