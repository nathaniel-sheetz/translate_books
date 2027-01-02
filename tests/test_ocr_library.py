"""Books from the sister project ocr_texts: looking one up, and ``setup --ocr``."""

import json
import os
from pathlib import Path

import pytest

from src import ocr_library
from src.harness import flow, state
from src.ocr_library import OcrLibraryError

BODY = "Danny Meadow Mouse walked along the wet sand and looked at every shell. " * 20
TITLES = ["CHAPTER ONE", "CHAPTER TWO", "CHAPTER THREE", "CHAPTER FOUR", "THE LAST\nCHAPTER"]
TEXT = "\n\n".join(f"{t}\n\n{BODY.strip()}" for t in TITLES) + "\n"


def make_book(root: Path, folder: str, *, title: str = "", author: str = "", text: str = TEXT,
              headings=TITLES, files: dict | None = None) -> Path:
    book = root / "projects" / folder
    out = book / "out"
    out.mkdir(parents=True)
    lines = ["[book]"]
    if title:
        lines.append(f"title = {json.dumps(title)}")
    if author:
        lines.append(f"author = {json.dumps(author)}")
    lines += ["[source]", f'ia_identifier = "{folder}-scan"']
    (book / "project.toml").write_text("\n".join(lines), encoding="utf-8")
    if text:
        (out / "source.txt").write_text(text, encoding="utf-8")
        (out / "headings.json").write_text(json.dumps(
            {"headings": [{"level": 1, "text": h} for h in headings]}), encoding="utf-8")
    for name, content in (files or {}).items():
        path = book / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return book


@pytest.fixture
def library(tmp_path, monkeypatch):
    root = tmp_path / "ocr_texts"
    (root / "projects").mkdir(parents=True)
    monkeypatch.setattr(ocr_library, "load_app_config", lambda: {"ocr_library": str(root)})
    monkeypatch.setattr(state, "REPO_ROOT", tmp_path / "repo")
    (tmp_path / "repo" / "projects").mkdir(parents=True)
    return root


@pytest.fixture
def seashore(library):
    return make_book(library, "p7-burgess-seashore-4f", title="The Seashore Book for Children")


# ── looking a book up ──────────────────────────────────────────────────────

def test_a_few_words_find_the_book(library, seashore):
    make_book(library, "p7-burgess-flower-6c", title="The Flower Book for Children")
    found = flow.ocr_find("burgess seashore book")
    assert found["total"] == 1
    match = found["matches"][0]
    assert match["folder"] == "p7-burgess-seashore-4f"
    assert match["archive_id"] == "p7-burgess-seashore-4f-scan"
    assert match["has_text"] and match["has_headings"]
    assert match["words"] == len(TEXT.split())
    assert not set(found) - set(flow.OUTPUT_SCHEMAS["ocr-find"])


def test_every_copy_of_a_title_is_listed_exact_title_first(library):
    make_book(library, "a-parables-retold", title="Parables from Nature Retold")
    make_book(library, "gatty-parables", title="Parables from Nature", author="Gatty, Margaret")
    make_book(library, "p7-parables", title="Parables from Nature")
    found = ocr_library.find("Parables from Nature")
    assert [m["folder"] for m in found["matches"]] == [
        "gatty-parables", "p7-parables", "a-parables-retold"]


def test_search_ignores_accents_case_and_reaches_the_author(library):
    make_book(library, "cuentos", title="Historia de un Árbol", author="Dumas, Alejandro")
    assert ocr_library.find("arbol dumas")["total"] == 1


def test_nothing_found_is_an_empty_list_and_no_words_an_error(library, seashore):
    assert ocr_library.find("zebra")["matches"] == []
    with pytest.raises(OcrLibraryError):
        ocr_library.find("  ")


def test_a_long_result_is_capped_but_counted(library):
    for i in range(4):
        make_book(library, f"tale-{i}", title=f"Tale {i}")
    found = ocr_library.find("tale", limit=2)
    assert (found["total"], len(found["matches"])) == (4, 2)


def test_a_missing_library_names_the_setting(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr_library, "load_app_config",
                        lambda: {"ocr_library": str(tmp_path / "nowhere")})
    with pytest.raises(OcrLibraryError, match="ocr_library"):
        ocr_library.find("x")


def test_the_library_defaults_to_the_sibling_folder(tmp_path, monkeypatch):
    (tmp_path / "ocr_texts" / "projects").mkdir(parents=True)
    monkeypatch.setattr(ocr_library, "load_app_config", lambda: {"ocr_library": ""})
    monkeypatch.setattr(ocr_library, "REPO_ROOT", tmp_path / "translate_books")
    assert ocr_library.library_root() == tmp_path / "ocr_texts"


def test_a_book_without_a_text_is_listed_but_cannot_be_imported(library):
    make_book(library, "burgess-bird-book", title="The Bird Book", text="")
    match = ocr_library.find("bird")["matches"][0]
    assert match["has_text"] is False and "words" not in match
    with pytest.raises(OcrLibraryError, match="has not been built"):
        ocr_library.resolve("burgess-bird-book")


@pytest.mark.parametrize("name", ["p7-burgess-seashore", "..", "../projects/p7-burgess-seashore-4f"])
def test_only_an_exact_folder_name_resolves(library, seashore, name):
    with pytest.raises(OcrLibraryError, match="no book folder named"):
        ocr_library.resolve(name)


def test_a_wrong_folder_name_suggests_the_right_one(library, seashore):
    with pytest.raises(OcrLibraryError, match="p7-burgess-seashore-4f"):
        ocr_library.resolve("p7-burgess-seashore")


@pytest.mark.parametrize("raw,shown", [
    ("Gatty, Margaret", "Margaret Gatty"),
    ("Thornton W. Burgess", "Thornton W. Burgess"),
    ("Baldwin, James (1841-1925)", "James Baldwin"),
    ("Milne, A. A. (Alan Alexander)", "A. A. Milne"),
    ("Hall, James Norman / Nordhoff, Hall", "James Norman Hall and Hall Nordhoff"),
    ("Martin Luther King, Jr.", "Martin Luther King, Jr."),
    ("", ""),
])
def test_author_reads_as_a_name(raw, shown):
    assert ocr_library.display_author(raw) == shown


# ── what is known about the text ───────────────────────────────────────────

def test_no_records_are_nulls_not_problems(library, seashore):
    facts = ocr_library.readiness(seashore)
    for key in ("needs_a_human", "waiting_for_review", "incomplete", "proofed",
                "corrections_newer_than_text", "footnotes_inlined"):
        assert facts[key] is None
    assert ocr_library.readiness_warnings(facts) == []


def test_a_clean_record_warns_of_nothing(library):
    book = make_book(library, "clean", files={
        "out/report.md": "- Waiting for review (ocrt review): 0.\n\n## Needs a human\n\n"
                         "Nothing flagged.\n\n## Footnotes\n\n",
        "out/completeness.json": json.dumps({"missing": [], "left_out": []}),
        "out/score-pages.md": "| reader | pages |\n| collated | 6 | 1517 | 0.0 (0) | 0.0 (0) |\n",
    })
    facts = ocr_library.readiness(book)
    assert facts["proofed"] == {"pages": 6, "words": 1517, "word_errors": 0}
    assert ocr_library.readiness_warnings(facts) == []


def test_open_problems_are_each_reported(library):
    book = make_book(
        library, "rough",
        text=TEXT + "\n* A note.\n\n† “Another.”\n\n* * *\n\n*****\n\nThe end.\n",
        files={
            "out/report.md": "- Waiting for review (ocrt review): 14.\n\n## Needs a human\n\n"
                             "- Leaf 9, a page lost?\n\n## Headings\n\n- L1 leaf 3: ONE\n\n"
                             "## Footnotes\n\n- leaf 4, inlined: `* See p. 9.`\n",
            "out/completeness.json": json.dumps({"missing": [[1, "a", ""]], "left_out": []}),
            "out/score-pages.md": "| collated | 2 | 670 | 9.0 (6) | 0.0 (0) |\n",
            "corrections.jsonl": "{}\n",
        })
    source = book / "out" / "source.txt"
    os.utime(source, (1_000_000, 1_000_000))
    facts = ocr_library.readiness(book)
    assert facts["needs_a_human"] == ["Leaf 9, a page lost?"]
    assert facts["waiting_for_review"] == 14
    assert facts["incomplete"] == {"missing": 1}
    assert facts["proofed"]["word_errors"] == 6
    assert facts["corrections_newer_than_text"] is True
    assert (facts["note_paragraphs"], facts["footnotes_inlined"]) == (2, 1)
    assert len(ocr_library.readiness_warnings(facts)) == 7


# ── setup --ocr ────────────────────────────────────────────────────────────

def _snapshot(book: Path) -> dict:
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in sorted(book.rglob("*")) if p.is_file()}


def test_setup_imports_the_corrected_text_and_its_sidecars(library):
    book = make_book(library, "p7-sea", title="Sea Book", author="Burgess, Thornton W.", files={
        "out/source.reviewed.txt": "the older text",
        "out/family-review.md": f"Source SHA-256 `{'0' * 64}`",
        "out/images/leaf001_1.jpg": "jpg",
    })
    before = _snapshot(book)

    result = flow.setup(ocr="p7-sea", target_language="Spanish", locale="mx")

    project = Path(result["project_dir"])
    assert project.name == "sea-book"
    assert (project / "source.txt").read_text(encoding="utf-8") == TEXT
    assert not (project / "source.reviewed.txt").exists()
    assert (project / "images" / "leaf001_1.jpg").exists()
    assert (project / "family-review.md").exists()
    assert result["pattern_used"] == "headings"
    assert result["chapter_count"] == 5 and result["heading_outline"]["unlocated"] == []
    assert (result["config"]["title"], result["config"]["author"]) == (
        "Sea Book", "Thornton W. Burgess")
    assert result["source_format"] == "ocr"
    assert result["ocr_source"]["folder"] == "p7-sea"
    assert result["reviews"] == [{"file": "family-review.md", "matches_source": False}]
    assert not any("author" in w for w in result["warnings"])
    assert not set(result) - set(flow.OUTPUT_SCHEMAS["setup"])
    assert _snapshot(book) == before
    # The lookup now says the book has a project.
    assert ocr_library.find("sea")["matches"][0]["projects"] == ["sea-book"]


def test_setup_says_when_the_author_is_missing(library, seashore):
    result = flow.setup(ocr="p7-burgess-seashore-4f")
    assert any("names no author" in w and "config-set" in w for w in result["warnings"])
    result = flow.setup(result["project_dir"], ocr="p7-burgess-seashore-4f", author="T. W. B.")
    assert not any("names no author" in w for w in result["warnings"])


def test_an_approved_cut_is_not_undone_by_a_second_import(library, seashore, tmp_path):
    project = Path(flow.setup(ocr="p7-burgess-seashore-4f")["project_dir"])
    cut = TEXT.replace("wet sand", "sand", 1)
    (project / "source.txt").write_text(cut, encoding="utf-8")
    draft = project / ".harness" / "style_guide_draft.txt"
    draft.write_text("a draft", encoding="utf-8")

    with pytest.raises(OcrLibraryError, match="without --ocr"):
        flow.setup(str(project), ocr="p7-burgess-seashore-4f")
    assert (project / "source.txt").read_text(encoding="utf-8") == cut
    assert draft.exists()  # refused before the working files were cleared

    again = flow.setup(str(project))  # splitting the cut text again still works
    assert again["chapter_count"] == 5


@pytest.mark.parametrize("other", [{"url": "https://example.org/x"}, {"epub": "x.epub"}])
def test_ocr_is_exclusive_with_the_other_sources(library, seashore, other):
    with pytest.raises(ValueError, match="mutually exclusive"):
        flow.setup(ocr="p7-burgess-seashore-4f", **other)


def test_an_import_clears_the_facts_of_an_earlier_source(library, seashore, tmp_path):
    from types import SimpleNamespace

    from scripts.translate_book import stage_ingest

    project = tmp_path / "book"
    project.mkdir()
    out = stage_ingest(SimpleNamespace(url="", epub="", ocr="p7-burgess-seashore-4f"), project,
                       {"url": "https://stale.example/", "footnote_count": 3})
    assert "url" not in out and "footnote_count" not in out
    assert out["ocr_source"]["archive_id"] == "p7-burgess-seashore-4f-scan"


def test_a_later_import_from_elsewhere_clears_the_library_record(tmp_path):
    from types import SimpleNamespace

    from scripts.translate_book import stage_ingest
    from tests.test_ingest_epub import make_epub

    stale = {"source_format": "ocr", "ocr_source": {"folder": "p7-sea"}}
    page = tmp_path / "book.html"
    page.write_text(f"<html><body><h2>CHAPTER I</h2><p>{BODY}</p></body></html>", encoding="utf-8")
    epub = make_epub(tmp_path / "book.epub", {"ch1.xhtml": f"<h2>CHAPTER I</h2><p>{BODY}</p>"})
    for name, source in (("from-url", {"url": str(page), "epub": ""}),
                         ("from-epub", {"url": "", "epub": str(epub)})):
        project = tmp_path / name
        project.mkdir()
        out = stage_ingest(SimpleNamespace(ocr="", footnotes="drop", **source), project, dict(stale))
        assert "ocr_source" not in out and out["source_format"] != "ocr"


def test_a_replaced_picture_survives_a_second_import(library):
    make_book(library, "p7-sea", title="Sea Book", files={
        "out/images/a.jpg": "original", "out/images/b.jpg": "original"})
    project = Path(flow.setup(ocr="p7-sea")["project_dir"])
    (project / "images" / "a.jpg").write_text("replacement", encoding="utf-8")
    (project / "images" / "b.jpg").unlink()

    flow.setup(str(project), ocr="p7-sea")

    assert (project / "images" / "a.jpg").read_text(encoding="utf-8") == "replacement"
    assert (project / "images" / "b.jpg").read_text(encoding="utf-8") == "original"


def test_an_earlier_sources_footnotes_and_headings_are_set_aside(library):
    book = make_book(library, "p7-sea", title="Sea Book")
    (book / "out" / "headings.json").unlink()
    project = state.REPO_ROOT / "projects" / "sea"
    project.mkdir()
    (project / "footnotes.json").write_text("newer", encoding="utf-8")
    (project / "footnotes.json.bak").write_text("older", encoding="utf-8")
    (project / "headings.json").write_text('{"headings": []}', encoding="utf-8")

    ocr_library.import_book(book, project)

    assert not (project / "footnotes.json").exists()
    assert (project / "footnotes.json.bak").read_text(encoding="utf-8") == "older"
    assert (project / "footnotes.json.bak2").read_text(encoding="utf-8") == "newer"
    assert not (project / "headings.json").exists()
    assert (project / "headings.json.bak").exists()

    # The same text again is not a new source: nothing of the project's moves.
    (project / "footnotes.json").write_text("mine", encoding="utf-8")
    (project / "headings.json").write_text('{"headings": []}', encoding="utf-8")
    ocr_library.import_book(book, project)
    assert (project / "footnotes.json").read_text(encoding="utf-8") == "mine"
    assert (project / "headings.json").exists()


def test_the_librarys_own_headings_replace_earlier_ones(library, seashore):
    project = state.REPO_ROOT / "projects" / "sea"
    project.mkdir()
    (project / "headings.json").write_text("old", encoding="utf-8")
    ocr_library.import_book(seashore, project)
    assert json.loads((project / "headings.json").read_text(encoding="utf-8"))["headings"]
    assert not (project / "headings.json.bak").exists()


def test_a_project_text_in_another_encoding_is_refused_not_a_crash(library, seashore):
    project = state.REPO_ROOT / "projects" / "sea"
    project.mkdir()
    latin = "Un árbol".encode("latin-1")
    (project / "source.txt").write_bytes(latin)
    with pytest.raises(OcrLibraryError, match="split --project sea"):
        flow.setup(str(project), ocr="p7-burgess-seashore-4f")
    assert (project / "source.txt").read_bytes() == latin


def test_a_failed_split_keeps_the_import_and_says_what_to_do(library, tmp_path, monkeypatch):
    from src.house import groups

    monkeypatch.setattr(groups, "GROUPS_FILE", tmp_path / "book_groups.json")
    groups.GROUPS_FILE.write_text(json.dumps({"version": 1, "groups": {
        "sea-life": {"kind": "domain", "about": "", "members": []}}}), encoding="utf-8")
    # Lower-case titles, so no pattern finds them, listed once more in a contents list.
    titles = [f"about the {w} shell" for w in ("first", "second", "third", "fourth", "fifth", "sixth")]
    text = "\n\n".join(titles) + "\n\n" + "\n\n".join(f"{t}\n\n{BODY}" for t in titles)
    make_book(library, "p7-shells", title="Shells", text=text, headings=titles,
              files={"out/report.md": "- Waiting for review (ocrt review): 14.\n"})

    with pytest.raises(ValueError) as err:
        flow.setup(ocr="p7-shells", groups=["sea-life"])

    message = str(err.value)
    assert "run split --project shells" in message
    assert "headings.json was not used" in message and "table of contents" in message
    assert "14 word(s)" in message and "names no author" in message
    projects = state.REPO_ROOT / "projects"
    assert [p.name for p in projects.iterdir()] == ["shells"]
    assert (projects / "shells" / "source.txt").read_text(encoding="utf-8") == text
    saved = json.loads((projects / "shells" / "pipeline_state.json").read_text(encoding="utf-8"))
    assert saved["ocr_source"]["folder"] == "p7-shells"
    assert groups.load_groups()["sea-life"]["members"] == ["shells"]


@pytest.mark.parametrize("rows,errors", [
    (["source.txt | 4 | 1864 | 3.2 (6)"], 6),
    (["source.txt | 4 | 1864 | 3.2 (6)", "collated | 4 | 1864 | 0.5 (1)"], 1),
    (["tesseract | 4 | 1865 | 19.3 (36)"], None),
])
def test_the_proofed_score_is_the_finished_texts_row(library, rows, errors):
    book = make_book(library, "scored", files={
        "out/score-pages.md": "".join(f"| {row} | 0.0 (0) |\n" for row in rows)})
    proofed = ocr_library.readiness(book)["proofed"]
    assert (proofed and proofed["word_errors"]) == errors


def test_broken_records_do_not_stop_the_lookup(library):
    book = make_book(library, "broken-sea", files={"out/completeness.json": "{not json"})
    (book / "project.toml").write_text("[book\ntitle = ", encoding="utf-8")
    match = ocr_library.find("broken sea")["matches"][0]
    assert match["title"] is None and match["readiness"]["incomplete"] is None


# ── the command line ───────────────────────────────────────────────────────

def test_ocr_find_joins_unquoted_words(monkeypatch):
    from scripts import harness

    monkeypatch.setattr(flow, "ocr_find", lambda query: {"query": query})
    args = harness._build_parser().parse_args(["ocr-find", "burgess", "seashore"])
    assert harness._dispatch(args) == {"query": "burgess seashore"}


def test_setup_passes_the_folder_on(monkeypatch):
    from scripts import harness

    seen = {}
    monkeypatch.setattr(flow, "setup", lambda *a, **kw: seen.update(kw) or {})
    harness._dispatch(harness._build_parser().parse_args(["setup", "--ocr", "p7-sea"]))
    assert seen["ocr"] == "p7-sea" and not seen["url"] and not seen["epub"]
