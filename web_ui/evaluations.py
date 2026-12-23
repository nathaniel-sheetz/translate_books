"""
Per-chunk evaluator persistence helpers for the Flask dashboard.

Results for each chunk are written to
``projects/<project_id>/evaluations/<chunk_id>.json`` (one file per chunk,
single source of truth — overwritten on each rerun). User feedback on
individual issues is appended to ``_feedback.jsonl`` in the same directory.

The module intentionally has no Flask or request-global dependencies so it
can be unit-tested against a bare ``tmp_path`` directory.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import is_dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, NamedTuple, Optional

from src.app_config import get_enabled_evaluators, get_blacklist_path
from src.evaluators import aggregate_results, run_all_evaluators
from src.evaluators.location_normalizer import NormalizedIssue, fan_out_issues
from src.models import (
    Blacklist,
    Chunk,
    EvalResult,
    EvaluationConfig,
    Glossary,
    IgnoredTerms,
)
from src.utils.file_io import load_blacklist, load_glossary, load_ignored_terms
from src.utils.text_utils import normalize_newlines

logger = logging.getLogger(__name__)

_FEEDBACK_FILENAME = "_feedback.jsonl"

#: The four labels a person gives a finding. These are the ground truth the
#: replay scripts and ``editorial_metrics`` score precision from — ``resolved``
#: is "real defect", ``false_positive`` is "noise" — so only a human may write
#: them. The web feedback route accepts exactly this set.
HUMAN_FEEDBACK_TYPES = frozenset(
    {"false_positive", "bad_message", "missing_context_gap", "resolved"}
)

#: ``applied``: ``run_judges.py apply`` spliced this finding's suggestion into
#: the text. Written by the machine, never by a button. It hides the finding
#: like any mark (:func:`is_dismissed`), but it is *not* a precision label: a
#: fix applied from a bulk-approved plan was never individually judged real,
#: and counting it as ``resolved`` would feed unreviewed labels into the triage
#: floor and per-rule precision. Every replay script whitelists
#: ``resolved``/``false_positive``, so this label is invisible to them.
#:
#: ``review_dismissed``: the book review's findings board dismissed this finding
#: on the model's pre-selected vote, which the user approved with the board but
#: did not pick themselves. It hides the finding like any mark and, like
#: ``applied``, is not a precision label: the replay scripts must never read a
#: model's vote as a person's. A dismissal the user *picked* on the board is a
#: plain ``false_positive``.
MACHINE_FEEDBACK_TYPES = frozenset({"applied", "review_dismissed"})

_ALLOWED_FEEDBACK_TYPES = HUMAN_FEEDBACK_TYPES | MACHINE_FEEDBACK_TYPES

#: The labels :func:`_carry_marks_forward` moves onto a re-keyed finding: the
#: ones that say the finding was wrong, which an edit elsewhere cannot change.
#: ``resolved`` and ``applied`` say the text was changed to fix it, so a finding
#: still standing after a later edit is one the fix did not reach, and showing
#: it again is the point.
CARRIED_FEEDBACK_TYPES = frozenset(
    {"false_positive", "bad_message", "missing_context_gap", "review_dismissed"}
)

#: Where a ``resolved`` mark came from when the reader's Apply or Edit button
#: wrote it on a Save. Still a human label — one finding, ruled on by a person —
#: so it scores as ``resolved`` everywhere; this only says which button.
RESOLVED_VIA = frozenset({"reader_apply", "reader_edit", "book_review_board"})

#: What became of the judge's suggestion on that Save. ``verbatim``: the
#: previewed swap went in untouched. ``edited``: Apply, with the text changed
#: first. ``manual``: Edit — there was no applicable swap, the fix was typed.
#: ``none``: saved with the sentence unchanged, i.e. "real, nothing to do here".
SUGGESTION_USED = frozenset({"verbatim", "edited", "manual", "none"})

# ── Machine triage of the coded checkers ─────────────────────────────────────
#
# Deliberately a SEPARATE file from ``_feedback.jsonl``. That file is the
# labelled corpus ``scripts/replay_dictionary_marks.py`` and
# ``scripts/replay_grammar_marks.py`` compute per-rule precision from, and its
# records carry no author field — a machine verdict written there would be
# indistinguishable from a human one and would contaminate the very numbers the
# suppression cutoff is tuned against. The reader's "Ignore in this book" button
# already refuses to bulk-write there for the same reason
# (``web_ui/static/reader.js``).
_TRIAGE_FILENAME = "_triage.jsonl"

#: What a triage verdict may say. ``suppress`` hides the finding from the
#: working surfaces; ``keep`` suppresses nothing and is recorded only so a
#: re-run does not pay to ask again.
TRIAGE_VERDICTS = frozenset({"suppress", "keep"})

#: A ``suppress`` verdict below this confidence suppresses nothing. Set from the
#: loss/benefit curve ``scripts/replay_triage.py`` prints: the floor is chosen so
#: that no ``resolved`` mark in the labelled corpus is suppressed, which is the
#: only veto. Raising it lets more noise through, which costs a reader a glance;
#: lowering it risks a real defect, which is lost silently. It moves only with a
#: replay number attached.
TRIAGE_CONFIDENCE_FLOOR = 0.85

#: Floors for models calibrated apart from the one above, keyed on the
#: ``(model, effort)`` a verdict records. ``TRIAGE_CONFIDENCE_FLOOR`` was swept
#: on Grok 4.6 and stays the floor for every model not listed here, so Grok's
#: verdicts keep it untouched.
#:
#: Sonnet 5.5 at medium is the Claude backup (2026-12-08,
#: ``docs/design/claude-triage-calibration.md``): 0.92 is the lowest floor at
#: which it hid no real defect on the calibration findings Grok also judged. It
#: removes about 63% of the noise Grok@0.85 removes there -- a backup for when
#: Cursor is out of usage, not a replacement.
TRIAGE_MODEL_FLOORS: dict[tuple[str, str], float] = {
    ("claude-sonnet-5-5", "medium"): 0.92,
}


def triage_floor_for(model: Optional[str], effort: Optional[str] = None) -> float:
    """The confidence floor a verdict from ``model`` at ``effort`` is held to.

    A listed model at an effort nobody swept, or with no effort recorded (every
    verdict written before effort was), gets the *highest* floor listed for that
    model rather than the corpus default: the calibration says nothing about the
    other effort, and a higher floor only lets more noise through. A model not
    listed at all gets ``TRIAGE_CONFIDENCE_FLOOR``.
    """
    if not model:
        return TRIAGE_CONFIDENCE_FLOOR
    exact = TRIAGE_MODEL_FLOORS.get((model, effort or ""))
    if exact is not None:
        return exact
    same_model = [f for (m, _), f in TRIAGE_MODEL_FLOORS.items() if m == model]
    return max(same_model) if same_model else TRIAGE_CONFIDENCE_FLOOR

# What a mark means to a reader, as opposed to what it means to evaluator
# tuning. `resolved` is the only one that says the *book* changed, and reading
# "fixed" off a card is the point of showing marked findings at all; the other
# three say the finding was wrong in one of three ways. `applied` also says the
# book changed, but that a machine changed it from an approved plan rather than
# that you ruled on this one finding. The recommendations screen renders these as
# its status chips (`web_ui/app.py:_finding_item`); an unmarked finding is `open`
# and appears in no map.
FEEDBACK_STATUSES: dict[str, str] = {
    "resolved": "fixed",
    "applied": "applied",
    "review_dismissed": "not_a_problem",
    "false_positive": "not_a_problem",
    "bad_message": "bad_message",
    "missing_context_gap": "missing_context_gap",
}

# Feedback records used to be keyed only by ``(eval_name, issue_index)`` — a
# POSITION in the evaluator's issue list, recomputed by ``enumerate`` at read
# time. Re-running an evaluator rewrites that list wholesale, so a mark silently
# re-pointed at whatever finding now occupied the slot; 87 marks in the local
# corpus already pointed past the end of their list when this was found, and any
# that landed on a *different* issue were undetectable. ``issue_key`` replaces the position with
# the finding's content, so a mark survives a re-run and stops meaning something
# it never meant.
#
# The separator is a unit separator rather than a common character so that
# content cannot forge a field boundary and collide with another finding.
_KEY_FIELD_SEP = "\x1f"
_KEY_LENGTH = 16


def issue_key(eval_name: str, issue: dict[str, Any]) -> str:
    """Stable content hash for one finding.

    Accepts either a raw evaluator/judge issue (``location`` is a string) or a
    ``normalized_issues`` entry (``location`` is a dict whose ``raw`` holds that
    same string), so the key computed when a mark is written matches the one
    computed when the badge counts are read.

    A finding that carries its own ``finding_key`` wins outright. The derivation
    below hashes ``message``, which assumes the checker reproduces it verbatim on
    a re-run — true of every coded evaluator and false of every LLM judge, which
    rewords the same defect each time and would drop its dismissals on every run.
    A judge that can name a stable identity (rule + excerpt) supplies it via
    :attr:`src.models.Issue.finding_key`; absent, nothing changes.
    """
    explicit = issue.get("finding_key")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()

    location = issue.get("location")
    if isinstance(location, dict):
        location = location.get("raw")
    parts = [
        eval_name or "",
        str(issue.get("severity") or ""),
        str(issue.get("message") or ""),
        str(location or ""),
    ]
    digest = hashlib.sha256(_KEY_FIELD_SEP.join(parts).encode("utf-8")).hexdigest()
    return digest[:_KEY_LENGTH]


# What a coded checker writes into a finding that moves when the text around it
# moves: the occurrence count dictionary and grouped grammar findings carry, and
# blacklist's offset. ``location`` is left out of the anchor entirely: for the
# checkers whose findings move it is nothing but offsets, and for the rest it
# never tells two findings apart.
_ANCHOR_VOLATILE_RES = (
    re.compile(r"\s*\(found \d+ time\(s\)\)"),
    re.compile(r" at position \d+"),
)


def finding_anchor(eval_name: str, issue: dict[str, Any]) -> tuple[str, ...]:
    """A finding's identity with every character offset taken out.

    :func:`issue_key` hashes ``location``, which for the coded checkers is an
    absolute offset (``"Character position 3699"``, ``"char 2297-2304"``), so any
    edit above a finding gives it a new key and orphans every mark standing on
    the old one. This is the identity that survives the edit, used only to carry
    those marks across (:func:`_carry_marks_forward`); the key stays what every
    stored mark was written against.

    Grammar's message keeps its ``Context: '...'`` snippet on purpose: an edit
    inside the sentence changes it, and a verdict formed on the old sentence
    should not vouch for the new one.
    """
    message = str(issue.get("message") or "")
    for pattern in _ANCHOR_VOLATILE_RES:
        message = pattern.sub("", message)
    location = issue.get("location")
    side = location.get("side") if isinstance(location, dict) else None
    return (eval_name or "", str(issue.get("severity") or ""), str(side or ""), message)


def build_dismissed(
    feedback_records: Iterable[dict[str, Any]],
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[tuple[str, Any], dict[str, Any]]]:
    """Split feedback into content-keyed and legacy position-keyed lookups.

    Returns ``(by_key, by_index)``. Records written before ``issue_key`` existed
    have no key and can only be matched positionally, so they land in the second
    map; everything written since matches on content. Pass both to
    :func:`is_dismissed` — which asks only whether a finding is in there — or to
    :func:`feedback_mark`, which hands back the record itself.

    Mappings rather than sets because the recommendations screen shows *what*
    was decided and when, not merely that something was. ``in`` means the same
    thing on both, so every membership caller is unaffected.

    The file is append-only and a finding can be marked more than once, so the
    last record for a key wins: that is the label standing now.
    """
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    by_index: dict[tuple[str, Any], dict[str, Any]] = {}
    for fb in feedback_records:
        eval_name = fb.get("eval_name")
        key = fb.get("issue_key")
        if key:
            by_key[(eval_name, key)] = fb
        else:
            by_index[(eval_name, fb.get("issue_index"))] = fb
    return by_key, by_index


def is_dismissed(
    by_key: dict[tuple[str, str], dict[str, Any]],
    by_index: dict[tuple[str, Any], dict[str, Any]],
    eval_name: str,
    issue_index: Any,
    issue: Optional[dict[str, Any]] = None,
) -> bool:
    """True if this finding carries any feedback label.

    Every feedback type counts as dismissal, the machine-written ``applied``
    included — the distinction between them is tuning signal, not display
    state. A surface that wants the distinction (the recommendations screen
    labels a finding you *fixed* differently from one you called a false
    positive) asks :func:`feedback_mark` instead.
    """
    if issue is not None and (eval_name, issue_key(eval_name, issue)) in by_key:
        return True
    return (eval_name, issue_index) in by_index


def feedback_mark(
    by_key: dict[tuple[str, str], dict[str, Any]],
    by_index: dict[tuple[str, Any], dict[str, Any]],
    eval_name: str,
    issue_index: Any,
    issue: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """The feedback record standing against this finding, or ``None``.

    :func:`is_dismissed`'s answer with the record attached, and deliberately the
    same precedence: a content key beats a legacy positional one, because the
    position stopped meaning anything the moment the evaluator re-ran.
    """
    if issue is not None:
        record = by_key.get((eval_name, issue_key(eval_name, issue)))
        if record is not None:
            return record
    return by_index.get((eval_name, issue_index))


# ``Issue.term`` is newer than the persisted corpus: every evaluation written
# before it existed has ``term: null``, which would make the ignore list inert
# on ~20 books until each was re-evaluated. The dictionary evaluator has always
# opened its message with the flagged word in single quotes
# (``'Sigfridos': Unknown word...``) -- the same convention
# ``location_normalizer._resolve_match_length`` already parses to size its
# highlight -- so the word is recoverable for exactly the findings that need it.
#
# The delimiter is ``': ``, not the first apostrophe. Words carry apostrophes of
# their own -- modern ones internally ("Nag's", "d'Artagnan"), and legacy rows
# on their edges, because the old tokenizer's character class swallowed the
# surrounding quote marks ("'Victory'", "'Sí'", "despacio'"). Splitting on the
# first apostrophe mangled all of them: ``d'oïl_`` parsed as ``d``, which is
# then discarded as a single character, and a leading apostrophe made the
# pattern fail outright, so ``issue_term`` returned None and the finding
# dropped out of every term-keyed join silently.
#
# Non-greedy on purpose. A tokenized word can never contain ``': ``, so the
# first one always ends the term, whereas a greedy ``.+`` would run on to the
# last one and swallow any reason string that ever grew a colon-quote of its
# own.
#
# Scoped to ``dictionary`` on purpose. ``blacklist`` shares the message shape
# but is not ignorable, and ``grammar``'s message is LanguageTool's localized
# Spanish prose, which never carries the token; grammar keeps needing a re-run
# to gain a ``rule_id`` regardless, and without one it is never suppressed.
_QUOTED_TERM_RE = re.compile(r"^'(.+?)':")


def issue_term(eval_name: str, issue: dict[str, Any]) -> Optional[str]:
    """The surface form a finding is about, preferring the stored field."""
    term = issue.get("term")
    if term:
        return term
    if eval_name == "dictionary":
        m = _QUOTED_TERM_RE.match(str(issue.get("message") or ""))
        if m:
            return m.group(1)
    return None


def is_ignored(
    ignored: Optional[IgnoredTerms],
    eval_name: str,
    issue: Optional[dict[str, Any]],
) -> bool:
    """True if this finding names a term the book has put on its ignore list.

    A *sibling* of :func:`is_dismissed`, not a replacement. A dismissal is one
    human judgment about one finding; an ignore is one judgment about a term,
    applied to every finding that names it, book-wide.

    Deliberately filtered here at read time rather than suppressed inside the
    evaluator (which is what putting the word in the glossary does):

    - Add and remove stay symmetric. Evaluate-time suppression can only be
      undone by another full rerun, because the finding is no longer in the
      stored evaluation to bring back.
    - ``evaluations/<chunk_id>.json`` keeps recording what the checker actually
      found, so the per-rule precision arithmetic stays measurable.
    - It is free: ``dictionary`` is a local enchant lookup, not an API call.

    The cost, matching how dismissals already behave: the evaluator's own
    ``score`` / ``passed`` / ``metadata`` still count ignored words. Only the
    finding counts and lists respond.
    """
    if not ignored or not ignored.terms or not issue:
        return False
    return ignored.matches(eval_name, issue_term(eval_name, issue), issue.get("rule_id"))


def build_triaged(
    triage_records: Iterable[dict[str, Any]],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Index machine-triage records by ``(eval_name, issue_key)``.

    One map, where :func:`build_dismissed` returns two: triage records are
    written by this codebase and always carry a key, so there is no legacy
    position-keyed tier to fall back to.

    The file is append-only and a finding can be re-triaged — a new model, a new
    prompt version — so the last record for a key wins. That is the verdict
    standing now.
    """
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for record in triage_records:
        key = record.get("issue_key")
        if key:
            by_key[(record.get("eval_name"), key)] = record
    return by_key


def triage_mark(
    by_key: dict[tuple[str, str], dict[str, Any]],
    eval_name: str,
    issue: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """The triage record standing against this finding, whatever it says.

    :func:`is_triaged`'s answer with the record attached, and the way a surface
    that wants to *show* the machine's reasoning gets at it — the recommendations
    screen renders the verdict and its reason rather than hiding the finding.
    """
    if issue is None:
        return None
    return by_key.get((eval_name, issue_key(eval_name, issue)))


def triage_hides(
    record: Optional[dict[str, Any]], *, floor: Optional[float] = None
) -> bool:
    """Whether one triage record actually suppresses the finding it names.

    The single definition of that question. :func:`is_triaged` answers it for a
    finding, and the recommendations screen answers it for a record it already
    holds; both go through here so a card can never label a finding
    ``auto_suppressed`` that the review list still shows.

    Only ``suppress`` at or above the floor hides anything. With no ``floor``
    given, the floor is the record's own: :func:`triage_floor_for` its
    ``model`` and ``effort``. A malformed confidence is not a licence to hide a
    finding.
    """
    if not record or record.get("verdict") != "suppress":
        return False
    if floor is None:
        floor = triage_floor_for(record.get("model"), record.get("effort"))
    try:
        return float(record.get("confidence") or 0.0) >= floor
    except (TypeError, ValueError):
        return False


def is_triaged(
    by_key: dict[tuple[str, str], dict[str, Any]],
    eval_name: str,
    issue: Optional[dict[str, Any]],
    *,
    floor: Optional[float] = None,
) -> bool:
    """True if a machine verdict suppresses this finding.

    A *third* gate beside :func:`is_dismissed` and :func:`is_ignored`, and the
    narrowest of the three: a dismissal is one human judgment about one finding,
    an ignore is one human judgment about a term applied book-wide, and this is
    a model's judgment about one finding — so it is the only one carrying a
    confidence, and the only one with a floor under it.

    Only ``suppress`` at or above the floor hides anything -- ``floor`` if given,
    else the verdict's own model's (:func:`triage_floor_for`). A ``keep``, and a
    ``suppress`` the model was not sure enough about, both leave the finding live
    for the human.

    The finding itself is never deleted: it stays in
    ``evaluations/<chunk_id>.json`` exactly as the checker wrote it, so the
    per-rule precision arithmetic stays measurable and the triage pass's own
    false-positive rate stays auditable. That is the same reasoning that keeps
    :func:`is_ignored` a read-time filter rather than an evaluate-time
    suppression.
    """
    return triage_hides(triage_mark(by_key, eval_name, issue), floor=floor)


# ---------------------------------------------------------------------------
# Paths


def _eval_results_dir(project_dir: Path) -> Path:
    """Return ``projects/<id>/evaluations/`` (does not create it)."""
    return Path(project_dir) / "evaluations"


def _eval_file(project_dir: Path, chunk_id: str) -> Path:
    """Return the path to a chunk's evaluation JSON file."""
    return _eval_results_dir(project_dir) / f"{chunk_id}.json"


def _feedback_file(project_dir: Path) -> Path:
    """Return the path to the per-project feedback JSONL file."""
    return _eval_results_dir(project_dir) / _FEEDBACK_FILENAME


def _triage_file(project_dir: Path) -> Path:
    """Return the path to the per-project machine-triage JSONL file."""
    return _eval_results_dir(project_dir) / _TRIAGE_FILENAME


# ---------------------------------------------------------------------------
# Anchoring findings onto reader sentences
#
# These two live here rather than in ``web_ui/app.py`` so that non-web callers
# can reuse them — ``src/triage`` needs a finding's sentence, and importing the
# Flask module to get two pure functions would instantiate the whole server.
# ``app.py`` imports them back under their original private names, the same way
# ``src/utils/text_utils.py`` already hosts helpers moved out of ``app.py``.


def attach_text_in_chunk(
    alignment_data: dict, chunks_dir: Path, target_lang: str = "es"
) -> None:
    """Mutate alignment rows to include `text_in_chunk` (and chunk char offsets).

    The aligner emits `es` text via pysbd.split + .strip() + " ".join() for N:1
    groups, which is NOT byte-identical to chunk.translated_text. The reader's
    retranslate flow needs the literal chunk substring so /api/sentence/replace
    can find it without fuzzy matching. We re-split each chunk's translated_text
    with the same splitter the aligner uses and walk char positions.
    """
    from collections import defaultdict
    from src.sentence_aligner import _split_sentences_with_para_indices

    rows_by_chunk: dict[str, list[dict]] = defaultdict(list)
    for row in alignment_data.get("alignments", []):
        cid = row.get("chunk_id")
        if cid and "es_idx" in row:
            rows_by_chunk[cid].append(row)

    for chunk_id, rows in rows_by_chunk.items():
        chunk_path = chunks_dir / f"{chunk_id}.json"
        if not chunk_path.exists():
            continue
        try:
            chunk_data = json.loads(chunk_path.read_text(encoding="utf-8"))
            chunk_mtime = chunk_path.stat().st_mtime
        except (json.JSONDecodeError, OSError):
            continue
        chunk_text = chunk_data.get("translated_text") or ""
        if not chunk_text:
            continue

        try:
            sentences, _ = _split_sentences_with_para_indices(chunk_text, target_lang)
        except Exception:
            continue

        ranges: list[Optional[tuple[int, int]]] = []
        cursor = 0
        for sent in sentences:
            idx = chunk_text.find(sent, cursor)
            if idx == -1:
                stripped = sent.strip()
                idx = chunk_text.find(stripped, cursor) if stripped else -1
                if idx == -1:
                    ranges.append(None)
                    continue
                ranges.append((idx, idx + len(stripped)))
                cursor = idx + len(stripped)
            else:
                ranges.append((idx, idx + len(sent)))
                cursor = idx + len(sent)

        # The aligner offsets es_idx by cumulative chunk counts. The minimum
        # es_idx in this chunk's rows is the chunk-local offset.
        es_offset = min(r["es_idx"] for r in rows)

        for row in rows:
            indices = row.get("es_indices") or [row["es_idx"]]
            local = [i - es_offset for i in indices]
            valid = [li for li in local if 0 <= li < len(ranges) and ranges[li] is not None]
            if not valid:
                continue
            start = ranges[valid[0]][0]
            end = ranges[valid[-1]][1]
            row["text_in_chunk"] = chunk_text[start:end]
            row["chunk_offset_start"] = start
            row["chunk_offset_end"] = end
            row["chunk_mtime"] = chunk_mtime


def row_containing_offset(
    rows_sorted: list[dict], offset: int, chunk_text: str = ""
) -> Optional[dict]:
    """Return the alignment row whose chunk char span contains ``offset``.

    ``rows_sorted`` must be sorted by ``chunk_offset_start``. Uses a half-open
    ``[start, end)`` test — the same coordinate space as the coded evaluators'
    ``char_start`` (both index into the chunk's ``translated_text``).

    Fallback tier: sentence spans do not tile the chunk, so an offset can land
    in the gap between two rows — most often the blank run a paragraph break
    leaves behind. Given ``chunk_text``, such an offset is attributed to the
    *following* row, but only when every character from the offset up to that
    row's start is whitespace. A finding sitting on the blank run in front of a
    sentence belongs to that sentence; one sitting on real prose no row covers
    (an ``[IMAGE:…]`` token, a sentence the splitter dropped) must not silently
    jump over it, so it stays unanchored and reaches the reader's overflow bin.
    """
    following = None
    for row in rows_sorted:
        start = row.get("chunk_offset_start")
        end = row.get("chunk_offset_end")
        if start is None or end is None:
            continue
        if start <= offset < end:
            return row
        if following is None and start > offset:
            following = row
    if following is None or not chunk_text or offset < 0:
        return None
    gap = chunk_text[offset:following["chunk_offset_start"]]
    return following if gap and not gap.strip() else None


# ---------------------------------------------------------------------------
# Serialization helpers


def _serialize_result(result: EvalResult) -> dict[str, Any]:
    """Dump an :class:`EvalResult` to a JSON-safe dict."""
    try:
        return result.model_dump(mode="json")
    except Exception:
        # Defensive fallback for older pydantic versions.
        return json.loads(result.model_dump_json())


def _rehydrate_result(payload: dict[str, Any]) -> Optional[EvalResult]:
    """Rebuild an :class:`EvalResult` from a previously persisted dict.

    Used when a narrowed rerun carries an untouched evaluator's results
    forward. Returns ``None`` if the stored shape no longer validates (an old
    file written before a model change), in which case that evaluator's
    findings are simply dropped rather than crashing the rerun.
    """
    try:
        return EvalResult.model_validate(payload)
    except Exception as e:  # noqa: BLE001 - a stale on-disk shape is not fatal
        logger.debug("Could not rehydrate persisted eval result: %s", e)
        return None


def _serialize_issue(issue: NormalizedIssue | dict[str, Any]) -> dict[str, Any]:
    """Accept either a ``NormalizedIssue`` or a plain dict and return a dict."""
    if isinstance(issue, NormalizedIssue):
        return issue.to_dict()
    if is_dataclass(issue):
        return asdict(issue)
    return dict(issue)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write ``payload`` to ``path`` atomically via a temp file rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Per-evaluator freshness ledger
#
# ``evaluations/<chunk>.json`` carries an ``eval_runs`` block:
#
#     "eval_runs": {"grammar": {"at": "<iso>", "text_sha": "<sha256>"}, ...}
#
# recording, per evaluator/judge, the hash of the ``translated_text`` it
# actually judged. Every path that rewrites a chunk (the chunk editor,
# /api/correction, /api/apply-corrections, /api/sentence/replace, a judge
# apply) changes that hash, so a persisted verdict can no longer assert itself
# against prose it never saw — without any of those paths having to remember to
# stamp a flag.


def chunk_text_sha(text: str) -> str:
    """Content hash of a chunk translation, newline-normalized first.

    Normalizing means a CRLF/LF round-trip through an editor is not mistaken
    for an edit — the same normalization the reader's review anchoring applies
    before searching chunk text.
    """
    return hashlib.sha256(normalize_newlines(text or "").encode("utf-8")).hexdigest()


def current_chunk_sha(project_dir: Path, chunk_id: str) -> Optional[str]:
    """Hash the chunk's translation as it currently sits on disk.

    Returns ``None`` when the chunk file is missing or unreadable — callers
    treat that as "cannot judge freshness" rather than "stale", so a project
    whose chunks moved does not paint every badge red.
    """
    path = Path(project_dir) / "chunks" / f"{chunk_id}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    return chunk_text_sha(data.get("translated_text") or "")


def _entry_predates(entry: Optional[dict[str, Any]], since: Optional[str]) -> bool:
    """Was this ledger entry recorded before ``since`` (an ISO stamp)?

    An evaluator with no entry, or one whose ``at`` will not parse, counts as
    predating: no evidence that it re-ran is not evidence that it did. Used to
    scope the chunk-level ``stale`` flag to the evaluators it still describes.
    """
    ran_at = entry.get("at") if isinstance(entry, dict) else None
    if not (since and ran_at):
        return True
    try:
        return datetime.fromisoformat(str(ran_at)) < datetime.fromisoformat(str(since))
    except ValueError:
        return True


def _flag_still_covers(
    runs: dict[str, Any], names: Iterable[str], since: Optional[str],
) -> bool:
    """Does the chunk-level ``stale`` marker still describe any evaluator?

    The marker means "the text moved under the verdicts recorded before
    ``stale_since``". An evaluator whose ledger entry is dated at or after that
    stamp has re-run against the newer prose and carries its own evidence, so
    the marker stops describing it (the same scoping :func:`_flag_covers`
    applies when reading). Once it describes nobody it must be dropped —
    otherwise it outlives its own scope and no amount of re-running clears it.

    Both writers share this predicate: :func:`merge_judge_result` asks it of the
    ledger it just stamped, and :func:`evaluate_and_persist_chunk` asks it of
    the evaluators its own run is *not* refreshing.
    """
    return any(_entry_predates(runs.get(name), since) for name in names)


def _stamp_eval_runs(
    previous: Optional[dict[str, Any]],
    names: Iterable[str],
    text_sha: Optional[str],
    *,
    keep: Optional[Iterable[str]] = None,
) -> Optional[dict[str, Any]]:
    """Merge a run of ``names`` into the previous ledger.

    ``keep`` names the evaluators whose *findings* survive into the payload
    being written, so their prior ledger entry is carried over untouched — a
    coded rerun must not silently claim the dialogue judge is current, and it
    must not erase the judge's ledger either. Everything else is dropped: an
    evaluator whose results are no longer in the file has no run to record.
    ``None`` keeps the whole prior ledger (a patch-in-place write).
    """
    prior: dict[str, Any] = {}
    if isinstance(previous, dict):
        raw = previous.get("eval_runs")
        if isinstance(raw, dict):
            prior = {k: v for k, v in raw.items() if isinstance(v, dict)}

    if keep is None:
        ledger = dict(prior)
    else:
        keep_set = set(keep)
        ledger = {k: v for k, v in prior.items() if k in keep_set}

    now = datetime.now().isoformat()
    for name in [n for n in names if n]:
        entry: dict[str, Any] = {"at": now}
        if text_sha is not None:
            entry["text_sha"] = text_sha
        ledger[name] = entry
    return ledger or None


def evaluator_freshness_detail(
    payload: Optional[dict[str, Any]],
    current_sha: Optional[str],
    *,
    names: Optional[Iterable[str]] = None,
    chunk_mtime: Optional[float] = None,
) -> dict[str, dict[str, Optional[str]]]:
    """Return ``{evaluator_name: {"state": ..., "basis": ...}}``.

    ``state`` is ``"fresh" | "stale" | "missing"``; ``basis`` names *which*
    source decided it — ``"flag"``, ``"hash"``, ``"mtime"``, or ``None`` for a
    ``missing`` verdict (and for a recorded run whose freshness nothing could
    disprove).

    The basis is not decoration. Only a minority of the evaluation files on
    disk carry an ``eval_runs`` ledger — every project evaluated before it
    existed falls through to the timestamp rule, where a git checkout, a
    byte-identical rewrite or a re-chunk all bump the mtime. ``"mtime"``-stale
    is a *suspicion*; ``"hash"``- and ``"flag"``-stale are facts, and a caller
    telling an operator to re-run N chapters should be able to say which it has.

    Args:
        payload: The chunk's persisted evaluation, or ``None`` if never run.
        current_sha: :func:`current_chunk_sha` for the chunk right now. ``None``
            (unreadable chunk) means freshness cannot be disproved, so recorded
            runs read ``fresh``.
        names: Evaluators the caller wants an answer for. Any name with no
            evidence in ``payload`` comes back ``"missing"``. When omitted,
            only the names the payload has evidence for are reported.
        chunk_mtime: Modification time of ``chunks/<chunk>.json``, used for the
            legacy fallback below.

    Freshness sources, in order:

    1. The top-level ``stale`` flag (written by a judge apply) still wins, so
       apply-fix behaviour is exactly what it was.
    2. ``eval_runs[name].text_sha`` vs ``current_sha``.
    3. **Legacy fallback** for evaluations written before ``eval_runs`` existed:
       an evaluator with no ledger entry but visible evidence it ran
       (``enabled_evals`` / ``judges``) is compared by timestamp — a chunk file
       newer than ``evaluated_at`` / ``judges_at`` means the text moved on.
       Those files self-heal into the ledger on the next rerun.
    """
    requested = list(names) if names is not None else None
    missing: dict[str, Optional[str]] = {"state": "missing", "basis": None}

    if not isinstance(payload, dict):
        return {name: dict(missing) for name in (requested or [])}

    ledger = payload.get("eval_runs")
    ledger = ledger if isinstance(ledger, dict) else {}
    judges = payload.get("judges")
    judges = judges if isinstance(judges, dict) else {}
    ran_coded = payload.get("enabled_evals")
    ran_coded = [n for n in ran_coded if isinstance(n, str)] if isinstance(ran_coded, list) else []

    evidenced = set(ledger) | set(judges) | set(ran_coded)
    targets = requested if requested is not None else sorted(evidenced)

    explicitly_stale = bool(payload.get("stale"))

    def _flag_covers(entry: Optional[dict[str, Any]]) -> bool:
        """Does the chunk-level ``stale`` flag still describe this evaluator?

        The flag is written per *chunk* — "the text moved under the verdicts
        recorded before this edit" — but an evaluator whose ledger entry is
        dated at or after ``stale_since`` has re-run since, and carries its own
        newer evidence. Without this scoping, re-running one judge had to
        either leave every other judge wrongly stale or clear the flag
        outright, which laundered them all fresh.
        """
        return explicitly_stale and _entry_predates(entry, payload.get("stale_since"))

    def _legacy(name: str) -> tuple[str, Optional[str]]:
        """Timestamp comparison for a pre-``eval_runs`` evaluation."""
        if name in judges:
            stamp = payload.get("judges_at") or payload.get("evaluated_at")
        elif name in ran_coded:
            stamp = payload.get("evaluated_at")
        else:
            return "missing", None
        if chunk_mtime is None or not stamp:
            return "fresh", None
        try:
            ran_at = datetime.fromisoformat(str(stamp)).timestamp()
        except ValueError:
            return "fresh", None
        return ("stale", "mtime") if chunk_mtime > ran_at else ("fresh", "mtime")

    out: dict[str, dict[str, Optional[str]]] = {}
    for name in targets:
        entry = ledger.get(name)
        if isinstance(entry, dict) and entry.get("text_sha"):
            if _flag_covers(entry):
                out[name] = {"state": "stale", "basis": "flag"}
            elif current_sha is None:
                out[name] = {"state": "fresh", "basis": None}
            else:
                same = entry["text_sha"] == current_sha
                out[name] = {"state": "fresh" if same else "stale", "basis": "hash"}
            continue
        state, basis = _legacy(name)
        if state != "missing" and _flag_covers(None):
            state, basis = "stale", "flag"
        out[name] = {"state": state, "basis": basis if state != "missing" else None}
    return out


def evaluator_freshness(
    payload: Optional[dict[str, Any]],
    current_sha: Optional[str],
    *,
    names: Optional[Iterable[str]] = None,
    chunk_mtime: Optional[float] = None,
) -> dict[str, str]:
    """Return ``{evaluator_name: "fresh" | "stale" | "missing"}``.

    The state half of :func:`evaluator_freshness_detail` — see there for the
    argument meanings and the three-source precedence ladder. Kept as the
    hot-path shape most callers want (the dashboard's Review rollup asks this
    question once per chunk per page load and never looks at the basis).
    """
    return {
        name: str(entry["state"])
        for name, entry in evaluator_freshness_detail(
            payload, current_sha, names=names, chunk_mtime=chunk_mtime
        ).items()
    }


# ---------------------------------------------------------------------------
# Public API


def save_chunk_evaluation(
    project_dir: Path,
    chunk_id: str,
    results: Iterable[EvalResult],
    aggregated: dict[str, Any],
    normalized_issues: Iterable[NormalizedIssue | dict[str, Any]],
    *,
    enabled_evals: Optional[list[str]] = None,
    llm_judge: Optional[dict[str, Any]] = None,
    judges: Optional[dict[str, Any]] = None,
    stale_mark: Optional[dict[str, str]] = None,
    text_sha: Optional[str] = None,
    stamp_evals: Optional[Iterable[str]] = None,
) -> Path:
    """Persist a full evaluation run for ``chunk_id``.

    Overwrites any previous file — callers use :func:`merge_llm_judge_result`
    and :func:`merge_judge_result` to tack on the LLM judge / tailored-judge
    sections without losing the coded results.

    Args:
        project_dir: ``projects/<id>/`` directory.
        chunk_id: Chunk identifier (already validated by caller).
        results: Iterable of per-evaluator results.
        aggregated: Output from :func:`aggregate_results`.
        normalized_issues: Flattened view-layer issues for the UI.
        enabled_evals: Optional list of evaluator names the run enabled. If
            ``None``, inferred from the ``results`` list in order.
        llm_judge: Optional existing llm_judge section to preserve when the
            caller is replacing the coded evaluation.
        judges: Optional existing tailored-judge section (``{name: result}``)
            to preserve when the caller is replacing the coded evaluation.
        stale_mark: When preserving outdated judge findings after a text edit,
            pass ``{"stale_since": ..., "stale_reason": ...}`` to re-stamp the
            evaluation as stale (see :func:`mark_evaluation_stale`).
        text_sha: Content hash of the ``translated_text`` these results describe.
            Defaults to hashing ``chunks/<chunk_id>.json`` on disk, so callers
            that already hold the chunk can skip a read and callers that don't
            still get a stamped ledger.
        stamp_evals: Which of ``enabled_evals`` actually ran against
            ``text_sha`` just now. Defaults to all of them. A narrowed rerun
            passes the smaller list so evaluators whose *previous* findings are
            being carried forward keep their original — possibly stale — hash.

    Returns:
        Path to the written JSON file.
    """
    results_list = list(results)
    serialized_results = [_serialize_result(r) for r in results_list]

    if enabled_evals is None:
        enabled_evals = [r.eval_name for r in results_list]
    if text_sha is None:
        text_sha = current_chunk_sha(project_dir, chunk_id)

    # Read the file we are about to overwrite so the ledger keeps the entries
    # for evaluators this run did not touch (the tailored judges, above all).
    previous = load_chunk_evaluation(project_dir, chunk_id)

    payload: dict[str, Any] = {
        "chunk_id": chunk_id,
        "evaluated_at": datetime.now().isoformat(),
        "enabled_evals": enabled_evals,
        "aggregated": aggregated,
        "results": serialized_results,
        "normalized_issues": [_serialize_issue(i) for i in normalized_issues],
        "llm_judge": llm_judge,
        "judges": judges,
        # The ledger describes exactly what this file now holds: the evaluators
        # whose results are in it, plus the judges carried over. A wipe of
        # ``judges`` takes their ledger rows with it.
        "eval_runs": _stamp_eval_runs(
            previous,
            enabled_evals if stamp_evals is None else stamp_evals,
            text_sha,
            keep=list(enabled_evals) + (list(judges) if isinstance(judges, dict) else []),
        ),
    }
    # Carrying a block over means carrying over *when it ran*. Dropping these
    # would relabel a judge verdict inherited from an earlier run with this
    # run's timestamp — which, for an evaluation written before ``eval_runs``
    # existed, is exactly what would launder a stale verdict into a fresh one.
    if isinstance(previous, dict):
        if judges and previous.get("judges_at"):
            payload["judges_at"] = previous["judges_at"]
        if llm_judge is not None and previous.get("llm_judge_at"):
            payload["llm_judge_at"] = previous["llm_judge_at"]
    if stale_mark:
        payload["stale"] = True
        payload["stale_since"] = stale_mark.get("stale_since") or datetime.now().isoformat()
        payload["stale_reason"] = stale_mark.get("stale_reason") or (
            "Persisted judge findings may not match the current translation."
        )

    path = _eval_file(project_dir, chunk_id)
    _atomic_write_json(path, payload)
    logger.debug("Saved chunk evaluation: %s", path)
    return path


def load_chunk_evaluation(
    project_dir: Path, chunk_id: str
) -> Optional[dict[str, Any]]:
    """Load the saved evaluation for a chunk, or ``None`` if missing."""
    path = _eval_file(project_dir, chunk_id)
    if not path.exists():
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("Failed to load evaluation %s: %s", path, e)
        return None


def merge_llm_judge_result(
    project_dir: Path,
    chunk_id: str,
    result: dict[str, Any],
) -> Path:
    """Patch the ``llm_judge`` key of a chunk's evaluation JSON.

    Creates a minimal shell file if no coded evaluation exists yet — that way
    the LLM judge button still works in isolation.
    """
    payload = load_chunk_evaluation(project_dir, chunk_id)
    if payload is None:
        payload = {
            "chunk_id": chunk_id,
            "evaluated_at": datetime.now().isoformat(),
            "enabled_evals": [],
            "aggregated": None,
            "results": [],
            "normalized_issues": [],
            "llm_judge": None,
        }
    payload["llm_judge"] = result
    payload["llm_judge_at"] = datetime.now().isoformat()

    path = _eval_file(project_dir, chunk_id)
    _atomic_write_json(path, payload)
    return path


def merge_judge_result(
    project_dir: Path,
    chunk_id: str,
    judge_name: str,
    result: dict[str, Any],
) -> Path:
    """Patch one tailored judge's entry in a chunk's ``judges`` section.

    Stores ``result`` (a serialized :class:`EvalResult`) under
    ``payload["judges"][judge_name]`` without disturbing coded results or the
    quality ``llm_judge`` block. Creates a minimal shell file if no evaluation
    exists yet, so a judge can run before the coded evaluators have.
    """
    payload = load_chunk_evaluation(project_dir, chunk_id)
    if payload is None:
        payload = {
            "chunk_id": chunk_id,
            "evaluated_at": datetime.now().isoformat(),
            "enabled_evals": [],
            "aggregated": None,
            "results": [],
            "normalized_issues": [],
            "llm_judge": None,
            "judges": None,
        }

    judges = payload.get("judges")
    if not isinstance(judges, dict):
        judges = {}
    judges[judge_name] = result
    payload["judges"] = judges
    # ``judges_at`` is the *legacy* per-chunk stamp: it dates judges that have
    # no ledger entry. This judge is getting one below, so bumping the shared
    # stamp would only re-date the others — turning a pre-``eval_runs`` verdict
    # that never saw the current prose green. Same reasoning as the carry-over
    # in `save_chunk_evaluation`; set it only when there is nothing to keep.
    payload.setdefault("judges_at", datetime.now().isoformat())
    # Single persistence seam for both judge backends (API and subagent), so a
    # CLI run and a dashboard run stamp the freshness ledger identically.
    current = current_chunk_sha(project_dir, chunk_id)
    payload["eval_runs"] = _stamp_eval_runs(payload, [judge_name], current)
    # This judge's fresh run outdates the stale marker for *itself* — its new
    # ledger entry postdates ``stale_since``, which is what scopes the flag.
    # Drop the flag only once no other evaluator is still covered by it;
    # clearing it wholesale relabelled their older verdicts as current.
    runs = payload.get("eval_runs")
    runs = runs if isinstance(runs, dict) else {}
    coded = payload.get("enabled_evals")
    coded = [n for n in coded if isinstance(n, str)] if isinstance(coded, list) else []
    others = (set(judges) | set(coded)) - {judge_name}
    if not _flag_still_covers(runs, others, payload.get("stale_since")):
        for key in ("stale", "stale_since", "stale_reason"):
            payload.pop(key, None)

    path = _eval_file(project_dir, chunk_id)
    _atomic_write_json(path, payload)
    return path


def mark_evaluation_stale(
    project_dir: Path, chunk_id: str, reason: str,
) -> Optional[Path]:
    """Flag a chunk's persisted evaluation as stale after its text changed.

    Applying a judge fix rewrites ``translated_text``, so the findings persisted
    in ``evaluations/<chunk>.json`` no longer describe the current translation.
    We stamp ``stale``/``stale_since``/``stale_reason`` rather than delete the
    file so a green (or failing) badge never silently outlives the edit that
    invalidated it. Either writer clears the marker once no evaluator it
    describes still predates ``stale_since`` — re-running the judge
    (:func:`merge_judge_result`) or re-running the coded evaluators
    (:func:`evaluate_and_persist_chunk`); both ask :func:`_flag_still_covers`.

    Returns the written path, or ``None`` if no evaluation exists yet (nothing
    to invalidate).
    """
    payload = load_chunk_evaluation(project_dir, chunk_id)
    if payload is None:
        return None
    now = datetime.now().isoformat()
    payload["stale"] = True
    payload["stale_since"] = now
    payload["stale_reason"] = reason

    path = _eval_file(project_dir, chunk_id)
    _atomic_write_json(path, payload)
    return path


_FROM_FINDING_TEXT_KEYS = ("eval_name", "chunk_id", "issue_key", "category", "suggestion")
_FROM_FINDING_MODES = frozenset({"apply", "edit"})
_FROM_FINDING_MAX_CHARS = 2000


def clean_from_finding(raw) -> Optional[dict]:
    """The finding a reader Save came from, reduced to the fields worth keeping.

    Set when the Save was reached through a finding's Apply or Edit button. It
    rides on the correction row under its own key and deliberately not as
    ``source: "judge:..."``: that prefix means ``run_judges.py apply`` spliced a
    suggestion in unread, and the splice guards in ``src/judges/fixes.py`` are
    calibrated on exactly those rows. This one a person previewed and could
    rewrite, so it must stay tellable apart.

    Returns ``None`` for anything that does not name a finding; a malformed
    value never costs the translator the Save it rode in on.
    """
    if not isinstance(raw, dict):
        return None
    out = {
        key: raw[key][:_FROM_FINDING_MAX_CHARS]
        for key in _FROM_FINDING_TEXT_KEYS
        if isinstance(raw.get(key), str) and raw[key]
    }
    if not out.get("eval_name"):
        return None
    mode = raw.get("mode")
    if isinstance(mode, str) and mode in _FROM_FINDING_MODES:
        out["mode"] = mode
    used = raw.get("suggestion_used")
    if isinstance(used, str) and used in SUGGESTION_USED:
        out["suggestion_used"] = used
    return out


def resolve_issue(
    project_dir: Path, chunk_id: str, eval_name: str, issue_index: int
) -> Optional[dict]:
    """The stored finding at ``(eval_name, issue_index)``, or None."""
    try:
        payload = load_chunk_evaluation(project_dir, chunk_id)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None

    issues = None
    for result in payload.get("results") or []:
        if isinstance(result, dict) and result.get("eval_name") == eval_name:
            issues = result.get("issues") or []
            break
    if issues is None:
        judge = (payload.get("judges") or {}).get(eval_name)
        if isinstance(judge, dict):
            issues = judge.get("issues") or []
    if not issues or issue_index < 0 or issue_index >= len(issues):
        return None

    issue = issues[issue_index]
    return issue if isinstance(issue, dict) else None


def append_feedback(
    project_dir: Path,
    chunk_id: str,
    eval_name: str,
    issue_index: int,
    feedback_type: str,
    message: Optional[str] = None,
    note: Optional[str] = None,
    key: Optional[str] = None,
    via: Optional[str] = None,
    suggestion_used: Optional[str] = None,
    carried_from: Optional[str] = None,
) -> Path:
    """Append a single feedback record to ``_feedback.jsonl``.

    ``key`` is the :func:`issue_key` content hash of the finding being marked.
    Callers should always supply it; ``issue_index`` is still recorded, but only
    as provenance, because it stops being meaningful the moment the evaluator
    re-runs.

    ``via`` and ``suggestion_used`` (:data:`RESOLVED_VIA`,
    :data:`SUGGESTION_USED`) are written only when given, and only on a
    ``resolved`` mark, so every record written before they existed keeps the
    shape it had.

    ``carried_from`` is the old key when this is not a new decision but an
    existing mark moved onto the key its finding took after an edit
    (:func:`_carry_marks_forward`). Written only when given.

    Raises:
        ValueError: If ``feedback_type`` is not one of the allowed labels, or
            ``via``/``suggestion_used`` is unknown or rides on another label.
    """
    if feedback_type not in _ALLOWED_FEEDBACK_TYPES:
        raise ValueError(
            f"Unknown feedback_type {feedback_type!r}; "
            f"expected one of {sorted(_ALLOWED_FEEDBACK_TYPES)}"
        )
    if (via or suggestion_used) and feedback_type != "resolved":
        raise ValueError("via and suggestion_used describe a 'resolved' mark only")
    if via and (not isinstance(via, str) or via not in RESOLVED_VIA):
        raise ValueError(f"Unknown via {via!r}; expected one of {sorted(RESOLVED_VIA)}")
    if suggestion_used and (
        not isinstance(suggestion_used, str) or suggestion_used not in SUGGESTION_USED
    ):
        raise ValueError(
            f"Unknown suggestion_used {suggestion_used!r}; "
            f"expected one of {sorted(SUGGESTION_USED)}"
        )

    record = {
        "ts": datetime.now().isoformat(),
        "chunk_id": chunk_id,
        "eval_name": eval_name,
        "issue_index": issue_index,
        "issue_key": key,
        "feedback_type": feedback_type,
        "message": message,
        "note": note,
    }
    if via:
        record["via"] = via
    if suggestion_used:
        record["suggestion_used"] = suggestion_used
    if carried_from:
        record["carried_from"] = carried_from

    path = _feedback_file(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path


def load_feedback_for_chunk(
    project_dir: Path, chunk_id: str
) -> list[dict[str, Any]]:
    """Return all feedback records for ``chunk_id`` from ``_feedback.jsonl``.

    Records are returned in insertion order. Since feedback is append-only,
    multiple records for the same ``(eval_name, issue_index)`` key may be
    present — callers that want "the latest label" should iterate and keep
    the last match per key.

    Malformed lines and I/O errors are swallowed with a log (feedback is
    best-effort UI state, not authoritative).
    """
    path = _feedback_file(project_dir)
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as e:
                    logger.debug(
                        "Skipping malformed feedback line in %s: %s", path, e
                    )
                    continue
                if record.get("chunk_id") == chunk_id:
                    out.append(record)
    except OSError as e:
        logger.warning("Failed to read feedback file %s: %s", path, e)
    return out


def load_all_feedback_by_chunk(
    project_dir: Path,
) -> dict[str, list[dict[str, Any]]]:
    """Return all feedback records grouped by ``chunk_id``.

    Reads ``_feedback.jsonl`` once — use for chapter-wide review assembly
    instead of calling :func:`load_feedback_for_chunk` per chunk.
    """
    path = _feedback_file(project_dir)
    if not path.exists():
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as e:
                    logger.debug(
                        "Skipping malformed feedback line in %s: %s", path, e
                    )
                    continue
                chunk_id = record.get("chunk_id")
                if not chunk_id:
                    continue
                out.setdefault(chunk_id, []).append(record)
    except OSError as e:
        logger.warning("Failed to read feedback file %s: %s", path, e)
    return out


def mark_applied(
    project_dir: Path,
    marks: Iterable[dict[str, Any]],
    *,
    note: Optional[str] = None,
) -> int:
    """Write an ``applied`` mark for each finding whose fix was spliced in.

    Each entry is ``{chunk_id, eval_name, issue_index, issue}``, ``issue`` being
    the persisted finding dict its :func:`issue_key` is derived from. A finding
    that already carries any mark is skipped — a human ``resolved`` or
    ``false_positive`` is a decision this must never overwrite, and an earlier
    ``applied`` makes the call idempotent. Returns how many marks were written.
    """
    marks = list(marks)
    if not marks:
        return 0
    existing = load_all_feedback_by_chunk(project_dir)
    lookups: dict[str, tuple[dict, dict]] = {}
    written = 0
    for mark in marks:
        chunk_id = mark["chunk_id"]
        eval_name = mark["eval_name"]
        issue = mark["issue"]
        if chunk_id not in lookups:
            lookups[chunk_id] = build_dismissed(existing.get(chunk_id, []))
        by_key, by_index = lookups[chunk_id]
        if is_dismissed(by_key, by_index, eval_name, mark["issue_index"], issue):
            continue
        key = issue_key(eval_name, issue)
        append_feedback(
            project_dir, chunk_id, eval_name, mark["issue_index"], "applied",
            message=issue.get("message"), note=note, key=key,
        )
        # Seen within this call too, so a finding listed twice is marked once.
        by_key[(eval_name, key)] = {"feedback_type": "applied"}
        written += 1
    return written


def append_triage(
    project_dir: Path,
    chunk_id: str,
    eval_name: str,
    issue_index: int,
    verdict: str,
    *,
    key: str,
    confidence: float,
    reason: Optional[str] = None,
    term: Optional[str] = None,
    rule_id: Optional[str] = None,
    model: Optional[str] = None,
    prompt_version: Optional[str] = None,
    run_id: Optional[str] = None,
    carried_from: Optional[str] = None,
    effort: Optional[str] = None,
) -> Path:
    """Append one machine-triage verdict to ``_triage.jsonl``.

    Append-only, like ``_feedback.jsonl`` and for the same reason: it sidesteps
    the read-modify-write race a whole-file rewrite has when two writers overlap.

    ``term`` and ``rule_id`` are recorded beside ``key`` on purpose. Neither
    coded checker sets ``finding_key``, so :func:`issue_key` falls back to
    hashing ``(eval_name, severity, message, location)`` — and for these two
    checkers ``location`` is a character offset. Any edit to the chunk moves that
    offset and changes the key. :func:`evaluate_and_persist_chunk` carries the
    verdict onto the new key when it re-evaluates (writing ``carried_from``);
    the term and rule are what ``scripts/rekey_orphaned_marks.py`` matches on
    for verdicts orphaned before that existed, and the join keys
    ``replay_dictionary_marks.py`` and ``replay_grammar_marks.py`` already trust.

    Raises:
        ValueError: If ``verdict`` is not one of :data:`TRIAGE_VERDICTS`.
    """
    if verdict not in TRIAGE_VERDICTS:
        raise ValueError(
            f"Unknown triage verdict {verdict!r}; "
            f"expected one of {sorted(TRIAGE_VERDICTS)}"
        )

    record = {
        "ts": datetime.now().isoformat(),
        "chunk_id": chunk_id,
        "eval_name": eval_name,
        "issue_index": issue_index,
        "issue_key": key,
        "term": term,
        "rule_id": rule_id,
        "verdict": verdict,
        "confidence": confidence,
        "reason": reason,
        "model": model,
        "prompt_version": prompt_version,
        "run_id": run_id,
    }
    # Recorded because a Claude model id does not name its effort, and the
    # floor this verdict is held to depends on both (triage_floor_for). Left off
    # when unknown, so older-shaped records stay byte-identical.
    if effort:
        record["effort"] = effort
    if carried_from:
        record["carried_from"] = carried_from

    path = _triage_file(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path


def load_all_triage_by_chunk(project_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Return every machine-triage record grouped by ``chunk_id``.

    The :func:`load_all_feedback_by_chunk` of the triage sidecar, read once per
    chapter for the same reason. A book that has never been triaged has no file,
    so every caller sees an empty map and behaves exactly as it did before the
    feature existed.
    """
    path = _triage_file(project_dir)
    if not path.exists():
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError as e:
                    logger.debug("Skipping malformed triage line in %s: %s", path, e)
                    continue
                chunk_id = record.get("chunk_id")
                if not chunk_id:
                    continue
                out.setdefault(chunk_id, []).append(record)
    except OSError as e:
        logger.warning("Failed to read triage file %s: %s", path, e)
    return out


def load_project_summary(project_dir: Path) -> dict[str, dict[str, int]]:
    """Walk ``evaluations/*.json`` and return a per-chunk counts map.

    The shape matches what the chapter-table badge renderer expects:

    ``{chunk_id: {"errors": int, "warnings": int, "info": int, "total": int}}``.

    Missing or malformed files are skipped with a debug log — the summary is
    best-effort. A chunk edited since its evaluators ran still reports its real
    counts: the findings are re-anchored against current prose at read time
    (``/api/project/<id>/review/<chapter>``), and the ones that no longer quote
    live text are binned there rather than suppressed wholesale here.
    """
    out: dict[str, dict[str, int]] = {}
    eval_dir = _eval_results_dir(project_dir)
    if not eval_dir.exists():
        return out

    for path in eval_dir.glob("*.json"):
        if path.name.startswith("_"):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.debug("Skipping unreadable evaluation %s: %s", path, e)
            continue

        chunk_id = data.get("chunk_id") or path.stem

        aggregated = data.get("aggregated") or {}
        severity = aggregated.get("issues_by_severity") or {}
        errors = int(severity.get("error", 0) or 0)
        warnings = int(severity.get("warning", 0) or 0)
        info = int(severity.get("info", 0) or 0)
        total = int(aggregated.get("total_issues", 0) or 0)

        # Fold tailored-judge findings into the same badge counts so a chunk
        # judged but not coded-evaluated still lights up (and vice versa).
        judges = data.get("judges")
        if isinstance(judges, dict):
            for judge_result in judges.values():
                if not isinstance(judge_result, dict):
                    continue
                for issue in judge_result.get("issues") or []:
                    sev = (issue or {}).get("severity")
                    if sev == "error":
                        errors += 1
                    elif sev == "warning":
                        warnings += 1
                    elif sev == "info":
                        info += 1
                    total += 1

        out[chunk_id] = {
            "errors": errors,
            "warnings": warnings,
            "info": info,
            "total": total,
        }

    return out


def chapter_id_from_chunk_id(chunk_id: str) -> str:
    """``'chapter_01_chunk_003'`` -> ``'chapter_01'``.

    A chunk_id with no ``_chunk_`` marker is returned unchanged rather than
    dropped: it will never match a chapter row, but its findings still have to
    reach the project-level total that :func:`load_project_type_counts` sums.
    """
    idx = chunk_id.rfind("_chunk_")
    return chunk_id[:idx] if idx > 0 else chunk_id


def load_chapter_type_counts(
    project_dir: Path, *, statuses: bool = False
) -> dict[str, dict]:
    """Walk ``evaluations/*.json`` and count live findings per chapter, per category.

    Same shape of walk as :func:`load_project_summary`, but bucketed by
    category rather than severity, and gated exactly the way the reader's
    Review Mode gates them (``web_ui/app.py:project_chapter_review``): a chunk
    edited since its evaluators ran is counted like any other, dismissed
    findings (``_feedback.jsonl``) are subtracted, coded findings must be
    target-side with a ``char_start``, and only the :data:`REVIEW_TYPES`
    categories are counted.

    A finding the reader cannot anchor to a sentence — a judge excerpt that
    has drifted from the prose, a ``char_start`` no row covers — is not
    dropped there any more: it is returned in ``unanchored`` and rendered in
    the end-of-chapter overflow bin, and counted.

    The chip can still exceed the bin when a chunk has evaluation results but
    no usable alignment rows (IMAGE-only, or ``_attach_text_in_chunk`` never
    set offsets): this walk counts them; ``project_chapter_review`` never
    visits that chunk. (What this walk still cannot say is *where* each one
    lands, which needs the alignments plus the chunk text — far too expensive
    for a list page.)

    Returns:
        ``{chapter_id: {category: count}}``, each inner dict holding every
        :data:`REVIEW_TYPES` key, zero-filled. Chapters with no live findings
        are absent — callers wanting a row for every chapter should fall back
        to :func:`empty_type_counts`.

        With ``statuses=True``, ``{chapter_id: {"open": {category: count},
        "history": {category: count}, "by_status": {status: count}}}`` instead:
        the same walk, but the marked findings it normally subtracts are
        counted into ``history`` and broken down by :data:`FEEDBACK_STATUSES`
        rather than thrown away. Only the recommendations screen asks for this.
        The default shape is what the chapter list and the Review tab read, and
        there "count" means outstanding work — a meaning worth keeping.

        Findings held down by the ignore list are absent from both shapes. An
        ignore entry is a standing instruction rather than a record of a
        decision made once, and the Review tab already has a screen for
        auditing it.
    """
    by_chapter: dict[str, dict] = {}
    eval_dir = _eval_results_dir(project_dir)
    if not eval_dir.exists():
        return by_chapter

    def _bucket(chapter_id: str) -> dict:
        if statuses:
            return by_chapter.setdefault(chapter_id, {
                "open": empty_type_counts(),
                "history": empty_type_counts(),
                "suppressed": empty_type_counts(),
                "by_status": {},
            })
        return by_chapter.setdefault(chapter_id, empty_type_counts())

    def _count(
        bucket: dict,
        eval_name: str,
        mark: Optional[dict[str, Any]],
        triage: Optional[dict[str, Any]] = None,
    ) -> None:
        """One finding into its bucket, split by who ruled on it and how.

        Three buckets, not two. A human mark and a machine suppression both mean
        "not outstanding", but folding them together would put a model's verdict
        into the same muted count as a decision you made, and telling those apart
        is what the recommendations screen is for.

        ``by_status`` is what gives ``auto_suppressed`` its own filter checkbox:
        :func:`app._recommendation_shell` drops a status with no total from the
        row entirely, so while a suppressed finding landed in ``open`` the page
        offered no way to see -- or to exclude -- what the filter had taken, and
        counted 104 hidden findings as outstanding work.

        A human mark wins over a machine verdict, matching the card in
        ``app._finding_card``: you ruling on a finding settles it, whatever a
        model said first. Only a ``suppress`` at or above the floor counts as
        suppression -- :func:`triage_hides` is the single definition of that
        question, so a ``keep`` or a low-confidence suppress stays ``open``,
        exactly as it stays visible.
        """
        if not statuses:
            bucket[eval_name] += 1
            return
        if mark is None and triage_hides(triage):
            bucket["suppressed"][eval_name] += 1
            bucket["by_status"]["auto_suppressed"] = (
                bucket["by_status"].get("auto_suppressed", 0) + 1
            )
            return
        if mark is None:
            bucket["open"][eval_name] += 1
            return
        bucket["history"][eval_name] += 1
        status = FEEDBACK_STATUSES.get(mark.get("feedback_type"), "open")
        bucket["by_status"][status] = bucket["by_status"].get(status, 0) + 1

    coded_types = frozenset(REVIEW_CODED_TYPES)
    judge_types = frozenset(REVIEW_JUDGE_TYPES)
    feedback_by_chunk = load_all_feedback_by_chunk(project_dir)
    triage_by_chunk = load_all_triage_by_chunk(project_dir)
    ignored = load_project_ignored_terms(project_dir)

    for path in sorted(eval_dir.glob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.debug("Skipping unreadable evaluation %s: %s", path, e)
            continue
        if not isinstance(data, dict):
            continue

        chunk_id = data.get("chunk_id") or path.stem
        fb_by_key, fb_by_index = build_dismissed(feedback_by_chunk.get(chunk_id, []))
        tr_by_key = build_triaged(triage_by_chunk.get(chunk_id, []))
        counts = _bucket(chapter_id_from_chunk_id(chunk_id))

        for ni in data.get("normalized_issues") or []:
            if not isinstance(ni, dict):
                continue
            eval_name = ni.get("eval_name")
            if eval_name not in coded_types:
                continue
            loc = ni.get("location") or {}
            if loc.get("side") != "target" or loc.get("char_start") is None:
                continue
            mark = feedback_mark(
                fb_by_key, fb_by_index, eval_name, ni.get("issue_index"), ni
            )
            if mark is not None and not statuses:
                continue
            if is_ignored(ignored, eval_name, ni):
                continue
            # The same third gate `_build_chapter_review` applies, applied here
            # too or the badge and the list disagree about the same chapter —
            # which is the one thing this cheaper second walk exists to avoid.
            if is_triaged(tr_by_key, eval_name, ni) and not statuses:
                continue
            _count(counts, eval_name, mark, triage_mark(tr_by_key, eval_name, ni))

        judges = data.get("judges")
        if not isinstance(judges, dict):
            continue
        for judge_name, jres in judges.items():
            if judge_name not in judge_types or not isinstance(jres, dict):
                continue
            for issue_index, issue in enumerate(jres.get("issues") or []):
                if not isinstance(issue, dict):
                    continue
                mark = feedback_mark(
                    fb_by_key, fb_by_index, judge_name, issue_index, issue
                )
                if mark is not None and not statuses:
                    continue
                _count(counts, judge_name, mark)

    return by_chapter


class IgnoreHits(NamedTuple):
    """What one ignore entry is holding down, split by who is holding it.

    ``live`` is what the entry alone suppresses -- exactly what comes back if
    the entry is cleared. ``dismissed`` is the findings that name the same term
    but already carry a feedback label, so the dismissal would keep them hidden
    either way and clearing the entry does not restore them.

    The split matters because a dismissal is keyed on the finding's message and
    raw location (:func:`issue_key`), so it stops matching the moment the chunk
    is edited and re-evaluated -- at which point the ignore entry becomes the
    only thing still suppressing those findings. ``live == 0`` therefore does
    not mean "inert"; only ``live == 0 and dismissed == 0`` does.
    """

    live: int = 0
    dismissed: int = 0


def count_ignored_hits(
    project_dir: Path, ignored: Optional[IgnoredTerms]
) -> dict[tuple[str, str, Optional[str]], IgnoreHits]:
    """How many findings each ignore entry covers, split live vs. dismissed.

    Keyed by :meth:`IgnoredTerm.identity`. "Live" means the same thing it means
    to the review badges: a target-anchored coded finding that carries no
    feedback label, in any chunk — one edited since its evaluators ran counts
    like the rest. Only a ``live == 0 and dismissed == 0`` row
    is the signal that the list has outlived the text it was written against;
    a zero beside a non-zero ``dismissed`` means you dismissed those findings by
    hand before the term was ignored, and the dismissal simply got there first.

    Same walk as :func:`load_chapter_type_counts`; one pass over the project's
    evaluations, only paid for when the Review stage asks for it.
    """
    hits: dict[tuple[str, str, Optional[str]], IgnoreHits] = {}
    if not ignored or not ignored.terms:
        return hits

    # Pre-index the entries so each finding costs a dict lookup, not a scan.
    by_identity = {entry.identity(): entry for entry in ignored.terms}
    for identity in by_identity:
        hits[identity] = IgnoreHits()

    eval_dir = _eval_results_dir(project_dir)
    if not eval_dir.exists():
        return hits

    coded_types = frozenset(REVIEW_CODED_TYPES)
    feedback_by_chunk = load_all_feedback_by_chunk(project_dir)

    for path in sorted(eval_dir.glob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.debug("Skipping unreadable evaluation %s: %s", path, e)
            continue
        if not isinstance(data, dict):
            continue

        chunk_id = data.get("chunk_id") or path.stem
        fb_by_key, fb_by_index = build_dismissed(feedback_by_chunk.get(chunk_id, []))

        for ni in data.get("normalized_issues") or []:
            if not isinstance(ni, dict):
                continue
            eval_name = ni.get("eval_name")
            if eval_name not in coded_types:
                continue
            term = issue_term(eval_name, ni)
            if not term:
                continue
            loc = ni.get("location") or {}
            if loc.get("side") != "target" or loc.get("char_start") is None:
                continue
            # Mirror IgnoredTerms.matches: grammar is keyed on the pair and
            # is unsuppressable without a rule id; every other evaluator is
            # keyed on the word alone, so its rule slot is always None.
            rule_id = (ni.get("rule_id") or None) if eval_name == "grammar" else None
            if eval_name == "grammar" and not rule_id:
                continue
            identity = (eval_name, term.strip().casefold(), rule_id)
            current = hits.get(identity)
            if current is None:
                continue
            if is_dismissed(
                fb_by_key, fb_by_index, eval_name, ni.get("issue_index"), ni
            ):
                hits[identity] = current._replace(dismissed=current.dismissed + 1)
            else:
                hits[identity] = current._replace(live=current.live + 1)

    return hits


def load_project_type_counts(project_dir: Path) -> dict[str, int]:
    """Roll :func:`load_chapter_type_counts` up to one count per review category.

    Same walk, same gating, same upper-bound caveat — see that function.

    Returns:
        Every :data:`REVIEW_TYPES` key, zero-filled.
    """
    totals = empty_type_counts()
    for counts in load_chapter_type_counts(project_dir).values():
        for name, n in counts.items():
            totals[name] += n
    return totals


def load_chapter_phase_coverage(project_dir: Path) -> dict[str, dict[str, dict]]:
    """Which evaluation passes have run on each chunk, for the book page's Proceso tab.

    One walk of ``evaluations/*.json``, reading only the run records — no
    findings are gated or counted, so this is cheaper than
    :func:`load_chapter_type_counts` over the same files. A chunk counts as
    coded when ``enabled_evals`` names at least one evaluator — not when
    ``results`` is present, because :func:`merge_judge_result` writes an empty
    ``results`` into the shell it creates for a judge that ran first — and as
    judged by a tailored judge when ``judges[<name>]`` is a result dict.

    Returns:
        ``{chapter_id: {chunk_id: {"coded": bool, "evaluated_at": str | None,
        "judges": {name: executed_at | None}}}}``. Chunks with no evaluation
        file are absent; the caller knows which chunks exist.
    """
    out: dict[str, dict[str, dict]] = {}
    eval_dir = _eval_results_dir(project_dir)
    if not eval_dir.exists():
        return out
    for path in eval_dir.glob("*.json"):
        if path.name.startswith("_"):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(payload, dict):
            continue
        chunk_id = payload.get("chunk_id") or path.stem
        judges = payload.get("judges") if isinstance(payload.get("judges"), dict) else {}
        coded = bool(payload.get("enabled_evals")) and isinstance(payload.get("results"), list)
        out.setdefault(chapter_id_from_chunk_id(chunk_id), {})[chunk_id] = {
            "coded": coded,
            "evaluated_at": payload.get("evaluated_at") if coded else None,
            "judges": {
                name: result.get("executed_at") or payload.get("judges_at")
                for name, result in judges.items()
                if isinstance(result, dict)
            },
        }
    return out


# ---------------------------------------------------------------------------
# High-level evaluation runner


# The finding categories the reader's Review Mode can paint, and the home-page
# card can count. Single source of truth: ``web_ui/app.py`` builds its
# frozensets from these, the Jinja pickers loop over them, and ``reader.js``
# receives them as ``window.REVIEW_TYPES``.
#
# Coded evaluators whose target-side issues carry a highlightable char span.
REVIEW_CODED_TYPES: tuple[str, ...] = ("blacklist", "grammar", "dictionary", "completeness")
# Tailored judges whose issues can be anchored to a sentence by text search.
REVIEW_JUDGE_TYPES: tuple[str, ...] = ("dialogue", "address", "editorial")
REVIEW_TYPES: tuple[str, ...] = REVIEW_CODED_TYPES + REVIEW_JUDGE_TYPES


def empty_type_counts() -> dict[str, int]:
    """A fresh zero-filled count per :data:`REVIEW_TYPES` category.

    Every category is always present so the template and the JS re-sum can
    index a card or a chapter row without guarding for missing keys.
    """
    return {name: 0 for name in REVIEW_TYPES}


# The seven coded evaluators; ``llm_judge`` is deliberately excluded here and
# exposed via its own opt-in endpoint.
CODED_EVAL_NAMES: tuple[str, ...] = (
    "length",
    "paragraph",
    "dictionary",
    "glossary",
    "completeness",
    "blacklist",
    "grammar",
)


# The Review tab's status cells. The deterministic evaluators always run as one
# set, so they get one cell; each tailored judge is run separately and gets its
# own. The quality ``llm_judge`` is deliberately absent — it stays on the
# Translate stage's per-chunk card.
JUDGE_STATUS_GROUPS: dict[str, tuple[str, ...]] = {
    "coded": CODED_EVAL_NAMES,
    "dialogue": ("dialogue",),
    "address": ("address",),
    "editorial": ("editorial",),
}


def chunk_group_states(
    freshness: dict[str, str],
    groups: Optional[dict[str, tuple[str, ...]]] = None,
) -> dict[str, str]:
    """Collapse one chunk's per-evaluator freshness into one state per group.

    ``coded`` reads only the evaluators the ledger actually recorded, never the
    full seven: ``app_config.json`` may narrow the set (see
    :func:`get_enabled_evaluators`), and demanding the full list there would
    pin a correctly-configured project at a permanent ``partial``. No coded
    entry at all is the only thing that means "never run".

    ``groups`` defaults to :data:`JUDGE_STATUS_GROUPS` (what the dashboard's
    Review tab shows). The CLI passes a wider map so a judge registered after
    that constant was written is not invisible.
    """
    out: dict[str, str] = {}
    for group, names in (groups or JUDGE_STATUS_GROUPS).items():
        states = [freshness[n] for n in names if freshness.get(n, "missing") != "missing"]
        if not states:
            out[group] = "missing"
        elif "stale" in states:
            out[group] = "stale"
        else:
            out[group] = "fresh"
    return out


def rollup_group_state(chunk_states: Iterable[str]) -> dict[str, Any]:
    """Roll per-chunk group states up to a chapter (or book) verdict.

    Any stale chunk makes the whole thing ``stale`` — one out-of-date verdict
    is enough to stop trusting the badge. Otherwise a gap is ``partial``, all
    gaps is ``not_run``, and everything current is ``done``.
    """
    counts = {"fresh": 0, "stale": 0, "missing": 0}
    for state in chunk_states:
        counts[state if state in counts else "missing"] += 1
    total = sum(counts.values())
    if total == 0 or counts["missing"] == total:
        state = "not_run"
    elif counts["stale"]:
        state = "stale"
    elif counts["missing"]:
        state = "partial"
    else:
        state = "done"
    return {"state": state, **counts}


def iter_chapter_chunks(project_dir: Path) -> dict[str, list[tuple[str, dict]]]:
    """Read ``chunks/*_chunk_*.json`` once into ``{chapter_id: [(chunk_id, data)]}``.

    Every caller of this has to hash each chunk's ``translated_text`` anyway, so
    it pays for the read regardless — doing it in one pass keeps the walk to a
    single sweep of the directory instead of one stat-and-open per lookup. Each
    payload carries an extra ``_mtime`` key for the legacy freshness fallback.
    """
    from collections import defaultdict

    out: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    chunks_dir = Path(project_dir) / "chunks"
    if not chunks_dir.exists():
        return out
    for path in sorted(chunks_dir.glob("*_chunk_*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            mtime = path.stat().st_mtime
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(data, dict):
            continue
        chunk_id = data.get("id") or path.stem
        chapter_id = data.get("chapter_id") or chapter_id_from_chunk_id(chunk_id)
        data["_mtime"] = mtime
        out[chapter_id].append((chunk_id, data))
    return out


def chapter_chunk_states(
    project_dir: Path,
    chunks: list[tuple[str, dict]],
    *,
    groups: Optional[dict[str, tuple[str, ...]]] = None,
) -> list[dict[str, Any]]:
    """Per translated chunk: its group states, per-evaluator detail, and payload.

    The one place a chapter's evaluations are opened and hashed. Untranslated
    chunks are skipped — there is nothing to have judged — which is why the
    returned list can be shorter than ``chunks``.

    Returns one dict per translated chunk with ``chunk_id``, ``states``
    (``{group: fresh|stale|missing}``), ``detail`` (per-evaluator
    ``{state, basis}`` from :func:`evaluator_freshness_detail`) and
    ``evaluation`` (the persisted payload, or ``None``) so a caller wanting
    provenance does not re-read the file.
    """
    out: list[dict[str, Any]] = []
    for chunk_id, data in chunks:
        if not (data.get("translated_text") or "").strip():
            continue
        payload = load_chunk_evaluation(project_dir, chunk_id)
        detail = evaluator_freshness_detail(
            payload,
            chunk_text_sha(data.get("translated_text") or ""),
            chunk_mtime=data.get("_mtime"),
        )
        freshness = {name: str(entry["state"]) for name, entry in detail.items()}
        out.append({
            "chunk_id": chunk_id,
            "states": chunk_group_states(freshness, groups),
            "detail": detail,
            "evaluation": payload,
        })
    return out


def editorial_unadjudicated(evaluation: Optional[dict]) -> bool:
    """Did the editorial judge propose findings here that pass 2 never settled?

    Pass 1 writes ``metadata.verified: false`` alongside its candidates; the
    adjudication pass rewrites ``issues`` with the survivors and flips it true.
    A chunk pass 1 found clean has nothing to adjudicate and is *not* pending —
    ``no_candidates`` is a clean chunk, not a gap, and reporting it as one would
    make every book look permanently half-finished.

    Read straight off the persisted record: no ``build_targets`` walk and no
    English-window retrieval, so a caller that already has the payload in hand
    (the Review tab does) pays nothing for the answer.
    """
    if not isinstance(evaluation, dict):
        return False
    result = (evaluation.get("judges") or {}).get("editorial")
    if not isinstance(result, dict):
        return False
    metadata = result.get("metadata") or {}
    if metadata.get("verified"):
        return False
    # ``candidates`` is the pre-adjudication set; ``issues`` is the fallback for
    # a result written before that key existed, which is exactly what
    # ``editorial_verify.collect_candidates`` reconstructs from.
    return bool(metadata.get("candidates") or result.get("issues"))


def chapter_judge_status_detail(
    project_dir: Path,
    chunks: list[tuple[str, dict]],
    *,
    groups: Optional[dict[str, tuple[str, ...]]] = None,
) -> tuple[dict[str, dict], list[dict[str, str]], list[dict[str, Any]]]:
    """:func:`chapter_judge_status`, plus the per-chunk records it rolled up.

    The records carry the persisted ``evaluation`` payload, so a caller wanting
    something the group states do not encode — the Review tab wants the count of
    chunks awaiting editorial adjudication — can have it without a second walk
    over ``chunks/`` and ``evaluations/``, which is the expensive half of this
    call.
    """
    records = chapter_chunk_states(project_dir, chunks, groups=groups)
    per_chunk = [rec["states"] for rec in records]
    by_group = {
        group: rollup_group_state(states.get(group, "missing") for states in per_chunk)
        for group in (groups or JUDGE_STATUS_GROUPS)
    }
    return by_group, per_chunk, records


def chapter_judge_status(
    project_dir: Path,
    chunks: list[tuple[str, dict]],
    *,
    groups: Optional[dict[str, tuple[str, ...]]] = None,
) -> tuple[dict[str, dict], list[dict[str, str]]]:
    """Roll a chapter's chunks up to one status per :data:`JUDGE_STATUS_GROUPS`.

    Returns ``(by_group, per_chunk_states)`` — the second value is handed back
    so the book-wide totals can be rolled up from the same per-chunk verdicts
    rather than from an average of chapter verdicts.
    """
    by_group, per_chunk, _ = chapter_judge_status_detail(
        project_dir, chunks, groups=groups
    )
    return by_group, per_chunk


def _load_project_glossary(project_dir: Path) -> Optional[Glossary]:
    """Best-effort glossary load from ``projects/<id>/glossary.json``."""
    glossary_path = Path(project_dir) / "glossary.json"
    if not glossary_path.exists():
        return None
    try:
        return load_glossary(glossary_path)
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("Failed to load glossary from %s: %s", glossary_path, e)
        return None


def load_project_ignored_terms(project_dir: Path) -> Optional[IgnoredTerms]:
    """Best-effort ignore-list load from ``projects/<id>/ignored_terms.json``.

    Public, unlike its glossary/blacklist siblings, because the routes that add
    and remove entries need it too. Returns ``None`` when absent or unreadable
    so a malformed file degrades to "nothing is ignored" rather than blanking
    the review queue.
    """
    path = Path(project_dir) / "ignored_terms.json"
    if not path.exists():
        return None
    try:
        return load_ignored_terms(path)
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("Failed to load ignored terms from %s: %s", path, e)
        return None


def _load_project_blacklist(project_dir: Path) -> Optional[Blacklist]:
    """Best-effort blacklist load.

    Resolution order:
    1. ``blacklist.json`` inside the project directory (per-project override).
    2. ``blacklist_path`` from ``app_config.json`` (system-wide default).
    """
    # 1. Per-project override
    project_bl = Path(project_dir) / "blacklist.json"
    if project_bl.exists():
        try:
            return load_blacklist(project_bl)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Failed to load project blacklist from %s: %s", project_bl, e)
            return None

    # 2. System-wide default from app_config.json
    bl_path = get_blacklist_path()
    if bl_path and bl_path.exists():
        try:
            return load_blacklist(bl_path)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Failed to load blacklist from %s: %s", bl_path, e)
    return None


def run_coded_evaluators(
    chunk: Chunk,
    *,
    glossary: Optional[Glossary] = None,
    blacklist: Optional[Blacklist] = None,
    enabled_evals: Optional[Iterable[str]] = None,
) -> tuple[list[EvalResult], dict[str, Any], list[NormalizedIssue]]:
    """Run the coded evaluators and return ``(results, aggregated, issues)``.

    ``issues`` is the flattened view-layer list ready for UI consumption.
    Failures inside individual evaluators are already swallowed by
    :func:`run_evaluator` and surfaced as ERROR issues in the returned
    :class:`EvalResult` list — the caller never needs to wrap this in its own
    try/except for evaluator crashes, only for programming errors in this
    pipeline.
    """
    if enabled_evals is not None:
        names = list(enabled_evals)
    else:
        system_filter = get_enabled_evaluators()
        if system_filter is not None:
            names = [n for n in system_filter if n in CODED_EVAL_NAMES]
        else:
            names = list(CODED_EVAL_NAMES)
    config = EvaluationConfig(enabled_evals=names)

    results = run_all_evaluators(chunk, config, glossary, blacklist)
    aggregated = aggregate_results(results)

    normalized: list[NormalizedIssue] = []
    for result in results:
        normalized.extend(fan_out_issues(result, chunk))

    return results, aggregated, normalized


def _carry_marks_forward(
    project_dir: Path,
    chunk_id: str,
    previous_issues: Iterable[Any],
    new_issues: Iterable[Any],
    eval_names: Iterable[str],
) -> int:
    """Move standing triage verdicts and feedback marks onto re-keyed findings.

    A re-run after an edit gives every finding below the edit a new
    :func:`issue_key`, because the key hashes a character offset. Without this,
    each mark on such a finding stops matching anything and the finding comes
    back as open work, which is what a single save in the chunk editor did to a
    whole chunk's triage.

    An old finding whose key vanished is paired with a new one whose key
    appeared when they share a :func:`finding_anchor`, and only when that anchor
    names the same number of findings before and after; those are zipped in
    document order. Anything else is left for a re-ask, because a mark carried
    onto the wrong finding is the one failure this must never have. A pair gets
    a copy of each record standing on the old key, under the new key with
    ``carried_from``, unless the new key already has one of its own. Feedback
    carries only for :data:`CARRIED_FEEDBACK_TYPES`.

    Returns how many records were written.
    """
    wanted = set(eval_names)

    def first_occurrences(issues: Iterable[Any]) -> dict[tuple[str, str], dict[str, Any]]:
        # Fanned-out occurrences of one finding share a key; the first is enough.
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for issue in issues:
            if not isinstance(issue, dict) or issue.get("eval_name") not in wanted:
                continue
            name = issue["eval_name"]
            out.setdefault((name, issue_key(name, issue)), issue)
        return out

    old = first_occurrences(previous_issues)
    new = first_occurrences(new_issues)
    gone = [k for k in old if k not in new]
    if not gone:
        return 0

    triaged = build_triaged(load_all_triage_by_chunk(project_dir).get(chunk_id, []))
    fb_by_key, _ = build_dismissed(load_feedback_for_chunk(project_dir, chunk_id))
    carryable_fb = {
        k: r for k, r in fb_by_key.items()
        if r.get("feedback_type") in CARRIED_FEEDBACK_TYPES
    }
    if not any(k in triaged or k in carryable_fb for k in gone):
        return 0

    def offset(issue: dict[str, Any]) -> int:
        loc = issue.get("location")
        start = loc.get("char_start") if isinstance(loc, dict) else None
        return start if isinstance(start, int) else -1

    def by_anchor(found: dict[tuple[str, str], dict[str, Any]]) -> dict[tuple, list]:
        groups: dict[tuple, list] = {}
        for k, issue in found.items():
            groups.setdefault(finding_anchor(k[0], issue), []).append((k, issue))
        for members in groups.values():
            members.sort(key=lambda m: offset(m[1]))
        return groups

    old_groups = by_anchor(old)
    new_groups = by_anchor(new)

    written = 0
    for anchor, old_members in old_groups.items():
        new_members = new_groups.get(anchor, [])
        if len(old_members) != len(new_members):
            continue
        departed = [m for m in old_members if m[0] not in new]
        arrived = [m for m in new_members if m[0] not in old]
        # One edit above the group shifts every member by the same amount. A
        # delete and an add of the same term keep the count but not the shift,
        # and zipping those would hang a mark on an occurrence nobody ruled on.
        shifts = {offset(n[1]) - offset(o[1]) for o, n in zip(departed, arrived)}
        if len(shifts) > 1:
            continue
        for (old_k, _), (new_k, new_issue) in zip(departed, arrived):
            name, new_key = new_k
            record = triaged.get(old_k)
            if record is not None and new_k not in triaged:
                append_triage(
                    project_dir, chunk_id, name, new_issue.get("issue_index"),
                    record.get("verdict"),
                    key=new_key,
                    confidence=record.get("confidence"),
                    reason=record.get("reason"),
                    term=record.get("term"),
                    rule_id=record.get("rule_id"),
                    model=record.get("model"),
                    prompt_version=record.get("prompt_version"),
                    effort=record.get("effort"),
                    run_id=record.get("run_id"),
                    carried_from=old_k[1],
                )
                written += 1
            mark = carryable_fb.get(old_k)
            if mark is not None and new_k not in fb_by_key:
                append_feedback(
                    project_dir, chunk_id, name, new_issue.get("issue_index"),
                    mark.get("feedback_type"),
                    message=new_issue.get("message"),
                    note=mark.get("note"),
                    key=new_key,
                    via=mark.get("via"),
                    suggestion_used=mark.get("suggestion_used"),
                    carried_from=old_k[1],
                )
                written += 1
    return written


def evaluate_and_persist_chunk(
    project_dir: Path,
    chunk: Chunk,
    *,
    glossary: Optional[Glossary] = None,
    blacklist: Optional[Blacklist] = None,
    preserve_llm_judge: bool = True,
    enabled_evals: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Run coded evaluators on ``chunk`` and persist results.

    Args:
        project_dir: ``projects/<id>/`` directory.
        chunk: Chunk with a fresh ``translated_text`` to evaluate.
        glossary: Optional preloaded glossary. Loaded from disk if omitted.
        blacklist: Optional preloaded blacklist. Loaded from disk if omitted
            (project-level then app_config fallback).
        preserve_llm_judge: If ``True``, keep any existing ``llm_judge`` block
            from a previous run so rerunning the coded evaluators doesn't wipe
            out the LLM judge output.
        enabled_evals: Optional subset of :data:`CODED_EVAL_NAMES` to run. The
            Review tab's "rerun deterministic" passes this so a user can redo
            just one evaluator; ``None`` runs the configured set.

    Returns:
        Dict with keys suitable for JSON-ing back to the frontend:
        ``aggregated``, ``issues`` (list of ``NormalizedIssue.to_dict()``),
        and ``enabled_evals``.
    """
    project_dir = Path(project_dir)
    if glossary is None:
        glossary = _load_project_glossary(project_dir)
    if blacklist is None:
        blacklist = _load_project_blacklist(project_dir)

    results, aggregated, normalized = run_coded_evaluators(
        chunk, glossary=glossary, blacklist=blacklist, enabled_evals=enabled_evals,
    )
    actually_ran = [r.eval_name for r in results]

    previous = load_chunk_evaluation(project_dir, chunk.id)

    existing_llm = None
    existing_judges = None
    stale_mark = None
    if preserve_llm_judge and previous is not None:
        existing_llm = previous.get("llm_judge")
        existing_judges = previous.get("judges")
        if previous.get("stale") and existing_judges:
            stale_mark = {
                "stale_since": previous.get("stale_since"),
                "stale_reason": previous.get("stale_reason"),
            }

    # A narrowed rerun ("just re-run grammar") must not delete the other
    # evaluators' findings: save_chunk_evaluation overwrites the file wholesale,
    # so carry the untouched ones forward explicitly. Their ledger entries keep
    # their original hash — carrying a finding forward is not a claim that the
    # evaluator has seen the current text.
    carried_issues: list[dict[str, Any]] = []
    persisted_results: list[EvalResult] = list(results)
    if enabled_evals is not None and previous is not None:
        ran = set(actually_ran)
        carried_names: set[str] = set()
        for raw in previous.get("results") or []:
            if not isinstance(raw, dict) or raw.get("eval_name") in ran:
                continue
            rehydrated = _rehydrate_result(raw)
            if rehydrated is not None:
                persisted_results.append(rehydrated)
                carried_names.add(rehydrated.eval_name)
        carried_issues = [
            i for i in (previous.get("normalized_issues") or [])
            if isinstance(i, dict) and i.get("eval_name") in carried_names
        ]
        if carried_names:
            aggregated = aggregate_results(persisted_results)

    persisted_evals = [r.eval_name for r in persisted_results]

    # Everything in ``actually_ran`` is being stamped against the current text
    # a few lines below, so carrying the marker forward is only honest while
    # some *other* evaluator still predates it. Without this the marker
    # outlived every verdict it described: this path re-stamped it
    # unconditionally, so a coded rerun landing after a re-judge silently
    # resurrected it and no re-run could ever clear the flag.
    if stale_mark:
        prior_runs = (previous or {}).get("eval_runs")
        prior_runs = prior_runs if isinstance(prior_runs, dict) else {}
        lagging = (
            set(existing_judges or {}) | set(persisted_evals)
        ) - set(actually_ran)
        if not _flag_still_covers(prior_runs, lagging, stale_mark.get("stale_since")):
            stale_mark = None

    save_chunk_evaluation(
        project_dir,
        chunk.id,
        persisted_results,
        aggregated,
        list(normalized) + carried_issues,
        enabled_evals=persisted_evals,
        llm_judge=existing_llm,
        judges=existing_judges,
        stale_mark=stale_mark,
        stamp_evals=actually_ran,
        # Hash the text these results were produced from, not whatever is on
        # disk by the time we write: a background run evaluates at T0 and the
        # chunk editor can save at T1, which would stamp the ledger with a hash
        # the findings never saw and leave the badge permanently "fresh".
        text_sha=chunk_text_sha(chunk.translated_text),
    )

    # After the save, so no mark is ever keyed to findings that failed to
    # persist. Best-effort: a sidecar hiccup must not fail the edit that got here.
    if previous is not None:
        try:
            _carry_marks_forward(
                project_dir,
                chunk.id,
                previous.get("normalized_issues") or [],
                [issue.to_dict() for issue in normalized],
                actually_ran,
            )
        except Exception as exc:
            logger.warning("Carrying marks forward failed for %s: %s", chunk.id, exc)

    result: dict = {
        "aggregated": aggregated,
        "issues": [issue.to_dict() for issue in normalized] + carried_issues,
        "enabled_evals": persisted_evals,
    }
    if stale_mark:
        result["stale"] = True
        result["stale_since"] = stale_mark.get("stale_since")
        result["stale_reason"] = stale_mark.get("stale_reason")
    return result


__all__ = [
    "clean_from_finding",
    "resolve_issue",
    "CODED_EVAL_NAMES",
    "JUDGE_STATUS_GROUPS",
    "save_chunk_evaluation",
    "load_chunk_evaluation",
    "merge_llm_judge_result",
    "merge_judge_result",
    "mark_evaluation_stale",
    "append_feedback",
    "mark_applied",
    "HUMAN_FEEDBACK_TYPES",
    "MACHINE_FEEDBACK_TYPES",
    "issue_key",
    "finding_anchor",
    "build_dismissed",
    "is_dismissed",
    "feedback_mark",
    "FEEDBACK_STATUSES",
    "is_ignored",
    "issue_term",
    "count_ignored_hits",
    "IgnoreHits",
    "load_project_ignored_terms",
    "load_feedback_for_chunk",
    "load_project_summary",
    "run_coded_evaluators",
    "evaluate_and_persist_chunk",
    "chunk_text_sha",
    "current_chunk_sha",
    "evaluator_freshness",
    "chunk_group_states",
    "rollup_group_state",
]
