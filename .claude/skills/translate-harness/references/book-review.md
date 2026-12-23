# Book review (after a translate wave)

Load this when `status.book_review.due` is set, which `suggested_reference` routes
here:

- **canary**: the first translate wave of a partial book has landed and nothing
  has reviewed it;
- **fully translated**: the book is done and chunks were translated after the
  last review (or it was never reviewed).

Thin: it **delegates** to the **book-review** skill
(`.claude/skills/book-review/SKILL.md`), which owns the CLI and its gates. Hand it
the project slug and say why the review is due.

## Why it runs here

The review first runs the coded-checker triage (so the dictionary and grammar
noise is gone before anyone reads), then every judge over the chapters that owe
it, then reads all the findings together for problems no single finding shows: a glossary entry that
never reached the translator, a style guide that contradicts the address map, a
rule the translator keeps missing. Each of those is one upstream fix. After the
canary batch, fixing it costs a glossary or style-guide edit. After the whole
book, it costs a re-translation.

Last, a findings vote (Claude Opus unless the book pins `vote_*`) votes apply /
abstain / dismiss on every open finding, including the ones editorial pass 2
retracted and pass 1 filtered, and the user confirms or overrules them on a
second page. Approved applies go into the prose through the judge-apply path.

## Under the defaults file

`status.defaults.flow` decides the consent stops. `book_review_after_sample` covers the canary
and `book_review_after_full` the finished book:

- **`auto`**: tell the book-review skill the sweep is pre-approved. It runs `triage --estimate`
  and `judge --estimate`, then `triage --yes` and `judge --yes` in the same turn, as long as the
  estimates are inside the book's `limits`
  (jobs ≤ `max_auto_jobs`, projected wall ≤ `max_auto_wall_minutes`, `wall.fits_background_cap`
  true). Outside them it stops and shows the estimate, as it always did. The sweep's CLI, model
  and width come from the book's `review_*` keys (triage from `triage_*`, the vote from
  `vote_*`), so pass no `--cli` / `--worker-model` / `--concurrency` unless the user asked.
  With `flow.synthesis: auto` the synthesis consent is skipped the same way; with `skip`, stop
  after the coded report and hand over its findings at the board gate instead.
  `flow.findings_vote: auto` skips the vote's consent the same way; `skip` hands over only the
  patterns page.
- **`skip`**: `--apply` already turned the router key off. Nothing runs.
- **`ask`**: as below.

The **boards** (patterns and findings) always stop. After the sample, they are also the gate for the rest of the book
(`references/translate-workers.md` 4B-f). After the finished book, it is the final gate:
with `flow.footnotes_translate` / `flow.epub_after_final_review` on `auto`, footnotes and the
EPUB follow once both boards are applied.

## Declining

The judge sweep spends subscription tokens and needs consent. If the user
declines the review for this wave:

```bash
python scripts/book_review.py skip --project <slug>
```

This marks the current translations reviewed, so the router moves on until new
chunks land. To turn the stage off for the book:

```bash
python scripts/harness.py config-set --project <slug> --key book_review_canary --value off
python scripts/harness.py config-set --project <slug> --key book_review_after_translate --value off
```

## After the review

Apply what the user approved (glossary, style guide or address map edits, then the findings
board's prose edits with `findings-apply --yes`), then
continue where `status` points: `references/translate-workers.md` 4B-f (or the API
path) for the rest of the book, or footnotes and EPUB for a finished one. An
artifact change made after the canary reaches every chunk translated from then on.
Chapters already translated keep the old wording unless they are redone
(`references/retranslate.md`).
