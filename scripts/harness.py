#!/usr/bin/env python3
"""Non-interactive CLI for the translate-harness skill.

The skill (``.claude/skills/translate-harness/SKILL.md``) drives the book-translation
pipeline as a conversation: the agent *is* the thinking-mode LLM (it drafts the style
guide and glossary in-chat), and this CLI is the deterministic surface it calls between
drafts. Every command is non-interactive — it never calls ``input()`` and so never
deadlocks an agent.

Each command maps to one ``src/harness/flow.py`` function. Commands that produce data the
agent should relay print a JSON object to stdout. Commands that wrap a deterministic /
paid stage (``chunk``/``cost``/``translate``/``epub``) stream the wrapped CLI's live
output and exit with its code, but ALSO mirror a fresh structured result to
``last_output.json`` (friction-log #18 — they used to leave the previous command's result
in place). Per-key documentation lives in ``.harness/last_output_schema.json``; the
payload carries ``_schema_path`` + ``_schema_keys`` (or inlines ``_schema`` on
``--schema`` / errors) so the agent never has to guess field names without paying the
schema on every Read (friction-log #19 / bambi #4, §3b).

Cost-gate safety (unchanged from the wrapped CLI):
  * ``chunk`` and ``cost`` always pass ``--cost-only`` — they physically cannot spend.
  * ``translate`` fails closed unless ``--yes`` is given, which the skill only supplies
    after a separate-turn user approval of the estimate.

Examples:
    python scripts/harness.py setup --project understood-betsy --target-lang Spanish
    python scripts/harness.py style-guide prepare-questions --project understood-betsy
    python scripts/harness.py glossary commit --project understood-betsy
    python scripts/harness.py chunk --project understood-betsy --size 1500
    python scripts/harness.py translate --project understood-betsy --yes --model claude-sonnet-5
"""

import argparse
import json
import sys
import time
import warnings
from pathlib import Path

# Force UTF-8 so accented/curly-quote JSON survives a cp1252/cp437 Windows console
# (friction-log #4). Module-top so import-time output is covered too. Guarded because
# pytest replaces stdout/stderr with non-reconfigurable captures.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# urllib3/chardet version-mismatch noise that ``requests`` emits at import time. It forced the
# agent to pipe harness output through ``grep``, which then mangled the UTF-8 JSON (friction-log
# #4). Filter it before the import below triggers it.
warnings.filterwarnings("ignore", message=r".*doesn't match a supported version.*")

from src import activity
from src.harness import flow, state
from src.harness_guard import HarnessValidationError


def _chapter_pattern_choices() -> list[str]:
    """All selectable ``--chapter-pattern`` values: ``auto`` (detect the best
    fit), ``headings`` (anchor on the document's own outline), every named
    pattern in ``split_patterns.json``, and ``custom`` (with ``--custom-regex``).
    The regex names are derived from the JSON so a pattern that exists there is
    never unreachable from the CLI (friction-log #1 — ``chapter_roman_titled``
    was defined but not exposed)."""
    from src.book_splitter import get_pattern_names
    return ["auto", "headings", *get_pattern_names(), "custom"]


_CHAPTER_PATTERN_HELP = (
    "How to detect chapter headings (default: auto). 'auto' anchors on the "
    "HTML heading outline (headings.json) when the book has one and it looks "
    "convincing, else picks the best-fit regex pattern from the text. "
    "'headings' forces the outline path (see --heading-level); named regex "
    "patterns include roman / numeric and the titled variants "
    "chapter_roman_titled / chapter_numeric_titled (e.g. 'CHAPTER I. WATHO.'); "
    "'custom' uses --custom-regex."
)

_HEADING_LEVEL_HELP = (
    "Which heading level holds the chapters (h1..h6, or a bare digit). Only "
    "meaningful with --chapter-pattern headings/auto. Defaults to the level "
    "the split picks; the `heading_outline.levels` table in the output shows "
    "every candidate with its section count, so a wrong pick is a one-flag fix "
    "rather than a hand-written regex."
)

_CUSTOM_REGEX_CS_HELP = (
    "Compile --custom-regex without re.IGNORECASE, which is otherwise forced. "
    "Matters because under IGNORECASE a class like [A-Z][A-Z ]+ silently means "
    "'any run of letters and spaces' and will match ordinary prose paragraphs. "
    "(The inline equivalent is wrapping the pattern in (?-i:...).)"
)


def _heading_level(value: str) -> str:
    """argparse type: 'h2', 'H2', or '2' -> 'h2'."""
    s = str(value).strip().lower().lstrip("h")
    if not s.isdigit() or not (1 <= int(s) <= 6):
        raise argparse.ArgumentTypeError(
            f"invalid heading level: {value!r} (expected h1..h6)")
    return f"h{int(s)}"


def _positive_int(value: str) -> int:
    """argparse type: integers >= 1."""
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from exc
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {n}")
    return n


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="harness", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_project(p):
        p.add_argument("--project", required=True, help="Project id (under projects/) or path")

    def add_reason(p):
        p.add_argument("--reason", default=None,
                       help="What the user changed at approval and why; recorded in the "
                            "book's decisions_history.jsonl change log")

    # setup -----------------------------------------------------------------
    sp = sub.add_parser("setup", help="Create project, persist config, run ingest + split")
    sp.add_argument("--project", default=None,
                    help="Project id (under projects/) or path; omit to name the "
                         "folder from --title (collisions get a -2, -3, ... suffix)")
    sp.add_argument("--url", default="", help="Gutenberg URL (omit if source.txt is in place)")
    sp.add_argument("--epub", default="",
                    help="Local .epub file to ingest instead of --url. Publisher/edition "
                         "pages are dropped; --title/--author default to the EPUB's own "
                         "metadata. See docs/INGEST_EPUB.md")
    sp.add_argument("--keep-doc", dest="epub_keep_docs", action="append", default=None,
                    metavar="DOC", help="--epub: keep a spine document the artifact "
                                        "heuristics dropped (file name; repeatable)")
    sp.add_argument("--drop-doc", dest="epub_drop_docs", action="append", default=None,
                    metavar="DOC", help="--epub: drop a spine document the heuristics "
                                        "kept (file name; repeatable)")
    sp.add_argument("--ocr", default="", metavar="FOLDER",
                    help="Book folder in the OCR library (the sister project ocr_texts) to "
                         "import instead of --url; look it up with ocr-find. Copies the "
                         "corrected text, headings, pictures and content reviews")
    sp.add_argument("--chapter-pattern", default="auto",
                    choices=_chapter_pattern_choices(), help=_CHAPTER_PATTERN_HELP)
    sp.add_argument("--custom-regex", default=None)
    sp.add_argument("--custom-regex-file", dest="custom_regex_file", default=None,
                    help="Read --custom-regex from a file. Use for long alternations "
                         "that the shell would mangle (quotes, $, |, accents).")
    sp.add_argument("--custom-regex-case-sensitive", dest="case_sensitive_custom",
                    action="store_true", help=_CUSTOM_REGEX_CS_HELP)
    sp.add_argument("--heading-level", dest="heading_level", type=_heading_level,
                    default=None, help=_HEADING_LEVEL_HELP)
    sp.add_argument("--target-lang", dest="target_language", default=None)
    sp.add_argument("--locale", default=None)
    sp.add_argument("--provider", default=None)
    sp.add_argument("--model", default=None)
    sp.add_argument("--title", default=None)
    sp.add_argument("--author", default=None)
    sp.add_argument("--language-code", dest="language_code", default=None)
    sp.add_argument("--task", choices=["translate", "modernize"], default=None,
                    help="translate (default) or modernize: bring an old text in the "
                         "target language up to current spelling, grammar and "
                         "vocabulary (renders prompts/modernize.txt, swaps the echo "
                         "guard for an over-edit guard, applies archaisms.json at "
                         "commit). Modernize implies --source-lang = the target's code "
                         "and --always-dialogue unless given.")
    sp.add_argument("--source-lang", dest="source_language_code", default=None,
                    help="Source language code (default en; es for a modernize book)")
    sp.add_argument("--always-dialogue", dest="always_include_dialogue",
                    action=argparse.BooleanOptionalAction, default=None,
                    help="Put the DIALOGUE FORMATTING block on every chunk (not just "
                         "dialogue-bearing ones) so it caches in the fixed prompt prefix. "
                         "Per-book; absent means auto (on when any chunk has dialogue). "
                         "Use --no-always-dialogue to force off. Also settable later "
                         "with `config-set --key always_include_dialogue`.")
    sp.add_argument("--always-images", dest="always_include_image_instructions",
                    action=argparse.BooleanOptionalAction, default=None,
                    help="Put the image-placeholder instruction on every chunk so it "
                         "caches in the fixed prompt prefix. Per-book; absent means auto "
                         "(on when any chunk has [IMAGE:...]). Use --no-always-images to "
                         "force off. Also settable later with `config-set --key "
                         "always_include_image_instructions`.")
    sp.add_argument("--front-matter-title", dest="front_matter_titles", action="append",
                    help="Heading to force-tag as front matter (repeatable)")
    sp.add_argument("--back-matter-title", dest="back_matter_titles", action="append",
                    help="Heading to force-tag as back matter (repeatable)")
    sp.add_argument("--min-chapter-size", dest="min_chapter_size", type=int, default=None,
                    help="Min chars for a real chapter; filters short false matches "
                         "(default 100; raise to ~500 to drop stray front-matter lines)")
    sp.add_argument("--no-auto-strip", dest="auto_strip_boilerplate",
                    action="store_false",
                    help="Keep navigation/boilerplate (Contents, Title Page, ...) "
                         "instead of stripping it (default: strip)")
    sp.add_argument("--footnotes", dest="footnotes", choices=["import", "drop"],
                    default="import",
                    help="Footnote handling at ingest (--url / --epub paths): "
                         "'import' (default) captures them as translatable [FOOTNOTE:N] "
                         "tokens + footnotes.json; 'drop' removes them. Detected either way "
                         "and reported as footnotes_detected/footnotes_mode.")
    sp.add_argument("--group", dest="groups", action="append", default=None, metavar="ID",
                    help="Join an existing book group (prompts/book_groups.json; repeatable). "
                         "Siblings pre-fill the style guide, address map and glossary")

    # ocr-find ----------------------------------------------------------------
    of = sub.add_parser("ocr-find", help="Look a book up in the OCR library (read-only), "
                                         "for setup --ocr")
    of.add_argument("query", nargs="+", help="Words of the title or the author")

    # group <action> / precedent -----------------------------------------------
    grp = sub.add_parser("group", help="Book groups: which books share a cast or a vocabulary")
    grp_sub = grp.add_subparsers(dest="action", required=True)
    grl = grp_sub.add_parser("list", help="List the groups (and which ones --project is in)")
    grl.add_argument("--project", default=None)
    grj = grp_sub.add_parser("join", help="Add the book to a group")
    add_project(grj)
    grj.add_argument("--group", required=True)
    grj.add_argument("--kind", choices=["series", "domain"], default=None,
                     help="Create the group with this kind if it does not exist")
    grj.add_argument("--about", default=None, help="One line on what the group shares")
    grle = grp_sub.add_parser("leave", help="Remove the book from a group")
    add_project(grle)
    grle.add_argument("--group", required=True)

    prp = sub.add_parser("precedent",
                         help="(Re)build the book's sibling-precedent snapshot (.harness/precedent.json)")
    add_project(prp)
    prp.add_argument("--keep", action="store_true",
                     help="Show the existing snapshot instead of rebuilding it")

    # collection-* (one volume bound from several existing projects) ---------
    ccp = sub.add_parser("collection-create",
                         help="Bind existing projects into one volume and join them to a book group")
    ccp.add_argument("collection", help="Collection slug (must not be a project slug)")
    ccp.add_argument("--members", nargs="+", required=True, metavar="SLUG",
                     help="Member project slugs, in volume order (each set up with `setup` first)")
    ccp.add_argument("--title", default=None, help="The volume's Spanish title (project.json)")
    ccp.add_argument("--group", default=None,
                     help="Book group to join (default: the collection slug); an existing id reuses it")
    ccp.add_argument("--group-kind", dest="group_kind", choices=["domain", "series"], default=None,
                     help="Kind for a new group (default domain; series when the works share "
                          "characters, so address pairs and names carry over too)")
    ccp.add_argument("--parent", default=None,
                     help="Folder under projects/ to create the collection in (e.g. .macdonald)")
    cap_ = sub.add_parser("collection-add", help="Add an existing project to a collection")
    cap_.add_argument("collection")
    cap_.add_argument("--member", required=True)
    cap_.add_argument("--position", type=_positive_int, default=None,
                      help="1-based place in the volume (default: last)")
    cap_.add_argument("--group-kind", dest="group_kind", choices=["domain", "series"], default=None)
    crp = sub.add_parser("collection-remove", help="Remove a member from a collection")
    crp.add_argument("collection")
    crp.add_argument("--member", required=True)
    crp.add_argument("--keep-group", dest="keep_group", action="store_true",
                     help="Leave the member in the collection's book group")
    cop_ = sub.add_parser("collection-reorder", help="Set the order of a collection's members")
    cop_.add_argument("collection")
    cop_.add_argument("--members", nargs="+", required=True, metavar="SLUG",
                      help="Every member exactly once, in the new order")
    csp_ = sub.add_parser("collection-status",
                          help="Per-member stage, translated share and open findings (read-only)")
    csp_.add_argument("collection")
    cep = sub.add_parser("collection-epub", help="Build the volume EPUB from its members")
    cep.add_argument("collection")
    cep.add_argument("--allow-partial", dest="allow_partial", action="store_true",
                     help="Build even when a member has untranslated chapters (they are left out)")
    cep.add_argument("--target", choices=("kindle", "libre"), default="kindle",
                     help="kindle (default, the KDP upload) or libre (the free-library download)")

    def add_split_opts(p):
        """Shared chapter-split controls for the split-preview / split commands."""
        p.add_argument("--chapter-pattern", default="auto",
                       choices=_chapter_pattern_choices(), help=_CHAPTER_PATTERN_HELP)
        p.add_argument("--custom-regex", default=None)
        p.add_argument("--custom-regex-file", dest="custom_regex_file", default=None,
                       help="Read --custom-regex from a file. Use for long alternations "
                            "that the shell would mangle (quotes, $, |, accents).")
        p.add_argument("--custom-regex-case-sensitive", dest="case_sensitive_custom",
                       action="store_true", help=_CUSTOM_REGEX_CS_HELP)
        p.add_argument("--heading-level", dest="heading_level", type=_heading_level,
                       default=None, help=_HEADING_LEVEL_HELP)
        p.add_argument("--min-chapter-size", dest="min_chapter_size", type=int, default=None,
                       help="Min chars for a real chapter (default 100; raise to ~500 to "
                            "drop stray front-matter lines)")
        p.add_argument("--front-matter-title", dest="front_matter_titles", action="append",
                       help="Heading to force-tag as front matter (repeatable)")
        p.add_argument("--back-matter-title", dest="back_matter_titles", action="append",
                       help="Heading to force-tag as back matter (repeatable)")
        p.add_argument("--no-auto-front-matter", dest="auto_detect_front_matter",
                       action="store_false", help="Disable built-in front-matter keyword detection")
        p.add_argument("--no-auto-back-matter", dest="auto_detect_back_matter",
                       action="store_false", help="Disable built-in back-matter keyword detection")
        p.add_argument("--no-auto-strip", dest="auto_strip_boilerplate",
                       action="store_false",
                       help="Keep navigation/boilerplate (Contents, Title Page, ...) "
                            "instead of stripping it (default: strip)")

    # split-preview / split (chapter-split review beat) ---------------------
    spp = sub.add_parser("split-preview",
                         help="Dry-run a chapter split and print the detected sections (no files)")
    add_project(spp)
    add_split_opts(spp)

    swp = sub.add_parser("split",
                         help="(Re)write chapters/ from source.txt with the chosen split controls")
    add_project(swp)
    add_split_opts(swp)

    # style-guide <action> --------------------------------------------------
    sg = sub.add_parser("style-guide", help="Style-guide beat (prepare/commit per draft)")
    sg_sub = sg.add_subparsers(dest="action", required=True)
    for action in ("prepare-questions", "prepare-followups", "commit-followups",
                   "prepare-draft", "commit"):
        ap = sg_sub.add_parser(action)
        add_project(ap)
        if action in ("prepare-followups", "prepare-draft"):
            ap.add_argument("--answers", default=None, help="Answers JSON (default: .harness/style_answers.json)")
        if action in ("commit-followups", "commit"):
            ap.add_argument("--draft", default=None, help="Agent draft file (default: canonical .harness/ path)")
        if action == "commit":
            ap.add_argument("--light-draft", default=None,
                            help="Light style-guide draft (default: .harness/style_guide_light_draft.txt)")
            add_reason(ap)

    # style-rule <action> ---------------------------------------------------
    sr = sub.add_parser("style-rule",
                        help="The book's own rules (style_rules.json); a chapter window or "
                             "triggers sends one to the translator, only where it applies")
    sr_sub = sr.add_subparsers(dest="action", required=True)
    srl = sr_sub.add_parser("list", help="List the book's rules and its chapter ids with labels")
    add_project(srl)
    srs = sr_sub.add_parser("set", help="Add or replace a rule (by --id); on a replace, a flag "
                                        "left out keeps its current value and an empty one "
                                        "(--note \"\") clears it")
    add_project(srs)
    srs.add_argument("--id", required=True, dest="rule_id")
    srs.add_argument("--rule", required=True, help="The instruction, as the translator reads it")
    srs.add_argument("--note", default=None, help="An example or clarification, appended to the rule")
    srs.add_argument("--since", default=None,
                     help="First chapter id it applies to (chapter_13; see `list` for labels)")
    srs.add_argument("--until", default=None, help="Last chapter id it applies to")
    srs.add_argument("--trigger", action="append", dest="triggers", default=None,
                     help="English form that brings it into a chunk (repeatable; re:<regex> allowed)")
    srr = sr_sub.add_parser("remove", help="Remove a rule (by --id)")
    add_project(srr)
    srr.add_argument("--id", required=True, dest="rule_id")

    # glossary <action> -----------------------------------------------------
    gl = sub.add_parser("glossary", help="Glossary beat (prepare/commit)")
    gl_sub = gl.add_subparsers(dest="action", required=True)
    gp = gl_sub.add_parser("prepare")
    add_project(gp)
    gp.add_argument("--max-candidates", type=int, default=500)
    gc = gl_sub.add_parser("commit")
    add_project(gc)
    gc.add_argument("--draft", default=None, help="Proposals JSON (default: .harness/glossary_draft.json)")
    add_reason(gc)

    # address-map <action> --------------------------------------------------
    am = sub.add_parser("address-map",
                        help="Forms-of-address (usted/tú) map beat "
                             "(precheck/prepare/commit/rename/skip)")
    am_sub = am.add_subparsers(dest="action", required=True)
    ampc = am_sub.add_parser("precheck",
                             help="Does this book have dialogue? Gates whether to offer the beat")
    add_project(ampc)
    ams = am_sub.add_parser("skip", help="Record that the user declined the address map")
    add_project(ams)
    amp = am_sub.add_parser("prepare")
    add_project(amp)
    amp.add_argument("--max-chapters", dest="max_chapters", type=_positive_int, default=6,
                     help="Max sampled chapters (spread across the book; default 6, min 1)")
    amc = am_sub.add_parser("commit")
    add_project(amc)
    amc.add_argument("--draft", default=None, help="Map JSON (default: .harness/address_map_draft.json)")
    add_reason(amc)
    amr = am_sub.add_parser("rename",
                            help="Apply the approved glossary cast to the committed map "
                                 "(writes a draft; review, then commit)")
    add_project(amr)
    amr.add_argument("--draft", default=None,
                     help="Where to write the renamed map (default: .harness/address_map_draft.json)")

    # difficulty ------------------------------------------------------------
    dp = sub.add_parser("difficulty", help="Score difficulty; suggest a chunk target size")
    add_project(dp)

    def add_chapters(p):
        p.add_argument("--chapters", default=None,
                       help="Limit to these chapters, e.g. '1-2' or '3,7,12' (default: all)")

    # chunk / cost / translate / epub --------------------------------------
    cp = sub.add_parser("chunk", help="Chunk at --size and print the cost estimate (no spend)")
    add_project(cp)
    cp.add_argument("--size", type=int, required=True,
                    help="Book-level target words/chunk; also the per-chapter fallback")
    cp.add_argument("--per-chapter", dest="per_chapter", action="store_true",
                    help="Size each chapter by its difficulty.json suggested_target_size "
                         "(run `difficulty` first); --size is the fallback")
    add_chapters(cp)

    cop = sub.add_parser("cost", help="Re-print the cost estimate (no spend)")
    add_project(cop)
    add_chapters(cop)

    tp = sub.add_parser("translate", help="The one paid API step (requires --yes)")
    add_project(tp)
    tp.add_argument("--yes", action="store_true", help="Confirm the approved spend")
    tp.add_argument("--model", default=None)
    tp.add_argument("--provider", default=None)
    tp.add_argument("--thinking", dest="enable_thinking",
                    action=argparse.BooleanOptionalAction, default=None,
                    help="Enable/disable extended thinking for this API run "
                         "(--thinking / --no-thinking). Absent falls back to the "
                         "TRANSLATE_THINKING env default (off).")
    add_chapters(tp)

    # translate-prepare / translate-commit (harness subagent backend) -------
    tpp = sub.add_parser("translate-prepare",
                         help="Render per-chunk prompts + manifest for subagent workers (no spend)")
    add_project(tpp)
    add_chapters(tpp)
    tpp.add_argument("--worker-model", dest="worker_model", default=None,
                     help="Model tier to pin workers to (default: sonnet)")
    tpp.add_argument("--worker-thinking", dest="worker_thinking",
                     action=argparse.BooleanOptionalAction, default=None,
                     help="Enable extended 'think hard' thinking for workers "
                          "(--worker-thinking / --no-worker-thinking); persisted. "
                          "Absent leaves the saved value unchanged. Only takes effect "
                          "on a thinking-capable worker (fable is always-on and is "
                          "never flagged).")
    tpp.add_argument("--parallelism", default=None,
                     choices=["sequential", "chapter", "all"],
                     help="Spawn mode (persisted): sequential | chapter (default) | all")
    tpp.add_argument("--window", type=int, default=None,
                     help="Chapter-parallel window width X (default 3); persisted")
    tpp.add_argument("--batch-size", dest="batch_size", type=int, default=None,
                     help="Recommended workers to spawn per wave (default 3); persisted. "
                          "Ramp from this; throttle back to ~1 on a 529 (overloaded)")
    tpp.add_argument("--brief", action="store_true",
                     help="Omit the per-entry manifest echo; return chunk_ids + a "
                          "path_template instead (a 22-chunk manifest is ~180 lines of "
                          "mostly-derivable absolute paths). manifest.json on disk is "
                          "unchanged and still carries every field — translate-fanout and "
                          "translate-commit read it from there. Serves both backends: "
                          "--chunk-ids takes the ids, a Task spawn fills the template.")

    tcp = sub.add_parser("translate-commit",
                         help="Validate worker drafts and stamp the chunks (idempotent)")
    add_project(tcp)
    tcp.add_argument("--worker-model", dest="worker_model", default=None)
    tcp.add_argument("--allow-problem", dest="allow_problems", action="append", default=None,
                     metavar="SUBSTRING",
                     help="Waive a known guard false-positive: drop any guard problem whose message "
                          "contains SUBSTRING (case-insensitive) so the chunk commits if no other "
                          "problem remains. Repeatable. Other guards stay enforced; waives are "
                          "reported under `waived` and logged in provenance.")

    tfp = sub.add_parser(
        "translate-fanout",
        help="Headless CLI wave for translate-prepare drafts (opt-in; no Task workers)",
    )
    add_project(tfp)
    tfp.add_argument(
        "--chunk-ids", dest="chunk_ids", default=None,
        help="Comma-separated chunk_ids to run (default: all manifest entries still lacking a draft)",
    )
    tfp.add_argument(
        "--concurrency", type=int, default=None,
        help="Max parallel headless CLI processes per wave (default: spawn_plan.batch_size)",
    )
    tfp.add_argument(
        "--cli", dest="cli", default=None, choices=list(state.HEADLESS_CLIS),
        help="Headless CLI family (default: config headless_cli, else claude)",
    )
    tfp.add_argument(
        "--cli-bin", dest="cli_bin", default=None,
        help="Headless CLI binary override (default: claude, cursor-agent or codex)",
    )
    tfp.add_argument(
        "--claude-bin", dest="claude_bin", default=None,
        help="Back-compat alias for --cli-bin (Claude profile)",
    )
    tfp.add_argument(
        "--effort", dest="effort", default=None,
        choices=["low", "medium", "high", "xhigh", "default"],
        help="Per-run Claude --effort override (default: config "
             "headless_effort_translate, else high; 'default' emits no --effort flag)",
    )
    tfp.add_argument(
        "--prompt-cache", dest="prompt_cache", default=None,
        choices=["auto", "5m", "1h", "off"],
        help="Per-run Claude prompt-cache TTL (default: config headless_prompt_cache / "
             "auto). auto picks 5m|1h|off from job shapes; off disables caching",
    )

    # retranslate (the redo verb) -------------------------------------------
    rtp = sub.add_parser(
        "retranslate",
        help="Clear translations AND their stale worker drafts so a redo actually "
             "re-translates. WITHOUT --yes this is a PREVIEW (nothing is changed).",
    )
    add_project(rtp)
    add_chapters(rtp)
    rtp.add_argument(
        "--chunk-ids", dest="chunk_ids", default=None,
        help="Comma-separated chunk_ids to clear (instead of --chapters)",
    )
    rtp.add_argument(
        "--yes", action="store_true",
        help="Execute the clear (omit for a preview of exactly what changes)",
    )
    rtp.add_argument(
        "--archive", action="store_true",
        help="Snapshot chunks, chapters/, alignments/, the EPUBs and the review sidecars "
             "into archive/<stamp>/ BEFORE clearing. There is no restore command — "
             "restoring is a manual copy.",
    )

    # combine (refresh chapters/*.txt from the translated chunks) ------------
    cbp = sub.add_parser(
        "combine",
        help="Rewrite chapters/<id>.txt from the translated chunks (fully-translated "
             "chapters only; free). translate-commit does this automatically — use this "
             "to repair or backfill an older project.",
    )
    add_project(cbp)
    add_chapters(cbp)

    ep = sub.add_parser("epub", help="Build EPUB from translated chunks")
    add_project(ep)
    ep.add_argument("--title", default=None)
    ep.add_argument("--author", default=None)
    ep.add_argument("--language", default=None)
    ep.add_argument("--target", choices=("kindle", "libre"), default="kindle",
                    help="kindle (default): the KDP upload, links as plain text. libre: the "
                         "free-library download (live links, house license, edition version), "
                         "written under libre/")

    # site-export -----------------------------------------------------------
    sxp = sub.add_parser("site-export",
                         help="Copy project.json adaptations and parent_notes into the site "
                              "repo's libros/<site_slug>/ (adaptaciones.md, padres.md)")
    add_project(sxp)
    sxp.add_argument("--site-dir", default=None,
                     help="The site repo checkout (default: site.repo_dir in "
                          "prompts/publish_defaults.json)")
    sxp.add_argument("--dry-run", action="store_true",
                     help="Report what would change without writing")

    # footnotes <action> ----------------------------------------------------
    fn = sub.add_parser("footnotes",
                        help="Reader-footnote beat for imported Gutenberg footnotes "
                             "(translate/apply/drop). Needs `setup --footnotes import`.")
    fn_sub = fn.add_subparsers(dest="action", required=True)
    fnt = fn_sub.add_parser("translate",
                            help="Translate the note bodies on the book's chosen backend "
                                 "(api needs --yes; headless runs a claude -p wave)")
    add_project(fnt)
    fnt.add_argument("--yes", action="store_true",
                     help="Confirm the metered (api-backend) footnote translation "
                          "(approve in a SEPARATE turn first). Ignored on the headless backend.")
    fnt.add_argument("--backend", default="auto",
                     choices=["auto", "api", "headless", "subagent"],
                     help="Translation backend (default: auto = carry forward the chapter "
                          "backend from the run log). 'api' shells to the metered path; "
                          "'headless' runs a headless CLI wave; 'subagent' prints the "
                          "prepare/commit steps (Task workers are orchestrator-driven).")
    fnt.add_argument("--cli", dest="cli", default=None, choices=list(state.HEADLESS_CLIS),
                     help="Headless CLI family when backend=headless "
                          "(default: config headless_cli, else claude)")
    fnt.add_argument("--cli-bin", dest="cli_bin", default=None,
                     help="Headless CLI binary override (default: claude, cursor-agent or codex)")
    fnt.add_argument("--claude-bin", dest="claude_bin", default=None,
                     help="Back-compat alias for --cli-bin (Claude profile)")
    fnt.add_argument(
        "--effort", dest="effort", default=None,
        choices=["low", "medium", "high", "xhigh", "default"],
        help="Per-run Claude --effort override (default: config "
             "headless_effort_footnotes, else high; 'default' emits no --effort flag)",
    )
    fnt.add_argument(
        "--prompt-cache", dest="prompt_cache", default=None,
        choices=["auto", "5m", "1h", "off"],
        help="Per-run Claude prompt-cache TTL (default: config headless_prompt_cache / "
             "auto). auto picks 5m|1h|off from job shapes; off disables caching",
    )
    fnt.add_argument("--provider", default=None)
    fnt.add_argument("--model", default=None)
    fnt.add_argument("--retranslate", action="store_true",
                     help="Re-translate notes that already have a translated_body")
    fntp = fn_sub.add_parser("translate-prepare",
                             help="Subagent path: render a prompt per footnote batch + a manifest "
                                  "(no spend); then spawn translator subagents and translate-commit")
    add_project(fntp)
    fntp.add_argument("--retranslate", action="store_true",
                      help="Re-prepare notes that already have a translated_body")
    fntc = fn_sub.add_parser("translate-commit",
                             help="Parse the footnote batch drafts into footnotes.json (idempotent)")
    add_project(fntc)
    fna = fn_sub.add_parser("apply",
                            help="Free: convert surviving [FOOTNOTE:N] tokens into reader "
                                 "footnotes and rebuild the EPUB (needs alignments)")
    add_project(fna)
    fnd = fn_sub.add_parser("drop",
                            help="Free: strip [FOOTNOTE:N] tokens from source.txt + chapters "
                                 "and delete footnotes.json (the Step 0 'drop' choice)")
    add_project(fnd)

    # align (reader mode) ---------------------------------------------------
    al = sub.add_parser("align",
                        help="Align translated chapters for the reader; print a reader link")
    add_project(al)
    add_chapters(al)
    al.add_argument("--source-lang-code", dest="source_lang_code", default=None,
                    help="Source language code for alignment (default: en)")
    al.add_argument("--target-lang-code", dest="target_lang_code", default=None,
                    help="Target language code (default: config language_code or es)")
    al.add_argument("--reader-host", dest="reader_host", default="localhost",
                    help="Host for the printed reader link (default: localhost)")
    al.add_argument("--reader-port", dest="reader_port", type=int, default=5000,
                    help="Port for the printed reader link (default: 5000)")

    # show-translation (read-back for review) -------------------------------
    stp = sub.add_parser("show-translation",
                         help="Print source+translation for chapters from chunks/*.json "
                              "(read-only; no spend)")
    add_project(stp)
    add_chapters(stp)
    stp.add_argument("--max-chunks", dest="max_chunks", type=int, default=None,
                     help="Cap total chunks returned (default: all) — keeps a sample small")
    stp.add_argument("--no-source", dest="include_source", action="store_false",
                     help="Omit source_text; return only the translation per chunk")

    # status (resume at a glance) -------------------------------------------
    stp2 = sub.add_parser("status",
                          help="Report pipeline progress: translated/pending per chapter, "
                               "saved spawn plan, artifacts (read-only; no spend)")
    add_project(stp2)

    # runs (summarize the run log) ------------------------------------------
    rnp = sub.add_parser("runs",
                         help="Summarize a run from logs/harness_runs.jsonl: command "
                              "timeline, beats, outcomes (read-only)")
    add_project(rnp)
    rnp.add_argument("--run-id", dest="run_id", default=None,
                     help="Run id to summarize (default: the project's most recent run)")

    # log-event (record a qualitative beat in the run log) ------------------
    lep = sub.add_parser("log-event",
                         help="Append a quality/friction beat to logs/harness_runs.jsonl")
    add_project(lep)
    lep.add_argument("--event", required=True,
                     help="Beat name, e.g. approval | backend | spawn_mode | respawn")
    lep.add_argument("--data", default=None,
                     help="JSON object of fields to record, e.g. "
                          "'{\"beat\":\"glossary\",\"decision\":\"approved_first_pass\"}'")

    # config-set (persist once-per-book skill decisions) --------------------
    csp = sub.add_parser(
        "config-set",
        help="Persist a once-per-book skill decision into .harness/config.json "
             "(backend, footnotes_decision, prompt-prefix opt-ins)",
    )
    add_project(csp)
    csp.add_argument("--key", required=True, choices=sorted(flow._CONFIG_SET_KEYS),
                     help="Config key to set")
    csp.add_argument(
        "--value", required=True,
        help="Value to persist. Per key: author=<the book's author>; "
             "backend=api|subagent|headless; "
             "footnotes_decision=keep|drop|none; "
             "headless_cli=auto|claude|cursor|codex (auto = follow the detected host); "
             "headless_effort_{judges,annotations,translate,footnotes}="
             "auto|default|low|medium|high|xhigh; "
             "headless_prompt_cache=auto|5m|1h|off; "
             "triage_headless_cli=auto|claude|cursor|codex (the family the triage "
             "pass runs on, independent of headless_cli; auto = follow "
             "headless_cli instead of the CLI its floor was calibrated on); "
             "triage_worker_model=<model id the triage pass pins, e.g. "
             "cursor-grok-4.6-medium; empty falls back to the model "
             "the confidence floor was calibrated against>; "
             "triage_after_coded=on|off (whether the dashboard chains a triage "
             "wave onto a deterministic rerun); "
             "image_model=<the Codex model image_pass.py generate uses when "
             "neither the job nor --model names one, e.g. gpt-6-luna; several "
             "comma-separated give each candidate of a job a different one>; "
             "always_include_dialogue=on|off|auto; "
             "always_include_image_instructions=on|off|auto "
             "(both stored as true/false/null; auto = on when the book needs it. "
             "Safe to change mid-book — re-run translate-prepare and only "
             "untranslated chunks are re-rendered); "
             "headless_extra_flags=<free text, whitespace-split into argv — "
             "never --bare or --effort>; "
             "review_headless_cli=auto|claude|cursor|codex and "
             "review_worker_model=<model id> (the judge sweep and book-review "
             "synthesis run there when no --cli/--worker-model is passed); "
             "review_concurrency=<whole number, the judge sweep's width>; "
             "vote_headless_cli=auto|claude|cursor|codex and "
             "vote_worker_model=<model id> (the book review's findings vote; "
             "unset = claude / claude-opus-5-6)",
    )

    # defaults (the operator's harness defaults file, pinned per book) --------
    dfp = sub.add_parser(
        "defaults",
        help="Show the decision sheet from prompts/harness_defaults.json (else the "
             "manual example); --apply pins it on this book",
    )
    add_project(dfp)
    dfp.add_argument("--apply", action="store_true",
                     help="Write the pinned values to this book's config and store the "
                          "defaults_applied snapshot")
    dfp.add_argument("--set", dest="sets", action="append", default=None,
                     metavar="SECTION.KEY=VALUE",
                     help="Per-book override, repeatable, e.g. --set flow.sample_size=1-6 "
                          "--set review.concurrency=5")
    dfp.add_argument("--reset", action="store_true",
                     help="Drop this book's earlier --set overrides before applying")

    # captions (backfill [CAPTION] markers into an already-translated book) ---
    cap = sub.add_parser(
        "captions",
        help="Find image captions still rendering as body prose and mark them "
             "with [CAPTION] (dry-run unless --apply)",
    )
    add_project(cap)
    cap.add_argument(
        "--accept-tiers", default=None,
        help="Comma-separated confidence tiers to accept. "
             "A=matches the image's alt text, B=fully italicized paragraph, "
             "C=ALL-CAPS short line, D=short phrase with no terminal punctuation, "
             "E=everything else. Default: A,B (the two that need no human check). "
             "E is never a safe blanket accept — it is where real body prose lands.",
    )
    cap.add_argument(
        "--accept", default=None,
        help="Comma-separated candidate numbers to accept on top of --accept-tiers",
    )
    cap.add_argument(
        "--reject", default=None,
        help="Comma-separated candidate numbers to drop from the selection",
    )
    cap.add_argument(
        "--apply", action="store_true",
        help="Write the markers. Without it the command only reports. "
             "Writes source.txt and chunks/*.json (never chapters/*.txt, which "
             "is regenerated from the chunks); idempotent, so it is safe to re-run.",
    )
    cap.add_argument(
        "--dry-run", action="store_true",
        help="Explicit no-op form of the default behaviour",
    )

    # quotes (backfill [QUOTE] markers into source.txt before translation) ---
    quo = sub.add_parser(
        "quotes",
        help="Find set-off passages (indented verse, named phrases) in source.txt "
             "and mark them [QUOTE]; pre-translation only (dry-run unless --apply)",
    )
    add_project(quo)
    quo.add_argument(
        "--match", action="append", default=None,
        help="A phrase from a passage ingest could not tag (an inscription, a "
             "letter); every block containing it becomes a candidate. Repeatable.",
    )
    quo.add_argument(
        "--accept", default=None,
        help="'all', or comma-separated candidate numbers to mark. Nothing is "
             "marked without it.",
    )
    quo.add_argument(
        "--reject", default=None,
        help="Comma-separated candidate numbers to drop from the selection",
    )
    quo.add_argument(
        "--apply", action="store_true",
        help="Write the markers into source.txt (backup at source.txt.bak-quotes). "
             "Refused once any chunk is translated. Re-run setup afterwards.",
    )
    quo.add_argument(
        "--dry-run", action="store_true",
        help="Explicit no-op form of the default behaviour",
    )

    # archaisms <action> (modernize books: the guided archaism entries) -------
    arc = sub.add_parser(
        "archaisms",
        help="Modernize books: a model applies the guided entries of archaisms.json "
             "to committed chunks (prepare -> fanout -> apply)",
    )
    arc_sub = arc.add_subparsers(dest="action", required=True)
    arp = arc_sub.add_parser("prepare", help="Find pending occurrences; one job per chunk (no spend)")
    add_project(arp)
    add_chapters(arp)
    arp.add_argument("--worker-model", dest="worker_model", default=None)
    arp.add_argument("--cli", dest="cli", default=None, choices=list(state.HEADLESS_CLIS))
    arf = arc_sub.add_parser("fanout", help="Run the prepared jobs as one headless wave")
    add_project(arf)
    arf.add_argument("--concurrency", type=int, default=None)
    arf.add_argument("--effort", default=None,
                     choices=["low", "medium", "high", "xhigh", "default"])
    ara = arc_sub.add_parser("apply", help="Check the answers, apply the replacements, realign")
    add_project(ara)
    ara.add_argument("--no-realign", dest="no_realign", action="store_true")

    # figures <action> (pictures with captions added to a book after its text) --
    fig = sub.add_parser(
        "figures",
        help="Add pictures with captions to a book after its text (plates cut from a scan "
             "by ocr_texts' `ocrt plates`): import -> set/board -> apply",
    )
    fig_sub = fig.add_subparsers(dest="action", required=True)
    fgi = fig_sub.add_parser("import", help="Add figures from a plates.json, each with a "
                                            "suggested chapter and paragraph (no text written)")
    add_project(fgi)
    fgi.add_argument("--plates", required=True,
                     help="ocr_texts' out/plates.json, or a list of {name, image, captions}")
    fgs = fig_sub.add_parser("set", help="Change figures' captions_es, alt_es, place or status")
    add_project(fgs)
    fgs.add_argument("--file", required=True,
                     help="JSON list of {id, captions_es?, alt_es?, alt_en?, chapter_id?, "
                          "anchor_en?, status? (draft|approved)}; anchor_en '@heading' puts "
                          "the picture under the chapter's title")
    fga = fig_sub.add_parser("apply", help="Insert the approved figures (all planned first; "
                                           "one that cannot be placed stops the batch)")
    add_project(fga)
    fga.add_argument("--ids", default=None, help="Comma-separated ids (default: every approved)")
    fga.add_argument("--dry-run", dest="dry_run", action="store_true")
    fgr = fig_sub.add_parser("remove", help="Take inserted figures out again")
    add_project(fgr)
    fgr.add_argument("--ids", required=True, help="Comma-separated ids")
    fgr.add_argument("--dry-run", dest="dry_run", action="store_true")
    fgt = fig_sub.add_parser("status", help="The plan: each figure's place, captions and status")
    add_project(fgt)

    # sentence-edit / chunk-edit (hand fixes, landed as the web UI lands them) --
    sep = sub.add_parser(
        "sentence-edit",
        help="Edit translated sentences as the reader's Save + Apply corrections does: "
             "exact-span patch, corrections_applied.jsonl row, snapshot, realign. The "
             "primary way to fix a slip; see references/edits.md",
    )
    add_project(sep)
    sep.add_argument("--file", default=None,
                     help="JSON list of edits: {chapter, find, replace} or {chapter, es_idx, "
                          "new}; optional chunk_id, es_idx (to scope a find), expect (text "
                          "the sentence must contain), finding "
                          "{eval_name, chunk_id, issue_index}, reason. Write it with the "
                          "Write tool")
    sep.add_argument("--chapter", default=None, help="One edit inline: the chapter id")
    sep.add_argument("--find", default=None, help="One edit inline: text inside one sentence")
    sep.add_argument("--replace", default=None, help="One edit inline: what replaces --find")
    sep.add_argument("--es-idx", dest="es_idx", type=int, default=None,
                     help="One edit inline: the sentence's es_idx (with --new, or to scope --find)")
    sep.add_argument("--new", default=None, help="One edit inline: the whole new sentence")
    sep.add_argument("--dry-run", dest="dry_run", action="store_true",
                     help="Resolve and check every edit; write nothing")
    sep.add_argument("--include-pending", dest="include_pending", action="store_true",
                     help="Also apply the reader's queued Saves in the edited chapters, as "
                          "its Apply corrections button would (refused without this)")
    sep.add_argument("--reader-host", dest="reader_host", default="localhost")
    sep.add_argument("--reader-port", dest="reader_port", type=int, default=5000)

    cep_ = sub.add_parser(
        "chunk-edit",
        help="Fallback: replace spans of one chunk's text as the chunk editor does, for what "
             "no single sentence holds (a dropped heading, a paragraph split, an edit across "
             "sentences). Prefer several sentence-edits",
    )
    add_project(cep_)
    cep_.add_argument("--chunk-id", dest="chunk_id", required=True)
    cep_.add_argument("--file", default=None,
                      help="JSON: a list of {find, replace} spans, or {spans, finding, reason}")
    cep_.add_argument("--find", default=None, help="One span inline: text occurring once")
    cep_.add_argument("--replace", default=None, help="One span inline: its replacement")
    cep_.add_argument("--dry-run", dest="dry_run", action="store_true")
    cep_.add_argument("--purge-pending", dest="purge_pending", action="store_true",
                      help="Discard the reader's queued Saves on this chunk, as the chunk "
                           "editor does (refused without this)")
    cep_.add_argument("--reader-host", dest="reader_host", default="localhost")
    cep_.add_argument("--reader-port", dest="reader_port", type=int, default=5000)

    # --schema on every leaf subcommand. The blocks cost real tokens on every
    # call (status alone is ~2KB), so they are opt-in on success — and, per
    # _stamp_schema, automatic on any error, where the caller most needs the
    # shape. Nested groups (style-guide / glossary / address-map / footnotes)
    # need a recursive walk; adding the flag to a parent *and* a child would
    # conflict on dest="schema".
    _add_schema_flags(parser)

    return parser


def _add_schema_flags(parser: argparse.ArgumentParser) -> None:
    """Add ``--schema`` to every leaf subparser (recursive for nested groups)."""
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for subparser in action.choices.values():
            has_nested = any(
                isinstance(a, argparse._SubParsersAction) for a in subparser._actions
            )
            if has_nested:
                _add_schema_flags(subparser)
                continue
            subparser.add_argument(
                "--schema",
                action="store_true",
                help="Include the _schema block documenting every output key (omitted "
                     "from successful output by default; always present on errors)",
            )


def _resolve_custom_regex(args: argparse.Namespace) -> str | None:
    """Return the effective --custom-regex, reading --custom-regex-file if given.

    A long alternation (curly quotes, ``$``, ``|``, accented letters) is hostile
    to every shell, so it is easier to author in a file than to quote correctly.
    """
    path = getattr(args, "custom_regex_file", None)
    if not path:
        return args.custom_regex
    if args.custom_regex:
        raise HarnessValidationError(
            "--custom-regex and --custom-regex-file are mutually exclusive")
    p = Path(path)
    if not p.exists():
        raise HarnessValidationError(f"--custom-regex-file not found: {path}")
    try:
        regex = p.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise HarnessValidationError(
            f"--custom-regex-file could not be read as UTF-8: {path}"
        ) from exc
    if not regex:
        raise HarnessValidationError(f"--custom-regex-file is empty: {path}")
    return regex


def _dispatch(args: argparse.Namespace):
    """Route a parsed command to its flow function. Returns a dict or an int exit code."""
    cmd = args.command
    if cmd == "setup":
        return flow.setup(
            args.project, url=args.url, epub=args.epub, chapter_pattern=args.chapter_pattern,
            epub_keep_docs=args.epub_keep_docs, epub_drop_docs=args.epub_drop_docs,
            ocr=args.ocr,
            custom_regex=_resolve_custom_regex(args),
            case_sensitive_custom=args.case_sensitive_custom,
            heading_level=args.heading_level, target_language=args.target_language,
            locale=args.locale, provider=args.provider, model=args.model,
            title=args.title, author=args.author, language_code=args.language_code,
            task=args.task, source_language_code=args.source_language_code,
            always_include_dialogue=args.always_include_dialogue,
            always_include_image_instructions=args.always_include_image_instructions,
            front_matter_titles=args.front_matter_titles,
            back_matter_titles=args.back_matter_titles,
            min_chapter_size=args.min_chapter_size,
            auto_strip_boilerplate=args.auto_strip_boilerplate,
            footnotes=args.footnotes,
            groups=args.groups,
        )
    if cmd == "ocr-find":
        return flow.ocr_find(" ".join(args.query))
    if cmd == "group":
        if args.action == "list":
            return flow.group_list(args.project)
        if args.action == "join":
            return flow.group_join(args.project, group=args.group, kind=args.kind,
                                   about=args.about)
        if args.action == "leave":
            return flow.group_leave(args.project, group=args.group)
    if cmd == "precedent":
        return flow.precedent(args.project, rebuild=not args.keep)
    if cmd == "collection-create":
        return flow.collection_create(args.collection, members=args.members, title=args.title,
                                      group=args.group, group_kind=args.group_kind,
                                      parent=args.parent)
    if cmd == "collection-add":
        return flow.collection_add(args.collection, member=args.member, position=args.position,
                                   group_kind=args.group_kind)
    if cmd == "collection-remove":
        return flow.collection_remove(args.collection, member=args.member,
                                      keep_group=args.keep_group)
    if cmd == "collection-reorder":
        return flow.collection_reorder(args.collection, members=args.members)
    if cmd == "collection-status":
        return flow.collection_status(args.collection)
    if cmd == "collection-epub":
        return flow.collection_epub(args.collection, allow_partial=args.allow_partial,
                                    target=args.target)
    if cmd == "style-rule":
        if args.action == "list":
            return flow.style_rule_list(args.project)
        if args.action == "set":
            return flow.style_rule_set(args.project, rule_id=args.rule_id, rule=args.rule,
                                       note=args.note, since=args.since, until=args.until,
                                       triggers=args.triggers)
        if args.action == "remove":
            return flow.style_rule_remove(args.project, rule_id=args.rule_id)
    if cmd in ("split-preview", "split"):
        fn = flow.split_preview if cmd == "split-preview" else flow.split_apply
        return fn(
            args.project, pattern_type=args.chapter_pattern,
            custom_regex=_resolve_custom_regex(args),
            case_sensitive_custom=args.case_sensitive_custom,
            heading_level=args.heading_level,
            min_chapter_size=args.min_chapter_size,
            front_matter_titles=args.front_matter_titles,
            back_matter_titles=args.back_matter_titles,
            auto_detect_front_matter=args.auto_detect_front_matter,
            auto_detect_back_matter=args.auto_detect_back_matter,
            auto_strip_boilerplate=args.auto_strip_boilerplate,
        )
    if cmd == "style-guide":
        if args.action == "prepare-questions":
            return flow.style_guide_prepare_questions(args.project)
        if args.action == "prepare-followups":
            return flow.style_guide_prepare_followups(args.project, answers=args.answers)
        if args.action == "commit-followups":
            return flow.style_guide_commit_followups(args.project, draft=args.draft)
        if args.action == "prepare-draft":
            return flow.style_guide_prepare_draft(args.project, answers=args.answers)
        if args.action == "commit":
            return flow.style_guide_commit(args.project, draft=args.draft,
                                           light_draft=args.light_draft,
                                           reason=args.reason)
    if cmd == "glossary":
        if args.action == "prepare":
            return flow.glossary_prepare(args.project, max_candidates=args.max_candidates)
        if args.action == "commit":
            return flow.glossary_commit(args.project, draft=args.draft, reason=args.reason)
    if cmd == "address-map":
        if args.action == "precheck":
            return flow.address_map_precheck(args.project)
        if args.action == "skip":
            return flow.address_map_skip(args.project)
        if args.action == "prepare":
            return flow.address_map_prepare(args.project, max_chapters=args.max_chapters)
        if args.action == "commit":
            return flow.address_map_commit(args.project, draft=args.draft, reason=args.reason)
        if args.action == "rename":
            return flow.address_map_rename(args.project, draft=args.draft)
    if cmd == "difficulty":
        return flow.difficulty(args.project)
    if cmd == "chunk":
        return flow.chunk(args.project, size=args.size, chapters=args.chapters,
                          per_chapter=args.per_chapter)
    if cmd == "cost":
        return flow.cost(args.project, chapters=args.chapters)
    if cmd == "translate":
        return flow.translate(args.project, yes=args.yes, model=args.model,
                              provider=args.provider, chapters=args.chapters,
                              enable_thinking=args.enable_thinking)
    if cmd == "translate-prepare":
        return flow.translate_prepare(args.project, chapters=args.chapters,
                                      worker_model=args.worker_model,
                                      worker_thinking=args.worker_thinking,
                                      parallelism=args.parallelism, window=args.window,
                                      batch_size=args.batch_size, brief=args.brief)
    if cmd == "translate-commit":
        return flow.translate_commit(args.project, worker_model=args.worker_model,
                                     allow_problems=args.allow_problems)
    if cmd == "translate-fanout":
        chunk_ids = None
        if args.chunk_ids:
            chunk_ids = [c.strip() for c in args.chunk_ids.split(",") if c.strip()]
        return flow.translate_fanout(
            args.project,
            chunk_ids=chunk_ids,
            concurrency=args.concurrency,
            cli=args.cli,
            cli_bin=args.cli_bin,
            claude_bin=args.claude_bin,
            effort=getattr(args, "effort", None),
            cache=getattr(args, "prompt_cache", None),
        )
    if cmd == "retranslate":
        chunk_ids = None
        # `is not None`, not truthiness: `--chunk-ids ""` must reach flow as an EMPTY
        # list (an explicit scope that parsed to nothing → rejected there), not as None
        # (the flag was never passed → the whole project). On a destructive verb those
        # two must never collapse into each other.
        if args.chunk_ids is not None:
            chunk_ids = [c.strip() for c in args.chunk_ids.split(",") if c.strip()]
        return flow.retranslate(args.project, chapters=args.chapters,
                                chunk_ids=chunk_ids, yes=args.yes, archive=args.archive)
    if cmd == "combine":
        return flow.combine(args.project, chapters=args.chapters)
    if cmd == "epub":
        return flow.epub(args.project, title=args.title, author=args.author, language=args.language,
                         target=args.target)
    if cmd == "site-export":
        return flow.site_export(args.project, site_dir=args.site_dir, dry_run=args.dry_run)
    if cmd == "footnotes":
        if args.action == "translate":
            backend = None if args.backend == "auto" else args.backend
            return flow.footnotes_translate(
                args.project, yes=args.yes, backend=backend,
                provider=args.provider, model=args.model,
                retranslate=args.retranslate,
                cli=getattr(args, "cli", None),
                cli_bin=getattr(args, "cli_bin", None),
                claude_bin=getattr(args, "claude_bin", None),
                effort=getattr(args, "effort", None),
                cache=getattr(args, "prompt_cache", None),
            )
        if args.action == "translate-prepare":
            return flow.footnotes_translate_prepare(args.project, retranslate=args.retranslate)
        if args.action == "translate-commit":
            return flow.footnotes_translate_commit(args.project)
        if args.action == "apply":
            return flow.footnotes_apply(args.project)
        if args.action == "drop":
            return flow.footnotes_drop(args.project)
    if cmd == "align":
        return flow.align(args.project, chapters=args.chapters,
                          source_lang_code=args.source_lang_code,
                          target_lang_code=args.target_lang_code,
                          reader_host=args.reader_host, reader_port=args.reader_port)
    if cmd == "show-translation":
        return flow.show_translation(args.project, chapters=args.chapters,
                                     max_chunks=args.max_chunks,
                                     include_source=args.include_source)
    if cmd == "status":
        return flow.status(args.project)
    if cmd == "runs":
        return flow.runs(args.project, run_id=args.run_id)
    if cmd == "log-event":
        return flow.log_event(args.project, event=args.event, data=args.data)
    if cmd == "config-set":
        return flow.config_set(args.project, key=args.key, value=args.value)
    if cmd == "defaults":
        return flow.defaults(args.project, apply=args.apply, sets=args.sets,
                             reset=args.reset)
    if cmd == "captions":
        return flow.captions(args.project, accept_tiers=args.accept_tiers,
                             accept=args.accept, reject=args.reject,
                             apply=args.apply and not args.dry_run)
    if cmd == "archaisms":
        if args.action == "prepare":
            return flow.archaisms_prepare(args.project, chapters=args.chapters,
                                          worker_model=args.worker_model, cli=args.cli)
        if args.action == "fanout":
            return flow.archaisms_fanout(args.project, concurrency=args.concurrency,
                                         effort=args.effort)
        if args.action == "apply":
            return flow.archaisms_apply(args.project, no_realign=args.no_realign)
    if cmd == "quotes":
        return flow.quotes(args.project, match=args.match, accept=args.accept,
                           reject=args.reject, apply=args.apply and not args.dry_run)
    if cmd == "figures":
        return flow.figures(args.project, action=args.action, plates=getattr(args, "plates", None),
                            file=getattr(args, "file", None), ids=getattr(args, "ids", None),
                            dry_run=getattr(args, "dry_run", False))
    if cmd == "sentence-edit":
        return flow.sentence_edit(
            args.project, file=args.file, chapter=args.chapter, find=args.find,
            replace=args.replace, es_idx=args.es_idx, new=args.new, dry_run=args.dry_run,
            include_pending=args.include_pending,
            reader_host=args.reader_host, reader_port=args.reader_port,
        )
    if cmd == "chunk-edit":
        return flow.chunk_edit(
            args.project, chunk_id=args.chunk_id, file=args.file, find=args.find,
            replace=args.replace, dry_run=args.dry_run, purge_pending=args.purge_pending,
            reader_host=args.reader_host, reader_port=args.reader_port,
        )
    raise SystemExit(f"unknown command: {cmd}")


# Commands that wrap a subprocess: they stream the wrapped CLI's output live and return
# a dict carrying ``exit_code`` (via ``flow._stream_result``), or a bare int on a pre-flight
# refusal (``epub`` missing metadata, ``translate`` without ``--yes``). Either way ``main()``
# leaves a FRESH ``last_output.json`` and propagates the wrapped exit code (friction-log #18).
_STREAMING_COMMANDS = ("chunk", "cost", "translate", "epub", "footnotes")


_SCHEMA_SIDECAR = "last_output_schema.json"


def _artifact_harness_dir(args: argparse.Namespace, result: dict) -> Path | None:
    """Resolve ``.harness/`` for the output artifacts, or None when it can't be known."""
    project = getattr(args, "project", None)
    if not project:
        # setup --title (no --project) resolves the dir itself; carry it in result.
        # A collection command writes beside its collection.json instead.
        project_dir_str = None
        if isinstance(result, dict):
            project_dir_str = result.get("project_dir") or result.get("collection_dir")
        if not project_dir_str:
            return None
        project_dir = Path(project_dir_str)
    else:
        project_dir = state.resolve_project_dir(project)
    return state.harness_dir(project_dir)


def _should_inline_schema(args: argparse.Namespace, result: dict) -> bool:
    """Inline ``_schema`` on ``--schema``, soft errors, or a non-zero streaming exit."""
    if getattr(args, "schema", False):
        return True
    if result.get("error"):
        return True
    exit_code = result.get("exit_code")
    return isinstance(exit_code, int) and exit_code != 0


def _stamp_schema(args: argparse.Namespace, result: dict) -> None:
    """Write the schema sidecar and stamp the payload's pointer to it.

    Friction-log #19 (self-documenting keys) vs bambi #4 (read-back tax): the registry
    still lives in ``flow.OUTPUT_SCHEMAS``, but the default transport is a sidecar file
    (``last_output_schema.json``) with ``_schema_path`` / ``_schema_keys`` stamped
    *first* so a stray ``tail`` lands on result fields. ``--schema`` and error
    payloads still inline ``_schema`` (also first) — unlike ``run_judges``, we never
    tell the agent to re-run, because many harness commands mutate.

    **The write lives here, not in ``_write_output_artifact``, so the pointer can never
    outlive the file.** Stamping first and writing later meant a failed write left
    ``_schema_path`` naming a file that was missing — or, worse, the PREVIOUS command's
    sidecar, which is a wrong answer rather than no answer. The file is refreshed for
    every schema-bearing command (inline branch included, so a later Read of it is never
    stale), but the *pointer* is stamped only when this call's write succeeded; otherwise
    the payload falls back to inlining ``_schema`` and stays self-documenting.

    The pointer branch also stamps ``_schema_keys`` — the schema's key NAMES, no
    descriptions. Bambi §3b: result keys differ per verb (``manifest`` / ``chunk_ids`` /
    ``chapters`` / ``aligned``), and reading a whole schema file to learn one name feels
    heavier than guessing, which is how a probe got burned on a ``KeyError``. The names
    are ~5% of the inline block and cover keys the payload itself can never show
    (``error``, ``note``), so the guess has no excuse left. It is the schema's full key
    set, not this payload's: conditionals and flag-gated keys (``--brief``) are listed
    whether or not this run emitted them. Derived from the registry, so it needs no
    maintenance of its own. Not added to the inline branch — ``_schema`` already carries
    them.
    """
    if not isinstance(result, dict):
        return
    cmd = getattr(args, "command", None)
    if not cmd:
        return
    schema = flow.schema_for(cmd, getattr(args, "action", None))
    if not schema:
        return

    # Refresh the sidecar for EVERY schema-bearing command, inline branch included: the
    # file on disk should always describe the command that just ran, and a leftover from
    # the previous one is a wrong answer rather than a missing one.
    sidecar: Path | None = None
    try:
        harness = _artifact_harness_dir(args, result)
        if harness is not None:
            state.ensure_harness_dir(harness.parent)
            path = harness / _SCHEMA_SIDECAR
            path.write_text(json.dumps(schema, indent=2, ensure_ascii=False),
                            encoding="utf-8")
            sidecar = path
    except Exception:  # noqa: BLE001 - unresolvable or unwritable; inline below instead
        sidecar = None

    # Meta keys first (inline `_schema`, or sidecar path + key names) so a stray
    # `tail` lands on result fields. Drop any prior meta so a rebuild stays clean.
    # Only point at a sidecar THIS call wrote — otherwise keep the self-docs inline.
    meta: dict
    if sidecar is None or _should_inline_schema(args, result):
        meta = {"_schema": schema}
    else:
        meta = {"_schema_path": str(sidecar), "_schema_keys": list(schema)}

    rebuilt = dict(meta)
    for key, value in result.items():
        if key in ("_schema", "_schema_path", "_schema_keys"):
            continue
        rebuilt[key] = value
    result.clear()
    result.update(rebuilt)


def _write_output_artifact(args: argparse.Namespace, result: dict) -> None:
    """Mirror a command's JSON result to ``.harness/last_output.json`` (UTF-8).

    The agent reads this file instead of capturing stdout, sidestepping Windows console
    encoding entirely (friction-log #4). Schema docs live beside it in
    ``last_output_schema.json`` (bambi #4), written by ``_stamp_schema`` — which is what
    keeps ``_schema_path`` honest, and keeps the ``OUTPUT_JSON`` pointer below from
    depending on a schema write that has nothing to do with it. Best-effort: the artifact
    must never break a command, so any resolution/write failure is swallowed.
    """
    try:
        harness = _artifact_harness_dir(args, result)
        if harness is None:
            return
        project_dir = harness.parent
        state.ensure_harness_dir(project_dir)
        out = harness / "last_output.json"
        out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"OUTPUT_JSON: {out}", file=sys.stderr)
    except Exception:  # noqa: BLE001 - the artifact is a convenience, never a hard dependency
        pass


# Result keys worth carrying into the run-log timeline — a small whitelist so a
# "command" event stays a compact summary (counts/sizes), never the full payload.
_RESULT_SUMMARY_KEYS = (
    "chapter_count", "source_words", "section_count", "candidate_count",
    "style_guide_loaded", "term_count", "chars", "book_difficulty",
    "suggested_target_size", "usage_summary", "spawn_plan", "counts",
    "rescued_prior_drafts", "shown_chunks", "total_chunks", "error",
    "stage", "spawn_mode_moot", "totals",
    # retranslate: two scalars only. `scope`/`cleared`/`stale_drafts` are
    # deliberately excluded — they are unbounded and the summary stays compact.
    "dry_run", "archived",
)


def _log_command(args: argparse.Namespace, *, status: str, duration: float,
                 result: dict | None = None) -> None:
    """Append one ``command`` event to the run log. Best-effort: never raises.

    Fires on every outcome path in ``main()`` (success, wrapped-CLI exit code, or
    a caught error) so the log is a complete timeline of the run. ``log-event``
    is excluded — it writes its own beat and would otherwise double-log.
    """
    cmd = getattr(args, "command", None)
    if cmd in (None, "log-event"):
        return
    try:
        from src.utils.run_logger import log_run_event

        action = getattr(args, "action", None)
        label = f"{cmd} {action}" if action else cmd

        project = getattr(args, "project", None)
        run_id = None
        slug = None
        project_dir_str = result.get("project_dir") if isinstance(result, dict) else None
        if project:
            try:
                project_dir = state.resolve_project_dir(project)
                slug = project_dir.name
                run_id = state.ensure_run_id(project_dir)
            except Exception:  # noqa: BLE001 - never let resolution break logging
                slug = project
        elif project_dir_str:
            try:
                project_dir = Path(project_dir_str)
                slug = project_dir.name
                run_id = state.ensure_run_id(project_dir)
            except Exception:  # noqa: BLE001
                slug = project_dir_str
        elif getattr(args, "collection", None):
            slug = args.collection
        elif getattr(args, "title", None):
            # A `setup --title` that failed before naming its folder: still the book's row.
            slug = state.slugify(args.title)

        fields = {"cmd": label, "status": status, "dur_s": round(duration, 3)}
        if isinstance(result, dict):
            for key in _RESULT_SUMMARY_KEYS:
                if key in result:
                    fields[key] = result[key]

        log_run_event(run_id=run_id, project=slug, event="command", **fields)
    except Exception:  # noqa: BLE001 - logging is a convenience, never a dependency
        pass


# Commands that mean someone is working on the book, and what the library's Recent
# section says about them (src/activity.py). Lookups (``status``, ``runs``, ``cost``)
# and the rebuilds that get run over the whole library (``epub``, ``align``,
# ``combine``) are left out on purpose. A new command counts only once it is here.
_ACTIVITY_KINDS = {
    "setup": "setup", "split": "setup", "style-guide": "setup", "style-rule": "setup",
    "glossary": "setup", "address-map": "setup", "difficulty": "setup", "chunk": "setup",
    "translate": "translation", "translate-prepare": "translation",
    "translate-fanout": "translation", "translate-commit": "translation",
    "retranslate": "translation", "archaisms": "translation",
    "footnotes": "footnotes", "figures": "images", "captions": "images",
    "quotes": "setup",
    "sentence-edit": "editing", "chunk-edit": "editing",
}
_ACTIVITY_LOOKS = {("style-rule", "list"), ("figures", "status"), ("address-map", "precheck")}


def _stamp_activity(args: argparse.Namespace, result: dict | None) -> None:
    """Stamp the book as worked on, after a command in ``_ACTIVITY_KINDS`` succeeded.

    A command can also report its failure in the result and still exit 0."""
    kind = _ACTIVITY_KINDS.get(args.command)
    if (kind is None or (args.command, getattr(args, "action", None)) in _ACTIVITY_LOOKS
            or getattr(args, "dry_run", False) or getattr(args, "apply", None) is False
            or (result or {}).get("dry_run") or (result or {}).get("error")
            or (result or {}).get("status") == "error"):
        return
    # `setup --title` names its folder only in the result.
    project = (result or {}).get("project_dir") or getattr(args, "project", None)
    if not project:
        return
    try:
        activity.record(state.resolve_project_dir(str(project)), activity.WORKING, kind)
    except FileNotFoundError:
        pass


def _log_outside_edits(args: argparse.Namespace) -> None:
    """Log hand-edits to the book's style/glossary/address map before the
    command runs, so a commit's change-log row diffs against what was really
    on disk. Best-effort, like the run log."""
    project = getattr(args, "project", None)
    if not project:
        return
    try:
        from src.utils import artifact_history
        artifact_history.check_external_edits(state.resolve_project_dir(project))
    except Exception:  # noqa: BLE001 - never block a command over its log
        pass


def main() -> None:
    args = _build_parser().parse_args()
    started = time.monotonic()
    _log_outside_edits(args)
    try:
        result = _dispatch(args)
    except HarnessValidationError as e:
        _log_command(args, status="validation_error", duration=time.monotonic() - started)
        print(f"VALIDATION ERROR — fix every issue below and re-draft:\n{e}", file=sys.stderr)
        sys.exit(1)
    except (json.JSONDecodeError, ValueError) as e:
        # Only a command that reads an agent draft has a draft to fix; a setup
        # that found no chapters is not a JSON problem.
        if isinstance(e, json.JSONDecodeError) or hasattr(args, "draft"):
            _log_command(args, status="parse_error", duration=time.monotonic() - started)
            print(f"DRAFT PARSE ERROR — fix the JSON/format and re-run:\n{e}", file=sys.stderr)
        else:
            _log_command(args, status="error", duration=time.monotonic() - started)
            print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    except FileNotFoundError as e:
        _log_command(args, status="not_found", duration=time.monotonic() - started)
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception:
        _log_command(args, status="unexpected_error", duration=time.monotonic() - started)
        raise

    elapsed = time.monotonic() - started

    if args.command in _STREAMING_COMMANDS:
        # The wrapped CLI's progress/cost already streamed live. Still leave a FRESH
        # structured last_output.json (friction-log #18 — never the previous command's
        # result) and propagate the wrapped exit code so the cost gate keeps its teeth.
        # `result` is a dict carrying exit_code, or a bare int on a pre-flight refusal.
        rc = result["exit_code"] if isinstance(result, dict) else result
        payload = result if isinstance(result, dict) else {"command": args.command, "exit_code": rc}
        _stamp_schema(args, payload)
        _log_command(args, status=("ok" if rc == 0 else f"exit_{rc}"), duration=elapsed,
                     result=payload)
        if rc == 0:
            _stamp_activity(args, payload)
        _write_output_artifact(args, payload)
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        sys.exit(rc)

    if isinstance(result, int):
        # A non-streaming command returning a bare exit code (defensive; none today).
        _log_command(args, status=("ok" if result == 0 else f"exit_{result}"), duration=elapsed)
        sys.exit(result)

    _stamp_schema(args, result)
    _log_command(args, status="ok", duration=elapsed, result=result)
    _stamp_activity(args, result)
    _write_output_artifact(args, result)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
