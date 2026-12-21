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
    assert _keys(cards) == {"editorial:k-kept", "editorial:k-retr", "editorial:k-filt"}
    assert skipped["marked"] == 1
    assert skipped["text_changed"] == 1
    by = {c["key"]: c for c in cards}
    assert by["editorial:k-kept"]["splice"] == "ok"
    assert by["editorial:k-retr"]["status"] == "retracted"
    assert by["editorial:k-retr"]["why"] == "fine as is"
    assert by["editorial:k-retr"]["splice"] == "no_suggestion"
    assert by["editorial:k-filt"]["why"].startswith("below_confidence")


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
        "editorial:k-kept": {"verdict": "apply", "confidence": 0.95, "wording": "judge", "reason": "r"},
        # No suggestion of its own, and an own wording that is not in the text.
        "editorial:k-retr": {"verdict": "apply", "confidence": 0.9, "wording": "own",
                             "old": "no está en el texto", "new": "x", "reason": "r"},
        # Its own, smaller wording sits beside the judge's.
        "editorial:k-filt": {"verdict": "apply", "confidence": 0.85, "wording": "own",
                             "old": "vendria mañana", "new": "vendría mañana", "reason": "r"},
    }, new_findings=[
        {"chunk_id": "chapter_01_chunk_000", "old": "El perro corrió", "new": "El perro corría",
         "message": "tense", "category": "fidelity", "confidence": 0.9},
        {"old": "nowhere to be found", "new": "x", "message": "bad", "confidence": 0.9},
    ])
    assert out["status"] in ("ok", "partial")
    doc = fvote.load_votes(book.dir)
    by = {c["key"]: c for c in doc["cards"]}
    assert by["editorial:k-kept"]["vote"]["wording"] == "judge"
    retr = by["editorial:k-retr"]["vote"]
    assert retr["verdict"] == "abstain" and "own" not in retr
    assert any("hand edit" in n for n in retr["notes"])
    assert by["editorial:k-filt"]["vote"]["own"] == {"old": "vendria mañana", "new": "vendría mañana"}
    assert by["editorial:k-filt"]["vote"]["wording"] == "harness"
    new = [c for c in doc["cards"] if c["source"] == "harness"]
    assert len(new) == 1 and new[0]["vote"]["own"]["old"] == "El perro corrió"
    assert out["rejected_new_findings"] == 1


def test_missing_votes_start_on_abstain(book):
    _prepare(book)
    out = fvote.commit(book.dir)
    assert out["status"] == "partial"
    assert out["unvoted"] == 3
    assert all(c["vote"]["verdict"] == "abstain" for c in fvote.load_votes(book.dir)["cards"])


@pytest.mark.parametrize("verdict,conf,state", [
    ("apply", fvote.APPLY_FLOOR, "apply"),
    ("apply", fvote.APPLY_FLOOR - 0.01, "abstain"),
    ("dismiss", fvote.DISMISS_FLOOR, "dismiss"),
    ("dismiss", 0.5, "abstain"),
    ("abstain", 0.99, "abstain"),
])
def test_default_state_follows_the_floors(verdict, conf, state):
    assert fvote.default_state({"verdict": verdict, "confidence": conf}) == state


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
        "editorial:k-kept": {"verdict": "apply", "confidence": 0.95, "wording": "judge", "reason": "r"},
        "editorial:k-retr": {"verdict": "dismiss", "confidence": 0.9, "reason": "r"},
        "editorial:k-filt": {"verdict": "apply", "confidence": 0.6, "wording": "judge", "reason": "r"},
    })
    return book


def _card(state, key):
    return next(c for c in state["cards"] if c["key"] == key)


def test_board_tells_default_from_pick_and_confirmation(voted):
    state = fboard.build(voted.dir)
    kept = _card(state, "editorial:k-kept")
    assert kept["choice"]["state"] == "apply" and not kept["saved"]
    assert [c["default"]["state"] for c in state["cards"]] == ["apply", "abstain", "dismiss"]

    fboard.save(voted.dir, {"editorial:k-kept": {"state": "apply"}})
    kept = _card(fboard.build(voted.dir), "editorial:k-kept")
    assert kept["saved"] and kept["confirmed"]

    # No wording lands for a retracted finding with no own wording.
    out = fboard.save(voted.dir, {"editorial:k-retr": {"state": "apply"}})
    assert out["status"] == "error"

    fboard.save(voted.dir, {"editorial:k-retr": {"state": "abstain"}})
    retr = _card(fboard.build(voted.dir), "editorial:k-retr")
    assert retr["saved"] and not retr["confirmed"]
    fboard.reset(voted.dir, ["editorial:k-retr"])
    assert not _card(fboard.build(voted.dir), "editorial:k-retr")["saved"]


def test_picking_the_other_wording_is_not_a_confirmation(book):
    _vote_all(book, {
        "editorial:k-kept": {"verdict": "apply", "confidence": 0.95, "wording": "own",
                             "old": "con los ojos tristes", "new": "con mirada triste", "reason": "r"},
    })
    kept = _card(fboard.build(book.dir), "editorial:k-kept")
    assert [w["id"] for w in kept["wordings"]] == ["judge", "harness"]
    assert kept["default"] == {"state": "apply", "wording": "harness"}

    fboard.save(book.dir, {"editorial:k-kept": {"state": "apply", "wording": "judge"}})
    kept = _card(fboard.build(book.dir), "editorial:k-kept")
    assert kept["saved"] and not kept["confirmed"]

    fboard.save(book.dir, {"editorial:k-kept": {"state": "apply", "wording": "harness"}})
    assert _card(fboard.build(book.dir), "editorial:k-kept")["confirmed"]


def test_overlapping_apply_moves_the_other_to_abstain(book):
    _vote_all(book, {
        "editorial:k-kept": {"verdict": "apply", "confidence": 0.95, "wording": "judge", "reason": "r"},
        "editorial:k-retr": {"verdict": "apply", "confidence": 0.9, "wording": "own",
                             "old": "lo miraba desde la ventana con los ojos",
                             "new": "la observaba desde la ventana con los ojos", "reason": "r"},
        "editorial:k-filt": {"verdict": "dismiss", "confidence": 0.9, "reason": "r"},
    })
    state = fboard.build(book.dir)
    assert _card(state, "editorial:k-kept")["overlaps_with"] == ["editorial:k-retr"]
    # Both start on apply; approving that is refused.
    assert fboard.approve(book.dir)["status"] == "error"
    out = fboard.save(book.dir, {"editorial:k-retr": {"state": "apply"}})
    assert out["moved"] == ["editorial:k-kept"]
    assert _card(fboard.build(book.dir), "editorial:k-kept")["choice"]["state"] == "abstain"


def test_an_edit_to_the_text_voids_the_approval(voted):
    assert fboard.approve(voted.dir)["status"] == "ok"
    assert fboard.approved_choices(voted.dir)[1] is None
    path = voted.dir / "chunks" / "chapter_02_chunk_000.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["translated_text"] = doc["translated_text"].replace("colinas", "lomas")
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    assert "changed" in fboard.approved_choices(voted.dir)[1]


def _feedback(book):
    path = book.dir / "evaluations" / "_feedback.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_apply_writes_only_an_approved_board_once_with_the_right_marks(voted, capsys):
    assert apply_findings(voted.dir, yes=True)["status"] == "error"
    dry = apply_findings(voted.dir)
    assert dry["status"] == "dry_run"
    assert [a["key"] for a in dry["apply"]] == ["editorial:k-kept"]
    assert dry["dismiss"] == 1 and dry["abstain"] == 1

    fboard.save(voted.dir, {"editorial:k-retr": {"state": "dismiss"}})  # a confirmed pick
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
    assert rows["editorial:k-retr"]["action"] == "dismissed" and rows["editorial:k-retr"]["picked"]
    assert rows["editorial:k-kept"]["action"] == "applied" and not rows["editorial:k-kept"]["picked"]

    # Decided cards leave the board; the abstained one stays.
    left = fboard.build(voted.dir)
    assert _keys(left["cards"]) == {"editorial:k-filt"}
    # A re-vote does not ask about them again: one by its mark, one by the ledger.
    cards, skipped = fvote.collect(voted.dir)
    assert _keys(cards) == {"editorial:k-filt"}
    assert skipped["decided"] == 1


def test_a_picked_dismissal_of_a_kept_finding_is_a_human_label(voted):
    fboard.save(voted.dir, {"editorial:k-kept": {"state": "dismiss"}})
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
    assert (prof.cli, prof.worker_model) == ("claude", "claude-opus-5-5")
    assert prof.cli_source == "repo-default"
    prof = fvote.resolve_vote_profile(book.dir, cfg={"vote_headless_cli": "claude",
                                                     "vote_worker_model": "claude-sonnet-5-5"})
    assert prof.worker_model == "claude-sonnet-5-5" and prof.cli_source == "config"
    assert hstate.command_effort_default("book_review_vote") == "high"
