# Combine + EPUB

Load this on the workers path when chapters are translated and you need the downloadable EPUB, or
when `status` reports `combine_stale`. (API `translate` auto-builds.)

## chapters/*.txt — what it actually holds (read this)

`projects/<slug>/chapters/<chapter_id>.txt` is **dual-purpose**:

- the split step writes the **English** section text there (`setup` / `split`);
- combine **overwrites it with the translation**.

So on a translated project that file is Spanish; on a workers-path project that predates the
auto-recombine it may still be **English**; and after a redo it may hold the **previous**
translation. The EPUB does not care — `epub` builds from `chunks/*.json` via
`build_epub_from_chunks` — but the **web reader does**: `/api/alignment/...` reads this file to
re-derive paragraph breaks and `[IMAGE:...]` placement, so stale content means mis-tagged paragraphs
and dropped or misplaced images.

`translate-commit` now recombines each chapter as it completes (`recombined` in its output). Repair
or backfill explicitly:

```bash
python scripts/harness.py combine --project projects/<slug> [--chapters <spec>]
```

Only **fully-translated** chapters are written; partial ones come back under `skipped`. `status`
flags drift as `combine_stale` — if that list is non-empty, run `combine` before handing out a
reader link. (Chapters edited in the web UI's chunk editor can also show up there; that is real
drift, not a false alarm.)

> **Stitching contract.** Chunks are created with **zero overlap**, so `combine` is a plain
> concatenation of each chunk's translation (one blank line at every boundary) — there is no
> overlap de-dup, on either backend. The prompt's "previous section" block is **continuity context
> only and is never re-combined.** Overlap/combine de-dup is disabled (known-broken): `combine`
> hard-fails if a chunk ever carries overlap. So a worker must translate its **whole** chunk and
> never drop content that also appears in the previous-section block. See
> `docs/design/TRANSLATE_HARNESS_FRICTION_LOG_4.md` #20.

## Step 5 — EPUB (translated chapters only)

**When `flow.epub_after_final_review` is `auto`** (`status.defaults.flow`), build without asking
once the final board is applied (and footnotes embedded). End the run with one message: the
EPUB path, the included/skipped chapters, and the image-pass / book-metadata / kdp-publish
pointers below as a single line of next steps. The run stops there; none of those skills
starts on its own.

> **Images first.** If the book's images need work — lettering on a map still in English, a
> dirty scan, no cover — run the **`image-pass`** skill before building. It replaces files in
> `images/` under their original names, so the EPUB picks them up with no other change; an EPUB
> built earlier keeps the old pictures until it is rebuilt.

> **Finishing the book?** Run the **`book-metadata`** skill before the final build, after the
> content review. It writes what the book says about itself: the Spanish title, subtitle,
> translator, description, subjects, the title page and copyright page (`project.json`,
> `edition_notice.json`), the «Sobre este libro» page (`about_book.json`) and the site's
> texts. Only an EPUB built afterwards carries them. A book posted on the site needs
> nothing more.

> **Publishing to KDP?** Run the **`kdp-publish`** skill after `book-metadata`. It writes the
> store listing (`kdp_listing.json`) and reads the book as `book-metadata` left it; it does
> not change the EPUB.

The API `translate` run chains through combine, epub, and align, building the EPUB from translated
chunks only and reporting exactly which chapters shipped. On the **workers** path you already
aligned each set in translate-workers 4B-e (the reader reads `alignments/`, not the EPUB), so here
you only (re)build the EPUB — the downloadable deliverable — from whatever chapters are translated
so far:

```bash
python scripts/harness.py epub --project projects/<slug>
# Title/author/language resolve from project.json (spanish_title first), then setup; pass them to override.
```
Report the included/skipped chapter lists so a partial translation is never mistaken for a complete
book. The file is named after the resolved title (`<spanish_title>.epub`, `:` and other reserved
characters become `-`) — the same name the web UI's Export tab writes, so a rebuild replaces it.
Confirm the EPUB landed:
```bash
ls projects/<slug>/*.epub
```
