# gstack

Use the `/browse` skill from gstack for **interactive/QA browsing of the app under development** (clicking through pages, verifying UI, dogfooding a flow). Never use `mcp__claude-in-chrome__*` tools. To read a single fact off a static public page (e.g. a book's title/author from its source URL), use a one-shot `WebFetch` — do **not** launch a browser skill for that.

Available gstack skills: /office-hours, /plan-ceo-review, /plan-eng-review, /plan-design-review, /design-consultation, /design-shotgun, /design-html, /review, /ship, /land-and-deploy, /canary, /benchmark, /browse, /connect-chrome, /qa, /qa-only, /design-review, /setup-browser-cookies, /setup-deploy, /retro, /investigate, /document-release, /codex, /cso, /autoplan, /careful, /freeze, /guard, /unfreeze, /gstack-upgrade, /learn, /judge-review, /image-pass, /free-release.

## Skill routing

When the user's request matches an available skill, ALWAYS invoke it using the Skill
tool as your FIRST action. Do NOT answer directly, do NOT use other tools first.
The skill has specialized workflows that produce better results than ad-hoc answers.

Key routing rules:
- Product ideas, "is this worth building", brainstorming → invoke office-hours
- Bugs, errors, "why is this broken", 500 errors → invoke investigate
- Ship, deploy, push, create PR → invoke ship
- QA, test the site, find bugs → invoke qa
- Code review, check my diff → invoke review
- Update docs after shipping → invoke document-release
- Weekly retro → invoke retro
- Design system, brand → invoke design-consultation
- Visual audit, design polish → invoke design-review
- Architecture review → invoke plan-eng-review
- Save progress, checkpoint, resume → invoke checkpoint
- Code quality, health check → invoke health
- Translate a book conversationally, draft style guide/glossary in-chat → invoke translate-harness
- Run LLM judges, check dialogue compliance, evaluate translation quality → invoke judge-review
- Triage the coded checkers, filter dictionary/grammar false positives → invoke triage-review
- Review a book's judge findings for systemic problems, glossary/address-map conflicts, run the post-translation judge sweep → invoke book-review
- Review reader annotations, resolve word-choice notes, draft footnote glosses → invoke annotation-review
- Add editorial footnotes to a book, scan chapters for footnote candidates → invoke footnote-pass
- Redo/translate/clean book images, cover art → invoke image-pass
- Write a friction log, log what wasted time/tokens in this run → invoke friction-log
- Put the NBLA into a finished translation, fix the Bible quotes, standardize Scripture references → invoke quotation-pass
- Draft what a finished book says about itself: epub metadata, title page, copyright page, book description, site page texts, parent notes, «Sobre esta edición», «Sobre este libro», recommended forms; get a book ready for the site → invoke book-metadata (it runs before kdp-publish)
- Release a book on the free channels: make its PDF, publish it on GitHub and the site, put it on archive.org, publish a new edition → invoke free-release (after book-metadata, before kdp-publish)
- Publish to KDP, KDP listing, Amazon categories/keywords, Amazon description → invoke kdp-publish (after book-metadata, which writes the book itself)
