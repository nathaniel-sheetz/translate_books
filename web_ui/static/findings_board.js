/* Findings board: every open finding with the findings vote pre-selected.
 *
 * The server owns every judgement: the defaults the vote sets, which wordings
 * apply, what overlaps, what lands, and the approval. This file draws the state
 * `/api/project/<id>/book-review/findings` returns and sends each click back;
 * every reply is the rebuilt state, so the page never guesses.
 *
 * A card with no saved choice is on the vote's default (outlined, "suggested").
 * A click saves a choice, even one equal to the default, and the card then
 * shows the user's pick (filled), with "you confirmed" when it matches.
 */
(function () {
    'use strict';

    var board = document.getElementById('fb-board');
    if (!board) return;

    var PROJECT = board.dataset.project;
    var S = JSON.parse(board.dataset.strings || '{}');
    var API = '/api/project/' + encodeURIComponent(PROJECT) + '/book-review/findings';
    var STATES = ['apply', 'abstain', 'dismiss'];

    var data = null;
    var filter = 'all';
    /* Saves go out one at a time, so the last reply drawn is the last one saved,
       and a page load that a save overtook is dropped. */
    var queue = Promise.resolve();
    var pending = 0;
    var issued = 0;
    var arrived = false;
    var bar = document.getElementById('fb-bar');
    var barCount = document.getElementById('fb-bar-count');
    var barSave = document.getElementById('fb-bar-save');
    var approveBtn = document.getElementById('fb-approve');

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

    /* --- saving --------------------------------------------------------- */

    function send(path, payload) {
        pending += 1;
        issued += 1;
        approveBtn.disabled = true;
        barSave.textContent = S.saving;
        queue = queue.then(function () { return post(path, payload); });
        return queue;
    }

    function post(path, payload) {
        return fetch(API + path, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        }).then(function (response) {
            return response.json().then(function (json) { return { ok: response.ok, status: response.status, json: json }; });
        }).then(function (reply) {
            pending -= 1;
            if (!reply.ok) {
                updateBar();
                if (reply.status === 409) {
                    barSave.textContent = S.approve_changed;
                    load();
                    return;
                }
                barSave.textContent = fill(S.save_failed, { error: reply.json.error || '?' });
                return;
            }
            var moved = reply.json.moved || [];
            data = reply.json;
            draw();
            barSave.textContent = moved.length ? fill(S.moved, { count: moved.length }) : S.saved;
        }, function (err) {
            pending -= 1;
            updateBar();
            barSave.textContent = fill(S.save_failed, { error: String(err) });
        });
    }

    function choose(card, state, wording) {
        var choice = { state: state, wording: wording || card.choice.wording };
        var payload = { choices: {} };
        payload.choices[card.key] = choice;
        send('/choices', payload);
    }

    function resetCard(card) {
        send('/choices', { reset: [card.key] });
    }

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

    function wordingView(card) {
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
                    choose(card, card.choice.state, w.id);
                });
                head.appendChild(radio);
            }
            head.appendChild(el('span', '', w.id === 'judge' ? S.wording_judge : S.wording_harness));
            item.appendChild(head);
            if (w.context) item.appendChild(diffBlock(w.context.before, w.context.after));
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

    function cardView(card) {
        var node = el('article', 'fb-card fb-state-' + card.choice.state);
        node.id = 'card-' + card.key;
        if (card.saved) node.classList.add('is-saved');

        var head = el('div', 'fb-card-head');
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

        node.appendChild(wordingView(card));

        if (card.overlaps_with && card.overlaps_with.length) {
            node.appendChild(el('p', 'fb-warn', fill(S.overlaps, { count: card.overlaps_with.length })));
        }
        if (card.moot_by) node.appendChild(el('p', 'fb-warn', fill(S.moot, { id: card.moot_by })));
        if (card.pick_void) node.appendChild(el('p', 'fb-warn', S.pick_void));
        if (card.already_in) node.appendChild(el('p', 'fb-note', S.already_in));
        if (card.lands === false) {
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
        var box = el('div', 'fb-floors');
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
                var payload = { floors: {} };
                payload.floors[judge] = parseFloat(select.value);
                send('/choices', payload);
            });
            row.appendChild(label);
            row.appendChild(select);
            row.appendChild(el('span', 'fb-floor-source',
                f.book ? fill(S.floor_book, { repo: pct(f.repo) }) : S.floor_repo));
            if (f.book) {
                var back = el('button', 'fb-link', S.floor_reset);
                back.type = 'button';
                back.addEventListener('click', function () {
                    var payload = { floors: {} };
                    payload.floors[judge] = null;
                    send('/choices', payload);
                });
                row.appendChild(back);
            }
            var c = perDefault[judge] || {};
            row.appendChild(el('span', 'fb-floor-counts', fill(S.floor_counts, {
                apply: c.apply || 0, abstain: c.abstain || 0, dismiss: c.dismiss || 0
            })));
            table.appendChild(row);
        });
        box.appendChild(table);
        return box;
    }

    function updateBar() {
        var c = data.counts || {};
        bar.hidden = false;
        var line = fill(S.count_line, c);
        if (c.not_landing) line += ' · ' + fill(S.not_landing_count, { count: c.not_landing });
        barCount.textContent = line;
        var approved = data.approved && !data.approved.stale;
        approveBtn.textContent = approved ? S.withdraw : S.approve;
        approveBtn.classList.toggle('fb-btn-primary', !approved);
        approveBtn.disabled = pending > 0 || (!!c.not_landing && !approved);
    }

    approveBtn.addEventListener('click', function () {
        var approved = data && data.approved && !data.approved.stale;
        send('/approve', approved ? { withdraw: true } : { fingerprint: data.fingerprint });
    });

    function draw() {
        board.innerHTML = '';
        if (!data || data.status !== 'ok') {
            board.appendChild(el('p', 'fb-status', S.empty));
            bar.hidden = true;
            return;
        }
        board.appendChild(el('p', 'fb-meta', fill(S.meta, {
            count: data.counts.cards, model: data.worker_model || '?', date: day(data.committed_at)
        })));
        if (data.floors) board.appendChild(floorsView(data.floors));
        if ((data.missing_jobs || []).length || (data.failed_jobs || []).length) {
            var ids = (data.missing_jobs || []).concat((data.failed_jobs || []).map(function (f) { return f.id; }));
            board.appendChild(el('p', 'fb-warn', fill(S.jobs_missing, { list: ids.join(', ') })));
        }
        if (data.approved) {
            board.appendChild(el('p', data.approved.stale ? 'fb-warn' : 'fb-approved',
                data.approved.stale ? S.approved_stale : fill(S.approved, { at: day(data.approved.at) })));
        }
        board.appendChild(el('p', 'fb-hint', S.approve_hint));

        var filters = el('div', 'fb-filters');
        filters.appendChild(el('span', '', S.filter_label));
        var judges = Object.keys(data.counts.by_judge || {}).sort();
        [['all', S.filter_all], ['picked', S.filter_changed]].concat(judges.map(function (j) {
            return [j, ((S.judges || {})[j] || j) + ' (' + data.counts.by_judge[j] + ')'];
        })).forEach(function (pair) {
            var btn = el('button', 'fb-filter' + (filter === pair[0] ? ' is-on' : ''), pair[1]);
            btn.type = 'button';
            btn.addEventListener('click', function () { filter = pair[0]; draw(); });
            filters.appendChild(btn);
        });
        board.appendChild(filters);

        var currentBand = null;
        var shown = data.cards.filter(function (c) {
            if (filter === 'all') return true;
            if (filter === 'picked') return c.saved;
            return c.judge === filter;
        });
        var bandCounts = {};
        shown.forEach(function (c) { bandCounts[c.default.state] = (bandCounts[c.default.state] || 0) + 1; });
        shown.forEach(function (card) {
            if (card.default.state !== currentBand) {
                currentBand = card.default.state;
                board.appendChild(el('h2', 'fb-band fb-band-' + currentBand, fill(S.band_head, {
                    band: (S.bands || {})[currentBand] || currentBand, count: bandCounts[currentBand]
                })));
            }
            board.appendChild(cardView(card));
        });
        updateBar();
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
            data = json;
            draw();
            // Only on arrival: coming back to the tab must not jump to the card again.
            if (location.hash && !arrived) {
                var target = document.getElementById(decodeURIComponent(location.hash.slice(1)));
                if (target) target.scrollIntoView({ block: 'center' });
            }
            arrived = true;
        }).catch(function (err) {
            if (mine !== issued) return;
            board.innerHTML = '';
            board.appendChild(el('p', 'fb-warn', fill(S.load_failed, { error: err.message || String(err) })));
            bar.hidden = true;
        });
    }

    /* Coming back from the reader (or after the agent applied): fetch again. */
    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'visible' && data) load();
    });

    load();
})();
