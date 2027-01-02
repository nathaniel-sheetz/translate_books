"""Harness orchestration: one function per translate-harness CLI command.

Each function composes the existing ``src/`` / ``scripts/`` primitives for one beat
of the pipeline. There is **no new business logic** here (same DRY stance as
``src/harness_guard.py``): prompts are built by ``style_guide_wizard`` /
``glossary_bootstrap``, drafts are parsed/validated by those modules plus
``harness_guard``, and the paid/deterministic stages are the existing
``scripts/translate_book.py`` / ``score_difficulty`` / ``build_epub`` paths.

Two shapes of beat:

  * **In-process** (return a dict the CLI prints as JSON): the style-guide and
    glossary beats, ``setup``, and ``difficulty`` — the parts that had *no*
    non-interactive entry point before (the gap this layer fills).
  * **Subprocess** (stream live output, return a dict carrying ``exit_code``):
    ``chunk`` / ``cost`` / ``translate`` / ``epub`` wrap the existing CLIs so the
    cost-gate semantics stay in exactly one place (``translate_book.py``).
    ``chunk``/``cost`` always pass ``--cost-only`` and physically cannot spend;
    ``translate`` fails closed without ``--yes`` (returning a bare int there). The
    wrapped script prints a ``HARNESS_RESULT:`` sentinel that ``_run_script`` captures
    so the command mirrors a FRESH structured result to ``last_output.json``
    (friction-log #18) rather than leaving the previous command's behind.

The agent writes the four *draft* artifacts itself (answers, follow-ups, style
guide, glossary proposals); the harness writes the *prompts* and the *final*
artifacts (``style.json`` / ``glossary.json``).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from src.harness import state

_log = logging.getLogger(__name__)

# Valid ``GlossaryTermType`` values, for normalizing an agent-supplied type_guess.
_GLOSSARY_TYPES: frozenset[str] = frozenset(
    {"character", "place", "concept", "technical", "other"}
)

# Spawn modes for the subagent backend (Step 4B). The agent asks the user to pick
# one and it is persisted to the project config:
#   sequential — one chunk at a time, document order (max continuity).
#   chapter    — DEFAULT: a window of N chapters runs in parallel, each completed
#                wave-by-wave on chunk position before the next window starts.
#   all        — every chunk in bounded batches, no cross-chunk ordering (fastest).
_PARALLELISM_MODES = ("sequential", "chapter", "all")


def _spawn_plan_from_cfg(cfg: dict) -> tuple[dict, dict]:
    """Build ``spawn_plan`` from project config; enforce ``window <= batch_size``.

    Returns ``(spawn_plan, patches)`` where ``patches`` holds any config keys that
    were clamped (caller may persist them).
    """
    window = int(cfg.get("parallel_window") or 3)
    batch_size = int(cfg.get("batch_size") or 3)
    patches: dict = {}
    if window > batch_size:
        window = batch_size
        patches["parallel_window"] = window
    return {
        "parallelism": cfg.get("parallelism") or "chapter",
        "window": window,
        "batch_size": batch_size,
    }, patches


def _read_draft_text(path: Path) -> str | None:
    """Read a ``.draft.txt`` file; return ``None`` when missing or unreadable."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None

# Claude Code worker aliases whose extended thinking can be toggled ON by a
# "think hard" keyword in the spawn prompt. ``fable`` is deliberately absent: it
# is always-on (nothing to toggle), so a worker on it is treated as not
# thinking-capable for the opt-in gate (the analog of the GUI hiding the box).
_THINKING_WORKER_ALIASES = frozenset({"sonnet", "opus", "haiku"})


def _worker_supports_thinking(worker_model: str) -> bool:
    """True if a subagent worker on *worker_model* can be nudged into extended thinking.

    Workers are pinned to a Claude Code **alias** (``sonnet``/``opus``/``haiku``/
    ``fable``), not a full model id, so ``api_translator.model_supports_thinking``
    (which matches ``claude-sonnet-5`` etc.) can't be applied to it directly. The
    keyword-triggerable aliases toggle on via a "think hard" spawn keyword; ``fable``
    is always-on (nothing to toggle) → ``False``. A full Claude model id (non-alias)
    falls back to the API-path support check. Cursor / non-Claude ids (``grok-*``,
    ``auto``, ``gpt-*``, ``composer-*``, …) never get the Claude thinking keyword.
    """
    if not worker_model:
        return False
    alias = worker_model.strip().lower()
    if alias in _THINKING_WORKER_ALIASES:
        return True
    if alias == "fable":
        return False
    # Cursor headless models and other non-Claude ids: never inject "think hard".
    if not alias.startswith("claude-"):
        return False
    from src.api_translator import model_supports_thinking
    return model_supports_thinking(worker_model)


def _warn_cursor_claude_model(cli: str, worker_model: str) -> str | None:
    """Return a warning when cursor is paired with a Claude-looking worker_model."""
    from src.harness.headless import warn_cursor_claude_model
    return warn_cursor_claude_model(cli, worker_model)


def _default_worker_model(cfg: dict) -> str:
    """The worker model for a book that never pinned one.

    A function of the book's *resolved* ``headless_cli``, not a literal: ``sonnet``
    is a Claude alias, and defaulting a Cursor book to it only ever produced a
    warning after the fact. Goes through
    :func:`~src.harness.profile.resolve_cli` so a book that never pinned a CLI
    follows the agent driving it, the same way its waves do — otherwise this
    would advertise ``sonnet`` for a wave about to launch ``cursor-agent``.
    See :func:`~src.harness.headless.default_worker_model`.
    """
    from src.harness.headless import default_worker_model
    from src.harness.profile import resolve_cli
    return default_worker_model(resolve_cli(cfg)[0])


# ── helpers ────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def _quiet_stdout():
    """Route a helper's chatty ``print``s to stderr so stdout stays clean JSON."""
    with contextlib.redirect_stdout(sys.stderr):
        yield


# A wrapped script's stage failure, e.g. "  ERROR in translate: Template file not
# found: prompts/translation.txt" (scripts/translate_book.py). Captured off the stdout
# stream so the diagnosis reaches last_output.json's ``error`` (friction-log #6 — the
# artifact recorded exit_code 1 with error: null, and the only readable cause was in
# stdout, which the skill tells the agent never to parse).
_SCRIPT_ERROR_RE = re.compile(r"^\s*ERROR\b[^:]*:\s*(?P<msg>.+?)\s*$")


def _run_script(cmd: list[str]) -> tuple[int, dict | None, str | None]:
    """Run a repo script as a subprocess from the repo root, streaming its stdout.

    The agent sees the script's real output (cost estimate, progress) live as it
    happens, and the cost-gate logic stays in the wrapped CLI rather than being
    re-derived. While streaming, capture the single ``HARNESS_RESULT:`` sentinel
    line the wrapper prints (``state.emit_harness_result``) and return it parsed,
    so the streaming command can mirror a FRESH structured result to
    ``last_output.json`` instead of leaving the previous command's behind
    (friction-log #18). The sentinel line is kept out of the human stream.

    Force UTF-8 in the child so accented output survives a cp1252 Windows console
    (friction-log #4); reconfiguring the parent's stdout does not reach the child.
    Also retain the last ``ERROR ...:`` line seen so a failure carries a readable
    cause (friction-log #6). Returns ``(returncode, summary | None, error | None)``.
    """
    sys.stdout.flush()
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.Popen(
        [sys.executable, *cmd],
        cwd=str(state.REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=None,  # inherit: errors/tracebacks still surface live
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    summary: dict | None = None
    last_error: str | None = None
    if proc.stdout is not None:
        for line in proc.stdout:
            if line.startswith(state.HARNESS_RESULT_PREFIX):
                payload = line[len(state.HARNESS_RESULT_PREFIX):].strip()
                try:
                    summary = json.loads(payload)
                except json.JSONDecodeError:
                    summary = None  # malformed sentinel -> fall back to a minimal result
                continue  # machine-only line: never echo to the human stream
            match = _SCRIPT_ERROR_RE.match(line)
            if match:
                last_error = match.group("msg")
            print(line, end="")
    rc = proc.wait()
    return rc, summary, last_error


def _stream_result(
    command: str, rc: int, summary: dict | None, error: str | None = None
) -> dict:
    """Shape a streaming command's return: a fresh dict carrying the exit code.

    Always returns a dict (never a bare int) so ``main()`` writes a fresh
    ``last_output.json`` for this command — closing the stale-artifact trap
    (friction-log #18) even when the wrapped script emitted no sentinel. ``main()``
    propagates ``exit_code`` as the process exit status.

    On a non-zero exit, fill ``error`` from the wrapped script's last ``ERROR`` line
    so the documented "read the artifact, never parse stdout" contract actually yields
    a diagnosis (friction-log #6). A sentinel-supplied ``error`` is more specific, so
    it wins; the scraped line is only a fallback.
    """
    result = dict(summary) if summary else {}
    # Harness-authoritative keys win: a wrapped script's sentinel must never
    # overwrite the command name or the real process exit code we recorded.
    result["command"] = command
    result["exit_code"] = rc
    if rc != 0 and error and not result.get("error"):
        result["error"] = error
    return result


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


#: Appended to a prepare step's instructions when its payload carries ``sections``.
_SECTIONS_HINT = (
    " `sections` gives the 1-based line range of each block inserted into prompt_path. "
    "The source sample, house context and precedent repeat across beats: Read by "
    "offset/limit only the blocks you have not already read, plus every line outside "
    "the listed ranges (the instructions)."
)


def _prompt_sections(prompt: str, blocks: dict[str, str]) -> dict[str, list[int]]:
    """``{name: [first_line, last_line]}`` for each block ``prompt`` carries.

    A block is found by its opening text and runs as far as the prompt matches
    it, so a sample the template cut short still gets its true range. Blocks
    that are empty or absent are left out.
    """
    out: dict[str, list[int]] = {}
    for name, block in blocks.items():
        block = (block or "").strip()
        if not block:
            continue
        probe = min(len(block), 200)
        idx = prompt.find(block[:probe])
        while idx == -1 and probe > 20:  # cut short before the probe ran out
            probe //= 2
            idx = prompt.find(block[:probe])
        if idx == -1:
            continue
        span = len(os.path.commonprefix([prompt[idx:idx + len(block)], block]))
        first = prompt.count("\n", 0, idx) + 1
        out[name] = [first, first + prompt[idx:idx + span].rstrip().count("\n")]
    return out


# ── setup ──────────────────────────────────────────────────────────────────

def setup(
    project: str | None = None,
    *,
    url: str = "",
    epub: str = "",
    epub_keep_docs: list[str] | None = None,
    epub_drop_docs: list[str] | None = None,
    ocr: str = "",
    chapter_pattern: str = "auto",
    custom_regex: str | None = None,
    target_language: str | None = None,
    locale: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    title: str | None = None,
    author: str | None = None,
    language_code: str | None = None,
    task: str | None = None,
    source_language_code: str | None = None,
    always_include_dialogue: bool | None = None,
    always_include_image_instructions: bool | None = None,
    front_matter_titles: list[str] | None = None,
    back_matter_titles: list[str] | None = None,
    min_chapter_size: int | None = None,
    auto_strip_boilerplate: bool = True,
    footnotes: str = "import",
    heading_level=None,
    case_sensitive_custom: bool = False,
    groups: list[str] | None = None,
) -> dict:
    """Create the project, persist config, run ingest + split (NOT chunk).

    ``groups`` joins the book to existing book groups (``prompts/book_groups.json``)
    so its siblings pre-fill the style guide, address map and glossary. The
    result lists the groups there are, so the agent can ask about any not named.

    ``task="modernize"`` makes a modernize book (:mod:`src.modernize.mode`): the
    source is in the target language, so ``source_language_code`` defaults to
    the target's ``language_code`` and the dialogue block goes on every chunk
    (the old raya dialogue is not detected as dialogue, and every chunk needs
    the rules). Either can still be given explicitly.

    Chunking is deferred to ``chunk`` so it can use the glossary-informed
    difficulty score. Wipes any prior ``.harness/`` working state for a clean run.

    ``epub`` ingests a local EPUB instead of a Gutenberg ``url``; the book's own
    title/author metadata fill in ``title``/``author`` when those are omitted
    and the project config has none yet (a re-run never overwrites a title
    set by hand). ``ocr`` names a book folder of the OCR library
    (:mod:`src.ocr_library`) and fills them the same way; ``ocr_find`` looks
    the folder up.
    """
    if sum(map(bool, (url, epub, ocr))) > 1:
        raise ValueError("--url, --epub and --ocr are mutually exclusive")
    from src.house import groups as house_groups

    unknown_groups = [g for g in groups or [] if g not in house_groups.load_groups()]
    if unknown_groups:
        raise ValueError(
            f"unknown book group(s) {unknown_groups}; create one with "
            "`group join --project <slug> --group <id> --kind series|domain`"
        )
    md_title = md_author = None
    if epub:
        epub_file = Path(epub)
        if not epub_file.is_file():
            raise ValueError(f"EPUB not found: {epub}")
        if title is None or author is None:
            if str(state.REPO_ROOT) not in sys.path:
                sys.path.insert(0, str(state.REPO_ROOT))
            from scripts.ingest_epub import EpubPackage
            md = EpubPackage(epub_file).metadata
            md_title = md.get("title") or None
            md_author = md.get("creator") or None
    ocr_info: dict = {}
    if ocr:
        from src import ocr_library

        ocr_folder = ocr_library.resolve(ocr)
        ocr_info = ocr_library.describe(ocr_folder, projects=[])
        md_title, md_author = ocr_info["title"], ocr_info["author"]

    # Name the project folder. An explicit --project is honored verbatim (and may
    # reuse an existing dir — the re-run-on-the-same-project path). Otherwise the
    # folder is named from the book title, suffixing on collision so a second copy
    # of the same book lands beside the first instead of clobbering it (#22).
    if project:
        project_dir = state.resolve_project_dir(project, must_exist=False)
    elif title or md_title:
        project_dir = state.available_project_dir(state.slugify(title or md_title))
    else:
        raise ValueError(
            "provide --title (the folder is named from it) or --project <slug>"
        )
    if ocr:  # before anything in the project is touched
        ocr_library.check_import(ocr_folder, project_dir)
    project_dir.mkdir(parents=True, exist_ok=True)

    # A brand-new book takes its language from the operator's harness defaults
    # when no flag names one (a re-run keeps whatever the book already has).
    if not state.config_path(project_dir).exists() and (
        target_language is None or locale is None
    ):
        from src.harness import defaults as hdefaults

        try:
            lang = hdefaults.load_defaults()[0]["language"]
        except hdefaults.DefaultsError as exc:
            from src.harness_guard import HarnessValidationError

            raise HarnessValidationError(
                f"{exc} — fix the file, or pass both --target-language and --locale"
            ) from None
        target_language = target_language or lang.get("target_language")
        locale = locale or lang.get("locale")

    # Preserve prior config, override only the keys explicitly provided this run.
    cfg = state.load_config(project_dir)
    for key, value in {
        "target_language": target_language,
        "locale": locale,
        "provider": provider,
        "model": model,
        "title": title,
        "author": author,
        "language_code": language_code,
        "always_include_dialogue": always_include_dialogue,
        "always_include_image_instructions": always_include_image_instructions,
        "task": task,
        "source_language_code": source_language_code,
    }.items():
        if value is not None:
            cfg[key] = value
    if task == "modernize":
        from src.modernize.mode import language_name
        code = source_language_code or cfg.get("language_code") or "es"
        cfg["source_language_code"] = code
        cfg["source_language"] = language_name(code)
        if always_include_dialogue is None:
            cfg["always_include_dialogue"] = True
    elif source_language_code is not None:
        from src.modernize.mode import language_name
        cfg["source_language"] = language_name(source_language_code)
    for key, value in (("title", md_title), ("author", md_author)):
        if value is not None and not cfg.get(key):
            cfg[key] = value

    # Fresh drafts/prompts. The image ledger is not a draft: it is the only
    # record of which files in images/ are replacements, and without it they
    # can no longer be reverted.
    state.ensure_harness_dir(project_dir, clean=True, keep=("images",))
    cfg["run_id"] = state.new_run_id(project_dir)  # a clean run starts a new run id
    state.save_config(project_dir, cfg)

    if str(state.REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(state.REPO_ROOT))
    from scripts.translate_book import (
        stage_ingest,
        stage_split,
        load_pipeline_state,
        save_pipeline_state,
    )

    args = SimpleNamespace(
        url=url or "",
        epub=epub or "",
        epub_keep_docs=epub_keep_docs or [],
        epub_drop_docs=epub_drop_docs or [],
        ocr=ocr or "",
        chapter_pattern=chapter_pattern,
        custom_regex=custom_regex,
        min_chapter_size=min_chapter_size if min_chapter_size is not None else 100,
        front_matter_titles=front_matter_titles or None,
        back_matter_titles=back_matter_titles or None,
        auto_strip_boilerplate=auto_strip_boilerplate,
        heading_level=heading_level,
        case_sensitive_custom=case_sensitive_custom,
        # 'import' (default) captures Gutenberg footnotes as [FOOTNOTE:N] tokens +
        # footnotes.json so the skill can offer keep/drop at Step 0; a harmless no-op
        # when the source has none (or on the local source.txt path, which skips
        # detection). Without this field stage_ingest defaulted to 'drop' (friction #2).
        footnotes=footnotes,
    )
    ocr_warnings = list(ocr_info.get("warnings", []))
    if ocr and not cfg.get("author"):
        ocr_warnings.append(
            "the OCR library names no author for this book. Set it with config-set --project "
            f"{project_dir.name} --key author --value \"<Author>\".")
    split_error = None
    with _quiet_stdout():
        pstate = load_pipeline_state(project_dir)
        pstate = stage_ingest(args, project_dir, pstate)
        save_pipeline_state(project_dir, pstate)
        try:
            pstate = stage_split(args, project_dir, pstate)
        except ValueError as exc:
            if not ocr:
                raise
            split_error = exc
        save_pipeline_state(project_dir, pstate)

    for gid in groups or []:
        house_groups.join_group(project_dir.name, gid)
    if split_error is not None:
        raise ValueError(_ocr_split_failure(
            project_dir, split_error, ocr_warnings)) from split_error

    chapters = sorted((project_dir / "chapters").glob("chapter_*.txt"))
    # Heading-derived hints. On the URL path ingest fills suggested_pattern /
    # chapter_report from the HTML; on the local source.txt path we derive them
    # here (parity) so setup can flag a wrong pattern or an under-split instead
    # of returning nulls and silently carrying a 1-chapter book to EPUB (#1/#2).
    hints = _pattern_hints(
        project_dir,
        requested=args.chapter_pattern,
        custom_regex=args.custom_regex,
        min_chapter_size=args.min_chapter_size,
        front_matter_titles=args.front_matter_titles,
        back_matter_titles=args.back_matter_titles,
        auto_strip_boilerplate=args.auto_strip_boilerplate,
        heading_level=heading_level,
        case_sensitive_custom=case_sensitive_custom,
    )
    warnings = list(hints["warnings"])
    if ocr:
        warnings += ocr_warnings
    return {
        "project_dir": str(project_dir),
        "config": state.load_config(project_dir),
        "chapters": [c.stem for c in chapters],
        "chapter_count": len(chapters),
        "pattern_used": hints["pattern_used"],  # the pattern actually split on
        "dropped": pstate.get("dropped", []),  # sections detected but not written
        # Level table; null without a sidecar. `applied` says whether the split
        # actually anchored on it.
        "heading_outline": _outline_result(
            hints["outline_report"] or {}, hints["pattern_used"]),
        "ledger": _split_ledger(
            _outline_result(hints["outline_report"] or {}, hints["pattern_used"]),
            hints["heading_outline"], hints["sections"], pstate.get("dropped", [])),
        "footnotes_detected": pstate.get("footnote_count", 0),  # notes found at ingest
        "footnotes_mode": pstate.get("footnote_mode"),  # 'import' | 'drop' | None
        "source_format": (pstate.get("source_format") or ("gutenberg" if url else None)) if (url or epub or ocr) else None,
        # EPUB path: publisher/edition documents left out, with the reason
        # (full record in ingest_report.json). Empty on every other path.
        "epub_dropped_docs": pstate.get("epub_dropped_docs", []) if epub else [],
        # OCR library path: which book folder, and the content reviews copied in.
        "ocr_source": pstate.get("ocr_source") if ocr else None,
        "reviews": ocr_info.get("reviews", []),
        "source_words": pstate.get("source_words"),
        "suggested_pattern": pstate.get("suggested_pattern") or hints["detected"],
        "chapter_report": pstate.get("chapter_report") or _local_chapter_report(hints["sections"]),
        "warnings": warnings,  # e.g. "1 chapter for an 87KB source"
        "chunks_dir_exists": (project_dir / "chunks").exists(),  # expected False
        "groups": house_groups.describe(project_dir.name),
        "next": "style-guide prepare-questions",
    }


def _ocr_split_failure(project_dir: Path, error: ValueError, warnings: list[str]) -> str:
    """What to do about a book that imported but did not split.

    The import is complete by then, so the next step is ``split`` on the same
    project: a second ``setup --ocr`` would start another one beside it.
    """
    from src import book_splitter

    lines = [str(error),
             f"The book was imported into {project_dir.name}, but not split. Read its "
             f"source.txt, then run split --project {project_dir.name} with other options "
             "(--heading-level, --chapter-pattern). Don't run setup --ocr again: it would "
             "start a second project."]
    outline = book_splitter.load_heading_outline(project_dir)
    if outline:
        text = _read_source(project_dir)
        anchors, _ = book_splitter.locate_headings(text, outline)
        report = book_splitter.select_heading_level(anchors, text)
        if report["selected"] is None:
            levels = "; ".join(f"{name}: {s['n']} sections, {s['tiny']} of them tiny"
                               for name, s in report["levels"].items())
            lines.append(
                f"headings.json was not used: {report['reason']}"
                f"{f' ({levels})' if levels else ''}. Many tiny sections mean the headings "
                "matched a printed table of contents first: remove it from source.txt.")
    return "\n".join(lines + [f"- {w}" for w in warnings])


def ocr_find(query: str) -> dict:
    """Books in the OCR library whose folder, title or author holds these words."""
    from src import ocr_library

    return ocr_library.find(query)


# ── chapter-scoped book rules ──────────────────────────────────────────────

def style_rule_list(project: str) -> dict:
    """The book's own rules (style_rules.json), with what each reaches."""
    from src.house.scope import book_chapter_ids, chapter_labels
    from src.judges.context import load_book_rules

    project_dir = state.resolve_project_dir(project)
    labels = chapter_labels(project_dir)
    chunks = _load_chunks_for_rules(project_dir)
    return {
        "rules": [_describe_book_rule(project_dir, r, labels, chunks) for r in load_book_rules(project_dir)],
        "chapters": [{"id": c, "label": labels.get(c, "")} for c in book_chapter_ids(project_dir)],
    }


def style_rule_set(project: str, *, rule_id: str, rule: str, note: str | None = None,
                   since: str | None = None, until: str | None = None,
                   triggers: list[str] | None = None) -> dict:
    """Add or replace a book rule. A window or triggers sends it to the translator.

    ``since`` / ``until`` are chapter ids (``chapter_13``), the split's file ids,
    which is not the book's numbering when it has front matter: ``style-rule
    list`` prints both.

    Replacing merges into the existing entry: ``None`` keeps a field's current
    value, an empty value clears it, and fields this call does not manage
    (``enforce``, ``settles``, ...) are kept.
    """
    from src.house.scope import book_chapter_ids, chapter_labels, has_window, window_problems
    from src.judges.context import load_book_rules, load_house_rules, rule_triggers, save_book_rule

    project_dir = state.resolve_project_dir(project)
    rule_id = rule_id.strip()
    existing = next((r for r in load_book_rules(project_dir) if r.get("id") == rule_id), None)
    entry: dict = dict(existing or {})
    entry.pop("text", None)  # an older entry's spelling of "rule"
    entry["id"] = rule_id
    entry["rule"] = rule.strip()
    for key, value in (("note", note), ("since", since), ("until", until)):
        if value is None:
            continue
        if value.strip():
            entry[key] = value.strip()
        else:
            entry.pop(key, None)
    if triggers is not None:
        kept = [t for t in (s.strip() for s in triggers) if t]
        if kept:
            entry["triggers"] = kept
        else:
            entry.pop("triggers", None)
    if not entry["id"] or not entry["rule"]:
        raise ValueError("a rule needs an id and its text")
    if (has_window(entry) or rule_triggers(entry)) and rule_id in {
        str(r.get("id") or "").strip() for r in load_house_rules()
    }:
        raise ValueError(f"{rule_id!r} is a house rule's id; a book entry with it only overrides "
                         "that rule's note, so a chapter-scoped rule needs its own id")
    problems = window_problems([entry], book_chapter_ids(project_dir))
    if problems:
        raise ValueError("; ".join(problems))
    replaced = save_book_rule(project_dir, entry)
    described = _describe_book_rule(project_dir, entry, chapter_labels(project_dir),
                                    _load_chunks_for_rules(project_dir))
    warnings = []
    if described["to_translator"] and described["chunks"] == 0:
        warnings.append(f"rule {entry['id']!r} reaches no chunk yet (no chunks, or none in its window "
                        "and triggers)")
    return {"rule": described, "replaced": replaced, "warnings": warnings}


def style_rule_remove(project: str, *, rule_id: str) -> dict:
    from src.judges.context import remove_book_rule

    project_dir = state.resolve_project_dir(project)
    return {"removed": remove_book_rule(project_dir, rule_id), "id": rule_id}


def _load_chunks_for_rules(project_dir: Path) -> list:
    """The book's chunks, loaded once for every rule a listing describes."""
    from src.utils.file_io import load_chunk

    chunks = []
    for path in sorted((project_dir / "chunks").glob("*.json")):
        try:
            chunks.append(load_chunk(path))
        except Exception:  # noqa: BLE001 - a broken chunk just is not counted
            continue
    return chunks


def _describe_book_rule(project_dir: Path, rule: dict, labels: dict, chunks: list) -> dict:
    """The rule, its window in the book's labels, and how many chunks it reaches."""
    from src.house.match import any_trigger
    from src.house.scope import has_window, rule_in_scope, rule_window, window_text
    from src.judges.context import rule_triggers

    to_translator = has_window(rule) or bool(rule_triggers(rule))
    reached = 0
    if to_translator:
        for chunk in chunks:
            if rule_in_scope(rule, chunk.chapter_id) and (
                not rule_triggers(rule) or any_trigger(rule_triggers(rule), chunk.source_text)
            ):
                reached += 1
    return {
        **rule,
        "window": window_text(*rule_window(rule), labels),
        "to_translator": to_translator,
        "chunks": reached if to_translator else None,
    }


# ── book groups and precedent ──────────────────────────────────────────────

def group_list(project: str | None = None) -> dict:
    """Every book group, and which ones ``project`` is in."""
    from src.house import groups as house_groups

    slug = state.resolve_project_dir(project).name if project else None
    return house_groups.describe(slug)


def group_join(project: str, *, group: str, kind: str | None = None,
               about: str | None = None) -> dict:
    """Add the book to a group (creating it when ``kind`` is given)."""
    from src.house import groups as house_groups

    project_dir = state.resolve_project_dir(project)
    joined = house_groups.join_group(project_dir.name, group, kind=kind, about=about)
    return {**house_groups.describe(project_dir.name), "group": joined,
            "next": "precedent --project <slug> (rebuild the sibling snapshot)"}


def group_leave(project: str, *, group: str) -> dict:
    from src.house import groups as house_groups

    project_dir = state.resolve_project_dir(project)
    left = house_groups.leave_group(project_dir.name, group)
    return {**house_groups.describe(project_dir.name), "group": left}


def precedent(project: str, *, rebuild: bool = True) -> dict:
    """(Re)build the book's sibling-precedent snapshot and summarize it."""
    from src.house.precedent import cache_path, load_precedent, series_pairs

    project_dir = state.resolve_project_dir(project)
    doc = load_precedent(project_dir, rebuild=rebuild)
    pairs, pair_divergence = series_pairs(doc)
    glossary = doc.get("glossary") or {}
    return {
        "precedent_path": str(cache_path(project_dir)),
        "built_at": doc.get("built_at"),
        "siblings": doc.get("siblings") or [],
        "style_questions": len(doc.get("style") or {}),
        "address_pairs": len(pairs),
        "address_divergence": pair_divergence,
        "glossary_terms": len(glossary),
        "glossary_divergent": sorted(e["english"] for e in glossary.values() if e.get("divergent")),
    }


# ── collections (one volume bound from several projects) ───────────────────

def _collection_summary(coll) -> dict:
    return {
        "collection": coll.slug,
        "collection_dir": str(coll.path),
        "group": coll.group,
        "members": coll.member_slugs,
    }


def _collection_next(report: dict) -> str:
    if report.get("stale_precedent"):
        slugs = " ".join(w["member"] for w in report["stale_precedent"])
        return (f"rebuild the stale precedent snapshots ({slugs}) with `precedent --project "
                f"<slug>`, then draft each work's style guide and glossary in order")
    return "draft each work's style guide and glossary in member order; later works pre-fill from earlier ones"


def collection_create(slug: str, *, members: list[str], title: str | None = None,
                      group: str | None = None, group_kind: str | None = None,
                      parent: str | None = None) -> dict:
    """Bind existing projects into a collection and join them to its book group."""
    from src import collection as collection_mod

    coll, report = collection_mod.create(slug, members=members, title=title, group=group,
                                         group_kind=group_kind, parent=parent)
    return {**_collection_summary(coll), **report, "next": _collection_next(report)}


def collection_add(slug: str, *, member: str, position: int | None = None,
                   group_kind: str | None = None) -> dict:
    from src import collection as collection_mod

    coll = collection_mod.load_collection(collection_mod.resolve_collection_dir(slug))
    report = collection_mod.add_member(coll, member, position=position, group_kind=group_kind)
    return {**_collection_summary(coll), **report, "next": _collection_next(report)}


def collection_remove(slug: str, *, member: str, keep_group: bool = False) -> dict:
    from src import collection as collection_mod

    coll = collection_mod.load_collection(collection_mod.resolve_collection_dir(slug))
    report = collection_mod.remove_member(coll, member, keep_group=keep_group)
    return {**_collection_summary(coll), **report}


def collection_reorder(slug: str, *, members: list[str]) -> dict:
    from src import collection as collection_mod

    coll = collection_mod.load_collection(collection_mod.resolve_collection_dir(slug))
    collection_mod.reorder(coll, members)
    return _collection_summary(coll)


def collection_status(slug: str) -> dict:
    """Per-member stage, translated share and open findings (read-only).

    Built from the library card each member's dashboard already computes, so
    the numbers here and on ``/read/`` never disagree.
    """
    from src import collection as collection_mod
    from web_ui.evaluations import REVIEW_JUDGE_TYPES
    from web_ui.project_cards import build_project_card, harness_stage

    coll = collection_mod.load_collection(collection_mod.resolve_collection_dir(slug))
    rows = []
    for m in coll.members:
        if m.path is None:
            rows.append({"slug": m.slug, "missing": True, "stage": None})
            continue
        card = build_project_card(m.path, m.slug)
        total = card["total_chunks"]
        judge = sum(card["flag_counts"].get(k, 0) for k in REVIEW_JUDGE_TYPES)
        rows.append({
            "slug": m.slug,
            "part_title": collection_mod.part_title(m),
            "stage": harness_stage(card),
            "status": card["status"],
            "chapters": f'{card["chapters_translated"]}/{card["chapters_total"]}',
            "translated_pct": round(100 * card["translated_chunks"] / total) if total else 0,
            "open_findings": {
                "judge": judge,
                "annotations_awaiting_review": card["awaiting_review"],
                "empty_footnotes": card["empty_footnotes"],
            },
        })
    ready = bool(rows) and all(r.get("stage") == "fully-translated" for r in rows)
    pending = [r["slug"] for r in rows if r.get("stage") != "fully-translated"]
    return {
        **_collection_summary(coll),
        "works": rows,
        "ready_to_build": ready,
        "stale_precedent": collection_mod.stale_precedent_warnings(coll),
        "next": ("every work is translated — build the volume EPUB"
                 if ready else
                 f"still to translate: {', '.join(pending)} (build with allow_partial to preview)"),
    }


def collection_epub(slug: str, *, allow_partial: bool = False, target: str = "kindle") -> dict:
    """Build the volume EPUB (fails on an untranslated member unless ``allow_partial``)."""
    from src import collection as collection_mod
    from src.epub_builder import build_collection_epub

    cdir = collection_mod.resolve_collection_dir(slug)
    result = build_collection_epub(cdir, allow_partial=allow_partial, target=target)
    return {
        "collection": cdir.name,
        "collection_dir": str(cdir),
        "target": target,
        "epub_path": str(result.path),
        "works": result.works,
        "endnotes": result.endnotes,
    }


# ── split (review beat) ─────────────────────────────────────────────────────

def _read_source(project_dir: Path) -> str:
    source_path = project_dir / "source.txt"
    if not source_path.exists():
        raise FileNotFoundError(f"source.txt not found in {project_dir}")
    return source_path.read_text(encoding="utf-8")


def _detect_sections(
    book_text: str,
    *,
    pattern_type: str,
    custom_regex: str | None,
    min_chapter_size: int | None,
    front_matter_titles: list[str] | None,
    back_matter_titles: list[str] | None,
    auto_detect_front_matter: bool,
    auto_detect_back_matter: bool,
    auto_strip_boilerplate: bool = True,
    collect_dropped: list | None = None,
    heading_outline: list | None = None,
    heading_level=None,
    case_sensitive_custom: bool = False,
    collect_outline_report: dict | None = None,
    outline_error: str | None = None,
):
    """Run the shared splitter with the harness's defaults filled in."""
    from src.book_splitter import split_book_into_chapters

    return split_book_into_chapters(
        book_text=book_text,
        pattern_type=pattern_type or "roman",
        custom_regex=custom_regex,
        min_chapter_size=min_chapter_size if min_chapter_size is not None else 100,
        front_matter_titles=front_matter_titles or None,
        back_matter_titles=back_matter_titles or None,
        auto_detect_front_matter=auto_detect_front_matter,
        auto_detect_back_matter=auto_detect_back_matter,
        auto_strip_boilerplate=auto_strip_boilerplate,
        collect_dropped=collect_dropped,
        heading_outline=heading_outline,
        heading_level=heading_level,
        case_sensitive_custom=case_sensitive_custom,
        collect_outline_report=collect_outline_report,
        outline_error=outline_error,
    )


def _load_outline(project_dir, requested: str | None) -> tuple[list | None, list[str]]:
    """Load ``headings.json``, failing closed when it was asked for by name.

    Returns ``(outline, errors)``. A broken sidecar is a hard error under
    ``--chapter-pattern headings`` (the caller demanded the outline path, so
    silently regexing would answer a different question) and a warning under
    ``auto`` (where the regex fallback is legitimate — it just must not look
    like the project simply predates the sidecar).
    """
    from src import book_splitter

    errors: list[str] = []
    outline = book_splitter.load_heading_outline(project_dir, collect_error=errors)
    if errors and requested == "headings":
        from src.harness_guard import HarnessValidationError

        raise HarnessValidationError(errors[0])
    return outline, errors


def _outline_result(outline_report: dict, pattern_used: str) -> dict | None:
    from src.book_splitter import shape_outline_report
    return shape_outline_report(outline_report, pattern_used)


def _split_ledger(
    outline_report: dict | None,
    heading_outline: list | None,
    sections: list,
    dropped: list,
) -> dict:
    from src.book_splitter import split_ledger
    return split_ledger(outline_report, heading_outline, sections, dropped)


def _section_display_name(ch) -> str:
    """Mirror the GUI's label logic so chapters and matter read sensibly."""
    if ch.kind == "chapter":
        return ch.chapter_title or f"Chapter {ch.number or ch.position_index}"
    return ch.label or ch.chapter_title or ch.kind


def _kind_counts(chapters) -> dict:
    counts = {"front_matter": 0, "chapter": 0, "back_matter": 0}
    for ch in chapters:
        counts[ch.kind] = counts.get(ch.kind, 0) + 1
    return counts


# Keep in step with scripts/ingest_gutenberg.py's WORDS_PER_CHUNK, which drives
# the URL-path chapter_report so the two paths report comparable chunk counts.
_WORDS_PER_CHUNK = 2000


def _local_chapter_report(chapters) -> list[dict]:
    """Per-chapter report derived from detected sections — the local-source
    analog of ``ingest_gutenberg.build_chapter_report`` (which needs HTML
    heading offsets we don't have off ``source.txt``). Same shape:
    ``{number, heading, words, chunks}``, chapters only."""
    report = []
    for ch in chapters:
        if ch.kind != "chapter":
            continue
        words = len(ch.content.split())
        report.append({
            "number": ch.number,
            "heading": _section_display_name(ch),
            "words": words,
            "chunks": max(1, round(words / _WORDS_PER_CHUNK)),
        })
    return report


def _pattern_hints(
    project_dir: Path,
    *,
    requested: str | None,
    custom_regex: str | None,
    min_chapter_size: int | None,
    front_matter_titles: list[str] | None,
    back_matter_titles: list[str] | None,
    auto_detect_front_matter: bool = True,
    auto_detect_back_matter: bool = True,
    auto_strip_boilerplate: bool = True,
    heading_level=None,
    case_sensitive_custom: bool = False,
) -> dict:
    """Detect the best-fit pattern from ``source.txt`` and re-derive the
    committed split as objects, so any split beat can report ``pattern_used`` /
    ``suggested_pattern`` and run the sanity check on the local path — parity
    with the URL path's HTML-derived hints. Returns
    ``{detected, pattern_used, sections, warnings, outline_report, dropped}``."""
    from src import book_splitter

    source_text = _read_source(project_dir)
    outline, outline_errors = _load_outline(project_dir, requested)
    detected = book_splitter.detect_pattern_from_text(source_text)
    outline_report: dict = {}
    dropped: list[dict] = []
    with _quiet_stdout():
        sections = _detect_sections(
            source_text,
            pattern_type=requested or "auto",
            custom_regex=custom_regex,
            min_chapter_size=min_chapter_size,
            front_matter_titles=front_matter_titles,
            back_matter_titles=back_matter_titles,
            auto_detect_front_matter=auto_detect_front_matter,
            auto_detect_back_matter=auto_detect_back_matter,
            auto_strip_boilerplate=auto_strip_boilerplate,
            collect_dropped=dropped,
            heading_outline=outline,
            heading_level=heading_level,
            case_sensitive_custom=case_sensitive_custom,
            collect_outline_report=outline_report,
            outline_error=outline_errors[0] if outline_errors else None,
        )
    pattern_used = book_splitter.resolve_pattern_type(
        requested, source_text, outline_report=outline_report,
        heading_level=heading_level)
    warnings = book_splitter.split_sanity_warnings(
        sections, source_text, pattern_used=pattern_used, detected=detected,
        outline_report=outline_report or None, heading_level=heading_level,
        outline_errors=outline_errors, dropped=dropped)
    return {
        "detected": detected,
        "pattern_used": pattern_used,
        "sections": sections,
        "warnings": warnings,
        "outline_report": outline_report or None,
        "heading_outline": outline,
        "dropped": dropped,
    }


def split_preview(
    project: str,
    *,
    pattern_type: str = "auto",
    custom_regex: str | None = None,
    min_chapter_size: int | None = None,
    front_matter_titles: list[str] | None = None,
    back_matter_titles: list[str] | None = None,
    auto_detect_front_matter: bool = True,
    auto_detect_back_matter: bool = True,
    auto_strip_boilerplate: bool = True,
    heading_level=None,
    case_sensitive_custom: bool = False,
) -> dict:
    """Dry-run a chapter split and return the detected sections — writes NO files.

    Mirrors the web GUI's ``/split/preview`` so the agent can see how the chosen
    pattern and any declared front/back-matter titles resolve (each section comes
    back tagged ``front_matter`` / ``chapter`` / ``back_matter``) before
    committing the split with :func:`split_apply`. Navigation/boilerplate
    (Contents, Title Page, ...) is stripped and reported under ``dropped``.
    """
    from src import book_splitter

    project_dir = state.resolve_project_dir(project, must_exist=True)
    book_text = _read_source(project_dir)
    outline, outline_errors = _load_outline(project_dir, pattern_type)
    dropped: list[dict] = []
    outline_report: dict = {}
    with _quiet_stdout():
        chapters = _detect_sections(
            book_text,
            pattern_type=pattern_type,
            custom_regex=custom_regex,
            min_chapter_size=min_chapter_size,
            front_matter_titles=front_matter_titles,
            back_matter_titles=back_matter_titles,
            auto_detect_front_matter=auto_detect_front_matter,
            auto_detect_back_matter=auto_detect_back_matter,
            auto_strip_boilerplate=auto_strip_boilerplate,
            collect_dropped=dropped,
            heading_outline=outline,
            heading_level=heading_level,
            case_sensitive_custom=case_sensitive_custom,
            collect_outline_report=outline_report,
            outline_error=outline_errors[0] if outline_errors else None,
        )
    sections = [
        {
            "name": _section_display_name(ch),
            "kind": ch.kind,
            "label": ch.label,
            "number": ch.number,
            "words": len(ch.content.split()),
            "preview": ch.content[:200],
        }
        for ch in chapters
    ]
    detected = book_splitter.detect_pattern_from_text(book_text)
    pattern_used = book_splitter.resolve_pattern_type(
        pattern_type, book_text, outline_report=outline_report,
        heading_level=heading_level)
    return {
        "project_dir": str(project_dir),
        "section_count": len(sections),
        "counts": _kind_counts(chapters),
        "pattern_used": pattern_used,
        "suggested_pattern": detected,
        "heading_outline": _outline_result(outline_report, pattern_used),
        "ledger": _split_ledger(
            _outline_result(outline_report, pattern_used), outline, chapters, dropped),
        "sections": sections,
        "dropped": dropped,
        "warnings": book_splitter.split_sanity_warnings(
            chapters, book_text, pattern_used=pattern_used, detected=detected,
            outline_report=outline_report or None, heading_level=heading_level,
            outline_errors=outline_errors, dropped=dropped),
        "files_written": False,
    }


def split_apply(
    project: str,
    *,
    pattern_type: str = "auto",
    custom_regex: str | None = None,
    min_chapter_size: int | None = None,
    front_matter_titles: list[str] | None = None,
    back_matter_titles: list[str] | None = None,
    auto_detect_front_matter: bool = True,
    auto_detect_back_matter: bool = True,
    auto_strip_boilerplate: bool = True,
    heading_level=None,
    case_sensitive_custom: bool = False,
) -> dict:
    """Commit a chapter split: (re)write ``chapters/`` from ``source.txt``.

    Mirrors the web GUI's ``/split``. ``save_chapters_to_files`` clears stale
    ``chapter_*.txt`` first so a smaller re-split never leaves orphaned files
    behind. Navigation/boilerplate (Contents, Title Page, ...) is stripped and
    reported under ``dropped``.
    """
    from src import book_splitter
    from src.book_splitter import save_chapters_to_files

    project_dir = state.resolve_project_dir(project, must_exist=True)
    book_text = _read_source(project_dir)
    outline, outline_errors = _load_outline(project_dir, pattern_type)
    chapters_dir = project_dir / "chapters"
    dropped: list[dict] = []
    outline_report: dict = {}
    with _quiet_stdout():
        chapters = _detect_sections(
            book_text,
            pattern_type=pattern_type,
            custom_regex=custom_regex,
            min_chapter_size=min_chapter_size,
            front_matter_titles=front_matter_titles,
            back_matter_titles=back_matter_titles,
            auto_detect_front_matter=auto_detect_front_matter,
            auto_detect_back_matter=auto_detect_back_matter,
            auto_strip_boilerplate=auto_strip_boilerplate,
            collect_dropped=dropped,
            heading_outline=outline,
            heading_level=heading_level,
            case_sensitive_custom=case_sensitive_custom,
            collect_outline_report=outline_report,
            outline_error=outline_errors[0] if outline_errors else None,
        )
        save_chapters_to_files(chapters, str(chapters_dir))

    written = sorted(chapters_dir.glob("chapter_*.txt"))
    detected = book_splitter.detect_pattern_from_text(book_text)
    pattern_used = book_splitter.resolve_pattern_type(
        pattern_type, book_text, outline_report=outline_report,
        heading_level=heading_level)
    return {
        "project_dir": str(project_dir),
        "chapter_count": len(chapters),
        "counts": _kind_counts(chapters),
        "pattern_used": pattern_used,
        "suggested_pattern": detected,
        "heading_outline": _outline_result(outline_report, pattern_used),
        "ledger": _split_ledger(
            _outline_result(outline_report, pattern_used), outline, chapters, dropped),
        "chapters": [p.stem for p in written],
        "dropped": dropped,
        "warnings": book_splitter.split_sanity_warnings(
            chapters, book_text, pattern_used=pattern_used, detected=detected,
            outline_report=outline_report or None, heading_level=heading_level,
            outline_errors=outline_errors, dropped=dropped),
        "files_written": True,
        "sections": [
            {
                "name": _section_display_name(ch),
                "kind": ch.kind,
                "label": ch.label,
                "number": ch.number,
                "words": len(ch.content.split()),
            }
            for ch in chapters
        ],
    }


# ── style guide beat ───────────────────────────────────────────────────────

def _options_with_ids(q: dict) -> list[dict]:
    """Render a question's options as ``[{"id": slug, "label": label}, …]``.

    The stable ``id`` lets the agent pass the user's pick straight through to
    ``style_answers.json`` instead of bookkeeping a positional index.
    """
    from src.style_guide_wizard import option_ids

    ids = option_ids(q)
    return [
        {"id": ids[i], "label": o["label"]}
        for i, o in enumerate(q.get("options", []))
    ]


def style_guide_prepare_questions(project: str) -> dict:
    """Gather fixed + feature-detected questions; print them for the agent to ask."""
    project_dir = state.resolve_project_dir(project)
    hdir = state.ensure_harness_dir(project_dir)

    cfg = state.load_config(project_dir)

    if str(state.REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(state.REPO_ROOT))
    from src.style_guide_wizard import get_active_questions, load_source_sample

    source = load_source_sample(project_dir)
    with _quiet_stdout():
        fixed, conditional, manifest = get_active_questions(project_dir)

    present = [name for name, r in manifest.features.items() if r.present]
    for q in conditional:  # attach the detected hint, as the old heredoc did
        feature = q.get("requires", {}).get("feature")
        if feature and feature in manifest.features and manifest.features[feature].evidence:
            q["_detected_hint"] = manifest.features[feature].evidence[0]
    allq = list(fixed) + list(conditional)

    # Pre-answer what the house already knows, in order: the book's own answer, a
    # house rule that `settles` the question, the series then domain siblings'
    # most common answer, and the setup locale (es-mx → mexican_spanish). The
    # agent confirms these rather than re-asking them; every source that
    # disagrees rides along as `divergence`.
    from src.house.precedent import load_precedent
    from src.house.prefill import house_covered, style_prefills

    locale = cfg.get("locale") or ""
    answers_path = hdir / "style_answers.json"
    try:
        explicit = json.loads(_read(answers_path)) if answers_path.exists() else {}
    except (json.JSONDecodeError, OSError):
        explicit = {}
    precedent = load_precedent(project_dir)
    prefills = style_prefills(
        project_dir, allq, locale=locale,
        explicit=explicit if isinstance(explicit, dict) else {}, precedent=precedent,
    )
    covered = house_covered(project_dir)

    (hdir / "style_source.txt").write_text(source, encoding="utf-8")
    (hdir / "style_fixed.json").write_text(json.dumps(fixed), encoding="utf-8")
    (hdir / "style_questions.json").write_text(json.dumps(allq), encoding="utf-8")
    (hdir / "style_prefill.json").write_text(
        json.dumps({"prefills": prefills, "house_covered": covered}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    def _question_entry(q: dict) -> dict:
        entry = {
            "id": q["id"],
            "question": q["question"],
            "options": _options_with_ids(q),
            "hint": q.get("_detected_hint", ""),
        }
        pre = prefills.get(q["id"])
        if pre:
            entry["prefilled"] = pre["prefilled"]
            entry["prefilled_reason"] = pre["prefilled_reason"]
            entry["prefilled_source"] = pre["source"]
            if pre["divergence"]:
                entry["divergence"] = pre["divergence"]
        return entry

    instructions = (
        "STOP: ask the user every question and WAIT for their answers — do not answer "
        "for them or pick defaults. Then Write {question_id: option_id_or_label_or_custom_string} "
        "to answers_path (use each option's `id` or exact `label`; a numeric index still "
        "works; any other string is a custom answer), then run `style-guide prepare-followups`."
    )
    if prefills:
        instructions += (
            f" {len(prefills)} question(s) carry `prefilled` (with `prefilled_reason`: a house "
            "rule, sibling books or the setup locale) — present each as a confirm/override "
            "default, not a blank ask, and keep that id in answers unless the user changes it. "
            "Show any `divergence` beside its question: those are other sources that answered "
            "differently. Answering a house-rule question differently turns that rule off for "
            "this book only (recorded at `prepare-draft`)."
        )

    return {
        "detected_features": present or [],
        "questions": [_question_entry(q) for q in allq],
        "answers_path": str(answers_path),
        "siblings": [s["slug"] for s in precedent.get("siblings") or []],
        "house_covered": covered,
        "instructions": instructions,
    }


def style_guide_prepare_followups(project: str, *, answers: str | None = None) -> dict:
    """Build the follow-up-question prompt (you are the LLM that drafts them)."""
    project_dir = state.resolve_project_dir(project)
    hdir = state.harness_dir(project_dir)
    cfg = state.load_config(project_dir)

    from src.style_guide_wizard import build_question_prompt

    source = _read(hdir / "style_source.txt")
    fixed = json.loads(_read(hdir / "style_fixed.json"))
    answers_path = Path(answers) if answers else hdir / "style_answers.json"
    ans = json.loads(_read(answers_path))

    from src.house.precedent import load_precedent
    from src.house.prefill import style_house_context

    house_context = style_house_context(project_dir, load_precedent(project_dir))
    prompt = build_question_prompt(
        source, cfg["target_language"], cfg["locale"], fixed, ans, house_context=house_context,
    )
    hotspots, hotspots_block = _speech_hotspots(project_dir)
    prompt = _append_block(prompt, hotspots_block)
    prompt_path = hdir / "style_followups_prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    instructions = (
        "Read prompt_path, draft the follow-up questions as a JSON array to draft_path, "
        "then run `style-guide commit-followups`."
    )
    if hotspots:
        instructions += (
            " `hotspots` lists chapters from the WHOLE book (the sample is only its opening) "
            "with period ethnic/racial framing or heavy eye dialect: draft a follow-up for "
            "each speaker group they show, unless a house rule or series guide section "
            "already settles it."
        )
    return {
        "prompt_path": str(prompt_path),
        "draft_path": str(hdir / "style_followups.json"),
        "hotspots": hotspots,
        "sections": _prompt_sections(prompt, {
            "sample": source, "house_context": house_context, "hotspots": hotspots_block,
        }),
        "instructions": instructions + _SECTIONS_HINT,
    }


def _speech_hotspots(project_dir: Path) -> tuple[list[dict], str]:
    """``(rows, prompt block)`` for the chapters whose speech or framing needs a rule."""
    from src.harness.speech_hotspots import format_hotspots, speech_hotspots

    rows = speech_hotspots(project_dir)
    return rows, format_hotspots(rows)


def _append_block(prompt: str, block: str) -> str:
    return prompt.rstrip("\n") + "\n\n" + block + "\n" if block else prompt


def style_guide_commit_followups(project: str, *, draft: str | None = None) -> dict:
    """Parse + merge agent-drafted follow-up questions into the question set."""
    project_dir = state.resolve_project_dir(project)
    hdir = state.harness_dir(project_dir)

    from src.style_guide_wizard import parse_llm_questions

    draft_path = Path(draft) if draft else hdir / "style_followups.json"
    extra = parse_llm_questions(_read(draft_path))  # raises ValueError -> re-draft
    allq = json.loads(_read(hdir / "style_questions.json")) + extra
    (hdir / "style_questions.json").write_text(json.dumps(allq), encoding="utf-8")
    return {
        "new_questions": [
            {
                "id": q["id"],
                "question": q["question"],
                "options": _options_with_ids(q),
            }
            for q in extra
        ],
        "answers_path": str(hdir / "style_answers.json"),
        "instructions": (
            "STOP: ask the user these follow-ups and WAIT for their answers — do not answer "
            "for them or pick defaults. Then rewrite answers_path with the FULL answer set "
            "(prior answers + these; use each option's `id` or exact `label`, or a custom string), "
            "then run `style-guide prepare-draft`."
        ),
    }


def style_guide_prepare_draft(project: str, *, answers: str | None = None) -> dict:
    """Build the style-guide prompt (you are the LLM that drafts the prose)."""
    project_dir = state.resolve_project_dir(project)
    hdir = state.harness_dir(project_dir)
    cfg = state.load_config(project_dir)

    from src.style_guide_wizard import (
        build_style_guide_prompt,
        dialect_id_from_locale,
        resolve_answer,
    )

    allq = json.loads(_read(hdir / "style_questions.json"))
    answers_path = Path(answers) if answers else hdir / "style_answers.json"
    ans = json.loads(_read(answers_path))
    source = _read(hdir / "style_source.txt")

    # Defense-in-depth: a pre-answered question the agent treated as confirmed by
    # default and left out of the answers takes its pre-filled answer, so no
    # section the house settles is ever blank.
    from src.house.precedent import load_precedent
    from src.house.prefill import (
        STYLE_OVERRIDE_REASON, overrides_from_answers, overrides_to_lift, style_house_context,
    )
    from src.judges.context import set_book_override

    prefills: dict = {}
    prefill_path = hdir / "style_prefill.json"
    if prefill_path.exists():
        try:
            prefills = json.loads(_read(prefill_path)).get("prefills") or {}
        except (json.JSONDecodeError, OSError, AttributeError):
            prefills = {}
    for qid, pre in prefills.items():
        if qid not in ans and any(q.get("id") == qid for q in allq):
            ans[qid] = pre["prefilled"]

    # A house-settled question answered differently turns that rule off for
    # this book: it leaves the translator prefix and the judge context, and the
    # book's own answer goes into its guide as usual. Answered the house's way
    # again on a re-run, the rule comes back on.
    house_restored = overrides_to_lift(project_dir, ans, allq)
    for o in house_restored:
        set_book_override(project_dir, o["rule_id"], off=False)
    house_overrides = overrides_from_answers(prefills, ans, allq)
    for o in house_overrides:
        set_book_override(
            project_dir, o["rule_id"],
            reason=f"{STYLE_OVERRIDE_REASON}{o['question']}: {o['answer']}",
        )

    # Older runs without style_prefill.json: fill dialect from the locale.
    if "dialect" not in ans:
        dialect_q = next((q for q in allq if q.get("id") == "dialect"), None)
        mapped = dialect_id_from_locale(cfg.get("locale") or "", dialect_q) if dialect_q else None
        if mapped:
            ans["dialect"] = mapped

    # Fold in the approved address map's condensed summary, when the address-map
    # beat ran first. That summary was written against the whole-book dialogue
    # sample and already approved, so the style guide reproduces it rather than
    # re-deriving forms of address from the one questionnaire answer.
    address_summary = ""
    address_map_path = project_dir / "address_map.json"
    if address_map_path.exists():
        from src.utils.file_io import load_address_map
        try:
            address_summary = (load_address_map(address_map_path).style_guide_summary or "").strip()
        except (OSError, ValueError) as exc:
            _log.warning("Could not read style_guide_summary from %s: %s", address_map_path, exc)

    house_context = style_house_context(project_dir, load_precedent(project_dir))
    prompt = build_style_guide_prompt(
        allq, ans, source, cfg["target_language"], cfg["locale"],
        address_summary=address_summary, house_context=house_context,
    )
    # The guide must carry a rule for each, or the trim to the word target drops it.
    _hotspots, hotspots_block = _speech_hotspots(project_dir)
    prompt = _append_block(prompt, hotspots_block)
    prompt_path = hdir / "style_guide_prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")

    # Echo how each answer resolved so the agent can confirm a mistyped id wasn't
    # silently demoted to a custom answer before the draft is generated.
    resolved = []
    for q in allq:
        if q["id"] in ans:
            label, _effect, matched = resolve_answer(q, ans[q["id"]])
            resolved.append({
                "id": q["id"],
                "question": q["question"],
                "answer": label,
                "source": "option" if matched else "custom",
            })
    unanswered = [q["id"] for q in allq if q["id"] not in ans]
    return {
        "prompt_path": str(prompt_path),
        "draft_path": str(hdir / "style_guide_draft.txt"),
        "light_draft_path": str(hdir / "style_guide_light_draft.txt"),
        "carryforward_path": str(hdir / "glossary_carryforward.json"),
        "resolved_answers": resolved,
        "unanswered": unanswered,
        "address_summary_loaded": bool(address_summary),
        "house_overrides": house_overrides,
        "house_restored": house_restored,
        "sections": _prompt_sections(prompt, {
            "sample": source, "house_context": house_context, "address_summary": address_summary,
            "hotspots": hotspots_block,
        }),
        "instructions": (
            "Check resolved_answers (each should read 'option' unless you meant a custom "
            "answer; 'custom' on a question you tried to answer by id means a typo). Then read "
            "prompt_path, draft the style-guide prose to draft_path, refine it with the user, "
            "then run `style-guide commit`. Put NO term→translation pairs in the guide: write "
            "any term that needs a fixed translation to carryforward_path as a JSON array of "
            "{term, why, type_guess} and the glossary beat will pick it up. "
            "Once the user has signed off, and immediately BEFORE running commit, also write "
            "light_draft_path: at most two sentences — one naming the dialect, one the "
            "high-level tone — which replace the full guide in the reader's single-sentence "
            "retranslate prompt, so they must stand alone and name no characters, chapters, or "
            "terms. Commit derives one from the guide if you skip it." + _SECTIONS_HINT
        ),
    }


def style_guide_commit(project: str, *, draft: str | None = None,
                       light_draft: str | None = None,
                       reason: str | None = None) -> dict:
    """Parse, save, and validate the agent-drafted style guide -> style.json.

    Also settles ``light_content`` — the <=2-sentence guide the reader's
    single-sentence retranslate uses instead of the full one. The agent's draft
    wins; otherwise it is derived from the guide just committed. Either way the
    value is passed explicitly, so a re-commit after an edit refreshes it rather
    than inheriting the stale one ``save_style_guide_json`` would preserve.
    """
    project_dir = state.resolve_project_dir(project)
    hdir = state.harness_dir(project_dir)

    from src.style_guide_wizard import (
        clamp_light_style_guide,
        derive_light_style_guide,
        parse_style_guide_response,
        save_style_guide_json,
    )
    from src.harness_guard import validate_style_guide_file

    draft_path = Path(draft) if draft else hdir / "style_guide_draft.txt"
    content = parse_style_guide_response(_read(draft_path))
    out = project_dir / "style.json"

    if light_draft:
        # Explicit path is required, same contract as --draft.
        light = parse_style_guide_response(_read(Path(light_draft))).strip()
    else:
        light = parse_style_guide_response(
            _read_draft_text(hdir / "style_guide_light_draft.txt") or ""
        ).strip()
    light = clamp_light_style_guide(light) if light else ""
    light_source = "draft" if light else "derived"
    if not light:
        light = derive_light_style_guide(content)

    save_style_guide_json(content, out, light_content=light,
                          writer="harness:style-guide commit", reason=reason)
    validate_style_guide_file(out)  # raises HarnessValidationError -> re-draft
    from src.harness.speech_hotspots import framing_rule_warning
    from src.house.check import write_report

    framing = framing_rule_warning(project_dir, content)
    return {
        "style_path": str(out),
        "chars": len(content),
        "light_content": light,
        "light_source": light_source,
        "house_check": write_report(project_dir),
        "warnings": [framing] if framing else [],
    }


# ── glossary beat ──────────────────────────────────────────────────────────

def _glossary_carryforward(hdir: Path, existing_terms: set[str]) -> tuple[list[dict], str]:
    """Read terms the style-guide beat handed forward to the glossary.

    A style guide states rules, not term→translation pairs — so when style-guide
    drafting surfaces a term that needs a fixed translation, it writes it to
    ``.harness/glossary_carryforward.json`` as ``[{term, why, type_guess}]``
    instead of defining it in the guide. Those terms are re-injected here as
    candidates (extraction ranks by frequency and can bury a rare-but-critical
    term) and their rationale becomes the prompt's guidance block.

    Returns ``(candidates, guidance)``; both empty when the file is absent or
    unreadable — a malformed hand-off must not take down the glossary beat.
    """
    path = hdir / "glossary_carryforward.json"
    if not path.exists():
        return [], ""
    try:
        entries = json.loads(_read(path))
    except (json.JSONDecodeError, OSError) as exc:
        _log.warning("Ignoring unreadable glossary carry-forward at %s: %s", path, exc)
        return [], ""
    if not isinstance(entries, list):
        _log.warning("Glossary carry-forward at %s is not a JSON array; ignoring.", path)
        return [], ""

    candidates: list[dict] = []
    notes: list[str] = []
    seen = {t.casefold() for t in existing_terms}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        term = str(entry.get("term") or "").strip()
        if not term:
            continue
        why = str(entry.get("why") or "").strip()
        if why:
            notes.append(f"- {term}: {why}")
        if term.casefold() in seen:
            continue  # extraction already found it; the note still applies
        seen.add(term.casefold())
        type_guess = str(entry.get("type_guess") or "other").strip().lower()
        candidates.append({
            "term": term,
            "type_guess": type_guess if type_guess in _GLOSSARY_TYPES else "other",
            "frequency": 0,
            "score": 0.0,
            "context_sentence": why,
            "detection_reasons": ["style_guide_carryforward"],
        })

    guidance = ""
    if notes:
        guidance = (
            "These terms were surfaced while drafting the style guide, which states rules "
            "rather than term pairs. Define each one here:\n" + "\n".join(notes)
        )
    return candidates, guidance


def glossary_prepare(project: str, *, max_candidates: int = 500) -> dict:
    """Extract candidates + build the proposal prompt (feeding in the style guide)."""
    project_dir = state.resolve_project_dir(project)
    hdir = state.harness_dir(project_dir)
    cfg = state.load_config(project_dir)

    if str(state.REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(state.REPO_ROOT))
    from scripts.extract_glossary_candidates import extract_candidates
    from src.glossary_bootstrap import build_glossary_prompt
    from src.style_guide_wizard import load_source_sample
    from src.utils.source_text import load_clean_source_text

    # Extract from the cleanest available text (chunks/ -> chapters/), so front
    # matter (TOC, copyright, chapter-title fragments) isn't fed to the
    # extractor. Mirrors the GUI route; falls back to raw source.txt only if
    # neither exists. See FRICTION_LOG_5 #27 (151-vs-200 candidate gap).
    source, _, source_kind = load_clean_source_text(project_dir)
    from src.modernize import mode as modernize_mode
    if modernize_mode.is_modernize(cfg):
        return _modernize_glossary_prepare(
            project_dir, hdir, cfg, source, source_kind, max_candidates=max_candidates
        )
    with _quiet_stdout():
        report = extract_candidates(source, max_candidates=max_candidates, verbose=False)
    candidates = [c.model_dump() for c in report.candidates]
    sample = load_source_sample(project_dir)
    style_path = project_dir / "style.json"
    style_guide = _read(style_path) if style_path.exists() else ""

    # Terms the style-guide beat surfaced but (correctly) refused to define there:
    # a style guide states rules, not term→translation pairs. Inject them as
    # candidates so extraction cannot bury them, and pass their rationale through
    # the prompt's guidance slot.
    carryforward, guidance = _glossary_carryforward(hdir, {c["term"] for c in candidates})
    candidates.extend(carryforward)

    # The house lexicon and the group siblings' glossaries, for terms that occur
    # in this source: pre-filled renderings the agent proposes as they are
    # unless the book argues otherwise, with any disagreement listed.
    from src.house.precedent import load_precedent
    from src.house.prefill import format_glossary_prefill, glossary_prefills

    prefilled, house_candidates, divergence = glossary_prefills(
        project_dir, source, load_precedent(project_dir)
    )
    seen = {c["term"].casefold() for c in candidates}
    house_added = 0
    for term, type_guess, reason in [
        *((p["english"], p["type"], "house_prefill") for p in prefilled),
        *((e["english"], e["type_guess"], "house_lexicon") for e in house_candidates),
    ]:
        if term.casefold() in seen:
            continue
        seen.add(term.casefold())
        house_added += 1
        candidates.append({
            "term": term,
            "type_guess": type_guess if type_guess in _GLOSSARY_TYPES else "other",
            "frequency": 0,
            "score": 0.0,
            "context_sentence": "",
            "detection_reasons": [reason],
        })
    prefill_block = format_glossary_prefill(prefilled, divergence)
    if prefill_block:
        guidance = f"{prefill_block}\n\n{guidance}" if guidance else prefill_block
    (hdir / "glossary_prefill.json").write_text(
        json.dumps({"prefilled": prefilled, "divergence": divergence}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    prompt = build_glossary_prompt(
        candidates, sample, style_guide, cfg["target_language"], glossary_guidance=guidance
    )
    prompt_path = hdir / "glossary_prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    return {
        "prompt_path": str(prompt_path),
        "candidate_count": len(candidates),
        "carryforward_count": len(carryforward),
        "house_candidates_added": house_added,
        "prefilled": [
            {k: p[k] for k in ("english", "translation", "origin", "evidence")} for p in prefilled
        ],
        "divergence": divergence,
        "source_kind": source_kind,  # "chunks"/"chapters" => front matter excluded; "source" => not
        "style_guide_loaded": bool(style_guide),
        "draft_path": str(hdir / "glossary_draft.json"),
        "sections": _prompt_sections(prompt, {
            "sample": sample, "style_guide": style_guide, "prefilled": prefill_block,
        }),
        "instructions": (
            "Read prompt_path, draft proposals as a JSON array of "
            "{english, translation, type, context, alternatives} (plus note / aliases where "
            "needed) to draft_path (tracking any uncertain renderings to surface at the approval "
            "gate), then run `glossary commit`. "
            "Note the alternatives conventions in the prompt: places and bare personal names "
            "take none; a title + name leads with the narration form including the article. "
            "`note` reaches the translator, `context` does not."
            + _SECTIONS_HINT
        ),
    }


def _modernize_glossary_prepare(project_dir: Path, hdir: Path, cfg: dict, source: str,
                                source_kind: str, *, max_candidates: int) -> dict:
    """``glossary prepare`` for a modernize book (:mod:`src.modernize.glossary`).

    The candidates are what the dictionary checker flags in the spelling-fixed
    source. The house lexicon and sibling glossaries are keyed by English
    forms, so nothing is pre-filled.
    """
    from src.glossary_bootstrap import build_glossary_prompt
    from src.modernize import glossary as mglossary
    from src.modernize import mode as modernize_mode

    text = modernize_mode.prompt_source(cfg, source)
    candidates = mglossary.candidates(text, max_candidates=max_candidates)
    carryforward, guidance = _glossary_carryforward(hdir, {c["term"] for c in candidates})
    candidates.extend(carryforward)
    mglossary.save_candidates(hdir, candidates)
    (hdir / "glossary_prefill.json").write_text(
        json.dumps({"prefilled": [], "divergence": []}), encoding="utf-8"
    )
    style_path = project_dir / "style.json"
    style_guide = _read(style_path) if style_path.exists() else ""
    prompt = build_glossary_prompt(
        candidates, "", style_guide, cfg["target_language"], glossary_guidance=guidance,
        context_mode="modernize", book_title=cfg.get("title") or project_dir.name,
    )
    prompt_path = hdir / "glossary_prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")
    draft_path = hdir / "glossary_draft.json"
    defects_path = hdir / mglossary.DEFECTS_DRAFT
    # A defect list left by an earlier prepare would be reported at commit as
    # if the agent had just drafted it.
    defects_path.unlink(missing_ok=True)
    return {
        "prompt_path": str(prompt_path),
        "candidate_count": len(candidates),
        "carryforward_count": len(carryforward),
        "house_candidates_added": 0,
        "prefilled": [],
        "divergence": [],
        "source_kind": source_kind,
        "style_guide_loaded": bool(style_guide),
        "draft_path": str(draft_path),
        "defects_draft_path": str(defects_path),
        "accent_pairs": sorted({c["term"] for c in candidates if c.get("accent_pair")}),
        "sections": _prompt_sections(prompt, {"style_guide": style_guide}),
        "instructions": (
            "Modernize book: the candidates are the words the dictionary checker flags in "
            "the spelling-fixed source. Read prompt_path and sort every candidate. Write the "
            "entries as a JSON array of {english, translation, type, context} (note / aliases "
            "only where needed, alternatives empty) to draft_path, and the defects as a JSON "
            "array of {form, fix, kind, why} to defects_draft_path. At the gate, show the "
            "defects next to the entries: the ocr/accent ones are fixed in the source (OCR "
            "fixes or the spelling pass), never by an entry. Then run `glossary commit`."
            + _SECTIONS_HINT
        ),
    }


def glossary_commit(project: str, *, draft: str | None = None,
                    reason: str | None = None) -> dict:
    """Guard, build, save, and validate the agent-drafted glossary -> glossary.json."""
    project_dir = state.resolve_project_dir(project)
    hdir = state.harness_dir(project_dir)

    from src.harness_guard import (
        diacritic_warning,
        glossary_convention_warnings,
        guard_glossary_proposals,
        validate_glossary_file,
    )
    from src.glossary_bootstrap import glossary_terms_from_proposals, proposals_to_glossary
    from src.utils.file_io import save_glossary

    cfg = state.load_config(project_dir)
    draft_path = Path(draft) if draft else hdir / "glossary_draft.json"
    proposals = json.loads(_read(draft_path))
    guard_glossary_proposals(proposals)  # raises HarnessValidationError -> re-draft
    # Soft, non-blocking smell-check for an accent-stripped draft (see #21): the structural
    # guard above passes pure ASCII, so surface the warning for the agent + approval gate.
    warn = diacritic_warning(proposals, cfg.get("language_code"))
    warnings: list[str] = [warn] if warn else []
    # Convention flags (REVIEW:) — human judgement calls, not draft bugs.
    warnings.extend(glossary_convention_warnings(proposals))
    glossary = proposals_to_glossary(glossary_terms_from_proposals(proposals))
    out = project_dir / "glossary.json"
    save_glossary(glossary, out, writer="harness:glossary commit", reason=reason)
    validate_glossary_file(out)  # belt-and-suspenders

    # An entry whose key the source never uses never reaches the translator,
    # while the judges still hold the translation to it.
    warnings.extend(_unmatched_key_warnings(project_dir, glossary))

    # The address map is drafted before the glossary and carries English cast
    # names; now that the target-language forms are approved, flag the drift.
    warnings.extend(_stale_cast_warnings(project_dir, glossary=glossary))

    # Where the approved glossary departs from what the house pre-filled.
    from src.house.check import write_report
    from src.house.prefill import glossary_departures

    prefilled: list = []
    prefill_path = hdir / "glossary_prefill.json"
    if prefill_path.exists():
        try:
            prefilled = json.loads(_read(prefill_path)).get("prefilled") or []
        except (json.JSONDecodeError, OSError, AttributeError):
            prefilled = []
    departures = glossary_departures(
        prefilled, [{"english": t.english, "translation": t.spanish} for t in glossary.terms]
    )

    # A modernize book's draft comes with a defect list, and its entries can
    # hide the source's accent slips (src/modernize/glossary.py).
    from src.modernize import mode as modernize_mode
    defects: list[dict] = []
    if modernize_mode.is_modernize(cfg):
        from src.modernize import glossary as mglossary
        defects, problems = mglossary.load_defects(hdir)
        warnings.extend(problems)
        warnings.extend(mglossary.accent_slip_warnings(
            glossary.terms, mglossary.load_candidates(hdir)))

    return {
        "glossary_path": str(out),
        "term_count": len(glossary.terms),
        "house_departures": departures,
        "house_check": write_report(project_dir),
        "warnings": warnings,
        "defects": defects,
        "rescored": _rescore_dictionary(project_dir, glossary),
        "terms": [
            {"english": t.english, "translation": t.spanish, "type": t.type, "context": t.context,
             "note": t.note, "aliases": t.aliases}
            for t in glossary.terms
        ],
    }


def _rescore_dictionary(project_dir: Path, glossary) -> dict:
    """Re-run the dictionary checker on every committed chunk against ``glossary``.

    Its findings were scored against the glossary the chunk was committed
    with; a glossary committed later (a mid-book entry, or a modernize book
    that ran without one) leaves them stale. Machine-triage verdicts live in
    their own file and survive. Never raises: the glossary is already saved.
    """
    chunks_dir = project_dir / "chunks"
    if not chunks_dir.is_dir():
        return {"chunks": 0}
    from src.utils.file_io import load_chunk
    try:
        from web_ui.evaluations import evaluate_and_persist_chunk
    except Exception as exc:  # pragma: no cover - import trouble only
        return {"chunks": 0, "error": str(exc)}
    done, failed = 0, []
    for cp in sorted(chunks_dir.glob("*.json")):
        try:
            chunk = load_chunk(cp)
        except Exception:
            continue  # not a chunk file
        if not chunk.translated_text:
            continue
        try:
            evaluate_and_persist_chunk(project_dir, chunk, glossary=glossary,
                                       enabled_evals=("dictionary",))
            done += 1
        except Exception as exc:
            failed.append(f"{chunk.id}: {exc}")
    out: dict = {"chunks": done}
    if failed:
        out["failed"] = failed
    return out


def _unmatched_key_warnings(project_dir: Path, glossary) -> list[str]:
    """One ``REVIEW:`` line naming the keys no chunk of the source would ship."""
    from src.house import read_source
    from src.modernize import mode as modernize_mode
    from src.utils.file_io import unmatched_glossary_terms

    source = read_source(project_dir)
    if not source:
        return []
    # A modernize prompt carries the spelling-fixed source, so the keys are
    # matched against that («Ilíada», where the old text has «Iliada»).
    source = modernize_mode.prompt_source(state.load_config(project_dir), source)
    unmatched = unmatched_glossary_terms(glossary, source)
    if not unmatched:
        return []
    return [
        "REVIEW: these glossary keys occur nowhere in the source, so they never reach the "
        "translator (the judges still enforce them): "
        + ", ".join(repr(k) for k in unmatched)
        + ". Add the form the source uses to `aliases`, or rename the key."
    ]


# ── address-map beat (forms-of-address expectations for the address judge) ──

# Per-chapter source cap fed to the drafting prompt, to bound cost/size while
# still giving the LLM enough dialogue to read the relationships.
_ADDRESS_SAMPLE_CHAR_CAP = 6000


def _format_characters_block(project_dir: Path) -> tuple[str, int]:
    """Render the glossary's character terms for the address-map prompt."""
    from src.utils.file_io import load_glossary

    # The address map is the FIRST beat, so a glossary usually does not exist yet.
    # Be explicit that the cast must then be named with the English source names
    # verbatim: a guessed target-language form the glossary later contradicts is
    # worse than an honest English one, and `address_map_name_warnings` can only
    # detect the drift if the names are predictable.
    no_cast = (
        "(no approved cast list yet — infer the cast from the sample chapters and use the "
        "ENGLISH source names EXACTLY as they appear there. Do NOT guess target-language "
        "forms; the glossary has not fixed them yet.)"
    )
    glossary_path = project_dir / "glossary.json"
    if not glossary_path.exists():
        return no_cast, 0
    glossary = load_glossary(glossary_path)
    chars = [t for t in glossary.terms if getattr(t.type, "value", t.type) == "character"]
    if not chars:
        return no_cast, 0
    lines = []
    for t in chars:
        note = f" — {t.context}" if t.context else ""
        lines.append(f"- {t.spanish} (English: {t.english}){note}")
    return "\n".join(lines), len(chars)


def _stale_cast_warnings(project_dir: Path, address_map=None, glossary=None) -> list[str]:
    """Cross-check the map's cast against the approved glossary, either direction.

    The map is drafted before the glossary, so whichever of the two is committed
    *second* is the one that can first see the drift. Both commit paths call this
    with the artifact they just built; the other side is loaded from disk, and a
    missing or unreadable one means there is nothing to compare (advisory only —
    never blocks a commit).
    """
    from src.harness_guard import address_map_name_warnings
    from src.utils.file_io import load_address_map, load_glossary

    try:
        if glossary is None:
            path = project_dir / "glossary.json"
            if not path.exists():
                return []
            glossary = load_glossary(path)
        if address_map is None:
            path = project_dir / "address_map.json"
            if not path.exists():
                return []
            address_map = load_address_map(path)
    except (OSError, ValueError) as exc:
        _log.warning("Could not cross-check the address-map cast in %s: %s", project_dir, exc)
        return []
    return address_map_name_warnings(glossary, address_map)


def _format_sample_chapters_block(project_dir: Path, scores: list) -> str:
    """Render the sampled chapters (source text, capped) for the prompt."""
    from src.utils.source_text import load_chapter_source_text

    blocks = []
    for s in scores:
        text, _mtime, _kind = load_chapter_source_text(project_dir, s.chapter_id)
        text = text.strip()
        if len(text) > _ADDRESS_SAMPLE_CHAR_CAP:
            text = text[:_ADDRESS_SAMPLE_CHAR_CAP] + "\n[... chapter truncated for sampling ...]"
        blocks.append(f"=== {s.chapter_id} (dialogue density {s.density:.1f}/1k words) ===\n{text}")
    return "\n\n".join(blocks)


def _forms_of_address_answer(project_dir: Path) -> str:
    """Resolve the user's answered ``forms_of_address`` preference, if any.

    The address-map beat runs before the style guide, and asks the single
    ``forms_of_address`` question up front so the map is drafted against the
    register the user actually wants. That answer lands in the normal style-guide
    answers file, so read it from there rather than inventing a second store.
    """
    hdir = state.harness_dir(project_dir)
    questions_path = hdir / "style_questions.json"
    answers_path = hdir / "style_answers.json"
    if not (questions_path.exists() and answers_path.exists()):
        return ""
    try:
        allq = json.loads(_read(questions_path))
        ans = json.loads(_read(answers_path))
    except (json.JSONDecodeError, OSError):
        return ""
    if not isinstance(ans, dict) or "forms_of_address" not in ans:
        return ""

    from src.style_guide_wizard import resolve_answer

    question = next((q for q in allq if q.get("id") == "forms_of_address"), None)
    if question is None:
        return ""
    label, effect, _matched = resolve_answer(question, ans["forms_of_address"])
    return (effect or label or "").strip()


def address_map_precheck(project: str) -> dict:
    """Report whether this book has enough dialogue to warrant an address map.

    A forms-of-address map describes how characters address *each other*; a book
    with no interpersonal dialogue has nothing for it to say and nothing for the
    later ``address`` judge to check. Records ``address_map_decision="no_dialogue"``
    when the gate fails, so the router stops offering the beat on every resume.
    Read-only otherwise — offering and declining stay the skill's job.

    **Only writes into an unset decision.** A book already ``built`` keeps that:
    the map exists and the judge reads it, so overwriting it would hide a
    finished artifact from the router. A book already ``skipped`` keeps that too
    — the user declined the beat in as many words, and precheck is re-runnable at
    any time, so rewriting their answer as a machine inference would quietly
    falsify the one record of it.
    """
    project_dir = state.resolve_project_dir(project)
    state.ensure_harness_dir(project_dir)

    from src.harness.address_sample import dialogue_precheck

    result = dialogue_precheck(project_dir)
    if not result["chapters_scored"]:
        raise FileNotFoundError(
            "No chapter source text found to score for dialogue. Run `setup` + `split` first."
        )

    decided = state.load_config(project_dir).get("address_map_decision")
    # An explicit prior decision wins over the score — including when dialogue is
    # present. Re-running precheck must not re-offer a beat the user already built
    # or declined (the no-dialogue branch already protected those; the dialogue-
    # present path used to say "Offer" anyway).
    if decided in ("built", "skipped"):
        kept = (
            "this book already has a committed address map — the map is what the address judge "
            "reads; leave it in place."
            if decided == "built" else
            "the address map was already declined for this book — that is the user's answer, not "
            "something to re-derive from the score."
        )
        score_note = (
            f"{result['qualifying_chapters']} of {result['chapters_scored']} chapters carry "
            "real back-and-forth dialogue, but "
            if result["dialogue_present"] else
            f"no chapter clears {result['min_turns']} quoted turns, but "
        )
        result["recommendation"] = (
            f"{score_note}{kept} The decision stays '{decided}' and nothing was recorded. "
            "Do not offer the beat."
        )
    elif result["dialogue_present"]:
        result["recommendation"] = (
            f"Offer the address map: {result['qualifying_chapters']} of "
            f"{result['chapters_scored']} chapters carry real back-and-forth dialogue."
        )
    else:
        cfg = state.load_config(project_dir)
        cfg["address_map_decision"] = "no_dialogue"
        state.save_config(project_dir, cfg)
        result["recommendation"] = (
            f"SKIP the address map — no chapter clears {result['min_turns']} quoted turns, so "
            "this book has no interpersonal dialogue for a usted/tú map to describe. Recorded "
            "as 'no_dialogue'; do not offer the beat. Continue to references/style-guide.md, "
            "where forms_of_address is just one of the standard questions."
        )
    result["address_map_decision"] = state.load_config(project_dir).get("address_map_decision")
    return result


def address_map_skip(project: str) -> dict:
    """Record that the user declined the address map. Never blocks translation.

    Refuses to overwrite a ``built`` decision. "Skip" is offered on every resume
    where the beat is unfinished, so a misread answer is one keystroke from
    discarding the record of a map the user approved — while the artifact itself
    stays on disk, leaving the config and the project disagreeing.
    """
    project_dir = state.resolve_project_dir(project)
    state.ensure_harness_dir(project_dir)
    cfg = state.load_config(project_dir)
    if cfg.get("address_map_decision") == "built":
        from src.harness_guard import HarnessValidationError

        raise HarnessValidationError(
            "This book already has a committed address map (address_map_decision='built'), so "
            "there is nothing to skip — the map is built and the address judge reads it. If you "
            f"really mean to discard it, delete {project_dir / 'address_map.json'} and clear "
            "`address_map_decision` from `.harness/config.json` (skip only refuses while the "
            "decision is still 'built'), then re-run `address-map skip`."
        )
    cfg["address_map_decision"] = "skipped"
    state.save_config(project_dir, cfg)
    return {
        "address_map_decision": "skipped",
        "instructions": (
            "Address map declined. Continue to references/style-guide.md and ask "
            "forms_of_address as one of the standard questions. The map can be built "
            "later, here or from judge-review's setup precheck."
        ),
    }


def _format_precedent_pair(pair: dict) -> str:
    """One sibling pair as one prompt line, keeping every rule and note.

    ``- Frank Hardy → Fenton Hardy: tú | Fenton Hardy → Frank Hardy: tú — son ↔ father [the-house-on-the-cliff]``
    """
    a, b = pair.get("a") or "?", pair.get("b") or "?"
    sides = []
    for key, (speaker, addressee) in (("a_to_b", (a, b)), ("b_to_a", (b, a))):
        rules = []
        for r in (pair.get("directions") or {}).get(key) or []:
            text = str(r.get("form") or "?")
            extras = [f"{k}: {r[k]}" for k in ("when", "since", "until", "after_event")
                      if r.get(k) and not (k == "when" and r[k] == "default")]
            if r.get("notes"):
                extras.append(f"note: {r['notes']}")
            rules.append(f"{text} ({'; '.join(extras)})" if extras else text)
        if rules:
            sides.append(f"{speaker} → {addressee}: {' / '.join(rules)}")
    line = "- " + " | ".join(sides)
    if pair.get("relationship"):
        line += f" — {pair['relationship']}"
    return line + (f" [{pair['from']}]" if pair.get("from") else "")


def _address_house_blocks(project_dir: Path) -> tuple[str, str, int, list[dict]]:
    """``(house rules block, series block, pairs pre-filled, sibling divergence)``.

    The house block carries every house rule that settles
    ``address:global_rules`` (adult usted, for one), which the drafted map must
    state. The series block carries the series siblings' pairs for characters
    who also appear in this book, tagged with the sibling they came from, plus
    each sibling's global rules. Domain siblings contribute nothing here: they
    do not share a cast.
    """
    from src.house.precedent import load_precedent, series_pairs
    from src.judges.context import settled_by_house

    house = settled_by_house(project_dir, "address")
    house_lines = []
    if "global_rules" in house:
        entry = house["global_rules"]
        house_lines.append(f"- {entry['answer']} (house rule `{entry['rule_id']}`)")
        house_lines += [f"- {c['answer']} (house rule `{c['rule_id']}`)" for c in entry["conflicts"]]

    precedent = load_precedent(project_dir)
    pairs, divergence = series_pairs(precedent)
    blocks = []
    if pairs:
        blocks.append(
            "Pairs from earlier books, for characters who also appear in this one "
            "(speaker → addressee: form; a rule with no `when` is the default):\n"
            + "\n".join(_format_precedent_pair(p) for p in pairs)
        )
    for rules in precedent.get("address", {}).get("global_rules") or []:
        blocks.append(f"global_rules in {rules['from']}:\n{rules['text']}")
    if divergence:
        blocks.append(
            "Where the earlier books disagree:\n"
            + "\n".join(
                f"- {d['direction']}: {d['other_form']} in {d['other']}, {d['form']} in {d['pair_from']}"
                for d in divergence
            )
        )
    return "\n".join(house_lines), "\n\n".join(blocks), len(pairs), divergence


def address_map_prepare(project: str, *, max_chapters: int = 6) -> dict:
    """Build the address-map drafting prompt (you are the LLM that drafts the map).

    Samples the book's highest interpersonal-dialogue chapters (a spread across
    beginning/middle/end). Glossary cast and style guide are optional — at Step
    0B both are usually absent, so the prompt defaults to English names from the
    sample; later rebuilds can include them when present.
    """
    project_dir = state.resolve_project_dir(project)
    hdir = state.ensure_harness_dir(project_dir)
    cfg = state.load_config(project_dir)

    from src.harness.address_sample import select_address_sample_chapters

    scores = select_address_sample_chapters(project_dir, max_chapters=max_chapters)
    if not scores:
        raise FileNotFoundError(
            "No chapter source text found to sample for the address map. "
            "Run `setup` + `split` first."
        )

    characters, char_count = _format_characters_block(project_dir)
    style_path = project_dir / "style.json"
    style_guide = ""
    if style_path.exists():
        from src.utils.file_io import load_style_guide
        style_guide = load_style_guide(style_path).content
    sample_block = _format_sample_chapters_block(project_dir, scores)
    forms_of_address = _forms_of_address_answer(project_dir)
    house_address, series_block, series_pairs, divergence = _address_house_blocks(project_dir)

    template = _read(state.REPO_ROOT / "prompts" / "address_map_generate.txt")
    prompt = (
        template
        .replace("{{target_language}}", cfg["target_language"])
        .replace("{{locale}}", cfg["locale"])
        .replace("{{characters}}", characters)
        .replace("{{style_guide}}", style_guide or "(no style guide yet)")
        .replace("{{forms_of_address}}", forms_of_address
                 or "(not answered — infer the register from the sample chapters)")
        .replace("{{house_address}}", house_address or "(none)")
        .replace("{{series_precedent}}", series_block or "(no earlier book in a series shares this book's characters)")
        .replace("{{sample_chapters}}", sample_block)
    )
    prompt_path = hdir / "address_map_prompt.txt"
    prompt_path.write_text(prompt, encoding="utf-8")

    return {
        "prompt_path": str(prompt_path),
        "draft_path": str(hdir / "address_map_draft.json"),
        "sample_chapters": [s.to_dict() for s in scores],
        "characters_loaded": char_count,
        "style_guide_loaded": bool(style_guide),
        "forms_of_address_loaded": bool(forms_of_address),
        "house_address_rules": bool(house_address),
        "precedent_pairs": series_pairs,
        "divergence": divergence,
        "sections": _prompt_sections(prompt, {
            "characters": characters, "style_guide": style_guide, "house_address": house_address,
            "series_precedent": series_block, "sample_chapters": sample_block,
        }),
        "instructions": (
            "Read prompt_path, draft the forms-of-address map as a JSON object "
            "{content, style_guide_summary, pairs, global_rules} to draft_path (each "
            "non-empty direction must include a when='default' rule as the last entry; "
            "put specific when-rules before it), refine it with the user, then run "
            "`address-map commit`. `style_guide_summary` is read by a translator who "
            "sees ONE chunk: general rules plus high-frequency exceptions only, no "
            "chapter references, no full pair list." + _SECTIONS_HINT
        ),
    }


def address_map_commit(project: str, *, draft: str | None = None,
                       reason: str | None = None) -> dict:
    """Parse, save, and validate the agent-drafted address map -> address_map.json."""
    project_dir = state.resolve_project_dir(project)
    hdir = state.harness_dir(project_dir)

    from src.harness_guard import HarnessValidationError, validate_address_map_file
    from src.models import AddressMap
    from src.utils.file_io import save_address_map

    draft_path = Path(draft) if draft else hdir / "address_map_draft.json"
    try:
        data = json.loads(_read(draft_path))
    except (json.JSONDecodeError, FileNotFoundError, OSError) as exc:
        raise HarnessValidationError(
            f"Address map draft at {draft_path} is not readable JSON: {exc}\n"
            "Re-draft it as a JSON object "
            "{content, pairs, global_rules, style_guide_summary}."
        ) from exc
    try:
        address_map = AddressMap.model_validate(data)
    except Exception as exc:  # pydantic ValidationError
        raise HarnessValidationError(
            f"Address map draft failed validation: {exc}\n"
            "Fix the schema (form is 'tú'/'usted'; each non-empty direction must end "
            "with exactly one when='default' rule) and re-draft."
        ) from exc

    if not (address_map.content or "").strip():
        raise HarnessValidationError(
            "Address map draft has empty `content`. The address judge reads that "
            "prose — fill it with the forms-of-address expectations (pairs alone "
            "are not enough) and re-draft."
        )

    out = project_dir / "address_map.json"
    save_address_map(address_map, out, writer="harness:address-map commit", reason=reason)
    validate_address_map_file(out)  # belt-and-suspenders

    cfg = state.load_config(project_dir)
    cfg["address_map_decision"] = "built"
    state.save_config(project_dir, cfg)

    summary = (address_map.style_guide_summary or "").strip()
    warnings: list[str] = []
    if not summary:
        warnings.append(
            "No `style_guide_summary` in the draft. The style-guide beat injects that field "
            "as its FORMS OF ADDRESS section; without it the guide falls back to the "
            "questionnaire answer alone and the map informs nothing. Add it and re-commit."
        )
    warnings.extend(_stale_cast_warnings(project_dir, address_map))
    pairs_out = [
        {"a": p.a, "b": p.b, "relationship": p.relationship,
         "directions": {k: [r.model_dump(exclude_none=True) for r in v]
                        for k, v in p.directions.items()}}
        for p in address_map.pairs
    ]
    # Where this book's map departs from its series siblings', for the gate.
    from src.house.check import write_report
    from src.house.precedent import address_divergence, load_precedent

    divergence = address_divergence(
        pairs_out, load_precedent(project_dir).get("address", {}).get("pairs") or []
    )
    return {
        "address_map_path": str(out),
        "pair_count": len(address_map.pairs),
        "has_content": bool(address_map.content.strip()),
        "chars": len(address_map.content),
        "style_guide_summary": summary,
        "warnings": warnings,
        "address_map_decision": "built",
        "pairs": pairs_out,
        "divergence": divergence,
        "house_check": write_report(project_dir),
    }


def address_map_rename(project: str, *, draft: str | None = None) -> dict:
    """Reconcile the committed map's cast with the approved glossary.

    The map is drafted at Step 0B with the **English** source names because the
    glossary does not exist yet; once it does, every ``character`` term's approved
    form has to be carried into the map, or the ``address`` judge reads
    "Aunt Polly" while the prose says "la tía Polly". Doing that by hand is an
    ordered-substitution problem across nine fields, so this applies it in one
    deterministic pass (see ``src/harness/address_rename.py``).

    Writes a **draft** — ``address_map.json`` is untouched, and `address-map
    commit` remains the only path into it, so a bad rename cannot land on the
    artifact the user approved. Idempotent: a reconciled map renames to itself
    and reports ``renamed: []``.

    Sites a substitution cannot decide are reported in ``flags`` and left in
    English rather than rewritten, so ``remaining_warnings`` can carry a second
    line naming them — those need a hand edit, and re-running the rename will not
    clear them.
    """
    project_dir = state.resolve_project_dir(project)
    hdir = state.ensure_harness_dir(project_dir)

    from src.harness.address_rename import rename_map, rename_rules
    from src.utils.file_io import load_address_map, load_glossary

    map_path = project_dir / "address_map.json"
    if not map_path.exists():
        raise FileNotFoundError(
            f"No committed address map at {map_path}. Build it first: "
            "`address-map prepare` then `address-map commit`."
        )
    glossary_path = project_dir / "glossary.json"
    if not glossary_path.exists():
        raise FileNotFoundError(
            f"No approved glossary at {glossary_path}. The rename applies the glossary's "
            "cast to the map, so run the glossary beat first (`glossary prepare` / "
            "`glossary commit`)."
        )

    address_map = load_address_map(map_path)
    glossary = load_glossary(glossary_path)
    rules = rename_rules(glossary)

    renamed_map = address_map.model_copy(deep=True)
    hits, flags = rename_map(renamed_map, rules)

    # Same shape/encoding as save_address_map, so the draft reads like the artifact
    # it will become — a human reviews this file, and ensure_ascii would mangle the
    # accented names it exists to introduce.
    draft_path = Path(draft) if draft else hdir / "address_map_draft.json"
    draft_path.write_text(
        json.dumps(renamed_map.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # Group the hits by term so the approval gate reads "6 pairs renamed", not 40 sites.
    by_term: dict[str, dict] = {}
    for hit in hits:
        entry = by_term.setdefault(
            hit.english, {"english": hit.english, "target": hit.target, "count": 0, "surfaces": []}
        )
        entry["count"] += 1
        if hit.group not in entry["surfaces"]:
            entry["surfaces"].append(hit.group)
    renamed = sorted(by_term.values(), key=lambda e: (-e["count"], e["english"]))
    touched = {e["english"] for e in renamed}

    remaining = _stale_cast_warnings(project_dir, address_map=renamed_map, glossary=glossary)
    return {
        "source_path": str(map_path),
        "draft_path": str(draft_path),
        "rules_applied": len(rules),
        "renamed": renamed,
        "unchanged": sorted({r.source_english for r in rules} - touched),
        "flags": flags,
        "remaining_warnings": remaining,
        "next": f"python scripts/harness.py address-map commit --project {project}",
        "instructions": (
            "Read draft_path and check every substitution before committing — this rewrote "
            "prose, not just the pair names. `flags` marks the sites that need a human: "
            "'possessive' (substituted, but an English 's now trails a target-language name — "
            "reword it), 'compound' (NOT substituted: the match is edged by a hyphen or "
            "apostrophe, so it may belong to a longer name or be a quoted vocative wanting the "
            "glossary's bare-vocative alternative) and 'shadowed' (NOT substituted: it sits "
            "inside another term's approved form, so the glossary contradicts itself). Fix "
            "those in the draft by hand, then run `address-map commit`."
        ),
    }


# ── difficulty (in-process; returns structured suggestion) ─────────────────

def difficulty(project: str) -> dict:
    """Score difficulty (glossary now exists) and report the suggested chunk size."""
    project_dir = state.resolve_project_dir(project)

    from src.difficulty_scorer import WORDFREQ_AVAILABLE, score_book

    with _quiet_stdout():
        manifest = score_book(project_dir, force=True)  # --force: reflect the new glossary
    b = manifest.book
    return {
        "book_difficulty": round(b.difficulty, 3),
        "length_score": round(b.length_score, 3),
        "rarity_score": round(b.rarity_score, 3),
        "dialect_score": round(b.dialect_score, 3),
        "dialogue_score": round(b.dialogue_score, 3),
        "verse_score": round(b.verse_score, 3),
        "suggested_target_size": b.suggested_target_size,
        "wordfreq_available": WORDFREQ_AVAILABLE,
        "chapters": [
            {
                "chapter_id": cd.chapter_id,
                "difficulty": round(cd.metrics.difficulty, 3),
                "dialogue_score": round(cd.metrics.dialogue_score, 3),
                "verse_score": round(cd.metrics.verse_score, 3),
                "suggested_target_size": cd.metrics.suggested_target_size,
            }
            for cd in manifest.chapters
        ],
        "next": "chunk --size <N> (default to suggested_target_size unless the user overrides)",
    }


# ── translate subagent backend (Phase B): prepare / commit ─────────────────
#
#   translate-prepare ─► .harness/translate/<id>.prompt.txt + manifest.json
#        (no spend)        (+ optional shared preamble.txt + per-chunk .body.txt
#                          for the headless ``translate-fanout`` path)
#                          Task workers: read prompt_path -> write draft_path
#                          Headless:     CLI -p body + --system-prompt-file preamble
#                                        (claude; cursor folds preamble into stdin)
#   translate-fanout  ─► run one wave of headless CLI workers (claude|cursor|codex; opt-in)
#   translate-commit  ─► guard each draft -> apply_translation + save_chunk
#        (idempotent)      + a provenance log per chunk; reports failed/missing
#
# The worker returns PROSE only and writes it to draft_path, so the orchestrator
# never holds translation text in its context (eng review A2). The actual prompt
# is build_translation_prompt's output — identical to the API path (A1).


def translate_prepare(
    project: str,
    *,
    chapters: str | None = None,
    worker_model: str | None = None,
    worker_thinking: bool | None = None,
    parallelism: str | None = None,
    window: int | None = None,
    batch_size: int | None = None,
    brief: bool = False,
) -> dict:
    """Render per-chunk prompts + a manifest for the subagent backend (no spend).

    For every UNTRANSLATED chunk in the requested chapters (``--chapters`` like
    ``1-2`` / ``3,7``; all chapters when omitted), render the same prompt the API
    path sends and write it to ``.harness/translate/<id>.prompt.txt``; assign a
    ``draft_path`` the worker writes its prose to.

    Also emits a cacheable split for the headless fan-out path:
    ``.harness/translate/preamble.txt`` (shared prefix from
    ``build_translation_prompt_parts``) and ``.harness/translate/<id>.body.txt``
    (per-chunk suffix). Manifest entries get ``preamble_path`` + ``body_path``
    only when that chunk's prefix is **byte-identical** to the shared preamble
    (computed from the first non-empty prefix). The conditional ``dialogue_instructions`` /
    ``image_placeholder_instructions`` live in the prefix — they are only constant
    when the book sets ``always_include_dialogue`` /
    ``always_include_image_instructions`` (passed here as ``always_include_dialogue``
    + ``book_has_images``). On any prefix mismatch the entry omits those paths so
    fan-out falls back to the full ``prompt.txt`` with no ``--system-prompt-file``
    (correct, just uncached). ``preamble + body`` is always byte-identical to
    ``prompt.txt`` when both split files are written.

    ``previous_chapter_context`` carries continuity from the preceding chunk
    (document order). When that preceding chunk is already **committed**, the
    context now includes BOTH its source tail and its translation (the same
    ``extract_previous_chapter_context`` block the web reader uses), so a chunk
    translated *after* its predecessor sees the predecessor's Spanish. That is
    why the sequential / chapter-parallel spawn modes re-run ``translate-prepare``
    after each ``translate-commit``: a just-finished translation then flows into
    the next chunk's prompt. When the predecessor is not yet translated (e.g. the
    all-parallel mode, or two chunks prepared in one pass) the context degrades
    to source-only — never blocking.

    ``parallelism`` (``sequential`` | ``chapter`` | ``all``), ``window``, and
    ``batch_size`` are the user's spawn-mode choice; when passed they are persisted
    to the project config so the later "translate the rest" batch reuses them, and
    they are echoed back under ``spawn_plan`` so the agent can confirm "same behavior
    as before". ``batch_size`` is the recommended fan-out width for one spawn wave —
    a saved number the agent ramps from and throttles back to on a 529 (SKILL.md
    Step 4B backoff guidance).

    ``spawn_mode_moot`` is ``True`` when every in-scope chapter is a single chunk: the
    continuity modes are then equivalent to all-parallel, so the agent can skip the
    spawn-mode question entirely.

    Prepare is **non-destructive**: a non-empty ``.draft.txt`` from a prior prepare is
    kept (only empty drafts are cleared), and every mappable uncommitted draft on disk —
    even one whose chunk is outside this call's ``--chapters`` scope — is rescued into
    the new manifest and counted in ``rescued_prior_drafts``. A narrower re-prepare
    therefore recovers (rather than wipes) a just-finished wave before
    ``translate-commit`` lands it; unmappable or unreadable drafts are left on disk.

    ``window`` is clamped to ``batch_size`` when it would exceed the fan-out throttle
    (chapter-parallel first-position waves spawn one worker per chapter in the window).

    ``brief`` drops the per-entry ``manifest`` echo in favour of ``chunk_ids`` +
    ``path_template`` (bambi friction §3a: a 22-entry manifest is ~180 lines, and five of
    its eight fields are absolute paths mechanically derivable from ``chunk_id`` that were
    *just* written to ``manifest.json``). Both worker backends are still served — the
    headless path takes ``chunk_ids`` straight to ``translate-fanout --chunk-ids``, and a
    Task spawn fills ``path_template`` with ``translate_dir`` + ``chunk_id``. The manifest
    written to disk is unaffected; ``translate-fanout`` / ``translate-commit`` read it from
    there and never see this payload. Error and no-match returns are shaped the same way
    (``chunk_ids: []``), so the flag yields ONE payload shape on every outcome.
    """
    project_dir = state.resolve_project_dir(project)
    hdir = state.ensure_harness_dir(project_dir)
    cfg = state.load_config(project_dir)

    def _bail(payload: dict) -> dict:
        """Shape an error / no-match return the way ``--brief`` shapes the happy path.

        The schema promises ``brief`` is present on any ``--brief`` payload ("so a
        payload is self-identifying"); returning a bare ``manifest: []`` here would make
        that a lie on exactly the paths an agent is least sure about. ``chunk_ids: []``
        also means a caller that always passes the flag reads one key on every outcome.
        """
        return _brief_prepare_payload(payload, hdir / "translate") if brief else payload

    # Persist the spawn knobs the agent passes (the "save that response" beat).
    persist: dict = {}
    if worker_model is not None:
        persist["worker_model"] = worker_model
    if worker_thinking is not None:
        persist["worker_thinking"] = bool(worker_thinking)
    if parallelism is not None:
        if parallelism not in _PARALLELISM_MODES:
            return _bail({
                "error": f"invalid parallelism {parallelism!r}; "
                         f"use one of {sorted(_PARALLELISM_MODES)}",
                "manifest": [],
            })
        persist["parallelism"] = parallelism
    if window is not None:
        try:
            window_int = int(window)
        except (TypeError, ValueError):
            return _bail({"error": f"invalid window {window!r}; must be a positive integer",
                          "manifest": []})
        if window_int < 1:
            return _bail({"error": f"invalid window {window!r}; must be a positive integer",
                          "manifest": []})
        persist["parallel_window"] = window_int
    if batch_size is not None:
        try:
            batch_int = int(batch_size)
        except (TypeError, ValueError):
            return _bail({"error": f"invalid batch_size {batch_size!r}; must be a positive integer",
                          "manifest": []})
        if batch_int < 1:
            return _bail({"error": f"invalid batch_size {batch_size!r}; must be a positive integer",
                          "manifest": []})
        persist["batch_size"] = batch_int
    if persist:
        cfg.update(persist)
        state.save_config(project_dir, cfg)

    worker_model = cfg.get("worker_model") or _default_worker_model(cfg)
    # Resolve the worker's thinking choice, then gate it on model support: a
    # non-thinking worker (e.g. `fable`, always-on) can never be flagged on — the
    # analog of the GUI hiding+unchecking the checkbox for such models.
    worker_thinking = bool(cfg.get("worker_thinking")) and _worker_supports_thinking(worker_model)
    spawn_plan, spawn_patches = _spawn_plan_from_cfg(cfg)
    if spawn_patches:
        cfg.update(spawn_patches)
        state.save_config(project_dir, cfg)

    if str(state.REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(state.REPO_ROOT))
    from scripts.translate_book import discover_chapters, parse_chapter_range
    from src.api_translator import build_translation_prompt_parts
    from src.translator import extract_previous_chapter_context
    from src.utils.file_io import load_chunk, load_glossary, load_style_guide
    from src.utils.text_utils import image_filenames, quote_block_count, source_has_dialogue

    chunks_dir = project_dir / "chunks"
    if not chunks_dir.exists():
        return _bail({"error": "no chunks yet — run `chunk` first", "manifest": []})

    all_discovered = discover_chapters(chunks_dir)
    discovered = all_discovered
    if chapters:
        try:
            requested = parse_chapter_range(chapters)
        except (ValueError, TypeError) as exc:
            return _bail({"error": f"invalid --chapters value {chapters!r}: {exc}",
                          "manifest": []})
        discovered = {k: v for k, v in all_discovered.items() if k in requested}
        if not discovered:
            return _bail({
                "manifest": [],
                "chapters": chapters,
                "available_chapters": sorted(all_discovered.keys()),
                "note": f"no matching chapters for --chapters {chapters}",
            })

    glossary = None
    if (project_dir / "glossary.json").exists():
        glossary = load_glossary(project_dir / "glossary.json")
    style_guide = None
    if (project_dir / "style.json").exists():
        style_guide = load_style_guide(project_dir / "style.json")

    title = cfg.get("title") or project_dir.name
    target_lang = cfg.get("target_language") or "Spanish"

    # Book-level prompt-prefix opt-ins (see build_translation_prompt): forcing the
    # dialogue block / image bullet onto every chunk keeps the fixed prompt prefix
    # byte-identical across the book so it stays cacheable. Both are tri-state —
    # None (the default) means auto-derive from the WHOLE book, never from the
    # --chapters scope, so the constant is stable regardless of which wave runs.
    # Read fresh here every run: nothing about these is baked into chunks/*.json,
    # which is what makes `config-set` safe to use mid-book.
    cfg_dialogue = cfg.get("always_include_dialogue")
    cfg_images = cfg.get("always_include_image_instructions")
    book_dialogue = book_images = book_quotes = False
    # One whole-book pass for all three -- each alone re-loads every chunk off
    # disk, so do not run several. The [QUOTE] bullet has no config key: it is
    # always derived from the whole book, so a quote-bearing first chunk cannot
    # fix the shared preamble for every other chunk.
    for cp in (c for cps in all_discovered.values() for c in cps):
        if book_dialogue and book_images and book_quotes:
            break  # nothing left to learn from the rest of the book
        text = load_chunk(cp).source_text
        book_dialogue = book_dialogue or source_has_dialogue(text, target_lang)
        book_images = book_images or bool(image_filenames(text))
        book_quotes = book_quotes or bool(quote_block_count(text))
    always_include_dialogue = book_dialogue if cfg_dialogue is None else bool(cfg_dialogue)
    book_has_images = book_images if cfg_images is None else bool(cfg_images)
    prefix_source = {
        "always_include_dialogue": "auto" if cfg_dialogue is None else "config",
        "always_include_image_instructions": "auto" if cfg_images is None else "config",
    }

    translate_dir = hdir / "translate"
    translate_dir.mkdir(parents=True, exist_ok=True)

    entries: list[dict] = []
    total_words = 0
    # House rules: global ones in the shared preamble, triggered ones per chunk.
    from src.house.prompt import load_translator_house
    house = load_translator_house(project_dir)
    # Modernize books render their own template over the spelling-fixed source;
    # for a translation every one of these is the historical value.
    from src.modernize import mode as modernize_mode
    modernize = modernize_mode.is_modernize(cfg)
    template = modernize_mode.template_path(cfg)
    source_lang = modernize_mode.source_language(cfg)
    # Shared cacheable prefix for headless fan-out. Written once from the first
    # chunk that yields a non-empty prefix; later chunks must match byte-for-byte
    # or they fall back to the full prompt.txt (no --system-prompt-file).
    shared_preamble: str | None = None
    preamble_path = translate_dir / "preamble.txt"
    # Track the preceding chunk's source AND translation (document order) so an
    # untranslated chunk whose predecessor is already committed gets EN+ES context.
    prev_source: str | None = None
    prev_translated: str | None = None
    for chapter_id in sorted(discovered):
        for cp in discovered[chapter_id]:
            chunk = load_chunk(cp)
            if chunk.has_translation:
                # Already committed: it is the continuity context for the next
                # untranslated chunk — carry both its source and its Spanish.
                prev_source = chunk.source_text
                prev_translated = chunk.translated_text
                continue
            if modernize:
                # The modernized predecessor alone: its old text differs from it
                # by a few words, and two near-copies would only crowd the prompt.
                prev_context = (
                    extract_previous_chapter_context(
                        modernize_mode.prompt_source(cfg, prev_source),
                        previous_translated_text=prev_translated,
                        context_language="translation" if prev_translated else "source",
                        source_language=source_lang,
                        target_language="modernized " + target_lang,
                    )
                    if prev_source else ""
                )
                prompt_chunk = chunk.model_copy(
                    update={"source_text": modernize_mode.prompt_source(cfg, chunk.source_text)}
                )
            else:
                prev_context = (
                    extract_previous_chapter_context(
                        prev_source,
                        previous_translated_text=prev_translated,
                        context_language="both",
                        source_language=source_lang,
                        target_language=target_lang,
                    )
                    if prev_source else ""
                )
                prompt_chunk = chunk
            prefix, suffix = build_translation_prompt_parts(
                prompt_chunk,
                glossary=glossary,
                style_guide=style_guide,
                project_name=title,
                source_language=source_lang,
                target_language=target_lang,
                previous_chapter_context=prev_context,
                always_include_dialogue=always_include_dialogue,
                always_include_image_instructions=book_has_images,
                always_include_quote_instructions=book_quotes,
                house=house,
                template_path=template,
            )
            prompt = prefix + suffix
            prompt_path = translate_dir / f"{chunk.id}.prompt.txt"
            draft_path = translate_dir / f"{chunk.id}.draft.txt"
            prompt_path.write_text(prompt, encoding="utf-8")
            total_words += chunk.word_count
            # Non-destructive: keep any non-empty draft from a prior prepare run — a
            # re-spawned worker overwrites it, and translate-commit lands it as-is if
            # not. Only clear an empty/whitespace draft so a stale zero-byte file can't
            # masquerade as work. (Fixes the Pollyanna hiccup #1 draft wipe.)
            draft_text = _read_draft_text(draft_path) if draft_path.exists() else None
            if draft_text is not None and not draft_text.strip():
                draft_path.unlink(missing_ok=True)
            entry: dict = {
                "chunk_id": chunk.id,
                "chapter_id": chunk.chapter_id,
                "chunk_path": str(cp),
                "prompt_path": str(prompt_path),
                "draft_path": str(draft_path),
                "source_word_count": chunk.word_count,
            }
            # Cache split: only when the prefix is non-empty and matches the shared
            # preamble (or establishes it). Mismatched prefixes omit the paths so
            # translate-fanout uses prompt.txt without --system-prompt-file.
            # Drop any stale .body.txt so a later rescue cannot reattach a mismatch.
            body_path = translate_dir / f"{chunk.id}.body.txt"
            if prefix:
                if shared_preamble is None:
                    shared_preamble = prefix
                    preamble_path.write_text(shared_preamble, encoding="utf-8")
                if prefix == shared_preamble:
                    body_path.write_text(suffix, encoding="utf-8")
                    entry["preamble_path"] = str(preamble_path)
                    entry["body_path"] = str(body_path)
                else:
                    body_path.unlink(missing_ok=True)
            else:
                body_path.unlink(missing_ok=True)
            entries.append(entry)
            # This untranslated chunk becomes the next chunk's predecessor; only
            # its source exists yet, so the next prompt gets source-only context
            # until this chunk is committed and prepare re-runs.
            prev_source = chunk.source_text
            prev_translated = None

    # Rescue uncommitted-but-drafted chunks so a finished wave is never orphaned when
    # prepare is called again before translate-commit — even if that draft's chunk fell
    # outside this prepare's --chapters scope. We scan the drafts *on disk* (not just the
    # last manifest's entries), so a narrower re-prepare can't strand a wider wave.
    # (Fixes the Pollyanna hiccup #1 draft wipe alongside the non-destructive unlink.)
    existing_ids = {e["chunk_id"] for e in entries}
    # Pre-computed entry metadata from the last manifest, if any — used only to resolve a
    # draft's chunk_path cheaply before falling back to a full-project scan.
    prior_by_id: dict[str, dict] = {}
    prior_manifest_path = translate_dir / "manifest.json"
    if prior_manifest_path.exists():
        try:
            prior_doc = json.loads(prior_manifest_path.read_text(encoding="utf-8"))
            prior_by_id = {e["chunk_id"]: e for e in prior_doc.get("entries", [])
                           if isinstance(e, dict) and "chunk_id" in e}
        except (json.JSONDecodeError, OSError, TypeError):
            prior_by_id = {}
    # chunk_id -> chunk path across the *whole* project (not just in scope). Built lazily
    # and only when a stray draft can't be resolved from the prior manifest.
    id_to_path: dict[str, Path] | None = None
    rescued: list[dict] = []
    rescued_ids: set[str] = set()
    for draft in sorted(translate_dir.glob("*.draft.txt")):
        cid = draft.name[: -len(".draft.txt")]
        if cid in existing_ids or cid in rescued_ids:
            continue  # already represented in the new manifest
        draft_text = _read_draft_text(draft)
        if draft_text is None or not draft_text.strip():
            continue  # empty, whitespace-only, or unreadable draft is not work
        chunk_cp: Path | None = None
        prior_entry = prior_by_id.get(cid)
        if prior_entry and prior_entry.get("chunk_path"):
            candidate = Path(prior_entry["chunk_path"])
            if candidate.exists():
                try:
                    if load_chunk(candidate).id == cid:
                        chunk_cp = candidate
                except Exception:
                    pass  # stale/corrupt manifest path — fall through to id_to_path
        if chunk_cp is None or not chunk_cp.exists():
            if id_to_path is None:
                id_to_path = {}
                for cps in all_discovered.values():
                    for cp2 in cps:
                        try:
                            id_to_path[load_chunk(cp2).id] = cp2
                        except Exception:
                            continue
            chunk_cp = id_to_path.get(cid)
        if chunk_cp is None:
            continue  # can't map this draft to a current chunk — leave it on disk
        try:
            rescue_chunk = load_chunk(chunk_cp)
        except Exception:
            continue
        if rescue_chunk.has_translation:
            continue  # already committed; the leftover draft is harmless
        rescued_ids.add(cid)
        rescued_entry: dict = {
            "chunk_id": cid,
            "chapter_id": rescue_chunk.chapter_id,
            "chunk_path": str(chunk_cp),
            "prompt_path": str(translate_dir / f"{cid}.prompt.txt"),
            "draft_path": str(draft),
            "source_word_count": rescue_chunk.word_count,
        }
        # Carry forward a prior cache split only when preamble+body still equals
        # prompt.txt — a later prepare may have rewritten the shared preamble.
        prior_preamble = prior_entry.get("preamble_path") if prior_entry else None
        prior_body = prior_entry.get("body_path") if prior_entry else None
        body_candidate = translate_dir / f"{cid}.body.txt"
        prompt_candidate = Path(rescued_entry["prompt_path"])
        if (
            prior_preamble
            and prior_body
            and _split_matches_prompt(
                Path(prior_preamble), Path(prior_body), prompt_candidate
            )
        ):
            rescued_entry["preamble_path"] = prior_preamble
            rescued_entry["body_path"] = prior_body
        elif (
            shared_preamble is not None
            and _split_matches_prompt(preamble_path, body_candidate, prompt_candidate)
        ):
            rescued_entry["preamble_path"] = str(preamble_path)
            rescued_entry["body_path"] = str(body_candidate)
        rescued.append(rescued_entry)

    if rescued:
        total_words += sum(e.get("source_word_count", 0) for e in rescued)
        entries = rescued + entries

    # When every in-scope chapter is a single chunk, the continuity spawn modes
    # (sequential / chapter-parallel window) collapse to "all-parallel in bounded
    # batches" — there is no later chunk to inherit a previous chunk's Spanish. The
    # agent uses this to skip the spawn-mode ceremony for single-chunk-per-chapter
    # books (SKILL.md Step 4B-0b).
    spawn_mode_moot = bool(discovered) and all(
        len(cps) <= 1 for cps in discovered.values()
    )

    # Whether the cacheable split actually engaged. Without this the only signal is
    # the presence of preamble_path on individual manifest entries, which means
    # eyeballing a long list to notice a book is running uncached (friction log
    # 2026-08-03 #1/#2: a 28-chunk book cached exactly one chunk, unnoticed).
    split_count = sum(1 for e in entries if e.get("preamble_path"))
    cache_split = {
        "entries": len(entries),
        "split": split_count,
        "full_prompt": len(entries) - split_count,
        "preamble_path": str(preamble_path) if shared_preamble is not None else None,
        "always_include_dialogue": always_include_dialogue,
        "always_include_image_instructions": book_has_images,
        "source": prefix_source,
    }
    if entries and split_count < len(entries):
        cache_split["hint"] = (
            f"{len(entries) - split_count} of {len(entries)} chunks fall back to the "
            "full prompt (no preamble cache) because their prefix diverges. Usual "
            "cause: a prompt-prefix opt-in pinned off. Fix with "
            + _config_set_cmd(project_dir.name, "always_include_dialogue", "auto")
            + " then re-run translate-prepare — safe mid-book, committed chunks are "
            "not touched."
        )

    manifest_doc = {
        "worker_model": worker_model,
        "worker_thinking": worker_thinking,
        "chapters": chapters or "all",
        "spawn_plan": spawn_plan,
        "spawn_mode_moot": spawn_mode_moot,
        "cache_split": cache_split,
        "entries": entries,
    }
    (translate_dir / "manifest.json").write_text(
        json.dumps(manifest_doc, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # What the profile resolver knows about this book's translate waves, with
    # provenance. Until this was here `translate-prepare` accepted any
    # --worker-model in silence: an id nobody had run before looked exactly like
    # one with fifty logged jobs. `translate-fanout` does not launch from this
    # block (it sends the manifest's worker_model as written; see TODOS.md), so
    # the model history is the part to rely on, not the composed model string.
    from src.harness.headless import warn_task_worker_model
    from src.harness.profile import resolve_profile

    prof = resolve_profile(
        project_dir,
        command="translate",
        worker_model=cfg.get("worker_model") or None,
        worker_model_source="config",
        cfg=cfg,
    )
    prepare_warnings = list(prof.warnings)
    task_warning = warn_task_worker_model(prof.cli, worker_model)
    if task_warning:
        prepare_warnings.append(task_warning)

    result = {
        "manifest": entries,
        "manifest_path": str(translate_dir / "manifest.json"),
        "worker_model": worker_model,
        "effective": prof.to_payload(),
        "warnings": prepare_warnings,
        "worker_thinking": worker_thinking,
        "spawn_plan": spawn_plan,
        "spawn_mode_moot": spawn_mode_moot,
        "cache_split": cache_split,
        "usage_summary": {
            "chunks": len(entries),
            "source_words": total_words,
            "worker_model": worker_model,
            "worker_thinking": worker_thinking,
            "parallelism": spawn_plan["parallelism"],
            "window": spawn_plan["window"],
            "batch_size": spawn_plan["batch_size"],
            "spawn_mode_moot": spawn_mode_moot,
        },
        "rescued_prior_drafts": len(rescued),
        "chapters": chapters or "all",
        "instructions": (
            "For each manifest entry, either (1) spawn a Task worker pinned to "
            "worker_model that reads prompt_path and writes ONLY the translated "
            "prose to draft_path, or (2) run `translate-fanout` for the headless "
            "CLI path (claude|cursor|codex; uses preamble_path/body_path when present). Then run "
            "`translate-commit`. Nothing here spends or calls an API."
            if entries else
            "Nothing to translate — all chunks in scope already have translations."
        ),
    }
    return _brief_prepare_payload(result, translate_dir) if brief else result


def _brief_prepare_payload(result: dict, translate_dir: Path) -> dict:
    """Swap ``translate-prepare``'s per-entry manifest for ids + a path template.

    Everything the usage gate reads (``cache_split``, ``usage_summary``, ``spawn_plan``,
    ``worker_thinking``, ``rescued_prior_drafts``) is preserved verbatim — only the
    entry list goes, because it is a near-verbatim copy of the ``manifest.json`` that was
    written to disk two statements earlier.

    The template is not a new naming convention: ``translate_prepare`` writes those two
    files as ``translate_dir / f"{chunk_id}.prompt.txt"`` / ``.draft.txt`` on both the
    fresh-render and the draft-rescue path, so the template *is* the code's own rule.
    ``chunk_ids`` is in document order and chapter-contiguous (chunk ids are
    ``f"{chapter_id}_chunk_{position:03d}"``, see ``src/chunker.py``), so chapter-parallel
    wave planning works off the ids alone.

    Also shapes ``translate_prepare``'s early error / no-match returns (via its ``_bail``),
    which have no entries: those come back as ``chunk_ids: []`` plus ``error`` / ``note``,
    never a bare ``manifest: []``.
    """
    entries = result.get("manifest") or []
    # Built through Path so the template carries the platform's separator: formatting it
    # then reproduces the manifest's own path STRING, not merely an equivalent one — an
    # agent pastes this into a worker prompt verbatim.
    def _template(suffix: str) -> str:
        return str(Path("{translate_dir}") / f"{{chunk_id}}{suffix}")

    brief = {
        "brief": True,
        "chunk_ids": [e["chunk_id"] for e in entries],
        "translate_dir": str(translate_dir),
        "path_template": {
            "prompt": _template(".prompt.txt"),
            "draft": _template(".draft.txt"),
        },
    }
    brief.update({k: v for k, v in result.items() if k != "manifest"})
    if entries:
        brief["instructions"] = (
            "Per-entry paths come from path_template: format it with translate_dir and a "
            "chunk_id (do not invent a different shape). For each chunk_id, either "
            "(1) spawn a Task worker pinned to worker_model that reads the prompt path and "
            "writes ONLY the translated prose to the draft path, or (2) run "
            "`translate-fanout --chunk-ids <ids>` for the headless CLI path. Then run "
            "`translate-commit`. The full manifest (incl. chunk_path and the "
            "preamble/body cache split) is at manifest_path; re-run without --brief to "
            "echo it. Nothing here spends or calls an API."
        )
    return brief


def translate_commit(
    project: str,
    *,
    worker_model: str | None = None,
    allow_problems: list[str] | None = None,
) -> dict:
    """Validate worker drafts, stamp the chunks, and report results (idempotent).

    Reads the ``translate-prepare`` manifest; for each entry reads the worker's
    draft prose, runs ``guard_translation_draft``, and on success writes a
    provenance prompt-log + stamps the chunk (``apply_translation`` + ``save_chunk``).
    Already-translated chunks are skipped, so a killed run resumes by re-running.
    Failed/missing chunks are reported for re-spawn (never stamped).

    ``allow_problems`` waives known guard false-positives (e.g. the Roman numeral
    ``XXX`` tripping the placeholder check): any guard problem whose message
    contains one of these substrings (case-insensitive) is dropped, and the chunk
    commits if no *other* problem remains — so image-parity / echo / length guards
    still block. Waived problems are reported (top-level ``waived`` map) and logged
    in the chunk's provenance, so a forced commit is never silent.
    """
    project_dir = state.resolve_project_dir(project)
    hdir = state.harness_dir(project_dir)

    from src.api_translator import apply_translation
    from src.harness_guard import guard_translation_draft
    from src.utils.file_io import load_chunk, save_chunk
    from src.utils.prompt_logger import log_prompt

    manifest_path = hdir / "translate" / "manifest.json"
    if not manifest_path.exists():
        return {"error": "no manifest — run `translate-prepare` first", "committed": []}
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return {"error": f"manifest unreadable (truncated write?): {exc}", "committed": []}
    cfg = state.load_config(project_dir)
    worker_model = worker_model or doc.get("worker_model") or _default_worker_model(cfg)
    entries = doc.get("entries", [])
    # Modernize books: spelling pass on the draft, the over-edit guard in place
    # of the echo guard, then the book's literal archaism list (src.modernize).
    from src.modernize import archaisms as modernize_archaisms
    from src.modernize import mode as modernize_mode
    modernize = modernize_mode.is_modernize(cfg)
    archaism_list = modernize_archaisms.load_list(project_dir) if modernize else []
    if archaism_list:
        from src.modernize import guided as modernize_guided
        guided_done = modernize_guided.decided_keys(project_dir)
    guard_warnings: dict[str, list[str]] = {}
    archaism_swaps: dict[str, int] = {}
    guided_pending: dict[str, int] = {}
    allow_subs = [s.lower() for s in (allow_problems or []) if s.strip()]

    committed: list[str] = []
    failed: list[dict] = []
    missing: list[str] = []
    skipped: list[str] = []
    waived: dict[str, list[str]] = {}
    evaluated = 0
    # Chapters that gained a chunk this run — candidates for the post-loop recombine
    # that refreshes chapters/<id>.txt (see below).
    touched_chapters: set[str] = set()
    project_slug = project_dir.name

    from web_ui.evaluations import (
        _load_project_blacklist,
        _load_project_glossary,
        evaluate_and_persist_chunk,
    )

    glossary = _load_project_glossary(project_dir)
    blacklist = _load_project_blacklist(project_dir)

    for entry in entries:
        cp = Path(entry["chunk_path"])
        chunk = load_chunk(cp)
        if chunk.has_translation:
            skipped.append(entry["chunk_id"])
            continue
        draft_path = Path(entry["draft_path"])
        if not draft_path.exists():
            missing.append(entry["chunk_id"])
            continue
        prose = draft_path.read_text(encoding="utf-8")
        if modernize:
            prose = modernize_mode.fix_draft(cfg, prose)
            warns: list[str] = []
            problems = guard_translation_draft(
                chunk, prose,
                modernize_reference=modernize_mode.prompt_source(cfg, chunk.source_text),
                warnings=warns,
            )
            if warns:
                guard_warnings[entry["chunk_id"]] = warns
        else:
            problems = guard_translation_draft(chunk, prose)
        if problems and allow_subs:
            kept = [p for p in problems if not any(s in p.lower() for s in allow_subs)]
            waived_here = [p for p in problems if p not in kept]
            if waived_here:
                waived[entry["chunk_id"]] = waived_here
            problems = kept
        if problems:
            failed.append({"chunk_id": entry["chunk_id"], "problems": problems})
            continue
        prompt_path = Path(entry["prompt_path"])
        prompt_text = prompt_path.read_text(encoding="utf-8") if prompt_path.exists() else ""
        waived_note = waived.get(entry["chunk_id"])
        if waived_note:
            prompt_text += "\n\n[translate-commit] guard problems waived via --allow-problem:\n" + \
                "\n".join(f"  - {p}" for p in waived_note)
        log_path = log_prompt(
            prompt=prompt_text,
            response=prose.strip(),
            provider="harness-subagent",
            model=worker_model,
            call_type="translation",
            mode="harness-subagent",
            chunk_id=chunk.id,
            project_slug=project_slug,
        )
        if archaism_list:
            # After the prompt log, so the log keeps the draft before the literal
            # archaism swaps (already spelling-fixed); each swap is in
            # archaism_fixes.jsonl.
            prose, swaps = modernize_archaisms.apply_literal(prose, archaism_list)
            modernize_archaisms.log_changes(project_dir, chunk.id, swaps,
                                            writer=f"harness:{worker_model}")
            if swaps:
                archaism_swaps[entry["chunk_id"]] = len(swaps)
            # Occurrences already decided (a redo of a reviewed chunk) are not pending.
            hits = [
                h for h in modernize_archaisms.guided_hits(prose, archaism_list)
                if modernize_guided.occurrence_key(
                    chunk.id, h["id"], prose, h["offset"], h["offset"] + len(h["old"])
                ) not in guided_done
            ]
            if hits:
                guided_pending[entry["chunk_id"]] = len(hits)
        apply_translation(chunk, prose, log_path=log_path, project_dir=project_dir,
                          writer=f"harness:{worker_model}")
        save_chunk(chunk, cp)
        try:
            evaluate_and_persist_chunk(
                project_dir, chunk, glossary=glossary, blacklist=blacklist
            )
            evaluated += 1
        except Exception:
            pass
        committed.append(entry["chunk_id"])
        # From the loaded chunk, not entry["chapter_id"]: an older manifest may not
        # carry that key.
        touched_chapters.add(chunk.chapter_id)

    # Refresh chapters/<id>.txt for every chapter that became FULLY translated in this
    # run. Before this, the workers path never wrote that file at all (there was no
    # `combine` command), so it still held the English split output — and the web
    # reader derives paragraph breaks and [IMAGE:...] placement from it.
    #
    # Completeness is re-derived from chunks/ on disk, never from the manifest: a
    # manifest only carries chunks that NEEDED translation, so a chapter can complete
    # from one new commit plus three chunks skipped as already-translated above.
    recombined: list[str] = []
    combine_failed: list[dict] = []
    if touched_chapters:
        from scripts.translate_book import discover_chapters
        from src.corrections_apply import recombine_chapter

        discovered = discover_chapters(project_dir / "chunks")
        for chapter_id in sorted(touched_chapters):
            cps = discovered.get(chapter_id) or []
            try:
                if not cps or not all(load_chunk(cp).has_translation for cp in cps):
                    continue  # still partial — there is nothing coherent to stitch yet
                recombine_chapter(project_dir, chapter_id)
                recombined.append(chapter_id)
            except Exception as exc:  # noqa: BLE001 - never fail an authoritative commit
                # Deliberately NOT the evaluator's silent `pass` above: a failed
                # recombine leaves chapters/<id>.txt out of sync with prose the user is
                # about to read, and silent invisibility is the failure class this whole
                # seam exists to kill. Report it; the chunks are already stamped.
                combine_failed.append({"chapter_id": chapter_id,
                                       "error": f"{type(exc).__name__}: {exc}"[:500]})

    # A mixed run still recombines every chapter that completed, so the recombine
    # outcome belongs in BOTH branches — reporting it only on the clean path is how a
    # partial commit quietly leaves chapters/*.txt stale while the agent reads
    # "re-spawn the failures" and moves on.
    def _combine_note() -> str:
        note = ""
        if recombined:
            note += f" Refreshed chapters/*.txt for {len(recombined)} completed chapter(s)."
        if combine_failed:
            note += (
                f" WARNING: {len(combine_failed)} chapter(s) failed to recombine (see "
                f"`combine_failed`) — chapters/*.txt is stale for those; fix and run "
                f"`combine --chapters <ids>`."
            )
        return note

    if failed or missing:
        instructions = (
            "Re-spawn workers for any `failed` (fix per the named problems) and `missing` "
            "chunk_ids — write fresh prose to their draft_path — then run `translate-commit` "
            "again. Cap re-spawns ~3, then surface for manual edit."
        )
        instructions += _combine_note()
    else:
        instructions = "All in-scope chunks committed"
        instructions += (
            f"; refreshed chapters/*.txt for {len(recombined)} chapter(s)."
            if recombined else "."
        )
        if combine_failed:
            instructions += (
                f" WARNING: {len(combine_failed)} chapter(s) failed to recombine (see "
                f"`combine_failed`) — chapters/*.txt is stale for those; fix and run "
                f"`combine --chapters <ids>`."
            )
        instructions += (
            " Next: `align --chapters <set>` for the reader link, then `epub` when the "
            "book is done."
        )

    result = {
        "committed": committed,
        "failed": failed,
        "missing": missing,
        "skipped_already_translated": skipped,
        "waived": waived,
        "evaluated": evaluated,
        "recombined": recombined,
        "combine_failed": combine_failed,
        "counts": {
            "committed": len(committed),
            "failed": len(failed),
            "missing": len(missing),
            "skipped": len(skipped),
            "evaluated": evaluated,
            "recombined": len(recombined),
            "combine_failed": len(combine_failed),
        },
        # Committed text against the glossary and the siblings, after each wave.
        "house_check": _house_check_after(project_dir, committed),
        "instructions": instructions,
    }
    if modernize:
        result["modernize"] = {
            # Committed anyway: paragraphs or chunks changed more than the pilot did.
            "over_edit_warnings": guard_warnings,
            "archaism_swaps": archaism_swaps,
            "archaism_swaps_total": sum(archaism_swaps.values()),
            # Guided entries still in the text, for a model pass (one per hit).
            "guided_pending": guided_pending,
            "archaism_list": len(archaism_list),
        }
    return result


def _house_check_after(project_dir: Path, committed: list) -> dict | None:
    """The house consistency report after a commit that landed translations."""
    if not committed:
        return None
    from src.house.check import write_report

    return write_report(project_dir)


def _split_matches_prompt(preamble_p: Path, body_p: Path, prompt_p: Path) -> bool:
    """True when ``preamble + body`` is byte-identical to ``prompt.txt``."""
    try:
        if not (preamble_p.exists() and body_p.exists() and prompt_p.exists()):
            return False
        return (
            preamble_p.read_text(encoding="utf-8") + body_p.read_text(encoding="utf-8")
            == prompt_p.read_text(encoding="utf-8")
        )
    except OSError:
        return False


def translate_fanout(
    project: str,
    *,
    chunk_ids: list[str] | None = None,
    concurrency: int | None = None,
    cli: str | None = None,
    cli_bin: str | None = None,
    claude_bin: str | None = None,
    effort: str | None = None,
    cache: str | None = None,
    runner=None,
) -> dict:
    """Run one headless CLI wave for translate-prepare manifest entries.

    Opt-in alternative to Task-tool workers. For each selected entry that lacks a
    non-empty draft, invoke the selected headless CLI (``claude`` or ``cursor``)
    from a neutral cwd, writing stdout to ``draft_path``.

    Claude profile: when ``preamble_path`` + ``body_path`` are present and
    ``preamble + body`` still equals ``prompt_path``, the body is the user prompt
    and the preamble is passed via ``--system-prompt-file`` (Claude Code
    cross-invocation cache on Sonnet). Cursor has no system-prompt-file flag —
    fan-out skips the split and sends the full prompt on stdin.

    Runs entries in a rolling pool ``concurrency`` wide (default: manifest
    ``spawn_plan.batch_size``, else 3); a free slot takes the next job as soon
    as it frees. Already-drafted entries are skipped (idempotent). Does **not** call
    ``translate-commit`` — the agent still commits after the wave.

    ``chunk_ids``, when given, limits the wave to those ids (chapter-parallel /
    sequential re-prepare loops pass only the current wave). ``runner`` is a
    test seam: ``(cmd, *, input_text, cwd) -> (rc, stdout, stderr)``.
    ``claude_bin`` is a back-compat alias for ``cli_bin``.
    ``effort`` is a per-run override of ``headless_effort_translate``;
    ``cache`` a per-run override of ``headless_prompt_cache``.
    """
    from src.harness.headless import run_headless_wave

    project_dir = state.resolve_project_dir(project)
    cfg = state.load_config(project_dir)
    from src.harness.profile import resolve_cli
    cli_name, _cli_source = resolve_cli(cfg, override=cli)
    extra_flags, resolved_effort, _effort_source = state.resolve_headless_argv(
        cfg, command="translate", effort_override=effort, cli=cli_name,
    )
    requested_cache = state.resolve_prompt_cache(cfg, cache_override=cache)
    hdir = state.harness_dir(project_dir)
    manifest_path = hdir / "translate" / "manifest.json"
    if not manifest_path.exists():
        return {"error": "no manifest — run `translate-prepare` first", "wrote": []}
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return {"error": f"manifest unreadable (truncated write?): {exc}", "wrote": []}

    entries = list(doc.get("entries") or [])
    if chunk_ids is not None:
        wanted = set(chunk_ids)
        entries = [e for e in entries if e.get("chunk_id") in wanted]
        missing_ids = wanted - {e.get("chunk_id") for e in entries}
        if missing_ids:
            return {
                "error": f"chunk_ids not in manifest: {sorted(missing_ids)}",
                "wrote": [],
            }

    worker_model = doc.get("worker_model") or _default_worker_model(cfg)
    model_warning = _warn_cursor_claude_model(cli_name, worker_model)
    if model_warning:
        print(model_warning, file=sys.stderr)
    spawn_plan = doc.get("spawn_plan") or {}
    if concurrency is None:
        try:
            concurrency = int(spawn_plan.get("batch_size") or 3)
        except (TypeError, ValueError):
            concurrency = 3
    if concurrency < 1:
        return {"error": f"invalid concurrency {concurrency!r}; must be >= 1", "wrote": []}

    # Skip entries that already have a non-empty draft (idempotent / resume).
    # Only Claude has --system-prompt-file — skip the cache split elsewhere.
    use_cache_split = cli_name == "claude"
    skipped: list[str] = []
    ready: list[dict] = []
    pre_failed: list[dict] = []
    for entry in entries:
        cid = entry["chunk_id"]
        draft_path = Path(entry["draft_path"])
        existing = _read_draft_text(draft_path) if draft_path.exists() else None
        if existing is not None and existing.strip():
            skipped.append(cid)
            continue
        prompt_path = Path(entry["prompt_path"])
        preamble = entry.get("preamble_path")
        body = entry.get("body_path")
        use_cached = bool(
            use_cache_split
            and preamble
            and body
            and _split_matches_prompt(Path(preamble), Path(body), prompt_path)
        )
        try:
            if use_cached:
                ready.append(
                    {
                        "id": cid,
                        "input_text": Path(body).read_text(encoding="utf-8"),
                        "output_path": str(draft_path),
                        "system_prompt_file": preamble,
                    }
                )
            elif not prompt_path.exists():
                pre_failed.append(
                    {"chunk_id": cid, "error": f"missing prompt_path: {prompt_path}"}
                )
            else:
                ready.append(
                    {
                        "id": cid,
                        "input_text": prompt_path.read_text(encoding="utf-8"),
                        "output_path": str(draft_path),
                        "system_prompt_file": None,
                    }
                )
        except OSError as exc:
            pre_failed.append(
                {"chunk_id": cid, "error": f"{type(exc).__name__}: {exc}"[:500]}
            )

    if not ready and not pre_failed:
        out = {
            "wrote": [],
            "failed": [],
            "skipped_existing_draft": skipped,
            "worker_model": worker_model,
            "cli": cli_name,
            "concurrency": concurrency,
            "cwd": None,
            "counts": {
                "wrote": 0,
                "failed": 0,
                "skipped": len(skipped),
                "todo": 0,
            },
            "instructions": (
                "Nothing to fan out — no matching manifest entries."
                if not skipped else
                "Run `translate-commit` to land drafts. Re-run `translate-fanout` "
                "(optionally with --chunk-ids) for any failed/missing, then commit again."
            ),
        }
        if model_warning:
            out["warning"] = model_warning
        return out

    wave_out = run_headless_wave(
        ready,
        model=worker_model,
        concurrency=concurrency,
        cli=cli_name,
        cli_bin=cli_bin,
        claude_bin=claude_bin,
        runner=runner,
        usage_log=hdir / "translate" / "usage.jsonl",
        extra_flags=extra_flags,
        effort=resolved_effort,
        cache=requested_cache,
    )

    # Fail-fast when the CLI binary is missing (no jobs ran).
    if "error" in wave_out and not wave_out.get("wrote") and not wave_out.get("failed"):
        err_out = {
            "error": wave_out["error"],
            "wrote": [],
            "failed": [],
            "skipped_existing_draft": skipped,
            "cli": cli_name,
            "counts": {
                "wrote": 0,
                "failed": 0,
                "skipped": len(skipped),
                "todo": 0,
            },
        }
        if model_warning:
            err_out["warning"] = model_warning
        return err_out

    failed = list(pre_failed)
    for item in wave_out.get("failed") or []:
        failed.append({"chunk_id": item["id"], "error": item["error"]})
    wrote = list(wave_out.get("wrote") or [])

    out = {
        "wrote": wrote,
        "failed": failed,
        "skipped_existing_draft": skipped,
        "worker_model": worker_model,
        "cli": cli_name,
        "concurrency": concurrency,
        "cwd": wave_out.get("cwd"),
        "counts": {
            "wrote": len(wrote),
            "failed": len(failed),
            "skipped": len(skipped),
            "todo": len(ready) + len(pre_failed),
        },
        "instructions": (
            "Run `translate-commit` to land drafts. Re-run `translate-fanout` "
            "(optionally with --chunk-ids) for any failed/missing, then commit again."
            if (wrote or failed or skipped) else
            "Nothing to fan out — no matching manifest entries."
        ),
    }
    if wave_out.get("usage"):
        out["usage"] = wave_out["usage"]
    if model_warning:
        out["warning"] = model_warning
    return out


# ── retranslate (the redo verb — the one destructive beat) ──────────────────
#
# Everything else in this module is resume-shaped: idempotent FORWARD, skip what
# is already done. A redo inverts that, and the two intents are indistinguishable
# to prepare/fanout/commit because chunk state and draft state live apart:
#
#   clear translated_text  → drafts untouched
#   translate-prepare      → keeps non-empty drafts by design (:1296-1302); the
#                            rescue only covers drafts NOT in the new manifest
#                            (:1359-1360), so it reports rescued_prior_drafts: 0
#   translate-fanout       → skips every entry that already has a draft (:1776-1778)
#   translate-commit       → skips only chunks that already has_translation
#                            (:1543) — just cleared, so it commits ALL the stale
#                            drafts and reports "N committed, 0 failed"
#
# The user gets "fully re-translated, zero failures" over byte-identical old
# prose; every guard passes because the old drafts are genuinely good
# translations, just not new ones. This function is the supported way to break
# that chain: it clears the chunk AND deletes the draft (both sides of the
# landmine), with a preview, an optional archive, and a run-log beat.

def retranslate(
    project: str,
    *,
    chapters: str | None = None,
    chunk_ids: list[str] | None = None,
    yes: bool = False,
    archive: bool = False,
) -> dict:
    """Clear translations + their stale worker drafts so a redo actually re-runs.

    **Without ``yes`` this is a PREVIEW** — it reports exactly what would change and
    touches nothing (``dry_run: True``). With ``yes`` it deletes every in-scope chunk's
    rendered ``.draft.txt`` / ``.prompt.txt`` / ``.body.txt``, then clears translation
    fields (``translated_text`` / ``translated_at`` / ``status`` / ``review_data`` /
    ``last_llm_log`` / ``prompt_metadata``) only on chunks that still have a translation
    or ``review_data`` — already-pending rows keep their JSON byte-identical. Chunk JSON
    files are never deleted (``source_text`` and the chunking live there), and
    ``preamble.txt`` / ``manifest.json`` are kept: prepare rewrites both, and leaving
    the manifest makes a premature ``translate-commit`` fail LOUDLY with ``missing``
    instead of silently.

    ``archive`` snapshots the chunks, ``chapters/*.txt``, ``alignments/*.json``, the
    EPUBs and the review sidecars into ``archive/<stamp>/`` **before** anything is
    cleared; if that copy fails the whole command aborts having changed nothing.
    There is no restore command — restoring is a documented manual copy.

    Downstream artifacts (annotations, corrections, review marks, EPUBs) are
    **reported, never mutated** — annotations in particular carry sentence indices into
    the prose being replaced, so a redo mis-anchors them rather than merely staling
    them. ``evaluations/`` is self-healing (``translate-commit`` re-runs the coded
    evaluators per commit).

    Note for future work: per-chunk provenance cannot be stamped onto the chunk JSON —
    ``Chunk.model_config = {"extra": "ignore"}`` means any extra key is silently
    dropped on the next ``save_chunk``. The archive dir, the ``retranslate`` run-log
    event and ``translated_at: None`` carry that provenance instead.
    """
    from datetime import datetime

    project_dir = state.resolve_project_dir(project)
    chunks_dir = project_dir / "chunks"
    if not chunks_dir.exists():
        return {"error": "no chunks yet — nothing to re-translate", "cleared": []}
    if chapters and chunk_ids:
        return {"error": "pass --chapters or --chunk-ids, not both", "cleared": []}
    # An EMPTY (not absent) chunk_ids means the caller asked to scope the run and the
    # scope parsed to nothing — `--chunk-ids ""` or a comma typo. Falling through to
    # the `if chunk_ids:` test below would silently widen a one-chunk redo into the
    # whole book, and with --yes that clears every translation in the project. A
    # scope that parsed to nothing is an error, never "everything".
    if chunk_ids is not None and not chunk_ids:
        return {
            "error": "--chunk-ids parsed to an empty list (empty string or bare commas). "
                     "Refusing to widen an explicit scope to the whole project — pass real "
                     "chunk_ids, or omit the flag entirely to mean every chunk.",
            "cleared": [],
        }
    # Same footgun, other flag: `--chapters ""` is falsy and would fall through to
    # "all". An explicit empty scope is an error, never the whole book.
    if chapters is not None and not str(chapters).strip():
        return {
            "error": "--chapters is empty (empty string or whitespace). "
                     "Refusing to widen an explicit scope to the whole project — pass a "
                     "real chapter range, or omit the flag entirely to mean every chapter.",
            "cleared": [],
        }

    if str(state.REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(state.REPO_ROOT))
    from scripts.translate_book import discover_chapters, parse_chapter_range
    from src.models import ChunkStatus
    from src.utils.file_io import load_chunk, save_chunk

    all_discovered = discover_chapters(chunks_dir)

    # ── scope ────────────────────────────────────────────────────────────────
    scope_label: str
    in_scope: list[tuple[str, Path]] = []  # (chunk_id, chunk_path)
    if chunk_ids:
        by_id = {cp.stem: (cid, cp) for cid, cps in all_discovered.items() for cp in cps}
        unknown = [c for c in chunk_ids if c not in by_id]
        if unknown:
            return {
                "error": f"unknown chunk_ids: {', '.join(sorted(unknown))}",
                "cleared": [],
                "available_chunk_ids": sorted(by_id),
            }
        in_scope = [(cid, by_id[cid][1]) for cid in chunk_ids]
        scope_label = ",".join(chunk_ids)
    else:
        discovered = all_discovered
        if chapters:
            try:
                requested = parse_chapter_range(chapters)
            except (ValueError, TypeError) as exc:
                return {"error": f"invalid chapters value {chapters!r}: {exc}", "cleared": []}
            discovered = {k: v for k, v in all_discovered.items() if k in requested}
            if not discovered:
                return {
                    "cleared": [],
                    "chapters": chapters,
                    "available_chapters": sorted(all_discovered.keys()),
                    "note": f"no matching chapters for chapters {chapters}",
                }
        in_scope = [(cp.stem, cp) for cid in sorted(discovered) for cp in discovered[cid]]
        scope_label = chapters or "all"

    chunk_ids_in_scope = [cid for cid, _ in in_scope]
    _scope_set = set(chunk_ids_in_scope)
    chapter_ids = sorted({ch_id for ch_id, cps in all_discovered.items()
                          if any(cp.stem in _scope_set for cp in cps)})

    cleared: list[str] = []
    already_untranslated: list[str] = []
    unreadable: list[str] = []
    cleared_review_data: list[str] = []
    for cid, cp in in_scope:
        try:
            c = load_chunk(cp)
        except (OSError, ValueError):
            unreadable.append(cid)
            continue
        if c.has_translation:
            cleared.append(cid)
        else:
            already_untranslated.append(cid)
        if c.review_data is not None:
            cleared_review_data.append(cid)

    # ── stale drafts: the landmine, named explicitly ─────────────────────────
    tdir = state.harness_dir(project_dir) / "translate"

    def _file_info(p: Path) -> dict:
        st = p.stat()
        return {
            "path": str(p),
            "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            "bytes": st.st_size,
        }

    stale_drafts: list[dict] = []
    for cid in chunk_ids_in_scope:
        dp = tdir / f"{cid}.draft.txt"
        if dp.exists() and (_read_draft_text(dp) or "").strip():
            stale_drafts.append({"chunk_id": cid, **_file_info(dp)})

    downstream = _downstream_report(project_dir, chapter_ids)
    warnings = _retranslate_warnings(downstream, stale_drafts, cleared_review_data)
    existing_archives = sorted(
        p.name for p in (project_dir / "archive").glob("*") if p.is_dir()
    ) if (project_dir / "archive").exists() else []

    counts = {
        "chunks": len(cleared),
        "chapters": len(chapter_ids),
        "drafts": len(stale_drafts),
        "annotations": downstream["annotations"]["rows_in_scope"],
        "reviewed": len(downstream["reviewed"]["marked_in_scope"]),
        "epubs": len(downstream["epubs"]),
    }

    # ── preview: report and stop ─────────────────────────────────────────────
    if not yes:
        return {
            "dry_run": True,
            "scope": {"chapters": scope_label if not chunk_ids else None,
                      "chunk_ids": chunk_ids or None},
            "chapters": chapter_ids,
            "cleared": cleared,
            "already_untranslated": already_untranslated,
            "unreadable": unreadable,
            "cleared_review_data": cleared_review_data,
            "stale_drafts": stale_drafts,
            "drafts_deleted": [],
            "prompts_deleted": 0,
            "bodies_deleted": 0,
            "archived": False,
            "archive": {"requested": archive, "dir": None, "manifest": None,
                        "files": 0, "total_bytes": 0,
                        "existing_archives": existing_archives},
            "downstream": downstream,
            "warnings": warnings,
            "counts": counts,
            "instructions": (
                f"PREVIEW ONLY — nothing was changed. {len(cleared)} chunk(s) across "
                f"{len(chapter_ids)} chapter(s) would be cleared and {len(stale_drafts)} stale "
                f"draft(s) deleted. Show the user `stale_drafts`, `downstream`, `warnings`"
                f"{', and `unreadable`' if unreadable else ''}, "
                f"then END THE TURN and ask for approval (including whether to archive). "
                f"Re-run with --yes (add --archive to snapshot first) in a LATER turn."
            ),
        }

    # ── archive FIRST: a precondition, not best-effort ───────────────────────
    # projects/ is gitignored, so this snapshot is the only thing between the user
    # and unrecoverable loss. Deliberately unlike the evaluator's swallow-all in
    # translate_commit: if any copy fails we abort having changed nothing.
    archive_info: dict = {"requested": archive, "dir": None, "manifest": None,
                          "files": 0, "total_bytes": 0,
                          "existing_archives": existing_archives}
    if archive:
        try:
            archive_info = _write_retranslate_archive(
                project_dir,
                chunk_paths=[cp for _, cp in in_scope],
                chapter_ids=chapter_ids,
                scope={"chapters": scope_label if not chunk_ids else None,
                       "chunk_ids": chunk_ids or None},
                downstream=downstream,
            )
            archive_info["requested"] = True
            archive_info["existing_archives"] = existing_archives
        except OSError as exc:
            return {
                "error": f"archive failed, nothing was cleared: {exc}",
                "archived": False,
                "cleared": [],
                "drafts_deleted": [],
                "stale_drafts": stale_drafts,
                "counts": {**counts, "chunks": 0, "drafts": 0},
            }

    # ── execute: drafts FIRST, then the chunk JSON ───────────────────────────
    # The order IS the safety argument. There is no atomic two-file write here, so
    # pick the half-done state that is survivable:
    #   drafts→chunks (this order): a crash in between leaves the chunks still
    #     translated and the drafts gone. The redo simply did not happen — prepare
    #     skips translated chunks, so nothing stale can land — and re-running
    #     `retranslate` finishes the job. Idempotent.
    #   chunks→drafts (the tempting order): a crash in between leaves cleared chunks
    #     and surviving drafts, which is EXACTLY the silent no-op documented above:
    #     fanout skips the chunk because a draft exists, commit re-lands the old prose
    #     and reports "0 failed". Recreating that landmine inside the verb built to
    #     defuse it is the one outcome this function must not have.
    drafts_deleted: list[dict] = []
    prompts_deleted = bodies_deleted = 0
    for cid in chunk_ids_in_scope:
        dp = tdir / f"{cid}.draft.txt"
        if dp.exists():
            drafts_deleted.append({"chunk_id": cid, **_file_info(dp)})
            dp.unlink(missing_ok=True)
        # prompt/body were rendered against the OLD previous-section context (and
        # possibly an older glossary/style guide); prepare rewrites both. A surviving
        # stale prompt+body pair can also reattach cache-split paths to a rescued draft
        # via _split_matches_prompt.
        pp = tdir / f"{cid}.prompt.txt"
        if pp.exists():
            pp.unlink(missing_ok=True)
            prompts_deleted += 1
        bp = tdir / f"{cid}.body.txt"
        if bp.exists():
            bp.unlink(missing_ok=True)
            bodies_deleted += 1

    for _cid, cp in in_scope:
        try:
            c = load_chunk(cp)
        except (OSError, ValueError):
            continue
        # Nothing to clear ⇒ do not rewrite the file. The preview promised exactly
        # `cleared` + `cleared_review_data`; rewriting an already-PENDING row would
        # break that promise, drop a FAILED row's last_llm_log diagnostics, and bump
        # an mtime that `status` reads as the combine_stale signal.
        if not c.has_translation and c.review_data is None:
            continue
        c.translated_text = None
        c.translated_at = None
        c.status = ChunkStatus.PENDING  # the ENUM: a bare "pending" trips a pydantic
        c.review_data = None            # serializer warning on save
        c.last_llm_log = None
        c.prompt_metadata = None
        save_chunk(c, cp)

    from src.utils.run_logger import log_run_event
    log_run_event(
        run_id=state.ensure_run_id(project_dir),
        project=project_dir.name,
        event="retranslate",
        scope=scope_label,
        chunks=len(cleared),
        chapters=len(chapter_ids),
        drafts_deleted=len(drafts_deleted),
        review_data_cleared=len(cleared_review_data),
        archived=bool(archive_info.get("dir")),
        archive_dir=archive_info.get("dir"),
    )

    return {
        "dry_run": False,
        "scope": {"chapters": scope_label if not chunk_ids else None,
                  "chunk_ids": chunk_ids or None},
        "chapters": chapter_ids,
        "cleared": cleared,
        "already_untranslated": already_untranslated,
        "unreadable": unreadable,
        "cleared_review_data": cleared_review_data,
        "stale_drafts": stale_drafts,
        "drafts_deleted": drafts_deleted,
        "prompts_deleted": prompts_deleted,
        "bodies_deleted": bodies_deleted,
        "archived": bool(archive_info.get("dir")),
        "archive": archive_info,
        "downstream": downstream,
        "warnings": warnings,
        "counts": {**counts, "drafts": len(drafts_deleted)},
        "instructions": (
            f"Cleared {len(cleared)} chunk(s); deleted {len(drafts_deleted)} draft(s). "
            f"Next: `translate-prepare` for this scope, then PROBE ONE chunk "
            f"(`translate-fanout --chunk-ids <one_id>`) and confirm it lands in `wrote`, "
            f"NOT `skipped_existing_draft`, before the full wave. Nothing under `downstream` "
            f"was mutated — those artifacts still describe the replaced text."
        ),
    }


def _downstream_report(project_dir: Path, chapter_ids: list[str]) -> dict:
    """Read-only census of artifacts that will describe replaced prose after a redo.

    Never mutates anything. ``evaluations/`` is reported with ``self_healing: True``
    because ``translate_commit`` re-runs the coded evaluators per committed chunk — the
    one downstream artifact that survives a redo consistent.
    """
    from datetime import datetime

    scope = set(chapter_ids)

    def _jsonl_rows(path: Path) -> tuple[int, int]:
        """(total rows, rows whose chapter_id is in scope)."""
        if not path.exists():
            return 0, 0
        total = in_scope = 0
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                total += 1
                try:
                    if json.loads(line).get("chapter_id") in scope:
                        in_scope += 1
                except json.JSONDecodeError:
                    continue
        except OSError:
            return total, in_scope
        return total, in_scope

    ann_path = project_dir / "annotations.jsonl"
    ann_rows, ann_in_scope = _jsonl_rows(ann_path)
    corr_path = project_dir / "corrections_applied.jsonl"
    corr_rows, corr_in_scope = _jsonl_rows(corr_path)
    retr_path = project_dir / "retranslations.jsonl"
    retr_rows, _ = _jsonl_rows(retr_path)

    reviewed_path = project_dir / "reviewed.json"
    marked: list[str] = []
    if reviewed_path.exists():
        try:
            marked = sorted(json.loads(reviewed_path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError, TypeError):
            marked = []

    epubs: list[dict] = []
    for p in sorted(project_dir.glob("*.epub")):
        try:
            st = p.stat()
        except OSError:
            continue
        epubs.append({
            "name": p.name,
            "built_at": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            "size_kb": round(st.st_size / 1024),
        })

    align_dir = project_dir / "alignments"
    aligned = sorted(ch for ch in scope if (align_dir / f"{ch}.json").exists())
    eval_dir = project_dir / "evaluations"
    n_evals = len(list(eval_dir.glob("*.json"))) if eval_dir.exists() else 0
    edits_dir = project_dir / ".chunk_edits"
    edited = sorted(ch for ch in scope if (edits_dir / ch).exists())

    return {
        "annotations": {"path": str(ann_path), "rows": ann_rows,
                        "rows_in_scope": ann_in_scope},
        "corrections_applied": {"path": str(corr_path), "rows": corr_rows,
                                "rows_in_scope": corr_in_scope},
        "reviewed": {"path": str(reviewed_path), "marked": marked,
                     "marked_in_scope": sorted(set(marked) & scope)},
        "epubs": epubs,
        "alignments": {"chapters": aligned, "count": len(aligned)},
        "evaluations": {"count": n_evals, "self_healing": True},
        "chapters_txt": {
            "chapters": sorted(ch for ch in scope
                               if (project_dir / "chapters" / f"{ch}.txt").exists()),
            "note": ("still hold the replaced translation until translate-commit "
                     "recombines each chapter as it completes"),
        },
        "chunk_edits": {"chapters": edited},
        "retranslations": {"rows": retr_rows},
    }


def _retranslate_warnings(downstream: dict, stale_drafts: list[dict],
                          cleared_review_data: list[str]) -> list[str]:
    """Human-readable warnings the skill must relay verbatim to the user."""
    out: list[str] = []
    if stale_drafts:
        out.append(
            f"{len(stale_drafts)} stale worker draft(s) are on disk. Clearing "
            f"translated_text WITHOUT deleting these is a silent no-op: translate-fanout "
            f"skips the chunk and translate-commit re-lands the OLD prose reporting success. "
            f"This command deletes them."
        )
    n_ann = downstream["annotations"]["rows_in_scope"]
    if n_ann:
        out.append(
            f"{n_ann} annotation(s) anchor to sentences in the prose being replaced. Their "
            f"es_idx is an index into the TRANSLATION, so after a redo they are MIS-anchored, "
            f"not merely stale. They are not touched — decide with the user."
        )
    n_rev = len(downstream["reviewed"]["marked_in_scope"])
    if n_rev:
        out.append(f"{n_rev} chapter(s) are marked reviewed and will still be marked "
                   f"reviewed over prose nobody has read.")
    if downstream["epubs"]:
        out.append(f"{len(downstream['epubs'])} EPUB(s) were built from the replaced text — "
                   f"rebuild with `epub` when the redo lands.")
    if downstream["alignments"]["count"]:
        out.append(f"{downstream['alignments']['count']} alignment file(s) index into the "
                   f"replaced prose — re-run `align` after the redo or the reader shows "
                   f"mismatched Spanish.")
    if cleared_review_data:
        out.append(f"{len(cleared_review_data)} chunk(s) carry in-chunk review_data, which IS "
                   f"cleared (its offsets point into the deleted prose).")
    n_txt = len(downstream["chapters_txt"]["chapters"])
    if n_txt:
        # Named here because `status` cannot name it: combine only runs on FULLY
        # translated chapters, so a chapter mid-redo is neither complete (no
        # combine_stale row) nor visibly wrong — chapters/<id>.txt still holds the
        # whole previous translation and the web reader keeps serving it. The window
        # closes when the chapter finishes re-translating and translate-commit
        # recombines it. This warning is the only place the user is told it is open.
        out.append(
            f"{n_txt} chapters/*.txt file(s) still hold the PREVIOUS translation and keep "
            f"serving it to the web reader for the whole redo. `status.combine_stale` will "
            f"NOT flag them while the chapter is partially translated (combine only runs on "
            f"complete chapters) — the window closes when translate-commit recombines each "
            f"chapter as it completes."
        )
    return out


def _write_retranslate_archive(project_dir: Path, *, chunk_paths: list[Path],
                               chapter_ids: list[str], scope: dict,
                               downstream: dict) -> dict:
    """Snapshot everything describing the current translation. Raises OSError on failure.

    Lives at ``projects/<slug>/archive/<stamp>/`` — deliberately NOT under
    ``.harness/``, which ``setup`` wipes all but ``images/`` of (``ensure_harness_dir(clean=True)``),
    and deliberately two levels deep so no existing single-level glob can see it (the
    project-root ``*.epub`` glob in ``status`` being the one that matters).
    """
    import shutil
    from datetime import datetime

    root = project_dir / "archive"
    stamp = f"retranslate_{datetime.now():%Y%m%d_%H%M%S}"
    dest = root / stamp
    suffix = 2
    while dest.exists():
        dest = root / f"{stamp}-{suffix}"
        suffix += 1
    dest.mkdir(parents=True)

    files: list[dict] = []

    def _copy(src: Path, rel: str) -> None:
        if not src.exists():
            return
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)  # copy2 preserves mtime — which era the prose is from
        st = src.stat()
        files.append({
            "src": str(src.relative_to(project_dir)),
            "archived": rel,
            "bytes": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
        })

    try:
        for cp in chunk_paths:
            _copy(cp, f"chunks/{cp.name}")
        for ch in chapter_ids:
            _copy(project_dir / "chapters" / f"{ch}.txt", f"chapters/{ch}.txt")
            _copy(project_dir / "alignments" / f"{ch}.json", f"alignments/{ch}.json")
        for p in sorted(project_dir.glob("*.epub")):
            _copy(p, f"epubs/{p.name}")
        for name in ("annotations.jsonl", "corrections_applied.jsonl", "reviewed.json"):
            _copy(project_dir / name, name)

        manifest = {
            "kind": "retranslate",
            "schema_version": 1,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "run_id": state.ensure_run_id(project_dir),
            "project": project_dir.name,
            "scope": scope,
            "chunk_ids": [cp.stem for cp in chunk_paths],
            "chapter_ids": chapter_ids,
            "counts": {
                "chunks": len(chunk_paths),
                "chapters_txt": sum(1 for f in files if f["archived"].startswith("chapters/")),
                "alignments": sum(1 for f in files if f["archived"].startswith("alignments/")),
                "epubs": sum(1 for f in files if f["archived"].startswith("epubs/")),
                "annotations_rows": downstream["annotations"]["rows"],
                "corrections_rows": downstream["corrections_applied"]["rows"],
                "reviewed_marks": len(downstream["reviewed"]["marked"]),
                "files": len(files),
                "bytes": sum(f["bytes"] for f in files),
            },
            "files": files,
            # The census in `downstream` is deliberately WIDER than this snapshot, so
            # spell out the gap here rather than only in the skill docs: this manifest
            # is what a user reads months later when deciding whether the archive is
            # enough to go back, and "copy back what you want" is a false promise for
            # anything not in `contains`.
            "contains": [
                "chunks/*.json (in scope)", "chapters/*.txt", "alignments/*.json",
                "epubs/*.epub", "annotations.jsonl", "corrections_applied.jsonl",
                "reviewed.json",
            ],
            "excludes": [
                ".chunk_edits/ (manual per-chunk edit history)",
                "retranslations.jsonl",
                "evaluations/ (self-healing — translate-commit re-runs the evaluators)",
                ".harness/ (prompts, drafts, manifest — all rebuilt by translate-prepare)",
            ],
            "restore": (
                "No restore command exists. Restoring is a manual copy back over the project of "
                "the paths in `contains` — then re-run `combine` + `align`. Anything under "
                "`excludes` is NOT in this snapshot and cannot be restored from it. See "
                ".claude/skills/translate-harness/references/retranslate.md, "
                "'Restoring from an archive'."
            ),
        }
        manifest_path = dest / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        # Partial stamp must not linger under archive/ (preview lists existing_archives).
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return {
        "requested": True,
        "dir": str(dest),
        "manifest": str(manifest_path),
        "files": len(files),
        "total_bytes": manifest["counts"]["bytes"],
    }


# ── chunk / cost / translate / epub (subprocess wrappers) ──────────────────

def _config_set_cmd(project: str, key: str, value: str) -> str:
    """The literal command an agent should run, for embedding in a hint string.

    Hints that merely name a setting cost a round trip to look up the verb; the
    friction log this exists for spent five calls establishing one knob's syntax.
    """
    return (
        f"python scripts/harness.py config-set --project {project} "
        f"--key {key} --value {value}"
    )


def chunk(
    project: str,
    *,
    size: int,
    chapters: str | None = None,
    per_chapter: bool = False,
) -> dict:
    """Chunk at ``size`` and print the cost estimate, halting before any spend.

    Wraps ``translate_book.py --start-stage chunk --cost-only`` so the run chunks
    once and then stops at the estimate (``--cost-only`` exits before a single
    chunk is translated — it physically cannot spend). ``--chapters`` scopes the
    printed estimate to those chapters (chunking itself still covers the book).

    With ``per_chapter`` set, each chapter is sized by the difficulty scorer's
    ``suggested_target_size`` (read from the cached ``difficulty.json`` the
    ``difficulty`` step wrote); ``size`` stays the fallback for any chapter not in
    the manifest. Requires a prior ``difficulty`` run — fails loudly otherwise.
    """
    project_dir = state.resolve_project_dir(project)
    cfg = state.load_config(project_dir)
    cmd = [
        "scripts/translate_book.py",
        "--project-dir", str(project_dir),
        "--start-stage", "chunk",
        "--cost-only",
        "--provider", cfg["provider"],
        "--model", cfg["model"],
        "--chunk-size", str(int(size)),
        # The overlap/combine de-dup path is known-broken (FRICTION_LOG_4 #20); the
        # harness never creates overlapping chunks. Pass 0 explicitly so this holds
        # even if the CLI default ever changes.
        "--overlap-paragraphs", "0",
        "--min-overlap-words", "0",
    ]

    if per_chapter:
        from src.difficulty_scorer import load_manifest

        manifest = load_manifest(project_dir)
        if manifest is None:
            raise FileNotFoundError(
                "per-chapter chunking needs difficulty.json - run "
                "`harness.py difficulty` first."
            )
        sizes = {
            cd.chapter_id: cd.metrics.suggested_target_size
            for cd in manifest.chapters
        }
        hdir = state.ensure_harness_dir(project_dir)
        sizes_path = Path(hdir) / "chunk_sizes.json"
        sizes_path.write_text(
            json.dumps(sizes, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        cmd += ["--chunk-sizes", str(sizes_path)]

    if chapters:
        cmd += ["--chapters", chapters]
    _append_always_include_flags(cmd, cfg)
    result = _stream_result("chunk", *_run_script(cmd))
    # This is the one beat that prints dialogue_chunk_count beside the book's own
    # setting, so it is where a prefix that will run uncached is cheapest to spot.
    # Only an explicit off can get here — auto (the default) already covers the
    # mixed case — so the hint fires exactly for books that pinned it off.
    dialogue_count = result.get("dialogue_chunk_count")
    total = result.get("total_chunks_in_scope")
    if (
        cfg.get("always_include_dialogue") is False
        and isinstance(dialogue_count, int)
        and isinstance(total, int)
        and 0 < dialogue_count < total
    ):
        result["cache_prefix_hint"] = (
            f"{dialogue_count} of {total} chunks carry dialogue but this book pins "
            "always_include_dialogue=off, so the cacheable prompt prefix diverges "
            "chunk to chunk and a headless run will not cache it. Fix with: "
            + _config_set_cmd(project_dir.name, "always_include_dialogue", "auto")
            + " — safe at any time, including after chunks are translated."
        )
    return result


def _append_always_include_flags(cmd: list[str], cfg: dict) -> None:
    """Append --always-dialogue / --always-images flags from harness config.

    Both keys are tri-state. Only an explicit True/False becomes a flag; None
    (auto, the default) is left unset so ``translate_book.py`` derives it from the
    chunks the same way ``translate_prepare`` does. Passing an explicit ``--no-``
    for auto would silently pin the estimate to a prompt nobody will send.
    """
    dialogue = cfg.get("always_include_dialogue")
    if dialogue is True:
        cmd.append("--always-dialogue")
    elif dialogue is False:
        cmd.append("--no-always-dialogue")
    images = cfg.get("always_include_image_instructions")
    if images is True:
        cmd.append("--always-images")
    elif images is False:
        cmd.append("--no-always-images")


def cost(project: str, *, chapters: str | None = None) -> dict:
    """Re-print the translation cost estimate WITHOUT spending (pure estimator)."""
    project_dir = state.resolve_project_dir(project)
    cfg = state.load_config(project_dir)
    cmd = [
        "scripts/translate_book.py",
        "--project-dir", str(project_dir),
        "--start-stage", "translate",
        "--cost-only",
        "--provider", cfg["provider"],
        "--model", cfg["model"],
    ]
    if chapters:
        cmd += ["--chapters", chapters]
    _append_always_include_flags(cmd, cfg)
    return _stream_result("cost", *_run_script(cmd))


def translate(
    project: str,
    *,
    yes: bool,
    model: str | None = None,
    provider: str | None = None,
    chapters: str | None = None,
    enable_thinking: bool | None = None,
) -> int | dict:
    """The one paid step. Fails closed without ``--yes`` (cost gate, defense-in-depth).

    ``--chapters`` (e.g. ``1-2`` / ``3,7``) translates only those chapters — the
    chapter-at-a-time workflow (translate, read, then continue). Resume is free:
    re-running skips chunks that already have a translation.
    """
    project_dir = state.resolve_project_dir(project)
    cfg = state.load_config(project_dir)
    from src.modernize.mode import is_modernize
    if is_modernize(cfg):
        # scripts/translate_book.py renders prompts/translation.txt over the raw
        # source, with the echo guard: wrong on every count for this book.
        return {"error": "a modernize book runs on the headless backend only: "
                         "`translate-prepare`, `translate-fanout`, `translate-commit`"}
    if not yes:
        print(
            "Refusing to translate without --yes. The cost estimate must be approved by the "
            "user in a SEPARATE turn first; only then re-run `translate` with --yes.",
            file=sys.stderr,
        )
        return 2
    cmd = [
        "scripts/translate_book.py",
        "--project-dir", str(project_dir),
        "--start-stage", "translate",
        "--yes",
        "--provider", provider or cfg["provider"],
        "--model", model or cfg["model"],
    ]
    if chapters:
        cmd += ["--chapters", chapters]
    # Absent (None) leaves the TRANSLATE_THINKING env default in force downstream;
    # only an explicit choice threads a flag through to translate_book.py.
    if enable_thinking is True:
        cmd.append("--thinking")
    elif enable_thinking is False:
        cmd.append("--no-thinking")
    _append_always_include_flags(cmd, cfg)
    return _stream_result("translate", *_run_script(cmd))


def epub(project: str, *, title: str | None = None, author: str | None = None, language: str | None = None,
         target: str = "kindle") -> int | dict:
    """Build the EPUB from translated chunks.

    Metadata resolves through ``src.book_metadata``: ``project.json``
    (``spanish_title``, translator, description, front matter...) first, the
    setup config's title/author only as a fallback — so a book whose Spanish
    title is set no longer ships under its English one. ``target="libre"``
    builds the free-library edition into ``libre/`` beside the Kindle one.
    """
    from src.book_metadata import load_book_metadata

    project_dir = state.resolve_project_dir(project)
    meta = load_book_metadata(project_dir)
    title = title or meta["title"]
    author = author or meta["author"]
    language = language or meta["language"]
    if not title or not author:
        print(
            "epub needs a title and author. Pass --title/--author, set spanish_title/author "
            "in project.json, or set them once via `setup --title ... --author ...`.",
            file=sys.stderr,
        )
        return 2
    return _stream_result("epub", *_run_script([
        "scripts/build_epub.py",
        str(project_dir),
        "--title", title,
        "--author", author,
        "--language", language,
        "--target", target,
    ]))


# ── footnotes (imported Gutenberg reader footnotes) ─────────────────────────

def _footnote_counts(sidecar: Path) -> dict:
    """Read footnotes.json and count total / translated / pending note bodies."""
    try:
        notes = json.loads(sidecar.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - counts are advisory, never fatal
        return {"total": 0, "translated": 0, "pending": 0}
    translated = sum(1 for n in notes if (n.get("translated_body") or "").strip())
    return {"total": len(notes), "translated": translated, "pending": len(notes) - translated}


# ── backend resolution (carry the chapter choice forward to footnotes) ──────

_BACKENDS = ("api", "subagent", "headless")


def resolve_backend(project_dir: Path, explicit: str | None = None) -> str:
    """Resolve which translation backend a step should use.

    The chapter-translation backend the user picks in Step 4/4B is recorded as a
    ``backend`` beat in ``logs/harness_runs.jsonl`` (``api`` | ``subagent`` |
    ``headless``) and optionally persisted via ``config-set`` into
    ``.harness/config.json``. Footnote translation carries that choice forward so
    the note bodies translate on the *same* backend. Resolution order:

    1. ``explicit`` (an ``--backend`` flag) when it names a known backend.
    2. The most recent ``backend`` beat for this project's current ``run_id``. A
       legacy ``subagent`` beat paired with a later ``fanout_mode: headless`` beat
       resolves to ``headless`` (headless used to be a sub-mode of subagent).
    3. The most recent ``backend`` beat for the project across any run.
    4. Persisted ``config.backend`` from ``config-set``.
    5. Config inference: persisted subagent spawn knobs (``worker_model`` /
       ``parallelism``) imply ``subagent``; otherwise ``api`` (today's default, so
       projects predating the run-log beat are unchanged).
    """
    if explicit in _BACKENDS:
        return explicit

    from src.utils.run_logger import read_run_events

    cfg = state.load_config(project_dir)
    slug = project_dir.name

    def _from_events(events: list[dict]) -> str | None:
        backend: str | None = None
        fanout_headless = False
        for rec in events:  # chronological; last write wins
            ev = rec.get("event")
            if ev == "backend" and rec.get("backend") in _BACKENDS:
                backend = rec.get("backend")
                fanout_headless = False  # a fresh backend pick resets any pairing
            elif ev == "fanout_mode":
                fanout_headless = rec.get("mode") == "headless"
        if backend == "subagent" and fanout_headless:
            return "headless"
        return backend

    run_id = cfg.get("run_id")
    if run_id:
        resolved = _from_events(read_run_events(project=slug, run_id=run_id))
        if resolved:
            return resolved
    resolved = _from_events(read_run_events(project=slug))
    if resolved:
        return resolved

    # Persisted once-per-book choice (config-set / skill router). Checked after
    # run-log beats so an in-progress run's logged pick still wins mid-session.
    if cfg.get("backend") in _BACKENDS:
        return cfg["backend"]

    if cfg.get("worker_model") or cfg.get("parallelism"):
        return "subagent"
    return "api"


# ── footnote translation: engine per backend (api / headless / subagent) ────

def _footnote_work_dir(project_dir: Path) -> Path:
    return state.harness_dir(project_dir) / "footnotes"


def _footnote_manifest_path(project_dir: Path) -> Path:
    return _footnote_work_dir(project_dir) / "manifest.json"


def _render_footnote_batches(
    project_dir: Path, *, retranslate: bool, source_language: str = "English",
) -> tuple[list[dict], dict]:
    """Render one prompt file per pending footnote batch; return ``(entries, meta)``.

    Rebuilds ``.harness/footnotes/`` from the current pending set (notes lacking a
    ``translated_body``, or every note when ``retranslate``). Stale ``batch_*``
    prompt/draft files from a prior prepare are cleared first so ``commit`` never
    reads a draft against a regrouped batch — committed notes have already left the
    pending set, so a re-prepare only ever rebuilds still-unfinished work.
    """
    from src.footnote_import import load_footnotes_sidecar
    from src.footnotes_translate_core import (
        batch_notes, build_footnotes_prompt, read_glossary_text, read_style_text,
    )

    cfg = state.load_config(project_dir)
    notes = load_footnotes_sidecar(project_dir)
    pending = [n for n in notes if retranslate or not (n.get("translated_body") or "").strip()]

    fdir = _footnote_work_dir(project_dir)
    fdir.mkdir(parents=True, exist_ok=True)
    for stale in list(fdir.glob("batch_*.prompt.txt")) + list(fdir.glob("batch_*.draft.txt")):
        try:
            stale.unlink()
        except OSError:
            pass

    glossary = read_glossary_text(project_dir)
    style = read_style_text(project_dir)
    target = cfg.get("target_language") or "Spanish"
    title = cfg.get("title") or project_dir.name

    entries: list[dict] = []
    for i, batch in enumerate(batch_notes(pending)):
        bid = f"batch_{i:02d}"
        prompt = build_footnotes_prompt(
            batch, source_language=source_language, target_language=target,
            title=title, glossary_text=glossary, style_text=style,
        )
        prompt_path = fdir / f"{bid}.prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")
        entries.append({
            "batch_id": bid,
            "prompt_path": str(prompt_path),
            "draft_path": str(fdir / f"{bid}.draft.txt"),
            "numbers": [n["number"] for n in batch],
        })

    meta = {
        "worker_model": cfg.get("worker_model") or _default_worker_model(cfg),
        "source_language": source_language,
        "target_language": target,
        "title": title,
        "total": len(notes),
        "pending": len(pending),
    }
    return entries, meta


def _write_footnote_manifest(project_dir: Path, entries: list[dict], meta: dict) -> None:
    doc = {**meta, "entries": entries}
    _footnote_manifest_path(project_dir).write_text(
        json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def footnotes_translate(
    project: str,
    *,
    yes: bool = False,
    backend: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    retranslate: bool = False,
    runner=None,
    cli: str | None = None,
    cli_bin: str | None = None,
    claude_bin: str | None = None,
    effort: str | None = None,
    cache: str | None = None,
) -> int | dict:
    """Translate the imported footnote bodies on the book's chosen backend.

    The backend is carried forward from the chapter translation (``--backend`` for an
    explicit override; otherwise resolved from the ``backend`` run-log beat):

    - **api** — the metered path. Fail closed without ``--yes`` (the cost must be
      approved by the user in a SEPARATE turn first), then shell to
      ``translate_footnotes.py`` → ``call_llm``.
    - **headless** — render batch prompts, run one headless CLI wave, and commit the
      drafts. No metered spend, so no ``--yes`` gate. ``cli`` / ``headless_cli``
      selects Claude vs Cursor.
    - **subagent** — the Task-worker path is orchestrator-driven, so this does *not*
      translate; it returns guidance to use ``footnotes translate-prepare`` → spawn
      ``translator`` subagents → ``footnotes translate-commit``.

    A clean no-op when no footnotes were imported.
    """
    project_dir = state.resolve_project_dir(project)
    sidecar = project_dir / "footnotes.json"
    if not sidecar.exists():
        return _stream_result("footnotes", 0, {
            "stage": "footnotes-translate",
            "note": "no footnotes.json — nothing to translate (import at setup with --footnotes import)",
            "total": 0, "translated": 0, "pending": 0,
        })

    resolved = resolve_backend(project_dir, backend)

    if resolved == "subagent":
        # Spawning Task workers is the orchestrator's job, not the CLI's — point the
        # agent at the prepare/commit seam instead of spending anything here.
        return _stream_result("footnotes", 0, {
            "stage": "footnotes-translate",
            "backend": "subagent",
            "action_required": "prepare-commit",
            "note": (
                "backend is subagent (Task workers): run `footnotes translate-prepare`, spawn a "
                "`translator` subagent per batch to fill each draft, then `footnotes "
                "translate-commit`. No API spend, no --yes."
            ),
            **_footnote_counts(sidecar),
        })

    if resolved == "headless":
        hres = _footnotes_headless(
            project, retranslate=retranslate, runner=runner,
            cli=cli, cli_bin=cli_bin, claude_bin=claude_bin,
            effort=effort, cache=cache,
        )
        # A hard wave failure (e.g. CLI off PATH) is a real failure, not a no-op —
        # exit non-zero so it is never mistaken for success. Partial misses stay rc 0
        # (reported under `pending` for a re-run, like the chapter fan-out).
        rc = 1 if hres.get("error") else 0
        return _stream_result("footnotes", rc, hres)

    # resolved == "api": the metered path, gated on --yes like `translate`.
    if not yes:
        print(
            "Refusing to translate footnotes without --yes. The cost must be approved by the "
            "user in a SEPARATE turn first; only then re-run `footnotes translate` with --yes.",
            file=sys.stderr,
        )
        return 2
    cfg = state.load_config(project_dir)
    cmd = [
        "scripts/translate_footnotes.py",
        "--project-dir", str(project_dir),
        "--target-lang", cfg.get("target_language") or "Spanish",
        "--title", cfg.get("title") or project_dir.name,
    ]
    if provider:
        cmd += ["--provider", provider]
    if model:
        cmd += ["--model", model]
    if retranslate:
        cmd.append("--retranslate")
    result = _stream_result("footnotes", *_run_script(cmd))
    # translate_footnotes.py emits no HARNESS_RESULT sentinel; derive counts from the sidecar.
    result["stage"] = "footnotes-translate"
    result["backend"] = "api"
    result.update(_footnote_counts(sidecar))
    return result


def footnotes_translate_prepare(project: str, *, retranslate: bool = False) -> dict:
    """Subagent path: render a prompt per pending footnote batch + a manifest (no spend).

    The Task-worker analog of ``translate-prepare`` for footnotes: the agent then spawns a
    ``translator`` subagent per ``batch_NN`` (reads ``batch_NN.prompt.txt`` → writes
    ``batch_NN.draft.txt``) and runs ``footnotes translate-commit``. A clean no-op when no
    footnotes were imported or all are already translated.
    """
    from src.modernize.mode import is_modernize

    project_dir = state.resolve_project_dir(project)
    if is_modernize(state.load_config(project_dir)):
        # The footnote prompts translate from English; a modernize book's notes
        # are already Spanish and have no modernize path yet.
        return {"command": "footnotes", "exit_code": 1,
                "stage": "footnotes-translate-prepare",
                "error": "footnotes translate is for translation books; this is a "
                         "modernize book"}
    sidecar = project_dir / "footnotes.json"
    if not sidecar.exists():
        return {"command": "footnotes", "exit_code": 0,
                "stage": "footnotes-translate-prepare",
                "note": "no footnotes.json — nothing to prepare", "entries": [],
                "total": 0, "pending": 0}
    entries, meta = _render_footnote_batches(project_dir, retranslate=retranslate)
    _write_footnote_manifest(project_dir, entries, meta)
    return {
        "command": "footnotes",
        "exit_code": 0,
        "stage": "footnotes-translate-prepare",
        "worker_model": meta["worker_model"],
        "total": meta["total"],
        "pending": meta["pending"],
        "entries": entries,
        "instructions": (
            "Spawn one `translator` subagent per entry: read `prompt_path`, write ONLY the "
            "`N| <translation>` lines to `draft_path`, reply `done <batch_id>`. Then run "
            "`footnotes translate-commit`."
            if entries else
            "Nothing to prepare — all imported footnotes are already translated."
        ),
    }


def footnotes_translate_commit(project: str) -> dict:
    """Parse the batch drafts from a footnote prepare into ``footnotes.json``.

    Reads each manifest entry's ``draft_path``, parses its ``N| translation`` lines, and
    writes the results into the note bodies. Idempotent: already-filled notes are left
    as-is, and a missing/blank draft leaves its notes ``pending`` for a re-spawn.
    """
    from src.footnote_import import (
        load_footnotes_sidecar, write_footnotes_sidecar, FootnoteRecord, footnotes_sidecar_path,
    )
    from src.footnotes_translate_core import parse_numbered_translations

    project_dir = state.resolve_project_dir(project)
    manifest_path = _footnote_manifest_path(project_dir)
    if not manifest_path.exists():
        return {"command": "footnotes", "exit_code": 1,
                "stage": "footnotes-translate-commit",
                "error": "no footnote manifest — run `footnotes translate-prepare` first",
                "committed": [], "pending": [], "failed": []}
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return {"command": "footnotes", "exit_code": 1,
                "stage": "footnotes-translate-commit",
                "error": f"manifest unreadable: {exc}",
                "committed": [], "pending": [], "failed": []}

    notes = load_footnotes_sidecar(project_dir)
    by_number = {n["number"]: n for n in notes}
    committed: list[int] = []
    pending: list[int] = []

    for entry in doc.get("entries") or []:
        numbers = entry.get("numbers") or []
        draft_path = Path(entry["draft_path"])
        text = _read_draft_text(draft_path) if draft_path.exists() else None
        if not text or not text.strip():
            pending.extend(numbers)
            continue
        translations = parse_numbered_translations(text)
        for num in numbers:
            note = by_number.get(num)
            if note is None:
                continue
            body = (translations.get(num) or "").strip()
            if body:
                note["translated_body"] = body
                committed.append(num)
            else:
                pending.append(num)

    records = [FootnoteRecord(
        number=n["number"], ref_marker=n.get("ref_marker", ""),
        source_body=n.get("source_body", ""), detected=n.get("detected", ""),
        translated_body=n.get("translated_body"),
    ) for n in notes]
    write_footnotes_sidecar(project_dir, records)
    counts = _footnote_counts(footnotes_sidecar_path(project_dir))
    return {
        "command": "footnotes",
        # A partial commit (some notes still `pending`) is not a failure — it mirrors
        # the chapter fan-out, which stays rc 0 and reports misses for a re-run. The
        # headless path re-wraps this via `_stream_result`, which overrides both keys.
        "exit_code": 0,
        "stage": "footnotes-translate-commit",
        # counts first: the per-commit `committed`/`pending` note-number lists then
        # override the count ints of the same name with the actionable detail.
        **counts,
        "committed": sorted(set(committed)),
        "pending": sorted(set(pending)),
    }


def _footnotes_headless(
    project: str, *, retranslate: bool, runner=None,
    cli: str | None = None, cli_bin: str | None = None,
    claude_bin: str | None = None,
    concurrency: int | None = None,
    effort: str | None = None,
    cache: str | None = None,
) -> dict:
    """Headless backend: render batches, run one CLI wave, commit the drafts.

    The footnote analog of ``translate-fanout``: prepare → wave → commit in one call
    (footnotes are few and short, so there is no per-wave Task orchestration). ``runner``
    is the ``run_headless_wave`` test seam.
    """
    from src.harness.headless import run_headless_wave

    project_dir = state.resolve_project_dir(project)
    cfg = state.load_config(project_dir)
    from src.harness.profile import resolve_cli
    cli_name, _cli_source = resolve_cli(cfg, override=cli)
    extra_flags, resolved_effort, _effort_source = state.resolve_headless_argv(
        cfg, command="footnotes", effort_override=effort, cli=cli_name,
    )
    requested_cache = state.resolve_prompt_cache(cfg, cache_override=cache)
    entries, meta = _render_footnote_batches(project_dir, retranslate=retranslate)
    _write_footnote_manifest(project_dir, entries, meta)

    if not entries:
        counts = _footnote_counts(project_dir / "footnotes.json")
        return {"stage": "footnotes-translate", "backend": "headless",
                "cli": cli_name,
                "note": "all imported footnotes are already translated",
                "committed": [], "pending": [], **counts}

    jobs = [{
        "id": e["batch_id"],
        "input_text": Path(e["prompt_path"]).read_text(encoding="utf-8"),
        "output_path": e["draft_path"],
    } for e in entries]

    if concurrency is None:
        try:
            concurrency = int(cfg.get("batch_size") or 3)
        except (TypeError, ValueError):
            concurrency = 3

    worker_model = meta["worker_model"]
    model_warning = _warn_cursor_claude_model(cli_name, worker_model)
    if model_warning:
        print(model_warning, file=sys.stderr)

    wave = run_headless_wave(
        jobs, model=worker_model, concurrency=concurrency,
        cli=cli_name, cli_bin=cli_bin, claude_bin=claude_bin, runner=runner,
        usage_log=state.harness_dir(project_dir) / "footnotes" / "usage.jsonl",
        extra_flags=extra_flags,
        effort=resolved_effort,
        cache=requested_cache,
    )
    # Fail fast when the CLI is missing (no jobs ran) — never silently fall back to spend.
    if "error" in wave and not wave.get("wrote") and not wave.get("failed"):
        counts = _footnote_counts(project_dir / "footnotes.json")
        out = {"stage": "footnotes-translate", "backend": "headless",
               "cli": cli_name,
               "error": wave["error"], "committed": [], "pending": [], **counts}
        if model_warning:
            out["warning"] = model_warning
        return out

    result = footnotes_translate_commit(project)
    result["stage"] = "footnotes-translate"
    result["backend"] = "headless"
    result["cli"] = cli_name
    result["wave"] = {"wrote": wave.get("wrote") or [], "failed": wave.get("failed") or []}
    if wave.get("usage"):
        result["wave"]["usage"] = wave["usage"]
    if model_warning:
        result["warning"] = model_warning
    return result


def footnotes_apply(project: str) -> int | dict:
    """Free: convert surviving ``[FOOTNOTE:N]`` tokens into reader footnotes + rebuild the EPUB.

    Runs only the ``footnotes`` pipeline stage (last in ``translate_book``'s STAGES), which
    needs the align stage to have run — un-aligned chapters are skipped. Idempotent:
    re-running re-converts (prior ``origin:"gutenberg"`` annotations are tombstoned), so it is
    safe after the API path's auto-run. A clean no-op when no footnotes were imported.
    """
    project_dir = state.resolve_project_dir(project)
    sidecar = project_dir / "footnotes.json"
    if not sidecar.exists():
        return _stream_result("footnotes", 0, {
            "stage": "footnotes-apply",
            "note": "no footnotes.json — nothing to apply",
            "footnotes_written": 0,
        })
    cfg = state.load_config(project_dir)
    result = _stream_result("footnotes", *_run_script([
        "scripts/translate_book.py",
        "--project-dir", str(project_dir),
        "--start-stage", "footnotes",
        "--project-name", cfg.get("title") or project_dir.name,
        "--author", cfg.get("author") or "Unknown",
        "--target-lang-code", cfg.get("language_code") or "es",
    ]))
    result["stage"] = "footnotes-apply"
    # The stage prints but emits no sentinel; read the checkpoint for the count + EPUB path.
    try:
        pstate = json.loads((project_dir / "pipeline_state.json").read_text(encoding="utf-8"))
        result["footnotes_written"] = pstate.get("footnotes_written", 0)
        if pstate.get("epub_path"):
            result["epub_path"] = pstate["epub_path"]
    except Exception:  # noqa: BLE001 - advisory enrichment only
        pass
    return result


def footnotes_drop(project: str) -> dict:
    """Free/local: revert an import without re-fetching — the Step 0 'drop' choice.

    Strips ``[FOOTNOTE:N]`` tokens from ``source.txt`` and every split ``chapter_*.txt``, and
    deletes ``footnotes.json``, so the rest of the pipeline runs as if footnotes were dropped
    at ingest. Reflects the drop in ``pipeline_state.json`` so ``status``/``setup`` read consistently.
    """
    from src.utils.text_utils import strip_footnote_tokens

    project_dir = state.resolve_project_dir(project)
    targets: list[Path] = []
    src = project_dir / "source.txt"
    if src.exists():
        targets.append(src)
    targets.extend(sorted((project_dir / "chapters").glob("chapter_*.txt")))

    tokens_stripped = 0
    files_cleaned = 0
    for p in targets:
        text = p.read_text(encoding="utf-8")
        if "[FOOTNOTE:" not in text:
            continue
        cleaned, placements = strip_footnote_tokens(text)
        p.write_text(cleaned, encoding="utf-8")
        tokens_stripped += len(placements)
        files_cleaned += 1

    sidecar = project_dir / "footnotes.json"
    sidecar_removed = sidecar.exists()
    if sidecar_removed:
        sidecar.unlink()

    pstate_path = project_dir / "pipeline_state.json"
    if pstate_path.exists():
        try:
            pstate = json.loads(pstate_path.read_text(encoding="utf-8"))
            pstate["footnote_count"] = 0
            pstate["footnote_mode"] = "drop"
            pstate_path.write_text(
                json.dumps(pstate, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:  # noqa: BLE001 - checkpoint hygiene only
            pass

    return {
        "command": "footnotes",
        "exit_code": 0,
        "stage": "footnotes-drop",
        "tokens_stripped": tokens_stripped,
        "files_cleaned": files_cleaned,
        "sidecar_removed": sidecar_removed,
    }


def combine(project: str, *, chapters: str | None = None) -> dict:
    """Rewrite ``chapters/<chapter_id>.txt`` from the translated chunks.

    ``projects/<slug>/chapters/<id>.txt`` is **dual-purpose**: the split step writes
    the ENGLISH section text there (``book_splitter.save_chapters_to_files``), and
    combine overwrites it with the TRANSLATION. The metered-API path reaches combine
    through ``translate_book``'s stage chain; the workers path never did (there was no
    ``combine`` command at all), so on a subagent/headless project that file kept the
    English split output — or, after a redo, the *previous* translation — forever.

    ``translate-commit`` now recombines each chapter as it completes; this command is
    the explicit repair/backfill verb: for projects translated before that landed, for
    a chapter whose recombine failed, and after any out-of-band chunk edit.

    Only **fully-translated** chapters are written (a partial chapter has nothing
    coherent to stitch) — the same rule ``stage_combine`` applies. The EPUB does not
    read these files (``build_epub_from_chunks`` recombines into a temp dir), but the
    web reader does: it re-derives paragraph breaks and ``[IMAGE:...]`` placement from
    them, so this is what keeps the reader consistent with the chunks.
    """
    project_dir = state.resolve_project_dir(project)
    chunks_dir = project_dir / "chunks"
    if not chunks_dir.exists():
        return {"error": "no chunks yet — translate first", "combined": [], "skipped": []}

    if str(state.REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(state.REPO_ROOT))
    from scripts.translate_book import discover_chapters, parse_chapter_range
    from src.corrections_apply import recombine_chapter
    from src.utils.file_io import load_chunk

    all_discovered = discover_chapters(chunks_dir)
    discovered = all_discovered
    if chapters:
        try:
            requested = parse_chapter_range(chapters)
        except (ValueError, TypeError) as exc:
            return {"error": f"invalid chapters value {chapters!r}: {exc}",
                    "combined": [], "skipped": []}
        discovered = {k: v for k, v in all_discovered.items() if k in requested}
        if not discovered:
            return {
                "combined": [],
                "skipped": [],
                "chapters": chapters,
                "available_chapters": sorted(all_discovered.keys()),
                "note": f"no matching chapters for chapters {chapters}",
            }

    combined: list[dict] = []
    skipped: list[dict] = []
    failed: list[dict] = []
    for chapter_id in sorted(discovered):
        chunk_paths = discovered[chapter_id]
        try:
            chunks = [load_chunk(cp) for cp in chunk_paths]
        except (OSError, ValueError) as exc:
            failed.append({"chapter_id": chapter_id,
                           "error": f"{type(exc).__name__}: {exc}"[:500]})
            continue
        if not all(c.has_translation for c in chunks):
            skipped.append({"chapter_id": chapter_id, "reason": "not fully translated"})
            continue
        out_path = project_dir / "chapters" / f"{chapter_id}.txt"
        previous = ""
        if out_path.exists():
            try:
                previous = out_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                previous = ""
        try:
            # Always write, even when the result is byte-identical: `status`'s
            # combine_stale signal is mtime-based, so a "skip the write when
            # unchanged" optimisation would leave the chapter flagged stale forever.
            written = recombine_chapter(project_dir, chapter_id)
        except Exception as exc:  # noqa: BLE001 - one bad chapter must not abort the batch
            failed.append({"chapter_id": chapter_id,
                           "error": f"{type(exc).__name__}: {exc}"[:500]})
            continue
        text = written.read_text(encoding="utf-8")
        combined.append({
            "chapter_id": chapter_id,
            "path": str(written),
            "chunks": len(chunk_paths),
            "words": len(text.split()),
            "chars": len(text),
            "changed": text != previous,
            "previous_bytes": len(previous.encode("utf-8")),
        })

    n_changed = sum(1 for c in combined if c["changed"])
    instructions = (
        f"Rewrote chapters/<id>.txt from the translated chunks for {len(combined)} chapter(s) "
        f"({n_changed} changed). These files now hold the TRANSLATION — the split step wrote "
        f"the English there. The EPUB builds from chunks/ and is unaffected; the web reader "
        f"reads chapters/*.txt for paragraph breaks and [IMAGE:...] placement, so this is what "
        f"makes the reader consistent."
    )
    if skipped:
        instructions += (f" Skipped {len(skipped)} chapter(s) that are not fully translated — "
                         f"finish translating them, then re-run.")
    if failed:
        instructions += f" {len(failed)} chapter(s) FAILED to combine — see `failed`."

    return {
        "combined": combined,
        "skipped": skipped,
        "failed": failed,
        "chapters_dir": str(project_dir / "chapters"),
        "counts": {
            "combined": len(combined),
            "changed": n_changed,
            "skipped": len(skipped),
            "failed": len(failed),
        },
        "instructions": instructions,
    }


def align(
    project: str,
    *,
    chapters: str | None = None,
    source_lang_code: str | None = None,
    target_lang_code: str | None = None,
    reader_host: str = "localhost",
    reader_port: int = 5000,
) -> dict:
    """Compute sentence alignments for fully-translated chapters (reader mode).

    Wraps ``align_chapter_chunks`` per chapter so a freshly-translated set becomes
    readable in the web reader with zero manual steps — the per-set finisher the
    skill runs after each ``translate-commit`` batch. ``chapters`` (e.g. ``1-2`` /
    ``3,7``; all when omitted) limits the work; a chapter that is not *fully*
    translated is skipped (so running over the whole book only aligns what is
    ready). Returns the aligned / skipped chapter lists plus a reader link to the
    first newly-aligned chapter.
    """
    project_dir = state.resolve_project_dir(project)
    cfg = state.load_config(project_dir)
    chunks_dir = project_dir / "chunks"
    if not chunks_dir.exists():
        return {"error": "no chunks yet — translate first", "aligned": [], "skipped": []}

    if str(state.REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(state.REPO_ROOT))
    from scripts.translate_book import discover_chapters, parse_chapter_range
    from src.annotations.reanchor import load_es_map, reanchor_chapter_quietly
    from src.sentence_aligner import align_chapter_chunks
    from src.utils.file_io import load_chunk

    source_lang_code = source_lang_code or cfg.get("source_language_code") or "en"
    target_lang_code = target_lang_code or cfg.get("language_code") or "es"

    all_discovered = discover_chapters(chunks_dir)
    discovered = all_discovered
    if chapters:
        try:
            requested = parse_chapter_range(chapters)
        except (ValueError, TypeError) as exc:
            return {"error": f"invalid chapters value {chapters!r}: {exc}",
                    "aligned": [], "skipped": []}
        discovered = {k: v for k, v in all_discovered.items() if k in requested}
        if not discovered:
            return {
                "aligned": [],
                "skipped": [],
                "chapters": chapters,
                "available_chapters": sorted(all_discovered.keys()),
                "note": f"no matching chapters for chapters {chapters}",
            }

    align_dir = project_dir / "alignments"
    align_dir.mkdir(exist_ok=True)
    slug = project_dir.name

    aligned: list[dict] = []
    skipped: list[dict] = []
    # Source runs the translation never covered. The aligner finds these for free
    # (src/sentence_aligner.py:_coverage_gaps). Headless/subagent paths call this
    # harness align step after each wave; the API path auto-aligns via
    # translate_book.stage_align, which re-emits the translate HARNESS_RESULT with
    # coverage_warnings so last_output.json sees them too. Flattened across
    # chapters because the agent needs to act on them, not go hunting through
    # the per-chapter lists.
    coverage_warnings: list[dict] = []
    # Surface a per-chapter aligner failure (e.g. embedding model unavailable)
    # without crashing the batch — keep the clean-JSON-on-stdout contract.
    align_error: str | None = None
    # The aligner loads an embedding model and is chatty; keep stdout clean JSON.
    with _quiet_stdout():
        for chapter_id in sorted(discovered):
            chunk_paths = discovered[chapter_id]
            chunks = [load_chunk(cp) for cp in chunk_paths]
            if not all(c.has_translation for c in chunks):
                skipped.append({"chapter_id": chapter_id, "reason": "not fully translated"})
                continue
            old_es_map = load_es_map(project_dir, chapter_id)
            try:
                result = align_chapter_chunks(
                    chunk_paths=[str(p) for p in chunk_paths],
                    project_id=slug,
                    chapter_id=chapter_id,
                    source_lang=source_lang_code,
                    target_lang=target_lang_code,
                    output_path=str(align_dir / f"{chapter_id}.json"),
                )
            except Exception as exc:  # noqa: BLE001 - report, don't crash the batch
                align_error = f"align failed at {chapter_id}: {exc}"
                skipped.append({"chapter_id": chapter_id, "reason": f"align error: {exc}"})
                break
            # A redo renumbers the chapter's sentences; reader notes follow.
            moved = reanchor_chapter_quietly(project_dir, chapter_id, old_es_map)
            gaps = result.get("gaps") or []
            aligned.append({
                "chapter_id": chapter_id,
                "es_count": result.get("es_count"),
                "high_confidence_pct": result.get("high_confidence_pct"),
                "coverage": result.get("coverage"),
                "gaps": gaps,
            })
            if moved is None:
                # Only present when it happened: the chapter is aligned, its
                # reader notes were not moved.
                aligned[-1]["reanchor_failed"] = True
            for gap in gaps:
                coverage_warnings.append({"chapter_id": chapter_id, **gap})

    reader_base = f"http://{reader_host}:{reader_port}/read/{slug}"
    first = aligned[0]["chapter_id"] if aligned else None
    instructions = (
        f"Aligned {len(aligned)} chapter(s). Ensure the reader is running "
        f"(`python web_ui/app.py`), then open reader_first."
        if aligned else
        "No chapters were aligned — translate a chapter set fully first."
    )
    if coverage_warnings:
        # Loud by design: a dropped paragraph reads perfectly in the target language,
        # so nothing downstream — not length, not paragraph counts, not
        # high_confidence_pct — will ever raise it again.
        instructions = (
            f"COVERAGE WARNING: {len(coverage_warnings)} source run(s) have no "
            "translation at all — the translator dropped prose. Report every entry in "
            "coverage_warnings (chapter, chunk, position, sentences, chars) to the user "
            "and re-translate the affected chunks before continuing. " + instructions
        )
    out = {
        "aligned": aligned,
        "skipped": skipped,
        "coverage_warnings": coverage_warnings,
        "alignments_dir": str(align_dir),
        "reader_base": reader_base,
        "reader_first": f"{reader_base}/{first}" if first else None,
        "reader_links": [f"{reader_base}/{a['chapter_id']}" for a in aligned],
        "instructions": instructions,
    }
    if align_error:
        out["error"] = align_error
    return out


def show_translation(
    project: str,
    *,
    chapters: str | None = None,
    max_chunks: int | None = None,
    include_source: bool = True,
) -> dict:
    """Read committed source+translation back out of ``chunks/*.json`` (read-only).

    The supported way to display a translation for review. Committed translations
    live in ``projects/<slug>/chunks/*.json`` under **``translated_text``** (the
    English is ``source_text``); the per-worker ``.harness/translate/*.draft.txt``
    files are consumed at ``translate-commit`` and are empty afterward, so reading
    *them* for a sample returns nothing (friction-log #7). This command returns the
    real text so the agent never reads internal files or guesses the JSON key.

    ``chapters`` (e.g. ``1-2`` / ``3,7``; all when omitted) limits the scope;
    ``max_chunks`` caps the total chunks returned so a "show me a sample" call cannot
    flood context; ``include_source=False`` drops ``source_text`` from each chunk.
    """
    project_dir = state.resolve_project_dir(project)
    chunks_dir = project_dir / "chunks"
    if not chunks_dir.exists():
        return {"error": "no chunks yet — translate first", "chapters": []}

    if str(state.REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(state.REPO_ROOT))
    from scripts.translate_book import discover_chapters, parse_chapter_range
    from src.utils.file_io import load_chunk

    all_discovered = discover_chapters(chunks_dir)
    discovered = all_discovered
    if chapters:
        try:
            requested = parse_chapter_range(chapters)
        except (ValueError, TypeError) as exc:
            return {"error": f"invalid chapters value {chapters!r}: {exc}", "chapters": []}
        discovered = {k: v for k, v in all_discovered.items() if k in requested}
        if not discovered:
            return {
                "chapters": [],
                "requested": chapters,
                "available_chapters": sorted(all_discovered.keys()),
                "note": f"no matching chapters for chapters {chapters}",
            }

    out_chapters: list[dict] = []
    shown = 0
    total = 0
    truncated = False
    for chapter_id in sorted(discovered):
        chunks = sorted((load_chunk(cp) for cp in discovered[chapter_id]),
                        key=lambda c: c.position)
        rows: list[dict] = []
        translated = 0
        for chunk in chunks:
            total += 1
            if chunk.has_translation:
                translated += 1
            if max_chunks is not None and shown >= max_chunks:
                truncated = True
                continue
            row = {
                "id": chunk.id,
                "chapter_id": chunk.chapter_id,
                "position": chunk.position,
                "status": chunk.display_status,
                "has_translation": chunk.has_translation,
                "source_words": chunk.word_count,
                "translation_words": chunk.translation_word_count,
                "translated_text": chunk.translated_text,
            }
            if include_source:
                row["source_text"] = chunk.source_text
            rows.append(row)
            shown += 1
        out_chapters.append({
            "chapter_id": chapter_id,
            "total_chunks": len(chunks),
            "translated_chunks": translated,
            "chunks": rows,
        })

    return {
        "chapters": out_chapters,
        "available_chapters": sorted(all_discovered.keys()),
        "chunks_dir": str(chunks_dir),
        "shown_chunks": shown,
        "total_chunks": total,
        "truncated": truncated,
        # Self-document the keys the friction log #7 agent had to guess.
        "fields": {"translation": "translated_text", "source": "source_text"},
    }


# ── config-set (persist once-per-book skill decisions) ──────────────────────

# Sentinel: this key accepts free text (whitespace-split into argv by
# ``state.headless_extra_flags``). Enum keys keep a frozenset of legal values.
FREE_TEXT = object()
# Sentinel: words for a person to read, never part of a command line.
PLAIN_TEXT = object()
# Sentinel: this key takes a positive whole number, stored as an int.
POSITIVE_INT = object()

# The prompt-prefix opt-ins are tri-state, not strings: the CLI takes a word and
# config.json stores the same True/False/None shape ``setup --always-dialogue``
# writes, so both entry points agree on disk. ``true``/``false`` are accepted
# alongside ``on``/``off`` because that is what an agent reads out of config.json
# and will type back.
_TRISTATE: dict[str, object] = {
    "on": True, "true": True,
    "off": False, "false": False,
    "auto": None,
}
_CONFIG_SET_COERCE: dict[str, dict[str, object]] = {
    "always_include_dialogue": _TRISTATE,
    "always_include_image_instructions": _TRISTATE,
}

_CONFIG_SET_KEYS = {
    # The book's author, for a source that did not name one. Running ``setup``
    # again for it would split again and clear the drafts.
    "author": PLAIN_TEXT,
    "backend": frozenset({"api", "subagent", "headless"}),
    "footnotes_decision": frozenset({"keep", "drop", "none"}),
    # `auto` un-pins the book back to host detection; a family name pins it, and a
    # pin always outranks detection.
    "headless_cli": frozenset(state.CLI_VALUES),
    "headless_prompt_cache": frozenset(state.CACHE_VALUES),
    "headless_extra_flags": FREE_TEXT,
    # The triage CLI and model, and whether the dashboard chains a triage wave
    # onto a deterministic run. All three are here rather than in the pass
    # because the floor a verdict is scored against is one number for the whole
    # corpus: a book that wants a different model, or the other CLI family, has
    # to say so somewhere a later reader can find.
    #
    # `triage_headless_cli` is separate from `headless_cli` on purpose — the pass
    # runs on the family its floor was calibrated on regardless of which backend
    # writes the book's prose — and `auto` here un-pins it back to that key.
    "triage_headless_cli": frozenset(state.CLI_VALUES),
    "triage_worker_model": FREE_TEXT,
    "triage_after_coded": frozenset({"on", "off"}),
    # Whether the router sends the book to the book review (judge sweep + coded
    # detectors) once after its first translate wave, and again before
    # footnotes/EPUB when new translations have landed. Both default `on` when
    # unset; see src/book_review/progress.py.
    "book_review_after_translate": frozenset({"on", "off"}),
    "book_review_canary": frozenset({"on", "off"}),
    # The review stack's own CLI, model and width: the judge sweep (book-review
    # and judge-review) and the book-review synthesis read the CLI and model
    # before the translate-side `headless_cli`; only the book-review sweep reads
    # the width. So "Cursor Grok, 5 at a time" is said once per book instead of
    # at every consent gate. See src/harness/profile.py
    # `review_pins` and src/book_review/judging.py `_width`.
    "review_headless_cli": frozenset(state.CLI_VALUES),
    "review_worker_model": FREE_TEXT,
    "review_concurrency": POSITIVE_INT,
    # The book review's findings vote: the CLI and model that vote apply /
    # abstain / dismiss on every finding (src/book_review/vote.py). Unset means
    # the pinned default there (Claude, Opus), never the review pair: the judges
    # should not grade their own findings.
    "vote_headless_cli": frozenset(state.CLI_VALUES),
    "vote_worker_model": FREE_TEXT,
    # The Codex model `image_pass.py generate` runs a job on when neither the
    # job nor `--model` names one; several comma-separated give each candidate
    # of a job a different one. Read by `src/image_pass/jobs.py`.
    "image_model": FREE_TEXT,
    # The size a picture brought in from a scan is saved at for the book
    # (`image_pass.py scans cut`): its width in pixels and its JPEG quality.
    # Default 1000 at 80; Kindle charges delivery by the megabyte. Read by
    # `src/image_pass/scans/__init__.py` `book_size`.
    "figure_max_width": POSITIVE_INT,
    "figure_quality": POSITIVE_INT,
    # Prompt-prefix opt-ins. Read at render time by ``translate_prepare`` (never
    # baked into chunks/*.json), so these stay adjustable mid-book: change one and
    # re-run ``translate-prepare`` and only the chunks that still need a
    # translation are re-rendered. Committed prose is untouched.
    **{key: frozenset(table) for key, table in _CONFIG_SET_COERCE.items()},
    # One effort key per wave type (headless_effort_judges, …_translate, …).
    **{
        state.effort_config_key(cmd): frozenset(state.EFFORT_VALUES)
        for cmd in state.COMMAND_EFFORT_DEFAULTS
    },
}


def site_export(project: str, *, site_dir: str | None = None, dry_run: bool = False) -> dict:
    """Copy ``project.json`` ``adaptations`` and ``parent_notes`` into the site repo.

    They land as ``libros/<site_slug>/adaptaciones.md`` and ``padres.md``, which
    the site's ``build.py`` renders as «Sobre esta edición» and «Lo que los padres
    deben saber». ``site_dir`` overrides the house ``site.repo_dir``. Commits and
    pushes stay in the site repo.
    """
    from src.book_metadata import export_site_texts, site_repo_dir
    from src.harness_guard import HarnessValidationError

    project_dir = state.resolve_project_dir(project)
    target = site_dir or site_repo_dir()
    if not target:
        raise HarnessValidationError(
            "no site repo: pass --site-dir, or set site.repo_dir in prompts/publish_defaults.json")
    if not Path(target).is_dir():
        raise HarnessValidationError(f"site repo not found: {target}")
    try:
        result = export_site_texts(project_dir, Path(target), dry_run=dry_run)
    except FileNotFoundError as exc:
        raise HarnessValidationError(str(exc)) from exc
    return {"project": project_dir.name, "site_dir": str(target), **result}


def config_set(project: str, *, key: str, value: str) -> dict:
    """Persist one once-per-book skill decision into ``.harness/config.json``.

    Thin wrapper over ``state.load_config`` / ``state.save_config`` so the skill
    can record ``backend``, ``footnotes_decision``, ``headless_cli``,
    ``headless_effort_<type>``, ``headless_prompt_cache``,
    ``headless_extra_flags``, and the prompt-prefix opt-ins at decision time and
    later sessions stop re-asking. Unknown keys / values fail closed with a clear
    error rather than poisoning the config.

    Keys in ``_CONFIG_SET_COERCE`` are stored as the coerced value (``on`` ->
    ``True``, ``auto`` -> ``None``) rather than the word, so the file looks the
    same whether it was written here or by ``setup``. ``save_config`` filters
    caller ``None`` out of the update, then re-merges ``DEFAULTS`` — so both
    tri-state keys land on disk as JSON ``null`` (auto), not as an absent key.
    """
    from src.harness_guard import HarnessValidationError

    if key not in _CONFIG_SET_KEYS:
        allowed = ", ".join(sorted(_CONFIG_SET_KEYS))
        raise HarnessValidationError(f"unknown config key {key!r}; allowed: {allowed}")
    allowed_values = _CONFIG_SET_KEYS[key]
    if allowed_values is FREE_TEXT:
        # Free-text guard, fails closed: ``--bare`` defeats the subscription
        # preflight (auth becomes strictly ANTHROPIC_API_KEY / apiKeyHelper).
        try:
            tokens = state.split_extra_flags(value)
        except ValueError as exc:
            raise HarnessValidationError(
                f"{key} is not parseable ({exc}); check the quoting"
            ) from None
        # Every token is appended verbatim to a child argv, and on Windows that
        # argv goes through the ``claude.CMD`` shim — i.e. ``cmd.exe``, which
        # re-parses &, |, >, ^ and %VAR% regardless of shell=False. Reject
        # anything that is not plainly a flag or a plain value.
        unsafe = state.unsafe_extra_flag_tokens(tokens)
        if unsafe:
            shown = ", ".join(repr(t) for t in unsafe)
            raise HarnessValidationError(
                f"{key} contains token(s) that are not a plain "
                f"flag or value: {shown} — these are appended to the headless "
                "CLI's argv, which on Windows is re-parsed by cmd.exe, so shell "
                "metacharacters (& | < > ^ % \") are refused"
            )
        if "--bare" in tokens:
            raise HarnessValidationError(
                f"{key} must not contain --bare "
                "(its auth is strictly ANTHROPIC_API_KEY/apiKeyHelper — "
                "OAuth and keychain are never read)"
            )
        # Effort is per wave type; a book-wide flag list cannot express that, and
        # the resolver discards any --effort found here rather than honoring it.
        # Reject loudly instead of accepting a setting that would do nothing.
        if any(t == "--effort" or t.startswith("--effort=") for t in tokens):
            keys = ", ".join(
                state.effort_config_key(cmd) for cmd in state.COMMAND_EFFORT_DEFAULTS
            )
            raise HarnessValidationError(
                f"{key} must not contain --effort (it applies to "
                f"every wave type at once); set one of: {keys} — or pass "
                "--effort on the individual fanout command for a single run"
            )
        stored: object = value
    elif allowed_values is PLAIN_TEXT:
        stored = " ".join(value.split())
        if not stored:
            raise HarnessValidationError(f"{key} must not be empty")
    elif allowed_values is POSITIVE_INT:
        try:
            stored = int(value)
        except (TypeError, ValueError):
            stored = 0
        if stored < 1:
            raise HarnessValidationError(
                f"invalid value {value!r} for {key}; a whole number of at least 1"
            )
    else:
        if value not in allowed_values:
            allowed = ", ".join(sorted(allowed_values))
            raise HarnessValidationError(
                f"invalid value {value!r} for {key}; allowed: {allowed}"
            )
        coerce = _CONFIG_SET_COERCE.get(key)
        stored = coerce[value] if coerce else value

    project_dir = state.resolve_project_dir(project)
    cfg = state.load_config(project_dir)
    cfg[key] = stored
    state.save_config(project_dir, cfg)
    return {"project": project_dir.name, "key": key, "value": stored, "config": cfg}


def defaults(project: str, *, apply: bool = False, sets: list[str] | None = None,
             reset: bool = False) -> dict:
    """Show (or, with ``apply``, pin) the operator's harness defaults on one book.

    Without ``apply`` nothing is written: the payload is the decision sheet the
    skill prints at Gate 0 (references/defaults.md), with ``sets`` already folded
    in so the operator sees what an ``--apply`` with the same flags would pin.
    With ``apply`` the pinned values are written through the book's ordinary
    config keys and the merged result is stored as ``defaults_applied``.
    """
    from src.harness import defaults as hdefaults
    from src.harness_guard import HarnessValidationError

    project_dir = state.resolve_project_dir(project)
    try:
        if apply:
            out = hdefaults.apply(project_dir, sets=sets, reset=reset)
        else:
            out = hdefaults.preview(project_dir, sets=sets, reset=reset)
    except hdefaults.DefaultsError as exc:
        raise HarnessValidationError(str(exc)) from None
    out = {"project": project_dir.name, **out}
    out["instructions"] = (
        "Pinned on this book; status.defaults now reads the snapshot." if apply else
        "Print `sheet` at Gate 0 with setup's own questions and END the turn. On the "
        "user's reply run `defaults --apply` with a `--set section.key=value` per change."
    )
    return out


def _parse_captions_tiers(raw: str | None) -> set:
    """Parse ``--accept-tiers A,B,C`` into a validated tier set."""
    from src import captions as captions_mod
    from src.harness_guard import HarnessValidationError

    if raw is None:
        return set(captions_mod.AUTO_TIERS)
    tiers = set()
    for part in re.split(r"[,\s]+", raw.strip()):
        if not part:
            continue
        tier = part.upper()
        if tier not in captions_mod.TIERS:
            raise HarnessValidationError(
                f"unknown caption tier {part!r}; allowed: {', '.join(captions_mod.TIERS)}"
            )
        tiers.add(tier)
    return tiers


def _parse_captions_indices(raw: str | None, valid: set, *, flag: str) -> set:
    """Parse ``--accept 3,7`` / ``--reject 61`` into a validated index set."""
    from src.harness_guard import HarnessValidationError

    if not raw:
        return set()
    out = set()
    for part in re.split(r"[,\s]+", raw.strip()):
        if not part:
            continue
        if not part.isdigit():
            raise HarnessValidationError(f"{flag} takes candidate numbers; got {part!r}")
        n = int(part)
        if n not in valid:
            raise HarnessValidationError(
                f"{flag}: no candidate #{n} in this scan (run --dry-run to list them)"
            )
        out.add(n)
    return out


def captions(
    project: str,
    *,
    accept_tiers: str | None = None,
    accept: str | None = None,
    reject: str | None = None,
    apply: bool = False,
) -> dict:
    """Find unmarked image captions and, with ``apply``, mark them in place.

    Books ingested before caption support carry the caption as an ordinary
    paragraph under its image. This scans for those, sorts them into confidence
    tiers, and writes ``[CAPTION]`` into ``source.txt`` and ``chunks/*.json``
    for the accepted ones. See :mod:`src.captions` for the tier definitions and
    why ``chapters/*.txt`` is never written.

    Dry-run by default: ``apply=False`` reports what would change and touches
    nothing.
    """
    from src import captions as captions_mod

    project_dir = state.resolve_project_dir(project)
    found = captions_mod.scan_project(project_dir)
    valid = {c.index for c in found}

    tiers = _parse_captions_tiers(accept_tiers)
    accept_idx = _parse_captions_indices(accept, valid, flag="--accept")
    reject_idx = _parse_captions_indices(reject, valid, flag="--reject")
    selected = captions_mod.select(
        found, accept_tiers=tiers, accept=accept_idx, reject=reject_idx
    )

    result = {
        "project": project_dir.name,
        "applied": bool(apply),
        "total_candidates": len(found),
        "tier_counts": captions_mod.tier_counts(found),
        "accept_tiers": sorted(tiers),
        "selected": len(selected),
        "candidates": [c.to_dict() for c in found],
        "selected_indices": [c.index for c in selected],
    }

    if apply:
        result["report"] = captions_mod.apply_marks(project_dir, selected)
        result["next_steps"] = [
            "chapters/*.txt is now stale -- re-run combine to regenerate it",
            "rebuild the EPUB to pick up the new <figure>/<figcaption> markup",
        ]
    else:
        result["next_steps"] = [
            "re-run with --apply to write the markers",
        ]
    return result


def quotes(
    project: str,
    *,
    match: list[str] | None = None,
    accept: str | None = None,
    reject: str | None = None,
    apply: bool = False,
) -> dict:
    """Find set-off passages in ``source.txt`` and, with ``apply``, mark them
    ``[QUOTE]``. Pre-translation only; see :mod:`src.quotes`.

    Candidates are indented blocks plus blocks containing a ``--match``
    phrase. Nothing is selected unless named: ``--accept all`` or numbers,
    less ``--reject``. Dry-run by default.
    """
    from src import quotes as quotes_mod
    from src.harness_guard import HarnessValidationError

    project_dir = state.resolve_project_dir(project)
    if not (project_dir / "source.txt").exists():
        raise HarnessValidationError(
            f"{project_dir.name}: no source.txt to scan (run setup first)"
        )
    found = quotes_mod.scan_project(project_dir, match or [])
    valid = {c.index for c in found}
    if accept and accept.strip().lower() == "all":
        accept_idx = set(valid)
    else:
        accept_idx = _parse_captions_indices(accept, valid, flag="--accept")
    reject_idx = _parse_captions_indices(reject, valid, flag="--reject")
    selected = [c for c in found if c.index in accept_idx and c.index not in reject_idx]
    done = quotes_mod.translated_chunks(project_dir)

    result = {
        "project": project_dir.name,
        "applied": bool(apply),
        "total_candidates": len(found),
        "passages": len({c.passage for c in found}),
        "selected": len(selected),
        "selected_indices": [c.index for c in selected],
        "candidates": [c.to_dict() for c in found],
        "translated_chunks": len(done),
    }
    if apply:
        if not selected:
            raise HarnessValidationError(
                "nothing selected: pass --accept all or --accept 1,2 (see the dry run)"
            )
        try:
            result["report"] = quotes_mod.apply_marks(project_dir, selected)
        except ValueError as e:
            raise HarnessValidationError(str(e)) from e
        result["next_steps"] = [
            "re-run setup so chapters/ and chunks/ are rebuilt from the marked "
            "source.txt (pass the same --chapter-pattern flags as the first run, "
            "but NOT --url/--epub: those re-fetch source.txt and erase the marks)",
        ]
    else:
        result["next_steps"] = (
            [f"refused on --apply: {len(done)} chunk(s) already translated"]
            if done else
            ["re-run with --accept all|N,M --apply to write the markers"]
        )
    return result


def _footnotes_applied(project_dir: Path) -> bool:
    """True once the footnotes stage has written reader notes into the book.

    Keys off ``pipeline_state.json``'s ``footnotes_written`` (set by the footnotes
    stage in ``translate_book.py``), the one signal that survives ``footnotes_apply``
    — the sidecar ``footnotes.json`` is intentionally *not* deleted on apply, so the
    router needs this to know the notes are done rather than merely present.
    """
    pstate = project_dir / "pipeline_state.json"
    if not pstate.exists():
        return False
    try:
        data = json.loads(pstate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return data.get("footnotes_written", 0) > 0


def _suggested_reference(
    project_dir: Path,
    cfg: dict,
    artifacts: dict,
    stage: str,
    epubs: list,
    combine_stale: list[str] | None = None,
) -> str:
    """Map status signals → the translate-harness reference file to load next."""
    if not (project_dir / "project.json").exists() and not artifacts.get("source"):
        return "references/setup.md"
    if not artifacts.get("style_guide"):
        # The address-map beat runs BEFORE the style guide (it feeds the guide its
        # forms-of-address summary), so it is only routed to inside this window.
        # Keeping it nested means a mid-flight project that already has a style
        # guide but no map is never re-routed backwards — it keeps its old path.
        if not artifacts.get("address_map") and not cfg.get("address_map_decision"):
            return "references/address-map.md"
        return "references/style-guide.md"
    if not artifacts.get("glossary"):
        return "references/glossary.md"
    if stage == "pre-chunk" or not artifacts.get("chunks"):
        return "references/chunk.md"

    backend = cfg.get("backend")
    footnotes_decision = cfg.get("footnotes_decision")
    has_footnotes = (project_dir / "footnotes.json").exists()

    # SKILL.md router: non-empty combine_stale → epub.md with no stage gate.
    # chapters/*.txt is what combine / the reader / footnotes / reviews consume; repairing
    # drift first is the difference between applying work to current prose vs the previous
    # translation. Check before the partial translate branch — otherwise a mid-book project
    # with completed-but-stale chapters keeps routing to translate-workers/api.
    if combine_stale:
        return "references/epub.md"

    from src.book_review import progress as review_progress

    if stage in ("untranslated", "partial"):
        if stage == "partial" and review_progress.due(project_dir, cfg, stage):
            return "references/book-review.md"
        if backend == "api":
            return "references/translate-api.md"
        # workers path, or backend not yet chosen (choice lives in translate-workers)
        return "references/translate-workers.md"

    if stage == "fully-translated":
        if review_progress.due(project_dir, cfg, stage):
            return "references/book-review.md"
        if (
            has_footnotes
            and footnotes_decision not in ("drop", "none")
            and not _footnotes_applied(project_dir)
        ):
            return "references/footnotes.md"
        if not epubs:
            return "references/epub.md"
        return "references/reviews.md"

    return "references/reviews.md"


# ── status (resume at a glance) ─────────────────────────────────────────────

def _defaults_block(cfg: dict, *, started: bool = False) -> dict:
    from src.harness.defaults import status_block

    return status_block(cfg, started=started)


def status(project: str) -> dict:
    """Report a project's pipeline progress at a glance (read-only; no spend).

    Answers "where is this project and what's left?" on a RESUME without hand-rolling
    a loop over ``chunks/*.json`` (friction-log #11). Reports which pipeline artifacts
    exist, per-chapter translated-vs-pending counts (via ``chunk.has_translation``),
    the saved spawn plan, and whether the book is single-chunk-per-chapter (so the
    spawn-mode choice is moot). ``stage`` is the one-word summary the agent leads with.
    Also echoes ``backend`` / ``footnotes_decision`` / ``headless_cli`` /
    ``headless_effort`` and a ``suggested_reference`` so the skill router does not
    re-derive the mapping in prose.
    """
    project_dir = state.resolve_project_dir(project)
    cfg = state.load_config(project_dir)

    artifacts = {
        "source": (project_dir / "source.txt").exists(),
        "chapters": (project_dir / "chapters").exists(),
        "style_guide": (project_dir / "style.json").exists(),
        "glossary": (project_dir / "glossary.json").exists(),
        "address_map": (project_dir / "address_map.json").exists(),
        "difficulty": (project_dir / "difficulty.json").exists(),
        "chunks": (project_dir / "chunks").exists(),
    }
    epubs = sorted(p.name for p in project_dir.glob("*.epub"))
    spawn_plan, _ = _spawn_plan_from_cfg(cfg)
    backend = cfg.get("backend")
    footnotes_decision = cfg.get("footnotes_decision")
    # Resolve effort per wave type so a book carrying --effort medium is not
    # indistinguishable from one that isn't (status is what the skill router runs).
    from src.harness.profile import resolve_cli, resolve_profile
    resolved_cli, resolved_cli_source = resolve_cli(cfg)
    effort_config: dict[str, str] = {}
    effort_resolved: dict[str, str | None] = {}
    for cmd_name in state.COMMAND_EFFORT_DEFAULTS:
        _argv, level, _src = state.resolve_headless_argv(
            cfg, command=cmd_name, cli=resolved_cli
        )
        effort_resolved[cmd_name] = level
        raw = cfg.get(state.effort_config_key(cmd_name))
        effort_config[cmd_name] = raw if isinstance(raw, str) else "auto"
    _effort_in_flags, residual_flags = state._split_effort_from_flags(
        state.headless_extra_flags(cfg)
    )
    base = {
        "project": project_dir.name,
        "artifacts": artifacts,
        "epubs": epubs,
        "spawn_plan": spawn_plan,
        "worker_model": cfg.get("worker_model") or _default_worker_model(cfg),
        "run_id": cfg.get("run_id"),
        "backend": backend,
        "footnotes_decision": footnotes_decision,
        "address_map_decision": cfg.get("address_map_decision"),
        # The launcher family that would actually run, never the `auto` sentinel;
        # `headless_cli_config` carries the raw value so "pinned to claude" and
        # "unpinned, and the host happens to be Claude Code" stay distinguishable.
        "headless_cli": resolved_cli,
        "headless_cli_config": cfg.get("headless_cli") or "auto",
        "headless_cli_source": resolved_cli_source,
        "headless_effort": {
            "config": effort_config,
            "resolved": effort_resolved,
            "extra_flags": residual_flags,
        },
        # With the book's own pin, so this block and `worker_model` above cannot
        # disagree: resolved bare, it reported the family default (`sonnet`,
        # `default:claude`) beside a book pinned to `claude-sonnet-5-5`.
        "headless_profile": resolve_profile(
            project_dir,
            command="translate",
            worker_model=cfg.get("worker_model") or None,
            worker_model_source="config",
            cfg=cfg,
        ).to_payload(),
        "headless_prompt_cache": cfg.get("headless_prompt_cache") or "auto",
        # How much of the run proceeds unasked (src/harness/defaults.py): the
        # book's `defaults_applied` snapshot, else the operator's defaults file.
        "defaults": _defaults_block(cfg),
        # Raw tri-state values (null = auto). Without these the only way to learn
        # which prefix mode a book is in was to re-run setup or read config.json.
        "prompt_prefix": {
            "always_include_dialogue": cfg.get("always_include_dialogue"),
            "always_include_image_instructions": cfg.get(
                "always_include_image_instructions"
            ),
        },
    }

    chunks_dir = project_dir / "chunks"
    if not chunks_dir.exists():
        stage = "pre-chunk"
        return {
            **base,
            "stage": stage,
            "spawn_mode_moot": None,
            "totals": {},
            "pending_chapters": [],
            "combine_stale": [],
            "chapters": [],
            "next": "no chunks yet — run `difficulty` then `chunk` before translating.",
            "suggested_reference": _suggested_reference(
                project_dir, cfg, artifacts, stage, epubs
            ),
        }

    if str(state.REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(state.REPO_ROOT))
    from scripts.translate_book import discover_chapters
    from src.utils.file_io import load_chunk

    discovered = discover_chapters(chunks_dir)
    chapters_out: list[dict] = []
    total_chunks = translated_chunks = 0
    max_per_chapter = 0
    pending_chapters: list[str] = []
    # Fully-translated chapters whose chapters/<id>.txt is missing or older than its
    # chunks. That file always LOOKS fine (plausible prose — either the English split
    # output or a previous translation), so nothing else surfaces the drift; the web
    # reader silently mis-derives paragraph breaks and image placement from it.
    # Kept as a top-level list rather than two booleans per chapter row: the per-chapter
    # array is already the bulkiest part of this output on a long book.
    combine_stale: list[str] = []
    for chapter_id in sorted(discovered):
        cps = discovered[chapter_id]
        max_per_chapter = max(max_per_chapter, len(cps))
        n_trans = sum(1 for cp in cps if load_chunk(cp).has_translation)
        total_chunks += len(cps)
        translated_chunks += n_trans
        complete = n_trans == len(cps)
        if not complete:
            pending_chapters.append(chapter_id)
        else:
            # Only complete chapters are eligible — `combine` refuses partial ones.
            ch_txt = project_dir / "chapters" / f"{chapter_id}.txt"
            try:
                stale = (not ch_txt.exists()) or (
                    ch_txt.stat().st_mtime < max(cp.stat().st_mtime for cp in cps)
                )
            except OSError:
                stale = True  # unreadable ⇒ assume stale; never crash status
            if stale:
                combine_stale.append(chapter_id)
        chapters_out.append({
            "chapter_id": chapter_id,
            "chunks": len(cps),
            "translated": n_trans,
            "complete": complete,
        })

    if translated_chunks:
        # Gate 0 is not owed mid-book: --apply would re-pin backend and model.
        base["defaults"] = _defaults_block(cfg, started=True)

    if total_chunks == 0:
        stage = "pre-chunk"
    elif translated_chunks == 0:
        stage = "untranslated"
    elif translated_chunks < total_chunks:
        stage = "partial"
    else:
        stage = "fully-translated"

    if stage == "fully-translated":
        nxt = "all chunks translated — run `epub` to (re)build the book."
        if combine_stale:
            nxt = (
                f"chapters/*.txt is stale for {len(combine_stale)} chapter(s) — run `combine` "
                f"(the web reader reads that file for paragraph breaks and image placement); "
                f"then " + nxt
            )
    elif stage in ("untranslated", "partial"):
        nxt = ("run `translate-prepare` (optionally --chapters) to render prompts for "
               "the pending chunks, then Task-spawn or `translate-fanout`, then "
               "`translate-commit`.")
        # A partial book still has fully-translated chapters, and a mid-book redo puts
        # the book BACK into `partial` — so this is exactly when stale chapters/*.txt
        # is most likely and least visible. Reporting it only in the fully-translated
        # branch hides it for the whole re-translation window.
        if combine_stale:
            nxt += (
                f" Separately: chapters/*.txt is stale for {len(combine_stale)} "
                f"already-complete chapter(s) (`combine_stale`) — run "
                f"`combine --chapters <ids>`; the web reader reads that file for "
                f"paragraph breaks and image placement."
            )
    else:
        nxt = "no chunks yet — run `difficulty` then `chunk` before translating."

    return {
        **base,
        "stage": stage,
        "spawn_mode_moot": (max_per_chapter <= 1) if total_chunks else None,
        "totals": {
            "chapters": len(discovered),
            "complete_chapters": sum(1 for c in chapters_out if c["complete"]),
            "total_chunks": total_chunks,
            "translated_chunks": translated_chunks,
            "pending_chunks": total_chunks - translated_chunks,
            "combine_stale_chapters": len(combine_stale),
        },
        "pending_chapters": pending_chapters,
        "combine_stale": combine_stale,
        "chapters": chapters_out,
        "next": nxt,
        "book_review": _book_review_summary(project_dir, cfg, stage),
        "suggested_reference": _suggested_reference(
            project_dir, cfg, artifacts, stage, epubs, combine_stale
        ),
    }


def _book_review_summary(project_dir: Path, cfg: dict, stage: str) -> dict:
    """``status``'s ``book_review`` block: whether a review is due, and the last one."""
    from src.book_review import progress as review_progress

    return review_progress.summary(project_dir, cfg, stage)


# ── run log (qualitative beats the CLI can't see) ───────────────────────────

def log_event(project: str, *, event: str, data: str | None = None) -> dict:
    """Append a quality/friction beat to the central run log.

    The automatic per-command timeline (harness.py) covers durations and
    outcomes, but the conversational beats — approve-vs-reject, the chosen
    backend / spawn mode, worker re-spawns — live only in the chat. This is how
    the agent records them: ``event`` names the beat and ``data`` is a JSON
    object of fields merged into the logged record. Stamped with the project's
    current ``run_id`` so it groups with the rest of the run.
    """
    project_dir = state.resolve_project_dir(project)
    fields: dict = {}
    if data:
        parsed = json.loads(data)  # bad JSON -> ValueError -> CLI re-run message
        if not isinstance(parsed, dict):
            raise ValueError("--data must be a JSON object, e.g. '{\"beat\":\"glossary\"}'")
        fields = parsed

    run_id = state.ensure_run_id(project_dir)

    from src.utils.run_logger import log_run_event

    log_run_event(run_id=run_id, project=project_dir.name, event=event, **fields)
    return {"logged": True, "run_id": run_id, "event": event, "fields": fields}


def runs(project: str, *, run_id: str | None = None) -> dict:
    """Summarize one harness run from ``logs/harness_runs.jsonl`` (read-only).

    ``log_event`` / the automatic per-command timeline write the run log but nothing
    read it back. This turns it into a compact retro for a single run: the command
    timeline (with durations + outcomes), the qualitative beats (approval / backend /
    spawn_mode / respawn), and outcome tallies. Defaults to the project's MOST RECENT
    run; pass ``run_id`` for a specific one. ``available_run_ids`` lists the rest.
    """
    from collections import Counter

    project_dir = state.resolve_project_dir(project)
    slug = project_dir.name

    from src.utils.run_logger import read_run_events

    all_events = read_run_events(project=slug)
    available = sorted({e.get("run_id") for e in all_events if e.get("run_id")})
    if not all_events:
        return {"project": slug, "run_id": None, "available_run_ids": [],
                "note": "no run-log events for this project yet"}

    if run_id is None:
        run_id = all_events[-1].get("run_id")  # latest event's run = most recent run
    run_events = [e for e in all_events if e.get("run_id") == run_id]

    commands = [e for e in run_events if e.get("event") == "command"]
    beats = [e for e in run_events if e.get("event") != "command"]

    timeline = [
        {"cmd": e.get("cmd"), "status": e.get("status"),
         "dur_s": e.get("dur_s"), "ts": e.get("ts")}
        for e in commands
    ]
    # Beats keep their own fields, minus the keys already on every record.
    beat_summary = [
        {k: v for k, v in e.items() if k not in ("run_id", "project")}
        for e in beats
    ]

    return {
        "project": slug,
        "run_id": run_id,
        "available_run_ids": available,
        "command_count": len(commands),
        "beat_count": len(beats),
        "total_command_seconds": round(
            sum(e.get("dur_s") or 0 for e in commands), 3
        ),
        "status_counts": dict(Counter(e.get("status", "?") for e in commands)),
        "timeline": timeline,
        "beats": beat_summary,
    }


def _modernize_project(project: str) -> tuple[Path, dict | None]:
    project_dir = state.resolve_project_dir(project)
    from src.modernize.mode import is_modernize
    if not is_modernize(state.load_config(project_dir)):
        return project_dir, {"status": "error",
                             "error": "archaisms is for modernize books (setup --task modernize)"}
    return project_dir, None


def archaisms_prepare(project: str, *, chapters: str | None = None,
                      worker_model: str | None = None, cli: str | None = None) -> dict:
    """Modernize books: one job per chunk with guided archaism occurrences (no spend)."""
    from scripts.translate_book import parse_chapter_range
    from src.modernize import guided

    project_dir, err = _modernize_project(project)
    if err:
        return err
    wanted = None
    if chapters:
        wanted = {int(c.split("_")[1]) for c in parse_chapter_range(chapters)}
    return guided.prepare(project_dir, chapters=wanted, worker_model=worker_model, cli=cli)


def archaisms_fanout(project: str, *, concurrency: int | None = None,
                     effort: str | None = None) -> dict:
    """Run the prepared archaism jobs as one headless wave."""
    from src.modernize import guided

    project_dir, err = _modernize_project(project)
    if err:
        return err
    return guided.fanout(project_dir, concurrency=concurrency, effort=effort)


def archaisms_apply(project: str, *, no_realign: bool = False) -> dict:
    """Check the answers, apply the replacements, record every decision, realign."""
    from src.modernize import guided

    project_dir, err = _modernize_project(project)
    if err:
        return err
    return guided.apply(project_dir, no_realign=no_realign)


# ── sentence-edit / chunk-edit (hand fixes, as the web UI lands them) ─────────


def _read_edits_file(path: str) -> tuple[object, dict | None]:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, {"status": "error", "error": f"no such file: {path}"}
    except (OSError, ValueError) as exc:
        return None, {"status": "error", "error": f"cannot read {path} as JSON: {exc}"}


def sentence_edit(
    project: str,
    *,
    file: str | None = None,
    chapter: str | None = None,
    find: str | None = None,
    replace: str | None = None,
    es_idx: int | None = None,
    new: str | None = None,
    dry_run: bool = False,
    include_pending: bool = False,
    reader_host: str = "localhost",
    reader_port: int = 5000,
) -> dict:
    """Edit sentences as the reader's Save + Apply corrections does (see src/harness/text_edit.py)."""
    from src.harness import text_edit

    project_dir = state.resolve_project_dir(project)
    inline = any(v is not None for v in (chapter, find, replace, es_idx, new))
    if bool(file) == inline:
        return {"status": "error",
                "error": "give --file <edits.json>, or one inline edit (--chapter with "
                         "--find/--replace or --es-idx/--new), not both"}
    if file:
        edits, err = _read_edits_file(file)
        if err:
            return err
        if isinstance(edits, dict) and isinstance(edits.get("edits"), list):
            edits = edits["edits"]
    else:
        edit: dict = {"chapter": chapter}
        if find is not None or replace is not None:
            edit.update(find=find, replace=replace)
        if new is not None:
            edit["new"] = new
        if es_idx is not None:
            edit["es_idx"] = es_idx
        edits = [edit]
    return text_edit.sentence_edit(
        project_dir, edits, dry_run=dry_run, include_pending=include_pending,
        reader_host=reader_host, reader_port=reader_port,
    )


def figures(
    project: str,
    *,
    action: str,
    plates: str | None = None,
    file: str | None = None,
    ids: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Pictures with captions added to a book after its text (see src/figures.py)."""
    from src import figures as fig

    project_dir = state.resolve_project_dir(project)
    id_list = [i.strip() for i in ids.split(",") if i.strip()] if ids else None
    if action == "import":
        result = fig.import_figures(project_dir, Path(plates))
        result["instructions"] = (
            "Draft captions_es (and alt_es) for every figure with the book's glossary names, "
            "write them with `figures set --file`, then show the user the board at "
            f"/image-pass/{project_dir.name}#type=new&ws=scans to check places and approve.")
        return result
    if action == "set":
        edits, err = _read_edits_file(file)
        if err:
            return err
        if isinstance(edits, dict):
            edits = edits.get("figures") or []
        return fig.set_fields(project_dir, edits)
    if action == "apply":
        return fig.apply(project_dir, id_list, dry_run=dry_run)
    if action == "remove":
        return fig.remove(project_dir, id_list or [], dry_run=dry_run)
    if action == "status":
        return fig.status(project_dir)
    return {"status": "error", "error": f"unknown figures action: {action}"}


def chunk_edit(
    project: str,
    *,
    chunk_id: str,
    file: str | None = None,
    find: str | None = None,
    replace: str | None = None,
    dry_run: bool = False,
    purge_pending: bool = False,
    reader_host: str = "localhost",
    reader_port: int = 5000,
) -> dict:
    """Replace spans of one chunk as the chunk editor does (see src/harness/text_edit.py)."""
    from src.harness import text_edit

    project_dir = state.resolve_project_dir(project)
    inline = find is not None or replace is not None
    if bool(file) == inline:
        return {"status": "error",
                "error": "give --file <spans.json>, or one inline span (--find and --replace), "
                         "not both"}
    finding = reason = None
    if file:
        spans, err = _read_edits_file(file)
        if err:
            return err
        if isinstance(spans, dict):
            finding, reason = spans.get("finding"), spans.get("reason")
            spans = spans.get("spans")
    else:
        spans = [{"find": find, "replace": replace}]
    return text_edit.chunk_edit(
        project_dir, chunk_id, spans, dry_run=dry_run, purge_pending=purge_pending,
        finding=finding, reason=reason, reader_host=reader_host, reader_port=reader_port,
    )


# ── output schemas (self-documenting last_output.json) ────────────────────────
#
# Friction-log #19: the JSON each command writes to ``.harness/last_output.json``
# had undocumented keys, so the agent guessed wrong field names and burned
# round-trips introspecting with ``python -c``. ``harness.py`` stamps the matching
# entry below into every artifact under ``_schema`` (and into the printed JSON), so
# the keys are self-describing at the point of use. Keep this in sync with the
# return dicts above; ``tests/test_harness_pipeline.py`` guards the core commands.
#
# Each value maps a top-level result key to a one-line description; nested shapes
# are noted inline in the description text. Commands with sub-actions are keyed
# ``"<command> <action>"`` (e.g. ``"glossary commit"``).
OUTPUT_SCHEMAS: dict[str, dict[str, str]] = {
    "setup": {
        "project_dir": "absolute path to the project directory",
        "config": "persisted config dict (target_language, locale, provider, model, title, author, language_code, always_include_dialogue, always_include_image_instructions)",
        "chapters": "list of written chapter file stems (e.g. 'chapter_01')",
        "chapter_count": "number of sections written to chapters/",
        "pattern_used": "the chapter pattern the split actually ran on (an 'auto' request is resolved to a concrete pattern here); 'headings' means it anchored on the book's own HTML heading outline",
        "dropped": "list of {label, reason} for every section detected but not written. reason is 'boilerplate' (Contents, Title Page, ...), 'too_short' (below min_chapter_size, with chars), 'empty', 'unparsable_number', or 'before_first_heading' (text above the first section, with chars and words). A 'too_short' row is informational, not an error",
        "heading_outline": "{selected, reason, levels, unlocated, applied} when the project has a headings.json sidecar, else null. applied says whether the split actually anchored on the outline. levels maps h1..h6 to {n, median_chars, tiny, skew} — the table to read when the split picked the wrong level, then re-run with --heading-level",
        "ledger": "{outline_headings, chapter_level, chapter_level_headings, sections, dropped, unlocated} — at-a-glance accounting of what became of each heading. A gap between chapter_level_headings and sections is a prompt to read `dropped`, not an error (merged numeral+title headings consume two)",
        "footnotes_detected": "count of Gutenberg footnotes found at ingest (0 if none, or on the local source.txt path which skips detection)",
        "footnotes_mode": "how footnotes were handled: 'import' (default; kept as [FOOTNOTE:N] tokens + footnotes.json) or 'drop'; null when none detected. On 'import' with footnotes_detected>0, prompt keep/drop and run `footnotes drop` to discard",
        "source_format": "'epub' (--epub), 'gutenberg' (--url), 'ocr' (--ocr), or null when an existing source.txt was used",
        "epub_dropped_docs": "--epub only: list of {doc, reason} for publisher/edition documents left out (cover, title page, copyright, TOC, ...). Relay it; re-run setup with --keep-doc DOC to restore a wrongly dropped page (--drop-doc for the reverse). Full record in ingest_report.json. Empty on other paths",
        "ocr_source": "--ocr only: {folder, archive_id, source_sha256, built} of the library text that was copied; null on other paths",
        "reviews": "--ocr only: list of {file, matches_source} for the content reviews copied into the project. Show the user their Cut/rewrite items before drafting. matches_source false means the review read an earlier build, so find its passages by their quotes, not their line numbers; null means it records no hash",
        "source_words": "word count of the ingested source (null on the no-URL path)",
        "suggested_pattern": "best-fit chapter pattern detected from the text (or the HTML on the URL path); compare to pattern_used to catch a wrong pick",
        "chapter_report": "per-chapter {number, heading, words, chunks} report; now populated on the local source.txt path too",
        "warnings": "advisory strings when the split looks wrong (e.g. 1 chapter for a large source); empty when clean",
        "chunks_dir_exists": "whether chunks/ exists yet (expected False right after setup)",
        "groups": "{path, available: [{id, kind, about, members}], joined: [ids]}. When available is non-empty and joined is empty, ask whether the book joins one (a series shares characters; a domain shares vocabulary), then `group join`",
        "next": "the next command to run",
    },
    "ocr-find": {
        "query": "the words searched for",
        "library": "the ocr_texts folder searched",
        "total": "how many books match (matches lists at most 20)",
        "matches": "list of {folder, title, author, archive_id, has_text, projects, words, built, has_headings, images, reviews, readiness, warnings}. Pass `folder` to `setup --ocr`. projects: translation projects this book may already have. The keys from words on are present only when has_text. readiness holds the OCR project's own records (null = no record); warnings is what to tell the user",
    },
    "split-preview": {
        "project_dir": "absolute path to the project directory",
        "section_count": "number of detected sections",
        "counts": "dict of section counts by kind: {front_matter, chapter, back_matter}",
        "pattern_used": "the chapter pattern resolved for this preview (an 'auto' request becomes a concrete pattern); 'headings' means it anchored on the book's own HTML heading outline",
        "suggested_pattern": "best-fit *regex* pattern detected from the text, or null. Advisory only — it does not know about the heading outline, so it will differ from pattern_used whenever the outline wins",
        "heading_outline": "{selected, reason, levels, unlocated, applied} when the project has a headings.json sidecar, else null. applied says whether the split actually anchored on the outline (false when a regex pattern was forced). levels maps h1..h6 to {n, median_chars, tiny, skew}; re-run with --heading-level to pick a different one",
        "ledger": "{outline_headings, chapter_level, chapter_level_headings, sections, dropped, unlocated} — at-a-glance accounting of what became of each heading",
        "sections": "list of {name, kind, label, number, words, preview}",
        "dropped": "list of {label, reason} for every section detected but not written: 'boilerplate', 'too_short' (with chars), 'empty', 'unparsable_number', or 'before_first_heading' (text above the first section, with chars and words)",
        "warnings": "advisory strings when the split looks wrong; empty when clean",
        "files_written": "always False for the dry-run preview",
    },
    "split": {
        "project_dir": "absolute path to the project directory",
        "chapter_count": "number of sections written",
        "counts": "dict of section counts by kind: {front_matter, chapter, back_matter}",
        "pattern_used": "the chapter pattern the split actually ran on (an 'auto' request is resolved here); 'headings' means it anchored on the book's own HTML heading outline",
        "suggested_pattern": "best-fit *regex* pattern detected from the text, or null. Advisory only — it does not know about the heading outline, so it will differ from pattern_used whenever the outline wins",
        "heading_outline": "{selected, reason, levels, unlocated, applied} when the project has a headings.json sidecar, else null. applied says whether the split actually anchored on the outline (false when a regex pattern was forced). levels maps h1..h6 to {n, median_chars, tiny, skew}; re-run with --heading-level to pick a different one",
        "ledger": "{outline_headings, chapter_level, chapter_level_headings, sections, dropped, unlocated} — at-a-glance accounting of what became of each heading",
        "chapters": "list of written chapter file stems",
        "dropped": "list of {label, reason} for every section detected but not written: 'boilerplate', 'too_short' (with chars), 'empty', 'unparsable_number', or 'before_first_heading' (text above the first section, with chars and words)",
        "warnings": "advisory strings when the split looks wrong; empty when clean",
        "files_written": "always True for the apply",
        "sections": "list of {name, kind, label, number, words}",
    },
    "style-guide prepare-questions": {
        "detected_features": "list of source features that triggered conditional questions",
        "questions": "list of {id, question, options:[{id,label}], hint, [prefilled, prefilled_reason, prefilled_source, divergence]}. prefilled_source is book|house_rule|series|domain|locale (first wins, in that order); divergence lists {answer, label, source, reason} for sources that answered differently — show it beside the question",
        "answers_path": "path to write the {question_id: answer} JSON to",
        "siblings": "slugs of the book's group siblings that precedent was drawn from (empty when the book is in no group)",
        "house_covered": "list of {question, rule_id, rule}: style questions a global house rule answers; the translator reads that rule in its prefix, so the guide must not restate it",
        "instructions": "what to do next (ask the user, then write answers_path)",
    },
    "style-guide prepare-followups": {
        "prompt_path": "path to the follow-up-question prompt to read",
        "draft_path": "path to write the drafted follow-up questions JSON to",
        "hotspots": "list of {chapter_id, framing: {term: count}, dialect_markers, dialect_per_1k, lines}: chapters from the whole book with period ethnic/racial framing or eye dialect at 3x the book's median chapter (min 5/1k words), framing first, max 8. Each speaker group needs a follow-up unless a house rule or series section settles it",
        "sections": "{block: [first_line, last_line]} (1-based, inclusive) for each block inserted into prompt_path; lines outside every range are the instructions. Read only the blocks not already read in an earlier beat",
        "instructions": "what to do next",
    },
    "style-guide commit-followups": {
        "new_questions": "list of merged-in follow-ups: {id, question, options:[{id,label}]}",
        "answers_path": "path to rewrite with the FULL answer set",
        "instructions": "what to do next",
    },
    "style-guide prepare-draft": {
        "prompt_path": "path to the style-guide prompt to read",
        "draft_path": "path to write the drafted style-guide prose to",
        "sections": "{block: [first_line, last_line]} (1-based, inclusive) for each block inserted into prompt_path; lines outside every range are the instructions. Read only the blocks not already read in an earlier beat",
        "light_draft_path": "path to write the <=2-sentence light style guide to (optional; commit derives one if absent)",
        "resolved_answers": "list of {id, question, answer, source} ('option' vs 'custom')",
        "unanswered": "list of question ids with no answer",
        "carryforward_path": "path to write glossary terms surfaced while drafting: [{term, why, type_guess}]",
        "address_summary_loaded": "whether an approved address map supplied the FORMS OF ADDRESS section",
        "house_overrides": "list of {rule_id, question, answer}: house rules this book's answers departed from, now turned off for this book in its style_rules.json (they leave its translator prefix and judge context). Relay them at the gate",
        "house_restored": "list of {rule_id, question, answer}: house rules this book had turned off over a style answer, now answered the house's way again and turned back on. Relay them at the gate",
        "instructions": "what to do next",
    },
    "style-guide commit": {
        "style_path": "path to the written style.json",
        "chars": "character length of the committed style guide",
        "light_content": "the committed light style guide (<=2 sentences, used by the reader's sentence retranslate)",
        "light_source": "'draft' when the light-draft file had content, else 'derived'",
        "warnings": "REVIEW: lines for the gate; today one: the book has period ethnic/racial framing (see prepare-followups `hotspots`) and neither the guide nor a house rule mentions racial/ethnic framing or slurs. Never blocks the commit",
        "house_check": "{counts, report_path} from scripts/house_check.py: style, address, glossary, sibling-usage, committed-text, drift and promotion-candidate counts, with the full report at reports/house_check.md; {error} if the check failed (never blocks the commit)",
    },
    "glossary prepare": {
        "prompt_path": "path to the glossary-proposal prompt to read",
        "sections": "{block: [first_line, last_line]} (1-based, inclusive) for each block inserted into prompt_path; lines outside every range are the instructions. Read only the blocks not already read in an earlier beat",
        "candidate_count": "number of extracted candidate terms (including carry-forwards)",
        "carryforward_count": "terms injected from the style-guide beat's hand-off",
        "house_candidates_added": "candidates the house added that extraction had missed: pre-filled terms and rendering-less house-lexicon words",
        "prefilled": "list of {english, translation, origin, evidence}: renderings pre-filled from the house lexicon (origin 'house lexicon (<scope>)') or group siblings' glossaries (origin 'siblings: ...'), for terms in this source; evidence is committed-translation counts. The prompt asks for them as-is unless the book argues otherwise",
        "divergence": "list of {english, chosen, chosen_origin, other, other_origin}: where the lexicon and the siblings, or two siblings, disagree. Show at the approval gate",
        "source_kind": (
            "what the candidate sample was extracted from: 'chunks'/'chapters' (front "
            "matter excluded) or 'source' (not excluded)"
        ),
        "style_guide_loaded": "whether style.json was fed into the prompt",
        "draft_path": "path to write the drafted proposals JSON to",
        "defects_draft_path": "modernize books only: path to write the defect list to, a JSON array of {form, fix, kind: ocr|accent|modernizer|other, why}",
        "accent_pairs": "modernize books only: flagged candidates that differ from another flagged form only by accents (one spelling is usually a slip)",
        "instructions": "what to do next",
    },
    "glossary commit": {
        "glossary_path": "path to the written glossary.json",
        "term_count": "number of committed terms",
        "house_departures": "list of {english, prefilled, committed, origin}: pre-filled renderings the approved glossary changed (committed is the new form) or left out (committed null). Relay at the gate; a deliberate departure needs no action",
        "warnings": "advisory, non-blocking flags for the approval gate: accent-stripping, REVIEW: alternatives-convention violations, and up to two address-map cast lines (stale names the rename will fix, and sites it will flag but not rewrite); empty when clean",
        "terms": "list of {english, translation, type, context}",
        "house_check": "{counts, report_path} from scripts/house_check.py: style, address, glossary, sibling-usage, committed-text, drift and promotion-candidate counts, with the full report at reports/house_check.md; {error} if the check failed (never blocks the commit)",
        "defects": "modernize books only (else []): the drafted defect list, {form, fix, kind, why}. Show at the gate; ocr/accent ones are fixed in the source, never by an entry. Warnings add a REVIEW: line for each flagged form an entry hides by accents alone",
        "rescored": "{chunks, failed?}: committed chunks whose dictionary findings were re-scored against the new glossary (machine-triage verdicts survive)",
    },
    "address-map precheck": {
        "chapters_scored": "chapters whose English source was scored for dialogue",
        "qualifying_chapters": "chapters clearing the min_turns gate (real back-and-forth dialogue)",
        "total_turns": "quoted turns summed across every scored chapter",
        "max_density": "highest per-chapter dialogue density found (turns per 1k words, rounded)",
        "min_turns": "quoted-turn threshold a chapter must clear to qualify",
        "dialogue_present": "whether ANY chapter qualifies — the gate for offering the beat",
        "top_chapters": "up to 3 densest qualifying chapters: {chapter_id, turns, attributions, second_person, words, density}",
        "recommendation": "what to do with the beat, in prose (offer it, or skip it and why)",
        "address_map_decision": "recorded decision: null (undecided), 'no_dialogue' (written here when the gate fails), or an existing 'built'/'skipped' this leaves untouched",
    },
    "address-map skip": {
        "address_map_decision": "recorded decision ('skipped')",
        "instructions": "what to do next",
    },
    "address-map prepare": {
        "prompt_path": "path to the address-map drafting prompt to read",
        "draft_path": "path to write the drafted map JSON to",
        "sections": "{block: [first_line, last_line]} (1-based, inclusive) for each block inserted into prompt_path; lines outside every range are the instructions. Read only the blocks not already read in an earlier beat",
        "sample_chapters": "list of sampled chapters: {chapter_id, turns, attributions, second_person, words, density}",
        "characters_loaded": "approved character terms fed into the prompt (0 before the glossary exists — draft with the ENGLISH source names)",
        "style_guide_loaded": "whether style.json was fed into the prompt",
        "forms_of_address_loaded": "whether the answered forms_of_address preference was found",
        "house_address_rules": "whether a house rule settling address:global_rules (e.g. adult usted) was fed in; the draft must state it",
        "precedent_pairs": "number of pairs pre-filled from series siblings for characters present in this book (0 when the book is in no series)",
        "divergence": "list of {pair, direction, form, other_form, other, pair_from}: directions where two series siblings disagree. Relay at the gate",
        "instructions": "what to do next",
    },
    "address-map commit": {
        "address_map_path": "path to the written address_map.json",
        "pair_count": "number of committed character pairs",
        "has_content": "whether the judge-facing `content` prose is non-empty",
        "chars": "character length of `content`",
        "style_guide_summary": "the chunk-local condensation the style-guide beat injects (empty string when absent)",
        "warnings": "advisory, non-blocking flags for the approval gate: a missing style_guide_summary, a REVIEW: line when the cast still uses English names an approved glossary has translated, and a second REVIEW: line for sites `address-map rename` flags but will not rewrite (those need a hand edit); empty when clean",
        "address_map_decision": "recorded decision ('built')",
        "pairs": "list of {a, b, relationship, directions}",
        "divergence": "list of {pair, direction, form, other_form, other}: directions where this map's default form differs from a series sibling's (other names the sibling). Empty when the book is in no series or agrees. Show it at the gate",
        "house_check": "{counts, report_path} from scripts/house_check.py: style, address, glossary, sibling-usage, committed-text, drift and promotion-candidate counts, with the full report at reports/house_check.md; {error} if the check failed (never blocks the commit)",
    },
    "group list": {
        "path": "the book_groups file read (the per-user one, else the tracked example)",
        "available": "list of {id, kind, about, members}",
        "joined": "group ids --project belongs to (empty without --project)",
    },
    "group join": {
        "path": "the book_groups file",
        "available": "list of {id, kind, about, members}",
        "joined": "group ids the book now belongs to",
        "group": "{group, kind, about, members} as written",
        "next": "rebuild the precedent snapshot so the drafts see the new siblings",
    },
    "group leave": {
        "path": "the book_groups file",
        "available": "list of {id, kind, about, members}",
        "joined": "group ids the book still belongs to",
        "group": "{group, kind, about, members} as written",
    },
    "precedent": {
        "precedent_path": ".harness/precedent.json — the snapshot the drafting steps read",
        "built_at": "when the snapshot was taken (a later sibling change does not update it)",
        "siblings": "list of {slug, kind, group}",
        "style_questions": "style questions at least one sibling answered",
        "address_pairs": "series-sibling pairs whose two characters both occur in this source",
        "address_divergence": "directions where two series siblings disagree",
        "glossary_terms": "sibling-glossary and house-lexicon terms that occur in this source",
        "glossary_divergent": "terms the siblings render differently",
    },
    "collection-create": {
        "collection": "the collection slug (also its folder name)",
        "collection_dir": "where collection.json and the volume's project.json were written",
        "group": "the book group the members joined (the collection slug unless --group named one)",
        "members": "member project slugs, in volume order",
        "joined": "list of {group, kind, about, members} as written, one per member join; a `warning` key when --group-kind disagreed with an existing group",
        "stale_precedent": "list of {member, built_at, missing_siblings, next}: members whose .harness/precedent.json predates a sibling in this collection",
        "next": "the next step",
    },
    "collection-add": {
        "collection": "the collection slug",
        "collection_dir": "the collection folder",
        "group": "the collection's book group",
        "members": "member slugs after the add",
        "joined": "{group, kind, about, members} for the new member's join",
        "stale_precedent": "as for collection-create",
        "next": "the next step",
    },
    "collection-remove": {
        "collection": "the collection slug",
        "collection_dir": "the collection folder",
        "group": "the collection's book group",
        "members": "member slugs after the removal",
        "left_group": "{group, kind, about, members} after the member left, or null",
        "kept_group": "why the member stayed in the group (null when it left)",
    },
    "collection-reorder": {
        "collection": "the collection slug",
        "collection_dir": "the collection folder",
        "group": "the collection's book group",
        "members": "member slugs in their new order",
    },
    "collection-status": {
        "collection": "the collection slug",
        "collection_dir": "the collection folder",
        "group": "the collection's book group",
        "members": "member slugs, in volume order",
        "works": "list of {slug, part_title, stage, status, chapters, translated_pct, open_findings{judge, annotations_awaiting_review, empty_footnotes}}; {slug, missing: true} for a slug that no longer resolves",
        "ready_to_build": "true when every member is fully translated",
        "stale_precedent": "as for collection-create",
        "next": "the next step",
    },
    "collection-epub": {
        "collection": "the collection slug",
        "collection_dir": "the collection folder",
        "target": "'kindle' or 'libre'",
        "epub_path": "the written volume EPUB",
        "works": "list of {slug, included, skipped}: chapter ids built and left out, per member",
        "endnotes": "total endnotes in the volume's Notas page",
    },
    "address-map rename": {
        "source_path": "the committed address_map.json the rename read (never modified)",
        "draft_path": "path to the renamed map, for review then `address-map commit`",
        "rules_applied": "number of English -> approved-form substitution rules derived from the glossary",
        "renamed": "list of {english, target, count, surfaces} — one entry per glossary term actually substituted",
        "unchanged": "glossary character terms this rename never substituted — absent from the map, or present only at flagged sites it deliberately left alone",
        "flags": "sites needing a human, as {kind, english, target, path, context}; 'possessive' WAS substituted but an English 's now trails a target-language name (reword it); 'compound' (edged by a hyphen/apostrophe: a longer name, a possessive adjective, or a quoted vocative) and 'shadowed' (sits inside another term's approved form, so the glossary contradicts itself) were left in English for a human to resolve",
        "remaining_warnings": "address-map cast warnings recomputed against the renamed map; the first line (stale names) empty means the rename is complete, and a second line, if present, names the flagged sites a hand edit must clear",
        "next": "the next command to run",
        "instructions": "what to do next",
    },
    "difficulty": {
        "book_difficulty": "overall difficulty score (0-1, rounded)",
        "length_score": "length component of difficulty (rounded)",
        "rarity_score": "rare-word component of difficulty (rounded)",
        "dialect_score": "dialect component of difficulty (rounded)",
        "dialogue_score": "nested-dialogue component of difficulty (rounded)",
        "verse_score": "verse/poetry component of difficulty (rounded)",
        "suggested_target_size": "recommended whole-book chunk size in words",
        "wordfreq_available": "whether the wordfreq rarity model was available",
        "chapters": "list of {chapter_id, difficulty, dialogue_score, verse_score, suggested_target_size}",
        "next": "the next command to run",
    },
    "translate-prepare": {
        "manifest": "list of work entries: {chunk_id, chapter_id, chunk_path, prompt_path, draft_path, source_word_count, optional preamble_path/body_path}. ABSENT under --brief — read manifest_path for the same list",
        "manifest_path": "path to the written manifest.json (always the FULL manifest, --brief or not)",
        "brief": "present only with --brief: always True, so a payload is self-identifying",
        "chunk_ids": "--brief only: every manifest entry's chunk_id, in document order (chapter-contiguous). Feed straight to `translate-fanout --chunk-ids`",
        "translate_dir": "--brief only: directory holding the rendered prompts/bodies/drafts — the {translate_dir} in path_template",
        "path_template": (
            "--brief only: dict {prompt, draft} of format strings taking {translate_dir} + "
            "{chunk_id}. This is how translate-prepare itself names those files; fill them "
            "in rather than re-running without --brief for a Task spawn"
        ),
        "worker_model": "model each worker should be pinned to",
        "effective": (
            "what the profile resolver reports for this book's translate waves, with provenance "
            "(cli, worker_model, worker_model_resolved, model_seen, effort, effort_channel, "
            "baseline_tokens, output_ratio, …). worker_model_resolved is the full id the CLI "
            "last ran this worker_model as (how a lagging tier alias shows up); model_seen "
            "false means no translate job on this model for this cli is logged in any book yet "
            "(other wave types are not consulted). translate-fanout sends the manifest's "
            "worker_model as written and does not launch from this block, so on Cursor an "
            "effort shown bracketed into effective.worker_model is NOT applied to the wave. "
            "Relay it whole"
        ),
        "warnings": (
            "non-fatal notices from that profile — an unseen worker model, a full model id "
            "that a Task spawn cannot pin, a Claude alias on Cursor. Relay verbatim"
        ),
        "worker_thinking": "whether workers should get the 'think hard' trigger (false unless persisted AND the worker model supports it)",
        "spawn_plan": "dict {parallelism, window, batch_size}",
        "spawn_mode_moot": "True when every in-scope chapter is a single chunk (skip the spawn-mode question)",
        "cache_split": (
            "dict {entries, split, full_prompt, preamble_path, always_include_dialogue, "
            "always_include_image_instructions, source} — did the headless preamble cache "
            "engage. split < entries means those chunks send the full prompt uncached; a "
            "'hint' key is then present with the config-set command that fixes it"
        ),
        "usage_summary": "dict {chunks, source_words, worker_model, parallelism, window, batch_size, spawn_mode_moot}",
        "rescued_prior_drafts": "count of uncommitted drafts carried over from a prior prepare or discovered on disk (even out of the current --chapters scope)",
        "chapters": "the --chapters scope echoed back ('all' when omitted)",
        "instructions": "what to do next (Task spawn or translate-fanout, then translate-commit)",
        "error": "present only on failure (e.g. no chunks, bad --chapters)",
        "note": "present when no chapters matched the requested scope",
        "available_chapters": "present with note: chapter ids that do exist",
    },
    "translate-fanout": {
        "wrote": "list of chunk_ids whose draft_path was written this run",
        "failed": "list of {chunk_id, error} for headless CLI failures",
        "skipped_existing_draft": "list of chunk_ids that already had a non-empty draft",
        "worker_model": "model passed to the headless CLI --model",
        "concurrency": "wave width used",
        "cwd": "neutral cwd used for headless CLI (avoids project CLAUDE.md)",
        "cli": "headless CLI used (claude|cursor|codex)",
        "warning": "optional non-fatal notice (e.g. Cursor Claude-model alias)",
        "counts": "dict {wrote, failed, skipped, todo}",
        "instructions": "what to do next (translate-commit, or re-fanout failed)",
        "error": "present only on failure (e.g. no manifest)",
    },
    "translate-commit": {
        "committed": "list of chunk_ids stamped this run",
        "failed": "list of {chunk_id, problems} that did not pass the guard",
        "missing": "list of chunk_ids whose draft file was absent",
        "skipped_already_translated": "list of chunk_ids already translated (idempotent skip)",
        "waived": "map of chunk_id -> waived guard problems (via --allow-problem)",
        "evaluated": (
            "count of committed chunks the auto-evaluator scored and persisted this run. "
            "An evaluation that raises is swallowed (the chunk is still committed), so "
            "evaluated < len(committed) is possible and means those chunks carry no scores"
        ),
        "recombined": (
            "chapter_ids whose chapters/<id>.txt was rewritten from the translated chunks "
            "because that chapter became FULLY translated in this run. The workers path "
            "never wrote that file before; the web reader reads it for paragraph breaks and "
            "[IMAGE:...] placement"
        ),
        "combine_failed": (
            "list of {chapter_id, error} where the recombine failed — the chunks ARE "
            "committed, but chapters/*.txt is stale for those chapters; run "
            "`combine --chapters <ids>`"
        ),
        "counts": "dict {committed, failed, missing, skipped, evaluated, recombined, combine_failed}",
        "house_check": "{counts, report_path} from the house consistency report (committed text against the glossary and the sibling books) when this run committed anything, else null",
        "instructions": "what to do next (re-spawn failed/missing, or proceed)",
        "error": "present only on failure (e.g. no manifest); recombined/combine_failed are absent on that path",
    },
    "retranslate": {
        "dry_run": "True when --yes was omitted — the command is a PREVIEW and changed nothing on disk",
        "scope": "dict {chapters, chunk_ids} — exactly one is non-null",
        "chapters": "chapter_ids touched by the scope",
        "cleared": "chunk_ids whose translation was cleared (would be cleared, in preview)",
        "already_untranslated": "in-scope chunk_ids that had no translation to clear",
        "unreadable": "in-scope chunk_ids whose JSON could not be loaded (OSError/ValueError) — not the same as already_untranslated",
        "cleared_review_data": "chunk_ids whose in-chunk review_data was cleared (its offsets pointed into the deleted prose)",
        "stale_drafts": (
            "list of {chunk_id, path, mtime, bytes} for worker drafts found on disk. A "
            "non-empty list IS the silent-no-op hazard: without deleting these, "
            "translate-fanout skips the chunk and translate-commit re-lands the OLD prose "
            "reporting success"
        ),
        "drafts_deleted": "list of {chunk_id, path, mtime, bytes} actually removed (empty in preview)",
        "prompts_deleted": "count of <chunk_id>.prompt.txt removed (stale context; prepare rewrites them)",
        "bodies_deleted": "count of <chunk_id>.body.txt removed",
        "archived": "True when a snapshot was written",
        "archive": (
            "dict {requested, dir, manifest, files, total_bytes, existing_archives}. There is "
            "NO restore command — restoring is a manual copy (see references/retranslate.md). "
            "The archive is a PRECONDITION: if it fails, nothing is cleared"
        ),
        "downstream": (
            "read-only census of artifacts that will describe the replaced translation "
            "(annotations, corrections_applied, reviewed, alignments, epubs, chapters_txt, "
            "chunk_edits, retranslations, evaluations). NEVER mutated by this command"
        ),
        "warnings": "human-readable warnings to relay to the user verbatim",
        "counts": "dict {chunks, chapters, drafts, annotations, reviewed, epubs}",
        "instructions": "what to do next (preview: STOP and ask; execute: prepare, then PROBE one chunk)",
        "note": "present when --chapters matched nothing",
        "available_chapters": "all chapter ids discovered (present with note)",
        "available_chunk_ids": "all chunk ids discovered (present when --chunk-ids had an unknown id)",
        "error": "present only on failure (no chunks / both scope flags / invalid --chapters / archive failure)",
    },
    "chunk": {
        "command": "the harness command ('chunk')",
        "exit_code": "wrapped-script exit code (0 = ok)",
        "stage": "'cost-estimate' (chunk runs chunking then halts at the estimate)",
        "chunks_needing_translation": "number of untranslated chunks in scope",
        "total_chunks_in_scope": "total chunks produced (the chunk count)",
        "input_tokens": "estimated input tokens for the metered API",
        "api_cost_usd": "conditional metered-API cost (subagent backend is free)",
        "provider": "provider used for the estimate",
        "model": "model used for the estimate",
        "cost_only": "always True — this command never spends",
        "dialogue_chunk_count": "chunks whose source has dialogue (Spanish targets only)",
        "image_chunk_count": "chunks carrying [IMAGE:...] placeholders",
        "always_include_dialogue": "the value the estimate rendered with (auto-derived when unset)",
        "always_include_image_instructions": "the value the estimate rendered with (auto-derived when unset)",
        "cache_prefix_hint": (
            "present only when the book pins always_include_dialogue off AND has a mixed "
            "dialogue/no-dialogue split — the prompt prefix will diverge and headless will "
            "run uncached; carries the config-set command that fixes it"
        ),
        "error": "present only on failure (scraped from the wrapped script's last ERROR line, or from a sentinel)",
    },
    "cost": {
        "command": "the harness command ('cost')",
        "exit_code": "wrapped-script exit code (0 = ok)",
        "stage": "'cost-estimate'",
        "chunks_needing_translation": "number of untranslated chunks in scope",
        "total_chunks_in_scope": "total chunks in scope",
        "input_tokens": "estimated input tokens for the metered API",
        "api_cost_usd": "conditional metered-API cost (subagent backend is free)",
        "provider": "provider used for the estimate",
        "model": "model used for the estimate",
        "cost_only": "always True — this command never spends",
        "dialogue_chunk_count": "chunks whose source has dialogue (Spanish targets only)",
        "image_chunk_count": "chunks carrying [IMAGE:...] placeholders",
        "always_include_dialogue": "the value the estimate rendered with (auto-derived when unset)",
        "always_include_image_instructions": "the value the estimate rendered with (auto-derived when unset)",
        "error": "present only on failure (scraped from the wrapped script's last ERROR line, or from a sentinel)",
    },
    "translate": {
        "command": "the harness command ('translate')",
        "exit_code": "wrapped-script exit code (0 = ok; non-zero = refused/aborted)",
        "stage": "'translate'",
        "translated": "number of chunks translated this run",
        "chapters_done": "list of chapter_ids fully covered this run",
        "estimated_cost_usd": "estimated spend for this batch",
        "remaining_untranslated": "untranslated chunks left in the book after this batch",
        "coverage_warnings": (
            "list of {chapter_id, chunk_id, position, en_start, en_end, sentences, chars, "
            "preview} — present after the API auto-chain reaches align; source runs with NO "
            "translation (dropped prose). Report and re-translate before reviewing"
        ),
        "note": "present when nothing was translated (already done / no match)",
        "error": "present only on failure (scraped from the wrapped script's last ERROR line, or from a sentinel)",
    },
    "epub": {
        "command": "the harness command ('epub')",
        "exit_code": "wrapped-script exit code (0 = ok)",
        "stage": "'epub'",
        "target": "'kindle' (the KDP upload) or 'libre' (the free-library download, under libre/)",
        "path": "path to the built .epub",
        "size_kb": "EPUB size in KB",
        "included": "list of translated chapter_ids included",
        "skipped": "list of untranslated/partial chapter_ids skipped",
        "error": "present only on failure (scraped from the wrapped script's last ERROR line, or from a sentinel)",
    },
    "footnotes translate": {
        "command": "the harness command ('footnotes')",
        "exit_code": "wrapped-script exit code (0 = ok; 2 = refused without --yes)",
        "stage": "'footnotes-translate'",
        "total": "footnote notes in footnotes.json",
        "translated": "notes now carrying a translated_body",
        "pending": "notes still untranslated (0 = all done)",
        "note": "present when there was nothing to translate (no footnotes.json)",
        "error": "present only on failure (scraped from the wrapped script's last ERROR line)",
    },
    "footnotes apply": {
        "command": "the harness command ('footnotes')",
        "exit_code": "wrapped-script exit code (0 = ok)",
        "stage": "'footnotes-apply'",
        "footnotes_written": "reader-footnote annotations written across chapters this run",
        "epub_path": "path to the rebuilt EPUB (present when any footnote was applied)",
        "note": "present when there was nothing to apply (no footnotes.json)",
        "error": "present only on failure (scraped from the wrapped script's last ERROR line)",
    },
    "archaisms prepare": {
        "status": "'ok' or 'error'",
        "jobs": "headless jobs written (one per chunk with pending occurrences)",
        "occurrences": "guided-entry occurrences not yet decided",
        "by_entry": "{entry id: occurrences}",
        "manifest_path": "the wave manifest under .harness/archaisms/",
        "effective": "the resolved headless profile",
        "instructions": "next step",
        "error": "present only on failure",
    },
    "archaisms fanout": {
        "wrote": "job ids whose drafts were written this wave",
        "failed": "list of {id, error}; re-run fanout for these",
        "skipped": "job ids whose draft already exists",
        "counts": "{wrote, failed, skipped, todo}",
        "effective": "what the wave ran as",
        "usage": "what the wave consumed",
        "instructions": "next step",
        "error": "present only on failure",
    },
    "archaisms apply": {
        "status": "'ok', 'partial' (some answers failed their check) or 'error'",
        "replaced": "list of {chunk_id, id, old, before, after, reason}",
        "kept": "list of {chunk_id, id, old, reason}",
        "problems": "answers that failed their check; not recorded, asked again next prepare",
        "missing_drafts": "chunk ids with no answer yet",
        "chapters_edited": "chapters whose chunks changed",
        "chapters_realigned": "chapters recombined and realigned",
        "instructions": "next step",
        "error": "present only on failure",
    },
    "sentence-edit": {
        "status": "'ok', 'partial' (an edit did not land, or the realign failed) or 'error' (nothing written)",
        "dry_run": "true when --dry-run: nothing was written; read `planned`",
        "write": "whether anything was written",
        "planned": "--dry-run only: list of {chapter_id, chunk_id, es_idx, en, before, after, edits, save_check?, findings?, finding_problems?}; show each pair to the user",
        "chapters": "--dry-run: chapters the batch touches",
        "applied": "the same shape, for what landed; each is a corrections_applied.jsonl row with source 'harness:chat'",
        "failed": "edits that did not land, with the reason",
        "refused": "on error: {n, edit, error, candidates?} per edit that could not be placed (n is its index in the file); nothing was written",
        "pending": "on error: the reader's queued Saves in the edited chapters; ask the user, or re-run with --include-pending",
        "pending_included": "--dry-run with --include-pending: queued Saves that would be applied",
        "pending_applied": "queued reader Saves applied in this batch (--include-pending)",
        "pending_unplaced": "queued reader Saves that did not land and stay queued",
        "save_check_warnings": "{chapter_id, es_idx, id, hits} per landed write the save-time check flagged; the reader shows each on its sentence",
        "backups": "pre-edit chunk snapshots under .chunk_edits/",
        "stale_marked": "chunks whose evaluation was stamped stale",
        "findings_marked": "how many findings got the machine 'applied' mark",
        "chapters_realigned": "chapters recombined and realigned",
        "chapters_pending_realign": "chapters whose realign failed; run `align` for them",
        "realign_errors": "{chapter_id, error} per failed realign",
        "reader_links": "reader URL per edited chapter",
        "instructions": "next step",
        "error": "present only on failure",
    },
    "chunk-edit": {
        "status": "'ok', 'partial' (the realign failed) or 'error' (nothing written)",
        "dry_run": "true when --dry-run: nothing was written",
        "write": "whether anything was written",
        "chunk_id": "the edited chunk",
        "chapter_id": "its chapter",
        "spans": "list of {before, after, chunk_offset_start}; each landed span is a corrections_applied.jsonl row with source 'harness:chat', kind 'chunk', es_idx null",
        "save_check": "{find, hits} per span the save-time rule layer flagged (reported only)",
        "pending": "on error: the reader's queued Saves blocking the edit",
        "pending_to_purge": "--dry-run with --purge-pending: queued Saves on this chunk that would be discarded (without the flag the dry-run refuses with `pending`)",
        "expected": "on the image-token error: the chunk's [IMAGE:…] tokens",
        "got": "on that error: the tokens after the spans",
        "find": "on a non-unique span: the clipped find",
        "backup": "the pre-edit chunk snapshot under .chunk_edits/",
        "corrections_purged": "queued Saves discarded (--purge-pending)",
        "findings_marked": "1 when the file's finding got the 'applied' mark",
        "finding_problem": "why a named finding was not marked, or null",
        "chapters_realigned": "the chapter, once recombined and realigned",
        "realign_errors": "{chapter_id, error} if the realign failed",
        "evaluation_error": "the coded evaluators' error, if re-running them failed",
        "reader_link": "reader URL for the chapter",
        "instructions": "next step",
        "error": "present only on failure",
    },
    "figures import": {
        "plan": "path to the book's figures.json",
        "added": "ids added, each with a suggested chapter_id / anchor_en / subject",
        "refreshed": "ids already planned whose picture and English captions were refreshed (place, translation and status kept)",
        "unplaced": "ids no chapter could be suggested for: set chapter_id and anchor_en by hand",
        "figures": "figures in the plan",
        "instructions": "next step",
    },
    "figures set": {
        "changed": "ids changed",
        "refused": "list of {id, why}: unknown id, an inserted figure, a field that is not editable",
    },
    "figures apply": {
        "status": "'ok', 'partial' (the realign failed) or 'error' (nothing written)",
        "dry_run": "true when --dry-run: nothing was written",
        "write": "whether anything was written",
        "planned": "dry-run: list of {id, chunk_id, chapter_id, en_context, es_context, en_insert, es_insert}: the paragraph each figure goes after, on each side, and the blocks inserted",
        "refused": "list of {id, why}: figures that cannot be placed (no captions_es, anchor not unique in the chapter or in source.txt, no aligned Spanish, a stale alignment, already inserted)",
        "inserted": "ids inserted",
        "backups": "pre-edit chunk snapshots under .chunk_edits/",
        "chapters_realigned": "chapters recombined and realigned (reader notes re-anchored)",
        "realign_errors": "{chapter_id, error} if a realign failed",
        "evaluation_errors": "{chunk_id, error} if re-running the coded evaluators failed",
        "instructions": "next step",
        "error": "present only on failure",
    },
    "figures remove": {
        "status": "'ok', 'partial' (the realign failed) or 'error' (unknown or not-inserted ids; nothing written)",
        "removed": "ids taken out (status back to draft)",
        "chunks": "chunks rewritten",
        "found": "dry-run: {id: [chunk_id]} where each figure is",
        "chapters_realigned": "chapters recombined and realigned",
        "realign_errors": "{chapter_id, error} if a realign failed",
        "evaluation_errors": "{chunk_id, error} if re-running the coded evaluators failed",
    },
    "figures status": {
        "plan": "path to figures.json",
        "source": "the plates file last imported",
        "counts": "{status: n}",
        "figures": "list of {id, status, chapter_id, subject, captions_en, captions_es, anchor_en}",
    },
    "footnotes drop": {
        "command": "the harness command ('footnotes')",
        "exit_code": "always 0 (local operation)",
        "stage": "'footnotes-drop'",
        "tokens_stripped": "count of [FOOTNOTE:N] tokens removed from source.txt + chapters",
        "files_cleaned": "number of files a token was stripped from",
        "sidecar_removed": "whether footnotes.json existed and was deleted",
    },
    "align": {
        "aligned": "list of {chapter_id, es_count, high_confidence_pct, coverage, gaps}",
        "skipped": "list of {chapter_id, reason} not aligned",
        "coverage_warnings": (
            "list of {chapter_id, chunk_id, position, en_start, en_end, sentences, chars, "
            "preview} — source runs with NO translation (dropped prose). position is "
            "head|interior|tail|full relative to the chunk; a tail gap on a non-final chunk is a "
            "chunk-seam drop; full means the entire chunk was unclaimed. Report these and "
            "re-translate the chunk; no other metric sees them"
        ),
        "alignments_dir": "directory the alignment JSON was written to",
        "reader_base": "base reader URL for this project",
        "reader_first": "reader URL for the first newly-aligned chapter, or null",
        "reader_links": "reader URLs for every aligned chapter",
        "instructions": "what to do next",
        "chapters": "present when no chapters matched: the --chapters value echoed back",
        "available_chapters": "present with note: chapter ids that do exist",
        "note": "present when no chapters matched the requested scope",
        "error": "present only on a per-chapter aligner failure",
    },
    "combine": {
        "combined": (
            "list of {chapter_id, path, chunks, words, chars, changed, previous_bytes} — "
            "chapters/<id>.txt rewritten from the translated chunks. Only FULLY translated "
            "chapters are written. That file is dual-purpose: the split step puts the ENGLISH "
            "there and combine overwrites it with the TRANSLATION, so a backfill flips the "
            "content in place (changed=True says it did)"
        ),
        "skipped": "list of {chapter_id, reason} — not fully translated, so nothing to stitch",
        "failed": (
            "list of {chapter_id, error} — e.g. combine_chunks rejecting a chunk that carries "
            "overlap. One bad chapter never aborts the batch"
        ),
        "chapters_dir": "directory the chapter .txt files were written to",
        "counts": "dict {combined, changed, skipped, failed}",
        "instructions": "what to do next",
        "chapters": "present when no chapters matched: the --chapters value echoed back",
        "note": "present when --chapters matched nothing",
        "available_chapters": "all chapter ids discovered (present with note)",
        "error": "present only on failure (no chunks yet / invalid --chapters)",
    },
    "show-translation": {
        "chapters": "list of {chapter_id, total_chunks, translated_chunks, chunks:[{id, position, status, has_translation, source_words, translation_words, translated_text, source_text}]}",
        "available_chapters": "all chapter ids discovered",
        "chunks_dir": "path to chunks/",
        "shown_chunks": "number of chunk rows returned (capped by --max-chunks)",
        "total_chunks": "total chunks in scope",
        "truncated": "True when --max-chunks capped the sample",
        "fields": "key aliases: {translation: 'translated_text', source: 'source_text'}",
        "requested": "present when no chapters matched: the --chapters value echoed back",
        "note": "present when no chapters matched the requested scope",
        "error": "present only on failure (e.g. no chunks yet, bad --chapters)",
    },
    "status": {
        "project": "project slug",
        "artifacts": "dict of which pipeline artifacts exist (source, chapters, style_guide, glossary, difficulty, chunks)",
        "epubs": "list of built .epub filenames",
        "spawn_plan": "dict {parallelism, window, batch_size}",
        "worker_model": "configured worker model",
        "run_id": "current run id",
        "backend": "persisted translation backend (api | subagent | headless), or null if unset",
        "footnotes_decision": "persisted footnotes choice (keep | drop | none), or null if unset",
        "address_map_decision": "address-map beat outcome (built | skipped | no_dialogue), or null if not yet offered",
        "headless_cli": "resolved headless launcher family (claude | cursor | codex); never the auto sentinel",
        "headless_cli_config": "raw configured value (auto | claude | cursor | codex); auto = follow the detected host",
        "headless_cli_source": "where headless_cli came from (config | host:<host> | fallback)",
        "headless_profile": "resolved cli/worker_model/effort/effort_channel/baseline with provenance, for translate waves",
        "headless_effort": (
            "dict {config, resolved, extra_flags} — per-wave-type effort. `config` is the "
            "raw headless_effort_<type> setting ('auto' when unset), `resolved` the level "
            "each wave will actually run at (null = no --effort flag emitted), "
            "`extra_flags` whatever headless_extra_flags carries once --effort is split out"
        ),
        "headless_prompt_cache": "persisted prompt-cache TTL for headless waves (auto | 5m | 1h | off); default auto",
        "defaults": (
            "{applied, source, flow, limits, ...}: how much of the run proceeds unasked. "
            "`applied` true means `defaults --apply` pinned this book (`source` is the file "
            "it came from, plus `applied_at` / `overrides`); false means `flow` is read live "
            "from prompts/harness_defaults.json (else the manual example) and `next` says to "
            "run Gate 0. `gate0` is true when the decision sheet is owed: not yet applied, "
            "nothing translated yet, and the file pins something (never in manual mode); "
            "`gate0_optional` replaces it on a book started before its defaults were "
            "pinned. `error` replaces flow "
            "when the user file is broken"
        ),
        "prompt_prefix": (
            "dict {always_include_dialogue, always_include_image_instructions} — the raw "
            "tri-state prompt-prefix opt-ins (true | false | null, where null = auto: on "
            "when the book needs it). These decide whether the headless preamble cache can "
            "engage; change either with config-set at any time"
        ),
        "stage": "one-word progress: pre-chunk | untranslated | partial | fully-translated",
        "spawn_mode_moot": "True if one chunk per chapter (else False; null pre-chunk)",
        "totals": "dict {chapters, complete_chapters, total_chunks, translated_chunks, pending_chunks, combine_stale_chapters}",
        "pending_chapters": "list of chapter_ids not yet fully translated",
        "combine_stale": (
            "fully-translated chapter_ids whose chapters/<id>.txt is missing or older than "
            "its chunks — the reader will show stale paragraph/image structure. Run `combine`. "
            "(translate-commit refreshes these automatically going forward; chapters edited in "
            "the web UI's chunk editor can also land here — that is real drift, not a false alarm). "
            "Only COMPLETE chapters are eligible: a chapter mid-redo holds the previous "
            "translation without appearing here — `retranslate` warns about that window"
        ),
        "chapters": "list of {chapter_id, chunks, translated, complete}",
        "next": "suggested next command",
        "book_review": (
            "{due, after_translate, canary, last_review}: `due` is why the router sends the "
            "book to references/book-review.md now (canary after the first translate wave, or "
            "new translations since the last review), or null; `after_translate`/`canary` are "
            "the on/off config keys; `last_review` is .harness/book_review/state.json"
        ),
        "suggested_reference": "translate-harness references/*.md path the skill should Read next",
    },
    "site-export": {
        "project": "project slug",
        "site_dir": "the site repo the texts were written into",
        "site_slug": "the book's folder name under libros/",
        "book_dir": "full path of that folder",
        "dry_run": "true when nothing was written",
        "files": (
            "one row per file: {file, action: created|updated|unchanged|skipped, chars "
            "(written text length) or reason (why skipped)}"
        ),
    },
    "defaults": {
        "project": "project slug",
        "applied": "true when this book carries a defaults_applied snapshot (always true after --apply)",
        "source": "the file the values came from: harness_defaults.json, the manual example, or builtin",
        "config_writes": "book config keys --apply writes (or would write) from every non-ask value",
        "config_removals": "book config keys an earlier --apply wrote that this one no longer pins; --apply removes (or would remove) them",
        "overrides": "this book's --set values, {section: {key: value}}; kept across re-applies unless --reset",
        "sheet": "the decision sheet: one {key, value, source, book?} row per decision; `book` is what the book's config already holds",
        "flow": "the resolved flow block (ask | a concrete choice per gate)",
        "limits": "{max_auto_jobs, max_auto_wall_minutes}: above either an auto step stops and asks",
        "instructions": "what to do with this payload",
    },
    "config-set": {
        "project": "project slug",
        "key": "config key that was set",
        "value": (
            "value that was persisted — the tri-state prefix keys store the coerced "
            "value, so on|true -> true, off|false -> false, auto -> null"
        ),
        "config": "full .harness/config.json after the write",
    },
    "runs": {
        "project": "project slug",
        "run_id": "the summarized run id (most recent unless one was requested)",
        "available_run_ids": "all run ids logged for this project",
        "command_count": "number of command events in the run",
        "beat_count": "number of qualitative beats in the run",
        "total_command_seconds": "summed command durations",
        "status_counts": "dict of command status -> count",
        "timeline": "list of {cmd, status, dur_s, ts}",
        "beats": "list of logged qualitative beats (minus run_id/project)",
        "note": "present when there are no events yet",
    },
    "log-event": {
        "logged": "always True on success",
        "run_id": "the run id the beat was stamped with",
        "event": "the beat name",
        "fields": "the extra fields merged into the logged record",
    },
}


def schema_for(command: str, action: str | None = None) -> dict | None:
    """Return the documented output schema for a command (friction-log #19).

    Sub-action commands (``style-guide``/``glossary``) are keyed ``"<command>
    <action>"``; falls back to the bare command name.
    """
    if action:
        keyed = OUTPUT_SCHEMAS.get(f"{command} {action}")
        if keyed is not None:
            return keyed
    return OUTPUT_SCHEMAS.get(command)
