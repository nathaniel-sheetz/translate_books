# Prompt Templates

Every LLM call in this project renders a plain-text template from `prompts/`. Editing
those files is how you change what the models are told — no code change required.

---

## The template format

Templates are **plain text with `{{variable}}` placeholders**. Substitution is a literal
string replace (`render_prompt` in `src/utils/file_io.py`), not Jinja2:

- No conditionals, no loops, no filters, no expressions.
- A placeholder left unfilled raises `KeyError` naming the variable, so a typo fails
  loudly instead of shipping `{{styl_guide}}` to the model.
- Anything you don't recognize, leave alone — the caller decides what gets passed.

(Jinja2 *is* used elsewhere in the repo, for the edit-review HTML report at
`web_ui/templates/edit_review_report.html.j2`. That is a report template, not a prompt.)

### Header comments

A prompt file may open with `#` comment lines documenting its version and variables.
Everything before the first line of eighty `=` characters is stripped before the prompt
reaches the model, so those notes cost you nothing:

```
# Translation Prompt Template
# Version: 1.3
# Available variables: book_title, source_text, ...

================================================================================
YOUR ROLE
================================================================================
...
```

---

## Customizing a prompt: the `.example.txt` rule

These prompts are meant to be edited per-user. Each ships as a checked-in
`<name>.example.txt`, and the loader prefers your own `<name>.txt` when it exists
(`_resolve_prompt_path` in `src/style_guide_wizard.py`, `_resolve_dialogue_path` in
`src/utils/text_utils.py`). Your copy is gitignored, so your edits never collide with an
update to the shipped defaults.

```bash
# Take ownership of the translation prompt
cp prompts/translation.example.txt prompts/translation.txt

# Edit it — it is now the one that gets used
```

The overridable prompts, exactly as listed in `.gitignore`:

| Your copy (gitignored) | Shipped default | Controls |
|---|---|---|
| `prompts/translation.txt` | `translation.example.txt` | The main translation prompt |
| `prompts/style_guide_generate.txt` | `style_guide_generate.example.txt` | How the style guide is drafted |
| `prompts/style_guide_questions.txt` / `.json` | `style_guide_questions.example.*` | The style-guide question set |
| `prompts/glossary_bootstrap.txt` | `glossary_bootstrap.example.txt` | Glossary candidate translation |
| `prompts/dialogue.txt` | `dialogue.example.txt` | Spanish dialogue formatting rules |
| `prompts/translator_note_default.txt` | `translator_note_default.example.txt` | Pre-filled "Note from the Translator" |
| `prompts/house_style_rules.json` | `house_style_rules.example.json` | The house rules: global ones in the translator's cached prefix, triggered ones in the chunks that need them, mechanical ones fixed at commit, draft-only ones pre-answering the questions they `settle`; the judges read them too |
| `prompts/house_lexicon.json` | `house_lexicon.example.json` | Words rendered the same way in every book (or every book of a group) that has them; pre-fills the glossary. Replaces `forced_glossary_terms.json` |
| `prompts/book_groups.json` | `book_groups.example.json` | Which books form a series or a domain; siblings pre-fill style answers, address pairs and glossary |
| `prompts/decisions_taxonomy.json` | `decisions_taxonomy.example.json` | The kinds of hard decision the decisions scan looks for, with your past examples (category defaults live in the house rules, as rules that settle `decisions:<category>`) |
| `prompts/kdp_defaults.json` | `kdp_defaults.example.json` | The KDP listing's house defaults: canonical translator name, imprint, title descriptors, rights and copyright-page templates (`docs/KDP_PUBLISH.md`) |
| `prompts/publish_defaults.json` | `publish_defaults.example.json` | The free-library (`libre`) build's house settings: the license and its Scripture carve-out, the site and feedback links, the edition-label format (`docs/KDP_PUBLISH.md`, "Build targets"), and the archive.org item (`archive`, read by `free_release.py`) |
| `prompts/kdp_description_examples.md` | `kdp_description_examples.example.md` | The Amazon descriptions the `kdp-publish` drafting step imitates, annotated |
| `prompts/book_metadata_guide.md` | `book_metadata_guide.example.md` | The voice, the writing rules and the model texts the `book-metadata` skill follows when it drafts a book's copyright page, description, site texts and «Sobre este libro» |
| `prompts/quotation_judge_examples.json` | `quotation_judge_examples.example.json` | The worked cards the `quotation-pass` judge wave reads before ruling on proposed NBLA edits |
| `prompts/harness_defaults.json` | `harness_defaults.example.json` | How much of a translate-harness run proceeds unasked: the backend, worker and review models, the sample size, and which gates pass on their own. The shipped default asks at every gate; `harness_defaults.semi-auto.example.json` is the recipe for about six pauses per book (`.claude/skills/translate-harness/references/defaults.md`) |

Every other prompt in `prompts/` is tracked directly — edit it in place and the change is
a normal commit.

> `prompts/dialogue.txt` is the one the dialogue judge checks translations against. If you
> change your dialogue conventions, change them here, or the judge will keep flagging
> prose that matches your actual intent.

---

## What each prompt does

### Translation

| File | Used by |
|---|---|
| `translation.txt` | Every translation call, on all three backends |
| `retranslate_sentence.txt` | The reader's per-sentence Retranslate button |
| `dialogue.txt` | Injected into translation prompts as `{{dialogue_instructions}}` |

### Setup beats

| File | Used by |
|---|---|
| `style_guide_questions.txt` / `.json` | The fixed + conditional question set |
| `style_guide_generate.txt` | Drafting the style guide from your answers |
| `glossary_bootstrap.txt` | Proposing translations for glossary candidates |
| `glossary_bootstrap_word.example.txt` | Single-word glossary variant |
| `address_map_generate.txt` | Drafting the usted/tú address map |

### Judges

| File | Used by |
|---|---|
| `judge_dialogue.txt`, `judge_dialogue_batch.txt` | Dialogue-compliance judge |
| `judge_address.txt`, `judge_address_batch.txt` | Forms-of-address judge |
| `address_forms.txt` | The shared usted/tú detection rubric both address judges load |
| `judge_absolute.txt` + `_full_context` / `_no_voice` | Absolute-score evaluator variants |
| `judge_pairwise.txt` + `_full_context` / `_no_voice` | Pairwise model comparison |
| `house_style_rules.json` | The house rules merged into every book's translator, editorial-judge, audit-panel and triage prompts |

`house_style_rules.json` is **data, not a template**: it is parsed with
`json.loads`, never passed through `render_prompt`, so the `{{placeholder}}`
format above does not apply to it. It follows the per-user rule all the same —
your copy wins, and a fresh clone falls back to the checked-in
`house_style_rules.example.json`, so the rules are never simply missing. Keep
rule `id`s and their wording as shipped unless you mean to diverge: that id is
the key rule suppressions and per-rule precision are computed on, so two installs
disagreeing about what an id means would corrupt both. A book's own
`style_rules.json` sidecar adds to it, and can turn a house rule off for that
book with `{"id": ..., "off": true, "reason": ...}`.

Each rule may also carry `scope` (`every_book`, the default, or `group:<id>`
from `book_groups.json`), `enforce` (`prompt`, the default; `mechanical` with a
`fixer`, applied in code at chunk commit and logged to the book's
`house_fixes.jsonl`; or `draft`, read only by the drafting steps), `triggers`
(English forms, or `re:<regex>`; a triggered rule reaches only the chunks that
contain one, in the NOTES FOR THIS PASSAGE block after the glossary, while a global rule sits
in the HOUSE RULES block of the cached prefix) and `settles` (the
`style:<question>`, `decisions:<category>` or `address:global_rules` it answers,
which are then pre-filled at the gate instead of asked). The translation
template places the two blocks with `{{house_rules}}` and `{{house_notes}}`; a
template without those slots gets them inserted before GLOSSARY TERMS and before
the source text.

See [`JUDGES_FRAMEWORK.md`](JUDGES_FRAMEWORK.md) and
[`LLM_JUDGE_EVALUATOR.md`](LLM_JUDGE_EVALUATOR.md).

### Annotations

| File | Used by |
|---|---|
| `annotation_word_choice.txt` | Word-choice doubts |
| `annotation_inconsistency.txt` | Suspected inconsistencies (book-wide verdict) |
| `annotation_footnote.txt` | Drafting an endnote gloss |
| `annotation_flag.txt` | Free-form "Other" notes |

See [`ANNOTATION_REVIEW.md`](ANNOTATION_REVIEW.md).

### Other

| Path | What it is |
|---|---|
| `translator_note_default.txt` | Pre-fills the Export stage's translator note (falls back to `.example.txt` until you create your copy) |
| `prompts/history/` | Archived prompt versions |
| `prompts/previous/` | Scratch space for the version you just replaced |

---

## Translation prompt variables

`build_translation_prompt` (`src/api_translator.py`) passes exactly these:

| Variable | What it holds |
|---|---|
| `{{book_title}}` | Project name |
| `{{source_language}}` | e.g. `English` |
| `{{target_language}}` | e.g. `Spanish` |
| `{{source_text}}` | The chunk to translate |
| `{{glossary}}` | Glossary terms relevant to this chunk, or `No glossary provided.` |
| `{{style_guide}}` | Style guide content, or `No style guide provided.` |
| `{{previous_chapter_context}}` | Tail of the previous chapter, for continuity |
| `{{context}}` | Extra context slot (currently empty) |
| `{{dialogue_instructions}}` | Rendered from `dialogue.txt` when the chunk has dialogue |
| `{{image_placeholder_instructions}}` | Structure-preservation rules when the chunk has `[IMAGE:...]` tokens |

The glossary is **filtered per chunk** — only terms that actually appear in this chunk's
source text are included, which keeps the prompt small and the cache stable.

### Section order is cache-load-bearing

`prompts/translation.txt` is split into a fixed prefix and a per-chunk suffix so the
prefix stays byte-identical across every chunk of a book and hits the provider's prompt
cache. **Reordering sections will silently cost you money** on the API backend by
invalidating that prefix.

Two per-book switches decide whether volatile blocks live in the cached prefix:

```bash
python scripts/harness.py config-set --project projects/my-book \
    --key always_include_dialogue --value true
python scripts/harness.py config-set --project projects/my-book \
    --key always_include_image_instructions --value true
```

Both default to auto: on when any chunk in the book has dialogue / images. Forcing them
on puts the block in the fixed prefix for every chunk, which trades a slightly longer
prompt for a stable cache. These are also `setup` flags
(`--always-dialogue` / `--always-images`) and are settable mid-book — you never need to
re-run `setup` to change them.

---

## Testing a change

There is no separate validation command. The fastest check is to render a real prompt and
read it:

```bash
# Renders one prompt file per chunk under .harness/translate/ — no spend
python scripts/harness.py translate-prepare --project projects/my-book --chapters 1
```

Then open `projects/my-book/.harness/translate/chapter_01_chunk_000.prompt.txt`. That is
byte-for-byte what a worker receives.

On the API path, `--dry-run` renders and estimates without spending:

```bash
python scripts/translate_api.py chunks/chapter_01_chunk_000.json --dry-run
```

A missing variable surfaces as a `KeyError` naming it. A prompt that renders but produces
bad output is a prompt problem, not a template problem — iterate on one chunk before
committing to a wave.

---

## Style guide feature detection

The style-guide wizard does not ask a fixed list of questions. Before any prompt is
shown, `src/text_feature_detector.py` runs a deterministic heuristic scan over the
**entire** source and writes a feature manifest to `projects/<id>/text_features.json`.
The manifest decides which conditional questions you see, and a compact summary of it is
embedded in the LLM-generated-questions prompt so the model does not re-ask what the
wizard already covers.

Source text is resolved by `src/utils/source_text.load_clean_source_text` in priority
order: `chunks/*_chunk_*.json` (the immutable `source_text` field) → `chapters/<id>.txt`
→ `source.txt`. Chunks come first so the scan stays in the source language even after
`chapters/` has been overwritten with translated content.

### Manifest shape

```json
{
  "generated_at": "2026-05-07T...",
  "source_mtime": 1746619200.0,
  "total_paragraphs": 251,
  "total_words": 18626,
  "features": {
    "dialogue":             { "name": "dialogue",             "present": true,  "count": 58, "confidence": 0.50, "evidence": ["..."] },
    "scripture_references": { "name": "scripture_references", "present": true,  "count": 45, "confidence": 1.00, "evidence": ["John 3:16 ..."] },
    "footnotes":            { "name": "footnotes",            "present": false, "count": 0,  "confidence": 0.0,  "evidence": [] }
  }
}
```

The cache invalidates automatically when the source mtime is newer than `source_mtime`.

### Detector library

| Feature | What it looks for |
|---|---|
| `dialogue` | Reuses `src/chunker.py` `_is_dialogue()` plus paragraphs opening with a raya (`—`). Present at `count >= 5` and >1% of paragraphs |
| `verse` | Runs of ≥4 consecutive short (<60-char), non-terminal lines separated by blank lines |
| `footnotes` | `[N]` brackets, `^N. ` runs in the back third of the text, repeated `*` markers |
| `epigraphs` | Short (<300-char) paragraph right after a chapter heading with an em-dash attribution |
| `letters` | Salutation (`Dear`, `Mi querido`, `Estimado`) plus valediction (`Sincerely`, `Atentamente`) within 60 paragraphs |
| `scripture_references` | `Book chapter:verse` against a Bible-book wordlist (English + Spanish, including 1/2/3 prefixes) |
| `archaic_language` | `thou/thee/thy/hast/…` or `vos/vuestra merced/heos/…` above 5 per 10K words |
| `foreign_passages` | ≥3 distinct `_italic_` / `*italic*` runs of ≥2 words |
| `lists` | ≥1 run of ≥3 consecutive lines starting with `-`, `*`, `•`, `1.`, `a)` |
| `block_quotes` | Indented (≥4 spaces) long lines, or `…:` followed by a long quoted paragraph |
| `dramatic_format` | ALL-CAPS speaker names with `:`, and/or `[Enter …]` stage directions |
| `measurements_imperial` | `\d+ (miles|feet|inches|lbs|°F|…)` |
| `currency_period` | `$`, `£`, `shilling`, `peso`, `real`, `maravedí` |
| `translator_notes` | `[N. del T.`, `[Translator's note`, `[Nota del traductor` |
| `epicene_animal_speakers` | Animal characters whose English source establishes a sex but whose Spanish noun is epicene (one fixed grammatical gender). Confidence rises when the English sex cue *conflicts* with the Spanish noun's gender — the case where a naive translation silently flips a character's apparent sex |

### Adding a conditional question

`prompts/style_guide_questions.json` holds two arrays: the fixed questions (always asked)
and the conditional ones, each gated on a predicate over the manifest. To add one, write
a detector in `src/text_feature_detector.py` returning a `FeatureResult`, register it in
`detect_all_features`, then add the question with a predicate naming your feature. Each
conditional question shows a one-line `Detected: …` excerpt so the user can see why it is
being asked.

---

## Related

| Document | Contents |
|---|---|
| [`TRANSLATE_HARNESS.md`](TRANSLATE_HARNESS.md) | How prompts are rendered and committed per stage |
| [`LLM_PROVIDERS.md`](LLM_PROVIDERS.md) | Providers, models, and prompt caching |
| [`JUDGES_FRAMEWORK.md`](JUDGES_FRAMEWORK.md) | Judge prompts and how to add a judge |
| [`GLOSSARY_CANDIDATES.md`](GLOSSARY_CANDIDATES.md) | The bootstrap prompt in context |
