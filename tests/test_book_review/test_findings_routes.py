"""The findings page's routes: what they refuse, and that an approval is of what was drawn."""

from __future__ import annotations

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
