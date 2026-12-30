"""The operator's harness defaults file and the per-book snapshot it seeds.

The file decides how much of a translate-harness run proceeds unasked, so the
failure modes that matter are: a broken user file silently read as the manual
example, a typo accepted as a value, and a file edit changing a book already in
flight.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.harness import defaults as hd
from src.harness import flow, state
from src.harness_guard import HarnessValidationError

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / ".claude" / "skills" / "translate-harness"


@pytest.fixture
def book(tmp_path):
    (tmp_path / "source.txt").write_text("hello", encoding="utf-8")
    state.ensure_harness_dir(tmp_path)
    return tmp_path


@pytest.fixture
def user_file(tmp_path, monkeypatch):
    """Point the user file at a temp path; returns a writer."""
    path = tmp_path / "harness_defaults.json"
    monkeypatch.setattr(hd, "DEFAULTS_FILE", path)

    def write(doc):
        path.write_text(json.dumps(doc) if not isinstance(doc, str) else doc,
                        encoding="utf-8")
        return path
    return write


def _semi_auto() -> dict:
    return json.loads(hd.SEMI_AUTO_EXAMPLE_FILE.read_text(encoding="utf-8"))


# ── the shipped examples ────────────────────────────────────────────────────

@pytest.mark.parametrize("path", [hd.MANUAL_EXAMPLE_FILE, hd.SEMI_AUTO_EXAMPLE_FILE])
def test_both_examples_validate(path):
    assert hd.validate(json.loads(path.read_text(encoding="utf-8"))) == []


def test_manual_example_asks_everywhere():
    """The fallback must reproduce the pre-defaults behaviour: no auto step, no pin."""
    resolved, source = hd.load_defaults()
    assert source == hd.MANUAL_EXAMPLE_FILE.name
    assert all(v == hd.ASK for v in resolved["translate"].values())
    assert all(v == hd.ASK for v in resolved["review"].values())
    flow_block = dict(resolved["flow"])
    assert flow_block.pop("glossary_approval_starts_sample") is False
    assert all(v == hd.ASK for v in flow_block.values())
    assert hd.config_writes(resolved) == {}


def test_examples_cover_every_schema_key():
    for path in (hd.MANUAL_EXAMPLE_FILE, hd.SEMI_AUTO_EXAMPLE_FILE):
        doc = json.loads(path.read_text(encoding="utf-8"))
        for section, keys in hd.SCHEMA.items():
            present = {k for k in doc[section] if not k.startswith("_")}
            assert present == set(keys), (path.name, section)


def test_every_flow_key_is_documented_in_the_skill_reference():
    text = (SKILL / "references" / "defaults.md").read_text(encoding="utf-8")
    for section, keys in hd.SCHEMA.items():
        for key in keys:
            assert f"`{section}.{key}`" in text, f"{section}.{key} undocumented"


# ── loading ─────────────────────────────────────────────────────────────────

def test_user_file_wins_over_the_example(user_file):
    user_file(_semi_auto())
    resolved, source = hd.load_defaults()
    assert source == "harness_defaults.json"
    assert resolved["translate"]["backend"] == "headless"


def test_a_partial_user_file_falls_back_to_ask_for_missing_keys(user_file):
    user_file({"version": 1, "translate": {"backend": "headless"}})
    resolved, _ = hd.load_defaults()
    assert resolved["translate"]["backend"] == "headless"
    assert resolved["translate"]["worker_model"] == hd.ASK
    assert resolved["flow"]["style_questions"] == hd.ASK


def test_a_broken_user_file_is_an_error_not_a_silent_fallback(user_file):
    user_file("{not json")
    with pytest.raises(hd.DefaultsError, match="harness_defaults.json"):
        hd.load_defaults()


def test_validation_names_each_bad_key():
    problems = hd.validate({
        "version": 1,
        "translate": {"backend": "metered", "window": 0},
        "flow": {"style_question": "ask", "sample_size": "first few"},
        "bogus": {},
    })
    text = "\n".join(problems)
    assert "translate.backend" in text and "translate.window" in text
    assert "flow.style_question: unknown key" in text
    assert "flow.sample_size" in text
    assert "bogus: unknown section" in text


def test_validation_hardening():
    # A list where a choice belongs names the key instead of raising TypeError.
    problems = hd.validate({"translate": {"backend": ["headless"]}})
    assert problems and problems[0].startswith("translate.backend")
    assert hd.validate({"version": True}) and hd.validate({"version": 1.0})
    for bad in ("0", "4-2", "1,0-3"):
        assert hd.validate({"flow": {"sample_size": bad}}), bad
    assert hd.validate({"translate": {"worker_model": "grok&calc"}})
    with pytest.raises(hd.DefaultsError, match="translate.worker_model"):
        hd.parse_sets(["translate.worker_model=grok&calc"])
    out = hd.parse_sets(["flow.sample_size=1 - 4", "translate.worker_model=ASK"])
    assert out == {"flow": {"sample_size": "1-4"}, "translate": {"worker_model": hd.ASK}}


def test_comment_keys_are_ignored():
    assert hd.validate({"_about": "x", "flow": {"_about": "y", "synthesis": "auto"}}) == []


# ── --set ───────────────────────────────────────────────────────────────────

def test_parse_sets_coerces_and_validates():
    out = hd.parse_sets(["flow.sample_size=4", "review.concurrency=5",
                         "translate.worker_thinking=false"])
    assert out == {"flow": {"sample_size": "4"}, "review": {"concurrency": 5},
                   "translate": {"worker_thinking": False}}
    with pytest.raises(hd.DefaultsError, match="flow.synthesis"):
        hd.parse_sets(["flow.synthesis=sometimes"])
    with pytest.raises(hd.DefaultsError, match="section.key=value"):
        hd.parse_sets(["synthesis"])


def test_the_semi_auto_recipe_votes_on_the_repo_default_model():
    from src.book_review import vote

    review = _semi_auto()["review"]
    assert review["vote_headless_cli"] == vote.DEFAULT_VOTE_CLI
    assert review["vote_worker_model"] == vote.DEFAULT_VOTE_MODEL[vote.DEFAULT_VOTE_CLI]


# ── apply and the snapshot ─────────────────────────────────────────────────

def test_apply_writes_the_book_keys_and_the_snapshot(book, user_file):
    user_file(_semi_auto())
    out = flow.defaults(str(book), apply=True, sets=["flow.sample_size=1-4"])
    cfg = state.load_config(book)
    assert cfg["backend"] == "headless"
    assert cfg["headless_cli"] == "claude"
    assert cfg["worker_model"] == "claude-sonnet-5-6"
    assert cfg["worker_thinking"] is False
    assert cfg["headless_effort_translate"] == "high"
    assert (cfg["parallelism"], cfg["parallel_window"], cfg["batch_size"]) == ("chapter", 3, 3)
    assert cfg["review_headless_cli"] == "cursor"
    assert cfg["review_worker_model"] == "grok-4.7-medium"
    assert cfg["review_concurrency"] == 5
    snap = cfg[hd.APPLIED_KEY]
    assert snap["source"] == "harness_defaults.json"
    assert snap["flow"]["sample_size"] == "1-4"
    assert snap["overrides"] == {"flow": {"sample_size": "1-4"}}
    assert out["applied"] is True
    row = next(r for r in out["sheet"] if r["key"] == "flow.sample_size")
    assert row["source"] == "book override"


def test_preview_writes_nothing(book, user_file):
    user_file(_semi_auto())
    before = state.load_config(book)
    out = flow.defaults(str(book))
    assert out["applied"] is False and out["config_writes"]["backend"] == "headless"
    assert state.load_config(book) == before


def test_a_file_edit_after_apply_does_not_change_the_book(book, user_file):
    user_file(_semi_auto())
    flow.defaults(str(book), apply=True)
    edited = _semi_auto()
    edited["flow"]["synthesis"] = "skip"
    user_file(edited)
    block = flow.status(str(book))["defaults"]
    assert block["applied"] is True and block["flow"]["synthesis"] == "auto"


def test_reapply_keeps_earlier_overrides_unless_reset(book, user_file):
    user_file(_semi_auto())
    flow.defaults(str(book), apply=True, sets=["flow.sample_size=1-6"])
    flow.defaults(str(book), apply=True, sets=["review.concurrency=3"])
    snap = state.load_config(book)[hd.APPLIED_KEY]
    assert snap["flow"]["sample_size"] == "1-6" and snap["review"]["concurrency"] == 3
    flow.defaults(str(book), apply=True, reset=True)
    snap = state.load_config(book)[hd.APPLIED_KEY]
    assert snap["flow"]["sample_size"] == "recommended" and snap["overrides"] == {}


def test_skipping_a_book_review_turns_its_router_key_off(book, user_file):
    doc = _semi_auto()
    doc["flow"]["book_review_after_sample"] = "skip"
    user_file(doc)
    flow.defaults(str(book), apply=True)
    assert state.load_config(book)["book_review_canary"] == "off"


def test_reapply_starts_from_the_snapshot_not_the_file(book, user_file):
    user_file(_semi_auto())
    flow.defaults(str(book), apply=True)
    edited = _semi_auto()
    edited["flow"]["synthesis"] = "skip"
    user_file(edited)
    flow.defaults(str(book), apply=True, sets=["review.concurrency=3"])
    snap = state.load_config(book)[hd.APPLIED_KEY]
    assert snap["flow"]["synthesis"] == "auto" and snap["review"]["concurrency"] == 3
    assert snap["source"] == "harness_defaults.json"
    flow.defaults(str(book), apply=True, reset=True)
    assert state.load_config(book)[hd.APPLIED_KEY]["flow"]["synthesis"] == "skip"


def test_reapply_undoes_a_pin_the_earlier_apply_wrote(book, user_file):
    doc = _semi_auto()
    doc["flow"]["book_review_after_sample"] = "skip"
    user_file(doc)
    flow.defaults(str(book), apply=True)
    assert state.load_config(book)["book_review_canary"] == "off"

    out = flow.defaults(str(book), apply=True, sets=[
        "flow.book_review_after_sample=auto", "translate.backend=ask"])
    cfg = state.load_config(book)
    assert "book_review_canary" not in cfg and "backend" not in cfg
    assert set(out["config_removals"]) == {"book_review_canary", "backend"}


def test_reapply_keeps_a_value_changed_since_by_config_set(book, user_file):
    user_file(_semi_auto())
    flow.defaults(str(book), apply=True)
    flow.config_set(str(book), key="backend", value="subagent")
    preview = flow.defaults(str(book), sets=["translate.backend=ask"])
    assert "backend" not in preview["config_removals"]
    flow.defaults(str(book), apply=True, sets=["translate.backend=ask"])
    assert state.load_config(book)["backend"] == "subagent"


def test_a_broken_file_surfaces_as_a_validation_error(book, user_file):
    user_file({"version": 1, "flow": {"synthesis": "maybe"}})
    with pytest.raises(HarnessValidationError, match="flow.synthesis"):
        flow.defaults(str(book))


# ── status ──────────────────────────────────────────────────────────────────

def test_manual_mode_owes_no_gate_0(book):
    """The manual example decides nothing, so it must not add a pause."""
    block = flow.status(str(book))["defaults"]
    assert block["applied"] is False and block["gate0"] is False
    assert block["source"] == hd.MANUAL_EXAMPLE_FILE.name
    assert "next" not in block
    assert "defaults" in flow.OUTPUT_SCHEMAS["status"]


def test_a_pinning_file_owes_gate_0_until_applied(book, user_file):
    user_file(_semi_auto())
    block = flow.status(str(book))["defaults"]
    assert block["gate0"] is True and "Gate 0" in block["next"]
    flow.defaults(str(book), apply=True)
    block = flow.status(str(book))["defaults"]
    assert block["applied"] is True and block["gate0"] is False


def test_a_book_already_started_owes_no_gate_0(book, user_file):
    """--apply would re-pin backend and model mid-book, so Gate 0 is only offered."""
    user_file(_semi_auto())
    block = hd.status_block(state.load_config(book), started=True)
    assert block["gate0"] is False and block["gate0_optional"] is True
    assert "optional" in block["next"]
    assert hd.status_block(state.load_config(book))["gate0"] is True


def test_status_survives_a_broken_user_file(book, user_file):
    user_file("{")
    block = flow.status(str(book))["defaults"]
    assert block["applied"] is False and "error" in block


def test_defaults_payload_keys_are_in_its_schema(book):
    out = flow.defaults(str(book))
    assert not set(out) - set(flow.OUTPUT_SCHEMAS["defaults"])


# ── the review pins ─────────────────────────────────────────────────────────

def test_config_set_accepts_the_review_keys(book):
    flow.config_set(str(book), key="review_headless_cli", value="cursor")
    flow.config_set(str(book), key="review_worker_model", value="grok-4.7-medium")
    flow.config_set(str(book), key="review_concurrency", value="5")
    cfg = state.load_config(book)
    assert (cfg["review_headless_cli"], cfg["review_worker_model"],
            cfg["review_concurrency"]) == ("cursor", "grok-4.7-medium", 5)
    with pytest.raises(HarnessValidationError, match="at least 1"):
        flow.config_set(str(book), key="review_concurrency", value="0")


def test_review_pins_fill_unset_flags_only():
    from src.harness.profile import review_pins

    cfg = {"review_headless_cli": "cursor", "review_worker_model": "grok-4.7-medium"}
    assert review_pins(cfg, None, "cli", None, "cli") == (
        "cursor", "review-config", "grok-4.7-medium", "review-config")
    # A flag wins, and a Claude flag never inherits the Cursor model.
    assert review_pins(cfg, "claude", "cli", None, "cli") == ("claude", "cli", None, "cli")
    assert review_pins(cfg, None, "cli", "sonnet", "cli") == (
        "cursor", "review-config", "sonnet", "cli")
    assert review_pins({}, None, "cli", None, "cli") == (None, "cli", None, "cli")


@pytest.mark.parametrize("pinned_cli", [None, "auto"])
def test_review_model_needs_a_pinned_review_cli(pinned_cli):
    """Without a real review CLI the model would ride on whatever CLI runs."""
    from src.harness.profile import review_pins

    cfg = {"review_worker_model": "grok-4.7-medium"}
    if pinned_cli:
        cfg["review_headless_cli"] = pinned_cli
    assert review_pins(cfg, "claude", "cli", None, "cli") == ("claude", "cli", None, "cli")
    assert review_pins(cfg, None, "cli", None, "cli") == (None, "cli", None, "cli")


def test_judges_and_synthesis_resolve_on_the_review_pins(book):
    from src.harness.profile import resolve_profile

    cfg = state.load_config(book)
    cfg.update(review_headless_cli="cursor", review_worker_model="grok-4.7-medium")
    state.save_config(book, cfg)
    for command in ("judges", "book_review"):
        prof = resolve_profile(book, command=command, env={"CLAUDECODE": "1"},
                               check_binary=False)
        assert (prof.cli, prof.cli_source) == ("cursor", "review-config")
        assert prof.worker_model == "grok-4.7-medium"
    translate = resolve_profile(book, command="translate", env={"CLAUDECODE": "1"},
                                check_binary=False)
    assert translate.cli == "claude"


def test_estimate_reads_the_review_width(book, monkeypatch):
    from src.book_review import judging

    monkeypatch.setattr(judging, "plan", lambda project_dir, judges=None: {
        "judges": ["dialogue"], "address_map": False, "owed": {}, "owed_chunks": {},
        "pending_pass2_chunks": 0, "nothing_to_do": True})
    monkeypatch.setattr(judging, "_profile", lambda *a: type(
        "P", (), {"to_payload": lambda self: {}})())
    flow.config_set(str(book), key="review_concurrency", value="5")
    out = judging.estimate(book)
    assert out["concurrency"] == 5 and out["concurrency_source"] == "config"
    out = judging.estimate(book, concurrency=8)
    assert out["concurrency"] == 8 and out["concurrency_source"] == "--concurrency"


def test_harness_cli_has_the_defaults_verb():
    from scripts.harness import _build_parser

    args = _build_parser().parse_args([
        "defaults", "--project", "x", "--apply",
        "--set", "flow.sample_size=1-4", "--set", "review.concurrency=5",
    ])
    assert args.apply and not args.reset
    assert args.sets == ["flow.sample_size=1-4", "review.concurrency=5"]
