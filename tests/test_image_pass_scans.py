"""Pictures from scans (src/image_pass/scans): finding a plate on its page,
cutting it upright, ranking two scans of it, the public-domain rule, the
Archive's URLs and lists, and the commands end to end against a fake Archive.
No network: every fetch is served from synthetic pages."""

import io
import json
import sys
from datetime import date
from pathlib import Path
from urllib.parse import unquote

import numpy as np
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import figures
from src.image_pass import scans as sc
from src.image_pass.scans import captions, cut, pipeline, quality
from src.image_pass.scans.sources import ia
from src.models import Chunk, ChunkMetadata, ChunkStatus
from src.utils.file_io import save_chunk

# ── synthetic pages ─────────────────────────────────────────────────────────

FRAME = (300, 400, 1500, 2200)  # x0, y0, x1, y1 on a 1800 x 2600 page


def _picture(w: int, h: int, seed: int = 1) -> np.ndarray:
    """A halftone-ish picture with a dark block top-left (to tell its way up)."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w]
    pic = 90 + 80 * np.sin(xx / 37.0) * np.cos(yy / 53.0) + rng.normal(0, 6, (h, w))
    pic[: h // 5, : w // 5] = 25
    return np.clip(pic, 30, 200)


def page(frame=FRAME, size=(1800, 2600), backdrop=80, sideways=False, blank=False,
         seed: int = 1, scale: float = 1.0) -> Image.Image:
    w, h = size
    a = np.full((h, w), 232.0)
    if not blank:
        x0, y0, x1, y1 = frame
        if sideways:  # printed turned: the picture's top at the page's left
            pic = np.rot90(_picture(y1 - y0, x1 - x0, seed), 1)
        else:
            pic = _picture(x1 - x0, y1 - y0, seed)
        a[y0:y1, x0:x1] = pic
        for t in range(4):  # the printed frame line
            a[y0 - 10 - t, x0 - 10:x1 + 10] = 20
            a[y1 + 10 + t, x0 - 10:x1 + 10] = 20
            a[y0 - 10:y1 + 10, x0 - 10 - t] = 20
            a[y0 - 10:y1 + 14, x1 + 10 + t] = 20
    a[:backdrop, :] = 5
    a[-backdrop:, :] = 5
    a[:, :backdrop] = 5
    a[:, -backdrop:] = 5
    rgb = np.stack([a, a, np.clip(a - 18, 0, 255)], axis=2)  # yellowed paper
    image = Image.fromarray(rgb.astype(np.uint8), "RGB")
    if scale != 1.0:
        image = image.resize((round(w * scale), round(h * scale)), Image.Resampling.LANCZOS)
    return image


def jpeg(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def _gray(image):
    return np.asarray(image.convert("L"), dtype=np.float32)


# ── finding and cutting ─────────────────────────────────────────────────────


def test_longest_run_bridges_small_gaps():
    mask = [0, 1, 1, 0, 1, 1, 1, 0, 0, 0, 1, 1, 1, 1, 0]
    assert cut.longest_run([bool(v) for v in mask], gap=1) == (1, 6)
    assert cut.longest_run([False, False], gap=1) == (0, 0)


def test_autobox_finds_the_picture_inside_the_backdrop():
    box = cut.autobox(_gray(page()))
    assert box is not None
    x0, y0, x1, y1 = box
    fx0, fy0, fx1, fy1 = FRAME
    assert abs(x0 - fx0) < 30 and abs(y0 - fy0) < 30
    assert abs(x1 - fx1) < 30 and abs(y1 - fy1) < 30


def test_snap_moves_each_edge_to_the_printed_frame():
    gray = _gray(page())
    snapped = cut.snap(gray, cut.autobox(gray))
    fx0, fy0, fx1, fy1 = FRAME
    assert fx0 - 14 <= snapped[0] <= fx0 - 9
    assert fy0 - 14 <= snapped[1] <= fy0 - 9
    assert fx1 + 9 <= snapped[2] <= fx1 + 14
    assert fy1 + 9 <= snapped[3] <= fy1 + 14


def test_a_blank_page_has_no_picture():
    assert cut.autobox(_gray(page(blank=True))) is None


def test_a_sideways_plate_is_cut_upright_and_toned_grey(tmp_path):
    p = tmp_path / "leaf.jpg"
    page(sideways=True).save(p, quality=95)
    out = cut.cut(p, rotate="cw", max_width=600, quality=80,
                  out_book=tmp_path / "b.jpg", out_full=tmp_path / "f.jpg")
    assert out["tone"] == "gray" and out["rotate"] == "cw"
    w, h = out["full_size"]
    assert w > h  # the picture is wider than tall once turned back
    upright = np.asarray(Image.open(tmp_path / "f.jpg").convert("L"), dtype=np.float32)
    # the dark block is back at the top-left
    hh, ww = upright.shape
    assert upright[20: hh // 6, 20: ww // 6].mean() < upright[hh // 2:, ww // 2:].mean() - 40
    assert out["book_size"][0] == 600
    assert Image.open(tmp_path / "b.jpg").mode == "L"


def test_a_hand_box_wins_over_the_found_one(tmp_path):
    p = tmp_path / "leaf.jpg"
    page().save(p, quality=95)
    out = cut.cut(p, box=[500, 600, 900, 1000], snap_edges=False, max_width=1000,
                  out_book=tmp_path / "b.jpg", out_full=tmp_path / "f.jpg")
    assert out["box_from"] == "hand" and out["snapped"] == [500, 600, 900, 1000]
    assert out["full_size"] == [400, 400]


def test_a_big_reduction_is_softened_first(monkeypatch):
    from PIL import ImageFilter

    calls = []
    real = ImageFilter.GaussianBlur

    def spy(radius=2):
        calls.append(radius)
        return real(radius)

    monkeypatch.setattr(ImageFilter, "GaussianBlur", spy)
    cut.shrink(Image.new("L", (3000, 1000), 128), 1000)  # x3: softened
    cut.shrink(Image.new("L", (1400, 1000), 128), 1000)  # x1.4: not
    assert calls == [pytest.approx(1.05)]


def test_colour_is_told_from_one_hue():
    sepia = Image.new("RGB", (200, 200), (150, 110, 60))
    assert not cut.is_color(sepia)
    a = np.zeros((200, 200, 3), dtype=np.uint8)
    a[:100, :, 0], a[100:, :, 2], a[:, :100, 1] = 200, 200, 180
    assert cut.is_color(Image.fromarray(a, "RGB"))


def test_the_larger_cleaner_scan_ranks_first(tmp_path):
    big, small = tmp_path / "big.jpg", tmp_path / "small.jpg"
    Image.fromarray(_picture(1600, 2400).astype(np.uint8)).save(big, quality=92)
    noisy = _picture(800, 1200) + np.random.default_rng(3).normal(0, 25, (1200, 800))
    Image.fromarray(np.clip(noisy, 0, 255).astype(np.uint8)).save(small, quality=92)
    q = {"a": quality.measure(small), "b": quality.measure(big)}
    assert q["b"]["long_side"] == 2400
    assert quality.rank(q) == ["b", "a"]


# ── the public-domain rule ──────────────────────────────────────────────────


def test_a_printing_before_the_cutoff_is_public_domain():
    today = date(2026, 12, 18)
    assert sc.pd_cutoff(today) == 1931
    assert sc.public_domain(1914, today=today)[0] is True
    assert sc.public_domain(1930, today=today)[0] is True
    assert sc.public_domain(1931, today=today)[0] is False
    # a later printing of pictures first published in 1913
    ok, why = sc.public_domain(1940, first_year=1913, today=today)
    assert ok is True and "1913" in why
    assert sc.public_domain(None, today=today)[0] is None


def test_year_of_reads_messy_dates():
    assert sc.year_of("1914-01-01") == 1914
    assert sc.year_of("[c1913]") == 1913
    assert sc.year_of("n.d.") is None


# ── the Archive ─────────────────────────────────────────────────────────────


def test_a_leaf_url_quotes_a_zip_name_with_spaces():
    url = ia.leaf_url("grandfatherfrog", "Grandfather Frog (1922)_jp2.zip", 35, 3)
    assert url.startswith("https://archive.org/download/grandfatherfrog/Grandfather%20Frog%20%281922%29_jp2.zip/")
    assert unquote(url.split("_jp2.zip/")[1]).startswith("Grandfather Frog (1922)_jp2/Grandfather Frog (1922)_0035.jp2")
    assert url.endswith("?ext=jpg&reduce=3")


def test_the_page_image_zip_is_the_derivative():
    files = [{"name": "x_orig_jp2.tar"}, {"name": "x_jp2.tar"}, {"name": "x_jp2.zip"},
             {"name": "sub/y_jp2.zip"}]
    assert ia.zip_name("x", files) == "x_jp2.zip"
    assert ia.zip_name("x", [{"name": "x.pdf"}]) is None


def test_candidate_leaves_are_the_unnumbered_ones_from_near_page_one():
    numbers = ([{"leaf": n, "number": ""} for n in range(1, 16)]  # covers, front matter
               + [{"leaf": 16, "number": "1"}, {"leaf": 17, "number": "2"},
                  {"leaf": 18, "number": ""}, {"leaf": 19, "number": ""},
                  {"leaf": 20, "number": "3"}])
    rows = ia.candidate_leaves(numbers, {18: 0, 19: 300})
    leaves = [r["leaf"] for r in rows]
    assert leaves[0] == 4 and 1 not in leaves  # 12 leaves before page 1 are kept
    plate = next(r for r in rows if r["leaf"] == 18)
    assert plate["after"] == "2" and plate["words"] == 0


def _run_with_a_numbered_plate():
    """dealingswithfair00macd: the page map numbers straight through a plate and
    its blank back (leaves 7 and 8 called pp. 7 and 8); the real p. 7 is leaf 9."""
    numbers = [{"leaf": n, "number": str(n)} for n in range(1, 13)]
    text = "\n".join(["word"] * 60)
    pages = [f"HEAD\n{n}\n{text}" for n in range(0, 13)]  # one per image, from 0
    pages[7] = "THE LORD CHAMBERLAIN MAKES A SUGGESTION\n"
    pages[8] = "I\n"
    for leaf in range(9, 13):
        pages[leaf] = f"HEAD\n{leaf - 2}\n{text}"
    return numbers, pages


def test_a_plate_the_page_map_numbered_is_still_a_candidate():
    numbers, pages = _run_with_a_numbered_plate()
    missed = ia.misnumbered_leaves(numbers, pages)
    assert missed == {7, 8}  # the plate and its blank back; text pages stay numbered
    rows = ia.candidate_leaves(numbers, ia.words_by_leaf(numbers, pages), missed)
    plate = next(r for r in rows if r["leaf"] == 7)
    assert plate["numbered_as"] == "7" and plate["after"] == "6" and plate["words"] == 6
    assert next(r for r in rows if r["leaf"] == 8)["after"] == "6"
    assert [r["leaf"] for r in rows] == [7, 8]
    # without the OCR nothing is second-guessed
    assert ia.misnumbered_leaves(numbers, []) == set()


def test_the_facing_page_is_the_leaf_that_shows_its_number():
    numbers, pages = _run_with_a_numbered_plate()
    assert ia.facing_text(numbers, pages, "7").startswith("HEAD\n7\n")
    assert ia.facing_text(numbers, pages, "6").startswith("HEAD\n6\n")


def test_the_ocr_is_lined_up_by_the_printed_numbers():
    numbers = [{"leaf": n, "number": str(n - 2) if n > 2 else ""} for n in range(1, 12)]
    # one OCR page per image, from image 0: page n is at index leaf
    pages = ["cover"] + [f"Head\n{n - 2}\ntext of leaf {n}" if n > 2 else "blank"
                         for n in range(1, 12)]
    assert ia.page_index(numbers, pages)[5] == 5
    assert ia.facing_text(numbers, pages, "3") == "Head\n3\ntext of leaf 5"
    assert ia.words_by_leaf(numbers, pages)[5] == 6
    # positional OCR (one page per map entry)
    assert ia.facing_text(numbers, pages[1:], "3") == "Head\n3\ntext of leaf 5"
    assert ia.page_index(numbers, ["no numbers here"] * 11) == {}


def test_the_list_of_illustrations_is_read_from_the_ocr():
    pages = [
        "POLLYANNA\nBY ELEANOR H. PORTER",
        "ILLUSTRATIONS\nPAGE\n"
        "\"SHE FOUND HERSELF IN THE GREAT DIM LIBRARY\" . . . Frontispiece\n"
        "\"ARE YOU MISS—POLLYANNA?\" SHE FALTERED . . . . 18\n"
        "FLUNG HERSELF INTO HER AUNT'S SCANDALIZED,\n"
        "UNYIELDING LAP . . . . . . . . . . . 26\n"
        "ILLUSTRATIONS ix\n",
        "CHAPTER I\nMISS POLLY\nMiss Polly Harrington entered her kitchen.",
    ]
    rows = captions.parse(pages)
    assert [r["facing_page"] for r in rows] == ["frontispiece", "18", "26"]
    assert rows[1]["caption"] == "\"ARE YOU MISS—POLLYANNA?\" SHE FALTERED"
    assert rows[2]["caption"] == "FLUNG HERSELF INTO HER AUNT'S SCANDALIZED, UNYIELDING LAP"
    assert captions.parse(["no list here"]) == []


# ── end to end, against a fake Archive ──────────────────────────────────────

CAPTION = "She held out the mirror in triumph."
EN = ("CHAPTER VIII. A Visit to Mrs. Snow.\n\n"
      "Pollyanna tucked a pink into the dark hair. \"Now we're ready!\" And she held out "
      "the mirror in triumph.\n\n"
      "\"Humph!\" sniffed the sick woman.")
ES = ("CAPÍTULO VIII. Visita a la señora Snow.\n\n"
      "Pollyanna le puso un clavel en el cabello. —¡Listas! —Y le tendió el espejo, triunfante.\n\n"
      "—¡Hum! —gruñó la enferma.")
ROWS = [(0, "CHAPTER VIII. A Visit to Mrs. Snow.", "CAPÍTULO VIII. Visita a la señora Snow."),
        (1, "Pollyanna tucked a pink into the dark hair.", "Pollyanna le puso un clavel en el cabello."),
        (2, "\"Now we're ready!\" And she held out the mirror in triumph.",
         "—¡Listas! —Y le tendió el espejo, triunfante."),
        (3, "\"Humph!\" sniffed the sick woman.", "—¡Hum! —gruñó la enferma.")]


@pytest.fixture
def book(tmp_path):
    proj = tmp_path / "pollyanna"
    (proj / "chunks").mkdir(parents=True)
    (proj / "alignments").mkdir()
    cid = "chapter_08_chunk_000"
    save_chunk(Chunk(id=cid, chapter_id="chapter_08", position=0, source_text=EN,
                     translated_text=ES,
                     metadata=ChunkMetadata(char_start=0, char_end=len(EN), overlap_start=0,
                                            overlap_end=0, paragraph_count=3, word_count=30),
                     status=ChunkStatus.TRANSLATED), proj / "chunks" / f"{cid}.json")
    rows = [{"es_idx": i, "en_idx": i, "en": e, "es": s, "chunk_id": cid} for i, e, s in ROWS]
    (proj / "alignments" / "chapter_08.json").write_text(
        json.dumps({"alignments": rows}, ensure_ascii=False), encoding="utf-8")
    (proj / "source.txt").write_text(EN + "\n", encoding="utf-8")
    return proj


class FakeArchive:
    """Two scans of one book: ``big`` at full size, ``small`` at half. Leaf 5 is
    the plate (printed sideways), leaf 6 its blank back."""

    def __init__(self):
        self.calls: list[str] = []
        self.scale = {"big": 1.0, "small": 0.5}

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        if "/metadata/" in url:
            ident = url.rsplit("/", 1)[1]
            return json.dumps({"metadata": {"date": "1914", "title": "Pollyanna",
                                            "contributor": f"Library {ident}"},
                               "files": [{"name": f"{ident}_jp2.zip"},
                                         {"name": f"{ident}_page_numbers.json"}]}).encode()
        if url.endswith("_page_numbers.json"):
            pages = [{"leafNum": n, "pageNumber": str(n - 1) if n not in (5, 6) and n > 1 else ""}
                     for n in range(1, 10)]
            return json.dumps({"pages": pages}).encode()
        if "_jp2.zip/" in url:
            ident = url.split("/download/")[1].split("/")[0]
            leaf = int(unquote(url).split(".jp2")[0][-4:])
            reduce = int(url.rsplit("reduce=", 1)[1])
            scale = self.scale[ident] / (2 ** reduce)
            return jpeg(page(sideways=True, blank=leaf != 5, scale=scale))
        raise AssertionError(f"unexpected url {url}")


def test_scans_end_to_end(book):
    fake = FakeArchive()
    out = pipeline.search(book, ids=["big", "small"], fetch=fake)
    assert out["status"] == "ok" and out["usable"] == ["big", "small"]

    out = pipeline.leaves(book, fetch=fake)
    assert out["status"] == "ok", out
    big = next(s for s in out["sources"] if s["id"] == "big")
    assert big["on_sheets"] == 1 and big["dropped"] == {"blank": 2}  # leaf 1, leaf 6
    assert Path(big["sheets"][0]).is_file()

    rows = [{"source": "big", "leaf": 5, "plate": "mirror", "rotate": "cw",
             "caption": CAPTION, "facing_page": "82"},
            {"source": "small", "leaf": 5, "plate": "mirror", "rotate": "cw"},
            {"source": "small", "leaf": 6, "plate": None}]
    assert pipeline.triage(book, rows)["status"] == "ok"
    bad = pipeline.triage(book, [{"source": "nope", "leaf": 1, "plate": "x"}])
    assert bad["status"] == "error"

    assert pipeline.cut(book, dry_run=True)["downloads"] == 2
    out = pipeline.cut(book, fetch=fake)
    assert out["status"] == "ok" and not out["errors"], out
    plate = out["plates"][0]
    assert plate["rank"] == ["big", "small"] and plate["pick"] == "big"
    assert plate["sources"]["small"]["likeness"] > 0.9
    # unchanged: nothing is cut or fetched again
    before = len(fake.calls)
    assert pipeline.cut(book, fetch=fake)["made"] == [] and len(fake.calls) == before

    assert pipeline.pick(book, {"mirror": "small"})["plates"][0]["pick_by"] == "user"
    assert pipeline.pick(book, {"mirror": "nope"})["status"] == "error"

    out = pipeline.match(book)
    assert out["plates"][0]["replaces"] is None

    out = pipeline.to_figures(book)
    assert out["status"] == "ok" and out["added"] == ["mirror"], out
    fig = figures.load_plan(book)["figures"][0]
    assert fig["placed_by"] == "caption" and fig["chapter_id"] == "chapter_08"
    assert fig["anchor_en"].startswith("Pollyanna tucked a pink")
    assert fig["image"] == "images/plate_mirror.jpg"
    assert fig["provenance"]["source"] == "small" and "1914" in fig["provenance"]["public_domain"]
    assert Path(fig["src"]).is_file()


def test_a_lent_scan_is_not_fetched(book):
    def fetch(url):
        if "/metadata/" in url:
            return json.dumps({"metadata": {"date": "1913", "access-restricted-item": "true"},
                               "files": [{"name": "lent_jp2.zip"}]}).encode()
        raise AssertionError(url)

    out = pipeline.search(book, ids=["lent"], fetch=fetch)
    assert out["usable"] == [] and "lending" in out["sources"][0]["skip"]


def test_a_later_printing_needs_the_first_year(book):
    def fetch(url):
        return json.dumps({"metadata": {"date": "1950"}, "files": []}).encode()

    out = pipeline.search(book, ids=["late"], fetch=fetch)
    assert out["usable"] == []
    out = pipeline.search(book, ids=["late2"], first_year=1913, fetch=fetch)
    assert "late2" in out["usable"]
    # The scan the first search refused, named again with the year: now offered.
    out = pipeline.search(book, ids=["late"], first_year=1913, fetch=fetch)
    assert out["kept"] == ["late"] and "late" in out["usable"]


def test_an_unsafe_identifier_from_the_search_is_refused(book):
    def fetch(url):
        assert "advancedsearch" in url, url
        return json.dumps({"response": {"docs": [
            {"identifier": "../x", "title": "Pollyanna", "date": "1913"},
            {"identifier": "good", "title": "Pollyanna", "date": "1913"}]}}).encode()

    out = pipeline.search(book, title="Pollyanna", fetch=fetch)
    assert out["added"] == ["good"]
    assert {"id": "../x", "error": "not an Archive identifier"} in out["errors"]
    assert "../x" not in sc.load_state(book)["sources"]


def test_an_unreadable_small_leaf_is_reported_and_deleted(book):
    fake = FakeArchive()
    pipeline.search(book, ids=["big", "small"], fetch=fake)
    junk = sc.cache_dir(book, "big") / "small" / "leaf0005.jpg"
    junk.parent.mkdir(parents=True)
    junk.write_bytes(b"not a picture")

    out = pipeline.leaves(book, fetch=fake)
    assert out["status"] == "ok", out
    big = next(s for s in out["sources"] if s["id"] == "big")
    assert [u["leaf"] for u in big["unreadable"]] == [5] and not junk.exists()
    small = next(s for s in out["sources"] if s["id"] == "small")
    assert small["on_sheets"] == 1 and small["unreadable"] == []
    # Run again: fetched afresh, and the plate is back on the sheets.
    big = next(s for s in pipeline.leaves(book, fetch=fake)["sources"] if s["id"] == "big")
    assert big["unreadable"] == [] and big["on_sheets"] == 1


def test_a_local_folder_is_a_source(book, tmp_path):
    folder = tmp_path / "scan"
    folder.mkdir()
    for n in (1, 2, 10):
        page(blank=n != 2, scale=0.4).save(folder / f"p{n}.jpg", quality=90)
    out = pipeline.search(book, local_path=str(folder), year=1913)
    assert out["usable"] == ["local-scan"]
    out = pipeline.leaves(book, sources=["local-scan"])
    src = out["sources"][0]
    assert src["candidates"] == 3 and src["on_sheets"] == 1


# ── the board workspace (src/image_pass/scans/board.py and its routes) ─────


@pytest.fixture
def cut_book(book):
    fake = FakeArchive()
    pipeline.search(book, ids=["big", "small"], fetch=fake)
    pipeline.leaves(book, fetch=fake)
    pipeline.triage(book, [{"source": "big", "leaf": 5, "plate": "mirror", "rotate": "cw",
                            "caption": CAPTION, "facing_page": "82"},
                           {"source": "small", "leaf": 5, "plate": "mirror", "rotate": "cw"}])
    assert pipeline.cut(book, fetch=fake)["status"] == "ok"
    assert pipeline.to_figures(book)["status"] == "ok"
    return book


def test_the_workspace_shows_each_step_from_disk(cut_book):
    from src.image_pass.scans import board

    state = board.build(cut_book)
    assert [s["id"] for s in state["steps"]] == list(board.STEPS)
    plate = state["plates"][0]
    assert plate["pick"] == "big" and plate["figure"] == {"id": "mirror", "status": "draft"}
    assert [(c["source"], c["rank"]) for c in plate["cells"]] == [("big", 1), ("small", 2)]
    big = plate["cells"][0]
    assert big["cut"]["rel"] == "cuts/mirror/big.jpg"
    assert big["page"]["rel"] == "cache/big/full/leaf0005.jpg"
    assert big["rotate"] == "cw" and big["box_from"] == "auto"
    assert [s["id"] for s in state["sources"] if s["in_use"]] == ["big", "small"]
    assert len(state["figures"]) == 1
    # No Spanish caption yet: nothing for the user to approve.
    assert board.counts(cut_book) == {**board.counts(cut_book), "active": True, "waiting": 0}


def test_a_pick_on_the_board_moves_the_figure_to_that_cut(cut_book):
    from src.image_pass.scans import board

    assert board.save(cut_book, {"action": "pick", "plate": "mirror",
                                 "source": "small"})["status"] == "ok"
    fig = figures.load_plan(cut_book)["figures"][0]
    assert fig["src"].endswith(str(Path("cuts/mirror/small.jpg")))
    assert fig["provenance"]["source"] == "small"
    assert board.summary(cut_book)["user_picks"] == {"mirror": "small"}


def test_a_scan_left_out_gives_up_its_picks_until_taken_back(cut_book):
    from src.image_pass.scans import board

    out = board.save(cut_book, {"action": "drop", "source": "big", "dropped": True})
    assert out["status"] == "ok" and out["repicked"] == ["mirror"]
    state = board.build(cut_book)
    assert state["plates"][0]["pick"] == "small"
    assert next(s for s in state["sources"] if s["id"] == "big")["dropped"]
    assert board.save(cut_book, {"action": "pick", "plate": "mirror",
                                 "source": "big"})["status"] == "error"
    reported = pipeline.leaves(cut_book, fetch=FakeArchive())["sources"]
    assert [r["id"] for r in reported] == ["small"]  # `leaves` passes it by
    board.save(cut_book, {"action": "drop", "source": "big", "dropped": False})
    assert board.build(cut_book)["plates"][0]["pick"] == "big"


def test_a_hand_box_recuts_from_the_page_on_disk_and_never_downloads(cut_book):
    from src.image_pass.scans import board

    out = board.save(cut_book, {"action": "recut", "plate": "mirror", "source": "big",
                                "box": [400, 500, 1400, 2000], "rotate": "none"})
    assert out["status"] == "ok", out
    cell = board.build(cut_book)["plates"][0]["cells"][0]
    assert cell["box_from"] == "hand" and cell["rotate"] == "none"
    assert board.summary(cut_book)["hand_boxes"][0]["box"] == [400, 500, 1400, 2000]
    out = board.save(cut_book, {"action": "recut", "plate": "mirror", "source": "big",
                                "box": None, "rotate": "cw"})
    assert out["status"] == "ok"
    assert board.build(cut_book)["plates"][0]["cells"][0]["box_from"] == "auto"

    (sc.cache_dir(cut_book, "small") / "full" / "leaf0005.jpg").unlink()
    out = board.save(cut_book, {"action": "recut", "plate": "mirror", "source": "small",
                                "box": [10, 10, 500, 500]})
    assert out["status"] == "error" and "not downloaded" in out["error"]
    assert sc.load_state(cut_book)["plates"]["mirror"]["sources"]["small"]["box"] is None


def test_a_failed_recut_changes_nothing(cut_book, monkeypatch):
    from src.image_pass.scans import board

    assert board.save(cut_book, {"action": "recut", "plate": "mirror", "source": "big",
                                 "box": [400, 500, 1400, 2000]})["status"] == "ok"
    assert pipeline.pick(cut_book, {"mirror": "big"})["status"] == "ok"
    before = sc.state_path(cut_book).read_text(encoding="utf-8")
    monkeypatch.setattr(pipeline.cutter, "cut",
                        lambda *a, **k: {"error": "no picture found on the page: give a box by hand"})

    out = board.save(cut_book, {"action": "recut", "plate": "mirror", "source": "big", "box": None})
    assert out["status"] == "error" and "no picture found" in out["error"]
    assert sc.state_path(cut_book).read_text(encoding="utf-8") == before
    plate = sc.load_state(cut_book)["plates"]["mirror"]
    assert (plate["pick"], plate["pick_by"]) == ("big", "user")
    assert plate["sources"]["big"]["box"] == [400, 500, 1400, 2000]
    assert plate["sources"]["big"]["cut"]


def test_an_unreadable_page_is_reported_deleted_and_fetched_again(cut_book):
    page_file = sc.cache_dir(cut_book, "big") / "full" / "leaf0005.jpg"
    page_file.write_bytes(b"not a picture")
    state = sc.load_state(cut_book)
    state["plates"]["mirror"]["sources"]["big"].pop("cut_key")
    sc.save_state(cut_book, state)

    out = pipeline.cut(cut_book, fetch=pipeline._offline)
    assert out["status"] == "ok", out
    assert out["errors"][0]["source"] == "big" and "unreadable page" in out["errors"][0]["error"]
    assert not page_file.exists()
    out = pipeline.cut(cut_book, fetch=FakeArchive())
    assert out["errors"] == [] and page_file.is_file()


def test_the_board_opens_with_a_scan_whose_pages_were_never_listed(cut_book):
    from src.image_pass.scans import board

    state = sc.load_state(cut_book)
    del state["sources"]["big"]["zip"]
    sc.save_state(cut_book, state)
    plate = board.build(cut_book)["plates"][0]
    cell = next(c for c in plate["cells"] if c["source"] == "big")
    assert cell["page"] is not None  # the page already on disk still shows
    assert board.save(cut_book, {"action": "recut", "plate": "mirror", "source": "big",
                                 "box": None})["status"] == "error"


@pytest.mark.parametrize("body", [
    None, {"action": "nope", "source": "big"}, {"action": "pick", "plate": "../x", "source": "big"},
    {"action": "drop", "source": "big", "dropped": "yes"},
    {"action": "recut", "plate": "mirror", "source": "big", "box": [5, 5, 1, 1]},
    {"action": "recut", "plate": "mirror", "source": "big", "box": [0, 0, float("inf"), 10]},
    {"action": "recut", "plate": "mirror", "source": "big", "rotate": "sideways"},
])
def test_a_bad_action_is_refused_and_changes_nothing(cut_book, body):
    from src.image_pass.scans import board

    before = sc.state_path(cut_book).read_text(encoding="utf-8")
    assert board.save(cut_book, body)["status"] == "error"
    assert sc.state_path(cut_book).read_text(encoding="utf-8") == before


def test_the_workspace_routes_serve_urls_pictures_and_actions(cut_book, monkeypatch):
    import web_ui.app as webapp

    monkeypatch.setattr(webapp, "_resolve_project_dir", lambda pid: cut_book.parent / pid)
    webapp.app.config["TESTING"] = True
    with webapp.app.test_client() as client:
        r = client.get("/api/project/pollyanna/image-pass/scans")
        assert r.status_code == 200
        text = r.get_data(as_text=True)
        assert '"rel"' not in text and str(cut_book).replace("\\", "\\\\") not in text
        cell = r.get_json()["plates"][0]["cells"][0]
        assert cell["cut"]["url"].startswith("/projects/pollyanna/image-pass/scans/cuts/mirror/")
        assert client.get(cell["cut"]["url"]).status_code == 200
        assert client.get(r.get_json()["figures"][0]["picture_url"]).status_code == 200
        base = "/projects/pollyanna/image-pass/scans/"
        assert client.get(base + "scans.json").status_code == 404
        assert client.get(base + "../../../figures.json").status_code == 404

        r = client.post("/api/project/pollyanna/image-pass/scans",
                        json={"action": "pick", "plate": "mirror", "source": "small"})
        assert r.status_code == 200 and r.get_json()["plates"][0]["pick"] == "small"
        r = client.post("/api/project/pollyanna/image-pass/scans", json={"action": "nope"})
        assert r.status_code == 400

        main = client.get("/api/project/pollyanna/image-pass").get_json()
        assert main["scans"]["active"] and main["counts"]["tracks"]["new"]["images"] >= 1

        r = client.get("/figures/pollyanna")
        assert r.status_code == 302
        assert r.headers["Location"].endswith("/image-pass/pollyanna#type=new&ws=scans")


def test_a_plate_the_book_has_becomes_a_candidate_that_apply_lands(cut_book):
    from src.image_pass import apply as ip_apply
    from src.image_pass import board as ip_board
    from src.image_pass import images_dir, originals_dir

    # The book has its own poor copy of the plate: small and muddy.
    (images_dir(cut_book)).mkdir(exist_ok=True)
    with Image.open(sc.cut_path(cut_book, "mirror", "big")) as cut_image:
        cut_image.convert("RGB").resize((200, round(200 * cut_image.height / cut_image.width))) \
            .save(images_dir(cut_book) / "old_mirror.jpg", quality=40)
    with open(cut_book / "source.txt", "a", encoding="utf-8") as fh:
        fh.write("\n[IMAGE:images/old_mirror.jpg:The mirror]\n")

    assert pipeline.match(cut_book)["plates"][0]["replaces"] == "old_mirror.jpg"
    planned = pipeline.candidates(cut_book, dry_run=True)
    assert planned["jobs_to_prepare"] == ["old_mirror.jpg"]
    out = pipeline.candidates(cut_book)
    assert out["status"] == "ok", out
    assert out["made"][0]["candidate"] == pipeline.FIRST_SCAN_CANDIDATE
    assert out["made"][0]["size"][0] <= sc.DEFAULT_MAX_WIDTH

    row = next(i for i in ip_board.build(cut_book)["images"] if i["image"] == "old_mirror.jpg")
    assert row["stage"] == "review"
    cand = row["candidates"][0]
    assert cand["candidate"] == 9 and cand["scan"]["source"] == "big" and cand["model"] is None
    # Made again (after a recut, say): same number, not a new one.
    assert pipeline.candidates(cut_book)["made"][0]["candidate"] == 9

    done = ip_apply.apply(cut_book, [{"image": "old_mirror.jpg", "candidate": 9}])
    assert done["status"] == "ok" and done["applied"], done
    assert (originals_dir(cut_book) / "old_mirror.jpg").is_file()
    with Image.open(images_dir(cut_book) / "old_mirror.jpg") as landed:
        assert landed.width > 200


# ── Wikimedia Commons ──────────────────────────────────────────────────────


def _commons_info(licence, short, mime="image/jpeg", size=1000, copyrighted=None, artist="A. Artist"):
    meta = {"License": {"value": licence}, "LicenseShortName": {"value": short},
            "Artist": {"value": f'<a href="x">{artist}</a>'}}
    if copyrighted is not None:
        meta["Copyrighted"] = {"value": copyrighted}
    return {"mime": mime, "size": size, "width": 1200, "height": 1600, "extmetadata": meta}


def test_a_commons_file_is_offered_only_under_a_free_licence():
    from src.image_pass.scans.sources import commons

    assert commons.licence_of(_commons_info("pd", "Public domain"))[0]
    assert commons.licence_of(_commons_info("cc0", "CC0"))[2] is None
    ok, why, credit = commons.licence_of(_commons_info("cc-by-sa-4.0", "CC BY-SA 4.0"))
    assert ok and credit == "A. Artist, CC BY-SA 4.0, via Wikimedia Commons"
    assert not commons.licence_of(_commons_info("", "Fair use"))[0]
    assert not commons.licence_of(_commons_info("cc-by-nc-4.0", "CC BY-NC 4.0"))[0]
    # No licence of its own: the year decides, as for a scan.
    flickr = _commons_info("", "No restriction")
    assert commons.licence_of(flickr, "File:Christian herald (1913) (14763743734).jpg")[0]
    assert not commons.licence_of(flickr, "File:Christian herald (1950).jpg")[0]
    # A licence of its own that asks for a credit is not overridden by the year.
    assert not commons.licence_of(_commons_info("gfdl", "GFDL"), "File:Pollyanna 1913 plate.jpg")[0]
    assert not commons.licence_of(_commons_info("", "Fair use"), "File:Pollyanna (1913).jpg")[0]


class FakeCommons:
    """A search that returns a plate, a TIFF of it, a whole-book PDF and a
    non-free file, after one 'too busy' answer."""

    def __init__(self):
        self.calls: list[str] = []
        self.busy = 1

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        if "generator=search" in url:
            if self.busy:
                self.busy -= 1
                return json.dumps({"error": {"code": "cirrussearch-too-busy-error"}}).encode()
            pages = [
                {"title": "File:Mirror plate.jpg", "index": 1, "imageinfo": [{
                    **_commons_info("pd", "Public domain", copyrighted="False"),
                    "url": "https://upload.example/mirror.jpg", "thumburl": "https://thumb.example/mirror.jpg",
                    "descriptionurl": "https://commons.example/wiki/File:Mirror_plate.jpg"}]},
                {"title": "File:Mirror plate.tif", "index": 2, "imageinfo": [{
                    **_commons_info("cc-by-4.0", "CC BY 4.0", mime="image/tiff"),
                    "url": "https://upload.example/mirror.tif", "thumburl": "https://thumb.example/t.jpg",
                    "descriptionurl": "https://commons.example/wiki/File:Mirror_plate.tif"}]},
                {"title": "File:Pollyanna (IA x).pdf", "index": 3, "imageinfo": [{
                    **_commons_info("pd", "Public domain", mime="application/pdf")}]},
                {"title": "File:Poster.jpg", "index": 4, "imageinfo": [{
                    **_commons_info("", "Fair use"), "url": "https://upload.example/p.jpg"}]},
            ]
            return json.dumps({"query": {"pages": pages}}).encode()
        if "titles=" in url:
            return json.dumps({"query": {"pages": [{"title": "File:Mirror plate.tif", "imageinfo": [
                {"thumburl": "https://thumb.example/mirror-3000.jpg"}]}]}}).encode()
        scale = 0.15 if "thumb.example/mirror.jpg" in url or "t.jpg" in url else 0.6
        return jpeg(_plain_plate(scale))


def _plain_plate(scale):
    """A picture with no page around it, as Commons files usually are."""
    w, h = int(1200 * scale), int(1600 * scale)
    return Image.fromarray(_picture(w, h)).convert("RGB")


def test_commons_pictures_are_found_cut_whole_and_credited(book, monkeypatch):
    from src.image_pass.scans.sources import commons

    monkeypatch.setattr(commons.time, "sleep", lambda s: None)
    fake = FakeCommons()
    out = pipeline.search(book, commons_query="Pollyanna Mulford", fetch=fake)
    assert out["status"] == "ok" and out["usable"] == ["commons-pollyanna-mulford"], out
    source = sc.load_state(book)["sources"]["commons-pollyanna-mulford"]
    assert [f["title"] for f in source["files"]] == ["File:Mirror plate.jpg", "File:Mirror plate.tif"]
    assert source["files"][1]["url"] == "https://thumb.example/mirror-3000.jpg"
    assert {r["why"].split(" (")[0] for r in source["rejected"]} == {
        "not a single picture", "not a free licence for a sold book: Fair use"}

    out = pipeline.leaves(book, fetch=fake)
    assert out["sources"][0]["on_sheets"] == 2 and not out["sources"][0]["dropped"]
    pipeline.triage(book, [{"source": "commons-pollyanna-mulford", "leaf": 2, "plate": "mirror",
                            "caption": CAPTION}])
    out = pipeline.cut(book, fetch=fake)
    assert out["status"] == "ok" and not out["errors"], out
    entry = sc.load_state(book)["plates"]["mirror"]["sources"]["commons-pollyanna-mulford"]
    assert entry["cut"]["box_from"] == "whole"
    assert entry["cut"]["full_size"] == entry["cut"]["page_size"]  # nothing trimmed

    assert pipeline.to_figures(book)["status"] == "ok"
    prov = figures.load_plan(book)["figures"][0]["provenance"]
    assert prov["kind"] == "commons" and prov["url"].endswith("Mirror_plate.tif")
    assert prov["attribution"] == "A. Artist, CC BY 4.0, via Wikimedia Commons"


def test_the_scans_board_counts_as_work_only_when_it_saves(cut_book, monkeypatch):
    import web_ui.app as webapp

    monkeypatch.setattr(webapp, "_resolve_project_dir", lambda pid: cut_book.parent / pid)
    webapp.app.config["TESTING"] = True
    stamp = cut_book / "activity.json"
    url = "/api/project/pollyanna/image-pass/scans"
    with webapp.app.test_client() as client:
        assert client.get(url).status_code == 200
        assert client.post(url, json={"action": "nope"}).status_code == 400
        assert not stamp.exists()
        done = client.post(url, json={"action": "pick", "plate": "mirror", "source": "small"})
        assert done.status_code == 200
    assert json.loads(stamp.read_text(encoding="utf-8"))["working"]["what"] == "images"
