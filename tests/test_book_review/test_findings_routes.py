"""The findings page's routes: what they refuse, and that an approval is of what was drawn."""

from __future__ import annotations

import gzip
import json

import pytest

from src.book_review import findings_board as fboard
from tests.test_book_review.test_vote import FILT, KEPT, RETR, book, voted  # noqa: F401

API = "/api/project/votebook/book-review/findings"


@pytest.fixture
def client(voted, monkeypatch):  # noqa: F811
    import web_ui.app as app_module

    app_module._NESTED_PROJECT_CACHE.clear()
    monkeypatch.setattr(app_module, "_get_projects_dir", lambda: voted.dir.parent)
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c


def test_the_page_and_its_state(client, voted):  # noqa: F811
    page = client.get("/book-review/votebook/findings")
    assert page.status_code == 200 and "findings_board.js" in page.get_data(as_text=True)
    assert client.get("/book-review/nosuchbook/findings").status_code == 404
    assert client.get("/api/project/nosuchbook/book-review/findings").status_code == 404
    assert client.get("/api/project/../book-review/findings").status_code in (400, 404)
    state = client.get(API).get_json()
    assert {c["key"] for c in state["cards"]} == {KEPT, RETR, FILT}
    assert str(voted.dir) not in json.dumps(state)


def test_both_pages_of_the_review_carry_the_same_toggle(client):
    import re

    def toggle(path):
        nav = re.search(r'<nav class="review-tabs".*?</nav>', client.get(path).get_data(as_text=True), re.S).group(0)
        return re.findall(r'<a href="([^"]+)"( aria-current="page")?>', nav)

    patterns, findings = "/book-review/votebook", "/book-review/votebook/findings"
    assert toggle(patterns) == [(patterns, ' aria-current="page"'), (findings, "")]
    assert toggle(findings) == [(patterns, ""), (findings, ' aria-current="page"')]


def test_the_state_is_gzipped_only_for_a_browser_that_takes_it(client):
    plain = client.get(API)
    assert "Content-Encoding" not in plain.headers
    assert "Content-Encoding" not in client.get(API, headers={"Accept-Encoding": "gzip;q=0"}).headers
    takes = {"Accept-Encoding": "gzip, deflate"}
    packed = client.get(API, headers=takes)
    assert packed.headers["Content-Encoding"] == "gzip" and "Accept-Encoding" in packed.headers["Vary"]
    assert int(packed.headers["Content-Length"]) == len(packed.data)
    assert json.loads(gzip.decompress(packed.data)) == plain.get_json()
    saved = client.post(API + "/choices", json={"choices": {KEPT: {"state": "dismiss"}}}, headers=takes)
    assert json.loads(gzip.decompress(saved.data))["counts"]["picked"] == 1


def test_every_string_the_script_uses_is_in_both_languages():
    import re
    from pathlib import Path

    from web_ui.i18n import STRINGS

    def shape(value):
        return {k: shape(v) for k, v in value.items()} if isinstance(value, dict) else None

    english, spanish = STRINGS["en"]["findings_js"], STRINGS["es"]["findings_js"]
    assert shape(english) == shape(spanish)
    script = Path("web_ui/static/findings_board.js").read_text(encoding="utf-8")
    assert set(re.findall(r"\bS\.(\w+)", script)) == set(english)


def test_picks_floors_and_resets_reply_with_the_new_state(client):
    state = client.post(API + "/choices", json={"choices": {KEPT: {"state": "dismiss"}}}).get_json()
    assert state["moved"] == [] and state["counts"]["picked"] == 1
    state = client.post(API + "/choices", json={"reset": [KEPT, 3]}).get_json()
    assert state["counts"]["picked"] == 0
    state = client.post(API + "/choices", json={"floors": {"editorial": 0.6}}).get_json()
    assert state["floors"]["by_type"]["editorial"]["floor"] == 0.6


@pytest.mark.parametrize("body", [
    [], "x", {"floors": []}, {"floors": {"editorial": 9}},
    {"choices": {"no-such-card": {"state": "apply"}}}, {"choices": {KEPT: "apply"}},
    {"choices": {KEPT: {"state": "maybe"}}},
])
def test_a_bad_choices_body_is_refused_and_saves_nothing(client, voted, body):  # noqa: F811
    assert client.post(API + "/choices", json=body).status_code == 400
    assert fboard.load(voted.dir)["choices"] == {} and fboard.load(voted.dir)["floors"] == {}


def test_a_wording_that_is_not_a_name_falls_back(client):
    reply = client.post(API + "/choices", json={"choices": {KEPT: {"state": "apply", "wording": []}}})
    assert reply.status_code == 200


def test_approval_takes_only_the_board_that_was_drawn(client, voted):  # noqa: F811
    for body in ({}, [], {"fingerprint": 3}):
        assert client.post(API + "/approve", json=body).status_code == 400
    # What a form on another site could send.
    assert client.post(API + "/approve", data={"x": "1"}).status_code == 400
    assert fboard.load(voted.dir)["approved"] is None

    drawn = client.get(API).get_json()["fingerprint"]
    fboard.save(voted.dir, {KEPT: {"state": "dismiss"}})  # another tab
    stale = client.post(API + "/approve", json={"fingerprint": drawn})
    assert stale.status_code == 409 and fboard.load(voted.dir)["approved"] is None

    drawn = client.get(API).get_json()["fingerprint"]
    state = client.post(API + "/approve", json={"fingerprint": drawn}).get_json()
    assert state["approved"] and not state["approved"].get("stale")
    assert fboard.approved_choices(voted.dir)[1] is None
    assert client.post(API + "/approve", json={"withdraw": True}).get_json()["approved"] is None


def test_an_unreadable_board_is_an_error_not_an_empty_page(client, voted):  # noqa: F811
    fboard.board_path(voted.dir).write_text('{"choi', encoding="utf-8")
    for reply in (client.get(API), client.post(API + "/choices", json={"choices": {KEPT: {"state": "apply"}}}),
                  client.post(API + "/approve", json={"fingerprint": "x"})):
        assert reply.status_code == 500 and "cannot be read" in reply.get_json()["error"]
        assert str(voted.dir) not in reply.get_data(as_text=True)


@pytest.fixture
def phone(client):
    """The real page in a phone-sized headless browser, served by the test client."""
    from urllib.parse import urlsplit

    api = pytest.importorskip("playwright.sync_api")

    def serve(route):
        asked = route.request
        # Not `client` itself: it holds its last request's context open, and
        # Playwright calls back from another one.
        reply = client.application.test_client().open(
            urlsplit(asked.url).path, method=asked.method, data=asked.post_data,
            headers={"Content-Type": "application/json"})
        route.fulfill(status=reply.status_code, content_type=reply.content_type, body=reply.data)

    with api.sync_playwright() as pw:
        browser = None
        for channel in (None, "chrome"):
            try:
                browser = pw.chromium.launch(channel=channel)
                break
            except api.Error:
                continue
        if browser is None:
            pytest.skip("no Chromium to run the page in")
        try:
            page = browser.new_page(viewport={"width": 390, "height": 500})
            page.set_default_timeout(60_000)  # a busy machine is slow, not wrong
            page.route("**/*", serve)
            page.goto("http://board.test/book-review/votebook/findings")
            page.wait_for_selector(".fb-controls")
            yield page
        finally:
            browser.close()


def test_a_pick_leaves_the_page_where_it_was(phone, voted):  # noqa: F811
    phone.locator(".fb-controls .fb-chips").first.locator("button").first.click()  # suggested: all
    phone.wait_for_function("document.querySelectorAll('.fb-card').length === 3")
    before = phone.evaluate("""() => {
        const pick = [...document.querySelectorAll('.fb-seg-dismiss')].pop();
        pick.scrollIntoView({ block: 'center' });
        const at = scrollY;
        pick.click();
        return at;
    }""")
    assert before > 200
    phone.wait_for_function("document.getElementById('fb-bar-save').textContent === 'Saved'")
    assert abs(phone.evaluate("scrollY") - before) < 5
    assert len(fboard.load(voted.dir)["choices"]) == 1


def test_quick_picks_show_at_once_and_go_out_together(phone, voted):  # noqa: F811
    saves = []
    phone.on("request", lambda r: saves.append(r.post_data_json) if r.url.endswith("/choices") else None)
    phone.locator(".fb-controls .fb-chips").first.locator("button").first.click()  # suggested: all
    phone.wait_for_function("document.querySelectorAll('.fb-card').length === 3")
    shown = phone.evaluate("""() => [...document.querySelectorAll('.fb-card')].map(card => card.id).map(id => {
        const card = () => document.getElementById(id);
        card().querySelector('.fb-seg-dismiss').click();
        return card().querySelectorAll('.fb-seg-dismiss.is-picked').length;
    })""")
    assert shown == [1, 1, 1]  # before any reply
    phone.wait_for_function("document.getElementById('fb-bar-save').textContent === 'Saved'")
    assert [len(save["choices"]) for save in saves] == [1, 2]
    assert {c["state"] for c in fboard.load(voted.dir)["choices"].values()} == {"dismiss"}
    assert set(fboard.load(voted.dir)["choices"]) == {KEPT, RETR, FILT}
