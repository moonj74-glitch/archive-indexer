import json
import os
import time
from pathlib import Path

import docx
import pytest

from archive_indexer.cli import main
from archive_indexer.extract import extract_text, fit_text
from archive_indexer.util import RunLock
from tests.fakes import FakeClient, write_pdf

GOOD = {"title": "The Excluded Middle, Chapter 1", "kind": "book chapter", "book_code": "TEM",
        "summary": "A chapter about premature closure.", "topics": ["philosophy", "logic"],
        "year": "2026", "version_hint": "C1v2"}

BOOKS = '[[books]]\ncode = "TEM"\ntitle = "The Excluded Middle"\n[[books]]\ncode = "HIM"\ntitle = "Held in Motion"\n'


def setup(tmp_path, monthly=100.0, per_run=20.0, max_files=0):
    root = tmp_path / "papers"
    (root / "sub").mkdir(parents=True)
    (root / "a.txt").write_text("An old essay about logic and the excluded middle. " * 20, encoding="utf-8")
    d = docx.Document()
    d.add_paragraph("Chapter One. The Excluded Middle begins with a question about what counts as real. " * 5)
    d.save(root / "sub" / "b.docx")
    write_pdf(root / "c.pdf", "A paper on consciousness and transduction written in 2019 for a seminar")
    (root / "~$b.docx").write_text("lock", encoding="utf-8")
    (root / "notes.xyz").write_text("ignored", encoding="utf-8")
    (tmp_path / "books.toml").write_text(BOOKS, encoding="utf-8")
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"""roots = ['{root}']
output_folder = '{tmp_path / "out"}'
books_file = 'books.toml'
[limits]
monthly_cap_usd = {monthly}
per_run_cap_usd = {per_run}
max_files_per_run = {max_files}
""", encoding="utf-8")
    return root, cfg


def read_catalog(tmp_path):
    return json.loads((tmp_path / "out" / "catalog.json").read_text(encoding="utf-8"))


def snapshot(root):
    return {p: (p.read_bytes(), p.stat().st_mtime) for p in root.rglob("*") if p.is_file()}


def test_extracts_docx_pdf_txt(tmp_path):
    root, _ = setup(tmp_path)
    assert "excluded middle" in extract_text(root / "a.txt")
    assert "Chapter One" in extract_text(root / "sub" / "b.docx")
    assert "consciousness" in extract_text(root / "c.pdf")


def test_fit_text_marks_partial():
    text, partial = fit_text("x" * 1000, 300)
    assert partial and "left out here" in text and len(text) < 600
    assert fit_text("short", 300) == ("short", False)


def test_indexes_all_and_writes_catalog(tmp_path):
    root, cfg = setup(tmp_path)
    before = snapshot(root)
    client = FakeClient(GOOD)
    assert main(["--config", str(cfg)], client=client) == 0
    cat = read_catalog(tmp_path)
    assert cat["count"] == 3
    assert {f["status"] for f in cat["files"]} == {"indexed"}
    assert all(f["book_code"] == "TEM" for f in cat["files"])
    assert len(client.calls) == 3
    call = client.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["fallbacks"] == [{"model": "claude-opus-5", "max_tokens": 16000}]
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert "TEM" in call["output_config"]["format"]["schema"]["properties"]["book_code"]["enum"]
    md = (tmp_path / "out" / "CATALOG.md").read_text(encoding="utf-8")
    assert "## TEM" in md and "Path:" in md
    assert "book_code" in (tmp_path / "out" / "catalog.csv").read_text(encoding="utf-8")
    # usage log written, source files untouched
    rows = [json.loads(l) for l in (tmp_path / "out" / "_state" / "usage.jsonl").read_text().splitlines()]
    assert len(rows) == 3 and rows[0]["cost_usd"] > 0
    assert snapshot(root) == before


def test_second_run_skips_unchanged_and_picks_up_changes(tmp_path):
    root, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient(GOOD))
    client = FakeClient(GOOD)
    main(["--config", str(cfg)], client=client)
    assert client.calls == []
    time.sleep(1.1)
    (root / "a.txt").write_text("A rewritten essay about something else entirely. " * 20, encoding="utf-8")
    client = FakeClient(GOOD)
    main(["--config", str(cfg)], client=client)
    assert len(client.calls) == 1


def _same_second_edit(path):
    """Other words, the same length, the same whole second."""
    was = path.stat().st_mtime_ns
    path.write_bytes(path.read_bytes().replace(b"logic", b"music"))
    second = was // 10**9 * 10**9
    os.utime(path, ns=(was, second + (was - second + 5 * 10**8) % 10**9))


def test_a_change_within_the_same_second_is_noticed(tmp_path):
    """The nine reviews, December 29, 2026: same size, same second, other words, and it counted as unchanged."""
    root, cfg = setup(tmp_path)
    assert main(["--config", str(cfg)], client=FakeClient(GOOD)) == 0
    _same_second_edit(root / "a.txt")
    client = FakeClient(GOOD)
    assert main(["--config", str(cfg)], client=client) == 0
    assert len(client.calls) == 1
    client = FakeClient(GOOD)
    assert main(["--config", str(cfg)], client=client) == 0
    assert client.calls == []


@pytest.mark.parametrize("edited", [False, True])
def test_a_catalog_from_before_is_checked_once_and_nothing_is_paid_twice(tmp_path, monkeypatch, edited):
    root, cfg = setup(tmp_path)
    (root / "copy.txt").write_bytes((root / "c.pdf").read_bytes())
    assert main(["--config", str(cfg)], client=FakeClient(GOOD)) == 0
    cat = tmp_path / "out" / "catalog.json"
    data = json.loads(cat.read_text(encoding="utf-8"))
    for f in data["files"]:
        del f["modified_ns"]
    cat.write_text(json.dumps(data), encoding="utf-8")
    if edited:  # a change the old program had already missed
        _same_second_edit(root / "a.txt")
    client = FakeClient(GOOD)
    assert main(["--config", str(cfg)], client=client) == 0
    assert len(client.calls) == edited
    assert all(f["modified_ns"] for f in read_catalog(tmp_path)["files"])
    monkeypatch.setattr("archive_indexer.indexer.sha256_file", lambda p: pytest.fail("read again"))
    assert main(["--config", str(cfg)], client=FakeClient(GOOD)) == 0


def test_touched_but_same_content_is_not_resent(tmp_path):
    root, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient(GOOD))
    future = time.time() + 100
    os.utime(root / "a.txt", (future, future))
    client = FakeClient(GOOD)
    main(["--config", str(cfg)], client=client)
    assert client.calls == []


def test_dry_run_calls_nothing(tmp_path, capsys):
    _, cfg = setup(tmp_path)
    assert main(["--config", str(cfg), "--dry-run"], client=None) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["would_index"] == 3 and out["estimated_usd"] > 0
    assert not (tmp_path / "out" / "_state" / "usage.jsonl").exists()


def test_per_run_cap_stops_and_resumes(tmp_path, capsys):
    _, cfg = setup(tmp_path, per_run=0.78)
    client = FakeClient(GOOD)
    main(["--config", str(cfg)], client=client)
    out = json.loads(capsys.readouterr().out)
    assert out["stopped_by_cap"].startswith("per-run cap")
    assert len(client.calls) < 3
    first = len(client.calls)
    cfg.write_text(cfg.read_text().replace("per_run_cap_usd = 0.78", "per_run_cap_usd = 20.0"))
    client2 = FakeClient(GOOD)
    main(["--config", str(cfg)], client=client2)
    assert first + len(client2.calls) == 3


def test_monthly_cap_counts_earlier_runs(tmp_path, capsys):
    _, cfg = setup(tmp_path, monthly=0.06)
    main(["--config", str(cfg)], client=FakeClient(GOOD))
    out = json.loads(capsys.readouterr().out)
    assert out["stopped_by_cap"].startswith("monthly cap")


def test_max_files_per_run(tmp_path):
    _, cfg = setup(tmp_path, max_files=1)
    client = FakeClient(GOOD)
    main(["--config", str(cfg)], client=client)
    assert len(client.calls) == 1


def test_refusal_is_recorded_and_not_retried_unless_asked(tmp_path):
    _, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient("REFUSE"))
    cat = read_catalog(tmp_path)
    assert {f["status"] for f in cat["files"]} == {"declined"}
    client = FakeClient(GOOD)
    main(["--config", str(cfg)], client=client)
    assert client.calls == []
    main(["--config", str(cfg), "--retry-failed"], client=client)
    assert len(client.calls) == 3
    assert {f["status"] for f in read_catalog(tmp_path)["files"]} == {"indexed"}


def test_api_error_is_logged_and_run_continues(tmp_path):
    _, cfg = setup(tmp_path)
    client = FakeClient(RuntimeError("network down"), GOOD, GOOD)
    main(["--config", str(cfg)], client=client)
    statuses = sorted(f["status"] for f in read_catalog(tmp_path)["files"])
    assert statuses == ["error", "indexed", "indexed"]


def test_unknown_book_code_is_dropped(tmp_path):
    _, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient({**GOOD, "book_code": "ZZZ"}))
    assert all(f["book_code"] == "" for f in read_catalog(tmp_path)["files"])


def test_lock_blocks_overlapping_run(tmp_path):
    _, cfg = setup(tmp_path)
    lock = tmp_path / "out" / "_state" / "run.lock"
    client = FakeClient(GOOD)
    with RunLock(lock):
        os.utime(lock, (1, 1))  # a run that has been going for days still holds it
        assert main(["--config", str(cfg)], client=client) == 2
    assert client.calls == []
    assert lock.exists()  # a file left behind by a crash blocks nobody
    assert main(["--config", str(cfg)], client=client) == 0


def test_missing_files_are_marked_not_removed(tmp_path):
    root, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient(GOOD))
    (root / "a.txt").unlink()
    main(["--config", str(cfg)], client=FakeClient(GOOD))
    files = {Path(f["path"]).name: f for f in read_catalog(tmp_path)["files"]}
    assert "a.txt" in files and files["a.txt"].get("missing_since")


def test_usage_command(tmp_path, capsys):
    _, cfg = setup(tmp_path)
    main(["--config", str(cfg)], client=FakeClient(GOOD))
    capsys.readouterr()
    main(["--config", str(cfg), "--usage"])
    assert json.loads(capsys.readouterr().out)["month_spent_usd"] > 0


def test_network_errors_retry_on_later_runs_up_to_three_times(tmp_path):
    _, cfg = setup(tmp_path, max_files=0)
    for _ in range(3):
        main(["--config", str(cfg)], client=FakeClient(RuntimeError("overloaded")))
    client = FakeClient(GOOD)
    main(["--config", str(cfg)], client=client)
    assert client.calls == []  # gave up after 3 tries
    main(["--config", str(cfg), "--retry-failed"], client=client)
    assert len(client.calls) == 3


class AuthenticationError(Exception):
    pass


def test_bad_key_stops_run_without_marking_files(tmp_path):
    _, cfg = setup(tmp_path)
    assert main(["--config", str(cfg)], client=FakeClient(AuthenticationError("invalid x-api-key"))) == 3
    assert not (tmp_path / "out" / "catalog.json").exists() or \
        all(f["status"] != "error" for f in read_catalog(tmp_path)["files"])


def test_catalog_csv_neutralizes_formula_injection(tmp_path, capsys):
    import csv as csvmod
    root, cfg = setup(tmp_path)
    evil = {**GOOD, "title": "=HYPERLINK(\"http://evil\",\"x\")", "summary": "+cmd"}
    assert main(["--config", str(cfg)], client=FakeClient(evil)) == 0
    capsys.readouterr()
    with open(tmp_path / "out" / "catalog.csv", encoding="utf-8") as fh:
        rows = list(csvmod.DictReader(fh))
    for r in rows:
        assert r["title"] == "'=HYPERLINK(\"http://evil\",\"x\")"
        assert r["summary"] == "'+cmd"
        for v in r.values():
            assert not (v or "").startswith(("=", "+", "@", "\t", "\r")) or v.startswith("'")


def test_check_catalog_ok_then_broken(tmp_path, capsys):
    root, cfg = setup(tmp_path)
    assert main(["--config", str(cfg)], client=FakeClient(GOOD)) == 0
    capsys.readouterr()
    assert main(["--config", str(cfg), "--check", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and result["count"] == 3 and result["statuses"] == {"indexed": 3}

    cat = tmp_path / "out" / "catalog.json"
    data = json.loads(cat.read_text(encoding="utf-8"))
    data["count"] = 99
    data["files"].append(dict(data["files"][0]))  # duplicate path
    cat.write_text(json.dumps(data), encoding="utf-8")
    assert main(["--config", str(cfg), "--check", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"]
    assert any("declared count" in p for p in result["problems"])
    assert any("duplicate path" in p for p in result["problems"])


def test_check_catalog_missing_file(tmp_path, capsys):
    root, cfg = setup(tmp_path)
    assert main(["--config", str(cfg), "--check", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert not result["exists"] and any("not found" in p for p in result["problems"])


def test_usage_json_machine_readable(tmp_path, capsys):
    root, cfg = setup(tmp_path)
    from archive_indexer.cli import main as cli_main
    review = tmp_path / "out"
    log = review / "_state" / "usage.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps({"time": time.strftime("%Y-%m-01T10:00:00"), "program": "archive-indexer", "cost_usd": 0.25, "input_tokens": 8, "output_tokens": 4}) + "\n", encoding="utf-8")
    assert cli_main(["--config", str(cfg), "--usage", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["calls"] == 1 and payload["total_usd"] == 0.25
    assert payload["by_program"]["archive-indexer"]["output_tokens"] == 4


def test_fake_duplicate_is_marked_not_rebilled_and_resume_is_stable(tmp_path):
    root, cfg = setup(tmp_path)
    # fake duplicate: identical bytes under a new name
    (root / "a-copy.txt").write_bytes((root / "a.txt").read_bytes(), encoding="utf-8") if False else (root / "a-copy.txt").write_text((root / "a.txt").read_text(encoding="utf-8"), encoding="utf-8")
    client = FakeClient(GOOD)
    assert main(["--config", str(cfg)], client=client) == 0
    first_calls = len(client.calls)
    cat = read_catalog(tmp_path)
    pair = [f for f in cat["files"] if f["filename"] in ("a.txt", "a-copy.txt")]
    statuses = sorted(f["status"] for f in pair)
    assert statuses == ["duplicate", "indexed"]
    dup = next(f for f in pair if f["status"] == "duplicate")
    orig = next(f for f in pair if f["status"] == "indexed")
    assert dup["duplicate_of"] == orig["path"]
    # duplicate cost no API call: 3 originals indexed, 1 duplicate skipped
    assert first_calls == 3 and cat["count"] == 4
    # second run: nothing re-sent, record IDs stable
    client2 = FakeClient(GOOD)
    assert main(["--config", str(cfg)], client=client2) == 0
    assert len(client2.calls) == 0
    cat2 = read_catalog(tmp_path)
    assert {f["path"] for f in cat2["files"]} == {f["path"] for f in cat["files"]}
