"""
EPUB builder module for packaging translated chapters with images.

Reads per-chapter .txt files (containing [IMAGE:...] placeholders),
resolves images from the project images/ directory, and produces
a valid EPUB 3 file.
"""

import json
import logging
import mimetypes
import re
import shutil
import tempfile
from html import escape, unescape
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

from ebooklib import epub

from src.book_splitter import roman_to_int
from src.utils.text_utils import (
    is_caption_block,
    is_quote_block,
    strip_caption_marker,
    strip_quote_marker,
)
from src.utils.verse import is_verse_block

logger = logging.getLogger(__name__)

_IMAGE_RE = re.compile(r'\[IMAGE:(images/[^:\]]+)(?::([^\]]*))?\]')
_CHAPTER_NUM_RE = re.compile(r'chapter_(\d+)\.txt$', re.IGNORECASE)
_CHUNK_FILE_RE = re.compile(r'^(.+)_chunk_\d+\.json$')
_HEADING_RE = re.compile(
    r'^(?:(\w+)\s+)?([IVXLCDM\d]+)\.?\s*$', re.IGNORECASE
)
# A heading and its title on ONE line, as an HTML/EPUB ingest keeps it:
# "CAPÍTULO I. WATHO.", "CAPÍTULO III CÓMO ROJITO ZORRO...", "Chapter 2 — Title".
# The numeral is case-sensitive (upper-case Roman or digits) so a lower-case word
# after the label ("Capítulo di...") is never read as a numeral; the label is
# checked against _INLINE_HEADING_LABELS by the caller.
_INLINE_LABELED_HEADING_RE = re.compile(
    r'^(\w+)\s+([IVXLCDM]+|\d+)(?:\s*[.:—–-])?\s+(\S.*)$'
)
# A numbered title with no label word: "1. Cuates", "IV. THE STORM".
_INLINE_NUMBERED_HEADING_RE = re.compile(r'^(\d{1,3}|[IVXLCDM]+)\.\s+(\S.*)$')
# Words that may open a one-line heading. Kept short on purpose: any word here
# followed by a numeral and a title is split into heading + subtitle.
_INLINE_HEADING_LABELS = frozenset({
    'capítulo', 'capitulo', 'chapter', 'lección', 'leccion', 'lesson',
    'sermón', 'sermon', 'parte', 'part', 'libro', 'book', 'canto',
    'chapitre', 'kapitel', 'capitolo', 'capítol', 'hoofdstuk',
})
# Line-length cap for the no-label form, so a numbered list item or a long
# opening sentence ("1. Take the flour and...") is not promoted to a heading.
_INLINE_NUMBERED_MAX_LEN = 120
# Highest chapter number a one-line heading may state; above it the "numeral" is
# a word that happens to be a Roman numeral ("CAPÍTULO MI PROPIO CUENTO").
_INLINE_MAX_NUMBER = 199
_HR_RE = re.compile(r'^-{3,}$')
_EM_RE = re.compile(r'(?<![A-Za-z0-9])_([^_\n]+?)_(?![A-Za-z0-9])')
# Kept as a module constant so it can be used inside f-string expressions
# (a backslash-bearing literal is illegal in an f-string expr before Py 3.12).
_EM_REPL = r'<em>\1</em>'
# In-text endnote marker token emitted by src.endnotes; rendered to a linked
# superscript. Substituted after html.escape() (the {{...}} token is escape-safe).
_ENDNOTE_RE = re.compile(r'\{\{ENDNOTE:(\d+)\}\}')
_ENDNOTE_SUP = (
    r'<sup class="endnote-ref">'
    r'<a id="enref-\1" href="endnotes.xhtml#en-\1">\1</a></sup>'
)

# Build targets. ``kindle`` is the KDP upload: no live links, no [LIBRE] blocks
# (KDP bans links to forms and treats self-promotion harshly). ``libre`` is the
# free-library download: live links, the house license on the copyright page,
# and a required edition version on the title page.
KINDLE = 'kindle'
LIBRE = 'libre'
TARGETS = (KINDLE, LIBRE)

# Markup understood only in the generated pages (translator note, copyright
# page, Sobre este libro), never in chapter text:
#   [LIBRE] / [KINDLE] at the start of a block -> the block is kept only in that target
#   [texto](https://...)                        -> a link (live in libre, text in kindle)
#   {{SITIO}} / {{COMENTARIOS}}                  -> the house site / feedback URL
_TARGET_TAG_RE = re.compile(r'^\[(LIBRE|KINDLE)\][ \t]*\n?', re.IGNORECASE)
_LINK_RE = re.compile(r'\[([^\[\]\n]+)\]\(((?:https?://|mailto:)[^\s()]+)\)')
_EMPTY_LINK_RE = re.compile(r'\[([^\[\]\n]+)\]\(\s*\)')
_PAGE_VAR_RE = re.compile(r'\{\{(SITIO|COMENTARIOS)\}\}')
_DEFAULT_EDITION_LABEL = 'Versión {version} ({status})'
_DEFAULT_LICENSE_STATEMENT = 'Esta traducción se publica bajo la licencia [{name}]({url}).'
# A modernize-mode book brings an old Spanish text up to date; it is not a translation.
_DEFAULT_LICENSE_STATEMENT_MODERNIZED = 'Esta edición se publica bajo la licencia [{name}]({url}).'

# Characters Windows reserves in a filename. ':' is the dangerous one here --
# NTFS reads it as the alternate-data-stream separator, so a title like
# "Bambi: Una vida en el bosque" writes the EPUB into a hidden stream on a
# 0-byte file named "Bambi", where the glob("*.epub") in epub_status /
# download_epub can never see it and the UI keeps serving the previous build.
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def epub_filename(title: str, fallback: str) -> str:
    """Derive a filesystem-safe ``<name>.epub`` from a book title.

    Reserved characters collapse to ``-`` FIRST, before any pathlib call. Order
    matters on Windows: ``Path("R: The Movie").name`` is ``" The Movie"``,
    because pathlib reads a leading ``<letter>:`` as a drive spec and discards
    it -- so sanitizing after ``.name`` would silently eat the first character of
    such a title. Trailing dots and spaces are stripped because Windows would
    strip them from a stem that ended that way (the appended ``.epub`` already
    prevents the *written* name from ending in ``.`` or space). Falls back to
    *fallback* (the project slug) only when the stem is empty after that (e.g.
    ``""``, ``"..."``, whitespace) -- a reserved-only title like ``"???"``
    becomes ``---.epub``.
    """
    stem = _UNSAFE_FILENAME_RE.sub("-", title or "")
    # No separator or drive spec survives the substitution above, so ``.name``
    # cannot truncate a real title here -- it stays as a belt-and-braces
    # guarantee that the result is a single path component and nothing more.
    stem = Path(stem).name.rstrip(". ")
    return f"{stem or fallback}.epub"


def default_epub_path(
    project_path: Path, title: str, *, target: str = 'kindle', site_slug: Optional[str] = None,
) -> Path:
    """Where a build of ``target`` lands when no output path is given.

    Kindle: ``<project>/<Spanish title>.epub``, as every build path always wrote.
    Libre: ``<project>/libre/<site_slug>.epub``, so the two builds never
    overwrite each other and the file is named as the site's release asset.
    """
    project_path = Path(project_path)
    if target == 'libre':
        return project_path / 'libre' / f"{site_slug or project_path.name}.epub"
    return project_path / epub_filename(title, project_path.name)

# Default configuration for synthesizing a chapter heading when the chapter
# text does not begin with a recognizable numeral line. Override per project
# via the "chapter_heading" key in project.json, e.g.:
#   "chapter_heading": {"label": "Capítulo", "numeral_style": "arabic"}
# Set "label" to "" (empty string) to emit just the numeral with no word.
# Set "promote_subtitles" to false for numeral-only books (no chapter titles)
# so a short opening paragraph is not mistaken for an <h2> subtitle.
_DEFAULT_HEADING_CONFIG: Dict[str, Any] = {
    "label": "Chapter",
    "numeral_style": "arabic",  # "arabic" or "roman"
    "promote_subtitles": True,
}

# Synthesized chapter label per target language, keyed by the primary subtag of the
# EPUB's dc:language. Without this a Spanish book renders "Chapter 1" above its own
# Spanish subtitle unless the project happens to set chapter_heading explicitly. A
# language with no entry here falls through to _DEFAULT_HEADING_CONFIG's "Chapter".
_CHAPTER_LABELS_BY_LANGUAGE: Dict[str, str] = {
    "es": "Capítulo",
    "fr": "Chapitre",
    "de": "Kapitel",
    "it": "Capitolo",
    "pt": "Capítulo",
    "ca": "Capítol",
    "nl": "Hoofdstuk",
    "en": "Chapter",
}

_DEFAULT_TRANSLATOR_HEADING = "Nota del traductor"
_DEFAULT_ABOUT_BOOK_HEADING = "Sobre este libro"


class EpubBuildResult(NamedTuple):
    path: Path
    included: List[str]
    skipped: List[str]


class PageMarkup(NamedTuple):
    """How a generated page's markup resolves in one build: its target and variables."""
    target: str = KINDLE
    #: ``SITIO`` / ``COMENTARIOS`` -> URL (``""`` when unset).
    variables: Dict[str, str] = {}


def _select_target_blocks(body: str, target: str) -> str:
    """Keep untagged blocks and the blocks tagged for ``target``, tags stripped."""
    kept: List[str] = []
    for block in re.split(r'\n\s*\n', body):
        stripped = block.strip()
        m = _TARGET_TAG_RE.match(stripped)
        if m is None:
            kept.append(block)
        elif m.group(1).lower() == target:
            kept.append(stripped[m.end():])
    return '\n\n'.join(kept)


def _prepare_page_body(body: str, markup: Optional[PageMarkup], *, warn: bool = True) -> str:
    """Resolve a generated page's target blocks and variables for one build.

    ``markup=None`` returns the body untouched. A variable with no value is
    replaced by nothing (with a warning), and a link left with no URL collapses
    to its text, so a missing setting never ships as literal markup.
    """
    if markup is None:
        return body
    body = _select_target_blocks(body, markup.target)

    def _var(m: 're.Match[str]') -> str:
        value = markup.variables.get(m.group(1), '')
        if not value and warn:
            logger.warning("{{%s}} has no value (set it in prompts/publish_defaults.json); "
                           "its link is left as plain text", m.group(1))
        return value

    body = _PAGE_VAR_RE.sub(_var, body)
    return _EMPTY_LINK_RE.sub(r'\1', body)


def page_variables(
    publish: Optional[Dict[str, Any]],
    site_slug: Optional[str],
    edition: Optional[Dict[str, str]],
) -> Dict[str, str]:
    """``{{SITIO}}`` and ``{{COMENTARIOS}}`` from the house settings.

    The feedback URL gets ``libro=<site_slug>`` and ``edicion=<status>``, the
    hidden fields the feedback form pre-fills from.
    """
    from urllib.parse import urlencode

    site = (publish or {}).get('site') or {}
    feedback = (site.get('feedback_url') or '').strip()
    if feedback:
        params = {'libro': site_slug or ''}
        if edition and edition.get('status'):
            params['edicion'] = edition['status']
        feedback += ('&' if '?' in feedback else '?') + urlencode(params)
    return {'SITIO': (site.get('url') or '').strip(), 'COMENTARIOS': feedback}


def edition_label(edition: Optional[Dict[str, str]], fmt: Optional[str] = None) -> str:
    """``{"version": "1.2", "status": "beta"}`` -> ``"Versión 1.2 (beta)"``; ``""`` without a version.

    With no status, an empty ``()`` the format leaves behind is dropped.
    """
    if not edition or not (edition.get('version') or '').strip():
        return ''
    values = {'version': edition['version'].strip(),
              'status': (edition.get('status') or '').strip()}
    try:
        label = (fmt or _DEFAULT_EDITION_LABEL).format(**values)
    except (KeyError, IndexError, ValueError):
        # A placeholder the house format names wrongly must not fail every build.
        label = _DEFAULT_EDITION_LABEL.format(**values)
    return re.sub(r'\s*\(\s*\)', '', label).strip()


def _int_to_roman(n: int) -> str:
    """Convert a positive integer to its Roman numeral representation."""
    if n <= 0:
        return str(n)
    pairs = [
        (1000, 'M'), (900, 'CM'), (500, 'D'), (400, 'CD'),
        (100, 'C'), (90, 'XC'), (50, 'L'), (40, 'XL'),
        (10, 'X'), (9, 'IX'), (5, 'V'), (4, 'IV'), (1, 'I'),
    ]
    out = []
    for value, sym in pairs:
        while n >= value:
            out.append(sym)
            n -= value
    return ''.join(out)


def _resolve_heading_config(
    config: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Merge a user-supplied heading config with defaults."""
    merged = dict(_DEFAULT_HEADING_CONFIG)
    if config:
        if 'label' in config and config['label'] is not None:
            merged['label'] = str(config['label'])
        if config.get('numeral_style') in ('arabic', 'roman'):
            merged['numeral_style'] = config['numeral_style']
        if 'promote_subtitles' in config:
            merged['promote_subtitles'] = bool(config['promote_subtitles'])
    return merged


def _apply_language_default_label(
    config: Optional[Dict[str, Any]],
    language: str,
) -> Optional[Dict[str, Any]]:
    """Fill in a target-language chapter label when nothing else set one.

    Precedence: an explicit label (from the caller or project.json) always wins --
    including "", which means "numeral only" and must not be overwritten. Only when
    no label was chosen at all do we derive one from the EPUB's language.
    """
    if config and config.get('label') is not None:
        return config
    label = _CHAPTER_LABELS_BY_LANGUAGE.get((language or '').split('-')[0].lower())
    if label is None:
        return config  # unknown language -> _DEFAULT_HEADING_CONFIG's "Chapter"
    merged = dict(config or {})
    merged['label'] = label
    return merged


def synthesize_chapter_heading(
    chapter_number: int,
    config: Optional[Dict[str, Any]] = None,
) -> str:
    """Build a chapter heading string like 'Capítulo 1' or 'III'.

    Args:
        chapter_number: 1-based chapter index.
        config: Optional override of {"label": str, "numeral_style": str}.
    """
    cfg = _resolve_heading_config(config)
    label = cfg['label'].strip()
    if cfg['numeral_style'] == 'roman':
        numeral = _int_to_roman(chapter_number)
    else:
        numeral = str(chapter_number)
    if label:
        return f'{label} {numeral}'
    return numeral


def _first_nonempty_line(text: str) -> str:
    """Return the first non-blank, non-image line of ``text`` (stripped), or ''.

    For front/back matter the splitter prepends the section heading to the body,
    so after translation this line *is* the translated heading (e.g. 'Prólogo').
    Skip ``[IMAGE:...]`` placeholder lines, which the splitter may prepend ahead
    of the heading, and ``[CAPTION]`` lines belonging to such an image: neither
    is ever a valid section label. A ``[QUOTE]`` line means the section opens on
    a quoted passage, not a heading, so the answer is ''.
    """
    for line in (text or '').split('\n'):
        stripped = line.strip()
        if stripped and not _IMAGE_RE.match(stripped) and not is_caption_block(stripped):
            return '' if is_quote_block(stripped) else stripped
    return ''


def _normalize_heading(matched_line: str) -> str:
    """Render a detected heading in canonical form.

    'SERMÓN I.' -> 'Sermón I'
    'CHAPTER XVII' -> 'Chapter XVII'
    'I' -> 'I'
    """
    m = _HEADING_RE.match(matched_line.strip())
    if not m:
        return matched_line.strip().rstrip('.')
    label, numeral = m.group(1), m.group(2)
    if label:
        return f'{label.capitalize()} {numeral.upper()}'
    return numeral.upper()


# Small words left lowercase in the middle of a title-cased all-caps line.
_TITLE_SMALL_WORDS = frozenset({
    'a', 'al', 'an', 'and', 'at', 'con', 'de', 'del', 'e', 'el', 'en', 'for',
    'from', 'in', 'la', 'las', 'los', 'o', 'of', 'on', 'or', 'para', 'por',
    'sin', 'sobre', 'the', 'to', 'u', 'un', 'una', 'unas', 'unos', 'with', 'y',
})

# Standard Roman numerals only (avoids treating words like CIVIL as numerals).
_ROMAN_NUMERAL_RE = re.compile(
    r'^M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$',
    re.IGNORECASE,
)


# Well-formed Roman numerals that are ordinary words in a title and never a
# realistic chapter number ("MI PROPIO CUENTO" -> "Mi Propio Cuento", not "MI").
_ROMAN_LOOKALIKE_WORDS = frozenset({'mi', 'di'})


def _is_roman_numeral(token: str) -> bool:
    """True when ``token`` is a well-formed Roman numeral (I..MMMCMXCIX)."""
    return bool(token) and bool(_ROMAN_NUMERAL_RE.fullmatch(token))


def _heading_numeral_value(token: str) -> Optional[int]:
    """The chapter number a heading's own numeral states (``III`` -> 3), else None."""
    if token.isdigit():
        return int(token) or None
    if _is_roman_numeral(token):
        return roman_to_int(token)
    return None


def _normalize_allcaps_title(text: str) -> str:
    """Title-case an ALL-CAPS subtitle; leave mixed-/lower-case text alone.

    'ANTES DE LA TORMENTA' -> 'Antes de la Tormenta'
    '¡GLORIA A DIOS!' -> '¡Gloria a Dios!'
    'OCEANUS' -> 'Oceanus'
    'EPISODE IV' -> 'Episode IV'  (Roman numerals stay uppercase)
    'Hay un Dios.' -> 'Hay un Dios.'  (unchanged)
    """
    if not text:
        return text
    letters = [c for c in text if c.isalpha()]
    if not letters or not all(c.isupper() for c in letters):
        return text

    words = text.split(' ')
    out: List[str] = []
    for i, word in enumerate(words):
        if not word:
            out.append(word)
            continue
        core = ''.join(c for c in word if c.isalpha()).lower()
        if _is_roman_numeral(core) and core not in _ROMAN_LOOKALIKE_WORDS:
            out.append(''.join(c.upper() if c.isalpha() else c for c in word))
            continue
        lowered = word.lower()
        if i > 0 and core in _TITLE_SMALL_WORDS:
            out.append(lowered)
            continue
        chars = list(lowered)
        for j, c in enumerate(chars):
            if c.isalpha():
                chars[j] = c.upper()
                break
        out.append(''.join(chars))
    return ' '.join(out)


_DEFAULT_CSS = """\
img { max-width: 100%; height: auto; }
div.image { text-align: center; margin: 1em 0; }
h1, h2 { text-align: center; }
p { text-indent: 1.5em; margin-top: 0.25em; margin-bottom: 0.25em; }
figure {
    margin: 1em 0;
    padding: 0;
    text-align: center;
    page-break-inside: avoid;
    break-inside: avoid;
}
figcaption, p.caption {
    text-align: center;
    text-indent: 0;
    font-size: 0.85em;
    line-height: 1.3;
    margin: 0.3em 0 0;
}
hr { margin: 1.5em auto; width: 40%; }
div.verse { margin: 1em 1.5em; }
div.verse p.verse-line {
    text-indent: -2em;
    padding-left: 2em;
    margin: 0;
    line-height: 1.35;
}
blockquote.quote { margin: 1em 1.5em; }
blockquote.quote p { text-indent: 0; }
blockquote.quote div.verse { margin: 0 0 0.75em 0; }
blockquote.quote div.verse:last-child { margin-bottom: 0; }
nav ol { list-style: none; padding-left: 0; }
nav ol ol { padding-left: 1.5em; }
sup.endnote-ref { vertical-align: super; font-size: 0.75em; line-height: 0; }
sup.endnote-ref a { text-decoration: none; color: inherit; }
p.endnote { text-indent: 0; margin: 0.4em 0; }
p.endnote a { text-decoration: none; }
section.frontispiece { margin: 0; padding: 0; text-align: center; }
section.frontispiece div.image { margin: 0; }
section.frontispiece img { max-width: 100%; max-height: 95vh; width: auto; height: auto; }
section.titlepage { text-align: center; margin-top: 20%; }
section.titlepage h1 { font-size: 1.8em; margin-bottom: 0.3em; }
section.titlepage p { text-indent: 0; text-align: center; }
p.titlepage-subtitle { font-size: 1.2em; font-style: italic; margin-bottom: 2em; }
p.titlepage-author { font-size: 1.2em; margin-bottom: 1.5em; }
p.titlepage-publisher { margin-top: 4em; font-size: 0.9em; }
p.titlepage-edition { margin-top: 1.5em; font-size: 0.85em; }
section.edition-notice p { text-indent: 0; font-size: 0.9em; margin: 0.6em 0; }
"""

# Appended to the stylesheet of a collection build only, so a single book's
# style.css stays byte-for-byte what it was.
_COLLECTION_CSS = """\
section.partpage { text-align: center; margin-top: 30%; }
section.partpage h1 { font-size: 1.6em; margin-bottom: 0.6em; }
section.partpage p { text-indent: 0; text-align: center; margin: 0.4em 0; }
p.partpage-original { font-size: 1.05em; }
p.partpage-author { font-size: 1.1em; margin-top: 1.2em; }
"""

_DEFAULT_TRANSLATOR_LABEL = "Traducción de"
_DEFAULT_TRANSLATOR_LABEL_MODERNIZED = "Edición modernizada por"
# Where the EPUB keeps the frontispiece picture, apart from every other image.
_FRONTISPIECE_DIR = "images/frontispiece"
_DEFAULT_EDITION_NOTICE_HEADING = "Créditos"


def parse_image_placeholders(text: str) -> List[Tuple[str, str, str]]:
    """
    Find all [IMAGE:...] placeholders in text.

    Returns:
        List of (full_match, relative_path, alt_text) tuples.
        alt_text is '' when not provided.
    """
    results = []
    for m in _IMAGE_RE.finditer(text):
        full_match = m.group(0)
        rel_path = m.group(1)
        alt_text = m.group(2) or ''
        results.append((full_match, rel_path, alt_text))
    return results


def _split_inline_heading(
    lines: List[str],
    cfg: Dict[str, Any],
    heading_config: Optional[Dict[str, Any]],
) -> Optional[Tuple[str, str]]:
    """Split a one-line ``LABEL NUMERAL[.] TITLE`` / ``NUMERAL. TITLE`` heading.

    Returns ``(heading, title)`` or None when the first line is not that shape.
    The number comes from the line itself, never from the chapter's position,
    so a front-matter page miscounted as a chapter cannot shift it.

    ``CAPÍTULO I. WATHO.`` -> ``("CAPÍTULO I", "WATHO.")``, or ``"Capítulo 1"``
    when the book's config sets that label with an explicit numeral style
    (the same rule a bare ``CAPÍTULO I`` line follows). ``1. Cuates`` ->
    ``("Capítulo 1", "Cuates")``: a label-less number takes the book's label,
    in the source's numeral style unless the config sets one.
    """
    first_line = lines[0].strip()
    # The heading must be a line of its own, not the start of a wrapped paragraph.
    if len(lines) > 1 and lines[1].strip():
        return None
    if len(first_line) >= 200:
        return None
    cfg_label = cfg['label'].strip()
    explicit_style = (heading_config or {}).get('numeral_style')
    if explicit_style not in ('arabic', 'roman'):
        explicit_style = None

    m = _INLINE_LABELED_HEADING_RE.match(first_line)
    if m:
        label, numeral, title = m.group(1), m.group(2), m.group(3).strip()
        known = _INLINE_HEADING_LABELS | {cfg_label.casefold()} if cfg_label else _INLINE_HEADING_LABELS
        number = _heading_numeral_value(numeral)
        if (label.casefold() in known and number is not None
                and number <= _INLINE_MAX_NUMBER
                and any(c.isalpha() for c in title)):
            if explicit_style and cfg_label and label.casefold() == cfg_label.casefold():
                heading = synthesize_chapter_heading(number, heading_config)
            else:
                heading = f'{label} {numeral}'
            return heading, title

    m = _INLINE_NUMBERED_HEADING_RE.match(first_line)
    if m and len(first_line) < _INLINE_NUMBERED_MAX_LEN:
        numeral, title = m.group(1), m.group(2).strip()
        number = _heading_numeral_value(numeral)
        # A lone L/C/D/M before a period is an initial ("M. Dupont", "C. S.
        # Lewis"), not a chapter number.
        initial = len(numeral) == 1 and numeral in 'LCDM'
        if (number is not None and number <= _INLINE_MAX_NUMBER and not initial
                and any(c.isalpha() for c in title)):
            style = explicit_style or ('arabic' if numeral.isdigit() else 'roman')
            return synthesize_chapter_heading(
                number, {**cfg, 'numeral_style': style}), title
    return None


def detect_chapter_heading(
    text: str,
    *,
    chapter_number: Optional[int] = None,
    heading_config: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str, str]:
    """
    Parse chapter heading and subtitle from text.

    Expected patterns:
        CHAPTER I\\n\\nThe Title\\n\\nbody...
        I\\n\\nUNA AND THE LION\\n\\nbody...

    When the first line is not a recognizable numeral and ``chapter_number``
    is provided, a heading is synthesized from ``heading_config`` (e.g.
    "Capítulo 1"). Leading blank lines and ``[IMAGE:...]`` ornaments are
    skipped; the next short non-image line becomes the subtitle when
    ``promote_subtitles`` is true (default).

    Set ``heading_config["promote_subtitles"]`` to false to skip subtitle
    promotion (numeral-only books whose short opening paragraphs would
    otherwise become a spurious ``<h2>``).

    When ``heading_config["numeral_style"]`` is set explicitly and the
    detected label matches the resolved label (``heading_config["label"]``,
    else the language default; case-insensitive), the heading's own numeral
    is rewritten in that style (``chapter_number`` is used only when the
    numeral does not parse). A source line of ``CAPÍTULO III`` with
    ``{"label": "Capítulo", "numeral_style": "arabic"}`` becomes
    ``Capítulo 3`` whatever ``chapter_number`` says. Labels that do not match (for example ``Sermón``) are
    left as written. Omitting ``numeral_style`` preserves the source numeral.

    For a chapter (``chapter_number`` given), a heading and title on one line
    are split apart (:func:`_split_inline_heading`): ``CAPÍTULO I. WATHO.``
    gives ``("CAPÍTULO I", "WATHO.")`` and ``1. Cuates`` gives
    ``("Capítulo 1", "Cuates")``, rather than a synthesized heading with the
    whole line stacked under it as the subtitle.

    Returns:
        (heading, subtitle, body) where heading/subtitle may be ''
        if no heading was detected and synthesis was not requested.
    """
    cfg = _resolve_heading_config(heading_config)
    promote_subtitles = bool(cfg.get('promote_subtitles', True))

    lines = text.split('\n')
    if not lines:
        return ('', '', text)

    first_line = lines[0].strip()
    heading_match = _HEADING_RE.match(first_line)

    inline = None
    if not heading_match and chapter_number is not None:
        inline = _split_inline_heading(lines, cfg, heading_config)

    if inline is not None:
        heading, inline_subtitle = inline
        idx = 1
        while idx < len(lines) and not lines[idx].strip():
            idx += 1
        return (heading, inline_subtitle, '\n'.join(lines[idx:]))

    if heading_match:
        detected_label = (heading_match.group(1) or "").strip()
        cfg_label = cfg["label"].strip()
        explicit_style = None
        if heading_config and heading_config.get("numeral_style") in (
            "arabic",
            "roman",
        ):
            explicit_style = heading_config["numeral_style"]
        # Honor an explicit numeral style for this book's own chapter label.
        # "CAPÍTULO III" with label "Capítulo" and style "arabic" becomes
        # "Capítulo 3". A different label ("Sermón I") is left untouched.
        # The number comes from the heading itself: chapter_number can be a
        # file position (no manifest) and be off by a preface.
        number = _heading_numeral_value(heading_match.group(2))
        if number is None:
            number = chapter_number
        if (
            explicit_style
            and number is not None
            and detected_label
            and cfg_label
            and detected_label.casefold() == cfg_label.casefold()
        ):
            heading = synthesize_chapter_heading(number, heading_config)
        else:
            heading = first_line
        idx = 1
    elif chapter_number is not None:
        # Synthesize a heading from the chapter number; after skipping blanks
        # and leading [IMAGE:...] ornaments, the next short line is promoted
        # to subtitle below (unless promote_subtitles is false).
        heading = synthesize_chapter_heading(chapter_number, heading_config)
        idx = 0
    else:
        return ('', '', text)

    # Skip blank lines, then any leading [IMAGE:...] header ornaments.
    # Gutenberg often puts a decorative chapter image between "Chapter N"
    # and the chapter title; those images must not block subtitle detection.
    while idx < len(lines) and not lines[idx].strip():
        idx += 1

    leading_images: List[str] = []
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not _IMAGE_RE.match(stripped):
            break
        leading_images.append(stripped)
        idx += 1
        while idx < len(lines) and not lines[idx].strip():
            idx += 1
        # A caption belonging to this ornament travels with it. Without this it
        # would sit between the ornament and the real title, and be promoted to
        # <h2> as the subtitle.
        if idx < len(lines) and is_caption_block(lines[idx].strip()):
            leading_images.append(lines[idx].strip())
            idx += 1
            while idx < len(lines) and not lines[idx].strip():
                idx += 1

    subtitle = ''
    if promote_subtitles and idx < len(lines):
        candidate = lines[idx].strip()
        # Subtitle should be a short text line, not a paragraph, image or caption
        if (
            candidate
            and not _IMAGE_RE.match(candidate)
            and not is_caption_block(candidate)
            and not is_quote_block(candidate)
            and len(candidate) < 200
        ):
            subtitle = candidate
            idx += 1

    # Skip blank lines after subtitle to find body start
    while idx < len(lines) and not lines[idx].strip():
        idx += 1

    rest = '\n'.join(lines[idx:])
    if leading_images:
        img_block = '\n\n'.join(leading_images)
        body = f'{img_block}\n\n{rest}' if rest else img_block
    else:
        body = rest
    return (heading, subtitle, body)


def _render_run(text: str) -> str:
    """Escape a text run, then promote the pipeline's inline markers.

    Promotes underscore-wrapped runs (the italic marker emitted by the ingest
    pipeline) to <em>, and {{ENDNOTE:N}} tokens to linked superscripts. Order
    matters: escape() leaves both untouched, so substituting after it is safe.
    """
    return _ENDNOTE_RE.sub(_ENDNOTE_SUP, _EM_RE.sub(_EM_REPL, escape(text)))


def _render_inline(text: str, links: Optional[str] = None) -> str:
    """:func:`_render_run`, plus ``[texto](url)`` links when ``links`` names a target.

    ``links=None`` (chapters) leaves the syntax as text. A ``libre`` build makes
    each one a live ``<a>``; a ``kindle`` build keeps only ``texto``. The text is
    split around each link before rendering, so an underscore in a URL never
    turns into ``<em>``.
    """
    if links is None:
        return _render_run(text)
    out: List[str] = []
    pos = 0
    for m in _LINK_RE.finditer(text):
        out.append(_render_run(text[pos:m.start()]))
        label = _render_run(m.group(1))
        out.append(f'<a href="{escape(m.group(2))}">{label}</a>' if links == LIBRE else label)
        pos = m.end()
    out.append(_render_run(text[pos:]))
    return ''.join(out)


def _render_quote_block(text: str, links: Optional[str] = None) -> str:
    """Render one block of a quoted passage (marker already stripped).

    A block with line breaks is verse and keeps each line, with the same markup
    as the unmarked verse branch, so a tagged stanza and an untagged one look
    alike (no line-length test: the marker already says it is set off). An
    ``[IMAGE:...]`` line is rendered as an image, never as escaped text.
    Anything else is one paragraph.
    """
    lines = [ln.strip() for ln in text.split('\n') if ln.strip()]
    if any(_IMAGE_RE.fullmatch(ln) for ln in lines):
        parts: List[str] = []
        for ln in lines:
            m = _IMAGE_RE.fullmatch(ln)
            if m:
                filename = Path(m.group(1)).name
                parts.append(
                    f'<div class="image"><img src="images/{escape(filename)}" '
                    f'alt="{escape(m.group(2) or "")}"/></div>'
                )
            else:
                parts.append(f'<p>{_render_inline(ln, links)}</p>')
        return '\n'.join(parts)
    if len(lines) > 1:
        verse_lines = [f'  <p class="verse-line">{_render_inline(ln, links)}</p>' for ln in lines]
        return '<div class="verse">\n' + '\n'.join(verse_lines) + '\n</div>'
    return f'<p>{_render_inline(lines[0] if lines else "", links)}</p>'


def _render_body_blocks(body: str, links: Optional[str] = None) -> List[str]:
    """
    Render a plain-text body into a list of XHTML block strings.

    Handles:
        - Paragraphs (blank-line separated) -> <p>
        - [IMAGE:...] placeholders (sole-block) -> <img> inside <div class="image">
        - An [IMAGE:...] block followed by a [CAPTION] block -> paired <figure>
        - A [CAPTION] block with no image above it -> <p class="caption">
        - A run of consecutive [QUOTE] blocks -> one <blockquote class="quote">
        - --- lines -> <hr />

    ``links`` is passed to :func:`_render_inline`: only the generated pages
    (translator note, copyright page, Sobre este libro) set it.
    """
    out: List[str] = []
    # Drop empties up front so the image branch's one-block lookahead lands on
    # real content rather than a blank.
    blocks = [b.strip() for b in re.split(r'\n\s*\n', body)]
    blocks = [b for b in blocks if b]

    i = 0
    while i < len(blocks):
        block = blocks[i]

        # Check if entire block is an image placeholder
        img_match = _IMAGE_RE.fullmatch(block)
        if img_match:
            rel_path = img_match.group(1)
            alt_text = img_match.group(2) or ''
            # Use just the filename for the src (images are stored flat in EPUB)
            filename = Path(rel_path).name
            img_tag = f'<img src="images/{escape(filename)}" alt="{escape(alt_text)}"/>'

            # A caption directly below the image is emitted as one <figure> so
            # the reader keeps the pair together across a page break
            # (page-break-inside: avoid); margin tuning alone cannot do that.
            # A plate of two or three birds has a caption for each: all of
            # them go in the one figcaption, a line apiece.
            j = i + 1
            while j < len(blocks) and is_caption_block(blocks[j]):
                j += 1
            if j > i + 1:
                caption = "<br/>".join(_render_inline(strip_caption_marker(b), links)
                                       for b in blocks[i + 1:j])
                out.append(
                    f'<figure>{img_tag}<figcaption>{caption}</figcaption></figure>'
                )
                i = j
                continue

            out.append(f'<div class="image">{img_tag}</div>')
            i += 1
            continue

        # Caption with no image directly above it (the image was dropped, or the
        # marker was applied to a standalone line). Dispatched ahead of the verse
        # branch: is_verse_block fires on two short lines, which would otherwise
        # render a two-line caption as a stanza.
        if is_caption_block(block):
            caption = _render_inline(strip_caption_marker(block), links)
            out.append(f'<p class="caption">{caption}</p>')
            i += 1
            continue

        # Quoted passage: a run of consecutive [QUOTE] blocks becomes one
        # <blockquote>. Verse blocks inside keep their line breaks; prose blocks
        # are ordinary unindented paragraphs. A `---` (or any unmarked block)
        # ends the run, so letters separated by a rule stay separate quotes.
        if is_quote_block(block):
            inner: List[str] = []
            while i < len(blocks) and is_quote_block(blocks[i]):
                inner.append(_render_quote_block(strip_quote_marker(blocks[i]), links))
                i += 1
            out.append('<blockquote class="quote">\n' + '\n'.join(inner) + '\n</blockquote>')
            continue

        # Check for horizontal rule
        if _HR_RE.match(block):
            out.append('<hr/>')
            i += 1
            continue

        # Verse / stanza block -- preserve every line break as a <p class="verse-line">
        # Skip the verse path if any line is an image placeholder (so the image
        # is not swallowed by the verse branch and rendered as escaped text).
        if is_verse_block(block) and not any(
            _IMAGE_RE.fullmatch(ln.strip()) for ln in block.split('\n') if ln.strip()
        ):
            verse_lines = [
                f'  <p class="verse-line">{_render_inline(line.strip(), links)}</p>'
                for line in block.split('\n')
                if line.strip()
            ]
            out.append('<div class="verse">\n' + '\n'.join(verse_lines) + '\n</div>')
            i += 1
            continue

        # Regular paragraph
        out.append(f'<p>{_render_inline(block, links)}</p>')
        i += 1

    return out


def chapter_text_to_xhtml(
    text: str,
    chapter_number: int,
    *,
    heading_config: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Convert a plain-text chapter to XHTML suitable for EPUB embedding.

    Handles:
        - Chapter headings -> <h1>/<h2>
        - Paragraphs (blank-line separated) -> <p>
        - [IMAGE:...] placeholders -> <img> inside <div class="image">
        - --- lines -> <hr />
    """
    heading, subtitle, body = detect_chapter_heading(
        text,
        chapter_number=chapter_number,
        heading_config=heading_config,
    )

    parts = []
    parts.append('<?xml version="1.0" encoding="utf-8"?>')
    parts.append('<!DOCTYPE html>')
    parts.append('<html xmlns="http://www.w3.org/1999/xhtml">')
    parts.append('<head><title>{}</title>'
                 '<link rel="stylesheet" type="text/css" href="style.css"/>'
                 '</head>'.format(escape(heading or f'Chapter {chapter_number}')))
    parts.append('<body>')

    if heading:
        parts.append(f'<h1>{escape(_normalize_heading(heading))}</h1>')
    if subtitle:
        display_subtitle = _normalize_allcaps_title(subtitle)
        parts.append(
            f'<h2>{_EM_RE.sub(_EM_REPL, escape(display_subtitle))}</h2>'
        )

    parts.extend(_render_body_blocks(body))

    parts.append('</body>')
    parts.append('</html>')
    return '\n'.join(parts)


def _strip_image_blocks(body: str) -> Tuple[str, int]:
    """
    Strip ALL [IMAGE:...] substrings from body (per ENG REVIEW decision 2A).

    Translator notes are short prose; image references would not be embedded
    (collect_referenced_images only scans chapters_dir), producing a broken
    EPUB. We strip them entirely, including inline occurrences.

    Returns:
        (stripped_body, n_stripped) — n_stripped is the number of image
        placeholders removed.
    """
    matches = _IMAGE_RE.findall(body)
    n_stripped = len(matches)
    if n_stripped == 0:
        return body, 0
    return _IMAGE_RE.sub('', body), n_stripped


def note_text_to_xhtml(
    heading: str,
    body: str,
    markup: Optional[PageMarkup] = None,
    default_heading: str = _DEFAULT_TRANSLATOR_HEADING,
) -> str:
    """
    Convert a translator note to XHTML. Same scaffolding as
    chapter_text_to_xhtml but takes an explicit heading (no regex
    detection, no subtitle) and strips [IMAGE:...] placeholders from body.
    With ``markup``, the body's target blocks, variables and links resolve
    for that build. Sobre este libro uses the same page with its own default
    heading.
    """
    eff_heading = heading.strip() or default_heading
    stripped_body, n_stripped = _strip_image_blocks(_prepare_page_body(body, markup))
    if n_stripped > 0:
        logger.warning(
            "Stripped %d image placeholder(s) from translator note",
            n_stripped,
        )

    parts = []
    parts.append('<?xml version="1.0" encoding="utf-8"?>')
    parts.append('<!DOCTYPE html>')
    parts.append('<html xmlns="http://www.w3.org/1999/xhtml">')
    parts.append(
        '<head><title>{}</title>'
        '<link rel="stylesheet" type="text/css" href="style.css"/>'
        '</head>'.format(escape(eff_heading))
    )
    parts.append('<body>')
    parts.append(f'<h1>{escape(eff_heading)}</h1>')
    parts.extend(_render_body_blocks(stripped_body, markup.target if markup else None))
    parts.append('</body>')
    parts.append('</html>')
    return '\n'.join(parts)


def _xhtml_page(title: str, body_parts: List[str]) -> str:
    """Wrap body markup in the XHTML scaffolding every generated page shares."""
    parts = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<!DOCTYPE html>',
        '<html xmlns="http://www.w3.org/1999/xhtml">',
        '<head><title>{}</title>'
        '<link rel="stylesheet" type="text/css" href="style.css"/>'
        '</head>'.format(escape(title)),
        '<body>',
        *body_parts,
        '</body>',
        '</html>',
    ]
    return '\n'.join(parts)


def title_page_to_xhtml(
    title: str,
    subtitle: Optional[str] = None,
    author: Optional[str] = None,
    translator: Optional[str] = None,
    publisher: Optional[str] = None,
    translator_label: Optional[str] = None,
    edition: Optional[str] = None,
) -> str:
    """Render the generated title page: title, subtitle, author, translator,
    imprint, and the edition line («Versión 1.2 (beta)») when one is given."""
    body = ['<section class="titlepage">', f'<h1>{escape(title)}</h1>']
    if subtitle and subtitle.strip():
        body.append(f'<p class="titlepage-subtitle">{escape(subtitle.strip())}</p>')
    if author and author.strip():
        body.append(f'<p class="titlepage-author">{escape(author.strip())}</p>')
    if translator and translator.strip():
        label = (translator_label or '').strip() or _DEFAULT_TRANSLATOR_LABEL
        body.append(
            f'<p class="titlepage-translator">{escape(label)} {escape(translator.strip())}</p>'
        )
    if publisher and publisher.strip():
        body.append(f'<p class="titlepage-publisher">{escape(publisher.strip())}</p>')
    if edition and edition.strip():
        body.append(f'<p class="titlepage-edition">{escape(edition.strip())}</p>')
    body.append('</section>')
    return _xhtml_page(title, body)


def frontispiece_to_xhtml(title: str, image: str, alt: str = '') -> str:
    """Render the frontispiece page: one picture, as large as the screen allows."""
    return _xhtml_page(title, [
        '<section class="frontispiece">',
        f'<div class="image"><img src="{_FRONTISPIECE_DIR}/{escape(Path(image).name)}"'
        f' alt="{escape(alt)}"/></div>',
        '</section>',
    ])


def part_page_to_xhtml(
    title: str,
    original_title: Optional[str] = None,
    author: Optional[str] = None,
    year: Optional[Any] = None,
) -> str:
    """Render a collection's part page: one work's title, original title, author, year."""
    body = ['<section class="partpage">', f'<h1>{escape(title)}</h1>']
    original = (original_title or '').strip()
    if original and original.casefold() != title.strip().casefold():
        body.append(f'<p class="partpage-original"><em>{escape(original)}</em></p>')
    if author and author.strip():
        body.append(f'<p class="partpage-author">{escape(author.strip())}</p>')
    if year not in (None, ''):
        body.append(f'<p class="partpage-year">{escape(str(year).strip())}</p>')
    body.append('</section>')
    return _xhtml_page(title, body)


def edition_notice_to_xhtml(
    heading: str, body: str, markup: Optional[PageMarkup] = None,
) -> str:
    """Render the copyright / edition-notice page. Unlike the translator note the
    heading is visually quiet (an h2), and paragraphs are not indented."""
    eff_heading = (heading or '').strip() or _DEFAULT_EDITION_NOTICE_HEADING
    stripped_body, _ = _strip_image_blocks(_prepare_page_body(body, markup))
    parts = ['<section class="edition-notice">', f'<h2>{escape(eff_heading)}</h2>']
    parts.extend(_render_body_blocks(stripped_body, markup.target if markup else None))
    parts.append('</section>')
    return _xhtml_page(eff_heading, parts)


def _matter_subtitle_from_text(
    text: str, label: str,
) -> Tuple[int, str, List[str]]:
    """Return ``(body_start_index, subtitle, leading_images)``.

    ``body_start_index`` is the line index where the body begins (after the
    optional heading, skipped ``[IMAGE:...]`` ornaments, and optional short
    subtitle). ``leading_images`` holds those ornaments so the caller can
    re-insert them at the start of the body. ``subtitle`` is '' when none
    is found.
    """
    lines = text.split('\n')
    body_start = 0
    if lines:
        first = lines[0].strip().strip(".:!?,;").strip().casefold()
        norm_label = label.strip().strip(".:!?,;").strip().casefold()
        if first and norm_label and first == norm_label:
            body_start = 1
            while body_start < len(lines) and not lines[body_start].strip():
                body_start += 1

    # Skip leading [IMAGE:...] ornaments the same way chapters do, so a
    # decorative header image between "Prólogo" and the section title does
    # not block subtitle promotion.
    leading_images: List[str] = []
    while body_start < len(lines):
        stripped = lines[body_start].strip()
        if not _IMAGE_RE.match(stripped):
            break
        leading_images.append(stripped)
        body_start += 1
        while body_start < len(lines) and not lines[body_start].strip():
            body_start += 1
        # Keep an ornament's caption with it (see detect_chapter_heading).
        if body_start < len(lines) and is_caption_block(lines[body_start].strip()):
            leading_images.append(lines[body_start].strip())
            body_start += 1
            while body_start < len(lines) and not lines[body_start].strip():
                body_start += 1

    subtitle = ''
    if body_start < len(lines):
        candidate = lines[body_start].strip()
        next_blank = (
            body_start + 1 >= len(lines)
            or not lines[body_start + 1].strip()
        )
        if (
            candidate
            and next_blank
            and not _IMAGE_RE.match(candidate)
            and not is_caption_block(candidate)
            and not is_quote_block(candidate)
            and len(candidate) <= 100
            and len(candidate.split()) <= 12
            and re.search(r'[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]', candidate)
        ):
            subtitle = candidate
            body_start += 1
            while body_start < len(lines) and not lines[body_start].strip():
                body_start += 1

    return body_start, subtitle, leading_images


def matter_text_to_xhtml(text: str, label: str) -> str:
    """
    Convert front- or back-matter text to XHTML.

    Like ``chapter_text_to_xhtml`` but uses the supplied ``label`` as the
    <h1> (no "Chapter N" synthesis) and preserves [IMAGE:...] placeholders.
    If the first line of ``text`` matches the label (case-insensitive,
    ignoring punctuation), it is consumed as the heading; otherwise the
    label is added on top and the original text becomes the body.

    A short standalone line immediately after the heading (e.g. an all-caps
    section title under "Prólogo") is promoted to ``<h2>``. Leading
    ``[IMAGE:...]`` ornaments between the heading and that title are
    skipped for detection and re-inserted at the start of the body.
    """
    lines = text.split('\n')
    body_start, subtitle, leading_images = _matter_subtitle_from_text(
        text, label,
    )
    rest = '\n'.join(lines[body_start:])
    if leading_images:
        img_block = '\n\n'.join(leading_images)
        body = f'{img_block}\n\n{rest}' if rest else img_block
    else:
        body = rest
    display_label = _normalize_allcaps_title(label)

    parts = []
    parts.append('<?xml version="1.0" encoding="utf-8"?>')
    parts.append('<!DOCTYPE html>')
    parts.append('<html xmlns="http://www.w3.org/1999/xhtml">')
    parts.append(
        '<head><title>{}</title>'
        '<link rel="stylesheet" type="text/css" href="style.css"/>'
        '</head>'.format(escape(display_label))
    )
    parts.append('<body>')
    if display_label:
        parts.append(f'<h1>{escape(display_label)}</h1>')
    if subtitle:
        display_subtitle = _normalize_allcaps_title(subtitle)
        parts.append(
            f'<h2>{_EM_RE.sub(_EM_REPL, escape(display_subtitle))}</h2>'
        )
    parts.extend(_render_body_blocks(body))
    parts.append('</body>')
    parts.append('</html>')
    return '\n'.join(parts)


def story_text_to_xhtml(text: str, title: str) -> str:
    """Render a one-chapter work of a collection under its own title.

    The title line is consumed when the text opens with it (ignoring case and
    trailing punctuation); nothing else is promoted. A story's short opening
    paragraph is prose, not a subtitle, which is what both the chapter and the
    matter heuristics would take it for.
    """
    def _key(s: str) -> str:
        return s.strip().strip(".:!?,;").strip().casefold()

    lines = text.split('\n')
    first = _first_nonempty_line(text)
    body = text
    if first and _key(first) == _key(title):
        idx = next(i for i, line in enumerate(lines) if line.strip() == first)
        body = '\n'.join(lines[:idx] + lines[idx + 1:])
    return _xhtml_page(title, [f'<h1>{escape(title)}</h1>', *_render_body_blocks(body)])


def collect_referenced_images(chapters_dir: Path) -> set:
    """Scan all chapter .txt files for [IMAGE:...] placeholders.

    Returns set of relative image paths (e.g. 'images/i010.jpg').
    """
    refs = set()
    for txt_file in sorted(chapters_dir.glob('chapter_*.txt')):
        text = txt_file.read_text(encoding='utf-8')
        for _, rel_path, _ in parse_image_placeholders(text):
            refs.add(rel_path)
    return refs


def _image_media_type(filename: str) -> str:
    """Determine MIME type from image filename."""
    mt, _ = mimetypes.guess_type(filename)
    if mt:
        return mt
    ext = Path(filename).suffix.lower()
    return {
        '.jpg': 'image/jpeg',
        '.jpeg': 'image/jpeg',
        '.png': 'image/png',
        '.gif': 'image/gif',
        '.svg': 'image/svg+xml',
    }.get(ext, 'application/octet-stream')


def _sort_chapter_files(files: List[Path]) -> List[Path]:
    """Sort chapter files by their numeric portion."""
    def sort_key(p: Path) -> int:
        m = _CHAPTER_NUM_RE.search(p.name)
        return int(m.group(1)) if m else 0
    return sorted(files, key=sort_key)


def _load_chapter_heading_config(project_path: Path) -> Optional[Dict[str, Any]]:
    """Read the optional 'chapter_heading' block from project.json."""
    project_json = project_path / 'project.json'
    if not project_json.exists():
        return None
    try:
        data = json.loads(project_json.read_text(encoding='utf-8'))
    except (json.JSONDecodeError, OSError):
        return None
    cfg = data.get('chapter_heading')
    return cfg if isinstance(cfg, dict) else None


def _load_toc_format(project_path: Path) -> Optional[str]:
    """Read the optional 'toc_format' string from project.json."""
    project_json = project_path / 'project.json'
    if not project_json.exists():
        return None
    try:
        data = json.loads(project_json.read_text(encoding='utf-8'))
    except (json.JSONDecodeError, OSError):
        return None
    val = data.get('toc_format')
    return val if isinstance(val, str) else None


def _load_image_widths(project_path: Path) -> Dict[str, float]:
    """Read the optional 'image_widths' map from project.json.

    ``{"p007.jpg": 40, ...}``: the display width of that image as a percentage
    of the text column. Without it a reader sizes an image as it likes (Kindle
    stretches anything large to the full screen), so a tall or murky plate
    takes a whole page. Entries outside (0, 100] are ignored.
    """
    project_json = project_path / 'project.json'
    if not project_json.exists():
        return {}
    try:
        data = json.loads(project_json.read_text(encoding='utf-8'))
    except (json.JSONDecodeError, OSError):
        return {}
    raw = data.get('image_widths')
    if not isinstance(raw, dict):
        return {}
    return {
        str(name): float(pct) for name, pct in raw.items()
        if isinstance(pct, (int, float)) and not isinstance(pct, bool) and 0 < pct <= 100
    }


def _apply_image_widths(xhtml: str, widths: Dict[str, float]) -> str:
    """Give each ``<img>`` named in *widths* an inline percentage width."""
    if not widths:
        return xhtml

    def repl(m: re.Match) -> str:
        pct = widths.get(unescape(m.group(1)))
        if pct is None:
            return m.group(0)
        return f'{m.group(0)} style="width: {pct:g}%"'

    return re.sub(r'<img src="images/([^"]+)"', repl, xhtml)


def _load_chapter_manifest(project_path: Path) -> Dict[str, Dict[str, Any]]:
    """Read the optional 'chapter_manifest' from project.json.

    Returns a dict keyed by chapter id (filename stem) -> entry dict, or
    an empty dict when no manifest is present.
    """
    project_json = project_path / 'project.json'
    if not project_json.exists():
        return {}
    try:
        data = json.loads(project_json.read_text(encoding='utf-8'))
    except (json.JSONDecodeError, OSError):
        return {}
    raw = data.get('chapter_manifest')
    if not isinstance(raw, list):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for entry in raw:
        if isinstance(entry, dict) and isinstance(entry.get('id'), str):
            out[entry['id']] = entry
    return out


def _discover_chunk_chapters(chunks_dir: Path) -> Dict[str, List[Path]]:
    """Discover chapter chunk files keyed by chapter id."""
    if not chunks_dir.is_dir():
        return {}
    chapters: Dict[str, List[Path]] = {}
    for chunk_path in sorted(chunks_dir.glob('*_chunk_*.json')):
        match = _CHUNK_FILE_RE.match(chunk_path.name)
        if not match:
            continue
        chapter_id = match.group(1)
        chapters.setdefault(chapter_id, []).append(chunk_path)

    return dict(
        sorted(
            (chapter_id, sorted(paths))
            for chapter_id, paths in chapters.items()
        )
    )


def _combine_translated_chapters(
    project_path: Path,
    chapters: Optional[Iterable[str]] = None,
) -> Tuple[Dict[str, str], List[str], List[str]]:
    """Combine each fully translated chapter's chunks into its text.

    Returns ``(texts, included, skipped)``: ``texts`` maps chapter id to the
    combined translation in chapter-id order; ``skipped`` lists the chapters
    with an untranslated chunk, plus any requested id that does not exist.
    """
    from src.combiner import combine_chunks
    from src.utils.file_io import load_chunk

    discovered = _discover_chunk_chapters(Path(project_path) / 'chunks')

    requested = set(chapters) if chapters is not None else None
    chapter_items = [
        (chapter_id, paths)
        for chapter_id, paths in discovered.items()
        if requested is None or chapter_id in requested
    ]

    included: List[str] = []
    skipped: List[str] = []
    translated_chapters: Dict[str, str] = {}

    for chapter_id, chunk_paths in chapter_items:
        chunks_for_chapter = [load_chunk(path) for path in chunk_paths]
        if chunks_for_chapter and all(chunk.has_translation for chunk in chunks_for_chapter):
            translated_chapters[chapter_id] = combine_chunks(chunks_for_chapter)
            included.append(chapter_id)
        else:
            skipped.append(chapter_id)

    if requested is not None:
        skipped.extend(sorted(requested - set(discovered)))

    return translated_chapters, included, skipped


def build_epub_from_chunks(
    project_path: Path,
    title: str,
    author: str,
    language: str = 'es',
    *,
    chapters: Optional[Iterable[str]] = None,
    output_path: Optional[Path] = None,
    **build_epub_kwargs: Any,
) -> EpubBuildResult:
    """Build an EPUB from fully translated chunk JSON files only.

    This keeps EPUB generation independent from project_path/chapters, which
    may still contain English source text for chapters that are not translated.
    """
    project_path = Path(project_path)
    translated_chapters, included, skipped = _combine_translated_chapters(
        project_path, chapters)

    if not included:
        raise ValueError('No fully translated chapters found')

    temp_dir = Path(tempfile.mkdtemp(prefix='epub_'))
    try:
        for chapter_id, combined_text in translated_chapters.items():
            (temp_dir / f'{chapter_id}.txt').write_text(combined_text, encoding='utf-8')

        epub_path = build_epub(
            project_path=project_path,
            title=title,
            author=author,
            language=language,
            output_path=output_path,
            chapters_dir=temp_dir,
            **build_epub_kwargs,
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    return EpubBuildResult(path=epub_path, included=included, skipped=skipped)


def build_epub(
    project_path: Path,
    title: str,
    author: str,
    language: str = 'es',
    cover_image: Optional[Path] = None,
    output_path: Optional[Path] = None,
    chapters_dir: Optional[Path] = None,
    chapter_heading_config: Optional[Dict[str, Any]] = None,
    translator_note_heading: Optional[str] = None,
    translator_note_body: Optional[str] = None,
    translator: Optional[str] = None,
    translator_role: str = 'trl',
    description: Optional[str] = None,
    rights: Optional[str] = None,
    source_title: Optional[str] = None,
    publisher: Optional[str] = None,
    subtitle: Optional[str] = None,
    subjects: Optional[Iterable[str]] = None,
    date: Optional[str] = None,
    front_matter: Optional[Dict[str, Any]] = None,
    edition_notice_heading: Optional[str] = None,
    edition_notice_body: Optional[str] = None,
    about_book_heading: Optional[str] = None,
    about_book_body: Optional[str] = None,
    edition: Optional[Dict[str, str]] = None,
    site_slug: Optional[str] = None,
    publish: Optional[Dict[str, Any]] = None,
    target: str = KINDLE,
) -> Path:
    """
    Build an EPUB from translated chapter files and project images.

    Args:
        project_path: Root project directory (contains images/).
        title: Book title for EPUB metadata.
        author: Author name for EPUB metadata (dc:creator).
        language: EPUB language code (dc:language, the target language).
        cover_image: Path to cover image (absolute or relative to project_path).
                     Auto-detects images/cover.jpg or .png if not provided.
        output_path: Where to write the EPUB. Defaults to
                     project_path/<title>.epub (see ``epub_filename``).
        chapters_dir: Directory containing chapter_*.txt files.
                      Defaults to project_path/chapters/.
        chapter_heading_config: Optional override for synthesized chapter
                      headings (used when a chapter does not begin with a
                      numeral line). Shape: {"label": str, "numeral_style":
                      "arabic"|"roman", "promote_subtitles": bool}. If
                      omitted, falls back to project.json's "chapter_heading"
                      key, then to a label derived from ``language``, then
                      defaults.
        translator_note_heading: Heading for the optional "Note from the
                     Translator" final chapter. Falls back to a default constant
                     if blank/whitespace.
        translator_note_body: Body text for the translator note. If empty (or
                     becomes empty after stripping [IMAGE:...] placeholders),
                     no extra chapter is appended.
        translator: Translator name. Emitted as a dc:contributor with the
                     role ``translator_role``. Blank/whitespace is treated as
                     omitted.
        translator_role: MARC relator code for ``translator``: ``"trl"``
                     (default), or ``"edt"`` for a modernized edition.
        description: Book synopsis (dc:description). Shown in most readers.
        rights: Copyright / license line (dc:rights).
        source_title: Original-language title of the work (dc:source).
        publisher: Publisher name / imprint (dc:publisher).
        subtitle: Emitted as a second dc:title refined to title-type
                     "subtitle", and shown on the generated title page.
        subjects: One dc:subject per entry (BISAC heading text, LCSH).
        date: Publication date (dc:date), e.g. "2026-10-19".
        front_matter: ``{"title_page": bool, "translator_label": str}``. With
                     ``title_page`` set, a generated title page opens the spine.
                     Absent means no generated front matter, so books that never
                     opted in build exactly as before. ``frontispiece``
                     (``{"image": "images/x.jpg", "alt": str}``) puts a
                     full-page picture ahead of the title page.
        edition_notice_heading / edition_notice_body: The copyright /
                     edition-notice page, placed after the title page. Skipped
                     when the body is blank.
        about_book_heading / about_book_body: «Sobre este libro», the first
                     TOC entry, between the nav and the first chapter. Skipped
                     when the body is blank.
        edition: ``{"version", "status"}``, shown on the title page.
        site_slug: The book's name on the free-library site: the libre file
                     name and the feedback form's ``libro`` field.
        publish: House publish settings (``src.book_metadata``): the license,
                     the site links, the edition-label format.
        target: ``"kindle"`` (default) or ``"libre"``; see :func:`_resolve_publication`.

    Returns:
        Path to the written EPUB file.
    """
    project_path = Path(project_path)
    pub = _resolve_publication(
        target=target, quotation_dirs=[project_path], publish=publish,
        edition=edition, site_slug=site_slug or project_path.name,
        front_matter=front_matter, edition_notice_body=edition_notice_body, rights=rights,
    )
    chapters_dir = Path(chapters_dir) if chapters_dir else project_path / 'chapters'

    if chapter_heading_config is None:
        chapter_heading_config = _load_chapter_heading_config(project_path)
    chapter_heading_config = _apply_language_default_label(
        chapter_heading_config, language)

    # Discover chapter files
    chapter_files = list(chapters_dir.glob('chapter_*.txt'))
    if not chapter_files:
        raise FileNotFoundError(
            f"No chapter_*.txt files found in {chapters_dir}"
        )
    chapter_files = _sort_chapter_files(chapter_files)
    logger.info(f"Found {len(chapter_files)} chapter files")
    ordered_chapters = [
        (cf.stem, cf.read_text(encoding='utf-8')) for cf in chapter_files
    ]

    book, css_item = _new_book(
        identifier=f'translate-books-{project_path.name}',
        title=title, language=language, authors=[author],
        translator=translator, translator_role=translator_role,
        description=description, rights=pub.rights,
        sources=[source_title] if source_title else [],
        publisher=publisher, subtitle=subtitle, subjects=subjects, date=date,
        cover_path=_resolve_cover(project_path, cover_image),
    )
    frontispiece = _load_frontispiece(project_path, pub.front_matter)
    _embed_images(book, project_path, [text for _, text in ordered_chapters])
    _embed_frontispiece(book, project_path, frontispiece)
    spine = _front_matter_items(
        book, css_item, title=title, language=language, subtitle=subtitle,
        author=author, translator=translator, publisher=publisher,
        front_matter=pub.front_matter, edition_notice_heading=edition_notice_heading,
        edition_notice_body=pub.notice_body, edition=pub.edition_label, markup=pub.markup,
        frontispiece=frontispiece,
    )

    # Convert chapters to XHTML and add to book
    spine.append('nav')
    about = _about_book_item(book, css_item, about_book_heading, about_book_body,
                             markup=pub.markup, language=language)
    if about is not None:
        spine.append(about)
    rendered = _render_chapters(
        book, project_path, ordered_chapters,
        heading_config=chapter_heading_config,
        manifest=_load_chapter_manifest(project_path),
        toc_format=_load_toc_format(project_path),
        image_widths=_load_image_widths(project_path),
        css_item=css_item, language=language,
    )
    spine.extend(rendered.items)
    toc: List[Any] = ([about] if about is not None else []) + list(rendered.items)

    _finish_book(
        book, css_item, spine, toc, language=language,
        endnote_entries=rendered.endnotes,
        chapter_headings=rendered.chapter_headings,
        chapter_files_map=rendered.chapter_files_map,
        translator_note_heading=translator_note_heading,
        translator_note_body=translator_note_body,
        markup=pub.markup,
    )

    # Write EPUB. Named after the (Spanish) title so every build path -- web UI,
    # harness, corrections rebuild -- lands on the same file.
    if output_path is None:
        output_path = default_epub_path(
            project_path, title, target=target, site_slug=site_slug)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    epub.write_epub(str(output_path), book)
    logger.info(f"EPUB written to {output_path}")
    return output_path


class _RenderedChapters(NamedTuple):
    items: List[Any]
    chapter_headings: Dict[str, str]
    chapter_files_map: Dict[str, str]
    endnotes: List[Any]


def _new_book(
    *,
    identifier: str,
    title: str,
    language: str,
    authors: List[str],
    translator: Optional[str] = None,
    translator_role: str = 'trl',
    description: Optional[str] = None,
    rights: Optional[str] = None,
    sources: Iterable[str] = (),
    publisher: Optional[str] = None,
    subtitle: Optional[str] = None,
    subjects: Optional[Iterable[str]] = None,
    date: Optional[str] = None,
    cover_path: Optional[Path] = None,
    css: str = _DEFAULT_CSS,
) -> Tuple[epub.EpubBook, epub.EpubItem]:
    """A book with its identifier, Dublin Core metadata, stylesheet and cover.

    One ``dc:creator`` per entry of ``authors`` and one ``dc:source`` per entry
    of ``sources``: a single book passes one of each, a collection one per
    distinct member author and one per member.
    """
    book = epub.EpubBook()
    book.set_identifier(identifier)
    book.set_title(title)
    book.set_language(language)
    for i, author in enumerate(authors):
        # ebooklib ids the first creator "creator"; the rest need their own.
        book.add_author(author, uid='creator' if i == 0 else f'creator{i + 1:02d}')

    # Optional Dublin Core metadata. All fields are skipped when blank so we
    # never emit empty <dc:*/> elements to the OPF.
    if translator and translator.strip():
        # Emit translator as dc:contributor (not dc:creator) so readers don't
        # show them as a co-author. "trl" is the MARC relator code for
        # "translator" and is the convention used by Calibre, Apple Books,
        # and Kobo; a modernized edition passes "edt" (editor) instead.
        t = translator.strip()
        book.add_metadata('DC', 'contributor', t, {'id': 'translator'})
        book.add_metadata(
            None, 'meta', translator_role or 'trl',
            {'refines': '#translator', 'property': 'role', 'scheme': 'marc:relators'},
        )
        book.add_metadata(
            None, 'meta', t,
            {'refines': '#translator', 'property': 'file-as'},
        )
    if description and description.strip():
        book.add_metadata('DC', 'description', description.strip())
    if rights and rights.strip():
        book.add_metadata('DC', 'rights', rights.strip())
    for source in sources:
        if source and source.strip():
            book.add_metadata('DC', 'source', source.strip())
    if publisher and publisher.strip():
        book.add_metadata('DC', 'publisher', publisher.strip())
    if subtitle and subtitle.strip():
        book.add_metadata('DC', 'title', subtitle.strip(), {'id': 'subtitle'})
        book.add_metadata(
            None, 'meta', 'subtitle',
            {'refines': '#subtitle', 'property': 'title-type'},
        )
    for subject in subjects or ():
        if subject and str(subject).strip():
            book.add_metadata('DC', 'subject', str(subject).strip())
    if date and date.strip():
        book.add_metadata('DC', 'date', date.strip())

    # Add CSS
    css_item = epub.EpubItem(
        uid='style',
        file_name='style.css',
        media_type='text/css',
        content=css.encode('utf-8'),
    )
    book.add_item(css_item)

    if cover_path:
        book.set_cover(f'images/{cover_path.name}', cover_path.read_bytes())
        # EbookLib titles the cover page "Cover" and reuses the title as the
        # image's alt text; the books are in Spanish, so say it in Spanish.
        cover_page = book.get_item_with_id('cover')
        if cover_page is not None:
            cover_page.title = f'Portada de «{title}»'
        logger.info(f"Cover image: {cover_path.name}")
    return book, css_item


def _embed_images(
    book: epub.EpubBook,
    project_path: Path,
    texts: Iterable[str],
    image_dir: str = 'images',
) -> int:
    """Embed every image the texts reference, flat under ``image_dir``.

    Images are deduplicated by basename (a chapter's ``[IMAGE:images/x]`` is
    rendered as ``<img src="images/x">`` whatever folder it came from), so two
    projects bound in one volume each get their own ``image_dir``.
    Returns how many were embedded.
    """
    referenced = set()
    for text in texts:
        for _, rel_path, _ in parse_image_placeholders(text):
            referenced.add(rel_path)
    embedded_images = set()
    missing_images = []

    for rel_path in sorted(referenced):
        img_file = project_path / rel_path
        filename = Path(rel_path).name

        if filename in embedded_images:
            continue

        if not img_file.exists():
            missing_images.append(rel_path)
            logger.warning(f"Image not found: {img_file}")
            continue

        img_item = epub.EpubItem(
            uid=f'img-{filename}' if image_dir == 'images'
            else f'img-{image_dir.replace("/", "-")}-{filename}',
            file_name=f'{image_dir}/{filename}',
            media_type=_image_media_type(filename),
            content=img_file.read_bytes(),
        )
        book.add_item(img_item)
        embedded_images.add(filename)

    logger.info(f"Embedded {len(embedded_images)} images")
    if missing_images:
        logger.warning(f"Missing images: {missing_images}")
    return len(embedded_images)


class _Frontispiece(NamedTuple):
    image: str  # project-relative, 'images/x.jpg'
    alt: str


def _load_frontispiece(
    project_path: Path, front_matter: Optional[Dict[str, Any]],
) -> Optional[_Frontispiece]:
    """``front_matter.frontispiece`` (``{"image", "alt"}``), or ``None`` when unset.

    Raises ``ValueError`` when it is malformed, points outside the project's
    ``images/``, or names a file that is not there: a build that dropped the
    picture without a word would look finished.
    """
    raw = (front_matter or {}).get('frontispiece')
    if not raw:
        return None
    image = raw.get('image') if isinstance(raw, dict) else None
    alt = raw.get('alt') if isinstance(raw, dict) else None
    if not isinstance(image, str) or not isinstance(alt, (str, type(None))):
        raise ValueError('project.json front_matter.frontispiece must be '
                         '{"image": "images/<file>", "alt": "<text>"}')
    image = image.strip()
    path = project_path / image
    images_root = (project_path / 'images').resolve()
    # group(1) != image: a second ':' would be read as alt text, naming another file.
    placeholder = _IMAGE_RE.fullmatch(f'[IMAGE:{image}]')
    if (not placeholder or placeholder.group(1) != image
            or not path.resolve().is_relative_to(images_root)):
        raise ValueError(f'front_matter.frontispiece: {image!r} must be a file in the '
                         f'project\'s images/ folder')
    if not path.is_file():
        raise ValueError(f'front_matter.frontispiece: {path} does not exist')
    if not _image_media_type(path.name).startswith('image/'):
        raise ValueError(f'front_matter.frontispiece: {image!r} is not an image file')
    return _Frontispiece(image, (alt or '').strip())


def _embed_frontispiece(
    book: epub.EpubBook, project_path: Path, frontispiece: Optional[_Frontispiece],
) -> None:
    """Embed the picture in a folder of its own: chapter images are kept by
    basename, and the cover is ``images/<name>``, so a shared name would put one
    picture in the other's place."""
    if frontispiece is not None:
        _embed_images(book, project_path, [f'[IMAGE:{frontispiece.image}]'],
                      image_dir=_FRONTISPIECE_DIR)


class _Publication(NamedTuple):
    markup: PageMarkup
    front_matter: Optional[Dict[str, Any]]
    edition_label: str
    notice_body: Optional[str]
    rights: Optional[str]


def _resolve_publication(
    *,
    target: str,
    quotation_dirs: List[Path],
    publish: Optional[Dict[str, Any]],
    edition: Optional[Dict[str, str]],
    site_slug: str,
    front_matter: Optional[Dict[str, Any]],
    edition_notice_body: Optional[str],
    rights: Optional[str],
) -> _Publication:
    """What ``target`` changes in one build.

    Both targets show the edition line on the title page when ``edition`` is
    set, and credit a modernized book with «Edición modernizada por» when it has
    no ``translator_label`` of its own. A ``libre`` build also:

    - requires an edition version, and turns the title page on to carry it;
    - refuses a book whose ``quotations.json`` is over the Bible version's
      permission-to-quote limits (a free edition then needs written permission);
    - with the house license listing ``libre`` among its targets, states it at
      the end of the copyright page (with the Scripture carve-out when the book
      quotes the NBLA) and in ``dc:rights``.

    ``quotation_dirs`` are the projects whose ``quotations.json`` count: the
    book, or every member of a collection.
    """
    from src.quotations.record import read_record

    if target not in TARGETS:
        raise ValueError(f"unknown build target {target!r} (expected one of {', '.join(TARGETS)})")
    publish = publish or {}
    records = [r for r in (read_record(d) for d in quotation_dirs) if r]
    if target == LIBRE:
        if not edition:
            raise ValueError(
                'a libre build needs an edition: set project.json "edition": '
                '{"version": "1.0", "status": "beta"}')
        if any(r.get('within_limits') is False for r in records):
            raise ValueError(
                'quotations.json is over the permission-to-quote limits; a free '
                'edition needs the publisher\'s written permission')
        front_matter = {**(front_matter or {}), 'title_page': True}
    if publish.get('modernized') and not str((front_matter or {}).get('translator_label') or '').strip():
        front_matter = {**(front_matter or {}),
                        'translator_label': _DEFAULT_TRANSLATOR_LABEL_MODERNIZED}

    license_ = publish.get('license')
    if license_ and target in (license_.get('targets') or [LIBRE]):
        name = str(license_['name']).strip()
        values = {'name': name, 'url': (license_.get('url') or '').strip()}
        default = (_DEFAULT_LICENSE_STATEMENT_MODERNIZED if publish.get('modernized')
                   else _DEFAULT_LICENSE_STATEMENT)
        try:
            statement = (license_.get('statement') or default).format(**values)
        except (KeyError, IndexError, ValueError):
            # A placeholder the house statement names wrongly must not fail every build.
            statement = default.format(**values)
        carveout = (license_.get('scripture_carveout') or '').strip()
        if carveout and any(r.get('rows') for r in records):
            statement = f'{statement} {carveout}'
        notice = (edition_notice_body or '').rstrip()
        edition_notice_body = f'{notice}\n\n{statement}' if notice.strip() else statement
        rights = f'{rights.strip()} Licencia: {name}.' if rights and rights.strip() \
            else f'Licencia: {name}.'

    return _Publication(
        markup=PageMarkup(target, page_variables(publish, site_slug, edition)),
        front_matter=front_matter,
        edition_label=edition_label(edition, publish.get('edition_label')),
        notice_body=edition_notice_body,
        rights=rights,
    )


def _about_book_item(
    book: epub.EpubBook,
    css_item: epub.EpubItem,
    heading: Optional[str],
    body: Optional[str],
    *,
    markup: PageMarkup,
    language: str,
) -> Optional[epub.EpubHtml]:
    """«Sobre este libro», or ``None`` when its body is blank in this target."""
    prepared, _ = _strip_image_blocks(_prepare_page_body(str(body or ''), markup, warn=False))
    if not prepared.strip():
        return None
    heading_text = (heading or '').strip() or _DEFAULT_ABOUT_BOOK_HEADING
    item = epub.EpubHtml(
        uid='about_book', title=heading_text, file_name='about_book.xhtml', lang=language,
    )
    item.set_content(note_text_to_xhtml(
        heading_text, str(body), markup, default_heading=_DEFAULT_ABOUT_BOOK_HEADING,
    ).encode('utf-8'))
    item.add_item(css_item)
    book.add_item(item)
    return item


def _front_matter_items(
    book: epub.EpubBook,
    css_item: epub.EpubItem,
    *,
    title: str,
    language: str,
    subtitle: Optional[str],
    author: Optional[str],
    translator: Optional[str],
    publisher: Optional[str],
    front_matter: Optional[Dict[str, Any]],
    edition_notice_heading: Optional[str],
    edition_notice_body: Optional[str],
    edition: Optional[str] = None,
    markup: Optional[PageMarkup] = None,
    frontispiece: Optional[_Frontispiece] = None,
) -> List[Any]:
    """The frontispiece, title page and edition notice, as the opening of the spine.

    Generated front matter (frontispiece, title page, then edition notice) opens
    the spine ahead of the nav, so a reader goes cover -> title page. None is a
    TOC entry: they are pages you turn past, not places you navigate to.
    """
    spine: List[Any] = []
    front_matter = front_matter or {}
    if frontispiece is not None:
        picture_item = epub.EpubHtml(
            uid='frontispiece', title=title, file_name='frontispiece.xhtml', lang=language,
        )
        picture_item.set_content(frontispiece_to_xhtml(
            title, frontispiece.image, frontispiece.alt).encode('utf-8'))
        picture_item.add_item(css_item)
        book.add_item(picture_item)
        spine.append(picture_item)
    if front_matter.get('title_page'):
        title_item = epub.EpubHtml(
            uid='titlepage', title=title, file_name='titlepage.xhtml', lang=language,
        )
        title_item.set_content(title_page_to_xhtml(
            title, subtitle=subtitle, author=author, translator=translator,
            publisher=publisher, translator_label=front_matter.get('translator_label'),
            edition=edition,
        ).encode('utf-8'))
        title_item.add_item(css_item)
        book.add_item(title_item)
        spine.append(title_item)
    if edition_notice_body and _prepare_page_body(
            str(edition_notice_body), markup, warn=False).strip():
        notice_heading = (
            (edition_notice_heading or '').strip() or _DEFAULT_EDITION_NOTICE_HEADING
        )
        notice_item = epub.EpubHtml(
            uid='edition_notice', title=notice_heading,
            file_name='copyright.xhtml', lang=language,
        )
        notice_item.set_content(edition_notice_to_xhtml(
            notice_heading, str(edition_notice_body), markup,
        ).encode('utf-8'))
        notice_item.add_item(css_item)
        book.add_item(notice_item)
        spine.append(notice_item)
    return spine


def _prefix_image_srcs(xhtml: str, image_prefix: str) -> str:
    """Point every ``<img src="images/x">`` at ``images/<prefix>x`` instead."""
    if not image_prefix:
        return xhtml
    return xhtml.replace('<img src="images/', f'<img src="images/{image_prefix}')


_LEAKED_LABELED_RE = re.compile(r'^(\w+)\s+(?:[IVXLCDM]+|\d+)\b')
# (?![LCDM]\.) skips initials like "M. Dupont", as _split_inline_heading does.
_LEAKED_NUMBERED_RE = re.compile(r'^(?:\d{1,3}|(?![LCDM]\.)[IVXLCDM]+)\.\s')


def _looks_like_leaked_heading(subtitle: str) -> bool:
    """True when a chapter's subtitle itself opens with a heading number.

    ``Capítulo I. Watho.`` or ``1. Cuates`` as a subtitle means the chapter's
    own heading was not recognised, so the TOC reads "Capítulo 2: 1. Cuates".
    """
    s = subtitle.strip()
    m = _LEAKED_LABELED_RE.match(s)
    if m and m.group(1).casefold() in _INLINE_HEADING_LABELS:
        return True
    return bool(_LEAKED_NUMBERED_RE.match(s))


def _render_chapters(
    book: epub.EpubBook,
    project_path: Path,
    texts: List[Tuple[str, str]],
    *,
    heading_config: Optional[Dict[str, Any]],
    manifest: Dict[str, Dict[str, Any]],
    toc_format: Optional[str],
    image_widths: Dict[str, float],
    css_item: epub.EpubItem,
    language: str,
    file_prefix: str = '',
    image_prefix: str = '',
    key_prefix: str = '',
    endnote_start: int = 0,
    story_title: Optional[str] = None,
) -> _RenderedChapters:
    """Render one project's chapters into ``book`` (the chapter loop).

    ``texts`` is ``[(chapter_id, text), ...]`` in reading order. A collection
    renders each member through here with its own ``file_prefix`` (``w01_``)
    and ``image_prefix`` (``w01/``) so two works' file and image names never
    collide, a ``key_prefix`` so their chapter ids do not either, and an
    ``endnote_start`` so the endnote numbers run on across the volume.

    ``story_title`` marks a work with a single chapter: its one ``chapter``
    entry takes its own first line as the heading (``story_title`` when that
    line is not heading-like) and never gets a synthesized "Capítulo 1".

    Returns the items (in spine order), the heading and file of each chapter
    keyed by ``key_prefix + chapter_id``, and the endnotes, keyed the same way.
    """
    # Turn 'footnote' annotations into endnotes: inject in-text markers and
    # collect the globally-numbered list for the back-matter "Notas" section.
    from src.endnotes import build_endnote_artifacts
    injected_texts, endnote_entries = build_endnote_artifacts(
        project_path, texts, start=endnote_start,
    )
    # Captured during the chapter loop so the Notas section can title each group
    # and link back to the right body file.
    chapter_headings: Dict[str, str] = {}
    chapter_files_map: Dict[str, str] = {}
    items: List[Any] = []

    for i, (chapter_id, _) in enumerate(texts, 1):
        # Endnote markers were injected into this text by build_endnote_artifacts.
        text = injected_texts[chapter_id]
        manifest_entry = manifest.get(chapter_id) or {}
        kind = manifest_entry.get('kind', 'chapter')

        if kind == 'chapter' and story_title is not None:
            # A one-chapter work: the heading is the story's title line.
            first_line = _first_nonempty_line(text)
            if len(first_line) > 80 or _HEADING_RE.match(first_line):
                first_line = ''
            display_label = _normalize_allcaps_title(first_line) if first_line \
                else story_title
            xhtml_content = story_text_to_xhtml(text, display_label)
            toc_label = display_label
            section_heading = display_label
        elif kind == 'chapter':
            display_number = manifest_entry.get('number', i) if manifest_entry \
                else i
            xhtml_content = chapter_text_to_xhtml(
                text, display_number, heading_config=heading_config,
            )
            heading, subtitle, _ = detect_chapter_heading(
                text,
                chapter_number=display_number,
                heading_config=heading_config,
            )
            norm_heading = _normalize_heading(heading) if heading else ''
            toc_label = norm_heading or f'Chapter {display_number}'
            section_heading = toc_label
            if subtitle and toc_format != 'heading_only':
                toc_label = f'{toc_label}: {_normalize_allcaps_title(subtitle)}'
            if subtitle and _looks_like_leaked_heading(subtitle):
                logger.warning(
                    "%s: subtitle %r starts with a chapter number, so the heading "
                    "%r was probably invented and the chapter's own heading leaked "
                    "into the subtitle; the TOC will repeat the number",
                    chapter_id, subtitle, norm_heading,
                )
        else:
            # Front- or back-matter section: never synthesize "Chapter N".
            # Prefer the section's own first line (the heading the splitter
            # prepended — already translated in a translated build) over the
            # manifest ``label``, which is captured at split time in the source
            # language. This stops an English "Foreword" being stacked on top of
            # a Spanish "Prólogo" body. Guard against promoting a body paragraph
            # by only trusting a short, heading-like first line.
            # When the translated first line matches the manifest label
            # case-insensitively, keep the manifest's casing ("Dedicatoria"
            # rather than "DEDICATORIA").
            label = (manifest_entry.get('label') or '').strip()
            heading, _, _ = detect_chapter_heading(
                text, chapter_number=None, heading_config=heading_config,
            )
            first_line = _first_nonempty_line(text)
            if len(first_line) > 80:
                first_line = ''
            if label and first_line and label.casefold() == first_line.casefold():
                display_label = label
            else:
                display_label = heading or first_line or label \
                    or chapter_id.replace('_', ' ').title()
                display_label = _normalize_allcaps_title(display_label)
            # One source of truth with matter_text_to_xhtml: stricter matter
            # heuristics (not detect_chapter_heading's looser <200 rule).
            _, subtitle, _ = _matter_subtitle_from_text(text, display_label)
            xhtml_content = matter_text_to_xhtml(text, display_label)
            toc_label = display_label
            section_heading = display_label
            if subtitle and subtitle.casefold() != display_label.casefold():
                toc_label = f'{display_label}: {_normalize_allcaps_title(subtitle)}'

        file_name = f'{file_prefix}chapter_{i:02d}.xhtml'
        chapter_item = epub.EpubHtml(
            title=toc_label,
            file_name=file_name,
            lang=language,
        )
        xhtml_content = _apply_image_widths(xhtml_content, image_widths)
        xhtml_content = _prefix_image_srcs(xhtml_content, image_prefix)
        chapter_item.set_content(xhtml_content.encode('utf-8'))
        chapter_item.add_item(css_item)
        book.add_item(chapter_item)
        items.append(chapter_item)

        chapter_headings[key_prefix + chapter_id] = section_heading
        chapter_files_map[key_prefix + chapter_id] = file_name

    if key_prefix:
        endnote_entries = [
            e._replace(chapter_id=key_prefix + e.chapter_id) for e in endnote_entries
        ]
    return _RenderedChapters(items, chapter_headings, chapter_files_map, endnote_entries)


def _finish_book(
    book: epub.EpubBook,
    css_item: epub.EpubItem,
    spine: List[Any],
    toc: List[Any],
    *,
    language: str,
    endnote_entries: List[Any],
    chapter_headings: Dict[str, str],
    chapter_files_map: Dict[str, str],
    translator_note_heading: Optional[str],
    translator_note_body: Optional[str],
    work_titles: Optional[Dict[str, str]] = None,
    markup: Optional[PageMarkup] = None,
) -> None:
    """Append Notas and the translator note, then set the TOC, spine and nav."""
    from src.endnotes import render_endnotes_xhtml

    # Append the "Notas" endnotes section after the last chapter and before the
    # translator note (which is appended last below).
    if endnote_entries:
        endnotes_xhtml = render_endnotes_xhtml(
            endnote_entries, chapter_headings, chapter_files_map,
            work_titles=work_titles,
        )
        endnotes_item = epub.EpubHtml(
            uid='endnotes',
            title='Notas',
            file_name='endnotes.xhtml',
            lang=language,
        )
        endnotes_item.set_content(endnotes_xhtml.encode('utf-8'))
        endnotes_item.add_item(css_item)
        book.add_item(endnotes_item)
        spine.append(endnotes_item)
        toc.append(endnotes_item)
        logger.info("Endnotes section appended (%d notes)", len(endnote_entries))

    # Append optional "Note from the Translator" as the final chapter.
    if translator_note_body is not None:
        body_text = str(translator_note_body)
        # Blank in this target counts as blank: a note made only of [LIBRE]
        # blocks gives the Kindle build no note page.
        stripped_body, _ = _strip_image_blocks(
            _prepare_page_body(body_text, markup, warn=False))
        if stripped_body.strip():
            heading_text = (translator_note_heading or "").strip() \
                or _DEFAULT_TRANSLATOR_HEADING
            note_xhtml = note_text_to_xhtml(heading_text, body_text, markup)
            note_item = epub.EpubHtml(
                uid='translator_note',
                title=heading_text,
                file_name='translator_note.xhtml',
                lang=language,
            )
            note_item.set_content(note_xhtml.encode('utf-8'))
            note_item.add_item(css_item)
            book.add_item(note_item)
            spine.append(note_item)
            toc.append(note_item)
            logger.info("Translator note appended")
        else:
            logger.info("Translator note skipped (empty body)")

    book.toc = toc
    book.spine = spine

    # Add navigation files
    book.add_item(epub.EpubNcx())
    nav_item = epub.EpubNav()
    nav_item.add_link(href='style.css', rel='stylesheet', type='text/css')
    book.add_item(nav_item)


def _resolve_cover(
    project_path: Path, cover_image: Optional[Path]
) -> Optional[Path]:
    """Resolve cover image path, with auto-detection fallback."""
    if cover_image is not None:
        p = Path(cover_image)
        if not p.is_absolute():
            p = project_path / p
        if p.exists():
            return p
        logger.warning(f"Specified cover not found: {p}")
        return None

    # Auto-detect
    for name in ('cover.jpg', 'cover.jpeg', 'cover.png'):
        candidate = project_path / 'images' / name
        if candidate.exists():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Collections: one volume bound from several projects (src/collection.py)
# ---------------------------------------------------------------------------

class CollectionBuildResult(NamedTuple):
    path: Path
    #: One ``{slug, included, skipped}`` per member, in volume order.
    works: List[Dict[str, Any]]
    endnotes: int


def _chapter_sort_key(chapter_id: str) -> Tuple[int, str]:
    """Numeric order for ``chapter_NN`` ids, matching ``_sort_chapter_files``."""
    m = re.search(r'(\d+)$', chapter_id)
    return (int(m.group(1)) if m else 0, chapter_id)


def _chapter_kind_count(project_path: Path) -> int:
    """How many of the project's chapters are ``kind: chapter`` (not front/back matter)."""
    manifest = _load_chapter_manifest(project_path)
    ids = [cid for cid in _discover_chunk_chapters(project_path / 'chunks')
           if cid.startswith('chapter_')]
    return sum(1 for cid in ids if (manifest.get(cid) or {}).get('kind', 'chapter') == 'chapter')


def _member_original(project_path: Path) -> Tuple[str, Any]:
    """``(original title, year)`` of a member, for its part page and ``dc:source``."""
    def _obj(path: Path) -> Dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    project = _obj(project_path / 'project.json')
    harness = _obj(project_path / '.harness' / 'config.json')
    ingest = _obj(project_path / 'ingest_report.json').get('metadata') or {}
    if not isinstance(ingest, dict):
        ingest = {}
    original = next(
        (str(v).strip() for v in (project.get('source_title'), harness.get('title'),
                                  ingest.get('title')) if v and str(v).strip()),
        '',
    )
    return original, project.get('original_year')


def build_collection_epub(
    collection_dir: Path,
    *,
    allow_partial: bool = False,
    output_path: Optional[Path] = None,
    target: str = KINDLE,
) -> CollectionBuildResult:
    """Build one EPUB from every member of a collection.

    Spine: (frontispiece ->) title page -> copyright -> nav -> Sobre este libro -> for each member, its part page
    (a multi-chapter member only, unless ``part_page`` says otherwise) and its
    chapters, front matter included -> Notas -> the volume's translator note.

    Each member's xhtml is named ``wNN_chapter_MM.xhtml`` and its images sit
    under ``images/wNN/``, so two works' ``chapter_01`` or ``illus01.jpg`` never
    collide. Endnotes number continuously across the volume, on one Notas page
    grouped by work and then chapter. A multi-chapter member is a nested TOC
    section; a one-chapter story is one flat entry titled by its own first line.

    Metadata comes from the collection's own ``project.json`` and sidecars
    (:func:`src.book_metadata.epub_kwargs`), with one ``dc:creator`` per
    distinct member author and one ``dc:source`` per member.

    Raises ``ValueError`` when a member has untranslated chapters (unless
    ``allow_partial``, which leaves them out and reports them) or when nothing
    is translated at all, and ``FileNotFoundError`` for a member slug that no
    longer resolves to a project.
    """
    from src import collection as collection_mod
    from src.book_metadata import epub_kwargs

    collection_dir = Path(collection_dir)
    coll = collection_mod.load_collection(collection_dir)
    if not coll.members:
        raise ValueError(f'collection {coll.slug!r} has no members')
    unresolved = [m.slug for m in coll.members if m.path is None]
    if unresolved:
        raise FileNotFoundError(
            f'collection {coll.slug!r} lists projects that do not exist: {", ".join(unresolved)}')

    meta = epub_kwargs(collection_dir)
    title = meta.get('title') or coll.slug
    language = meta.get('language') or 'es'
    volume_toc_format = _load_toc_format(collection_dir)

    gathered = []
    for idx, member in enumerate(coll.members, 1):
        texts, included, skipped = _combine_translated_chapters(member.path)
        ordered = sorted(
            ((cid, text) for cid, text in texts.items() if cid.startswith('chapter_')),
            key=lambda pair: _chapter_sort_key(pair[0]),
        )
        gathered.append((idx, member, ordered, included, skipped))
    # A member with no chunks at all (set up, never chunked) is incomplete too:
    # it would otherwise drop out of the volume without a word.
    incomplete = {}
    for _, m, _, included, skipped in gathered:
        if skipped:
            incomplete[m.slug] = f'{len(skipped)} untranslated'
        elif not included:
            incomplete[m.slug] = 'not chunked yet'
    if incomplete and not allow_partial:
        detail = '; '.join(f'{slug}: {why}' for slug, why in incomplete.items())
        raise ValueError(f'Collection has untranslated chapters ({detail}); '
                         f'pass allow_partial to build without them')
    if not any(ordered for _, _, ordered, _, _ in gathered):
        raise ValueError('No fully translated chapters found in any member')

    originals = {m.slug: _member_original(m.path) for _, m, _, _, _ in gathered}
    authors = collection_mod.member_authors(coll) or [meta.get('author') or 'Unknown']
    site_slug = meta.get('site_slug') or coll.slug
    pub = _resolve_publication(
        target=target,
        quotation_dirs=[collection_dir] + [m.path for _, m, ordered, _, _ in gathered if ordered],
        publish=meta.get('publish'), edition=meta.get('edition'), site_slug=site_slug,
        front_matter=meta.get('front_matter'),
        edition_notice_body=meta.get('edition_notice_body'), rights=meta.get('rights'),
    )
    book, css_item = _new_book(
        identifier=f'translate-books-{coll.slug}',
        title=title, language=language, authors=authors,
        translator=meta.get('translator'),
        translator_role=meta.get('translator_role') or 'trl',
        description=meta.get('description'), rights=pub.rights,
        sources=[originals[m.slug][0] for _, m, ordered, _, _ in gathered if ordered],
        publisher=meta.get('publisher'), subtitle=meta.get('subtitle'),
        subjects=meta.get('subjects'), date=meta.get('date'),
        cover_path=_resolve_cover(collection_dir, None),
        css=_DEFAULT_CSS + _COLLECTION_CSS,
    )
    for idx, member, ordered, _, _ in gathered:
        _embed_images(book, member.path, [text for _, text in ordered],
                      image_dir=f'images/w{idx:02d}')
    frontispiece = _load_frontispiece(collection_dir, pub.front_matter)
    _embed_frontispiece(book, collection_dir, frontispiece)
    spine = _front_matter_items(
        book, css_item, title=title, language=language, subtitle=meta.get('subtitle'),
        author=meta.get('author'), translator=meta.get('translator'),
        publisher=meta.get('publisher'), front_matter=pub.front_matter,
        edition_notice_heading=meta.get('edition_notice_heading'),
        edition_notice_body=pub.notice_body, edition=pub.edition_label, markup=pub.markup,
        frontispiece=frontispiece,
    )
    spine.append('nav')
    about = _about_book_item(book, css_item, meta.get('about_book_heading'),
                             meta.get('about_book_body'), markup=pub.markup, language=language)

    toc: List[Any] = []
    if about is not None:
        spine.append(about)
        toc.append(about)
    endnote_entries: List[Any] = []
    chapter_headings: Dict[str, str] = {}
    chapter_files_map: Dict[str, str] = {}
    work_titles: Dict[str, str] = {}
    works: List[Dict[str, Any]] = []
    for idx, member, ordered, included, skipped in gathered:
        works.append({'slug': member.slug, 'included': included, 'skipped': skipped})
        if not ordered:
            continue
        prefix = f'w{idx:02d}'
        work_title = collection_mod.part_title(member)
        chapter_count = _chapter_kind_count(member.path)
        want_part_page = member.part_page if isinstance(member.part_page, bool) \
            else chapter_count > 1

        part_item = None
        if want_part_page:
            original, year = originals[member.slug]
            member_author = collection_mod.member_metadata(member).get('resolved_author')
            part_item = epub.EpubHtml(
                uid=f'{prefix}_part', title=work_title,
                file_name=f'{prefix}_part.xhtml', lang=language,
            )
            part_item.set_content(
                part_page_to_xhtml(work_title, original, member_author, year).encode('utf-8'))
            part_item.add_item(css_item)
            book.add_item(part_item)
            spine.append(part_item)

        heading_config = _apply_language_default_label(
            _load_chapter_heading_config(member.path), language)
        rendered = _render_chapters(
            book, member.path, ordered,
            heading_config=heading_config,
            manifest=_load_chapter_manifest(member.path),
            toc_format=volume_toc_format or _load_toc_format(member.path),
            image_widths=_load_image_widths(member.path),
            css_item=css_item, language=language,
            file_prefix=f'{prefix}_', image_prefix=f'{prefix}/', key_prefix=f'{prefix}/',
            endnote_start=len(endnote_entries),
            story_title=work_title if chapter_count == 1 else None,
        )
        spine.extend(rendered.items)
        if part_item is not None:
            toc.append((epub.Section(work_title, href=part_item.file_name), rendered.items))
        elif len(rendered.items) > 1:
            # No part page to point at: the section opens on the work's first page
            # (an NCX navPoint cannot have an empty src).
            toc.append((epub.Section(work_title, href=rendered.items[0].file_name),
                        rendered.items))
        else:
            toc.extend(rendered.items)
        endnote_entries.extend(rendered.endnotes)
        chapter_headings.update(rendered.chapter_headings)
        chapter_files_map.update(rendered.chapter_files_map)
        work_titles.update({key: work_title for key in rendered.chapter_files_map})

    _finish_book(
        book, css_item, spine, toc, language=language,
        endnote_entries=endnote_entries,
        chapter_headings=chapter_headings,
        chapter_files_map=chapter_files_map,
        translator_note_heading=meta.get('translator_note_heading'),
        translator_note_body=meta.get('translator_note_body'),
        work_titles=work_titles,
        markup=pub.markup,
    )

    if output_path is None:
        output_path = default_epub_path(
            collection_dir, title, target=target, site_slug=site_slug)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    epub.write_epub(str(output_path), book)
    logger.info(f"Collection EPUB written to {output_path}")
    return CollectionBuildResult(path=output_path, works=works, endnotes=len(endnote_entries))
