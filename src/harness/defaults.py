"""
The operator's harness defaults: how much of a translate-harness run proceeds unasked.

One per-user file, ``prompts/harness_defaults.json`` (gitignored), says which
choices are made once for every book (backend, worker model, the review stack's
CLI and model, the sample size) and which gates the skill may pass through on
its own (accept the style-guide recommendations, start the sample on glossary
approval, run the book review after a wave). A fresh clone has no user file and
reads ``prompts/harness_defaults.example.json``, in which every flow key
is ``ask``: the skill then behaves exactly as it did before this file existed.
``prompts/harness_defaults.semi-auto.example.json`` is the documented recipe for
a run with a handful of gates.

The file only seeds a book. ``harness.py defaults --apply`` writes the pinned
values through the book's ordinary config keys and stores the merged result as
``defaults_applied`` in ``.harness/config.json``; from then on that snapshot is
the record, so editing the file never changes a book already in flight.

Some gates are not configurable at all: the approvals of the address map, the
style guide and the glossary, the review board, the gate before the rest of the
book, any metered-API spend, a destructive redo, and a hand edit. The skill
states that list; nothing here can turn one of them off.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.harness import state

PROMPTS_DIR = state.REPO_ROOT / "prompts"
DEFAULTS_FILE = PROMPTS_DIR / "harness_defaults.json"
MANUAL_EXAMPLE_FILE = PROMPTS_DIR / "harness_defaults.example.json"
SEMI_AUTO_EXAMPLE_FILE = PROMPTS_DIR / "harness_defaults.semi-auto.example.json"

#: The book config key holding the snapshot ``--apply`` wrote.
APPLIED_KEY = "defaults_applied"
VERSION = 1

ASK = "ask"


class DefaultsError(ValueError):
    """The defaults file is unreadable or invalid; the message names the key."""


# ── schema ─────────────────────────────────────────────────────────────────
#
# Each leaf is a validator: a frozenset of legal values, or one of the
# sentinels below. ``ask`` is legal wherever ASK_OK is part of the spec.

_TEXT = "text"              # any non-empty string
_TEXT_OR_ASK = "text|ask"
_POS_INT = "int>=1"
_POS_INT_OR_ASK = "int>=1|ask"
_BOOL = "bool"
_BOOL_OR_ASK = "bool|ask"
_SAMPLE = "sample"          # ask | recommended | all | a --chapters spec

_SAMPLE_SPEC_RE = re.compile(r"^\d+(-\d+)?(,\d+(-\d+)?)*$")


def _sample_spec_ok(value: str) -> bool:
    """A ``--chapters`` spec: chapters from 1, each range ascending."""
    spec = value.replace(" ", "")
    if not _SAMPLE_SPEC_RE.match(spec):
        return False
    for part in spec.split(","):
        lo, _, hi = part.partition("-")
        if int(lo) < 1 or (hi and int(hi) < int(lo)):
            return False
    return True

SCHEMA: dict[str, dict[str, object]] = {
    "language": {
        "target_language": _TEXT,
        "locale": _TEXT,
    },
    "translate": {
        "backend": frozenset({ASK, "api", "subagent", "headless"}),
        "headless_cli": frozenset({ASK, *state.CLI_VALUES}),
        "worker_model": _TEXT_OR_ASK,
        "worker_thinking": _BOOL_OR_ASK,
        "effort": frozenset({ASK, *state.EFFORT_VALUES}),
        "parallelism": frozenset({ASK, "sequential", "chapter", "all"}),
        "window": _POS_INT_OR_ASK,
        "batch_size": _POS_INT_OR_ASK,
    },
    "review": {
        "headless_cli": frozenset({ASK, *state.CLI_VALUES}),
        "worker_model": _TEXT_OR_ASK,
        "concurrency": _POS_INT_OR_ASK,
        # The coded-checker triage pass the book review runs first. `ask` leaves
        # it on the calibrated pair (src/triage/pass_.py DEFAULT_TRIAGE_*).
        "triage_headless_cli": frozenset({ASK, *state.CLI_VALUES}),
        "triage_worker_model": _TEXT_OR_ASK,
        # The findings vote (src/book_review/vote.py). `ask` leaves it on
        # vote.DEFAULT_VOTE_CLI / DEFAULT_VOTE_MODEL.
        "vote_headless_cli": frozenset({ASK, *state.CLI_VALUES}),
        "vote_worker_model": _TEXT_OR_ASK,
    },
    "flow": {
        # Build the address map without offering it when the book has dialogue.
        "address_map": frozenset({ASK, "build_if_dialogue", "skip"}),
        # Draft the map against the prefilled register instead of asking it.
        "address_register": frozenset({ASK, "accept_prefilled"}),
        # Style guide G1 + G2: write the recommended answers without stopping.
        "style_questions": frozenset({ASK, "accept_recommended"}),
        "sample_size": _SAMPLE,
        # The glossary gate also approves translating the sample.
        "glossary_approval_starts_sample": _BOOL,
        "book_review_after_sample": frozenset({ASK, "auto", "skip"}),
        "book_review_after_full": frozenset({ASK, "auto", "skip"}),
        "synthesis": frozenset({ASK, "auto", "skip"}),
        # book-review: the findings vote and its board (src/book_review/vote.py).
        "findings_vote": frozenset({ASK, "auto", "skip"}),
        "footnotes_translate": frozenset({ASK, "auto"}),
        "epub_after_final_review": frozenset({ASK, "auto"}),
    },
    "limits": {
        # Above either, an auto step stops and asks instead.
        "max_auto_jobs": _POS_INT,
        "max_auto_wall_minutes": _POS_INT,
    },
}

#: What a missing key means: today's behaviour (ask everywhere).
BUILTIN: dict[str, dict[str, Any]] = {
    "language": {"target_language": "Spanish", "locale": "mx"},
    "translate": {k: ASK for k in SCHEMA["translate"]},
    "review": {k: ASK for k in SCHEMA["review"]},
    "flow": {
        **{k: ASK for k in SCHEMA["flow"]},
        "glossary_approval_starts_sample": False,
    },
    "limits": {"max_auto_jobs": 150, "max_auto_wall_minutes": 120},
}

#: Where each pinned value lands in the book's config.
_CONFIG_TARGETS: dict[tuple[str, str], str] = {
    ("translate", "backend"): "backend",
    ("translate", "headless_cli"): "headless_cli",
    ("translate", "worker_model"): "worker_model",
    ("translate", "worker_thinking"): "worker_thinking",
    ("translate", "effort"): state.effort_config_key("translate"),
    ("translate", "parallelism"): "parallelism",
    ("translate", "window"): "parallel_window",
    ("translate", "batch_size"): "batch_size",
    ("review", "headless_cli"): "review_headless_cli",
    ("review", "worker_model"): "review_worker_model",
    ("review", "concurrency"): "review_concurrency",
    ("review", "triage_headless_cli"): "triage_headless_cli",
    ("review", "triage_worker_model"): "triage_worker_model",
    ("review", "vote_headless_cli"): "vote_headless_cli",
    ("review", "vote_worker_model"): "vote_worker_model",
}


def _check_leaf(section: str, key: str, value: object) -> str | None:
    spec = SCHEMA[section][key]
    where = f"{section}.{key}"
    if isinstance(spec, frozenset):
        if not isinstance(value, (str, bool)) or value not in spec:
            return f"{where}: {value!r} is not one of {sorted(spec)}"
        return None
    if spec in (_TEXT_OR_ASK, _POS_INT_OR_ASK, _BOOL_OR_ASK) and value == ASK:
        return None
    if spec in (_TEXT, _TEXT_OR_ASK):
        if not isinstance(value, str) or not value.strip():
            return f"{where}: expected a non-empty string, got {value!r}"
        if spec == _TEXT_OR_ASK and state.unsafe_extra_flag_tokens([value]):
            return f"{where}: {value!r} carries a shell metacharacter"
        return None
    if spec in (_POS_INT, _POS_INT_OR_ASK):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return f"{where}: expected a whole number of at least 1, got {value!r}"
        return None
    if spec in (_BOOL, _BOOL_OR_ASK):
        if not isinstance(value, bool):
            return f"{where}: expected true or false, got {value!r}"
        return None
    if spec == _SAMPLE:
        if value in (ASK, "recommended", "all"):
            return None
        if isinstance(value, str) and _sample_spec_ok(value):
            return None
        return (f"{where}: {value!r} is not ask, recommended, all or a chapter spec "
                "like 1-4")
    raise AssertionError(f"unknown spec {spec!r}")  # pragma: no cover


def validate(data: object) -> list[str]:
    """Every problem with a defaults document, each naming its key. ``[]`` = valid.

    Keys starting with ``_`` are comments and are ignored at every level.
    """
    if not isinstance(data, dict):
        return ["the file must hold a JSON object"]
    problems: list[str] = []
    version = data.get("version", VERSION)
    if type(version) is not int or version != VERSION:
        problems.append(f"version: {version!r} is not supported (expected {VERSION})")
    for section, value in data.items():
        if section.startswith("_") or section == "version":
            continue
        if section not in SCHEMA:
            problems.append(f"{section}: unknown section; allowed: {sorted(SCHEMA)}")
            continue
        if not isinstance(value, dict):
            problems.append(f"{section}: must be an object")
            continue
        for key, leaf in value.items():
            if key.startswith("_"):
                continue
            if key not in SCHEMA[section]:
                problems.append(
                    f"{section}.{key}: unknown key; allowed: {sorted(SCHEMA[section])}"
                )
                continue
            problem = _check_leaf(section, key, leaf)
            if problem:
                problems.append(problem)
    return problems


def _strip_comments(data: dict) -> dict:
    return {
        section: {k: v for k, v in value.items() if not k.startswith("_")}
        for section, value in data.items()
        if not section.startswith("_") and section != "version" and isinstance(value, dict)
    }


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for section, value in over.items():
        out.setdefault(section, {}).update(value)
    return out


def load_defaults() -> tuple[dict[str, dict[str, Any]], str]:
    """The operator's defaults merged over :data:`BUILTIN`, and the file they came from.

    The user file wins; without one, the manual example. A user file that exists
    but is broken is an error, not a silent fallback: it decides how much runs
    unasked, so guessing would be the wrong failure.
    """
    path = DEFAULTS_FILE if DEFAULTS_FILE.exists() else MANUAL_EXAMPLE_FILE
    if not path.exists():
        return copy.deepcopy(BUILTIN), "builtin"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DefaultsError(f"{path.name} is not readable JSON: {exc}") from None
    problems = validate(data)
    if problems:
        raise DefaultsError(f"{path.name} is invalid: " + "; ".join(problems))
    return _merge(BUILTIN, _strip_comments(data)), path.name


# ── --set overrides ────────────────────────────────────────────────────────

def _coerce(text: str) -> object:
    low = text.strip().lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if re.fullmatch(r"\d+", low):
        return int(low)
    return text.strip()


def parse_sets(items: list[str] | None) -> dict[str, dict[str, Any]]:
    """``["flow.sample_size=1-6", "review.concurrency=5"]`` → nested overrides.

    Each is validated against the schema; a bad one raises :class:`DefaultsError`.
    A chapter spec made only of digits (``sample_size=4``) stays a string.
    """
    out: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    for item in items or []:
        if "=" not in item or "." not in item.split("=", 1)[0]:
            problems.append(f"{item!r}: expected section.key=value")
            continue
        dotted, raw = item.split("=", 1)
        section, key = dotted.strip().split(".", 1)
        if section not in SCHEMA or key not in SCHEMA[section]:
            problems.append(f"{dotted}: unknown key")
            continue
        spec = SCHEMA[section][key]
        if spec == _SAMPLE:
            value = raw.replace(" ", "")
        elif spec == _TEXT_OR_ASK and raw.strip().lower() == ASK:
            value = ASK
        elif spec in (_TEXT, _TEXT_OR_ASK):
            value = raw.strip()
        else:
            value = _coerce(raw)
        problem = _check_leaf(section, key, value)
        if problem:
            problems.append(problem)
            continue
        out.setdefault(section, {})[key] = value
    if problems:
        raise DefaultsError("; ".join(problems))
    return out


# ── the book's view ────────────────────────────────────────────────────────

def applied(cfg: dict) -> dict | None:
    """The snapshot ``--apply`` stored on this book, or ``None``."""
    snap = cfg.get(APPLIED_KEY)
    return snap if isinstance(snap, dict) and isinstance(snap.get("flow"), dict) else None


def resolve(cfg: dict) -> tuple[dict[str, dict[str, Any]], str]:
    """What governs this book: its snapshot when applied, else the file."""
    snap = applied(cfg)
    if snap:
        sections = {s: snap.get(s) or {} for s in SCHEMA}
        return _merge(BUILTIN, sections), "book"
    return load_defaults()


def status_block(cfg: dict, *, started: bool = False) -> dict:
    """The ``defaults`` block of ``harness.py status``. Never raises.

    ``started`` is true once the book has a translated chunk. Gate 0 is then
    never owed (``--apply`` would re-pin the backend and model mid-book), only
    offered as ``gate0_optional``.
    """
    snap = applied(cfg)
    try:
        resolved, source = resolve(cfg)
    except DefaultsError as exc:
        return {"applied": False, "source": None, "error": str(exc),
                "flow": None, "limits": None}
    block: dict[str, Any] = {
        "applied": bool(snap),
        "source": snap.get("source") if snap else source,
        # Whether the decision sheet is owed: never on a pinned book, and never
        # when the file decides nothing (the manual example), so manual mode
        # gains no pause it did not have before.
        "gate0": False,
        "flow": resolved["flow"],
        "limits": resolved["limits"],
    }
    owed = not snap and pins_anything(resolved)
    if snap:
        block["applied_at"] = snap.get("at")
        block["overrides"] = snap.get("overrides") or {}
    elif owed and started:
        block["gate0_optional"] = True
        block["next"] = ("this book was started before its defaults were pinned; "
                         "Gate 0 is optional. Run `harness.py defaults --project "
                         "<slug>` only if the user asks, and check the `book` column "
                         "before `--apply` re-pins the backend or model")
    elif owed:
        block["gate0"] = True
        block["next"] = ("run `harness.py defaults --project <slug>` and show the "
                         "decision sheet (references/defaults.md, Gate 0)")
    return block


def pins_anything(resolved: dict) -> bool:
    """True when the defaults decide at least one thing a manual run would ask."""
    if config_writes(resolved):
        return True
    return any(
        value not in (ASK, False) for value in resolved["flow"].values()
    )


def _book_value(cfg: dict, section: str, key: str) -> object:
    target = _CONFIG_TARGETS.get((section, key))
    if target is None:
        if section == "language":
            return cfg.get(key)
        return None
    return cfg.get(target)


def decision_sheet(cfg: dict, resolved: dict, source: str,
                   overrides: dict | None = None) -> list[dict]:
    """One row per decision: ``{key, value, source, book}``.

    ``source`` is ``book override`` for a ``--set`` value and otherwise the file's
    name; ``book`` is what the book's config holds now for the same choice (so a
    language mismatch with ``setup``, or an already-pinned backend, is visible).
    """
    overrides = overrides or {}
    rows: list[dict] = []
    for section, keys in SCHEMA.items():
        for key in keys:
            value = resolved[section][key]
            row = {
                "key": f"{section}.{key}",
                "value": value,
                "source": ("book override" if key in overrides.get(section, {})
                           else source),
            }
            current = _book_value(cfg, section, key)
            if current is not None:
                row["book"] = current
            rows.append(row)
    return rows


def config_writes(resolved: dict) -> dict[str, object]:
    """The book config keys ``--apply`` writes, from every pinned (non-``ask``) value."""
    writes: dict[str, object] = {}
    for (section, key), target in _CONFIG_TARGETS.items():
        value = resolved[section][key]
        if value == ASK:
            continue
        writes[target] = value
    flow = resolved["flow"]
    if flow["book_review_after_sample"] == "skip":
        writes["book_review_canary"] = "off"
    if flow["book_review_after_full"] == "skip":
        writes["book_review_after_translate"] = "off"
    return writes


def _plan(cfg: dict, sets: list[str] | None, reset: bool):
    """The resolved values, their source and the book's overrides.

    An applied book starts from its own snapshot, so a later ``--set`` changes
    only the keys it names and a file edit never reaches a book in flight.
    ``reset`` drops the snapshot and its overrides and re-reads the file.
    """
    snap = None if reset else applied(cfg)
    if snap:
        base, _ = resolve(cfg)
        source = snap.get("source") or "book"
    else:
        base, source = load_defaults()
    previous = {} if reset else ((applied(cfg) or {}).get("overrides") or {})
    overrides = _merge(previous, parse_sets(sets))
    return _merge(base, overrides), source, overrides


def _stale_writes(cfg: dict, writes: dict[str, object]) -> list[str]:
    """Config keys the previous ``--apply`` wrote that this one no longer pins.

    Only keys still holding the value the earlier apply wrote: a value the
    operator changed since by ``config-set`` is theirs, not the snapshot's.
    Every such key has a sensible unset meaning (``ask``, or ``on`` for the two
    book-review switches), so removing it is the undo.
    """
    snap = applied(cfg)
    if not snap:
        return []
    previous = config_writes(resolve(cfg)[0])
    return [
        key for key, value in previous.items()
        if key not in writes and cfg.get(key) == value
    ]


def preview(project_dir: Path, *, sets: list[str] | None = None,
            reset: bool = False) -> dict:
    """The sheet an ``apply`` with the same arguments would pin. Writes nothing."""
    cfg = state.load_config(project_dir)
    resolved, source, overrides = _plan(cfg, sets, reset)
    return {
        "applied": bool(applied(cfg)),
        "source": source,
        "config_writes": config_writes(resolved),
        "config_removals": _stale_writes(cfg, config_writes(resolved)),
        "overrides": overrides,
        "sheet": decision_sheet(cfg, resolved, source, overrides),
        "flow": resolved["flow"],
        "limits": resolved["limits"],
    }


def apply(project_dir: Path, *, sets: list[str] | None = None,
          reset: bool = False) -> dict:
    """Pin the defaults on one book and store the snapshot. Returns the payload.

    A re-apply starts from the book's snapshot (see :func:`_plan`) and this
    call's ``sets`` layer on top; ``reset`` re-reads the file instead. A config
    key the earlier apply wrote and this one no longer pins is removed, so
    going back to ``ask`` (or from ``skip``) really undoes the pin.
    """
    cfg = state.load_config(project_dir)
    resolved, source, overrides = _plan(cfg, sets, reset)

    writes = config_writes(resolved)
    removals = _stale_writes(cfg, writes)
    for key in removals:
        cfg.pop(key, None)
    for key, value in writes.items():
        cfg[key] = value
    cfg[APPLIED_KEY] = {
        "version": VERSION,
        "source": source,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **{section: resolved[section] for section in SCHEMA},
        "overrides": overrides,
    }
    state.save_config(project_dir, cfg)
    return {
        "applied": True,
        "source": source,
        "config_writes": writes,
        "config_removals": removals,
        "overrides": overrides,
        "sheet": decision_sheet(cfg, resolved, source, overrides),
        "flow": resolved["flow"],
        "limits": resolved["limits"],
    }
