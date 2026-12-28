# Pictures from scans

For a book that came **without its pictures** (Gutenberg often drops them), with
**fewer** than a fuller edition has, or with **poor** ones (thumbnails, muddy
halftones, cropped plates). The pictures come from a scanned edition of the same
book: the Internet Archive, Wikimedia Commons, or a scan or PDF the user has.

**Division of labour: you look, code fetches and cuts, the user picks.** You read the
contact sheets and the cuts. `scans` finds the editions, fetches the pages, cuts each
plate, ranks the scans and places the figures. The user picks on the board. **No
Codex and no spend anywhere in this flow.** A plate can still go on to a normal
`restore` job afterwards, if the user wants it cleaned further.

Where a plate lands depends on the book:

| Case | Lands as | Writer |
|---|---|---|
| **Add** (no pictures) or **supplement** (a plate the book lacks) | a new `[IMAGE]` + `[CAPTION]` block after a paragraph | `harness figures apply` |
| **Replace** (a better scan of a picture the book has) | the same file, new pixels, behind a backup | `image_pass.py apply --from-board` |

## The board

The user's side is the **"Pictures from scans"** workspace on the board's **New
images** tab: **`/image-pass/<slug>#type=new&ws=scans`** (`/figures/<slug>` redirects
there). Its five steps:

1. **Scans:** what was found, which are in use, which were left out and why. The user
   can leave a scan out (its cuts stop being ranked and picked) or take it back.
2. **Plates:** every plate in every scan it was cut from, best ranked first. The user
   clicks "Use this" to pick another scan for a plate. **The pick is per plate**, so a
   book can mix scans. The lightbox flips between a plate's cuts.
3. **Cuts:** the picked cut beside its page with the box drawn. "Adjust the box" opens
   an editor: drag the box or its corners, turn the plate, "Cut again". It recuts at
   once from the page on disk; nothing is downloaded from the page.
4. **Place and caption:** the figure cards (Spanish caption, alt text, chapter,
   paragraph, where it lands on each side, Approve). A plate that matches a picture
   the book already has shows "a better scan of …" instead, with a link to its card.
5. **In the book:** what is inserted.

The page writes picks, scans left out and hand boxes to `scans.json`, and captions,
places and approvals to `figures.json`. A pick made after `scans import` moves the
figure to that cut by itself. None of it changes the book.

## The flow

```bash
# 1. Find editions. Any of the four; run it again to add more.
python scripts/image_pass.py scans search --project P --title "Pollyanna" --author Porter
python scripts/image_pass.py scans search --project P --commons "Pollyanna Mulford"
python scripts/image_pass.py scans search --project P --ids pollyanna00port_2
python scripts/image_pass.py scans search --project P --local "D:/scans/pollyanna.pdf" --year 1913

# 2. Candidate leaves of the likely scans, small, and contact sheets of them.
python scripts/image_pass.py scans leaves --project P --sources id1,id2

# 3. Your reading of the sheets: which leaf is which plate.
python scripts/image_pass.py scans triage --project P --json-file .../scan_triage.json

# 4. Fetch those leaves full size and cut every plate from every scan.
python scripts/image_pass.py scans cut --project P --dry-run     # say the downloads first
python scripts/image_pass.py scans cut --project P

# 5. Is a plate one of the book's own pictures?
python scripts/image_pass.py scans match --project P

# 6a. Add / supplement: the picked cuts into figures.json, each placed.
python scripts/image_pass.py scans import --project P
# 6b. Replace: a matched plate as candidate 9+ on its picture's card.
python scripts/image_pass.py scans candidates --project P --dry-run
python scripts/image_pass.py scans candidates --project P

# Any time: where it stands; leave a scan out; pick by hand.
python scripts/image_pass.py scans status --project P
python scripts/image_pass.py scans drop --project P --source id [--undo]
python scripts/image_pass.py scans pick --project P --picks plate=source,plate2=source
```

### 1. Search, and choose the scans to read

`--title`/`--author` searches the Archive. Items that are **lending only** are kept in
the list but never fetched (no page images). Items **printed too late** are kept but
not used (see "Copyright" below). The search also finds sequels and other books by the
author, so **choose by eye**:

- the same publisher and illustrator as the edition the book was translated from,
- the earliest printing, and complete (`imagecount` close to the others'),
- two to four scans. `leaves` with no `--sources` fetches every usable one, which can
  be thirty.

`--commons` searches Wikimedia Commons for single pictures, each under its own free
licence. Its hits are often individual plates someone has already cut, sometimes from
an Archive scan. A whole-book PDF or DjVu on Commons is left out: read that book from
its Archive item instead.

`--local` takes a folder of page images (natural name order) or a PDF (needs
`pip install pymupdf`). A local scan has no date: give `--year`, or `--first-year`
for the year its pictures were first published.

### 2. Leaves: read every sheet

`leaves` fetches the unnumbered leaves near and after page 1 small (the plates are
unnumbered inserts), drops the blank and text-only ones by their ink, and writes
contact sheets of the rest: `scans/sheets/<source>_N.jpg`, 40 to a sheet, each
labelled with its leaf and the page it follows. **Read every sheet.** Blank backs
with a library stamp still get through; skip them by eye.

The output also has the **list of illustrations**, read from the scan's OCR when it
has one (caption plus "facing page N"). Its case and a page number or two are often
wrong. Check it against the plates.

### 3. Triage rows

One row per plate leaf you can see, per scan:

```json
[{"source": "pollyanna00port_2", "leaf": 35, "plate": "station",
  "caption": "\"Are you Miss—Pollyanna?\" she faltered.", "facing_page": "18"},
 {"source": "pollyanna0000elea_q0w8", "leaf": 35, "plate": "station", "rotate": "cw"},
 {"source": "pollyanna00port_2", "leaf": 8, "plate": "library", "facing_page": "frontispiece"},
 {"source": "pollyanna00port_2", "leaf": 36, "plate": null}]
```

- **`plate`** is one short id across all scans (it becomes the figure's id and its
  file, `images/plate_<id>.jpg`). `null` records a leaf as not a plate.
- **`caption`** is the printed caption with its case restored from the book's text.
  Give it once per plate.
- **`facing_page`** is the page as printed, or `"frontispiece"`.
- **`rotate`** (`cw`, `ccw`, `180`) is for a plate printed sideways: read the caption's
  direction on the sheet.
- **`box`** (`[x0, y0, x1, y1]` in the full page's pixels) is for when you can already
  see the found box will miss, as with a vignette with no frame. Usually leave it out,
  look at the cut, and give it only then. The user can also fix it on the board.

All-or-nothing like the other batch commands: one bad row refuses the batch.

### 4. Cut, and look at the cuts

`cut --dry-run` says how many cuts and downloads it would make. A full page is a few
megabytes, so say the count if it is more than about forty. The cut:

- trims the black backdrop, finds the picture by its ink and snaps each edge to the
  printed frame line,
- turns a sideways plate upright and stretches its grey levels (colour plates are
  kept in colour),
- softens before a big reduction (against moiré) and saves at the book size (1000 px
  wide at quality 80 by default; per book with `harness config-set --key
  figure_max_width` and `figure_quality`), plus a full-resolution copy in
  `scans/full/`.

**Read each picked cut and its preview** (`scans/previews/<plate>/<source>.jpg`, the
page with the box drawn on it). The output warns when a cut is **unlike the plate's
other cuts**: a different plate, or a box that missed. Fix it with a new triage row
carrying `box` (only that cut is made again), or leave it for the user's box editor.

The ranking is by the bigger scan first (in steps of 500 px on the long side), then
the less grainy, then the less yellow. It is a starting point: the grain measure can
favour a smaller, softer scan, which is why resolution comes first.

### 5–6. Match, then import or candidates

`match` compares each picked cut with the book's own pictures. A plate that **is**
one of them gets `replaces`. `import` leaves such a plate out, and `candidates` puts
it on that picture's card on the **Existing images** tab, as candidate 9 or later
(composites take 5 to 8). A picture with no job gets a `restore` job prepared for it so
the card has somewhere to hold the candidate. **Do not `generate` that job** unless
the user asks for a drawn restore as well. Then the usual pick gate (G3),
`apply --from-board`, `verify`.

`import` writes `scans/figures_plates.json` and adds each plate to `figures.json`,
placed by, in order:

1. the **caption's own words** in the English text (most period captions quote it),
2. the **OCR of the page the plate faced**, located in the chapters (finds the right
   chapter but lands at the end of the facing page, so check the paragraph),
3. the **subject** (the bird-name logic the Burgess books use).

None of these finds a headpiece. For a picture that opens its chapter, set
`"anchor_en": "@heading"` with its `chapter_id`: it goes directly under the title.

Each figure records `placed_by`. Then **draft the Spanish captions** from the
translation's own aligned sentence holding the caption's English, as the book reads.
Drop the outer quotation marks a period caption carries. Write `alt_es` too:

```bash
python scripts/harness.py figures set --project P --file .../figure_captions.json
```

### STOP — the scans gate

Give the user **`/image-pass/<slug>#type=new&ws=scans`** and end the turn. They pick per
plate, fix boxes, correct captions and places, and approve. When they come back:

- `board` → `scans`: `user_picks`, `hand_boxes`, `dropped_sources`, and how many
  figures are approved.
- `harness figures status` for the captions and places as they now stand.

Then insert and build:

```bash
python scripts/harness.py figures apply --project P --dry-run
python scripts/harness.py figures apply --project P
python scripts/harness.py epub --project P
```

At hand-back, name the illustrator and the scan each plate came from (`provenance`
in `figures.json`). The edition's credit line belongs to **book-metadata**, and a
CC BY plate's `attribution` must be printed there.

## Copyright

- **US public domain is publication before the current year − 95** (1931 in 2026).
  `scans` applies it to every scan.
- **A printing's year is not the pictures' year, but it is an upper bound.** A 1914
  impression of a 1913 book is fine because 1914 is already before the cutoff. A
  later printing (a 1940 reissue) is offered only with `--first-year`, the year the
  pictures were first published, which you must be able to show. For a scan
  already found, name it again: `scans search --ids <id> --first-year <year>`.
- **Commons:** public domain, CC0, CC BY or CC BY-SA. A file under no licence of its
  own ("No restrictions", the Archive's book pictures mirrored through Flickr) is
  offered by the same year rule, from its date or a year in its title. CC BY-NC, fair
  use and anything else is left out and counted.
- Nothing downloaded is executed: pages are decoded by Pillow only, under
  `scans/cache/`.

## What live runs established

**Pollyanna, 2026-12** (8 Stockton Mulford plates from the 1913 Page edition):

- 89 Archive items came back for "Pollyanna" / Porter: 34 usable, the rest lending-only
  or too late. Two complete scans had all eight plates. `pollyanna00port_2` (a 1914
  impression, 3330 × 5107 pages) beat `pollyanna0000elea_q0w8` (1604 × 2484) on every
  plate.
- **Plates can be printed sideways** (the station scene). Read the caption's direction
  on the sheet and give `rotate`.
- **A vignette with no frame line needs a hand box.** The found box missed the sky.
- **Small caps defeat a caption search of the OCR.** The list of illustrations and the
  unnumbered leaves find plates; searching the OCR for the caption does not.
- **The OCR's page index can be off by a leaf or two** (362 OCR pages against 360
  numbered leaves). `scans` lines it up by the printed page numbers.
- **A frontispiece goes at its scene**, not at the front: place it where the caption's
  words are.
- All eight placed by caption, on the same paragraphs chosen by hand. Seven of the
  eight automatic cuts matched the hand-checked ones to the pixel.

**The Light Princess, 2026-12** (5 Arthur Hughes plates from the 1867 Strahan
*Dealings with the Fairies*, 1 L. Leslie Brooke plate from the 1890 Routledge one):

- **Search the collection the story first appeared in**, not only its own title: the
  original pictures were in *Dealings with the Fairies*, and the 1891 and 1893
  *Light Princess* scans had none.
- **The page map can number a plate.** The 1890 scan's map counted the Brooke plate
  and its blank back as pp. 89-90, so it was not an unnumbered leaf. `leaves` now
  also offers a numbered leaf whose OCR is caption-short and does not show its own
  number (`numbered_as` on its row), and the facing-page lookup takes the nearby
  leaf that does show the number.
- **The facing-page place can split a lead-in from what it introduces** ("muttered
  the following words:—" before a verse). A place after a paragraph ending in a
  colon or a dash now moves down past it by itself (`past_lead_in`); still read
  `en_context` in the `figures apply --dry-run`.

**The Giant's Heart, 2026-12** (2 Hughes plates, 1867; 1 Brooke plate, 1890):

- **A caption that is mostly names matched the wrong scene.** "Buffy-Bob and
  Tricksey-Wee receive visitors" shared 60% of its runs with a chapter I sentence,
  by the two names alone. A caption now places only on shared words that include
  one that is not a name (a word the book never writes in lower case) nor a small
  word. With no facing page, such a plate comes back `unplaced`: place it by hand.
- **A Brooke vignette has no frame line.** The found box took only the spiders;
  it needed a hand `box`, and the first one took in the printed caption. Read the
  preview after a hand box too.
- The 1890 page map was right for this plate (leaf 123 unnumbered), so the
  numbered-plate fix was not exercised here; a full sheet of the story's leaves
  found nothing `leaves` had missed.

## Files

`.harness/images/scans/`: `scans.json` (sources, plates, picks: the state),
`cache/<source>/` (downloads: `small/`, `full/`, `page_numbers.json`,
`hocr_pages.json`), `sheets/`, `cuts/<plate>/<source>.jpg` (book size), `full/` (full
resolution), `previews/`, `figures_plates.json` (what `import` handed to
`src/figures.py`). A scan candidate is `jobs/<id>/cand_NN.png` with
`cand_NN.scan.json` beside it.
