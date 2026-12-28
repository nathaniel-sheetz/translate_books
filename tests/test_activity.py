"""src/activity.py: who stamps a book, what is read back, and which books are recent."""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta

import pytest

from src import activity
from src.activity import READING, WORKING
from src.harness import state

NOW = datetime(2026, 12, 25, 22, 0)


@pytest.fixture
def book(tmp_path):
    project = tmp_path / "book"
    (project / "chunks").mkdir(parents=True)
    return project


def _stamps(project):
    path = project / "activity.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


# ── record ───────────────────────────────────────────────────────────────────

def test_record_keeps_the_other_lane_and_leaves_no_temp_file(book):
    activity.record(book, READING, "bookmark")
    activity.record(book, WORKING, "images")
    stamps = _stamps(book)
    assert (stamps["reading"]["what"], stamps["working"]["what"]) == ("bookmark", "images")
    assert sorted(p.name for p in book.iterdir()) == ["activity.json", "chunks"]


def test_record_replaces_an_unreadable_file(book):
    (book / "activity.json").write_text("{not json", encoding="utf-8")
    activity.record(book, WORKING, "review")
    assert _stamps(book)["working"]["what"] == "review"


def test_record_never_creates_a_book_and_never_raises(tmp_path, book, monkeypatch):
    activity.record(tmp_path / "gone", READING, "read")
    assert not (tmp_path / "gone").exists()

    def refuse(*_):
        raise PermissionError("locked")
    monkeypatch.setattr(activity.os, "replace", refuse)
    activity.record(book, READING, "read")
    assert sorted(p.name for p in book.iterdir()) == ["chunks"]


# ── record_cli ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("extra, stamped", [
    ({"command": "apply"}, True),
    ({"command": "apply", "yes": True}, True),
    ({"command": "status"}, False),
    ({"command": "apply", "dry_run": True}, False),
    ({"command": "apply", "yes": False}, False),
    ({"command": "fanout", "estimate": True}, False),
    ({"command": "fanout", "estimate": False}, True),
])
def test_record_cli_counts_work_and_not_looks(book, extra, stamped):
    activity.record_cli(argparse.Namespace(project=str(book), **extra), "review", skip=("status",))
    assert bool(_stamps(book)) is stamped


def test_record_cli_ignores_a_missing_book(tmp_path):
    activity.record_cli(argparse.Namespace(command="apply", project=str(tmp_path / "x")), "review")
    activity.record_cli(argparse.Namespace(command="proposals"), "setup")


# ── last_activity ────────────────────────────────────────────────────────────

def test_a_book_with_nothing_has_no_activity(book):
    assert activity.last_activity(book) == {READING: None, WORKING: None}
    assert activity.newest(activity.last_activity(book)) is None


def test_reading_takes_the_newest_of_stamp_reviewed_and_bookmark(book):
    (book / "reviewed.json").write_text(json.dumps(
        {"chapter_01": "2026-12-01T10:00:00", "chapter_02": "2026-12-03T10:00:00.5"}),
        encoding="utf-8")
    assert activity.last_activity(book)[READING] == (datetime(2026, 12, 3, 10, 0, 0, 500000), "read")
    (book / "bookmark.json").write_text(json.dumps({"timestamp": "2026-12-04T10:00:00"}),
                                        encoding="utf-8")
    assert activity.last_activity(book)[READING] == (datetime(2026, 12, 4, 10), "bookmark")


def test_working_falls_back_only_until_the_first_stamp(book):
    (book / "pipeline_state.json").write_text(
        json.dumps({"updated_at": "2026-11-01T10:00:00"}), encoding="utf-8")
    assert activity.last_activity(book)[WORKING] == (datetime(2026, 11, 1, 10), "other")

    corrections = book / "corrections_applied.jsonl"
    corrections.write_text("{}\n", encoding="utf-8")
    later = datetime(2026, 11, 5, 10).timestamp()
    os.utime(corrections, (later, later))
    assert activity.last_activity(book)[WORKING] == (datetime(2026, 11, 5, 10), "editing")

    (book / "activity.json").write_text(
        json.dumps({"working": {"at": "2026-10-01T10:00:00", "what": "images"}}), encoding="utf-8")
    assert activity.last_activity(book)[WORKING] == (datetime(2026, 10, 1, 10), "images")


@pytest.mark.parametrize("name, text", [
    ("activity.json", "[]"), ("activity.json", '{"reading": "x", "working": {"at": 5}}'),
    ("reviewed.json", '{"chapter_01": true, "chapter_02": "soon"}'),
    ("bookmark.json", "nope"), ("pipeline_state.json", '{"updated_at": null}'),
    ("reviewed.json", '{"chapter_01": "0001-01-01T00:00:00+14:00"}'),
])
def test_damaged_files_read_as_no_activity(book, name, text):
    (book / name).write_text(text, encoding="utf-8")
    assert activity.last_activity(book) == {READING: None, WORKING: None}


def test_annotations_are_never_consulted(book):
    (book / "annotations.jsonl").write_text(
        json.dumps({"timestamp": "2026-12-25T05:30:00"}) + "\n", encoding="utf-8")
    assert activity.last_activity(book) == {READING: None, WORKING: None}


# ── pick_recent ──────────────────────────────────────────────────────────────

def _card(name, read=None, work=None, status="needs_review"):
    """``read`` and ``work`` are hours before NOW."""
    def entry(hours, what):
        return None if hours is None else (NOW - timedelta(hours=hours), what)
    return {"id": name, "status": status,
            "activity": {READING: entry(read, "read"), WORKING: entry(work, "images")}}


def _ids(cards, **kw):
    return [c["id"] for c in activity.pick_recent(cards, now=NOW, **kw)]


def test_a_batch_over_many_books_keeps_the_two_being_read():
    batch = [_card(f"batch{i}", work=i / 10) for i in range(6)]
    cards = batch + [_card("chatterer", read=3), _card("pollyanna", read=74), _card("old", read=200)]
    assert _ids(cards) == ["batch0", "batch1", "batch2", "chatterer", "pollyanna"]


def test_a_book_read_long_ago_holds_no_place():
    cards = [_card(f"b{i}", work=i) for i in range(6)] + [_card("stale", read=24 * 31)]
    assert _ids(cards) == ["b0", "b1", "b2", "b3", "b4"]


def test_unused_reading_places_go_to_other_work_and_idle_books_stay_out():
    cards = [_card(f"b{i}", work=i) for i in range(3)] + [_card(f"idle{i}") for i in range(5)]
    assert _ids(cards) == ["b0", "b1", "b2"]


def test_archived_books_are_left_out():
    cards = [_card("gone", read=0, status="archived")] + [_card(f"b{i}", work=i + 1) for i in range(6)]
    assert "gone" not in _ids(cards)


def test_a_library_that_fits_in_the_section_gets_none():
    assert _ids([_card(f"b{i}", work=i) for i in range(5)]) == []


# ── the harness's own allowlist ──────────────────────────────────────────────

def _harness(monkeypatch, book, argv, result):
    import scripts.harness as harness
    monkeypatch.setattr(harness.sys, "argv", ["harness.py", *argv, "--project", str(book)])
    monkeypatch.setattr(harness, "_dispatch", lambda args: result)
    try:
        harness.main()
    except SystemExit as exc:
        return exc.code
    return 0


@pytest.mark.parametrize("argv, result, what", [
    (["glossary", "commit", "--draft", "x"], {}, "setup"),
    (["translate-commit"], {}, "translation"),
    (["figures", "apply"], {}, "images"),
    (["figures", "apply", "--dry-run"], {}, None),
    (["figures", "status"], {}, None),
    (["status"], {}, None),
    (["captions"], {}, None),
    (["captions", "--apply"], {}, "images"),
    (["quotes"], {}, None),
    (["quotes", "--apply"], {}, "setup"),
    (["retranslate", "--chapters", "1"], {"dry_run": True}, None),
    (["translate", "--yes"], {"exit_code": 0}, "translation"),
    (["translate", "--yes"], {"exit_code": 1}, None),
    (["epub"], {"exit_code": 0}, None),
    (["translate-commit"], {"error": "no drafts"}, None),
    (["translate-commit"], {"status": "error"}, None),
])
def test_harness_stamps_work_only(book, monkeypatch, argv, result, what):
    _harness(monkeypatch, book, argv, result)
    assert _stamps(book).get("working", {}).get("what") == what


def test_harness_allowlist_names_real_commands():
    import scripts.harness as harness
    parser = harness._build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    assert set(harness._ACTIVITY_KINDS) <= set(sub.choices)
    assert set(harness._ACTIVITY_KINDS.values()) <= set(activity.WORK_KINDS)


@pytest.mark.parametrize("module, command, what", [
    ("image_pass", "backfill", "images"),
    ("run_judges", "commit", "review"),
    ("run_triage", "commit", "review"),
    ("book_review", "commit", "review"),
    ("footnote_pass", "scan-commit", "footnotes"),
    ("quotation_pass", "apply", "quotations"),
    ("review_annotations", "commit", "annotations"),
    ("decisions", "scan-commit", "setup"),
])
def test_each_script_stamps_when_a_step_succeeds(book, monkeypatch, module, command, what):
    import importlib
    script = importlib.import_module(f"scripts.{module}")
    code = {"value": 1}
    handler = "_cmd_" + command.replace("-", "_")
    monkeypatch.setattr(script, handler, lambda args: code["value"])
    if hasattr(script, "_DISPATCH"):
        monkeypatch.setitem(script._DISPATCH, command, getattr(script, handler))
    script.main([command, "--project", str(book)])
    assert _stamps(book) == {}
    code["value"] = 0
    script.main([command, "--project", str(book)])
    assert _stamps(book)["working"]["what"] == what


@pytest.mark.parametrize("module, argv, stamped", [
    ("book_metadata", ["facts"], False),
    ("book_metadata", ["notes"], False),
    ("book_metadata", ["changes"], False),
    ("book_metadata", ["source-diff", "--against", "x.txt"], False),
    ("book_metadata", ["check"], False),
    ("book_metadata", ["apply", "--dry-run"], False),
    ("book_metadata", ["apply"], True),
    ("kdp_publish", ["check"], False),
    ("kdp_publish", ["apply"], True),
])
def test_publishing_scripts_stamp_writes_and_not_reports(book, monkeypatch, module, argv, stamped):
    import importlib
    script = importlib.import_module(f"scripts.{module}")
    monkeypatch.setitem(script._COMMANDS, argv[0], lambda args, project_dir: {"status": "ok"})
    # main() points these at the book; put them back for the next test.
    monkeypatch.setattr(script, "_OUTPUT_DIR", None)
    monkeypatch.setattr(script, "_COMMAND", None)
    assert script.main([*argv, "--project", str(book)]) == 0
    assert _stamps(book).get("working", {}).get("what") == ("publishing" if stamped else None)
