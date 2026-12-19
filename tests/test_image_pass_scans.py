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
