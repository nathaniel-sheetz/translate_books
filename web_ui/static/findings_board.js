/* Findings board: every open finding with the findings vote pre-selected.
 *
 * The server owns every judgement: the defaults the vote sets, which wordings
 * apply, what overlaps, what lands, and the approval. This file draws the state
 * `/api/project/<id>/book-review/findings` returns and sends each click back;
 * every reply is the rebuilt state. A pick shows at once, before its reply; what
 * it does to the text (lands, conflicts, a linked set's result) waits for it.
 *
 * A card with no saved choice is on the vote's default (outlined, "suggested").
 * A click saves a choice, even one equal to the default, and the card then
 * shows the user's pick (filled), with "you confirmed" when it matches.
 *
 * Only PAGE_SIZE cards are ever drawn: a big book has hundreds, and drawing them
 * all (each with its word diffs) on every click is what made this page slow.
 * `view` is the filtered list, as card keys. A pick leaves it alone, so the card
 * just clicked stays put; it is worked out again when a filter, the page or a
 * suggested state changes.
 */
(function () {
    'use strict';

    var board = document.getElementById('fb-board');
    if (!board) return;

    var PROJECT = board.dataset.project;
    var S = JSON.parse(board.dataset.strings || '{}');
    var API = '/api/project/' + encodeURIComponent(PROJECT) + '/book-review/findings';
    var STATES = ['apply', 'abstain', 'dismiss'];

    var PAGE_SIZE = 20;
    var STORE = 'findings_board:' + PROJECT;
    var ANY = { type: 'all', state: 'all', picked: 'all', min: '', max: '', blocking: false, linked: false };

    var data = null;
    /* Opens on what needs the user: the abstains they have not picked yet. */
    var filters = only({ state: 'abstain', picked: 'no' });
    var view = null;        // card keys the filters let through, in board order; one key per linked set
    var byKey = {};
    var groupOf = {};       // card key -> the linked set it is in
    var viewOf = '';        // the cards and suggested states `view` was made from
    var start = 0;          // where in `view` the page begins
    var pinned = null;      // the card a reader link came back to, shown whatever the filters
    var floorsOpen = false;
    /* One save is out at a time; picks made meanwhile wait here and go together in the
       next one. A page load that a pick or a save overtook is dropped (`issued`). */
    var waiting = none();
    var sending = null;
    var issued = 0;
    var refused = null;     // why a save was refused, until the picks behind it are saved too
    var RETRY_MS = 4000;
    var SERVER_RETRY_MS = 15000;
    var arrived = false;
    var bar = document.getElementById('fb-bar');
    var barCount = document.getElementById('fb-bar-count');
    var barSave = document.getElementById('fb-bar-save');
    var approveBtn = document.getElementById('fb-approve');
    var barStuck = document.getElementById('fb-bar-stuck');
    var topBtn = document.getElementById('fb-top');

    function none() {
        return { choices: {}, reset: {}, floors: {} };
    }

    function isEmpty(batch) {
        return !Object.keys(batch.choices).length && !Object.keys(batch.reset).length && !Object.keys(batch.floors).length;
    }

    function only(some) {
        return Object.assign({}, ANY, some);
    }

    function fill(text, values) {
        return String(text || '').replace(/\{(\w+)\}/g, function (whole, key) {
            return key in values ? (values[key] == null ? '' : values[key]) : whole;
        });
    }

    function el(tag, cls, text) {
        var node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text != null) node.textContent = text;
        return node;
    }

    function day(stamp) {
        return stamp ? String(stamp).replace('T', ' ').slice(0, 16) : '';
    }

    function pct(x) {
        return Math.round((x || 0) * 100) + '%';
    }

    /* --- word diff (the same LCS the patterns page uses) ------------------ */

    var WORD_DIFF_MAX = 1500;

    function wordDiff(a, b) {
        var x = a.split(/(\s+)/), y = b.split(/(\s+)/);
        if (x.length > WORD_DIFF_MAX || y.length > WORD_DIFF_MAX) return null;
        var n = x.length, m = y.length, i, j, table = [];
        for (i = 0; i <= n; i++) table.push(new Uint16Array(m + 1));
        for (i = n - 1; i >= 0; i--) {
            for (j = m - 1; j >= 0; j--) {
                table[i][j] = x[i] === y[j] ? table[i + 1][j + 1] + 1
                                            : Math.max(table[i + 1][j], table[i][j + 1]);
            }
        }
        var del = [], add = [];
        i = 0; j = 0;
        while (i < n || j < m) {
            if (i < n && j < m && x[i] === y[j]) {
                del.push([x[i], false]); add.push([y[j], false]); i++; j++;
            } else if (j < m && (i >= n || table[i][j + 1] >= table[i + 1][j])) {
                add.push([y[j], true]); j++;
            } else {
                del.push([x[i], true]); i++;
            }
        }
        return { del: del, add: add };
    }

    function diffLine(cls, parts) {
        var line = el('div', 'fb-dl ' + cls);
        parts.forEach(function (part) {
            if (part[1] && /^\s+$/.test(part[0])) {
                // A changed run of whitespace: a struck-through space reads as a
                // hyphen, so mark a paragraph break with a pilcrow and leave a
                // plain space change unmarked.
                if (part[0].indexOf('\n') >= 0) line.appendChild(el('mark', 'fb-word', '¶'));
                line.appendChild(document.createTextNode(part[0]));
                return;
            }
            line.appendChild(part[1] ? el('mark', 'fb-word', part[0]) : document.createTextNode(part[0]));
        });
        return line;
    }

    function diffBlock(before, after) {
        var box = el('div', 'fb-diff');
        var d = wordDiff(before, after);
        if (!d) {
            box.appendChild(diffLine('fb-del', [[before, false]]));
            box.appendChild(diffLine('fb-add', [[after, false]]));
        } else {
            box.appendChild(diffLine('fb-del', d.del));
            box.appendChild(diffLine('fb-add', d.add));
        }
        return box;
    }

    /* --- filters and pages ---------------------------------------------- */

    function remember() {
        try {
            sessionStorage.setItem(STORE, JSON.stringify({ filters: filters, start: start, floorsOpen: floorsOpen }));
        } catch (e) { /* private mode: the filters last until the page is left */ }
    }

    function recall() {
        try {
            var kept = JSON.parse(sessionStorage.getItem(STORE) || 'null');
            if (!kept || !kept.filters) return;
            filters = only(kept.filters);
            start = kept.start > 0 ? kept.start : 0;
            floorsOpen = !!kept.floorsOpen;
        } catch (e) { /* start on the defaults */ }
    }

    /* The bounds read as the floors do: a card at the floor is not below it. */
    function matches(card, f) {
        var confidence = Number((card.vote || {}).confidence) || 0;
        return (f.type === 'all' || card.judge === f.type) &&
               (f.state === 'all' || card.default.state === f.state) &&
               (f.picked === 'all' || card.saved === (f.picked === 'yes')) &&
               (f.min === '' || confidence >= Number(f.min) / 100) &&
               (f.max === '' || confidence < Number(f.max) / 100) &&
               (!f.blocking || !!card.blocks) &&
               (!f.linked || !!groupOf[card.key]);
    }

    /* Everything the page looks up in the state, after each new one. */
    function take(state) {
        data = state;
        byKey = {};
        groupOf = {};
        (data.cards || []).forEach(function (c) { byKey[c.key] = c; });
        (data.groups || []).forEach(function (g) { g.keys.forEach(function (k) { groupOf[k] = g; }); });
    }

    /* The cards a filter lets through. A linked set is one entry: its first match. */
    function listFor(f) {
        var seen = [];
        return data.cards.filter(function (c) {
            if (c.key !== pinned && !matches(c, f)) return false;
            var group = groupOf[c.key];
            if (!group) return true;
            if (seen.indexOf(group) >= 0) return false;
            seen.push(group);
            return true;
        }).map(function (c) { return c.key; });
    }

    function countWith(some) {
        return listFor(Object.assign({}, filters, some)).length;
    }

    function madeOf() {
        return data.cards.map(function (c) { return c.key + '=' + c.default.state; }).join('|') +
            (data.groups || []).map(function (g) { return g.keys.join('+'); }).join('|');
    }

    function clampStart() {
        if (start >= view.length) start = Math.max(0, Math.floor((view.length - 1) / PAGE_SIZE) * PAGE_SIZE);
    }

    function refilter() {
        view = listFor(filters);
        viewOf = madeOf();
        clampStart();
    }

    function setFilters(next, toCards) {
        filters = next;
        pinned = null;
        start = 0;
        refilter();
        draw();
        toPart(toCards ? 'fb-list' : 'fb-controls');
    }

    /* Moving on drops the picked cards a filter no longer lets through, so the
       next page starts from the card it would have started on, not from a count
       that would now skip some. */
    function turnPage(step) {
        var old = view;
        var from = step > 0 ? start + PAGE_SIZE : start;
        pinned = null;
        refilter();
        var at = view.length;
        for (var i = from; i < old.length; i++) {
            var found = view.indexOf(old[i]);
            if (found >= 0) { at = found; break; }
        }
        start = step > 0 ? at : Math.max(0, at - PAGE_SIZE);
        clampStart();
        draw();
        toPart('fb-list');
    }

    function toPart(id) {
        var part = document.getElementById(id);
        if (part) part.scrollIntoView({ block: 'start' });
    }

    /* Put the card a reader link names on the page, even one the filters drop. */
    function openAt(key) {
        if (!byKey[key]) return;
        var place = function () {
            for (var i = 0; i < view.length; i++) {
                if (view[i] === key || (groupOf[key] && groupOf[view[i]] === groupOf[key])) return i;
            }
            return -1;
        };
        if (place() < 0) {
            pinned = key;
            refilter();
        }
        var at = place();
        if (at < start || at >= start + PAGE_SIZE) start = Math.floor(at / PAGE_SIZE) * PAGE_SIZE;
    }

    /* --- saving --------------------------------------------------------- */

    function post(path, payload) {
        // keepalive: a pick made just before opening the reader still arrives.
        return fetch(API + path, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
            keepalive: true
        }).then(function (response) {
            return response.text().then(function (text) {
                try {
                    return { ok: response.ok, status: response.status, json: JSON.parse(text) };
                } catch (e) {  // an error page, not an answer from the board
                    return { ok: false, status: response.status, json: {}, unreadable: true };
                }
            });
        });
    }

    function payloadOf(batch) {
        var payload = {};
        if (Object.keys(batch.floors).length) payload.floors = batch.floors;
        if (Object.keys(batch.reset).length) payload.reset = Object.keys(batch.reset);
        if (Object.keys(batch.choices).length) payload.choices = batch.choices;
        return payload;
    }

    /* What a save that never arrived held, under anything picked since. */
    function putBack(batch) {
        var since = waiting;
        waiting = none();
        ['floors', 'reset', 'choices'].forEach(function (part) {
            Object.assign(waiting[part], batch[part], since[part]);
        });
        Object.keys(since.choices).forEach(function (key) { delete waiting.reset[key]; });
        Object.keys(since.reset).forEach(function (key) { delete waiting.choices[key]; });
    }

    function retryLater(batch, message, ms) {
        sending = null;
        putBack(batch);
        refresh();
        barSave.textContent = message;
        setTimeout(save, ms);
    }

    function save() {
        issued += 1;
        refresh();
        if (sending || isEmpty(waiting)) return;
        var batch = sending = waiting;
        waiting = none();
        post('/choices', payloadOf(batch)).then(function (reply) {
            if (reply.unreadable) return retryLater(batch, S.save_server_error, SERVER_RETRY_MS);
            sending = null;
            issued += 1;
            if (!reply.ok) {
                // Refused, so what the page shows is not what is saved: draw what is.
                // Picks made since were not part of it; load() sends them.
                refused = barSave.textContent = fill(S.save_failed, { error: reply.json.error || '?' });
                load();
                return;
            }
            var moved = reply.json.moved || [];
            take(reply.json);
            showWaiting();
            if (!isEmpty(waiting)) return save();
            refresh();
            barSave.textContent = refused || (moved.length ? fill(S.moved, { count: moved.length }) : S.saved);
            refused = null;
        }, function () {
            retryLater(batch, S.save_retry, RETRY_MS);
        });
    }

    /* Draw a pick before its reply. What the server alone can tell is left open. */
    function showPick(card, choice, saved) {
        card.choice = { state: choice.state, wording: choice.wording || card.choice.wording };
        card.saved = saved;
        card.confirmed = saved && choice.state === card.default.state &&
            (choice.state !== 'apply' || card.choice.wording === card.default.wording);
        card.lands = card.blocks = card.moved_by = card.repeats = null;
        if (groupOf[card.key]) groupOf[card.key].pending = true;
        data.approved = null;
    }

    /* A new state does not hold the picks made while it was on its way. */
    function showWaiting() {
        Object.keys(waiting.reset).forEach(function (key) {
            if (byKey[key]) showPick(byKey[key], byKey[key].default, false);
        });
        Object.keys(waiting.choices).forEach(function (key) {
            if (byKey[key]) showPick(byKey[key], waiting.choices[key], true);
        });
    }

    function rivals(key) {
        var group = groupOf[key];
        return !group ? [] : group.conflicts.filter(function (pair) { return pair.indexOf(key) >= 0; })
            .map(function (pair) { return pair[0] === key ? pair[1] : pair[0]; });
    }

    /* A card not redrawn since the last reply still holds the object from before it. */
    function put(card, state, wording) {
        card = byKey[card.key];
        var choice = { state: state, wording: wording || card.choice.wording };
        if (state === 'apply') {
            // The server moves these off apply too; in one save it would refuse both.
            rivals(card.key).forEach(function (key) {
                if (byKey[key].choice.state !== 'apply') return;
                var off = { state: 'abstain', wording: byKey[key].choice.wording };
                if (waiting.choices[key]) waiting.choices[key] = off;
                showPick(byKey[key], off, true);
            });
        }
        delete waiting.reset[card.key];
        waiting.choices[card.key] = choice;
        showPick(card, choice, true);
    }

    function choose(card, state, wording) {
        put(card, state, wording);
        save();
    }

    function resetCard(card) {
        card = byKey[card.key];
        delete waiting.choices[card.key];
        waiting.reset[card.key] = true;
        showPick(card, card.default, false);
        save();
    }

    function setFloor(judge, value) {
        waiting.floors[judge] = value;
        if (value != null) data.floors.by_type[judge].floor = value;
        save();
    }

    function approve() {
        if (sending || !isEmpty(waiting)) return;
        var approved = data.approved && !data.approved.stale;
        sending = none();
        issued += 1;
        updateBar();
        post('/approve', approved ? { withdraw: true } : { fingerprint: data.fingerprint }).then(function (reply) {
            sending = null;
            issued += 1;
            if (reply.ok) {
                take(reply.json);
                showWaiting();
                refresh();
                barSave.textContent = S.saved;
            } else if (reply.status === 409) {
                barSave.textContent = S.approve_changed;
                load();
            } else {
                updateBar();
                barSave.textContent = fill(S.save_failed, { error: reply.json.error || reply.status });
            }
            if (!isEmpty(waiting)) save();
        }, function (err) {
            sending = null;
            updateBar();
            barSave.textContent = fill(S.save_failed, { error: String(err) });
            if (!isEmpty(waiting)) save();
        });
    }

    /* Leaving with picks still waiting behind a save: send them on their own. */
    window.addEventListener('pagehide', function () {
        if (isEmpty(waiting)) return;
        var batch = waiting;
        waiting = none();
        post('/choices', payloadOf(batch)).catch(function () { putBack(batch); });
    });

    /* --- drawing -------------------------------------------------------- */

    function toggle(card) {
        var group = el('div', 'fb-toggle');
        group.setAttribute('role', 'radiogroup');
        STATES.forEach(function (state) {
            var btn = el('button', 'fb-seg fb-seg-' + state, (S.states || {})[state] || state);
            btn.type = 'button';
            btn.setAttribute('role', 'radio');
            var on = card.choice.state === state;
            btn.setAttribute('aria-checked', on ? 'true' : 'false');
            if (on) btn.classList.add(card.saved ? 'is-picked' : 'is-default');
            if (card.default.state === state) {
                btn.classList.add('is-suggested');
                btn.appendChild(el('span', 'fb-seg-tag', S.suggested));
            }
            var noWording = state === 'apply' && !card.wordings.length;
            if (noWording) {
                btn.disabled = true;
                btn.title = S.no_wording;
            }
            btn.addEventListener('click', function () { choose(card, state); });
            group.appendChild(btn);
        });
        return group;
    }

    function pickState(card) {
        var box = el('div', 'fb-pickstate');
        if (card.saved) {
            box.appendChild(el('span', 'fb-chip ' + (card.confirmed ? 'fb-chip-confirmed' : 'fb-chip-picked'),
                               card.confirmed ? '✓ ' + S.confirmed : S.your_pick));
            var reset = el('button', 'fb-link', S.reset);
            reset.type = 'button';
            reset.addEventListener('click', function () { resetCard(card); });
            box.appendChild(reset);
        }
        return box;
    }

    function wordingView(card, brief) {
        var box = el('div', 'fb-wordings');
        var many = card.wordings.length > 1;
        card.wordings.forEach(function (w) {
            var item = el('div', 'fb-wording');
            var head = el('label', 'fb-wording-head');
            if (many) {
                var radio = el('input');
                radio.type = 'radio';
                radio.name = 'w-' + card.key;
                radio.checked = card.choice.wording === w.id;
                radio.addEventListener('change', function () {
                    choose(card, byKey[card.key].choice.state, w.id);
                });
                head.appendChild(radio);
            }
            head.appendChild(el('span', '', w.id === 'judge' ? S.wording_judge : S.wording_harness));
            item.appendChild(head);
            if (w.context && !brief) item.appendChild(diffBlock(w.context.before, w.context.after));
            else item.appendChild(diffBlock(w.old, w.new));
            if (many && card.choice.wording !== w.id) item.classList.add('is-unchosen');
            box.appendChild(item);
        });
        if (!card.wordings.length) {
            if (card.context) box.appendChild(el('div', 'fb-context', card.context));
            box.appendChild(el('p', 'fb-note', S.no_wording));
        }
        return box;
    }

    function letter(group, key) {
        return String.fromCharCode(65 + group.keys.indexOf(key));
    }

    function letters(group, keys) {
        return keys.map(function (key) { return letter(group, key); }).join(', ');
    }

    /* Cards that change the same stretch of text, with what they do to it together. */
    function groupView(group) {
        var node = el('article', 'fb-card fb-group');
        node.id = 'group-' + group.keys[0];
        node.appendChild(el('h3', 'fb-group-title', fill(S.group_title, { count: group.keys.length })));
        node.appendChild(el('p', 'fb-note', S.group_hint));
        group.keys.forEach(function (key) { node.appendChild(cardView(byKey[key], group)); });

        var result = el('div', 'fb-result' + (group.pending ? ' is-pending' : ''));
        result.appendChild(el('strong', '', group.pending ? S.group_working : S.group_result));
        if (group.before === group.after) {
            result.appendChild(el('div', 'fb-context', group.before));
            if (!group.pending) result.appendChild(el('p', 'fb-note', S.group_unchanged));
        } else {
            result.appendChild(diffBlock(group.before, group.after));
        }
        var blocked = group.keys.map(function (key) { return byKey[key].blocks; });
        // Accepting is of the text shown: not while it is being worked out, nor while
        // two cards conflict, when accepting would also pick between them.
        if (!group.pending && blocked.indexOf('combine') >= 0 && blocked.indexOf('conflict') < 0) {
            result.appendChild(el('p', 'fb-warn', S.group_accept_hint));
            var accept = el('button', 'fb-btn fb-btn-primary fb-accept', S.group_accept);
            accept.type = 'button';
            accept.addEventListener('click', function () {
                group.keys.forEach(function (key) {
                    if (byKey[key].choice.state === 'apply') put(byKey[key], 'apply');
                });
                save();
            });
            result.appendChild(accept);
        }
        node.appendChild(result);
        return node;
    }

    function entryView(key) {
        return groupOf[key] ? groupView(groupOf[key]) : cardView(byKey[key]);
    }

    /* What an entry is drawn from: the same text means the same drawing. */
    function entrySource(key) {
        var group = groupOf[key];
        return JSON.stringify(group ? [group, group.keys.map(function (k) { return byKey[k]; })] : byKey[key]);
    }

    function cardView(card, group) {
        var node = el(group ? 'section' : 'article',
                      (group ? 'fb-member' : 'fb-card') + ' fb-state-' + card.choice.state);
        node.id = 'card-' + card.key;
        if (card.saved) node.classList.add('is-saved');

        var head = el('div', 'fb-card-head');
        if (group) head.appendChild(el('span', 'fb-letter', letter(group, card.key)));
        var status = String(card.status || '').split(':')[0];
        head.appendChild(el('span', 'fb-judge', (S.judges || {})[card.judge] || card.judge));
        head.appendChild(el('span', 'fb-badge fb-badge-' + status, (S.statuses || {})[status] || card.status));
        head.appendChild(el('span', 'fb-where', card.chapter_id + (card.rule && card.rule !== '(none)' ? ' · ' + card.rule : '')));
        if (card.reader_url) {
            var link = el('a', 'fb-link', S.in_reader);
            link.href = card.reader_url;
            head.appendChild(link);
        }
        node.appendChild(head);

        if (card.message) node.appendChild(el('p', 'fb-message', card.message));
        if (card.why) node.appendChild(el('p', 'fb-why', fill(S.why, { why: card.why })));

        var vote = card.vote || {};
        var voteLine = el('p', 'fb-vote');
        voteLine.appendChild(el('strong', '', fill(S.vote_line, {
            verdict: (S.states || {})[vote.verdict] || vote.verdict,
            confidence: pct(vote.confidence)
        })));
        var meter = el('span', 'fb-meter');
        var fillBar = el('span', 'fb-meter-fill fb-meter-' + vote.verdict);
        fillBar.style.width = pct(vote.confidence);
        meter.appendChild(fillBar);
        voteLine.appendChild(meter);
        if (vote.reason) voteLine.appendChild(el('span', 'fb-reason', vote.reason));
        node.appendChild(voteLine);
        if (vote.notes && vote.notes.length) {
            node.appendChild(el('p', 'fb-note', fill(S.notes, { notes: vote.notes.join('; ') })));
        }

        node.appendChild(wordingView(card, !!group));

        if (group) {
            var against = rivals(card.key);
            var beside = group.keys.filter(function (key) {
                return key !== card.key && against.indexOf(key) < 0 && byKey[key].wordings.length;
            });
            if (card.wordings.length && against.length) {
                node.appendChild(el('p', 'fb-warn', fill(S.group_conflict, { list: letters(group, against) })));
            }
            if (card.wordings.length && beside.length) {
                node.appendChild(el('p', 'fb-note', fill(S.group_combines, { list: letters(group, beside) })));
            }
            if (card.moved_by && group.keys.indexOf(card.moved_by) >= 0 &&
                byKey[card.moved_by].choice.state === 'apply') {
                node.appendChild(el('p', 'fb-warn', fill(S.group_moved, { other: letter(group, card.moved_by) })));
            }
        }
        if (card.moot_by) node.appendChild(el('p', 'fb-warn', fill(S.moot, { id: card.moot_by })));
        if (card.pick_void) node.appendChild(el('p', 'fb-warn', S.pick_void));
        if (card.already_in) node.appendChild(el('p', 'fb-note', S.already_in));
        if (card.lands === false && card.blocks !== 'conflict') {
            node.appendChild(el('p', 'fb-warn', card.repeats ? fill(S.repeats, { words: card.repeats }) : S.not_landing));
        }

        var foot = el('div', 'fb-card-foot');
        foot.appendChild(toggle(card));
        foot.appendChild(pickState(card));
        node.appendChild(foot);
        return node;
    }

    /* One floor per finding type. Moving one moves only the cards of that
       type still on their default; the reply carries the new bands. */
    function floorsView(floors) {
        var box = el('details', 'fb-floors');
        box.open = floorsOpen;
        box.addEventListener('toggle', function () { floorsOpen = box.open; remember(); });
        box.appendChild(el('summary', '', S.floors_title));
        box.appendChild(el('p', 'fb-meta', S.floors));
        var table = el('div', 'fb-floor-rows');
        var byType = floors.by_type || {};
        var perDefault = (data.counts || {}).by_judge_default || {};
        Object.keys(byType).sort().forEach(function (judge) {
            var f = byType[judge];
            var row = el('div', 'fb-floor-row');
            var label = el('label', 'fb-floor-label',
                ((S.judges || {})[judge] || judge) + ' (' + ((data.counts.by_judge || {})[judge] || 0) + ')');
            var select = el('select', 'fb-floor-select');
            select.id = 'fb-floor-' + judge;
            label.htmlFor = select.id;
            var values = [];
            var lo = Math.round((floors.min || 0.5) * 100), hi = Math.round((floors.max || 1) * 100);
            for (var v = lo; v <= hi; v += 5) values.push(v);
            var current = Math.round(f.floor * 100);
            if (values.indexOf(current) < 0) { values.push(current); values.sort(function (a, b) { return a - b; }); }
            values.forEach(function (v) {
                var opt = el('option', '', v + '%');
                opt.value = String(v / 100);
                if (v === current) opt.selected = true;
                select.appendChild(opt);
            });
            select.addEventListener('change', function () {
                setFloor(judge, parseFloat(select.value));
            });
            row.appendChild(label);
            row.appendChild(select);
            row.appendChild(el('span', 'fb-floor-source',
                f.book ? fill(S.floor_book, { repo: pct(f.repo) }) : S.floor_repo));
            if (f.book) {
                var back = el('button', 'fb-link', S.floor_reset);
                back.type = 'button';
                back.addEventListener('click', function () { setFloor(judge, null); });
                row.appendChild(back);
            }
            var c = perDefault[judge] || {};
            var counts = el('span', 'fb-floor-counts');
            STATES.forEach(function (state) {
                var show = el('button', 'fb-filter', fill((S.floor_counts || {})[state], { count: c[state] || 0 }));
                show.type = 'button';
                show.disabled = !c[state];
                show.addEventListener('click', function () { setFilters(only({ type: judge, state: state }), true); });
                counts.appendChild(show);
            });
            row.appendChild(counts);
            table.appendChild(row);
        });
        box.appendChild(table);
        return box;
    }

    function chips(label, name, options) {
        var row = el('div', 'fb-filters');
        row.setAttribute('role', 'group');
        row.setAttribute('aria-label', label);
        row.appendChild(el('span', 'fb-filter-label', label));
        var line = el('div', 'fb-chips');
        row.appendChild(line);
        options.forEach(function (option) {
            var some = {};
            some[name] = option[0];
            var on = filters[name] === option[0];
            var btn = el('button', 'fb-filter' + (on ? ' is-on' : ''), option[1] + ' (' + countWith(some) + ')');
            btn.type = 'button';
            btn.setAttribute('aria-pressed', on ? 'true' : 'false');
            btn.addEventListener('click', function () { setFilters(Object.assign({}, filters, some)); });
            line.appendChild(btn);
        });
        return row;
    }

    function boundSelect(name, label) {
        var wrap = el('label', 'fb-bound', label + ' ');
        var select = el('select', 'fb-floor-select');
        select.id = 'fb-bound-' + name;
        var any = el('option', '', S.any);
        any.value = '';
        select.appendChild(any);
        for (var v = 50; v <= 100; v += 5) {
            var opt = el('option', '', v + '%');
            opt.value = String(v);
            select.appendChild(opt);
        }
        select.value = filters[name];
        select.addEventListener('change', function () {
            var some = {};
            some[name] = select.value;
            setFilters(Object.assign({}, filters, some));
        });
        wrap.appendChild(select);
        return wrap;
    }

    function controlsView() {
        var box = el('section', 'fb-controls');
        box.id = 'fb-controls';
        box.appendChild(chips(S.filter_state, 'state', [['all', S.filter_all]].concat(STATES.map(function (state) {
            return [state, (S.states || {})[state] || state];
        }))));
        box.appendChild(chips(S.filter_picks, 'picked', [
            ['all', S.filter_all], ['no', S.filter_unpicked], ['yes', S.filter_changed]
        ]));
        box.appendChild(chips(S.filter_type, 'type', [['all', S.filter_all]].concat(
            Object.keys(data.counts.by_judge || {}).sort().map(function (j) {
                return [j, (S.judges || {})[j] || j];
            }))));
        var bounds = el('div', 'fb-filters');
        bounds.appendChild(el('span', 'fb-filter-label', S.filter_confidence));
        bounds.appendChild(boundSelect('min', S.at_least));
        bounds.appendChild(boundSelect('max', S.below));
        if (filters.blocking) {
            var off = el('button', 'fb-filter is-on', S.filter_blocking + ' ✕');
            off.type = 'button';
            off.addEventListener('click', function () {
                setFilters(Object.assign({}, filters, { blocking: false }));
            });
            bounds.appendChild(off);
        }
        if ((data.groups || []).length) {
            var linked = el('button', 'fb-filter' + (filters.linked ? ' is-on' : ''),
                            S.filter_linked + ' (' + data.groups.length + ')');
            linked.type = 'button';
            linked.setAttribute('aria-pressed', filters.linked ? 'true' : 'false');
            // On its own: the sets are worked through whatever else was filtered.
            linked.addEventListener('click', function () { setFilters(only({ linked: !filters.linked })); });
            bounds.appendChild(linked);
        }
        if (JSON.stringify(only(filters)) !== JSON.stringify(ANY)) bounds.appendChild(showAll());
        box.appendChild(bounds);
        return box;
    }

    function showAll() {
        var btn = el('button', 'fb-link', S.show_all);
        btn.type = 'button';
        btn.addEventListener('click', function () { setFilters(only({})); });
        return btn;
    }

    function pager() {
        var row = el('nav', 'fb-pager');
        row.setAttribute('aria-label', S.pages);
        var last = Math.min(start + PAGE_SIZE, view.length);
        [[-1, S.previous, start > 0], [0], [1, S.next, last < view.length]].forEach(function (part) {
            if (!part[0]) {
                row.appendChild(el('span', 'fb-pager-where', fill(S.showing, {
                    from: start + 1, to: last, count: view.length
                })));
                return;
            }
            var btn = el('button', 'fb-btn', part[1]);
            btn.type = 'button';
            btn.disabled = !part[2];
            btn.addEventListener('click', function () { turnPage(part[0]); });
            row.appendChild(btn);
        });
        return row;
    }

    function updateBar() {
        // Counted here, so that a pick counts before its reply.
        var c = { apply: 0, abstain: 0, dismiss: 0, picked: 0 };
        var blocking = 0;
        data.cards.forEach(function (card) {
            c[card.choice.state] += 1;
            if (card.saved) c.picked += 1;
            if (card.blocks) blocking += 1;
        });
        bar.hidden = false;
        barCount.textContent = fill(S.count_line, c);
        if (sending || !isEmpty(waiting)) barSave.textContent = S.saving;
        // They may be on a page or behind a filter not shown, so this leads to them.
        barStuck.hidden = !blocking;
        barStuck.textContent = fill(S.blocking_count, { count: blocking });
        var approved = data.approved && !data.approved.stale;
        approveBtn.textContent = approved ? S.withdraw : S.approve;
        approveBtn.classList.toggle('fb-btn-primary', !approved);
        approveBtn.disabled = !!sending || !isEmpty(waiting) || (blocking > 0 && !approved);
    }

    approveBtn.addEventListener('click', approve);

    topBtn.textContent = S.to_filters;
    topBtn.addEventListener('click', function () { toPart('fb-controls'); });
    barStuck.addEventListener('click', function () { setFilters(only({ blocking: true }), true); });

    /* On a phone each group is one row that scrolls sideways: show its chosen chip. */
    function showChosenChips() {
        board.querySelectorAll('.fb-chips').forEach(function (row) {
            var on = row.querySelector('.is-on');
            if (on && row.scrollWidth > row.clientWidth) row.scrollLeft = on.offsetLeft - row.offsetLeft - 24;
        });
    }

    /* Nothing in fillBoard may measure the page: the board is empty until its cards
       are back, and a browser asked for a size then scrolls to the top. */
    function draw() {
        fillBoard();
        showChosenChips();
    }

    /* The same page after a pick or a reply: redraw the panel above the cards, and of
       the cards only those that changed. */
    function refresh() {
        var list = document.getElementById('fb-list');
        if (!list || data.status !== 'ok' || viewOf !== madeOf()) return draw();
        // What is on screen stays there, whatever grows or shrinks above it.
        var held = Array.prototype.find.call(list.querySelectorAll('.fb-entry'), function (entry) {
            return entry.getBoundingClientRect().bottom > 0;
        });
        var from = held && list.getBoundingClientRect().top < 0 ? held.getBoundingClientRect().top : null;
        document.getElementById('fb-head').replaceWith(headView());
        list.querySelectorAll('.fb-entry').forEach(function (entry) {
            var key = entry.dataset.key;
            var source = entrySource(key);
            if (entry.source === source) return;
            entry.source = source;
            entry.replaceChildren(entryView(key));
        });
        updateBar();
        showChosenChips();
        if (from !== null) window.scrollBy(0, held.getBoundingClientRect().top - from);
    }

    function headView() {
        var head = el('div');
        head.id = 'fb-head';
        head.appendChild(el('p', 'fb-meta', fill(S.meta, {
            count: data.counts.cards, model: data.worker_model || '?', date: day(data.committed_at)
        })));
        if ((data.missing_jobs || []).length || (data.failed_jobs || []).length) {
            var ids = (data.missing_jobs || []).concat((data.failed_jobs || []).map(function (f) { return f.id; }));
            head.appendChild(el('p', 'fb-warn', fill(S.jobs_missing, { list: ids.join(', ') })));
        }
        if (data.approved) {
            head.appendChild(el('p', data.approved.stale ? 'fb-warn' : 'fb-approved',
                data.approved.stale ? S.approved_stale : fill(S.approved, { at: day(data.approved.at) })));
        }
        head.appendChild(el('p', 'fb-hint', S.approve_hint));
        head.appendChild(controlsView());
        if (data.floors) head.appendChild(floorsView(data.floors));
        return head;
    }

    function fillBoard() {
        board.innerHTML = '';
        if (!data || data.status !== 'ok') {
            board.appendChild(el('p', 'fb-status', S.empty));
            bar.hidden = true;
            return;
        }
        if (!view || viewOf !== madeOf()) refilter();
        remember();
        board.appendChild(headView());

        var list = el('div', 'fb-list');
        list.id = 'fb-list';
        board.appendChild(list);
        updateBar();
        if (!view.length) {
            var nothing = el('p', 'fb-status', filters.state === 'abstain' && filters.picked === 'no'
                ? S.none_left : S.none_match);
            nothing.appendChild(document.createTextNode(' '));
            nothing.appendChild(showAll());
            list.appendChild(nothing);
            return;
        }

        var bandCounts = {};
        view.forEach(function (key) {
            var state = byKey[key].default.state;
            bandCounts[state] = (bandCounts[state] || 0) + 1;
        });
        list.appendChild(pager());
        var currentBand = null;
        view.slice(start, start + PAGE_SIZE).forEach(function (key) {
            var card = byKey[key];
            if (card.default.state !== currentBand) {
                currentBand = card.default.state;
                list.appendChild(el('h2', 'fb-band fb-band-' + currentBand, fill(S.band_head, {
                    band: (S.bands || {})[currentBand] || currentBand, count: bandCounts[currentBand]
                })));
            }
            var entry = el('div', 'fb-entry');
            entry.dataset.key = key;
            entry.source = entrySource(key);
            entry.appendChild(entryView(key));
            list.appendChild(entry);
        });
        if (view.length > PAGE_SIZE) list.appendChild(pager());
    }

    function load() {
        var mine = ++issued;
        fetch(API).then(function (r) {
            return r.json().then(function (json) {
                if (!r.ok) throw new Error(json.error || r.status);
                return json;
            });
        }).then(function (json) {
            if (mine !== issued) return;
            take(json);
            showWaiting();
            // Only on arrival: coming back to the tab must not jump to the card again.
            var hash = arrived ? '' : decodeURIComponent(location.hash.slice(1));
            if (hash.indexOf('card-') === 0 && data.status === 'ok') {
                refilter();
                openAt(hash.slice(5));
            }
            if (arrived) refresh(); else draw();
            var target = hash && document.getElementById(hash);
            if (target) target.scrollIntoView({ block: 'center' });
            arrived = true;
            if (isEmpty(waiting)) refused = null; else save();
        }).catch(function (err) {
            if (mine !== issued) return;
            board.innerHTML = '';
            board.appendChild(el('p', 'fb-warn', fill(S.load_failed, { error: err.message || String(err) })));
            bar.hidden = true;
        });
    }

    /* Coming back from the reader (or after the agent applied): fetch again. */
    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'visible' && data && !sending && isEmpty(waiting)) load();
    });

    recall();
    load();
})();
