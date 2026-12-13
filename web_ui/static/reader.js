/**
 * Reader Mode — tablet-optimized reading view with tap-to-reveal,
 * inline correction, and sentence-level annotations.
 */

(function () {
    'use strict';

    const app = document.getElementById('reader-app');
    if (!app) return;

    const projectId = app.dataset.project;
    const chapter = app.dataset.chapter;
    const BOOKMARK_URL = `/api/bookmark/${projectId}`;

    // i18n strings injected by the template
    const i = window.__i18n || {};

    // Opt-in redesigned sheet. When on, the classic sheet is hidden but still
    // driven here; the v2 skin (reader_sheet_v2.js) mirrors this state and routes
    // its actions back through ReaderCore (exposed at the end of this module).
    const V2 = (window.READER_UI_VERSION === 'v2');

    // On desktop (mouse/trackpad), auto-expand the sheet on tap — no keyboard popup concern
    const isDesktop = window.matchMedia('(hover: hover) and (pointer: fine)').matches;

    // --- Offline retry queue ---
    const QUEUE_KEY = 'reader_save_queue';

    function getQueue() {
        try { return JSON.parse(localStorage.getItem(QUEUE_KEY)) || []; }
        catch { return []; }
    }

    function enqueue(url, method, payload) {
        const q = getQueue();
        q.push({ url, method, payload, ts: Date.now() });
        localStorage.setItem(QUEUE_KEY, JSON.stringify(q));
    }

    function flushQueue() {
        const q = getQueue();
        if (!q.length) return;
        localStorage.removeItem(QUEUE_KEY);
        let remaining = [];
        q.forEach(item => {
            fetch(item.url, {
                method: item.method,
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(item.payload),
            }).catch(() => { remaining.push(item); })
              .finally(() => {
                  if (remaining.length) {
                      const prev = getQueue();
                      localStorage.setItem(QUEUE_KEY, JSON.stringify(prev.concat(remaining)));
                  }
              });
        });
    }

    flushQueue();

    const content = document.getElementById('reader-content');
    const bottomSheet = document.getElementById('bottom-sheet');
    const sheetOverlay = document.getElementById('sheet-overlay');
    const sheetEn = document.getElementById('sheet-en');
    const sheetTextarea = document.getElementById('sheet-textarea');
    const btnSave = document.getElementById('btn-save');
    const sheetClose = document.getElementById('sheet-close');
    const sheetEditChunk = document.getElementById('sheet-edit-chunk');
    const sheetHandle = document.getElementById('sheet-handle');
    const btnAnnNav = document.getElementById('btn-ann-nav');
    const annNavCount = document.getElementById('ann-nav-count');
    const btnFlagNav = document.getElementById('btn-flag-nav');
    const flagNavCount = document.getElementById('flag-nav-count');
    const btnFnNav = document.getElementById('btn-fn-nav');
    const fnNavCount = document.getElementById('fn-nav-count');
    const btnTourPick = document.getElementById('btn-tour-pick');
    const tourPickPopup = document.getElementById('tour-pick-popup');

    // Annotation elements
    const annTypeButtons = document.querySelectorAll('.ann-type-btn');
    const annRemoveBtn = document.getElementById('ann-remove');
    const annNoteRow = document.getElementById('ann-note-row');
    const annNoteInput = document.getElementById('ann-note');
    const btnAnnSave = document.getElementById('btn-ann-save');
    const annTypeLabel = document.getElementById('ann-type-label');
    const annExisting = document.getElementById('ann-existing');

    // Review-mode elements (bottom-sheet tab strip + findings list)
    const sheetTabs = document.getElementById('sheet-tabs');
    const sheetTabAnnotate = document.getElementById('sheet-tab-annotate');
    const sheetTabErrors = document.getElementById('sheet-tab-errors');
    const sheetErrors = document.getElementById('sheet-errors');
    const sheetAnnotation = document.getElementById('sheet-annotation');
    const sheetEditArea = document.getElementById('sheet-edit-area');

    let alignmentData = null;
    let annotationsMap = {};   // es_idx -> [annotation records] (oldest→newest)
    // The book's one bookmark as the server holds it ({chapter_id, es_idx,
    // anchor}, or null), and the row of *this* chapter it lands on -- null when
    // there is none or it sits in another chapter.
    let bookmark = null;
    let bookmarkIdx = null;
    let activeIdx = null;
    // Page scroll position from just before a field in the sheet first took
    // focus. The soft keyboard can scroll the page under the sheet, and the
    // page does not scroll back when the keyboard closes; closeSheet() restores
    // this. Null until a field takes focus, and always null on desktop, so any
    // other close never scrolls.
    let keyboardScrollY = null;
    let activeRepSubId = null; // sub_id of the annotation the classic single-slot UI targets
    let selectedAnnType = null;

    // Sentence highlight color is chosen by type ranking when a sentence carries
    // several annotations: word_choice > inconsistency > footnote > flag(Other).
    const ANN_RANK = ['word_choice', 'inconsistency', 'footnote', 'flag'];
    function annHighlightType(list) {
        if (!list || !list.length) return null;
        for (const t of ANN_RANK) {
            if (list.some(a => a.type === t)) return t;
        }
        return list[list.length - 1].type;  // unknown type: fall back to newest
    }
    function repaintHighlight(idx) {
        const el = content.querySelector(`[data-es-idx="${idx}"]`);
        if (!el) return;
        el.className = el.className.replace(/\bann-\w+/g, '');
        const hlType = annHighlightType(annotationsMap[idx]);
        if (hlType) el.classList.add('ann-' + hlType);
    }

    // --- Review mode (overlay of evaluator findings) ---
    // The flag types ticked on the book page (or the home page) are the whole
    // setting: global, in a cookie the server renders into the page. Any type
    // ticked turns the overlay on with those types; none ticked is a clean
    // reading, and the reader behaves exactly as it does without findings.
    const REVIEW_TYPES = window.REVIEW_TYPES ||
        ['blacklist', 'grammar', 'dictionary', 'completeness', 'dialogue', 'address', 'editorial'];

    function loadReviewConfig() {
        // The per-book on/off switch this replaced kept `reader_review:<book>`
        // keys in localStorage. Nothing reads them now; clear any left behind.
        try {
            for (let k = localStorage.length - 1; k >= 0; k--) {
                const key = localStorage.key(k);
                if (key && key.indexOf('reader_review:') === 0) localStorage.removeItem(key);
            }
        } catch (e) { /* storage unavailable: nothing to clean */ }
        // `?review=<category>` (the dashboard Review tab's finding chips) forces
        // review mode on with just that category, for this page load only.
        // Nothing is written back and the category picker still shows the saved
        // selection, so the reader's own settings survive the visit.
        const forced = window.REVIEW_FORCED_TYPES;
        if (Array.isArray(forced) && forced.length) return { on: true, types: forced };
        const types = Array.isArray(window.REVIEW_TYPES_SELECTED)
            ? window.REVIEW_TYPES_SELECTED
            : REVIEW_TYPES;
        return { on: types.length > 0, types: types };
    }

    const reviewConfig = loadReviewConfig();
    let reviewMap = {};   // es_idx (string) -> [finding, ...] filtered to enabled types
    let unanchoredList = [];  // findings the server could not place on any sentence
    let saveWarnMap = {};   // es_idx -> { id, hits }: save-check warnings still open
    // The finding the next Save is fixing: { finding, mode: 'apply'|'edit',
    // after }. Set by a finding's Apply/Edit button and read once by the Save
    // handler, which marks the finding real only when the Save lands.
    let pendingFix = null;

    // Load alignment data and annotations in parallel.
    // Exposed as a function so the removal flow can re-bootstrap after a
    // synchronous recombine + realign on the server.
    function loadAndRender(scrollPrefix) {
        const fetches = [
            fetch(`/api/alignment/${projectId}/${chapter}`).then(r => {
                if (!r.ok) throw new Error(i.error_alignment || 'Alignment not found');
                return r.json();
            }),
            fetch(`/api/annotations/${projectId}/${chapter}`).then(r => r.json()),
            // Never fails the load: a chapter without its warnings still reads.
            fetch(`/api/save-checks/${projectId}/${chapter}`)
                .then(r => (r.ok ? r.json() : { warnings: [] }))
                .catch(() => ({ warnings: [] })),
            // Nor does this: a chapter reads the same without its bookmark.
            fetch(BOOKMARK_URL)
                .then(r => (r.ok ? r.json() : { bookmark: null }))
                .catch(() => ({ bookmark: null })),
        ];
        // Only pay for the review fetch when review mode is enabled.
        if (reviewConfig.on) {
            fetches.push(
                fetch(`/api/project/${projectId}/review/${chapter}`)
                    .then(r => {
                        if (!r.ok) return { _reviewFailed: true, by_es_idx: {} };
                        return r.json();
                    })
                    .catch(() => ({ _reviewFailed: true, by_es_idx: {} }))
            );
        }
        return Promise.all(fetches)
            .then(results => {
                const data = results[0];
                const annData = results[1];
                alignmentData = data;

                // Build annotations map: es_idx -> [records], oldest→newest.
                annotationsMap = {};
                for (const ann of (annData.annotations || [])) {
                    (annotationsMap[ann.es_idx] || (annotationsMap[ann.es_idx] = [])).push(ann);
                }
                for (const k of Object.keys(annotationsMap)) {
                    annotationsMap[k].sort((a, b) =>
                        String(a.timestamp || '').localeCompare(String(b.timestamp || '')) ||
                        String(a.sub_id || '').localeCompare(String(b.sub_id || '')));
                }

                saveWarnMap = {};
                for (const w of (results[2].warnings || [])) saveWarnMap[w.es_idx] = w;

                bookmark = results[3].bookmark || null;

                const reviewData = reviewConfig.on ? results[4] : null;
                if (reviewData && reviewData._reviewFailed) {
                    showToast(i.review_load_failed || 'Could not load review findings.');
                    buildReviewMap(null);
                } else {
                    // No staleness toast: a finding is shown only when it still
                    // quotes live prose, and one that no longer does is reported
                    // per item in the end-of-chapter bin ("The prose this quotes
                    // has since changed") rather than as a banner on load.
                    buildReviewMap(reviewData);
                }

                renderSentences(data.alignments);
                // After the render: the fallback on the sentence number only
                // counts rows that are on the page.
                resolveBookmark();
                // Must sit inside this sequence: renderSentences() clears
                // #reader-content and addReviewButton() appends the end band on
                // every re-bootstrap, so a bin rendered anywhere else is wiped
                // by the next realign or remove-text reload.
                renderOverflowBin();
                addReviewButton();
                updateStats();
                if (scrollPrefix) {
                    scrollToPrefix(scrollPrefix);
                } else {
                    scrollToAnchorParam();
                }
            })
            .catch(err => {
                content.innerHTML = `<p class="empty-state">${i.error_prefix || 'Error: '}${err.message}</p>`;
            });
    }

    function scrollToPrefix(prefix) {
        if (!prefix || !alignmentData) return;
        const trimmed = prefix.trim().slice(0, 30);
        if (!trimmed) return;
        for (const a of alignmentData.alignments) {
            if (a && typeof a.es === 'string' && a.es.startsWith(trimmed)) {
                const el = content.querySelector(`[data-es-idx="${a.es_idx}"]`);
                if (!el) return;
                setTimeout(() => {
                    const top = el.getBoundingClientRect().top + window.scrollY - 60;
                    window.scrollTo({ top, behavior: 'instant' });
                }, 0);
                return;
            }
        }
    }

    // Which row a deep link, or the bookmark, names. `es_idx` is a position and
    // a realign renumbers it, so the text decides: the row with that number if
    // it still opens with `prefix`, else the first row that does. With `near`,
    // the number keeps its say: of several rows that open alike ("—No.") the
    // one closest to it wins, and a text found nowhere falls back on the number
    // -- that row, or the closest one before it -- which lands a few sentences
    // off at worst instead of at the top of the chapter.
    function findByAnchor(prefix, esi, near) {
        if (!alignmentData) return null;
        const rows = alignmentData.alignments;
        const want = (esi === null || esi === undefined || esi === '') ? null : String(esi);
        const target = (near && want !== null) ? Number(want) : NaN;
        if (prefix) {
            if (want !== null) {
                for (const a of rows) {
                    if (a && String(a.es_idx) === want &&
                        typeof a.es === 'string' && a.es.startsWith(prefix)) {
                        return a;
                    }
                }
            }
            let best = null;
            let bestGap = Infinity;
            for (const a of rows) {
                if (!a || typeof a.es !== 'string' || !a.es.startsWith(prefix)) continue;
                if (!Number.isFinite(target)) return a;
                const n = Number(a.es_idx);
                const gap = Number.isFinite(n) ? Math.abs(n - target) : Infinity;
                if (best === null || gap < bestGap) {
                    best = a;
                    bestGap = gap;
                }
            }
            if (best) return best;
        }
        if (!near || want === null) return null;
        if (!Number.isFinite(target)) return null;
        // Only rows on the page: an image-only row renders no sentence to land on.
        let below = null;
        let first = null;
        content.querySelectorAll('[data-es-idx]').forEach(el => {
            const n = Number(el.dataset.esIdx);
            if (!Number.isFinite(n)) return;
            if (first === null || n < first) first = n;
            if (n <= target && (below === null || n > below)) below = n;
        });
        const idx = below !== null ? below : first;
        if (idx === null) return null;
        return rows.find(a => a && Number(a.es_idx) === idx) || null;
    }

    function resolveBookmark() {
        bookmarkIdx = null;
        if (!bookmark || bookmark.chapter_id !== chapter) return;
        const match = findByAnchor(String(bookmark.anchor || '').trim(), bookmark.es_idx, true);
        if (match) bookmarkIdx = match.es_idx;
    }

    // Put the book's bookmark on a sentence of this chapter, or clear it. A
    // book has one, so setting it here takes it off wherever it was. Optimistic,
    // like every other write in this file: offline it goes to the queue, and
    // only a refusal puts the old mark back.
    function setBookmark(alignment, on) {
        const prev = bookmark;
        const prevIdx = bookmarkIdx;
        if (on) {
            bookmark = {
                chapter_id: chapter,
                es_idx: alignment.es_idx,
                // By code point: a UTF-16 slice can end on half a surrogate
                // pair, which the server cannot encode.
                anchor: Array.from(String(alignment.es || '')).slice(0, 60).join(''),
            };
            bookmarkIdx = alignment.es_idx;
        } else {
            bookmark = null;
            bookmarkIdx = null;
        }
        const method = on ? 'POST' : 'DELETE';
        const payload = on ? bookmark : {};
        fetch(BOOKMARK_URL, {
            method,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        })
            .then(r => {
                if (r.ok) return;
                bookmark = prev;
                bookmarkIdx = prevIdx;
                if (V2 && window.ReaderSheetV2 && activeIdx !== null) {
                    window.ReaderSheetV2.setBookmarked(activeIdx === bookmarkIdx);
                }
                showToast((i.v2 || {}).fav_failed || 'Could not save');
            })
            .catch(() => {
                try {
                    // A book has one bookmark, so only the last word counts:
                    // an earlier queued set or clear would replay beside this
                    // one, in no order.
                    const kept = getQueue().filter(item => item.url !== BOOKMARK_URL);
                    localStorage.setItem(QUEUE_KEY, JSON.stringify(kept));
                    enqueue(BOOKMARK_URL, method, payload);
                } catch (e) { /* localStorage full — queue unavailable */ }
            });
    }

    loadAndRender();

    // Leading [CAPTION] marker: structural, not prose. Stripped for display only
    // — a.es itself stays byte-identical because chunk_offset_start/end and the
    // edit path are computed against the real chunk text.
    const CAPTION_MARKER_RE = /^\s*\[CAPTION\][ \t]*/;
    // Leading [QUOTE] marker, same display-only treatment. Only the first
    // sentence of a quoted paragraph carries it; the anchor leaves the rest alone.
    const QUOTE_MARKER_RE = /^\s*\[QUOTE\][ \t]*/;

    // Display form of a sentence: identical to the stored text except on a
    // caption or quote, where the structural marker is hidden. Used everywhere
    // sentence text reaches the DOM, including the post-correction repaint —
    // otherwise saving an edit to a caption would make the marker reappear.
    function displayEsOf(alignment, text) {
        if (!alignment) return text;
        if (alignment.caption) return text.replace(CAPTION_MARKER_RE, '');
        // Verse lines the aligner merged into one row: the joining spaces become
        // newlines (same length, so finding offsets still line up). The offsets
        // only hold for the text they were computed on (the raw `es`, marker
        // included), so they are applied before the marker is stripped, and a
        // Save drops them.
        const breaks = alignment.verse_inner_breaks;
        if (breaks && breaks.length) {
            // Array.from walks code points, matching the server's offsets.
            const chars = Array.from(text);
            for (const off of breaks) {
                if (chars[off] === ' ') chars[off] = '\n';
            }
            text = chars.join('');
        }
        if (alignment.quote) text = text.replace(QUOTE_MARKER_RE, '');
        return text;
    }

    function renderSentences(alignments) {
        content.innerHTML = '';

        // Sentences normally flow inline into `content`, separated by block-level
        // .para-break spacers. A caption paragraph instead gets its own block
        // wrapper so it can be centered as a unit under its image.
        let captionBox = null;
        // A quoted passage ([QUOTE] run) likewise shares one indented block;
        // its paragraph breaks go inside the block.
        let quoteBox = null;

        for (const a of alignments) {
            // Render image records
            if (a.type === 'image') {
                captionBox = null;
                quoteBox = null;
                const div = document.createElement('div');
                div.className = 'reader-image';
                const img = document.createElement('img');
                img.src = a.src;
                img.alt = a.alt || '';
                img.loading = 'lazy';
                div.appendChild(img);
                content.appendChild(div);
                continue;
            }

            if (a.caption) {
                if (!captionBox) {
                    captionBox = document.createElement('div');
                    captionBox.className = 'reader-caption';
                    content.appendChild(captionBox);
                }
            } else {
                captionBox = null;
            }
            // Opening a quote box: the box's own margin is the break, so the
            // passage's first paragraph adds no spacer.
            let quoteOpened = false;
            if (a.quote && !a.caption) {
                if (!quoteBox) {
                    quoteBox = document.createElement('div');
                    quoteBox.className = 'reader-quote';
                    content.appendChild(quoteBox);
                    quoteOpened = true;
                }
            } else {
                quoteBox = null;
            }
            const container = captionBox || quoteBox || content;

            // Insert paragraph break when alignment record is tagged. Captions
            // skip it — the wrapper div already provides the block break.
            if (a.para_start && !a.caption && !quoteOpened) {
                const br = document.createElement('span');
                br.className = 'para-break';
                (quoteBox || content).appendChild(br);
            } else if (a.verse_line_break) {
                const br = document.createElement('span');
                br.className = 'verse-break';
                container.appendChild(br);
            }

            const span = document.createElement('span');
            span.className = 'sentence';
            span.dataset.esIdx = a.es_idx;

            const displayEs = displayEsOf(a, a.es);

            // Review mode: paint evaluator findings onto the sentence; otherwise
            // render plain text exactly as before.
            const findings = reviewConfig.on ? reviewMap[a.es_idx] : null;
            if (findings && findings.length) {
                paintSentence(span, displayEs, findings);
            } else {
                span.textContent = displayEs + ' ';
            }

            if (a.verse_inner_breaks && a.verse_inner_breaks.length) {
                span.classList.add('verse-merged');
            }
            if (a.confidence === 'low') {
                span.classList.add('low-confidence');
            }
            if (a.corrected) {
                span.classList.add('corrected');
            }
            if (saveWarnMap[a.es_idx]) {
                span.classList.add('save-warn');
            }

            // Apply annotation highlight (ranked when several share a sentence)
            const hlType = annHighlightType(annotationsMap[a.es_idx]);
            if (hlType) {
                span.classList.add('ann-' + hlType);
            }

            span.addEventListener('click', (e) => onSentenceTap(a, e));

            container.appendChild(span);
        }
    }

    // Resolve the word directly under a tap so a new annotation can pre-fill it as
    // a footnote anchor / mnemonic. We read caret position from the tap rather than
    // restructuring the DOM into per-word spans (review highlights may split the
    // sentence across multiple text nodes / spans).
    // Returns null when the tap misses a word (whitespace) or no event is present
    // (programmatic calls) — callers treat null as "no word captured".
    function wordAtPoint(evt) {
        if (!evt || evt.clientX == null || evt.clientY == null) return null;
        let node = null, offset = 0;
        if (document.caretRangeFromPoint) {            // Chrome/WebKit
            const r = document.caretRangeFromPoint(evt.clientX, evt.clientY);
            if (r) { node = r.startContainer; offset = r.startOffset; }
        } else if (document.caretPositionFromPoint) {  // Firefox
            const p = document.caretPositionFromPoint(evt.clientX, evt.clientY);
            if (p) { node = p.offsetNode; offset = p.offset; }
        }
        if (!node || node.nodeType !== Node.TEXT_NODE) return null;
        const text = node.textContent || '';
        const isWord = (ch) => ch != null && (/[\p{L}\p{N}]/u.test(ch) || ch === "'" || ch === '’' || ch === '-');
        let s = offset, e = offset;
        while (s > 0 && isWord(text[s - 1])) s--;
        while (e < text.length && isWord(text[e])) e++;
        return text.slice(s, e).replace(/^['’-]+|['’-]+$/g, '').trim() || null;
    }

    function onSentenceTap(alignment, evt) {
        // Deactivate previous
        const prev = content.querySelector('.sentence.active');
        if (prev) prev.classList.remove('active');

        // Activate this sentence
        const el = content.querySelector(`[data-es-idx="${alignment.es_idx}"]`);
        if (el) el.classList.add('active');

        activeIdx = alignment.es_idx;
        // A new sentence starts with no keyboard scroll to undo, unless a field
        // is still focused (the keyboard is up, so that saved position still holds).
        const focused = document.activeElement;
        if (!(focused && (focused.tagName === 'TEXTAREA' || focused.tagName === 'INPUT') &&
              focused.closest('#bottom-sheet, #reader-sheet-v2'))) {
            keyboardScrollY = null;
        }
        // A fix left open on the previous sentence must not ride this one's Save.
        clearFix();

        // Capture the tapped word (if any) to pre-fill a new annotation below.
        const tappedWord = wordAtPoint(evt);

        // Populate bottom sheet
        sheetEn.textContent = alignment.en;
        sheetTextarea.value = alignment.es;

        // Reset annotation UI
        resetAnnotationUI();

        // Classic single-slot UI shows one representative (newest) annotation;
        // the v2 skin (below) shows the full list.
        const annList = annotationsMap[alignment.es_idx] || [];
        const rep = annList.length ? annList[annList.length - 1] : null;
        activeRepSubId = rep ? (rep.sub_id || null) : null;
        if (rep) {
            // Highlight the matching type button
            const matchBtn = document.querySelector(`.ann-type-btn[data-type="${rep.type}"]`);
            if (matchBtn) matchBtn.classList.add('selected');
            selectedAnnType = rep.type;
            annTypeLabel.textContent = ANN_TYPE_NAMES[rep.type] || rep.type;
            annTypeLabel.style.display = 'block';

            // Show existing note
            if (rep.content) {
                annExisting.textContent = rep.content;
                annExisting.style.display = 'block';
            }

            // Show remove button
            annRemoveBtn.classList.add('has-annotation');

            // Pre-fill note input
            annNoteInput.value = rep.content || '';
        }

        // Review mode: populate the Errors tab and default to it when this
        // sentence carries findings (otherwise land on Annotate/Edit). An open
        // save-check warning wins: its sentence opens where it can be edited.
        const saveWarned = !!saveWarnMap[alignment.es_idx];
        let defaultErrors = false;
        if (reviewConfig.on) {
            const findings = reviewMap[alignment.es_idx] || [];
            renderErrorsList(alignment.es_idx, findings);
            updateErrorsTabCount(findings.length);
            sheetTabs.style.display = 'flex';
            defaultErrors = findings.length > 0 && !saveWarned;
            setSheetTab(defaultErrors ? 'errors' : 'annotate');
        } else {
            sheetTabs.style.display = 'none';
            setSheetTab('annotate');
        }

        // Show sheet — auto-expand on desktop, collapsed on mobile (avoids keyboard
        // popup). When landing on the Errors tab there is no input to focus, so
        // expand it (both platforms) without stealing focus to the textarea.
        bottomSheet.classList.add('visible');
        sheetOverlay.classList.add('visible');
        if (isDesktop) {
            bottomSheet.classList.add('expanded');
            if (!defaultErrors) sheetTextarea.focus();
        } else if (defaultErrors) {
            bottomSheet.classList.add('expanded');
        } else {
            bottomSheet.classList.remove('expanded');
        }

        // Hand the same state to the v2 skin (which owns the visible sheet).
        if (V2 && window.ReaderSheetV2) {
            window.ReaderSheetV2.onOpen({
                esIdx: alignment.es_idx,
                en: alignment.en,
                es: alignment.es,
                anns: annotationsMap[alignment.es_idx] || [],
                findings: reviewConfig.on ? (reviewMap[alignment.es_idx] || []) : [],
                reviewOn: reviewConfig.on,
                defaultErrors: defaultErrors,
                saveWarned: saveWarned,
                tappedWord: tappedWord,
                bookmarked: alignment.es_idx === bookmarkIdx,
            });
        }

        renderSaveWarn(alignment.es_idx);
    }

    // --- Save-check warnings ---
    // A Save that left an obvious slip comes back with `check`; the sentence is
    // marked and its sheet carries one row saying what was flagged. The row is
    // built here and placed in whichever sheet is showing, so both skins get it.
    function saveCheckText(hit) {
        const tpl = (i.save_check_rules || {})[hit.rule] || i.save_check_generic || 'Check “{text}”';
        return tpl.replace('{text}', hit.text);
    }

    function setSaveWarn(esIdx, check) {
        if (check && check.hits && check.hits.length) saveWarnMap[esIdx] = check;
        else delete saveWarnMap[esIdx];
        const el = content.querySelector(`[data-es-idx="${esIdx}"]`);
        if (el) el.classList.toggle('save-warn', !!saveWarnMap[esIdx]);
        updateStats();
    }

    function toastSaveCheck(check) {
        if (!check || !check.hits || !check.hits.length) return;
        const what = check.hits.slice(0, 2).map(saveCheckText).join('; ');
        showToast((i.save_check_toast || 'Saved. Check: {what}').replace('{what}', what), 5000);
    }

    // The language model's verdict on a Save comes a second or two behind it.
    // `after` is the reload a replace has under way, which must finish first or
    // it would put back the warnings it fetched before the verdict was logged.
    function watchSaveCheckJob(jobId, check, after, tries, known) {
        if (!jobId) return;
        if (!known) {
            // What the translator has already been told about, this Save's own
            // rule warning included: the toast is for what the model adds.
            known = new Set(Object.values(saveWarnMap).map(w => w.id));
            if (check) known.add(check.id);
        }
        fetch(`/api/save-check/job/${jobId}`)
            .then(r => (r.ok ? r.json() : null))
            .then(body => {
                if (!body) return;
                if (!body.done) {
                    if ((tries || 0) < 2) watchSaveCheckJob(jobId, check, after, (tries || 0) + 1, known);
                    return;
                }
                const refresh = () => refreshSaveWarns(known);
                if (body.flagged) Promise.resolve(after).then(refresh, refresh);
            })
            .catch(() => {});
    }

    function refreshSaveWarns(known) {
        fetch(`/api/save-checks/${projectId}/${chapter}`)
            .then(r => (r.ok ? r.json() : null))
            .then(body => {
                if (!body) return;
                saveWarnMap = {};
                for (const w of (body.warnings || [])) saveWarnMap[w.es_idx] = w;
                content.querySelectorAll('[data-es-idx]').forEach(el => {
                    el.classList.toggle('save-warn', !!saveWarnMap[el.dataset.esIdx]);
                });
                updateStats();
                const fresh = Object.values(saveWarnMap).find(w => !known.has(w.id));
                if (fresh) {
                    const hits = fresh.hits.filter(h => h.rule === 'model');
                    toastSaveCheck({ hits: hits.length ? hits : fresh.hits });
                }
                if (activeIdx !== null && activeIdx !== undefined) renderSaveWarn(activeIdx);
            })
            .catch(() => {});
    }

    // Asked for when the row is first shown, and kept by the server after that.
    function loadSaveWarnReason(warn, hit, el) {
        const show = () => {
            el.textContent = hit.reason || '';
            el.hidden = !hit.reason;
        };
        if (typeof hit.reason === 'string') { show(); return; }
        el.textContent = i.save_check_reason_loading || 'Asking what the slip is…';
        el.hidden = false;
        fetch(`/api/save-check/reason/${projectId}/${warn.id}`)
            .then(r => (r.ok ? r.json() : { reason: '' }))
            .then(body => { hit.reason = body.reason || ''; show(); })
            .catch(() => { el.hidden = true; });
    }

    function renderSaveWarn(esIdx) {
        const old = document.getElementById('save-warn-row');
        if (old) old.remove();
        const warn = saveWarnMap[esIdx];
        if (!warn) return;

        const row = document.createElement('div');
        row.id = 'save-warn-row';
        row.className = 'save-warn-row';
        for (const hit of warn.hits) {
            const line = document.createElement('div');
            line.className = 'save-warn-line';
            const msg = document.createElement('span');
            msg.className = 'save-warn-msg';
            msg.textContent = saveCheckText(hit);
            line.appendChild(msg);
            if (hit.rule === 'spelling') {
                const ignore = document.createElement('button');
                ignore.type = 'button';
                ignore.className = 'save-warn-btn';
                ignore.textContent = (i.review_ignore_word || 'Ignore “{term}” in this book').replace('{term}', hit.text);
                ignore.title = i.review_ignore_title || '';
                ignore.addEventListener('click', () => closeSaveWarn(esIdx, 'ignore_term', hit.text));
                line.appendChild(ignore);
            }
            row.appendChild(line);
            if (hit.rule === 'model') {
                const reason = document.createElement('div');
                reason.className = 'save-warn-reason';
                row.appendChild(reason);
                loadSaveWarnReason(warn, hit, reason);
            }
        }
        const dismiss = document.createElement('button');
        dismiss.type = 'button';
        dismiss.className = 'save-warn-btn';
        dismiss.textContent = i.save_check_dismiss || 'Dismiss';
        dismiss.addEventListener('click', () => closeSaveWarn(esIdx, 'dismiss'));
        row.appendChild(dismiss);

        const v2Top = V2 ? document.querySelector('#reader-sheet-v2 .rv2-top') : null;
        if (v2Top) v2Top.appendChild(row);
        else sheetEditArea.parentNode.insertBefore(row, sheetEditArea);
    }

    function closeSaveWarn(esIdx, action, term) {
        const warn = saveWarnMap[esIdx];
        if (!warn) return;
        fetch('/api/save-check/dismiss', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ project_id: projectId, id: warn.id, action: action, term: term }),
        })
            .then(r => { if (!r.ok) throw new Error('http ' + r.status); return r.json(); })
            .then(() => {
                if (action === 'ignore_term') {
                    // The word is now fine everywhere in the book, so every
                    // open warning in this chapter drops it.
                    const folded = term.toLowerCase();
                    for (const idx of Object.keys(saveWarnMap)) {
                        const w = saveWarnMap[idx];
                        const hits = w.hits.filter(h => !(h.rule === 'spelling' && h.text.toLowerCase() === folded));
                        setSaveWarn(idx, { id: w.id, hits: hits });
                    }
                    showToast(i.review_ignore_done || 'Ignored in this book.');
                } else {
                    setSaveWarn(esIdx, null);
                }
                // The row belongs to the open sheet, which may have moved on.
                if (activeIdx === esIdx) renderSaveWarn(esIdx);
            })
            .catch(() => showToast(i.save_check_failed || 'Could not update the warning.'));
    }

    function resetAnnotationUI() {
        selectedAnnType = null;
        annTypeButtons.forEach(btn => btn.classList.remove('selected'));
        annTypeLabel.style.display = 'none';
        annTypeLabel.textContent = '';
        annNoteRow.style.display = 'none';
        annNoteInput.value = '';
        annExisting.style.display = 'none';
        annExisting.textContent = '';
        annRemoveBtn.classList.remove('has-annotation');
    }

    function closeSheet() {
        bottomSheet.classList.remove('visible', 'expanded');
        sheetOverlay.classList.remove('visible');
        if (V2 && window.ReaderSheetV2) window.ReaderSheetV2.onClose();

        const prev = content.querySelector('.sentence.active');
        if (prev) prev.classList.remove('active');

        activeIdx = null;
        clearFix();
        resetAnnotationUI();
        resetReviewSheet();
        const warnRow = document.getElementById('save-warn-row');
        if (warnRow) warnRow.remove();

        // The page stays where it is on close. Scrolling the tapped sentence to
        // the top lost the reader's place after a stray tap below it, or a tap
        // deep in a long sentence. The one exception: undo any scroll that the
        // soft keyboard caused. Restore once now and once more after the 250ms
        // close transition, when the keyboard is gone and the viewport is full height.
        if (keyboardScrollY !== null) {
            const y = keyboardScrollY;
            keyboardScrollY = null;
            window.scrollTo({ top: y, behavior: 'instant' });
            setTimeout(() => window.scrollTo({ top: y, behavior: 'instant' }), 280);
        }
    }

    document.addEventListener('focusin', e => {
        // No soft keyboard on desktop, where the classic sheet focuses its field
        // on open: saving here would undo the reader's own scrolling on close.
        if (isDesktop || keyboardScrollY !== null) return;
        const t = e.target;
        if (!t || (t.tagName !== 'TEXTAREA' && t.tagName !== 'INPUT')) return;
        if (!t.closest('#bottom-sheet, #reader-sheet-v2')) return;
        keyboardScrollY = window.scrollY;
    });

    function expandSheet() {
        bottomSheet.classList.add('expanded');
        sheetTextarea.focus();
    }

    // ── Review mode: findings map, highlight painting, and the Errors tab ──────

    function buildReviewMap(reviewData) {
        reviewMap = {};
        unanchoredList = [];
        if (!reviewData) return;
        const enabled = reviewConfig.types;
        const byEs = reviewData.by_es_idx || {};
        for (const esIdx in byEs) {
            const list = (byEs[esIdx] || [])
                .filter(f => enabled.indexOf(f.eval_name) !== -1);
            if (list.length) reviewMap[esIdx] = list;
        }
        // Same category filter, so ?review=<type> and the category cookie mean
        // the same thing in the bin as they do in the prose.
        unanchoredList = (reviewData.unanchored || [])
            .filter(f => enabled.indexOf(f.eval_name) !== -1);
    }

    // Paint a sentence: wrap each locatable finding's offending text in a
    // per-type highlight span; fall back to a whole-sentence tint for findings
    // whose span can't be located (e.g. multi-sentence dialogue excerpts).
    function paintSentence(span, esText, findings) {
        const ranges = [];                 // {start, end, type}
        const sentenceLevelTypes = new Set();

        const wordFindings = findings
            .filter(f => f.match_start !== null && f.match)
            .sort((a, b) => (a.match_start || 0) - (b.match_start || 0));

        let cursor = 0;
        for (const f of wordFindings) {
            let idx = esText.indexOf(f.match, cursor);
            if (idx === -1) idx = esText.indexOf(f.match);
            if (idx === -1) {
                // Located in the chunk but not in the rendered sentence text —
                // tint the whole sentence rather than dropping the signal.
                sentenceLevelTypes.add(f.eval_name);
                continue;
            }
            ranges.push({ start: idx, end: idx + f.match.length, type: f.eval_name });
            cursor = idx + f.match.length;
        }
        for (const f of findings) {
            if (f.match_start === null || !f.match) sentenceLevelTypes.add(f.eval_name);
        }

        // Drop overlapping ranges (first-in-order wins) so slicing stays valid.
        ranges.sort((a, b) => a.start - b.start);
        const clean = [];
        let lastEnd = 0;
        for (const r of ranges) {
            if (r.start < lastEnd) continue;
            clean.push(r);
            lastEnd = r.end;
        }

        if (clean.length) {
            let html = '';
            let pos = 0;
            for (const r of clean) {
                html += escapeHtml(esText.slice(pos, r.start));
                html += '<span class="review-hl review-' + r.type + '">' +
                        escapeHtml(esText.slice(r.start, r.end)) + '</span>';
                pos = r.end;
            }
            html += escapeHtml(esText.slice(pos)) + ' ';
            span.innerHTML = html;
        } else {
            span.textContent = esText + ' ';
        }

        if (sentenceLevelTypes.size) {
            span.classList.add('review-flagged');
            sentenceLevelTypes.forEach(t => span.classList.add('review-' + t));
        }
    }

    // Re-render one sentence's review visuals after its findings change.
    function refreshSentenceReview(esIdx) {
        const el = content.querySelector(`[data-es-idx="${esIdx}"]`);
        if (!el) return;
        const a = alignmentData &&
            alignmentData.alignments.find(x => x.es_idx === Number(esIdx));
        const esText = a ? displayEsOf(a, a.es) : (el.textContent || '').replace(/\s+$/, '');
        el.classList.remove('review-flagged');
        REVIEW_TYPES.forEach(t => el.classList.remove('review-' + t));
        const findings = reviewMap[esIdx];
        if (findings && findings.length) {
            paintSentence(el, esText, findings);
        } else {
            el.textContent = esText + ' ';
        }
    }

    function updateErrorsTabCount(n) {
        if (!sheetTabErrors) return;
        sheetTabErrors.textContent = (i.review_tab_errors || 'Errors') + ' (' + n + ')';
        sheetTabErrors.disabled = n === 0;
    }

    function setSheetTab(tab) {
        const errors = tab === 'errors';
        // Going back to the findings list abandons the fix in progress.
        if (errors && pendingFix) cancelFix();
        if (sheetErrors) sheetErrors.style.display = errors ? 'block' : 'none';
        if (sheetAnnotation) sheetAnnotation.style.display = errors ? 'none' : '';
        if (sheetEditArea) sheetEditArea.style.display = errors ? 'none' : '';
        if (sheetTabAnnotate) sheetTabAnnotate.classList.toggle('active', !errors);
        if (sheetTabErrors) sheetTabErrors.classList.toggle('active', errors);
    }

    function resetReviewSheet() {
        if (sheetTabs) sheetTabs.style.display = 'none';
        if (sheetErrors) {
            sheetErrors.innerHTML = '';
            sheetErrors.style.display = 'none';
        }
        // Restore the annotate/edit panels the errors tab may have hidden.
        if (sheetAnnotation) sheetAnnotation.style.display = '';
        if (sheetEditArea) sheetEditArea.style.display = '';
    }

    function renderErrorsList(esIdx, findings) {
        if (!sheetErrors) return;
        sheetErrors.innerHTML = '';
        if (!findings || !findings.length) {
            const empty = document.createElement('div');
            empty.className = 'review-empty';
            empty.textContent = i.review_no_errors || 'No findings.';
            sheetErrors.appendChild(empty);
            return;
        }
        const typeLabels = i.review_types || {};
        findings.forEach(f => {
            const item = document.createElement('div');
            item.className = 'review-item review-item-' + f.eval_name;

            const head = document.createElement('div');
            head.className = 'review-item-head';
            const typeEl = document.createElement('span');
            typeEl.className = 'review-item-type review-' + f.eval_name;
            typeEl.textContent = typeLabels[f.eval_name] || f.eval_name;
            head.appendChild(typeEl);
            const sevKey = 'review_sev_' + (f.severity || 'info');
            const sevEl = document.createElement('span');
            sevEl.className = 'review-item-sev sev-' + (f.severity || 'info');
            sevEl.textContent = i[sevKey] || f.severity || '';
            head.appendChild(sevEl);
            item.appendChild(head);

            if (f.message) {
                const msg = document.createElement('div');
                msg.className = 'review-item-msg';
                msg.textContent = f.message;
                item.appendChild(msg);
            }
            if (f.excerpt) {
                const ex = document.createElement('div');
                ex.className = 'review-item-excerpt';
                ex.textContent = f.excerpt;
                item.appendChild(ex);
            }
            if (f.suggestion) {
                const sug = document.createElement('div');
                sug.className = 'review-item-suggestion';
                const lbl = document.createElement('span');
                lbl.className = 'review-sug-label';
                lbl.textContent = (i.review_suggestion_label || 'Suggestion:') + ' ';
                sug.appendChild(lbl);
                appendSuggestionText(sug, f.suggestion);
                item.appendChild(sug);
            }

            const fb = document.createElement('div');
            fb.className = 'review-item-fb';
            // Apply or Edit stands where "Resolved" used to: a finding on a
            // sentence is marked real by saving the sentence, so the mark and
            // the fix cannot come apart. The bin keeps a plain Resolved,
            // because a finding with no sentence has nothing to save.
            const fix = document.createElement('button');
            fix.type = 'button';
            fix.className = 'review-fb-btn review-fix-btn';
            fix.textContent = fixFor(f, sentenceEs(esIdx)) != null
                ? (i.review_fix_apply || 'Apply')
                : (i.review_fix_edit || 'Edit');
            fix.addEventListener('click', () => startFix(esIdx, f));
            fb.appendChild(fix);
            ['false_positive', 'bad_message', 'missing_context_gap']
                .forEach(ftype => {
                    const b = document.createElement('button');
                    b.type = 'button';
                    b.className = 'review-fb-btn review-fb-' + ftype;
                    b.textContent = i['review_fb_' + ftype] || ftype;
                    b.addEventListener('click', () => submitFeedback(esIdx, f, ftype, item));
                    fb.appendChild(b);
                });
            item.appendChild(fb);
            appendIgnoreButton(item, f, () => ignoreTerm(esIdx, f, item));

            sheetErrors.appendChild(item);
        });
    }

    // ── Fixing a finding from its own row ─────────────────────────────────────
    //
    // A finding's primary button opens the sentence for editing with the
    // finding still in view. When the judge's suggestion is a clean swap inside
    // this sentence the box arrives holding the result (Apply); otherwise it
    // holds the sentence as it stands (Edit). Either way nothing is written
    // until Save, and Save is what marks the finding real.

    function sentenceEs(esIdx) {
        if (!alignmentData) return null;
        const a = alignmentData.alignments.find(x => x.es_idx === esIdx);
        return a ? a.es : null;
    }

    // The sentence with the finding's suggestion swapped in, or null when it
    // cannot be. The server already ran the dry run's checks against the chunk
    // (`fix` is absent otherwise); this asks the one thing only the page knows,
    // which is whether the excerpt still stands once in the text on screen. An
    // earlier Apply on this sentence can have removed it, or, when the
    // suggestion keeps its excerpt, have already made the swap: the excerpt
    // still stands once then, and swapping again would double what was added.
    // split/join, not .replace(): `$&` in a suggestion must land as those two
    // characters.
    function fixFor(f, es) {
        const fix = f && f.fix;
        if (!fix || !fix.old || typeof es !== 'string') return null;
        if (fix.new.includes(fix.old) && es.includes(fix.new)) return null;
        const parts = es.split(fix.old);
        return parts.length === 2 ? parts[0] + fix.new + parts[1] : null;
    }

    // The finding and what it proposes, for the top of the edit box. Shared by
    // both sheet skins, so it styles itself (`.fix-note`, reader.css).
    function buildFixNote(f, es) {
        const note = document.createElement('div');
        note.className = 'fix-note';

        const head = document.createElement('div');
        head.className = 'fix-note-head';
        const type = document.createElement('span');
        type.className = 'fix-note-type';
        type.textContent = (i.review_types || {})[f.eval_name] || f.eval_name;
        head.appendChild(type);
        if (f.message) head.appendChild(document.createTextNode(' ' + f.message));
        note.appendChild(head);

        const fix = f.fix;
        const body = document.createElement('div');
        body.className = 'fix-note-body';
        if (fixFor(f, es) != null) {
            // The sentence as it reads now, with the swap drawn in place.
            const parts = es.split(fix.old);
            const del = document.createElement('del');
            del.textContent = fix.old;
            const ins = document.createElement('ins');
            appendSuggestionText(ins, fix.new);
            body.appendChild(document.createTextNode(parts[0]));
            body.appendChild(del);
            body.appendChild(ins);
            body.appendChild(document.createTextNode(parts[1]));
        } else {
            if (f.excerpt) {
                const ex = document.createElement('div');
                ex.className = 'fix-note-excerpt';
                ex.textContent = f.excerpt;
                body.appendChild(ex);
            }
            if (f.suggestion) {
                const sug = document.createElement('div');
                sug.className = 'fix-note-suggestion';
                sug.appendChild(document.createTextNode('→ '));
                appendSuggestionText(sug, f.suggestion);
                body.appendChild(sug);
            }
            // Only a judge finding carries a reason; say why it is Edit.
            if (f.fix_reason) {
                const why = i.review_fix_why || {};
                const p = document.createElement('div');
                p.className = 'fix-note-why';
                p.textContent = why[f.fix_reason] || why.other || '';
                if (p.textContent) body.appendChild(p);
            }
        }
        note.appendChild(body);

        const hint = document.createElement('div');
        hint.className = 'fix-note-hint';
        hint.textContent = i.review_fix_hint || 'Saving marks this finding resolved.';
        note.appendChild(hint);
        return note;
    }

    function fixContext(f, es) {
        const after = fixFor(f, es);
        return { finding: f, mode: after != null ? 'apply' : 'edit', after: after };
    }

    // Classic sheet: open the edit box on this finding.
    function startFix(esIdx, f) {
        const es = sentenceEs(esIdx);
        if (es == null || !sheetEditArea) return;
        clearFix();
        const ctx = fixContext(f, es);
        const note = buildFixNote(f, es);
        note.id = 'sheet-fix-note';
        const cancel = document.createElement('button');
        cancel.type = 'button';
        cancel.className = 'fix-note-cancel';
        cancel.textContent = i.review_fix_cancel || 'Cancel';
        cancel.addEventListener('click', () => {
            cancelFix();
            setSheetTab('errors');
        });
        note.appendChild(cancel);
        sheetEditArea.insertBefore(note, sheetEditArea.firstChild);
        sheetTextarea.value = ctx.after != null ? ctx.after : es;
        setSheetTab('annotate');
        pendingFix = ctx;
        bottomSheet.classList.add('expanded');
        if (isDesktop) sheetTextarea.focus();
    }

    // Forget the fix in progress. The textarea is left alone: both callers that
    // are not a cancel (close, next sentence) refill it themselves.
    function clearFix() {
        pendingFix = null;
        const note = document.getElementById('sheet-fix-note');
        if (note) note.remove();
    }

    function cancelFix() {
        clearFix();
        const es = sentenceEs(activeIdx);
        if (es != null) sheetTextarea.value = es;
    }

    // What became of the suggestion on this Save (SUGGESTION_USED, server side).
    function suggestionUsed(ctx, before, saved) {
        if (saved === before) return 'none';
        if (ctx.mode !== 'apply') return 'manual';
        return saved === (ctx.after || '').trim() ? 'verbatim' : 'edited';
    }

    // Mark the finding a Save just fixed as real. Dropped from the map before
    // the request, not after: the sheet has already closed, and the sentence
    // must not still read as flagged if it is reopened within the round trip.
    function resolveFromSave(ctx, used) {
        const f = ctx.finding;
        const url = `/api/project/${projectId}/evaluations/${f.chunk_id}/feedback`;
        const payload = {
            eval_name: f.eval_name,
            issue_index: f.issue_index,
            feedback_type: 'resolved',
            via: ctx.mode === 'apply' ? 'reader_apply' : 'reader_edit',
            suggestion_used: used,
        };
        dropFromReviewMap(x => (
            x.eval_name === f.eval_name &&
            x.issue_index === f.issue_index &&
            x.chunk_id === f.chunk_id
        ));
        fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        })
            .then(r => { if (!r.ok) throw new Error('http ' + r.status); })
            .catch(() => {
                try {
                    enqueue(url, 'POST', payload);
                } catch (e) { /* localStorage full — queue unavailable */ }
                showToast(i.review_fb_failed || 'Feedback not saved; queued for retry.');
            });
    }

    // Remove every finding matching `pred` from the review map and repaint the
    // sentences that lost one. Shared by the two removal paths, which differ
    // only in how wide they reach: a dismissal clears one issue in one chunk,
    // an ignore clears one term across the whole chapter in view. Covers the
    // anchored findings only -- see dropFromOverflowBin for the rest.
    function dropFromReviewMap(pred) {
        const affected = [];
        for (const key in reviewMap) {
            const before = reviewMap[key].length;
            reviewMap[key] = reviewMap[key].filter(x => !pred(x));
            if (reviewMap[key].length !== before) affected.push(key);
            if (!reviewMap[key].length) delete reviewMap[key];
        }
        affected.forEach(k => refreshSentenceReview(k));
        if (affected.length) updateStats();
        return affected;
    }

    // The bin is a second, independent findings surface: the server sends any
    // finding it could not anchor to a sentence in `unanchored`, so a term with
    // three occurrences can have one in reviewMap and two here. Sweeping only
    // reviewMap left those rows on screen with live feedback buttons, and
    // marking one wrote feedback for a finding the server no longer serves.
    function dropFromOverflowBin(pred) {
        const doomed = unanchoredList.filter(pred);
        if (!doomed.length) return 0;
        const keys = new Set(doomed.map(findingKey));
        unanchoredList = unanchoredList.filter(x => !keys.has(findingKey(x)));
        const nodes = [];
        keys.forEach(k => {
            content.querySelectorAll('.overflow-item[data-finding-key]').forEach(n => {
                if (n.dataset.findingKey === k) nodes.push(n);
            });
        });
        dropOverflowEntries(nodes);
        return doomed.length;
    }

    // Case-fold for the optimistic client-side sweep only. The server's
    // casefold() is authoritative and re-decides on the next load; this just
    // needs to agree for Spanish surface forms.
    function foldTerm(t) {
        return String(t == null ? '' : t).trim().toLowerCase();
    }

    // Can this finding be ignored book-wide? Spelling needs a word; grammar
    // needs the (rule, word) pair, because the words reviewers ignore there are
    // function words and a word-only entry would silence every rule on them.
    function canIgnoreFinding(f) {
        if (!f || !f.term) return false;
        if (f.eval_name === 'grammar') return !!f.rule_id;
        return f.eval_name === 'dictionary';
    }

    // split/join, not .replace(): a term is raw source text, and $& / $` / $'
    // in a String.replace replacement are substitution patterns, so a finding
    // on a term containing '$' would render a label naming a different string
    // than the one the button actually sends.
    function fillSlot(s, slot, value) {
        return s.split(slot).join(value);
    }

    function ignoreLabel(f) {
        if (f.eval_name === 'grammar') {
            var t = i.review_ignore_rule || 'Ignore {rule} on “{term}” in this book';
            return fillSlot(fillSlot(t, '{rule}', f.rule_id), '{term}', f.term);
        }
        return fillSlot(
            i.review_ignore_word || 'Ignore “{term}” in this book',
            '{term}', f.term);
    }

    // Render the ignore control on a finding row, or nothing when the finding
    // has no stable identity to ignore. Its own line below the feedback labels:
    // those four say something about ONE finding, this says something about a
    // term across the whole book, and it is not reversible from here.
    function appendIgnoreButton(itemEl, f, onClick) {
        if (!canIgnoreFinding(f)) return null;
        const row = document.createElement('div');
        row.className = 'review-item-ignore';
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'review-ignore-btn';
        b.textContent = ignoreLabel(f);
        b.title = i.review_ignore_title || '';
        b.addEventListener('click', onClick);
        row.appendChild(b);
        itemEl.appendChild(row);
        return row;
    }

    // Put a term on the book's ignore list: one feedback mark for the finding
    // actually in hand (a real judgment on a real finding), then the list entry
    // that covers the rest. Deliberately NOT one synthesized mark per hidden
    // finding — `_feedback.jsonl` is the corpus per-rule precision is measured
    // from, and bulk labels would corrupt it.
    function ignoreTerm(esIdx, finding, itemEl, onDone) {
        if (!canIgnoreFinding(finding)) return;
        if (itemEl) itemEl.querySelectorAll('button').forEach(b => { b.disabled = true; });

        const fbUrl = `/api/project/${projectId}/evaluations/${finding.chunk_id}/feedback`;
        const fbPayload = {
            eval_name: finding.eval_name,
            issue_index: finding.issue_index,
            feedback_type: 'false_positive',
        };
        const ignUrl = `/api/project/${projectId}/ignored-terms`;
        const ignPayload = {
            term: finding.term,
            eval_name: finding.eval_name,
            rule_id: finding.rule_id || null,
            added_from: finding.chunk_id,
        };

        const post = (url, body) => fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        }).then(r => { if (!r.ok) throw new Error('http ' + r.status); return r.json(); });

        post(ignUrl, ignPayload)
            .then(() => post(fbUrl, fbPayload).catch(() => {
                // The list entry is what hides the findings; a lost mark only
                // costs one row of tuning signal, so don't fail the action.
                try { enqueue(fbUrl, 'POST', fbPayload); } catch (e) { /* queue full */ }
            }))
            .then(() => {
                const folded = foldTerm(finding.term);
                const sameTerm = x => (
                    x.eval_name === finding.eval_name &&
                    foldTerm(x.term) === folded &&
                    (finding.eval_name !== 'grammar' || x.rule_id === finding.rule_id)
                );
                dropFromReviewMap(sameTerm);
                dropFromOverflowBin(sameTerm);
                if (onDone) onDone();
                showToast(i.review_ignore_done || 'Ignored in this book.');
                if (esIdx === null || esIdx === undefined) return;
                const remaining = reviewMap[esIdx] || [];
                renderErrorsList(esIdx, remaining);
                updateErrorsTabCount(remaining.length);
                if (!remaining.length) closeSheet();
            })
            .catch(() => {
                if (itemEl) itemEl.querySelectorAll('button').forEach(b => { b.disabled = false; });
                showToast(i.review_ignore_failed || 'Could not add to the ignore list.');
            });
    }

    // Record feedback on a finding, then drop it (and any sibling locations of
    // the same underlying issue) from the map + highlights. Mirrors the offline
    // enqueue fallback used elsewhere so it still works without a network.
    // `esIdx` may be null: the overflow bin dismisses findings that belong to no
    // sentence, and `onDone` lets it clear its own entry.
    function submitFeedback(esIdx, finding, feedbackType, itemEl, onDone) {
        const payload = {
            eval_name: finding.eval_name,
            issue_index: finding.issue_index,
            feedback_type: feedbackType,
        };
        const url = `/api/project/${projectId}/evaluations/${finding.chunk_id}/feedback`;

        if (itemEl) {
            itemEl.querySelectorAll('button').forEach(b => { b.disabled = true; });
        }

        const finish = () => {
            // Server dismisses by (eval_name, issue_index) for the chunk, so a
            // fanned-out issue with multiple locations clears everywhere at once.
            dropFromReviewMap(x => (
                x.eval_name === finding.eval_name &&
                x.issue_index === finding.issue_index &&
                x.chunk_id === finding.chunk_id
            ));
            if (onDone) onDone();

            // Everything below re-renders the sheet around a sentence; a bin
            // dismissal has no sentence to return to.
            if (esIdx === null || esIdx === undefined) return;

            const remaining = reviewMap[esIdx] || [];
            renderErrorsList(esIdx, remaining);
            updateErrorsTabCount(remaining.length);
            if (!remaining.length) closeSheet();
        };

        fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        })
            .then(r => { if (!r.ok) throw new Error('http ' + r.status); return r.json(); })
            .then(finish)
            .catch(() => {
                if (itemEl) {
                    itemEl.querySelectorAll('button').forEach(b => { b.disabled = false; });
                }
                try {
                    enqueue(url, 'POST', payload);
                } catch (e) { /* localStorage full — queue unavailable */ }
                showToast(i.review_fb_failed || 'Feedback not saved; queued for retry.');
            });
    }

    // ── End-of-chapter overflow bin ───────────────────────────────────────────
    //
    // Everything this chapter counts but no sentence can carry: findings whose
    // excerpt no longer matches the prose, and annotations whose es_idx no
    // longer names a rendered sentence. Both were previously counted by the
    // chapter chip and unreachable by scrolling — and an orphaned annotation was
    // undeletable, because every delete path starts from tapping its sentence.
    // The bin is that missing surface, and only that one: word-within-sentence
    // anchoring already degrades to a whole-sentence tint.

    function overflowStrings() {
        return i.overflow || {};
    }

    function orphanAnnotations() {
        const out = [];
        for (const idx of Object.keys(annotationsMap)) {
            for (const a of (annotationsMap[idx] || [])) {
                if (a.anchored === false) out.push(a);
            }
        }
        return out.sort((a, b) => (a.es_idx || 0) - (b.es_idx || 0));
    }

    // Drop entries and retire the section once it is empty, so a fully resolved
    // chapter reads exactly as it did before this existed.
    function dropOverflowEntries(nodes) {
        const sec = content.querySelector('.reader-overflow');
        nodes.forEach(n => { if (n && n.parentNode) n.parentNode.removeChild(n); });
        if (sec && !sec.querySelector('.overflow-item')) sec.remove();
    }

    // No clipboard helper existed in the reader; this mirrors setup.js. The
    // async API is undefined on a plain-http LAN address (not a secure
    // context), which is how this UI is usually reached, so the off-screen
    // textarea is the path that actually runs there. Resolves false rather
    // than throwing, so the button can say it failed instead of lying.
    function copyText(text) {
        function fallback() {
            try {
                const ta = document.createElement('textarea');
                ta.value = text;
                ta.style.position = 'fixed';
                ta.style.opacity = '0';
                document.body.appendChild(ta);
                ta.select();
                const ok = document.execCommand('copy');
                document.body.removeChild(ta);
                return ok;
            } catch (e) {
                return false;
            }
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
            return navigator.clipboard.writeText(text)
                .then(() => true, () => fallback());
        }
        return Promise.resolve(fallback());
    }

    function overflowLabelRow(pillText, pillClass, noteText) {
        const head = document.createElement('div');
        head.className = 'review-item-head';
        const pill = document.createElement('span');
        pill.className = pillClass;
        pill.textContent = pillText;
        head.appendChild(pill);
        if (noteText) {
            const note = document.createElement('span');
            note.className = 'overflow-item-note';
            note.textContent = noteText;
            head.appendChild(note);
        }
        return head;
    }

    // Verbatim on purpose: with no sentence to scroll to, the excerpt is what
    // the reader pastes into Find-in-book to reach the passage.
    function overflowExcerpt(text) {
        const ex = document.createElement('div');
        ex.className = 'review-item-excerpt overflow-excerpt';
        ex.textContent = text;
        return ex;
    }

    function findingKey(f) {
        return [f.eval_name, f.issue_index, f.chunk_id].join('|');
    }

    function overflowFindingEl(f) {
        const t = overflowStrings();
        const typeLabels = i.review_types || {};
        const item = document.createElement('div');
        item.className = 'overflow-item review-item review-item-' + f.eval_name;
        item.dataset.findingKey = findingKey(f);

        const sev = f.severity || 'info';
        const head = overflowLabelRow(
            typeLabels[f.eval_name] || f.eval_name,
            'review-item-type review-' + f.eval_name,
            null);
        const sevEl = document.createElement('span');
        sevEl.className = 'review-item-sev sev-' + sev;
        sevEl.textContent = i['review_sev_' + sev] || sev;
        head.appendChild(sevEl);
        item.appendChild(head);

        if (f.message) {
            const msg = document.createElement('div');
            msg.className = 'review-item-msg';
            msg.textContent = f.message;
            item.appendChild(msg);
        }
        if (f.excerpt) item.appendChild(overflowExcerpt(f.excerpt));
        if (f.suggestion) {
            const sug = document.createElement('div');
            sug.className = 'review-item-suggestion';
            const lbl = document.createElement('span');
            lbl.className = 'review-sug-label';
            lbl.textContent = (i.review_suggestion_label || 'Suggestion:') + ' ';
            sug.appendChild(lbl);
            appendSuggestionText(sug, f.suggestion);
            item.appendChild(sug);
        }

        const why = document.createElement('div');
        why.className = 'overflow-reason';
        why.textContent = f.reason === 'obsolete'
            ? (t.reason_obsolete || 'The prose this quotes has since changed.')
            : (t.reason_unplaceable || 'The excerpt does not appear verbatim in this chapter.');
        item.appendChild(why);

        const fb = document.createElement('div');
        fb.className = 'review-item-fb';
        ['resolved', 'false_positive', 'bad_message', 'missing_context_gap']
            .forEach(ftype => {
                const b = document.createElement('button');
                b.type = 'button';
                b.className = 'review-fb-btn review-fb-' + ftype;
                b.textContent = i['review_fb_' + ftype] || ftype;
                b.addEventListener('click', () => {
                    // Dismissal is keyed by (eval_name, issue_index) for the
                    // chunk and needs no es_idx, so one call clears this entry
                    // and every sibling location of the same issue.
                    submitFeedback(null, f, ftype, item, () => {
                        const key = findingKey(f);
                        unanchoredList = unanchoredList.filter(x => findingKey(x) !== key);
                        dropOverflowEntries([item]);
                    });
                });
                fb.appendChild(b);
            });
        item.appendChild(fb);
        appendIgnoreButton(item, f, () => ignoreTerm(null, f, item, () => {
            const key = findingKey(f);
            unanchoredList = unanchoredList.filter(x => findingKey(x) !== key);
            dropOverflowEntries([item]);
        }));
        return item;
    }

    function overflowAnnotationEl(a) {
        const t = overflowStrings();
        const type = a.type || 'flag';
        const item = document.createElement('div');
        item.className = 'overflow-item overflow-ann ann-' + type;

        const where = (t.orphan_sentence || 'sentence {n} is no longer in this chapter')
            .replace('{n}', String(a.es_idx));
        item.appendChild(overflowLabelRow(
            i['ann_' + type] || type, 'overflow-ann-type', where));

        const body = document.createElement('div');
        body.className = 'overflow-ann-body';
        body.textContent = a.content || '';
        item.appendChild(body);

        if (a.es_text) item.appendChild(overflowExcerpt(a.es_text));

        const actions = document.createElement('div');
        actions.className = 'overflow-ann-actions';

        // Copy, not edit. An edit here could only rewrite the note in place —
        // it cannot move it, so the note stays stranded — and saving would
        // re-derive es_text from the current alignment at a dead es_idx,
        // dropping or falsifying the one snapshot the post-realign re-anchor
        // matches on (and dropping origin / fn_number with it). The real move
        // is: copy the text out, annotate the right sentence, delete this. An
        // empty note has nothing to copy, so it gets Delete only.
        const copyBtn = a.content ? document.createElement('button') : null;
        if (copyBtn) {
            copyBtn.type = 'button';
            copyBtn.className = 'overflow-btn';
            copyBtn.textContent = t.copy || 'Copy';
            // Announce the label swap; there is no other feedback surface here.
            copyBtn.setAttribute('aria-live', 'polite');
        }

        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'overflow-btn overflow-btn-danger';
        delBtn.textContent = t.remove || 'Delete';

        // Delete addresses a record by (project, chapter, es_idx, sub_id) and
        // never consults the alignment, so orphans can be removed — only this
        // UI path was missing.
        const subId = a.sub_id || null;

        if (copyBtn) {
            // One timer per button: a second click inside the window restarts
            // it rather than letting the first restore clobber the new label.
            let restore = null;
            copyBtn.addEventListener('click', () => {
                copyText(a.content).then(ok => {
                    copyBtn.textContent = ok
                        ? (t.copied || 'Copied')
                        : (t.copy_failed || 'Copy failed');
                    if (restore) clearTimeout(restore);
                    restore = setTimeout(() => {
                        copyBtn.textContent = t.copy || 'Copy';
                        restore = null;
                    }, 1500);
                });
            });
        }

        delBtn.addEventListener('click', () => {
            delBtn.disabled = true;
            doRemoveAnnotation(a.es_idx, subId, {
                onSettled: () => { delBtn.disabled = false; },
                onApplied: () => dropOverflowEntries([item]),
            });
        });

        if (copyBtn) actions.appendChild(copyBtn);
        actions.appendChild(delBtn);
        item.appendChild(actions);
        return item;
    }

    function renderOverflowBin() {
        const findings = reviewConfig.on ? unanchoredList : [];
        const orphans = orphanAnnotations();
        if (!findings.length && !orphans.length) return;

        const t = overflowStrings();
        const sec = document.createElement('section');
        sec.className = 'reader-overflow';

        const title = document.createElement('h2');
        title.className = 'overflow-title';
        title.textContent = t.title || 'Not shown in the text';
        sec.appendChild(title);

        const intro = document.createElement('p');
        intro.className = 'overflow-intro';
        intro.textContent = t.intro ||
            'These belong to this chapter but could not be placed on a sentence.';
        sec.appendChild(intro);

        findings.forEach(f => sec.appendChild(overflowFindingEl(f)));
        orphans.forEach(a => sec.appendChild(overflowAnnotationEl(a)));

        content.appendChild(sec);
    }

    if (sheetTabAnnotate) {
        sheetTabAnnotate.addEventListener('click', () => setSheetTab('annotate'));
    }
    if (sheetTabErrors) {
        sheetTabErrors.addEventListener('click', () => {
            if (!sheetTabErrors.disabled) setSheetTab('errors');
        });
        // Static half of the label; the count is appended per sentence.
        updateErrorsTabCount(0);
    }
    if (sheetTabAnnotate) {
        sheetTabAnnotate.textContent = i.review_tab_annotate || 'Annotate';
    }

    // Transient highlight on a sentence we just jumped to — never .active, so
    // the annotate/edit bottom sheet stays closed. (D3) The keyframes and the
    // prefers-reduced-motion fallback live in reader.css.
    function flashLanded(el) {
        if (!el) return;
        el.classList.add('search-landed');
        setTimeout(() => el.classList.remove('search-landed'), 1800);
    }

    // After the initial load (or after returning from the chunk editor),
    // scroll to the alignment whose es starts with ?anchor=<prefix>. This is
    // keyed by text instead of es_idx because realign can renumber sentences.
    function scrollToAnchorParam() {
        const params = new URLSearchParams(window.location.search);
        const anchor = params.get('anchor');
        // The bookmark link passes &near=1: when the text is found nowhere,
        // land on the sentence number instead. Everything else that links
        // here leaves it off and would rather not jump than jump wrong.
        const near = params.get('near') === '1';
        if (anchor === null || !alignmentData) return;
        const prefix = anchor.trim();
        if (!prefix && !near) return;
        // Search result deep-links pass &hl=1 to request a transient flash on
        // landing. Other ?anchor= landings (remove-text, chunk-edit) omit it
        // and are unaffected — they scroll but never flash. (D3)
        const flash = params.get('hl') === '1';
        // Optional disambiguator from search results: when several es share the
        // same prefix, &esi=<es_idx> picks the exact sentence. Falls back to
        // first-prefix-match if the idx is absent or was renumbered by realign.
        const esi = params.get('esi');

        const match = findByAnchor(prefix, esi, near);
        if (!match) return;
        const el = content.querySelector(`[data-es-idx="${match.es_idx}"]`);
        if (!el) return;
        // Strip the anchor/hl/esi/near params from the URL so refreshes don't
        // keep jumping or re-flashing.
        params.delete('anchor');
        params.delete('hl');
        params.delete('esi');
        params.delete('near');
        const newSearch = params.toString();
        const newUrl = window.location.pathname + (newSearch ? '?' + newSearch : '');
        window.history.replaceState({}, '', newUrl);
        // Defer to give the browser a frame to lay out the content
        setTimeout(() => {
            const top = el.getBoundingClientRect().top + window.scrollY - 60;
            window.scrollTo({ top, behavior: 'instant' });
            if (flash) flashLanded(el);
        }, 0);
    }

    // --- Annotation type button handling ---

    const ANN_TYPE_NAMES = {
        word_choice: i.ann_word_choice || 'Word choice',
        inconsistency: i.ann_inconsistency || 'Inconsistency',
        footnote: i.ann_footnote || 'Footnote',
        flag: i.ann_flag || 'Other',
    };

    annTypeButtons.forEach(btn => {
        btn.addEventListener('click', () => {
            const type = btn.dataset.type;

            if (selectedAnnType === type) {
                // Deselect
                btn.classList.remove('selected');
                selectedAnnType = null;
                annTypeLabel.style.display = 'none';
                annNoteRow.style.display = 'none';
            } else {
                // Select this type
                annTypeButtons.forEach(b => b.classList.remove('selected'));
                btn.classList.add('selected');
                selectedAnnType = type;
                annTypeLabel.textContent = ANN_TYPE_NAMES[type] || type;
                annTypeLabel.style.display = 'block';
                annNoteRow.style.display = 'flex';
                annNoteInput.focus();
            }
        });
    });

    // Save annotation. Extracted so the v2 skin can persist directly with an
    // explicit (type, content), while the classic button path (below) keeps
    // reading from selectedAnnType + the note input exactly as before.
    function doSaveAnnotation(type, text, subId) {
        const idx = activeIdx;
        if (idx === null || !type) return;

        const payload = {
            project_id: projectId,
            chapter_id: chapter,
            es_idx: idx,
            type: type,
            content: text,
        };
        // A sub_id means "edit this annotation"; its absence means "create a new
        // one" (the server assigns a fresh sub_id and returns it).
        if (subId) payload.sub_id = subId;

        function applySaved(savedSubId, favId) {
            const sid = savedSubId || subId || null;
            const list = annotationsMap[idx] || (annotationsMap[idx] = []);
            const pos = sid ? list.findIndex(a => (a.sub_id || null) === sid) : -1;
            // Merge onto the existing record so server-side fields the client
            // never sends (notably `anchored` and `fav_id`) survive an edit.
            const rec = Object.assign(
                { anchored: true }, pos >= 0 ? list[pos] : null,
                { es_idx: idx, type: type, content: text, sub_id: sid });
            // A newly created note has no fav_id until the server names it, so
            // it arrives with the save rather than on the next chapter load --
            // otherwise a note you just wrote is the one you cannot heart.
            // Queued offline there is no response, and no heart until reload.
            if (favId) rec.fav_id = favId;
            if (pos >= 0) list[pos] = rec; else list.push(rec);
            repaintHighlight(idx);
            updateStats();
            // v2: keep the sheet open and refresh the card list so the user can
            // add another annotation. Classic: close as before.
            if (V2 && window.ReaderSheetV2) {
                activeRepSubId = sid;
                window.ReaderSheetV2.setAnnotations(annotationsMap[idx] || []);
            } else {
                closeSheet();
            }
        }

        btnAnnSave.disabled = true;
        btnAnnSave.textContent = '...';

        fetch('/api/annotation', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        })
            .then(r => r.json())
            .then(result => { if (result.saved) applySaved(result.sub_id, result.fav_id); })
            .catch(() => {
                // Offline: mint a client sub_id so the optimistic record stays
                // addressable for later edit/delete.
                if (!payload.sub_id) payload.sub_id = 'u' + Math.random().toString(16).slice(2, 10);
                enqueue('/api/annotation', 'POST', payload);
                applySaved(payload.sub_id);
            })
            .finally(() => {
                btnAnnSave.disabled = false;
                btnAnnSave.textContent = i.save || 'Save';
            });
    }

    // Save annotation (classic single-slot button edits the representative when
    // one exists, otherwise creates a new annotation).
    btnAnnSave.addEventListener('click', () => {
        if (activeIdx === null || !selectedAnnType) return;
        doSaveAnnotation(selectedAnnType, annNoteInput.value.trim(), activeRepSubId);
    });

    // Allow Enter key in note input to save
    annNoteInput.addEventListener('keydown', e => {
        if (e.key === 'Enter') {
            e.preventDefault();
            btnAnnSave.click();
        }
    });

    // Remove one annotation by sub_id (null → the legacy single-slot record).
    function doRemoveAnnotation(idx, subId, opts) {
        if (idx === null || idx === undefined) return;
        opts = opts || {};

        const deletePayload = {
            project_id: projectId,
            chapter_id: chapter,
            es_idx: idx,
        };
        if (subId) deletePayload.sub_id = subId;

        function applyRemoveUI() {
            const list = annotationsMap[idx] || [];
            const next = list.filter(a => (a.sub_id || null) !== (subId || null));
            if (next.length) annotationsMap[idx] = next; else delete annotationsMap[idx];
            repaintHighlight(idx);
            updateStats();
            if (opts.onApplied) { opts.onApplied(); return; }
            // v2: keep the sheet open and refresh; classic: close as before.
            if (V2 && window.ReaderSheetV2) {
                activeRepSubId = next.length ? (next[next.length - 1].sub_id || null) : null;
                window.ReaderSheetV2.setAnnotations(annotationsMap[idx] || []);
            } else {
                closeSheet();
            }
        }

        fetch('/api/annotation', {
            method: 'DELETE',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(deletePayload),
        })
            .then(r => r.json())
            .then(result => { if (result.removed) applyRemoveUI(); })
            .catch(() => {
                enqueue('/api/annotation', 'DELETE', deletePayload);
                applyRemoveUI();
            })
            .finally(() => { if (opts.onSettled) opts.onSettled(); });
    }

    // Remove annotation (classic single-slot button targets the representative).
    annRemoveBtn.addEventListener('click', () => {
        doRemoveAnnotation(activeIdx, activeRepSubId);
    });

    // --- Top-bar tours: review notes, flags and footnotes walk separately ---
    //
    // Footnotes feed the endnote pipeline; word choice / inconsistency / Other
    // are things to resolve. One shared tour walking both drowned the review
    // notes on footnote-heavy books, so each class gets its own counter+button.
    // The annotations tour matches "not a footnote" rather than an allowlist so
    // an unknown or legacy type still shows up somewhere — the same fallback
    // ANN_RANK and app.py's type coercion make.
    const tours = [
        { key: 'ann', btn: btnAnnNav, out: annNavCount, stops: [], pos: -1, count: 0,
          label: i.nav_pick_annotations || 'Annotations',
          collect: () => collectAnnotations(a => a.type !== 'footnote') },
        { key: 'flag', btn: btnFlagNav, out: flagNavCount, stops: [], pos: -1, count: 0,
          label: i.nav_pick_flags || 'Flags',
          collect: collectFlags },
        { key: 'fn', btn: btnFnNav, out: fnNavCount, stops: [], pos: -1, count: 0,
          label: i.nav_pick_footnotes || 'Footnotes',
          collect: () => collectAnnotations(a => a.type === 'footnote') },
    ];

    // The count is matching *records* (mirroring the chapter-list badge); a
    // stop is a sentence, so two footnotes on one sentence count 2 and stop
    // once.
    function collectAnnotations(match) {
        let count = 0;
        const stops = [];
        for (const idx of Object.keys(annotationsMap)) {
            // Orphans (anchored === false) have no sentence to jump to —
            // counting them made the button promise a stop jumpTour could
            // not make, and burned a tour position doing it.
            const hits = (annotationsMap[idx] || [])
                .filter(a => a.anchored !== false && match(a)).length;
            if (!hits) continue;
            count += hits;
            stops.push(Number(idx));
        }
        return { count: count, stops: stops };
    }

    // Flags are what a machine raised: review findings (loaded only while
    // review mode is on, already filtered to the enabled categories) and the
    // save-check warnings still open. A finding counts once each; a warning
    // counts once per sentence however many slips it lists. Findings in the
    // end-of-chapter bin have no sentence, so like orphans they are left out:
    // they live in unanchoredList, never in reviewMap.
    function collectFlags() {
        let count = 0;
        const stops = new Set();
        for (const idx of Object.keys(reviewMap)) {
            count += reviewMap[idx].length;
            stops.add(Number(idx));
        }
        for (const idx of Object.keys(saveWarnMap)) {
            if (!Number.isFinite(Number(idx))) continue;
            count += 1;
            stops.add(Number(idx));
        }
        return { count: count, stops: Array.from(stops) };
    }

    // Keep the reader's place across a save or delete: re-derive pos from the
    // sentence last landed on rather than restarting the tour. Pure — mirrored
    // by tests/test_web_ui/test_reader_topbar_nav.py::rederive_tour_pos.
    function rederiveTourPos(prevStops, prevPos, newStops) {
        const landed = prevPos >= 0 ? prevStops[prevPos] : undefined;
        if (landed === undefined) return -1;
        const exact = newStops.indexOf(landed);
        if (exact !== -1) return exact;
        const after = newStops.findIndex(i => i > landed);
        // No later stop (or empty): park at the end so the next tap wraps to the
        // top. Empty → length-1 === -1, which jumpTour treats as "not started".
        return after === -1 ? newStops.length - 1 : after - 1;
    }

    function updateStats() {
        for (const tour of tours) {
            if (!tour.btn || !tour.out) continue;
            const found = tour.collect();
            const stops = found.stops.sort((a, b) => a - b);

            tour.pos = rederiveTourPos(tour.stops, tour.pos, stops);
            tour.stops = stops;
            tour.count = found.count;

            tour.out.textContent = found.count ? String(found.count) : '';
            tour.btn.hidden = found.count === 0;
        }
        updateTourPicker();
    }

    function jumpTour(tour) {
        if (!tour.stops.length) return;
        tour.pos = (tour.pos + 1) % tour.stops.length;
        const el = content.querySelector(`[data-es-idx="${tour.stops[tour.pos]}"]`);
        if (!el) return;
        // .sentence carries scroll-margin-top, so the fixed top bar is cleared.
        el.scrollIntoView({ behavior: 'smooth', block: 'start' });
        flashLanded(el);
    }

    for (const tour of tours) {
        if (tour.btn) tour.btn.addEventListener('click', () => jumpTour(tour));
    }

    // --- Phone: one tour slot and a picker ---
    //
    // Three counters do not fit a phone's top bar beside search and align, so
    // under the phone breakpoint reader.css shows only the `.tour-active`
    // button plus the caret that opens this picker. Which tour is active is a
    // per-book preference, stored like the review switch. A chapter with
    // nothing of the chosen kind shows the first tour that has stops, and the
    // stored choice is left alone for the next chapter that does.
    const TOUR_KEY = 'reader_tour:' + projectId;
    let preferredTour = null;
    try {
        preferredTour = localStorage.getItem(TOUR_KEY);
    } catch (e) {
        preferredTour = null;
    }
    // The tour showing now. It holds while it has stops: a note saved halfway
    // through the flags must not turn the one button into the annotations
    // tour. Only a pick from the menu moves it, and only a pick is stored.
    let activeTour = null;
    let tourPickOpen = false;

    function setTourPickOpen(next) {
        if (!btnTourPick || !tourPickPopup) return;
        tourPickOpen = next;
        tourPickPopup.hidden = !next;
        btnTourPick.setAttribute('aria-expanded', next ? 'true' : 'false');
        btnTourPick.classList.toggle('popup-open', next);
    }

    function updateTourPicker() {
        const live = tours.filter(t => t.btn && t.count > 0);
        const active = (live.indexOf(activeTour) !== -1 ? activeTour : null) ||
            live.find(t => t.key === preferredTour) || live[0] || null;
        activeTour = active;
        for (const tour of tours) {
            if (tour.btn) tour.btn.classList.toggle('tour-active', tour === active);
        }
        if (!btnTourPick || !tourPickPopup) return;

        // Nothing to choose between with fewer than two tours running.
        btnTourPick.hidden = live.length < 2;
        if (live.length < 2) setTourPickOpen(false);

        tourPickPopup.textContent = '';
        for (const tour of live) {
            const row = document.createElement('button');
            row.type = 'button';
            row.className = 'card-menu-item tour-pick-item';
            row.setAttribute('role', 'menuitemradio');
            row.setAttribute('aria-checked', tour === active ? 'true' : 'false');
            const icon = tour.btn.querySelector('svg');
            if (icon) row.appendChild(icon.cloneNode(true));
            const label = document.createElement('span');
            label.textContent = tour.label;
            row.appendChild(label);
            const n = document.createElement('span');
            n.className = 'tour-pick-count';
            n.textContent = String(tour.count);
            row.appendChild(n);
            row.addEventListener('click', () => pickTour(tour));
            tourPickPopup.appendChild(row);
        }
    }

    // Picking a kind is asking to go to one, so it jumps as well as switching.
    function pickTour(tour) {
        activeTour = tour;
        preferredTour = tour.key;
        try {
            localStorage.setItem(TOUR_KEY, tour.key);
        } catch (e) { /* ignore */ }
        setTourPickOpen(false);
        updateTourPicker();
        jumpTour(tour);
    }

    if (btnTourPick && tourPickPopup) {
        btnTourPick.addEventListener('click', () => setTourPickOpen(!tourPickOpen));

        // Capture, as the chapter list's menu does: a click that some other
        // handler stops should still close this one.
        document.addEventListener('click', e => {
            if (tourPickOpen && !btnTourPick.contains(e.target) &&
                !tourPickPopup.contains(e.target)) setTourPickOpen(false);
        }, true);

        document.addEventListener('keydown', e => {
            if (e.key === 'Escape' && tourPickOpen) setTourPickOpen(false);
        });
    }

    // --- Toast (non-blocking notifications; minimal, no deps) ---
    let toastEl = null;
    let toastTimer = null;
    function showToast(msg, ms) {
        if (!toastEl) {
            toastEl = document.createElement('div');
            toastEl.className = 'reader-toast';
            document.body.appendChild(toastEl);
        }
        toastEl.textContent = msg;
        toastEl.classList.add('visible');
        if (toastTimer) clearTimeout(toastTimer);
        toastTimer = setTimeout(() => toastEl.classList.remove('visible'), ms || 2400);
    }

    // --- Realign current chapter from inside the reader ---
    // Server endpoint recombines chunks, realigns, and re-anchors annotations.
    // While in flight, lock the controls that race those writes
    // (alignment JSON or chunk files). Reading and annotating stay live.
    const btnAlign = document.getElementById('btn-align');
    const btnAlignTitle = btnAlign ? (btnAlign.getAttribute('title') || 'Realign chapter') : '';
    let aligning = false;

    function lockChunkMutators(on) {
        const ids = ['btn-save', 'sheet-remove-text',
                     'sheet-retranslate', 'sheet-edit-chunk'];
        for (const id of ids) {
            const el = document.getElementById(id);
            if (!el) continue;
            el.disabled = on;
            el.classList.toggle('disabled-during-align', on);
            if (on) el.setAttribute('title', i.realign_locked || 'Disabled while realigning…');
            else el.removeAttribute('title');
        }
    }

    function showRealignButton() {
        if (btnAlign) btnAlign.hidden = false;
    }
    function hideRealignButton() {
        if (btnAlign) btnAlign.hidden = true;
    }

    // First sentence whose top edge is below the topbar — where the user is
    // anchored at refresh time (not click time, so scrolling during the wait
    // is honored).
    function getTopVisibleSentencePrefix() {
        const headerH = 56;
        const spans = content.querySelectorAll('.sentence');
        for (const s of spans) {
            if (s.getBoundingClientRect().top >= headerH) {
                // Collapse whitespace: merged verse rows display newlines where
                // `es` (what the prefix is matched against) has spaces.
                return (s.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 30);
            }
        }
        return null;
    }

    if (btnAlign) {
        btnAlign.addEventListener('click', () => {
            if (aligning) return;
            aligning = true;
            btnAlign.classList.add('aligning');
            btnAlign.disabled = true;
            btnAlign.setAttribute('title', i.realign_working || 'Realigning…');
            lockChunkMutators(true);

            fetch(`/api/project/${projectId}/align/${chapter}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: '{}',
            })
            .then(r => r.json())
            .then(data => {
                if (data && data.error) {
                    showToast((i.realign_failed || 'Realign failed: ') + data.error);
                    return;
                }
                const prefix = getTopVisibleSentencePrefix();
                return Promise.resolve(loadAndRender(prefix)).then(() => {
                    hideRealignButton();
                    const orphans = (data && data.orphaned_annotations) || 0;
                    if (orphans > 0) {
                        const tmpl = i.realign_orphans || 'Realigned. {n} annotation(s) orphaned.';
                        showToast(tmpl.replace('{n}', String(orphans)));
                    } else {
                        showToast(i.realign_done || 'Chapter realigned.');
                    }
                });
            })
            .catch(err => {
                showToast((i.realign_failed || 'Realign failed: ') + (err && err.message ? err.message : err));
            })
            .finally(() => {
                aligning = false;
                btnAlign.classList.remove('aligning');
                btnAlign.disabled = false;
                btnAlign.setAttribute('title', btnAlignTitle);
                lockChunkMutators(false);
            });
        });
    }

    // Tap overlay to close
    sheetOverlay.addEventListener('click', closeSheet);
    sheetClose.addEventListener('click', closeSheet);

    // Open the full chunk editor for the tapped sentence's chunk.
    if (sheetEditChunk) {
        sheetEditChunk.addEventListener('click', () => {
            if (activeIdx === null || !alignmentData) return;
            const a = alignmentData.alignments.find(x => x.es_idx === activeIdx);
            if (!a || !a.chunk_id) return;
            const anchor = (a.es || '').slice(0, 30);
            const params = new URLSearchParams({
                anchor_idx: String(activeIdx),
                anchor: anchor,
            });
            // Opened from the quotation board: the editor returns there after a save.
            const returnTo = new URLSearchParams(window.location.search).get('return_to');
            if (returnTo) params.set('return_to', returnTo);
            window.location.href =
                `/read/${projectId}/${chapter}/chunk/${a.chunk_id}/edit?` + params.toString();
        });
    }

    // Tap handle or swipe up to expand
    sheetHandle.addEventListener('click', expandSheet);

    // Touch gesture: swipe up on sheet to expand
    let touchStartY = 0;
    bottomSheet.addEventListener('touchstart', e => {
        touchStartY = e.touches[0].clientY;
    }, { passive: true });

    bottomSheet.addEventListener('touchend', e => {
        const touchEndY = e.changedTouches[0].clientY;
        const diff = touchStartY - touchEndY;
        if (diff > 30 && !bottomSheet.classList.contains('expanded')) {
            expandSheet();
        } else if (diff < -50 && bottomSheet.classList.contains('expanded')) {
            bottomSheet.classList.remove('expanded');
        } else if (diff < -50) {
            closeSheet();
        }
    }, { passive: true });

    // Save correction
    btnSave.addEventListener('click', () => {
        if (activeIdx === null || !alignmentData) return;

        // The sheet can close or move to another sentence before the response
        // comes back, so the handlers below use the sentence that was saved.
        const savedIdx = activeIdx;
        const alignment = alignmentData.alignments.find(a => a.es_idx === savedIdx);
        if (!alignment) return;

        // Read before anything below can close the sheet, which forgets it.
        const fixCtx = pendingFix;
        const correctedEs = sheetTextarea.value.trim();
        if (!correctedEs || correctedEs === alignment.es) {
            // Saving a finding's sentence unchanged still rules on the finding:
            // it is real and there is nothing to change here. No correction is
            // written, because nothing was corrected.
            if (fixCtx && correctedEs) resolveFromSave(fixCtx, 'none');
            closeSheet();
            return;
        }

        btnSave.disabled = true;
        btnSave.textContent = i.saving || 'Saving...';

        const payload = {
            project_id: projectId,
            chapter_id: chapter,
            es_idx: savedIdx,
            original_es: alignment.es,
            corrected_es: correctedEs,
            en_reference: alignment.en,
            chunk_offset_start: alignment.chunk_offset_start,
            chunk_offset_end: alignment.chunk_offset_end,
        };
        const used = fixCtx ? suggestionUsed(fixCtx, alignment.es, correctedEs) : null;
        if (fixCtx) {
            const f = fixCtx.finding;
            payload.from_finding = {
                eval_name: f.eval_name,
                chunk_id: f.chunk_id,
                issue_key: f.issue_key,
                category: f.category,
                suggestion: f.suggestion,
                mode: fixCtx.mode,
                suggestion_used: used,
            };
        }

        fetch('/api/correction', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        })
            .then(r => r.json())
            .then(result => {
                if (result.saved) {
                    alignment.es = correctedEs;
                    alignment.corrected = true;
                    delete alignment.verse_inner_breaks;
                    // The bookmark finds its sentence by its opening words.
                    if (savedIdx === bookmarkIdx) setBookmark(alignment, true);

                    const el = content.querySelector(`[data-es-idx="${savedIdx}"]`);
                    if (el) {
                        el.textContent = displayEsOf(alignment, correctedEs) + ' ';
                        el.classList.add('corrected');
                    }
                    // The Save landed, so the finding it was fixing is real.
                    if (fixCtx) resolveFromSave(fixCtx, used);
                    // Its other findings outlive the Save (the server still
                    // serves them until the chunk is re-evaluated), so paint
                    // them back on: the flag tour still stops here, and a stop
                    // should look flagged.
                    if (reviewMap[savedIdx]) refreshSentenceReview(savedIdx);

                    // A clean Save also clears the warning the sentence carried:
                    // the text it was raised on no longer stands.
                    setSaveWarn(savedIdx, result.check || null);
                    toastSaveCheck(result.check);
                    watchSaveCheckJob(result.check_job, result.check);
                    showRealignButton();
                    closeSheet();
                } else {
                    alert((i.error_saving || 'Error saving: ') + (result.error || 'Unknown error'));
                }
            })
            .catch(() => {
                enqueue('/api/correction', 'POST', payload);
                // Optimistic UI update
                alignment.es = correctedEs;
                alignment.corrected = true;
                delete alignment.verse_inner_breaks;
                if (savedIdx === bookmarkIdx) setBookmark(alignment, true);
                const el = content.querySelector(`[data-es-idx="${savedIdx}"]`);
                if (el) {
                    el.textContent = displayEsOf(alignment, correctedEs) + ' ';
                    el.classList.add('corrected');
                }
                // Queued like the Save itself; both replay when back online.
                if (fixCtx) resolveFromSave(fixCtx, used);
                if (reviewMap[savedIdx]) refreshSentenceReview(savedIdx);
                // The queued Save is checked when it is replayed; its warning,
                // if any, arrives with the next load of the chapter.
                setSaveWarn(savedIdx, null);
                showRealignButton();
                closeSheet();
            })
            .finally(() => {
                btnSave.disabled = false;
                btnSave.textContent = i.save || 'Save';
            });
    });

    // Keyboard shortcut: Escape to close sheet
    document.addEventListener('keydown', e => {
        if (e.key === 'Escape') closeSheet();
    });

    // --- Remove-text modal ---

    const removeModal = document.getElementById('remove-modal');
    const removeBtn = document.getElementById('sheet-remove-text');
    const removeEsPane = document.getElementById('remove-es');
    const removeEnPane = document.getElementById('remove-en');
    const removeEsStatus = document.getElementById('remove-es-status');
    const removeEnStatus = document.getElementById('remove-en-status');
    const removeEsReset = document.getElementById('remove-es-reset');
    const removeEnReset = document.getElementById('remove-en-reset');
    const removeEsClear = document.getElementById('remove-es-clear');
    const removeEnClear = document.getElementById('remove-en-clear');
    const removeEsApply = document.getElementById('remove-es-apply');
    const removeEnApply = document.getElementById('remove-en-apply');
    const removeEsUnhi = document.getElementById('remove-es-unhighlight');
    const removeEnUnhi = document.getElementById('remove-en-unhighlight');
    const removeError = document.getElementById('remove-error');
    const removeConfirm = document.getElementById('remove-confirm');
    const removeCancel = document.getElementById('remove-cancel');
    const removeHelpBtn = document.getElementById('remove-help-btn');
    const removeHelp = document.getElementById('remove-help');
    const REMOVE_BTN_LABEL = removeConfirm ? removeConfirm.textContent : 'Remove';
    const removeConfirmOverlay = document.getElementById('remove-confirm-overlay');
    const removeConfirmYes = document.getElementById('remove-confirm-yes');
    const removeConfirmNo = document.getElementById('remove-confirm-no');

    // Populate confirmation dialog text from i18n
    const removeConfirmEsLabel = document.getElementById('remove-confirm-preview-es-label');
    const removeConfirmEnLabel = document.getElementById('remove-confirm-preview-en-label');
    const removeConfirmEsText = document.getElementById('remove-confirm-preview-es');
    const removeConfirmEnText = document.getElementById('remove-confirm-preview-en');
    if (removeConfirmOverlay) {
        const cTitle = document.getElementById('remove-confirm-title');
        const cWarn = document.getElementById('remove-confirm-warning');
        if (cTitle) cTitle.textContent = i.remove_confirm_title || 'Are you sure?';
        if (cWarn) cWarn.textContent = i.remove_confirm_warning || 'This action cannot be undone.';
        if (removeConfirmYes) removeConfirmYes.textContent = i.remove_confirm_yes || 'Yes, remove';
        if (removeConfirmNo) removeConfirmNo.textContent = i.remove_confirm_no || 'Go back';
        if (removeConfirmEsLabel) removeConfirmEsLabel.textContent = i.remove_confirm_preview_es_label || 'Spanish:';
        if (removeConfirmEnLabel) removeConfirmEnLabel.textContent = i.remove_confirm_preview_en_label || 'English:';
    }

    function fillConfirmPreview(esText, enText) {
        const noneLabel = i.remove_confirm_preview_none || '(nothing selected)';
        if (removeConfirmEsText) {
            if (esText) {
                removeConfirmEsText.textContent = esText;
                removeConfirmEsText.classList.remove('is-empty');
            } else {
                removeConfirmEsText.textContent = noneLabel;
                removeConfirmEsText.classList.add('is-empty');
            }
        }
        if (removeConfirmEnText) {
            if (enText) {
                removeConfirmEnText.textContent = enText;
                removeConfirmEnText.classList.remove('is-empty');
            } else {
                removeConfirmEnText.textContent = noneLabel;
                removeConfirmEnText.classList.add('is-empty');
            }
        }
    }

    if (removeHelpBtn && removeHelp) {
        removeHelpBtn.addEventListener('click', () => {
            const open = removeHelp.style.display !== 'none';
            removeHelp.style.display = open ? 'none' : '';
            removeHelpBtn.setAttribute('aria-expanded', open ? 'false' : 'true');
        });
    }

    let removalCtx = null;
    let esSel = null;
    let enSel = null;
    let esSugg = null;
    let enSugg = null;
    // Tracks whether each pane's current selection is the still-untouched
    // default suggestion. When the user diverges in one pane, an unmodified
    // default in the other pane is cleared so it can't be silently deleted.
    let esIsDefault = false;
    let enIsDefault = false;

    function divergeFromDefault(lang) {
        if (lang === 'es') {
            esIsDefault = false;
            if (enIsDefault) {
                enSel = null;
                enIsDefault = false;
                if (removalCtx) renderPane(removeEnPane, removalCtx.en_full, null);
            }
        } else {
            enIsDefault = false;
            if (esIsDefault) {
                esSel = null;
                esIsDefault = false;
                if (removalCtx) renderPane(removeEsPane, removalCtx.es_full, null);
            }
        }
    }

    function escapeHtml(s) {
        return (s || '').replace(/[&<>"']/g, c => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        }[c]));
    }

    // Render suggestion text inline, marking \n with ↵ so paragraph breaks stay
    // visible without expanding the card (white-space: pre-wrap would grow it).
    function appendSuggestionText(container, text) {
        const normalized = (text || '').replace(/\r\n?/g, '\n');
        if (!normalized.includes('\n')) {
            container.appendChild(document.createTextNode(normalized));
            return;
        }
        const breakTitle = i.review_break_mark || 'Suggested line break';
        normalized.split('\n').forEach((part, i, parts) => {
            if (part) container.appendChild(document.createTextNode(part));
            if (i < parts.length - 1) {
                const mark = document.createElement('span');
                mark.className = 'review-break-mark';
                mark.textContent = '\u21B5';
                mark.title = breakTitle;
                mark.setAttribute('aria-label', breakTitle);
                container.appendChild(mark);
            }
        });
    }

    function rangesIntersect(aStart, aEnd, ranges) {
        for (const r of ranges) {
            const bStart = r[0], bEnd = r[1];
            if (aStart < bEnd && bStart < aEnd) return [bStart, bEnd];
        }
        return null;
    }

    function renderPane(paneEl, fullText, sel) {
        if (!sel || sel.start >= sel.end) {
            paneEl.innerHTML = escapeHtml(fullText);
            return;
        }
        const start = Math.max(0, Math.min(sel.start, fullText.length));
        const end = Math.max(start, Math.min(sel.end, fullText.length));
        paneEl.innerHTML =
            escapeHtml(fullText.slice(0, start)) +
            '<span class="hi">' + escapeHtml(fullText.slice(start, end)) + '</span>' +
            escapeHtml(fullText.slice(end));
    }

    function scrollHighlightIntoView(paneEl) {
        const hi = paneEl.querySelector('.hi');
        if (!hi) return;
        const paneRect = paneEl.getBoundingClientRect();
        const hiRect = hi.getBoundingClientRect();
        const offsetWithinPane = hiRect.top - paneRect.top + paneEl.scrollTop;
        paneEl.scrollTop = Math.max(0, offsetWithinPane - 30);
    }

    function statusForSel(sel) {
        if (!sel || sel.start >= sel.end) return '';
        const n = sel.end - sel.start;
        return (i.remove_chars || '{n} char selected').replace('{n}', n);
    }

    function updateRemoveButtons() {
        removeEsStatus.textContent = statusForSel(esSel);
        removeEnStatus.textContent = statusForSel(enSel);
        const valid = !!removalCtx && (
            (esSel && esSel.end > esSel.start) ||
            (enSel && enSel.end > enSel.start)
        );
        removeConfirm.disabled = !valid;
    }

    function showRemoveError(msg) {
        if (!msg) {
            removeError.textContent = '';
            removeError.style.display = 'none';
        } else {
            removeError.textContent = msg;
            removeError.style.display = '';
        }
    }

    function paneCharOffset(paneEl, node, offset) {
        let total = 0;
        const walker = document.createTreeWalker(paneEl, NodeFilter.SHOW_TEXT);
        let n;
        while ((n = walker.nextNode())) {
            if (n === node) return total + offset;
            total += n.nodeValue.length;
        }
        return total;
    }


    function openRemoveModal() {
        if (activeIdx === null || !alignmentData) return;
        const a = alignmentData.alignments.find(x => x.es_idx === activeIdx);
        if (!a) return;
        if (a.type === 'image') {
            alert(i.remove_image_record || "Image records can't be removed here.");
            return;
        }

        showRemoveError('');
        removalCtx = null;
        esSel = enSel = esSugg = enSugg = null;
        esIsDefault = enIsDefault = false;
        removeEsPane.textContent = i.remove_loading || 'Loading…';
        removeEnPane.textContent = '';
        removeEsStatus.textContent = '';
        removeEnStatus.textContent = '';
        removeConfirm.disabled = true;
        removeConfirm.textContent = REMOVE_BTN_LABEL;
        removeModal.style.display = 'flex';
        updateActionButtons();

        fetch(`/api/removal-context/${projectId}/${chapter}/${activeIdx}`)
            .then(r => r.json().then(d => ({ status: r.status, body: d })))
            .then(({ status, body }) => {
                if (status !== 200 || body.error) {
                    showRemoveError(body.error || `HTTP ${status}`);
                    removeEsPane.textContent = '';
                    return;
                }
                removalCtx = body;
                esSugg = body.es_suggested ? { ...body.es_suggested } : null;
                enSugg = body.en_suggested ? { ...body.en_suggested } : null;
                esSel = esSugg ? { ...esSugg } : null;
                enSel = enSugg ? { ...enSugg } : null;
                esIsDefault = !!esSugg;
                enIsDefault = !!enSugg;
                renderPane(removeEsPane, body.es_full, esSel);
                renderPane(removeEnPane, body.en_full, enSel);
                if (!esSugg && !enSugg) {
                    showRemoveError(i.remove_no_match || "Couldn't seed the highlight — paint your selection.");
                }
                scrollHighlightIntoView(removeEsPane);
                scrollHighlightIntoView(removeEnPane);
                updateRemoveButtons();
            })
            .catch(err => {
                showRemoveError((i.error_prefix || 'Error: ') + err.message);
            });
    }

    function closeRemoveModal() {
        removeModal.style.display = 'none';
        if (removeConfirmOverlay) removeConfirmOverlay.style.display = 'none';
        removalCtx = null;
        esSel = enSel = esSugg = enSugg = null;
        esIsDefault = enIsDefault = false;
        showRemoveError('');
    }

    if (removeBtn) removeBtn.addEventListener('click', openRemoveModal);

    function paneHasSelection(paneEl) {
        const browserSel = window.getSelection();
        if (!browserSel || browserSel.isCollapsed) return false;
        return paneEl.contains(browserSel.anchorNode) && paneEl.contains(browserSel.focusNode);
    }

    function updateActionButtons() {
        const esSelected = paneHasSelection(removeEsPane);
        const enSelected = paneHasSelection(removeEnPane);
        if (removeEsApply) removeEsApply.hidden = !esSelected;
        if (removeEsUnhi) removeEsUnhi.hidden = !esSelected;
        if (removeEsReset) removeEsReset.hidden = esSelected;
        if (removeEsClear) removeEsClear.hidden = esSelected;
        if (removeEnApply) removeEnApply.hidden = !enSelected;
        if (removeEnUnhi) removeEnUnhi.hidden = !enSelected;
        if (removeEnReset) removeEnReset.hidden = enSelected;
        if (removeEnClear) removeEnClear.hidden = enSelected;
    }

    document.addEventListener('selectionchange', () => {
        if (removeModal.style.display !== 'flex') return;
        updateActionButtons();
    });

    function applySelectionAsHighlight(paneEl, lang) {
        if (!removalCtx) return;
        const browserSel = window.getSelection();
        if (!browserSel || browserSel.isCollapsed) return;
        if (!paneEl.contains(browserSel.anchorNode) || !paneEl.contains(browserSel.focusNode)) return;

        const aOffset = paneCharOffset(paneEl, browserSel.anchorNode, browserSel.anchorOffset);
        const fOffset = paneCharOffset(paneEl, browserSel.focusNode, browserSel.focusOffset);
        const start = Math.min(aOffset, fOffset);
        const end = Math.max(aOffset, fOffset);
        if (end <= start) return;

        const fullText = lang === 'es' ? removalCtx.es_full : removalCtx.en_full;
        const ranges = (lang === 'es'
            ? removalCtx.image_token_ranges_es
            : removalCtx.image_token_ranges_en) || [];
        if (rangesIntersect(start, end, ranges)) {
            showRemoveError(i.remove_image_overlap || 'Selection overlaps an image token.');
            browserSel.removeAllRanges();
            updateActionButtons();
            return;
        }
        showRemoveError('');

        if (lang === 'es') esSel = { start, end };
        else enSel = { start, end };
        divergeFromDefault(lang);
        renderPane(paneEl, fullText, lang === 'es' ? esSel : enSel);
        browserSel.removeAllRanges();
        updateActionButtons();
        updateRemoveButtons();
    }

    if (removeEsApply) removeEsApply.addEventListener('mousedown', e => e.preventDefault());
    if (removeEnApply) removeEnApply.addEventListener('mousedown', e => e.preventDefault());
    if (removeEsUnhi) removeEsUnhi.addEventListener('mousedown', e => e.preventDefault());
    if (removeEnUnhi) removeEnUnhi.addEventListener('mousedown', e => e.preventDefault());

    if (removeEsApply) removeEsApply.addEventListener('click', () => applySelectionAsHighlight(removeEsPane, 'es'));
    if (removeEnApply) removeEnApply.addEventListener('click', () => applySelectionAsHighlight(removeEnPane, 'en'));
    if (removeEsUnhi) removeEsUnhi.addEventListener('click', () => {
        if (!removalCtx) return;
        esSel = null;
        divergeFromDefault('es');
        renderPane(removeEsPane, removalCtx.es_full, null);
        const s = window.getSelection(); if (s) s.removeAllRanges();
        updateActionButtons();
        updateRemoveButtons();
        showRemoveError('');
    });
    if (removeEnUnhi) removeEnUnhi.addEventListener('click', () => {
        if (!removalCtx) return;
        enSel = null;
        divergeFromDefault('en');
        renderPane(removeEnPane, removalCtx.en_full, null);
        const s = window.getSelection(); if (s) s.removeAllRanges();
        updateActionButtons();
        updateRemoveButtons();
        showRemoveError('');
    });

    removeEsReset.addEventListener('click', () => {
        if (!removalCtx) return;
        esSel = esSugg ? { ...esSugg } : null;
        esIsDefault = !!esSugg;
        renderPane(removeEsPane, removalCtx.es_full, esSel);
        scrollHighlightIntoView(removeEsPane);
        updateRemoveButtons();
        showRemoveError('');
    });
    removeEnReset.addEventListener('click', () => {
        if (!removalCtx) return;
        enSel = enSugg ? { ...enSugg } : null;
        enIsDefault = !!enSugg;
        renderPane(removeEnPane, removalCtx.en_full, enSel);
        scrollHighlightIntoView(removeEnPane);
        updateRemoveButtons();
        showRemoveError('');
    });
    if (removeEsClear) removeEsClear.addEventListener('click', () => {
        if (!removalCtx) return;
        esSel = null;
        divergeFromDefault('es');
        renderPane(removeEsPane, removalCtx.es_full, null);
        updateRemoveButtons();
        showRemoveError('');
    });
    if (removeEnClear) removeEnClear.addEventListener('click', () => {
        if (!removalCtx) return;
        enSel = null;
        divergeFromDefault('en');
        renderPane(removeEnPane, removalCtx.en_full, null);
        updateRemoveButtons();
        showRemoveError('');
    });

    removeCancel.addEventListener('click', closeRemoveModal);
    removeModal.addEventListener('click', e => {
        if (e.target === removeModal) closeRemoveModal();
    });

    document.addEventListener('keydown', e => {
        if (e.key === 'Escape' && removeModal.style.display === 'flex') {
            closeRemoveModal();
        }
    });

    // Show confirmation overlay when user clicks "Remove"
    removeConfirm.addEventListener('click', () => {
        if (!removalCtx) return;
        const esCheck = esSel && esSel.end > esSel.start
            ? removalCtx.es_full.slice(esSel.start, esSel.end) : '';
        const enCheck = enSel && enSel.end > enSel.start
            ? removalCtx.en_full.slice(enSel.start, enSel.end) : '';
        if (!esCheck && !enCheck) return;
        fillConfirmPreview(esCheck, enCheck);
        if (removeConfirmOverlay) removeConfirmOverlay.style.display = 'flex';
    });

    if (removeConfirmNo) {
        removeConfirmNo.addEventListener('click', () => {
            if (removeConfirmOverlay) removeConfirmOverlay.style.display = 'none';
        });
    }

    // Actually perform the removal only after explicit confirmation
    (removeConfirmYes || removeConfirm).addEventListener('click', function onConfirmedRemove() {
        if (!removeConfirmYes) return;  // guard: only runs on the yes btn
        if (!removalCtx) return;
        if (removeConfirmOverlay) removeConfirmOverlay.style.display = 'none';
        const esSubstr = esSel && esSel.end > esSel.start
            ? removalCtx.es_full.slice(esSel.start, esSel.end) : '';
        const enSubstr = enSel && enSel.end > enSel.start
            ? removalCtx.en_full.slice(enSel.start, enSel.end) : '';
        if (!esSubstr && !enSubstr) return;

        // Capture a prefix of the previous Spanish sentence so we can
        // scroll back to where the eye was after re-render.
        let scrollAnchor = null;
        if (alignmentData) {
            const prev = alignmentData.alignments
                .filter(a => a.type !== 'image' && typeof a.es_idx === 'number' && a.es_idx < activeIdx)
                .pop();
            if (prev && typeof prev.es === 'string') {
                scrollAnchor = prev.es.slice(0, 30);
            }
        }

        showRemoveError('');
        removeConfirm.disabled = true;
        removeConfirm.textContent = i.remove_working || 'Removing…';

        fetch('/api/remove-text', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                project_id: projectId,
                chapter_id: chapter,
                chunk_id: removalCtx.chunk_id,
                es_remove: esSubstr,
                en_remove: enSubstr,
                es_remove_start: esSubstr ? esSel.start : null,
                en_remove_start: enSubstr ? enSel.start : null,
                expected_chunk_mtime: removalCtx.chunk_mtime,
            }),
        })
            .then(r => r.json().then(d => ({ status: r.status, body: d })))
            .then(({ status, body }) => {
                if (status !== 200 || !body.ok) {
                    showRemoveError(body.error || `HTTP ${status}`);
                    removeConfirm.disabled = false;
                    removeConfirm.textContent = REMOVE_BTN_LABEL;
                    return;
                }
                const orphans = body.orphaned_annotations || 0;
                closeRemoveModal();
                // The reload scrolls to its own sentence; the delayed restore in
                // closeSheet() would land after it and pull the page back.
                if (scrollAnchor) keyboardScrollY = null;
                closeSheet();
                loadAndRender(scrollAnchor).then(() => {
                    if (orphans > 0 && i.remove_orphans) {
                        // Lightweight surfacing — alert is acceptable here
                        // because orphaned annotations are rare and worth
                        // explicit attention.
                        alert(i.remove_orphans.replace('{n}', orphans));
                    }
                });
            })
            .catch(err => {
                showRemoveError((i.network_error || 'Network error: ') + err.message);
                removeConfirm.disabled = false;
                removeConfirm.textContent = REMOVE_BTN_LABEL;
            });
    });

    // --- Mark as reviewed button ---

    function addReviewButton() {
        const marker = document.createElement('div');
        marker.className = 'review-marker';

        const btn = document.createElement('button');
        btn.className = 'btn-reviewed';

        // Check current status
        fetch(`/api/reviewed/${projectId}/${chapter}`)
            .then(r => r.json())
            .then(data => {
                if (data.reviewed) {
                    btn.classList.add('is-reviewed');
                    btn.textContent = i.reviewed_check || 'Reviewed \u2713';
                } else {
                    btn.textContent = i.mark_reviewed || 'Mark as reviewed';
                }
            })
            .catch(() => {
                btn.textContent = i.mark_reviewed || 'Mark as reviewed';
            });

        btn.addEventListener('click', () => {
            const isReviewed = btn.classList.contains('is-reviewed');
            fetch(`/api/reviewed/${projectId}/${chapter}`, {
                method: isReviewed ? 'DELETE' : 'POST',
            })
                .then(r => r.json())
                .then(() => {
                    if (isReviewed) {
                        btn.classList.remove('is-reviewed');
                        btn.textContent = i.mark_reviewed || 'Mark as reviewed';
                    } else {
                        btn.classList.add('is-reviewed');
                        btn.textContent = i.reviewed_check || 'Reviewed \u2713';
                    }
                })
                .catch(err => alert((i.error_prefix || 'Error: ') + err.message));
        });

        marker.appendChild(btn);
        content.appendChild(marker);
    }

    // ========================================================================
    // Retranslate flow (Phase 2)
    // ========================================================================

    const retransBtn = document.getElementById('sheet-retranslate');
    const retransModal = document.getElementById('retranslate-modal');
    const retransAlign = document.getElementById('retranslate-alignment');
    const retransSource = document.getElementById('retranslate-source');
    const retransCurrent = document.getElementById('retranslate-current');
    const retransModelSel = document.getElementById('retranslate-model');
    const retransRun = document.getElementById('retranslate-run');
    const retransStatus = document.getElementById('retranslate-status');
    const retransNewRow = document.getElementById('retranslate-new-row');
    const retransNew = document.getElementById('retranslate-new');
    const retransCost = document.getElementById('retranslate-cost');
    const retransReset = document.getElementById('retranslate-reset');
    const retransError = document.getElementById('retranslate-error');
    const retransDiscard = document.getElementById('retranslate-discard');
    const retransReplace = document.getElementById('retranslate-replace');
    const retransConfirmOverlay = document.getElementById('retranslate-confirm-overlay');
    const retransConfirmTitle = document.getElementById('retranslate-confirm-title');
    const retransConfirmWarn = document.getElementById('retranslate-confirm-warning');
    const retransConfirmYes = document.getElementById('retranslate-confirm-yes');
    const retransConfirmNo = document.getElementById('retranslate-confirm-no');
    const retransExpandPanel = document.getElementById('retranslate-expand-panel');
    const retransExpandBeforeRow = document.getElementById('retranslate-expand-before-row');
    const retransExpandAfterRow = document.getElementById('retranslate-expand-after-row');
    const retransExpandBefore = document.getElementById('retranslate-expand-before');
    const retransExpandAfter = document.getElementById('retranslate-expand-after');
    const retransExpandBeforePreview = document.getElementById('retranslate-expand-before-preview');
    const retransExpandAfterPreview = document.getElementById('retranslate-expand-after-preview');
    const retransContextCount = document.getElementById('retranslate-context-count');

    let retransCtx = null;     // {row, llmOutput, originalCurrent, originalSource,
                               //  beforeRow, afterRow, beforeIncluded, afterIncluded,
                               //  panelOpen, userEditedSource}
    // An option's value is "provider::model": the same model id can sit under
    // two providers (an API and a headless CLI), and they are not the same call.
    const MODEL_KEY_SEP = '::';
    const modelKey = m => m.provider + MODEL_KEY_SEP + m.id;

    function selectedModel() {
        const key = (retransModelSel && retransModelSel.value) || '';
        const at = key.indexOf(MODEL_KEY_SEP);
        if (at < 0) return { provider: null, model: key || null };
        return { provider: key.slice(0, at), model: key.slice(at + MODEL_KEY_SEP.length) };
    }

    // Reloaded on every open: which local model is loaded changes between opens.
    function loadModels() {
        if (!retransModelSel) return Promise.resolve();
        return fetch('/api/llm/models')
            .then(r => r.json())
            .then(data => {
                const models = data.models || [];
                const current = retransModelSel.value;
                const stored = (window.localStorage && localStorage.getItem('retranslate.preferred_model')) || '';
                retransModelSel.innerHTML = '';
                models.forEach(m => {
                    const opt = document.createElement('option');
                    opt.value = modelKey(m);
                    let label = m.name + (m.is_default ? ' (default)' : '');
                    if (m.available === false) {
                        const why = i['retranslate_unavail_' + m.unavailable_reason] || m.unavailable_reason;
                        if (why) label += ' — ' + why;
                        opt.disabled = true;
                    }
                    opt.textContent = label;
                    retransModelSel.appendChild(opt);
                });
                const usable = models.filter(m => m.available !== false);
                // What this modal already had, then the stored preference (a
                // bare model id from before providers were part of the key
                // still matches), then the default, then anything usable.
                const pick = usable.find(m => modelKey(m) === current)
                    || usable.find(m => modelKey(m) === stored || m.id === stored)
                    || usable.find(m => m.is_default)
                    || usable[0];
                if (pick) retransModelSel.value = modelKey(pick);
            })
            .catch(() => { /* leave as is; user will see no options */ });
    }

    function findRowByEsIdx(idx) {
        if (!alignmentData) return null;
        return (alignmentData.alignments || []).find(a =>
            a.type !== 'image' && typeof a.es_idx === 'number' && a.es_idx === idx
        );
    }

    // Walk the alignment array by position (skipping image rows) to find the
    // nearest non-empty English-bearing neighbors. Required because intermediate
    // es_idx values inside an N:1 group are not exposed as separate rows.
    function findArrayNeighbors(targetRow) {
        const arr = (alignmentData && alignmentData.alignments) || [];
        const i = arr.indexOf(targetRow);
        if (i < 0) return { before: null, after: null };
        const walk = (start, step) => {
            for (let j = start; j >= 0 && j < arr.length; j += step) {
                const r = arr[j];
                if (r && r.type !== 'image' && r.en) return r;
            }
            return null;
        };
        return { before: walk(i - 1, -1), after: walk(i + 1, +1) };
    }

    function rebuildSourceFromExpansion() {
        if (!retransCtx) return;
        const parts = [];
        if (retransCtx.beforeIncluded && retransCtx.beforeRow && retransCtx.beforeRow.en) {
            parts.push(retransCtx.beforeRow.en);
        }
        parts.push(retransCtx.originalSource);
        if (retransCtx.afterIncluded && retransCtx.afterRow && retransCtx.afterRow.en) {
            parts.push(retransCtx.afterRow.en);
        }
        retransSource.value = parts.join(' ');
        retransCtx.userEditedSource = false;
    }

    function buildContextText() {
        if (!retransContextCount || !retransCtx || !retransCtx.row) return '';
        const raw = parseInt(retransContextCount.value, 10);
        const n = Math.max(0, Math.min(5, isNaN(raw) ? 0 : raw));
        if (!n) return '';
        const arr = (alignmentData && alignmentData.alignments) || [];

        const sourceRows = new Set([retransCtx.row]);
        if (retransCtx.beforeIncluded && retransCtx.beforeRow) sourceRows.add(retransCtx.beforeRow);
        if (retransCtx.afterIncluded && retransCtx.afterRow) sourceRows.add(retransCtx.afterRow);

        const positions = [];
        sourceRows.forEach(r => {
            const p = arr.indexOf(r);
            if (p >= 0) positions.push(p);
        });
        if (!positions.length) return '';
        const minPos = Math.min.apply(null, positions);
        const maxPos = Math.max.apply(null, positions);

        const collect = (start, step, count) => {
            const out = [];
            let pos = start;
            while (out.length < count && pos >= 0 && pos < arr.length) {
                const r = arr[pos];
                if (r && r.type !== 'image' && r.en) out.push(r.en);
                pos += step;
            }
            return out;
        };
        const before = collect(minPos - 1, -1, n).reverse();
        const after = collect(maxPos + 1, +1, n);

        const sections = [];
        if (before.length) sections.push('Before:\n' + before.join(' '));
        if (after.length) sections.push('After:\n' + after.join(' '));
        return sections.join('\n\n');
    }

    function previewSnippet(text) {
        const s = (text || '').trim().replace(/\s+/g, ' ');
        return s.length > 80 ? s.slice(0, 80) + '…' : s;
    }

    function showRetransError(msg) {
        if (!retransError) return;
        if (msg) {
            retransError.textContent = msg;
            retransError.style.display = 'block';
        } else {
            retransError.textContent = '';
            retransError.style.display = 'none';
        }
    }

    function setRetransStatus(msg) {
        if (retransStatus) retransStatus.textContent = msg || '';
    }

    function openRetransModal() {
        if (activeIdx === null || activeIdx === undefined) return;
        const row = findRowByEsIdx(activeIdx);
        if (!row || !row.chunk_id) return;

        const { before, after } = findArrayNeighbors(row);

        retransCtx = {
            row,
            llmOutput: null,
            originalCurrent: row.text_in_chunk || row.es || '',
            originalSource: row.en || '',
            beforeRow: before,
            afterRow: after,
            beforeIncluded: false,
            afterIncluded: false,
            panelOpen: false,
            userEditedSource: false,
        };

        retransSource.value = retransCtx.originalSource;
        retransCurrent.value = retransCtx.originalCurrent;
        retransNew.value = '';
        retransNewRow.style.display = 'none';
        retransCost.textContent = '';
        retransReplace.disabled = true;
        showRetransError('');
        setRetransStatus('');

        // Expansion panel — show one or both neighbor rows when available
        if (retransExpandPanel) retransExpandPanel.style.display = 'none';
        if (retransExpandBefore) retransExpandBefore.checked = false;
        if (retransExpandAfter) retransExpandAfter.checked = false;
        if (retransExpandBeforeRow) {
            if (before && before.en) {
                retransExpandBeforeRow.style.display = 'flex';
                if (retransExpandBeforePreview) retransExpandBeforePreview.textContent = previewSnippet(before.en);
            } else {
                retransExpandBeforeRow.style.display = 'none';
            }
        }
        if (retransExpandAfterRow) {
            if (after && after.en) {
                retransExpandAfterRow.style.display = 'flex';
                if (retransExpandAfterPreview) retransExpandAfterPreview.textContent = previewSnippet(after.en);
            } else {
                retransExpandAfterRow.style.display = 'none';
            }
        }

        // Restore context count from localStorage (clamped to [0, 5])
        if (retransContextCount) {
            let stored = 1;
            try {
                const v = window.localStorage && localStorage.getItem('retranslate.context_count');
                if (v !== null && v !== undefined) {
                    const n = parseInt(v, 10);
                    if (!isNaN(n)) stored = Math.max(0, Math.min(5, n));
                }
            } catch (e) { /* ignore */ }
            retransContextCount.value = String(stored);
        }

        // Alignment badge — always interactive (clickable button) so user can
        // expand source on either high- or low-confidence rows.
        const sim = (typeof row.similarity === 'number') ? row.similarity.toFixed(2) : '—';
        const conf = row.confidence || 'high';
        const tmpl = (conf === 'low')
            ? (i.retranslate_alignment_low || 'alignment: {sim} low')
            : (i.retranslate_alignment_high || 'alignment: {sim} high');
        if (retransAlign) {
            retransAlign.textContent = (tmpl || '').replace('{sim}', sim);
            retransAlign.className = 'retranslate-alignment-badge ' + (conf === 'low' ? 'is-low' : 'is-high');
            retransAlign.setAttribute('role', 'button');
            retransAlign.setAttribute('tabindex', '0');
            retransAlign.setAttribute('aria-expanded', 'false');
        }

        retransModal.style.display = 'flex';
        // Run waits for the picker: with no option selected the request names
        // no model, and the server would answer with the metered API default.
        const ctx = retransCtx;
        if (retransRun) retransRun.disabled = true;
        loadModels().then(() => {
            if (retransCtx !== ctx || !retransRun) return;
            retransRun.disabled = !!retransModelSel && !retransModelSel.value;
        });
    }

    function closeRetransModal() {
        retransModal.style.display = 'none';
        if (retransConfirmOverlay) retransConfirmOverlay.style.display = 'none';
        if (retransExpandPanel) retransExpandPanel.style.display = 'none';
        if (retransExpandBefore) retransExpandBefore.checked = false;
        if (retransExpandAfter) retransExpandAfter.checked = false;
        if (retransAlign) retransAlign.setAttribute('aria-expanded', 'false');
        retransCtx = null;
        showRetransError('');
        setRetransStatus('');
    }

    function toggleExpandPanel() {
        if (!retransExpandPanel || !retransCtx) return;
        const opening = retransExpandPanel.style.display === 'none';
        retransExpandPanel.style.display = opening ? 'flex' : 'none';
        retransCtx.panelOpen = opening;
        if (retransAlign) retransAlign.setAttribute('aria-expanded', opening ? 'true' : 'false');
    }

    if (retransBtn) retransBtn.addEventListener('click', openRetransModal);
    if (retransDiscard) retransDiscard.addEventListener('click', closeRetransModal);
    if (retransModal) retransModal.addEventListener('click', e => {
        if (e.target === retransModal) closeRetransModal();
    });
    document.addEventListener('keydown', e => {
        if (e.key === 'Escape' && retransModal && retransModal.style.display === 'flex') {
            closeRetransModal();
        }
    });

    if (retransAlign) {
        retransAlign.addEventListener('click', toggleExpandPanel);
        retransAlign.addEventListener('keydown', e => {
            if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                toggleExpandPanel();
            }
        });
    }
    if (retransExpandBefore) retransExpandBefore.addEventListener('change', () => {
        if (!retransCtx) return;
        retransCtx.beforeIncluded = !!retransExpandBefore.checked;
        rebuildSourceFromExpansion();
    });
    if (retransExpandAfter) retransExpandAfter.addEventListener('change', () => {
        if (!retransCtx) return;
        retransCtx.afterIncluded = !!retransExpandAfter.checked;
        rebuildSourceFromExpansion();
    });
    if (retransSource) retransSource.addEventListener('input', () => {
        if (retransCtx) retransCtx.userEditedSource = true;
    });
    if (retransContextCount) {
        const normalizeContextCount = () => {
            const raw = parseInt(retransContextCount.value, 10);
            const n = Math.max(0, Math.min(5, isNaN(raw) ? 1 : raw));
            if (String(n) !== retransContextCount.value) retransContextCount.value = String(n);
            try {
                if (window.localStorage) localStorage.setItem('retranslate.context_count', String(n));
            } catch (e) { /* ignore */ }
        };
        const persistContextCount = () => {
            const raw = parseInt(retransContextCount.value, 10);
            if (isNaN(raw)) return;
            if (raw < 0 || raw > 5) return;
            try {
                if (window.localStorage) localStorage.setItem('retranslate.context_count', String(raw));
            } catch (e) { /* ignore */ }
        };
        retransContextCount.addEventListener('change', normalizeContextCount);
        retransContextCount.addEventListener('blur', normalizeContextCount);
        retransContextCount.addEventListener('input', persistContextCount);
    }

    if (retransRun) retransRun.addEventListener('click', () => {
        if (!retransCtx || !retransCtx.row) return;
        const source = (retransSource.value || '').trim();
        if (!source) {
            showRetransError(i.retranslate_empty_source || 'Source text cannot be empty.');
            return;
        }
        const { provider, model } = selectedModel();
        // A slow call can outlive its modal. Its answer belongs to this
        // sentence only, so it is dropped once another one (or none) is open.
        const ctx = retransCtx;
        showRetransError('');
        setRetransStatus(i.retranslate_working || 'Calling LLM…');
        retransRun.disabled = true;

        if (model && window.localStorage) {
            try { localStorage.setItem('retranslate.preferred_model', retransModelSel.value); } catch (e) { /* ignore */ }
        }

        fetch('/api/sentence/retranslate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                project_id: projectId,
                chapter_id: chapter,
                chunk_id: retransCtx.row.chunk_id,
                es_idx: retransCtx.row.es_idx,
                source_text: source,
                model: model,
                provider: provider,
                context_text: buildContextText(),
                expected_chunk_mtime: retransCtx.row.chunk_mtime,
            }),
        })
            .then(r => r.json().then(d => ({ status: r.status, body: d })))
            .then(({ status, body }) => {
                if (retransCtx !== ctx) return;
                retransRun.disabled = false;
                setRetransStatus('');
                if (status !== 200 || !body.ok) {
                    showRetransError(body.error || `HTTP ${status}`);
                    return;
                }
                retransCtx.llmOutput = body.new_translation;
                retransNew.value = body.new_translation;
                // The row is a flex column; 'block' put the textarea beside its label.
                retransNewRow.style.display = 'flex';
                // A subscription CLI and the local server have no price to show.
                const tmpl = body.mechanism === 'headless'
                    ? (i.retranslate_cost_headless || '{model} · {pin}→{pout} tokens · subscription')
                    : body.mechanism === 'local'
                        ? (i.retranslate_cost_local || '{model} · {pin}→{pout} tokens · local')
                        : (i.retranslate_cost || '{model} · {pin}→{pout} tokens · ${cost}');
                retransCost.textContent = tmpl
                    .replace('{model}', body.model)
                    .replace('{pin}', body.prompt_tokens)
                    .replace('{pout}', body.completion_tokens)
                    .replace('{cost}', body.cost_usd.toFixed(4));
                retransReplace.disabled = false;
            })
            .catch(err => {
                if (retransCtx !== ctx) return;
                retransRun.disabled = false;
                setRetransStatus('');
                showRetransError((i.network_error || 'Network error: ') + err.message);
            });
    });

    if (retransReset) retransReset.addEventListener('click', () => {
        if (retransCtx && retransCtx.llmOutput !== null) {
            retransNew.value = retransCtx.llmOutput;
            showRetransError('');
        }
    });

    function showRetransConfirm() {
        if (!retransCtx || !retransCtx.row) return;
        const newText = (retransNew.value || '').trim();
        if (!newText) {
            showRetransError(i.retranslate_empty_new || 'New translation cannot be empty.');
            return;
        }
        if (retransConfirmTitle) retransConfirmTitle.textContent = i.retranslate_confirm_title || 'Replace this translation?';
        if (retransConfirmWarn) retransConfirmWarn.textContent = i.retranslate_confirm_warning || '';
        if (retransConfirmYes) retransConfirmYes.textContent = i.retranslate_confirm_yes || 'Yes, replace';
        if (retransConfirmNo) retransConfirmNo.textContent = i.retranslate_confirm_no || 'Cancel';
        if (retransConfirmOverlay) retransConfirmOverlay.style.display = 'flex';
    }

    if (retransReplace) retransReplace.addEventListener('click', showRetransConfirm);
    if (retransConfirmNo) retransConfirmNo.addEventListener('click', () => {
        if (retransConfirmOverlay) retransConfirmOverlay.style.display = 'none';
    });

    if (retransConfirmYes) retransConfirmYes.addEventListener('click', () => {
        if (!retransCtx || !retransCtx.row) return;
        const currentText = retransCurrent.value || '';
        const newText = (retransNew.value || '').trim();
        if (!currentText || !newText) return;
        if (retransConfirmOverlay) retransConfirmOverlay.style.display = 'none';

        // Capture scroll anchor (mirrors remove-text)
        let scrollAnchor = null;
        if (alignmentData) {
            const prev = (alignmentData.alignments || [])
                .filter(a => a.type !== 'image' && typeof a.es_idx === 'number' && a.es_idx < activeIdx)
                .pop();
            if (prev && typeof prev.es === 'string') {
                scrollAnchor = prev.es.slice(0, 30);
            }
        }

        retransReplace.disabled = true;
        setRetransStatus(i.retranslate_replacing || 'Replacing and re-aligning…');
        showRetransError('');

        fetch('/api/sentence/replace', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                project_id: projectId,
                chapter_id: chapter,
                chunk_id: retransCtx.row.chunk_id,
                es_idx: retransCtx.row.es_idx,
                current_translation: currentText,
                new_translation: newText,
                expected_chunk_mtime: retransCtx.row.chunk_mtime,
                chunk_offset_start: currentText === retransCtx.originalCurrent ? retransCtx.row.chunk_offset_start : undefined,
                chunk_offset_end: currentText === retransCtx.originalCurrent ? retransCtx.row.chunk_offset_end : undefined,
            }),
        })
            .then(r => r.json().then(d => ({ status: r.status, body: d })))
            .then(({ status, body }) => {
                if (status !== 200 || !body.ok) {
                    let msg = body.error || `HTTP ${status}`;
                    if (status === 422 && i.retranslate_no_match) msg = i.retranslate_no_match;
                    showRetransError(msg);
                    setRetransStatus('');
                    retransReplace.disabled = false;
                    return;
                }
                const wasBookmarked = !!(retransCtx && retransCtx.row) &&
                    retransCtx.row.es_idx === bookmarkIdx;
                closeRetransModal();
                // The reload scrolls to its own sentence; the delayed restore in
                // closeSheet() would land after it and pull the page back.
                if (scrollAnchor) keyboardScrollY = null;
                closeSheet();
                // The reload brings the warning back on whichever sentence the
                // realign left the flagged text in.
                const reloaded = loadAndRender(scrollAnchor);
                // The bookmark finds its sentence by its opening words, and
                // those are new. Nothing before the sentence moved, so its
                // number still names it: the reload lands on it, and the new
                // wording is sent from there.
                if (wasBookmarked) {
                    reloaded.then(() => {
                        if (bookmarkIdx === null || !alignmentData) return;
                        const row = alignmentData.alignments.find(a => a && a.es_idx === bookmarkIdx);
                        if (row) setBookmark(row, true);
                    });
                }
                toastSaveCheck(body.check);
                watchSaveCheckJob(body.check_job, body.check, reloaded);
            })
            .catch(err => {
                showRetransError((i.network_error || 'Network error: ') + err.message);
                setRetransStatus('');
                retransReplace.disabled = false;
            });
    });

    // A favorite is optimistic on the button, and the records have to move with
    // it. The sheet rebuilds its cards from `annotationsMap` / `reviewMap` on
    // every open, reading `favorite` off the row, so a mark stamped only on the
    // DOM comes back unlit the next time that sentence is opened -- and the tap
    // after that re-sends `favorite: true` instead of turning the mark off,
    // which is what a favorites.jsonl with two identical `true` records is.
    // Both maps are walked rather than the open sentence's rows alone: one
    // finding can sit under several es_idx and those rows share a fav_id, the
    // same reason the sheet's `setFavAll` moves them together.
    function stampFavorite(favId, on) {
        // A row with no fav_id has nothing to match -- a note created offline
        // has none until a reload names it -- and `undefined === undefined`
        // would otherwise stamp every one of them.
        if (!favId) return;
        for (const map of [annotationsMap, reviewMap]) {
            for (const idx of Object.keys(map)) {
                for (const rec of (map[idx] || [])) {
                    if (rec.fav_id === favId) rec.favorite = on;
                }
            }
        }
    }

    // ── ReaderCore: the seam the v2 skin drives ────────────────────────────────
    // Only the v2 layout needs this; it reuses this module's data + endpoints so
    // there is a single source of truth for persistence, modals, and re-render.
    if (V2) {
        window.ReaderCore = {
            // Persist an edit to the active sentence (reuses the correction flow,
            // which updates the sentence, shows the realign nudge, and closes).
            // `fix` is the finding this Save is fixing, from `fixContext`; the
            // Save marks it real when it lands. Absent for a plain edit.
            saveCorrection(text, fix) {
                if (activeIdx === null) return;
                sheetTextarea.value = text;
                pendingFix = fix || null;
                btnSave.click();
            },
            // The fix a finding's button would open on this sentence: whether
            // it is an Apply or an Edit, and the text the box should hold.
            fixContext(finding, es) { return fixContext(finding, es); },
            buildFixNote(finding, es) { return buildFixNote(finding, es); },
            // Persist an annotation for the active sentence. A sub_id edits that
            // annotation; its absence creates a new one (several may coexist).
            saveAnnotation(type, content, subId) {
                doSaveAnnotation(type, (content || '').trim(), subId);
            },
            deleteAnnotation(subId) {
                doRemoveAnnotation(activeIdx, subId != null ? subId : activeRepSubId);
            },
            // Record reviewer feedback on a finding (drops it + siblings, repaints).
            submitFeedback(esIdx, finding, feedbackType) {
                submitFeedback(esIdx, finding, feedbackType, null);
            },
            // Book-wide ignore for the finding's term. `canIgnore`/`ignoreLabel`
            // are exposed too so the v2 sheet decides whether to draw the
            // control from the same rule this file applies.
            ignoreTerm(esIdx, finding) {
                ignoreTerm(esIdx, finding, null);
            },
            canIgnore(finding) { return canIgnoreFinding(finding); },
            ignoreLabel(finding) { return ignoreLabel(finding); },
            ignoreTitle() { return i.review_ignore_title || ''; },
            // Mark an item to come back to, or unmark it. `favId` is composed
            // server-side and carried on the row, so the sheet never derives an
            // identity of its own -- this is the same id /recommendations uses.
            // `snapshot` is the card's own text, kept so the mark stays legible
            // once the note is deleted or a judge rewords the finding; the
            // chapter is stamped here because only this file knows it.
            // `onReject` puts the heart back when the server refuses; the row
            // it was read from is put back with it, by `stampFavorite`.
            setFavorite(favId, on, snapshot, onReject) {
                const url = `/api/project/${projectId}/recommendations/favorite`;
                const payload = { id: favId, favorite: !!on };
                if (on && snapshot) {
                    payload.snapshot = Object.assign({ chapter_id: chapter }, snapshot);
                }
                stampFavorite(favId, !!on);
                fetch(url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
                })
                    .then(r => {
                        // A refusal is not something to retry: the id or the
                        // flag was wrong and the queue would drop it silently
                        // later anyway. Put the heart back rather than let it
                        // claim a mark the server never took.
                        if (!r.ok) {
                            stampFavorite(favId, !on);
                            if (onReject) onReject();
                            showToast((i.v2 || {}).fav_failed || 'Could not save');
                        }
                    })
                    .catch(() => {
                        // Offline: keep the heart lit and let the queue land it,
                        // the way every other write in this file does.
                        try {
                            enqueue(url, 'POST', payload);
                        } catch (e) { /* localStorage full — queue unavailable */ }
                    });
            },
            // Put the book's bookmark on the active sentence, or take it off.
            // A refusal is reported back through ReaderSheetV2.setBookmarked.
            toggleBookmark(on) {
                if (activeIdx === null || !alignmentData) return;
                const alignment = alignmentData.alignments.find(a => a.es_idx === activeIdx);
                if (alignment) setBookmark(alignment, !!on);
            },
            // Chunk-level actions open the shared modals via the hidden classic
            // controls, so the whole retranslate / remove / boundary flow is reused.
            retranslate() { if (retransBtn) retransBtn.click(); },
            removeText() { if (removeBtn) removeBtn.click(); },
            editBoundaries() { if (sheetEditChunk) sheetEditChunk.click(); },
            close() { closeSheet(); },
        };
    }
})();
