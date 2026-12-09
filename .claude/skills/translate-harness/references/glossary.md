# Glossary

Load this when `glossary.json` is missing or the user wants to revise the glossary.
(The address map is its own beat — `references/address-map.md`, Step 0B.)

## Step 2 — GLOSSARY beat (agent drafts, approval gate)

```bash
python scripts/harness.py glossary prepare --project projects/<slug>
```
This extracts candidates, feeds in the approved style guide, and prints `candidate_count`,
`style_guide_loaded` (must be `true` — if not, the style guide isn't saved yet; go back to `references/style-guide.md`),
`carryforward_count`, a `prompt_path`, and a `draft_path`.

`carryforward_count > 0` means the style-guide beat handed terms forward: it surfaced words that
need a fixed translation and — correctly — refused to define them in the guide, which states rules
rather than term pairs. Those terms are already injected as candidates and their rationale is in
the prompt's guidance block. **Define every one of them**; they were flagged precisely because
frequency-ranked extraction can bury a rare-but-critical term.

`prefilled` lists renderings the house already has for terms in this source: the house lexicon
(`origin: house lexicon (...)`, e.g. stall → casilla in the horse group) and the group siblings'
glossaries (`origin: siblings: ...`), each with `evidence` counted from the siblings' committed
translations. Propose each one as-is unless the book argues otherwise, and say why in `context`
when you depart. Show `divergence` (lexicon vs siblings, or two siblings) at the gate as a
decision for the user. At commit, `house_departures` lists the pre-filled renderings the approved
glossary changed or left out, and `house_check` points at `reports/house_check.md`. This replaces
reading sibling glossaries by hand.

**Read the printed `prompt_path`** and draft the glossary proposals yourself — the thinking-mode
step. Produce a JSON array of `{english, translation, type, context, alternatives}` objects (plus
`note` / `aliases` where an entry needs them) and
**Write** it to the printed `draft_path`. **Write the target language WITH its diacritics**
(Spanish: á é í ó ú ñ ¿ ¡). The `Write` tool is UTF-8 — do **not** ASCII-fold "to be safe";
stripped accents (`Tia` for `Tía`, `senor` for `señor`) become the canonical forms fed verbatim
to every translator worker.

Field conventions the prompt spells out and the commit step lints for:
- **`alternatives` is not free.** It lets a worker pick a different rendering per chunk. Places
  and bare personal names take **none**. A title + personal name leads with the **narration form
  including the article** (`el tío Antony`) and offers the **bare vocative** (`tío Antony`) as its
  single alternative — the style guide's word-choice rule tells the worker which to use where.
- **`context` is GUI-only.** It is shown in the dashboard's glossary table and is **not** sent to
  the translator. Use it to explain a decision to the human reading the table, including the
  reason for any deliberate exception to the conventions above.
- **`note` is the translator's.** `format_glossary_for_prompt` prints it after the entry
  (`english → spanish (alternatives: …) — note`) in every chunk the entry ships to. Leave it out
  unless a wrong sense is plausible: a homonym or a false friend (`scales` of a flower → escamas,
  not balanza; `locust` the insect, not the tree). One short instruction, no rationale. Word-level
  guidance like this goes in `note`, **not** in the style guide, which every chunk pays for.
- **Sense labels and `aliases` decide where an entry ships.** An entry reaches a chunk when its
  key, or one of its `aliases`, occurs in that chunk's English. Plurals (including -ies),
  possessives, hyphen/space and curly-apostrophe differences already match. A sense label in
  parentheses is ignored for matching (`stem (mushroom)` ships wherever "stem" appears, and the
  translator reads the label), and a slash key ships on either half. Two senses of one word get
  two labelled entries; both ship, and the translator picks. Use `aliases` only for a form the
  key doesn't cover (`dog town` for `prairie dog`).

As you draft, **track every term whose translation you were unsure about**
(ambiguous sense, multiple valid renderings, dialect/register judgement calls) and why — keep that
running list for the approval beat. Then:
```bash
python scripts/harness.py glossary commit --project projects/<slug>
```
This guards the proposals, builds + saves `glossary.json`, and validates it; it prints the full
`terms` list. If it prints a VALIDATION ERROR, fix the entries it names and re-run `commit` (cap ~3).

**When `flow.glossary_approval_starts_sample` is true** (`status.defaults.flow`), this gate also
approves the sample. Before presenting it, run the free steps so the sample plan is real:
`difficulty`, then `chunk` (`references/chunk.md`), then `translate-prepare --brief --chapters
<sample>`. The pinned backend, model, spawn mode and effort are already in config. Take
`<sample>` from `flow.sample_size`: `recommended` means 10–20% of the chapters as a concrete
range. None of these steps spends anything. If the backend is `api`, skip this. The metered cost
gate always stays its own turn, and this gate approves the glossary only.

**STOP — approval beat.** This gate always stops. Do all of the following, in this order:
- **Show the full list of glossary terms** (use the `terms` the command printed) — render every
  `english → translation` pair with type/context so the user can scan the actual decisions. Give
  `note` and `aliases` columns of their own, so the user approves what the translator will
  read separately from the rationale. Do not collapse it to "N terms drafted."
- **Call out the uncertain translations** you tracked: name each term, its chosen rendering, the
  alternative(s) you considered, and why you hesitated, so the user can adjudicate the close calls.
- **Triage `warnings`** — `commit` returns one array holding two different kinds of thing. Split
  them:
  - *Draft bugs, fix before presenting.* The accent-stripping smell (all-ASCII translations in a
    diacritic language) means you ASCII-folded. Re-read `glossary.json`, restore the accents,
    re-run `commit`, **then** present the gate.
  - *`REVIEW:` lines — human judgement calls, present them.* These flag the alternatives
    conventions (a place or a bare personal name carrying alternatives; a title + name whose
    primary lacks the article or whose vocative alternative is missing), keys that occur nowhere
    in the source (they would never ship; propose an alias or a renamed key), and a stale
    address-map cast. They are advisory, not errors — a genuine exception like `océano Atlántico` /
    `Atlántico` will trip one legitimately. Show each one and say whether you think it is a real
    fix or a justified exception, and let the user decide.
  - If a `REVIEW:` line says `address_map.json` still uses English cast names, that is the
    reconcile hand-off, and it is mechanical: after this gate, run `address-map rename` (it
    applies every approved form across the whole map and reports each substitution), read the
    draft it writes, then `address-map commit`. Do **not** hand-write the substitutions — the
    ordering is load-bearing (`Bambi's mother` before `Bambi`). See `references/address-map.md`.
- **When the gate also starts the sample**, add the "what ran / Needs your OK / Close calls /
  What approving starts" lines from `references/defaults.md`. The last one names the chapters,
  the backend, model, spawn mode and effort, the `usage_summary`, `cache_split` if it is not fully
  split, and that the book review runs next and stops at its board. End the turn in **plain
  text** with three choices:
  - **Approve + translate the sample**;
  - **Approve the glossary only** (stop before translating);
  - **Reject & talk it through**.

  Typed swaps count as approve-with-changes **plus** the sample. Apply the swaps and re-commit.
  Then re-run `translate-prepare --brief --chapters <sample>`, which re-renders the prompts with
  the new glossary (re-run `difficulty` + `chunk` first only when the edits add or remove many
  terms). Then go straight to the fan-out (`references/translate-workers.md` 4B-c). That turn
  counts as the 4B-b usage approval for the sample. Log
  `log-event --event approval --data '{"beat":"glossary","decision":…,"starts_sample":true}'`.
  Without the flag, the two-option question below applies unchanged.
- **AskUserQuestion with exactly two predefined options** — **"Approve all"** (accept the list as-is
  and continue) and **"Reject & talk it through"** (open-ended: END the turn, discuss, then re-draft /
  re-run `commit` and re-present this gate). **In the question text, remind the user that to approve
  *with specific changes* they should pick _Other_ and type the swaps directly** — e.g.
  `Gatito → Minino`, `keep "Granny Gray" untranslated`, or paste corrected JSON. A custom (_Other_)
  answer is approve-with-changes: apply exactly those swaps to the JSON at `draft_path`, re-run
  `commit --reason "<the swaps, in a line>"` (recorded in the book's `decisions_history.jsonl`), briefly confirm what changed, and continue (the swap submission *is* the approval — don't
  loop back into this gate unless the user asks). Only continue once the user approves.
- **Log the outcome:** `log-event --event approval --data '{"beat":"glossary",
  "decision":"approved_first_pass"|"reject_then_redraft"|"approve_with_changes","redrafts":<n>}'`.

## Modernize books (`task: modernize`)

The beat runs for a modernize book too, mainly so the coded dictionary checker stops flagging the
book's names, and to pin the few names whose modern spelling differs. `prepare` behaves differently:

- **Candidates** are the words the dictionary checker flags in the *spelling-fixed* source
  (`src/modernize/glossary.py`). They are not the English extractor's. Nothing is pre-filled from the
  house lexicon or siblings, since those are keyed by English forms.
- **Three outcomes per candidate.** An *entry* goes to `draft_path`; the key is the source form,
  usually rendered as itself. A *defect* goes to `defects_draft_path` as `{form, fix, kind, why}`;
  `kind` is `ocr`, `accent`, `modernizer` (an old vosotros form the modernizer rewrites) or `other`.
- **An entry must never cover a slip.** Glossary matches ignore accents, so an entry «Zacarías» would
  hide every bare «Zacarias» from the checker. `accent_pairs` lists these candidates. Commit adds a
  `REVIEW:` warning for each flagged form an entry hides this way.
- **At the gate**, show `defects` beside the entries. The `ocr` and `accent` defects are fixed in the
  source: the book's OCR fixes, or `src/modernize/orthography.py`. Then recommit.

On every book, `commit` re-scores the dictionary findings of chunks already committed (`rescored`).
A glossary added mid-book therefore clears stale name findings at once, and triage verdicts survive.

> Approving the glossary approves **the glossary only** unless the book's
> `flow.glossary_approval_starts_sample` is true **and** the gate said, in its text, what approval
> starts. Otherwise it does NOT mean "start translating". After approval you proceed to difficulty
> scoring + chunking (`references/chunk.md`) and then **stop again** at the cost gate
> (`references/translate-api.md` / `references/translate-workers.md`). Do not jump to translate here.
> On `backend: api` the flag never applies.
