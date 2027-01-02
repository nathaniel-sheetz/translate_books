# Setup (ingest / split)

Load this when starting a book or refining the split. Persist once-per-book decisions with `config-set` after the user picks.

## Step 0 — Set up the project

**The user named a book but gave no URL or file?** Look in the OCR library first: see
"From the OCR library" below.

Get the source text into `projects/<slug>/source.txt` (or pass a Gutenberg `--url`), then run
ingest + split (NOT chunk — chunking is deferred to `references/chunk.md` so it can use the glossary-informed
difficulty score). `setup` also persists `target-lang` / `locale` / `model` / `title` /
`author` so later steps stop repeating them.

**Identify the book first, then let `setup` name the folder from its title.** Omit `--project`
and `setup` derives the project slug from `--title` (e.g. `"Understood Betsy"` →
`projects/understood-betsy`), so the folder, reader URLs (`/read/<slug>/chapter_01`), and EPUB
path all say what the book is — don't fall back to a cryptic Gutenberg id like `g5347`. If that
title-slug already exists, the new project gets a `-2`, `-3`, … suffix. Pass `--project <slug>`
explicitly only to **re-run on an existing project** (it's used verbatim and reuses that folder;
relying on `--title` would mint a new numbered folder instead).

**Don't launch a browser to identify the book.** To get the title/author for the slug, make a
single `WebFetch` on the source URL. Never invoke the `/browse` (or any browser) skill here: it
loads its whole ~600-line skill body into context just to read one fact off a static page.
`CLAUDE.md`'s "use `/browse` for all web browsing" rule is about interactive/QA browsing of the app
under development — reading a public page is the carve-out.

```bash
python scripts/harness.py setup \
  --target-lang Spanish --locale mx \
  --title "<Title>" --author "<Author>"
# add --url <gutenberg-url> if there is no local source.txt yet,
#   or --epub <path/to/Book.epub> for a publisher EPUB (title/author default to its metadata),
#   or --ocr <folder> for a book from the OCR library (below; title/author default to its record).
# add --project <slug> only to re-run on / target a specific existing project folder.
# --always-dialogue / --always-images pin the prompt-prefix opt-ins (see below);
#   omit them unless the user asks — they default to auto, which is usually right.
```

**From the OCR library (`--ocr`).** The sister project `ocr_texts` holds several hundred books
as corrected text, so a few words of the title are enough to start one:

```bash
python scripts/harness.py ocr-find "burgess seashore"     # read-only; JSON on stdout
python scripts/harness.py setup --ocr <folder> --author "<Author>" --group <id>
```

1. **Pick the folder from `matches`.** One match: say which book it is and go on. Several:
   show title, author, words and `built` for each and ask; the same title can be there twice,
   from different sources. None: ask for a URL or a file. If `projects` is not empty, the
   book may already have a translation project: ask before starting another.
2. **Relay `warnings`** (words waiting for review, items flagged for a person, corrections
   newer than the text). They are advice, but a text that needs a rebuild is better rebuilt
   first. `readiness` says what is behind them, and `readiness.proofed` is how the text scored
   on hand-proofed pages (null: nobody proofed any). Don't search the folder for other files:
   `source.reviewed.txt` in it is an **older** text, not the corrected one.
3. **Run `setup --ocr <folder>`.** Leave out `--title` (the record has it) unless the user wants
   another. Most records have no author, so pass `--author` (or set it later with
   `config-set --key author`). If the split fails, the import is still done: follow the error
   and run `split` on the project it names, not `setup --ocr` again. It copies `source.txt`,
   `headings.json`, the pictures and any content review, and never writes to `ocr_texts`.
4. **Read the section list**, not only `warnings`. "the split did not use them" usually means the
   printed table of contents caught the headings: remove the contents list from the
   **project's** `source.txt` and `split` again. Footnotes are not imported on this path; a
   warning counts the paragraphs that look like notes.
5. **If `reviews` is not empty, show the user the review's Cut/rewrite items and ask** which to
   make. Make the approved ones in the project's `source.txt` now, before drafting, then
   `split`. With `matches_source: false` the review read an earlier build, so find each passage
   by its quote; its line numbers are off.

A re-run with `--ocr` refuses once the project's text differs from the library's, so it can't
undo those cuts. To split again, use `split`, or `setup --project <slug>` without `--ocr`. The
library is the `ocr_texts` folder beside this repo, unless `ocr_library` in `app_config.json`
names another place.

**Book groups.** `setup` returns `groups` (`available`, `joined`). When groups exist and the book
joined none, ask the user whether it belongs to one — a **series** shares characters (its siblings
pre-fill names, address pairs, style answers and vocabulary), a **domain** shares vocabulary and
style answers (the horse books). Pass `--group <id>` to `setup`, or afterwards run
`python scripts/harness.py group join --project <slug> --group <id>` (add `--kind series|domain
--about "..."` to create a new group), then `python scripts/harness.py precedent --project <slug>`
to rebuild the sibling snapshot the drafting steps read. A group id is also a scope for house rules
and house-lexicon entries (`group:horses`).

**Collections (several works, one volume).** An anthology or two short books bound together is
one project per work plus a collection over them — never one project with the works as
chapters. `setup` each work on its own, then **before drafting any style guide** run
`python scripts/harness.py collection-create <slug> --members <a> <b> ... --title "<volume>"`
(`--group <id>` to reuse a group, `--group-kind series` when the works share a cast). That joins
the works to one book group, so each later work's style guide and glossary pre-fill from the
earlier ones. Then draft and translate each work in member order as an ordinary book. If the
result lists `stale_precedent`, run `precedent --project <slug>` for each. The volume EPUB is
`collection-epub <slug>` (see `docs/TRANSLATE_HARNESS.md` § Collections).

`setup` also accepts `--always-dialogue` / `--always-images`, which force the dialogue block and
image bullet onto every chunk so the cacheable prompt prefix stays byte-identical book-wide. Both
default to **auto** (on when the book needs it), and **`setup` is no longer the only place to set
them** — `config-set --key always_include_dialogue --value on|off|auto` changes either at any point
in the book, including after chunks are translated. Prefer that; never re-run `setup` to change a
prompt-rendering preference, because `setup` re-splits from `source.txt` and rewrites `chunks/`.
See `references/chunk.md` §3c.

`--chapter-pattern` now **defaults to `auto`**, which detects the best-fit pattern from the
source text itself — you rarely need to set it. The named patterns are still selectable:
`roman` (Chapter I, II …), `numeric` (Chapter 1, 2 …), the titled variants
`chapter_roman_titled` / `chapter_numeric_titled` (a title on the *same* line, e.g.
`CHAPTER I. WATHO.` — the common Gutenberg shape), `allcaps_heading`, `bare_roman`, or
`custom` (with `--custom-regex`). On **both** the `--url` and the local `source.txt` path,
`setup`/`split`/`split-preview` now return `pattern_used` (what it split on), `suggested_pattern`
(what the text/HTML implies), and a `chapter_report`. If `pattern_used` ≠ `suggested_pattern`,
or `warnings` is non-empty (e.g. "1 chapter for an 87 KB source"), the split is probably wrong —
re-run with the suggestion. Confirm the printed `chapter_count` looks right and `chunks_dir_exists`
is `false`. (The lang/locale defaults are Spanish/mx — surface them to the user rather than
assuming silently. The model is **not** chosen here; on the API path it is confirmed at the
`references/translate-api.md` cost gate, and on the workers path the worker tier is chosen in
`references/translate-workers.md`.)

Navigation/boilerplate (the title page, a `CONTENTS`/table-of-contents listing, a list of
illustrations, a copyright/transcriber's note) is **auto-stripped** — never written, numbered, or
translated — and each stripped heading is reported back under `dropped` in the `setup` /
`split-preview` / `split` output. Confirm `dropped` matches what you expected. Real front matter
(foreword, preface, prologue, dedication, author's note …) is auto-detected and **kept**, and it
renders its *translated* heading in the EPUB automatically — no manual relabel.

**EPUB sources (`--epub`).** Before splitting, the importer drops publisher and edition
documents: the cover, title page, copyright/ISBN page, TOC and publisher ads. It returns
them as `epub_dropped_docs` (`[{doc, reason}]`, with `source_format: "epub"`). **Relay that
list to the user.** If a real page was dropped, or an ad kept, re-run `setup` with
`--keep-doc <file>` / `--drop-doc <file>`. Headings come from the EPUB's own table of
contents, so expect `pattern_used: "headings"`. A chapter's subtitle is kept as its first
body line, not split on. The full decision record is `ingest_report.json`; the rules
are in `docs/INGEST_EPUB.md`. Footnotes behave as on the `--url` path below.

**Footnotes — keep as reader footnotes, or drop?** On the `--url` / `--epub` path, `setup` **imports**
Gutenberg footnotes by default: it captures each note as a survivable `[FOOTNOTE:N]` token in the
body plus a `footnotes.json` sidecar, and reports `footnotes_detected` (count) and `footnotes_mode`
(`import`) in its output. **If `footnotes_detected > 0`, STOP and ask the user** — AskUserQuestion
with two options, *"Keep as translatable reader footnotes"* and *"Drop them"* — since footnotes
noticeably change the reader experience and add a small paid step later (`references/footnotes.md`). Then:
- **Keep** → nothing to run; the tokens ride through split/chunk/translate untouched. Tell the user
  the note bodies get translated after the chapters, in `references/footnotes.md`. Persist and log:
  ```bash
  python scripts/harness.py config-set --project projects/<slug> --key footnotes_decision --value keep
  python scripts/harness.py log-event --project projects/<slug> \
    --event footnotes_decision --data '{"decision":"keep"}'
  ```
- **Drop** → run `python scripts/harness.py footnotes drop --project projects/<slug>`, which strips
  the tokens from `source.txt` + chapters and deletes the sidecar (no re-fetch). Persist and log:
  ```bash
  python scripts/harness.py config-set --project projects/<slug> --key footnotes_decision --value drop
  python scripts/harness.py log-event --project projects/<slug> \
    --event footnotes_decision --data '{"decision":"drop"}'
  ```

Footnote detection only happens on the `--url`/`--epub` paths — a project seeded from a local
`source.txt` can't detect or import them (`footnotes_detected` is `0`), so there is nothing to ask.
When none are detected, persist that so later sessions skip the footnotes beat:
```bash
python scripts/harness.py config-set --project projects/<slug> --key footnotes_decision --value none
```

**How the split picks boundaries.** On the `--url` path, ingest writes `headings.json` next to
`source.txt` — the book's own `<h1>`–`<h6>` outline. `--chapter-pattern auto` (the default) anchors
on it whenever one heading level convincingly partitions the text, and reports
`pattern_used: "headings"`. That is ground truth from the markup, so it is immune to the ways
flattened prose fools a regex: image captions shaped like titles, hand-typeset multi-line headings,
Title-Case chapter names in an otherwise ALL-CAPS book, a book that mixes `CHAPTER 1` with
`CHAPTER II`. When there is no sidecar (a project seeded from a bare `source.txt`, or ingested
before the sidecar existed) or no level is convincing, `auto` falls back to the regex patterns
exactly as before.

**`suggested_pattern` only knows about the regex patterns.** It will routinely disagree with
`pattern_used` when the outline wins. That is expected — do **not** "correct" it by re-running with
the suggestion.

**Refine the split if it looks wrong** — the `setup` split misfires, reports "No chapters
detected," or a *real* section is mis-numbered as a chapter (or vice-versa). Don't hand-edit
`source.txt` (it desynchronizes `headings.json`, which then reports `unlocated` headings); use the
review beat, which mirrors the web GUI's Stage 2:

```bash
# Dry-run: prints each section tagged front_matter / chapter / back_matter, a
# `dropped` list, a `ledger`, and the `heading_outline` level table. Writes nothing.
python scripts/harness.py split-preview --project projects/<slug>

# Wrong heading level? The level table names the alternatives — one flag, no regex.
python scripts/harness.py split-preview --project projects/<slug> \
  --chapter-pattern headings --heading-level h3

# Happy with the preview? Commit it (rewrites chapters/, clearing any stale files).
python scripts/harness.py split --project projects/<slug>  # + the same split flags
```

**Reach for `--heading-level` before `--custom-regex`.** When `section_count` looks wrong on a book
that has an outline, read `heading_outline.levels` — each `h1`..`h6` comes with its section count
`n`, `median_chars`, and how many are stubs (`tiny`). Picking the right level is almost always the
fix; a hand-written regex almost never is.

`--heading-level` also *selects* the outline path, so it works on `auto` without
`--chapter-pattern headings` — including when `selected` is `null`. A short book (say 4 chapters) is
under the 5-section minimum, so the gates decline and `auto` alone falls back to a regex even though
`levels.h2.n` reads 4. Naming the level is the whole fix. It needs a sidecar to act on: with no
`headings.json` the regex patterns still run and a warning says the flag had nothing to bite on.

**A `headings.json` that exists but won't parse is reported, not ignored.** Under `auto` it comes
back as a warning and the regex patterns run; under `--chapter-pattern headings` it is a hard error.
Re-ingest from the source URL to rebuild it — that path is the only supported writer.

```jsonc
"heading_outline": {
  "selected": "h2",
  "reason": "n=66 median=6015 tiny=1",
  "levels": {
    "h2": { "n": 66, "median_chars": 6015, "tiny": 1, "skew": 13.2 },  // 65 stories + preface
    "h3": { "n": 14, "median_chars": 9528, "tiny": 0, "skew": 25.2 }   // in-story section numbers
  },
  "unlocated": []
}
```

**Read `dropped` — it now reports every section that was detected but not written**, not just
boilerplate. `reason` is one of `boilerplate` (Contents, Title Page, …), `too_short` (below
`--min-chapter-size`, with the `chars` it had), `empty`, `unparsable_number`, or
`before_first_heading` (text above the first section, which no heading claims). A `too_short` row
for a title-page fragment is **informational, not an error** — it is how a vanished dedication or a
swallowed title fragment becomes visible instead of silently disappearing. `ledger` is the
at-a-glance version; a gap between `chapter_level_headings` and `sections` is a prompt to read
`dropped`, not a failure (a numeral heading merged into the title after it consumes two).

**"N words before the first section are in no section" means: read the top of `source.txt`.** A
title page or contents list can stay out. A dedication or epigraph would be lost: put a heading
line above it in the project's `source.txt` (`DEDICATION`; for any other heading, name it with
`--front-matter-title`), then `split` again. `headings.json` needs no change.

**`unlocated` headings mean `source.txt` and `headings.json` disagree** — almost always because
`source.txt` was edited after ingest. Those headings are skipped and a warning fires. Re-ingest
rather than patching around it.

**Force-tagging KEEPS a section, it never removes one.** `--front-matter-title` /
`--back-matter-title` are repeatable and force a *real* heading the keyword auto-detect missed
(e.g. "To the Teacher") to be tagged matter so it isn't mis-numbered as a chapter — the section is
still written, translated, and included. **Do not** declare the title page / `CONTENTS` /
boilerplate here: that would un-strip them and push the junk through the whole pipeline. They drop
on their own; leave them alone. Built-in keyword auto-detect (preface, dedication, epilogue …)
stays on unless you pass `--no-auto-front-matter` / `--no-auto-back-matter`; boilerplate
auto-strip stays on unless you pass `--no-auto-strip` (only needed for the rare book with a genuine
chapter literally titled "Contents"). Raising `--min-chapter-size` (~500) drops short stray
front-matter lines a loose pattern would otherwise capture. All of these controls also work
directly on `setup` for a one-shot run.

**`--custom-regex` is compiled with `re.IGNORECASE` unless you say otherwise.** This silently
changes what a character class means: under it, `[A-Z][A-Z .,'!?&—-]{2,}` reads as "any run of
letters, spaces and common punctuation" — a description of almost every English paragraph — and
will return whole paragraphs of prose as chapter *titles*. Pass `--custom-regex-case-sensitive`
when you mean the literal reading (the inline equivalent is wrapping the pattern in `(?-i:...)`).

**`--custom-regex-file PATH` reads the pattern from a file.** Use it for anything long: a many-way
alternation full of curly quotes, `$`, `|`, and accented letters is hostile to every shell, and
quoting it inline is how it gets mangled. Mutually exclusive with `--custom-regex`.
