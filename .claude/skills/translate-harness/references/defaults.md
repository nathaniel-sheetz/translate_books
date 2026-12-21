# Defaults and Gate 0 (the decision sheet)

Load this when `status.defaults.gate0` is true (a book not yet pinned, nothing translated yet,
and a defaults file that decides something), or when the user wants a pre-made decision changed
mid-book. `gate0_optional` marks a book started before its defaults were pinned: do not run
Gate 0 unasked there, since `--apply` would re-pin the backend and model mid-book.

## The file

`prompts/harness_defaults.json` is per-user and gitignored. Without it, the harness reads
`prompts/harness_defaults.example.json`, where every key is `ask`: each gate runs as its
reference file describes and Gate 0 never appears (`gate0` is false). The other tracked recipe,
`prompts/harness_defaults.semi-auto.example.json`, runs a book with about six pauses. To use it,
copy it to `prompts/harness_defaults.json`.

A broken user file is an error, never a silent fallback: `status.defaults.error` names the key.
Relay it and stop. The file only seeds a book. `defaults --apply` writes the pinned values into the
book's ordinary config and stores the snapshot `defaults_applied`. After that, editing the file
changes new books, not this one.

## Gate 0

1. **Setup first** (`references/setup.md`). A brand-new book takes `language.target_language` and
   `language.locale` from the file, each unless you pass its flag.
2. `python scripts/harness.py defaults --project <slug>` (writes nothing). Read `sheet`, `flow`,
   `limits` and `config_writes` from `last_output.json`.
3. **Present one message and END the turn, in plain text** (not AskUserQuestion: content printed
   before a dialog is hidden). It holds:
   - **The decision sheet.** Group the rows by section, and give one line per decision with its value
     and source. Mark a row whose `book` value differs from `value`, since `--apply` would change it.
     Turn `sample_size: recommended` into the concrete range (10–20% of `chapter_count`, e.g.
     "chapters 1–4 of 24").
   - **What will run unasked:** the gate map below, filled in for this book (for example: "no
     address-map offer, the book has dialogue in 22 of 24 chapters").
   - **Setup's own questions:** book group, footnotes keep/drop (when `footnotes_detected > 0`),
     anything wrong in the split or `dropped`, and the EPUB `epub_dropped_docs`. These always ask.
     The file has no key for them.
   - One line on replying: "ok", or the lines to change.
4. On the reply, run `defaults --apply` with one `--set section.key=value` per change (e.g.
   `--set flow.sample_size=1-6 --set review.concurrency=3`), then settle setup's questions as
   `references/setup.md` says (`config-set footnotes_decision`, `group join`, …). Log
   `log-event --event approval --data '{"beat":"defaults","decision":"approved"|"approve_with_changes"}'`.

To change a decision later: `defaults --apply --set …` again. A re-apply starts from the book's
snapshot, so only the keys you `--set` change; edits to the file since do not reach the book.
A config key the earlier apply wrote and this one no longer pins (a key back to `ask`, a review
back from `skip`) is removed; `config_removals` lists them. `--reset` drops the snapshot and the
earlier `--set` values and re-reads the file.

## The keys

`ask` always means the gate in the reference file runs as written. `config` is where `--apply`
writes the value.

| Key | Values | Effect |
|---|---|---|
| `language.target_language` | text | Used by `setup` on a new book. |
| `language.locale` | text | Used by `setup` on a new book. |
| `translate.backend` | ask, api, subagent, headless | config `backend`. 4B-backend is skipped when pinned. |
| `translate.headless_cli` | ask, auto, claude, cursor, codex | config `headless_cli`. |
| `translate.worker_model` | ask, model id | config `worker_model`. Pin a full id (`claude-sonnet-5-5`). |
| `translate.worker_thinking` | ask, true, false | config `worker_thinking`. 4B-0c is skipped. |
| `translate.effort` | ask, auto, default, low…xhigh | config `headless_effort_translate`. |
| `translate.parallelism` | ask, sequential, chapter, all | config `parallelism`. 4B-0b is skipped. |
| `translate.window` | ask, int | config `parallel_window`. |
| `translate.batch_size` | ask, int | config `batch_size`. |
| `review.headless_cli` | ask, auto, claude, cursor, codex | config `review_headless_cli`: judges + synthesis run there. |
| `review.worker_model` | ask, model id | config `review_worker_model` (Cursor ids verbatim from `cursor-agent models`). |
| `review.concurrency` | ask, int | config `review_concurrency`: the judge sweep's width. |
| `review.triage_headless_cli` | ask, auto, claude, cursor, codex | config `triage_headless_cli`: the coded-checker triage the book review runs first. `ask` keeps the calibrated pair (Cursor). |
| `review.triage_worker_model` | ask, model id | config `triage_worker_model` (`cursor-grok-4.6-medium` is the calibrated one). |
| `review.vote_headless_cli` | ask, auto, claude, cursor, codex | config `vote_headless_cli`: the findings vote behind the apply/abstain/dismiss board. `ask` = Claude. |
| `review.vote_worker_model` | ask, model id | config `vote_worker_model`. `ask` = `claude-opus-5-5`, a different family from the judges on purpose. |
| `flow.address_map` | ask, build_if_dialogue, skip | 0B-b: build without offering when there is dialogue, or `address-map skip`. |
| `flow.address_register` | ask, accept_prefilled | 0B-c: draft against the prefilled register. |
| `flow.style_questions` | ask, accept_recommended | G1 + G2: write the recommended answers and show them at G3. |
| `flow.sample_size` | ask, recommended, all, a spec (`1-4`) | 4B-0: the sample range. |
| `flow.glossary_approval_starts_sample` | true, false | The glossary gate also approves translating the sample. |
| `flow.book_review_after_sample` | ask, auto, skip | After the sample: run the sweep without its consent stop, or skip (config `book_review_canary off`). |
| `flow.book_review_after_full` | ask, auto, skip | The same after the whole book (config `book_review_after_translate off` on skip). |
| `flow.synthesis` | ask, auto, skip | book-review step 5: run the synthesis without its consent stop, or stop after the coded report. |
| `flow.findings_vote` | ask, auto, skip | book-review step 6: run the findings vote without its consent stop (inside `limits`), or skip it and hand over only the patterns page. |
| `flow.footnotes_translate` | ask, auto | 4C: translate the notes without asking (headless/subagent only; API always asks). |
| `flow.epub_after_final_review` | ask, auto | Build the EPUB once the final board is applied. |
| `limits.max_auto_jobs` | int | An auto wave with more jobs stops and asks. |
| `limits.max_auto_wall_minutes` | int | An auto wave projected longer stops and asks. |

## Gate map (semi-auto)

| # | Gate | What it absorbs |
|---|---|---|
| 0 | Decision sheet + setup's questions | backend, model, sample, spawn mode, thinking, group, footnotes |
| 1 | Address map approval (0B-e) | the offer and the register question |
| 2 | Style guide G3 + the table of auto-answers | G1, G2 |
| 3 | Glossary + the sample plan (approval starts the sample) | the sample's usage gate |
| 4 | Sample review boards (patterns + findings) + held edits/redos + "translate the rest" | proceed, triage + judge consent, synthesis consent, findings-vote consent, the rest's usage gate |
| 5 | Final review boards (patterns + findings) | triage + judge consent, synthesis, findings vote. Footnotes and the EPUB follow on their own. |

Gates 1–5 can't be turned off (SKILL.md, **Gates and defaults**), so the shortest run is these six.

## Presenting a gate when steps ran unasked

Each gate after Gate 0 has the same shape:

1. **The artifact**, as its reference file says (pairs, guide, terms, board link).
2. **What ran since the last gate**, one line each: "G1: 7 answers taken as recommended, 1 close
   call below".
3. **Needs your OK:** hand edits, redos and artifact changes you want to make. Each one gets the
   English, then old → new, so approving the gate approves them by name. Nothing on this list is
   done until then.
4. **Close calls:** auto-answers you were unsure of (with the alternative), `REVIEW:` lines,
   detector false alarms answered "not applicable", and `divergence`.
5. **What approving starts**, when the flow cascades: the chapters, backend, model, mode and
   effort, the `usage_summary`, and the gate it will stop at next.
