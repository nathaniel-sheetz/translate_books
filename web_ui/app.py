"""
Flask web UI for the book translation pipeline.

Provides the pipeline dashboard and bilingual reader:
- Project list with status cards
- 8-stage pipeline dashboard (Source → Split → Chunk → Style Guide → Glossary → Translate → Review → Export)
- Bilingual sentence-aligned reader with annotations and corrections
"""

import functools
import gzip
import ipaddress
import json
import math
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlencode

from flask import (
    Flask,
    get_template_attribute,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_from_directory,
)

from web_ui.i18n import get_strings

# Import existing utilities
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.annotations import (
    ANNOTATION_TYPES,
    REVIEW_ANNOTATION_TYPES,
    is_effectively_blank,
    load_active,
)
from src import activity
from src import collection as collection_mod
from src.harness import locks
from src.harness import state as hstate
from src.models import (
    Chunk,
    ChunkStatus,
    Glossary,
    IgnoredTerm,
    IgnoredTerms,
    StyleGuide,
)
from src.glossary_bootstrap import glossary_terms_from_proposals, proposals_to_glossary
from src.utils.file_io import (
    filter_glossary_for_chunk,
    format_glossary_for_prompt,
    load_address_map,
    load_chunk,
    load_glossary,
    load_prompt_template,
    load_style_guide,
    save_ignored_terms,
    render_prompt,
    save_chunk,
    save_glossary,
    save_style_guide,
)
from src.utils.source_text import load_chapter_source_text
from src.difficulty_scorer import score_book
from src.utils.text_utils import (
    KWIC_WORDS,
    dialogue_instruction,
    find_folded,
    fold,
    fold_with_map,
    image_placeholder_instruction,
    is_caption_block,
    is_quote_block,
    kwic_window,
)
from src.utils.verse import is_verse_block
from web_ui import jobs
from web_ui.evaluations import (
    CODED_EVAL_NAMES,
    FEEDBACK_STATUSES,
    HUMAN_FEEDBACK_TYPES,
    JUDGE_STATUS_GROUPS,
    REVIEW_CODED_TYPES,
    REVIEW_JUDGE_TYPES,
    REVIEW_TYPES,
    IgnoreHits,
    append_feedback,
    attach_text_in_chunk,
    build_dismissed,
    build_triaged,
    chapter_id_from_chunk_id,
    chapter_judge_status_detail,
    clean_from_finding,
    count_ignored_hits,
    current_chunk_sha,
    editorial_unadjudicated,
    empty_type_counts,
    evaluate_and_persist_chunk,
    evaluator_freshness_detail,
    feedback_mark,
    is_ignored,
    is_triaged,
    issue_key,
    issue_term,
    iter_chapter_chunks,
    load_all_feedback_by_chunk,
    load_all_triage_by_chunk,
    load_chapter_type_counts,
    load_chunk_evaluation,
    load_feedback_for_chunk,
    load_project_ignored_terms,
    load_project_summary,
    merge_llm_judge_result,
    resolve_issue,
    rollup_group_state,
    row_containing_offset,
    run_coded_evaluators,
    triage_hides,
    triage_mark,
)
from web_ui import favorites as favorites_store
from web_ui.book_phases import PHASE_GROUPS, book_phases, book_triage_phase
from web_ui.project_cards import (
    PROJECT_STATUSES,
    build_collection_card,
    build_project_card,
    card_badges,
    find_cover,
)

app = Flask(__name__)
app.secret_key = secrets.token_hex(32)  # For session management


def _strip_json_fences(text: str) -> str:
    """Strip markdown code fences from LLM output before JSON parsing."""
    text = text.strip()
    text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
    text = re.sub(r"\n?```$", "", text)
    return text.strip()

# Project root is one level up from web_ui/
_PROJECT_ROOT = Path(__file__).parent.parent


def _read_version() -> str:
    """Read VERSION once at import so /healthz never touches disk."""
    try:
        return (_PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


_VERSION = _read_version()


# ============================================================================
# Activity stamps (the library's Recent section, src/activity.py)
# ============================================================================

# Endpoint -> (lane, what), for the requests that mean someone is reading or
# working on a book. Everything else is ignored: display settings, previews and
# estimates, the archive toggle, and the rebuilds (combine, align, EPUB).
_ACTIVITY_ENDPOINTS = {
    **dict.fromkeys(("save_annotation", "remove_annotation"), (activity.READING, "annotation")),
    **dict.fromkeys(("mark_reviewed", "unmark_reviewed"), (activity.READING, "read")),
    "set_bookmark": (activity.READING, "bookmark"),
    **dict.fromkeys(
        ("save_correction", "apply_corrections", "dismiss_save_check", "remove_text",
         "sentence_retranslate", "sentence_replace", "save_chunk_edit"),
        (activity.READING, "correction")),
    **dict.fromkeys(
        ("setup_save_style_guide", "setup_save_light_style_guide", "setup_style_guide_fallback",
         "setup_extract_candidates", "setupsave_glossary", "setup_save_style_rule",
         "setup_remove_style_rule", "setup_questions_generate", "setup_style_guide_generate",
         "setup_glossary_generate", "project_config_save", "project_ingest",
         "project_ingest_gutenberg", "project_ingest_epub", "project_split",
         "project_chunk_all", "project_chapter_rechunk"),
        (activity.WORKING, "setup")),
    **dict.fromkeys(
        ("project_chunk_translate", "project_translate_realtime", "project_translate_batch",
         "batch_api_submit", "batch_api_retrieve_job"),
        (activity.WORKING, "translation")),
    **dict.fromkeys(
        ("project_review_run_coded", "project_review_run_judges", "book_review_selection",
         "book_review_approve", "findings_board_choices", "findings_board_approve",
         "project_chunk_evaluation_feedback", "project_ignored_terms_add",
         "project_ignored_terms_remove"),
        (activity.WORKING, "review")),
    **dict.fromkeys(("review_inbox_apply", "review_inbox_reject", "review_inbox_unreject"),
                    (activity.WORKING, "annotations")),
    **dict.fromkeys(("quotations_choices", "quotations_approve", "quotation_footnotes_choices",
                     "quotation_footnotes_approve"), (activity.WORKING, "quotations")),
    **dict.fromkeys(("image_board_feedback", "image_board_scans", "figures_board_save",
                     "project_fetch_missing_images"), (activity.WORKING, "images")),
    **dict.fromkeys(("save_translator_note", "save_about_book", "save_site_metadata"),
                    (activity.WORKING, "publishing")),
}


@app.after_request
def _stamp_activity(response):
    """Note that the user just read or worked on a book. Never fails the request.

    Opening a page is not work, so an endpoint that also answers GET stamps only
    on its writes."""
    entry = _ACTIVITY_ENDPOINTS.get(request.endpoint or "")
    if entry is None or request.method in ("GET", "HEAD") or response.status_code >= 400:
        return response
    try:
        project_id = (request.view_args or {}).get("project_id")
        if project_id is None:
            body = request.get_json(silent=True)
            project_id = body.get("project_id") if isinstance(body, dict) else None
        if project_id and _safe_id(str(project_id)):
            activity.record(_resolve_project_dir(str(project_id)), *entry)
    except Exception:  # noqa: BLE001 - the work is done; only its stamp is lost
        app.logger.warning("activity stamp failed", exc_info=True)
    return response


# ============================================================================
# Flask Routes
# ============================================================================


@app.route("/")
def index():
    """Redirect to the project list."""
    return redirect("/read/")


@app.route("/healthz")
def healthz():
    """Liveness probe for the service task, the watchdog, and post-deploy checks.

    Deliberately cheap — no project scanning, no disk access. A slow response
    here means the process itself is wedged, not that a project is large.
    """
    return jsonify({"ok": True, "version": _VERSION})


# ============================================================================
# Reader Mode Routes
# ============================================================================


def _get_projects_dir() -> Path:
    """Return the projects/ directory relative to project root."""
    return _PROJECT_ROOT / "projects"


# The project walker lives in src.harness.state so the CLI, the automation
# driver and the dashboard all agree on what counts as a book and which folders
# are merely grouping. These aliases keep app.py's (and its tests') call sites
# unchanged; ``_get_projects_dir`` stays the web UI's own root resolution.
_is_project_dir = hstate.is_project_dir


def _iter_project_dirs(root: Optional[Path] = None, _depth: int = 0):
    """Yield project dirs under projects/, descending through grouping subfolders
    but never into a project itself. Order is stable (sorted)."""
    return hstate.iter_project_dirs(
        root if root is not None else _get_projects_dir(), _depth
    )


_NESTED_PROJECT_CACHE: dict[str, Path] = {}


def _resolve_project_dir(project_id: str) -> Path:
    """Map a project id (leaf folder name) to its actual dir, flat or nested.

    Falls back to the flat path when not found so existing existence checks
    (``if not project_dir.exists(): 404``) behave exactly as before."""
    root = _get_projects_dir()
    flat = root / project_id
    if flat.is_dir():               # fast path: flat layout + newly created projects
        return flat
    cached = _NESTED_PROJECT_CACHE.get(project_id)
    if cached is not None and cached.is_dir():
        return cached
    _found = None
    for proj_dir in _iter_project_dirs(root):
        if proj_dir.name == project_id:
            if _found is None:
                _found = proj_dir
                _NESTED_PROJECT_CACHE[project_id] = proj_dir
            else:
                app.logger.warning(
                    "Duplicate project id %r found at %s and %s; using %s",
                    project_id, _found, proj_dir, _found,
                )
                break
    if _found is None:
        # A collection is not a project, but its volume's metadata, cover,
        # translator note and EPUB live in its folder the same way.
        _found = next((d for d in collection_mod.iter_collection_dirs(root)
                       if d.name == project_id), None)
        if _found is not None:
            _NESTED_PROJECT_CACHE[project_id] = _found
    return _found if _found is not None else flat


def _collection_at(project_dir: Path):
    """The collection whose folder this is, or ``None`` for a book (or nothing)."""
    if not collection_mod.is_collection_dir(project_dir):
        return None
    try:
        return collection_mod.load_collection(project_dir)
    except ValueError as exc:
        app.logger.warning("Unreadable collection %s: %s", project_dir, exc)
        return None


def _load_project_config(project_id: str) -> dict:
    """Load per-project config from projects/<id>/project.json."""
    config_path = _resolve_project_dir(project_id) / "project.json"
    if config_path.exists():
        try:
            with open(config_path, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _save_project_config(project_id: str, config: dict) -> None:
    """Save per-project config to projects/<id>/project.json."""
    config_path = _resolve_project_dir(project_id) / "project.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)


# Cross-reference: HTML placeholder text (web_ui/templates/dashboard.html) is
# hardcoded to "Nota del traductor" — keep in sync with the backend
# constant src.epub_builder._DEFAULT_TRANSLATOR_HEADING.
#
# Per-user template lives at prompts/translator_note_default.txt (gitignored).
# A repo-tracked example ships at prompts/translator_note_default.example.txt;
# if the per-user file is missing the example is used as a fallback.
_TRANSLATOR_NOTE_TEMPLATE_PATH = _PROJECT_ROOT / "prompts" / "translator_note_default.txt"
_TRANSLATOR_NOTE_TEMPLATE_EXAMPLE_PATH = _PROJECT_ROOT / "prompts" / "translator_note_default.example.txt"
_TRANSLATOR_NOTE_BODY_MAX_BYTES = 100_000


def _read_translator_note_template() -> str:
    """Return the default note body, preferring the per-user file."""
    for path in (_TRANSLATOR_NOTE_TEMPLATE_PATH, _TRANSLATOR_NOTE_TEMPLATE_EXAMPLE_PATH):
        try:
            return path.read_text(encoding="utf-8")
        except (FileNotFoundError, OSError):
            continue
    return ""


def _load_translator_note(project_id: str) -> dict:
    """
    Load the per-book translator note.

    Returns dict with keys 'heading' and 'body'. Falls back to the
    repo-tracked default template body (and empty heading so the UI
    placeholder shows the default constant) when no per-book file exists.
    On corrupt JSON, the bad file is moved aside as ``.bak.<unix-ts>`` and
    defaults are returned (ENG REVIEW decision 1B).
    """
    return _load_page_sidecar(project_id, "translator_note.json", _read_translator_note_template())


def _save_translator_note(project_id: str, heading: str, body: str) -> None:
    """Persist the translator note to projects/<id>/translator_note.json."""
    _save_page_sidecar(project_id, "translator_note.json", heading, body)


def _load_page_sidecar(project_id: str, filename: str, default_body: str = "") -> dict:
    """``{heading, body}`` from a generated page's sidecar (translator note,
    Sobre este libro), with ``default_body`` when the file is missing or corrupt."""
    import logging
    import time

    log = logging.getLogger(__name__)
    note_path = _resolve_project_dir(project_id) / filename

    def _defaults() -> dict:
        return {"heading": "", "body": default_body}

    if not note_path.exists():
        return _defaults()

    try:
        with open(note_path, encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError:
        try:
            backup = note_path.with_suffix(f".json.bak.{int(time.time())}")
            note_path.rename(backup)
            log.warning(
                "Corrupt %s renamed to %s; returning defaults", filename, backup.name,
            )
        except OSError as exc:
            log.warning("Failed to rename corrupt %s: %s", filename, exc)
        return _defaults()
    except OSError as exc:
        log.warning("Could not read %s: %s", filename, exc)
        return _defaults()

    return {
        "heading": str(data.get("heading", "")),
        "body": str(data.get("body", "")),
    }


def _save_page_sidecar(project_id: str, filename: str, heading: str, body: str) -> None:
    """Persist a generated page's ``{heading, body}`` sidecar in the project folder."""
    note_path = _resolve_project_dir(project_id) / filename
    note_path.parent.mkdir(parents=True, exist_ok=True)
    with open(note_path, "w", encoding="utf-8") as f:
        json.dump(
            {"heading": heading, "body": body},
            f,
            indent=2,
            ensure_ascii=False,
        )


def _project_title(project_id: str) -> str:
    """Return the display title for a project, falling back to the folder name."""
    return _load_project_config(project_id).get("title") or project_id


def _load_chapter_manifest_for_project(project_id: str) -> dict:
    """Return {chapter_id: entry} from project.json's chapter_manifest, or {}."""
    cfg = _load_project_config(project_id)
    raw = cfg.get("chapter_manifest")
    if not isinstance(raw, list):
        return {}
    out = {}
    for entry in raw:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            out[entry["id"]] = entry
    return out


def _chapter_display_label(chapter_id: str, manifest: dict, chapter_prefix: str) -> str:
    """Compute the display label for a chapter ID using a manifest."""
    entry = manifest.get(chapter_id)
    if entry:
        kind = entry.get("kind", "chapter")
        if kind == "chapter":
            num = entry.get("number")
            if num is not None:
                return f"{chapter_prefix} {num}"
        else:
            label = entry.get("label")
            if label:
                return label
    # Fallback to today's behavior: title-case the filename stem
    return chapter_id.replace("_", " ").title().replace("Chapter", chapter_prefix)


def _modernize_refusal(project_dir: Path):
    """A 400 response for a modernize book, else None.

    The UI's API translate paths render translation.txt over the source as
    English; a modernize book goes through the harness (spelling pass,
    over-edit guard, archaism list) instead.
    """
    from src.modernize.mode import is_modernize

    if is_modernize(hstate.load_config(project_dir)):
        return jsonify({"error": "This is a modernize book: run it through the harness "
                                 "(translate-prepare / fanout / translate-commit), not the "
                                 "API translate buttons."}), 400
    return None


def _safe_id(value: str) -> bool:
    """Return True only for IDs that are safe filesystem names.

    Periods are allowed within the name (real project dirs use them, e.g.
    backup folders like "foo.bak-ch1-restore"), but an id made up entirely
    of dots (".", "..", "...", ...) is rejected so it can't be used for
    path traversal or collide with special directory entries.
    """
    if not value or set(value) == {"."}:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9_.\-]+", value))


#: Who confirmed a reader edit or note. A client may only claim "self" or
#: "native"; "panel" is reserved for the ledger audit's own writer. A row with
#: no field predates it and means "self" too.
_CLIENT_VERIFIED_BY = frozenset({"self", "native"})


def _verified_by(data: dict) -> str:
    """The ``verified_by`` stamp for a reader-authored write; unknown → "self"."""
    value = data.get("verified_by")
    return value if isinstance(value, str) and value in _CLIENT_VERIFIED_BY else "self"


def _change_reason(data: dict) -> Optional[str]:
    """The optional ``reason`` a save logs to decisions_history; non-strings dropped."""
    value = data.get("reason")
    if not isinstance(value, str):
        return None
    return value.strip()[:500] or None


def _get_ui_lang() -> str:
    """Read UI language from cookie, default to English."""
    return request.cookies.get("reader_lang", "en")


def _reader_strings() -> dict:
    """Get i18n strings for the current request."""
    return get_strings(_get_ui_lang())


@app.route("/api/set-lang", methods=["POST"])
def set_language():
    """Set the UI language via cookie."""
    lang = (request.json or {}).get("lang", "en")
    if lang not in ("en", "es"):
        lang = "en"
    resp = make_response(jsonify({"lang": lang}))
    resp.set_cookie("reader_lang", lang, max_age=365 * 24 * 3600, samesite="Lax")
    return resp


# Reader bottom-sheet UI version. "v2" (Annotate / Edit / Issues tabs) is now
# the sheet, so it is the default; "classic" is the original, still rendered
# but no longer offered on the home page — reach it with `?ui=classic`, which
# persists the same per-device cookie the language switch uses.
_READER_UI_VERSIONS = ("classic", "v2")
_DEFAULT_READER_UI_VERSION = "v2"


def _get_reader_ui_version() -> str:
    """Read the reader sheet UI version from cookie, default to v2."""
    v = request.cookies.get("reader_ui_version", _DEFAULT_READER_UI_VERSION)
    return v if v in _READER_UI_VERSIONS else _DEFAULT_READER_UI_VERSION


@app.route("/api/set-ui-version", methods=["POST"])
def set_ui_version():
    """Set the reader sheet UI version via cookie."""
    version = (request.json or {}).get("version", _DEFAULT_READER_UI_VERSION)
    if version not in _READER_UI_VERSIONS:
        version = _DEFAULT_READER_UI_VERSION
    resp = make_response(jsonify({"version": version}))
    resp.set_cookie("reader_ui_version", version, max_age=365 * 24 * 3600, samesite="Lax")
    return resp


# Home-page library view: cover posters, or cards with the cover beside the
# text. Per device, like the sheet version above — a phone and a laptop want
# different ones. The page swaps views in place; the cookie only remembers.
_LIBRARY_VIEWS = ("posters", "cards")
_DEFAULT_LIBRARY_VIEW = "posters"
_LIBRARY_VIEW_COOKIE = "reader_library_view"


def _get_library_view() -> str:
    """Read the home-page library view from cookie, default to posters."""
    v = request.cookies.get(_LIBRARY_VIEW_COOKIE, _DEFAULT_LIBRARY_VIEW)
    return v if v in _LIBRARY_VIEWS else _DEFAULT_LIBRARY_VIEW


@app.route("/api/set-library-view", methods=["POST"])
def set_library_view():
    """Persist the home-page library view via cookie."""
    view = (request.json or {}).get("view")
    if view not in _LIBRARY_VIEWS:
        return jsonify({"error": f"view must be one of: {', '.join(_LIBRARY_VIEWS)}"}), 400
    resp = make_response(jsonify({"ok": True, "view": view}))
    resp.set_cookie(_LIBRARY_VIEW_COOKIE, view, max_age=365 * 24 * 3600, samesite="Lax")
    return resp


# Which evaluator/judge categories count as "errors I care about". Global, not
# per project: a category means the same thing in every book, and the home page
# needs the selection before you have picked a book. Mirrors the two cookies
# above. There is no separate on/off switch: review mode is on whenever at
# least one category is ticked.
#
# The cookie records what is *deselected*, not what is selected, so a category
# added to :data:`REVIEW_TYPES` after the cookie was written is on by default.
# The old selection cookie did the opposite, which silently hid every new
# judge from anyone who had ever opened the picker (that is how `editorial`
# was invisible in the reader while its badges showed on the dashboard). Its
# values cannot be migrated — "not in the list" is exactly the ambiguity — so
# the rename resets the picker once and is then future-proof.
_REVIEW_TYPES_COOKIE = "reader_review_types_off"
_LEGACY_REVIEW_TYPES_COOKIE = "reader_review_types"


def _get_review_types() -> list[str]:
    """Read the selected review categories from cookie, default to all of them.

    Order follows :data:`REVIEW_TYPES`, not the cookie, so the UI is stable.
    An absent cookie means "show everything", the same thing the checkboxes
    show on a first visit. One that switches every category off means what it
    says: the ticked types are the whole review setting (counted on the list
    pages, highlighted in the reader), so none ticked is a clean reading.
    """
    raw = request.cookies.get(_REVIEW_TYPES_COOKIE, "")
    off = set(raw.split(","))
    return [t for t in REVIEW_TYPES if t not in off]


@app.route("/api/set-review-types", methods=["POST"])
def set_review_types():
    """Persist the selected review categories via cookie (stored inverted)."""
    raw = (request.json or {}).get("types")
    if not isinstance(raw, list):
        return jsonify({"error": "types must be a list"}), 400
    unknown = [t for t in raw if t not in REVIEW_TYPES]
    if unknown:
        return jsonify({"error": f"Unknown review types: {', '.join(map(str, unknown))}"}), 400
    types = [t for t in REVIEW_TYPES if t in set(raw)]
    off = [t for t in REVIEW_TYPES if t not in set(types)]
    resp = make_response(jsonify({"ok": True, "types": types}))
    resp.set_cookie(
        _REVIEW_TYPES_COOKIE, ",".join(off),
        max_age=365 * 24 * 3600, samesite="Lax",
    )
    # Drop the superseded cookie so a stale selection cannot come back if the
    # inverted one is ever cleared on its own.
    resp.set_cookie(_LEGACY_REVIEW_TYPES_COOKIE, "", max_age=0, samesite="Lax")
    return resp


# Which statuses the reader home page shows. Mirrors the review-types cookie
# above, with one difference: an absent cookie is not "everything". A first
# visit hides archived books, so the default has to be distinguishable from a
# deliberately emptied selection (which, like the category picker, means "no
# filter at all").
_STATUS_FILTER_COOKIE = "reader_status_filter"
_DEFAULT_STATUS_FILTER = tuple(s for s in PROJECT_STATUSES if s != "archived")
# Statuses a cookie written before the harness-stage split can still carry,
# mapped to what replaced them. Without this, a ticked "in_progress" would be
# dropped as unknown and silently hide every book in the two new statuses.
_LEGACY_STATUS_ALIASES = {"in_progress": ("needs_translation", "needs_review")}


def _get_status_filter() -> list[str]:
    """Read the ticked statuses from cookie; default to everything but archived.

    Order follows :data:`PROJECT_STATUSES`, not the cookie, so the UI is stable.
    Returns ``[]`` when the cookie is present but empty — the reader unticked
    every box, which the page renders as "show all".
    """
    raw = request.cookies.get(_STATUS_FILTER_COOKIE)
    if raw is None:
        return list(_DEFAULT_STATUS_FILTER)
    ticked = set()
    for s in raw.split(","):
        ticked.update(_LEGACY_STATUS_ALIASES.get(s, (s,)))
    return [s for s in PROJECT_STATUSES if s in ticked]


@app.route("/api/set-status-filter", methods=["POST"])
def set_status_filter():
    """Persist the ticked project statuses via cookie."""
    raw = (request.json or {}).get("statuses")
    if not isinstance(raw, list):
        return jsonify({"error": "statuses must be a list"}), 400
    unknown = [s for s in raw if s not in PROJECT_STATUSES]
    if unknown:
        return jsonify({"error": f"Unknown statuses: {', '.join(map(str, unknown))}"}), 400
    statuses = [s for s in PROJECT_STATUSES if s in set(raw)]
    resp = make_response(jsonify({"ok": True, "statuses": statuses}))
    resp.set_cookie(
        _STATUS_FILTER_COOKIE, ",".join(statuses),
        max_age=365 * 24 * 3600, samesite="Lax",
    )
    return resp


@app.route("/api/project/<project_id>/archived", methods=["PATCH"])
def update_project_archived(project_id):
    """Archive or unarchive a project — the one status the reader sets by hand.

    Body: ``{"archived": true|false}``. The other four statuses are derived
    from the files by ``project_cards.derive_status``, so the response hands
    back the freshly derived status: after unarchiving, the caller needs to know
    where the card landed to re-apply the status filter.

    Not to be confused with ``GET /api/project/<id>/status``, which is the
    unrelated dashboard scan of the project's files.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.is_dir():
        return jsonify({"error": "Project not found"}), 404
    archived = (request.json or {}).get("archived")
    if not isinstance(archived, bool):
        return jsonify({"error": "archived must be true or false"}), 400
    config = _load_project_config(project_id)
    config["archived"] = archived
    # Drop the pre-derivation hand-set field so the two can never disagree.
    config.pop("status", None)
    _save_project_config(project_id, config)
    coll = _collection_at(project_dir)
    if coll is not None:
        card = build_collection_card(coll.path, [
            build_project_card(mdir, m.slug) for m in coll.members
            if (mdir := _member_dir(m.slug)) is not None
        ])
    else:
        card = build_project_card(project_dir, project_id)
    return jsonify({"ok": True, "archived": archived, "status": card["status"]})


@app.route(
    "/api/project/<project_id>/chapter-manifest/<chapter_id>",
    methods=["PATCH"],
)
def update_chapter_manifest_label(project_id, chapter_id):
    """Override the `label` for a front_matter/back_matter manifest entry.

    Body: ``{"label": "<new label>"}``. Empty string clears the override
    (falls back to existing label/heading behavior in EPUB and reader).
    Numbered chapters (``kind == "chapter"``) are rejected with 400.
    """
    if not _safe_id(project_id) or not _safe_id(chapter_id):
        return jsonify({"error": "Bad request"}), 400

    data = request.get_json(silent=True) or {}
    if "label" not in data:
        return jsonify({"error": "Missing 'label' field"}), 400
    raw = data["label"]
    label = (raw if isinstance(raw, str) else "").strip()
    if len(label) > 500:
        return jsonify({"error": "Label too long (max 500 characters)"}), 400

    config = _load_project_config(project_id)
    manifest = config.get("chapter_manifest")
    if not isinstance(manifest, list):
        return jsonify({"error": "No chapter_manifest for project"}), 404

    entry = next(
        (e for e in manifest
         if isinstance(e, dict) and e.get("id") == chapter_id),
        None,
    )
    if entry is None:
        return jsonify({"error": f"No manifest entry for {chapter_id}"}), 404

    kind = entry.get("kind", "chapter")
    if kind == "chapter":
        return jsonify({
            "error": "Cannot edit label for numbered chapters",
        }), 400

    if label:
        entry["label"] = label
    else:
        entry.pop("label", None)

    _save_project_config(project_id, config)
    return jsonify(entry)


# ============================================================================
# LLM config endpoint
# ============================================================================


@app.route("/api/llm-config")
def api_llm_config():
    """Return the LLM provider/model config for the frontend.

    Strips ``api_key_env_var`` for security and adds an ``available``
    flag per provider indicating whether the API key is set. API providers
    only: the screens fed from here call ``call_llm``, which does not reach a
    headless or local entry (``/api/llm/models`` lists those).
    """
    import os, copy
    from src.api_translator import is_api_provider, load_llm_config, model_supports_thinking

    config = copy.deepcopy(load_llm_config())
    config["providers"] = [p for p in config.get("providers", []) if is_api_provider(p)]
    for provider in config.get("providers", []):
        env_var = provider.pop("api_key_env_var", None)
        provider["available"] = bool(os.getenv(env_var)) if env_var else False
        for m in provider.get("models", []):
            m["supports_thinking"] = model_supports_thinking(m["id"])
    return jsonify(config)


# ============================================================================
# Setup routes — style guide wizard + glossary bootstrap
# ============================================================================


@app.route("/api/setup/<project_id>/prompts/questions", methods=["POST"])
def setup_questions_prompt(project_id):
    """Return the full prompt for LLM question generation (for copy/paste)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)

    from src.style_guide_wizard import (
        build_question_prompt,
        get_active_questions,
        load_source_sample,
    )
    data = request.get_json()
    answers = data.get("answers", {})
    # Convert string indices back to int
    answers = {k: int(v) if isinstance(v, str) and v.isdigit() else v for k, v in answers.items()}

    fixed_questions, conditional_questions, manifest = get_active_questions(project_dir)
    source_text = load_source_sample(project_dir)
    target_lang = data.get("target_lang", "Spanish")
    locale = data.get("locale", "mx")

    all_questions = list(fixed_questions) + list(conditional_questions)
    prompt = build_question_prompt(
        source_text,
        target_lang,
        locale,
        all_questions,
        answers,
        manifest=manifest,
    )
    return jsonify({"prompt": prompt})


@app.route("/api/setup/<project_id>/prompts/style-guide", methods=["POST"])
def setup_style_guide_prompt(project_id):
    """Return the full prompt for style guide generation (for copy/paste)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)

    from src.style_guide_wizard import (
        build_style_guide_prompt,
        get_active_questions,
        load_source_sample,
    )
    data = request.get_json()
    answers = data.get("answers", {})
    answers = {k: int(v) if isinstance(v, str) and v.isdigit() else v for k, v in answers.items()}
    extra_questions = data.get("extra_questions", [])

    fixed_questions, conditional_questions, _manifest = get_active_questions(project_dir)
    all_questions = list(fixed_questions) + list(conditional_questions) + list(extra_questions)
    source_text = load_source_sample(project_dir)
    target_lang = data.get("target_lang", "Spanish")
    locale = data.get("locale", "mx")

    prompt = build_style_guide_prompt(all_questions, answers, source_text, target_lang, locale)
    return jsonify({"prompt": prompt})


@app.route("/api/setup/<project_id>/style-guide", methods=["POST"])
def setup_save_style_guide(project_id):
    """Save style guide content to style.json. Preserves light_content if set."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)

    data = request.get_json()
    content = data.get("content", "")
    if not content.strip():
        return jsonify({"error": "Empty style guide"}), 400

    output_path = project_dir / "style.json"

    existing_light = None
    created_at = None
    if output_path.exists():
        try:
            existing = load_style_guide(output_path)
            existing_light = existing.light_content
            created_at = existing.created_at
        except Exception as exc:
            app.logger.warning("Could not read existing style.json at %s: %s", output_path, exc)

    now = datetime.now()
    guide = StyleGuide(
        content=content,
        light_content=existing_light,
        version="1.0",
        created_at=created_at or now,
        updated_at=now,
    )
    save_style_guide(guide, output_path, writer="web_ui:style-guide",
                     reason=_change_reason(data))
    return jsonify({"ok": True, "path": str(output_path)})


@app.route("/api/setup/<project_id>/style-guide/light", methods=["POST"])
def setup_save_light_style_guide(project_id):
    """Save the optional light style guide used for sentence retranslation.

    Empty body clears it (falls back to the full guide at retranslate time).
    Requires the main style guide to already exist.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    style_path = project_dir / "style.json"
    if not style_path.exists():
        return jsonify({"error": "Save the main style guide first."}), 404

    data = request.get_json() or {}
    light_raw = (data.get("light_content") or "").strip()
    new_light = light_raw if light_raw else None

    try:
        guide = load_style_guide(style_path)
    except Exception as exc:
        app.logger.exception("Could not load style.json at %s", style_path)
        return jsonify({"error": f"Could not read style.json: {exc}"}), 500

    guide.light_content = new_light
    guide.updated_at = datetime.now()
    save_style_guide(guide, style_path, writer="web_ui:light-style-guide",
                     reason=_change_reason(data))
    return jsonify({"ok": True, "light_content": new_light or ""})


@app.route("/api/setup/<project_id>/style-guide/fallback", methods=["POST"])
def setup_style_guide_fallback(project_id):
    """Generate style guide from answers using fallback (no LLM)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400

    from src.style_guide_wizard import get_active_questions, answers_to_style_guide_fallback
    data = request.get_json()
    answers = data.get("answers", {})
    answers = {k: int(v) if isinstance(v, str) and v.isdigit() else v for k, v in answers.items()}
    extra_questions = data.get("extra_questions", [])

    project_dir = _resolve_project_dir(project_id)
    fixed_questions, conditional_questions, _manifest = get_active_questions(project_dir)
    all_questions = list(fixed_questions) + list(conditional_questions) + list(extra_questions)
    content = answers_to_style_guide_fallback(all_questions, answers)
    return jsonify({"content": content})


@app.route("/api/setup/<project_id>/text-features/rescan", methods=["POST"])
def setup_text_features_rescan(project_id):
    """Force a full-text feature rescan for conditional style-guide questions.

    This regenerates (and overwrites) ``text_features.json`` for the project.
    The frontend can call this and then reload to re-render conditional questions.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)

    from src.style_guide_wizard import get_active_questions

    try:
        fixed, conditional, manifest = get_active_questions(project_dir, force=True)
        return jsonify(
            {
                "ok": True,
                "fixed_count": len(fixed),
                "conditional_count": len(conditional),
                "manifest_path": str(project_dir / "text_features.json"),
            }
        )
    except Exception as exc:
        app.logger.exception("Text feature rescan failed for %s", project_id)
        return jsonify({"error": str(exc)}), 500


@app.route("/api/setup/<project_id>/extract-candidates", methods=["POST"])
def setup_extract_candidates(project_id):
    """Run heuristic glossary extraction and return candidates."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)

    payload = request.get_json(silent=True) or {}
    try:
        zipf_offset = float(payload.get("zipf_offset", 0.0))
    except (TypeError, ValueError):
        zipf_offset = 0.0
    zipf_offset = max(-1.0, min(1.0, zipf_offset))

    from scripts.extract_glossary_candidates import extract_candidates
    from src.style_guide_wizard import load_source_sample
    text = load_source_sample(project_dir, max_words=200000)  # High cap — use all available chunks
    if not text:
        return jsonify({"error": "No source text found (add chunks/ or source.txt)"}), 404

    glossary = None
    glossary_path = project_dir / "glossary.json"
    if glossary_path.exists():
        glossary = load_glossary(glossary_path)

    # Defaults (4.0 / 3.0) mirror extract_candidates() signature; update both spots if changed.
    report = extract_candidates(
        text,
        glossary=glossary,
        max_zipf_capitalized=4.0 + zipf_offset,
        max_zipf_mixed=3.0 + zipf_offset,
    )
    candidates = [
        {"term": c.term, "frequency": c.frequency,
         "context_sentence": c.context_sentence}
        for c in report.candidates
    ]
    return jsonify({"candidates": candidates, "total": len(candidates)})


def _build_glossary_prompt_for_request(project_id, project_dir, data):
    """Shared helper: assemble args for ``build_glossary_prompt`` from request payload.

    Honors ``context_mode`` ("full-text" | "word"). In word mode, enriches each
    candidate with first-appearance contexts and sorts by first appearance, so
    the prompt mirrors what ``scripts/extract_glossary_candidates.py`` produces
    when run with ``--bootstrap-context-mode word`` at default settings.
    """
    from src.glossary_bootstrap import build_glossary_prompt
    from src.style_guide_wizard import load_source_sample

    candidates = list(data.get("candidates", []))[:1000]
    target_lang = data.get("target_lang", "Spanish")
    glossary_guidance = data.get("glossary_guidance", "")
    context_mode = data.get("context_mode", "full-text")
    if context_mode not in ("full-text", "word"):
        context_mode = "full-text"

    style_content = ""
    style_path = project_dir / "style.json"
    if style_path.exists():
        try:
            sg = load_style_guide(style_path)
            style_content = sg.content
        except Exception:
            pass

    source_sample = ""
    book_title = ""
    context_unit_label = ""

    if context_mode == "word":
        from src.utils.glossary_context import find_first_word_contexts, precompute_chapter_tokens
        from src.utils.source_text import load_clean_source_text

        words_before = 10
        words_after = 6
        fragments_per_term = 2

        full_text, _, _ = load_clean_source_text(project_dir)
        chapter_texts = [("source", full_text or "")]
        precomputed = precompute_chapter_tokens(chapter_texts)
        for cand in candidates:
            term = cand.get("term") or cand.get("english") or ""
            pos, ctx = find_first_word_contexts(
                term, chapter_texts,
                max_contexts=fragments_per_term,
                words_before=words_before,
                words_after=words_after,
                _precomputed=precomputed,
            )
            cand["first_position"] = pos
            cand["contexts"] = ctx
        candidates.sort(
            key=lambda c: c.get("first_position") if c.get("first_position") is not None
                          else (10**9, 10**9)
        )
        book_title = _project_title(project_id)
        context_unit_label = (
            f"fragments (~{words_before} words before / {words_after} words after)"
        )
    else:
        source_sample = load_source_sample(project_dir)

    return build_glossary_prompt(
        candidates, source_sample, style_content, target_lang, glossary_guidance,
        context_mode=context_mode,
        book_title=book_title,
        context_unit_label=context_unit_label,
    )


@app.route("/api/setup/<project_id>/prompts/glossary", methods=["POST"])
def setup_glossary_prompt(project_id):
    """Return the full prompt for glossary bootstrap (for copy/paste)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)

    data = request.get_json() or {}
    prompt = _build_glossary_prompt_for_request(project_id, project_dir, data)
    return jsonify({"prompt": prompt})


@app.route("/api/setup/<project_id>/glossary", methods=["GET"])
def setup_load_glossary(project_id):
    """Return existing glossary terms in proposal-shaped rows for the edit table."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    glossary_path = _resolve_project_dir(project_id) / "glossary.json"
    if not glossary_path.exists():
        return jsonify({"terms": []})
    g = load_glossary(glossary_path)
    return jsonify({"terms": [
        {
            "english": t.english,
            "spanish": t.spanish,
            "type": t.type.value if hasattr(t.type, "value") else t.type,
            "context": t.context or "",
            "alternatives": t.alternatives or [],
            "note": t.note or "",
            "aliases": t.aliases or [],
        }
        for t in g.terms
    ]})


@app.route("/api/setup/<project_id>/glossary", methods=["POST"])
def setupsave_glossary(project_id):
    """Save glossary terms to glossary.json.

    Modes:
    - "merge" (default): only new terms (by english.lower()) are appended to existing file.
    - "replace": submitted list is treated as the authoritative full glossary.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)

    data = request.get_json() or {}
    terms_data = data.get("terms", [])
    mode = data.get("mode", "merge")

    if mode not in ("merge", "replace"):
        return jsonify({"error": "Invalid mode"}), 400
    if mode == "merge" and not terms_data:
        return jsonify({"error": "No terms provided"}), 400
    if mode == "replace" and not terms_data:
        return jsonify({"error": "Refusing to replace glossary with empty list"}), 400

    terms = glossary_terms_from_proposals(terms_data)
    glossary_path = project_dir / "glossary.json"

    if mode == "replace":
        glossary = proposals_to_glossary(terms)
        save_glossary(glossary, glossary_path, writer="web_ui:glossary replace",
                      reason=_change_reason(data))
        return jsonify({"ok": True, "total": len(terms), "mode": "replace",
                        "unmatched": _unmatched_glossary_keys(project_dir, glossary)})

    # Merge with existing if present
    if glossary_path.exists():
        existing = load_glossary(glossary_path)
        existing_set = {t.english.lower() for t in existing.terms}
        new_terms = [t for t in terms if t.english.lower() not in existing_set]
        existing.terms.extend(new_terms)
        # The loaded timestamp would otherwise be written straight back, leaving
        # the reader's staleness check blind to the most common glossary edit.
        existing.updated_at = datetime.now()
        save_glossary(existing, glossary_path, writer="web_ui:glossary merge",
                      reason=_change_reason(data))
        return jsonify({"ok": True, "total": len(existing.terms), "new": len(new_terms),
                        "unmatched": _unmatched_glossary_keys(project_dir, existing)})
    else:
        glossary = proposals_to_glossary(terms)
        save_glossary(glossary, glossary_path, writer="web_ui:glossary merge",
                      reason=_change_reason(data))
        return jsonify({"ok": True, "total": len(terms), "new": len(terms),
                        "unmatched": _unmatched_glossary_keys(project_dir, glossary)})


@app.route("/api/setup/<project_id>/style-rules", methods=["GET"])
def setup_list_style_rules(project_id):
    """The book's own rules (style_rules.json) and its chapters, for the scoped-notes list."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    from src.harness import flow

    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    return jsonify(flow.style_rule_list(str(project_dir)))


@app.route("/api/setup/<project_id>/style-rules", methods=["POST"])
def setup_save_style_rule(project_id):
    """Add or replace one book rule; a chapter window or triggers send it to the translator."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    from src.harness import flow

    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Bad request"}), 400
    # A field left out of the body keeps the rule's current value; an empty one clears it.
    def field(key):
        return None if key not in data else str(data.get(key) or "")

    triggers = data.get("triggers")
    if isinstance(triggers, str):
        # One per line: a re: trigger may itself contain commas.
        triggers = triggers.splitlines()
    if triggers is not None and not isinstance(triggers, list):
        return jsonify({"error": "triggers must be a list or one trigger per line"}), 400
    try:
        out = flow.style_rule_set(
            str(project_dir),
            rule_id=str(data.get("id") or ""), rule=str(data.get("rule") or ""),
            note=field("note"), since=field("since"), until=field("until"),
            triggers=None if triggers is None else [str(t) for t in triggers],
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(out)


@app.route("/api/setup/<project_id>/style-rules/<rule_id>", methods=["DELETE"])
def setup_remove_style_rule(project_id, rule_id):
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    from src.harness import flow

    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    try:
        return jsonify(flow.style_rule_remove(str(project_dir), rule_id=rule_id))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


def _unmatched_glossary_keys(project_dir: Path, glossary) -> list[str]:
    """Keys no chunk of the source would ship, for the save status line."""
    from src.house import read_source
    from src.utils.file_io import unmatched_glossary_terms

    source = read_source(project_dir)
    return unmatched_glossary_terms(glossary, source) if source else []


# ============================================================================
# Generate via API endpoints (direct LLM calls from the UI)
# ============================================================================


@app.route("/api/setup/<project_id>/questions/generate", methods=["POST"])
def setup_questions_generate(project_id):
    """Generate additional style-guide questions via LLM (direct API call)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)

    from src.style_guide_wizard import build_question_prompt, get_active_questions, load_source_sample
    from src.api_translator import call_llm

    data = request.get_json()
    answers = data.get("answers", {})
    answers = {k: int(v) if isinstance(v, str) and v.isdigit() else v for k, v in answers.items()}
    provider = data.get("provider", "anthropic")
    model = data.get("model")

    fixed_questions, conditional_questions, manifest = get_active_questions(project_dir)
    source_text = load_source_sample(project_dir)
    target_lang = data.get("target_lang", "Spanish")
    locale = data.get("locale", "mx")

    all_questions = list(fixed_questions) + list(conditional_questions)
    prompt = build_question_prompt(
        source_text,
        target_lang,
        locale,
        all_questions,
        answers,
        manifest=manifest,
    )

    try:
        result = call_llm(prompt, provider=provider, model=model, call_type="style_questions", project_slug=project_id)
        # Try to parse as JSON
        questions = json.loads(_strip_json_fences(result))
        return jsonify({"questions": questions})
    except json.JSONDecodeError:
        return jsonify({"raw_text": result, "error": "LLM response was not valid JSON."})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/setup/<project_id>/style-guide/generate", methods=["POST"])
def setup_style_guide_generate(project_id):
    """Generate a style guide via LLM (direct API call)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)

    from src.style_guide_wizard import get_active_questions, build_style_guide_prompt, load_source_sample
    from src.api_translator import call_llm

    data = request.get_json()
    answers = data.get("answers", {})
    answers = {k: int(v) if isinstance(v, str) and v.isdigit() else v for k, v in answers.items()}
    extra_questions = data.get("extra_questions", [])
    provider = data.get("provider", "anthropic")
    model = data.get("model")

    fixed_questions, conditional_questions, _manifest = get_active_questions(project_dir)
    all_questions = list(fixed_questions) + list(conditional_questions) + list(extra_questions)
    source_text = load_source_sample(project_dir)
    target_lang = data.get("target_lang", "Spanish")
    locale = data.get("locale", "mx")

    prompt = build_style_guide_prompt(all_questions, answers, source_text, target_lang, locale)

    try:
        content = call_llm(prompt, provider=provider, model=model, call_type="style_guide_generate", project_slug=project_id)
        return jsonify({"content": content})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/setup/<project_id>/glossary/generate", methods=["POST"])
def setup_glossary_generate(project_id):
    """Generate glossary translations via LLM (direct API call)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)

    from src.api_translator import call_llm

    data = request.get_json() or {}
    provider = data.get("provider", "anthropic")
    model = data.get("model")

    prompt = _build_glossary_prompt_for_request(project_id, project_dir, data)

    try:
        result = call_llm(prompt, provider=provider, model=model, max_tokens=8192, call_type="glossary", project_slug=project_id)
        # Try to parse as JSON
        terms = json.loads(_strip_json_fences(result))
        return jsonify({"terms": terms})
    except json.JSONDecodeError:
        return jsonify({"raw_text": result, "error": "LLM response was not valid JSON. Showing raw text for manual editing."})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/projects/create", methods=["POST"])
def create_project():
    """Create a blank project directory and return its ID."""
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify({"error": "Title is required"}), 400

    slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-') or "project"

    projects_dir = _get_projects_dir()
    existing_ids = {p.name for p in _iter_project_dirs(projects_dir)}
    candidate = slug
    suffix = 2
    while candidate in existing_ids or (projects_dir / candidate).exists():
        candidate = f"{slug}-{suffix}"
        suffix += 1
    project_id = candidate

    project_dir = projects_dir / project_id
    project_dir.mkdir(parents=True, exist_ok=True)
    _save_project_config(project_id, {"title": title})

    return jsonify({"id": project_id, "redirect": f"/project/{project_id}"})


# Home-page order: the statuses with work in them first, in the order you would
# take them up (finish reviewing before translating more), then the rest. Not
# PROJECT_STATUSES' order, which is harness order and drives the filter picker.
_LIBRARY_STATUS_ORDER = ("needs_review", "needs_translation", "pending", "complete", "archived")


def _activity_label(book_activity: dict, now: datetime, t: dict) -> str:
    """What put a book in Recent, e.g. "Reading · today"."""
    at, lane, what = activity.newest(book_activity)
    kinds = t["activity_kinds"]
    kind = kinds["reading"] if lane == activity.READING else kinds.get(what, kinds["other"])
    days = max(0, (now.date() - at.date()).days)
    when = (t["activity_today"] if days == 0 else t["activity_yesterday"] if days == 1
            else t["activity_days_ago"].format(n=days))
    return f"{kind} · {when}"


@app.route("/read/")
def reader_projects():
    """List available projects with status dashboard."""
    t = _reader_strings()
    projects_dir = _get_projects_dir()
    if not projects_dir.exists():
        return render_template("reader.html", mode="no_projects", t=t, lang=_get_ui_lang())

    projects = []
    seen_ids: dict[str, Path] = {}
    for proj_dir in _iter_project_dirs(projects_dir):
        if proj_dir.name in seen_ids:
            app.logger.warning(
                "Duplicate project id %r at %s and %s; skipping the latter",
                proj_dir.name, seen_ids[proj_dir.name], proj_dir,
            )
            continue
        seen_ids[proj_dir.name] = proj_dir
        projects.append(build_project_card(proj_dir, proj_dir.name))

    # A collection is one card; its members leave the top level unless the
    # reader asked to see the works individually.
    show_works = _get_show_works()
    by_id = {card["id"]: card for card in projects}
    collections = _library_collections()
    collection_cards = [
        # With its works listed on their own, a collection ranks on its own activity
        # only; otherwise one action would put the same book in Recent twice.
        build_collection_card(coll.path, [by_id[s] for s in coll.member_slugs if s in by_id],
                              members_count_as_activity=not show_works)
        for coll in collections
    ]
    hidden = set() if show_works else {s for coll in collections for s in coll.member_slugs}

    lang = _get_ui_lang()
    review_types_selected = _get_review_types()
    # The cached card is shared and read-only; what depends on this request (UI
    # language, the category cookie) goes on a per-render copy.
    view = []
    for card in [c for c in projects if c["id"] not in hidden] + collection_cards:
        p = dict(card)
        p["display_title"] = (card["spanish_title"] if lang == "es" else "") or card["title"]
        if card.get("is_collection"):
            p["work_href"] = f"/read/collection/{card['id']}"
        else:
            # The reader when there is something to read, the dashboard otherwise.
            p["work_href"] = (f"/read/{card['id']}" if card["has_alignments"]
                              else f"/project/{card['id']}")
        p["badges"] = card_badges(card, review_types_selected)
        view.append(p)
    # Books that need work first, in the order you would work through them.
    order = {s: i for i, s in enumerate(_LIBRARY_STATUS_ORDER)}
    view.sort(key=lambda p: (order.get(p["status"], len(order)), fold(p["display_title"])))

    # The books in use go first, in a section of their own; the rest keep that order.
    now = datetime.now()
    recent = activity.pick_recent(view, now=now)
    for p in recent:
        p["recent_label"] = _activity_label(p["activity"], now, t)
    in_recent = {id(p) for p in recent}
    view = recent + [p for p in view if id(p) not in in_recent]

    return render_template(
        "reader.html",
        mode="projects",
        projects=view,
        recent_count=len(recent),
        t=t,
        lang=lang,
        reader_ui_version=_get_reader_ui_version(),
        library_view=_get_library_view(),
        review_types=list(REVIEW_TYPES),
        review_types_selected=review_types_selected,
        statuses=list(PROJECT_STATUSES),
        statuses_selected=_get_status_filter(),
        has_collections=bool(collections),
        show_works=show_works,
    )


# ── collections: one volume bound from several books (src/collection.py) ──

# Whether the library lists a collection's members on their own as well. Per
# device, like the library view: the page reloads after the cookie is set.
_SHOW_WORKS_COOKIE = "reader_show_works"


def _get_show_works() -> bool:
    return request.cookies.get(_SHOW_WORKS_COOKIE) == "1"


@app.route("/api/set-show-works", methods=["POST"])
def set_show_works():
    """Persist the library's "show works individually" toggle via cookie."""
    show = bool((request.json or {}).get("show"))
    resp = make_response(jsonify({"ok": True, "show": show}))
    resp.set_cookie(_SHOW_WORKS_COOKIE, "1" if show else "0",
                    max_age=365 * 24 * 3600, samesite="Lax")
    return resp


def _library_collections() -> list:
    """Every readable collection under projects/, in folder order."""
    out = []
    for cdir in collection_mod.iter_collection_dirs(_get_projects_dir()):
        try:
            out.append(collection_mod.load_collection(cdir))
        except ValueError as exc:
            app.logger.warning("Skipping unreadable collection %s: %s", cdir, exc)
    return out


def _find_collection(collection_id: str):
    """The collection with this slug, or ``None``."""
    if not _safe_id(collection_id):
        return None
    return next((c for c in _library_collections() if c.slug == collection_id), None)


def _member_dir(slug: str) -> Optional[Path]:
    """A member's project dir as the web UI resolves it, or ``None`` when it is gone."""
    path = _resolve_project_dir(slug)
    return path if _is_project_dir(path) else None


def _work_title(member, lang: str) -> str:
    """A member's name on the collection page: its ``part_title``, else its title
    in the UI language, else the title the harness resolved (the source's own)."""
    if member.part_title:
        return member.part_title
    config = _load_project_config(member.slug)
    return (((config.get("spanish_title") if lang == "es" else "") or config.get("title"))
            or collection_mod.part_title(member))


def _collection_title(coll, lang: str) -> str:
    config = collection_mod.volume_metadata(coll)
    return ((config.get("spanish_title") if lang == "es" else "")
            or config.get("title") or config.get("spanish_title") or coll.slug)


@app.route("/read/collection/<collection_id>")
def reader_collection(collection_id):
    """A collection's page: the volume's head, then each work as a collapsible
    section that opens onto what the work's own page shows (the phases strip,
    Capítulos | Proceso, the chapter rows). The volume's metadata, cover and
    EPUB build live on its dashboard (``/project/<collection_id>``)."""
    t = _reader_strings()
    lang = _get_ui_lang()
    coll = _find_collection(collection_id)
    if coll is None:
        return render_template("reader.html", mode="not_found", project_id=collection_id,
                               t=t, lang=lang), 404

    review_types_selected = _get_review_types()
    chapter_prefix = t.get("chapter_prefix", "Chapter")
    in_coll = {"collection": coll.slug}
    works = []
    member_cards = []
    for idx, member in enumerate(coll.members, 1):
        mdir = _member_dir(member.slug)
        if mdir is None:
            works.append({"id": member.slug, "missing": True, "display_title": member.slug})
            continue
        card = build_project_card(mdir, member.slug)
        member_cards.append(card)
        manifest = _load_chapter_manifest_for_project(member.slug)
        has_alignments = (mdir / "alignments").exists()
        bookmark_href, bookmark_label = (
            _bookmark_link(mdir, member.slug, manifest, t, extra=in_coll)
            if has_alignments else (None, None))
        works.append({
            "id": member.slug,
            "missing": False,
            # Ids on this page: one set of tabs, strip and rows per work.
            "idp": f"w{idx}-",
            "display_title": _work_title(member, lang),
            "card": card,
            "has_alignments": has_alignments,
            "read_href": f"/read/{member.slug}" if has_alignments else f"/project/{member.slug}",
            "judge_findings": sum(card["flag_counts"].get(k, 0) for k in REVIEW_JUDGE_TYPES),
            "phases": _book_phases_view(book_phases(mdir), manifest, t),
            "bookmark_href": bookmark_href,
            "bookmark_label": bookmark_label,
            "chapters": (_chapter_rows(mdir, manifest, chapter_prefix)
                         if has_alignments else []),
        })
    card = build_collection_card(coll.path, member_cards)
    return render_template(
        "reader.html", mode="collection",
        collection_id=coll.slug, collection_title=_collection_title(coll, lang),
        card=card, works=works, t=t, lang=lang,
        review_types_selected=review_types_selected,
    )


def _collection_reading_context(collection_id: Optional[str], project_id: str, lang: str):
    """For a member opened from its collection: the way back, and the next work.

    ``None`` unless ``collection_id`` names a collection that lists this book.
    ``next_work`` is the first later member with something to read, and its
    first aligned chapter.
    """
    if not collection_id:
        return None
    coll = _find_collection(collection_id)
    if coll is None or project_id not in coll.member_slugs:
        return None
    next_work = None
    for member in coll.members[coll.member_slugs.index(project_id) + 1:]:
        mdir = _member_dir(member.slug)
        chapters = sorted(f.stem for f in (mdir / "alignments").glob("*.json")) if mdir else []
        if chapters:
            next_work = {"id": member.slug, "chapter": chapters[0],
                         "title": _work_title(member, lang)}
            break
    return {"id": coll.slug, "title": _collection_title(coll, lang), "next_work": next_work}


def _empty_annotation_state() -> dict[str, int]:
    """Zero-filled per-chapter annotation state (see :func:`_chapter_annotation_state`)."""
    return {"review": 0, "footnotes_total": 0, "footnotes_filled": 0, "footnotes_empty": 0}


def _chapter_annotation_state(project_dir: Path) -> dict[str, dict[str, int]]:
    """Return ``{chapter_id: {review, footnotes_total, footnotes_filled, footnotes_empty}}``.

    ``src.annotations.load_active`` owns the append-only / tombstone /
    latest-wins rule keyed on ``(chapter_id, es_idx, sub_id)`` — keying on
    ``sub_id`` too is what lets one sentence hold both a footnote and a review
    note — and skips unparseable lines so a half-written record can't 500 a
    list page.

    Shared by the reader's chapter list and the dashboard's Review tab so the
    two views cannot report different numbers for the same book.
    """
    out: dict[str, dict[str, int]] = {}
    for rec in load_active(project_dir):
        # Unknown types coerce to flag — same rule as project_annotation_summary,
        # so chapter badges and the home-card rollup cannot disagree.
        ann_type = rec.get("type", "flag")
        if ann_type not in ANNOTATION_TYPES:
            ann_type = "flag"
        state = out.setdefault(rec.get("chapter_id", ""), _empty_annotation_state())
        if ann_type in REVIEW_ANNOTATION_TYPES:
            state["review"] += 1
        elif ann_type == "footnote":
            state["footnotes_total"] += 1
            # A footnote mark with nothing but its [anchor] is silently dropped
            # from the built EPUB (src/endnotes.py), so callers badge
            # written-vs-total rather than a bare count. is_effectively_blank is
            # the same predicate the home card's book-wide rollup uses.
            if is_effectively_blank(rec.get("content") or ""):
                state["footnotes_empty"] += 1
            else:
                state["footnotes_filled"] += 1
    return out


# The Proceso tab lists the chapters a phase is still owed as chips; past this
# many it says "+N" instead, so a book nobody has judged doesn't print 80 chips.
_OWED_CHIP_CAP = 24


def _short_date(iso: Optional[str], t: dict) -> str:
    """``'2026-10-24'`` -> ``'24 oct'`` / ``'Oct 24'``, or ``''``."""
    try:
        _, month, day = (iso or "").split("-")
        if not 1 <= int(month) <= 12:
            return ""
        return t["short_date"].format(d=int(day), m=t["months_short"][int(month) - 1])
    except (ValueError, IndexError):
        return ""


def _book_phases_view(bp: dict, manifest: dict, t: dict) -> dict:
    """:func:`book_phases` with the labels the strip and the Proceso tab draw."""
    phases = []
    for p in bp["phases"]:
        v = dict(p)
        key, state = p["key"], p["state"]
        v["name"] = t["phase_names"][key]
        v["short"] = t["phase_short"][key]
        v["group"] = PHASE_GROUPS.get(key)
        v["date_label"] = _short_date(p["date"], t)
        v["pct"] = round(100 * p["n"] / p["N"]) if p["N"] else 0
        v["state_label"] = (f'{p["n"]}/{p["N"]}' if state == "partial"
                            else t["phase_states"].get(state, ""))
        if p["per_chapter"] and state != "unknown":
            v["detail"] = t["phase_chapters"].format(n=p["n"], total=p["N"])
        elif p.get("count"):
            v["detail"] = t["phase_images_count"].format(n=p["count"])
        else:
            v["detail"] = ""
        owed = p["owed"]
        # The chip is a chapter's number ("37"), or its label when it has none.
        v["owed_labels"] = [
            _chapter_display_label(ch, manifest, "").strip() for ch in owed[:_OWED_CHIP_CAP]
        ]
        v["owed_more"] = max(0, len(owed) - _OWED_CHIP_CAP)
        phases.append(v)
    return {**bp, "phases": phases,
            "missing_short": [t["phase_short"][k] for k in bp["missing"]]}


def _flag_chip(type_totals: dict[str, int], selected: list[str], t: dict) -> dict:
    """What the flag chip beside "N/M read" says, for this book and this selection.

    ``state`` is ``count`` (``⚑ N flags``), ``zero`` (the book has flags, but
    only in hidden types — grey, never green), ``clean`` (no flags in any type)
    or ``hidden`` (no type ticked). ``filtered`` adds the eye-off icon to a
    count: some types are hidden, so the number is not the whole book.
    reader_chapters.js recomputes all of this when the picker changes.
    """
    # Picker order (judges first), so the tooltip reads like the list it names.
    off = [k for k in REVIEW_JUDGE_TYPES + REVIEW_CODED_TYPES if k not in selected]
    count = sum(type_totals.get(k, 0) for k in selected)
    if not selected:
        state = "hidden"
    elif not any(type_totals.values()):
        state = "clean"
    elif count == 0:
        state = "zero"
    else:
        state = "count"
    title = (t["flags_hidden_types"].format(types=", ".join(t["review_types"][k] for k in off))
             if off else t["flags_all_types"])
    return {"state": state, "count": count, "filtered": bool(off and selected), "title": title}


@app.route("/api/book-phases/<project_id>/triage")
def book_phases_triage(project_id):
    """The book page's strip and Proceso panel with triage computed.

    Triage coverage anchors every dictionary/grammar finding to its sentence,
    which takes seconds on a long book, so the page renders without it and
    asks for it here when the Proceso tab is first opened. The result is cached
    against the same files, so the next page load draws it straight away.
    ``?idp=`` is the strip's id prefix on a collection's page.
    """
    idp = request.args.get("idp", "")
    if not _safe_id(project_id) or (idp and not _safe_id(idp)):
        return jsonify({"error": "Invalid ID"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not (project_dir / "alignments").exists():
        return jsonify({"error": "Not found"}), 404
    t = _reader_strings()
    view = _book_phases_view(
        book_triage_phase(project_dir), _load_chapter_manifest_for_project(project_id), t)
    return jsonify({
        "strip": str(get_template_attribute("_book_phases.html", "phase_strip")(view, t, idp)),
        "panel": str(get_template_attribute("_book_phases.html", "phase_panel")(view, t)),
        "missing": len(view["missing"]),
    })


def _chapter_rows(
    project_dir: Path,
    manifest: dict,
    chapter_prefix: str,
    *,
    annotations: Optional[dict] = None,
    flag_counts_by_chapter: Optional[dict] = None,
) -> list[dict]:
    """One row per aligned chapter, with the badges the chapter list draws.

    Shared by a book's chapter list and a collection's page, which lists every
    member's chapters with the same badges.
    """
    align_dir = project_dir / "alignments"
    if annotations is None:
        annotations = _chapter_annotation_state(project_dir)
    if flag_counts_by_chapter is None:
        flag_counts_by_chapter = load_chapter_type_counts(project_dir)
    reviewed = _load_reviewed(project_dir)

    chapters = []
    for f in sorted(align_dir.glob("*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                data = json.load(fh)
            ch_id = f.stem
            # Source runs with no translation at all (src/sentence_aligner.py).
            # Distinct from low confidence: those sentences ARE translated, just
            # matched weakly. A gap means the prose is missing outright.
            coverage = data.get("coverage") or {}
            # The three review-type annotations (word choice, inconsistency, and
            # "Other"/flag) are folded into one "to review" count by
            # _chapter_annotation_state; footnotes stay separate because they
            # feed endnotes.
            ann = annotations.get(ch_id) or _empty_annotation_state()
            review_count = ann["review"]
            footnote_count = ann["footnotes_total"]
            empty_footnotes = ann["footnotes_empty"]

            entry = manifest.get(ch_id) or {}
            chapters.append({
                "id": ch_id,
                "display_label": _chapter_display_label(ch_id, manifest, chapter_prefix),
                "kind": entry.get("kind", "chapter"),
                "gap_count": coverage.get("gap_count", 0),
                "gap_chars": coverage.get("en_orphan_chars", 0),
                "review_count": review_count,
                "footnote_count": footnote_count,
                "filled_footnotes": footnote_count - empty_footnotes,
                "empty_footnotes": empty_footnotes,
                "flag_counts": flag_counts_by_chapter.get(ch_id) or empty_type_counts(),
                "reviewed": ch_id in reviewed,
            })
        except (json.JSONDecodeError, OSError):
            continue
    return chapters


def _bookmark_link(project_dir: Path, project_id: str, manifest: dict, t: dict,
                   extra: Optional[dict] = None) -> tuple[Optional[str], Optional[str]]:
    """The "resume reading" link and its label, or ``(None, None)``.

    The reader's own deep link, the one search results use. `near=1` asks it
    to fall back on the sentence number when the text is found nowhere.
    ``extra`` adds query parameters (a collection's page adds ``collection``).
    """
    bookmark = _load_bookmark(project_dir)
    if not bookmark:
        return None, None
    href = f"/read/{project_id}/{bookmark['chapter_id']}?" + urlencode({
        "anchor": bookmark["anchor"],
        "esi": bookmark["es_idx"],
        "hl": 1,
        "near": 1,
        **(extra or {}),
    })
    label = _chapter_display_label(bookmark["chapter_id"], manifest, t["chapter_prefix_short"])
    return href, label


@app.route("/read/<project_id>")
def reader_chapters(project_id):
    """List chapters with alignments for a project, under the book's header."""
    if not _safe_id(project_id):
        return "Bad request", 400
    align_dir = _resolve_project_dir(project_id) / "alignments"
    t = _reader_strings()
    if not align_dir.exists():
        return render_template("reader.html", mode="not_found", project_id=project_id, t=t, lang=_get_ui_lang()), 404

    project_dir = _resolve_project_dir(project_id)
    all_annotations = _chapter_annotation_state(project_dir)

    # Evaluator/judge findings in the review categories, bucketed by
    # chapter. One extra walk of evaluations/*.json — cheap next to the
    # alignments this route already opens in full.
    flag_counts_by_chapter = load_chapter_type_counts(project_dir)

    # Check for pending corrections (file must exist AND contain at least one
    # non-blank line — a stale file with only whitespace shouldn't trigger the banner).
    _corr_path = project_dir / "corrections.jsonl"
    has_corrections = False
    if _corr_path.exists() and _corr_path.stat().st_size > 1:
        try:
            with open(_corr_path, encoding="utf-8") as _cf:
                has_corrections = any(line.strip() for line in _cf)
        except OSError:
            has_corrections = False
        # Auto-clean stale empty/whitespace-only file so it doesn't keep nagging.
        if not has_corrections:
            try:
                _corr_path.unlink()
            except OSError:
                pass

    manifest = _load_chapter_manifest_for_project(project_id)
    chapters = _chapter_rows(
        project_dir, manifest, t.get("chapter_prefix", "Chapter"),
        annotations=all_annotations, flag_counts_by_chapter=flag_counts_by_chapter,
    )

    bookmark_href, bookmark_label = _bookmark_link(project_dir, project_id, manifest, t)

    # The header: the library tile's cover and status (the card is cached), the
    # pipeline phases, and the flag chip over the whole book.
    card = build_project_card(project_dir, project_id)
    review_types_selected = _get_review_types()
    type_totals = empty_type_counts()
    for counts in flag_counts_by_chapter.values():
        for name, n in counts.items():
            type_totals[name] += n

    # Coming back from a chapter: the reader's back link names it, and the list
    # scrolls to that row and marks it.
    from_chapter = request.args.get("from")
    if from_chapter not in {ch["id"] for ch in chapters}:
        from_chapter = None

    return render_template(
        "reader.html", mode="chapters",
        project_id=project_id, project_title=_project_title(project_id),
        project_spanish_title=_load_project_config(project_id).get("spanish_title", ""),
        chapters=chapters, bookmark_href=bookmark_href, bookmark_label=bookmark_label,
        has_corrections=has_corrections, t=t, lang=_get_ui_lang(),
        card=card,
        read_count=sum(1 for ch in chapters if ch["reviewed"]),
        book_phases=_book_phases_view(book_phases(project_dir), manifest, t),
        flag_chip=_flag_chip(type_totals, review_types_selected, t),
        type_totals=type_totals,
        from_chapter=from_chapter,
        # Judges first, then the coded checkers: the picker's order.
        picker_types=list(REVIEW_JUDGE_TYPES) + list(REVIEW_CODED_TYPES),
        picker_sep_at=len(REVIEW_JUDGE_TYPES),
        review_types=list(REVIEW_TYPES),
        review_types_selected=review_types_selected,
    )


def _board_return_to(project_id: str, value: str) -> str:
    """``value`` when it is this book's quotation board (the only page the reader
    and the chunk editor send the user back to), else ``""``."""
    board = f"/quotations/{project_id}"
    if (value.startswith(board) and value[len(board):len(board) + 1] in ("", "#", "?")
            and "//" not in value and "\\" not in value and "\n" not in value):
        return value
    return ""


@app.route("/read/<project_id>/<chapter>")
def reader_view(project_id, chapter):
    """Render the reader view for a chapter."""
    t = _reader_strings()
    if not _safe_id(project_id) or not _safe_id(chapter):
        return "Bad request", 400
    align_dir = _resolve_project_dir(project_id) / "alignments"
    align_path = align_dir / f"{chapter}.json"
    if not align_path.exists():
        return render_template(
            "reader.html", mode="not_found",
            project_id=project_id, chapter=chapter, t=t, lang=_get_ui_lang(),
        ), 404

    # Build prev/next chapter links
    all_chapters = sorted(f.stem for f in align_dir.glob("*.json"))
    idx = all_chapters.index(chapter) if chapter in all_chapters else -1
    prev_chapter = all_chapters[idx - 1] if idx > 0 else None
    next_chapter = all_chapters[idx + 1] if idx < len(all_chapters) - 1 else None

    # Resolve display label using the chapter manifest (if any).
    manifest = _load_chapter_manifest_for_project(project_id)
    chapter_prefix = t.get("chapter_prefix", "Chapter")
    display_label = _chapter_display_label(chapter, manifest, chapter_prefix)

    project_dir = _resolve_project_dir(project_id)
    has_pending_corrections = _chapter_has_pending_corrections(project_dir, chapter)

    # Sheet UI version: a `?ui=` query param overrides (and persists) the cookie
    # so a "?ui=classic" link drops back to the original sheet; otherwise the
    # cookie preference wins, defaulting to v2.
    ui_override = request.args.get("ui")
    if ui_override in _READER_UI_VERSIONS:
        ui_version = ui_override
    else:
        ui_override = None
        ui_version = _get_reader_ui_version()

    # `?review=blacklist,grammar` — the Review tab's finding chips link here.
    # It forces Review Mode on with only those categories lit **for this page
    # load only**: the global category cookie is not written, and the category picker still renders
    # the reader's own saved selection, so following a deep link cannot quietly
    # reset anything. Unknown names are dropped; a param naming nothing
    # recognizable is ignored entirely.
    review_forced = [
        c for c in REVIEW_TYPES
        if c in {p.strip() for p in (request.args.get("review") or "").split(",")}
    ]

    # Opened from a collection's page (`?collection=<id>`): the way back leads
    # there, links keep the context, and the last chapter leads to the next work.
    collection = _collection_reading_context(
        request.args.get("collection"), project_id, _get_ui_lang())

    resp = make_response(render_template(
        "reader.html", mode="read",
        project_id=project_id, project_title=_project_title(project_id),
        chapter=chapter, t=t, lang=_get_ui_lang(),
        prev_chapter=prev_chapter, next_chapter=next_chapter,
        collection=collection,
        display_label=display_label,
        has_pending_corrections=has_pending_corrections,
        reader_ui_version=ui_version,
        review_types=list(REVIEW_TYPES),
        review_types_selected=_get_review_types(),
        review_forced_types=review_forced,
        # Opened from the quotation board: the top bar's arrow goes back there.
        return_to=_board_return_to(project_id, request.args.get("return_to", "")),
    ))
    if ui_override is not None:
        resp.set_cookie(
            "reader_ui_version", ui_version,
            max_age=365 * 24 * 3600, samesite="Lax",
        )
    return resp


@app.route("/api/alignment/<project_id>/<chapter>")
def get_alignment(project_id, chapter):
    """Return alignment JSON for a chapter, enriched with paragraph breaks."""
    if not _safe_id(project_id) or not _safe_id(chapter):
        return jsonify({"error": "Invalid ID"}), 400
    project_dir = _resolve_project_dir(project_id)
    align_path = project_dir / "alignments" / f"{chapter}.json"
    if not align_path.exists():
        return jsonify({"error": f"Alignment not found: {project_id}/{chapter}"}), 404

    try:
        with open(align_path, encoding="utf-8") as f:
            data = json.load(f)

        # Attach per-row `text_in_chunk` so the reader's retranslate panel can
        # populate the "current translation" textarea with the literal chunk
        # substring (the aligner's `es` field is normalized and not byte-identical
        # to chunk.translated_text).
        chunks_dir = project_dir / "chunks"
        if chunks_dir.exists():
            _attach_text_in_chunk(data, chunks_dir)

        # Enrich with paragraph break info from the combined chapter text.
        # chapters/<chapter>.txt is the canonical output of Combine (see
        # project_combine / project_align); align refreshes it before writing
        # alignment JSON, so it should always be in sync here.
        chapter_text_path = project_dir / "chapters" / f"{chapter}.txt"
        if chapter_text_path.exists():
            _enrich_alignment(data, chapter_text_path, project_id)

        return jsonify(data)
    except (json.JSONDecodeError, OSError) as e:
        return jsonify({"error": str(e)}), 500


# ---------------------------------------------------------------------------
# Reference documents in the reader
#
# The style guide, the glossary and the forms-of-address map are the three
# per-book documents a translation is written and judged against, and none of
# them used to reach the reader: you could read a finding without being able to
# read the rule it came from. These serve all three to the bottom sheet,
# leading with the part that bears on the tapped sentence.
#
# Two freshness questions live in this app and they are NOT the same one.
# ``evaluator_freshness`` asks whether a chunk's TEXT changed since an evaluator
# ran. This asks whether the DOCUMENT changed since the judge ran -- the case
# where a finding on screen quotes a rule that has since been rewritten. Hence
# the comparison below rather than a call into that helper.
# ---------------------------------------------------------------------------

_REFERENCE_KINDS = ("style-guide", "glossary", "address-map")

#: Which evaluator reads each document, so "changed after it last ran" can name a
#: run to compare against. Names come from :data:`REVIEW_TYPES`. ``dictionary`` is
#: a coded evaluator (:data:`REVIEW_CODED_TYPES`), not an LLM judge like the other
#: two; the user-facing ``ref_stale`` string still calls all three "judge".
_REFERENCE_JUDGE = {
    "style-guide": "editorial",
    "glossary": "dictionary",
    "address-map": "address",
}


def _earliest_judge_run(project_dir: Path, chapter: str, judge: str) -> Optional[str]:
    """Earliest ISO time ``judge`` ran on any chunk of ``chapter``, or ``None``.

    Reads ``evaluations/`` directly: those files are named by chunk id and chunk
    ids carry the chapter id as a prefix, so this never opens a chunk. Prefers
    the per-evaluator ``eval_runs`` ledger and falls back to the scalar
    ``judges_at`` for projects evaluated before that ledger existed.

    Earliest, not latest: a chapter's chunks are judged in separate runs, and a
    document edited after the *first* of them already invalidates the findings
    shown on that chunk's sentences. Taking the latest run would stay silent for
    the whole chapter until the document outran even the most recently judged
    chunk -- which is exactly the case this warning exists to catch.
    """
    eval_dir = project_dir / "evaluations"
    if not eval_dir.exists():
        return None
    earliest: Optional[str] = None
    for path in eval_dir.glob(f"{chapter}_chunk_*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(payload, dict):
            continue
        entry = (payload.get("eval_runs") or {}).get(judge)
        ran_at = entry.get("at") if isinstance(entry, dict) else None
        if not ran_at and judge in (payload.get("judges") or {}):
            ran_at = payload.get("judges_at")
        if ran_at and (earliest is None or str(ran_at) < earliest):
            earliest = str(ran_at)
    return earliest


def _reference_staleness(
    project_dir: Path, chapter: str, kind: str, updated_at: Optional[str]
) -> Optional[dict]:
    """Whether the document outran the judge that reads it.

    ``None`` whenever the question cannot be answered -- no chapter in hand, no
    edit time on the document, or no recorded run for that judge on this
    chapter. Never having run a judge is not evidence that the document is
    stale, and saying so would put a warning on every unjudged chapter.
    """
    if not chapter or not updated_at:
        return None
    judge = _REFERENCE_JUDGE[kind]
    ran_at = _earliest_judge_run(project_dir, chapter, judge)
    if not ran_at:
        return None
    return {"judge": judge, "ran_at": ran_at, "stale": str(updated_at) > ran_at}


def _alignment_row_text(project_dir: Path, chapter: str, es_idx: int) -> tuple[str, str]:
    """Return ``(english, spanish)`` for one aligned sentence.

    Read here rather than taken from the client: the English decides which
    glossary terms come back, so letting the caller supply it would let any
    caller widen its own result.
    """
    align_path = project_dir / "alignments" / f"{chapter}.json"
    if not align_path.exists():
        return "", ""
    try:
        data = json.loads(align_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return "", ""
    for row in data.get("alignments", []):
        if row.get("es_idx") == es_idx:
            return str(row.get("en") or ""), str(row.get("es") or "")
    return "", ""


def _glossary_term_row(term) -> dict:
    """One glossary term, flattened for the sheet."""
    term_type = getattr(term.type, "value", term.type)
    return {
        "english": term.english,
        "spanish": term.spanish,
        "type": str(term_type or ""),
        "context": term.context or "",
        "alternatives": list(term.alternatives or []),
        "note": term.note or "",
        "aliases": list(term.aliases or []),
    }


def _address_pair_row(pair) -> dict:
    """One address pair, in the shape ``address_map_commit`` already returns."""
    return {
        "a": pair.a,
        "b": pair.b,
        "relationship": pair.relationship,
        "directions": {
            key: [rule.model_dump(exclude_none=True) for rule in rules]
            for key, rules in pair.directions.items()
        },
    }


def _reference_style_guide(project_dir: Path) -> dict:
    """The style guide, with the light guide as its summary view.

    The light guide is already the <=2-sentence condensation used for
    retranslation, so it *is* the "relevant" view -- there is nothing
    sentence-specific to narrow a prose guide to. Books set up through the
    dashboard never get one (deliberate, see ``style_guide_wizard``), and those
    simply open on the full guide with no toggle.
    """
    path = project_dir / "style.json"       # style.json, not style_guide.json
    if not path.exists():
        return {"exists": False}
    try:
        guide = load_style_guide(path)
    except Exception:
        return {"exists": False, "unreadable": True}
    return {
        "exists": True,
        "updated_at": guide.updated_at.isoformat() if guide.updated_at else None,
        "light": (guide.light_content or "").strip(),
        "content": guide.content or "",
    }


def _reference_glossary(project_dir: Path, english: str) -> dict:
    """The glossary, led by the terms that occur in this sentence."""
    path = project_dir / "glossary.json"
    if not path.exists():
        return {"exists": False}
    try:
        glossary = load_glossary(path)
    except Exception:
        return {"exists": False, "unreadable": True}
    relevant = (
        filter_glossary_for_chunk(glossary, english).terms if english else []
    )
    return {
        "exists": True,
        "updated_at": glossary.updated_at.isoformat() if glossary.updated_at else None,
        "relevant": [_glossary_term_row(t) for t in relevant],
        "all": [_glossary_term_row(t) for t in glossary.terms],
    }


def _pair_relevance(pairs: list, haystack: str) -> list:
    """The pairs a sentence is actually about.

    A pair governs who addresses whom, so *both* parties standing in the text is
    the real signal. Matching on a single name is close to useless in practice:
    a protagonist is one half of nearly every pair, so plain "Bambi" selects 9
    of that book's 11 pairs -- noise wearing a filter's clothes. A lone name
    therefore counts only when it is not one of those hubs.

    Whatever this returns, the caller still ships ``global_rules``: that is the
    address judge's own fallback when no pair matches, so an empty result is
    still an answer rather than a blank panel.
    """
    haystack = haystack.strip()
    if not haystack or not pairs:
        return []
    hub_counts: dict[str, int] = {}
    for pair in pairs:
        for name in (pair.a, pair.b):
            hub_counts[name.lower()] = hub_counts.get(name.lower(), 0) + 1
    # "Hub" only means something once there are pairs to be central among.
    hubs = {
        name for name, n in hub_counts.items()
        if len(pairs) > 2 and n * 2 >= len(pairs)
    }
    both, single = [], []
    for pair in pairs:
        a_in = pair.a.lower() in haystack
        b_in = pair.b.lower() in haystack
        if a_in and b_in:
            both.append(pair)
        elif a_in or b_in:
            matched = pair.a.lower() if a_in else pair.b.lower()
            if matched not in hubs:
                single.append(pair)
    return both + single


def _reference_address_map(project_dir: Path, english: str, spanish: str) -> dict:
    """The address map, led by the pairs this sentence names.

    Pairs are matched against both languages: a map is drafted with the English
    cast and only later renamed to the glossary's Spanish names, so either form
    can be the one standing in the text.
    """
    path = project_dir / "address_map.json"
    if not path.exists():
        return {"exists": False}
    try:
        address_map = load_address_map(path)
    except (FileNotFoundError, json.JSONDecodeError, ValueError, OSError):
        return {"exists": False, "unreadable": True}
    relevant = _pair_relevance(address_map.pairs, f"{english} {spanish}".lower())
    return {
        "exists": True,
        "updated_at": (
            address_map.updated_at.isoformat() if address_map.updated_at else None
        ),
        "relevant": [_address_pair_row(p) for p in relevant],
        "all": [_address_pair_row(p) for p in address_map.pairs],
        "global_rules": address_map.global_rules or "",
        "summary": address_map.style_guide_summary or "",
        "content": address_map.content or "",
    }


@app.route("/api/project/<project_id>/reference/<kind>")
def project_reference(project_id, kind):
    """Serve one reference document to the reader's bottom sheet.

    ``chapter`` and ``es_idx`` are optional; with them the payload leads with
    the part bearing on that sentence, without them it is just the document.
    """
    if not _safe_id(project_id) or kind not in _REFERENCE_KINDS:
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    chapter = request.args.get("chapter", "")
    if chapter and not _safe_id(chapter):
        return jsonify({"error": "Bad request"}), 400
    try:
        es_idx = int(request.args.get("es_idx", "-1"))
    except (TypeError, ValueError):
        es_idx = -1

    english, spanish = "", ""
    if chapter and es_idx >= 0:
        english, spanish = _alignment_row_text(project_dir, chapter, es_idx)

    if kind == "style-guide":
        payload = _reference_style_guide(project_dir)
    elif kind == "glossary":
        payload = _reference_glossary(project_dir, english)
    else:
        payload = _reference_address_map(project_dir, english, spanish)

    payload["kind"] = kind
    payload["stale"] = (
        _reference_staleness(project_dir, chapter, kind, payload.get("updated_at"))
        if payload.get("exists")
        else None
    )
    # The address map has no editor anywhere yet, so an absent one is a dead end
    # unless the popup says which command writes it.
    if not payload.get("exists") and kind == "address-map":
        payload["empty_command"] = (
            f"python scripts/harness.py address-map prepare --project {project_id}"
        )
    return jsonify(payload)


# Moved to web_ui/evaluations.py so non-web callers (src/triage) can anchor a
# finding onto a sentence without importing the Flask module. Re-bound here
# under its original private name: both call sites below, and
# tests/test_reader_retranslate.py, import it from this module.
_attach_text_in_chunk = attach_text_in_chunk


_IMAGE_PLACEHOLDER_RE = re.compile(r"\[IMAGE:(images/[^:\]]+)(?::([^\]]*))?\]")


def _enrich_alignment(alignment_data: dict, chapter_text_path: Path, project_id: str):
    """Enrich alignment records with paragraph breaks and inline images.

    Parses the combined chapter text to detect paragraph boundaries and
    [IMAGE:...] placeholders, then tags alignment records with para_start
    and inserts image records at the correct positions.
    """
    text = chapter_text_path.read_text(encoding="utf-8")

    # Split into paragraphs (separated by blank lines)
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paragraphs) <= 1:
        return

    # Build ordered list of paragraph events: either a text paragraph
    # (with its first-2-words key) or an image placeholder.
    # Skip the first paragraph since it never gets a para_start marker.
    #
    # A single paragraph may contain text AND one or more [IMAGE:...]
    # placeholders glued together by single newlines (e.g. when chunk
    # boundaries clobber the surrounding blank line, or when an LLM
    # retranslate drops one). We split each paragraph on the placeholder
    # regex so the images aren't silently dropped: any leading text
    # contributes a "para" event (matching the aligner's view that this is
    # one paragraph with a single para_start), then each image contributes
    # an "image" event. Trailing text after an in-paragraph image is not
    # emitted as a "para" event because the aligner only flags the
    # paragraph's first sentence as para_start.
    events = []  # list of ("para", first_2_words) or ("image", src, alt)
    for i in range(1, len(paragraphs)):
        para = paragraphs[i]
        matches = list(_IMAGE_PLACEHOLDER_RE.finditer(para))

        if not matches:
            words = para.split()[:2]
            if words:
                events.append(("para", " ".join(words)))
            continue

        leading = para[: matches[0].start()].strip()
        if leading:
            words = leading.split()[:2]
            if words:
                events.append(("para", " ".join(words)))

        for m in matches:
            src = m.group(1)  # e.g. "images/i010.jpg"
            alt = m.group(2) or ""
            events.append(("image", src, alt))

    # Filter out [IMAGE:...] placeholder sentences from alignment records.
    # The aligner treats them as sentences but they're not readable text.
    alignments = [
        a for a in alignment_data.get("alignments", [])
        if not _IMAGE_PLACEHOLDER_RE.fullmatch(a.get("es", "").strip())
    ]
    alignment_data["alignments"] = alignments

    insert_queue = []  # (alignment_list_index, image_record)

    # When the aligner has already set para_start flags, use positional
    # correspondence between chapter-text para events and para_start records
    # for image placement.  This avoids the fragile text-matching that breaks
    # on encoding-corrupted .txt files.
    has_aligner_para_start = any(a.get("para_start") for a in alignments)

    if has_aligner_para_start:
        para_start_positions = [i for i, a in enumerate(alignments) if a.get("para_start")]
        para_event_counter = 0
        pending_images = []
        for event in events:
            if event[0] == "image":
                _, src, alt = event
                pending_images.append({
                    "type": "image",
                    "src": f"/projects/{project_id}/{src}",
                    "alt": alt,
                })
            else:  # "para"
                if para_event_counter < len(para_start_positions):
                    ai = para_start_positions[para_event_counter]
                    for img in pending_images:
                        insert_queue.append((ai, img))
                    pending_images = []
                para_event_counter += 1
        for img in pending_images:
            insert_queue.append((len(alignments), img))

    else:
        # Legacy path: text-matching for alignment files without aligner para_start.
        event_idx = 0
        pending_images = []

        for ai, a in enumerate(alignments):
            if event_idx >= len(events):
                break

            es_text = a.get("es", "").strip()
            if not es_text:
                continue
            es_words = " ".join(es_text.split()[:2])

            # Drain leading image events
            while event_idx < len(events) and events[event_idx][0] == "image":
                _, src, alt = events[event_idx]
                pending_images.append({
                    "type": "image",
                    "src": f"/projects/{project_id}/{src}",
                    "alt": alt,
                })
                event_idx += 1

            # Check for paragraph match
            if event_idx < len(events) and events[event_idx][0] == "para":
                event_key = events[event_idx][1]
                matched = False

                if es_words == event_key:
                    matched = True
                elif len(event_key.split()) >= 2:
                    event_first = event_key.split()[0]
                    es_first = es_text.split()[0] if es_text else ""
                    if event_first and es_first == event_first:
                        has_exact_later = any(
                            " ".join(alignments[j].get("es", "").split()[:2]) == event_key
                            for j in range(ai + 1, len(alignments))
                        )
                        if not has_exact_later:
                            matched = True

                if matched:
                    for img in pending_images:
                        insert_queue.append((ai, img))
                    pending_images = []
                    a["para_start"] = True
                    event_idx += 1

        for img in pending_images:
            insert_queue.append((len(alignments), img))

        while event_idx < len(events):
            if events[event_idx][0] == "image":
                _, src, alt = events[event_idx]
                insert_queue.append((len(alignments), {
                    "type": "image",
                    "src": f"/projects/{project_id}/{src}",
                    "alt": alt,
                }))
            event_idx += 1

    # Mark verse line breaks: for each verse-block paragraph in the source,
    # lines after the first correspond to mid-stanza line breaks. The first
    # line of each stanza is already flagged via para_start above; we tag
    # subsequent verse lines so the reader can render a visible break.
    verse_line_keys: list[str] = []
    for para in paragraphs:
        if not is_verse_block(para):
            continue
        lines = [ln.strip() for ln in para.split("\n") if ln.strip()]
        for ln in lines[1:]:
            words = ln.split()[:2]
            if words:
                verse_line_keys.append(" ".join(words))

    if verse_line_keys:
        key_idx = 0
        for ai, a in enumerate(alignments):
            if key_idx >= len(verse_line_keys):
                break
            es_raw = a.get("es", "")
            if not es_raw.strip():
                continue
            # A row the aligner merged (es_sentences) can hold several verse
            # lines joined by single spaces. Each line inside it must consume
            # its key too, or the walk stalls on that key and every later
            # line in the chapter loses its break.
            parts = a.get("es_sentences") or [es_raw]
            inner_breaks = []
            cursor = 0
            for pi, part in enumerate(parts):
                if key_idx >= len(verse_line_keys):
                    break
                part_text = part.strip()
                pos = es_raw.find(part_text, cursor) if part_text else -1
                if pos >= 0:
                    cursor = pos + len(part_text)
                if not part_text or (pi == 0 and a.get("para_start")):
                    continue
                es_words = " ".join(part_text.split()[:2])
                target = verse_line_keys[key_idx]
                matched = False
                if es_words == target:
                    matched = True
                elif len(target.split()) >= 2:
                    target_first = target.split()[0]
                    es_first = part_text.split()[0]
                    if target_first and es_first == target_first:
                        has_exact_later = any(
                            " ".join(alignments[j].get("es", "").split()[:2]) == target
                            for j in range(ai + 1, len(alignments))
                        )
                        if not has_exact_later:
                            matched = True
                if matched:
                    if pi == 0:
                        a["verse_line_break"] = True
                    elif pos > 0 and es_raw[pos - 1] == " ":
                        inner_breaks.append(pos - 1)
                    key_idx += 1
            if inner_breaks:
                # Offsets of the joining spaces in `es`; reader.js swaps them
                # for line breaks at display time, so `es` stays byte-identical.
                a["verse_inner_breaks"] = inner_breaks

    # Tag caption paragraphs. The [CAPTION] marker sits at the start of the
    # paragraph's first sentence; the flag is propagated across the rest of the
    # paragraph so the reader styles every sentence of it, not just the first.
    #
    # `es` is deliberately left byte-identical. chunk_offset_start/end are
    # computed against the real chunk text and corrections_apply slices on them,
    # so stripping the marker here would shift every offset in the paragraph and
    # silently corrupt edits. reader.js strips it for display only.
    in_caption = False
    for a in alignments:
        if is_caption_block(a.get("es", "")):
            in_caption = True
        elif a.get("para_start"):
            in_caption = False
        if in_caption:
            a["caption"] = True

    # Tag quoted paragraphs ([QUOTE] block marker) the same way: the flag runs
    # from a marked paragraph's first sentence to the next unmarked paragraph,
    # so every sentence of a quoted passage lands in one indented block. `es`
    # stays byte-identical for the same offset reason; reader.js strips the
    # marker for display.
    in_quote = False
    for a in alignments:
        if is_quote_block(a.get("es", "")):
            in_quote = True
        elif a.get("para_start"):
            in_quote = False
        if in_quote:
            a["quote"] = True

    # Insert image records (reverse order to preserve indices)
    for insert_idx, img_record in reversed(insert_queue):
        alignments.insert(insert_idx, img_record)


# ============================================================================
# Reader-mode book search ("Find in book")
#
# Folded substring concordance over a single book. side=translation searches
# the aligned Spanish (`es`); side=source searches the English source: the
# aligned `en` for translated chapters (navigable pairs) plus a raw chunk
# `source_text` scan for chapters that have no alignment yet (display-only
# KWIC, "not translated"). See design 20260603-113634 (T1/T2/T7, D1/D4/D5/D7/D9).
# ============================================================================

# Minimum non-space query length; shorter queries return no results (DR4).
_SEARCH_MIN_QUERY = 2
# Anchor prefix length for result-click nav (D2: generous prefix, first-match).
_SEARCH_ANCHOR_LEN = 80
# Words of context on each side of a KWIC source snippet (D4).
_SEARCH_KWIC_WORDS = KWIC_WORDS

# The folding/KWIC primitives live in src/utils/text_utils so the annotation
# concordance can reuse them from a CLI (importing web_ui there would cycle).
# Aliased to their original private names to keep call sites and D5/D4 comments
# in this module untouched.
_fold = fold
_fold_with_map = fold_with_map
_find_match = find_folded
_kwic_window = kwic_window


def _chunk_chapter_ids(project_dir: Path) -> set[str]:
    """Chapter ids that have source chunks (derived from chunk filenames)."""
    ids: set[str] = set()
    chunks_dir = project_dir / "chunks"
    if chunks_dir.exists():
        for f in chunks_dir.glob("*_chunk_*.json"):
            stem = f.stem
            i = stem.rfind("_chunk_")
            if i != -1:
                ids.add(stem[:i])
    return ids


def _search_alignment_chapter(project_dir: Path, chapter: str, field: str,
                              folded_q: str, label: str) -> list[dict]:
    """Folded-substring hits in one chapter's alignment, matching ``field``
    (``es`` or ``en``). Returns navigable source+translation pair rows. Raises
    on a malformed/unreadable alignment file (caller maps to a 500)."""
    align_path = project_dir / "alignments" / f"{chapter}.json"
    data = json.loads(align_path.read_text(encoding="utf-8"))

    rows: list[dict] = []
    for a in data.get("alignments", []):
        es = a.get("es", "") or ""
        en = a.get("en", "") or ""
        # [IMAGE:...] placeholder rows are not readable text (design body).
        if _IMAGE_PLACEHOLDER_RE.fullmatch(es.strip()):
            continue
        # A navigable pair displays the es (primary) and jumps via its es prefix.
        # An en-side match whose es is empty has nothing to show or anchor to, so
        # it would render a dead row (anchor="" -> reader.js no-ops); skip it.
        if not es.strip():
            continue
        haystack = es if field == "es" else en
        m = _find_match(haystack, folded_q)
        if m is None:
            continue
        start, end = m
        rows.append({
            "chapter": chapter,
            "chapter_label": label,
            "translated": True,
            "es": es,
            "en": en,
            "match_field": field,
            "match_start": start,
            "match_end": end,
            # Result-click nav: reader.js matches a.es.startsWith(anchor) (D1/D2)
            # and uses es_idx as a tie-breaker when several es share the prefix.
            "anchor": es[:_SEARCH_ANCHOR_LEN],
            "es_idx": a.get("es_idx"),
        })
    return rows


def _search_source_chapter(project_dir: Path, chapter: str, folded_q: str,
                           label: str) -> list[dict]:
    """Folded-substring hits over a chapter's raw source text, returned as
    display-only KWIC snippets (D4/D7). Used for chapters that have no
    alignment file yet (untranslated). No jump, no segmentation."""
    text, _mtime, _kind = load_chapter_source_text(project_dir, chapter)
    if not text:
        return []
    folded, orig_index = _fold_with_map(text)
    rows: list[dict] = []
    search_from = 0
    while True:
        pos = folded.find(folded_q, search_from)
        if pos == -1:
            break
        start = orig_index[pos]
        end = orig_index[pos + len(folded_q) - 1] + 1
        snippet, ms, me = _kwic_window(text, start, end)
        rows.append({
            "chapter": chapter,
            "chapter_label": label,
            "translated": False,
            "snippet": snippet,
            "match_field": "snippet",
            "match_start": ms,
            "match_end": me,
        })
        search_from = pos + len(folded_q)
    return rows


def _log_search_query(project_dir: Path, q: str, side: str, n_results: int) -> None:
    """Append one query record to search_queries.jsonl. Best-effort: a write
    failure is logged and swallowed so search keeps serving (D6/D10)."""
    record = {
        "q": q,
        "side": side,
        "n_results": n_results,
        "ts": datetime.now().isoformat(),
    }
    try:
        with open(project_dir / "search_queries.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        app.logger.warning("Failed to log search query for %s: %s", project_dir.name, exc)


@app.route("/api/search/<project_id>")
def search_book(project_id):
    """Folded-substring concordance search across one book.

    Query params: ``q`` (fragment), ``side`` (``translation`` | ``source``,
    default ``translation``). Returns results in document order, each row a
    navigable source+translation pair (translated) or a display-only KWIC
    snippet (untranslated source).
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Invalid ID"}), 400

    q = (request.args.get("q") or "").strip()
    side = request.args.get("side", "translation")
    if side not in ("translation", "source"):
        side = "translation"

    folded_q = _fold(q)
    if len(q) < _SEARCH_MIN_QUERY or not folded_q:
        return jsonify({"results": [], "query": q, "side": side,
                        "n_results": 0, "n_chapters": 0})

    project_dir = _resolve_project_dir(project_id)
    manifest = _load_chapter_manifest_for_project(project_id)
    chapter_prefix = _reader_strings().get("chapter_prefix", "Chapter")

    align_dir = project_dir / "alignments"
    aligned = {f.stem for f in align_dir.glob("*.json")} if align_dir.exists() else set()
    # Source side also covers untranslated chapters (chunks but no alignment).
    source_only = (_chunk_chapter_ids(project_dir) - aligned) if side == "source" else set()
    all_chapters = sorted(aligned | source_only)

    field = "es" if side == "translation" else "en"
    results: list[dict] = []
    try:
        for ch in all_chapters:
            label = _chapter_display_label(ch, manifest, chapter_prefix)
            if ch in aligned:
                results.extend(
                    _search_alignment_chapter(project_dir, ch, field, folded_q, label))
            else:  # source-side untranslated chapter
                results.extend(
                    _search_source_chapter(project_dir, ch, folded_q, label))
    except (json.JSONDecodeError, OSError) as e:
        return jsonify({"error": str(e)}), 500

    n_chapters = len({r["chapter"] for r in results})
    _log_search_query(project_dir, q, side, len(results))
    return jsonify({"results": results, "query": q, "side": side,
                    "n_results": len(results), "n_chapters": n_chapters})


@app.route("/projects/<project_id>/images/<path:filename>")
def serve_project_image(project_id, filename):
    """Serve an image file from a project's images/ directory."""
    if not _safe_id(project_id):
        return "Bad request", 400
    images_dir = _resolve_project_dir(project_id) / "images"
    if not images_dir.exists():
        return jsonify({"error": "Images directory not found"}), 404
    return send_from_directory(str(images_dir), filename)


# Covers run 1-4.5 MB at print size; the home page shows them ~200px wide, so it
# fetches them shrunk. Resized in memory and kept in an LRU keyed on the file's
# (path, mtime, size): nothing is written to disk, which the hosted app forbids
# outside its sidecar files, and a replaced cover misses the cache by itself.
_COVER_THUMB_BOX = (420, 630)   # 2x a ~200px tile, 2:3
_COVER_THUMB_CACHE_SIZE = 64


@functools.lru_cache(maxsize=_COVER_THUMB_CACHE_SIZE)
def _cover_thumb_bytes(path: str, mtime_ns: int, size: int) -> bytes:
    from io import BytesIO

    from PIL import Image

    with Image.open(path) as im:
        im.thumbnail(_COVER_THUMB_BOX)
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            flat = Image.new("RGB", im.size, (255, 255, 255))
            flat.paste(im, mask=im.getchannel("A"))
            im = flat
        elif im.mode != "RGB":
            im = im.convert("RGB")
        buf = BytesIO()
        im.save(buf, "JPEG", quality=84, optimize=True)
    return buf.getvalue()


@app.route("/projects/<project_id>/cover-thumb")
def serve_cover_thumb(project_id):
    """The book's cover (see :func:`project_cards.find_cover`), resized for the home page."""
    if not _safe_id(project_id):
        return "Bad request", 400
    # _resolve_project_dir also finds collection dirs, so a collection's card
    # shows the volume's own cover.
    cover = find_cover(_resolve_project_dir(project_id))
    if cover is None:
        return jsonify({"error": "No cover"}), 404
    try:
        st = cover.stat()
    except OSError:  # removed or swapped since find_cover saw it
        return jsonify({"error": "No cover"}), 404
    etag = f"{st.st_mtime_ns:x}-{st.st_size:x}"
    if request.if_none_match.contains(etag):
        resp = make_response("", 304)
    else:
        from PIL import Image

        try:
            data = _cover_thumb_bytes(str(cover), st.st_mtime_ns, st.st_size)
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            # Corrupt, truncated, or past Pillow's pixel limit: fall back to
            # the generated cover, as for a book with none.
            return jsonify({"error": "Unreadable cover"}), 404
        resp = make_response(data)
        resp.headers["Content-Type"] = "image/jpeg"
    resp.set_etag(etag)
    # The page's URL carries ?v=<mtime>, so a long max-age is safe.
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp


# ---------------------------------------------------------------------------
# Image board (/image-pass/<id>): every image the book references, at whatever
# stage the image pass has it in. The state is built by src.image_pass.board
# from what is on disk; these routes only put URLs on it and take the one
# thing the page writes, the user's requests and picks in feedback.json.
# ---------------------------------------------------------------------------

def _image_board_url(project_id: str, picture: dict) -> str:
    """Where the browser fetches one of a board row's pictures from."""
    if picture["kind"] == "candidate":
        path = f"image-pass/candidate/{quote(picture['job_id'])}/{picture['candidate']}"
    elif picture["kind"] == "earlier":
        path = (f"image-pass/earlier/{quote(picture['job_id'])}/"
                f"{quote(picture['stamp'])}/{picture['candidate']}")
    elif picture["source"] == "job":
        path = f"image-pass/reference/{quote(picture['job_id'])}"
    elif picture["source"] == "cover":
        path = f"image-pass/cover/{quote(picture['name'])}"
    elif picture["source"] == "images_original":
        path = f"image-pass/original/{quote(picture['key'])}"
    else:
        path = f"images/{quote(picture['key'])}"
    # `v` is the file's mtime: a replacement keeps its filename, and without it
    # the browser would go on showing the picture it cached before the swap.
    return f"/projects/{quote(project_id)}/{path}?v={picture['v']}"


def _image_board_wire(project_id: str, row: dict) -> dict:
    """A board row for the browser: URLs in place of filesystem paths, and the
    label map as ``[source, target]`` pairs.

    Pairs because the order matters and an object does not carry it: `jsonify`
    sorts keys, and a browser moves integer-like ones ("90", on a compass dial)
    to the front. The agent lists lettering in the order it reads it off the
    picture, which is the order the user checks it in.
    """
    def wire(pictures):
        return [
            {**{k: v for k, v in picture.items() if k != "path"},
             "url": _image_board_url(project_id, picture)}
            for picture in pictures
        ]

    out = dict(row)
    for field in ("pictures", "candidates", "earlier"):
        out[field] = wire(row[field])
    out["labels"] = [[source, target] for source, target in row["labels"].items()]
    workspace = row.get("workspace")
    if workspace:
        out["workspace"] = {
            # `proof` is where the file is on disk, for the agent's summary.
            **{k: v for k, v in workspace.items() if k != "proof"},
            "hero": wire([workspace["hero"]])[0] if workspace["hero"] else None,
            "steps": [
                {**step,
                 "pictures": wire(step["pictures"]),
                 "more": [{**group, "pictures": wire(group["pictures"])}
                          for group in step["more"]]}
                for step in workspace["steps"]
            ],
        }
    return out


def _image_board_labels(request_body):
    """A request as the page sends it, with its label pairs back in a map.

    Anything that is not a list of two-string pairs is passed through untouched
    for :func:`src.image_pass.feedback.validate_request` to refuse by name.
    """
    if not isinstance(request_body, dict) or not isinstance(request_body.get("labels"), list):
        return request_body
    pairs = request_body["labels"]
    if not all(
        isinstance(pair, list) and len(pair) == 2 and all(isinstance(s, str) for s in pair)
        for pair in pairs
    ):
        return request_body
    return {**request_body, "labels": {source: target for source, target in pairs}}


@app.route("/image-pass/<project_id>")
def image_board_page(project_id):
    """One book's images: triage, candidates, and the user's say on each."""
    if not _safe_id(project_id):
        return "Bad request", 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return "Project not found", 404
    return render_template(
        "image_board.html",
        t=_reader_strings(),
        lang=_get_ui_lang(),
        project_id=project_id,
        project_title=_project_title(project_id),
    )


@app.route("/api/project/<project_id>/image-pass", methods=["GET"])
def image_board_state(project_id):
    """The whole board in one payload; the page re-fetches it on focus."""
    from src.image_pass import board as image_board

    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    state = image_board.build(project_dir)
    state["images"] = [_image_board_wire(project_id, row) for row in state["images"]]
    state["stages"] = list(image_board.STAGES)
    return jsonify(state)


@app.route("/api/project/<project_id>/image-pass/feedback", methods=["POST"])
def image_board_feedback(project_id):
    """Save one image's request, pick and/or (the cover's) design.

    The body is ``{image, request?, pick?, design?}``. A section that is absent
    is left alone and one sent as ``null`` is cleared, so the halves of a card
    save independently. The reply carries the image's row as rebuilt from disk —
    its stage and what is still outstanding can both change with a save.
    """
    from src.image_pass import board as image_board
    from src.image_pass import feedback as image_feedback
    from src.image_pass import image_key
    from src.image_pass.inventory import build_rows

    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("image"), str):
        return jsonify({"error": "Missing required fields"}), 400

    key = image_key(data["image"])
    if key not in {row["image"] for row in build_rows(project_dir)[0]}:
        return jsonify({"error": f"The book does not reference {data['image']!r}"}), 404
    saved = image_feedback.save_image(
        project_dir,
        key,
        request=(
            _image_board_labels(data["request"]) if "request" in data else image_feedback.KEEP
        ),
        pick=data["pick"] if "pick" in data else image_feedback.KEEP,
        design=data["design"] if "design" in data else image_feedback.KEEP,
    )
    if saved["status"] != "ok":
        return jsonify({"error": "; ".join(saved["problems"]), "problems": saved["problems"]}), 400

    state = image_board.build(project_dir)
    row = next(row for row in state["images"] if row["image"] == key)
    return jsonify({
        "saved": True,
        "image": _image_board_wire(project_id, row),
        "counts": state["counts"],
    })


@app.route("/projects/<project_id>/image-pass/original/<path:filename>")
def serve_image_board_original(project_id, filename):
    """The publisher's file behind a replaced image, from ``images_original/``."""
    if not _safe_id(project_id):
        return "Bad request", 400
    originals = _resolve_project_dir(project_id) / "images_original"
    if not originals.exists():
        return jsonify({"error": "No originals on file"}), 404
    return send_from_directory(str(originals), filename)


@app.route("/projects/<project_id>/image-pass/candidate/<job_id>/<int:number>")
def serve_image_board_candidate(project_id, job_id, number):
    """One generated candidate of one prepared job."""
    from src.image_pass import jobs_dir

    if not _safe_id(project_id) or not _safe_id(job_id):
        return "Bad request", 400
    job_dir = jobs_dir(_resolve_project_dir(project_id)) / job_id
    if not job_dir.is_dir():
        return jsonify({"error": "No such job"}), 404
    return send_from_directory(str(job_dir), f"cand_{number:02d}.png")


@app.route("/projects/<project_id>/image-pass/earlier/<job_id>/<stamp>/<int:number>")
def serve_image_board_earlier(project_id, job_id, stamp, number):
    """A candidate an earlier prompt of the job drew, from its ``previous/``."""
    from src.image_pass import jobs_dir
    from src.image_pass.board import ARCHIVE_STAMP

    if not _safe_id(project_id) or not _safe_id(job_id) or not ARCHIVE_STAMP.fullmatch(stamp):
        return "Bad request", 400
    archive = jobs_dir(_resolve_project_dir(project_id)) / job_id / "previous" / stamp
    if not archive.is_dir():
        return jsonify({"error": "No such candidates"}), 404
    return send_from_directory(str(archive), f"cand_{number:02d}.png")


@app.route("/projects/<project_id>/image-pass/reference/<job_id>")
def serve_image_board_reference(project_id, job_id):
    """What a job was drawn from when that is not one of the book's images (the
    cover's art, an earlier candidate): the copy prepare kept in its folder."""
    from src.image_pass import IMAGE_SUFFIXES, jobs_dir

    if not _safe_id(project_id) or not _safe_id(job_id):
        return "Bad request", 400
    job_dir = jobs_dir(_resolve_project_dir(project_id)) / job_id
    for suffix in IMAGE_SUFFIXES:
        if (job_dir / f"reference{suffix}").is_file():
            return send_from_directory(str(job_dir), f"reference{suffix}")
    return jsonify({"error": "No reference on file"}), 404


@app.route("/projects/<project_id>/image-pass/cover/<path:filename>")
def serve_image_board_cover(project_id, filename):
    """A picture from ``cover/``: the art, the proof, a draft, a sheet. Pictures
    only: the spec and the drafts' record live there too."""
    from src.image_pass import IMAGE_SUFFIXES, cover_dir

    if not _safe_id(project_id):
        return "Bad request", 400
    if Path(filename).suffix.lower() not in IMAGE_SUFFIXES:
        return jsonify({"error": "Not a picture"}), 404
    folder = cover_dir(_resolve_project_dir(project_id))
    if not folder.is_dir():
        return jsonify({"error": "No cover on file"}), 404
    return send_from_directory(str(folder), filename)


# The "Pictures from scans" workspace on the image board's New images tab
# (src.image_pass.scans.board): its state, the page's three actions (a scan
# left out, a plate's pick, a hand box) and the pictures under the scans folder.

def _scans_wire(project_id: str, state: dict) -> dict:
    """The workspace for the browser: every picture's path in the scans folder
    turned into a URL."""
    base = f"/projects/{quote(project_id)}/image-pass/scans/"

    def url(pic):
        if not pic:
            return None
        return {**{k: v for k, v in pic.items() if k != "rel"},
                "url": f"{base}{quote(pic['rel'])}?v={pic['v']}"}

    for source in state["sources"]:
        source["sheets"] = [url(pic) for pic in source["sheets"]]
    for plate in state["plates"]:
        for cell in plate["cells"]:
            for field in ("cut", "preview", "page", "small"):
                cell[field] = url(cell[field])
    from src import figures

    project_dir = _resolve_project_dir(project_id)
    for fig in state["figures"]:
        # `v` is the picture's mtime: a recut keeps the file's name.
        path = figures.picture_path(project_dir, fig["id"])
        stamp = int(path.stat().st_mtime) if path else 0
        fig["picture_url"] = (f"/api/project/{quote(project_id)}/figures/"
                              f"{quote(fig['id'])}/picture?v={stamp}")
    return state


@app.route("/api/project/<project_id>/image-pass/scans", methods=["GET", "POST"])
def image_board_scans(project_id):
    """GET the workspace; POST one action (``{action: pick|drop|recut, ...}``),
    answered with the workspace rebuilt."""
    from src.image_pass.scans import board as scans_board

    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    if request.method == "POST":
        done = scans_board.save(project_dir, request.get_json(silent=True))
        if done.get("status") != "ok":
            return jsonify({"error": done.get("error") or "Not saved"}), 400
    return jsonify(_scans_wire(project_id, scans_board.build(project_dir)))


@app.route("/projects/<project_id>/image-pass/scans/<path:filename>")
def serve_image_board_scans(project_id, filename):
    """A picture from the scans folder: a cut, a page, a preview, a sheet."""
    from src.image_pass import IMAGE_SUFFIXES
    from src.image_pass.scans import scans_dir

    if not _safe_id(project_id):
        return "Bad request", 400
    if Path(filename).suffix.lower() not in IMAGE_SUFFIXES:
        return jsonify({"error": "Not a picture"}), 404
    folder = scans_dir(_resolve_project_dir(project_id))
    if not folder.is_dir():
        return jsonify({"error": "No scans on file"}), 404
    return send_from_directory(str(folder), filename)


# ---------------------------------------------------------------------------
# Book review board (/book-review/<id>): the recommendations a book review
# wrote, with the evidence behind each. The state, the dry run of what is
# picked and the one file the page writes (board.json) all belong to
# src.book_review.board; nothing here edits the book. Applying an approved
# selection stays with `book_review.py apply --from-board --yes`.
# ---------------------------------------------------------------------------

def _book_review_dir(project_id: str):
    """The project directory, or the error response to return instead."""
    if not _safe_id(project_id):
        return None, (jsonify({"error": "Bad request"}), 400)
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return None, (jsonify({"error": "Project not found"}), 404)
    return project_dir, None


@app.route("/book-review/<project_id>")
def book_review_page(project_id):
    """One book's review: pick the fixes, read the diffs, approve."""
    if not _safe_id(project_id):
        return "Bad request", 400
    if not _resolve_project_dir(project_id).exists():
        return "Project not found", 404
    return render_template(
        "book_review_board.html",
        t=_reader_strings(),
        lang=_get_ui_lang(),
        project_id=project_id,
        project_title=_project_title(project_id),
    )


@app.route("/api/project/<project_id>/book-review", methods=["GET"])
def book_review_state(project_id):
    from src.book_review import board as review_board

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    return jsonify(review_board.build(project_dir))


@app.route("/api/project/<project_id>/book-review/selection", methods=["POST"])
def book_review_selection(project_id):
    """Save the picks, notes and revision requests; the reply is the rebuilt state with its dry run."""
    from src.book_review import board as review_board

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("selection"), list):
        return jsonify({"error": "Missing required fields"}), 400
    notes = data.get("notes") if isinstance(data.get("notes"), dict) else None
    revise = data.get("revise") if isinstance(data.get("revise"), list) else None
    saved = review_board.save(project_dir, data["selection"], notes, revise)
    if saved["status"] != "ok":
        return jsonify({"error": "; ".join(saved["problems"]), "problems": saved["problems"]}), 400
    return jsonify(review_board.build(project_dir))


@app.route("/api/project/<project_id>/book-review/approve", methods=["POST"])
def book_review_approve(project_id):
    """Approve the saved picks (``{selection}``), or withdraw it (``{withdraw: true}``)."""
    from src.book_review import board as review_board

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Missing required fields"}), 400
    if data.get("withdraw"):
        review_board.unapprove(project_dir)
    else:
        if not isinstance(data.get("selection"), list):
            return jsonify({"error": "Missing required fields"}), 400
        done = review_board.approve(project_dir, data["selection"])
        if done["status"] != "ok":
            return jsonify({"error": "; ".join(done["problems"]), "problems": done["problems"]}), 400
    return jsonify(review_board.build(project_dir))


# ---------------------------------------------------------------------------
# Findings board (/book-review/<id>/findings): every open finding with the
# findings vote's apply / abstain / dismiss pre-selected. State, picks and
# approval belong to src.book_review.findings_board; nothing here edits the
# book. Applying stays with `book_review.py findings-apply --yes`.
# ---------------------------------------------------------------------------

def _findings_board_route(view):
    """A findings board that cannot be read is an error to show, never an empty board."""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        from src.book_review.findings_board import BoardUnreadable

        try:
            return view(*args, **kwargs)
        except BoardUnreadable as exc:
            return jsonify({"error": str(exc)}), 500
    return wrapper


def _findings_state(state: dict):
    """The board's state as JSON, gzipped when the browser takes it.

    Every reply carries all the cards, so that an approval is of the whole board
    the page holds; on a big book that is most of a megabyte per click."""
    response = jsonify(state)
    response.vary.add("Accept-Encoding")
    if request.accept_encodings["gzip"] > 0:
        response.set_data(gzip.compress(response.get_data(), compresslevel=5))
        response.headers["Content-Encoding"] = "gzip"
    return response


@app.route("/book-review/<project_id>/findings")
def findings_board_page(project_id):
    """One book's findings: confirm or overrule the vote, read the diffs, approve."""
    if not _safe_id(project_id):
        return "Bad request", 400
    if not _resolve_project_dir(project_id).exists():
        return "Project not found", 404
    return render_template(
        "findings_board.html",
        t=_reader_strings(),
        lang=_get_ui_lang(),
        project_id=project_id,
        project_title=_project_title(project_id),
    )


@app.route("/api/project/<project_id>/book-review/findings", methods=["GET"])
@_findings_board_route
def findings_board_state(project_id):
    from src.book_review import findings_board as fboard

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    return _findings_state(fboard.build(project_dir))


@app.route("/api/project/<project_id>/book-review/findings/choices", methods=["POST"])
@_findings_board_route
def findings_board_choices(project_id):
    """Save picks (``{choices: {key: {state, wording}}}``), put cards back on
    the model's default (``{reset: [keys]}``) or set a type's confidence floor
    (``{floors: {judge: 0.5..1.0 | null}}``); the reply is the rebuilt state."""
    from src.book_review import findings_board as fboard

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Missing required fields"}), 400
    if "floors" in data:
        done = fboard.set_floors(project_dir, data["floors"])
        if done["status"] != "ok":
            return jsonify({"error": "; ".join(done["problems"]), "problems": done["problems"]}), 400
    moved: list = []
    if isinstance(data.get("reset"), list):
        fboard.reset(project_dir, [k for k in data["reset"] if isinstance(k, str)])
    if isinstance(data.get("choices"), dict) and data["choices"]:
        saved = fboard.save(project_dir, data["choices"])
        if saved["status"] != "ok":
            return jsonify({"error": "; ".join(saved["problems"]), "problems": saved["problems"]}), 400
        moved = saved.get("moved") or []
    state = fboard.build(project_dir)
    state["moved"] = moved
    return _findings_state(state)


@app.route("/api/project/<project_id>/book-review/findings/approve", methods=["POST"])
@_findings_board_route
def findings_board_approve(project_id):
    """Approve the board the page drew (``{fingerprint}`` from its state; 409 when it
    has changed since), or withdraw the approval (``{withdraw: true}``)."""
    from src.book_review import findings_board as fboard

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Missing required fields"}), 400
    if data.get("withdraw"):
        fboard.unapprove(project_dir)
    else:
        if not isinstance(data.get("fingerprint"), str):
            return jsonify({"error": "Missing required fields"}), 400
        done = fboard.approve(project_dir, shown=data["fingerprint"])
        if done["status"] != "ok":
            return (jsonify({"error": "; ".join(done["problems"]), "problems": done["problems"]}),
                    409 if done.get("stale") else 400)
    return _findings_state(fboard.build(project_dir))


# ---------------------------------------------------------------------------
# Figures (src.figures): pictures with captions added to a book after its text.
# Their cards live in the image board's "Pictures from scans" workspace; these
# routes are what the cards call. They edit only figures.json: the Spanish
# captions, each figure's chapter and paragraph, and its approval, and each
# row carries where the figure would land, on both sides, from a dry run on
# the chunks as they are. Inserting stays with `harness figures apply`.
# ---------------------------------------------------------------------------

def _figures_project(project_id: str):
    if not _safe_id(project_id):
        return None, (jsonify({"error": "Bad request"}), 400)
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return None, (jsonify({"error": "Project not found"}), 404)
    return project_dir, None


@app.route("/figures/<project_id>")
def figures_board_page(project_id):
    """The old figures board: now the image board's scans workspace."""
    if not _safe_id(project_id):
        return "Bad request", 400
    return redirect(f"/image-pass/{quote(project_id)}#type=new&ws=scans")


@app.route("/api/project/<project_id>/figures/paragraphs", methods=["GET"])
def figures_board_paragraphs(project_id):
    from src import figures

    project_dir, err = _figures_project(project_id)
    if err:
        return err
    chapter = request.args.get("chapter", "")
    if not _safe_id(chapter):
        return jsonify({"error": "Bad request"}), 400
    return jsonify({"chapter_id": chapter, "paragraphs": figures.paragraphs(project_dir, chapter)})


@app.route("/api/project/<project_id>/figures/<fid>", methods=["POST"])
def figures_board_save(project_id, fid):
    """Save one figure's fields; the reply is its row rebuilt, with the new preview."""
    from src import figures

    project_dir, err = _figures_project(project_id)
    if err:
        return err
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not _safe_id(fid):
        return jsonify({"error": "Missing required fields"}), 400
    allowed = {"captions_es", "alt_es", "chapter_id", "anchor_en", "status"}
    edit = {k: v for k, v in data.items() if k in allowed}
    if "captions_es" in edit and not (isinstance(edit["captions_es"], list)
                                      and all(isinstance(c, str) for c in edit["captions_es"])):
        return jsonify({"error": "captions_es must be a list of strings"}), 400
    if any(not (isinstance(edit[k], str) or (k in ("chapter_id", "anchor_en") and edit[k] is None))
           for k in ("alt_es", "chapter_id", "anchor_en", "status") if k in edit):
        return jsonify({"error": "alt_es, chapter_id, anchor_en and status must be strings"}), 400
    done = figures.set_fields(project_dir, [{"id": fid, **edit}])
    if done["refused"]:
        return jsonify({"error": done["refused"][0]["why"]}), 400
    row = next((r for r in figures.board_state(project_dir)["figures"] if r["id"] == fid), None)
    return jsonify(row or {})


@app.route("/api/project/<project_id>/figures/<fid>/picture", methods=["GET"])
def figures_board_picture(project_id, fid):
    from src import figures

    project_dir, err = _figures_project(project_id)
    if err:
        return err
    if not _safe_id(fid):
        return "Bad request", 400
    path = figures.picture_path(project_dir, fid)
    if path is None:
        return "Not found", 404
    return send_from_directory(str(path.parent), path.name)


# ---------------------------------------------------------------------------
# Quotation board (/quotations/<id>): every Bible quotation the quotation pass
# found, with its proposed NBLA wording, reference fix and echo edits. The
# state, the live diff (on in-memory chunk copies) and the one file the page
# writes (board.json) belong to src.quotations.board; nothing here edits the
# book. Applying an approved board stays with `quotation_pass.py apply`.
# ---------------------------------------------------------------------------

@app.route("/quotations/<project_id>")
def quotations_page(project_id):
    """One book's Bible quotations: tick the changes, read the diffs, approve."""
    if not _safe_id(project_id):
        return "Bad request", 400
    if not _resolve_project_dir(project_id).exists():
        return "Project not found", 404
    return render_template(
        "quotations_board.html",
        t=_reader_strings(),
        lang=_get_ui_lang(),
        project_id=project_id,
        project_title=_project_title(project_id),
    )


@app.route("/api/project/<project_id>/quotations", methods=["GET"])
def quotations_state(project_id):
    from src.quotations import board as quotation_board

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    return jsonify(quotation_board.build(project_dir))


@app.route("/api/project/<project_id>/quotations/choices", methods=["POST"])
def quotations_choices(project_id):
    """Save the choices for the cards named (``{choices: {key: choice}}``); reply with the rebuilt state."""
    from src.quotations import board as quotation_board

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("choices"), dict):
        return jsonify({"error": "Missing required fields"}), 400
    saved = quotation_board.save(project_dir, data["choices"])
    if saved["status"] != "ok":
        return jsonify({"error": "; ".join(saved["problems"]), "problems": saved["problems"]}), 400
    return jsonify(quotation_board.build(project_dir))


@app.route("/api/project/<project_id>/quotations/approve", methods=["POST"])
def quotations_approve(project_id):
    """Approve the board as it stands, or withdraw it (``{withdraw: true}``)."""
    from src.quotations import board as quotation_board

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Missing required fields"}), 400
    if data.get("withdraw"):
        quotation_board.unapprove(project_dir)
    else:
        done = quotation_board.approve(project_dir)
        if done["status"] != "ok":
            return jsonify({"error": "; ".join(done["problems"]), "problems": done["problems"]}), 400
    return jsonify(quotation_board.build(project_dir))


# Reference footnotes (/quotations/<id>/footnotes): one endnote per marked
# quotation, holding its reference. The page ticks and approves; the notes are
# written by `quotation_pass.py footnotes`, never from here.

@app.route("/quotations/<project_id>/footnotes")
def quotation_footnotes_page(project_id):
    if not _safe_id(project_id):
        return "Bad request", 400
    if not _resolve_project_dir(project_id).exists():
        return "Project not found", 404
    return render_template(
        "quotation_footnotes.html",
        t=_reader_strings(),
        lang=_get_ui_lang(),
        project_id=project_id,
        project_title=_project_title(project_id),
    )


@app.route("/api/project/<project_id>/quotations/footnotes", methods=["GET"])
def quotation_footnotes_state(project_id):
    from src.quotations import footnotes as quotation_footnotes

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    return jsonify(quotation_footnotes.build(project_dir))


@app.route("/api/project/<project_id>/quotations/footnotes/choices", methods=["POST"])
def quotation_footnotes_choices(project_id):
    """Save ticks (``{choices: {key: bool}}``); reply with the rebuilt state."""
    from src.quotations import footnotes as quotation_footnotes

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("choices"), dict):
        return jsonify({"error": "Missing required fields"}), 400
    saved = quotation_footnotes.save_choices(project_dir, data["choices"])
    if saved["status"] != "ok":
        return jsonify({"error": "; ".join(saved["problems"]), "problems": saved["problems"]}), 400
    return jsonify(quotation_footnotes.build(project_dir))


@app.route("/api/project/<project_id>/quotations/footnotes/approve", methods=["POST"])
def quotation_footnotes_approve(project_id):
    """Approve what the page would write, or withdraw it (``{withdraw: true}``)."""
    from src.quotations import footnotes as quotation_footnotes

    project_dir, error = _book_review_dir(project_id)
    if error:
        return error
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Missing required fields"}), 400
    if data.get("withdraw"):
        quotation_footnotes.unapprove(project_dir)
    else:
        done = quotation_footnotes.approve(project_dir)
        if done["status"] != "ok":
            return jsonify({"error": "; ".join(done["problems"]), "problems": done["problems"]}), 400
    return jsonify(quotation_footnotes.build(project_dir))


# Moved to web_ui/evaluations.py so the harness's sentence-edit verb records the
# finding the same way; re-bound under its original private name.
_clean_from_finding = clean_from_finding


@app.route("/api/correction", methods=["POST"])
def save_correction():
    """Save a correction and patch the alignment file."""
    try:
        data = request.json
        project_id = data.get("project_id")
        chapter_id = data.get("chapter_id")
        es_idx = data.get("es_idx")
        original_es = data.get("original_es")
        corrected_es = data.get("corrected_es")
        en_reference = data.get("en_reference")

        if not all([project_id, chapter_id, es_idx is not None, original_es, corrected_es]):
            return jsonify({"error": "Missing required fields"}), 400
        es_idx = int(es_idx)
        if not _safe_id(project_id) or not _safe_id(chapter_id):
            return jsonify({"error": "Invalid ID"}), 400

        project_dir = _resolve_project_dir(project_id)

        if not project_dir.exists():
            return jsonify({"error": f"Project not found: {project_id}"}), 404

        # Before the alignment is patched, so the book's vocabulary does not
        # yet hold the sentence being saved.
        hits = _save_check_hits(project_dir, en_reference or "", original_es, corrected_es)
        model_prior = _save_check_model_prior(project_dir, chapter_id, original_es)

        # 1. Append to corrections.jsonl
        corrections_path = project_dir / "corrections.jsonl"
        correction_record = {
            "project_id": project_id,
            "chapter_id": chapter_id,
            "es_idx": es_idx,
            "original_es": original_es,
            "corrected_es": corrected_es,
            "en_reference": en_reference or "",
            "timestamp": datetime.now().isoformat(),
            "verified_by": _verified_by(data),
        }
        from_finding = _clean_from_finding(data.get("from_finding"))
        if from_finding:
            correction_record["from_finding"] = from_finding

        # Persist client-supplied chunk offsets so apply_to_chunk can target
        # the exact span the user edited, even when original_es has a "twin"
        # earlier in the chunk (e.g. a quoted version of the same line, or an
        # [IMAGE:...] caption whose alt text matches the body sentence).
        # Defensive: only persist if both are well-formed non-negative ints
        # (bool is a subclass of int — exclude it explicitly).
        chunk_offset_start = data.get("chunk_offset_start")
        chunk_offset_end = data.get("chunk_offset_end")
        if (
            isinstance(chunk_offset_start, int)
            and not isinstance(chunk_offset_start, bool)
            and isinstance(chunk_offset_end, int)
            and not isinstance(chunk_offset_end, bool)
            and 0 <= chunk_offset_start < chunk_offset_end
            and chunk_offset_end - chunk_offset_start == len(original_es)
        ):
            correction_record["chunk_offset_start"] = chunk_offset_start
            correction_record["chunk_offset_end"] = chunk_offset_end

        # Read alignment to get chunk_id for this es_idx
        align_path = project_dir / "alignments" / f"{chapter_id}.json"
        chunk_id = None
        if align_path.exists():
            with open(align_path, encoding="utf-8") as f:
                alignment = json.load(f)

            # Find the alignment record and get chunk_id
            for a in alignment.get("alignments", []):
                if a.get("es_idx") == es_idx:
                    chunk_id = a.get("chunk_id")
                    break

            # 2. Patch the alignment JSON in-place
            patched = False
            for a in alignment.get("alignments", []):
                if a.get("es_idx") == es_idx:
                    a["es"] = corrected_es
                    a["corrected"] = True
                    patched = True
                    break

            if patched:
                with open(align_path, "w", encoding="utf-8") as f:
                    json.dump(alignment, f, ensure_ascii=False, indent=2)

        correction_record["chunk_id"] = chunk_id or ""

        with open(corrections_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(correction_record, ensure_ascii=False) + "\n")

        response = {"saved": True, "chunk_id": chunk_id}
        check = _log_save_check(
            project_dir, chapter_id, es_idx, "reader",
            en_reference or "", original_es, corrected_es, hits,
        )
        if check:
            response["check"] = check
        check_job = _queue_model_check(
            project_dir, chapter_id, es_idx, "reader",
            en_reference or "", original_es, corrected_es, check, model_prior,
        )
        if check_job:
            response["check_job"] = check_job
        return jsonify(response)

    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Save-time check ──────────────────────────────────────────────────────────

def _alignment_rows(project_dir: Path, chapter_id: str) -> list[dict]:
    """A chapter's alignment rows, or ``[]`` when it has no readable alignment."""
    try:
        with open(project_dir / "alignments" / f"{chapter_id}.json", encoding="utf-8") as f:
            rows = json.load(f).get("alignments", [])
    except (OSError, json.JSONDecodeError):
        return []
    return [r for r in rows if isinstance(r, dict)]


def _save_check_settings() -> tuple[bool, frozenset]:
    """``(enabled, disabled rule ids)`` as ``app_config.json`` has them now."""
    from src import save_check
    from src.app_config import get_save_check_config

    return save_check.read_config(get_save_check_config())


def _save_check_hits(project_dir: Path, en: str, before: str, after: str) -> list[dict]:
    """Check a sentence about to be saved for an obvious slip.

    Call it before the write lands, while the book's vocabulary does not yet
    hold the new sentence. It never raises: a check that fails must not cost
    the translator a Save.
    """
    try:
        from src import save_check

        enabled, disabled_rules = _save_check_settings()
        if not enabled:
            return []
        return save_check.check_project_write(
            project_dir, en, before, after, disabled_rules=disabled_rules,
        )
    except Exception:
        app.logger.exception("save check failed")
        return []


def _log_save_check(
    project_dir: Path,
    chapter_id: str,
    es_idx,
    path: str,
    en: str,
    before: str,
    after: str,
    hits: list[dict],
) -> Optional[dict]:
    """Record the hits of a write that has landed; ``{"id", "hits"}`` or ``None``.

    ``hits`` are what this edit introduced. What an open warning on the same
    sentence flagged, and the edit left in place, is added to them.
    """
    try:
        from src import save_check

        enabled, disabled_rules = _save_check_settings()
        if not enabled:
            return None
        carried, carried_from = save_check.carried_hits(
            project_dir, chapter_id, before, after,
            ignored=load_project_ignored_terms(project_dir), disabled_rules=disabled_rules,
        )
        found = {(h["rule"], h["text"]) for h in hits}
        carried = [h for h in carried if (h["rule"], h["text"]) not in found]
        hits = hits + carried
        if not hits:
            return None
        lineage = {"carried_from": carried_from} if carried else {}
        warning_id = save_check.append_warning(
            project_dir, chapter_id=chapter_id, es_idx=es_idx, path=path,
            en=en, es_before=before, es_after=after, hits=hits, **lineage,
        )
        return {"id": warning_id, "hits": hits}
    except Exception:
        app.logger.exception("save check log failed")
        return None


def _save_check_model():
    """``(backend, disabled rule ids)`` for the model layer, or ``(None, ...)`` when it is off."""
    from src import save_check_model
    from src.app_config import get_save_check_config

    enabled, disabled_rules = _save_check_settings()
    if not enabled or save_check_model.RULE in disabled_rules:
        return None, disabled_rules
    config = save_check_model.read_model_config(get_save_check_config().get("model"))
    return save_check_model.backend_for(config), disabled_rules


def _save_check_model_prior(project_dir: Path, chapter_id: str, before: str) -> Optional[dict]:
    """The open warning on the text about to be edited, if the model raised it.

    Read before the write is logged: the rule layer's own warning for this Save
    stands in for the earlier one from then on.
    """
    try:
        from src import save_check, save_check_model

        if _save_check_model()[0] is None:
            return None
        prior = save_check.open_warning_on(project_dir, chapter_id, before)
        if prior and any(h.get("rule") == save_check_model.RULE for h in prior.get("hits", [])):
            return prior
    except Exception:
        app.logger.exception("save check model lookup failed")
    return None


def _queue_model_check(
    project_dir: Path,
    chapter_id: str,
    es_idx,
    path: str,
    en: str,
    before: str,
    after: str,
    check: Optional[dict],
    prior: Optional[dict],
) -> Optional[str]:
    """Hand a write that has landed to the model layer; the job's id, or ``None``.

    The model answers behind the Save and the reader asks for the outcome with
    the id. An edit that changed only punctuation is not sent, unless the
    sentence carried a model warning that would otherwise close unread.
    """
    try:
        from src import save_check_model

        backend, disabled_rules = _save_check_model()
        if backend is None or before == after:
            return None
        if save_check_model.punctuation_only(before, after) and prior is None:
            return None
        return save_check_model.jobs.submit(lambda: save_check_model.check_saved_write(
            backend, project_dir,
            chapter_id=chapter_id, es_idx=es_idx, path=path, en=en, before=before, after=after,
            rule_warning_id=(check or {}).get("id"), prior=prior,
            load_rows=lambda: _alignment_rows(project_dir, chapter_id),
            ignored=load_project_ignored_terms(project_dir), disabled_rules=disabled_rules,
        ))
    except Exception:
        app.logger.exception("save check model queue failed")
        return None


@app.route("/api/save-check/job/<job_id>")
def get_save_check_job(job_id):
    """Wait a few seconds for the model's verdict on one Save.

    ``flagged`` means a warning was logged; the reader then re-reads the
    chapter's warnings. ``done`` false means the model has not answered yet.
    """
    from src import save_check_model

    if not _safe_id(job_id):
        return jsonify({"error": "Invalid ID"}), 400
    done, result = save_check_model.jobs.wait(job_id, timeout=10)
    return jsonify({"done": done, "flagged": bool(result)})


@app.route("/api/save-check/reason/<project_id>/<warning_id>")
def get_save_check_reason(project_id, warning_id):
    """The model's one-line reason for a warning it raised, asked for once and kept."""
    from src import save_check_model

    if not _safe_id(project_id) or not _safe_id(warning_id):
        return jsonify({"error": "Invalid ID"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": f"Project not found: {project_id}"}), 404
    try:
        reason = save_check_model.reason_for(_save_check_model()[0], project_dir, warning_id)
    except Exception:
        app.logger.exception("save check reason failed")
        reason = ""
    if reason is None:
        return jsonify({"error": "Unknown warning"}), 404
    return jsonify({"reason": reason})


@app.route("/api/save-checks/<project_id>/<chapter>")
def get_save_checks(project_id, chapter):
    """Return the save-check warnings a chapter should still show.

    A warning is matched to its sentence by text, not by the ``es_idx`` it was
    saved under, so it follows a realign and closes once the slip is edited out.
    None are shown while the check is switched off, nor a hit of a disabled rule.
    """
    from src import save_check

    if not _safe_id(project_id) or not _safe_id(chapter):
        return jsonify({"error": "Invalid ID"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": f"Project not found: {project_id}"}), 404
    enabled, disabled_rules = _save_check_settings()
    if not enabled:
        return jsonify({"warnings": []})
    warnings = save_check.open_warnings(
        project_dir, chapter, _alignment_rows(project_dir, chapter),
        load_project_ignored_terms(project_dir), disabled_rules,
    )
    # The reader asks for this on every chapter load, which is the moment to
    # pay for the dictionaries and the book's vocabulary (about 0.6 s cold),
    # so that the first Save does not.
    threading.Thread(target=_warm_save_check, args=(project_dir,), daemon=True).start()
    return jsonify({"warnings": warnings})


def _warm_save_check(project_dir: Path) -> None:
    try:
        from src import save_check

        save_check.default_speller()
        save_check.book_vocabulary.counts(project_dir)
    except Exception:
        app.logger.exception("save check warm-up failed")


@app.route("/api/save-check/dismiss", methods=["POST"])
def dismiss_save_check():
    """Close a save-check warning: dismiss it, or put its word on the ignore list.

    ``ignore_term`` writes the same ``ignored_terms.json`` the Review stage
    reads, so the word stops warning on later Saves and its chunk-level
    dictionary finding goes with it.
    """
    from src import save_check

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict) or any(
        data.get(key) is not None and not isinstance(data.get(key), str)
        for key in ("project_id", "id", "action", "term")
    ):
        return jsonify({"error": "Invalid request"}), 400
    project_id = (data.get("project_id") or "").strip()
    warning_id = (data.get("id") or "").strip()
    action = (data.get("action") or "dismiss").strip()
    term = (data.get("term") or "").strip()

    if not _safe_id(project_id) or not _safe_id(warning_id):
        return jsonify({"error": "Invalid ID"}), 400
    if action not in ("dismiss", "ignore_term"):
        return jsonify({"error": "action must be dismiss or ignore_term"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": f"Project not found: {project_id}"}), 404

    warnings, _ = save_check.load_log(project_dir)
    warning = next((w for w in warnings if w.get("id") == warning_id), None)
    if warning is None:
        return jsonify({"error": "Unknown warning"}), 404

    if action == "dismiss":
        save_check.append_outcome(project_dir, warning_id, "dismissed")
        return jsonify({"ok": True})

    spelt = [h.get("text") for h in warning.get("hits", []) if h.get("rule") == "spelling"]
    if term not in spelt:
        return jsonify({"error": "term is not a spelling hit of this warning"}), 400
    _, err = _add_ignored_term(project_dir, term, "dictionary", added_from="save-check")
    if err:
        return err
    # The ignore list is what hides the word. The warning itself is closed
    # only once nothing else it flagged is left standing.
    ignored = load_project_ignored_terms(project_dir)
    left = [
        h for h in warning.get("hits", [])
        if not (h.get("rule") == "spelling" and ignored is not None
                and ignored.matches("dictionary", h.get("text")))
    ]
    if not left:
        save_check.append_outcome(project_dir, warning_id, "ignored", term=term)
    return jsonify({"ok": True})


# Wire-protocol sentinel for pre-multi records that have no sub_id on disk.
# GET emits it so the client can edit/delete; POST/DELETE map it back to the
# (es_idx, None) storage slot without rewriting historical rows.
_LEGACY_SUB_ID = "legacy"
_SUB_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _ann_storage_sub_id(sub_id):
    """Map a wire/API sub_id to the storage key (None = legacy single-slot)."""
    if sub_id is None or sub_id == "" or sub_id == _LEGACY_SUB_ID:
        return None
    return sub_id


def _ann_for_wire(ann: dict, anchored: Optional[bool] = None) -> dict:
    """Copy a stored annotation, giving legacy rows a round-trippable sub_id.

    ``anchored`` (when supplied) says whether the record's ``es_idx`` still
    names a sentence the reader renders. It is not stored — it is recomputed
    per request against the current alignment.
    """
    out = dict(ann)
    if _ann_storage_sub_id(out.get("sub_id")) is None:
        out["sub_id"] = _LEGACY_SUB_ID
    if anchored is not None:
        out["anchored"] = anchored
    return out


def _as_es_idx(value) -> Optional[int]:
    """Coerce a stored/alignment ``es_idx`` to int; ``None`` if it isn't one.

    jsonl can carry a string ``"1"`` while alignment JSON carries ``1``. Membership
    without this is false, so the note is reported unanchored *and* still paints
    on the live sentence (JS object keys stringify).
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _live_es_indices(project_dir: Path, chapter_id: str) -> Optional[set]:
    """The ``es_idx`` values the reader actually renders for a chapter.

    Built *after* the same ``[IMAGE:…]`` filter :func:`_enrich_alignment`
    applies (see the alignment route), because an annotation parked on an image
    row would otherwise report as anchored and still render nowhere. Returns
    ``None`` when there is no readable alignment — nothing can be disproved, so
    callers should treat every record as anchored rather than invent orphans.
    """
    align_path = project_dir / "alignments" / f"{chapter_id}.json"
    if not align_path.exists():
        return None
    try:
        with open(align_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    live = set()
    for a in data.get("alignments", []):
        if not isinstance(a, dict):
            continue
        idx = _as_es_idx(a.get("es_idx"))
        if idx is None:
            continue
        if _IMAGE_PLACEHOLDER_RE.fullmatch((a.get("es") or "").strip()):
            continue
        live.add(idx)
    return live


def _load_annotations(project_dir: Path, chapter_id: str) -> dict[int, list[dict]]:
    """Load annotations for a chapter, grouped by es_idx.

    Keyed by ``(es_idx, sub_id)`` with append-only tombstone / latest-wins
    semantics, so several annotations can share one aligned sentence.
    Hand-authored legacy records without a ``sub_id`` collapse to the
    ``(es_idx, None)`` slot — one per sentence, exactly as before. Within each
    sentence, records are ordered oldest→newest by ``(timestamp, sub_id)``.
    Returns ``{es_idx: [records]}`` (storage shape; use ``_ann_for_wire`` for APIs).
    """
    annotations_path = project_dir / "annotations.jsonl"
    if not annotations_path.exists():
        return {}

    by_key: dict[tuple, dict] = {}
    for line in annotations_path.read_text(encoding="utf-8").strip().split("\n"):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if record.get("chapter_id") != chapter_id:
            continue
        es_idx = record.get("es_idx")
        key = (es_idx, _ann_storage_sub_id(record.get("sub_id")))
        if record.get("removed"):
            by_key.pop(key, None)
        elif es_idx is not None:
            by_key[key] = record

    grouped: dict[int, list[dict]] = {}
    # Sort globally by (timestamp, sub_id) so each per-sentence list is oldest→newest.
    for (es_idx, _sub), rec in sorted(
        by_key.items(), key=lambda kv: (str(kv[1].get("timestamp", "")), str(kv[0][1]))
    ):
        grouped.setdefault(es_idx, []).append(rec)
    return grouped


def _load_annotation_counts(project_dir: Path) -> dict[str, int]:
    """Return the number of sentences with >=1 active annotation, per chapter_id.

    Keyed by ``(es_idx, sub_id)`` so a per-sub_id tombstone doesn't clear a whole
    sentence; counts distinct ``es_idx`` that still carry a live annotation, which
    preserves the existing "sentences annotated" badge meaning under multiples.
    """
    annotations_path = project_dir / "annotations.jsonl"
    if not annotations_path.exists():
        return {}

    by_chapter: dict[str, dict[tuple, dict]] = {}
    for line in annotations_path.read_text(encoding="utf-8").strip().split("\n"):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        ch = record.get("chapter_id", "")
        if not ch:
            continue
        ch_map = by_chapter.setdefault(ch, {})
        key = (record.get("es_idx"), _ann_storage_sub_id(record.get("sub_id")))
        if record.get("removed"):
            ch_map.pop(key, None)
        elif record.get("es_idx") is not None:
            ch_map[key] = record
    return {ch: len({k[0] for k in m}) for ch, m in by_chapter.items()}


@app.route("/api/annotations/<project_id>/<chapter>")
def get_annotations(project_id, chapter):
    """Return annotations for a chapter.

    Every record carries ``anchored``: whether its ``es_idx`` still resolves to
    a rendered sentence. A ``false`` here is the reader's only way to find a
    note whose sentence has since been renumbered or removed — the sentence
    list can't surface it, so the end-of-chapter overflow bin does, and that is
    also the only path by which such a note can be copied or deleted again.

    ``fav_id`` and ``favorite`` come along so the sheet can render a heart
    without composing an id of its own. It is :func:`store.target_key`, the same
    identity :func:`_annotation_item` hands ``/recommendations``, so a note
    hearted here is the note that screen shows hearted.
    """
    from src.annotations import store

    if not _safe_id(project_id) or not _safe_id(chapter):
        return jsonify({"error": "Invalid ID"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": f"Project not found: {project_id}"}), 404

    live = _live_es_indices(project_dir, chapter)
    annotations = _load_annotations(project_dir, chapter)
    favorites = favorites_store.load_favorites(project_dir)
    flat = []
    for lst in annotations.values():
        for ann in lst:
            row = _ann_for_wire(
                ann, anchored=(live is None or _as_es_idx(ann.get("es_idx")) in live)
            )
            fav_id = favorites_store.annotation_id(store.target_key(ann))
            row["fav_id"] = fav_id
            row["favorite"] = fav_id is not None and fav_id in favorites
            flat.append(row)
    return jsonify({"annotations": flat})


@app.route("/api/annotation", methods=["POST"])
def save_annotation():
    """Create or update a sentence-level annotation."""
    try:
        data = request.json
        project_id = data.get("project_id")
        chapter_id = data.get("chapter_id")
        es_idx = data.get("es_idx")
        ann_type = data.get("type", "flag")
        content = data.get("content", "")
        sub_id = data.get("sub_id")
        _allowed_ann_types = {"word_choice", "inconsistency", "footnote", "flag"}
        if ann_type not in _allowed_ann_types:
            ann_type = "flag"

        if not all([project_id, chapter_id, es_idx is not None]):
            return jsonify({"error": "Missing required fields"}), 400
        if not _safe_id(project_id) or not _safe_id(chapter_id):
            return jsonify({"error": "Invalid ID"}), 400

        project_dir = _resolve_project_dir(project_id)
        if not project_dir.exists():
            return jsonify({"error": f"Project not found: {project_id}"}), 404

        # Edit reuses the client's sub_id (safe charset for DOM data-attrs).
        # "legacy" addresses the pre-multi (es_idx, None) slot without minting.
        # No sub_id → create with a fresh "u…" id (clear of imported "gb…" ids).
        # Invalid sub_id → 400 (do not silently remint; that would fork a duplicate).
        if sub_id == _LEGACY_SUB_ID or sub_id is None or sub_id == "":
            storage_sub = None if sub_id == _LEGACY_SUB_ID else ("u" + secrets.token_hex(4))
        elif not _SUB_ID_RE.fullmatch(str(sub_id)):
            return jsonify({"error": "Invalid sub_id"}), 400
        else:
            storage_sub = str(sub_id)
        wire_sub = _LEGACY_SUB_ID if storage_sub is None else storage_sub

        record = {
            "project_id": project_id,
            "chapter_id": chapter_id,
            "es_idx": es_idx,
            "type": ann_type,
            "content": content or "",
            "timestamp": datetime.now().isoformat(),
            "verified_by": _verified_by(data),
        }
        if storage_sub is not None:
            record["sub_id"] = storage_sub

        # Snapshot the sentence as it read when the note was made. es_idx is a
        # position, not an identity — if realign drops the row, the overflow
        # bin still has this excerpt for Find-in-book.
        try:
            es_text = _load_alignment_es_map(project_dir, chapter_id).get(int(es_idx))
        except (TypeError, ValueError):
            es_text = None
        if es_text:
            record["es_text"] = es_text

        annotations_path = project_dir / "annotations.jsonl"
        with open(annotations_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

        # The heart's id comes back with the new note so the sheet can offer one
        # immediately, rather than composing an identity of its own or waiting
        # for a reload. Same key as `get_annotations` and `_annotation_item`.
        from src.annotations import store

        return jsonify({
            "saved": True,
            "sub_id": wire_sub,
            "fav_id": favorites_store.annotation_id(store.target_key(record)),
        })

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/annotation", methods=["DELETE"])
def remove_annotation():
    """Remove an annotation by marking it as removed."""
    try:
        data = request.json
        project_id = data.get("project_id")
        chapter_id = data.get("chapter_id")
        es_idx = data.get("es_idx")
        sub_id = data.get("sub_id")

        if not all([project_id, chapter_id, es_idx is not None]):
            return jsonify({"error": "Missing required fields"}), 400
        if not _safe_id(project_id) or not _safe_id(chapter_id):
            return jsonify({"error": "Invalid ID"}), 400

        project_dir = _resolve_project_dir(project_id)
        if not project_dir.exists():
            return jsonify({"error": f"Project not found: {project_id}"}), 404

        # Tombstone the exact (es_idx, sub_id) key. Missing/"legacy" removes the
        # (es_idx, None) slot. Same charset constraint as POST.
        if sub_id is not None and sub_id != "" and sub_id != _LEGACY_SUB_ID:
            if not _SUB_ID_RE.fullmatch(str(sub_id)):
                return jsonify({"error": "Invalid sub_id"}), 400
            storage_sub = str(sub_id)
        else:
            storage_sub = None
        record = {
            "project_id": project_id,
            "chapter_id": chapter_id,
            "es_idx": es_idx,
            "removed": True,
            "timestamp": datetime.now().isoformat(),
        }
        if storage_sub is not None:
            record["sub_id"] = storage_sub

        annotations_path = project_dir / "annotations.jsonl"
        with open(annotations_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

        return jsonify({"removed": True})

    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _load_reviewed(project_dir: Path) -> dict:
    """Load reviewed.json → {chapter_id: timestamp}."""
    p = project_dir / "reviewed.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {}


@app.route("/api/reviewed/<project_id>/<chapter>", methods=["GET"])
def get_reviewed(project_id, chapter):
    """Check if a chapter is reviewed."""
    if not _safe_id(project_id) or not _safe_id(chapter):
        return jsonify({"error": "Invalid ID"}), 400
    project_dir = _resolve_project_dir(project_id)
    reviewed = _load_reviewed(project_dir)
    return jsonify({"reviewed": chapter in reviewed})


@app.route("/api/reviewed/<project_id>/<chapter>", methods=["POST"])
def mark_reviewed(project_id, chapter):
    """Mark a chapter as reviewed."""
    if not _safe_id(project_id) or not _safe_id(chapter):
        return jsonify({"error": "Invalid ID"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    reviewed = _load_reviewed(project_dir)
    reviewed[chapter] = datetime.now().isoformat()
    (project_dir / "reviewed.json").write_text(
        json.dumps(reviewed, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return jsonify({"marked": True})


@app.route("/api/reviewed/<project_id>/<chapter>", methods=["DELETE"])
def unmark_reviewed(project_id, chapter):
    """Unmark a chapter as reviewed."""
    if not _safe_id(project_id) or not _safe_id(chapter):
        return jsonify({"error": "Invalid ID"}), 400
    project_dir = _resolve_project_dir(project_id)
    reviewed = _load_reviewed(project_dir)
    reviewed.pop(chapter, None)
    (project_dir / "reviewed.json").write_text(
        json.dumps(reviewed, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return jsonify({"unmarked": True})


# How much of the sentence a bookmark keeps. The same 60 characters the
# recommendations deep link carries in `?anchor=` (search carries 80).
_BOOKMARK_ANCHOR_CHARS = 60


def _load_bookmark(project_dir: Path) -> Optional[dict]:
    """Load bookmark.json → the book's one bookmark, or ``None``.

    ``{"chapter_id", "es_idx", "anchor", "timestamp"}``. ``es_idx`` is a
    position and a realign renumbers it, so ``anchor`` — the sentence's opening
    text — is what finds the sentence again; the number is the fallback when
    the text is gone too.

    ``None`` as well when the chapter it names has no alignment any more: a
    re-split can retire a chapter id, and a bookmark into one is a dead link.
    """
    p = project_dir / "bookmark.json"
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    chapter_id = data.get("chapter_id")
    es_idx = data.get("es_idx")
    if not isinstance(chapter_id, str) or not _safe_id(chapter_id):
        return None
    if isinstance(es_idx, bool) or not isinstance(es_idx, int):
        return None
    if not (project_dir / "alignments" / f"{chapter_id}.json").exists():
        return None
    anchor = data.get("anchor")
    return {
        "chapter_id": chapter_id,
        "es_idx": es_idx,
        "anchor": anchor if isinstance(anchor, str) else "",
        "timestamp": data.get("timestamp"),
    }


@app.route("/api/bookmark/<project_id>", methods=["GET"])
def get_bookmark(project_id):
    """The book's bookmark, or null."""
    if not _safe_id(project_id):
        return jsonify({"error": "Invalid ID"}), 400
    return jsonify({"bookmark": _load_bookmark(_resolve_project_dir(project_id))})


@app.route("/api/bookmark/<project_id>", methods=["POST"])
def set_bookmark(project_id):
    """Bookmark one sentence. A book has one bookmark, so this replaces it.

    Body: ``{"chapter_id": ..., "es_idx": ..., "anchor": "<sentence opening>"}``.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Invalid ID"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.is_dir():
        return jsonify({"error": "Project not found"}), 404

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    chapter_id = data.get("chapter_id")
    es_idx = data.get("es_idx")
    anchor = data.get("anchor", "")
    if not isinstance(chapter_id, str) or not _safe_id(chapter_id):
        return jsonify({"error": "Invalid chapter_id"}), 400
    if isinstance(es_idx, bool) or not isinstance(es_idx, int) or es_idx < 0:
        return jsonify({"error": "es_idx must be a non-negative integer"}), 400
    if not isinstance(anchor, str):
        return jsonify({"error": "anchor must be a string"}), 400
    if not (project_dir / "alignments" / f"{chapter_id}.json").exists():
        return jsonify({"error": "Chapter not found"}), 404

    bookmark = {
        "chapter_id": chapter_id,
        "es_idx": es_idx,
        "anchor": anchor[:_BOOKMARK_ANCHOR_CHARS],
        "timestamp": datetime.now().isoformat(),
    }
    (project_dir / "bookmark.json").write_text(
        json.dumps(bookmark, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return jsonify({"ok": True, "bookmark": bookmark})


@app.route("/api/bookmark/<project_id>", methods=["DELETE"])
def clear_bookmark(project_id):
    """Clear the book's bookmark. Clearing one that is not there is fine."""
    if not _safe_id(project_id):
        return jsonify({"error": "Invalid ID"}), 400
    (_resolve_project_dir(project_id) / "bookmark.json").unlink(missing_ok=True)
    return jsonify({"ok": True})


@app.route("/api/apply-corrections/<project_id>", methods=["POST"])
def apply_corrections(project_id):
    """Apply pending corrections: patch chunks, recombine, realign."""
    if not _safe_id(project_id):
        return jsonify({"error": "Invalid ID"}), 400

    project_dir = _resolve_project_dir(project_id)
    corrections_path = project_dir / "corrections.jsonl"
    if not corrections_path.exists():
        return jsonify({"error": "No corrections to apply"}), 404

    try:
        import time

        from scripts.apply_corrections import (
            apply_to_chunk,
            dedupe_corrections,
            group_by_chunk,
            load_corrections,
            realign_chapter,
            recombine_chapter,
        )
        from src.corrections_apply import (
            drain_corrections,
            safe_chunk_id,
            stamp_status,
        )
        from src.utils.file_io import load_chunk, save_chunk

        raw_corrections = load_corrections(project_dir)
        if not raw_corrections:
            return jsonify({"error": "No corrections found"}), 404

        # Collapse duplicates before grouping. Without this, two identical
        # corrections (e.g. an over-eager double Save) leave corrections.jsonl
        # pinned forever: the first pass mutates the chunk so the duplicate's
        # original_es no longer matches, total_applied never reaches
        # len(corrections), and the unlink at the bottom is skipped.
        corrections = dedupe_corrections(raw_corrections)

        by_chunk = group_by_chunk(corrections)

        affected_chapters = set()
        total_applied = 0
        log = []
        unapplied: list[dict] = []

        # 1. Patch chunks
        for chunk_id, chunk_corrections in sorted(by_chunk.items()):
            if not safe_chunk_id(chunk_id):
                log.append(f"{chunk_id}: skipped (unsafe chunk id)")
                unapplied.extend(chunk_corrections)
                continue

            chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
            if not chunk_path.exists():
                log.append(f"{chunk_id}: skipped (not found)")
                unapplied.extend(chunk_corrections)
                continue

            chunk = load_chunk(chunk_path)
            updated_chunk, applied, applied_indices = apply_to_chunk(chunk, chunk_corrections)

            if applied > 0:
                # Only a chunk that actually moved needs its chapter
                # recombined and realigned. "0 applied, N still stuck" is a
                # steady state now, and realign loads the alignment model.
                affected_chapters.add(chunk_id.rsplit("_chunk_", 1)[0])
                save_chunk(updated_chunk, chunk_path)

            done = set(applied_indices)
            unapplied.extend(
                corr for i, corr in enumerate(chunk_corrections) if i not in done
            )

            total_applied += applied
            log.append(f"{chunk_id}: {applied}/{len(chunk_corrections)}")

        # group_by_chunk drops rows with a falsy chunk_id -- save_correction
        # writes chunk_id "" whenever the alignment lookup misses. They never
        # reach the loop above, so without this they would be drained as if
        # they had applied.
        unapplied.extend(c for c in corrections if c.get("chunk_id") not in by_chunk)

        # 2. Recombine affected chapters
        for chapter_id in sorted(affected_chapters):
            recombine_chapter(project_dir, chapter_id)

        # 3. Realign affected chapters
        for chapter_id in sorted(affected_chapters):
            realign_chapter(project_dir, chapter_id)

        # 4. Archive corrections — write the full pre-dedupe list so
        # corrections_applied.jsonl keeps a complete record of every Save, each
        # row stamped with whether it actually landed. A row dropped by
        # dedupe_corrections inherits the status of the twin that survived it.
        archive_path = project_dir / "corrections_applied.jsonl"
        applied_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(archive_path, "a", encoding="utf-8") as f:
            for corr in stamp_status(raw_corrections, corrections, unapplied):
                f.write(json.dumps(
                    {**corr, "applied_at": applied_at},
                    ensure_ascii=False,
                ) + "\n")

        # 5. Drain per-record, not all-or-nothing. Corrections that landed leave
        # the queue even when a sibling could not be matched; otherwise one
        # unresolvable row keeps the reader's pending banner up forever and
        # every later Apply re-archives the whole queue.
        still_pending = drain_corrections(project_dir, unapplied)

        return jsonify({
            "applied": total_applied,
            "total": len(corrections),
            "pending": still_pending,
            "unapplied": [
                {
                    "chapter_id": c.get("chapter_id"),
                    "chunk_id": c.get("chunk_id"),
                    "es_idx": c.get("es_idx"),
                    "original_es": c.get("original_es"),
                }
                for c in unapplied
            ],
            "chapters": sorted(affected_chapters),
            "log": log,
        })

    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ============================================================================
# Dashboard routes — unified project workflow
# ============================================================================


def _get_project_status(project_id: str) -> dict:
    """Scan filesystem to derive full project status."""
    project_dir = _resolve_project_dir(project_id)

    status = {
        "project_id": project_id,
        "has_source": False,
        "source_words": 0,
        "source_size": 0,
        "source_preview": "",
        "chapter_count": 0,
        "chapters": [],
        "total_chunks": 0,
        "translated_chunks": 0,
        "has_style_guide": False,
        "style_guide_content": None,
        "light_style_guide_content": None,
        "glossary_count": 0,
        "has_address_map": False,
        "address_map": None,
        "alignment_count": 0,
    }

    # Source
    source_path = project_dir / "source.txt"
    if source_path.exists():
        status["has_source"] = True
        status["source_size"] = source_path.stat().st_size
        text = source_path.read_text(encoding="utf-8")
        status["source_words"] = len(text.split())
        status["source_preview"] = text[:500]

    # Gutenberg metadata (for provenance + Stage 2 auto-populate)
    config = _load_project_config(project_id)
    status["gutenberg_url"] = config.get("gutenberg_url")
    status["suggested_split_pattern"] = config.get("suggested_split_pattern")
    # Existence only: a broken sidecar should still skip the regex suggestion
    # so Preview stays on `auto` and can warn.
    status["has_heading_outline"] = (project_dir / "headings.json").exists()
    # Persisted chunking parameters (Stage 3 form remembers what the user
    # last successfully chunked with). May be absent for new projects.
    # Backfill the Advanced ratios so the GUI always has them, even for
    # projects chunked before per-chapter tuning existed.
    cc = config.get("chunking_config")
    if cc:
        changed = not ("min_ratio" in cc and "max_ratio" in cc)
        cc.setdefault("min_ratio", 0.25)
        cc.setdefault("max_ratio", 1.5)
        if changed:
            config["chunking_config"] = cc
            try:
                _save_project_config(project_id, config)
            except Exception as e:
                app.logger.warning("Failed to persist ratio backfill for %s: %s", project_id, e)
    status["chunking_config"] = cc or None
    # Sparse per-chapter overrides ({chapter_id: {target_size, ...}}). Used
    # below to surface each chapter's chunk_target_override (null if none).
    chapter_chunking = config.get("chapter_chunking") or {}

    # Image status: count placeholders in source.txt vs files on disk so the
    # dashboard can warn when the Gutenberg ingester failed to fetch some images.
    status["images_expected"] = 0
    status["images_present"] = 0
    status["images_missing"] = []
    if status["has_source"]:
        try:
            import importlib.util as _ilu
            _spec = _ilu.spec_from_file_location(
                "fetch_missing_images",
                Path(__file__).parent.parent / "scripts" / "fetch_missing_images.py",
            )
            _fmi = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_fmi)
            placeholders = _fmi.extract_placeholders(source_path)
            missing = _fmi.list_missing_images(project_dir)
            status["images_expected"] = len(placeholders)
            status["images_present"] = len(placeholders) - len(missing)
            status["images_missing"] = missing
        except Exception:
            pass

    # Style guide
    style_path = project_dir / "style.json"
    if style_path.exists():
        status["has_style_guide"] = True
        try:
            sg = load_style_guide(style_path)
            status["style_guide_content"] = sg.content
            status["light_style_guide_content"] = sg.light_content
        except Exception:
            pass

    # Glossary
    glossary_path = project_dir / "glossary.json"
    if glossary_path.exists():
        try:
            g = load_glossary(glossary_path)
            status["glossary_count"] = len(g.terms)
        except Exception:
            pass

    # Address map. Read-only on the dashboard: it is authored through
    # `harness.py address-map`, and this is the first surface that shows it at
    # all. Ships with the style guide because the map feeds that guide's FORMS
    # OF ADDRESS section.
    address_map_path = project_dir / "address_map.json"
    if address_map_path.exists():
        try:
            am = load_address_map(address_map_path)
            status["has_address_map"] = True
            status["address_map"] = {
                "pairs": [_address_pair_row(p) for p in am.pairs],
                "global_rules": am.global_rules or "",
                "summary": am.style_guide_summary or "",
                "updated_at": am.updated_at.isoformat() if am.updated_at else None,
            }
        except Exception:
            # Present but unreadable is not the same as absent. Falling through
            # to the absent case makes the dashboard print the `address-map
            # prepare` command, which overwrites the broken-but-present file.
            status["address_map_unreadable"] = True

    # Chapters + chunks
    chapters_dir = project_dir / "chapters"
    chunks_dir = project_dir / "chunks"
    align_dir = project_dir / "alignments"

    # Load active annotation counts in one pass. Uses the same dedup/tombstone
    # logic as _load_annotations so Review tab counts match the reader.
    annotation_counts = _load_annotation_counts(project_dir)

    # Reviewed chapters
    reviewed_chapters = set()
    reviewed_path = project_dir / "reviewed.json"
    if reviewed_path.exists():
        try:
            with open(reviewed_path, "r", encoding="utf-8") as f:
                reviewed_chapters = set(json.load(f))
        except Exception:
            pass

    # Build chunk index: chapter_id -> {total, translated}
    chunk_index = {}
    if chunks_dir.exists():
        for cf in sorted(chunks_dir.glob("*_chunk_*.json")):
            try:
                with open(cf, "r", encoding="utf-8") as f:
                    cdata = json.load(f)
                chapter_id = cdata.get("chapter_id", "")
                if chapter_id not in chunk_index:
                    chunk_index[chapter_id] = {"total": 0, "translated": 0}
                chunk_index[chapter_id]["total"] += 1
                status["total_chunks"] += 1
                if cdata.get("translated_text"):
                    chunk_index[chapter_id]["translated"] += 1
                    status["translated_chunks"] += 1
            except (json.JSONDecodeError, OSError):
                pass

    manifest_by_id = _load_chapter_manifest_for_project(project_id)

    if chapters_dir.exists():
        for ch_file in sorted(chapters_dir.glob("chapter_*.txt")):
            ch_id = ch_file.stem
            # Prefer chunks/ source_text so post-Stage-6 projects report
            # English word counts and previews instead of the translated
            # text that combine wrote back over chapters/.
            text, _mtime, _source_kind = load_chapter_source_text(project_dir, ch_id)
            if not text:
                text = ch_file.read_text(encoding="utf-8")
            words = len(text.split())
            chunk_info = chunk_index.get(ch_id, {"total": 0, "translated": 0})

            # Alignment info
            has_alignment = (align_dir / f"{ch_id}.json").exists() if align_dir.exists() else False
            alignment_confidence = None
            if has_alignment:
                status["alignment_count"] += 1
                try:
                    with open(align_dir / f"{ch_id}.json", "r", encoding="utf-8") as f:
                        adata = json.load(f)
                    scores = [p.get("similarity", 1.0) for p in adata.get("alignments", [])]
                    alignment_confidence = round(sum(scores) / len(scores) * 100) if scores else None
                except Exception:
                    pass

            active_count = annotation_counts.get(ch_id, 0)

            entry = manifest_by_id.get(ch_id) or {}
            ch_override = chapter_chunking.get(ch_id) or {}
            status["chapters"].append({
                "id": ch_id,
                "name": ch_id.replace("_", " ").title(),
                "words": words,
                "preview": text[:200],
                "chunk_count": chunk_info["total"],
                "translated_count": chunk_info["translated"],
                "has_alignment": has_alignment,
                "alignment_confidence": alignment_confidence,
                "annotation_count": active_count,
                "reviewed": ch_id in reviewed_chapters,
                "kind": entry.get("kind", "chapter"),
                "label": entry.get("label"),
                "chunk_target_override": ch_override.get("target_size"),
            })

    status["chapter_count"] = len(status["chapters"])
    return status


# ── Reader: remove-text flow ──────────────────────────────────────────────────


def _find_substring_normalized(haystack: str, needle: str) -> Optional[tuple[int, int]]:
    """Locate ``needle`` inside ``haystack`` ignoring whitespace differences.

    Returns ``(start, end)`` in original ``haystack`` indices, or ``None``.
    """
    idx = haystack.find(needle)
    if idx >= 0:
        return idx, idx + len(needle)
    norm_h, idx_map = _norm_whitespace_with_map(haystack)
    norm_n_full, _ = _norm_whitespace_with_map(needle)
    norm_n = norm_n_full.strip()
    if not norm_n:
        return None
    n_idx = norm_h.find(norm_n)
    if n_idx < 0:
        return None
    n_end = n_idx + len(norm_n)
    if n_idx >= len(idx_map) or n_end - 1 >= len(idx_map):
        return None
    return idx_map[n_idx], idx_map[n_end - 1] + 1


@app.route(
    "/api/removal-context/<project_id>/<chapter_id>/<int:es_idx>",
    methods=["GET"],
)
def removal_context(project_id, chapter_id, es_idx):
    """Return the chunk text + suggested highlight ranges to seed the
    reader's removal modal.
    """
    if not _safe_id(project_id) or not _safe_id(chapter_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    align_path = project_dir / "alignments" / f"{chapter_id}.json"
    if not align_path.exists():
        return jsonify({"error": "Alignment not found"}), 404

    try:
        with open(align_path, encoding="utf-8") as f:
            align_data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        return jsonify({"error": f"Failed to read alignment: {e}"}), 500

    record = next(
        (a for a in align_data.get("alignments", [])
         if a.get("es_idx") == es_idx),
        None,
    )
    if record is None:
        return jsonify({"error": f"No alignment record for es_idx={es_idx}"}), 404

    chunk_id = record.get("chunk_id")
    if not chunk_id or not _safe_id(chunk_id):
        return jsonify({"error": "Alignment record missing chunk_id"}), 500

    chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
    if not chunk_path.exists():
        return jsonify({"error": f"Chunk not found: {chunk_id}"}), 404

    try:
        chunk = load_chunk(chunk_path)
    except Exception as e:
        return jsonify({"error": f"Failed to load chunk: {e}"}), 500

    es_full = chunk.translated_text or ""
    en_full = chunk.source_text or ""

    es_match = _find_substring_normalized(es_full, record.get("es") or "")
    en_match = _find_substring_normalized(en_full, record.get("en") or "")

    try:
        chunk_mtime = chunk_path.stat().st_mtime
    except OSError:
        chunk_mtime = 0.0
    try:
        align_mtime = align_path.stat().st_mtime
    except OSError:
        align_mtime = 0.0

    return jsonify({
        "chunk_id": chunk_id,
        "chunk_mtime": chunk_mtime,
        "alignment_mtime": align_mtime,
        "es_full": es_full,
        "en_full": en_full,
        "es_suggested": (
            {"start": es_match[0], "end": es_match[1]} if es_match else None
        ),
        "en_suggested": (
            {"start": en_match[0], "end": en_match[1]} if en_match else None
        ),
        "image_token_ranges_es": _image_token_ranges(es_full),
        "image_token_ranges_en": _image_token_ranges(en_full),
    })


@app.route("/api/remove-text", methods=["POST"])
def remove_text():
    """Remove a substring from both source_text and translated_text of a
    chunk, then recombine + realign the chapter.
    """
    data = request.json or {}
    project_id = (data.get("project_id") or "").strip()
    chapter_id = (data.get("chapter_id") or "").strip()
    chunk_id = (data.get("chunk_id") or "").strip()
    es_remove = data.get("es_remove") or ""
    en_remove = data.get("en_remove") or ""
    es_remove_start = data.get("es_remove_start")
    en_remove_start = data.get("en_remove_start")
    expected_chunk_mtime = data.get("expected_chunk_mtime")

    def _coerce_hint(v):
        try:
            return int(v) if v is not None else None
        except (TypeError, ValueError):
            return None
    es_hint = _coerce_hint(es_remove_start)
    en_hint = _coerce_hint(en_remove_start)

    if not (
        _safe_id(project_id) and _safe_id(chapter_id) and _safe_id(chunk_id)
    ):
        return jsonify({"error": "Bad request"}), 400
    if not es_remove and not en_remove:
        return jsonify({"error": "No text provided to remove"}), 400

    if _chapter_id_from_chunk_id(chunk_id) != chapter_id:
        return jsonify({"error": "chunk_id does not belong to chapter_id"}), 400

    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
    if not chunk_path.exists():
        return jsonify({"error": "Chunk not found"}), 404

    # Concurrency check
    try:
        current_mtime = chunk_path.stat().st_mtime
    except OSError as e:
        return jsonify({"error": f"Cannot stat chunk file: {e}"}), 500
    if expected_chunk_mtime is not None:
        try:
            if abs(float(expected_chunk_mtime) - current_mtime) > 1e-6:
                return jsonify({
                    "error": (
                        "Chunk was modified by another process. "
                        "Reload and try again."
                    ),
                }), 409
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid expected_chunk_mtime"}), 400

    try:
        chunk = load_chunk(chunk_path)
    except Exception as e:
        return jsonify({"error": f"Failed to load chunk: {e}"}), 500

    old_es = chunk.translated_text or ""
    old_en = chunk.source_text or ""

    # Apply ES removal
    new_es = old_es
    es_bounds: Optional[tuple[int, int]] = None
    if es_remove:
        new_es, es_bounds, err = _remove_substring(old_es, es_remove, es_hint)
        if err:
            return jsonify({"error": f"Spanish: {err}"}), 400
        guard = _check_no_image_token_overlap(old_es, *es_bounds)
        if guard:
            return jsonify({"error": f"Spanish: {guard}"}), 400
        if not (new_es or "").strip():
            return jsonify({
                "error": "Removing this would empty the chunk's translation.",
            }), 400

    # Apply EN removal
    new_en = old_en
    en_bounds: Optional[tuple[int, int]] = None
    if en_remove:
        new_en, en_bounds, err = _remove_substring(old_en, en_remove, en_hint)
        if err:
            return jsonify({"error": f"English: {err}"}), 400
        guard = _check_no_image_token_overlap(old_en, *en_bounds)
        if guard:
            return jsonify({"error": f"English: {guard}"}), 400
        if not (new_en or "").strip():
            return jsonify({
                "error": "Removing this would empty the chunk's source.",
            }), 400

    # Build the edits list. Start with the seed chunk.
    edits: list[dict] = [{
        "chunk_id": chunk_id,
        "chunk_path": chunk_path,
        "chunk": chunk,
        "new_translated_text": new_es if es_remove else None,
        "new_source_text": new_en if en_remove else None,
    }]

    # Overlap-region duplication: if the removed text sits inside this
    # chunk's overlap region, the same string lives in the adjacent
    # chunk's overlap on the other side. Apply a first-occurrence
    # replace there so the pair stays coherent for re-translation.
    chunks_dir = project_dir / "chunks"
    sibling_paths = sorted(chunks_dir.glob(f"{chapter_id}_chunk_*.json"))
    sibling_ids = [p.stem for p in sibling_paths]
    try:
        my_idx = sibling_ids.index(chunk_id)
    except ValueError:
        my_idx = -1

    def _maybe_propagate(neighbor_idx: int) -> Optional[dict]:
        if not (0 <= neighbor_idx < len(sibling_paths)):
            return None
        n_path = sibling_paths[neighbor_idx]
        n_chunk = load_chunk(n_path)
        n_es = n_chunk.translated_text or ""
        n_en = n_chunk.source_text or ""
        new_n_es: Optional[str] = None
        new_n_en: Optional[str] = None
        if es_remove and es_remove in n_es:
            new_n_es = n_es.replace(es_remove, "", 1)
        if en_remove and en_remove in n_en:
            new_n_en = n_en.replace(en_remove, "", 1)
        if new_n_es is None and new_n_en is None:
            return None
        return {
            "chunk_id": n_chunk.id,
            "chunk_path": n_path,
            "chunk": n_chunk,
            "new_translated_text": new_n_es,
            "new_source_text": new_n_en,
        }

    if my_idx >= 0:
        # Look at both neighbors; the propagation only fires when an
        # exact-match copy of the removed string is present.
        for neighbor in (my_idx - 1, my_idx + 1):
            extra = _maybe_propagate(neighbor)
            if extra is not None:
                edits.append(extra)

    try:
        result = _apply_chunk_edits(
            project_dir, project_id, chapter_id, edits,
        )
    except Exception as e:
        app.logger.exception("remove-text pipeline failed")
        return jsonify({"error": str(e)}), 500

    # Audit log
    try:
        removals_path = project_dir / "removals.jsonl"
        with open(removals_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "project_id": project_id,
                "chapter_id": chapter_id,
                "chunk_id": chunk_id,
                "es_remove": es_remove,
                "en_remove": en_remove,
                "propagated_chunks": [
                    e["chunk_id"] for e in edits if e["chunk_id"] != chunk_id
                ],
                "timestamp": datetime.now().isoformat(),
            }, ensure_ascii=False) + "\n")
    except OSError:
        pass

    align_path = project_dir / "alignments" / f"{chapter_id}.json"
    try:
        new_align_mtime = align_path.stat().st_mtime
    except OSError:
        new_align_mtime = 0.0

    return jsonify({
        "ok": True,
        "chunk_mtime": result["mtimes"].get(chunk_id, 0.0),
        "alignment_mtime": new_align_mtime,
        "orphaned_annotations": result["orphaned_annotations"],
        "reanchor_failed": result.get("reanchor_failed", False),
        "corrections_purged": result["corrections_purged"],
        "edited_chunks": [e["chunk_id"] for e in edits],
    })


# ============================================================================
# Reader sentence retranslate (Phase 2)
# ============================================================================

@app.route("/api/llm/models")
def llm_models():
    """Return the model picker payload for the reader's retranslate UI.

    Every mechanism: API, headless CLI and the local server. Each row carries
    ``available`` and, when it cannot be chosen now, ``unavailable_reason``.
    """
    from src.api_translator import load_llm_config
    from src.llm_mechanisms import list_models
    return jsonify({
        "models": list_models(),
        "default_model": load_llm_config().get("default_model"),
    })


def _validate_chunk_request(project_id: str, chapter_id: str, chunk_id: str):
    """Shared validation for sentence endpoints. Returns (project_dir, chunk_path) or (response, status)."""
    if not (_safe_id(project_id) and _safe_id(chapter_id) and _safe_id(chunk_id)):
        return jsonify({"error": "Bad request"}), 400
    if _chapter_id_from_chunk_id(chunk_id) != chapter_id:
        return jsonify({"error": "chunk_id does not belong to chapter_id"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
    if not chunk_path.exists():
        return jsonify({"error": "Chunk not found"}), 404
    return project_dir, chunk_path


# Size caps for retranslate text inputs (defensive against accidental megabyte
# pastes; the LLM's own token limit is the implicit upper bound, but rejecting
# early avoids wasted API calls and oversized chunk JSONs).
_RETRANSLATE_SOURCE_MAX = 8 * 1024
_RETRANSLATE_CONTEXT_MAX = 16 * 1024
_REPLACE_TRANSLATION_MAX = 32 * 1024


def _check_chunk_mtime(chunk_path: Path, expected_mtime) -> Optional[tuple]:
    """Return a (response, status) tuple if the mtime mismatches, else None."""
    if expected_mtime is None:
        return None
    try:
        current = chunk_path.stat().st_mtime
    except OSError as e:
        return jsonify({"error": f"Cannot stat chunk file: {e}"}), 500
    try:
        expected_float = float(expected_mtime)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid expected_chunk_mtime"}), 400
    if not math.isfinite(expected_float):
        return jsonify({"error": "Invalid expected_chunk_mtime"}), 400
    if abs(expected_float - current) > 1e-6:
        return jsonify({
            "error": "Chunk was modified by another process. Reload and try again.",
        }), 409
    return None


@app.route("/api/sentence/retranslate", methods=["POST"])
def sentence_retranslate():
    """Generate a fresh translation for a user-confirmed source span."""
    from src.llm_mechanisms import MechanismError, MechanismUnavailable, check_request_model
    from src.retranslator import retranslate_sentence, RetranslationError

    data = request.json or {}
    project_id = (data.get("project_id") or "").strip()
    chapter_id = (data.get("chapter_id") or "").strip()
    chunk_id = (data.get("chunk_id") or "").strip()
    source_text = (data.get("source_text") or "").strip()
    model = (data.get("model") or "").strip() or None
    provider = (data.get("provider") or "").strip() or None
    context_text = (data.get("context_text") or "").strip() or None
    expected_chunk_mtime = data.get("expected_chunk_mtime")

    if not source_text:
        return jsonify({"error": "source_text is required"}), 400
    if len(source_text) > _RETRANSLATE_SOURCE_MAX:
        return jsonify({
            "error": f"source_text exceeds {_RETRANSLATE_SOURCE_MAX} chars",
        }), 413
    if context_text is not None and len(context_text) > _RETRANSLATE_CONTEXT_MAX:
        return jsonify({
            "error": f"context_text exceeds {_RETRANSLATE_CONTEXT_MAX} chars",
        }), 413

    validation = _validate_chunk_request(project_id, chapter_id, chunk_id)
    if isinstance(validation, tuple) and len(validation) == 2 and not isinstance(validation[0], Path):
        return validation
    project_dir, chunk_path = validation

    mtime_err = _check_chunk_mtime(chunk_path, expected_chunk_mtime)
    if mtime_err is not None:
        return mtime_err

    glossary = None
    glossary_path = project_dir / "glossary.json"
    if glossary_path.exists():
        try:
            glossary = load_glossary(glossary_path)
        except Exception as e:
            app.logger.warning("Could not load glossary at %s: %s", glossary_path, e)

    style_path = project_dir / "style.json"
    style_arg = style_path if style_path.exists() else None

    try:
        if provider is not None:
            check_request_model(provider, model)
        result = retranslate_sentence(
            source_text,
            style_json_path=style_arg,
            glossary=glossary,
            model=model,
            provider=provider,
            context_text=context_text,
            project_dir=project_dir,
        )
    except RetranslationError as e:
        return jsonify({"error": f"Retranslation failed: {e}"}), 502
    except MechanismUnavailable as e:
        # Nothing was sent: the local server is down or has another model loaded.
        # A connection lost after the prompt went out is a MechanismError.
        return jsonify({"error": str(e)}), 409
    except MechanismError as e:
        return jsonify({"error": f"Retranslation failed: {e}"}), 502
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("retranslate failed")
        return jsonify({"error": str(e)}), 500

    return jsonify({
        "ok": True,
        "new_translation": result.new_translation,
        "model": result.model,
        "provider": result.provider,
        "mechanism": result.mechanism,
        "prompt_tokens": result.prompt_tokens,
        "completion_tokens": result.completion_tokens,
        "cost_usd": result.cost_usd,
    })


@app.route("/api/sentence/replace", methods=["POST"])
def sentence_replace():
    """Replace a sentence (or N:1 span) in a chunk and re-align the chapter."""
    data = request.json or {}
    project_id = (data.get("project_id") or "").strip()
    chapter_id = (data.get("chapter_id") or "").strip()
    chunk_id = (data.get("chunk_id") or "").strip()
    current_translation = data.get("current_translation") or ""
    new_translation = data.get("new_translation") or ""
    expected_chunk_mtime = data.get("expected_chunk_mtime")

    if not current_translation:
        return jsonify({"error": "current_translation is required"}), 400
    if not new_translation.strip():
        return jsonify({"error": "new_translation must be non-empty"}), 400
    if len(current_translation) > _REPLACE_TRANSLATION_MAX:
        return jsonify({
            "error": f"current_translation exceeds {_REPLACE_TRANSLATION_MAX} chars",
        }), 413
    if len(new_translation) > _REPLACE_TRANSLATION_MAX:
        return jsonify({
            "error": f"new_translation exceeds {_REPLACE_TRANSLATION_MAX} chars",
        }), 413

    validation = _validate_chunk_request(project_id, chapter_id, chunk_id)
    if isinstance(validation, tuple) and len(validation) == 2 and not isinstance(validation[0], Path):
        return validation
    project_dir, chunk_path = validation

    mtime_err = _check_chunk_mtime(chunk_path, expected_chunk_mtime)
    if mtime_err is not None:
        return mtime_err

    try:
        chunk = load_chunk(chunk_path)
    except Exception as e:
        return jsonify({"error": f"Failed to load chunk: {e}"}), 500

    old_es = chunk.translated_text or ""

    # Resolve the span to replace. Three tiers, in order:
    #   1. Client offsets that slice back to current_translation — exact span.
    #      This is the always-correct branch when the client clicks an
    #      alignment row without editing the "current" textbox.
    #   2. Client offsets that don't slice cleanly (user edited current, or
    #      offsets are stale) — anchored find() near the hint, then plain
    #      find() if that misses.
    #   3. No offsets at all (old clients) — legacy find() from 0.
    # Tier 1 is the fix for silent corruption when current_translation
    # appears more than once in the chunk (e.g. a body sentence whose text
    # also lives inside an [IMAGE:...] caption).
    chunk_offset_start = data.get("chunk_offset_start")
    chunk_offset_end = data.get("chunk_offset_end")
    has_offset_hint = (
        isinstance(chunk_offset_start, int)
        and not isinstance(chunk_offset_start, bool)
        and 0 <= chunk_offset_start <= len(old_es)
    )

    start: Optional[int] = None
    end: Optional[int] = None

    if (
        has_offset_hint
        and isinstance(chunk_offset_end, int)
        and not isinstance(chunk_offset_end, bool)
        and chunk_offset_start < chunk_offset_end <= len(old_es)
        and chunk_offset_end - chunk_offset_start == len(current_translation)
        and old_es[chunk_offset_start:chunk_offset_end] == current_translation
    ):
        start, end = chunk_offset_start, chunk_offset_end

    if start is None and has_offset_hint:
        idx = old_es.find(current_translation, chunk_offset_start)
        if idx != -1:
            start, end = idx, idx + len(current_translation)

    if start is None:
        idx = old_es.find(current_translation)
        if idx == -1:
            return jsonify({
                "error": (
                    "Cannot locate the original sentence in the chunk. "
                    "Reload the reader and try again."
                ),
            }), 422
        start, end = idx, idx + len(current_translation)

    new_es = old_es[:start] + new_translation + old_es[end:]

    if not new_es.strip():
        return jsonify({"error": "Replacement would empty the chunk's translation."}), 400

    edits = [{
        "chunk_id": chunk_id,
        "chunk_path": chunk_path,
        "chunk": chunk,
        "new_translated_text": new_es,
        "new_source_text": None,
    }]

    # Read against the alignment as it stands, before the realign renumbers it.
    es_idx = data.get("es_idx")
    en_reference = next(
        (r.get("en") or "" for r in _alignment_rows(project_dir, chapter_id)
         if r.get("es_idx") == es_idx),
        "",
    )

    hits = _save_check_hits(project_dir, en_reference, current_translation, new_translation)
    model_prior = _save_check_model_prior(project_dir, chapter_id, current_translation)

    try:
        result = _apply_chunk_edits(project_dir, project_id, chapter_id, edits)
    except Exception as e:
        app.logger.exception("sentence replace pipeline failed")
        return jsonify({"error": str(e)}), 500

    check = _log_save_check(
        project_dir, chapter_id, es_idx, "replace",
        en_reference, current_translation, new_translation, hits,
    )
    check_job = _queue_model_check(
        project_dir, chapter_id, es_idx, "replace",
        en_reference, current_translation, new_translation, check, model_prior,
    )

    # Audit log
    try:
        log_path = project_dir / "retranslations.jsonl"
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "project_id": project_id,
                "chapter_id": chapter_id,
                "chunk_id": chunk_id,
                "es_idx": data.get("es_idx"),
                "chunk_offset_start": start,
                "chunk_offset_end": end,
                "current_translation": current_translation,
                "new_translation": new_translation,
                "timestamp": datetime.now().isoformat(),
                "verified_by": _verified_by(data),
            }, ensure_ascii=False) + "\n")
    except OSError:
        pass

    align_path = project_dir / "alignments" / f"{chapter_id}.json"
    try:
        new_align_mtime = align_path.stat().st_mtime
    except OSError:
        new_align_mtime = 0.0

    return jsonify({
        "ok": True,
        "chunk_mtime": result["mtimes"].get(chunk_id, 0.0),
        "alignment_mtime": new_align_mtime,
        "orphaned_annotations": result["orphaned_annotations"],
        "reanchor_failed": result.get("reanchor_failed", False),
        "corrections_purged": result["corrections_purged"],
        "check": check,
        "check_job": check_job,
    })


@app.route("/project/<project_id>")
def dashboard_page(project_id):
    """Render the unified project dashboard."""
    if not _safe_id(project_id):
        return "Bad request", 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return "Project not found", 404

    coll = _collection_at(project_dir)
    if coll is not None:
        # The volume's dashboard: only Export applies. Source through Review
        # run per work, so the sidebar leads to each work's own dashboard.
        lang = _get_ui_lang()
        return render_template(
            "dashboard.html",
            project_id=project_id,
            project_title=_collection_title(coll, lang),
            project_spanish_title="",
            is_collection=True,
            works=[{"id": m.slug, "title": _work_title(m, lang),
                    "missing": _member_dir(m.slug) is None} for m in coll.members],
            fixed_questions=[],
            t=_reader_strings(),
            lang=lang,
            review_types=list(REVIEW_TYPES),
        )

    from src.style_guide_wizard import get_active_questions
    fixed_questions, conditional_questions, manifest = get_active_questions(project_dir)

    # Inject conditional question evidence into the UI so users can see why a
    # question is being asked.
    hydrated_conditional = []
    for q in conditional_questions:
        q2 = dict(q)
        q2["_is_conditional"] = True
        requires = q2.get("requires") or {}
        feat = requires.get("feature")
        if feat:
            r = manifest.get(feat)
            if r.evidence:
                q2["_detected_hint"] = r.evidence[0]
        hydrated_conditional.append(q2)

    all_questions = list(fixed_questions) + hydrated_conditional
    t = _reader_strings()

    return render_template(
        "dashboard.html",
        project_id=project_id,
        project_title=_project_title(project_id),
        project_spanish_title=_load_project_config(project_id).get("spanish_title", ""),
        fixed_questions=all_questions,
        t=t,
        lang=_get_ui_lang(),
        review_types=list(REVIEW_TYPES),
    )


@app.route("/api/project/<project_id>/status")
def project_status(project_id):
    """Return full project status as JSON."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    return jsonify(_get_project_status(project_id))


@app.route("/api/project/<project_id>/config", methods=["GET"])
def project_config_get(project_id):
    """Return per-project configuration."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    return jsonify(_load_project_config(project_id))


@app.route("/api/project/<project_id>/config", methods=["POST"])
def project_config_save(project_id):
    """Save per-project configuration."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    data = request.get_json() or {}
    # Merge with existing config so callers can do partial updates
    config = _load_project_config(project_id)
    config.update({k: v for k, v in data.items() if k in ("title", "spanish_title")})
    _save_project_config(project_id, config)
    return jsonify({"ok": True, "config": config})


@app.route("/api/project/<project_id>/ingest", methods=["POST"])
def project_ingest(project_id):
    """Upload/paste source text."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    project_dir.mkdir(parents=True, exist_ok=True)

    data = request.json or {}
    text = data.get("text", "").strip()
    if not text:
        return jsonify({"error": "No text provided"}), 400

    source_path = project_dir / "source.txt"
    source_path.write_text(text, encoding="utf-8")
    return jsonify({"ok": True, "words": len(text.split())})


@app.route("/api/project/<project_id>/ingest-gutenberg", methods=["POST"])
def project_ingest_gutenberg(project_id):
    """Import a Project Gutenberg HTML page as source text."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400

    data = request.json or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    download_images = data.get("download_images", True)

    try:
        import importlib.util
        _spec = importlib.util.spec_from_file_location(
            "ingest_gutenberg",
            Path(__file__).parent.parent / "scripts" / "ingest_gutenberg.py",
        )
        _mod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        fetch_html = _mod.fetch_html
        find_book_body = _mod.find_book_body
        Converter = _mod.Converter
        build_chapter_report = _mod.build_chapter_report
        suggest_split_pattern = _mod.suggest_split_pattern
        from bs4 import BeautifulSoup

        project_dir = _resolve_project_dir(project_id)
        project_dir.mkdir(parents=True, exist_ok=True)
        images_dir = project_dir / "images"

        html, base_url = fetch_html(url)
        soup = BeautifulSoup(html, "html.parser")
        body = find_book_body(soup)

        converter = Converter(base_url, images_dir, download_images)
        text = converter.convert(body)
        total_words = len(text.split())

        source_path = project_dir / "source.txt"
        source_path.write_text(text, encoding="utf-8")
        _mod.write_heading_outline(project_dir, converter.chapters)

        report = build_chapter_report(converter.chapters, total_words)
        pattern = suggest_split_pattern(converter.chapters)

        # Save metadata into project config
        config = _load_project_config(project_id)
        config["gutenberg_url"] = url
        config.pop("source_file", None)
        config.pop("source_format", None)
        config["suggested_split_pattern"] = pattern
        config["gutenberg_chapter_report"] = report
        _save_project_config(project_id, config)

        return jsonify({
            "ok": True,
            "words": total_words,
            "chapter_report": report,
            "suggested_pattern": pattern,
            "images_downloaded": converter._images_downloaded,
            "images_skipped": converter._images_skipped,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/ingest-epub", methods=["POST"])
def project_ingest_epub(project_id):
    """Import an uploaded EPUB as source text (multipart: file, download_images)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400

    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify({"error": "No EPUB file provided"}), 400
    # Check the extension on the raw name: secure_filename strips non-ASCII,
    # so "小说.epub" would become "epub". The upload is never saved under
    # this name (fixed path below), so it needs no sanitizing.
    if not upload.filename.lower().endswith(".epub"):
        return jsonify({"error": "Expected an .epub file"}), 400
    download_images = (request.form.get("download_images", "true").lower() != "false")

    try:
        import importlib.util
        _spec = importlib.util.spec_from_file_location(
            "ingest_epub",
            Path(__file__).parent.parent / "scripts" / "ingest_epub.py",
        )
        _mod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)

        project_dir = _resolve_project_dir(project_id)
        # Kept out of the project root: project_dir/*.epub means "the built
        # translation" to the Export tab, download and retranslate snapshots.
        source_dir = project_dir / "source"
        source_dir.mkdir(parents=True, exist_ok=True)
        epub_path = source_dir / "source.epub"
        staged = source_dir / "source.epub.upload"
        upload.save(str(staged))
        import zipfile
        if not zipfile.is_zipfile(staged):
            staged.unlink(missing_ok=True)
            return jsonify({"error": "Not a valid EPUB (zip) file"}), 400
        staged.replace(epub_path)

        result = _mod.ingest_epub(epub_path, project_dir, footnotes="import",
                                  extract_images=download_images)
        report = _mod.build_chapter_report(result.chapters, result.word_count)
        pattern = _mod.suggest_split_pattern(result.chapters)
        dropped = [{"doc": d["doc"], "reason": d["reason"]}
                   for d in result.docs if d["decision"] == "drop"]

        config = _load_project_config(project_id)
        config.pop("gutenberg_url", None)  # else "Fetch missing images" hits the old URL
        config["source_file"] = "source/source.epub"
        config["source_format"] = "epub"
        config["suggested_split_pattern"] = pattern
        config["gutenberg_chapter_report"] = report
        _save_project_config(project_id, config)

        return jsonify({
            "ok": True,
            "words": result.word_count,
            "chapter_report": report,
            "suggested_pattern": pattern,
            "images_downloaded": result.images_extracted,
            "images_skipped": 0,
            "footnotes": result.footnotes_count,
            "dropped_docs": dropped,
            "subtitles": len(result.subtitles),
            "synthetic_headings": result.synthetic_headings,
            "recased": len(result.recased),
            "joins": len(result.joins),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/fetch-missing-images", methods=["POST"])
def project_fetch_missing_images(project_id):
    """Re-download any images missing from a Gutenberg-ingested project."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    if not (project_dir / "source.txt").exists():
        return jsonify({"error": "Project has no source.txt"}), 400

    data = request.json or {}
    base_url_override = (data.get("base_url") or "").strip() or None
    force = bool(data.get("force", False))

    try:
        import importlib.util
        _spec = importlib.util.spec_from_file_location(
            "fetch_missing_images",
            Path(__file__).parent.parent / "scripts" / "fetch_missing_images.py",
        )
        _fmi = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_fmi)

        result = _fmi.fetch_missing_images(
            project_dir, base_url=base_url_override, force=force
        )
        return jsonify({
            "ok": True,
            "downloaded": result["downloaded"],
            "skipped_existing": result["skipped_existing"],
            "failed": [{"url": u, "error": e} for (u, e) in result["failed"]],
            "placeholders": result["placeholders"],
        })
    except (FileNotFoundError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/split-patterns", methods=["GET"])
def get_split_patterns():
    """Return available split pattern definitions for the UI."""
    from src.book_splitter import get_pattern_definitions
    patterns = {
        "auto": {
            "label": "Auto-detect (heading outline, else best-fit regex)",
            "numbering": "sequential",
        },
        "headings": {
            "label": "Document heading outline (needs headings.json)",
            "numbering": "sequential",
        },
    }
    patterns.update(get_pattern_definitions())
    patterns["custom"] = {
        "label": "Custom regex",
        "numbering": "sequential",
    }
    return jsonify({"patterns": patterns})


def _run_project_split(project_dir, data: dict, *, write_files: bool = False) -> dict:
    """Detect chapters for a dashboard split preview or apply.

    Shared by ``/split/preview`` and ``/split`` so the report shape cannot
    drift. Raises ``ValueError`` for user-facing splitter failures (including
    a broken ``headings.json`` when the caller asked for the outline by name).
    """
    from src.book_splitter import (
        detect_pattern_from_text,
        load_heading_outline,
        resolve_pattern_type,
        save_chapters_to_files,
        shape_outline_report,
        split_book_into_chapters,
        split_ledger,
        split_sanity_warnings,
    )

    source_path = project_dir / "source.txt"
    text = source_path.read_text(encoding="utf-8")
    pattern_type = data.get("pattern_type") or "auto"
    heading_level = data.get("heading_level") or None
    outline_errors: list = []
    outline = load_heading_outline(project_dir, collect_error=outline_errors)
    if outline_errors and pattern_type == "headings":
        raise ValueError(outline_errors[0])

    dropped: list = []
    outline_report: dict = {}
    chapters = split_book_into_chapters(
        text,
        pattern_type=pattern_type,
        custom_regex=data.get("custom_regex"),
        min_chapter_size=data.get("min_chapter_size", 500),
        front_matter_titles=data.get("front_matter_titles") or [],
        back_matter_titles=data.get("back_matter_titles") or [],
        auto_detect_front_matter=data.get("auto_detect_front_matter", True),
        auto_detect_back_matter=data.get("auto_detect_back_matter", True),
        heading_outline=outline,
        heading_level=heading_level,
        case_sensitive_custom=data.get("case_sensitive_custom", False),
        collect_dropped=dropped,
        collect_outline_report=outline_report,
        outline_error=outline_errors[0] if outline_errors else None,
    )
    detected = detect_pattern_from_text(text)
    pattern_used = resolve_pattern_type(
        pattern_type, text, outline_report=outline_report or None,
        heading_level=heading_level)
    shaped = shape_outline_report(outline_report, pattern_used)
    result = []
    for ch in chapters:
        if ch.kind == "chapter":
            display_name = ch.chapter_title or f"Chapter {ch.number or ch.position_index}"
        else:
            display_name = ch.label or ch.chapter_title or ch.kind
        result.append({
            "name": display_name,
            "words": len(ch.content.split()),
            "preview": ch.content[:200],
            "kind": ch.kind,
            "label": ch.label,
            "number": ch.number,
        })
    payload = {
        "chapters": result,
        "dropped": dropped,
        "heading_outline": shaped,
        "ledger": split_ledger(shaped, outline, chapters, dropped),
        "warnings": split_sanity_warnings(
            chapters, text, pattern_used=pattern_used, detected=detected,
            outline_report=outline_report or None, heading_level=heading_level,
            outline_errors=outline_errors, dropped=dropped),
        "pattern_used": pattern_used,
    }
    if write_files:
        save_chapters_to_files(chapters, project_dir / "chapters")
        payload["ok"] = True
        payload["chapter_count"] = len(chapters)
    return payload


@app.route("/api/project/<project_id>/split/preview", methods=["POST"])
def project_split_preview(project_id):
    """Preview chapter splits without writing files."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    source_path = project_dir / "source.txt"
    if not source_path.exists():
        return jsonify({"error": "No source.txt found"}), 404

    try:
        return jsonify(_run_project_split(project_dir, request.json or {}))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/split", methods=["POST"])
def project_split(project_id):
    """Execute chapter split and write files."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    source_path = project_dir / "source.txt"
    if not source_path.exists():
        return jsonify({"error": "No source.txt found"}), 404

    try:
        return jsonify(_run_project_split(
            project_dir, request.json or {}, write_files=True))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _derive_chunk_bounds(target: int, min_ratio: float, max_ratio: float) -> tuple:
    """Derive (min_chunk_size, max_chunk_size) from a target and ratios.

    Thin wrapper over :func:`src.models.derive_chunk_bounds` (the single source
    of truth shared with ``ChunkingConfig.from_target`` and the CLI chunk stage)
    so the two paths can never drift.
    """
    from src.models import derive_chunk_bounds

    return derive_chunk_bounds(target, min_ratio, max_ratio)


def _resolve_chunking(default_cfg: dict, override) -> tuple:
    """Resolve the effective ChunkingConfig (+ optional per-paragraph weights)
    for one chapter from the global default and an optional per-chapter override.

    The override is the chapter's entry from ``chapter_chunking`` (or the
    incoming request). Phase 1 honors only a scalar ``target_size``; min/max are
    derived from the default's ratios, overlap is inherited from the default.

    Returns ``(ChunkingConfig, para_weights | None)``. Phase 1 always yields
    ``para_weights = None`` (uniform sizing). Phase 2 passes the override's
    positional ``weights`` vector straight through here.
    """
    from src.models import ChunkingConfig

    default_cfg = default_cfg or {}
    override = override if isinstance(override, dict) else {}

    target = override.get("target_size")
    if target is None:
        target = default_cfg.get("target_size", 2000)
    target = int(target)

    # from_target validates the ratios and derives the bounds (single source of
    # truth shared with the CLI chunk stage).
    cfg = ChunkingConfig.from_target(
        target,
        min_ratio=float(default_cfg.get("min_ratio", 0.25)),
        max_ratio=float(default_cfg.get("max_ratio", 1.5)),
        overlap_paragraphs=int(default_cfg.get("overlap_paragraphs", 0) or 0),
        min_overlap_words=int(default_cfg.get("min_overlap_words", 0) or 0),
    )

    # Phase 1: scalar override only ⇒ uniform weights (None == today's sizing).
    # Phase 2 will pass override.get("weights") through as para_weights, with a
    # length-mismatch guard in the caller to fall back to uniform.
    para_weights = None
    return cfg, para_weights


def _persist_chunking_config(project_id: str, config) -> None:
    """Save the global default chunking parameters used in a successful chunk
    run to projects/<id>/project.json so the Stage 3 form pre-fills with the
    user's last choices on subsequent visits. Includes the Advanced min/max
    ratios that future per-chapter resolution derives bounds from."""
    try:
        proj_cfg = _load_project_config(project_id)
        proj_cfg["chunking_config"] = {
            "target_size": config.target_size,
            "min_chunk_size": config.min_chunk_size,
            "max_chunk_size": config.max_chunk_size,
            "min_ratio": config.min_ratio,
            "max_ratio": config.max_ratio,
            "overlap_paragraphs": config.overlap_paragraphs,
            "min_overlap_words": config.min_overlap_words,
        }
        _save_project_config(project_id, proj_cfg)
    except Exception as e:
        # Persistence is best-effort; never fail a chunk run because we
        # couldn't update project.json.
        app.logger.warning("Failed to persist chunking config for %s: %s", project_id, e)


def _persist_chapter_chunking(project_id: str, overrides: dict) -> None:
    """Upsert/clear per-chapter chunking overrides in project.json.

    ``overrides`` maps ``chapter_id -> {"target_size": int | None}``. A None
    (or absent) target_size deletes that chapter's entry, reverting it to the
    global default. The stored ``chapter_chunking`` map stays sparse — only
    tuned chapters appear. This is the shared contract future programmatic
    paragraph-scorers write to (extending each entry with a positional
    ``weights`` vector); existing keys on an entry are preserved on update.
    Best-effort: never fails a chunk run."""
    try:
        proj_cfg = _load_project_config(project_id)
        chapter_map = proj_cfg.get("chapter_chunking")
        if not isinstance(chapter_map, dict):
            chapter_map = {}

        for chapter_id, ov in (overrides or {}).items():
            target = ov.get("target_size") if isinstance(ov, dict) else None
            if target is None:
                chapter_map.pop(chapter_id, None)
            else:
                entry = chapter_map.get(chapter_id)
                if not isinstance(entry, dict):
                    entry = {}
                entry["target_size"] = int(target)
                chapter_map[chapter_id] = entry

        if chapter_map:
            proj_cfg["chapter_chunking"] = chapter_map
        else:
            proj_cfg.pop("chapter_chunking", None)
        _save_project_config(project_id, proj_cfg)
    except Exception as e:
        app.logger.warning("Failed to persist chapter chunking for %s: %s", project_id, e)


@app.route("/api/project/<project_id>/chunk-all", methods=["POST"])
def project_chunk_all(project_id):
    """Chunk all (or selected) chapters."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    chapters_dir = project_dir / "chapters"
    if not chapters_dir.exists():
        return jsonify({"error": "No chapters directory"}), 404

    try:
        from src.chunker import chunk_chapter
        from src.utils.file_io import save_chunk

        data = request.json or {}
        # New shape: {default: {...}, chapters: {"<id>": {target_size}}}.
        # Back-compat: a flat {target_size, ...} payload is the global default
        # with no per-chapter overrides.
        if "default" in data or "chapters" in data:
            default_cfg = data.get("default")
            if not isinstance(default_cfg, dict):
                default_cfg = {}
            chapter_overrides = data.get("chapters")
            if not isinstance(chapter_overrides, dict):
                chapter_overrides = {}
        else:
            default_cfg = data
            chapter_overrides = {}

        # The global default config (no override) is what we persist for the
        # Stage 3 form to pre-fill from next time.
        default_config, _ = _resolve_chunking(default_cfg, None)

        chunks_dir = project_dir / "chunks"
        chunks_dir.mkdir(exist_ok=True)

        total_chunks = 0
        for ch_file in sorted(chapters_dir.glob("chapter_*.txt")):
            chapter_id = ch_file.stem
            cfg, para_weights = _resolve_chunking(
                default_cfg, chapter_overrides.get(chapter_id)
            )
            # Prefer chunks/ source_text so a re-chunk on a Stage-6'd project
            # preserves English in the new chunks instead of writing the
            # translated text from chapters/ back into chunk.source_text.
            text, _mtime, _kind = load_chapter_source_text(project_dir, chapter_id)
            if not text:
                text = ch_file.read_text(encoding="utf-8")
            chunks = chunk_chapter(text, cfg, chapter_id, para_weights=para_weights)
            for chunk in chunks:
                save_chunk(chunk, chunks_dir / f"{chunk.id}.json")
                total_chunks += 1

        _persist_chunking_config(project_id, default_config)
        _persist_chapter_chunking(project_id, chapter_overrides)
        return jsonify({"ok": True, "total_chunks": total_chunks})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/difficulty", methods=["GET"])
def project_difficulty(project_id):
    """Translation-difficulty scores for the book and each chapter.

    Read-only. Returns the combined ``difficulty`` plus the individual
    sub-scores and raw stats (so the dashboard can show a breakdown tooltip) and
    a ``suggested_target_size`` the UI can fill into the chunk target inputs.
    Results are cached to ``difficulty.json``; pass ``?force=1`` to re-score.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    force = (request.args.get("force") or "").lower() in ("1", "true", "yes")
    try:
        manifest = score_book(project_dir, force=force)
        return jsonify({
            "ok": True,
            "book": manifest.book.to_dict(),
            "chapters": [
                {"chapter_id": cd.chapter_id, **cd.metrics.to_dict()}
                for cd in manifest.chapters
            ],
        })
    except Exception:
        app.logger.exception("Difficulty scoring failed for %s", project_id)
        return jsonify({"error": "Difficulty scoring failed"}), 500


def _reconstruct_chapter_source_from_chunks(chunks) -> str:
    """Reconstruct original chapter source text from existing chunks.

    Each chunk's `source_text` preserves the original (untranslated) chapter
    content for that span, including a leading overlap with the previous
    chunk. Strip that overlap and rejoin so we recover the original chapter
    source even when chapters/{id}.txt has been overwritten by Combine with
    the translated text.
    """
    if not chunks:
        return ""
    sorted_chunks = sorted(chunks, key=lambda c: c.position)
    parts = []
    for i, c in enumerate(sorted_chunks):
        text = c.source_text or ""
        if i == 0:
            parts.append(text)
            continue
        ov = (c.metadata.overlap_start if c.metadata else 0) or 0
        # chunk_text = overlap_text + "\n\n" + body_text, so body starts at ov+2
        if ov > 0 and len(text) > ov + 2 and text[ov:ov + 2] == "\n\n":
            parts.append(text[ov + 2:])
        else:
            parts.append(text)
    return "\n\n".join(parts)


@app.route("/api/project/<project_id>/chapters/<chapter_id>/rechunk", methods=["POST"])
def project_chapter_rechunk(project_id, chapter_id):
    """Rechunk a single chapter, replacing its existing chunks.

    Destructive: deletes all existing chunk files for this chapter before
    writing new ones. The client is responsible for warning the user when
    the chapter has translated chunks that would be lost.

    Source-of-truth note: chapters/{id}.txt is overwritten by Combine with the
    translated text, so we cannot rely on it as the source for re-chunking.
    Instead we reconstruct the original source from the existing chunks'
    `source_text` fields (which always hold the original-language text), and
    only fall back to chapters/{id}.txt when no chunks exist yet.
    """
    if not _safe_id(project_id) or not _safe_id(chapter_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    chapter_path = project_dir / "chapters" / f"{chapter_id}.txt"

    try:
        from src.chunker import chunk_chapter
        from src.utils.file_io import save_chunk

        data = request.json or {}
        # Per-chapter scalar target. Blank/None ⇒ revert this chapter to the
        # global default (and clear its chapter_chunking entry below). The
        # default's ratios + overlap come from the persisted global config.
        raw_target = data.get("target_size")
        default_cfg = _load_project_config(project_id).get("chunking_config") or {}
        override = {"target_size": raw_target} if raw_target is not None else None
        config, para_weights = _resolve_chunking(default_cfg, override)

        chunks_dir = project_dir / "chunks"
        chunks_dir.mkdir(exist_ok=True)

        # Reconstruct source from existing chunks BEFORE deleting them, so we
        # don't accidentally rechunk from chapters/{id}.txt (which Combine has
        # overwritten with translated text).
        existing_chunk_paths = sorted(chunks_dir.glob(f"{chapter_id}_chunk_*.json"))
        existing_chunks = []
        for cf in existing_chunk_paths:
            try:
                existing_chunks.append(load_chunk(cf))
            except Exception:
                pass

        if existing_chunks:
            text = _reconstruct_chapter_source_from_chunks(existing_chunks)
        else:
            if not chapter_path.exists():
                return jsonify({"error": "Chapter not found"}), 404
            text = chapter_path.read_text(encoding="utf-8")

        if not text or not text.strip():
            return jsonify({"error": "Chapter source text is empty"}), 400

        # Delete existing chunk files for this chapter so we don't leave
        # stale higher-numbered chunks behind if the new chunking produces
        # fewer chunks than before.
        for old in existing_chunk_paths:
            try:
                old.unlink()
            except OSError:
                pass

        chunks = chunk_chapter(text, config, chapter_id, para_weights=para_weights)
        for chunk in chunks:
            save_chunk(chunk, chunks_dir / f"{chunk.id}.json")

        # Upsert (or clear when target was blank) this chapter's per-chapter
        # override. We don't touch the global chunking_config from a single-
        # chapter rechunk — Advanced defaults are owned by "Chunk All".
        _persist_chapter_chunking(project_id, {chapter_id: {"target_size": raw_target}})
        return jsonify({"ok": True, "chunk_count": len(chunks)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/chapters/<chapter_id>/chunks")
def project_chapter_chunks(project_id, chapter_id):
    """List chunks for a chapter with status."""
    if not _safe_id(project_id) or not _safe_id(chapter_id):
        return jsonify({"error": "Bad request"}), 400

    chunks_dir = _resolve_project_dir(project_id) / "chunks"
    if not chunks_dir.exists():
        return jsonify({"error": "No chunks directory"}), 404

    chunks = []
    for cf in sorted(chunks_dir.glob(f"{chapter_id}_chunk_*.json")):
        try:
            chunk = load_chunk(cf)
            chunks.append({
                "id": chunk.id,
                "position": chunk.position,
                "word_count": chunk.metadata.word_count if chunk.metadata else len(chunk.source_text.split()),
                "source_text": chunk.source_text,
                "translated_text": chunk.translated_text or "",
                "has_translation": bool(chunk.translated_text and chunk.translated_text.strip()),
            })
        except Exception:
            pass

    return jsonify({"chunks": chunks})


def _build_previous_context(project_dir: Path, chunk) -> str:
    """
    Build previous_chapter_context for a chunk.

    For non-first chunks within a chapter: uses the previous chunk.
    For the first chunk of a chapter: uses the last chunk of the previous chapter.
    Context window size is read from project.json (context_min_chars,
    context_max_chars, context_min_paragraphs); falls back to defaults.
    """
    from src.translator import extract_previous_chapter_context

    project_id = project_dir.name
    cfg = _load_project_config(project_id)
    min_chars = cfg.get("context_min_chars", 200)
    max_chars = cfg.get("context_max_chars", None)
    min_paragraphs = cfg.get("context_min_paragraphs", 3)

    chunks_dir = project_dir / "chunks"
    chapter_id = chunk.chapter_id
    chapter_chunks = sorted(chunks_dir.glob(f"{chapter_id}_chunk_*.json"))

    prev_chunk = None
    for i, cf in enumerate(chapter_chunks):
        if cf.stem == chunk.id:
            if i > 0:
                prev_chunk = load_chunk(chapter_chunks[i - 1])
            else:
                # First chunk of chapter — look at last chunk of previous chapter
                chapters_dir = project_dir / "chapters"
                all_chapters = sorted(
                    f.stem for f in chapters_dir.glob("chapter_*.txt")
                ) if chapters_dir.exists() else []
                try:
                    ch_idx = all_chapters.index(chapter_id)
                except ValueError:
                    return ""
                if ch_idx == 0:
                    return ""
                prev_chapter_id = all_chapters[ch_idx - 1]
                prev_chapter_chunks = sorted(
                    chunks_dir.glob(f"{prev_chapter_id}_chunk_*.json")
                )
                if not prev_chapter_chunks:
                    return ""
                prev_chunk = load_chunk(prev_chapter_chunks[-1])
            break

    if prev_chunk is None:
        return ""

    return extract_previous_chapter_context(
        prev_chunk.source_text,
        previous_translated_text=prev_chunk.translated_text,
        context_language="both",
        min_paragraphs=min_paragraphs,
        min_chars=min_chars,
        max_chars=max_chars,
        source_language="English",
        target_language="Spanish",
    )


@app.route("/api/project/<project_id>/chunks/<chunk_id>/prompt")
def project_chunk_prompt(project_id, chunk_id):
    """Get the rendered translation prompt for a chunk."""
    if not _safe_id(project_id) or not _safe_id(chunk_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
    if not chunk_path.exists():
        return jsonify({"error": "Chunk not found"}), 404

    try:
        chunk = load_chunk(chunk_path)
        template = load_prompt_template()

        # Load glossary and style guide
        glossary = None
        style_guide = None
        glossary_path = project_dir / "glossary.json"
        style_path = project_dir / "style.json"
        if glossary_path.exists():
            try:
                glossary = load_glossary(glossary_path)
            except Exception:
                pass
        if style_path.exists():
            try:
                style_guide = load_style_guide(style_path)
            except Exception:
                pass

        from src.utils.file_io import filter_glossary_for_chunk

        prev_context = _build_previous_context(project_dir, chunk)

        # Filter glossary for this chunk
        chunk_glossary = filter_glossary_for_chunk(glossary, chunk.source_text) if glossary else None

        variables = {
            "book_title": _project_title(project_id),
            "source_text": chunk.source_text,
            "target_language": "Spanish",
            "source_language": "English",
            "glossary": format_glossary_for_prompt(chunk_glossary) if chunk_glossary else "No glossary provided.",
            "style_guide": style_guide.content if style_guide else "No style guide provided.",
            "context": "",
            "chapter_info": f"Chapter {chunk.chapter_id}, Chunk {chunk.position}",
            "previous_chapter_context": prev_context,
            "image_placeholder_instructions": image_placeholder_instruction(chunk.source_text),
            "dialogue_instructions": dialogue_instruction(chunk.source_text, "Spanish"),
        }
        from src.api_translator import place_house_blocks
        from src.house.prompt import load_translator_house

        house = load_translator_house(project_dir)
        variables["house_rules"] = house.rules_block()
        variables["house_notes"] = house.notes_block(chunk.source_text, chunk.chapter_id)

        rendered = render_prompt(template, variables)
        separator = "=" * 80
        if separator in rendered:
            parts = rendered.split(separator, 1)
            if len(parts) > 1:
                rendered = separator + parts[1]
        rendered = place_house_blocks(
            rendered, template, variables["house_rules"], variables["house_notes"]
        )

        return jsonify({"prompt": rendered})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/chunks/<chunk_id>/translate", methods=["POST"])
def project_chunk_translate(project_id, chunk_id):
    """Save a manual translation for a chunk, then recombine + realign."""
    if not _safe_id(project_id) or not _safe_id(chunk_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
    if not chunk_path.exists():
        return jsonify({"error": "Chunk not found"}), 404

    data = request.json or {}
    translated_text = data.get("translated_text", "").strip()
    if not translated_text:
        return jsonify({"error": "No translation text"}), 400

    try:
        chunk = load_chunk(chunk_path)
        chunk.status = ChunkStatus.TRANSLATED
        chunk.translated_at = datetime.now()
        result = _replace_chunk_translation(
            project_dir, project_id, chunk_id, chunk_path, chunk, translated_text,
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _load_harness_translate_flags(project_dir: Path) -> dict:
    """Read per-book always_include_* defaults from ``.harness/config.json``.

    Both are tri-state and returned raw: ``None`` means "auto" (derive from the
    selected chunks), so callers must resolve it rather than coercing with
    ``bool()`` — that would report a book running auto-on as off.
    """
    try:
        from src.harness import state as harness_state
        cfg = harness_state.load_config(project_dir)
    except Exception:
        cfg = {}
    return {
        "always_include_dialogue": cfg.get("always_include_dialogue"),
        "always_include_image_instructions": cfg.get("always_include_image_instructions"),
    }


@app.route("/api/project/<project_id>/translate/cost-estimate", methods=["POST"])
def project_translate_cost_estimate(project_id):
    """Estimate translation cost for selected chapters."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    data = request.json or {}
    chapter_ids = data.get("chapter_ids", [])
    provider = data.get("provider", "anthropic")
    model = data.get("model", "")

    include_translated = data.get("include_translated", False)

    try:
        from src.api_translator import estimate_cost, summarize_chunk_features

        chunks_dir = project_dir / "chunks"
        chunks = []
        already_translated_count = 0
        for ch_id in chapter_ids:
            for cf in sorted(chunks_dir.glob(f"{ch_id}_chunk_*.json")):
                chunk = load_chunk(cf)
                has_translation = bool(chunk.translated_text and chunk.translated_text.strip())
                if has_translation:
                    already_translated_count += 1
                if include_translated or not has_translation:
                    chunks.append(chunk)

        if not chunks:
            return jsonify({
                "chunk_count": 0,
                "estimated_cost": 0,
                "already_translated_count": already_translated_count,
                "total_chunks": 0,
                "dialogue_chunk_count": 0,
                "image_chunk_count": 0,
                "suggested_always_dialogue": False,
                "suggested_always_images": False,
            })

        # Load glossary and style guide for accurate estimation
        glossary = None
        style_guide = None
        glossary_path = project_dir / "glossary.json"
        style_path = project_dir / "style.json"
        if glossary_path.exists():
            try:
                glossary = load_glossary(glossary_path)
            except Exception:
                pass
        if style_path.exists():
            try:
                style_guide = load_style_guide(style_path)
            except Exception:
                pass

        flags = _load_harness_translate_flags(project_dir)
        always_dialogue = flags["always_include_dialogue"]
        always_images = flags["always_include_image_instructions"]

        from src.api_translator import DEFAULT_MODEL
        from src.house.prompt import load_translator_house
        result = estimate_cost(
            chunks,
            provider=provider,
            model=model or DEFAULT_MODEL,
            glossary=glossary,
            style_guide=style_guide,
            always_include_dialogue=always_dialogue,
            always_include_image_instructions=always_images,
            house=load_translator_house(project_dir),
        )
        features = summarize_chunk_features(chunks)
        image_count = features["images"]
        suggested_images = (
            bool(always_images) if always_images is not None else image_count > 0
        )
        suggested_dialogue = (
            bool(always_dialogue) if always_dialogue is not None
            else features["dialogue"] > 0
        )
        return jsonify({
            "chunk_count": len(chunks),
            "estimated_cost": result.get("cost_usd", 0),
            "total_tokens": result.get("input_tokens", 0),
            "already_translated_count": already_translated_count,
            "total_chunks": features["total"],
            "dialogue_chunk_count": features["dialogue"],
            "image_chunk_count": image_count,
            "suggested_always_dialogue": suggested_dialogue,
            "suggested_always_images": suggested_images,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/translate/realtime", methods=["POST"])
def project_translate_realtime(project_id):
    """Translate a single chunk via API."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    refusal = _modernize_refusal(project_dir)
    if refusal:
        return refusal
    data = request.json or {}
    chunk_id = data.get("chunk_id", "")

    chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
    if not chunk_path.exists():
        return jsonify({"error": "Chunk not found"}), 404

    try:
        from src.api_translator import _book_has_images, translate_chunk_realtime

        chunk = load_chunk(chunk_path)

        glossary = None
        style_guide = None
        glossary_path = project_dir / "glossary.json"
        style_path = project_dir / "style.json"
        if glossary_path.exists():
            try:
                glossary = load_glossary(glossary_path)
            except Exception:
                pass
        if style_path.exists():
            try:
                style_guide = load_style_guide(style_path)
            except Exception:
                pass

        provider = data.get("provider", "anthropic")
        model = data.get("model", None)
        prev_context = _build_previous_context(project_dir, chunk)

        flags = _load_harness_translate_flags(project_dir)
        always_dialogue = flags["always_include_dialogue"]
        always_images = flags["always_include_image_instructions"]
        if always_images is None:
            always_images = _book_has_images([chunk])
        if always_dialogue is None:
            # Auto over a one-chunk scope is "on iff this chunk has dialogue",
            # which is exactly what dialogue_instruction does when the opt-in is
            # off — so False here renders the same prompt. Kept explicit because
            # the cacheable-prefix reason for the opt-in does not apply to a
            # single realtime call.
            always_dialogue = False

        translated = translate_chunk_realtime(
            chunk=chunk,
            provider=provider,
            model=model,
            glossary=glossary,
            style_guide=style_guide,
            project_name=_project_title(project_id),
            source_language="English",
            target_language="Spanish",
            previous_chapter_context=prev_context,
            project_slug=project_id,
            always_include_dialogue=always_dialogue,
            always_include_image_instructions=bool(always_images),
        )

        new_text = translated.translated_text or ""
        result = _replace_chunk_translation(
            project_dir, project_id, chunk_id, chunk_path, chunk, new_text,
        )
        result["translated_text"] = new_text
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Batch translation with SSE ──

import queue
import threading
import uuid

_batch_jobs = {}  # job_id -> {"queue": Queue, "thread": Thread, "status": str}


@app.route("/api/project/<project_id>/translate/batch", methods=["POST"])
def project_translate_batch(project_id):
    """Start batch translation. Returns job_id for SSE tracking."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    refusal = _modernize_refusal(project_dir)
    if refusal:
        return refusal
    data = request.json or {}
    chapter_ids = data.get("chapter_ids", [])
    provider = data.get("provider", "anthropic")
    model = data.get("model", None)
    enable_thinking = bool(data.get("enable_thinking", False))

    if not all(_safe_id(ch_id) for ch_id in chapter_ids):
        return jsonify({"error": "Invalid chapter ID"}), 400

    include_translated = data.get("include_translated", False)

    # Collect chunks to translate
    chunks_dir = project_dir / "chunks"
    chunk_paths = []
    selected_chunks = []
    for ch_id in chapter_ids:
        for cf in sorted(chunks_dir.glob(f"{ch_id}_chunk_*.json")):
            chunk = load_chunk(cf)
            has_translation = bool(chunk.translated_text and chunk.translated_text.strip())
            if include_translated or not has_translation:
                chunk_paths.append(cf)
                selected_chunks.append(chunk)

    if not chunk_paths:
        return jsonify({"error": "No chunks to translate"}), 400

    # Load glossary and style guide
    glossary = None
    style_guide = None
    glossary_path = project_dir / "glossary.json"
    style_path = project_dir / "style.json"
    if glossary_path.exists():
        try:
            glossary = load_glossary(glossary_path)
        except Exception:
            pass
    if style_path.exists():
        try:
            style_guide = load_style_guide(style_path)
        except Exception:
            pass

    flags = _load_harness_translate_flags(project_dir)
    from src.api_translator import _book_has_images, summarize_chunk_features

    if "always_include_dialogue" in data:
        always_dialogue = bool(data.get("always_include_dialogue"))
    else:
        cfg_dialogue = flags["always_include_dialogue"]
        always_dialogue = (
            bool(cfg_dialogue) if cfg_dialogue is not None
            else summarize_chunk_features(selected_chunks)["dialogue"] > 0
        )

    if "always_include_image_instructions" in data:
        always_images = bool(data.get("always_include_image_instructions"))
    else:
        cfg_images = flags["always_include_image_instructions"]
        always_images = (
            bool(cfg_images) if cfg_images is not None
            else _book_has_images(selected_chunks)
        )

    job_id = str(uuid.uuid4())[:8]
    job_queue = queue.Queue()

    # Owned out here, not in _batch_body, so the fatal handler can report what
    # actually happened. A crash late in the job (evals, alignment) leaves real
    # translations on disk; calling those failures because the thread died is
    # the same lie the terminal event was added to stop telling.
    translated_chunks: list = []
    errors: list[str] = []

    def run_batch():
        """Wrapper: guarantees a terminal ``batch_complete`` event.

        Anything raised outside the per-chunk handler used to kill this thread
        with no event on the queue, so the SSE stream sat on keepalives and the
        modal's progress bar stayed frozen at 0% with nothing to explain why.
        The stream must always be told the job is over."""
        try:
            _batch_body()
        except Exception as e:
            app.logger.exception("Batch translate: job %s died: %s", job_id, e)
            job_queue.put(json.dumps({
                "event": "batch_complete",
                "translated_count": len(translated_chunks),
                # Everything not on disk: the chunks that raised, plus the ones
                # the crash meant we never reached.
                "error_count": len(chunk_paths) - len(translated_chunks),
                # A job can die with every chunk translated (a crash in the
                # eval or align phase). The counts alone read as a clean run
                # then, so flag the abort separately or the reason is lost.
                "fatal": f"Batch failed: {e}",
                "errors": ([f"Batch failed: {e}"] + errors)[:5],
            }))

    def _batch_body():
        from src.api_translator import last_cache_usage, translate_chunk_realtime
        affected_chapters: set[str] = set()
        total_cache_read = 0
        total_cache_created = 0
        for cp in chunk_paths:
            # Bind per-iteration so the error handler can never read a stale id
            # from the previous chunk (or raise UnboundLocalError when the very
            # first load_chunk fails, which used to kill this thread outright and
            # leave the dashboard's progress bar spinning forever).
            chunk = None
            chunk_id = cp.stem
            try:
                chunk = load_chunk(cp)
                chunk_id = chunk.id
                job_queue.put(json.dumps({
                    "event": "chunk_started",
                    "chunk_id": chunk.id,
                    "chapter_id": chunk.chapter_id,
                }))
                prev_context = _build_previous_context(project_dir, chunk)
                translated = translate_chunk_realtime(
                    chunk=chunk,
                    provider=provider,
                    model=model,
                    glossary=glossary,
                    style_guide=style_guide,
                    project_name=_project_title(project_id),
                    source_language="English",
                    target_language="Spanish",
                    previous_chapter_context=prev_context,
                    project_slug=project_id,
                    enable_thinking=enable_thinking,
                    always_include_dialogue=always_dialogue,
                    always_include_image_instructions=always_images,
                )
                save_chunk(translated, cp)
                affected_chapters.add(chunk.chapter_id)
                translated_chunks.append(translated)
                usage = last_cache_usage() or {}
                cache_read = int(usage.get("cache_read_input_tokens", 0) or 0)
                cache_created = int(usage.get("cache_creation_input_tokens", 0) or 0)
                total_cache_read += cache_read
                total_cache_created += cache_created
                job_queue.put(json.dumps({
                    "event": "chunk_done",
                    "chunk_id": chunk.id,
                    "chapter_id": chunk.chapter_id,
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": cache_created,
                }))
            except Exception as e:
                # Log server-side too. The SSE event only reaches a browser that
                # is still watching; a failed run has to leave a trace on disk
                # that survives a refresh or a closed tab.
                app.logger.exception(
                    "Batch translate: chunk %s failed: %s", chunk_id, e,
                )
                errors.append(f"{chunk_id}: {e}")
                job_queue.put(json.dumps({
                    "event": "chunk_error",
                    "chunk_id": chunk_id,
                    "chapter_id": chunk.chapter_id if chunk else "",
                    "error": str(e),
                }))

        # Run coded evaluators on every chunk we just translated so the Review
        # tab's eval badges are populated without a manual per-chunk rerun.
        # Mirrors the post-translate evaluation done by the async Batch API
        # endpoint below. Non-fatal: evals can always be re-run from Review.
        from web_ui.evaluations import _load_project_blacklist
        blacklist = _load_project_blacklist(project_dir)
        job_queue.put(json.dumps({
            "event": "evals_started",
            "total": len(translated_chunks),
        }))
        evaluated_count = 0
        for tchunk in translated_chunks:
            if (tchunk.translated_text or "").strip():
                try:
                    evaluate_and_persist_chunk(
                        project_dir, tchunk,
                        glossary=glossary, blacklist=blacklist,
                    )
                    evaluated_count += 1
                except Exception:
                    pass  # Non-fatal: evals can be re-run from Review stage
            job_queue.put(json.dumps({
                "event": "chunk_evaluated",
                "chunk_id": tchunk.id,
                "chapter_id": tchunk.chapter_id,
            }))

        # Recombine + realign each affected chapter so the Review tab is
        # immediately usable without a manual "Align" click. Mirrors the
        # post-batch behavior of the async Batch API endpoint above.
        for chapter_id in affected_chapters:
            try:
                from src.annotations.reanchor import reanchor_chapter_quietly
                from src.combiner import combine_chunks
                from src.sentence_aligner import align_chapter_chunks

                chunk_files = sorted(chunks_dir.glob(f"{chapter_id}_chunk_*.json"))
                old_es_map = _load_alignment_es_map(project_dir, chapter_id)
                ch_chunks = [load_chunk(cf) for cf in chunk_files]
                combined_text = combine_chunks(ch_chunks)
                chapters_dir = project_dir / "chapters"
                chapters_dir.mkdir(exist_ok=True)
                (chapters_dir / f"{chapter_id}.txt").write_text(combined_text, encoding="utf-8")

                align_dir = project_dir / "alignments"
                align_dir.mkdir(exist_ok=True)
                align_chapter_chunks(
                    chunk_paths=[str(cf) for cf in chunk_files],
                    project_id=project_id,
                    chapter_id=chapter_id,
                    source_lang="en",
                    target_lang="es",
                    output_path=str(align_dir / f"{chapter_id}.json"),
                )
                reanchor_chapter_quietly(project_dir, chapter_id, old_es_map)
                job_queue.put(json.dumps({
                    "event": "chapter_aligned",
                    "chapter_id": chapter_id,
                }))
            except Exception:
                # Non-fatal: alignment can be re-run from the Review stage.
                pass

        if errors:
            app.logger.warning(
                "Batch translate: job %s finished with %d/%d chunks failed",
                job_id, len(errors), len(chunk_paths),
            )
        job_queue.put(json.dumps({
            "event": "batch_complete",
            "cache_read_input_tokens": total_cache_read,
            "cache_creation_input_tokens": total_cache_created,
            "evaluated_count": evaluated_count,
            "translated_count": len(translated_chunks),
            "error_count": len(errors),
            # Cap the payload: one bad API key fails every chunk with the same
            # message, and the modal only shows the first one anyway.
            "errors": errors[:5],
        }))

    t = threading.Thread(target=run_batch, daemon=True)
    _batch_jobs[job_id] = {"queue": job_queue, "thread": t, "status": "running"}
    t.start()

    return jsonify({
        "job_id": job_id,
        "total_chunks": len(chunk_paths),
    })


@app.route("/api/project/<project_id>/translate/sse")
def project_translate_sse(project_id):
    """SSE endpoint for batch translation progress."""
    job_id = request.args.get("job_id", "")
    if job_id not in _batch_jobs:
        return "Job not found", 404

    job = _batch_jobs[job_id]

    def generate():
        while True:
            try:
                msg = job["queue"].get(timeout=30)
                data = json.loads(msg)
                event_type = data.get("event", "message")
                yield f"event: {event_type}\ndata: {msg}\n\n"
                if event_type == "batch_complete":
                    job["status"] = "complete"
                    break
            except queue.Empty:
                yield ": keepalive\n\n"

    from flask import Response
    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ── Batch API (true async batch, 50% discount) ──

_batch_api_tracking_lock = threading.Lock()


def _batch_api_tracking_path(project_dir: Path) -> Path:
    return project_dir / "batch_api_jobs.json"


def _load_batch_api_jobs(project_dir: Path) -> list[dict]:
    path = _batch_api_tracking_path(project_dir)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("jobs", [])
    except Exception:
        return []


def _save_batch_api_jobs(project_dir: Path, jobs: list[dict]):
    import os
    path = _batch_api_tracking_path(project_dir)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"jobs": jobs}, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


@app.route("/api/project/<project_id>/batch-api/submit", methods=["POST"])
def batch_api_submit(project_id):
    """Submit chunks to the provider's async batch API (50% discount)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    refusal = _modernize_refusal(project_dir)
    if refusal:
        return refusal
    data = request.json or {}
    chapter_ids = data.get("chapter_ids", [])
    provider = data.get("provider", "anthropic")
    model = data.get("model", None)
    enable_thinking = bool(data.get("enable_thinking", False))

    include_translated = data.get("include_translated", False)

    # Validate chapter IDs before using in glob patterns
    if not all(_safe_id(ch_id) for ch_id in chapter_ids):
        return jsonify({"error": "Invalid chapter ID"}), 400

    # Collect chunks to translate
    chunks_dir = project_dir / "chunks"
    chunks = []
    chunk_file_map = {}
    for ch_id in chapter_ids:
        for cf in sorted(chunks_dir.glob(f"{ch_id}_chunk_*.json")):
            chunk = load_chunk(cf)
            has_translation = bool(chunk.translated_text and chunk.translated_text.strip())
            if include_translated or not has_translation:
                chunks.append(chunk)
                chunk_file_map[chunk.id] = str(cf.resolve())

    if not chunks:
        return jsonify({"error": "No chunks to translate"}), 400

    # Load glossary and style guide
    glossary = None
    style_guide = None
    glossary_path = project_dir / "glossary.json"
    style_path = project_dir / "style.json"
    if glossary_path.exists():
        try:
            glossary = load_glossary(glossary_path)
        except Exception:
            pass
    if style_path.exists():
        try:
            style_guide = load_style_guide(style_path)
        except Exception:
            pass

    # Build context map for previous chapter context
    context_map = {}
    for chunk in chunks:
        ctx = _build_previous_context(project_dir, chunk)
        if ctx:
            context_map[chunk.id] = ctx

    try:
        from src.api_translator import submit_batch, DEFAULT_MODEL

        job_info = submit_batch(
            chunks=chunks,
            provider=provider,
            model=model or DEFAULT_MODEL,
            output_dir=chunks_dir,
            glossary=glossary,
            style_guide=style_guide,
            project_name=_project_title(project_id),
            source_language="English",
            target_language="Spanish",
            context_map=context_map,
            project_slug=project_id,
            enable_thinking=enable_thinking,
        )

        # Store chunk file map for retrieval. chunk_log_map (set by submit_batch)
        # carries the path of each chunk's submission-time prompt log; retrieval
        # mutates that file in place to fill in the response so each completed
        # call ends up as a single self-contained log.
        job_info["chunk_file_map"] = chunk_file_map

        # Save to project-level tracking
        with _batch_api_tracking_lock:
            jobs = _load_batch_api_jobs(project_dir)
            jobs.append(job_info)
            _save_batch_api_jobs(project_dir, jobs)

        return jsonify({
            "job_id": job_info["job_id"],
            "provider": provider,
            "model": job_info["model"],
            "chunk_count": job_info["chunk_count"],
            "status": job_info["status"],
        })

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/batch-api/jobs")
def batch_api_list_jobs(project_id):
    """List batch API jobs for this project."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    jobs = _load_batch_api_jobs(project_dir)

    # Return jobs without the chunk_file_map (too verbose for listing)
    summary = []
    for j in jobs:
        summary.append({
            "job_id": j.get("job_id"),
            "provider": j.get("provider"),
            "model": j.get("model"),
            "status": j.get("status"),
            "chunk_count": j.get("chunk_count"),
            "submitted_at": j.get("submitted_at"),
            "completed_at": j.get("completed_at"),
        })

    return jsonify({"jobs": summary})


@app.route("/api/project/<project_id>/batch-api/jobs/<job_id>/check", methods=["POST"])
def batch_api_check_job(project_id, job_id):
    """Check status of a batch API job."""
    if not _safe_id(project_id) or not _safe_id(job_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)

    # Find job in tracking
    with _batch_api_tracking_lock:
        jobs = _load_batch_api_jobs(project_dir)
        job_info = next((j for j in jobs if j.get("job_id") == job_id), None)

    if not job_info:
        return jsonify({"error": "Job not found"}), 404

    if job_info.get("status") == "completed":
        return jsonify({
            "job_id": job_id,
            "status": "completed",
            "completed_at": job_info.get("completed_at"),
        })

    try:
        from src.api_translator import check_batch_status

        status_info = check_batch_status(job_id, job_info["provider"])

        # Update tracked status (never overwrite "completed" — retrieval already ran)
        with _batch_api_tracking_lock:
            jobs = _load_batch_api_jobs(project_dir)
            for j in jobs:
                if j.get("job_id") == job_id and j.get("status") != "completed":
                    j["status"] = status_info["status"]
                    break
            _save_batch_api_jobs(project_dir, jobs)

        return jsonify(status_info)

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/batch-api/jobs/<job_id>/retrieve", methods=["POST"])
def batch_api_retrieve_job(project_id, job_id):
    """Retrieve results from a completed batch API job."""
    if not _safe_id(project_id) or not _safe_id(job_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)

    # Find job and atomically mark it as "retrieving" to prevent double-retrieve
    with _batch_api_tracking_lock:
        jobs = _load_batch_api_jobs(project_dir)
        job_info = next((j for j in jobs if j.get("job_id") == job_id), None)
        if job_info:
            status = job_info.get("status")
            if status in ("completed", "retrieving"):
                return jsonify({"error": "Results already retrieved", "already_done": True}), 400
            job_info["status"] = "retrieving"
            _save_batch_api_jobs(project_dir, jobs)

    if not job_info:
        return jsonify({"error": "Job not found"}), 404

    try:
        from src.api_translator import retrieve_batch_results

        chunk_file_map = job_info.get("chunk_file_map", {})

        # Load original chunks from stored paths (validate paths stay inside project_dir)
        original_chunks = []
        for chunk_id, file_path in chunk_file_map.items():
            try:
                resolved = Path(file_path).resolve()
                if not resolved.is_relative_to(project_dir.resolve()):
                    continue
                original_chunks.append(load_chunk(resolved))
            except Exception:
                pass

        if not original_chunks:
            return jsonify({"error": "Could not load original chunks"}), 500

        chunks_dir = project_dir / "chunks"
        translated = retrieve_batch_results(
            job_id=job_id,
            provider=job_info["provider"],
            original_chunks=original_chunks,
            output_dir=chunks_dir,
            model=job_info.get("model", ""),
            chunk_log_map=job_info.get("chunk_log_map"),
            project_slug=project_id,
        )

        # Save each translated chunk and run post-processing
        affected_chapters = set()
        for chunk in translated:
            save_path = chunk_file_map.get(chunk.id)
            if save_path:
                resolved_save = Path(save_path).resolve()
                if resolved_save.is_relative_to(project_dir.resolve()):
                    save_chunk(chunk, resolved_save)
                chapter_id = chunk.chapter_id
                if chapter_id:
                    affected_chapters.add(chapter_id)

        # Run coded evaluators on every translated chunk
        glossary = None
        blacklist = None
        glossary_path = project_dir / "glossary.json"
        if glossary_path.exists():
            try:
                glossary = load_glossary(glossary_path)
            except Exception:
                pass
        from web_ui.evaluations import _load_project_blacklist
        blacklist = _load_project_blacklist(project_dir)

        evaluated_count = 0
        for chunk in translated:
            if (chunk.translated_text or "").strip():
                try:
                    evaluate_and_persist_chunk(
                        project_dir, chunk,
                        glossary=glossary, blacklist=blacklist,
                    )
                    evaluated_count += 1
                except Exception:
                    pass  # Non-fatal: evals can be re-run from Review stage

        # Recombine + realign affected chapters
        for chapter_id in affected_chapters:
            try:
                from src.annotations.reanchor import reanchor_chapter_quietly
                from src.combiner import combine_chunks
                from src.sentence_aligner import align_chapter_chunks

                chunk_files = sorted(chunks_dir.glob(f"{chapter_id}_chunk_*.json"))
                old_es_map = _load_alignment_es_map(project_dir, chapter_id)
                ch_chunks = [load_chunk(cf) for cf in chunk_files]
                combined_text = combine_chunks(ch_chunks)
                chapters_dir = project_dir / "chapters"
                chapters_dir.mkdir(exist_ok=True)
                (chapters_dir / f"{chapter_id}.txt").write_text(combined_text, encoding="utf-8")

                align_dir = project_dir / "alignments"
                align_dir.mkdir(exist_ok=True)
                align_chapter_chunks(
                    chunk_paths=[str(cf) for cf in chunk_files],
                    project_id=project_id,
                    chapter_id=chapter_id,
                    source_lang="en",
                    target_lang="es",
                    output_path=str(align_dir / f"{chapter_id}.json"),
                )
                reanchor_chapter_quietly(project_dir, chapter_id, old_es_map)
            except Exception:
                pass  # Non-fatal: alignment can be re-run from Review stage

        # Update job status
        with _batch_api_tracking_lock:
            jobs = _load_batch_api_jobs(project_dir)
            for j in jobs:
                if j.get("job_id") == job_id:
                    j["status"] = "completed"
                    j["completed_at"] = datetime.now().isoformat()
                    break
            _save_batch_api_jobs(project_dir, jobs)

        return jsonify({
            "ok": True,
            "translated_count": len(translated),
            "evaluated_count": evaluated_count,
            "total_count": len(original_chunks),
            "chapters_affected": list(affected_chapters),
        })

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/batch-api/jobs/<job_id>", methods=["DELETE"])
def batch_api_delete_job(project_id, job_id):
    if not _safe_id(project_id) or not _safe_id(job_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    with _batch_api_tracking_lock:
        jobs = _load_batch_api_jobs(project_dir)
        jobs = [j for j in jobs if j.get("job_id") != job_id]
        _save_batch_api_jobs(project_dir, jobs)
    return jsonify({"ok": True})


@app.route("/api/project/<project_id>/combine/<chapter_id>", methods=["POST"])
def project_combine(project_id, chapter_id):
    """Combine translated chunks back into a chapter file."""
    if not _safe_id(project_id) or not _safe_id(chapter_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    chunks_dir = project_dir / "chunks"

    try:
        from src.combiner import combine_chunks

        chunk_files = sorted(chunks_dir.glob(f"{chapter_id}_chunk_*.json"))
        chunks = [load_chunk(cf) for cf in chunk_files]

        if not chunks:
            return jsonify({"error": "No chunks found"}), 404

        combined_text = combine_chunks(chunks)
        chapters_dir = project_dir / "chapters"
        chapters_dir.mkdir(exist_ok=True)
        (chapters_dir / f"{chapter_id}.txt").write_text(combined_text, encoding="utf-8")

        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/align/<chapter_id>", methods=["POST"])
def project_align(project_id, chapter_id):
    """Apply pending corrections for the chapter, then combine + realign.

    Reader's bottom-sheet "Save" queues edits in ``corrections.jsonl`` and
    patches ``alignments/{chapter_id}.json`` in-place, but does not touch
    chunk files. If we realign without first applying those queued rows,
    the chunks (still holding the original Spanish) would regenerate an
    alignment that overwrites the user's edits. Apply per-chapter first
    so realign is always idempotent with respect to the visible reader
    state.
    """
    if not _safe_id(project_id) or not _safe_id(chapter_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    chunks_dir = project_dir / "chunks"

    try:
        from src.combiner import combine_chunks
        from src.sentence_aligner import align_chapter_chunks

        chunk_files = sorted(chunks_dir.glob(f"{chapter_id}_chunk_*.json"))
        if not chunk_files:
            return jsonify({"error": "No chunks found"}), 404

        # Capture the prior alignment (if any) so we can re-anchor any
        # annotations whose es_idx may shift after a fresh align run.
        old_es_map = _load_alignment_es_map(project_dir, chapter_id)

        corrections_applied = _apply_pending_corrections_for_chapter(
            project_dir, chapter_id,
        )

        # Refresh the combined chapter text before aligning so chapters/ is
        # always in sync with the translated chunks. get_alignment reads this
        # file to enrich alignment data with paragraph breaks.
        chunks = [load_chunk(cf) for cf in chunk_files]
        combined_text = combine_chunks(chunks)
        chapters_dir = project_dir / "chapters"
        chapters_dir.mkdir(exist_ok=True)
        (chapters_dir / f"{chapter_id}.txt").write_text(combined_text, encoding="utf-8")

        align_dir = project_dir / "alignments"
        align_dir.mkdir(exist_ok=True)
        output_path = align_dir / f"{chapter_id}.json"

        result = align_chapter_chunks(
            chunk_paths=[str(cf) for cf in chunk_files],
            project_id=project_id,
            chapter_id=chapter_id,
            source_lang="en",
            target_lang="es",
            output_path=str(output_path),
        )

        # Runs with or without a prior alignment: a note's own sentence
        # snapshot is enough to place it.
        orphaned: list = []
        reanchor_failed = False
        try:
            orphaned = _reanchor_annotations_after_realign(
                project_dir, chapter_id, old_es_map,
            )
        except Exception as e:
            app.logger.warning(
                "Annotation re-anchor failed for %s/%s: %s",
                project_id, chapter_id, e, exc_info=True,
            )
            orphaned = []
            reanchor_failed = True

        return jsonify({
            "ok": True,
            # align_chapter_chunks returns its rows under "alignments"; reading
            # "pairs" here always reported 0.
            "pairs": len(result.get("alignments", [])),
            "coverage": result.get("coverage"),
            "gaps": result.get("gaps", []),
            "orphaned_annotations": len(orphaned),
            "reanchor_failed": reanchor_failed,
            "corrections_applied": corrections_applied,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _apply_pending_corrections_for_chapter(
    project_dir: Path, chapter_id: str,
) -> int:
    """Patch chunks with any queued corrections for this chapter and
    archive the applied rows. Returns the number of corrections applied.

    Corrections targeting other chapters are preserved in
    ``corrections.jsonl``. Rows for this chapter that fail to resolve
    against their chunk are dropped (matching the chunk-editor behavior
    that purges stale corrections after a chunk text changes).
    """
    corrections_path = project_dir / "corrections.jsonl"
    if not corrections_path.exists():
        return 0

    from collections import defaultdict
    from scripts.apply_corrections import apply_to_chunk
    from src.corrections_apply import correction_key

    rows: list[dict] = []
    for line in corrections_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    target_rows: list[dict] = []
    other_rows: list[dict] = []
    for record in rows:
        if record.get("chapter_id") == chapter_id:
            target_rows.append(record)
        else:
            other_rows.append(record)

    if not target_rows:
        return 0

    by_chunk: dict[str, list[dict]] = defaultdict(list)
    for record in target_rows:
        by_chunk[record["chunk_id"]].append(record)

    chunks_dir = project_dir / "chunks"
    applied_total = 0
    applied_record_keys: set[tuple] = set()
    for chunk_id, chunk_rows in by_chunk.items():
        if not _safe_id(chunk_id):
            continue
        chunk_path = chunks_dir / f"{chunk_id}.json"
        if not chunk_path.exists():
            continue
        try:
            chunk = load_chunk(chunk_path)
        except Exception as e:
            app.logger.warning(
                "Failed to load chunk %s while applying corrections: %s",
                chunk_id, e,
            )
            continue
        try:
            updated_chunk, applied, applied_indices = apply_to_chunk(chunk, chunk_rows)
        except Exception as e:
            app.logger.warning(
                "apply_to_chunk failed for chunk %s: %s", chunk_id, e,
            )
            continue
        if applied > 0:
            save_chunk(updated_chunk, chunk_path)
            applied_total += applied
            for idx in applied_indices:
                applied_record_keys.add(correction_key(chunk_rows[idx]))

    archive_path = project_dir / "corrections_applied.jsonl"
    applied_at = datetime.now().isoformat()
    with open(archive_path, "a", encoding="utf-8") as f:
        for record in target_rows:
            archived = dict(record)
            archived["applied_at"] = applied_at
            archived["status"] = (
                "applied"
                if correction_key(record) in applied_record_keys
                else "skipped"
            )
            f.write(json.dumps(archived, ensure_ascii=False) + "\n")

    if other_rows:
        with open(corrections_path, "w", encoding="utf-8") as f:
            for record in other_rows:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
    else:
        try:
            corrections_path.unlink()
        except OSError:
            pass

    return applied_total


# ============================================================================
# Chunk editor (full-textarea edit of a single chunk's translated_text)
# ============================================================================


def _chapter_id_from_chunk_id(chunk_id: str) -> Optional[str]:
    """Derive the parent chapter_id from a chunk_id like 'chapter_01_chunk_003'.

    Delegates to the evaluations copy so the chapter-list flag badges bucket
    findings exactly the way these callers resolve a chunk to its chapter. The
    two differ only at the edge: this returns None where that returns the
    chunk_id unchanged, because these callers compare against a real chapter.
    """
    chapter_id = chapter_id_from_chunk_id(chunk_id)
    return chapter_id if chapter_id != chunk_id else None


_IMAGE_TOKEN_RE = re.compile(r"\[IMAGE:[^\]]+\]")


def _image_token_ranges(text: str) -> list[tuple[int, int]]:
    """Return [(start, end), ...] character ranges of [IMAGE:...] tokens."""
    return [(m.start(), m.end()) for m in _IMAGE_TOKEN_RE.finditer(text)]


def _spans_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


def _check_no_image_token_overlap(
    text: str, start: int, end: int,
) -> Optional[str]:
    """Return an error message if [start:end] overlaps any [IMAGE:...]
    token in ``text``; ``None`` if the range is clear.
    """
    for tok_start, tok_end in _image_token_ranges(text):
        if _spans_overlap(start, end, tok_start, tok_end):
            return (
                f"Selection overlaps an [IMAGE:...] token at characters "
                f"{tok_start}-{tok_end}. Adjust the highlight."
            )
    return None


def _norm_whitespace_with_map(s: str) -> tuple[str, list[int]]:
    """Collapse runs of whitespace to single spaces and return both the
    normalized string and a per-output-character mapping back to the
    original index in ``s``.
    """
    out_chars: list[str] = []
    out_map: list[int] = []
    prev_ws = False
    for i, ch in enumerate(s):
        if ch.isspace():
            if not prev_ws:
                out_chars.append(" ")
                out_map.append(i)
            prev_ws = True
        else:
            out_chars.append(ch)
            out_map.append(i)
            prev_ws = False
    return "".join(out_chars), out_map


def _remove_substring(
    text: str, substring: str, hint_start: Optional[int] = None,
) -> tuple[Optional[str], Optional[tuple[int, int]], Optional[str]]:
    """Remove the first occurrence of ``substring`` from ``text``.

    If ``hint_start`` is provided and ``text[hint_start:]`` begins with
    ``substring``, that occurrence is used directly. Otherwise tries an
    exact match first; on miss, tries a whitespace-normalized match and
    remaps the bounds back to the original string.

    Returns ``(new_text, (orig_start, orig_end), error)``. On success the
    error is ``None``; on failure ``new_text`` and the bounds are ``None``.
    Tidies a single adjoining ASCII space to avoid double-spaces, but
    preserves paragraph breaks (``\\n\\n``).
    """
    if not substring:
        return None, None, "Empty selection."

    # 0. Hint match — client knows the exact offset of the user's
    # selection; prefer it over a substring search to avoid false-first
    # matches when the same string also appears (e.g.) inside an
    # [IMAGE:...] caption earlier in the chunk.
    if hint_start is not None and 0 <= hint_start <= len(text):
        end = hint_start + len(substring)
        if end <= len(text) and text[hint_start:end] == substring:
            new_text = _tidy_after_removal(text, hint_start, end)
            return new_text, (hint_start, end), None

    # 1. Exact match (fast path)
    idx = text.find(substring)
    if idx >= 0:
        end = idx + len(substring)
        new_text = _tidy_after_removal(text, idx, end)
        return new_text, (idx, end), None

    # 2. Whitespace-normalized match
    norm_text, idx_map = _norm_whitespace_with_map(text)
    norm_sub_full, _ = _norm_whitespace_with_map(substring)
    norm_sub = norm_sub_full.strip()
    if not norm_sub:
        return None, None, "Selection is whitespace only."
    n_idx = norm_text.find(norm_sub)
    if n_idx < 0:
        return (
            None, None,
            "Could not locate the selected text in the chunk.",
        )
    n_end = n_idx + len(norm_sub)
    if n_end - 1 >= len(idx_map) or n_idx >= len(idx_map):
        return None, None, "Internal error remapping selection bounds."
    orig_start = idx_map[n_idx]
    orig_end = idx_map[n_end - 1] + 1
    new_text = _tidy_after_removal(text, orig_start, orig_end)
    return new_text, (orig_start, orig_end), None


def _tidy_after_removal(text: str, start: int, end: int) -> str:
    """Remove ``text[start:end]`` and collapse a single adjoining ASCII
    space, while preserving newline-based paragraph boundaries.
    """
    before = text[:start]
    after = text[end:]
    if before.endswith(" ") and after.startswith(" "):
        after = after[1:]
    return before + after


def _chapter_has_pending_corrections(project_dir: Path, chapter_id: str) -> bool:
    """True if corrections.jsonl has any unapplied row for this chapter."""
    corrections_path = project_dir / "corrections.jsonl"
    if not corrections_path.exists():
        return False
    try:
        for line in corrections_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("chapter_id") == chapter_id:
                return True
    except OSError:
        return False
    return False


def _load_alignment_es_map(project_dir: Path, chapter_id: str) -> dict[int, str]:
    """Load {es_idx: es_text} for a chapter's current alignment, or {} if none."""
    from src.annotations import reanchor

    return reanchor.load_es_map(project_dir, chapter_id)


def _reanchor_annotations_after_realign(
    project_dir: Path,
    chapter_id: str,
    old_es_map: dict[int, str],
) -> list[dict]:
    """Re-anchor chapter annotations whose es_idx shifted after realign.

    Appends remove+recreate rows to annotations.jsonl for shifted annotations
    and returns the annotation records this realign orphaned. A note that was
    already adrift before it is not returned again, or the reader would
    announce the same orphan on every realign.
    The matching lives in :mod:`src.annotations.reanchor`, which the judges,
    the harness and the scripts call after their own realigns.
    """
    from src.annotations import reanchor

    return reanchor.reanchor_chapter(project_dir, chapter_id, old_es_map).newly_orphaned


# Moved to src/corrections_apply.py so the harness's chunk-edit verb shares it;
# re-bound under its original private name for the call site below.
from src.corrections_apply import purge_chunk_corrections as _purge_chunk_corrections  # noqa: E402


def _apply_chunk_edits(
    project_dir: Path,
    project_id: str,
    chapter_id: str,
    edits: list[dict],
) -> dict:
    """Apply a batch of chunk edits in one chapter and rerun the post-edit
    pipeline once.

    Each ``edit`` is a dict with keys: ``chunk_id``, ``chunk_path``,
    ``chunk``, and optionally ``new_source_text`` and/or
    ``new_translated_text``. Fields not provided are left as-is.

    Performs (in order): backup → save chunks → purge corrections →
    recombine chapter → realign chapter → re-anchor annotations →
    evaluate edited chunks. Recombine/realign run once for the chapter,
    not per chunk.
    """
    from src.combiner import combine_chunks
    from src.sentence_aligner import align_chapter_chunks

    # 1. Capture old alignment for annotation re-anchoring
    old_es_map = _load_alignment_es_map(project_dir, chapter_id)

    corrections_purged_total = 0
    ts = datetime.now().strftime("%Y%m%dT%H%M%S")
    for edit in edits:
        chunk_id = edit["chunk_id"]
        chunk_path: Path = edit["chunk_path"]
        chunk: "Chunk" = edit["chunk"]

        # 2. Backup the pre-edit chunk JSON (last 10)
        backup_root = project_dir / ".chunk_edits" / chapter_id / chunk_id
        backup_root.mkdir(parents=True, exist_ok=True)
        backup_path = backup_root / f"{ts}.json"
        backup_path.write_text(
            chunk_path.read_text(encoding="utf-8"), encoding="utf-8",
        )
        for stale in sorted(backup_root.glob("*.json"))[:-10]:
            try:
                stale.unlink()
            except OSError:
                pass

        # 3. Apply the edit and persist
        if edit.get("new_source_text") is not None:
            chunk.source_text = edit["new_source_text"]
        if edit.get("new_translated_text") is not None:
            chunk.translated_text = edit["new_translated_text"]
        save_chunk(chunk, chunk_path)

        # 4. Purge stale corrections for this chunk
        corrections_purged_total += _purge_chunk_corrections(
            project_dir, chunk_id,
        )

    # 5. Recombine + realign the chapter (once)
    chunks_dir = project_dir / "chunks"
    chunk_files = sorted(chunks_dir.glob(f"{chapter_id}_chunk_*.json"))
    chunks = [load_chunk(cf) for cf in chunk_files]
    combined_text = combine_chunks(chunks)
    chapters_dir = project_dir / "chapters"
    chapters_dir.mkdir(exist_ok=True)
    (chapters_dir / f"{chapter_id}.txt").write_text(
        combined_text, encoding="utf-8",
    )

    align_dir = project_dir / "alignments"
    align_dir.mkdir(exist_ok=True)
    output_path = align_dir / f"{chapter_id}.json"
    align_chapter_chunks(
        chunk_paths=[str(cf) for cf in chunk_files],
        project_id=project_id,
        chapter_id=chapter_id,
        source_lang="en",
        target_lang="es",
        output_path=str(output_path),
    )

    # 6. Re-anchor existing annotations by text match
    reanchor_failed = False
    try:
        orphaned = _reanchor_annotations_after_realign(
            project_dir, chapter_id, old_es_map,
        )
    except Exception as e:
        app.logger.warning(
            "Annotation re-anchor failed for %s/%s: %s",
            project_id, chapter_id, e, exc_info=True,
        )
        orphaned = []
        reanchor_failed = True

    # 7. Re-evaluate each edited chunk; reload from disk so the evaluator
    # sees the saved bytes rather than the in-memory object.
    evaluations: dict[str, Optional[dict]] = {}
    mtimes: dict[str, float] = {}
    for edit in edits:
        chunk_id = edit["chunk_id"]
        chunk_path = edit["chunk_path"]
        try:
            edited_chunk = load_chunk(chunk_path)
            evaluations[chunk_id] = evaluate_and_persist_chunk(
                project_dir, edited_chunk,
            )
        except Exception as e:
            app.logger.warning(
                "Evaluator pipeline failed for chunk %s: %s", chunk_id, e,
            )
            evaluations[chunk_id] = {"error": str(e)}
        try:
            mtimes[chunk_id] = chunk_path.stat().st_mtime
        except OSError:
            mtimes[chunk_id] = 0.0

    return {
        "ok": True,
        "mtimes": mtimes,
        "orphaned_annotations": len(orphaned),
        "reanchor_failed": reanchor_failed,
        "corrections_purged": corrections_purged_total,
        "evaluations": evaluations,
    }


def _replace_chunk_translation(
    project_dir: Path,
    project_id: str,
    chunk_id: str,
    chunk_path: Path,
    chunk: "Chunk",
    new_text: str,
) -> dict:
    """Translation-only single-chunk edit — wraps :func:`_apply_chunk_edits`
    and reshapes the result to the legacy chunk-editor response.
    """
    chapter_id = _chapter_id_from_chunk_id(chunk_id)
    result = _apply_chunk_edits(
        project_dir,
        project_id,
        chapter_id,
        [{
            "chunk_id": chunk_id,
            "chunk_path": chunk_path,
            "chunk": chunk,
            "new_translated_text": new_text,
        }],
    )
    return {
        "ok": True,
        "mtime": result["mtimes"].get(chunk_id, 0.0),
        "orphaned_annotations": result["orphaned_annotations"],
        "reanchor_failed": result.get("reanchor_failed", False),
        "corrections_purged": result["corrections_purged"],
        "evaluation": result["evaluations"].get(chunk_id),
    }


# ── Evaluation endpoints ──────────────────────────────────────────────────────


def _llm_judge_is_configured() -> bool:
    """Return True when ``llm_config.json`` exists at the project root."""
    cfg = Path(__file__).resolve().parent.parent / "llm_config.json"
    return cfg.exists()


@app.route(
    "/api/project/<project_id>/evaluations/<chunk_id>",
    methods=["GET"],
)
def project_chunk_evaluation_get(project_id, chunk_id):
    """Return the persisted evaluation JSON for ``chunk_id``.

    Returns 404 when the chunk has never been evaluated — the frontend treats
    404 as "no card yet" rather than an error.
    """
    if not _safe_id(project_id) or not _safe_id(chunk_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    payload = load_chunk_evaluation(project_dir, chunk_id)
    if payload is None:
        return jsonify({"error": "No evaluation yet"}), 404
    payload["feedback"] = load_feedback_for_chunk(project_dir, chunk_id)

    # Flag rather than filter, matching how this card already treats a
    # dismissal: the card is the one findings surface where the reviewer is
    # looking at what the checker actually found, so silently dropping a row
    # would make the Review stage's count unexplainable from here. Costs one
    # ignore-list read, not the corpus walk /review-status does.
    ignored_terms = load_project_ignored_terms(project_dir)
    if ignored_terms and ignored_terms.terms:
        for ni in payload.get("normalized_issues") or []:
            if isinstance(ni, dict):
                ni["ignored"] = is_ignored(ignored_terms, ni.get("eval_name"), ni)

    # The third gate, flagged for the same reason and in the same way. It is the
    # one that hides the most — a suppressed finding is invisible in Review by
    # design — so a card that marked dismissals and ignores but not these left
    # the largest share of the Review stage's drop unexplainable from here.
    # Carries the verdict rather than only the fact: the confidence is the axis
    # each model's floor (`triage_floor_for`) moves along, and `triage_hid` is deliberately
    # not "a verdict exists" — a keep, and a suppress under the floor, hid
    # nothing and must not be drawn as though they had.
    triaged = build_triaged(load_all_triage_by_chunk(project_dir).get(chunk_id, []))
    if triaged:
        for ni in payload.get("normalized_issues") or []:
            if not isinstance(ni, dict):
                continue
            record = triage_mark(triaged, ni.get("eval_name"), ni)
            if record:
                ni["triage"] = {
                    "verdict": record.get("verdict"),
                    "confidence": record.get("confidence"),
                    "reason": record.get("reason"),
                    "model": record.get("model"),
                }
                ni["triage_hid"] = triage_hides(record)

    return jsonify(payload)


@app.route(
    "/api/project/<project_id>/evaluations/<chunk_id>/rerun",
    methods=["POST"],
)
def project_chunk_evaluation_rerun(project_id, chunk_id):
    """Rerun the 7 coded evaluators on a chunk without re-translating."""
    if not _safe_id(project_id) or not _safe_id(chunk_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
    if not chunk_path.exists():
        return jsonify({"error": "Chunk not found"}), 404

    try:
        chunk = load_chunk(chunk_path)
    except Exception as e:
        return jsonify({"error": f"Failed to load chunk: {e}"}), 500

    if not (chunk.translated_text or "").strip():
        return jsonify({"error": "Chunk has no translation yet"}), 409

    try:
        evaluation = evaluate_and_persist_chunk(project_dir, chunk)
    except Exception as e:
        app.logger.exception("Rerun evaluators failed for %s", chunk_id)
        return jsonify({"error": str(e)}), 500

    evaluation["feedback"] = load_feedback_for_chunk(project_dir, chunk_id)
    return jsonify({"ok": True, "evaluation": evaluation})


@app.route(
    "/api/project/<project_id>/evaluations/<chunk_id>/llm_judge",
    methods=["POST"],
)
def project_chunk_evaluation_llm_judge(project_id, chunk_id):
    """Run only the opt-in LLM judge evaluator against a chunk."""
    if not _safe_id(project_id) or not _safe_id(chunk_id):
        return jsonify({"error": "Bad request"}), 400

    if not _llm_judge_is_configured():
        return jsonify({"error": "LLM judge is not configured"}), 409

    project_dir = _resolve_project_dir(project_id)
    chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
    if not chunk_path.exists():
        return jsonify({"error": "Chunk not found"}), 404

    try:
        chunk = load_chunk(chunk_path)
    except Exception as e:
        return jsonify({"error": f"Failed to load chunk: {e}"}), 500

    if not (chunk.translated_text or "").strip():
        return jsonify({"error": "Chunk has no translation yet"}), 409

    data = request.json or {}
    judge_provider = data.get("provider") or None
    judge_model = data.get("model") or None

    try:
        from src.evaluators.llm_judge_eval import LLMJudgeEvaluator

        # Build fresh coded-evaluator context so the judge can weigh the
        # objective checks. Reloading the glossary here mirrors the post-save
        # hook's behavior.
        coded_results, _, _ = run_coded_evaluators(chunk)

        style_path = project_dir / "style.json"
        context = {
            "style_json_path": style_path if style_path.exists() else None,
            "coded_eval_results": coded_results,
            "judge_provider": judge_provider,
            "judge_model": judge_model,
        }

        judge = LLMJudgeEvaluator()
        result = judge.evaluate(chunk, context)
    except Exception as e:
        app.logger.exception("LLM judge failed for %s", chunk_id)
        return jsonify({"error": str(e)}), 500

    try:
        result_dict = result.model_dump(mode="json")
    except Exception:
        import json as _json

        result_dict = _json.loads(result.model_dump_json())

    try:
        merge_llm_judge_result(project_dir, chunk_id, result_dict)
    except Exception as e:
        app.logger.exception("Failed to persist LLM judge for %s", chunk_id)
        return jsonify({"error": str(e)}), 500

    return jsonify({"ok": True, "llm_judge": result_dict})


# Moved to web_ui/evaluations.py (the harness edit verbs mark findings too).
_resolve_issue = resolve_issue


def _resolve_issue_key(
    project_dir: Path, chunk_id: str, eval_name: str, issue_index: int
) -> Optional[str]:
    """Content key for the finding at ``(eval_name, issue_index)``, or None.

    Returns None when the evaluation or the index cannot be resolved; the mark
    is still recorded, it just falls back to positional matching the way every
    pre-existing record does.
    """
    issue = _resolve_issue(project_dir, chunk_id, eval_name, issue_index)
    return issue_key(eval_name, issue) if issue is not None else None


@app.route(
    "/api/project/<project_id>/evaluations/<chunk_id>/feedback",
    methods=["POST"],
)
def project_chunk_evaluation_feedback(project_id, chunk_id):
    """Record user feedback on a specific evaluator issue."""
    if not _safe_id(project_id) or not _safe_id(chunk_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    data = request.json or {}
    eval_name = (data.get("eval_name") or "").strip()
    feedback_type = (data.get("feedback_type") or "").strip()
    raw_index = data.get("issue_index")
    note = data.get("note")
    message = data.get("message")

    if not eval_name or not feedback_type:
        return jsonify({"error": "eval_name and feedback_type are required"}), 400
    # `applied` is written by `run_judges.py apply` alone. A person marking a
    # finding is giving a human label, and those are what precision is scored
    # from; letting a button post the machine label would blur the two.
    if feedback_type not in HUMAN_FEEDBACK_TYPES:
        return jsonify({
            "error": f"feedback_type must be one of {sorted(HUMAN_FEEDBACK_TYPES)}",
        }), 400

    try:
        issue_index = int(raw_index)
    except (TypeError, ValueError):
        return jsonify({"error": "issue_index must be an integer"}), 400

    # Resolve the finding's content key here rather than in the browser: the
    # three marking surfaces (dashboard card, reader review mode, mobile sheet)
    # all already send eval_name + issue_index, and deriving the key server-side
    # keeps them unchanged while making the stored mark survive a re-run.
    issue = _resolve_issue(project_dir, chunk_id, eval_name, issue_index)
    key = issue_key(eval_name, issue) if issue is not None else None
    # No marking surface sends the message, and without it a mark whose key an
    # edit has moved carries nothing a repair could match it on
    # (``scripts/rekey_orphaned_marks.py``). The server has the finding anyway.
    if not message and issue is not None:
        message = issue.get("message")

    # Set by the reader's Apply/Edit button, which marks a finding real when
    # the Save lands; `append_feedback` refuses an unknown value, which reaches
    # the caller as a 400 below.
    via = data.get("via") or None
    suggestion_used = data.get("suggestion_used") or None

    try:
        append_feedback(
            project_dir,
            chunk_id,
            eval_name=eval_name,
            issue_index=issue_index,
            feedback_type=feedback_type,
            message=message,
            note=note,
            key=key,
            via=via,
            suggestion_used=suggestion_used,
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("Failed to append feedback for %s", chunk_id)
        return jsonify({"error": str(e)}), 500

    return jsonify({"ok": True})


# ── Reader "Review Mode" — overlay evaluator findings on the reader ───────────

# Membership-test forms of the shared category lists (web_ui/evaluations.py).
_REVIEW_CODED_TYPES = frozenset(REVIEW_CODED_TYPES)
_REVIEW_JUDGE_TYPES = frozenset(REVIEW_JUDGE_TYPES)


# Moved to web_ui/evaluations.py alongside `attach_text_in_chunk` — the two are
# one mechanism (stamp the offsets, then resolve one) and splitting them across
# modules would leave the coordinate-space contract documented in only half of
# it. Re-bound under its original private name for the two call sites below.
_row_containing_offset = row_containing_offset


def _locate_match(text_in_chunk: str, match_text: str) -> tuple[Optional[int], Optional[int]]:
    """Find ``match_text`` inside ``text_in_chunk`` → sentence-relative span.

    Returns ``(None, None)`` when the match is empty, not found, or spans the
    whole sentence (in which case the caller falls back to a sentence-level
    tint rather than wrapping the entire sentence as a word highlight).
    """
    if not match_text:
        return None, None
    idx = text_in_chunk.find(match_text)
    if idx == -1:
        return None, None
    # A span covering (essentially) the whole sentence reads better as a
    # sentence tint than as a word highlight around everything.
    if idx == 0 and len(match_text) >= len(text_in_chunk.strip()):
        return None, None
    return idx, idx + len(match_text)


def _anchor_judge_excerpt(
    excerpt: Optional[str], translated_text: str, rows_sorted: list[dict],
    *, exact_only: bool = False,
) -> Optional[int]:
    """Anchor a judge issue (raw excerpt, no offsets) to an ``es_idx``.

    Judges only report an excerpt string, so we locate it inside the chunk's
    ``translated_text`` by searching a short probe (its first non-empty line),
    then map that char offset to the alignment row that contains it. Returns
    ``None`` when the excerpt can't be located — the caller bins it as
    unanchored rather than force-attaching it to a nearby sentence.

    ``exact_only`` drops the 25-character fallback below. Pass it when the
    judge's verdict predates the current prose: a truncated probe is exactly
    how a finding about deleted text lands on the surviving sentence next to
    it, and a misplaced highlight is worse than an entry in the overflow bin.
    """
    if not excerpt or not isinstance(excerpt, str) or not translated_text:
        return None
    probe = ""
    for line in excerpt.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.strip()
        if stripped:
            probe = stripped[:60]
            break
    if not probe:
        return None
    idx = translated_text.find(probe)
    if idx == -1:
        if exact_only:
            return None
        short = probe[:25]
        idx = translated_text.find(short) if len(short) >= 8 else -1
        if idx == -1:
            return None
    row = _row_containing_offset(rows_sorted, idx, translated_text)
    return row["es_idx"] if row else None


# Why the reader offers Edit rather than Apply on a finding the dry run itself
# would have applied. The classifier's own ``ManualFinding.reason`` values pass
# through unchanged; these two are the reader's, because its Save writes one
# sentence where ``run_judges.py apply`` writes a chunk span.
FIX_REASON_SPANS_SENTENCES = "spans_sentences"
FIX_REASON_SENTENCE_EDITED = "sentence_edited"


def _reader_fix(
    issue: dict, chunk_text: str, row: Optional[dict],
) -> tuple[Optional[dict], Optional[str]]:
    """``(fix, reason)`` — can the reader apply this judge finding in one Save?

    The same question ``run_judges.py apply`` asks in its dry run, answered by
    the same classifier, plus the two things only the reader has to care about.
    Its Save rewrites a single alignment row, so the span must lie inside the
    row the finding is anchored to. And the row's ``es`` is what the sentence
    reads *now* — it holds any save still queued in ``corrections.jsonl``, which
    the chunk does not — so the excerpt has to stand exactly once there too, or
    the swap would be built against text the reader is no longer showing.

    ``fix`` is ``{"old", "new"}``; the reader splices it into the sentence it
    has on screen rather than trusting a string computed here, because an
    earlier Apply on the same sentence changes that text without a reload.
    """
    from src.judges.fixes import ProposedFix, classify_fix, restated_context

    result = classify_fix(issue, chunk_text)
    if not isinstance(result, ProposedFix):
        return None, result.reason
    if (
        row is None
        or row["chunk_offset_start"] > result.char_start
        or result.char_end > row["chunk_offset_end"]
    ):
        return None, FIX_REASON_SPANS_SENTENCES
    es = row.get("es") or ""
    if es.count(result.excerpt) != 1:
        # A grouped row joins its sentences with a space where the chunk has a
        # line break, so an excerpt that crosses the break is not in ``es`` as
        # written. Nothing was edited; the swap spans two of its sentences.
        squeezed = " ".join(result.excerpt.split())
        if squeezed != result.excerpt and " ".join(es.split()).count(squeezed) == 1:
            return None, FIX_REASON_SPANS_SENTENCES
        return None, FIX_REASON_SENTENCE_EDITED
    # The classifier cleared the splice against the chunk, and the row can have
    # moved on since. A suggestion that keeps its excerpt still finds it once
    # after the swap has been made, and making it again doubles what it added;
    # so does a suggestion whose ending the sentence has since gained.
    start = es.find(result.excerpt)
    if (
        (result.excerpt in result.suggestion and result.suggestion in es)
        or restated_context(
            es, start, start + len(result.excerpt), result.suggestion,
            baseline=result.excerpt,
        )
    ):
        return None, FIX_REASON_SENTENCE_EDITED
    return {"old": result.excerpt, "new": result.suggestion}, None


def _unanchored_reason(freshness: dict, eval_name: str) -> str:
    """Why a finding could not be placed on a sentence, for the reader's bin.

    ``"obsolete"`` when the evaluator's run predates the text it quotes — the
    prose moved on and the excerpt describes a sentence that no longer exists.
    ``"unplaceable"`` otherwise: the run is current, so the excerpt simply is
    not verbatim (judges elide with ``…``, or paraphrase).
    """
    state = (freshness.get(eval_name) or {}).get("state")
    return "obsolete" if state == "stale" else "unplaceable"


def _build_chapter_review(
    project_dir: Path, chapter: str, *, include_dismissed: bool = False
) -> dict:
    """Return evaluator findings for a chapter, anchored to reader sentences.

    Powers the reader's opt-in Review Mode and, through
    :func:`_recommendation_items`, the read-only recommendations screen. Reuses
    the alignment builder and the persisted per-chunk evaluations — no new
    persistence format. Three gates omit a finding: existing feedback, a term
    on the book's ignore list (``projects/<id>/ignored_terms.json``), and a
    high-confidence machine-triage ``suppress`` (``is_triaged``).

    ``include_dismissed`` keeps the marked ones, each carrying the standing
    feedback record as ``feedback``, and also keeps auto-suppressed rows so
    the recommendations screen can show what the filter hid and why. It is
    off by default because Review Mode is a working surface — a finding you
    have already ruled on, or that triage already hid, must not come back as
    a tint — and on only for the recommendations screen, which is a record of
    what was decided rather than a list of what is left. The ignore list gates
    both ways round: an entry there is a standing instruction about a term, not
    a decision made once about one finding.

    A chunk edited since its evaluators ran is *not* skipped. Every finding is
    re-anchored against the prose as it stands now, so one that still quotes
    live text is still true and is shown; one that no longer matches falls into
    ``unanchored`` as ``obsolete``. ``stale_evaluators`` reports, per evaluator,
    how many chunks hold a verdict formed against earlier text — a note about
    the *summary*, not a reason to hide the findings.

    Returns::

        { ok: True, by_es_idx: { "<es_idx>": [finding, ...] },
          unanchored: [finding, ...],
          type_counts: { blacklist: N, ... },
          stale_evaluators: { dialogue: N, ... } }

    or, when the chapter has no alignment or its file will not parse,
    ``{"ok": False, "error": str, "status": 404|500}``. Two routes call this,
    so the failure is data for the caller to shape rather than a response.

    Each anchored finding: ``{eval_name, issue_index, issue_key, chunk_id,
    severity, message, suggestion, excerpt, match, match_start, match_end, term,
    rule_id, feedback, triage}`` where ``match_start is None`` ⇒ paint a whole-sentence
    tint, ``feedback`` is the standing mark (always ``None`` unless
    ``include_dismissed``), and ``triage`` is the standing machine-verdict
    record (``None`` when the pass has not ruled on this finding).
    ``issue_key`` is the finding's content hash (:func:`evaluations.issue_key`) —
    the identity that survives an evaluator re-run, where ``issue_index`` is a
    position that does not. It is derived here rather than by each caller so that
    every surface reading this builder — Review Mode and the recommendations
    screen both — names a finding the same way.
    ``term``/``rule_id`` are the finding's stable identity, present only on
    coded findings that have one; the reader uses them to offer "ignore this
    for the whole book". They are deliberately *not* carried on judge findings,
    which the ignore list never gates — offering a button that changes nothing
    is worse than not offering it. ``category`` is the issue's own defect class
    (the editorial judge's ``NATURALNESS``, ``STYLE_GUIDE``, ...) and is carried
    everywhere, because it is a label to read rather than an action to take.

    An anchored judge finding also carries ``fix`` and ``fix_reason``
    (:func:`_reader_fix`): ``{"old", "new"}`` when the reader can apply the
    suggestion as one sentence Save, else ``None`` with the reason it cannot.
    Derived on every read from the persisted finding and the text as it stands,
    so nothing is stored and a book judged before this existed needs no re-run.

    A finding that cannot be placed on a sentence at all — a coded ``char_start``
    no row covers, or a judge excerpt that is not in the prose — goes to
    ``unanchored`` with the same fields plus ``reason``
    (:func:`_unanchored_reason`) and no ``match*``. The reader renders those in
    an end-of-chapter bin, so they are still reachable; they are counted into
    ``type_counts`` exactly like the anchored ones.
    """
    from collections import defaultdict

    align_path = project_dir / "alignments" / f"{chapter}.json"
    if not align_path.exists():
        return {
            "ok": False,
            "error": f"Alignment not found: {project_dir.name}/{chapter}",
            "status": 404,
        }

    try:
        with open(align_path, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        return {"ok": False, "error": str(e), "status": 500}

    # Enrich rows with chunk_id + char offsets + text_in_chunk (same builder
    # /api/alignment uses). No paragraph/image enrichment needed here.
    chunks_dir = project_dir / "chunks"
    if chunks_dir.exists():
        _attach_text_in_chunk(data, chunks_dir)

    rows_by_chunk: dict[str, list[dict]] = defaultdict(list)
    for row in data.get("alignments", []):
        if not isinstance(row, dict) or "es_idx" not in row:
            continue
        cid = row.get("chunk_id")
        if not cid:
            continue
        if row.get("chunk_offset_start") is None or row.get("text_in_chunk") is None:
            continue
        # Skip [IMAGE:...] placeholder sentences — the reader filters these out
        # (see _enrich_alignment), so a finding anchored to one would have no
        # sentence to highlight. Their char span is left uncovered, so any
        # coded finding that lands inside the token stays unanchored and
        # reaches the overflow bin instead of being misattached.
        if _IMAGE_PLACEHOLDER_RE.fullmatch((row.get("es") or "").strip()):
            continue
        rows_by_chunk[cid].append(row)

    by_es_idx: dict[str, list[dict]] = defaultdict(list)
    unanchored: list[dict] = []
    type_counts: dict[str, int] = defaultdict(int)
    stale_evaluators: dict[str, int] = defaultdict(int)

    from src.utils.text_utils import normalize_newlines

    feedback_by_chunk = load_all_feedback_by_chunk(project_dir)
    triage_by_chunk = load_all_triage_by_chunk(project_dir)
    ignored_terms = load_project_ignored_terms(project_dir)

    for chunk_id, crows in rows_by_chunk.items():
        payload = load_chunk_evaluation(project_dir, chunk_id)
        if not payload:
            continue

        feedback = feedback_by_chunk.get(chunk_id, [])
        fb_by_key, fb_by_index = build_dismissed(feedback)
        tr_by_key = build_triaged(triage_by_chunk.get(chunk_id, []))
        crows_sorted = sorted(crows, key=lambda r: r["chunk_offset_start"])

        # The chunk text serves two coordinate spaces. `raw_text` is what the
        # row offsets index (_attach_text_in_chunk walks the file's own bytes),
        # so the whitespace-gap tier must read gaps out of it. The judges'
        # excerpt search keeps the newline-normalized form it has always used.
        raw_text = ""
        chunk_mtime = None
        chunk_path = chunks_dir / f"{chunk_id}.json"
        if chunk_path.exists():
            try:
                cdata = json.loads(chunk_path.read_text(encoding="utf-8"))
                raw_text = cdata.get("translated_text") or ""
                chunk_mtime = chunk_path.stat().st_mtime
            except (json.JSONDecodeError, OSError):
                raw_text = ""

        freshness = evaluator_freshness_detail(
            payload,
            current_chunk_sha(project_dir, chunk_id),
            chunk_mtime=chunk_mtime,
        )
        for _eval_name, _detail in freshness.items():
            if _detail.get("state") == "stale":
                stale_evaluators[_eval_name] += 1

        # Coded evaluators → target-side normalized_issues with a char span.
        for ni in payload.get("normalized_issues") or []:
            eval_name = ni.get("eval_name")
            if eval_name not in _REVIEW_CODED_TYPES:
                continue
            loc = ni.get("location") or {}
            if loc.get("side") != "target":
                continue
            char_start = loc.get("char_start")
            if not isinstance(char_start, int):
                continue
            issue_index = ni.get("issue_index")
            mark = feedback_mark(fb_by_key, fb_by_index, eval_name, issue_index, ni)
            if mark is not None and not include_dismissed:
                continue
            if is_ignored(ignored_terms, eval_name, ni):
                continue
            # A machine verdict is the third gate, and the narrowest: only a
            # high-confidence `suppress` hides anything. It rides with
            # `include_dismissed` so the recommendations screen still shows what
            # was suppressed and why — a filter nobody can audit is a filter
            # nobody should trust.
            if is_triaged(tr_by_key, eval_name, ni) and not include_dismissed:
                continue
            # Carried so the recommendations screen can say a machine suppressed
            # this and why. Only the standing record is attached, never a
            # judgement about it: `_finding_item` decides what to show.
            triage = triage_mark(tr_by_key, eval_name, ni)
            match_text = loc.get("match") or ""
            excerpt = match_text or (
                (loc.get("snippet_before") or "")
                + (loc.get("match") or "")
                + (loc.get("snippet_after") or "")
            )
            row = _row_containing_offset(crows_sorted, char_start, raw_text)
            # A verdict formed against earlier prose cannot vouch for a stored
            # char offset — the text moved under it, so the offset now indexes
            # a different sentence. Keep the finding in place only while the
            # snippet it quotes is still verbatim in the row the offset lands
            # in; otherwise bin it rather than tint an innocent sentence. The
            # bin is lossless: message, suggestion and excerpt all survive.
            if row is not None and (
                (freshness.get(eval_name) or {}).get("state") == "stale"
            ) and (not match_text or match_text not in row["text_in_chunk"]):
                row = None
            if row is None:
                unanchored.append({
                    "eval_name": eval_name,
                    "issue_index": issue_index,
                    "issue_key": issue_key(eval_name, ni),
                    "chunk_id": chunk_id,
                    "severity": ni.get("severity"),
                    "message": ni.get("message"),
                    "suggestion": ni.get("suggestion"),
                    "excerpt": excerpt,
                    "reason": _unanchored_reason(freshness, eval_name),
                    "term": issue_term(eval_name, ni),
                    "rule_id": ni.get("rule_id"),
                    "category": ni.get("category"),
                    "feedback": mark,
                    "triage": triage,
                })
                type_counts[eval_name] += 1
                continue
            match_start, match_end = _locate_match(row["text_in_chunk"], match_text)
            by_es_idx[str(row["es_idx"])].append({
                "eval_name": eval_name,
                "issue_index": issue_index,
                "issue_key": issue_key(eval_name, ni),
                "chunk_id": chunk_id,
                "severity": ni.get("severity"),
                "message": ni.get("message"),
                "suggestion": ni.get("suggestion"),
                "excerpt": excerpt,
                "match": match_text,
                "match_start": match_start,
                "match_end": match_end,
                "term": issue_term(eval_name, ni),
                "rule_id": ni.get("rule_id"),
                "category": ni.get("category"),
                "feedback": mark,
                "triage": triage,
            })
            type_counts[eval_name] += 1

        # Judges → issues carry only a raw excerpt string; anchor by text.
        judges = payload.get("judges")
        if isinstance(judges, dict) and judges:
            translated_text = normalize_newlines(raw_text)
            for judge_name, jres in judges.items():
                if judge_name not in _REVIEW_JUDGE_TYPES or not isinstance(jres, dict):
                    continue
                for issue_index, issue in enumerate(jres.get("issues") or []):
                    if not isinstance(issue, dict):
                        continue
                    mark = feedback_mark(
                        fb_by_key, fb_by_index, judge_name, issue_index, issue
                    )
                    if mark is not None and not include_dismissed:
                        continue
                    excerpt = issue.get("location")
                    es_idx = _anchor_judge_excerpt(
                        excerpt, translated_text, crows_sorted,
                        exact_only=(
                            (freshness.get(judge_name) or {}).get("state") == "stale"
                        ),
                    )
                    if es_idx is None:
                        unanchored.append({
                            "eval_name": judge_name,
                            "issue_index": issue_index,
                            "issue_key": issue_key(judge_name, issue),
                            "chunk_id": chunk_id,
                            "severity": issue.get("severity"),
                            "message": issue.get("message"),
                            "suggestion": issue.get("suggestion"),
                            "excerpt": excerpt or "",
                            "reason": _unanchored_reason(freshness, judge_name),
                            "category": issue.get("category"),
                            "feedback": mark,
                        })
                        type_counts[judge_name] += 1
                        continue
                    fix, fix_reason = _reader_fix(
                        issue, raw_text,
                        next((r for r in crows_sorted if r["es_idx"] == es_idx), None),
                    )
                    by_es_idx[str(es_idx)].append({
                        "eval_name": judge_name,
                        "issue_index": issue_index,
                        "issue_key": issue_key(judge_name, issue),
                        "chunk_id": chunk_id,
                        "severity": issue.get("severity"),
                        "message": issue.get("message"),
                        "suggestion": issue.get("suggestion"),
                        "excerpt": excerpt or "",
                        "match": "",
                        "match_start": None,
                        "match_end": None,
                        "category": issue.get("category"),
                        "feedback": mark,
                        "fix": fix,
                        "fix_reason": fix_reason,
                    })
                    type_counts[judge_name] += 1

    return {
        "ok": True,
        "by_es_idx": dict(by_es_idx),
        "unanchored": unanchored,
        "type_counts": dict(type_counts),
        "stale_evaluators": dict(stale_evaluators),
    }


@app.route(
    "/api/project/<project_id>/review/<chapter>",
    methods=["GET"],
)
def project_chapter_review(project_id, chapter):
    """Return one chapter's findings as JSON, for the reader's Review Mode.

    Guards, then :func:`_build_chapter_review`, whose ``ok: False`` carries the
    status to send.

    ``fav_id`` and ``favorite`` are stamped on here rather than inside the
    builder, which ``/recommendations`` also calls and which
    :func:`_finding_item` already decorates on that path. Adding them there
    would have every caller pay for a favorites read whether it renders a heart
    or not, and would move the reader's state into a function whose job is the
    findings themselves.
    """
    if not _safe_id(project_id) or not _safe_id(chapter):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    result = _build_chapter_review(project_dir, chapter)
    if not result.get("ok"):
        return jsonify({"error": result["error"]}), result["status"]

    favorites = favorites_store.load_favorites(project_dir)
    findings = [f for group in result["by_es_idx"].values() for f in group]
    findings.extend(result["unanchored"])
    for finding in findings:
        fav_id = favorites_store.finding_id(
            finding.get("chunk_id"), finding.get("issue_key")
        )
        finding["fav_id"] = fav_id
        finding["favorite"] = fav_id is not None and fav_id in favorites
    return jsonify(result)


# ── Review tab: the per-book ignore list ─────────────────────────────────────

_IGNORABLE_EVALS = frozenset({"dictionary", "grammar"})


def _ignored_terms_path(project_dir: Path) -> Path:
    return project_dir / "ignored_terms.json"


def _ignored_terms_for_write(project_dir: Path):
    """Load the ignore list for a route that is about to rewrite it.

    Returns ``(ignored, None)`` on success or ``(None, response)`` to return.

    Deliberately *not* :func:`load_project_ignored_terms`, whose ``None`` means
    "absent or unreadable" -- a fine degradation for the read path, where it
    shows nothing as ignored, and a destructive one here: every add and remove
    rewrites the file wholesale, so treating an unreadable file as an empty one
    would replace the reviewer's whole list with the single entry in hand and
    report success. An unreadable file is a conflict, not an empty list.
    """
    path = _ignored_terms_path(project_dir)
    if not path.exists():
        return IgnoredTerms(), None
    ignored = load_project_ignored_terms(project_dir)
    if ignored is None:
        return None, (jsonify({
            "error": "The ignore list for this book could not be read, so it "
                     "cannot be modified without discarding it. Repair or "
                     "remove ignored_terms.json.",
        }), 409)
    return ignored, None


def _ignored_term_row(entry, hits, glossary):
    """One list row, decorated with what the reviewer needs to judge it."""
    counts = hits.get(entry.identity()) or IgnoreHits()
    return {
        "term": entry.term,
        "eval_name": entry.eval_name,
        "rule_id": entry.rule_id,
        "added_at": entry.added_at.isoformat() if entry.added_at else None,
        "added_from": entry.added_from,
        "note": entry.note,
        # What clearing the entry would actually bring back. Findings already
        # dismissed by hand ride along in ``dismissed`` -- they name the term
        # but the dismissal, not the ignore, is what is hiding them today.
        "hides": counts.live,
        "dismissed": counts.dismissed,
        # A term that is also a glossary term is already suppressed by the
        # glossary, so its ignore entry is redundant -- and it is a hint that
        # the translation contract and the review list have drifted apart.
        "in_glossary": bool(glossary and glossary.matches_word(entry.term)),
    }


@app.route("/api/project/<project_id>/ignored-terms", methods=["GET"])
def project_ignored_terms(project_id):
    """The book's ignore list, with a live suppression count per entry.

    Powers the Review stage's management panel — the only surface that can
    clear an entry. Note this is a UI affordance, not a boundary: the app has
    no authentication, so every route here is reachable by anything that can
    reach the port.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    ignored = load_project_ignored_terms(project_dir)
    if not ignored or not ignored.terms:
        return jsonify({"ok": True, "terms": []})

    from web_ui.evaluations import _load_project_glossary

    hits = count_ignored_hits(project_dir, ignored)
    glossary = _load_project_glossary(project_dir)
    rows = [_ignored_term_row(e, hits, glossary) for e in ignored.terms]
    rows.sort(key=lambda r: (r["eval_name"], r["term"].casefold()))
    return jsonify({"ok": True, "terms": rows})


@app.route("/api/project/<project_id>/ignored-terms", methods=["POST"])
def project_ignored_terms_add(project_id):
    """Add one term to the book's ignore list.

    Idempotent on ``(eval_name, folded term, rule_id)`` so a double-tap in the
    reader cannot produce two rows the user then has to clear twice.

    ``rule_id`` is **required** for ``grammar`` and dropped for everything else:
    a grammar finding is a rule firing on a word, and the words reviewers
    actually ignore there are function words, so a word-only entry would
    silence every present and future rule on that token.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    data = request.get_json(silent=True) or {}
    term = (data.get("term") or "").strip()
    eval_name = (data.get("eval_name") or "").strip()
    rule_id = (data.get("rule_id") or "").strip() or None

    if not term:
        return jsonify({"error": "term is required"}), 400
    if eval_name not in _IGNORABLE_EVALS:
        return jsonify({
            "error": f"eval_name must be one of {sorted(_IGNORABLE_EVALS)}"
        }), 400
    if eval_name == "grammar" and not rule_id:
        return jsonify({
            "error": "rule_id is required for grammar; a word-only grammar "
                     "ignore would suppress every rule on that word"
        }), 400
    if eval_name != "grammar":
        rule_id = None

    result, err = _add_ignored_term(
        project_dir, term, eval_name, rule_id=rule_id,
        added_from=(data.get("added_from") or "").strip() or None,
        note=(data.get("note") or "").strip() or None,
    )
    if err:
        return err
    return jsonify({"ok": True, **result})


def _add_ignored_term(
    project_dir: Path,
    term: str,
    eval_name: str,
    rule_id: Optional[str] = None,
    added_from: Optional[str] = None,
    note: Optional[str] = None,
):
    """Put one validated entry on the book's ignore list.

    Returns ``({"added", "total"}, None)`` or ``(None, response)`` to return.
    """
    ignored, err = _ignored_terms_for_write(project_dir)
    if err:
        return None, err
    entry = IgnoredTerm(
        term=term,
        eval_name=eval_name,
        rule_id=rule_id,
        added_at=datetime.now(),
        added_from=added_from,
        note=note,
    )
    existing = {e.identity() for e in ignored.terms}
    added = entry.identity() not in existing
    if added:
        ignored.terms.append(entry)
        try:
            save_ignored_terms(ignored, _ignored_terms_path(project_dir))
        except Exception as e:
            # Same shape as project_chunk_evaluation_feedback: every route on
            # this blueprint answers in JSON, and a bare raise would hand the
            # reader Werkzeug's HTML 500.
            app.logger.exception("Failed to save ignored terms for %s", project_dir.name)
            return None, (jsonify({"error": f"Could not save the ignore list: {e}"}), 500)

    return {"added": added, "total": len(ignored.terms)}, None


@app.route("/api/project/<project_id>/ignored-terms", methods=["DELETE"])
def project_ignored_terms_remove(project_id):
    """Remove one entry, restoring its findings immediately.

    The term travels in the JSON body rather than the path: these are Spanish,
    Latin and French surface forms, and URL-encoding them into a path segment
    is fragile for no gain.

    No rerun is needed on either side of this — the filter runs at read time,
    which is the whole reason it is not implemented as evaluator-level
    suppression the way the glossary workaround was.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    data = request.get_json(silent=True) or {}
    term = (data.get("term") or "").strip()
    eval_name = (data.get("eval_name") or "").strip()
    rule_id = (data.get("rule_id") or "").strip() or None
    if not term or not eval_name:
        return jsonify({"error": "term and eval_name are required"}), 400
    if eval_name != "grammar":
        rule_id = None

    ignored, err = _ignored_terms_for_write(project_dir)
    if err:
        return err
    if not ignored.terms:
        return jsonify({"ok": True, "removed": 0, "total": 0})

    target = (eval_name, term.casefold(), rule_id)
    kept = [e for e in ignored.terms if e.identity() != target]
    removed = len(ignored.terms) - len(kept)
    if removed:
        ignored.terms = kept
        try:
            save_ignored_terms(ignored, _ignored_terms_path(project_dir))
        except Exception as e:
            app.logger.exception("Failed to save ignored terms for %s", project_id)
            return jsonify({"error": f"Could not save the ignore list: {e}"}), 500

    return jsonify({"ok": True, "removed": removed, "total": len(ignored.terms)})


# ── Review tab: per-chapter status + bulk reruns ─────────────────────────────


@app.route("/api/project/<project_id>/review-status", methods=["GET"])
def project_review_status(project_id):
    """Per-chapter findings, annotation state, and judge freshness.

    Deliberately **not** folded into :func:`_get_project_status`, which every
    dashboard poll calls for all eight stages: this walk opens and hashes every
    chunk in the book, and is only needed while the Review stage is on screen.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    t = _reader_strings()
    chapter_prefix = t.get("chapter_prefix", "Chapter")
    manifest = _load_chapter_manifest_for_project(project_id)
    reviewed = _load_reviewed(project_dir)
    flag_counts = load_chapter_type_counts(project_dir)
    annotations = _chapter_annotation_state(project_dir)
    chunks_by_chapter = iter_chapter_chunks(project_dir)
    align_dir = project_dir / "alignments"
    chapters_dir = project_dir / "chapters"

    # Same chapter universe the dashboard's other stages use, plus any chapter
    # that only exists as chunks (chapters/*.txt is written by Combine, so a
    # freshly chunked-but-uncombined book would otherwise show nothing here).
    from_txt = (
        {f.stem for f in chapters_dir.glob("chapter_*.txt")}
        if chapters_dir.exists() else set()
    )
    chapter_ids = sorted(from_txt | set(chunks_by_chapter))

    chapters: list[dict] = []
    all_chunk_states: list[dict[str, str]] = []
    totals_flags = empty_type_counts()
    totals_ann = _empty_annotation_state()
    totals = {"chunk_count": 0, "translated_count": 0, "gap_count": 0, "gap_chars": 0}
    editorial_pending_total = 0
    editorial_pending_by_chapter: dict[str, int] = {}

    for ch_id in chapter_ids:
        chunks = chunks_by_chapter.get(ch_id, [])
        translated = [c for c in chunks if (c[1].get("translated_text") or "").strip()]

        gap_count = gap_chars = 0
        align_path = align_dir / f"{ch_id}.json"
        has_alignment = align_path.exists()
        if has_alignment:
            try:
                coverage = (json.loads(align_path.read_text(encoding="utf-8")) or {}).get("coverage") or {}
                gap_count = int(coverage.get("gap_count", 0) or 0)
                gap_chars = int(coverage.get("en_orphan_chars", 0) or 0)
            except (json.JSONDecodeError, OSError, TypeError):
                pass

        judges, per_chunk, chunk_records = chapter_judge_status_detail(
            project_dir, chunks
        )
        all_chunk_states.extend(per_chunk)
        # Free: the records are already open. Pass 1 can leave candidates behind
        # (a job killed mid-adjudication, or a `run_judges.py` run from the CLI),
        # and nothing else in this payload distinguishes a proposal from a
        # finding.
        ed_pending = sum(
            1 for rec in chunk_records if editorial_unadjudicated(rec["evaluation"])
        )
        editorial_pending_total += ed_pending
        if ed_pending:
            editorial_pending_by_chapter[ch_id] = ed_pending

        ch_flags = flag_counts.get(ch_id) or empty_type_counts()
        ch_ann = annotations.get(ch_id) or _empty_annotation_state()
        entry = manifest.get(ch_id) or {}

        chapters.append({
            "id": ch_id,
            "display_label": _chapter_display_label(ch_id, manifest, chapter_prefix),
            "kind": entry.get("kind", "chapter"),
            "chunk_count": len(chunks),
            "translated_count": len(translated),
            "has_alignment": has_alignment,
            "gap_count": gap_count,
            "gap_chars": gap_chars,
            "flag_counts": ch_flags,
            "annotations": {
                "review": ch_ann["review"],
                "footnotes_total": ch_ann["footnotes_total"],
                "footnotes_filled": ch_ann["footnotes_filled"],
            },
            "reviewed": ch_id in reviewed,
            "judges": judges,
            "editorial_pending": ed_pending,
        })

        for name, n in ch_flags.items():
            totals_flags[name] += n
        for key in totals_ann:
            totals_ann[key] += ch_ann[key]
        totals["chunk_count"] += len(chunks)
        totals["translated_count"] += len(translated)
        totals["gap_count"] += gap_count
        totals["gap_chars"] += gap_chars

    return jsonify({
        "ok": True,
        "chapters": chapters,
        "editorial_pending": {
            "chunks": editorial_pending_total,
            "by_chapter": editorial_pending_by_chapter,
        },
        "totals": {
            **totals,
            "flag_counts": totals_flags,
            "annotations": {
                "review": totals_ann["review"],
                "footnotes_total": totals_ann["footnotes_total"],
                "footnotes_filled": totals_ann["footnotes_filled"],
            },
            "findings": sum(totals_flags.values()),
            "judges": {
                group: rollup_group_state(
                    states.get(group, "missing") for states in all_chunk_states
                )
                for group in JUDGE_STATUS_GROUPS
            },
        },
    })


def _review_target_chunks(
    project_dir: Path, chapter_ids: Optional[list], *, translated_only: bool = True
) -> list[Path]:
    """Resolve a ``chapter_ids`` body field to chunk paths (``None`` = whole book)."""
    chunks_dir = project_dir / "chunks"
    if not chunks_dir.exists():
        return []
    if chapter_ids is None:
        paths = sorted(chunks_dir.glob("*_chunk_*.json"))
    else:
        paths = []
        for ch_id in chapter_ids:
            paths.extend(sorted(chunks_dir.glob(f"{ch_id}_chunk_*.json")))
    if not translated_only:
        return paths
    kept = []
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if (data.get("translated_text") or "").strip():
            kept.append(path)
    return kept


def _parse_chapter_ids(data: dict) -> tuple[Optional[list[str]], Optional[str]]:
    """Validate the optional ``chapter_ids`` body field. ``None`` = whole book."""
    raw = data.get("chapter_ids")
    if raw is None:
        return None, None
    if not isinstance(raw, list):
        return None, "chapter_ids must be a list or null"
    ids = [str(c) for c in raw]
    if not ids:
        return None, "chapter_ids must not be empty (use null for the whole book)"
    if not all(_safe_id(c) for c in ids):
        return None, "Invalid chapter ID"
    return ids, None


@app.route("/api/project/<project_id>/review/run-coded", methods=["POST"])
def project_review_run_coded(project_id):
    """Rerun the deterministic evaluators over selected chapters (or the book).

    No API spend, so no cost gate. Runs on a background job because the grammar
    evaluator alone can take minutes over a whole book.

    With ``triage``, one triage wave runs as the tail of the same job. Chained
    server-side rather than by a second request from the browser, for the reason
    the judges route runs its three stages in one body: ``prepare`` is
    destructive, and two jobs mean a window where a second request can unlink
    drafts the first is still writing. One job also means one book lock, one
    progress stream, and one place a failure can be reported.

    A triage problem never blocks the checkers. Unlike ``run-judges``, where the
    wave *is* the request, here it is the tail of one — so a CLI that cannot
    start degrades to a deterministic-only run reporting ``triage_skipped``,
    rather than a 409 that costs the operator the evaluator pass as well.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    data = request.json or {}
    chapter_ids, err = _parse_chapter_ids(data)
    if err:
        return jsonify({"error": err}), 400

    want_triage = bool(data.get("triage"))
    remember = bool(data.get("remember"))

    evaluators = data.get("evaluators")
    if evaluators is not None:
        if not isinstance(evaluators, list) or not evaluators:
            return jsonify({"error": "evaluators must be a non-empty list or null"}), 400
        unknown = [e for e in evaluators if e not in CODED_EVAL_NAMES]
        if unknown:
            return jsonify({"error": f"Unknown evaluators: {', '.join(map(str, unknown))}"}), 400

    chunk_paths = _review_target_chunks(project_dir, chapter_ids)
    if not chunk_paths:
        return jsonify({"error": "No translated chunks in scope"}), 400

    from web_ui.evaluations import _load_project_blacklist, _load_project_glossary

    glossary = _load_project_glossary(project_dir)
    blacklist = _load_project_blacklist(project_dir)
    total = len(chunk_paths)

    # Resolved at request time, not inside the body. A CLI that cannot start is
    # worth knowing before the operator watches a progress modal open, and the
    # answer decides what this job will *do* rather than what it reports. The
    # popup has already checked the same thing through `triage/status`; this is
    # the guard for the window between that check and this request.
    triage_ready, triage_skipped = False, None
    if want_triage:
        from src.harness.headless import preflight_error
        from src.harness.state import load_config
        from src.triage import pass_ as triage

        prof, _ = triage.resolve_triage_profile(project_dir, load_config(project_dir))
        triage_skipped = preflight_error(prof.cli, model=prof.worker_model)
        triage_ready = triage_skipped is None

    def body(emit):
        if remember:
            # Written here rather than at request time, for two reasons. It is
            # the first thing the job does, so the preference still survives a
            # wave that cannot start -- losing the tick because the CLI was
            # logged out would make the box look broken. But it is now *past*
            # the evaluator and scope validation and the 409 lock check, so a
            # rejected request no longer mutates `.harness/config.json` on its
            # way out; and it runs under `_locked_body`, so the read-modify-write
            # is serialized against whatever else holds the book.
            _remember_triage_choice(project_dir, want_triage)

        done = 0
        errors: list[str] = []
        for index, path in enumerate(chunk_paths):
            chunk_id = path.stem
            try:
                chunk = load_chunk(path)
                chunk_id = chunk.id
                evaluate_and_persist_chunk(
                    project_dir, chunk,
                    glossary=glossary, blacklist=blacklist,
                    enabled_evals=evaluators,
                )
                done += 1
                emit(
                    "chunk_done", chunk_id=chunk_id, chapter_id=chunk.chapter_id,
                    index=index + 1, total=total,
                )
            except Exception as exc:  # noqa: BLE001 - one bad chunk must not sink the run
                app.logger.exception("Review rerun: chunk %s failed", chunk_id)
                errors.append(f"{chunk_id}: {exc}")
                emit(
                    "chunk_error", chunk_id=chunk_id, error=str(exc),
                    index=index + 1, total=total,
                )
        summary = {
            "evaluated": done, "total": total,
            "error_count": len(errors), "errors": errors[:5],
        }
        if triage_skipped:
            summary["triage"] = {"status": "skipped", "error": triage_skipped}
        elif triage_ready:
            try:
                summary["triage"] = _run_triage_pass(project_dir, chapter_ids, emit)
            except Exception as exc:  # noqa: BLE001 - the checkers already landed
                app.logger.exception("Triage after coded run failed for %s", project_id)
                summary["triage"] = {"status": "error", "error": str(exc)}
        return summary

    conflict_response = _lock_conflict(project_dir)
    if conflict_response is not None:
        return conflict_response

    try:
        job_id = jobs.start_job(
            project_id, "review-coded", _locked_body(project_dir, "review-coded", body)
        )
    except jobs.JobConflict as conflict:
        return jsonify({"error": str(conflict), "job_id": conflict.job_id}), 409

    return jsonify({
        "ok": True, "job_id": job_id, "total": total,
        "triage": triage_ready,
        "triage_skipped": triage_skipped,
    })


def _remember_triage_choice(project_dir: Path, want_triage: bool) -> None:
    """Persist the popup's tick, so the answer is asked once per book.

    The same one-key write :func:`project_judges_pin_cli` does, and for the same
    reason: this is a decision about how this book is reviewed, not a property of
    one request, and a preference that lives in a browser is a preference the
    nightly pass and the CLI cannot see.
    """
    from src.harness import state as hstate

    cfg = hstate.load_config(project_dir)
    cfg["triage_after_coded"] = "on" if want_triage else "off"
    hstate.save_config(project_dir, cfg)


def _run_triage_pass(project_dir: Path, chapter_ids: Optional[list], emit) -> dict:
    """prepare -> fanout -> commit, as the tail of a deterministic run.

    The same three stages ``_run_judges_headless`` runs, with a ``phase`` event
    per stage so the progress modal has something to say through the two ends of
    the wave that emit no per-job progress.

    Every failure is reported *inside* the returned block rather than raised.
    The checkers have already run and persisted their findings by the time this
    is called, and a triage wave that could not start must not make a completed
    evaluator pass read as a failed job — the operator would have no way to tell
    which half of the run they still need to redo.
    """
    from src.triage import pass_ as triage

    emit("phase", phase="triage_prepare", message="Preparing triage…")
    prep = triage.prepare(project_dir, chapters=chapter_ids)
    if prep.get("status") == "error":
        # A clean scope is the expected outcome on a book that has been triaged
        # before, so it is reported as a result, not an error. Branching on the
        # code rather than the message is why `prepare` stamps one.
        if prep.get("reason") == "nothing_to_triage":
            return {
                "status": "nothing_to_triage",
                "triaged": 0,
                "skipped": prep.get("skipped") or {},
            }
        return {"status": "error", "error": prep.get("error")}

    effective = prep.get("effective") or {}
    job_count = prep.get("jobs") or 0
    emit(
        # `label` re-verbs the progress bar: the same stream has just counted
        # the deterministic evaluators, and "Evaluated 1 of 3" over a triage
        # wave describes the wrong half of the job.
        "phase", phase="triage_fanout",
        message=f"Triaging {prep.get('items', 0)} finding(s) in {job_count} job(s)…",
        total=job_count, label="Triaged",
    )
    wave = triage.fanout(
        project_dir,
        progress=lambda rec: emit(
            "target_done",
            target_id=rec.get("id"),
            index=rec.get("done"),
            total=rec.get("total"),
            ok=rec.get("ok"),
        ),
    )
    if wave.get("error") and not wave.get("wrote"):
        # The launcher refused; no job ever ran. Report it as the stop it is
        # rather than as 0 of N triaged.
        return {
            "status": "error",
            "error": wave["error"],
            "model": effective.get("worker_model"),
        }

    emit("phase", phase="triage_commit", message="Recording verdicts…")
    landed = triage.commit(project_dir)
    if landed.get("status") == "error":
        return {
            "status": "error",
            "error": f"commit failed: {landed.get('error') or 'unknown error'}",
            "model": effective.get("worker_model"),
        }

    return {
        "status": "ok",
        "triaged": prep.get("items", 0),
        "jobs": job_count,
        "wrote": len(wave.get("wrote") or []),
        "failed": len(wave.get("failed") or []),
        "suppressed": landed.get("suppressed", 0),
        "kept": landed.get("kept", 0),
        "floor": landed.get("floor"),
        "model": effective.get("worker_model"),
        "model_source": prep.get("model_source"),
        "report_path": landed.get("report_path"),
        "usage": wave.get("usage"),
    }


@app.route("/api/project/<project_id>/triage/status", methods=["GET"])
def project_triage_status(project_id):
    """What a triage wave would do here, without preparing one. No spend.

    The popup on the deterministic-rerun button is built from this. A
    subscription wave must not be consented to without naming the model that
    will judge the findings, how many there are, and whether the CLI can start
    at all — and ``prepare``, the only other thing that knows, answers by
    clearing the drafts and rewriting the manifest.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    raw = (request.args.get("chapters") or "").strip()
    chapters = [c.strip() for c in raw.split(",") if c.strip()] if raw else None
    if chapters and not all(_safe_id(c) for c in chapters):
        return jsonify({"error": "Invalid chapter ID"}), 400

    from src.harness import state as hstate
    from src.triage import pass_ as triage

    try:
        payload = triage.status(project_dir, chapters=chapters)
    except (OSError, ValueError) as exc:
        app.logger.exception("Triage status failed for %s", project_id)
        return jsonify({"error": f"Could not read triage status: {exc}"}), 400

    # Not part of what a wave would do, which is why it is added here rather
    # than inside `status`: it is what this book answered last time the popup
    # asked. `None` means never asked, and the popup opens ticked.
    payload["after_coded"] = hstate.load_config(project_dir).get("triage_after_coded")
    return jsonify(payload)


def _public_lock(holder: Optional[dict]) -> dict:
    """The part of a lock body that may leave this process.

    The app binds 0.0.0.0 with no auth, so a 409 is readable by anything on the
    LAN. ``kind`` and ``started_at`` are what a caller needs to decide whether to
    wait; the pid, the hostname, the absolute lockfile path and the internal
    ``_token`` are host detail and stay in the log.
    """
    holder = holder or {}
    return {
        "kind": holder.get("kind") or "background",
        "started_at": holder.get("started_at"),
    }


def _lock_conflict(project_dir: Path):
    """A 409 response when a CLI or nightly wave holds this book's lock.

    ``jobs.JobConflict`` only sees jobs *this Flask process* started, so a wave
    launched from the CLI or by the scheduled nightly pass is invisible to it —
    and the dashboard would happily run a ``prepare`` that unlinks the drafts
    that wave is still writing. :func:`src.harness.locks.holder_of` sees across
    processes; the shape returned here matches the JobConflict 409 so the
    front-end needs no new branch.
    """
    holder = locks.holder_of(project_dir)
    if holder is None:
        return None
    # A lock this very process holds is one of our own job bodies (see
    # :func:`_locked_body`), and ``jobs.JobConflict`` below answers that case
    # better — it knows the job id, which a lock body does not carry. This guard
    # is for the waves ``jobs`` cannot see: the CLI and the nightly pass.
    if locks.held_by_this_process(holder):
        return None
    kind = holder.get("kind") or "background"
    app.logger.info(
        "lock conflict on %s: held by pid=%s on %s (kind=%s, since=%s)",
        project_dir, holder.get("pid"), holder.get("host"), kind,
        holder.get("started_at"),
    )
    return jsonify({
        "error": (
            f"A {kind} run started outside the dashboard is working on this "
            "project. Wait for it to finish, or stop it, and try again."
        ),
        "job_id": holder.get("run_id"),
        "lock": _public_lock(holder),
    }), 409


def _locked_body(project_dir: Path, kind: str, body):
    """Wrap a job body so it holds the book's cross-process lock while it runs.

    The route-level :func:`_lock_conflict` check is the fast, friendly half; this
    is the half that actually closes the race. Without it the dashboard holds no
    lock of its own, so the nightly pass would find the book free the moment
    after a job started and re-prepare underneath it.

    A :class:`~src.harness.locks.LockBusy` raised in here surfaces through
    ``jobs``' own terminal ``complete`` event, the same as any other failure.
    """
    def wrapped(emit):
        with locks.project_lock(project_dir, kind=kind):
            return body(emit)

    return wrapped


_JUDGE_COST_LIMIT_DEFAULT = 0.50

# The two backends the dashboard can drive. The Task-subagent backend stays
# skill-only on purpose: a Flask worker thread cannot spawn Task workers.
_JUDGE_BACKENDS = ("api", "headless")


def _headless_profile_payload(
    project_dir: Path, command: str, cli: Optional[str] = None
) -> dict:
    """The resolved wave profile, plus the little a picker needs to render it.

    ``prof.to_payload()`` is relayed **unmodified**, so this and
    ``run_judges.py profile`` cannot drift: the GUI must never re-derive the CLI,
    worker model, effort or baseline from config on its own — four layers that
    disagree is precisely the bug :mod:`src.harness.profile` exists to end.
    Everything added alongside it is render-only.

    ``cli`` previews a different family: the whole block re-resolves together
    (model, effort, channel, baseline), because those fields are only
    interpretable as a set.

    Spawns nothing — the auth probe is slow and belongs to the estimate step —
    except, on Cursor, the token-free ``cursor-agent models`` read behind
    :func:`~src.harness.headless.worker_model_suggestions`, which fails open.
    """
    from src.harness import state as hstate
    from src.harness.headless import cli_binary_present, worker_model_suggestions
    from src.harness.profile import resolve_profile

    cfg = hstate.load_config(project_dir)
    prof = resolve_profile(project_dir, command=command, cli=cli, cfg=cfg)
    binaries = {name: cli_binary_present(name) for name in hstate.HEADLESS_CLIS}
    return {
        **prof.to_payload(),
        "cli_choices": list(hstate.HEADLESS_CLIS),
        "worker_model_suggestions": worker_model_suggestions(prof.cli),
        "prompt_cache": hstate.resolve_prompt_cache(cfg),
        "prompt_cache_choices": list(hstate.CACHE_MODES),
        # Neither cursor-agent nor codex has a cache-TTL lever, so the control is
        # hidden rather than shown-and-ignored.
        "prompt_cache_supported": prof.cli == "claude",
        "effort_choices": [*hstate.EFFORT_LEVELS, "default"],
        "binaries": binaries,
        # Open on the subscription path when it can actually run here.
        "default_backend": "headless" if binaries.get(prof.cli) else "api",
    }


@app.route("/api/project/<project_id>/judges/profile", methods=["GET"])
def project_judges_profile(project_id):
    """What a headless judge wave would run as, and why. Read-only, no spend."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    from src.harness import state as hstate

    cli = (request.args.get("cli") or "").strip().lower() or None
    if cli is not None and cli not in hstate.HEADLESS_CLIS:
        return jsonify({
            "error": f"cli must be one of {', '.join(hstate.HEADLESS_CLIS)}"
        }), 400
    return jsonify(_headless_profile_payload(project_dir, "judges", cli=cli))


@app.route("/api/project/<project_id>/judges/pin-cli", methods=["POST"])
def project_judges_pin_cli(project_id):
    """Pin ``headless_cli`` for this book, so a good guess becomes permanent.

    Narrow on purpose: the ``/config`` endpoints manage the *project*
    ``config.json``, while this writes the one harness key
    (``.harness/config.json``) the dashboard needs — the same thing
    ``config-set --key headless_cli`` does, and the tier that outranks detection
    forever after.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    from src.harness import state as hstate

    data = request.json or {}
    value = data.get("cli")
    if not isinstance(value, str) or value.strip().lower() not in hstate.CLI_VALUES:
        return jsonify({
            "error": f"cli must be one of {', '.join(sorted(hstate.CLI_VALUES))}"
        }), 400
    value = value.strip().lower()

    cfg = hstate.load_config(project_dir)
    cfg["headless_cli"] = value
    hstate.save_config(project_dir, cfg)
    return jsonify({"ok": True, "headless_cli": value})


def _parse_headless_overrides(data: dict) -> tuple[Optional[dict], Optional[str]]:
    """Validate the four CLI knobs off a run-judges body.

    ``None`` for a field is the **normal** case and means "let ``resolve_profile``
    decide". Pre-filling the resolved value and sending it back would make
    ``cli_source`` read ``"cli"`` — "a flag said so" — when nothing did, and the
    provenance this whole feature rests on would become a lie.
    """
    from src.harness import state as hstate

    def _one(key: str, allowed) -> tuple[Optional[str], Optional[str]]:
        raw = data.get(key)
        if raw is None:
            return None, None
        if not isinstance(raw, str) or raw.strip().lower() not in allowed:
            return None, f"{key} must be one of {', '.join(sorted(allowed))} or null"
        return raw.strip().lower(), None

    out: dict = {}
    for key, allowed in (
        ("cli", hstate.HEADLESS_CLIS),
        ("effort", hstate.EFFORT_VALUES),
        ("prompt_cache", hstate.CACHE_VALUES),
    ):
        value, err = _one(key, allowed)
        if err:
            return None, err
        out[key] = value

    worker_model = data.get("worker_model")
    if worker_model is not None:
        if not isinstance(worker_model, str) or not worker_model.strip():
            return None, "worker_model must be a non-empty string or null"
        worker_model = worker_model.strip()
    out["worker_model"] = worker_model
    return out, None


@app.route("/api/project/<project_id>/review/run-judges", methods=["POST"])
def project_review_run_judges(project_id):
    """Run tailored LLM judges over selected chapters (or the whole book).

    Two backends behind one route, sharing every guard below: ``api`` (metered,
    gated on ``cost_limit``) and ``headless`` (the subscription CLI wave, gated
    on an explicit confirmation of a fetched token estimate). Both persist
    through ``merge_judge_result``, so the Review tab's pips and the reader's
    findings look the same whichever ran.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    from src.judges import ScopeError, build_judge_context, build_targets
    from src.judges.registry import available_judges, resolve_suite

    data = request.json or {}
    backend = str(data.get("backend") or "api").strip().lower()
    if backend not in _JUDGE_BACKENDS:
        return jsonify({
            "error": f"backend must be one of {', '.join(_JUDGE_BACKENDS)}"
        }), 400

    chapter_ids, err = _parse_chapter_ids(data)
    if err:
        return jsonify({"error": err}), 400

    # The ``prose`` suite, not ``REVIEW_JUDGE_TYPES``: that tuple is the reader's
    # *display* categories (it decides which pips render and which issues anchor
    # to a sentence), and adding ``editorial`` to it silently widened this
    # default to the most expensive judge plus its whole adjudication wave —
    # which is precisely what ``registry._BUILTIN_SUITES`` keeps out of
    # ``default`` and ``prose`` on purpose. The dashboard always sends
    # ``judges``, so the only caller this reaches is a scripted one, which is
    # the caller least able to notice the bill.
    judge_names = data.get("judges") or resolve_suite("prose")
    if not isinstance(judge_names, list) or not judge_names:
        return jsonify({"error": "judges must be a non-empty list"}), 400
    known = set(available_judges())
    unknown = [j for j in judge_names if j not in known]
    if unknown:
        return jsonify({"error": f"Unknown judges: {', '.join(map(str, unknown))}"}), 400

    scopes = ["book"] if chapter_ids is None else [f"chapter:{c}" for c in chapter_ids]
    targets = []
    seen: set[str] = set()
    skipped: list[dict[str, str]] = []
    for scope in scopes:
        try:
            for target in build_targets(project_dir, scope):
                if target.id not in seen:
                    seen.add(target.id)
                    targets.append(target)
        except (ScopeError, NotImplementedError, FileNotFoundError, ValueError) as exc:
            # One untranslated chapter in a multi-chapter selection is a reason
            # to leave that chapter out, not to refuse the whole run. The Review
            # table lists untranslated chapters, so ticking one is easy — and the
            # coded sibling above already skips rather than aborts.
            skipped.append({"scope": scope, "error": str(exc)})
    if not targets:
        return jsonify({
            "error": skipped[0]["error"] if skipped else "No translated chunks in scope",
            "skipped": skipped,
        }), 400

    # The address-map precheck lives in the shared context builder; its error
    # strings already name the `harness.py address-map` fix, so pass them
    # through verbatim rather than paraphrasing them here. The judge model /
    # provider are the API path's; on the CLI path the worker model *is* the
    # model, so recording an API one in the manifest would misreport the run.
    context, ctx_error = build_judge_context(
        project_dir,
        judge_names,
        (data.get("model") or None) if backend == "api" else None,
        (data.get("provider") or None) if backend == "api" else None,
    )
    if ctx_error:
        return jsonify({"error": ctx_error}), 409

    live_scopes = [s for s in scopes if s not in {sk["scope"] for sk in skipped}]
    if backend == "headless":
        return _run_judges_headless(
            project_id, project_dir, data, judge_names, live_scopes, targets,
            context, skipped,
        )
    return _run_judges_api(
        project_id, project_dir, data, judge_names, live_scopes, targets,
        context, skipped,
    )


def _adjudicate_editorial(
    project_dir, scopes, emit, *, backend, context,
    cli=None, worker_model=None, effort=None, prompt_cache="auto",
):
    """Pass 2 of the editorial judge; see :func:`src.judges.sweep.adjudicate_editorial`."""
    from src.judges import sweep

    return sweep.adjudicate_editorial(
        project_dir, scopes, emit, backend=backend, context=context,
        cli=cli, worker_model=worker_model, effort=effort, prompt_cache=prompt_cache,
    )


def _editorial_pass_two_cost(targets, context, data):
    """Upper bound on what the editorial judge's second pass could cost.

    Quoted *before* pass 1 runs, so there are no candidates to price: the bound
    assumes every chunk comes back carrying its full findings budget. Real
    chunks average one or two findings against a floor of two, so it reads high
    — the only safe direction for a gate that has to hold for a run the user
    approves once and then cannot be asked about again.
    """
    from src.judges import editorial_wave as wave

    word_counts = {
        t.id: len((t.translated_text or "").split()) for t in targets
    }
    return wave.estimate_cost_bound(
        word_counts, context,
        data.get("model") or None, data.get("provider") or None,
    )


def _run_judges_api(
    project_id, project_dir, data, judge_names, scopes, targets, context, skipped
):
    """Metered API backend: one LLM call per (target, judge), behind a $ gate."""
    from src.judges import estimate_suite_cost

    try:
        cost_limit = float(data.get("cost_limit", _JUDGE_COST_LIMIT_DEFAULT))
    except (TypeError, ValueError):
        return jsonify({"error": "cost_limit must be a number"}), 400

    estimated_cost = estimate_suite_cost(judge_names, targets, context)
    # The editorial judge's run is not over when its findings land, and the same
    # confirmation has to cover both passes — the second one starts inside a
    # background job, where there is nobody left to ask.
    adjudication_cost = 0.0
    if "editorial" in judge_names:
        adjudication_cost = _editorial_pass_two_cost(targets, context, data)
        estimated_cost += adjudication_cost
    # An explicit flag, not `cost_limit: 0` relying on `estimated_cost > limit`:
    # a zero-priced provider in llm_config.json makes `0.0 > 0` false, and the
    # "estimate" would silently start a real metered run.
    if data.get("dry_run"):
        return jsonify({
            "ok": True,
            "status": "estimate",
            "estimated_cost": estimated_cost,
            "adjudication_cost": round(adjudication_cost, 6),
            "cost_limit": cost_limit,
            "target_count": len(targets),
            "judges": judge_names,
            "skipped": skipped,
        })
    if estimated_cost > cost_limit and not data.get("confirm"):
        return jsonify({
            "ok": True,
            "status": "needs_confirm",
            "estimated_cost": estimated_cost,
            "adjudication_cost": round(adjudication_cost, 6),
            "cost_limit": cost_limit,
            "target_count": len(targets),
            "judges": judge_names,
            "skipped": skipped,
        })

    total = len(targets) * len(judge_names)

    def body(emit):
        # Through the module, not the re-export: ``run_judge`` is the seam every
        # judge call goes through, and it stays substitutable that way.
        from src.judges import runner as judge_runner
        from web_ui.evaluations import merge_judge_result

        done = 0
        spent = 0.0
        errors: list[str] = []
        for target in targets:
            for judge_name in judge_names:
                done += 1
                try:
                    result = judge_runner.run_judge(judge_name, target, context)
                    payload = result.model_dump(mode="json")
                    if result.target_type == "chunk":
                        merge_judge_result(project_dir, target.id, judge_name, payload)
                    if not result.passed and result.metadata.get("error"):
                        errors.append(f"{target.id}/{judge_name}: {result.metadata['error']}")
                except Exception as exc:  # noqa: BLE001 - persist failures are not fatal
                    app.logger.exception(
                        "Review judges: %s on %s failed", judge_name, target.id,
                    )
                    errors.append(f"{target.id}/{judge_name}: {exc}")
                spent += estimate_suite_cost([judge_name], [target], context)
                emit(
                    "target_done", target_id=target.id, judge=judge_name,
                    index=done, total=total, estimated_cost=round(spent, 6),
                )

        adjudication = None
        if "editorial" in judge_names:
            adjudication, adj_errors = _adjudicate_editorial(
                project_dir, scopes, emit, backend="api", context=context,
            )
            errors += adj_errors

        return {
            "ran": done, "total": total,
            "estimated_cost": round(spent, 6),
            "adjudication": adjudication,
            "error_count": len(errors), "errors": errors[:5],
        }

    conflict_response = _lock_conflict(project_dir)
    if conflict_response is not None:
        return conflict_response

    try:
        job_id = jobs.start_job(
            project_id, "review-judges", _locked_body(project_dir, "review-judges", body)
        )
    except jobs.JobConflict as conflict:
        return jsonify({"error": str(conflict), "job_id": conflict.job_id}), 409

    return jsonify({
        "ok": True,
        "status": "started",
        "job_id": job_id,
        "total": total,
        "target_count": len(targets),
        "estimated_cost": estimated_cost,
        "skipped": skipped,
    })


def _run_judges_headless(
    project_id, project_dir, data, judge_names, scopes, targets, context, skipped
):
    """Subscription CLI backend: the same judges, run as one headless wave.

    Three states, and the order matters. Without ``estimate`` or ``confirm`` this
    returns ``needs_confirm`` and starts nothing: unlike the API path there is no
    threshold below which a run is cheap enough to skip the gate, because what is
    being spent is a subscription's context budget and the only honest number for
    it is a fetched estimate. ``estimate`` projects the tokens with zero spawns.
    ``confirm`` runs ``prepare`` -> ``fanout`` -> ``commit(persist=True)`` as one
    background job. ``dry_run`` is the API path's spelling of ``estimate`` and
    outranks ``confirm``, so a body carrying both spends nothing.

    Both spending states share two gates *before* either touches disk: a 409 when
    the project already has a job running (``prepare`` is destructive, so a second
    request would unlink drafts mid-wave), and the CLI preflight (binary, login,
    and the Cursor ``--model`` check). Neither belongs inside the job body —
    failing there means the operator has already watched a job modal open.
    """
    from src.harness.headless import preflight_error
    from src.harness.profile import resolve_profile
    from src.judges import subagent

    overrides, err = _parse_headless_overrides(data)
    if err:
        return jsonify({"error": err}), 400
    cli = overrides["cli"]
    worker_model = overrides["worker_model"]
    effort = overrides["effort"]
    prompt_cache = overrides["prompt_cache"]

    # `dry_run` is the API path's estimate-only flag. Honour it here rather than
    # ignoring it: a body carrying both `dry_run` and `confirm` is a caller that
    # said "don't spend", and silently spending against a dry-run flag is the
    # wrong way to resolve that contradiction.
    dry_run = bool(data.get("dry_run"))
    want_estimate = bool(data.get("estimate")) or dry_run
    want_run = bool(data.get("confirm")) and not dry_run
    if not want_estimate and not want_run:
        return jsonify({
            "ok": True,
            "status": "needs_confirm",
            "target_count": len(targets),
            "judges": judge_names,
            "skipped": skipped,
        })

    # Both gates below run `prepare`, which is destructive: it unlinks drafts and
    # rewrites manifest.json. Firing one while a wave is in fanout/commit deletes
    # work in flight and swaps the manifest out from under it, so `commit` lands
    # on missing drafts and a manifest it never fanned out. `start_job` already
    # refuses a second run, but only *after* this request has done its damage —
    # and only on the confirm path. One guard, both gates, before either the
    # preflight probe or the first unlink.
    running = jobs.active_job(project_id)
    if running:
        return jsonify({
            "error": "A review job is already running for this project.",
            "job_id": running,
        }), 409

    # Only to know which binary to preflight and which family to label the
    # commit with — the overrides below still go down as the caller sent them,
    # `None` and all, so `prepare` resolves them itself (and `cli_source` keeps
    # telling the truth about who chose).
    prof = resolve_profile(
        project_dir,
        command="judges",
        cli=cli,
        worker_model=worker_model,
        effort=effort,
    )

    def _prepare():
        return subagent.prepare(
            project_dir,
            judge_names,
            scopes,
            context=context,
            cli=cli,
            worker_model=worker_model,
            effort=effort,
        )

    # Fail closed *here*, for both gates. `fanout(estimate=True)` returns before
    # the launcher runs its preflight, so an estimate on a logged-out CLI would
    # read as a green light; and a confirmed run reaches the launcher only from
    # inside the job body, i.e. after the destructive `prepare` — the operator
    # sees a job modal, then "Stopped", with drafts already gone. The model goes
    # in too: a bogus Cursor id is rejected by the same launcher, one step later.
    auth_error = preflight_error(prof.cli, model=prof.worker_model)
    if auth_error:
        return jsonify({
            "error": auth_error,
            "effective": prof.to_payload(),
        }), 409

    if want_estimate:
        try:
            _prepare()
            out = subagent.fanout(project_dir, estimate=True, cache=prompt_cache)
        except (OSError, ValueError, NotImplementedError) as exc:
            app.logger.exception("Judge estimate failed for %s", project_id)
            return jsonify({"error": f"Could not estimate: {exc}"}), 400
        if out.get("error"):
            return jsonify({"error": out["error"]}), 400
        estimate = out.get("estimate") or {}
        # Pass 2 cannot be measured before pass 1 has proposed anything, so it is
        # quoted as a ceiling: one job per chunk in scope (a chunk pass 1 finds
        # clean costs nothing) at this pipeline's own measured per-job baseline.
        # Announcing the shape is what stops the second wave arriving as a
        # surprise on a subscription's context budget.
        adjudication = None
        if "editorial" in judge_names:
            from src.judges import editorial_wave as wave

            adj_baseline, adj_source = wave.baseline_for(
                project_dir, prof.cli, prof.worker_model
            )
            adjudication = {
                "jobs_max": len(targets),
                "tokens_max": len(targets) * adj_baseline,
                "baseline_tokens": adj_baseline,
                "baseline_source": adj_source,
            }
        return jsonify({
            "ok": True,
            "status": "estimate",
            "adjudication": adjudication,
            # Relayed whole: `baseline_tokens` means nothing without `cli`, and
            # `effort` means nothing without `effort_channel`.
            "effective": out.get("effective") or prof.to_payload(),
            "jobs": estimate.get("jobs", 0),
            "prompt_tokens": estimate.get("prompt_tokens", 0),
            "projected_tokens": estimate.get("projected_tokens", 0),
            # Null, not 0, when this worker model has no logged jobs yet.
            "output_tokens": estimate.get("output_tokens"),
            "output_source": estimate.get("output_source"),
            "baseline_tokens": estimate.get("baseline_tokens", 0),
            "baseline_source": estimate.get("baseline_source"),
            "argv": estimate.get("argv") or [],
            "cache": estimate.get("cache"),
            "warnings": out.get("warnings") or [],
            "target_count": len(targets),
            "judges": judge_names,
            "skipped": skipped,
        })

    # One job per project, so the whole cycle runs inside one body — same shape
    # as the API path, and the same guaranteed terminal `complete`.
    total = len(targets) * len(judge_names)

    def body(emit):
        from src.judges import sweep

        return sweep.run_headless_sweep(
            project_dir, judge_names, scopes, emit,
            context=context, cli=cli, worker_model=worker_model, effort=effort,
            prompt_cache=prompt_cache, default_cli=prof.cli, total_hint=total,
        )

    conflict_response = _lock_conflict(project_dir)
    if conflict_response is not None:
        return conflict_response

    try:
        job_id = jobs.start_job(
            project_id, "review-judges", _locked_body(project_dir, "review-judges", body)
        )
    except jobs.JobConflict as conflict:
        return jsonify({"error": str(conflict), "job_id": conflict.job_id}), 409

    return jsonify({
        "ok": True,
        "status": "started",
        "job_id": job_id,
        "total": total,
        "target_count": len(targets),
        "backend": "headless",
        "effective": prof.to_payload(),
        "skipped": skipped,
    })

@app.route(
    "/api/project/<project_id>/review/adjudicate-editorial", methods=["POST"]
)
def project_review_adjudicate_editorial(project_id):
    """Run the editorial judge's second pass alone, over what pass 1 left behind.

    The Review tab runs both passes as one job, so this is a **repair** surface
    rather than a step in the normal flow: it is for a wave that died between
    the passes, for drafts a fan-out never answered, and for a book whose pass 1
    was run from ``run_judges.py`` on the command line. The banner that offers it
    appears only when ``review-status`` reports unadjudicated chunks.

    Unlike pass 1's gate, this one quotes an **exact** number rather than a
    ceiling: the candidates already exist, so ``prepare`` prices the real
    prompts. Everything else — the three states, the job lock before the
    destructive ``prepare``, the CLI preflight — is the pass-1 gate's shape,
    because it is the same wave with a shorter manifest.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    from src.judges import ScopeError, build_judge_context
    from src.judges import editorial_wave as wave

    data = request.json or {}
    backend = str(data.get("backend") or "api").strip().lower()
    if backend not in _JUDGE_BACKENDS:
        return jsonify({
            "error": f"backend must be one of {', '.join(_JUDGE_BACKENDS)}"
        }), 400

    chapter_ids, err = _parse_chapter_ids(data)
    if err:
        return jsonify({"error": err}), 400
    scopes = ["book"] if chapter_ids is None else [f"chapter:{c}" for c in chapter_ids]

    context, ctx_error = build_judge_context(
        project_dir,
        ["editorial"],
        (data.get("model") or None) if backend == "api" else None,
        (data.get("provider") or None) if backend == "api" else None,
    )
    if ctx_error:
        return jsonify({"error": ctx_error}), 409

    try:
        pending, _skipped = wave.collect_pending(project_dir, scopes)
    except (ScopeError, NotImplementedError, FileNotFoundError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    if not pending:
        # Not an error. The banner can be a poll behind, or another session may
        # have finished the work — a request that is correct and merely
        # unnecessary should not read as a failure.
        return jsonify({"ok": True, "status": "nothing_pending", "target_count": 0})

    # Priced before the gate rather than inside the spending branch: the
    # `needs_confirm` the Run button hits first has to carry the number it is
    # asking about, and pricing costs nothing — the candidates already exist, so
    # this renders real prompts rather than guessing at a ceiling.
    cost_limit = _JUDGE_COST_LIMIT_DEFAULT
    estimated_cost = 0.0
    if backend == "api":
        try:
            cost_limit = float(data.get("cost_limit", _JUDGE_COST_LIMIT_DEFAULT))
        except (TypeError, ValueError):
            return jsonify({"error": "cost_limit must be a number"}), 400
        estimated_cost = wave.estimate_cost(
            pending, context, data.get("model") or None, data.get("provider") or None
        )

    dry_run = bool(data.get("dry_run"))
    want_estimate = bool(data.get("estimate")) or dry_run
    want_run = bool(data.get("confirm")) and not dry_run
    if not want_estimate and not want_run:
        return jsonify({
            "ok": True,
            "status": "needs_confirm",
            "target_count": len(pending),
            "backend": backend,
            "estimated_cost": estimated_cost,
            "cost_limit": cost_limit,
        })

    if backend == "api":
        if want_estimate:
            return jsonify({
                "ok": True,
                "status": "estimate",
                "estimated_cost": estimated_cost,
                "cost_limit": cost_limit,
                "target_count": len(pending),
            })

        def body(emit):
            summary, errors = _adjudicate_editorial(
                project_dir, scopes, emit, backend="api", context=context,
            )
            return {
                "ran": summary["chunks"] - summary["unverified"],
                "total": summary["chunks"] or len(pending),
                "adjudication": summary,
                "error_count": len(errors),
                "errors": errors[:5],
            }

        started_extra = {"estimated_cost": estimated_cost}
    else:
        from src.harness.headless import preflight_error
        from src.harness.profile import resolve_profile

        overrides, err = _parse_headless_overrides(data)
        if err:
            return jsonify({"error": err}), 400
        cli = overrides["cli"]
        worker_model = overrides["worker_model"]
        effort = overrides["effort"]
        prompt_cache = overrides["prompt_cache"]

        # Both gates below run `prepare`, which unlinks drafts and rewrites
        # manifest.json. Firing one while a wave is in fanout/commit deletes work
        # in flight, so the check has to happen before either gate touches disk —
        # `start_job` refuses a second run only on the confirm path, and only
        # after this request has already done its damage.
        running = jobs.active_job(project_id)
        if running:
            return jsonify({
                "error": "A review job is already running for this project.",
                "job_id": running,
            }), 409

        prof = resolve_profile(
            project_dir,
            command="judges",
            cli=cli,
            worker_model=worker_model,
            effort=effort,
        )
        # Fail closed here, for both gates: a logged-out CLI would otherwise read
        # as a green light on the estimate, and on the confirm path the launcher
        # is not reached until after the destructive `prepare`.
        auth_error = preflight_error(prof.cli, model=prof.worker_model)
        if auth_error:
            return jsonify({
                "error": auth_error,
                "effective": prof.to_payload(),
            }), 409

        if want_estimate:
            try:
                prep = wave.prepare(
                    project_dir, scopes, context=context,
                    cli=cli, worker_model=worker_model, effort=effort, quiet=True,
                )
            except (OSError, ValueError, NotImplementedError) as exc:
                app.logger.exception("Adjudication estimate failed for %s", project_id)
                return jsonify({"error": f"Could not estimate: {exc}"}), 400
            if prep.get("status") == "error":
                return jsonify({"error": prep.get("error")}), 400
            usage = prep.get("usage_summary") or {}
            # Keyed the way the pass-1 estimate is, so the modal renders both
            # with one function rather than growing a second shape to maintain.
            return jsonify({
                "ok": True,
                "status": "estimate",
                "effective": prep.get("effective") or prof.to_payload(),
                "jobs": usage.get("chunks", 0),
                "candidates": usage.get("candidates", 0),
                "prompt_tokens": usage.get("estimated_prompt_tokens", 0),
                "projected_tokens": usage.get("estimated_headless_tokens", 0),
                "output_tokens": usage.get("estimated_output_tokens"),
                "output_source": usage.get("estimated_output_source"),
                "baseline_tokens": usage.get("headless_baseline_tokens", 0),
                "baseline_source": usage.get("headless_baseline_source"),
                "warnings": prep.get("warnings") or [],
                "target_count": len(pending),
            })

        def body(emit):
            summary, errors = _adjudicate_editorial(
                project_dir, scopes, emit, backend="headless", context=context,
                cli=cli, worker_model=worker_model, effort=effort,
                prompt_cache=prompt_cache or "auto",
            )
            return {
                "ran": summary["chunks"] - summary["unverified"],
                "total": summary["chunks"] or len(pending),
                "adjudication": summary,
                "error_count": len(errors),
                "errors": errors[:5],
            }

        started_extra = {"effective": prof.to_payload()}

    conflict_response = _lock_conflict(project_dir)
    if conflict_response is not None:
        return conflict_response

    try:
        job_id = jobs.start_job(
            project_id, "review-adjudicate", _locked_body(project_dir, "review-adjudicate", body)
        )
    except jobs.JobConflict as conflict:
        return jsonify({"error": str(conflict), "job_id": conflict.job_id}), 409

    return jsonify({
        "ok": True,
        "status": "started",
        "job_id": job_id,
        "total": len(pending),
        "target_count": len(pending),
        "backend": backend,
        **started_extra,
    })

@app.route("/api/project/<project_id>/jobs/<job_id>/sse")
def project_job_sse(project_id, job_id):
    """Generic SSE stream for a job started by :mod:`web_ui.jobs`."""
    from flask import Response

    if not _safe_id(project_id) or not _safe_id(job_id):
        return "Bad request", 400
    job = jobs.get_job(job_id)
    if job is None or job["project_id"] != project_id:
        return "Job not found", 404

    return Response(
        jobs.stream_job(job_id),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route(
    "/api/project/<project_id>/evaluations/summary",
    methods=["GET"],
)
def project_evaluations_summary(project_id):
    """Return a per-chunk summary map for badge rendering."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400

    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    try:
        summary = load_project_summary(project_dir)
    except Exception as e:
        app.logger.exception("Summary walk failed for project %s", project_id)
        return jsonify({"error": str(e)}), 500

    by_chapter: dict[str, dict[str, int]] = {}
    for chunk_id, counts in summary.items():
        chapter_id = _chapter_id_from_chunk_id(chunk_id)
        if not chapter_id:
            continue
        bucket = by_chapter.setdefault(chapter_id, {"errors": 0, "warnings": 0, "info": 0})
        bucket["errors"] += counts.get("errors", 0) or 0
        bucket["warnings"] += counts.get("warnings", 0) or 0
        bucket["info"] += counts.get("info", 0) or 0

    return jsonify({"ok": True, "summary": summary, "by_chapter": by_chapter})


@app.route("/read/<project_id>/<chapter>/chunk/<chunk_id>/edit")
def chunk_editor_view(project_id, chapter, chunk_id):
    """Render the full-textarea editor for a single chunk's translated text."""
    t = _reader_strings()
    if not _safe_id(project_id) or not _safe_id(chapter) or not _safe_id(chunk_id):
        return "Bad request", 400

    derived_chapter = _chapter_id_from_chunk_id(chunk_id)
    if derived_chapter != chapter:
        return "Chunk does not belong to chapter", 400

    project_dir = _resolve_project_dir(project_id)
    chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
    if not chunk_path.exists():
        return "Chunk not found", 404

    try:
        chunk = load_chunk(chunk_path)
    except Exception as e:
        return f"Failed to load chunk: {e}", 500

    anchor_idx = request.args.get("anchor_idx", "")
    anchor_text = request.args.get("anchor", "")
    # The quotation board opens the editor at a card's sentence and wants the
    # user back on that card afterwards. Only that page, of this book, is a
    # place to return to: anything else falls back to the reader.
    return_to = _board_return_to(project_id, request.args.get("return_to", ""))
    pending = _chapter_has_pending_corrections(project_dir, chapter)

    try:
        mtime = chunk_path.stat().st_mtime
    except OSError:
        mtime = 0.0

    return render_template(
        "chunk_edit.html",
        project_id=project_id,
        project_title=_project_title(project_id),
        chapter=chapter,
        chunk_id=chunk_id,
        chunk_position=chunk.position,
        translated_text=chunk.translated_text or "",
        source_text=chunk.source_text,
        overlap_start=chunk.metadata.overlap_start,
        overlap_end=chunk.metadata.overlap_end,
        mtime=mtime,
        anchor_idx=anchor_idx,
        anchor_text=anchor_text,
        return_to=return_to,
        pending_corrections=pending,
        t=t,
        lang=_get_ui_lang(),
    )


@app.route("/api/chunk/<project_id>/<chunk_id>/edit", methods=["POST"])
def save_chunk_edit(project_id, chunk_id):
    """Persist a full-chunk text edit: update chunk, recombine, realign."""
    if not _safe_id(project_id) or not _safe_id(chunk_id):
        return jsonify({"error": "Invalid ID"}), 400

    chapter_id = _chapter_id_from_chunk_id(chunk_id)
    if not chapter_id or not _safe_id(chapter_id):
        return jsonify({"error": "Cannot derive chapter from chunk_id"}), 400

    data = request.json or {}
    new_text = data.get("translated_text")
    expected_mtime = data.get("expected_mtime")

    if not isinstance(new_text, str) or not new_text.strip():
        return jsonify({"error": "translated_text is required"}), 400

    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
    if not chunk_path.exists():
        return jsonify({"error": "Chunk not found"}), 404

    # Concurrency check
    try:
        current_mtime = chunk_path.stat().st_mtime
    except OSError as e:
        return jsonify({"error": f"Cannot stat chunk file: {e}"}), 500
    if expected_mtime is not None:
        try:
            if abs(float(expected_mtime) - current_mtime) > 1e-6:
                return jsonify({
                    "error": "Chunk was modified by another process. Reload and try again.",
                }), 409
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid expected_mtime"}), 400

    try:
        chunk = load_chunk(chunk_path)
    except Exception as e:
        return jsonify({"error": f"Failed to load chunk: {e}"}), 500

    old_text = chunk.translated_text or ""

    # Guard: image placeholder set must be unchanged (order-preserving)
    old_tokens = _IMAGE_TOKEN_RE.findall(old_text)
    new_tokens = _IMAGE_TOKEN_RE.findall(new_text)
    if old_tokens != new_tokens:
        return jsonify({
            "error": (
                "[IMAGE:...] placeholders must not be added, removed, or reordered. "
                f"Expected {old_tokens}, got {new_tokens}."
            ),
        }), 400

    # Guard: overlap regions are read-only (combine_chunks would drop them anyway)
    overlap_start = chunk.metadata.overlap_start
    overlap_end = chunk.metadata.overlap_end
    if overlap_start > 0 and new_text[:overlap_start] != old_text[:overlap_start]:
        return jsonify({
            "error": (
                f"The first {overlap_start} characters overlap with the previous "
                "chunk and cannot be edited here."
            ),
        }), 400
    if overlap_end > 0 and new_text[-overlap_end:] != old_text[-overlap_end:]:
        return jsonify({
            "error": (
                f"The last {overlap_end} characters overlap with the next chunk "
                "and cannot be edited here."
            ),
        }), 400

    if new_text == old_text:
        return jsonify({"ok": True, "unchanged": True})

    try:
        result = _replace_chunk_translation(
            project_dir, project_id, chunk_id, chunk_path, chunk, new_text,
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _epub_chapter_coverage(project_dir: Path) -> list[dict]:
    """One row per split chapter: its id, name and whether every chunk is translated."""
    chunks_dir = project_dir / "chunks"
    chapters_dir = project_dir / "chapters"

    # Build per-chapter translation completeness from chunks
    chunk_index = {}  # chapter_id -> {total, translated}
    if chunks_dir.exists():
        for cf in sorted(chunks_dir.glob("*_chunk_*.json")):
            try:
                with open(cf, "r", encoding="utf-8") as f:
                    cdata = json.load(f)
                ch_id = cdata.get("chapter_id", "")
                if ch_id not in chunk_index:
                    chunk_index[ch_id] = {"total": 0, "translated": 0}
                chunk_index[ch_id]["total"] += 1
                if cdata.get("translated_text"):
                    chunk_index[ch_id]["translated"] += 1
            except (json.JSONDecodeError, OSError):
                pass

    # Enumerate chapters from the chapters dir (source files from split)
    chapters = []
    if chapters_dir.exists():
        for ch_file in sorted(chapters_dir.glob("chapter_*.txt")):
            ch_id = ch_file.stem
            info = chunk_index.get(ch_id, {"total": 0, "translated": 0})
            fully_translated = info["total"] > 0 and info["translated"] == info["total"]
            chapters.append({
                "id": ch_id,
                "name": ch_id.replace("_", " ").title(),
                "translated": fully_translated,
            })
    return chapters


@app.route("/api/project/<project_id>/epub-status")
def epub_status(project_id):
    """Return epub readiness: which chapters are fully translated.

    For a collection the counts run over every work, ``works`` has one line
    per work, and ``author_fallback`` / ``translator_fallback`` are what a
    blank field becomes (the works' own, joined).
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    coll = _collection_at(project_dir)
    extra: dict[str, Any] = {"is_collection": coll is not None}
    if coll is None:
        chapters = _epub_chapter_coverage(project_dir)
    else:
        lang = _get_ui_lang()
        chapters, works = [], []
        for member in coll.members:
            mdir = _member_dir(member.slug)
            rows = _epub_chapter_coverage(mdir) if mdir is not None else []
            chapters.extend({**row, "work": member.slug} for row in rows)
            works.append({
                "id": member.slug,
                "title": _work_title(member, lang),
                "missing": mdir is None,
                "translated": sum(1 for r in rows if r["translated"]),
                "total": len(rows),
            })
        # What src.book_metadata puts in a blank field at build time.
        from src.book_metadata import collection_defaults
        defaults = collection_defaults(project_dir)
        extra.update({
            "works": works,
            "author_fallback": defaults.get("author", ""),
            "translator_fallback": defaults.get("translator", ""),
        })

    translated_count = sum(1 for c in chapters if c["translated"])

    # Check if epub already exists
    config = _load_project_config(project_id)

    # Find existing epub (filename may be based on title, not folder name)
    epub_file = _built_epub(project_dir, "kindle")
    libre_file = _built_epub(project_dir, "libre")
    edition = config.get("edition") if isinstance(config.get("edition"), dict) else {}

    # Surface the cover image that ``src.epub_builder._resolve_cover`` will
    # auto-pick at build time, so the Export tab can render a thumbnail
    # preview. Mirrors the precedence used in epub_builder.
    images_dir = project_dir / "images"
    cover_filename = None
    cover_mtime = None
    if images_dir.exists():
        for name in ("cover.jpg", "cover.jpeg", "cover.png"):
            candidate = images_dir / name
            if candidate.exists():
                cover_filename = name
                try:
                    cover_mtime = int(candidate.stat().st_mtime)
                except OSError:
                    cover_mtime = None
                break

    return jsonify({
        "total_chapters": len(chapters),
        "translated_chapters": translated_count,
        "chapters": chapters,
        "epub_exists": epub_file is not None,
        "epub_filename": epub_file.name if epub_file else None,
        "libre_epub_filename": libre_file.name if libre_file else None,
        "edition_version": str(edition.get("version") or ""),
        "edition_status": str(edition.get("status") or ""),
        "title": config.get("title", ""),
        "spanish_title": config.get("spanish_title", ""),
        "author": config.get("author", ""),
        "translator": config.get("translator", ""),
        "description": config.get("description", ""),
        "rights": config.get("rights", ""),
        "source_title": config.get("source_title", ""),
        "publisher": config.get("publisher", ""),
        "cover_filename": cover_filename,
        "cover_mtime": cover_mtime,
        **extra,
    })


@app.route("/api/project/<project_id>/translator-note", methods=["GET"])
def get_translator_note(project_id):
    """Return the per-book translator note (heading + body)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    return jsonify(_load_translator_note(project_id))


@app.route("/api/project/<project_id>/translator-note", methods=["POST"])
def save_translator_note(project_id):
    """Persist the per-book translator note (heading + body)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    data = request.get_json(silent=True) or {}
    heading_raw = data.get("heading", "")
    body_raw = data.get("body", "")
    heading = "" if heading_raw is None else str(heading_raw)
    body = "" if body_raw is None else str(body_raw)

    if len(body.encode("utf-8")) > _TRANSLATOR_NOTE_BODY_MAX_BYTES:
        return jsonify({"error": "Body exceeds 100KB limit"}), 400

    _save_translator_note(project_id, heading, body)
    return jsonify({"ok": True})


_ABOUT_BOOK_FILE = "about_book.json"


@app.route("/api/project/<project_id>/about-book", methods=["GET"])
def get_about_book(project_id):
    """Return the per-book «Sobre este libro» page (heading + body; blank when unset)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    return jsonify(_load_page_sidecar(project_id, _ABOUT_BOOK_FILE))


@app.route("/api/project/<project_id>/about-book", methods=["POST"])
def save_about_book(project_id):
    """Persist the per-book «Sobre este libro» page (heading + body)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    data = request.get_json(silent=True) or {}
    heading = "" if data.get("heading") is None else str(data.get("heading"))
    body = "" if data.get("body") is None else str(data.get("body"))
    if len(body.encode("utf-8")) > _TRANSLATOR_NOTE_BODY_MAX_BYTES:
        return jsonify({"error": "Body exceeds 100KB limit"}), 400
    _save_page_sidecar(project_id, _ABOUT_BOOK_FILE, heading, body)
    return jsonify({"ok": True})


_SITE_TEXT_KEYS = ("adaptations", "parent_notes")


@app.route("/api/project/<project_id>/site-metadata", methods=["GET"])
def get_site_metadata(project_id):
    """Return the book page's site-only fields (forms, adaptations, parent notes)
    and the form choices the Export tab offers."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    from src.book_metadata import FORMS, load_site_metadata
    return jsonify({
        **load_site_metadata(project_dir),
        "form_choices": [{"code": code, "label": label} for code, label in FORMS],
    })


@app.route("/api/project/<project_id>/site-metadata", methods=["POST"])
def save_site_metadata(project_id):
    """Persist any of ``forms``, ``adaptations``, ``parent_notes`` to project.json.

    A key left out of the request is left alone; a blank text or an empty
    ``forms`` removes the key. An unknown form code is refused.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404
    from src.book_metadata import normalize_forms, unknown_forms

    data = request.get_json(silent=True) or {}
    updates: dict = {}
    if "forms" in data:
        forms = data.get("forms") or []
        if not isinstance(forms, list):
            return jsonify({"error": "forms must be a list"}), 400
        bad = unknown_forms(forms)
        if bad:
            return jsonify({"error": f"Unknown forms: {', '.join(bad)}"}), 400
        updates["forms"] = normalize_forms(forms)
    for key in _SITE_TEXT_KEYS:
        if key in data:
            text = "" if data.get(key) is None else str(data.get(key)).strip()
            if len(text.encode("utf-8")) > _TRANSLATOR_NOTE_BODY_MAX_BYTES:
                return jsonify({"error": f"{key} exceeds 100KB limit"}), 400
            updates[key] = text

    config = _load_project_config(project_id)
    before = dict(config)
    for key, value in updates.items():
        if value:
            config[key] = value
        else:
            config.pop(key, None)
    if config != before:
        _save_project_config(project_id, config)
    return jsonify({"ok": True})


# Shared with src.epub_builder's default output path, so the CLI builds and
# this route write the same <Spanish title>.epub (or libre/<site_slug>.epub).
from src.epub_builder import TARGETS as _EPUB_TARGETS, default_epub_path as _default_epub_path  # noqa: E402
from src.epub_builder import epub_filename as _epub_filename  # noqa: E402,F401


def _built_epub(project_dir: Path, target: str) -> Optional[Path]:
    """The newest EPUB of ``target``: ``*.epub`` in the project folder for
    Kindle, ``libre/*.epub`` for the free-library build."""
    folder = project_dir / "libre" if target == "libre" else project_dir
    epub_files = list(folder.glob("*.epub"))
    return max(epub_files, key=lambda p: p.stat().st_mtime) if epub_files else None


@app.route("/api/project/<project_id>/build-epub", methods=["POST"])
def build_epub_route(project_id):
    """Build EPUB from translated chapters.

    Translator-note data flow (per ENG REVIEW decision 1C):
        request.body.{translator_heading, translator_note}
            -> _save_translator_note(...)            # disk = source of truth
            -> _load_translator_note(...)            # round-trip back
            -> build_epub(..., translator_note_*)    # appended as final chapter

    Everything else the form sends (metadata, «Sobre este libro», the
    edition) is written to disk first, then the build reads it back through
    ``src.book_metadata.epub_kwargs`` like every other build path.
    ``target`` is ``kindle`` (default) or ``libre``.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    data = request.get_json(silent=True) or {}
    target = str(data.get("target") or "kindle")
    if target not in _EPUB_TARGETS:
        return jsonify({"error": f"Unknown target {target!r}"}), 400
    config = _load_project_config(project_id)
    # Same resolver every other build path uses (src.book_metadata): the
    # request wins, then project.json, then the harness config / ingest report.
    from src.book_metadata import load_book_metadata
    book_meta = load_book_metadata(project_dir)
    title = data.get("title") or book_meta["title"] or project_id
    author = data.get("author") or book_meta["author"]
    language = data.get("language") or book_meta["language"]

    # Optional Dublin Core metadata: request body wins, otherwise fall back to
    # project.json. Persist whatever the form submitted so re-exports keep the
    # same metadata without retyping (mirrors the translator-note pattern).
    metadata_keys = ("translator", "description", "rights", "source_title", "publisher")
    config_dirty = False
    for key in metadata_keys:
        if key in data:
            val = "" if data.get(key) is None else str(data.get(key)).strip()
            if config.get(key, "") != val:
                config[key] = val
                config_dirty = True
    # The edition: a blank version clears it.
    if isinstance(data.get("edition"), dict):
        version = str(data["edition"].get("version") or "").strip()
        status = str(data["edition"].get("status") or "").strip()
        edition = {"version": version, "status": status} if version else None
        if config.get("edition") != edition:
            if edition is None:
                config.pop("edition", None)
            else:
                config["edition"] = edition
            config_dirty = True
    # Also persist author/Spanish title when supplied so the form is the source of truth.
    # Only what the form sent: a resolver fallback must not get written back.
    # The form's Title is the EPUB's (Spanish) title, so it lands in
    # spanish_title; ``title`` is the English one the reader shows and only the
    # dashboard's Save Title edits it. An untranslated pre-fill (the form falls
    # back to ``title`` when spanish_title is unset) is not copied across.
    form_title = data.get("title") or ""
    if form_title and not config.get("spanish_title") and form_title == config.get("title"):
        form_title = ""
    for key, val in (("author", data.get("author") or ""), ("spanish_title", form_title)):
        if val and config.get(key, "") != val:
            config[key] = val
            config_dirty = True
    if config_dirty:
        _save_project_config(project_id, config)
    # Optional chapter heading synthesis config; request body wins, otherwise
    # build_epub will read it from project.json.
    chapter_heading_config = data.get("chapter_heading")
    if not isinstance(chapter_heading_config, dict):
        chapter_heading_config = None

    # Persist any translator-note edits sent with this build request so disk
    # is always the source of truth (ENG REVIEW decision 1A).
    if "translator_heading" in data or "translator_note" in data:
        h_raw = data.get("translator_heading", "")
        b_raw = data.get("translator_note", "")
        h = "" if h_raw is None else str(h_raw)
        b = "" if b_raw is None else str(b_raw)
        if len(b.encode("utf-8")) > _TRANSLATOR_NOTE_BODY_MAX_BYTES:
            return jsonify({"error": "Translator note body exceeds 100KB limit"}), 400
        _save_translator_note(project_id, h, b)
    if "about_heading" in data or "about_body" in data:
        h = "" if data.get("about_heading") is None else str(data.get("about_heading"))
        b = "" if data.get("about_body") is None else str(data.get("about_body"))
        if len(b.encode("utf-8")) > _TRANSLATOR_NOTE_BODY_MAX_BYTES:
            return jsonify({"error": "Sobre este libro body exceeds 100KB limit"}), 400
        _save_page_sidecar(project_id, _ABOUT_BOOK_FILE, h, b)

    coll = _collection_at(project_dir)
    if coll is not None:
        # The volume: what the form sent is on disk now, and the collection
        # build reads its metadata and translator note from there, with each
        # work's own author and original title.
        from src.epub_builder import build_collection_epub
        try:
            built = build_collection_epub(
                coll.path, allow_partial=bool(data.get("allow_partial")), target=target)
        except (ValueError, FileNotFoundError) as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            return jsonify({"error": str(e)}), 500
        return jsonify({
            "ok": True,
            "filename": built.path.name,
            "size_bytes": built.path.stat().st_size,
            "chapters_included": sum(len(w["included"]) for w in built.works),
            "works": built.works,
            "skipped": sum(len(w["skipped"]) for w in built.works),
            "endnotes": built.endnotes,
        })

    note = _load_translator_note(project_id)

    try:
        from src.book_metadata import epub_kwargs
        from src.epub_builder import build_epub_from_chunks
        # Disk is current now, so the shared resolver sees what the form sent.
        # The note still comes from _load_translator_note, whose template
        # fallback the resolver does not have.
        kwargs = epub_kwargs(
            project_dir, title=title, author=author, language=language,
            translator_note_heading=note.get("heading", ""),
            translator_note_body=note.get("body", ""),
        )
        result = build_epub_from_chunks(
            project_path=project_dir,
            output_path=_default_epub_path(
                project_dir, kwargs["title"], target=target, site_slug=kwargs.get("site_slug")),
            chapter_heading_config=chapter_heading_config,
            target=target,
            **kwargs,
        )
        epub_path = result.path

        size_bytes = epub_path.stat().st_size

        return jsonify({
            "ok": True,
            "target": target,
            "filename": epub_path.name,
            "size_bytes": size_bytes,
            "chapters_included": len(result.included),
        })
    except json.JSONDecodeError as e:
        return jsonify({"error": f"Corrupt chunk file: {e}"}), 500
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/project/<project_id>/download-epub")
def download_epub(project_id):
    """Serve the built EPUB file for download (``?target=libre`` for the free build)."""
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    target = request.args.get("target", "kindle")
    if target not in _EPUB_TARGETS:
        return jsonify({"error": f"Unknown target {target!r}"}), 400
    # The most recently modified epub of that target
    epub_file = _built_epub(project_dir, target)
    if epub_file is None:
        return jsonify({"error": "EPUB not found. Build it first."}), 404
    return send_from_directory(str(epub_file.parent), epub_file.name, as_attachment=True)


# ============================================================================
# Review inbox - the cross-book annotation funnel
# ============================================================================
#
# Generating annotation reviews was never the bottleneck: the logged jobs median
# under ten seconds each, so the whole backlog is minutes of machine time. What
# stalled was *landing* them - `review.apply` was reachable only from a chat
# session, one book at a time, and the last hand-run pass applied 9 of the ~48
# resolutions it produced. This page is the other end of that funnel: every
# book's outstanding plan on one screen, with a checkbox per resolution.
#
# Nothing here reviews anything. It renders `review.apply(dry_run=True)` - the
# plan that already exists on disk - and hands a selection back to
# `review.apply(select=...)` or `review.apply(reject=...)`, which is the only
# writer and re-checks each note against its live text before touching it.
#
# A row therefore leaves this page one of three ways: applied, rejected, or
# edited in the reader. All three are the same underlying fact - the note now
# carries a review stamp, or no longer matches the plan - which is why
# `_inbox_state` decides what is still outstanding for every row carrying a
# proposal. `manual` and `orphaned` rows carry none to compare against, so they
# go through `_inbox_key_is_open`, which asks the weaker half of the same
# question: is there still a live, unstamped record behind this key at all?
# Both must be consulted. `results.json` keeps a key for the life of the book,
# so a `manual` row for a note the reader has since deleted would otherwise sit
# in the "needing a hand" count for ever, linking to nothing.
#
# `orphaned` rows are deliberately *not* filtered. An orphan is a note whose
# anchor no longer resolves against the alignment, not one whose record is gone,
# and this page is the only place it is ever shown - dropping one on a key
# lookup would hide the exact notes that most need a human.

from src.annotations.targets import already_reviewed  # noqa: E402

_INBOX_PREVIEW_CHARS = 600


def _inbox_chapter_of(key: str) -> Optional[str]:
    """The chapter id encoded in an annotation key.

    ``store.target_key`` builds ``<chapter_id>__<es_idx>__<sub_id>``; splitting
    from the right keeps a chapter id containing ``__`` intact. Returns ``None``
    for a key that does not have that shape, so a link is simply not offered
    rather than pointing somewhere wrong.
    """
    parts = (key or "").rsplit("__", 2)
    return parts[0] if len(parts) == 3 and parts[0] else None


def _inbox_live_records(project_dir: Path) -> dict[str, dict]:
    """``{annotation key: its record right now}`` for one book.

    ``review.apply(dry_run=True)`` plans off ``results.json`` alone, which is
    right for a planner — it is a record of what the review decided — but wrong
    for an inbox, which must show what is still *outstanding*. Without this, a
    resolution stayed on the page after being applied (until the next `prepare`
    dropped it as already_reviewed), so a reload re-offered finished work.

    The whole record rather than just its content, because two questions are
    asked of it: what the note says now (drift against the plan) and whether it
    already carries an ``ai_review`` stamp (retired, so not backlog).
    """
    from src.annotations import store

    return {store.target_key(record): record for record in load_active(project_dir)}


def _inbox_state(item: dict, records: dict[str, dict]) -> str:
    """``"open"`` / ``"applied"`` / ``"settled"`` / ``"stale"`` / ``"gone"``.

    The same comparisons ``review.apply`` makes before it writes, done ahead of
    the click so the page never offers a button that will fail. Applied and
    settled entries are dropped; a stale one is shown, disabled, and explained —
    it is real outstanding work, just work whose review no longer describes the
    text.

    ``settled`` is the one that cannot be read off the content alone. A rejection
    leaves the note's text *unchanged*, so without the stamp check a rejected row
    would compare equal to ``old`` and come straight back as ``open`` on the next
    reload — which is the whole feature, undone.
    """
    record = records.get(item["key"])
    if record is None:
        return "gone"
    current = record.get("content") or ""
    if current == item.get("new"):
        return "applied"
    if already_reviewed(record):
        return "settled"
    if current != (item.get("old") or ""):
        return "stale"
    return "open"


def _inbox_key_is_open(key: Optional[str], records: dict[str, dict]) -> bool:
    """True when ``key`` still names a live record with no review stamp.

    For rows with no proposed text to diff — ``manual`` and ``orphaned``. A
    deleted note and a retired one are both finished; neither is work.
    """
    if not key:
        return False
    record = records.get(key)
    if record is None:
        return False
    return not already_reviewed(record)


def _inbox_flags(item: dict) -> list[str]:
    """Why a human should look harder at this one before ticking it.

    Two rules, both mechanical, both matching what the annotation-review skill
    already requires of a relay: a reviewer that was unsure of itself, and any
    footnote - whose write is a *replace* whose text :mod:`src.endnotes`
    publishes into the book, and which is exactly where an invented date or
    measurement would end up in print.
    """
    flags: list[str] = []
    if str(item.get("confidence") or "").lower() == "low":
        flags.append("low confidence")
    if item.get("mode") == "replace" or item.get("type") == "footnote":
        flags.append("published into the EPUB - verify every hard fact")
    return flags


def _inbox_truncate(text: str, limit: int = _INBOX_PREVIEW_CHARS) -> str:
    """Cap a preview. The full text is always one click away in the reader."""
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _build_inbox(only_project: Optional[str] = None) -> dict:
    """Every in-scope book's outstanding review plan, ready to render.

    Read-only and free of spend: each book contributes one ``results.json`` read
    plus one ``annotations.jsonl`` read. Books with no reviewed results yet
    contribute nothing.
    """
    from src.actions import scope as ascope
    from src.annotations import review as annreview

    # Rooted at the web UI's own projects dir, not the actions module's default:
    # `_get_projects_dir` is what every other route resolves against, and two
    # roots would make the inbox list books the rest of the dashboard cannot open.
    scope_result = ascope.in_scope(_get_projects_dir())
    books: list[dict] = []
    # `resolved` is counted but never rendered as a row: a note the reviewer read
    # and left alone is not outstanding work, and listing it here is what made
    # "needing a hand" read as ~46 when ~11 of those actually needed one. The
    # nightly pass retires them (review.apply -> `retired`), so the count is a
    # backlog gauge, not a queue.
    totals = {
        "applicable": 0, "resolved": 0, "manual": 0,
        "orphaned": 0, "flagged": 0, "stale": 0,
    }

    for entry in scope_result.projects:
        if only_project and entry.project_id != only_project:
            continue

        plan = annreview.apply(entry.project_dir, dry_run=True)
        if plan.get("status") != "ok":
            continue                       # no reviewed results for this book yet

        records = _inbox_live_records(entry.project_dir)

        applicable = []
        for item in plan.get("applicable") or []:
            state = _inbox_state(item, records)
            if state in ("applied", "gone", "settled"):
                continue                   # landed, rejected, or no longer there
            flags = _inbox_flags(item)
            if state == "stale":
                flags.append(
                    "edited in the reader since the review — re-run the review"
                )
            applicable.append({
                "key": item["key"],
                "type": item.get("type"),
                "mode": item.get("mode"),
                "confidence": item.get("confidence"),
                "state": state,
                "chapter_id": _inbox_chapter_of(item["key"]),
                "old": _inbox_truncate(item.get("old") or ""),
                "new": _inbox_truncate(item.get("new") or ""),
                "recommendation": _inbox_truncate(item.get("recommendation") or ""),
                "flags": flags,
            })
            totals["flagged"] += 1 if flags else 0
            totals["stale"] += 1 if state == "stale" else 0

        manual = [
            {
                "key": item["key"],
                "type": item.get("type"),
                "reason": item.get("reason"),
                "chapter_id": _inbox_chapter_of(item["key"]),
                "recommendation": _inbox_truncate(item.get("recommendation") or ""),
            }
            for item in (plan.get("manual") or [])
            if _inbox_key_is_open(item.get("key"), records)
        ]
        orphaned = [
            {
                "key": row.get("key"),
                "type": row.get("type"),
                "chapter_id": row.get("chapter_id") or _inbox_chapter_of(row.get("key") or ""),
                "content": _inbox_truncate(row.get("content") or ""),
            }
            for row in annreview.results_skipped(entry.project_dir, reason="orphaned")
        ]

        # Only the ones still awaiting a stamp: results.json keeps a resolved
        # result for the life of the book, so counting the raw plan would report
        # notes the nightly pass has already retired as though they were still
        # queued. Counted before the early exit below, because a book whose
        # whole queue is resolved notes renders no card at all.
        totals["resolved"] += sum(
            1
            for item in (plan.get("resolved") or [])
            if not already_reviewed(records.get(item["key"]) or {})
        )

        if not (applicable or manual or orphaned):
            continue

        # Grouped by type inside a book: you work through one kind of decision
        # at a time (all the word choices, then all the footnotes), rather than
        # down a list that alternates between them.
        by_type: dict[str, list[dict]] = {}
        for item in applicable:
            by_type.setdefault(item["type"] or "flag", []).append(item)

        books.append({
            "project_id": entry.project_id,
            "group": entry.group,
            "title": _load_project_config(entry.project_id).get("title") or entry.project_id,
            "applicable": applicable,
            # ``entries`` rather than ``items``: in Jinja ``group.items`` resolves
            # to the dict's own ``items`` method before the key, so the template
            # would silently render a bound method instead of the list.
            "applicable_by_type": [
                {"type": key, "entries": by_type[key]} for key in sorted(by_type)
            ],
            "manual": manual,
            "orphaned": orphaned,
            "locked": locks.holder_of(entry.project_dir) is not None,
        })
        totals["applicable"] += len(applicable)
        totals["manual"] += len(manual)
        totals["orphaned"] += len(orphaned)

    return {"books": books, "totals": totals}


@app.route("/review-inbox")
def review_inbox():
    """Every book's outstanding annotation resolutions, on one page."""
    return render_template(
        "review_inbox.html",
        t=_reader_strings(),
        lang=_get_ui_lang(),
        inbox=_build_inbox(request.args.get("project") or None),
        only_project=request.args.get("project") or None,
    )


@app.route("/api/review-inbox", methods=["GET"])
def review_inbox_data():
    """The same payload as JSON, for the page's own refresh and for tests."""
    return jsonify(_build_inbox(request.args.get("project") or None))


@app.route("/api/review-inbox/apply", methods=["POST"])
def review_inbox_apply():
    """Write back the selected resolutions for one book.

    Held under the book's cross-process lock, because ``apply`` reads
    ``results.json`` and appends to ``annotations.jsonl`` - and a nightly
    ``prepare`` running at the same moment rewrites the first of those.

    Relays ``review.apply``'s own four outcomes unchanged. ``stale`` is the one
    worth reading: it means the note was edited in the reader since the review,
    so the resolution no longer describes the text on disk and was skipped
    rather than overwriting it.
    """
    data = request.get_json(silent=True) or {}
    project_id = data.get("project_id")
    keys = data.get("keys")

    if not project_id or not _safe_id(str(project_id)):
        return jsonify({"error": "Bad request"}), 400
    if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
        return jsonify({"error": "keys must be a non-empty list of strings"}), 400

    project_dir = _resolve_project_dir(str(project_id))
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    from src.annotations import review as annreview

    try:
        with locks.project_lock(project_dir, kind="review-inbox"):
            result = annreview.apply(project_dir, select=keys)
    except locks.LockBusy as busy:
        app.logger.info("lock busy: %s", busy)
        return jsonify({
            "error": (
                f"A {busy.kind} run is working on this project. "
                "Wait for it to finish, or stop it, and try again."
            ),
            "lock": _public_lock(busy.holder),
        }), 409

    if result.get("status") != "ok":
        return jsonify({"error": result.get("error") or "apply failed"}), 400

    # An applied *replace* is a footnote, and its text only reaches the book on
    # the next build - so say so, and let the page offer the rebuild.
    applied = set(result.get("applied") or [])
    plan = {item["key"]: item for item in (result.get("applicable") or [])}
    needs_epub = any(plan.get(key, {}).get("mode") == "replace" for key in applied)

    return jsonify({
        "ok": True,
        "applied": result.get("applied") or [],
        "already_applied": result.get("already_applied") or [],
        "stale": result.get("stale") or [],
        "unknown_ids": result.get("unknown_ids") or [],
        "counts": result.get("counts") or {},
        "needs_epub_rebuild": needs_epub,
    })


def _inbox_one_key(data: dict) -> tuple[Optional[Path], Optional[str], Optional[tuple]]:
    """Validate a ``{project_id, key}`` body for the reject/undo routes.

    Returns ``(project_dir, key, error_response)`` with exactly one of the first
    pair or the last filled in. One key, not a list: rejecting is a per-row
    decision, and there is deliberately no bulk reject to accidentally fire.
    """
    project_id = data.get("project_id")
    key = data.get("key")
    if not project_id or not _safe_id(str(project_id)):
        return None, None, (jsonify({"error": "Bad request"}), 400)
    if not isinstance(key, str) or not key.strip():
        return None, None, (jsonify({"error": "key must be a non-empty string"}), 400)

    project_dir = _resolve_project_dir(str(project_id))
    if not project_dir.exists():
        return None, None, (jsonify({"error": "Project not found"}), 404)
    return project_dir, key.strip(), None


@app.route("/api/review-inbox/reject", methods=["POST"])
def review_inbox_reject():
    """Decline one resolution, so no future run proposes it again.

    The write is the note's own text, byte-for-byte — a rejection is a stamp, not
    an edit — with the declined proposal kept in the record's ``ai_review``
    sidecar. Held under the same lock as apply, for the same reason: a nightly
    ``prepare`` rewrites the ``results.json`` this reads.
    """
    project_dir, key, error = _inbox_one_key(request.get_json(silent=True) or {})
    if error is not None:
        return error

    from src.annotations import review as annreview

    try:
        with locks.project_lock(project_dir, kind="review-inbox"):
            result = annreview.apply(project_dir, reject=[key])
    except locks.LockBusy as busy:
        app.logger.info("lock busy: %s", busy)
        return jsonify({
            "error": (
                f"A {busy.kind} run is working on this project. "
                "Wait for it to finish, or stop it, and try again."
            ),
            "lock": _public_lock(busy.holder),
        }), 409

    if result.get("status") != "ok":
        return jsonify({"error": result.get("error") or "reject failed"}), 400

    return jsonify({
        "ok": True,
        "rejected": result.get("rejected") or [],
        "already_applied": result.get("already_applied") or [],
        "stale": result.get("stale") or [],
        "unknown_ids": result.get("unknown_ids") or [],
    })


@app.route("/api/review-inbox/unreject", methods=["POST"])
def review_inbox_unreject():
    """Undo one rejection — the misclick escape hatch behind the inbox's Undo.

    Appends the note's own content with no review sidecar, which is the same
    shape an edit in the reader produces, so the note is a target again on the
    next ``prepare``.
    """
    project_dir, key, error = _inbox_one_key(request.get_json(silent=True) or {})
    if error is not None:
        return error

    from src.annotations import review as annreview

    try:
        with locks.project_lock(project_dir, kind="review-inbox"):
            result = annreview.unreject(project_dir, key)
    except locks.LockBusy as busy:
        app.logger.info("lock busy: %s", busy)
        return jsonify({
            "error": (
                f"A {busy.kind} run is working on this project. "
                "Wait for it to finish, or stop it, and try again."
            ),
            "lock": _public_lock(busy.holder),
        }), 409

    if result.get("status") != "ok":
        return jsonify({"error": result.get("error") or "undo failed"}), 400

    return jsonify({"ok": True, "key": result.get("key")})


# ============================================================================
# Edit-review tagging
# ============================================================================

from src.edit_review_constants import EDIT_TAGS  # noqa: E402


@app.route("/api/edit-tags", methods=["GET"])
def list_edit_tags():
    """Return the predefined edit-tag vocabulary used by the review report."""
    return jsonify({"tags": EDIT_TAGS})


@app.route("/api/project/<project_id>/edit-tag", methods=["POST"])
def post_edit_tag(project_id):
    """Append a tag (with optional free-text note) for a chunk's diff hunk.

    Tags are persisted as JSONL at projects/<project_id>/edit_review_tags.jsonl.
    Multiple tags per (chunk_id, hunk_index) are allowed — readers can collapse
    duplicates at render time.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad project id"}), 400
    data = request.json or {}
    chunk_id = (data.get("chunk_id") or "").strip()
    tag = (data.get("tag") or "").strip()
    note = (data.get("note") or "").strip()
    hunk_index = data.get("hunk_index")

    if not _safe_id(chunk_id):
        return jsonify({"error": "Bad chunk id"}), 400
    if tag not in EDIT_TAGS:
        return jsonify({"error": f"Unknown tag '{tag}'"}), 400
    if not isinstance(hunk_index, int) or hunk_index < 0:
        return jsonify({"error": "hunk_index must be a non-negative integer"}), 400

    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    row = {
        "timestamp": datetime.now().isoformat(),
        "project_id": project_id,
        "chunk_id": chunk_id,
        "hunk_index": hunk_index,
        "tag": tag,
        "note": note,
    }
    tags_path = project_dir / "edit_review_tags.jsonl"
    try:
        with tags_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as e:
        return jsonify({"error": f"Failed to write tag: {e}"}), 500

    return jsonify({"ok": True, "row": row})


@app.route("/reports/<project_id>/<path:filename>")
def serve_edit_report(project_id, filename):
    """Serve generated HTML reports from projects/<id>/reports/.

    Same-origin with /api/edit-tag so the report's fetch() calls don't need CORS.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad project id"}), 400
    # Reject path traversal in filename
    if ".." in filename or filename.startswith("/") or "\\" in filename:
        return jsonify({"error": "Bad filename"}), 400
    reports_dir = _resolve_project_dir(project_id) / "reports"
    if not reports_dir.exists():
        return jsonify({"error": "No reports for this project"}), 404
    return send_from_directory(str(reports_dir), filename)


# ============================================================================
# Recommendations - a read-only screen for what the models said
# ============================================================================
#
# Every LLM opinion this pipeline produces is otherwise trapped behind a surface
# built for *acting* on it, one item at a time: judge findings are readable only
# inside the reader's Review Mode, a tint you tap, one sentence at a time; an
# annotation resolution is readable only in the inbox, which truncates the
# recommendation to 600 characters and shows none of the richest prose the model
# wrote (`state_reason`, `evidence`, `note_text`). There was no way to simply
# *read* what the models said about a book, in order, with enough surrounding
# text to judge whether they were right.
#
# This section is that: one book, one dense scroll, judge findings and annotation
# resolutions unified into one card shape, each shown against the sentence it
# concerns plus the sentence either side.
#
# Nothing here acts on the book. No apply, reject, dismiss or ignore - the inbox
# and the reader keep that job, and they hold the locks and the staleness checks
# that writing safely needs. The item shape still carries `chunk_id`,
# `issue_index` and `key`, so an action could be added later without reshaping
# the data.
#
# The one thing it writes is a favorite: a mark that says come back to this,
# stored per item in `favorites.jsonl`. Every other mark in this app is a verdict
# - `fixed`, `not_a_problem` - and means you are finished with an item; this one
# means you are not. It touches no prose, so it needs none of that machinery.
#
# Nothing here re-derives an opinion. Findings come from `_build_chapter_review`,
# the same builder the reader's Review Mode uses, so this screen and the reader
# agree on what is live, what is dismissed and where each finding lands; the
# per-chapter counts come from `load_chapter_type_counts`, which the chapter list
# and the dashboard already use, so the shell's numbers agree with theirs.

_RECOMMENDATION_ANNOTATION_KINDS: tuple[str, ...] = (
    "word_choice", "inconsistency", "footnote", "flag",
)
# Filter order on the page: deterministic checks, then judges, then the reader's
# own notes - cheapest opinion to most considered, which is also roughly the
# order of how much prose each one comes with.
_RECOMMENDATION_KINDS: tuple[str, ...] = tuple(REVIEW_TYPES) + _RECOMMENDATION_ANNOTATION_KINDS

# Two items on the same sentence render findings first, then the reader's note:
# the note is usually a question *about* the sentence, and reads better after
# the machine's verdict on it than before.
def _recommendation_kind(raw: Optional[str]) -> str:
    """A note's ``type`` folded onto a kind the filter row can offer.

    The checkboxes come from ``_RECOMMENDATION_KINDS`` and the CSS holds one
    ``.rec-hide-<kind>`` rule per entry, so a type from outside that tuple would
    render a card no checkbox governs. ``flag`` is where an untyped note already
    lands, so an unrecognised one lands with it rather than inventing a chip.
    """
    kind = raw or "flag"
    return kind if kind in _RECOMMENDATION_KINDS else "flag"


_RECOMMENDATION_SOURCE_ORDER = {"coded": 0, "judge": 1, "annotation": 2}

# Sorts after every real ``es_idx``. A chapter's sentence count is bounded by
# its file, so any number past the largest one a book could hold will do.
_RECOMMENDATION_LAST = 1 << 30

# What became of an item, in filter order: what is left, then what you did about
# it, then what the model got wrong. `open` and `stale` are outstanding work;
# the rest is history.
_RECOMMENDATION_STATUSES: tuple[str, ...] = (
    "open", "stale",
    "fixed", "applied", "settled", "deleted",
    "not_a_problem", "bad_message", "missing_context_gap",
    "auto_suppressed",
)
_RECOMMENDATION_OPEN_STATUSES = frozenset({"open", "stale"})
# Unticked on arrival. These say the finding was *wrong* - the judge misread the
# prose, or worded itself badly - which is signal for tuning an evaluator and
# noise for reading a book. They are 831 of the corpus's 1,132 marks, enough to
# bury the 285 findings that record a real change to the text. The boxes are
# there, with their counts, for when the question is how well the judges did.
# `auto_suppressed` joins them: it says a model judged the finding noise, which
# is the same kind of claim, made by a machine rather than by you. It is
# unticked on arrival for the same reason and for one more — these are the
# findings the reader never saw, so the box is how you go looking for what the
# filter took away.
_RECOMMENDATION_STATUSES_OFF = frozenset(
    {"not_a_problem", "bad_message", "auto_suppressed"}
)

# The four labels a human mark may carry, in the order the reader's Review Mode
# offers them (`web_ui/static/reader.js`). Same words, same endpoint, same
# append-only corpus: a second vocabulary for the same four records would make
# `_feedback.jsonl` mean one thing when the reader wrote a row and another when
# this page did, and that file is what per-rule precision and the triage floor
# are both computed from.
_RECOMMENDATION_MARKS: tuple[str, ...] = (
    "resolved", "false_positive", "bad_message", "missing_context_gap",
)


def _coerce_es_idx(value) -> Optional[int]:
    """``es_idx`` as an ``int``, or ``None`` when it is not one.

    Findings reach the page through an ``int(key)`` guard, but a reviewed
    annotation's index comes straight off ``results.json``, which no schema
    polices - a hand-edited row or one written by an older reviewer can hold
    ``"4"``. That sorts against the ints beside it with a ``TypeError``, so a
    single bad row took out every card in its chapter rather than only itself.
    Not a number at all is treated as no index: the card still renders, with its
    stored sentence and no context, in the tail the sort parks it in.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _context_rows(rows_in_order: list[dict], es_idx) -> dict:
    """The sentence at ``es_idx`` and its neighbours, found *by position*.

    Never ``es_idx +/- 1``. An N:1 alignment group consumes the indices of the
    sentences it swallowed (``_group_nto1``, :mod:`src.sentence_aligner`), so
    the index is sparse in 408 of this corpus's 502 alignment files: reading a
    neighbour off ``es_idx - 1`` would land on a hole - no row at all - for most
    of the books here, and would silently show no context on exactly the
    sentences that were hardest to align.

    Returns ``{"before": row|None, "current": row|None, "after": row|None}``,
    each row ``{es, en, es_idx}``. ``current`` is ``None`` when the index no
    longer names a row, which is how an annotation whose sentence was deleted
    since the review still renders - with its own snapshot and no context,
    rather than attached to whichever row inherited the number.
    """
    empty = {"before": None, "current": None, "after": None}
    if es_idx is None:
        return empty
    position = None
    for i, row in enumerate(rows_in_order):
        if row.get("es_idx") == es_idx:
            position = i
            break
    if position is None:
        return empty

    def at(i):
        if i < 0 or i >= len(rows_in_order):
            return None
        row = rows_in_order[i]
        return {
            "es": row.get("es") or "",
            "en": row.get("en") or "",
            "es_idx": row.get("es_idx"),
        }

    return {
        "before": at(position - 1),
        "current": at(position),
        "after": at(position + 1),
    }


def _recommendation_context_rows(project_dir: Path, chapter: str) -> list[dict]:
    """A chapter's alignment rows in document order, ready for neighbour lookup.

    Read raw: no ``_attach_text_in_chunk`` enrichment, because context needs
    only ``es``/``en``/``es_idx`` and the chunk-offset walk is the expensive
    half of the reader's builder. ``[IMAGE:...]`` placeholders are dropped - the
    same rows :func:`_build_chapter_review` refuses to anchor to - so a picture
    between two sentences does not become one of them as "context".

    The file's own order is already document order in every alignment here, but
    it is sorted anyway: this is what makes "the row before" mean the sentence
    before.
    """
    align_path = project_dir / "alignments" / f"{chapter}.json"
    try:
        with open(align_path, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return []
    rows = [
        row for row in (data.get("alignments") or [])
        if isinstance(row, dict)
        and isinstance(row.get("es_idx"), int)
        and not _IMAGE_PLACEHOLDER_RE.fullmatch((row.get("es") or "").strip())
    ]
    rows.sort(key=lambda r: r["es_idx"])
    return rows


def _recommendation_fix_rows(
    project_dir: Path, chapter: str, rows_in_order: list[dict],
) -> dict[tuple, int]:
    """Where a finding fixed from the reader still lives: ``(chunk_id, issue_key) -> es_idx``.

    A finding the reader's Apply or Edit button fixed no longer quotes the
    prose - the fix is what removed the quote - so :func:`_build_chapter_review`
    can only bin it as ``obsolete``. The Save it rode in on knows better: its
    correction row names the finding (``from_finding``) and the sentence
    (``es_idx``), which is enough to put the card back on that sentence.

    ``es_idx`` is a position, and a realign renumbers positions, so it is
    trusted only while the text the Save wrote is still there to be found. One
    row holding it is the usual case, and that row may be a group a realign
    has since folded the sentence into. The other shape is several rows that
    spell it out end to end - what a realign leaves when the Save was on an
    N:1 group it has since split - and then the card goes on the piece the
    edit fell in (the first, for a Save that changed nothing). Anything else
    is dropped: the card keeps its stored excerpt rather than a stranger's
    sentence.

    Later Saves on the same sentence are followed forward - two findings fixed
    on one sentence is the common case, and the first must not lose its place
    to the second.

    Reads the archive and the pending queue both, because a Save is in one or
    the other depending on whether the chapter has been applied since.
    """
    def edit_at(before: str, after: str) -> int:
        """Where the two first differ - the offset of the edit in ``after``."""
        n = 0
        for a, b in zip(before, after):
            if a != b:
                break
            n += 1
        return n

    saves: list[dict] = []
    for name in ("corrections_applied.jsonl", "corrections.jsonl"):
        try:
            lines = (project_dir / name).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and record.get("chapter_id") == chapter:
                saves.append(record)
    saves.sort(key=lambda r: str(r.get("timestamp") or ""))

    position = {row["es_idx"]: i for i, row in enumerate(rows_in_order)}
    placed: dict[tuple, int] = {}
    for i, save in enumerate(saves):
        origin = save.get("from_finding")
        text = save.get("corrected_es")
        if not isinstance(origin, dict) or not isinstance(text, str):
            continue
        es_idx = save.get("es_idx")
        if not isinstance(es_idx, int):
            continue
        before = save.get("original_es")
        changed = isinstance(before, str) and before != text
        offset = edit_at(before, text) if changed else 0
        for later in saves[i + 1:]:
            if (
                later.get("es_idx") == es_idx
                and later.get("original_es") == text
                and isinstance(later.get("corrected_es"), str)
            ):
                # An edit ahead of ours moves ours by however much it grew.
                if edit_at(text, later["corrected_es"]) < offset:
                    offset += len(later["corrected_es"]) - len(text)
                text = later["corrected_es"]

        key = (origin.get("chunk_id"), origin.get("issue_key"))
        if not all(isinstance(part, str) for part in key):
            continue
        # The other direction: a realign that folded the sentence into a group.
        # The group sits at the last index not past ours and holds the Save's
        # text whole.
        home = max((idx for idx in position if idx <= es_idx), default=None)
        if home is None or not text.strip():
            continue
        if text.strip() in (rows_in_order[position[home]].get("es") or ""):
            placed[key] = home
            continue
        if home != es_idx:
            continue

        pieces: list[tuple[int, int]] = []   # (offset in `text`, es_idx)
        cursor = 0
        for row in rows_in_order[position[es_idx]:]:
            es = (row.get("es") or "").strip()
            start = len(text) - len(text[cursor:].lstrip())
            if not es or not text.startswith(es, start):
                break
            pieces.append((start, row["es_idx"]))
            cursor = start + len(es)
        if not pieces or text[cursor:].strip():
            continue
        placed[key] = next(
            (idx for start, idx in reversed(pieces) if start <= offset),
            pieces[0][1],
        )
    return placed


def _finding_item(finding: dict, chapter: str, es_idx, context: dict,
                  *, unanchored_reason: Optional[str] = None,
                  favorites: frozenset = frozenset()) -> dict:
    """One judge or coded finding as a recommendation card.

    ``stale`` is always ``False`` here, and that is not an omission.
    :func:`_build_chapter_review` has already made the staleness judgement for
    findings: one whose quoted text is still verbatim in the sentence it lands
    on is still true and is shown, and one whose text has moved on is binned as
    ``obsolete`` - which arrives here as ``unanchored_reason``. There is no
    third state left for a flag to carry. ``stale`` means something specific
    and different for annotations; see :func:`_annotation_item`.

    ``status`` is what became of the finding, read off the feedback mark
    :func:`_build_chapter_review` attached: ``fixed`` when you edited the prose,
    ``applied`` when ``run_judges.py apply`` spliced the fix in,
    ``not_a_problem`` / ``bad_message`` / ``missing_context_gap`` when the
    finding itself was wrong, ``open`` when nothing has been decided.

    ``fav_id`` is the handle the heart posts back, and is ``None`` for a finding
    with no ``chunk_id`` or no ``issue_key`` - an item nothing can address, which
    the page renders without a heart rather than with one that cannot be saved.

    ``original_text`` is the prose the finding quoted, and is set only when
    there is no live sentence to show. That pairing is not a coincidence: the
    two cases that lose their sentence are exactly the two where the prose moved
    on, so the excerpt *is* the text as it read when the model wrote about it -
    the one honest thing left to render.

    The ``triage_*`` fields are what the coded-checker filter said, and they
    ride on the card whenever a verdict exists - not only when one hid
    something. See the comment on them below: the gap between ``triage_hid``
    and a ``status`` of ``auto_suppressed`` is where calibration lives.
    """
    eval_name = finding.get("eval_name")
    mark = finding.get("feedback") or {}
    triage = finding.get("triage") or {}
    fav_id = favorites_store.finding_id(
        finding.get("chunk_id"), finding.get("issue_key")
    )
    # A human mark always wins: you ruling on a finding settles it, whatever a
    # model said first. Only a `suppress` that actually hides the finding shows
    # as auto_suppressed — a `keep`, or a suppress under the floor, changed
    # nothing about what you see, so labelling it would claim an effect it had
    # no part in.
    status = FEEDBACK_STATUSES.get(mark.get("feedback_type"), "open")
    if not mark and triage_hides(triage):
        status = "auto_suppressed"
    # The filter's stated reason, as a labelled block rather than a chip: it is
    # a sentence of prose, and it is the only thing on the card that says *why*
    # a finding was hidden. The docs have claimed this screen shows it since the
    # pass was built; until now the field reached the payload and no renderer
    # ever read it.
    detail: list[dict] = []
    if triage.get("reason"):
        detail.append({"label": "triage_reason", "text": str(triage["reason"])})
    return {
        "source": "judge" if eval_name in _REVIEW_JUDGE_TYPES else "coded",
        "kind": eval_name,
        # Carried beside `kind` rather than left implicit in it. They hold the
        # same string for a finding, but only by construction, and the card's
        # mark buttons post this one back as `eval_name` - a silent coupling is
        # a poor thing to hang a write on.
        "eval_name": eval_name,
        "severity": finding.get("severity"),
        "chapter_id": chapter,
        "es_idx": es_idx,
        "excerpt": finding.get("excerpt") or "",
        "suggestion": finding.get("suggestion") or None,
        "explanation": finding.get("message") or "",
        "detail": detail,
        "rule_id": finding.get("rule_id"),
        "category": finding.get("category"),
        "term": finding.get("term"),
        "confidence": None,
        "context": context,
        "match_start": finding.get("match_start"),
        "match_end": finding.get("match_end"),
        "unanchored_reason": unanchored_reason,
        "stale": False,
        "status": status,
        "status_at": mark.get("ts") or (triage.get("ts") if status == "auto_suppressed" else None),
        # What the filter said, how sure it was, what judged it, and whether
        # that verdict actually hid anything. Present whenever a verdict exists
        # rather than only when one suppressed something: a `keep`, a suppress
        # under the floor, and a suppress a human has since overruled are
        # exactly the rows calibration is read from, and the confidence is the
        # axis each model's floor (`triage_floor_for`) moves along. You cannot choose a floor
        # from a page that only shows you the verdicts above it.
        #
        # `triage_hid` is deliberately not `status == "auto_suppressed"`. The
        # two part company on the single most valuable card on this screen - one
        # a model hid and a human then called a real defect - which is the only
        # way the veto number (real defects lost) is ever measured.
        "triage_verdict": triage.get("verdict"),
        "triage_confidence": triage.get("confidence"),
        "triage_reason": triage.get("reason"),
        "triage_model": triage.get("model"),
        "triage_hid": triage_hides(triage),
        # The mark as recorded, not the status it maps to. The card's buttons
        # are labelled with feedback types, so the one already chosen has to be
        # named in the same vocabulary to show as chosen.
        "feedback_type": mark.get("feedback_type"),
        # `obsolete` only. That reason means the excerpt *was* the prose and the
        # prose moved on, so the quote is a snapshot of the text as it read.
        # `unplaceable` means the quote was never verbatim in the book at all -
        # presenting it as former prose would invent a history that never
        # happened, so it keeps the plain excerpt rendering.
        "original_text": (
            (finding.get("excerpt") or "") if unanchored_reason == "obsolete" else ""
        ),
        "chunk_id": finding.get("chunk_id"),
        "issue_index": finding.get("issue_index"),
        "key": None,
        "fav_id": fav_id,
        "favorite": fav_id is not None and fav_id in favorites,
    }


def _annotation_detail(row: dict) -> list[dict]:
    """The prose the inbox throws away, as labelled blocks.

    ``review.apply``'s plan keeps only what a *write* needs, so the reviewer's
    reasoning - why it decided the note was in this state, what it checked, and
    the note it would append - never reaches a screen. On a page whose whole job
    is reading the model's opinion, that reasoning is the opinion.
    """
    detail: list[dict] = []
    if row.get("state_reason"):
        detail.append({"label": "state_reason", "text": str(row["state_reason"])})
    if row.get("note_text"):
        detail.append({"label": "note_text", "text": str(row["note_text"])})
    for line in row.get("evidence") or []:
        if isinstance(line, str) and line.strip():
            detail.append({"label": "evidence", "text": line})
    if row.get("manual_reason"):
        detail.append({"label": "manual_reason", "text": str(row["manual_reason"])})
    return detail


def _annotation_item(row: dict, context: dict, *, stale: bool,
                     status: str = "open", status_at: Optional[str] = None,
                     favorites: frozenset = frozenset()) -> dict:
    """One reviewed annotation as a recommendation card.

    ``excerpt`` is the note the reader wrote, ``suggestion`` the text the review
    would write in its place (only when the review judged it writable), and
    ``explanation`` the recommendation itself - untruncated, unlike the inbox's
    600-character preview.

    ``fav_id`` is the note's own key, namespaced - annotations have carried a
    stable identity all along, so unlike a finding there is nothing to derive.

    The highlight span comes from the note's first anchor word located in the
    live sentence, so the card points at the word the note is about. It is
    dropped when the anchor is no longer in the sentence, which is what
    ``_locate_match`` already does for a coded finding: no highlight beats a
    highlight on the wrong words.

    **The context is verified before it is shown.** ``es_idx`` is a position,
    and a realign renumbers positions, so the sentence sitting at the index
    today is not necessarily the sentence the review read. The review stored the
    one it read as ``es_sentence``; unless the live row still matches it
    verbatim, the live context is dropped and that stored sentence is returned
    as ``original_text`` instead. Without this the card renders a
    recommendation against prose it was never about - which is exactly what the
    unanchored bin exists to prevent for findings, and what 25 of this corpus's
    160 reviewed annotations were doing here.
    """
    stored = (row.get("es_sentence") or "").strip()
    live = ((context.get("current") or {}).get("es") or "").strip()
    text_changed = bool(stored) and stored != live
    if text_changed or not live:
        context = {"before": None, "current": None, "after": None}

    current = (context.get("current") or {}).get("es") or ""
    anchors = [a for a in (row.get("anchors") or []) if isinstance(a, str) and a.strip()]
    match_start, match_end = (None, None)
    if anchors and current:
        match_start, match_end = _locate_match(current, anchors[0])
    fav_id = favorites_store.annotation_id(row.get("key"))
    return {
        "source": "annotation",
        "kind": _recommendation_kind(row.get("type")),
        # Null, like `chunk_id` and `issue_index` below and for the same reason:
        # a note is not an evaluator finding, so there is nothing for
        # `append_feedback` to name and the card renders no mark buttons. The
        # keys are present rather than absent so the two builders keep one
        # shape for anyone reading the payload.
        "eval_name": None,
        "feedback_type": None,
        "triage_verdict": None,
        "triage_confidence": None,
        "triage_reason": None,
        "triage_model": None,
        "triage_hid": False,
        "severity": None,
        "chapter_id": row.get("chapter_id"),
        "es_idx": _coerce_es_idx(row.get("es_idx")),
        "excerpt": row.get("content") or "",
        "suggestion": (row.get("new_content") or None) if row.get("writable") else None,
        "explanation": row.get("recommendation") or "",
        "detail": _annotation_detail(row),
        "rule_id": None,
        "category": row.get("state"),
        "term": anchors[0] if anchors else None,
        "confidence": row.get("confidence"),
        "context": context,
        "match_start": match_start,
        "match_end": match_end,
        "unanchored_reason": None,
        "stale": stale,
        "status": status,
        "status_at": status_at,
        # Only when there is no live sentence: a card that can show the prose as
        # it stands says more than a snapshot of prose that has not moved.
        "original_text": stored if (context.get("current") is None) else "",
        "chunk_id": None,
        "issue_index": None,
        "key": row.get("key"),
        "fav_id": fav_id,
        "favorite": fav_id is not None and fav_id in favorites,
    }


def _annotation_removed_at(project_dir: Path) -> dict[str, str]:
    """``{annotation key: when it was deleted}`` for the notes that are gone.

    ``annotations.jsonl`` is append-only, so a deleted note leaves a tombstone
    (``removed: true``) carrying the timestamp of the deletion - which is the
    only date this screen can put on "you dealt with this and threw the note
    away". Keyed the way :func:`store.load_active` keys, so the last record at a
    key wins: a note deleted, re-added and deleted again is dated by its latest
    deletion, and one that was deleted and re-added is absent from here.

    A second pass over the same file that :func:`_inbox_live_records` walks,
    rather than a widening of it: the inbox shares that function and must keep
    seeing live records only. The file is a few hundred lines a book.
    """
    from src.annotations import store

    last: dict[str, dict] = {}
    for record in store.iter_records(project_dir):
        last[store.target_key(record)] = record
    return {
        key: record.get("timestamp") or ""
        for key, record in last.items()
        if record.get("removed")
    }


def _annotation_settled_at(record: Optional[dict]) -> Optional[str]:
    """When a review last wrote to this note, from its ``ai_review`` stamp.

    A best-effort date, not the fact the status rests on: :func:`_inbox_state`
    calls a note ``applied`` by comparing its content against the proposed text,
    and never consults this sidecar. So an "Applied" card legitimately carries
    no date when nothing wrote the stamp - the state is still right.
    """
    from src.annotations import store

    sidecar = (record or {}).get(store.AI_REVIEW_KEY)
    return sidecar.get("at") if isinstance(sidecar, dict) else None


def _recommendation_annotations(project_dir: Path) -> dict[str, list[dict]]:
    """Every reviewed annotation for a book, bucketed by chapter.

    One ``results.json`` read plus two passes over ``annotations.jsonl`` - the
    live records and, in :func:`_annotation_removed_at`, the tombstones. Built
    for the whole book at once so the caller can share it across chapters.

    Each row is paired with the verdict :func:`_inbox_state` computes, which on
    this screen is the card's status rather than a reason to hide it. That
    includes ``gone`` - the note was deleted - which the inbox is right to drop
    and this screen is wrong to: deleting the note is what *finishing* with a
    recommendation looks like, so dropping those threw away the reviews you
    acted on and kept the ones you ignored. 56 of ``fabre2``'s 79 reviewed
    annotations were invisible here for that reason.

    Nothing is lost by keeping them, because ``results.json`` holds the whole
    row - the note's text, the model's reasoning, and ``es_sentence``, the
    sentence as it stood when the review ran. A deleted note still has all of
    that to show; see :func:`_annotation_item`.
    """
    from src.annotations import review as annreview

    rows = annreview.results_all(project_dir)
    if not rows:
        return {}
    records = _inbox_live_records(project_dir)
    removed_at = _annotation_removed_at(project_dir)

    by_chapter: dict[str, list[dict]] = {}
    for row in rows:
        chapter_id = row.get("chapter_id")
        if not chapter_id:
            continue
        key = row.get("key")
        state = _inbox_state(
            {"key": key, "old": row.get("content") or "",
             "new": row.get("new_content")},
            records,
        )
        by_chapter.setdefault(chapter_id, []).append({
            "row": row,
            "stale": state == "stale",
            "status": "deleted" if state == "gone" else state,
            "status_at": (
                removed_at.get(key) if state == "gone"
                else _annotation_settled_at(records.get(key))
            ),
        })
    return by_chapter


def _recommendation_items(
    project_dir: Path, chapter: str, *,
    annotations: Optional[dict[str, list[dict]]] = None,
    favorites: Optional[frozenset] = None,
) -> dict:
    """One chapter's findings and annotation resolutions, as one ordered list.

    Anchored items come first in document order, findings before notes on the
    same sentence; unanchored findings follow as a tail, each carrying the
    ``unanchored_reason`` that says why it has no sentence (``obsolete`` - the
    prose moved on; ``unplaceable`` - the excerpt was never verbatim). They are
    kept rather than dropped for the same reason the reader keeps them in its
    overflow bin: an opinion you cannot place is still an opinion, and these are
    the ones most likely to be worth a human's attention. The exception is an
    ``obsolete`` finding the reader's Apply or Edit button fixed: its Save says
    which sentence it was on, so it is shown anchored there, on the sentence as
    it reads now (:func:`_recommendation_fix_rows`).

    Returns ``{"ok": True, "chapter_id", "items", "type_counts",
    "stale_evaluators"}``, or :func:`_build_chapter_review`'s ``ok: False`` with
    its status, unchanged.

    ``annotations`` is :func:`_recommendation_annotations`' whole-book map,
    passed in so a whole-book render reads ``results.json`` once instead of once
    per chapter. Omitted, it is computed for this chapter alone. ``favorites`` is
    passed the same way and for the same reason.

    Dismissed findings are included, which the reader's Review Mode never does.
    This screen is the record of what the models said and what became of it, so
    a finding you fixed or called a false positive belongs on it - carrying its
    ``status`` - rather than vanishing from the book's history the moment it was
    marked.
    """
    review = _build_chapter_review(project_dir, chapter, include_dismissed=True)
    if not review.get("ok"):
        return review

    rows_in_order = _recommendation_context_rows(project_dir, chapter)
    if annotations is None:
        annotations = _recommendation_annotations(project_dir)
    if favorites is None:
        favorites = frozenset(favorites_store.load_favorites(project_dir))

    items: list[dict] = []
    for key, findings in review["by_es_idx"].items():
        try:
            es_idx = int(key)
        except (TypeError, ValueError):
            continue
        context = _context_rows(rows_in_order, es_idx)
        for finding in findings:
            items.append(_finding_item(
                finding, chapter, es_idx, context, favorites=favorites
            ))

    for entry in annotations.get(chapter) or []:
        row = entry["row"]
        items.append(_annotation_item(
            row,
            _context_rows(rows_in_order, _coerce_es_idx(row.get("es_idx"))),
            stale=entry["stale"],
            status=entry["status"],
            status_at=entry["status_at"],
            favorites=favorites,
        ))

    # A finding fixed from the reader is `obsolete` to the builder, but its Save
    # recorded the sentence. Those go back on it, in document order with the
    # rest; everything else unanchored keeps the tail.
    fixed_at = _recommendation_fix_rows(project_dir, chapter, rows_in_order)
    tail: list[dict] = []
    for finding in review["unanchored"]:
        es_idx = fixed_at.get((finding.get("chunk_id"), finding.get("issue_key")))
        if es_idx is None or finding.get("reason") != "obsolete":
            tail.append(finding)
            continue
        items.append(_finding_item(
            finding, chapter, es_idx, _context_rows(rows_in_order, es_idx),
            favorites=favorites,
        ))

    # Unanchored findings have no sentence, so they sort nowhere: they are
    # appended below, after this sort, into the same end-of-chapter bin the
    # reader gives them. `_RECOMMENDATION_LAST` is not for them - it parks an
    # annotation whose row carries no `es_idx` at the end of the sorted run.
    items.sort(key=lambda it: (
        it["es_idx"] if it["es_idx"] is not None else _RECOMMENDATION_LAST,
        _RECOMMENDATION_SOURCE_ORDER.get(it["source"], 9),
    ))

    empty_context = {"before": None, "current": None, "after": None}
    for finding in tail:
        items.append(_finding_item(
            finding, chapter, None, empty_context,
            unanchored_reason=finding.get("reason") or "unplaceable",
            favorites=favorites,
        ))

    return {
        "ok": True,
        "chapter_id": chapter,
        "items": items,
        "type_counts": review["type_counts"],
        "stale_evaluators": review["stale_evaluators"],
    }


def _recommendation_shell(project_id: str, project_dir: Path) -> dict:
    """The chapter index the page paints before any item has been fetched.

    Counts only. Filling every chapter eagerly costs 4.2 s on the worst book
    here (``fabre2``, 80 chapters, 350 findings), which is a blank page for four
    seconds; one chapter costs ~50 ms, which is invisible behind a scroll. So
    the shell is the cheap half: :func:`load_chapter_type_counts` walks
    ``evaluations/*.json`` without touching alignments or chunks, and the
    annotation counts come from the one ``results.json`` read the whole page
    shares.

    Chapters with nothing to read are left out entirely - this is a page you
    scroll, and eighty empty headings is not a page you scroll.

    Three numbers per chapter. The favorite count is the one the page cannot
    work without: chapters fill lazily, so "favorites only" would show a run of
    empty headings for every chapter you had not scrolled to. Knowing which
    chapters hold favorites lets the page fetch exactly those and hide the rest.

    Two of the three are counts of items, not one. The kind chips keep counting *outstanding*
    items, because that is what they mean everywhere else in this app - the
    chapter list and the Review tab read the same walk - and a chip that jumped
    from 3 to 40 because the book has a long history would stop answering "is
    there work here". History gets its own muted count beside them. A chapter is
    listed if it holds either.
    """
    counts_by_chapter = load_chapter_type_counts(project_dir, statuses=True)
    annotations = _recommendation_annotations(project_dir)
    favorites_by_chapter = favorites_store.favorites_by_chapter(project_dir)
    manifest = _load_chapter_manifest_for_project(project_id)
    chapter_prefix = _reader_strings().get("chapter_prefix", "Chapter")

    align_dir = project_dir / "alignments"
    chapter_ids = sorted(p.stem for p in align_dir.glob("*.json")) if align_dir.exists() else []
    # A chapter can hold reviewed annotations with no alignment left to anchor
    # them to (a re-split drops the file); it still has recommendations to read,
    # so union the two sources rather than trusting either alone.
    for chapter_id in annotations:
        if chapter_id not in chapter_ids:
            chapter_ids.append(chapter_id)
    chapter_ids.sort()

    chapters = []
    totals: dict[str, int] = {kind: 0 for kind in _RECOMMENDATION_KINDS}
    status_totals: dict[str, int] = {}
    open_total = 0
    history_total = 0
    for chapter_id in chapter_ids:
        split = counts_by_chapter.get(chapter_id) or {}
        kinds = {k: n for k, n in (split.get("open") or {}).items() if n}
        history = sum((split.get("history") or {}).values())
        suppressed = sum((split.get("suppressed") or {}).values())
        # The kind filter has to know about a kind that exists only in this
        # chapter's history, or among what the filter hid, or unticking it would
        # leave those cards on screen. A chapter whose findings are *all*
        # suppressed has to stay listed for the same reason: `seen_kinds` is what
        # decides that below, and its cards are served either way — they become
        # reachable the moment the box is ticked.
        seen_kinds = dict(kinds)
        for source in ("history", "suppressed"):
            for kind, n in (split.get(source) or {}).items():
                if n:
                    seen_kinds[kind] = seen_kinds.get(kind, 0) + n
        # `by_status` covers every finding something is known about — a human
        # mark, or a machine suppression. An unmarked, unsuppressed one is `open`
        # and is counted here, so every status box carries a real total.
        if kinds:
            status_totals["open"] = status_totals.get("open", 0) + sum(kinds.values())
        for status, n in (split.get("by_status") or {}).items():
            status_totals[status] = status_totals.get(status, 0) + n

        for entry in annotations.get(chapter_id) or []:
            kind = entry["row"].get("type") or "flag"
            if kind not in _RECOMMENDATION_KINDS:
                kind = "flag"
            status = entry["status"]
            status_totals[status] = status_totals.get(status, 0) + 1
            seen_kinds[kind] = seen_kinds.get(kind, 0) + 1
            if status in _RECOMMENDATION_OPEN_STATUSES:
                kinds[kind] = kinds.get(kind, 0) + 1
            else:
                history += 1

        if not seen_kinds:
            continue
        for kind, n in seen_kinds.items():
            totals[kind] = totals.get(kind, 0) + n
        open_total += sum(kinds.values())
        history_total += history
        chapters.append({
            "id": chapter_id,
            "label": _chapter_display_label(chapter_id, manifest, chapter_prefix),
            "counts": kinds,
            "history": history,
            "suppressed": suppressed,
            "favorites": favorites_by_chapter.get(chapter_id, 0),
        })

    return {
        "chapters": chapters,
        "totals": {kind: n for kind, n in totals.items() if n},
        "total": open_total,
        "history_total": history_total,
        "kinds": list(_RECOMMENDATION_KINDS),
        "statuses": [s for s in _RECOMMENDATION_STATUSES if status_totals.get(s)],
        "status_totals": status_totals,
        "statuses_off": sorted(_RECOMMENDATION_STATUSES_OFF),
    }


@app.route("/recommendations/<project_id>")
def recommendations_page(project_id):
    """One book's recommendations, to read rather than to act on."""
    if not _safe_id(project_id):
        return "Bad request", 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return "Project not found", 404

    strings = _reader_strings()
    return render_template(
        "recommendations.html",
        t=strings,
        lang=_get_ui_lang(),
        project_id=project_id,
        project_title=_project_title(project_id),
        shell=_recommendation_shell(project_id, project_dir),
        # The mark buttons' labels, borrowed wholesale from the reader's Review
        # Mode, and the server's own feedback -> status map. Both are stamped
        # into the page rather than restated in the script: the labels so the
        # two surfaces cannot drift into different words for one record, and the
        # map so the card a browser re-styles after a mark lands on the same
        # status the server will report on the next load.
        # `review_fb_*` live in the nested `js` block — the dict the reader
        # ships to its own script as `window.__i18n` — not at the top level
        # where the `rec_*` strings sit. Reading the wrong level fails *open*:
        # the `.get` default hands every button its own key, so the page
        # renders "false_positive" where it means "False positive".
        mark_labels={
            ftype: (strings.get("js") or {}).get(f"review_fb_{ftype}", ftype)
            for ftype in _RECOMMENDATION_MARKS
        },
        feedback_statuses=FEEDBACK_STATUSES,
    )


@app.route("/api/project/<project_id>/recommendations/<chapter>", methods=["GET"])
def project_chapter_recommendations(project_id, chapter):
    """One chapter's unified items. Drives the page's lazy fill."""
    if not _safe_id(project_id) or not _safe_id(chapter):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    result = _recommendation_items(project_dir, chapter)
    if not result.get("ok"):
        return jsonify({"error": result["error"]}), result["status"]
    return jsonify(result)


@app.route("/api/project/<project_id>/recommendations", methods=["GET"])
def project_recommendations(project_id):
    """The whole book in one payload.

    Seconds, not milliseconds, on a long book - the page never calls this, which
    is why the per-chapter route exists. It is here for tests and for anyone who
    wants the lot in one place.

    A chapter whose alignment is missing or unreadable is reported with its
    ``error`` instead of its items rather than failing the whole book: one
    broken file should not cost you the other seventy-nine.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    shell = _recommendation_shell(project_id, project_dir)
    annotations = _recommendation_annotations(project_dir)
    favorites = frozenset(favorites_store.load_favorites(project_dir))
    chapters = []
    for entry in shell["chapters"]:
        result = _recommendation_items(
            project_dir, entry["id"], annotations=annotations, favorites=favorites
        )
        if not result.get("ok"):
            chapters.append({"chapter_id": entry["id"], "error": result["error"]})
            continue
        chapters.append(result)

    return jsonify({"ok": True, "shell": shell, "chapters": chapters})


@app.route("/api/project/<project_id>/recommendations/favorite", methods=["POST"])
def project_recommendation_favorite(project_id):
    """Mark one recommendation to come back to, or unmark it.

    The only write on this screen, and deliberately not a verdict: it changes
    nothing about the book, the finding or the note - only whether you wanted to
    see this one again. That is why it needs none of the locking and staleness
    machinery the inbox and the reader carry to apply an edit.

    The browser sends the id rather than the server re-deriving it from
    ``(chunk_id, eval_name, issue_index)`` the way
    :func:`project_chunk_evaluation_feedback` does. That route resolves
    server-side because its three calling surfaces predate the content key and
    still send a position; here every surface reads ``issue_key`` straight off
    :func:`_build_chapter_review`, so there is no position to translate and no
    positional fallback to keep working. The id is validated before it is
    written, not trusted.

    An optional ``snapshot`` carries the item's text as it read when the heart
    was tapped, so a mark stays legible after the thing it names is gone - a
    note deleted, or a judge finding reworded into a different ``issue_key`` on
    the next run. It is whitelisted and truncated on the way in, and never read
    back by this screen, which still renders live items; see
    :func:`favorites.sanitize_snapshot`.
    """
    if not _safe_id(project_id):
        return jsonify({"error": "Bad request"}), 400
    project_dir = _resolve_project_dir(project_id)
    if not project_dir.exists():
        return jsonify({"error": "Project not found"}), 404

    data = request.json or {}
    # A JSON body can be truthy and still not be an object -- a bare string or
    # a list -- and `.get` on those is an unhandled 500 rather than the 400
    # this endpoint answers every other malformed request with.
    if not isinstance(data, dict):
        return jsonify({"error": "Bad request"}), 400
    fav_id = data.get("id")
    favorite = data.get("favorite")

    if not favorites_store.is_valid_id(fav_id):
        return jsonify({"error": "Malformed favorite id"}), 400
    # Explicit, because this is a toggle and a missing field must not read as
    # "unfavorite": the caller says which way it went.
    if not isinstance(favorite, bool):
        return jsonify({"error": "favorite must be true or false"}), 400

    # Unvalidated here on purpose: `append_favorite` runs it through
    # `sanitize_snapshot`, which drops what it does not recognise instead of
    # failing. The mark is the point and the text is a convenience, so a heart
    # must still land when the snapshot beside it is malformed.
    try:
        favorites_store.append_favorite(
            project_dir, fav_id, favorite, snapshot=data.get("snapshot")
        )
    except Exception as e:
        app.logger.exception("Failed to record favorite %s", fav_id)
        return jsonify({"error": str(e)}), 500

    return jsonify({"ok": True, "favorite": favorite})


def _is_tailnet_addr(addr: str) -> bool:
    """True for Tailscale's 100.64.0.0/10 CGNAT range."""
    try:
        return ipaddress.ip_address(addr) in ipaddress.ip_network("100.64.0.0/10")
    except ValueError:
        return False


def _print_access_urls(port: int, host: str = "0.0.0.0") -> None:
    """Print the startup banner.

    The reloader guard is the caller's business — scripts/serve.py runs under
    waitress, where WERKZEUG_RUN_MAIN is never set and an early return would
    swallow the banner entirely.
    """
    import socket

    print("=" * 70)
    print(f"  Translation Web UI — running on port {port}")
    print("=" * 70)
    print(f"  Local:    http://localhost:{port}")
    if host in ("127.0.0.1", "localhost", "::1"):
        print("  Bound to loopback only — `tailscale serve` is the door in.")
        print("  Run `tailscale serve status` for the https://<machine>.<tailnet>.ts.net name.")
        print("=" * 70)
        return
    try:
        addrs = sorted(set(socket.gethostbyname_ex(socket.gethostname())[2]))
    except socket.gaierror:
        addrs = []
    lan = [a for a in addrs if not _is_tailnet_addr(a)]
    tailnet = [a for a in addrs if _is_tailnet_addr(a)]
    for addr in lan:
        print(f"  Network:  http://{addr}:{port}")
    if lan:
        print("  (Phones/tablets on the same Wi-Fi: pick a Network URL above.)")
    for addr in tailnet:
        print(f"  Tailnet:  http://{addr}:{port}")
    if tailnet:
        print("  (Tailnet addresses reach this machine from anywhere via Tailscale.)")
    print("=" * 70)


def _debug_enabled() -> bool:
    """Whether to run the dev server with Werkzeug's debugger.

    Off unless BOOKS_DEBUG explicitly opts in: the debugger is an RCE console,
    and the unattended service must never be able to acquire one by accident.
    """
    import os

    return os.environ.get("BOOKS_DEBUG", "").strip().lower() in ("1", "true", "yes", "on")


if __name__ == "__main__":
    import os

    debug = _debug_enabled()
    # With debug on, the reloader runs this block twice (parent + child); only
    # the child, identified by WERKZEUG_RUN_MAIN, should print.
    if not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        _print_access_urls(5000, host="0.0.0.0")
    app.run(debug=debug, host="0.0.0.0", port=5000)
