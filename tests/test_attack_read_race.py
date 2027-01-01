from archive_indexer.indexer import run
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, catalog, desk, write
from archive_indexer import indexer


def test_changed_during_read_does_not_label_original_bytes(desk, monkeypatch):
    paper = write(desk, "a.txt")
    original = indexer.sha256_file(paper)
    extract = indexer.extract_text

    def sync_then_read(path):
        path.write_text("An unrelated field study of tides in a small bay.", "utf-8")
        return extract(path)

    with monkeypatch.context() as m:
        m.setattr(indexer, "extract_text", sync_then_read)
        run(desk, [], client=FakeClient(dict(GOOD, title="Tides", summary="A study of tides.")))
    row = catalog(desk).get("a.txt", {})
    assert not (row.get("title") == "Tides" and row.get("sha256") == original)
