"""The seven faults a full code check found on 2026-12-26. Made-up papers and a fake client only."""
import json
import logging

import pytest

from archive_indexer.cli import main
from archive_indexer.indexer import Settings, run, save_catalog
from tests.fakes import FakeClient

BOOKS = [{"code": "TEM", "title": "The Excluded Middle"}]
GOOD = {"title": "An essay", "kind": "essay", "book_code": "TEM", "summary": "About logic.", "topics": ["logic"],
        "year": "2026", "version_hint": ""}


@pytest.fixture
def desk(tmp_path):
    (tmp_path / "papers").mkdir()
    return Settings({"roots": ["papers"], "output_folder": "out"}, tmp_path)


def write(s, name, text="An old essay about logic and the excluded middle."):
    path = s.roots[0] / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, "utf-8")
    return path


def catalog(s):
    return {r["relative_path"].replace("\\", "/"): r
            for r in json.loads((s.output / "catalog.json").read_text("utf-8"))["files"]}


def offline():
    e = RuntimeError("Connection error.")
    e.__cause__ = type("ConnectError", (Exception,), {})()
    return e


def busy():
    e = RuntimeError("overloaded")
    e.status_code = 529
    return e


def test_a_broken_character_in_a_name_does_not_stop_the_run(desk):
    try:
        write(desk, "a\ud83d.txt")
    except (OSError, UnicodeError):
        pytest.skip("this disk does not allow such a name")
    write(desk, "z.txt")
    got = run(desk, BOOKS, client=FakeClient(GOOD))
    assert got["failed"] == 1 and list(catalog(desk)) == ["z.txt"]


@pytest.mark.parametrize("trouble", [offline, busy])
def test_nights_without_a_connection_do_not_use_up_a_files_tries(desk, trouble):
    write(desk, "a.txt")
    for _ in range(4):
        assert run(desk, BOOKS, client=FakeClient(trouble()))["failed"] == 1
    assert run(desk, BOOKS, client=FakeClient(GOOD))["indexed"] == 1


def test_a_moved_file_keeps_its_description(desk):
    old = write(desk, "a.txt")
    client = FakeClient(GOOD)
    run(desk, BOOKS, client=client)
    (desk.roots[0] / "Old").mkdir()
    old.rename(desk.roots[0] / "Old/a.txt")
    for _ in range(2):
        run(desk, BOOKS, client=client)
        cat = catalog(desk)
        assert cat["Old/a.txt"]["status"] == "indexed" and cat["Old/a.txt"]["summary"] == "About logic."
        assert "missing_since" in cat["a.txt"] and "missing_since" not in cat["Old/a.txt"]
    assert len(client.calls) == 1


def test_copies_take_over_when_the_described_file_goes(desk):
    old = write(desk, "a.txt")
    write(desk, "b.txt")
    write(desk, "c.txt")
    client = FakeClient(GOOD)
    run(desk, BOOKS, client=client)
    assert catalog(desk)["b.txt"]["duplicate_of"] == str(old)
    old.unlink()
    for _ in range(2):
        run(desk, BOOKS, client=client)
        cat = catalog(desk)
        assert cat["b.txt"]["status"] == "indexed" and cat["b.txt"]["summary"] and "duplicate_of" not in cat["b.txt"]
        assert cat["c.txt"]["status"] == "duplicate" and cat["c.txt"]["duplicate_of"] == cat["b.txt"]["path"]
    assert len(client.calls) == 1


def test_a_copy_edited_since_does_not_carry_the_old_description_on(desk):
    old, b = write(desk, "a.txt"), write(desk, "b.txt")
    write(desk, "c.txt")
    client = FakeClient(GOOD)
    run(desk, BOOKS, client=client)
    old.unlink()
    b.write_text("A different paper now, about rivers and bridges in the north.", "utf-8")
    run(desk, BOOKS, client=client)
    assert catalog(desk)["c.txt"]["status"] == "indexed" and len(client.calls) == 2  # a.txt, then the edited b.txt


def test_a_copy_edited_since_does_not_take_a_declined_files_place(desk):
    old, b = write(desk, "a.txt"), write(desk, "b.txt")
    write(desk, "c.txt")
    run(desk, BOOKS, client=FakeClient("REFUSE"))
    old.unlink()
    b.write_text("A different paper now, about rivers and bridges in the north.", "utf-8")
    client = FakeClient(GOOD)
    run(desk, BOOKS, client=client)
    assert catalog(desk)["c.txt"]["status"] == "declined" and len(client.calls) == 1  # only the edited b.txt


def test_one_file_too_big_for_the_run_limit_does_not_block_the_rest(desk):
    write(desk, "a_big.txt", "word " * 80_000)
    write(desk, "b_small.txt")
    desk.run_cap = 1.0
    got = run(desk, BOOKS, client=FakeClient(GOOD))
    assert got["over_run_cap"] == 1 and got["stopped_by_cap"] == "" and list(catalog(desk)) == ["b_small.txt"]


@pytest.mark.parametrize("pages, paid", [("bb", 0), ("bb3", 0), ("bg", 1)])
def test_a_pdf_with_no_readable_page_is_not_paid_for(desk, monkeypatch, pages, paid):
    import pypdf

    class Page:
        def __init__(self, kind):
            self.kind = kind

        def extract_text(self):
            if self.kind == "b":
                raise ValueError("damaged")
            return "3" if self.kind == "3" else "One page of a paper on logic that can still be read."

    monkeypatch.setattr(pypdf, "PdfReader", lambda *_: type("R", (), {"pages": [Page(c) for c in pages]})())
    write(desk, "a.pdf", "not a real pdf")
    client = FakeClient(GOOD)
    run(desk, BOOKS, client=client)
    assert len(client.calls) == paid and (catalog(desk)["a.pdf"]["status"] == "indexed") == bool(paid)


def test_excel_is_told_the_catalog_is_utf8(desk):
    save_catalog(desk, {"a": {"path": "a", "title": "José’s essay"}})
    raw = (desk.output / "catalog.csv").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbfpath,") and "José’s".encode() in raw


@pytest.mark.parametrize("books", [None, "[[books]\ncode ="])
def test_a_missing_or_mistyped_books_list_is_logged(tmp_path, books):
    if books:
        (tmp_path / "books.toml").write_text(books, "utf-8")
    cfg = tmp_path / "config.toml"
    cfg.write_text("roots = ['papers']\noutput_folder = 'out'\nstate_folder = 'state'\n", "utf-8")
    assert main(["--config", str(cfg)], client=FakeClient(GOOD)) == 2
    for h in logging.getLogger("app").handlers:
        h.flush()
    assert "books.toml" in (tmp_path / "state/archive-indexer.log").read_text("utf-8")


def test_a_mistyped_settings_file_is_explained(tmp_path, capsys):
    cfg = tmp_path / "config.toml"
    cfg.write_text('roots = ["C:\\Users\\Someone"]', "utf-8")
    assert main(["--config", str(cfg)]) == 2
    assert "config.toml" in capsys.readouterr().err
