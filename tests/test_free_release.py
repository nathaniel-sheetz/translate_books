"""Tests for src.free_release and scripts/free_release.py. Nothing here touches the network."""

import hashlib
import json
import os
import subprocess
import tomllib
from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from scripts import free_release as cli
from src import book_metadata
from src.free_release import archive, github, metadata, pdf, site_page
from src.free_release import book as book_mod

NBLA = "Escrituras tomadas de la NBLA, Copyright © 2005 por The Lockman Foundation."
CARVEOUT = "Las citas de la NBLA quedan fuera de esta licencia."
ACCOUNT = "hola@example.org"

LIBRO = '''titulo = "El pequeño duque"
autor = "Charlotte M. Yonge"
titulo_original = "The Little Duke"
anio_original = 1854
edicion = "revisada"   # beta | revisada
orden = 5
'''


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def make(tmp_path, monkeypatch):
    """Build a project and a site repo, and return the loaded book."""
    site = tmp_path / "site"
    defaults = tmp_path / "publish_defaults.json"
    defaults.write_text(json.dumps({
        "license": {"name": "CC BY-NC-SA 4.0",
                    "url": "https://creativecommons.org/licenses/by-nc-sa/4.0/deed.es",
                    "targets": ["libre"], "scripture_carveout": CARVEOUT},
        "site": {"url": "https://example.org", "repo_dir": str(site)},
        "archive": {"identifier_prefix": "casa-", "collection": "opensource",
                    "subjects": ["Mi Casa"],
                    "status_revisada": "Se leyó completo.", "status_beta": "Falta leerlo."},
    }), encoding="utf-8")
    monkeypatch.setattr(book_metadata, "PUBLISH_DEFAULTS_FILE", defaults)

    def _make(*, modernized=False, scripture=False, libro=LIBRO, project=None, release=None):
        folder = tmp_path / "projects" / "duque"
        book_dir = site / "libros" / "el-pequeno-duque"
        for d in (folder / "libre", folder / ".harness" / "release", book_dir):
            d.mkdir(parents=True, exist_ok=True)
        (site / "sitio.toml").write_text(
            f'url = "https://example.org"\nrepo = "casa/biblioteca"\ncorreo = "{ACCOUNT}"\n',
            encoding="utf-8")
        (book_dir / "libro.toml").write_text(libro, encoding="utf-8")
        (book_dir / "descripcion.md").write_text("**Obrar mal.**\n\nUn _niño_ & un rey.\n",
                                                 encoding="utf-8")
        (book_dir / "portada.jpg").write_bytes(b"cover")
        (folder / "project.json").write_text(json.dumps({
            "spanish_title": "El pequeño duque", "author": "Charlotte M. Yonge",
            "translator": "N. Traductor", "publisher": "Casa", "description": "Un niño.",
            "rights": "Traducción © 2026.", "publication_date": "2026-11-25",
            "edition": {"version": "1.0", "status": "revisada"}, **(project or {})}),
            encoding="utf-8")
        if modernized:
            (folder / ".harness" / "config.json").write_text(json.dumps({"task": "modernize"}),
                                                             encoding="utf-8")
        if scripture:
            (folder / "quotations.json").write_text(json.dumps({
                "version": "nbla", "notice": NBLA, "within_limits": True, "rows": [{"ref": "Pr 8"}]}),
                encoding="utf-8")
        (folder / ".harness" / "release" / "release.json").write_text(json.dumps(
            {"subjects": ["novela histórica", "Normandía"]} if release is None else release),
            encoding="utf-8")
        (folder / "libre" / "el-pequeno-duque.epub").write_bytes(b"epub")
        (folder / "libre" / "el-pequeno-duque.pdf").write_bytes(b"pdf")
        return book_mod.load(folder)

    return _make


# ── the item's metadata ────────────────────────────────────────────────────

def test_a_translation_s_item(make):
    book = make()
    item = metadata.item(book)
    assert metadata.identifier(book) == "casa-el-pequeno-duque"
    assert (item["mediatype"], item["collection"], item["language"]) == ("texts", "opensource", "spa")
    assert item["licenseurl"] == "https://creativecommons.org/licenses/by-nc-sa/4.0/"
    assert item["subject"] == ["Mi Casa", "novela histórica", "Normandía"]
    assert item["translator"] == "N. Traductor" and "editor" not in item
    text = item["description"]
    assert "<strong>Obrar mal.</strong>" in text and "<em>niño</em> &amp; un rey" in text
    assert "<i>The Little Duke</i> (1854)" in text
    assert "Traducción al español de N. Traductor" in text and "inteligencia artificial" in text
    assert "Se leyó completo." in text and "\n" not in text
    assert 'href="https://example.org/libros/el-pequeno-duque/"' in text
    assert metadata.check(book) == ([], [])


def test_a_modernized_book_is_never_called_a_translation(make):
    item = metadata.item(make(modernized=True, project={"rights": "Edición © 2026."}))
    assert item["editor"] == "N. Traductor" and "translator" not in item
    assert "Edición modernizada por N. Traductor" in item["description"]
    assert "raducci" not in item["description"]


def test_a_book_that_quotes_the_nbla_carries_its_notice(make):
    item = metadata.item(make(scripture=True))
    assert item["rights"] == f"Traducción © 2026. {NBLA} {CARVEOUT}"
    assert NBLA in item["description"] and CARVEOUT in item["description"]
    assert NBLA not in metadata.item(make_plain(make))["rights"]


def make_plain(make):
    book = make()
    book["scripture"] = []
    return book


def test_beta_says_so(make):
    book = make(project={"edition": {"version": "0.9", "status": "beta"}})
    assert "Falta leerlo." in metadata.item(book)["description"]


@pytest.mark.parametrize("release, says", [
    ({}, "no subjects"),
    ({"subjects": ["JUVENILE FICTION / Classics"]}, "catalog heading"),
    ({"subjects": [f"tema {i}" for i in range(10)]}, "at most 10"),
    ({"subjects": ["cuentos"], "archive_id": "Mi Libro"}, "identifier"),
    ({"subjects": ["cuentos"], "tags": []}, "unknown keys"),
])
def test_check_refuses(make, release, says):
    errors, _ = metadata.check(make(release=release))
    assert any(says in e for e in errors), errors


def test_check_refuses_metadata_too_big_for_the_upload_headers(make):
    book = make()
    (book["book_dir"] / "descripcion.md").write_text("ñandú " * 600, encoding="utf-8")
    assert any("shorten the description" in e for e in metadata.check(book)[0])


def test_the_identifier_on_record_wins(make):
    book = make(libro=LIBRO + 'archive = "casa-viejo"\n',
                release={"subjects": ["cuentos"], "archive_id": "casa-nuevo"})
    assert metadata.identifier(book) == "casa-viejo"
    assert metadata.check(book)[1]


# ── what stops a release ───────────────────────────────────────────────────

@pytest.fixture
def passing_epub(monkeypatch):
    state = {"checks": []}
    monkeypatch.setattr("src.kdp.verify.verify", lambda *a, **k: dict(state))
    return state


def test_blockers_pass_and_refuse(make, passing_epub, monkeypatch):
    book = make()
    assert book_mod.blockers(book) == ([], [])

    passing_epub["checks"] = [{"check": "note_counts_agree", "ok": False, "detail": "66, not 71"}]
    assert "note_counts_agree" in book_mod.blockers(book)[0][0]
    # Being out already does not excuse a wrong page.
    assert book_mod.blockers(book, released=True)[0]
    passing_epub["checks"] = []

    monkeypatch.setattr("src.site_texts.newer_than", lambda *a: ["annotations.jsonl"])
    errors, notes = book_mod.blockers(book)
    assert "older than annotations.jsonl" in errors[0] and not notes
    errors, notes = book_mod.blockers(book, released=True)
    assert not errors and "already released" in notes[0]


def test_a_note_without_a_free_ending_is_refused(make, passing_epub):
    book = make()
    book["meta"]["translator_note_body"] = "Espero que le guste. Deje una reseña."
    assert "[LIBRE]" in book_mod.blockers(book)[0][0]
    errors, notes = book_mod.blockers(book, released=True)
    assert not errors and "[LIBRE]" in notes[0]
    book["meta"]["translator_note_body"] = "Espero.\n\n[KINDLE] Reseña.\n\n[LIBRE] Nuestro sitio."
    assert book_mod.blockers(book) == ([], [])


def test_a_book_in_kdp_select_is_refused(make, passing_epub):
    book = make()
    (book["project_dir"] / "kdp_listing.json").write_text('{"kdp_select": true}', encoding="utf-8")
    assert "KDP Select" in book_mod.blockers(book)[0][0]


def test_a_book_without_a_site_page_is_refused(make):
    book = make()
    book["libro_path"].unlink()
    with pytest.raises(ValueError, match="libro.toml"):
        book_mod.load(book["project_dir"])


# ── the PDF ────────────────────────────────────────────────────────────────

def test_compare_finds_lost_text_pictures_and_cover():
    words = Counter({"duque": 100, "niño": 100})
    good = {"words": words + Counter({"sobra": 3}), "pictures": 2, "cover": 0.97}
    assert all(c["ok"] for c in pdf.compare(words, 2, good))
    bad = {"words": Counter({"duque": 100, "niño": 98}), "pictures": 1, "cover": 0.1}
    assert [c["ok"] for c in pdf.compare(words, 2, bad)] == [False, False, False]


def test_a_pdf_has_to_be_checked_and_from_this_epub(make):
    book = make()
    assert "was not made or checked" in pdf.problems(book, {})[0]
    record = {"pdf_sha256": _sha(b"pdf"), "epub_sha256": _sha(b"epub"), "checks": []}
    assert pdf.problems(book, record) == []
    assert "another build" in pdf.problems(book, {**record, "epub_sha256": "x"})[0]
    failed = [{"check": "text", "ok": False, "detail": "9 words missing"}]
    assert "9 words missing" in pdf.problems(book, {**record, "checks": failed})[0]
    book["pdf"].unlink()
    assert "not found" in pdf.problems(book, record)[0]


def test_pdf_contents_counts_the_cover_apart(tmp_path):
    pymupdf = pytest.importorskip("pymupdf")
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8), False)
    pixmap.clear_with(90)
    with pymupdf.open() as doc:
        cover = doc.new_page(width=396, height=612)
        cover.insert_image(cover.rect, pixmap=pixmap, keep_proportion=False)
        page = doc.new_page(width=396, height=612)
        page.insert_text((50, 50), "El niño leyó.")
        page.insert_image(pymupdf.Rect(50, 100, 150, 200), pixmap=pixmap)
        doc.save(tmp_path / "x.pdf")
    got = pdf.pdf_contents(tmp_path / "x.pdf")
    assert (got["pages"], got["pictures"], got["cover"]) == (2, 1, 1.0)
    assert got["words"]["niño"] == 1


# ── GitHub ─────────────────────────────────────────────────────────────────

def _releases(*rows):
    return json.dumps([[{"tag_name": tag, "assets": [
        {"name": n, "digest": f"sha256:{h}"} for n, h in assets.items()]} for tag, assets in rows]])


def test_releases_are_this_book_s_in_order():
    raw = _releases(("duque-v10", {}), ("duque-v2", {"a.epub": "1"}), ("gran-duque-v1", {}),
                    ("duque-v2-beta", {}))
    found = github.releases("r/r", "duque", lambda args: raw)
    assert [r["tag"] for r in found] == ["duque-v2", "duque-v10"]
    assert found[0]["assets"] == {"a.epub": "1"}


def test_github_steps(make):
    book = make()
    name = "el-pequeno-duque"

    def _step(*rows):
        return github.plan(book, github.releases("r/r", name, lambda a: _releases(*rows)))

    first = _step()
    assert (first["action"], first["tag"], len(first["files"])) == ("new_book", f"{name}-v1", 2)
    out = {f"{name}.epub": _sha(b"epub")}
    assert _step((f"{name}-v1", out))["action"] == "add_pdf"
    assert _step((f"{name}-v1", {**out, f"{name}.pdf": "old"}))["action"] == "replace_pdf"
    assert _step((f"{name}-v1", {**out, f"{name}.pdf": _sha(b"pdf")}))["action"] == "unchanged"
    edition = _step((f"{name}-v1", {f"{name}.epub": "old"}))
    assert (edition["action"], edition["tag"]) == ("new_edition", f"{name}-v2")
    assert "edition_note" in edition["error"]


def test_github_publish_commands():
    calls = []
    run = lambda args: calls.append(args) or "ok"  # noqa: E731
    github.publish("r/r", {"action": "unchanged"}, run)
    assert calls == []
    github.publish("r/r", {"action": "add_pdf", "tag": "x-v1", "files": ["a.pdf"]}, run)
    github.publish("r/r", {"action": "new_book", "tag": "x-v1", "files": ["a", "b"], "title": "T",
                           "notes": "N"}, run)
    assert calls[0][:4] == ["release", "upload", "x-v1", "a.pdf"] and "--clobber" in calls[0]
    assert calls[1][:5] == ["release", "create", "x-v1", "a", "b"]


# ── libro.toml ─────────────────────────────────────────────────────────────

VALUES = {"release": "x-v2", "archivo": "x.epub", "pdf": "x.pdf", "archive": "casa-x"}


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_set_fields_changes_only_the_release_lines(eol):
    raw = (LIBRO + '\nrelease = "x-v1"  # la primera\narchivo = "x.epub"\n').replace("\n", eol)
    new = site_page.set_fields(raw, VALUES)
    assert tomllib.loads(new) == {**tomllib.loads(raw), **VALUES}
    kept = [line for line in raw.split(eol) if not line.startswith("release")]
    assert [line for line in new.split(eol) if line in kept] == kept
    assert f'release = "x-v2"  # la primera{eol}' in new
    assert "\r" not in new.replace("\r\n", "") and (eol == "\r\n") == ("\r\n" in new)
    assert site_page.set_fields(new, VALUES) == new


def test_set_fields_on_a_book_never_released():
    for raw in (LIBRO, LIBRO.rstrip()):
        assert tomllib.loads(site_page.set_fields(raw, VALUES)) == {**tomllib.loads(raw), **VALUES}
    without_final_newline = 'titulo = "x"\nrelease = "x-v1"'
    assert tomllib.loads(site_page.set_fields(without_final_newline, VALUES))["archive"] == "casa-x"


def test_write_dry_run_writes_nothing(tmp_path):
    path = tmp_path / "libro.toml"
    path.write_text(LIBRO, encoding="utf-8")
    before = path.read_bytes()
    result = site_page.write(path, VALUES, dry_run=True)
    assert len(result["changes"]) == 4 and not result["written"] and path.read_bytes() == before
    assert site_page.write(path, VALUES)["written"]
    assert not site_page.write(path, VALUES)["written"]


# ── archive.org ────────────────────────────────────────────────────────────

class FakeArchive:
    """Holds items as archive.org's metadata API returns them."""

    def __init__(self, account=ACCOUNT):
        self.items, self.signed_in, self.calls, self.texts = {}, account, [], {}

    def account(self):
        return self.signed_in

    def read(self, identifier):
        return json.loads(json.dumps(self.items.get(identifier, {})))

    def upload(self, identifier, files, values, headers):
        self.calls.append(("upload", identifier, sorted(files), headers))
        item = self.items.setdefault(identifier, {
            "metadata": {**(values or {}), "uploader": self.signed_in}, "files": []})
        for name, path in files.items():
            item["files"] = [f for f in item["files"] if f["name"] != name]
            item["files"].append({"name": name, "source": "original",
                                  "md5": book_mod.file_hash(path, "md5")})

    def modify(self, identifier, changes):
        self.calls.append(("modify", identifier, sorted(changes)))
        self.items[identifier]["metadata"].update(changes)

    def text(self, identifier, name):
        return self.texts[identifier]


def _archive_step(book, client):
    identifier, values = archive.target(book)
    return archive.plan(book, identifier, values, client.read(identifier), client.account())


def test_create_then_nothing_then_a_new_edition(make):
    book, client = make(), FakeArchive()
    step = _archive_step(book, client)
    assert step["action"] == "create" and not step["errors"]
    assert set(step["files"]) == {"el-pequeno-duque.epub", "el-pequeno-duque.pdf",
                                  "el-pequeno-duque-portada.jpg"}
    archive.publish(client, step)
    assert _archive_step(book, client)["action"] == "unchanged"

    book["epub"].write_bytes(b"epub 2")
    book["meta"]["edition"]["version"] = "2.0"
    step = _archive_step(book, client)
    assert step["action"] == "update" and list(step["files"]) == ["el-pequeno-duque.epub"]
    assert step["metadata"] == {"edition": "2.0"}
    client.calls.clear()
    archive.publish(client, step)
    assert client.calls[0][3] == archive.KEEP_OLD and client.calls[1][0] == "modify"
    assert _archive_step(book, client)["action"] == "unchanged"


def test_a_single_tag_reads_back_as_a_string(make):
    book, client = make(release={"subjects": ["Mi Casa"]}), FakeArchive()
    archive.publish(client, _archive_step(book, client))
    client.items["casa-el-pequeno-duque"]["metadata"]["subject"] = "Mi Casa"
    assert _archive_step(book, client)["action"] == "unchanged"


@pytest.mark.parametrize("account, says", [("", "ia configure"), ("yo@personal.org", "another account")])
def test_the_wrong_account_is_refused_without_showing_it(make, account, says):
    errors = _archive_step(make(), FakeArchive(account))["errors"]
    assert says in errors[0] and "personal" not in errors[0]


def test_someone_else_s_item_is_refused(make):
    client = FakeArchive()
    client.items["casa-el-pequeno-duque"] = {
        "metadata": {"uploader": "otro@example.org", "mediatype": "data"}, "files": []}
    errors = _archive_step(make(), client)["errors"]
    assert any("not this account's" in e for e in errors) and any("mediatype" in e for e in errors)


def test_the_test_item_is_thrown_away_and_named_apart(make):
    identifier, values = archive.target(make(), test=True)
    assert identifier.startswith("casa-test-el-pequeno-duque-")
    assert values["collection"] == "test_collection"
    assert archive.test_identifier(make(), date(2026, 12, 23)).endswith("-20261223")


def test_an_apostrophe_is_sent_plain(make):
    # archive.org decodes &#x27;, so an escaped one would read back as a change.
    book = make(libro=LIBRO.replace("The Little Duke", "Histoire d'un duc"))
    assert "<i>Histoire d'un duc</i>" in metadata.description(book)


def test_the_rel_archive_adds_to_links_is_no_change(make):
    book, client = make(), FakeArchive()
    identifier, values = archive.target(book)
    archive.publish(client, _archive_step(book, client))
    held = client.items[identifier]["metadata"]
    assert "<a href=" in held["description"]
    held["description"] = held["description"].replace('">', '" rel="ugc nofollow">')
    assert _archive_step(book, client)["action"] == "unchanged"
    checks = archive.verify(book, client, identifier, values, Counter())["checks"]
    assert all(c["ok"] for c in checks)
    held["description"] += " otra cosa"
    assert _archive_step(book, client)["action"] == "update"


def test_verify_reads_the_item_back(make):
    book, client = make(), FakeArchive()
    identifier, values = archive.target(book)
    words = Counter({"niño": 3, "árbol": 2, "castillo": 1, "corazón": 1})
    assert "no item" in archive.verify(book, client, identifier, values, words)["error"]
    archive.publish(client, _archive_step(book, client))
    result = archive.verify(book, client, identifier, values, words)
    assert result["processing"] and not result["ok"] and all(c["ok"] for c in result["checks"])

    files = client.items[identifier]["files"]
    files += [{"name": "el-pequeno-duque_djvu.txt"}, {"name": "el-pequeno-duque_scandata.xml"}]
    client.texts[identifier] = "El nin\u0303o, el árbol y el corazón."  # decomposed ñ
    assert archive.verify(book, client, identifier, values, words)["ok"]
    client.texts[identifier] = "El nino, el arbol y el corazon."
    assert not archive.verify(book, client, identifier, values, words)["ok"]

    client.texts[identifier] = "niño árbol corazón"
    files[0]["source"] = "derivative"
    result = archive.verify(book, client, identifier, values, words)
    assert [c["check"] for c in result["checks"] if not c["ok"]] == [f"file {files[0]['name']}"]


# ── the CLI ────────────────────────────────────────────────────────────────

@pytest.fixture
def wired(make, passing_epub, monkeypatch, capsys):
    """The CLI over a fake GitHub and a fake archive.org."""
    book = make()
    (book_mod.work_dir(book["project_dir"]) / pdf.RECORD_FILE).write_text(json.dumps(
        {"pdf_sha256": _sha(b"pdf"), "epub_sha256": _sha(b"epub"), "checks": []}), encoding="utf-8")
    state = {"book": book, "archive": FakeArchive(), "releases": [], "published": []}
    monkeypatch.setattr(cli.collection_mod, "resolve_book_or_collection",
                        lambda arg: book["project_dir"])
    monkeypatch.setattr(cli.github, "releases", lambda repo, slug: state["releases"])

    def _publish(repo, step):
        state["published"].append(step["action"])
        state["releases"] = [{"tag": "el-pequeno-duque-v1", "number": 1, "assets": {
            "el-pequeno-duque.epub": _sha(b"epub"), "el-pequeno-duque.pdf": _sha(b"pdf")}}]

    monkeypatch.setattr(cli.github, "publish", _publish)
    monkeypatch.setattr(cli.archive, "Client", lambda: state["archive"])
    monkeypatch.setattr(cli.pdf, "epub_contents", lambda epub: (Counter({"niño": 1}), 0))

    def _run(*argv):
        code = cli.main([argv[0], "--project", "duque", *argv[1:]])
        return code, json.loads(capsys.readouterr().out)

    return state, _run


def test_the_whole_release_in_order(wired):
    state, run = wired
    libro = state["book"]["libro_path"]
    untouched = libro.read_bytes()

    assert run("site")[0] == 1 and run("archive")[0] == 1  # GitHub comes first
    code, out = run("github", "--dry-run")
    assert code == 0 and out["action"] == "new_book" and state["published"] == []
    assert run("github")[0] == 0 and state["published"] == ["new_book"]

    code, out = run("site", "--dry-run")
    assert {c["field"] for c in out["changes"]} == {"release", "archivo", "pdf"}
    assert libro.read_bytes() == untouched
    run("site")

    assert "no item" in run("site", "--with-archive")[1]["error"]
    code, out = run("archive", "--dry-run")
    assert out["action"] == "create" and state["archive"].items == {}
    assert run("archive")[1]["published"]
    run("site", "--with-archive")
    assert tomllib.loads(libro.read_text(encoding="utf-8"))["archive"] == "casa-el-pequeno-duque"

    calls = len(state["archive"].calls)
    assert run("archive")[1]["action"] == "unchanged" and len(state["archive"].calls) == calls
    assert run("status")[1]["blockers"] == []


def test_only_a_step_that_did_something_counts_as_recent_work(wired):
    state, run = wired
    stamp = state["book"]["project_dir"] / "activity.json"
    run("site")  # refused: GitHub comes first
    run("github", "--dry-run")
    run("status")
    run("check")
    assert not stamp.exists()
    run("github")
    assert json.loads(stamp.read_text(encoding="utf-8"))["working"]["what"] == "publishing"


def test_a_blocked_book_publishes_nothing(wired, passing_epub):
    state, run = wired
    passing_epub["checks"] = [{"check": "note_counts_agree", "ok": False, "detail": "x"}]
    assert run("github")[0] == 1 and run("archive", "--test")[0] == 1
    assert state["published"] == [] and state["archive"].items == {}


def test_the_test_item_needs_no_release_and_is_remembered(wired):
    state, run = wired
    code, out = run("archive", "--test")
    assert code == 0 and state["published"] == []
    code, out = run("verify", "--test")
    assert out["processing"] and out["identifier"].startswith("casa-test-")
    assert "open_library" not in out


def test_a_network_error_is_one_json_object(wired, monkeypatch):
    _, run = wired

    def _fail(repo, slug):
        raise ConnectionError("offline")

    monkeypatch.setattr(cli.github, "releases", _fail)
    assert run("github") == (1, {"status": "error", "error": "ConnectionError: offline"})


def test_a_failed_run_is_mirrored_too(wired, monkeypatch):
    state, run = wired
    run("status")

    def _fail(repo, slug):
        raise ConnectionError("offline")

    monkeypatch.setattr(cli.github, "releases", _fail)
    run("status")
    kept = book_mod.work_dir(state["book"]["project_dir"]) / "last_output.status.json"
    assert json.loads(kept.read_text(encoding="utf-8"))["error"] == "ConnectionError: offline"


def test_an_unknown_project_is_one_json_object(wired, monkeypatch):
    _, run = wired

    def _missing(arg):
        raise FileNotFoundError("no project duque")

    monkeypatch.setattr(cli.collection_mod, "resolve_book_or_collection", _missing)
    assert run("status") == (1, {"status": "error", "error": "no project duque"})


def test_dry_runs_before_github_show_what_will_be_public(wired):
    state, run = wired
    libro = state["book"]["libro_path"]
    untouched = libro.read_bytes()

    code, out = run("archive", "--dry-run")
    assert code == 0 and out["action"] == "create" and "run github first" in out["warnings"][0]
    code, out = run("site", "--with-archive", "--dry-run")
    assert code == 0 and len(out["warnings"]) == 2
    assert {c["field"]: c["after"] for c in out["changes"]} == {
        "release": "el-pequeno-duque-v1", "archivo": "el-pequeno-duque.epub",
        "pdf": "el-pequeno-duque.pdf", "archive": "casa-el-pequeno-duque"}
    assert libro.read_bytes() == untouched
    assert state["published"] == [] and state["archive"].items == {}


def test_a_site_dry_run_shows_the_next_edition_and_an_added_pdf(wired):
    state, run = wired
    old = {"el-pequeno-duque.epub": "old", "el-pequeno-duque.pdf": "old"}
    state["releases"] = [{"tag": "el-pequeno-duque-v1", "number": 1, "assets": old}]
    after = {c["field"]: c["after"] for c in run("site", "--dry-run")[1]["changes"]}
    assert after["release"] == "el-pequeno-duque-v2"

    state["releases"] = [{"tag": "el-pequeno-duque-v1", "number": 1,
                          "assets": {"el-pequeno-duque.epub": _sha(b"epub")}}]
    after = {c["field"]: c["after"] for c in run("site", "--dry-run")[1]["changes"]}
    assert after == {"release": "el-pequeno-duque-v1", "archivo": "el-pequeno-duque.epub",
                     "pdf": "el-pequeno-duque.pdf"}


def test_a_pdf_github_does_not_have_stays_off_archive_org(wired):
    state, run = wired
    state["releases"] = [{"tag": "el-pequeno-duque-v1", "number": 1, "assets": {
        "el-pequeno-duque.epub": _sha(b"epub"), "el-pequeno-duque.pdf": "old"}}]
    code, out = run("archive")
    assert code == 1 and "replace_pdf" in out["errors"][0]
    assert state["archive"].items == {}


# ── what must not be misread ───────────────────────────────────────────────

class FakeItem:
    def __init__(self, exists, data):
        self.exists, self.item_metadata = exists, data


def _client_reading(item):
    client = archive.Client.__new__(archive.Client)
    client._session = type("Session", (), {"get_item": lambda self, identifier: item})()
    return client


def test_an_item_that_cannot_be_read_now_is_not_someone_else_s():
    pending = FakeItem(True, {"error": "item creation pending", "errcode": 101})
    with pytest.raises(RuntimeError, match="creation pending.*try again later"):
        _client_reading(pending).read("casa-x")
    assert _client_reading(FakeItem(False, {"error": "gone", "errcode": 104})).read("casa-x") == {}
    data = {"metadata": {"uploader": ACCOUNT}, "files": []}
    assert _client_reading(FakeItem(True, data)).read("casa-x") == data


def test_an_unreadable_kdp_listing_does_not_hide_kdp_select(make, passing_epub):
    book = make()
    listing = book["project_dir"] / "kdp_listing.json"
    assert book_mod.blockers(book)[0] == []  # none at all is fine
    listing.write_text('{"kdp_select": true}', encoding="utf-8-sig")
    assert "KDP Select" in book_mod.blockers(book)[0][0]
    for broken in ('{"kdp_select": true,}', "[]"):
        listing.write_text(broken, encoding="utf-8")
        with pytest.raises(ValueError, match="kdp_listing.json"):
            book_mod.blockers(book)


def test_an_edition_note_already_published_is_refused(make):
    book = make(release={"subjects": ["cuentos"], "edition_note": "Se corrige una nota.\nNada más."})
    row = {"tag_name": "el-pequeno-duque-v2", "body": "Se corrige una nota.\r\nNada más.\r\n",
           "assets": [{"name": "el-pequeno-duque.epub", "digest": "sha256:old"}]}
    existing = github.releases("r/r", "el-pequeno-duque", lambda args: json.dumps([[row]]))
    assert "el-pequeno-duque-v2" in github.plan(book, existing)["error"]

    book["release"]["edition_note"] = "Se corrigen dos frases del capítulo III."
    step = github.plan(book, existing)
    assert "error" not in step and step["tag"] == "el-pequeno-duque-v3"
    assert step["notes"] == "Se corrigen dos frases del capítulo III."


def test_an_edit_in_a_member_makes_the_volume_stale(make, passing_epub, tmp_path, monkeypatch):
    book = make()
    member = tmp_path / "projects" / "cuento"
    (member / "chunks").mkdir(parents=True)
    (book["project_dir"] / "collection.json").write_text('{"members": ["cuento"]}', encoding="utf-8")
    monkeypatch.setattr("src.collection._resolve_member_dir", lambda slug: member)
    assert book_mod.blockers(book) == ([], [])

    edited = member / "corrections_applied.jsonl"
    edited.write_text("{}\n", encoding="utf-8")
    later = book["epub"].stat().st_mtime + 10
    os.utime(edited, (later, later))
    error = book_mod.blockers(book)[0][0]
    assert "cuento/corrections_applied.jsonl" in error and "collection-epub duque" in error


def test_a_changed_project_json_makes_the_epub_stale(make, passing_epub):
    book = make()
    later = book["epub"].stat().st_mtime + 10
    os.utime(book["project_dir"] / "project.json", (later, later))
    assert "older than project.json" in book_mod.blockers(book)[0][0]


def test_the_old_pdf_s_reader_text_is_still_processing(make):
    book, client = make(), FakeArchive()
    identifier, values = archive.target(book)
    archive.publish(client, _archive_step(book, client))
    files = client.items[identifier]["files"]
    next(f for f in files if f["name"].endswith(".pdf"))["mtime"] = "2000"
    text = {"name": "el-pequeno-duque_djvu.txt", "mtime": "1000"}
    files += [text, {"name": "el-pequeno-duque_scandata.xml"}]
    client.texts[identifier] = "niño"
    result = archive.verify(book, client, identifier, values, Counter({"niño": 1}))
    assert result["processing"] and not result["ok"]
    text["mtime"] = "2001"
    result = archive.verify(book, client, identifier, values, Counter({"niño": 1}))
    assert result["ok"] and not result["processing"]


@pytest.mark.parametrize("prefix", ["", "my-library-"])
def test_an_unset_prefix_is_refused(make, prefix):
    book = make()
    book["house"]["archive"]["identifier_prefix"] = prefix
    assert any("identifier_prefix" in e for e in metadata.check(book)[0])
    book["release"]["archive_id"] = "otra-direccion"
    assert metadata.check(book)[0] == []
    del book["release"]["archive_id"]
    book["libro"]["archive"] = "casa-viejo"
    assert metadata.check(book)[0] == []


def test_a_site_page_with_the_old_status_is_a_warning(make):
    assert metadata.check(make())[1] == []
    errors, notes = metadata.check(make(libro=LIBRO.replace('"revisada"', '"beta"')))
    assert not errors and "'beta'" in notes[0] and "'revisada'" in notes[0]


def test_a_missing_pdf_does_not_break_the_plan(make):
    book, client = make(), FakeArchive()
    archive.publish(client, _archive_step(book, client))
    book["pdf"].unlink()
    assert list(_archive_step(book, client)["files"]) == ["el-pequeno-duque.pdf"]


def test_the_first_upload_keeps_old_versions_too(make):
    client = FakeArchive()
    archive.publish(client, _archive_step(make(), client))
    headers = client.calls[0][3]
    assert headers == archive.KEEP_OLD and headers is not archive.KEEP_OLD


def test_a_lower_case_libre_tag_counts(make, passing_epub):
    book = make()
    book["meta"]["translator_note_body"] = "Espero.\n\n[libre] Nuestro sitio."
    assert book_mod.blockers(book) == ([], [])


# ── making the PDF ─────────────────────────────────────────────────────────

@pytest.fixture
def calibre(monkeypatch):
    """A stand-in converter: ``build(book, run=calibre(...))`` writes ``output`` as the PDF."""
    words = Counter({"niño": 10})
    monkeypatch.setattr(pdf, "find_converter", lambda: "ebook-convert")
    monkeypatch.setattr(pdf, "epub_contents", lambda epub: (words, 1))
    monkeypatch.setattr(pdf, "pdf_contents", lambda path: {
        "pages": 3, "words": words if path.read_bytes() == b"good" else Counter(),
        "pictures": 1, "cover": 0.9})

    def _calibre(output=b"good", code=0, stderr=""):
        def _run(args, **kwargs):
            if output is not None:
                Path(args[2]).write_bytes(output)
            return subprocess.CompletedProcess(args, code, stdout="", stderr=stderr)
        return _run

    return _calibre


def test_a_pdf_is_made_checked_and_recorded(make, calibre):
    book = make()
    result = pdf.build(book, run=calibre())
    assert result["ok"] and result["pages"] == 3 and book["pdf"].read_bytes() == b"good"
    assert pdf.problems(book, pdf.load_record(book["project_dir"])) == []
    assert not list(book["pdf"].parent.glob("*.partial"))


def test_a_failed_conversion_keeps_the_pdf_there_was(make, calibre, monkeypatch):
    book = make()
    result = pdf.build(book, run=calibre(output=None, code=1, stderr="no font"))
    assert not result["ok"] and "no font" in result["error"]
    assert not pdf.build(book, run=calibre(output=None))["ok"]  # it said nothing, and made nothing
    assert book["pdf"].read_bytes() == b"pdf"

    monkeypatch.setattr(pdf, "find_converter", lambda: None)
    assert "install Calibre" in pdf.build(book)["error"]
    book["epub"].unlink()
    assert "not found" in pdf.build(book)["error"]


def test_a_pdf_that_fails_its_checks_cannot_go_out(make, calibre):
    book = make()
    assert not pdf.build(book, run=calibre(output=b"no text"))["ok"]
    problems = pdf.problems(book, pdf.load_record(book["project_dir"]))
    assert len(problems) == 1 and "10 of 10 words missing" in problems[0]
