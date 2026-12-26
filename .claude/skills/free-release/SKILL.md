---
name: free-release
description: |
  Take a finished book public on the free channels: make a PDF of the free EPUB, publish
  both as a GitHub release, update the book's page on the site, and put the book on
  archive.org, where readers, search engines and AI agents find it. Drafts the Spanish
  subject tags, shows every public action at one approval gate, then releases, and reads
  the public item back. Also publishes a new edition of a book already out, or adds what
  an earlier release lacked. Run after book-metadata, which writes the book and its site
  texts, and before kdp-publish. Use when asked to "release the book", "publish the book
  on the site", "put it on archive.org", "upload to the Internet Archive", "make the PDF",
  "publish a new edition", "mirror the books", or "free-release".
allowed-tools:
  - Bash
  - Read
  - Write
  - Edit
  - AskUserQuestion
---

# free-release

You do the judgment work: the subject tags, the note on a new edition, looking at the PDF.
**`scripts/free_release.py`** does the rest and refuses what must not go out. One STOP
gate (G1) sits before anything is public.

## Where this sits

```
book-metadata: the edition, the site texts, both EPUBs built and verified
  → free-release: PDF → GitHub release → the site → archive.org
  → kdp-publish: the store listing               (only for a book that goes to KDP)
```

- **The site is where readers are sent.** GitHub hosts the files. Archive.org is a second
  host and the way strangers find the book.
- **The book needs its folder in the site repo** (`libros/<slug>/` with `libro.toml` and
  `portada.jpg`). book-metadata leaves a proposed `libro.toml` in `metadata_draft.md`.
- **Nothing here writes the book.** A wrong title, description or credit is fixed in
  book-metadata, and the EPUB rebuilt.

## The CLI (read first)

`python -X utf8 scripts/free_release.py <command> --project <slug>` prints one JSON object
and mirrors it to `projects/<slug>/.harness/release/last_output.<command>.json`.

```bash
python -X utf8 scripts/free_release.py status  --project <slug>
python -X utf8 scripts/free_release.py pdf     --project <slug>
python -X utf8 scripts/free_release.py check   --project <slug>
python -X utf8 scripts/free_release.py github  --project <slug> [--dry-run]
python -X utf8 scripts/free_release.py site    --project <slug> [--with-archive] [--dry-run]
python -X utf8 scripts/free_release.py archive --project <slug> [--test] [--dry-run]
python -X utf8 scripts/free_release.py verify  --project <slug> [--test]
```

First time on a computer: `pip install -r requirements-release.txt`, and Calibre for the
PDF. The user signs in to archive.org with `ia configure`, **in their own terminal**: it
asks for a password. If `ia` is not on the PATH, give them the full path to `ia.exe` in
Python's `Scripts` folder.

## Flow

### 1. Status

`status` compares the local files with what is public:
- **`github.action`:** `new_book`, `new_edition` (the EPUB differs from the released one),
  `add_pdf`, `replace_pdf`, or `unchanged`.
- **`archive.action`:** `create`, `update` or `unchanged`. `archive.errors` covers the
  account.
- **`blockers`:** settle each one first. A failed EPUB check or an EPUB older than the last
  edits goes back to book-metadata; KDP Select has to end before a book is given away.
  The `release.json` and PDF blockers are the next two steps.
- **`warnings`:** tell the user. An already released EPUB can go to archive.org as it is,
  even with later edits in the project.

### 2. The PDF

`pdf` makes `libre/<slug>.pdf`, half a letter sheet per page, and checks it against the
EPUB: every word, every picture, the cover. Then **look at it**: render the contents page,
a chapter opening, a page with a picture and the notes, and read the images. A check
cannot see a caption cut from its picture or a verse that wraps badly.

### 3. The tags

Write `projects/<slug>/.harness/release/release.json`:

```json
{
  "subjects": ["Charlotte M. Yonge", "novela histórica", "Edad Media", "literatura infantil"],
  "edition_note": "Only for a new edition: what changed, in Spanish, one or two sentences."
}
```

- **`subjects`:** plain Spanish phrases a reader would type: the author, the subject, the
  genre, the use. At most 10 with the house tags, which are added by themselves. Never the
  BISAC or LCSH headings.
- **`archive_id`:** leave it out. The address is the house prefix and the site slug.

Run `check` until it is clean. It prints the archive.org item in full.

### 4. STOP, G1: approve the release

Run `github --dry-run`, `site --with-archive --dry-run` and `archive --dry-run`, then end the
turn with (their «run it first» warnings are expected here):
- the PDF's path and page count, and anything that looked off;
- the item as `check` prints it: address, tags, description, credits, license, rights;
- **every public action, in order:** the GitHub release or added file, the site's lines and
  the push, the archive.org item;
- that the archive.org address is permanent, and that the item shows the account's email.

**Ask in plain text, at the end of that message,** not in an AskUserQuestion dialog: text
printed just before a dialog is hidden behind it. Several books can share one gate.

**The first book, or a changed PDF layout:** offer a test item first, `archive --test`. It
is public but unlisted in the library, and archive.org deletes it after about 30 days.

### 5. Release

In this order, so no page links to a file that is not there yet:

1. `github`
2. `site`, then commit and push **in the site repo**, only that book's `libro.toml`
3. `archive`
4. once `verify` says `processing: false` (about half an hour), `site --with-archive`, then
   commit and push again: the page says «Leer en línea», so the reader has to exist

For several books, do each step for all of them, with one commit per push.

### 6. Read it back

`verify` checks that the public files are ours, byte for byte, that the metadata is as
drafted, and that archive.org's own text of the book has its accents.
`processing: true` means archive.org has not made the reader's files yet. That takes
about half an hour, sometimes hours: check again later rather than polling closely.

Then give the user:
- the links: the book page, the release, the archive.org item;
- **Open Library:** the `open_library` fields from `verify`, to type into its «Add a book»
  form. Automatic import needs a privileged account;
- for a book that goes to KDP: run `kdp-publish` next.

## A new edition

Rebuild through book-metadata with its new version, run `pdf`, write a new `edition_note` (the
script refuses one an earlier release already carries), and go through the same gate. GitHub gets a new release and the old one stays. The archive.org
item keeps its address: the new files replace the old, which stay under `history/files/`.

## Notes

- **House settings** are the `archive` block of `prompts/publish_defaults.json`: the
  prefix, the tags every book gets, and the credit lines that say the translation was made
  with the help of AI. Keep that statement on every item.
- **The account** has to be the site's own email (`correo` in `sitio.toml`, or `uploader`
  in the settings). The script refuses another, because the email is public for good.
- **A collection page of our own** needs 50 items on archive.org. Until then the house tag
  is what groups the books.
- **Rerunning is safe.** Every command compares first and reports `unchanged`. The exception is
  `archive --test`: its address has the day in it, so on another day it makes a second item.
- **`projects/` is gitignored,** so Glob and Grep return nothing there.

## Friction logs

Runs of this skill are logged in `.claude/skill-friction-logs/free-release/`. When the user
asks for a friction log, invoke the **`friction-log`** skill rather than hand-rolling it.
