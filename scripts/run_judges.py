#!/usr/bin/env python3
"""Non-interactive CLI for tailored LLM judges (two backends).

Seven subcommands:

  * ``profile`` — **read-only**. Which CLI, worker model, effort and per-job token
                  baseline a wave would resolve to, and where each answer came
                  from. No spend, no writes, no subprocess. Run it before the
                  backend/CLI question so the gate is asked with the right
                  defaults filled in — ``prepare`` used to be the first command
                  that revealed the worker model, by which point it had already
                  written it into the manifest.
  * ``status``  — **read-only**. Which chapters have a current verdict from each
                  judge, which are stale, and which were never judged. No spend,
                  no writes. Run it first when a request covers more than one
                  chapter: an ``evaluations/<chunk>.json`` file exists as soon as
                  the deterministic evaluators run, so its presence is not
                  evidence that any LLM judge ever looked at the chapter.
  * ``run``     — **API backend**. Run one judge or a named suite over a chunk or
                  chapter NOW, calling the LLM behind a dollar cost gate, and
                  (optionally) persist findings into ``evaluations/<chunk>.json``.
  * ``prepare`` — **subagent backend**, phase 1. Render one prompt file per
                  ``(target, judge)`` plus a manifest, for spawned ``judge-worker``
                  subagents to answer. Zero API spend. Solo entries may also get
                  ``preamble_path`` / ``body_path`` for headless caching.
  * ``fanout``  — **subagent backend**, opt-in headless wave. Bounded ``claude -p``
                  processes write drafts from the prepare manifest (no Task workers).
  * ``commit``  — **subagent backend**, phase 2. Collect the workers' JSON drafts,
                  parse them, and (optionally) persist — identical output to ``run``.
                  ``--brief`` swaps the full ``results[]`` for a counts rollup when a
                  whole-book commit would otherwise flood the turn.
  * ``apply``   — turn **persisted** findings into chunk edits, behind an explicit
                  ``--select``; omit it for a plan-only dry run.

Both backends share the same prompt builder and response parser, so a judge result
is byte-for-byte the same whichever backend produced it.

Cost / usage safety:
  * ``run`` cost-estimates the suite up front; if the estimate exceeds
    ``--cost-limit`` (default $0.50) it refuses to spend and returns
    ``status: "cost_exceeded"`` — re-run with ``--confirm``.
  * ``prepare`` / ``fanout`` / ``commit`` never call a metered API. The gate there
    is the conversational usage check the skill does before spawning N workers
    or running a headless wave.

Every command prints one JSON object. ``_schema`` is opt-in (``--schema``) or on
error; success payloads carry a ``_schema_hint`` instead. All but the two
read-only ones (``profile``, ``status``, which write nothing at all) also mirror
that object to ``<project>/.harness/judges/last_output.json`` (UTF-8) — read it
back from there rather than filtering captured stdout through another
interpreter, which is where the Windows raya mojibake came from.

Examples:
    python scripts/run_judges.py profile --project understood-betsy
    python scripts/run_judges.py status --project understood-betsy
    python scripts/run_judges.py run --project understood-betsy \\
        --judge dialogue --scope chapter:chapter_03
    python scripts/run_judges.py prepare --project understood-betsy \\
        --judge dialogue --scope chapter:chapter_03
    python scripts/run_judges.py fanout --project understood-betsy
    python scripts/run_judges.py commit --project understood-betsy --persist
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import json
import logging
import os
import sys
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Windows captured stdout defaults to the locale codec (cp1252), which mangles
# every raya/guillemet/accent in the JSON we print (harness friction #5). Force
# UTF-8 so dialogue excerpts survive on every platform. The hasattr guard keeps
# this safe under pytest's captured streams, which lack ``reconfigure``.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

# Silence the urllib3/chardet version-mismatch warning ``requests`` emits at
# import time so it can't corrupt the JSON an agent parses (harness friction #4).
warnings.filterwarnings("ignore", message=r".*doesn't match a supported version.*")

# ``apply`` realigns through a BERT model, and huggingface/transformers write
# their download bars and load banners to **stdout** — which would land in the
# middle of the one JSON object every subcommand promises. Quiet them at the
# source; ``_cmd_apply`` additionally redirects that block's stdout to stderr.
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
# ``Warning: You are sending unauthenticated requests to the HF Hub`` on stderr
# during realign. Harmless, but it is the third distinct "stderr noise that isn't
# an error" the judge-review skill has to pre-warn about, and every such line
# trains a reader to skim stderr — which is where the real apply progress goes.
logging.getLogger("huggingface_hub").setLevel(logging.ERROR)

from src import activity  # noqa: E402
from src.judges import (  # noqa: E402
    ScopeError,
    build_targets,
    resolve_suite,
    run_judge_suite,
)
from src.harness import state as hstate  # noqa: E402
from src.harness.profile import resolve_profile  # noqa: E402
from src.judges import subagent  # noqa: E402
from src.judges.context import build_judge_context  # noqa: E402
from src.judges.editorial_judge import (  # noqa: E402
    CONFIDENCE_ORDER,
    DEFAULT_MIN_CONFIDENCE,
    FINDINGS_PER_1000_WORDS,
    MIN_FINDINGS_BUDGET,
)
from src.judges.registry import available_judges  # noqa: E402
from src.judges.subagent import _PREPARE_SCHEMA  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parent.parent

# Derived, never re-typed: argparse choices and the resolver must not be able to
# drift apart (a flag that accepts a level the resolver ignores is how "two
# effort knobs, one inert" happened in the first place).
_HEADLESS_CLIS = hstate.HEADLESS_CLIS
_EFFORT_CHOICES = (*hstate.EFFORT_LEVELS, "default")

_PROFILE_SCHEMA = {
    "status": "'ok' | 'error'",
    "project": "resolved project directory",
    "command": "wave type the profile was resolved for (judges | annotations | translate | footnotes)",
    "host": "detected hosting agent (claude-code | cursor | unknown)",
    "effective": {
        "cli": "launcher family that will run (claude | cursor | codex)",
        "cli_source": "cli | config | host:<host> | fallback[:reason]",
        "worker_model": "model each job runs, including any [effort=…] bracket",
        "worker_model_source": "cli | cursor-cli-config | default:claude",
        "worker_model_resolved": "the full model id the CLI last ran worker_model as, from the "
        "usage logs (how a lagging tier alias shows up: sonnet -> claude-sonnet-5); null when "
        "no logged job says",
        "model_seen": "false when no successful job of THIS wave type on this model and cli "
        "is logged in this book or any other — the quote beside it is then borrowed, see "
        "warnings. Says nothing about other wave types",
        "effort": "resolved effort level, or null for none",
        "effort_source": "cli | cli:default | manifest | manifest:default | config | model-bracket | model-id | cursor-cli-config | default:<command> | unsupported:auto-model",
        "effort_channel": "how the effort reaches the model: argv (claude --effort) | "
        "model_bracket (cursor, base[effort=…]) | model_id (cursor, the id names its "
        "own level, e.g. grok-4.7-medium) | none (nothing carries it)",
        "baseline_tokens": "fixed per-job INPUT token overhead used by the consent estimate, for "
        "this cli and, when it has logged jobs, this model",
        "baseline_source": "'default: N (probe)' | 'measured: median of N logged <cli> <model> "
        "jobs[ across books]' | 'measured: median of N logged <cli> jobs including other models (too "
        "few <model> rows yet)'",
        "output_ratio": "median output tokens per prompt token for this model, or null until "
        "three jobs on it are logged — never borrowed from another model",
        "output_ratio_source": "where output_ratio came from, or why it is null",
        "warnings": "non-fatal notices (missing binary, Claude alias on cursor, CLI flip vs "
        "prior waves, a worker model with no logged jobs)",
    },
    "next": "suggested next command",
}

_RUN_SCHEMA = {
    "status": "'ok' | 'cost_exceeded' | 'error'",
    "backend": "'api'",
    "project": "resolved project directory",
    "scope": "the --scope argument that was resolved",
    "judges": "list of judge names that ran",
    "estimated_cost": "coarse USD pre-run estimate (guardrail, not an invoice)",
    "run_header": "reproducibility metadata: judge versions, prompt hashes, model, git_commit",
    "summary": "aggregate_results() rollup across all (judge x target) results",
    "results": "per (target, judge): target_id, judge, passed, score, issues[], metadata",
    "persisted_dir": "directory the --persist files were written to, else null",
    "persisted": "evaluations/*.json FILENAMES (join with persisted_dir) written when "
    "--persist is set, else null",
    "persist_errors": "list of '<chunk>/<judge>: <error>' strings for any failed persists, else null",
}

_STATUS_SCHEMA = {
    "status": "'ok' | 'error'",
    "project": "resolved project directory",
    "totals": "chapters (whole book), chapters_in_scope, chunks, translated (chunks with prose)",
    "judges": "per status group ('coded' = the deterministic evaluators, then one per judge): "
    "state ('done' | 'partial' | 'stale' | 'not_run', rolled up from chunks — any stale chunk "
    "makes the group stale), chunks{fresh,stale,missing}, chapters{stale,partial,not_run,done} "
    "(the chapter ids in each bucket — this is the 'what's left' answer), last_run, "
    "worker_models, and stale_basis{flag,hash,mtime} when anything is stale",
    "wave": "--drafts only: the prepared manifest's mtime plus {written, pending} draft "
    "counts and pending_ids — whether a fan-out has actually started/finished",
    "needs": "per group that still owes work, how many chapters are in each owed bucket "
    "(stale / partial / not_run). The ids themselves are in judges[<group>].chapters — this "
    "is the headline, not a second copy of them. Absent for a group that owes nothing",
    "warnings": "notes that change how the numbers should be read (deterministic-only "
    "evaluation files; stale verdicts decided by mtime rather than content hash), else null",
    "next": "one sentence naming the most useful command to run next",
    "chapters": "--detail only: per chapter {id, chunks, translated} plus, per group, "
    "{state, at, worker_model, backend} and — for a stale/partial verdict — chunk_ids (the "
    "chunks responsible), basis ('flag' = an apply stale-stamped it, 'hash' = the translation's "
    "content hash moved, 'mtime' = a pre-eval_runs file judged by timestamp, which is a "
    "suspicion rather than proof) and stale_reason",
}

_MARK_APPLIED_SCHEMA = {
    "status": "'ok' | 'error'",
    "mode": "'dry_run' (nothing written) | 'marked'",
    "project": "resolved project directory",
    "judges": "judges whose applied rows were considered (null = every judge in the log)",
    "scopes": "the --scope args resolved (default ['book'])",
    "rows": "judge:* rows in corrections_applied.jsonl for chunks in scope",
    "matched": "rows that matched a finding still persisted in evaluations/<chunk>.json — same "
    "judge and message, the row's original_es equal to the finding's stripped location and "
    "corrected_es to its stripped suggestion, and the verdict run (judges[<judge>].executed_at) no later than the "
    "row's applied_at, so a same-worded finding from a LATER re-run is never marked",
    "already_marked": "matched findings that already carry a mark (human or applied); left alone",
    "marked": "`applied` marks written (0 on --dry-run; see would_mark)",
    "would_mark": "--dry-run: how many marks a real run would write",
    "unmatched": "rows with no persisted finding to mark — usually because the judge re-ran since "
    "the apply (its new verdict no longer holds the finding) or the row came from a manual edit",
    "by_judge": "{judge: {rows, matched, already_marked, marked|would_mark, unmatched}}",
    "warnings": "non-fatal notes (e.g. a --judge with no rows in scope), else null",
}

_APPLY_SCHEMA = {
    "status": "'ok' | 'error' | 'partial'",
    "mode": "'plan' (nothing changed) | 'applied' | 'realign' (--realign-only: no text changed)",
    "project": "resolved project directory",
    "judge": "the single judge considered, or null when --judge was repeated (see judges)",
    "judges": "every judge whose persisted findings were considered, in the order applied",
    "scopes": "the --scope args resolved ('chunk:<id>' | 'chapter:<id>' | 'book')",
    "applicable": "plan mode: {id, judge, qualified_id, chunk_id, chapter_id, rule, severity, "
    "old, new, char_start, char_end} for each finding that is a clean, uniquely-locatable text "
    "swap. 'id' is bare ('<chunk_id>#<i>'); 'qualified_id' prefixes the judge and is what "
    "--select needs when both judges have a finding with the same bare id",
    "manual": "plan mode: {id, judge, qualified_id, chunk_id, chapter_id, rule, severity, reason, "
    "excerpt, suggestion, message} for findings withheld from auto-apply (reason: no_suggestion | "
    "no_excerpt | suggestion_equals_excerpt | suggestion_not_literal | suggestion_placeholder ('N/A' "
    "and friends — the judge means 'no fix', so a swap would delete the line) | excerpt_not_found | "
    "excerpt_ambiguous | suggestion_restates_context | suggestion_adds_ellipsis (elides text it is "
    "not replacing) | suggestion_too_long | suggestion_too_short (a span rewrite does not grow or "
    "shrink that far — it is quoting or dropping prose) | suggestion_unbalanced_raya (the splice "
    "would leave a closing inciso raya with nothing opened) | mixed_register_remains (an "
    "inconsistent-address fix that leaves the form it replaces standing elsewhere in the chunk))",
    "chunks_without_findings": "target chunks with no persisted findings for any requested judge",
    "applied": "applied mode: fix ids that were actually applied",
    "already_applied": "applied mode: selected ids whose exact edit is already in the chunk, "
    "proved by a corrections_applied.jsonl row OR by a .chunk_edits/ snapshot. The snapshot path "
    "is what makes a retry after an interrupted run resume (the audit log may not have been "
    "written yet) instead of reporting the applied ids as manual/excerpt_not_found",
    "manual_ids": "error: selected ids the plan classified as manual (see manual[].reason)",
    "unknown_ids": "error: selected ids that match no finding in scope",
    "ambiguous_ids": "error: bare selected ids that exist for more than one requested judge — "
    "re-select them as '<judge>:<chunk_id>#<i>'",
    "failed": "applied mode: selected fix ids that did not locate (omitted when empty)",
    "chapters_realigned": "applied mode: chapters recombined + realigned. Includes chapters "
    "realigned as *repair* — an already-applied edit whose alignment is older than its chunks "
    "means an earlier run was interrupted before its realign step (see warnings)",
    "chapters_pending_realign": "--no-realign: chapters whose chapters/*.txt and alignment are "
    "now stale and must be realigned later ('apply --realign-only'), else null",
    "epub": "applied mode: rebuilt EPUB path, or null if not requested / nothing changed / the "
    "build failed (see warnings; the text changes stand)",
    "stale_marked": "applied mode: chunks whose persisted evaluation was stale-stamped. The flag "
    "is written at the TOP LEVEL of evaluations/<chunk>.json (stale, stale_since, stale_reason) — "
    "not inside judges[<judge>] beside that judge's score/issues — and stale_reason is "
    "single-valued, so a chunk edited by two judges' applies names only the most recent",
    "applied_marked": "applied mode: `applied` feedback marks written to evaluations/_feedback.jsonl "
    "— one per applied finding (already_applied ones included, so re-running a --select backfills "
    "an apply that predates the mark), skipping any finding already marked. The mark is what hides "
    "an applied finding from the reader; it is a machine label, never counted as precision truth "
    "(that is `resolved`, which only a person writes)",
    "archived_to": "applied mode: corrections_applied.jsonl path (shared reader/judge audit log)",
    "backups": "applied mode: pre-edit chunk backup paths under .chunk_edits/",
    "warnings": "applied mode: non-fatal notes (e.g. a fix that no longer located), else null",
}


# The context builder lives in ``src/judges/context.py`` so the dashboard's
# Review tab runs judges against exactly the same inputs (address map included)
# as this CLI. Kept aliased here because ``_build_judge_context`` is what both
# subcommands below and the address-map tests call.
_build_judge_context = build_judge_context


def _find_project(arg: str) -> Path | None:
    """Project dir for ``--project``: a path, a flat slug, or a nested one.

    ``harness.state.resolve_project_dir`` is the one lookup, so a book filed
    under a grouping folder (``projects/.macdonald/photogen-nycteris``) answers
    to its bare slug here exactly as it does to ``harness.py``. The local
    version checked ``projects/<id>`` and stopped, so every grouped book's first
    command of a session returned "Project not found" and cost a round-trip of
    listing the grouping folders by hand.
    """
    try:
        return hstate.resolve_project_dir(arg)
    except FileNotFoundError:
        return None


def _resolve_project(arg: str) -> Path:
    found = _find_project(arg)
    if found is not None:
        return found
    raise SystemExit(
        json.dumps(
            {
                "status": "error",
                "error": f"Project not found: {arg!r} (looked for a directory, "
                f"projects/{arg}, and projects/*/{arg}).",
            },
            ensure_ascii=False,
        )
    )


# Scope kinds `build_targets` understands. Used only to tell an untagged scope
# ("chapter:chapter_03", "book") from a judge-tagged one ("address:chapter:…").
_SCOPE_KINDS = frozenset({"book", "chunk", "chapter", "sentences", "flags", "findings"})

# A judge named after a scope kind would make "<name>:<id>" mean two things and
# the tag rule below would silently mis-route it. Fail at import, not in a wave.
_SCOPE_KIND_COLLISIONS = sorted(_SCOPE_KINDS.intersection(available_judges()))
if _SCOPE_KIND_COLLISIONS:  # pragma: no cover - guards a registry mistake
    raise RuntimeError(
        f"judge name(s) collide with --scope kinds: {_SCOPE_KIND_COLLISIONS}; "
        "rename the judge — '<name>:<id>' cannot mean both a tag and a scope"
    )


def _resolve_judge_names(args: argparse.Namespace) -> list[str]:
    """``--judge`` (repeatable) XOR ``--suite`` -> the ordered judge list.

    argparse cannot express "repeatable XOR", so the group is gone and the rule
    is enforced here: exactly one of the two, duplicates in ``--judge`` collapsed
    but order kept (it decides manifest entry order).

    Raises:
        ValueError: neither flag, both flags, or an unknown suite/judge.
    """
    judges = list(args.judge or [])
    if judges and args.suite:
        raise ValueError("--judge and --suite are mutually exclusive; pass one or the other")
    if not judges and not args.suite:
        raise ValueError(
            "one of --judge (repeatable) or --suite is required; judges: "
            f"{', '.join(available_judges())}"
        )
    if args.suite:
        return resolve_suite(args.suite)
    names = list(dict.fromkeys(judges))
    unknown = [n for n in names if n not in available_judges()]
    if unknown:
        raise ValueError(
            f"Unknown judge(s): {unknown}. Available judges: {', '.join(available_judges())}"
        )
    return names


def _split_scope_tag(scope: str) -> tuple[str | None, str]:
    """Split ``'<judge>:<scope>'`` into ``(judge, scope)``; untagged -> ``(None, scope)``.

    A scope whose first segment is a known scope kind is untagged — everything
    else is read as a judge tag, so a typo surfaces as "unknown judge" rather
    than as an unknown scope kind three frames deeper. Tags are matched
    case-insensitively (kinds already were); ``ADDRESS:chapter:…`` binds the
    same as ``address:chapter:…``.
    """
    scope = scope.strip()
    head = scope.partition(":")[0].strip().lower()
    if head in _SCOPE_KINDS:
        return None, scope
    judge, sep, rest = scope.partition(":")
    return judge.strip().lower(), rest.strip() if sep else ""


def _scopes_by_judge(scopes: list[str], judge_names: list[str]) -> dict[str, list[str]]:
    """Bind each ``--scope`` to the judge(s) it applies to.

    Untagged scopes apply to every named judge (today's meaning, unchanged); a
    ``'<judge>:<scope>'`` tag binds to that judge alone. A tag naming a judge this
    run does not include is an **error** — silently dropping it would stage a
    manifest that quietly judged less than the operator asked for, which is the
    failure this feature exists to prevent.

    Raises:
        ValueError: on a malformed tag, a tag naming a judge outside this run, or
            a judge left with no scope at all.
    """
    by_judge: dict[str, list[str]] = {name: [] for name in judge_names}
    canonical = {name.lower(): name for name in judge_names}
    for raw in scopes:
        tag, scope = _split_scope_tag(raw)
        if tag is None:
            for name in judge_names:
                if scope not in by_judge[name]:
                    by_judge[name].append(scope)
            continue
        if tag not in canonical:
            raise ValueError(
                f"--scope {raw!r}: {tag!r} is neither a scope kind "
                f"({', '.join(sorted(_SCOPE_KINDS))}) nor a judge this run names "
                f"({', '.join(judge_names)}). Add --judge {tag}, or drop the tag to "
                "apply the scope to every judge."
            )
        if not scope:
            raise ValueError(
                f"--scope {raw!r}: a judge-tagged scope is '<judge>:<scope>', "
                "e.g. 'address:chapter:chapter_31'"
            )
        key = canonical[tag]
        if scope not in by_judge[key]:
            by_judge[key].append(scope)
    starved = [name for name in judge_names if not by_judge[name]]
    if starved:
        raise ValueError(
            f"no --scope applies to judge(s) {', '.join(starved)}; every named judge "
            "needs at least one scope (tagged, or untagged to cover them all)"
        )
    return by_judge


def _run_scope(scope: str, judge_names: list[str]) -> str:
    """Resolve ``run``'s single ``--scope``.

    ``run`` takes one scope and applies it to every named judge. A tag that
    names the only judge is stripped (prepare copy-paste); any other tag
    would starve a named judge, so it is an error.
    """
    tag, rest = _split_scope_tag(scope)
    if tag is None:
        return scope
    names = [n.lower() for n in judge_names]
    if len(names) == 1 and tag == names[0] and rest:
        return rest
    raise ValueError(
        f"--scope {scope!r}: per-judge scope tags are a `prepare` feature "
        "(it takes repeatable --scope); `run` applies its one --scope to every "
        "judge named. Drop the tag, or use `prepare` for per-judge scopes."
    )


def _tagged_scope_not_for(command: str, scopes: str | list[str] | None) -> str | None:
    """Error text if any scope carries a prepare-only judge tag; else None."""
    if not scopes:
        return None
    items = [scopes] if isinstance(scopes, str) else list(scopes)
    for raw in items:
        if raw is None:
            continue
        if _split_scope_tag(str(raw))[0] is not None:
            return (
                f"--scope {raw!r}: per-judge scope tags are a `prepare` feature "
                f"(it takes repeatable --scope); `{command}` does not bind a scope "
                "to one judge. Drop the tag."
            )
    return None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_judges",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_select(p: argparse.ArgumentParser, *, multi_scope: bool = False) -> None:
        """Project + judge/suite + scope + model/provider — shared by run & prepare.

        ``multi_scope`` (prepare only) lets ``--scope`` repeat, so several chapters
        render into one manifest and a single ``commit`` collects them all.
        """
        p.add_argument("--project", required=True, help="Project id (under projects/) or path")
        # NOT a mutually-exclusive group: argparse can express "one of these two"
        # or "repeatable", but not "repeatable XOR", and --judge has to repeat —
        # asking for both judges used to cost two full prepare/spawn/commit
        # cycles. The XOR is enforced by hand in _resolve_judge_names.
        p.add_argument(
            "--judge",
            action="append",
            default=None,
            metavar="JUDGE",
            help=f"Judge to run (one of: {', '.join(available_judges())}). Repeatable: "
            "pass --judge twice to run both from ONE invocation. Mutually exclusive "
            "with --suite; one of the two is required.",
        )
        p.add_argument(
            "--suite",
            default=None,
            help="Named suite of judges (e.g. 'default', 'prose'). Mutually exclusive "
            "with --judge; one of the two is required.",
        )
        if multi_scope:
            p.add_argument(
                "--scope",
                required=True,
                action="append",
                metavar="SCOPE",
                help="Target scope: 'chunk:<chunk_id>', 'chapter:<chapter_id>', "
                "'chapter:<first>..<last>' (inclusive range, the same form status takes) "
                "or 'book'. "
                "Repeatable — pass --scope multiple times to stage several chapters "
                "in one manifest for a single commit. Prefix a scope with a judge name "
                "('--scope address:chapter:chapter_31') to bind it to that judge alone; "
                "untagged scopes apply to every named judge. That is how one manifest "
                "carries dialogue over ten chapters and address over the eight that "
                "still owe a verdict, instead of a union that re-judges clean work.",
            )
        else:
            p.add_argument(
                "--scope",
                required=True,
                help="Target scope: 'chunk:<chunk_id>', 'chapter:<chapter_id>', "
                "'chapter:<first>..<last>' (inclusive range) or 'book'",
            )
        p.add_argument("--model", default=None, help="Judge model id override")
        p.add_argument("--provider", default=None, help="Judge provider override")
        p.add_argument(
            "--max-findings-per-1000",
            dest="max_findings_per_1000",
            type=int,
            default=None,
            help=f"Editorial judge only: findings the judge may report per 1,000 "
            f"translated words (default {FINDINGS_PER_1000_WORDS}; floored at "
            f"{MIN_FINDINGS_BUDGET} for very short chunks). A ceiling, not a target — "
            "raise it when the judge is visibly truncating real defects on long "
            "chunks, lower it to tighten an untuned book. Stated in the prompt and "
            "enforced in code, on both backends. Ignored by the other judges.",
        )
        p.add_argument(
            "--min-confidence",
            dest="min_confidence",
            choices=CONFIDENCE_ORDER,
            default=None,
            help=f"Editorial judge only: the lowest confidence a finding may carry "
            f"and survive (default {DEFAULT_MIN_CONFIDENCE}). 'medium' also keeps the "
            "findings the judge marked medium, which the default discards; they "
            "count against the same findings ceiling. Enforced in code, on both "
            "backends. Ignored by the other judges.",
        )

    # profile — read-only "what would this wave run as?" ---------------------
    prof_p = sub.add_parser(
        "profile",
        help="Read-only: the CLI, worker model, effort and token baseline a wave "
        "would resolve to (no spend, no writes, no subprocess)",
    )
    prof_p.add_argument("--project", required=True, help="Project id (under projects/) or path")
    prof_p.add_argument(
        "--command",
        # NOT dest="command" — the subparser itself owns that name, and shadowing
        # it makes every `profile` invocation dispatch to a subcommand called
        # "judges".
        dest="wave_command",
        default="judges",
        choices=["judges", "annotations", "translate", "footnotes"],
        help="Wave type to resolve for (default: judges). Each reads its own "
        "effort key and its own usage log, so the baselines differ.",
    )
    prof_p.add_argument(
        "--cli",
        dest="cli",
        default=None,
        choices=list(_HEADLESS_CLIS),
        help="Preview a candidate CLI instead of the resolved one",
    )
    prof_p.add_argument(
        "--worker-model",
        dest="worker_model",
        default=None,
        help="Preview a candidate worker model instead of the resolved one",
    )
    prof_p.add_argument(
        "--effort",
        dest="effort",
        default=None,
        choices=list(_EFFORT_CHOICES),
        help="Preview a candidate effort instead of the resolved one",
    )
    prof_p.add_argument("--verbose", action="store_true", help="Debug logging")

    # status — read-only coverage report ------------------------------------
    stp = sub.add_parser(
        "status",
        help="Read-only: which chapters have a current judge verdict (no spend)",
    )
    stp.add_argument("--project", required=True, help="Project id (under projects/) or path")
    stp.add_argument(
        "--judge",
        action="append",
        default=None,
        metavar="JUDGE",
        help="Status group to report — 'coded' (the deterministic evaluators) or a judge "
        f"name ({', '.join(available_judges())}). Repeatable; default: all of them.",
    )
    stp.add_argument(
        "--scope",
        action="append",
        default=None,
        metavar="SCOPE",
        help="Narrow the report: 'chapter:<id>', 'chapter:<first>..<last>' (inclusive "
        "range), 'chunk:<id>' or 'book'. Repeatable. Default is the whole book — "
        "'what is left?' is usually a whole-book question. This is a filter over the "
        "chapters that exist, not a target resolver: unlike the other subcommands' "
        "--scope, a chapter with no translated chunks is reported, not an error.",
    )
    stp.add_argument(
        "--detail",
        action="store_true",
        help="Add the per-chapter rows: when each group last ran, which worker model ran "
        "it, and the chunk ids behind a partial/stale verdict. Off by default — the "
        "bucketed chapter lists answer 'what's left?' for a fraction of the tokens.",
    )
    stp.add_argument(
        "--drafts",
        action="store_true",
        help="Also report the prepared manifest's entries with/without a draft — the "
        "read-only answer to 'did the wave start / is it still going?'",
    )
    stp.add_argument("--verbose", action="store_true", help="Debug logging")

    # run — API backend ------------------------------------------------------
    rp = sub.add_parser("run", help="API backend: run judges now (metered, cost-gated)")
    add_select(rp)
    rp.add_argument(
        "--cost-limit",
        type=float,
        default=0.50,
        help="Max estimated USD before --confirm is required (default 0.50)",
    )
    rp.add_argument(
        "--confirm",
        action="store_true",
        help="Proceed even if the estimate exceeds --cost-limit",
    )
    rp.add_argument(
        "--persist",
        action="store_true",
        help="Write findings into evaluations/<chunk>.json (dashboard badges)",
    )
    rp.add_argument("--verbose", action="store_true", help="Debug logging")

    # prepare — subagent backend, phase 1 -----------------------------------
    pp = sub.add_parser(
        "prepare",
        help="Subagent backend: render per-(target,judge) prompts + manifest (no spend)",
    )
    add_select(pp, multi_scope=True)
    pp.add_argument(
        "--cli",
        dest="cli",
        default=None,
        choices=list(_HEADLESS_CLIS),
        help="Headless CLI family this manifest is for (default: config "
        "headless_cli, else the detected host, else claude). Decides the default "
        "worker model AND the per-job token baseline the usage gate quotes — "
        "Cursor's is ~4.4x Claude's, so getting it wrong here understates consent.",
    )
    pp.add_argument(
        "--worker-model",
        dest="worker_model",
        default=None,
        help="Model tier to pin spawned judge-workers to (default: sonnet on "
        "claude, your selected Cursor model on cursor)",
    )
    pp.add_argument(
        "--effort",
        dest="effort",
        default=None,
        choices=list(_EFFORT_CHOICES),
        help="Per-run effort override (default: config headless_effort_judges, "
        "else the per-command default). Delivered as --effort on claude and in "
        "the model's [effort=…] bracket on cursor.",
    )
    pp.add_argument(
        "--batch-size",
        dest="batch_size",
        type=int,
        default=None,
        help="Recommended workers to spawn per wave (default 5)",
    )
    pp.add_argument(
        "--targets-per-worker",
        dest="targets_per_worker",
        type=int,
        default=1,
        help="Group up to N low-dialogue-density targets into one worker prompt to "
        "amortize per-worker overhead (default 1 = one target per worker). "
        "Dialogue-dense targets are always judged solo. Recovery re-prepares should "
        "leave this at 1 so a bad chunk never drags its group-mates.",
    )
    pp.add_argument(
        "--keep-drafts",
        dest="keep_drafts",
        action="store_true",
        help="Don't clear existing worker drafts (re-prepare is otherwise destructive). "
        "Use when re-preparing to recover a manifest without re-spawning workers.",
    )
    pp.add_argument(
        "--quiet",
        action="store_true",
        help="Omit the manifest echo from stdout, keeping manifest_path + usage_summary. "
        "The manifest was just written to disk and `fanout` reads it from there, so the "
        "echo (4 absolute paths per entry) is pure duplication on the headless path. Task "
        "workers need the paths — don't use --quiet for that branch.",
    )
    pp.add_argument("--verbose", action="store_true", help="Debug logging")

    # fanout — subagent backend, headless wave (opt-in) ---------------------
    fp = sub.add_parser(
        "fanout",
        help="Headless CLI wave for prepare drafts (opt-in; no Task workers)",
    )
    fp.add_argument("--project", required=True, help="Project id (under projects/) or path")
    fp.add_argument(
        "--target-ids",
        dest="target_ids",
        default=None,
        help="Comma-separated target_id / batch_id values to run "
        "(default: all manifest entries still lacking a draft)",
    )
    fp.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="Max parallel headless CLI processes per wave (default: manifest batch_size)",
    )
    fp.add_argument(
        "--cli",
        dest="cli",
        default=None,
        choices=list(_HEADLESS_CLIS),
        help="Headless CLI family (default: the manifest's, else config "
        "headless_cli, else the detected host, else claude)",
    )
    fp.add_argument(
        "--worker-model",
        dest="worker_model",
        default=None,
        help="Override the manifest's pinned worker model for this wave (and "
        "write it back, so `commit` records what actually judged). Fixes a bad "
        "pin without a re-`prepare`, which would destroy drafts in flight.",
    )
    fp.add_argument(
        "--cli-bin",
        dest="cli_bin",
        default=None,
        help="Headless CLI binary override (default: claude, cursor-agent or codex)",
    )
    fp.add_argument(
        "--claude-bin",
        dest="claude_bin",
        default=None,
        help="Back-compat alias for --cli-bin (Claude profile)",
    )
    fp.add_argument(
        "--estimate",
        action="store_true",
        help="Project the wave's token cost from the measured per-job baseline and "
        "print the argv, without spawning anything. Use it to make the usage gate "
        "quote the headless path rather than the API price of the path declined.",
    )
    fp.add_argument(
        "--effort",
        dest="effort",
        default=None,
        choices=list(_EFFORT_CHOICES),
        help="Per-run effort override (default: the manifest's, else config "
        "headless_effort_judges, else the per-command default). On claude this "
        "is the --effort flag and 'default' emits none; on cursor it is written "
        "into the model's [effort=…] bracket, the only channel that CLI has.",
    )
    fp.add_argument(
        "--prompt-cache",
        dest="prompt_cache",
        default=None,
        choices=["auto", "5m", "1h", "off"],
        help="Per-run Claude prompt-cache TTL (default: config headless_prompt_cache / "
        "auto). auto picks 5m|1h|off from job shapes; off disables caching",
    )
    fp.add_argument("--verbose", action="store_true", help="Debug logging")

    # commit — subagent backend, phase 2 ------------------------------------
    cp = sub.add_parser(
        "commit",
        help="Subagent backend: collect worker drafts, parse, optionally persist",
    )
    cp.add_argument("--project", required=True, help="Project id (under projects/) or path")
    cp.add_argument(
        "--persist",
        action="store_true",
        help="Write findings into evaluations/<chunk>.json (dashboard badges)",
    )
    cp.add_argument(
        "--brief",
        action="store_true",
        help="Replace the per-(target,judge) results[] echo with a counts rollup "
        "(results_brief: target_id, judge, score, passed, errors, warnings, info). A "
        "20-chapter commit returns 20 full EvalResults — every finding with its excerpt "
        "and suggestion — which truncates the turn before `persisted` is reached. The "
        "full payload, findings and all, is written to .harness/judges/last_output.json "
        "(UTF-8) either way: Read that file for the finding text instead of filtering "
        "captured stdout.",
    )
    cp.add_argument("--verbose", action="store_true", help="Debug logging")

    # apply — turn approved findings into chunk edits -----------------------
    ap = sub.add_parser(
        "apply",
        help="Apply user-approved judge findings to chunk text (careful, plan-first)",
    )
    ap.add_argument("--project", required=True, help="Project id (under projects/) or path")
    ap.add_argument(
        "--judge",
        action="append",
        default=None,
        metavar="JUDGE",
        help="Judge whose persisted findings to apply (default: dialogue). Repeatable: pass "
        "--judge twice to apply both judges in one run, which realigns once and re-checks each "
        "judge's excerpts against the text the earlier judge left behind. With more than one "
        "judge, --select needs the '<judge>:<chunk_id>#<i>' form for any bare id both judges "
        "have.",
    )
    ap.add_argument(
        "--scope",
        required=True,
        action="append",
        metavar="SCOPE",
        help="Target scope: 'chunk:<chunk_id>', 'chapter:<chapter_id>', "
        "'chapter:<first>..<last>' (inclusive range) or 'book' (the whole "
        "project). Repeatable.",
    )
    ap.add_argument(
        "--select",
        default=None,
        help="Comma-separated fix ids (from the plan's applicable[].id or .qualified_id) to "
        "apply. Omit to preview the plan without changing anything.",
    )
    ap.add_argument(
        "--rebuild-epub",
        dest="rebuild_epub",
        action="store_true",
        help="Rebuild the EPUB after applying (implies recombine + realign; "
        "incompatible with --no-realign)",
    )
    ap.add_argument(
        "--no-realign",
        dest="no_realign",
        action="store_true",
        help="Apply the edits but skip recombine + realign, which loads a BERT model per "
        "chapter. The owed chapters come back in chapters_pending_realign; settle them with "
        "--realign-only. Cannot be combined with --rebuild-epub (the EPUB builds from "
        "chapters/).",
    )
    ap.add_argument(
        "--realign-only",
        dest="realign_only",
        action="store_true",
        help="Change no text: recombine + realign every chapter in scope whose alignment is "
        "older than its chunks. The repair path for an apply that was interrupted before its "
        "realign step, and the way to settle a --no-realign debt. Add --dry-run to see what "
        "would be realigned.",
    )
    ap.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Preview the plan and change nothing, even if --select is given",
    )
    ap.add_argument(
        "--source-lang", dest="source_lang", default="en",
        help="Source language code for realignment (default: en)",
    )
    ap.add_argument(
        "--target-lang", dest="target_lang", default="es",
        help="Target language code for realignment (default: es)",
    )
    ap.add_argument("--verbose", action="store_true", help="Debug logging")

    # mark-applied — backfill `applied` marks from the audit log -------------
    mp = sub.add_parser(
        "mark-applied",
        help="Backfill `applied` feedback marks for judge fixes already in the book "
        "(reads corrections_applied.jsonl; changes no text)",
    )
    mp.add_argument("--project", required=True, help="Project id (under projects/) or path")
    mp.add_argument(
        "--judge",
        action="append",
        default=None,
        metavar="JUDGE",
        help="Only this judge's applied rows (repeatable; default: every judge in the log)",
    )
    mp.add_argument(
        "--scope",
        action="append",
        default=None,
        metavar="SCOPE",
        help="Same grammar as apply; default 'book'. Repeatable.",
    )
    mp.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Report what would be marked and write nothing",
    )
    mp.add_argument("--verbose", action="store_true", help="Debug logging")

    # --schema on every subcommand. The blocks cost real tokens on every call
    # (_APPLY_SCHEMA alone is ~910), so they are opt-in on success — and, per
    # _emit, automatic on any error, where the caller most needs the shape.
    for subparser in sub.choices.values():
        subparser.add_argument(
            "--schema",
            action="store_true",
            help="Include the _schema block documenting every output key (omitted "
            "from successful output by default; always present on errors)",
        )

    return parser


# Set from ``--schema`` in main(). Off by default: see _emit.
_SHOW_SCHEMA = False

# ``profile`` and ``status`` promise "read-only: no spend, NO WRITES" — that is
# the contract the skill runs them under before anything is decided, so they are
# the two commands that must not create a .harness/judges/ on a book that has
# never been judged. Every other command already writes there.
_NO_SIDECAR_COMMANDS = frozenset({"profile", "status"})

# ``.harness/judges/`` for the project this invocation names, resolved once in
# main(). None when --project doesn't resolve (the command is about to fail on
# it anyway) or the command is read-only — the sidecar is a convenience and
# never a hard dependency.
_OUTPUT_DIR: Path | None = None


def _set_output_dir(args: argparse.Namespace) -> None:
    """Point the ``last_output.json`` sidecar at this invocation's project."""
    global _OUTPUT_DIR
    _OUTPUT_DIR = None
    if getattr(args, "command", None) in _NO_SIDECAR_COMMANDS:
        return
    project = getattr(args, "project", None)
    found = _find_project(project) if project else None
    _OUTPUT_DIR = None if found is None else found / ".harness" / "judges"


def _write_output_artifact(payload: dict) -> None:
    """Mirror a command's JSON result to ``.harness/judges/last_output.json`` (UTF-8).

    ``scripts/harness.py`` grew this contract in response to the same friction and
    ``run_judges.py`` never got it: a 20-chapter ``commit`` truncated mid-``results[]``,
    the agent hand-rolled a ``python -c`` filter to recover it, and that filter — not
    this CLI's stdout, which is UTF-8 — was what mangled every raya. A real file on
    disk is `Read`-able and `grep`-able without a second interpreter in the loop, and
    it is what makes ``commit --brief`` safe to use without ``--persist``: dropping
    ``results[]`` from stdout loses nothing when the full payload is written here.

    Written for every command except the two read-only ones (``profile``,
    ``status``), whose whole contract is that they touch nothing.

    Best-effort by design: the artifact must never break a command.
    """
    if _OUTPUT_DIR is None:
        return
    try:
        _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        out = _OUTPUT_DIR / "last_output.json"
        # Never dump `_schema` onto disk — it's the same flood `--brief` exists
        # to stop, just moved to a file the caller is told to Read.
        disk = dict(payload)
        disk.pop("_schema", None)
        out.write_text(json.dumps(disk, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"OUTPUT_JSON: {out}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - a convenience, never a hard dependency
        print(f"warning: could not write last_output.json: {exc}", file=sys.stderr)


def _emit(payload: dict, schema: dict | None = None, *, full: dict | None = None) -> None:
    """Print exactly one JSON object, with ``_schema`` only where it earns its keep.

    The schema blocks are the CLI's self-documentation and they are not free:
    ``_APPLY_SCHEMA`` is ~910 tokens and used to be re-sent on every invocation —
    twice per apply session (plan, then the real run), where it was ~52% of the
    payload an agent had to read. So it is emitted on ``--schema``, and on any
    error, where a caller most needs to know the shape it is looking at. Success
    payloads carry a one-line pointer instead.

    Some payloads arrive with ``_schema`` already embedded by the subagent layer;
    that is normalized here so there is one rule, not two.

    Every payload is also mirrored to ``.harness/judges/last_output.json`` — see
    :func:`_write_output_artifact`. When stdout carries an abridged payload
    (``commit --brief``), pass the unabridged one as ``full`` so the file keeps
    everything the terminal dropped.
    """
    embedded = payload.pop("_schema", None)
    schema = schema if schema is not None else embedded
    if schema is not None:
        if _SHOW_SCHEMA or payload.get("status") == "error" or payload.get("error"):
            payload["_schema"] = schema
        else:
            payload["_schema_hint"] = "re-run with --schema for per-key documentation"
    # ``full`` is the unabridged payload when stdout carries an abridged one
    # (``commit --brief``, ``prepare --quiet``); the sidecar always holds
    # everything the terminal dropped, minus ``_schema`` (stripped on write).
    _write_output_artifact(full if full is not None else payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _cmd_profile(args: argparse.Namespace) -> int:
    """Read-only: what a wave would run as, before anything is rendered.

    Exists so the CLI/preset question can be asked *at* the gate instead of
    discovered after it. Previously the first command that revealed the resolved
    worker model was ``prepare`` — which had already written it into the manifest,
    so correcting it meant a destructive re-``prepare``.

    Touches nothing: no prompts rendered, no manifest, no drafts, no subprocess
    (the auth and model preflights belong to the wave, and each spawns).
    """
    project_dir = _resolve_project(args.project)
    wave = args.wave_command
    prof = resolve_profile(
        project_dir,
        command=wave,
        cli=args.cli,
        worker_model=args.worker_model,
        effort=args.effort,
    )
    payload = {
        "status": "ok",
        "project": str(project_dir),
        "command": wave,
        "host": prof.host,
        "effective": prof.to_payload(),
        "next": (
            f"python scripts/run_judges.py prepare --project {args.project} "
            f"--judge <name> --scope <scope> --cli {prof.cli}"
            if wave == "judges"
            else "feed these values to the matching prepare/fanout command"
        ),
    }
    _emit(payload, _PROFILE_SCHEMA)
    return 0


def _draft_progress(project_dir: Path) -> dict:
    """Manifest entries with a draft vs without — "is the wave still going?".

    A read-only answer to the question that otherwise costs a directory listing
    sorted by mtime and a guess. On 2026-08-26 an announced wave had never
    started, and it took eight minutes and a user prompt to notice; the giveaway
    would have been N prepared entries, zero drafts, and a manifest whose mtime
    had not moved. Keyed by ``_entry_fanout_id`` so a grouped ``batch_id`` entry
    counts once, the same unit ``fanout --target-ids`` takes.
    """
    from src.judges.subagent import _entry_fanout_id

    path = project_dir / ".harness" / "judges" / "manifest.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"manifest_at": None, "note": "no manifest — run `prepare` first"}

    entries = doc.get("entries") or []
    pending = []
    for entry in entries:
        draft = Path(entry.get("draft_path") or "")
        try:
            written = bool(draft.read_text(encoding="utf-8").strip())
        except OSError:
            written = False
        if not written:
            pending.append(_entry_fanout_id(entry) or entry.get("target_id"))
    try:
        at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
    except OSError:  # pragma: no cover - defensive
        at = None
    return {
        "manifest_at": at,
        "drafts": {"written": len(entries) - len(pending), "pending": len(pending)},
        "pending_ids": pending,
        "note": (
            "every prepared entry has a draft — run `commit`"
            if not pending
            else f"{len(pending)} of {len(entries)} entries have no draft yet"
        ),
    }


def _cmd_status(args: argparse.Namespace) -> int:
    """Read-only judge-coverage report: done / stale / partial / not_run."""
    from src.judges.status import StatusScopeError, build_status

    project_dir = _resolve_project(args.project)
    tagged = _tagged_scope_not_for("status", args.scope)
    if tagged:
        _emit(
            {"status": "error", "error": tagged, "scopes": args.scope},
            _STATUS_SCHEMA,
        )
        return 1
    try:
        payload = build_status(
            project_dir,
            judges=args.judge,
            scopes=args.scope,
            detail=args.detail,
        )
    except StatusScopeError as exc:
        _emit(
            {"status": "error", "error": str(exc), "scopes": args.scope},
            _STATUS_SCHEMA,
        )
        return 1
    if args.drafts:
        payload["wave"] = _draft_progress(project_dir)
    _emit(payload, _STATUS_SCHEMA)
    return 0


def _apply_editorial_knobs(args: argparse.Namespace, context: dict) -> str | None:
    """Put ``--max-findings-per-1000`` and ``--min-confidence`` on the judge context.

    The only CLI values that travel in ``context`` rather than as kwargs: both
    are read inside the judge — the ceiling at prompt-render time and again at
    selection time, the floor at selection time — and ``context`` is the one
    thing both backends hand to it. Returns an error string for a non-positive
    ceiling — argparse would otherwise accept 0 and the judge would silently
    fall back to the default, which reads as the flag having been honoured.
    The floor needs no such check: argparse ``choices`` already bounds it.
    """
    confidence = getattr(args, "min_confidence", None)
    if confidence is not None:
        context["editorial_min_confidence"] = confidence
    value = getattr(args, "max_findings_per_1000", None)
    if value is None:
        return None
    if value <= 0:
        return f"--max-findings-per-1000 must be a positive integer (got {value})"
    context["editorial_findings_per_1000"] = value
    return None


def _cmd_run(args: argparse.Namespace) -> int:
    """API backend: cost-gated suite run, optional persist (the original behavior)."""
    project_dir = _resolve_project(args.project)

    try:
        judge_names = _resolve_judge_names(args)
    except ValueError as exc:
        _emit({"status": "error", "error": str(exc)}, _RUN_SCHEMA)
        return 1

    try:
        scope = _run_scope(args.scope, judge_names)
    except ValueError as exc:
        _emit(
            {"status": "error", "error": str(exc), "scope": args.scope},
            _RUN_SCHEMA,
        )
        return 1

    try:
        targets = build_targets(project_dir, scope)
    except (ScopeError, NotImplementedError, FileNotFoundError, ValueError) as exc:
        _emit({"status": "error", "error": str(exc), "scope": scope}, _RUN_SCHEMA)
        return 1

    context, ctx_error = _build_judge_context(
        project_dir, judge_names, args.model, args.provider
    )
    if ctx_error:
        _emit({"status": "error", "error": ctx_error, "scope": scope}, _RUN_SCHEMA)
        return 1
    cap_error = _apply_editorial_knobs(args, context)
    if cap_error:
        _emit({"status": "error", "error": cap_error, "scope": scope}, _RUN_SCHEMA)
        return 1

    outcome = run_judge_suite(
        judge_names,
        targets,
        context,
        cost_limit=args.cost_limit,
        confirm=args.confirm,
    )

    if outcome["status"] == "cost_exceeded":
        _emit(
            {
                "status": "cost_exceeded",
                "backend": "api",
                "project": str(project_dir),
                "scope": scope,
                "judges": judge_names,
                "estimated_cost": outcome["estimated_cost"],
                "cost_limit": outcome["cost_limit"],
                "message": outcome["message"],
            },
            _RUN_SCHEMA,
        )
        return 0

    results = outcome["results"]
    serialized = [r.model_dump(mode="json") for r in results]

    persisted: list[str] | None = None
    persist_errors: list[str] | None = None
    if args.persist:
        from web_ui.evaluations import merge_judge_result

        persisted = []
        persist_errors = []
        for result, payload in zip(results, serialized):
            # Only chunk-keyed results map to an evaluations/<chunk>.json file.
            if result.target_type == "chunk":
                try:
                    path = merge_judge_result(
                        project_dir, result.target_id, result.eval_name, payload
                    )
                    persisted.append(str(path))
                except Exception as exc:  # noqa: BLE001 - persist errors must not corrupt stdout JSON
                    logging.getLogger(__name__).error(
                        "Failed to persist %s/%s: %s", result.target_id, result.eval_name, exc
                    )
                    persist_errors.append(f"{result.target_id}/{result.eval_name}: {exc}")

    _emit(
        {
            "status": "ok",
            "backend": "api",
            "project": str(project_dir),
            "scope": scope,
            "judges": judge_names,
            "estimated_cost": outcome["estimated_cost"],
            "run_header": outcome["run_header"],
            "summary": outcome["aggregated"],
            "results": serialized,
            # Basenames + one directory, matching `commit` — N absolute paths
            # sharing a 95-char prefix is duplication the caller pays for.
            "persisted_dir": str(project_dir / "evaluations") if args.persist else None,
            "persisted": [Path(p).name for p in persisted] if persisted is not None else None,
            "persist_errors": persist_errors,
        },
        _RUN_SCHEMA,
    )
    return 0


def _cmd_prepare(args: argparse.Namespace) -> int:
    """Subagent backend phase 1: render prompts + manifest (no spend)."""
    project_dir = _resolve_project(args.project)

    try:
        judge_names = _resolve_judge_names(args)
        scopes_by_judge = _scopes_by_judge(list(args.scope), judge_names)
    except ValueError as exc:
        _emit({"status": "error", "error": str(exc), "scopes": args.scope}, _PREPARE_SCHEMA)
        return 1

    context, ctx_error = _build_judge_context(
        project_dir, judge_names, args.model, args.provider
    )
    if ctx_error:
        _emit({"status": "error", "error": ctx_error, "scopes": args.scope}, _PREPARE_SCHEMA)
        return 1
    cap_error = _apply_editorial_knobs(args, context)
    if cap_error:
        _emit({"status": "error", "error": cap_error, "scopes": args.scope}, _PREPARE_SCHEMA)
        return 1
    try:
        payload = subagent.prepare(
            project_dir,
            judge_names,
            scopes_by_judge,
            context=context,
            worker_model=args.worker_model,
            batch_size=args.batch_size,
            targets_per_worker=args.targets_per_worker,
            keep_drafts=args.keep_drafts,
            cli=args.cli,
            effort=args.effort,
        )
    except (ScopeError, NotImplementedError, FileNotFoundError, ValueError) as exc:
        _emit({"status": "error", "error": str(exc), "scopes": args.scope}, _PREPARE_SCHEMA)
        return 1

    payload["project"] = str(project_dir)
    if args.quiet:
        full = dict(payload)
        payload["manifest_entries"] = len(payload.pop("manifest", []))
        _emit(payload, full=full)
    else:
        _emit(payload)
    return 0


def _cmd_fanout(args: argparse.Namespace) -> int:
    """Headless CLI wave for prepare drafts (opt-in; no Task workers)."""
    project_dir = _resolve_project(args.project)
    target_ids = None
    if args.target_ids:
        target_ids = [t.strip() for t in args.target_ids.split(",") if t.strip()]
    payload = subagent.fanout(
        project_dir,
        target_ids=target_ids,
        concurrency=args.concurrency,
        cli=args.cli,
        cli_bin=args.cli_bin,
        claude_bin=args.claude_bin,
        estimate=args.estimate,
        effort=getattr(args, "effort", None),
        worker_model=getattr(args, "worker_model", None),
        cache=getattr(args, "prompt_cache", None),
    )
    payload["project"] = str(project_dir)
    _emit(payload)
    return 1 if payload.get("error") else 0


def _cmd_commit(args: argparse.Namespace) -> int:
    """Subagent backend phase 2: collect worker drafts, parse, optionally persist."""
    project_dir = _resolve_project(args.project)
    payload = subagent.commit(project_dir, persist=args.persist)
    payload["project"] = str(project_dir)
    if args.brief and payload.get("results") is not None:
        # stdout gets counts; the sidecar keeps the findings (see _emit's `full`).
        brief = dict(payload)
        brief["results_brief"] = subagent.brief_results(brief.pop("results"))
        _emit(brief, full=payload)
    else:
        _emit(payload)
    return 1 if payload.get("status") == "error" else 0


def _find_all(haystack: str, needle: str) -> list[int]:
    """Every start offset of ``needle`` in ``haystack`` (empty list if absent)."""
    out: list[int] = []
    i = haystack.find(needle)
    while i != -1:
        out.append(i)
        i = haystack.find(needle, i + 1)
    return out


def _restated_after_splice(text: str, records: list[dict]) -> str | None:
    """Post-splice backstop: does ``text`` now repeat prose at a spliced ``new``?

    ``classify_fix`` already rejects suggestions that restate adjacent context,
    but it judges each fix alone against the *pre-edit* text. Two things can
    still slip past it: several selected fixes on one chunk interacting at a
    replacement *boundary*, and ``_resolve_correction_span``'s anchored/
    first-match fallback landing on a span the classifier never validated.
    This re-checks every occurrence of each applied ``corrected_es`` (not just
    the one nearest the pre-edit hint), measuring boundary overlap only — it
    does not scan for interior / between-fix duplication away from those
    edges. Returns the repeated words, or ``None`` when the result is clean.
    """
    from src.judges.fixes import restated_context

    for rec in records:
        new = rec.get("corrected_es") or ""
        old = rec.get("original_es") or ""
        if not new:
            continue
        # Score every hit: the pre-edit offset hint can point at a twin of
        # ``new`` that was already in the chunk while the real splice landed
        # elsewhere (fallback span). Missing that occurrence would green-light
        # a corrupt write.
        for start in _find_all(text, new):
            repeated = restated_context(text, start, start + len(new), new, baseline=old)
            if repeated:
                return repeated
    return None


def _desired_state_holds(chunk_text: str, excerpt: str, suggestion: str) -> bool:
    """True if the chunk already reads the way this fix wants it to.

    A short ``suggestion`` that merely occurs somewhere (``el``, ``dijo``) is not
    enough — it must appear exactly once, and when the excerpt is not itself a
    substring of the suggestion the excerpt must be gone. On its own this cannot
    distinguish "the edit was made" from "the judge's excerpt was never in the
    text and the suggestion happens to occur once", which is why callers also
    require proof that the excerpt once existed.
    """
    if not suggestion:
        return False
    if chunk_text.count(suggestion) != 1:
        return False
    if excerpt and excerpt not in suggestion and excerpt in chunk_text:
        return False
    return True


def _archive_has_edit(
    archived: list[dict], chunk_id: str, excerpt: str, suggestion: str
) -> bool:
    """True if ``corrections_applied.jsonl`` records this exact swap."""
    return any(
        rec.get("chunk_id") == chunk_id
        and (rec.get("original_es") or "").strip() == excerpt
        and (rec.get("corrected_es") or "").strip() == suggestion
        for rec in archived
    )


def _snapshot_proves_edit(
    project_dir: Path, chunk_id: str, excerpt: str, suggestion: str
) -> bool:
    """True if a pre-edit snapshot shows this edit had not been made yet.

    ``.chunk_edits/<chapter>/<chunk>/<ts>.json`` is a verbatim copy of the chunk
    file taken *before* each edit, so a snapshot holding ``excerpt`` but not
    ``suggestion`` proves the excerpt really was in the book and that whatever
    now stands in its place got there by an edit. That is the same thing an
    archive row proves — but the snapshot is written *before* the chunk is saved,
    whereas the archive row is written after, so this is the proof that survives
    a run killed mid-apply. Recovering that case by hand is what the 2026-07-29
    pollyanna friction log (item 1) was about.
    """
    if not excerpt or not suggestion:
        return False
    for snap in sorted((project_dir / ".chunk_edits").glob(f"*/{chunk_id}/*.json")):
        try:
            payload = json.loads(snap.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        text = payload.get("translated_text") if isinstance(payload, dict) else None
        if isinstance(text, str) and excerpt in text and suggestion not in text:
            return True
    return False


def _alignment_is_stale(project_dir: Path, chapter_id: str, chunk_ids: list[str]) -> bool:
    """True if ``alignments/<chapter>.json`` is missing or older than these chunks.

    ``realign_chapter`` writes that file last, so its mtime is the receipt that
    an apply's expensive tail (recombine -> realign) actually ran. A chunk file
    newer than the alignment means an edit landed and the tail did not — either
    because the run was killed, or because it was told ``--no-realign``.
    """
    align_path = project_dir / "alignments" / f"{chapter_id}.json"
    if not align_path.exists():
        return True
    try:
        aligned_at = align_path.stat().st_mtime
    except OSError:
        return True
    for chunk_id in chunk_ids:
        chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
        try:
            if chunk_path.stat().st_mtime > aligned_at:
                return True
        except OSError:
            continue
    return False


def _write_chunk_snapshot(
    project_dir: Path, chapter_id: str, chunk_id: str, chunk_path: Path, ts: str
) -> Path:
    """Copy the pre-edit chunk into ``.chunk_edits/`` (web-UI editor convention).

    Must be called before the edited chunk is saved: these snapshots are the only
    complete record of the pre-edit text, and the sole reason an interrupted
    apply is recoverable. Keeps the last 10 per chunk.
    """
    backup_root = project_dir / ".chunk_edits" / chapter_id / chunk_id
    backup_root.mkdir(parents=True, exist_ok=True)
    backup_path = backup_root / f"{ts}.json"
    backup_path.write_text(chunk_path.read_text(encoding="utf-8"), encoding="utf-8")
    for old_backup in sorted(backup_root.glob("*.json"))[:-10]:
        try:
            old_backup.unlink()
        except OSError:
            pass
    return backup_path


def _load_archived_records(project_dir: Path) -> list[dict]:
    """Read ``corrections_applied.jsonl`` (best effort — it is an audit log)."""
    from src.corrections_apply import CORRECTIONS_APPLIED_FILENAME

    path = project_dir / CORRECTIONS_APPLIED_FILENAME
    if not path.exists():
        return []
    records: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def _rebuild_epub_or_warn(project_dir: Path, warnings: list[str]) -> Path | None:
    """The rebuilt EPUB, or ``None`` with the reason added to ``warnings``.

    The fixes are in the chunks by now, so a build that fails (a missing
    frontispiece, say) must not cost the caller the JSON that says so.
    """
    from src.corrections_apply import rebuild_epub

    try:
        return rebuild_epub(project_dir)
    except Exception as exc:  # noqa: BLE001 - any failed build is one answer
        warnings.append(f"The EPUB was not rebuilt: {exc}")
        return None


def _cmd_apply(args: argparse.Namespace) -> int:
    """Apply user-approved judge findings to chunk text (careful, plan-first).

    Plan-first: without ``--select`` (or with ``--dry-run``) it only *reports*
    which persisted findings are a clean, uniquely-locatable text swap
    (``applicable``) and which are withheld (``manual``) — nothing is written.
    With ``--select`` it applies only the chosen ids, reusing the reader-
    corrections pipeline (backup -> edit -> archive -> recombine -> realign) so
    the edit is logged exactly like other chunk edits, then stale-marks the
    edited chunks' evaluations. The reader's ``corrections.jsonl`` queue is never
    touched.

    Crash consistency: each chunk's snapshot, edit, audit rows and stale stamp
    are finished for that chunk before the next is touched (sequential steps —
    not one fsync/transaction; the pre-edit snapshot is the recovery proof if a
    kill lands mid-sequence). A kill after a chunk finishes leaves a consistent
    *prefix* rather than edits nothing recorded. What a kill can still skip is
    the per-chapter tail (recombine -> realign -> EPUB); a later run detects
    that from the alignment mtime and finishes it. See ``_alignment_is_stale``
    and ``_snapshot_proves_edit``.
    """
    project_dir = _resolve_project(args.project)

    from src.corrections_apply import (
        apply_to_chunk,
        archive_applied_records,
        realign_chapter,
        recombine_chapter,
    )
    from src.judges.fixes import ProposedFix, classify_fix, to_correction_record
    from src.utils.file_io import load_chunk, save_chunk
    from web_ui.evaluations import load_chunk_evaluation, mark_applied, mark_evaluation_stale

    judges: list[str] = list(dict.fromkeys(args.judge or ["dialogue"]))

    # 0. Flag combinations that cannot mean anything. These are emitted as JSON
    #    rather than raised through argparse, which would print usage to stderr
    #    and exit 2 — breaking the one-JSON-object contract every caller parses.
    conflict = None
    if args.no_realign and args.rebuild_epub:
        conflict = (
            "--no-realign cannot be combined with --rebuild-epub: the EPUB is built from "
            "chapters/, which recombine writes. Apply with --no-realign, then run "
            "'apply --realign-only --rebuild-epub'."
        )
    elif args.realign_only and args.select:
        conflict = "--realign-only changes no text, so it cannot take --select."
    elif args.realign_only and args.no_realign:
        conflict = "--realign-only and --no-realign are opposites; pass neither or one."
    if conflict:
        _emit({"status": "error", "error": conflict, "scopes": args.scope}, _APPLY_SCHEMA)
        return 1

    tagged = _tagged_scope_not_for("apply", args.scope)
    if tagged:
        _emit({"status": "error", "error": tagged, "scopes": args.scope}, _APPLY_SCHEMA)
        return 1

    # 1. Resolve scopes -> unique, translated chunk targets (preserve order).
    targets: dict[str, object] = {}
    order: list[str] = []
    chapter_of: dict[str, str] = {}
    try:
        for scope in args.scope:
            for target in build_targets(project_dir, scope):
                if target.target_type != "chunk" or target.id in targets:
                    continue
                targets[target.id] = target
                order.append(target.id)
                chapter_of[target.id] = (
                    target.context.get("chapter_id") or target.id.rsplit("_chunk_", 1)[0]
                )
    except (ScopeError, NotImplementedError, FileNotFoundError, ValueError) as exc:
        _emit({"status": "error", "error": str(exc), "scopes": args.scope}, _APPLY_SCHEMA)
        return 1

    def _chapters_in_order(chunk_ids: list[str]) -> dict[str, list[str]]:
        """chapter_id -> its chunk_ids, in scope order."""
        grouped: dict[str, list[str]] = {}
        for cid in chunk_ids:
            grouped.setdefault(chapter_of.get(cid, ""), []).append(cid)
        return grouped

    # 1b. ``--realign-only``: no findings needed, no text touched. This is the
    #     repair verb — for an apply interrupted before its realign step, and for
    #     settling a --no-realign debt.
    if args.realign_only:
        stale_chapters = [
            chapter_id
            for chapter_id, chunk_ids in _chapters_in_order(order).items()
            if _alignment_is_stale(project_dir, chapter_id, chunk_ids)
        ]
        if args.dry_run:
            _emit(
                {
                    "status": "ok", "mode": "realign", "project": str(project_dir),
                    "judge": None, "judges": [], "scopes": args.scope,
                    "chapters_realigned": [], "chapters_pending_realign": stale_chapters,
                    "epub": None, "warnings": None,
                },
                _APPLY_SCHEMA,
            )
            return 0
        epub_path = None
        with contextlib.redirect_stdout(sys.stderr):
            for i, chapter_id in enumerate(stale_chapters, start=1):
                print(f"[apply] realigning {chapter_id} ({i}/{len(stale_chapters)})")
                recombine_chapter(project_dir, chapter_id)
                realign_chapter(project_dir, chapter_id, args.source_lang, args.target_lang)
            epub_warnings: list[str] = []
            if args.rebuild_epub and stale_chapters:
                epub_path = _rebuild_epub_or_warn(project_dir, epub_warnings)
        _emit(
            {
                "status": "ok", "mode": "realign", "project": str(project_dir),
                "judge": None, "judges": [], "scopes": args.scope,
                "chapters_realigned": stale_chapters,
                "chapters_pending_realign": None,
                "epub": str(epub_path) if epub_path else None,
                "warnings": (epub_warnings or None) if stale_chapters
                else ["Every chapter in scope was already aligned; nothing to repair."],
            },
            _APPLY_SCHEMA,
        )
        return 0

    # 2. Classify every requested judge's persisted findings against the chunk's
    #    current text. Fix ids stay bare (``<chunk_id>#<i>``) so single-judge runs
    #    and every documented example are unchanged, and each finding also carries
    #    a ``qualified_id`` (``<judge>:<chunk_id>#<i>``) — with two judges the same
    #    bare id routinely exists for both, and guessing which one was meant is
    #    not something a text-rewriting command should do.
    applicable: dict[str, tuple[str, str, str, ProposedFix]] = {}
    applicable_list: list[dict] = []
    manual_list: list[dict] = []
    manual_qids: set[str] = set()
    # qualified_id -> everything needed to re-classify it later, to decide whether
    # a selected id is already applied, and to rebuild a lost audit row.
    seen_issues: dict[str, dict] = {}
    bare_index: dict[str, list[str]] = {}
    chunks_without: list[str] = []
    judges_with_findings: set[str] = set()
    warnings_out: list[str] = []

    for chunk_id in order:
        chapter_id = chapter_of[chunk_id]
        chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
        if not chunk_path.exists():
            chunks_without.append(chunk_id)
            continue
        try:
            chunk = load_chunk(chunk_path)
        except Exception as exc:
            warnings_out.append(f"{chunk_id}: failed to load chunk ({exc})")
            chunks_without.append(chunk_id)
            continue
        translated_text = chunk.translated_text or ""
        payload = load_chunk_evaluation(project_dir, chunk_id)
        persisted = payload.get("judges") if isinstance(payload, dict) else None
        found_any = False
        for judge in judges:
            judge_entry = persisted.get(judge) if isinstance(persisted, dict) else None
            issues = judge_entry.get("issues") if isinstance(judge_entry, dict) else None
            if not issues:
                continue
            found_any = True
            judges_with_findings.add(judge)
            for i, issue in enumerate(issues):
                fid = f"{chunk_id}#{i}"
                qid = f"{judge}:{fid}"
                result = classify_fix(issue, translated_text)
                seen_issues[qid] = {
                    "id": fid, "judge": judge, "chunk_id": chunk_id,
                    "chapter_id": chapter_id, "issue": issue, "index": i,
                    "excerpt": result.excerpt or "", "suggestion": result.suggestion or "",
                    "text": translated_text, "rule": result.rule,
                    "severity": result.severity, "message": result.message,
                }
                bare_index.setdefault(fid, []).append(qid)
                entry = {
                    "id": fid, "judge": judge, "qualified_id": qid,
                    "chunk_id": chunk_id, "chapter_id": chapter_id,
                    "rule": result.rule, "severity": result.severity,
                }
                if isinstance(result, ProposedFix):
                    applicable[qid] = (judge, chunk_id, chapter_id, result)
                    applicable_list.append(
                        {
                            **entry,
                            "old": result.excerpt, "new": result.suggestion,
                            "char_start": result.char_start, "char_end": result.char_end,
                        }
                    )
                else:
                    manual_qids.add(qid)
                    manual_list.append(
                        {
                            **entry,
                            "reason": result.reason, "excerpt": result.excerpt,
                            "suggestion": result.suggestion, "message": result.message,
                        }
                    )
        if not found_any:
            chunks_without.append(chunk_id)

    if not judges_with_findings:
        named = "'" + "', '".join(judges) + "'"
        _emit(
            {
                "status": "error",
                "error": f"No persisted {named} findings for the given scope. Run the "
                "judge with --persist first (run/commit) before applying.",
                "scopes": args.scope,
                "chunks_without_findings": chunks_without,
            },
            _APPLY_SCHEMA,
        )
        return 1

    single_judge = judges[0] if len(judges) == 1 else None

    def _report_id(value: str) -> str:
        """Echo an id back in the form the operator can re-select with.

        Bare while one judge is in play (unchanged for every existing caller),
        judge-qualified once more than one is, because that is then the only form
        that unambiguously names a finding.
        """
        if single_judge and value in seen_issues:
            return seen_issues[value]["id"]
        return value

    # 3. Plan mode — report, change nothing.
    if args.dry_run or not args.select:
        _emit(
            {
                "status": "ok", "mode": "plan", "project": str(project_dir),
                "judge": single_judge, "judges": judges, "scopes": args.scope,
                "applicable": applicable_list, "manual": manual_list,
                "chunks_without_findings": chunks_without,
            },
            _APPLY_SCHEMA,
        )
        return 0

    # 4. Apply mode — only the explicitly-selected, applicable ids.
    #
    # Resolve each selected token to one finding first. A qualified id names its
    # judge; a bare id is only usable while it belongs to exactly one of the
    # requested judges.
    selected_tokens = list(dict.fromkeys(s.strip() for s in args.select.split(",") if s.strip()))
    selected_qids: list[str] = []
    ambiguous_ids: list[str] = []
    unknown_ids: list[str] = []
    for token in selected_tokens:
        if token in seen_issues:  # already qualified — qids always contain ':'
            selected_qids.append(token)
            continue
        matches = bare_index.get(token, [])
        if len(matches) == 1:
            selected_qids.append(matches[0])
        elif matches:
            ambiguous_ids.append(token)
        else:
            unknown_ids.append(token)

    # A selected id that isn't applicable is one of three different situations,
    # and only two of them are errors. Check "already applied" first: an id whose
    # edit already landed classifies as ``excerpt_not_found`` (its old text is
    # gone, by design), so a plain manual-list test would report a completed
    # apply as a failure and invite the operator to re-do it.
    archived = _load_archived_records(project_dir)
    already_applied: list[str] = []
    # Already-applied ids the archive has no row for: the edit is in the book and
    # a snapshot proves we made it, but the run that made it died before writing
    # the audit log. Recover the row rather than leave the edit untraceable.
    recovered_qids: list[str] = []
    manual_ids: list[str] = []
    for qid in selected_qids:
        if qid in applicable:
            continue
        known = seen_issues[qid]
        excerpt, suggestion = known["excerpt"], known["suggestion"]
        if _desired_state_holds(known["text"], excerpt, suggestion):
            if _archive_has_edit(archived, known["chunk_id"], excerpt, suggestion):
                already_applied.append(qid)
                continue
            if _snapshot_proves_edit(project_dir, known["chunk_id"], excerpt, suggestion):
                already_applied.append(qid)
                recovered_qids.append(qid)
                continue
        if qid in manual_qids:
            manual_ids.append(qid)
        else:
            unknown_ids.append(qid)

    # A mixed select (good already_applied + one bad id) must still run the
    # repair path below — that is how an interrupted apply recovers. New edits
    # wait for a clean select; do not apply applicable ids alongside bad ones.
    bad_select = bool(manual_ids or unknown_ids or ambiguous_ids)
    pending_ids = (
        [] if bad_select else [qid for qid in selected_qids if qid in applicable]
    )

    # Group selected fixes by chunk, then by judge in the order the judges were
    # requested — one judge's edit can invalidate the next judge's excerpt in the
    # same chunk, so each judge's fixes are re-classified against the text the
    # previous judge left behind rather than against the plan's text.
    by_chunk: dict[str, dict] = {}
    for qid in pending_ids:
        judge, chunk_id, chapter_id, _fix = applicable[qid]
        entry = by_chunk.setdefault(chunk_id, {"chapter_id": chapter_id, "by_judge": {}})
        entry["by_judge"].setdefault(judge, []).append(qid)

    ts = time.strftime("%Y%m%dT%H%M%S")
    applied_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    applied_ids: list[str] = []
    failed_ids: list[str] = []
    affected_chapters: list[str] = []
    archive_path: Path | None = None
    stale_marked: list[str] = []
    backups: list[str] = []
    applied_marked = 0

    def _applied_marks(qids: list[str]) -> list[dict]:
        return [
            {
                "chunk_id": seen_issues[qid]["chunk_id"],
                "eval_name": seen_issues[qid]["judge"],
                "issue_index": seen_issues[qid]["index"],
                "issue": seen_issues[qid]["issue"],
            }
            for qid in qids
        ]

    for chunk_id, entry in by_chunk.items():
        chapter_id = entry["chapter_id"]
        # Judge order comes from the --judge flags, never from the order ids were
        # pasted into --select: which judge edits the chunk first decides whose
        # excerpt can be superseded, so it must be a property of the command.
        judge_batches = [(j, entry["by_judge"][j]) for j in judges if j in entry["by_judge"]]
        chunk_qids = [qid for _judge, qids in judge_batches for qid in qids]
        chunk_path = project_dir / "chunks" / f"{chunk_id}.json"
        if not chunk_path.exists():
            failed_ids.extend(chunk_qids)
            warnings_out.append(f"{chunk_id}: chunk file missing")
            continue
        try:
            chunk = load_chunk(chunk_path)
        except Exception as exc:
            failed_ids.extend(chunk_qids)
            warnings_out.append(f"{chunk_id}: failed to load chunk ({exc})")
            continue

        chunk_records: list[dict] = []
        chunk_applied: list[str] = []
        judges_that_edited: list[str] = []

        for judge, qids in judge_batches:
            text = chunk.translated_text or ""
            items: list[tuple[str, ProposedFix]] = []
            for qid in qids:
                result = classify_fix(seen_issues[qid]["issue"], text)
                if isinstance(result, ProposedFix):
                    items.append((qid, result))
                else:
                    # Usually an earlier judge in this same run rewrote the span;
                    # can also fire if the chunk changed on disk mid-run. Never
                    # fall back to a loose search: that is how a fix lands wrong.
                    failed_ids.append(qid)
                    warnings_out.append(
                        f"{chunk_id}: {_report_id(qid)} ({judge}) no longer applies "
                        f"({result.reason}) — the excerpt is gone (superseded by "
                        "another edit); re-plan and re-select if it is still wanted"
                    )
            if not items:
                continue

            records = [
                to_correction_record(
                    fix, chunk_id=chunk_id, chapter_id=chapter_id,
                    project_id=project_dir.name, judge_name=judge,
                )
                for _qid, fix in items
            ]
            updated, applied_count, applied_indices = apply_to_chunk(chunk, records)
            applied_set = set(applied_indices)

            batch_failed = [items[i][0] for i in range(len(items)) if i not in applied_set]
            batch_applied = [items[i][0] for i in applied_indices]
            if batch_failed:
                failed_ids.extend(batch_failed)
                warnings_out.append(
                    f"{chunk_id}: {applied_count}/{len(records)} selected {judge} fixes located"
                )
            if applied_count == 0:
                continue

            # Never keep a chunk whose spliced text duplicates prose. Checked
            # against every record applied to this chunk so far, so a later
            # judge's batch cannot create a duplication at an earlier one's
            # boundary. Should be unreachable now that classify_fix rejects
            # restating suggestions; it exists so that if it ever isn't, the book
            # is not the thing that finds out.
            candidate = list(chunk_records) + [records[i] for i in applied_indices]
            repeated = _restated_after_splice(updated.translated_text or "", candidate)
            if repeated is not None:
                failed_ids.extend(batch_applied)
                warnings_out.append(
                    f"{chunk_id}: refused to save the {judge} fixes — the result repeats "
                    f"adjacent text ({repeated!r}); those fixes were dropped"
                )
                continue

            chunk = updated
            chunk_records.extend(records[i] for i in applied_indices)
            chunk_applied.extend(batch_applied)
            judges_that_edited.append(judge)

        if not chunk_records:
            continue

        # Everything this chunk needs, before the next chunk is touched:
        # snapshot (pre-edit) -> edit -> audit rows -> stale stamp. Sequential,
        # not atomic: a kill mid-sequence can leave this one chunk partial, but
        # the snapshot (written first) still proves the edit. A kill after this
        # block leaves a consistent prefix of finished chunks.
        backups.append(
            str(_write_chunk_snapshot(project_dir, chapter_id, chunk_id, chunk_path, ts))
        )
        save_chunk(chunk, chunk_path)
        archive_path = archive_applied_records(project_dir, chunk_records, applied_at=applied_at)
        if mark_evaluation_stale(
            project_dir, chunk_id,
            "translated_text edited by judge-review apply "
            f"({', '.join(judges_that_edited)})",
        ) is not None:
            stale_marked.append(chunk_id)
        # Last in the sequence: an applied fix whose finding stays unmarked is
        # shown by the reader forever — in the overflow bin once its quote is
        # gone, or still tinting its sentence when the quote's head survived.
        # `applied`, not `resolved`: see MACHINE_FEEDBACK_TYPES.
        applied_marked += mark_applied(
            project_dir, _applied_marks(chunk_applied),
            note=f"judge-review apply {applied_at}",
        )

        applied_ids.extend(chunk_applied)
        if chapter_id not in affected_chapters:
            affected_chapters.append(chapter_id)
        # A killed run used to leave no trace at all on stdout (the JSON is
        # emitted only at the end). This is how far it got.
        print(
            f"[apply] {chunk_id}: {len(chunk_applied)} fix(es) written + archived",
            file=sys.stderr,
        )

    # An already-applied id is proved in the book (audit row or snapshot) above,
    # so its finding is owed the same mark; an apply that predates the mark, or
    # died before writing it, is settled by re-running the same --select.
    # mark_applied skips anything already marked, so a repeat writes nothing.
    applied_marked += mark_applied(
        project_dir, _applied_marks(already_applied),
        note=f"judge-review apply {applied_at} (already applied)",
    )

    # 5. Repair pass. An id that was *already* applied, in a chapter whose
    #    alignment is older than its chunks, is the signature of a run that died
    #    between the edit and the recombine/realign tail — so finish that run's
    #    work instead of reporting a no-op over a half-finished book.
    resume_chapters: dict[str, list[str]] = {}
    for qid in already_applied:
        info = seen_issues[qid]
        resume_chapters.setdefault(info["chapter_id"], []).append(info["chunk_id"])
    for chapter_id, chunk_ids in resume_chapters.items():
        if chapter_id in affected_chapters:
            continue
        if not _alignment_is_stale(project_dir, chapter_id, chunk_ids):
            continue
        affected_chapters.append(chapter_id)
        if args.no_realign:
            warnings_out.append(
                f"{chapter_id}: the selected edits are already in the chunks, but the alignment "
                "is older than them — the recombine/realign tail never ran (an interrupted "
                "apply, or a prior --no-realign). Deferred again under --no-realign; settle "
                "with --realign-only (see chapters_pending_realign)."
            )
        else:
            warnings_out.append(
                f"{chapter_id}: the selected edits are already in the chunks, but the alignment "
                "is older than them — the recombine/realign tail never ran for this chapter "
                "(an interrupted apply, or --no-realign). Finishing it now: recombine, "
                "realign, re-stale-mark."
            )
        for chunk_id in dict.fromkeys(chunk_ids):
            evaluation = load_chunk_evaluation(project_dir, chunk_id)
            if isinstance(evaluation, dict) and evaluation.get("stale"):
                continue
            if mark_evaluation_stale(
                project_dir, chunk_id,
                "translated_text edited by judge-review apply "
                f"({', '.join(judges)}); stamped by a resumed run",
            ) is not None:
                stale_marked.append(chunk_id)

    # Recover audit rows for edits whose run died before writing them. Only for
    # ids the archive has no row for, so this can never duplicate a row.
    recovered_rows = [
        {
            "chunk_id": seen_issues[qid]["chunk_id"],
            "chapter_id": seen_issues[qid]["chapter_id"],
            "project_id": project_dir.name,
            "original_es": seen_issues[qid]["excerpt"],
            "corrected_es": seen_issues[qid]["suggestion"],
            "chunk_offset_start": None,
            "chunk_offset_end": None,
            "es_idx": None,
            "timestamp": applied_at,
            "source": f"judge:{seen_issues[qid]['judge']}",
            "rule": seen_issues[qid]["rule"],
            "severity": seen_issues[qid]["severity"],
            "message": seen_issues[qid]["message"],
            "recovered": True,
        }
        for qid in recovered_qids
    ]
    if recovered_rows:
        archive_path = archive_applied_records(project_dir, recovered_rows, applied_at=applied_at)
        warnings_out.append(
            f"{len(recovered_rows)} already-applied edit(s) had no audit row — an earlier run "
            "was interrupted before writing one. Recovered from the .chunk_edits/ snapshots and "
            "appended with \"recovered\": true: "
            + ", ".join(_report_id(qid) for qid in recovered_qids)
        )

    # 6-7. The aligner and the EPUB builder print progress to stdout. ``_emit``
    # runs after this block, so stdout stays exactly one JSON object and the
    # chatter is still visible on stderr.
    pending_realign: list[str] = []
    epub_path = None
    if args.no_realign:
        pending_realign = list(affected_chapters)
        affected_chapters = []
    with contextlib.redirect_stdout(sys.stderr):
        for i, chapter_id in enumerate(affected_chapters, start=1):
            print(f"[apply] realigning {chapter_id} ({i}/{len(affected_chapters)})")
            recombine_chapter(project_dir, chapter_id)
            realign_chapter(project_dir, chapter_id, args.source_lang, args.target_lang)

        if args.rebuild_epub and affected_chapters:
            epub_path = _rebuild_epub_or_warn(project_dir, warnings_out)

    if bad_select:
        _emit(
            {
                "status": "error",
                "error": "Selected id(s) are not in the applicable set (unknown, ambiguous "
                "across judges, or classified as manual). Re-check the plan's "
                "applicable[].id / .qualified_id. Already-applied ids still ran the "
                "repair path (audit recovery / resume realign) when owed.",
                "unknown_ids": [_report_id(v) for v in unknown_ids],
                "manual_ids": [_report_id(v) for v in manual_ids],
                "ambiguous_ids": ambiguous_ids,
                "already_applied": [_report_id(qid) for qid in already_applied],
                "applicable_ids": [_report_id(qid) for qid in applicable],
                "chapters_realigned": affected_chapters,
                "chapters_pending_realign": pending_realign or None,
                "epub": str(epub_path) if epub_path else None,
                "stale_marked": stale_marked,
                "applied_marked": applied_marked,
                "archived_to": str(archive_path) if archive_path else None,
                "warnings": warnings_out or None,
            },
            _APPLY_SCHEMA,
        )
        return 1

    # Hard error only when nothing was already done and nothing newly applied.
    # A resume that realigned (or deferred) for already_applied ids is useful
    # work even if every still-pending id failed to locate — report that as
    # partial/ok below, not as a blank failure.
    if not applied_ids and pending_ids and not already_applied:
        _emit(
            {
                "status": "error",
                "mode": "applied",
                "error": "None of the selected fixes were applied — they did not locate in the "
                "current chunk text, or the result was rejected. See warnings.",
                "project": str(project_dir),
                "judge": single_judge,
                "judges": judges,
                "scopes": args.scope,
                "applied": [],
                "already_applied": [_report_id(qid) for qid in already_applied],
                "failed": [_report_id(qid) for qid in failed_ids],
                "chapters_realigned": affected_chapters,
                "chapters_pending_realign": pending_realign or None,
                "epub": str(epub_path) if epub_path else None,
                "stale_marked": stale_marked,
                "applied_marked": applied_marked,
                "archived_to": str(archive_path) if archive_path else None,
                "backups": backups,
                "warnings": warnings_out or None,
            },
            _APPLY_SCHEMA,
        )
        return 1

    apply_status = "partial" if failed_ids else "ok"
    _emit(
        {
            "status": apply_status, "mode": "applied", "project": str(project_dir),
            "judge": single_judge, "judges": judges, "scopes": args.scope,
            "applied": [_report_id(qid) for qid in applied_ids],
            "already_applied": [_report_id(qid) for qid in already_applied],
            "failed": [_report_id(qid) for qid in failed_ids] or None,
            "chapters_realigned": affected_chapters,
            "chapters_pending_realign": pending_realign or None,
            "epub": str(epub_path) if epub_path else None,
            "stale_marked": stale_marked,
            "applied_marked": applied_marked,
            "archived_to": str(archive_path) if archive_path else None,
            "backups": backups,
            "warnings": warnings_out or None,
        },
        _APPLY_SCHEMA,
    )
    return 0


def _iso_second(value: Any) -> datetime | None:
    """An ISO timestamp truncated to the second, or ``None`` if unparseable.

    ``applied_at`` is written to the second and ``executed_at`` to the
    microsecond; comparing them unrounded would call an apply in the same second
    as its verdict "earlier". An aware value is brought to naive local time, the
    form every writer uses today, so the two always compare.
    """
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed.replace(microsecond=0)


def _cmd_mark_applied(args: argparse.Namespace) -> int:
    """Backfill ``applied`` marks for judge fixes already spliced into the book.

    ``apply`` writes the mark itself now; this is for fixes applied before it
    did. Reads the ``judge:*`` rows of ``corrections_applied.jsonl`` and, for
    each, finds the persisted finding it came from. Changes no text.

    A row matches a finding when the judge and message agree, the row's
    ``original_es`` equals the finding's stripped ``location`` and its
    ``corrected_es`` its stripped ``suggestion`` (``classify_fix`` only strips
    them), and the verdict holding the finding ran no later than
    the row was applied. That last test is what keeps a re-run's finding safe: a
    judge re-run after the apply can word a *new* defect identically, and that
    finding is open work, not the one this row fixed.
    """
    project_dir = _resolve_project(args.project)

    from web_ui.evaluations import (
        build_dismissed,
        is_dismissed,
        load_all_feedback_by_chunk,
        load_chunk_evaluation,
        mark_applied,
    )

    scopes = args.scope or ["book"]
    judges = list(dict.fromkeys(args.judge)) if args.judge else None

    in_scope: set[str] = set()
    try:
        for scope in scopes:
            for target in build_targets(project_dir, scope):
                if target.target_type == "chunk":
                    in_scope.add(target.id)
    except (ScopeError, NotImplementedError, FileNotFoundError, ValueError) as exc:
        _emit({"status": "error", "error": str(exc), "scopes": scopes}, _MARK_APPLIED_SCHEMA)
        return 1

    rows = []
    for rec in _load_archived_records(project_dir):
        source = str(rec.get("source") or "")
        if not source.startswith("judge:"):
            continue
        judge = source.split(":", 1)[1]
        if judges is not None and judge not in judges:
            continue
        if rec.get("chunk_id") not in in_scope:
            continue
        rows.append((judge, rec))

    feedback = load_all_feedback_by_chunk(project_dir)
    payloads: dict[str, dict] = {}
    lookups: dict[str, tuple[dict, dict]] = {}
    by_judge: dict[str, collections.Counter] = {}
    marks: list[dict] = []
    queued: set[tuple[str, str, int]] = set()

    for judge, rec in rows:
        chunk_id = rec["chunk_id"]
        tally = by_judge.setdefault(judge, collections.Counter())
        tally["rows"] += 1
        if chunk_id not in payloads:
            payloads[chunk_id] = load_chunk_evaluation(project_dir, chunk_id) or {}
            lookups[chunk_id] = build_dismissed(feedback.get(chunk_id, []))
        entry = (payloads[chunk_id].get("judges") or {}).get(judge)
        issues = entry.get("issues") if isinstance(entry, dict) else None
        run_at = _iso_second(entry.get("executed_at")) if isinstance(entry, dict) else None
        applied_at = _iso_second(rec.get("applied_at") or rec.get("timestamp"))
        if not issues or run_at is None or applied_at is None or run_at > applied_at:
            tally["unmatched"] += 1
            continue
        original = (rec.get("original_es") or "").strip()
        corrected = (rec.get("corrected_es") or "").strip()
        by_key, by_index = lookups[chunk_id]
        # classify_fix only strips location/suggestion, so equality is exact.
        # More than one finding can match a row (templated messages); prefer
        # one still open over counting the row already_marked on the first.
        candidates = [
            (i, issue) for i, issue in enumerate(issues)
            if isinstance(issue, dict)
            and issue.get("message") == rec.get("message")
            and original and original == str(issue.get("location") or "").strip()
            and corrected == str(issue.get("suggestion") or "").strip()
        ]
        if not candidates:
            tally["unmatched"] += 1
            continue
        tally["matched"] += 1
        open_hits = [
            (i, issue) for i, issue in candidates
            if (chunk_id, judge, i) not in queued
            and not is_dismissed(by_key, by_index, judge, i, issue)
        ]
        if not open_hits:
            tally["already_marked"] += 1
            continue
        i, issue = open_hits[0]
        queued.add((chunk_id, judge, i))
        tally["would_mark"] += 1
        marks.append({"chunk_id": chunk_id, "eval_name": judge, "issue_index": i, "issue": issue})

    marked = 0
    if not args.dry_run and marks:
        marked = mark_applied(
            project_dir, marks, note="backfilled by run_judges.py mark-applied",
        )

    def _counts(t: collections.Counter) -> dict:
        out = {
            "rows": t["rows"], "matched": t["matched"],
            "already_marked": t["already_marked"], "unmatched": t["unmatched"],
        }
        # Per judge, "marked" is what was planned; the total below is what was
        # actually written, and a gap between them is reported as a warning.
        out["would_mark" if args.dry_run else "marked"] = t["would_mark"]
        return out

    total = collections.Counter()
    for t in by_judge.values():
        total.update(t)
    payload = {
        "status": "ok",
        "mode": "dry_run" if args.dry_run else "marked",
        "project": str(project_dir),
        "judges": judges,
        "scopes": scopes,
        "rows": total["rows"],
        "matched": total["matched"],
        "already_marked": total["already_marked"],
        "unmatched": total["unmatched"],
        "by_judge": {j: _counts(t) for j, t in sorted(by_judge.items())},
        "warnings": None,
    }
    warnings_out: list[str] = [
        f"--judge {j}: no judge:{j} rows in corrections_applied.jsonl for this scope "
        "(misspelled judge name?)"
        for j in (judges or []) if j not in by_judge
    ]
    if args.dry_run:
        payload["would_mark"] = total["would_mark"]
        payload["marked"] = 0
    else:
        payload["marked"] = marked
        if marked != total["would_mark"]:
            warnings_out.append(
                f"planned {total['would_mark']} marks but wrote {marked}: a mark landed "
                "between the scan and the write (another process marking these findings?)"
            )
    payload["warnings"] = warnings_out or None
    _emit(payload, _MARK_APPLIED_SCHEMA)
    return 0


_DISPATCH = {
    "profile": _cmd_profile,
    "status": _cmd_status,
    "run": _cmd_run,
    "prepare": _cmd_prepare,
    "fanout": _cmd_fanout,
    "commit": _cmd_commit,
    "apply": _cmd_apply,
    "mark-applied": _cmd_mark_applied,
}


def main(argv: list[str] | None = None) -> int:
    global _SHOW_SCHEMA

    args = _build_parser().parse_args(argv)
    if getattr(args, "verbose", False):
        logging.basicConfig(level=logging.DEBUG)
    _SHOW_SCHEMA = bool(getattr(args, "schema", False))
    _set_output_dir(args)
    code = _DISPATCH[args.command](args)
    if code == 0:
        activity.record_cli(args, "review", skip=("profile", "status"))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
