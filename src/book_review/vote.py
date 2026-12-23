"""The findings vote: a model votes apply, abstain or dismiss on every open finding.

The judges and the coded checkers leave a book with hundreds of open findings,
and the ones a judge withdrew (editorial pass 2's ``retracted``) or never dared
report (pass 1's ``filtered``) are invisible to a person reading the reader.
This stage puts *all* of them on one board (:mod:`src.book_review.findings_board`)
with a vote pre-selected, so a person mostly confirms and occasionally overrules:

- every LLM judge finding (dialogue, address, editorial), kept, retracted or
  filtered, that no person has marked;
- every dictionary / grammar finding triage left live (``keep``, a ``suppress``
  under its floor, or not triaged yet);
- defects the voting model saw that no finding covers (``new_findings``).

``prepare`` -> ``fanout`` -> ``commit``, the shape of every headless wave:

- :func:`prepare` collects the findings and packs their chunks, whole and in book
  order, into jobs (up to :data:`MAX_FINDINGS_PER_JOB` findings or
  :data:`MAX_JOB_CHARS` of text) plus a shared preamble, under
  ``.harness/book_review/vote/``. A draft whose job body is unchanged is kept, so
  a re-prepare after a cut-off resumes. No spend.
- :func:`fanout` runs the jobs as one headless wave on the vote's own pins
  (``vote_headless_cli`` / ``vote_worker_model``, else Claude Opus): the judges
  should not grade their own findings.
- :func:`commit` validates every vote against the chunk text as it is now and
  merges it into ``votes.json``: a vote scoped to some chapters keeps the others'
  cards, a job with no draft keeps the votes its cards already had, and the vote's
  own findings stay until decided. The file it replaces is kept in
  ``votes_previous/``. No spend, and nothing in the book changes.

**The floors are uncalibrated.** One floor per finding type (the card's
``judge``: editorial, dialogue, address, dictionary, grammar, and ``harness`` for
the vote's own findings) decides where a card starts, for apply and dismiss
alike. :data:`DEFAULT_FLOOR` was set by hand on 2026-12-20 at 0.80 and lowered to
0.65 on 2026-12-22, when 0.80 left 231 of 498 cards on abstain (58 at 0.65);
:data:`FLOORS` holds any type whose repo default differs. A book overrides any of
them on the findings page (``findings_board.json`` ``floors``). The board logs
every override (``findings_board_history.jsonl``); move the repo defaults only
with a replay of those rows.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from src.book_review import review_dir, write_json_atomic

COMMAND = "book_review_vote"
TEMPLATE = "book_review_vote.txt"
LOCK_KIND = "book-review-vote"

CLI_CONFIG_KEY = "vote_headless_cli"
MODEL_CONFIG_KEY = "vote_worker_model"
#: Where the vote runs when the book pins nothing: a different family from the
#: review judges (usually Grok on Cursor), so a judge never grades itself.
DEFAULT_VOTE_CLI = "claude"
DEFAULT_VOTE_MODEL = {"claude": "claude-opus-5-5"}

VERDICT_APPLY = "apply"
VERDICT_ABSTAIN = "abstain"
VERDICT_DISMISS = "dismiss"
VERDICTS = (VERDICT_APPLY, VERDICT_ABSTAIN, VERDICT_DISMISS)

#: Uncalibrated (2026-12-20; lowered from 0.80 on 2026-12-22). An apply or dismiss
#: vote at or above its type's floor starts the card on that verdict; anything
#: else starts on abstain.
DEFAULT_FLOOR = 0.65
#: Repo defaults for the types whose floor is not :data:`DEFAULT_FLOOR`, keyed on
#: the card's ``judge``. A book's own floors (set on the findings page) win.
FLOORS: dict[str, float] = {}
#: The range a floor may be set in: below 0.5 a vote would outweigh its own doubt.
FLOOR_MIN, FLOOR_MAX = 0.5, 1.0

MAX_FINDINGS_PER_JOB = 40
#: Source + translation characters per job (about 15k tokens of text).
MAX_JOB_CHARS = 60_000
MAX_NEW_FINDINGS = 5
DEFAULT_CONCURRENCY = 5
#: A wave longer than this does not fit one background command.
BACKGROUND_CAP_S = 7200
#: Output tokens a vote costs, for the estimate (reason + an occasional wording).
OUTPUT_TOKENS_PER_CARD = 70
#: The note on a card no job voted on; it starts on abstain.
NO_VOTE = "no vote (job missing or skipped this finding)"
#: Replaced ``votes.json`` files kept in ``votes_previous/``.
KEEP_PREVIOUS = 10

#: Coded checkers whose surviving findings go on the board.
CODED = ("dictionary", "grammar")


# ── paths ────────────────────────────────────────────────────────────────────

def vote_dir(project_dir: Path) -> Path:
    return review_dir(project_dir) / "vote"


def _manifest_path(project_dir: Path) -> Path:
    return vote_dir(project_dir) / "manifest.json"


def votes_path(project_dir: Path) -> Path:
    return review_dir(project_dir) / "votes.json"


def decisions_path(project_dir: Path) -> Path:
    """Every board decision applied, one row per card, append-only."""
    return review_dir(project_dir) / "findings_decisions.jsonl"


def _error(message: str, **extra: Any) -> dict[str, Any]:
    return {"status": "error", "error": message, **extra}


def latest_decisions(project_dir: Path) -> dict[str, dict[str, Any]]:
    """Card key -> the last decision row written for it."""
    path = decisions_path(project_dir)
    out: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("key"):
            out[row["key"]] = row
    return out


def is_decided(decisions: dict[str, dict[str, Any]], key: str, chunk_id: str) -> bool:
    """Whether an earlier board applied or dismissed this card.

    Rows written before keys carried their chunk (2026-12-23) match on the key
    without it, and only for the chunk the row names.
    """
    row = decisions.get(key)
    if row is None and "@" in key:
        row = decisions.get(key.rsplit("@", 1)[0])
        if row is not None and row.get("chunk_id") != chunk_id:
            row = None
    return (row or {}).get("action") in ("applied", "dismissed")


def load_votes(project_dir: Path) -> Optional[dict[str, Any]]:
    try:
        doc = json.loads(votes_path(project_dir).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


# ── the profile ──────────────────────────────────────────────────────────────

def resolve_vote_profile(project_dir: Path, *, cli: Optional[str] = None,
                         worker_model: Optional[str] = None, effort: Optional[str] = None,
                         cfg: Optional[dict] = None):
    """The vote's CLI and model, over three rungs each: flag, book pin, default.

    The model pin is used only on the CLI it was pinned with, so ``--cli
    cursor`` never inherits a Claude model id.
    """
    from src.harness import state as hstate
    from src.harness.profile import resolve_profile, usage_log_for

    project_dir = Path(project_dir)
    cfg = hstate.load_config(project_dir) if cfg is None else cfg
    flag_cli = (cli or "").strip().lower()
    pinned_cli = str(cfg.get(CLI_CONFIG_KEY) or "").strip().lower()
    if flag_cli in hstate.HEADLESS_CLIS:
        cli_name, cli_source = flag_cli, "cli"
    elif pinned_cli in hstate.HEADLESS_CLIS:
        cli_name, cli_source = pinned_cli, "config"
    else:
        cli_name, cli_source = DEFAULT_VOTE_CLI, "repo-default"

    model, model_source = (worker_model or "").strip() or None, "cli"
    if not model:
        pinned_model = str(cfg.get(MODEL_CONFIG_KEY) or "").strip()
        pinned_on = pinned_cli if pinned_cli in hstate.HEADLESS_CLIS else DEFAULT_VOTE_CLI
        if pinned_model and pinned_on == cli_name:
            model, model_source = pinned_model, "config"
        elif DEFAULT_VOTE_MODEL.get(cli_name):
            model, model_source = DEFAULT_VOTE_MODEL[cli_name], "repo-default"
    return resolve_profile(
        project_dir, command=COMMAND, cli=cli_name, cli_source=cli_source,
        worker_model=model, worker_model_source=model_source if model else "cli",
        effort=effort, effort_source="cli", cfg=cfg,
        usage_log=usage_log_for(project_dir, COMMAND),
    )


# ── collect ──────────────────────────────────────────────────────────────────

def card_key(judge: str, *, issue_key: Optional[str] = None, finding_key: Optional[str] = None,
             chunk_id: str = "", status: str = "", excerpt: str = "", suggestion: str = "") -> str:
    """A key that survives a re-judge where the judge gives one, else a content hash.

    The judge's key names a rule and its words, not a place, so the chunk is part
    of ours: the same words in two chunks are two cards.
    """
    stable = issue_key or finding_key
    if stable:
        return f"{judge}:{stable}@{chunk_id}"
    digest = hashlib.sha1("|".join((judge, chunk_id, status, excerpt, suggestion)).encode("utf-8"))
    return f"{judge}:{digest.hexdigest()[:12]}"


def _splice(excerpt: str, suggestion: str, text: str, message: str = "", severity: str = "") -> str:
    """``ok`` when the suggestion splices in as written, else the reason it does not."""
    from src.judges.fixes import ProposedFix, classify_fix

    fix = classify_fix({"location": excerpt, "suggestion": suggestion, "message": message,
                        "severity": severity or "warning"}, text)
    return "ok" if isinstance(fix, ProposedFix) else fix.reason


def _why(finding) -> Optional[str]:
    raw = finding.raw or {}
    if finding.status == "retracted":
        return str(raw.get("reason") or "") or None
    if finding.status.startswith("filtered"):
        reason = raw.get("drop_reason") or finding.status.split(":", 1)[-1]
        conf = raw.get("confidence")
        return f"{reason}" + (f" (judge confidence {conf})" if conf else "")
    return None


def collect(project_dir: Path, *, chapters: Optional[list[str]] = None) -> tuple[list[dict], dict]:
    """Every open finding as a card, and why the rest were passed over.

    A card is ``{key, source, judge, status, why, chunk_id, chapter_id, rule,
    category, severity, message, excerpt, suggestion, splice, issue_index?,
    issue_key?}``. ``source`` is ``judge`` or ``coded``. ``splice`` says whether
    the finding's own suggestion applies as written.
    """
    from src.book_review.corpus import load_book
    from src.triage import findings as tfindings

    project_dir = Path(project_dir)
    wanted = set(chapters) if chapters else None
    corpus = load_book(project_dir)
    decided = latest_decisions(project_dir)
    skipped = {"marked": 0, "decided": 0, "text_changed": 0, "no_excerpt": 0}
    cards: list[dict[str, Any]] = []
    seen: set[str] = set()

    for f in corpus.findings:
        if wanted is not None and f.chapter_id not in wanted:
            continue
        if f.mark:
            skipped["marked"] += 1
            continue
        excerpt = (f.location or "").strip()
        if not excerpt:
            skipped["no_excerpt"] += 1
            continue
        chunk = corpus.chunks.get(f.chunk_id)
        text = chunk.translated_text if chunk else ""
        if excerpt not in text:
            # The text moved on since the judge read it: nothing left to decide.
            skipped["text_changed"] += 1
            continue
        raw = f.raw or {}
        suggestion = f.suggestion.strip()
        key = card_key(f.judge, issue_key=f.issue_key if f.status == "kept" else None,
                       finding_key=raw.get("finding_key"), chunk_id=f.chunk_id,
                       status=f.status, excerpt=excerpt, suggestion=suggestion)
        if key in seen:
            continue
        seen.add(key)
        if is_decided(decided, key, f.chunk_id):
            skipped["decided"] += 1
            continue
        issue_index = None
        if f.status == "kept":
            try:
                issue_index = int(f.id.rsplit(":", 1)[-1])
            except ValueError:
                issue_index = None
        cards.append({
            "key": key, "source": "judge", "judge": f.judge, "status": f.status,
            "why": _why(f), "chunk_id": f.chunk_id, "chapter_id": f.chapter_id,
            "rule": f.rule, "category": f.category, "severity": f.severity,
            "message": f.message, "excerpt": excerpt, "suggestion": suggestion,
            "splice": _splice(excerpt, suggestion, text, f.message, f.severity or "")
            if suggestion else "no_suggestion",
            "issue_index": issue_index, "issue_key": f.issue_key,
        })

    items, tskips = tfindings.collect_book(project_dir, chapters=chapters,
                                           eval_names=CODED, surviving=True)
    skipped["coded_triage_suppressed"] = tskips.get("triage_suppressed", 0)
    skipped["coded_marked"] = tskips.get("dismissed", 0) + tskips.get("ignored", 0)
    for reason in ("unanchored", "stale_moved", "no_evaluation"):
        skipped[f"coded_{reason}"] = tskips.get(reason, 0)
    for item in items:
        key = card_key(item["eval_name"], issue_key=item["issue_key"], chunk_id=item["chunk_id"])
        if key in seen:
            continue
        seen.add(key)
        if is_decided(decided, key, item["chunk_id"]):
            skipped["decided"] += 1
            continue
        chunk = corpus.chunks.get(item["chunk_id"])
        text = chunk.translated_text if chunk else ""
        suggestion = item.get("suggestion")
        if isinstance(suggestion, list):
            suggestion = suggestion[0] if suggestion else ""
        suggestion = str(suggestion or "").strip()
        excerpt = item.get("match") or item.get("term") or ""
        triage = item.get("triage")
        why = None
        if triage:
            why = (f"triage {triage.get('verdict')} at {triage.get('confidence')}: "
                   f"{triage.get('reason') or ''}").strip()
        cards.append({
            "key": key, "source": "coded", "judge": item["eval_name"],
            "status": "triage_kept" if triage else "untriaged", "why": why,
            "chunk_id": item["chunk_id"], "chapter_id": _chapter_of(item["chunk_id"]),
            "rule": item.get("rule_id") or "", "category": None, "severity": None,
            "message": item.get("message") or "", "excerpt": excerpt,
            "suggestion": suggestion,
            "splice": _splice(excerpt, suggestion, text, item.get("message") or "")
            if suggestion and excerpt else "no_suggestion",
            "sentences": item.get("sentences") or [],
            "issue_index": item.get("issue_index"), "issue_key": item["issue_key"],
            "char_start": item.get("char_start"),
        })
    cards.sort(key=lambda c: (c["chapter_id"], c["chunk_id"], c["source"], c["judge"], c["key"]))
    return cards, skipped


_CHAPTER_RE = re.compile(r"(chapter_\d+)")


def _chapter_of(chunk_id: str) -> str:
    match = _CHAPTER_RE.search(chunk_id or "")
    return match.group(1) if match else chunk_id


# ── jobs ─────────────────────────────────────────────────────────────────────

def _jobs(cards: list[dict], chunks: Optional[dict] = None) -> list[dict[str, Any]]:
    """Pack chunks with findings, in book order, into jobs.

    A job holds whole chunks (the English and Spanish of each, so every finding is
    read in place) until it would pass :data:`MAX_FINDINGS_PER_JOB` findings or
    :data:`MAX_JOB_CHARS` of text. A book whose findings are thin spreads one or
    two per chapter, and a job per chapter would pay the per-job overhead for each.
    """
    by_chunk: dict[str, list[dict]] = {}
    for card in cards:
        by_chunk.setdefault(card["chunk_id"], []).append(card)

    def size(chunk_id: str) -> int:
        chunk = (chunks or {}).get(chunk_id)
        return len(chunk.source_text) + len(chunk.translated_text) if chunk else 0

    jobs: list[dict[str, Any]] = []
    current: dict[str, Any] = {"chunks": [], "cards": [], "chars": 0}
    for chunk_id in sorted(by_chunk, key=lambda c: (_chapter_of(c), c)):
        chunk_cards, chars = by_chunk[chunk_id], size(chunk_id)
        if current["cards"] and (len(current["cards"]) + len(chunk_cards) > MAX_FINDINGS_PER_JOB
                                 or current["chars"] + chars > MAX_JOB_CHARS):
            jobs.append(current)
            current = {"chunks": [], "cards": [], "chars": 0}
        current["chunks"].append(chunk_id)
        current["cards"].extend(chunk_cards)
        current["chars"] += chars
    if current["cards"]:
        jobs.append(current)
    seen: dict[str, int] = {}
    for job in jobs:
        chapters = list(dict.fromkeys(_chapter_of(c) for c in job["chunks"]))
        job["chapter_id"] = chapters[0]
        job["chapters"] = chapters
        base = chapters[0] if len(chapters) == 1 else f"{chapters[0]}-to-{chapters[-1].split('_')[-1]}"
        seen[base] = seen.get(base, 0) + 1
        job["id"] = base if seen[base] == 1 else f"{base}-{seen[base]}"
    return jobs


def _glossary_lines(glossary: list[dict], source: str) -> list[str]:
    low = source.lower()
    lines = []
    for term in glossary:
        english = str(term.get("english") or "").strip()
        head = re.sub(r"\s*\(.*?\)\s*$", "", english).split("/")[0].strip().lower()
        if not head or head not in low:
            continue
        line = f"- {english} → {term.get('spanish') or term.get('translation') or ''}"
        if term.get("note"):
            line += f"  (note: {term['note']})"
        lines.append(line)
    return lines


def _card_view(n: int, card: dict) -> dict[str, Any]:
    view = {"n": n, "judge": card["judge"], "status": card["status"], "chunk_id": card["chunk_id"],
            "rule": card["rule"], "message": card["message"], "excerpt": card["excerpt"]}
    for field in ("why", "category", "severity"):
        if card.get(field):
            view[field] = card[field]
    if card.get("suggestion"):
        view["suggestion"] = card["suggestion"]
    view["splice"] = card["splice"]
    if card.get("sentences"):
        view["sentences"] = card["sentences"]
    return view


def render_body(job: dict, chunks: dict, glossary: list[dict]) -> str:
    parts = [("CHAPTERS " if len(job["chapters"]) > 1 else "CHAPTER ") + ", ".join(job["chapters"]), ""]
    source_all = ""
    for chunk_id in job["chunks"]:
        chunk = chunks.get(chunk_id)
        if chunk is None:
            continue
        source_all += "\n" + chunk.source_text
        parts += [f"=== {chunk_id} — ENGLISH ===", chunk.source_text.strip(), "",
                  f"=== {chunk_id} — SPANISH ===", chunk.translated_text.strip(), ""]
    gloss = _glossary_lines(glossary, source_all)
    parts += ["GLOSSARY ENTRIES WHOSE KEY OCCURS IN THIS ENGLISH:", *(gloss or ["(none)"]), ""]
    views = [_card_view(i, c) for i, c in enumerate(job["cards"], start=1)]
    parts += [f"FINDINGS ({len(views)}), as JSON:", json.dumps(views, ensure_ascii=False, indent=1), ""]
    return "\n".join(parts)


def _review_context(project_dir: Path) -> str:
    """The book-level review so far: the signal headline and the synthesis picks."""
    lines = ["BOOK REVIEW SO FAR (patterns read across the whole book):"]
    try:
        signals = json.loads((review_dir(project_dir) / "signals.json").read_text(encoding="utf-8"))
        ranked = sorted(signals.get("signals") or [], key=lambda s: -float(s.get("score") or 0))
        for s in ranked[:12]:
            lines.append(f"- signal: {s.get('title')}")
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pass
    try:
        recs = json.loads((review_dir(project_dir) / "recommendations.json").read_text(encoding="utf-8"))
        for r in (recs.get("recommendations") or [])[:15]:
            lines.append(f"- proposed upstream fix (P{r.get('priority')}): {r.get('title')}")
    except (OSError, json.JSONDecodeError):
        pass
    if len(lines) == 1:
        lines.append("(none yet)")
    lines.append("A proposed fix is not applied yet; it may or may not be picked.")
    return "\n".join(lines)


def _dialogue_rules() -> str:
    try:
        return (Path(__file__).resolve().parents[2] / "prompts" / "dialogue.txt").read_text(encoding="utf-8")
    except OSError:
        return "(missing)"


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def plan(project_dir: Path, *, chapters: Optional[list[str]] = None) -> dict[str, Any]:
    """What a vote would cover. Reads, writes nothing."""
    from src.book_review.corpus import load_book

    cards, skipped = collect(project_dir, chapters=chapters)
    jobs = _jobs(cards, load_book(project_dir).chunks if cards else None)
    by: dict[str, dict[str, int]] = {"judge": {}, "status": {}}
    for c in cards:
        by["judge"][c["judge"]] = by["judge"].get(c["judge"], 0) + 1
        status = c["status"].split(":")[0]
        by["status"][status] = by["status"].get(status, 0) + 1
    return {"cards": len(cards), "jobs": len(jobs), "by_judge": by["judge"],
            "by_status": by["status"], "skipped": skipped,
            "chapters": sorted({c["chapter_id"] for c in cards}),
            "nothing_to_do": not cards}


def prepare(project_dir: Path, *, chapters: Optional[list[str]] = None, cli: Optional[str] = None,
            worker_model: Optional[str] = None, effort: Optional[str] = None) -> dict[str, Any]:
    """Render the jobs and the manifest. Keeps a draft whose job body is unchanged."""
    from src.book_review.corpus import load_book
    from src.book_review.evidence import estimate_tokens, preamble_context
    from src.judges.llm_io import load_template, prompt_version, render

    project_dir = Path(project_dir)
    cards, skipped = collect(project_dir, chapters=chapters)
    if not cards:
        return {"status": "ok", "jobs": 0, "cards": 0, "skipped": skipped, "nothing_to_do": True}
    corpus = load_book(project_dir)
    out_dir = vote_dir(project_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    preamble = render(load_template(TEMPLATE), {
        "book_context": preamble_context(corpus),
        "review_context": _review_context(project_dir),
        "dialogue_rules": _dialogue_rules(),
    })
    preamble_path = out_dir / "preamble.txt"
    preamble_changed = (not preamble_path.exists()
                        or preamble_path.read_text(encoding="utf-8") != preamble)
    preamble_path.write_text(preamble, encoding="utf-8")

    old_jobs = {}
    try:
        old = json.loads(_manifest_path(project_dir).read_text(encoding="utf-8"))
        old_jobs = {j["id"]: j for j in old.get("jobs") or [] if isinstance(j, dict)}
    except (OSError, json.JSONDecodeError):
        pass

    prof = resolve_vote_profile(project_dir, cli=cli, worker_model=worker_model, effort=effort)
    jobs_out = []
    resumed = 0
    live = set()
    for job in _jobs(cards, corpus.chunks):
        body = render_body(job, corpus.chunks, corpus.glossary)
        body_path = out_dir / f"{job['id']}.body.txt"
        draft_path = out_dir / f"{job['id']}.draft.json"
        body_path.write_text(body, encoding="utf-8")
        body_hash = _hash(body)
        previous = old_jobs.get(job["id"])
        keep = (not preamble_changed and previous and previous.get("body_hash") == body_hash
                and previous.get("worker_model") == prof.worker_model and _parsed_draft(draft_path))
        if keep:
            resumed += 1
        else:
            draft_path.unlink(missing_ok=True)
        live.add(draft_path.name)
        jobs_out.append({
            "id": job["id"], "chapter_id": job["chapter_id"], "chapters": job["chapters"],
            "chunks": job["chunks"],
            "cards": [c["key"] for c in job["cards"]],
            "body_path": str(body_path), "draft_path": str(draft_path),
            "body_hash": body_hash, "worker_model": prof.worker_model,
            "estimated_tokens": estimate_tokens(preamble) + estimate_tokens(body),
        })
    for stray in out_dir.glob("*.draft.json"):
        if stray.name not in live:
            stray.unlink(missing_ok=True)

    (out_dir / "cards.json").write_text(json.dumps({c["key"]: c for c in cards}, ensure_ascii=False,
                                                   indent=1), encoding="utf-8")
    manifest = {
        "project": project_dir.name,
        "prepared_at": datetime.now().isoformat(timespec="seconds"),
        "prompt_version": prompt_version(TEMPLATE),
        "preamble_path": str(preamble_path),
        "worker_model": prof.worker_model,
        "cli": prof.cli,
        "effort": prof.effort,
        "chapters": chapters,
        "jobs": jobs_out,
    }
    _manifest_path(project_dir).write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                           encoding="utf-8")
    todo = [j for j in jobs_out if not _parsed_draft(Path(j["draft_path"]))]
    return {
        "status": "ok", "cards": len(cards), "jobs": len(jobs_out), "resumed_drafts": resumed,
        "todo_jobs": len(todo), "skipped": skipped,
        "input_tokens": sum(j["estimated_tokens"] for j in todo),
        "output_tokens": sum(len(j["cards"]) for j in todo) * OUTPUT_TOKENS_PER_CARD,
        "effective": prof.to_payload(),
        "manifest_path": str(_manifest_path(project_dir)),
    }


def estimate(project_dir: Path, *, chapters: Optional[list[str]] = None, cli: Optional[str] = None,
             worker_model: Optional[str] = None, effort: Optional[str] = None,
             concurrency: Optional[int] = None) -> dict[str, Any]:
    """Prepare and project tokens and wall time. Spawns nothing."""
    from src.harness.headless import preflight_error
    from src.harness.usage import wall_stats
    from src.harness.profile import usage_log_for

    project_dir = Path(project_dir)
    width = int(concurrency or DEFAULT_CONCURRENCY)
    if width < 1:
        return _error(f"concurrency must be at least 1, got {width}")
    out = prepare(project_dir, chapters=chapters, cli=cli, worker_model=worker_model, effort=effort)
    out["concurrency"] = width
    if out.get("status") != "ok" or out.get("nothing_to_do"):
        return out
    effective = out["effective"]
    problem = preflight_error(effective["cli"], model=effective["worker_model"])
    if problem:
        return {**out, "status": "error", "error": problem}
    baseline = int(effective.get("baseline_tokens") or 0)
    out["projected_tokens"] = out["input_tokens"] + out["todo_jobs"] * baseline + out["output_tokens"]
    stats = wall_stats(usage_log_for(project_dir, COMMAND), cli=effective["cli"],
                       model=effective["worker_model"])
    if stats:
        total = round(out["todo_jobs"] * stats["median_s"] / width + stats["p90_s"]) if out["todo_jobs"] else 0
        out["wall"] = {"total_s": total, "median_job_s": round(stats["median_s"]),
                       "p90_job_s": round(stats["p90_s"]), "source": stats["source"],
                       "background_cap_s": BACKGROUND_CAP_S,
                       "fits_background_cap": total <= BACKGROUND_CAP_S * 0.85}
    else:
        out["wall"] = None
        out.setdefault("warnings", []).append(
            "no logged vote jobs for this CLI/model yet; wall time unknown")
    return out


def _parsed_draft(path: Path) -> bool:
    from src.judges.llm_io import JudgeParseError, parse_judge_json

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    if not text.strip():
        return False
    try:
        parse_judge_json(text, ["votes"])
    except JudgeParseError:
        return False
    return True


def fanout(project_dir: Path, *, concurrency: Optional[int] = None, cli: Optional[str] = None,
           job_timeout: Optional[float] = None) -> dict[str, Any]:
    from src.decisions.wave import fanout_error, load_manifest, run_wave
    from src.harness import locks

    project_dir = Path(project_dir)
    manifest, err = load_manifest(_manifest_path(project_dir),
                                  missing="no vote manifest; run `vote --estimate` first")
    if err:
        return fanout_error(err)
    try:
        with locks.project_lock(project_dir, kind=LOCK_KIND):
            return run_wave(project_dir, manifest, command=COMMAND, root=vote_dir(project_dir),
                            draft_done=_parsed_draft, concurrency=concurrency or DEFAULT_CONCURRENCY,
                            cli=cli, job_timeout=job_timeout)
    except locks.LockBusy as exc:
        return fanout_error(str(exc))


# ── commit ───────────────────────────────────────────────────────────────────

def _confidence(value: Any) -> float:
    """0.0 for anything outside 0..1 (a percentage, NaN): unreadable is not certain."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if 0.0 <= number <= 1.0 else 0.0


def _locate_once(old: str, text: str) -> Optional[int]:
    if not old or text.count(old) != 1:
        return None
    return text.find(old)


def check_wording(old: str, new: str, text: str) -> Optional[str]:
    """``None`` when ``old`` -> ``new`` splices cleanly into ``text``, else why not."""
    if not isinstance(old, str) or not isinstance(new, str) or not old.strip():
        return "no_excerpt"
    reason = _splice(old.strip(), new.strip(), text)
    return None if reason == "ok" else reason


def _vote_for(card: dict, raw: dict, text: str) -> dict[str, Any]:
    verdict = str(raw.get("verdict") or "").strip().lower()
    notes: list[str] = []
    if verdict not in VERDICTS:
        notes.append(f"unknown verdict {raw.get('verdict')!r}; held on abstain")
        verdict = VERDICT_ABSTAIN
    vote: dict[str, Any] = {"verdict": verdict, "confidence": _confidence(raw.get("confidence")),
                            "reason": str(raw.get("reason") or "").strip()}
    if verdict == VERDICT_APPLY:
        own = None
        if raw.get("old") is not None or raw.get("new") is not None or raw.get("wording") == "own":
            old, new = str(raw.get("old") or "").strip(), str(raw.get("new") or "").strip()
            problem = check_wording(old, new, text)
            if problem:
                notes.append(f"the vote's own wording was dropped ({problem})")
            elif card.get("splice") == "ok" and old == card["excerpt"] and new == card["suggestion"]:
                pass  # the same as the judge's
            else:
                own = {"old": old, "new": new}
        judge_ok = card.get("splice") == "ok"
        if own:
            vote["own"] = own
            vote["wording"] = "harness"
        elif judge_ok:
            vote["wording"] = "judge"
        else:
            notes.append("no wording that applies cleanly; needs a hand edit")
            vote["verdict"] = VERDICT_ABSTAIN
            vote["wording"] = None
    if notes:
        vote["notes"] = notes
    return vote


def _new_card(raw: dict, job: dict, chunks: dict) -> tuple[Optional[dict], Optional[str]]:
    old, new = str(raw.get("old") or "").strip(), str(raw.get("new") or "").strip()
    message = str(raw.get("message") or "").strip()
    if not old or not new or not message:
        return None, "missing old, new or message"
    candidates = [raw.get("chunk_id")] if raw.get("chunk_id") in job["chunks"] else job["chunks"]
    hits = [cid for cid in candidates if chunks.get(cid) and chunks[cid].count(old) == 1]
    if len(hits) != 1:
        return None, "its text is not in exactly one place in the job's chunks"
    chunk_id = hits[0]
    problem = check_wording(old, new, chunks[chunk_id])
    if problem:
        return None, problem
    key = card_key("harness", chunk_id=chunk_id, status="new", excerpt=old, suggestion=new)
    card = {
        "key": key, "source": "harness", "judge": "harness", "status": "new",
        "why": None, "chunk_id": chunk_id, "chapter_id": _chapter_of(chunk_id),
        "rule": "", "category": str(raw.get("category") or "") or None, "severity": None,
        "message": message, "excerpt": old, "suggestion": "", "splice": "no_suggestion",
        "issue_index": None, "issue_key": None,
        "vote": {"verdict": VERDICT_APPLY, "confidence": _confidence(raw.get("confidence")),
                 "reason": message, "wording": "harness", "own": {"old": old, "new": new}},
    }
    return card, None


def _identity(card: dict) -> tuple[str, str]:
    """The card across key formats: its key without the chunk, and the chunk."""
    return card["key"].split("@", 1)[0], card["chunk_id"]


def _no_vote() -> dict[str, Any]:
    return {"verdict": VERDICT_ABSTAIN, "confidence": 0.0, "reason": "", "notes": [NO_VOTE]}


def _standing_vote(old: Optional[dict], card: dict, text: str) -> Optional[dict[str, Any]]:
    """The vote an earlier run gave this card, when it still fits the card and the text."""
    vote = (old or {}).get("vote") or {}
    if not vote or NO_VOTE in (vote.get("notes") or []):
        return None
    if (old.get("excerpt"), old.get("suggestion")) != (card.get("excerpt"), card.get("suggestion")):
        return None
    own = vote.get("own")
    if own and check_wording(own.get("old"), own.get("new"), text):
        return None
    if vote.get("verdict") == VERDICT_APPLY and vote.get("wording") == "judge" and card.get("splice") != "ok":
        return None
    return vote


def _keep_previous(project_dir: Path) -> None:
    """Copy the ``votes.json`` about to be replaced into ``votes_previous/``."""
    path = votes_path(project_dir)
    if not path.exists():
        return
    root = review_dir(project_dir) / "votes_previous"
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, root / f"votes_{time.strftime('%Y%m%dT%H%M%S')}.json")
    for stray in sorted(root.glob("votes_*.json"))[:-KEEP_PREVIOUS]:
        stray.unlink(missing_ok=True)


def _carried(project_dir: Path, previous: dict[tuple[str, str], dict], fresh: list[dict],
             scope: Optional[list[str]], text_of) -> list[dict]:
    """Undecided cards of the board being replaced that this run did not vote on.

    A judge or coded card outside a scoped run's chapters, while its finding is
    still open; and a finding of the vote's own, anywhere, while its words are
    still in the text and this run did not report the same words again.
    """
    out: list[dict] = []
    seen = {_identity(c) for c in fresh}
    decided = latest_decisions(project_dir)
    outside = [c for c in previous.values() if scope and c["source"] != "harness"
               and c["chapter_id"] not in scope and _identity(c) not in seen]
    if outside:
        still_open = {_identity(c): c for c in collect(project_dir)[0]}
        for old in outside:
            card = still_open.get(_identity(old))
            if card is not None:
                vote = _standing_vote(old, card, text_of(card["chunk_id"])) or _no_vote()
                out.append({**card, "job": old.get("job"), "vote": vote})

    def where(card: dict) -> tuple[int, int]:
        old_words = card["vote"]["own"]["old"]
        start = text_of(card["chunk_id"]).find(old_words)
        return start, start + len(old_words)

    reported = [c for c in fresh if c["source"] == "harness"]
    for card in previous.values():
        own = (card.get("vote") or {}).get("own") or {}
        if (card["source"] != "harness" or _identity(card) in seen
                or is_decided(decided, card["key"], card["chunk_id"])
                or check_wording(own.get("old"), own.get("new"), text_of(card["chunk_id"]))):
            continue
        lo, hi = where(card)
        if any(c["chunk_id"] == card["chunk_id"] and where(c)[0] < hi and lo < where(c)[1]
               for c in reported):
            continue
        out.append(card)
    return out


def commit(project_dir: Path) -> dict[str, Any]:
    """Validate the drafts and merge them into ``votes.json``. Nothing in the book changes.

    Refuses when no job left a readable draft: a failed wave must not replace a
    board with one that is all abstain.
    """
    from src.decisions.wave import load_manifest
    from src.judges.llm_io import JudgeParseError, parse_judge_json
    from src.utils.file_io import load_chunk

    project_dir = Path(project_dir)
    manifest, err = load_manifest(_manifest_path(project_dir),
                                  missing="no vote manifest; run `vote --estimate` first")
    if err:
        return _error(err)
    try:
        cards = json.loads((vote_dir(project_dir) / "cards.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _error("no cards.json beside the manifest; run `vote --estimate` again")

    texts: dict[str, str] = {}

    def text_of(chunk_id: str) -> str:
        if chunk_id not in texts:
            path = project_dir / "chunks" / f"{chunk_id}.json"
            texts[chunk_id] = (load_chunk(path).translated_text or "") if path.exists() else ""
        return texts[chunk_id]

    previous = {_identity(c): c for c in (load_votes(project_dir) or {}).get("cards") or []
                if isinstance(c, dict) and c.get("key") and c.get("chunk_id")}
    out_cards: list[dict] = []
    failed: list[dict] = []
    missing: list[str] = []
    rejected_new: list[dict] = []
    new_keys: set[str] = set()
    unvoted = 0
    for job in manifest["jobs"]:
        job_cards = [cards[k] for k in job["cards"] if k in cards]
        draft = Path(job["draft_path"])
        data: dict = {}
        if not draft.exists() or not draft.read_text(encoding="utf-8").strip():
            missing.append(job["id"])
        else:
            try:
                data = parse_judge_json(draft.read_text(encoding="utf-8"), ["votes"])
            except JudgeParseError as exc:
                failed.append({"id": job["id"], "error": str(exc)[:300]})
        votes: dict[int, dict] = {}
        for raw in data.get("votes") or []:
            if isinstance(raw, dict):
                try:
                    n = int(raw.get("n"))
                except (TypeError, ValueError):
                    continue
                if 1 <= n <= len(job_cards) and n not in votes:
                    votes[n] = raw
        for n, card in enumerate(job_cards, start=1):
            raw, text = votes.get(n), text_of(card["chunk_id"])
            # The chapter may have been edited since `prepare` read it.
            card = {**card, "splice": _splice(card["excerpt"], card["suggestion"], text, card["message"],
                                              card.get("severity") or "")
                    if card.get("suggestion") and card.get("excerpt") else "no_suggestion"}
            if raw is None:
                vote = _standing_vote(previous.get(_identity(card)), card, text)
                if vote is None:
                    unvoted += 1
                    vote = _no_vote()
            else:
                vote = _vote_for(card, raw, text)
            out_cards.append({**card, "job": job["id"], "vote": vote})
        new_raw = [r for r in data.get("new_findings") or [] if isinstance(r, dict)][:MAX_NEW_FINDINGS]
        chunk_texts = {cid: text_of(cid) for cid in job["chunks"]}
        for raw in new_raw:
            card, problem = _new_card(raw, job, chunk_texts)
            if card is None:
                rejected_new.append({"job": job["id"], "old": raw.get("old"), "problem": problem})
            elif card["key"] not in new_keys:
                new_keys.add(card["key"])
                out_cards.append({**card, "job": job["id"]})

    if manifest["jobs"] and len(missing) + len(failed) == len(manifest["jobs"]):
        return _error("no job left a readable draft; votes.json is unchanged",
                      failed=failed, missing=missing)
    carried = _carried(project_dir, previous, out_cards, manifest.get("chapters"), text_of)
    out_cards += carried

    doc = {
        "project": project_dir.name,
        "committed_at": datetime.now().isoformat(timespec="seconds"),
        "prompt_version": manifest.get("prompt_version"),
        "worker_model": manifest.get("worker_model"),
        "cli": manifest.get("cli"),
        "floors": {"default": DEFAULT_FLOOR, "by_type": dict(FLOORS), "calibrated": False},
        "cards": out_cards,
        "rejected_new_findings": rejected_new,
        "failed": failed,
        "missing": missing,
    }
    _keep_previous(project_dir)
    write_json_atomic(votes_path(project_dir), doc, indent=1)
    by_verdict: dict[str, int] = {}
    for c in out_cards:
        by_verdict[c["vote"]["verdict"]] = by_verdict.get(c["vote"]["verdict"], 0) + 1
    return {
        "status": "ok" if not failed and not missing else "partial",
        "cards": len(out_cards),
        "by_verdict": by_verdict,
        "new_findings": len(new_keys),
        "carried": len(carried),
        "rejected_new_findings": len(rejected_new),
        "unvoted": unvoted,
        "failed": failed,
        "missing": missing,
        "votes_path": str(votes_path(project_dir)),
    }


# ── defaults and order ───────────────────────────────────────────────────────

def floor_for(judge: Optional[str], overrides: Optional[dict[str, float]] = None) -> float:
    """The floor a card of this type starts on: the book's own, else the repo's."""
    if overrides and judge in overrides:
        return overrides[judge]
    return FLOORS.get(judge or "", DEFAULT_FLOOR)


def default_state(vote: dict, floor: float = DEFAULT_FLOOR) -> str:
    """The state a card starts on: an apply or dismiss vote at or above the floor, else abstain."""
    verdict, conf = vote.get("verdict"), float(vote.get("confidence") or 0.0)
    if verdict in (VERDICT_APPLY, VERDICT_DISMISS) and conf >= floor:
        return verdict
    return VERDICT_ABSTAIN


def rank(vote: dict) -> float:
    """One axis from confident-apply (1.0) to confident-dismiss (0.0)."""
    verdict, conf = vote.get("verdict"), float(vote.get("confidence") or 0.0)
    if verdict == VERDICT_APPLY:
        return 0.5 + conf / 2
    if verdict == VERDICT_DISMISS:
        return 0.5 - conf / 2
    return 0.5
