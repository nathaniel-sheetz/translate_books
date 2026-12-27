/* Image board, New images tab: the "Pictures from scans" workspace.
 *
 * image_board.js draws the tab and calls ScansWorkspace.mount(board, counts)
 * each time it draws it. This file keeps one node for the workspace and moves
 * it back in, so a redraw of the tab never loses what you are typing. Its own
 * state comes from /api/project/<id>/image-pass/scans; every action posts there
 * and the reply is the workspace rebuilt. Figure cards save through the figures
 * routes, one card at a time, as the old figures board did.
 *
 * Nothing here changes the book: a pick, a scan left out and a hand box go to
 * scans.json, captions, places and approvals to figures.json.
 */
(function () {
    'use strict';

    var IB = null;
    var S = {};
    var api = '';
    var figApi = '';
    var root = null;
    var data = null;
    var lastCounts = '';
    var inFlight = 0;
    var editor = null;           /* {plate, source, box, rotate} while the box editor is open */
    var paragraphCache = {};
    var scrolled = false;
    var STEP_IDS = ['sources', 'plates', 'cuts', 'place', 'book'];
    var ROTATIONS = ['none', 'cw', 'ccw', '180'];

    function fill(text, values) {
        return String(text || '').replace(/\{(\w+)\}/g, function (whole, key) {
            if (!(key in values)) return whole;
            return values[key] == null ? '' : values[key];
        });
    }

    function el(tag, cls, text) {
        var node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text != null) node.textContent = text;
        return node;
    }

    function button(cls, text) {
        var node = el('button', cls, text);
        node.type = 'button';
        return node;
    }

    function clip(s, n) {
        s = String(s || '');
        return s.length > n ? s.slice(0, n - 1) + '…' : s;
    }

    function plateOf(id) {
        return (data.plates || []).filter(function (p) { return p.plate === id; })[0] || null;
    }

    function cellOf(plate, source) {
        return plate.cells.filter(function (c) { return c.source === source; })[0] || null;
    }

    function plateName(plate) {
        return plate.caption ? clip(plate.caption, 90) : plate.plate;
    }

    function editing() {
        var active = document.activeElement;
        return !!root && !!active && root.contains(active) &&
            /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName);
    }

    /* ---- talking to the server ------------------------------------------ */

    function status(text, failed) {
        var node = root && root.querySelector('.ibs-save');
        if (!node) return;
        node.textContent = text || '';
        node.classList.toggle('ibs-bad', !!failed);
    }

    function load() {
        inFlight++;
        return fetch(api).then(function (response) {
            return response.json().then(function (body) {
                if (!response.ok) throw new Error(body.error || response.statusText);
                return body;
            });
        }).then(function (body) {
            data = body;
            render();
        }).catch(function (error) {
            if (!data) {
                root.textContent = '';
                root.appendChild(el('p', 'empty-state', fill(S.load_failed, { error: error.message })));
            }
        }).then(function () { inFlight--; });
    }

    function act(body, working) {
        inFlight++;
        status(working || S.saving);
        return fetch(api, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        }).then(function (response) {
            return response.json().then(function (reply) {
                if (!response.ok) throw new Error(reply.error || response.statusText);
                return reply;
            });
        }).then(function (reply) {
            data = reply;
            render();
            status(S.saved);
            return true;
        }).catch(function (error) {
            status(fill(S.save_failed, { error: error.message }), true);
            return false;
        }).then(function (ok) { inFlight--; return ok; });
    }

    /* After a figure card saves: the step titles follow, the cards are left alone. */
    function refreshSteps() {
        fetch(api).then(function (response) { return response.ok ? response.json() : null; })
            .then(function (body) {
                if (!body) return;
                data.steps = body.steps;
                data.waiting = body.waiting;
                body.steps.forEach(function (step) {
                    var block = root.querySelector('[data-step="' + step.id + '"]');
                    if (!block) return;
                    block.classList.toggle('ib-step-done', !!step.done);
                    var where = block.querySelector('.ib-step-state');
                    if (where) where.textContent = stepState(step);
                });
                renderHeadStatus();
            }).catch(function () { /* the next load catches up */ });
    }

    /* ---- pictures --------------------------------------------------------- */

    function lightboxPic(pic, caption) {
        return { url: pic.url, width: pic.width || null, height: pic.height || null, caption: caption };
    }

    function figure(pic, caption, onOpen, extraClass) {
        var fig = el('figure', 'ib-fig' + (extraClass ? ' ' + extraClass : ''));
        var open = button('ib-fig-btn');
        var img = el('img');
        img.src = pic.url;
        img.alt = caption;
        img.loading = 'lazy';
        open.appendChild(img);
        open.addEventListener('click', onOpen);
        fig.appendChild(open);
        return fig;
    }

    /* ---- the head and the step titles -------------------------------------- */

    function stepState(step) {
        return fill(S.step_states[step.id + '_' + step.state] || step.state, step.values || {});
    }

    function renderHeadStatus() {
        var node = root.querySelector('.ibs-status');
        if (!node) return;
        node.textContent = data.waiting ? fill(S.waiting, { n: data.waiting }) : '';
        node.hidden = !data.waiting;
    }

    function stepBlock(step, number) {
        var block = el('section', 'ib-step' + (step.done ? ' ib-step-done' : ''));
        block.dataset.step = step.id;
        var title = el('h4', 'ib-step-title');
        title.appendChild(el('span', 'ib-step-n', String(number)));
        title.appendChild(el('span', 'ib-step-name', S.steps[step.id] || step.id));
        title.appendChild(el('span', 'ib-step-state', stepState(step)));
        block.appendChild(title);
        return block;
    }

    /* ---- 1. sources -------------------------------------------------------- */

    function sourceTitle(source) {
        var name = source.title || source.id;
        if (source.url) {
            var link = el('a', null, clip(name, 80));
            link.href = source.url;
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
            return link;
        }
        return el('span', null, clip(name, 80));
    }

    function sourceRow(source) {
        var row = el('div', 'ibs-source' + (source.usable ? '' : ' ibs-off'));
        var main = el('div', 'ibs-source-main');
        var name = el('div', 'ibs-source-name');
        name.appendChild(sourceTitle(source));
        main.appendChild(name);
        var meta = el('div', 'ib-meta');
        var commons = source.kind === 'commons';
        [source.id, source.year || source.date, source.holder,
         source.imagecount ? fill(commons ? S.pictures : S.pages, { n: source.imagecount }) : null,
         source.left_out ? fill(S.left_out, { n: source.left_out }) : null,
         source.plates ? fill(S.plates_from, { n: source.plates }) : null,
         source.path || null]
            .forEach(function (value) { if (value) meta.appendChild(el('span', null, String(value))); });
        main.appendChild(meta);
        if (source.skip) main.appendChild(el('div', 'ibs-why', source.skip));
        else if (!source.looked_at) main.appendChild(el('div', 'ibs-why', S.not_looked_at));
        row.appendChild(main);

        if (source.sheets.length) {
            var sheets = el('div', 'ibs-sheets');
            var pics = source.sheets.map(function (pic, i) {
                return lightboxPic(pic, fill(S.sheet_caption, { id: source.id, n: i + 1 }));
            });
            source.sheets.forEach(function (pic, i) {
                var open = button('ibs-sheet-btn', fill(S.sheet, { n: i + 1 }));
                open.addEventListener('click', function () { IB.openPictures(pics, i); });
                sheets.appendChild(open);
            });
            row.appendChild(sheets);
        }
        if (source.in_use || source.dropped) {
            var toggle = button('ib-pick-btn', source.dropped ? S.use_again : S.drop);
            toggle.title = source.dropped ? S.use_again_hint : S.drop_hint;
            toggle.addEventListener('click', function () {
                act({ action: 'drop', source: source.id, dropped: !source.dropped });
            });
            row.appendChild(toggle);
        }
        return row;
    }

    function sourcesStep(block) {
        block.appendChild(el('p', 'ib-hint', fill(S.pd_rule, { year: data.pd_cutoff })));
        var used = data.sources.filter(function (s) { return s.in_use || s.dropped; });
        var rest = data.sources.filter(function (s) { return !(s.in_use || s.dropped); });
        var list = el('div', 'ibs-sources');
        used.forEach(function (source) { list.appendChild(sourceRow(source)); });
        block.appendChild(list);
        if (rest.length) {
            var more = el('details', 'ib-more');
            more.appendChild(el('summary', null, fill(S.more_sources, {
                n: rest.length,
                usable: rest.filter(function (s) { return s.usable; }).length
            })));
            var others = el('div', 'ibs-sources');
            rest.forEach(function (source) { others.appendChild(sourceRow(source)); });
            more.appendChild(others);
            block.appendChild(more);
        }
        block.appendChild(el('p', 'ib-hint', S.add_local_hint));
    }

    /* ---- 2. plates: one row per plate, one cell per scan -------------------- */

    function qualityLine(cell) {
        var q = cell.quality || {};
        var parts = [];
        if (cell.full_size) parts.push(cell.full_size[0] + '×' + cell.full_size[1]);
        if (q.noise != null) parts.push(fill(S.grain, { n: Number(q.noise).toFixed(1) }));
        if (q.yellow != null) parts.push(fill(S.yellow, { n: Math.round(q.yellow) }));
        return parts.join(' · ');
    }

    function platesStep(block) {
        if (!data.plates.length) {
            block.appendChild(el('p', 'ib-hint', S.no_plates));
            return;
        }
        block.appendChild(el('p', 'ib-hint', S.plates_hint));
        data.plates.forEach(function (plate) {
            var row = el('div', 'ibs-plate');
            row.dataset.plate = plate.plate;
            var head = el('div', 'ibs-plate-head');
            head.appendChild(el('strong', null, plateName(plate)));
            var meta = el('span', 'ib-meta');
            meta.appendChild(el('span', null, plate.plate));
            if (plate.facing_page) {
                meta.appendChild(el('span', null, plate.facing_page === 'frontispiece'
                    ? S.frontispiece : fill(S.facing, { page: plate.facing_page })));
            }
            meta.appendChild(el('span', null, plate.pick_by === 'user' ? S.picked_by_you : S.picked_by_rank));
            head.appendChild(meta);
            if (plate.replaces) head.appendChild(el('span', 'ib-tag ib-tag-flag', fill(S.replaces, { image: plate.replaces })));
            row.appendChild(head);

            var cut = plate.cells.filter(function (c) { return c.cut; });
            var pics = cut.map(function (c) {
                return lightboxPic(c.cut, plateName(plate) + ' — ' + c.source + ' · ' + qualityLine(c));
            });
            var strip = el('div', 'ib-strip');
            plate.cells.forEach(function (cell) {
                var wrap;
                if (cell.cut) {
                    var at = cut.indexOf(cell);
                    wrap = figure(cell.cut, plateName(plate) + ' — ' + cell.source,
                                  function () { IB.openPictures(pics, at); },
                                  'ibs-cell' + (cell.dropped ? ' ibs-off' : '') +
                                  (plate.pick === cell.source ? ' ibs-picked' : ''));
                } else {
                    wrap = el('figure', 'ib-fig ibs-cell ibs-off');
                    wrap.appendChild(el('p', 'ib-tile-empty', S.not_cut));
                }
                var cap = el('figcaption');
                cap.appendChild(el('span', 'ib-fig-name', cell.source));
                cap.appendChild(el('span', null, fill(S.leaf, { n: cell.leaf })));
                if (cell.rank) cap.appendChild(el('span', null, fill(S.rank, { n: cell.rank })));
                if (cell.cut) cap.appendChild(el('span', null, qualityLine(cell)));
                if (cell.likeness != null && cell.likeness < 0.8 && !cell.dropped) {
                    cap.appendChild(el('span', 'ib-tag ib-tag-flag', S.unlike));
                }
                wrap.appendChild(cap);
                if (cell.cut && !cell.dropped) {
                    var on = plate.pick === cell.source;
                    var pick = button('ib-pick-btn', on ? S.picked : S.pick);
                    pick.setAttribute('aria-pressed', on ? 'true' : 'false');
                    if (!on) {
                        pick.addEventListener('click', function () {
                            act({ action: 'pick', plate: plate.plate, source: cell.source });
                        });
                    }
                    wrap.appendChild(pick);
                }
                strip.appendChild(wrap);
            });
            row.appendChild(strip);
            block.appendChild(row);
        });
    }

    /* ---- 3. cuts: the picked cut over its page, and the box editor --------- */

    function cutsStep(block) {
        var picked = data.plates.filter(function (p) { return p.pick && cellOf(p, p.pick) && cellOf(p, p.pick).cut; });
        if (!picked.length) {
            block.appendChild(el('p', 'ib-hint', S.no_cuts));
            return;
        }
        block.appendChild(el('p', 'ib-hint', S.cuts_hint));
        picked.forEach(function (plate) {
            var cell = cellOf(plate, plate.pick);
            var row = el('div', 'ibs-plate');
            row.dataset.plate = plate.plate;
            var head = el('div', 'ibs-plate-head');
            head.appendChild(el('strong', null, plateName(plate)));
            var meta = el('span', 'ib-meta');
            meta.appendChild(el('span', null, cell.source));
            meta.appendChild(el('span', null, cell.box_from === 'hand' ? S.box_hand
                : cell.box_from === 'whole' ? S.box_whole : S.box_found));
            if (cell.rotate !== 'none') meta.appendChild(el('span', null, S.rotations[cell.rotate]));
            if (cell.book_size) {
                meta.appendChild(el('span', null, fill(S.book_size, {
                    w: cell.book_size[0], h: cell.book_size[1], kb: cell.kb
                })));
            }
            head.appendChild(meta);
            row.appendChild(head);

            if (editor && editor.plate === plate.plate) {
                row.appendChild(boxEditor(plate, cell));
            } else {
                var pics = [];
                if (cell.preview) pics.push(lightboxPic(cell.preview, plateName(plate) + ' — ' + S.on_page));
                pics.push(lightboxPic(cell.cut, plateName(plate) + ' — ' + S.the_cut));
                var strip = el('div', 'ib-strip');
                pics.forEach(function (pic, i) {
                    var fig = figure(pic, pic.caption, function () { IB.openPictures(pics, i); },
                                     'ibs-cutfig');
                    var cap = el('figcaption');
                    cap.appendChild(el('span', 'ib-fig-name', i === 0 && cell.preview ? S.on_page : S.the_cut));
                    fig.appendChild(cap);
                    strip.appendChild(fig);
                });
                row.appendChild(strip);
                var tools = el('div', 'ib-pick');
                if (cell.page) {
                    var adjust = button('ib-pick-btn', S.adjust);
                    adjust.addEventListener('click', function () {
                        editor = { plate: plate.plate, source: cell.source,
                                   box: (cell.snapped || cell.hand_box || [0, 0, 10, 10]).slice(),
                                   rotate: cell.rotate };
                        render();
                    });
                    tools.appendChild(adjust);
                } else {
                    tools.appendChild(el('span', 'ib-hint', S.no_page));
                }
                row.appendChild(tools);
            }
            block.appendChild(row);
        });
    }

    function boxEditor(plate, cell) {
        var wrap = el('div', 'ibs-editor');
        var stage = el('div', 'ibs-editor-stage');
        var img = el('img');
        img.src = cell.page.url;
        img.alt = plateName(plate);
        img.draggable = false;
        stage.appendChild(img);
        var rect = el('div', 'ibs-box');
        ['nw', 'ne', 'sw', 'se'].forEach(function (corner) {
            var handle = el('span', 'ibs-handle ibs-' + corner);
            handle.dataset.corner = corner;
            rect.appendChild(handle);
        });
        stage.appendChild(rect);
        wrap.appendChild(stage);

        var W = cell.page_size[0];
        var H = cell.page_size[1];
        function scale() { return img.clientWidth / W; }
        function draw() {
            /* A page that finishes loading after the editor closed. */
            if (!editor || !rect.isConnected) return;
            var k = scale();
            var b = editor.box;
            rect.style.left = (b[0] * k) + 'px';
            rect.style.top = (b[1] * k) + 'px';
            rect.style.width = ((b[2] - b[0]) * k) + 'px';
            rect.style.height = ((b[3] - b[1]) * k) + 'px';
            size.textContent = fill(S.box_size, { w: b[2] - b[0], h: b[3] - b[1] });
        }
        img.addEventListener('load', draw);

        var drag = null;
        rect.addEventListener('pointerdown', function (event) {
            event.preventDefault();
            rect.setPointerCapture(event.pointerId);
            drag = { corner: event.target.dataset.corner || 'move', x: event.clientX, y: event.clientY,
                     box: editor.box.slice() };
        });
        rect.addEventListener('pointermove', function (event) {
            if (!drag || !editor) return;
            var k = scale();
            var dx = Math.round((event.clientX - drag.x) / k);
            var dy = Math.round((event.clientY - drag.y) / k);
            var b = drag.box.slice();
            var min = 20;
            if (drag.corner === 'move') {
                dx = Math.max(-b[0], Math.min(W - b[2], dx));
                dy = Math.max(-b[1], Math.min(H - b[3], dy));
                b = [b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy];
            } else {
                if (drag.corner.indexOf('w') >= 0) b[0] = Math.max(0, Math.min(b[2] - min, b[0] + dx));
                if (drag.corner.indexOf('e') >= 0) b[2] = Math.min(W, Math.max(b[0] + min, b[2] + dx));
                if (drag.corner.indexOf('n') >= 0) b[1] = Math.max(0, Math.min(b[3] - min, b[1] + dy));
                if (drag.corner.indexOf('s') >= 0) b[3] = Math.min(H, Math.max(b[1] + min, b[3] + dy));
            }
            editor.box = b;
            draw();
        });
        function stop() { drag = null; }
        rect.addEventListener('pointerup', stop);
        rect.addEventListener('pointercancel', stop);

        var tools = el('div', 'ib-pick');
        var size = el('span', 'ib-hint');
        var turn = el('select', 'ibs-rotate');
        turn.setAttribute('aria-label', S.turn);
        ROTATIONS.forEach(function (r) {
            var option = new Option(S.rotations[r], r);
            option.selected = r === editor.rotate;
            turn.appendChild(option);
        });
        turn.addEventListener('change', function () { editor.rotate = turn.value; });
        var save = button('ib-pick-btn ibs-primary', S.cut_again);
        save.addEventListener('click', function () {
            var ask = { action: 'recut', plate: plate.plate, source: cell.source,
                        box: editor.box, rotate: editor.rotate };
            save.disabled = true;
            act(ask, S.cutting).then(function (ok) {
                if (ok) { editor = null; render(); } else save.disabled = false;
            });
        });
        var auto = button('ib-pick-btn', S.found_box);
        auto.title = S.found_box_hint;
        auto.addEventListener('click', function () {
            auto.disabled = true;
            act({ action: 'recut', plate: plate.plate, source: cell.source, box: null,
                  rotate: editor.rotate }, S.cutting).then(function (ok) {
                if (ok) { editor = null; render(); } else auto.disabled = false;
            });
        });
        var cancel = button('ib-pick-btn', S.cancel);
        cancel.addEventListener('click', function () { editor = null; render(); });
        tools.appendChild(el('label', 'ib-hint', S.turn));
        tools.appendChild(turn);
        tools.appendChild(save);
        tools.appendChild(auto);
        tools.appendChild(cancel);
        tools.appendChild(size);
        wrap.appendChild(tools);
        wrap.appendChild(el('p', 'ib-hint', S.editor_hint));
        /* Drawn now if the page is cached, else when it loads. */
        setTimeout(function () { if (img.complete && img.clientWidth) draw(); }, 0);
        return wrap;
    }

    /* ---- 4. place & caption: the figure cards --------------------------- */

    function paragraphsFor(chapter) {
        if (paragraphCache[chapter]) return Promise.resolve(paragraphCache[chapter]);
        return fetch(figApi + '/paragraphs?chapter=' + encodeURIComponent(chapter))
            .then(function (r) { return r.json().then(function (body) { return r.ok ? body.paragraphs : []; }); })
            .then(function (list) { paragraphCache[chapter] = list; return list; });
    }

    function saveFigure(fid, edit) {
        inFlight++;
        status(S.saving);
        return fetch(figApi + '/' + encodeURIComponent(fid), {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(edit)
        }).then(function (r) {
            return r.json().then(function (body) {
                if (!r.ok) throw new Error(body.error || r.status);
                return body;
            });
        }).then(function (row) {
            var i = data.figures.findIndex(function (f) { return f.id === fid; });
            row.picture_url = data.figures[i] ? data.figures[i].picture_url : null;
            if (i >= 0) data.figures[i] = row;
            var old = root.querySelector('[data-fid="' + CSS.escape(fid) + '"]');
            if (old) replaceCard(old, figureCard(row));
            status(S.saved);
            refreshSteps();
        }).catch(function (error) {
            status(fill(S.save_failed, { error: error.message }), true);
        }).then(function () { inFlight--; });
    }

    /* Rebuild a card without losing the field being typed in: one caption's
       save lands while you are already in the next. */
    function replaceCard(old, fresh) {
        var active = document.activeElement;
        var typing = active && old.contains(active) && active.matches('textarea, input[type=text]');
        if (!typing) { old.replaceWith(fresh); return; }
        var fields = Array.prototype.slice.call(old.querySelectorAll('textarea, input[type=text]'));
        var at = fields.indexOf(active);
        var typed = active.value;
        var start = active.selectionStart;
        var end = active.selectionEnd;
        old.replaceWith(fresh);
        var twin = fresh.querySelectorAll('textarea, input[type=text]')[at];
        if (!twin || twin.disabled) return;
        twin.focus();
        twin.value = typed;
        try { twin.setSelectionRange(start, end); } catch (e) { /* not a text field */ }
    }

    function labelled(text, control) {
        var wrap = el('div', 'ibs-field');
        wrap.appendChild(el('div', 'ibs-label', text));
        wrap.appendChild(control);
        return wrap;
    }

    function chapterSelect(f) {
        var sel = el('select', 'ibs-input');
        sel.setAttribute('aria-label', S.fig.chapter);
        sel.disabled = f.status === 'inserted';
        if (!data.chapters.some(function (c) { return c.chapter_id === f.chapter_id; })) {
            var blank = new Option('—', '', true, true);
            blank.disabled = true;
            sel.appendChild(blank);
        }
        data.chapters.forEach(function (c) {
            sel.appendChild(new Option(clip(c.heading, 70), c.chapter_id, false, c.chapter_id === f.chapter_id));
        });
        sel.addEventListener('change', function () {
            /* A new chapter needs a place in it: under its title for a picture that
               was under one, else after its first paragraph. */
            paragraphsFor(sel.value).then(function (paras) {
                var titled = f.anchor_en === '@heading' &&
                    paras.some(function (p) { return p.anchor === '@heading'; });
                saveFigure(f.id, {
                    chapter_id: sel.value,
                    anchor_en: titled ? '@heading' : paras.length ? paras[0].anchor : ''
                });
            });
        });
        return sel;
    }

    /* A paragraph by its opening words; the place under the title by name. */
    function placeName(anchor, text) {
        return anchor === '@heading' ? fill(S.fig.under_title, { title: clip(text, 80) }) : clip(text, 110);
    }

    function anchorSelect(f) {
        var now = f.anchor_en === '@heading'
            ? ((data.chapters.filter(function (c) { return c.chapter_id === f.chapter_id; })[0] || {}).heading || '')
            : f.anchor_en;
        var sel = el('select', 'ibs-input');
        sel.setAttribute('aria-label', S.fig.after);
        sel.disabled = f.status === 'inserted';
        sel.appendChild(new Option(placeName(f.anchor_en, now) || '—', f.anchor_en || ''));
        var filled = false;
        /* Filled on first focus: a chapter's paragraphs are fetched once. */
        sel.addEventListener('focus', function () {
            if (filled || !f.chapter_id) return;
            filled = true;
            paragraphsFor(f.chapter_id).then(function (paras) {
                sel.textContent = '';
                if (!paras.some(function (p) { return p.anchor === f.anchor_en; })) {
                    sel.appendChild(new Option(placeName(f.anchor_en, now) || '—', f.anchor_en || '', true, true));
                }
                paras.forEach(function (p) {
                    sel.appendChild(new Option(placeName(p.anchor, p.text), p.anchor, false, p.anchor === f.anchor_en));
                });
            });
        });
        sel.addEventListener('change', function () { saveFigure(f.id, { anchor_en: sel.value }); });
        return sel;
    }

    function figureCard(f) {
        var F = S.fig;
        var locked = f.status === 'inserted';
        var card = el('section', 'ibs-fig ibs-fig-' + (f.status || 'draft'));
        card.dataset.fid = f.id;

        var head = el('div', 'ibs-fig-head');
        var plate = plateOf(f.id);
        var name = plate ? plateName(plate) : (f.subject || f.id);
        head.appendChild(el('strong', null, name));
        if (name !== f.id) head.appendChild(el('span', 'ib-meta', f.id));
        if (f.facing_page) {
            head.appendChild(el('span', 'ib-meta', f.facing_page === 'frontispiece'
                ? S.frontispiece : fill(S.facing, { page: f.facing_page })));
        }
        var approve = el('label', 'ibs-approve');
        var box = el('input');
        box.type = 'checkbox';
        box.checked = f.status === 'approved' || locked;
        box.disabled = locked || (f.status !== 'approved' && (!!f.problem || !!f.missing_es));
        box.addEventListener('change', function () {
            saveFigure(f.id, { status: box.checked ? 'approved' : 'draft' });
        });
        approve.appendChild(box);
        approve.appendChild(document.createTextNode(' ' + (locked ? F.inserted
            : f.status === 'approved' ? F.approved : F.approve)));
        head.appendChild(approve);
        card.appendChild(head);

        var body = el('div', 'ibs-fig-body');
        var pic = { url: f.picture_url, caption: name };
        body.appendChild(figure(pic, pic.caption, function () { IB.openPictures([pic], 0); }));
        var fields = el('div', 'ibs-fig-fields');
        if (f.doubtful_en) fields.appendChild(el('p', 'ibs-warn', F.doubtful));
        if (f.missing_es && !locked) fields.appendChild(el('p', 'ibs-warn', F.missing_es));
        if (f.problem) fields.appendChild(el('p', 'ibs-warn', fill(F.problem, { why: f.problem })));

        var en = f.captions_en || [];
        var es = f.captions_es || [];
        en.forEach(function (text, i) {
            fields.appendChild(el('div', 'ibs-label', F.caption_en));
            fields.appendChild(el('p', 'ibs-en', text));
            var area = el('textarea', 'ibs-input ibs-es');
            area.rows = 3;
            area.setAttribute('aria-label', F.caption_es);
            area.disabled = locked;
            area.value = es[i] || '';
            area.addEventListener('change', function () {
                var all = Array.prototype.map.call(card.querySelectorAll('.ibs-es'), function (node) {
                    return node.value;
                });
                saveFigure(f.id, { captions_es: all });
            });
            fields.appendChild(labelled(F.caption_es, area));
        });
        var alt = el('input', 'ibs-input');
        alt.type = 'text';
        alt.value = f.alt_es || '';
        alt.placeholder = F.alt_es;
        alt.disabled = locked;
        alt.addEventListener('change', function () { saveFigure(f.id, { alt_es: alt.value }); });
        fields.appendChild(labelled(F.alt_es, alt));
        fields.appendChild(labelled(F.chapter, chapterSelect(f)));
        fields.appendChild(labelled(F.after, anchorSelect(f)));
        if (f.preview) {
            var preview = el('div', 'ibs-preview');
            preview.appendChild(el('div', 'ibs-label', F.lands_en));
            preview.appendChild(el('p', 'ibs-ctx', clip(f.preview.en_context, 260)));
            preview.appendChild(el('div', 'ibs-label', F.lands_es));
            preview.appendChild(el('p', 'ibs-ctx', clip(f.preview.es_context, 260)));
            fields.appendChild(preview);
        }
        body.appendChild(fields);
        card.appendChild(body);
        return card;
    }

    function placeStep(block) {
        var replacing = data.plates.filter(function (p) { return p.replaces; });
        replacing.forEach(function (plate) {
            var note = el('p', 'ibs-replace');
            note.appendChild(document.createTextNode(fill(S.replaces_note, { plate: plateName(plate) }) + ' '));
            var link = el('a', null, plate.replaces);
            link.href = '#type=existing&q=' + encodeURIComponent(plate.replaces);
            note.appendChild(link);
            note.appendChild(document.createTextNode(' ' + (plate.candidate
                ? fill(S.replaces_candidate, { n: plate.candidate.number })
                : S.replaces_no_candidate)));
            block.appendChild(note);
        });
        if (!data.figures.length) {
            block.appendChild(el('p', 'ib-hint', S.no_figures));
            return;
        }
        block.appendChild(el('p', 'ib-hint', S.place_hint));
        data.figures.forEach(function (f) { block.appendChild(figureCard(f)); });
    }

    /* ---- 5. in the book ---------------------------------------------------- */

    function bookStep(block) {
        var approved = data.figures.filter(function (f) { return f.status === 'approved'; });
        if (approved.length) block.appendChild(el('p', 'ib-hint', fill(S.to_insert, { n: approved.length })));
        var inserted = data.figures.filter(function (f) { return f.status === 'inserted'; });
        if (inserted.length) {
            var list = el('ul', 'ibs-inserted');
            inserted.forEach(function (f) {
                var item = el('li');
                var link = el('a', null, f.subject || f.id);
                link.href = '/read/' + encodeURIComponent(IB.project) + '/' + encodeURIComponent(f.chapter_id || '');
                item.appendChild(link);
                if (f.inserted_at) item.appendChild(el('span', 'ib-meta', ' ' + String(f.inserted_at).slice(0, 10)));
                list.appendChild(item);
            });
            block.appendChild(list);
            block.appendChild(el('p', 'ib-hint', S.remove_hint));
        }
    }

    /* ---- drawing --------------------------------------------------------- */

    function render() {
        if (!root || !data) return;
        var top = window.scrollY;
        root.textContent = '';
        var head = el('div', 'ib-head');
        var title = el('h3', 'ib-name');
        title.appendChild(el('span', null, S.title));
        var badge = el('span', 'ib-ws-status ib-ws-status-approve ibs-status');
        title.appendChild(badge);
        head.appendChild(title);
        head.appendChild(el('p', 'ib-meta', S.subtitle));
        /* Shown fixed in a corner of the window: the steps below run long. */
        var save = el('span', 'ib-save ibs-save');
        save.setAttribute('aria-live', 'polite');
        head.appendChild(save);
        root.appendChild(head);

        var steps = el('div', 'ibs-steps');
        var draw = { sources: sourcesStep, plates: platesStep, cuts: cutsStep,
                     place: placeStep, book: bookStep };
        data.steps.forEach(function (step, i) {
            if (STEP_IDS.indexOf(step.id) < 0) return;
            var block = stepBlock(step, i + 1);
            draw[step.id](block);
            steps.appendChild(block);
        });
        root.appendChild(steps);
        renderHeadStatus();
        window.scrollTo(0, top);
        if (!scrolled && /(^|[#&])ws=scans(&|$)/.test(location.hash)) {
            scrolled = true;
            root.scrollIntoView({ block: 'start' });
        }
    }

    window.ScansWorkspace = {
        mount: function (board, counts) {
            if (!IB) {
                IB = window.ImageBoard;
                S = IB.strings.scans || {};
                api = '/api/project/' + encodeURIComponent(IB.project) + '/image-pass/scans';
                figApi = '/api/project/' + encodeURIComponent(IB.project) + '/figures';
            }
            var fresh = !root;
            if (fresh) {
                root = el('article', 'ib-card ib-workspace ibs');
                root.id = 'ib-scans';
                root.appendChild(el('p', 'ib-status', S.loading));
            }
            board.appendChild(root);
            var now = JSON.stringify(counts || {});
            if (fresh || (now !== lastCounts && !editing() && !editor && !inFlight)) load();
            lastCounts = now;
        }
    };

    /* Coming back from the run: cuts may have been made or figures imported. */
    window.addEventListener('focus', function () {
        if (!root || !root.isConnected || inFlight || editing() || editor) return;
        if (IB && IB.lightboxOpen()) return;
        load();
    });
})();
