"""Figures added to a book after its text (src/figures.py).

A picture and its captions must land after the same paragraph on both sides,
even where the translation splits that paragraph in two; a batch that cannot
be placed writes nothing; and a remove gives back the text as it was.
Realignment (BERT) and the coded evaluators are stubbed: this is the wiring.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import figures
from src.models import Chunk, ChunkMetadata, ChunkStatus
from src.utils.file_io import load_chunk, save_chunk

C1, C2 = "chapter_01", "chapter_02"
K1, K2 = f"{C1}_chunk_000", f"{C2}_chunk_000"

EN1 = ("CHAPTER I. Peter Goes Visiting.\n\n"
       "Peter hopped along the lane. He met Bully the English Sparrow.\n\n"
       "Then he went home.")
ES1 = ("CAPÍTULO I. Pedrito de visita.\n\n"
       "Pedrito iba saltando por el camino. Se encontró con Bravucón el Gorrión.\n\n"
       "Luego se fue a casa.")
EN2 = ("CHAPTER II. Jenny Wren Arrives.\n\n"
       "\"Hello, Jenny Wren!\" cried Peter. \"When did you come?\"\n\n"
       "Jenny Wren was too busy to answer. Jenny Wren never stops.")
# The translation splits the dialogue paragraph in two, as the dialogue rules do.
ES2 = ("CAPÍTULO II. Llega Lupita Saltapared.\n\n"
       "—¡Hola, Lupita Saltapared! —exclamó Pedrito.\n\n"
       "—¿Cuándo llegaste?\n\n"
       "Lupita Saltapared estaba demasiado ocupada para contestar. Nunca se detiene.")
ROWS = {
    C1: [(0, "CHAPTER I. Peter Goes Visiting.", "CAPÍTULO I. Pedrito de visita."),
         (1, "Peter hopped along the lane.", "Pedrito iba saltando por el camino."),
         (2, "He met Bully the English Sparrow.", "Se encontró con Bravucón el Gorrión."),
         (3, "Then he went home.", "Luego se fue a casa.")],
    C2: [(0, "CHAPTER II. Jenny Wren Arrives.", "CAPÍTULO II. Llega Lupita Saltapared."),
         (1, "\"Hello, Jenny Wren!\" cried Peter.", "—¡Hola, Lupita Saltapared! —exclamó Pedrito."),
         (2, "\"When did you come?\"", "—¿Cuándo llegaste?"),
         (3, "Jenny Wren was too busy to answer.",
          "Lupita Saltapared estaba demasiado ocupada para contestar."),
         (4, "Jenny Wren never stops.", "Nunca se detiene.")],
}


def _chunk(cid: str, chapter: str, en: str, es: str) -> Chunk:
    return Chunk(id=cid, chapter_id=chapter, position=0, source_text=en, translated_text=es,
                 metadata=ChunkMetadata(char_start=0, char_end=len(en), overlap_start=0,
                                        overlap_end=0, paragraph_count=3, word_count=20),
                 status=ChunkStatus.TRANSLATED)


@pytest.fixture
def project(tmp_path):
    proj = tmp_path / "demo"
    (proj / "chunks").mkdir(parents=True)
    (proj / "alignments").mkdir()
    for cid, ch, en, es in ((K1, C1, EN1, ES1), (K2, C2, EN2, ES2)):
        save_chunk(_chunk(cid, ch, en, es), proj / "chunks" / f"{cid}.json")
        rows = [{"es_idx": i, "en": e, "es": s, "chunk_id": cid} for i, e, s in ROWS[ch]]
        (proj / "alignments" / f"{ch}.json").write_text(
            json.dumps({"alignments": rows}, ensure_ascii=False), encoding="utf-8")
    (proj / "source.txt").write_text(EN1 + "\n\n" + EN2 + "\n", encoding="utf-8")
    plates = tmp_path / "ocr" / "out"
    (plates / "plates").mkdir(parents=True)
    (plates / "plates" / "leaf035_1.jpg").write_bytes(b"\xff\xd8jpeg")
    (plates / "plates.json").write_text(json.dumps({"plates": [{
        "name": "leaf035_1", "image": "plates/leaf035_1.jpg", "leaf": 35,
        "captions": [{"text": "JENNY WREN. This is the saucy little House Wren.",
                      "doubtful": False}],
    }]}), encoding="utf-8")
    return proj


@pytest.fixture(autouse=True)
def realign_calls(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr("src.corrections_apply.realign_chapter",
                        lambda project_dir, chapter_id, *a, **k: calls.append(chapter_id))
    monkeypatch.setattr("web_ui.evaluations.evaluate_and_persist_chunk",
                        lambda project_dir, chunk, **kw: {})
    return calls


def _import(project):
    return figures.import_figures(project, project.parent / "ocr" / "out" / "plates.json")


def _translate(project, **extra):
    figures.set_fields(project, [{"id": "leaf035_1", "alt_es": "Lupita Saltapared",
                                  "captions_es": ["LUPITA SALTAPARED. Es el reyezuelo."],
                                  **extra}])


@pytest.mark.parametrize("caption,terms", [
    ("BULLY THE ENGLISH SPARROW, the common sparrow.", ("Bully", "English Sparrow")),
    ("JENNY WREN. This is the saucy little House Wren.", ("Jenny Wren", None)),
    ("THE MALE COWBIRD. You may know him.", (None, "Male Cowbird")),
    ("KING EAGLE, the bald or whiteheaded Eagle.", ("King Eagle", None)),
    ("He is dressed in black.", (None, None)),
])
def test_a_caption_names_its_subject(caption, terms):
    assert figures.bird_terms(caption) == terms


def test_import_places_a_figure_in_the_chapter_its_heading_names(project):
    out = _import(project)
    assert out["added"] == ["leaf035_1"] and not out["unplaced"]
    fig = figures.load_plan(project)["figures"][0]
    # Chapter I never names Jenny Wren; Chapter II's heading does.
    assert fig["chapter_id"] == C2
    assert fig["anchor_en"].startswith('"Hello, Jenny Wren!"')
    assert fig["status"] == "draft" and fig["image"] == "images/plate_leaf035_1.jpg"


def test_a_figure_cannot_be_approved_before_its_spanish_caption(project):
    _import(project)
    out = figures.set_fields(project, [{"id": "leaf035_1", "status": "approved"}])
    assert out["refused"] and not out["changed"]


def test_the_spanish_side_lands_after_the_whole_split_paragraph(project):
    _import(project)
    _translate(project)
    p = figures.plan_insert(project, figures.load_plan(project)["figures"][0])
    assert p["ok"], p
    # The English paragraph is one; its Spanish is two. The figure goes after both.
    assert p["es_context"] == "—¿Cuándo llegaste?"
    assert p["en_insert"].startswith("[IMAGE:images/plate_leaf035_1.jpg:Jenny Wren]\n\n[CAPTION] JENNY")


def test_apply_inserts_on_both_sides_and_in_the_source(project, realign_calls):
    _import(project)
    _translate(project, status="approved")
    out = figures.apply(project)
    assert out["status"] == "ok" and out["inserted"] == ["leaf035_1"], out
    chunk = load_chunk(project / "chunks" / f"{K2}.json")
    block_en = ("[IMAGE:images/plate_leaf035_1.jpg:Jenny Wren]\n\n"
                "[CAPTION] JENNY WREN. This is the saucy little House Wren.")
    block_es = ("[IMAGE:images/plate_leaf035_1.jpg:Lupita Saltapared]\n\n"
                "[CAPTION] LUPITA SALTAPARED. Es el reyezuelo.")
    assert f'come?"\n\n{block_en}\n\nJenny Wren was too busy' in chunk.source_text
    assert f"—¿Cuándo llegaste?\n\n{block_es}\n\nLupita Saltapared estaba" in chunk.translated_text
    assert block_en in (project / "source.txt").read_text(encoding="utf-8")
    assert (project / "images" / "plate_leaf035_1.jpg").read_bytes() == b"\xff\xd8jpeg"
    assert list((project / ".chunk_edits" / C2 / K2).glob("*.json"))
    assert realign_calls == [C2]
    assert figures.load_plan(project)["figures"][0]["status"] == "inserted"
    # Again: nothing approved is left, and the inserted one is not inserted twice.
    assert figures.apply(project)["planned"] == []


def test_a_figure_that_cannot_be_placed_stops_the_batch(project):
    _import(project)
    _translate(project, status="approved")
    figures.set_fields(project, [{"id": "leaf035_1", "anchor_en": "No paragraph opens so"}])
    out = figures.apply(project)
    assert out["status"] == "error" and out["refused"][0]["id"] == "leaf035_1"
    assert load_chunk(project / "chunks" / f"{K2}.json").translated_text == ES2
    assert not (project / "images").exists()


def test_a_dry_run_writes_nothing(project):
    _import(project)
    _translate(project, status="approved")
    out = figures.apply(project, dry_run=True)
    assert out["planned"][0]["chunk_id"] == K2
    assert load_chunk(project / "chunks" / f"{K2}.json").source_text == EN2


def test_remove_gives_the_text_back(project):
    _import(project)
    _translate(project, status="approved")
    figures.apply(project)
    out = figures.remove(project, ["leaf035_1"])
    assert out["removed"] == ["leaf035_1"]
    chunk = load_chunk(project / "chunks" / f"{K2}.json")
    assert chunk.source_text == EN2 and chunk.translated_text == ES2
    assert (project / "source.txt").read_text(encoding="utf-8") == EN1 + "\n\n" + EN2 + "\n"
    assert not (project / "images" / "plate_leaf035_1.jpg").exists()
    assert figures.load_plan(project)["figures"][0]["status"] == "draft"


def test_a_reimport_keeps_the_translation_and_place(project):
    _import(project)
    _translate(project)
    figures.set_fields(project, [{"id": "leaf035_1", "anchor_en": "Jenny Wren was too busy"}])
    out = _import(project)
    assert out["refreshed"] == ["leaf035_1"] and not out["added"]
    fig = figures.load_plan(project)["figures"][0]
    assert fig["captions_es"] == ["LUPITA SALTAPARED. Es el reyezuelo."]
    assert fig["anchor_en"] == "Jenny Wren was too busy"


# ── review fixes (ship-lite 2026-11-24) ─────────────────────────────────────


def test_a_failed_picture_copy_writes_no_text(project, monkeypatch):
    _import(project)
    _translate(project, status="approved")

    def boom(source, target):
        raise OSError("disk gone")
    monkeypatch.setattr("src.image_pass.apply.copy_atomic", boom)
    out = figures.apply(project)
    assert out["status"] == "error" and "no text was written" in out["error"]
    chunk = load_chunk(project / "chunks" / f"{K2}.json")
    assert chunk.source_text == EN2 and chunk.translated_text == ES2
    assert (project / "source.txt").read_text(encoding="utf-8") == EN1 + "\n\n" + EN2 + "\n"
    assert figures.load_plan(project)["figures"][0]["status"] == "approved"


def test_a_dry_run_refuses_an_anchor_doubled_in_source_txt(project):
    _import(project)
    _translate(project, status="approved")
    # Unique in the chunks, but source.txt carries the paragraph twice.
    (project / "source.txt").write_text(
        EN1 + "\n\n" + EN2 + "\n\n\"Hello, Jenny Wren!\" cried Peter. \"When did you come?\"\n",
        encoding="utf-8")
    out = figures.apply(project, dry_run=True)
    assert out["planned"] == []
    assert out["refused"][0]["id"] == "leaf035_1"
    assert "source.txt" in out["refused"][0]["why"]


def test_a_stale_alignment_is_refused(project):
    import os
    _import(project)
    _translate(project)
    align = project / "alignments" / f"{C2}.json"
    chunk = project / "chunks" / f"{K2}.json"
    later = align.stat().st_mtime + 60
    os.utime(chunk, (later, later))
    p = figures.plan_insert(project, figures.load_plan(project)["figures"][0])
    assert not p["ok"] and "harness align" in p["why"]


def test_a_later_chunk_s_first_paragraph_is_a_place(project):
    c3 = "chapter_03"
    save_chunk(_chunk(f"{c3}_chunk_000", c3, "CHAPTER III. Up the Hill.\n\nPeter climbed.", "x"),
               project / "chunks" / f"{c3}_chunk_000.json")
    save_chunk(_chunk(f"{c3}_chunk_001", c3, "Sammy Jay screamed at him.\n\nPeter ran.", "y"),
               project / "chunks" / f"{c3}_chunk_001.json")
    anchors = [p["anchor"] for p in figures.paragraphs(project, c3)]
    assert anchors.pop() == figures.HEADING_ANCHOR  # the place under the title, offered last
    assert "CHAPTER III. Up the Hill." not in anchors
    assert anchors == ["Peter climbed.", "Sammy Jay screamed at him.", "Peter ran."]
    place = figures.suggest_place(project, ["SAMMY JAY. A noisy fellow."])
    assert place["chapter_id"] == c3 and place["chunk_id"] == f"{c3}_chunk_001"
    assert place["anchor_en"] == "Sammy Jay screamed at him."


def test_remove_refuses_a_figure_that_is_not_inserted(project):
    _import(project)
    _translate(project, status="approved")
    out = figures.remove(project, ["leaf035_1"])
    assert out["status"] == "error" and "not inserted" in out["error"]
    assert figures.load_plan(project)["figures"][0]["status"] == "approved"


def test_remove_reports_a_failed_realign_as_partial(project, monkeypatch):
    _import(project)
    _translate(project, status="approved")
    assert figures.apply(project)["status"] == "ok"

    def fail(project_dir, chapter_id, *a, **k):
        raise RuntimeError("aligner down")
    monkeypatch.setattr("src.corrections_apply.realign_chapter", fail)
    out = figures.remove(project, ["leaf035_1"])
    assert out["status"] == "partial" and out["realign_errors"][0]["chapter_id"] == C2
    assert load_chunk(project / "chunks" / f"{K2}.json").translated_text == ES2


def test_an_alt_text_newline_keeps_the_image_block_on_one_line():
    fig = {"image": "images/plate_x.jpg", "alt_es": "Lupita\nSaltapared: la reina",
           "captions_es": ["UNO."]}
    block = figures._figure_block(fig, "es")
    first = block.split("\n\n")[0]
    assert first == "[IMAGE:images/plate_x.jpg:Lupita Saltapared - la reina]"
    assert figures._IMAGE_RE.match(first)


# ── placement tiers (pictures from scans) ──────────────────────────────────


def _book(*chapters):
    """``chapters_en``-shaped input: [(chapter_id, [(chunk_id, text)])]."""
    return [(cid, [(f"{cid}_chunk_000", text)]) for cid, text in chapters]


BOOK = _book(
    ("chapter_01", "CHAPTER I.\n\nMiss Polly entered her kitchen.\n\nNancy was washing dishes."),
    ("chapter_03", "CHAPTER III.\n\nNancy went to the station alone.\n\n"
                   "\"Are you Miss—Pollyanna?\" she faltered. The next moment she was hugged.\n\n"
                   "They drove home in the buggy, talking all the way up the long hill road."),
)


def test_a_caption_that_quotes_the_text_places_its_figure():
    place = figures.place_by_caption(BOOK, ["“‘Are you Miss—Pollyanna?’ she faltered.”"])
    assert place["how"] == "caption" and place["chapter_id"] == "chapter_03"
    assert place["anchor_en"].startswith('"Are you Miss')


def test_a_caption_found_nowhere_places_nothing():
    assert figures.place_by_caption(BOOK, ["A view of the village green."]) == {}


def test_the_facing_page_text_places_a_figure_after_its_last_paragraph():
    facing = ("Nancy went to the station alone. \"Are you Miss—Pollyanna?\" she faltered. "
              "The next moment she was hugged. They drove home in the buggy, talking all "
              "the way up the long hill road.")
    place = figures.place_by_facing_text(BOOK, facing)
    assert place["how"] == "facing_page" and place["chapter_id"] == "chapter_03"
    assert place["anchor_en"].startswith("They drove home")


GIANT = _book(
    ("chapter_01", "I.\n\nBuffy-Bob and Tricksey-Wee lived at the edge of a forest.\n\n"
                   "The giant caught up the broom and set it down again. At length the giant said\u2060\u2014\n\n"
                   "\u201cI don\u2019t feel quite comfortable about that heart of mine.\u201d\n\n"
                   "All this time Buffy-Bob and Tricksey-Wee were listening with long ears."),
    ("chapter_04", "IV.\n\nAbout six of the wisest spiders came back, looking down on the "
                   "children; it was rather horrible.\n\nThey were sent on their way."),
)


def test_a_caption_matching_only_on_names_places_nothing():
    """Buffy-Bob and Tricksey-Wee share 60% of the caption's runs with the
    chapter I paragraph, but only by their names and an "and"."""
    assert figures.place_by_caption(GIANT, ["Buffy-Bob and Tricksey-Wee receive visitors"]) == {}


def test_a_caption_that_is_only_names_is_not_placed_by_its_phrase():
    assert figures.place_by_caption(GIANT, ["Buffy-Bob and Tricksey-Wee"]) == {}


def test_a_shared_word_that_is_not_a_name_still_places():
    place = figures.place_by_caption(GIANT, ["Buffy-Bob and Tricksey-Wee were listening"])
    assert place["chapter_id"] == "chapter_01" and place["anchor_en"].startswith("All this time")


def test_a_place_after_a_lead_in_moves_past_what_it_introduces():
    place = {"chapter_id": "chapter_01", "chunk_id": "chapter_01_chunk_000",
             "anchor_en": figures._anchor_of("The giant caught up the broom"), "how": "facing_page"}
    moved = figures.past_lead_in(GIANT, place)
    assert moved["anchor_en"].startswith('"I don\'t feel')
    assert moved["moved_from"] == place["anchor_en"] and moved["how"] == "facing_page"


def test_a_place_after_an_ordinary_paragraph_stays():
    place = figures.place_by_caption(GIANT, ["Buffy-Bob and Tricksey-Wee were listening"])
    assert figures.past_lead_in(GIANT, place) == place


def test_the_facing_page_place_does_not_split_a_lead_in(tmp_path):
    facing = ("The giant caught up the broom and set it down again. At length the giant said")
    place = figures.suggest_place(tmp_path, ["Giant Thunderthump"], GIANT, facing_text=facing)
    assert place["how"] == "facing_page" and place["anchor_en"].startswith('"I don\'t feel')


def test_suggest_place_falls_back_to_the_subject(project):
    place = figures.suggest_place(project, ["JENNY WREN. This is the saucy little House Wren."])
    assert place["how"] == "subject" and place["chapter_id"] == C2


def test_the_spanish_side_of_a_refrain_follows_its_own_occurrence(tmp_path):
    """A sentence that recurs ("Dee, dee, dee!") must not pull the Spanish figure
    after a later paragraph: rows are placed by position, not by content."""
    proj = tmp_path / "refrain"
    (proj / "chunks").mkdir(parents=True)
    (proj / "alignments").mkdir()
    en = ("CHAPTER I. Tommy.\n\n"
          "\"Dee, dee, dee!\" sang Tommy. He was happy.\n\n"
          "Peter listened.\n\n"
          "\"Dee, dee, dee!\" sang Tommy again.")
    es = ("CAPÍTULO I. Tomasito.\n\n"
          "—¡Di, di, di! —cantó Tomasito. Estaba feliz.\n\n"
          "Pedrito escuchó.\n\n"
          "—¡Di, di, di! —cantó otra vez Tomasito.")
    cid = "chapter_01_chunk_000"
    save_chunk(_chunk(cid, C1, en, es), proj / "chunks" / f"{cid}.json")
    rows = [(0, "CHAPTER I. Tommy.", "CAPÍTULO I. Tomasito."),
            (1, "\"Dee, dee, dee!\" sang Tommy.", "—¡Di, di, di! —cantó Tomasito."),
            (2, "He was happy.", "Estaba feliz."),
            (3, "Peter listened.", "Pedrito escuchó."),
            (4, "\"Dee, dee, dee!\"", "—¡Di, di, di!"),
            (5, "sang Tommy again.", "—cantó otra vez Tomasito.")]
    (proj / "alignments" / f"{C1}.json").write_text(json.dumps({"alignments": [
        {"es_idx": i, "en_idx": i, "en": e, "es": s, "chunk_id": cid} for i, e, s in rows]},
        ensure_ascii=False), encoding="utf-8")
    pic = tmp_path / "p.png"
    pic.write_bytes(b"\x89PNG")
    fig = {"id": "tommy", "src": str(pic), "image": "images/plate_tommy.png",
           "chapter_id": C1, "anchor_en": '"Dee, dee, dee!" sang Tommy. He was happy.',
           "captions_en": [], "captions_es": [], "status": "approved"}
    p = figures.plan_insert(proj, fig)
    assert p["ok"], p
    assert p["es_context"] == "—¡Di, di, di! —cantó Tomasito. Estaba feliz."


def test_a_png_plate_keeps_its_extension(project, tmp_path):
    src = tmp_path / "plates" / "owl.png"
    src.parent.mkdir()
    src.write_bytes(b"\x89PNG")
    plates = tmp_path / "plates.json"
    plates.write_text(json.dumps({"plates": [{"name": "owl", "image": "plates/owl.png",
                                              "captions": ["JENNY WREN. A wren."]}]}),
                      encoding="utf-8")
    figures.import_figures(project, plates)
    fig = next(f for f in figures.load_plan(project)["figures"] if f["id"] == "owl")
    assert fig["image"] == "images/plate_owl.png"


def _headpiece(project, chapter=C2, **extra):
    """An uncaptioned picture in the plan, placed under its chapter's title."""
    src = project / "headpiece.png"
    src.write_bytes(b"png")
    plates = project / "plates.json"
    plates.write_text(json.dumps([{"name": "head", "image": "headpiece.png", "captions": []}]),
                      encoding="utf-8")
    assert figures.import_figures(project, plates)["unplaced"] == ["head"]
    out = figures.set_fields(project, [{
        "id": "head", "chapter_id": chapter, "anchor_en": figures.HEADING_ANCHOR,
        "alt_en": "Cats", "alt_es": "Gatos", "status": "approved", **extra}])
    assert out["refused"] == []


def test_a_headpiece_goes_under_the_title_and_comes_out_again(project, realign_calls):
    title = "CHAPTER II. Jenny Wren Arrives."
    # The contents list carries the title too, and a paragraph opens with it.
    source = f"Contents\n\n{title}\n\n16\n\n{EN1}\n\n{EN2}\n\n{title} So it was called.\n"
    (project / "source.txt").write_text(source, encoding="utf-8")
    _headpiece(project)
    out = figures.apply(project)
    assert out["status"] == "ok" and out["inserted"] == ["head"]
    chunk = load_chunk(project / "chunks" / f"{K2}.json")
    assert chunk.source_text == EN2.replace(
        title, f"{title}\n\n[IMAGE:images/plate_head.png:Cats]")
    assert chunk.translated_text == ES2.replace(
        "Saltapared.\n\n", "Saltapared.\n\n[IMAGE:images/plate_head.png:Gatos]\n\n", 1)
    assert "[CAPTION]" not in chunk.translated_text
    assert (project / "source.txt").read_text(encoding="utf-8") == source.replace(
        EN2, EN2.replace(title, f"{title}\n\n[IMAGE:images/plate_head.png:Cats]"))
    assert realign_calls == [C2]

    assert figures.remove(project, ["head"])["status"] == "ok"
    assert load_chunk(project / "chunks" / f"{K2}.json").translated_text == ES2
    assert (project / "source.txt").read_text(encoding="utf-8") == source


def test_a_headpiece_whose_title_source_txt_lacks_is_refused(project):
    (project / "source.txt").write_text(EN1, encoding="utf-8")
    _headpiece(project)
    out = figures.apply(project)
    assert out["status"] == "error" and "source.txt" in out["refused"][0]["why"]
    assert load_chunk(project / "chunks" / f"{K2}.json").source_text == EN2


def test_a_chapter_keeps_its_name_when_a_picture_opens_it(project):
    chunk = load_chunk(project / "chunks" / f"{K1}.json")
    chunk.source_text = "[IMAGE:images/a.png:Cats]\n\n" + EN1
    save_chunk(chunk, project / "chunks" / f"{K1}.json")
    assert figures.chapter_list(project)[0]["heading"] == "CHAPTER I. Peter Goes Visiting."


# ── under the title: how real books write their titles ─────────────────────


def _title_book(project, en, es, source, figs, later=()):
    """Chapter II rewritten as *en*/*es* (plus *later* chunks), with uncaptioned
    pictures *figs* (``{id: anchor}``) approved in it."""
    c = load_chunk(project / "chunks" / f"{K2}.json")
    c.source_text, c.translated_text = en, es
    save_chunk(c, project / "chunks" / f"{K2}.json")
    for n, (e, s) in enumerate(later, 1):
        cid = f"{C2}_chunk_{n:03d}"
        chunk = _chunk(cid, C2, e, s)
        chunk.position = n
        save_chunk(chunk, project / "chunks" / f"{cid}.json")
    _align(project, en, es)
    (project / "source.txt").write_text(source, encoding="utf-8")
    (project / "p.png").write_bytes(b"png")
    figures.save_plan(project, {"version": 1, "figures": [
        {"id": i, "src": str(project / "p.png"), "image": f"images/plate_{i}.png",
         "captions_en": [], "captions_es": [], "chapter_id": C2, "anchor_en": anchor,
         "status": "approved"} for i, anchor in figs.items()]})


def _align(project, en, es):
    rows = [{"es_idx": i, "en_idx": i, "en": e, "es": s, "chunk_id": K2}
            for i, (e, s) in enumerate(zip(en.split("\n\n"), es.split("\n\n")))]
    (project / "alignments" / f"{C2}.json").write_text(
        json.dumps({"alignments": rows}, ensure_ascii=False), encoding="utf-8")


def _texts(project):
    c = load_chunk(project / "chunks" / f"{K2}.json")
    return c.source_text, c.translated_text, (project / "source.txt").read_text(encoding="utf-8")


def _img(fid):
    return f"[IMAGE:images/plate_{fid}.png]\n\n"


H = figures.HEADING_ANCHOR


def test_a_title_the_splitter_rewrote_is_found_in_source_txt(project):
    en, es = "Chapter III\nPADDY WORKS\n\nIt was dawn.", "Capítulo III\n\nPaco trabaja\n\nAmanecía."
    source = "III\n\nPADDY WORKS.\n\nIt was dawn.\n"
    _title_book(project, en, es, source, {"a": H})
    assert figures.apply(project)["status"] == "ok"
    assert _texts(project) == (en.replace("It was", _img("a") + "It was"),
                               es.replace("Amanecía", _img("a") + "Amanecía"),
                               source.replace("It was", _img("a") + "It was"))
    assert figures.remove(project, ["a"])["status"] == "ok"
    assert _texts(project) == (en, es, source)


def test_a_number_and_its_name_are_one_title(project):
    en = "CHAPTER I\n\nWHO IS IT?\n\nIt was dawn."
    es = "CAPÍTULO I\n\n¿Quién es?\n\nAmanecía."
    contents = "Contents\n\nCHAPTER I\n\nWHO IS IT?\n\nCHAPTER II\n\n"
    _title_book(project, en, es, contents + en, {"a": H})
    assert figures.chapter_list(project)[1]["heading"] == "CHAPTER I\nWHO IS IT?"
    assert [p["anchor"] for p in figures.paragraphs(project, C2)] == ["It was dawn.", H]
    assert figures.apply(project)["status"] == "ok"
    got_en, got_es, source = _texts(project)
    assert got_en == en.replace("It was", _img("a") + "It was")
    assert got_es == es.replace("Amanecía", _img("a") + "Amanecía")
    assert source == contents + got_en


@pytest.mark.parametrize("en_body,es_body", [
    ("It was dawn.", "Amanecía"),  # the Spanish has no full stop: still not a name
    ('"Now, Humphrey, what do you propose to do?"', "—Y ahora, Humphrey, ¿qué propones?"),
])
def test_a_first_paragraph_under_a_bare_number_is_not_its_name(project, en_body, es_body):
    en, es = f"Chapter I\n\n{en_body}", f"Capítulo I\n\n{es_body}"
    _title_book(project, en, es, en.replace("Chapter I", "CHAPTER I."), {"a": H})
    assert figures.apply(project)["status"] == "ok"
    assert _texts(project) == (f"Chapter I\n\n{_img('a')}{en_body}",
                               f"Capítulo I\n\n{_img('a')}{es_body}",
                               f"CHAPTER I.\n\n{_img('a')}{en_body}")


@pytest.mark.parametrize("anchor", [H, "It was dawn."])
@pytest.mark.parametrize("batches", [[["a", "b"]], [["a"], ["b"]]])
def test_pictures_in_one_place_keep_the_plan_s_order(project, anchor, batches):
    en, es = "THE CAT\n\nIt was dawn.\n\nHe ran.", "EL GATO\n\nAmanecía.\n\nCorrió."
    _title_book(project, en, es, en, {"a": anchor, "b": anchor})
    for ids in batches:
        assert figures.apply(project, ids)["status"] == "ok"
        _align(project, en, es)  # the realign is stubbed; it would write this file
    pics = _img("a") + _img("b")
    after = ("It was", "Amanecía") if anchor == H else ("He ran", "Corrió")
    got_en, got_es, source = _texts(project)
    assert got_en == source == en.replace(after[0], pics + after[0])
    assert got_es == es.replace(after[1], pics + after[1])


def test_the_board_shows_a_place_source_txt_does_not_have(project):
    en, es = "THE CAT\n\nIt was dawn.", "EL GATO\n\nAmanecía."
    _title_book(project, en, es, "Something else.\n", {"a": H, "b": "It was dawn."})
    rows = figures.board_state(project)["figures"]
    assert all("source.txt" in r["problem"] and "preview" not in r for r in rows)
    (project / "source.txt").write_text(en, encoding="utf-8")
    rows = figures.board_state(project)["figures"]
    assert all("problem" not in r for r in rows)
    assert rows[0]["preview"] == {"en_context": "THE CAT", "es_context": "EL GATO"}


def test_a_title_alone_in_its_chunk_is_placed_by_the_next_chunk(project):
    _title_book(project, "PREFACE", "PREFACIO", "PREFACE\n\nIt was dawn.\n", {"a": H},
                later=[("It was dawn.", "Amanecía.")])
    assert figures.apply(project)["status"] == "ok"
    pic = _img("a").strip()
    assert _texts(project) == (f"PREFACE\n\n{pic}", f"PREFACIO\n\n{pic}",
                               f"PREFACE\n\n{pic}\n\nIt was dawn.\n")


def test_a_poem_right_under_the_title_is_text(project):
    en, es = "A POEM\n\n[QUOTE] Roses", "UN POEMA\n\n[QUOTE] Rosas"
    _title_book(project, en, es, en, {"a": H})
    assert figures.apply(project)["status"] == "ok"
    assert _texts(project) == (f"A POEM\n\n{_img('a')}[QUOTE] Roses",
                               f"UN POEMA\n\n{_img('a')}[QUOTE] Rosas",
                               f"A POEM\n\n{_img('a')}[QUOTE] Roses")


def test_the_title_is_no_paragraph_when_a_picture_opens_the_chapter(project):
    en = "[IMAGE:images/x.png]\n\n[CAPTION] Cats\n\nTHE CAT\n\nIt was dawn."
    _title_book(project, en, en, en, {})
    assert [p["anchor"] for p in figures.paragraphs(project, C2)] == ["It was dawn.", H]


def test_a_title_that_opens_with_a_bracket_is_still_the_title(project):
    en, es = "[1] THE CAT\n\nIt was dawn.", "[1] EL GATO\n\nAmanecía."
    _title_book(project, en, es, en, {"a": H})
    assert figures.apply(project)["status"] == "ok"
    assert _texts(project)[0] == f"[1] THE CAT\n\n{_img('a')}It was dawn."
