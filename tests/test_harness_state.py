"""Tests for harness project-dir resolution, including nested grouping folders.

``resolve_project_dir`` accepts a bare project id or a path. A bare id that
isn't at the flat ``projects/<id>`` root is now searched for inside arbitrary
grouping subfolders so ``translate-harness --project <id>`` keeps working after
a book is moved into a group.
"""

import json
import logging
from pathlib import Path

import pytest

from src.harness import state


def _make_project(parent: Path, name: str) -> Path:
    d = parent / name
    (d / "chunks").mkdir(parents=True)
    return d


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "REPO_ROOT", tmp_path)
    (tmp_path / "projects").mkdir()
    return tmp_path


def test_resolve_flat_id(repo):
    flat = _make_project(repo / "projects", "flat-book")
    assert state.resolve_project_dir("flat-book") == flat


def test_resolve_nested_id_one_level(repo):
    nested = _make_project(repo / "projects" / "by-author", "fabre2")
    assert state.resolve_project_dir("fabre2") == nested


def test_resolve_nested_id_two_levels(repo):
    nested = _make_project(repo / "projects" / "experimental" / "drafts", "deep-book")
    assert state.resolve_project_dir("deep-book") == nested


def test_nested_search_ignores_non_project_dirs(repo):
    # A grouping folder that merely shares the id's name is not a project dir
    # (no chunks/ or source.txt) and must not be returned.
    (repo / "projects" / "group" / "decoy").mkdir(parents=True)
    real = _make_project(repo / "projects" / "elsewhere", "decoy")
    assert state.resolve_project_dir("decoy") == real


def test_unknown_id_raises_when_must_exist(repo):
    with pytest.raises(FileNotFoundError):
        state.resolve_project_dir("nope")


def test_unknown_id_returns_flat_candidate_when_optional(repo):
    resolved = state.resolve_project_dir("nope", must_exist=False)
    assert resolved == repo / "projects" / "nope"


def test_explicit_path_passthrough(repo, tmp_path):
    # A path with a separator is treated as a direct path, not a bare id.
    explicit = tmp_path / "somewhere" / "book"
    explicit.mkdir(parents=True)
    assert state.resolve_project_dir(str(explicit)) == Path(str(explicit))


def test_group_relative_path_is_found_under_projects(repo, tmp_path, monkeypatch):
    """``.macdonald/the-light-princess`` names the same book image_pass reads,
    from any working directory."""
    nested = _make_project(repo / "projects" / ".macdonald", "the-light-princess")
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert state.resolve_project_dir(".macdonald/the-light-princess") == nested


def test_group_relative_path_fallback_is_not_taken_by_setup(repo, tmp_path, monkeypatch):
    """A setup aimed at a new relative path must not land on an existing book."""
    _make_project(repo / "projects" / ".macdonald", "the-light-princess")
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    resolved = state.resolve_project_dir(".macdonald/the-light-princess", must_exist=False)
    assert resolved == Path(".macdonald/the-light-princess")


def test_resolve_nested_via_source_txt(repo):
    """A project identified by source.txt (not chunks/) is found in nested search."""
    d = repo / "projects" / "by-genre" / "source-only-book"
    d.mkdir(parents=True)
    (d / "source.txt").write_text("content")
    assert state.resolve_project_dir("source-only-book") == d


def test_resolve_when_projects_root_missing_must_exist_false(tmp_path, monkeypatch):
    """With no projects/ dir at all and must_exist=False, returns flat candidate."""
    monkeypatch.setattr(state, "REPO_ROOT", tmp_path)
    # Don't create tmp_path / "projects" at all.
    result = state.resolve_project_dir("ghost", must_exist=False)
    assert result == tmp_path / "projects" / "ghost"


def test_resolve_when_projects_root_missing_must_exist_true(tmp_path, monkeypatch):
    """With no projects/ dir at all and must_exist=True, FileNotFoundError is raised."""
    monkeypatch.setattr(state, "REPO_ROOT", tmp_path)
    with pytest.raises(FileNotFoundError):
        state.resolve_project_dir("ghost")


def test_explicit_path_not_exist_raises(repo, tmp_path):
    """An explicit path (with separator) that doesn't exist raises FileNotFoundError."""
    missing = tmp_path / "no-such" / "dir"
    # must_exist=True is the default
    with pytest.raises(FileNotFoundError, match="project path not found"):
        state.resolve_project_dir(str(missing))


def test_duplicate_nested_id_warns(repo, caplog):
    """Two nested project dirs with the same leaf name trigger a warning; first is returned."""
    dupe_a = _make_project(repo / "projects" / "group-a", "twin-book")
    _make_project(repo / "projects" / "group-b", "twin-book")

    with caplog.at_level(logging.WARNING, logger="src.harness.state"):
        result = state.resolve_project_dir("twin-book")

    assert result == dupe_a
    assert "Duplicate project id" in caplog.text


def test_iter_nested_match_depth_limit(repo):
    """_iter_nested_match stops recursing at depth > 20 and never yields the target."""
    # Build a chain of 22 plain grouping folders (no project markers) so that
    # the recursion limit fires before reaching the leaf.
    current = repo / "projects"
    for i in range(22):
        current = current / f"d{i}"
    # Put a project at the very bottom — it must NOT be found because the depth
    # guard fires first (depth reaches 21 > 20 while still descending).
    target = current / "deep-id"
    (target / "chunks").mkdir(parents=True)

    with pytest.raises(FileNotFoundError):
        state.resolve_project_dir("deep-id", must_exist=True)


def test_iter_nested_match_skips_non_dir_files(repo):
    """Plain files inside a grouping folder are silently skipped."""
    grouping = repo / "projects" / "group"
    grouping.mkdir(parents=True)
    # A plain file that would choke on .iterdir() children if iterated wrongly.
    (grouping / "readme.txt").write_text("not a dir")
    proj = _make_project(grouping, "real-book")
    assert state.resolve_project_dir("real-book") == proj


# ── title -> project slug (friction #22) ─────────────────────────────────────

@pytest.mark.parametrize("title,expected", [
    ("Understood Betsy", "understood-betsy"),
    ("  The Wind in the Willows!  ", "the-wind-in-the-willows"),
    ("Alice's Adventures in Wonderland", "alice-s-adventures-in-wonderland"),
    ("20,000 Leagues Under the Sea", "20-000-leagues-under-the-sea"),
])
def test_slugify_basic(title, expected):
    assert state.slugify(title) == expected


@pytest.mark.parametrize("title", ["", "   ", "***", "!!!---"])
def test_slugify_empty_or_symbol_only_falls_back(title):
    assert state.slugify(title) == "project"


def test_available_project_dir_free(repo):
    """No collision -> the bare slug under projects/."""
    assert state.available_project_dir("understood-betsy") == (
        repo / "projects" / "understood-betsy"
    )


def test_available_project_dir_collision_suffixes_from_2(repo):
    """An existing slug bumps to -2, then -3, ... (matches the web UI)."""
    (repo / "projects" / "understood-betsy").mkdir()
    assert state.available_project_dir("understood-betsy") == (
        repo / "projects" / "understood-betsy-2"
    )
    (repo / "projects" / "understood-betsy-2").mkdir()
    assert state.available_project_dir("understood-betsy") == (
        repo / "projects" / "understood-betsy-3"
    )


# ── emit_harness_result sentinel ─────────────────────────────────────────────

def test_emit_harness_result_format(capsys):
    """The sentinel line is 'HARNESS_RESULT: {json}' on stdout."""
    state.emit_harness_result({"command": "chunk", "total_chunks": 10})
    line = capsys.readouterr().out.rstrip("\n")
    assert line.startswith(state.HARNESS_RESULT_PREFIX + " ")
    payload = json.loads(line[len(state.HARNESS_RESULT_PREFIX):].strip())
    assert payload == {"command": "chunk", "total_chunks": 10}


def test_emit_harness_result_non_ascii_not_escaped(capsys):
    """ensure_ascii=False: Spanish characters are emitted literally, not as \\uXXXX."""
    state.emit_harness_result({"title": "Comprendida Betsy"})
    out = capsys.readouterr().out
    assert "Comprendida Betsy" in out
    assert "\\u" not in out


def test_emit_harness_result_prefix_matches_constant(capsys):
    """The prefix in the emitted line matches HARNESS_RESULT_PREFIX exactly."""
    state.emit_harness_result({})
    line = capsys.readouterr().out.rstrip("\n")
    prefix_part = line.split(" ", 1)[0]  # "HARNESS_RESULT:" (already includes the colon)
    assert prefix_part == state.HARNESS_RESULT_PREFIX
