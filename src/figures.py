"""
Figures added to a book after its text: pictures with captions, put into the
English source and the translation together.

A book whose text came without its pictures (a Gutenberg transcription that
left the plates out) can get them later from a scan: ``ocrt plates`` in the
sister project ocr_texts cuts the plates out of an Archive scan and reads their
captions into ``out/plates.json``. This module takes them from there into a
book that may already be translated.

The plan lives in ``<project>/figures.json``, one entry per figure:

    id            the picture's name (``leaf035_1``)
    src           where the picture is now (absolute path)
    image         the file it becomes under the project: ``images/plate_<id>.jpg``
    captions_en   the printed captions, one per bird (or other subject)
    captions_es   their translation, same count; the agent drafts them, the board edits them
    alt_en/alt_es the short names for the image's alt text
    chapter_id    the chapter it goes in
    anchor_en     the opening of the English paragraph it goes after (unique in its
                  chapter, and in source.txt), or ``@heading`` for directly under the
                  chapter's title (a headpiece)
    status        draft -> approved -> inserted (back to ``draft`` after a remove)

Placement goes after a paragraph, never inside one. In the chunk, the English
side is found by ``anchor_en``; the Spanish side is the paragraph holding the
last Spanish sentence aligned to that English paragraph (the translation splits
dialogue into more paragraphs than the English has, so paragraph numbers do not
carry over). A headpiece (``@heading``) goes under the title on both sides, with
no alignment involved. A picture already in that place stays first: the new one goes
below it. Every figure is planned before anything is written, and a figure that cannot
be placed stops the batch with the reason.

Writes, per chunk touched: a ``.chunk_edits/`` snapshot, ``source_text`` and
``translated_text``; then ``source.txt``, the image under ``images/``, the plan's
``inserted`` status, and last the evaluation's stale stamp and the chapter's
realign (which re-anchors reader notes). ``remove`` takes a figure out again
the same way. Image blocks and their captions are the format ingest writes:
``[IMAGE:images/<file>:<alt>]`` then one ``[CAPTION]`` block per caption.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Optional

PLAN_FILE = "figures.json"
PREFIX = "plate_"
# ``anchor_en`` of a picture that goes directly under its chapter's title. A
# title is no anchor by its words: the contents list repeats it, and a short one
# ("Tinker") opens paragraphs too.
HEADING_ANCHOR = "@heading"
ANCHOR_CHARS = 120
# The picture keeps its own format: the EPUB declares its media type from the
# extension.
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp")

_BLOCK_SEP_RE = re.compile(r"\n\s*\n")
_IMAGE_RE = re.compile(r"^\[IMAGE:(images/[^:\]]+)(?::[^\]]*)?\]$")
# A title block that is only the chapter's number: "Chapter IV", "CAPÍTULO 4", "IV."
_NUMBER_RE = re.compile(r"(?:(?:chapter|cap[ií]tulo)\s+\S+|[ivxlcdm]+|\d+)\.?", re.I)
TITLE_LINE_CHARS = 100


# ── plan file ───────────────────────────────────────────────────────────────


def plan_path(project_dir: Path) -> Path:
    return Path(project_dir) / PLAN_FILE


def load_plan(project_dir: Path) -> dict:
    path = plan_path(project_dir)
    if not path.exists():
        return {"version": 1, "figures": []}
    return json.loads(path.read_text(encoding="utf-8"))


def save_plan(project_dir: Path, plan: dict) -> Path:
    path = plan_path(project_dir)
    tmp = path.with_suffix(".json.part")
    tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return path


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _by_id(plan: dict) -> dict[str, dict]:
    return {f["id"]: f for f in plan.get("figures", [])}


# ── text helpers ────────────────────────────────────────────────────────────


def blocks(text: str) -> list[tuple[int, int, str]]:
    """``(start, end, block)`` for each blank-line-separated block; offsets into
    *text* at the block's first and one past its last non-space character."""
    out, pos = [], 0
    for sep in list(_BLOCK_SEP_RE.finditer(text)) + [None]:
        stop = sep.start() if sep else len(text)
        seg = text[pos:stop]
        if seg.strip():
            lead = len(seg) - len(seg.lstrip())
            out.append((pos + lead, pos + len(seg.rstrip()), seg.strip()))
        if sep:
            pos = sep.end()
    return out


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", s).strip()


def _anchor_of(block: str) -> str:
    return _fold(block)[:ANCHOR_CHARS]


def find_anchor(text: str, anchor: str) -> list[tuple[int, int, str]]:
    """The blocks of *text* that open with *anchor* (folded)."""
    a = _fold(anchor)
    return [b for b in blocks(text) if _fold(b[2]).startswith(a)]


def caption_name(caption: str) -> str:
    """The name a printed caption opens with, in capitals up to its first stop
    or comma: ``JENNY WREN. This is ...`` -> ``JENNY WREN``."""
    m = re.match(r"^\s*(.+?)[.,](\s|$)", caption)
    return (m.group(1) if m else caption).strip()


def _title(name: str) -> str:
    return re.sub(r"[A-Za-z]+", lambda m: m.group(0).capitalize(), name.lower())


def bird_terms(caption: str) -> tuple[Optional[str], Optional[str]]:
    """``BULLY THE ENGLISH SPARROW`` -> (``Bully``, ``English Sparrow``);
    ``JENNY WREN`` -> (``Jenny Wren``, None); ``THE MALE COWBIRD`` -> (None,
    ``Male Cowbird``)."""
    name = caption_name(caption)
    if _fold(name).upper() != _fold(name):  # not a name in capitals
        return None, None
    m = re.match(r"^(?:(.*?)\s+)?THE\s+(.+)$", name)
    if m:
        nick = _title(m.group(1)) if m.group(1) else None
        return nick, _title(m.group(2))
    return _title(name), None


def _term_re(term: str, case: bool) -> re.Pattern:
    parts = [re.escape(p) for p in re.split(r"[\s\-]+", term) if p]
    # SWEET VOICE matches Sweetvoice, DEAR ME matches Dear-Me
    return re.compile(r"\b" + r"[\s\-]*".join(parts) + r"\b", 0 if case else re.I)


# ── chunks and chapters ─────────────────────────────────────────────────────


def _chunk_paths(project_dir: Path) -> list[Path]:
    def key(p: Path):
        m = re.match(r"chapter_(\d+)_chunk_(\d+)", p.stem)
        return (int(m.group(1)), int(m.group(2))) if m else (10**9, 0)
    return sorted((Path(project_dir) / "chunks").glob("chapter_*_chunk_*.json"), key=key)


def _chunk_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def chapters_en(project_dir: Path) -> list[tuple[str, list[tuple[str, str]]]]:
    """``[(chapter_id, [(chunk_id, source_text), ...]), ...]`` in book order."""
    out: list[tuple[str, list[tuple[str, str]]]] = []
    for p in _chunk_paths(project_dir):
        c = _chunk_json(p)
        chapter = c.get("chapter_id") or p.stem.rsplit("_chunk_", 1)[0]
        if not out or out[-1][0] != chapter:
            out.append((chapter, []))
        out[-1][1].append((p.stem, c.get("source_text") or ""))
    return out


def _words(text: str) -> list[str]:
    """Folded, lower-case words, apostrophes kept inside a word only."""
    return [w.strip("'") for w in re.findall(r"[a-z0-9']+", _fold(text).lower()) if w.strip("'")]


def _paragraphs(book: list, taken: Optional[set]):
    """``(chapter_index, chapter_id, chunk_id, block)`` for every paragraph a
    figure could follow: not a chapter's heading, an image or a caption, nor a
    paragraph another figure has taken."""
    for ci, (chapter, chunks) in enumerate(book):
        for n, (chunk_id, text) in enumerate(chunks):
            title = _title_blocks(text) if n == 0 else []
            for b in blocks(text):
                blk = b[2]
                if b in title or blk.startswith("["):
                    continue
                if (chapter, _anchor_of(blk)) in (taken or ()):
                    continue
                yield ci, chapter, chunk_id, blk


def _place(ci: int, chapter: str, chunk_id: str, blk: str, how: str, **extra) -> dict:
    return {"chapter_id": chapter, "chunk_id": chunk_id, "anchor_en": _anchor_of(blk),
            "chapter_index": ci, "how": how, **extra}


def _shingles(words: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


# Words too common to say a paragraph is the one a caption quotes.
_SMALL_WORDS = frozenset("""
a an and are as at be but by for from had has have he her him his i in is it its
me my no not of on or our she so that the their them they this to up was we were
what who will with you your
""".split())


def _names(book: list) -> set[str]:
    """Words the book's English never writes in lower case: its proper names
    (``buffy``, ``tricksey``), folded and lower-cased like :func:`_words`."""
    seen_lower, seen = set(), set()
    for _, chunks in book:
        for _, text in chunks:
            for w in re.findall(r"[A-Za-z][A-Za-z']*", _fold(text)):
                w = w.strip("'")
                if not w:
                    continue
                seen.add(w.lower())
                if w[0].islower():
                    seen_lower.add(w.lower())
    return seen - seen_lower


def _telling(words, names: set[str]) -> bool:
    """Whether *words* hold one that is neither a name nor a small word: two
    characters' names and an "and" are in many paragraphs, not only this one."""
    return any(w not in names and w not in _SMALL_WORDS for w in words)


def place_by_caption(book: list, captions_en: list[str], taken: Optional[set] = None) -> dict:
    """After the paragraph that holds a caption's words: most period captions
    quote the text ("Are you Miss—Pollyanna?" she faltered). The whole phrase
    first; failing that, the paragraph holding most of its three-word runs (at
    least 60%), if one stands out.

    The words shared must include one that is neither a proper name nor a
    small word. "Buffy-Bob and Tricksey-Wee receive visitors" shares 60% of its
    runs with "Buffy-Bob and Tricksey-Wee were listening", but only the names:
    that is not the scene, and the next reading (the facing page) is better."""
    paras = list(_paragraphs(book, taken))
    words_of = [(p, _words(p[3])) for p in paras]
    names = _names(book)
    for cap in captions_en:
        words = _words(cap)
        if len(words) < 3:
            continue
        phrase = " " + " ".join(words) + " "
        if _telling(words, names):
            hits = [p for p, w in words_of if phrase in " " + " ".join(w) + " "]
            if hits:
                return _place(*hits[0], how="caption", ambiguous=len(hits) > 1)
        grams = _shingles(words, 3)
        if len(grams) < 3:
            continue
        scored = []
        for p, w in words_of:
            shared = grams & _shingles(w, 3)
            if _telling((x for g in shared for x in g), names):
                scored.append((len(shared) / len(grams), p))
        scored.sort(key=lambda t: -t[0])
        if scored and scored[0][0] >= 0.6 and (len(scored) == 1 or scored[1][0] < scored[0][0]):
            return _place(*scored[0][1], how="caption", score=round(scored[0][0], 2))
    return {}


def place_by_facing_text(book: list, facing_text: Optional[str],
                         taken: Optional[set] = None) -> dict:
    """After the last paragraph of the page the plate faces, found by the OCR
    text of that page: the chapter sharing most of its four-word runs, then the
    last paragraph there sharing at least two."""
    words = _words(facing_text or "")
    grams = _shingles(words, 4)
    if len(grams) < 5:
        return {}
    paras = list(_paragraphs(book, taken))
    scored = [(len(grams & _shingles(_words(p[3]), 4)), p) for p in paras]
    by_chapter: dict[int, int] = {}
    for n, p in scored:
        by_chapter[p[0]] = by_chapter.get(p[0], 0) + n
    if not by_chapter or max(by_chapter.values()) < 3:
        return {}
    best = max(by_chapter, key=by_chapter.get)
    on_page = [p for n, p in scored if p[0] == best and n >= 2]
    if not on_page:
        return {}
    return _place(*on_page[-1], how="facing_page")


def suggest_place(project_dir: Path, captions_en: list[str],
                  book: Optional[list] = None, taken: Optional[set] = None,
                  facing_text: Optional[str] = None) -> dict:
    """Where a figure goes, by the first of three readings that finds a place:
    the caption's own words in the text (:func:`place_by_caption`), the text of
    the page the plate faced in the scan (:func:`place_by_facing_text`), and
    the subject a bird-book caption names (:func:`place_by_subject`). The
    result says which in ``how``. A place after a lead-in ("the giant said⁠—")
    moves down past what it introduces (:func:`past_lead_in`)."""
    book = book if book is not None else chapters_en(project_dir)
    place = (place_by_caption(book, captions_en, taken)
             or place_by_facing_text(book, facing_text, taken)
             or place_by_subject(project_dir, captions_en, book, taken))
    return past_lead_in(book, place, taken)


# A paragraph that hands over to the next one: "At length the giant said⁠—",
# "muttered the following words:—", "as follows:".
_LEAD_IN_RE = re.compile(r"[:\u2014\u2013]\s*$")


def _is_lead_in(block: str) -> bool:
    return bool(_LEAD_IN_RE.search(block.replace("\u2060", "").rstrip()))


def past_lead_in(book: list, place: dict, taken: Optional[set] = None) -> dict:
    """A place right after a paragraph that introduces the next one (it ends in
    a colon or a dash) splits the lead-in from the speech or verse it opens, so
    the figure moves down to after the paragraph that follows, in the same
    chapter, as many times as that one is a lead-in too. ``moved_from`` keeps
    the place it was found at."""
    if not place or not place.get("anchor_en"):
        return place
    paras = [p for p in _paragraphs(book, taken) if p[1] == place["chapter_id"]]
    anchor = _fold(place["anchor_en"])
    at = next((i for i, p in enumerate(paras)
               if p[2] == place.get("chunk_id") and _fold(p[3]).startswith(anchor)), None)
    if at is None or not _is_lead_in(paras[at][3]):
        return place
    i = at
    while i + 1 < len(paras) and _is_lead_in(paras[i][3]):
        i += 1
    if i == at:
        return place
    ci, chapter, chunk_id, blk = paras[i]
    return {**place, "chunk_id": chunk_id, "anchor_en": _anchor_of(blk),
            "moved_from": place["anchor_en"]}


def place_by_subject(project_dir: Path, captions_en: list[str],
                     book: Optional[list] = None, taken: Optional[set] = None) -> dict:
    """Where a figure goes: the chapter about its subject, after the first
    paragraph there that names it.

    Each caption's subject is searched by its nickname (case kept: "Bully",
    "Jenny Wren") and its kind ("English Sparrow", any case). The chapter about
    it is the first whose heading names it ("Longbill and Teeter"), else the
    one that names it most: a bird named in passing early on does not pull its
    picture there. With two subjects in one picture, the one whose chapter
    comes first places it. A paragraph another figure has already ``taken``
    is passed over for the next one naming the subject."""
    book = book if book is not None else chapters_en(project_dir)
    best: Optional[dict] = None
    for cap in captions_en:
        nick, kind = bird_terms(cap)
        pats = []
        if nick:
            pats.append(_term_re(nick, case=True))
        if kind:
            pats.append(_term_re(kind, case=False))
            last = kind.split()[-1]
            if len(kind.split()) > 1 and len(last) > 4:
                pats.append(_term_re(last, case=False))
        if not pats:
            continue
        counts, headed = [], None
        for i, (chapter, chunks) in enumerate(book):
            text = "\n\n".join(t for _, t in chunks)
            title = _title_text(chunks[0][1]) if chunks else ""
            if headed is None and any(p.search(title) for p in pats[:2]):
                headed = i
            counts.append(sum(len(p.findall(text)) for p in pats[:2]) or
                          (len(pats[2].findall(text)) if len(pats) > 2 else 0))
        top = max(counts) if counts else 0
        if not top:
            continue
        ci = headed if headed is not None else counts.index(top)
        chapter, chunks = book[ci]
        for n, (chunk_id, text) in enumerate(chunks):
            hit = None
            title = _title_blocks(text) if n == 0 else []
            for b in blocks(text):
                blk = b[2]
                if b in title or blk.startswith("[") \
                        or (chapter, _anchor_of(blk)) in (taken or ()):
                    continue  # the heading; an image or caption; another figure's place
                if any(p.search(blk) for p in pats):
                    hit = blk
                    break
            if hit:
                cand = {"chapter_id": chapter, "chunk_id": chunk_id,
                        "anchor_en": _anchor_of(hit), "subject": nick or kind,
                        "chapter_index": ci, "counts_top": top, "how": "subject"}
                if best is None or ci < best["chapter_index"]:
                    best = cand
                break
    return best or {}


# ── import ──────────────────────────────────────────────────────────────────


def _read_source(path: Path) -> list[dict]:
    """Figures offered by a plates file: ocr_texts' ``plates.json``
    (``{"plates": [{name, image, captions: [{text, doubtful}]}]}``), or a plain
    list of ``{name, image, captions: [str]}``. Image paths are relative to
    the file's folder."""
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("plates", []) if isinstance(data, dict) else data
    out = []
    for r in rows:
        caps = r.get("captions", [])
        texts = [c["text"] if isinstance(c, dict) else str(c) for c in caps]
        doubtful = any(isinstance(c, dict) and c.get("doubtful") for c in caps)
        img = Path(r["image"])
        out.append({"id": r.get("name") or img.stem, "src": str((path.parent / img).resolve()),
                    "captions_en": texts, "doubtful_en": doubtful,
                    "leaf": r.get("leaf"), "facing_page": r.get("facing_page"),
                    "facing_text": r.get("facing_text"), "provenance": r.get("provenance")})
    return out


def import_figures(project_dir: Path, source: Path) -> dict:
    """Add (or refresh) the plan's figures from a plates file, with a suggested
    place for each new one. An entry already in the plan keeps its translation,
    place and status; only its picture and English captions are refreshed, and
    never once it is inserted."""
    project_dir = Path(project_dir)
    plan = load_plan(project_dir)
    have = _by_id(plan)
    book = chapters_en(project_dir)
    added, refreshed, unplaced = [], [], []
    taken = {(f.get("chapter_id"), f.get("anchor_en")) for f in plan.get("figures", [])}
    for row in _read_source(Path(source)):
        fig = have.get(row["id"])
        if fig and fig.get("status") == "inserted":
            continue
        if fig:
            fig.update({k: row[k] for k in ("src", "captions_en", "doubtful_en",
                                             "leaf", "facing_page", "provenance")})
            refreshed.append(row["id"])
            continue
        place = suggest_place(project_dir, row["captions_en"], book, taken,
                              facing_text=row.get("facing_text"))
        taken.add((place.get("chapter_id"), place.get("anchor_en")))
        names = [caption_name(c) for c in row["captions_en"]]
        suffix = Path(row["src"]).suffix.lower()
        suffix = suffix if suffix in IMAGE_SUFFIXES else ".jpg"
        row = {k: v for k, v in row.items() if k != "facing_text"}
        fig = {
            **row, "image": f"images/{PREFIX}{row['id']}{suffix}",
            "captions_es": [], "alt_en": " / ".join(_title(n) for n in names), "alt_es": "",
            "chapter_id": place.get("chapter_id"), "chunk_id": place.get("chunk_id"),
            "anchor_en": place.get("anchor_en"), "subject": place.get("subject"),
            "placed_by": place.get("how"),
            "status": "draft",
        }
        if not place:
            unplaced.append(row["id"])
        plan.setdefault("figures", []).append(fig)
        added.append(row["id"])
    plan["source"] = str(Path(source).resolve())
    _sort(plan, book)
    save_plan(project_dir, plan)
    return {"plan": str(plan_path(project_dir)), "added": added, "refreshed": refreshed,
            "unplaced": unplaced, "figures": len(plan["figures"])}


def _sort(plan: dict, book: list) -> None:
    order = {c: i for i, (c, _) in enumerate(book)}
    plan["figures"].sort(key=lambda f: (order.get(f.get("chapter_id"), 10**6),
                                        f.get("leaf") or 0, f["id"]))


def set_fields(project_dir: Path, edits: list[dict]) -> dict:
    """Change figures' editable fields: captions_es, alt_es, alt_en,
    captions_en, chapter_id, chunk_id, anchor_en, status (draft / approved).
    An inserted figure is changed only by removing it first."""
    editable = {"captions_es", "alt_es", "alt_en", "captions_en", "chapter_id", "chunk_id",
                "anchor_en", "status"}
    plan = load_plan(project_dir)
    have = _by_id(plan)
    changed, refused = [], []
    for e in edits:
        fig = have.get(e.get("id"))
        if not fig:
            refused.append({"id": e.get("id"), "why": "no such figure"})
            continue
        if fig.get("status") == "inserted":
            refused.append({"id": fig["id"], "why": "inserted: remove it first"})
            continue
        bad = set(e) - editable - {"id"}
        if bad:
            refused.append({"id": fig["id"], "why": f"not editable: {sorted(bad)}"})
            continue
        if e.get("status") not in (None, "draft", "approved"):
            refused.append({"id": fig["id"], "why": "status is draft or approved"})
            continue
        if e.get("status") == "approved":
            caps_es = e.get("captions_es", fig.get("captions_es")) or []
            caps_en = e.get("captions_en", fig.get("captions_en")) or []
            if len(caps_es) != len(caps_en) or not all(c.strip() for c in caps_es):
                refused.append({"id": fig["id"], "why": "needs its Spanish caption(s) first"})
                continue
        if "anchor_en" in e and e["anchor_en"]:
            e = {**e, "anchor_en": _fold(e["anchor_en"])[:ANCHOR_CHARS]}
        fig.update({k: v for k, v in e.items() if k != "id"})
        changed.append(fig["id"])
    save_plan(project_dir, plan)
    return {"changed": changed, "refused": refused}


# ── placing ─────────────────────────────────────────────────────────────────


def _alignment_rows(project_dir: Path, chapter_id: str) -> list[dict]:
    path = Path(project_dir) / "alignments" / f"{chapter_id}.json"
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("alignments", []) if isinstance(data, dict) else []


def _en_spans(source: str, rows: list[dict]) -> dict[int, tuple[int, int]]:
    """Where each row's English sentence sits in the chunk's source, found in
    ``en_idx`` order: a sentence that recurs ("Dee, dee, dee!") is placed at its
    own occurrence, not at the first one in the chapter."""
    spans: dict[int, tuple[int, int]] = {}
    pos = 0
    seen = set()
    for r in sorted(rows, key=lambda r: (r.get("en_idx") or 0, r.get("es_idx") or 0)):
        idx, en = r.get("en_idx"), (r.get("en") or "").strip()
        if idx is None or not en or idx in seen:
            continue
        seen.add(idx)
        at = source.find(en, pos)
        if at < 0:
            continue
        spans[idx] = (at, at + len(en))
        pos = at + 1
    return spans


def _es_positions(translated: str, rows: list[dict]) -> dict[int, int]:
    """Where each row's Spanish sentence ends in the chunk, found in order (a
    short sentence such as "—Sí." occurs many times; reading in order keeps
    each at its own place)."""
    folded_pos: dict[int, int] = {}
    pos = 0
    for r in sorted(rows, key=lambda r: r.get("es_idx", 0)):
        es = (r.get("es") or "").strip()
        if not es:
            continue
        at = translated.find(es, pos)
        if at < 0:
            continue
        folded_pos[r["es_idx"]] = at + len(es)
        pos = at + len(es)
    return folded_pos


def _is_picture(block: str) -> bool:
    """An image or its caption. Other blocks open with a bracket too
    (``[QUOTE]``, a title's "[1]"), and those are text."""
    return block.startswith(("[IMAGE:", "[CAPTION]"))


def _text_blocks(text: str) -> list[tuple[int, int, str]]:
    """The blocks that are not an image or a caption."""
    return [b for b in blocks(text) if not _is_picture(b[2])]


def _is_title_line(block: str) -> bool:
    """Whether the block under a chapter's number is its name, not its first
    paragraph: one short line in capitals, with no closing punctuation, or with
    every long word capitalized ("Bring Out the Satchel!")."""
    if len(block) > TITLE_LINE_CHARS:
        return False
    if block == block.upper() or not re.search(r"[.!?:;,\u2014\"\u201d\u2019']$", block):
        return True
    words = [w for w in re.findall(r"[^\W\d_]+", block) if len(w) > 3]
    return bool(words) and all(w[0].isupper() for w in words)


def _title_blocks(text: str) -> list[tuple[int, int, str]]:
    """A chapter's title: its first block that is not a picture, and the next one
    too when the first is only the number ("CHAPTER I", then "THE CAT")."""
    bs = _text_blocks(text)
    if len(bs) > 1 and _NUMBER_RE.fullmatch(bs[0][2]) and _is_title_line(bs[1][2]):
        return bs[:2]
    return bs[:1]


def _title_blocks_es(translated: str, title_en: list[tuple[int, int, str]]) \
        -> list[tuple[int, int, str]]:
    """The translation's title, which may split number and name where the English
    does not. Under a bare number the English says whether a name follows: a
    Spanish name in sentence case ("¿Quién es?") can look like a paragraph, and a
    short paragraph like a name."""
    bs = _text_blocks(translated)
    named = len(title_en) > 1 or not _NUMBER_RE.fullmatch(title_en[0][2])
    return bs[:2] if named and bs and _NUMBER_RE.fullmatch(bs[0][2]) else bs[:1]


def _title_text(text: str) -> str:
    return "\n".join(b[2] for b in _title_blocks(text))


def _title_key(title: str) -> list[str]:
    """A title's words, for comparing the chunk's with source.txt's. The splitter
    rewrites titles ("III" / "PADDY" becomes "Chapter III\\nPADDY"), so case,
    punctuation, line breaks and the word "chapter" do not count."""
    words = _words(title)
    return words[1:] if len(words) > 1 and words[0] == "chapter" else words


def _below(bs: list[tuple[int, int, str]], block: tuple[int, int, str]) -> int:
    """Where a picture under *block* goes: past the pictures already there, so
    that the ones placed first stay first."""
    i = bs.index(block)
    while i + 1 < len(bs) and _is_picture(bs[i + 1][2]):
        i += 1
    return bs[i][1]


def _figure_block(fig: dict, side: str) -> str:
    alt = " ".join((fig.get(f"alt_{side}") or "").split()).replace("]", ")").replace(":", " -")
    caps = fig.get(f"captions_{side}") or []
    parts = [f"[IMAGE:{fig['image']}" + (f":{alt}" if alt else "") + "]"]
    parts += ["[CAPTION] " + " ".join(c.split()) for c in caps if c.strip()]
    return "\n\n".join(parts)


def plan_insert(project_dir: Path, fig: dict, captions: bool = True) -> dict:
    """Where one figure goes in its chunk, on both sides, without writing.
    Returns ``{ok, why?, chunk_id, en_at, es_at, en_context, es_context}``, and
    for a headpiece ``source_next``, the text after the title."""
    project_dir = Path(project_dir)
    fid = fig["id"]
    def no(why: str) -> dict:
        return {"ok": False, "id": fid, "why": why}
    if fig.get("status") == "inserted":
        return no("already inserted")
    if not fig.get("anchor_en") or not fig.get("chapter_id"):
        return no("no place yet (chapter_id and anchor_en)")
    caps_en, caps_es = fig.get("captions_en") or [], fig.get("captions_es") or []
    if captions and (len(caps_es) != len(caps_en) or not all(c.strip() for c in caps_es)):
        return no(f"captions_es needs {len(caps_en)} caption(s), one per English caption")
    if not Path(fig.get("src") or "").exists():
        return no(f"picture not found: {fig.get('src')}")
    chunks = [p for p in _chunk_paths(project_dir)
              if p.stem.rsplit("_chunk_", 1)[0] == fig["chapter_id"]]
    under_title = fig["anchor_en"] == HEADING_ANCHOR
    hits = []
    for p in chunks[:1] if under_title else chunks:
        c = _chunk_json(p)
        text = c.get("source_text") or ""
        found = _title_blocks(text)[-1:] if under_title else find_anchor(text, fig["anchor_en"])
        hits += [(p, c, b) for b in found]
    if under_title and not hits:
        return no(f"{fig['chapter_id']} has no title to go under")
    if len(hits) != 1:
        return no(f"anchor_en opens {len(hits)} paragraphs in {fig['chapter_id']}; "
                  "it must open exactly one")
    path, chunk, (en_start, en_end, en_block) = hits[0]
    meta = chunk.get("metadata") or {}
    src, tgt = chunk.get("source_text") or "", chunk.get("translated_text") or ""
    if not tgt.strip():
        return no(f"{path.stem} is not translated")
    from src.quotations.apply import alignment_is_stale
    if alignment_is_stale(project_dir, fig["chapter_id"]):
        return no(f"the alignment of {fig['chapter_id']} is missing or older than its chunks; "
                  "run `harness align` for the chapter")
    ov_s, ov_e = meta.get("overlap_start") or 0, meta.get("overlap_end") or 0
    if en_end < ov_s or (ov_e and en_start >= len(src) - ov_e):
        return no("the paragraph is in the overlap with the next or previous chunk; "
                  "anchor on another paragraph")
    token = f"[IMAGE:{fig['image']}"
    if token in src or token in tgt:
        return no("the chunk already holds this image")
    if under_title:
        title = _title_blocks(src)
        title_es = _title_blocks_es(tgt, title)
        if not title_es:
            return no("the translation has no title to go under")
        body = _text_blocks(src)[len(title):]
        if not body and len(chunks) > 1:  # the first chunk is the title alone
            c = _chunk_json(chunks[1])
            ov = (c.get("metadata") or {}).get("overlap_start") or 0
            body = _text_blocks((c.get("source_text") or "")[ov:])
        return _planned(fig, path.stem, src, title, tgt, title_es,
                        source_next=_fold(body[0][2]) if body else None)

    # The Spanish side: the last Spanish sentence aligned to the English paragraph.
    rows = [r for r in _alignment_rows(project_dir, fig["chapter_id"])
            if r.get("chunk_id") == path.stem]
    spans = _en_spans(src, rows)
    mine = [r for r in rows if r.get("es") and r.get("en_idx") in spans
            and en_start <= spans[r["en_idx"]][0] and spans[r["en_idx"]][1] <= en_end]
    if not mine:  # the English sentences could not be found in order: by content
        para = _fold(en_block)
        mine = [r for r in rows if (r.get("en") or "").strip() and _fold(r["en"]) in para
                and r.get("es")]
    if not mine:
        return no("no aligned Spanish for the anchor paragraph; run `harness align` "
                  "for the chapter, or anchor on another paragraph")
    pos = _es_positions(tgt, rows)
    ends = [pos[r["es_idx"]] for r in mine if r["es_idx"] in pos]
    if not ends:
        return no("the aligned Spanish is not in the chunk's text (the alignment is "
                  "stale); run `harness align` for the chapter")
    last = max(ends)
    es_block = next((b for b in blocks(tgt) if b[0] < last <= b[1]), None)
    if es_block is None:
        return no("could not find the Spanish paragraph")
    return _planned(fig, path.stem, src, [hits[0][2]], tgt, [es_block])


def _planned(fig: dict, chunk_id: str, src: str, en_blocks: list, tgt: str, es_blocks: list,
             **extra) -> dict:
    """A placed figure: under the last of *en_blocks* in *src*, and of *es_blocks*
    in *tgt*."""
    return {
        "ok": True, "id": fig["id"], "chunk_id": chunk_id, "chapter_id": fig["chapter_id"],
        "en_at": _below(blocks(src), en_blocks[-1]), "es_at": _below(blocks(tgt), es_blocks[-1]),
        "en_context": "\n".join(b[2] for b in en_blocks),
        "es_context": "\n".join(b[2] for b in es_blocks),
        "en_insert": _figure_block(fig, "en"), "es_insert": _figure_block(fig, "es"), **extra,
    }


def _insert(text: str, at: int, block: str) -> str:
    return text[:at] + "\n\n" + block + text[at:]


def _source_place(source: str, anchor: str, planned: dict) -> tuple[int, Optional[str]]:
    """Where a planned figure goes in source.txt, or why it cannot."""
    if anchor == HEADING_ANCHOR:
        return _source_place_title(source, planned["en_context"], planned["source_next"])
    hits = find_anchor(source, anchor)
    if len(hits) != 1:
        return 0, f"anchor opens {len(hits)} paragraphs in source.txt"
    return _below(blocks(source), hits[0]), None


def _source_place_title(source: str, title: str, after: Optional[str]) -> tuple[int, Optional[str]]:
    """Under the title in source.txt: right above the chapter's own first
    paragraph (*after*), where the one to three blocks before it are the title.
    The contents list holds the same words, followed by something else."""
    key = _title_key(title)
    if not after or not key:
        return 0, "the chapter has no text after its title to find it by in source.txt"
    bs = blocks(source)
    text_at = [i for i, b in enumerate(bs) if not _is_picture(b[2])]
    hits = [i for n, i in enumerate(text_at) if _fold(bs[i][2]) == after
            and any(_title_key(" ".join(bs[j][2] for j in text_at[n - m:n])) == key
                    for m in range(1, min(n, 3) + 1))]
    if len(hits) != 1:
        return 0, f"the title and the paragraph after it are in source.txt {len(hits)} times"
    return bs[hits[0] - 1][1], None


def _strip_figure(text: str, image: str) -> str:
    """The text without the image's block and the caption blocks right under it."""
    bs = blocks(text)
    for i, (_, _, blk) in enumerate(bs):
        m = _IMAGE_RE.match(blk)
        if not (m and m.group(1) == image):
            continue
        j = i + 1
        while j < len(bs) and bs[j][2].startswith("[CAPTION]"):
            j += 1
        if i:  # from the end of the block before to the end of the last caption
            return text[:bs[i - 1][1]] + text[bs[j - 1][1]:]
        return text[bs[j][0]:] if j < len(bs) else ""
    return text


# ── apply / remove ──────────────────────────────────────────────────────────


def _pending_on(project_dir: Path, chapters: set[str]) -> list[dict]:
    from src.harness.text_edit import _pending_rows
    return [r for r in _pending_rows(project_dir) if r.get("chapter_id") in chapters]


def _after_write(project_dir: Path, chunk_ids: set[str], reason: str) -> dict:
    from src.harness.text_edit import _quiet_stdout, _realign
    from src.utils.file_io import load_chunk
    from web_ui.evaluations import evaluate_and_persist_chunk, mark_evaluation_stale

    for cid in sorted(chunk_ids):
        mark_evaluation_stale(project_dir, cid, reason)
    chapters = sorted({c.rsplit("_chunk_", 1)[0] for c in chunk_ids})
    realigned, errors = _realign(project_dir, chapters)
    eval_errors = []
    for cid in sorted(chunk_ids):
        try:
            with _quiet_stdout():
                evaluate_and_persist_chunk(project_dir,
                                           load_chunk(project_dir / "chunks" / f"{cid}.json"))
        except Exception as exc:  # noqa: BLE001 - the text landed; report the evaluator
            eval_errors.append({"chunk_id": cid, "error": str(exc)})
    return {"chapters_realigned": realigned, "realign_errors": errors,
            "evaluation_errors": eval_errors}


def apply(project_dir: Path, ids: Optional[list[str]] = None, dry_run: bool = False) -> dict:
    """Insert the approved figures (or the ones named). All are planned first;
    if one cannot be placed, nothing is written."""
    from src.image_pass.apply import copy_atomic
    from src.quotations.apply import _write_chunk_snapshot
    from src.utils.file_io import load_chunk, save_chunk

    project_dir = Path(project_dir)
    plan = load_plan(project_dir)
    figs = [f for f in plan.get("figures", [])
            if (f["id"] in ids if ids else f.get("status") == "approved")]
    if ids:
        missing = set(ids) - {f["id"] for f in figs}
        if missing:
            return {"status": "error", "error": f"no such figure(s): {sorted(missing)}"}
    if not figs:
        return {"status": "ok", "dry_run": dry_run, "planned": [], "refused": [],
                "instructions": "Nothing to insert: approve figures first (board or `figures set`)."}
    planned = [plan_insert(project_dir, f) for f in figs]
    refused = [p for p in planned if not p["ok"]]
    ok = [p for p in planned if p["ok"]]
    fig_by = _by_id(plan)
    source_path = project_dir / "source.txt"
    source = source_path.read_text(encoding="utf-8") if source_path.exists() else None
    if source is not None:
        for p in list(ok):
            at, err = _source_place(source, fig_by[p["id"]]["anchor_en"], p)
            if err:
                ok.remove(p)
                refused.append({"ok": False, "id": p["id"], "why": err})
            else:
                source = _insert(source, at, p["en_insert"])
    if refused or dry_run:
        return {"status": "error" if refused and not dry_run else "ok", "dry_run": dry_run,
                "write": False, "planned": ok, "refused": refused,
                "instructions": ("Fix the refused figures and run again; nothing was written."
                                 if refused else "Run again without --dry-run to insert.")}
    chapters = {p["chapter_id"] for p in ok}
    pending = _pending_on(project_dir, chapters)
    if pending:
        return {"status": "error", "write": False,
                "error": "the reader has unapplied Saves in these chapters, which the realign "
                         "would hide; press Apply corrections in the reader first",
                "chapters": sorted({r.get('chapter_id') for r in pending})}

    # The pictures first: a copy that fails leaves the text untouched.
    (project_dir / "images").mkdir(exist_ok=True)
    try:
        for p in ok:
            fig = fig_by[p["id"]]
            copy_atomic(Path(fig["src"]), project_dir / fig["image"])
    except OSError as exc:
        return {"status": "error", "write": False,
                "error": f"copying the pictures failed ({exc}); no text was written"}
    # Within a chunk, insert from the end so earlier offsets stay good; figures in
    # one place go in last first, which leaves them in the plan's order.
    by_chunk: dict[str, list[dict]] = {}
    for p in ok:
        by_chunk.setdefault(p["chunk_id"], []).append(p)
    ts = time.strftime("%Y%m%dT%H%M%S")
    backups = []
    for cid, ps in by_chunk.items():
        path = project_dir / "chunks" / f"{cid}.json"
        backups.append(str(_write_chunk_snapshot(project_dir, cid.rsplit("_chunk_", 1)[0],
                                                 cid, path, ts)))
        chunk = load_chunk(path)
        src, tgt = chunk.source_text, chunk.translated_text
        for p in reversed(sorted(ps, key=lambda p: p["en_at"])):
            src = _insert(src, p["en_at"], p["en_insert"])
        for p in reversed(sorted(ps, key=lambda p: p["es_at"])):
            tgt = _insert(tgt, p["es_at"], p["es_insert"])
        chunk.source_text, chunk.translated_text = src, tgt
        save_chunk(chunk, path)
    if source is not None:
        _write_atomic(source_path, source)
    stamp = datetime.now().isoformat(timespec="seconds")
    for p in ok:
        fig = fig_by[p["id"]]
        fig.update({"status": "inserted", "inserted_at": stamp, "chunk_id": p["chunk_id"]})
    save_plan(project_dir, plan)
    after = _after_write(project_dir, set(by_chunk), "figures inserted by harness figures apply")
    return {"status": "ok" if not after["realign_errors"] else "partial", "dry_run": False,
            "write": True, "inserted": [p["id"] for p in ok], "backups": backups, **after,
            "instructions": "Inserted. Rebuild the EPUB (`harness epub`) to see them there."}


def remove(project_dir: Path, ids: list[str], dry_run: bool = False) -> dict:
    """Take inserted figures out of the source, the chunks and images/."""
    from src.quotations.apply import _write_chunk_snapshot
    from src.utils.file_io import load_chunk, save_chunk

    project_dir = Path(project_dir)
    plan = load_plan(project_dir)
    have = _by_id(plan)
    figs = [have[i] for i in ids if i in have]
    if len(figs) != len(ids):
        return {"status": "error", "error": f"no such figure(s): {sorted(set(ids) - set(have))}"}
    not_in = [f["id"] for f in figs if f.get("status") != "inserted"]
    if not_in:
        return {"status": "error", "error": f"not inserted: {not_in}; nothing to remove"}
    touched: set[str] = set()
    found = {}
    for path in _chunk_paths(project_dir):
        c = _chunk_json(path)
        for f in figs:
            token = f"[IMAGE:{f['image']}"
            if token in (c.get("source_text") or "") or token in (c.get("translated_text") or ""):
                found.setdefault(f["id"], []).append(path.stem)
                touched.add(path.stem)
    if dry_run:
        return {"status": "ok", "dry_run": True, "found": found}
    chapters = {c.rsplit("_chunk_", 1)[0] for c in touched}
    pending = _pending_on(project_dir, chapters)
    if pending:
        return {"status": "error", "error": "the reader has unapplied Saves in these chapters; "
                "press Apply corrections in the reader first"}
    ts = time.strftime("%Y%m%dT%H%M%S")
    for cid in sorted(touched):
        path = project_dir / "chunks" / f"{cid}.json"
        _write_chunk_snapshot(project_dir, cid.rsplit("_chunk_", 1)[0], cid, path, ts)
        chunk = load_chunk(path)
        for f in figs:
            chunk.source_text = _strip_figure(chunk.source_text or "", f["image"])
            chunk.translated_text = _strip_figure(chunk.translated_text or "", f["image"])
        save_chunk(chunk, path)
    source_path = project_dir / "source.txt"
    if source_path.exists():
        s = source_path.read_text(encoding="utf-8")
        for f in figs:
            s = _strip_figure(s, f["image"])
        _write_atomic(source_path, s)
    for f in figs:
        img = project_dir / f["image"]
        if img.exists():
            img.unlink()
        f["status"] = "draft"
        f.pop("inserted_at", None)
    save_plan(project_dir, plan)
    after = _after_write(project_dir, touched, "figures removed by harness figures remove") \
        if touched else {}
    return {"status": "partial" if after.get("realign_errors") else "ok",
            "removed": [f["id"] for f in figs], "chunks": sorted(touched), **after}


def status(project_dir: Path) -> dict:
    plan = load_plan(project_dir)
    figs = plan.get("figures", [])
    counts: dict[str, int] = {}
    for f in figs:
        counts[f.get("status", "draft")] = counts.get(f.get("status", "draft"), 0) + 1
    return {"plan": str(plan_path(project_dir)), "source": plan.get("source"), "counts": counts,
            "figures": [{k: f.get(k) for k in ("id", "status", "chapter_id", "subject",
                                                 "captions_en", "captions_es", "anchor_en")}
                        for f in figs]}


# ── the board (the image board's scans workspace, /image-pass/<id>) ───────


def chapter_list(project_dir: Path) -> list[dict]:
    """``[{chapter_id, heading}]`` in book order: the heading is the
    chapter's title, number and name."""
    out = []
    for chapter, chunks in chapters_en(project_dir):
        title = _title_text(chunks[0][1]) if chunks else ""
        out.append({"chapter_id": chapter, "heading": title[:90] or chapter})
    return out


def paragraphs(project_dir: Path, chapter_id: str) -> list[dict]:
    """The chapter's English paragraphs a figure can follow: ``[{anchor, text}]``
    (images, captions and the heading left out; an anchor that would open more
    than one paragraph is left out too, since it could not be placed). The place
    under the title comes last, so the first entry is still a paragraph."""
    out = []
    for chapter, chunks in chapters_en(project_dir):
        if chapter != chapter_id:
            continue
        for n, (chunk_id, text) in enumerate(chunks):
            bs = blocks(text)
            seen: dict[str, int] = {}
            for _, _, blk in bs:
                seen[_anchor_of(blk)] = seen.get(_anchor_of(blk), 0) + 1
            title = _title_blocks(text) if n == 0 else []
            for b in bs:
                blk = b[2]
                a = _anchor_of(blk)
                if b in title or blk.startswith("[") or seen[a] > 1:
                    continue
                out.append({"anchor": a, "chunk_id": chunk_id, "text": blk[:400]})
        heading = _title_text(chunks[0][1]) if chunks else ""
        if heading:
            out.append({"anchor": HEADING_ANCHOR, "chunk_id": chunks[0][0],
                        "text": heading[:400]})
    return out


def board_state(project_dir: Path) -> dict:
    """Every figure with the place it would land on each side (a dry run of
    :func:`plan_insert` and of source.txt, or why it cannot be placed yet)."""
    project_dir = Path(project_dir)
    plan = load_plan(project_dir)
    source_path = project_dir / "source.txt"
    source = source_path.read_text(encoding="utf-8") if source_path.exists() else None
    rows = []
    for f in plan.get("figures", []):
        row = {k: f.get(k) for k in ("id", "image", "captions_en", "captions_es", "alt_en",
                                      "alt_es", "chapter_id", "anchor_en", "subject", "status",
                                      "doubtful_en", "leaf", "facing_page", "inserted_at")}
        if f.get("status") != "inserted":
            p = plan_insert(project_dir, f, captions=False)
            why = p.get("why")
            if p["ok"] and source is not None:
                why = _source_place(source, f["anchor_en"], p)[1]
            if why:
                row["problem"] = why
            else:
                row["preview"] = {k: p[k] for k in ("en_context", "es_context")}
            caps_es = f.get("captions_es") or []
            if len(caps_es) != len(f.get("captions_en") or []) or not all(c.strip() for c in caps_es):
                row["missing_es"] = True
        rows.append(row)
    return {"figures": rows, "chapters": chapter_list(project_dir), "source": plan.get("source")}


def picture_path(project_dir: Path, fid: str) -> Optional[Path]:
    """The figure's picture: the project's copy once inserted, else where it came from."""
    fig = _by_id(load_plan(project_dir)).get(fid)
    if not fig:
        return None
    for p in (Path(project_dir) / fig["image"], Path(fig.get("src") or "")):
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
            return p
    return None
