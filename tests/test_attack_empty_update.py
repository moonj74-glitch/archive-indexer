from archive_indexer.indexer import run
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, catalog, desk, write


def test_empty_update_preserves_last_description_with_warning(desk):
    paper = write(desk, "a.txt")
    client = FakeClient(GOOD)
    run(desk, [], client=client)
    paper.write_bytes(b"")
    run(desk, [], client=client)
    row = catalog(desk)["a.txt"]
    assert row.get("summary") == GOOD["summary"] and row.get("description_is_for_earlier_version")
