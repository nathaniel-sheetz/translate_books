---
name: translate-harness
description: |
  Orchestrate the book-translation pipeline conversationally. The agent acts as the
  thinking-mode LLM that drafts the glossary and style guide in-conversation (replacing
  the copy/paste-into-an-external-chat loops), pauses for your approval, then runs the
  existing deterministic + API-backed pipeline (chunk -> translate -> combine -> epub).
  Phase-routed: on entry run `status`, then Read only the matching `references/*.md`.
  A book already in the sister project ocr_texts can be named by a few words of its title
  ("translate-harness on the burgess seashore book"): `ocr-find` looks it up.
  Use when asked to "translate this book in the harness", "run translate-harness",
  "draft the glossary and style guide with me", or "orchestrate the translation".
allowed-tools:
  - Bash
  - Read
  - Write
  - Edit
  - Glob
  - Grep
  - AskUserQuestion
  - Task
---

# translate-harness

Drive the translation pipeline as a conversation. You (the agent) are the thinking-mode
LLM: you draft the glossary and style guide in-chat, the user approves or edits, and the
existing scripts produce the EPUB. The deterministic steps stay scripts; you call them
through one non-interactive surface — **`scripts/harness.py`**.

Scope (v1, eng review 2026-06-05): **short texts** — a single chapter or a small book.
Long-book robustness (formal resume, batching) is out of scope.

**Phase-routed:** this file is the always-loaded core. On entry, run `status`, read
`config.backend` / `suggested_reference`, consult the ROUTER below, and **Read only the
matching `references/*.md`** — do not load the whole skill tree.

## How the harness CLI works (read first)

Every command is `python scripts/harness.py <command> ...`, run from the repo root, and is
**non-interactive** — it never calls `input()`, so it can never deadlock you. Each beat has
the same shape:

- **`prepare`** → gather inputs, build the LLM prompt, print JSON with `prompt_path` /
  `draft_path`.
- **You are the LLM:** Read the prompt, draft the answer, **Write it to `draft_path`**.
- **`commit`** → parse + validate/guard the draft and write the final artifact. A bad draft
  fails loudly; fix and re-run the same `commit` (cap ~3, then hand-edit-or-abort).

**Reading harness output — Read the artifact, NEVER parse stdout.** Every command mirrors a
fresh structured result to `projects/<slug>/.harness/last_output.json` and prints
`OUTPUT_JSON: <path>` to stderr. **Always `Read` that file** — never pipe stdout into a JSON
parser, and **never `grep` harness output** (Windows treats accented bytes as binary and
truncates).

**Windows / UTF-8:** run ad-hoc probes as `python -X utf8 -c "..."` (or `PYTHONUTF8=1`).
Open project files with `encoding="utf-8"`. Prefer `Read` on `last_output.json`.

**Don't guess field names.** Successful payloads carry two meta keys, first, before any
result field: `_schema_path`, pointing at `.harness/last_output_schema.json` for the
*descriptions*, and `_schema_keys` — every key that command **can** return, in schema
order. The per-item list is named differently per verb (`show-translation` → `chapters`,
`align` → `aligned`, `translate-prepare` → `chunk_ids` under the `--brief` below, or
`manifest` without it), so **read the name off `_schema_keys` instead of assuming** — a
guessed key is a `KeyError` and a wasted call. `_schema_keys` is a *superset* of one
payload's keys: conditionals (`error`, `note`) and flag-gated keys are listed whether or
not this run emitted them, so cross-check the payload's own keys before indexing.
`Read` the sidecar only when a key's *meaning* is unfamiliar; it is deliberately not
inlined on every beat. Errors always carry `_schema` inline; `--schema` forces it on
success too.

**Keep the payload small so a full `Read` stays the cheap option.** `translate-prepare
--brief` returns `chunk_ids` + a `path_template` instead of a per-entry manifest echo
(~180 lines on a 22-chunk scope, mostly absolute paths already on disk). Use it. A payload
you feel the need to truncate is a payload that wanted `--brief` — never reach for
`| tail`.

**Run logging:** every command appends to `logs/harness_runs.jsonl` automatically. Log
conversational beats the CLI can't see with `log-event` (fire-and-forget — never gate the
flow on a failed log):

```bash
python scripts/harness.py log-event --project projects/<slug> \
  --event approval --data '{"beat":"glossary","decision":"approved_first_pass"}'
```

Persist once-per-book decisions so later sessions stop re-asking:

```bash
python scripts/harness.py config-set --project projects/<slug> \
  --key backend --value subagent   # api | subagent | headless
python scripts/harness.py config-set --project projects/<slug> \
  --key footnotes_decision --value keep   # keep | drop | none
```

```
┌──────────────────────────────────────────────────────────────────────────┐
│ NEVER invoke an interactive code path — every input() prompt DEADLOCKS you.│
│   ✗ scripts/generate_style_guide.py  (built on input() per question)       │
│ Always go through scripts/harness.py: it is the non-interactive surface,    │
│ and it gates cost via --cost-only + a --yes you only pass after approval.    │
└──────────────────────────────────────────────────────────────────────────┘
```

## Gates and defaults

How much runs unasked is set by the operator's **defaults file**
(`prompts/harness_defaults.json`, else `prompts/harness_defaults.example.json`).
`harness.py defaults --apply` pins it on a book as the config snapshot `defaults_applied`,
and `status.defaults.flow` is what you obey: a key that is `ask` means the gate in the
reference file runs exactly as written, and any other value means its "When
`flow.<key>` is not `ask`" paragraph applies. There is no skill flag. With the manual file,
every gate below stands as before. `references/defaults.md` holds Gate 0 (the decision
sheet) and the gate map.

**Approvals cascade only where `flow` says so, and only as the gate text announced.**
Without a flow key, approving the style guide or glossary does **not** authorize
translation. With `glossary_approval_starts_sample: true`, the glossary gate says in so many
words what approving it starts ("Approving also translates chapters 1–4 on headless
`claude-sonnet-5-6`, then runs the book review"), and only that is authorized.

**Never configurable, whatever the file says:**
- the approvals of the address map, the style guide and the glossary;
- the review board (book-review's picks page);
- the gate before translating the rest of the book;
- any **metered-API** spend: on `backend: api` the cost hard-stop stays its own
  separate-turn `--yes` (`references/translate-api.md`), and so does API footnotes translate;
- a destructive redo (the R-2 gate, `references/retranslate.md`);
- a hand edit (`references/edits.md`).

**You still review every step.** Running a beat unasked doesn't mean running it unread. Read
each payload, the drafts and the warnings as you would at a gate. Hold everything that wants
the user for the **next** gate, and list it there under two headings:
- **Needs your OK:** proposed hand edits, redos (coverage warnings, a bad chunk), and any
  change to an approved artifact. Ask for that permission at the existing gate instead of
  stopping for it.
- **Close calls:** auto-answered questions you were unsure of, `REVIEW:` lines, detector
  false alarms you answered "not applicable", and `divergence` rows.

**Stop everything and ask** (end the turn, whatever `flow` says) on:
- a fatal or error payload that persists after one retry;
- a failed subscription preflight;
- a chunk still failing after 3 re-spawns;
- a wave whose estimate exceeds `limits` (`max_auto_jobs`, `max_auto_wall_minutes`, or
  `wall.fits_background_cap: false`);
- a validation error still unresolved after 3 re-drafts;
- anything you judge would change the meaning of an approved artifact.

Run long waves (`translate-fanout`, the judge sweep) in the background, and carry on from
the completion notification without asking while `flow` says auto. Log every decision taken
from the defaults rather than from the user:
`log-event --event auto_decision --data '{"beat":"<beat>","decision":"<what>","source":"defaults"}'`.

Stage-specific STOP beats (style-guide G1/G2/G3, **4B-backend three-way**, cost hard-stop,
spawn-mode, **redo gate**) live in the reference files; load those when that stage runs. When
`backend` is unset and not pinned, load `references/translate-workers.md` and run its
**three-option** gate (API / subagent / headless). Never invent a binary "API vs subagent".

## Pipeline overview

```
ingest/split ─► [ADDRESS MAP beat] ─► [STYLE GUIDE beat] ─► [GLOSSARY beat] ─► difficulty ─► chunk ─►
 (setup;         OPTIONAL; gated on    agent drafts         agent drafts      (det.; sizes  (det.)
  [FN keep/drop]) a dialogue precheck   + refine + approval  + approval         chunks)
                  + approval                                                                  │
                                                                                              ▼
                                          [COST beat] ─► translate ─► combine ─► align ─►
                                                    [FN translate+apply beat] ─► epub
```

Address map first, and only when the book has dialogue: it emits a `style_guide_summary` that
becomes the guide's FORMS OF ADDRESS section, so it has to precede the guide to inform it.
Style guide next (locale/register steer the glossary). Glossary before chunking (difficulty
excludes glossary terms; book difficulty sets default chunk size). Ingest/split in `setup`
is the only deterministic prep that runs up front.

**The address map never blocks translation.** It is skippable at every step, and the decision
(`built` / `skipped` / `no_dialogue`) is recorded in `address_map_decision` so the router stops
offering it. A project that already has a style guide is never routed backwards to this beat.

**`combine` is automatic**: the API path chains it, and on the workers path `translate-commit` runs
it per chapter as each chapter completes (rewriting `chapters/<id>.txt` from the translated chunks).
`harness combine` is the explicit repair/backfill verb — `status.combine_stale` says when it is
needed. **Redoing chapters that already have translations is NOT a re-run of the forward pipeline**
→ load `references/retranslate.md` first, then re-enter at translate.

## Entry ritual / resume

1. `python scripts/harness.py status --project <slug>` (or omit `--project` only when
   starting fresh — then there is no project yet → `references/setup.md`).
2. `Read` `.harness/last_output.json` — note `stage`, `next`, `artifacts`, `backend`,
   `footnotes_decision`, `address_map_decision`, `suggested_reference`, `spawn_plan`, `epubs`,
   `defaults`.
3. If `defaults.gate0` is true, run Gate 0 first (`references/defaults.md`): the decision
   sheet, which the user confirms once per book. It is false on a pinned book, on a book with
   translated chunks (then `gate0_optional` is set instead: offer it only if the user asks), and
   when the file decides nothing (manual mode). Then consult the ROUTER table; **Read only the
   matching reference file(s)**.
4. Never hand-roll a loop over `chunks/*.json` — `status` / `translate-prepare` answer
   what's left. Past runs: `runs --project <slug>`.
5. **After a compaction**, re-run steps 1–2 before anything else. The summary's memory
   of the stage, the gate or a pending decision is not the record; `status` and the
   files on disk are. The user is told when to compact by a hook
   (`scripts/hooks/compact_hint.py`, which prints a ready-to-paste `/compact` line at the
   translate gate, after the canary, before the book review and before the drafting beats
   when the context is past 150k). Don't suggest compacting yourself; you can't see
   the context size.

## ROUTER

| You want to… | Signal (`status` / config / files) | Load |
|---|---|---|
| Start / ingest a book | no `project.json` / no project yet | `references/setup.md` |
| Start a book the user only **names** (no URL, no file) | no project of that name; `ocr-find "<words>"` finds it in the OCR library | `references/setup.md` § From the OCR library |
| Show the decision sheet / pin the defaults (Gate 0) | `status.defaults.gate0` true, or the user wants a pre-made decision changed | `references/defaults.md` |
| Offer / draft the address map | `style.json` missing **and** `address_map_decision` unset | `references/address-map.md` |
| Draft or revise the style guide | `style.json` missing/stale | `references/style-guide.md` |
| Draft or revise the glossary | `glossary.json` missing | `references/glossary.md` |
| Build the address map **later** (user asks, or judge-review needs it) | `address_map.json` missing, any stage | `references/address-map.md` |
| Reconcile the map's cast with the glossary | a `REVIEW:` warning about English cast names from `glossary commit` or `address-map commit` | `references/address-map.md` |
| Chunk / estimate size | `stage: pre-chunk` | `references/chunk.md` |
| Translate (metered) | `config.backend == api` | `references/translate-api.md` |
| Translate (workers) | `config.backend in {subagent, headless}` **or backend unset** (run 4B-backend three-way gate first) | `references/translate-workers.md` |
| Handle footnotes | `footnotes.json` exists and `footnotes_decision` not `none`/`drop` | `references/footnotes.md` |
| Build the EPUB / refresh `chapters/*.txt` | `stage: fully-translated` with no `.epub`, **or `status.combine_stale` non-empty** | `references/epub.md` |
| Review the book's judge findings for systemic problems (judge sweep + coded detectors) | `status.book_review.due` set (canary after the first wave; new translations on a finished book) | `references/book-review.md` |
| Review a translated wave | translated chapters exist | `references/reviews.md` |
| Fix a sentence / apply a hand fix the user approved (a `manual` judge finding, a dropped heading, a word change) | translated chapters exist | `references/edits.md` (`sentence-edit`, fallback `chunk-edit`; never POST to the web UI) |
| Redo / re-translate chapters that **already** have translations | user says redo / re-translate / start over **and** `status` shows `partial`/`fully-translated` | `references/retranslate.md` |
| Add a stage/backend/processor/judge | — | `references/EXTENDING.md` |

Prefer `suggested_reference` from `status` when present; fall back to this table.

## What this skill deliberately does NOT do (v1)

- No `TranslationBackend` Protocol. Backends share `build_translation_prompt` +
  `apply_translation`. Workers path = `translate-prepare` / `translate-commit` (+ optional
  `translate-fanout`); footnotes carry the chosen backend forward. Still deferred:
  enlarging the translation preamble for Opus/Haiku's 4096-token cache minimum.
- No long-book resume beyond the pipeline's existing chunk-level idempotency
  (`stage_translate` skips chunks that already have a translation).
- Verse/poetry *rendering* is not unified behind a registry — see
  `references/EXTENDING.md` (known rough edge).

## Friction logs

Runs of this skill are logged in `.claude/skill-friction-logs/translate-harness/`. When the user asks
for a friction log — or a run wasted significant tokens or operator time and they would
plausibly want one — invoke the **`friction-log`** skill rather than hand-rolling the
file; it owns the location, naming, and section skeleton. Those prior logs are also the
best standing record of this skill's known rough edges: read the latest one or two when
a run hits something that feels familiar.
