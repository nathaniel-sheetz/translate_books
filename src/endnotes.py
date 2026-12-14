"""
Endnotes: turn sentence-level ``footnote`` annotations into reader-facing
endnotes in the exported EPUB.

A ``footnote`` annotation's note text becomes an endnote. A superscript
reference marker is injected into the body of the chapter, and a "Notas"
section (grouped by chapter, numbered sequentially across the whole book) is
rendered for the back matter.

Marker placement convention:
    The note text may begin with (or contain) a ``[bracketed]`` token. That
    token is matched *verbatim* against the Spanish sentence and the marker is
    inserted immediately after the match -- so trailing punctuation belongs
    inside the brackets (``[by then,]`` -> ``...by then,<sup>N</sup> we'll...``).
    If there is no bracket, or the bracket text is not found in the sentence,
    the marker falls back to the end of the sentence. The bracket token itself
    is stripped from the displayed endnote text.

This module is intentionally free of any ``web_ui`` or ``epub_builder`` import
so it can be called from ``build_epub`` via a local import without a circular
dependency. The in-text ``{{ENDNOTE:N}}`` token it emits is rendered to a
``<sup>`` by ``epub_builder._render_body_blocks``.
"""

import json
import logging
import re
from html import escape
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

from src.annotations import store

logger = logging.getLogger(__name__)

# First [...] token anywhere in the note text. The captured group is the
# verbatim anchor (may include trailing punctuation, e.g. "then,").
_BRACKET_RE = re.compile(r'\[([^\]]*)\]')

# Underscore-wrapped italics, mirroring epub_builder._EM_RE, applied to the
# endnote display text after escaping.
_EM_RE = re.compile(r'(?<![A-Za-z0-9])_([^_\n]+?)_(?![A-Za-z0-9])')


class Endnote(NamedTuple):
    chapter_id: str
    es_idx: int
    number: int
    text: str


def _load_footnote_annotations(project_path: Path, chapter_id: str) -> Dict[int, List[str]]:
    """Return ``{es_idx: [content, ...]}`` for active ``footnote`` annotations.

    The append-only / tombstone / latest-wins rule lives in
    ``src.annotations.store`` (shared with the web UI's reader and the
    annotation-review CLI). That module has no ``web_ui`` import, so this
    module's no-circular-dependency constraint still holds.

    Ordering within a sentence is by ``(es_idx, sub_id)`` rather than the store's
    default ``timestamp`` ordering: endnote numbering must be stable across runs
    and independent of when each note happened to be written.
    """
    records = store.load_active(project_path, chapter_id=chapter_id, types=("footnote",))

    out: Dict[int, List[str]] = {}
    for rec in sorted(
        records,
        key=lambda r: (r.get("es_idx"), str(store.storage_sub_id(r.get("sub_id")))),
    ):
        out.setdefault(rec["es_idx"], []).append(rec.get("content") or "")
    return out


def _load_alignment_es_map(project_path: Path, chapter_id: str) -> Dict[int, str]:
    """Return ``{es_idx: es_sentence_text}`` from the chapter's alignment file."""
    path = project_path / "alignments" / f"{chapter_id}.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        logger.warning("Corrupt alignment file, skipping endnotes for %s", chapter_id)
        return {}
    out: Dict[int, str] = {}
    for a in (data.get("alignments") or []):
        if "es_idx" in a and "es" in a:
            out[a["es_idx"]] = a["es"]
    return out


def parse_endnote_content(content: str) -> Tuple[Optional[str], str]:
    """Split a note into ``(anchor, display_text)``.

    ``anchor`` is the verbatim text inside the first ``[...]`` token (or
    ``None`` if there is none / it is empty). ``display_text`` is the note with
    that one token removed and whitespace collapsed to single spaces.
    """
    m = _BRACKET_RE.search(content)
    if not m:
        return None, re.sub(r"\s+", " ", content).strip()
    anchor = m.group(1).strip()
    remainder = content[: m.start()] + content[m.end():]
    text = re.sub(r"\s+", " ", remainder).strip()
    return (anchor or None), text


def _injection_point(
    text: str, sent_start: int, sent_end: int, anchor: Optional[str]
) -> int:
    """Position in ``text`` to insert the marker for one endnote.

    After the anchor's first occurrence within the sentence span, or at the end
    of the sentence when there is no anchor / it is not found. Like the sentence
    itself, an anchor may cross a line break in the body.
    """
    if anchor:
        start, end = _sentence_span(text[sent_start:sent_end], anchor)
        if start != -1:
            return sent_start + end
    return sent_end


# Spaces, or a single line break with any indent around it.
_LOOSE_SPACE = r"(?:[^\S\n]*\n[^\S\n]*|[^\S\n]+)"


def _sentence_span(text: str, sentence: str) -> Tuple[int, int]:
    """``(start, end)`` of an aligned sentence in the body, or ``(-1, -1)``.

    An alignment row joins its pieces with spaces, so one that crosses a line
    break (``[QUOTE]`` on a line of its own, then the verse) is not in the body
    letter for letter: with no exact match, a space also matches one line break.
    Never a blank line: a row does not cross paragraphs.
    """
    start = text.find(sentence)
    if start != -1:
        return start, start + len(sentence)
    words = sentence.split()
    match = re.search(_LOOSE_SPACE.join(map(re.escape, words)), text) if words else None
    return match.span() if match else (-1, -1)


def build_endnote_artifacts(
    project_path: Path,
    ordered_chapters: List[Tuple[str, str]],
    *,
    start: int = 0,
) -> Tuple[Dict[str, str], List[Endnote]]:
    """Compute endnote markers and the numbered endnote list.

    Args:
        project_path: project root (contains ``annotations.jsonl`` / ``alignments/``).
        ordered_chapters: ``[(chapter_id, chapter_text), ...]`` in book order.
        start: how many notes precede this project's first one. A collection
            renders each member with the running total, so the numbers run on
            across the volume (the first note here is ``start + 1``).

    Returns:
        ``(injected_texts, entries)`` where ``injected_texts`` maps every input
        ``chapter_id`` to its text with ``{{ENDNOTE:N}}`` tokens inserted
        (unchanged when the chapter has no endnotes), and ``entries`` is the
        globally-numbered, book-ordered list of endnotes.

    Numbering and marker placement are computed together so the in-text markers
    and the rendered list can never drift: a note is numbered only when it has
    non-empty display text *and* its sentence is locatable in the body.
    """
    injected_texts: Dict[str, str] = {}
    entries: List[Endnote] = []
    counter = start

    for chapter_id, text in ordered_chapters:
        annotations = _load_footnote_annotations(project_path, chapter_id)
        if not annotations:
            injected_texts[chapter_id] = text
            continue

        es_map = _load_alignment_es_map(project_path, chapter_id)

        # Pass 1: find injection positions without assuming es_idx order matches
        # text order. Searching from text-start prevents silent note-dropping
        # when the translator reorganises sentences relative to the alignment.
        pending: List[Tuple[int, int, str]] = []  # (inject_pos, es_idx, display_text)
        for es_idx in sorted(annotations):
            sentence = es_map.get(es_idx)
            if not sentence:
                logger.warning(
                    "Endnote skipped: no aligned sentence for %s es_idx=%s",
                    chapter_id, es_idx,
                )
                continue

            sent_start, sent_end = _sentence_span(text, sentence)
            if sent_start == -1:
                logger.warning(
                    "Endnote skipped: sentence not found in body for %s es_idx=%s",
                    chapter_id, es_idx,
                )
                continue

            # A sentence may carry more than one footnote; inject each at its own
            # anchor (or the sentence end when the anchor is absent/not found).
            for content in annotations[es_idx]:
                anchor, display_text = parse_endnote_content(content)
                if not display_text:
                    continue  # legacy placeholder (e.g. bare "[Sancerre]")
                pending.append(
                    (_injection_point(text, sent_start, sent_end, anchor), es_idx, display_text)
                )

        # Pass 2: sort by text position and assign sequential numbers so the
        # in-text markers always read 1, 2, 3, … regardless of es_idx order.
        pending.sort(key=lambda x: x[0])
        insertions: List[Tuple[int, int]] = []
        for inject_pos, es_idx, display_text in pending:
            counter += 1
            insertions.append((inject_pos, counter))
            entries.append(Endnote(chapter_id, es_idx, counter, display_text))

        if not insertions:
            injected_texts[chapter_id] = text
            continue

        # Splice tokens into the original text by ascending position.
        parts: List[str] = []
        last = 0
        for pos, number in sorted(insertions):
            parts.append(text[last:pos])
            parts.append(f"{{{{ENDNOTE:{number}}}}}")
            last = pos
        parts.append(text[last:])
        injected_texts[chapter_id] = "".join(parts)

    return injected_texts, entries


def render_endnotes_xhtml(
    entries: List[Endnote],
    chapter_headings: Dict[str, str],
    chapter_files: Dict[str, str],
    section_heading: str = "Notas",
    *,
    work_titles: Optional[Dict[str, str]] = None,
) -> str:
    """Render the back-matter "Notas" section as XHTML.

    Grouped by chapter (in book order), one ``<p class="endnote">`` per note.
    Each number links back to its in-text marker (``#enref-N``) and carries an
    ``id="en-N"`` so the marker can link forward to it.

    ``work_titles`` (a collection build) maps each chapter key to its work's
    title: the notes are then grouped by work (``<h2>``) and then by chapter
    (``<h3>``), and a one-chapter work whose chapter heading is its title gets
    no chapter heading under it.
    """
    body: List[str] = [f"<h1>{escape(section_heading)}</h1>"]

    # entries are already book-ordered with chapters contiguous; dict preserves
    # first-seen order for the per-chapter grouping.
    grouped: Dict[str, List[Endnote]] = {}
    for e in entries:
        grouped.setdefault(e.chapter_id, []).append(e)

    current_work = None
    for chapter_id, notes in grouped.items():
        heading = chapter_headings.get(chapter_id, chapter_id)
        if work_titles is None:
            body.append(f"<h2>{escape(heading)}</h2>")
        else:
            work = work_titles.get(chapter_id, "")
            if work != current_work:
                body.append(f"<h2>{escape(work)}</h2>")
                current_work = work
            if heading.casefold() != work.casefold():
                body.append(f"<h3>{escape(heading)}</h3>")
        href_base = chapter_files.get(chapter_id, "")
        if not href_base:
            logger.warning("No chapter file mapped for %s — back-links will be fragment-only", chapter_id)
        for e in notes:
            text_html = _EM_RE.sub(r"<em>\1</em>", escape(e.text))
            back = f"{href_base}#enref-{e.number}"
            body.append(
                f'<p class="endnote">'
                f'<a id="en-{e.number}" href="{escape(back)}">{e.number}.</a> '
                f"{text_html}</p>"
            )

    parts = [
        '<?xml version="1.0" encoding="utf-8"?>',
        "<!DOCTYPE html>",
        '<html xmlns="http://www.w3.org/1999/xhtml">',
        "<head><title>{}</title>"
        '<link rel="stylesheet" type="text/css" href="style.css"/>'
        "</head>".format(escape(section_heading)),
        "<body>",
        *body,
        "</body>",
        "</html>",
    ]
    return "\n".join(parts)
