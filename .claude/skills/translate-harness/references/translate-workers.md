# Translate — workers backends (subagent / headless)

Load this when `config.backend` is `subagent` or `headless`, **or when `backend` is unset**
(the three-way choice lives here). Shared wave / commit / align / reader-link flow.

## Step 4B — Workers path (subagent / headless) — ALTERNATIVE to `references/translate-api.md`

**"'no API $' is TWO backends.** Never persist `subagent` without having also offered `headless`
— for a Sonnet book with many chunks, headless is usually the better pick (preamble cache, no
Task turns in your transcript). Never invent a binary "Metered API | Subagent workers" question.

Both no-API-key backends run **spawned workers on the running subscription**, so a stranger can
translate token-free; the dollar figure from `chunk`/`cost` is the **metered-API** price and does
**not** apply — their gate is the `usage_summary` from `translate-prepare` (4B-b), not a cost estimate.
Headless *proves* this rather than assuming it: the launcher scrubs metered credentials from the
child env and the wave refuses to start unless the CLI confirms a subscription login.

> **Pinned by the defaults file?** `harness.py defaults --apply` writes `backend`,
> `worker_model`, `worker_thinking`, `parallelism` / `parallel_window` / `batch_size` and
> `headless_effort_translate` into the book's config whenever the file gives them a value other
> than `ask`. The user confirmed them at Gate 0 (`references/defaults.md`). Each gate below
> that one of these settles is skipped: 4B-backend, 4B-0b and 4B-0c. 4B-0 follows
> `flow.sample_size`. Read `status.defaults` and the config instead of asking.

**4B-backend. STOP — three-way backend gate (ask once, then save).** *Before* any review batch,
spawn-mode, or translation. **Skip** only when `config.backend` is already set (resume, or pinned
at Gate 0) and the user is not asking to change it.

Show the conditional API dollar estimate from chunking for context, then **AskUserQuestion with
exactly three predefined options** (include the ~$X figure in the API label):

1. **Metered API (~$X)** — needs `ANTHROPIC_API_KEY`; spends metered dollars; auto-chains
   combine → epub → align.
2. **Subagent (Task workers)** — subscription; you spawn one `translator` Task per chunk
   (Read→Write→`done`); workers appear in your transcript; no preamble cache across Task calls.
3. **Headless (CLI fan-out)** — subscription, enforced (refuses to run on an API-key
   login); harness runs `translate-fanout` via
   `claude -p` (default) or `cursor-agent -p`; preamble cache on Claude/Sonnet after
   chunk 1; stays out of orchestrator context. **Bias toward this** when the worker
   tier is Sonnet and the book has many chunks. After choosing headless, optionally
   `config-set headless_cli cursor` (default remains `claude`).

In the question text, remind: do **not** treat "no API $" as one choice — options 2 and 3 are
different backends with different caching and failure modes. Bias toward a no-API-key backend
when there is no `ANTHROPIC_API_KEY`. END your turn and wait. Do **not** persist a backend, start
4B-0, or spawn workers in the same turn.

Once answered, **persist + log** — this single beat is what every later step reads back
(including footnote translation in `references/footnotes.md`):
```bash
python scripts/harness.py config-set --project projects/<slug> --key backend --value <api|subagent|headless>
python scripts/harness.py log-event --project projects/<slug> \
  --event backend --data '{"backend":"api"|"subagent"|"headless","model":"<model>"}'
```
- **api** → Read `references/translate-api.md` and **stop** loading this file (cost gate +
  `translate --yes` live there).
- **subagent** / **headless** → continue below (4B-0 → …).

The translate phase is a **review-first, set-by-set** flow: translate a small batch, auto-align it so
it is instantly readable, then translate the rest with the same spawn settings. Do the beats in order
— do **not** improvise parallelism; the spawn mode is the user's call (4B-0b).

**4B-0. STOP — propose a review batch first.** Only after `config.backend` is `subagent` or
`headless`. Before translating anything, suggest translating
**10–20% of the book's chapters** as a concrete range (e.g. "chapters 1–6 of 40") so the user can read
a sample in the reader and catch glossary/voice problems before the whole book is spent. They may
accept it, give a different range, or choose **all chapters in one go**. END your turn and wait.
Record the choice as `<set>` (a `--chapters` spec like `1-6`, or "all" = omit `--chapters`).
The batch doubles as the **book-review canary** (4B-e2): systemic problems it surfaces are fixed
before the rest of the book is translated.

**When `flow.sample_size` is not `ask`**, don't stop. `recommended` is the concrete 10–20% range
(and that range was already named on the Gate 0 sheet), `all` omits `--chapters`, and a spec is
used as written.

**4B-0b. STOP — spawn-mode gate (ask once, then save).** *Immediately after* the batch is chosen and
**before any translation**, ask via AskUserQuestion how workers should be spawned.

> **Skip this gate when the spawn mode is moot.** If `status` (or `translate-prepare`) reports
> `spawn_mode_moot: true` — i.e. every chapter is a single chunk — the three modes below are
> **equivalent** (there is no later chunk to inherit a previous chunk's Spanish, so "continuity"
> buys nothing). Don't make the user choose: just use all-parallel in bounded batches of
> `batch_size` and move on. The gate matters only for books with multi-chunk chapters.

Otherwise, three options; **bias toward #2 (the default)**:

  1. **Sequential** — one chunk at a time, in order. Slowest, but every chunk after the first sees the
     previous chunk's **English + Spanish** (max continuity). Pick if continuity beats speed.
  2. **Chapter-parallel (recommended, default)** — run a **window of X chapters (default 3)** at once
     and **finish that window before moving on**. Within a window, spawn **wave by wave on chunk
     position**: first the opening chunk of every chapter in parallel, then each chapter's second
     chunk, etc. First chunks across chapters run concurrently; later chunks within a chapter wait for
     that chapter's previous chunk, so within-chapter EN+Spanish continuity is preserved. Keep
     **`window ≤ batch_size`** so a first-position wave (one worker per chapter in the window) never
     exceeds the fan-out throttle; the defaults (window 3, batch_size 3) match.
  3. **All-parallel** — every chunk at once (in bounded batches). Fastest; **no** cross-chunk Spanish
     context (nothing is committed when prompts render). Pick only when speed clearly wins.

END your turn and wait. When answered, **save it** by passing it on the next `translate-prepare`
(`--parallelism sequential|chapter|all`, plus `--window <X>` for #2) — it is persisted to the project
config so the "translate the rest" batch reuses it without re-asking. Confirm X for mode 2 (default 3).
**Log the choice:** `log-event --event spawn_mode --data '{"mode":"sequential"|"chapter"|"all",
"window":<X>}'`.

**4B-0c. STOP — worker-thinking gate (ask once, then save).** *Only when the chosen `worker_model` is
thinking-capable* (`sonnet`/`opus`/`haiku` — a full-id worker resolves via `model_supports_thinking`),
ask via AskUserQuestion whether workers should engage **extended "think hard" thinking** — **default
No**. Extended thinking gives the worker room to reason through tricky passages, but is slower and burns
more subscription usage per chunk; leave it off unless the book's difficulty warrants it. **Skip this
question entirely for a non-thinking worker** (e.g. `fable`, always-on) — mirroring the GUI hiding the
checkbox — and just proceed with thinking off. Persist the answer by passing `--worker-thinking` (yes)
or `--no-worker-thinking` (no) on the next `translate-prepare`; it is saved to project config and reused
by the "translate the rest" batch (4B-f) without re-asking. **Log the choice:** `log-event --event
thinking --data '{"worker_thinking":true|false}'`.

**4B-a. Prepare (no spend).** Render one prompt per untranslated chunk in the set + a manifest, saving
the spawn mode:
```bash
python scripts/harness.py translate-prepare --project projects/<slug> --chapters <set> --brief \
  --parallelism <mode> [--window <X>] [--worker-model sonnet] [--worker-thinking]
```
This prints `chunk_ids` (every entry in document order), `translate_dir` + `path_template`, a
`usage_summary`, the `worker_model` / `worker_thinking`, the saved `spawn_plan` (`parallelism` +
`window`), `cache_split`, and `manifest_path`. It does **not** call an API. (Omit `--chapters` for
the whole book.) Re-running only fills chunks that still need a translation, so resume is free.
The shared preamble lives at `.harness/translate/preamble.txt`; per-chunk bodies at
`.harness/translate/<id>.body.txt` — `preamble + body` is byte-identical to `<id>.prompt.txt` when
`cache_split.split` counts that chunk.

**Keep `--brief`.** Without it the payload echoes a full manifest entry per chunk — `chunk_id`,
`chapter_id`, `chunk_path`, `prompt_path`, `draft_path`, `source_word_count`, and the two split
paths — which on a 22-chunk scope is ~180 lines of mostly absolute paths that were *just* written
to `manifest_path`. Both worker options below are fully served by the brief payload. Drop the flag
only when you actually want to inspect per-entry `chunk_path` / `preamble_path` / `body_path`;
`translate-fanout` and `translate-commit` read `manifest.json` off disk either way and never see
this payload.

**Read `cache_split` before you spawn.** It answers "did the cache actually engage" in one field
instead of making you scan the manifest for `preamble_path`: `{entries, split, full_prompt, …}`. When
`split < entries` those chunks send the full prompt uncached, and a `hint` appears with the command
that fixes it. Do not skip this on a headless run — a 28-chunk book once cached exactly one chunk and
nobody noticed until the usage log was read afterwards.

**4B-b folds into an earlier gate under the defaults.** For the **sample**, when
`flow.glossary_approval_starts_sample` is true, the glossary gate showed this `usage_summary`
and its approval is this approval: spawn in the same turn. For **the rest of the book**, the
sample review's board gate (4B-f) shows the rest's `usage_summary`, and its "go" is this approval.
In both cases you still stop here if the prepared wave differs from what the gate showed (other
chapters, model, mode or effort, or a job count past `limits.max_auto_jobs`). Never fold it on
`backend: api`.

**4B-b. STOP — usage gate. END THE TURN.** The subagent analog of the cost gate: no dollars, but
spawning N workers consumes real subscription/rate usage. Show the `usage_summary` ("N workers on
`<model>`, mode `<parallelism>`, **thinking: on/off**" — read the thinking state from
`usage_summary.worker_thinking`), confirm the worker model **and the backend already chosen** in the translate-workers intro, and ask via AskUserQuestion: **proceed / abort**. When approved, spawn per that
backend — **Subagent (Task workers)** → Option [1] below; **Headless** → `translate-fanout`
(Option [2]).

**Worker-model / cache note (fold into this confirmation, not a new gate):** the ~2k-token shared
preamble clears **Sonnet's** 1024-token cache minimum (caches for free on the headless path after
chunk 1) but **not** Opus/Haiku's 4096. Prefer a **Sonnet** worker for headless caching; Haiku/Opus
cache only if the preamble is later enlarged (full glossary in the prefix — follow-on). Task workers
do not get cross-invocation prompt caching either way. **Stable prefix:** headless caching needs
`preamble_path`/`body_path` on the manifest, which needs the dialogue/image opt-ins to be constant
across chunks rather than varying with each chunk's content. Both default to **auto** — on when the
book needs it — so this is usually already handled; check `cache_split` above rather than assuming.
If a book pins one off, mixed chapters silently fall back to the full `prompt.txt` (correct, just
uncached), and the fix is a normal setting change, safe at any point in the book:
```bash
python scripts/harness.py config-set --project projects/<slug> \
  --key always_include_dialogue --value auto     # on | off | auto
python scripts/harness.py translate-prepare --project projects/<slug> --chapters <set>
```
Re-running `translate-prepare` re-renders only chunks that still need a translation; committed prose
is untouched. **Never re-run `setup` for this** — `setup` re-splits from `source.txt` and rewrites
`chunks/`, discarding committed translations. Headless puts the preamble in `--system-prompt-file`
(system role) for Claude Code caching; Task/API keep prefix+suffix as one user prompt — intentional
divergence, not a bug.

**End your turn and wait.** Do not spawn workers or run `translate-fanout` in the same turn that
produced the manifest. (The backend was already logged in the translate-workers intro; no separate
`fanout_mode` beat is needed.)

**4B-c. Spawn workers per the chosen mode, then commit.** Only after the user approves in a later turn.

**Never construct chunk paths by hand.** Take `chunk_id` straight from the prepare payload — the
on-disk name is `chunks/<chapter_id>_chunk_<NNN>.json` and the `chunk_id` is that filename's stem
(e.g. `chapter_01_chunk_000`), not `chunk_chapter_01_001`. **The two `.harness/translate/` paths are
the one exception, and only via `path_template`:** format its `prompt` / `draft` strings with
`translate_dir` and a `chunk_id` — that template is prepare's own naming rule, not a guess. Anything
it does not cover (`chunk_path`, `preamble_path`, `body_path`) comes from `manifest_path`, never
from your head.

### Option [1] Task workers (default)

Each worker uses the **Task** tool with `subagent_type: translator` (`.claude/agents/translator.md`),
`model:` the approved `worker_model` (how the worker is pinned cheaper than you), and the prompt
below, with `<prompt_path>` / `<draft_path>` filled in from `path_template`:
*"Translate one chunk. Read `<prompt_path>`. Write ONLY the translated prose to `<draft_path>`. Then
reply with exactly `done <chunk_id>` and nothing else — no summary, no list of choices."* **When the
payload's `worker_thinking` is `true`, add the "think hard" trigger** so the worker engages extended
thinking: *"Translate one chunk. Read `<prompt_path>`. **Think hard** about the tricky passages, then
write ONLY the translated prose to `<draft_path>`. Then reply with exactly `done <chunk_id>` and nothing
else — no summary, no list of choices."* When `worker_thinking` is `false` (the default), use the plain
prompt above (no keyword → no extended thinking).

The worker writes its file and reports back only that token — **do not** have it return the prose *or a
recap of its choices* to you (either one floods your context). You learn each worker's success from
`translate-commit`'s `committed`/`failed`/`missing` lists, not from its chat-back.

### Option [2] Headless fan-out

Run one wave via the harness (bounded parallelism, neutral cwd, no Task turns). Pass `--chunk-ids`
when the spawn mode only wants the current wave's entries (chapter-parallel / sequential); omit it to
fan out every still-undrafted manifest entry (all-parallel batches):
```bash
python scripts/harness.py translate-fanout --project projects/<slug> \
  [--chunk-ids <id1,id2,...>] [--concurrency <batch_size>] \
  [--cli {claude,cursor,codex}] [--cli-bin <bin>] \
  [--effort low|medium|high|xhigh|default] [--prompt-cache auto|5m|1h|off]
```
Persist the CLI family once per book (optional; default `claude`):
```bash
python scripts/harness.py config-set --project projects/<slug> \
  --key headless_cli --value cursor
```

**Effort (Claude only).** Translate waves run at `--effort high` by default —
the band `claude -p` already used, now named so it shows up in argv, the usage
rows and `status`. Persist a different level for this book's translate waves
with `config-set --key headless_effort_translate --value <level>`, or pass
`--effort` for one run. It is a **separate key from the judge/annotation
waves** (`headless_effort_judges` / `_annotations`, which default to `medium`):
a cheaper judge pass is a cheaper review of prose that already exists, while a
cheaper translate pass changes the prose itself. Reduced effort on literary
prose is **unmeasured** — the measured `low`/`medium` numbers in
`docs/LLM_PROVIDERS.md` are judge-wave data and do not transfer. Never lower
this silently; if the user wants a cheaper run, say what is untested about it.
On a Cursor book an unpinned `worker_model` inherits the model selected in
`~/.cursor/cli-config.json`; override it at prepare time (manifest
`worker_model`), e.g. `translate-prepare --worker-model grok-4.5` or
`--worker-model auto`. Or pass `--cli cursor` on the fan-out itself (worker model
still comes from the manifest).

**Any `--worker-model` is accepted; a new model needs no code change.** What
`translate-prepare` does instead of validating is report: its `effective` block is
what the logs know about this book's worker model, and its `warnings` say what they
do not. Relay both at the usage gate. `translate-fanout` sends the manifest's
`worker_model` exactly as written, so on Cursor an effort that `effective.worker_model`
shows inside a bracket is not applied — pin the level in `--worker-model` itself.

- `effective.model_seen: false` (with a warning saying no job "is logged yet") — no translate
  job on this model has run in any book (judge waves are not consulted), so the token
  baseline is borrowed and output is
  not projected. A mistyped id looks exactly like this, so check the spelling, and
  run the review batch before a full wave.
- `effective.worker_model_resolved` — the full id the CLI last ran this
  `worker_model` as. A tier alias (`sonnet`) can lag a release; to use the newer
  one, pin its full id (`--worker-model claude-sonnet-5-5`).
- A warning naming "Task subagent" — a full model id only takes effect on the
  **headless** path. A Task spawn is pinned by tier alias, so it would run the
  alias's current model, not the id in the manifest.
- For a Cursor model, pass an id copied verbatim from `cursor-agent models`. Newer
  families are flat ids that name their effort (`grok-4.7-medium`) and take no
  bracket.

**Claude profile (default):** each process is effectively
`claude -p` with the body (or full prompt) on stdin, optional `--system-prompt-file <preamble_path>`,
`--model <worker_model>`, `--tools ""`, `--output-format json` (the envelope is unwrapped, and
carries the usage the wave reports) → `draft_path`. The system-prompt
split is used only when `preamble + body` still equals `prompt.txt`; otherwise fan-out falls back
to the full prompt (no cache).

**Cursor profile (`--cli cursor` / `headless_cli=cursor`):** each process is
`cursor-agent -p --trust --mode ask --model <worker_model> --output-format json` with the
**full prompt on stdin** (no `--system-prompt-file`, no `--tools`; `--effort` and
`headless_extra_flags` are Claude argv and are dropped). Auth is the interactive
`cursor-agent login` session — no `CURSOR_API_KEY`, no metered per-call spend. `worker_model`
defaults to your selected Cursor model; a Claude alias with cursor is almost certainly a
misconfiguration (warning only), and an id the CLI outright rejects fails the wave before it
spawns anything.

**Codex profile (`--cli codex` / `headless_cli=codex`):** each process is
`codex exec -c model_provider=openai -c model_reasoning_effort=<effort> -s read-only
--skip-git-repo-check --ephemeral --json -m <worker_model>` plus a `--disable <tool>` pair
for each of twelve tools, with the **full prompt on stdin**. The draft is the last
`agent_message` in the event stream. Auth is the `codex login` ChatGPT session; an API-key
login is refused before anything spawns. Effort follows the same ladder as Claude and is
sent as a config override, so an unpinned translate wave runs at `high`, which is
unmeasured on any Codex model. `worker_model` defaults to the `model` in
`~/.codex/config.toml`; pin one at prepare time (`--worker-model gpt-5.6-terra`) unless
that is the model you mean to translate with. No host implies Codex, so a book reaches it
by `--cli codex`, by `config-set --key headless_cli --value codex`, or when the guessed
family's binary is missing and `codex` is the one on PATH. About 9.8k fixed
tokens per job (GPT-5.6 Terra, 2026-10-11), no prompt-cache control.

Cursor waves report `usage` like Claude ones, but the shape differs sharply: **~17.2k fixed
tokens per process** against Claude's ~3.9k (~30.6k when the Cursor model is Claude Sonnet 5;
per-model table in `docs/LLM_PROVIDERS.md`), and no prompt cache to configure (no
`--system-prompt-file`, no TTL knob, and whether the server writes or reads cache depends on
the model — a `.cursor/rules` workspace-rule placement was probed and changed nothing). Fewer
processes or a smaller prompt are the only levers; the `overhead_ratio` on each wave is what
that decision should rest on.

**Subscription enforcement (all three profiles).** The child env is scrubbed of every metered
credential — the whole `ANTHROPIC_*` and `OPENAI_*` namespaces, the `CLAUDE_CODE_USE_*`
third-party switches, `CURSOR_API_KEY`, `CODEX_API_KEY`, `CODEX_ACCESS_TOKEN` — while
`CLAUDE_CODE_OAUTH_TOKEN` and `CODEX_HOME` survive, since those *are* subscription auth.
An auth preflight then runs once per wave and blocks it outright on failure, with no override
flag: `claude auth status --json` (a *routing* probe — which credential gets billed),
`cursor-agent status --format json` (a *liveness* probe; with no metered Cursor path in this
repo, the scrub is the billing half) or `codex login status` (a *routing* probe in prose; only
`Logged in using ChatGPT` passes, and it reads the login on file, so for a key in the
environment the scrub is the whole guarantee). Full rationale in `docs/LLM_PROVIDERS.md`.

Headless does **not** use extended "think hard" thinking. After the wave, commit as below — the
prepare→commit seam is unchanged (`committed`/`failed`/`missing`).

After a wave's drafts are written (Task or headless), commit:
```bash
python scripts/harness.py translate-commit --project projects/<slug>
```
which guards each draft (length / completeness / image-token parity / echo), writes provenance, stamps
the chunks, and prints `committed` / `failed` / `missing` / `skipped` (idempotent — done chunks are
skipped).

`translate-commit` also **auto-runs and persists the coded evaluators** (`length, paragraph, dictionary, glossary, completeness, blacklist, grammar`) for each newly-committed chunk, so Review-tab badges update without any separate evaluate step.

It also **refreshes `chapters/<chapter_id>.txt`** for every chapter that becomes *fully* translated
in that run (reported as `recombined`; per-chapter failures under `combine_failed`, which never fail
the commit). That file is what the web reader reads for paragraph breaks and `[IMAGE:...]`
placement. Before this seam existed the workers path never wrote it at all, so it still held the
English split output. Backfill an older project — or repair a `combine_failed` chapter — with
`python scripts/harness.py combine --project projects/<slug> [--chapters <spec>]`. `status` flags the
drift as `combine_stale`; see `references/epub.md`.

> **Waiving a confirmed guard false-positive (`--allow-problem`).** Rarely a guard flags a chunk that is
> actually fine — e.g. the placeholder check trips on a legitimate Roman numeral heading. When you have
> *confirmed* the `failed` problem is spurious (read the named problem and the draft), re-commit with
> `--allow-problem <substring>` (repeatable) to drop only that problem:
> ```bash
> python scripts/harness.py translate-commit --project projects/<slug> --allow-problem XXX
> ```
> Every other guard stays enforced (a real defect still lands the chunk in `failed`), and the waive is
> reported under `waived` and recorded in the chunk's provenance log. Use this instead of hand-writing a
> stamping script. Do **not** blanket-waive — match the smallest substring of the specific false-positive.

> **Spawning into a flaky API — probe, throttle, commit-then-check.** Worker spawns can fail when the
> API is degraded. Handle it deterministically instead of hammering:
> - **Probe on any non-virgin project, not only after an error.** If `status` shows any translated
>   chunk (`stage: partial` / `fully-translated`), spawn **ONE** worker / `translate-fanout
>   --chunk-ids <one_id>` and confirm it lands in `wrote`, **not** `skipped_existing_draft`. A
>   skipped probe means stale drafts are on disk — stop and run `retranslate`
>   (`references/retranslate.md`); fanning out from here re-commits the OLD prose reporting success.
> - **Probe before a big wave.** After *any* spawn failure (or a known incident), spawn **ONE** worker
>   (Task) or `translate-fanout --chunk-ids <one_id>` first and confirm it writes a draft before
>   fanning out. A 1-worker probe discovers an outage at a fraction of the context/usage cost of a
>   failed full wave.
> - **`500` vs `529` are opposite signals.** A **500** is a server outage — concurrency is irrelevant;
>   **wait / back off**, don't change batch size, don't spam retries (pause and tell the user if it
>   persists). A **529** is *overloaded* — **reduce concurrency**: step the wave down the ladder
>   `batch_size → 3 → 1` until drafts land, then ramp back up toward `batch_size`.
> - **Commit-then-check, regardless of the Agent / claude -p error.** A Task worker often `529`s on
>   its final *wrap-up* turn **after** it already wrote a valid draft (you'll see `tool_uses: 2`). A
>   killed or partial `claude -p` leaves `missing` instead. So an error is **not** a reliable "no draft"
>   signal: after every wave (success or error) run `translate-commit` and trust its
>   `missing`/`failed` lists — not the spawn error text — to decide what to re-spawn. This avoids
>   re-translating chunks that already landed.

Spawn according to the saved mode (each wave is `batch_size` workers wide unless throttling down).
For **headless**, replace each "spawn Task workers" step with `translate-fanout` (pass `--chunk-ids`
for the wave's entries; pass `--concurrency` when throttling):

- **Sequential:** take the single lowest-position still-untranslated chunk, spawn **one** worker,
  `translate-commit`, then **re-run `translate-prepare`** (so the just-committed Spanish is baked into
  the next chunk's prompt) and repeat until the set is done.
- **Chapter-parallel (default):** work in windows of **X** chapters. For the current window:
  1. Group `chunk_ids` by chapter — they are ordered and chapter-contiguous, and a chunk id *is*
     `<chapter_id>_chunk_<NNN>`, so the grouping reads straight off the list. The **next wave** is
     the lowest-position still-untranslated chunk of each chapter in the window.
  2. Spawn those workers **in parallel** (multiple `Task` calls in one message, or one
     `translate-fanout --chunk-ids ...`), then `translate-commit`.
  3. **Re-run `translate-prepare --chapters <window>`** so each committed chunk's translation flows
     into its chapter's next chunk, and repeat from step 1 until every chunk in the window is committed.
  4. Only then advance to the next window of X chapters. Complete chapters, **not** "all first chunks
     first" — each window is fully finished before the next starts.

  Re-preparing a **narrower** scope no longer wipes a just-finished wave: `translate-prepare`
  keeps any non-empty `.draft.txt` on disk and **rescues** mappable uncommitted drafts into
  the new manifest (reported as `rescued_prior_drafts`), so `translate-commit` can still land
  them. Prefer committing a wave before re-preparing; unmappable or unreadable drafts stay on
  disk untouched. `window` is clamped to `batch_size` when it would exceed the fan-out throttle.
- **All-parallel:** spawn workers for **every** `chunk_id` in bounded batches of `batch_size`
  (the saved fan-out width; rate limits), `translate-commit` after each batch. No re-prepare (this mode
  has no cross-chunk Spanish context). This is also the mode to use whenever `spawn_mode_moot` is true.
  Headless: one `translate-fanout` call already runs a rolling pool `batch_size` wide
  (a free slot takes the next chunk as soon as it frees); then commit.

**4B-d. Re-spawn the misses.** For any `failed` (the report names the problem per chunk) or `missing`
(no draft written), re-spawn a worker for just those `chunk_id`s — Task spawn, or
`translate-fanout --chunk-ids <ids>` — write fresh prose to the same `draft_path` — and re-run
`translate-commit`. Cap re-spawns at ~3 per chunk, then surface the chunk for a manual edit-or-skip
decision rather than looping. **Log each re-spawn:** `log-event --event respawn --data
'{"chunk_id":"<id>","attempt":<n>,"reason":"failed"|"missing"}'`.

**4B-e. Align the set + give a reader link.** Once the set's chunks are all committed, make it readable
with no manual steps:
```bash
python scripts/harness.py align --project projects/<slug> --chapters <set>
```
This writes `alignments/<chapter>.json` for each fully-translated chapter and prints `reader_first` (a
link to the first chapter of the set). Ensure the reader is up — if nothing answers on port 5000,
start it in the background (`python web_ui/app.py`, serving `http://localhost:5000`). Then give the
user the `reader_first` link (e.g. `http://localhost:5000/read/<slug>/chapter_01`) so they can read the
new chapters immediately.

**Check `coverage_warnings` before you move on.** Each entry is a run of source sentences with *no
translation at all* — the worker dropped prose. This is the only place such a drop is visible: the
translation still reads perfectly, so the length ratio, paragraph counts, `high_confidence_pct` and the
`translate-commit` guards all stay clean (a real case shipped with a character ratio of 1.002). Report
every entry to the user — chapter, `chunk_id`, `position`, `sentences`, `chars`, `preview` — and
re-translate the affected chunk with the redo verb — **never by hand**:
```bash
python scripts/harness.py retranslate --project projects/<slug> --chunk-ids <chunk_id>        # preview
python scripts/harness.py retranslate --project projects/<slug> --chunk-ids <chunk_id> --yes  # execute
```
then re-run 4B-a → 4B-c for that chunk and re-align. **Clearing `translated_text` alone is a silent
no-op:** the chunk's old `.draft.txt` is still on disk, so `translate-fanout` skips it
(`skipped_existing_draft`) and `translate-commit` re-lands the *old* prose reporting
`committed: 1, failed: 0`. See `references/retranslate.md`.
`position` is relative to the chunk: `tail` on a non-final chunk means the drop sits on a
chunk seam, the most common shape; `full` means the entire chunk was unclaimed.

**During an unattended stretch** (the flow is carrying you from the glossary gate to the board),
don't stop for coverage warnings. Read the Spanish first: the English splitter breaks at "Mr.",
so a warning can be false. List every real one under **Needs your OK** at the next gate as a
proposed `retranslate` of that chunk. A redo is destructive, so it waits for that gate's approval
and then goes through `references/retranslate.md`.

To also show a sample **in chat** (a quick EN→ES gut-check before spending the rest), use the read-back
command — never read `.harness/translate/*.draft.txt` (consumed/empty after commit) or hand-parse the
chunk files:
```bash
python scripts/harness.py show-translation --project projects/<slug> --chapters <set> --max-chunks 4
```
Read the result from `OUTPUT_JSON` (`.harness/last_output.json`) — do **not** write a `python` probe that
guesses the shape (it is **not** a top-level `chunks`/`items`/`samples` list). The structure nests
`chapters[] → chunks[] → translated_text`: the first chunk's prose is
`result["chapters"][0]["chunks"][0]["translated_text"]`, and its English is the sibling `["source_text"]`.
Committed translations also live in `projects/<slug>/chunks/*.json`. `--max-chunks` caps the sample; add
`--no-source` for translation-only.

**4B-e2. Book review.** Re-run `status`. When `book_review.due` is set (the canary after the first
batch, or new translations on a finished book), `suggested_reference` is
`references/book-review.md`: load it before 4B-f. It runs every judge over the new chapters and reports
systemic problems that are cheaper to fix now, such as a glossary entry that never reached the translator
or a style guide that contradicts the address map. If the user declines, `book_review.py skip` records
that and the router moves on. With `flow.book_review_after_sample: auto` (or `book_review_after_full`
on a finished book) it starts without asking. `references/book-review.md` says which stops remain.

**4B-f. Translate the rest (if a subset was done).** If you only did a review batch, prompt the user to
translate the **remaining** chapters now, noting the **same spawn mode/window as before** will be used
(it is saved — you can omit `--parallelism`/`--window`). On yes, repeat 4B-a → 4B-e for the remaining
`--chapters` range. When the whole book is translated, continue (`references/footnotes.md` if footnotes were imported,
then `references/epub.md` — combine + EPUB).

This gate always stops. When the sample's book review ran, it is the **same** turn as that
review's board (Gate 4 in `references/defaults.md`). Before handing over the board, run
`translate-prepare --brief` for the remaining chapters (free) and present, in one message:
- the board `url` and its highlights;
- **Needs your OK** (held redos and hand edits);
- **Close calls**;
- **What approving starts**: the remaining chapters, the same backend/model/mode/effort, their
  `usage_summary`, and the final book review that follows.

The user's reply after approving on the page ("applied; go") then covers applying the board, the
held items they approved, and the rest's 4B-b. Apply the board **before** fanning out the rest,
so the fixed glossary and style guide reach those chunks: re-run `translate-prepare` after
applying, since the prompts changed.

Then continue exactly as the API path does — **`references/footnotes.md` if footnotes were imported**, then `references/epub.md`
(combine + EPUB).

## Modernize books (`task: modernize`)

A book set up with `setup --task modernize` brings an old text in the target language up to current
Mexican Spanish. It runs **only** on this workers path: `translate` and the web UI's API translate
buttons refuse it, and so does `footnotes translate`. `translate-prepare` renders `prompts/modernize.txt`
over the spelling-fixed source. `translate-commit` runs the spelling pass on the draft, swaps the echo
guard for an over-edit guard, and applies the literal entries of the book's `archaisms.json`.

The commit reports `guided_pending`: chunks with occurrences of guided entries (those a model must
judge in context) not yet decided. Settle them with the archaisms cycle, after the translate waves:

```
python scripts/harness.py archaisms prepare --project <slug> [--chapters 1-6]   # one job per chunk, no spend
python scripts/harness.py archaisms fanout  --project <slug>                    # one headless wave
python scripts/harness.py archaisms apply   --project <slug>                    # check, apply, ledger, realign
```

Every decision goes into `archaism_fixes.jsonl`. A "keep" is not asked again; a replaced occurrence
that a redo brings back is. When `apply` returns `partial`, run the cycle again and only the problems
are asked. `archaisms.json` is built per book (no tracked builder yet); read the book's pilot plan
before changing it.
