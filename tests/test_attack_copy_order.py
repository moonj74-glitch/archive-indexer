from archive_indexer.indexer import run
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, catalog, desk, write


def test_copy_never_points_to_a_different_paper(desk):
    original = write(desk, "z/notes.txt")
    client = FakeClient(GOOD, dict(GOOD, title="Tides", summary="A study of tides."))
    run(desk, [], client=client)
    write(desk, "a/notes.txt", original.read_text("utf-8"))
    original.write_text("An unrelated field study of tides in a small bay.", "utf-8")
    run(desk, [], client=client)
    rows = catalog(desk)
    copy = rows["a/notes.txt"]
    if copy["status"] == "duplicate":
        assert copy["sha256"] == rows["z/notes.txt"]["sha256"]
    else:
        assert copy["title"] == GOOD["title"]
